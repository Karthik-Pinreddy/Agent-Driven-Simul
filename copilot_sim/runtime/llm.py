"""LLM providers with per-call telemetry (latency, time-to-first-token, tokens).

Providers return the same `LLMResult`, including a deterministic offline scripted provider.
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field, asdict, replace
from typing import Any

from .config import REAL_PROVIDERS, SimConfig


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass
class LLMTelemetry:
    role: str                       # orchestrator | prompt | knowledge | judge
    label: str                      # prompt name / topic / purpose
    model_hint: str                 # Copilot Studio model id (GPT41, gpt-56-ceres, Auto, ...)
    model: str                      # local deployment/model actually called
    provider: str
    latency_ms: float = 0.0
    ttft_ms: float | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    finish_reason: str | None = None
    error: str | None = None
    started_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class LLMResult:
    text: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    telemetry: LLMTelemetry | None = None

    def json(self) -> Any:
        """Best-effort JSON extraction from a model answer."""
        s = self.text.strip()
        if s.startswith("```"):
            s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s, flags=re.S)
        try:
            return json.loads(s)
        except json.JSONDecodeError:
            m = re.search(r"\{.*\}|\[.*\]", s, re.S)
            if m:
                try:
                    return json.loads(m.group(0))
                except json.JSONDecodeError:
                    return None
        return None


class LLMProvider:
    name = "base"

    def __init__(self, config: SimConfig):
        self.config = config

    def chat(self, messages: list[dict[str, Any]], *, role: str, label: str, model_hint: str = "",
             tools: list[dict[str, Any]] | None = None, temperature: float | None = None,
             json_mode: bool = False, model_override: dict[str, str] | None = None,
             max_tokens: int | None = None) -> LLMResult:
        raise NotImplementedError


# --------------------------------------------------------------------------- scripted (offline)

_JSON_BLOCK_RE = re.compile(r"\{(?:[^{}]|\{[^{}]*\})*\}", re.S)


class ScriptedProvider(LLMProvider):
    """Deterministic stand-in: routes by keyword overlap and answers from the prompt's own output spec.

    `scripts` is an optional list of {"match": regex, "response": str|dict} rules (from the workspace) that
    take precedence, so a team can pin exact model answers to reproduce an incident offline.
    """
    name = "scripted"

    def __init__(self, config: SimConfig, scripts: list[dict[str, Any]] | None = None):
        super().__init__(config)
        self.scripts = scripts or []

    def chat(self, messages, *, role, label, model_hint="", tools=None, temperature=None, json_mode=False,
             model_override=None, max_tokens=None) -> LLMResult:
        start = time.perf_counter()
        if self.config.scripted_latency_ms:
            time.sleep(self.config.scripted_latency_ms / 1000)
        user_text = next((m["content"] for m in reversed(messages) if m.get("role") == "user" and isinstance(m.get("content"), str)), "")
        system_text = "\n".join(m["content"] for m in messages if m.get("role") == "system" and isinstance(m.get("content"), str))
        tele = LLMTelemetry(role=role, label=label, model_hint=model_hint, model="scripted", provider=self.name, started_at=time.time())

        scripted = self._scripted_answer(user_text, system_text, label)
        if scripted is not None:
            text = scripted if isinstance(scripted, str) else json.dumps(scripted)
            return self._finish(LLMResult(text=text), tele, start, messages)

        if tools:
            call = self._pick_tool(user_text, tools)
            if call:
                return self._finish(LLMResult(text="", tool_calls=[call]), tele, start, messages, finish="tool_calls")
        # Did a tool already run? Summarise its result.
        tool_msgs = [m for m in messages if m.get("role") == "tool"]
        if tool_msgs:
            content = str(tool_msgs[-1].get("content", ""))[:600]
            return self._finish(LLMResult(text=f"[scripted model] Based on the tool result: {content}"), tele, start, messages)
        if json_mode or "json" in system_text.lower() or "json" in user_text.lower():
            shape = self._json_shape(system_text + "\n" + user_text)
            if shape is not None:
                return self._finish(LLMResult(text=json.dumps(shape)), tele, start, messages)
        answer = f"[scripted model] {self._summarise(user_text)}"
        return self._finish(LLMResult(text=answer), tele, start, messages)

    def _finish(self, result: LLMResult, tele: LLMTelemetry, start: float, messages, finish: str = "stop") -> LLMResult:
        tele.latency_ms = (time.perf_counter() - start) * 1000
        tele.ttft_ms = tele.latency_ms
        tele.prompt_tokens = sum(len(str(m.get("content", ""))) for m in messages) // 4
        tele.completion_tokens = max(1, len(result.text) // 4)
        tele.finish_reason = finish
        result.telemetry = tele
        return result

    def _scripted_answer(self, user_text: str, system_text: str, label: str) -> Any:
        hay = f"{label}\n{system_text}\n{user_text}"
        for rule in self.scripts:
            pattern = rule.get("match")
            if not pattern:
                continue
            try:
                if re.search(pattern, hay, re.I | re.S):
                    return rule.get("response", "")
            except re.error:
                continue
        return None

    @staticmethod
    def _tokens(text: str) -> set[str]:
        return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 2}

    def _pick_tool(self, user_text: str, tools: list[dict[str, Any]]) -> ToolCall | None:
        words = self._tokens(user_text)
        best, best_score = None, 0.0
        for t in tools:
            fn = t.get("function", t)
            desc = f"{fn.get('name', '')} {fn.get('description', '')}"
            overlap = len(words & self._tokens(desc))
            if overlap > best_score:
                best, best_score = fn, overlap
        if not best or best_score == 0:
            return None
        props = ((best.get("parameters") or {}).get("properties")) or {}
        args = {k: user_text for k in props}
        return ToolCall(id="call_scripted", name=best["name"], arguments=args)

    def _json_shape(self, text: str) -> Any:
        """Find the JSON example in a prompt's OUTPUT section and fill it with placeholder values."""
        candidates = [m.group(0) for m in _JSON_BLOCK_RE.finditer(text)]
        for cand in reversed(candidates):
            cleaned = re.sub(r'"?<[^>"]*>"?', '"sample"', cand)
            cleaned = re.sub(r"//.*", "", cleaned)
            try:
                obj = json.loads(cleaned)
            except json.JSONDecodeError:
                keys = re.findall(r'"([A-Za-z_][A-Za-z0-9_ ]*)"\s*:', cand)
                if keys:
                    return {k: "sample" for k in keys}
                continue
            return self._fill(obj)
        return None

    def _fill(self, obj: Any, key: str = "") -> Any:
        if isinstance(obj, dict):
            return {k: self._fill(v, k) for k, v in obj.items()}
        if isinstance(obj, list):
            return [self._fill(v, key) for v in obj[:1]]
        if isinstance(obj, str):
            low = obj.lower()
            lk = key.lower()
            if "language" in lk:
                return "en"
            if lk.startswith(("is", "has", "should")) or low in ("true", "false", "boolean", "bool"):
                return False
            if "country" in lk:
                return "GLOBAL"
            if low in ("string", "sample", "<string>", "text"):
                return "sample"
            if low in ("number", "integer", "int"):
                return 0
            return obj
        return obj

    @staticmethod
    def _summarise(text: str) -> str:
        text = re.sub(r"\s+", " ", text).strip()
        return (text[:200] + "…") if len(text) > 200 else (text or "(no input)")


# --------------------------------------------------------------------------- OpenAI / Azure OpenAI

class OpenAIProvider(LLMProvider):
    name = "openai"

    def __init__(self, config: SimConfig):
        super().__init__(config)
        from openai import AzureOpenAI, OpenAI
        if config.provider == "azure_openai":
            self.name = "azure_openai"
            self.client = AzureOpenAI(azure_endpoint=config.azure_endpoint, api_key=config.azure_api_key,
                                      api_version=config.azure_api_version, timeout=config.request_timeout_s, max_retries=0)
        else:
            self.client = OpenAI(api_key=config.openai_api_key, timeout=config.request_timeout_s, max_retries=0)

    def chat(self, messages, *, role, label, model_hint="", tools=None, temperature=None, json_mode=False,
             model_override=None, max_tokens=None) -> LLMResult:
        model = self.config.resolve_model(role, model_hint, model_override, label)
        tele = LLMTelemetry(role=role, label=label, model_hint=model_hint, model=model, provider=self.name, started_at=time.time())
        kwargs: dict[str, Any] = {"model": model, "messages": messages}
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "auto"
        if temperature is not None and not _is_reasoning_model(model):
            kwargs["temperature"] = temperature
        if json_mode and not tools:
            kwargs["response_format"] = {"type": "json_object"}
        if max_tokens:
            kwargs["max_completion_tokens" if _is_reasoning_model(model) else "max_tokens"] = max_tokens
        start = time.perf_counter()
        try:
            stream = self.client.chat.completions.create(stream=True, stream_options={"include_usage": True}, **kwargs)
            text_parts: list[str] = []
            tool_acc: dict[int, dict[str, Any]] = {}
            first: float | None = None
            finish = None
            usage = None
            for chunk in stream:
                if getattr(chunk, "usage", None):
                    usage = chunk.usage
                if not chunk.choices:
                    continue
                choice = chunk.choices[0]
                delta = choice.delta
                if delta is None:
                    continue
                if delta.content:
                    if first is None:
                        first = time.perf_counter()
                    text_parts.append(delta.content)
                for tc in delta.tool_calls or []:
                    if first is None:
                        first = time.perf_counter()
                    acc = tool_acc.setdefault(tc.index, {"id": tc.id or "", "name": "", "arguments": ""})
                    if tc.id:
                        acc["id"] = tc.id
                    if tc.function:
                        acc["name"] += tc.function.name or ""
                        acc["arguments"] += tc.function.arguments or ""
                if choice.finish_reason:
                    finish = choice.finish_reason
            tele.latency_ms = (time.perf_counter() - start) * 1000
            tele.ttft_ms = (first - start) * 1000 if first is not None else None
            tele.finish_reason = finish
            if usage:
                tele.prompt_tokens = getattr(usage, "prompt_tokens", None)
                tele.completion_tokens = getattr(usage, "completion_tokens", None)
            calls = []
            for acc in tool_acc.values():
                try:
                    args = json.loads(acc["arguments"] or "{}")
                except json.JSONDecodeError:
                    args = {"_raw": acc["arguments"]}
                calls.append(ToolCall(id=acc["id"] or f"call_{len(calls)}", name=acc["name"], arguments=args))
            return LLMResult(text="".join(text_parts), tool_calls=calls, telemetry=tele)
        except Exception as e:  # noqa: BLE001 - provider errors are data for the trace
            tele.latency_ms = (time.perf_counter() - start) * 1000
            tele.error = f"{type(e).__name__}: {e}"[:500]
            return LLMResult(text="", telemetry=tele)


def _is_reasoning_model(model: str) -> bool:
    m = model.lower()
    return m.startswith(("o1", "o3", "o4")) or "reasoning" in m


def _foundry_messages(messages: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    system = []
    converted: list[dict[str, Any]] = []
    for message in messages:
        role = message["role"]
        content = message.get("content")
        if role == "system":
            if not isinstance(content, str):
                raise ValueError("Foundry system messages must be text")
            system.append(content)
            continue
        if role == "tool":
            blocks = [{"type": "tool_result", "tool_use_id": message["tool_call_id"], "content": str(content or "")}]
            role = "user"
        else:
            if role not in ("user", "assistant"):
                raise ValueError(f"Unsupported Foundry message role: {role}")
            blocks = []
            if isinstance(content, str) and content:
                blocks.append({"type": "text", "text": content})
            elif isinstance(content, list):
                for part in content:
                    if part.get("type") == "text":
                        blocks.append({"type": "text", "text": part["text"]})
                    elif part.get("type") == "image_url":
                        url = part["image_url"]["url"]
                        match = re.fullmatch(r"data:(image/(?:jpeg|png|gif|webp));base64,(.+)", url, re.S)
                        if not match:
                            raise ValueError("Foundry image input must be a supported base64 data URL")
                        blocks.append({"type": "image", "source": {"type": "base64", "media_type": match.group(1), "data": match.group(2)}})
                    else:
                        raise ValueError(f"Unsupported Foundry content type: {part.get('type')}")
            elif content is not None and not isinstance(content, str):
                raise ValueError("Unsupported Foundry message content")
            for call in message.get("tool_calls") or []:
                blocks.append({"type": "tool_use", "id": call["id"], "name": call["function"]["name"],
                               "input": json.loads(call["function"]["arguments"])})
        if not blocks:
            raise ValueError("Foundry messages cannot have empty content")
        if converted and converted[-1]["role"] == role:
            converted[-1]["content"].extend(blocks)
        else:
            converted.append({"role": role, "content": blocks})
    return "\n\n".join(system), converted


class AnthropicFoundryProvider(LLMProvider):
    name = "anthropic_foundry"

    def __init__(self, config: SimConfig):
        super().__init__(config)
        from anthropic import AnthropicFoundry
        endpoint = {"base_url": config.foundry_base_url} if config.foundry_base_url else {"resource": config.foundry_resource}
        self.client = AnthropicFoundry(api_key=config.foundry_api_key, timeout=config.request_timeout_s,
                                      max_retries=0, **endpoint)

    def chat(self, messages, *, role, label, model_hint="", tools=None, temperature=None, json_mode=False,
             model_override=None, max_tokens=None) -> LLMResult:
        model = self.config.resolve_model(role, model_hint, model_override, label)
        tele = LLMTelemetry(role=role, label=label, model_hint=model_hint, model=model, provider=self.name, started_at=time.time())
        start = time.perf_counter()
        try:
            system, converted = _foundry_messages(messages)
            if json_mode:
                system = (system + "\n\n" if system else "") + "Return only a valid JSON object."
            kwargs: dict[str, Any] = {"model": model, "messages": converted, "max_tokens": max_tokens or 4096}
            if system:
                kwargs["system"] = system
            if tools:
                kwargs["tools"] = [{"name": t["function"]["name"],
                                    "description": t["function"].get("description", ""),
                                    "input_schema": t["function"].get("parameters", {"type": "object"})}
                                   for t in tools]
            # The Foundry SDK exposes no sampling parameters (temperature etc.), so none are sent.
            first = None
            with self.client.messages.stream(**kwargs) as stream:
                for event in stream:
                    if event.type == "content_block_delta" and first is None:
                        if event.delta.type in ("text_delta", "input_json_delta"):
                            first = time.perf_counter()
                message = stream.get_final_message()
            tele.latency_ms = (time.perf_counter() - start) * 1000
            tele.ttft_ms = (first - start) * 1000 if first is not None else None
            tele.finish_reason = message.stop_reason
            tele.prompt_tokens = message.usage.input_tokens
            tele.completion_tokens = message.usage.output_tokens
            text = "".join(block.text for block in message.content if block.type == "text")
            calls = [ToolCall(id=block.id, name=block.name, arguments=block.input)
                     for block in message.content if block.type == "tool_use"]
            return LLMResult(text=text, tool_calls=calls, telemetry=tele)
        except Exception as e:  # Provider failures are recorded in the trace and benchmark.
            tele.latency_ms = (time.perf_counter() - start) * 1000
            tele.error = f"{type(e).__name__}: {e}"[:500]
            return LLMResult(text="", telemetry=tele)


class RoutingProvider(LLMProvider):
    """Routes each call by a `<provider>:<model>` name so one run can compare models hosted on different providers."""
    name = "multi"

    def __init__(self, config: SimConfig):
        super().__init__(config)
        self._providers: dict[str, LLMProvider] = {}

    def _provider(self, provider: str) -> LLMProvider:
        if provider not in self._providers:
            problem = self.config.missing_credentials(provider)
            if problem:
                raise ValueError(problem)
            self._providers[provider] = make_provider(replace(self.config, provider=provider, model_map={}, role_models={}))
        return self._providers[provider]

    def chat(self, messages, *, role, label, model_hint="", tools=None, temperature=None, json_mode=False,
             model_override=None, max_tokens=None) -> LLMResult:
        qualified = self.config.resolve_model(role, model_hint, model_override, label)
        provider, _, model = qualified.partition(":") if qualified.partition(":")[0] in REAL_PROVIDERS else (self.config.primary_provider, "", qualified)
        qualified = f"{provider}:{model}"
        try:
            result = self._provider(provider).chat(messages, role=role, label=label, model_hint=model_hint, tools=tools, temperature=temperature,
                                                   json_mode=json_mode, model_override={"*": model}, max_tokens=max_tokens)
        except Exception as e:  # Routing failures are recorded like provider failures.
            tele = LLMTelemetry(role=role, label=label, model_hint=model_hint, model=qualified, provider=provider, started_at=time.time(),
                                error=f"{type(e).__name__}: {e}"[:500])
            return LLMResult(text="", telemetry=tele)
        if result.telemetry:
            result.telemetry.model = qualified
        return result


def make_provider(config: SimConfig, scripts: list[dict[str, Any]] | None = None) -> LLMProvider:
    if config.provider == "multi":
        return RoutingProvider(config)
    if config.provider in ("azure_openai", "openai"):
        return OpenAIProvider(config)
    if config.provider == "anthropic_foundry":
        return AnthropicFoundryProvider(config)
    if config.provider == "scripted":
        return ScriptedProvider(config, scripts)
    raise ValueError(f"Unsupported provider: {config.provider}")

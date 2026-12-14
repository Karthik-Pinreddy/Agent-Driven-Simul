"""Anthropic Messages API behind the OpenAI chat-completions shape the analysis loop uses.

The loop calls client.chat.completions.create(...) and reads usage, choices[0].message.tool_calls,
finish_reason, and message.model_dump(). This adapter translates that request to a Messages API
call, replays the conversation history in Anthropic form, and returns objects with the same
attributes. Errors are raised as the openai exception types so the loop's retry logic applies.
"""

import json
import uuid

import httpx
from openai import APIConnectionError, APIStatusError, APITimeoutError

ANTHROPIC_VERSION = "2023-06-01"
DEFAULT_MAX_TOKENS = 8192


class _Function:
    def __init__(self, name: str, arguments: str):
        self.name = name
        self.arguments = arguments


class _ToolCall:
    def __init__(self, identifier: str, name: str, arguments: str):
        self.id = identifier
        self.type = "function"
        self.function = _Function(name, arguments)

    def model_dump(self) -> dict:
        return {"id": self.id, "type": "function", "function": {"name": self.function.name, "arguments": self.function.arguments}}


class _Message:
    def __init__(self, content: str | None, tool_calls: list[_ToolCall]):
        self.role = "assistant"
        self.content = content
        self.tool_calls = tool_calls or None
        self.refusal = None

    def model_dump(self, exclude_none: bool = False) -> dict:
        data = {"role": "assistant", "content": self.content,
                "tool_calls": [call.model_dump() for call in self.tool_calls] if self.tool_calls else None}
        return {key: value for key, value in data.items() if not (exclude_none and value is None)}


class _Choice:
    def __init__(self, message: _Message, finish_reason: str):
        self.index = 0
        self.message = message
        self.finish_reason = finish_reason


class _Usage:
    def __init__(self, prompt: int, completion: int):
        self.prompt_tokens = prompt
        self.completion_tokens = completion
        self.total_tokens = prompt + completion


class _Response:
    def __init__(self, choices: list[_Choice], usage: _Usage, model: str):
        self.choices = choices
        self.usage = usage
        self.model = model


_STOP_REASONS = {"end_turn": "stop", "stop_sequence": "stop", "tool_use": "tool_calls", "max_tokens": "length",
                 "refusal": "content_filter"}


def _clean_schema(schema):
    """Anthropic input_schema is plain JSON Schema; the OpenAI strict flag and anyOf-null wrappers are fine as is."""
    return schema


def _convert_tools(tools: list | None) -> list[dict]:
    converted = []
    for tool in tools or []:
        function = tool.get("function") or {}
        converted.append({"name": function["name"], "description": function.get("description", ""),
                          "input_schema": _clean_schema(function.get("parameters") or {"type": "object", "properties": {}})})
    return converted


def _repair_input(schema: dict | None, arguments) -> dict:
    """Claude sometimes JSON-encodes a nested array/object argument as a string; decode it when the schema expects the container."""
    if not isinstance(arguments, dict) or not isinstance(schema, dict):
        return arguments if isinstance(arguments, dict) else {}
    expected = {"array": list, "object": dict, "integer": int}
    repaired = dict(arguments)
    for name, declared in (schema.get("properties") or {}).items():
        value, kind = repaired.get(name), (declared or {}).get("type")
        if not isinstance(value, str) or kind not in expected:
            continue
        try:
            decoded = json.loads(value)
        except ValueError:
            continue
        if isinstance(decoded, expected[kind]) and not isinstance(decoded, bool):
            repaired[name] = decoded
    return repaired


def _convert_tool_choice(choice, tools: list[dict], *, forcing_supported: bool) -> tuple[dict | None, str]:
    """Anthropic tool_choice plus a steering sentence for deployments that only accept auto."""
    if not tools:
        return None, ""
    # The loop disables parallel calls only because OpenAI strict schemas require it; the loop
    # itself batches up to eight tool calls per response, so let Claude use that capacity.
    if isinstance(choice, dict) and choice.get("type") == "function":
        name = choice["function"]["name"]
        if forcing_supported:
            return {"type": "tool", "name": name}, ""
        return {"type": "auto"}, f"You MUST respond by calling the tool named {name} now, with no other text."
    if choice == "required":
        if forcing_supported:
            return {"type": "any"}, ""
        return {"type": "auto"}, ("You MUST respond with tool calls and no prose; plain text is not accepted. "
                                  "Issue independent lookups together, up to eight tool calls in one response.")
    if choice == "none":
        return {"type": "none"}, ""
    return {"type": "auto"}, ""


def _convert_messages(messages: list[dict]) -> tuple[str, list[dict]]:
    """OpenAI role/tool messages to Anthropic system + alternating user/assistant blocks."""
    system_parts = []
    converted: list[dict] = []

    def append(role: str, blocks: list[dict]) -> None:
        if converted and converted[-1]["role"] == role:
            converted[-1]["content"].extend(blocks)
        else:
            converted.append({"role": role, "content": list(blocks)})

    for message in messages:
        role = message.get("role")
        if role == "system":
            system_parts.append(str(message.get("content") or ""))
        elif role == "user":
            append("user", [{"type": "text", "text": str(message.get("content") or "")}])
        elif role == "assistant":
            blocks = []
            if message.get("content"):
                blocks.append({"type": "text", "text": str(message["content"])})
            for call in message.get("tool_calls") or []:
                function = call.get("function") or {}
                try:
                    arguments = json.loads(function.get("arguments") or "{}")
                except ValueError:
                    arguments = {"_raw": function.get("arguments")}
                blocks.append({"type": "tool_use", "id": call["id"], "name": function.get("name", ""), "input": arguments})
            if blocks:
                append("assistant", blocks)
        elif role == "tool":
            append("user", [{"type": "tool_result", "tool_use_id": message["tool_call_id"], "content": str(message.get("content") or "")}])
    if converted and converted[0]["role"] != "user":
        converted.insert(0, {"role": "user", "content": [{"type": "text", "text": "Continue."}]})
    return "\n".join(system_parts), converted


def _insist(message: "_Message", wanted: str | None) -> list[dict]:
    """History turns that reject an unsatisfactory response and ask again for the required tool call."""
    blocks = []
    if message.content:
        blocks.append({"type": "text", "text": message.content})
    for call in message.tool_calls or []:
        try:
            arguments = json.loads(call.function.arguments or "{}")
        except ValueError:
            arguments = {"_raw": call.function.arguments}
        blocks.append({"type": "tool_use", "id": call.id, "name": call.function.name, "input": arguments})
    if not blocks:
        blocks.append({"type": "text", "text": "(no content)"})
    required = f"the tool {wanted}" if wanted else "exactly one tool"
    results = [{"type": "tool_result", "tool_use_id": call.id, "is_error": True,
                "content": f"Not executed: {call.function.name} is not allowed in this turn. Call {required} instead."}
               for call in message.tool_calls or []]
    reason = "That response called a different tool" if message.tool_calls else "That was prose"
    return [{"role": "assistant", "content": blocks},
            {"role": "user", "content": results + [{"type": "text", "text": f"{reason}. Call {required} now; respond only with that tool call."}]}]


class _Completions:
    def __init__(self, client: "AnthropicChatClient"):
        self._client = client

    def create(self, *, model: str, messages: list[dict], tools: list | None = None, tool_choice=None,
               parallel_tool_calls: bool = False, max_completion_tokens: int | None = None, timeout: float | None = None, **_ignored):
        system, converted = _convert_messages(messages)
        anthropic_tools = _convert_tools(tools)
        forced = tool_choice == "required" or isinstance(tool_choice, dict)
        wanted = tool_choice["function"]["name"] if isinstance(tool_choice, dict) else None
        for attempt in range(3):
            body = {"model": model, "max_tokens": max_completion_tokens or DEFAULT_MAX_TOKENS, "messages": converted}
            steer = ""
            if anthropic_tools:
                offered = anthropic_tools
                if wanted and not self._client.forcing_supported:
                    # A deployment that only accepts auto cannot be forced onto one tool, so offer nothing else.
                    offered = [tool for tool in anthropic_tools if tool["name"] == wanted] or anthropic_tools
                body["tools"] = offered
                choice, steer = _convert_tool_choice(tool_choice, offered, forcing_supported=self._client.forcing_supported)
                if choice:
                    body["tool_choice"] = choice
            if system or steer:
                body["system"] = "\n".join(part for part in (system, steer) if part)
            data = self._post(body, timeout or 300.0)
            if data is None:
                # The deployment refused forced tool choice; remember that and resend with auto plus steering.
                continue
            response = self._response(data, model, {tool["name"]: tool["input_schema"] for tool in anthropic_tools})
            calls = response.choices[0].message.tool_calls or []
            satisfied = not forced or (calls and (wanted is None or calls[0].function.name == wanted))
            if satisfied or attempt == 2:
                return response
            converted = converted + _insist(response.choices[0].message, wanted)
        return response

    def _post(self, body: dict, timeout: float) -> dict | None:
        try:
            response = self._client.http.post("/v1/messages", json=body, timeout=timeout)
        except httpx.TimeoutException as error:
            raise APITimeoutError(request=error.request) from None
        except httpx.HTTPError as error:
            raise APIConnectionError(request=getattr(error, "request", httpx.Request("POST", self._client.base_url))) from None
        if response.status_code >= 400:
            try:
                detail = response.json()
            except ValueError:
                detail = {"error": response.text[:500]}
            message = json.dumps(detail)
            if response.status_code == 400 and "tool_choice" in message and self._client.forcing_supported and body.get("tool_choice", {}).get("type") in {"any", "tool"}:
                self._client.forcing_supported = False
                return None
            raise APIStatusError(f"Anthropic API error {response.status_code}: {message[:500]}", response=response, body=detail)
        return response.json()

    @staticmethod
    def _response(data: dict, model: str, schemas: dict[str, dict] | None = None) -> "_Response":
        text_parts, tool_calls = [], []
        for block in data.get("content") or []:
            if block.get("type") == "text":
                text_parts.append(block.get("text", ""))
            elif block.get("type") == "tool_use":
                name = block.get("name", "")
                arguments = _repair_input((schemas or {}).get(name), block.get("input") or {})
                tool_calls.append(_ToolCall(block.get("id") or "toolu_" + uuid.uuid4().hex[:24], name,
                                            json.dumps(arguments, ensure_ascii=False)))
        usage = data.get("usage") or {}
        message = _Message("".join(text_parts) or None, tool_calls)
        finish = _STOP_REASONS.get(data.get("stop_reason") or "", "stop")
        return _Response([_Choice(message, finish)], _Usage(int(usage.get("input_tokens") or 0), int(usage.get("output_tokens") or 0)),
                         data.get("model") or model)


class _Chat:
    def __init__(self, client: "AnthropicChatClient"):
        self.completions = _Completions(client)


class AnthropicChatClient:
    """Drop-in for the OpenAI client's chat.completions.create against an Anthropic Messages endpoint."""

    def __init__(self, base_url: str, api_key: str, *, timeout: float = 300.0, verify: bool = True):
        self.base_url = base_url.rstrip("/")
        self.forcing_supported = True
        self.http = httpx.Client(base_url=self.base_url, timeout=timeout,
                                 headers={"x-api-key": api_key, "anthropic-version": ANTHROPIC_VERSION, "content-type": "application/json"},
                                 verify=verify)
        self.chat = _Chat(self)

    def __enter__(self) -> "AnthropicChatClient":
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.http.close()

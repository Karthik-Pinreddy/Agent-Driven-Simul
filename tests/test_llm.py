"""LLM provider layer: model resolution and streaming provider behavior."""
import json
from types import SimpleNamespace

import pytest

from copilot_sim.runtime.config import SimConfig, load_config
from copilot_sim.runtime.llm import AnthropicFoundryProvider, OpenAIProvider, ScriptedProvider, make_provider


def test_resolve_model_precedence():
    cfg = SimConfig(provider="azure_openai", azure_deployment="default-dep", model_map={"gpt-56-ceres": "mapped-dep"}, role_models={"prompts": "role-dep"})
    assert cfg.resolve_model("prompts", "gpt-56-ceres") == "mapped-dep"              # explicit map wins
    assert cfg.resolve_model("prompts", "GPT-56-CERES") == "mapped-dep"              # case-insensitive
    assert cfg.resolve_model("prompts", "unknown") == "role-dep"                     # then role override
    assert cfg.resolve_model("orchestrator", "GPT41") == "default-dep"               # then default deployment
    assert cfg.resolve_model("prompts", "gpt-56-ceres", {"*": "bench-dep"}) == "bench-dep"       # bench override beats everything
    assert cfg.resolve_model("prompts", "gpt-56-ceres", {"gpt-56-ceres": "x"}) == "x"
    assert cfg.resolve_model("prompts", "gpt-56-ceres", {"prompt:Formatter": "target", "*": "other"}, "prompt:Formatter") == "target"


def test_load_config_rejects_missing_credentials(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for k in ("AZURE_OPENAI_ENDPOINT", "AZURE_OPENAI_API_KEY", "AZURE_OPENAI_DEPLOYMENT", "OPENAI_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("SIM_LLM_PROVIDER", "azure_openai")
    with pytest.raises(ValueError, match="requires AZURE_OPENAI"):
        load_config(tmp_path)
    (tmp_path / ".env").write_text("SIM_LLM_PROVIDER=azure_openai\nAZURE_OPENAI_ENDPOINT=https://x.openai.azure.com\nAZURE_OPENAI_API_KEY=k\nAZURE_OPENAI_DEPLOYMENT=d\nSIM_MODEL_MAP={\"GPT41\": \"gpt-4.1\"}\n")
    monkeypatch.delenv("SIM_LLM_PROVIDER", raising=False)
    cfg = load_config(tmp_path)
    assert cfg.provider == "azure_openai" and cfg.model_map == {"GPT41": "gpt-4.1"} and cfg.default_model == "d"


def test_scripted_provider_rules_and_tool_pick():
    cfg = SimConfig()
    p = ScriptedProvider(cfg, scripts=[{"match": r"prompt:Classifier", "response": {"category": "Payroll"}}])
    r = p.chat([{"role": "user", "content": "classify this"}], role="prompts", label="prompt:Classifier", model_hint="gpt-56-ceres")
    assert r.json() == {"category": "Payroll"} and r.telemetry.model_hint == "gpt-56-ceres"
    tools = [{"type": "function", "function": {"name": "topic_Leave", "description": "Leave balance and vacation days", "parameters": {"type": "object", "properties": {}}}},
             {"type": "function", "function": {"name": "topic_Payroll", "description": "Salary and payslip", "parameters": {"type": "object", "properties": {}}}}]
    r = p.chat([{"role": "user", "content": "how many vacation days do I have"}], role="orchestrator", label="orchestration", tools=tools)
    assert r.tool_calls and r.tool_calls[0].name == "topic_Leave" and r.telemetry.finish_reason == "tool_calls"
    r = p.chat([{"role": "system", "content": 'Return ONLY valid JSON: {"subject": "<string>", "isUrgent": "<bool>", "languageCode": "<ISO>"}'},
                {"role": "user", "content": "x"}], role="prompts", label="prompt:X")
    assert r.json() == {"subject": "sample", "isUrgent": False, "languageCode": "en"}


class _FakeStream:
    def __init__(self, chunks):
        self.chunks = chunks

    def __iter__(self):
        return iter(self.chunks)


def _chunk(content=None, tool=None, finish=None, usage=None):
    delta = SimpleNamespace(content=content, tool_calls=None)
    if tool:
        idx, cid, name, args = tool
        delta.tool_calls = [SimpleNamespace(index=idx, id=cid, function=SimpleNamespace(name=name, arguments=args))]
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason=finish)], usage=usage)


def test_openai_provider_streams_text_and_measures_ttft(monkeypatch):
    cfg = SimConfig(provider="openai", openai_api_key="k", openai_model="m")
    p = OpenAIProvider(cfg)
    assert p.client.max_retries == 0
    captured = {}

    def fake_create(**kwargs):
        captured.update(kwargs)
        return _FakeStream([_chunk("Hel"), _chunk("lo"), _chunk(finish="stop"), SimpleNamespace(choices=[], usage=SimpleNamespace(prompt_tokens=10, completion_tokens=2))])
    monkeypatch.setattr(p.client.chat.completions, "create", fake_create)
    r = p.chat([{"role": "user", "content": "hi"}], role="prompts", label="prompt:X", model_hint="gpt-56-ceres", temperature=0.2, json_mode=True)
    assert r.text == "Hello" and r.telemetry.finish_reason == "stop"
    assert r.telemetry.prompt_tokens == 10 and r.telemetry.completion_tokens == 2
    assert r.telemetry.ttft_ms is not None and r.telemetry.ttft_ms <= r.telemetry.latency_ms
    assert captured["model"] == "m" and captured["stream"] is True and captured["response_format"] == {"type": "json_object"} and captured["temperature"] == 0.2


def test_openai_provider_accumulates_tool_calls_and_errors(monkeypatch):
    cfg = SimConfig(provider="openai", openai_api_key="k", openai_model="m", model_map={"GPT41": "gpt-4.1"})
    p = OpenAIProvider(cfg)

    def fake_create(**kwargs):
        assert kwargs["model"] == "gpt-4.1" and kwargs["tool_choice"] == "auto"
        return _FakeStream([_chunk(tool=(0, "call_1", "topic_Help", '{"q":')), _chunk(tool=(0, None, "", ' "x"}')), _chunk(finish="tool_calls")])
    monkeypatch.setattr(p.client.chat.completions, "create", fake_create)
    r = p.chat([{"role": "user", "content": "help"}], role="orchestrator", label="orchestration", model_hint="GPT41",
               tools=[{"type": "function", "function": {"name": "topic_Help", "parameters": {"type": "object", "properties": {}}}}])
    assert r.tool_calls[0].id == "call_1" and r.tool_calls[0].name == "topic_Help" and r.tool_calls[0].arguments == {"q": "x"}

    def boom(**kwargs):
        raise RuntimeError("deployment not found")
    monkeypatch.setattr(p.client.chat.completions, "create", boom)
    r = p.chat([{"role": "user", "content": "hi"}], role="prompts", label="prompt:X")
    assert r.text == "" and "deployment not found" in r.telemetry.error


def test_make_provider_selects_by_config():
    assert isinstance(make_provider(SimConfig(provider="scripted")), ScriptedProvider)
    assert isinstance(make_provider(SimConfig(provider="openai", openai_api_key="k")), OpenAIProvider)
    with pytest.raises(ValueError, match="Unsupported"):
        make_provider(SimConfig(provider="unknown"))


def test_foundry_configuration_and_workspace_precedence(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    ws = tmp_path / "ws"
    ws.mkdir()
    (tmp_path / ".env").write_text("SIM_LLM_PROVIDER=scripted\n", encoding="utf-8")
    (ws / ".env").write_text("SIM_LLM_PROVIDER=anthropic_foundry\nANTHROPIC_FOUNDRY_RESOURCE=resource\n"
                             "ANTHROPIC_FOUNDRY_API_KEY=example\nANTHROPIC_FOUNDRY_MODEL=deployment\n", encoding="utf-8")
    monkeypatch.delenv("SIM_LLM_PROVIDER", raising=False)
    cfg = load_config(ws)
    assert cfg.provider == "anthropic_foundry" and cfg.default_model == "deployment"
    assert isinstance(make_provider(cfg), AnthropicFoundryProvider)
    monkeypatch.setenv("SIM_MODEL_MAP", "{broken")
    with pytest.raises(ValueError, match="SIM_MODEL_MAP"):
        load_config(ws)


def test_multi_provider_routes_by_prefix_and_records_qualified_model(monkeypatch):
    from copilot_sim.runtime.llm import LLMResult, LLMTelemetry, RoutingProvider

    class Fake:
        def __init__(self, name):
            self.name, self.calls = name, []

        def chat(self, messages, **kw):
            self.calls.append(kw["model_override"])
            return LLMResult(text=self.name, telemetry=LLMTelemetry(role="prompts", label="p", model_hint="", model=kw["model_override"]["*"], provider=self.name))

    cfg = SimConfig(provider="multi", primary_provider="azure_openai", azure_endpoint="https://e", azure_api_key="k", azure_deployment="gpt-4.1",
                    foundry_base_url="https://f", foundry_api_key="k", foundry_model="claude")
    assert cfg.default_model == "azure_openai:gpt-4.1"
    router = RoutingProvider(cfg)
    router._providers = {"azure_openai": Fake("azure_openai"), "anthropic_foundry": Fake("anthropic_foundry")}
    r = router.chat([{"role": "user", "content": "x"}], role="prompts", label="prompt:A", model_override={"prompt:A": "anthropic_foundry:claude"})
    assert r.text == "anthropic_foundry" and r.telemetry.model == "anthropic_foundry:claude"
    assert router._providers["anthropic_foundry"].calls == [{"*": "claude"}]
    r = router.chat([{"role": "user", "content": "x"}], role="prompts", label="prompt:A")
    assert r.text == "azure_openai" and r.telemetry.model == "azure_openai:gpt-4.1"
    r = router.chat([{"role": "user", "content": "x"}], role="prompts", label="prompt:A", model_override={"*": "other-deployment"})
    assert r.telemetry.model == "azure_openai:other-deployment"


def test_multi_provider_reports_missing_credentials_as_call_error():
    from copilot_sim.runtime.llm import RoutingProvider
    cfg = SimConfig(provider="multi", primary_provider="azure_openai", azure_endpoint="https://e", azure_api_key="k", azure_deployment="d")
    r = RoutingProvider(cfg).chat([{"role": "user", "content": "x"}], role="prompts", label="p", model_override={"*": "anthropic_foundry:claude"})
    assert r.text == "" and "ANTHROPIC_FOUNDRY" in r.telemetry.error and r.telemetry.model == "anthropic_foundry:claude"


def test_multi_config_requires_valid_primary(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for key in ("AZURE_OPENAI_ENDPOINT", "AZURE_OPENAI_API_KEY", "AZURE_OPENAI_DEPLOYMENT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("SIM_LLM_PROVIDER", "multi")
    monkeypatch.setenv("SIM_PRIMARY_PROVIDER", "nonsense")
    with pytest.raises(ValueError, match="SIM_PRIMARY_PROVIDER"):
        load_config(tmp_path)
    monkeypatch.setenv("SIM_PRIMARY_PROVIDER", "azure_openai")
    with pytest.raises(ValueError, match="requires AZURE_OPENAI"):
        load_config(tmp_path)


def test_foundry_streams_text_tools_usage_and_converts_messages(monkeypatch):
    captured = {}
    final = SimpleNamespace(
        stop_reason="tool_use", usage=SimpleNamespace(input_tokens=12, output_tokens=4),
        content=[SimpleNamespace(type="text", text="Hello"),
                 SimpleNamespace(type="tool_use", id="call1", name="lookup", input={"q": "x"})])

    class Stream:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def __iter__(self):
            return iter([SimpleNamespace(type="content_block_delta", delta=SimpleNamespace(type="text_delta"))])

        def get_final_message(self):
            return final

    def stream(**kwargs):
        import inspect
        inspect.signature(provider.client.messages.stream).bind(**kwargs)   # arguments must be accepted by the real SDK
        captured.update(kwargs)
        return Stream()

    cfg = SimConfig(provider="anthropic_foundry", foundry_base_url="https://example.invalid/anthropic",
                    foundry_api_key="example", foundry_model="default")
    provider = AnthropicFoundryProvider(cfg)
    monkeypatch.setattr(provider.client.messages, "stream", stream)
    result = provider.chat([
        {"role": "system", "content": "system"},
        {"role": "user", "content": [{"type": "text", "text": "see"},
                                     {"type": "image_url", "image_url": {"url": "data:image/png;base64,YQ=="}}]},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "c", "function": {"name": "lookup", "arguments": '{"q":"x"}'}}]},
        {"role": "tool", "tool_call_id": "c", "content": "found"},
    ], role="prompts", label="prompt:Formatter", model_override={"prompt:Formatter": "candidate"}, temperature=0,
       tools=[{"function": {"name": "lookup", "description": "find", "parameters": {"type": "object"}}}])
    assert result.text == "Hello" and result.tool_calls[0].arguments == {"q": "x"}
    assert result.telemetry.provider == "anthropic_foundry" and result.telemetry.prompt_tokens == 12
    assert result.telemetry.ttft_ms is not None
    assert captured["model"] == "candidate" and captured["system"] == "system"
    assert captured["messages"][0]["content"][1]["source"]["media_type"] == "image/png"
    assert captured["messages"][1]["content"][0]["type"] == "tool_use"
    assert captured["messages"][2]["content"][0]["type"] == "tool_result"
    assert captured["tools"][0]["input_schema"] == {"type": "object"}

    def fail(**kwargs):
        raise RuntimeError("deployment unavailable")
    monkeypatch.setattr(provider.client.messages, "stream", fail)
    failed = provider.chat([{"role": "user", "content": "x"}], role="prompts", label="p")
    assert "deployment unavailable" in failed.telemetry.error and failed.telemetry.ttft_ms is None


def test_foundry_sdk_stream_over_mock_http():
    import anthropic
    import httpx2

    events = [
        {"type": "message_start", "message": {"id": "m", "type": "message", "role": "assistant", "model": "deployment",
         "content": [], "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 10, "output_tokens": 0}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "hello"}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 2}},
        {"type": "message_stop"},
    ]
    body = "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events)

    def handle(request):
        assert str(request.url) == "https://example.invalid/anthropic/v1/messages"
        assert request.headers["api-key"] == "test-key"
        payload = json.loads(request.content)
        assert payload["model"] == "deployment" and payload["stream"] is True
        return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=body)

    cfg = SimConfig(provider="anthropic_foundry", foundry_base_url="https://example.invalid/anthropic",
                    foundry_api_key="test-key", foundry_model="deployment")
    provider = AnthropicFoundryProvider(cfg)
    provider.client = anthropic.AnthropicFoundry(api_key="test-key", base_url=cfg.foundry_base_url, max_retries=0,
                                                  http_client=httpx2.Client(transport=httpx2.MockTransport(handle)))
    result = provider.chat([{"role": "user", "content": "hello"}], role="prompts", label="prompt:test")
    assert result.telemetry.error is None
    assert result.text == "hello" and result.telemetry.prompt_tokens == 10 and result.telemetry.completion_tokens == 2
    assert result.telemetry.ttft_ms is not None

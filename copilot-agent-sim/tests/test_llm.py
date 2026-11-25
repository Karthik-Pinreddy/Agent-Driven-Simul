"""LLM provider layer: model resolution, scripted provider, and the OpenAI streaming path with a fake client."""
from types import SimpleNamespace

from copilot_sim.runtime.config import SimConfig, load_config
from copilot_sim.runtime.llm import OpenAIProvider, ScriptedProvider, make_provider


def test_resolve_model_precedence():
    cfg = SimConfig(provider="azure_openai", azure_deployment="default-dep", model_map={"gpt-56-ceres": "mapped-dep"}, role_models={"prompts": "role-dep"})
    assert cfg.resolve_model("prompts", "gpt-56-ceres") == "mapped-dep"              # explicit map wins
    assert cfg.resolve_model("prompts", "GPT-56-CERES") == "mapped-dep"              # case-insensitive
    assert cfg.resolve_model("prompts", "unknown") == "role-dep"                     # then role override
    assert cfg.resolve_model("orchestrator", "GPT41") == "default-dep"               # then default deployment
    assert cfg.resolve_model("prompts", "gpt-56-ceres", {"*": "bench-dep"}) == "bench-dep"       # bench override beats everything
    assert cfg.resolve_model("prompts", "gpt-56-ceres", {"gpt-56-ceres": "x"}) == "x"


def test_load_config_falls_back_to_scripted_without_credentials(tmp_path, monkeypatch):
    for k in ("AZURE_OPENAI_ENDPOINT", "AZURE_OPENAI_API_KEY", "AZURE_OPENAI_DEPLOYMENT", "OPENAI_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("SIM_LLM_PROVIDER", "azure_openai")
    cfg = load_config(tmp_path)
    assert cfg.provider == "scripted" and "_fallback_reason" in cfg.role_models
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

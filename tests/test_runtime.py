"""Flow engine, dialog engine / orchestrator, scenarios bench, workspace generation and HTTP API — all offline."""
import json

import pytest
from fastapi.testclient import TestClient

from copilot_sim.runtime.trace import Trace


# --------------------------------------------------------------------------- flows

def _flow(rt, name):
    return next(f for f in rt.blueprint.flows if f.name == name)


def test_workday_flow_runs_token_then_api_and_maps_response(hpe_runtime):
    rt = hpe_runtime
    tr = Trace()
    res = rt.agent.flows.run(_flow(rt, "HRPC_Workday_GetEmployeeProfileDetails"), {"text": "alex@example.com", "text_1": "Alex", "text_2": "T", "text_3": "s", "text_4": "u"}, tr)
    assert res.status == "Succeeded"
    assert res.outputs["ismanager"] is True
    assert res.outputs["workdaydetailsfetchissuccessful"] == "true"
    urls = [h["url"] for h in tr.http_calls]
    assert any("oauth2/v2.0/token" in u for u in urls) and any("/api/workday/employee" in u for u in urls)
    assert all(h["via"] == "mock" for h in tr.http_calls)
    names = [a["name"] for a in res.actions]
    assert "Try" in names and "Respond_to_the_agent" in names


def test_flow_try_catch_handles_upstream_failure(hpe_runtime):
    rt = hpe_runtime
    rt.registry.add_fault(dependency="ev-azure-apibaseurl", path_regex="/api/workday", variant="server_error")
    tr = Trace()
    res = rt.agent.flows.run(_flow(rt, "HRPC_Workday_GetEmployeeProfileDetails"), {"text": "alex@example.com"}, tr)
    # The flow's Response sits inside Try, so an upstream 500 skips it, runs Catch (error telemetry) which ends with
    # Terminate(Failed) — exactly what the real flow does, and what sends the topic to the agent's OnError handler.
    assert res.status == "Failed"
    statuses = {a["name"]: a["status"] for a in res.actions}
    assert statuses["Try"] == "Failed" and statuses["Catch"] == "Succeeded" and statuses["Terminate"] == "Terminated"
    assert "Respond_to_the_agent" not in statuses
    assert any(h["status"] == 500 and "/api/workday" in h["url"] for h in tr.http_calls)
    assert any("/api/telemetry/power-automate-error" in h["url"] for h in tr.http_calls)


def test_flow_with_prompts_calls_model_per_prompt(hpe_runtime):
    rt = hpe_runtime
    tr = Trace()
    res = rt.agent.flows.run(_flow(rt, "HRPC_DiversedIntentClassifier"),
                             {"text": "how do I apply for leave", "text_1": "how do I apply for leave", "text_2": "", "text_3": "TEAM_MEMBER", "text_4": "INDIA", "text_5": "leave"}, tr)
    assert res.status == "Succeeded"
    assert len(tr.llm_calls) == 3
    labels = {c["label"] for c in tr.llm_calls}
    assert labels == {"prompt:HRPC_DiversedIntentCategoryPrompt", "prompt:HRPC_QueryRoleCountryDetector", "prompt:HRPC_FollowUp_And_NewQuestion"}
    assert all(c["model_hint"] == "gpt-56-ceres" for c in tr.llm_calls)
    assert "category" in res.outputs


def test_all_hpe_flows_execute_without_crashing(hpe_runtime):
    rt = hpe_runtime
    for f in rt.blueprint.flows:
        props = f.input_schema.get("properties") or {}
        inputs = {k: ("true" if v.get("type") == "boolean" else 1 if v.get("type") in ("number", "integer") else f"sample {k}") for k, v in props.items()}
        res = rt.agent.flows.run(f, inputs, Trace())
        assert res.status in ("Succeeded", "Failed"), f.name
        assert isinstance(res.actions, list)


def test_scripted_prompt_output_shape(hpe_runtime):
    rt = hpe_runtime
    prompt = rt.blueprint.prompts[0]
    out = rt.agent.prompts.run(prompt, {i.name: "value" for i in prompt.inputs}, Trace())
    assert out["responsev2"]["operationStatus"] == "Success"
    assert isinstance(out["responsev2"]["predictionOutput"]["text"], str)
    assert out["telemetry"]["provider"] == "scripted"
    assert "output_text" not in out["telemetry"]
    rt.config.capture_prompt_outputs = True
    captured = rt.agent.prompts.run(prompt, {i.name: "value" for i in prompt.inputs}, Trace())
    assert captured["telemetry"]["output_text"] == captured["responsev2"]["predictionOutput"]["text"]


# --------------------------------------------------------------------------- dialog engine

def test_conversation_start_runs_greeting_and_workday_flow(hpe_runtime):
    conv, start = hpe_runtime.agent.start()
    assert start.topic_path[:3] == ["Conversation Start", "Greeting", "Get Employee Profile details Workday"]
    assert any("People Care HR AI Agent" in m.text for m in start.messages)
    assert start.trace.summary()["http_calls"] == 2
    assert conv.global_vars.get("Audience") in ("HR_PROFESSIONAL", "PEOPLE_LEADER", "TEAM_MEMBER")
    assert conv.pending is None


def test_trigger_phrase_routes_to_topic(hpe_runtime):
    conv, _ = hpe_runtime.agent.start()
    r = hpe_runtime.agent.send(conv, "thank you")
    assert "Thank you" in r.topic_path
    assert "welcome" in r.text().lower()


def test_help_topic_logs_through_flow(hpe_runtime):
    conv, _ = hpe_runtime.agent.start()
    r = hpe_runtime.agent.send(conv, "help")
    assert "Help" in r.topic_path
    assert "People Care HR AI Agent" in r.text()
    assert any("HRPC_Log" in s["name"] for sp in r.trace.to_dict()["spans"] for s in _flatten(sp))


def test_card_prompt_pauses_and_accepts_submission(hpe_runtime):
    agent = hpe_runtime.agent
    conv, _ = agent.start()
    r = agent.send(conv, "Someone is harassing me at work")
    assert "Open line" in r.topic_path
    assert conv.pending is not None and conv.pending_pause.kind == "card"
    assert any(m.attachments for m in r.messages)
    fields = next(m.meta.get("fields") for m in r.messages if m.attachments)
    r2 = agent.send(conv, "", value={f: "yes" for f in fields})
    assert conv.pending_pause is None or conv.pending_pause.kind != "card" or r2.messages


def test_interruption_while_card_pending_routes_long_message(hpe_runtime):
    agent = hpe_runtime.agent
    conv, _ = agent.start()
    agent.send(conv, "Someone is harassing me at work")
    assert conv.pending_pause.kind == "card"
    r = agent.send(conv, "I need help with a policy question about my leave balance")
    assert r.text()                                             # routed instead of swallowed by the card
    assert any(s["kind"] == "interruption" for sp in r.trace.to_dict()["spans"] for s in _flatten(sp))


def test_goodbye_ends_conversation(hpe_runtime):
    agent = hpe_runtime.agent
    conv, _ = agent.start()
    r = agent.send(conv, "bye")
    assert "Goodbye" in r.topic_path
    # Goodbye asks the survey question or ends; either way the next start works.
    conv2, start2 = agent.start()
    assert conv2.id != conv.id and start2.messages


def test_flow_failure_is_routed_to_on_error_topic_not_crash(hpe_runtime):
    rt = hpe_runtime
    rt.registry.add_fault(dependency="ev-azure-apibaseurl", variant="server_error")
    conv, start = rt.agent.start()
    assert isinstance(start.messages, list)
    assert any("Unhandled runtime error" in w or "failed" in w.lower() for w in start.trace.warnings)
    r = rt.agent.send(conv, "help")
    assert isinstance(r.messages, list)


def test_generative_agent_without_topics_uses_tools_and_knowledge(it_runtime):
    agent = it_runtime.agent
    conv, _ = agent.start()
    r = agent.send(conv, "Is the VPN service available?")
    assert r.text()
    assert r.trace.llm_calls and r.trace.llm_calls[0]["role"] == "orchestrator"
    assert "VPN" in r.text() or any(c["role"] == "knowledge" for c in r.trace.llm_calls)


def test_model_override_is_recorded_in_telemetry(it_runtime):
    agent = it_runtime.agent
    conv, _ = agent.start(model_override={"*": "my-candidate"})
    r = agent.send(conv, "Please send an email to IT about my laptop issue description")
    # scripted provider ignores the override for execution but the agent passes it through the call chain
    assert conv.model_override == {"*": "my-candidate"}
    assert r.trace.llm_calls


def _flatten(span):
    yield span
    for c in span.get("children", []):
        yield from _flatten(c)


# --------------------------------------------------------------------------- scenarios / bench

def test_bench_runs_variants_with_faults_and_reports(hpe_runtime, tmp_path):
    from copilot_sim.scenarios.runner import ScenarioSet, ConversationScenario, Turn, Variant, run_bench, write_report
    scen = ScenarioSet(name="t", conversations=[ConversationScenario("c", [
        Turn(user="help", expect={"topic": "Help", "contains": ["People Care"], "max_latency_ms": 10000}),
        Turn(user="thanks", expect={"not_empty": True})])],
        variants=[Variant("baseline"), Variant("slow-cosmos", faults=[{"dependency": "ev-azure-apibaseurl", "path_regex": "/api/cosmos", "delay_ms": 0}]),
                  Variant("broken-cosmos", faults=[{"dependency": "ev-azure-apibaseurl", "path_regex": "/api/cosmos", "status": 500}])], repeat=2)
    report = run_bench(hpe_runtime, scen)
    s = report.summary()
    assert set(s) == {"baseline", "slow-cosmos", "broken-cosmos"}
    assert s["baseline"]["turns"] == 4 and s["baseline"]["checks"]["passed"] == s["baseline"]["checks"]["total"]
    assert s["broken-cosmos"]["warnings"] >= 1
    md = report.to_markdown()
    assert "Per-variant summary" in md and "| baseline |" in md
    jp, mp = write_report(report, tmp_path / "reports")
    saved = json.loads(jp.read_text(encoding="utf-8"))
    assert jp.exists() and mp.exists() and saved["summary"]
    assert saved["records"][0]["trace"]["http_calls"]
    assert saved["records"][0]["trace"]["spans"]
    assert not hpe_runtime.registry.faults                         # faults cleared after the run


def test_load_scenarios_yaml(tmp_path):
    from copilot_sim.scenarios.runner import load_scenarios
    p = tmp_path / "s.yaml"
    p.write_text("name: x\nrepeat: 3\nvariants:\n  - name: a\n    model_override: {'*': m}\nconversations:\n  - name: c\n    turns:\n      - user: hi\n      - user: bye\n        expect: {topic: Goodbye}\n", encoding="utf-8")
    s = load_scenarios(p)
    assert s.repeat == 3 and s.variants[0].model_override == {"*": "m"} and s.conversations[0].turns[1].expect == {"topic": "Goodbye"}


def test_bench_reports_unreached_target_faults_and_scripted_provider(hpe_runtime):
    from copilot_sim.scenarios.runner import ScenarioSet, ConversationScenario, Turn, Variant, run_bench
    scen = ScenarioSet(name="evidence", conversations=[ConversationScenario("c", [Turn(user="help")])],
                       variants=[Variant("baseline"), Variant("unreached", faults=[{"dependency": "ev-azure-apibaseurl", "path_regex": "/never"}])],
                       repeat=2, target_label="prompt:missing", require_real_provider=True)
    report = run_bench(hpe_runtime, scen)
    assert not report.to_dict()["valid"]
    assert any("scripted provider" in issue for issue in report.issues)
    assert sum("target model call" in issue for issue in report.issues) == 4
    assert sum("did not match" in issue for issue in report.issues) == 2
    assert report.fault_hits["unreached"] == [0]
    assert len(report.startups) == 4
    assert [r.variant for r in report.records] == ["baseline", "unreached", "unreached", "baseline"]
    assert "Offline simulation" in report.to_markdown()
    assert not hpe_runtime.registry.faults


def test_bench_rejects_bad_selection_and_checks_reviewed_json(hpe_runtime):
    from copilot_sim.scenarios.runner import ScenarioSet, ConversationScenario, Turn, Variant, run_bench, run_checks
    scen = ScenarioSet("x", [ConversationScenario("c", [Turn(user="help")])], [Variant("a")])
    with pytest.raises(ValueError, match="Unknown variants"):
        run_bench(hpe_runtime, scen, variants=["missing"])
    with pytest.raises(ValueError, match="at least 1"):
        run_bench(hpe_runtime, scen, repeat=0)
    invalid = ScenarioSet("x", [ConversationScenario("c", [Turn(user="help")])],
                          [Variant("a", faults=[{"depencency": "misspelled"}])])
    with pytest.raises(ValueError, match="invalid fault fields"):
        run_bench(hpe_runtime, invalid)
    assert run_checks({"json_equals": {"answer": 1}}, '{"answer":1}', {})[0]["ok"]
    assert not run_checks({"json_equals": {"answer": 1}}, '{"answer":2}', {})[0]["ok"]
    assert not run_checks({"json_equals": {"answer": 1}}, '{"answer":true}', {})[0]["ok"]
    assert not run_checks({"json": True}, '{"answer": NaN}', {})[0]["ok"]
    with pytest.raises(ValueError, match="Unknown expectation"):
        run_checks({"contains_al": "mistake"}, "text", {})


def test_bench_observes_and_reinstalls_faults(hpe_runtime):
    from copilot_sim.scenarios.runner import ScenarioSet, ConversationScenario, Turn, Variant, run_bench
    scen = ScenarioSet("fault", [ConversationScenario("c", [Turn(user="help")])],
                       [Variant("error", faults=[{"dependency": "ev-azure-apibaseurl", "path_regex": "/api/cosmos",
                                                  "status": 503, "remaining": 1}])], repeat=2)
    report = run_bench(hpe_runtime, scen)
    assert report.fault_hits["error"] == [2]
    assert not any("did not match" in issue for issue in report.issues)
    assert not hpe_runtime.registry.faults


def test_bench_checks_target_deployment_identity(it_runtime):
    from copilot_sim.scenarios.runner import ScenarioSet, ConversationScenario, Turn, Variant, run_bench
    it_runtime.provider.name = "openai"
    scen = ScenarioSet("identity", [ConversationScenario("c", [Turn(user="Is VPN available?")])],
                       [Variant("candidate", model_override={"orchestration": "candidate"})], target_label="orchestration")
    report = run_bench(it_runtime, scen)
    assert any("did not use configured deployment" in issue for issue in report.issues)


def test_prompt_output_check_requires_captured_successful_call():
    from copilot_sim.scenarios.runner import run_checks
    expect = {"prompt": {"label": "prompt:Formatter", "expect": {"json_equals": {"answer": 1}}}}
    data = {"trace": {"llm_calls": [{"label": "prompt:Formatter", "output_text": '{"answer":1}'}]}}
    assert all(c["ok"] for c in run_checks(expect, "", data))
    data["trace"]["llm_calls"][0].pop("output_text")
    assert not run_checks(expect, "", data)[0]["ok"]
    data["trace"]["llm_calls"][0]["output_text"] = '{"answer":2}'
    assert not run_checks(expect, "", data)[0]["ok"]


def test_bench_cost_is_unavailable_without_all_usage_and_prices():
    from copilot_sim.scenarios.runner import BenchReport, TurnRecord
    record = TurnRecord("v", "c", 0, 0, "x", "y", 1, 1, 0,
                        [{"model": "deployment", "prompt_tokens": 1000, "completion_tokens": 500}], [], [], [])
    report = BenchReport("s", "now", "openai", [{"name": "v"}], [record],
                         prices_usd_per_million={"deployment": {"input": 2, "output": 4}})
    assert report.summary()["v"]["estimated_cost_usd"] == 0.004
    record.llm_calls[0]["completion_tokens"] = None
    assert report.summary()["v"]["estimated_cost_usd"] is None
    assert report.summary()["v"]["unpriced_calls"] == 1


def test_latency_confidence_intervals_require_sufficient_samples():
    from copilot_sim.scenarios.runner import _pct
    assert "p95_ci95" not in _pct(list(range(19)), confidence=True)
    stats = _pct(list(range(20)), confidence=True)
    assert stats["n"] == 20
    assert stats["p50_ci95"][0] <= stats["p50"] <= stats["p50_ci95"][1]
    assert stats["p95_ci95"][0] <= stats["p95"] <= stats["p95_ci95"][1]


def test_bench_trace_flags_blocked_unmapped_and_fallback_routes():
    from copilot_sim.scenarios.runner import _trace_issues
    calls = [
        {"via": "mock", "matched": "d/known"},
        {"via": "mock", "matched": "d/fallback +fault:1"},
        {"via": "mock", "matched": "unmapped"},
        {"via": "blocked"},
        {"via": "mock-http"},
    ]
    assert len(_trace_issues({"http_calls": calls})) == 3


# --------------------------------------------------------------------------- workspace / env

def test_write_workspace_and_reload(tmp_path, hpe_export, monkeypatch):
    monkeypatch.setenv("SIM_LLM_PROVIDER", "scripted")
    from copilot_sim.env import write_workspace
    from copilot_sim.runtime.factory import load_runtime
    bp, out = write_workspace(hpe_export, tmp_path / "ws")
    for name in ("blueprint.json", "parameters.json", "docker-compose.yml", "plan.md", ".env", "scenarios/sample.yaml", "mocks/ev-azure-apibaseurl/routes.json", "user.json"):
        assert (out / name).exists(), name
    params = json.loads((out / "parameters.json").read_text())
    assert params["EV_Azure_APIBaseURL"] == "mock://ev-azure-apibaseurl"
    assert params["EV_Salesforce_PeopleCareURL"].startswith("mock://")      # URL-like values never leak to real hosts
    plan = (out / "plan.md").read_text(encoding="utf-8")
    assert "Mocked dependencies" in plan and "gpt-56-ceres" in plan
    compose = (out / "docker-compose.yml").read_text()
    assert "SIM_MOCK_BASE_URL: http://mocks:8090" in compose
    # Edited mock is picked up by the runtime
    routes = json.loads((out / "mocks/ev-azure-apibaseurl/routes.json").read_text(encoding="utf-8"))
    wd = next(r for r in routes["routes"] if r["sample_path"] == "/api/workday/employee")
    wd["response"]["body"]["worker_profile"]["cf_CPF_RPT_FormatText_Worker_LocationCountry_SM"] = "India"
    (out / "mocks/ev-azure-apibaseurl/routes.json").write_text(json.dumps(routes), encoding="utf-8")
    rt = load_runtime(out, sleep_in_mocks=False)
    conv, _ = rt.agent.start()
    assert conv.global_vars.get("Country") == "INDIA"
    with pytest.raises(FileExistsError):
        write_workspace(hpe_export, out)


# --------------------------------------------------------------------------- HTTP API

def test_http_api_end_to_end(hpe_workspace, hpe_runtime):
    from copilot_sim.server.app import create_app
    client = TestClient(create_app(hpe_workspace, hpe_runtime))
    assert client.get("/api/health").json()["ok"]
    info = client.get("/api/info").json()
    assert info["agent"]["name"] == "People Care HR AI agent" and info["topics"]
    c = client.post("/api/conversations", json={}).json()
    cid = c["conversation_id"]
    assert c["messages"]
    r = client.post(f"/api/conversations/{cid}/messages", json={"text": "help"}).json()
    assert "Help" in r["topics"] and r["trace"]["summary"]["http_calls"] >= 1
    f = client.post("/api/mocks/faults", json={"dependency": "ev-azure-apibaseurl", "path_regex": "/api/cosmos", "status": 503}).json()
    r2 = client.post(f"/api/conversations/{cid}/messages", json={"text": "help"}).json()
    assert any(h["status"] == 503 for h in r2["trace"]["http_calls"])
    assert client.delete("/api/mocks/faults", params={"id": f["id"]}).json()["ok"]
    journal = client.get("/api/mocks/requests").json()
    assert journal and "dependency" in journal[0]
    assert client.get("/").status_code == 200 and "Copilot Agent Simulator" in client.get("/").text
    assert client.get("/api/blueprint").json()["agent"]["name"]
    assert client.get(f"/api/conversations/{cid}").json()["turns"]


def test_mock_server_app(tmp_path, hpe_blueprint):
    from copilot_sim.mocks.generator import generate_mock_pack, write_mock_pack
    from copilot_sim.mocks.server import create_mock_app
    write_mock_pack(generate_mock_pack(hpe_blueprint), tmp_path / "mocks")
    client = TestClient(create_mock_app(tmp_path / "mocks"))
    assert client.get("/_admin/health").json()["dependencies"] == 2
    r = client.get("/_h/ev-azure-apibaseurl/api/workday/employee")
    assert r.status_code == 200 and r.json()["total"] == 1
    client.post("/_admin/faults", json={"dependency": "ev-azure-apibaseurl", "variant": "unauthorized"})
    assert client.get("/_h/ev-azure-apibaseurl/api/workday/employee").status_code == 401
    assert client.get("/_admin/requests").json()

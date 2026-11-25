"""Blueprint parsing against the two real exports."""
import json
import re

from copilot_sim.blueprint import load_blueprint
from copilot_sim.blueprint.loader import load_export


def test_loader_reads_zip(hpe_export):
    files = load_export(hpe_export)
    assert "solution.xml" in files
    assert any(k.endswith("/bot.xml") for k in files)


def test_hpe_agent_settings(hpe_blueprint):
    a = hpe_blueprint.agent
    assert a.name == "People Care HR AI agent"
    assert a.orchestration == "generative"
    assert a.model_hint == "GPT41"
    assert a.authentication_mode == "integrated"
    assert len(a.instructions) > 1000
    assert {s["text"] for s in a.conversation_starters} >= {"Hi", "help"}


def test_hpe_topics_and_triggers(hpe_blueprint):
    bp = hpe_blueprint
    assert len(bp.topics) == 35
    greeting = bp.topic("Greeting")
    assert greeting is not None
    assert greeting.trigger.kind == "OnRecognizedIntent"
    assert "Hello" in greeting.trigger.trigger_queries
    assert "SendActivity" in greeting.node_kinds and "BeginDialog" in greeting.node_kinds
    kinds = {t.trigger.kind for t in bp.topics}
    assert {"OnConversationStart", "OnUnknownIntent", "OnActivity", "OnRedirect", "OnError"} <= kinds
    assert bp.topic("cr4fe_HPEHRPeopleCareAgent.topic.Greeting") is greeting


def test_hpe_flows(hpe_blueprint):
    bp = hpe_blueprint
    assert len(bp.flows) == 13
    wd = next(f for f in bp.flows if f.name == "HRPC_Workday_GetEmployeeProfileDetails")
    assert wd.trigger_kind == "Skills"
    assert "text" in wd.input_schema["properties"]
    assert {"ismanager", "ishr", "country"} <= set(wd.output_schema)
    calls = {c.action_name: c for c in wd.http_calls}
    emp = next(c for c in calls.values() if "/api/workday/employee" in c.path_template)
    assert emp.host == "<param:EV_Azure_APIBaseURL>"
    assert emp.response_schema is not None            # ParseJson schema was linked to the HTTP call
    token = next(c for c in calls.values() if "oauth2" in c.path_template)
    assert token.host == "login.microsoftonline.com"
    assert "access_token" in token.response_paths
    assert bp.flow(wd.id.upper()) is wd                # id lookup is case-insensitive


def test_hpe_prompt_calls_resolve_to_prompts(hpe_blueprint):
    bp = hpe_blueprint
    assert len(bp.prompts) == 7
    assert all(p.model_type == "gpt-56-ceres" for p in bp.prompts)
    classifier = next(f for f in bp.flows if f.name == "HRPC_DiversedIntentClassifier")
    assert len(classifier.prompt_calls) == 3
    for call in classifier.prompt_calls:
        prompt = bp.prompt(call.ai_model_id)
        assert prompt is not None, call.ai_model_id
        assert call.input_bindings                      # item/requestv2/<input> → <input>
        assert all("/" not in k for k in call.input_bindings)
    p = bp.prompt(classifier.prompt_calls[0].ai_model_id)
    assert "{{" in p.template() and p.inputs


def test_hpe_environment_variables(hpe_blueprint):
    names = {v.display_name for v in hpe_blueprint.environment_variables}
    assert {"EV_Azure_APIBaseURL", "EV_Azure_TenantId", "EV_Salesforce_PeopleCareURL"} <= names
    sf = hpe_blueprint.env_var("EV_Salesforce_PeopleCareURL")
    assert sf.current_value and sf.current_value.startswith("https://")
    base = hpe_blueprint.env_var("EV_Azure_APIBaseURL")
    assert base.used_by_flows


def test_hpe_dependencies(hpe_blueprint):
    deps = {d.id: d for d in hpe_blueprint.dependencies}
    api = deps["ev-azure-apibaseurl"]
    assert api.kind == "http" and len(api.routes) >= 10
    paths = {r.sample_path for r in api.routes}
    assert "/api/workday/employee" in paths and "/api/erag/retrieval" in paths
    assert deps["login-microsoftonline-com"].kind == "identity"
    assert deps["ai-builder-prompts"].mockable is False
    assert any(d.kind == "knowledge" for d in hpe_blueprint.dependencies)


def test_hpe_models_in_use_and_notes(hpe_blueprint):
    models = hpe_blueprint.models_in_use()
    assert "GPT41" in models and "gpt-56-ceres" in models
    assert len(models["gpt-56-ceres"]) == 7
    assert hpe_blueprint.assumptions and hpe_blueprint.limitations


def test_it_support_agent(it_blueprint):
    bp = it_blueprint
    assert bp.agent.name == "test agent"
    assert bp.agent.model_hint == "Auto"
    assert "IT Support Agent" in bp.agent.instructions
    assert bp.topics == []
    kinds = {t.kind for t in bp.tools}
    assert {"WorkflowTool", "McpTool", "IQCapability"} <= kinds
    wf = next(t for t in bp.tools if t.kind == "WorkflowTool")
    assert wf.flow_id and bp.flow(wf.flow_id) is not None
    assert [i.display_name for i in wf.inputs] == ["EmployeeEmail", "IssueDescription"]
    assert len(bp.knowledge) == 1 and bp.knowledge[0].content_text and "VPN" in bp.knowledge[0].content_text
    flow = bp.flows[0]
    assert any(c.host == "<connector:shared_office365>" for c in flow.http_calls)   # Outlook connector surfaced as a dependency
    assert any(d.kind == "connector" and "office365" in d.id for d in bp.dependencies)


def test_blueprint_is_json_serialisable(hpe_blueprint):
    s = json.dumps(hpe_blueprint.to_dict(), default=str)
    assert len(s) > 100_000


def test_every_topic_expression_parses(hpe_blueprint):
    from copilot_sim.expr.powerfx import parse
    exprs = set()

    def walk(n):
        if isinstance(n, dict):
            for v in n.values():
                walk(v)
        elif isinstance(n, list):
            for v in n:
                walk(v)
        elif isinstance(n, str) and n.lstrip().startswith("="):
            exprs.add(n.strip()[1:])
    for t in hpe_blueprint.topics:
        walk(t.actions)
    assert len(exprs) > 250
    for e in exprs:
        parse(e)


def test_every_flow_expression_parses(hpe_blueprint):
    from copilot_sim.expr.wdl import _parse
    exprs = set()

    def walk(n):
        if isinstance(n, dict):
            for v in n.values():
                walk(v)
        elif isinstance(n, list):
            for v in n:
                walk(v)
        elif isinstance(n, str):
            if n.startswith("@") and not n.startswith(("@{", "@@")):
                exprs.add(n[1:])
            i = 0
            while (j := n.find("@{", i)) >= 0:
                k, depth, in_str = j + 2, 1, False
                while k < len(n) and depth:
                    c = n[k]
                    if c == "'":
                        in_str = not in_str
                    elif not in_str:
                        depth += (c == "{") - (c == "}")
                    k += 1
                exprs.add(n[j + 2:k - 1])
                i = k
    for f in hpe_blueprint.flows:
        walk(f.definition)
    assert len(exprs) > 250
    for e in exprs:
        _parse(e.strip())

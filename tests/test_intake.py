"""Diagram intake: parsing, heuristic + LLM extraction, synthesis into a runnable export, portal upload."""
import io
import json
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from copilot_sim.intake import is_solution_export, resynthesize, run_intake
from copilot_sim.intake.diagram import read_drawio, read_inputs, read_mermaid, read_vsdx
from copilot_sim.intake.extract import extract_spec, heuristic_spec
from copilot_sim.intake.spec import clean_label, extract_model_name, guess_node_role, normalize, validate
from copilot_sim.intake.synthesize import synthesize_export
from copilot_sim.runtime.llm import LLMResult, LLMTelemetry

FIXTURES = Path(__file__).parent / "fixtures"


# --------------------------------------------------------------------------- parsing

def test_drawio_graph():
    g = read_drawio((FIXTURES / "hr_agent.drawio").read_bytes(), "hr_agent.drawio")
    labels = {n.label for n in g.nodes}
    assert "Workday API" in labels and "Topic: Leave Balance" in labels
    assert len(g.edges) == 11
    e = next(e for e in g.edges if "workday/employee" in e.label)
    assert g.label(e.source) == "Flow: Get Employee Profile"


def test_drawio_compressed_diagram_is_inflated():
    import base64, urllib.parse, zlib
    inner = '<mxGraphModel><root><mxCell id="0"/><mxCell id="1" parent="0"/><mxCell id="a" value="Agent X" vertex="1" parent="1"/><mxCell id="b" value="Workday API" vertex="1" parent="1"/><mxCell id="e" edge="1" source="a" target="b" value="GET /x"/></root></mxGraphModel>'
    comp = zlib.compressobj(9, zlib.DEFLATED, -15)
    payload = base64.b64encode(comp.compress(urllib.parse.quote(inner, safe="").encode()) + comp.flush()).decode()
    xml = f'<mxfile><diagram id="d" name="p">{payload}</diagram></mxfile>'
    g = read_drawio(xml.encode())
    assert {n.label for n in g.nodes} == {"Agent X", "Workday API"} and g.edges[0].label == "GET /x"


def test_mermaid_graph():
    g = read_mermaid((FIXTURES / "it_helpdesk.mmd").read_text(encoding="utf-8"), "it_helpdesk.mmd")
    labels = {n.label for n in g.nodes}
    assert "SharePoint IT FAQ knowledge" in labels and "Log Analytics" in labels      # [( )] shapes stripped
    assert any(e.label == "GET /api/status/{service}" for e in g.edges)
    assert any(e.label == "generative answers" for e in g.edges)


def test_vsdx_graph(tmp_path):
    ns = "http://schemas.microsoft.com/office/visio/2012/main"
    page = f"""<PageContents xmlns="{ns}"><Shapes>
      <Shape ID="1" NameU="Process"><Text>Copilot Agent</Text><Section N="Geometry"/></Shape>
      <Shape ID="2" NameU="Process"><Text>Salesforce API</Text><Section N="Geometry"/></Shape>
      <Shape ID="3" NameU="Dynamic connector"><Text>POST /case</Text></Shape></Shapes>
      <Connects><Connect FromSheet="3" FromCell="BeginX" ToSheet="1"/><Connect FromSheet="3" FromCell="EndX" ToSheet="2"/></Connects></PageContents>"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("visio/pages/page1.xml", page)
    g = read_vsdx(buf.getvalue(), "a.vsdx")
    assert {n.label for n in g.nodes} == {"Copilot Agent", "Salesforce API"}
    assert len(g.edges) == 1 and g.edges[0].label == "POST /case"


def test_read_inputs_collects_images_and_text(tmp_path):
    (tmp_path / "d.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (tmp_path / "notes.md").write_text("The agent uses GPT-4o.", encoding="utf-8")
    inp = read_inputs([tmp_path / "d.png", tmp_path / "notes.md", FIXTURES / "it_helpdesk.mmd"], notes="hello")
    assert len(inp.images) == 1 and inp.images[0][1] == "image/png"
    assert any(n == "notes.md" for n, _ in inp.texts) and inp.has_structure and inp.notes == "hello"


ARROW_NOTES = """HR Agent architecture
- Employee (Teams) -> HR Copilot Agent (GPT-4.1)
- HR Copilot Agent -> Topic: Leave Balance
- Topic: Leave Balance -> Flow: Get Profile -> Workday API: GET /api/workday/employee/{email}
Flow: Get Profile calls Entra ID (POST /oauth2/v2.0/token)
HR Copilot Agent -> SharePoint HR Policies (knowledge)
Topic: Create Case -> Flow: Create Case -> Salesforce [POST /api/case]
Flow: Create Case -> AI Builder Prompt: Case Summary (gpt-4o)
"""


def test_text_arrow_notation_parses_offline(tmp_path, monkeypatch):
    from copilot_sim.intake.diagram import read_text_graph
    g = read_text_graph(ARROW_NOTES)
    labels = {n.label for n in g.nodes}
    assert "Topic: Leave Balance" in labels and "Flow: Create Case" in labels and "Topic: Create Case" in labels
    assert "HR Copilot Agent (GPT-4.1)" in labels and "HR Copilot Agent" not in labels          # merged
    assert any(e.label == "GET /api/workday/employee/{email}" for e in g.edges)
    assert any(e.label == "POST /oauth2/v2.0/token" for e in g.edges) and any(e.label == "POST /api/case" for e in g.edges)
    (tmp_path / "arch.md").write_text(ARROW_NOTES, encoding="utf-8")
    spec = extract_spec(read_inputs([tmp_path / "arch.md"]), None)
    assert spec["agent"]["model"] == "GPT-4.1" and {s["name"] for s in spec["systems"]} == {"Workday API", "Entra ID", "Salesforce"}
    assert {f["name"] for f in spec["flows"]} == {"Get Profile", "Create Case"}
    assert next(f for f in spec["flows"] if f["name"] == "Create Case")["prompts"] == ["Case Summary"]
    # notes typed into the upload form work the same way
    spec2 = extract_spec(read_inputs([], notes=ARROW_NOTES), None)
    assert spec2["agent"]["name"] == "HR Copilot Agent"


def test_drawio_svg_export_is_parsed(tmp_path):
    import html as _html
    inner = '<mxfile><diagram id="d" name="p"><mxGraphModel><root><mxCell id="0"/><mxCell id="1" parent="0"/><mxCell id="a" value="Agent" vertex="1" parent="1"/><mxCell id="b" value="Workday API" vertex="1" parent="1"/><mxCell id="e" edge="1" source="a" target="b" value="GET /x"/></root></mxGraphModel></diagram></mxfile>'
    svg = f'<svg xmlns="http://www.w3.org/2000/svg" content="{_html.escape(inner, quote=True)}"><g/></svg>'
    (tmp_path / "d.svg").write_text(svg, encoding="utf-8")
    inp = read_inputs([tmp_path / "d.svg"])
    assert inp.has_structure and {n.label for n in inp.graphs[0].nodes} == {"Agent", "Workday API"}


def test_prose_without_model_gives_actionable_error(tmp_path):
    (tmp_path / "prose.md").write_text("The agent talks to Workday and Salesforce.", encoding="utf-8")
    with pytest.raises(ValueError) as ei:
        extract_spec(read_inputs([tmp_path / "prose.md"]), None)
    assert "prose.md" in str(ei.value) and "->" in str(ei.value)


# --------------------------------------------------------------------------- spec helpers

def test_label_cleaning_and_model_names():
    assert clean_label("Topic: Leave Balance") == "Leave Balance"
    assert clean_label("HR Copilot Agent (GPT-4.1, generative orchestration)") == "HR Copilot Agent"
    assert clean_label("AI Builder Prompt: Case Summary Formatter (gpt-4o)") == "Case Summary Formatter"
    assert extract_model_name("Prompt: Status Summary gpt-4o-mini") == "gpt-4o-mini"
    assert extract_model_name("Agent (GPT-4.1)") == "GPT-4.1"
    assert guess_node_role("Flow: Reset AD Password") == "flow" and guess_node_role("Employee via Teams") == "channel"
    assert guess_node_role("Workday API") == "system" and guess_node_role("SharePoint HR Policies (knowledge)") == "knowledge"
    assert guess_node_role("Employee") == "channel" and guess_node_role("End user") == "channel"


def test_normalize_fills_defaults_and_links_references():
    spec = normalize({"agent": {"name": "A"}, "topics": [{"name": "T", "steps": [{"type": "call_flow", "flow": "F"}]}],
                      "flows": [{"name": "F", "calls": [{"system": "Workday", "path": "/x"}]}], "prompts": ["P"]})
    assert spec["systems"][0]["name"] == "Workday" and spec["systems"][0]["provenance"] == "assumed"
    assert spec["flows"][0]["inputs"] == ["userQuestion"] and spec["prompts"][0]["inputs"] == ["userQuestion"]
    assert validate(spec) == []
    assert validate(normalize({"agent": {"name": "x"}})) != []


# --------------------------------------------------------------------------- extraction

def test_heuristic_extraction_from_drawio():
    inp = read_inputs([FIXTURES / "hr_agent.drawio"])
    spec = heuristic_spec(inp)
    assert spec["agent"]["name"] == "HR People Care Copilot Agent" and spec["agent"]["model"] == "GPT-4.1"
    assert spec["agent"]["authentication"] == "integrated"                # Entra ID node present
    kinds = {s["name"]: s["kind"] for s in spec["systems"]}
    assert kinds["Workday API"] == "hris" and kinds["Salesforce"] == "crm" and kinds["Entra ID"] == "identity"
    gp = next(f for f in spec["flows"] if f["name"] == "Get Employee Profile")
    assert {c["system"] for c in gp["calls"]} == {"Workday API", "Entra ID"}
    assert any(c["path"] == "/api/workday/employee/{email}" and c["method"] == "GET" for c in gp["calls"])
    cs = next(f for f in spec["flows"] if f["name"] == "Create Salesforce Case")
    assert cs["prompts"] == ["Case Summary Formatter"]
    assert spec["prompts"][0]["model"] == "gpt-4o"
    assert any(f["name"] == "Call Cosmos DB" and f["provenance"] == "assumed" for f in spec["flows"])
    lb = next(t for t in spec["topics"] if t["name"] == "Leave Balance")
    assert lb["steps"] == [{"type": "call_flow", "flow": "Get Employee Profile"}]
    assert spec["knowledge"][0]["name"] == "SharePoint HR Policies" and spec["knowledge"][0]["kind"] == "sharepoint"
    assert spec["unknowns"]


class _FakeLLM:
    name = "azure_openai"

    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    def chat(self, messages, **kw):
        self.calls.append((messages, kw))
        return LLMResult(text=json.dumps(self.payload), telemetry=LLMTelemetry(role="orchestrator", label="intake:extract", model_hint="", model="fake-vision", provider=self.name))


def test_llm_extraction_receives_image_and_graph_and_normalizes(tmp_path):
    (tmp_path / "arch.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")
    inp = read_inputs([tmp_path / "arch.png", FIXTURES / "it_helpdesk.mmd"], notes="formatting is slow")
    fake = _FakeLLM({"agent": {"name": "IT Agent", "model": "gpt-4.1"}, "systems": [{"name": "Service Health API", "operations": ["GET /api/status/{service}"]}],
                     "flows": [{"name": "Query Service Health", "calls": [{"system": "Service Health API", "method": "GET", "path": "/api/status/{service}", "response_fields": ["status", "impact"]}], "prompts": ["Status Summary"]}],
                     "prompts": [{"name": "Status Summary", "model": "gpt-4o-mini", "output_format": "text"}],
                     "topics": [{"name": "Check Service Status", "trigger_phrases": ["is vpn up"], "steps": [{"type": "question", "variable": "service", "text": "Which service?"}, {"type": "call_flow", "flow": "Query Service Health"}]}],
                     "unknowns": ["exact prompt text"]})
    spec = extract_spec(inp, fake)
    assert spec["source"]["method"] == "llm" and spec["source"]["model"] == "fake-vision"
    messages, kw = fake.calls[0]
    parts = messages[1]["content"]
    assert any(p.get("type") == "image_url" for p in parts) and any("Diagram structure parsed" in p.get("text", "") for p in parts)
    assert any("formatting is slow" in p.get("text", "") for p in parts) and kw["json_mode"] is True
    assert spec["prompts"][0]["model"] == "gpt-4o-mini" and spec["topics"][0]["steps"][0]["type"] == "question"


def test_llm_failure_falls_back_to_heuristics_when_structured():
    class Boom(_FakeLLM):
        def chat(self, messages, **kw):
            return LLMResult(text="", telemetry=LLMTelemetry(role="orchestrator", label="x", model_hint="", model="m", provider="azure_openai", error="429 rate limited"))
    inp = read_inputs([FIXTURES / "hr_agent.drawio"])
    spec = extract_spec(inp, Boom({}))
    assert spec["source"]["method"] == "heuristic" and "429" in spec["assumptions"][0]


def test_image_without_vision_model_is_a_clear_error(tmp_path):
    (tmp_path / "arch.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")
    with pytest.raises(ValueError, match="vision-capable"):
        extract_spec(read_inputs([tmp_path / "arch.png"]), None)


# --------------------------------------------------------------------------- synthesis → runtime

def test_synthesized_export_parses_as_a_real_export():
    from copilot_sim.blueprint import build_blueprint
    spec = heuristic_spec(read_inputs([FIXTURES / "hr_agent.drawio"]))
    files, added = synthesize_export(spec)
    assert any(k.startswith("Workflows/") for k in files) and "customizations.xml" in files
    bp = build_blueprint(files)
    assert bp.agent.name == "HR People Care Copilot Agent" and bp.agent.model_hint == "GPT-4.1" and bp.agent.orchestration == "generative"
    assert {t.name for t in bp.topics} >= {"Leave Balance", "Create HR Case", "Conversation Start", "Fallback", "Goodbye"}
    gp = next(f for f in bp.flows if f.name == "Get Employee Profile")
    assert len(gp.http_calls) == 2 and set(gp.output_schema) == {"employeeId", "name", "country", "isManager"}
    assert bp.prompts[0].model_type == "gpt-4o" and bp.prompt(bp.flows[0].prompt_calls[0].ai_model_id) is not None if bp.flows[0].prompt_calls else True
    deps = {d.id: d for d in bp.dependencies}
    assert deps["ev-entra-id-baseurl"].kind == "identity" and deps["ev-workday-api-baseurl"].kind == "http"
    assert any("Trigger phrases" in a for a in added)


def test_run_intake_creates_runnable_workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("SIM_LLM_PROVIDER", "scripted")
    from copilot_sim.runtime.factory import load_runtime
    r = run_intake([FIXTURES / "hr_agent.drawio"], tmp_path / "ws", notes="n")
    for f in ("architecture.json", "intake-report.md", "export/solution.xml", "plan.md", "mocks/ev-workday-api-baseurl/routes.json", "inputs/hr_agent.drawio", "inputs/notes.md"):
        assert (r.workspace / f).exists(), f
    assert "Questions for the owning team" in (r.workspace / "plan.md").read_text(encoding="utf-8")
    rt = load_runtime(r.workspace, sleep_in_mocks=False)
    conv, start = rt.agent.start()
    assert "HR People Care Copilot Agent" in start.text()
    res = rt.agent.send(conv, "leave balance")
    assert "Leave Balance" in res.topic_path
    urls = [h["url"] for h in res.trace.http_calls]
    assert any("oauth2" in u for u in urls) and any("/api/workday/employee/alex.tester%40example.com" in u for u in urls)
    assert "**country**" in res.text() and not res.trace.warnings
    res = rt.agent.send(conv, "I want to create an HR case")
    assert "Create HR Case" in res.topic_path and any(c["label"] == "prompt:Case Summary Formatter" and c["model_hint"] == "gpt-4o" for c in res.trace.llm_calls)
    # Edit the spec and resynthesize: the new topic appears, the previous mock pack is preserved for reference.
    spec = json.loads((r.workspace / "architecture.json").read_text(encoding="utf-8"))
    spec["topics"].append({"name": "Payslip", "trigger_phrases": ["show my payslip"], "steps": [{"type": "message", "text": "Here is your payslip."}]})
    (r.workspace / "architecture.json").write_text(json.dumps(spec), encoding="utf-8")
    r2 = resynthesize(r.workspace)
    assert (r.workspace / "mocks.prev").exists()
    rt2 = load_runtime(r.workspace, sleep_in_mocks=False)
    conv2, _ = rt2.agent.start()
    assert "payslip" in rt2.agent.send(conv2, "show my payslip").text().lower()


def test_mermaid_intake_generative_agent(tmp_path, monkeypatch):
    monkeypatch.setenv("SIM_LLM_PROVIDER", "scripted")
    from copilot_sim.runtime.factory import load_runtime
    r = run_intake([FIXTURES / "it_helpdesk.mmd"], tmp_path / "ws")
    rt = load_runtime(r.workspace, sleep_in_mocks=False)
    assert {t.name for t in rt.blueprint.topics} >= {"Reset Password", "Check Service Status"}
    conv, _ = rt.agent.start()
    res = rt.agent.send(conv, "check service status")
    assert "Check Service Status" in res.topic_path and res.trace.http_calls and res.trace.llm_calls


def test_is_solution_export(hpe_export):
    assert is_solution_export(hpe_export) and not is_solution_export(FIXTURES / "hr_agent.drawio")


# --------------------------------------------------------------------------- portal

def test_portal_upload_diagram_then_chat(tmp_path, monkeypatch):
    monkeypatch.setenv("SIM_LLM_PROVIDER", "scripted")
    from copilot_sim.server.app import create_app
    client = TestClient(create_app(workspaces_root=tmp_path / "root"))
    assert client.get("/api/info").json() == {"active": False, "workspaces": []}
    assert client.post("/api/conversations", json={}).status_code == 409
    with open(FIXTURES / "hr_agent.drawio", "rb") as fh:
        r = client.post("/api/intake", files=[("files", ("hr_agent.drawio", fh, "application/xml"))], data={"name": "hr", "notes": "slow formatting"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["kind"] == "diagram" and body["workspace_name"] == "hr" and body["assumptions"] and body["unknowns"]
    info = client.get("/api/info").json()
    assert info["active"] and info["workspace_name"] == "hr" and info["intake"]["method"] == "heuristic"
    assert client.get("/api/workspaces").json()[0]["from_diagram"] is True
    c = client.post("/api/conversations", json={}).json()
    m = client.post(f"/api/conversations/{c['conversation_id']}/messages", json={"text": "leave balance"}).json()
    assert "Leave Balance" in m["topics"]
    # duplicate name is refused unless forced
    with open(FIXTURES / "hr_agent.drawio", "rb") as fh:
        assert client.post("/api/intake", files=[("files", ("hr_agent.drawio", fh, "application/xml"))], data={"name": "hr"}).status_code == 409
    arch = client.get("/api/workspaces/hr/architecture").json()
    arch["topics"].append({"name": "Payslip", "trigger_phrases": ["payslip"], "steps": [{"type": "message", "text": "Payslip here"}]})
    assert client.put("/api/workspaces/hr/architecture", json=arch).status_code == 200
    assert any(t["name"] == "Payslip" for t in client.get("/api/info").json()["topics"])


def test_portal_upload_export_and_switch(tmp_path, monkeypatch, hpe_export):
    monkeypatch.setenv("SIM_LLM_PROVIDER", "scripted")
    from copilot_sim.server.app import create_app
    client = TestClient(create_app(workspaces_root=tmp_path / "root"))
    with open(hpe_export, "rb") as fh:
        r = client.post("/api/intake", files=[("files", ("hpe.zip", fh, "application/zip"))], data={"name": "hpe"})
    assert r.status_code == 200 and r.json()["kind"] == "export" and r.json()["agent"] == "People Care HR AI agent"
    with open(FIXTURES / "it_helpdesk.mmd", "rb") as fh:
        assert client.post("/api/intake", files=[("files", ("it.mmd", fh, "text/plain"))], data={"name": "it"}).status_code == 200
    assert client.get("/api/info").json()["workspace_name"] == "it"
    assert client.post("/api/workspaces/hpe/activate").json()["agent"] == "People Care HR AI agent"
    assert client.get("/api/info").json()["intake"] is None
    assert client.post("/api/workspaces/hpe/resynthesize").status_code == 400

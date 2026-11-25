"""Mock generation and the mock registry (routing, faults, journal, templating)."""
from copilot_sim.mocks.generator import body_from_paths, from_schema, generate_mock_pack, sample_value
from copilot_sim.mocks.registry import MockRegistry


def test_sample_values_use_word_heuristics():
    assert sample_value("manager_email") == "test.user@example.com"
    assert sample_value("is_direct_report") is True
    assert sample_value("items") == []
    assert sample_value("login_url").startswith("https://")
    assert isinstance(sample_value("message"), str) and "mock" in sample_value("message")
    assert sample_value("caseNumber") == 1


def test_body_from_paths_builds_nested_shape_and_skips_error():
    body = body_from_paths(["data.[0].Country", "data.[0].isManager", "total", "error.code"])
    assert body["data"][0]["Country"]
    assert body["data"][0]["isManager"] is True
    assert "error" not in body


def test_from_schema():
    s = {"type": "object", "properties": {"total": {"type": "integer"}, "data": {"type": "array", "items": {"type": "object", "properties": {"email": {"type": "string"}}}}}}
    v = from_schema(s)
    assert v["total"] == 1 and v["data"][0]["email"] == "test.user@example.com"


def test_generate_pack_for_hpe(hpe_blueprint):
    pack = generate_mock_pack(hpe_blueprint)
    deps = pack["dependencies"]
    assert "ev-azure-apibaseurl" in deps and "login-microsoftonline-com" in deps
    assert "ai-builder-prompts" not in deps                      # prompts are executed, not mocked
    wd = next(r for r in deps["ev-azure-apibaseurl"]["routes"] if r["sample_path"] == "/api/workday/employee")
    assert wd["response"]["body"]["data"][0]["isManager"] is True
    assert {"slow", "server_error", "timeout", "unauthorized", "business_error"} <= set(wd["variants"])
    token = deps["login-microsoftonline-com"]["routes"][0]
    assert token["response"]["body"]["access_token"]


def test_registry_routing_faults_and_journal(hpe_blueprint):
    reg = MockRegistry(generate_mock_pack(hpe_blueprint), sleep=False)
    r = reg.handle("GET", "mock://ev-azure-apibaseurl/api/workday/employee?x=1")
    assert r.status == 200 and r.body["total"] == 1 and r.matched.endswith("get-api-workday-employee")
    r = reg.handle("POST", "https://login.microsoftonline.com/abc/oauth2/v2.0/token", {}, "grant_type=client_credentials")
    assert r.body["access_token"] == "mock-access-token"
    reg.add_fault(dependency="ev-azure-apibaseurl", path_regex="/api/workday", variant="business_error")
    r = reg.handle("GET", "mock://ev-azure-apibaseurl/api/workday/employee")
    assert r.body["error"]["code"] == "SIMULATED_ERROR" and "+fault:" in r.matched
    reg.clear_faults()
    reg.add_fault(dependency="ev-azure-apibaseurl", status=503, remaining=1)
    assert reg.handle("GET", "mock://ev-azure-apibaseurl/api/workday/employee").status == 503
    assert reg.handle("GET", "mock://ev-azure-apibaseurl/api/workday/employee").status == 200   # fault consumed
    assert reg.handle("GET", "mock://nope/x").status == 502
    assert reg.handle("GET", "mock://ev-azure-apibaseurl/api/unknown").matched == "ev-azure-apibaseurl/fallback"
    journal = reg.requests()
    assert len(journal) == 7 and journal[0]["dependency"] == "ev-azure-apibaseurl"
    # path-only routing for a host the pack does not know
    r = reg.handle("GET", "https://whatever.example/api/workday/employee")
    assert r.status == 200


def test_registry_templates_and_header_redaction():
    pack = {"dependencies": {"d": {"base": "d", "kind": "http", "routes": [
        {"id": "r", "method": "POST", "path_pattern": "^/echo/[^/]+$", "response": {"status": 201, "body": {"id": "{{uuid}}", "seg": "{{request.path.1}}", "name": "{{request.body.name}}", "echo": "{{request.body}}"}}}]}}}
    reg = MockRegistry(pack, sleep=False)
    r = reg.handle("POST", "mock://d/echo/abc", {"Authorization": "Bearer secret"}, '{"name": "Zed", "n": 2}')
    assert r.status == 201 and r.body["seg"] == "abc" and r.body["name"] == "Zed" and r.body["echo"] == {"name": "Zed", "n": 2}
    assert len(r.body["id"]) == 36
    assert reg.requests()[0]["headers"]["Authorization"] == "***"


def test_fault_variant_must_exist_on_matching_route(hpe_blueprint):
    reg = MockRegistry(generate_mock_pack(hpe_blueprint), sleep=False)
    fault = reg.add_fault(dependency="ev-azure-apibaseurl", path_regex="/api/workday", variant="missing")
    response = reg.handle("GET", "mock://ev-azure-apibaseurl/api/workday/employee")
    assert response.status == 200 and fault.hits == 0 and "+fault:" not in response.matched

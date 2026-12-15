import copy
import json
import tarfile
import io
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from platform.controller import Controller
from platform.environment import PodmanEnvironment, ExecResult
from platform.errors import RunnerError
from platform.mock_policy import apply_mock_plan, apply_mock_policy, external_service_answers, mockable_dependencies, validate_external_services
from platform.profile import ProjectProfile
from platform.project_inputs import empty_inputs, team_requirements, validate_analysis
from platform.stages.plan.validate import bind_profile, validate_plan
from tests.test_profiles import manual_profile


def _findings(repository: str, evidence: list) -> dict:
    return {"summary": "Chat service", "repository_dispositions": [
        {"repository_id": repository, "role": "application", "component_ids": ["web"], "reason": "Main application", "evidence": evidence}],
        "components": [{"repository_id": repository, "component_id": "web", "name": "Web", "kind": "web", "directory": ".",
            "runtimes": {"python": "3.12"}, "entrypoints": ["app.py"], "evidence": evidence,
            "dependencies": [{"name": "Azure OpenAI", "provisioning": "external", "reason": "Cloud model API",
                              "capabilities": ["chat completions"], "evidence": evidence,
                              "local_assessment": {"candidate": "docker emulator", "outcome": "incompatible",
                                                   "reason": "No emulator.", "unmet_capabilities": ["chat completions"]}}],
            "input_requirements": {
                "AZURE_OPENAI_ENDPOINT": {"type": "string", "required": True, "sensitive": False, "format": "https_url",
                                          "reason": "Model endpoint", "binding": "environment", "provided_by": "team",
                                          "dependency": "Azure OpenAI", "evidence": evidence},
                "AZURE_OPENAI_API_KEY": {"type": "string", "required": True, "sensitive": True,
                                         "reason": "Model key", "binding": "environment", "provided_by": "team",
                                         "dependency": "Azure OpenAI", "evidence": evidence},
                "AZURE_OPENAI_API_VERSION": {"type": "string", "required": True, "sensitive": False,
                                             "reason": "API version", "binding": "environment", "provided_by": "team",
                                             "dependency": "Azure OpenAI", "evidence": evidence}}}],
        "connections": [], "blockers": [], "limitations": []}


class MockPolicyTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.controller = Controller(Path(temporary.name))
        self.addCleanup(self.controller.close)
        self.files = {"app.py": (b"import os\nfrom openai import AzureOpenAI\n"
                                 b"client = AzureOpenAI(azure_endpoint=os.getenv('AZURE_OPENAI_ENDPOINT'), api_key=os.getenv('AZURE_OPENAI_API_KEY'), "
                                 b"api_version=os.getenv('AZURE_OPENAI_API_VERSION'))\n")}
        source = self.controller.sources.create("audit", self.files, {"kind": "zip"})
        self.repository = source["source_id"]
        self.repositories = {self.repository: self.files}
        self.project = self.controller.projects.create("audit", "Mocks", [self.repository])
        self.evidence = [{"path": "app.py", "line": 3}]
        self.findings = validate_analysis(_findings(self.repository, self.evidence), self.repositories)
        self.findings["analysis_id"] = "d" * 32
        profile = manual_profile()
        profile["applications"][0].update(application_dir="repositories/" + self.repository, readiness=[{"probe": "tcp", "port": 8080}])
        self.plan = {"summary": "Setup", "profile": profile, "generated_files": {}, "input_bindings": [],
                     "platform_bindings": [], "dependency_bindings": [], "local_secrets": [], "blockers": []}

    def test_mocked_dependency_clears_only_its_generated_blocker(self):
        findings = copy.deepcopy(self.findings)
        findings["blockers"] = ["Resolve dependency web/Azure OpenAI before requesting inputs.",
                                "Resolve dependency web/Other before requesting inputs.",
                                "A separate setup issue remains."]
        self.assertTrue(apply_mock_policy(findings))
        self.assertEqual(findings["blockers"], ["Resolve dependency web/Other before requesting inputs.",
                                                "A separate setup issue remains."])
        self.assertFalse(apply_mock_policy(findings))

    def test_resolved_mock_does_not_leave_the_project_blocked(self):
        findings = copy.deepcopy(self.findings)
        findings["blockers"] = ["Resolve dependency web/Azure OpenAI before requesting inputs."]
        project = self.controller.projects.update(self.project["project_id"], "audit", 1, {"state": "analyzing"})
        with patch("platform.controller.analyze", return_value=findings):
            self.controller._analyze_project("audit", project, object())
        saved = self.controller.project("audit", project["project_id"])
        self.assertEqual(saved["state"], "analyzed")
        self.assertEqual(saved["analysis"]["blockers"], [])

    def test_unassessed_real_service_keeps_its_generated_blocker(self):
        findings = copy.deepcopy(self.findings)
        findings["components"][0]["dependencies"][0].pop("local_assessment")
        blocker = "Resolve dependency web/Azure OpenAI before requesting inputs."
        findings["blockers"] = [blocker]
        inputs = {"setup": {"external_services": [{"repository_id": self.repository, "component_id": "web",
                                                    "dependency": "Azure OpenAI", "mode": "real"}]}}
        apply_mock_policy(findings, inputs)
        self.assertEqual(findings["blockers"], [blocker])

    def test_stale_dependency_blocker_is_removed_after_emulator_assignment(self):
        findings = copy.deepcopy(self.findings)
        evidence = findings["components"][0]["evidence"]
        findings["components"][0]["dependencies"].append({
            "name": "LDAP directory",
            "provisioning": "emulated",
            "reason": "Directory auth",
            "capabilities": ["ldap read"],
            "evidence": evidence,
            "local_assessment": {"candidate": "osixia/openldap", "outcome": "compatible",
                                 "reason": "The platform runs an emulator for this capability.", "unmet_capabilities": []},
        })
        findings["blockers"] = ["Resolve dependency web/LDAP directory before requesting inputs."]
        self.assertTrue(apply_mock_policy(findings))
        self.assertEqual(findings["blockers"], [])

    def test_external_dependencies_are_mocked_by_default_and_switchable_to_real(self):
        analysis = copy.deepcopy(self.findings)
        self.assertEqual([item["dependency"] for item in mockable_dependencies(analysis)], ["Azure OpenAI"])
        self.assertTrue(apply_mock_policy(analysis, None))
        dependency = analysis["components"][0]["dependencies"][0]
        self.assertEqual((dependency["provisioning"], dependency["simulation"], dependency["external_provisioning"]), ("mocked", "mock", "external"))
        self.assertEqual({name: item["provided_by"] for name, item in analysis["components"][0]["input_requirements"].items()},
                         {"AZURE_OPENAI_ENDPOINT": "platform", "AZURE_OPENAI_API_KEY": "platform", "AZURE_OPENAI_API_VERSION": "platform"})
        self.assertEqual(team_requirements(analysis["components"][0]), {})
        self.assertFalse(apply_mock_policy(analysis, None), "re-applying the same choice is a no-op")
        real = {"setup": {"external_services": [{"repository_id": self.repository, "component_id": "web", "dependency": "Azure OpenAI", "mode": "real"}]}}
        self.assertTrue(apply_mock_policy(analysis, real))
        self.assertEqual(dependency["provisioning"], "external")
        self.assertEqual(set(team_requirements(analysis["components"][0])), {"AZURE_OPENAI_ENDPOINT", "AZURE_OPENAI_API_KEY", "AZURE_OPENAI_API_VERSION"})
        self.assertEqual(external_service_answers(analysis, real)[0]["mode"], "real")
        for bad in ([{"repository_id": self.repository, "component_id": "web", "dependency": "Other", "mode": "mock"}],
                    [{"repository_id": self.repository, "component_id": "web", "dependency": "Azure OpenAI", "mode": "fake"}],
                    "mock"):
            with self.subTest(bad=bad), self.assertRaises(RunnerError):
                validate_external_services(analysis, bad)

    def test_portal_flow_asks_nothing_for_a_mocked_service_and_asks_when_switched_to_real(self):
        project = self.controller.projects.update(self.project["project_id"], "audit", 1, {"state": "analyzing"})
        with patch("platform.controller.analyze", return_value=copy.deepcopy(self.findings)):
            self.controller._analyze_project("audit", project, object())
        view = self.controller.project("audit", project["project_id"])
        self.assertEqual(view["state"], "analyzed", view.get("error"))
        self.assertEqual(view["inputs"]["components"], [])
        self.assertEqual(view["inputs"]["setup"]["external_services"],
                         [{"repository_id": self.repository, "component_id": "web", "dependency": "Azure OpenAI", "mode": "mock"}])
        self.assertEqual(view["findings"]["external_services"][0]["mode"], "mock")
        self.assertEqual(view["findings"]["ask_team"], [])
        switched = copy.deepcopy(view["inputs"])
        switched["setup"]["external_services"][0]["mode"] = "real"
        updated = self.controller.submit_project_inputs("audit", project["project_id"],
                                                        {"revision": view["revision"], "inputs_json": json.dumps(switched)})
        self.assertEqual(updated["state"], "needs_inputs")
        self.assertEqual(set(updated["inputs"]["components"][0]["values"]), {"AZURE_OPENAI_ENDPOINT", "AZURE_OPENAI_API_KEY", "AZURE_OPENAI_API_VERSION"})
        self.assertEqual(updated["findings"]["external_services"][0]["mode"], "real")
        filled = copy.deepcopy(updated["inputs"])
        filled["components"][0]["values"].update(AZURE_OPENAI_ENDPOINT="https://example.openai.azure.com",
                                                 AZURE_OPENAI_API_KEY="synthetic-team-key", AZURE_OPENAI_API_VERSION="2024-10-21")
        saved = self.controller.submit_project_inputs("audit", project["project_id"],
                                                      {"revision": updated["revision"], "inputs_json": json.dumps(filled)})
        self.assertEqual(saved["state"], "inputs_saved")
        self.assertNotIn("synthetic-team-key", json.dumps(self.controller.projects.get(project["project_id"], "audit")))
        back = copy.deepcopy(saved["inputs"])
        back["setup"]["external_services"][0]["mode"] = "mock"
        again = self.controller.submit_project_inputs("audit", project["project_id"],
                                                      {"revision": saved["revision"], "inputs_json": json.dumps(back)})
        self.assertEqual(again["state"], "inputs_saved")
        self.assertEqual(again["inputs"]["components"], [])

    def test_plan_gains_a_wiremock_service_with_bindings_and_mapping_files(self):
        analysis = copy.deepcopy(self.findings)
        apply_mock_policy(analysis, None)
        # A Redis client alongside the mocked service: each setting must keep its own owner and protocol.
        analysis["components"][0]["dependencies"].append({"name": "Redis", "provisioning": "emulated", "reason": "Cache",
                                                           "capabilities": ["cache"], "evidence": self.evidence})
        analysis["components"][0]["input_requirements"]["REDIS_URL"] = {"type": "string", "required": True, "sensitive": False, "format": "http_url",
                                                                        "reason": "Cache address", "binding": "environment", "provided_by": "platform",
                                                                        "dependency": "Redis", "evidence": self.evidence}
        analysis["emulator_containers"] = [{"service": "redis", "image": "redis:7.4.2-alpine", "port": 6379, "components": ["web"], "limitation": "Redis protocol only."}]
        plan = copy.deepcopy(self.plan)
        plan["profile"]["services"] = [{"name": "redis", "image": "redis:7.4.2-alpine", "fidelity": "emulated", "readiness": {"probe": "tcp", "port": 6379}},
                                       {"name": "fake-openai", "image": "nginx:1.27-alpine", "fidelity": "mocked", "readiness": {"probe": "tcp", "port": 80}}]
        plan["profile"]["applications"][0]["depends_on"] = ["redis"]
        plan["dependency_bindings"] = [{"repository_id": self.repository, "component_id": "web", "dependency": "Redis", "target": "redis", "ports": {"service": 6379}}]
        plan["platform_bindings"] = [{"repository_id": self.repository, "component_id": "web", "variable": "REDIS_URL", "target": "web",
                                      "environment_variable": "REDIS_URL", "value": {"kind": "literal", "value": ""}}]
        plan["mock_routes"] = [{"dependency": "Azure OpenAI", "method": "GET", "path_pattern": "/custom/status", "status": 200, "json_body": {"ok": True}}]
        result = validate_plan(plan, analysis, self.repositories)
        services = {item["name"]: item for item in result["profile"]["services"]}
        self.assertEqual(set(services), {"redis", "mock-azure-openai"})
        self.assertEqual(services["mock-azure-openai"]["image"], "wiremock/wiremock:3.9.1")
        self.assertEqual(services["mock-azure-openai"]["readiness"]["probe"], "http")
        self.assertIn("mock-azure-openai", result["profile"]["applications"][0]["depends_on"])
        self.assertEqual(result["mock_bindings"], [{"repository_id": self.repository, "component_id": "web", "dependency": "Azure OpenAI",
                                                    "target": "mock-azure-openai", "pack": "azure_openai", "mode": "mock"}])
        self.assertEqual({item["dependency"]: item["target"] for item in result["dependency_bindings"]}, {"Redis": "redis", "Azure OpenAI": "mock-azure-openai"})
        bound = {item["variable"]: item for item in result["platform_bindings"]}
        self.assertEqual(bound["AZURE_OPENAI_ENDPOINT"]["value"]["kind"], "endpoint")
        self.assertEqual(bound["AZURE_OPENAI_ENDPOINT"]["value"]["dependency"], "Azure OpenAI", "a mocked setting is never rewired to the emulator")
        self.assertEqual(bound["REDIS_URL"]["value"]["template"], "redis://{host}:{port}", "the Redis client gets its own scheme, not http")
        self.assertEqual(bound["REDIS_URL"]["value"]["references"]["host"]["dependency"], "Redis")
        self.assertEqual(bound["AZURE_OPENAI_API_KEY"]["value"]["kind"], "credential", "a sensitive mock setting becomes a generated credential")
        self.assertEqual(bound["AZURE_OPENAI_API_VERSION"]["value"], {"kind": "literal", "value": "2024-10-21"})
        self.assertTrue(any("stand-in" in item for item in result["profile"]["review"]["limitations"]))
        self.assertEqual(result["mock_routes"][0]["path_pattern"], "/custom/status")
        result["plan_id"] = "p" * 32
        for credential in result["local_secrets"]:
            scope = ":".join(("audit", self.project["project_id"], result["plan_id"], credential["name"]))
            credential["stored"] = self.controller.input_secrets.seal(scope, "Sandbox_generated")
        project = {"project_id": self.project["project_id"], "analysis": analysis, "inputs": empty_inputs(analysis), "repositories": []}
        profile = bind_profile(result, project, "audit", self.controller.input_secrets, self.repositories)
        self.assertEqual(profile.applications[0].runtime_environment["AZURE_OPENAI_ENDPOINT"], "http://mock-azure-openai:8080/")
        self.assertEqual(profile.applications[0].runtime_environment["AZURE_OPENAI_API_VERSION"], "2024-10-21")
        self.assertIn("mock-azure-openai", profile.mock_files)
        names = sorted(profile.mock_files["mock-azure-openai"])
        self.assertEqual(names, ["00-planned-routes.json", "10-azure_openai.json", "90-fallback.json"])
        planned = json.loads(profile.mock_files["mock-azure-openai"]["00-planned-routes.json"])
        self.assertEqual(planned["mappings"][0]["request"]["urlPathPattern"], "/custom/status")

    def test_record_mode_forwards_to_the_team_upstream_and_asks_for_real_credentials(self):
        analysis = copy.deepcopy(self.findings)
        identity = {"repository_id": self.repository, "component_id": "web", "dependency": "Azure OpenAI"}
        inputs = {"analysis_id": analysis["analysis_id"], "components": [],
                  "setup": {"runtime_versions": [], "external_services": [{**identity, "mode": "record", "upstream": "https://real.openai.azure.com"}]}}
        apply_mock_policy(analysis, inputs)
        requirements = analysis["components"][0]["input_requirements"]
        self.assertEqual(requirements["AZURE_OPENAI_ENDPOINT"]["provided_by"], "platform", "the app is pointed at WireMock")
        self.assertEqual(requirements["AZURE_OPENAI_API_KEY"]["provided_by"], "team", "the real key is forwarded to the upstream")
        self.assertEqual(set(team_requirements(analysis["components"][0])), {"AZURE_OPENAI_API_KEY", "AZURE_OPENAI_API_VERSION"})
        from platform.mock_policy import missing_upstreams, recording_options
        self.assertEqual(missing_upstreams(analysis, {"setup": {"external_services": [{**identity, "mode": "record"}]}}), ["Azure OpenAI"])
        self.assertEqual(missing_upstreams(analysis, inputs), [])
        with self.assertRaises(RunnerError):
            validate_external_services(analysis, [{**identity, "mode": "record", "upstream": "http://localhost:8080"}])
        with self.assertRaises(RunnerError):
            validate_external_services(analysis, [{**identity, "mode": "mock", "upstream": "https://x.example"}])
        result = validate_plan(copy.deepcopy(self.plan), analysis, self.repositories)
        self.assertEqual(result["mock_bindings"][0]["mode"], "record")
        self.assertEqual({item["variable"] for item in result["platform_bindings"]}, {"AZURE_OPENAI_ENDPOINT"})
        self.assertEqual({item["variable"] for item in result["input_bindings"]}, {"AZURE_OPENAI_API_KEY", "AZURE_OPENAI_API_VERSION"})
        self.assertTrue(any("recorded" in item for item in result["profile"]["review"]["limitations"]))
        options = recording_options(result, inputs)
        self.assertEqual(options, {"mock-azure-openai": "--proxy-all=https://real.openai.azure.com --record-mappings --proxy-via egress-proxy:3128"})
        with self.assertRaises(RunnerError):
            recording_options(result, {"setup": {"external_services": [{**identity, "mode": "record"}]}})

    def test_uploaded_recordings_are_replayed_ahead_of_the_pack(self):
        from platform.mock_policy import mock_mapping_files, validate_recordings
        recording = json.dumps({"mappings": [{"request": {"method": "POST", "urlPath": "/openai/deployments/x/chat/completions"},
                                               "response": {"status": 200, "jsonBody": {"recorded": True}}}]}).encode()
        repositories = {self.repository: {**self.files, "recordings/openai.json": recording, "notes.json": b"[]"}}
        recordings = validate_recordings([{"dependency": "Azure OpenAI", "path": "recordings/openai.json"}], repositories)
        self.assertEqual(recordings[0]["path"], f"repositories/{self.repository}/recordings/openai.json")
        for bad in ([{"dependency": "Azure OpenAI", "path": "notes.json"}], [{"dependency": "Azure OpenAI", "path": "missing.json"}],
                    [{"dependency": "Azure OpenAI", "path": "app.py"}]):
            with self.subTest(bad=bad), self.assertRaises(RunnerError):
                validate_recordings(bad, repositories)
        plan = {"mock_bindings": [{"repository_id": self.repository, "component_id": "web", "dependency": "Azure OpenAI",
                                   "target": "mock-azure-openai", "pack": "azure_openai", "mode": "mock"}],
                "mock_recordings": recordings}
        files = mock_mapping_files(plan, repositories)[0]["files"]
        self.assertIn("01-recording-00.json", files)
        self.assertLess(sorted(files).index("01-recording-00.json"), sorted(files).index("10-azure_openai.json"))

    def test_failed_creation_can_be_revised_by_the_agent_from_the_retained_log(self):
        analysis = copy.deepcopy(self.findings)
        apply_mock_policy(analysis, None)
        record = Path(self.controller.root) / "reports" / ("9" * 32)
        record.mkdir(parents=True)
        (record / "012-web-install.log").write_text("ERROR: No matching distribution found for fakepkg==9.9\n", encoding="utf-8")
        self.controller.sessions.create("supervisor", {"session_id": "9" * 32, "user": "audit", "name": "x", "state": "setup_failure",
                                                        "record": str(record), "provenance": {"kind": "project", "project_id": self.project["project_id"]},
                                                        "detail": "web-install failed", "endpoints": [], "services": [], "limitations": [],
                                                        "memory_mb": 1, "cpus": 1, "expires_at": None})
        project = self.controller.projects.update(self.project["project_id"], "audit", 1,
            {"state": "setup_failed", "analysis": analysis, "inputs": empty_inputs(analysis), "error": "web-install failed (exit 1)"})
        seen = {}

        def model(repositories, *args, planning=None, **kwargs):
            seen["concerns"] = planning["setup_concerns"]
            seen["failure"] = planning.get("previous_failure")
            plan = copy.deepcopy(self.plan)
            plan["blocker_resolutions"] = [{"blocker_index": index, "resolution": "Pinned the package the log rejected.",
                                            "actions": [{"target": "web", "kind": "image", "reference": None}]}
                                           for index in range(len(planning["setup_concerns"]))]
            return plan

        settings = SimpleNamespace(provider="openai_compatible", model="fixture")
        with patch("platform.controller.AgentSettings.load", return_value=settings), patch("platform.controller.analyze", side_effect=model), \
                patch.object(self.controller.agent_executor, "submit", side_effect=lambda fn, *args: (fn(*args), SimpleNamespace(add_done_callback=lambda cb: cb(None)))[1]):
            view = self.controller.generate_project_plan("audit", project["project_id"], {"revision": project["revision"], "revise_from_failure": True})
        self.assertIn("revise", view["progress"])
        self.assertTrue(any("No matching distribution" in concern for concern in seen["concerns"]))
        self.assertEqual(seen["failure"]["logs"][0]["log"], "012-web-install.log")
        saved = self.controller.projects.get(project["project_id"], "audit")
        self.assertEqual(saved["state"], "plan_ready", saved.get("error"))
        self.assertNotIn("provisioning_failure", saved["analysis"])
        self.assertNotIn("previous_failure", saved["analysis"])
        with patch("platform.controller.AgentSettings.load", return_value=settings), self.assertRaisesRegex(RunnerError, "failure-driven"):
            self.controller.generate_project_plan("audit", project["project_id"], {"revision": saved["revision"], "revise_from_failure": True})

    def test_runner_seeds_mock_mappings_before_the_container_starts(self):
        data = manual_profile()
        data["services"] = [{"name": "mock-api", "image": "wiremock/wiremock:3.9.1", "fidelity": "mocked",
                             "readiness": {"probe": "http", "port": 8080, "path": "/__admin/health"}}]
        data["mock_mappings"] = [{"service": "mock-api", "files": {"10-generic_http.json": json.dumps({"mappings": []})}}]
        profile = ProjectProfile.parse(data)
        self.assertEqual(set(profile.mock_files), {"mock-api"})
        with tempfile.TemporaryDirectory() as directory:
            environment = PodmanEnvironment(profile, Path(directory))
            with patch.object(environment, "run", return_value=ExecResult(0, "")) as run:
                environment.start("wiremock/wiremock:3.9.1", "net", "mock-api", user="10001:10001", memory_mb=256, cpus=0.5,
                                  environment={}, command=("--disable-banner",), files=profile.mock_files["mock-api"],
                                  files_root="/home/wiremock/mappings")
        commands = [call.args[0][0] for call in run.call_args_list]
        self.assertEqual(commands, ["create", "cp", "start"])
        self.assertEqual(run.call_args_list[1].args[0][-1].split(":", 1)[1], "/home/wiremock/mappings")
        archive = tarfile.open(fileobj=io.BytesIO(run.call_args_list[1].kwargs["content"]))
        self.assertEqual(archive.getnames(), ["10-generic_http.json"])
        for bad in ([{"service": "web", "files": {"a.json": "{}"}}], [{"service": "mock-api", "files": {"a.json": "not json"}}],
                    [{"service": "mock-api", "files": {"../a.json": "{}"}}]):
            with self.subTest(bad=bad), self.assertRaises(RunnerError):
                ProjectProfile.parse(data | {"mock_mappings": bad})


if __name__ == "__main__":
    unittest.main()

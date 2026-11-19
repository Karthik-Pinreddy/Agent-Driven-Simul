"""Links across uploads, one stored analysis, and simulator boot contracts."""

import io
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from platform.controller import Controller
from platform.emulators import EMULATORS, apply_platform_plan, assign_emulators
from platform.project_inputs import validate_analysis
from platform.project_plan import validate_plan
from platform.source_evidence import SourceEvidence
from platform.sources import read_zip, read_zip_bundle
from tests.test_profiles import manual_profile
from tests.test_staged_setup import _component


def zip_bytes(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return buffer.getvalue()


class MultiSourceTests(unittest.TestCase):
    def test_wrapper_folder_is_remembered_and_removed_from_paths(self):
        files, provenance = read_zip_bundle(zip_bytes({"repo-main/app.py": b"print('ok')\n"}), "app.zip")
        self.assertEqual(files, {"app.py": b"print('ok')\n"})
        self.assertEqual(provenance["root"], "repo-main")
        self.assertEqual(read_zip(zip_bytes({"repo-main/app.py": b"print('ok')\n"})), {"app.py": b"print('ok')\n"})

    def test_python_import_links_a_second_snapshot_onto_the_python_path(self):
        app = "a" * 32
        library = "b" * 32
        repositories = {
            app: {"app.py": b"import sharedlib\n"},
            library: {"sharedlib/__init__.py": b"VALUE = 1\n"},
        }
        links = SourceEvidence(repositories).project_links()
        self.assertEqual(links, [{"consumer": app, "provider": library, "name": "sharedlib"}])
        evidence = [{"path": "app.py", "line": 1}]
        analysis = {"summary": "App uses the library.", "components": [
            _component(app, "web", runtimes={"python": "3.12"}, evidence=evidence)],
            "connections": [], "blockers": [], "limitations": [],
            "repository_dispositions": [
                {"repository_id": app, "role": "application", "component_ids": ["web"], "reason": "App", "evidence": evidence},
                {"repository_id": library, "role": "supporting", "component_ids": ["web"], "reason": "Library", "evidence": [{"path": "sharedlib/__init__.py", "line": 1}]}]}
        profile = manual_profile()
        profile["applications"][0].update(name="web", readiness=[{"probe": "tcp", "port": 8080}])
        plan = {"summary": "Setup", "profile": profile, "generated_files": {}, "input_bindings": [],
                "platform_bindings": [], "dependency_bindings": [], "local_secrets": [], "blockers": [], "blocker_resolutions": []}
        validated = validate_plan(plan, validate_analysis(analysis, repositories), repositories)
        self.assertIn(f"/work/source/repositories/{library}", validated["profile"]["applications"][0]["environment"]["PYTHONPATH"])

    def test_an_omitted_migration_is_not_inserted(self):
        repository = "a" * 32
        repositories = {repository: {"app.py": b"print('ok')\n", "alembic.ini": b"[alembic]\n"}}
        evidence = [{"path": "app.py", "line": 1}]
        analysis = {"summary": "App", "components": [_component(repository, "web", runtimes={"python": "3.12"}, evidence=evidence)],
                    "connections": [], "blockers": [], "limitations": [],
                    "repository_dispositions": [{"repository_id": repository, "role": "application", "component_ids": ["web"],
                                                 "reason": "App", "evidence": evidence}]}
        profile = manual_profile()
        profile["applications"][0].update(name="web", readiness=[{"probe": "tcp", "port": 8080}])
        plan = {"summary": "Setup", "profile": profile, "generated_files": {}, "input_bindings": [],
                "platform_bindings": [], "dependency_bindings": [], "local_secrets": [], "blockers": [], "blocker_resolutions": []}
        validated = validate_plan(plan, validate_analysis(analysis, repositories), repositories)
        self.assertFalse(validated["profile"]["applications"][0].get("seed"))

    def test_unchanged_sources_do_not_analyze_again(self):
        import tempfile
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        controller = Controller(Path(temporary.name))
        self.addCleanup(controller.close)
        source = controller.sources.create("audit", {"app.py": b"print('ok')\n"}, {"kind": "zip"})
        project = controller.projects.create("audit", "once", [source["source_id"]])
        evidence = [{"path": "app.py", "line": 1}]
        findings = {"summary": "App", "components": [_component(source["source_id"], "web", runtimes={"python": "3.12"}, evidence=evidence)],
                    "connections": [], "blockers": [], "limitations": [],
                    "repository_dispositions": [{"repository_id": source["source_id"], "role": "application", "component_ids": ["web"],
                                                 "reason": "App", "evidence": evidence}]}
        project = controller.projects.update(project["project_id"], "audit", project["revision"], {"state": "analyzing"})
        with patch("platform.controller.analyze", return_value=validate_analysis(findings, {source["source_id"]: {"app.py": b"print('ok')\n"}})):
            controller._analyze_project("audit", project, object())
        saved = controller.projects.get(project["project_id"], "audit")
        with patch("platform.controller.analyze") as model:
            again = controller.analyze_project("audit", project["project_id"], {"revision": saved["revision"]})
            model.assert_not_called()
        self.assertEqual(again["analysis"]["summary"], "App")

    def test_current_simulators_receive_boot_settings(self):
        by_id = {item["id"]: item for item in EMULATORS}
        self.assertEqual(by_id["mssql"]["memory_mb"], 2048)
        self.assertIn("{password}", by_id["postgres"]["environment"]["POSTGRES_PASSWORD"])
        self.assertIn("{host}", by_id["postgres"]["connection"])
        repository = "c" * 32
        evidence = [{"path": "app.py", "line": 1}]
        files = {repository: {"app.py": b"import pgvector\n"}}
        web = _component(repository, "web", runtimes={"python": "3.12"}, evidence=evidence, dependencies=[{
            "name": "database", "provisioning": "emulated", "reason": "Postgres.",
            "capabilities": ["postgres"], "evidence": evidence}])
        analysis = {"summary": "Database", "components": [web], "connections": [], "blockers": [], "limitations": [],
                    "repository_dispositions": [{"repository_id": repository, "role": "application", "component_ids": ["web"],
                                                 "reason": "App", "evidence": evidence}]}
        assign_emulators(analysis, files)
        self.assertEqual(analysis["emulator_containers"][0]["image"], "pgvector/pgvector:pg16")
        profile = manual_profile()
        profile["applications"][0].update(name="web", readiness=[{"probe": "tcp", "port": 8080}])
        plan = {"summary": "Setup", "profile": profile, "generated_files": {}, "input_bindings": [],
                "platform_bindings": [], "dependency_bindings": [], "local_secrets": [], "blockers": [], "blocker_resolutions": []}
        apply_platform_plan(plan, analysis)
        service = plan["profile"]["services"][0]
        self.assertNotIn("POSTGRES_PASSWORD", service.get("environment", {}))
        self.assertTrue(any(item["environment_variable"] == "POSTGRES_PASSWORD" for secret in plan["local_secrets"] for item in secret["targets"]))
        self.assertGreaterEqual(service["memory_mb"], 512)

    def test_new_services_match_and_groups_start_their_dependencies(self):
        from platform.stages.services.match import service_id_for_text
        self.assertEqual(service_id_for_text("from keycloak import KeycloakOpenID\n"), "keycloak")
        self.assertIsNone(service_id_for_text("cosmos db"))
        repository = "d" * 32
        evidence = [{"path": "app.py", "line": 1}]
        analysis = {"summary": "Identity", "components": [_component(repository, "web", runtimes={"python": "3.12"}, evidence=evidence, dependencies=[{
            "name": "identity", "provisioning": "emulated", "reason": "Keycloak.",
            "capabilities": ["identity"], "evidence": evidence}])],
            "connections": [], "blockers": [], "limitations": [],
            "repository_dispositions": [{"repository_id": repository, "role": "application", "component_ids": ["web"],
                                         "reason": "App", "evidence": evidence}]}
        files = {repository: {"app.py": b"from keycloak import KeycloakOpenID\nprint('ok')\n"}}
        assign_emulators(analysis, files)
        profile = manual_profile()
        profile["applications"][0].update(name="web", readiness=[{"probe": "tcp", "port": 8080}])
        plan = {"summary": "Setup", "profile": profile, "generated_files": {}, "input_bindings": [],
                "platform_bindings": [], "dependency_bindings": [], "local_secrets": [], "blockers": [], "blocker_resolutions": []}
        plan = validate_plan(plan, validate_analysis(analysis, files), files)
        names = [item["name"] for item in plan["profile"]["services"]]
        self.assertCountEqual(names, ["keycloak-db", "keycloak"])
        keycloak = next(item for item in plan["profile"]["services"] if item["name"] == "keycloak")
        self.assertIn("keycloak-db", keycloak["depends_on"])

    def _two_zip_analysis(self, second_files):
        app = "a" * 32
        other = "b" * 32
        evidence = [{"path": "app.py", "line": 1}]
        other_name = next(iter(second_files))
        analysis = {"summary": "Two uploads.", "components": [
            _component(app, "backend-api", runtimes={"python": "3.12"}, evidence=evidence)],
            "connections": [], "blockers": [], "limitations": [],
            "repository_dispositions": [
                {"repository_id": app, "role": "application", "component_ids": ["backend-api"],
                 "reason": "Backend", "evidence": evidence},
                {"repository_id": other, "role": "application", "component_ids": [],
                 "reason": "Second upload", "evidence": [{"path": other_name, "line": 1}]}]}
        repositories = {app: {"app.py": b"print('backend')\n"}, other: second_files}
        return validate_analysis(analysis, repositories), other

    def test_a_helper_upload_is_attached_to_the_backend(self):
        findings, other = self._two_zip_analysis({"shared.py": b"VALUE = 1\n"})
        helper = next(item for item in findings["repository_dispositions"] if item["repository_id"] == other)
        self.assertEqual(helper["role"], "supporting")
        self.assertEqual(helper["component_ids"], ["backend-api"])
        self.assertEqual([item["repository_id"] for item in findings["components"]], ["a" * 32])

    def test_a_second_program_upload_becomes_its_own_application(self):
        findings, other = self._two_zip_analysis({"ui.py": b"import streamlit as st\nst.title('UI')\n"})
        roles = {item["repository_id"]: item for item in findings["repository_dispositions"]}
        self.assertEqual(roles[other]["role"], "application")
        owned = [item["component_id"] for item in findings["components"] if item["repository_id"] == other]
        self.assertEqual(roles[other]["component_ids"], owned)
        self.assertIn("backend-api", [item["component_id"] for item in findings["components"]])

    def test_a_screen_and_an_api_start_as_two_runs(self):
        api = "a" * 32
        ui = "b" * 32
        evidence = [{"path": "main.py", "line": 1}]
        analysis = {"summary": "Screen calls API.", "components": [
            _component(api, "backend-api", runtimes={"python": "3.12"}, evidence=evidence)],
            "connections": [], "blockers": [], "limitations": [],
            "repository_dispositions": [
                {"repository_id": api, "role": "application", "component_ids": ["backend-api"],
                 "reason": "API", "evidence": evidence},
                {"repository_id": ui, "role": "application", "component_ids": [],
                 "reason": "Screen", "evidence": [{"path": "app.py", "line": 1}]}]}
        repositories = {
            api: {"main.py": b"from fastapi import FastAPI\napp = FastAPI()\n"},
            ui: {"app.py": b"import streamlit as st\nimport os\nAPI = os.getenv('RAG_API_BASE', 'http://127.0.0.1:8000')\n"
                            b"subprocess.Popen(['python','-m','uvicorn','main:app'])\n"}}
        findings = validate_analysis(analysis, repositories)
        ids = {item["repository_id"] for item in findings["components"]}
        self.assertEqual(ids, {api, ui})
        self.assertTrue(any(item["source"] != item["target"] for item in findings["connections"]))
        screen_component = next(item for item in findings["components"] if item["repository_id"] == ui)
        profile = manual_profile()
        profile["applications"][0].update(name="backend-api",
                                          start=["python", "-m", "uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"],
                                          ports=[{"name": "http", "container_port": 8000, "protocol": "http"}],
                                          readiness=[{"probe": "tcp", "port": 8000, "timeout": 30}])
        profile["applications"].append({
            **manual_profile()["applications"][0],
            "name": screen_component["component_id"],
            "runtimes": screen_component["runtimes"],
            "start": ["streamlit", "run", "app.py", "--server.address", "0.0.0.0", "--server.port", "8501"],
            "ports": [{"name": "http", "container_port": 8501, "protocol": "http"}],
            "readiness": [{"probe": "tcp", "port": 8501, "timeout": 30}]})
        plan = {"summary": "Setup", "profile": profile, "generated_files": {}, "input_bindings": [],
                "platform_bindings": [], "dependency_bindings": [], "local_secrets": [], "blockers": [], "blocker_resolutions": []}
        validated = validate_plan(plan, findings, repositories)
        names = {item["name"] for item in validated["profile"]["applications"]}
        self.assertEqual(names, {"backend-api", screen_component["component_id"]})
        screen = next(item for item in validated["profile"]["applications"] if item["name"] == screen_component["component_id"])
        self.assertEqual(screen["start"], ["streamlit", "run", "app.py", "--server.address", "0.0.0.0", "--server.port", "8501"])
        self.assertTrue(screen["environment"]["RAG_API_BASE"].startswith("http://backend-api:"))
        self.assertEqual(screen["ports"][0]["container_port"], 8501)
        backend = next(item for item in validated["profile"]["applications"] if item["name"] == "backend-api")
        self.assertEqual(backend["start"][:4], ["python", "-m", "uvicorn", "main:app"])
        self.assertEqual(backend["ports"][0]["container_port"], 8000)

    def test_several_uploads_must_all_be_read_before_findings(self):
        from platform.setup_agent import RepositoryTools, _unread_snapshots
        first, second = "a" * 32, "b" * 32
        repositories = {first: {"app.py": b"print('one')\n"}, second: {"ui.py": b"print('two')\n"}}
        tools = RepositoryTools(repositories)
        self.assertCountEqual(_unread_snapshots(tools, repositories), [first, second])
        self.assertEqual(_unread_snapshots(tools, {first: repositories[first]}), [])
        tools.call("read_file", {"repository_id": first, "path": "app.py", "start_line": 1})
        self.assertEqual(_unread_snapshots(tools, repositories), [second])

"""Stage checks for multi-repository setup, short findings, emulators, inputs, plans, and stop."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from platform.controller import Controller
from platform.emulators import assign_emulators, stabilize_questions
from platform.errors import ReviewError, RunnerError
from platform.findings_view import findings_view
from platform.project_inputs import external_required, unresolved_components, validate_analysis
from platform.project_plan import _command_port, _place_certificate_files, _writable_library_data, planning_concerns, validate_plan
from platform.service_resources import service_resources
from platform.source_versions import apply_source_versions
from tests.test_profiles import manual_profile


def _component(repository, component_id, *, runtimes, dependencies=None, requirements=None, evidence=None):
    evidence = evidence or [{"path": "app.py", "line": 1}]
    return {"repository_id": repository, "component_id": component_id, "name": component_id, "kind": "service",
            "directory": ".", "runtimes": runtimes, "entrypoints": ["app.py"], "dependencies": dependencies or [],
            "input_requirements": requirements or {}, "evidence": evidence}


class StagedSetupTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.controller = Controller(Path(temporary.name))
        self.addCleanup(self.controller.close)
        self.proof = patch("platform.controller.require_supported_plan")
        self.proof.start()
        self.addCleanup(self.proof.stop)

    def _source(self, files):
        return self.controller.sources.create("audit", files, {"kind": "zip"})["source_id"]

    def test_intake_stores_every_snapshot_without_a_model_or_findings(self):
        web = self._source({"app.py": b"print('web')\n"})
        api = self._source({"main.py": b"print('api')\n"})
        with patch("platform.controller.analyze") as model:
            project = self.controller.create_project("audit", {"name": "combined", "source_ids": [web, api]})
            model.assert_not_called()
        self.assertEqual(project["state"], "imported")
        self.assertIsNone(project["analysis"])
        self.assertIsNone(project["findings"])
        self.assertEqual([item["repository_id"] for item in project["repositories"]], [web, api])

    def test_analysis_records_versions_connections_and_short_findings(self):
        web = self._source({"app.py": b"import os\nprint('web')\n", ".python-version": b"3.12\n"})
        api = self._source({"main.py": b"print('api')\n"})
        project = self.controller.projects.create("audit", "combined", [web, api])
        evidence = [{"path": "app.py", "line": 1}]
        findings = {"summary": "Web calls the API.", "repository_dispositions": [
            {"repository_id": web, "role": "application", "component_ids": ["web"], "reason": "Interface", "evidence": evidence},
            {"repository_id": api, "role": "application", "component_ids": ["api"], "reason": "Service", "evidence": [{"path": "main.py", "line": 1}]}],
            "components": [
                _component(web, "web", runtimes={"python": None}, evidence=evidence),
                _component(api, "api", runtimes={"python": "3.11"}, evidence=[{"path": "main.py", "line": 1}])],
            "connections": [{"source": "web", "target": "api", "description": "HTTP calls the API repository."}],
            "blockers": [], "limitations": []}
        project = self.controller.projects.update(project["project_id"], "audit", project["revision"], {"state": "analyzing"})
        repositories = {web: {"app.py": b"import os\nprint('web')\n", ".python-version": b"3.12\n"},
                        api: {"main.py": b"print('api')\n"}}
        with patch("platform.controller.analyze", return_value=validate_analysis(findings, repositories)) as model:
            self.controller._analyze_project("audit", project, object())
            model.assert_called_once()
            self.assertIsNone(model.call_args.kwargs.get("planning"))
        saved = self.controller.projects.get(project["project_id"], "audit")
        self.assertEqual(saved["analysis"]["components"][0]["runtimes"]["python"], "3.12")
        view = self.controller.project("audit", project["project_id"])
        self.assertEqual(view["findings"]["applications"][0], {"name": "web", "runtime": "python", "version": "3.12"})
        self.assertEqual(view["findings"]["connections"], [{"from": "web", "to": "api", "how": "HTTP calls the API repository."}])
        self.assertNotIn("repository_dispositions", view["findings"])
        self.assertNotIn("evidence", json.dumps(view["findings"]))

    def test_emulator_assignment_removes_endpoint_questions(self):
        repository = "a" * 32
        evidence = [{"path": "app.py", "line": 1}]
        component = _component(repository, "api", runtimes={"python": "3.12"}, evidence=evidence, dependencies=[
            {"name": "uploads", "provisioning": "unknown", "reason": "Stores blobs.", "capabilities": ["azure blob storage"], "evidence": evidence}],
            requirements={"BLOB_ENDPOINT": {"type": "string", "required": True, "sensitive": False, "reason": "Blob address",
                                            "binding": "environment", "provided_by": "team", "dependency": "uploads", "evidence": evidence},
                          "BLOB_KEY": {"type": "string", "required": True, "sensitive": True, "reason": "Blob key",
                                       "binding": "environment", "provided_by": "team", "dependency": "uploads", "evidence": evidence}})
        analysis = {"summary": "Blob", "components": [component], "connections": [], "blockers": [], "limitations": [],
                    "repository_dispositions": [{"repository_id": repository, "role": "application", "component_ids": ["api"],
                                                 "reason": "API", "evidence": evidence}]}
        assign_emulators(analysis, {repository: {"app.py": b"import os\nfrom azure.storage.blob import BlobServiceClient\nos.getenv('BLOB_ENDPOINT')\nos.getenv('BLOB_KEY')\nBlobServiceClient(os.getenv('BLOB_ENDPOINT'), credential=os.getenv('BLOB_KEY'))\n"}})
        view = findings_view(analysis)
        self.assertEqual(view["containers"][0]["service"], "blob")
        self.assertEqual(view["ask_team"], [])
        self.assertEqual(analysis["components"][0]["dependencies"][0]["provisioning"], "emulated")

    def test_azure_storage_connection_string_uses_blob_emulator(self):
        repository = "a" * 32
        evidence = [{"path": "app.py", "line": 2}]
        component = _component(repository, "api", runtimes={"python": "3.12"}, evidence=evidence, dependencies=[
            {"name": "cloud-store", "provisioning": "external", "reason": "Uses a storage account.",
             "capabilities": ["remote account"], "evidence": evidence,
             "local_assessment": {"candidate": "none", "outcome": "incompatible", "reason": "External account.",
                                  "unmet_capabilities": ["storage account"]}}],
            requirements={"AZURE_STORAGE_CONNECTION_STRING": {"type": "string", "required": True, "sensitive": True,
                "reason": "Storage connection", "binding": "environment", "provided_by": "team",
                "dependency": "cloud-store", "evidence": evidence},
                "OPENAI_ENDPOINT": {"type": "string", "required": True, "sensitive": False, "reason": "Model endpoint",
                "binding": "environment", "provided_by": "team", "dependency": "openai", "evidence": evidence}})
        component["dependencies"].append({"name": "openai", "provisioning": "external", "reason": "Hosted model.",
            "capabilities": ["chat completion"], "evidence": evidence,
            "local_assessment": {"candidate": "none", "outcome": "incompatible", "reason": "No local model.",
                                 "unmet_capabilities": ["hosted chat"]}})
        analysis = {"summary": "Storage", "components": [component], "connections": [], "blockers": [], "limitations": []}
        files = {repository: {"app.py": b"from azure.storage.blob import BlobServiceClient\nBlobServiceClient.from_connection_string(os.getenv('AZURE_STORAGE_CONNECTION_STRING'))\n"}}
        assign_emulators(analysis, files)
        view = findings_view(analysis)
        self.assertEqual(view["containers"][0]["service"], "blob")
        self.assertEqual([item["name"] for item in view["ask_team"]], ["OPENAI_ENDPOINT"])

    def test_a_service_word_in_a_name_does_not_select_an_emulator(self):
        repository = "a" * 32
        evidence = [{"path": "app.py", "line": 2}]
        files = {repository: {"app.py": b"import os\nos.getenv('COSMOS-ENDPOINT')\n"}}
        component = _component(repository, "worker", runtimes={"python": "3.12"}, evidence=evidence, requirements={
            "COSMOS-ENDPOINT": {"type": "string", "required": True, "sensitive": False, "format": "https_url",
                                "reason": "Address", "binding": "environment", "provided_by": "team",
                                "dependency": None, "evidence": evidence}})
        analysis = {"summary": "Worker", "components": [component], "connections": [], "blockers": [], "limitations": []}
        assign_emulators(analysis, files)
        self.assertFalse(analysis.get("emulator_containers"))
        self.assertEqual(component["input_requirements"]["COSMOS-ENDPOINT"]["provided_by"], "team")

    def test_an_unknown_service_without_a_client_becomes_external(self):
        repository = "a" * 32
        evidence = [{"path": "app.py", "line": 1}]
        files = {repository: {"app.py": b"import os\nprint('app')\n"}}
        names = ["data-lake", "discovery", "remote-app"]
        component = _component(repository, "worker", runtimes={"python": "3.12"}, evidence=evidence, dependencies=[
            {"name": name, "provisioning": "unknown", "reason": "Named by the source.", "capabilities": [name], "evidence": evidence}
            for name in names])
        analysis = {"summary": "Worker", "components": [component], "connections": [], "blockers": [], "limitations": []}
        assign_emulators(analysis, files)
        self.assertEqual([item["provisioning"] for item in component["dependencies"]], ["external", "external", "external"])
        self.assertEqual(unresolved_components(analysis), set())
        self.assertFalse(analysis.get("emulator_containers"))

    def test_same_source_asks_the_same_questions(self):
        from platform.source_versions import apply_source_versions
        repository = "a" * 32
        files = {repository: {
            "requirements.txt": b"flask\n",
            "app.py": b"import os\nos.getenv('OPENAI_ENDPOINT')\n",
            "store.py": b"import os\nfrom azure.storage.blob import BlobServiceClient\nconnection = os.getenv('AZURE_STORAGE_CONNECTION_STRING')\nBlobServiceClient.from_connection_string(connection)\n"}}
        evidence = [{"path": "app.py", "line": 2}]
        storage = [{"path": "store.py", "line": 2}]

        def findings(extra):
            return {"summary": "App", "components": [_component(
                repository, "api", runtimes={"python": None, "node": None}, evidence=evidence + storage, dependencies=[{
                    "name": "cloud-store", "provisioning": "external", "reason": "Storage.",
                    "capabilities": ["remote account"], "evidence": storage,
                    "local_assessment": {"candidate": "none", "outcome": "incompatible", "reason": "External.",
                                         "unmet_capabilities": ["storage"]}}],
                requirements={
                    "AZURE_STORAGE_CONNECTION_STRING": {"type": "string", "required": True, "sensitive": True,
                        "reason": "Storage", "binding": "environment", "provided_by": "team", "dependency": "cloud-store", "evidence": storage},
                    **extra})],
                "connections": [], "blockers": [], "limitations": []}

        first = findings({})
        second = findings({"MADE_UP_ENDPOINT": {"type": "string", "required": True, "sensitive": False, "reason": "Invented",
            "binding": "environment", "provided_by": "team", "dependency": "cloud-store", "evidence": evidence}})
        for analysis in (first, second):
            apply_source_versions(analysis, files)
            stabilize_questions(analysis, files)
        self.assertEqual(first["components"][0]["runtimes"], second["components"][0]["runtimes"])
        self.assertEqual(first["components"][0]["runtimes"], {"python": None})
        self.assertEqual(findings_view(first)["ask_team"], findings_view(second)["ask_team"])
        self.assertEqual([item["name"] for item in findings_view(first)["ask_team"]], ["OPENAI_ENDPOINT"])
        self.assertEqual(findings_view(first)["containers"][0]["service"], "blob")

    def test_simulator_list_is_shared_and_not_one_upload(self):
        from platform.emulators import emulator_instructions
        from platform.stages.services.match import service_id_for_text
        text = emulator_instructions()
        for service in ("Redis", "PostgreSQL", "MongoDB", "Kafka", "SQL Server", "Blob and generic object storage"):
            self.assertIn(service, text)
        self.assertNotIn("rag_app", text)
        self.assertEqual(service_id_for_text("from azure.storage.queue import QueueClient\n"), "queue")
        self.assertEqual(service_id_for_text("from azure.storage.blob import BlobServiceClient\n"), "blob")
        self.assertIsNone(service_id_for_text("hosted chat completion"))

    def test_blob_connection_is_not_asked_beside_openai(self):
        repository = "a" * 32
        evidence = [{"path": "app.py", "line": 1}]
        requirements = {}
        for name, reason in {
            "OPENAI_ENDPOINT": "Azure OpenAI base endpoint.",
            "OPENAI_API_KEY": "Credential for Azure OpenAI.",
            "AZURE_CONTENT_SAFETY_ENDPOINT": "Content Safety endpoint.",
            "AZURE_CONTENT_SAFETY_KEY": "Content Safety credential.",
            "AZURE_STORAGE_CONNECTION_STRING": "Blob connection string.",
        }.items():
            requirements[name] = {"type": "string", "required": True, "sensitive": "KEY" in name or "STRING" in name,
                                  "reason": reason, "binding": "environment", "provided_by": "team",
                                  "dependency": "azure", "evidence": evidence}
        component = _component(repository, "streamlit-ui", runtimes={"python": None, "streamlit": None},
                               evidence=evidence, dependencies=[{
                                   "name": "azure", "provisioning": "external", "reason": "Cloud services.",
                                   "capabilities": ["hosted chat", "blob storage"], "evidence": evidence,
                                   "local_assessment": {"candidate": "none", "outcome": "incompatible",
                                                        "reason": "External cloud.", "unmet_capabilities": ["cloud api"]}}],
                               requirements=requirements)
        analysis = {"summary": "UI", "components": [component], "connections": [], "blockers": [], "limitations": []}
        source = {repository: {
            "app.py": b"import os\nfrom azure.storage.blob import BlobServiceClient\nconnection = os.getenv('AZURE_STORAGE_CONNECTION_STRING')\nBlobServiceClient.from_connection_string(connection)\n",
            "chat.py": b"import os\nos.getenv('OPENAI_ENDPOINT')\nos.getenv('AZURE_CONTENT_SAFETY_KEY')\n",
        }}
        apply_source_versions(analysis, source)
        assign_emulators(analysis, source)
        view = findings_view(analysis)
        self.assertEqual([item["runtime"] for item in view["applications"]], ["python"])
        self.assertEqual(view["containers"][0]["service"], "blob")
        self.assertNotIn("AZURE_STORAGE_CONNECTION_STRING", [item["name"] for item in view["ask_team"]])
        self.assertIn("OPENAI_ENDPOINT", [item["name"] for item in view["ask_team"]])
        self.assertIn("AZURE_CONTENT_SAFETY_KEY", [item["name"] for item in view["ask_team"]])

    def test_simulator_image_matches_the_client_api_version_in_source(self):
        repository = "a" * 32
        evidence = [{"path": "app.py", "line": 1}]
        component = _component(repository, "api", runtimes={"python": "3.12"}, evidence=evidence, dependencies=[{
            "name": "azure-storage-blob", "provisioning": "unknown", "reason": "Stores blobs.",
            "capabilities": ["azure blob storage"], "evidence": evidence}], requirements={
            "AZURE_STORAGE_CONNECTION_STRING": {"type": "string", "required": True, "sensitive": True, "reason": "Blob.",
                                                "binding": "environment", "provided_by": "team", "dependency": "azure-storage-blob", "evidence": evidence}})
        analysis = {"summary": "Blob", "components": [component], "connections": [], "blockers": [], "limitations": []}
        files = {repository: {"requirements.txt": b"azure-storage-blob==12.31.0\n", "app.py": b"from azure.storage.blob import BlobServiceClient\n"}}
        assign_emulators(analysis, files)
        self.assertTrue(any("2026-10-06" in item for item in analysis["blockers"]))
        self.assertFalse(analysis.get("emulator_containers"))
        compatible = {"summary": "Blob", "components": [json.loads(json.dumps(component))], "connections": [], "blockers": [], "limitations": []}
        assign_emulators(compatible, {repository: {"requirements.txt": b"azure-storage-blob==12.30.0\n", "app.py": b"from azure.storage.blob import BlobServiceClient\n"}})
        self.assertEqual(compatible["emulator_containers"][0]["image"], "mcr.microsoft.com/azure-storage/azurite:3.37.0")
        self.assertEqual(compatible["emulator_containers"][0]["client_api"], "2026-06-06")
        unpinned = {"summary": "Blob", "components": [json.loads(json.dumps(component))], "connections": [], "blockers": [], "limitations": []}
        assign_emulators(unpinned, {repository: {"requirements.txt": b"azure-storage-blob\n", "app.py": b"from azure.storage.blob import BlobServiceClient\n"}})
        self.assertEqual(unpinned["emulator_containers"][0]["image"], "mcr.microsoft.com/azure-storage/azurite:3.37.0")
        self.assertEqual(unpinned["emulator_containers"][0]["client_bounds"], [{"package": "azure-storage-blob", "below": "12.31.0"}])
        nested = {"summary": "Blob", "components": [json.loads(json.dumps(component))], "connections": [], "blockers": [], "limitations": []}
        nested["components"][0]["directory"] = "services"
        assign_emulators(nested, {repository: {
            "requirements.txt": b"azure-storage-blob\n",
            "services/blob_service.py": b"from azure.storage.blob import BlobServiceClient\n"}})
        self.assertEqual(nested["emulator_containers"][0]["image"], "mcr.microsoft.com/azure-storage/azurite:3.37.0")
        self.assertEqual(nested["emulator_containers"][0]["client_bounds"], [{"package": "azure-storage-blob", "below": "12.31.0"}])
        redis = _component(repository, "cache", runtimes={"python": "3.12"}, dependencies=[{
            "name": "cache", "provisioning": "unknown", "reason": "Uses Redis.", "capabilities": ["redis"], "evidence": evidence}])
        other = {"summary": "Cache", "components": [redis], "connections": [], "blockers": [], "limitations": []}
        assign_emulators(other, {repository: {"requirements.txt": b"redis==5.0.0\n"}})
        self.assertEqual(other["emulator_containers"][0]["image"], "redis:7.4.2-alpine")
        newer = {"summary": "Future", "components": [json.loads(json.dumps(component))], "connections": [], "blockers": [], "limitations": []}
        assign_emulators(newer, {repository: {"app.py": b"from azure.storage.blob import BlobServiceClient\nx-ms-version: 2027-01-01\n"}})
        self.assertTrue(any("2027-01-01" in item for item in newer["blockers"]))
        self.assertFalse(newer.get("emulator_containers"))

    def test_emulated_service_resources_come_from_source_names(self):
        repository = "a" * 32
        evidence = [{"path": "routes/upload.py", "line": 1}]
        source = "\n".join([
            "from azure.storage.blob import BlobServiceClient",
            'upload_blob("uploadedfiles", "site_data.txt", cleaned_text)',
            'upload_blob("processedchunks", f"chunk_{idx}.txt", chunk)',
            'upload_blob("embeddings", "embeddings.json", payload)',
            'list_blobs("processedchunks")',
        ])
        component = _component(repository, "api", runtimes={"python": "3.12"}, evidence=evidence, dependencies=[{
            "name": "azure-storage-blob", "provisioning": "emulated", "reason": "Stores blobs.",
            "capabilities": ["azure blob"], "evidence": evidence}])
        analysis = {"summary": "Blob", "components": [component], "connections": [], "blockers": [], "limitations": []}
        found = service_resources(analysis, {repository: {"routes/upload.py": source.encode()}})
        self.assertEqual([(item["service"], item["name"], item["label"]) for item in found], [
            ("blob", "embeddings", "container"),
            ("blob", "processedchunks", "container"),
            ("blob", "uploadedfiles", "container"),
        ])
        from platform.service_resources import resource_request
        request = resource_request("blob", "embeddings")
        self.assertEqual(request["headers"]["x-ms-version"], "2021-12-02")
        self.assertEqual(request["headers"]["Content-Length"], "0")
        queue = _component(repository, "worker", runtimes={"python": "3.12"}, dependencies=[{
            "name": "orders", "provisioning": "emulated", "reason": "Sends messages.",
            "capabilities": ["azure queue"], "evidence": evidence}])
        queued = service_resources(
            {"summary": "Queue", "components": [queue], "connections": [], "blockers": [], "limitations": []},
            {repository: {"worker.py": b'from azure.storage.queue import QueueClient\ncreate_queue("orders")\n'}})
        self.assertEqual([(item["service"], item["name"], item["label"]) for item in queued], [
            ("queue", "orders", "queue"),
        ])

    def test_json2_asks_only_for_a_missing_version_or_external_endpoint(self):
        repository = "a" * 32
        evidence = [{"path": "app.py", "line": 1}]
        files = {"app.py": b"import os\nprint(os.getenv('SPEECH_KEY'))\n# START_COMMAND\n"}
        speech = {"name": "speech", "provisioning": "unknown", "reason": "Transcription.", "capabilities": ["speech transcription"], "evidence": evidence}
        component = _component(repository, "api", runtimes={"python": None}, evidence=[{"path": "app.py", "line": 2}], dependencies=[speech], requirements={
            "SPEECH_KEY": {"type": "string", "required": True, "sensitive": True, "reason": "Speech key",
                           "binding": "environment", "provided_by": "team", "dependency": "speech", "evidence": [{"path": "app.py", "line": 2}]}})
        analysis = validate_analysis({"summary": "Speech", "components": [component], "connections": [], "blockers": [], "limitations": [],
                                      "repository_dispositions": [{"repository_id": repository, "role": "application", "component_ids": ["api"],
                                                                   "reason": "API", "evidence": evidence}]}, {repository: files})
        apply_source_versions(analysis, {repository: files})
        assign_emulators(analysis)
        view = findings_view(analysis)
        self.assertIsNone(view["applications"][0]["version"])
        self.assertEqual([item["name"] for item in view["ask_team"]], ["SPEECH_KEY"])
        self.assertFalse(__import__("platform.emulators", fromlist=["is_endpoint_or_key"]).is_endpoint_or_key("START_COMMAND"))
        self.assertEqual(view["containers"], [])

    def test_related_openai_chat_dependency_is_external_with_the_saved_endpoint(self):
        repository = "a" * 32
        evidence = [{"path": "app.py", "line": 1}]
        assessment = {"candidate": "docker emulator", "outcome": "incompatible", "reason": "No emulator.",
                      "unmet_capabilities": ["text embeddings generation"]}
        requirements = {}
        for name, dependency in {
            "OPENAI_ENDPOINT": "azure-openai-embeddings",
            "OPENAI_API_KEY": "azure-openai-embeddings",
            "OPENAI_CHAT_ENGINE": "azure-openai-chat",
        }.items():
            requirements[name] = {"type": "string", "required": True, "sensitive": name.endswith("KEY"),
                                  "reason": name, "binding": "environment", "provided_by": "team",
                                  "dependency": dependency, "evidence": evidence}
        component = _component(repository, "fastapi-backend", runtimes={"python": "3.12"}, evidence=evidence, dependencies=[
            {"name": "azure-openai-embeddings", "provisioning": "external", "reason": "Embeddings.",
             "capabilities": ["text embeddings generation"], "evidence": evidence, "local_assessment": assessment},
            {"name": "azure-openai-chat", "provisioning": "unknown", "reason": "Chat completion.",
             "capabilities": ["chat completion"], "evidence": evidence,
             "local_assessment": {"candidate": None, "outcome": "unknown", "reason": "No document.", "unmet_capabilities": []}}],
            requirements=requirements)
        analysis = {"summary": "API", "components": [component], "connections": [], "blockers": [], "limitations": []}
        assign_emulators(analysis)
        chat = component["dependencies"][1]
        self.assertTrue(external_required(chat))
        self.assertEqual(unresolved_components(analysis), set())
        self.assertIn("OPENAI_CHAT_ENGINE", [item["name"] for item in findings_view(analysis)["ask_team"]])

    def test_library_left_unknown_does_not_block_when_its_service_is_external(self):
        repository = "a" * 32
        evidence = [{"path": "app.py", "line": 1}]
        assessment = {"candidate": "docker emulator", "outcome": "incompatible", "reason": "No emulator.",
                      "unmet_capabilities": ["external service"]}
        component = _component(repository, "rag-chat-app", runtimes={"python": "3.12"}, evidence=evidence, dependencies=[
            {"name": "openai", "provisioning": "unknown", "reason": "Client library.", "capabilities": ["chat completion"], "evidence": evidence,
             "local_assessment": {"candidate": None, "outcome": "unknown", "reason": "Not assessed.", "unmet_capabilities": []}},
            {"name": "external-service", "provisioning": "external", "reason": "Hosted model.", "capabilities": ["external service"], "evidence": evidence,
             "local_assessment": assessment}], requirements={
            "OPENAI_ENDPOINT": {"type": "string", "required": True, "sensitive": False, "reason": "Endpoint",
                                "binding": "environment", "provided_by": "team", "dependency": "external-service", "evidence": evidence},
            "OPENAI_API_VERSION": {"type": "string", "required": True, "sensitive": False, "reason": "API version",
                                   "binding": "environment", "provided_by": "team", "dependency": "external-service", "evidence": evidence}})
        analysis = {"summary": "App", "components": [component], "connections": [], "blockers": [
            "Resolve dependency rag-chat-app/openai before requesting inputs."], "limitations": []}
        assign_emulators(analysis)
        self.assertEqual(component["dependencies"][0]["provisioning"], "local")
        self.assertEqual(unresolved_components(analysis), set())
        self.assertEqual(planning_concerns(analysis), [])

    def test_a_real_environment_read_is_kept_when_the_citation_is_another_line(self):
        repository = "a" * 32
        cited = [{"path": "app.py", "line": 2}]
        source = b'import os\n# AZURE_STORAGE_CONNECTION_STRING\nconnection = os.getenv("AZURE_STORAGE_CONNECTION_STRING")\n'
        assessment = {"candidate": "docker emulator", "outcome": "incompatible", "reason": "External.",
                      "unmet_capabilities": ["storage"]}
        component = _component(repository, "api", runtimes={"python": "3.12"}, evidence=[{"path": "app.py", "line": 1}], dependencies=[{
            "name": "storage", "provisioning": "external", "reason": "Storage.", "capabilities": ["blob"], "evidence": [{"path": "app.py", "line": 3}],
            "local_assessment": assessment}], requirements={
            "AZURE_STORAGE_CONNECTION_STRING": {"type": "string", "required": True, "sensitive": True, "reason": "Storage.",
                                                "binding": "environment", "provided_by": "team", "dependency": "storage", "evidence": cited}})
        analysis = validate_analysis({"summary": "API", "components": [component], "connections": [], "blockers": [], "limitations": [],
                                      "repository_dispositions": [{"repository_id": repository, "role": "application", "component_ids": ["api"],
                                                                   "reason": "API", "evidence": [{"path": "app.py", "line": 1}]}]},
                                     {repository: {"app.py": source}})
        saved = analysis["components"][0]["input_requirements"]["AZURE_STORAGE_CONNECTION_STRING"]
        self.assertEqual(saved["evidence"], [{"path": "app.py", "line": 3}])
        self.assertTrue(saved["binding_supported"])

    def test_a_setting_helper_counts_as_an_environment_read(self):
        repository = "a" * 32
        source = "\n".join([
            "import os",
            "def _setting(name):",
            "    return os.getenv(name)",
            'connection = _setting("AZURE_STORAGE_CONNECTION_STRING")',
        ]).encode()
        evidence = [{"path": "blob_service.py", "line": 4}]
        assessment = {"candidate": "docker emulator", "outcome": "incompatible", "reason": "External.",
                      "unmet_capabilities": ["storage"]}
        component = _component(repository, "backend-api", runtimes={"python": "3.12"}, evidence=evidence, dependencies=[{
            "name": "storage", "provisioning": "external", "reason": "Storage.", "capabilities": ["blob"], "evidence": evidence,
            "local_assessment": assessment}], requirements={
            "AZURE_STORAGE_CONNECTION_STRING": {"type": "string", "required": True, "sensitive": True, "reason": "Storage.",
                                                "binding": "environment", "provided_by": "team", "dependency": "storage", "evidence": evidence}})
        analysis = validate_analysis({"summary": "API", "components": [component], "connections": [], "blockers": [], "limitations": [],
                                      "repository_dispositions": [{"repository_id": repository, "role": "application", "component_ids": ["backend-api"],
                                                                   "reason": "API", "evidence": evidence}]},
                                     {repository: {"blob_service.py": source}})
        saved = analysis["components"][0]["input_requirements"]["AZURE_STORAGE_CONNECTION_STRING"]
        self.assertTrue(saved["binding_supported"])

    def test_external_service_blocker_is_rejected_and_a_platform_limit_remains(self):
        repository = "a" * 32
        evidence = [{"path": "app.py", "line": 1}]
        assessment = {"candidate": "docker emulator", "outcome": "incompatible", "reason": "No emulator.",
                      "unmet_capabilities": ["chat completion"]}
        component = _component(repository, "fastapi-backend", runtimes={"python": "3.12"}, evidence=evidence, dependencies=[{
            "name": "azure-openai-chat", "provisioning": "external", "reason": "Chat completion.",
            "capabilities": ["chat completion"], "evidence": evidence, "local_assessment": assessment}], requirements={
            "OPENAI_ENDPOINT": {"type": "string", "required": True, "sensitive": False, "reason": "Endpoint",
                                "binding": "environment", "provided_by": "team", "dependency": "azure-openai-chat", "evidence": evidence},
            "OPENAI_CHAT_ENGINE": {"type": "string", "required": True, "sensitive": False, "reason": "Deployment name",
                                   "binding": "environment", "provided_by": "team", "dependency": "azure-openai-chat", "evidence": evidence}})
        analysis = {"summary": "API", "components": [component], "connections": [], "blockers": [], "limitations": [],
                    "repository_dispositions": [{"repository_id": repository, "role": "application", "component_ids": ["fastapi-backend"],
                                                 "reason": "API", "evidence": evidence}]}
        files = {repository: {"app.py": b"print('api')\n"}}
        profile = {"schema_version": 3, "name": "blocked", "protected": ["app.py"],
                   "review": {"dependencies_confirmed": True, "data_confirmed": True, "limitations": []},
                   "runtime_network": {"mode": "internet"}}
        external_plan = {"summary": "External services", "profile": profile, "generated_files": {}, "input_bindings": [],
                         "platform_bindings": [], "dependency_bindings": [], "local_secrets": [],
                         "blockers": ["Azure OpenAI chat is external and must be satisfied by runtime inputs."],
                         "blocker_details": [{"blocker_index": 0, "category": "unsupported_platform", "component_id": "fastapi-backend",
                                              "reference": None, "requirement": "Chat completion is not available as a local emulator target.",
                                              "evidence": evidence}]}
        with self.assertRaisesRegex(RunnerError, "Return the application plan"):
            validate_plan(external_plan, analysis, files)
        platform_plan = {**external_plan, "blockers": ["The application requires a Windows-only named pipe."],
                         "blocker_details": [{**external_plan["blocker_details"][0],
                                              "requirement": "A Windows named pipe cannot be hosted on this Linux runner."}]}
        self.assertEqual(validate_plan(platform_plan, analysis, files)["blockers"], platform_plan["blockers"])
        supplied = json.loads(json.dumps(analysis))
        supplied["components"][0]["runtimes"] = {"python": "3.12"}
        supplied["blockers"] = [
            "Azure OpenAI chat is external and must be satisfied by runtime inputs.",
            "Resolve dependency fastapi-backend/azure-openai-chat before requesting inputs.",
        ]
        supplied["setup_concerns"] = ["Python version is not stated in the repository, so it remains null."]
        self.assertEqual(planning_concerns(supplied), [])

    def test_a_localhost_child_does_not_block_the_named_page_program(self):
        repository = "a" * 32
        evidence = [{"path": "app.py", "line": 4}]
        source = (
            "import streamlit as st\n"
            "st.set_page_config(page_title='RAG')\n"
            "import subprocess, sys\n"
            "subprocess.Popen([sys.executable, '-m', 'uvicorn', 'main:app', '--host', '127.0.0.1', '--port', '8000'])\n"
        ).encode()
        component = _component(repository, "web", runtimes={"python": "3.12"}, evidence=evidence)
        analysis = {"summary": "Page", "components": [component], "connections": [], "blockers": [], "limitations": [],
                    "repository_dispositions": [{"repository_id": repository, "role": "application", "component_ids": ["web"],
                                                 "reason": "Page", "evidence": evidence}]}
        files = {repository: {"app.py": source}}
        profile = {"schema_version": 3, "name": "blocked", "protected": ["app.py"],
                   "review": {"dependencies_confirmed": True, "data_confirmed": True, "limitations": []},
                   "runtime_network": {"mode": "internet"}}
        refusal = ("The supplied findings only document an internal localhost child backend command launched from app.py, "
                   "not a valid page-listening start command for the UI.")
        detail = {"blocker_index": 0, "category": "unsupported_platform", "component_id": "web",
                  "reference": None, "requirement": "No page-listening start command is recorded.", "evidence": evidence}
        plan = {"summary": "Blocked", "profile": profile, "generated_files": {}, "input_bindings": [],
                "platform_bindings": [], "dependency_bindings": [], "local_secrets": [],
                "blockers": [refusal], "blocker_details": [detail]}
        with self.assertRaisesRegex(RunnerError, "streamlit") as caught:
            validate_plan(plan, analysis, files)
        self.assertIn("8000", str(caught.exception))
        self.assertIn("blockers []", str(caught.exception))
        windows = {**plan, "blockers": ["The application requires a Windows-only named pipe."],
                   "blocker_details": [{**detail, "requirement": "A Windows named pipe cannot be hosted on this Linux runner."}]}
        self.assertEqual(validate_plan(windows, analysis, files)["blockers"], windows["blockers"])
        mixed = {**plan, "blockers": [refusal, windows["blockers"][0]],
                 "blocker_details": [detail, {**detail, "blocker_index": 1, "requirement": windows["blocker_details"][0]["requirement"]}]}
        self.assertEqual(validate_plan(mixed, analysis, files)["blockers"], windows["blockers"])
        plain = {repository: {"app.py": b"print('web')\nprint('still')\nprint('here')\nprint('done')\n"}}
        self.assertEqual(validate_plan(plan, analysis, plain)["blockers"], [refusal])

    def test_emulated_service_settings_are_not_planning_concerns(self):
        repository = "a" * 32
        evidence = [{"path": "routes/upload.py", "line": 1}]
        component = _component(repository, "rag-chat-backend", runtimes={"python": "3.12"}, evidence=evidence, dependencies=[{
            "name": "azure-storage-blob", "provisioning": "emulated", "reason": "Stores blobs.",
            "capabilities": ["azure blob"], "evidence": evidence}], requirements={
            "AZURE_STORAGE_CONNECTION_STRING": {"type": "string", "required": True, "sensitive": True, "reason": "Blob.",
                                                "binding": "environment", "provided_by": "platform", "dependency": "azure-storage-blob", "evidence": evidence}})
        analysis = {"summary": "Blob", "components": [component], "connections": [], "blockers": [
            "AZURE_STORAGE_CONNECTION_STRING must be set for blob storage.",
            "Create container uploadedfiles before the application starts.",
            "The start command is missing.",
        ], "limitations": [], "setup_concerns": ["The Redis cache still needs its endpoint."]}
        files = {repository: {"routes/upload.py": b'from azure.storage.blob import BlobServiceClient\nupload_blob("uploadedfiles", "site_data.txt", text)\n'}}
        self.assertEqual(planning_concerns(analysis, files), ["The Redis cache still needs its endpoint.", "The start command is missing."])

    def test_a_function_parameter_is_not_a_planning_concern(self):
        repository = "a" * 32
        evidence = [{"path": "app.py", "line": 1}]
        component = _component(repository, "web", runtimes={"python": "3.12"}, evidence=evidence, requirements={
            "COSMOS-ENDPOINT": {"type": "string", "required": True, "sensitive": False, "reason": "Address.",
                                "binding": "environment", "provided_by": "platform", "dependency": None, "evidence": evidence}})
        analysis = {"summary": "Web", "components": [component], "connections": [], "blockers": [
            "Set MAAS_URL for the client.",
            "Resolve dependency web/MaaS HTTP service before requesting inputs.",
            "COSMOS-ENDPOINT must be set.",
            "The start command is missing.",
        ], "limitations": []}
        files = {repository: {"app.py": b"import os\nclass Client:\n    def __init__(self, maas_url):\n        self.url = maas_url\nos.getenv('COSMOS-ENDPOINT')\n"}}
        component["dependencies"] = [{"name": "MaaS HTTP service", "provisioning": "unknown", "reason": "HTTP client.",
                                      "capabilities": ["http"], "evidence": evidence}]
        self.assertEqual(planning_concerns(analysis, files), ["COSMOS-ENDPOINT must be set.", "The start command is missing."])

    def test_a_library_data_path_stays_writable_and_a_missing_file_is_reported(self):
        repository = "a" * 32
        saved = {"applications": [{"install": [{"argv": ["python", "-c", "os.makedirs('/usr/local/nltk_data')\nnltk.download('punkt_tab')\n"]}]}]}
        _writable_library_data(saved)
        self.assertIn("/tmp/nltk_data", saved["applications"][0]["install"][0]["argv"][2])
        self.assertNotIn("/usr/local/nltk_data", saved["applications"][0]["install"][0]["argv"][2])
        from platform.plan_proof import referenced_files
        files = {repository: {"requirements.txt": b"nltk\n", "app.py": b"print('hi')\n"}}
        plan = {"profile": {"applications": [{"install": [{"argv": ["pip", "install", "-r", "requirements.txt"], "timeout": 120, "directory": "."}]}]}}
        self.assertEqual(referenced_files(plan, files), [])
        self.assertEqual(referenced_files({"profile": {"applications": [{"start": ["python", "missing.py"], "install": []}]}}, files), ["missing.py"])

    def test_certificate_setting_uses_the_imported_file_path(self):
        repository = "a" * 32
        mounted = f"/work/source/repositories/{repository}/certs/corp.crt"
        profile = {"applications": [{"name": "web", "application_dir": "repositories/" + repository, "environment": {
            "REQUESTS_CA_BUNDLE": "/work/source/certs/corp.crt",
            "SSL_CERT_FILE": "/etc/ssl/certs/ca-certificates.crt",
            "PIP_CERT": "/work/source/certs/missing.crt",
            "SSL_VERIFY": "true",
        }, "runtime_environment": {"CURL_CA_BUNDLE": "C:\\certs\\corp.crt"}}]}
        _place_certificate_files(profile, {repository: {"certs/corp.crt": b"cert"}})
        environment = profile["applications"][0]["environment"]
        self.assertEqual(environment["REQUESTS_CA_BUNDLE"], mounted)
        self.assertEqual(environment["SSL_CERT_FILE"], "/etc/ssl/certs/ca-certificates.crt")
        self.assertNotIn("PIP_CERT", environment)
        self.assertEqual(environment["SSL_VERIFY"], "true")
        self.assertEqual(profile["applications"][0]["runtime_environment"]["CURL_CA_BUNDLE"], mounted)

    def test_instructions_keep_the_program_that_stays_running(self):
        from platform.project_plan import PLANNING_INSTRUCTIONS
        from platform.setup_agent import INSTRUCTIONS
        self.assertIn("third-party package", PLANNING_INSTRUCTIONS)
        self.assertIn("program that stays running", INSTRUCTIONS)

    def test_deployment_name_does_not_block_a_plan_for_a_saved_endpoint(self):
        repository = "a" * 32
        evidence = [{"path": "app.py", "line": 1}]
        files = {repository: {"app.py": b"print('web')\n"}}
        assessment = {"candidate": "docker emulator", "outcome": "incompatible", "reason": "No emulator.",
                      "unmet_capabilities": ["chat completion"]}
        web = _component(repository, "web", runtimes={"python": "3.12"}, evidence=evidence, dependencies=[{
            "name": "azure-openai-chat", "provisioning": "external", "reason": "Chat.",
            "capabilities": ["chat completion"], "evidence": evidence, "local_assessment": assessment}], requirements={
            "OPENAI_ENDPOINT": {"type": "string", "required": True, "sensitive": False, "reason": "Endpoint",
                                "binding": "environment", "provided_by": "team", "dependency": "azure-openai-chat", "evidence": evidence},
            "OPENAI_CHAT_ENGINE": {"type": "string", "required": True, "sensitive": False, "reason": "Deployment name",
                                   "binding": "environment", "provided_by": "team", "dependency": "azure-openai-chat", "evidence": evidence}})
        analysis = {"summary": "Web", "components": [web], "connections": [], "blockers": [], "limitations": [],
                    "repository_dispositions": [{"repository_id": repository, "role": "application", "component_ids": ["web"],
                                                 "reason": "Web", "evidence": evidence}]}
        profile = manual_profile()
        profile["applications"][0].update(name="web", readiness=[{"probe": "tcp", "port": 8080}])
        plan = {"summary": "Web setup", "profile": profile, "generated_files": {}, "input_bindings": [],
                "platform_bindings": [], "dependency_bindings": [], "local_secrets": [], "blockers": [], "blocker_resolutions": [],
                "blocker_details": [{"blocker_index": 0, "category": "unsupported_platform", "component_id": "web",
                                     "reference": None, "requirement": "Leftover detail after blockers were cleared.",
                                     "evidence": evidence}]}
        validated = validate_plan(plan, analysis, files)
        self.assertEqual(validated["blocker_details"], [])
        self.assertEqual([item["variable"] for item in validated["input_bindings"]], ["OPENAI_ENDPOINT", "OPENAI_CHAT_ENGINE"])
        again = validate_plan(validated, analysis, files)
        self.assertIn("service_resources", again["profile"])

    def test_localhost_page_is_the_process_that_starts(self):
        repository = "a" * 32
        evidence = [{"path": "app.py", "line": 1}]
        files = {repository: {"app.py": b"print('ui')\n"}}
        api = _component(repository, "backend-api", runtimes={"python": "3.12"}, evidence=evidence)
        api["entrypoints"] = ["uvicorn main:app --host 127.0.0.1 --port 8000"]
        ui = _component(repository, "ui", runtimes={"python": "3.12"}, evidence=evidence)
        ui["entrypoints"] = ["flask run --port 5000"]
        analysis = {"summary": "UI and API", "components": [api, ui], "connections": [
            {"source": "ui", "target": "backend-api", "description": "Calls the API on 127.0.0.1:8000."}],
            "blockers": [], "limitations": [],
            "repository_dispositions": [{"repository_id": repository, "role": "application", "component_ids": ["backend-api", "ui"],
                                         "reason": "One project", "evidence": evidence}]}
        profile = manual_profile()
        profile["applications"][0].update(name="backend-api", start=["uvicorn", "main:app", "--host", "127.0.0.1", "--port", "8000"],
                                           ports=[{"name": "api", "container_port": 8000, "protocol": "http"}],
                                           readiness=[{"probe": "tcp", "port": 8000, "timeout": 30}])
        plan = {"summary": "API only", "profile": profile, "generated_files": {}, "input_bindings": [],
                "platform_bindings": [], "dependency_bindings": [], "local_secrets": [], "blockers": [], "blocker_resolutions": []}
        validated = validate_plan(plan, analysis, files)
        self.assertEqual(validated["profile"]["applications"][0]["start"], ["flask", "run", "--port", "5000"])
        self.assertEqual(validated["profile"]["applications"][0]["ports"][0]["container_port"], 5000)
        self.assertEqual(_command_port(["streamlit", "run", "app.py", "--server.port", "8501"]), 8501)
        self.assertIsNone(_command_port(["streamlit", "run", "app.py"]))

    def test_one_component_starts_the_recorded_page_command(self):
        repository = "c" * 32
        evidence = [{"path": "app.py", "line": 1}]
        files = {repository: {"app.py": b"import subprocess, sys\nsubprocess.Popen([sys.executable, '-m', 'uvicorn', 'main:app', '--host', '127.0.0.1', '--port', '8000'])\n"}}
        component = _component(repository, "backend-api", runtimes={"python": "3.12"}, evidence=evidence)
        component["entrypoints"] = ["uvicorn main:app --host 127.0.0.1 --port 8000"]
        analysis = {"summary": "Page starts API", "components": [component], "connections": [], "blockers": [], "limitations": [],
                    "repository_dispositions": [{"repository_id": repository, "role": "application", "component_ids": ["backend-api"],
                                                 "reason": "One project", "evidence": evidence}]}
        with self.assertRaises(ReviewError) as failure:
            validate_analysis(json.loads(json.dumps(analysis)), files)
        self.assertIn("127.0.0.1", str(failure.exception))
        self.assertIn("app.py", str(failure.exception))
        component["entrypoints"] = ["app.py", "uvicorn main:app --host 127.0.0.1 --port 8000"]
        validate_analysis(json.loads(json.dumps(analysis)), files)
        component["entrypoints"] = ["flask run app.py --port 5000", "uvicorn main:app --host 127.0.0.1 --port 8000"]
        validate_analysis(json.loads(json.dumps(analysis)), files)
        component["entrypoints"] = ["streamlit run app.py --server.port 8501", "uvicorn main:app --host 127.0.0.1 --port 8000"]
        accepted = validate_analysis(json.loads(json.dumps(analysis)), files)
        profile = manual_profile()
        profile["applications"][0].update(name="backend-api", start=["uvicorn", "main:app", "--host", "127.0.0.1", "--port", "8000"],
                                           ports=[{"name": "http", "container_port": 8000, "protocol": "http"}],
                                           readiness=[{"probe": "tcp", "port": 8000, "timeout": 30}])
        plan = {"summary": "Child command", "profile": profile, "generated_files": {}, "input_bindings": [],
                "platform_bindings": [], "dependency_bindings": [], "local_secrets": [], "blockers": [], "blocker_resolutions": []}
        validated = validate_plan(plan, accepted, files)
        application = validated["profile"]["applications"][0]
        self.assertEqual(application["name"], "backend-api")
        self.assertEqual(application["start"], ["streamlit", "run", "app.py", "--server.port", "8501"])
        self.assertEqual(application["ports"][0]["container_port"], 8501)

    def test_page_start_cannot_reuse_the_child_port(self):
        from platform.project_inputs import listening_start_correction
        source = "\n".join([
            "import streamlit as st",
            "import subprocess, sys",
            "st.set_page_config(page_title='RAG')",
            'subprocess.Popen([sys.executable, "-m", "uvicorn", "main:app", "--host", "127.0.0.1", "--port", "8000"])',
        ])
        files = {"app.py": source.encode()}
        component = {"component_id": "web", "directory": ".", "entrypoints": ["app.py"]}
        reused = listening_start_correction(component, files, ["streamlit", "run", "app.py", "--server.port", "8000"])
        self.assertIn("different listening port", reused)
        self.assertIsNone(listening_start_correction(component, files, ["streamlit", "run", "app.py", "--server.port", "8501"]))

    def test_language_command_is_kept_when_the_file_opens_the_port(self):
        repository = "d" * 32
        evidence = [{"path": "app.py", "line": 1}]
        files = {repository: {"app.py": b"app.run(port=5000)\nsubprocess.Popen(['helper', '--host', '127.0.0.1', '--port', '9000'])\n"}}
        component = _component(repository, "web", runtimes={"python": "3.12"}, evidence=evidence)
        component["entrypoints"] = ["python app.py --port 5000", "helper --host 127.0.0.1 --port 9000"]
        analysis = {"summary": "Server starts a child", "components": [component], "connections": [], "blockers": [], "limitations": [],
                    "repository_dispositions": [{"repository_id": repository, "role": "application", "component_ids": ["web"],
                                                 "reason": "One project", "evidence": evidence}]}
        accepted = validate_analysis(analysis, files)
        self.assertEqual(accepted["components"][0]["entrypoints"][0], "python app.py --port 5000")

    def test_plan_starts_the_program_the_launch_file_imports(self):
        repository = "e" * 32
        evidence = [{"path": "app.py", "line": 1}]
        source = b"import streamlit as st\nst.set_page_config(page_title='Chat')\nsubprocess.Popen([sys.executable, '-m', 'uvicorn', 'main:app', '--host', '127.0.0.1', '--port', '8000'])\n"
        files = {repository: {"app.py": source}}
        component = _component(repository, "rag-chat-backend", runtimes={"python": "3.12"}, evidence=evidence)
        component["entrypoints"] = ["app.py", "-m uvicorn main:app --host 127.0.0.1 --port 8000"]
        analysis = {"summary": "Page starts API", "components": [component], "connections": [], "blockers": [], "limitations": [],
                    "repository_dispositions": [{"repository_id": repository, "role": "application", "component_ids": ["rag-chat-backend"],
                                                 "reason": "One project", "evidence": evidence}]}
        accepted = validate_analysis(json.loads(json.dumps(analysis)), files)
        profile = manual_profile()
        profile["applications"][0].update(name="rag-chat-backend", start=["uvicorn", "main:app", "--host", "127.0.0.1", "--port", "8000"],
                                           ports=[{"name": "http", "container_port": 8000, "protocol": "http"}],
                                           readiness=[{"probe": "tcp", "port": 8000, "timeout": 30}])
        plan = {"summary": "Child command", "profile": profile, "generated_files": {}, "input_bindings": [],
                "platform_bindings": [], "dependency_bindings": [], "local_secrets": [], "blockers": [], "blocker_resolutions": []}
        with self.assertRaises(RunnerError) as failure:
            validate_plan(json.loads(json.dumps(plan)), accepted, files)
        self.assertIn("streamlit", str(failure.exception))
        profile["applications"][0]["start"] = ["streamlit", "run", "app.py", "--server.port", "8501"]
        validated = validate_plan(plan, accepted, files)
        self.assertEqual(validated["profile"]["applications"][0]["start"], ["streamlit", "run", "app.py", "--server.port", "8501"])
        self.assertEqual(validated["profile"]["applications"][0]["ports"][0]["container_port"], 8501)

    def test_localhost_page_and_service_share_one_container(self):
        repository = "a" * 32
        evidence = [{"path": "app.py", "line": 1}]
        files = {repository: {"app.py": b"print('ui')\n", "main.py": b"print('api')\n"}}
        api = _component(repository, "backend-api", runtimes={"python": "3.12"}, evidence=[{"path": "main.py", "line": 1}], requirements={
            "AZURE_STORAGE_CONNECTION_STRING": {"type": "string", "required": True, "sensitive": True, "reason": "Blob.",
                                                "binding": "environment", "provided_by": "platform", "dependency": "azure-storage-blob", "evidence": [{"path": "main.py", "line": 1}]}})
        api["dependencies"] = [{"name": "azure-storage-blob", "provisioning": "emulated", "reason": "Blob.",
                                "capabilities": ["azure blob"], "evidence": [{"path": "main.py", "line": 1}]}]
        ui = _component(repository, "frontend-ui", runtimes={"python": "3.12"}, evidence=evidence)
        ui["entrypoints"] = ["streamlit run app.py --server.port 8501"]
        analysis = {"summary": "UI and API", "components": [api, ui], "connections": [
            {"source": "frontend-ui", "target": "backend-api", "description": "Starts the API on 127.0.0.1:8000."}],
            "blockers": [], "limitations": [],
            "emulator_containers": [{"service": "blob", "image": "mcr.microsoft.com/azure-storage/azurite:3.33.0", "port": 10000,
                                     "limitation": "Blob operations only, using Azurite."}],
            "repository_dispositions": [{"repository_id": repository, "role": "application", "component_ids": ["backend-api", "frontend-ui"],
                                         "reason": "One project", "evidence": evidence}]}
        profile = manual_profile()
        profile["applications"][0].update(name="frontend-ui", start=["streamlit", "run", "app.py", "--server.port", "8501"],
                                           ports=[{"name": "web", "container_port": 8501, "protocol": "http"}],
                                           readiness=[{"probe": "tcp", "port": 8501, "timeout": 30}])
        profile["applications"].append({**manual_profile()["applications"][0], "name": "backend-api",
                                         "start": ["uvicorn", "main:app", "--host", "127.0.0.1", "--port", "8000"],
                                         "ports": [{"name": "api", "container_port": 8000, "protocol": "http"}],
                                         "readiness": [{"probe": "tcp", "port": 8000, "timeout": 30}]})
        plan = {"summary": "Split", "profile": profile, "generated_files": {}, "input_bindings": [],
                "platform_bindings": [], "dependency_bindings": [
                    {"repository_id": repository, "component_id": "frontend-ui", "dependency": "backend-api",
                     "target": "backend-api", "ports": {}}],
                "local_secrets": [], "blockers": [], "blocker_resolutions": []}
        profile["services"] = [{"name": "backend-api", "image": "python:3.12-slim", "fidelity": "mocked",
                                "readiness": {"probe": "process", "timeout": 30}}]
        ui["dependencies"] = [{"name": "backend-api", "provisioning": "local", "reason": "Same process.",
                               "capabilities": ["local api"], "evidence": evidence}]
        validated = validate_plan(plan, analysis, files)
        self.assertEqual([item["name"] for item in validated["profile"]["applications"]], ["frontend-ui"])
        self.assertEqual(validated["platform_bindings"][0]["target"], "frontend-ui")
        self.assertEqual(validated["dependency_bindings"][0]["target"], "frontend-ui")
        self.assertFalse(any(item.get("name") == "backend-api" for item in validated["profile"]["services"]))

    def test_plan_inserts_emulator_and_cross_repo_link(self):
        repository = "a" * 32
        other = "b" * 32
        evidence = [{"path": "app.py", "line": 1}]
        files = {repository: {"app.py": b"import redis\nprint('web')\n"}, other: {"main.py": b"print('api')\n"}}
        web = _component(repository, "web", runtimes={"python": "3.12"}, evidence=evidence, dependencies=[
            {"name": "cache", "provisioning": "emulated", "reason": "Uses Redis.", "capabilities": ["redis"], "evidence": evidence}])
        api = _component(other, "api", runtimes={"python": "3.12"}, evidence=[{"path": "main.py", "line": 1}])
        analysis = {"summary": "Linked", "components": [web, api], "connections": [
            {"source": "web", "target": "api", "description": "HTTP"}], "blockers": [], "limitations": [],
            "repository_dispositions": [
                {"repository_id": repository, "role": "application", "component_ids": ["web"], "reason": "Web", "evidence": evidence},
                {"repository_id": other, "role": "application", "component_ids": ["api"], "reason": "API", "evidence": [{"path": "main.py", "line": 1}]}]}
        assign_emulators(analysis, files)
        profile = manual_profile()
        profile["applications"][0].update(name="web", readiness=[{"probe": "tcp", "port": 8080}])
        profile["applications"].append({**manual_profile()["applications"][0], "name": "api", "start": ["python", "main.py"],
                                        "readiness": [{"probe": "tcp", "port": 8081}]})
        plan = {"summary": "Linked setup", "profile": profile, "generated_files": {}, "input_bindings": [],
                "platform_bindings": [], "dependency_bindings": [], "local_secrets": [], "blockers": [],
                "blocker_resolutions": []}
        validated = validate_plan(plan, analysis, files)
        names = {item["name"] for item in validated["profile"]["services"]}
        self.assertIn("redis", names)
        self.assertIn("api", validated["profile"]["applications"][0]["depends_on"])
        self.assertIn("redis", validated["profile"]["applications"][0]["depends_on"])

    def test_one_blob_container_replaces_a_duplicate_azurite_service(self):
        from platform.emulators import apply_platform_plan
        repository = "a" * 32
        evidence = [{"path": "app.py", "line": 1}]
        analysis = {"components": [_component(repository, "web", runtimes={"python": "3.12"}, evidence=evidence, dependencies=[{
            "name": "azure-storage-blob", "provisioning": "emulated", "reason": "Blob storage.",
            "capabilities": ["azure blob"], "evidence": evidence}])], "connections": [],
            "emulator_containers": [{"service": "blob", "image": "mcr.microsoft.com/azure-storage/azurite:3.33.0", "port": 10000,
                                     "limitation": "Blob operations only, using Azurite."}]}
        plan = {"profile": {"applications": [{"name": "web", "depends_on": ["azurite"]}],
                            "services": [{"name": "azurite", "image": "mcr.microsoft.com/azure-storage/azurite:3.33.0", "fidelity": "emulated"}]},
                "dependency_bindings": [{"repository_id": repository, "component_id": "web", "dependency": "azure-storage-blob",
                                         "target": "azurite", "ports": {}}]}
        apply_platform_plan(plan, analysis)
        self.assertEqual([item["name"] for item in plan["profile"]["services"]], ["blob"])
        self.assertEqual(plan["profile"]["applications"][0]["depends_on"], ["blob"])
        self.assertEqual(plan["dependency_bindings"][0]["target"], "blob")
        plan["profile"]["services"] = [{"name": "blob", "image": "mcr.microsoft.com/azure-storage/azurite:3.33.0", "fidelity": "emulated",
                                        "readiness": {"probe": "tcp", "port": 10000, "timeout": 30}}]
        analysis["emulator_containers"][0]["image"] = "mcr.microsoft.com/azure-storage/azurite:3.37.0"
        apply_platform_plan(plan, analysis)
        self.assertEqual(plan["profile"]["services"][0]["image"], "mcr.microsoft.com/azure-storage/azurite:3.37.0")
        plan["profile"]["services"][0]["environment"] = {"AZURITE_ACCOUNTS": "other:secret"}
        plan["profile"]["services"][0]["command"] = ["azurite-blob", "--blobPort", "10001"]
        apply_platform_plan(plan, analysis)
        blob = plan["profile"]["services"][0]
        self.assertNotIn("environment", blob)
        self.assertNotIn("command", blob)

    def test_a_service_keeps_a_different_name_from_the_application(self):
        repository = "a" * 32
        evidence = [{"path": "app.py", "line": 1}]
        files = {repository: {"app.py": b"print('web')\n"}}
        web = _component(repository, "web", runtimes={"python": "3.12"}, evidence=evidence)
        analysis = {"summary": "Web", "components": [web], "connections": [], "blockers": [], "limitations": [],
                    "repository_dispositions": [{"repository_id": repository, "role": "application", "component_ids": ["web"],
                                                 "reason": "Web", "evidence": evidence}]}
        profile = manual_profile()
        profile["applications"][0].update(name="web", depends_on=["web"], readiness=[{"probe": "tcp", "port": 8080}])
        profile["services"] = [{"name": "web", "image": "mcr.microsoft.com/azure-storage/azurite:3.33.0", "fidelity": "emulated",
                                "readiness": {"probe": "tcp", "port": 10000, "timeout": 30}}]
        plan = {"summary": "Web setup", "profile": profile, "generated_files": {}, "input_bindings": [],
                "platform_bindings": [], "dependency_bindings": [{"repository_id": repository, "component_id": "web",
                                                                  "dependency": "storage", "target": "web", "ports": {}}],
                "local_secrets": [], "blockers": [], "blocker_resolutions": []}
        validated = validate_plan(plan, analysis, files)
        self.assertEqual([item["name"] for item in validated["profile"]["services"]], ["emu-web"])
        self.assertEqual([item["name"] for item in validated["profile"]["applications"]], ["web"])
        self.assertEqual(validated["dependency_bindings"][0]["target"], "web")

    def test_a_program_switch_does_not_block_setup_planning(self):
        repository = "a" * 32
        evidence = [{"path": "app.py", "line": 1}]
        files = {repository: {"app.py": b"import os\nos.getenv('PYTHONHTTPSVERIFY')\n"}}
        web = _component(repository, "planner", runtimes={"python": "3.12"}, evidence=evidence, requirements={
            "PYTHONHTTPSVERIFY": {"type": "string", "required": True, "sensitive": False, "format": "https_url",
                                  "reason": "Certificate switch.", "binding": "environment", "provided_by": "platform",
                                  "dependency": None, "evidence": evidence}})
        analysis = {"summary": "Planner", "components": [web], "connections": [], "blockers": [], "limitations": [],
                    "repository_dispositions": [{"repository_id": repository, "role": "application", "component_ids": ["planner"],
                                                 "reason": "Planner", "evidence": evidence}]}
        profile = manual_profile()
        profile["applications"][0].update(name="planner", readiness=[{"probe": "tcp", "port": 8080}])
        plan = {"summary": "Planner setup", "profile": profile, "generated_files": {}, "input_bindings": [],
                "platform_bindings": [{"repository_id": repository, "component_id": "planner", "variable": "PYTHONHTTPSVERIFY",
                                       "target": "planner", "environment_variable": "PYTHONHTTPSVERIFY",
                                       "value": {"kind": "literal", "value": "1"}}],
                "dependency_bindings": [], "local_secrets": [], "blockers": [], "blocker_resolutions": []}
        validated = validate_plan(plan, analysis, files)
        self.assertNotIn("PYTHONHTTPSVERIFY", [item["variable"] for item in validated["platform_bindings"]])

    def test_a_platform_value_without_a_local_service_is_left_out_of_the_plan(self):
        repository = "b" * 32
        evidence = [{"path": "app.py", "line": 1}]
        files = {repository: {"app.py": b"import os\nos.getenv('PLANNER_ENDPOINT')\n"}}
        web = _component(repository, "planner", runtimes={"python": "3.12"}, evidence=evidence, requirements={
            "PLANNER_ENDPOINT": {"type": "string", "required": True, "sensitive": False, "format": "https_url",
                                 "reason": "External address.", "binding": "environment", "provided_by": "platform",
                                 "dependency": "external-service", "evidence": evidence}})
        analysis = {"summary": "Planner", "components": [web], "connections": [], "blockers": [], "limitations": [],
                    "repository_dispositions": [{"repository_id": repository, "role": "application", "component_ids": ["planner"],
                                                 "reason": "Planner", "evidence": evidence}]}
        profile = manual_profile()
        profile["applications"][0].update(name="planner", readiness=[{"probe": "tcp", "port": 8080}])
        plan = {"summary": "Planner setup", "profile": profile, "generated_files": {}, "input_bindings": [],
                "platform_bindings": [{"repository_id": repository, "component_id": "planner", "variable": "PLANNER_ENDPOINT",
                                       "target": "planner", "environment_variable": "PLANNER_ENDPOINT",
                                       "value": {"kind": "host", "dependency": "external-service"}}],
                "dependency_bindings": [], "local_secrets": [], "blockers": [], "blocker_resolutions": []}
        validated = validate_plan(plan, analysis, files)
        self.assertNotIn("PLANNER_ENDPOINT", [item["variable"] for item in validated["platform_bindings"]])

    def test_an_emulator_reference_by_service_name_keeps_its_platform_value(self):
        repository = "c" * 32
        evidence = [{"path": "app.py", "line": 1}]
        files = {repository: {"app.py": b"from azure.storage.blob import BlobServiceClient\nprint('web')\n"}}
        web = _component(repository, "web", runtimes={"python": "3.12"}, evidence=evidence, dependencies=[{
            "name": "azure-storage-blob", "provisioning": "emulated", "reason": "Blob storage.",
            "capabilities": ["azure blob"], "evidence": evidence}], requirements={
            "AZURE_BLOB_HOST": {"type": "string", "required": True, "sensitive": False, "reason": "Blob host.",
                                "binding": "environment", "provided_by": "platform", "dependency": "azure-storage-blob",
                                "evidence": evidence}})
        analysis = {"summary": "Web", "components": [web], "connections": [], "blockers": [], "limitations": [],
                    "repository_dispositions": [{"repository_id": repository, "role": "application", "component_ids": ["web"],
                                                 "reason": "Web", "evidence": evidence}],
                    "emulator_containers": [{"service": "blob", "image": "mcr.microsoft.com/azure-storage/azurite:3.33.0", "port": 10000,
                                             "components": ["web"], "limitation": "Blob operations only, using Azurite."}]}
        profile = manual_profile()
        profile["applications"][0].update(name="web", readiness=[{"probe": "tcp", "port": 8080}])
        plan = {"summary": "Web setup", "profile": profile, "generated_files": {}, "input_bindings": [],
                "platform_bindings": [{"repository_id": repository, "component_id": "web", "variable": "AZURE_BLOB_HOST",
                                       "target": "web", "environment_variable": "AZURE_BLOB_HOST",
                                       "value": {"kind": "host", "dependency": "blob"}}],
                "dependency_bindings": [], "local_secrets": [], "blockers": [], "blocker_resolutions": []}
        validated = validate_plan(plan, analysis, files)
        binding = next(item for item in validated["platform_bindings"] if item["variable"] == "AZURE_BLOB_HOST")
        self.assertEqual(binding["value"]["kind"], "template")
        self.assertIn("{host}", binding["value"]["template"])

    def test_a_running_emulator_supplies_an_endpoint_for_any_service_name(self):
        repository = "d" * 32
        evidence = [{"path": "app.py", "line": 1}]
        files = {repository: {"app.py": b"from azure.cosmos import CosmosClient\nimport os\nos.getenv('COSMOS-ENDPOINT')\n"}}
        web = _component(repository, "worker", runtimes={"python": "3.12"}, evidence=evidence, dependencies=[{
            "name": "cosmos-db", "provisioning": "emulated", "reason": "Document store.",
            "capabilities": ["cosmos db"], "evidence": evidence}], requirements={
            "COSMOS-ENDPOINT": {"type": "string", "required": True, "sensitive": False, "format": "https_url",
                                "reason": "Service address.", "binding": "environment", "provided_by": "platform",
                                "dependency": "cosmos-db", "evidence": evidence}})
        analysis = {"summary": "Worker", "components": [web], "connections": [], "blockers": [], "limitations": [],
                    "repository_dispositions": [{"repository_id": repository, "role": "application", "component_ids": ["worker"],
                                                 "reason": "Worker", "evidence": evidence}],
                    "emulator_containers": [{"service": "cosmos", "image": "mcr.microsoft.com/cosmosdb/linux/azure-cosmos-emulator:vnext-preview",
                                             "port": 8081, "components": ["worker"], "limitation": "Cosmos DB emulator only."}]}
        profile = manual_profile()
        profile["applications"][0].update(name="worker", readiness=[{"probe": "tcp", "port": 8080}])
        plan = {"summary": "Worker setup", "profile": profile, "generated_files": {}, "input_bindings": [],
                "platform_bindings": [{"repository_id": repository, "component_id": "worker", "variable": "COSMOS-ENDPOINT",
                                       "target": "worker", "environment_variable": "COSMOS_ENDPOINT",
                                       "value": {"kind": "literal", "value": ""}}],
                "dependency_bindings": [], "local_secrets": [], "blockers": [], "blocker_resolutions": []}
        validated = validate_plan(plan, analysis, files)
        binding = next(item for item in validated["platform_bindings"] if item["variable"] == "COSMOS-ENDPOINT")
        self.assertEqual(binding["environment_variable"], "COSMOS-ENDPOINT")
        self.assertEqual(binding["value"]["template"], "http://{host}:{port}")

    def test_an_emulator_name_without_a_running_service_does_not_block_planning(self):
        repository = "e" * 32
        evidence = [{"path": "app.py", "line": 1}]
        files = {repository: {"app.py": b"import os\nos.getenv('COSMOS-ENDPOINT')\n"}}
        web = _component(repository, "worker", runtimes={"python": "3.12"}, evidence=evidence, requirements={
            "COSMOS-ENDPOINT": {"type": "string", "required": True, "sensitive": False, "format": "https_url",
                                "reason": "Cloud address.", "binding": "environment", "provided_by": "platform",
                                "dependency": None, "evidence": evidence}})
        analysis = {"summary": "Worker", "components": [web], "connections": [], "blockers": [], "limitations": [],
                    "repository_dispositions": [{"repository_id": repository, "role": "application", "component_ids": ["worker"],
                                                 "reason": "Worker", "evidence": evidence}]}
        profile = manual_profile()
        profile["applications"][0].update(name="worker", readiness=[{"probe": "tcp", "port": 8080}])
        plan = {"summary": "Worker setup", "profile": profile, "generated_files": {}, "input_bindings": [],
                "platform_bindings": [{"repository_id": repository, "component_id": "worker", "variable": "COSMOS-ENDPOINT",
                                       "target": "worker", "environment_variable": "COSMOS-ENDPOINT",
                                       "value": {"kind": "literal", "value": ""}}],
                "dependency_bindings": [], "local_secrets": [], "blockers": [], "blocker_resolutions": []}
        validated = validate_plan(plan, analysis, files)
        self.assertNotIn("COSMOS-ENDPOINT", [item["variable"] for item in validated["platform_bindings"]])

    def test_blob_connection_string_uses_the_azurite_endpoint(self):
        repository = "a" * 32
        evidence = [{"path": "app.py", "line": 1}]
        files = {repository: {"app.py": b"from azure.storage.blob import BlobServiceClient\nprint('web')\n"}}
        web = _component(repository, "web", runtimes={"python": "3.12"}, evidence=evidence, dependencies=[{
            "name": "azure-storage-blob", "provisioning": "emulated", "reason": "Blob storage.",
            "capabilities": ["azure blob"], "evidence": evidence}], requirements={
            "AZURE_STORAGE_CONNECTION_STRING": {"type": "string", "required": True, "sensitive": True, "reason": "Blob connection.",
                                                "binding": "environment", "provided_by": "platform", "dependency": "azure-storage-blob", "evidence": evidence}})
        analysis = {"summary": "Web", "components": [web], "connections": [], "blockers": [], "limitations": [],
                    "repository_dispositions": [{"repository_id": repository, "role": "application", "component_ids": ["web"],
                                                 "reason": "Web", "evidence": evidence}],
                    "emulator_containers": [{"service": "blob", "image": "mcr.microsoft.com/azure-storage/azurite:3.33.0", "port": 10000,
                                             "components": ["web"], "limitation": "Blob operations only, using Azurite."}]}
        profile = manual_profile()
        profile["applications"][0].update(name="web", readiness=[{"probe": "tcp", "port": 8080}])
        plan = {"summary": "Web setup", "profile": profile, "generated_files": {}, "input_bindings": [],
                "platform_bindings": [], "dependency_bindings": [], "local_secrets": [], "blockers": [], "blocker_resolutions": []}
        validated = validate_plan(plan, analysis, files)
        self.assertEqual([item["name"] for item in validated["profile"]["services"]], ["blob"])
        binding = next(item for item in validated["platform_bindings"] if item["variable"] == "AZURE_STORAGE_CONNECTION_STRING")
        self.assertIn("BlobEndpoint=http://{host}:{port}/devstoreaccount1", binding["value"]["template"])
        self.assertNotIn("{credential}", binding["value"]["template"])
        self.assertEqual(validated["local_secrets"], [])

    def test_a_saved_external_key_does_not_pull_an_invented_image(self):
        repository = "a" * 32
        evidence = [{"path": "app.py", "line": 1}]
        files = {repository: {"app.py": b"print('web')\n"}}
        web = _component(repository, "web", runtimes={"python": "3.12"}, evidence=evidence, dependencies=[
            {"name": "azure-storage-blob", "provisioning": "emulated", "reason": "Blob storage.",
             "capabilities": ["azure blob"], "evidence": evidence},
            {"name": "azure-ai-contentsafety", "provisioning": "emulated", "reason": "Safety.",
             "capabilities": ["text safety classification"], "evidence": evidence},
            {"name": "external-service", "provisioning": "external", "reason": "Hosted safety API.",
             "capabilities": ["external service"], "evidence": evidence,
             "local_assessment": {"candidate": "docker emulator", "outcome": "incompatible", "reason": "No emulator.",
                                  "unmet_capabilities": ["text safety classification"]}}], requirements={
            "AZURE_CONTENT_SAFETY_KEY": {"type": "string", "required": True, "sensitive": True, "reason": "Safety key.",
                                         "binding": "environment", "provided_by": "team", "dependency": "external-service", "evidence": evidence},
            "AZURE_CONTENT_SAFETY_ENDPOINT": {"type": "string", "required": True, "sensitive": False, "reason": "Safety endpoint.",
                                              "binding": "environment", "provided_by": "team", "dependency": "external-service", "evidence": evidence}})
        analysis = {"summary": "Web", "components": [web], "connections": [], "blockers": [], "limitations": [],
                    "repository_dispositions": [{"repository_id": repository, "role": "application", "component_ids": ["web"],
                                                 "reason": "Web", "evidence": evidence}],
                    "emulator_containers": [{"service": "blob", "image": "mcr.microsoft.com/azure-storage/azurite:3.37.0", "port": 10000,
                                             "limitation": "Blob operations only, using Azurite."}]}
        files = {repository: {"app.py": b"from azure.storage.blob import BlobServiceClient\nprint('web')\n"}}
        assign_emulators(analysis, files)
        self.assertEqual(analysis["components"][0]["dependencies"][1]["provisioning"], "local")
        self.assertEqual([item["service"] for item in analysis["emulator_containers"]], ["blob"])
        profile = manual_profile()
        profile["applications"][0].update(name="web", depends_on=["content-safety"], readiness=[{"probe": "tcp", "port": 8080}])
        profile["services"] = [{"name": "content-safety", "image": "mcr.microsoft.com/azureml/contentsafety:1.0.0",
                                "fidelity": "emulated", "readiness": {"probe": "tcp", "port": 80, "timeout": 30}}]
        plan = {"summary": "Web setup", "profile": profile, "generated_files": {}, "input_bindings": [],
                "platform_bindings": [], "dependency_bindings": [
                    {"repository_id": repository, "component_id": "web", "dependency": "azure-ai-contentsafety",
                     "target": "content-safety", "ports": {}}],
                "local_secrets": [], "blockers": [], "blocker_resolutions": []}
        validated = validate_plan(plan, analysis, files)
        images = [item["image"] for item in validated["profile"]["services"]]
        self.assertEqual(images, [analysis["emulator_containers"][0]["image"]])
        self.assertIn("azurite", images[0])
        self.assertNotIn("content-safety", validated["profile"]["applications"][0]["depends_on"])
        safety = next(item for item in validated["dependency_bindings"] if item["dependency"] == "azure-ai-contentsafety")
        self.assertEqual(safety["target"], "web")

    def test_connection_string_without_a_dependency_uses_the_emulated_service(self):
        repository = "a" * 32
        evidence = [{"path": "app.py", "line": 1}]
        files = {repository: {"app.py": b"print('web')\n"}}
        connection = {"type": "string", "required": True, "sensitive": True, "reason": "Blob connection.",
                      "binding": "environment", "provided_by": "platform", "evidence": evidence}
        web = _component(repository, "web", runtimes={"python": "3.12"}, evidence=evidence, requirements={
            "AZURE_STORAGE_CONNECTION_STRING": {**connection, "dependency": None}})
        api = _component(repository, "api", runtimes={"python": "3.12"}, evidence=evidence, dependencies=[{
            "name": "azure-storage-blob", "provisioning": "emulated", "reason": "Blob storage.",
            "capabilities": ["azure blob"], "evidence": evidence}], requirements={
            "AZURE_STORAGE_CONNECTION_STRING": {**connection, "dependency": "azure-storage-blob"}})
        analysis = {"summary": "Web", "components": [web, api], "connections": [], "blockers": [], "limitations": [],
                    "repository_dispositions": [{"repository_id": repository, "role": "application", "component_ids": ["web", "api"],
                                                 "reason": "Web", "evidence": evidence}],
                    "emulator_containers": [{"service": "blob", "image": "mcr.microsoft.com/azure-storage/azurite:3.33.0", "port": 10000,
                                             "components": ["api"], "limitation": "Blob operations only, using Azurite."}]}
        profile = manual_profile()
        profile["applications"][0].update(name="api", readiness=[{"probe": "tcp", "port": 8080}])
        plan = {"summary": "Web setup", "profile": profile, "generated_files": {}, "input_bindings": [],
                "platform_bindings": [{"repository_id": repository, "component_id": "web", "variable": "AZURE_STORAGE_CONNECTION_STRING",
                                       "target": "web", "environment_variable": "AZURE_STORAGE_CONNECTION_STRING",
                                       "value": {"kind": "credential", "name": "storage-key"}}],
                "dependency_bindings": [], "local_secrets": [], "blockers": [], "blocker_resolutions": []}
        validated = validate_plan(plan, analysis, files)
        for binding in validated["platform_bindings"]:
            if binding["variable"] != "AZURE_STORAGE_CONNECTION_STRING":
                continue
            self.assertIn("BlobEndpoint=http://{host}:{port}/devstoreaccount1", binding["value"]["template"])
            self.assertNotIn("{credential}", binding["value"]["template"])
        self.assertNotIn("storage-key", [item["name"] for item in validated["local_secrets"]])

    def test_same_repository_components_stay_in_the_emitted_applications(self):
        repository = "a" * 32
        evidence = [{"path": "app.py", "line": 1}]
        files = {repository: {"app.py": b"print('ui starts api')\n"}}
        analysis = {"summary": "UI and API", "components": [
            _component(repository, "main-app", runtimes={"python": "3.12"}),
            _component(repository, "streamlit-ui", runtimes={"python": "3.12"}, evidence=evidence)],
            "connections": [], "blockers": [], "limitations": [],
            "repository_dispositions": [{"repository_id": repository, "role": "application",
                                         "component_ids": ["main-app", "streamlit-ui"], "reason": "One project", "evidence": evidence}]}
        profile = manual_profile()
        profile["applications"][0].update(name="main-app", readiness=[{"probe": "tcp", "port": 8000}])
        plan = {"summary": "One container", "profile": profile, "generated_files": {}, "input_bindings": [],
                "platform_bindings": [], "dependency_bindings": [], "local_secrets": [], "blockers": [],
                "blocker_resolutions": [],
                "execution_groups": [{"application": "streamlit-ui", "components": ["streamlit-ui", "main-app"],
                                      "reason": "The UI starts the API on localhost.", "evidence": evidence}]}
        validated = validate_plan(plan, analysis, files)
        self.assertEqual([item["name"] for item in validated["profile"]["applications"]], ["main-app"])

    def test_create_environment_stops_cleanly_and_cannot_repeat(self):
        repository = self._source({"app.py": b"print('ok')\n"})
        project = self.controller.projects.create("audit", "once", [repository])
        profile = manual_profile()
        profile["applications"][0].update(application_dir="repositories/" + repository, readiness=[{"probe": "tcp", "port": 8080}])
        analysis = validate_analysis({"summary": "Web", "components": [_component(repository, "web", runtimes={"python": "3.12"})],
                                      "connections": [], "blockers": [], "limitations": [],
                                      "repository_dispositions": [{"repository_id": repository, "role": "application", "component_ids": ["web"],
                                                                   "reason": "Web", "evidence": [{"path": "app.py", "line": 1}]}]},
                                     {repository: {"app.py": b"print('ok')\n"}})
        analysis.update(analysis_id="c" * 32, project_id=project["project_id"],
                        source_revisions={repository: project["repositories"][0]["source_digest"]})
        plan = {"summary": "Web", "profile": profile, "generated_files": {}, "input_bindings": [], "platform_bindings": [],
                "dependency_bindings": [], "local_secrets": [], "blockers": [], "plan_id": "d" * 32}
        from platform.project_plan import plan_digest
        stored = {"analysis": analysis, "inputs": {"analysis_id": analysis["analysis_id"], "components": [], "setup": {"runtime_versions": []}},
                  "plan": plan, "state": "plan_ready"}
        project = self.controller.projects.update(project["project_id"], "audit", project["revision"], stored)
        plan["approval"] = plan_digest({key: value for key, value in project["plan"].items() if key != "approval"}, project)
        project = self.controller.projects.update(project["project_id"], "audit", project["revision"], {"plan": plan})

        def start_session(**kwargs):
            kwargs["on_event"]({"state": "ready", "detail": "ready", "session_id": "session"})
            return {"state": "stopped", "session_id": "session", "detail": "stopped"}

        with patch("platform.controller.start_session", side_effect=start_session):
            self.controller._provision_project("audit", project, None, __import__("queue").Queue())
        stopped = self.controller.projects.get(project["project_id"], "audit")
        self.assertEqual(stopped["state"], "environment_stopped")
        with self.assertRaises(RunnerError):
            self.controller.provision_project("audit", project["project_id"],
                                              {"revision": stopped["revision"], "approval": plan["approval"]})

    def test_stopped_environment_can_be_deleted_and_a_running_one_cannot(self):
        repository = self._source({"app.py": b"print('ok')\n"})
        project = self.controller.projects.create("audit", "remove", [repository])
        project = self.controller.projects.update(project["project_id"], "audit", project["revision"], {"state": "environment_prepared"})
        with self.assertRaisesRegex(RunnerError, "Stop the environment"):
            self.controller.delete_environment("audit", project["project_id"])
        project = self.controller.projects.update(project["project_id"], "audit", project["revision"], {"state": "environment_stopped"})
        session_id = "ab" * 16
        record = self.controller.root / "reports" / session_id
        record.mkdir(parents=True)
        (record / "result.json").write_text("{}", encoding="utf-8")
        self.controller.sessions.create("supervisor", {
            "session_id": session_id, "name": "remove", "state": "stopped", "user": "audit",
            "source_id": project["project_id"], "record": str(record), "memory_mb": 64, "cpus": 0.25,
            "provenance": {"kind": "project", "project_id": project["project_id"]}})
        removed = self.controller.delete_environment("audit", project["project_id"])
        self.assertEqual(removed["deleted"], project["project_id"])
        with self.assertRaises(RunnerError):
            self.controller.projects.get(project["project_id"], "audit")
        self.assertFalse(record.exists())

    def test_planning_model_cannot_search_or_read_uncited_files(self):
        from platform.setup_agent import RepositoryTools, _PLANNING_TOOLS, analysis_tools
        names = {tool["function"]["name"] for tool in analysis_tools() if tool["function"]["name"] in _PLANNING_TOOLS}
        self.assertEqual(names, {"read_setup_facts", "read_file", "read_compatibility_document"})
        repository = "a" * 32
        tools = RepositoryTools({repository: {"app.py": b"print(1)\n", "secret.py": b"print(2)\n"}})
        tools.allowed_names = _PLANNING_TOOLS
        tools.allowed_paths = {(repository, "app.py")}
        with self.assertRaisesRegex(RunnerError, "not available"):
            tools.call("search_files", {"repository_id": repository, "text": "print"})
        with self.assertRaisesRegex(RunnerError, "already cited"):
            tools.call("read_file", {"repository_id": repository, "path": "secret.py"})
        self.assertEqual(tools.call("read_file", {"repository_id": repository, "path": "app.py"})["path"], "app.py")

    def test_repeated_endpoint_keeps_the_service_copy(self):
        from platform.setup_agent import _findings_arguments
        standalone = {"type": "string", "required": True, "sensitive": False, "reason": "Standalone copy",
                      "binding": "environment", "provided_by": "team", "evidence": [{"path": "app.py", "line": 1}]}
        owned = {"type": "string", "required": True, "sensitive": True, "reason": "OpenAI endpoint",
                 "binding": "configuration", "evidence": [{"path": "app.py", "line": 4}]}
        other = {"type": "string", "required": False, "sensitive": False, "reason": "Other service",
                 "binding": "environment", "evidence": [{"path": "app.py", "line": 8}]}
        result = _findings_arguments({"components": [{
            "component_id": "rag-chat-app",
            "input_requirements": [{"variable": "OPENAI_ENDPOINT", "requirement": standalone}],
            "dependencies": [
                {"name": "openai", "provisioning": "external", "input_requirements": [
                    {"variable": "OPENAI_ENDPOINT", "requirement": owned}]},
                {"name": "search", "provisioning": "external", "input_requirements": [
                    {"variable": "OPENAI_ENDPOINT", "requirement": other}]}],
        }]})
        saved = result["components"][0]["input_requirements"]["OPENAI_ENDPOINT"]
        self.assertEqual(saved["dependency"], "openai")
        self.assertEqual(saved["binding"], "configuration")
        self.assertTrue(saved["sensitive"])

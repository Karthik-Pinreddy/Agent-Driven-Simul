"""Analyzer behavior that used to reject a whole project for one bad field."""

import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from openai.types.chat import ChatCompletionMessage

from platform.controller import Controller
from platform.errors import ReviewError, RunnerError
from platform.profile import MAX_ENVIRONMENT_ENTRIES
from platform.project_inputs import _evidence_text, validate_analysis
from platform.project_plan import execution_targets
from platform.setup_agent import AgentSettings, RepositoryTools, _request_completion, analyze
from platform.setting_facts import inspect_source
from platform.source_evidence import EvidenceError, SourceEvidence
from tests.test_project_workflow import model_findings


def _component(repository: str, component_id: str, variable: str, line: int, path: str = "app.py") -> dict:
    evidence = [{"path": path, "line": line}]
    return {
        "repository_id": repository,
        "component_id": component_id,
        "name": component_id,
        "kind": "service",
        "directory": ".",
        "runtimes": {"python": None},
        "entrypoints": [path],
        "dependencies": [],
        "evidence": evidence,
        "input_requirements": {
            variable: {
                "type": "string",
                "required": True,
                "sensitive": True,
                "reason": "Required by the service.",
                "binding": "environment",
                "provided_by": "platform",
                "dependency": None,
                "evidence": evidence,
            }
        },
    }


def _findings(repository: str, components: list[dict]) -> dict:
    return {
        "summary": "Service setup",
        "repository_dispositions": [{
            "repository_id": repository,
            "role": "application",
            "component_ids": [component["component_id"] for component in components],
            "reason": "Application source",
            "evidence": [{"path": components[0]["evidence"][0]["path"], "line": 1}],
        }],
        "components": components,
        "connections": [],
        "blockers": [],
        "limitations": [],
    }


class SettingFactTests(unittest.TestCase):
    def test_powershell_local_variables_are_not_environment_settings(self):
        source = b'$testPath = "tests"\n$choice = $env:API_TOKEN\n$value = ${env:SERVICE_URL}\n'
        facts = inspect_source("start.ps1", source)
        self.assertEqual(set(facts.settings), {"API_TOKEN", "SERVICE_URL"})
        shell = inspect_source("start.sh", b'echo "$SERVICE_URL"\n')
        self.assertIn("SERVICE_URL", shell.settings)

    def test_common_stacks_report_defaults_and_file_settings_separately(self):
        java = inspect_source("Worker.java", b'queue = @Value("${QUEUE_NAME:local}");\nSystem.getenv("ACCOUNT");\n')
        self.assertTrue(java.settings["QUEUE_NAME"].has_default)
        self.assertFalse(java.settings["ACCOUNT"].has_default)

        image = inspect_source("Dockerfile", b"ENV PORT=8080\nARG TOKEN\n")
        self.assertTrue(image.settings["PORT"].has_default)
        self.assertFalse(image.settings["TOKEN"].has_default)

        compose = inspect_source("docker-compose.yml",
                                  b"services:\n  api:\n    environment:\n      - CACHE_URL=redis://cache\n      - API_TOKEN\n")
        self.assertTrue(compose.settings["CACHE_URL"].has_default)
        self.assertFalse(compose.settings["API_TOKEN"].has_default)

        application = inspect_source("appsettings.json",
                                      b'{"ConnectionStrings": {"Blob": "UseDevelopmentStorage=true"}}\n')
        self.assertEqual([item.name for item in application.configuration], ["ConnectionStrings:Blob"])
        self.assertNotIn("Blob", application.settings)

        spring = inspect_source("application.yml", b"queue: ${QUEUE_NAME:local}\n")
        self.assertTrue(spring.settings["QUEUE_NAME"].has_default)

    def test_a_helper_call_in_another_file_is_an_environment_read_with_its_default(self):
        from platform.setting_facts import link_python_settings
        files = {
            "flags.py": b"import os\ndef resolve(key):\n    return os.environ.get(key)\n",
            "config.py": b"from flags import resolve\ndef cfg(key, default=''):\n    value = resolve(key)\n    return value if value is not None else default\nMODEL = cfg('GLINER_MODEL_NAME', 'fastino/gliner2-base-v1')\n",
        }
        linked = link_python_settings(files)
        fact = linked["config.py"]["GLINER_MODEL_NAME"]
        self.assertTrue(fact.has_default)
        repository = "a" * 32
        stored = {repository: files}
        findings = _findings(repository, [_component(repository, "web", "GLINER_MODEL_NAME", 5, "config.py")])
        validated = validate_analysis(findings, stored)
        self.assertFalse(validated["components"][0]["input_requirements"]["GLINER_MODEL_NAME"]["required"])

    def test_a_literal_returned_when_the_read_is_missing_is_a_default(self):
        from platform.setting_facts import link_python_settings
        from platform.source_evidence import SourceEvidence
        files = {
            "flags.py": (
                "import os\n"
                "def resolve(key):\n"
                "    return os.environ.get(key)\n"
                "def threshold():\n"
                "    raw = resolve('SAPB_CONFIDENCE_THRESHOLD')\n"
                "    if raw is None:\n"
                "        return 0.75\n"
                "    return float(raw)\n"
                "def required():\n"
                "    return resolve('NO_DEFAULT')\n"
            ).encode()
        }
        linked = link_python_settings(files)["flags.py"]
        self.assertTrue(linked["SAPB_CONFIDENCE_THRESHOLD"].has_default)
        self.assertFalse(linked["SAPB_CONFIDENCE_THRESHOLD"].empty_default)
        self.assertFalse(linked["NO_DEFAULT"].has_default)
        repository = "e" * 32
        component = _component(repository, "app", "NO_DEFAULT", 12, "flags.py")
        findings = _findings(repository, [component])
        SourceEvidence({repository: files}).verify_findings(findings)
        recorded = findings["components"][0]["input_requirements"]["SAPB_CONFIDENCE_THRESHOLD"]
        self.assertFalse(recorded["required"])

    def test_a_with_statement_does_not_break_default_detection(self):
        from platform.setting_facts import link_python_settings
        files = {"flags.py": b"import os\ndef resolve(key):\n    return os.environ.get(key)\ndef read():\n    with open('x'):\n        raw = resolve('TOKEN')\n        if raw is None:\n            return 'local'\n"}
        linked = link_python_settings(files)["flags.py"]
        self.assertTrue(linked["TOKEN"].has_default)

    def test_a_required_setting_moves_to_the_component_that_reads_it(self):
        repository = "f" * 32
        files = {
            "sales.py": b"print('sales')\n",
            "config.py": b"import os\nNAME = os.getenv('ADL_STORAGE_ACCOUNT_NAME')\n",
            "worker.py": b"import config\nwhile True:\n    pass\n",
        }
        sales = _component(repository, "sales", "ADL_STORAGE_ACCOUNT_NAME", 2, "config.py")
        sales["entrypoints"] = ["sales.py"]
        sales["evidence"] = [{"path": "sales.py", "line": 1}]
        worker = _component(repository, "worker", "UNUSED", 1, "worker.py")
        worker["input_requirements"] = {}
        worker["entrypoints"] = ["worker.py"]
        worker["evidence"] = [{"path": "worker.py", "line": 1}]
        findings = _findings(repository, [sales, worker])
        SourceEvidence({repository: files}).verify_findings(findings)
        self.assertNotIn("ADL_STORAGE_ACCOUNT_NAME", sales["input_requirements"])
        self.assertIn("ADL_STORAGE_ACCOUNT_NAME", worker["input_requirements"])

    def test_a_setting_follows_the_program_that_imports_its_file(self):
        repository = "a" * 32
        files = {
            "PlannerAgent/sales.py": b"print('sales')\n",
            "PlannerAgent/unified_planner/config.py": b"import os\nos.getenv('ADL_STORAGE_ACCOUNT_NAME', '')\n",
            "scripts/other.py": b"print('other')\n",
            "scripts/run.py": b"import PlannerAgent.unified_planner.config\nwhile True:\n    pass\n",
        }
        sales = _component(repository, "sales", "ADL_STORAGE_ACCOUNT_NAME", 2, "PlannerAgent/unified_planner/config.py")
        sales["entrypoints"] = ["PlannerAgent/sales.py"]
        sales["evidence"] = [{"path": "PlannerAgent/sales.py", "line": 1}]
        worker = _component(repository, "worker", "UNUSED", 1, "scripts/other.py")
        worker["input_requirements"] = {}
        worker["entrypoints"] = ["scripts/other.py"]
        worker["evidence"] = [{"path": "scripts/other.py", "line": 1}]
        findings = _findings(repository, [sales, worker])
        SourceEvidence({repository: files}).verify_findings(findings)
        self.assertNotIn("ADL_STORAGE_ACCOUNT_NAME", sales["input_requirements"])
        self.assertIn("ADL_STORAGE_ACCOUNT_NAME", worker["input_requirements"])

    def test_a_hyphenated_name_is_kept_when_the_source_reads_it(self):
        repository = "a" * 32
        files = {repository: {"app.py": b"import os\nos.getenv('COSMOS-ENDPOINT')\nprint('REDIS-URL')\n"}}
        findings = _findings(repository, [_component(repository, "web", "COSMOS-ENDPOINT", 2)])
        template = findings["components"][0]["input_requirements"]["COSMOS-ENDPOINT"]
        findings["components"][0]["input_requirements"]["REDIS-URL"] = {
            **template, "evidence": [{"path": "app.py", "line": 3}]}
        validated = validate_analysis(findings, files)
        requirements = validated["components"][0]["input_requirements"]
        self.assertIn("COSMOS-ENDPOINT", requirements)
        self.assertNotIn("REDIS-URL", requirements)


class LocalAddressTests(unittest.TestCase):
    def test_a_local_emulator_http_address_satisfies_https(self):
        from platform.stages.plan.validate import _platform_constraint_error
        requirement = {"type": "string", "required": True, "format": "https_url"}
        self.assertIsNone(_platform_constraint_error("http://cosmos:8081", requirement))
        self.assertIsNotNone(_platform_constraint_error("http://example.com/resource", requirement))
        self.assertIsNone(_platform_constraint_error("https://cosmos.example/resource", requirement))

    def test_a_repository_start_file_is_not_prefixed_with_the_component_directory(self):
        from platform.stages.plan.validate import _start_directory
        files = {"scripts/run_continuous_learner.py": b"while True:\n    pass\n"}
        directory = _start_directory(
            "repositories/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/PlannerAgent/sales/services",
            ["python", "scripts/run_continuous_learner.py"], files)
        self.assertEqual(directory, "repositories/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")
        nested = {"PlannerAgent/sales/services/app.py": b"print('ok')\n"}
        self.assertEqual(
            _start_directory("repositories/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/PlannerAgent/sales/services", ["python", "app.py"], nested),
            "repositories/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/PlannerAgent/sales/services")


class OptionalSettingTests(unittest.TestCase):
    def test_a_source_default_is_recorded_instead_of_rejecting_the_analysis(self):
        repository = "a" * 32
        files = {repository: {"app.py": b"import os\nPORT = os.getenv('PORT', '8080')\nTOKEN = os.getenv('TOKEN')\n"}}
        findings = _findings(repository, [_component(repository, "web", "TOKEN", 3)])
        SourceEvidence(files).verify_findings(findings)
        recorded = findings["components"][0]["input_requirements"]["PORT"]
        self.assertFalse(recorded["required"])
        self.assertEqual(recorded["provided_by"], "team")
        self.assertEqual(recorded["evidence"], [{"path": "app.py", "line": 2}])

    def test_a_setting_without_a_default_still_names_only_the_affected_component(self):
        repository = "a" * 32
        files = {repository: {"app.py": b"import os\nTOKEN = os.getenv('TOKEN')\n", "worker.py": b"print('worker')\n"}}
        web = _component(repository, "web", "OTHER", 1)
        web["input_requirements"] = {
            f"SET_{index}": {"type": "string", "required": True, "sensitive": False, "reason": "Listed.",
                             "binding": "environment", "provided_by": "team", "dependency": None,
                             "evidence": [{"path": "app.py", "line": 1}]}
            for index in range(MAX_ENVIRONMENT_ENTRIES)}
        worker = _component(repository, "worker", "OTHER", 1, "worker.py")
        worker["input_requirements"] = {}
        findings = _findings(repository, [web, worker])
        evidence = SourceEvidence(files)
        with self.assertRaises(EvidenceError) as caught:
            evidence.verify_findings(findings)
        self.assertEqual(caught.exception.component_ids, {"web"})
        self.assertIn("TOKEN", str(caught.exception))
        self.assertIs(caught.exception.findings, findings)
        self.assertEqual(worker["input_requirements"], {})

    def test_files_in_the_same_upload_belong_to_its_one_program(self):
        repository = "a" * 32
        files = {repository: {
            "main.py": b"print('start')\n",
            "services/store.py": b"import os\nTOKEN = os.getenv('SERVICE_TOKEN')\n",
        }}
        findings = _findings(repository, [_component(repository, "api", "OTHER", 1, "main.py")])
        findings["components"][0]["input_requirements"] = {}
        SourceEvidence(files).verify_findings(findings)
        recorded = findings["components"][0]["input_requirements"]["SERVICE_TOKEN"]
        self.assertTrue(recorded["required"])
        self.assertEqual(recorded["provided_by"], "team")
        self.assertEqual(recorded["evidence"], [{"path": "services/store.py", "line": 2}])
        self.assertIn("services/store.py", findings["components"][0]["entrypoints"])

    def test_test_runner_scripts_are_not_added_as_application_entrypoints(self):
        repository = "a" * 32
        files = {repository: {"main.py": b"print('start')\n",
                              "run_correct_tests.ps1": b'$env:TEST_TOKEN\n'}}
        findings = _findings(repository, [_component(repository, "api", "OTHER", 1, "main.py")])
        findings["components"][0]["input_requirements"] = {}
        SourceEvidence(files).verify_findings(findings)
        self.assertEqual(findings["components"][0]["entrypoints"], ["main.py"])
        self.assertNotIn("TEST_TOKEN", findings["components"][0]["input_requirements"])

    def test_a_defaulted_setting_is_not_required_when_the_input_list_is_full(self):
        repository = "d" * 32
        requirements = {}
        for index in range(MAX_ENVIRONMENT_ENTRIES):
            requirements[f"SET_{index}"] = {
                "type": "string", "required": True, "sensitive": False, "reason": "Listed.",
                "binding": "environment", "provided_by": "team", "dependency": None,
                "evidence": [{"path": "app.py", "line": 1}],
            }
        component = _component(repository, "app", "SET_0", 1)
        component["input_requirements"] = requirements
        findings = _findings(repository, [component])
        files = {repository: {"app.py": b"import os\nvalue = os.getenv('EXTRA', 'no')\n"}}
        SourceEvidence(files).verify_findings(findings)
        self.assertNotIn("EXTRA", findings["components"][0]["input_requirements"])

    def test_verified_settings_are_recorded_beyond_the_old_64_input_limit(self):
        from platform.agent.tools import _analysis_payload

        repository = "d" * 32
        source = "import os\n" + "".join(f"os.getenv('SETTING_{index}')\n" for index in range(83))
        files = {repository: {"app.py": source.encode()}}
        component = _component(repository, "app", "SETTING_0", 2)
        findings = validate_analysis(_findings(repository, [component]), files)
        SourceEvidence(files).verify_findings(findings)
        self.assertEqual(len(findings["components"][0]["input_requirements"]), 83)
        validate_analysis(_analysis_payload(findings), files)


class ComponentReviewTests(unittest.TestCase):
    def setUp(self):
        self.repository = "b" * 32
        self.files = {self.repository: {
            "app.py": b"import os\nAPP_SECRET = os.getenv('APP_SECRET')\n",
            "worker.py": b"import os\nWORKER_TOKEN = os.getenv('WORKER_TOKEN')\n"}}
        self.web = _component(self.repository, "web", "APP_SECRET", 2, "app.py")
        self.worker = _component(self.repository, "worker", "WRONG_NAME", 2, "worker.py")

    def test_one_bad_component_keeps_the_valid_component(self):
        validated = validate_analysis(_findings(self.repository, [self.web, self.worker]), self.files)
        requirements = {component["component_id"]: set(component["input_requirements"]) for component in validated["components"]}
        self.assertEqual(requirements, {"web": {"APP_SECRET"}, "worker": set()})

    def test_the_model_can_correct_only_the_bad_component(self):
        calls = {"count": 0}
        broken = _component(self.repository, "worker", "WORKER_TOKEN", 9, "worker.py")

        def create(**kwargs):
            calls["count"] += 1
            if calls["count"] == 1:
                document = _findings(self.repository, [self.web, broken])
            else:
                fixed = _component(self.repository, "worker", "WORKER_TOKEN", 2, "worker.py")
                document = {"summary": "Service setup", "components": [fixed], "connections": [], "blockers": [], "limitations": []}
                self.assertIn("worker", kwargs["messages"][-1]["content"])
                self.assertNotIn("web", json.loads(kwargs["messages"][1]["content"])["review_components"])
            message = ChatCompletionMessage(role="assistant", tool_calls=[{
                "id": f"call-{calls['count']}",
                "type": "function",
                "function": {"name": "finish_analysis", "arguments": json.dumps(model_findings(document))},
            }])
            return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="tool_calls")],
                                   usage=SimpleNamespace(total_tokens=10))

        with patch.object(AgentSettings, "client") as factory:
            factory.return_value.__enter__.return_value.chat.completions.create.side_effect = create
            settings = AgentSettings("openai_compatible", "https://model.invalid/v1", "fixture", "fixture-key", "",
                                     max_calls=4, timeout=30)
            result = analyze(self.files, settings=settings)
        self.assertEqual(calls["count"], 2)
        requirements = {component["component_id"]: set(component["input_requirements"]) for component in result["components"]}
        self.assertEqual(requirements, {"web": {"APP_SECRET"}, "worker": {"WORKER_TOKEN"}})
        self.assertEqual(result["model_usage"]["result_corrections"], 1)

    def test_analysis_reserves_steps_for_submission_and_correction(self):
        calls = []
        valid = model_findings(_findings(self.repository, [self.web]))
        files = {self.repository: {"app.py": self.files[self.repository]["app.py"]}}

        def create(**kwargs):
            calls.append([tool["function"]["name"] for tool in kwargs["tools"]])
            step = len(calls)
            if step <= 8:
                name = "read_file"
                arguments = {"repository_id": self.repository, "path": "app.py", "start_line": step, "end_line": step}
            else:
                name = "finish_analysis"
                arguments = dict(valid)
                if step == 9:
                    arguments["unexpected"] = "invalid"
            message = ChatCompletionMessage(role="assistant", tool_calls=[{
                "id": f"call-{step}", "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)},
            }])
            return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="tool_calls")],
                                   usage=SimpleNamespace(total_tokens=10))

        with patch.object(AgentSettings, "client") as factory:
            factory.return_value.__enter__.return_value.chat.completions.create.side_effect = create
            settings = AgentSettings("openai_compatible", "https://model.invalid/v1", "fixture", "fixture-key", "",
                                     max_calls=12, timeout=30)
            result = analyze(files, settings=settings)
        self.assertIn("read_file", calls[7])
        self.assertEqual(calls[8], ["finish_analysis"])
        self.assertEqual(calls[9], ["finish_analysis"])
        self.assertEqual(result["model_usage"]["result_corrections"], 1)


class ToolFailureTests(unittest.TestCase):
    def test_repeated_invalid_checkpoints_stop_and_report_the_failure(self):
        repository = "a" * 32
        message = ChatCompletionMessage(role="assistant", tool_calls=[{
            "id": "fixture", "type": "function",
            "function": {"name": "save_setup_progress", "arguments": "{}"},
        }])
        response = SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="tool_calls")], usage=None)
        progress = []
        with patch.object(AgentSettings, "client") as factory:
            client = factory.return_value.__enter__.return_value
            client.chat.completions.create.return_value = response
            settings = AgentSettings("openai_compatible", "https://model.invalid/v1", "fixture", "fixture-key", "",
                                     max_calls=20, timeout=30)
            with self.assertRaisesRegex(RunnerError, "repeatedly failed.*Checkpoint requires"):
                analyze({repository: {"app.py": b"print('ok')\n"}}, progress=progress.append, settings=settings)
        self.assertEqual(client.chat.completions.create.call_count, 3)
        self.assertTrue(any("Last tool failure: save_setup_progress: Checkpoint requires" in item for item in progress))

    def test_step_limit_reports_last_source_tool_failure(self):
        repository = "a" * 32
        message = ChatCompletionMessage(role="assistant", tool_calls=[{
            "id": "fixture", "type": "function",
            "function": {"name": "read_file", "arguments": json.dumps({"repository_id": repository, "path": "missing.py"})},
        }])
        response = SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="tool_calls")], usage=None)
        with patch.object(AgentSettings, "client") as factory:
            factory.return_value.__enter__.return_value.chat.completions.create.return_value = response
            settings = AgentSettings("openai_compatible", "https://model.invalid/v1", "fixture", "fixture-key", "",
                                     max_calls=2, timeout=30)
            with self.assertRaisesRegex(RunnerError, "step limit.*Last tool failure: read_file: File is not"):
                analyze({repository: {"app.py": b"print('ok')\n"}}, settings=settings)

    def test_repeating_an_already_answered_source_request_stops_the_pass(self):
        repository = "a" * 32
        message = ChatCompletionMessage(role="assistant", tool_calls=[{
            "id": "fixture", "type": "function",
            "function": {"name": "read_file", "arguments": json.dumps({"repository_id": repository, "path": "app.py"})},
        }])
        response = SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="tool_calls")], usage=None)
        with patch.object(AgentSettings, "client") as factory:
            client = factory.return_value.__enter__.return_value
            client.chat.completions.create.return_value = response
            settings = AgentSettings("openai_compatible", "https://model.invalid/v1", "fixture", "fixture-key", "",
                                     max_calls=20, timeout=30)
            with self.assertRaisesRegex(RunnerError, "repeated the same already-answered source request"):
                analyze({repository: {"app.py": b"print('ok')\n"}}, settings=settings)
        self.assertEqual(client.chat.completions.create.call_count, 4)


class HeartbeatTests(unittest.TestCase):
    def test_a_long_model_request_reports_that_it_is_still_running(self):
        repository = "c" * 32
        tools = RepositoryTools({repository: {"app.py": b"print('ok')\n"}})
        tools.deadline = time.monotonic() + 30
        progress = []

        def create(**kwargs):
            time.sleep(0.25)
            return SimpleNamespace(choices=[SimpleNamespace(message=ChatCompletionMessage(role="assistant"))], usage=None)

        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        _request_completion(client, tools, progress.append, status="Last result rejection: WORKER_TOKEN",
                            heartbeat_interval=0.05, model="fixture", messages=[])
        self.assertTrue(any("still running" in message and "WORKER_TOKEN" in message for message in progress))

    def test_a_quiet_operation_keeps_the_last_progress_when_it_is_marked_interrupted(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        controller = Controller(Path(temporary.name))
        self.addCleanup(controller.close)
        source = controller.sources.create("audit", {"app.py": b"print('ok')\n"}, {"kind": "zip"})
        project = controller.projects.create("audit", "Heartbeat", [source["source_id"]])
        saved = controller.projects.update(project["project_id"], "audit", project["revision"],
                                           {"state": "analyzing", "progress": "Result rejection 1: variable WORKER_TOKEN"})
        with patch("platform.controller.time.time", return_value=saved["updated_at"] + 20):
            fresh = controller.project("audit", project["project_id"])
        self.assertEqual(fresh["state"], "analyzing")
        with patch("platform.controller.time.time", return_value=saved["updated_at"] + 361):
            interrupted = controller.project("audit", project["project_id"])
        self.assertEqual(interrupted["state"], "analysis_failed")
        self.assertIn("WORKER_TOKEN", interrupted["error"])
        self.assertIn("stopped reporting progress", interrupted["error"])


class CitedPathTests(unittest.TestCase):
    def test_an_upload_folder_prefix_still_cites_the_stored_file(self):
        evidence = {"path": "upload/app.py", "line": 1}
        self.assertEqual(_evidence_text(evidence, {"app.py": b"print('ok')\n"}), "print('ok')")
        self.assertEqual(evidence["path"], "app.py")

    def test_a_grouped_run_may_cite_the_other_upload(self):
        page, service = "a" * 32, "b" * 32
        repositories = {page: {"app.py": b"print('page')\n"}, service: {"main.py": b"print('service')\n"}}
        analysis = {"components": [
            {"component_id": "page", "repository_id": page, "directory": "."},
            {"component_id": "service", "repository_id": service, "directory": "."},
        ]}
        plan = {"execution_groups": [{
            "application": "page", "components": ["page", "service"],
            "reason": "The page calls the service.",
            "evidence": [{"path": "main.py", "line": 1}],
        }]}
        targets = execution_targets(plan, analysis, repositories)
        self.assertEqual(targets, {"page": "page", "service": "service"})


class FactPackTests(unittest.TestCase):
    def test_settings_are_reads_and_parameters_stay_parameters(self):
        from platform.facts.pack import build_fact_pack
        repository = "a" * 32
        files = {repository: {"app.py": b"import os\nclass Client:\n    def __init__(self, maas_url):\n        self.url = maas_url\nprint(os.getenv('SPEECH_KEY', 'local'))\n"}}
        pack = build_fact_pack(files)["repositories"][0]
        self.assertEqual(pack["settings"], [{"name": "SPEECH_KEY", "path": "app.py", "line": 5, "has_default": True}])
        self.assertEqual(pack["parameters"], [{"name": "maas_url", "path": "app.py", "line": 3}])
        self.assertFalse(pack["settings_truncated"])
        self.assertFalse(pack["parameters_truncated"])

    def test_a_missing_local_import_is_named(self):
        from platform.facts.pack import build_fact_pack, start_import_error
        repository = "a" * 32
        files = {"Pkg/__init__.py": b"from .worker import run\n", "app.py": b"print('ok')\n"}
        pack = build_fact_pack({repository: files})["repositories"][0]
        self.assertEqual(pack["missing_imports"], [{"path": "Pkg/__init__.py", "line": 1, "module": "Pkg.worker"}])
        message = start_import_error(["python", "-c", "import Pkg, time; time.sleep(3600)"], files)
        self.assertIn("Pkg/__init__.py line 1 imports Pkg.worker", message)
        self.assertIn("Pkg.worker", start_import_error(["python", "-m", "Pkg"], files))
        self.assertIn("Pkg.worker", start_import_error(["python", "Pkg/__init__.py"], files))
        self.assertIn("Pkg.worker", start_import_error(["python", "-m", "Pkg.child"], files))
        self.assertIsNone(start_import_error(["python", "app.py"], files))
        from platform.facts.pack import start_file_error
        library = {"lib.py": b"from .config import Name\nclass Name:\n    pass\n", "loop.py": b"while True:\n    pass\n",
                   "idle.py": b"def loop():\n    while True:\n        pass\n",
                   "run.py": b"def main():\n    while True:\n        pass\nif __name__ == '__main__':\n    main()\n"}
        self.assertIn("relative import", start_file_error(["python", "lib.py"], library))
        self.assertIsNone(start_file_error(["python", "app.py"], files))
        self.assertIsNone(start_file_error(["python", "loop.py"], library))
        self.assertIsNone(start_file_error(["python", "run.py"], library))

    def test_a_start_import_chain_must_install_third_party_packages(self):
        from platform.facts.pack import missing_install_error
        files = {
            "run.py": b"import sys, types\nsys.modules.setdefault('pkg', types.ModuleType('pkg'))\nfrom pkg.worker import run\nwhile True:\n    run()\n",
            "pkg/__init__.py": b"import not_started\n",
            "pkg/worker.py": b"import numpy\nfrom .client import Client\n",
            "pkg/client.py": b"from azure.storage.filedatalake import DataLakeServiceClient\nimport os\n",
        }
        install = [{"argv": ["python", "-m", "pip", "install", "azure-storage-file-datalake"]}]
        message = missing_install_error(["python", "run.py"], install, files)
        self.assertIn("numpy", message)
        self.assertNotIn("not_started", message)
        self.assertNotIn("os", message)
        self.assertNotIn("azure.storage.filedatalake", message)
        covered = install + [{"argv": ["python", "-m", "pip", "install", "numpy"]}]
        self.assertIsNone(missing_install_error(["python", "run.py"], covered, files))

    def test_a_reached_library_download_must_be_installed_in_a_private_directory(self):
        from platform.facts.pack import library_data_error
        files = {
            "app.py": b"import subprocess, sys\nsubprocess.Popen([sys.executable, '-m', 'uvicorn', 'main:app'])\n",
            "main.py": b"from routes import process\n",
            "routes/process.py": b"from services.text_utils import chunk_text\n",
            "services/text_utils.py": b"import nltk\ndef ready():\n    for resource in ('punkt_tab', 'punkt'):\n        nltk.download(resource, quiet=True)\n",
            "unused.py": b"import nltk\nnltk.download('stopwords')\n",
            "client.py": b"def fetch(client):\n    client.download('site_data.txt')\n",
        }
        start = ["streamlit", "run", "app.py", "--server.port", "8501"]
        pip = [{"argv": ["python", "-m", "pip", "install", "-r", "requirements.txt"]}]
        message = library_data_error(start, pip, {}, files)
        self.assertIn("services/text_utils.py line 4 downloads punkt_tab", message)
        self.assertIn("punkt", message)
        self.assertNotIn("stopwords", message)
        self.assertNotIn("site_data", message)
        self.assertIsNone(library_data_error(start, [], {}, files))
        self.assertIsNone(library_data_error(["python", "client.py"], pip, {}, files))
        placed = pip + [{"argv": ["python", "-m", "venv", "/tmp/sandbox-venv"]},
                        {"argv": ["python", "-m", "nltk.downloader", "punkt_tab", "punkt"]}]
        ready = {"NLTK_DATA": "/work/source/.library-data", "NLTK_ALLOW_PROXIED_URLOPEN": "1"}
        self.assertIsNone(library_data_error(start, placed, ready, files))
        self.assertIn("/tmp", library_data_error(start, placed, {"NLTK_DATA": "/tmp/nltk_data", "NLTK_ALLOW_PROXIED_URLOPEN": "1"}, files))
        self.assertIn("NLTK_ALLOW_PROXIED_URLOPEN", library_data_error(start, placed, {"NLTK_DATA": "/work/source/.library-data"}, files))

    def test_an_empty_default_is_required_only_when_the_start_exits(self):
        from platform.project_inputs import require_start_settings, team_requirements
        files = {
            "settings.py": (
                "import os\n"
                "def read(name, default=''):\n"
                "    value = os.environ.get(name)\n"
                "    return default if value is None else value\n"
                "ACCOUNT = read('ACCOUNT_NAME', '')\n"
                "CONTAINER = read('FILESYSTEM', '')\n"
                "MODE = read('MODE', 'auto')\n"
                "QUIET = read('QUIET', '')\n"
                "INTERVAL = read('INTERVAL', '6')\n"
            ).encode(),
            "run.py": (
                "import sys\n"
                "def load():\n"
                "    sys.exit('Set ACCOUNT_NAME and FILESYSTEM. MODE stays at its default.')\n"
                "def main():\n"
                "    load()\n"
                "    while True:\n"
                "        pass\n"
                "if __name__ == '__main__':\n"
                "    main()\n"
            ).encode(),
        }
        repository = "b" * 32
        analysis = {"components": [{
            "repository_id": repository, "component_id": "app", "directory": ".",
            "input_requirements": {},
        }]}
        require_start_settings(analysis, {repository: files})
        asked = team_requirements(analysis["components"][0])
        self.assertEqual(set(asked), {"ACCOUNT_NAME", "FILESYSTEM"})
        self.assertTrue(asked["ACCOUNT_NAME"]["required"])
        require_start_settings(analysis, {repository: files})
        self.assertEqual(set(team_requirements(analysis["components"][0])), {"ACCOUNT_NAME", "FILESYSTEM"})


class AutoScopeFallbackTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.controller = Controller(Path(temporary.name))
        self.addCleanup(self.controller.close)

    def test_analysis_retries_with_a_focused_scope_after_output_limit(self):
        repository = "d" * 32
        files = {"app.py": b"import os\nAPP_SECRET = os.getenv('APP_SECRET')\n"}
        files.update({f"docs/guide-{index:03d}.md": b"# guide\n" * 400 for index in range(320)})
        source = self.controller.sources.create("audit", files, {"kind": "zip"})
        project = self.controller.projects.create("audit", "Fallback", [source["source_id"]])
        project = self.controller.projects.update(project["project_id"], "audit", project["revision"], {"state": "analyzing"})
        calls = []

        def fake_analyze(repositories, cancelled, progress, settings):
            calls.append(sum(len(item) for item in repositories.values()))
            if len(calls) == 1:
                raise RunnerError("The model response reached its output limit before completing structured findings. Narrow the source selection and retry.")
            return _findings(repository, [_component(repository, "web", "APP_SECRET", 2)])

        with patch("platform.controller.analyze", side_effect=fake_analyze):
            self.controller._analyze_project("audit", project, object())
        saved = self.controller.projects.get(project["project_id"], "audit")
        self.assertEqual(calls, sorted(calls, reverse=True))
        self.assertEqual(len(calls), 2)
        self.assertLess(calls[1], calls[0])
        self.assertEqual(saved["state"], "needs_inputs", saved.get("error"))
        self.assertIn("focused-analysis fallback", " ".join(saved["analysis"]["limitations"]))

    def test_non_scope_failure_does_not_retry(self):
        source = self.controller.sources.create("audit", {"app.py": b"print('ok')\n"}, {"kind": "zip"})
        project = self.controller.projects.create("audit", "NoRetry", [source["source_id"]])
        project = self.controller.projects.update(project["project_id"], "audit", project["revision"], {"state": "analyzing"})
        calls = []

        def fake_analyze(repositories, cancelled, progress, settings):
            calls.append(1)
            raise RunnerError("Synthetic provider failure.")

        with patch("platform.controller.analyze", side_effect=fake_analyze):
            self.controller._analyze_project("audit", project, object())
        saved = self.controller.projects.get(project["project_id"], "audit")
        self.assertEqual(len(calls), 1)
        self.assertEqual(saved["state"], "analysis_failed")
        self.assertEqual(saved["error"], "Synthetic provider failure.")


class FindingsRepairTests(unittest.TestCase):
    def test_a_misnamed_input_is_dropped_and_an_incomplete_external_dependency_is_unknown(self):
        repository = "c" * 32
        component = _component(repository, "app", "SPEECH_KEY", 1)
        component["input_requirements"]["client_id"] = {
            **component["input_requirements"]["SPEECH_KEY"],
            "reason": "Client.",
            "evidence": [{"path": "app.py", "line": 1}],
        }
        component["dependencies"] = [{
            "name": "Cosmos DB", "provisioning": "external", "reason": "Database",
            "capabilities": ["database"], "evidence": [{"path": "app.py", "line": 1}],
            "local_assessment": {"candidate": "docker emulator", "outcome": "incompatible",
                                 "reason": "Missing emulator configuration in the repository.", "unmet_capabilities": []},
        }]
        findings = _findings(repository, [component])
        validated = validate_analysis(findings, {repository: {"app.py": b"import os\nos.getenv('SPEECH_KEY')\n"}})
        self.assertNotIn("client_id", validated["components"][0]["input_requirements"])
        self.assertEqual(validated["components"][0]["dependencies"][0]["provisioning"], "unknown")
        self.assertNotIn("local_assessment", validated["components"][0]["dependencies"][0])


if __name__ == "__main__":
    unittest.main()

import copy
import io
import json
import tempfile
import threading
import unittest
from pathlib import Path
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
from jsonschema import Draft202012Validator
from openai import APIStatusError, RateLimitError
from openai.types.chat import ChatCompletionMessage

from platform.controller import Controller
from platform.errors import RunnerError
from platform.profile import ProjectProfile
from platform.project_inputs import REQUIREMENT_SCHEMA, SECRET_MARKER, SecretBox, empty_inputs, public_inputs, save_input_values, validate_analysis, validate_repository_coverage
from platform.project_plan import bind_profile, validate_plan
from platform.redact import redact
from platform.setup_policy import validate_setup_policy
from tests.test_profiles import manual_profile


def input_analysis(repository="a" * 32):
    return {"analysis_id": "b" * 32, "components": [{"repository_id": repository, "component_id": "web",
        "runtimes": {},
        "dependencies": [{"name": "remote-provider", "provisioning": "external", "local_assessment": {
            "candidate": "docker emulator", "outcome": "incompatible",
            "reason": "No Docker emulator covers this provider.",
            "unmet_capabilities": ["provider API"]}}],
        "input_requirements": {"STORAGE_URL": {"type": "string", "required": True, "sensitive": False,
            "binding": "environment", "provided_by": "team", "dependency": "remote-provider", "format": "https_url"}}}]}


def model_findings(value):
    """Translate the stored findings shape into the strict wire shape finish_analysis accepts."""
    result = copy.deepcopy(value)
    optional = set(REQUIREMENT_SCHEMA["properties"]) - set(REQUIREMENT_SCHEMA["required"])
    connections = result.pop("connections", [])
    for component in result["components"]:
        component["connections"] = [{key: item for key, item in connection.items() if key != "source"}
                                    for connection in connections if connection.get("source") == component["component_id"]]
        component["runtimes"] = [{"name": name, "version": version} for name, version in component["runtimes"].items()]
        requirements = component["input_requirements"]
        component["input_requirements"] = []
        dependencies = {item["name"]: item for item in component["dependencies"]}
        for dependency in dependencies.values():
            dependency.setdefault("local_assessment", None)
            if isinstance(dependency["local_assessment"], dict):
                dependency["local_assessment"].setdefault("documentation", None)
            dependency["input_requirements"] = []
        for name, requirement in requirements.items():
            parent = dependencies[requirement["dependency"]] if requirement["dependency"] is not None else component
            fields = {**dict.fromkeys(optional), **{field: content for field, content in requirement.items() if field != "dependency"}}
            if fields["binding"] == "environment":
                del fields["environment_override"]
            if parent is not component and parent["provisioning"] in {"local", "emulated", "mocked", "external"}:
                del fields["provided_by"]
            parent["input_requirements"].append({"variable": name, "requirement": fields})
    for disposition in result.get("repository_dispositions", []):
        component_ids = disposition.pop("component_ids", [])
        disposition["consumers"] = [] if disposition.get("role") == "application" else component_ids
    return result


class AgentBudgetTests(unittest.TestCase):
    def settings(self, overrides=None):
        from platform.setup_agent import AgentSettings

        configuration = {"SANDBOX_MODEL_ENDPOINT": "https://model.invalid/v1/", "SANDBOX_MODEL_NAME": "fixture",
                         "SANDBOX_MODEL_API_KEY": "synthetic-key", **(overrides or {})}
        with patch("platform.agent.settings.dotenv_values", return_value=configuration), \
                patch.dict("os.environ", {}, clear=True):
            return AgentSettings.load()

    def test_larger_default_budgets_are_independent_of_repository_count(self):
        settings = self.settings()
        self.assertEqual(settings.max_calls, 96)
        self.assertEqual(settings.timeout, 1800)
        self.assertIsNone(settings.token_limit)
        self.assertIsNone(settings.max_completion_tokens)
        self.assertIsNone(settings.context_limit_bytes)
        self.assertIsNone(settings.max_invalid_finalizations)

    def test_operator_can_raise_budgets_or_disable_cumulative_token_cap(self):
        settings = self.settings({"SANDBOX_MODEL_TOKEN_LIMIT": "0", "SANDBOX_MODEL_MAX_OUTPUT_TOKENS": "64000",
                                  "SANDBOX_MODEL_MAX_CALLS": "200", "SANDBOX_MODEL_TIMEOUT": "3600",
                                  "SANDBOX_MODEL_CONTEXT_BYTES": "1000000"})
        self.assertIsNone(settings.token_limit)
        self.assertEqual(settings.max_completion_tokens, 64000)
        self.assertEqual(settings.max_calls, 200)
        self.assertEqual(settings.timeout, 3600)
        self.assertEqual(settings.context_limit_bytes, 1000000)

    def test_invalid_budget_values_are_rejected_without_echoing_values(self):
        for value in ("invalid-private-value", "-1", "100000001"):
            with self.subTest(value=value), self.assertRaises(RunnerError) as caught:
                self.settings({"SANDBOX_MODEL_TOKEN_LIMIT": value})
            self.assertNotIn("invalid-private-value", str(caught.exception))

    def test_model_access_check_uses_configured_client_without_printing_secrets(self):
        import check_model_access

        settings = self.settings()
        output = io.StringIO()
        with patch.object(check_model_access.AgentSettings, "load", return_value=settings), \
                patch.object(check_model_access.AgentSettings, "client") as factory, redirect_stdout(output):
            self.assertEqual(check_model_access.main([]), 0)
        factory.return_value.__enter__.return_value.chat.completions.create.assert_called_once()
        self.assertIn("accepted", output.getvalue())
        self.assertNotIn("synthetic-key", output.getvalue())

    def test_model_access_check_reports_status_without_provider_error_body(self):
        import check_model_access

        settings = self.settings()
        response = httpx.Response(404, request=httpx.Request("POST", "https://model.invalid"))
        error = APIStatusError("synthetic-private-value", response=response, body=None)
        output = io.StringIO()
        with patch.object(check_model_access.AgentSettings, "load", return_value=settings), \
                patch.object(check_model_access.AgentSettings, "client") as factory, redirect_stdout(output):
            factory.return_value.__enter__.return_value.chat.completions.create.side_effect = error
            self.assertEqual(check_model_access.main([]), 1)
        self.assertIn("HTTP 404", output.getvalue())
        self.assertNotIn("synthetic-private-value", output.getvalue())

    def test_foundry_probe_does_not_change_configured_endpoint(self):
        import check_model_access

        settings = self.settings({"SANDBOX_MODEL_ENDPOINT": "https://fixture.services.ai.azure.com/"})
        output = io.StringIO()
        with patch.object(check_model_access.AgentSettings, "load", return_value=settings), \
                patch.object(check_model_access.AgentSettings, "client", autospec=True) as factory, redirect_stdout(output):
            self.assertEqual(check_model_access.main(["--foundry-v1"]), 0)
        self.assertEqual(factory.call_args.args[0].endpoint, "https://fixture.services.ai.azure.com/openai/v1/")
        self.assertEqual(settings.endpoint, "https://fixture.services.ai.azure.com/")


class ModelRetryTests(unittest.TestCase):
    def error(self, status=429, headers=None):
        response = httpx.Response(status, headers=headers,
                                  request=httpx.Request("POST", "https://model.invalid/v1/chat/completions"))
        return APIStatusError("Synthetic provider error", response=response, body=None)

    def test_retry_after_milliseconds_seconds_dates_and_fallback(self):
        from platform.setup_agent import _retry_delay

        self.assertEqual(_retry_delay(httpx.Headers({"retry-after-ms": "1250", "retry-after": "9"}), 0), 1.25)
        self.assertEqual(_retry_delay(httpx.Headers({"retry-after": "12"}), 0), 12)
        with patch("platform.agent.tools.time.time", return_value=100):
            self.assertEqual(_retry_delay(httpx.Headers({"retry-after": "Thu, 01 Jan 1970 00:02:40 GMT"}), 0), 60)
        for value in ("invalid", "nan", "inf", "-1"):
            with self.subTest(value=value), patch("platform.agent.tools.random.uniform", return_value=0.5):
                self.assertEqual(_retry_delay(httpx.Headers({"retry-after": value}), 2), 8.5)

    def test_retries_are_bounded_and_other_statuses_are_not_retried(self):
        from platform.setup_agent import RepositoryTools, _request_completion

        for status, expected in ((429, 6), (400, 1), (401, 1), (403, 1)):
            with self.subTest(status=status):
                client = Mock()
                client.chat.completions.create.side_effect = self.error(status, {"retry-after-ms": "1"})
                tools = RepositoryTools({})
                with patch.object(tools.cancelled, "wait", return_value=False) as wait, self.assertRaises(RunnerError):
                    _request_completion(client, tools, None, model="fixture", messages=[])
                self.assertEqual(client.chat.completions.create.call_count, expected)
                self.assertEqual(wait.call_count, 5 if status == 429 else 0)

    def test_cancellation_and_deadline_prevent_another_request(self):
        from platform.setup_agent import RepositoryTools, _request_completion

        client = Mock()
        client.chat.completions.create.side_effect = self.error(headers={"retry-after": "10"})
        tools = RepositoryTools({})
        with patch.object(tools.cancelled, "wait", return_value=True), self.assertRaisesRegex(RunnerError, "cancelled"):
            _request_completion(client, tools, None, model="fixture")
        self.assertEqual(client.chat.completions.create.call_count, 1)
        client.reset_mock()
        tools.deadline = 105
        with patch("platform.agent.loop.time.monotonic", return_value=100), \
                patch.object(tools.cancelled, "wait") as wait, self.assertRaisesRegex(RunnerError, "beyond"):
            _request_completion(client, tools, None, model="fixture")
        self.assertEqual(client.chat.completions.create.call_count, 1)
        wait.assert_not_called()

        client.reset_mock()
        tools.deadline = float("inf")
        tools.cancelled.set()
        with self.assertRaisesRegex(RunnerError, "cancelled"):
            _request_completion(client, tools, None, model="fixture")
        client.chat.completions.create.assert_not_called()

    def test_long_retry_wait_reports_progress_and_keeps_context(self):
        from platform.setup_agent import RepositoryTools, _request_completion

        tools = RepositoryTools({})
        tools.deadline += 1000
        client = Mock()
        expected = object()
        client.chat.completions.create.side_effect = [self.error(headers={"retry-after": "65"}), expected]
        progress = []
        messages = [{"role": "user", "content": "fixture"}]
        with patch.object(tools.cancelled, "wait", return_value=False) as wait:
            self.assertIs(_request_completion(client, tools, progress.append, model="fixture", messages=messages), expected)
        self.assertEqual([call.args[0] for call in wait.call_args_list], [30.0, 30.0, 5.0])
        self.assertEqual(len(progress), 3)
        self.assertIs(client.chat.completions.create.call_args_list[0].kwargs["messages"], messages)
        self.assertIs(client.chat.completions.create.call_args_list[1].kwargs["messages"], messages)


class SourceRedactionTests(unittest.TestCase):
    def test_imports_identifiers_and_environment_lookups_remain_readable(self):
        from platform.setup_agent import _sanitize

        lines = [
            "from langchain_openai import AzureChatOpenAI",
            "from helpers.chat_client import get_chat_completion",
            "def get_chat_completion(messages):",
            'AZURE_OPENAI_API_KEY = os.getenv("AZURE_OPENAI_API_KEY")',
            'OPENAI_API_KEY = os.environ["OPENAI_API_KEY"]',
            'AZURE_STORAGE_CONNECTION_STRING = os.getenv("AZURE_STORAGE_CONNECTION_STRING")',
            'client = AzureOpenAI(api_key=os.getenv("AZURE_OPENAI_API_KEY"), azure_endpoint=endpoint)',
            "const client = new ServiceClient(process.env.SERVICE_API_KEY);",
        ]
        with patch("requests.sessions.Session.request", side_effect=AssertionError("Network verification is forbidden.")) as network:
            for line in lines:
                with self.subTest(line=line):
                    self.assertEqual(_sanitize(line), line)
            network.assert_not_called()

    def test_entropy_values_and_bare_secret_lines_remain_masked(self):
        from platform.setup_agent import _sanitize

        value = "t7R9v2W4x6Y8z1A3b5C7d9E0f2G4h6J8"
        for line in (f'payload = "{value}"', value, f"  {value}  "):
            with self.subTest(line=line):
                self.assertNotIn(value, _sanitize(line))
                self.assertIn("[REDACTED_SECRET]", _sanitize(line))

    def test_uploaded_allowlist_comments_cannot_disable_secret_redaction(self):
        from platform.setup_agent import _sanitize

        value = "synthetic-source-password-624198"
        line = f'password = "{value}"  # pragma: allowlist secret'
        self.assertNotIn(value, _sanitize(line))
        self.assertIn("[REDACTED_SECRET]", _sanitize(line))

    def test_secret_replacement_does_not_corrupt_longer_identifiers(self):
        from platform.setup_agent import _sanitize

        with patch("platform.agent.settings.scan_line", return_value=[SimpleNamespace(type="Secret Keyword", secret_value="abc")]):
            self.assertEqual(_sanitize('abc_password = "abc"'), 'abc_password = "[REDACTED_SECRET]"')

    def test_source_tools_preserve_evidence_lines_and_hide_values(self):
        from platform.setup_agent import RepositoryTools

        repository = "a" * 32
        content = b'from helpers.chat_client import get_chat_completion\nAPI_KEY = "synthetic-source-password-624198"\n'
        tools = RepositoryTools({repository: {"worker.py": content}})
        result = tools.call("read_file", {"repository_id": repository, "path": "worker.py"})
        self.assertEqual(result["lines"][0], {"line": 1, "text": "from helpers.chat_client import get_chat_completion"})
        self.assertEqual(result["lines"][1]["line"], 2)
        self.assertNotIn("synthetic-source-password-624198", json.dumps(result))
        matches = tools.call("search_files", {"repository_id": repository, "text": "get_chat_completion"})
        self.assertEqual(matches["matches"][0]["text"], result["lines"][0]["text"])

    def test_batched_reads_are_bounded_and_share_source_protection(self):
        from platform.setup_agent import RepositoryTools

        repository = "a" * 32
        tools = RepositoryTools({repository: {"first.py": b"import os\n",
            "second.py": b'password = "synthetic-source-password-624198"\n'}})
        result = tools.call("read_files", {"repository_id": repository,
            "requests": [{"path": "first.py"}, {"path": "second.py"}]})
        self.assertEqual(len(result["results"]), 2)
        self.assertEqual(result["results"][0]["lines"][0]["text"], "import os")
        self.assertNotIn("synthetic-source-password-624198", json.dumps(result))
        with self.assertRaises(RunnerError):
            tools.call("read_files", {"repository_id": repository, "requests": [{"path": "first.py"}] * 9})

    def test_source_batches_limit_payload_and_allow_exact_continuation(self):
        from platform.setup_agent import RepositoryTools

        repository = "a" * 32
        content = (("fixture setting " * 50) + "\n") * 200
        files = {f"settings-{index}.py": content.encode() for index in range(8)}
        tools = RepositoryTools({repository: files})
        with patch("platform.agent.tools._sanitize", side_effect=lambda line: line):
            result = tools.call("read_files", {"repository_id": repository,
                "requests": [{"path": path} for path in files]})
            self.assertLessEqual(len(json.dumps(result, separators=(",", ":"), ensure_ascii=False).encode()), 16000)
            self.assertEqual({item["path"] for item in result["results"]}, set(files))
            for item in result["results"]:
                self.assertTrue(item["truncated"])
                self.assertEqual(item["next_line"], item["lines"][-1]["line"] + 1)
                following = tools.call("read_file", {"repository_id": repository, "path": item["path"],
                                                     "start_line": item["next_line"]})
                self.assertEqual(following["lines"][0]["line"], item["next_line"])

    def test_large_source_sets_use_inventory_and_paginated_tools(self):
        from platform.setup_agent import RepositoryTools

        repository = "a" * 32
        tools = RepositoryTools({repository: {f"file-{index}.py": b"pass\n" for index in range(120)}})
        initial = tools.initial_context()
        self.assertEqual(initial["preloaded_sources"], [])
        self.assertEqual(len(initial["repositories"][0]["file_inventory"]), 20)
        self.assertTrue(initial["repositories"][0]["inventory_truncated"])
        self.assertEqual(initial["repositories"][0]["files"], 120)

    def test_initial_context_prioritizes_setup_without_hiding_other_source(self):
        from platform.setup_agent import RepositoryTools

        repository = "a" * 32
        setup = {"requirements.txt": b"example-framework==1.0\n", ".python-version": b"3.13\n",
                 ".env.example": b'API_KEY="synthetic-source-password-624198"\n',
                 "README.md": b"Run main.py\n", "src/main.py": b"import settings\n",
                 "src/settings.py": b'import os\nAPI_KEY = os.getenv("API_KEY")\n',
                 "src/clients/storage.py": b"from transport import Client\n"}
        other = {"src/pricing_rules.py": b"business_logic_only = True\n",
                 "tests/settings.py": b"fixture_only = True\n", "assets/package.json": b"{}\n"}
        tools = RepositoryTools({repository: {**setup, **other}})
        initial = tools.initial_context()
        self.assertEqual(len(initial["preloaded_sources"]), 4)
        following = tools.call("read_setup_batch", {"offset": initial["setup_batches"]["next_offset"]})
        self.assertEqual({source["path"] for source in initial["preloaded_sources"] + following["sources"]}, set(setup))
        self.assertEqual(initial["preloaded_sources"][0]["path"], "requirements.txt")
        self.assertNotIn("business_logic_only", json.dumps(initial))
        self.assertNotIn("fixture_only", json.dumps(initial))
        self.assertNotIn("synthetic-source-password-624198", json.dumps(initial))
        result = tools.call("read_file", {"repository_id": repository, "path": "src/pricing_rules.py"})
        self.assertEqual(result["lines"][0]["text"], "business_logic_only = True")

    def test_large_repository_preloads_nested_setup_files(self):
        from platform.setup_agent import RepositoryTools

        repository = "a" * 32
        files = {f"assets/{index}.txt": b"unrelated payload\n" * 100 for index in range(120)}
        files["services/backend/pyproject.toml"] = b"[project]\nname = 'fixture'\n"
        files["services/frontend/package.json"] = b'{"scripts": {"start": "example-server"}}\n'
        tools = RepositoryTools({repository: files})
        initial = tools.initial_context()
        self.assertEqual({source["path"] for source in initial["preloaded_sources"]},
                         {"services/backend/pyproject.toml", "services/frontend/package.json"})
        self.assertEqual(initial["repositories"][0]["file_inventory"][0]["path"], "services/backend/pyproject.toml")
        self.assertEqual(initial["repositories"][0]["files"], 122)

    def test_setup_preview_limits_preserve_repository_coverage_and_pagination(self):
        from platform.setup_agent import RepositoryTools

        repositories = {str(index) * 32: {f"service-{number}/package.json": b"{}\n" for number in range(120)}
                        for index in range(1, 6)}
        tools = RepositoryTools(repositories)
        initial = tools.initial_context()
        self.assertEqual(len(initial["preloaded_sources"]), 4)
        following = tools.call("read_setup_batch", {"offset": initial["setup_batches"]["next_offset"]})
        self.assertEqual({source["repository_id"] for source in initial["preloaded_sources"] + following["sources"]}, set(repositories))
        self.assertEqual(following["next_offset"], 8)
        identity = next(iter(repositories))
        first = tools.call("list_files", {"repository_id": identity})
        second = tools.call("list_files", {"repository_id": identity, "offset": first["next_offset"]})
        self.assertEqual(first["files"][:20], [{"path": item["path"], "bytes": item["bytes"]}
                            for item in initial["repositories"][0]["file_inventory"]])
        self.assertEqual({item["path"] for item in first["files"] + second["files"]}, set(repositories[identity]))

    def test_setup_previews_bound_content_and_keep_followup_line_numbers(self):
        from platform.setup_agent import RepositoryTools

        repository = "a" * 32
        content = (("fixture setting " * 100) + "\n") * 200
        tools = RepositoryTools({repository: {f"config/settings-{index}.txt": content.encode() for index in range(10)}})
        with patch("platform.agent.tools._sanitize", side_effect=lambda line: line):
            initial = tools.initial_context()
            previews = initial["preloaded_sources"]
            self.assertEqual(len(previews), 4)
            self.assertTrue(all(source["truncated"] for source in previews))
            self.assertTrue(all(sum(len(line["text"].encode()) for line in source["lines"]) <= 8000 for source in previews))
            self.assertLessEqual(len(json.dumps(previews, ensure_ascii=False, separators=(",", ":")).encode()), 16000)
            source = previews[0]
            following = source["lines"][-1]["line"] + 1
            result = tools.call("read_file", {"repository_id": repository, "path": source["path"], "start_line": following})
            self.assertEqual(result["lines"][0]["line"], following)

    def test_search_pages_preserve_all_matches_with_small_payloads(self):
        from platform.setup_agent import RepositoryTools

        repository = "a" * 32
        tools = RepositoryTools({repository: {"settings.py": (("fixture setting " * 50 + "\n") * 65).encode()}})
        offset = 0
        found = []
        with patch("platform.agent.tools._sanitize", side_effect=lambda line: line):
            for attempt in range(10):
                result = tools.call("search_files", {"repository_id": repository, "text": "fixture", "offset": offset})
                self.assertLessEqual(len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode()), 16000)
                found.extend(match["line"] for match in result["matches"])
                offset = result["next_offset"]
                if offset is None:
                    break
        self.assertIsNone(offset)
        self.assertEqual(found, list(range(1, 66)))

    def test_checkpoints_validate_evidence_coverage_and_redact_notes(self):
        from platform.setup_agent import RepositoryTools, _checkpoint

        repository = "a" * 32
        tools = RepositoryTools({repository: {"main.py": b"import os\n"}, "b" * 32: {"service.py": b"pass\n"}})
        tools.call("read_file", {"repository_id": repository, "path": "main.py"})
        arguments = {"repositories": [{"repository_id": repository,
                        "notes": 'password = "synthetic-source-password-624198"',
                        "evidence": [{"path": "main.py", "line": 1}]},
                       {"repository_id": "b" * 32, "notes": "Not inspected yet.", "evidence": []}],
                     "unresolved": "Identify startup configuration."}
        saved = _checkpoint(arguments, tools)
        self.assertNotIn("synthetic-source-password-624198", json.dumps(saved))
        self.assertEqual(saved["repositories"][0]["evidence"][0]["text"], "import os")
        incomplete = {"repositories": arguments["repositories"]}
        saved = _checkpoint(incomplete, tools)
        self.assertIn("Unresolved questions were not provided", saved["unresolved"])
        self.assertNotIn("unresolved", incomplete)
        saved = _checkpoint({**arguments, "repositories": json.dumps(arguments["repositories"])}, tools)
        self.assertEqual(len(saved["repositories"]), 2)
        single_tools = RepositoryTools({repository: {"main.py": b"import os\n"}})
        single_tools.call("read_file", {"repository_id": repository, "path": "main.py"})
        single = {**arguments, "repositories": arguments["repositories"][0]}
        self.assertEqual(len(_checkpoint(single, single_tools)["repositories"]), 1)
        self.assertEqual(len(_checkpoint({**single, "repositories": json.dumps(single["repositories"])}, single_tools)["repositories"]), 1)
        with self.assertRaisesRegex(RunnerError, "expected 'array', received str.*actual array structure"):
            _checkpoint({**arguments, "repositories": "not JSON"}, tools)
        with self.assertRaisesRegex(RunnerError, "unresolved"):
            _checkpoint({**arguments, "unresolved": None}, tools)
        with self.assertRaisesRegex(RunnerError, "every project repository"):
            _checkpoint({**arguments, "repositories": arguments["repositories"][:1]}, tools)
        arguments["repositories"][0]["evidence"][0]["line"] = 2
        with self.assertRaisesRegex(RunnerError, "Not delivered: main.py:2.*main.py:1"):
            _checkpoint(arguments, tools)

    def test_checkpoint_rejects_scanned_but_undelivered_evidence(self):
        from platform.setup_agent import RepositoryTools, _checkpoint

        repository = "a" * 32
        tools = RepositoryTools({repository: {"main.py": b"import os\n" + b"fixture detail " * 100 + b"\n"}})
        with patch("platform.agent.tools._sanitize", side_effect=lambda line: line):
            result = tools._read_range(repository, {"path": "main.py"}, 200)
        tools._remember_source(result, repository)
        self.assertIn((repository, "main.py", 2), tools.cache)
        self.assertNotIn((repository, "main.py", 2), tools.delivered)
        checkpoint = {"repositories": [{"repository_id": repository, "notes": "Partial preview.",
                        "evidence": [{"path": "main.py", "line": 2}]}], "unresolved": ""}
        with self.assertRaisesRegex(RunnerError, "Not delivered: main.py:2.*main.py:1"):
            _checkpoint(checkpoint, tools)

    def test_draft_compaction_preserves_source_tool_protocol(self):
        from platform.setup_agent import _discard_superseded_drafts

        def call(identity, name):
            return {"id": identity, "type": "function", "function": {"name": name, "arguments": "{}"}}

        messages = [{"role": "system", "content": "fixture"}, {"role": "user", "content": "source inventory"},
                    {"role": "assistant", "tool_calls": [call("old", "finish_analysis"), call("read", "read_file")]},
                    {"role": "tool", "tool_call_id": "old", "content": "old validation error"},
                    {"role": "tool", "tool_call_id": "read", "content": "numbered source evidence"},
                    {"role": "assistant", "tool_calls": [call("new", "finish_analysis")]},
                    {"role": "tool", "tool_call_id": "new", "content": "latest validation error"}]
        _discard_superseded_drafts(messages, "finish_analysis")
        self.assertEqual([item["id"] for message in messages for item in message.get("tool_calls", [])], ["read", "new"])
        self.assertEqual([message["tool_call_id"] for message in messages if message["role"] == "tool"], ["read", "new"])
        self.assertIn("numbered source evidence", json.dumps(messages))
        self.assertNotIn("old validation error", json.dumps(messages))

    def test_credential_values_are_masked_without_network_verification(self):
        from platform.setup_agent import _sanitize

        values = {"password": "synthetic-source-password-624198",
                  "API_KEY": "t7R9v2W4x6Y8z1A3b5C7d9E0f2G4h6J8"}
        with patch("requests.sessions.Session.request", side_effect=AssertionError("Network verification is forbidden.")) as network:
            for name, value in values.items():
                with self.subTest(name=name):
                    sanitized = _sanitize(f'{name} = "{value}"')
                    self.assertNotIn(value, sanitized)
                    self.assertIn(name, sanitized)
                    self.assertIn("[REDACTED_SECRET]", sanitized)
            network.assert_not_called()


class InputProtectionTests(unittest.TestCase):
    def test_json2_requires_external_capability_gap_before_asking_team(self):
        analysis = input_analysis()
        component = analysis["components"][0]
        template = component["input_requirements"].pop("STORAGE_URL")
        component["dependencies"] = [
            {"name": "object-storage", "provisioning": "external", "local_assessment": {
                "candidate": "Azurite", "outcome": "compatible", "reason": "Supports required blob read/write operations.",
                "unmet_capabilities": []}},
            {"name": "remote-provider", "provisioning": "external", "local_assessment": {
                "candidate": "Local service substitute", "outcome": "incompatible",
                "reason": "The application requires a provider-owned deployment unavailable locally.",
                "unmet_capabilities": ["Access to the provider-owned deployment"]}}]
        component["input_requirements"] = {
            "Storage_Connection": {**template, "dependency": "object-storage"},
            "RemoteProvider_Key": {**template, "dependency": "remote-provider", "sensitive": True}}
        result = empty_inputs(analysis)
        self.assertEqual(result["components"][0]["values"], {"RemoteProvider_Key": None})
        component["dependencies"][0]["provisioning"] = "emulated"
        component["input_requirements"]["Storage_Connection"]["provided_by"] = "platform"
        self.assertEqual(empty_inputs(analysis)["components"], result["components"])
        self.assertEqual([item["dependency"] for item in result["setup"]["external_services"]], ["object-storage", "remote-provider"])
        self.assertEqual([item["dependency"] for item in empty_inputs(analysis)["setup"]["external_services"]], ["remote-provider"])
        del component["dependencies"][1]["local_assessment"]
        self.assertEqual(empty_inputs(analysis)["components"], [])

    def test_signed_url_is_encrypted_masked_and_preserved(self):
        analysis = input_analysis()
        submitted = empty_inputs(analysis)
        url = "https://storage.example/container?sv=fixture&sig=synthetic-signature"
        submitted["components"][0]["values"]["STORAGE_URL"] = url
        with tempfile.TemporaryDirectory() as directory:
            secrets = SecretBox(Path(directory))
            saved = save_input_values(analysis, submitted, None, secrets, "audit:project")
            self.assertNotIn(url, json.dumps(saved))
            self.assertEqual(public_inputs(saved)["components"][0]["values"]["STORAGE_URL"], SECRET_MARKER)
            self.assertEqual(save_input_values(analysis, public_inputs(saved), saved, secrets, "audit:project"), saved)
            scope = ":".join(("audit", "project", analysis["analysis_id"], "a" * 32, "web", "STORAGE_URL"))
            self.assertEqual(secrets.open(scope, saved["components"][0]["values"]["STORAGE_URL"]), url)
        self.assertNotIn("synthetic-signature", redact("Signature: synthetic-signature", [url]))

    def test_plain_endpoint_remains_editable(self):
        analysis = input_analysis()
        submitted = empty_inputs(analysis)
        submitted["components"][0]["values"]["STORAGE_URL"] = "https://storage.example/container"
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(save_input_values(analysis, submitted, None, SecretBox(Path(directory)), "audit:project"), submitted)

    def test_existing_plaintext_url_is_protected_on_reopen(self):
        with tempfile.TemporaryDirectory() as directory:
            controller = Controller(Path(directory))
            try:
                source = controller.sources.create("audit", {"app.py": b"import os\nSTORAGE_URL = os.getenv('STORAGE_URL')\n"}, {"kind": "zip"})
                project = controller.projects.create("audit", "Migration", [source["source_id"]])
                analysis = input_analysis(source["source_id"])
                inputs = empty_inputs(analysis)
                inputs["setup"]["external_services"][0]["mode"] = "real"
                url = "https://storage.example/container?sig=synthetic-old-signature"
                inputs["components"][0]["values"]["STORAGE_URL"] = url
                controller.projects.update(project["project_id"], "audit", project["revision"],
                    {"analysis": analysis, "inputs": inputs, "plan": {"approval": "old"}, "state": "plan_ready"})
                view = controller.project("audit", project["project_id"])
                self.assertNotIn(url, json.dumps(view))
                self.assertIsNone(view["plan"])
                self.assertTrue(view["analysis"]["components"][0]["input_requirements"]["STORAGE_URL"]["sensitive"])
                saved = controller.projects.get(project["project_id"], "audit")
                self.assertNotIn(url, json.dumps(saved))
            finally:
                controller.close()


class RepositoryCoverageTests(unittest.TestCase):
    def setUp(self):
        self.repositories = {"a" * 32: {"app.py": b"pass\n"}, "b" * 32: {"library.py": b"pass\n"}}
        self.analysis = {"components": [{"repository_id": "a" * 32, "component_id": "web"}],
            "repository_dispositions": [
                {"repository_id": "a" * 32, "role": "application", "component_ids": ["web"], "reason": "Main app",
                 "evidence": [{"path": "app.py", "line": 1}]},
                {"repository_id": "b" * 32, "role": "supporting", "component_ids": ["web"], "reason": "Shared library",
                 "evidence": [{"path": "library.py", "line": 1}]},
            ]}

    def test_application_and_supporting_repositories_are_accounted_for(self):
        validate_repository_coverage(self.analysis, self.repositories)

    def test_related_snapshots_each_keep_their_own_component(self):
        value = copy.deepcopy(self.analysis)
        value["components"].append({"repository_id": "b" * 32, "component_id": "library-api"})
        value["repository_dispositions"][1].update(role="application", component_ids=["library-api"])
        validate_repository_coverage(value, self.repositories)

    def test_an_application_snapshot_without_a_component_is_linked_to_the_existing_run(self):
        value = copy.deepcopy(self.analysis)
        value["repository_dispositions"][1].update(role="application", component_ids=[])
        validate_repository_coverage(value, self.repositories)
        self.assertEqual(value["repository_dispositions"][1]["role"], "supporting")
        self.assertEqual(value["repository_dispositions"][1]["component_ids"], ["web"])

    def test_missing_and_duplicate_repositories_are_rejected(self):
        for mutation in (lambda value: value["repository_dispositions"].pop(),
                         lambda value: value["repository_dispositions"].append(value["repository_dispositions"][0])):
            value = copy.deepcopy(self.analysis)
            mutation(value)
            with self.assertRaises(RunnerError):
                validate_repository_coverage(value, self.repositories)


class ProjectResolutionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.controller = Controller(Path(temporary.name))
        self.addCleanup(self.controller.close)
        self.files = {"app.py": b"import os\nAPP_SECRET = os.getenv('APP_SECRET')\npassword = 'synthetic-source-password-624198'\n"}
        source = self.controller.sources.create("audit", self.files, {"kind": "zip"})
        self.repository = source["source_id"]
        self.repositories = {self.repository: self.files}
        self.project = self.controller.projects.create("audit", "Resolution", [self.repository])
        self.proof = patch("platform.controller.require_supported_plan")
        self.proof.start()
        self.addCleanup(self.proof.stop)
        evidence = [{"path": "app.py", "line": 2}]
        self.findings = {"summary": "Local configuration", "repository_dispositions": [
            {"repository_id": self.repository, "role": "application", "component_ids": ["web"],
             "reason": "Main application", "evidence": evidence}],
            "components": [{"repository_id": self.repository, "component_id": "web", "name": "Web", "kind": "web",
                "directory": ".", "runtimes": {"python": "3.12"}, "entrypoints": ["app.py"], "dependencies": [], "evidence": evidence,
                "input_requirements": {"APP_SECRET": {"type": "string", "required": True, "sensitive": True,
                    "reason": "Local signing value", "binding": "environment", "provided_by": "platform",
                    "dependency": None, "evidence": evidence}}}], "connections": [], "blockers": [], "limitations": []}
        profile = manual_profile()
        profile["applications"][0].update(application_dir="repositories/" + self.repository, readiness=[{"probe": "tcp", "port": 8080}])
        self.plan = {"summary": "Local setup", "profile": profile, "generated_files": {}, "input_bindings": [],
            "platform_bindings": [{"repository_id": self.repository, "component_id": "web", "variable": "APP_SECRET",
                "target": "web", "environment_variable": "APP_SECRET", "value": {"kind": "literal", "value": ""}}],
            "dependency_bindings": [], "local_secrets": [], "blockers": []}

    def test_local_resolution_precedes_inputs_and_finalizes_without_model(self):
        observed = []

        def model(repositories, *args, planning=None, **kwargs):
            observed.append(planning is not None)
            current = self.controller.projects.get(self.project["project_id"], "audit")
            if planning is None:
                self.assertIsNone(current["inputs"])
            return copy.deepcopy(self.plan) if planning else validate_analysis(copy.deepcopy(self.findings), repositories)

        project = self.controller.projects.update(self.project["project_id"], "audit", 1, {"state": "analyzing"})
        with patch("platform.controller.analyze", side_effect=model):
            self.controller._analyze_project("audit", project, object())
        saved = self.controller.projects.get(project["project_id"], "audit")
        self.assertEqual(saved["state"], "analyzed", saved.get("error"))
        self.assertEqual(observed, [False])
        self.assertEqual(saved["inputs"]["components"], [])
        with patch("platform.controller.analyze", side_effect=model) as planned:
            self.controller._generate_project_plan("audit", saved, object())
            self.assertEqual(planned.call_count, 1)
        saved = self.controller.projects.get(project["project_id"], "audit")
        self.assertEqual(saved["state"], "plan_ready", saved.get("error"))
        bound = bind_profile(saved["plan"], saved, "audit", self.controller.input_secrets)
        secret = bound.applications[0].runtime_environment["APP_SECRET"]
        self.assertRegex(secret, r"^Sandbox_[0-9a-f]{16}aA1!$")
        with patch("platform.controller.agent_status", return_value={"configured": True}):
            view = self.controller.project("audit", project["project_id"])
        self.assertNotIn(secret, json.dumps(view))
        self.assertNotIn("_resolution_plan", view["analysis"])

    def test_missing_platform_binding_blocks_before_questions(self):
        self.plan["platform_bindings"] = []
        project = self.controller.projects.update(self.project["project_id"], "audit", 1, {"state": "analyzing"})
        with patch("platform.controller.analyze", return_value=validate_analysis(self.findings, self.repositories)):
            self.controller._analyze_project("audit", project, object())
        saved = self.controller.projects.get(project["project_id"], "audit")
        self.assertEqual(saved["state"], "analyzed")
        self.assertEqual(saved["inputs"]["components"], [])

    def test_planner_resolves_setup_findings_with_concrete_actions(self):
        self.findings["blockers"] = ["Runtime version must be selected for the simulator."]
        runtime = next(iter(self.plan["profile"]["applications"][0]["runtimes"]))
        self.plan["blocker_resolutions"] = [{"blocker_index": 0,
            "resolution": "The plan selects an explicit runtime version for review.",
            "actions": [{"target": "web", "kind": "runtime", "reference": runtime}]}]
        project = self.controller.projects.update(self.project["project_id"], "audit", 1, {"state": "analyzing"})
        with patch("platform.controller.analyze", side_effect=lambda *args, **kwargs: validate_analysis(self.findings, self.repositories)):
            self.controller._analyze_project("audit", project, object())
        saved = self.controller.projects.get(project["project_id"], "audit")
        self.assertEqual(saved["state"], "blocked", saved.get("error"))
        saved = self.controller.projects.update(project["project_id"], "audit", saved["revision"], {"state": "blocked"})
        with patch("platform.controller.analyze", return_value=self.plan) as model:
            self.controller._generate_project_plan("audit", saved, object())
        saved = self.controller.projects.get(project["project_id"], "audit")
        self.assertEqual(model.call_count, 1)
        self.assertEqual(saved["analysis"]["blockers"], [])
        self.assertEqual(saved["analysis"]["resolved_blockers"][0]["blocker"], self.findings["blockers"][0])
        self.assertTrue(saved["analysis"]["_resolution_plan"])

    def test_setup_blockers_cannot_be_dropped_or_resolved_with_missing_actions(self):
        analysis = validate_analysis(copy.deepcopy(self.findings), self.repositories)
        analysis["blockers"] = ["Runtime selection is needed."]
        with self.assertRaisesRegex(RunnerError, "Every reported blocker"):
            validate_plan(self.plan, analysis, self.repositories)
        valid = {"blocker_index": 0, "resolution": "The plan chooses an explicit runtime.",
                 "actions": [{"target": "web", "kind": "runtime",
                              "reference": next(iter(self.plan["profile"]["applications"][0]["runtimes"]))}]}
        for action in ({"target": "missing", "kind": "image", "reference": None},
                       {"target": "web", "kind": "runtime", "reference": "unknown-language"},
                       {"target": "web", "kind": "install", "reference": 99}):
            with self.subTest(action=action), self.assertRaises(RunnerError):
                validate_plan({**self.plan, "blocker_resolutions": [{**valid, "actions": [action]}]}, analysis, self.repositories)
        with self.assertRaisesRegex(RunnerError, "Every reported blocker"):
            validate_plan({**self.plan, "blocker_resolutions": [valid, valid]}, analysis, self.repositories)
        self.assertEqual(analysis["blockers"], ["Runtime selection is needed."])

    def test_unknown_dependencies_remain_hard_stops_for_planning(self):
        findings = copy.deepcopy(self.findings)
        component = findings["components"][0]
        component["dependencies"] = [{"name": "unresolved-device", "provisioning": "unknown",
            "reason": "Capability has not been established.", "capabilities": ["Device capability"], "evidence": component["evidence"]}]
        component["input_requirements"]["APP_SECRET"].update(dependency="unresolved-device", provided_by="team")
        analysis = validate_analysis(findings, self.repositories)
        self.assertTrue(analysis["blockers"])
        plan = {**copy.deepcopy(self.plan), "blocker_resolutions": [{"blocker_index": 0,
            "resolution": "Claim that an ordinary image resolves the unknown device.",
            "actions": [{"target": "web", "kind": "image", "reference": None}]}]}
        with self.assertRaisesRegex(RunnerError, "unknown or unassessed"):
            validate_plan(plan, analysis, self.repositories)

    def test_resolution_api_queues_planning_without_resetting_inputs(self):
        findings = validate_analysis(copy.deepcopy(self.findings), self.repositories)
        findings["analysis_id"] = "c" * 32
        findings["blockers"] = ["Runtime selection is needed."]
        values = empty_inputs(findings)
        project = self.controller.projects.update(self.project["project_id"], "audit", 1,
            {"state": "blocked", "analysis": findings, "inputs": values})
        settings = SimpleNamespace(provider="openai_compatible", model="fixture")
        with patch("platform.controller.AgentSettings.load", return_value=settings), \
                patch.object(self.controller.agent_executor, "submit") as submit:
            updated = self.controller.generate_project_plan("audit", project["project_id"], {"revision": project["revision"]})
        self.assertEqual(updated["state"], "planning")
        self.assertEqual(updated["inputs"], values)
        self.assertIs(submit.call_args.args[3], settings)
        self.assertEqual(submit.call_args.args[2]["analysis"]["analysis_id"], findings["analysis_id"])

    def test_blocked_setup_collects_exact_team_keys_without_unblocking_plan(self):
        self.findings["components"][0]["dependencies"] = [{"name": "remote-provider", "provisioning": "external",
            "reason": "No Docker emulator covers this provider.", "capabilities": ["remote signing"], "evidence": self.findings["components"][0]["evidence"],
            "local_assessment": {"candidate": "docker emulator", "outcome": "incompatible",
                                 "reason": "No Docker emulator covers this provider.", "unmet_capabilities": ["remote signing"]}}]
        self.findings["components"][0]["input_requirements"]["APP_SECRET"].update(
            provided_by="team", dependency="remote-provider", reason="An external signing value owned by the team")
        self.findings["blockers"] = ["Another component needs an unsupported runtime capability."]
        real = {"analysis_id": "pending", "components": [], "setup": {"runtime_versions": [], "external_services": [
            {"repository_id": self.repository, "component_id": "web", "dependency": "remote-provider", "mode": "real"}]}}
        project = self.controller.projects.update(self.project["project_id"], "audit", 1, {"state": "analyzing", "inputs": real})
        blocked_plan = {**copy.deepcopy(self.plan), "blockers": self.findings["blockers"]}
        with patch("platform.controller.analyze", side_effect=[validate_analysis(self.findings, self.repositories), blocked_plan]) as model:
            self.controller._analyze_project("audit", project, object())
        self.assertEqual(model.call_count, 1)
        view = self.controller.project("audit", project["project_id"])
        self.assertEqual(view["state"], "blocked")
        self.assertEqual(view["inputs"]["components"][0]["values"], {"APP_SECRET": None})
        renamed = copy.deepcopy(view["inputs"])
        renamed["components"][0]["values"] = {"app_secret": "synthetic-team-value"}
        with self.assertRaisesRegex(RunnerError, "exact names"):
            self.controller.submit_project_inputs("audit", project["project_id"],
                {"revision": view["revision"], "inputs_json": json.dumps(renamed)})
        submitted = copy.deepcopy(view["inputs"])
        submitted["components"][0]["values"]["APP_SECRET"] = "synthetic-team-value"
        with patch("platform.controller.analyze") as model:
            updated = self.controller.submit_project_inputs("audit", project["project_id"],
                {"revision": view["revision"], "inputs_json": json.dumps(submitted)})
            model.assert_not_called()
        self.assertEqual(updated["state"], "blocked")
        self.assertEqual(updated["inputs"]["components"][0]["values"]["APP_SECRET"], SECRET_MARKER)
        self.assertEqual(updated["analysis"]["blockers"], self.findings["blockers"])
        stored = self.controller.projects.get(project["project_id"], "audit")
        self.assertNotIn("synthetic-team-value", json.dumps(stored))
        with self.assertRaises(RunnerError):
            self.controller.provision_project("audit", project["project_id"], {"revision": updated["revision"], "approval": "not-approved"})

    def test_setup_resume_keeps_saved_secrets_out_of_planning_context(self):
        findings = copy.deepcopy(self.findings)
        findings["analysis_id"] = "c" * 32
        findings["blockers"] = ["Runtime version must be selected for the simulator."]
        findings["components"][0]["dependencies"] = [{"name": "remote-provider", "provisioning": "external",
            "reason": "No Docker emulator covers this provider.", "capabilities": ["remote signing"], "evidence": findings["components"][0]["evidence"],
            "local_assessment": {"candidate": "docker emulator", "outcome": "incompatible",
                                 "reason": "No Docker emulator covers this provider.", "unmet_capabilities": ["remote signing"]}}]
        findings["components"][0]["input_requirements"]["APP_SECRET"].update(
            provided_by="team", dependency="remote-provider", reason="External signing value")
        submitted = empty_inputs(findings)
        submitted["setup"]["external_services"][0]["mode"] = "real"
        submitted["components"][0]["values"]["APP_SECRET"] = "synthetic-private-team-value"
        values = save_input_values(findings, submitted, None, self.controller.input_secrets, "audit:" + self.project["project_id"])
        project = self.controller.projects.update(self.project["project_id"], "audit", 1,
            {"state": "planning", "analysis": findings, "inputs": values})
        plan = copy.deepcopy(self.plan)
        plan.update(platform_bindings=[], local_secrets=[], input_bindings=[{
            "repository_id": self.repository, "component_id": "web", "variable": "APP_SECRET", "target": "web", "environment_variable": "APP_SECRET"}])
        runtime = next(iter(plan["profile"]["applications"][0]["runtimes"]))
        plan["blocker_resolutions"] = [{"blocker_index": 0, "resolution": "The plan selects an explicit runtime for review.",
            "actions": [{"target": "web", "kind": "runtime", "reference": runtime}]}]
        availability = []

        def model(repositories, *args, planning=None, **kwargs):
            self.assertIsNotNone(planning)
            self.assertNotIn("synthetic-private-team-value", json.dumps(planning))
            self.assertNotIn("ciphertext", json.dumps(planning))
            self.assertNotIn("inputs", planning)
            self.assertEqual(planning["components"][0]["input_requirements"]["APP_SECRET"]["status"], "supplied_unverified")
            availability.append(planning.get("input_availability"))
            return plan

        with patch("platform.controller.analyze", side_effect=model) as model:
            self.controller._generate_project_plan("audit", project, object())
        model.assert_called_once()
        self.assertEqual(availability, [[{"repository_id": self.repository, "component_id": "web",
                         "variable": "APP_SECRET", "supplied": True, "authenticated": False}]])
        saved = self.controller.projects.get(project["project_id"], "audit")
        self.assertEqual(saved["state"], "plan_ready", saved.get("error"))
        self.assertEqual(saved["inputs"], values)
        self.assertEqual(saved["analysis"]["analysis_id"], findings["analysis_id"])
        self.assertEqual(saved["analysis"]["blockers"], [])
        self.assertNotIn("synthetic-private-team-value", json.dumps(saved))

    def test_rejected_plan_keeps_the_saved_analysis_and_inputs(self):
        findings = validate_analysis(copy.deepcopy(self.findings), self.repositories)
        findings["analysis_id"] = "c" * 32
        findings["blockers"] = ["Runtime version must be selected for the simulator."]
        values = empty_inputs(findings)
        project = self.controller.projects.update(self.project["project_id"], "audit", 1,
            {"state": "planning", "analysis": findings, "inputs": values})
        rejected = copy.deepcopy(self.plan)
        rejected["profile"].pop("applications")
        rejected["blockers"] = ["The application requires a Windows-only named pipe."]
        rejected["blocker_details"] = [{"blocker_index": 0, "category": "unsupported_platform", "component_id": "web",
            "reference": None, "requirement": "A Windows named pipe cannot be hosted on this Linux runner.",
            "evidence": [{"path": "app.py", "line": 2}]}]
        with patch("platform.controller.analyze", return_value=rejected) as model:
            self.controller._generate_project_plan("audit", project, object())
        model.assert_called_once()
        self.assertIsNotNone(model.call_args.kwargs.get("planning"))
        self.assertIsNone(model.call_args.kwargs.get("reviewing"))
        saved = self.controller.projects.get(project["project_id"], "audit")
        self.assertEqual(saved["state"], "plan_failed")
        self.assertEqual(saved["analysis"]["analysis_id"], findings["analysis_id"])
        self.assertEqual(saved["analysis"]["blockers"], findings["blockers"])
        self.assertEqual(saved["inputs"], values)

    def test_external_service_concern_resolves_with_input_binding_without_values(self):
        findings = copy.deepcopy(self.findings)
        component = findings["components"][0]
        component["dependencies"] = [{"name": "external-provider", "provisioning": "external",
            "reason": "A provider-owned identity is required.", "capabilities": ["Use provider-owned identity"],
            "evidence": component["evidence"], "local_assessment": {
                "candidate": "Local service substitute", "outcome": "incompatible",
                "reason": "A local substitute cannot provide the required external identity.",
                "unmet_capabilities": ["Use provider-owned identity"]}}]
        component["input_requirements"]["APP_SECRET"].update(provided_by="team", dependency="external-provider")
        findings["blockers"] = ["The service must remain external because no equivalent local substitute is available."]
        findings = validate_analysis(findings, self.repositories)
        findings["analysis_id"] = "c" * 32
        plan = copy.deepcopy(self.plan)
        plan.update(platform_bindings=[], local_secrets=[], input_bindings=[{
            "repository_id": self.repository, "component_id": "web", "variable": "APP_SECRET", "target": "web", "environment_variable": "APP_SECRET"}],
            blocker_resolutions=[{"blocker_index": 0, "resolution": "Runtime input binding configures the external service.",
                "actions": [{"target": "web", "kind": "input", "reference": "APP_SECRET"}]}])

        with patch("platform.controller.analyze", return_value=copy.deepcopy(plan)) as model:
            result = self.controller._resolve_setup(findings, self.repositories, lambda message: None, object())
        self.assertEqual(findings["blockers"], [])
        self.assertEqual(result["input_bindings"][0]["variable"], "APP_SECRET")
        availability = model.call_args.kwargs["planning"]["input_availability"]
        self.assertEqual(availability, [{"repository_id": self.repository, "component_id": "web",
                                        "variable": "APP_SECRET", "supplied": False, "authenticated": False}])
        self.assertNotIn("inputs", model.call_args.kwargs["planning"])
        self.assertEqual(model.call_args.kwargs["planning"]["components"][0]["input_requirements"]["APP_SECRET"]["status"], "missing")
        plan["blocker_resolutions"][0]["actions"][0]["reference"] = "MISSING_KEY"
        with self.assertRaisesRegex(RunnerError, "must reference an existing"):
            validate_plan(plan, findings, self.repositories)

    def test_request_parameter_is_not_a_team_setup_input(self):
        files = {"app.py": b"import os\nMixedCase_Key = os.getenv('MixedCase_Key')\ndef ingest(url):\n    return url\n"}
        findings = copy.deepcopy(self.findings)
        component = findings["components"][0]
        template = component["input_requirements"].pop("APP_SECRET")
        component["input_requirements"] = {
            "MixedCase_Key": {**template, "provided_by": "team", "evidence": [{"path": "app.py", "line": 2}]},
            "url": {**template, "provided_by": "team", "evidence": [{"path": "app.py", "line": 3}]}}
        validated = validate_analysis(findings, {self.repository: files})
        validated["analysis_id"] = "c" * 32
        requirements = validated["components"][0]["input_requirements"]
        self.assertIn("MixedCase_Key", requirements)
        self.assertNotIn("url", requirements)
        self.assertEqual(empty_inputs(validated)["components"], [])

    def test_public_json2_filters_stale_platform_fields_without_deleting_saved_values(self):
        findings = validate_analysis(copy.deepcopy(self.findings), self.repositories)
        findings["analysis_id"] = "c" * 32
        findings["blockers"] = ["Setup requires review."]
        saved = self.controller.projects.update(self.project["project_id"], "audit", 1, {
            "state": "blocked", "analysis": findings,
            "inputs": {"analysis_id": findings["analysis_id"], "components": [{"repository_id": self.repository,
                       "component_id": "web", "values": {"APP_SECRET": "synthetic-stale-value"}}]}})
        view = Controller._project_view(saved)
        self.assertEqual(view["inputs"]["components"], [])
        self.assertNotIn("synthetic-stale-value", json.dumps(view))
        self.assertEqual(saved["inputs"]["components"][0]["values"]["APP_SECRET"], "synthetic-stale-value")

    def test_legacy_external_fields_request_review_without_rewriting_findings(self):
        findings = copy.deepcopy(self.findings)
        findings["analysis_id"] = "c" * 32
        component = findings["components"][0]
        component["dependencies"] = [{"name": "unreviewed-store", "provisioning": "external",
                                      "reason": "No emulator files were present."}]
        component["input_requirements"]["APP_SECRET"].update(provided_by="team", dependency="unreviewed-store")
        saved = self.controller.projects.update(self.project["project_id"], "audit", 1,
            {"state": "blocked", "analysis": findings, "inputs": None})
        view = Controller._project_view(saved)
        self.assertEqual(view["inputs"]["components"], [])
        self.assertEqual([item["mode"] for item in view["inputs"]["setup"]["external_services"]], ["mock"])
        self.assertIn("local capability assessment", view["progress"])
        self.assertNotIn("local_assessment", saved["analysis"]["components"][0]["dependencies"][0])

    def test_external_dependency_cannot_skip_or_contradict_local_assessment(self):
        findings = copy.deepcopy(self.findings)
        component = findings["components"][0]
        dependency = {"name": "fixture-service", "provisioning": "external", "reason": "Fixture service",
                      "capabilities": ["Required provider feature"], "evidence": component["evidence"]}
        component["dependencies"] = [dependency]
        component["input_requirements"]["APP_SECRET"].update(dependency="fixture-service", provided_by="team")
        unassessed = validate_analysis(findings, self.repositories)
        self.assertEqual(unassessed["components"][0]["dependencies"][0]["provisioning"], "unknown")
        self.assertTrue(any("fixture-service" in item for item in unassessed["blockers"]))
        dependency["local_assessment"] = {"candidate": "Compatible emulator", "outcome": "compatible",
                                           "reason": "Required capabilities are available locally.", "unmet_capabilities": []}
        contradicted = validate_analysis(findings, self.repositories)
        self.assertEqual(contradicted["components"][0]["dependencies"][0]["provisioning"], "unknown")
        self.assertNotIn("local_assessment", contradicted["components"][0]["dependencies"][0])
        dependency["provisioning"] = "emulated"
        component["input_requirements"]["APP_SECRET"]["provided_by"] = "platform"
        result = validate_analysis(findings, self.repositories)
        result["analysis_id"] = "c" * 32
        self.assertEqual(empty_inputs(result)["components"], [])

    def test_analysis_failure_retains_safe_progress_counters(self):
        expected = "Analyzing repositories: model request 5/96; 1 files preloaded; 2 source calls; 0 source errors; 1 result corrections."

        def fail(repositories, cancelled, progress, settings):
            progress(expected)
            raise RunnerError("Synthetic provider failure.")

        project = self.controller.projects.update(self.project["project_id"], "audit", 1, {"state": "analyzing"})
        with patch("platform.controller.analyze", side_effect=fail):
            self.controller._analyze_project("audit", project, object())
        saved = self.controller.projects.get(project["project_id"], "audit")
        self.assertEqual(saved["state"], "analysis_failed")
        self.assertEqual(saved["progress"], expected)
        self.assertEqual(saved["error"], "Synthetic provider failure.")

    def test_generated_readiness_cannot_execute_an_application_test(self):
        self.plan["profile"]["applications"][0]["readiness"] = [{"argv": ["python", "-m", "pytest"]}]
        with self.assertRaises(RunnerError):
            validate_plan(self.plan, validate_analysis(self.findings, self.repositories), self.repositories)

    def test_findings_tool_uses_a_strict_closed_contract(self):
        from platform.project_inputs import ANALYSIS_SCHEMA
        from platform.setup_agent import analysis_tools

        function = analysis_tools()[-1]["function"]
        self.assertIs(function.get("strict"), True)
        schema = function["parameters"]

        def check_objects(node):
            if isinstance(node, dict):
                if node.get("type") == "object":
                    self.assertIs(node.get("additionalProperties"), False)
                    self.assertEqual(set(node["required"]), set(node["properties"]))
                for child in node.values():
                    check_objects(child)
            elif isinstance(node, list):
                for child in node:
                    check_objects(child)

        check_objects(schema)
        component = schema["properties"]["components"]["items"]["properties"]
        self.assertEqual(component["input_requirements"]["type"], "array")
        self.assertEqual(component["runtimes"]["type"], "array")
        public_component = ANALYSIS_SCHEMA["properties"]["components"]["items"]["properties"]
        self.assertEqual(public_component["input_requirements"]["type"], "object")
        self.assertEqual(public_component["runtimes"]["type"], "object")

    def test_strict_findings_round_trip_preserves_names_and_null_dependencies(self):
        from platform.setup_agent import _findings_arguments, analysis_tools

        findings = copy.deepcopy(self.findings)
        findings["components"][0]["runtimes"] = {"python": "3.12", "node": None}
        findings["components"][0]["input_requirements"]["FeatureFlag"] = {
            **copy.deepcopy(findings["components"][0]["input_requirements"]["APP_SECRET"]),
            "required": False, "sensitive": False}
        wire = model_findings(findings)
        Draft202012Validator(analysis_tools()[-1]["function"]["parameters"]).validate(wire)
        self.assertEqual(_findings_arguments(wire), findings)
        self.assertIn("variable", wire["components"][0]["input_requirements"][0])

    def test_dependency_references_are_derived_from_their_structural_owner(self):
        from platform.setup_agent import _findings_arguments, analysis_tools

        findings = copy.deepcopy(self.findings)
        component = findings["components"][0]
        component["dependencies"] = [{"name": "local-store", "provisioning": "local", "reason": "Fixture service",
                                      "capabilities": ["Provide local configuration"], "evidence": component["evidence"]}]
        component["input_requirements"]["APP_SECRET"]["dependency"] = "local-store"
        wire = model_findings(findings)
        Draft202012Validator(analysis_tools()[-1]["function"]["parameters"]).validate(wire)
        self.assertEqual(_findings_arguments(wire), findings)
        self.assertEqual(wire["components"][0]["input_requirements"], [])
        nested = wire["components"][0]["dependencies"][0]
        self.assertNotIn("dependency", nested["input_requirements"][0]["requirement"])
        nested["name"] = "renamed-store"
        canonical = _findings_arguments(wire)
        self.assertEqual(canonical["components"][0]["input_requirements"]["APP_SECRET"]["dependency"], "renamed-store")
        validate_analysis(canonical, self.repositories)
        wire["components"][0]["input_requirements"].append(copy.deepcopy(nested["input_requirements"][0]))
        merged = _findings_arguments(wire)["components"][0]["input_requirements"]
        self.assertEqual(list(merged), ["APP_SECRET"])
        self.assertEqual(merged["APP_SECRET"]["dependency"], "renamed-store")

    def test_resolved_dependency_ownership_is_derived_not_generated(self):
        from platform.setup_agent import _findings_arguments, analysis_tools

        for provisioning, owner in (("local", "platform"), ("emulated", "platform"),
                                    ("mocked", "platform"), ("external", "team")):
            with self.subTest(provisioning=provisioning):
                findings = copy.deepcopy(self.findings)
                component = findings["components"][0]
                component["dependencies"] = [{"name": "fixture-service", "provisioning": provisioning,
                    "reason": "Fixture service", "capabilities": ["Configuration"], "evidence": component["evidence"]}]
                if provisioning == "external":
                    component["dependencies"][0]["local_assessment"] = {
                        "candidate": None, "outcome": "incompatible", "reason": "Provider-owned feature is unavailable locally.",
                        "unmet_capabilities": ["Provider-owned feature"]}
                requirement = component["input_requirements"]["APP_SECRET"]
                requirement.update(dependency="fixture-service", provided_by=owner)
                wire = model_findings(findings)
                nested = wire["components"][0]["dependencies"][0]["input_requirements"][0]["requirement"]
                self.assertNotIn("provided_by", nested)
                Draft202012Validator(analysis_tools()[-1]["function"]["parameters"]).validate(wire)
                canonical = _findings_arguments(wire)
                self.assertEqual(canonical, findings)
                validate_analysis(canonical, self.repositories)
                canonical["components"][0]["input_requirements"]["APP_SECRET"]["provided_by"] = "team" if owner == "platform" else "platform"
                with self.assertRaises(RunnerError):
                    validate_analysis(canonical, self.repositories)
                nested["provided_by"] = "team" if owner == "platform" else "platform"
                self.assertFalse(Draft202012Validator(analysis_tools()[-1]["function"]["parameters"]).is_valid(wire))
                derived = _findings_arguments(wire)["components"][0]["input_requirements"]["APP_SECRET"]
                self.assertEqual(derived["provided_by"], owner)

    def test_unknown_dependency_stays_blocked_without_invented_ownership(self):
        from platform.setup_agent import _findings_arguments, analysis_tools

        findings = copy.deepcopy(self.findings)
        component = findings["components"][0]
        component["dependencies"] = [{"name": "unresolved-service", "provisioning": "unknown",
            "reason": "Capabilities need investigation", "capabilities": ["Unknown service behavior"],
            "evidence": component["evidence"]}]
        component["input_requirements"]["APP_SECRET"].update(dependency="unresolved-service", provided_by="team")
        wire = model_findings(findings)
        Draft202012Validator(analysis_tools()[-1]["function"]["parameters"]).validate(wire)
        canonical = _findings_arguments(wire)
        self.assertEqual(canonical, findings)
        result = validate_analysis(canonical, self.repositories)
        self.assertTrue(result["blockers"])
        self.assertEqual(result["components"][0]["dependencies"][0]["provisioning"], "unknown")

    def test_dependency_transport_preserves_ownership_checks(self):
        from platform.setup_agent import _findings_arguments

        wire = model_findings(self.findings)
        entry = wire["components"][0]["input_requirements"].pop()
        wire["components"][0]["dependencies"] = [{"name": "remote-store", "provisioning": "external", "reason": "Fixture service",
            "capabilities": ["External configuration"], "evidence": self.findings["components"][0]["evidence"],
            "input_requirements": [entry]}]
        self.assertEqual(entry["requirement"]["provided_by"], "platform")
        canonical = _findings_arguments(wire)["components"][0]["input_requirements"]["APP_SECRET"]
        self.assertEqual((canonical["dependency"], canonical["provided_by"]), ("remote-store", "team"))
        validate_analysis(_findings_arguments(wire), self.repositories)
        entry["requirement"]["dependency"] = "invented-other-store"
        canonical = _findings_arguments(wire)["components"][0]["input_requirements"]["APP_SECRET"]
        self.assertEqual((canonical["dependency"], canonical["provided_by"]), ("remote-store", "team"))

    def test_findings_support_more_than_six_repositories(self):
        from platform.setup_agent import _findings_arguments, analysis_tools

        findings = copy.deepcopy(self.findings)
        findings["components"] = []
        findings["repository_dispositions"] = []
        repositories = {}
        for index in range(8):
            repository = f"{index + 1:032x}"
            component_id = f"component-{index}"
            component = copy.deepcopy(self.findings["components"][0])
            component.update(repository_id=repository, component_id=component_id)
            findings["components"].append(component)
            disposition = copy.deepcopy(self.findings["repository_dispositions"][0])
            disposition.update(repository_id=repository, component_ids=[component_id])
            findings["repository_dispositions"].append(disposition)
            repositories[repository] = self.files
        wire = model_findings(findings)
        Draft202012Validator(analysis_tools()[-1]["function"]["parameters"]).validate(wire)
        result = validate_analysis(_findings_arguments(wire), repositories)
        self.assertEqual(len(result["repository_dispositions"]), 8)
        self.assertEqual(len(result["components"]), 8)

    def test_disabled_cumulative_token_cap_still_tracks_usage(self):
        from platform.setup_agent import AgentSettings, analyze

        message = ChatCompletionMessage(role="assistant", tool_calls=[{
            "id": "fixture", "type": "function", "function": {"name": "finish_analysis",
            "arguments": json.dumps(model_findings(self.findings))}}])
        with patch.object(AgentSettings, "client") as factory:
            client = factory.return_value.__enter__.return_value
            client.chat.completions.create.return_value = SimpleNamespace(
                choices=[SimpleNamespace(message=message, finish_reason="tool_calls")],
                usage=SimpleNamespace(total_tokens=1300000))
            settings = AgentSettings("openai_compatible", "https://model.invalid/v1", "fixture", "fixture-key", "",
                                     token_limit=None, max_completion_tokens=64000)
            result = analyze(self.repositories, settings=settings)
        self.assertEqual(result["model_usage"]["total_tokens"], 1300000)
        self.assertEqual(client.chat.completions.create.call_args.kwargs["max_completion_tokens"], 64000)
        self.assertEqual(client.chat.completions.create.call_args.kwargs["timeout"], 300)

    def test_strict_findings_reject_missing_and_unknown_fields(self):
        from platform.setup_agent import analysis_tools

        validator = Draft202012Validator(analysis_tools()[-1]["function"]["parameters"])
        for field in ("summary", "connections", "blockers"):
            wire = model_findings(self.findings)
            del (wire["components"][0] if field == "connections" else wire)[field]
            with self.subTest(field=field):
                self.assertFalse(validator.is_valid(wire))
        wire = model_findings(self.findings)
        wire["components"][0]["unexpected"] = "ignored nowhere"
        self.assertFalse(validator.is_valid(wire))
        wire = model_findings(self.findings)
        wire["repository_dispositions"][0]["evidence"] *= 9
        self.assertFalse(validator.is_valid(wire))

    def test_findings_adapter_rejects_duplicate_and_malformed_entries(self):
        from platform.setup_agent import _findings_arguments

        wire = model_findings(self.findings)
        runtimes = wire["components"][0]["runtimes"]
        runtimes[:] = [{"name": "python", "version": None}, {"name": "python", "version": "3.12"}, {"name": "python", "version": None}]
        entries = wire["components"][0]["input_requirements"]
        duplicate = copy.deepcopy(entries[0])
        duplicate["requirement"]["required"] = False
        entries.append(duplicate)
        canonical = _findings_arguments(wire)["components"][0]
        self.assertEqual(canonical["runtimes"], {"python": "3.12"})
        self.assertEqual(list(canonical["input_requirements"]), ["APP_SECRET"])
        self.assertTrue(canonical["input_requirements"]["APP_SECRET"]["required"])
        wire = model_findings(self.findings)
        wire["components"][0]["input_requirements"][0]["unexpected"] = "not dropped"
        with self.assertRaisesRegex(RunnerError, "invalid fields"):
            _findings_arguments(wire)

    def test_strict_findings_still_enforce_evidence_limits_and_unknown_metadata(self):
        from platform.setup_agent import _findings_arguments

        wire = model_findings(self.findings)
        wire["repository_dispositions"][0]["evidence"] *= 9
        with self.assertRaisesRegex(RunnerError, "maxItems"):
            validate_analysis(_findings_arguments(wire), self.repositories)
        wire = model_findings(self.findings)
        wire["components"][0]["input_requirements"][0]["requirement"]["unexpected"] = None
        with self.assertRaisesRegex(RunnerError, "additionalProperties"):
            validate_analysis(_findings_arguments(wire), self.repositories)

    def test_component_directory_choices_come_from_actual_sources(self):
        from platform.setup_agent import analysis_tools

        repositories = {self.repository: {"src/api/main.py": b"pass\n", "README.md": b"fixture\n"}}
        schema = analysis_tools(repositories)[-1]["function"]["parameters"]
        directory = schema["properties"]["components"]["items"]["properties"]["directory"]
        self.assertEqual(directory["enum"], [".", "src", "src/api"])
        wire = model_findings(self.findings)
        wire["components"][0]["directory"] = "invented-component-name"
        self.assertFalse(Draft202012Validator(schema).is_valid(wire))

    def test_large_directory_inventory_is_paginated_without_an_intake_cap(self):
        from platform.setup_agent import RepositoryTools, analysis_tools

        files = {f"folder-{index:03d}/main.py": b"pass\n" for index in range(250)}
        repositories = {self.repository: files}
        schema = analysis_tools(repositories)[-1]["function"]["parameters"]
        directory = schema["properties"]["components"]["items"]["properties"]["directory"]
        self.assertNotIn("enum", directory)
        tools = RepositoryTools(repositories)
        first = tools.call("list_directories", {"repository_id": self.repository})
        self.assertEqual(first["repository_root"], ".")
        self.assertEqual(first["total"], 251)
        self.assertEqual(len(first["directories"]), 100)
        self.assertEqual(first["next_offset"], 100)
        last = tools.call("list_directories", {"repository_id": self.repository, "offset": 200})
        self.assertEqual(len(last["directories"]), 51)
        self.assertIsNone(last["next_offset"])

    def test_directory_error_identifies_component_and_real_choices(self):
        findings = copy.deepcopy(self.findings)
        findings["components"][0]["directory"] = "invented-private-directory"
        with self.assertRaises(RunnerError) as caught:
            validate_analysis(findings, self.repositories)
        feedback = str(caught.exception)
        self.assertIn('"location": ["components", 0, "directory"]', feedback)
        self.assertIn('"valid_directories": ["."]', feedback)
        self.assertNotIn("invented-private-directory", feedback)

    def test_valid_directory_aliases_are_normalized_and_unsafe_paths_rejected(self):
        for directory in ("./", ".//"):
            findings = copy.deepcopy(self.findings)
            findings["components"][0]["directory"] = directory
            self.assertEqual(validate_analysis(findings, self.repositories)["components"][0]["directory"], ".")
        for directory in ("../outside", "/absolute", "app.py"):
            findings = copy.deepcopy(self.findings)
            findings["components"][0]["directory"] = directory
            with self.subTest(directory=directory), self.assertRaises(RunnerError):
                validate_analysis(findings, self.repositories)

    def test_findings_schema_feedback_identifies_constraints_without_values(self):
        findings = copy.deepcopy(self.findings)
        findings["repository_dispositions"][0]["evidence"] *= 9
        findings["components"][0]["input_requirements"] = ["synthetic-sensitive-invalid-value"]
        with self.assertRaises(RunnerError) as caught:
            validate_analysis(findings, self.repositories)
        feedback = str(caught.exception)
        self.assertNotIn("synthetic-sensitive-invalid-value", feedback)
        self.assertNotIn(self.repository, feedback)
        details = json.loads(feedback.split("Correct these schema constraints: ", 1)[1])
        self.assertEqual(len(details), 2)
        self.assertTrue(any(item["constraint"] == "maxItems" and item["expected"] == 8
                            and item["actual_count"] == 9
                            and item["location"] == ["repository_dispositions", 0, "evidence"] for item in details))
        self.assertTrue(any(item["constraint"] == "type" and item["expected"] == "object"
                            and item["location"] == ["components", 0, "input_requirements"] for item in details))
        findings["components"][0]["input_requirements"] = {"synthetic-sensitive-field-name": {}}
        with self.assertRaises(RunnerError) as caught:
            validate_analysis(findings, self.repositories)
        self.assertNotIn("synthetic-sensitive-field-name", str(caught.exception))

    def test_missing_field_feedback_is_specific_and_not_repeated(self):
        findings = copy.deepcopy(self.findings)
        for field in ("summary", "connections", "limitations"):
            del findings[field]
        findings["repository_dispositions"][0]["evidence"] *= 9
        findings["components"][0]["synthetic-private-extra-field"] = "synthetic-private-value"
        with self.assertRaises(RunnerError) as caught:
            validate_analysis(findings, self.repositories)
        feedback = str(caught.exception)
        details = json.loads(feedback.split("Correct these schema constraints: ", 1)[1])
        required = [item for item in details if item["constraint"] == "required"]
        self.assertEqual(len(required), 1)
        self.assertEqual(set(required[0]["missing"]), {"summary", "connections", "limitations"})
        self.assertTrue(any(item["constraint"] == "maxItems" for item in details))
        self.assertTrue(any(item["constraint"] == "additionalProperties" for item in details))
        self.assertNotIn("synthetic-private-extra-field", feedback)
        self.assertNotIn("synthetic-private-value", feedback)

    def test_real_agent_tool_loop_redacts_source_in_both_passes(self):
        fixture = self
        calls = []

        class Message:
            def __init__(self, name, arguments):
                if name == "finish_analysis":
                    arguments = model_findings(arguments)
                self.tool_calls = [SimpleNamespace(id="fixture", function=SimpleNamespace(name=name, arguments=json.dumps(arguments)))]

            def model_dump(self, **kwargs):
                function = self.tool_calls[0].function
                return {"role": "assistant", "tool_calls": [{"id": "fixture", "type": "function",
                    "function": {"name": function.name, "arguments": function.arguments}}]}

        class Client:
            def __init__(self):
                self.chat = SimpleNamespace(completions=self)
                self.count = 0

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def create(self, **kwargs):
                self.count += 1
                planning = any(tool["function"]["name"] == "finish_plan" for tool in kwargs["tools"])
                calls.append(planning)
                if not planning:
                    fixture.assertIs(kwargs["tools"][-1]["function"]["strict"], True)
                    fixture.assertIs(kwargs["parallel_tool_calls"], False)
                if self.count == 1:
                    message = Message("read_file", {"repository_id": fixture.repository, "path": "app.py"})
                else:
                    context = json.dumps(kwargs["messages"])
                    fixture.assertNotIn("synthetic-source-password-624198", context)
                    fixture.assertIn("[REDACTED_SECRET]", context)
                    message = Message("finish_plan" if planning else "finish_analysis", fixture.plan if planning else fixture.findings)
                return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=SimpleNamespace(total_tokens=100))

        settings = SimpleNamespace(model="fixture", timeout=30, max_calls=3, token_limit=2000, client=Client)
        project = self.controller.projects.update(self.project["project_id"], "audit", 1, {"state": "analyzing"})
        self.controller._analyze_project("audit", project, settings)
        saved = self.controller.projects.get(project["project_id"], "audit")
        self.assertEqual(saved["state"], "analyzed", saved.get("error"))
        self.assertEqual(calls, [False, False])

    def test_oversized_tool_batch_recovers_in_both_passes(self):
        from platform.setup_agent import RepositoryTools

        fixture = self

        def response(name, arguments, count=1):
            message = ChatCompletionMessage(role="assistant", tool_calls=[
                {"id": f"fixture-{index}", "type": "function",
                 "function": {"name": name, "arguments": json.dumps(arguments)}}
                for index in range(count)])
            return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=SimpleNamespace(total_tokens=100))

        class Client:
            def __init__(self):
                self.chat = SimpleNamespace(completions=self)
                self.count = 0

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def create(self, **kwargs):
                self.count += 1
                planning = any(tool["function"]["name"] == "finish_plan" for tool in kwargs["tools"])
                if self.count == 1:
                    return response("read_file", {"repository_id": fixture.repository, "path": "app.py"}, 9)
                if self.count == 2:
                    feedback = kwargs["messages"][-9:]
                    fixture.assertEqual([item["tool_call_id"] for item in feedback],
                                        [f"fixture-{index}" for index in range(9)])
                    for item in feedback:
                        fixture.assertEqual(item["role"], "tool")
                        fixture.assertIn("at most 8", json.loads(item["content"])["error"])
                    return response("read_file", {"repository_id": fixture.repository, "path": "app.py"}, 8)
                context = json.dumps(kwargs["messages"])
                fixture.assertNotIn("synthetic-source-password-624198", context)
                fixture.assertIn("[REDACTED_SECRET]", context)
                return response("finish_plan" if planning else "finish_analysis",
                                fixture.plan if planning else fixture.findings)

        settings = SimpleNamespace(model="fixture", timeout=30, max_calls=3, token_limit=2000, client=Client)
        project = self.controller.projects.update(self.project["project_id"], "audit", 1, {"state": "analyzing"})
        with patch.object(RepositoryTools, "call", autospec=True, side_effect=RepositoryTools.call) as source_tools:
            self.controller._analyze_project("audit", project, settings)
        saved = self.controller.projects.get(self.project["project_id"], "audit")
        self.assertEqual(saved["state"], "analyzed", saved.get("error"))
        self.assertEqual(source_tools.call_count, 1)
        self.assertEqual(saved["analysis"]["model_usage"]["steps"], 3)
        self.assertEqual(saved["analysis"]["model_usage"]["total_tokens"], 300)

    def test_oversized_tool_recovery_still_enforces_budgets(self):
        from platform.setup_agent import AgentSettings, RepositoryTools, analyze

        message = ChatCompletionMessage(role="assistant", tool_calls=[
            {"id": f"fixture-{index}", "type": "function", "function": {"name": "list_files",
             "arguments": json.dumps({"repository_id": self.repository})}} for index in range(9)])
        response = SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=SimpleNamespace(total_tokens=100))
        for max_calls, token_limit, error in ((2, 1000, "step limit"), (5, 150, "model-token budget")):
            with self.subTest(error=error), patch.object(AgentSettings, "client") as factory, \
                    patch.object(RepositoryTools, "call") as source_tools:
                client = factory.return_value.__enter__.return_value
                client.chat.completions.create.return_value = response
                settings = AgentSettings("openai_compatible", "https://model.invalid/v1", "fixture", "fixture-key", "",
                                         max_calls=max_calls, token_limit=token_limit)
                with self.assertRaisesRegex(RunnerError, error):
                    analyze(self.repositories, settings=settings)
                self.assertEqual(client.chat.completions.create.call_count, 2)
                source_tools.assert_not_called()

    def test_unstructured_reply_recovers_with_required_tools_in_both_passes(self):
        fixture = self
        requests = []

        class Client:
            def __init__(self):
                self.chat = SimpleNamespace(completions=self)
                self.count = 0

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def create(self, **kwargs):
                self.count += 1
                requests.append(kwargs)
                planning = any(tool["function"]["name"] == "finish_plan" for tool in kwargs["tools"])
                final_name = "finish_plan" if planning else "finish_analysis"
                if self.count == 1:
                    message = ChatCompletionMessage(role="assistant", content="The findings are ready.")
                    reason = "stop"
                else:
                    fixture.assertIn(final_name, kwargs["messages"][-1]["content"])
                    message = ChatCompletionMessage(role="assistant", tool_calls=[{
                        "id": "fixture", "type": "function", "function": {"name": final_name,
                        "arguments": json.dumps(fixture.plan if planning else fixture.findings)}}])
                    reason = "tool_calls"
                return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason=reason)],
                                       usage=SimpleNamespace(total_tokens=100))

        settings = SimpleNamespace(model="fixture", timeout=30, max_calls=3, token_limit=2000, client=Client)
        project = self.controller.projects.update(self.project["project_id"], "audit", 1, {"state": "analyzing"})
        self.controller._analyze_project("audit", project, settings)
        saved = self.controller.projects.get(self.project["project_id"], "audit")
        self.assertEqual(saved["state"], "analyzed", saved.get("error"))
        self.assertEqual(len(requests), 2)
        self.assertTrue(all(request.get("tool_choice") == "required" for request in requests))
        self.assertEqual(saved["analysis"]["model_usage"]["steps"], 2)
        self.assertEqual(saved["analysis"]["model_usage"]["total_tokens"], 200)

    def test_unstructured_recovery_still_enforces_retry_and_usage_budgets(self):
        from platform.setup_agent import AgentSettings, RepositoryTools, analyze

        message = ChatCompletionMessage(role="assistant", content=json.dumps(self.findings))
        response = SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="stop")],
                                   usage=SimpleNamespace(total_tokens=100))
        cases = ((2, 1000, 2, "step limit"), (5, 150, 2, "model-token budget"),
                 (5, 1000, 3, "repeatedly returned no tool calls"))
        for max_calls, token_limit, expected_calls, error in cases:
            with self.subTest(error=error), patch.object(AgentSettings, "client") as factory, \
                    patch.object(RepositoryTools, "call") as source_tools:
                client = factory.return_value.__enter__.return_value
                client.chat.completions.create.return_value = response
                settings = AgentSettings("openai_compatible", "https://model.invalid/v1", "fixture", "fixture-key", "",
                                         max_calls=max_calls, token_limit=token_limit)
                with self.assertRaisesRegex(RunnerError, error):
                    analyze(self.repositories, settings=settings)
                self.assertEqual(client.chat.completions.create.call_count, expected_calls)
                source_tools.assert_not_called()

    def test_rate_limit_retries_same_step_without_repeating_source_reads(self):
        from platform.setup_agent import AgentSettings, RepositoryTools, analyze

        def response(name, arguments):
            message = ChatCompletionMessage(role="assistant", tool_calls=[{
                "id": "fixture", "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}])
            return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="tool_calls")],
                                   usage=SimpleNamespace(total_tokens=100))

        error = RateLimitError("Synthetic throttle", response=httpx.Response(429,
            headers={"retry-after-ms": "250", "x-ratelimit-limit-tokens": "20000",
                     "x-ratelimit-remaining-tokens": "0", "x-ratelimit-limit-requests": "60",
                     "x-ratelimit-remaining-requests": "synthetic-private-header", "authorization": "synthetic-private-header"},
            request=httpx.Request("POST", "https://model.invalid/v1/chat/completions")), body=None)
        cancelled = threading.Event()
        progress = []
        with patch.object(AgentSettings, "client") as factory, \
                patch.object(cancelled, "wait", return_value=False) as wait, \
                patch.object(RepositoryTools, "call", autospec=True, side_effect=RepositoryTools.call) as source_tools:
            client = factory.return_value.__enter__.return_value
            client.chat.completions.create.side_effect = [
                response("read_file", {"repository_id": self.repository, "path": "app.py"}),
                error, response("finish_analysis", model_findings(self.findings))]
            settings = AgentSettings("openai_compatible", "https://model.invalid/v1", "fixture", "fixture-key", "")
            result = analyze(self.repositories, cancelled, progress.append, settings)
        self.assertEqual(client.chat.completions.create.call_count, 3)
        self.assertEqual(source_tools.call_count, 1)
        wait.assert_called_once_with(0.25)
        self.assertEqual(result["model_usage"]["steps"], 2)
        self.assertEqual(result["model_usage"]["total_tokens"], 200)
        self.assertTrue(any("429" in message and "retry" in message.lower() for message in progress))
        throttled = next(message for message in progress if "429" in message)
        self.assertIn("model request 2/96", throttled)
        self.assertIn("1 source calls", throttled)
        self.assertIn("100 reported tokens", throttled)
        self.assertIn("TPM limit=20000", throttled)
        self.assertIn("tokens remaining=0", throttled)
        self.assertIn("RPM limit=60", throttled)
        self.assertNotIn("synthetic-private-header", " ".join(progress))
        self.assertIs(client.chat.completions.create.call_args_list[1].kwargs["messages"],
                      client.chat.completions.create.call_args_list[2].kwargs["messages"])

    def test_checkpoint_releases_raw_history_and_allows_identical_rereads(self):
        from platform.setup_agent import AgentSettings, RepositoryTools, analyze

        repositories = copy.deepcopy(self.repositories)
        repositories[self.repository]["detail.txt"] = ("unneeded fixture detail " * 100).encode()
        checkpoint = {"repositories": [{"repository_id": self.repository,
                       "notes": "Retain the app setup and exact configuration names from its evidence.",
                       "evidence": [{"path": "app.py", "line": 1}]}], "unresolved": ""}
        sequence = [("read_file", {"repository_id": self.repository, "path": "detail.txt"}),
                    ("save_setup_progress", {"repositories": json.dumps(checkpoint["repositories"])}),
                    ("read_file", {"repository_id": self.repository, "path": "detail.txt"}),
                    ("save_setup_progress", checkpoint),
                    ("finish_analysis", model_findings(self.findings))]
        requests = []

        def create(**kwargs):
            requests.append(copy.deepcopy(kwargs))
            name, arguments = sequence[len(requests) - 1]
            message = ChatCompletionMessage(role="assistant", tool_calls=[{
                "id": f"fixture-{len(requests)}", "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)}}])
            return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="tool_calls")],
                                   usage=SimpleNamespace(total_tokens=100))

        with patch.object(AgentSettings, "client") as factory, \
                patch("platform.agent.loop._CHECKPOINT_SOURCE_BYTES", 2000), \
                patch.object(RepositoryTools, "call", autospec=True, side_effect=RepositoryTools.call) as source_tools:
            factory.return_value.__enter__.return_value.chat.completions.create.side_effect = create
            settings = AgentSettings("openai_compatible", "https://model.invalid/v1", "fixture", "fixture-key", "")
            result = analyze(repositories, settings=settings)
        self.assertEqual(result["model_usage"]["checkpoints"], 2)
        self.assertEqual(source_tools.call_count, 2)
        self.assertEqual(result["model_usage"]["total_tokens"], 500)
        self.assertEqual(requests[1]["tool_choice"], "required")
        self.assertEqual([tool["function"]["name"] for tool in requests[1]["tools"]], ["save_setup_progress", "finish_analysis"])
        self.assertGreater(len(requests[0]["tools"]), 2)
        self.assertIn("remains valid evidence for finish_analysis", requests[2]["messages"][-1]["content"])
        self.assertIn("Unresolved questions were not provided", requests[2]["messages"][-1]["content"])
        self.assertNotIn("unneeded fixture detail", json.dumps(requests[2]["messages"]))
        self.assertIn("checkpoint", requests[2]["messages"][-1]["content"])
        self.assertLess(len(json.dumps(requests[2]["messages"])), len(json.dumps(requests[1]["messages"])))

    def test_checkpoint_invalid_citation_can_be_corrected_using_delivered_examples(self):
        from platform.setup_agent import AgentSettings, analyze

        checkpoint = {"repositories": [{"repository_id": self.repository, "notes": "App setup.",
                       "evidence": [{"path": "app.py", "line": 999}]}], "unresolved": ""}
        requests = []

        def create(**kwargs):
            requests.append(copy.deepcopy(kwargs))
            if len(requests) == 1:
                name, arguments = "save_setup_progress", checkpoint
            elif len(requests) == 2:
                feedback = requests[-1]["messages"][-1]["content"]
                self.assertIn("Not delivered: app.py:999", feedback)
                self.assertIn("app.py:1", feedback)
                corrected = copy.deepcopy(checkpoint)
                corrected["repositories"][0]["evidence"][0]["line"] = 1
                name, arguments = "save_setup_progress", corrected
            else:
                name, arguments = "finish_analysis", model_findings(self.findings)
            message = ChatCompletionMessage(role="assistant", tool_calls=[{
                "id": f"fixture-{len(requests)}", "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)}}])
            return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="tool_calls")],
                                   usage=SimpleNamespace(total_tokens=100))

        with patch.object(AgentSettings, "client") as factory:
            factory.return_value.__enter__.return_value.chat.completions.create.side_effect = create
            settings = AgentSettings("openai_compatible", "https://model.invalid/v1", "fixture", "fixture-key", "")
            result = analyze(self.repositories, settings=settings)
        self.assertEqual(result["model_usage"]["checkpoints"], 1)
        self.assertEqual(result["model_usage"]["source_errors"], 1)

    def test_invalid_result_retries_keep_only_latest_draft(self):
        from platform.setup_agent import AgentSettings, analyze

        count = 0

        def create(**kwargs):
            nonlocal count
            count += 1
            drafts = [call for message in kwargs["messages"] for call in message.get("tool_calls", [])
                      if call["function"]["name"] == "finish_analysis"]
            self.assertEqual(len(drafts), 0 if count == 1 else 1)
            value = model_findings(self.findings)
            if count <= 3:
                value["unexpected"] = f"Rejected draft {count}"
            message = ChatCompletionMessage(role="assistant", tool_calls=[{
                "id": f"fixture-{count}", "type": "function",
                "function": {"name": "finish_analysis", "arguments": json.dumps(value)}}])
            return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="tool_calls")],
                                   usage=SimpleNamespace(total_tokens=100))

        with patch.object(AgentSettings, "client") as factory:
            factory.return_value.__enter__.return_value.chat.completions.create.side_effect = create
            settings = AgentSettings("openai_compatible", "https://model.invalid/v1", "fixture", "fixture-key", "")
            result = analyze(self.repositories, settings=settings)
        self.assertEqual(count, 4)
        self.assertEqual(result["model_usage"]["result_corrections"], 3)

    def test_small_sources_are_available_and_redacted_in_the_first_request(self):
        from platform.setup_agent import AgentSettings, analyze

        observed = []
        def create(**kwargs):
            observed.append(kwargs)
            initial = json.loads(kwargs["messages"][1]["content"])
            self.assertEqual(len(initial["preloaded_sources"]), 1)
            self.assertEqual(initial["preloaded_sources"][0]["path"], "app.py")
            self.assertNotIn("synthetic-source-password-624198", json.dumps(initial))
            self.assertIn("[REDACTED_SECRET]", json.dumps(initial))
            message = ChatCompletionMessage(role="assistant", tool_calls=[{
                "id": "fixture", "type": "function", "function": {"name": "finish_analysis",
                "arguments": json.dumps(model_findings(self.findings))}}])
            return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="tool_calls")],
                                   usage=SimpleNamespace(total_tokens=100))

        with patch.object(AgentSettings, "client") as factory:
            factory.return_value.__enter__.return_value.chat.completions.create.side_effect = create
            settings = AgentSettings("openai_compatible", "https://model.invalid/v1", "fixture", "fixture-key", "")
            result = analyze(self.repositories, settings=settings)
        self.assertEqual(len(observed), 1)
        self.assertEqual(result["model_usage"]["preloaded_files"], 1)
        self.assertEqual(result["model_usage"]["source_calls"], 0)

    def test_terminal_model_responses_are_not_retried(self):
        from platform.setup_agent import AgentSettings, RepositoryTools, analyze

        cases = (("length", None, "output limit"), ("content_filter", None, "declined"),
                 ("stop", "Synthetic refusal", "declined"), (None, None, "no response choices"))
        for reason, refusal, error in cases:
            with self.subTest(error=error, reason=reason), patch.object(AgentSettings, "client") as factory, \
                    patch.object(RepositoryTools, "call") as source_tools:
                message = ChatCompletionMessage(role="assistant", content="Incomplete response", refusal=refusal)
                choices = [SimpleNamespace(message=message, finish_reason=reason)] if reason else []
                client = factory.return_value.__enter__.return_value
                client.chat.completions.create.return_value = SimpleNamespace(choices=choices, usage=None)
                settings = AgentSettings("openai_compatible", "https://model.invalid/v1", "fixture", "fixture-key", "")
                with self.assertRaisesRegex(RunnerError, error):
                    analyze(self.repositories, settings=settings)
                self.assertEqual(client.chat.completions.create.call_count, 1)
                source_tools.assert_not_called()

    def test_planning_has_no_overall_time_limit(self):
        from platform.setup_agent import AgentSettings, analyze

        analysis = validate_analysis(copy.deepcopy(self.findings), self.repositories)
        repository = next(iter(self.repositories))
        expected = {"profile": {}}
        for planning in (None, analysis):
            with self.subTest(planning=planning is not None), patch.object(AgentSettings, "client") as factory, \
                    patch("platform.agent.loop.time.monotonic", return_value=100) as clock, \
                    patch("platform.project_plan.validate_plan", return_value=expected) as validator:
                client = factory.return_value.__enter__.return_value
                settings = AgentSettings("openai_compatible", "https://model.invalid/v1", "fixture", "fixture-key", "",
                                         max_calls=2, timeout=1800)

                def create(**kwargs):
                    self.assertEqual(kwargs["timeout"], 300)
                    if client.chat.completions.create.call_count == 1:
                        clock.return_value += settings.timeout + 1
                        name, arguments = "read_file", {"repository_id": repository, "path": "app.py"}
                    else:
                        self.assertNotIn("error", json.loads(kwargs["messages"][-1]["content"]))
                        name, arguments = "finish_plan", {}
                    message = ChatCompletionMessage(role="assistant", tool_calls=[{
                        "id": f"fixture-{client.chat.completions.create.call_count}", "type": "function",
                        "function": {"name": name, "arguments": json.dumps(arguments)}}])
                    return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="tool_calls")],
                                           usage=None)

                client.chat.completions.create.side_effect = create
                if planning is None:
                    with self.assertRaisesRegex(RunnerError, "time budget"):
                        analyze(self.repositories, settings=settings)
                    self.assertEqual(client.chat.completions.create.call_count, 1)
                    validator.assert_not_called()
                else:
                    self.assertEqual(analyze(self.repositories, settings=settings, planning=planning), expected)
                    self.assertEqual(client.chat.completions.create.call_count, 2)
                    validator.assert_called_once()

    def test_invalid_final_results_stop_early_in_both_passes(self):
        from platform.setup_agent import AgentSettings, analyze

        analysis = validate_analysis(copy.deepcopy(self.findings), self.repositories)
        for planning in (None, analysis):
            final_name = "finish_plan" if planning is not None else "finish_analysis"
            with self.subTest(final_name=final_name), patch.object(AgentSettings, "client") as factory:
                client = factory.return_value.__enter__.return_value
                drafts = iter(range(1, 10))
                client.chat.completions.create.side_effect = lambda **kwargs: SimpleNamespace(
                    choices=[SimpleNamespace(message=ChatCompletionMessage(role="assistant", tool_calls=[{
                        "id": "fixture", "type": "function",
                        "function": {"name": final_name, "arguments": json.dumps({"draft": next(drafts)})}}]),
                        finish_reason="tool_calls")],
                    usage=SimpleNamespace(total_tokens=100))
                settings = AgentSettings("openai_compatible", "https://model.invalid/v1", "fixture", "fixture-key", "",
                                         max_invalid_finalizations=3)
                with self.assertRaisesRegex(RunnerError, "invalid structured results 3 times") as caught:
                    analyze(self.repositories, settings=settings, planning=planning)
                self.assertEqual(client.chat.completions.create.call_count, 3)
                self.assertIn("Last validation failure:", str(caught.exception))
                if planning is None:
                    self.assertIn("Correct these schema constraints:", str(caught.exception))

    def test_valid_final_result_can_follow_two_invalid_submissions(self):
        from platform.setup_agent import AgentSettings, analyze

        def response(arguments):
            message = ChatCompletionMessage(role="assistant", tool_calls=[{
                "id": "fixture", "type": "function", "function": {"name": "finish_analysis",
                "arguments": json.dumps(arguments)}}])
            return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="tool_calls")],
                                   usage=SimpleNamespace(total_tokens=100))

        with patch.object(AgentSettings, "client") as factory:
            client = factory.return_value.__enter__.return_value
            client.chat.completions.create.side_effect = [response({"draft": 1}), response({"draft": 2}), response(model_findings(self.findings))]
            settings = AgentSettings("openai_compatible", "https://model.invalid/v1", "fixture", "fixture-key", "")
            result = analyze(self.repositories, settings=settings)
        self.assertEqual(result["model_usage"]["steps"], 3)
        self.assertEqual(result["model_usage"]["total_tokens"], 300)

    def test_default_settings_allow_correction_after_three_invalid_results(self):
        from platform.setup_agent import AgentSettings, analyze

        def response(arguments):
            message = ChatCompletionMessage(role="assistant", tool_calls=[{
                "id": "fixture", "type": "function", "function": {"name": "finish_analysis",
                "arguments": json.dumps(arguments)}}])
            return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="tool_calls")],
                                   usage=SimpleNamespace(total_tokens=400000))

        with patch.object(AgentSettings, "client") as factory:
            client = factory.return_value.__enter__.return_value
            client.chat.completions.create.side_effect = [response({"draft": index}) for index in range(4)] + [response(model_findings(self.findings))]
            settings = AgentSettings("openai_compatible", "https://model.invalid/v1", "fixture", "fixture-key", "")
            result = analyze(self.repositories, settings=settings)
        self.assertEqual(result["model_usage"]["steps"], 5)
        self.assertEqual(result["model_usage"]["total_tokens"], 2000000)
        self.assertNotIn("max_completion_tokens", client.chat.completions.create.call_args.kwargs)


class SetupPolicyTests(unittest.TestCase):
    def profile(self, argv):
        data = manual_profile()
        data["applications"][0]["readiness"] = [{"probe": "tcp", "port": 8080}]
        data["applications"][0]["install"] = [{"argv": argv}]
        return ProjectProfile.parse(data)

    def test_explicit_tests_deployments_and_nested_commands_are_rejected(self):
        commands = (["python", "-m", "pytest", "-q"], ["sh", "-c", "echo ready && pytest"],
                    ["env", "MODE=test", "python", "-m", "unittest"], ["dotnet", "test"],
                    ["terraform", "apply"], ["az", "group", "create"],
                    ["uv", "run", "pytest"], ["poetry", "run", "python", "-m", "pytest"],
                    ["coverage", "run", "-m", "pytest"], ["npx", "vitest"],
                    ["python", "-c", "import subprocess; subprocess.run(['pytest'])"])
        for argv in commands:
            with self.subTest(argv=argv), self.assertRaises(RunnerError):
                validate_setup_policy(self.profile(argv), {"app.py": b"print('app')"})

    def test_named_package_script_cannot_hide_a_test_runner(self):
        files = {"app.py": b"pass", "package.json": json.dumps({"scripts": {"build": "vitest run"}}).encode()}
        with self.assertRaises(RunnerError):
            validate_setup_policy(self.profile(["npm", "run", "build"]), files)

    def test_dependency_install_and_typed_readiness_are_allowed(self):
        validate_setup_policy(self.profile(["python", "-m", "pip", "install", "pytest"]), {"app.py": b"print('app')"})
        validate_setup_policy(self.profile(["gradle", "build", "-x", "test"]), {"app.py": b"print('app')"})
        validate_setup_policy(self.profile(["mvn", "package", "-DskipTests"]), {"app.py": b"print('app')"})
        data = manual_profile()
        with self.assertRaises(RunnerError):
            validate_setup_policy(ProjectProfile.parse(data), {"app.py": b"print('app')"})


if __name__ == "__main__":
    unittest.main()
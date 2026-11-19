import copy
import json
import tempfile
import unittest
import io
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from platform.discovery import inspect_project, source_digest, source_files
from platform.profile import ProfileError, ProjectProfile


def reference_profile() -> dict:
    return {
        "schema_version": 2,
        "name": "reference",
        "runtimes": {"python": "3.12"},
        "image": "simulator-runtime:local",
        "start": ["python", "service.py"],
        "readiness": [{"argv": ["python", "ready.py"]}],
        "endpoints": [{"name": "web", "container_port": 8000}],
        "protected": ["service.py", "ready.py"],
    }


class ProfileTests(unittest.TestCase):
    def test_manual_profile_rejects_automatic_check_and_fix_configuration(self) -> None:
        profile = ProjectProfile.parse(reference_profile())
        self.assertFalse(hasattr(profile, "check"))
        self.assertEqual(profile.start, ("python", "service.py"))
        for field, value in (("check", {"argv": ["python", "check.py"]}), ("issue", "failure"),
                             ("clue", "failure"), ("editable", ["service.py"]), ("clue_kind", "test_name")):
            with self.subTest(field=field), self.assertRaises(ProfileError):
                ProjectProfile.parse(reference_profile() | {field: value})

    def test_language_independent_and_stable_approval(self) -> None:
        data = reference_profile()
        data["runtimes"] = {"custom-language": "1.2", "another-language": "3.0"}
        profile = ProjectProfile.parse(data)
        self.assertEqual(profile.digest, ProjectProfile.parse(dict(reversed(list(data.items())))).digest)
        changed = copy.deepcopy(data)
        changed["endpoints"][0]["container_port"] = 8080
        self.assertNotEqual(profile.digest, ProjectProfile.parse(changed).digest)
        self.assertFalse(profile.install_network)

    def test_unsafe_or_incomplete_profiles_fail_closed(self) -> None:
        for changes in (
            {"volumes": ["/:/host"]}, {"application_dir": "../outside"},
            {"application_dir": "C:\\outside"}, {"image": "python:latest"},
            {"image": "python:3.12\nRUN bad"}, {"user": "0:0"},
            {"runtimes": {"python": ">=3.12"}}, {"editable": ["../outside"]},
            {"protected": []}, {"install_network": "true"},
            {"start": "python service.py"}, {"limits": {"cpus": True}},
            {"limits": {"memory_mb": -1}}, {"schema_version": True}, {"schema_version": 1},
            {"readiness": []}, {"endpoints": []}, {"limits": {"session_seconds": 9}},
            {"limits": {"session_seconds": 28801}}, {"limits": {"session_seconds": 12.5}},
        ):
            with self.subTest(changes=changes), self.assertRaises(ProfileError):
                ProjectProfile.parse(reference_profile() | changes)

    def test_services_require_readiness_and_unique_names(self) -> None:
        service = {"name": "database", "image": "example-db:1.0", "readiness": {"argv": ["healthcheck"]}}
        profile = ProjectProfile.parse(reference_profile() | {"services": [service]})
        self.assertEqual(profile.total_memory_mb, 832)
        self.assertEqual(profile.total_cpus, 1.75)
        with self.assertRaises(ProfileError):
            ProjectProfile.parse(reference_profile() | {"services": [service, service]})
        with self.assertRaises(ProfileError):
            ProjectProfile.parse(reference_profile() | {"services": [{"name": "database", "image": "example-db:1.0"}]})

    def test_endpoints_are_explicit_loopback_only_and_unique(self) -> None:
        profile = ProjectProfile.parse(reference_profile())
        self.assertEqual(profile.endpoints[0].host_port, 0)
        self.assertEqual(profile.session_seconds, 3600)
        endpoint = {"name": "web", "container_port": 8000}
        for changes in ({"host": "0.0.0.0"}, {"host_port": 80}, {"host_port": True},
                        {"container_port": 1.5}, {"protocol": "file"}, {"target": "missing"}):
            with self.subTest(changes=changes), self.assertRaises(ProfileError):
                ProjectProfile.parse(reference_profile() | {"endpoints": [endpoint | changes]})
        with self.assertRaises(ProfileError):
            ProjectProfile.parse(reference_profile() | {"endpoints": [endpoint, endpoint]})


class DiscoveryTests(unittest.TestCase):
    def test_monorepo_discovery_is_read_only_and_leaves_unknowns(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "api").mkdir()
            (root / "web").mkdir()
            (root / "api" / "pyproject.toml").write_text('[project]\nrequires-python = ">=3.11"\n', encoding="utf-8")
            (root / "web" / "package.json").write_text(json.dumps({"engines": {"node": "22.1.0"}, "scripts": {"test": "run-check", "start": "node server.js"}, "dependencies": {"redis": "1"}}), encoding="utf-8")
            (root / ".env").write_text("SECRET=never-copy", encoding="utf-8")
            before = source_digest(source_files(root))
            result = inspect_project(root)
            self.assertEqual(result["status"], "needs_review")
            self.assertEqual(len(result["applications"]), 2)
            api, web = result["applications"]
            self.assertIsNone(api["profile"]["runtimes"]["python"])
            self.assertEqual(web["profile"]["image"], "node:22.1.0")
            self.assertNotIn("check", web["profile"])
            self.assertEqual(web["profile"]["start"], ["npm", "start"])
            self.assertEqual(web["service_hints"][0]["service"], "redis")
            self.assertEqual(web["profile"]["services"], [])
            self.assertNotIn("editable", web["profile"])
            self.assertNotIn("clue_kind", web["profile"])
            self.assertNotIn(".env", source_files(root))
            self.assertEqual(before, source_digest(source_files(root)))

    def test_unknown_language_is_not_claimed_supported(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "program.unusual").write_text("some source", encoding="utf-8")
            self.assertEqual(inspect_project(root)["status"], "needs_information")


class ProfileCliTests(unittest.TestCase):
    def test_validation_does_not_make_http_calls_or_start_docker(self) -> None:
        from platform.cli import main
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "profile.json"
            path.write_text(json.dumps(reference_profile()), encoding="utf-8")
            output = io.StringIO()
            with patch("urllib.request.urlopen") as network, patch("platform.environment.subprocess.Popen") as docker, redirect_stdout(output):
                self.assertEqual(main(["validate-profile", "--profile", str(path)]), 0)
                network.assert_not_called()
                docker.assert_not_called()
            self.assertEqual(json.loads(output.getvalue())["status"], "valid_profile")

    def test_create_session_accepts_a_source_without_issue_clue_or_check(self) -> None:
        from platform.cli import main
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            profile = root / "profile.json"
            profile.write_text(json.dumps(reference_profile()), encoding="utf-8")
            arguments = ["create-session", "--source", str(root), "--profile", str(profile), "--approval", "approved"]
            for state, expected in (("ready", 0), ("starting", 0), ("setup_failure", 2)):
                with self.subTest(state=state), patch("platform.cli.SessionStore") as store, patch("platform.cli.launch_session", return_value={"state": state}), redirect_stdout(io.StringIO()):
                    self.assertEqual(main(arguments), expected)
                    store.return_value.create.assert_called_once()

    def test_automatic_commands_and_flags_are_removed(self) -> None:
        from contextlib import redirect_stderr
        from platform.cli import main
        arguments = ["create-session", "--source", ".", "--profile", "profile.json", "--approval", "approved"]
        for extra in (["--use-model"], ["--diff", "change.diff"], ["--issue", "issue.txt"], ["--clue", "failure"], ["--check", "python check.py"]):
            with self.subTest(extra=extra), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as failure:
                main(arguments + extra)
            self.assertEqual(failure.exception.code, 2)
        for command in ("run", "run-project", "verify-reference", "submit-job", "work-jobs", "test"):
            with self.subTest(command=command), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                main([command])


if __name__ == "__main__":
    unittest.main()
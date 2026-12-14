import copy
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from platform import ROOT
from platform.cli import main
from platform.discovery import inspect_project, source_digest, source_files
from platform.profile import ProfileError, ProjectProfile


def manual_profile() -> dict:
    return {
        "schema_version": 3, "name": "manual-example",
        "applications": [{
            "name": "web", "runtimes": {"python": "3.12"}, "image": "python:3.12-slim",
            "start": ["python", "app.py"], "readiness": [{"argv": ["python", "-c", "print('ready')"]}],
            "ports": [{"name": "web", "container_port": 8080}],
        }],
        "services": [], "protected": ["app.py"],
        "review": {"dependencies_confirmed": True, "data_confirmed": True, "limitations": []},
    }


class ProfileTests(unittest.TestCase):
    def test_environment_entries_remain_schema_compatible_without_count_cap(self) -> None:
        from jsonschema import Draft202012Validator
        from platform.profile import MAX_ENVIRONMENT_ENTRIES
        from platform.stages.plan.schema import COMPONENT_PROPERTIES

        profile = manual_profile()
        environment = {f"SETTING_{index}": "value" for index in range(MAX_ENVIRONMENT_ENTRIES)}
        profile["applications"][0]["environment"] = environment
        self.assertEqual(len(ProjectProfile.parse(profile).applications[0].environment), MAX_ENVIRONMENT_ENTRIES)
        validator = Draft202012Validator(COMPONENT_PROPERTIES["environment"])
        self.assertTrue(validator.is_valid(environment))
        environment["EXTRA"] = "value"
        self.assertTrue(validator.is_valid(environment))
        profile["applications"][0]["environment"] = environment
        self.assertEqual(len(ProjectProfile.parse(profile).applications[0].environment), MAX_ENVIRONMENT_ENTRIES + 1)

    def test_http_readiness_probe_is_a_platform_get_not_a_command(self) -> None:
        profile = manual_profile()
        profile["applications"][0]["readiness"] = [{"probe": "http", "port": 8080, "path": "/health", "status": [200, 204], "timeout": 60}]
        probe = ProjectProfile.parse(profile).applications[0].readiness[0]
        self.assertEqual((probe.probe, probe.port, probe.path, probe.status), ("http", 8080, "/health", (200, 204)))
        self.assertTrue(probe.accepts(204))
        self.assertFalse(probe.accepts(500))
        self.assertTrue(ProjectProfile.parse(manual_profile() | {"applications": [profile["applications"][0] | {"readiness": [{"probe": "http", "port": 8080, "path": "/"}]}]}).applications[0].readiness[0].accepts(404))
        for bad in ({"probe": "http"}, {"probe": "http", "port": 8080, "path": "health"},
                    {"probe": "tcp", "port": 8080, "path": "/"}, {"probe": "http", "port": 8080, "path": "/", "status": [99]}):
            with self.subTest(bad=bad), self.assertRaises(ProfileError):
                ProjectProfile.parse(manual_profile() | {"applications": [profile["applications"][0] | {"readiness": [bad]}]})

    def test_a_dockerfile_build_replaces_the_image_and_may_use_its_own_start(self) -> None:
        profile = manual_profile()
        application = profile["applications"][0]
        del application["image"]
        del application["start"]
        application["build_image"] = {"dockerfile": "Dockerfile", "context": ".", "target": "runtime", "args": {"APP_ENV": "sandbox"}}
        application["install_network"] = True
        parsed = ProjectProfile.parse(profile).applications[0]
        self.assertEqual(parsed.image, "")
        self.assertEqual(parsed.start, ())
        self.assertEqual(parsed.build_image.dockerfile, "Dockerfile")
        self.assertEqual(parsed.build_image.args, {"APP_ENV": "sandbox"})
        for changes in ({"image": "python:3.12-slim"}, {"install_network": False},
                        {"build_image": {"dockerfile": "../Dockerfile", "context": "."}},
                        {"build_image": {"dockerfile": "Dockerfile", "context": ".", "args": {"HTTP_PROXY": "x"}}}):
            with self.subTest(changes=changes), self.assertRaises(ProfileError):
                ProjectProfile.parse(manual_profile() | {"applications": [application | changes]})
        no_image = manual_profile()
        del no_image["applications"][0]["image"]
        with self.assertRaises(ProfileError):
            ProjectProfile.parse(no_image)

    def test_configuration_overlays_are_redacted_and_must_target_an_application(self) -> None:
        profile = manual_profile()
        profile["config_overlays"] = [{"target": "web", "path": "appsettings.json", "key": "Storage:Key", "value": "synthetic-private-overlay", "sensitive": True},
                                      {"target": "web", "path": "app.properties", "key": "endpoint", "value": "http://example.test"}]
        parsed = ProjectProfile.parse(profile)
        self.assertIn("synthetic-private-overlay", parsed.secret_values)
        self.assertNotIn("http://example.test", parsed.secret_values)
        self.assertEqual(parsed.overlay_paths("web"), ["appsettings.json", "app.properties"])
        self.assertEqual({item["value"] for item in parsed.public_data["config_overlays"]}, {"[redacted]"})
        profile["config_overlays"][0]["target"] = "worker"
        with self.assertRaises(ProfileError):
            ProjectProfile.parse(profile)

    def test_manual_profile_has_no_application_test_or_verdict_contract(self) -> None:
        profile = ProjectProfile.parse(manual_profile())
        self.assertFalse(hasattr(profile, "check"))
        self.assertEqual(profile.startup_order, ("web",))
        self.assertEqual(profile.total_memory_mb, 576)
        self.assertEqual(profile.digest, ProjectProfile.parse(dict(reversed(list(manual_profile().items())))).digest)

    def test_a_program_that_does_not_listen_can_stay_up_without_a_port(self) -> None:
        profile = manual_profile()
        profile["applications"][0]["start"] = ["sleep", "infinity"]
        profile["applications"][0]["readiness"] = [{"probe": "process", "timeout": 30}]
        profile["applications"][0]["ports"] = []
        parsed = ProjectProfile.parse(profile)
        self.assertEqual(parsed.applications[0].ports, ())
        self.assertEqual(parsed.applications[0].readiness[0].probe, "process")

    def test_legacy_automatic_fields_and_versions_are_rejected(self) -> None:
        for changes in ({"schema_version": 1}, {"schema_version": 2}, {"mode": "automated"},
                        {"check": {"argv": ["python", "check.py"]}}, {"clue": "failure"}, {"editable": ["app.py"]}):
            with self.subTest(changes=changes), self.assertRaises(ProfileError):
                ProjectProfile.parse(manual_profile() | changes)
        data = manual_profile()
        data["applications"][0]["check"] = {"argv": ["python", "check.py"]}
        with self.assertRaises(ProfileError):
            ProjectProfile.parse(data)

    def test_incomplete_or_unsafe_configuration_is_rejected(self) -> None:
        for changes in ({"start": []}, {"readiness": []}, {"image": "python:latest"}, {"user": "0:0"},
                        {"ports": [{"name": "web", "container_port": True}]},
                        {"ports": [{"name": "web", "container_port": 8080, "host": "0.0.0.0"}]},
                        {"application_dir": "../other"}, {"runtimes": {"python": ">=3.12"}},
                        {"install_network": "true"}, {"volumes": ["/:/host"]}):
            data = manual_profile()
            data["applications"][0].update(changes)
            with self.subTest(changes=changes), self.assertRaises(ProfileError):
                ProjectProfile.parse(data)
        for changes in ({"protected": []}, {"review": {"dependencies_confirmed": False, "data_confirmed": True}},
                        {"limits": {"timeout": 0}}):
            with self.subTest(changes=changes), self.assertRaises(ProfileError):
                ProjectProfile.parse(manual_profile() | changes)

    def test_multicomponent_order_fidelity_and_resource_totals(self) -> None:
        data = manual_profile()
        data["services"] = [{"name": "database", "image": "database:1.0", "readiness": {"argv": ["ready"]},
                             "fidelity": "emulated"}]
        data["applications"][0]["depends_on"] = ["database"]
        second = copy.deepcopy(data["applications"][0])
        second.update(name="worker", ports=[], depends_on=["web"])
        data["applications"].append(second)
        profile = ProjectProfile.parse(data)
        self.assertEqual(profile.startup_order, ("database", "web", "worker"))
        self.assertEqual(profile.total_memory_mb, 1344)
        self.assertEqual(profile.total_cpus, 2.75)
        data["applications"][0]["depends_on"] = ["worker"]
        with self.assertRaises(ProfileError):
            ProjectProfile.parse(data)

    def test_service_requires_explicit_fidelity_and_unknown_dependencies_fail(self) -> None:
        data = manual_profile()
        data["services"] = [{"name": "db", "image": "db:1", "readiness": {"argv": ["ready"]}}]
        with self.assertRaises(ProfileError):
            ProjectProfile.parse(data)
        data = manual_profile()
        data["applications"][0]["depends_on"] = ["missing"]
        with self.assertRaises(ProfileError):
            ProjectProfile.parse(data)


class DiscoveryTests(unittest.TestCase):
    def test_intake_inventory_does_not_generate_setup_suggestions(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "api").mkdir()
            (root / "web").mkdir()
            (root / "api" / "pyproject.toml").write_text('[project]\nrequires-python = ">=3.11"\n')
            (root / "web" / "package.json").write_text(json.dumps({
                "engines": {"node": "22.1.0"}, "scripts": {"test": "test-command", "start": "node app.js"},
                "dependencies": {"redis": "1"},
            }))
            (root / ".env").write_text("SECRET=not-for-sandbox")
            before = source_digest(source_files(root))
            result = inspect_project(root)
            self.assertEqual(result["status"], "awaiting_analysis")
            self.assertEqual(result["files_inspected"], 2)
            self.assertEqual({item["path"] for item in result["files"]}, {"api/pyproject.toml", "web/package.json"})
            self.assertNotIn("applications", result)
            self.assertNotIn("draft_profile", result)
            self.assertNotIn("service_hints", result)
            self.assertNotIn('"check"', json.dumps(result))
            self.assertEqual(source_digest(source_files(root)), before)
            self.assertNotIn(".env", source_files(root))

    def test_unknown_files_are_inventoried_without_guessing_support(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "unknown.xyz").write_text("unknown")
            self.assertEqual(inspect_project(root)["status"], "awaiting_analysis")


class ManualCliTests(unittest.TestCase):
    def test_removed_automatic_commands_are_not_available(self) -> None:
        for command in ("run", "verify-reference", "run-project", "submit-job", "work-jobs", "job-status", "cancel-job", "recover-job", "cleanup"):
            with self.subTest(command=command), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as failure:
                main([command])
            self.assertEqual(failure.exception.code, 2)

    def test_check_on_start_option_is_removed(self) -> None:
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            main(["start-session", "--source", ".", "--profile", "profile.json", "--approval", "digest", "--check-on-start"])

    def test_real_example_validates_without_docker_or_model_access(self) -> None:
        with patch("platform.environment.subprocess.Popen") as docker, patch("urllib.request.urlopen") as network, redirect_stdout(io.StringIO()) as output:
            code = main(["validate-profile", "--profile", str(ROOT / "examples" / "manual_web" / "profile.json"),
                         "--source", str(ROOT / "examples" / "manual_web")])
        self.assertEqual(code, 0)
        self.assertIn("approval", json.loads(output.getvalue()))
        docker.assert_not_called()
        network.assert_not_called()


if __name__ == "__main__":
    unittest.main()

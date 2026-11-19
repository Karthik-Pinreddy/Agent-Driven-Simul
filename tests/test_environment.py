import io
import json
import os
import tarfile
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.request import urlopen

from platform.environment import DockerEnvironment, ExecResult, ExecutionFailure, protected_files, source_archive
from platform.discovery import source_files
from platform.profile import ProjectProfile
from tests.test_profiles import reference_profile


class EnvironmentTests(unittest.TestCase):
    def test_docker_commands_hide_windows_console_and_preserve_output(self) -> None:
        for system_name, expected_flags in (("nt", 0x08000000), ("posix", 0)):
            with self.subTest(system=system_name), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                environment = DockerEnvironment(ProjectProfile.parse(reference_profile()), root)
                with (
                    patch("platform.environment.os") as system,
                    patch("platform.environment.subprocess.CREATE_NO_WINDOW", 0x08000000, create=True),
                    patch("platform.environment.subprocess.Popen") as popen,
                ):
                    system.name = system_name
                    process = popen.return_value
                    process.stdout = io.BytesIO(b"Docker output\n")
                    process.stdin = None
                    process.returncode = 0
                    process.poll.return_value = 0
                    result = environment.run(["info"], "info")
                    popen.assert_called_once()
                    self.assertEqual(popen.call_args.args[0], ["docker", "info"])
                    self.assertEqual(popen.call_args.kwargs["creationflags"], expected_flags)
                self.assertEqual(result, ExecResult(0, "Docker output\n"))
                self.assertEqual([path.read_text(encoding="utf-8") for path in root.glob("*.log")], ["Docker output\n"])

    def test_cleanup_commands_hide_windows_console_and_preserve_errors(self) -> None:
        for system_name, expected_flags in (("nt", 0x08000000), ("posix", 0)):
            for exit_code in (0, 1):
                with self.subTest(system=system_name, exit_code=exit_code), tempfile.TemporaryDirectory() as directory:
                    environment = DockerEnvironment(ProjectProfile.parse(reference_profile()), Path(directory))
                    with (
                        patch("platform.environment.os") as system,
                        patch("platform.environment.subprocess.CREATE_NO_WINDOW", 0x08000000, create=True),
                        patch("platform.environment.subprocess.run") as run,
                    ):
                        system.name = system_name
                        run.return_value.returncode = exit_code
                        run.return_value.stderr = b"Removal failed"
                        self.assertEqual(environment._cleanup_command(["rm", "container"]), exit_code == 0)
                        run.assert_called_once()
                        self.assertEqual(run.call_args.args[0], ["docker", "rm", "container"])
                        self.assertEqual(run.call_args.kwargs["creationflags"], expected_flags)
                    self.assertEqual(environment.cleanup_errors, [] if exit_code == 0 else ["Removal failed"])

    def test_patch_application_is_not_available(self) -> None:
        self.assertFalse(hasattr(DockerEnvironment, "apply"))
        self.assertFalse(hasattr(DockerEnvironment, "phase"))

    def test_setup_failure_collects_diagnostics_before_removal(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            environment = DockerEnvironment(ProjectProfile.parse(reference_profile()), Path(directory))
            with patch.object(environment, "network", return_value="network"), patch.object(environment, "application", return_value="application"), patch.object(environment, "assert_integrity", side_effect=ExecutionFailure("integrity_failure", "changed")), patch.object(environment, "collect_diagnostics") as collect, patch.object(environment, "remove_containers") as remove, patch.object(environment, "remove_network"):
                with self.assertRaises(ExecutionFailure):
                    environment.start_runtime("session", "image", ["service.py"], "hash")
                collect.assert_called_once_with({"application"}, "session")
                remove.assert_called_once_with({"application"})

    def test_readiness_retries_and_integrity_detects_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            environment = DockerEnvironment(ProjectProfile.parse(reference_profile()), Path(directory))
            with patch.object(environment, "execute", side_effect=[ExecResult(1, "starting"), ExecResult(0, "ready")]) as execute:
                environment.wait_ready("container", environment.profile.readiness[0], "ready")
                self.assertEqual(execute.call_count, 2)
            with patch.object(environment, "fingerprint", return_value="changed"):
                with self.assertRaises(ExecutionFailure):
                    environment.assert_integrity("container", ["check.py"], "original")

    def test_source_archive_uses_fixed_owner_and_no_host_mount(self) -> None:
        content = source_archive({"api/service.py": b"hello"}, "10001:10001")
        with tarfile.open(fileobj=io.BytesIO(content)) as archive:
            self.assertEqual(archive.getmember("source/api/service.py").uid, 10001)
            self.assertEqual(archive.extractfile("source/api/service.py").read(), b"hello")
        with tempfile.TemporaryDirectory() as directory:
            environment = DockerEnvironment(ProjectProfile.parse(reference_profile()), Path(directory))
            with patch.object(environment, "run", return_value=ExecResult(0, "ok")) as run:
                environment.application("sha256:" + "a" * 64, "private-network")
                args = run.call_args.args[0]
                self.assertIn("--cap-drop", args)
                self.assertIn("no-new-privileges:true", args)
                self.assertNotIn("--volume", args)
                self.assertNotIn("--privileged", args)
                self.assertNotIn("--publish", args)
            with patch.object(environment, "run", side_effect=[ExecResult(0, '[null,["service"]]'), ExecResult(0, "ok")]) as run:
                environment.start("example:1", "access-network", "access", user="10001:10001", memory_mb=64, cpus=0.25, environment={}, publish=True)
                args = run.call_args.args[0]
                self.assertIn("127.0.0.1::18080/tcp", args)
                self.assertNotIn("infinity", args)

    def test_startup_and_configuration_files_are_protected(self) -> None:
        files = {"service.py": b"source", "ready.py": b"readiness"}
        profile = ProjectProfile.parse(reference_profile())
        self.assertEqual(protected_files(files, profile), ["ready.py", "service.py"])
        with self.assertRaises(ExecutionFailure):
            protected_files({"unrelated.txt": b"source"}, profile)

    def test_ready_runtime_is_not_removed_or_tested(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            environment = DockerEnvironment(ProjectProfile.parse(reference_profile()), Path(directory))
            with patch.object(environment, "network", return_value="network"), patch.object(environment, "application", return_value="application"), patch.object(environment, "access", return_value="access"), patch.object(environment, "assert_integrity"), patch.object(environment, "run", return_value=ExecResult(0, "")), patch.object(environment, "wait_ready"), patch.object(environment, "check_health"), patch.object(environment, "endpoints", return_value=[{"url": "http://127.0.0.1:12345"}]), patch.object(environment, "remove_containers") as remove:
                result = environment.start_runtime("session", "image", ["service.py"], "hash")
                self.assertEqual(result["endpoints"][0]["url"], "http://127.0.0.1:12345")
                remove.assert_not_called()

    def test_endpoint_inspection_rejects_non_loopback_bindings(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            environment = DockerEnvironment(ProjectProfile.parse(reference_profile()), Path(directory))
            environment.roles["access"] = "access"
            ports = {"18080/tcp": [{"HostIp": "0.0.0.0", "HostPort": "12345"}]}
            with patch.object(environment, "run", return_value=ExecResult(0, json.dumps(ports))):
                with self.assertRaises(ExecutionFailure):
                    environment.endpoints()

    def test_services_have_in_container_lifetime_guards(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            environment = DockerEnvironment(ProjectProfile.parse(reference_profile()), Path(directory))
            with patch.object(environment, "run", side_effect=[ExecResult(0, '[null,["service"]]'), ExecResult(0, "container")]) as run:
                environment.start("example:1", "private", "database", user="10001:10001", memory_mb=128, cpus=0.5, environment={})
                args = run.call_args.args[0]
                self.assertIn("session-timer", args)
                self.assertIn("service", args)
                self.assertIn("--entrypoint", args)
                self.assertNotIn("--publish", args)

    def test_fresh_network_and_cleanup_on_setup_failure(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            environment = DockerEnvironment(ProjectProfile.parse(reference_profile()), Path(directory))
            with patch.object(environment, "run", return_value=ExecResult(0, "ok")) as run:
                first = environment.network("baseline")
                second = environment.network("other-simulation")
                self.assertNotEqual(first, second)
                self.assertIn("--internal", run.call_args.args[0])
            with patch.object(environment, "_cleanup_command", return_value=True):
                environment.cleanup()
                self.assertFalse(environment.networks)
                self.assertTrue((Path(directory) / "cleanup.json").exists())


@unittest.skipUnless(os.environ.get("RUN_DOCKER_TESTS") == "1", "Set RUN_DOCKER_TESTS=1 to run real Docker integration tests")
class DockerIntegrationTests(unittest.TestCase):
    def test_manual_runtime_is_reachable_until_explicit_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data = reference_profile()
            data["start"] = ["python", "-u", "-m", "http.server", "8000"]
            data["readiness"] = [{"argv": ["python", "-c", "from urllib.request import urlopen; urlopen('http://localhost:8000/')"], "timeout": 15}]
            data["protected"] = ["index.html"]
            profile = ProjectProfile.parse(data)
            files = {"index.html": b"manual tester environment"}
            with DockerEnvironment(profile, root / "session") as environment:
                image, fingerprint = environment.prepare(files, protected_files(files, profile))
                result = environment.start_runtime("manual", image, ["index.html"], fingerprint)
                self.assertTrue(environment.containers)
                address = result["endpoints"][0]["url"]
                for attempt in range(2):
                    with urlopen(address, timeout=5) as response:
                        self.assertEqual(response.read(), files["index.html"])
                environment.check_health()
                self.assertFalse((root / "session" / "baseline.log").exists())
            self.assertFalse(environment.containers)
            self.assertFalse(environment.networks)
            self.assertFalse(environment.images)
            self.assertTrue(list((root / "session").glob("*-log.log")))

    def test_timeout_output_limit_and_cancellation_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            profile = ProjectProfile.parse(reference_profile() | {"limits": {"log_limit_mb": 1}})
            for kind, command in (("timeout", ["python", "-c", "while True: pass"]),
                                  ("output_limit", ["python", "-c", "print('x' * 2000000)"])):
                environment = DockerEnvironment(profile, root / kind)
                with self.assertRaises(ExecutionFailure) as failure:
                    with environment:
                        image = environment.resolve_image(profile.image)
                        container = environment.application(image, "none")
                        environment.run(["exec", container, *command], kind, timeout=1 if kind == "timeout" else 30)
                self.assertEqual(failure.exception.kind, kind)
                self.assertFalse(environment.containers)
                self.assertTrue(list((root / kind).glob("*-log.log")))
            cancel = threading.Event()
            cancel.set()
            with DockerEnvironment(profile, root / "cancel", cancel) as environment:
                with self.assertRaises(ExecutionFailure) as failure:
                    environment.resolve_image(profile.image)
                self.assertEqual(failure.exception.kind, "cancelled")


if __name__ == "__main__":
    unittest.main()
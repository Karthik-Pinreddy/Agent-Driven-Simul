import io
import copy
import json
import tarfile
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from platform.environment import PodmanEnvironment, ExecResult, ExecutionFailure, RunningStack, protected_files, source_archive
from platform.profile import Command, ProjectProfile
from platform.storage import write_request
from tests.test_profiles import manual_profile


class EnvironmentTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.environment = PodmanEnvironment(ProjectProfile.parse(manual_profile()), Path(temporary.name))
        self.app = self.environment.profile.applications[0]

    def test_no_automatic_phase_or_patch_method_remains(self) -> None:
        self.assertFalse(hasattr(PodmanEnvironment, "phase"))
        self.assertFalse(hasattr(PodmanEnvironment, "apply"))

    def test_redaction_does_not_change_internal_docker_state(self) -> None:
        state = {"Running": True, "OOMKilled": False, "ExitCode": 0}
        for value in ("true", "false", "0"):
            with self.subTest(value=value):
                self.environment.secrets = [value]

                def process(*args, **kwargs):
                    return SimpleNamespace(stdout=io.BytesIO(json.dumps(state).encode()), stdin=None,
                        returncode=0, poll=lambda: 0, wait=lambda: 0, kill=lambda: None)

                with patch("platform.environment.subprocess.Popen", side_effect=process) as launch:
                    states = self.environment.collect_diagnostics({"application"}, "ready")
                self.assertEqual(launch.call_args.args[0][0], "podman")
                self.assertEqual(states["application"], state)
                self.environment.require_running({"application"}, states)

    def test_raw_output_stays_out_of_logs_errors_and_representation(self) -> None:
        secret = "synthetic-private-log-value"
        self.environment.secrets = [secret]

        def process(*args, **kwargs):
            return SimpleNamespace(stdout=io.BytesIO(secret.encode()), stdin=None, returncode=1,
                                   poll=lambda: 1, wait=lambda: 1, kill=lambda: None)

        with patch("platform.environment.subprocess.Popen", side_effect=process):
            result = self.environment.run(["inspect", "fixture"], "raw-output", check=False)
            self.assertEqual(result.output, secret)
            self.assertNotIn(secret, result.log)
            self.assertNotIn(secret, repr(result))
            with self.assertRaises(ExecutionFailure) as failure:
                self.environment.run(["inspect", "fixture"], "failed-output")
            self.assertNotIn(secret, str(failure.exception))
        for path in self.environment.directory.glob("*.log"):
            self.assertNotIn(secret, path.read_text(encoding="utf-8"))

    def test_structured_reports_preserve_json_types_while_redacting(self) -> None:
        data = manual_profile()
        data["applications"][0]["runtime_environment"] = {"FLAG": "true", "EMPTY": "null", "ZERO": "0", "API_KEY": "synthetic-private-report-value"}
        profile = ProjectProfile.parse(data)
        write_request(self.environment.directory, profile, {"enabled": True, "count": 0, "expires": None,
            "detail": "synthetic-private-report-value"})
        report = json.loads((self.environment.directory / "request.json").read_text())
        self.assertIs(report["enabled"], True)
        self.assertEqual(report["count"], 0)
        self.assertIsNone(report["expires"])
        self.assertEqual(report["detail"], "[redacted]")

    def test_source_copy_uses_fixed_owner_and_no_host_mount(self) -> None:
        with tarfile.open(fileobj=io.BytesIO(source_archive({"api/app.py": b"hello"}, "10001:10001"))) as archive:
            self.assertEqual(archive.getmember("source/api/app.py").uid, 10001)
            self.assertEqual(archive.getmember("source/api/app.py").mode, 0o644)
        with tarfile.open(fileobj=io.BytesIO(source_archive({"app.py": b"hello"}, "10001:10001", "work/source"))) as archive:
            self.assertEqual(archive.getmember("work").uid, 10001)
            self.assertEqual(archive.getmember("work/source/app.py").uid, 10001)
        with patch.object(self.environment, "run", return_value=ExecResult(0, "")) as run:
            self.environment.application(self.app, "image", "network", publish=True)
            arguments = run.call_args.args[0]
            self.assertEqual(arguments[arguments.index("--workdir") + 1], "/")
            self.assertNotIn("--publish", arguments)
            for value in ("--privileged", "--volume", "--publish-all"):
                self.assertNotIn(value, arguments)
            self.assertIn("--cap-drop", arguments)
            self.assertNotIn("SETUID", arguments)
            self.environment.application(self.app, "image", "none")
            self.assertNotIn("--publish", run.call_args.args[0])

    def test_an_emulator_can_switch_to_the_user_its_image_expects(self) -> None:
        with patch.object(self.environment, "run", return_value=ExecResult(0, "")) as run:
            self.environment.start("redis:7.4.2-alpine", "network", "redis", user=None, memory_mb=256, cpus=0.25,
                                   environment={}, allow_user_switch=True)
            arguments = run.call_args.args[0]
            for capability in ("SETUID", "SETGID", "CHOWN"):
                self.assertIn(capability, arguments)
            self.environment.start("python:3.12-slim", "network", "app", user="10001:10001", memory_mb=512, cpus=0.5,
                                   environment={}, application=True)
            self.assertNotIn("SETUID", run.call_args.args[0])

    def test_no_preparation_port_exposure_and_binding_validation(self) -> None:
        self.environment.published["app"] = ("gateway", {8080: 8080})
        with self.assertRaises(ExecutionFailure):
            self.environment.application(self.app, "image", "none", publish=True)
        for host_port in ("8080", "49152"):
            with self.subTest(host_port=host_port), patch.object(self.environment, "run", return_value=ExecResult(
                0, json.dumps({"8080/tcp": [{"HostIp": "127.0.0.1", "HostPort": host_port}]}),
            )):
                if host_port == "8080":
                    self.assertEqual(self.environment.endpoints("app", self.app)[0]["url"], "http://127.0.0.1:8080")
                else:
                    # The gateway must publish the application's own port; a remapped port is not an approved endpoint.
                    with self.assertRaises(ExecutionFailure):
                        self.environment.endpoints("app", self.app)

    def test_preparation_network_is_internal_proxied_and_cleaned(self) -> None:
        data = manual_profile()
        data["applications"][0]["install_network"] = True
        self.environment.profile = ProjectProfile.parse(data)

        def enable(stack, **kwargs):
            self.assertEqual(kwargs["policy"].mode, "internet")
            self.environment.runtime_proxy_environment = {"HTTPS_PROXY": "http://egress-proxy:3128"}
            self.environment.containers.add("proxy")
            stack.extra_networks.add("outbound")

        with patch.object(self.environment, "network", return_value="private-preparation") as network, \
             patch.object(self.environment, "enable_runtime_network", side_effect=enable), \
             patch.object(self.environment, "remove_containers") as remove, \
             patch.object(self.environment, "remove_network") as remove_network:
            with self.environment.preparation_network() as selected:
                self.assertEqual(selected, "private-preparation")
                self.assertIn("HTTPS_PROXY", self.environment.runtime_proxy_environment)
            network.assert_called_once_with("preparation")
            remove.assert_called_once_with({"proxy"})
            self.assertEqual({call.args[0] for call in remove_network.call_args_list}, {"private-preparation", "outbound"})
            self.assertEqual(self.environment.runtime_proxy_environment, {})

    def test_preparation_gets_proxy_but_not_runtime_secrets(self) -> None:
        data = manual_profile()
        data["applications"][0]["runtime_environment"] = {"API_KEY": "synthetic-private-value"}
        app = ProjectProfile.parse(data).applications[0]
        self.environment.runtime_proxy_environment = {"HTTPS_PROXY": "http://egress-proxy:3128"}
        with patch.object(self.environment, "start", return_value="container") as start:
            self.environment.application(app, "image", "private-preparation", preparation_proxy=True)
            self.assertIn("HTTPS_PROXY", start.call_args.kwargs["environment"])
            self.assertNotIn("API_KEY", start.call_args.kwargs["environment"])
            with self.assertRaises(ExecutionFailure):
                self.environment.application(app, "image", "bridge")

    def test_prepare_routes_installation_through_platform_network(self) -> None:
        data = manual_profile()
        data["applications"][0]["install_network"] = True
        self.environment.profile = ProjectProfile.parse(data)
        with patch.object(self.environment, "network", return_value="private-preparation"), \
             patch.object(self.environment, "enable_runtime_network"), \
             patch.object(self.environment, "resolve_image", return_value="sha256:" + "1" * 64), \
             patch.object(self.environment, "application", return_value="application") as application, \
             patch.object(self.environment, "run", return_value=ExecResult(0, "")), \
             patch.object(self.environment, "execute"), patch.object(self.environment, "fingerprint", return_value="hash"), \
             patch.object(self.environment, "_resolve_start"), patch.object(self.environment, "_warm_start"), \
             patch.object(self.environment, "assert_integrity"), patch.object(self.environment, "remove_containers"), \
             patch.object(self.environment, "remove_network"):
            self.environment.prepare({"app.py": b"pass\n"}, ["app.py"])
        self.assertEqual(application.call_args.args[2], "private-preparation")
        self.assertTrue(application.call_args.kwargs["preparation_proxy"])

    def test_published_endpoint_rejects_non_loopback_bindings(self) -> None:
        self.environment.published["application"] = ("application", {8080: 8080})
        payload = json.dumps({"8080/tcp": [{"HostIp": "0.0.0.0", "HostPort": "8080"}, {"HostIp": "::", "HostPort": "8080"}]})
        with patch.object(self.environment, "run", return_value=ExecResult(0, payload)):
            with self.assertRaises(ExecutionFailure):
                self.environment.endpoints("application", self.app)

    def test_application_is_not_published_from_the_private_network(self) -> None:
        with patch.object(self.environment, "start", return_value="application") as start:
            self.environment.application(self.app, "image", "private-network", publish=True)
        self.assertNotIn("ports", start.call_args.kwargs)

    def test_dockerfile_build_runs_on_the_proxied_network_with_podman(self) -> None:
        data = manual_profile()
        application = data["applications"][0]
        del application["image"]
        del application["start"]
        application["build_image"] = {"dockerfile": "docker/Dockerfile", "context": ".", "args": {"APP_ENV": "sandbox"}}
        application["install_network"] = True
        self.environment.profile = ProjectProfile.parse(data)
        self.environment.runtime_proxy_environment = {"HTTPS_PROXY": "http://egress-proxy:3128"}
        files = {"docker/Dockerfile": b"FROM alpine:3.20\n", "app.py": b"pass\n", ".env.example": b"X=1\n"}
        with patch.object(self.environment, "run", return_value=ExecResult(0, "")) as run, \
             patch.object(self.environment, "resolve_image", return_value="sha256:" + "2" * 64) as resolve:
            identity = self.environment._build_image(self.environment.profile.applications[0], files, "private-preparation")
        self.assertEqual(identity, "sha256:" + "2" * 64)
        arguments, kwargs = run.call_args.args[0], run.call_args.kwargs
        self.assertEqual(arguments[0], "build")
        self.assertEqual(arguments[arguments.index("--network") + 1], "private-preparation")
        self.assertIn("--build-arg", arguments)
        self.assertIn("HTTPS_PROXY=http://egress-proxy:3128", arguments)
        self.assertIn("APP_ENV=sandbox", arguments)
        self.assertIn("--memory", arguments)
        self.assertNotIn("env", kwargs)
        tag = arguments[arguments.index("--tag") + 1]
        self.assertTrue(tag.startswith("sandbox-runner-") and tag.endswith("-web-built:local"))
        self.assertIn(tag, self.environment.images)
        resolve.assert_called_once_with(tag)
        self.assertFalse(list(self.environment.directory.glob("build-*")), "the build context is removed after the build")
        with self.assertRaises(ExecutionFailure):
            self.environment._build_image(self.environment.profile.applications[0], {"app.py": b""}, "private-preparation")
        with self.assertRaises(ExecutionFailure):
            self.environment._build_image(self.environment.profile.applications[0], files, "none")

    def test_dockerfile_start_uses_the_image_command_and_working_directory(self) -> None:
        data = manual_profile()
        application = data["applications"][0]
        del application["image"]
        del application["start"]
        application["build_image"] = {"dockerfile": "Dockerfile", "context": "."}
        application["install_network"] = True
        application["readiness"] = [{"probe": "http", "port": 8080, "path": "/health"}]
        self.environment.profile = ProjectProfile.parse(data)
        app = self.environment.profile.applications[0]
        config = {"Entrypoint": ["python"], "Cmd": ["serve.py"], "WorkingDir": "/app", "Env": ["PORT=5000"]}
        with patch.object(self.environment, "run", return_value=ExecResult(0, json.dumps(config))):
            self.environment._resolve_start("container", app, "sha256:" + "3" * 64)
        launch = self.environment.launches["web"]
        self.assertEqual(launch["argv"], ("python", "serve.py"))
        self.assertEqual(launch["workdir"], "/app")
        self.assertEqual(launch["env"], {"PORT": "8080"})
        self.assertEqual(self.environment._start_workdir("container", app), "/app")
        self.assertIn("exec python serve.py", self.environment._start_script(app))

    def test_http_readiness_sends_a_get_from_the_probe_container_and_checks_the_status(self) -> None:
        self.environment.probe_container = "proxy"
        self.environment.containers.add("application")
        probe = Command.parse({"probe": "http", "port": 8080, "path": "/health", "status": [200], "timeout": 5})
        answers = iter([ExecResult(0, "HTTP/1.1 503 Service Unavailable\n"), ExecResult(0, "HTTP/1.1 200 OK\n")])
        with patch.object(self.environment, "_probe_host", return_value="application"), \
             patch.object(self.environment, "_is_running", return_value=True), \
             patch.object(self.environment, "run", side_effect=lambda *args, **kwargs: next(answers)) as run:
            self.environment.wait_ready("application", probe, "web-ready")
        script = run.call_args.args[0][-1]
        self.assertIn("/dev/tcp/application/8080", script)
        self.assertIn("GET /health HTTP/1.1", script)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(PodmanEnvironment._http_status("HTTP/1.0 301 Moved\r\n"), 301)
        self.assertIsNone(PodmanEnvironment._http_status("garbage"))
        self.assertIn("%%", PodmanEnvironment._http_probe_script("h", 1, "/a%b"))

    def test_configuration_overlays_are_written_into_the_container_copy_only(self) -> None:
        data = manual_profile()
        data["config_overlays"] = [
            {"target": "web", "path": "repositories/aa/appsettings.json", "key": "ConnectionStrings:Main", "value": "Server=db;", "sensitive": True},
            {"target": "web", "path": "repositories/aa/app.properties", "key": "service.url", "value": "http://svc:1"},
        ]
        self.environment.profile = ProjectProfile.parse(data)
        self.environment.overlay_paths = {item.path for item in self.environment.profile.overlays}
        original = b'{\n  "Logging": {"Level": "Info"},\n  "ConnectionStrings": {"Main": "placeholder"}\n}\n'
        self.environment.source_files = {"repositories/aa/appsettings.json": original, "repositories/aa/app.properties": b"service.url=old\nother=1\n"}
        with patch.object(self.environment, "run", return_value=ExecResult(0, "")) as run:
            self.environment._write_overlays("container", self.environment.profile.applications[0])
        archive = tarfile.open(fileobj=io.BytesIO(run.call_args.kwargs["content"]))
        rendered = json.loads(archive.extractfile("source/repositories/aa/appsettings.json").read())
        self.assertEqual(rendered["ConnectionStrings"]["Main"], "Server=db;")
        self.assertEqual(rendered["Logging"]["Level"], "Info")
        self.assertEqual(archive.extractfile("source/repositories/aa/app.properties").read(), b"service.url=http://svc:1\nother=1\n")
        self.assertEqual(self.environment.source_files["repositories/aa/appsettings.json"], original, "the snapshot is unchanged")
        with patch.object(self.environment, "run", return_value=ExecResult(0, "")) as run:
            self.environment.fingerprint("container", ["repositories/aa/appsettings.json", "repositories/aa/app.py"])
        self.assertNotIn("repositories/aa/appsettings.json", run.call_args.args[0])
        self.assertIn("repositories/aa/app.py", run.call_args.args[0])

    def test_gateway_publishes_the_application_port(self) -> None:
        stack = RunningStack("private-network", {"web": "application"}, {"application"})
        with (
            patch.object(self.environment, "run", side_effect=[ExecResult(0, '{"private-network":{"IPAddress":"172.20.0.4"}}'), ExecResult(0, "")]),
            patch.object(self.environment, "resolve_image", return_value="proxy-image"),
            patch.object(self.environment, "network", return_value="access-network"),
            patch.object(self.environment, "start", return_value="proxy") as start,
        ):
            self.environment.expose(stack)
        self.assertEqual([port.container_port for port in start.call_args.kwargs["ports"]], [8080])
        self.assertIn("server application 172.20.0.4:8080", start.call_args.kwargs["environment"]["ACCESS_CONFIG"])
        self.assertEqual(self.environment.published["application"], ("proxy", {8080: 8080}))

    def test_stack_is_available_until_context_exit_without_a_test_run(self) -> None:
        environment = self.environment
        with (
            patch.object(environment, "expose"),
            patch.object(environment, "network", return_value="network"),
            patch.object(environment, "application", return_value="application"),
            patch.object(environment, "assert_integrity"),
            patch.object(environment, "run", return_value=ExecResult(0, "")),
            patch.object(environment, "wait_ready") as ready,
            patch.object(environment, "execute") as execute,
            patch.object(environment, "collect_diagnostics") as diagnostics,
            patch.object(environment, "remove_containers") as remove,
            patch.object(environment, "remove_network") as remove_network,
        ):
            with environment.stack({"web": ("image", "hash")}, ["app.py"]) as stack:
                self.assertEqual(stack.applications, {"web": "application"})
                ready.assert_called_once()
                remove.assert_not_called()
                execute.assert_not_called()
            diagnostics.assert_called_once_with({"application"}, "manual")
            remove.assert_called_once_with({"application"})
            remove_network.assert_called_once_with("network")

    def test_failed_setup_still_collects_diagnostics_and_removes_resources(self) -> None:
        environment = self.environment
        with (
            patch.object(environment, "network", return_value="network"),
            patch.object(environment, "application", return_value="application"),
            patch.object(environment, "assert_integrity", side_effect=ExecutionFailure("integrity_failure", "changed")),
            patch.object(environment, "collect_diagnostics") as collect,
            patch.object(environment, "remove_containers") as remove,
            patch.object(environment, "remove_network"),
        ):
            with self.assertRaises(ExecutionFailure), environment.stack({"web": ("image", "hash")}, ["app.py"]):
                self.fail("Setup should not hand off.")
            collect.assert_called_once()
            remove.assert_called_once_with({"application"})

    def test_multiple_toolchains_and_services_start_in_dependency_order(self) -> None:
        data = manual_profile()
        data["services"] = [{"name": "database", "image": "example-db:1", "fidelity": "mocked",
                             "readiness": {"argv": ["health"]}}]
        data["applications"][0].update(depends_on=["database"], build=[{"argv": ["python", "build.py"]}],
                                       seed=[{"argv": ["python", "seed.py"]}])
        worker = copy.deepcopy(data["applications"][0])
        worker.update(name="worker", runtimes={"node": "22.1.0"}, image="node:22.1.0", start=["node", "worker.js"],
                      depends_on=["web"], ports=[], build=[], seed=[])
        data["applications"].append(worker)
        self.environment.profile = ProjectProfile.parse(data)
        actions = []
        with (
            patch.object(self.environment, "expose"),
            patch.object(self.environment, "network", return_value="network"),
            patch.object(self.environment, "resolve_image", side_effect=lambda image: image),
            patch.object(self.environment, "start", side_effect=lambda image, network, name, **kwargs: actions.append("start:" + name) or name),
            patch.object(self.environment, "assert_integrity"),
            patch.object(self.environment, "run", return_value=ExecResult(0, "")),
            patch.object(self.environment, "wait_ready", side_effect=lambda container, command, stage, **kwargs: actions.append("ready:" + container)),
            patch.object(self.environment, "execute", side_effect=lambda container, command, stage, **kwargs: actions.append(stage)),
            patch.object(self.environment, "collect_diagnostics"),
            patch.object(self.environment, "remove_containers"),
            patch.object(self.environment, "remove_network"),
        ):
            with self.environment.stack({"web": ("web-image", "hash"), "worker": ("worker-image", "hash")}, ["app.py"]) as stack:
                self.assertEqual(stack.applications, {"web": "web", "worker": "worker"})
        self.assertEqual(actions, ["start:database", "ready:database", "start:web", "web-build", "web-seed",
                                   "ready:web", "start:worker", "ready:worker"])

    def test_loopback_bind_is_published_on_all_interfaces(self) -> None:
        self.assertEqual(PodmanEnvironment._publish_bind(("uvicorn", "main:app", "--host", "127.0.0.1", "--port", "8000")),
                         ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"])
        self.assertEqual(PodmanEnvironment._publish_bind(("streamlit", "run", "app.py", "--server.address=localhost")),
                         ["streamlit", "run", "app.py", "--server.address=0.0.0.0"])
        self.assertEqual(PodmanEnvironment._publish_bind(("gunicorn", "-b", "127.0.0.1:8000", "app:app")),
                         ["gunicorn", "-b", "0.0.0.0:8000", "app:app"])
        self.assertEqual(PodmanEnvironment._publish_bind(("dotnet", "app.dll", "--urls", "http://127.0.0.1:8080")),
                         ["dotnet", "app.dll", "--urls", "http://0.0.0.0:8080"])
        self.assertEqual(PodmanEnvironment._publish_bind(("python", "app.py", "--backend", "http://127.0.0.1:8000")),
                         ["python", "app.py", "--backend", "http://127.0.0.1:8000"])
        self.assertEqual(PodmanEnvironment._publish_host("HOST"), "HOST")

    def test_emulated_service_uses_the_image_user(self) -> None:
        data = manual_profile()
        data["services"] = [{"name": "blob", "image": "mcr.microsoft.com/azure-storage/azurite:3.33.0",
                             "fidelity": "emulated", "readiness": {"probe": "tcp", "port": 10000, "timeout": 30},
                             "user": "10001:10001"}]
        data["applications"][0]["depends_on"] = ["blob"]
        self.environment.profile = ProjectProfile.parse(data)
        with (
            patch.object(self.environment, "expose"),
            patch.object(self.environment, "network", return_value="network"),
            patch.object(self.environment, "resolve_image", side_effect=lambda image: image),
            patch.object(self.environment, "start", return_value="blob") as start,
            patch.object(self.environment, "application", return_value="web"),
            patch.object(self.environment, "assert_integrity"),
            patch.object(self.environment, "run", return_value=ExecResult(0, "")),
            patch.object(self.environment, "wait_ready"),
            patch.object(self.environment, "collect_diagnostics"),
            patch.object(self.environment, "remove_containers"),
            patch.object(self.environment, "remove_network"),
        ):
            with self.environment.stack({"web": ("web-image", "hash")}, ["app.py"]):
                pass
        self.assertIsNone(start.call_args.kwargs["user"])

    def test_preflight_requires_local_linux_podman_machine(self) -> None:
        for version, connection, accepted in (
            ("linux 6.2.1", {"Default": True, "IsMachine": True, "URI": "ssh://root@127.0.0.1:123/run/podman.sock"}, True),
            ("linux 4.9.0", {}, False),
            ("windows 6.2.1", {}, False),
            ("linux 6.2.1", {"Default": True, "IsMachine": True, "URI": "ssh://remote-host/run/podman.sock"}, False),
            ("linux 6.2.1", {"Default": True, "IsMachine": False, "URI": "ssh://root@127.0.0.1/run/podman.sock"}, False),
        ):
            with self.subTest(version=version, connection=connection), patch.dict("os.environ", {}, clear=True), \
                 patch("platform.environment.os.name", "nt"), patch.object(
                self.environment, "run", side_effect=[ExecResult(0, version), ExecResult(0, json.dumps([connection]))]
            ):
                if accepted:
                    self.environment.require_local_linux()
                else:
                    with self.assertRaises(ExecutionFailure):
                        self.environment.require_local_linux()

    def test_preflight_rejects_explicit_remote_override(self) -> None:
        with patch.dict("os.environ", {"CONTAINER_HOST": "ssh://remote/run/podman.sock"}, clear=True), \
             patch.object(self.environment, "run", return_value=ExecResult(0, "linux 6.2.1")), \
             self.assertRaises(ExecutionFailure):
            self.environment.require_local_linux()

    def test_podman_image_identity_is_normalized_and_checked(self) -> None:
        for identity in ("a" * 64, "sha256:" + "a" * 64):
            self.environment.resolved_images.clear()
            with self.subTest(identity=identity), patch.object(self.environment, "run", return_value=ExecResult(0, identity)):
                self.assertEqual(self.environment.resolve_image("example:1"), "sha256:" + "a" * 64)
        self.environment.resolved_images.clear()
        with patch.object(self.environment, "run", return_value=ExecResult(0, "sha256:" + "z" * 64)), \
             self.assertRaises(ExecutionFailure):
            self.environment.resolve_image("example:1")

    def test_readiness_retries_and_protection_detects_mutation(self) -> None:
        with patch.object(self.environment, "_log_mark", return_value="starting"), \
             patch.object(self.environment, "execute", side_effect=[ExecResult(1, "starting"), ExecResult(0, "ready")]) as run:
            self.environment.wait_ready("app", self.app.readiness[0], "ready", app=self.app)
            self.assertEqual(run.call_count, 2)
        with patch.object(self.environment, "fingerprint", return_value="changed"), self.assertRaises(ExecutionFailure):
            self.environment.assert_integrity("app", ["app.py"], "original")
        self.assertEqual(protected_files({"app.py": b"source"}, self.environment.profile), ["app.py"])

    def test_tcp_readiness_uses_only_platform_probe_container(self) -> None:
        self.environment.probe_container = "trusted-proxy"
        self.environment.containers.add("owned-application")
        command = Command.parse({"probe": "tcp", "port": 8080, "timeout": 10})
        with patch.object(self.environment, "run", return_value=ExecResult(0, "")) as run, \
             patch.object(self.environment, "execute") as execute:
            self.environment.wait_ready("owned-application", command, "ready", app=self.app)
        self.assertEqual(run.call_args.args[0], ["exec", "trusted-proxy", "bash", "-c", "exec 3<>/dev/tcp/owned-application/8080"])
        execute.assert_not_called()

    def test_process_readiness_checks_actual_application_pid(self) -> None:
        command = Command.parse({"probe": "process", "timeout": 10})
        with patch.object(self.environment, "run", side_effect=[ExecResult(0, '{"Running":true}'), ExecResult(0, "")]) as run:
            self.environment.wait_ready("owned-application", command, "ready", app=self.app)
        self.assertIn("sandbox-main.pid", run.call_args.args[0][-1])

    def test_final_integrity_uses_independent_diagnostic_budget(self) -> None:
        self.environment.cancel.set()
        with patch.object(self.environment, "run", return_value=ExecResult(0, "hash")) as run:
            self.environment.assert_integrity("app", ["app.py"], "hash", diagnostic=True)
            self.assertTrue(run.call_args.kwargs["diagnostic"])


if __name__ == "__main__":
    unittest.main()

"""Podman-only execution of reviewed plans, with no host source mounts."""

import io
import ipaddress
import json
import os
import re
import shlex
import subprocess
import tarfile
import tempfile
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

from platform.change_policy import is_check_path, path_matches, protected_from_command
from platform.egress import PROXY_PORT, proxy_configuration, proxy_environment, proxy_image
from platform.mocks import MAPPINGS_DIR as MOCK_MAPPINGS_DIR
from platform.profile import Application, Command, EGRESS_CPUS, EGRESS_MEMORY_MB, Port, ProjectProfile, RuntimeNetwork
from platform.service_resources import resource_request
from platform.redact import redact
from platform.errors import RunnerError


class ExecutionFailure(RunnerError):
    def __init__(self, kind: str, detail: str):
        super().__init__(detail)
        self.kind = kind


@dataclass(frozen=True)
class ExecResult:
    exit_code: int
    log: str
    raw_output: str | None = field(default=None, repr=False)

    @property
    def output(self) -> str:
        return self.log if self.raw_output is None else self.raw_output


def source_archive(files: dict[str, bytes], user: str, root: str = "source") -> bytes:
    buffer = io.BytesIO()
    uid, gid = (int(part) for part in user.split(":"))
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        base = PurePosixPath(root)
        directories = {str(item) for item in (base, *base.parents) if str(item) != "."}
        for name in files:
            parent = base / PurePosixPath(name).parent
            directories.update(str(item) for item in (parent, *parent.parents) if str(item) != ".")
        for name in sorted(directories, key=lambda item: (item.count("/"), item)):
            entry = tarfile.TarInfo(name)
            entry.type = tarfile.DIRTYPE
            entry.mode, entry.uid, entry.gid = 0o755, uid, gid
            archive.addfile(entry)
        for name, content in sorted(files.items()):
            entry = tarfile.TarInfo(str(base / name))
            entry.size, entry.uid, entry.gid = len(content), uid, gid
            entry.mode = 0o644
            archive.addfile(entry, io.BytesIO(content))
    return buffer.getvalue()


def _files_archive(files: dict[str, bytes], user: str) -> bytes:
    """A tar of files owned by the container user, with parent directories, extracted into one destination."""
    buffer = io.BytesIO()
    uid, gid = (int(part) for part in user.split(":"))
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        directories = set()
        for name in files:
            parent = PurePosixPath(name).parent
            directories.update(str(item) for item in (parent, *parent.parents) if str(item) != ".")
        for name in sorted(directories, key=lambda item: (item.count("/"), item)):
            entry = tarfile.TarInfo(name)
            entry.type = tarfile.DIRTYPE
            entry.mode, entry.uid, entry.gid = 0o755, uid, gid
            archive.addfile(entry)
        for name, content in sorted(files.items()):
            entry = tarfile.TarInfo(name)
            entry.size, entry.uid, entry.gid, entry.mode = len(content), uid, gid, 0o644
            archive.addfile(entry, io.BytesIO(content))
    return buffer.getvalue()


def protected_files(files: dict[str, bytes], profile: ProjectProfile) -> list[str]:
    command_paths: set[str] = set()
    for application in profile.applications:
        command_paths.update(str(PurePosixPath(application.application_dir) / path)
                             for path in protected_from_command(list(application.start)))
    protected = [path for path in files if is_check_path(path) or path_matches(path, profile.protected) or path_matches(path, command_paths)]
    if not protected:
        raise ExecutionFailure("needs_information", "No protected source/check/configuration files matched this source snapshot.")
    return sorted(protected)


@dataclass
class RunningStack:
    network: str
    applications: dict[str, str] = field(default_factory=dict)
    containers: set[str] = field(default_factory=set)
    extra_networks: set[str] = field(default_factory=set)


class PodmanEnvironment:
    def __init__(self, profile: ProjectProfile, directory: Path, cancel: threading.Event | None = None):
        self.profile = profile
        self.directory = directory
        self.cancel = cancel or threading.Event()
        self.prefix = "sandbox-runner-" + uuid.uuid4().hex[:16]
        self.deadline: float | None = time.monotonic() + profile.timeout
        self.containers: set[str] = set()
        self.networks: set[str] = set()
        self.images: set[str] = set()
        self.resolved_images: dict[str, str] = {}
        self.published: dict[str, tuple[str, dict[int, int]]] = {}
        self.cleanup_errors: list[str] = []
        self.diagnostic_errors: list[str] = []
        self.command_index = 0
        self.log_bytes = 0
        self.secrets = profile.secret_values
        self.runtime_proxy_environment: dict[str, str] = {}
        self.probe_container: str | None = None
        self.launches: dict[str, dict] = {}
        self.probe_hosts: dict[str, str] = {}
        self.source_files: dict[str, bytes] = {}
        self.overlay_paths: set[str] = {item.path for item in profile.overlays}

    def __enter__(self) -> "PodmanEnvironment":
        self.directory.mkdir(parents=True, exist_ok=True)
        return self

    def __exit__(self, exc_type, exc, traceback) -> bool:
        self.cleanup()
        return False

    def run(self, args: list[str], stage: str, *, timeout: int = 120, check: bool = True, content: bytes | None = None,
            diagnostic: bool = False, env: dict[str, str] | None = None) -> ExecResult:
        if self.cancel.is_set() and not diagnostic:
            raise ExecutionFailure("cancelled", "The job was cancelled.")
        remaining = min(timeout, 10) if diagnostic else (timeout if self.deadline is None else min(timeout, self.deadline - time.monotonic()))
        if remaining <= 0:
            raise ExecutionFailure("timeout", "The job exceeded its total time limit.")
        available = 256 * 1024 if diagnostic else self.profile.log_limit_mb * 1024 * 1024 - self.log_bytes
        if available <= 0:
            raise ExecutionFailure("output_limit", "The job exceeded its total captured-output limit.")
        try:
            process = subprocess.Popen(["podman", *args], stdin=subprocess.PIPE if content is not None else subprocess.DEVNULL,
                                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                       env=None if env is None else {**os.environ, **env})
        except OSError as exc:
            raise ExecutionFailure("setup_failure", "Podman could not be started. Check installation and PATH.") from exc
        captured = bytearray()
        exceeded = threading.Event()

        def consume() -> None:
            assert process.stdout is not None
            while chunk := process.stdout.read(65536):
                room = max(0, available - len(captured))
                captured.extend(chunk[:room])
                if len(chunk) > room:
                    exceeded.set()
                    process.kill()

        def provide_input() -> None:
            assert process.stdin is not None
            try:
                process.stdin.write(content or b"")
                process.stdin.close()
            except (BrokenPipeError, OSError):
                pass

        reader = threading.Thread(target=consume, daemon=True)
        reader.start()
        writer = None
        if content is not None:
            writer = threading.Thread(target=provide_input, daemon=True)
            writer.start()
        failure = None
        expires = time.monotonic() + remaining
        stop = threading.Event() if diagnostic else self.cancel
        try:
            while process.poll() is None:
                if stop.wait(0.05):
                    failure = ExecutionFailure("cancelled", "The job was cancelled.")
                    break
                if time.monotonic() >= expires:
                    failure = ExecutionFailure("timeout", f"{stage} exceeded its time limit.")
                    break
        finally:
            if process.poll() is None:
                process.kill()
            process.wait()
            reader.join(timeout=5)
            if writer:
                writer.join(timeout=5)
            if process.stdout and not reader.is_alive():
                process.stdout.close()
            if process.stdin and (writer is None or not writer.is_alive()):
                process.stdin.close()
        if not diagnostic:
            self.log_bytes += len(captured)
        output = captured.decode("utf-8", errors="replace")
        log = redact(output, self.secrets)
        self.command_index += 1
        (self.directory / f"{self.command_index:03d}-{stage}.log").write_text(log, encoding="utf-8")
        if reader.is_alive() or (writer and writer.is_alive()):
            raise ExecutionFailure("setup_failure", "Podman I/O did not terminate cleanly.")
        if exceeded.is_set():
            raise ExecutionFailure("output_limit", "Captured output reached its limit; the capture is incomplete.")
        if failure:
            raise failure
        result = ExecResult(process.returncode, log, output)
        if check and result.exit_code:
            raise ExecutionFailure("setup_failure", f"{stage} failed (exit {result.exit_code}): {log[-2000:]}")
        return result

    def resolve_image(self, image: str) -> str:
        if image not in self.resolved_images:
            result = self.run(["image", "inspect", "--format", "{{.Id}}", image], "image-inspect", check=False)
            if result.exit_code:
                self.run(["pull", image], "image-pull", timeout=600)
                result = self.run(["image", "inspect", "--format", "{{.Id}}", image], "image-inspect")
            identity = result.output.strip()
            if re.fullmatch(r"[a-f0-9]{64}", identity):
                identity = "sha256:" + identity
            if not re.fullmatch(r"sha256:[a-f0-9]{64}", identity):
                raise ExecutionFailure("setup_failure", "Podman did not return a valid image identity.")
            self.resolved_images[image] = identity
        return self.resolved_images[image]

    def require_local_linux(self) -> None:
        server = self.run(["version", "--format", "{{.Server.Os}} {{.Server.Version}}"], "podman-preflight").output.split()
        if len(server) != 2 or server[0] != "linux":
            raise ExecutionFailure("setup_failure", "Manual sessions require a running Linux Podman engine.")
        major = server[1].split(".", 1)[0]
        if not major.isdecimal() or int(major) < 5:
            raise ExecutionFailure("setup_failure", "Manual sessions require Podman 5 or newer.")
        if os.environ.get("CONTAINER_HOST") or os.environ.get("CONTAINER_CONNECTION"):
            raise ExecutionFailure("needs_information", "Explicit Podman remote connections are not supported. Use the local engine or the default Podman machine.")
        if os.name == "nt":
            try:
                connections = json.loads(self.run(["system", "connection", "list", "--format", "json"], "podman-connections").output)
                defaults = [item for item in connections if item.get("Default")]
                uri = urlsplit(defaults[0]["URI"]) if len(defaults) == 1 and defaults[0].get("IsMachine") else None
                if uri is None or uri.scheme != "ssh" or uri.hostname not in {"127.0.0.1", "::1", "localhost"}:
                    raise ValueError("not a local Podman machine")
            except (ValueError, KeyError, TypeError, AttributeError, IndexError):
                raise ExecutionFailure("needs_information", "Select a local Podman machine as the default connection.") from None

    def network(self, phase: str, *, internal: bool = True) -> str:
        name = f"{self.prefix}-{phase}"
        self.networks.add(name)
        self.run(["network", "create", *(["--internal"] if internal else []), "--label", "sandbox-runner=1",
              "--label", f"sandbox-job={self.directory.name}", name], "network-create")
        return name

    def start(self, image: str, network: str, alias: str, *, user: str | None, memory_mb: int, cpus: float,
              environment: dict[str, str], command: tuple[str, ...] = (), application: bool = False,
              ports: tuple = (), entrypoint: str | None = None, workdir: str | None = None,
              allow_user_switch: bool = False, files: dict[str, bytes] | None = None, files_root: str = "/") -> str:
        if ports and network in {"none", "bridge"}:
            raise ExecutionFailure("setup_failure", "Published ports require the environment network.")
        if ports and not application and alias != "access-gateway":
            raise ExecutionFailure("setup_failure", "Only an application or the access gateway may publish loopback ports.")
        name = f"{self.prefix}-{alias}-{uuid.uuid4().hex[:6]}"
        self.containers.add(name)
        # Seeded files (mock mappings) are copied before the first start so the image reads them at boot.
        args = ["create" if files else "run", *([] if files else ["-d"]), "--name", name, "--label", "sandbox-runner=1",
            "--label", f"sandbox-job={self.directory.name}", "--network", network]
        if user:
            args += ["--user", user]
        args += ["--memory", f"{memory_mb}m", "--memory-swap", f"{memory_mb}m",
                "--cpus", str(cpus), "--pids-limit", "256", "--cap-drop", "ALL"]
        if allow_user_switch:
            args += ["--cap-add", "SETUID", "--cap-add", "SETGID", "--cap-add", "CHOWN",
                     "--cap-add", "FOWNER", "--cap-add", "DAC_OVERRIDE"]
        args += ["--security-opt", "no-new-privileges:true", "--init",
                "--log-driver", "k8s-file", "--log-opt", f"max-size={self.profile.log_limit_mb}m"]
        if network not in {"none", "bridge"}:
            args += ["--network-alias", alias]
        if application:
            args += ["--workdir", "/", "--entrypoint", "sleep", "--env", "HOME=/tmp"]
        elif workdir:
            args += ["--workdir", workdir]
        elif entrypoint:
            args += ["--entrypoint", entrypoint]
        for port in ports:
            args += ["--publish", f"127.0.0.1:{port.container_port}:{port.container_port}/tcp"]
        for key, value in environment.items():
            args += ["--env", f"{key}={value}"]
        args += [image, *(('infinity',) if application else command)]
        self.run(args, "container-start")
        if files:
            self.run(["cp", "-a", "-", f"{name}:{files_root}"], f"{alias}-seed-files", content=_files_archive(files, user or "10001:10001"))
            self.run(["start", name], "container-start")
        return name

    def application(self, app: Application, image: str, network: str, *, publish: bool = False, preparation_proxy: bool = False) -> str:
        if network == "bridge":
            raise ExecutionFailure("setup_failure", "Application containers must use an isolated platform network.")
        if publish and network == "none":
            raise ExecutionFailure("setup_failure", "Preparation containers cannot publish ports.")
        environment = dict(app.environment)
        if publish:
            environment.update(app.runtime_environment)
        if publish or preparation_proxy:
            environment.update(self.runtime_proxy_environment)
        return self.start(image, network, app.name, user=app.user, memory_mb=app.memory_mb,
                          cpus=app.cpus, environment=environment, application=True)

    def enable_runtime_network(self, stack: RunningStack, *, policy: RuntimeNetwork | None = None) -> None:
        policy = policy or self.profile.runtime_network
        if not policy.enabled:
            return
        reference = proxy_image()
        if self.run(["image", "inspect", reference], "egress-image", check=False).exit_code:
            raise ExecutionFailure("needs_information", "Build the platform proxy image with build-platform-images before enabling runtime internet access.")
        network = self.network("egress", internal=False)
        stack.extra_networks.add(network)
        proxy = self.start(self.resolve_image(reference), network, "egress-proxy", user="10001:10001",
                           memory_mb=EGRESS_MEMORY_MB, cpus=EGRESS_CPUS, environment={}, entrypoint="/bin/sh",
                           command=("-ec", "mkfifo /tmp/runtime-egress.start; read -r ready < /tmp/runtime-egress.start; exec squid -N -f /tmp/runtime-egress.conf"))
        stack.containers.add(proxy)
        lookups = {hostname: self.run(["exec", proxy, "getent", "ahostsv4", hostname], "egress-resolve", timeout=10).output
                   for hostname in policy.allowed_hosts}
        configuration, hosts = proxy_configuration(policy, lookups)
        self.run(["exec", "--env", "EGRESS_CONFIG=" + configuration, "--env", "EGRESS_HOSTS=" + hosts, proxy,
                  "sh", "-c", 'printf "%s" "$EGRESS_CONFIG" > /tmp/runtime-egress.conf; '
                  'printf "%s" "$EGRESS_HOSTS" > /tmp/runtime-egress.hosts; exec squid -k parse -f /tmp/runtime-egress.conf'], "egress-configure")
        self.run(["network", "connect", "--alias", "egress-proxy", stack.network, proxy], "egress-connect")
        self.run(["exec", proxy, "sh", "-c", "printf 'start\\n' > /tmp/runtime-egress.start"], "egress-start")
        probe = (f"exec 3<>/dev/tcp/127.0.0.1/{PROXY_PORT}; "
                 "printf 'GET http://127.0.0.1/ HTTP/1.1\\r\\nHost: 127.0.0.1\\r\\nConnection: close\\r\\n\\r\\n' >&3; "
                 "IFS= read -r status <&3; [[ \"$status\" == *' 403 '* ]]")
        self.wait_ready(proxy, Command(("bash", "-c", probe), 30), "egress-ready")
        self.runtime_proxy_environment = proxy_environment([item.name for item in (*self.profile.applications, *self.profile.services)])
        self.probe_container = proxy

    def expose(self, stack: RunningStack) -> None:
        configuration = ["global", "  maxconn 128", "defaults", "  mode tcp",
                         "  timeout connect 5s", "  timeout client 300s", "  timeout server 300s"]
        ports = []
        mappings = {}
        used = set()
        if not any(app.ports for app in self.profile.applications):
            return
        for app in self.profile.applications:
            if not app.ports:
                continue
            container = stack.applications[app.name]
            networks = json.loads(self.run(["inspect", "--format", "{{json .NetworkSettings.Networks}}", container], "application-network").output)
            address = str(ipaddress.IPv4Address(networks[stack.network]["IPAddress"]))
            mapping = {}
            for port in app.ports:
                listener = port.container_port
                if listener in used:
                    raise ExecutionFailure("setup_failure", f"Port {listener} is already used by another application. Use the port declared for this application.")
                used.add(listener)
                ports.append(Port(port.name, listener, port.protocol))
                mapping[port.container_port] = listener
                configuration += [f"listen endpoint_{listener}", f"  bind :{listener}",
                                  f"  server application {address}:{port.container_port}"]
            mappings[container] = mapping
        image = self.resolve_image("haproxy:3.2-alpine")
        access_network = self.network("access", internal=False)
        gateway = self.start(image, access_network, "access-gateway", user="10001:10001", memory_mb=64, cpus=0.25,
                             environment={"ACCESS_CONFIG": "\n".join(configuration) + "\n"}, ports=tuple(ports),
                             command=("sh", "-c", 'printf "%s" "$ACCESS_CONFIG" > /tmp/access.cfg; exec haproxy -W -db -f /tmp/access.cfg'))
        stack.containers.add(gateway)
        self.run(["network", "connect", stack.network, gateway], "access-connect")
        for container, mapping in mappings.items():
            self.published[container] = gateway, mapping

    def endpoints(self, container: str, app: Application) -> list[dict]:
        if not app.ports:
            return []
        gateway, mapping = self.published[container]
        result = self.run(["inspect", "--format", "{{json .NetworkSettings.Ports}}", gateway], "application-ports")
        bindings = json.loads(result.output)
        if not isinstance(bindings, dict):
            raise ExecutionFailure("setup_failure", "Podman did not return application port bindings.")
        endpoints = []
        for port in app.ports:
            number = self._published_host_port(bindings.get(f"{mapping[port.container_port]}/tcp"), port.container_port)
            if number is None:
                raise ExecutionFailure("setup_failure", "An application port is not bound exclusively to host loopback.")
            endpoints.append({"application": app.name, "name": port.name, "container_port": port.container_port,
                              "url": f"{port.protocol}://127.0.0.1:{number}"})
        return endpoints

    @staticmethod
    def _published_host_port(entries: object, expected: int) -> str | None:
        """Accept only the application's own port bound to IPv4 loopback."""
        if not isinstance(entries, list) or not entries:
            return None
        found = None
        for entry in entries:
            if not isinstance(entry, dict):
                return None
            host = entry.get("HostIp")
            number = entry.get("HostPort")
            if host != "127.0.0.1" or not isinstance(number, str) or not number.isdecimal():
                return None
            if int(number) != expected:
                return None
            found = number
        return found

    def execute(self, container: str, command: Command, stage: str, *, check: bool = True,
                app: Application | None = None) -> ExecResult:
        if command.probe is not None:
            raise ExecutionFailure("setup_failure", "Readiness probes cannot be used as setup commands.")
        directory = "/" if app is None else str(PurePosixPath("/work/source") / app.application_dir / command.directory)
        return self.run(["exec", "--workdir", directory, container, *command.argv], stage, timeout=command.timeout, check=check)

    def fingerprint(self, container: str, paths: list[str], *, diagnostic: bool = False) -> str:
        results = []
        # A configuration overlay is a planned runtime copy, not an unexpected change.
        paths = [path for path in paths if path not in self.overlay_paths]
        for offset in range(0, len(paths), 64):
            batch = paths[offset:offset + 64]
            result = self.run(["exec", "--workdir", "/work/source", container, "sha256sum", "--", *batch],
                              "check-integrity", diagnostic=diagnostic)
            results.append(result.output)
        return "".join(results)

    def assert_integrity(self, container: str, paths: list[str], fingerprint: str, *, diagnostic: bool = False) -> None:
        if self.fingerprint(container, paths, diagnostic=diagnostic) != fingerprint:
            raise ExecutionFailure("integrity_failure", "A protected source or configuration file changed during execution.")

    @contextmanager
    def preparation_network(self) -> Iterator[str]:
        if not any(app.install_network for app in self.profile.applications):
            yield "none"
            return
        stack = RunningStack(self.network("preparation"))
        previous = self.runtime_proxy_environment
        previous_probe = self.probe_container
        try:
            self.enable_runtime_network(stack, policy=RuntimeNetwork("internet"))
            yield stack.network
        finally:
            self.remove_containers(set(self.containers))
            self.remove_network(stack.network)
            for network in sorted(stack.extra_networks):
                self.remove_network(network)
            self.runtime_proxy_environment = previous
            self.probe_container = previous_probe

    def _image_config(self, image: str) -> dict:
        raw = self.run(["image", "inspect", "--format", "{{json .Config}}", image], "image-launch").output
        config = json.loads(raw)
        return config if isinstance(config, dict) else {}

    def _image_command(self, config: dict) -> tuple[str, ...]:
        entry = config.get("Entrypoint") if isinstance(config.get("Entrypoint"), list) else []
        command = config.get("Cmd") if isinstance(config.get("Cmd"), list) else []
        return tuple(str(item) for item in [*entry, *command] if isinstance(item, str) and item)

    def _image_env(self, config: dict) -> dict[str, str]:
        result = {}
        for item in config.get("Env") or []:
            if isinstance(item, str) and "=" in item:
                key, value = item.split("=", 1)
                result[key] = value
        return result

    @staticmethod
    def _listen_value(value: str, port: int) -> str | None:
        if value.isdigit():
            return str(port)
        if "://" not in value or ":" not in value.split("://", 1)[1]:
            return None
        head, _, tail = value.rpartition(":")
        digits = 0
        while digits < len(tail) and tail[digits].isdigit():
            digits += 1
        if not digits:
            return None
        return head + ":" + str(port) + tail[digits:]

    def _resolve_start(self, container: str, app: Application, image: str) -> None:
        """Use the planned command when it exists. Otherwise use the image's own command."""
        if app.start:
            check = self.execute(container, Command(("sh", "-c", "PATH=/tmp/.local/bin:$PATH command -v " + shlex.quote(app.start[0]))),
                                 "start-preflight", check=False, app=app)
            if check.exit_code == 0:
                return
        config = self._image_config(image)
        argv = self._image_command(config)
        if not argv:
            planned = app.start[0] if app.start else "the Dockerfile"
            raise ExecutionFailure("setup_failure", f"start-preflight failed: {planned} is not in the image and the image has no start command.")
        ports = {item.port for item in app.readiness if item.probe in {"tcp", "http"} and item.port}
        planned = next(iter(ports)) if len(ports) == 1 else None
        env = {}
        content_roots = []
        for key, value in self._image_env(config).items():
            if key.lower().endswith(("scriptroot", "approot", "projectroot")) and value.startswith("/"):
                content_roots.append(key)
                continue
            if planned and ("PORT" in key.upper() or "URL" in key.upper()):
                updated = self._listen_value(value, planned)
                if updated and updated != value:
                    env[key] = updated
        workdir = config.get("WorkingDir") if isinstance(config.get("WorkingDir"), str) else ""
        # A Dockerfile image already holds its own copy of the code at WorkingDir; start there.
        self.launches[app.name] = {"argv": argv, "env": env, "content_roots": content_roots,
                                   "workdir": workdir if app.build_image is not None and workdir.startswith("/") else ""}

    @staticmethod
    def _bind_flag(flag: str) -> bool:
        name = flag.lstrip("-").casefold().replace("_", "-")
        if name in {"h", "help"}:
            return False
        return name in {"b", "host", "bind", "addr", "address", "listen", "urls", "url"} or name.endswith(("host", "bind", "listen", "address"))

    @staticmethod
    def _publish_host(value: str) -> str:
        """Replace a loopback listen host and keep its scheme, port, and path."""
        return re.sub(r"(?i)^((?:[a-z][a-z0-9+.-]*://)?)(?:\[::1\]|127\.0\.0\.1|localhost|::1)(?=:|/|$)",
                      r"\g<1>0.0.0.0", value, count=1)

    @classmethod
    def _publish_bind(cls, argv: tuple[str, ...] | list[str]) -> list[str]:
        """Listen on every container interface. Loopback is not reachable by the readiness check."""
        result = []
        pending = False
        for arg in argv:
            flag, separator, value = arg.partition("=")
            if pending:
                result.append(cls._publish_host(arg))
            elif separator and cls._bind_flag(flag):
                result.append(flag + "=" + cls._publish_host(value))
            else:
                result.append(arg)
            pending = cls._bind_flag(arg) and not separator
        return result

    def _start_script(self, app: Application) -> str:
        launch = self.launches.get(app.name)
        argv = self._publish_bind(launch["argv"] if launch else app.start)
        lines = ["export PATH=/tmp/.local/bin:$PATH"]
        listen_names = {"HOST", "BIND", "BIND_HOST", "LISTEN", "LISTEN_ADDRESS", "LISTEN_HOST", "SERVER_ADDRESS", "SERVER_HOST", "UVICORN_HOST", "GUNICORN_BIND", "ASPNETCORE_URLS"}
        for key, value in {**app.environment, **getattr(app, "runtime_environment", {})}.items():
            if key.upper() in listen_names:
                updated = self._publish_host(value)
                if updated != value:
                    lines.append(f"export {key}={shlex.quote(updated)}")
        if launch:
            lines.append('USER_SITE=$(python -c "import site; print(site.getusersitepackages())" 2>/dev/null || true)')
            lines.append('if [ -n "$USER_SITE" ]; then export PYTHONPATH="$USER_SITE${PYTHONPATH:+:$PYTHONPATH}"; fi')
            lines.extend(f'export {key}="$PWD"' for key in launch["content_roots"])
            lines.extend(f"export {key}={shlex.quote(value)}" for key, value in launch["env"].items())
        lines.append("printf '%s' $$ > /tmp/sandbox-main.pid")
        lines.append("exec " + shlex.join(argv) + " > /proc/1/fd/1 2>&1")
        return "; ".join(lines)

    def prepare(self, files: dict[str, bytes], protected: list[str]) -> dict[str, tuple[str, str]]:
        with self.preparation_network() as network:
            return self._prepare(files, protected, network)

    def _prepare(self, files: dict[str, bytes], protected: list[str], network: str) -> dict[str, tuple[str, str]]:
        prepared = {}
        self.source_files = files
        for service in self.profile.services:
            self.resolve_image(service.image)
        for app in self.profile.applications:
            identity = self._build_image(app, files, network) if app.build_image is not None else self.resolve_image(app.image)
            container = self.application(app, identity, network if app.install_network else "none", preparation_proxy=app.install_network)
            self.run(["cp", "-a", "-", container + ":/"], "source-copy", content=source_archive(files, app.user, "work/source"))
            self.execute(container, Command(("sh", "-c", "command -v sha256sum")), "toolchain-check", app=app)
            fingerprint = self.fingerprint(container, protected)
            for command in app.install:
                self.execute(container, command, f"{app.name}-install", app=app)
            self._resolve_start(container, app, identity)
            self._warm_start(container, app)
            self.assert_integrity(container, protected, fingerprint)
            image = f"{self.prefix}-{app.name}-prepared:local"
            self.images.add(image)
            self.run(["commit", "--change", f"LABEL sandbox-job={self.directory.name}",
                      "--change", "LABEL sandbox-runner=1", container, image], "prepare-image", timeout=120)
            prepared[app.name] = (self.resolve_image(image), fingerprint)
            self.remove_containers({container})
        return prepared

    def _build_image(self, app: Application, files: dict[str, bytes], network: str) -> str:
        """Build the upload's own Dockerfile on the proxied preparation network. The result is a job-owned image."""
        build = app.build_image
        assert build is not None
        if network == "none":
            raise ExecutionFailure("setup_failure", "A Dockerfile build needs the proxied preparation network. Set install_network true.")
        base = PurePosixPath(app.application_dir)
        context_dir = str((base / build.context)) if build.context != "." else str(base)
        context_dir = "" if context_dir == "." else context_dir.rstrip("/") + "/"
        dockerfile_path = str(base / build.dockerfile) if str(base) != "." else build.dockerfile
        if dockerfile_path not in files:
            raise ExecutionFailure("setup_failure", f"The planned Dockerfile {build.dockerfile} is not in the imported source.")
        if not dockerfile_path.startswith(context_dir):
            raise ExecutionFailure("setup_failure", "The Dockerfile must be inside its build context.")
        context_files = {path[len(context_dir):]: content for path, content in files.items() if path.startswith(context_dir)}
        if sum(map(len, context_files.values())) > 64 * 1024 * 1024:
            raise ExecutionFailure("setup_failure", "The build context exceeds the 64 MiB source budget.")
        tag = f"{self.prefix}-{app.name}-built:local"
        self.images.add(tag)
        with tempfile.TemporaryDirectory(prefix="build-", dir=self.directory) as temporary:
            root = Path(temporary)
            for path, content in context_files.items():
                target = root.joinpath(*path.split("/"))
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
            args = ["build", "--network", network, "--file", str(root.joinpath(*dockerfile_path[len(context_dir):].split("/"))),
                    "--tag", tag, "--label", "sandbox-runner=1", "--label", f"sandbox-job={self.directory.name}",
                    "--memory", f"{app.memory_mb}m", "--memory-swap", f"{app.memory_mb}m",
                    "--cpu-period", "100000", "--cpu-quota", str(int(app.cpus * 100000)), "--force-rm"]
            if build.target:
                args += ["--target", build.target]
            for key, value in {**self.runtime_proxy_environment, **build.args}.items():
                args += ["--build-arg", f"{key}={value}"]
            args.append(str(root))
            self.run(args, f"{app.name}-image-build", timeout=min(1800, self.profile.timeout))
        return self.resolve_image(tag)

    def _write_overlays(self, container: str, app: Application) -> None:
        """Render planned configuration values into the container copy of each file. The snapshot stays unchanged."""
        from platform.config_overlay import apply_overlays
        grouped: dict[str, list[tuple[str, str]]] = {}
        for overlay in self.profile.overlays:
            if overlay.target == app.name:
                grouped.setdefault(overlay.path, []).append((overlay.key, overlay.value))
        if not grouped:
            return
        rendered = {}
        for path, entries in grouped.items():
            try:
                rendered[path] = apply_overlays(self.source_files.get(path, b""), path, entries)
            except RunnerError as error:
                raise ExecutionFailure("setup_failure", f"Configuration overlay for {path} failed: {error}") from None
        self.run(["cp", "-a", "-", container + ":/work"], f"{app.name}-config-overlay", content=source_archive(rendered, app.user))

    def _seed_service(self, container: str, service_name: str) -> None:
        """Load planned fixture files into an emulated service with its own local client."""
        from platform.service_resources import seed_request
        seeds = [item for item in self.profile.seeds if item["target"] == service_name]
        if not seeds:
            return
        files = {}
        for index, seed in enumerate(seeds):
            content = self.source_files.get(seed["path"])
            if content is None:
                raise ExecutionFailure("setup_failure", f"The seed file {seed['path']} is not in the prepared source.")
            files[f"{index:02d}-{seed['path'].rsplit('/', 1)[-1]}"] = content
        self.run(["exec", container, "mkdir", "-p", "/tmp/sandbox-seed"], f"{service_name}-seed", timeout=30)
        self.run(["cp", "-a", "-", f"{container}:/tmp/sandbox-seed"], f"{service_name}-seed", content=_files_archive(files, "10001:10001"))
        for name, seed in zip(files, seeds):
            try:
                argv = seed_request(seed, f"/tmp/sandbox-seed/{name}")
            except ValueError as error:
                raise ExecutionFailure("setup_failure", str(error)) from None
            result = self.run(["exec", container, *argv], f"{service_name}-seed", check=False, timeout=600)
            if result.exit_code:
                raise ExecutionFailure("setup_failure", f"Loading {seed['path']} into {service_name} failed (exit {result.exit_code}): {result.log[-400:]}")

    def _create_service_resources(self, container: str, service_name: str) -> None:
        """Create named resources the source uses inside an emulated service."""
        resources = [item for item in self.profile.data.get("service_resources") or [] if item.get("service") == service_name]
        for item in resources:
            request = resource_request(item["service"], item["name"])
            if request["kind"] == "exec":
                result = self.run(["exec", container, *request["argv"]], f"{service_name}-resource", check=False, timeout=30)
                output = result.output.lower()
                if result.exit_code and "already exists" not in output and "duplicate" not in output:
                    raise ExecutionFailure("setup_failure", f"Could not create {item['label']} {item['name']} in {service_name}: {result.output[-300:]}")
                continue
            status = self._http_in_container(container, request, f"{service_name}-resource")
            if status not in {200, 201, 202, 204, 409}:
                raise ExecutionFailure("setup_failure", f"Could not create {item['label']} {item['name']} in {service_name}: HTTP {status}.")

    def _http_in_container(self, container: str, request: dict, stage: str) -> int:
        script = (
            "const http=require('http');"
            "const headers=JSON.parse(process.env.SANDBOX_HEADERS||'{}');"
            "const req=http.request({hostname:'127.0.0.1',port:Number(process.env.SANDBOX_PORT),"
            "path:process.env.SANDBOX_PATH,method:process.env.SANDBOX_METHOD,headers},"
            "res=>{res.resume();res.on('end',()=>console.log(res.statusCode));});"
            "req.on('error',error=>{console.error(error.message);process.exit(1);});"
            "if(process.env.SANDBOX_BODY) req.write(process.env.SANDBOX_BODY); req.end();"
        )
        result = self.run(
            ["exec", "-e", "SANDBOX_PORT=" + str(request["port"]), "-e", "SANDBOX_PATH=" + request["path"],
             "-e", "SANDBOX_METHOD=" + request["method"], "-e", "SANDBOX_HEADERS=" + json.dumps(request["headers"]),
             "-e", "SANDBOX_BODY=" + request.get("body", ""), container, "node", "-e", script],
            stage, check=False, timeout=30)
        if result.exit_code:
            raise ExecutionFailure("setup_failure", f"The emulator could not create a resource: {result.output[-300:]}")
        line = next((item for item in reversed(result.output.splitlines()) if item.strip().isdigit()), "")
        return int(line) if line else 0

    def _is_running(self, container: str) -> bool:
        state = self.run(["inspect", "--format", "{{.State.Running}}", container], "container-state", check=False)
        return state.exit_code == 0 and state.output.strip() == "true"

    def _log_tail(self, container: str) -> str:
        log = self.run(["logs", "--tail", "20", container], "container-log", check=False).output
        line = next((item.strip() for item in reversed(log.splitlines()) if item.strip()), "container exited")
        return line[:300]

    def _denied_write(self, container: str) -> bool:
        log = self.run(["logs", "--tail", "40", container], "container-log", check=False).output
        return "EACCES" in log or "permission denied" in log.lower()

    def _writable_command(self, container: str, command: tuple[str, ...]) -> tuple[str, ...] | None:
        """If a non-root process was denied a directory named in its command, retry that directory as /tmp."""
        if not command or not self._denied_write(container):
            return None
        log = self.run(["logs", "--tail", "40", container], "container-log", check=False).output
        matches = [arg for arg in command if len(arg) > 1 and arg.startswith("/") and arg in log and arg != "/tmp"]
        if not matches:
            return None
        target = max(matches, key=len)
        rewritten = tuple("/tmp" if item == target else item for item in command)
        return None if rewritten == command else rewritten

    def _probe_host(self, container: str) -> str:
        """Container DNS names cannot exceed a 63-character label."""
        if container in self.probe_hosts:
            return self.probe_hosts[container]
        if len(container) <= 63 and container.replace("-", "").isalnum() and "-" not in {container[0], container[-1]}:
            self.probe_hosts[container] = container
            return container
        networks = json.loads(self.run(["inspect", "--format", "{{json .NetworkSettings.Networks}}", container], "container-address").output)
        if isinstance(networks, dict):
            for data in networks.values():
                address = data.get("IPAddress") if isinstance(data, dict) else None
                if address:
                    host = str(ipaddress.IPv4Address(address))
                    self.probe_hosts[container] = host
                    return host
        raise ExecutionFailure("setup_failure", "The readiness check could not find the container address.")

    def _start_workdir(self, container: str, app: Application) -> str:
        """Use the repository root when the start file is not inside the component directory."""
        launch = self.launches.get(app.name)
        if launch and launch.get("workdir"):
            return launch["workdir"]
        base = PurePosixPath("/work/source") / app.application_dir
        parts = PurePosixPath(app.application_dir).parts
        repository = PurePosixPath("/work/source/repositories") / parts[1] if len(parts) >= 2 and parts[0] == "repositories" else base
        for token in app.start:
            if not isinstance(token, str) or token.startswith("-") or token in {"python", "python3", "node", "nodejs"}:
                continue
            if not (token.endswith((".py", ".js", ".mjs", ".cjs", ".ts")) or "/" in token):
                continue
            if self._file_exists(container, str(base / token)):
                return str(base)
            if repository != base and self._file_exists(container, str(repository / token)):
                return str(repository)
        return str(base)

    def _file_exists(self, container: str, path: str) -> bool:
        result = self.run(["exec", container, "sh", "-c", "test -f " + shlex.quote(path)], "start-path", timeout=10, check=False)
        return result.exit_code == 0

    def _main_alive(self, container: str) -> bool | None:
        result = self.run(["exec", container, "sh", "-c", 'kill -0 "$(cat /tmp/sandbox-main.pid)"'],
                          "main-process", timeout=5, check=False)
        if result.exit_code == 0:
            return True
        if "No such file" in result.output:
            return None
        return False

    def _log_mark(self, container: str) -> str:
        return self.run(["logs", "--tail", "30", container], "container-log", check=False).output

    @staticmethod
    def _http_probe_script(host: str, port: int, path: str) -> str:
        """A plain GET over bash /dev/tcp from the proxy container; prints the HTTP status line."""
        safe_path = path.replace("\\", "%5C").replace("'", "%27").replace("%", "%%")
        request = f"GET {safe_path} HTTP/1.1\\r\\nHost: {host}\\r\\nUser-Agent: sandbox-readiness\\r\\nConnection: close\\r\\n\\r\\n"
        return (f"exec 3<>/dev/tcp/{host}/{port}; printf '{request}' >&3; "
                "IFS= read -r -t 8 status <&3; exec 3>&-; printf '%s\\n' \"$status\"")

    @staticmethod
    def _http_status(output: str) -> int | None:
        match = re.search(r"^HTTP/\d(?:\.\d)?\s+(\d{3})", output.strip(), re.M)
        return int(match.group(1)) if match else None

    def _warm_start(self, container: str, app: Application) -> None:
        """Run the start command once so first-start downloads are saved in the prepared image."""
        port = next((item.port for item in app.readiness if item.probe in {"tcp", "http"} and item.port), None)
        if port is None:
            return
        workdir = self._start_workdir(container, app)
        self.run(["exec", "-d", "--workdir", workdir, container, "sh", "-c", self._start_script(app)], f"{app.name}-warm")
        deadline = time.monotonic() + min(300, getattr(self.profile, "timeout", 300))
        while time.monotonic() < deadline:
            probe = self.run(["exec", container, "bash", "-c", f"exec 3<>/dev/tcp/127.0.0.1/{port}"],
                             f"{app.name}-warm-ready", timeout=5, check=False)
            if probe.exit_code == 0 or self._main_alive(container) is False or "not found" in probe.output:
                break
            if self.cancel.wait(2):
                break
        self.run(["exec", container, "sh", "-c", 'kill "$(cat /tmp/sandbox-main.pid)" 2>/dev/null || true'],
                 f"{app.name}-warm-stop", timeout=10, check=False)

    def wait_ready(self, container: str, command: Command, stage: str, *, app: Application | None = None) -> None:
        started = time.monotonic()
        deadline = started + command.timeout
        cap = started + min(max(command.timeout, 300), getattr(self.profile, "timeout", command.timeout))
        last_mark = None
        last_growth = started
        while True:
            remaining = max(1, int(min(deadline, cap) - time.monotonic()))
            if command.probe in {"tcp", "http"}:
                if self.probe_container is None or container not in self.containers:
                    raise ExecutionFailure("setup_failure", f"{command.probe.upper()} readiness requires an owned target and the platform probe container.")
                host = self._probe_host(container)
                if command.probe == "tcp":
                    script = f"exec 3<>/dev/tcp/{host}/{command.port}"
                else:
                    script = self._http_probe_script(host, command.port, command.path)
                try:
                    ready = self.run(["exec", self.probe_container, "bash", "-c", script], stage, timeout=min(remaining, 10), check=False)
                except ExecutionFailure as error:
                    if error.kind != "timeout":
                        raise
                    ready = ExecResult(1, "")
                if command.probe == "http" and ready.exit_code == 0:
                    code = self._http_status(ready.output)
                    ready = ExecResult(0 if code is not None and command.accepts(code) else 1, ready.log)
                if ready.exit_code and app is not None and self._main_alive(container) is False:
                    raise ExecutionFailure("setup_failure", f"{stage} stopped before it was ready: {self._log_tail(container)}")
                if ready.exit_code and not self._is_running(container):
                    raise ExecutionFailure("setup_failure", f"{stage} stopped before it was ready: {self._log_tail(container)}")
            elif command.probe == "process":
                state = self.run(["inspect", "--format", "{{json .State}}", container], stage, timeout=remaining)
                data = json.loads(state.output)
                ready = ExecResult(0 if data.get("Running") and not data.get("OOMKilled") else 1, "")
                if ready.exit_code == 0 and app is not None:
                    ready = self.run(["exec", container, "sh", "-c", 'kill -0 "$(cat /tmp/sandbox-main.pid)"'],
                                     stage, timeout=remaining, check=False)
            else:
                ready = self.execute(container, Command(command.argv, remaining, command.directory), stage, check=False, app=app)
            if ready.exit_code == 0:
                return
            now = time.monotonic()
            if app is not None:
                mark = self._log_mark(container)
                if mark != last_mark:
                    last_mark = mark
                    last_growth = now
            if now >= deadline:
                if app is not None and now < cap and now - last_growth < 30 and self._main_alive(container) is True:
                    deadline = min(now + 30, cap)
                    continue
                raise ExecutionFailure("setup_failure", f"{stage} did not become ready. {self._log_tail(container)}")
            if self.cancel.wait(0.25):
                raise ExecutionFailure("cancelled", "The job was cancelled.")

    @contextmanager
    def stack(self, prepared: dict[str, tuple[str, str]], paths: list[str]) -> Iterator[RunningStack]:
        network = self.network("manual")
        stack = RunningStack(network)
        profile = self.profile
        services = {item.name: item for item in profile.services}
        applications = {item.name: item for item in profile.applications}
        try:
            seen_ports = set()
            for app in profile.applications:
                for port in app.ports:
                    if port.container_port in seen_ports:
                        raise ExecutionFailure("setup_failure", f"Port {port.container_port} is already used by another application.")
                    seen_ports.add(port.container_port)
            self.enable_runtime_network(stack)
            for name in profile.startup_order:
                if name in services:
                    service = services[name]
                    command = service.command
                    workdir = None
                    for attempt in range(2):
                        mock_files = self.profile.mock_files.get(service.name)
                        seeded = ({f"{MOCK_MAPPINGS_DIR.removeprefix('/tmp/')}/{file}": content for file, content in mock_files.items()}
                                  if mock_files else None)
                        container = self.start(self.resolve_image(service.image), network, service.name,
                                               user=None if service.fidelity == "emulated" else service.user,
                                               memory_mb=service.memory_mb, cpus=service.cpus,
                                               environment=service.environment | self.runtime_proxy_environment,
                                               command=command, workdir=workdir,
                                               allow_user_switch=service.fidelity == "emulated",
                                               files=seeded, files_root="/tmp")
                        stack.containers.add(container)
                        try:
                            self.wait_ready(container, service.readiness, f"{name}-ready")
                            self._create_service_resources(container, service.name)
                            self._seed_service(container, service.name)
                            break
                        except ExecutionFailure:
                            rewritten = self._writable_command(container, command) if attempt == 0 else None
                            denied = attempt == 0 and rewritten is None and self._denied_write(container)
                            self.remove_containers({container})
                            stack.containers.discard(container)
                            if rewritten:
                                command = rewritten
                                continue
                            if denied:
                                workdir = "/tmp"
                                continue
                            raise
                    continue
                app = applications[name]
                image, fingerprint = prepared[name]
                container = self.application(app, image, network, publish=True)
                stack.containers.add(container)
                stack.applications[name] = container
                self.assert_integrity(container, paths, fingerprint)
                self._write_overlays(container, app)
                for command in app.build:
                    self.execute(container, command, f"{name}-build", app=app)
                for command in app.seed:
                    self.execute(container, command, f"{name}-seed", app=app)
                script = self._start_script(app)
                self.run(["exec", "-d", "--workdir", self._start_workdir(container, app),
                          container, "sh", "-c", script], f"{name}-start")
                for command in app.readiness:
                    self.wait_ready(container, command, f"{name}-ready", app=app)
                self.assert_integrity(container, paths, fingerprint)
            self.expose(stack)
            yield stack
        finally:
            try:
                self.export_recordings(stack)
                self.collect_diagnostics(stack.containers, "manual")
            finally:
                self.remove_containers(stack.containers)
                self.remove_network(network)
                for extra in sorted(stack.extra_networks):
                    self.remove_network(extra)
                self.runtime_proxy_environment = {}
                self.probe_container = None

    def export_recordings(self, stack: RunningStack) -> None:
        """Copy recorded WireMock mappings out of record-mode mock containers into the session report."""
        from platform.mocks import RECORDINGS_FLAG
        for service in self.profile.services:
            if service.fidelity != "mocked" or RECORDINGS_FLAG not in service.environment.get("WIREMOCK_OPTIONS", ""):
                continue
            container = next((name for name in stack.containers if f"-{service.name}-" in name), None)
            if container is None:
                continue
            destination = self.directory / "recordings" / service.name
            destination.mkdir(parents=True, exist_ok=True)
            result = self.run(["cp", f"{container}:{MOCK_MAPPINGS_DIR}/.", str(destination)], f"{service.name}-recordings", check=False, diagnostic=True)
            if result.exit_code:
                self.diagnostic_errors.append(f"Recordings for {service.name} were not exported: {result.log[-300:]}")
                continue
            # Seeded pack files are platform output, not recordings; keep only what WireMock wrote.
            for path in destination.glob("*.json"):
                if path.name[:3] in {"00-", "01-", "10-", "90-"}:
                    path.unlink()

    @staticmethod
    def require_running(containers: set[str], states: dict[str, dict]) -> None:
        for container in containers:
            data = states.get(container)
            if not isinstance(data, dict):
                raise ExecutionFailure("setup_failure", "Could not verify a required container's state. Inspect diagnostics.json.")
            if data.get("OOMKilled") or not data.get("Running"):
                raise ExecutionFailure("setup_failure", "A required container stopped or ran out of memory.")

    def collect_diagnostics(self, containers: set[str], label: str) -> dict[str, dict]:
        states: dict[str, dict] = {}
        for container in sorted(containers):
            for kind, args in (("log", ["logs", container]), ("state", ["inspect", "--format", "{{json .State}}", container])):
                stage = f"{label}-{container}-{kind}"
                try:
                    result = self.run(args, stage, timeout=10, diagnostic=True)
                    if kind == "state":
                        states[container] = json.loads(result.output)
                except (RunnerError, OSError, ValueError) as exc:
                    self.diagnostic_errors.append(redact(f"{stage}: {exc}", self.secrets))
        if containers:
            (self.directory / "diagnostics.json").write_text(json.dumps({"errors": self.diagnostic_errors,
                "max_bytes_per_capture": 256 * 1024, "max_seconds_per_capture": 10}, indent=2), encoding="utf-8")
        return states

    def _cleanup_command(self, args: list[str]) -> bool:
        try:
            result = subprocess.run(["podman", *args], capture_output=True, timeout=30, check=False)
            if result.returncode:
                self.cleanup_errors.append(redact(result.stderr.decode("utf-8", errors="replace")[:2000], self.secrets))
            return result.returncode == 0
        except (OSError, subprocess.TimeoutExpired) as exc:
            self.cleanup_errors.append(type(exc).__name__)
            return False

    def remove_containers(self, names: set[str]) -> None:
        if names and self._cleanup_command(["rm", "-f", "-v", *sorted(names)]):
            self.containers.difference_update(names)

    def remove_network(self, name: str) -> None:
        if self._cleanup_command(["network", "rm", name]):
            self.networks.discard(name)

    def cleanup(self) -> None:
        try:
            self.collect_diagnostics(set(self.containers), "cleanup")
        except OSError as exc:
            self.cleanup_errors.append(f"Could not save final diagnostics: {type(exc).__name__}")
        self.remove_containers(set(self.containers))
        for name in sorted(self.networks):
            self.remove_network(name)
        for name in sorted(self.images):
            if self._cleanup_command(["image", "rm", name]):
                self.images.discard(name)
        (self.directory / "cleanup.json").write_text(json.dumps({"containers_remaining": sorted(self.containers),
            "networks_remaining": sorted(self.networks), "images_remaining": sorted(self.images),
            "errors": self.cleanup_errors}, indent=2), encoding="utf-8")
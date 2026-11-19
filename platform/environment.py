"""Docker-only execution of reviewed plans, with no host source mounts."""

import io
import hashlib
import json
import math
import os
import shlex
import subprocess
import tarfile
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from platform import ROOT
from platform.change_policy import is_check_path, path_matches, protected_from_command
from platform.profile import Command, ProjectProfile
from platform.redact import redact
from platform.errors import RunnerError


@dataclass(frozen=True)
class ExecResult:
    exit_code: int
    log: str


def access_image() -> str:
    directory = ROOT / "containers"
    digest = hashlib.sha256((directory / "runtime.Dockerfile").read_bytes() + (directory / "access.py").read_bytes()).hexdigest()
    return "simulator-access:" + digest[:20]


class ExecutionFailure(RunnerError):
    def __init__(self, kind: str, detail: str):
        super().__init__(detail)
        self.kind = kind


def source_archive(files: dict[str, bytes], user: str) -> bytes:
    buffer = io.BytesIO()
    uid, gid = (int(part) for part in user.split(":"))
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        directories = {"source"}
        for name in files:
            parent = PurePosixPath("source") / PurePosixPath(name).parent
            directories.update(str(item) for item in (parent, *parent.parents) if str(item) != ".")
        for name in sorted(directories, key=lambda item: (item.count("/"), item)):
            entry = tarfile.TarInfo(name)
            entry.type = tarfile.DIRTYPE
            entry.mode, entry.uid, entry.gid = 0o755, uid, gid
            archive.addfile(entry)
        for name, content in sorted(files.items()):
            entry = tarfile.TarInfo("source/" + name)
            entry.size, entry.uid, entry.gid = len(content), uid, gid
            entry.mode = 0o644
            archive.addfile(entry, io.BytesIO(content))
    return buffer.getvalue()


def protected_files(files: dict[str, bytes], profile: ProjectProfile) -> list[str]:
    prefix = PurePosixPath(profile.application_dir)
    command_paths = {str(prefix / path) for path in protected_from_command(list(profile.start))}
    for command in profile.readiness:
        command_paths.update(str(prefix / command.directory / path) for path in protected_from_command(list(command.argv)))
    protected = [path for path in files if is_check_path(path) or path_matches(path, profile.protected) or path_matches(path, command_paths)]
    if not protected:
        raise ExecutionFailure("needs_information", "No protected startup/configuration files matched this source snapshot.")
    return sorted(protected)


class DockerEnvironment:
    def __init__(self, profile: ProjectProfile, directory: Path, cancel: threading.Event | None = None,
                 *, expires_at: float | None = None):
        self.profile = profile
        self.directory = directory
        self.cancel = cancel or threading.Event()
        self.prefix = "sandbox-runner-" + uuid.uuid4().hex[:16]
        self.expires_at = expires_at if expires_at is not None else time.time() + profile.session_seconds
        self.deadline = time.monotonic() + min(profile.timeout, self.expires_at - time.time())
        self.containers: set[str] = set()
        self.networks: set[str] = set()
        self.images: set[str] = set()
        self.roles: dict[str, str] = {}
        self.resolved_images: dict[str, str] = {}
        self.cleanup_errors: list[str] = []
        self.diagnostic_errors: list[str] = []
        self.command_index = 0
        self.log_bytes = 0
        self.secrets = [value for value in profile.environment.values() if value]
        self.secrets.extend(value for service in profile.services for value in service.environment.values() if value)

    def save_resources(self) -> None:
        record = {"containers": sorted(self.containers), "networks": sorted(self.networks),
                  "images": sorted(self.images), "roles": self.roles, "expires_at": self.expires_at}
        temporary = self.directory / "resources.tmp"
        temporary.write_text(json.dumps(record, indent=2), encoding="utf-8")
        temporary.replace(self.directory / "resources.json")

    def remaining_lifetime(self) -> int:
        remaining = math.ceil(self.expires_at - time.time())
        if remaining <= 0:
            raise ExecutionFailure("expired", "The manual session reached its expiry time.")
        return remaining

    def enter_manual_phase(self) -> None:
        self.deadline = time.monotonic() + self.remaining_lifetime()

    def __enter__(self) -> "DockerEnvironment":
        self.directory.mkdir(parents=True, exist_ok=True)
        return self

    def __exit__(self, exc_type, exc, traceback) -> bool:
        self.cleanup()
        return False

    def run(self, args: list[str], stage: str, *, timeout: int = 120, check: bool = True, content: bytes | None = None,
            diagnostic: bool = False) -> ExecResult:
        started = time.monotonic()
        if self.cancel.is_set() and not diagnostic:
            raise ExecutionFailure("cancelled", "The session was stopped.")
        remaining = min(timeout, 10) if diagnostic else min(timeout, self.deadline - time.monotonic())
        if remaining <= 0:
            raise ExecutionFailure("timeout", "The environment operation exceeded its time limit.")
        available = 256 * 1024 if diagnostic else self.profile.log_limit_mb * 1024 * 1024 - self.log_bytes
        if available <= 0:
            raise ExecutionFailure("output_limit", "The session exceeded its captured-output limit.")
        try:
            process = subprocess.Popen(["docker", *args], stdin=subprocess.PIPE if content is not None else subprocess.DEVNULL,
                                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                       creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        except OSError as exc:
            raise ExecutionFailure("setup_failure", "Docker could not be started. Check installation and PATH.") from exc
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
                    failure = ExecutionFailure("cancelled", "The session was stopped.")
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
        log = redact(captured.decode("utf-8", errors="replace"), self.secrets)
        self.command_index += 1
        log_file = f"{self.command_index:03d}-{stage}.log"
        (self.directory / log_file).write_text(log, encoding="utf-8")
        outcome = "output_limit" if exceeded.is_set() else failure.kind if failure else "completed"
        if reader.is_alive() or (writer and writer.is_alive()):
            outcome = "io_failure"
        step = {"stage": stage, "outcome": outcome, "exit_code": process.returncode,
                "duration_seconds": round(time.monotonic() - started, 3), "log": log_file,
                "diagnostic": diagnostic}
        with (self.directory / "steps.jsonl").open("a", encoding="utf-8") as journal:
            journal.write(json.dumps(step) + "\n")
        if reader.is_alive() or (writer and writer.is_alive()):
            raise ExecutionFailure("setup_failure", "Docker I/O did not terminate cleanly.")
        if exceeded.is_set():
            raise ExecutionFailure("output_limit", "Captured output reached its limit; the capture is incomplete.")
        if failure:
            raise failure
        result = ExecResult(process.returncode, log)
        if check and result.exit_code:
            raise ExecutionFailure("setup_failure", f"{stage} failed (exit {result.exit_code}): {log[-2000:]}")
        return result

    def resolve_image(self, image: str) -> str:
        if image not in self.resolved_images:
            result = self.run(["image", "inspect", "--format", "{{.Id}}", image], "image-inspect", check=False)
            if result.exit_code:
                self.run(["pull", image], "image-pull", timeout=600)
                result = self.run(["image", "inspect", "--format", "{{.Id}}", image], "image-inspect")
            identity = result.log.strip()
            if not identity.startswith("sha256:") or len(identity) != 71:
                raise ExecutionFailure("setup_failure", "Docker did not return a valid image identity.")
            self.resolved_images[image] = identity
        return self.resolved_images[image]

    def network(self, phase: str, *, internal: bool = True) -> str:
        name = f"{self.prefix}-{phase}"
        self.networks.update({name})
        self.save_resources()
        arguments = ["network", "create", "--label", "sandbox-runner=1",
                     "--label", f"simulator-session={self.directory.name}", name]
        if internal:
            arguments.insert(2, "--internal")
        self.run(arguments, "network-create")
        return name

    def start(self, image: str, network: str, alias: str, *, user: str, memory_mb: int, cpus: float,
              environment: dict[str, str], command: tuple[str, ...] = (), application: bool = False,
              publish: bool = False) -> str:
        name = f"{self.prefix}-{alias}-{uuid.uuid4().hex[:6]}"
        self.containers.add(name)
        self.roles[alias] = name
        self.save_resources()
        args = ["run", "-d", "--name", name, "--label", "sandbox-runner=1",
            "--label", f"simulator-session={self.directory.name}", "--network", network,
                "--user", user, "--memory", f"{memory_mb}m", "--memory-swap", f"{memory_mb}m",
                "--cpus", str(cpus), "--pids-limit", "256", "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges:true", "--init",
                "--log-driver", "local", "--log-opt", f"max-size={self.profile.log_limit_mb}m", "--log-opt", "max-file=2"]
        if network not in {"none", "bridge"}:
            args += ["--network-alias", alias]
        if application:
            args += ["--workdir", "/work", "--entrypoint", "sleep", "--env", "HOME=/tmp"]
        if publish:
            if alias != "access":
                raise ExecutionFailure("setup_failure", "Only the trusted local access gateway can publish ports.")
            for index, endpoint in enumerate(self.profile.endpoints):
                args += ["--publish", f"127.0.0.1:{endpoint.host_port or ''}:{18080 + index}/tcp"]
        for key, value in environment.items():
            args += ["--env", f"{key}={value}"]
        lifetime = str(self.remaining_lifetime())
        if application:
            args += [image, lifetime]
        else:
            configuration = self.run(["image", "inspect", "--format", "[{{json .Config.Entrypoint}},{{json .Config.Cmd}}]", image], "service-command")
            entrypoint, default_command = json.loads(configuration.log)
            command = tuple(entrypoint or ()) + (command or tuple(default_command or ()))
            if not command:
                raise ExecutionFailure("needs_information", f"Service {alias} has no startup command.")
            timer = ('duration="$1"; shift; "$@" & application_pid=$!; '
                     '(sleep "$duration"; kill -TERM "$application_pid" 2>/dev/null; '
                     'sleep 5; kill -KILL "$application_pid" 2>/dev/null) & timer_pid=$!; '
                     'wait "$application_pid"; status=$?; kill "$timer_pid" 2>/dev/null; exit "$status"')
            args += ["--entrypoint", "sh", image, "-c", timer, "session-timer", lifetime, *command]
        self.run(args, "container-start")
        return name

    def application(self, image: str, network: str) -> str:
        profile = self.profile
        return self.start(image, network, "application", user=profile.user, memory_mb=profile.memory_mb,
                          cpus=profile.cpus, environment=profile.environment, application=True)

    def ensure_access_image(self) -> str:
        image = access_image()
        result = self.run(["image", "inspect", "--format", "{{.Id}}", image], "access-image-inspect", check=False)
        if result.exit_code:
            self.run(["build", "--network=none", "--label", "simulator-component=access",
                      "-f", str(ROOT / "containers" / "runtime.Dockerfile"), "-t", image,
                      "-t", "simulator-runtime:local", str(ROOT / "containers")], "access-image-build", timeout=600)
        return self.resolve_image(image)

    def access(self, network: str, label: str) -> str:
        mappings = [{"listen": 18080 + index, "target": endpoint.target, "port": endpoint.container_port}
                    for index, endpoint in enumerate(self.profile.endpoints)]
        access_network = self.network(label + "-access", internal=False)
        command = ("python", "-I", "-u", "/opt/simulator/access.py", str(self.remaining_lifetime()), json.dumps(mappings))
        gateway = self.start(self.ensure_access_image(), access_network, "access", user="10001:10001",
                             memory_mb=64, cpus=0.25, environment={}, command=command, publish=True)
        self.run(["network", "connect", network, gateway], "access-network-connect")
        probe = "import socket; " + "; ".join(f"socket.create_connection(('127.0.0.1', {mapping['listen']}), 2).close()" for mapping in mappings)
        self.wait_ready(gateway, Command(("python", "-I", "-c", probe), 15), "access-ready", service=True)
        return gateway

    def execute(self, container: str, command: Command, stage: str, *, check: bool = True, service: bool = False) -> ExecResult:
        directory = "/" if service else str(PurePosixPath("/work/source") / self.profile.application_dir / command.directory)
        return self.run(["exec", "--workdir", directory, container, *command.argv], stage, timeout=command.timeout, check=check)

    def fingerprint(self, container: str, paths: list[str]) -> str:
        results = []
        for offset in range(0, len(paths), 64):
            batch = paths[offset:offset + 64]
            result = self.run(["exec", "--workdir", "/work/source", container, "sha256sum", "--", *batch], "check-integrity")
            results.append(result.log)
        return "".join(results)

    def assert_integrity(self, container: str, paths: list[str], fingerprint: str) -> None:
        if self.fingerprint(container, paths) != fingerprint:
            raise ExecutionFailure("integrity_failure", "A protected check or configuration file changed during execution.")

    def prepare(self, files: dict[str, bytes], protected: list[str]) -> tuple[str, str]:
        profile = self.profile
        self.ensure_access_image()
        identity = self.resolve_image(profile.image)
        for service in profile.services:
            self.resolve_image(service.image)
        container = self.application(identity, "bridge" if profile.install_network else "none")
        self.run(["cp", "-a", "-", container + ":/work"], "source-copy", content=source_archive(files, profile.user))
        self.execute(container, Command(("sh", "-c", "command -v sha256sum")), "toolchain-check")
        fingerprint = self.fingerprint(container, protected)
        for command in profile.install:
            self.execute(container, command, "install")
        self.execute(container, Command(("sh", "-c", "command -v " + shlex.quote(profile.start[0]))), "startup-preflight")
        self.assert_integrity(container, protected, fingerprint)
        image = f"{self.prefix}-prepared:local"
        self.images.add(image)
        self.save_resources()
        self.run(["commit", "--change", f"LABEL simulator-session={self.directory.name}",
              "--change", "LABEL sandbox-runner=1", container, image], "prepare-image", timeout=120)
        identity = self.resolve_image(image)
        self.remove_containers({container})
        return identity, fingerprint

    def wait_ready(self, container: str, command: Command, stage: str, *, service: bool = False) -> None:
        deadline = time.monotonic() + command.timeout
        while True:
            remaining = max(1, int(deadline - time.monotonic()))
            ready = self.execute(container, Command(command.argv, remaining, command.directory), stage, check=False, service=service)
            if ready.exit_code == 0:
                return
            if time.monotonic() >= deadline:
                raise ExecutionFailure("setup_failure", f"{stage} did not become ready.")
            if self.cancel.wait(0.25):
                raise ExecutionFailure("cancelled", "The session was stopped.")

    def start_runtime(self, label: str, image: str, paths: list[str], fingerprint: str) -> dict:
        network = self.network(label)
        phase_containers: set[str] = set()
        profile = self.profile
        try:
            for service in profile.services:
                container = self.start(self.resolve_image(service.image), network, service.name, user=service.user,
                                       memory_mb=service.memory_mb, cpus=service.cpus, environment=service.environment,
                                       command=service.command)
                phase_containers.add(container)
                self.wait_ready(container, service.readiness, f"{label}-{service.name}-ready", service=True)
            application = self.application(image, network)
            phase_containers.add(application)
            self.assert_integrity(application, paths, fingerprint)
            for command in profile.build:
                self.execute(application, command, f"{label}-build")
            for command in profile.seed:
                self.execute(application, command, f"{label}-seed")
            script = (shlex.join(profile.start) + " > /proc/1/fd/1 2>&1; "
                      "status=$?; printf '%s' \"$status\" > /tmp/simulator-application-exit")
            self.run(["exec", "-d", "--workdir", str(PurePosixPath("/work/source") / profile.application_dir), application,
                      "sh", "-c", script], f"{label}-application-start")
            for command in profile.readiness:
                self.wait_ready(application, command, f"{label}-application-ready")
            self.assert_integrity(application, paths, fingerprint)
            phase_containers.add(self.access(network, label))
            self.check_health()
            return {"containers": dict(self.roles), "endpoints": self.endpoints()}
        except BaseException:
            try:
                self.collect_diagnostics(phase_containers, label)
            finally:
                self.remove_containers(phase_containers)
                self.remove_network(network)
            raise

    def endpoints(self) -> list[dict]:
        result = []
        container = self.roles["access"]
        ports = json.loads(self.run(["inspect", "--format", "{{json .NetworkSettings.Ports}}", container], "endpoint-inspect").log)
        for index, endpoint in enumerate(self.profile.endpoints):
            bindings = ports.get(f"{18080 + index}/tcp") or []
            if len(bindings) != 1 or bindings[0].get("HostIp") != "127.0.0.1":
                raise ExecutionFailure("setup_failure", "Docker did not publish the reviewed endpoint on IPv4 localhost only.")
            port = int(bindings[0]["HostPort"])
            if not 1024 <= port <= 65535:
                raise ExecutionFailure("setup_failure", "Docker returned an invalid host port.")
            result.append({"name": endpoint.name, "target": endpoint.target, "protocol": endpoint.protocol,
                           "container_port": endpoint.container_port, "host_port": port,
                           "url": f"{endpoint.protocol}://127.0.0.1:{port}"})
        return result

    def check_health(self) -> None:
        for container in self.roles.values():
            state = json.loads(self.run(["inspect", "--format", "{{json .State}}", container], "health-state").log)
            if not state.get("Running") or state.get("OOMKilled"):
                raise ExecutionFailure("unhealthy", "A required container stopped or ran out of memory; inspect the evidence.")
        application = self.roles.get("application")
        if application:
            result = self.run(["exec", application, "sh", "-c", "test ! -f /tmp/simulator-application-exit"], "application-health", check=False)
            if result.exit_code:
                raise ExecutionFailure("unhealthy", "The application startup process exited; it must stay in the foreground.")

    def stop_runtime(self, label: str) -> None:
        self.collect_diagnostics(set(self.containers), label)
        self.remove_containers(set(self.containers))
        for network in sorted(self.networks):
            self.remove_network(network)
        if self.containers or self.networks:
            raise ExecutionFailure("cleanup_failure", "Runtime cleanup failed; reset was not started.")

    def collect_diagnostics(self, containers: set[str], label: str) -> dict[str, dict]:
        states: dict[str, dict] = {}
        for container in sorted(containers):
            for kind, args in (("log", ["logs", container]), ("state", ["inspect", "--format", "{{json .State}}", container])):
                stage = f"{label}-{container}-{kind}"
                try:
                    result = self.run(args, stage, timeout=10, diagnostic=True)
                    if kind == "state":
                        states[container] = json.loads(result.log)
                except (RunnerError, OSError, ValueError) as exc:
                    self.diagnostic_errors.append(redact(f"{stage}: {exc}", self.secrets))
        if containers:
            (self.directory / "diagnostics.json").write_text(json.dumps({"errors": self.diagnostic_errors,
                "max_bytes_per_capture": 256 * 1024, "max_seconds_per_capture": 10}, indent=2), encoding="utf-8")
        return states

    def _cleanup_command(self, args: list[str]) -> bool:
        try:
            result = subprocess.run(["docker", *args], capture_output=True, timeout=30, check=False,
                                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
            if result.returncode:
                self.cleanup_errors.append(redact(result.stderr.decode("utf-8", errors="replace")[:2000], self.secrets))
            return result.returncode == 0
        except (OSError, subprocess.TimeoutExpired) as exc:
            self.cleanup_errors.append(type(exc).__name__)
            return False

    def remove_containers(self, names: set[str]) -> None:
        if names and self._cleanup_command(["rm", "-f", "-v", *sorted(names)]):
            self.containers.difference_update(names)
            self.roles = {role: container for role, container in self.roles.items() if container not in names}
            self.save_resources()

    def remove_network(self, name: str) -> None:
        if self._cleanup_command(["network", "rm", name]):
            self.networks.discard(name)
            self.save_resources()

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
        self.save_resources()
        (self.directory / "cleanup.json").write_text(json.dumps({"containers_remaining": sorted(self.containers),
            "networks_remaining": sorted(self.networks), "images_remaining": sorted(self.images),
            "errors": self.cleanup_errors}, indent=2), encoding="utf-8")
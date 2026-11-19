"""Versioned, reviewed execution plans. Project commands never run on the host."""

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

from platform.errors import RunnerError


class ProfileError(RunnerError):
    pass


def relative_path(value: str, label: str = "path") -> str:
    if not isinstance(value, str) or not value or "\\" in value or ":" in value or "\0" in value:
        raise ProfileError(f"{label} must be a relative POSIX path.")
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or ".git" in path.parts:
        raise ProfileError(f"{label} must stay inside the project, outside .git.")
    return str(path)


def _object(value: object, allowed: set[str], label: str) -> dict:
    if not isinstance(value, dict) or set(value) - allowed:
        raise ProfileError(f"{label} must be an object with only these fields: {', '.join(sorted(allowed))}.")
    return value


def _text(value: object, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or any(char in value for char in "\0\r\n"):
        raise ProfileError(f"{label} must be a nonempty single-line string.")
    return value


def _number(value: object, low: float, high: float, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
        raise ProfileError(f"{label} must be between {low} and {high}.")
    return value


def _image(value: object) -> str:
    image = _text(value, "image")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._/:@-]*", image):
        raise ProfileError("Invalid image reference.")
    if ":" not in image.rsplit("/", 1)[-1] or image.endswith(":latest"):
        raise ProfileError("Images need an explicit non-latest tag or digest.")
    return image


def _argv(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not value or len(value) > 128:
        raise ProfileError("argv must be a nonempty array of at most 128 arguments.")
    if any(not isinstance(part, str) or "\0" in part or len(part) > 65536 for part in value):
        raise ProfileError("Arguments must be strings without NUL bytes and at most 64 KiB each.")
    result = tuple(value)
    _text(result[0], "executable")
    if result[0].startswith("-"):
        raise ProfileError("The executable cannot be an option.")
    return result


def _environment(value: object) -> dict[str, str]:
    if not isinstance(value, dict) or len(value) > 64:
        raise ProfileError("environment must be an object with at most 64 entries.")
    for key, item in value.items():
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) or not isinstance(item, str) or "\0" in item:
            raise ProfileError("Invalid environment variable.")
    return dict(value)


@dataclass(frozen=True)
class Command:
    argv: tuple[str, ...]
    timeout: int = 120
    directory: str = "."

    @classmethod
    def parse(cls, value: object) -> "Command":
        data = _object(value, {"argv", "timeout", "directory"}, "command")
        timeout = _number(data.get("timeout", 120), 1, 1800, "command timeout")
        if int(timeout) != timeout:
            raise ProfileError("command timeout must be an integer.")
        return cls(_argv(data.get("argv")), int(timeout), relative_path(data.get("directory", ".")))


def _commands(value: object) -> tuple[Command, ...]:
    if not isinstance(value, list) or len(value) > 32:
        raise ProfileError("Commands must be an array of at most 32 entries.")
    return tuple(Command.parse(item) for item in value)


@dataclass(frozen=True)
class Service:
    name: str
    image: str
    readiness: Command
    command: tuple[str, ...] = ()
    environment: dict[str, str] = field(default_factory=dict)
    user: str = "10001:10001"
    memory_mb: int = 256
    cpus: float = 0.5

    @classmethod
    def parse(cls, value: object) -> "Service":
        data = _object(value, {"name", "image", "readiness", "command", "environment", "user", "memory_mb", "cpus"}, "service")
        name = _text(data.get("name"), "service name")
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,39}", name) or name == "application":
            raise ProfileError("Service names must be unique DNS labels other than application.")
        return cls(name, _image(data.get("image")), Command.parse(data.get("readiness")),
                   _argv(data["command"]) if "command" in data else (),
                   _environment(data.get("environment", {})), _user(data.get("user", "10001:10001")),
                   int(_number(data.get("memory_mb", 256), 64, 16384, "service memory_mb")),
                   _number(data.get("cpus", 0.5), 0.1, 16, "service cpus"))


def _user(value: object) -> str:
    user = _text(value, "container user")
    if not re.fullmatch(r"[1-9][0-9]{0,8}:[0-9]{1,9}", user):
        raise ProfileError("Containers require an explicit non-root numeric UID:GID.")
    return user


@dataclass(frozen=True)
class Endpoint:
    name: str
    container_port: int
    host_port: int = 0
    protocol: str = "http"
    target: str = "application"

    @classmethod
    def parse(cls, value: object) -> "Endpoint":
        data = _object(value, {"name", "container_port", "host_port", "protocol", "target"}, "endpoint")
        name = _text(data.get("name"), "endpoint name")
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,39}", name):
            raise ProfileError("Endpoint names must be DNS labels.")
        container_port = data.get("container_port")
        host_port = data.get("host_port", 0)
        if type(container_port) is not int or not 1 <= container_port <= 65535:
            raise ProfileError("container_port must be an integer between 1 and 65535.")
        if type(host_port) is not int or host_port != 0 and not 1024 <= host_port <= 65535:
            raise ProfileError("host_port must be 0 (automatic) or an integer between 1024 and 65535.")
        protocol = data.get("protocol", "http")
        if protocol not in {"http", "https", "tcp"}:
            raise ProfileError("Endpoint protocol must be http, https, or tcp.")
        return cls(name, container_port, host_port, protocol, _text(data.get("target", "application"), "endpoint target"))


@dataclass(frozen=True)
class ProjectProfile:
    name: str
    image: str
    runtimes: dict[str, str]
    protected: tuple[str, ...]
    data: dict
    application_dir: str = "."
    install: tuple[Command, ...] = ()
    build: tuple[Command, ...] = ()
    seed: tuple[Command, ...] = ()
    readiness: tuple[Command, ...] = ()
    start: tuple[str, ...] = ()
    services: tuple[Service, ...] = ()
    environment: dict[str, str] = field(default_factory=dict)
    user: str = "10001:10001"
    memory_mb: int = 512
    cpus: float = 1
    timeout: int = 900
    log_limit_mb: int = 16
    install_network: bool = False
    endpoints: tuple[Endpoint, ...] = ()
    session_seconds: int = 3600
    limitations: tuple[str, ...] = ()

    @property
    def digest(self) -> str:
        encoded = json.dumps(self.data, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        return hashlib.sha256(encoded.encode()).hexdigest()

    @property
    def total_memory_mb(self) -> int:
        return 64 + self.memory_mb + sum(service.memory_mb for service in self.services)

    @property
    def total_cpus(self) -> float:
        return 0.25 + self.cpus + sum(service.cpus for service in self.services)

    @classmethod
    def parse(cls, value: object) -> "ProjectProfile":
        allowed = {"schema_version", "name", "repository", "application_dir", "runtimes", "image",
                   "install", "build", "seed", "readiness", "start", "services", "environment", "user",
                   "protected", "limits", "install_network", "endpoints", "limitations"}
        data = _object(value, allowed, "profile")
        if type(data.get("schema_version")) is not int or data["schema_version"] != 2:
            raise ProfileError("Manual environments require schema_version 2; automatic check profiles are no longer supported.")
        name = _text(data.get("name"), "profile name")
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", name):
            raise ProfileError("Invalid profile name.")
        if "repository" in data:
            repo = _object(data["repository"], {"url", "commit"}, "repository")
            parsed = urlsplit(_text(repo.get("url"), "repository URL"))
            if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
                raise ProfileError("Repository metadata requires an HTTPS URL without credentials, query, or fragment.")
            if not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", str(repo.get("commit", ""))):
                raise ProfileError("Repository metadata must pin a full commit hash.")
        runtimes = data.get("runtimes")
        if not isinstance(runtimes, dict) or not runtimes:
            raise ProfileError("Declare at least one language/toolchain and its version.")
        for language, version in runtimes.items():
            _text(language, "language")
            if re.search(r"[<>=~^*\s]", _text(version, "runtime version")) or version == "latest":
                raise ProfileError("Runtime versions must be explicit, not version ranges.")
        items = data.get("protected")
        if not isinstance(items, list) or not items or len(items) > 128:
            raise ProfileError("protected must explicitly list project-relative paths or glob patterns.")
        protected = tuple(relative_path(item, "protected") for item in items)
        if any(item == "." for item in protected):
            raise ProfileError("protected must name explicit paths or patterns, not the project root.")
        limits = _object(data.get("limits", {}), {"memory_mb", "cpus", "timeout", "log_limit_mb", "session_seconds"}, "limits")
        services_data = data.get("services", [])
        if not isinstance(services_data, list) or len(services_data) > 8:
            raise ProfileError("services must be an array of at most eight services.")
        services = tuple(Service.parse(service) for service in services_data)
        if len({service.name for service in services}) != len(services):
            raise ProfileError("Service names must be unique.")
        network = data.get("install_network", False)
        if not isinstance(network, bool):
            raise ProfileError("install_network must be true or false.")
        endpoint_data = data.get("endpoints")
        if not isinstance(endpoint_data, list) or not 1 <= len(endpoint_data) <= 8:
            raise ProfileError("Declare between one and eight tester endpoints; all bind to localhost only.")
        endpoints = tuple(Endpoint.parse(item) for item in endpoint_data)
        if len({item.name for item in endpoints}) != len(endpoints):
            raise ProfileError("Endpoint names must be unique.")
        if len({(item.target, item.container_port) for item in endpoints}) != len(endpoints):
            raise ProfileError("Each target/container port can be published only once.")
        fixed_ports = [item.host_port for item in endpoints if item.host_port]
        if len(set(fixed_ports)) != len(fixed_ports):
            raise ProfileError("Fixed host ports must be unique.")
        if any(item.target not in {"application", *(service.name for service in services)} for item in endpoints):
            raise ProfileError("Endpoint target must be application or a declared service name.")
        readiness = _commands(data.get("readiness", []))
        if not readiness:
            raise ProfileError("Declare an application readiness command before handing the environment to a tester.")
        limitations = data.get("limitations", [])
        if not isinstance(limitations, list) or len(limitations) > 64:
            raise ProfileError("limitations must be an array of at most 64 strings.")
        duration = _number(limits.get("session_seconds", 3600), 10, 28800, "session_seconds")
        if int(duration) != duration:
            raise ProfileError("session_seconds must be an integer.")
        return cls(name=name, image=_image(data.get("image")), runtimes=dict(runtimes),
                   protected=protected, data=json.loads(json.dumps(data)),
                   application_dir=relative_path(data.get("application_dir", ".")),
                   install=_commands(data.get("install", [])), build=_commands(data.get("build", [])),
                   seed=_commands(data.get("seed", [])), readiness=readiness, start=_argv(data.get("start")),
                   services=services, environment=_environment(data.get("environment", {})),
                   user=_user(data.get("user", "10001:10001")),
                   memory_mb=int(_number(limits.get("memory_mb", 512), 64, 16384, "memory_mb")),
                   cpus=_number(limits.get("cpus", 1), 0.1, 16, "cpus"),
                   timeout=int(_number(limits.get("timeout", 900), 10, 7200, "timeout")),
                   log_limit_mb=int(_number(limits.get("log_limit_mb", 16), 1, 128, "log_limit_mb")),
                   install_network=network, endpoints=endpoints, session_seconds=int(duration),
                   limitations=tuple(_text(item, "limitation") for item in limitations))


def load_profile(path: Path) -> ProjectProfile:
    try:
        if path.stat().st_size > 256_000:
            raise ProfileError("Profile exceeds 256 KB.")
        return ProjectProfile.parse(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError) as exc:
        raise ProfileError(f"Could not read profile: {exc}") from exc
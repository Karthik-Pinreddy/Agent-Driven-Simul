"""Versioned, reviewed execution plans. Project commands never run on the host."""

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from platform.errors import RunnerError

EGRESS_MEMORY_MB = 128
EGRESS_CPUS = 0.25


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
        raise ProfileError("Images need an explicit non-latest tag or digest. "
                           + json.dumps({"image": image,
                                         "correction": "Set this image to a pinned tag such as name:1.2.3. Do not use latest and do not omit the tag. Do not analyze the project again."}))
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
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]*", key) or not isinstance(item, str) or "\0" in item:
            raise ProfileError("Invalid environment variable.")
    return dict(value)


@dataclass(frozen=True)
class RuntimeNetwork:
    mode: str = "offline"
    allowed_hosts: tuple[str, ...] = ()

    @property
    def enabled(self) -> bool:
        return self.mode in ("internet", "allowlist")

    @property
    def data(self) -> dict:
        return {"mode": self.mode} | ({"allowed_hosts": list(self.allowed_hosts)} if self.mode == "allowlist" else {})

    @classmethod
    def parse(cls, value: object) -> "RuntimeNetwork":
        data = _object(value, {"mode", "allowed_hosts"}, "runtime_network")
        mode = data.get("mode", "offline")
        if mode not in ("offline", "internet", "allowlist"):
            raise ProfileError("runtime_network.mode must be offline, internet, or legacy allowlist.")
        hosts = data.get("allowed_hosts", [])
        if not isinstance(hosts, list) or len(hosts) > 32:
            raise ProfileError("runtime_network.allowed_hosts must contain at most 32 exact public hostnames.")
        normalized = []
        for host in hosts:
            if not isinstance(host, str) or len(host) > 253 or not re.fullmatch(
                r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?", host.lower()
            ):
                raise ProfileError("Use exact public hostnames without URLs, IPs, ports, wildcards, or whitespace.")
            hostname = host.lower()
            if hostname.endswith((".localhost", ".local", ".internal", ".invalid", ".test", ".lan", ".home", ".arpa")):
                raise ProfileError("Local and reserved hostnames cannot be allowed for runtime internet access.")
            if hostname in normalized:
                raise ProfileError("Runtime hostnames must not contain duplicates.")
            normalized.append(hostname)
        if mode in ("offline", "internet") and normalized:
            raise ProfileError("Offline and internet modes do not accept a website list.")
        if mode == "allowlist" and not normalized:
            raise ProfileError("Legacy allowlist mode requires public hostnames.")
        return cls(mode, tuple(normalized))


@dataclass(frozen=True)
class Command:
    argv: tuple[str, ...]
    timeout: int = 120
    directory: str = "."
    probe: str | None = None
    port: int | None = None

    @classmethod
    def parse(cls, value: object) -> "Command":
        data = _object(value, {"argv", "timeout", "directory", "probe", "port"}, "command")
        timeout = _number(data.get("timeout", 120), 1, 1800, "command timeout")
        if int(timeout) != timeout:
            raise ProfileError("command timeout must be an integer.")
        if "probe" in data:
            if set(data) - {"probe", "port", "timeout"} or data["probe"] not in {"process", "tcp"}:
                raise ProfileError("Readiness probes must be process or tcp without executable commands.")
            port = data.get("port")
            if data["probe"] == "tcp" and (type(port) is not int or not 1 <= port <= 65535):
                raise ProfileError("TCP readiness requires a port between 1 and 65535.")
            if data["probe"] == "process" and "port" in data:
                raise ProfileError("Process readiness does not accept a port.")
            return cls((), int(timeout), probe=data["probe"], port=port)
        if "port" in data:
            raise ProfileError("A port is only valid for a TCP readiness probe.")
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
    fidelity: str = "native"
    depends_on: tuple[str, ...] = ()

    @classmethod
    def parse(cls, value: object) -> "Service":
        data = _object(value, {"name", "image", "readiness", "command", "environment", "user",
                               "memory_mb", "cpus", "fidelity", "depends_on"}, "service")
        name = _name(data.get("name"))
        fidelity = data.get("fidelity")
        if fidelity not in ("native", "emulated", "mocked"):
            raise ProfileError("Every service must declare fidelity: native, emulated, or mocked.")
        return cls(name, _image(data.get("image")), Command.parse(data.get("readiness")),
                   _argv(data["command"]) if "command" in data else (),
                   _environment(data.get("environment", {})), _user(data.get("user", "10001:10001")),
                   int(_number(data.get("memory_mb", 256), 64, 16384, "service memory_mb")),
                   _number(data.get("cpus", 0.5), 0.1, 16, "service cpus"),
                   fidelity, _dependencies(data.get("depends_on", [])))


def _name(value: object) -> str:
    name = _text(value, "component name")
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,39}", name):
        raise ProfileError("Component names must be lowercase DNS labels of at most 40 characters.")
    return name


def _dependencies(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or len(value) > 32:
        raise ProfileError("depends_on must be a list of at most thirty-two component names.")
    return tuple(_name(item) for item in value)


def _user(value: object) -> str:
    user = _text(value, "container user")
    if not re.fullmatch(r"[1-9][0-9]{0,8}:[0-9]{1,9}", user):
        raise ProfileError("Containers require an explicit non-root numeric UID:GID.")
    return user


@dataclass(frozen=True)
class Port:
    name: str
    container_port: int
    protocol: str = "http"

    @classmethod
    def parse(cls, value: object) -> "Port":
        data = _object(value, {"name", "container_port", "protocol"}, "port")
        name = _text(data.get("name"), "port name")
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,39}", name):
            raise ProfileError("Port names must be DNS labels.")
        port = data.get("container_port")
        if type(port) is not int or not 1 <= port <= 65535:
            raise ProfileError("container_port must be an integer between 1 and 65535.")
        protocol = data.get("protocol", "http")
        if protocol not in ("http", "https"):
            raise ProfileError("The browser gateway supports HTTP/HTTPS application endpoints only.")
        return cls(name, port, protocol)


@dataclass(frozen=True)
class Application:
    name: str
    image: str
    runtimes: dict[str, str]
    start: tuple[str, ...]
    readiness: tuple[Command, ...]
    application_dir: str = "."
    install: tuple[Command, ...] = ()
    build: tuple[Command, ...] = ()
    seed: tuple[Command, ...] = ()
    environment: dict[str, str] = field(default_factory=dict)
    user: str = "10001:10001"
    memory_mb: int = 512
    cpus: float = 1
    install_network: bool = False
    ports: tuple[Port, ...] = ()
    depends_on: tuple[str, ...] = ()
    runtime_environment: dict[str, str] = field(default_factory=dict)

    @classmethod
    def parse(cls, value: object) -> "Application":
        data = _object(value, {"name", "image", "runtimes", "start", "readiness", "application_dir",
                               "install", "build", "seed", "environment", "user", "memory_mb", "cpus",
                               "install_network", "ports", "depends_on", "runtime_environment"}, "application")
        runtimes = data.get("runtimes")
        if not isinstance(runtimes, dict) or not runtimes:
            raise ProfileError("Declare each application's runtime/toolchain versions.")
        for language, version in runtimes.items():
            _text(language, "language")
            if re.search(r"[<>=~^*\s\"']", _text(version, "runtime version")) or version == "latest":
                raise ProfileError("Runtime versions must be explicit, not version ranges or JSON-quoted strings.")
        readiness = _commands(data.get("readiness", []))
        if not readiness:
            raise ProfileError("Every application requires a readiness command.")
        ports_data = data.get("ports", [])
        if not isinstance(ports_data, list) or len(ports_data) > 8:
            raise ProfileError("ports must be a list of at most eight endpoints.")
        ports = tuple(Port.parse(item) for item in ports_data)
        if len({item.name for item in ports}) != len(ports) or len({item.container_port for item in ports}) != len(ports):
            raise ProfileError("Endpoint names and container ports must be unique within an application.")
        network = data.get("install_network", False)
        if not isinstance(network, bool):
            raise ProfileError("install_network must be true or false.")
        return cls(
            name=_name(data.get("name")), image=_image(data.get("image")), runtimes=dict(runtimes),
            start=_argv(data.get("start")), readiness=readiness,
            application_dir=relative_path(data.get("application_dir", ".")),
            install=_commands(data.get("install", [])), build=_commands(data.get("build", [])),
            seed=_commands(data.get("seed", [])), environment=_environment(data.get("environment", {})),
            user=_user(data.get("user", "10001:10001")),
            memory_mb=int(_number(data.get("memory_mb", 512), 64, 16384, "memory_mb")),
            cpus=_number(data.get("cpus", 1), 0.1, 16, "cpus"),
            install_network=network, ports=ports, depends_on=_dependencies(data.get("depends_on", [])),
            runtime_environment=_environment(data.get("runtime_environment", {})),
        )


@dataclass(frozen=True)
class ProjectProfile:
    name: str
    applications: tuple[Application, ...]
    services: tuple[Service, ...]
    protected: tuple[str, ...]
    limitations: tuple[str, ...]
    data: dict
    timeout: int = 900
    log_limit_mb: int = 16
    runtime_network: RuntimeNetwork = field(default_factory=RuntimeNetwork)

    @property
    def digest(self) -> str:
        encoded = json.dumps(self.data, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        return hashlib.sha256(encoded.encode()).hexdigest()

    @property
    def total_memory_mb(self) -> int:
        proxy = self.runtime_network.enabled or any(app.install_network for app in self.applications)
        return 64 + (EGRESS_MEMORY_MB if proxy else 0) + sum(item.memory_mb for item in (*self.applications, *self.services))

    @property
    def total_cpus(self) -> float:
        proxy = self.runtime_network.enabled or any(app.install_network for app in self.applications)
        return 0.25 + (EGRESS_CPUS if proxy else 0) + sum(item.cpus for item in (*self.applications, *self.services))

    @property
    def secret_values(self) -> list[str]:
        values = [value for item in (*self.applications, *self.services)
                  for environment in (item.environment, getattr(item, "runtime_environment", {}))
                  for value in environment.values()]
        return [value for value in values if value]

    @property
    def public_data(self) -> dict:
        data = json.loads(json.dumps(self.data))
        for item in data["applications"] + data.get("services", []):
            item["environment"] = {key: "[redacted]" for key in item.get("environment", {})}
            if "runtime_environment" in item:
                item["runtime_environment"] = {key: "[redacted]" for key in item["runtime_environment"]}
        return data

    @property
    def startup_order(self) -> tuple[str, ...]:
        pending = {item.name: set(item.depends_on) for item in (*self.services, *self.applications)}
        ordered: list[str] = []
        while pending:
            ready = [name for name, dependencies in pending.items() if dependencies <= set(ordered)]
            if not ready:
                raise ProfileError("Component dependencies contain a cycle or an unknown component.")
            for name in ready:
                ordered.append(name)
                del pending[name]
        return tuple(ordered)

    @classmethod
    def parse(cls, value: object) -> "ProjectProfile":
        data = _object(value, {"schema_version", "name", "applications", "services", "protected",
                               "limits", "review", "runtime_network", "service_resources"}, "manual environment profile")
        if type(data.get("schema_version")) is not int or data["schema_version"] != 3:
            raise ProfileError("Use schema_version 3 manual environment profiles. Legacy automated profiles are not supported.")
        name = _text(data.get("name"), "profile name")
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", name):
            raise ProfileError("Invalid profile name.")
        apps_data = data.get("applications")
        if not isinstance(apps_data, list) or not 1 <= len(apps_data) <= 32:
            raise ProfileError("Declare one to thirty-two applications, including any workers.")
        applications = tuple(Application.parse(item) for item in apps_data)
        if not any(item.ports for item in applications) and any(
                command.probe == "tcp" for item in applications for command in item.readiness):
            raise ProfileError("Declare at least one browser/API endpoint for the human tester.")
        review = _object(data.get("review"), {"dependencies_confirmed", "data_confirmed", "limitations"}, "review")
        if review.get("dependencies_confirmed") is not True or review.get("data_confirmed") is not True:
            raise ProfileError("A human must confirm all dependencies and safe test-data setup before approval.")
        limitations = review.get("limitations")
        if not isinstance(limitations, list) or len(limitations) > 32:
            raise ProfileError("review.limitations must list known differences from the actual environment, or be empty.")
        limitations = tuple(_text(item, "limitation") for item in limitations)
        items = data.get("protected")
        if not isinstance(items, list) or not items or len(items) > 128:
            raise ProfileError("protected must explicitly list project-relative paths or glob patterns.")
        protected = tuple(relative_path(item, "protected") for item in items)
        if any(item == "." for item in protected):
            raise ProfileError("protected must name explicit paths or patterns, not the project root.")
        limits = _object(data.get("limits", {}), {"timeout", "log_limit_mb"}, "limits")
        services_data = data.get("services", [])
        if not isinstance(services_data, list) or len(services_data) > 32:
            raise ProfileError("services must be an array of at most thirty-two services.")
        services = tuple(Service.parse(service) for service in services_data)
        components = (*services, *applications)
        if len({item.name for item in components}) != len(components):
            raise ProfileError("All application and service names must be unique.")
        resources = data.get("service_resources", [])
        if not isinstance(resources, list) or len(resources) > 64 or any(
                not isinstance(item, dict) or not {"service", "name", "label"} <= set(item) for item in resources):
            raise ProfileError("service_resources must list the named resources to create inside emulated services.")
        runtime_network = RuntimeNetwork.parse(data.get("runtime_network", {}))
        if runtime_network.enabled:
            for component in components:
                if component.name == "egress-proxy":
                    raise ProfileError("The component name egress-proxy is reserved for runtime networking.")
                environments = component.environment | getattr(component, "runtime_environment", {})
                if any(key.lower() in {"http_proxy", "https_proxy", "all_proxy", "no_proxy"} for key in environments):
                    raise ProfileError("Runtime networking manages proxy variables; remove explicit proxy settings.")
        profile = cls(
            name=name, applications=applications, services=services, protected=protected,
            limitations=limitations, data=json.loads(json.dumps(data)),
            timeout=int(_number(limits.get("timeout", 900), 10, 7200, "timeout")),
            log_limit_mb=int(_number(limits.get("log_limit_mb", 16), 1, 128, "log_limit_mb")),
            runtime_network=runtime_network,
        )
        profile.startup_order
        return profile


def load_profile(path: Path) -> ProjectProfile:
    try:
        if path.stat().st_size > 256_000:
            raise ProfileError("Profile exceeds 256 KB.")
        return ProjectProfile.parse(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError) as exc:
        raise ProfileError(f"Could not read profile: {exc}") from exc
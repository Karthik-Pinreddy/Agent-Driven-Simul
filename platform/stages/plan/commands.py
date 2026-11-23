"""Validate generated setup artifacts and bind scoped inputs at execution time."""

import copy
import hashlib
import json
import re
import shlex
from string import Formatter
from urllib.parse import urlsplit, urlunsplit

from jsonschema import Draft202012Validator

from platform.errors import RunnerError
from platform.profile import ProjectProfile, relative_path
from platform.project_inputs import EVIDENCE_SCHEMA, SECRET_NAMES, SecretBox, _evidence_text, command_port, explicit_runtime_version, external_required, input_value_error, launch_file, launch_owners, listening_start_correction, page_and_child, runs_file_with_language, shared_setting_value, strict_json, team_requirements, validate_repository_coverage
from platform.setup_policy import validate_setup_policy


def _evidence_in_snapshots(evidence: dict, snapshots: list[dict[str, bytes]]) -> str:
    """A grouped run may cite the file in any upload that belongs to that group."""
    missing = None
    for files in snapshots:
        try:
            return _evidence_text(evidence, files)
        except RunnerError as error:
            if "not in this project" not in str(error):
                raise
            missing = error
    if missing is not None:
        raise missing
    raise RunnerError("The model cited a file that is not in this project. "
                      + json.dumps({"path": evidence.get("path"),
                                    "correction": "Cite a path from this snapshot's findings."}))


_LOCAL_CONNECTION = re.compile(r"localhost|127\.0\.0\.1", re.I)


def _entrypoint_command(component: dict) -> list[str] | None:
    for entry in component.get("entrypoints") or []:
        if not isinstance(entry, str) or " " not in entry.strip():
            continue
        try:
            command = shlex.split(entry)
        except ValueError:
            continue
        if command:
            return command
    return None


def _writable_library_data(profile: dict) -> None:
    """Point a library-data download at the install user's home.

    Install runs as the non-root application user, with HOME=/tmp. That user cannot create
    /usr/local. NLTK searches ~/nltk_data, which is /tmp/nltk_data and remains in the committed image.
    """
    for application in profile.get("applications") or []:
        if not isinstance(application, dict):
            continue
        for command in application.get("install") or []:
            argv = command.get("argv") if isinstance(command, dict) else None
            if not isinstance(argv, list):
                continue
            command["argv"] = [item.replace("/usr/local/nltk_data", "/tmp/nltk_data") if isinstance(item, str) else item for item in argv]


def _command_port(command: list[str]) -> int | None:
    """Use a port written in the command. No program has a built-in port."""
    return command_port(command)


def port_probe(current: object, port: int) -> dict:
    """Point the readiness probe at the port the start command names, keeping an HTTP path the planner chose."""
    first = current[0] if isinstance(current, list) and current and isinstance(current[0], dict) else {}
    if first.get("probe") == "http":
        return {"probe": "http", "port": port, "path": first.get("path", "/"), "status": first.get("status", []),
                "timeout": first.get("timeout", 30)}
    return {"probe": "tcp", "port": port, "timeout": 30}


def _start_local_interface(profile: dict, analysis: dict, execution: dict[str, str]) -> None:
    """A localhost page and the service it calls share one container. Start the page.

    Settings for the service are attached to that same container, so the process the page
    launches inherits them. This follows the connection, not a particular framework.
    """
    components = {item["component_id"]: item for item in analysis.get("components") or []}
    for connection in analysis.get("connections") or []:
        source = components.get(connection.get("source"))
        target = components.get(connection.get("target"))
        if source is None or target is None or source.get("repository_id") != target.get("repository_id"):
            continue
        if not _LOCAL_CONNECTION.search(str(connection.get("description") or "")):
            continue
        source_id = source["component_id"]
        target_id = target["component_id"]
        if source_id == target_id:
            continue
        for name, host in list(execution.items()):
            if name == target_id or host == target_id:
                execution[name] = source_id
        execution[source_id] = source_id
        applications = [item for item in profile.get("applications") or [] if isinstance(item, dict)]
        page = next((item for item in applications if item.get("name") == source_id), None)
        service = next((item for item in applications if item.get("name") == target_id), None)
        command = _entrypoint_command(source)
        if page is not None and service is not None:
            depends = page.setdefault("depends_on", [])
            for name in service.get("depends_on") or []:
                if name not in depends and name != source_id:
                    depends.append(name)
            profile["applications"] = [item for item in applications if item.get("name") != target_id]
            if command and not page.get("start"):
                page["start"] = command
            continue
        if page is None and service is not None and command:
            service["name"] = source_id
            service["start"] = command
            port = _command_port(command)
            if port is not None:
                service["ports"] = [{"name": "web", "container_port": port, "protocol": "http"}]
                service["readiness"] = [port_probe(service.get("readiness"), port)]
    _start_recorded_page(profile, analysis)


def _start_recorded_page(profile: dict, analysis: dict) -> None:
    """Start the first recorded entrypoint when a later entrypoint is the localhost child.

    Analysis records both commands on one component. This applies that record during planning,
    including when the plan started the child command.
    """
    for component in analysis.get("components") or []:
        parsed = page_and_child(component)
        if parsed is None:
            continue
        page, children = parsed
        if any(runs_file_with_language(page, token) for token in page):
            continue
        application = next((item for item in profile.get("applications") or []
                            if isinstance(item, dict) and item.get("name") == component.get("component_id")), None)
        if application is None:
            continue
        application["start"] = page
        port = _command_port(page)
        child_ports = {child_port for command in children if (child_port := _command_port(command))}
        if port is not None:
            current = application.get("ports")
            if isinstance(current, list) and current and isinstance(current[0], dict):
                current[0]["container_port"] = port
                application["ports"] = [current[0]]
            else:
                application["ports"] = [{"name": "http", "container_port": port, "protocol": "http"}]
            application["readiness"] = [port_probe(application.get("readiness"), port)]
        elif any(isinstance(item, dict) and item.get("container_port") in child_ports for item in application.get("ports") or []):
            raise RunnerError("The plan publishes the localhost child port. "
                              + json.dumps({"component_id": component.get("component_id"),
                                            "correction": "Start the first entrypoint. Publish the port written on that command. "
                                                          "Do not publish the port of the localhost command."}))


def _share_repository_application(execution: dict[str, str], analysis: dict, profile: dict) -> dict[str, str]:
    """Attach components that have no container to a planned application in the same repository.

    Each application the plan emits runs as itself. A component left out of the plan joins the
    shallowest planned application in its repository, or the grouped launcher when that launcher
    was emitted. Another repository keeps its own application. No component is added to the plan.
    """
    components = {item["component_id"]: item for item in analysis["components"]}
    planned = []
    for item in profile.get("applications", []):
        if isinstance(item, dict) and item.get("name") in components:
            planned.append(item["name"])
    planned_names = set(planned)
    owners: dict[str, list] = {}
    for name in planned:
        owners.setdefault(components[name]["repository_id"], []).append(components[name])
    chosen = {}
    for repository, group in owners.items():
        group.sort(key=lambda component: (component.get("directory") not in (None, ".", ""), len(str(component.get("directory") or ""))))
        chosen[repository] = group[0]["component_id"]
    for name in planned_names:
        execution[name] = name
    for name, component in components.items():
        if name in planned_names:
            continue
        repository_applications = {item["component_id"] for item in owners.get(component["repository_id"], [])}
        target = execution.get(name)
        owner = target if target in repository_applications else chosen.get(component["repository_id"])
        if owner:
            execution[name] = owner
    return execution


_CALL_URL = re.compile(
    r"""(?:getenv|environ\.get)\(\s*['"]([A-Za-z_][A-Za-z0-9_]*)['"]\s*,\s*['"]https?://(?:127\.0\.0\.1|localhost):(\d+)""")


def _wire_run_addresses(profile: dict, analysis: dict, repositories: dict[str, dict[str, bytes]]) -> None:
    """Point a run at the other run it calls, instead of localhost."""
    components = {item["component_id"]: item for item in analysis.get("components") or [] if isinstance(item, dict)}
    applications = {item.get("name"): item for item in profile.get("applications") or [] if isinstance(item, dict)}
    for connection in analysis.get("connections") or []:
        if not isinstance(connection, dict):
            continue
        caller = components.get(connection.get("source"))
        callee = components.get(connection.get("target"))
        if caller is None or callee is None or caller.get("repository_id") == callee.get("repository_id"):
            continue
        caller_app = applications.get(caller.get("component_id"))
        callee_app = applications.get(callee.get("component_id"))
        if caller_app is None or callee_app is None:
            continue
        depends = caller_app.setdefault("depends_on", [])
        if callee["component_id"] not in depends:
            depends.append(callee["component_id"])
        ports = callee_app.get("ports") or []
        port = ports[0].get("container_port") if ports and isinstance(ports[0], dict) else None
        entry = (caller.get("entrypoints") or [""])[0]
        text = repositories.get(caller.get("repository_id"), {}).get(entry, b"").decode("utf-8", "replace")[:50000]
        environment = caller_app.setdefault("environment", {})
        runtime = caller_app.get("runtime_environment")
        for match in _CALL_URL.finditer(text):
            environment[match.group(1)] = f"http://{callee['component_id']}:{port or match.group(2)}"
            if isinstance(runtime, dict):
                runtime.pop(match.group(1), None)


_LOOPBACK_URL = re.compile(r"^https?://(?:127\.0\.0\.1|localhost|\[::1\])(?::\d+)?(?:/|$)", re.I)


def _service_address(value: object, names: set[str]) -> bool:
    if not isinstance(value, str):
        return False
    match = re.match(r"https?://([^/:]+)", value, re.I)
    return bool(match and match.group(1) in names)


def _unique_service_names(plan: dict) -> None:
    """Keep application names. A service that reuses one is renamed, and every reference follows it.

    An application and a service, or two services, cannot share a name. This applies to every
    project: the uploaded program keeps its component id, and the emulator container takes a
    distinct name.
    """
    profile = plan.get("profile") if isinstance(plan.get("profile"), dict) else None
    if profile is None:
        return
    used = {item.get("name") for item in profile.get("applications") or [] if isinstance(item, dict)}
    renames = {}
    for service in profile.get("services") or []:
        if not isinstance(service, dict):
            continue
        name = service.get("name")
        if not isinstance(name, str) or name not in used:
            if isinstance(name, str):
                used.add(name)
            continue
        candidate = "emu-" + name
        number = 2
        while candidate in used:
            candidate = f"emu-{name}-{number}"
            number += 1
        renames[name] = candidate
        service["name"] = candidate
        used.add(candidate)

    application_names = {item.get("name") for item in profile.get("applications") or [] if isinstance(item, dict)}

    def swap(value: object) -> object:
        if value in application_names:
            return value
        return renames.get(value, value)

    for group in ("applications", "services"):
        for item in profile.get(group) or []:
            if isinstance(item, dict) and isinstance(item.get("depends_on"), list):
                folded = []
                for dependency in item["depends_on"]:
                    renamed = swap(dependency)
                    if renamed not in folded:
                        folded.append(renamed)
                item["depends_on"] = folded
    for collection in ("dependency_bindings", "platform_bindings"):
        for binding in plan.get(collection) or []:
            if isinstance(binding, dict):
                binding["target"] = swap(binding.get("target"))
    for secret in plan.get("local_secrets") or []:
        for target in secret.get("targets") or []:
            if isinstance(target, dict):
                target["target"] = swap(target.get("target"))


_CERTIFICATE_SETTINGS = {
    "REQUESTS_CA_BUNDLE", "SSL_CERT_FILE", "CURL_CA_BUNDLE", "PIP_CERT",
    "AWS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS", "GIT_SSL_CAINFO",
}


def _certificate_tails(value: str) -> list[str]:
    text = value.strip().strip("'\"").replace("\\", "/")
    if not text or "\n" in text or "\0" in text:
        return []
    tails = []
    for prefix in ("/work/source/", "/work/"):
        if text.startswith(prefix):
            tails.append(text[len(prefix):].lstrip("/"))
    if len(text) > 2 and text[1] == ":":
        tails.append(text[2:].lstrip("/"))
    elif not text.startswith("/"):
        tails.append(text.lstrip("/"))
    parts = [part for part in text.split("/") if part not in {"", ".", ".."}]
    for length in range(len(parts), 0, -1):
        tails.append("/".join(parts[-length:]))
    result = []
    seen = set()
    for tail in tails:
        if tail and tail not in seen:
            seen.add(tail)
            result.append(tail)
    return result


def _imported_certificate(value: str, files: dict[str, bytes]) -> str | None:
    for tail in _certificate_tails(value):
        if tail in files:
            return tail
        matches = [path for path in files if path.endswith("/" + tail)]
        if len(matches) == 1:
            return matches[0]
    return None


def _place_certificate_files(profile: dict, repositories: dict[str, dict[str, bytes]]) -> None:
    """Point a certificate setting at the imported file, or omit a path the container does not have.

    Pip and the program both read these variables. A path under /work/source that skips the
    repository directory makes package installation fail before the program starts.
    """
    for application in profile.get("applications") or []:
        if not isinstance(application, dict):
            continue
        parts = str(application.get("application_dir") or "").split("/")
        repository = parts[1] if len(parts) >= 2 and parts[0] == "repositories" and re.fullmatch(r"[a-f0-9]{32}", parts[1]) else None
        if repository is None and len(repositories) == 1:
            repository = next(iter(repositories))
        files = repositories.get(repository, {}) if repository else {}
        for field in ("environment", "runtime_environment"):
            environment = application.get(field)
            if not isinstance(environment, dict):
                continue
            for name in list(environment):
                if name.upper() not in _CERTIFICATE_SETTINGS or not isinstance(environment[name], str):
                    continue
                value = environment[name].strip().strip("'\"").replace("\\", "/")
                if value.startswith("/etc/ssl/") or value.startswith("/etc/pki/"):
                    environment[name] = value
                    continue
                relative = _imported_certificate(environment[name], files)
                if repository and relative:
                    environment[name] = f"/work/source/repositories/{repository}/{relative}"
                else:
                    del environment[name]


def _keep_service_addresses(profile: dict) -> None:
    """A loopback answer must not replace the address of a program this environment already starts."""
    names = {item.get("name") for item in profile.get("applications") or [] if isinstance(item, dict)}
    for item in profile.get("applications") or []:
        if not isinstance(item, dict):
            continue
        environment = item.get("environment") or {}
        runtime = item.get("runtime_environment")
        if not isinstance(runtime, dict):
            continue
        for key, planned in environment.items():
            if _service_address(planned, names) and _LOOPBACK_URL.match(str(runtime.get(key, ""))):
                runtime.pop(key, None)

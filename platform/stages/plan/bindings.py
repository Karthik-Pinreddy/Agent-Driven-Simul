"""Validate generated setup artifacts and bind scoped inputs at execution time."""

import copy
import hashlib
import json
import re
import shlex
from pathlib import PurePosixPath
from string import Formatter
from urllib.parse import urlsplit, urlunsplit

from jsonschema import Draft202012Validator

from platform.errors import RunnerError
from platform.profile import ProjectProfile, relative_path
from platform.project_inputs import EVIDENCE_SCHEMA, SECRET_NAMES, SecretBox, _evidence_text, command_port, explicit_runtime_version, external_required, file_opens_port, input_value_error, launch_file, launch_owners, listening_start_correction, page_and_child, runs_file_with_language, shared_setting_value, strict_json, team_requirements, validate_repository_coverage
from platform.setup_policy import validate_setup_policy

from platform.stages.plan.commands import _evidence_in_snapshots
from platform.stages.plan.concerns import _references

def application_directories(analysis: dict) -> dict[str, str]:
    result = {}
    for component in analysis["components"]:
        repository = component["repository_id"]
        if not isinstance(repository, str) or not re.fullmatch(r"[a-f0-9]{32}", repository):
            raise RunnerError("A component must reference a validated repository identity.")
        directory = relative_path(component["directory"])
        prefix = "repositories/" + repository
        result[component["component_id"]] = prefix if directory == "." else prefix + "/" + directory
    return result


def _secret_name(variable: str, used: set[str]) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", variable.casefold()).strip("-")[:32] or "secret"
    if not base[0].isalpha():
        base = "secret-" + base
    name = base[:40].strip("-")
    number = 2
    while name in used:
        suffix = f"-{number}"
        name = (base[:40 - len(suffix)] + suffix).strip("-")
        number += 1
    used.add(name)
    return name


def _service_port(profile: dict, service_name: str) -> int | None:
    for service in profile.get("services", []):
        if not isinstance(service, dict) or service.get("name") != service_name:
            continue
        readiness = service.get("readiness") if isinstance(service.get("readiness"), dict) else {}
        port = readiness.get("port")
        if type(port) is int and 1 <= port <= 65535:
            return port
    return None


def _place_secret(secret: dict, service: str, variable: str, destination) -> None:
    if any(item.get("target") == service for item in secret["targets"]):
        return
    destination(service, variable)
    secret["targets"].append({"target": service, "environment_variable": variable})


def _is_password(variable: str) -> bool:
    name = variable.upper()
    return name == "KEY" or name.endswith(("PASSWORD", "SECRET", "TOKEN", "_KEY"))


def _secret_variable(name: str) -> str:
    variable = re.sub(r"[^A-Za-z0-9]", "_", name).upper()
    return variable if variable[:1].isalpha() else "S_" + variable


def _component_emulators(analysis: dict, component_id: str) -> list[dict]:
    """Register entries for services this component's source actually uses."""
    from platform.emulators import emulator_by_id
    found = []
    for item in analysis.get("emulator_containers") or []:
        if component_id not in (item.get("components") or []):
            continue
        entry = emulator_by_id(str(item.get("service") or ""))
        if entry is not None:
            found.append(entry)
    return found


_PROTOCOL_SCHEMES = {
    "redis": "redis", "valkey": "redis", "memcached": "memcached", "postgres": "postgresql", "mysql": "mysql", "mssql": "mssql",
    "mongo": "mongodb", "rabbitmq": "amqp", "kafka": "kafka", "nats": "nats", "mqtt": "mqtt", "activemq": "tcp", "neo4j": "bolt",
    "cassandra": "cassandra", "qdrant": "http", "milvus": "http", "elasticsearch": "http", "opensearch": "http", "solr": "http",
    "couchdb": "http", "dynamodb": "http", "localstack": "http", "s3": "http", "blob": "http", "queue": "http", "table": "http",
    "cosmos": "http", "servicebus": "amqp", "eventhubs": "amqp", "firebase": "http", "keycloak": "http", "smtp": "smtp",
    "wiremock": "http", "mockserver": "http",
}


def url_scheme(emulator: dict) -> str:
    """The scheme a client URL for this emulator must carry. A Redis client rejects http://."""
    return _PROTOCOL_SCHEMES.get(str(emulator.get("id") or ""), "http")


def _running_emulator(variable: str, requirement: dict, identity: tuple, local_dependencies: dict, analysis: dict) -> tuple[dict, str, dict] | None:
    """The emulator container already planned for this component, when the source uses one client."""
    dependency_name = requirement.get("dependency")
    if dependency_name:
        # A setting that belongs to a mocked or external dependency is never rewired to an emulator.
        owner = next((item for component in analysis.get("components") or [] if component.get("component_id") == identity[1]
                      for item in component.get("dependencies") or [] if item.get("name") == dependency_name), None)
        if owner is not None and owner.get("provisioning") not in {"local", "emulated"}:
            return None
    found = _component_emulators(analysis, identity[1])
    if len(found) != 1:
        return None
    emulator = found[0]
    chosen = None
    for key, item in local_dependencies.items():
        if not isinstance(item, dict):
            continue
        target = str(item.get("target") or "")
        if target != emulator["id"] and target != "emu-" + emulator["id"]:
            continue
        chosen = (emulator, str(key[2]), item)
        if key[:2] == identity[:2]:
            return chosen
    return chosen


def _fill_from_running_emulator(binding: dict, requirement: dict, identity: tuple, local_dependencies: dict, profile: dict, analysis: dict) -> bool:
    """Replace a platform value with the address of the emulator this plan actually starts."""
    found = _running_emulator(str(binding.get("variable") or ""), requirement, identity, local_dependencies, analysis)
    if found is None:
        return False
    emulator, dependency_name, dependency_binding = found
    variable = str(binding.get("variable") or "").upper()
    port = emulator.get("port") or _service_port(profile, str(dependency_binding.get("target") or ""))
    if port:
        dependency_binding.setdefault("ports", {})["service"] = port
    if "CONNECTION" in variable and emulator.get("connection"):
        binding["value"] = {"kind": "template", "template": _emulator_template(emulator, profile),
                            "references": _emulator_references(emulator, dependency_name)}
        return True
    address = variable.endswith(("ENDPOINT", "URL", "URI", "HOST")) or requirement.get("format") in {"http_url", "https_url", "uri", "hostname"}
    if not address:
        return False
    references = {"host": {"kind": "host", "dependency": dependency_name}}
    scheme = url_scheme(emulator)
    template = scheme + "://{host}" if not variable.endswith("HOST") and requirement.get("format") != "hostname" else "{host}"
    if port and "://" in template:
        references["port"] = {"kind": "port", "dependency": dependency_name, "port": "service"}
        template = scheme + "://{host}:{port}"
    binding["value"] = {"kind": "template", "template": template, "references": references}
    return True


def _sandbox_platform_setting(analysis: dict, component_id: str) -> bool:
    """A platform value is filled only when this component's source uses one registered client."""
    return len(_component_emulators(analysis, component_id)) == 1


def _named_local_bindings(local_dependencies: dict, identity: tuple) -> dict:
    """Index a component's local services by dependency name and emulator id."""
    from platform.emulators import emulator_by_id
    local = {}
    for key, item in local_dependencies.items():
        if key[:2] != identity[:2] or not isinstance(item, dict):
            continue
        for label in (key[2], item.get("target")):
            if not isinstance(label, str) or not label:
                continue
            local.setdefault(label, item)
            match = emulator_by_id(label)
            if match is not None:
                local.setdefault(match["id"], item)
    return local


def _emulator_connection(analysis: dict, variable: str) -> tuple[str, dict] | None:
    """The emulated service that already owns this connection variable, on any component."""
    if "CONNECTION" not in str(variable).upper():
        return None
    for component in analysis.get("components") or []:
        if not isinstance(component, dict):
            continue
        requirement = (component.get("input_requirements") or {}).get(variable)
        if not isinstance(requirement, dict):
            continue
        dependency_name = requirement.get("dependency")
        if not isinstance(dependency_name, str) or not dependency_name:
            continue
        dependency = next((item for item in component.get("dependencies") or []
                           if isinstance(item, dict) and item.get("name") == dependency_name), None)
        if not dependency or dependency.get("provisioning") != "emulated":
            continue
        owned = _component_emulators(analysis, component.get("component_id"))
        emulator = owned[0] if len(owned) == 1 and owned[0].get("connection") else None
        if emulator:
            return dependency_name, emulator
    return None


def _emulator_references(emulator: dict, dependency_name: str) -> dict:
    from platform.emulators import password_secret_name
    references = {"host": {"kind": "host", "dependency": dependency_name},
                  "port": {"kind": "port", "dependency": dependency_name, "port": "service"}}
    variable = emulator.get("password_variable")
    if variable and "{credential}" in (emulator.get("connection") or ""):
        references["credential"] = {"kind": "credential", "name": password_secret_name(emulator["id"], variable)}
    return references


def _emulator_template(emulator: dict, profile: dict) -> str:
    from platform.emulators import connection_template
    names = {item.get("name") for item in profile.get("services") or [] if isinstance(item, dict)}
    return connection_template(emulator, names) or emulator["connection"]


def _emulator_connection_value(value: object) -> bool:
    if not isinstance(value, dict) or value.get("kind") != "template":
        return False
    from platform.emulators import EMULATORS
    template = value.get("template") or ""
    return any(template == item.get("connection") or (item.get("id") == "blob" and template.startswith(item.get("connection") or "\0"))
               for item in EMULATORS if item.get("connection"))


def _apply_emulator_connection(binding: dict, identity: tuple, analysis: dict, result: dict,
                               profile: dict, execution: dict, local_dependencies: dict) -> None:
    """Use the emulator connection for every component that reads that variable."""
    found = _emulator_connection(analysis, binding.get("variable"))
    if found is None:
        return
    dependency_name, emulator = found
    dependency_binding = local_dependencies.get((*identity[:2], dependency_name))
    if dependency_binding is None:
        dependency_binding = next((item for key, item in local_dependencies.items() if key[2] == dependency_name), None)
    if dependency_binding is None:
        return
    ports = dependency_binding.setdefault("ports", {})
    ports["service"] = emulator["port"]
    if (*identity[:2], dependency_name) not in local_dependencies:
        copied = {"repository_id": identity[0], "component_id": identity[1], "dependency": dependency_name,
                  "target": dependency_binding["target"], "ports": dict(ports)}
        result.setdefault("dependency_bindings", []).append(copied)
        local_dependencies[(*identity[:2], dependency_name)] = {
            **copied, "fidelity": dependency_binding.get("fidelity", "emulated"),
            "settings": dependency_binding.get("settings") or {}}
        consumer = execution.get(identity[1])
        if copied["target"] != consumer:
            for application in profile.get("applications") or []:
                if isinstance(application, dict) and application.get("name") == consumer:
                    depends = application.setdefault("depends_on", [])
                    if copied["target"] not in depends:
                        depends.append(copied["target"])
    binding["value"] = {"kind": "template", "template": _emulator_template(emulator, profile), "references": _emulator_references(emulator, dependency_name)}


def _link_dependency_setting(binding: dict, requirement: dict, dependency_binding: dict, result: dict,
                             profile: dict, local_names: set[str], preview_credentials: dict, destination) -> None:
    """Point a platform setting at its local service, without a service-specific recipe."""
    dependency_name = requirement["dependency"]
    service = dependency_binding["target"]
    from platform.emulators import emulator_by_id
    emulator = emulator_by_id(str(service)) or emulator_by_id(str(dependency_name))
    if emulator and emulator.get("connection") and "CONNECTION" in binding["variable"].upper():
        dependency_binding.setdefault("ports", {})["service"] = emulator["port"]
        binding["value"] = {"kind": "template", "template": _emulator_template(emulator, profile), "references": _emulator_references(emulator, dependency_name)}
        return
    references = _references(binding["value"]) if isinstance(binding.get("value"), dict) else []
    referenced_credentials = {item["name"] for item in references if item.get("kind") == "credential"}
    referenced_dependencies = {item["dependency"] for item in references if "dependency" in item}
    shared = {secret["name"] for secret in result["local_secrets"]
              if any(item.get("target") == service for item in secret["targets"])}
    if dependency_name in referenced_dependencies or referenced_credentials & shared:
        for secret in result["local_secrets"]:
            if secret["name"] in referenced_credentials and secret["name"] not in shared:
                _place_secret(secret, service, _secret_variable(secret["name"]), destination)
        value = binding.get("value") if isinstance(binding.get("value"), dict) else {}
        if value.get("kind") != "credential" or _is_password(binding["variable"]):
            return
        port = _service_port(profile, service)
        references = {"credential": {"kind": "credential", "name": value["name"]},
                      "host": {"kind": "host", "dependency": dependency_name}}
        template = "{credential}@{host}"
        if port is not None:
            dependency_binding.setdefault("ports", {}).setdefault("service", port)
            references["port"] = {"kind": "port", "dependency": dependency_name, "port": "service"}
            template = "{credential}@{host}:{port}"
        binding["value"] = {"kind": "template", "template": template, "references": references}
        return
    if requirement.get("format") in {"http_url", "https_url"} or binding["variable"].endswith(("ENDPOINT", "URL")):
        scheme = "https" if requirement.get("format") == "https_url" else "http"
        port = _service_port(profile, service)
        references = {"host": {"kind": "host", "dependency": dependency_name}}
        template = f"{scheme}://{{host}}"
        if port is not None:
            dependency_binding.setdefault("ports", {}).setdefault("service", port)
            references["port"] = {"kind": "port", "dependency": dependency_name, "port": "service"}
            template = f"{scheme}://{{host}}:{{port}}"
        binding["value"] = {"kind": "template", "template": template, "references": references}
        return
    if requirement.get("sensitive") and _is_password(binding["variable"]):
        generated = _secret_name(binding["variable"], local_names)
        secret = {"name": generated, "targets": []}
        result["local_secrets"].append(secret)
        preview_credentials[generated] = "0" * 64
        _place_secret(secret, service, _secret_variable(generated), destination)
        binding["value"] = {"kind": "credential", "name": generated}
        return
    port = _service_port(profile, service)
    references = {"host": {"kind": "host", "dependency": dependency_name}}
    template = "{host}"
    if port is not None:
        dependency_binding.setdefault("ports", {}).setdefault("service", port)
        references["port"] = {"kind": "port", "dependency": dependency_name, "port": "service"}
        template = "{host}:{port}"
    if requirement.get("sensitive"):
        generated = _secret_name(binding["variable"], local_names)
        secret = {"name": generated, "targets": []}
        result["local_secrets"].append(secret)
        preview_credentials[generated] = "0" * 64
        _place_secret(secret, service, _secret_variable(generated), destination)
        references["credential"] = {"kind": "credential", "name": generated}
        template = "{credential}@" + template
    binding["value"] = {"kind": "template", "template": template, "references": references}


def _matching_service(dependency_name: str, services: list, provisioning: str) -> str | None:
    """Bind a dependency only when its name is the service name or a register id."""
    from platform.emulators import emulator_by_id
    allowed = {"local": {"native", "emulated"}, "emulated": {"emulated"}, "mocked": {"mocked"}}[provisioning]
    names = [service["name"] for service in services
             if isinstance(service, dict) and isinstance(service.get("name"), str)
             and service.get("fidelity", "native") in allowed]
    if dependency_name in names:
        return dependency_name
    entry = emulator_by_id(dependency_name)
    if entry is None:
        return None
    if entry["id"] in names:
        return entry["id"]
    prefixed = "emu-" + entry["id"]
    return prefixed if prefixed in names else None


def _bind_missing_local_dependencies(result: dict, analysis: dict, execution: dict[str, str]) -> None:
    """Connect a local dependency to a matching service, or to the application when it is in-process code."""
    profile = result["profile"]
    applications = {item.get("name"): item for item in profile.get("applications", []) if isinstance(item, dict)}
    bound = {(item["repository_id"], item["component_id"], item["dependency"]) for item in result.get("dependency_bindings", [])}
    for component in analysis["components"]:
        consumer_name = execution[component["component_id"]]
        for dependency in component["dependencies"]:
            if dependency["provisioning"] not in {"local", "emulated", "mocked"}:
                continue
            identity = (component["repository_id"], component["component_id"], dependency["name"])
            if identity in bound:
                continue
            members = [name for name, item in {entry["component_id"]: entry for entry in analysis["components"]}.items()
                       if name != component["component_id"] and execution[name] == consumer_name
                       and dependency["name"] in {name, item["name"]}]
            if len(members) == 1:
                target = execution[members[0]]
            else:
                target = _matching_service(dependency["name"], profile.get("services", []), dependency["provisioning"])
            if target is None and dependency["provisioning"] == "local":
                target = consumer_name
            if target is None:
                continue
            result.setdefault("dependency_bindings", []).append({
                "repository_id": identity[0], "component_id": identity[1], "dependency": identity[2],
                "target": target, "ports": {}})
            bound.add(identity)
            if target != consumer_name and consumer_name in applications:
                depends = applications[consumer_name].setdefault("depends_on", [])
                if target not in depends:
                    depends.append(target)


def execution_targets(plan: dict, analysis: dict, repositories: dict[str, dict[str, bytes]]) -> dict[str, str]:
    components = {item["component_id"]: item for item in analysis["components"]}
    result = {name: name for name in components}
    assigned = set()
    for group in plan.get("execution_groups", []):
        application, members = group["application"], group["components"]
        if application not in components or application not in members or len(set(members)) != len(members):
            continue
        launcher = components[application]
        for name in members:
            component = components.get(name)
            if component is None or name in assigned:
                continue
            if (component["repository_id"], component["directory"]) != (launcher["repository_id"], launcher["directory"]):
                continue
            result[name] = application
            assigned.add(name)
        member_files = []
        seen_repositories = set()
        for name in members:
            component = components.get(name)
            repository_id = None if component is None else component.get("repository_id")
            if repository_id in seen_repositories or repository_id not in repositories:
                continue
            seen_repositories.add(repository_id)
            member_files.append(repositories[repository_id])
        for evidence in group["evidence"]:
            _evidence_in_snapshots(evidence, member_files)
    return result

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


def combined_source(repositories: dict[str, dict[str, bytes]], generated_files: dict[str, str]) -> dict[str, bytes]:
    result = {f"repositories/{repository}/{path}": content
              for repository, files in repositories.items() for path, content in files.items()}
    names = {path.casefold() for path in result}
    for path, content in generated_files.items():
        normalized = relative_path(path)
        if not normalized.startswith(".sandbox/") or normalized.casefold() in names:
            raise RunnerError("Generated files must be separate setup artifacts under .sandbox/.")
        names.add(normalized.casefold())
        result[normalized] = content.encode("utf-8")
    if len(result) > 10000 or sum(map(len, result.values())) > 64 * 1024 * 1024:
        raise RunnerError("Combined source and generated setup exceed the source budget.")
    return result


def _template(template: str, references: dict[str, object]) -> str:
    used = set()
    try:
        for _, name, specification, conversion in Formatter().parse(template):
            if name is None:
                continue
            if name not in references or specification or conversion:
                raise ValueError
            used.add(name)
        if used != set(references):
            raise ValueError
        return template.format_map(references)
    except (ValueError, KeyError, IndexError, AttributeError):
        raise RunnerError("A local configuration template has invalid or unused references.") from None


def _references(value: dict) -> list[dict]:
    return list(value["references"].values()) if value["kind"] == "template" else [value]


def _platform_value(value: dict, dependencies: dict[str, dict], credentials: dict[str, str]) -> object:
    kind = value["kind"]
    if kind == "literal":
        return value["value"]
    if kind == "template":
        return _template(value["template"], {name: _platform_value(reference, dependencies, credentials)
                                           for name, reference in value["references"].items()})
    if kind == "credential":
        if value["name"] not in credentials:
            raise RunnerError("A platform value references a missing generated credential. "
                              + json.dumps({"credential": value["name"],
                                            "correction": "Remove this credential reference. The platform fills an emulated connection string and generates a local credential when the setting needs one."}))
        return credentials[value["name"]]
    dependency = dependencies.get(value["dependency"])
    if dependency is None:
        raise RunnerError("A platform value references a dependency without a local binding.")
    if kind == "host":
        return dependency["target"]
    if kind == "setting":
        if SECRET_NAMES.search(value["name"]) or value["name"] not in dependency["settings"]:
            raise RunnerError("A local setting reference must name a declared non-secret service setting.")
        return dependency["settings"][value["name"]]
    port = dependency["ports"].get(value["port"])
    if port is None:
        raise RunnerError("A platform value references an undeclared dependency port.")
    if kind == "port":
        return port
    path = value["path"]
    parsed = urlsplit(path)
    if (parsed.scheme or parsed.netloc or parsed.query or parsed.fragment
            or path and not path.startswith("/") or "\\" in path
            or any(character.isspace() or ord(character) < 32 for character in path)):
        raise RunnerError("A local endpoint must use a relative path without credentials, query, or fragment.")
    return urlunsplit((value["scheme"], f"{dependency['target']}:{port}", path, "", ""))


_GENERIC_NAME_TOKENS = {"azure", "aws", "google", "cloud", "service", "local", "docker", "platform"}
_NOTE_WORDS = {
    "this", "that", "with", "from", "must", "need", "needs", "before", "after", "start", "command",
    "missing", "application", "environment", "variable", "setting", "service", "parameter", "function",
    "configure", "configured", "resolve", "required", "value", "client", "http", "https", "only",
    "when", "does", "have", "been", "should", "using", "used", "name", "names",
}


def restates_external_service(text: str, analysis: dict, *, component_id: str | None = None, reference: str | None = None) -> bool:
    """True when a blocker only repeats an external dependency that already has runtime inputs.

    A service outside the Docker simulator set is external. Its endpoint or key is supplied by the team.
    That is not an unsupported platform. A blocker that does not name such a dependency is left unchanged.
    """
    if not isinstance(text, str) or not text.strip():
        return False
    words = set(re.sub(r"[^a-z0-9]+", " ", text.casefold()).split())
    components = analysis.get("components") or []
    if component_id is not None:
        components = [item for item in components if item.get("component_id") == component_id]
    for component in components:
        for dependency in component.get("dependencies") or []:
            if not external_required(dependency):
                continue
            if reference and reference == dependency.get("name"):
                return True
            tokens = [token for token in re.sub(r"[^a-z0-9]+", " ", str(dependency.get("name") or "").casefold()).split()
                      if len(token) >= 4 and token not in _GENERIC_NAME_TOKENS]
            if tokens and all(token in words for token in tokens) and any(len(token) >= 5 for token in tokens):
                return True
    return False


def already_emulated(text: str, analysis: dict, resources: list | None = None) -> bool:
    """An emulated dependency already owns its endpoint, key, connection string, and named resources.

    The code's variable name and the emulator's resource name are both that dependency.
    A note that only repeats either one is not a new plan concern. The same check applies to every
    emulated service.
    """
    if not isinstance(text, str) or not text.strip():
        return False
    words = set(re.sub(r"[^a-z0-9]+", " ", text.casefold()).split())
    identifiers = {item.casefold() for item in re.findall(r"[A-Za-z][A-Za-z0-9_]*", text)}
    for component in analysis.get("components") or []:
        dependencies = {item.get("name"): item for item in component.get("dependencies") or [] if isinstance(item, dict)}
        for variable, requirement in (component.get("input_requirements") or {}).items():
            dependency = dependencies.get(requirement.get("dependency"))
            if dependency and dependency.get("provisioning") == "emulated" and variable.casefold() in identifiers:
                return True
        for dependency in dependencies.values():
            if dependency.get("provisioning") != "emulated":
                continue
            tokens = [token for token in re.sub(r"[^a-z0-9]+", " ", str(dependency.get("name") or "").casefold()).split()
                      if len(token) >= 4 and token not in _GENERIC_NAME_TOKENS]
            if tokens and all(token in words for token in tokens) and any(len(token) >= 5 for token in tokens):
                return True
    for resource in resources or []:
        name = str(resource.get("name") or "").casefold()
        if name and name in words:
            return True
    return False


def names_in_process_library(text: str, analysis: dict) -> bool:
    """A note that only says to resolve a library which already runs inside the application."""
    if not isinstance(text, str) or not re.search(r"resolve dependency|before requesting inputs", text, re.I):
        return False
    words = set(re.sub(r"[^a-z0-9]+", " ", text.casefold()).split())
    for component in analysis.get("components") or []:
        for dependency in component.get("dependencies") or []:
            if not isinstance(dependency, dict) or dependency.get("provisioning") != "local":
                continue
            tokens = [token for token in re.sub(r"[^a-z0-9]+", " ", str(dependency.get("name") or "").casefold()).split()
                      if len(token) >= 4 and token not in _GENERIC_NAME_TOKENS]
            if tokens and all(token in words for token in tokens) and any(len(token) >= 5 for token in tokens):
                return True
    return False


def _version_already_supplied(text: str, analysis: dict) -> bool:
    """A saved runtime version answers an older note that the version was missing."""
    if not re.search(r"version|runtime", text, re.I) or not re.search(r"not stated|not declared|remains null|unknown|unspecified|not recorded", text, re.I):
        return False
    folded = text.casefold()
    languages = [name for name in ("python", "node", "nodejs", "go", "golang", "dotnet", "java", "ruby", "php", "rust") if name in folded]
    if not languages:
        return False
    for language in languages:
        found = False
        for component in analysis.get("components") or []:
            for name, version in component.get("runtimes", {}).items():
                if name.casefold() != language:
                    continue
                found = True
                if not explicit_runtime_version(version):
                    return False
        if not found:
            return False
    return True


def dependency_blocks_plan(component: dict, dependency: dict) -> bool:
    """An unknown dependency blocks a plan only when a required setting still belongs to it."""
    if not isinstance(dependency, dict):
        return False
    if dependency.get("provisioning") == "external" and not external_required(dependency):
        return True
    if dependency.get("provisioning") != "unknown":
        return False
    return any(isinstance(requirement, dict) and requirement.get("dependency") == dependency.get("name") and requirement.get("required")
               for requirement in (component.get("input_requirements") or {}).values())


def names_unassessed_dependency(text: str, analysis: dict) -> bool:
    """A generated note for an unknown dependency that has no required setting is not a plan task."""
    if not isinstance(text, str):
        return False
    match = re.search(r"Resolve dependency ([^/\s]+)/(.+?) before requesting inputs\.?$", text.strip(), re.I)
    if match is None:
        return False
    component_id, name = match.group(1), match.group(2)
    for component in analysis.get("components") or []:
        if not isinstance(component, dict) or component.get("component_id") != component_id:
            continue
        dependency = next((item for item in component.get("dependencies") or []
                           if isinstance(item, dict) and item.get("name") == name), None)
        return dependency is not None and not dependency_blocks_plan(component, dependency)
    return False


def names_only_a_parameter(text: str, analysis: dict, repositories: dict | None) -> bool:
    """A note that only names a function parameter is not a setup concern.

    A parameter is not an environment variable. The plan must not invent one to satisfy the note.
    A note that also names a recorded setting, dependency, or runtime stays a concern.
    """
    if not isinstance(text, str) or not text.strip() or not repositories:
        return False
    parameters = _parameter_names(repositories) - {""}
    identifiers = [_fold(item) for item in re.findall(r"[A-Za-z][A-Za-z0-9_-]*", text)]
    identifiers = [item for item in identifiers if len(item) >= 4 and item not in _NOTE_WORDS]
    if not identifiers or not parameters:
        return False
    return all(item in parameters for item in identifiers)


def _fold(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", name.casefold())


def _parameter_names(repositories: dict) -> set[str]:
    from platform.facts.pack import _parameters, _settings
    found = set()
    for files in repositories.values():
        if not isinstance(files, dict):
            continue
        settings, _truncated = _settings(files)
        parameters, _limited = _parameters(files, {item["name"] for item in settings})
        found.update(_fold(item["name"]) for item in parameters)
    return found


def planning_concerns(analysis: dict, repositories: dict | None = None) -> list[str]:
    """Concerns the plan must resolve.

    An external service with a saved endpoint or key, a supplied runtime version, and an emulated
    service's settings and named resources are already resolved.
    """
    resources = []
    if repositories is not None:
        from platform.service_resources import service_resources
        resources = service_resources(analysis, repositories)
    if analysis["blockers"]:
        concerns = list(dict.fromkeys([*analysis.get("setup_concerns", []), *analysis["blockers"]]))
    elif analysis.get("resolved_blockers"):
        return [item["blocker"] for item in analysis["resolved_blockers"]
                if not already_emulated(item.get("blocker", ""), analysis, resources)]
    else:
        concerns = list(analysis.get("setup_concerns", []))
    return [item for item in concerns
            if not restates_external_service(item, analysis) and not _version_already_supplied(item, analysis)
            and not already_emulated(item, analysis, resources) and not names_in_process_library(item, analysis)
            and not names_only_a_parameter(item, analysis, repositories)
            and not names_unassessed_dependency(item, analysis)]


def _mount_linked_libraries(profile: dict, analysis: dict, repositories: dict[str, dict[str, bytes]]) -> None:
    """Put a linked snapshot on the consumer's Python path."""
    from platform.source_evidence import SourceEvidence
    links = SourceEvidence(repositories).project_links()
    providers: dict[str, list[str]] = {}
    for link in links:
        providers.setdefault(link["consumer"], [])
        if link["provider"] not in providers[link["consumer"]]:
            providers[link["consumer"]].append(link["provider"])
    components = {item["component_id"]: item for item in analysis.get("components") or []}
    for application in profile.get("applications") or []:
        if not isinstance(application, dict):
            continue
        component = components.get(application.get("name"))
        if component is None:
            continue
        paths = [f"/work/source/repositories/{provider}" for provider in providers.get(component["repository_id"], [])]
        if not paths:
            continue
        environment = application.setdefault("environment", {})
        current = environment.get("PYTHONPATH", "")
        prefix = ":".join(paths)
        environment["PYTHONPATH"] = prefix if not current else prefix + ":" + current

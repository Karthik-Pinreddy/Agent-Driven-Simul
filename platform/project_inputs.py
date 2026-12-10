"""Validated agent findings and project-scoped, write-only input values."""

import ctypes
import json
import math
import os
import re
import shlex
import tempfile
import threading
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

from cryptography.fernet import Fernet, InvalidToken
from jsonschema import Draft202012Validator, FormatChecker
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

from platform.errors import ReviewError, RunnerError
from platform.profile import MAX_ENVIRONMENT_ENTRIES, relative_path
from platform.redact import SECRET_NAMES, sensitive_value
from platform.setting_facts import inspect_source

SECRET_MARKER = {"$secret": "configured"}
EVIDENCE_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["path", "line"],
    "properties": {"path": {"type": "string", "minLength": 1, "maxLength": 500},
                   "line": {"type": "integer", "minimum": 1}},
}
LOCAL_ASSESSMENT_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["candidate", "outcome", "reason", "unmet_capabilities"],
    "properties": {
        "candidate": {"type": ["string", "null"], "minLength": 1, "maxLength": 200},
        "outcome": {"enum": ["compatible", "incompatible", "unknown"]},
        "reason": {"type": "string", "minLength": 1, "maxLength": 1500},
        "documentation": {"type": "array", "maxItems": 8, "items": {
            "type": "object", "additionalProperties": False, "required": ["url", "line"],
            "properties": {"url": {"type": "string", "minLength": 1, "maxLength": 2000},
                           "line": {"type": "integer", "minimum": 1}}}},
        "unmet_capabilities": {"type": "array", "maxItems": 32,
                               "items": {"type": "string", "minLength": 1, "maxLength": 500}}},
}
REPOSITORY_DISPOSITIONS_SCHEMA = {"type": "array", "minItems": 1, "maxItems": 10000, "items": {
    "type": "object", "additionalProperties": False,
    "required": ["repository_id", "role", "component_ids", "reason", "evidence"],
    "properties": {"repository_id": {"type": "string", "pattern": "^[a-f0-9]{32}$"},
                   "role": {"enum": ["application", "supporting", "excluded"]},
                   "component_ids": {"type": "array", "uniqueItems": True, "maxItems": 32, "items": {"type": "string"}},
                   "reason": {"type": "string", "minLength": 1, "maxLength": 1500},
                   "evidence": {"type": "array", "minItems": 1, "maxItems": 8, "items": EVIDENCE_SCHEMA}},
}}
REQUIREMENT_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["type", "required", "sensitive", "reason", "binding", "evidence", "provided_by", "dependency"],
    "properties": {
        "type": {"enum": ["string", "integer", "number", "boolean", "array", "object"]},
        "required": {"type": "boolean"}, "sensitive": {"type": "boolean"},
        "reason": {"type": "string", "minLength": 1, "maxLength": 1500},
        "binding": {"enum": ["environment", "configuration"]},
        "provided_by": {"enum": ["platform", "team"]},
        "dependency": {"type": ["string", "null"], "minLength": 1, "maxLength": 120},
        "environment_override": {"type": "object", "additionalProperties": False, "required": ["name", "evidence"],
                     "properties": {"name": {"type": "string", "pattern": "^[A-Za-z_][A-Za-z0-9_.-]*$"},
                            "evidence": {"type": "array", "minItems": 1, "maxItems": 8, "items": EVIDENCE_SCHEMA}}},
        "format": {"enum": ["uri", "http_url", "https_url", "hostname", "email"]},
        "minimum": {"type": "number"}, "maximum": {"type": "number"},
        "enum": {"type": "array", "minItems": 1, "maxItems": 32,
                 "items": {"type": ["string", "number", "boolean"]}},
        "evidence": {"type": "array", "minItems": 1, "maxItems": 8, "items": EVIDENCE_SCHEMA},
    },
}
ANALYSIS_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["summary", "components", "connections", "blockers", "limitations", "repository_dispositions"],
    "properties": {
        "summary": {"type": "string", "minLength": 1, "maxLength": 5000},
        "repository_dispositions": REPOSITORY_DISPOSITIONS_SCHEMA,
        "components": {"type": "array", "minItems": 1, "maxItems": 32, "items": {
            "type": "object", "additionalProperties": False,
            "required": ["repository_id", "component_id", "name", "kind", "directory", "runtimes",
                         "entrypoints", "dependencies", "input_requirements", "evidence"],
            "properties": {
                "repository_id": {"type": "string", "pattern": "^[a-f0-9]{32}$"},
                "component_id": {"type": "string", "pattern": "^[a-z][a-z0-9-]{0,39}$"},
                "name": {"type": "string", "minLength": 1, "maxLength": 120},
                "kind": {"type": "string", "minLength": 1, "maxLength": 100},
                "directory": {"type": "string", "minLength": 1, "maxLength": 500},
                "runtimes": {"type": "object", "minProperties": 1, "maxProperties": 16,
                             "additionalProperties": {"type": ["string", "null"], "maxLength": 200}},
                "entrypoints": {"type": "array", "maxItems": 16,
                                "description": "When a file in this component starts a localhost process, include that file and the localhost command copied from it. Do not invent a serve command or a port here.",
                                "items": {"type": "string", "maxLength": 1000}},
                "dependencies": {"type": "array", "maxItems": 32, "items": {
                    "type": "object", "additionalProperties": False,
                    "required": ["name", "provisioning", "reason", "capabilities", "evidence"],
                    "properties": {"name": {"type": "string", "minLength": 1, "maxLength": 120},
                                   "provisioning": {"enum": ["local", "emulated", "external", "mocked", "unknown"]},
                                   "simulation": {"enum": ["mock", "real"],
                                                  "description": "Platform-recorded team choice for an external service. Not a model output."},
                                   "external_provisioning": {"const": "external"},
                                   "local_assessment": LOCAL_ASSESSMENT_SCHEMA,
                                   "reason": {"type": "string", "minLength": 1, "maxLength": 1500},
                                   "capabilities": {"type": "array", "minItems": 1, "maxItems": 32,
                                                    "items": {"type": "string", "minLength": 1, "maxLength": 500}},
                                   "evidence": {"type": "array", "minItems": 1, "maxItems": 8, "items": EVIDENCE_SCHEMA}},
                }},
                "input_requirements": {"type": "object", "maxProperties": MAX_ENVIRONMENT_ENTRIES,
                                       "propertyNames": {"pattern": "^[^\\x00-\\x1f\\x7f]{1,180}$"},
                                       "additionalProperties": REQUIREMENT_SCHEMA},
                "evidence": {"type": "array", "minItems": 1, "maxItems": 16, "items": EVIDENCE_SCHEMA},
            },
        }},
        "connections": {"type": "array", "maxItems": 64, "items": {
            "type": "object", "additionalProperties": False, "required": ["source", "target", "description"],
            "properties": {"source": {"type": "string", "maxLength": 40},
                           "target": {"type": "string", "maxLength": 200},
                           "description": {"type": "string", "maxLength": 1500}},
        }},
        "blockers": {"type": "array", "maxItems": 32, "items": {"type": "string", "maxLength": 2000}},
        "limitations": {"type": "array", "maxItems": 32, "items": {"type": "string", "maxLength": 2000}},
    },
}


class InputError(RunnerError):
    def __init__(self, fields: list[dict]):
        super().__init__("Some required inputs are missing or invalid. Correct the indicated fields and submit again.")
        self.fields = fields


def strict_json(value: str | bytes) -> dict:
    def unique(pairs):
        result = {}
        for key, item in pairs:
            if key in result:
                raise RunnerError("Duplicate JSON object keys are not accepted.")
            result[key] = item
        return result

    def reject_constant(value):
        raise RunnerError("JSON numbers must be finite.")

    def finite_float(value):
        number = float(value)
        if not math.isfinite(number):
            raise RunnerError("JSON numbers must be finite.")
        return number

    try:
        result = json.loads(value, object_pairs_hook=unique, parse_constant=reject_constant, parse_float=finite_float)
    except (ValueError, TypeError, RecursionError):
        raise RunnerError("Invalid JSON. Check commas, quotes, and matching brackets.") from None
    if not isinstance(result, dict):
        raise RunnerError("A JSON object is required.")
    return result


def source_directories(files: dict[str, bytes]) -> list[str]:
    return sorted({".", *(str(parent) for path in files for parent in PurePosixPath(path).parents)})


_LAUNCH_CALL = re.compile(
    r"subprocess\.(?:Popen|run|call|check_call|check_output)|os\.(?:system|popen)\(|"
    r"child_process\.(?:spawn|exec|fork)|Process\.Start|ProcessBuilder|exec\.Command\(|Runtime\.getRuntime\(\)\.exec")
_LOOPBACK = re.compile(r"localhost|127\.0\.0\.1", re.I)
_PORT_FLAG = re.compile(r"(?:^|[\s\"'=])--?(?:p|port)\b|port\s*[:=]", re.I)
_SELF_LISTEN = re.compile(r"\.listen\s*\(|\.bind\s*\(|\b(?:HTTPServer|TCPServer|create_server)\s*\(|\b(?:uvicorn|gunicorn|hypercorn)\.run\s*\(|\.run\s*\([^)]*port", re.I)
_LANGUAGE_PROGRAMS = {"python", "python3", "node", "nodejs", "ruby", "php", "java", "dotnet"}
_STDLIB = {"os", "sys", "re", "json", "time", "subprocess", "pathlib", "typing", "collections", "itertools",
           "functools", "datetime", "math", "logging", "argparse", "shutil", "tempfile", "io", "abc", "enum",
           "dataclasses", "contextlib", "threading", "socket", "http", "urllib", "hashlib", "uuid", "copy"}
_IMPORT = re.compile(r"^(?:import|from)\s+([A-Za-z_][\w.]*)(?:\s+as\s+([A-Za-z_]\w*))?")
_QUOTED = re.compile(r"""['\"]([^'\"]+)['\"]""")
_SOURCE_SUFFIXES = {".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".cs", ".java", ".go", ".rb", ".php", ".rs"}
_SKIPPED_DIRECTORIES = {"test", "tests", "__pycache__", "node_modules", "vendor", ".venv", "venv", "dist", "build", ".sandbox"}


def command_port(command: list[str]) -> int | None:
    """Use a port written in the command. No program has a built-in port."""
    pending = False
    for arg in command:
        flag, separator, value = arg.partition("=")
        name = flag.lstrip("-").casefold().replace("_", "-").replace(".", "-")
        is_port = name == "port" or name.endswith("-port")
        if pending and arg.isdigit():
            return int(arg)
        if separator and is_port and value.isdigit():
            return int(value)
        pending = is_port and not separator
    return None


def command_tokens(entry: str) -> list[str] | None:
    if not isinstance(entry, str) or " " not in entry.strip():
        return None
    try:
        command = shlex.split(entry)
    except ValueError:
        return None
    return command or None


def page_and_child(component: dict) -> tuple[list[str], list[list[str]]] | None:
    """The first command is the program a person opens. A later loopback command is the child."""
    commands = [command for entry in component.get("entrypoints") or [] if (command := command_tokens(entry))]
    if len(commands) < 2 or not any(_LOOPBACK.search(" ".join(command)) for command in commands[1:]):
        return None
    return commands[0], commands[1:]


def launch_file(files: dict[str, bytes], directory: str) -> str | None:
    """A source file that starts a process on a loopback address."""
    root = directory if directory not in ("", ".") else ""
    for path in sorted(files):
        suffix = PurePosixPath(path).suffix.casefold()
        parts = PurePosixPath(path).parts
        if suffix not in _SOURCE_SUFFIXES or any(part.casefold() in _SKIPPED_DIRECTORIES for part in parts[:-1]):
            continue
        if root and path != root and not path.startswith(root + "/"):
            continue
        content = files[path]
        if len(content) > 256 * 1024 or b"\0" in content[:1024]:
            continue
        text = content.decode("utf-8", errors="replace")
        if _LAUNCH_CALL.search(text) and _LOOPBACK.search(text) and _PORT_FLAG.search(text):
            return path
    return None


def file_opens_port(text: str) -> bool:
    """A listen call written outside the command that starts the child process."""
    return any(not _LAUNCH_CALL.search(line) and _SELF_LISTEN.search(line) for line in text.splitlines())


def runs_file_with_language(command: list[str], filename: str) -> bool:
    """True when the command is the language tool executing the file rather than its runner."""
    if not command:
        return False
    program = PurePosixPath(command[0]).name.casefold().removesuffix(".exe")
    if program == "go" and len(command) > 2 and command[1] == "run":
        arguments = command[2:]
    elif program in _LANGUAGE_PROGRAMS:
        if program in {"python", "python3"} and "-m" in command:
            index = command.index("-m")
            module = command[index + 1] if index + 1 < len(command) else ""
            if module and module != PurePosixPath(filename).stem:
                return False
        arguments = command[1:]
    else:
        return False
    return any(token == filename or token.endswith("/" + filename) for token in arguments)


def child_command_text(text: str) -> str | None:
    """The quoted command written next to a localhost process launch."""
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if not _LAUNCH_CALL.search(line):
            continue
        collected = []
        for follow in lines[index:index + 12]:
            collected.extend(_QUOTED.findall(follow))
            if collected and _LOOPBACK.search(follow) and ")" in follow:
                break
        if any(_LOOPBACK.search(part) for part in collected):
            return " ".join(collected)
    return None


def declared_program(text: str) -> str | None:
    """The one non-library import that this file calls at module scope."""
    imported = {}
    for line in text.splitlines():
        if not line.strip() or line[0] in " \t":
            continue
        match = _IMPORT.match(line.strip())
        if not match:
            continue
        module = match.group(1).split(".")[0]
        alias = match.group(2) or module
        if module not in _STDLIB:
            imported[alias] = module
    called = []
    for line in text.splitlines():
        if not line.strip() or line[0] in " \t":
            continue
        for alias, module in imported.items():
            if re.search(rf"\b{re.escape(alias)}\s*[.(]", line):
                called.append(module)
    programs = list(dict.fromkeys(called))
    return programs[0] if len(programs) == 1 else None


def _cites_launch(component: dict, path: str) -> bool:
    name = PurePosixPath(path).name
    for item in component.get("evidence") or []:
        if isinstance(item, dict) and item.get("path") in {path, name}:
            return True
    return any(isinstance(entry, str) and (name in entry or path in entry) for entry in component.get("entrypoints") or [])


def launch_owners(components: list[dict], repositories: dict[str, dict[str, bytes]]) -> list[dict]:
    """The component that owns a file which starts a localhost process.

    A component that cites the file owns it. When none cite it, one component in that directory does.
    Other components in the same directory keep their own entrypoints.
    """
    grouped: dict[tuple[str, str], list[dict]] = {}
    for component in components:
        files = repositories.get(component.get("repository_id"), {})
        path = launch_file(files, str(component.get("directory") or "."))
        if path:
            grouped.setdefault((component.get("repository_id"), path), []).append(component)
    owners = []
    for (_repository, path), group in grouped.items():
        cited = [component for component in group if _cites_launch(component, path)]
        owners.extend(cited or group[:1])
    return owners


def local_process_correction(component: dict, files: dict[str, bytes]) -> str | None:
    path = launch_file(files, str(component.get("directory") or "."))
    if path is None:
        return None
    name = PurePosixPath(path).name
    entries = [entry for entry in component.get("entrypoints") or [] if isinstance(entry, str)]
    if any(name in entry for entry in entries) and any(_LOOPBACK.search(entry) for entry in entries):
        return None
    text = files[path].decode("utf-8", errors="replace")
    child = child_command_text(text) or "the localhost command written in the file"
    return ("A source file starts a process on localhost. Record that file and the command written in it. "
            + json.dumps({"component_id": component["component_id"], "launch_file": path, "localhost_command": child,
                          "correction": f"Put {name} in the entrypoints. Put this localhost command next, copied from the file: {child}. "
                                        "Do not invent a serve command or a port in the findings."}))


def local_process_messages(components: list[dict], repositories: dict[str, dict[str, bytes]]) -> list[tuple[str, str]]:
    messages = []
    for component in launch_owners(components, repositories):
        message = local_process_correction(component, repositories.get(component.get("repository_id"), {}))
        if message:
            messages.append((component["component_id"], message))
    return messages


def listening_start_correction(component: dict, files: dict[str, bytes], start: list[str]) -> str | None:
    """Planning must start the program a launch file is written for, not the child process."""
    path = launch_file(files, str(component.get("directory") or "."))
    if path is None or not isinstance(start, list):
        return None
    text = files[path].decode("utf-8", errors="replace")
    if file_opens_port(text):
        return None
    name = PurePosixPath(path).name
    program = declared_program(text)
    start_text = " ".join(token for token in start if isinstance(token, str))
    child = child_command_text(text)
    child_tokens = command_tokens(child) if child else None
    child_port = command_port(child_tokens) if child_tokens else None
    page_port = command_port([token for token in start if isinstance(token, str)])
    page_ready = bool(page_port) and page_port != child_port and not runs_file_with_language(start, name)
    if program and program.casefold() in start_text.casefold() and page_ready:
        return None
    if not program and page_ready and not _LOOPBACK.search(start_text):
        return None
    if program:
        correction = f"Start the command that uses {program} and stays listening on the page's own port."
    else:
        correction = f"Start the command for the program {name} is written for, on that program's own listening port."
    correction += " The port written on the localhost child belongs to that child. The page calls the child there. Choose a different listening port for the page. Do not put the child's port on the page command, and do not publish the child's port."
    correction += " Do not execute the file with the language interpreter alone, and do not start the localhost child command."
    if child:
        correction += f" The child command written in the file is: {child}."
    return ("The start command does not stay listening on the page's own port. "
            + json.dumps({"component_id": component.get("component_id"), "launch_file": path, "correction": correction}))


_START_GAP = re.compile(r"start command|application start|page-listening|listening start", re.I)
_CHILD_ONLY = re.compile(r"localhost child|only document|findings only|no valid", re.I)
_CONCRETE_PLATFORM_LIMIT = re.compile(r"windows|named pipe|gpu|display|dbus|systemd|ioctl|kernel|privilege|device", re.I)


def page_start_blocker_error(component: dict, files: dict[str, bytes], text: str) -> str | None:
    """A localhost child does not block the one page program the file names."""
    if _CONCRETE_PLATFORM_LIMIT.search(text or "") or not (_START_GAP.search(text or "") and _CHILD_ONLY.search(text or "")):
        return None
    path = launch_file(files, str(component.get("directory") or "."))
    if path is None:
        return None
    source = files[path].decode("utf-8", errors="replace")
    if file_opens_port(source):
        return None
    program = declared_program(source)
    if not program:
        return None
    child = child_command_text(source)
    child_tokens = command_tokens(child) if child else None
    child_port = command_port(child_tokens) if child_tokens else None
    correction = f"Start the command that uses {program} and stays listening on the page's own port."
    correction += " The port written on the localhost child belongs to that child. Choose a different listening port for the page."
    if child_port is not None:
        correction += f" Do not use port {child_port} for the page."
    correction += " Do not submit a blocker for the missing page command. Submit the application plan with blockers []."
    return (f"{path} names the page program {program} and launches a localhost child. "
            + json.dumps({"component_id": component.get("component_id"), "launch_file": path, "correction": correction}))


def validate_analysis(value: dict, repositories: dict[str, dict[str, bytes]], *, environment_cache: dict | None = None) -> dict:
    containers = value.get("emulator_containers") if isinstance(value, dict) else None
    if isinstance(value, dict) and "emulator_containers" in value:
        value = {key: item for key, item in value.items() if key != "emulator_containers"}
    errors = list(Draft202012Validator(ANALYSIS_SCHEMA).iter_errors(value))
    if errors:
        details = []
        seen_constraints = set()
        for error in errors:
            identity = (tuple(error.absolute_path), tuple(error.absolute_schema_path))
            if identity in seen_constraints:
                continue
            seen_constraints.add(identity)
            schema = ANALYSIS_SCHEMA
            location = []
            for part in error.absolute_path:
                if isinstance(part, int):
                    location.append(part)
                    schema = schema.get("items", {})
                elif part in schema.get("properties", {}):
                    location.append(part)
                    schema = schema["properties"][part]
                else:
                    location.append("*")
                    schema = schema.get("additionalProperties", {})
                if not isinstance(schema, dict):
                    schema = {}
            detail = {"location": location, "schema_path": list(error.absolute_schema_path),
                      "constraint": error.validator, "expected": error.validator_value}
            if error.validator == "required":
                detail.update(missing=[name for name in error.validator_value if name not in error.instance],
                              correction="Return the complete result, not only corrected fields.")
            elif error.validator == "maxItems":
                detail.update(actual_count=len(error.instance),
                              correction=f"Shorten this array to at most {error.validator_value} entries.")
            details.append(detail)
            if len(details) == 5:
                break
        raise RunnerError("The model returned an invalid findings structure; no analysis was saved. "
                          "Correct these schema constraints: " + json.dumps(details))
    result = json.loads(json.dumps(value))
    environment_cache = {} if environment_cache is None else environment_cache
    seen = set()
    review: list[tuple[str, str]] = []

    def review_component(component_id: str, message: str) -> None:
        review.append((component_id, message))

    for component_index, component in enumerate(result["components"]):
        if component["component_id"] in seen:
            raise RunnerError("The model returned duplicate component identities.")
        seen.add(component["component_id"])
        files = repositories.get(component["repository_id"])
        if files is None:
            raise RunnerError("The model referenced a repository outside this project.")
        directory = relative_path(component["directory"])
        if directory != "." and not any(path.startswith(directory + "/") for path in files):
            available = source_directories(files)
            raise RunnerError("The model referenced a component directory that does not exist. "
                              + json.dumps({"location": ["components", component_index, "directory"],
                                            "valid_directories": available[:50], "total_directories": len(available),
                                            "correction": "Use an exact repository-relative directory; '.' is the snapshot root. "
                                            "Do not use a filename, ZIP name, absolute path, or runtime repositories/ prefix. "
                                            "Use list_directories to inspect additional choices."}))
        component["directory"] = directory
        host_version = _host_version_used_as_language(files, directory, component["runtimes"])
        if host_version:
            review_component(component["component_id"], host_version)
        invalid_runtimes = [name for name in component["runtimes"] if runtime_metadata_name(name)]
        if invalid_runtimes:
            review_component(component["component_id"],
                             "Configuration/schema versions and extension bundles are not executable runtime versions. "
                             + json.dumps({"component_id": component["component_id"], "invalid_runtime_names": invalid_runtimes,
                                           "correction": "Keep only executable runtimes/toolchains in runtimes. Use null when their original version is unknown; do not copy file-format versions."}))
        parsed_sources = environment_cache.setdefault(component["repository_id"], {})
        for evidence in component["evidence"]:
            _cited_line(component["component_id"], evidence, files, review_component)
        dependencies = {}
        for dependency_index, dependency in enumerate(component["dependencies"]):
            if dependency["name"] in dependencies:
                raise RunnerError("Dependency names must be unique within each component.")
            dependencies[dependency["name"]] = dependency
            for evidence in dependency["evidence"]:
                _cited_line(component["component_id"], evidence, files, review_component)
            assessment = dependency.get("local_assessment")
            location = json.dumps({"location": ["components", component_index, "dependencies", dependency_index],
                                   "component_id": component["component_id"], "dependency": dependency["name"]})
            if assessment is not None and dependency["provisioning"] != "external":
                if assessment["outcome"] == "compatible" and (assessment["unmet_capabilities"] or not assessment["candidate"]):
                    review_component(component["component_id"], "A compatible local assessment needs a named candidate and no unmet capabilities. " + location)
                if assessment["outcome"] == "incompatible" and not assessment["unmet_capabilities"]:
                    review_component(component["component_id"], "An incompatible local assessment must name the actual capability or fidelity gaps. " + location)
                if dependency["provisioning"] in {"local", "emulated", "mocked"} and assessment["outcome"] != "compatible":
                    review_component(component["component_id"], "Locally provided dependencies require a compatible local assessment. " + location)
            if dependency["provisioning"] == "external" and not external_required(dependency):
                dependency["provisioning"] = "unknown"
                dependency.pop("local_assessment", None)
            if dependency["provisioning"] == "unknown":
                result["blockers"].append(f"Resolve dependency {component['component_id']}/{dependency['name']} before requesting inputs.")
        dropped_inputs = []
        for input_index, (variable, requirement) in enumerate(component["input_requirements"].items()):
            excerpts = []
            citation_failed = False
            for item in requirement["evidence"]:
                text = _cited_line(component["component_id"], item, files, review_component)
                if text is None:
                    citation_failed = True
                else:
                    excerpts.append(text)
            if citation_failed:
                continue
            pattern = re.compile(r"(?<![A-Za-z0-9_])" + re.escape(variable) + r"(?![A-Za-z0-9_])")
            field = json.dumps({"component_id": component["component_id"], "variable": variable,
                                "location": ["components", component_index, "input_requirements", variable]})
            if not any(pattern.search(excerpt) for excerpt in excerpts):
                found = _environment_read(variable, files, parsed_sources) if requirement.get("binding") == "environment" else None
                if not found:
                    dropped_inputs.append(variable)
                    continue
                requirement["evidence"] = [{"path": found[0], "line": found[1]}]
                excerpts = [files[found[0]].decode("utf-8", errors="replace").splitlines()[found[1] - 1]]
            if requirement.get("format") and requirement["type"] != "string":
                review_component(component["component_id"], "A formatted input must have a string type. " + field)
                continue
            if requirement["binding"] == "environment" and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]*", variable):
                review_component(component["component_id"], "An environment input does not match an environment-variable name. " + field)
                continue
            override = requirement.get("environment_override")
            if override is not None:
                if requirement["binding"] != "configuration":
                    review_component(component["component_id"], "Only file-based configuration may declare an environment override. " + field)
                    continue
                pattern = re.compile(r"(?<![A-Za-z0-9_])" + re.escape(override["name"]) + r"(?![A-Za-z0-9_])")
                override_lines = []
                override_failed = False
                for item in override["evidence"]:
                    text = _cited_line(component["component_id"], item, files, review_component)
                    if text is None:
                        override_failed = True
                    else:
                        override_lines.append(text)
                if override_failed or not any(pattern.search(excerpt) for excerpt in override_lines):
                    review_component(component["component_id"], "A configuration override is not supported by its cited source. " + field)
                    continue
            elif requirement["binding"] == "configuration" and requirement["required"]:
                result["blockers"].append(f"No evidenced environment override for {component['component_id']}/{variable}; file-based input injection is unsupported.")
            binding_name = override["name"] if override else variable
            binding_evidence = override["evidence"] if override else requirement["evidence"]
            supported = ((requirement["binding"] == "environment" or override is not None)
                and _environment_key_evidenced(binding_name, binding_evidence, files, parsed_sources))
            if not supported and requirement["binding"] == "environment":
                found = _environment_read(binding_name, files, parsed_sources)
                if found:
                    requirement["evidence"] = [{"path": found[0], "line": found[1]}]
                    supported = True
            requirement["binding_supported"] = supported
            if supported and parsed_sources.get("__defaults__", {}).get(binding_name):
                requirement["required"] = False
            if not requirement["binding_supported"] and (requirement["binding"] == "environment" or override is not None):
                dropped_inputs.append(variable)
                continue
            if requirement["required"] and not requirement["binding_supported"]:
                result["blockers"].append(f"Verify the setup configuration binding for {component['component_id']}/{variable}; "
                                          "ordinary application parameters are not environment inputs.")
            dependency = dependencies.get(requirement["dependency"])
            if requirement["dependency"] is not None and dependency is None:
                review_component(component["component_id"],
                                 "A configuration value references an unknown component dependency. " + field)
                continue
            if dependency is not None:
                provisioning = dependency["provisioning"]
                if provisioning in {"local", "emulated", "mocked"} and requirement["provided_by"] != "platform":
                    review_component(component["component_id"],
                                     "Locally provided dependency settings must be resolved by the platform, not requested from the team. " + field)
                if provisioning == "external" and requirement["provided_by"] != "team":
                    review_component(component["component_id"],
                                     "External dependency settings cannot be invented as platform-provided values. " + field)
            requirement["sensitive"] = requirement["sensitive"] or bool(SECRET_NAMES.search(variable))
            requirement["status"] = ("platform_pending" if requirement["provided_by"] == "platform"
                                     else "missing" if requirement["required"] else "not_requested")
        for variable in dropped_inputs:
            component["input_requirements"].pop(variable, None)
    for component_id, message in local_process_messages(result["components"], repositories):
        review_component(component_id, message)
    for connection_index, connection in enumerate(result["connections"]):
        if connection["source"] not in seen:
            raise RunnerError("The model referenced an unknown connection source. "
                              + json.dumps({"location": ["connections", connection_index, "source"],
                                            "source": connection["source"], "valid_component_ids": sorted(seen),
                                            "correction": "Use an existing component ID. On the model interface, nest the connection "
                                            "under its owning component and omit source; the platform derives it."}))
    align_snapshot_roles(result, repositories)
    validate_repository_coverage(result, repositories)
    for disposition in result["repository_dispositions"]:
        if disposition["role"] == "excluded":
            result["blockers"].append(f"Repository {disposition['repository_id']} was excluded: {disposition['reason']}")
    result["blockers"] = list(dict.fromkeys(result["blockers"]))
    if containers is not None:
        result["emulator_containers"] = containers
    if review:
        detail = review[0][1] if len(review) == 1 else (
            "Valid components were kept. Correct only these components: " + " ".join(message for _component_id, message in review[:5]))
        raise ReviewError(detail, {component_id for component_id, _message in review}, result)
    return result


def _cited_line(component_id: str, evidence: dict, files: dict[str, bytes], review_component) -> str | None:
    try:
        return _evidence_text(evidence, files)
    except RunnerError as error:
        review_component(component_id, str(error))
        return None


def _locate_cited_path(path: str, files: dict[str, bytes]) -> str | None:
    """Map a cited path onto one stored file. Upload folders and repository prefixes are not stored."""
    if path in files:
        return path
    parts = path.split("/")
    if len(parts) > 1 and "/".join(parts[1:]) in files:
        return "/".join(parts[1:])
    if len(parts) > 2 and parts[0] == "repositories" and "/".join(parts[2:]) in files:
        return "/".join(parts[2:])
    leaf = parts[-1]
    matches = [name for name in files if name == leaf or name.endswith("/" + leaf)]
    if len(matches) == 1:
        return matches[0]
    return None


def _evidence_text(evidence: dict, files: dict[str, bytes]) -> str:
    path = _locate_cited_path(relative_path(evidence["path"]), files)
    if path is None:
        raise RunnerError("The model cited a file that is not in this project. "
                          + json.dumps({"path": evidence.get("path"),
                                        "correction": "Cite a path from this snapshot's findings. "
                                        "Do not prefix the upload folder or repositories/<id>."}))
    evidence["path"] = path
    lines = files[path].decode("utf-8", errors="replace").splitlines()
    if evidence["line"] > len(lines):
        raise RunnerError("The model cited a source line that does not exist. "
                          + json.dumps({"path": path, "requested_line": evidence["line"], "line_count": len(lines),
                                        "correction": "Use the numbered lines returned by source tools, not excerpt-relative line numbers."}))
    return lines[evidence["line"] - 1]


def environment_keys(path: str, content: bytes) -> dict[str, set[int]]:
    return {name: set(fact.lines) for name, fact in inspect_source(path, content).settings.items()}


def _index_project_settings(files: dict[str, bytes], parsed: dict) -> dict[str, bool]:
    """Index environment reads, including names passed through a helper, and whether each has a default."""
    if "__defaults__" in parsed:
        return parsed["__defaults__"]
    from platform.setting_facts import link_python_settings
    defaults: dict[str, bool] = {}

    def note(name: str, has_default: bool) -> None:
        defaults[name] = has_default if name not in defaults else defaults[name] and has_default

    for path, content in files.items():
        bucket = parsed.setdefault(path, {})
        for name, fact in inspect_source(path, content).settings.items():
            bucket.setdefault(name, set()).update(fact.lines)
            note(name, fact.has_default)
    for path, extra in link_python_settings(files).items():
        bucket = parsed.setdefault(path, {})
        for name, fact in extra.items():
            bucket.setdefault(name, set()).update(fact.lines)
            note(name, fact.has_default)
    parsed["__defaults__"] = defaults
    return defaults


def _environment_key_evidenced(name: str, evidence: list[dict], files: dict[str, bytes], parsed: dict) -> bool:
    _index_project_settings(files, parsed)
    for citation in evidence:
        _evidence_text(citation, files)
        path, number = citation["path"], citation["line"]
        if path not in parsed:
            parsed[path] = environment_keys(path, files[path])
        if number in parsed[path].get(name, set()):
            return True
    return False


def _environment_read(name: str, files: dict[str, bytes], parsed: dict) -> tuple[str, int] | None:
    """The source line that reads this environment name, independent of the cited line."""
    _index_project_settings(files, parsed)
    for path, content in files.items():
        if path not in parsed:
            parsed[path] = environment_keys(path, content)
        lines = parsed[path].get(name)
        if lines:
            return path, min(lines)
    return None


_PROGRAM = re.compile(
    r"\b(streamlit|gradio|flask|fastapi|django|starlette|uvicorn|gunicorn|express|react-scripts|createServer)\b",
    re.I)
_SKIPPED_PROGRAM_DIRS = {"test", "tests", "__tests__", "node_modules", "venv", ".venv", "dist", "build"}


def _program_file(files: dict[str, bytes]) -> str | None:
    """A file that starts its own application, rather than a library used by one."""
    for path, content in sorted(files.items()):
        parts = path.split("/")
        if any(part.casefold() in _SKIPPED_PROGRAM_DIRS for part in parts[:-1]):
            continue
        leaf = parts[-1].casefold()
        if leaf in {"host.json", "function.json", "dockerfile"}:
            return path
        if leaf == "package.json" and len(content) <= 200_000:
            try:
                scripts = json.loads(content.decode("utf-8", "replace")).get("scripts") or {}
            except (UnicodeError, json.JSONDecodeError):
                scripts = {}
            if isinstance(scripts, dict) and any(name in scripts for name in ("start", "dev", "serve")):
                return path
        if len(content) > 256_000 or b"\0" in content[:1024]:
            continue
        if _PROGRAM.search(content.decode("utf-8", "replace")):
            return path
    return launch_file(files, ".")


def _component_id(stem: str, used: set[str]) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", stem.casefold()).strip("-") or "app"
    if not base[0].isalpha():
        base = "app-" + base
    base = base[:40].strip("-") or "app"
    candidate = base
    number = 2
    while candidate in used:
        suffix = f"-{number}"
        candidate = (base[:40 - len(suffix)] + suffix).strip("-")
        number += 1
    used.add(candidate)
    return candidate


def align_snapshot_roles(analysis: dict, repositories: dict[str, dict[str, bytes]]) -> None:
    """Give every upload a role that matches its files.

    A ZIP or repository that starts its own program becomes its own application.
    A ZIP or repository that only supplies code for those programs becomes supporting.
    One upload is unchanged when it already has its component.
    """
    if not isinstance(analysis.get("components"), list) or not isinstance(analysis.get("repository_dispositions"), list):
        return
    from platform.source_evidence import SourceEvidence
    from platform.source_versions import detected_runtimes
    components = analysis["components"]
    used = {item.get("component_id") for item in components if isinstance(item, dict)}
    owned: dict[str, list[str]] = {}
    for component in components:
        if isinstance(component, dict) and component.get("repository_id") in repositories:
            owned.setdefault(component["repository_id"], []).append(component["component_id"])
    for repository, files in repositories.items():
        if owned.get(repository):
            continue
        entry = _program_file(files)
        if entry is None or not files.get(entry, b"").splitlines():
            continue
        component_id = _component_id(PurePosixPath(entry).stem, used)
        runtimes = {name: version for name, version in (detected_runtimes(files, ".") or {}).items() if version}
        if not runtimes:
            for other in components:
                if not isinstance(other, dict):
                    continue
                borrowed = {name: version for name, version in (other.get("runtimes") or {}).items() if version}
                if borrowed:
                    runtimes = borrowed
                    break
        if not runtimes:
            runtimes = {"python": "3.12"}
        requirements = {}
        for item in SourceEvidence({repository: files}).summary(repository, [entry]):
            if item.get("kind") != "environment" or item.get("has_default"):
                continue
            name = item["variable"]
            requirements[name] = {
                "type": "string", "required": True, "sensitive": bool(SECRET_NAMES.search(name)),
                "reason": "The program reads this value and does not set a default.",
                "binding": "environment", "provided_by": "team", "dependency": None,
                "evidence": [{"path": item["path"], "line": item["line"]}]}
        components.append({
            "repository_id": repository, "component_id": component_id, "name": component_id,
            "kind": "application", "directory": ".", "runtimes": runtimes, "entrypoints": [entry],
            "dependencies": [], "input_requirements": requirements,
            "evidence": [{"path": entry, "line": 1}]})
        owned.setdefault(repository, []).append(component_id)
    _link_program_calls(analysis, repositories)
    application_ids = [component_id for ids in owned.values() for component_id in ids]
    links = SourceEvidence(repositories).project_links()
    linked_consumers: dict[str, set[str]] = {}
    for link in links:
        linked_consumers.setdefault(link["provider"], set()).update(
            component_id for component_id in owned.get(link["consumer"], []))
    for item in analysis["repository_dispositions"]:
        if not isinstance(item, dict) or item.get("repository_id") not in repositories:
            continue
        ids = owned.get(item["repository_id"], [])
        if ids:
            item["role"] = "application"
            item["component_ids"] = ids
            continue
        consumers = sorted(linked_consumers.get(item["repository_id"], set())) or [
            component_id for component_id in application_ids if component_id not in ids]
        if consumers:
            item["role"] = "supporting"
            item["component_ids"] = consumers


def _link_program_calls(analysis: dict, repositories: dict[str, dict[str, bytes]]) -> None:
    """A run that starts or calls another upload's program is linked to that run."""
    components = [item for item in analysis.get("components") or [] if isinstance(item, dict)]
    by_leaf: dict[str, list[dict]] = {}
    for component in components:
        files = repositories.get(component.get("repository_id"), {})
        for path in files:
            by_leaf.setdefault(path.rsplit("/", 1)[-1].casefold(), []).append(component)
    existing = {(item.get("source"), item.get("target")) for item in analysis.get("connections") or [] if isinstance(item, dict)}
    for caller in components:
        files = repositories.get(caller.get("repository_id"), {})
        entry = (caller.get("entrypoints") or [None])[0]
        if not isinstance(entry, str) or entry not in files:
            continue
        text = files[entry].decode("utf-8", "replace")[:50000]
        if not re.search(r"127\.0\.0\.1|localhost|subprocess", text, re.I):
            continue
        leaves = {f"{name}.py".casefold() for name in re.findall(r"\b([A-Za-z_][\w]*):app\b", text)}
        leaves.update(match.rsplit("/", 1)[-1].casefold() for match in re.findall(r"[\w./-]+\.py\b", text))
        for leaf in leaves:
            for callee in by_leaf.get(leaf, []):
                if callee.get("repository_id") == caller.get("repository_id"):
                    continue
                pair = (caller.get("component_id"), callee.get("component_id"))
                if pair in existing or not all(pair):
                    continue
                analysis.setdefault("connections", []).append({
                    "source": pair[0], "target": pair[1],
                    "description": "This run calls the other run instead of starting it on localhost."})
                existing.add(pair)


def validate_repository_coverage(analysis: dict, repositories: dict[str, dict[str, bytes]]) -> None:
    dispositions = analysis.get("repository_dispositions")
    if list(Draft202012Validator(REPOSITORY_DISPOSITIONS_SCHEMA).iter_errors(dispositions)):
        raise RunnerError("Every imported repository needs an explicit evidence-backed disposition. Analyze the sources again.")
    identities = [item["repository_id"] for item in dispositions]
    if len(set(identities)) != len(identities) or set(identities) != set(repositories):
        raise RunnerError("The analysis omitted, duplicated, or invented a repository disposition.")
    align_snapshot_roles(analysis, repositories)
    components = {item["component_id"]: item["repository_id"] for item in analysis["components"]}
    for item in dispositions:
        owned = {name for name, repository in components.items() if repository == item["repository_id"]}
        if item["role"] == "application" and not owned:
            others = [name for name, repository in components.items() if repository != item["repository_id"]]
            if others:
                item["role"] = "supporting"
                item["component_ids"] = others
                owned = set()
        linked = set(item["component_ids"])
        if item["role"] == "application" and (not owned or linked != owned):
            raise RunnerError("Application repository coverage must include all of its declared components. "
                              + json.dumps({"repository_id": item["repository_id"],
                                            "components_on_this_repository": sorted(owned),
                                            "component_ids_submitted": sorted(linked),
                                            "components": [{"component_id": name, "repository_id": repository}
                                                           for name, repository in sorted(components.items())],
                                            "correction": "If this upload runs, add a component whose repository_id is this snapshot. "
                                            "If it does not run, set role supporting and name the component that uses it."}))
        if item["role"] == "supporting" and (owned or not linked or not linked <= set(components)):
            raise RunnerError("A supporting repository must name valid consuming application components.")
        if item["role"] == "excluded" and (owned or linked):
            raise RunnerError("An excluded repository cannot also claim active components.")
        for evidence in item["evidence"]:
            _evidence_text(evidence, repositories[item["repository_id"]])


def external_required(dependency: dict | None) -> bool:
    if not dependency or dependency.get("provisioning") != "external":
        return False
    assessment = dependency.get("local_assessment")
    return (Draft202012Validator(LOCAL_ASSESSMENT_SCHEMA).is_valid(assessment)
            and assessment["outcome"] == "incompatible" and bool(assessment["unmet_capabilities"]))


def unresolved_components(analysis: dict) -> set[str]:
    def needs_resolution(component: dict, dependency: dict) -> bool:
        if dependency.get("provisioning") == "external" and not external_required(dependency):
            return True
        if dependency.get("provisioning") != "unknown":
            return False
        return any(isinstance(requirement, dict) and requirement.get("dependency") == dependency.get("name") and requirement.get("required")
                   for requirement in (component.get("input_requirements") or {}).values())

    return {component["component_id"] for component in analysis["components"]
            if any(runtime_metadata_name(name) for name in component.get("runtimes", {}))
            or any(needs_resolution(component, dependency) for dependency in component.get("dependencies", []))
            or any(requirement["required"] and (requirement.get("binding_supported") is False or
                   requirement["binding"] == "configuration" and not requirement.get("environment_override"))
                   for requirement in component["input_requirements"].values())}


def require_start_settings(analysis: dict, repositories: dict[str, dict[str, bytes]]) -> None:
    """Ask for a setting when the staying program exits while that value is empty.

    A number, a non-empty string, or false remains optional. Other empty defaults stay optional
    when the start file does not name them on the path that exits.
    """
    from platform.facts.programs import start_exit_settings
    for repository_id, files in repositories.items():
        blockers = start_exit_settings(files)
        if not blockers:
            continue
        components = [item for item in analysis.get("components") or []
                      if isinstance(item, dict) and item.get("repository_id") == repository_id]
        from platform.source_evidence import SourceEvidence
        evidence = SourceEvidence({repository_id: files})
        reachable = {id(item): evidence.component_reachable(item) for item in components}
        for blocker in blockers:
            readers = [item for item in components if blocker["path"] in reachable[id(item)]]
            starters = [item for item in readers if blocker["start"] in reachable[id(item)]]
            component = _start_owner(analysis, starters or readers or components, blocker["start"])
            if component is None:
                continue
            requirements = component.setdefault("input_requirements", {})
            current = requirements.get(blocker["name"])
            if isinstance(current, dict) and current.get("provided_by") == "platform":
                continue
            if isinstance(current, dict) and current.get("required") and current.get("provided_by") == "team":
                current["blocks_start"] = True
                continue
            requirements[blocker["name"]] = {
                "type": "string",
                "required": True,
                "sensitive": bool(re.search(r"(key|token|secret|password|credential)", blocker["name"], re.I)),
                "reason": (f"The start file exits while {blocker['name']} is empty. "
                           f"{blocker['start']} line {blocker['exit_line']} stops before the process stays up."),
                "binding": "environment",
                "provided_by": "team",
                "dependency": None,
                "evidence": [{"path": blocker["path"], "line": blocker["line"]}],
                "blocks_start": True,
                "binding_supported": True,
            }
    require_external_service_inputs(analysis, repositories)


_EXTERNAL_SERVICE_REASON = "The sandbox cannot simulate this service, and the source does not provide a usable value."


def require_external_service_inputs(analysis: dict, repositories: dict[str, dict[str, bytes]]) -> None:
    """Ask for an input of a service this sandbox cannot simulate.

    Runtime versions stay in setup.runtime_versions. An emulated service stays platform-owned.
    A non-empty source default stays optional. An empty string is not a usable value.
    A process that stays up does not make the input optional.
    """
    from platform.emulators import emulator_from_client, is_external_service_input
    from platform.source_evidence import SourceEvidence, _external_dependency, _skipped_source
    for repository_id, files in repositories.items():
        components = [item for item in analysis.get("components") or []
                      if isinstance(item, dict) and item.get("repository_id") == repository_id]
        if not components:
            continue
        evidence = SourceEvidence({repository_id: files})
        reachable = {id(item): evidence.component_reachable(item) for item in components}
        for component in components:
            requirements = component.setdefault("input_requirements", {})
            for path in sorted(reachable[id(component)]):
                facts = evidence.facts(repository_id, path)
                for name, lines in facts["settings"].items():
                    if not is_external_service_input(name) or facts["default_flags"].get(name):
                        continue
                    if _covered_by_emulator(component, analysis, files, name, emulator_from_client):
                        current = requirements.get(name)
                        if isinstance(current, dict) and current.get("provided_by") == "team" and not current.get("blocks_start"):
                            current["provided_by"] = "platform"
                            current["status"] = "platform_planned"
                        continue
                    citation = {"path": path, "line": min(lines) if lines else 1}
                    current = requirements.get(name)
                    if isinstance(current, dict) and current.get("blocks_start"):
                        if not current.get("dependency"):
                            current["dependency"] = _external_dependency(component)
                        continue
                    if isinstance(current, dict) and current.get("provided_by") == "platform":
                        continue
                    if len(requirements) >= MAX_ENVIRONMENT_ENTRIES and name not in requirements:
                        continue
                    dependency = current.get("dependency") if isinstance(current, dict) and current.get("dependency") else _external_dependency(component)
                    requirements[name] = {
                        "type": "string",
                        "required": True,
                        "sensitive": bool(re.search(r"(key|token|secret|password|credential)", name, re.I)),
                        "reason": _EXTERNAL_SERVICE_REASON,
                        "binding": "environment",
                        "provided_by": "team",
                        "dependency": dependency,
                        "evidence": [citation],
                        "binding_supported": True,
                    }
            read_names = set()
            for path in files:
                if _skipped_source(path):
                    continue
                read_names.update(evidence.facts(repository_id, path)["settings"])
            for name, requirement in list(requirements.items()):
                if not isinstance(requirement, dict) or requirement.get("blocks_start"):
                    continue
                if (requirement.get("provided_by") == "team" and requirement.get("required")
                        and requirement.get("binding", "environment") == "environment" and name not in read_names):
                    requirements.pop(name, None)


def _covered_by_emulator(component: dict, analysis: dict, files: dict[str, bytes], name: str, emulator_from_client) -> bool:
    """True when the platform runs the service this setting belongs to."""
    directory = str(component.get("directory") or ".")
    if emulator_from_client(files, directory, name) is not None:
        return True
    folded = re.sub(r"[^a-z0-9]+", "", name.casefold())
    identities = set()
    for dependency in component.get("dependencies") or []:
        if isinstance(dependency, dict) and dependency.get("provisioning") in {"emulated", "mocked"}:
            identities.add(re.sub(r"[^a-z0-9]+", "", str(dependency.get("name") or "").casefold()))
    for item in analysis.get("emulator_containers") or []:
        if component.get("component_id") in (item.get("components") or []):
            identities.add(re.sub(r"[^a-z0-9]+", "", str(item.get("service") or "").casefold()))
    return any(len(identity) >= 3 and identity in folded for identity in identities)


def _start_owner(analysis: dict, components: list[dict], start: str) -> dict | None:
    prefixed = []
    for component in components:
        directory = str(component.get("directory") or ".").strip("/")
        if directory in {"", "."} or start == directory or start.startswith(directory + "/"):
            prefixed.append((0 if directory in {"", "."} else len(directory), component))
    if prefixed:
        prefixed.sort(key=lambda item: item[0], reverse=True)
        return prefixed[0][1]
    if len(components) == 1:
        return components[0]
    repository_id = components[0].get("repository_id") if components else None
    application_ids = [component_id for item in analysis.get("repository_dispositions") or []
                       if item.get("repository_id") == repository_id and item.get("role") == "application"
                       for component_id in item.get("component_ids") or []]
    owned = [component for component in components if component.get("component_id") in application_ids]
    if owned:
        return owned[0]
    return None


def team_requirements(component: dict) -> dict:
    requirements = component["input_requirements"]
    if any(item.get("provided_by") not in {"platform", "team"} or "dependency" not in item for item in requirements.values()):
        raise RunnerError("These findings predate dependency resolution. Analyze the sources again.")
    dependencies = {item["name"]: item for item in component.get("dependencies", [])}

    def asks_team(name: str, requirement: dict) -> bool:
        from platform.emulators import is_external_service_input
        reason = str(requirement.get("reason") or "")
        if requirement.get("blocks_start") or reason.startswith("The start file exits while "):
            return True
        if reason.startswith(_EXTERNAL_SERVICE_REASON):
            return True
        dependency = dependencies.get(requirement["dependency"]) if requirement.get("dependency") else None
        if dependency is not None and dependency.get("simulation") == "record":
            # Recording forwards the app's real credentials through WireMock; the team still supplies them.
            return True
        return external_required(dependency) and is_external_service_input(name)

    return {name: item for name, item in requirements.items()
            if item["provided_by"] == "team" and item["required"]
            and item.get("binding_supported", True)
            and asks_team(name, item)
            and (item["binding"] == "environment" or item.get("environment_override"))}


def _host_version_used_as_language(files: dict[str, bytes], directory: str, runtimes: dict) -> str | None:
    """A host runtime setting and a language setting in one object are different versions."""
    prefix = "" if directory == "." else directory + "/"
    for path, content in files.items():
        if not path.startswith(prefix) or not path.casefold().endswith(".json") or len(content) > 1_000_000:
            continue
        try:
            parsed = json.loads(content)
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        found = _language_host_version(parsed, runtimes)
        if found:
            return found
    return None


def _setting_stem(key: str, suffix: str) -> str:
    name = key.casefold()
    if not name.endswith(suffix) or len(name) == len(suffix):
        return ""
    return name[:-len(suffix)].rstrip("._-")


def _language_host_version(value: object, runtimes: dict) -> str | None:
    if isinstance(value, dict):
        language = host = None
        language_stem = host_stem = ""
        for key, item in value.items():
            if not isinstance(key, str) or not isinstance(item, str):
                continue
            if key.casefold().endswith("language"):
                language, language_stem = item, _setting_stem(key, "language")
            elif key.casefold().endswith("runtime"):
                host, host_stem = item, _setting_stem(key, "runtime")
        if language and host and language_stem and language_stem == host_stem and language_stem != language.casefold():
            for name, version in runtimes.items():
                if name.casefold() == language.casefold() and version == host:
                    return f"The value {host} belongs to the host runtime, not the {name} language. Record the language version, or null when that version is not stated."
        for item in value.values():
            found = _language_host_version(item, runtimes)
            if found:
                return found
    elif isinstance(value, list):
        for item in value:
            found = _language_host_version(item, runtimes)
            if found:
                return found
    return None


def runtime_metadata_name(name: str) -> bool:
    return bool(re.search(r"\b(?:schema|file[ _-]?format|extension[ _-]?bundle)\b", name, re.I))


def explicit_runtime_version(value: object) -> bool:
    if not isinstance(value, str) or not re.fullmatch(r"\d[0-9A-Za-z.+-]{0,79}", value):
        return False
    try:
        Version(value)
    except InvalidVersion:
        return False
    return True


def runtime_requirements(component: dict) -> dict:
    return {name: version for name, version in component.get("runtimes", {}).items()
            if name.casefold() in {"python", "node", "nodejs", "go", "golang", "dotnet", "java", "ruby", "php", "rust"}
            and not runtime_metadata_name(name) and not explicit_runtime_version(version)}


def runtime_version_error(version: object, constraint: str | None = None) -> str | None:
    if not explicit_runtime_version(version):
        return "Specify an explicit runtime version, not a range, latest, or an empty value."
    try:
        parsed = Version(version)
    except InvalidVersion:
        return "Specify a valid runtime version."
    if constraint is None or constraint.casefold() in {"unknown", "unspecified", "unrecorded", "not specified", "latest", "*", "x"}:
        return None
    specification = re.sub(r"\s+(?=[<>=!~])", ",", constraint.strip())
    if re.fullmatch(r"\d+(?:\.\d+)*\.\*", specification):
        specification = "==" + specification
    constraints = specification.split(",")
    for index, item in enumerate(constraints):
        tilde = re.fullmatch(r"\s*~\s*(\d+(?:\.\d+){0,3})\s*", item)
        if tilde:
            lower = tilde.group(1)
            release = [int(part) for part in lower.split(".")]
            upper = str(release[0] + 1) if len(release) == 1 else f"{release[0]}.{release[1] + 1}"
            constraints[index] = f">={lower},<{upper}"
    specification = ",".join(constraints)
    try:
        compatible = SpecifierSet(specification).contains(parsed, prereleases=True)
    except InvalidSpecifier:
        return "The recorded runtime constraint needs review before this version can be accepted; correct the findings instead of guessing."
    return None if compatible else "The runtime version does not satisfy the recorded source constraint."


def _setting_signature(requirement: dict) -> tuple:
    return (requirement.get("type"), requirement.get("format"), bool(requirement.get("sensitive")),
            tuple(requirement.get("enum") or []))


def _constraint_token(constraint: str | None) -> str:
    return "" if constraint is None else str(constraint)


def shared_runtime_answer(analysis: dict, inputs: dict | None, repository_id: str, name: str, constraint: str | None):
    answers = runtime_answers(inputs)
    token = _constraint_token(constraint)
    for component in analysis["components"]:
        if component["repository_id"] != repository_id or runtime_requirements(component).get(name, _MISSING) is _MISSING:
            continue
        if _constraint_token(runtime_requirements(component).get(name)) != token:
            continue
        value = answers.get((repository_id, component["component_id"]), {}).get(name)
        if value is not None:
            return value
    return None


def shared_setting_value(analysis: dict, inputs: dict | None, repository_id: str, variable: str, requirement: dict):
    """Return one saved answer and the component that stored it."""
    signature = _setting_signature(requirement)
    values = {(item["repository_id"], item["component_id"]): item["values"]
              for item in (inputs or {"components": []})["components"]}
    for component in analysis["components"]:
        if component["repository_id"] != repository_id:
            continue
        other = team_requirements(component).get(variable)
        if other is None or _setting_signature(other) != signature:
            continue
        identity = (repository_id, component["component_id"])
        value = values.get(identity, {}).get(variable)
        if value is not None:
            return value, identity
    return None, None


_MISSING = object()


def runtime_answers(inputs: dict | None) -> dict:
    return {(component["repository_id"], component["component_id"]): component["versions"]
            for component in (inputs or {}).get("setup", {}).get("runtime_versions", [])}


def empty_inputs(analysis: dict) -> dict:
    """Ask once for a shared setting or runtime. The same answer applies to every matching component."""
    seen_settings = set()
    components = []
    for component in analysis["components"]:
        values = {}
        for name, requirement in team_requirements(component).items():
            group = (component["repository_id"], name, _setting_signature(requirement))
            if group in seen_settings:
                continue
            seen_settings.add(group)
            values[name] = None
        if values:
            components.append({"repository_id": component["repository_id"], "component_id": component["component_id"],
                               "values": values})
    seen_runtimes = set()
    runtime_versions = []
    for component in analysis["components"]:
        versions = {}
        for name, constraint in runtime_requirements(component).items():
            group = (component["repository_id"], name, _constraint_token(constraint))
            if group in seen_runtimes:
                continue
            seen_runtimes.add(group)
            versions[name] = None
        if versions:
            runtime_versions.append({"repository_id": component["repository_id"], "component_id": component["component_id"],
                                     "versions": versions})
    from platform.mock_policy import external_service_answers
    return {"analysis_id": analysis["analysis_id"], "components": components,
            "setup": {"runtime_versions": runtime_versions, "external_services": external_service_answers(analysis, None)}}


def _save_runtime_versions(analysis: dict, submitted: dict, result: dict) -> list[dict]:
    setup = submitted.get("setup", {"runtime_versions": []})
    if (not isinstance(setup, dict) or not {"runtime_versions"} <= set(setup) <= {"runtime_versions", "external_services"}
            or not isinstance(setup["runtime_versions"], list)):
        raise RunnerError("Setup inputs must contain a runtime_versions array and an optional external_services array.")
    expected = {(component["repository_id"], component["component_id"]): component["versions"]
                for component in result["setup"]["runtime_versions"]}
    constraints = {(component["repository_id"], component["component_id"]): runtime_requirements(component)
                   for component in analysis["components"]}
    seen = set()
    errors = []
    for component in setup["runtime_versions"]:
        if (not isinstance(component, dict) or set(component) != {"repository_id", "component_id", "versions"}
                or not isinstance(component["repository_id"], str) or not isinstance(component["component_id"], str)
                or not isinstance(component["versions"], dict)):
            raise RunnerError("Each runtime answer must keep its repository_id, component_id and versions map.")
        identity = (component["repository_id"], component["component_id"])
        if identity not in constraints or identity in seen:
            raise RunnerError("Runtime answers contain unknown, duplicate or changed runtime fields. Reload the current project.")
        if identity not in expected:
            continue
        if set(component["versions"]) != set(expected[identity]):
            raise RunnerError("Runtime answers contain unknown, duplicate or changed runtime fields. Reload the current project.")
        seen.add(identity)
        for name, version in component["versions"].items():
            message = runtime_version_error(version, constraints[identity][name])
            if message:
                errors.append({"repository_id": identity[0], "component_id": identity[1], "variable": name,
                               "section": "runtime_versions", "message": message})
            else:
                expected[identity][name] = version
    for identity in expected.keys() - seen:
        errors.extend({"repository_id": identity[0], "component_id": identity[1], "variable": name,
                       "section": "runtime_versions", "message": "A runtime version is required before setup planning."}
                      for name in expected[identity])
    return errors


def with_runtime_versions(analysis: dict, inputs: dict | None) -> dict:
    if any(runtime_metadata_name(name) for component in analysis["components"] for name in component.get("runtimes", {})):
        raise RunnerError("The saved findings misclassify configuration versions as runtimes. Resolve the source findings before planning.")
    validated = empty_inputs(analysis)
    errors = _save_runtime_versions(analysis, inputs or {}, validated)
    if errors:
        raise InputError(errors)
    result = json.loads(json.dumps(analysis))
    for component in result["components"]:
        selected = {}
        for name, constraint in runtime_requirements(component).items():
            value = shared_runtime_answer(analysis, validated, component["repository_id"], name, constraint)
            if value is not None:
                selected[name] = value
        component["runtime_version_sources"] = {name: "team" if name in selected else "source"
                                                 for name in component.get("runtimes", {})}
        component["runtimes"].update(selected)
    return result


class SecretBox:
    def __init__(self, root: Path):
        self.path = root / "input-secrets.key"
        self._fernet = None
        self._lock = threading.Lock()

    def _cipher(self) -> Fernet:
        with self._lock:
            return self._load_cipher()

    def _load_cipher(self) -> Fernet:
        if self._fernet is not None:
            return self._fernet
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.is_symlink():
            raise RunnerError("The secret-store key must not be a symbolic link.")
        if not self.path.exists():
            key = Fernet.generate_key()
            protected = _windows_protect(key, False) if os.name == "nt" else key
            descriptor, temporary = tempfile.mkstemp(prefix=".input-key-", dir=self.path.parent)
            try:
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(protected)
                    stream.flush()
                    os.fsync(stream.fileno())
                try:
                    os.link(temporary, self.path)
                except FileExistsError:
                    pass
            finally:
                os.unlink(temporary)
        if os.name != "nt" and self.path.stat().st_mode & 0o077:
            raise RunnerError("The secret-store key must have owner-only permissions.")
        try:
            protected = self.path.read_bytes()
            key = _windows_protect(protected, True) if os.name == "nt" else protected
            self._fernet = Fernet(key)
        except (ValueError, OSError):
            raise RunnerError("The secret-store key is unavailable for this service account.") from None
        return self._fernet

    def seal(self, scope: str, value: object) -> dict:
        payload = json.dumps({"scope": scope, "value": value}, allow_nan=False).encode()
        return {"ciphertext": self._cipher().encrypt(payload).decode("ascii")}

    def open(self, scope: str, stored: dict) -> object:
        try:
            payload = json.loads(self._cipher().decrypt(stored["ciphertext"].encode("ascii")))
            if payload["scope"] != scope:
                raise RunnerError("A secret reference does not belong to this input.")
            return payload["value"]
        except (InvalidToken, ValueError, KeyError, TypeError):
            raise RunnerError("A saved secret is unavailable. Re-enter the affected credential.") from None


def _windows_protect(value: bytes, decrypt: bool) -> bytes:
    class Blob(ctypes.Structure):
        _fields_ = [("size", ctypes.c_ulong), ("data", ctypes.POINTER(ctypes.c_ubyte))]

    buffer = ctypes.create_string_buffer(value)
    source = Blob(len(value), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    target = Blob()
    library = ctypes.WinDLL("crypt32", use_last_error=True)
    operation = library.CryptUnprotectData if decrypt else library.CryptProtectData
    operation.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p,
                          ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(Blob)]
    operation.restype = ctypes.c_int
    if not operation(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(target)):
        raise OSError("Windows could not protect or unlock the input-store key.")
    try:
        return ctypes.string_at(target.data, target.size)
    finally:
        release = ctypes.WinDLL("kernel32", use_last_error=True).LocalFree
        release.argtypes = [ctypes.c_void_p]
        release.restype = ctypes.c_void_p
        release(target.data)


def public_inputs(stored: dict) -> dict:
    result = json.loads(json.dumps(stored))
    for component in result["components"]:
        for variable, value in component["values"].items():
            if isinstance(value, dict) and set(value) == {"ciphertext"} or sensitive_value(value):
                component["values"][variable] = dict(SECRET_MARKER)
    return result


def protect_input_values(analysis: dict, stored: dict, secrets: SecretBox, project_scope: str) -> dict:
    result = json.loads(json.dumps(stored))
    requirements = {(item["repository_id"], item["component_id"]): item["input_requirements"] for item in analysis["components"]}
    for component in result["components"]:
        identity = (component["repository_id"], component["component_id"])
        for variable, value in component["values"].items():
            if value is None or isinstance(value, dict) and set(value) == {"ciphertext"}:
                continue
            requirement = requirements.get(identity, {}).get(variable, {})
            if requirement.get("sensitive") or sensitive_value(value):
                scope = ":".join((project_scope, analysis["analysis_id"], *identity, variable))
                component["values"][variable] = secrets.seal(scope, value)
    return result


def input_value_error(value: object, requirement: dict) -> str | None:
    if value is None or isinstance(value, str) and not value.strip():
        return "A value is required." if requirement["required"] else None
    schema = {key: requirement[key] for key in ("type", "minimum", "maximum", "enum") if key in requirement}
    if isinstance(value, float) and not math.isfinite(value):
        return "Use a finite number."
    if list(Draft202012Validator(schema).iter_errors(value)):
        return "The value has the wrong type or is outside the allowed values or range."
    if isinstance(value, str) and len(value) > 16384:
        return "The value exceeds the 16,384-character limit."
    if requirement.get("format") in {"http_url", "https_url"}:
        try:
            parsed = urlsplit(value)
            allowed = {"https"} if requirement["format"] == "https_url" else {"http", "https"}
            if (parsed.scheme not in allowed or not parsed.hostname or parsed.username or parsed.password
                    or any(character.isspace() or ord(character) < 32 for character in value) or "\\" in value):
                return "Use a complete URL with the required scheme and without embedded credentials."
            parsed.port
        except (ValueError, TypeError, AttributeError):
            return "Use a valid URL."
    elif requirement.get("format") and not FormatChecker().conforms(value, requirement["format"]):
        return "The value does not match the required format."
    return None


def save_input_values(analysis: dict, submitted: dict, previous: dict | None,
                      secrets: SecretBox, project_scope: str) -> dict:
    if (set(submitted) not in ({"analysis_id", "components"}, {"analysis_id", "components", "setup"})
            or submitted["analysis_id"] != analysis["analysis_id"]
            or not isinstance(submitted["components"], list)):
        raise RunnerError("Inputs do not match the current analysis. Reload the current project.")
    analysis_components = {(item["repository_id"], item["component_id"]): item for item in analysis["components"]}
    old = {(item["repository_id"], item["component_id"]): item["values"]
           for item in (previous or empty_inputs(analysis))["components"]}
    seen, errors, result = set(), [], empty_inputs(analysis)
    errors.extend(_save_runtime_versions(analysis, submitted, result))
    from platform.mock_policy import validate_external_services
    result["setup"]["external_services"] = validate_external_services(
        analysis, (submitted.get("setup") or {}).get("external_services") if isinstance(submitted.get("setup"), dict) else None)
    output = {(item["repository_id"], item["component_id"]): item["values"] for item in result["components"]}
    form = {identity: set(values) for identity, values in output.items()}
    for component in submitted["components"]:
        if (not isinstance(component, dict) or set(component) != {"repository_id", "component_id", "values"}
                or not isinstance(component["repository_id"], str) or not isinstance(component["component_id"], str)
                or not isinstance(component["values"], dict)):
            raise RunnerError("Each input component must keep its repository_id, component_id, and values object.")
        identity = (component["repository_id"], component["component_id"])
        if identity not in analysis_components or identity in seen:
            raise RunnerError("Inputs contain an unknown or duplicate component. Reload the current project.")
        if identity not in form:
            continue
        seen.add(identity)
        requirements = team_requirements(analysis_components[identity])
        if set(component["values"]) != form[identity]:
            raise RunnerError("Input variable names changed or are missing. Keep the exact names from the analysis.")
        for variable, requirement in ((name, requirements[name]) for name in form[identity]):
            value = component["values"][variable]
            message = None
            if value == SECRET_MARKER:
                saved = old.get(identity, {}).get(variable)
                if isinstance(saved, dict) and set(saved) == {"ciphertext"}:
                    output[identity][variable] = saved
                    continue
                message = "No saved secret exists for this field. Enter a value or null."
            elif isinstance(value, dict) and set(value) == {"ciphertext"}:
                message = "Encrypted storage records cannot be submitted as input values."
            elif value is None or isinstance(value, str) and not value.strip():
                if requirement["required"]:
                    message = "A value is required."
            else:
                message = input_value_error(value, requirement)
                if message is None:
                    scope = ":".join((project_scope, analysis["analysis_id"], *identity, variable))
                    output[identity][variable] = secrets.seal(scope, value) if requirement["sensitive"] or sensitive_value(value) else value
            if message:
                errors.append({"repository_id": identity[0], "component_id": identity[1],
                               "variable": variable, "message": message})
    if seen != set(form):
        raise RunnerError("One or more input components are missing. Reload the current project.")
    if errors:
        raise InputError(errors)
    return result
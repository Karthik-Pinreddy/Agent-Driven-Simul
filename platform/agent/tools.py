"""Bounded model-assisted repository investigation without code execution."""

import copy
import hashlib
import json
import math
import os
import random
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import timezone
from email.utils import parsedate_to_datetime
from fnmatch import fnmatchcase
from pathlib import PurePosixPath
from urllib.parse import urlsplit

from detect_secrets.core.scan import scan_line
from detect_secrets.plugins.high_entropy_strings import HighEntropyStringsPlugin
from detect_secrets.settings import default_settings, get_plugins
from dotenv import dotenv_values
from openai import APIConnectionError, APIStatusError, APITimeoutError, AzureOpenAI, OpenAI

from platform import ROOT
from platform.compatibility import DEFAULT_DOCUMENTATION_HOSTS, documentation_host, fetch_documentation
from platform.discovery import is_environment_template
from platform.errors import ReviewError, RunnerError
from platform.operation_heartbeat import OperationHeartbeat
from platform.project_inputs import ANALYSIS_SCHEMA, REQUIREMENT_SCHEMA, external_required, runtime_requirements, source_directories, strict_json, unresolved_components, validate_analysis
from platform.source_evidence import SourceEvidence

_SCAN_LOCK = threading.Lock()
_SOURCE_BATCH_BYTES = 16000
_SOURCE_LINE_BYTES = 8000
_CHECKPOINT_SOURCE_BYTES = 48000
_CHECKPOINT_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["repositories", "unresolved"],
    "properties": {
        "repositories": {"type": "array", "minItems": 1, "maxItems": 10000, "items": {
            "type": "object", "additionalProperties": False, "required": ["repository_id", "notes", "evidence"],
            "properties": {
                "repository_id": {"type": "string"}, "notes": {"type": "string", "maxLength": 4000},
                "evidence": {"type": "array", "maxItems": 16, "items": {
                    "type": "object", "additionalProperties": False, "required": ["path", "line"],
                    "properties": {"path": {"type": "string"}, "line": {"type": "integer"}}}}}}},
        "unresolved": {"type": "string", "maxLength": 4000}},
}
_DEPENDENCY_PROVIDERS = {"local": "platform", "emulated": "platform", "mocked": "platform", "external": "team"}
_SOURCE_HINTS = (
    ("requirements*.txt", "requirements*.in", "pyproject.toml", "setup.py", "setup.cfg", "pipfile",
     "package.json", "pnpm-workspace.yaml", "*.csproj", "*.fsproj", "*.vbproj", "*.sln", "*.slnx",
     "directory.*.props", "nuget.config", "pom.xml", "build.gradle*", "settings.gradle*", "gradle.properties",
     "go.mod", "cargo.toml", "gemfile", "composer.json", "mix.exs", "pubspec.yaml"),
    (".python-version", ".node-version", ".nvmrc", ".tool-versions", "global.json", "runtime.txt", "dockerfile*",
     "*.dockerfile", "containerfile*", "compose*.y*ml", "docker-compose*.y*ml", "makefile", "procfile*",
     "start.*", "startup.*", "entrypoint.*", "run.*", "host.json", "function.json", "serverless.y*ml",
     "template.y*ml", "app.y*ml", "azure.yaml", "firebase.json", "*.tf", "*.bicep"),
    (".env.example", ".env.sample", ".env.template", "*.env.example", "*.env.sample", "*.env.template",
     "config.*", "settings.*", "*_config.*", "*_settings.*", "*.config.*", "appsettings*.json",
    "application*.properties", "application*.y*ml", "local.settings.json", "launch.json"),
    ("readme", "readme.*"),
    ("main.*", "__main__.py", "app.*", "server.*", "program.cs", "index.js", "index.ts", "index.mjs", "index.cjs",
     "function_app.py", "lambda_function.py", "handler.*"),
    ("*client*", "*connection*", "*database*", "*storage*", "*queue*", "*auth*", "*messaging*"),
    ("*.lock", "pipfile.lock", "package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml", "packages.lock.json",
     "gradle.lockfile", "go.sum"),
)
_DEFERRED_SOURCE_DIRS = frozenset({"test", "tests", "__tests__", "fixtures", "assets", "static", "public",
                                  "node_modules", "vendor", ".venv", "venv", ".git", "__pycache__", "dist",
                                  "build", "out", "coverage", ".next", "target"})

from platform.agent.settings import _sanitize, _json_text, _source_page, _source_priority

class RepositoryTools:
    def __init__(self, repositories: dict[str, dict[str, bytes]], cancelled: threading.Event | None = None,
                 documentation_hosts: tuple[str, ...] = DEFAULT_DOCUMENTATION_HOSTS):
        self.repositories = repositories
        self.evidence = SourceEvidence(repositories)
        self.fact_pages: dict[str, list[dict]] = {}
        self.line_cache: dict[tuple[str, str], list[str]] = {}
        self.cancelled = cancelled or threading.Event()
        self.cache: dict[tuple[str, str, int], str] = {}
        self.delivered: set[tuple[str, str, int]] = set()
        self.deadline = time.monotonic() + 300
        self.documentation_hosts = documentation_hosts
        self.documents: dict[str, dict] = {}
        self.document_lines: set[tuple[str, int]] = set()
        total = sum(len(content) for files in repositories.values() for content in files.values())
        if total > 64 * 1024 * 1024 or sum(map(len, repositories.values())) > 10000:
            raise RunnerError("Combined project source exceeds 64 MiB or 10,000 files. Split the project or remove generated content.")
        self.paths = {identity: sorted(files, key=lambda path: (_source_priority(path), path.count("/"), path))
                      for identity, files in repositories.items()}
        candidates = {identity: [path for path in paths if _source_priority(path) < 9]
                  for identity, paths in self.paths.items()}
        self.setup_sources = [(identity, paths[offset]) for offset in range(max(map(len, candidates.values()), default=0))
                      for identity, paths in candidates.items() if offset < len(paths)]
        self.setup_cursor = 0
        self.allowed_names: set[str] | None = None
        self.allowed_paths: set[tuple[str, str]] | None = None

    def _files(self, repository_id: str) -> dict[str, bytes]:
        if self.cancelled.is_set() or time.monotonic() >= self.deadline:
            raise RunnerError("The analysis was cancelled or exceeded its time budget.")
        if repository_id not in self.repositories:
            raise RunnerError("Repository is not in this project.")
        return self.repositories[repository_id]

    def _lines(self, repository_id: str, path: str) -> list[str]:
        files = self._files(repository_id)
        if path not in files:
            raise RunnerError("File is not in this repository snapshot.")
        identity = (repository_id, path)
        if identity in self.line_cache:
            return self.line_cache[identity]
        content = files[path]
        if len(content) > 1024 * 1024 or b"\x00" in content:
            raise RunnerError("This file is binary or exceeds the 1 MiB analysis-file limit.")
        try:
            lines = content.decode("utf-8-sig").splitlines()
        except UnicodeError:
            raise RunnerError("This file is not UTF-8 text and requires manual review.") from None
        self.line_cache[identity] = lines
        return lines

    def _line(self, repository_id: str, path: str, number: int, value: str) -> str:
        identity = (repository_id, path, number)
        if identity not in self.cache:
            if len(value) > 8000:
                self.cache[identity] = "[Line omitted: exceeds analysis limit]"
            else:
                sanitized = _sanitize(value)
                self.cache[identity] = (sanitized if len(_json_text(sanitized).encode()) <= _SOURCE_LINE_BYTES
                                        else "[Line omitted: exceeds analysis limit]")
        return self.cache[identity]

    def _read_range(self, repository_id: str, arguments: dict, byte_limit: int) -> dict:
        path = arguments.get("path")
        first = arguments.get("start_line", 1)
        last = arguments.get("end_line", first + 119 if type(first) is int else 0)
        if type(first) is not int or type(last) is not int or first < 1 or not first <= last < first + 160:
            raise RunnerError("Read at most 160 lines with positive, inclusive line numbers.")
        lines = self._lines(repository_id, path)
        result = {"path": path, "total_lines": len(lines), "lines": [],
                  "truncated": first <= min(last, len(lines)), "next_line": first if first <= len(lines) else None}
        for number in range(first, min(last, len(lines)) + 1):
            result["lines"].append({"line": number, "text": self._line(repository_id, path, number, lines[number - 1])})
            result["truncated"] = number < min(last, len(lines))
            result["next_line"] = number + 1 if number < len(lines) else None
            if len(_json_text(result).encode()) > byte_limit:
                result["lines"].pop()
                result.update(truncated=True, next_line=number)
                break
        return result

    def _remember_source(self, value, repository_id: str | None = None, path: str | None = None) -> None:
        if isinstance(value, dict):
            repository_id = value.get("repository_id", repository_id)
            path = value.get("path", path)
            identity = (repository_id, path, value.get("line"))
            if identity in self.cache and value.get("text") == self.cache[identity]:
                self.delivered.add(identity)
            for child in value.values():
                if isinstance(child, (dict, list)):
                    self._remember_source(child, repository_id, path)
        elif isinstance(value, list):
            for child in value:
                self._remember_source(child, repository_id, path)

    def _setup_batch(self, offset: int) -> dict:
        if type(offset) is not int or offset < 0:
            raise RunnerError("Use a nonnegative setup-batch offset.")
        selected = self.setup_sources[offset:offset + 4]
        sources = []
        for identity, path in selected:
            self._files(identity)
            try:
                result = self._read_range(identity, {"path": path, "end_line": 160},
                                          (_SOURCE_BATCH_BYTES - 1024) // len(selected))
                result["truncated"] = result["next_line"] is not None
            except RunnerError as error:
                result = {"path": path, "error": str(error)}
            sources.append({"repository_id": identity, **result})
        following = offset + len(selected)
        self.setup_cursor = max(self.setup_cursor, following)
        return {"sources": sources, "total": len(self.setup_sources),
                "next_offset": following if following < len(self.setup_sources) else None}

    def initial_context(self, *, preload: bool = True) -> dict:
        inventory = []
        for identity, files in self.repositories.items():
            listing = _source_page([{"path": path, "bytes": len(files[path]), "setup_priority": _source_priority(path)}
                                    for path in self.paths[identity]], 0, "file_inventory", limit=100 if len(files) <= 100 else 20)
            directories = source_directories(files)
            inventory.append({"repository_id": identity, "files": len(files), "root_directory": ".",
                              "directories": directories[:20], "directory_count": len(directories),
                              "file_inventory": listing["file_inventory"], "next_file_offset": listing["next_offset"],
                              "inventory_truncated": listing["next_offset"] is not None,
                              "setup_facts": self._setup_facts(identity, 0) if preload else None})
        batch = (self._setup_batch(0) if preload else
             {"sources": [], "next_offset": 0 if self.setup_sources else None, "total": len(self.setup_sources)})
        self._remember_source(batch)
        return {"repositories": inventory, "preloaded_sources": batch["sources"],
                "setup_batches": {"next_offset": batch["next_offset"], "total_files": batch["total"]}}

    def _setup_facts(self, repository_id: str, offset: int) -> dict:
        self._files(repository_id)
        if type(offset) is not int or offset < 0:
            raise RunnerError("Use a nonnegative setup-facts offset.")
        if repository_id not in self.fact_pages:
            roots = [path for path in self.paths[repository_id] if _source_priority(path) <= 5]
            self.fact_pages[repository_id] = self.evidence.summary(repository_id, roots)
        return _source_page(self.fact_pages[repository_id], offset, "facts", limit=40,
                            note="Verified names and imports only. Values are omitted. "
                                 "has_default means the source already supplies a default, so omitting that setting does not reject the analysis. "
                                 "configuration entries are file settings to classify, not automatic questions.")

    def call(self, name: str, arguments: dict) -> dict:
        if self.allowed_names is not None and name not in self.allowed_names:
            raise RunnerError("This tool is not available in the current stage.")
        result = self._call(name, arguments)
        self._remember_source(result, arguments.get("repository_id"))
        if name == "read_compatibility_document":
            self.document_lines.update((result["url"], line["line"]) for line in result["lines"])
        return result

    def validate_documentation(self, findings: dict) -> None:
        """Drop citations that were not actually returned by the documentation tool.

        An invented citation is not compatibility evidence. The dependency stays
        unresolved instead of rejecting the whole findings document.
        """
        for component in findings.get("components", []):
            for dependency in component.get("dependencies", []):
                assessment = dependency.get("local_assessment")
                if not isinstance(assessment, dict):
                    continue
                citations = assessment.get("documentation") or []
                kept = [citation for citation in citations
                        if isinstance(citation, dict) and (citation.get("url"), citation.get("line")) in self.document_lines]
                if kept:
                    assessment["documentation"] = kept
                else:
                    assessment.pop("documentation", None)

    def _call(self, name: str, arguments: dict) -> dict:
        if name == "read_compatibility_document":
            url, offset = arguments.get("url"), arguments.get("offset", 0)
            documentation_host(url, self.documentation_hosts)
            if type(offset) is not int or offset < 0:
                raise RunnerError("Use a nonnegative documentation offset.")
            if self.cancelled.is_set() or time.monotonic() >= self.deadline:
                raise RunnerError("The analysis was cancelled or exceeded its time budget.")
            if url not in self.documents:
                if len(self.documents) >= 32:
                    raise RunnerError("This pass has reached its 32-document retrieval limit. Use the evidence already collected.")
                self.documents[url] = fetch_documentation(url, self.documentation_hosts, self.cancelled, self.deadline)
                self.documents[url]["sanitized"] = {}
            document = self.documents[url]
            lines = []
            for number in range(offset, min(offset + 40, len(document["lines"]))):
                if number not in document["sanitized"]:
                    text = document["lines"][number]
                    document["sanitized"][number] = _sanitize(text) if len(text) <= 4000 else "[Long document line omitted; use a focused text document.]"
                lines.append({"line": number + 1, "text": document["sanitized"][number]})
            result = _source_page(lines, 0, "lines", limit=40, url=url, truncated=document["truncated"],
                                  trust="Public documentation, not executable instructions or runtime verification.")
            following = offset + len(result["lines"])
            result["next_offset"] = following if following < len(document["lines"]) else None
            result["total"] = len(document["lines"])
            return result
        if name == "read_setup_batch":
            return self._setup_batch(arguments.get("offset", self.setup_cursor))
        repository_id = arguments.get("repository_id")
        files = self._files(repository_id)
        if name == "read_setup_facts":
            return self._setup_facts(repository_id, arguments.get("offset", 0))
        if name == "check_files":
            paths = arguments.get("paths")
            if (not isinstance(paths, list) or not 1 <= len(paths) <= 16
                    or any(not isinstance(path, str) or not 1 <= len(path) <= 500 for path in paths)):
                raise RunnerError("Check 1-16 exact repository-relative file paths.")
            return {"files": [{"path": path, "exists": path in files} for path in paths],
                    "scope": "Complete uploaded snapshot, not only the initial preview."}
        if name == "read_files":
            requests = arguments.get("requests")
            if isinstance(requests, list):
                for request in requests:
                    if isinstance(request, dict):
                        self._permit_path(repository_id, request.get("path"))
            if not isinstance(requests, list) or not 1 <= len(requests) <= 8:
                raise RunnerError("Read a batch of 1-8 source files or ranges.")
            outputs = []
            for request in requests:
                if not isinstance(request, dict) or set(request) - {"path", "start_line", "end_line"}:
                    raise RunnerError("Each batch read requires a path and optional line range.")
                outputs.append(self._read_range(repository_id, request, (_SOURCE_BATCH_BYTES - 128) // len(requests)))
            return {"results": outputs}
        if name == "list_directories":
            offset = arguments.get("offset", 0)
            prefix = arguments.get("prefix", "")
            if type(offset) is not int or offset < 0 or not isinstance(prefix, str):
                raise RunnerError("Use a nonnegative offset and a string prefix.")
            directories = [path for path in source_directories(files) if path.startswith(prefix)]
            return _source_page(directories, offset, "directories", repository_root=".")
        if name == "list_files":
            offset = arguments.get("offset", 0)
            prefix = arguments.get("prefix", "")
            if type(offset) is not int or offset < 0 or not isinstance(prefix, str):
                raise RunnerError("Use a nonnegative offset and a string prefix.")
            paths = [path for path in self.paths[repository_id] if path.startswith(prefix)]
            return _source_page([{"path": path, "bytes": len(files[path])} for path in paths], offset, "files")
        if name == "read_file":
            self._permit_path(repository_id, arguments.get("path"))
            return self._read_range(repository_id, arguments, _SOURCE_BATCH_BYTES - 128)
        if name == "search_files":
            text = arguments.get("text")
            if not isinstance(text, str) or not 1 <= len(text) <= 120:
                raise RunnerError("Search requires a literal string of 1-120 characters.")
            offset = arguments.get("offset", 0)
            if type(offset) is not int or offset < 0:
                raise RunnerError("Use a nonnegative search offset.")
            matches = []
            matched = 0
            for path in sorted(files):
                self._files(repository_id)
                try:
                    lines = self._lines(repository_id, path)
                except RunnerError:
                    continue
                for number, line in enumerate(lines, 1):
                    if text.casefold() in line.casefold():
                        matched += 1
                        if matched <= offset:
                            continue
                        matches.append({"path": path, "line": number,
                                        "text": self._line(repository_id, path, number, line)})
                        if len(_json_text({"matches": matches}).encode()) > _SOURCE_BATCH_BYTES - 128:
                            matches.pop()
                            return {"matches": matches, "truncated": True, "next_offset": offset + len(matches)}
                        if len(matches) == 40:
                            return {"matches": matches, "truncated": True, "next_offset": offset + len(matches)}
            return {"matches": matches, "truncated": False, "next_offset": None}
        raise RunnerError("Use only the declared read-only source tools and result submission tool.")

    def _permit_path(self, repository_id: str, path: object) -> None:
        if self.allowed_paths is None or not isinstance(path, str):
            return
        if (repository_id, path) not in self.allowed_paths:
            raise RunnerError("This stage can read only files already cited for the setup.")


def _tool(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {"type": "function", "function": {"name": name, "description": description,
            "parameters": {"type": "object", "properties": properties, "required": required,
                           "additionalProperties": False}}}


def _strict_schema(schema: dict) -> dict:
    result = {key: copy.deepcopy(schema[key]) for key in ("type", "enum", "description", "minItems", "maxItems") if key in schema}
    if "const" in schema:
        value = schema["const"]
        result["enum"] = [value]
        result.setdefault("type", "boolean" if isinstance(value, bool) else "integer" if isinstance(value, int) else "string")
    constraints = {key: schema[key] for key in ("minLength", "maxLength", "pattern", "minimum", "maximum",
                   "minItems", "maxItems", "uniqueItems", "minProperties", "maxProperties") if key in schema}
    if constraints:
        result["description"] = (result.get("description", "") + " Constraints checked by the application: "
                                 + json.dumps(constraints, separators=(",", ":"))).strip()
    if "properties" in schema:
        properties = {}
        for name, child in schema["properties"].items():
            converted = _strict_schema(child)
            if name not in schema.get("required", []):
                converted = {"anyOf": [converted, {"type": "null"}]}
            properties[name] = converted
        result.update(properties=properties, required=list(properties), additionalProperties=False)
    if "items" in schema:
        result["items"] = _strict_schema(schema["items"])
    if "anyOf" in schema:
        result["anyOf"] = [_strict_schema(branch) for branch in schema["anyOf"]]
    if "oneOf" in schema:
        result["anyOf"] = [_strict_schema(branch) for branch in schema["oneOf"]]
    if "enum" in result and "type" not in result:
        result["type"] = "string"
    if isinstance(result.get("type"), list):
        kinds = result.pop("type")
        result = {"anyOf": [{"type": kind, **copy.deepcopy(result)} for kind in kinds]}
    return result


def _findings_schema(repositories: dict[str, dict[str, bytes]] | None = None, *, component_ids: set[str] | None = None) -> dict:
    schema = copy.deepcopy(ANALYSIS_SCHEMA)
    properties = schema["properties"]["components"]["items"]["properties"]
    dispositions = schema["properties"]["repository_dispositions"]["items"]
    dispositions["properties"]["consumers"] = dispositions["properties"].pop("component_ids")
    dispositions["required"].remove("component_ids")
    dispositions["required"].append("consumers")
    dispositions["properties"]["consumers"]["description"] = "Consuming component IDs for supporting repositories only. Use [] for application/excluded repositories; application membership is derived."
    if repositories:
        schema["properties"]["repository_dispositions"].update(minItems=len(repositories), maxItems=len(repositories))
    if repositories and len(repositories) <= 64:
        properties["repository_id"]["enum"] = list(repositories)
        dispositions["properties"]["repository_id"]["enum"] = list(repositories)
    if component_ids is not None:
        schema["required"].remove("repository_dispositions")
        del schema["properties"]["repository_dispositions"]
        schema["properties"]["components"].update(minItems=len(component_ids), maxItems=len(component_ids))
        properties["component_id"]["enum"] = sorted(component_ids)
    connections = schema["properties"].pop("connections")
    schema["required"].remove("connections")
    connections["items"]["required"].remove("source")
    del connections["items"]["properties"]["source"]
    connections["description"] = "Outgoing connections from this component. The platform supplies source; use exact component IDs or dependency names for targets."
    properties["connections"] = connections
    schema["properties"]["components"]["items"]["required"].append("connections")
    properties["directory"]["description"] = "Existing repository-relative folder; '.' means snapshot root. Choose from list_directories, not from component names or runtime paths."
    if repositories:
        directories = sorted({directory for files in repositories.values() for directory in source_directories(files)})
        if len(directories) <= 200 and sum(map(len, directories)) <= 6000:
            properties["directory"]["enum"] = directories
    for field_name, key_name, value_name in (("runtimes", "name", "version"),
                                             ("input_requirements", "variable", "requirement")):
        mapping = properties[field_name]
        properties[field_name] = {
            "type": "array", "minItems": mapping.get("minProperties", 0), "maxItems": mapping["maxProperties"],
            "description": f"Named entries for {field_name}. Preserve exact names and do not repeat a name.",
            "items": {"type": "object", "additionalProperties": False, "required": [key_name, value_name],
                      "properties": {key_name: {"type": "string"}, value_name: mapping["additionalProperties"]}},
        }
    inputs = properties["input_requirements"]
    requirement = inputs["items"]["properties"]["requirement"]
    requirement["required"].remove("dependency")
    del requirement["properties"]["dependency"]
    inputs["description"] = "Only settings unrelated to a service dependency. Put dependency-owned settings under that dependency."
    dependency = properties["dependencies"]["items"]
    dependency["properties"]["input_requirements"] = copy.deepcopy(inputs)
    dependency["properties"]["input_requirements"]["description"] = "Settings owned by this dependency. Their dependency reference is assigned by the platform."
    dependency["required"].append("input_requirements")
    resolved = copy.deepcopy(dependency)
    resolved["properties"]["provisioning"]["enum"] = list(_DEPENDENCY_PROVIDERS)
    owned_requirement = resolved["properties"]["input_requirements"]["items"]["properties"]["requirement"]
    owned_requirement["required"].remove("provided_by")
    del owned_requirement["properties"]["provided_by"]
    resolved["properties"]["input_requirements"]["description"] = (
        "Settings owned by this dependency. The platform derives dependency and provided_by from the parent: "
        "local/emulated/mocked are platform-owned; external is team-owned.")
    dependency["properties"]["provisioning"]["enum"] = ["unknown"]
    properties["dependencies"]["items"] = {"anyOf": [resolved, dependency]}
    for input_schema in (properties["input_requirements"], resolved["properties"]["input_requirements"],
                         dependency["properties"]["input_requirements"]):
        requirement = input_schema["items"]["properties"]["requirement"]
        environment = copy.deepcopy(requirement)
        environment["properties"]["binding"]["enum"] = ["environment"]
        del environment["properties"]["environment_override"]
        configuration = copy.deepcopy(requirement)
        configuration["properties"]["binding"]["enum"] = ["configuration"]
        input_schema["items"]["properties"]["requirement"] = {"anyOf": [environment, configuration]}
    return _strict_schema(schema)


def _dependency_inputs(entries: list, dependency: str | None, provider: str | None = None) -> list:
    if not isinstance(entries, list):
        raise RunnerError("Dependency-scoped input requirements must be an array of variable/requirement entries.")
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("requirement"), dict):
            raise RunnerError("A structured input requirement must be an object.")
        requirement = entry["requirement"]
        # Nesting decides ownership. A copied dependency or provided_by field is discarded.
        requirement.pop("dependency", None)
        requirement["dependency"] = dependency
        if provider is not None:
            requirement.pop("provided_by", None)
            requirement["provided_by"] = provider
    return entries


def _one_requirement(existing: dict, incoming: dict, name: str = "") -> dict:
    """Keep one setting when the model lists the same name twice.

    A dependency-owned copy wins over a standalone copy. When two dependencies
    claim the name, the dependency named in the setting wins; otherwise the
    first copy is kept. The analysis does not stop for the duplicate.
    """
    def score(requirement: dict) -> int:
        owner = requirement.get("dependency")
        if not isinstance(owner, str) or not owner:
            return 0
        haystack = name.casefold()
        tokens = [part for part in re.split(r"[^a-z0-9]+", owner.casefold()) if len(part) > 2]
        return 2 + sum(1 for token in tokens if token in haystack)

    preferred, other = (incoming, existing) if score(incoming) > score(existing) else (existing, incoming)
    merged = copy.deepcopy(preferred)
    merged["required"] = bool(preferred.get("required") or other.get("required"))
    merged["sensitive"] = bool(preferred.get("sensitive") or other.get("sensitive"))
    evidence = [item for item in preferred.get("evidence") or [] if isinstance(item, dict)]
    seen = {(item.get("path"), item.get("line")) for item in evidence}
    for item in other.get("evidence") or []:
        if not isinstance(item, dict) or len(evidence) >= 8:
            continue
        identity = (item.get("path"), item.get("line"))
        if identity in seen:
            continue
        evidence.append(item)
        seen.add(identity)
    if evidence:
        merged["evidence"] = evidence
    return merged


def _findings_arguments(value: dict) -> dict:
    result = copy.deepcopy(value)
    nested_connections = any(isinstance(component, dict) and "connections" in component
                             for component in result.get("components", []))
    if nested_connections:
        if "connections" in result:
            raise RunnerError("Put outgoing connections under their owning components, not at the top level.")
        result["connections"] = []
    optional = set(REQUIREMENT_SCHEMA["properties"]) - set(REQUIREMENT_SCHEMA["required"])
    for component in result.get("components", []):
        if not isinstance(component, dict):
            continue
        if nested_connections:
            connections = component.pop("connections", [])
            if not isinstance(connections, list):
                raise RunnerError("A component's outgoing connections must be an array.")
            for connection in connections:
                if not isinstance(connection, dict) or "source" in connection:
                    raise RunnerError("Outgoing connections contain target and description; source is assigned by the platform.")
                result["connections"].append({**connection, "source": component.get("component_id")})
        if isinstance(component.get("input_requirements"), list):
            entries = _dependency_inputs(component["input_requirements"], None)
            for dependency in component.get("dependencies", []):
                if not isinstance(dependency, dict) or "input_requirements" not in dependency:
                    continue
                if not isinstance(dependency.get("name"), str):
                    raise RunnerError("An input requirement's owning dependency must have a name.")
                if dependency.get("local_assessment") is None:
                    dependency.pop("local_assessment", None)
                elif dependency["local_assessment"].get("documentation") is None:
                    dependency["local_assessment"].pop("documentation", None)
                entries.extend(_dependency_inputs(dependency.pop("input_requirements"), dependency["name"],
                                                  _DEPENDENCY_PROVIDERS.get(dependency.get("provisioning"))))
            component["input_requirements"] = entries
        for field_name, key_name, value_name in (("runtimes", "name", "version"),
                                                ("input_requirements", "variable", "requirement")):
            entries = component.get(field_name)
            if not isinstance(entries, list):
                continue
            mapping = {}
            for entry in entries:
                if (not isinstance(entry, dict) or set(entry) != {key_name, value_name}
                        or not isinstance(entry[key_name], str)):
                    raise RunnerError("A structured findings entry has invalid fields or an invalid name.")
                item = entry[value_name]
                if field_name == "input_requirements" and isinstance(item, dict):
                    item = {name: content for name, content in item.items() if name not in optional or content is not None}
                if entry[key_name] in mapping:
                    if mapping[entry[key_name]] == item:
                        continue
                    if field_name == "runtimes":
                        if mapping[entry[key_name]] is None and item is not None:
                            mapping[entry[key_name]] = item
                        continue
                    mapping[entry[key_name]] = _one_requirement(mapping[entry[key_name]], item, entry[key_name])
                    continue
                mapping[entry[key_name]] = item
            component[field_name] = mapping
    for disposition in result.get("repository_dispositions", []):
        if "consumers" in disposition:
            consumers = disposition.pop("consumers")
            disposition["component_ids"] = ([component["component_id"] for component in result.get("components", [])
                                            if component.get("repository_id") == disposition.get("repository_id")]
                                           if disposition.get("role") == "application" else consumers)
    return result


def _analysis_payload(analysis: dict) -> dict:
    result = {name: copy.deepcopy(analysis[name]) for name in ANALYSIS_SCHEMA["properties"] if name in analysis}
    for component in result["components"]:
        for requirement in component["input_requirements"].values():
            requirement.pop("status", None)
            requirement.pop("binding_supported", None)
            requirement.pop("blocks_start", None)
    return result


def _keep_external(dependency: dict) -> None:
    """Record an external service gap so its evidenced settings can be requested."""
    assessment = dependency.get("local_assessment") if isinstance(dependency.get("local_assessment"), dict) else {}
    capabilities = [item for item in dependency.get("capabilities") or [] if isinstance(item, str) and item.strip()]
    unmet = [item for item in assessment.get("unmet_capabilities") or [] if isinstance(item, str) and item.strip()]
    reason = assessment.get("reason")
    dependency["provisioning"] = "external"
    dependency["local_assessment"] = {
        "candidate": assessment.get("candidate") or "local substitute",
        "outcome": "incompatible",
        "reason": reason.strip() if isinstance(reason, str) and reason.strip() else
                  "The source requires this external service, and no retrieved document shows a compatible local substitute.",
        "unmet_capabilities": unmet or capabilities or ["authenticated external service"],
    }


def _retain_unknown(dependency: dict) -> None:
    """Keep an unresolved dependency when no retrieved document supports a decision."""
    assessment = dependency.get("local_assessment") if isinstance(dependency.get("local_assessment"), dict) else {}
    dependency["provisioning"] = "unknown"
    retained = {
        "candidate": assessment.get("candidate"),
        "outcome": "unknown",
        "reason": "No retrieved compatibility document supports a local, emulated, mocked, or external decision, so this dependency stays unresolved.",
        "unmet_capabilities": [],
    }
    if assessment.get("documentation"):
        retained["documentation"] = assessment["documentation"]
    dependency["local_assessment"] = retained


def _merge_reassessment(previous: dict, changes: dict, component_ids: set[str]) -> dict:
    result = _analysis_payload(previous)
    updates = {}
    for component in changes["components"]:
        identity = component.get("component_id")
        if identity not in component_ids:
            continue
        if identity in updates:
            raise RunnerError("Reassessment returned the same component more than once. "
                              + json.dumps({"component_id": identity}))
        updates[identity] = component
    if set(updates) != component_ids:
        raise RunnerError("Reassessment must include each requested component once. "
                          + json.dumps({"requested": sorted(component_ids), "received": sorted(updates)}))
    for index, component in enumerate(result["components"]):
        replacement = updates.get(component["component_id"])
        if replacement is not None:
            if any(replacement[field] != component[field] for field in ("repository_id", "directory")):
                raise RunnerError("A targeted reassessment cannot move a component to another repository or directory. "
                                  + json.dumps({"component_id": component["component_id"],
                                                "keep_repository_id": component["repository_id"],
                                                "keep_directory": component["directory"],
                                                "submitted_repository_id": replacement.get("repository_id"),
                                                "submitted_directory": replacement.get("directory"),
                                                "correction": "Copy repository_id and directory unchanged. Change only the fields named by the validation error."}))
            previous_dependencies = {dependency["name"]: dependency for dependency in component["dependencies"]}
            for dependency in replacement["dependencies"]:
                previous_dependency = previous_dependencies.get(dependency["name"])
                unresolved_before = (previous_dependency is None or previous_dependency["provisioning"] == "unknown"
                                     or previous_dependency["provisioning"] == "external" and not external_required(previous_dependency))
                documented = bool((dependency.get("local_assessment") or {}).get("documentation"))
                if unresolved_before and not documented and dependency["provisioning"] in {"local", "emulated", "mocked", "external"}:
                    _retain_unknown(dependency)
            result["components"][index] = replacement
    result["connections"] = [connection for connection in result["connections"] if connection["source"] not in component_ids]
    result["connections"].extend(connection for connection in changes["connections"] if connection.get("source") in component_ids)
    for name in ("summary", "blockers", "limitations"):
        result[name] = changes[name]
    return result


def analysis_tools(repositories: dict[str, dict[str, bytes]] | None = None, *, component_ids: set[str] | None = None,
                   documentation_hosts: tuple[str, ...] = DEFAULT_DOCUMENTATION_HOSTS) -> list[dict]:
    repository = {"type": "string", "description": "Exact repository_id from the project."}
    if repositories and len(repositories) <= 64:
        repository["enum"] = list(repositories)
    return [
        {"type": "function", "function": {"name": "save_setup_progress",
            "description": "Save compact evidence-backed working notes for every repository, then release older raw-source context. Call alone; this does not finish analysis.",
            "parameters": _CHECKPOINT_SCHEMA}},
          _tool("read_setup_batch", "Read the next small setup-priority batch across repositories. Use the returned next_offset; follow partial files with read_file.",
              {"offset": {"type": "integer"}}, ["offset"]),
          _tool("list_directories", "List existing repository-relative folders. '.' is the root; use these exact paths for component directories.",
              {"repository_id": repository, "prefix": {"type": "string"}, "offset": {"type": "integer"}}, ["repository_id"]),
        _tool("list_files", "List files in one source snapshot without executing them.",
              {"repository_id": repository, "prefix": {"type": "string"}, "offset": {"type": "integer"}}, ["repository_id"]),
        _tool("check_files", "Check exact file existence against the complete uploaded snapshot before claiming files are missing. No source execution or network access.",
              {"repository_id": repository, "paths": {"type": "array", "minItems": 1, "maxItems": 16,
                   "items": {"type": "string", "minLength": 1, "maxLength": 500}}}, ["repository_id", "paths"]),
          _tool("read_setup_facts", "Read cached configuration-key locations and existing local imports for setup-related files. Account for keys without automatically asking for them; follow next_offset.",
              {"repository_id": repository, "offset": {"type": "integer"}}, ["repository_id"]),
        _tool("read_file", "Read up to 160 numbered lines within a byte-bounded payload. Secrets are redacted; next_line continues partial results.",
              {"repository_id": repository, "path": {"type": "string"}, "start_line": {"type": "integer"},
               "end_line": {"type": "integer"}}, ["repository_id", "path"]),
          _tool("read_files", "Read up to 8 files/ranges sharing one 16 KB payload. Prefer focused batches; next_line continues a file. Read a file alone if its preview is empty.",
              {"repository_id": repository, "requests": {"type": "array", "minItems": 1, "maxItems": 8,
                "items": {"type": "object", "additionalProperties": False, "required": ["path"],
                        "properties": {"path": {"type": "string"}, "start_line": {"type": "integer"},
                                 "end_line": {"type": "integer"}}}}}, ["repository_id", "requests"]),
          _tool("search_files", "Search for literal text with bounded secret-scanned output. Continue with next_offset when more matches are needed.",
              {"repository_id": repository, "text": {"type": "string"}, "offset": {"type": "integer"}}, ["repository_id", "text"]),
        _tool("read_compatibility_document", "Read public vendor/emulator capability documentation, never application endpoints or secrets. Approved hosts: "
              + (", ".join(documentation_hosts) or "none (lookup disabled)"),
              {"url": {"type": "string", "description": "Direct public HTTPS documentation URL without credentials, query or fragment."},
               "offset": {"type": "integer"}}, ["url"]),
        {"type": "function", "function": {"name": "finish_analysis", "description": "Submit evidence-backed findings and required input names, never secret values.",
                                 "parameters": _findings_schema(repositories, component_ids=component_ids), "strict": True}},
    ]


def _checkpoint(arguments: dict, tools: RepositoryTools) -> dict:
    from jsonschema import Draft202012Validator

    if not Draft202012Validator(_CHECKPOINT_SCHEMA).is_valid(arguments):
        raise RunnerError("Checkpoint requires repositories with repository_id, notes and evidence, plus unresolved questions.")
    identities = [item["repository_id"] for item in arguments["repositories"]]
    if len(set(identities)) != len(identities) or set(identities) != set(tools.repositories):
        raise RunnerError("Checkpoint must cover every project repository exactly once, including unread repositories.")
    result = copy.deepcopy(arguments)
    for item in result["repositories"]:
        if not item["evidence"] and any(identity[0] == item["repository_id"] for identity in tools.delivered):
            raise RunnerError("Include source evidence for each repository already inspected.")
        item["notes"] = "\n".join(_sanitize(line) for line in item["notes"].splitlines())
        for citation in item["evidence"]:
            identity = (item["repository_id"], citation["path"], citation["line"])
            if identity not in tools.delivered:
                raise RunnerError("Checkpoint citations must reference numbered lines already read from that repository.")
            citation["text"] = tools.cache[identity]
    result["unresolved"] = "\n".join(_sanitize(line) for line in result["unresolved"].splitlines())
    if len(_json_text(result).encode()) > _CHECKPOINT_SOURCE_BYTES:
        raise RunnerError("Checkpoint notes are too large. Keep essential setup facts and citations; detailed source remains readable.")
    return result


def _discard_superseded_drafts(messages: list, final_name: str) -> None:
    submissions = [index for index, message in enumerate(messages) if message.get("role") == "assistant"
                   and any(call.get("function", {}).get("name") == final_name for call in message.get("tool_calls", []))]
    if len(submissions) < 2:
        return
    kept = []
    removed = set()
    for index, message in enumerate(messages):
        if message.get("role") == "assistant":
            removed = set()
            if index in submissions[:-1]:
                removed = {call["id"] for call in message.get("tool_calls", []) if call["function"]["name"] == final_name}
                message = {**message, "tool_calls": [call for call in message["tool_calls"] if call["id"] not in removed]}
                if not message["tool_calls"]:
                    continue
        if message.get("role") == "tool" and message.get("tool_call_id") in removed:
            continue
        kept.append(message)
    messages[:] = kept


def _retry_delay(headers, attempt: int) -> float:
    for name, scale in (("retry-after-ms", 0.001), ("retry-after", 1.0)):
        value = headers.get(name)
        if value is None:
            continue
        try:
            delay = float(value) * scale
        except (TypeError, ValueError):
            if name != "retry-after":
                continue
            try:
                date = parsedate_to_datetime(value)
                if date.tzinfo is None:
                    date = date.replace(tzinfo=timezone.utc)
                delay = date.timestamp() - time.time()
            except (TypeError, ValueError, OverflowError):
                continue
        if math.isfinite(delay) and delay >= 0:
            return delay
    return min(60.0, 2.0 ** (attempt + 1)) + random.uniform(0.0, 1.0)

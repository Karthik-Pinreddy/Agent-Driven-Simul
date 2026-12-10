"""Cached, local setup evidence without importing or executing uploaded code."""

import ast
import json
import posixpath
import re
from pathlib import PurePosixPath

from platform.errors import ReviewError, RunnerError
from platform.profile import MAX_ENVIRONMENT_ENTRIES
from platform.redact import SECRET_NAMES
from platform.setting_facts import inspect_source

_INPUT_LIMIT = MAX_ENVIRONMENT_ENTRIES

_SCRIPT_EXTENSIONS = (".py", ".js", ".ts", ".tsx", ".jsx", ".mjs", ".cjs", ".cs", ".java", ".go", ".rs", ".rb", ".php", ".sh", ".ps1")
_FILE_REFERENCE = re.compile(r"(?<![\w/])(?:[\w.-]+/)*[\w.-]+\.(?:py|js|ts|tsx|jsx|mjs|cjs|cs|java|go|rs|rb|php|json|ya?ml|toml|ini|cfg|txt|sh)\b")
_LOCAL_SCRIPT_IMPORT = re.compile(r"(?:\bfrom\s*|\b(?:import|require)\s*\(?\s*)['\"](?P<path>\.{1,2}/[^'\"\r\n]+)['\"]")


class EvidenceError(ReviewError):
    """Verified source facts disagree with the submitted findings."""


class SourceEvidence:
    def __init__(self, repositories: dict[str, dict[str, bytes]]):
        self.repositories = repositories
        self.cache: dict[tuple[str, str], dict] = {}
        self.environment_cache: dict[str, dict[str, dict[str, set[int]]]] = {identity: {} for identity in repositories}

    def _resolve(self, repository: str, path: str, reference: str, *, python: bool = False, level: int = 0) -> set[str]:
        files = self.repositories[repository]
        parent = PurePosixPath(path).parent
        if python:
            if level:
                for _ in range(level - 1):
                    parent = parent.parent
                roots = [parent]
            else:
                roots = [parent, *parent.parents]
            relative = reference.replace(".", "/")
            for root in roots:
                base = str(root / relative)
                found = {candidate for candidate in (base + ".py", base + "/__init__.py") if candidate in files}
                if found:
                    return found
            return set()
        base = posixpath.normpath(str(parent / reference))
        candidates = [base, *(base + suffix for suffix in _SCRIPT_EXTENSIONS),
                      *(base + "/index" + suffix for suffix in (".js", ".ts", ".tsx", ".jsx", ".mjs", ".cjs"))]
        return {candidate for candidate in candidates if candidate in files}

    def facts(self, repository: str, path: str) -> dict:
        identity = (repository, path)
        if identity in self.cache:
            return self.cache[identity]
        content = self.repositories[repository][path]
        result = {"settings": {}, "default_flags": {}, "configuration": [], "references": set()}
        self.cache[identity] = result
        self.environment_cache[repository][path] = result["settings"]
        if len(content) > 1024 * 1024 or b"\x00" in content:
            return result
        try:
            text = content.decode("utf-8-sig")
            inspection = inspect_source(path, content)
            for name, fact in inspection.settings.items():
                result["settings"].setdefault(name, set()).update(fact.lines)
                _note_default(result["default_flags"], name, fact)
            for name, fact in self._python_links(repository).get(path, {}).items():
                result["settings"].setdefault(name, set()).update(fact.lines)
                _note_default(result["default_flags"], name, fact)
            result["configuration"].extend({"name": item.name, "line": item.line} for item in inspection.configuration)
            if path.endswith(".py"):
                tree = ast.parse(text)
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            result["references"].update(self._resolve(repository, path, alias.name, python=True))
                    elif isinstance(node, ast.ImportFrom):
                        module = node.module or ""
                        if module:
                            result["references"].update(self._resolve(repository, path, module, python=True, level=node.level))
                        for alias in node.names:
                            if alias.name != "*":
                                reference = ".".join(part for part in (module, alias.name) if part)
                                result["references"].update(self._resolve(repository, path, reference, python=True, level=node.level))
            else:
                if path.endswith((".js", ".ts", ".tsx", ".jsx", ".mjs", ".cjs")):
                    for match in _LOCAL_SCRIPT_IMPORT.finditer(text):
                        result["references"].update(self._resolve(repository, path, match.group("path")))
                elif path.endswith(".json"):
                    manifest = json.loads(text)
                    if isinstance(manifest, dict):
                        for key in ("scriptFile", "main", "module"):
                            reference = manifest.get(key)
                            if isinstance(reference, str):
                                result["references"].update(self._resolve(repository, path, reference))
        except (SyntaxError, UnicodeError, ValueError, RecursionError):
            pass
        return result

    def _python_links(self, repository: str) -> dict:
        links = getattr(self, "_links", None)
        if links is None:
            self._links = {}
            links = self._links
        if repository not in links:
            from platform.setting_facts import link_python_settings
            links[repository] = link_python_settings(self.repositories[repository])
        return links[repository]

    def provided_packages(self) -> dict[str, set[str]]:
        """Package names each snapshot can provide to another snapshot."""
        found = {repository: set() for repository in self.repositories}
        for repository, files in self.repositories.items():
            for path, content in files.items():
                leaf = path.rsplit("/", 1)[-1].casefold()
                text = content.decode("utf-8", "replace") if len(content) <= 200_000 and b"\x00" not in content[:4096] else ""
                if leaf == "pyproject.toml":
                    match = re.search(r"(?m)^name\s*=\s*[\"']([^\"']+)[\"']", text)
                    if match:
                        found[repository].add(match.group(1).strip())
                elif leaf == "package.json" and text:
                    try:
                        name = json.loads(text).get("name")
                    except json.JSONDecodeError:
                        name = None
                    if isinstance(name, str) and name.strip():
                        found[repository].add(name.strip())
                elif leaf == "__init__.py":
                    parent = path.rsplit("/", 1)[0] if "/" in path else ""
                    top = parent.split("/", 1)[0]
                    if top and "/" not in parent:
                        found[repository].add(top)
                elif "/" not in path and path.endswith(".py") and leaf not in {"setup.py", "app.py", "main.py"}:
                    found[repository].add(path[:-3])
        return found

    def project_links(self) -> list[dict]:
        """Imports in one snapshot that name a package provided by another snapshot."""
        provided = self.provided_packages()
        links = []
        seen = set()
        for repository, files in self.repositories.items():
            local = provided.get(repository, set())
            wanted = self._imported_names(repository, files)
            for name in sorted(wanted):
                if name in local:
                    continue
                for provider, packages in provided.items():
                    if provider == repository or name not in packages:
                        continue
                    identity = (repository, provider, name)
                    if identity in seen:
                        continue
                    seen.add(identity)
                    links.append({"consumer": repository, "provider": provider, "name": name})
        return links

    def _imported_names(self, repository: str, files: dict[str, bytes]) -> set[str]:
        names = set()
        for path, content in files.items():
            if len(content) > 1024 * 1024 or b"\x00" in content:
                continue
            text = content.decode("utf-8", "replace")
            if path.endswith(".py"):
                try:
                    tree = ast.parse(text)
                except SyntaxError:
                    continue
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            root = alias.name.split(".", 1)[0]
                            if root and not self._resolve(repository, path, alias.name, python=True):
                                names.add(root)
                    elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                        root = node.module.split(".", 1)[0]
                        if not self._resolve(repository, path, node.module, python=True):
                            names.add(root)
            elif path.endswith("package.json"):
                try:
                    document = json.loads(text)
                except json.JSONDecodeError:
                    continue
                for section in ("dependencies", "devDependencies"):
                    values = document.get(section) if isinstance(document, dict) else None
                    if isinstance(values, dict):
                        names.update(str(name) for name in values)
        return names

    def reachable(self, repository: str, paths) -> set[str]:
        pending = list(paths)
        visited: set[str] = set()
        files = self.repositories[repository]
        while pending:
            path = pending.pop()
            if path in visited or path not in files:
                continue
            visited.add(path)
            if _skipped_source(path):
                continue
            pending.extend(self.facts(repository, path)["references"] - visited)
        return visited - {path for path in visited if _skipped_source(path)}

    def component_reachable(self, component: dict) -> set[str]:
        """Files this component's evidence and entrypoints import."""
        repository = component.get("repository_id")
        files = self.repositories.get(repository) or {}
        roots = set()
        for citation in component.get("evidence") or []:
            if isinstance(citation, dict) and citation.get("path") in files:
                roots.add(citation["path"])
        directory = str(component.get("directory") or ".")
        for entrypoint in component.get("entrypoints") or []:
            if not isinstance(entrypoint, str):
                continue
            for reference in [entrypoint, *_FILE_REFERENCE.findall(entrypoint)]:
                for candidate in (reference, posixpath.normpath(directory + "/" + reference)):
                    if candidate in files and not _values_catalogue(candidate):
                        roots.add(candidate)
        return self.reachable(repository, roots) if repository in self.repositories else set()

    def _move_settings_to_the_component_that_reads_them(self, findings: dict) -> None:
        """A required setting stays on the component whose code reads it.

        A file already in the upload does not become a new component. The setting moves
        to the component that imports the file, or to the component whose program lives
        in the same part of the upload as the file that imports it.
        """
        for repository, files in self.repositories.items():
            components = [item for item in findings.get("components") or []
                          if isinstance(item, dict) and item.get("repository_id") == repository]
            if not components:
                continue
            reachable = {id(item): self.component_reachable(item) for item in components}
            importers = self._importers(repository)
            for component in components:
                requirements = component.get("input_requirements") or {}
                remove = []
                for variable, requirement in list(requirements.items()):
                    if not isinstance(requirement, dict) or not requirement.get("required"):
                        continue
                    outside = [item.get("path") for item in requirement.get("evidence") or []
                               if isinstance(item, dict) and item.get("path") in files
                               and item.get("path") not in reachable[id(component)]
                               and not _values_catalogue(item.get("path") or "")]
                    if not outside:
                        continue
                    owner = self._owner_for_read(components, reachable, importers, outside[0])
                    if owner is None or owner is component:
                        continue
                    if outside[0] not in reachable[id(owner)]:
                        self._cover_read(owner, importers, outside[0])
                        reachable[id(owner)] = self.component_reachable(owner)
                    dest = owner.setdefault("input_requirements", {})
                    if variable not in dest and len(dest) < _INPUT_LIMIT:
                        dest[variable] = requirement
                    remove.append(variable)
                for variable in remove:
                    requirements.pop(variable, None)

    def _importers(self, repository: str) -> dict[str, list[str]]:
        found: dict[str, list[str]] = {}
        for path in self.repositories[repository]:
            if not path.endswith(".py") or _skipped_source(path):
                continue
            for reference in self.facts(repository, path)["references"]:
                found.setdefault(reference, []).append(path)
        return found

    def _owner_for_read(self, components: list[dict], reachable: dict, importers: dict[str, list[str]], path: str) -> dict | None:
        readers = [item for item in components if path in reachable[id(item)]]
        if readers:
            return max(readers, key=lambda item: (_path_score(item, path), len(str(item.get("directory") or ""))))
        candidates = importers.get(path) or [path]
        scored = [(max(_path_score(item, candidate) for candidate in candidates), item) for item in components]
        best = max(scored, key=lambda item: item[0])
        return best[1] if best[0] > 0 else None

    @staticmethod
    def _cover_read(owner: dict, importers: dict[str, list[str]], path: str) -> None:
        """The owner's program must reach the file it was given; its importer in the same part of the upload is the way in."""
        candidates = importers.get(path) or [path]
        entry = max(candidates, key=lambda candidate: _path_score(owner, candidate))
        entrypoints = owner.setdefault("entrypoints", [])
        if entry not in entrypoints:
            entrypoints.append(entry)

    def summary(self, repository: str, paths) -> list[dict]:
        result = []
        for path in sorted(self.reachable(repository, paths)):
            facts = self.facts(repository, path)
            for name, lines in sorted(facts["settings"].items()):
                entry = {"kind": "environment", "path": path, "line": min(lines), "variable": name}
                if facts["default_flags"].get(name):
                    entry["has_default"] = True
                result.append(entry)
            result.extend({"kind": "configuration", "path": path, "line": item["line"], "variable": item["name"]}
                          for item in facts["configuration"])
            if facts["references"]:
                result.append({"kind": "local_imports", "path": path, "existing_files": sorted(facts["references"])})
        return result

    def verify_findings(self, findings: dict) -> None:
        conflicts = self._file_claim_conflicts(findings)
        self._cover_program_files(findings)
        self._move_settings_to_the_component_that_reads_them(findings)
        missing = []
        for component in findings["components"]:
            repository = component["repository_id"]
            files = self.repositories[repository]
            roots = {citation["path"] for citation in component["evidence"]}
            for entrypoint in component["entrypoints"]:
                for reference in [entrypoint, *_FILE_REFERENCE.findall(entrypoint)]:
                    roots.update(candidate for candidate in (reference, posixpath.normpath(component["directory"] + "/" + reference))
                                 if candidate in files)
            covered = {requirement.get("environment_override", {}).get("name", name)
                       for name, requirement in component["input_requirements"].items()}
            code_roots = {path for path in roots if not _values_catalogue(path)}
            reachable_code = {path for path in self.reachable(repository, code_roots) if not _values_catalogue(path)}
            observations: dict[str, dict] = {}
            for path in sorted(reachable_code):
                if _skipped_source(path):
                    continue
                facts = self.facts(repository, path)
                for name, lines in facts["settings"].items():
                    if name in covered:
                        continue
                    item = observations.get(name)
                    has_default = bool(facts["default_flags"].get(name))
                    evidence = {"path": path, "line": min(lines)}
                    if item is None:
                        observations[name] = {"has_default": has_default, "evidence": evidence}
                    else:
                        item["has_default"] = item["has_default"] and has_default
            for name, item in sorted(observations.items()):
                if item["has_default"]:
                    _record_optional_setting(component, name, item["evidence"])
                    continue
                if _record_verified_read(component, name, item["evidence"], files):
                    continue
                missing.append({"repository_id": repository, "component_id": component["component_id"],
                                "variable": name, "evidence": item["evidence"]})
            for variable, requirement in component["input_requirements"].items():
                outside = [item["path"] for item in requirement.get("evidence", [])
                           if not _values_catalogue(item["path"]) and item["path"] not in reachable_code]
                if outside and requirement.get("required") and any(path not in files for path in outside):
                    missing.append({"repository_id": repository, "component_id": component["component_id"],
                                    "variable": variable, "read_by": outside[0],
                                    "correction": "This setting is read by code outside this component. "
                                                  "Add the function that reads it as its own component, and do not attach the setting to an unrelated local service."})
        uncovered = self._uncovered_required_settings(findings)
        if uncovered:
            raise RunnerError("Required settings are read by code that no component covers. "
                              + json.dumps({"uncovered_settings": uncovered[:12], "total": len(uncovered),
                                            "correction": "Include each listed file in the one application component that owns it, "
                                            "by citing that file or an entrypoint that imports it. "
                                            "Do not create a separate component for every handler of the same program. "
                                            "Keep sample values in local.settings.json out of unrelated components. "
                                            "A cloud API key or endpoint is team-owned, not a setting of a local service."}))
        if missing or conflicts:
            affected = {item["component_id"] for item in missing}
            affected.update(component["component_id"] for component in findings["components"]
                            if any(item["repository_id"] == component["repository_id"] for item in conflicts))
            raise EvidenceError("The findings contradict or omit verified setup evidence. "
                                + json.dumps({"existing_files_reported_missing": conflicts[:8],
                                            "missing_settings": missing[:12], "total_missing_settings": len(missing),
                                            "correction": "Correct only the listed components. "
                                            "Read the existing source paths and remove any false missing-file claims. "
                                            "Account for every listed setting that has no source default. "
                                            "Settings that already have a default are recorded as optional and do not need another copy. "
                                            "Do not turn every discovered key into a required team question."}), affected, findings)

    def _uncovered_required_settings(self, findings: dict) -> list[dict]:
        """Code that reads a required setting must belong to some component."""
        covered: set[tuple[str, str]] = set()
        for component in findings["components"]:
            repository = component["repository_id"]
            roots = {citation["path"] for citation in component["evidence"]}
            roots.update(component.get("entrypoints") or [])
            roots = {path for path in roots if not _values_catalogue(path)}
            covered.update((repository, path) for path in self.reachable(repository, roots))
        found = []
        seen = set()
        for repository, files in self.repositories.items():
            for path in sorted(files):
                if (repository, path) in covered or not path.endswith(_SCRIPT_EXTENSIONS) or _skipped_source(path):
                    continue
                facts = self.facts(repository, path)
                for name, lines in sorted(facts["settings"].items()):
                    if facts["default_flags"].get(name):
                        continue
                    identity = (repository, path, name)
                    if identity in seen:
                        continue
                    seen.add(identity)
                    found.append({"repository_id": repository, "path": path, "line": min(lines), "variable": name})
        return found

    def _cover_program_files(self, findings: dict) -> None:
        """Settings read by the same upload belong to its one program component."""
        owners: dict[str, list] = {}
        for component in findings.get("components") or []:
            if isinstance(component, dict) and component.get("repository_id") in self.repositories:
                owners.setdefault(component["repository_id"], []).append(component)
        for repository, components in owners.items():
            if len(components) != 1:
                continue
            component = components[0]
            roots = {citation["path"] for citation in component.get("evidence") or [] if isinstance(citation, dict)}
            roots.update(component.get("entrypoints") or [])
            reachable = self.reachable(repository, {path for path in roots if path in self.repositories[repository]})
            for path in sorted(self.repositories[repository]):
                if path in reachable or not path.endswith(_SCRIPT_EXTENSIONS) or _skipped_source(path) or _values_catalogue(path):
                    continue
                facts = self.facts(repository, path)
                required = [(name, min(lines)) for name, lines in facts["settings"].items() if lines and not facts["default_flags"].get(name)]
                if not required:
                    continue
                component.setdefault("entrypoints", []).append(path)
                for name, line in required:
                    _record_program_setting(component, name, {"path": path, "line": line}, self.repositories[repository])

    def _file_claim_conflicts(self, findings: dict) -> list[dict]:
        conflicts = []
        for statement in [findings.get("summary", ""), *findings.get("blockers", []), *findings.get("limitations", [])]:
            scoped = {identity for identity in self.repositories if identity in statement} or set(self.repositories)
            for match in _FILE_REFERENCE.finditer(statement):
                before = statement[max(0, match.start() - 70):match.start()]
                after = statement[match.end():match.end() + 220]
                missing = (re.search(r"(?i)\b(?:missing|absent|cannot find|could not find|cannot locate)(?:\s+(?:file|module|source))?\s*[`'\"]?$", before)
                           or re.search(r"(?i)^[`'\"]?\s+(?:(?:is|was|are|were)\b[^.!?\n]{0,170})?"
                                        r"\b(?:not (?:present|found|included|provided)|missing|absent)"
                                        r"(?=\s+(?:from|in|within)\b|[.,;!?]|\s*$)", after))
                if not missing:
                    continue
                path = match.group()
                existing = [{"repository_id": identity, "path": path} for identity in sorted(scoped) if path in self.repositories[identity]]
                conflicts.extend(item for item in existing if item not in conflicts)
        return conflicts

    def verify_file_claims(self, findings: dict) -> None:
        conflicts = self._file_claim_conflicts(findings)
        if conflicts:
            raise RunnerError("A claimed missing source file exists in the uploaded snapshot. "
                              + json.dumps({"existing_files": conflicts[:8], "correction": "Read these exact paths and revise the finding. "
                                            "A partial preview is not the full repository; use check_files before claiming absence."}))


def _path_score(component: dict, path: str) -> int:
    """How closely a component's own program matches a file in the same upload."""
    directory = str(component.get("directory") or ".").strip("/")
    score = 0
    if directory not in {"", "."} and (path == directory or path.startswith(directory + "/")):
        score = 100 + len(directory)
    tops = {entry.split("/", 1)[0] for entry in component.get("entrypoints") or []
            if isinstance(entry, str) and "/" in entry}
    if "/" in path and path.split("/", 1)[0] in tops:
        score += 10
    return score


def _note_default(flags: dict, name: str, fact) -> None:
    """Record a usable default. An empty string does not count."""
    usable = bool(fact.has_default and not getattr(fact, "empty_default", False))
    flags[name] = usable if name not in flags else flags[name] and usable


def _values_catalogue(path: str) -> bool:
    """Sample value files are not proof that this component reads every name in them."""
    name = PurePosixPath(path).name.casefold()
    return name == "local.settings.json" or name.startswith(".env") or name.startswith("appsettings")


def _skipped_source(path: str) -> bool:
    """Local tests and tool folders are not the program the sandbox starts."""
    pure = PurePosixPath(path)
    parts = {part.casefold() for part in pure.parts}
    if parts & {"test", "tests", "__tests__", "spec", "specs", ".vscode", "node_modules", "venv", ".venv"}:
        return True
    name = pure.name.casefold()
    stem = pure.stem.casefold()
    return (
        name == "conftest.py"
        or (pure.suffix.casefold() in {".sh", ".bash", ".ps1"}
            and re.fullmatch(r"(?:run|execute|invoke|start)(?:[_-][a-z0-9]+)*[_-]tests?(?:[_-][a-z0-9]+)*", stem) is not None)
        or stem.startswith("test_")
        or stem.endswith("_test")
        or stem.endswith(".test")
        or stem.endswith(".spec")
        or ".test." in name
        or ".spec." in name
    )


def _record_optional_setting(component: dict, name: str, evidence: dict) -> bool:
    """Keep a sourced default instead of rejecting the whole analysis for omitting it."""
    requirements = component["input_requirements"]
    if name in requirements:
        return True
    if len(requirements) >= _INPUT_LIMIT:
        return False
    requirements[name] = {
        "type": "string",
        "required": False,
        "sensitive": bool(SECRET_NAMES.search(name)),
        "reason": "The source already supplies a default, so this setting is optional.",
        "binding": "environment",
        "provided_by": "team",
        "dependency": None,
        "evidence": [dict(evidence)],
        "status": "not_requested",
        "binding_supported": True,
    }
    return True


def _record_verified_read(component: dict, name: str, evidence: dict, files: dict[str, bytes]) -> bool:
    """Record a read the model omitted. A simulated service stays platform-owned."""
    requirements = component.setdefault("input_requirements", {})
    if name in requirements:
        return True
    if len(requirements) >= _INPUT_LIMIT:
        return False
    from platform.emulators import emulator_from_client, is_external_service_input
    from platform.project_inputs import _EXTERNAL_SERVICE_REASON
    emulator = emulator_from_client(files, str(component.get("directory") or "."), name)
    if emulator is not None:
        requirements[name] = {
            "type": "string",
            "required": True,
            "sensitive": bool(SECRET_NAMES.search(name)),
            "reason": "The sandbox simulates this service and supplies this value.",
            "binding": "environment",
            "provided_by": "platform",
            "dependency": None,
            "evidence": [dict(evidence)],
            "status": "platform_planned",
            "binding_supported": True,
        }
        return True
    if is_external_service_input(name):
        requirements[name] = {
            "type": "string",
            "required": True,
            "sensitive": bool(SECRET_NAMES.search(name)),
            "reason": _EXTERNAL_SERVICE_REASON,
            "binding": "environment",
            "provided_by": "team",
            "dependency": _external_dependency(component),
            "evidence": [dict(evidence)],
            "binding_supported": True,
        }
        return True
    _record_optional_setting(component, name, evidence)
    return True


def _record_program_setting(component: dict, name: str, evidence: dict, files: dict[str, bytes] | None = None) -> None:
    """Keep a setting read by the program. A client library selects a sandbox service; the name does not."""
    requirements = component.setdefault("input_requirements", {})
    if name in requirements or len(requirements) >= _INPUT_LIMIT:
        return
    from platform.emulators import emulator_from_client, is_endpoint_or_key
    emulator = emulator_from_client(files or {}, str(component.get("directory") or "."), name)
    requirement = {
        "type": "string",
        "required": True,
        "sensitive": bool(SECRET_NAMES.search(name)),
        "reason": "Read by this program and not given a default.",
        "binding": "environment",
        "provided_by": "platform" if emulator else "team",
        "dependency": None,
        "evidence": [dict(evidence)],
        "binding_supported": True,
    }
    if emulator is None and is_endpoint_or_key(name):
        requirement["dependency"] = _external_dependency(component)
    requirements[name] = requirement


def _external_dependency(component: dict) -> str:
    dependencies = component.setdefault("dependencies", [])
    external = [item for item in dependencies if isinstance(item, dict) and item.get("provisioning") == "external" and item.get("name")]
    if len(external) == 1:
        return external[0]["name"]
    name = "external-service"
    if not any(isinstance(item, dict) and item.get("name") == name for item in dependencies):
        evidence = [dict(item) for item in (component.get("evidence") or [])[:1] if isinstance(item, dict)]
        if not evidence and component.get("entrypoints"):
            evidence = [{"path": component["entrypoints"][0], "line": 1}]
        dependencies.append({
            "name": name,
            "provisioning": "external",
            "reason": "The program reads an endpoint or key that the sandbox does not run.",
            "capabilities": ["external service"],
            "evidence": evidence,
            "local_assessment": {
                "candidate": "docker emulator",
                "outcome": "incompatible",
                "reason": "No Docker emulator covers these capabilities.",
                "unmet_capabilities": ["external service API"],
            },
        })
    return name
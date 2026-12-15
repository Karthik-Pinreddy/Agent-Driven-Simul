"""Decide, per external dependency, whether the sandbox mocks it or the team supplies the real service.

Mock is the default: the SWAT use case is reproducing an incident offline. The team can switch any
dependency to real in JSON 2 (setup.external_services). A mocked dependency becomes platform-owned:
its endpoint points at a WireMock stand-in and its credential is generated. The original
provisioning is kept so the choice can be reversed without re-analysis.
"""

import copy
import re

from platform.errors import RunnerError

MOCK_MODES = ("mock", "real", "record")
DEFAULT_MODE = "mock"
_ENDPOINT_NAME = re.compile(r"(ENDPOINT|URL|URI|HOST|BASE|ADDRESS|SERVER)", re.I)
_VERSION_NAME = re.compile(r"(API[_-]?VERSION|VERSION)", re.I)
_NAME_NAME = re.compile(r"(DEPLOYMENT|MODEL|INDEX|CONTAINER|DATABASE|TENANT|ACCOUNT|NAMESPACE|PROJECT|REGION|SCOPE)", re.I)
_DEPENDENCY_BLOCKER = re.compile(r"^Resolve dependency ([^/\s]+)/(.+?) before requesting inputs\.?$", re.I)


def _is_switchable(dependency: dict) -> bool:
    """An external dependency, or one the policy already turned into a mock."""
    if not isinstance(dependency, dict):
        return False
    return dependency.get("provisioning") == "external" or dependency.get("external_provisioning") == "external"


def mockable_dependencies(analysis: dict) -> list[dict]:
    found = []
    for component in analysis.get("components") or []:
        for dependency in component.get("dependencies") or []:
            if _is_switchable(dependency):
                found.append({"repository_id": component["repository_id"], "component_id": component["component_id"],
                              "dependency": dependency["name"]})
    return found


def _is_endpoint_setting(name: str, requirement: dict) -> bool:
    return requirement.get("format") in {"http_url", "https_url"} or bool(_ENDPOINT_NAME.search(name))


def chosen_modes(inputs: dict | None) -> dict[tuple[str, str, str], str]:
    entries = ((inputs or {}).get("setup") or {}).get("external_services") or []
    result = {}
    for entry in entries:
        if isinstance(entry, dict) and entry.get("mode") in MOCK_MODES:
            result[(entry.get("repository_id"), entry.get("component_id"), entry.get("dependency"))] = entry["mode"]
    return result


def chosen_upstreams(inputs: dict | None) -> dict[tuple[str, str, str], str]:
    """Real endpoints the team supplied for record mode."""
    entries = ((inputs or {}).get("setup") or {}).get("external_services") or []
    return {(entry.get("repository_id"), entry.get("component_id"), entry.get("dependency")): entry["upstream"]
            for entry in entries if isinstance(entry, dict) and isinstance(entry.get("upstream"), str) and entry["upstream"]}


def _needs_dependency_resolution(dependency: dict) -> bool:
    from platform.project_inputs import external_required

    if not isinstance(dependency, dict):
        return False
    provisioning = dependency.get("provisioning")
    if provisioning == "unknown":
        return True
    if provisioning == "external":
        return not external_required(dependency)
    return False


def _prune_dependency_blockers(analysis: dict) -> None:
    blockers = analysis.get("blockers")
    if not isinstance(blockers, list):
        return
    dependencies = {(component.get("component_id"), dependency.get("name")): dependency
                    for component in analysis.get("components") or []
                    for dependency in component.get("dependencies") or []
                    if isinstance(component, dict) and isinstance(dependency, dict)}
    kept = []
    for blocker in blockers:
        if not isinstance(blocker, str):
            kept.append(blocker)
            continue
        match = _DEPENDENCY_BLOCKER.match(blocker.strip())
        if not match:
            kept.append(blocker)
            continue
        dependency = dependencies.get((match.group(1), match.group(2)))
        if dependency is None or _needs_dependency_resolution(dependency):
            kept.append(blocker)
    analysis["blockers"] = kept


def apply_mock_policy(analysis: dict, inputs: dict | None = None) -> bool:
    """Set each switchable dependency to mock, record, or real and move its settings' ownership accordingly. Returns True on change."""
    from platform.project_inputs import external_required

    modes = chosen_modes(inputs)
    before = copy.deepcopy(analysis.get("components"))
    before_blockers = list(analysis.get("blockers") or [])
    resolved_blockers = set()
    for component in analysis.get("components") or []:
        requirements = component.get("input_requirements") or {}
        for dependency in component.get("dependencies") or []:
            if not _is_switchable(dependency):
                continue
            identity = (component["repository_id"], component["component_id"], dependency["name"])
            mode = modes.get(identity, DEFAULT_MODE)
            dependency["simulation"] = mode
            dependency["external_provisioning"] = "external"
            dependency["provisioning"] = "external" if mode == "real" else "mocked"
            if mode != "real" or external_required(dependency):
                resolved_blockers.add(f"Resolve dependency {component['component_id']}/{dependency['name']} before requesting inputs.")
            for name, requirement in requirements.items():
                if not isinstance(requirement, dict) or requirement.get("dependency") != dependency["name"]:
                    continue
                # Record mode: the app points at WireMock, which forwards to the real service with the team's real credentials.
                platform_owned = mode == "mock" or (mode == "record" and _is_endpoint_setting(name, requirement))
                if platform_owned:
                    requirement["provided_by"] = "platform"
                    requirement["status"] = "platform_planned"
                else:
                    requirement["provided_by"] = "team"
                    if requirement.get("status") == "platform_planned":
                        requirement["status"] = "missing"
    if "blockers" in analysis:
        analysis["blockers"] = [blocker for blocker in before_blockers if blocker not in resolved_blockers]
        _prune_dependency_blockers(analysis)
    return before != analysis.get("components") or before_blockers != analysis.get("blockers", [])


def external_service_answers(analysis: dict, inputs: dict | None) -> list[dict]:
    """The JSON 2 section: one mode per switchable dependency, defaulting to mock. Record mode carries the real upstream URL."""
    modes = chosen_modes(inputs)
    upstreams = chosen_upstreams(inputs)
    result = []
    for item in mockable_dependencies(analysis):
        identity = (item["repository_id"], item["component_id"], item["dependency"])
        entry = {**item, "mode": modes.get(identity, DEFAULT_MODE)}
        if entry["mode"] == "record":
            entry["upstream"] = upstreams.get(identity)
        result.append(entry)
    return result


def validate_external_services(analysis: dict, submitted: object) -> list[dict]:
    if submitted is None:
        return external_service_answers(analysis, None)
    if not isinstance(submitted, list):
        raise RunnerError("setup.external_services must be an array of {repository_id, component_id, dependency, mode}.")
    allowed = {(item["repository_id"], item["component_id"], item["dependency"]) for item in mockable_dependencies(analysis)}
    seen = set()
    for entry in submitted:
        if not isinstance(entry, dict) or not {"repository_id", "component_id", "dependency", "mode"} <= set(entry) \
                or set(entry) - {"repository_id", "component_id", "dependency", "mode", "upstream"}:
            raise RunnerError("Each external_services entry keeps repository_id, component_id, dependency, mode, and an upstream URL for record mode.")
        identity = (entry["repository_id"], entry["component_id"], entry["dependency"])
        if identity not in allowed or identity in seen:
            raise RunnerError("external_services names an unknown or duplicate dependency. Reload the current project.")
        if entry["mode"] not in MOCK_MODES:
            raise RunnerError("external_services mode must be mock, record, or real.")
        upstream = entry.get("upstream")
        if entry["mode"] == "record":
            if upstream is not None and upstream_error(upstream):
                raise RunnerError(f"Record mode for {entry['dependency']}: {upstream_error(upstream)}")
        elif upstream not in (None, ""):
            raise RunnerError("upstream is only used by record mode.")
        seen.add(identity)
    return external_service_answers(analysis, {"setup": {"external_services": submitted}})


def upstream_error(value: object) -> str | None:
    """The real service URL WireMock forwards to while recording. Public https only; no credentials in the URL."""
    from urllib.parse import urlsplit
    if not isinstance(value, str) or not value.strip():
        return "Enter the real service URL to record against."
    parsed = urlsplit(value.strip())
    if parsed.scheme not in {"https", "http"} or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        return "Use a plain https://host[:port][/path] URL without credentials, query, or fragment."
    host = parsed.hostname.casefold()
    if host in {"localhost", "127.0.0.1", "::1"} or host.endswith((".localhost", ".local", ".internal", ".test", ".invalid")) or "." not in host:
        return "Record mode needs a public upstream; private and local hosts are denied by the egress proxy."
    return None


def missing_upstreams(analysis: dict, inputs: dict | None) -> list[str]:
    return [item["dependency"] for item in external_service_answers(analysis, inputs)
            if item["mode"] == "record" and upstream_error(item.get("upstream")) is not None]


def _setting_value(name: str, requirement: dict, dependency_name: str) -> dict:
    """The platform value for a mocked dependency's setting. The validator turns sensitive ones into generated credentials."""
    if requirement.get("sensitive"):
        return {"kind": "literal", "value": "sandbox-mock-key"}
    if requirement.get("format") in {"http_url", "https_url"} or _ENDPOINT_NAME.search(name):
        return {"kind": "endpoint", "dependency": dependency_name, "port": "http", "scheme": "http", "path": "/"}
    if requirement.get("enum"):
        return {"kind": "literal", "value": requirement["enum"][0]}
    if requirement.get("type") in {"integer", "number"}:
        return {"kind": "literal", "value": requirement.get("minimum", 0)}
    if requirement.get("type") == "boolean":
        return {"kind": "literal", "value": True}
    if _VERSION_NAME.search(name):
        return {"kind": "literal", "value": "2024-10-21"}
    if _NAME_NAME.search(name):
        return {"kind": "literal", "value": "sandbox"}
    return {"kind": "literal", "value": "sandbox"}


def apply_mock_plan(plan: dict, analysis: dict, repositories: dict[str, dict[str, bytes]] | None = None) -> None:
    """Add one WireMock service per mocked dependency with its bindings. Model-authored mock services are replaced."""
    from platform.mocks import MOCK_PORT, detect_mock_pack, mock_limitation, mock_service, mock_service_name
    profile = plan.get("profile")
    if not isinstance(profile, dict) or not profile.get("applications"):
        return
    mocked = []
    for component in analysis.get("components") or []:
        for dependency in component.get("dependencies") or []:
            if isinstance(dependency, dict) and dependency.get("provisioning") == "mocked":
                mocked.append((component, dependency))
    if not mocked:
        plan.setdefault("mock_bindings", [])
        return
    platform_names = {mock_service_name(dependency["name"]) for _component, dependency in mocked}
    services = [item for item in profile.get("services") or []
                if not (isinstance(item, dict) and item.get("fidelity") == "mocked" and item.get("name") not in platform_names)]
    existing = {item.get("name") for item in services if isinstance(item, dict)}
    mocked_names = {dependency["name"] for _component, dependency in mocked}
    plan["dependency_bindings"] = [item for item in plan.get("dependency_bindings") or []
                                   if not (isinstance(item, dict) and item.get("dependency") in mocked_names)]
    plan["platform_bindings"] = [item for item in plan.get("platform_bindings") or []
                                 if not (isinstance(item, dict) and _requirement_of(analysis, item) in mocked_names)]
    applications = {item.get("name"): item for item in profile.get("applications") or [] if isinstance(item, dict)}
    review = profile.setdefault("review", {"dependencies_confirmed": True, "data_confirmed": True, "limitations": []})
    limitations = review.setdefault("limitations", [])
    bindings = []
    for component, dependency in mocked:
        name = mock_service_name(dependency["name"])
        files = (repositories or {}).get(component["repository_id"], {})
        directory = str(component.get("directory") or ".")
        prefix = "" if directory == "." else directory.rstrip("/") + "/"
        texts = [content.decode("utf-8", "replace") for path, content in files.items()
                 if path.startswith(prefix) and len(content) <= 512_000 and path.endswith((".py", ".js", ".ts", ".cs", ".java", ".go", ".rb", ".php", ".json", ".toml", ".txt", ".csproj"))]
        pack = detect_mock_pack(texts, dependency["name"])
        mode = dependency.get("simulation") or "mock"
        if name not in existing:
            services.append(mock_service(dependency["name"]))
            existing.add(name)
        bindings.append({"repository_id": component["repository_id"], "component_id": component["component_id"],
                         "dependency": dependency["name"], "target": name, "pack": pack, "mode": mode})
        plan["dependency_bindings"].append({"repository_id": component["repository_id"], "component_id": component["component_id"],
                                            "dependency": dependency["name"], "target": name, "ports": {"http": MOCK_PORT}})
        for variable, requirement in (component.get("input_requirements") or {}).items():
            if not isinstance(requirement, dict) or requirement.get("dependency") != dependency["name"] or not requirement.get("required"):
                continue
            if requirement.get("provided_by") != "platform":
                continue
            plan["platform_bindings"].append({"repository_id": component["repository_id"], "component_id": component["component_id"],
                                              "variable": variable, "target": component["component_id"],
                                              "environment_variable": requirement.get("environment_override", {}).get("name", variable)
                                              if requirement.get("binding") == "configuration" else variable,
                                              "value": _setting_value(variable, requirement, dependency["name"])})
        application = applications.get(component["component_id"])
        if application is not None:
            depends = application.setdefault("depends_on", [])
            if name not in depends:
                depends.append(name)
        limitation = (mock_limitation(dependency["name"], pack) if mode == "mock" else
                      f"{dependency['name']} is recorded: WireMock forwards each call to the real service the team named and saves the exchange. "
                      "Real credentials and real data flow during this session; recordings land in the session report.")
        if limitation not in limitations and len(limitations) < 32:
            limitations.append(limitation)
    profile["services"] = services
    plan["mock_bindings"] = bindings
    plan["mock_recordings"] = validate_recordings(plan.get("mock_recordings"), repositories or {})


def validate_recordings(recordings: object, repositories: dict[str, dict[str, bytes]]) -> list[dict]:
    """Uploaded WireMock mapping files (earlier recordings) to replay for a mocked dependency."""
    import json
    if not recordings:
        return []
    if not isinstance(recordings, list) or len(recordings) > 64:
        raise RunnerError("mock_recordings must be an array of at most 64 entries.")
    result = []
    for entry in recordings:
        if not isinstance(entry, dict) or set(entry) != {"dependency", "path"} or not isinstance(entry["path"], str) or not isinstance(entry["dependency"], str):
            raise RunnerError("Each mock recording names the dependency and an uploaded .json mapping file.")
        path = entry["path"]
        if not path.endswith(".json"):
            raise RunnerError("A mock recording must be a WireMock mapping .json file.")
        full = next((f"repositories/{repository}/{path}" for repository, files in repositories.items() if path in files), None)
        if full is None:
            raise RunnerError(f"The recording {path} is not in the imported source.")
        repository, relative = full.split("/", 2)[1], full.split("/", 2)[2]
        content = repositories[repository][relative]
        if len(content) > 512_000:
            raise RunnerError(f"The recording {path} exceeds 512 KB.")
        try:
            document = json.loads(content.decode("utf-8-sig"))
        except ValueError:
            raise RunnerError(f"The recording {path} is not valid JSON.") from None
        mappings = document.get("mappings") if isinstance(document, dict) and "mappings" in document else [document]
        if not isinstance(mappings, list) or not all(isinstance(item, dict) and isinstance(item.get("request"), dict) and isinstance(item.get("response"), dict) for item in mappings):
            raise RunnerError(f"The recording {path} is not a WireMock mapping (request/response).")
        result.append({"dependency": entry["dependency"], "path": full})
    return result


def _requirement_of(analysis: dict, binding: dict) -> str | None:
    for component in analysis.get("components") or []:
        if component["component_id"] != binding.get("component_id"):
            continue
        requirement = (component.get("input_requirements") or {}).get(binding.get("variable"))
        return requirement.get("dependency") if isinstance(requirement, dict) else None
    return None


def mock_mapping_files(plan: dict, repositories: dict[str, dict[str, bytes]] | None = None) -> list[dict]:
    """Platform-rendered WireMock files for each mocked service: uploaded recordings, planner routes, then the pack."""
    from platform.mocks import mapping_files, validate_routes
    routes = validate_routes(plan.get("mock_routes"))
    result = []
    for binding in plan.get("mock_bindings") or []:
        own = [route for route in routes if route["dependency"] == binding["dependency"]]
        files = mapping_files(binding["pack"], own)
        for index, recording in enumerate(plan.get("mock_recordings") or []):
            if recording["dependency"] != binding["dependency"]:
                continue
            repository, relative = recording["path"].split("/", 2)[1], recording["path"].split("/", 2)[2]
            content = (repositories or {}).get(repository, {}).get(relative)
            if content is not None:
                files[f"01-recording-{index:02d}.json"] = content
        result.append({"service": binding["target"], "files": {name: content.decode("utf-8") for name, content in files.items()}})
    return result


def recording_options(plan: dict, inputs: dict | None) -> dict[str, str]:
    """Extra WIREMOCK_OPTIONS per mock service when the team chose record mode."""
    upstreams = chosen_upstreams(inputs)
    result = {}
    for binding in plan.get("mock_bindings") or []:
        if binding.get("mode") != "record":
            continue
        upstream = upstreams.get((binding["repository_id"], binding["component_id"], binding["dependency"]))
        if upstream_error(upstream):
            raise RunnerError(f"Record mode for {binding['dependency']} needs a real upstream URL in JSON 2 setup.external_services.")
        result[binding["target"]] = f"--proxy-all={upstream.strip()} --record-mappings --proxy-via egress-proxy:3128"
    return result

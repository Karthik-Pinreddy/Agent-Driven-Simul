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
from platform.project_inputs import EVIDENCE_SCHEMA, SECRET_NAMES, SecretBox, _evidence_text, command_port, explicit_runtime_version, external_required, file_opens_port, input_value_error, launch_file, launch_owners, listening_start_correction, page_and_child, page_start_blocker_error, runs_file_with_language, shared_setting_value, strict_json, team_requirements, validate_repository_coverage
from platform.setup_policy import validate_setup_policy

from platform.stages.plan.schema import PLAN_SCHEMA
from platform.stages.plan.bindings import application_directories, _secret_name, _place_secret, _secret_variable, _fill_from_running_emulator, _sandbox_platform_setting, _named_local_bindings, _emulator_connection_value, _apply_emulator_connection, _link_dependency_setting, _matching_service, _bind_missing_local_dependencies, execution_targets
from platform.stages.plan.commands import _writable_library_data, _command_port, _start_local_interface, _share_repository_application, _wire_run_addresses, _LOOPBACK_URL, _service_address, _unique_service_names, _place_certificate_files, _keep_service_addresses, port_probe
from platform.stages.plan.concerns import combined_source, _template, _references, _platform_value, restates_external_service, planning_concerns, names_only_a_parameter, dependency_blocks_plan, _mount_linked_libraries

def validate_plan(value: dict, analysis: dict, repositories: dict[str, dict[str, bytes]]) -> dict:
    profile_in = value.get("profile")
    if isinstance(profile_in, dict):
        profile_in.pop("service_resources", None)
        profile_in.pop("service_seeds", None)
    errors = list(Draft202012Validator(PLAN_SCHEMA).iter_errors(value))
    if errors:
        fields = set()

        def declared_fields(schema):
            if isinstance(schema, dict):
                fields.update(schema.get("properties", {}))
                for child in schema.values():
                    declared_fields(child)
            elif isinstance(schema, list):
                for child in schema:
                    declared_fields(child)

        declared_fields(PLAN_SCHEMA)
        details = []
        for error in errors[:4]:
            location = [part if isinstance(part, int) or part in fields else "*" for part in error.absolute_path]
            detail = {"location": location, "constraint": error.validator,
                      **({"expected": error.validator_value} if error.validator in {"type", "minItems", "maxItems", "required", "pattern", "enum"} else {})}
            if error.validator == "additionalProperties" and isinstance(error.instance, dict):
                detail["unexpected"] = sorted(set(error.instance) - set((error.schema or {}).get("properties", {})))
                detail["correction"] = "Remove these fields from profile. Allowed profile fields are schema_version, name, applications, services, protected, review, limits, and runtime_network. Put limitations in review.limitations." if location == ["profile"] else "Remove these fields."
            details.append(detail)
        raise RunnerError("The model returned an invalid setup-plan structure. Correct these fields: " + json.dumps(details)
                          + " Application start and service command are argument arrays; omit an unused service command. "
                                                        "Install/build/seed entries require a nonempty argv array; readiness uses process/TCP probe objects. "
                                                        "Omit HTTP_PROXY, HTTPS_PROXY, ALL_PROXY and NO_PROXY; the runner injects them automatically.")
    profile_value = value.get("profile") if isinstance(value.get("profile"), dict) else {}
    if value.get("blockers"):
        kept_blockers = []
        kept_details = []
        for index, blocker in enumerate(value["blockers"]):
            detail = next((item for item in value.get("blocker_details") or [] if isinstance(item, dict) and item.get("blocker_index") == index), None)
            text = blocker if detail is None else f"{blocker} {detail.get('requirement', '')}"
            if restates_external_service(text, analysis, component_id=None if detail is None else detail.get("component_id"),
                                         reference=None if detail is None else detail.get("reference")):
                continue
            if detail is not None:
                kept_details.append({**detail, "blocker_index": len(kept_blockers)})
            kept_blockers.append(blocker)
        if kept_blockers != value["blockers"]:
            if not kept_blockers and not profile_value.get("applications"):
                raise RunnerError("Return the application plan with blockers [] and blocker_details []. "
                                  "An external service already has its saved endpoint or key and is not a blocker.")
            value["blockers"] = kept_blockers
            value["blocker_details"] = kept_details if kept_blockers else []
    if value.get("blockers") and profile_value.get("applications"):
        raise RunnerError("A setup plan cannot list applications and blockers together. "
                          "Submit the applications when every requirement is supported, or submit a blocked plan with no applications.")
    if not value.get("blockers"):
        from platform.emulators import apply_platform_plan
        from platform.mock_policy import apply_mock_plan
        apply_platform_plan(value, analysis)
        apply_mock_plan(value, analysis, repositories)
        from platform.mocks import validate_routes
        value["mock_routes"] = validate_routes(value.get("mock_routes"))
        _unique_service_names(value)
    if value["blockers"]:
        details = value.get("blocker_details", [])
        indices = [item["blocker_index"] for item in details]
        if len(set(indices)) != len(indices) or set(indices) != set(range(len(value["blockers"]))):
            raise RunnerError("A blocked plan needs blocker_details for every blocker. "
                              "Each detail needs blocker_index, category, component_id, reference, requirement, and source evidence.")
        components = {item["component_id"]: item for item in analysis["components"]}
        for detail in details:
            component = components.get(detail["component_id"])
            if component is None:
                raise RunnerError("A blocker must reference an analyzed component.")
            files = repositories.get(component["repository_id"], {})
            for citation in detail["evidence"]:
                _evidence_text(citation, files)
            category, reference = detail["category"], detail["reference"]
            if category == "unresolved_dependency":
                dependency = next((item for item in component["dependencies"] if item["name"] == reference), None)
                if dependency is None or dependency["provisioning"] != "unknown":
                    raise RunnerError("An intentionally external or locally resolved dependency is not unresolved. "
                                      "Use its declared runtime bindings; do not require a local emulator for an external service.")
            elif category == "unsupported_input_binding":
                requirement = component["input_requirements"].get(reference)
                unsupported = requirement and requirement["required"] and (requirement.get("binding_supported") is False or
                    requirement["binding"] == "configuration" and not requirement.get("environment_override"))
                if not unsupported:
                    raise RunnerError("A supported runtime input binding is not a setup blocker. Bind the input name without requesting its value.")
            elif reference is not None:
                raise RunnerError("Platform and network blockers must cite the concrete source requirement; use a null reference.")
        refusals = []
        for detail in details:
            if detail.get("category") not in {"unsupported_platform", "unsupported_network"} or detail.get("reference") is not None:
                continue
            component = components[detail["component_id"]]
            files = repositories.get(component["repository_id"], {})
            blocker = value["blockers"][detail["blocker_index"]]
            refusal = page_start_blocker_error(component, files, f"{blocker} {detail.get('requirement', '')}")
            if refusal:
                refusals.append((detail["blocker_index"], refusal))
        if refusals:
            refused = {index for index, _refusal in refusals}
            if len(refused) == len(value["blockers"]):
                raise RunnerError(refusals[0][1])
            value["blockers"] = [blocker for index, blocker in enumerate(value["blockers"]) if index not in refused]
            value["blocker_details"] = [{**detail, "blocker_index": index}
                                        for index, detail in enumerate(item for item in details if item["blocker_index"] not in refused)]
        return value
    if value.get("blocker_details"):
        value["blocker_details"] = []
    validate_repository_coverage(analysis, repositories)
    if any(item["role"] == "excluded" for item in analysis["repository_dispositions"]):
        raise RunnerError("An excluded repository must be resolved before provisioning a complete environment.")
    result = copy.deepcopy(value)
    profile = result["profile"]
    profile["protected"] = ["*"]
    requested_network = {"mode": "internet"}
    if profile.get("runtime_network", requested_network) != requested_network:
        raise RunnerError("The generated network policy does not match the platform configuration.")
    profile["runtime_network"] = requested_network
    components = {item["component_id"]: item for item in analysis["components"]}
    execution = _share_repository_application(execution_targets(result, analysis, repositories), analysis, profile)
    _start_local_interface(profile, analysis, execution)
    for component in launch_owners(analysis["components"], repositories):
        application = next((item for item in profile.get("applications") or []
                            if isinstance(item, dict) and item.get("name") == component.get("component_id")), None)
        if application is None:
            continue
        files = repositories.get(component.get("repository_id"), {})
        message = listening_start_correction(component, files, application.get("start") or [])
        if message:
            raise RunnerError(message)
        path = launch_file(files, str(component.get("directory") or "."))
        text = files[path].decode("utf-8", errors="replace") if path and path in files else ""
        port = _command_port(application.get("start") or [])
        if path and text and not file_opens_port(text) and port is not None:
            current = application.get("ports")
            if isinstance(current, list) and current and isinstance(current[0], dict):
                current[0]["container_port"] = port
                application["ports"] = [current[0]]
            else:
                application["ports"] = [{"name": "http", "container_port": port, "protocol": "http"}]
            application["readiness"] = [port_probe(application.get("readiness"), port)]
    from platform.facts.pack import library_data_error, missing_install_error, start_file_error, start_import_error
    for application in profile.get("applications") or []:
        if not isinstance(application, dict):
            continue
        component = components.get(application.get("name"))
        if component is None:
            continue
        files = repositories.get(component.get("repository_id"), {})
        message = (start_import_error(application.get("start") or [], files)
                   or start_file_error(application.get("start") or [], files)
                   or missing_install_error(application.get("start") or [], application.get("install") or [], files)
                   or library_data_error(application.get("start") or [], application.get("install") or [], application.get("environment") or {}, files))
        if message:
            raise RunnerError(message + " " + json.dumps({"component_id": component.get("component_id")}))
    hosted = {name for name, dest in execution.items() if dest != name}
    removed = {item.get("name") for item in profile.get("services") or []
               if isinstance(item, dict) and item.get("fidelity") == "mocked" and item.get("name") in hosted}
    if removed:
        profile["services"] = [item for item in profile.get("services") or [] if item.get("name") not in removed]
        for application in profile.get("applications") or []:
            if isinstance(application, dict) and isinstance(application.get("depends_on"), list):
                application["depends_on"] = [name for name in application["depends_on"] if name not in removed]
    for binding in result.get("dependency_bindings") or []:
        if not isinstance(binding, dict) or binding.get("target") not in removed | hosted:
            continue
        dependency = next((item for component in analysis["components"] if component["component_id"] == binding.get("component_id")
                           for item in component["dependencies"] if item["name"] == binding.get("dependency")), None)
        if dependency and dependency.get("provisioning") == "local":
            binding["target"] = execution[binding["component_id"]]
    for binding in result.get("dependency_bindings", []):
        if not isinstance(binding, dict):
            continue
        target = binding.get("target")
        if target not in execution or execution[target] == target:
            continue
        service = _matching_service(str(binding.get("dependency") or ""), profile.get("services", []), "local")
        binding["target"] = service or execution[target]
    for binding in result.get("platform_bindings", []):
        if isinstance(binding, dict) and binding.get("target") in execution:
            binding["target"] = execution[binding["target"]]
    for secret in result.get("local_secrets", []):
        for binding in secret.get("targets", []):
            if isinstance(binding, dict) and binding.get("target") in execution:
                binding["target"] = execution[binding["target"]]
    for item in profile.get("applications", []) + profile.get("services", []):
        if isinstance(item, dict) and isinstance(item.get("depends_on"), list):
            folded = []
            for dependency in item["depends_on"]:
                name = execution.get(dependency, dependency)
                if name != item.get("name") and name not in folded:
                    folded.append(name)
            item["depends_on"] = folded
    seen_inputs = set()
    input_bindings = []
    config_file_bindings = []
    from platform.config_overlay import locate_configuration_file
    from platform.source_evidence import SourceEvidence
    evidence = SourceEvidence(repositories) if repositories else None
    for name, component in components.items():
        for variable, requirement in team_requirements(component).items():
            if (requirement["binding"] == "configuration" and not requirement.get("environment_override")
                    and requirement.get("binding_supported") is not False):
                path = locate_configuration_file(evidence, component["repository_id"], component, variable) if evidence else None
                if path is not None:
                    config_file_bindings.append({"repository_id": component["repository_id"], "component_id": name,
                                                 "variable": variable, "target": execution[name],
                                                 "path": f"repositories/{component['repository_id']}/{path}", "key": variable})
                    continue
            environment_name = requirement.get("environment_override", {}).get("name", variable)
            destination_key = (execution[name], environment_name)
            if destination_key in seen_inputs:
                continue
            seen_inputs.add(destination_key)
            input_bindings.append({"repository_id": component["repository_id"], "component_id": name,
                                   "variable": variable, "target": execution[name], "environment_variable": environment_name})
    result["input_bindings"] = input_bindings
    result["config_file_bindings"] = config_file_bindings
    overlaid = {(item["component_id"], item["variable"]) for item in config_file_bindings}
    owned_destinations = {(binding["target"], binding["environment_variable"])
                          for binding in result["input_bindings"] + result["platform_bindings"]}
    owned_destinations.update((binding["target"], binding["environment_variable"])
                             for secret in result["local_secrets"] for binding in secret["targets"])
    directories = application_directories(analysis)
    for application_index, application in enumerate(profile.get("applications", [])):
        name = application.get("name")
        if name not in directories:
            raise RunnerError("A generated application is not present in the analysis. "
                              + json.dumps({"location": ["profile", "applications", application_index, "name"],
                                            "name": name, "valid_component_ids": sorted(directories),
                                            "correction": "Use an analyzed component ID for each application. "
                                            "Local support services belong in services. Do not invent a new application name."}))
        application["application_dir"] = _start_directory(
            directories[name], application.get("start") or [],
            repositories.get(components[name].get("repository_id"), {}))
        versions = {}
        for component_name, component in components.items():
            if execution.get(component_name) != name:
                continue
            for language, version in component.get("runtimes", {}).items():
                if explicit_runtime_version(version):
                    versions[language] = version
        if versions:
            application["runtimes"] = versions
    for target in profile.get("applications", []) + profile.get("services", []):
        for field in ("environment", "runtime_environment"):
            if field in target:
                target[field] = {name: value for name, value in target[field].items()
                                 if (target["name"], name) not in owned_destinations}
    for component in components.values():
        team_requirements(component)
        if any(dependency_blocks_plan(component, dependency) for dependency in component["dependencies"]):
            raise RunnerError("Resolve unknown or unassessed dependencies in the findings before approving a setup plan.")
        unsupported = [variable for variable, requirement in component["input_requirements"].items()
                       if requirement["required"] and (requirement.get("binding_supported") is False or
                       requirement["binding"] == "configuration" and not requirement.get("environment_override"))
                       and (component["component_id"], variable) not in overlaid]
        if unsupported:
            raise RunnerError("Unsupported required configuration bindings cannot be cleared by a setup plan. "
                              + json.dumps({"component_id": component["component_id"], "settings": unsupported,
                                            "reason": "No uploaded JSON, properties, .env, or flat YAML file declares these keys, and the source shows no environment override."}))
    _bind_missing_local_dependencies(result, analysis, execution)
    _mount_linked_libraries(profile, analysis, repositories)
    _wire_run_addresses(profile, analysis, repositories)
    from platform.service_resources import service_resources
    profile["service_resources"] = service_resources(analysis, repositories)
    profile["service_seeds"] = _service_seeds(value.get("service_seeds"), profile, repositories)
    result["service_seeds"] = [{key: item[key] for key in ("service", "path", "database", "collection") if key in item} for item in profile["service_seeds"]]
    _unique_service_names(result)
    parsed = ProjectProfile.parse(profile)
    targets = {item.name: item for item in (*parsed.applications, *parsed.services)}
    planned_names = {item.name for item in parsed.applications}
    execution_names = set(execution.values())
    if planned_names != execution_names:
        raise RunnerError("The setup plan does not account for every analyzed application. "
                          + json.dumps({"missing_applications": sorted(execution_names - planned_names),
                                        "unexpected_applications": sorted(planned_names - execution_names),
                                        "correction": "Add one profile application for each missing component_id. "
                                                      "Use that component_id as the application name. "
                                                      "A component with no application of its own runs inside a planned application from the same repository."}))
    for application in parsed.applications:
        expected_runtimes = {runtime for name, component in components.items() if execution[name] == application.name
                             for runtime in component["runtimes"]}
        if set(application.runtimes) != expected_runtimes:
            raise RunnerError("A plan must retain exactly its analyzed executable runtimes. "
                              + json.dumps({"application": application.name, "expected_runtimes": sorted(expected_runtimes),
                                            "correction": "Additional required runtimes must be identified during analysis and resolved in JSON 2, not guessed while planning."}))
    for name, component in components.items():
        application = targets[execution[name]]
        for language, version in component["runtimes"].items():
            if not explicit_runtime_version(version):
                raise RunnerError("Resolve missing runtime versions through JSON 2 setup.runtime_versions before generating a plan.")
            actual = application.runtimes.get(language, "")
            if component.get("runtime_version_sources", {}).get(language) == "team" and actual != version:
                raise RunnerError("The setup plan changed a team-specified runtime version. "
                                  + json.dumps({"component_id": name, "runtime": language, "expected": version}))
            if actual != version and not (re.fullmatch(r"\d+(?:\.\d+)*", version) and actual.startswith(version + ".")):
                raise RunnerError("The setup plan changed a detected runtime version.")
    requested = {(item["repository_id"], item["component_id"], variable): requirement
                 for item in analysis["components"] for variable, requirement in item["input_requirements"].items()}
    dependencies = {(item["repository_id"], item["component_id"], dependency["name"]): dependency
                    for item in analysis["components"] for dependency in item["dependencies"]}
    local_dependencies = {}
    for binding in result["dependency_bindings"]:
        identity = (binding["repository_id"], binding["component_id"], binding["dependency"])
        dependency = dependencies.get(identity)
        if dependency is None or dependency["provisioning"] not in {"local", "emulated", "mocked"} or identity in local_dependencies:
            continue
        target = targets.get(binding["target"])
        if target is None:
            raise RunnerError("A local dependency must reference a component in the setup plan.")
        allowed_fidelity = {"local": {"native", "emulated"}, "emulated": {"emulated"}, "mocked": {"mocked"}}[dependency["provisioning"]]
        actual_fidelity = getattr(target, "fidelity", "native")
        if actual_fidelity not in allowed_fidelity:
            raise RunnerError("A dependency target has the wrong fidelity. "
                              + json.dumps({"dependency": f"{binding['component_id']}/{binding['dependency']}",
                                            "target": binding["target"], "provisioning": dependency["provisioning"],
                                            "fidelity": actual_fidelity,
                                            "correction": "Point a local dependency at its application or an emulated service. "
                                                          "Do not point it at a mocked service. Emulated must target emulated, and mocked must target mocked."}))
        consumer = targets[execution[binding["component_id"]]]
        if binding["target"] in execution.values() and target.name != consumer.name and not set(binding["ports"].values()) <= {port.container_port for port in target.ports}:
            raise RunnerError("A dependency port is not exposed by its target application.")
        if binding["target"] != consumer.name and binding["target"] not in consumer.depends_on:
            raise RunnerError("The consuming application must wait for its local dependency.")
        local_dependencies[identity] = {**binding, "fidelity": actual_fidelity, "settings": target.environment | getattr(target, "runtime_environment", {})}
    missing_bindings = [f"{identity[1]}/{identity[2]}" for identity, dependency in dependencies.items()
                        if dependency["provisioning"] in {"local", "emulated", "mocked"} and identity not in local_dependencies]
    if missing_bindings:
        raise RunnerError("A local dependency has no concrete setup binding. "
                          + json.dumps({"dependencies": missing_bindings,
                                        "correction": "Point each listed dependency at a service in this plan, or leave in-process code on its application."}))
    bound, destinations = set(), set()

    def destination(target: str, variable: str) -> None:
        if (target not in targets or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]*", variable)
                or variable.upper() in {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"}
                or variable.upper().startswith("SANDBOX_")):
            raise RunnerError("A setup input binding has an invalid or reserved destination.")
        identity = (target, variable)
        if identity in destinations:
            return
        for field in ("environment", "runtime_environment"):
            current = getattr(targets[target], field, None)
            if isinstance(current, dict):
                current.pop(variable, None)
        destinations.add(identity)

    for binding in result["input_bindings"]:
        identity = (binding["repository_id"], binding["component_id"], binding["variable"])
        requirement = requested.get(identity)
        if requirement is None or requirement["provided_by"] != "team" or not requirement["required"]:
            raise RunnerError("Only required team-provided settings may use input bindings.")
        if binding["target"] != execution[binding["component_id"]]:
            raise RunnerError("Application inputs may only bind to their declared execution application.")
        if requirement["binding"] == "environment":
            binding["environment_variable"] = binding["variable"]
        elif requirement["binding"] == "configuration" and binding["environment_variable"] != requirement.get("environment_override", {}).get("name"):
            raise RunnerError("A configuration input must use its evidenced environment override.")
        destination(binding["target"], binding["environment_variable"])
        bound.add(identity)
    for identity, requirement in requested.items():
        if requirement["provided_by"] != "team" or not requirement["required"] or identity in bound:
            continue
        variable = requirement.get("environment_override", {}).get("name", identity[2]) if requirement["binding"] == "configuration" else identity[2]
        if (execution[identity[1]], variable) in destinations:
            bound.add(identity)
    local_names = set()
    for secret in result["local_secrets"]:
        if secret["name"] in local_names:
            raise RunnerError("Local credential names must be unique.")
        local_names.add(secret["name"])
        secret["targets"] = [binding for binding in secret["targets"]
                             if not (components.get(binding["target"]) and binding["environment_variable"] in components[binding["target"]]["input_requirements"])]
        for binding in secret["targets"]:
            if "template" in binding:
                _template(binding["template"], {"secret": "0" * 64})
            destination(binding["target"], binding["environment_variable"])
    used_credentials = {secret["name"] for secret in result["local_secrets"] if secret["targets"]}
    preview_credentials = {name: "0" * 64 for name in local_names}
    platform_seen = set()
    platform_bindings = []
    for binding in result["platform_bindings"]:
        identity = (binding["repository_id"], binding["component_id"], binding["variable"])
        requirement = requested.get(identity)
        if requirement is None or requirement["provided_by"] != "platform" or identity in platform_seen:
            continue
        platform_seen.add(identity)
        platform_bindings.append(binding)
    for identity, requirement in requested.items():
        if not requirement["required"] or requirement["provided_by"] != "platform" or identity in platform_seen:
            continue
        variable = requirement.get("environment_override", {}).get("name", identity[2]) if requirement["binding"] == "configuration" else identity[2]
        platform_bindings.append({"repository_id": identity[0], "component_id": identity[1], "variable": identity[2],
                                  "target": execution[identity[1]], "environment_variable": variable,
                                  "value": {"kind": "literal", "value": "" if requirement["type"] == "string" else 0}})
        platform_seen.add(identity)
    result["platform_bindings"] = platform_bindings
    dropped_platform_settings = set()
    for binding in result["platform_bindings"]:
        identity = (binding["repository_id"], binding["component_id"], binding["variable"])
        secret_count = len(result["local_secrets"])
        requirement = requested.get(identity)
        if requirement is None or requirement["provided_by"] != "platform" or identity in bound:
            raise RunnerError("A platform binding is undeclared, team-owned, or duplicated.")
        if binding["target"] != execution[binding["component_id"]]:
            binding["target"] = execution[binding["component_id"]]
        if requirement["binding"] == "environment":
            binding["environment_variable"] = binding["variable"]
        elif requirement["binding"] == "configuration" and binding["environment_variable"] != requirement.get("environment_override", {}).get("name"):
            raise RunnerError("A platform configuration binding must use its evidenced environment override.")
        _apply_emulator_connection(binding, identity, analysis, result, profile, execution, local_dependencies)
        needs_service_link = (requirement.get("sensitive") or requirement.get("format") in {"http_url", "https_url"}
                              or binding["variable"].endswith(("ENDPOINT", "URL", "CONNECTION_STRING")))
        if requirement["dependency"] is not None and needs_service_link:
            dependency_binding = local_dependencies.get((*identity[:2], requirement["dependency"]))
            if dependency_binding is not None:
                _link_dependency_setting(binding, requirement, dependency_binding, result, profile,
                                         local_names, preview_credentials, destination)
        references = _references(binding["value"])
        referenced_credentials = {reference["name"] for reference in references if reference["kind"] == "credential"}
        referenced_dependencies = {reference["dependency"] for reference in references if "dependency" in reference}
        if requirement["dependency"] is not None:
            dependency = local_dependencies.get((*identity[:2], requirement["dependency"]))
            shared = {secret["name"] for secret in result["local_secrets"] if dependency
                      and any(target["target"] == dependency["target"] for target in secret["targets"])}
            if referenced_credentials - shared:
                if not _sandbox_platform_setting(analysis, binding["component_id"]):
                    del result["local_secrets"][secret_count:]
                    dropped_platform_settings.add(identity)
                    continue
                raise RunnerError("A dependency credential is not configured on the referenced service.")
            if needs_service_link and requirement["dependency"] not in referenced_dependencies and not referenced_credentials.intersection(shared):
                if not _sandbox_platform_setting(analysis, binding["component_id"]):
                    del result["local_secrets"][secret_count:]
                    dropped_platform_settings.add(identity)
                    continue
                raise RunnerError("A dependency-backed setting must reference its local dependency or a shared generated credential. "
                                  + json.dumps({"component_id": binding["component_id"], "variable": binding["variable"]}))
        if requirement["sensitive"] and not referenced_credentials and not _emulator_connection_value(binding.get("value")):
            generated = _secret_name(binding["variable"], local_names)
            secret = {"name": generated, "targets": []}
            result["local_secrets"].append(secret)
            preview_credentials[generated] = "0" * 64
            place_on = binding["target"]
            if requirement.get("dependency"):
                dependency_binding = local_dependencies.get((*identity[:2], requirement["dependency"]))
                if dependency_binding is not None:
                    place_on = dependency_binding["target"]
            _place_secret(secret, place_on, _secret_variable(generated), destination)
            value = binding.get("value")
            if isinstance(value, dict) and value.get("kind") == "template":
                value.setdefault("references", {})["credential"] = {"kind": "credential", "name": generated}
                if "{credential}" not in value.get("template", ""):
                    value["template"] = "{credential}@" + value["template"]
            else:
                binding["value"] = {"kind": "credential", "name": generated}
            referenced_credentials = {generated}
        missing_credentials = sorted(name for name in referenced_credentials if name not in preview_credentials)
        for name in missing_credentials:
            if not re.fullmatch(r"[a-z][a-z0-9-]{0,39}", name):
                raise RunnerError("A platform value references a missing generated credential. "
                                  + json.dumps({"component_id": binding["component_id"], "variable": binding["variable"],
                                                "credential": name,
                                                "correction": "Remove this credential reference. The platform fills an emulated connection string and generates a local credential when the setting needs one."}))
            secret = {"name": name, "targets": []}
            result["local_secrets"].append(secret)
            local_names.add(name)
            preview_credentials[name] = "0" * 64
            _place_secret(secret, binding["target"], _secret_variable(name), destination)
        filled_from_emulator = _fill_from_running_emulator(binding, requirement, identity, local_dependencies, profile, analysis)
        local = _named_local_bindings(local_dependencies, identity)
        try:
            preview = _platform_value(binding["value"], local, preview_credentials)
        except RunnerError as error:
            if "without a local binding" not in str(error):
                raise
            del result["local_secrets"][secret_count:]
            dropped_platform_settings.add(identity)
            continue
        allowed = requirement.get("enum") or []
        if allowed and preview not in allowed:
            folded = next((item for item in allowed if isinstance(preview, str) and str(item).casefold() == preview.casefold()), None)
            chosen = folded if folded is not None else allowed[0] if len(allowed) == 1 else None
            if chosen is not None:
                binding["value"] = {"kind": "literal", "value": chosen}
                preview = chosen
        if _platform_constraint_error(preview, requirement):
            if not filled_from_emulator:
                del result["local_secrets"][secret_count:]
                dropped_platform_settings.add(identity)
                continue
        destination(binding["target"], binding["environment_variable"])
        used_credentials.update(referenced_credentials)
        bound.add(identity)
    if dropped_platform_settings:
        result["platform_bindings"] = [item for item in result["platform_bindings"]
                                       if (item["repository_id"], item["component_id"], item["variable"]) not in dropped_platform_settings]
        bound.update(dropped_platform_settings)
    from platform.emulators import is_endpoint_or_key
    unbound = [identity for identity, requirement in requested.items()
               if requirement["required"] and identity not in bound
               and not (requirement["provided_by"] == "team" and not is_endpoint_or_key(identity[2]))]
    if unbound:
        raise RunnerError("A required setting has no team or platform binding in the setup plan. "
                          + json.dumps({"settings": [f"{identity[1]}/{identity[2]}" for identity in unbound],
                                        "correction": "Bind each listed endpoint, key, API version, or deployment name."}))
    referenced_credentials = {binding.get("value", {}).get("name") for binding in result["platform_bindings"]
                             if isinstance(binding.get("value"), dict) and binding["value"].get("kind") == "credential"}
    result["local_secrets"] = [secret for secret in result["local_secrets"]
                               if secret["targets"] or secret["name"] in referenced_credentials]
    local_names = {secret["name"] for secret in result["local_secrets"]}
    if local_names - used_credentials:
        raise RunnerError("A generated credential has no consumer.")
    for target in targets.values():
        environment = target.environment | getattr(target, "runtime_environment", {})
        if any(SECRET_NAMES.search(name) and value for name, value in environment.items()):
            raise RunnerError("Use input bindings or generated local secrets instead of literal credentials in a plan.")
    files = combined_source(repositories, result["generated_files"])
    validate_setup_policy(parsed, files)
    for application in parsed.applications:
        if not any(path.startswith(application.application_dir + "/") for path in files):
            raise RunnerError("A generated application source directory is empty.")
    blockers = planning_concerns(analysis, repositories)
    resolutions = result.get("blocker_resolutions", [])
    indices = [item["blocker_index"] for item in resolutions]
    if len(set(indices)) != len(indices) or set(indices) != set(range(len(blockers))):
        raise RunnerError("Every reported blocker needs exactly one concrete blocker_resolution before setup can continue.")
    for resolution in resolutions:
        for action in resolution["actions"]:
            target = targets.get(action["target"])
            if target is None:
                raise RunnerError("A blocker resolution references a target absent from the setup plan.")
            kind, reference = action["kind"], action["reference"]
            present = False
            if kind == "runtime" and isinstance(reference, str):
                present = bool(getattr(target, "runtimes", {}).get(reference))
            elif kind in {"install", "build", "seed"} and type(reference) is int:
                commands = getattr(target, kind, ())
                present = 0 <= reference < len(commands)
            elif kind == "environment" and isinstance(reference, str):
                present = reference in (target.environment | getattr(target, "runtime_environment", {})) or any(
                    binding.get("target") == target.name and binding.get("environment_variable") == reference
                    for binding in result.get("platform_bindings") or [])
                if not present and names_only_a_parameter(reference, analysis, repositories):
                    continue
            elif kind == "input" and isinstance(reference, str):
                present = any(binding["target"] == target.name and binding["variable"] == reference
                              for binding in result["input_bindings"])
            elif kind == "dependency" and isinstance(reference, str):
                present = reference in target.depends_on
            elif reference is None:
                if kind == "image":
                    present = bool(target.image or getattr(target, "build_image", None))
                elif kind == "start":
                    present = bool(getattr(target, "start", None) or getattr(target, "command", None))
                elif kind == "network":
                    present = bool(getattr(target, "install_network", False) or profile["runtime_network"]["mode"] == "internet")
            if not present:
                raise RunnerError("A blocker resolution must reference an existing runtime, command, setting, input binding or dependency in the validated plan. "
                                  + json.dumps({"target": action["target"], "kind": kind, "reference": reference,
                                                "correction": "Point this action at a runtime key, an install/build/seed command index, an environment key, a platform binding's environment variable, a depends_on name, or an input variable that exists on this target. "
                                                              "Use a null reference only for image, start, or network. "
                                                              "Do not add an action for an emulated container, queue, table, bucket, database, topic, or index. The platform creates those from the saved findings."}))
    from platform.plan_proof import referenced_files
    missing = referenced_files(result, repositories)
    if missing:
        raise RunnerError("The plan references files that are not in the imported source: " + ", ".join(missing)
                          + ". Use a path only when that file is in the upload. Install named packages directly when no requirements file exists.")
    return result


def _service_seeds(seeds: object, profile: dict, repositories: dict[str, dict[str, bytes]]) -> list[dict]:
    """Fixture files the plan loads into emulated services. Each file must be in the upload and have a loader."""
    from platform.service_resources import SEED_MAX_BYTES, seed_loader
    if not seeds:
        return []
    if not isinstance(seeds, list):
        raise RunnerError("service_seeds must be an array.")
    emulated = {}
    for service in profile.get("services") or []:
        if isinstance(service, dict) and service.get("fidelity") == "emulated":
            name = str(service.get("name") or "")
            emulated[name.removeprefix("emu-")] = name
    result = []
    for seed in seeds:
        if not isinstance(seed, dict) or not {"service", "path"} <= set(seed) or set(seed) - {"service", "path", "database", "collection", "target"}:
            raise RunnerError("Each service seed needs service and path, with optional database and collection.")
        service_id, path = str(seed["service"]), str(seed["path"])
        target = emulated.get(service_id)
        if target is None:
            raise RunnerError("A service seed must name an emulated service that this plan starts. "
                              + json.dumps({"service": service_id, "emulated_services": sorted(emulated)}))
        if seed_loader(service_id, path) is None:
            raise RunnerError(f"The platform has no loader for a {path.rsplit('.', 1)[-1] if '.' in path else ''} fixture in {service_id}. "
                              "Supported: SQL for postgres/mysql/mssql, json/ndjson/js for mongo, redis command files, cql, cypher, RabbitMQ definitions, Elasticsearch _bulk ndjson.")
        full = next((f"repositories/{repository}/{path}" for repository, files in repositories.items() if path in files), None)
        if full is None and path.startswith("repositories/"):
            # The planner may write the container path it is told to use elsewhere; accept it when it names an uploaded file.
            parts = path.split("/", 2)
            if len(parts) == 3 and parts[1] in repositories and parts[2] in repositories[parts[1]]:
                full = path
        if full is None:
            candidates = [f"repositories/{repository}/{candidate}" for repository, files in repositories.items()
                          for candidate in files if candidate.endswith("/" + path)]
            full = candidates[0] if len(candidates) == 1 else None
        if full is None:
            raise RunnerError(f"The seed file {path} is not in the imported source. Use an uploaded fixture path; do not invent data.")
        repository = full.split("/", 2)[1]
        if len(repositories[repository][full.split("/", 2)[2]]) > SEED_MAX_BYTES:
            raise RunnerError(f"The seed file {path} exceeds the 8 MiB fixture limit.")
        entry = {"service": service_id, "path": full, "target": target}
        for key in ("database", "collection"):
            if seed.get(key):
                entry[key] = str(seed[key])
        result.append(entry)
    return result


def plan_digest(plan: dict, project: dict) -> str:
    material = {"plan": plan, "analysis_id": project["analysis"]["analysis_id"],
                "inputs": project["inputs"], "sources": project["repositories"]}
    return hashlib.sha256(json.dumps(material, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def bind_profile(plan: dict, project: dict, owner: str, secrets: SecretBox,
                 repositories: dict[str, dict[str, bytes]] | None = None) -> ProjectProfile:
    from platform.emulators import apply_registered_runtime, drop_unassigned_services, registered_entry
    profile = copy.deepcopy(plan["profile"])
    for service in profile.get("services") or []:
        if isinstance(service, dict) and service.get("fidelity") == "emulated":
            entry = registered_entry(str(service.get("name") or ""))
            if entry is not None:
                apply_registered_runtime(service, entry)
    dependency_bindings = copy.deepcopy(plan.get("dependency_bindings") or [])
    drop_unassigned_services({"profile": profile, "dependency_bindings": dependency_bindings}, project["analysis"])
    _writable_library_data(profile)
    targets = {item["name"]: item for item in profile["applications"] + profile.get("services", [])}
    applications = {item["name"] for item in profile["applications"]}
    findings = {item["component_id"]: item for item in project["analysis"]["components"]}
    for binding in plan["input_bindings"]:
        requirement = team_requirements(findings[binding["component_id"]]).get(binding["variable"], {})
        value, owner_identity = shared_setting_value(project["analysis"], project["inputs"], binding["repository_id"], binding["variable"], requirement)
        if value is None:
            continue
        if isinstance(value, dict) and set(value) == {"ciphertext"}:
            scope = ":".join((owner, project["project_id"], project["analysis"]["analysis_id"], *owner_identity, binding["variable"]))
            value = secrets.open(scope, value)
        encoded = value if isinstance(value, str) else json.dumps(value, separators=(",", ":"), allow_nan=False)
        planned = targets[binding["target"]].get("environment", {}).get(binding["environment_variable"])
        if _service_address(planned, applications) and _LOOPBACK_URL.match(encoded):
            continue
        field = "runtime_environment" if binding["target"] in applications else "environment"
        targets[binding["target"]].setdefault(field, {})[binding["environment_variable"]] = encoded
    overlays = []
    for binding in plan.get("config_file_bindings") or []:
        requirement = team_requirements(findings[binding["component_id"]]).get(binding["variable"], {})
        value, owner_identity = shared_setting_value(project["analysis"], project["inputs"], binding["repository_id"], binding["variable"], requirement)
        if value is None:
            continue
        sensitive = isinstance(value, dict) and set(value) == {"ciphertext"}
        if sensitive:
            scope = ":".join((owner, project["project_id"], project["analysis"]["analysis_id"], *owner_identity, binding["variable"]))
            value = secrets.open(scope, value)
        encoded = value if isinstance(value, str) else json.dumps(value, separators=(",", ":"), allow_nan=False)
        overlays.append({"target": binding["target"], "path": binding["path"], "key": binding["key"],
                         "value": encoded, "sensitive": sensitive or bool(requirement.get("sensitive"))})
    if overlays:
        profile["config_overlays"] = overlays
    from platform.mock_policy import mock_mapping_files, recording_options
    mappings = mock_mapping_files(plan, repositories)
    if mappings:
        profile["mock_mappings"] = mappings
    for service_name, options in recording_options(plan, project.get("inputs")).items():
        for service in profile.get("services") or []:
            if isinstance(service, dict) and service.get("name") == service_name:
                environment = service.setdefault("environment", {})
                environment["WIREMOCK_OPTIONS"] = (environment.get("WIREMOCK_OPTIONS", "") + " " + options).strip()
    credentials = {}
    for credential in plan["local_secrets"]:
        scope = ":".join((owner, project["project_id"], plan["plan_id"], credential["name"]))
        value = secrets.open(scope, credential["stored"])
        credentials[credential["name"]] = value
        for binding in credential["targets"]:
            field = "runtime_environment" if binding["target"] in applications else "environment"
            resolved = _template(binding["template"], {"secret": value}) if "template" in binding else value
            targets[binding["target"]].setdefault(field, {})[binding["environment_variable"]] = resolved
    requirements = {(component["repository_id"], component["component_id"], name): requirement
                    for component in project["analysis"]["components"] for name, requirement in component["input_requirements"].items()}
    for binding in plan["platform_bindings"]:
        identity = (binding["repository_id"], binding["component_id"], binding["variable"])
        local = {item["dependency"]: {**item, "settings": targets[item["target"]].get("environment", {})
                         | targets[item["target"]].get("runtime_environment", {})}
             for item in dependency_bindings
                 if (item["repository_id"], item["component_id"]) == identity[:2]}
        value = _platform_value(binding["value"], local, credentials)
        if _platform_constraint_error(value, requirements[identity]):
            raise RunnerError("A generated platform value failed its input constraints.")
        encoded = value if isinstance(value, str) else json.dumps(value, separators=(",", ":"), allow_nan=False)
        targets[binding["target"]].setdefault("runtime_environment", {})[binding["environment_variable"]] = encoded
    if repositories:
        _place_certificate_files(profile, repositories)
    _keep_service_addresses(profile)
    return ProjectProfile.parse(profile)


def _start_directory(application_dir: str, start: list, files: dict[str, bytes]) -> str:
    """Run a start path from the repository root when that path is not inside the component directory."""
    parts = PurePosixPath(application_dir).parts
    if len(parts) < 3 or parts[0] != "repositories":
        return application_dir
    component = "/".join(parts[2:])
    repository = "repositories/" + parts[1]
    for token in start:
        if not isinstance(token, str) or token.startswith("-") or token in {"python", "python3", "node", "nodejs"}:
            continue
        if not (token.endswith((".py", ".js", ".mjs", ".cjs", ".ts")) or "/" in token):
            continue
        under = f"{component}/{token}" if component else token
        if token in files and under not in files:
            return repository
    return application_dir


def _platform_constraint_error(value: object, requirement: dict) -> str | None:
    """A local emulator address keeps the client's protocol (redis://, http://, amqp://) even when the finding guessed https_url."""
    message = input_value_error(value, requirement)
    if message is None or requirement.get("format") not in {"http_url", "https_url"} or not _local_emulator_url(value):
        return message
    return input_value_error(value, {key: item for key, item in requirement.items() if key != "format"})


def _local_emulator_url(value: object) -> bool:
    if not isinstance(value, str) or "://" not in value:
        return False
    parsed = urlsplit(value)
    host = parsed.hostname or ""
    return bool(parsed.scheme) and bool(host) and "." not in host and not parsed.username and not parsed.password


def plan_view(plan: dict | None) -> dict | None:
    if plan is None:
        return None
    profile = plan["profile"]
    components = profile.get("applications", []) + profile.get("services", [])
    return {"summary": plan["summary"], "approval": plan["approval"], "plan_id": plan["plan_id"],
            "execution_groups": plan.get("execution_groups", []),
            "blocker_resolutions": plan.get("blocker_resolutions", []),
            "components": [{key: value for key, value in item.items() if key not in {"environment", "runtime_environment"}} for item in components],
            "input_bindings": plan["input_bindings"], "platform_bindings": plan.get("platform_bindings", []),
            "config_file_bindings": plan.get("config_file_bindings", []),
            "mock_bindings": plan.get("mock_bindings", []), "mock_routes": plan.get("mock_routes", []),
            "mock_recordings": plan.get("mock_recordings", []),
            "dependency_bindings": plan.get("dependency_bindings", []), "generated_files": plan["generated_files"],
            "local_credentials": [{"name": item["name"], "targets": item["targets"]} for item in plan["local_secrets"]],
            "runtime_network": profile.get("runtime_network", {"mode": "offline"}),
            "resources": {"memory_mb": ProjectProfile.parse(profile).total_memory_mb,
                          "cpus": ProjectProfile.parse(profile).total_cpus},
            "service_resources": profile.get("service_resources", []),
            "service_seeds": profile.get("service_seeds", []),
            "limitations": profile.get("review", {}).get("limitations", [])}

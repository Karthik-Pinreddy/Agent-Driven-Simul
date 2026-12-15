"""Bounded model-assisted repository investigation without code execution."""

import copy
import hashlib
import json
import logging
import re
import threading
import time

from openai import APIConnectionError, APIStatusError, APITimeoutError

from platform.compatibility import DEFAULT_DOCUMENTATION_HOSTS
from platform.errors import ReviewError, RunnerError
from platform.operation_heartbeat import OperationHeartbeat
from platform.project_inputs import ANALYSIS_SCHEMA, runtime_requirements, strict_json, unresolved_components, validate_analysis
from platform.agent._common import _SOURCE_BATCH_BYTES, _CHECKPOINT_SOURCE_BYTES

from platform.agent.instructions import INSTRUCTIONS
from platform.agent.settings import AgentSettings, _sanitize, _json_text, _source_priority
from platform.agent.tools import RepositoryTools, _strict_schema, _findings_schema, _findings_arguments, _analysis_payload, _merge_reassessment, analysis_tools, _checkpoint, _discard_superseded_drafts, _retry_delay


class _NoProgress(RunnerError):
    """A detected no-progress loop; ends the pass instead of being fed back to the model as a tool error."""

def _request_completion(client, source_tools: RepositoryTools, progress, *, status: str | None = None,
                        heartbeat_interval: float = 20.0, **arguments):
    retry_limit = 5
    notice = "Model request is still running. Completed steps are retained."
    if status:
        notice = status + " Model request is still running."
    for attempt in range(retry_limit + 1):
        remaining = source_tools.deadline - time.monotonic()
        if source_tools.cancelled.is_set() or remaining <= 0:
            raise RunnerError("The analysis was cancelled or exceeded its time budget.")
        try:
            with OperationHeartbeat(progress, notice, heartbeat_interval):
                return client.chat.completions.create(timeout=min(300, remaining), **arguments)
        except APIStatusError as error:
            if error.status_code != 429:
                raise RunnerError(f"The model service rejected the request (HTTP {error.status_code}). Check the operator's endpoint, deployment, API version, permissions, and quota.") from None
            if attempt == retry_limit:
                raise RunnerError("The model service is still rate-limiting requests (HTTP 429) after five retries. "
                                  "Check deployment throughput and capacity; the analysis was not restarted.") from None
            delay = _retry_delay(error.response.headers, attempt)
            remaining = source_tools.deadline - time.monotonic()
            if delay >= remaining:
                raise RunnerError("The model service requested an HTTP 429 retry delay beyond this pass's remaining time. "
                                  "Retry later or increase the operation timeout.") from None
            rates = []
            for name, label in (("x-ratelimit-limit-tokens", "TPM limit"),
                                ("x-ratelimit-remaining-tokens", "tokens remaining"),
                                ("x-ratelimit-limit-requests", "RPM limit"),
                                ("x-ratelimit-remaining-requests", "requests remaining")):
                value = error.response.headers.get(name, "")
                if re.fullmatch(r"[0-9]{1,12}", value):
                    rates.append(f"{label}={int(value)}")
            rate_status = " Reported rate limits: " + ", ".join(rates) + "." if rates else ""
            if progress:
                progress(f"Model service throttled (HTTP 429). Retrying the same request in {delay:.1f}s "
                         f"(retry {attempt + 1} of {retry_limit}); completed analysis steps are retained." + rate_status)
            waiting = delay
            while waiting > 0:
                interval = min(30.0, waiting)
                if source_tools.cancelled.wait(interval):
                    raise RunnerError("The analysis was cancelled while waiting to retry the model request.")
                waiting -= interval
                if time.monotonic() >= source_tools.deadline:
                    raise RunnerError("The analysis exceeded its time budget while waiting to retry the model request.")
                if waiting > 0 and progress:
                    progress(f"Waiting for model service (HTTP 429); {waiting:.1f}s until retry "
                             f"{attempt + 1}/{retry_limit}. Completed analysis steps are retained." + rate_status)
        except (APIConnectionError, APITimeoutError):
            raise RunnerError("The model service could not be reached. Check the operator's model connection and network access.") from None


_PLANNING_TOOLS = {"read_setup_facts", "read_file", "read_compatibility_document", "finish_plan"}


def _planning_paths(findings: dict, repositories: dict[str, dict[str, bytes]]) -> set[tuple[str, str]]:
    """Files the planner may reread: cited evidence, entrypoints, and setup manifests."""
    allowed = set()

    def add(repository_id: object, path: object) -> None:
        if isinstance(repository_id, str) and isinstance(path, str) and path in repositories.get(repository_id, {}):
            allowed.add((repository_id, path))

    def walk(value, repository_id=None) -> None:
        if isinstance(value, dict):
            repository_id = value.get("repository_id", repository_id)
            add(repository_id, value.get("path"))
            for entry in value.get("entrypoints") or []:
                add(repository_id, entry)
            for child in value.values():
                if isinstance(child, (dict, list)):
                    walk(child, repository_id)
        elif isinstance(value, list):
            for child in value:
                walk(child, repository_id)

    walk(findings)
    for repository_id, files in repositories.items():
        for path in files:
            if _source_priority(path) <= 1:
                allowed.add((repository_id, path))
    return allowed


def _unread_snapshots(tools, repositories: dict[str, dict[str, bytes]]) -> list[str]:
    """Snapshots with no source line delivered yet. One snapshot is never blocked."""
    if len(repositories) < 2:
        return []
    seen = {repository for repository, _path, _line in tools.delivered}
    return [repository for repository in repositories if repository not in seen]


def analyze(repositories: dict[str, dict[str, bytes]], cancelled: threading.Event | None = None,
            progress=None, settings: AgentSettings | None = None, *, planning: dict | None = None,
            reviewing: dict | None = None) -> dict:
    settings = settings or AgentSettings.load()
    if planning is not None and reviewing is not None:
        raise RunnerError("Choose source reassessment or setup planning, not both in one model pass.")
    component_ids = unresolved_components(reviewing) if reviewing is not None else None
    if reviewing is not None and not component_ids:
        raise RunnerError("No unresolved components need source reassessment.")
    documentation_hosts = getattr(settings, "documentation_hosts", DEFAULT_DOCUMENTATION_HOSTS)
    tools = RepositoryTools(repositories, cancelled, documentation_hosts)
    tools.deadline = float("inf") if planning is not None else time.monotonic() + settings.timeout
    if planning is not None:
        if any(runtime_requirements(component) for component in planning["components"]):
            raise RunnerError("Runtime versions must be resolved in JSON 2 setup.runtime_versions before opening the planning model. "
                              "The planner must not choose or try versions for the team.")
        try:
            tools.evidence.verify_findings(planning)
        except RunnerError as error:
            raise RunnerError("Source findings need correction before setup planning. Analyze sources again to replace the incomplete findings. "
                              + str(error)) from None
    if reviewing is not None:
        tools.document_lines.update((citation["url"], citation["line"])
            for component in reviewing["components"] for dependency in component["dependencies"]
            for citation in (dependency.get("local_assessment") or {}).get("documentation", []))
    final_name, final_schema = "finish_analysis", ANALYSIS_SCHEMA
    from platform.emulators import emulator_instructions
    instructions = INSTRUCTIONS + "\n" + emulator_instructions()
    if planning is not None:
        from platform.project_plan import PLAN_SCHEMA, PLANNING_INSTRUCTIONS, plan_transport_schema
        final_name, final_schema = "finish_plan", PLAN_SCHEMA
        instructions = ("You are writing the setup plan for an analysis that is already complete. "
                        "Use the supplied findings, runtime versions, and emulator containers. "
                        "Do not investigate the project again, do not change a version, and do not ask for secret values. "
                        "Application entry paths come from the findings. You write the page start command. "
                        "A localhost child command in the findings is the process the page starts. "
                        "It is not the page start command, and its port is not the page port. "
                        "Emulator containers are already chosen by the platform.\n" + PLANNING_INSTRUCTIONS)
        tools.allowed_names = _PLANNING_TOOLS
        tools.allowed_paths = _planning_paths(planning, repositories)
    else:
        instructions += ("\nEvery finish_analysis submission must be the COMPLETE findings object, never a partial correction. "
                         "Use empty arrays where a component has no outgoing connections or there are no blockers or limitations. "
                         "Submit runtimes as name/version entries and input_requirements as variable/requirement entries. "
                         "Put each setting under its one owning dependency. Component-level input_requirements are only settings with no service. "
                         "Never repeat a setting name. Never emit a dependency field inside a requirement; the platform derives it from that nesting. "
                         "For a dependency in the simulator set, use provisioning emulated and omit provided_by. "
                         "For a service outside that set, omit provided_by as well; the platform decides team or platform. "
                         "Use null for absent optional requirement metadata. Keep evidence lists within their declared limits.")
    if reviewing is not None:
        instructions += ("\nThis is a TARGETED REASSESSMENT, not a fresh project analysis. Existing findings are supplied. "
                         "Read only evidence needed for unresolved dependencies or input bindings in review_components. "
                         "Update those components' capability assessments and required settings; preserve established facts. "
                         "Return exactly the requested components with their existing IDs, repositories and directories. "
                         "Other components and repository dispositions are retained by the platform. "
                         "Return the overall summary, remaining blockers and limitations, retaining unrelated unresolved concerns. "
                         "Remove an old concern only when the new evidence resolves it; unknown compatibility must stay unknown. "
                         "Changing an unknown dependency to local/emulated/mocked/external requires applicable documentation citations. "
                         "Existing validated documentation citations may be retained without fetching them again. "
                         "Do not generate a setup plan or request secret values during this reassessment.")
    definitions = analysis_tools(repositories, component_ids=component_ids, documentation_hosts=documentation_hosts)
    if planning is not None:
        definitions = [tool for tool in definitions if tool["function"]["name"] in _PLANNING_TOOLS]
        definitions.append({"type": "function", "function": {"name": final_name,
                            "description": "Submit the complete structured plan. Named maps use key/value entries; no secret values.",
                            "parameters": _strict_schema(plan_transport_schema(
                                component_ids=[component["component_id"] for component in planning["components"]])), "strict": True}})
    from platform.facts.pack import build_fact_pack
    from platform.stages.analysis.instructions import FACT_PACK_RULE
    # The local source scan can take minutes on a large upload; keep the project record alive so it is not marked interrupted.
    with OperationHeartbeat(progress, "Scanning source files for settings and entry points. This can take a few minutes on large uploads.", 20.0):
        initial = tools.initial_context(preload=planning is None and reviewing is None)
        fact_pack = build_fact_pack(repositories)
    initial_message = {
        **initial,
        "fact_pack": fact_pack,
        "request": ("Reassess only the unresolved components." if reviewing is not None else
                "Generate the setup plan." if planning is not None else
                "Analyze these related repositories and identify the environment setup and missing inputs. No application testing. " + FACT_PACK_RULE),
        "findings": _analysis_payload(reviewing) if reviewing is not None else planning,
        "review_components": sorted(component_ids) if component_ids else [],
    }
    messages = [{"role": "system", "content": instructions}, {"role": "user", "content": _json_text(initial_message)}]
    used_tokens = 0
    correction_base = None
    correction_components = None
    correction_started = None
    unstructured_responses = 0
    invalid_finalizations = 0
    last_validation_error = None
    last_source_error = None
    checkpoint_error = None
    checkpoint_error_count = 0
    rejected_results = set()
    source_calls = 0
    source_errors = 0
    checkpoints = 0
    checkpoint_refusals = 0
    source_bytes = len(_json_text(initial["preloaded_sources"]).encode())
    completed_source_requests = set()
    repeated_requests: dict[tuple, int] = {}
    output_limit = getattr(settings, "max_completion_tokens", None)
    request_options = {"max_completion_tokens": output_limit} if output_limit is not None else {}
    with settings.client() as client:
        for iteration in range(settings.max_calls):
            if tools.cancelled.is_set() or time.monotonic() >= tools.deadline:
                raise RunnerError("The analysis was cancelled or exceeded its time budget.")
            context_limit = getattr(settings, "context_limit_bytes", None)
            if context_limit is not None and len(json.dumps(messages).encode()) > context_limit:
                raise RunnerError("The model context budget was reached. Narrow the source selection and retry.")
            request_progress = (f"{'Generating setup' if planning is not None else 'Analyzing repositories'}: model request {iteration + 1}/{settings.max_calls}; "
                                f"{len(initial['preloaded_sources'])} files preloaded; {source_calls} source calls; "
                                f"{source_errors} source errors; {invalid_finalizations} result corrections; "
                                f"{checkpoints} checkpoints; {len(_json_text(messages).encode())} context bytes; "
                                f"{used_tokens} reported tokens so far.")
            if last_validation_error:
                request_progress += " Last result rejection: " + last_validation_error
            if last_source_error:
                request_progress += " Last tool failure: " + last_source_error
            if progress:
                progress(request_progress)
            retry_progress = (lambda message: progress(request_progress + " " + message)) if progress else None
            checkpoint_required = source_bytes >= max(getattr(settings, "checkpoint_bytes", None) or 0, _CHECKPOINT_SOURCE_BYTES)
            finalization_required = planning is None and settings.max_calls >= 12 and settings.max_calls - iteration <= 4
            # Once a batch of raw source is in context the model must either compact it into a
            # checkpoint or submit findings; further reads are refused until it does.
            offered = ([tool for tool in definitions if tool["function"]["name"] == final_name]
                       if finalization_required else
                       [tool for tool in definitions if tool["function"]["name"] in {"save_setup_progress", final_name}]
                       if checkpoint_required else definitions)
            response = _request_completion(client, tools, retry_progress, status=request_progress, model=settings.model, messages=messages,
                tools=offered, tool_choice="required", parallel_tool_calls=False, **request_options)
            if response.usage:
                used_tokens += response.usage.total_tokens
                if settings.token_limit is not None and used_tokens > settings.token_limit:
                    raise RunnerError("The analysis exceeded its model-token budget; narrow the source selection.")
            if not response.choices:
                raise RunnerError("The model service returned no response choices. Retry analysis or check the model service.")
            choice = response.choices[0]
            message = choice.message
            finish_reason = getattr(choice, "finish_reason", None)
            if finish_reason == "content_filter" or getattr(message, "refusal", None):
                raise RunnerError("The model service declined this analysis. No findings were accepted.")
            if finish_reason == "length":
                raise RunnerError("The model response reached its output limit before completing structured findings. Narrow the source selection and retry.")
            calls = message.tool_calls or []
            if not calls:
                unstructured_responses += 1
                if unstructured_responses > 2:
                    raise RunnerError("The model repeatedly returned no tool calls despite the required-tool setting. Analysis stopped without validated findings.")
                messages.append({"role": "user", "content":
                    f"Continue using the available source tools, or call {final_name} with the structured result. "
                    "Plain text does not complete this task. Report unresolved requirements as blockers in the structured result."})
                continue
            messages.append(message.model_dump(exclude_none=True))
            if checkpoint_required and not any(call.function.name in {"save_setup_progress", final_name} for call in calls):
                checkpoint_refusals += 1
                if checkpoint_refusals >= 3:
                    raise RunnerError("The model kept reading sources instead of saving the required setup checkpoint or submitting findings. "
                                      "Analysis stopped before exhausting the step budget; no findings were accepted.")
            else:
                checkpoint_refusals = 0
            if len(calls) > 8:
                for call in calls:
                    messages.append({"role": "tool", "tool_call_id": call.id, "content": json.dumps({
                        "error": "No tools from this response were executed. Retry with at most 8 tools in one response."})})
                continue
            batch_bytes = 0
            repeated_this_turn: set[tuple] = set()
            logging.info("Model step %d: %s", iteration + 1, ", ".join(
                f"{call.function.name}({_sanitize(call.function.arguments or '')[:120]})" for call in calls))
            for call in calls:
                arguments = None
                try:
                    arguments = strict_json(call.function.arguments)
                    if finalization_required and call.function.name != final_name:
                        raise RunnerError(f"The remaining analysis steps are reserved for {final_name} and corrections. Submit findings now; report unresolved facts as blockers or limitations.")
                    if call.function.name == "save_setup_progress":
                        if len(calls) != 1:
                            raise RunnerError("Call save_setup_progress alone, without other tools in the response.")
                        checkpoint = _checkpoint(arguments, tools)
                        base = {**initial_message, "preloaded_sources": [],
                                "setup_batches": {"next_offset": tools.setup_cursor if tools.setup_cursor < len(tools.setup_sources) else None,
                                                  "total_files": len(tools.setup_sources)}}
                        messages[:] = [messages[0], {"role": "user", "content": _json_text(base)}, messages[-1],
                                       {"role": "tool", "tool_call_id": call.id, "content": _json_text({"checkpoint": checkpoint,
                                        "status": "Working notes saved, not validated findings. Older raw source was released from context, "
                                                  "but every line you have already read (before or after any checkpoint) remains valid evidence "
                                                  f"for {final_name} and later checkpoints; cite it by path and line without re-reading. "
                                                  "Re-read only to establish a fact you do not have yet. Do not repeat searches or reads "
                                                  "whose results are already recorded in these notes. "
                                                  f"Call {final_name} as soon as the setup facts and repository coverage are supported. "
                                                  f"{settings.max_calls - iteration - 1} model requests remain in this pass."})}]
                        completed_source_requests.clear()
                        repeated_requests.clear()
                        source_bytes = 0
                        checkpoints += 1
                        checkpoint_error = None
                        checkpoint_error_count = 0
                        continue
                    if call.function.name == final_name:
                        if planning is not None:
                            from platform.project_plan import plan_arguments, validate_plan
                            result = validate_plan(plan_arguments(arguments), planning, repositories)
                        else:
                            findings = _findings_arguments(arguments)
                            if planning is None and reviewing is None:
                                missing = _unread_snapshots(tools, repositories)
                                if missing:
                                    raise RunnerError("Read every supplied ZIP and repository before submitting findings. "
                                                      "These snapshots have not been read yet: " + ", ".join(missing) + ".")
                            tools.validate_documentation(findings)
                            if correction_base is not None:
                                findings = _merge_reassessment(correction_base, findings, correction_components)
                            elif reviewing is not None:
                                findings = _merge_reassessment(reviewing, findings, component_ids)
                            result = validate_analysis(findings, repositories, environment_cache=tools.evidence.environment_cache)
                            tools.evidence.verify_findings(result)
                            result["model_usage"] = {"model": settings.model, "total_tokens": used_tokens,
                                                     "steps": iteration + 1, "preloaded_files": len(initial["preloaded_sources"]),
                                                     "source_calls": source_calls, "source_errors": source_errors,
                                                     "result_corrections": invalid_finalizations, "checkpoints": checkpoints,
                                                     "last_result_rejection": last_validation_error}
                        return result
                    source_calls += 1
                    if checkpoint_required:
                        raise RunnerError("Save a compact setup checkpoint before reading another source batch, or submit complete final findings.")
                    identity = (call.function.name, json.dumps(arguments, sort_keys=True))
                    if identity in completed_source_requests:
                        if identity not in repeated_this_turn:
                            repeated_this_turn.add(identity)
                            repeated_requests[identity] = repeated_requests.get(identity, 0) + 1
                        if repeated_requests[identity] >= 3:
                            raise _NoProgress("The model repeated the same already-answered source request three times. "
                                              "Analysis stopped as a no-progress loop; no findings were accepted.")
                        output = {"already_returned": True, "message": "This identical source request already succeeded. "
                                  "Use its earlier result in this conversation or request a different file/range."}
                    else:
                        previous_cursor = tools.setup_cursor
                        previous_delivered = tools.delivered.copy()
                        previous_documents = tools.document_lines.copy()
                        output = tools.call(call.function.name, arguments)
                        size = len(_json_text(output).encode())
                        if batch_bytes + size > _SOURCE_BATCH_BYTES:
                            tools.setup_cursor = previous_cursor
                            tools.delivered = previous_delivered
                            tools.document_lines = previous_documents
                            output = {"deferred": True, "message": "This response's source batch is full. Retry this tool request in the next response."}
                        else:
                            batch_bytes += size
                            source_bytes += size
                            completed_source_requests.add(identity)
                except (RunnerError, TypeError, KeyError) as error:
                    if isinstance(error, _NoProgress):
                        raise
                    output = {"error": str(error) if isinstance(error, RunnerError) else "Invalid source-tool arguments."}
                    logging.info("Model step %d: %s rejected: %s", iteration + 1, call.function.name, _sanitize(output["error"])[:300])
                    if call.function.name == final_name:
                        invalid_finalizations += 1
                        if not isinstance(error, RunnerError):
                            output["error"] = f"Result validation failed ({type(error).__name__}); correct the result's field types and required fields."
                        last_validation_error = _sanitize(output["error"])[:4000]
                        proposal = json.dumps(arguments, sort_keys=True, ensure_ascii=False) if arguments is not None else call.function.arguments
                        fingerprint = (hashlib.sha256(proposal.encode()).hexdigest(), last_validation_error)
                        if progress:
                            progress(f"{request_progress.split(' Last result rejection:', 1)[0]} "
                                     f"Result rejection {invalid_finalizations}: {last_validation_error}")
                        if fingerprint in rejected_results:
                            raise RunnerError("The model resubmitted an unchanged result that already failed the same validation. "
                                              "Stopped this no-progress loop without accepting invalid findings. "
                                              "Last validation failure: " + last_validation_error) from None
                        rejected_results.add(fingerprint)
                        if planning is not None:
                            output["correction"] = ("Submit the complete setup plan again. Install the third-party packages the staying program imports, including packages imported by uploaded modules the start file reaches. "
                                                    "When the error names a downloaded resource, download that name and set only the environment variables the error names. "
                                                    "Start the program that stays running. A script that runs and exits is not the application start. "
                                                    "Publish a port only when that program listens, using the port written in the source or on the command. "
                                                    "Use a manifest path only when that file is in the upload. "
                                                    "For an environment setting, copy environment_variable exactly from the setting name, including hyphens. "
                                                    "Read a source file only when this error names one. Do not analyze the project again, and do not resubmit the same plan.")
                        else:
                            if "Application repository coverage" in last_validation_error:
                                output["correction"] = ("That snapshot is marked application but has no component. "
                                                        "If that upload runs, add a component whose repository_id is that snapshot. "
                                                        "If it does not run, set role supporting and name the component that uses it.")
                            else:
                                output["correction"] = ("Fix the specific validation failure in the complete result, not only its wording. "
                                                        "Copy each component's repository_id and directory exactly as given. Do not move a component to another upload or folder. "
                                                        "Change only the fields named by the validation error. A function parameter is not a setup input. "
                                                        "Read the relevant source if evidence is missing. Do not resubmit an unchanged rejected result.")
                        if isinstance(error, ReviewError) and planning is None and error.findings is not None and error.component_ids:
                            if correction_started is None:
                                correction_started = invalid_finalizations
                            correction_base = _analysis_payload(error.findings)
                            correction_components = error.component_ids
                            definitions[-1] = {"type": "function", "function": {"name": final_name,
                                "description": "Correct only the requested components; the platform retains and revalidates all others.",
                                "parameters": _findings_schema(repositories, component_ids=correction_components), "strict": True}}
                            instructions_for_correction = ("\nCORRECTION MODE: finish_analysis must contain only review_components, "
                                "each once with the same ID, repository and directory. Copy repository_id and directory unchanged. "
                                "The directory named in a validation error is the directory to keep, not a folder to change. "
                                "Correct the fields named by the validation error, including entrypoints and settings. "
                                "Other components and repository dispositions are retained by the platform. "
                                "Extra components in the result are ignored. "
                                "Leave a dependency unknown when you cannot cite a passage returned by read_compatibility_document. "
                                "Return the overall summary, remaining blockers and limitations. Do not repeat unaffected components.")
                            messages[0] = {"role": "system", "content": instructions + instructions_for_correction}
                            initial_message.update(request="Correct only the components identified by local source verification.",
                                review_components=sorted(correction_components),
                                findings={**correction_base, "components": [component for component in correction_base["components"]
                                          if component["component_id"] in correction_components]})
                            initial_message["findings"].pop("repository_dispositions", None)
                            messages[1] = {"role": "user", "content": _json_text(initial_message)}
                            output["correction"] = ("Use the updated finish_analysis schema: return only review_components with "
                                                    "the fields named by the validation error corrected. Copy repository_id and directory unchanged. "
                                                    "Other components are retained automatically. Do not resubmit an unchanged rejected result.")
                        invalid_limit = getattr(settings, "max_invalid_finalizations", None)
                        if planning is None and invalid_limit is None and correction_started is not None:
                            # The default budget has no fixed cutoff for schema rejections; a component
                            # correction against the files gets one round.
                            invalid_limit = correction_started + 1
                        if invalid_limit is not None and invalid_finalizations >= invalid_limit:
                            if planning is None and getattr(settings, "max_invalid_finalizations", None) is None:
                                raise RunnerError("The analysis was corrected once and still contradicted the files. No findings were saved. "
                                                  "Last validation failure: " + last_validation_error) from None
                            raise RunnerError(f"The model returned invalid structured results {invalid_limit} times. "
                                              "The configured invalid-result limit was reached; no validated result was accepted. "
                                              "Last validation failure: " + output["error"]) from None
                    else:
                        source_errors += 1
                        last_source_error = _sanitize(f"{call.function.name}: {output['error']}")[:4000]
                        if call.function.name == "save_setup_progress":
                            if last_source_error == checkpoint_error:
                                checkpoint_error_count += 1
                            else:
                                checkpoint_error = last_source_error
                                checkpoint_error_count = 1
                            if checkpoint_error_count >= 3:
                                raise RunnerError("The model repeatedly failed to save its setup checkpoint. "
                                                  "Analysis stopped without validated findings. Last tool failure: "
                                                  + last_source_error) from None
                messages.append({"role": "tool", "tool_call_id": call.id, "content": _json_text(output)})
            _discard_superseded_drafts(messages, final_name)
    detail = " Last validation failure: " + last_validation_error if last_validation_error else ""
    if last_source_error:
        detail += " Last tool failure: " + last_source_error
    raise RunnerError("The analysis reached its step limit without valid findings." + detail)

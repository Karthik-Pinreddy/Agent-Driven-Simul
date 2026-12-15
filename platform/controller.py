"""Single-host portal operations; workers use the same manual session lifecycle as the CLI."""

import io
import json
import logging
import queue
import re
import secrets
import shutil
import sqlite3
import tempfile
import threading
import time
import uuid
import zipfile
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

from platform.auth import AuthStore
from platform.discovery import source_digest, source_files
from platform.errors import RunnerError
from platform.profile import ProjectProfile
from platform.emulators import assign_emulators, stabilize_questions
from platform.findings_view import findings_view
from platform.mock_policy import apply_mock_policy, external_service_answers
from platform.plan_proof import require_supported_plan
from platform.project_inputs import SECRET_MARKER, SecretBox, empty_inputs, external_required, local_process_messages, protect_input_values, public_inputs, require_start_settings, runtime_answers, runtime_requirements, runtime_version_error, save_input_values, shared_runtime_answer, shared_setting_value, strict_json, team_requirements, unresolved_components, with_runtime_versions
from platform.project_plan import application_directories, bind_profile, combined_source, plan_digest, plan_view, planning_concerns, restates_external_service, already_emulated, names_unassessed_dependency, names_only_a_parameter, validate_plan
from platform.sessions import ACTIVE_STATES, SessionStore, reap_sessions, start_session
from platform.setup_agent import AgentSettings, agent_status, analyze
from platform.setup_policy import validate_setup_policy
from platform.source_versions import apply_source_versions
from platform.sources import DEFAULT_GIT_HOSTS, ProjectStore, SourceStore, read_repository, read_zip_bundle
from platform.storage import approval_digest, approved_source


_IDLE_OPERATION_SECONDS = 360
_AUTO_SCOPE_FILE_LIMIT = 240
_AUTO_SCOPE_BYTE_LIMIT = 4 * 1024 * 1024
_AUTO_SCOPE_RETRY_LIMIT = 2
_SCOPE_LIMIT_MESSAGE = "narrow the source selection and retry"


class _ProjectRevision:
    """Serialize project writes, including progress from the model heartbeat thread."""

    def __init__(self, store, user: str, project: dict):
        self._store = store
        self._user = user
        self.project = project
        self._lock = threading.Lock()

    def update(self, changes: dict) -> dict:
        with self._lock:
            self.project = self._store.update(self.project["project_id"], self._user, self.project["revision"], changes)
            return self.project

    def progress(self, message: str) -> None:
        self.update({"progress": message})


class Controller:
    def __init__(self, root: Path, *, workers: int = 4, memory_mb: int = 4096, cpus: float = 4,
                 git_hosts: tuple[str, ...] = DEFAULT_GIT_HOSTS):
        if not 1 <= workers <= 16 or memory_mb < 64 or not 0 < cpus <= 128:
            raise RunnerError("Use 1-16 workers and positive bounded CPU/memory budgets.")
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.database = self.root / "state.sqlite3"
        self.auth = AuthStore(self.database)
        self.sources = SourceStore(self.root / "sources", self.database)
        self.projects = ProjectStore(self.sources)
        self.input_secrets = SecretBox(self.root)
        self.agent_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="setup-agent")
        self.agent_slots = threading.BoundedSemaphore(2)
        self.sessions = SessionStore(self.database, max_sessions=workers, memory_mb=memory_mb, cpus=cpus)
        self.git_hosts = git_hosts
        self.executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="sandbox-session")
        self.futures: dict[str, Future] = {}
        self.live_secrets: dict[str, list[str]] = {}
        self.lock = threading.Lock()
        self.submissions = threading.BoundedSemaphore(workers)
        self.evidence_lock = threading.Lock()
        self.shutdown = threading.Event()
        self.janitor_error: str | None = None
        self.janitor = threading.Thread(target=self._reap, name="sandbox-janitor", daemon=True)
        self.janitor.start()

    def _reap(self) -> None:
        while not self.shutdown.is_set():
            try:
                reap_sessions(self.sessions)
                self.janitor_error = None
            except (RunnerError, OSError, sqlite3.Error) as exc:
                self.janitor_error = f"{type(exc).__name__}: {exc}"
                logging.error("Sandbox recovery pass failed: %s", self.janitor_error)
            self.shutdown.wait(10)

    def close(self) -> None:
        self.shutdown.set()
        self.janitor.join(timeout=120)
        self.agent_executor.shutdown(wait=True, cancel_futures=True)
        with self.lock:
            sessions = list(self.futures)
        for session_id in sessions:
            if self.sessions.status(session_id)[0]["state"] in ACTIVE_STATES:
                self.sessions.request_stop(session_id)
        self.executor.shutdown(wait=True)

    def import_zip(self, user: str, content: bytes, filename: str) -> dict:
        files, provenance = read_zip_bundle(content, filename)
        return self.sources.create(user, files, provenance)

    def import_git(self, user: str, data: dict) -> dict:
        if not isinstance(data, dict) or set(data) - {"url", "ref", "username", "token"}:
            raise RunnerError("Git submission accepts url, ref, username, and a read-only token.")
        files, provenance = read_repository(data.get("url", ""), data.get("ref", ""),
                                           username=data.get("username", ""), token=data.get("token", ""),
                                           allowed_hosts=self.git_hosts)
        return self.sources.create(user, files, provenance)

    def create_project(self, user: str, data: dict) -> dict:
        if set(data) != {"name", "source_ids"}:
            raise RunnerError("A project requires name and source_ids.")
        return self._project_view(self.projects.create(user, data["name"], data["source_ids"]))

    def project(self, user: str, project_id: str) -> dict:
        project = self.projects.get(project_id, user)
        if project.get("analysis") and project["state"] not in {"analyzing", "planning", "provisioning"}:
            revised = json.loads(json.dumps(project["analysis"]))
            files = self._project_files(user, project)
            try:
                apply_source_versions(revised, files)
            except RunnerError:
                pass
            assign_emulators(revised, files)
            apply_mock_policy(revised, project.get("inputs"))
            require_start_settings(revised, files)
            if revised != project["analysis"]:
                carried = self._carry_project_inputs(user, project, revised)
                changes = {"analysis": revised, "plan": None, "inputs": carried}
                if (self._missing_inputs(revised, carried)
                        and project["state"] not in {"environment_prepared", "environment_stopped"}):
                    changes.update(state="needs_inputs", error=None,
                                   progress="Supply the values the start file reads before it exits.")
                project = self.projects.update(project_id, user, project["revision"], changes)
        if project["analysis"] and project["inputs"] and project["state"] not in {"analyzing", "planning", "provisioning"}:
            protected = protect_input_values(project["analysis"], project["inputs"], self.input_secrets, user + ":" + project_id)
            if protected != project["inputs"]:
                project = self.projects.update(project_id, user, project["revision"],
                    {"inputs": protected, "plan": None,
                     "state": "inputs_saved" if project["state"] == "plan_ready" else project["state"]})
        if project["state"] in {"analyzing", "planning"} and time.time() - project.get("updated_at", project["created_at"]) > _IDLE_OPERATION_SECONDS:
            state = "analysis_failed" if project["state"] == "analyzing" else "plan_failed"
            detail = "The model operation stopped reporting progress and was marked interrupted. You can retry it."
            if project.get("progress"):
                detail = project["progress"] + " " + detail
            project = self.projects.update(project_id, user, project["revision"],
                {"state": state, "error": detail, "progress": project.get("progress")})
        return self._project_view(project)

    @staticmethod
    def _project_view(project: dict) -> dict:
        view = json.loads(json.dumps(project))
        view["agent"] = agent_status()
        view["needs_source_review"] = bool(view["analysis"] and unresolved_components(view["analysis"]))
        if view["state"] in {"analyzing", "analysis_failed"}:
            view["inputs"] = None
        elif view["analysis"] is not None:
            inputs = empty_inputs(view["analysis"])
            findings = {item["component_id"]: item for item in view["analysis"]["components"]}
            for component in inputs["components"]:
                requirements = team_requirements(findings[component["component_id"]])
                component["values"] = {name: shared_setting_value(view["analysis"], view["inputs"], component["repository_id"], name, requirements[name])[0]
                                       for name in component["values"]}
            for component in inputs["setup"]["runtime_versions"]:
                constraints = runtime_requirements(findings[component["component_id"]])
                component["versions"] = {name: shared_runtime_answer(view["analysis"], view["inputs"], component["repository_id"], name, constraints[name])
                                         for name in component["versions"]}
            inputs["setup"]["external_services"] = external_service_answers(view["analysis"], view["inputs"])
            view["inputs"] = public_inputs(inputs) if inputs["components"] or inputs["setup"]["runtime_versions"] or inputs["setup"]["external_services"] or view["inputs"] is not None else None
        elif view["inputs"] is not None:
            view["inputs"] = public_inputs(view["inputs"])
        view["plan"] = plan_view(view["plan"])
        view["needs_runtime_inputs"] = bool(view["analysis"] and Controller._missing_runtime_inputs(view["analysis"], view["inputs"]))
        if view["analysis"] is not None:
            view["analysis"].pop("_resolution_plan", None)
            view["findings"] = findings_view(view["analysis"])
            local_review_needed = False
            configured = {(item["repository_id"], item["component_id"]): item["values"]
                          for item in (view["inputs"] or {"components": []})["components"]}
            for component in view["analysis"]["components"]:
                values = configured.get((component["repository_id"], component["component_id"]), {})
                requested = team_requirements(component)
                unassessed = {item["name"] for item in component.get("dependencies", [])
                              if item["provisioning"] == "external" and not external_required(item)}
                for variable, requirement in component["input_requirements"].items():
                    if requirement["required"] and requirement.get("dependency") in unassessed:
                        local_review_needed = True
                    if values.get(variable) == SECRET_MARKER:
                        requirement["sensitive"] = True
                    if requirement.get("provided_by") == "platform":
                        if view["state"] == "environment_prepared":
                            requirement["status"] = "platform_supplied"
                    elif variable not in requested:
                        requirement["status"] = "not_requested" if not requirement["required"] else "setup_review_required"
                    else:
                        requirement["status"] = "supplied_unverified" if values.get(variable) is not None else "missing"
            if local_review_needed and view["state"] == "blocked":
                view["progress"] = "Some dependencies need a local capability assessment. Use Resolve simulator setup to reassess only unresolved requirements."
        else:
            view["findings"] = None
        return view

    def _project_files(self, user: str, project: dict) -> dict[str, dict[str, bytes]]:
        repositories = {}
        for repository in project["repositories"]:
            directory, metadata = self.sources.get(repository["source_id"], user, verify=False)
            files = source_files(directory)
            if metadata["source_digest"] != repository["source_digest"] or source_digest(files) != repository["source_digest"]:
                raise RunnerError("A project source changed. Import the source again before analysis or setup.")
            repositories[repository["repository_id"]] = files
        return repositories

    @staticmethod
    def _scope_retryable(error: RunnerError) -> bool:
        return _SCOPE_LIMIT_MESSAGE in str(error).casefold()

    @staticmethod
    def _focused_repositories(repositories: dict[str, dict[str, bytes]], *,
                              file_limit: int, byte_limit: int) -> tuple[dict[str, dict[str, bytes]], bool]:
        from platform.agent.settings import _source_priority

        focused = {}
        reduced = False
        for repository_id, files in repositories.items():
            ordered = sorted(files, key=lambda path: (_source_priority(path), path.count("/"), path))
            selected = {}
            total = 0
            for path in ordered:
                content = files[path]
                if selected and (len(selected) >= file_limit or total + len(content) > byte_limit):
                    reduced = True
                    continue
                selected[path] = content
                total += len(content)
            if not selected and ordered:
                selected[ordered[0]] = files[ordered[0]]
            if len(selected) != len(files):
                reduced = True
            focused[repository_id] = selected
        return focused, reduced

    def _analyze_with_fallback(self, repositories: dict[str, dict[str, bytes]], settings: AgentSettings, progress) -> dict:
        try:
            return analyze(repositories, self.shutdown, progress, settings)
        except RunnerError as first:
            if not self._scope_retryable(first):
                raise
            last_error = first
            for attempt in range(_AUTO_SCOPE_RETRY_LIMIT):
                divisor = 2 ** attempt
                focused, reduced = self._focused_repositories(
                    repositories,
                    file_limit=max(24, _AUTO_SCOPE_FILE_LIMIT // divisor),
                    byte_limit=max(512 * 1024, _AUTO_SCOPE_BYTE_LIMIT // divisor),
                )
                if not reduced:
                    break
                if progress:
                    progress(
                        f"Model output/context limit reached. Retrying with a focused pass over setup-critical files "
                        f"(attempt {attempt + 1}/{_AUTO_SCOPE_RETRY_LIMIT})."
                    )
                try:
                    result = analyze(focused, self.shutdown, progress, settings)
                except RunnerError as retry_error:
                    last_error = retry_error
                    if not self._scope_retryable(retry_error):
                        raise
                    continue
                result.setdefault("limitations", []).append(
                    "Automatic focused-analysis fallback was used after a model output/context limit. "
                    "The result prioritizes setup-critical files; rerun on a narrower user-selected scope for deeper coverage."
                )
                return result
            raise last_error

    def analyze_project(self, user: str, project_id: str, data: dict) -> dict:
        if set(data) != {"revision"}:
            raise RunnerError("Analysis requires the current project revision.")
        project = self.projects.get(project_id, user)
        current = {item["repository_id"]: item["source_digest"] for item in project["repositories"]}
        saved = (project.get("analysis") or {}).get("source_revisions")
        if saved == current and project["state"] not in {"imported", "analyzing", "planning", "provisioning", "analysis_failed"}:
            return self._project_view(project)
        if project["state"] in {"analyzing", "planning", "provisioning"}:
            raise RunnerError("This project already has an operation in progress.")
        settings = AgentSettings.load()
        if not self.agent_slots.acquire(blocking=False):
            raise RunnerError("The analysis workers are busy. Retry when an active analysis finishes.")
        try:
            updated = self.projects.update(project_id, user, data["revision"],
                {"state": "analyzing", "plan": None, "error": None, "progress": "Reading owned source snapshots."})
            future = self.agent_executor.submit(self._analyze_project, user, updated, settings)
            future.add_done_callback(lambda completed: self.agent_slots.release())
        except Exception:
            self.agent_slots.release()
            raise
        return self._project_view(updated)

    def _analyze_project(self, user: str, project: dict, settings: AgentSettings) -> None:
        identity = project["project_id"]
        revision = _ProjectRevision(self.projects, user, project)
        result = None

        try:
            repositories = self._project_files(user, project)
            result = self._analyze_with_fallback(repositories, settings, revision.progress)
            apply_source_versions(result, repositories)
            stabilize_questions(result, repositories)
            apply_mock_policy(result, project.get("inputs"))
            result.update(analysis_id=uuid.uuid4().hex, project_id=identity,
                          source_revisions={item["repository_id"]: item["source_digest"] for item in project["repositories"]})
            if result["blockers"]:
                values = self._carry_project_inputs(user, project, result)
                revision.update(
                    {"analysis": result, "inputs": values, "state": "blocked", "error": None,
                     "progress": "Required team inputs are available; environment setup still has blockers."
                                 if values["components"] or values["setup"]["runtime_versions"] else "Environment setup is blocked. Review the findings."})
                return
            values = self._carry_project_inputs(user, project, result)
            missing = self._missing_inputs(result, values)
            state = "needs_inputs" if missing else "analyzed"
            revision.update(
                {"analysis": result, "inputs": values, "state": state, "error": None,
                 "progress": "Source analysis complete. Supply the required team inputs before generating setup."
                             if missing else "Source analysis complete. No required team inputs; generate the setup plan when ready."})
        except Exception as error:
            detail = str(error) if isinstance(error, RunnerError) else "Analysis failed unexpectedly. No new findings were saved."
            logging.exception("Analysis failed for project %s", identity)
            try:
                changes = {"state": "analysis_failed", "error": detail, "progress": revision.project.get("progress")}
                if result is not None:
                    result.pop("_resolution_plan", None)
                    result["blockers"].append(detail)
                    values = self._carry_project_inputs(user, project, result)
                    changes.update(analysis=result, inputs=values, state="blocked")
                revision.update(changes)
            except RunnerError:
                logging.warning("Could not record an analysis failure for project %s", identity)

    def _resolve_setup(self, analysis: dict, repositories: dict, progress, settings: AgentSettings,
                       *, stored_inputs: dict | None = None) -> dict:
        progress("Resolving simulator setup tasks, dependencies and configuration.")
        analysis.setdefault("setup_concerns", list(analysis["blockers"]))
        findings = with_runtime_versions(analysis, stored_inputs)
        findings.pop("_resolution_plan", None)
        findings["setup_concerns"] = planning_concerns(findings, repositories)
        failure = analysis.pop("provisioning_failure", None)
        findings.pop("provisioning_failure", None)
        if failure:
            # The previous approved plan failed while running. The planner must address the retained log, not repeat the plan.
            lines = [f"Environment creation failed with the previous plan: {failure.get('detail', '')}"]
            for item in failure.get("logs") or []:
                lines.append(f"[{item.get('log')}] {item.get('tail', '')}")
            findings["setup_concerns"].append("\n".join(lines)[:6000])
            findings["previous_failure"] = failure
        source_blockers = list(analysis["blockers"]) if analysis.get("setup_blocker_details") else []
        from platform.service_resources import service_resources
        emulated = service_resources(analysis, repositories)
        findings["blockers"] = [item for item in source_blockers
                                if not restates_external_service(item, analysis) and not already_emulated(item, analysis, emulated)
                                and not names_unassessed_dependency(item, analysis)
                                and not names_only_a_parameter(item, analysis, repositories)]
        values = {(item["repository_id"], item["component_id"]): item["values"]
                  for item in (stored_inputs or {"components": []})["components"]}
        findings["input_availability"] = []
        for component in findings["components"]:
            saved = values.get((component["repository_id"], component["component_id"]), {})
            for variable, requirement in team_requirements(component).items():
                supplied = saved.get(variable) is not None
                requirement["status"] = "supplied_unverified" if supplied else "missing"
                findings["input_availability"].append({"repository_id": component["repository_id"],
                    "component_id": component["component_id"], "variable": variable,
                    "supplied": supplied, "authenticated": False})
        findings["platform_capabilities"] = {"runtime_network": {"mode": "internet"},
            "application_directories": application_directories(analysis),
            "runner": "Linux Podman with reviewed public images and non-root setup commands",
            "secret_injection": "Runtime only; unavailable during dependency preparation",
            "application_testing": False}
        plan = validate_plan(analyze(repositories, self.shutdown, progress, settings, planning=findings), findings, repositories)
        if plan["blockers"]:
            return plan
        if findings["setup_concerns"]:
            analysis["resolved_blockers"] = [{"blocker": findings["setup_concerns"][item["blocker_index"]], **item}
                                             for item in sorted(plan["blocker_resolutions"], key=lambda item: item["blocker_index"])]
        analysis["blockers"] = []
        analysis.pop("setup_blocker_details", None)
        analysis["_resolution_plan"] = plan
        analysis["resolution"] = {"dependency_bindings": plan["dependency_bindings"], "platform_bindings": plan["platform_bindings"]}
        resolved = {(item["repository_id"], item["component_id"], item["variable"]) for item in plan["platform_bindings"]}
        for component in analysis["components"]:
            for variable, requirement in component["input_requirements"].items():
                if (component["repository_id"], component["component_id"], variable) in resolved:
                    requirement["status"] = "platform_planned"
        return plan

    def _carry_project_inputs(self, user: str, project: dict, analysis: dict) -> dict:
        result = empty_inputs(analysis)
        previous_analysis = project.get("analysis")
        previous_values = project.get("inputs")
        if previous_values:
            result["setup"]["external_services"] = external_service_answers(analysis, previous_values)
        if not previous_analysis or not previous_values:
            return result
        requirements = {(item["repository_id"], item["component_id"]): item["input_requirements"]
                        for item in previous_analysis["components"]}
        values = {(item["repository_id"], item["component_id"]): item["values"] for item in previous_values["components"]}
        current_requirements = {(item["repository_id"], item["component_id"]): item["input_requirements"]
                                for item in analysis["components"]}
        previous_versions = runtime_answers(previous_values)
        runtime_constraints = {(item["repository_id"], item["component_id"]): runtime_requirements(item)
                               for item in analysis["components"]}
        for component in result["setup"]["runtime_versions"]:
            identity = (component["repository_id"], component["component_id"])
            for name in component["versions"]:
                version = previous_versions.get(identity, {}).get(name)
                if runtime_version_error(version, runtime_constraints[identity][name]) is None:
                    component["versions"][name] = version
        fields = ("type", "required", "sensitive", "binding", "format", "minimum", "maximum", "enum", "evidence", "provided_by", "dependency", "environment_override")
        for component in result["components"]:
            identity = (component["repository_id"], component["component_id"])
            for variable in component["values"]:
                old_requirement = requirements.get(identity, {}).get(variable)
                new_requirement = current_requirements[identity][variable]
                if old_requirement is None or any(old_requirement.get(key) != new_requirement.get(key) for key in fields):
                    continue
                stored = values.get(identity, {}).get(variable)
                if isinstance(stored, dict) and set(stored) == {"ciphertext"}:
                    old_scope = ":".join((user, project["project_id"], previous_analysis["analysis_id"], *identity, variable))
                    new_scope = ":".join((user, project["project_id"], analysis["analysis_id"], *identity, variable))
                    component["values"][variable] = self.input_secrets.seal(new_scope, self.input_secrets.open(old_scope, stored))
                else:
                    component["values"][variable] = stored
        return result

    @staticmethod
    def _missing_runtime_inputs(analysis: dict, inputs: dict | None) -> bool:
        return any(runtime_version_error(shared_runtime_answer(analysis, inputs, component["repository_id"], name, constraint), constraint)
                   is not None for component in analysis["components"] for name, constraint in runtime_requirements(component).items())

    @staticmethod
    def _missing_inputs(analysis: dict, inputs: dict) -> bool:
        from platform.mock_policy import missing_upstreams
        return (Controller._missing_runtime_inputs(analysis, inputs)
            or bool(missing_upstreams(analysis, inputs))
            or any(shared_setting_value(analysis, inputs, component["repository_id"], variable, requirement)[0] is None
                   for component in analysis["components"] for variable, requirement in team_requirements(component).items()))

    def submit_project_inputs(self, user: str, project_id: str, data: dict) -> dict:
        if set(data) != {"revision", "inputs_json"} or not isinstance(data["inputs_json"], str):
            raise RunnerError("Submit the current revision and inputs_json text.")
        project = self.projects.get(project_id, user)
        if project["analysis"] is None or project["state"] in {"analyzing", "planning", "provisioning"}:
            raise RunnerError("Wait for a completed analysis before supplying inputs.")
        submitted = strict_json(data["inputs_json"])
        analysis = json.loads(json.dumps(project["analysis"]))
        # Apply the chosen mock/real modes first: they decide which settings the team is asked for.
        setup = submitted.get("setup") if isinstance(submitted, dict) and isinstance(submitted.get("setup"), dict) else {}
        chosen = {"setup": {"external_services": setup.get("external_services")}} if setup.get("external_services") is not None else project["inputs"]
        modes_changed = apply_mock_policy(analysis, chosen)
        if modes_changed:
            # A mode switch changes the question list. Keep compatible saved answers and let the team fill new fields next.
            from platform.mock_policy import validate_external_services
            modes = validate_external_services(analysis, setup.get("external_services"))
            values = self._carry_project_inputs(user, project, analysis)
            values["setup"]["external_services"] = modes
        else:
            values = save_input_values(analysis, submitted, project["inputs"], self.input_secrets, user + ":" + project_id)
        if runtime_answers(values) != runtime_answers(project["inputs"]) or modes_changed:
            analysis.pop("_resolution_plan", None)
            analysis.pop("resolution", None)
        state = "blocked" if analysis["blockers"] else "inputs_saved"
        if state != "blocked" and self._missing_inputs(analysis, values):
            state = "needs_inputs"
        progress = ("Required inputs saved; setup blockers still need resolution. Credentials have not been authenticated." if state == "blocked"
                    else "External service modes saved. Supply the values the real services need, then submit again." if state == "needs_inputs"
                    else "Input format accepted. External credentials have not been authenticated.")
        return self._project_view(self.projects.update(project_id, user, data["revision"],
            {"analysis": analysis, "inputs": values, "plan": None, "state": state, "error": None, "progress": progress}))

    def generate_project_plan(self, user: str, project_id: str, data: dict) -> dict:
        if set(data) - {"revision", "revise_from_failure"} or "revision" not in data:
            raise RunnerError("Plan generation requires the current project revision.")
        revise = bool(data.get("revise_from_failure"))
        project = self.projects.get(project_id, user)
        if project["state"] not in {"analyzed", "inputs_saved", "plan_ready", "setup_failed", "plan_failed", "environment_prepared", "blocked"}:
            raise RunnerError("Complete analysis and required inputs before generating a plan.")
        if revise and project["state"] != "setup_failed":
            raise RunnerError("A failure-driven revision needs a failed environment creation to learn from.")
        if not project["analysis"]:
            raise RunnerError("Complete source analysis before generating an environment plan.")
        stored = project["inputs"] or empty_inputs(project["analysis"])
        if self._missing_inputs(project["analysis"], stored):
            raise RunnerError("Submit the required version, endpoint, or key before generating a setup plan.")
        needs_review = bool(unresolved_components(project["analysis"]))
        values = stored if needs_review else save_input_values(project["analysis"], public_inputs(stored), project["inputs"],
                                                               self.input_secrets, user + ":" + project_id)
        needs_resolution = bool(needs_review or project["analysis"]["blockers"] or revise or not project["analysis"].get("_resolution_plan"))
        settings = AgentSettings.load() if needs_resolution else None
        failure = self._failure_context(user, project) if revise else None
        if not self.agent_slots.acquire(blocking=False):
            raise RunnerError("The model workers are busy. Retry when an active operation finishes.")
        try:
            updated = self.projects.update(project_id, user, data["revision"],
                {"state": "planning", "inputs": values, "plan": None, "error": None,
                 "progress": "Asking the setup agent to revise the plan from the retained failure log. You will review the new plan before anything runs."
                             if revise else
                             "Resolving simulator setup from existing findings; saved inputs are retained."
                             if needs_resolution else "Generating the project-specific setup."})
            future = self.agent_executor.submit(self._generate_project_plan, user, updated, settings, failure)
            future.add_done_callback(lambda completed: self.agent_slots.release())
        except Exception:
            self.agent_slots.release()
            raise
        return self._project_view(updated)

    def _failure_context(self, user: str, project: dict) -> dict:
        """The retained failure detail and bounded, redacted log tails of the last session for this project."""
        detail = str(project.get("error") or "Environment creation failed.")
        sessions = [item for item in self.list_sessions(user)
                    if (item.get("provenance") or {}).get("project_id") == project["project_id"] or item.get("source_id") == project["project_id"]]
        excerpts = []
        if sessions:
            latest = max(sessions, key=lambda item: item.get("created_at") or 0)
            record = Path(latest.get("record") or "")
            if record.is_dir():
                for path in sorted(record.glob("*.log"))[-4:]:
                    text = path.read_text(encoding="utf-8", errors="replace")
                    excerpts.append({"log": path.name, "tail": text[-1500:]})
        return {"detail": detail[:2000], "logs": excerpts}

    def delete_environment(self, user: str, project_id: str) -> dict:
        project = self.projects.get(project_id, user)
        if project["state"] in {"analyzing", "planning", "provisioning", "environment_prepared"}:
            raise RunnerError("Stop the environment before deleting it.")
        for session in self.list_sessions(user):
            linked = session.get("source_id") == project_id or (session.get("provenance") or {}).get("project_id") == project_id
            if linked:
                self._remove_finished_session(user, session)
        self.projects.remove(project_id, user)
        return {"deleted": project_id}

    def delete_stopped_session(self, user: str, session_id: str) -> dict:
        session = self._remove_finished_session(user, self.sessions.owned(session_id, user))
        project_id = (session.get("provenance") or {}).get("project_id") or session.get("source_id")
        removed_project = None
        if isinstance(project_id, str):
            try:
                project = self.projects.get(project_id, user)
            except RunnerError:
                project = None
            if project and project["state"] in {"environment_stopped", "setup_failed"}:
                self.projects.remove(project_id, user)
                removed_project = project_id
        return {"deleted": session_id, "project_id": removed_project}

    def _remove_finished_session(self, user: str, session: dict) -> dict:
        if session.get("user") != user:
            raise RunnerError("Session not found or not owned by this user.")
        if session["state"] in ACTIVE_STATES or session["state"] == "recovering":
            raise RunnerError("Stop the environment before deleting it.")
        record = Path(session["record"]).resolve() if session.get("record") else None
        reports = (self.root / "reports").resolve()
        self.sessions.remove_finished(session["session_id"])
        if record is not None and record.is_relative_to(reports):
            shutil.rmtree(record, ignore_errors=True)
        return session

    def _generate_project_plan(self, user: str, project: dict, settings: AgentSettings | None = None, failure: dict | None = None) -> None:
        revision = _ProjectRevision(self.projects, user, project)

        try:
            repositories = self._project_files(user, project)
            analysis = json.loads(json.dumps(project["analysis"]))
            original_id = analysis.get("analysis_id")
            apply_source_versions(analysis, repositories)
            assign_emulators(analysis, repositories)
            apply_mock_policy(analysis, project["inputs"])
            from platform.source_evidence import SourceEvidence
            SourceEvidence(repositories)._move_settings_to_the_component_that_reads_them(analysis)
            if unresolved_components(analysis):
                revision.update(
                    {"state": "blocked", "plan": None, "error": None,
                     "progress": "The saved analysis still has an unresolved service. Review the findings before generating a setup plan."})
                return
            gaps = local_process_messages(analysis["components"], repositories)
            if gaps:
                revision.update(
                    {"state": "plan_failed", "plan": None, "error": gaps[0][1],
                     "progress": "The saved analysis did not record the file that starts a localhost process and the command written in that file. Analyze the sources again. The saved inputs are unchanged."})
                return
            analysis.pop("_resolution_plan", None)
            if failure is not None:
                analysis["provisioning_failure"] = failure
            if analysis["blockers"] or failure is not None or not analysis.get("_resolution_plan"):
                resolved = self._resolve_setup(analysis, repositories, revision.progress, settings or AgentSettings.load(),
                                               stored_inputs=project["inputs"])
                if resolved["blockers"]:
                    revision.update(
                        {"state": "plan_failed", "plan": None, "error": "\n".join(resolved["blockers"]),
                         "progress": "The setup plan was not accepted. The saved analysis and inputs are unchanged."})
                    return
                analysis["analysis_id"] = original_id
                revision.update({"analysis": analysis})
            plan = validate_plan(analysis["_resolution_plan"], with_runtime_versions(analysis, revision.project["inputs"]), repositories)
            if plan["blockers"]:
                revision.update({"state": "plan_failed", "error": "\n".join(plan["blockers"]), "progress": None})
                return
            require_supported_plan(plan, repositories)
            plan["plan_id"] = uuid.uuid4().hex
            for credential in plan["local_secrets"]:
                scope = ":".join((user, project["project_id"], plan["plan_id"], credential["name"]))
                credential["stored"] = self.input_secrets.seal(scope, "Sandbox_" + secrets.token_hex(8) + "aA1!")
            plan["approval"] = plan_digest(plan, revision.project)
            revision.update(
                {"state": "plan_ready", "plan": plan, "error": None,
                 "progress": "Setup plan generated and structurally validated. Review it before approval. Application functionality has not been tested."})
        except Exception as error:
            detail = str(error) if isinstance(error, RunnerError) else "Setup-plan generation failed unexpectedly."
            try:
                revision.update({"state": "plan_failed", "error": detail, "progress": revision.project.get("progress")})
            except RunnerError:
                logging.warning("Could not record a planning failure for project %s", project["project_id"])

    def provision_project(self, user: str, project_id: str, data: dict) -> dict:
        if not {"revision", "approval"} <= set(data) or set(data) - {"revision", "approval", "ttl_seconds"}:
            raise RunnerError("Provisioning requires the current revision and approval.")
        ttl = data.get("ttl_seconds")
        if ttl is not None and (type(ttl) is not int or not 1 <= ttl <= 86400):
            raise RunnerError("Omit the environment lifetime for manual stop, or use 1-86400 seconds.")
        project = self.projects.get(project_id, user)
        if project["state"] not in {"plan_ready", "setup_failed"} or project["plan"] is None:
            raise RunnerError("Generate and approve the current setup plan first.")
        with_runtime_versions(project["analysis"], project["inputs"])
        if project["plan"]["profile"].get("runtime_network") != {"mode": "internet"}:
            raise RunnerError("This setup plan uses an older platform configuration. Generate and approve a new plan.")
        unsigned = {key: value for key, value in project["plan"].items() if key != "approval"}
        if data["approval"] != project["plan"]["approval"] or data["approval"] != plan_digest(unsigned, project):
            raise RunnerError("The approved setup or inputs changed. Generate and review the plan again.")
        if not self.submissions.acquire(blocking=False):
            raise RunnerError("All environment workers are occupied. Stop an environment and retry.")
        events = queue.Queue()
        try:
            updated = self.projects.update(project_id, user, data["revision"],
                {"state": "provisioning", "error": None, "progress": "Preparing the approved environment."})
            future = self.executor.submit(self._provision_project, user, updated, ttl, events)
            future.add_done_callback(lambda completed: self.submissions.release())
        except Exception:
            self.submissions.release()
            raise
        while True:
            try:
                event = events.get(timeout=0.1)
                if event.get("session_id"):
                    with self.lock:
                        self.futures[event["session_id"]] = future
                return self.project(user, project_id)
            except queue.Empty:
                if future.done():
                    future.result()
                    return self.project(user, project_id)

    def _provision_project(self, user: str, project: dict, ttl: int | None, events: queue.Queue) -> None:
        current = project
        secrets_to_redact = []

        def publish(event: dict) -> None:
            nonlocal current
            if event.get("session_id") and secrets_to_redact:
                self.live_secrets[event["session_id"]] = list(secrets_to_redact)
            events.put(event)
            state = "environment_prepared" if event["state"] == "ready" else "provisioning"
            try:
                current = self.projects.update(project["project_id"], user, current["revision"],
                    {"state": state, "progress": f"{event['state']}: {event['detail']} | Session {event['session_id']}"})
            except RunnerError:
                pass

        try:
            repositories = self._project_files(user, project)
            profile = bind_profile(project["plan"], project, user, self.input_secrets, repositories)
            secrets_to_redact = profile.secret_values
            files = combined_source(repositories, project["plan"]["generated_files"])
            validate_setup_policy(profile, files)
            temporary_root = self.root / "preparations"
            temporary_root.mkdir(exist_ok=True)
            with tempfile.TemporaryDirectory(prefix="project-", dir=temporary_root) as temporary:
                source = Path(temporary)
                for path, content in files.items():
                    target = source.joinpath(*path.split("/"))
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(content)
                approval = approval_digest(profile, files)
                result = start_session(source=source, profile=profile, approval=approval,
                    reports=self.root / "reports", store=self.sessions, ttl_seconds=ttl, user=user,
                    source_id=project["project_id"], provenance={"kind": "project", "project_id": project["project_id"],
                    "plan_id": project["plan"]["plan_id"], "repositories": project["repositories"]}, on_event=publish)
            self.live_secrets.pop(result["session_id"], None)
            failed = result["state"] not in {"stopped", "expired"}
            try:
                self.projects.update(project["project_id"], user, current["revision"],
                    {"state": "setup_failed" if failed else "environment_stopped", "error": result["detail"] if failed else None,
                     "progress": f"Session {result['session_id']}: {result['state']}. Temporary environment data is not retained."})
            except RunnerError:
                pass
        except Exception as error:
            from platform.redact import redact
            detail = redact(str(error), secrets_to_redact) if isinstance(error, RunnerError) else "Environment setup failed. Inspect the retained diagnostics."
            try:
                self.projects.update(project["project_id"], user, current["revision"],
                                     {"state": "setup_failed", "error": detail, "progress": None})
            except RunnerError:
                logging.warning("Could not record setup failure for project %s", project["project_id"])

    def review(self, user: str, source_id: str, data: object) -> dict:
        directory, metadata = self.sources.get(source_id, user)
        profile = ProjectProfile.parse(data)
        approval = approval_digest(profile, source_files(directory))
        _, protected, digest = approved_source(directory, profile, approval)
        self.sources.save_profile(source_id, user, profile.data)
        return {"approval": approval, "source_digest": digest, "profile_digest": profile.digest,
                "protected_files": protected, "startup_order": list(profile.startup_order),
                "memory_mb": profile.total_memory_mb, "cpus": profile.total_cpus,
                "limitations": list(profile.limitations),
                "services": [{"name": item.name, "fidelity": item.fidelity} for item in profile.services],
                "provenance": metadata["provenance"],
                "note": "Review these commands, services, data, and limitations before starting. Validation is not proof of environment equivalence."}

    def start(self, user: str, data: dict) -> dict:
        if (not isinstance(data, dict) or not {"source_id", "profile", "approval"} <= set(data)
                or set(data) - {"source_id", "profile", "approval", "ttl_seconds"}):
            raise RunnerError("Start requires source_id, profile, and approval.")
        source, metadata = self.sources.get(data["source_id"], user)
        profile = ProjectProfile.parse(data["profile"])
        approved_source(source, profile, data["approval"])
        if not self.submissions.acquire(blocking=False):
            raise RunnerError("All session workers are occupied. Stop a session and retry.")
        events: queue.Queue[dict] = queue.Queue()
        try:
            future = self.executor.submit(
                start_session, source=source, profile=profile, approval=data["approval"],
                reports=self.root / "reports", store=self.sessions, ttl_seconds=data.get("ttl_seconds"),
                user=user, source_id=data["source_id"], provenance=metadata["provenance"], on_event=events.put,
            )
        except RuntimeError:
            self.submissions.release()
            raise RunnerError("The controller is shutting down.") from None
        future.add_done_callback(lambda completed: self.submissions.release())
        while True:
            try:
                event = events.get(timeout=0.1)
                with self.lock:
                    self.futures[event["session_id"]] = future
                return event
            except queue.Empty:
                if future.done():
                    return future.result()

    def list_sessions(self, user: str) -> list[dict]:
        return [item for item in self.sessions.status() if item.get("user") == user]

    def attach(self, user: str, session_id: str, content: bytes, filename: str) -> dict:
        result = self.sessions.owned(session_id, user)
        if not 1 <= len(content) <= 8 * 1024 * 1024:
            raise RunnerError("Evidence attachments must contain 1 byte to 8 MiB.")
        name = re.sub(r"[^a-zA-Z0-9_.-]", "_", filename)[:120].strip(".") or "attachment"
        name = uuid.uuid4().hex + "-" + name
        directory = Path(result["record"]) / "evidence"
        with self.evidence_lock:
            directory.mkdir(exist_ok=True)
            files = list(directory.iterdir())
            if len(files) >= 128 or sum(item.stat().st_size for item in files) + len(content) > 64 * 1024 * 1024:
                raise RunnerError("Session evidence attachments exceed 128 files or 64 MiB.")
            (directory / name).write_bytes(content)
        return {"attachment": name}

    def add_evidence(self, user: str, session_id: str, data: dict) -> dict:
        result = self.sessions.owned(session_id, user)
        attachment = data.get("attachment")
        if attachment is not None:
            if not isinstance(attachment, str) or not re.fullmatch(r"[a-f0-9]{32}-[a-zA-Z0-9_.-]+", attachment):
                raise RunnerError("Invalid attachment reference.")
            if not (Path(result["record"]) / "evidence" / attachment).is_file():
                raise RunnerError("Attachment not found in this session.")
        return self.sessions.add_evidence(session_id, user, data)

    def report(self, user: str, session_id: str) -> bytes:
        result = self.sessions.owned(session_id, user)
        evidence = self.sessions.evidence(session_id, user)
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("session.json", json.dumps(result, indent=2))
            archive.writestr("human-evidence.json", json.dumps(evidence, indent=2))
            directory = Path(result["record"])
            total = 0
            for path in sorted(directory.rglob("*")):
                if path.is_file() and not path.is_symlink():
                    size = path.stat().st_size
                    total += size
                    if total > 256 * 1024 * 1024:
                        raise RunnerError("Report exceeds the 256 MiB download limit; retrieve it from the host.")
                    archive.write(path, path.relative_to(directory).as_posix())
        return buffer.getvalue()

    def logs(self, user: str, session_id: str) -> list[dict]:
        result = self.sessions.owned(session_id, user)
        logs = []
        for path in sorted(Path(result["record"]).glob("*.log"))[-12:]:
            with path.open("rb") as stream:
                size = path.stat().st_size
                stream.seek(max(0, size - 16000))
                content = stream.read(16000).decode("utf-8", errors="replace")
            logs.append({"name": path.name, "text": content, "excerpt": size > 16000})
        return logs

    def _live_session(self, user: str, session_id: str) -> dict:
        session = self.sessions.owned(session_id, user)
        if session["state"] != "ready":
            raise RunnerError("Live inspection needs a prepared, running environment.")
        return session

    def live_containers(self, user: str, session_id: str) -> dict:
        from platform.live import available_inspectors, session_containers
        self._live_session(user, session_id)
        return {"containers": session_containers(session_id), "inspectors": available_inspectors(session_id)}

    def live_logs(self, user: str, session_id: str, data: dict) -> dict:
        from platform.live import container_logs
        self._live_session(user, session_id)
        tail = data.get("tail", 400)
        if type(tail) is not int:
            raise RunnerError("tail must be an integer.")
        return self._redacted(session_id, container_logs(session_id, str(data.get("container") or ""), since=data.get("since") or None, tail=tail))

    def live_exec(self, user: str, session_id: str, data: dict) -> dict:
        from platform.live import exec_command, inspect_service
        self._live_session(user, session_id)
        if not isinstance(data, dict) or set(data) - {"container", "argv", "query", "database", "workdir"}:
            raise RunnerError("Exec accepts container plus argv, or container plus an inspector query.")
        if "query" in data:
            result = inspect_service(session_id, str(data.get("container") or ""), data["query"], user=user, database=data.get("database"))
        else:
            result = exec_command(session_id, str(data.get("container") or ""), data.get("argv"), user=user, workdir=data.get("workdir"))
        self._record_live_action(session_id, {"kind": "exec", "user": user, **{key: result[key] for key in ("container", "argv", "exit_code")}})
        return self._redacted(session_id, result)

    def live_mock_requests(self, user: str, session_id: str, data: dict) -> dict:
        from platform.live import mock_requests
        self._live_session(user, session_id)
        limit = data.get("limit", 200)
        if type(limit) is not int:
            raise RunnerError("limit must be an integer.")
        return self._redacted(session_id, mock_requests(session_id, str(data.get("container") or ""), limit=limit))

    def live_snapshot(self, user: str, session_id: str, data: dict) -> dict:
        from platform.live import snapshot_service
        session = self._live_session(user, session_id)
        result = snapshot_service(session_id, str(data.get("container") or ""), Path(session["record"]), user=user)
        self._record_live_action(session_id, {"kind": "snapshot", "user": user, "container": result["container"], "file": result["file"]})
        return result

    def _record_live_action(self, session_id: str, entry: dict) -> None:
        """An append-only trail of RCA actions kept with the session report."""
        try:
            record = Path(self.sessions.status(session_id)[0]["record"])
            with (record / "rca-actions.jsonl").open("a", encoding="utf-8") as stream:
                stream.write(json.dumps({"at": time.time(), **entry}) + "\n")
        except (OSError, IndexError, KeyError):
            logging.warning("Could not record a live action for session %s", session_id)

    def _redacted(self, session_id: str, payload: dict) -> dict:
        """Remove the environment's injected secret values before live output leaves the host."""
        from platform.redact import redact
        secrets = self.live_secrets.get(session_id) or []
        if not secrets:
            return payload
        return json.loads(redact(json.dumps(payload), secrets))

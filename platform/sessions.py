"""Durable local manual-testing sessions with explicit handoff and bounded lifetimes."""

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from platform import ROOT
from platform.environment import DockerEnvironment, ExecutionFailure, protected_files
from platform.errors import RunnerError
from platform.intake import SourceSnapshot, source_digest, source_files
from platform.profile import ProjectProfile, load_profile
from platform.redact import redact, redact_data
from platform.reporting import write_session_report


ACTIVE = {"starting", "ready", "unhealthy", "resetting", "stopping", "recovering", "cleanup_failure"}
INTERACTIVE = {"ready", "unhealthy"}
DEFAULT_STATE = Path.home() / ".agentic-simulator"


def utc(moment: float | None = None) -> str:
    return datetime.fromtimestamp(time.time() if moment is None else moment, timezone.utc).isoformat()


def approval_digest(profile: ProjectProfile, files: dict[str, bytes]) -> str:
    return hashlib.sha256((profile.digest + ":" + source_digest(files)).encode()).hexdigest()


def write_json(path: Path, value: object) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, indent=2), encoding="utf-8")
    temporary.replace(path)


def profile_secrets(profile: ProjectProfile) -> list[str]:
    return list(profile.environment.values()) + [value for service in profile.services for value in service.environment.values()]


def public_profile(profile: ProjectProfile) -> dict:
    public = json.loads(json.dumps(profile.data))
    public["environment"] = {key: "[redacted]" for key in profile.environment}
    for service in public.get("services", []):
        service["environment"] = {key: "[redacted]" for key in service.get("environment", {})}
    return redact_data(public, profile_secrets(profile))


class SessionStore:
    def __init__(self, root: Path = DEFAULT_STATE):
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = self.root / "sessions.sqlite3"
        with self.connect() as connection:
            connection.execute("""CREATE TABLE IF NOT EXISTS sessions (
                id TEXT PRIMARY KEY, state TEXT NOT NULL, owner TEXT, heartbeat REAL NOT NULL,
                created REAL NOT NULL, expires REAL NOT NULL, stop INTEGER NOT NULL DEFAULT 0,
                memory_mb INTEGER NOT NULL, cpus REAL NOT NULL, report TEXT NOT NULL,
                result TEXT NOT NULL)""")
            connection.execute("""CREATE TABLE IF NOT EXISTS actions (
                id TEXT PRIMARY KEY, session_id TEXT NOT NULL, kind TEXT NOT NULL,
                payload TEXT NOT NULL, state TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '',
                created REAL NOT NULL, updated REAL NOT NULL)""")
            connection.execute("CREATE TABLE IF NOT EXISTS configuration (name TEXT PRIMARY KEY, value REAL NOT NULL)")

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=30)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def session_path(self, identifier: str) -> Path:
        if not re.fullmatch(r"[0-9a-f]{32}", identifier):
            raise RunnerError("Invalid session ID.")
        return self.root / identifier

    def create(self, snapshot: SourceSnapshot, profile: ProjectProfile, approval: str, reports: Path,
               *, memory_mb: int = 4096, cpus: float = 4) -> dict:
        if type(memory_mb) is not int or not 128 <= memory_mb <= 131072 or isinstance(cpus, bool) or not 0 < cpus <= 128:
            raise RunnerError("Use a host budget of 128-131072 MiB and more than 0 through 128 CPUs.")
        if approval != approval_digest(profile, snapshot.files):
            raise ExecutionFailure("needs_review", "The source or profile changed. Review and validate the same snapshot again.")
        protected_files(snapshot.files, profile)
        identifier = uuid.uuid4().hex
        created = time.time()
        expires = created + profile.session_seconds
        report = reports.resolve() / identifier
        result = {"session_id": identifier, "state": "starting", "mode": "manual", "scope": "docker-local",
                  "started_at": utc(created), "expires_at": utc(expires), "updated_at": utc(created),
                  "detail": "Preparing the reviewed environment; manual testing has not started.",
                  "record": str(report), "profile_digest": profile.digest, "source_digest": snapshot.digest,
                  "origin": snapshot.origin, "generation": 0, "endpoints": [], "manual_results": [],
                  "images": {}, "memory_mb": profile.total_memory_mb, "cpus": profile.total_cpus}
        private = self.session_path(identifier)
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            configured = dict(connection.execute("SELECT name,value FROM configuration").fetchall())
            if configured and (configured["memory_mb"] != memory_mb or configured["cpus"] != cpus):
                raise RunnerError("Host budgets must match the existing session store. Use the same values; do not bypass reservations with a second store.")
            if not configured:
                connection.executemany("INSERT INTO configuration(name,value) VALUES(?,?)", [("memory_mb", memory_mb), ("cpus", cpus)])
            placeholders = ",".join("?" for state in ACTIVE)
            used = connection.execute(f"SELECT COALESCE(SUM(memory_mb),0),COALESCE(SUM(cpus),0) FROM sessions WHERE state IN ({placeholders})", tuple(ACTIVE)).fetchone()
            if used[0] + profile.total_memory_mb > memory_mb or used[1] + profile.total_cpus > cpus:
                raise RunnerError("The shared host budget is reserved by active or uncleaned sessions. Stop or recover a session first.")
            private.mkdir(mode=0o700)
            source = private / "source"
            source.mkdir(mode=0o700)
            for name, content in snapshot.files.items():
                destination = source / name
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(content)
            write_json(private / "profile.json", profile.data)
            write_json(private / "request.json", {"approval": approval, "source_digest": snapshot.digest})
            report.mkdir(parents=True, exist_ok=False)
            write_json(report / "request.json", {"profile": public_profile(profile), "approval": approval,
                                                 "origin": snapshot.origin, "mode": "manual"})
            write_json(report / "result.json", result)
            write_session_report(report, result)
            connection.execute("INSERT INTO sessions(id,state,heartbeat,created,expires,memory_mb,cpus,report,result) VALUES(?,?,?,?,?,?,?,?,?)",
                               (identifier, "starting", created, created, expires, profile.total_memory_mb,
                                profile.total_cpus, str(report), json.dumps(result)))
        return result

    def get(self, identifier: str) -> dict:
        self.session_path(identifier)
        with self.connect() as connection:
            row = connection.execute("SELECT * FROM sessions WHERE id=?", (identifier,)).fetchone()
        if row is None:
            raise RunnerError("No session has that ID in this state directory.")
        return {**dict(row), "result": json.loads(row["result"])}

    def status(self, identifier: str | None = None) -> list[dict]:
        if identifier:
            rows = [self.get(identifier)]
        else:
            with self.connect() as connection:
                rows = [dict(row) for row in connection.execute("SELECT * FROM sessions ORDER BY created").fetchall()]
            for row in rows:
                row["result"] = json.loads(row["result"])
        result = []
        for row in rows:
            current = dict(row["result"])
            stale = row["state"] in ACTIVE and time.time() - row["heartbeat"] > 30
            current.update(state="supervisor_unavailable" if stale else row["state"],
                           recorded_state=row["state"], supervisor_stale=stale, stop_requested=bool(row["stop"]))
            if stale:
                current["detail"] = "The supervisor heartbeat is stale. Endpoints are not confirmed. Workload lifetime guards still expire; use recover-session for cleanup."
            if time.time() >= row["expires"] and row["state"] in ACTIVE:
                current.update(state="expiry_cleanup_pending", detail="Session lifetime elapsed; final cleanup is not yet confirmed.")
            current["actions"] = self.actions(row["id"])
            result.append(current)
        return result

    def claim(self, identifier: str, owner: str) -> bool:
        with self.connect() as connection:
            return bool(connection.execute("UPDATE sessions SET owner=?,heartbeat=? WHERE id=? AND owner IS NULL AND state='starting'",
                                           (owner, time.time(), identifier)).rowcount)

    def heartbeat(self, identifier: str, owner: str) -> bool:
        with self.connect() as connection:
            return bool(connection.execute("UPDATE sessions SET heartbeat=? WHERE id=? AND owner=? AND state NOT IN ('recovering','cleanup_failure')",
                                           (time.time(), identifier, owner)).rowcount)

    def publish(self, identifier: str, owner: str, result: dict) -> None:
        with self.connect() as connection:
            changed = connection.execute("UPDATE sessions SET state=?,result=?,heartbeat=? WHERE id=? AND owner=?",
                                         (result["state"], json.dumps(result), time.time(), identifier, owner)).rowcount
        if not changed:
            raise RunnerError("Session ownership changed; this supervisor must stop.")

    def stop(self, identifier: str) -> dict:
        row = self.get(identifier)
        if row["state"] not in ACTIVE:
            return self.status(identifier)[0]
        with self.connect() as connection:
            connection.execute("UPDATE sessions SET stop=1 WHERE id=?", (identifier,))
        return {"session_id": identifier, "state": "stop_requested", "note": "Wait for stopped or cleanup_failure before assuming removal."}

    def request(self, identifier: str, kind: str, payload: dict | None = None) -> str:
        payload = payload or {}
        if kind not in {"capture", "reset", "result"}:
            raise RunnerError("Unsupported manual session action.")
        if kind != "result" and payload:
            raise RunnerError("Unexpected action fields.")
        if kind == "result":
            if set(payload) - {"title", "outcome", "notes", "tester", "attachments"} or not isinstance(payload.get("title"), str) or not 1 <= len(payload["title"].strip()) <= 200:
                raise RunnerError("Manual results require a title of 1-200 characters and only supported fields.")
            if payload.get("outcome") not in {"passed", "failed", "blocked", "not_run"}:
                raise RunnerError("The human outcome must be passed, failed, blocked, or not_run.")
            if not isinstance(payload.get("notes", ""), str) or len(payload.get("notes", "")) > 16000:
                raise RunnerError("Manual notes must be text no longer than 16,000 characters.")
            if not isinstance(payload.get("tester", ""), str) or len(payload.get("tester", "")) > 200:
                raise RunnerError("Tester name must be at most 200 characters.")
            attachments = payload.get("attachments", [])
            if not isinstance(attachments, list) or len(attachments) > 8 or any(not isinstance(item, str) or len(item) > 4096 for item in attachments):
                raise RunnerError("Provide at most eight attachment paths.")
        profile = load_profile(self.session_path(identifier) / "profile.json")
        payload = redact_data(payload, profile_secrets(profile))
        action = uuid.uuid4().hex
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT state,stop,expires,heartbeat FROM sessions WHERE id=?", (identifier,)).fetchone()
            if row is None or row["state"] not in INTERACTIVE or row["stop"] or row["expires"] <= time.time() or time.time() - row["heartbeat"] > 30:
                raise RunnerError("The session is not available for manual actions. Check status and recover it if necessary.")
            count = connection.execute("SELECT COUNT(*) FROM actions WHERE session_id=?", (identifier,)).fetchone()[0]
            if count >= 200:
                raise RunnerError("The session action limit is 200; start a new approved session for more work.")
            connection.execute("INSERT INTO actions(id,session_id,kind,payload,state,created,updated) VALUES(?,?,?,?,?,?,?)",
                               (action, identifier, kind, json.dumps(payload), "queued", time.time(), time.time()))
        return action

    def next_action(self, identifier: str) -> dict | None:
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT * FROM actions WHERE session_id=? AND state='queued' ORDER BY created,id LIMIT 1", (identifier,)).fetchone()
            if row is None:
                return None
            connection.execute("UPDATE actions SET state='running',updated=? WHERE id=?", (time.time(), row["id"]))
        return {**dict(row), "payload": json.loads(row["payload"])}

    def finish_action(self, identifier: str, state: str, detail: str = "") -> None:
        with self.connect() as connection:
            connection.execute("UPDATE actions SET state=?,detail=?,updated=? WHERE id=?", (state, detail, time.time(), identifier))

    def actions(self, identifier: str) -> list[dict]:
        with self.connect() as connection:
            return [dict(row) for row in connection.execute("SELECT id,kind,state,detail,created,updated FROM actions WHERE session_id=? ORDER BY created,id", (identifier,))]


def _save_result(store: SessionStore, identifier: str, owner: str, result: dict, secrets: list[str]) -> None:
    result["updated_at"] = utc()
    safe = redact_data(result, secrets)
    directory = Path(result["record"])
    try:
        write_json(directory / "result.json", safe)
        write_session_report(directory, safe)
    except (OSError, ValueError) as exc:
        result["report_error"] = f"Some report files could not be updated: {type(exc).__name__}. Check session-status."
        safe["report_error"] = result["report_error"]
    store.publish(identifier, owner, safe)


def _attach_evidence(directory: Path, action: str, paths: list[str], secrets: list[str]) -> list[str]:
    copied = []
    existing = sum(path.stat().st_size for path in directory.glob("attachment-*") if path.is_file())
    for index, value in enumerate(paths):
        source = Path(value)
        if source.is_symlink() or source.is_junction() or not source.is_file() or source.suffix.lower() not in {".png", ".jpg", ".jpeg", ".log", ".txt", ".json", ".csv"}:
            raise RunnerError("Attachments must be regular image or text evidence files, not links.")
        with source.open("rb") as stream:
            content = stream.read(1024 * 1024 + 1)
        if len(content) > 1024 * 1024 or existing + len(content) > 16 * 1024 * 1024:
            raise RunnerError("Evidence attachments are limited to 1 MiB/file and 16 MiB/session.")
        suffix = source.suffix.lower()
        if suffix in {".log", ".txt", ".json", ".csv"}:
            content = redact(content.decode("utf-8", errors="replace"), secrets).encode("utf-8")
        name = f"attachment-{action}-{index}{suffix}"
        (directory / name).write_bytes(content)
        existing += len(content)
        copied.append(name)
    return copied


def supervise_session(store: SessionStore, identifier: str) -> dict:
    owner = uuid.uuid4().hex
    if not store.claim(identifier, owner):
        raise RunnerError("Another supervisor owns this session, or it is no longer starting.")
    row = store.get(identifier)
    result = row["result"]
    directory = Path(row["report"])
    cancel = threading.Event()
    done = threading.Event()
    ownership_lost = threading.Event()
    environment = None
    secrets: list[str] = []

    def monitor() -> None:
        while not done.is_set():
            try:
                current = store.get(identifier)
                if current["owner"] != owner or not store.heartbeat(identifier, owner):
                    ownership_lost.set()
                    cancel.set()
                    return
                if current["stop"] or time.time() >= current["expires"]:
                    cancel.set()
            except Exception:
                ownership_lost.set()
                cancel.set()
                return
            done.wait(1)

    watcher = threading.Thread(target=monitor, daemon=True)
    watcher.start()
    try:
        private = store.session_path(identifier)
        profile = load_profile(private / "profile.json")
        secrets = profile_secrets(profile)
        files = source_files(private / "source")
        request = json.loads((private / "request.json").read_text(encoding="utf-8"))
        if approval_digest(profile, files) != request["approval"]:
            raise ExecutionFailure("needs_review", "The retained profile/source snapshot changed before startup.")
        protected = protected_files(files, profile)
        environment = DockerEnvironment(profile, directory, cancel, expires_at=row["expires"])
        image, fingerprint = environment.prepare(files, protected)
        runtime = environment.start_runtime("manual-0", image, protected, fingerprint)
        environment.enter_manual_phase()
        result.update(state="ready", detail="Environment ready. The tester selects and performs test cases.", **runtime)
        result["images"] = {name: identity for name, identity in environment.resolved_images.items() if name not in environment.images}
        result["ready_at"] = utc()
        _save_result(store, identifier, owner, result, secrets)
        next_health = time.monotonic() + 10
        while not cancel.wait(0.2):
            if time.time() >= row["expires"]:
                break
            action = store.next_action(identifier)
            if action:
                try:
                    kind = action["kind"]
                    if kind == "reset":
                        result.update(state="resetting", detail="Collecting current evidence and resetting temporary data.")
                        _save_result(store, identifier, owner, result, secrets)
                        environment.stop_runtime("before-reset-" + str(result["generation"]))
                        result["generation"] += 1
                        environment.deadline = time.monotonic() + min(profile.timeout, environment.remaining_lifetime())
                        runtime = environment.start_runtime("manual-" + str(result["generation"]), image, protected, fingerprint)
                        environment.enter_manual_phase()
                        result.update(state="ready", detail="Fresh temporary containers and seed data are ready; earlier evidence is retained.", **runtime)
                    elif kind == "capture":
                        environment.collect_diagnostics(set(environment.containers), "capture-" + action["id"])
                    elif kind == "result":
                        case = dict(action["payload"])
                        case["attachments"] = _attach_evidence(directory, action["id"], case.get("attachments", []), secrets)
                        case.update(recorded_at=utc(), generation=result["generation"], id=action["id"])
                        result["manual_results"].append(case)
                        with (directory / "manual-results.jsonl").open("a", encoding="utf-8") as journal:
                            journal.write(json.dumps(redact_data(case, secrets)) + "\n")
                        environment.collect_diagnostics(set(environment.containers), "result-" + action["id"])
                    else:
                        raise RunnerError("Stored action kind is not supported.")
                    _save_result(store, identifier, owner, result, secrets)
                    if environment.diagnostic_errors and kind in {"capture", "result"}:
                        store.finish_action(action["id"], "incomplete", "The action was saved, but some Docker evidence could not be captured.")
                    else:
                        store.finish_action(action["id"], "completed")
                except (RunnerError, OSError, ValueError) as exc:
                    store.finish_action(action["id"], "failed", redact(str(exc), secrets))
                    if action["kind"] == "reset":
                        raise
            if time.monotonic() >= next_health:
                try:
                    environment.check_health()
                    if result["state"] == "unhealthy":
                        result.update(state="ready", detail="Required processes are running again. Test outcomes remain tester-supplied.")
                        _save_result(store, identifier, owner, result, secrets)
                except ExecutionFailure as exc:
                    if exc.kind != "unhealthy":
                        raise
                    if result["state"] != "unhealthy":
                        result.update(state="unhealthy", detail=str(exc))
                        environment.collect_diagnostics(set(environment.containers), "unhealthy")
                        _save_result(store, identifier, owner, result, secrets)
                next_health = time.monotonic() + 10
        result.update(state="expired" if time.time() >= row["expires"] else "stopped",
                      detail="Session lifetime elapsed." if time.time() >= row["expires"] else "The tester requested session stop.")
    except ExecutionFailure as exc:
        state = "expired" if time.time() >= row["expires"] else "stopped" if cancel.is_set() and not ownership_lost.is_set() else exc.kind
        result.update(state=state, detail=redact(str(exc), secrets))
    except KeyboardInterrupt:
        result.update(state="stopped", detail="Session supervisor interrupted; cleaning up owned resources.")
    except Exception as exc:
        result.update(state="setup_failure", detail=f"Environment operation failed: {type(exc).__name__}. Inspect recorded logs.")
    finally:
        cancel.set()
        final_state = result["state"]
        if environment:
            if not ownership_lost.is_set():
                result["state"] = "stopping"
                try:
                    _save_result(store, identifier, owner, result, secrets)
                except Exception:
                    result["report_error"] = "Could not publish the stopping state; Docker cleanup was still attempted."
            try:
                environment.cleanup()
            except Exception as exc:
                environment.cleanup_errors.append(f"Cleanup reporting failed: {type(exc).__name__}")
            result["cleanup_errors"] = list(environment.cleanup_errors)
            if environment.containers or environment.networks or environment.images:
                final_state = "cleanup_failure"
                result["detail"] = "Owned resources remain. Inspect cleanup.json and recover this session before reusing its budget."
        result.update(state=final_state, finished_at=utc(), duration_seconds=round(time.time() - row["created"], 3))
        done.set()
        watcher.join(timeout=5)
        with store.connect() as connection:
            connection.execute("UPDATE actions SET state='interrupted',detail='Session ended before this action completed.',updated=? WHERE session_id=? AND state IN ('queued','running')",
                               (time.time(), identifier))
        if not ownership_lost.is_set():
            _save_result(store, identifier, owner, result, secrets)
    return result


def launch_session(store: SessionStore, result: dict, *, wait_seconds: float = 30) -> dict:
    identifier = result["session_id"]
    private = store.session_path(identifier)
    options = {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
    try:
        with (private / "supervisor.log").open("ab") as output:
            process = subprocess.Popen([sys.executable, "-B", "-u", "-m", "platform", "_supervise-session", "--state-dir", str(store.root), "--id", identifier],
                                       cwd=ROOT, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT, close_fds=True, **options)
        threading.Thread(target=process.wait, daemon=True, name="session-process-" + identifier).start()
    except OSError as exc:
        result.update(state="setup_failure", detail="Could not start the local session supervisor.", finished_at=utc())
        owner = uuid.uuid4().hex
        if store.claim(identifier, owner):
            _save_result(store, identifier, owner, result, [])
        raise RunnerError(result["detail"]) from exc
    waiter = threading.Event()
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        row = store.get(identifier)
        if row["state"] != "starting":
            break
        waiter.wait(0.2)
    return store.status(identifier)[0]


def recover_session(store: SessionStore, identifier: str) -> dict:
    owner = uuid.uuid4().hex
    profile = load_profile(store.session_path(identifier) / "profile.json")
    with store.connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute("SELECT * FROM sessions WHERE id=?", (identifier,)).fetchone()
        if row is None or row["state"] not in ACTIVE:
            raise RunnerError("Only interrupted or uncleaned sessions can be recovered.")
        if row["state"] != "cleanup_failure" and time.time() - row["heartbeat"] < 30:
            raise RunnerError("The session supervisor is still active. Request stop and wait for cleanup.")
        connection.execute("UPDATE sessions SET owner=?,state='recovering',stop=1,heartbeat=? WHERE id=?", (owner, time.time(), identifier))
    result = json.loads(row["result"])
    directory = Path(row["report"])
    environment = DockerEnvironment(profile, directory)
    try:
        for kind, arguments in (("containers", ["ps", "-aq"]), ("networks", ["network", "ls", "-q"]), ("images", ["image", "ls", "-q"])):
            output = environment.run([*arguments, "--filter", f"label=simulator-session={identifier}"], "recover-" + kind, diagnostic=True)
            getattr(environment, kind).update(output.log.split())
        environment.cleanup()
        if environment.containers or environment.networks or environment.images:
            raise RunnerError("Owned resources remain.")
        result.update(state="expired" if time.time() >= row["expires"] else "interrupted",
                      detail="Recovered this session's owned resources. It was not restarted.")
    except Exception as exc:
        result.update(state="cleanup_failure", detail=f"Recovery is incomplete: {type(exc).__name__}. Check Docker and retry.")
    result.update(finished_at=utc(), cleanup_errors=environment.cleanup_errors)
    with store.connect() as connection:
        connection.execute("UPDATE actions SET state='interrupted',detail='Supervisor recovery ended this action.' WHERE session_id=? AND state IN ('queued','running')", (identifier,))
    _save_result(store, identifier, owner, result, profile_secrets(profile))
    return result
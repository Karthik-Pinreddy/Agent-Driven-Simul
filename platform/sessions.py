"""Manual testing sessions, evidence, and recovery; no application test execution."""

import json
import sqlite3
import subprocess
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path

from platform.environment import DockerEnvironment, ExecutionFailure
from platform.errors import RunnerError
from platform.storage import approved_source, cleanup_session_resources, connect_database, identifier, write_request
from platform.profile import ProjectProfile
from platform.redact import redact

ACTIVE_STATES = ("preparing", "starting", "ready", "stopping")


class SessionStore:
    def __init__(self, path: Path, *, max_sessions: int = 4, memory_mb: int = 4096, cpus: float = 4):
        self.path = path
        self.max_sessions, self.memory_mb, self.cpus = max_sessions, memory_mb, cpus
        path.parent.mkdir(parents=True, exist_ok=True)
        with connect_database(path) as connection:
            connection.execute("""CREATE TABLE IF NOT EXISTS sessions (
                id TEXT PRIMARY KEY, owner TEXT NOT NULL, state TEXT NOT NULL,
                stop_requested INTEGER NOT NULL DEFAULT 0,
                updated REAL NOT NULL, result TEXT NOT NULL)""")
            connection.execute("""CREATE TABLE IF NOT EXISTS evidence (
                id TEXT PRIMARY KEY, session_id TEXT NOT NULL, created REAL NOT NULL, data TEXT NOT NULL)""")

    def create(self, owner: str, result: dict) -> None:
        with connect_database(self.path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute("SELECT result FROM sessions WHERE state IN (?,?,?,?,?,?)",
                                      (*ACTIVE_STATES, "recovering", "cleanup_failure")).fetchall()
            reservations = [json.loads(row["result"]) for row in rows]
            if (len(rows) >= self.max_sessions
                    or sum(item.get("memory_mb", 0) for item in reservations) + result["memory_mb"] > self.memory_mb
                    or sum(item.get("cpus", 0) for item in reservations) + result["cpus"] > self.cpus):
                raise RunnerError(
                    f"This environment needs {result.get('memory_mb', 0)} MB and {result.get('cpus', 0)} CPUs. "
                    f"The host budget is {self.memory_mb} MB and {self.cpus} CPUs. "
                    "Stop a session, resolve cleanup failures, or increase the operator budget.")
            connection.execute("INSERT INTO sessions(id,owner,state,updated,result) VALUES(?,?,?,?,?)",
                               (result["session_id"], owner, result["state"], time.time(), json.dumps(result)))

    def save(self, owner: str, result: dict) -> None:
        with connect_database(self.path) as connection:
            changed = connection.execute(
                "UPDATE sessions SET state=?,updated=?,result=? WHERE id=? AND owner=? AND state IN (?,?,?,?)",
                (result["state"], time.time(), json.dumps(result), result["session_id"], owner, *ACTIVE_STATES),
            ).rowcount
            if not changed:
                raise RunnerError("Session ownership was lost; inspect session-status before recovery.")

    def status(self, identifier: str | None = None) -> list[dict]:
        with connect_database(self.path) as connection:
            rows = connection.execute(
                "SELECT state,stop_requested,updated,result FROM sessions"
                + (" WHERE id=?" if identifier else " ORDER BY updated"),
                (identifier,) if identifier else (),
            ).fetchall()
        if identifier and not rows:
            raise RunnerError("No session has that ID.")
        return [{**json.loads(row["result"]), "state": row["state"],
                 "stop_requested": bool(row["stop_requested"]), "heartbeat_at": row["updated"],
                 "supervisor_stale": row["state"] in ACTIVE_STATES and time.time() - row["updated"] >= 60}
                for row in rows]

    def owned(self, session_id: str, user: str) -> dict:
        identifier(session_id)
        result = self.status(session_id)[0]
        if result.get("user") != user:
            raise RunnerError("Session not found or not owned by this user.")
        return result

    def add_evidence(self, session_id: str, user: str, data: dict) -> dict:
        self.owned(session_id, user)
        if not isinstance(data, dict) or set(data) - {"title", "steps", "expected", "actual", "outcome", "attachment"}:
            raise RunnerError("Evidence must contain only title, steps, expected, actual, outcome, and attachment.")
        for key in ("title", "steps", "expected", "actual"):
            if not isinstance(data.get(key, ""), str) or len(data.get(key, "")) > (200 if key == "title" else 20000):
                raise RunnerError("Evidence text is invalid or too long.")
        if not data.get("title", "").strip() or data.get("outcome") not in {"observation", "passed", "failed", "blocked"}:
            raise RunnerError("Supply an evidence title and a human-reported outcome.")
        evidence = {"id": uuid.uuid4().hex, "session_id": session_id, "user": user, "created_at": time.time(), **data}
        with connect_database(self.path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute("SELECT COUNT(*) FROM evidence WHERE session_id=?", (session_id,)).fetchone()[0] >= 1000:
                raise RunnerError("This session has reached the 1000-item evidence limit.")
            connection.execute("INSERT INTO evidence VALUES(?,?,?,?)",
                               (evidence["id"], session_id, time.time(), json.dumps(evidence)))
        return evidence

    def evidence(self, session_id: str, user: str) -> list[dict]:
        self.owned(session_id, user)
        with connect_database(self.path) as connection:
            return [json.loads(row["data"]) for row in connection.execute(
                "SELECT data FROM evidence WHERE session_id=? ORDER BY created,id", (session_id,))]

    def request_stop(self, identifier: str) -> None:
        with connect_database(self.path) as connection:
            changed = connection.execute(
                "UPDATE sessions SET stop_requested=1 WHERE id=? AND state IN (?,?,?,?)",
                (identifier, *ACTIVE_STATES),
            ).rowcount
            if not changed:
                raise RunnerError("No active session has that ID. Use session-status or recover-session.")

    def remove_finished(self, session_id: str) -> None:
        with connect_database(self.path) as connection:
            row = connection.execute("SELECT state FROM sessions WHERE id=?", (session_id,)).fetchone()
            if row is None:
                raise RunnerError("No session has that ID.")
            if row["state"] in ACTIVE_STATES or row["state"] == "recovering":
                raise RunnerError("Stop the environment before deleting it.")
            connection.execute("DELETE FROM evidence WHERE session_id=?", (session_id,))
            connection.execute("DELETE FROM sessions WHERE id=?", (session_id,))

    def poll(self, identifier: str, owner: str, *, heartbeat: bool) -> bool:
        with connect_database(self.path) as connection:
            row = connection.execute(
                "SELECT stop_requested FROM sessions WHERE id=? AND owner=? AND state IN (?,?,?,?)",
                (identifier, owner, *ACTIVE_STATES),
            ).fetchone()
            if row is None:
                raise RunnerError("Session supervision lost its active ownership.")
            if heartbeat:
                connection.execute("UPDATE sessions SET updated=? WHERE id=? AND owner=?",
                                   (time.time(), identifier, owner))
            return bool(row["stop_requested"])

    def recover(self, identifier: str) -> dict:
        with connect_database(self.path) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT state,updated,result FROM sessions WHERE id=?", (identifier,)).fetchone()
            if row is None or row["state"] not in (*ACTIVE_STATES, "recovering", "cleanup_failure"):
                raise RunnerError("Only interrupted active sessions or cleanup failures can be recovered.")
            wait = 600 if row["state"] == "recovering" else 60
            if row["state"] != "cleanup_failure" and time.time() - row["updated"] < wait:
                raise RunnerError("The supervisor or recovery operation is still active. Wait for its lease to become stale.")
            connection.execute("UPDATE sessions SET state='recovering',stop_requested=1,updated=? WHERE id=?",
                               (time.time(), identifier))
            result = json.loads(row["result"])
        result.update(state="interrupted", detail="Owned Docker resources removed. The session was not restarted.")
        try:
            cleanup_session_resources(identifier)
        except (OSError, subprocess.SubprocessError):
            result.update(state="cleanup_failure", detail="Recovery could not remove all owned resources. Check Docker and retry recover-session.")
        result["finished_at"] = time.time()
        with connect_database(self.path) as connection:
            connection.execute("UPDATE sessions SET state=?,updated=?,result=? WHERE id=? AND state='recovering'",
                               (result["state"], time.time(), json.dumps(result), identifier))
        (Path(result["record"]) / "result.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
        return result


def start_session(*, source: Path, profile: ProjectProfile, approval: str, reports: Path,
                  store: SessionStore, ttl_seconds: int | None = None, user: str = "local",
                  source_id: str | None = None, provenance: dict | None = None,
                  on_event: Callable[[dict], None] | None = None) -> dict:
    if ttl_seconds is not None and (type(ttl_seconds) is not int or not 1 <= ttl_seconds <= 86400):
        raise RunnerError("Session lifetime must be omitted for manual stop, or an integer between 1 and 86400 seconds.")
    identifier, owner = uuid.uuid4().hex, uuid.uuid4().hex
    directory = reports.resolve() / identifier
    directory.mkdir(parents=True, exist_ok=False)
    result = {"session_id": identifier, "name": profile.name, "state": "preparing", "mode": "manual",
              "scope": "docker-local-loopback", "record": str(directory), "profile_digest": profile.digest,
              "created_at": time.time(), "ttl_seconds": ttl_seconds, "expires_at": None,
              "user": user, "source_id": source_id, "memory_mb": profile.total_memory_mb, "cpus": profile.total_cpus,
              "limitations": list(profile.limitations),
              "services": [{"name": item.name, "fidelity": item.fidelity} for item in profile.services],
              "endpoints": [], "images": {}, "detail": "Preparing the reviewed environment."}
    try:
        store.create(owner, result)
    except (RunnerError, sqlite3.Error):
        directory.rmdir()
        raise
    cancel, finished = threading.Event(), threading.Event()
    deadline: float | None = None
    reason = "stopped"
    monitor_error = ""
    environment = None

    def publish(state: str, detail: str) -> None:
        result.update(state=state, detail=detail)
        store.save(owner, result)
        (directory / "result.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
        if on_event:
            on_event(dict(result))

    def monitor() -> None:
        nonlocal reason, monitor_error
        heartbeat = 0.0
        while not finished.wait(0.25):
            try:
                due = time.monotonic() - heartbeat >= 5
                stopping = store.poll(identifier, owner, heartbeat=due)
                if due:
                    heartbeat = time.monotonic()
                if not cancel.is_set():
                    if deadline is not None and time.monotonic() >= deadline:
                        reason = "expired"
                        cancel.set()
                    elif stopping:
                        reason = "stopped"
                        cancel.set()
            except (sqlite3.Error, RunnerError) as exc:
                monitor_error = redact(str(exc), profile.secret_values)
                reason = "setup_failure"
                cancel.set()
                return

    watcher = threading.Thread(target=monitor, name=f"session-{identifier[:8]}", daemon=True)
    watcher.start()
    try:
        publish("preparing", "Preparing the reviewed environment. Keep this supervisor running while testing.")
        files, protected, result["source_digest"] = approved_source(source, profile, approval)
        write_request(directory, profile, {"mode": "manual", "approval": approval,
                                          "source_digest": result["source_digest"],
                                          "ttl_seconds": ttl_seconds, "provenance": provenance or {"kind": "local"}})
        environment = DockerEnvironment(profile, directory, cancel)
        with environment:
            environment.require_local_linux()
            prepared = environment.prepare(files, protected)
            result["images"] = {key: value for key, value in environment.resolved_images.items()
                                if key not in environment.images}
            publish("starting", "Starting application services and waiting for readiness.")
            with environment.stack(prepared, protected) as stack:
                states = environment.collect_diagnostics(stack.containers, "ready")
                environment.require_running(stack.containers, states)
                result["endpoints"] = [endpoint for app in profile.applications
                                       for endpoint in environment.endpoints(stack.applications[app.name], app)]
                if cancel.is_set():
                    raise ExecutionFailure("cancelled", "The session was stopped before it became ready.")
                if ttl_seconds is not None:
                    result["expires_at"] = time.time() + ttl_seconds
                    deadline = time.monotonic() + ttl_seconds
                environment.deadline = deadline
                detail = "Environment prepared. Running until you stop it."
                if ttl_seconds is not None:
                    detail = "Environment prepared. Running until stopped or the explicitly requested time limit expires."
                publish("ready", detail)
                cancel.wait()
                publish("stopping", "Collecting final diagnostics and removing temporary resources.")
                for app in profile.applications:
                    environment.assert_integrity(stack.applications[app.name], protected,
                                                 prepared[app.name][1], diagnostic=True)
                result.update(state=reason, detail="The session expired." if reason == "expired" else "The session was stopped.")
    except ExecutionFailure as exc:
        state = reason if exc.kind == "cancelled" else exc.kind
        result.update(state=state, detail=redact(str(exc), profile.secret_values))
    except (RunnerError, OSError, ValueError, sqlite3.Error) as exc:
        result.update(state="setup_failure", detail=redact(str(exc), profile.secret_values))
    except KeyboardInterrupt:
        cancel.set()
        result.update(state="cancelled", detail="The supervisor was interrupted; temporary resources were cleaned up where possible.")
    finally:
        finished.set()
        watcher.join()
        if monitor_error:
            result.update(state="setup_failure", detail=f"Session supervision failed: {monitor_error}")
        if environment:
            result["cleanup_errors"] = environment.cleanup_errors
            recordings = directory / "recordings"
            if recordings.is_dir():
                result["recordings"] = sorted(path.relative_to(directory).as_posix() for path in recordings.rglob("*.json"))
            if environment.containers or environment.networks or environment.images:
                result["session_state"] = result["state"]
                result.update(state="cleanup_failure", detail="Owned Docker resources remain. Inspect cleanup.json and use recover-session.")
        result["finished_at"] = time.time()
        (directory / "result.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
        store.save(owner, result)
    return result


def reap_sessions(store: SessionStore) -> list[dict]:
    """Run periodically, including after host restart; never remove a live unexpired session."""
    results = []
    now = time.time()
    for session in store.status():
        state = session["state"]
        if state in ACTIVE_STATES:
            if session["supervisor_stale"]:
                results.append(store.recover(session["session_id"]))
            elif session.get("expires_at") is not None and now >= session["expires_at"]:
                store.request_stop(session["session_id"])
        elif state in {"recovering", "cleanup_failure"} and now - session["heartbeat_at"] >= (600 if state == "recovering" else 60):
            results.append(store.recover(session["session_id"]))
    return results

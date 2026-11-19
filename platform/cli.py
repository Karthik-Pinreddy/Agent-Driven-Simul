"""Create and manage local environments for human-operated testing."""

import argparse
import json
import tempfile
import threading
import time
from pathlib import Path

from platform import ROOT
from platform.discovery import inspect_project
from platform.environment import DockerEnvironment, protected_files
from platform.errors import RunnerError
from platform.intake import load_source
from platform.profile import ProjectProfile, load_profile
from platform.sessions import ACTIVE, DEFAULT_STATE, SessionStore, approval_digest, launch_session, recover_session, supervise_session
from platform.testing import run_tests


def _source_arguments(parser: argparse.ArgumentParser, *, required: bool) -> None:
    inputs = parser.add_mutually_exclusive_group(required=required)
    inputs.add_argument("--source", type=Path, help="Extracted local project folder or ZIP file.")
    inputs.add_argument("--repo", help="HTTPS or SSH repository URL; authentication uses host Git configuration.")
    parser.add_argument("--ref", help="Repository branch, tag, or full commit hash; defaults to remote HEAD.")


def _bounded_wait(value: str) -> float:
    result = float(value)
    if not 0 <= result <= 600:
        raise argparse.ArgumentTypeError("Wait must be between 0 and 600 seconds.")
    return result


def _wait_for_session(store: SessionStore, identifier: str, seconds: float, action: str | None = None) -> dict:
    deadline = time.monotonic() + seconds
    waiter = threading.Event()
    while time.monotonic() < deadline:
        if action:
            recorded = next(item for item in store.actions(identifier) if item["id"] == action)
            if recorded["state"] not in {"queued", "running"}:
                break
        elif store.get(identifier)["state"] not in ACTIVE or store.get(identifier)["state"] == "cleanup_failure":
            break
        waiter.wait(0.2)
    result = store.status(identifier)[0]
    if action:
        result["requested_action"] = next(item for item in result["actions"] if item["id"] == action)
    return result


def build_runtime() -> dict:
    profile = ProjectProfile.parse({"schema_version": 2, "name": "runtime-builder", "image": "simulator-runtime:local",
        "runtimes": {"python": "3.12"}, "start": ["python"], "readiness": [{"argv": ["python", "--version"]}],
        "protected": ["runtime.Dockerfile"], "endpoints": [{"name": "web", "container_port": 8000}]})
    with tempfile.TemporaryDirectory(prefix="simulator-runtime-") as temporary:
        with DockerEnvironment(profile, Path(temporary)) as environment:
            identity = environment.ensure_access_image()
            environment.run(["image", "tag", identity, "simulator-runtime:local"], "runtime-tag")
    return {"image": "simulator-runtime:local", "identity": identity, "status": "built"}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Create temporary Docker environments for manual testing. No automatic issue checks, verdicts, fixes, or LLM.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("build-runtime", help="Build the maintained Python runtime and localhost access gateway.")
    inspect = commands.add_parser("inspect-project", help="Inspect a folder, ZIP, or repository without running project scripts.")
    _source_arguments(inspect, required=True)
    inspect.add_argument("--output", type=Path, help="Write a new discovery report; never overwrite an existing file.")
    validate = commands.add_parser("validate-profile", help="Review the manual environment profile and source approval digest.")
    validate.add_argument("--profile", type=Path, required=True)
    _source_arguments(validate, required=False)
    create = commands.add_parser("create-session", help="Start a supervised local environment and return tester endpoints when ready.")
    _source_arguments(create, required=True)
    create.add_argument("--profile", type=Path, required=True)
    create.add_argument("--approval", required=True)
    create.add_argument("--reports", type=Path, default=ROOT / "reports")
    create.add_argument("--state-dir", type=Path, default=DEFAULT_STATE)
    create.add_argument("--host-memory-mb", type=int, default=4096)
    create.add_argument("--host-cpus", type=float, default=4)
    create.add_argument("--wait-seconds", type=_bounded_wait, default=30)
    for name in ("session-status", "capture-evidence", "record-result", "reset-session", "stop-session", "recover-session", "_supervise-session"):
        command = commands.add_parser(name, help="Internal session supervisor." if name.startswith("_") else name.replace("-", " ").capitalize() + ".")
        command.add_argument("--id", required=name != "session-status")
        command.add_argument("--state-dir", type=Path, default=DEFAULT_STATE)
        if name in {"capture-evidence", "record-result", "reset-session", "stop-session"}:
            command.add_argument("--wait-seconds", type=_bounded_wait, default=30)
        if name == "record-result":
            command.add_argument("--title", required=True)
            command.add_argument("--outcome", required=True, choices=["passed", "failed", "blocked", "not_run"])
            notes = command.add_mutually_exclusive_group()
            notes.add_argument("--notes", default="")
            notes.add_argument("--notes-file", type=Path)
            command.add_argument("--tester", default="")
            command.add_argument("--attach", type=Path, action="append", default=[])
    tests = commands.add_parser("self-test", help="Run the simulator's own tests only, not project tests, and save readable reports.")
    tests.add_argument("--docker", action="store_true", help="Include real Docker checks; run build-runtime first.")
    tests.add_argument("--reports", type=Path, default=ROOT / "reports")
    tests.add_argument("--pattern", default="test_*.py")
    args = parser.parse_args(argv)
    try:
        if args.command == "self-test":
            result = run_tests(args.reports, docker=args.docker, pattern=args.pattern)
            print(f"Simulator self-tests: {result['state']}; executed: {result['tests_run']}; skipped: {result['counts']['skipped']}")
            print(f"Report: {Path(result['record']) / 'report.html'}")
            return 0 if result["state"] in {"passed", "passed_with_skips"} else 1
        if args.command == "build-runtime":
            result = build_runtime()
        elif args.command in {"inspect-project", "validate-profile", "create-session"}:
            result = _source_command(args)
        else:
            result = _session_command(args)
        print(json.dumps(result, indent=2))
        if isinstance(result, list):
            return 0
        if result.get("requested_action"):
            return 0 if result["requested_action"]["state"] == "completed" else 2
        if args.command == "stop-session" and result.get("state") in ACTIVE:
            return 2
        return 0 if result.get("state", result.get("status")) in {"ready", "starting", "stopped", "expired", "interrupted", "valid_profile", "needs_review", "needs_information", "built"} else 2
    except (RunnerError, OSError, ValueError) as exc:
        print(json.dumps({"state": "error", "detail": str(exc)}, indent=2))
        return 1


def _source_command(args: argparse.Namespace) -> dict:
    snapshot = load_source(args.source, repository=args.repo, ref=args.ref) if args.source or args.repo else None
    if args.command == "inspect-project":
        result = inspect_project(snapshot)
        if args.output:
            with args.output.open("x", encoding="utf-8") as stream:
                json.dump(result, stream, indent=2)
        return result
    profile = load_profile(args.profile)
    if args.command == "validate-profile":
        result = {"status": "valid_profile", "profile_digest": profile.digest,
                  "memory_mb": profile.total_memory_mb, "cpus": profile.total_cpus,
                  "install_network": profile.install_network, "session_seconds": profile.session_seconds,
                  "note": "Review images, startup/readiness, endpoints, services, data, limitations, and install networking. Validation does not prove runtime or production equivalence."}
        if snapshot:
            result.update(approval=approval_digest(profile, snapshot.files), source_digest=snapshot.digest,
                          origin=snapshot.origin, protected_files=protected_files(snapshot.files, profile))
        return result
    store = SessionStore(args.state_dir)
    result = store.create(snapshot, profile, args.approval, args.reports, memory_mb=args.host_memory_mb, cpus=args.host_cpus)
    return launch_session(store, result, wait_seconds=args.wait_seconds)


def _session_command(args: argparse.Namespace) -> dict | list[dict]:
    if not (args.state_dir / "sessions.sqlite3").is_file():
        raise RunnerError("No session store exists here. Create a session first, or select its --state-dir.")
    store = SessionStore(args.state_dir)
    if args.command == "session-status":
        result = store.status(args.id)
        return result[0] if args.id else result
    if args.command == "_supervise-session":
        return supervise_session(store, args.id)
    if args.command == "recover-session":
        return recover_session(store, args.id)
    if args.command == "stop-session":
        store.stop(args.id)
        return _wait_for_session(store, args.id, args.wait_seconds)
    payload = {}
    if args.command == "record-result":
        notes = args.notes
        if args.notes_file:
            if args.notes_file.stat().st_size > 64000:
                raise RunnerError("Notes file exceeds 64 KB.")
            notes = args.notes_file.read_text(encoding="utf-8")
        payload = {"title": args.title, "outcome": args.outcome, "notes": notes, "tester": args.tester,
                   "attachments": [str(path.resolve()) for path in args.attach]}
    kind = {"capture-evidence": "capture", "record-result": "result", "reset-session": "reset"}[args.command]
    action = store.request(args.id, kind, payload)
    return _wait_for_session(store, args.id, args.wait_seconds, action)


if __name__ == "__main__":
    raise SystemExit(main())

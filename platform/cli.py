"""Operator commands for the manual-only sandbox platform."""

import argparse
import json
import logging
import os
import sqlite3
from pathlib import Path

from platform.auth import AuthStore
from platform.controller import Controller
from platform.discovery import inspect_project, source_files
from platform.errors import RunnerError
from platform.egress import build_proxy_image
from platform.profile import load_profile
from platform.sessions import SessionStore, reap_sessions, start_session
from platform.sources import DEFAULT_GIT_HOSTS, SourceStore, read_repository, read_zip_bundle
from platform.storage import approval_digest, approved_source, default_state_root
from platform.web import WebConfig, serve


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Create temporary Docker environments for human testing. No automatic application tests or verdicts.")
    commands = parser.add_subparsers(dest="command", required=True)

    def command(name: str, help: str):
        sub = commands.add_parser(name, help=help)
        sub.add_argument("--state-root", type=Path, default=default_state_root(),
                         help="Local non-synchronized state directory; do not put SQLite under OneDrive.")
        return sub

    web = command("serve", "Run the authenticated browser portal, application gateway, and session supervisor.")
    web.add_argument("--port", type=int, default=8088)
    web.add_argument("--gateway-port", type=int, default=8089)
    web.add_argument("--public-url", help="Portal origin; use HTTPS for shared access through a reverse proxy.")
    web.add_argument("--apps-domain", default="sandbox.localhost")
    web.add_argument("--apps-port", type=int, default=8089, help="Public application port, normally 443 behind a reverse proxy.")
    web.add_argument("--workers", type=int, default=4)
    web.add_argument("--memory-mb", type=int, default=4096)
    web.add_argument("--cpus", type=float, default=4)
    web.add_argument("--git-hosts", default=",".join(DEFAULT_GIT_HOSTS))

    command("build-platform-images", "Build the platform-owned HTTP/HTTPS egress proxy.")
    user = command("create-user", "Issue a portal login token; it is displayed once and only its hash is stored.")
    user.add_argument("--name", required=True)
    user.add_argument("--rotate", action="store_true")
    revoke = command("revoke-user", "Revoke a user's login and browser grants.")
    revoke.add_argument("--name", required=True)

    intake = command("import-source", "Import a source snapshot without executing its code.")
    origin = intake.add_mutually_exclusive_group(required=True)
    origin.add_argument("--zip", type=Path)
    origin.add_argument("--repo")
    origin.add_argument("--source", type=Path)
    intake.add_argument("--user", required=True, help="Portal user who will own the imported snapshot.")
    intake.add_argument("--ref", default="main")
    intake.add_argument("--git-username", default="")
    intake.add_argument("--git-hosts", default=",".join(DEFAULT_GIT_HOSTS))
    inspect = command("inspect-project", "Inventory source files without selecting runtimes, images, or services.")
    inspect.add_argument("--source", required=True, type=Path)
    inspect.add_argument("--output", type=Path)
    validate = command("validate-profile", "Validate a manual profile and its source approval.")
    validate.add_argument("--profile", required=True, type=Path)
    validate.add_argument("--source", required=True, type=Path)

    start = command("start-session", "Supervise a local manual session in the foreground.")
    start.add_argument("--source", required=True, type=Path)
    start.add_argument("--profile", required=True, type=Path)
    start.add_argument("--approval", required=True)
    start.add_argument("--ttl-seconds", type=int, help="Optional expiry; omitted environments run until stopped.")
    start.add_argument("--user", default="local")
    for action in ("session-status", "stop-session", "recover-session"):
        sub = command(action, action.replace("-", " ").capitalize() + ".")
        sub.add_argument("--id", required=action != "session-status")
    command("reap-sessions", "Recover stale sessions and request expiry; safe to run periodically as an OS service.")

    args = parser.parse_args(argv)
    root = args.state_root.resolve()
    database = root / "state.sqlite3"
    try:
        if args.command == "build-platform-images":
            print(json.dumps(build_proxy_image(), indent=2))
            return 0
        if args.command == "create-user":
            token = AuthStore(database).create_user(args.name, rotate=args.rotate)
            print(json.dumps({"user": args.name, "login_token": token,
                              "note": "Share securely with this user. The token will not be displayed again."}, indent=2))
            return 0
        if args.command == "revoke-user":
            AuthStore(database).revoke_user(args.name)
            print("User credentials and browser grants revoked.")
            return 0
        if args.command == "serve":
            config = WebConfig(args.public_url or f"http://localhost:{args.port}", args.apps_domain, args.apps_port)
            config.validate()
            logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
            controller = Controller(root, workers=args.workers, memory_mb=args.memory_mb, cpus=args.cpus,
                                    git_hosts=tuple(host.strip().lower() for host in args.git_hosts.split(",") if host.strip()))
            try:
                serve(controller, config, portal_port=args.port, gateway_port=args.gateway_port)
            finally:
                if not controller.shutdown.is_set():
                    controller.close()
            return 0
        if args.command == "inspect-project":
            result = inspect_project(args.source)
            if args.output:
                with args.output.open("x", encoding="utf-8") as stream:
                    json.dump(result, stream, indent=2)
            print(json.dumps(result, indent=2))
            return 0
        if args.command == "import-source":
            if args.zip:
                if args.zip.stat().st_size > 64 * 1024 * 1024:
                    raise RunnerError("ZIP exceeds the 64 MiB input limit.")
                files, provenance = read_zip_bundle(args.zip.read_bytes(), args.zip.name)
            elif args.repo:
                files, provenance = read_repository(
                    args.repo, args.ref, username=args.git_username, token=os.environ.get("SANDBOX_GIT_TOKEN", ""),
                    allowed_hosts=tuple(host.strip().lower() for host in args.git_hosts.split(",") if host.strip()))
            else:
                files, provenance = source_files(args.source), {"kind": "local"}
            result = SourceStore(root / "sources", database).create(args.user, files, provenance)
            print(json.dumps(result, indent=2))
            return 0
        if args.command == "validate-profile":
            profile = load_profile(args.profile)
            approval = approval_digest(profile, source_files(args.source))
            _, protected, digest = approved_source(args.source, profile, approval)
            print(json.dumps({"status": "valid_profile", "approval": approval, "source_digest": digest,
                              "profile_digest": profile.digest, "protected_files": protected,
                              "startup_order": profile.startup_order, "memory_mb": profile.total_memory_mb,
                              "cpus": profile.total_cpus, "limitations": profile.limitations}, indent=2))
            return 0
        store = SessionStore(database)
        if args.command == "start-session":
            result = start_session(source=args.source, profile=load_profile(args.profile), approval=args.approval,
                                   reports=root / "reports", store=store, ttl_seconds=args.ttl_seconds, user=args.user,
                                   on_event=lambda event: print(json.dumps(event), flush=True))
            print(json.dumps(result, indent=2))
            return 0 if result["state"] in {"stopped", "expired"} else 2
        if args.command == "session-status":
            print(json.dumps(store.status(args.id), indent=2))
            return 0
        if args.command == "stop-session":
            store.request_stop(args.id)
            print("Stop requested; diagnostics and evidence will be retained.")
            return 0
        if args.command == "recover-session":
            result = store.recover(args.id)
            print(json.dumps(result, indent=2))
            return 0 if result["state"] == "interrupted" else 2
        result = reap_sessions(store)
        print(json.dumps(result, indent=2))
        return 2 if any(item["state"] == "cleanup_failure" for item in result) else 0
    except (RunnerError, OSError, ValueError, sqlite3.Error) as exc:
        print(f"Sandbox operation failed: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

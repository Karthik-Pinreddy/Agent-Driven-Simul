"""Local state and reviewed-source helpers shared by the CLI and portal."""

import hashlib
import json
import os
import re
import sqlite3
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from platform.discovery import source_digest, source_files
from platform.environment import ExecutionFailure, protected_files
from platform.errors import RunnerError
from platform.profile import ProjectProfile
from platform.redact import redact_data


def default_state_root() -> Path:
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "SandboxRunner"
    return Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local" / "state"))) / "sandbox-runner"


def identifier(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{32}", value):
        raise RunnerError("Invalid resource ID.")
    return value


@contextmanager
def connect_database(path: Path) -> Iterator[sqlite3.Connection]:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=30)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def approval_digest(profile: ProjectProfile, files: dict[str, bytes]) -> str:
    return hashlib.sha256((profile.digest + ":" + source_digest(files)).encode()).hexdigest()


def approved_source(source: Path, profile: ProjectProfile, approval: str) -> tuple[dict[str, bytes], list[str], str]:
    files = source_files(source)
    if approval != approval_digest(profile, files):
        raise ExecutionFailure("needs_review", "The source or profile changed. Review and approve it again.")
    for app in profile.applications:
        if app.application_dir != "." and not any(name.startswith(app.application_dir + "/") for name in files):
            raise ExecutionFailure("needs_information", f"Application directory does not exist: {app.application_dir}")
    return files, protected_files(files, profile), source_digest(files)


def write_request(directory: Path, profile: ProjectProfile, payload: dict) -> None:
    (directory / "request.json").write_text(
        json.dumps(redact_data({"profile": profile.public_data, **payload}, profile.secret_values), indent=2),
        encoding="utf-8",
    )


def cleanup_session_resources(session_id: str) -> None:
    identifier(session_id)
    for listing, removal in ((["ps", "-aq"], ["rm", "-f", "-v"]),
                             (["network", "ls", "-q"], ["network", "rm"]),
                             (["image", "ls", "-q"], ["image", "rm"])):
        listed = subprocess.run(["podman", *listing, "--filter", f"label=sandbox-job={session_id}"],
                                capture_output=True, text=True, timeout=30, check=True)
        identities = sorted(set(listed.stdout.split()))
        if identities:
            subprocess.run(["podman", *removal, *identities], capture_output=True, timeout=30, check=True)

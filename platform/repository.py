"""Read-only Git intake using host credential helpers, never container credentials."""

import os
import re
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from platform.errors import RunnerError


MAX_GIT_BYTES = 256 * 1024 * 1024
MAX_ARCHIVE_BYTES = 80 * 1024 * 1024


def validate_repository(url: str, ref: str | None = None) -> str:
    if not isinstance(url, str) or any(character in url for character in "\0\r\n"):
        raise RunnerError("Provide an HTTPS or SSH Git repository URL.")
    normalized = "ssh://" + url.replace(":", "/", 1) if re.fullmatch(r"git@[A-Za-z0-9.-]+:[A-Za-z0-9_./-]+", url) else url
    try:
        parsed = urlsplit(normalized)
        valid = (parsed.scheme in {"https", "ssh"} and parsed.hostname and parsed.path not in {"", "/"}
                 and not parsed.password and not parsed.query and not parsed.fragment
                 and (parsed.scheme == "ssh" or not parsed.username))
        if parsed.port is not None and not 1 <= parsed.port <= 65535:
            valid = False
        if any(part in {".", ".."} for part in parsed.path.split("/")):
            valid = False
    except ValueError:
        valid = False
    if not valid:
        raise RunnerError("Repository URLs must use HTTPS or SSH without embedded passwords, tokens, queries, or local paths.")
    if ref is not None and (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,200}", ref) or ".." in ref):
        raise RunnerError("Use a branch, tag, or full commit hash without revision expressions.")
    return normalized


def _git(directory: Path, arguments: list[str], hooks: Path) -> bytes:
    environment = dict(os.environ)
    environment.update(GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="Never")
    environment.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes -o StrictHostKeyChecking=yes")
    command = ["git", "-c", "core.hooksPath=" + str(hooks), "-c", "core.fsmonitor=false",
               "-c", "protocol.file.allow=never", "-c", "protocol.ext.allow=never", *arguments]
    options = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
        try:
            process = subprocess.Popen(command, cwd=directory, env=environment, stdin=subprocess.DEVNULL,
                                       stdout=output, stderr=errors, **options)
        except OSError as exc:
            raise RunnerError("Git could not start. Install Git and configure host authentication before repository intake.") from exc
        deadline = time.monotonic() + 120
        waiter = threading.Event()
        failure = None
        try:
            while process.poll() is None:
                disk_bytes = sum(item.stat().st_size for item in directory.rglob("*") if item.is_file())
                if disk_bytes > MAX_GIT_BYTES or os.fstat(output.fileno()).st_size > MAX_ARCHIVE_BYTES or os.fstat(errors.fileno()).st_size > 256 * 1024:
                    failure = "Repository intake exceeded its download or output budget. Use a smaller source snapshot."
                    break
                if time.monotonic() >= deadline:
                    failure = "Repository intake timed out. Check connectivity and host Git authentication."
                    break
                waiter.wait(0.1)
        finally:
            if process.poll() is None:
                if os.name == "nt":
                    subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], capture_output=True, timeout=15, check=False)
                else:
                    os.killpg(process.pid, signal.SIGKILL)
                process.kill()
            process.wait()
        if failure:
            raise RunnerError(failure)
        if process.returncode:
            raise RunnerError("Git could not read the repository/ref. Configure read access with the host credential helper or SSH agent; do not put credentials in the URL or profile.")
        output.seek(0)
        content = output.read(MAX_ARCHIVE_BYTES + 1)
        if len(content) > MAX_ARCHIVE_BYTES:
            raise RunnerError("Repository archive exceeds the source-intake budget.")
        return content


def repository_archive(url: str, ref: str | None = None) -> tuple[bytes, dict]:
    url = validate_repository(url, ref)
    with tempfile.TemporaryDirectory(prefix="simulator-git-") as temporary:
        root = Path(temporary)
        hooks = root / "empty-hooks"
        hooks.mkdir()
        _git(root, ["init", "--quiet", "--bare", "--template=" + str(hooks), "repository.git"], hooks)
        repository = root / "repository.git"
        _git(repository, ["fetch", "--quiet", "--depth=1", "--no-tags", "--no-recurse-submodules",
                          "--filter=blob:limit=8388608", "--", url, ref or "HEAD"], hooks)
        commit = _git(repository, ["rev-parse", "--verify", "FETCH_HEAD^{commit}"], hooks).decode("ascii").strip()
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit):
            raise RunnerError("Git did not return a full commit identity.")
        archive = _git(repository, ["archive", "--format=tar", commit], hooks)
    return archive, {"kind": "repository", "url": url, "ref": ref or "HEAD", "commit": commit,
                     "authentication": "host Git credential helper or SSH agent", "submodules": "not fetched"}

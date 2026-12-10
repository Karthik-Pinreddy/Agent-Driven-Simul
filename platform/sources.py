"""Bounded ZIP and read-only HTTPS Git intake. Imported project code is never executed."""

import base64
import io
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import tarfile
import tempfile
import time
import uuid
import zipfile
from pathlib import Path, PurePosixPath
from urllib.parse import parse_qs, quote, unquote, urlsplit, urlunsplit

from platform.discovery import excluded, inspect_project, source_digest, source_files
from platform.errors import RunnerError
from platform.storage import connect_database, identifier

MAX_FILE = 8 * 1024 * 1024
MAX_SOURCE = 64 * 1024 * 1024
MAX_FILES = 10000
DEFAULT_GIT_HOSTS = ("github.com", "dev.azure.com", "gitlab.com")


def safe_path(name: str) -> str:
    if not name or "\\" in name or ":" in name or any(ord(char) < 32 for char in name):
        raise RunnerError("Archive paths must be regular relative paths.")
    path = PurePosixPath(name)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in name.rstrip("/").split("/")):
        raise RunnerError("Archive path traversal is not supported.")
    for part in path.parts:
        if part.rstrip(" .") != part or re.fullmatch(r"(?i)(con|prn|aux|nul|com[0-9]|lpt[0-9])(?:\..*)?", part):
            raise RunnerError("Archive contains a nonportable filename.")
    return str(path)


def _validate_files(files: dict[str, bytes]) -> dict[str, bytes]:
    if not files or len(files) > MAX_FILES or sum(map(len, files.values())) > MAX_SOURCE:
        raise RunnerError("Source must contain 1-10,000 files and at most 64 MiB after filtering.")
    names = set()
    for name, content in files.items():
        safe_path(name)
        if name.casefold() in names or len(content) > MAX_FILE:
            raise RunnerError("Source contains colliding names or a file larger than 8 MiB.")
        names.add(name.casefold())
        if content.startswith(b"version https://git-lfs.github.com/spec/"):
            raise RunnerError("Git LFS content is not included. Supply an export with the actual files.")
    return dict(sorted(files.items()))


def _read_zip(content: bytes) -> tuple[dict[str, bytes], str | None]:
    if len(content) > MAX_SOURCE:
        raise RunnerError("ZIP upload exceeds 64 MiB.")
    files: dict[str, bytes] = {}
    seen: set[str] = set()
    total = 0
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            members = archive.infolist()
            if len(members) > MAX_FILES:
                raise RunnerError("ZIP contains more than 10,000 entries.")
            for entry in members:
                path = safe_path(entry.orig_filename)
                mode = stat.S_IFMT(entry.external_attr >> 16)
                if mode not in (0, stat.S_IFREG, stat.S_IFDIR) or entry.flag_bits & 1:
                    raise RunnerError("ZIP links, special files, and encrypted entries are not supported.")
                if entry.is_dir():
                    continue
                if path.casefold() in seen:
                    raise RunnerError("ZIP has duplicate or case-colliding paths.")
                seen.add(path.casefold())
                total += entry.file_size
                if entry.file_size > MAX_FILE or total > MAX_SOURCE:
                    raise RunnerError("Uncompressed ZIP exceeds the source limits.")
                if not excluded(path):
                    with archive.open(entry) as stream:
                        data = stream.read(MAX_FILE + 1)
                    if len(data) != entry.file_size:
                        raise RunnerError("ZIP entry size does not match its contents.")
                    files[path] = data
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError) as exc:
        raise RunnerError(f"ZIP could not be read: {type(exc).__name__}.") from exc
    root = None
    if files:
        first = {name.split("/")[0] for name in files}
        if len(first) == 1 and all("/" in name for name in files):
            root = next(iter(first))
            files = {name.split("/", 1)[1]: value for name, value in files.items()}
    return _validate_files(files), root


def read_zip(content: bytes) -> dict[str, bytes]:
    files, _root = _read_zip(content)
    return files


def read_zip_bundle(content: bytes, filename: str) -> tuple[dict[str, bytes], dict]:
    """Read one ZIP and remember the wrapper folder name that was removed."""
    files, root = _read_zip(content)
    provenance = {"kind": "zip", "name": Path(filename).name[:200]}
    if root:
        provenance["root"] = root
    return files, provenance


def repository_link(url: str, revision: str = "", *, allowed_hosts: tuple[str, ...] = DEFAULT_GIT_HOSTS) -> tuple[str, str]:
    if not isinstance(url, str) or not isinstance(revision, str):
        raise RunnerError("Provide a repository or branch link.")
    try:
        parsed = urlsplit(url)
        valid = (parsed.scheme == "https" and parsed.hostname in allowed_hosts and not parsed.username
                 and not parsed.password and not parsed.fragment and parsed.port in (None, 443)
                 and not any(character.isspace() or ord(character) < 32 for character in url))
        query = parse_qs(parsed.query, keep_blank_values=True, strict_parsing=True)
        parts = unquote(parsed.path).strip("/").split("/")
    except ValueError as exc:
        raise RunnerError("Provide a valid repository or branch link.") from exc
    if not valid or any(part in {"", ".", ".."} or any(ord(char) < 32 for char in part) for part in parts):
        raise RunnerError("Use a repository link without credentials on an operator-approved Git host.")
    if any(len(values) != 1 for values in query.values()):
        raise RunnerError("Repository link query parameters must not be repeated.")
    linked_revision = ""
    if parsed.hostname == "github.com":
        if query or len(parts) < 2 or (len(parts) > 2 and (parts[2] != "tree" or len(parts) < 4)):
            raise RunnerError("Use a GitHub repository link or a branch link ending in /tree/branch-name.")
        if len(parts) > 2:
            linked_revision = "/".join(parts[3:])
            parts = parts[:2]
    elif "-" in parts and parts.index("-") + 1 < len(parts) and parts[parts.index("-") + 1] == "tree":
        marker = parts.index("-")
        if marker < 2 or len(parts) < marker + 3 or set(query) - {"ref_type"} or query.get("ref_type", ["heads"])[0] not in {"heads", "tags"}:
            raise RunnerError("Use a GitLab repository or branch link.")
        linked_revision = "/".join(parts[marker + 2:])
        if "ref_type" in query:
            linked_revision = "refs/" + query["ref_type"][0] + "/" + linked_revision
        parts = parts[:marker]
    elif "_git" in parts and parts.index("_git") == len(parts) - 2:
        if (set(query) - {"version", "path", "_a"} or query.get("path", ["/"])[0] != "/"
                or query.get("_a", ["contents"])[0] != "contents"):
            raise RunnerError("Use the Azure DevOps repository or branch root link, without file paths or credentials.")
        version = query.get("version", [""])[0]
        if version:
            if version[:2] not in {"GB", "GT", "GC"} or len(version) <= 2:
                raise RunnerError("The repository link contains an invalid branch, tag, or commit version.")
            linked_revision = {"GB": "refs/heads/", "GT": "refs/tags/", "GC": ""}[version[:2]] + version[2:]
    elif query:
        raise RunnerError("Repository links must not contain credentials or unsupported query parameters.")
    if revision and linked_revision and linked_revision not in {revision, "refs/heads/" + revision, "refs/tags/" + revision}:
        raise RunnerError("The explicit Git ref conflicts with the branch in the repository link.")
    resolved_revision = linked_revision or revision or "HEAD"
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}", resolved_revision) or ".." in resolved_revision:
        raise RunnerError("The repository link contains an unsupported Git ref name.")
    normalized = urlunsplit((parsed.scheme, parsed.netloc, "/" + "/".join(quote(part, safe="-._~") for part in parts), "", ""))
    return normalized, resolved_revision


def read_repository(url: str, revision: str = "", *, allowed_hosts: tuple[str, ...] = DEFAULT_GIT_HOSTS,
                    username: str = "", token: str = "") -> tuple[dict[str, bytes], dict]:
    url, revision = repository_link(url, revision, allowed_hosts=allowed_hosts)
    if not isinstance(username, str) or not isinstance(token, str):
        raise RunnerError("Repository credentials must be strings.")
    if bool(username) != bool(token) or ":" in username or any(char in username + token for char in "\r\n\0"):
        raise RunnerError("Supply both Git username and read-only token, or use the host credential manager.")
    environment = dict(os.environ)
    environment.update(GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never", GIT_LFS_SKIP_SMUDGE="1")
    if token:
        header = "Authorization: Basic " + base64.b64encode(f"{username}:{token}".encode()).decode()
        environment.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.extraHeader", GIT_CONFIG_VALUE_0=header)
    with tempfile.TemporaryDirectory(prefix="sandbox-source-") as directory:
        root = Path(directory)
        empty = root / "empty"
        empty.mkdir()
        git = ["git", "-c", f"core.hooksPath={empty}", "-c", "protocol.file.allow=never",
               "-c", "http.followRedirects=false"]
        if token:
            git += ["-c", "credential.helper="]

        def run(*args: str, output: Path | None = None) -> bytes:
            try:
                if output is not None:
                    with output.open("wb") as stream:
                        subprocess.run([*git, *args], cwd=root, env=environment, stdout=stream,
                                       stderr=subprocess.PIPE, timeout=300, check=True)
                    return b""
                return subprocess.run([*git, *args], cwd=root, env=environment, capture_output=True,
                                      timeout=300, check=True).stdout
            except (OSError, subprocess.SubprocessError) as exc:
                raise RunnerError("Read-only Git fetch failed. Check URL/ref, read permissions, credentials, and network access. Credentials are not saved.") from exc

        run("init", "--quiet", f"--template={empty}")
        run("remote", "add", "origin", url)
        run("fetch", "--quiet", "--depth=1", "--no-tags", "--no-recurse-submodules", "origin", revision)
        commit = run("rev-parse", "--verify", "FETCH_HEAD^{commit}").decode().strip()
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit):
            raise RunnerError("Git did not resolve an immutable commit.")
        tree = run("ls-tree", "-r", commit)
        if any(line.startswith(b"160000 ") for line in tree.splitlines()):
            raise RunnerError("Git submodules need an explicit complete source export; they are not fetched implicitly.")
        archive_path = root / "source.tar"
        run("archive", "--format=tar", commit, output=archive_path)
        if archive_path.stat().st_size > MAX_SOURCE + MAX_FILES * 1024:
            raise RunnerError("Repository export exceeds the source limit.")
        files = {}
        total = 0
        with tarfile.open(archive_path) as archive:
            for index, member in enumerate(archive):
                if index >= MAX_FILES:
                    raise RunnerError("Repository contains more than 10,000 entries.")
                path = safe_path(member.name)
                if member.isdir():
                    continue
                if not member.isfile():
                    raise RunnerError("Repository links and special files are not supported.")
                total += member.size
                if member.size > MAX_FILE or total > MAX_SOURCE:
                    raise RunnerError("Repository exceeds source limits.")
                if not excluded(path):
                    stream = archive.extractfile(member)
                    if stream is None:
                        raise RunnerError("Git archive entry cannot be read.")
                    with stream:
                        files[path] = stream.read(MAX_FILE + 1)
        return _validate_files(files), {"kind": "git", "url": url, "ref": revision, "commit": commit}


class SourceStore:
    def __init__(self, root: Path, database: Path):
        self.root, self.database = root.resolve(), database
        self.root.mkdir(parents=True, exist_ok=True)
        with connect_database(database) as connection:
            connection.execute("""CREATE TABLE IF NOT EXISTS sources (
                id TEXT PRIMARY KEY, owner TEXT NOT NULL, created REAL NOT NULL, metadata TEXT NOT NULL)""")

    def create(self, owner: str, files: dict[str, bytes], provenance: dict) -> dict:
        files = _validate_files({name: data for name, data in files.items() if not excluded(name)})
        source_id = uuid.uuid4().hex
        directory = self.root / source_id
        directory.mkdir()
        try:
            for name, content in files.items():
                path = directory.joinpath(*PurePosixPath(name).parts)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
            discovery = inspect_project(directory)
            candidates = [name for name in files if PurePosixPath(name).name in {"profile.json", "sandbox.json"}]
            profile = None
            for name in candidates:
                try:
                    data = json.loads(files[name])
                except (ValueError, UnicodeError):
                    continue
                if isinstance(data, dict) and data.get("schema_version") == 3:
                    profile = data
                    break
            metadata = {"source_id": source_id, "provenance": provenance, "source_digest": source_digest(files),
                        "files": len(files), "bytes": sum(map(len, files.values())),
                        "discovery": discovery, "profile": profile}
            with connect_database(self.database) as connection:
                connection.execute("INSERT INTO sources VALUES(?,?,?,?)",
                                   (source_id, owner, time.time(), json.dumps(metadata)))
            return metadata
        except (OSError, ValueError, RunnerError, sqlite3.Error):
            shutil.rmtree(directory)
            raise

    def get(self, source_id: str, owner: str, *, verify: bool = True) -> tuple[Path, dict]:
        identifier(source_id)
        with connect_database(self.database) as connection:
            row = connection.execute("SELECT metadata FROM sources WHERE id=? AND owner=?", (source_id, owner)).fetchone()
        if row is None:
            raise RunnerError("Source not found or not owned by this user.")
        metadata = json.loads(row["metadata"])
        directory = self.root / source_id
        if verify and source_digest(source_files(directory)) != metadata["source_digest"]:
            raise RunnerError("Stored source snapshot changed. Import it again before testing.")
        return directory, metadata

    def list(self, owner: str) -> list[dict]:
        with connect_database(self.database) as connection:
            rows = connection.execute("SELECT metadata FROM sources WHERE owner=? ORDER BY created DESC LIMIT 100",
                                      (owner,)).fetchall()
        return [{key: value for key, value in json.loads(row["metadata"]).items()
                 if key in {"source_id", "provenance", "files", "source_digest"}} for row in rows]

    def save_profile(self, source_id: str, owner: str, profile: dict) -> None:
        _, metadata = self.get(source_id, owner)
        metadata["profile"] = profile
        with connect_database(self.database) as connection:
            connection.execute("UPDATE sources SET metadata=? WHERE id=? AND owner=?",
                               (json.dumps(metadata), source_id, owner))

class ProjectStore:
    def __init__(self, sources: SourceStore):
        self.sources = sources
        self.database = sources.database
        with connect_database(self.database) as connection:
            connection.execute("""CREATE TABLE IF NOT EXISTS projects (
                id TEXT PRIMARY KEY, owner TEXT NOT NULL, created REAL NOT NULL,
                revision INTEGER NOT NULL, metadata TEXT NOT NULL)""")

    def create(self, owner: str, name: str, source_ids: list[str]) -> dict:
        if not isinstance(name, str) or not re.fullmatch(r"[^\x00-\x1f\x7f]{1,120}", name) or not name.strip():
            raise RunnerError("Provide a project name of 1-120 characters on one line.")
        if (not isinstance(source_ids, list) or not 1 <= len(source_ids) <= MAX_FILES
                or any(not isinstance(value, str) for value in source_ids)
                or len(set(source_ids)) != len(source_ids)):
            raise RunnerError("Import distinct sources within the combined 10,000-file project limit.")
        repositories = []
        total_files, total_bytes = 0, 0
        for source_id in source_ids:
            directory, metadata = self.sources.get(source_id, owner)
            total_files += metadata["files"]
            total_bytes += metadata["bytes"] if "bytes" in metadata else sum(map(len, source_files(directory).values()))
            if total_files > MAX_FILES or total_bytes > MAX_SOURCE:
                raise RunnerError("Combined project source exceeds 64 MiB or 10,000 files.")
            repositories.append({"repository_id": source_id, "source_id": source_id,
                                 "source_digest": metadata["source_digest"], "files": metadata["files"],
                                 "provenance": metadata["provenance"]})
        project = {"project_id": uuid.uuid4().hex, "name": name.strip(), "revision": 1,
                   "created_at": time.time(), "state": "imported", "repositories": repositories,
                   "analysis": None, "inputs": None, "plan": None, "error": None}
        with connect_database(self.database) as connection:
            connection.execute("INSERT INTO projects VALUES(?,?,?,?,?)",
                               (project["project_id"], owner, project["created_at"], 1, json.dumps(project)))
        return project

    def get(self, project_id: str, owner: str) -> dict:
        identifier(project_id)
        with connect_database(self.database) as connection:
            row = connection.execute("SELECT metadata FROM projects WHERE id=? AND owner=?",
                                     (project_id, owner)).fetchone()
        if row is None:
            raise RunnerError("Project not found or not owned by this user.")
        return json.loads(row["metadata"])

    def list(self, owner: str) -> list[dict]:
        with connect_database(self.database) as connection:
            rows = connection.execute("SELECT metadata FROM projects WHERE owner=? ORDER BY created DESC LIMIT 100",
                                      (owner,)).fetchall()
        fields = {"project_id", "name", "revision", "created_at", "state", "repositories", "error"}
        return [{key: value for key, value in json.loads(row["metadata"]).items() if key in fields} for row in rows]

    def update(self, project_id: str, owner: str, revision: int, changes: dict) -> dict:
        if type(revision) is not int or set(changes) - {"state", "analysis", "inputs", "plan", "error", "progress"}:
            raise RunnerError("Invalid project update.")
        project = self.get(project_id, owner)
        if project["revision"] != revision:
            raise RunnerError("This project changed in another request. Reload it before continuing.")
        previous_state = project.get("state")
        next_state = changes.get("state", previous_state)
        updated_at = time.time()
        project.update(changes)
        if next_state in {"analyzing", "planning", "provisioning"}:
            if next_state != previous_state:
                project["operation_started_at"] = updated_at
        else:
            project.pop("operation_started_at", None)
        project["revision"] += 1
        project["updated_at"] = updated_at
        encoded = json.dumps(project, allow_nan=False)
        if len(encoded.encode()) > 2 * 1024 * 1024:
            raise RunnerError("Project findings exceed the 2 MiB metadata limit.")
        with connect_database(self.database) as connection:
            cursor = connection.execute("UPDATE projects SET revision=?,metadata=? WHERE id=? AND owner=? AND revision=?",
                                        (project["revision"], encoded, project_id, owner, revision))
            if cursor.rowcount != 1:
                raise RunnerError("This project changed in another request. Reload it before continuing.")
        return project

    def remove(self, project_id: str, owner: str) -> None:
        identifier(project_id)
        with connect_database(self.database) as connection:
            deleted = connection.execute("DELETE FROM projects WHERE id=? AND owner=?", (project_id, owner)).rowcount
        if deleted != 1:
            raise RunnerError("Project not found or not owned by this user.")

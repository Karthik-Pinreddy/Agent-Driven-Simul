"""Bounded source snapshots from local folders, ZIP files, or read-only Git."""

import hashlib
import io
import os
import stat
import tarfile
import unicodedata
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from platform.profile import ProfileError
from platform.repository import repository_archive


MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_SOURCE_BYTES = 64 * 1024 * 1024
MAX_FILES = 10000
SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache", "reports", "dist", "obj", "target", "__macosx", ".simulator"}
RESERVED_NAMES = {"con", "prn", "aux", "nul", "conin$", "conout$", *(f"com{number}" for number in range(1, 10)), *(f"lpt{number}" for number in range(1, 10))}


@dataclass(frozen=True)
class SourceSnapshot:
    name: str
    files: dict[str, bytes]
    origin: dict

    @property
    def digest(self) -> str:
        return source_digest(self.files)


def excluded(path: str) -> bool:
    pure = PurePosixPath(path)
    name = pure.name.lower()
    return (any(part.lower() in SKIP_DIRS for part in pure.parts) or name.startswith(".env")
            or name in {".npmrc", ".pypirc", ".netrc", "id_rsa", "id_ed25519"}
            or pure.suffix.lower() in {".pem", ".key", ".pfx", ".p12"})


def safe_name(name: str) -> str:
    if not name or any(character in name for character in '\\:<>"|?*') or name.startswith("/") or any(ord(character) < 32 for character in name):
        raise ProfileError("Source paths must be regular project-relative POSIX paths.")
    if any(part in {"", ".", ".."} or part.endswith((".", " ")) or part.split(".", 1)[0].lower() in RESERVED_NAMES for part in name.split("/")):
        raise ProfileError("Source contains an unsafe or nonportable path.")
    return name


def _add_file(files: dict[str, bytes], seen: set[str], name: str, content: bytes) -> None:
    key = unicodedata.normalize("NFC", name).casefold()
    if key in seen:
        raise ProfileError("Source contains duplicate or case-colliding paths.")
    if len(content) > MAX_FILE_BYTES or len(files) >= MAX_FILES or sum(map(len, files.values())) + len(content) > MAX_SOURCE_BYTES:
        raise ProfileError("Source exceeds the limit: 8 MiB/file, 64 MiB total, or 10,000 files.")
    seen.add(key)
    files[name] = content


def source_files(root: Path) -> dict[str, bytes]:
    if root.is_symlink() or root.is_junction() or not root.is_dir():
        raise ProfileError("Source must be a regular local directory, not a link.")
    root = root.resolve()
    files: dict[str, bytes] = {}
    seen: set[str] = set()
    for directory, directories, names in os.walk(root, followlinks=False):
        directories[:] = sorted(name for name in directories if not excluded((Path(directory) / name).relative_to(root).as_posix()))
        for name in directories + sorted(names):
            candidate = Path(directory) / name
            relative = safe_name(candidate.relative_to(root).as_posix())
            if excluded(relative):
                continue
            if candidate.is_symlink() or candidate.is_junction():
                raise ProfileError("Source links are not supported.")
            if candidate.is_dir():
                continue
            if not stat.S_ISREG(candidate.stat().st_mode):
                raise ProfileError("Source contains a special file.")
            with candidate.open("rb") as stream:
                _add_file(files, seen, relative, stream.read(MAX_FILE_BYTES + 1))
    return _finish(files)


def source_digest(files: dict[str, bytes]) -> str:
    digest = hashlib.sha256()
    for name, content in sorted(files.items()):
        digest.update(name.encode("utf-8") + b"\0" + hashlib.sha256(content).digest())
    return digest.hexdigest()


def _finish(files: dict[str, bytes]) -> dict[str, bytes]:
    if not files:
        raise ProfileError("No source files remain after excluding generated files and common secret files.")
    names = {name.casefold() for name in files}
    if any(str(parent).casefold() in names for name in files for parent in PurePosixPath(name).parents if str(parent) != "."):
        raise ProfileError("A source path is used as both a file and directory.")
    return dict(sorted(files.items()))


def zip_snapshot(path: Path) -> SourceSnapshot:
    if path.is_symlink() or path.is_junction() or not path.is_file() or path.stat().st_size > MAX_SOURCE_BYTES:
        raise ProfileError("ZIP input must be a regular local file no larger than 64 MiB.")
    files: dict[str, bytes] = {}
    seen: set[str] = set()
    try:
        with zipfile.ZipFile(path) as archive:
            entries = archive.infolist()
            if len(entries) > MAX_FILES:
                raise ProfileError("ZIP input exceeds 10,000 entries.")
            for entry in entries:
                original_name = entry.orig_filename
                name = safe_name(original_name.rstrip("/") if entry.is_dir() else original_name)
                kind = stat.S_IFMT(entry.external_attr >> 16)
                if kind not in {0, stat.S_IFREG, stat.S_IFDIR} or entry.flag_bits & 1:
                    raise ProfileError("ZIP links, special files, and encrypted entries are not supported.")
                if entry.is_dir() or excluded(name):
                    continue
                if entry.file_size > MAX_FILE_BYTES or entry.file_size > max(1, entry.compress_size) * 200:
                    raise ProfileError("ZIP entry exceeds the file-size or compression-ratio budget.")
                with archive.open(entry) as stream:
                    _add_file(files, seen, name, stream.read(MAX_FILE_BYTES + 1))
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError) as exc:
        raise ProfileError("ZIP input is unreadable or uses unsupported compression.") from exc
    files = _finish(files)
    top = {name.split("/", 1)[0] for name in files}
    prefix = next(iter(top)) + "/" if len(top) == 1 and all("/" in name for name in files) else ""
    if prefix:
        files = {name[len(prefix):]: content for name, content in files.items()}
    return SourceSnapshot(path.stem, files, {"kind": "zip", "name": path.name, "removed_wrapper": prefix})


def git_snapshot(url: str, ref: str | None = None) -> SourceSnapshot:
    content, origin = repository_archive(url, ref)
    files: dict[str, bytes] = {}
    seen: set[str] = set()
    with tarfile.open(fileobj=io.BytesIO(content), mode="r:") as archive:
        count = 0
        for entry in archive:
            count += 1
            if count > MAX_FILES:
                raise ProfileError("Repository archive exceeds 10,000 entries.")
            name = safe_name(entry.name.rstrip("/"))
            if not entry.isfile() and not entry.isdir():
                raise ProfileError("Repository links and special files are not supported.")
            if entry.isdir() or excluded(name):
                continue
            if entry.size > MAX_FILE_BYTES:
                raise ProfileError("Repository file exceeds 8 MiB.")
            with archive.extractfile(entry) as stream:
                _add_file(files, seen, name, stream.read(MAX_FILE_BYTES + 1))
    name = url.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")
    return SourceSnapshot(name, _finish(files), origin)


def load_source(source: Path | None = None, *, repository: str | None = None, ref: str | None = None) -> SourceSnapshot:
    if (source is None) == (repository is None):
        raise ProfileError("Provide exactly one local source folder/ZIP or repository URL.")
    if repository is not None:
        return git_snapshot(repository, ref)
    if ref is not None:
        raise ProfileError("A repository ref cannot be used with a local source.")
    if source.suffix.lower() == ".zip":
        return zip_snapshot(source)
    return SourceSnapshot(source.name, source_files(source), {"kind": "directory", "name": source.name})
"""Read local projects without executing their scripts or importing their code."""

import hashlib
import os
import stat
from pathlib import Path, PurePosixPath

from platform.profile import ProfileError

SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache", "reports", "dist", "obj", "target"}


def is_environment_template(path: str) -> bool:
    name = PurePosixPath(path).name.casefold()
    return any(name.endswith(".env" + suffix) or name.startswith(".env.") and name.endswith(suffix)
               for suffix in (".example", ".sample", ".template"))


def excluded(path: str) -> bool:
    pure = PurePosixPath(path)
    name = pure.name.lower()
    return (any(part in SKIP_DIRS for part in pure.parts) or name.startswith(".env") and not is_environment_template(path)
            or name in {".npmrc", ".pypirc", ".netrc", "id_rsa", "id_ed25519"}
            or pure.suffix.lower() in {".pem", ".key", ".pfx", ".p12"})


def _is_link(path: Path) -> bool:
    """Symlink or Windows junction. Path.is_junction only exists on Python 3.12+."""
    if path.is_symlink():
        return True
    if hasattr(path, "is_junction"):
        return path.is_junction()
    try:
        return bool(os.lstat(path).st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    except (AttributeError, OSError):
        return False


def source_files(root: Path) -> dict[str, bytes]:
    if _is_link(root) or not root.is_dir():
        raise ProfileError("Source must be a regular local directory, not a link.")
    root = root.resolve()
    files: dict[str, bytes] = {}
    total = 0
    for directory, directories, names in os.walk(root, followlinks=False):
        directories[:] = sorted(name for name in directories if not excluded((Path(directory) / name).relative_to(root).as_posix()))
        for name in directories + sorted(names):
            candidate = Path(directory) / name
            relative = candidate.relative_to(root).as_posix()
            if excluded(relative):
                continue
            if _is_link(candidate):
                raise ProfileError(f"Source links are not supported: {relative}")
            if candidate.is_dir():
                continue
            if not stat.S_ISREG(candidate.stat().st_mode):
                raise ProfileError(f"Source contains a special file: {relative}")
            with candidate.open("rb") as stream:
                content = stream.read(8 * 1024 * 1024 + 1)
            total += len(content)
            if len(content) > 8 * 1024 * 1024 or total > 64 * 1024 * 1024 or len(files) >= 10000:
                raise ProfileError("Source exceeds the limit: 8 MiB/file, 64 MiB total, or 10,000 files.")
            files[relative] = content
    if not files:
        raise ProfileError("No source files remain after excluding generated files and common secret files.")
    return dict(sorted(files.items()))


def source_digest(files: dict[str, bytes]) -> str:
    digest = hashlib.sha256()
    for name, content in sorted(files.items()):
        digest.update(name.encode("utf-8") + b"\0" + hashlib.sha256(content).digest())
    return digest.hexdigest()


def inspect_project(root: Path) -> dict:
    files = source_files(root)
    return {"status": "awaiting_analysis", "source_digest": source_digest(files),
            "files_inspected": len(files),
            "files": [{"path": path, "bytes": len(content)} for path, content in files.items()],
            "notes": ["Source inventory only. Setup decisions require agent analysis.",
                      "No project code was executed. Common generated and secret files were excluded."]}
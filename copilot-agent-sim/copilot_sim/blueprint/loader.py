"""Read a Copilot Studio solution export (zip or extracted folder) into an in-memory file map."""
from __future__ import annotations

import io
import zipfile
from pathlib import Path

MAX_FILE_BYTES = 32 * 1024 * 1024


def _norm(name: str) -> str:
    return name.replace("\\", "/").lstrip("/")


def load_export(path: str | Path) -> dict[str, bytes]:
    """Return {relative_path: bytes} for every file in the export."""
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(p)
    files: dict[str, bytes] = {}
    if p.is_file():
        with zipfile.ZipFile(io.BytesIO(p.read_bytes())) as zf:
            for info in zf.infolist():
                if info.is_dir() or info.file_size > MAX_FILE_BYTES:
                    continue
                files[_norm(info.filename)] = zf.read(info)
    else:
        for f in p.rglob("*"):
            if f.is_file() and f.stat().st_size <= MAX_FILE_BYTES:
                files[_norm(str(f.relative_to(p)))] = f.read_bytes()
    # An export sometimes wraps everything in one top-level folder; flatten it.
    roots = {k.split("/", 1)[0] for k in files if "/" in k}
    if len(roots) == 1 and not any("/" not in k for k in files) and "solution.xml" not in files:
        root = next(iter(roots))
        files = {k[len(root) + 1:]: v for k, v in files.items()}
    if "solution.xml" not in files and not any(k.endswith("bot.xml") for k in files):
        raise ValueError("Not a Copilot Studio / Power Platform solution export: no solution.xml or bots/*/bot.xml found")
    return files


def text(files: dict[str, bytes], name: str) -> str:
    data = files[name]
    for enc in ("utf-8-sig", "utf-8", "utf-16", "cp1252"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")

"""Write required file settings into a runtime copy of a configuration file.

The uploaded snapshot is never rewritten. The platform renders the value into the copy that lives
inside the application container, after the container starts and before the start command runs.
"""

import json
import re
from pathlib import PurePosixPath

from platform.errors import RunnerError

SUPPORTED_SUFFIXES = (".json", ".properties", ".env", ".ini", ".cfg", ".conf", ".yml", ".yaml")
_KEY_SEPARATORS = re.compile(r"[:]|__")


def overlay_format(path: str) -> str | None:
    """The rendering strategy for a configuration file, or None when the platform cannot edit it safely."""
    name = PurePosixPath(path).name.casefold()
    if name.endswith(".json"):
        return "json"
    if name.endswith((".properties", ".ini", ".cfg", ".conf")) or name == ".env" or ".env." in name or name.endswith(".env"):
        return "properties"
    if name.endswith((".yml", ".yaml")):
        return "yaml"
    return None


def _nested_keys(key: str) -> list[str]:
    parts = [part for part in _KEY_SEPARATORS.split(key) if part]
    return parts or [key]


def _render_json(existing: bytes, key: str, value: str) -> bytes:
    try:
        document = json.loads(existing.decode("utf-8-sig")) if existing.strip() else {}
    except (UnicodeDecodeError, ValueError):
        raise RunnerError(f"The configuration file is not valid JSON, so {key} cannot be written into it.") from None
    if not isinstance(document, dict):
        raise RunnerError("Only a JSON object configuration file accepts an overlay value.")
    cursor = document
    parts = _nested_keys(key)
    if key in cursor and len(parts) > 1:
        parts = [key]
    for part in parts[:-1]:
        child = cursor.get(part)
        if not isinstance(child, dict):
            child = {}
            cursor[part] = child
        cursor = child
    current = cursor.get(parts[-1])
    if isinstance(current, bool):
        rendered: object = value.strip().casefold() == "true"
    elif isinstance(current, int) and not isinstance(current, bool) and re.fullmatch(r"-?\d+", value.strip()):
        rendered = int(value)
    else:
        rendered = value
    cursor[parts[-1]] = rendered
    return (json.dumps(document, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def _render_properties(existing: bytes, key: str, value: str) -> bytes:
    try:
        text = existing.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise RunnerError(f"The configuration file is not UTF-8 text, so {key} cannot be written into it.") from None
    escaped = value.replace("\\", "\\\\").replace("\n", "\\n")
    pattern = re.compile(r"^(\s*(?:export\s+)?)" + re.escape(key) + r"\s*[=:]")
    lines = text.splitlines()
    replaced = False
    for index, line in enumerate(lines):
        match = pattern.match(line)
        if match and not line.lstrip().startswith(("#", ";", "!")):
            lines[index] = f"{match.group(1)}{key}={escaped}"
            replaced = True
    if not replaced:
        lines.append(f"{key}={escaped}")
    return ("\n".join(lines) + "\n").encode("utf-8")


def _render_yaml(existing: bytes, key: str, value: str) -> bytes:
    """Flat top-level keys only. Nested YAML needs a parser the platform does not ship."""
    if ":" in key or "." in key or "__" in key:
        raise RunnerError(f"The YAML key {key} is nested. Only a top-level YAML key can be written without a YAML parser; "
                          "use the environment override the framework supports.")
    try:
        text = existing.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise RunnerError(f"The configuration file is not UTF-8 text, so {key} cannot be written into it.") from None
    quoted = json.dumps(value, ensure_ascii=False)
    pattern = re.compile(r"^" + re.escape(key) + r"\s*:")
    lines = text.splitlines()
    replaced = False
    for index, line in enumerate(lines):
        if pattern.match(line):
            lines[index] = f"{key}: {quoted}"
            replaced = True
    if not replaced:
        lines.append(f"{key}: {quoted}")
    return ("\n".join(lines) + "\n").encode("utf-8")


def render_overlay(path: str, existing: bytes, key: str, value: str) -> bytes:
    kind = overlay_format(path)
    if kind == "json":
        return _render_json(existing, key, value)
    if kind == "properties":
        return _render_properties(existing, key, value)
    if kind == "yaml":
        return _render_yaml(existing, key, value)
    raise RunnerError(f"The platform cannot write settings into {path}. Supported: JSON, properties/.env/.ini, flat YAML.")


def apply_overlays(existing: bytes, path: str, entries: list[tuple[str, str]]) -> bytes:
    content = existing
    for key, value in entries:
        content = render_overlay(path, content, key, value)
    return content


def locate_configuration_file(evidence, repository_id: str, component: dict, variable: str) -> str | None:
    """The uploaded file that declares this configuration key for the component, when one is readable."""
    roots = {citation["path"] for citation in component.get("evidence", [])}
    roots.update(entry for entry in component.get("entrypoints", []) if isinstance(entry, str))
    directory = component.get("directory") or "."
    candidates = []
    for item in evidence.summary(repository_id, roots):
        if item.get("kind") != "configuration" or item.get("variable") != variable:
            continue
        path = item["path"]
        if overlay_format(path) is None:
            continue
        inside = directory == "." or path.startswith(directory.rstrip("/") + "/")
        candidates.append((0 if inside else 1, len(path), path))
    if not candidates:
        return None
    return min(candidates)[2]

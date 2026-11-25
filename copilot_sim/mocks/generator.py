"""Generate an editable mock pack (routes + canned responses) from the Blueprint's dependencies."""
from __future__ import annotations

import json
import re
import uuid
from pathlib import Path
from typing import Any

from ..blueprint.model import Blueprint, Dependency, Route

_WORDS_RE = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+")
_EMAIL = {"email", "mail", "upn"}
_URL = {"url", "uri", "link", "href", "endpoint"}
_ID = {"id", "guid", "uuid", "key", "identifier"}
_BOOL_PREFIX = {"is", "has", "should", "can", "allow", "enable"}
_BOOL = {"success", "successful", "valid", "enabled", "flag", "active", "exists"}
_NUM = {"count", "total", "number", "num", "size", "length", "duration", "score", "amount", "age", "limit", "index", "page"}
_ARRAY = {"items", "list", "results", "records", "rows", "entries", "data", "values", "attachments"}
_NAME = {"name", "title", "subject", "label"}
_DATE = {"date", "time", "timestamp", "created", "updated", "modified", "expires", "at"}
_MESSAGE = {"message", "description", "summary", "answer", "text", "content", "comment", "body", "detail", "details"}


def _words(name: str) -> list[str]:
    return [w.lower() for w in _WORDS_RE.findall(name.replace("_", " "))]


def sample_value(name: str, schema_type: str | None = None) -> Any:
    n = name.split(".")[-1]
    words = _words(n)
    ws = set(words)
    if schema_type == "boolean" or (schema_type is None and (ws & _BOOL or (words and words[0] in _BOOL_PREFIX and len(words) > 1))):
        return True
    if schema_type in ("integer", "number") or (schema_type is None and ws & _NUM and not ws & _EMAIL and not ws & _NAME):
        return 1
    if schema_type == "array" or (schema_type is None and words and words[-1] in _ARRAY):
        return []
    if schema_type == "object":
        return {}
    if ws & _EMAIL:
        return "test.user@example.com"
    if ws & _URL:
        return f"https://example.local/{'-'.join(words)}"
    if ws & _DATE:
        return "2026-01-01T00:00:00Z"
    if ws & _ID:
        return f"{n}-{uuid.uuid5(uuid.NAMESPACE_URL, n).hex[:8]}"
    if ws & _NAME:
        return f"Sample {n}"
    if ws & _MESSAGE:
        return f"Sample {n} from the mock."
    return f"sample-{n}"


def from_schema(schema: dict[str, Any], path: str = "") -> Any:
    t = schema.get("type")
    if isinstance(t, list):
        t = next((x for x in t if x != "null"), "string")
    if t == "object" or "properties" in schema:
        return {k: from_schema(v if isinstance(v, dict) else {}, k) for k, v in (schema.get("properties") or {}).items()}
    if t == "array":
        items = schema.get("items") or {}
        return [from_schema(items if isinstance(items, dict) else {}, path)]
    if "enum" in schema and schema["enum"]:
        return schema["enum"][0]
    if "example" in schema:
        return schema["example"]
    return sample_value(path or "value", t)


def _set_path(obj: Any, parts: list[str], value: Any) -> Any:
    """Build nested structure for a path like data.[0].Country."""
    if not parts:
        return value
    head, rest = parts[0], parts[1:]
    if head.startswith("[") and head.endswith("]"):
        idx = int(head[1:-1])
        arr = obj if isinstance(obj, list) else []
        while len(arr) <= idx:
            arr.append({} if rest else None)
        arr[idx] = _set_path(arr[idx], rest, value)
        return arr
    d = obj if isinstance(obj, dict) else {}
    d[head] = _set_path(d.get(head), rest, value)
    return d


def body_from_paths(paths: list[str], base: Any = None) -> Any:
    body = base
    for p in paths:
        parts = p.split(".")
        if parts and parts[0].lower() == "error":
            # Error branches are reproduced through fault variants, not the default success body.
            continue
        leaf = parts[-1]
        if _probe(body, parts) is not None:
            continue
        body = _set_path(body, parts, sample_value(leaf))
    return body


def _probe(obj: Any, parts: list[str]) -> Any:
    for p in parts:
        if p.startswith("["):
            idx = int(p[1:-1])
            if not isinstance(obj, list) or idx >= len(obj):
                return None
            obj = obj[idx]
        else:
            if not isinstance(obj, dict) or p not in obj:
                return None
            obj = obj[p]
    return obj


def default_response(dep: Dependency, route: Route) -> dict[str, Any]:
    if dep.kind == "identity":
        body: Any = {"token_type": "Bearer", "expires_in": 3599, "ext_expires_in": 3599, "access_token": "mock-access-token"}
    elif dep.kind == "connector":
        body = {"status": "ok", "operation": route.sample_path.strip("/")}
    else:
        body = from_schema(route.response_schema) if route.response_schema else {}
    body = body_from_paths(route.response_paths, body)
    if isinstance(body, dict) and not body and dep.kind == "http":
        body = {"status": "ok", "id": str(uuid.uuid4()), "message": f"Mock response for {route.method} {route.sample_path}"}
    error_paths = [p for p in route.response_paths if p.split(".")[0].lower() == "error"]
    variants: dict[str, Any] = {
        "slow": {"status": 200, "delay_ms": 5000, "body": body},
        "server_error": {"status": 500, "delay_ms": 0, "body": {"error": {"code": "InternalError", "message": "Simulated upstream failure"}}},
        "timeout": {"status": 200, "delay_ms": 120000, "body": body},
        "unauthorized": {"status": 401, "delay_ms": 0, "body": {"error": {"code": "Unauthorized", "message": "Simulated expired token"}}},
    }
    if error_paths:
        err_body = body_from_paths([p for p in error_paths], None) or {}
        err_body = _set_path(err_body, ["error", "code"], "SIMULATED_ERROR")
        err_body = _set_path(err_body, ["error", "message"], "Simulated business error from the mock")
        variants["business_error"] = {"status": 200, "delay_ms": 0, "body": err_body}
    return {"status": 200, "delay_ms": 0, "headers": {"Content-Type": "application/json"}, "body": body, "variants": variants}


def route_id(dep: Dependency, route: Route) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", route.sample_path.lower()).strip("-") or "root"
    return f"{route.method.lower()}-{slug}"[:80]


def generate_mock_pack(bp: Blueprint) -> dict[str, Any]:
    pack: dict[str, Any] = {"version": 1, "dependencies": {}}
    for dep in bp.dependencies:
        if not dep.mockable or dep.kind in ("ai_builder", "knowledge"):
            continue
        routes = []
        for r in dep.routes:
            resp = default_response(dep, r)
            routes.append({"id": route_id(dep, r), "method": r.method, "path_pattern": r.path_pattern, "sample_path": r.sample_path,
                           "callers": r.callers, "response": {k: v for k, v in resp.items() if k != "variants"}, "variants": resp["variants"]})
        if not routes and dep.kind in ("mcp", "connector"):
            routes.append({"id": "invoke", "method": "POST", "path_pattern": "^/.*$", "sample_path": "/invoke", "callers": dep.callers,
                           "response": {"status": 200, "delay_ms": 0, "headers": {"Content-Type": "application/json"},
                                        "body": {"result": f"Simulated {dep.name} result", "tools": []}},
                           "variants": {"server_error": {"status": 500, "body": {"error": "Simulated failure"}}}})
        pack["dependencies"][dep.id] = {"name": dep.name, "base": dep.base, "kind": dep.kind, "note": dep.note, "routes": routes,
                                        "fallback": {"status": 200, "delay_ms": 0, "headers": {"Content-Type": "application/json"},
                                                     "body": {"status": "ok", "note": "unmatched route on this dependency; add it to routes.json"}}}
    return pack


def write_mock_pack(pack: dict[str, Any], mocks_dir: Path) -> list[Path]:
    mocks_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for dep_id, dep in pack["dependencies"].items():
        d = mocks_dir / dep_id
        d.mkdir(exist_ok=True)
        p = d / "routes.json"
        p.write_text(json.dumps(dep, indent=2, ensure_ascii=False), encoding="utf-8")
        written.append(p)
    (mocks_dir / "README.md").write_text(
        "# Mock pack\n\nOne folder per external dependency. Edit `routes.json` to change canned responses.\n\n"
        "- `response`: default success answer (`status`, `delay_ms`, `headers`, `body`).\n"
        "- `variants`: alternative answers you can activate at runtime with `POST /_admin/faults` "
        "or the `faults:` section of a scenario (e.g. `slow`, `server_error`, `business_error`).\n"
        "- Body templates: `{{uuid}}`, `{{now}}`, `{{request.path.N}}`, `{{request.body.<field>}}`, `{{request.query.<name>}}`.\n",
        encoding="utf-8")
    return written


def load_mock_pack(mocks_dir: Path) -> dict[str, Any]:
    pack: dict[str, Any] = {"version": 1, "dependencies": {}}
    if not mocks_dir.exists():
        return pack
    for p in sorted(mocks_dir.glob("*/routes.json")):
        try:
            pack["dependencies"][p.parent.name] = json.loads(p.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            raise ValueError(f"Invalid JSON in {p}: {e}") from e
    return pack

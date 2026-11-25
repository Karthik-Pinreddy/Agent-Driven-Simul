"""Mock registry: matches requests to the mock pack, applies faults, records a journal.

Used in-process by the flow engine and over HTTP by the mock server, so both modes behave identically.
"""
from __future__ import annotations

import json
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qs, urlparse


@dataclass
class Fault:
    id: str
    dependency: str | None = None          # dep id, or None for all
    route_id: str | None = None
    path_regex: str | None = None
    variant: str | None = None             # use a named variant from the route
    status: int | None = None
    delay_ms: int | None = None
    body: Any = None
    remaining: int | None = None           # None = until removed
    hits: int = 0

    def matches(self, dep_id: str, route: dict | None, path: str) -> bool:
        if self.dependency and self.dependency != dep_id:
            return False
        if self.route_id and (route is None or route.get("id") != self.route_id):
            return False
        if self.path_regex and not re.search(self.path_regex, path):
            return False
        if self.variant and (route is None or self.variant not in (route.get("variants") or {})):
            return False
        return self.remaining is None or self.remaining > 0


@dataclass
class MockResponse:
    status: int
    headers: dict[str, str]
    body: Any
    delay_ms: int = 0
    matched: str = ""                      # "dep/route" or "dep/fallback" or "unmapped"

    def body_bytes(self) -> bytes:
        if isinstance(self.body, (bytes, bytearray)):
            return bytes(self.body)
        if isinstance(self.body, str):
            return self.body.encode()
        return json.dumps(self.body, ensure_ascii=False).encode()

    def body_text(self) -> str:
        return self.body_bytes().decode(errors="replace")


class MockRegistry:
    def __init__(self, pack: dict[str, Any], *, sleep: bool = True):
        self.pack = pack
        self.sleep = sleep
        self.faults: dict[str, Fault] = {}
        self.journal: list[dict[str, Any]] = []
        self.max_journal = 2000
        self._lock = threading.Lock()
        self._compiled: dict[tuple[str, str], re.Pattern] = {}

    # ------------------------------------------------------------------ resolution
    def dependency_for_host(self, host: str) -> str | None:
        host = host.lower()
        for dep_id, dep in self.pack["dependencies"].items():
            base = str(dep.get("base", "")).lower()
            if base == host or dep_id == host or base.endswith(":" + host + ">"):
                return dep_id
        return None

    def resolve_url(self, url: str) -> tuple[str | None, str, dict[str, list[str]]]:
        """URL → (dep_id or None, path, query). Accepts mock://<dep-id>/path and http(s)://host/path."""
        u = urlparse(url)
        path = u.path or "/"
        query = parse_qs(u.query)
        if u.scheme == "mock":
            return (u.netloc if u.netloc in self.pack["dependencies"] else self.dependency_for_host(u.netloc)), path, query
        m = re.match(r"^/_h/([^/]+)(/.*)?$", path)
        if m:
            return (m.group(1) if m.group(1) in self.pack["dependencies"] else self.dependency_for_host(m.group(1))), m.group(2) or "/", query
        return self.dependency_for_host(u.netloc), path, query

    def _route(self, dep_id: str, method: str, path: str) -> dict | None:
        dep = self.pack["dependencies"].get(dep_id)
        if not dep:
            return None
        for route in dep.get("routes", []):
            if route.get("method", "ANY").upper() not in (method.upper(), "ANY"):
                continue
            key = (dep_id, route["path_pattern"])
            rx = self._compiled.get(key)
            if rx is None:
                rx = self._compiled[key] = re.compile(route["path_pattern"])
            if rx.search(path):
                return route
        return None

    def _route_by_path_only(self, method: str, path: str) -> tuple[str | None, dict | None]:
        for dep_id in self.pack["dependencies"]:
            r = self._route(dep_id, method, path)
            if r:
                return dep_id, r
        return None, None

    # ------------------------------------------------------------------ handling
    def handle(self, method: str, url: str, headers: dict[str, str] | None = None, body: Any = None) -> MockResponse:
        headers = headers or {}
        dep_id, path, query = self.resolve_url(url)
        route = self._route(dep_id, method, path) if dep_id else None
        if dep_id is None:
            dep_id, route = self._route_by_path_only(method, path)
        if dep_id is None:
            resp = MockResponse(502, {"Content-Type": "application/json"},
                                {"error": "unmapped_dependency", "message": f"No mock for {method} {url}. Add it to the mock pack or set its environment variable to a real URL."},
                                matched="unmapped")
        else:
            dep = self.pack["dependencies"][dep_id]
            spec = dict(route["response"]) if route else dict(dep.get("fallback") or {"status": 200, "body": {}})
            matched = f"{dep_id}/{route['id']}" if route else f"{dep_id}/fallback"
            fault_applied = None
            with self._lock:
                for f in self.faults.values():
                    if f.matches(dep_id, route, path):
                        fault_applied = f
                        f.hits += 1
                        if f.remaining is not None:
                            f.remaining -= 1
                        break
            if fault_applied:
                if fault_applied.variant and route and fault_applied.variant in (route.get("variants") or {}):
                    spec = {**spec, **route["variants"][fault_applied.variant]}
                if fault_applied.status is not None:
                    spec["status"] = fault_applied.status
                if fault_applied.delay_ms is not None:
                    spec["delay_ms"] = fault_applied.delay_ms
                if fault_applied.body is not None:
                    spec["body"] = fault_applied.body
                matched += f" +fault:{fault_applied.id}"
            req_ctx = {"path": path.strip("/").split("/"), "body": _parse_body(body), "query": {k: v[0] for k, v in query.items()}, "headers": headers}
            resp = MockResponse(int(spec.get("status", 200)), {"Content-Type": "application/json", **(spec.get("headers") or {})},
                                _render(spec.get("body"), req_ctx), int(spec.get("delay_ms", 0) or 0), matched)
        if resp.delay_ms and self.sleep:
            time.sleep(resp.delay_ms / 1000)
        self._record(method, url, dep_id, path, headers, body, resp)
        return resp

    def _record(self, method, url, dep_id, path, headers, body, resp: MockResponse) -> None:
        entry = {"id": str(uuid.uuid4()), "at": datetime.now(timezone.utc).isoformat(), "method": method, "url": url,
                 "dependency": dep_id, "path": path, "headers": {k: ("***" if k.lower() in ("authorization", "api-key", "x-api-key", "ocp-apim-subscription-key") else v) for k, v in headers.items()},
                 "request_body": _truncate(body), "status": resp.status, "matched": resp.matched, "delay_ms": resp.delay_ms,
                 "response_body": _truncate(resp.body)}
        with self._lock:
            self.journal.append(entry)
            if len(self.journal) > self.max_journal:
                del self.journal[: len(self.journal) - self.max_journal]

    # ------------------------------------------------------------------ admin
    def add_fault(self, **kwargs) -> Fault:
        f = Fault(id=kwargs.pop("id", None) or str(uuid.uuid4())[:8], **{k: v for k, v in kwargs.items() if k in Fault.__dataclass_fields__})
        with self._lock:
            self.faults[f.id] = f
        return f

    def clear_faults(self, fault_id: str | None = None) -> None:
        with self._lock:
            if fault_id:
                self.faults.pop(fault_id, None)
            else:
                self.faults.clear()

    def requests(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            return list(self.journal[-limit:])

    def clear_requests(self) -> None:
        with self._lock:
            self.journal.clear()


def _parse_body(body: Any) -> Any:
    if isinstance(body, (bytes, bytearray)):
        body = body.decode(errors="replace")
    if isinstance(body, str):
        s = body.strip()
        if s[:1] in "{[":
            try:
                return json.loads(s)
            except json.JSONDecodeError:
                return body
        if "=" in s and "&" in s:
            return {k: v[0] for k, v in parse_qs(s).items()}
    return body


def _truncate(v: Any, limit: int = 4000) -> Any:
    if isinstance(v, (bytes, bytearray)):
        v = v.decode(errors="replace")
    if isinstance(v, (dict, list)):
        s = json.dumps(v, ensure_ascii=False)
        return v if len(s) <= limit else s[:limit] + "…"
    if isinstance(v, str) and len(v) > limit:
        return v[:limit] + "…"
    return v


_TPL = re.compile(r"\{\{\s*([a-zA-Z0-9_.\-\[\]]+)\s*\}\}")


def _render(value: Any, ctx: dict[str, Any]) -> Any:
    if isinstance(value, dict):
        return {k: _render(v, ctx) for k, v in value.items()}
    if isinstance(value, list):
        return [_render(v, ctx) for v in value]
    if not isinstance(value, str) or "{{" not in value:
        return value

    def repl(m: re.Match) -> str:
        key = m.group(1)
        if key == "uuid":
            return str(uuid.uuid4())
        if key == "now":
            return datetime.now(timezone.utc).isoformat()
        if key.startswith("request."):
            cur: Any = ctx
            for part in key.split(".")[1:]:
                if isinstance(cur, list):
                    try:
                        cur = cur[int(part)]
                    except (ValueError, IndexError):
                        return ""
                elif isinstance(cur, dict):
                    cur = cur.get(part)
                else:
                    return ""
                if cur is None:
                    return ""
            return cur if isinstance(cur, str) else json.dumps(cur)
        return m.group(0)

    full = _TPL.fullmatch(value.strip())
    if full and full.group(1).startswith("request.body"):
        # Whole-value template → keep the original JSON type.
        cur: Any = ctx
        for part in full.group(1).split(".")[1:]:
            cur = cur.get(part) if isinstance(cur, dict) else None
        if cur is not None:
            return cur
    return _TPL.sub(repl, value)

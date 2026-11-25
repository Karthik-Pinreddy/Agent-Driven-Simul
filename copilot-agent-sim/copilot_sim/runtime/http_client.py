"""Outbound HTTP for flows: every call goes to the mock registry unless the target is explicitly real."""
from __future__ import annotations

import json
import time
from typing import Any
from urllib.parse import urlparse

import httpx

from ..mocks.registry import MockRegistry
from .trace import Trace


class HttpClient:
    """Routes a flow's HTTP calls.

    - `mock://<dep-id>/path`            → in-process registry (default for every dependency)
    - a host the registry knows          → registry
    - anything else                      → real HTTP only if `allow_real` (dependency switched to real), else 502
    - when `remote_mock_base` is set, registry calls are sent over HTTP to the mock container instead.
    """

    def __init__(self, registry: MockRegistry, *, allow_real: bool = False, remote_mock_base: str | None = None, timeout: float = 30.0):
        self.registry = registry
        self.allow_real = allow_real
        self.remote_mock_base = remote_mock_base.rstrip("/") if remote_mock_base else None
        self.timeout = timeout
        self._client = httpx.Client(timeout=timeout, follow_redirects=True)

    def request(self, method: str, url: str, headers: dict[str, Any] | None = None, body: Any = None,
                trace: Trace | None = None, label: str = "") -> dict[str, Any]:
        headers = {str(k): str(v) for k, v in (headers or {}).items()}
        start = time.perf_counter()
        dep_id, path, _ = self.registry.resolve_url(url)
        scheme = urlparse(url).scheme
        if dep_id is not None or scheme == "mock":
            if self.remote_mock_base:
                target = f"{self.remote_mock_base}/_h/{dep_id or urlparse(url).netloc}{path}"
                result = self._real(method, target, headers, body)
                result["via"] = "mock-http"
            else:
                resp = self.registry.handle(method, url, headers, _encode_body(body, headers))
                result = {"statusCode": resp.status, "headers": resp.headers, "body": _decode_body(resp.body_text(), resp.headers), "via": "mock", "matched": resp.matched}
        elif self.allow_real and scheme in ("http", "https"):
            result = self._real(method, url, headers, body)
            result["via"] = "real"
        else:
            result = {"statusCode": 502, "headers": {}, "via": "blocked",
                      "body": {"error": "unmapped_dependency", "message": f"{method} {url} is not mapped to a mock and real HTTP is disabled"}}
        result["duration_ms"] = round((time.perf_counter() - start) * 1000, 1)
        if trace:
            trace.http({"label": label, "method": method, "url": _redact_url(url), "status": result["statusCode"], "via": result["via"],
                        "matched": result.get("matched"), "duration_ms": result["duration_ms"]})
        return result

    def _real(self, method: str, url: str, headers: dict[str, str], body: Any) -> dict[str, Any]:
        content = _encode_body(body, headers)
        try:
            r = self._client.request(method, url, headers=headers, content=content)
            return {"statusCode": r.status_code, "headers": dict(r.headers), "body": _decode_body(r.text, dict(r.headers))}
        except httpx.HTTPError as e:
            return {"statusCode": 599, "headers": {}, "body": {"error": "http_error", "message": str(e)[:300]}}


def _encode_body(body: Any, headers: dict[str, str]) -> bytes | None:
    if body is None:
        return None
    if isinstance(body, (bytes, bytearray)):
        return bytes(body)
    if isinstance(body, str):
        return body.encode()
    headers.setdefault("Content-Type", "application/json")
    return json.dumps(body, ensure_ascii=False, default=str).encode()


def _decode_body(text: str, headers: dict[str, str]) -> Any:
    ct = next((v for k, v in headers.items() if k.lower() == "content-type"), "")
    s = text.strip()
    if "json" in ct.lower() or s[:1] in "{[":
        try:
            return json.loads(s)
        except json.JSONDecodeError:
            return text
    return text


def _redact_url(url: str) -> str:
    u = urlparse(url)
    return url if not u.query else url.split("?", 1)[0] + "?…"

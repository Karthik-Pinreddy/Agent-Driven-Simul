"""FastAPI wrapper around the MockRegistry so dependencies can also be served as a standalone container."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request, Response

from .generator import load_mock_pack
from .registry import MockRegistry


def create_mock_app(mocks_dir: Path, registry: MockRegistry | None = None) -> FastAPI:
    registry = registry or MockRegistry(load_mock_pack(mocks_dir))
    app = FastAPI(title="copilot-agent-sim mocks", docs_url=None, redoc_url=None)
    app.state.registry = registry

    @app.get("/_admin/spec")
    def spec() -> Any:
        return registry.pack

    @app.post("/_admin/reload")
    def reload() -> Any:
        registry.pack = load_mock_pack(mocks_dir)
        registry._compiled.clear()
        return {"ok": True, "dependencies": list(registry.pack["dependencies"])}

    @app.get("/_admin/faults")
    def faults() -> Any:
        return [f.__dict__ for f in registry.faults.values()]

    @app.post("/_admin/faults")
    async def add_fault(request: Request) -> Any:
        payload = await request.json()
        return registry.add_fault(**payload).__dict__

    @app.delete("/_admin/faults")
    def clear_faults(id: str | None = None) -> Any:
        registry.clear_faults(id)
        return {"ok": True}

    @app.get("/_admin/requests")
    def requests(limit: int = 100) -> Any:
        return registry.requests(limit)

    @app.delete("/_admin/requests")
    def clear_requests() -> Any:
        registry.clear_requests()
        return {"ok": True}

    @app.get("/_admin/health")
    def health() -> Any:
        return {"ok": True, "dependencies": len(registry.pack["dependencies"]), "faults": len(registry.faults)}

    @app.api_route("/{full_path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
    async def catch_all(full_path: str, request: Request) -> Response:
        body = await request.body()
        url = str(request.url)
        resp = registry.handle(request.method, url, dict(request.headers), body)
        return Response(content=resp.body_bytes(), status_code=resp.status, headers=resp.headers)

    return app

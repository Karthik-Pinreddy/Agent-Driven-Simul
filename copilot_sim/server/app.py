"""FastAPI app: upload an architecture → workspace → chat, traces, mock admin, bench. Serves the single-page UI."""
from __future__ import annotations

import json
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, Response

from ..runtime.factory import Runtime, load_runtime

STATIC = Path(__file__).parent / "static"


def create_app(workspace: str | Path | None = None, runtime: Runtime | None = None, workspaces_root: str | Path | None = None) -> FastAPI:
    app = FastAPI(title="copilot-agent-sim")
    if runtime is None and workspace is not None:
        runtime = load_runtime(workspace)
    app.state.runtime = runtime
    root = Path(workspaces_root) if workspaces_root else (Path(workspace).parent if workspace else Path("workspaces"))
    app.state.workspaces_root = root

    def rt() -> Runtime:
        if app.state.runtime is None:
            raise HTTPException(409, "no active workspace; upload an architecture or activate a workspace first")
        return app.state.runtime

    # ------------------------------------------------------------------ UI
    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        return (STATIC / "index.html").read_text(encoding="utf-8")

    @app.get("/api/info")
    def info() -> Any:
        if app.state.runtime is None:
            return {"active": False, "workspaces": _list_workspaces(root)}
        r = app.state.runtime
        bp = r.blueprint
        return {"active": True, "workspace": str(r.workspace), "workspace_name": r.workspace.name, "workspaces": _list_workspaces(root),
                "agent": bp.agent.__dict__, "provider": r.provider.name, "default_model": r.config.default_model,
                "models_in_use": bp.models_in_use(), "model_map": r.config.model_map,
                "topics": [{"id": t.id, "name": t.name, "trigger": t.trigger.kind, "phrases": t.trigger.trigger_queries[:8]} for t in bp.topics],
                "tools": [{"name": t.name, "kind": t.kind} for t in bp.tools],
                "flows": [{"id": f.id, "name": f.name} for f in bp.flows],
                "prompts": [{"id": p.id, "name": p.name, "model": p.model_type} for p in bp.prompts],
                "dependencies": [{"id": d.id, "name": d.name, "kind": d.kind, "routes": len(d.routes), "mockable": d.mockable} for d in bp.dependencies],
                "conversation_starters": bp.agent.conversation_starters, "assumptions": bp.assumptions, "limitations": bp.limitations,
                "knowledge_available": r.agent.knowledge.available,
                "intake": _intake_summary(r.workspace)}

    # ------------------------------------------------------------------ workspaces / intake
    @app.get("/api/workspaces")
    def workspaces() -> Any:
        return _list_workspaces(root)

    @app.post("/api/workspaces/{name}/activate")
    def activate(name: str) -> Any:
        ws = _workspace_path(root, name)
        app.state.runtime = load_runtime(ws)
        return {"ok": True, "workspace": name, "agent": app.state.runtime.blueprint.agent.name}

    @app.post("/api/workspaces/{name}/resynthesize")
    def resynth(name: str) -> Any:
        from ..intake import intake_result_dict, resynthesize
        ws = _workspace_path(root, name)
        if not (ws / "architecture.json").exists():
            raise HTTPException(400, "this workspace was created from an export, not a diagram; there is no architecture.json")
        result = resynthesize(ws)
        app.state.runtime = load_runtime(ws)
        return intake_result_dict(result)

    @app.get("/api/workspaces/{name}/architecture")
    def architecture(name: str) -> Any:
        ws = _workspace_path(root, name)
        p = ws / "architecture.json"
        if not p.exists():
            raise HTTPException(404, "no architecture.json in this workspace")
        return JSONResponse(content=json.loads(p.read_text(encoding="utf-8")))

    @app.put("/api/workspaces/{name}/architecture")
    async def save_architecture(name: str, request: Request) -> Any:
        from ..intake import intake_result_dict, resynthesize
        from ..intake.spec import normalize, validate
        ws = _workspace_path(root, name)
        payload = await _json(request)
        spec = normalize(payload)
        problems = validate(spec)
        if problems:
            raise HTTPException(400, "; ".join(problems))
        (ws / "architecture.json").write_text(json.dumps(spec, indent=2, ensure_ascii=False), encoding="utf-8")
        result = resynthesize(ws)
        app.state.runtime = load_runtime(ws)
        return intake_result_dict(result)

    @app.post("/api/intake")
    async def intake(files: list[UploadFile] = File(...), name: str = Form(""), notes: str = Form(""), force: bool = Form(False)) -> Any:
        from ..env import write_workspace
        from ..intake import intake_result_dict, is_solution_export, run_intake
        if not files:
            raise HTTPException(400, "upload at least one file")
        tmp = Path(tempfile.mkdtemp(prefix="cas-intake-"))
        try:
            saved: list[Path] = []
            for up in files:
                fname = Path(up.filename or "upload").name
                dest = tmp / fname
                dest.write_bytes(await up.read())
                saved.append(dest)
            ws_name = _safe_name(name) or _safe_name(saved[0].stem) or "agent"
            ws = root / ws_name
            if ws.exists() and any(ws.iterdir()) and not force:
                raise HTTPException(409, f"workspace '{ws_name}' already exists; choose another name or set force")
            if ws.exists() and force:
                shutil.rmtree(ws)
            exports = [p for p in saved if is_solution_export(p)]
            if exports:
                bp, out = write_workspace(exports[0], ws, force=True)
                app.state.runtime = load_runtime(out)
                return {"kind": "export", "workspace": str(out), "workspace_name": ws_name, "agent": bp.agent.name,
                        "summary": f"Copilot Studio export: {len(bp.topics)} topics, {len(bp.flows)} flows, {len(bp.prompts)} prompts, {len(bp.dependencies)} dependencies",
                        "assumptions": bp.assumptions, "unknowns": [], "warnings": [], "report": (out / "plan.md").read_text(encoding="utf-8")}
            provider = app.state.runtime.provider if app.state.runtime is not None else None
            if provider is None:
                from ..runtime.config import load_config
                from ..runtime.llm import make_provider
                provider = make_provider(load_config(root))
            try:
                result = run_intake(saved, ws, notes=notes, provider=provider, force=True)
            except ValueError as e:
                shutil.rmtree(ws, ignore_errors=True)
                raise HTTPException(422, str(e)) from e
            app.state.runtime = load_runtime(ws)
            return {"kind": "diagram", "workspace_name": ws_name, "agent": result.spec["agent"]["name"], **intake_result_dict(result)}
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    # ------------------------------------------------------------------ conversations
    @app.post("/api/conversations")
    async def new_conversation(request: Request) -> Any:
        payload = await _json(request)
        conv, result = rt().agent.start(user=payload.get("user"), model_override=payload.get("model_override") or {})
        return {"conversation_id": conv.id, **result.to_dict()}

    @app.post("/api/conversations/{conv_id}/messages")
    async def send(conv_id: str, request: Request) -> Any:
        payload = await _json(request)
        r = rt()
        conv = r.agent.conversations.get(conv_id)
        if conv is None:
            raise HTTPException(404, "conversation not found")
        if payload.get("model_override") is not None:
            conv.model_override = payload["model_override"] or {}
        result = r.agent.send(conv, payload.get("text", ""), payload.get("value"))
        return {"conversation_id": conv.id, **result.to_dict(), "pending": conv.pending is not None}

    @app.get("/api/conversations/{conv_id}")
    def conversation(conv_id: str) -> Any:
        conv = rt().agent.conversations.get(conv_id)
        if conv is None:
            raise HTTPException(404, "conversation not found")
        return {"id": conv.id, "user": conv.user, "global": _safe(conv.global_vars), "history": conv.history,
                "turns": conv.turns, "ended": conv.ended, "pending": conv.pending is not None, "model_override": conv.model_override}

    @app.delete("/api/conversations/{conv_id}")
    def delete_conversation(conv_id: str) -> Any:
        rt().agent.conversations.pop(conv_id, None)
        return {"ok": True}

    # ------------------------------------------------------------------ mocks admin
    @app.get("/api/mocks/spec")
    def mock_spec() -> Any:
        return rt().registry.pack

    @app.get("/api/mocks/requests")
    def mock_requests(limit: int = 100) -> Any:
        return rt().registry.requests(limit)

    @app.delete("/api/mocks/requests")
    def mock_clear_requests() -> Any:
        rt().registry.clear_requests()
        return {"ok": True}

    @app.get("/api/mocks/faults")
    def mock_faults() -> Any:
        return [f.__dict__ for f in rt().registry.faults.values()]

    @app.post("/api/mocks/faults")
    async def mock_add_fault(request: Request) -> Any:
        payload = await _json(request)
        return rt().registry.add_fault(**payload).__dict__

    @app.delete("/api/mocks/faults")
    def mock_clear_faults(id: str | None = None) -> Any:
        rt().registry.clear_faults(id)
        return {"ok": True}

    @app.post("/api/mocks/reload")
    def mock_reload() -> Any:
        from ..mocks.generator import load_mock_pack
        r = rt()
        pack = load_mock_pack(r.workspace / "mocks")
        if pack["dependencies"]:
            r.registry.pack = pack
            r.registry._compiled.clear()
        return {"ok": True, "dependencies": list(r.registry.pack["dependencies"])}

    # ------------------------------------------------------------------ blueprint / bench / misc
    @app.get("/api/blueprint")
    def blueprint() -> Any:
        return JSONResponse(content=json.loads(json.dumps(rt().blueprint.to_dict(), default=str)))

    @app.get("/api/blueprint/topics/{name}")
    def topic(name: str) -> Any:
        t = rt().blueprint.topic(name)
        if t is None:
            raise HTTPException(404, "topic not found")
        return JSONResponse(content=json.loads(json.dumps(t.__dict__, default=str)))

    @app.get("/api/scenarios")
    def scenarios() -> Any:
        d = rt().workspace / "scenarios"
        return sorted(p.name for p in d.glob("*.y*ml")) if d.exists() else []

    @app.post("/api/bench")
    async def bench(request: Request) -> Any:
        from ..scenarios.runner import load_scenarios, run_bench, write_report
        payload = await _json(request)
        r = rt()
        scen_path = r.workspace / "scenarios" / payload.get("scenario", "sample.yaml")
        if not scen_path.exists():
            raise HTTPException(404, f"scenario file {scen_path} not found")
        try:
            report = run_bench(r, load_scenarios(scen_path), variants=payload.get("variants"),
                               repeat=int(payload["repeat"]) if "repeat" in payload else None)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        jp, mp = write_report(report, r.workspace / "reports")
        return JSONResponse(content=json.loads(json.dumps({**report.to_dict(), "markdown": report.to_markdown(), "files": [str(jp), str(mp)]}, default=str)))

    @app.get("/api/health")
    def health() -> Any:
        r = app.state.runtime
        return {"ok": True, "active": r is not None, "agent": r.blueprint.agent.name if r else None, "provider": r.provider.name if r else None}

    @app.get("/static/{name}")
    def static(name: str) -> Response:
        p = STATIC / name
        if not p.exists() or not p.is_file():
            raise HTTPException(404)
        media = "text/css" if name.endswith(".css") else "application/javascript" if name.endswith(".js") else "text/plain"
        return Response(p.read_bytes(), media_type=media)

    return app


# --------------------------------------------------------------------------- helpers

def _list_workspaces(root: Path) -> list[dict[str, Any]]:
    out = []
    if not root.exists():
        return out
    for d in sorted(root.iterdir()):
        if not d.is_dir() or not ((d / "export.zip").exists() or (d / "export").exists()):
            continue
        agent = d.name
        bpj = d / "blueprint.json"
        if bpj.exists():
            try:
                agent = json.loads(bpj.read_text(encoding="utf-8"))["agent"]["name"]
            except (json.JSONDecodeError, KeyError, OSError):
                pass
        out.append({"name": d.name, "agent": agent, "from_diagram": (d / "architecture.json").exists()})
    return out


def _workspace_path(root: Path, name: str) -> Path:
    safe = _safe_name(name)
    ws = root / safe
    if not safe or not ws.exists():
        raise HTTPException(404, f"workspace '{name}' not found")
    return ws


def _safe_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.\-]+", "-", (name or "").strip()).strip("-.")[:64]


def _intake_summary(ws: Path) -> dict[str, Any] | None:
    p = ws / "intake-report.md"
    if not p.exists():
        return None
    spec_p = ws / "architecture.json"
    spec = json.loads(spec_p.read_text(encoding="utf-8")) if spec_p.exists() else {}
    return {"report": p.read_text(encoding="utf-8"), "method": (spec.get("source") or {}).get("method"),
            "assumptions": spec.get("assumptions", []), "unknowns": spec.get("unknowns", [])}


async def _json(request: Request) -> dict[str, Any]:
    try:
        body = await request.body()
        return json.loads(body) if body else {}
    except json.JSONDecodeError as e:
        raise HTTPException(400, f"invalid JSON: {e}") from e


def _safe(v: Any) -> Any:
    return json.loads(json.dumps(v, default=str))

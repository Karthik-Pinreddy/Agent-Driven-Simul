"""Assemble a runnable Agent from a workspace folder produced by `copilot-sim plan`."""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from ..blueprint import Blueprint, load_blueprint
from ..mocks.generator import generate_mock_pack, load_mock_pack
from ..mocks.registry import MockRegistry
from .agent import Agent
from .config import SimConfig, load_config
from .flow_engine import FlowEngine
from .http_client import HttpClient
from .knowledge import KnowledgeEngine
from .llm import LLMProvider, make_provider
from .mocks_bridge import ToolBridge
from .prompt_engine import PromptEngine


@dataclass
class Runtime:
    workspace: Path
    blueprint: Blueprint
    config: SimConfig
    provider: LLMProvider
    registry: MockRegistry
    agent: Agent
    parameters: dict[str, Any]


def default_parameters(bp: Blueprint) -> dict[str, Any]:
    """Environment-variable values for the simulator: URL-like → the mock dependency, others → placeholders."""
    params: dict[str, Any] = {}
    for v in bp.environment_variables:
        name = v.display_name or v.name
        dep = next((d for d in bp.dependencies if d.base == f"<param:{name}>"), None)
        if dep is not None:
            params[name] = f"mock://{dep.id}"
        elif v.current_value and not _looks_like_url(v.current_value):
            params[name] = v.current_value
        elif _looks_like_url(v.current_value or "") or any(k in name.lower() for k in ("url", "uri", "endpoint", "host")):
            params[name] = f"mock://{_slug(name)}"
        else:
            params[name] = f"sim-{_slug(name)}"
    return params


def _looks_like_url(v: str) -> bool:
    return v.startswith(("http://", "https://"))


def _slug(s: str) -> str:
    import re
    return re.sub(r"[^A-Za-z0-9]+", "-", s).strip("-").lower()


def load_runtime(workspace: str | Path, *, allow_real_http: bool | None = None, sleep_in_mocks: bool = True) -> Runtime:
    ws = Path(workspace)
    export = next((p for p in (ws / "export.zip", ws / "export") if p.exists()), None)
    if export is None:
        raise FileNotFoundError(f"{ws} has no export.zip/export folder; run `copilot-sim plan <export> -o {ws}` first")
    bp = load_blueprint(export)
    config = load_config(ws)
    pack = load_mock_pack(ws / "mocks") if (ws / "mocks").exists() else generate_mock_pack(bp)
    if not pack["dependencies"]:
        pack = generate_mock_pack(bp)
    registry = MockRegistry(pack, sleep=sleep_in_mocks)
    params = default_parameters(bp)
    pfile = ws / "parameters.json"
    if pfile.exists():
        params.update(json.loads(pfile.read_text(encoding="utf-8")))
    scripts = []
    sfile = ws / "scripted_responses.yaml"
    if sfile.exists():
        scripts = (yaml.safe_load(sfile.read_text(encoding="utf-8")) or {}).get("responses", [])
    provider = make_provider(config, scripts)
    real = allow_real_http if allow_real_http is not None else any(_looks_like_url(str(v)) for v in params.values())
    http = HttpClient(registry, allow_real=real, remote_mock_base=config.mock_base_url or None)
    prompts = PromptEngine(provider)
    flows = FlowEngine(bp, params, http, prompts)
    knowledge = KnowledgeEngine(bp, provider, ws / "knowledge")
    user = None
    ufile = ws / "user.json"
    if ufile.exists():
        user = json.loads(ufile.read_text(encoding="utf-8"))
    agent = Agent(bp, provider, flows, prompts, knowledge, ToolBridge(bp, flows), default_user=user)
    return Runtime(ws, bp, config, provider, registry, agent, params)

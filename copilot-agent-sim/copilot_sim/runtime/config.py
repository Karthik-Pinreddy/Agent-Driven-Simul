"""Runtime configuration from environment / .env."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import dotenv_values


@dataclass
class SimConfig:
    provider: str = "scripted"                      # azure_openai | openai | scripted
    azure_endpoint: str = ""
    azure_api_key: str = ""
    azure_api_version: str = "2024-10-21"
    azure_deployment: str = ""
    openai_api_key: str = ""
    openai_model: str = "gpt-4o-mini"
    model_map: dict[str, str] = field(default_factory=dict)   # Copilot Studio model id → local deployment/model
    role_models: dict[str, str] = field(default_factory=dict) # orchestrator | prompts | knowledge → deployment/model
    scripted_latency_ms: int = 0
    request_timeout_s: float = 60.0
    agent_port: int = 8080
    mock_port: int = 8090
    mock_base_url: str = ""                         # when empty, mocks run in-process

    @property
    def default_model(self) -> str:
        if self.provider == "azure_openai":
            return self.azure_deployment
        if self.provider == "openai":
            return self.openai_model
        return "scripted"

    def resolve_model(self, role: str, hint: str = "", override: dict[str, str] | None = None) -> str:
        """Pick the local model for a Copilot Studio model id (`hint`) used in a given role."""
        override = override or {}
        for key in (hint, role, "*"):
            if key and key in override:
                return override[key]
        if hint and hint in self.model_map:
            return self.model_map[hint]
        if hint and hint.lower() in {k.lower(): k for k in self.model_map}:
            return self.model_map[{k.lower(): k for k in self.model_map}[hint.lower()]]
        if role in self.role_models and self.role_models[role]:
            return self.role_models[role]
        return self.default_model


def load_config(workspace: str | Path | None = None) -> SimConfig:
    values: dict[str, str] = {}
    candidates = []
    if workspace:
        candidates.append(Path(workspace) / ".env")
    candidates.append(Path.cwd() / ".env")
    for c in candidates:
        if c.exists():
            values.update({k: v for k, v in dotenv_values(c).items() if v is not None})
    values.update({k: v for k, v in os.environ.items() if k.startswith(("SIM_", "AZURE_OPENAI_", "OPENAI_"))})

    def get(name: str, default: str = "") -> str:
        return values.get(name, default) or default

    try:
        model_map = json.loads(get("SIM_MODEL_MAP", "{}") or "{}")
    except json.JSONDecodeError:
        model_map = {}
    cfg = SimConfig(
        provider=get("SIM_LLM_PROVIDER", "scripted").lower(),
        azure_endpoint=get("AZURE_OPENAI_ENDPOINT"), azure_api_key=get("AZURE_OPENAI_API_KEY"),
        azure_api_version=get("AZURE_OPENAI_API_VERSION", "2024-10-21"), azure_deployment=get("AZURE_OPENAI_DEPLOYMENT"),
        openai_api_key=get("OPENAI_API_KEY"), openai_model=get("OPENAI_MODEL", "gpt-4o-mini"),
        model_map={str(k): str(v) for k, v in model_map.items()},
        role_models={"orchestrator": get("SIM_MODEL_ORCHESTRATOR"), "prompts": get("SIM_MODEL_PROMPTS"), "knowledge": get("SIM_MODEL_KNOWLEDGE")},
        scripted_latency_ms=int(get("SIM_SCRIPTED_LATENCY_MS", "0") or 0),
        request_timeout_s=float(get("SIM_LLM_TIMEOUT_S", "60") or 60),
        agent_port=int(get("SIM_AGENT_PORT", "8080") or 8080), mock_port=int(get("SIM_MOCK_PORT", "8090") or 8090),
        mock_base_url=get("SIM_MOCK_BASE_URL"))
    if cfg.provider == "azure_openai" and not (cfg.azure_endpoint and cfg.azure_api_key and cfg.azure_deployment):
        cfg.provider = "scripted"
        cfg.role_models["_fallback_reason"] = "azure_openai selected but AZURE_OPENAI_ENDPOINT/API_KEY/DEPLOYMENT missing; using scripted model"
    if cfg.provider == "openai" and not cfg.openai_api_key:
        cfg.provider = "scripted"
        cfg.role_models["_fallback_reason"] = "openai selected but OPENAI_API_KEY missing; using scripted model"
    return cfg

"""Runtime configuration from environment / .env."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import dotenv_values


REAL_PROVIDERS = ("azure_openai", "openai", "anthropic_foundry")


@dataclass
class SimConfig:
    provider: str = "scripted"                      # azure_openai | openai | anthropic_foundry | multi | scripted
    azure_endpoint: str = ""
    azure_api_key: str = field(default="", repr=False)
    azure_api_version: str = "2024-10-21"
    azure_deployment: str = ""
    openai_api_key: str = field(default="", repr=False)
    openai_model: str = "gpt-4o-mini"
    foundry_base_url: str = ""
    foundry_resource: str = ""
    foundry_api_key: str = field(default="", repr=False)
    foundry_model: str = ""
    model_map: dict[str, str] = field(default_factory=dict)   # Copilot Studio model id → local deployment/model
    role_models: dict[str, str] = field(default_factory=dict) # orchestrator | prompts | knowledge → deployment/model
    scripted_latency_ms: int = 0
    capture_prompt_outputs: bool = False
    request_timeout_s: float = 60.0
    agent_port: int = 8080
    mock_port: int = 8090
    mock_base_url: str = ""                         # when empty, mocks run in-process

    primary_provider: str = "azure_openai"          # provider used by `multi` for unprefixed model names

    def provider_default_model(self, provider: str) -> str:
        return {"azure_openai": self.azure_deployment, "openai": self.openai_model, "anthropic_foundry": self.foundry_model}.get(provider, "scripted")

    def missing_credentials(self, provider: str) -> str | None:
        if provider == "azure_openai" and not (self.azure_endpoint and self.azure_api_key and self.azure_deployment):
            return "azure_openai requires AZURE_OPENAI_ENDPOINT, AZURE_OPENAI_API_KEY and AZURE_OPENAI_DEPLOYMENT"
        if provider == "openai" and not self.openai_api_key:
            return "openai requires OPENAI_API_KEY"
        if provider == "anthropic_foundry" and not (self.foundry_api_key and self.foundry_model and (self.foundry_base_url or self.foundry_resource)):
            return "anthropic_foundry requires ANTHROPIC_FOUNDRY_API_KEY, ANTHROPIC_FOUNDRY_MODEL and ANTHROPIC_FOUNDRY_BASE_URL or ANTHROPIC_FOUNDRY_RESOURCE"
        return None

    @property
    def default_model(self) -> str:
        if self.provider == "multi":
            return f"{self.primary_provider}:{self.provider_default_model(self.primary_provider)}"
        return self.provider_default_model(self.provider)

    def resolve_model(self, role: str, hint: str = "", override: dict[str, str] | None = None, label: str = "") -> str:
        """Pick the local model for a Copilot Studio model id (`hint`) used in a given role."""
        override = override or {}
        for key in (label, hint, role, "*"):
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
    candidates = [Path.cwd() / ".env"]
    if workspace:
        candidates.append(Path(workspace) / ".env")
    for c in candidates:
        if c.exists():
            values.update({k: v for k, v in dotenv_values(c).items() if v})
    values.update({k: v for k, v in os.environ.items() if k.startswith(("SIM_", "AZURE_OPENAI_", "OPENAI_", "ANTHROPIC_FOUNDRY_"))})

    def get(name: str, default: str = "") -> str:
        return values.get(name, default) or default

    capture = get("SIM_CAPTURE_PROMPT_OUTPUTS", "false").lower()
    if capture not in ("true", "false"):
        raise ValueError("SIM_CAPTURE_PROMPT_OUTPUTS must be true or false")
    try:
        model_map = json.loads(get("SIM_MODEL_MAP", "{}") or "{}")
    except json.JSONDecodeError as e:
        raise ValueError(f"SIM_MODEL_MAP must be a JSON object: {e}") from e
    if not isinstance(model_map, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in model_map.items()):
        raise ValueError("SIM_MODEL_MAP must be a JSON object of model IDs to deployment names")
    cfg = SimConfig(
        provider=get("SIM_LLM_PROVIDER", "scripted").lower(),
        azure_endpoint=get("AZURE_OPENAI_ENDPOINT"), azure_api_key=get("AZURE_OPENAI_API_KEY"),
        azure_api_version=get("AZURE_OPENAI_API_VERSION", "2024-10-21"), azure_deployment=get("AZURE_OPENAI_DEPLOYMENT"),
        openai_api_key=get("OPENAI_API_KEY"), openai_model=get("OPENAI_MODEL", "gpt-4o-mini"),
        foundry_base_url=get("ANTHROPIC_FOUNDRY_BASE_URL"), foundry_resource=get("ANTHROPIC_FOUNDRY_RESOURCE"),
        foundry_api_key=get("ANTHROPIC_FOUNDRY_API_KEY"), foundry_model=get("ANTHROPIC_FOUNDRY_MODEL"),
        model_map={str(k): str(v) for k, v in model_map.items()},
        role_models={"orchestrator": get("SIM_MODEL_ORCHESTRATOR"), "prompts": get("SIM_MODEL_PROMPTS"), "knowledge": get("SIM_MODEL_KNOWLEDGE")},
        scripted_latency_ms=int(get("SIM_SCRIPTED_LATENCY_MS", "0") or 0),
        capture_prompt_outputs=capture == "true",
        request_timeout_s=float(get("SIM_LLM_TIMEOUT_S", "60") or 60),
        agent_port=int(get("SIM_AGENT_PORT", "8080") or 8080), mock_port=int(get("SIM_MOCK_PORT", "8090") or 8090),
        mock_base_url=get("SIM_MOCK_BASE_URL"))
    cfg.primary_provider = get("SIM_PRIMARY_PROVIDER", "azure_openai").lower()
    if cfg.provider not in {"scripted", "multi", *REAL_PROVIDERS}:
        raise ValueError(f"Unsupported SIM_LLM_PROVIDER: {cfg.provider}")
    if cfg.provider == "multi" and cfg.primary_provider not in REAL_PROVIDERS:
        raise ValueError(f"SIM_PRIMARY_PROVIDER must be one of {', '.join(REAL_PROVIDERS)}")
    required = cfg.primary_provider if cfg.provider == "multi" else cfg.provider
    if required in REAL_PROVIDERS:
        problem = cfg.missing_credentials(required)
        if problem:
            raise ValueError(problem)
    return cfg

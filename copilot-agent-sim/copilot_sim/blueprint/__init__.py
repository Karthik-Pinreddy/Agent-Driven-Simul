"""Blueprint construction: export → Blueprint."""
from __future__ import annotations

from pathlib import Path

from .dependencies import derive_dependencies
from .loader import load_export
from .model import Blueprint
from .parsers import (parse_agent, parse_components, parse_connection_references, parse_environment_variables,
                      parse_flows, parse_prompts)


def build_blueprint(files: dict[str, bytes]) -> Blueprint:
    agent = parse_agent(files)
    topics, tools, knowledge, notes = parse_components(files)
    flows = parse_flows(files)
    prompts = parse_prompts(files)
    bp = Blueprint(agent=agent, topics=topics, tools=tools, flows=flows, prompts=prompts, knowledge=knowledge,
                   environment_variables=parse_environment_variables(files, flows),
                   connection_references=parse_connection_references(files), source_files=sorted(files))
    bp.dependencies = derive_dependencies(bp)
    bp.limitations.extend(notes)
    bp.assumptions.extend(_assumptions(bp))
    bp.limitations.extend(_limitations(bp))
    return bp


def load_blueprint(path: str | Path) -> Blueprint:
    return build_blueprint(load_export(path))


def _assumptions(bp: Blueprint) -> list[str]:
    out = []
    if bp.agent.authentication_mode != "none":
        out.append("Authentication is simulated: every conversation runs as a signed-in test user (System.User.*) whose "
                   "profile is configurable in the workspace; no Entra ID sign-in happens.")
    for v in bp.environment_variables:
        if v.current_value is None:
            out.append(f"Environment variable {v.display_name or v.name} has no value in the export; "
                       f"the simulator points URL-like variables at the mock server and others at placeholders.")
    unresolved = [d for d in bp.dependencies if d.base in ("<unknown>", "<dynamic-host>")]
    for d in unresolved:
        out.append(f"Dependency '{d.name}' has a dynamically built URL; it is routed to the mock server by path only.")
    if bp.prompts:
        models = sorted({p.model_type for p in bp.prompts if p.model_type})
        out.append(f"AI Builder prompts reference Copilot Studio model ids {models}; map them to local deployments with SIM_MODEL_MAP.")
    if bp.agent.model_hint:
        out.append(f"Agent orchestration model id '{bp.agent.model_hint}' is mapped through SIM_MODEL_MAP (default: the default deployment).")
    return out


def _limitations(bp: Blueprint) -> list[str]:
    out = ["Microsoft's Copilot Studio harness (system prompts, content moderation, orchestration overhead) is not reproduced; "
           "compare latencies relatively, not absolutely."]
    kinds = {k for t in bp.topics for k in t.node_kinds}
    if "AdaptiveCardPrompt" in kinds or "AdaptiveCardTemplate" in kinds:
        out.append("Adaptive Cards are rendered as JSON in the chat page; card inputs are submitted as JSON objects.")
    if "OAuthInput" in kinds or bp.agent.authentication_mode != "none":
        out.append("OAuthInput and sign-in topics succeed immediately with the simulated user.")
    if any(d.kind == "mcp" for d in bp.dependencies):
        out.append("MCP servers are simulated with a canned tool list; real MCP semantics are not reproduced.")
    if any(d.kind == "knowledge" and d.base == "unknown" for d in bp.dependencies):
        out.append("Knowledge sources connected in the tenant (SharePoint, Dataverse, websites) are not part of the export.")
    if any(f.trigger_kind not in ("Skills", "Http", "Request", "Manual") for f in bp.flows):
        out.append("Flows with non-request triggers are only invoked when a topic or tool calls them.")
    return out

"""Turn intake inputs (graphs, text, images) into an ArchitectureSpec.

Two strategies: a vision/text LLM extraction (preferred; required for images), and a deterministic
heuristic over the parsed graph for fully offline runs with draw.io / Visio / Mermaid inputs.
"""
from __future__ import annotations

import json
import re
from typing import Any

from ..runtime.llm import LLMProvider
from .diagram import Graph, IntakeInput, dumps_graph, image_data_url
from .spec import SPEC_SCHEMA_DOC, clean_label, extract_model_name, guess_node_role, guess_system_kind, normalize, validate

EXTRACTION_SYSTEM = """You are an architect reverse-engineering a Microsoft Copilot Studio agent from an architecture diagram and notes.
Produce ONE JSON object matching this schema exactly (omit nothing; use empty lists/strings when unknown):
%s

Rules:
- Every box/actor in the diagram must appear once: as the agent, a channel, a topic, a flow (Power Automate), a prompt (AI Builder / LLM prompt),
  a system (external API, database, CRM, HRIS, identity provider, MCP server, connector) or a knowledge source.
- Edge labels like "GET /api/employee" become operations on the target system and calls inside the flow that makes them.
- If the agent calls systems without a visible flow, create one flow per system named "Call <System>" and mark it provenance "assumed".
- Infer sensible trigger phrases, prompt instructions, input/output names and response fields from labels; mark inferred items provenance "assumed".
- Put the model names you see (GPT-4o, GPT-4.1, gpt-56-ceres, Claude...) into agent.model / prompts[].model verbatim.
- List what you could not determine in "unknowns" as questions for the owning team (e.g. exact prompt text, response payloads, auth mode).
- Output JSON only.""" % SPEC_SCHEMA_DOC

_OP_RE = re.compile(r"\b(GET|POST|PUT|PATCH|DELETE)\b\s*(/\S*)?", re.I)


def extract_spec(inp: IntakeInput, provider: LLMProvider | None, *, prefer_llm: bool = True) -> dict[str, Any]:
    """Return a normalized ArchitectureSpec. Raises ValueError when nothing usable can be extracted."""
    source = {"files": [p.name for p in inp.files], "images": len(inp.images), "graphs": [len(g.nodes) for g in inp.graphs], "warnings": inp.warnings}
    llm_ok = provider is not None and getattr(provider, "name", "scripted") != "scripted"
    errors: list[str] = []
    if prefer_llm and llm_ok:
        try:
            spec = _extract_with_llm(inp, provider)
            spec["source"] = {**source, "method": "llm", "model": spec.get("source", {}).get("model")}
            problems = validate(spec)
            if not problems:
                return spec
            errors.append("LLM extraction incomplete: " + "; ".join(problems))
        except Exception as e:  # noqa: BLE001 - fall back to heuristics
            errors.append(f"LLM extraction failed: {type(e).__name__}: {e}")
    if inp.has_structure:
        spec = heuristic_spec(inp)
        spec["source"] = {**source, "method": "heuristic", "notes": errors}
        if errors:
            spec["assumptions"].insert(0, "Structured heuristics were used because the model extraction failed: " + " | ".join(errors))
        problems = validate(spec)
        if problems:
            raise ValueError("; ".join(problems))
        return spec
    names = ", ".join(p.name for p in inp.files) or "the upload"
    if inp.images and not llm_ok:
        raise ValueError(f"{names} is an image/PDF, which needs a vision-capable model to read. Either set SIM_LLM_PROVIDER=azure_openai "
                         "(or openai or anthropic_foundry) with a vision deployment in .env, or upload the diagram as draw.io (.drawio/.xml/.svg export), Visio (.vsdx) "
                         "or Mermaid (.mmd) — those are parsed offline. You can also describe the architecture in the notes with arrows, e.g. "
                         "'Agent -> Workday API: GET /api/employee'.")
    if inp.texts and not llm_ok:
        raise ValueError(f"{names} contains only free text and no arrow notation I can parse offline. Interpreting prose needs a model "
                         "(SIM_LLM_PROVIDER=azure_openai|openai|anthropic_foundry in .env). Offline options: a draw.io/Visio/Mermaid diagram, or lines like "
                         "'Topic Leave Balance -> Flow Get Profile', 'Flow Get Profile -> Workday API: GET /api/employee/{email}'.")
    raise ValueError("; ".join(errors) or f"No usable architecture input found in {names}")


# --------------------------------------------------------------------------- LLM extraction

def _extract_with_llm(inp: IntakeInput, provider: LLMProvider) -> dict[str, Any]:
    parts: list[dict[str, Any]] = []
    text_blocks = []
    for g in inp.graphs:
        if g.nodes:
            text_blocks.append(f"### Diagram structure parsed from {g.title}\n{dumps_graph(g)}")
    for name, text in inp.texts:
        if text.strip():
            text_blocks.append(f"### Notes from {name}\n{text[:12000]}")
    if inp.notes.strip():
        text_blocks.append(f"### Notes from the uploader\n{inp.notes[:8000]}")
    if not text_blocks and not inp.images:
        raise ValueError("no content to extract from")
    parts.append({"type": "text", "text": "\n\n".join(text_blocks) if text_blocks else "Extract the architecture from the attached diagram image(s)."})
    for name, mime, data in inp.images[:6]:
        parts.append({"type": "text", "text": f"Image: {name}"})
        parts.append({"type": "image_url", "image_url": {"url": image_data_url(mime, data), "detail": "high"}})
    messages = [{"role": "system", "content": EXTRACTION_SYSTEM}, {"role": "user", "content": parts}]
    result = provider.chat(messages, role="orchestrator", label="intake:extract", json_mode=True, temperature=0, max_tokens=8000)
    if result.telemetry and result.telemetry.error:
        raise RuntimeError(result.telemetry.error)
    data = result.json()
    if not isinstance(data, dict):
        raise ValueError("model did not return a JSON object")
    spec = normalize(data)
    spec["source"] = {"model": result.telemetry.model if result.telemetry else None}
    return spec


# --------------------------------------------------------------------------- heuristic extraction

def heuristic_spec(inp: IntakeInput) -> dict[str, Any]:
    nodes: dict[str, tuple[Graph, Any]] = {}
    roles: dict[str, str] = {}
    for g in inp.graphs:
        for n in g.nodes:
            if n.label:
                nodes[n.id] = (g, n)
                roles[n.id] = guess_node_role(n.label)
    edges = [(g, e) for g in inp.graphs for e in g.edges if e.source in nodes and e.target in nodes]
    raw = lambda nid: nodes[nid][1].label  # noqa: E731
    label = lambda nid: clean_label(nodes[nid][1].label)  # noqa: E731

    agent_ids = [i for i, r in roles.items() if r == "agent"]
    agent_name = label(agent_ids[0]) if agent_ids else (inp.graphs[0].title.rsplit(".", 1)[0] if inp.graphs and inp.graphs[0].title else "Copilot agent")
    agent_model = extract_model_name(raw(agent_ids[0])) if agent_ids else ""
    channels = sorted({label(i) for i, r in roles.items() if r == "channel"})
    models = sorted({extract_model_name(raw(i)) or label(i) for i, r in roles.items() if r == "model"})
    if not agent_model and models:
        agent_model = models[0]
    assumptions = ["Spec derived heuristically from node labels and edges (no model was used); review every item marked assumed."]
    unknowns = ["Exact agent instructions and topic trigger phrases", "Exact prompt text for each AI Builder prompt",
                "Request/response payloads for every external call", "Authentication mode and the sign-in experience"]

    systems: dict[str, dict[str, Any]] = {}
    for nid, role in roles.items():
        if role in ("system", "knowledge"):
            name = label(nid)
            systems.setdefault(name, {"name": name, "kind": guess_system_kind(raw(nid)), "description": raw(nid) if raw(nid) != name else "", "base_url_hint": "", "operations": [], "provenance": "diagram"})
    knowledge = [{"name": label(nid), "kind": "sharepoint" if "sharepoint" in raw(nid).lower() else "other", "description": raw(nid), "provenance": "diagram"} for nid, r in roles.items() if r == "knowledge"]

    def op_from_label(text: str, default_path: str) -> dict[str, Any]:
        m = _OP_RE.search(text or "")
        method = (m.group(1).upper() if m else "GET")
        path = (m.group(2) if m and m.group(2) else default_path)
        return {"method": method, "path": path, "description": text or "", "response_fields": []}

    flows: dict[str, dict[str, Any]] = {}
    prompts: dict[str, dict[str, Any]] = {}
    topics: dict[str, dict[str, Any]] = {}
    for nid, role in roles.items():
        if role == "flow":
            flows[label(nid)] = {"name": label(nid), "description": raw(nid), "inputs": ["userQuestion"], "outputs": ["result"], "calls": [], "prompts": [], "provenance": "diagram"}
        elif role == "prompt":
            prompts[label(nid)] = {"name": label(nid), "purpose": raw(nid), "instructions": "", "model": extract_model_name(raw(nid)) or agent_model, "inputs": ["userQuestion"], "output_format": "text", "provenance": "diagram"}
        elif role == "topic":
            topics[label(nid)] = {"name": label(nid), "description": raw(nid), "trigger_phrases": [], "steps": [], "provenance": "diagram"}

    direct_system_calls: list[tuple[str, str]] = []
    for g, e in edges:
        s_role, t_role = roles[e.source], roles[e.target]
        s_lab, t_lab = label(e.source), label(e.target)
        if t_role in ("system", "knowledge") and s_role != "channel":
            sysd = systems[t_lab]
            path = "/" + re.sub(r"[^a-z0-9]+", "-", (e.label or t_lab).lower()).strip("-")
            op = op_from_label(e.label, path)
            if not any(o["path"] == op["path"] and o["method"] == op["method"] for o in sysd["operations"]):
                sysd["operations"].append(op)
            if s_role == "flow":
                flows[s_lab]["calls"].append({"system": t_lab, "method": op["method"], "path": op["path"], "purpose": e.label or "", "response_fields": []})
            elif s_role in ("agent", "topic", "prompt"):
                direct_system_calls.append((s_lab, t_lab))
                if s_role == "topic" and t_role == "knowledge":
                    topics[s_lab]["steps"].append({"type": "search_knowledge"})
        elif t_role == "prompt" and s_role == "flow":
            flows[s_lab]["prompts"].append(t_lab)
        elif t_role == "prompt" and s_role == "topic":
            topics[s_lab]["steps"].append({"type": "call_prompt", "prompt": t_lab})
        elif t_role == "flow" and s_role == "topic":
            topics[s_lab]["steps"].append({"type": "call_flow", "flow": t_lab})
        elif t_role == "model" and s_role == "prompt":
            prompts[s_lab]["model"] = extract_model_name(raw(e.target)) or t_lab
        elif t_role == "model" and s_role in ("agent", "topic"):
            agent_model = agent_model or extract_model_name(raw(e.target)) or t_lab

    # Agent/topic → system without a flow in between: synthesize a flow per system.
    for src, sys_name in direct_system_calls:
        if systems[sys_name]["kind"] in ("knowledge", "model", "channel"):
            continue
        fname = f"Call {sys_name}"
        if fname not in flows:
            flows[fname] = {"name": fname, "description": f"Synthesized: {src} calls {sys_name} directly in the diagram", "inputs": ["userQuestion"], "outputs": ["result"],
                            "calls": [{"system": sys_name, "method": o["method"], "path": o["path"], "purpose": o["description"], "response_fields": []} for o in systems[sys_name]["operations"][:3]]
                            or [{"system": sys_name, "method": "GET", "path": "/" + re.sub(r"[^a-z0-9]+", "-", sys_name.lower()).strip("-"), "purpose": "", "response_fields": []}],
                            "prompts": [], "provenance": "assumed"}
            assumptions.append(f"Flow '{fname}' was synthesized because {src} calls {sys_name} directly in the diagram.")
        if src in topics and not any(s.get("flow") == fname for s in topics[src]["steps"]):
            topics[src]["steps"].append({"type": "call_flow", "flow": fname})

    for t in topics.values():
        if not t["steps"]:
            t["steps"].append({"type": "message", "text": f"[{t['name']}] placeholder response — define this topic's steps in architecture.json"})
            assumptions.append(f"Topic '{t['name']}' has no outgoing edges; a placeholder message was added.")

    knowledge_names = {k["name"] for k in knowledge}
    spec = {
        "agent": {"name": agent_name, "description": raw(agent_ids[0]) if agent_ids else "", "instructions": "", "model": agent_model, "orchestration": "generative",
                  "authentication": "integrated" if any(systems[s]["kind"] == "identity" for s in systems) else "none", "channels": channels, "provenance": "diagram"},
        "systems": [s for s in systems.values() if s["kind"] not in ("channel", "model") and s["name"] not in knowledge_names],
        "flows": list(flows.values()), "prompts": list(prompts.values()), "topics": list(topics.values()), "knowledge": knowledge,
        "edges": [{"from": label(e.source), "to": label(e.target), "label": e.label} for _, e in edges],
        "assumptions": assumptions, "unknowns": unknowns,
    }
    return normalize(spec)


def spec_from_json(text: str) -> dict[str, Any]:
    data = json.loads(text)
    spec = normalize(data)
    problems = validate(spec)
    if problems:
        raise ValueError("; ".join(problems))
    return spec

"""ArchitectureSpec: the reviewable, provider-neutral description of an agent extracted from a diagram.

This is deliberately simpler than a Copilot Studio export. The synthesizer turns it into one.
Every list item may carry `provenance`: "diagram" (seen in the input), "notes" (from supplied text),
"assumed" (filled in by the extractor/synthesizer) — assumptions are surfaced for the team to confirm.
"""
from __future__ import annotations

import json
import re
from typing import Any

SYSTEM_KINDS = ("http", "identity", "database", "search", "crm", "hris", "ticketing", "connector", "mcp", "knowledge", "model", "channel", "storage", "queue", "other")
STEP_TYPES = ("message", "question", "call_flow", "call_prompt", "search_knowledge", "condition", "end", "escalate")
PROVENANCE = ("diagram", "notes", "assumed")

SPEC_SCHEMA_DOC = """{
  "agent": {"name": str, "description": str, "instructions": str, "model": str, "orchestration": "generative"|"classic",
            "authentication": "none"|"manual"|"integrated", "channels": [str], "provenance": "diagram|notes|assumed"},
  "systems": [{"name": str, "kind": one of %s, "description": str, "base_url_hint": str,
               "operations": [{"method": "GET|POST|PUT|PATCH|DELETE", "path": str, "description": str, "response_fields": [str]}],
               "provenance": str}],
  "flows": [{"name": str, "description": str, "inputs": [str], "outputs": [str],
             "calls": [{"system": str, "method": str, "path": str, "purpose": str, "response_fields": [str]}],
             "prompts": [str], "provenance": str}],
  "prompts": [{"name": str, "purpose": str, "instructions": str, "model": str, "inputs": [str], "output_format": "text|json", "provenance": str}],
  "topics": [{"name": str, "description": str, "trigger_phrases": [str],
              "steps": [{"type": one of %s, "text": str, "variable": str, "entity": "string|boolean|number|email",
                         "flow": str, "prompt": str, "condition": str, "inputs": {str: str}, "outputs": {str: str}}],
              "provenance": str}],
  "knowledge": [{"name": str, "kind": "sharepoint|file|website|dataverse|search|other", "description": str, "provenance": str}],
  "edges": [{"from": str, "to": str, "label": str}],
  "assumptions": [str],
  "unknowns": [str]
}""" % (list(SYSTEM_KINDS), list(STEP_TYPES))

_IDENTITY = re.compile(r"entra|azure ad|\baad\b|oauth|login\.microsoftonline|identity|\bsso\b|token", re.I)
_KNOWLEDGE = re.compile(r"sharepoint|knowledge|document|docs|faq|wiki|\bkb\b|confluence|drupal|content", re.I)
_SEARCH = re.compile(r"search|index|\brag\b|retriev|vector|embedding|erag", re.I)
_DB = re.compile(r"cosmos|\bsql\b|database|\bdb\b|mongo|redis|table|storage|blob|dataverse|analytics|\blogs?\b|telemetry|app insights|logging", re.I)
_CRM = re.compile(r"salesforce|sfdc|dynamics|\bcrm\b|servicenow|ticket|\bcase", re.I)
_HRIS = re.compile(r"workday|successfactors|hris|hr system|peoplesoft", re.I)
_MODEL = re.compile(r"\bgpt|openai|\bllm\b|ai builder|claude|gemini|mistral|azure ai|foundry", re.I)
_CHANNEL = re.compile(r"\bteams\b|web ?chat|slack|channel|\bm365\b|microsoft 365|end user|^users?$|employees?$", re.I)
_MCP = re.compile(r"\bmcp\b", re.I)
_CONNECTOR = re.compile(r"connector|outlook|e-?mail|\bgraph\b|power automate connector", re.I)
_FLOW = re.compile(r"\bflow\b|power automate|workflow|logic app", re.I)
_PROMPT = re.compile(r"prompt|classif|summari|ai builder", re.I)
_TOPIC = re.compile(r"\btopic\b|intent|dialog", re.I)
_AGENT = re.compile(r"copilot|agent|\bbot\b|orchestrat", re.I)


def slug(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", s).strip("_") or "item"


_MODEL_NAME = re.compile(r"\b(gpt-?[0-9][\w.\-]*|o[134](?:-mini|-pro)?|claude[\w.\-]*(?: [\d.]+)?|gemini[\w.\-]*|mistral[\w.\-]*|grok[\w.\-]*|phi-?[\w.\-]*|llama[\w.\-]*)\b", re.I)
_PREFIX = re.compile(r"^\s*(topic|flow|power automate flow|cloud flow|prompt|ai builder prompt|ai prompt|tool|action|agent|copilot agent|knowledge|system|api|service)\s*[:\-–]\s*", re.I)


def extract_model_name(text: str) -> str:
    m = _MODEL_NAME.search(text or "")
    return m.group(1) if m else ""


def clean_label(label: str) -> str:
    """'Topic: Leave Balance (GPT-4o)' → 'Leave Balance'. The original label stays available as the description."""
    s = _PREFIX.sub("", label or "")
    s = re.sub(r"\s*\([^)]*\)\s*", " ", s)
    s = re.sub(r"\s*\[[^\]]*\]\s*", " ", s)
    s = _MODEL_NAME.sub("", s)
    s = re.sub(r"\s+", " ", s).strip(" -–:,")
    return s or (label or "").strip()


def guess_system_kind(name: str, description: str = "") -> str:
    text = f"{name} {description}".strip()
    if _IDENTITY.search(text):
        return "identity"
    if _MCP.search(text):
        return "mcp"
    if _MODEL.search(text) and not _HRIS.search(text):
        return "model"
    if _CHANNEL.search(text) and not (_CRM.search(text) or _HRIS.search(text) or _DB.search(text)):
        return "channel"
    if _SEARCH.search(text):
        return "search"
    if _KNOWLEDGE.search(text):
        return "knowledge"
    if _HRIS.search(text):
        return "hris"
    if _CRM.search(text):
        return "crm"
    if _DB.search(text):
        return "database"
    if _CONNECTOR.search(text):
        return "connector"
    return "http"


def guess_node_role(label: str) -> str:
    """Rough role of a diagram node: agent | channel | topic | flow | prompt | model | knowledge | system."""
    if _AGENT.search(label) and not _FLOW.search(label):
        return "agent"
    if _FLOW.search(label):
        return "flow"
    if _PROMPT.search(label) and not _HRIS.search(label):
        return "prompt"
    if _TOPIC.search(label):
        return "topic"
    kind = guess_system_kind(label)
    if kind == "channel":
        return "channel"
    if kind == "model":
        return "model"
    if kind == "knowledge":
        return "knowledge"
    return "system"


def normalize(spec: dict[str, Any]) -> dict[str, Any]:
    """Fill defaults, coerce types, de-duplicate names so the synthesizer can rely on the shape."""
    out: dict[str, Any] = {}
    agent = dict(spec.get("agent") or {})
    agent.setdefault("name", "Copilot agent")
    agent.setdefault("description", "")
    agent.setdefault("instructions", "")
    agent.setdefault("model", "")
    agent["orchestration"] = "classic" if str(agent.get("orchestration", "")).lower() == "classic" else "generative"
    agent["authentication"] = agent.get("authentication") if agent.get("authentication") in ("none", "manual", "integrated") else "none"
    agent["channels"] = [str(c) for c in (agent.get("channels") or [])]
    agent.setdefault("provenance", "diagram")
    out["agent"] = agent

    systems: list[dict[str, Any]] = []
    seen: set[str] = set()
    for s in spec.get("systems") or []:
        if isinstance(s, str):
            s = {"name": s}
        if not isinstance(s, dict) or not s.get("name"):
            continue
        name = str(s["name"]).strip()
        if name.lower() in seen:
            continue
        seen.add(name.lower())
        kind = str(s.get("kind") or "")
        if kind not in SYSTEM_KINDS:
            kind = guess_system_kind(name, str(s.get("description") or ""))
        ops = []
        for o in s.get("operations") or []:
            if isinstance(o, str):
                m = re.match(r"^\s*(GET|POST|PUT|PATCH|DELETE)?\s*(/\S*)?\s*(.*)$", o, re.I)
                ops.append({"method": (m.group(1) or "GET").upper(), "path": m.group(2) or "/" + slug(o).lower(), "description": m.group(3) or o, "response_fields": []})
            elif isinstance(o, dict):
                ops.append({"method": str(o.get("method") or "GET").upper(), "path": str(o.get("path") or "/" + slug(str(o.get("description") or "op")).lower()),
                            "description": str(o.get("description") or ""), "response_fields": [str(f) for f in (o.get("response_fields") or [])]})
        systems.append({"name": name, "kind": kind, "description": str(s.get("description") or ""), "base_url_hint": str(s.get("base_url_hint") or ""),
                        "operations": ops, "provenance": s.get("provenance") or "diagram"})
    out["systems"] = systems
    system_names = {s["name"].lower(): s["name"] for s in systems}

    prompts: list[dict[str, Any]] = []
    for p in spec.get("prompts") or []:
        if isinstance(p, str):
            p = {"name": p}
        if not isinstance(p, dict) or not p.get("name"):
            continue
        prompts.append({"name": str(p["name"]).strip(), "purpose": str(p.get("purpose") or p.get("description") or ""),
                        "instructions": str(p.get("instructions") or ""), "model": str(p.get("model") or agent.get("model") or ""),
                        "inputs": [slug(str(i)) for i in (p.get("inputs") or [])] or ["userQuestion"],
                        "output_format": "json" if str(p.get("output_format", "text")).lower() == "json" else "text",
                        "provenance": p.get("provenance") or "diagram"})
    prompt_names = {p["name"].lower(): p["name"] for p in prompts}

    flows: list[dict[str, Any]] = []
    for f in spec.get("flows") or []:
        if isinstance(f, str):
            f = {"name": f}
        if not isinstance(f, dict) or not f.get("name"):
            continue
        calls = []
        for c in f.get("calls") or []:
            if isinstance(c, str):
                c = {"system": c}
            if not isinstance(c, dict) or not c.get("system"):
                continue
            sys_name = system_names.get(str(c["system"]).lower(), str(c["system"]).strip())
            if sys_name.lower() not in system_names:
                systems.append({"name": sys_name, "kind": guess_system_kind(sys_name), "description": "", "base_url_hint": "", "operations": [], "provenance": "assumed"})
                system_names[sys_name.lower()] = sys_name
            calls.append({"system": sys_name, "method": str(c.get("method") or "GET").upper(), "path": str(c.get("path") or ""),
                          "purpose": str(c.get("purpose") or ""), "response_fields": [str(x) for x in (c.get("response_fields") or [])]})
        fprompts = []
        for pn in f.get("prompts") or []:
            key = str(pn).lower()
            if key not in prompt_names:
                prompts.append({"name": str(pn), "purpose": f"Used by flow {f['name']}", "instructions": "", "model": agent.get("model") or "",
                                "inputs": ["userQuestion"], "output_format": "text", "provenance": "assumed"})
                prompt_names[key] = str(pn)
            fprompts.append(prompt_names[key])
        flows.append({"name": str(f["name"]).strip(), "description": str(f.get("description") or ""),
                      "inputs": [slug(str(i)) for i in (f.get("inputs") or [])] or ["userQuestion"],
                      "outputs": [slug(str(o)) for o in (f.get("outputs") or [])] or ["result"],
                      "calls": calls, "prompts": fprompts, "provenance": f.get("provenance") or "diagram"})
    flow_names = {f["name"].lower(): f["name"] for f in flows}

    topics: list[dict[str, Any]] = []
    for t in spec.get("topics") or []:
        if isinstance(t, str):
            t = {"name": t}
        if not isinstance(t, dict) or not t.get("name"):
            continue
        steps = []
        for s in t.get("steps") or []:
            if isinstance(s, str):
                s = {"type": "message", "text": s}
            if not isinstance(s, dict):
                continue
            stype = str(s.get("type") or "message")
            if stype not in STEP_TYPES:
                stype = "message"
            step = {k: v for k, v in s.items() if k in ("type", "text", "variable", "entity", "flow", "prompt", "condition", "inputs", "outputs")}
            step["type"] = stype
            if stype == "call_flow" and step.get("flow"):
                step["flow"] = flow_names.get(str(step["flow"]).lower(), str(step["flow"]))
                if step["flow"].lower() not in flow_names:
                    flows.append({"name": step["flow"], "description": f"Referenced by topic {t['name']}", "inputs": ["userQuestion"], "outputs": ["result"],
                                  "calls": [], "prompts": [], "provenance": "assumed"})
                    flow_names[step["flow"].lower()] = step["flow"]
            if stype == "call_prompt" and step.get("prompt"):
                step["prompt"] = prompt_names.get(str(step["prompt"]).lower(), str(step["prompt"]))
                if step["prompt"].lower() not in prompt_names:
                    prompts.append({"name": step["prompt"], "purpose": f"Referenced by topic {t['name']}", "instructions": "", "model": agent.get("model") or "",
                                    "inputs": ["userQuestion"], "output_format": "text", "provenance": "assumed"})
                    prompt_names[step["prompt"].lower()] = step["prompt"]
            steps.append(step)
        topics.append({"name": str(t["name"]).strip(), "description": str(t.get("description") or ""),
                       "trigger_phrases": [str(x) for x in (t.get("trigger_phrases") or [])], "steps": steps, "provenance": t.get("provenance") or "diagram"})
    out["prompts"] = prompts
    out["flows"] = flows
    out["topics"] = topics
    out["knowledge"] = [{"name": str(k.get("name") if isinstance(k, dict) else k), "kind": str((k.get("kind") if isinstance(k, dict) else None) or "other"),
                         "description": str((k.get("description") if isinstance(k, dict) else "") or ""),
                         "provenance": (k.get("provenance") if isinstance(k, dict) else None) or "diagram"}
                        for k in (spec.get("knowledge") or []) if (k.get("name") if isinstance(k, dict) else k)]
    out["edges"] = [{"from": str(e.get("from", "")), "to": str(e.get("to", "")), "label": str(e.get("label") or "")} for e in (spec.get("edges") or []) if isinstance(e, dict)]
    out["assumptions"] = [str(a) for a in (spec.get("assumptions") or [])]
    out["unknowns"] = [str(u) for u in (spec.get("unknowns") or [])]
    out["source"] = spec.get("source") or {}
    return out


def validate(spec: dict[str, Any]) -> list[str]:
    problems = []
    if not spec.get("agent", {}).get("name"):
        problems.append("agent.name is missing")
    if not (spec.get("systems") or spec.get("flows") or spec.get("topics") or spec.get("knowledge")):
        problems.append("nothing to simulate: no systems, flows, topics or knowledge were found")
    for f in spec.get("flows", []):
        for c in f.get("calls", []):
            if not c.get("system"):
                problems.append(f"flow {f['name']} has a call without a system")
    return problems


def summary(spec: dict[str, Any]) -> str:
    a = spec["agent"]
    lines = [f"Agent: {a['name']} (orchestration {a['orchestration']}, model {a['model'] or 'unspecified'}, auth {a['authentication']})",
             f"Systems: {len(spec['systems'])} · Flows: {len(spec['flows'])} · Prompts: {len(spec['prompts'])} · Topics: {len(spec['topics'])} · Knowledge: {len(spec['knowledge'])}"]
    for s in spec["systems"]:
        lines.append(f"  - system {s['name']} [{s['kind']}] ops={len(s['operations'])} ({s['provenance']})")
    for f in spec["flows"]:
        lines.append(f"  - flow {f['name']}: {', '.join(c['system'] for c in f['calls']) or 'no calls'}; prompts={f['prompts']} ({f['provenance']})")
    for p in spec["prompts"]:
        lines.append(f"  - prompt {p['name']} model={p['model'] or '-'} ({p['provenance']})")
    for t in spec["topics"]:
        lines.append(f"  - topic {t['name']}: {len(t['steps'])} step(s) ({t['provenance']})")
    if spec["assumptions"]:
        lines.append("Assumptions: " + "; ".join(spec["assumptions"][:6]))
    if spec["unknowns"]:
        lines.append("Unknowns for the team: " + "; ".join(spec["unknowns"][:6]))
    return "\n".join(lines)


def dumps(spec: dict[str, Any]) -> str:
    return json.dumps(spec, indent=2, ensure_ascii=False)

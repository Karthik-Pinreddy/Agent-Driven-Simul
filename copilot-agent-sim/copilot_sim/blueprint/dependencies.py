"""Derive the external dependencies (what must be mocked) from the parsed flows, tools and knowledge."""
from __future__ import annotations

import re
from typing import Any

from .model import Blueprint, Dependency, Route

_IDENTITY_HOSTS = ("login.microsoftonline.com", "login.windows.net", "sts.windows.net")


def _slug(s: str) -> str:
    s = re.sub(r"^<(?:param|connector):(.*)>$", r"\1", s)
    s = re.sub(r"[^A-Za-z0-9]+", "-", s).strip("-").lower()
    return s or "dependency"


def _pattern(path_template: str) -> str:
    """Turn /api/x/{expr}/y into a regex that matches any value in the placeholder slots."""
    out = []
    for part in re.split(r"(\{[^}]*\})", path_template):
        if part.startswith("{"):
            out.append("[^/]+")
        else:
            out.append(re.escape(part))
    return "^" + "".join(out).rstrip("/") + "/?$"


def _sample_path(path_template: str) -> str:
    return re.sub(r"\{([^}]*)\}", lambda m: "sample-" + re.sub(r"[^A-Za-z0-9]+", "-", m.group(1)).strip("-").lower(), path_template)


def _merge_schema(a: dict | None, b: dict | None) -> dict | None:
    if not a:
        return b
    if not b:
        return a
    merged = dict(a)
    pa, pb = a.get("properties") or {}, b.get("properties") or {}
    if pa or pb:
        merged["properties"] = {**pa, **pb}
    return merged


def _group_name(base: str, paths: list[str]) -> str:
    """A readable name: the base-URL parameter plus the leading path segment ('/api/cosmos/...' → 'cosmos')."""
    if base.startswith("<param:") or base.startswith("<connector:"):
        base = base.split(":", 1)[1][:-1]
    firsts = sorted({p.strip("/").split("/")[0] for p in paths if p.strip("/")})
    return base if not firsts else f"{base}"


def derive_dependencies(bp: Blueprint) -> list[Dependency]:
    by_base: dict[str, dict[str, Any]] = {}
    for flow in bp.flows:
        for call in flow.http_calls:
            base = call.host
            entry = by_base.setdefault(base, {"routes": {}, "callers": []})
            key = (call.method, _pattern(call.path_template))
            route = entry["routes"].get(key)
            caller = f"{flow.name}:{call.action_name}"
            if route is None:
                entry["routes"][key] = Route(method=call.method, path_pattern=key[1], sample_path=_sample_path(call.path_template),
                                             response_schema=call.response_schema, response_paths=list(call.response_paths), callers=[caller])
            else:
                route.response_schema = _merge_schema(route.response_schema, call.response_schema)
                route.response_paths = sorted(set(route.response_paths) | set(call.response_paths))
                route.callers.append(caller)
            entry["callers"].append(caller)

    deps: list[Dependency] = []
    for base, entry in sorted(by_base.items()):
        routes_here = list(entry["routes"].values())
        if any(h in base for h in _IDENTITY_HOSTS) or (
                routes_here and all(re.search(r"oauth|/token$|/token/|identity|login", r.sample_path, re.I) for r in routes_here)):
            kind = "identity"
        elif base.startswith("<connector:"):
            kind = "connector"
        else:
            kind = "http"
        name = _group_name(base, [r.sample_path for r in entry["routes"].values()])
        deps.append(Dependency(
            id=_slug(base), name=name, base=base, kind=kind,
            routes=sorted(entry["routes"].values(), key=lambda r: (r.path_pattern, r.method)),
            callers=sorted(set(entry["callers"])),
            note={"identity": "OAuth token endpoint; the mock returns a fake bearer token.",
                  "connector": "Power Platform connector operation; mocked as POST /<operationId> on the mock server."}.get(kind, "")))

    # Dependencies that are not HTTP calls inside flows.
    if bp.prompts:
        deps.append(Dependency(id="ai-builder-prompts", name="AI Builder prompts", base="<ai-builder>", kind="ai_builder",
                               callers=sorted({f"{f.name}:{c.action_name}" for f in bp.flows for c in f.prompt_calls}
                                              | {f"topic:{t.name}" for t in bp.topics if "InvokeAIBuilderModelAction" in t.node_kinds}),
                               mockable=False, note="Executed with a real model through the LLM provider; this is where model latency lives."))
    for tool in bp.tools:
        if tool.kind == "McpTool":
            deps.append(Dependency(id=_slug(tool.name), name=tool.name, base=tool.connector_id or "mcp", kind="mcp",
                                   callers=["agent:orchestration"], note="MCP server simulated with a canned tool list."))
        elif tool.kind == "ConnectorTool":
            deps.append(Dependency(id=_slug(tool.name), name=tool.name, base=tool.connector_id or "connector", kind="connector",
                                   callers=["agent:orchestration"], note="Connector action simulated with canned output."))
        elif tool.kind == "IQCapability":
            deps.append(Dependency(id=_slug(tool.name), name=tool.name, base="microsoft-365", kind="connector",
                                   callers=["agent:orchestration"], note="Work IQ capability simulated with canned output."))
    for ks in bp.knowledge:
        deps.append(Dependency(id=_slug(ks.id), name=ks.name, base=ks.kind, kind="knowledge",
                               callers=["agent:generative-answers"],
                               note="Local keyword retrieval over the extracted text." if ks.content_text else "No content available; retrieval returns nothing."))
    if any("SearchAndSummarizeContent" in t.node_kinds for t in bp.topics) and not bp.knowledge:
        deps.append(Dependency(id="knowledge-sources", name="Knowledge sources (not in export)", base="unknown", kind="knowledge",
                               callers=[t.name for t in bp.topics if "SearchAndSummarizeContent" in t.node_kinds],
                               mockable=True, note="The export does not include the connected knowledge sources; supply documents in knowledge/ to ground answers."))
    return deps

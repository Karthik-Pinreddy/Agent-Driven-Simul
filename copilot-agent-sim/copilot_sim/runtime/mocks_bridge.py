"""Bridges non-topic tools (flows called as actions, MCP servers, connectors) to the flow engine and mocks."""
from __future__ import annotations

import json
from typing import Any

from ..blueprint.model import Blueprint, Tool
from .flow_engine import FlowEngine
from .trace import Trace


class ToolBridge:
    def __init__(self, blueprint: Blueprint, flows: FlowEngine):
        self.bp = blueprint
        self.flows = flows

    def invoke(self, tool: Tool, arguments: dict[str, Any], trace: Trace, model_override: dict[str, str] | None = None) -> Any:
        span = trace.start("tool", tool.name, tool_kind=tool.kind, arguments=_short(arguments))
        try:
            if tool.kind in ("TaskDialog", "WorkflowTool") and tool.flow_id:
                flow = self.bp.flow(tool.flow_id)
                if flow is None:
                    trace.warn(f"Tool {tool.name} references flow {tool.flow_id} which is not in the export")
                    return {"error": "flow_not_found"}
                inputs = self._map_inputs(tool, flow.input_schema, arguments)
                res = self.flows.run(flow, inputs, trace, model_override)
                if res.status != "Succeeded":
                    return {"error": res.status, "detail": res.error, **(res.outputs or {})}
                return res.outputs
            dep_id = _slug(tool.name)
            body = {"tool": tool.name, "operation": tool.operation_id, "arguments": arguments}
            res = self.flows.http.request("POST", f"mock://{dep_id}/invoke", {}, body, trace=trace, label=f"tool:{tool.name}")
            return res.get("body")
        finally:
            trace.end(span)

    @staticmethod
    def _map_inputs(tool: Tool, schema: dict[str, Any], arguments: dict[str, Any]) -> dict[str, Any]:
        """Orchestrator arguments arrive by display name or schema name; the flow wants schema names."""
        props = (schema.get("properties") or {})
        out: dict[str, Any] = {}
        by_display = {str(v.get("title", "")).lower(): k for k, v in props.items()}
        for ti in tool.inputs:
            by_display.setdefault(ti.display_name.lower(), ti.name)
        for k, v in arguments.items():
            key = k if k in props else by_display.get(str(k).lower(), k)
            out[key] = v
        return out


def _slug(s: str) -> str:
    import re
    return re.sub(r"[^A-Za-z0-9]+", "-", s).strip("-").lower()


def _short(v: Any, limit: int = 400) -> Any:
    s = json.dumps(v, ensure_ascii=False, default=str)
    return v if len(s) <= limit else s[:limit] + "…"

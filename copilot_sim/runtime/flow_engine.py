"""Interpreter for Power Automate (Logic Apps) flow definitions.

Executes actions honouring `runAfter` dependencies and statuses, so Try/Catch scopes, conditions,
switches, loops, variables, HTTP calls (to mocks) and AI Builder prompt calls behave like the
real service closely enough to reproduce wiring and error-handling issues.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any

from ..blueprint.model import Blueprint, Flow
from ..expr import wdl
from .http_client import HttpClient
from .prompt_engine import PromptEngine
from .trace import Trace

MAX_LOOP_ITERATIONS = 200
MAX_UNTIL_ITERATIONS = 50
MAX_WAIT_SECONDS = 2.0


class FlowTerminated(Exception):
    def __init__(self, status: str, error: dict[str, Any] | None = None):
        super().__init__(status)
        self.status = status
        self.error = error or {}


@dataclass
class FlowResult:
    flow_id: str
    flow_name: str
    status: str                                # Succeeded | Failed | Cancelled
    outputs: dict[str, Any] = field(default_factory=dict)   # Response body (what the topic receives)
    status_code: int = 200
    error: dict[str, Any] | None = None
    duration_ms: float = 0.0
    actions: list[dict[str, Any]] = field(default_factory=list)


class FlowEngine:
    def __init__(self, blueprint: Blueprint, parameters: dict[str, Any], http: HttpClient, prompts: PromptEngine):
        self.bp = blueprint
        self.parameters = parameters
        self.http = http
        self.prompts = prompts

    # ------------------------------------------------------------------ public
    def run(self, flow: Flow, inputs: dict[str, Any], trace: Trace, model_override: dict[str, str] | None = None) -> FlowResult:
        start = time.perf_counter()
        span = trace.start("flow", flow.name, inputs=_short(inputs))
        ctx = wdl.FlowContext(trigger_body=inputs, parameters=self.parameters, warn=trace.warn)
        state = _RunState(trace=trace, model_override=model_override or {})
        result = FlowResult(flow_id=flow.id, flow_name=flow.name, status="Succeeded")
        try:
            self._run_actions(flow.definition.get("actions") or {}, ctx, state)
            if state.unhandled_failures:
                result.status = "Failed"
                result.error = state.unhandled_failures[-1]
        except FlowTerminated as t:
            result.status = t.status
            result.error = t.error or None
        if state.response is not None:
            result.outputs = state.response.get("body") or {}
            result.status_code = int(state.response.get("statusCode", 200) or 200)
        result.actions = state.log
        result.duration_ms = (time.perf_counter() - start) * 1000
        trace.end(span, status=result.status, outputs=_short(result.outputs), error=result.error)
        return result

    # ------------------------------------------------------------------ scheduling
    def _run_actions(self, actions: dict[str, Any], ctx: wdl.FlowContext, state: "_RunState") -> list[dict[str, Any]]:
        """Run a block of actions in runAfter order. Returns per-action results for result()/scope status."""
        pending = dict(actions)
        done: dict[str, str] = {}
        results: list[dict[str, Any]] = []
        guard = 0
        while pending and guard < len(actions) * 4 + 8:
            guard += 1
            progressed = False
            for name in list(pending):
                action = pending[name]
                run_after = action.get("runAfter") or {}
                if not all(dep in done for dep in run_after):
                    if any(dep not in actions for dep in run_after):
                        done[name] = "Skipped"
                        pending.pop(name)
                        progressed = True
                    continue
                allowed = all(done[dep] in [s.title() for s in statuses] or done[dep] in statuses for dep, statuses in run_after.items())
                pending.pop(name)
                progressed = True
                if not allowed:
                    done[name] = "Skipped"
                    ctx.results[name] = {"status": "Skipped"}
                    results.append({"name": name, "status": "Skipped"})
                    continue
                status, error = self._run_action(name, action, ctx, state)
                done[name] = status
                results.append({"name": name, "status": status, "error": error})
            if not progressed:
                break
        # Failures count as unhandled unless a dependant with a Failed/TimedOut runAfter executed.
        for r in results:
            if r["status"] in ("Failed", "TimedOut"):
                handled = any(r["name"] in (a.get("runAfter") or {}) and any(s.lower() in ("failed", "timedout")
                              for s in (a.get("runAfter") or {}).get(r["name"], [])) and done.get(n) not in (None, "Skipped")
                              for n, a in actions.items())
                if not handled:
                    state.unhandled_failures.append({"action": r["name"], **(r.get("error") or {})})
        return results

    def _run_action(self, name: str, action: dict[str, Any], ctx: wdl.FlowContext, state: "_RunState") -> tuple[str, dict | None]:
        atype = str(action.get("type", ""))
        span = state.trace.start("flow_action", name, type=atype)
        t0 = time.perf_counter()
        status, error, outputs = "Succeeded", None, None
        try:
            outputs = self._execute(name, atype, action, ctx, state)
            if isinstance(outputs, dict) and isinstance(outputs.get("statusCode"), int) and outputs["statusCode"] >= 400:
                status = "Failed"
                error = {"code": f"Http{outputs['statusCode']}", "message": _short(outputs.get("body"))}
            if isinstance(outputs, dict) and outputs.get("_failed"):
                status = "Failed"
                error = outputs.get("_error") or {"code": "ActionFailed", "message": name}
        except FlowTerminated as term:
            state.log.append({"name": name, "type": atype, "status": "Terminated" if atype == "Terminate" else "Succeeded",
                              "duration_ms": round((time.perf_counter() - t0) * 1000, 1), "error": term.error or None})
            state.trace.end(span, status="Terminated", run_status=term.status, error=term.error or None)
            raise
        except Exception as e:  # noqa: BLE001 - action failure is flow data, not a crash
            status, error = "Failed", {"code": type(e).__name__, "message": str(e)[:300]}
            state.trace.warn(f"Flow action {name} failed: {error['message']}")
        ctx.outputs[name] = outputs
        ctx.results[name] = {"status": status, "error": error, **({"children": outputs.get("_children")} if isinstance(outputs, dict) and "_children" in outputs else {})}
        state.log.append({"name": name, "type": atype, "status": status, "duration_ms": round((time.perf_counter() - t0) * 1000, 1), "error": error})
        state.trace.end(span, status=status, error=error, outputs=_short(outputs))
        return status, error

    # ------------------------------------------------------------------ action implementations
    def _execute(self, name: str, atype: str, action: dict[str, Any], ctx: wdl.FlowContext, state: "_RunState") -> Any:  # noqa: C901
        inputs = action.get("inputs")
        ev = lambda v: wdl.evaluate_template(v, ctx)  # noqa: E731

        if atype == "Compose":
            return ev(inputs)
        if atype == "InitializeVariable":
            for v in (inputs or {}).get("variables", []):
                ctx.variables[v["name"]] = _coerce(ev(v.get("value")), v.get("type"))
            return None
        if atype == "SetVariable":
            ctx.variables[inputs["name"]] = ev(inputs.get("value"))
            return {"name": inputs["name"], "value": ctx.variables[inputs["name"]]}
        if atype == "AppendToStringVariable":
            ctx.variables[inputs["name"]] = wdl.to_text(ctx.variables.get(inputs["name"])) + wdl.to_text(ev(inputs.get("value")))
            return None
        if atype == "AppendToArrayVariable":
            arr = ctx.variables.get(inputs["name"]) or []
            arr = list(arr) if isinstance(arr, list) else [arr]
            arr.append(ev(inputs.get("value")))
            ctx.variables[inputs["name"]] = arr
            return None
        if atype in ("IncrementVariable", "DecrementVariable"):
            cur = wdl._num(ctx.variables.get(inputs["name"])) or 0
            step = wdl._num(ev(inputs.get("value", 1))) or 1
            ctx.variables[inputs["name"]] = cur + step if atype == "IncrementVariable" else cur - step
            return None
        if atype == "ParseJson":
            content = ev(inputs.get("content"))
            if isinstance(content, str):
                s = content.strip()
                try:
                    content = json.loads(s) if s else None
                except json.JSONDecodeError:
                    return {"_failed": True, "_error": {"code": "InvalidJson", "message": "ParseJson input is not valid JSON"}, "body": None}
            return {"body": content}
        if atype == "Http":
            url = wdl.to_text(ev(inputs.get("uri")))
            queries = ev(inputs.get("queries")) or {}
            if isinstance(queries, dict) and queries:
                from urllib.parse import urlencode
                url += ("&" if "?" in url else "?") + urlencode(queries)
            return self._http(str(inputs.get("method", "GET")), url, ev(inputs.get("headers")) or {}, ev(inputs.get("body")), state, name)
        if atype in ("OpenApiConnection", "ApiConnection"):
            return self._connector(name, inputs or {}, ctx, state)
        if atype == "If":
            cond = self._condition(action.get("expression"), ctx)
            branch = action.get("actions") if cond else (action.get("else") or {}).get("actions")
            children = self._run_actions(branch or {}, ctx, state)
            return {"branch": "true" if cond else "false", "_children": children, **_scope_status(children)}
        if atype == "Switch":
            value = ev(action.get("expression"))
            chosen = None
            for case in (action.get("cases") or {}).values():
                if wdl._eq(value, case.get("case")):
                    chosen = case.get("actions") or {}
                    break
            if chosen is None:
                chosen = (action.get("default") or {}).get("actions") or {}
            children = self._run_actions(chosen, ctx, state)
            return {"value": value, "_children": children, **_scope_status(children)}
        if atype == "Scope":
            children = self._run_actions(action.get("actions") or {}, ctx, state)
            return {"_children": children, **_scope_status(children)}
        if atype == "Foreach":
            items = ev(action.get("foreach"))
            if isinstance(items, str):
                try:
                    items = json.loads(items)
                except json.JSONDecodeError:
                    items = [items]
            items = items if isinstance(items, list) else ([] if items is None else [items])
            all_children = []
            for item in items[:MAX_LOOP_ITERATIONS]:
                ctx.items.append((name, item))
                try:
                    all_children.extend(self._run_actions(action.get("actions") or {}, ctx, state))
                finally:
                    ctx.items.pop()
            if len(items) > MAX_LOOP_ITERATIONS:
                state.trace.warn(f"Foreach {name} truncated to {MAX_LOOP_ITERATIONS} iterations")
            return {"iterations": min(len(items), MAX_LOOP_ITERATIONS), "_children": all_children, **_scope_status(all_children)}
        if atype == "Until":
            limit = min(int(wdl._num(((action.get("limit") or {}).get("count"))) or MAX_UNTIL_ITERATIONS), MAX_UNTIL_ITERATIONS)
            children = []
            for _ in range(limit):
                children.extend(self._run_actions(action.get("actions") or {}, ctx, state))
                if self._condition(action.get("expression"), ctx):
                    break
            return {"_children": children, **_scope_status(children)}
        if atype == "Query":
            src = ev(inputs.get("from")) or []
            out = []
            for item in (src if isinstance(src, list) else [src]):
                ctx.items.append((name, item))
                try:
                    if self._condition(inputs.get("where"), ctx):
                        out.append(item)
                finally:
                    ctx.items.pop()
            return {"body": out}
        if atype == "Select":
            src = ev(inputs.get("from")) or []
            out = []
            for item in (src if isinstance(src, list) else [src]):
                ctx.items.append((name, item))
                try:
                    out.append(ev(inputs.get("select")))
                finally:
                    ctx.items.pop()
            return {"body": out}
        if atype == "Table":
            src = ev(inputs.get("from")) or []
            columns = inputs.get("columns") or []
            rows = []
            for item in (src if isinstance(src, list) else [src]):
                ctx.items.append((name, item))
                try:
                    rows.append({wdl.to_text(ev(c.get("header"))): ev(c.get("value")) for c in columns} if columns else item)
                finally:
                    ctx.items.pop()
            if str(inputs.get("format", "")).upper() == "CSV":
                headers = list(rows[0].keys()) if rows and isinstance(rows[0], dict) else []
                text = ",".join(headers) + "\n" + "\n".join(",".join(wdl.to_text(r.get(h)) for h in headers) for r in rows)
                return {"body": text}
            return {"body": rows}
        if atype == "Join":
            src = ev(inputs.get("from")) or []
            return {"body": wdl.to_text(ev(inputs.get("joinWith"))).join(wdl.to_text(x) for x in src)}
        if atype == "Response":
            resp = {"statusCode": ev(inputs.get("statusCode", 200)), "headers": ev(inputs.get("headers")) or {}, "body": ev(inputs.get("body"))}
            state.response = resp
            return resp
        if atype == "Terminate":
            status = str(ev((inputs or {}).get("runStatus", "Succeeded")))
            err = ev((inputs or {}).get("runError")) or {}
            raise FlowTerminated(status, err if isinstance(err, dict) else {"message": wdl.to_text(err)})
        if atype in ("Wait", "Delay"):
            interval = (inputs or {}).get("interval") or {}
            count = wdl._num(ev(interval.get("count"))) or 0
            unit = str(interval.get("unit", "Second")).lower()
            seconds = count * {"second": 1, "minute": 60, "hour": 3600, "day": 86400}.get(unit, 1)
            time.sleep(min(seconds, MAX_WAIT_SECONDS))
            return {"waited_s": seconds, "capped_to_s": min(seconds, MAX_WAIT_SECONDS)}
        if atype == "Workflow":
            ref = ((inputs or {}).get("host") or {}).get("workflowReferenceName", "")
            child = self.bp.flow(ref) or next((f for f in self.bp.flows if f.name == ref), None)
            if child is None:
                return {"_failed": True, "_error": {"code": "FlowNotFound", "message": f"Child flow {ref} is not in the export"}}
            res = self.run(child, ev((inputs or {}).get("body")) or {}, state.trace, state.model_override)
            return {"statusCode": res.status_code if res.status == "Succeeded" else 500, "body": res.outputs}
        if atype in ("Expression", "JavaScriptCode", "InlineCode"):
            state.trace.warn(f"Action {name} of type {atype} is not executable in the simulator; returning null")
            return {"body": None}
        state.trace.warn(f"Unsupported flow action type {atype} ({name}); treated as a no-op")
        return None

    def _connector(self, name: str, inputs: dict[str, Any], ctx: wdl.FlowContext, state: "_RunState") -> Any:
        host = inputs.get("host") or {}
        op = str(host.get("operationId", ""))
        api = str(host.get("apiId", "")).rsplit("/", 1)[-1] or str(host.get("connectionName", "connector"))
        params = wdl.evaluate_template(inputs.get("parameters") or {}, ctx)
        if op == "InvokeHttp" or "request/url" in params:
            url = wdl.to_text(params.get("request/url"))
            body = params.get("request/body")
            return self._http(str(params.get("request/method", "GET")), url, params.get("request/headers") or {}, body, state, name)
        if op.startswith("aibuilderpredict"):
            model_id = str(params.get("recordId") or params.get("item/modelId") or "").strip("{}").lower()
            prompt = self.bp.prompt(model_id)
            if prompt is None:
                return {"statusCode": 404, "body": {"error": {"code": "PromptNotFound", "message": f"AI Builder model {model_id} not in export"}}}
            prompt_inputs = {k.rsplit("/", 1)[-1]: v for k, v in params.items() if k.startswith("item/request")}
            out = self.prompts.run(prompt, prompt_inputs, state.trace, state.model_override)
            if out["responsev2"].get("operationStatus") == "Error":
                return {"statusCode": 502, "body": out}
            return {"statusCode": 200, "headers": {}, "body": out}
        # Any other connector operation → mock as POST /<operation> on <connector:api>
        return self._http("POST", f"mock://{api}/{op}", {}, params, state, name)

    def _http(self, method: str, url: str, headers: dict[str, Any], body: Any, state: "_RunState", label: str) -> dict[str, Any]:
        return self.http.request(method, url, headers, body, trace=state.trace, label=label)

    def _condition(self, expression: Any, ctx: wdl.FlowContext) -> bool:
        if expression is None:
            return True
        if isinstance(expression, str):
            v = wdl.evaluate_template(expression, ctx)
            return v is True or wdl.to_text(v).lower() == "true"
        if isinstance(expression, dict):
            for op, operands in expression.items():
                lop = op.lower()
                if lop == "and":
                    return all(self._condition(o, ctx) for o in operands)
                if lop == "or":
                    return any(self._condition(o, ctx) for o in operands)
                if lop == "not":
                    return not self._condition(operands, ctx)
                vals = [wdl.evaluate_template(o, ctx) for o in (operands if isinstance(operands, list) else [operands])]
                a = vals[0] if vals else None
                b = vals[1] if len(vals) > 1 else None
                if lop == "equals":
                    return wdl._eq(a, b)
                if lop in ("greater", "less", "greaterorequals", "lessorequals"):
                    na, nb = wdl._num(a), wdl._num(b)
                    if na is None or nb is None:
                        na, nb = wdl.to_text(a), wdl.to_text(b)
                    return {"greater": na > nb, "less": na < nb, "greaterorequals": na >= nb, "lessorequals": na <= nb}[lop]
                if lop == "contains":
                    return (wdl.to_text(b) in a) if isinstance(a, (list, dict)) else wdl.to_text(b) in wdl.to_text(a)
                if lop == "startswith":
                    return wdl.to_text(a).startswith(wdl.to_text(b))
                if lop == "endswith":
                    return wdl.to_text(a).endswith(wdl.to_text(b))
                if lop == "empty":
                    return a in (None, "", [], {})
            return False
        return bool(expression)


@dataclass
class _RunState:
    trace: Trace
    model_override: dict[str, str]
    response: dict[str, Any] | None = None
    unhandled_failures: list[dict[str, Any]] = field(default_factory=list)
    log: list[dict[str, Any]] = field(default_factory=list)


def _scope_status(children: list[dict[str, Any]]) -> dict[str, Any]:
    failed = [c for c in children if c.get("status") in ("Failed", "TimedOut")]
    if failed:
        return {"_failed": True, "_error": {"code": "ScopeFailed", "message": f"{failed[-1]['name']} failed", **(failed[-1].get("error") or {})}}
    return {}


def _coerce(value: Any, vtype: str | None) -> Any:
    t = (vtype or "").lower()
    if t in ("integer", "float"):
        n = wdl._num(value)
        return (int(n) if t == "integer" else float(n)) if n is not None else 0
    if t == "boolean":
        return value is True or wdl.to_text(value).lower() == "true"
    if t == "array":
        return value if isinstance(value, list) else ([] if value in (None, "") else [value])
    if t == "object":
        return value if isinstance(value, dict) else {}
    if t == "string":
        return wdl.to_text(value) if value is not None else ""
    return value


def _short(v: Any, limit: int = 600) -> Any:
    try:
        s = json.dumps(v, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        s = str(v)
    return v if len(s) <= limit else s[:limit] + "…"

"""Workflow Definition Language (Power Automate / Logic Apps) expression evaluator.

Handles `@{...}` interpolation, whole-string `@expr`, the function library flows actually use,
and property/index access (`?['x']`, `['x']`, `[0]`, `.x`). Unknown functions evaluate to None
and are reported through `warn`.
"""
from __future__ import annotations

import base64
import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from urllib.parse import quote, unquote

Warn = Callable[[str], None]


class WdlError(Exception):
    pass


class FlowContext:
    """Everything an expression can reference while a flow runs."""

    def __init__(self, trigger_body: Any, parameters: dict[str, Any], warn: Warn | None = None):
        self.trigger_body = trigger_body
        self.parameters = parameters
        self.outputs: dict[str, Any] = {}       # action name → outputs object ({"body":..., "statusCode":..., "headers":...})
        self.results: dict[str, dict] = {}      # action name → {"status": ..., "error": ...}
        self.variables: dict[str, Any] = {}
        self.items: list[tuple[str, Any]] = []  # foreach stack (loop name, current item)
        self.warn = warn or (lambda m: None)

    def param(self, name: str) -> Any:
        if name.startswith("$"):
            return {} if name == "$authentication" else None
        if name in self.parameters:
            return self.parameters[name]
        short = name.split(" (")[0]
        for k, v in self.parameters.items():
            if k == short or k.split(" (")[0] == short or k.endswith("_" + short):
                return v
        self.warn(f"Unknown parameter {name}")
        return None


# --------------------------------------------------------------------------- tokenizer / parser

_TOK = re.compile(r"""
    (?P<ws>\s+)
  | (?P<string>'(?:[^']|'')*')
  | (?P<number>-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)
  | (?P<punct>\?\[|[()\[\],.])
  | (?P<ident>[A-Za-z_][A-Za-z0-9_]*)
""", re.X)


def _tokenize(src: str) -> list[tuple[str, str]]:
    out = []
    i = 0
    while i < len(src):
        m = _TOK.match(src, i)
        if not m:
            raise WdlError(f"Unexpected character {src[i]!r} at {i} in {src[:60]!r}")
        if m.lastgroup != "ws":
            out.append((m.lastgroup, m.group()))
        i = m.end()
    out.append(("eof", ""))
    return out


class _Parser:
    def __init__(self, toks):
        self.toks = toks
        self.pos = 0

    def peek(self):
        return self.toks[self.pos]

    def next(self):
        t = self.toks[self.pos]
        self.pos += 1
        return t

    def accept(self, kind, value=None):
        k, v = self.peek()
        if k == kind and (value is None or v == value):
            self.pos += 1
            return True
        return False

    def expect(self, kind, value=None):
        k, v = self.next()
        if k != kind or (value is not None and v != value):
            raise WdlError(f"Expected {value or kind}, got {v!r}")
        return v

    def parse(self):
        node = self.expr()
        if self.peek()[0] != "eof":
            raise WdlError(f"Unexpected token {self.peek()[1]!r}")
        return node

    def expr(self):
        node = self.primary()
        while True:
            if self.accept("punct", "?["):
                idx = self.expr()
                self.expect("punct", "]")
                node = ("index", node, idx, True)
            elif self.accept("punct", "["):
                idx = self.expr()
                self.expect("punct", "]")
                node = ("index", node, idx, False)
            elif self.accept("punct", "."):
                name = self.expect("ident")
                node = ("index", node, ("str", name), True)
            else:
                return node

    def primary(self):
        k, v = self.next()
        if k == "string":
            return ("str", v[1:-1].replace("''", "'"))
        if k == "number":
            return ("num", float(v) if "." in v or "e" in v.lower() else int(v))
        if k == "ident":
            if v in ("true", "false"):
                return ("bool", v == "true")
            if v == "null":
                return ("null",)
            if self.accept("punct", "("):
                args = []
                if not self.accept("punct", ")"):
                    while True:
                        args.append(self.expr())
                        if self.accept("punct", ")"):
                            break
                        self.expect("punct", ",")
                return ("call", v, args)
            return ("ident", v)
        if k == "punct" and v == "(":
            node = self.expr()
            self.expect("punct", ")")
            return node
        raise WdlError(f"Unexpected token {v!r}")


_cache: dict[str, Any] = {}


def _parse(src: str):
    node = _cache.get(src)
    if node is None:
        node = _Parser(_tokenize(src)).parse()
        if len(_cache) < 8192:
            _cache[src] = node
    return node


# --------------------------------------------------------------------------- evaluation

def to_text(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False, default=str)
    return str(v)


def _num(v: Any) -> float | int | None:
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, (int, float)):
        return v
    if v is None:
        return None
    try:
        s = str(v).strip()
        return int(s) if re.fullmatch(r"-?\d+", s) else float(s)
    except ValueError:
        return None


def _eq(a: Any, b: Any) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return to_text(a).lower() == to_text(b).lower()
    na, nb = _num(a), _num(b)
    if na is not None and nb is not None and not (isinstance(a, str) and isinstance(b, str)):
        return na == nb
    return a == b or to_text(a) == to_text(b)


def _index(obj: Any, key: Any, safe: bool, ctx: FlowContext) -> Any:
    if obj is None:
        return None
    if isinstance(obj, str):
        s = obj.strip()
        if s[:1] in "{[":
            try:
                obj = json.loads(s)
            except json.JSONDecodeError:
                return None
        else:
            return None
    if isinstance(obj, list):
        i = _num(key)
        if i is None:
            return None
        i = int(i)
        return obj[i] if -len(obj) <= i < len(obj) else None
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        lk = str(key).lower()
        for k, v in obj.items():
            if str(k).lower() == lk:
                return v
        if isinstance(key, str) and "/" in key:
            # Connector outputs are addressed with slash-joined keys: ?['body/responsev2/predictionOutput/text']
            cur: Any = obj
            for part in key.split("/"):
                cur = _index(cur, part, True, ctx)
                if cur is None:
                    break
            return cur
        if not safe:
            ctx.warn(f"Property {key!r} not found")
        return None
    return None


def evaluate_template(value: Any, ctx: FlowContext) -> Any:
    """Resolve a flow input value: strings with @{...} or @expr, recursively through dicts/lists."""
    if isinstance(value, dict):
        return {k: evaluate_template(v, ctx) for k, v in value.items()}
    if isinstance(value, list):
        return [evaluate_template(v, ctx) for v in value]
    if not isinstance(value, str):
        return value
    s = value
    if s.startswith("@@"):
        return s[1:]
    if s.startswith("@") and not s.startswith("@{"):
        return evaluate(s[1:], ctx)
    if "@{" not in s:
        return s
    return _interpolate(s, ctx)


def _interpolate(s: str, ctx: FlowContext) -> str:
    out = []
    i = 0
    while i < len(s):
        j = s.find("@{", i)
        if j < 0:
            out.append(s[i:])
            break
        out.append(s[i:j])
        # Find the matching close brace, honouring quotes.
        k = j + 2
        depth = 1
        in_str = False
        while k < len(s) and depth:
            c = s[k]
            if c == "'":
                in_str = not in_str
            elif not in_str:
                if c == "{":
                    depth += 1
                elif c == "}":
                    depth -= 1
            k += 1
        expr = s[j + 2:k - 1]
        out.append(to_text(evaluate(expr, ctx)))
        i = k
    return "".join(out)


def evaluate(expr: str, ctx: FlowContext) -> Any:
    try:
        return _eval(_parse(expr.strip()), ctx)
    except WdlError as e:
        ctx.warn(f"WDL error in {expr[:80]!r}: {e}")
        return None
    except (TypeError, ValueError, ZeroDivisionError, KeyError, IndexError, AttributeError) as e:
        ctx.warn(f"WDL runtime error in {expr[:80]!r}: {e}")
        return None


def _eval(node, ctx: FlowContext) -> Any:
    kind = node[0]
    if kind in ("str", "num", "bool"):
        return node[1]
    if kind == "null":
        return None
    if kind == "ident":
        ctx.warn(f"Bare identifier {node[1]} in WDL expression")
        return None
    if kind == "index":
        return _index(_eval(node[1], ctx), _eval(node[2], ctx), node[3], ctx)
    if kind == "call":
        return _call(node[1], node[2], ctx)
    raise WdlError(f"Unknown node {kind}")


def _parse_dt(v: Any) -> datetime | None:
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    s = to_text(v).strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        pass
    for fmt in ("%m/%d/%Y %H:%M:%S", "%m/%d/%Y", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def _fmt_dt(dt: datetime, fmt: str | None) -> str:
    if not fmt:
        return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}0000Z"
    table = [("yyyy", "%Y"), ("yy", "%y"), ("MMMM", "%B"), ("MMM", "%b"), ("MM", "%m"), ("dddd", "%A"), ("ddd", "%a"),
             ("dd", "%d"), ("HH", "%H"), ("hh", "%I"), ("mm", "%M"), ("ss", "%S"), ("tt", "%p"), ("fffffff", "%f0"), ("fff", "%f")]
    out = fmt
    for k, v in table:
        out = out.replace(k, v)
    return dt.strftime(out)


def _call(name: str, args: list, ctx: FlowContext) -> Any:  # noqa: C901 - dispatch table by design
    lname = name.lower()
    # Lazy ones first.
    if lname == "if":
        cond = _eval(args[0], ctx)
        return _eval(args[1], ctx) if cond is True or to_text(cond).lower() == "true" else (_eval(args[2], ctx) if len(args) > 2 else None)
    if lname == "coalesce":
        for a in args:
            v = _eval(a, ctx)
            if v is not None and v != "":
                return v
        return None
    if lname == "and":
        return all(_eval(a, ctx) is True or to_text(_eval(a, ctx)).lower() == "true" for a in args)
    if lname == "or":
        return any(_eval(a, ctx) is True or to_text(_eval(a, ctx)).lower() == "true" for a in args)

    vals = [_eval(a, ctx) for a in args]
    a0 = vals[0] if vals else None
    a1 = vals[1] if len(vals) > 1 else None
    a2 = vals[2] if len(vals) > 2 else None

    # --- references
    if lname == "parameters":
        return ctx.param(to_text(a0))
    if lname in ("triggerbody",):
        return ctx.trigger_body
    if lname in ("triggeroutputs", "trigger"):
        return {"body": ctx.trigger_body, "headers": {}, "queries": {}}
    if lname == "outputs":
        return ctx.outputs.get(to_text(a0))
    if lname == "body":
        out = ctx.outputs.get(to_text(a0))
        return out.get("body") if isinstance(out, dict) and "body" in out else out
    if lname == "actions":
        return {"outputs": ctx.outputs.get(to_text(a0)), **ctx.results.get(to_text(a0), {})}
    if lname == "result":
        # result('Scope') → list of action results inside that scope
        return ctx.results.get(to_text(a0), {}).get("children", [])
    if lname == "variables":
        return ctx.variables.get(to_text(a0))
    if lname == "items":
        for loop, item in reversed(ctx.items):
            if loop == to_text(a0):
                return item
        return ctx.items[-1][1] if ctx.items else None
    if lname == "item":
        return ctx.items[-1][1] if ctx.items else None
    if lname == "iterationindexes":
        return 0
    if lname == "workflow":
        return {"run": {"name": str(uuid.uuid4()), "id": str(uuid.uuid4())}, "name": "simulated-flow",
                "tags": {"environmentName": "simulator", "logicAppName": "simulated-flow", "flowDisplayName": "simulated-flow",
                         "environmentFlowSuspensionReason": "None"}}

    # --- logic / comparison
    if lname == "not":
        return not (a0 is True or to_text(a0).lower() == "true")
    if lname == "equals":
        return _eq(a0, a1)
    if lname == "empty":
        return a0 is None or a0 == "" or a0 == [] or a0 == {}
    if lname in ("greater", "less", "greaterorequals", "lessorequals"):
        na, nb = _num(a0), _num(a1)
        if na is None or nb is None:
            da, db = _parse_dt(a0), _parse_dt(a1)
            if da and db:
                na, nb = da.timestamp(), db.timestamp()
            else:
                na, nb = to_text(a0), to_text(a1)
        return {"greater": na > nb, "less": na < nb, "greaterorequals": na >= nb, "lessorequals": na <= nb}[lname]
    if lname == "contains":
        if isinstance(a0, list):
            return any(_eq(x, a1) for x in a0)
        if isinstance(a0, dict):
            return to_text(a1) in a0
        return to_text(a1) in to_text(a0)
    if lname == "startswith":
        return to_text(a0).startswith(to_text(a1))
    if lname == "endswith":
        return to_text(a0).endswith(to_text(a1))

    # --- strings
    if lname == "concat":
        return "".join(to_text(v) for v in vals)
    if lname == "trim":
        return to_text(a0).strip()
    if lname == "tolower":
        return to_text(a0).lower()
    if lname == "toupper":
        return to_text(a0).upper()
    if lname == "string":
        return to_text(a0)
    if lname == "length":
        return len(a0) if isinstance(a0, (list, dict)) else len(to_text(a0))
    if lname == "replace":
        return to_text(a0).replace(to_text(a1), to_text(a2))
    if lname == "split":
        return to_text(a0).split(to_text(a1))
    if lname == "substring":
        s = to_text(a0)
        start = int(_num(a1) or 0)
        return s[start:start + int(_num(a2))] if a2 is not None else s[start:]
    if lname == "slice":
        s = to_text(a0)
        return s[int(_num(a1) or 0): int(_num(a2)) if a2 is not None else None]
    if lname == "indexof":
        return to_text(a0).lower().find(to_text(a1).lower())
    if lname == "lastindexof":
        return to_text(a0).lower().rfind(to_text(a1).lower())
    if lname == "nthindexof":
        s, sub, n = to_text(a0), to_text(a1), int(_num(a2) or 1)
        idx = -1
        for _ in range(n):
            idx = s.find(sub, idx + 1)
            if idx < 0:
                break
        return idx
    if lname == "formatnumber":
        n = _num(a0)
        fmt = to_text(a1)
        decimals = len(fmt.split(".")[1].rstrip("#0")) if "." in fmt else 0
        return f"{n:,.{decimals}f}" if n is not None else ""
    if lname == "guid":
        return str(uuid.uuid4())
    if lname == "json":
        if isinstance(a0, (dict, list)):
            return a0
        try:
            return json.loads(to_text(a0))
        except json.JSONDecodeError:
            ctx.warn("json(): invalid JSON input")
            return None
    if lname == "xml":
        return to_text(a0)
    if lname in ("base64",):
        return base64.b64encode(to_text(a0).encode()).decode()
    if lname == "base64tostring":
        try:
            return base64.b64decode(to_text(a0)).decode(errors="replace")
        except Exception:  # noqa: BLE001
            return ""
    if lname in ("base64tobinary", "binary"):
        return {"$content-type": "application/octet-stream", "$content": base64.b64encode(to_text(a0).encode()).decode()}
    if lname == "datauri":
        return "data:text/plain;base64," + base64.b64encode(to_text(a0).encode()).decode()
    if lname == "datauritostring":
        s = to_text(a0)
        return base64.b64decode(s.split(",", 1)[-1]).decode(errors="replace") if "," in s else ""
    if lname in ("encodeuricomponent", "uricomponent"):
        return quote(to_text(a0), safe="")
    if lname in ("decodeuricomponent", "uricomponenttostring"):
        return unquote(to_text(a0))
    if lname == "urihost":
        return re.sub(r"^https?://([^/]+).*$", r"\1", to_text(a0))
    if lname == "uripath":
        return re.sub(r"^https?://[^/]+(/[^?#]*).*$", r"\1", to_text(a0))

    # --- collections
    if lname == "first":
        if isinstance(a0, list):
            return a0[0] if a0 else None
        s = to_text(a0)
        return s[:1]
    if lname == "last":
        if isinstance(a0, list):
            return a0[-1] if a0 else None
        s = to_text(a0)
        return s[-1:]
    if lname in ("createarray", "array"):
        return list(vals) if lname == "createarray" else (a0 if isinstance(a0, list) else [a0])
    if lname == "take":
        return (a0 or [])[: int(_num(a1) or 0)] if isinstance(a0, list) else to_text(a0)[: int(_num(a1) or 0)]
    if lname == "skip":
        return (a0 or [])[int(_num(a1) or 0):] if isinstance(a0, list) else to_text(a0)[int(_num(a1) or 0):]
    if lname == "join":
        return to_text(a1).join(to_text(x) for x in (a0 or []))
    if lname == "union":
        out = []
        for v in vals:
            for x in (v or []):
                if x not in out:
                    out.append(x)
        return out
    if lname == "intersection":
        base = list(a0 or [])
        for v in vals[1:]:
            base = [x for x in base if x in (v or [])]
        return base
    if lname == "range":
        return list(range(int(_num(a0) or 0), int(_num(a0) or 0) + int(_num(a1) or 0)))
    if lname == "reverse":
        return list(reversed(a0 or []))
    if lname == "sort":
        return sorted(a0 or [], key=lambda x: to_text(_index(x, a1, True, ctx)) if a1 is not None else to_text(x))
    if lname == "chunk":
        n = int(_num(a1) or 1)
        return [a0[i:i + n] for i in range(0, len(a0 or []), n)]
    if lname == "addproperty":
        d = dict(a0) if isinstance(a0, dict) else {}
        d[to_text(a1)] = a2
        return d
    if lname == "setproperty":
        d = dict(a0) if isinstance(a0, dict) else {}
        d[to_text(a1)] = a2
        return d
    if lname == "removeproperty":
        d = dict(a0) if isinstance(a0, dict) else {}
        d.pop(to_text(a1), None)
        return d

    # --- numbers
    if lname in ("int", "float", "decimal"):
        n = _num(a0)
        if n is None:
            return None
        return int(n) if lname == "int" else float(n)
    if lname == "bool":
        return a0 is True or to_text(a0).lower() in ("true", "1")
    if lname == "add":
        return (_num(a0) or 0) + (_num(a1) or 0)
    if lname == "sub":
        return (_num(a0) or 0) - (_num(a1) or 0)
    if lname == "mul":
        return (_num(a0) or 0) * (_num(a1) or 0)
    if lname == "div":
        d = _num(a1) or 0
        return (_num(a0) or 0) / d if d else None
    if lname == "mod":
        d = _num(a1) or 0
        return (_num(a0) or 0) % d if d else None
    if lname == "min":
        nums = [_num(x) for x in (a0 if isinstance(a0, list) else vals)]
        return min(n for n in nums if n is not None)
    if lname == "max":
        nums = [_num(x) for x in (a0 if isinstance(a0, list) else vals)]
        return max(n for n in nums if n is not None)
    if lname == "rand":
        import random
        return random.randint(int(_num(a0) or 0), int(_num(a1) or 0) - 1)
    if lname == "isint":
        return re.fullmatch(r"-?\d+", to_text(a0)) is not None
    if lname == "isfloat":
        return _num(a0) is not None

    # --- dates
    if lname == "utcnow":
        return _fmt_dt(datetime.now(timezone.utc), to_text(a0) if a0 else None)
    if lname == "formatdatetime":
        dt = _parse_dt(a0)
        return _fmt_dt(dt, to_text(a1) if a1 else None) if dt else ""
    if lname in ("adddays", "addhours", "addminutes", "addseconds"):
        dt = _parse_dt(a0)
        if not dt:
            return ""
        n = _num(a1) or 0
        dt += {"adddays": timedelta(days=n), "addhours": timedelta(hours=n), "addminutes": timedelta(minutes=n), "addseconds": timedelta(seconds=n)}[lname]
        return _fmt_dt(dt, to_text(a2) if a2 else None)
    if lname == "addtotime":
        dt = _parse_dt(a0)
        unit = to_text(a2).lower()
        n = _num(a1) or 0
        delta = {"day": timedelta(days=n), "hour": timedelta(hours=n), "minute": timedelta(minutes=n), "second": timedelta(seconds=n), "week": timedelta(weeks=n)}.get(unit, timedelta())
        return _fmt_dt(dt + delta, to_text(vals[3]) if len(vals) > 3 else None) if dt else ""
    if lname == "ticks":
        dt = _parse_dt(a0)
        return int((dt - datetime(1, 1, 1, tzinfo=timezone.utc)).total_seconds() * 10_000_000) if dt else 0
    if lname in ("converttimezone", "convertfromutc", "converttoutc"):
        dt = _parse_dt(a0)
        fmt = vals[-1] if len(vals) > 2 and isinstance(vals[-1], str) and ("y" in vals[-1] or "H" in vals[-1]) else None
        return _fmt_dt(dt, fmt) if dt else ""
    if lname == "startofday":
        dt = _parse_dt(a0)
        return _fmt_dt(dt.replace(hour=0, minute=0, second=0, microsecond=0), to_text(a1) if a1 else None) if dt else ""
    if lname == "dayofweek":
        dt = _parse_dt(a0)
        return (dt.weekday() + 1) % 7 if dt else 0

    ctx.warn(f"Unsupported WDL function {name}; returning null")
    return None

"""A bounded Power Fx evaluator for Copilot Studio topic expressions.

Covers the subset agents actually use in exported topics: variables (Topic./Global./System.),
operators, records, tables, string interpolation and the common function library. Unknown
functions evaluate to Blank and are reported through the `warn` callback instead of raising.
"""
from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

Warn = Callable[[str], None]


class FxError(Exception):
    pass


# --------------------------------------------------------------------------- tokenizer

_TOKEN_RE = re.compile(r"""
    (?P<ws>\s+)
  | (?P<interp>\$")
  | (?P<string>"(?:[^"]|"")*")
  | (?P<qident>'(?:[^']|'')*')
  | (?P<number>\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)
  | (?P<op><>|<=|>=|&&|\|\||=|<|>|&|\+|-|\*|/|\^|!|%)
  | (?P<punct>[(){}\[\],.;:@])
  | (?P<ident>[A-Za-z_][A-Za-z0-9_]*)
""", re.X)


def tokenize(src: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    i = 0
    while i < len(src):
        if src.startswith("//", i):
            nl = src.find("\n", i)
            i = len(src) if nl < 0 else nl + 1
            continue
        if src.startswith("/*", i):
            end = src.find("*/", i + 2)
            i = len(src) if end < 0 else end + 2
            continue
        m = _TOKEN_RE.match(src, i)
        if not m:
            raise FxError(f"Unexpected character {src[i]!r} at {i}")
        kind = m.lastgroup
        if kind == "interp":
            j, text = _read_interpolated(src, m.end())
            out.append(("interp", text))
            i = j
            continue
        if kind != "ws":
            out.append((kind, m.group()))
        i = m.end()
    out.append(("eof", ""))
    return out


def _read_interpolated(src: str, start: int) -> tuple[int, str]:
    """Read the body of $"..." (returns index after the closing quote and the raw body)."""
    i = start
    depth = 0
    while i < len(src):
        c = src[i]
        if c == '"' and depth == 0:
            if i + 1 < len(src) and src[i + 1] == '"':
                i += 2
                continue
            return i + 1, src[start:i]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
        i += 1
    raise FxError("Unterminated interpolated string")


# --------------------------------------------------------------------------- parser

class Parser:
    def __init__(self, tokens: list[tuple[str, str]]):
        self.toks = tokens
        self.pos = 0

    def peek(self) -> tuple[str, str]:
        return self.toks[self.pos]

    def next(self) -> tuple[str, str]:
        t = self.toks[self.pos]
        self.pos += 1
        return t

    def accept(self, kind: str, value: str | None = None) -> bool:
        k, v = self.peek()
        if k == kind and (value is None or v == value):
            self.pos += 1
            return True
        return False

    def expect(self, kind: str, value: str | None = None) -> str:
        k, v = self.next()
        if k != kind or (value is not None and v != value):
            raise FxError(f"Expected {value or kind}, got {v!r}")
        return v

    def parse(self) -> Any:
        node = self.expr(0)
        if self.peek()[0] != "eof":
            raise FxError(f"Unexpected token {self.peek()[1]!r}")
        return node

    _BIN = {"||": 1, "or": 1, "&&": 2, "and": 2, "in": 3, "exactin": 3, "=": 4, "<>": 4, "<": 5, ">": 5, "<=": 5, ">=": 5,
            "&": 6, "+": 7, "-": 7, "*": 8, "/": 8, "^": 9}
    _WORD_OPS = {"and": "&&", "or": "||", "in": "in", "exactin": "exactin"}

    def expr(self, min_prec: int) -> Any:
        left = self.unary()
        while True:
            k, v = self.peek()
            op = None
            if k == "op":
                op = v
            elif k == "ident" and v.lower() in self._WORD_OPS and self.toks[self.pos + 1][1] != "(":
                op = self._WORD_OPS[v.lower()]
            if op is None or op not in self._BIN or self._BIN[op] < min_prec:
                break
            self.next()
            right = self.expr(self._BIN[op] + 1)
            left = ("bin", op, left, right)
        return left

    def unary(self) -> Any:
        k, v = self.peek()
        if k == "op" and v in ("!", "-"):
            self.next()
            return ("unary", v, self.unary())
        if k == "ident" and v.lower() == "not" and self.toks[self.pos + 1][1] != "(":
            self.next()
            return ("unary", "!", self.unary())
        return self.postfix(self.primary())

    def postfix(self, node: Any) -> Any:
        while True:
            if self.accept("punct", "."):
                name = self.name()
                node = ("member", node, name)
            elif self.accept("op", "%"):
                node = ("bin", "/", node, ("num", 100.0))
            else:
                return node

    def name(self) -> str:
        k, v = self.next()
        if k == "ident":
            return v
        if k == "qident":
            return v[1:-1].replace("''", "'")
        raise FxError(f"Expected identifier, got {v!r}")

    def primary(self) -> Any:
        k, v = self.next()
        if k == "string":
            return ("str", v[1:-1].replace('""', '"'))
        if k == "interp":
            return ("interp", v)
        if k == "number":
            return ("num", float(v))
        if k == "punct" and v == "(":
            node = self.expr(0)
            self.expect("punct", ")")
            return node
        if k == "punct" and v == "{":
            fields = []
            if not self.accept("punct", "}"):
                while True:
                    name = self.name()
                    self.expect("punct", ":")
                    fields.append((name, self.expr(0)))
                    if self.accept("punct", "}"):
                        break
                    self.expect("punct", ",")
            return ("record", fields)
        if k == "punct" and v == "[":
            items = []
            if not self.accept("punct", "]"):
                while True:
                    items.append(self.expr(0))
                    if self.accept("punct", "]"):
                        break
                    self.expect("punct", ",")
            return ("table", items)
        if k in ("ident", "qident"):
            name = v if k == "ident" else v[1:-1].replace("''", "'")
            if name in ("true", "false"):
                return ("bool", name == "true")
            if self.accept("punct", "("):
                args = []
                if not self.accept("punct", ")"):
                    while True:
                        args.append(self.expr(0))
                        if self.accept("punct", ")"):
                            break
                        self.expect("punct", ",")
                        if self.accept("punct", ")"):
                            break
                return ("call", name, args)
            return ("ident", name)
        raise FxError(f"Unexpected token {v!r}")


_cache: dict[str, Any] = {}


def parse(src: str) -> Any:
    node = _cache.get(src)
    if node is None:
        node = Parser(tokenize(src)).parse()
        if len(_cache) < 4096:
            _cache[src] = node
    return node


# --------------------------------------------------------------------------- evaluation

def is_blank(v: Any) -> bool:
    return v is None or v == "" or (isinstance(v, float) and v != v)


def truthy(v: Any) -> bool:
    if isinstance(v, bool):
        return v
    if isinstance(v, str):
        return v.strip().lower() == "true"
    if isinstance(v, (int, float)):
        return v != 0
    return v is not None


def to_text(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, float):
        return str(int(v)) if v.is_integer() else repr(v)
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False, default=str)
    if isinstance(v, datetime):
        return v.isoformat()
    return str(v)


def to_number(v: Any) -> float | None:
    if v is None or v == "":
        return None
    if isinstance(v, bool):
        return 1.0 if v else 0.0
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).strip().replace(",", ""))
    except ValueError:
        return None


def _eq(a: Any, b: Any) -> bool:
    if a is None or b is None:
        return a is None and b is None
    if isinstance(a, bool) or isinstance(b, bool):
        return truthy(a) == truthy(b)
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return float(a) == float(b)
    if isinstance(a, (int, float)) or isinstance(b, (int, float)):
        na, nb = to_number(a), to_number(b)
        if na is not None and nb is not None:
            return na == nb
    return to_text(a) == to_text(b)


def _cmp(a: Any, b: Any) -> int | None:
    na, nb = to_number(a), to_number(b)
    if na is not None and nb is not None:
        return (na > nb) - (na < nb)
    if isinstance(a, datetime) and isinstance(b, datetime):
        return (a > b) - (a < b)
    sa, sb = to_text(a), to_text(b)
    return (sa > sb) - (sa < sb)


class Scope:
    """Variable resolution. `roots` maps Topic/Global/System/... to dicts; `locals` is a stack for lambdas."""

    def __init__(self, roots: dict[str, Any], warn: Warn | None = None):
        self.roots = roots
        self.locals: list[dict[str, Any]] = []
        self.warn = warn or (lambda m: None)

    def lookup(self, name: str) -> Any:
        for frame in reversed(self.locals):
            if name in frame:
                return frame[name]
            rec = frame.get("ThisRecord")
            if isinstance(rec, dict) and name in rec:
                return rec[name]
        if name in self.roots:
            return self.roots[name]
        lname = name.lower()
        for k, v in self.roots.items():
            if k.lower() == lname:
                return v
        self.warn(f"Unknown identifier {name}")
        return None


def _get_member(obj: Any, name: str) -> Any:
    if obj is None:
        return None
    if isinstance(obj, dict):
        if name in obj:
            return obj[name]
        lname = name.lower()
        for k, v in obj.items():
            if str(k).lower() == lname:
                return v
        return None
    if isinstance(obj, list):
        # Column access on a table yields a single-column table.
        return [_get_member(r, name) for r in obj]
    if isinstance(obj, str):
        # Untyped JSON stored as text: allow .field access after parsing.
        s = obj.strip()
        if s.startswith("{") or s.startswith("["):
            try:
                return _get_member(json.loads(s), name)
            except json.JSONDecodeError:
                return None
    return getattr(obj, name, None)


_INTERP_RE = re.compile(r"\{((?:[^{}]|\{[^{}]*\})*)\}")


def interpolate(template: str, scope: Scope) -> str:
    """Resolve {Topic.X} / {expr} placeholders in message text."""
    def repl(m: re.Match) -> str:
        inner = m.group(1).strip()
        if not inner:
            return m.group(0)
        try:
            return to_text(_eval(parse(inner), scope))
        except (FxError, TypeError, ValueError, KeyError, IndexError, AttributeError):
            return m.group(0)
    return _INTERP_RE.sub(repl, template.replace("{{", "\x00").replace("}}", "\x01")).replace("\x00", "{").replace("\x01", "}")


def evaluate(src: str, scope: Scope) -> Any:
    """Evaluate a Power Fx expression. A leading '=' marks a formula; otherwise the text is a literal."""
    if src is None:
        return None
    if not isinstance(src, str):
        return src
    s = src.strip()
    if not s.startswith("="):
        return interpolate(src, scope) if "{" in src else src
    try:
        return _eval(parse(s[1:]), scope)
    except FxError as e:
        scope.warn(f"Power Fx error in {s[:80]!r}: {e}")
        return None
    except (TypeError, ValueError, ZeroDivisionError, KeyError, IndexError, AttributeError) as e:
        scope.warn(f"Power Fx runtime error in {s[:80]!r}: {e}")
        return None


def _eval(node: Any, scope: Scope) -> Any:
    kind = node[0]
    if kind == "str":
        return node[1]
    if kind == "num":
        return node[1]
    if kind == "bool":
        return node[1]
    if kind == "interp":
        return interpolate(node[1].replace('""', '"'), scope)
    if kind == "ident":
        return scope.lookup(node[1])
    if kind == "member":
        return _get_member(_eval(node[1], scope), node[2])
    if kind == "record":
        return {name: _eval(v, scope) for name, v in node[1]}
    if kind == "table":
        return [_eval(v, scope) for v in node[1]]
    if kind == "unary":
        v = _eval(node[2], scope)
        if node[1] == "!":
            return not truthy(v)
        n = to_number(v)
        return -n if n is not None else None
    if kind == "bin":
        return _binary(node[1], node[2], node[3], scope)
    if kind == "call":
        return _call(node[1], node[2], scope)
    raise FxError(f"Unknown node {kind}")


def _binary(op: str, ln: Any, rn: Any, scope: Scope) -> Any:
    if op == "&&":
        return truthy(_eval(ln, scope)) and truthy(_eval(rn, scope))
    if op == "||":
        return truthy(_eval(ln, scope)) or truthy(_eval(rn, scope))
    a, b = _eval(ln, scope), _eval(rn, scope)
    if op == "=":
        return _eq(a, b)
    if op == "<>":
        return not _eq(a, b)
    if op == "&":
        return to_text(a) + to_text(b)
    if op in ("<", ">", "<=", ">="):
        c = _cmp(a, b)
        if c is None:
            return False
        return {"<": c < 0, ">": c > 0, "<=": c <= 0, ">=": c >= 0}[op]
    if op in ("in", "exactin"):
        if isinstance(b, list):
            items = [r if not isinstance(r, dict) else next(iter(r.values()), None) for r in b]
            return any(_eq(a, i) if op == "exactin" else to_text(a).lower() == to_text(i).lower() for i in items)
        sa, sb = to_text(a), to_text(b)
        return sa in sb if op == "exactin" else sa.lower() in sb.lower()
    na, nb = to_number(a), to_number(b)
    if op == "+":
        if na is None or nb is None:
            return None
        return na + nb
    if na is None or nb is None:
        return None
    if op == "-":
        return na - nb
    if op == "*":
        return na * nb
    if op == "/":
        return na / nb if nb else None
    if op == "^":
        return na ** nb
    raise FxError(f"Unknown operator {op}")


def _with_record(scope: Scope, record: Any, fn):
    frame = {"ThisRecord": record}
    if isinstance(record, dict):
        frame.update(record)
    else:
        frame["Value"] = record
    scope.locals.append(frame)
    try:
        return fn()
    finally:
        scope.locals.pop()


def _rows(v: Any) -> list:
    if v is None:
        return []
    if isinstance(v, list):
        return v
    if isinstance(v, str):
        s = v.strip()
        if s.startswith("["):
            try:
                return json.loads(s)
            except json.JSONDecodeError:
                return []
    return [v]


def _first_col(row: Any) -> Any:
    if isinstance(row, dict) and len(row) == 1:
        return next(iter(row.values()))
    return row


def _fmt_date(dt: datetime, fmt: str) -> str:
    table = [("yyyy", "%Y"), ("yy", "%y"), ("MMMM", "%B"), ("MMM", "%b"), ("MM", "%m"), ("dddd", "%A"), ("ddd", "%a"),
             ("dd", "%d"), ("HH", "%H"), ("hh", "%I"), ("mm", "%M"), ("ss", "%S"), ("tt", "%p"), ("fff", "%f")]
    out = fmt
    for k, v in table:
        out = out.replace(k, v)
    presets = {"ShortDate": "%m/%d/%Y", "LongDate": "%A, %B %d, %Y", "ShortTime": "%I:%M %p", "ShortDateTime": "%m/%d/%Y %I:%M %p",
               "UTC": "%Y-%m-%dT%H:%M:%S.000Z", "DateTimeFormat.UTC": "%Y-%m-%dT%H:%M:%S.000Z"}
    out = presets.get(fmt, out)
    return dt.strftime(out)


def _call(name: str, args: list, scope: Scope) -> Any:  # noqa: C901 - dispatch table by design
    ev = lambda i: _eval(args[i], scope) if i < len(args) else None  # noqa: E731
    lname = name.lower()

    # --- lazy-evaluated control flow
    if lname == "if":
        i = 0
        while i + 1 < len(args):
            if truthy(_eval(args[i], scope)):
                return _eval(args[i + 1], scope)
            i += 2
        return _eval(args[i], scope) if i < len(args) else None
    if lname == "switch":
        v = ev(0)
        i = 1
        while i + 1 < len(args):
            if _eq(v, _eval(args[i], scope)):
                return _eval(args[i + 1], scope)
            i += 2
        return _eval(args[i], scope) if i < len(args) else None
    if lname == "coalesce":
        for a in args:
            v = _eval(a, scope)
            if not is_blank(v):
                return v
        return None
    if lname == "iferror":
        try:
            v = _eval(args[0], scope)
            return v if v is not None or len(args) < 2 else _eval(args[1], scope)
        except Exception:  # noqa: BLE001
            return _eval(args[1], scope) if len(args) > 1 else None
    if lname == "and":
        return all(truthy(_eval(a, scope)) for a in args)
    if lname == "or":
        return any(truthy(_eval(a, scope)) for a in args)
    if lname == "not":
        return not truthy(ev(0))
    if lname == "with":
        rec = ev(0)
        return _with_record(scope, rec if isinstance(rec, dict) else {}, lambda: _eval(args[1], scope))
    if lname in ("filter", "lookup", "forall", "sortbycolumns", "sort", "countif", "sumif", "addcolumns", "dropcolumns", "showcolumns", "renamecolumns"):
        rows = _rows(ev(0))
        if lname == "filter":
            return [r for r in rows if all(truthy(_with_record(scope, r, lambda a=a: _eval(a, scope))) for a in args[1:])]
        if lname == "lookup":
            for r in rows:
                if truthy(_with_record(scope, r, lambda: _eval(args[1], scope))):
                    return _with_record(scope, r, lambda: _eval(args[2], scope)) if len(args) > 2 else r
            return None
        if lname == "forall":
            return [_with_record(scope, r, lambda: _eval(args[1], scope)) for r in rows]
        if lname == "countif":
            return float(sum(1 for r in rows if truthy(_with_record(scope, r, lambda: _eval(args[1], scope)))))
        if lname == "sumif":
            return float(sum(to_number(_with_record(scope, r, lambda: _eval(args[2], scope))) or 0 for r in rows
                             if truthy(_with_record(scope, r, lambda: _eval(args[1], scope)))))
        if lname in ("sort",):
            keyed = [(_with_record(scope, r, lambda: _eval(args[1], scope)), r) for r in rows]
            desc = len(args) > 2 and to_text(ev(2)).lower().endswith("descending")
            return [r for _, r in sorted(keyed, key=lambda kr: to_text(kr[0]), reverse=desc)]
        if lname == "sortbycolumns":
            col = to_text(ev(1))
            desc = len(args) > 2 and to_text(ev(2)).lower().endswith("descending")
            return sorted(rows, key=lambda r: to_text(_get_member(r, col)), reverse=desc)
        if lname == "addcolumns":
            out = []
            for r in rows:
                nr = dict(r) if isinstance(r, dict) else {"Value": r}
                i = 1
                while i + 1 < len(args):
                    nr[to_text(_eval(args[i], scope)) if args[i][0] == "str" else args[i][1]] = _with_record(scope, r, lambda i=i: _eval(args[i + 1], scope))
                    i += 2
                out.append(nr)
            return out
        if lname in ("dropcolumns", "showcolumns", "renamecolumns"):
            return rows

    vals = [_eval(a, scope) for a in args]
    a0 = vals[0] if vals else None
    a1 = vals[1] if len(vals) > 1 else None
    a2 = vals[2] if len(vals) > 2 else None

    # --- blank / type
    if lname == "blank":
        return None
    if lname in ("isblank", "isblankorerror"):
        return is_blank(a0) or (isinstance(a0, list) and not a0)
    if lname == "isempty":
        return not _rows(a0)
    if lname == "iserror":
        return a0 is None
    if lname == "isnumeric":
        return to_number(a0) is not None
    if lname == "boolean":
        return truthy(a0)
    if lname in ("value", "decimal", "float"):
        return to_number(a0)
    if lname == "int":
        n = to_number(a0)
        return float(int(n)) if n is not None else None
    if lname == "text":
        if isinstance(a0, datetime) and a1:
            return _fmt_date(a0, to_text(a1))
        if isinstance(a0, (int, float)) and a1:
            fmt = to_text(a1)
            if "0" in fmt or "#" in fmt:
                decimals = len(fmt.split(".")[1]) if "." in fmt else 0
                return f"{a0:,.{decimals}f}" if "," in fmt else f"{a0:.{decimals}f}"
        return to_text(a0)

    # --- strings
    if lname == "len":
        return float(len(to_text(a0)))
    if lname == "lower":
        return to_text(a0).lower()
    if lname == "upper":
        return to_text(a0).upper()
    if lname == "proper":
        return to_text(a0).title()
    if lname == "trim":
        return re.sub(r"\s+", " ", to_text(a0)).strip()
    if lname == "trimends":
        return to_text(a0).strip()
    if lname in ("concatenate",):
        return "".join(to_text(v) for v in vals)
    if lname == "concat":
        rows = _rows(a0)
        sep = to_text(a2) if len(vals) > 2 else ""
        return sep.join(to_text(_with_record(scope, r, lambda: _eval(args[1], scope))) for r in rows)
    if lname == "left":
        return to_text(a0)[: int(to_number(a1) or 0)]
    if lname == "right":
        n = int(to_number(a1) or 0)
        return to_text(a0)[-n:] if n else ""
    if lname == "mid":
        s, start = to_text(a0), int(to_number(a1) or 1) - 1
        count = int(to_number(a2)) if a2 is not None else len(s)
        return s[start:start + count]
    if lname == "find":
        hay, needle = to_text(a1), to_text(a0)
        start = int(to_number(a2) or 1) - 1
        idx = hay.find(needle, start)
        return float(idx + 1) if idx >= 0 else None
    if lname == "substitute":
        s, old, new = to_text(a0), to_text(a1), to_text(a2)
        if len(vals) > 3 and vals[3] is not None:
            n = int(to_number(vals[3]) or 1)
            parts = s.split(old)
            if len(parts) > n:
                return old.join(parts[:n]) + new + old.join(parts[n:])
            return s
        return s.replace(old, new) if old else s
    if lname == "replace":
        s, start, count, new = to_text(a0), int(to_number(a1) or 1) - 1, int(to_number(a2) or 0), to_text(vals[3] if len(vals) > 3 else "")
        return s[:start] + new + s[start + count:]
    if lname == "split":
        sep = to_text(a1)
        parts = to_text(a0).split(sep) if sep else list(to_text(a0))
        return [{"Value": p} for p in parts]
    if lname == "startswith":
        return to_text(a0).lower().startswith(to_text(a1).lower())
    if lname == "endswith":
        return to_text(a0).lower().endswith(to_text(a1).lower())
    if lname == "ismatch":
        pattern = to_text(a1)
        opts = to_text(a2) if a2 is not None else "Complete"
        flags = re.I if "IgnoreCase" in opts else 0
        try:
            if "Contains" in opts:
                return re.search(pattern, to_text(a0), flags) is not None
            return re.fullmatch(pattern, to_text(a0), flags) is not None
        except re.error:
            return False
    if lname == "match":
        try:
            m = re.search(to_text(a1), to_text(a0))
        except re.error:
            return None
        if not m:
            return None
        out = {"FullMatch": m.group(0), "StartMatch": float(m.start() + 1)}
        out.update({k: v for k, v in m.groupdict().items()})
        return out
    if lname == "matchall":
        try:
            return [{"FullMatch": m.group(0), **m.groupdict()} for m in re.finditer(to_text(a1), to_text(a0))]
        except re.error:
            return []
    if lname == "char":
        return chr(int(to_number(a0) or 0))
    if lname == "encodeurl":
        from urllib.parse import quote
        return quote(to_text(a0), safe="")
    if lname == "plaintext":
        return re.sub(r"<[^>]+>", "", to_text(a0))
    if lname == "guid":
        return str(uuid.uuid4()) if a0 is None else to_text(a0)
    if lname == "json":
        return json.dumps(a0, ensure_ascii=False, default=str)
    if lname == "parsejson":
        try:
            return json.loads(to_text(a0)) if not isinstance(a0, (dict, list)) else a0
        except json.JSONDecodeError:
            return None

    # --- numbers
    if lname == "round":
        n = to_number(a0)
        return round(n, int(to_number(a1) or 0)) if n is not None else None
    if lname in ("rounddown", "trunc"):
        n = to_number(a0)
        return float(int(n)) if n is not None else None
    if lname == "roundup":
        import math
        n = to_number(a0)
        return float(math.ceil(n)) if n is not None else None
    if lname == "abs":
        n = to_number(a0)
        return abs(n) if n is not None else None
    if lname == "mod":
        n, d = to_number(a0), to_number(a1)
        return n % d if n is not None and d else None
    if lname in ("sum", "max", "min", "average"):
        nums = [to_number(v) for v in (_rows(a0) if len(vals) == 1 else vals)]
        nums = [n for n in nums if n is not None]
        if not nums:
            return None
        return {"sum": sum(nums), "max": max(nums), "min": min(nums), "average": sum(nums) / len(nums)}[lname]
    if lname == "rand":
        import random
        return random.random()
    if lname == "randbetween":
        import random
        return float(random.randint(int(to_number(a0) or 0), int(to_number(a1) or 0)))

    # --- tables / records
    if lname == "table":
        return [v for v in vals if v is not None]
    if lname == "sequence":
        n = int(to_number(a0) or 0)
        start = to_number(a1) if a1 is not None else 1.0
        step = to_number(a2) if a2 is not None else 1.0
        return [{"Value": start + i * step} for i in range(n)]
    if lname == "first":
        rows = _rows(a0)
        return rows[0] if rows else None
    if lname == "last":
        rows = _rows(a0)
        return rows[-1] if rows else None
    if lname == "firstn":
        return _rows(a0)[: int(to_number(a1) or 1)]
    if lname == "lastn":
        n = int(to_number(a1) or 1)
        return _rows(a0)[-n:] if n else []
    if lname == "index":
        rows = _rows(a0)
        i = int(to_number(a1) or 0) - 1
        return rows[i] if 0 <= i < len(rows) else None
    if lname in ("countrows", "count", "counta"):
        return float(len(_rows(a0)))
    if lname == "distinct":
        seen, out = set(), []
        for r in _rows(a0):
            v = _with_record(scope, r, lambda: _eval(args[1], scope)) if len(args) > 1 else _first_col(r)
            key = to_text(v)
            if key not in seen:
                seen.add(key)
                out.append({"Value": v})
        return out
    if lname == "patch":
        base = dict(a0) if isinstance(a0, dict) else {}
        for v in vals[1:]:
            if isinstance(v, dict):
                base.update(v)
        return base
    if lname == "collect":
        rows = _rows(a0)
        return rows + [v for v in vals[1:]]

    # --- dates
    if lname in ("now", "utcnow"):
        return datetime.now(timezone.utc)
    if lname in ("today", "utctoday"):
        return datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    if lname in ("datetimevalue", "datevalue", "timevalue"):
        s = to_text(a0)
        for fmt in ("%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d", "%m/%d/%Y"):
            try:
                return datetime.strptime(s.replace("Z", "+0000") if "%z" in fmt else s, fmt)
            except ValueError:
                continue
        return None
    if lname == "dateadd":
        if not isinstance(a0, datetime):
            return None
        n = to_number(a1) or 0
        unit = to_text(a2).lower().replace("timeunit.", "") if a2 is not None else "days"
        delta = {"days": timedelta(days=n), "hours": timedelta(hours=n), "minutes": timedelta(minutes=n),
                 "seconds": timedelta(seconds=n), "milliseconds": timedelta(milliseconds=n)}.get(unit, timedelta(days=n))
        return a0 + delta
    if lname == "datediff":
        if not isinstance(a0, datetime) or not isinstance(a1, datetime):
            return None
        unit = to_text(a2).lower().replace("timeunit.", "") if a2 is not None else "days"
        secs = (a1 - a0).total_seconds()
        return {"days": secs / 86400, "hours": secs / 3600, "minutes": secs / 60, "seconds": secs, "milliseconds": secs * 1000}.get(unit, secs / 86400)
    if lname in ("year", "month", "day", "hour", "minute", "second"):
        return float(getattr(a0, lname)) if isinstance(a0, datetime) else None

    # --- misc
    if lname == "error":
        scope.warn(f"Error(): {to_text(a0)}")
        return None
    if lname == "language":
        return "en-US"
    if lname == "user":
        return scope.lookup("System").get("User") if isinstance(scope.lookup("System"), dict) else None
    if lname in ("notify", "trace"):
        scope.warn(f"{name}: {to_text(a0)}")
        return None

    scope.warn(f"Unsupported Power Fx function {name}; returning Blank")
    return None

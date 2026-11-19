"""Files that stay running and files that run and exit. Names of folders are not used."""

import ast
import re

from platform.project_inputs import file_opens_port

_SOURCE = (".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx")
_FOREVER = re.compile(r"serve_forever\s*\(|run_forever\s*\(")


def stays_running(text: str) -> bool:
    """True when executing the file reaches a listen call or a loop."""
    if re.search(r"\bwhile\s*\(\s*true\s*\)", text, re.I):
        return True
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return file_opens_port(text) or bool(re.search(r"\bwhile\s+True\b", text) or _FOREVER.search(text))
    functions = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            functions.setdefault(node.name, node)

    def body_nodes(node):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            yield child
            yield from body_nodes(child)

    def contains_stay(node) -> bool:
        for child in (node, *body_nodes(node)):
            if isinstance(child, ast.While) and isinstance(getattr(child, "test", None), ast.Constant) and child.test.value is True:
                return True
            if isinstance(child, ast.Call):
                segment = ast.unparse(child)
                if file_opens_port(segment) or _FOREVER.search(segment):
                    return True
        return False

    def calls(node) -> list[str]:
        found = []
        for child in body_nodes(node):
            if isinstance(child, ast.Call):
                func = child.func
                if isinstance(func, ast.Name):
                    found.append(func.id)
                elif isinstance(func, ast.Attribute):
                    found.append(func.attr)
        return found

    def reachable(name: str, seen: set[str]) -> bool:
        node = functions.get(name)
        if node is None or name in seen:
            return False
        seen.add(name)
        return contains_stay(node) or any(reachable(called, seen) for called in calls(node))

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if contains_stay(node) or any(reachable(name, set()) for name in calls(node)):
            return True
    return False


def program_files(files: dict[str, bytes]) -> list[dict]:
    staying = []
    exiting = []
    for path, content in sorted(files.items()):
        if not path.endswith(_SOURCE):
            continue
        if any(part.casefold() in {"test", "tests", "__tests__"} for part in path.split("/")[:-1]):
            continue
        if len(content) > 256_000 or b"\x00" in content[:1024]:
            continue
        text = content.decode("utf-8", "replace")
        listens = file_opens_port(text)
        stays = stays_running(text)
        exits = (not stays) and ("sys.exit(" in text or "process.exit(" in text)
        entry = {"path": path, "listens": listens, "exits": exits, "stays": stays}
        if stays:
            staying.append(entry)
        elif exits:
            exiting.append(entry)
    return (staying + exiting)[:40]


def start_exit_settings(files: dict[str, bytes]) -> list[dict]:
    """Settings named by a staying program where it exits before the loop.

    A usable default, including a number, a non-empty string, or false, is left out.
    An empty string is included only when that exit names the setting.
    """
    from platform.setting_facts import inspect_source, link_python_settings
    grouped: dict[str, list[dict]] = {}

    def note(path: str, name: str, fact) -> None:
        grouped.setdefault(name, []).append({
            "path": path, "line": min(fact.lines) if fact.lines else 1,
            "has_default": fact.has_default, "empty_default": fact.empty_default,
        })

    for path, content in files.items():
        if _program_skipped(path):
            continue
        for name, fact in inspect_source(path, content).settings.items():
            note(path, name, fact)
    for path, found in link_python_settings(files).items():
        for name, fact in found.items():
            note(path, name, fact)
    blocking = {}
    for name, items in grouped.items():
        if any(item["has_default"] and not item["empty_default"] for item in items):
            continue
        first = min(items, key=lambda item: (item["path"], item["line"]))
        blocking[name] = first
    if not blocking:
        return []
    result = []
    seen = set()
    for path, content in sorted(files.items()):
        if _program_skipped(path) or not path.endswith(".py") or len(content) > 256_000 or b"\x00" in content[:1024]:
            continue
        text = content.decode("utf-8", "replace")
        if not stays_running(text):
            continue
        try:
            tree = ast.parse(text)
        except SyntaxError:
            continue
        functions = {}
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                functions.setdefault(node.name, node)
        for nodes, exit_line in _exits_before_stay(tree, functions):
            for name in _mentioned_settings(nodes, blocking):
                if (path, name) in seen:
                    continue
                seen.add((path, name))
                fact = blocking[name]
                result.append({"name": name, "path": fact["path"], "line": fact["line"],
                               "start": path, "exit_line": exit_line})
    return result


def _program_skipped(path: str) -> bool:
    return any(part.casefold() in {"test", "tests", "__tests__"} for part in path.split("/")[:-1])


def _pre_stay_body(statements) -> list:
    kept = []
    for statement in statements:
        if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if _contains_stay(statement):
            break
        kept.append(statement)
    return kept


def _contains_stay(node) -> bool:
    if isinstance(node, ast.While) and isinstance(getattr(node, "test", None), ast.Constant) and node.test.value is True:
        return True
    if isinstance(node, ast.Call):
        segment = ast.unparse(node)
        if file_opens_port(segment) or _FOREVER.search(segment):
            return True
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if _contains_stay(child):
            return True
    return False


def _is_exit(node) -> bool:
    if isinstance(node, ast.Raise):
        exc = node.exc
        return isinstance(exc, ast.Name) and exc.id == "SystemExit" or isinstance(exc, ast.Call) and isinstance(exc.func, ast.Name) and exc.func.id == "SystemExit"
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    return (isinstance(func, ast.Name) and func.id == "exit"
            or isinstance(func, ast.Attribute) and func.attr == "exit")


def _exit_in_statements(statements) -> int | None:
    for statement in statements:
        found = _exit_line(statement)
        if found:
            return found
    return None


def _exit_line(node) -> int | None:
    if _is_exit(node):
        return getattr(node, "lineno", None) or 1
    for child in ast.iter_child_nodes(node):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.While)):
            continue
        found = _exit_line(child)
        if found:
            return found
    return None


def _calls(statements) -> list[str]:
    names = []
    for statement in statements:
        for node in ast.walk(statement):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if isinstance(func, ast.Name):
                names.append(func.id)
            elif isinstance(func, ast.Attribute):
                names.append(func.attr)
    return names


def _exits_before_stay(tree: ast.AST, functions: dict) -> list[tuple]:
    found = []
    seen = set()

    def consider(function) -> None:
        if function.name in seen:
            return
        seen.add(function.name)
        statements = _pre_stay_body(function.body)
        line = _exit_in_statements(statements)
        if line:
            found.append((statements, line))
        for name in _calls(statements):
            callee = functions.get(name)
            if callee is not None:
                consider(callee)

    module_statements = _pre_stay_body(tree.body)
    line = _exit_in_statements(module_statements)
    if line:
        found.append((module_statements, line))
    for name in _calls(module_statements):
        callee = functions.get(name)
        if callee is not None:
            consider(callee)
    return found


def _mentioned_settings(nodes, blocking: dict[str, dict]) -> list[str]:
    texts = []
    for node in nodes:
        for child in ast.walk(node):
            if isinstance(child, ast.Constant) and isinstance(child.value, str):
                texts.append(child.value)
    if not texts:
        return []
    named = []
    for name in blocking:
        pattern = rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])"
        if any(re.search(pattern, text) for text in texts):
            named.append(name)
    return named

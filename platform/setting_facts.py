"""Find setup setting names without executing the uploaded source.

The model still decides which settings are required and who supplies them.
This module only reports names that are literally present, and whether the
source already shows a default. A default is a reason to keep the setting
optional. It is not a decision that the value is correct.
"""

import ast
import json
import re
from dataclasses import dataclass
from pathlib import PurePosixPath

from platform.discovery import is_environment_template

_NAME = r"[A-Za-z_][A-Za-z0-9_]*"
_PLACEHOLDER = re.compile(r"\$\{(?P<name>" + _NAME + r")(?::(?P<default>[^}]*))?\}")
_CALL_ACCESS = re.compile(
    r"\b(?:System\.getenv|Environment\.GetEnvironmentVariable|os\.(?:Getenv|LookupEnv)|(?:std::)?env::var(?:_os)?)\s*\(\s*['\"](?P<call>" + _NAME + r")['\"]"
    r"|(?<![\w.])getenv\s*\(\s*['\"](?P<getter>" + _NAME + r")['\"]"
)
_PROPERTY_ACCESS = re.compile(
    r"\b(?:process|import\.meta)\.env\s*(?:\.\s*(?P<member>" + _NAME + r")\b|\[\s*['\"](?P<index>" + _NAME + r")['\"]\s*\])"
    r"|\bENV(?:\s*\[\s*|\.fetch\s*\(\s*)['\"](?P<ruby>" + _NAME + r")['\"]"
)
_DECLARATION = re.compile(r"^\s*(?:export\s+)?(?P<name>" + _NAME + r")\s*=")
_SHELL = re.compile(r"\$(?:env:|\{)?(?P<name>" + _NAME + r")(?:\}|\b)")
_POWERSHELL_ENV = re.compile(r"\$(?:env:(?P<name>" + _NAME + r")\b|\{env:(?P<braced>" + _NAME + r")\})", re.IGNORECASE)
_DOCKER_INSTRUCTION = re.compile(
    r"^\s*(?P<kind>ENV|ARG)\s+(?P<name>" + _NAME + r")(?:(?:=|[ \t]+)(?P<value>\S+))?",
    re.IGNORECASE,
)
_COMPOSE_LIST = re.compile(r"^-\s*(?P<name>" + _NAME + r")(?:=(?P<value>.*))?$")
_COMPOSE_MAP = re.compile(r"^(?P<name>" + _NAME + r")\s*:\s*(?P<value>.*)$")
_CONFIGURATION_LIMIT = 64


@dataclass(frozen=True)
class SettingFact:
    """One named setting and the lines that mention it."""

    lines: frozenset[int]
    has_default: bool = False
    empty_default: bool = False

    def merge(self, other: "SettingFact") -> "SettingFact":
        # Optional only when every occurrence supplies a default.
        # An empty literal does not erase a separate usable default.
        usable = ((self.has_default and not self.empty_default)
                  or (other.has_default and not other.empty_default))
        return SettingFact(self.lines | other.lines,
                           self.has_default and other.has_default,
                           (self.empty_default or other.empty_default) and not usable)


@dataclass(frozen=True)
class ConfigurationFact:
    """A file setting name. It is a candidate, not an environment variable."""

    name: str
    line: int


@dataclass(frozen=True)
class SourceInspection:
    settings: dict[str, SettingFact]
    configuration: tuple[ConfigurationFact, ...] = ()


def inspect_source(path: str, content: bytes) -> SourceInspection:
    """Read setting names from one source file."""
    if path.endswith(".py"):
        return SourceInspection(python_settings(content))
    try:
        lines = content.decode("utf-8-sig").splitlines()
    except UnicodeError:
        return SourceInspection({})
    name = PurePosixPath(path).name.casefold()
    if name.startswith("appsettings") and name.endswith(".json"):
        return _appsettings(path, content, lines)
    if _is_dockerfile(name):
        return SourceInspection(_docker_instructions(lines))
    if _is_compose(name):
        return SourceInspection(_compose_environment(lines))
    if name.startswith("application.") and name.endswith((".properties", ".yml", ".yaml")):
        return SourceInspection(_placeholders(lines))
    if name.endswith((".java", ".kt", ".kts")):
        return SourceInspection(_combine(_annotated_values(lines), _runtime_calls(lines)))
    if name.endswith(".cs"):
        return SourceInspection(_runtime_calls(lines, path=path), _dotnet_configuration(lines))
    if path.endswith(".json"):
        return SourceInspection(_json_environment(path, content, lines))
    return SourceInspection(_runtime_calls(lines, path=path))


def python_settings(content: bytes, *, tree: ast.AST | None = None) -> dict[str, SettingFact]:
    """Read literal os.environ / os.getenv names from a Python module."""
    if tree is None:
        try:
            tree = ast.parse(content.decode("utf-8-sig"))
        except (SyntaxError, UnicodeError, RecursionError):
            return {}
    modules, mappings, getters = set(), set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.asname or alias.name for alias in node.names if alias.name == "os")
        elif isinstance(node, ast.ImportFrom) and node.module == "os":
            mappings.update(alias.asname or alias.name for alias in node.names if alias.name == "environ")
            getters.update(alias.asname or alias.name for alias in node.names if alias.name == "getenv")

    def environment(node) -> bool:
        return (isinstance(node, ast.Name) and node.id in mappings or
                isinstance(node, ast.Attribute) and node.attr == "environ"
                and isinstance(node.value, ast.Name) and node.value.id in modules)

    found: dict[str, SettingFact] = {}
    for node in ast.walk(tree):
        key = None
        has_default = False
        empty_default = False
        if isinstance(node, ast.Subscript) and environment(node.value):
            key = node.slice
        elif isinstance(node, ast.Call):
            function = node.func
            supported = (isinstance(function, ast.Name) and function.id in getters or
                isinstance(function, ast.Attribute) and (
                    function.attr == "getenv" and isinstance(function.value, ast.Name) and function.value.id in modules
                    or function.attr in {"get", "setdefault"} and environment(function.value)))
            if supported:
                key = node.args[0] if node.args else next((item.value for item in node.keywords if item.arg == "key"), None)
                expression = node.args[1] if len(node.args) >= 2 else next(
                    (item.value for item in node.keywords if item.arg in {"default", "value"}), None)
                has_default, empty_default = _default_flags(expression)
        if isinstance(key, ast.Constant) and isinstance(key.value, str):
            _add(found, key.value, range(key.lineno, getattr(key, "end_lineno", key.lineno) + 1), has_default, empty_default)
    for name, fact in _secret_map_reads(tree).items():
        current = found.get(name)
        found[name] = fact if current is None else current.merge(fact)
    return found


def link_python_settings(files: dict[str, bytes]) -> dict[str, dict[str, SettingFact]]:
    """Record settings passed into a function that reads the environment.

    A project often wraps os.environ in a helper, then wraps that helper again. A call
    such as helper("SETTING", "default") is the environment read, including when the
    helper lives in another file of the same upload. The default makes the setting optional.
    """
    trees: dict[str, ast.AST] = {}
    for path, content in files.items():
        if not path.endswith(".py") or len(content) > 1_048_576 or b"\x00" in content[:1024]:
            continue
        try:
            trees[path] = ast.parse(content.decode("utf-8-sig"))
        except (SyntaxError, UnicodeError, RecursionError):
            continue

    def environment_reader(function: ast.AST, tree: ast.AST) -> int | None:
        modules, mappings, getters = set(), set(), set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules.update(alias.asname or alias.name for alias in node.names if alias.name == "os")
            elif isinstance(node, ast.ImportFrom) and node.module == "os":
                mappings.update(alias.asname or alias.name for alias in node.names if alias.name == "environ")
                getters.update(alias.asname or alias.name for alias in node.names if alias.name == "getenv")

        def environment(node) -> bool:
            return (isinstance(node, ast.Name) and node.id in mappings or
                    isinstance(node, ast.Attribute) and node.attr == "environ"
                    and isinstance(node.value, ast.Name) and node.value.id in modules)

        params = [arg.arg for arg in function.args.args]
        for child in ast.walk(function):
            passed = None
            if isinstance(child, ast.Subscript) and environment(child.value):
                passed = child.slice
            elif isinstance(child, ast.Call):
                target = child.func
                reads = (isinstance(target, ast.Name) and target.id in getters or
                         isinstance(target, ast.Attribute) and (
                             target.attr == "getenv" and isinstance(target.value, ast.Name) and target.value.id in modules
                             or target.attr in {"get", "setdefault"} and environment(target.value)))
                if reads and child.args:
                    passed = child.args[0]
            if isinstance(passed, ast.Name) and passed.id in params:
                return params.index(passed.id)
        return None

    resolvers: dict[tuple[str, str], tuple[int, ast.AST]] = {}
    for path, tree in trees.items():
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                index = environment_reader(node, tree)
                if index is not None:
                    resolvers[(path, node.name)] = (index, node)

    def imported_names(tree: ast.AST, path: str) -> dict[str, tuple[str, str]]:
        found = {}
        parent = PurePosixPath(path).parent
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom):
                continue
            root = parent
            for _ in range(max(node.level - 1, 0)):
                root = root.parent
            module = (node.module or "").replace(".", "/")
            if node.level:
                base = str(root / module) if module else str(root)
            elif module:
                base = module
            else:
                continue
            target = next((item for item in (base + ".py", base + "/__init__.py") if item in files), None)
            if target is None:
                continue
            for alias in node.names:
                found[alias.asname or alias.name] = (target, alias.name)
        return found

    changed = True
    while changed:
        changed = False
        for path, tree in trees.items():
            imports = imported_names(tree, path)
            known = {name for (origin, name) in resolvers if origin == path}
            known.update(local for local, target in imports.items() if target in resolvers)
            for node in ast.walk(tree):
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) or (path, node.name) in resolvers:
                    continue
                params = [arg.arg for arg in node.args.args]
                for child in ast.walk(node):
                    if not isinstance(child, ast.Call) or not isinstance(child.func, ast.Name) or child.func.id not in known:
                        continue
                    if child.args and isinstance(child.args[0], ast.Name) and child.args[0].id in params:
                        resolvers[(path, node.name)] = (params.index(child.args[0].id), node)
                        changed = True
                        break

    found: dict[str, dict[str, SettingFact]] = {}
    for path, tree in trees.items():
        imports = imported_names(tree, path)
        local_to_resolver = {name: (path, name) for (origin, name) in resolvers if origin == path}
        for local, target in imports.items():
            if target in resolvers:
                local_to_resolver[local] = target
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
                continue
            resolver = local_to_resolver.get(node.func.id)
            if resolver is None:
                continue
            index, function = resolvers[resolver]
            key = node.args[index] if index < len(node.args) else next(
                (item.value for item in node.keywords if item.arg == function.args.args[index].arg), None)
            if not isinstance(key, ast.Constant) or not isinstance(key.value, str):
                continue
            explicit = node.args[index + 1] if len(node.args) > index + 1 else next(
                (item.value for item in node.keywords if item.arg in {"default", "value"}), None)
            has_default, empty_default = _default_flags(explicit if explicit is not None else _parameter_default(function, index))
            bucket = found.setdefault(path, {})
            _add(bucket, key.value, range(node.lineno, getattr(node, "end_lineno", node.lineno) + 1), has_default, empty_default)
        _apply_fallback_defaults(tree, set(local_to_resolver), found.setdefault(path, {}))
    return found


_SECRET_LOADER = re.compile(r"(load|get|read|fetch|from_env)", re.I)


def _is_secret_loader(name: str, module: str = "") -> bool:
    """A function the source itself uses to load a secret or environment mapping."""
    text = f"{module}.{name}"
    return "secret" in text.casefold() and bool(_SECRET_LOADER.search(text))


def _secret_map_reads(tree: ast.AST) -> dict[str, SettingFact]:
    """Literal reads from a secret-loader mapping. An ordinary dict.get is not a setting."""
    modules, mappings, getters = _os_bindings(tree)
    imported_modules = _imported_modules(tree)
    loaders = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            for alias in node.names:
                if _is_secret_loader(alias.name, module):
                    loaders.add(alias.asname or alias.name)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and _returns_environment_mapping(node, modules, mappings, getters):
            loaders.add(node.name)
    if not loaders:
        return {}
    bags = set()
    assigns = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    assigns.append((target.id, node.value))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            assigns.append((node.target.id, node.value))
    changed = True
    while changed:
        changed = False
        for name, value in assigns:
            if name in bags or not _loader_value(value, loaders, bags, imported_modules):
                continue
            bags.add(name)
            changed = True
    found: dict[str, SettingFact] = {}
    for node in ast.walk(tree):
        key = default = None
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in {"get", "setdefault"}:
            if not _bag_receiver(node.func.value, loaders, bags, imported_modules) or not node.args:
                continue
            key = node.args[0]
            default = node.args[1] if len(node.args) > 1 else next(
                (item.value for item in node.keywords if item.arg in {"default", "value"}), None)
        elif isinstance(node, ast.Subscript) and _bag_receiver(node.value, loaders, bags, imported_modules):
            key = node.slice
        if not isinstance(key, ast.Constant) or not isinstance(key.value, str):
            continue
        has_default, empty_default = _default_flags(default)
        _add(found, key.value, range(node.lineno, getattr(node, "end_lineno", node.lineno) + 1), has_default, empty_default)
    return found


def _os_bindings(tree: ast.AST) -> tuple[set[str], set[str], set[str]]:
    modules, mappings, getters = set(), set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.asname or alias.name for alias in node.names if alias.name == "os")
        elif isinstance(node, ast.ImportFrom) and node.module == "os":
            mappings.update(alias.asname or alias.name for alias in node.names if alias.name == "environ")
            getters.update(alias.asname or alias.name for alias in node.names if alias.name == "getenv")
    return modules, mappings, getters


def _imported_modules(tree: ast.AST) -> set[str]:
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.asname or alias.name.split(".", 1)[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            names.add(node.module.split(".", 1)[0])
    return names


def _reads_environment(node: ast.AST, modules: set[str], mappings: set[str], getters: set[str]) -> bool:
    if isinstance(node, ast.Subscript):
        return _environment_value(node.value, modules, mappings)
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    return (isinstance(func, ast.Name) and func.id in getters
            or isinstance(func, ast.Attribute) and (
                func.attr == "getenv" and isinstance(func.value, ast.Name) and func.value.id in modules
                or func.attr in {"get", "setdefault"} and _environment_value(func.value, modules, mappings)))


def _environment_value(node: ast.AST, modules: set[str], mappings: set[str]) -> bool:
    return (isinstance(node, ast.Name) and node.id in mappings
            or isinstance(node, ast.Attribute) and node.attr == "environ"
            and isinstance(node.value, ast.Name) and node.value.id in modules)


def _loader_value(value: ast.AST, loaders: set[str], bags: set[str], imported_modules: set[str]) -> bool:
    if isinstance(value, ast.Name):
        return value.id in bags
    if not isinstance(value, ast.Call):
        return False
    func = value.func
    if isinstance(func, ast.Name):
        return func.id in loaders
    if not isinstance(func, ast.Attribute) or func.attr not in loaders:
        return False
    # json.load is not a call to a local function named load.
    return not (isinstance(func.value, ast.Name) and func.value.id in imported_modules)


def _bag_receiver(node: ast.AST, loaders: set[str], bags: set[str], imported_modules: set[str]) -> bool:
    return (isinstance(node, ast.Name) and node.id in bags) or _loader_value(node, loaders, bags, imported_modules)


def _returns_environment_mapping(function: ast.AST, modules: set[str], mappings: set[str], getters: set[str]) -> bool:
    """A helper that reads the environment and returns a mapping of those values."""
    reads = any(_reads_environment(node, modules, mappings, getters) for node in ast.walk(function))
    returns = any(isinstance(node, ast.Return) and isinstance(node.value, ast.Dict) for node in function.body)
    return reads and returns


def _default_flags(expression) -> tuple[bool, bool]:
    """A missing expression is no default. An empty string or None is not a usable default."""
    if expression is None:
        return False, False
    if isinstance(expression, ast.Constant) and (expression.value is None or expression.value == ""):
        return True, True
    return True, False


def _apply_fallback_defaults(tree: ast.AST, resolver_names: set[str], bucket: dict[str, SettingFact]) -> None:
    """A literal returned when an environment read is missing is that setting's default."""
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _fallback_in_function(node, resolver_names, bucket)


def _fallback_in_function(function: ast.AST, resolver_names: set[str], bucket: dict[str, SettingFact]) -> None:
    reads: dict[str, str] = {}

    def scan(body: list) -> None:
        for statement in body:
            target, value = _assigned_name(statement)
            if target and isinstance(value, ast.Call):
                key = _setting_without_default(value, resolver_names)
                if key:
                    reads[target] = key
            if isinstance(statement, ast.If):
                _note_fallback(statement.test, statement.body, statement.orelse, reads, bucket)
                scan(statement.body)
                scan(statement.orelse)
            elif isinstance(statement, ast.Try):
                scan(statement.body)
                scan(statement.orelse)
                scan(statement.finalbody)
                for handler in statement.handlers:
                    scan(handler.body)
            elif isinstance(statement, (ast.For, ast.While, ast.AsyncFor)):
                scan(statement.body)
                scan(statement.orelse)
            elif isinstance(statement, (ast.With, ast.AsyncWith)):
                scan(statement.body)

    scan(function.body)


def _assigned_name(statement: ast.AST) -> tuple[str | None, ast.AST | None]:
    if isinstance(statement, ast.Assign) and len(statement.targets) == 1 and isinstance(statement.targets[0], ast.Name):
        return statement.targets[0].id, statement.value
    if isinstance(statement, ast.AnnAssign) and isinstance(statement.target, ast.Name):
        return statement.target.id, statement.value
    return None, None


def _setting_without_default(call: ast.Call, resolver_names: set[str]) -> str | None:
    if not isinstance(call.func, ast.Name) or call.func.id not in resolver_names:
        return None
    if not call.args or not isinstance(call.args[0], ast.Constant) or not isinstance(call.args[0].value, str):
        return None
    if len(call.args) > 1 or any(item.arg in {"default", "value"} for item in call.keywords):
        return None
    return call.args[0].value


def _note_fallback(test: ast.AST, body: list, orelse: list, reads: dict[str, str], bucket: dict[str, SettingFact]) -> None:
    literal = _fallback_literal(body) or _fallback_literal(orelse)
    if literal is None:
        return
    has_default, empty_default = _default_flags(literal)
    if not has_default:
        return
    for name in _tested_names(test):
        key = reads.get(name)
        if key:
            _upgrade_default(bucket, key, empty_default)


def _fallback_literal(body: list) -> ast.AST | None:
    for statement in body:
        if isinstance(statement, ast.Return) and isinstance(statement.value, ast.Constant):
            return statement.value
        target, value = _assigned_name(statement)
        if target and isinstance(value, ast.Constant):
            return value
    return None


def _tested_names(test: ast.AST) -> set[str]:
    if isinstance(test, ast.Compare) and isinstance(test.left, ast.Name) and any(isinstance(op, (ast.Is, ast.IsNot, ast.Eq, ast.NotEq)) for op in test.ops):
        return {test.left.id}
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not) and isinstance(test.operand, ast.Name):
        return {test.operand.id}
    if isinstance(test, ast.BoolOp):
        names = set()
        for value in test.values:
            names.update(_tested_names(value))
        return names
    return set()


def _upgrade_default(bucket: dict[str, SettingFact], name: str, empty_default: bool) -> None:
    current = bucket.get(name)
    if current is None or current.has_default:
        return
    bucket[name] = SettingFact(current.lines, True, empty_default)


def _parameter_default(function: ast.AST, index: int):
    """The default on the parameter after the setting name, when the call omits it."""
    args = function.args.args
    slot = index + 1
    if slot >= len(args):
        return None
    defaults = function.args.defaults
    offset = slot - (len(args) - len(defaults))
    if offset < 0 or offset >= len(defaults):
        return None
    return defaults[offset]


def _add(found: dict[str, SettingFact], name: str, lines, has_default: bool, empty_default: bool = False) -> None:
    fact = SettingFact(frozenset(lines), has_default, empty_default)
    current = found.get(name)
    found[name] = fact if current is None else current.merge(fact)


def _combine(*groups: dict[str, SettingFact]) -> dict[str, SettingFact]:
    found: dict[str, SettingFact] = {}
    for group in groups:
        for name, fact in group.items():
            current = found.get(name)
            found[name] = fact if current is None else current.merge(fact)
    return found


def _lines_of_key(lines: list[str], key: str) -> list[int]:
    pattern = re.compile(re.escape(json.dumps(key)) + r"\s*:")
    return [number for number, line in enumerate(lines, 1) if pattern.search(line)]


def _json_environment(path: str, content: bytes, lines: list[str]) -> dict[str, SettingFact]:
    try:
        document = json.loads(content.decode("utf-8-sig"))
    except (ValueError, RecursionError):
        return {}
    keys: set[str] = set()
    if (PurePosixPath(path).name.casefold() == "local.settings.json" and isinstance(document, dict)
            and isinstance(document.get("Values"), dict) and "IsEncrypted" in document):
        keys.update(document["Values"])
    pending = [document]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            for key, child in value.items():
                if key in {"env", "environment"} and isinstance(child, dict):
                    keys.update(child)
                elif isinstance(child, (dict, list)):
                    pending.append(child)
        elif isinstance(value, list):
            pending.extend(child for child in value if isinstance(child, (dict, list)))
    found: dict[str, SettingFact] = {}
    for key in keys:
        if re.fullmatch(_NAME, key):
            numbers = _lines_of_key(lines, key)
            if numbers:
                _add(found, key, numbers, False)
    return found


def _appsettings(path: str, content: bytes, lines: list[str]) -> SourceInspection:
    try:
        document = json.loads(content.decode("utf-8-sig"))
    except (ValueError, RecursionError):
        return SourceInspection({})
    settings = _json_environment(path, content, lines)
    configuration: list[ConfigurationFact] = []

    def walk(value, prefix: str) -> None:
        if len(configuration) >= _CONFIGURATION_LIMIT:
            return
        if isinstance(value, dict):
            for key, child in value.items():
                walk(child, f"{prefix}:{key}" if prefix else str(key))
        elif isinstance(value, list):
            for child in value:
                walk(child, prefix)
        elif isinstance(value, str) and prefix and prefix not in {"env", "environment"}:
            number = next(iter(_lines_of_key(lines, prefix.split(":")[-1])), None)
            if number is not None:
                configuration.append(ConfigurationFact(prefix, number))
            for match in _PLACEHOLDER.finditer(value):
                if number is not None:
                    _add(settings, match.group("name"), [number], match.group("default") is not None)

    walk(document, "")
    return SourceInspection(settings, tuple(configuration[:_CONFIGURATION_LIMIT]))


def _placeholders(lines: list[str]) -> dict[str, SettingFact]:
    found: dict[str, SettingFact] = {}
    for number, line in enumerate(lines, 1):
        if _is_comment(line):
            continue
        for match in _PLACEHOLDER.finditer(line):
            _add(found, match.group("name"), [number], match.group("default") is not None)
    return found


_DOTNET_CONFIGURATION = re.compile(
    r"""(?:Configuration|_configuration|config|_config|builder\.Configuration|Configuration\.GetSection\([^)]*\))\s*\[\s*"(?P<index>[^"\n]{1,160})"\s*\]"""
    r"""|\bGetConnectionString\(\s*"(?P<connection>[^"\n]{1,120})"\s*\)"""
    r"""|\bGetValue<[^>]+>\(\s*"(?P<typed>[^"\n]{1,160})"\s*(?:,|\))""")


def _dotnet_configuration(lines: list[str]) -> tuple[ConfigurationFact, ...]:
    """IConfiguration reads in C# name appsettings keys. The key spelling is kept as written."""
    found: list[ConfigurationFact] = []
    seen = set()
    for number, line in enumerate(lines, 1):
        if _is_comment(line):
            continue
        for match in _DOTNET_CONFIGURATION.finditer(line):
            key = match.group("index") or match.group("typed") or ("ConnectionStrings:" + match.group("connection"))
            if key in seen or len(found) >= _CONFIGURATION_LIMIT:
                continue
            seen.add(key)
            found.append(ConfigurationFact(key, number))
    return tuple(found)


def _annotated_values(lines: list[str]) -> dict[str, SettingFact]:
    found: dict[str, SettingFact] = {}
    for number, line in enumerate(lines, 1):
        if "@Value" not in line and "@value" not in line:
            continue
        for match in _PLACEHOLDER.finditer(line):
            _add(found, match.group("name"), [number], match.group("default") is not None)
    return found


def _runtime_calls(lines: list[str], *, path: str = "") -> dict[str, SettingFact]:
    template = bool(path) and (PurePosixPath(path).name.casefold().startswith(".env") or is_environment_template(path))
    script = path.endswith((".sh", ".bash", ".ps1"))
    found: dict[str, SettingFact] = {}
    for number, line in enumerate(lines, 1):
        if _is_comment(line):
            continue
        for match in _CALL_ACCESS.finditer(line):
            _add(found, _matched_name(match), [number], _call_has_default(line, match))
        for match in _PROPERTY_ACCESS.finditer(line):
            _add(found, _matched_name(match), [number], _operator_has_default(line, match))
        if template or script:
            declared = _DECLARATION.search(line)
            if declared:
                _add(found, declared.group("name"), [number], True)
            if script:
                expression = _POWERSHELL_ENV if path.casefold().endswith(".ps1") else _SHELL
                for match in expression.finditer(line):
                    _add(found, _matched_name(match), [number], False)
    return found


def _docker_instructions(lines: list[str]) -> dict[str, SettingFact]:
    found: dict[str, SettingFact] = {}
    for number, line in enumerate(lines, 1):
        if _is_comment(line):
            continue
        match = _DOCKER_INSTRUCTION.match(line.strip())
        if match is None:
            continue
        _add(found, match.group("name"), [number], match.group("value") is not None)
    return found


def _compose_environment(lines: list[str]) -> dict[str, SettingFact]:
    found: dict[str, SettingFact] = {}
    in_environment = False
    section_indent = 0
    for number, line in enumerate(lines, 1):
        if not line.strip() or _is_comment(line):
            continue
        indent = len(line) - len(line.lstrip(" "))
        stripped = line.strip()
        if re.fullmatch(r"environment\s*:", stripped):
            in_environment = True
            section_indent = indent
            continue
        if in_environment and indent <= section_indent:
            in_environment = False
        if not in_environment:
            continue
        match = _COMPOSE_LIST.match(stripped) or _COMPOSE_MAP.match(stripped)
        if match is not None:
            _add(found, match.group("name"), [number], bool(match.group("value")))
    return found


def _matched_name(match: re.Match) -> str:
    return next(value for value in match.groupdict().values() if value is not None)


def _call_has_default(line: str, match: re.Match) -> bool:
    return re.match(r"\s*,", line[match.end():]) is not None or _operator_has_default(line, match)


def _operator_has_default(line: str, match: re.Match) -> bool:
    return re.match(r"\s*(\?\?|\|\|)", line[match.end():]) is not None


def _is_comment(line: str) -> bool:
    stripped = line.lstrip()
    return stripped.startswith(("#", "//"))


def _is_dockerfile(name: str) -> bool:
    return name == "dockerfile" or name.startswith("dockerfile.") or name.endswith(".dockerfile") or name == "containerfile"


def _is_compose(name: str) -> bool:
    return name.startswith(("docker-compose", "compose.")) and name.endswith((".yml", ".yaml"))

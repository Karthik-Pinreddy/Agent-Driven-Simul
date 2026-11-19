"""Verified facts for one or more uploads. The agent decides from this pack."""

import ast
import re
import sys

_MANIFESTS = {
    "requirements.txt", "requirements.in", "pyproject.toml", "pipfile", "package.json",
    "go.mod", "pom.xml", "build.gradle", "build.gradle.kts", "cargo.toml", "composer.json",
    "gemfile", "global.json",
}
_SKIP_DIRS = {"test", "tests", "__tests__", "__pycache__", "node_modules", "vendor", ".venv", "venv", "dist", "build"}
_SETTING_LIMIT = 120
_PARAMETER_LIMIT = 120
_IMPORT_LIMIT = 40


def _manifests(files: dict[str, bytes]) -> list[str]:
    return [path for path in sorted(files) if path.rsplit("/", 1)[-1].casefold() in _MANIFESTS][:20]


def build_fact_pack(repositories: dict[str, dict[str, bytes]]) -> dict:
    from platform.facts.languages import runtime_versions
    from platform.facts.programs import program_files
    from platform.stages.services.match import client_ids
    snapshots = []
    for repository_id, files in repositories.items():
        settings, settings_truncated = _settings(files)
        parameters, parameters_truncated = _parameters(files, {item["name"] for item in settings})
        snapshots.append({
            "repository_id": repository_id,
            "runtimes": runtime_versions(files),
            "manifests": _manifests(files),
            "clients": client_ids(files),
            "programs": program_files(files),
            "settings": settings,
            "settings_truncated": settings_truncated,
            "parameters": parameters,
            "parameters_truncated": parameters_truncated,
            "missing_imports": _missing_local_imports(files),
            "start_blocks": _start_blocks(files),
        })
    return {"repositories": snapshots}


def _start_blocks(files: dict[str, bytes]) -> list[dict]:
    from platform.facts.programs import start_exit_settings
    return start_exit_settings(files)[:40]


def _usable_default(fact) -> bool:
    """An empty string or None is not a value the program can use."""
    return bool(fact.has_default and not fact.empty_default)


def _skipped(path: str) -> bool:
    return any(part.casefold() in _SKIP_DIRS for part in path.split("/")[:-1])


def _settings(files: dict[str, bytes]) -> tuple[list[dict], bool]:
    """Environment and configuration names the source reads, with the line and any default."""
    from platform.setting_facts import inspect_source, link_python_settings
    found: dict[tuple[str, str], tuple[int, bool]] = {}
    for path, content in files.items():
        if _skipped(path) or not content or len(content) > 1024 * 1024 or b"\x00" in content[:1024]:
            continue
        for name, fact in inspect_source(path, content).settings.items():
            if not fact.lines:
                continue
            found[(path, name)] = (min(fact.lines), _usable_default(fact))
    for path, names in link_python_settings(files).items():
        if _skipped(path):
            continue
        for name, fact in names.items():
            if not fact.lines:
                continue
            line, has_default = found.get((path, name), (min(fact.lines), _usable_default(fact)))
            found[(path, name)] = (line, has_default and _usable_default(fact))
    rows = [{"name": name, "path": path, "line": line, "has_default": has_default}
            for (path, name), (line, has_default) in sorted(found.items(), key=lambda item: (item[0][0], item[1][0], item[0][1]))]
    return rows[:_SETTING_LIMIT], len(rows) > _SETTING_LIMIT


def _parameters(files: dict[str, bytes], setting_names: set[str]) -> tuple[list[dict], bool]:
    """Function parameters that are not environment reads. A parameter is not a setup input."""
    found = []
    seen = set()
    for path, content in sorted(files.items()):
        if _skipped(path) or not path.endswith(".py") or not content or len(content) > 1024 * 1024 or b"\x00" in content[:1024]:
            continue
        try:
            tree = ast.parse(content.decode("utf-8-sig"))
        except (SyntaxError, UnicodeError, RecursionError):
            continue
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for arg in (*node.args.args, *node.args.kwonlyargs):
                if arg.arg in {"self", "cls"} or arg.arg in setting_names or arg.arg in seen:
                    continue
                seen.add(arg.arg)
                found.append({"name": arg.arg, "path": path, "line": arg.lineno})
    return found[:_PARAMETER_LIMIT], len(found) > _PARAMETER_LIMIT


def _missing_local_imports(files: dict[str, bytes]) -> list[dict]:
    """Local imports whose module file is not in the upload."""
    found = []
    seen = set()
    for path, content in sorted(files.items()):
        if _skipped(path) or not path.endswith(".py") or not content or len(content) > 1024 * 1024 or b"\x00" in content[:1024]:
            continue
        try:
            tree = ast.parse(content.decode("utf-8-sig"))
        except (SyntaxError, UnicodeError, RecursionError):
            continue
        package = _package_name(path)
        for node in ast.walk(tree):
            targets = []
            if isinstance(node, ast.ImportFrom):
                target = _resolve_import(package, node.level or 0, node.module)
                if target:
                    targets.append(target)
            elif isinstance(node, ast.Import):
                targets.extend(alias.name for alias in node.names)
            for module in targets:
                if not module or module in seen or not _local_package(module, files) or _module_present(module, files):
                    continue
                seen.add(module)
                found.append({"path": path, "line": node.lineno, "module": module})
                if len(found) >= _IMPORT_LIMIT:
                    return found
    return found


def _package_name(path: str) -> str:
    parts = path.split("/")
    if parts[-1] == "__init__.py":
        return ".".join(parts[:-1])
    return ".".join(parts[:-1])


def _resolve_import(package: str, level: int, module: str | None) -> str | None:
    if not level:
        return module
    parts = [part for part in package.split(".") if part]
    if level > len(parts):
        return None
    base = parts[:len(parts) - (level - 1)]
    if module:
        base.extend(part for part in module.split(".") if part)
    return ".".join(base) if base else None


def _local_package(module: str, files: dict[str, bytes]) -> bool:
    root = module.split(".", 1)[0]
    return f"{root}.py" in files or f"{root}/__init__.py" in files


def _module_present(module: str, files: dict[str, bytes]) -> bool:
    slash = "/".join(module.split("."))
    return f"{slash}.py" in files or f"{slash}/__init__.py" in files


def start_import_error(start: list, files: dict[str, bytes]) -> str | None:
    """Reject a start that loads a package whose module file is not in the upload."""
    tokens = [item for item in start if isinstance(item, str)]
    if not tokens or tokens[0] not in {"python", "python3"}:
        return None
    missing = _missing_local_imports(files)
    if "-c" in tokens:
        code = " ".join(tokens[tokens.index("-c") + 1:])
        if "import" not in code:
            return None
        return _import_start_message(missing)
    if "-m" in tokens:
        index = tokens.index("-m")
        module = tokens[index + 1].split(":", 1)[0] if index + 1 < len(tokens) else ""
        broken = _broken_import(module, missing) or _init_import(module, missing)
        if broken is not None:
            return _import_start_message([broken])
    for path in _started_files(tokens):
        broken = _file_imports_missing(path, files, missing)
        if broken is not None:
            return _import_start_message([broken])
    return None


def missing_install_error(start: list, commands: list, files: dict[str, bytes]) -> str | None:
    """Reject a plan that installs packages but omits one the start import chain loads."""
    tokens = [item for item in start if isinstance(item, str)]
    if not tokens or tokens[0] not in {"python", "python3"} or not _has_package_install(commands):
        return None
    installed = _installed_distributions(commands, files)
    missing = _missing_third_party(tokens, files, installed)
    if not missing:
        return None
    item = missing[0]
    names = ", ".join(dict.fromkeys(entry["module"] for entry in missing))
    return (f"{item['path']} line {item['line']} imports {item['module']}, and the install commands do not install it. "
            f"Install the third-party packages imported by the start file and by the uploaded modules it imports: {names}.")


# A library is listed only when its download takes a literal resource name and the sandbox
# proxy or a world-writable directory would make that download fail. The resource names come
# from the source. Projects that never call one of these downloads are unchanged.
_DATA_LIBRARIES = {
    "nltk": {
        "directory": "NLTK_DATA",
        "proxy": "NLTK_ALLOW_PROXIED_URLOPEN",
        "proxy_value": "1",
        "root": "/work/source/",
        "rejected": ("/tmp/nltk_data", "/usr/local/nltk_data"),
    },
}
_RESOURCE_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")


def library_data_error(start: list, commands: list, environment: dict, files: dict[str, bytes]) -> str | None:
    """Reject a plan that installs packages but does not fetch a named resource the start reaches."""
    if not _has_package_install(commands):
        return None
    downloads = _library_downloads(start, files)
    if not downloads:
        return None
    words = _command_words(commands)
    missing = [item for item in downloads if item["name"] not in words]
    if missing:
        return _library_message(missing[0], downloads)
    return _library_place_error(downloads, commands, environment)


def start_file_error(start: list, files: dict[str, bytes]) -> str | None:
    """Reject a script that Python cannot run, or a file whose process exits."""
    tokens = [item for item in start if isinstance(item, str)]
    if not tokens or tokens[0] not in {"python", "python3", "node", "nodejs"}:
        return None
    for path in _started_files(tokens):
        content = files.get(path)
        if not content:
            continue
        text = content.decode("utf-8", "replace")
        if path.endswith(".py"):
            line = _relative_import_line(text)
            if line is not None:
                return (f"{path} line {line} uses a relative import, so Python cannot run that file as a script. "
                        "Start a file that is in the upload and stays running.")
    return None


def _started_files(tokens: list[str]) -> list[str]:
    files = []
    skip = False
    for token in tokens[1:]:
        if skip:
            skip = False
            continue
        if token in {"-c", "-m"}:
            skip = True
            continue
        if token.startswith("-"):
            continue
        if token.endswith(".py") or "/" in token:
            files.append(token)
    return files


def _file_imports_missing(path: str, files: dict[str, bytes], missing: list[dict]) -> dict | None:
    for item in missing:
        if item.get("path") == path:
            return item
    content = files.get(path)
    if not content:
        return None
    text = content.decode("utf-8", "replace")
    for item in missing:
        root = str(item.get("module") or "").split(".", 1)[0]
        if root and re.search(rf"(?m)^(?:import|from)\s+{re.escape(root)}\b", text):
            return item
    return None


def _relative_import_line(text: str) -> int | None:
    for number, line in enumerate(text.splitlines(), 1):
        if re.match(r"from\s+\.", line):
            return number
    return None


def _init_import(module: str, missing: list[dict]) -> dict | None:
    """python -m parent.child executes every parent package's __init__.py."""
    parts = [part for part in module.split(".") if part]
    paths = {"/".join(parts[:index]) + "/__init__.py" for index in range(1, len(parts) + 1)}
    for item in missing:
        if item.get("path") in paths:
            return item
    return None


def _broken_import(module: str, missing: list[dict]) -> dict | None:
    if not module:
        return None
    for item in missing:
        name = item.get("module") or ""
        if name == module or name.startswith(module + ".") or module.startswith(name + "."):
            return item
    return None


def _has_package_install(commands: list) -> bool:
    for command in commands or []:
        argv = command.get("argv") if isinstance(command, dict) else command
        if isinstance(argv, list) and "install" in argv and any(token in {"pip", "pip3", "-m"} for token in argv if isinstance(token, str)):
            return True
    return False


def _installed_distributions(commands: list, files: dict[str, bytes]) -> set[str]:
    names = set()
    for command in commands or []:
        argv = command.get("argv") if isinstance(command, dict) else command
        if not isinstance(argv, list):
            continue
        tokens = [item for item in argv if isinstance(item, str)]
        if "install" not in tokens:
            continue
        index = 0
        while index < len(tokens):
            token = tokens[index]
            if token in {"-r", "--requirement"} and index + 1 < len(tokens):
                requirement = files.get(tokens[index + 1].lstrip("./"))
                if requirement:
                    names.update(_requirement_distributions(requirement))
                index += 2
                continue
            if token.startswith("-") or token in {"python", "python3", "pip", "pip3", "install", "wheel", "setuptools"}:
                index += 1
                continue
            if token == "-m":
                index += 2
                continue
            names.add(_distribution_key(token))
            index += 1
    return names


def _requirement_distributions(content: bytes) -> set[str]:
    names = set()
    for raw in content.decode("utf-8", "replace").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        names.add(_distribution_key(line))
    return names


def _library_downloads(start: list, files: dict[str, bytes]) -> list[dict]:
    """Literal resource names downloaded by code the start command reaches."""
    tokens = [item for item in start if isinstance(item, str)]
    pending = [path for path in _files_from_tokens(tokens, files)]
    seen = set(pending)
    found, named = [], set()
    while pending and len(seen) <= 60:
        path = pending.pop(0)
        content = files.get(path)
        if _skipped(path) or not content or len(content) > 1_048_576 or b"\x00" in content[:1024]:
            continue
        try:
            tree = ast.parse(content.decode("utf-8-sig"))
        except (SyntaxError, UnicodeError, RecursionError):
            continue
        _follow_reached(tree, path, files, pending, seen)
        for item in _download_calls(tree, path):
            if item["name"] in named:
                continue
            named.add(item["name"])
            found.append(item)
            if len(found) >= 8:
                return found
    return found


def _files_from_tokens(tokens: list[str], files: dict[str, bytes]) -> list[str]:
    found = []
    skip = False
    for index, token in enumerate(tokens):
        if skip:
            skip = False
            continue
        if token in {"-c", "-m"}:
            if token == "-m" and index + 1 < len(tokens):
                path = _module_file(tokens[index + 1].split(":", 1)[0], files)
                if path:
                    found.append(path)
            skip = True
            continue
        if token.startswith("-") or "://" in token:
            continue
        if token.endswith(".py") and token in files:
            found.append(token)
            continue
        module = token.split(":", 1)[0]
        if ":" in token and module:
            path = _module_file(module, files)
            if path:
                found.append(path)
    return found


def _follow_reached(tree: ast.AST, path: str, files: dict[str, bytes], pending: list[str], seen: set[str]) -> None:
    package = _package_name(path)
    for node in ast.walk(tree):
        modules = []
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = _resolve_import(package, node.level or 0, node.module)
            if base:
                modules.append(base)
                modules.extend(base + "." + alias.name for alias in node.names if alias.name != "*")
        for module in modules:
            queued = _module_file(module, files)
            if queued and queued not in seen:
                seen.add(queued)
                pending.append(queued)
            else:
                _follow_local(module, files, set(), pending, seen)
        if isinstance(node, ast.Call):
            for launched in _launched_files(node, files):
                if launched not in seen:
                    seen.add(launched)
                    pending.append(launched)


def _launched_files(node: ast.Call, files: dict[str, bytes]) -> list[str]:
    func = node.func
    name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""
    if name not in {"Popen", "run", "call", "check_call"} or not node.args or not isinstance(node.args[0], (ast.List, ast.Tuple)):
        return []
    tokens = [elt.value if isinstance(elt, ast.Constant) and isinstance(elt.value, str) else "" for elt in node.args[0].elts]
    return [path for path in _files_from_tokens(tokens, files) if path]


def _download_calls(tree: ast.AST, path: str) -> list[dict]:
    names, functions = _nltk_aliases(tree)
    if not names and not functions:
        return []
    bindings = _name_bindings(tree)
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        library = _download_library(node, names, functions)
        if library is None:
            continue
        for name in _call_resources(node.args[0], bindings):
            found.append({"path": path, "line": node.lineno, "name": name, "library": library})
    return found


def _nltk_aliases(tree: ast.AST) -> tuple[set[str], set[str]]:
    modules, functions = set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".", 1)[0] == "nltk":
                    modules.add((alias.asname or alias.name).split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom) and (node.module or "").split(".", 1)[0] == "nltk":
            for alias in node.names:
                if alias.name == "download":
                    functions.add(alias.asname or alias.name)
    return modules, functions


def _download_library(node: ast.Call, modules: set[str], functions: set[str]) -> str | None:
    func = node.func
    if isinstance(func, ast.Attribute) and func.attr == "download" and isinstance(func.value, ast.Name) and func.value.id in modules:
        return "nltk"
    if isinstance(func, ast.Name) and func.id in functions:
        return "nltk"
    return None


def _name_bindings(tree: ast.AST) -> dict[str, list[str] | None]:
    found: dict[str, list[str] | None] = {}

    def store(name: str, values: list[str] | None) -> None:
        if name in found and found[name] != values:
            found[name] = None
        elif name not in found:
            found[name] = values

    for node in ast.walk(tree):
        if isinstance(node, ast.For) and isinstance(node.target, ast.Name):
            store(node.target.id, _literal_resources(node.iter))
        elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            store(node.targets[0].id, _literal_resources(node.value))
    return found


def _literal_resources(node: ast.AST) -> list[str] | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str) and _RESOURCE_NAME.fullmatch(node.value):
        return [node.value]
    if isinstance(node, (ast.Tuple, ast.List)):
        names = []
        for item in node.elts:
            if not isinstance(item, ast.Constant) or not isinstance(item.value, str) or not _RESOURCE_NAME.fullmatch(item.value):
                return None
            names.append(item.value)
        return names or None
    return None


def _call_resources(arg: ast.AST, bindings: dict[str, list[str] | None]) -> list[str]:
    if isinstance(arg, ast.Constant) and isinstance(arg.value, str) and _RESOURCE_NAME.fullmatch(arg.value):
        return [arg.value]
    if isinstance(arg, ast.Name):
        values = bindings.get(arg.id)
        return list(values or [])
    return []


def _command_words(commands: list) -> set[str]:
    words = set()
    for command in commands or []:
        argv = command.get("argv") if isinstance(command, dict) else command
        if not isinstance(argv, list):
            continue
        for token in argv:
            if isinstance(token, str):
                words.update(re.findall(r"[A-Za-z_][A-Za-z0-9_-]*", token))
    return words


def _command_text(commands: list) -> str:
    parts = []
    for command in commands or []:
        argv = command.get("argv") if isinstance(command, dict) else command
        if isinstance(argv, list):
            parts.extend(token for token in argv if isinstance(token, str))
    return " ".join(parts)


def _library_message(item: dict, downloads: list[dict]) -> str:
    library = _DATA_LIBRARIES[item["library"]]
    names = ", ".join(dict.fromkeys(entry["name"] for entry in downloads if entry["library"] == item["library"]))
    return (f"{item['path']} line {item['line']} downloads {item['name']}. "
            f"Download {names} in an install command. "
            f"Set {library['directory']} in the application environment to one private directory under {library['root']}, "
            f"and set {library['proxy']} to {library['proxy_value']} in that same environment. "
            "Do not use /tmp or /usr/local/nltk_data.")


def _library_place_error(downloads: list[dict], commands: list, environment: dict) -> str | None:
    item = next((entry for entry in downloads if entry["library"] in _DATA_LIBRARIES), None)
    if item is None:
        return None
    library = _DATA_LIBRARIES[item["library"]]
    text = _command_text(commands)
    env = environment if isinstance(environment, dict) else {}
    data = env.get(library["directory"])
    if any(path in text for path in library["rejected"]) or not _private_library_dir(data, library["root"]) or str(env.get(library["proxy"]) or "") != library["proxy_value"]:
        return _library_message(item, downloads)
    return None


def _private_library_dir(path: object, root: str) -> bool:
    if not isinstance(path, str) or not path.startswith(root) or ".." in path.split("/"):
        return False
    rest = path[len(root):]
    return bool(rest.strip("/"))


def _distribution_key(requirement: str) -> str:
    name = requirement.strip().split("[", 1)[0]
    for separator in ("===", "==", "!=", "~=", ">=", "<=", ">", "<", "="):
        name = name.split(separator, 1)[0]
    return re.sub(r"[-_.]+", "", name).casefold()


def _missing_third_party(tokens: list[str], files: dict[str, bytes], installed: set[str]) -> list[dict]:
    pending = [path for path in _started_files(tokens) if path in files and path.endswith(".py")]
    seen = set(pending)
    stubbed: set[str] = set()
    missing = []
    named = set()
    while pending and len(seen) <= 60:
        path = pending.pop(0)
        content = files.get(path)
        if not content or len(content) > 1_048_576 or b"\x00" in content[:1024]:
            continue
        try:
            tree = ast.parse(content.decode("utf-8-sig"))
        except (SyntaxError, UnicodeError, RecursionError):
            continue
        stubbed.update(_stubbed_packages(tree))
        package = _package_name(path)
        for node in ast.walk(tree):
            imports = []
            if isinstance(node, ast.Import):
                imports.extend((alias.name, alias.name) for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                module = _resolve_import(package, node.level or 0, node.module)
                if module:
                    imports.append((module, node.module or module))
            for module, shown in imports:
                _follow_local(module, files, stubbed, pending, seen)
                root = module.split(".", 1)[0]
                if not root or _local_package(module, files) or root in sys.stdlib_module_names or root.startswith("_"):
                    continue
                if _distribution_covered(module, installed) or module in named:
                    continue
                named.add(module)
                missing.append({"path": path, "line": node.lineno, "module": shown})
                if len(missing) >= 8:
                    return missing
    return missing


def _follow_local(module: str, files: dict[str, bytes], stubbed: set[str], pending: list[str], seen: set[str]) -> None:
    parts = [part for part in module.split(".") if part]
    if not parts or not _local_package(module, files):
        return
    start = 1 if parts[0] in stubbed else 0
    for index in range(start, len(parts)):
        path = _module_file(".".join(parts[:index + 1]), files)
        if path and path not in seen:
            seen.add(path)
            pending.append(path)


def _module_file(module: str, files: dict[str, bytes]) -> str | None:
    slash = "/".join(part for part in module.split(".") if part)
    if f"{slash}.py" in files:
        return f"{slash}.py"
    if f"{slash}/__init__.py" in files:
        return f"{slash}/__init__.py"
    return None


def _distribution_covered(module: str, installed: set[str]) -> bool:
    parts = [part for part in module.split(".") if part]
    for index in range(1, len(parts) + 1):
        if _distribution_key(".".join(parts[:index])) in installed:
            return True
    return False


def _stubbed_packages(tree: ast.AST) -> set[str]:
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                name = _modules_assignment(target)
                if name:
                    found.add(name)
        elif isinstance(node, ast.AnnAssign):
            name = _modules_assignment(node.target)
            if name:
                found.add(name)
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "setdefault"
              and _is_sys_modules(node.func.value) and node.args
              and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)):
            found.add(node.args[0].value.split(".", 1)[0])
    return found


def _modules_assignment(target: ast.AST) -> str | None:
    if not isinstance(target, ast.Subscript) or not _is_sys_modules(target.value):
        return None
    if isinstance(target.slice, ast.Constant) and isinstance(target.slice.value, str):
        return target.slice.value.split(".", 1)[0]
    return None


def _is_sys_modules(node: ast.AST) -> bool:
    return (isinstance(node, ast.Attribute) and node.attr == "modules"
            and isinstance(node.value, ast.Name) and node.value.id == "sys")


def _import_start_message(missing: list[dict]) -> str:
    detail = ""
    if missing:
        item = missing[0]
        detail = f" {item['path']} line {item['line']} imports {item['module']}, and that module is not in the upload."
    return ("The start command imports a package instead of running a source file. "
            "Start a file that is in the upload and stays running. "
            "Do not keep the process alive with import and sleep." + detail)

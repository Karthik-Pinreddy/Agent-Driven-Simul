"""Reject explicit test/deployment commands in generated setup plans."""

import ast
import json
import re
from pathlib import PurePosixPath

import bashlex

from platform.errors import RunnerError

TEST_RUNNERS = {"pytest", "py.test", "unittest", "tox", "nox", "nosetests", "behave", "robot",
                "jest", "vitest", "mocha", "cypress", "playwright", "ava", "rspec", "phpunit",
                "pest", "newman", "k6", "locust", "ctest", "coverage"}
DEPLOYMENT_TOOLS = {"az", "azd", "aws", "gcloud", "terraform", "pulumi", "kubectl", "helm",
                    "docker", "podman", "ansible", "ansible-playbook"}


def validate_setup_policy(profile, files: dict[str, bytes]) -> None:
    visited = set()

    def python_script(content: str, directory: str, depth: int) -> None:
        try:
            tree = ast.parse(content)
        except (SyntaxError, ValueError, RecursionError):
            raise RunnerError("A Python setup script could not be inspected; provide reviewable source.") from None
        for node in ast.walk(tree):
            modules = ([alias.name for alias in node.names] if isinstance(node, ast.Import)
                       else [node.module or ""] if isinstance(node, ast.ImportFrom) else [])
            if any(name.split(".")[0] in TEST_RUNNERS or name.startswith("azure.mgmt") for name in modules):
                raise RunnerError("Generated setup cannot execute application tests or cloud-management scripts.")
            if isinstance(node, ast.Call) and node.args:
                name = node.func.id if isinstance(node.func, ast.Name) else node.func.attr if isinstance(node.func, ast.Attribute) else ""
                if name in {"eval", "exec", "__import__"}:
                    raise RunnerError("Dynamic Python execution is not permitted in generated setup scripts.")
                if name in {"run", "call", "Popen", "check_call", "check_output", "system"}:
                    try:
                        value = ast.literal_eval(node.args[0])
                    except (ValueError, TypeError):
                        continue
                    if isinstance(value, str):
                        shell(value, directory, depth + 1)
                    elif isinstance(value, (list, tuple)) and all(isinstance(item, str) for item in value):
                        command(list(value), directory, depth + 1)

    def source(path: str, directory: str, depth: int) -> None:
        relative = PurePosixPath(directory) / path
        if relative.is_absolute() or ".." in relative.parts:
            raise RunnerError("Setup scripts must be contained in the reviewed source.")
        identity = str(relative)
        if identity in visited:
            return
        if identity not in files:
            return
        visited.add(identity)
        if len(files[identity]) > 1024 * 1024:
            raise RunnerError("A setup script exceeds the inspection budget.")
        try:
            content = files[identity].decode("utf-8-sig")
        except UnicodeError:
            raise RunnerError("Setup scripts must be inspectable UTF-8 text.") from None
        if relative.suffix == ".py":
            python_script(content, directory, depth + 1)
        elif relative.suffix in {".sh", ".bash"}:
            shell(content, directory, depth + 1)

    def shell(content: str, directory: str, depth: int) -> None:
        if depth > 12 or len(content) > 65536:
            raise RunnerError("Setup command inspection exceeded its nesting or size limit.")
        try:
            nodes = bashlex.parse(content)
        except (ValueError, NotImplementedError, RecursionError, bashlex.errors.ParsingError):
            raise RunnerError("A shell setup command could not be inspected; simplify the command.") from None

        class Visitor(bashlex.ast.nodevisitor):
            def visitcommand(self, node, parts):
                words = [part.word for part in parts if part.kind == "word"]
                if words:
                    command(words, directory, depth + 1)

        for node in nodes:
            Visitor().visit(node)

    def command(argv: list[str], directory: str, depth: int = 0) -> None:
        if not argv or depth > 12:
            raise RunnerError("Setup command inspection exceeded its nesting limit.")
        executable = PurePosixPath(argv[0]).name.lower().removesuffix(".exe")
        if "$" in argv[0] or "`" in argv[0] or executable in {"eval", "source", ".", "npx", "bunx"}:
            raise RunnerError("Dynamic command execution is not permitted in generated setup.")
        if executable in TEST_RUNNERS | DEPLOYMENT_TOOLS:
            raise RunnerError("Application test runners and deployment tools are not permitted in environment setup.")
        if any(part.lower() in {"tests", "__tests__", "specs"} for part in PurePosixPath(argv[0]).parts):
            raise RunnerError("Application test scripts are not permitted in environment setup.")
        if executable in {"env", "exec", "command", "nohup"}:
            remaining = argv[1:]
            while remaining and (remaining[0] == "--" or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", remaining[0])):
                remaining = remaining[1:]
            if remaining and remaining[0].startswith("-"):
                raise RunnerError("Complex command-wrapper options are not supported in generated setup.")
            command(remaining, directory, depth + 1)
        elif executable in {"uv", "poetry", "pipenv", "bundle"} and len(argv) > 2 and argv[1] in {"run", "exec"}:
            if argv[2].startswith("-"):
                raise RunnerError("Use a direct installed executable instead of opaque runner options.")
            command(argv[2:], directory, depth + 1)
        elif executable in {"sh", "bash", "dash", "ash"}:
            option = next((index for index, value in enumerate(argv[1:], 1) if value.startswith("-") and "c" in value), None)
            if option is not None and option + 1 < len(argv):
                shell(argv[option + 1], directory, depth + 1)
            elif len(argv) > 1:
                source(argv[1], directory, depth + 1)
        elif re.fullmatch(r"python(?:\d+(?:\.\d+)?)?", executable):
            if "-m" in argv:
                module = argv[argv.index("-m") + 1:]
                if module and module[0].split(".")[0] in TEST_RUNNERS:
                    raise RunnerError("Python application test modules are not permitted in environment setup.")
            if "-c" in argv and argv.index("-c") + 1 < len(argv):
                python_script(argv[argv.index("-c") + 1], directory, depth + 1)
            else:
                for argument in argv[1:]:
                    if argument.endswith(".py"):
                        source(argument, directory, depth + 1)
        elif executable in {"npm", "pnpm", "yarn"} and len(argv) > 1:
            script = argv[2] if argv[1] in {"run", "run-script"} and len(argv) > 2 else argv[1]
            if script in {"test", "exec", "dlx", "deploy", "publish"} or script.startswith(("test:", "deploy:")):
                raise RunnerError("Test scripts and opaque package execution are not permitted in generated setup.")
            manifest = files.get(str(PurePosixPath(directory) / "package.json"))
            if manifest:
                try:
                    scripts = json.loads(manifest).get("scripts", {})
                    names = ("preinstall", "install", "postinstall", "prepare") if script in {"install", "ci"} else ("pre" + script, script, "post" + script)
                    for name in names:
                        if name in scripts:
                            shell(scripts[name], directory, depth + 1)
                except (ValueError, TypeError, AttributeError):
                    raise RunnerError("Package scripts could not be inspected.") from None
        elif executable in {"dotnet", "go", "cargo", "make", "mvn", "gradle", "gradlew", "composer"}:
            goals = [value for index, value in enumerate(argv[1:], 1) if argv[index - 1] not in {"-x", "--exclude-task"}]
            forbidden = {"test", "vstest", "check", "verify", "bench", "deploy"}
            if executable != "dotnet":
                forbidden.add("publish")
            if any(value.lower() in forbidden or value.lower().startswith("test:") for value in goals):
                raise RunnerError("Application tests and deployment targets are not permitted in environment setup.")
            if executable == "dotnet" and any(re.search(
                    r"(?i)(?:^|[;:])(?:PublishProfile(?:FullPath)?|DeployOnBuild|DeployTarget|WebPublishMethod)=", value)
                    for value in argv[1:]):
                raise RunnerError("Use dotnet publish with a local output directory, without deployment properties or publish profiles.")
            if executable == "mvn" and any(value in {"package", "install", "deploy"} for value in argv[1:]) and not any(value in {"-DskipTests", "-DskipTests=true", "-Dmaven.test.skip=true"} for value in argv):
                raise RunnerError("Maven setup must explicitly skip application tests.")
            if executable in {"gradle", "gradlew"} and "build" in argv and not any(argv[index] in {"-x", "--exclude-task"} and argv[index + 1] == "test" for index in range(len(argv) - 1)):
                raise RunnerError("Gradle setup must explicitly exclude application tests.")
        if executable in {"node", "ruby", "perl", "php"} and any(value in {"-e", "--eval", "-r"} for value in argv[1:]):
            raise RunnerError("Inline execution must use an inspectable setup file.")
        if executable.endswith((".sh", ".py", ".bash")):
            source(argv[0], directory, depth + 1)

    for application in profile.applications:
        if any(item.probe is None for item in application.readiness):
            raise RunnerError("Generated readiness must use platform process/TCP probes, not application commands.")
        command(list(application.start), application.application_dir)
        for item in (*application.install, *application.build, *application.seed):
            if item.probe is not None:
                raise RunnerError("Readiness probes cannot be used as setup operations.")
            command(list(item.argv), str(PurePosixPath(application.application_dir) / item.directory))
    for service in profile.services:
        if service.readiness.probe is None:
            raise RunnerError("Generated service readiness must use platform process/TCP probes.")
        if service.command:
            command(list(service.command), ".")
"""Byte budgets, schemas, and file hints shared by the analysis loop, its tools, and its settings."""

import threading

_SCAN_LOCK = threading.Lock()
_SOURCE_BATCH_BYTES = 16000
_SOURCE_LINE_BYTES = 8000
_CHECKPOINT_SOURCE_BYTES = 48000
_CHECKPOINT_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": ["repositories", "unresolved"],
    "properties": {
        "repositories": {"type": "array", "minItems": 1, "maxItems": 10000, "items": {
            "type": "object", "additionalProperties": False, "required": ["repository_id", "notes", "evidence"],
            "properties": {
                "repository_id": {"type": "string"}, "notes": {"type": "string", "maxLength": 12000},
                "evidence": {"type": "array", "maxItems": 64, "items": {
                    "type": "object", "additionalProperties": False, "required": ["path", "line"],
                    "properties": {"path": {"type": "string"}, "line": {"type": "integer"}}}}}}},
        "unresolved": {"type": "string", "maxLength": 12000}},
}
_DEPENDENCY_PROVIDERS = {"local": "platform", "emulated": "platform", "mocked": "platform", "external": "team"}
_SOURCE_HINTS = (
    ("requirements*.txt", "requirements*.in", "pyproject.toml", "setup.py", "setup.cfg", "pipfile",
     "package.json", "pnpm-workspace.yaml", "*.csproj", "*.fsproj", "*.vbproj", "*.sln", "*.slnx",
     "directory.*.props", "nuget.config", "pom.xml", "build.gradle*", "settings.gradle*", "gradle.properties",
     "go.mod", "cargo.toml", "gemfile", "composer.json", "mix.exs", "pubspec.yaml"),
    (".python-version", ".node-version", ".nvmrc", ".tool-versions", "global.json", "runtime.txt", "dockerfile*",
     "*.dockerfile", "containerfile*", "compose*.y*ml", "docker-compose*.y*ml", "makefile", "procfile*",
     "start.*", "startup.*", "entrypoint.*", "run.*", "host.json", "function.json", "serverless.y*ml",
     "template.y*ml", "app.y*ml", "azure.yaml", "firebase.json", "*.tf", "*.bicep"),
    (".env.example", ".env.sample", ".env.template", "*.env.example", "*.env.sample", "*.env.template",
     "config.*", "settings.*", "*_config.*", "*_settings.*", "*.config.*", "appsettings*.json",
    "application*.properties", "application*.y*ml", "local.settings.json", "launch.json"),
    ("readme", "readme.*"),
    ("main.*", "__main__.py", "app.*", "server.*", "program.cs", "index.js", "index.ts", "index.mjs", "index.cjs",
     "function_app.py", "lambda_function.py", "handler.*"),
    ("*client*", "*connection*", "*database*", "*storage*", "*queue*", "*auth*", "*messaging*"),
    ("*.lock", "pipfile.lock", "package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml", "packages.lock.json",
     "gradle.lockfile", "go.sum"),
)
_DEFERRED_SOURCE_DIRS = frozenset({"test", "tests", "__tests__", "fixtures", "assets", "static", "public",
                                  "node_modules", "vendor", ".venv", "venv", ".git", "__pycache__", "dist",
                                  "build", "out", "coverage", ".next", "target"})

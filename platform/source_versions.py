"""Fill runtime versions that the source already states. Never invent one."""

import json
import re

from platform.project_inputs import explicit_runtime_version


LANGUAGE_RUNTIMES = {"python", "node", "nodejs", "go", "golang", "dotnet", "java", "ruby", "php", "rust"}


def _version(value: str) -> str | None:
    token = value.strip().lstrip("vV").split()[0] if value.strip() else ""
    token = token.split("-")[0]
    return token if explicit_runtime_version(token) else None


def scan_versions(files: dict[str, bytes], directory: str = ".") -> dict[str, str]:
    prefix = "" if directory in {"", "."} else directory.rstrip("/") + "/"
    found = {}

    def consider(language: str, raw: str | None) -> None:
        if not raw or language in found:
            return
        version = _version(raw)
        if version:
            found[language] = version

    for path, content in files.items():
        if not path.startswith(prefix):
            continue
        name = path[len(prefix):]
        if "/" in name and name.split("/", 1)[0].casefold() not in {"", "."}:
            # Keep files in this component directory, including one nested Dockerfile.
            if name.count("/") > 2:
                continue
        text = content.decode("utf-8", "replace") if content and len(content) <= 200_000 and b"\x00" not in content[:4096] else ""
        leaf = name.rsplit("/", 1)[-1].casefold()
        if leaf in {".python-version", "runtime.txt"}:
            consider("python", text.splitlines()[0] if text.splitlines() else "")
        elif leaf in {".nvmrc", ".node-version"}:
            consider("node", text.splitlines()[0] if text.splitlines() else "")
        elif leaf == "go.mod":
            match = re.search(r"(?m)^go\s+(\d+\.\d+(?:\.\d+)?)", text)
            if match:
                consider("go", match.group(1))
        elif leaf == "package.json" and text:
            try:
                engines = json.loads(text).get("engines") or {}
            except json.JSONDecodeError:
                engines = {}
            if isinstance(engines, dict) and isinstance(engines.get("node"), str):
                consider("node", re.split(r"[^\d.]", engines["node"].lstrip("^~=> ").strip() or " ")[0])
        elif leaf == "global.json" and text:
            try:
                sdk = (json.loads(text).get("sdk") or {}).get("version")
            except json.JSONDecodeError:
                sdk = None
            if isinstance(sdk, str):
                consider("dotnet", sdk)
        elif leaf.endswith(".csproj"):
            match = re.search(r"<TargetFramework>\s*net(\d+\.\d+)", text, re.I)
            if match:
                consider("dotnet", match.group(1))
        elif leaf == "dockerfile" or leaf.endswith(".dockerfile"):
            image = re.search(r"(?im)^FROM\s+\S*?python:(\d+\.\d+(?:\.\d+)?)", text)
            if image:
                consider("python", image.group(1))
            node = re.search(r"(?im)^FROM\s+\S*?node:(\d+\.\d+(?:\.\d+)?)", text)
            if node:
                consider("node", node.group(1))
    return found


def detected_runtimes(files: dict[str, bytes], directory: str = ".") -> dict[str, str | None]:
    """Languages and versions implied by the files themselves.

    The same files always produce the same map. A language with no recorded
    version is present with a null version so the team is asked every time.
    """
    versions = scan_versions(files, directory)
    prefix = "" if directory in {"", "."} else directory.rstrip("/") + "/"
    markers = {
        "python": {".python-version", "runtime.txt", "requirements.txt", "requirements.in", "pyproject.toml", "setup.py", "pipfile", "setup.cfg"},
        "node": {".nvmrc", ".node-version", "package.json"},
        "go": {"go.mod"},
        "dotnet": {"global.json"},
        "java": {"pom.xml", "build.gradle", "build.gradle.kts"},
    }
    present = set(versions)
    for path in files:
        if not path.startswith(prefix):
            continue
        leaf = path[len(prefix):].rsplit("/", 1)[-1].casefold()
        for language, names in markers.items():
            if leaf in names or (language == "dotnet" and leaf.endswith(".csproj")):
                present.add(language)
    return {language: versions.get(language) for language in sorted(present)}


def apply_source_versions(analysis: dict, repositories: dict[str, dict[str, bytes]]) -> None:
    for component in analysis.get("components", []):
        files = repositories.get(component.get("repository_id"), {})
        detected = detected_runtimes(files, component.get("directory") or ".")
        runtimes = {name: version for name, version in (component.get("runtimes") or {}).items()
                    if name.casefold() in LANGUAGE_RUNTIMES}
        if detected:
            component["runtimes"] = detected
            continue
        for name, version in list(runtimes.items()):
            recorded = scan_versions(files, component.get("directory") or ".").get(name.casefold())
            if recorded and not explicit_runtime_version(version):
                runtimes[name] = recorded
        component["runtimes"] = runtimes

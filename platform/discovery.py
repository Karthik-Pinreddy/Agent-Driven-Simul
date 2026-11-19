"""Read local projects without executing their scripts or importing their code."""

import json
import re
import tomllib
from pathlib import Path, PurePosixPath

from platform.intake import SourceSnapshot, load_source, source_digest, source_files
from platform.profile import ProfileError

MANIFESTS = {
    "pyproject.toml": "python", "requirements.txt": "python", "setup.py": "python",
    "package.json": "node", "go.mod": "go", "Cargo.toml": "rust", "Gemfile": "ruby",
    "composer.json": "php", "pom.xml": "java", "build.gradle": "java", "build.gradle.kts": "java",
    "CMakeLists.txt": "c/c++", "Makefile": "custom",
}
SERVICE_HINTS = {
    "postgresql": ("psycopg", "npgsql", "postgresql", '"pg"'),
    "redis": ("redis",), "mongodb": ("pymongo", "mongodb", "mongoose"),
    "blob-emulator": ("azure-storage-blob", "azure.storage.blobs", "@azure/storage-blob"),
    "cosmos-emulator": ("azure-cosmos", "microsoft.azure.cosmos", "@azure/cosmos"),
}


def _text(files: dict[str, bytes], path: str) -> str:
    return files.get(path, b"")[:256_000].decode("utf-8", errors="replace").strip()


def _version(value: object) -> str | None:
    if isinstance(value, str) and re.fullmatch(r"v?\d+(?:\.\d+){0,3}", value.strip()):
        return value.strip().removeprefix("v")
    return None


def inspect_project(root: Path | SourceSnapshot) -> dict:
    snapshot = root if isinstance(root, SourceSnapshot) else load_source(root)
    files = snapshot.files
    groups: dict[str, dict[str, list[str]]] = {}
    for path in files:
        pure = PurePosixPath(path)
        language = MANIFESTS.get(pure.name)
        if pure.suffix in {".csproj", ".fsproj", ".vbproj"}:
            language = "dotnet"
        if language:
            groups.setdefault(str(pure.parent), {}).setdefault(language, []).append(path)
    applications = []
    for directory, languages in sorted(groups.items()):
        runtimes: dict[str, str | None] = {}
        evidence: list[dict] = []
        candidates: dict[str, list] = {"install": [], "build": []}
        start: list[str] = []
        questions = ["Confirm the foreground application startup command, readiness command, and tester endpoints.",
                     "Declare required local services, readiness commands, and safe seed data, or confirm none.",
                     "Identify all protected checks and configuration files."]

        def local(name: str) -> str:
            return str(PurePosixPath(directory) / name)

        for language, manifests in languages.items():
            version = None
            version_file = {"python": ".python-version", "node": ".node-version", "ruby": ".ruby-version"}.get(language)
            if version_file:
                version = _version(_text(files, local(version_file)))
                if version:
                    evidence.append({"field": f"runtimes.{language}", "path": local(version_file)})
            try:
                if language == "node":
                    package = json.loads(_text(files, local("package.json")))
                    version = version or _version(_text(files, local(".nvmrc"))) or _version(package.get("engines", {}).get("node"))
                    manager = package.get("packageManager", "npm").split("@", 1)[0]
                    if manager == "npm":
                        candidates["install"] = [{"argv": ["npm", "ci" if local("package-lock.json") in files else "install"]}]
                        if "start" in package.get("scripts", {}):
                            start = ["npm", "start"]
                        if "build" in package.get("scripts", {}):
                            candidates["build"] = [{"argv": ["npm", "run", "build"]}]
                    else:
                        questions.append(f"Select an image containing the declared package manager: {manager}.")
                elif language == "python":
                    if local("requirements.txt") in files:
                        candidates["install"] = [{"argv": ["python", "-m", "pip", "install", "-r", "requirements.txt"]}]
                    if local("pyproject.toml") in files:
                        project = tomllib.loads(_text(files, local("pyproject.toml")))
                        requirement = project.get("project", {}).get("requires-python", "")
                        if requirement:
                            evidence.append({"field": "python constraint (not an exact version)", "path": local("pyproject.toml"), "value": requirement})
                elif language == "dotnet":
                    global_path = local("global.json") if local("global.json") in files else "global.json"
                    if global_path in files:
                        version = _version(json.loads(_text(files, global_path)).get("sdk", {}).get("version"))
                    candidates["install"] = [{"argv": ["dotnet", "restore"]}]
                    candidates["build"] = [{"argv": ["dotnet", "build", "--no-restore"]}]
                elif language == "go":
                    match = re.search(r"(?m)^toolchain go([\d.]+)$", _text(files, local("go.mod")))
                    version = _version(match.group(1)) if match else None
                    candidates["install"] = [{"argv": ["go", "mod", "download"]}]
                elif language == "rust":
                    if local("rust-toolchain.toml") in files:
                        version = _version(tomllib.loads(_text(files, local("rust-toolchain.toml"))).get("toolchain", {}).get("channel"))
                    candidates["install"] = [{"argv": ["cargo", "fetch", "--locked"]}]
                elif language == "java" and local("pom.xml") in files:
                    questions.append("Specify the JDK and Maven versions and dependency preparation command.")
                elif language == "php":
                    package = json.loads(_text(files, local("composer.json")))
                    version = _version(package.get("require", {}).get("php"))
            except (ValueError, TypeError, AttributeError) as exc:
                questions.append(f"Could not interpret {language} metadata: {type(exc).__name__}.")
            runtimes[language] = version
            evidence.extend({"field": f"language.{language}", "path": path} for path in manifests)
            if not version:
                questions.append(f"Specify an exact {language} runtime/toolchain version.")
        image = None
        image_repositories = {"python": "python", "node": "node", "dotnet": "mcr.microsoft.com/dotnet/sdk", "go": "golang", "rust": "rust", "ruby": "ruby", "php": "php"}
        if len(runtimes) == 1:
            language, version = next(iter(runtimes.items()))
            if version and language in image_repositories:
                image = f"{image_repositories[language]}:{version}"
        if not image:
            questions.append("Provide a reviewed image containing all declared toolchains; mixed runtimes need a combined image.")
        hints = []
        for service, markers in SERVICE_HINTS.items():
            matched = [path for manifests in languages.values() for path in manifests if any(marker in _text(files, path).lower() for marker in markers)]
            if matched:
                hints.append({"service": service, "evidence": matched, "status": "dependency_hint_only"})
        profile = {
            "schema_version": 2, "name": re.sub(r"[^a-zA-Z0-9_-]", "-", snapshot.name + ("-" + directory if directory != "." else ""))[:64],
            "application_dir": directory, "runtimes": runtimes, "image": image,
            "install": candidates["install"], "build": candidates["build"], "services": [],
            "seed": [], "readiness": [], "environment": {}, "start": start, "endpoints": [],
            "protected": sorted(path for manifests in languages.values() for path in manifests),
            "install_network": False,
            "limits": {"memory_mb": 512, "cpus": 1, "timeout": 900, "log_limit_mb": 16, "session_seconds": 3600},
            "limitations": ["Environment equivalence and external integrations have not been verified."],
        }
        applications.append({"profile": profile, "evidence": evidence, "service_hints": hints, "questions": questions})
    return {"status": "needs_review" if applications else "needs_information", "source_digest": source_digest(files),
            "files_inspected": len(files), "origin": snapshot.origin, "applications": applications,
            "notes": ["Commands and image tags are suggestions, not verified environment facts.",
                      "No project scripts were executed. Common generated and secret files were excluded."]}
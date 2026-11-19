"""Identify source entry points and configuration that setup must not alter."""

from fnmatch import fnmatchcase
from pathlib import PurePosixPath

_CHECK_SEGMENTS = {"test", "tests", "__tests__", "spec", "specs"}
_CHECK_CONFIG = {"package.json", "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "pyproject.toml",
                 "requirements.txt", "pytest.ini", "conftest.py", "setup.cfg", "setup.py", "tox.ini",
                 "makefile", "dockerfile", "compose.yaml", "compose.yml", "docker-compose.yml",
                 "docker-compose.yaml", "pom.xml", "build.gradle", "build.gradle.kts", "cargo.toml",
                 "cargo.lock", "go.mod", "go.sum", "gemfile", "gemfile.lock", "composer.json", "composer.lock"}


def protected_from_command(argv: list[str]) -> set[str]:
    protected: set[str] = set()
    if "-m" in argv:
        position = argv.index("-m") + 1
        if position < len(argv):
            module = argv[position].replace(".", "/")
            protected.update({f"{module}.py", f"{module}/**"})
    for part in argv:
        if part.startswith("-"):
            continue
        suffix = PurePosixPath(part).suffix
        if "/" in part or suffix:
            protected.add(part.removeprefix("./"))
    return protected


def is_check_path(path: str) -> bool:
    pure = PurePosixPath(path)
    if any(part.lower() in _CHECK_SEGMENTS for part in pure.parts):
        return True
    name = pure.name.lower()
    return (
        name in _CHECK_CONFIG
        or ".github" in pure.parts
        or pure.suffix.lower() in {".csproj", ".fsproj", ".vbproj", ".sln"}
        or name.startswith("test_")
        or name.endswith("_test.py")
        or name.endswith("test.java")
        or name.endswith("tests.cs")
        or name.endswith("test.cs")
        or ".test." in name
        or ".spec." in name
    )


def path_matches(path: str, patterns: set[str] | tuple[str, ...]) -> bool:
    return any(
        path == pattern or fnmatchcase(path, pattern) or path.startswith(pattern.rstrip("/") + "/")
        for pattern in patterns
    )

"""Prove, before confirmation, that planned files exist and image tags are explicit."""

import re
import subprocess

from platform.errors import RunnerError

_FILE_ARGUMENT = re.compile(r"\.(py|js|mjs|cjs|ts|json|txt|toml|csproj|xml|yml|yaml|gradle|lock|ini|cfg)$", re.I)
_INLINE_CODE = {"-c", "--command", "-e", "--eval"}


def _source_arguments(argv: list) -> list[str]:
    """Relative project files named by a command.

    An install program, an inline script, and a directory created inside the image are not imported
    source. A path is checked only when the argument is a project file.
    """
    inline = False
    found = []
    for argument in argv:
        if not isinstance(argument, str):
            inline = False
            continue
        if inline:
            inline = False
            continue
        if argument in _INLINE_CODE:
            inline = True
            continue
        if argument.startswith(("-", "http")) or "\n" in argument:
            continue
        candidate = argument.split("=", 1)[-1].strip().strip("'\"")
        if (not candidate or candidate.startswith(("/", "http")) or "\n" in candidate
                or any(token in candidate for token in " ()'\";{}")):
            continue
        if "/" not in candidate and not _FILE_ARGUMENT.search(candidate):
            continue
        found.append(candidate)
    return found


def referenced_files(plan: dict, repositories: dict[str, dict[str, bytes]]) -> list[str]:
    """Return planned project files that are not in the imported source."""
    available = {path for files in repositories.values() for path in files}
    missing = []
    profile = plan.get("profile") or {}
    for application in profile.get("applications") or []:
        if not isinstance(application, dict):
            continue
        commands = [application.get("start") or []]
        for stage in ("install", "build", "seed"):
            for command in application.get(stage) or []:
                if isinstance(command, dict):
                    commands.append(command.get("argv") or [])
        for argv in commands:
            if not isinstance(argv, list):
                continue
            for candidate in _source_arguments(argv):
                if candidate not in available and not any(path.endswith("/" + candidate) for path in available):
                    missing.append(candidate)
        build = application.get("build_image")
        if isinstance(build, dict) and isinstance(build.get("dockerfile"), str):
            dockerfile = build["dockerfile"]
            directory = str(application.get("application_dir") or ".")
            scoped = dockerfile if directory == "." else f"{directory}/{dockerfile}"
            if not any(path == dockerfile or path.endswith("/" + dockerfile) or path.endswith("/" + scoped) for path in available):
                missing.append(dockerfile)
    return list(dict.fromkeys(missing))


def unlisted_images(images: list[str]) -> list[str]:
    """Return tags the registry reports as missing.

    A daemon or network failure is not a missing tag. Create environment can still
    stop later if the pull itself fails.
    """
    missing = []
    for image in dict.fromkeys(images):
        if not isinstance(image, str) or ":" not in image.rsplit("/", 1)[-1] or image.endswith(":latest"):
            missing.append(str(image))
            continue
        try:
            completed = subprocess.run(["podman", "manifest", "inspect", image], capture_output=True, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if completed.returncode == 0:
            continue
        detail = completed.stderr.decode("utf-8", "replace").casefold()
        if "manifest unknown" in detail or "not found" in detail:
            missing.append(image)
    return missing


def plan_support_errors(plan: dict, repositories: dict[str, dict[str, bytes]]) -> list[str]:
    errors = []
    missing = referenced_files(plan, repositories)
    if missing:
        errors.append("The plan references files that are not in the imported source: " + ", ".join(missing))
    profile = plan.get("profile") or {}
    images = [item.get("image") for group in ("applications", "services") for item in profile.get(group) or []
              if isinstance(item, dict) and item.get("image") and not item.get("build_image")]
    unlisted = unlisted_images(images)
    if unlisted:
        errors.append("The registry does not list these image tags: " + ", ".join(unlisted))
    return errors


def require_supported_plan(plan: dict, repositories: dict[str, dict[str, bytes]]) -> None:
    errors = plan_support_errors(plan, repositories)
    if errors:
        raise RunnerError(" ".join(errors))

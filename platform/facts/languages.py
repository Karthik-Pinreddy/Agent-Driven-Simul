"""Runtime versions written in the upload. A missing version is null, not a guess."""

from platform.source_versions import detected_runtimes


def runtime_versions(files: dict[str, bytes], directory: str = ".") -> dict[str, str | None]:
    return detected_runtimes(files, directory)

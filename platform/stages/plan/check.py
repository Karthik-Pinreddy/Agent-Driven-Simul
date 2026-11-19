"""Stage 4 check. Reject a plan the files do not support. Do not change the plan."""

from platform.plan_proof import referenced_files


def plan_disagreements(plan: dict, repositories: dict[str, dict[str, bytes]]) -> list[str]:
    missing = referenced_files(plan, repositories)
    if not missing:
        return []
    return ["The plan names files that are not in the upload: " + ", ".join(missing)]

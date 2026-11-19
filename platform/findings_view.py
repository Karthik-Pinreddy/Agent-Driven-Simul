"""Short JSON 1 shown in the portal. The stored analysis stays complete."""

from platform.errors import RunnerError
from platform.project_inputs import team_requirements


def findings_view(analysis: dict | None) -> dict | None:
    if not analysis:
        return None
    applications = []
    ask_team = []
    for component in analysis.get("components", []):
        name = component.get("component_id")
        for runtime, version in (component.get("runtimes") or {}).items():
            applications.append({"name": name, "runtime": runtime, "version": version})
        try:
            requested = team_requirements(component)
        except RunnerError:
            requested = {}
        for variable, requirement in requested.items():
            ask_team.append({"component": name, "name": variable,
                             "reason": requirement.get("reason") or "Required for an external service."})
    seen = set()
    containers = []
    for item in analysis.get("emulator_containers") or []:
        service = item.get("service")
        if not service or service in seen:
            continue
        seen.add(service)
        containers.append({"service": service, "image": item.get("image"), "port": item.get("port"),
                           "limitation": item.get("limitation") or ""})
    connections = [{"from": item.get("source"), "to": item.get("target"), "how": item.get("description") or ""}
                   for item in analysis.get("connections") or []]
    return {"applications": applications, "connections": connections, "containers": containers,
            "ask_team": ask_team, "blockers": list(analysis.get("blockers") or [])}

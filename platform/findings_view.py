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
    external_services = []
    for component in analysis.get("components", []):
        for dependency in component.get("dependencies") or []:
            if isinstance(dependency, dict) and dependency.get("simulation") in {"mock", "real"}:
                settings = sorted(name for name, requirement in (component.get("input_requirements") or {}).items()
                                  if isinstance(requirement, dict) and requirement.get("dependency") == dependency.get("name"))
                external_services.append({"component": component.get("component_id"), "dependency": dependency.get("name"),
                                          "mode": dependency["simulation"], "settings": settings,
                                          "note": "WireMock stand-in; canned responses, real service not called." if dependency["simulation"] == "mock"
                                                  else "Real service; the team supplies its endpoint and credentials."})
    return {"applications": applications, "connections": connections, "containers": containers,
            "external_services": external_services,
            "ask_team": ask_team, "blockers": list(analysis.get("blockers") or [])}

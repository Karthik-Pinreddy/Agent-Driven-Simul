import time
from pathlib import Path

from platform.controller import Controller

ROOT = Path.home() / "AppData/Local/SandboxRunner"
PROJECT = "64b4021f09ea4171999257aa692d72fd"
USER = "tester1234"


def main() -> None:
    controller = Controller(ROOT)
    project = controller.projects.get(PROJECT, USER)
    print(f"start state {project['state']}", flush=True)
    view = controller.generate_project_plan(USER, PROJECT, {"revision": project["revision"]})
    print(f"queued {view['state']}", flush=True)
    deadline = time.monotonic() + 900
    while time.monotonic() < deadline:
        current = controller.projects.get(PROJECT, USER)
        print(f"state {current['state']} {(current.get('progress') or current.get('error') or '')[:300]}", flush=True)
        if current["state"] in {"plan_ready", "plan_failed", "blocked", "needs_inputs"}:
            if current.get("error"):
                print(current["error"][:1200], flush=True)
            print("finished", current["state"], flush=True)
            return
        time.sleep(8)


if __name__ == "__main__":
    main()

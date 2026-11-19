import json
import sqlite3
from pathlib import Path

connection = sqlite3.connect(Path.home() / "AppData" / "Local" / "SandboxRunner" / "state.sqlite3")
row = connection.execute("select metadata from projects order by created desc limit 1").fetchone()
project = json.loads(row[0])
plan = (project.get("analysis") or {}).get("_resolution_plan") or {}
print("state", project.get("state"))
print("error", (project.get("error") or "")[:500])
for app in (plan.get("profile") or {}).get("applications") or []:
    if isinstance(app, dict):
        print("start", app.get("start"))
        print("install", [item.get("argv") for item in app.get("install") or [] if isinstance(item, dict)])

"""Readable reports generated from recorded evidence, without model interpretation."""

import html
import json
import re
import shlex
from pathlib import Path
from urllib.parse import quote

_MEANINGS = {
    "starting": "The manual testing environment is being prepared. It is not ready yet.",
    "ready": "The environment is ready for manual testing. No application tests were run automatically.",
    "unhealthy": "A required process is unavailable. The environment is retained for inspection until stop or expiry.",
    "resetting": "The temporary application and service data are being recreated from the approved snapshot.",
    "stopping": "The session is stopping and collecting final evidence.",
    "stopped": "The manual session was stopped. Read tester-recorded results separately from environment status.",
    "expired": "The session reached its lifetime limit. Read the cleanup confirmation below.",
    "setup_failure": "The environment could not become ready. No application test result was assigned.",
    "needs_information": "Required environment information is missing.",
    "needs_review": "The submitted setup needs review before execution can proceed.",
    "timeout": "An environment setup time limit was reached.",
    "output_limit": "The output capture limit was reached. Some evidence is incomplete.",
    "integrity_failure": "A protected startup or configuration file changed during setup.",
    "interrupted": "The session supervisor was interrupted. The session was not automatically restarted.",
    "cleanup_failure": "Some temporary Docker resources remain. Inspect cleanup details before starting more work.",
}
_ACTIONS = {
    "ready": "Use the local application endpoints for manual testing. Record observations and stop the session when finished.",
    "unhealthy": "Capture evidence, inspect the startup/service logs, then reset or stop this session.",
    "setup_failure": "Review the failed setup step and its log, update the profile if necessary, and approve a new session.",
    "needs_information": "Supply the missing environment information before starting a session.",
    "needs_review": "Review and validate the source snapshot and manual profile again.",
    "cleanup_failure": "Use recover-session for this session after its worker is inactive; do not remove unrelated resources.",
    "interrupted": "Check session-status and recover only this session if its resources remain.",
}
_STYLE = """
:root { color-scheme: light; font-family: Verdana, sans-serif; color: #24292f; background: #f3f5f6; }
* { box-sizing: border-box; }
body { margin: 0; padding: 28px 20px; letter-spacing: 0; }
main { max-width: 1080px; margin: auto; padding: 28px; background: #fff; border-top: 5px solid #087f72; }
h1 { font-size: 26px; margin: 0 0 12px; }
h2 { font-size: 18px; margin: 28px 0 12px; padding-bottom: 8px; border-bottom: 1px solid #ccd3d8; }
p, li { font-size: 14px; line-height: 1.65; }
table { width: 100%; border-collapse: collapse; table-layout: fixed; font-size: 13px; }
th, td { padding: 10px; text-align: left; vertical-align: top; border: 1px solid #d8dde1; overflow-wrap: anywhere; }
th { background: #e8f3f0; }
tr:nth-child(even) td { background: #f7f8f9; }
pre { padding: 16px; background: #f6f7f8; border-left: 3px solid #bf6800; white-space: pre-wrap; overflow-wrap: anywhere; font-size: 13px; }
a { color: #075a9c; overflow-wrap: anywhere; }
@media (max-width: 600px) { body { padding: 10px; } main { padding: 16px; } th, td { padding: 6px; } }
@media print { body, main { background: white; padding: 0; } h2 { break-after: avoid; } tr, pre { break-inside: avoid; } }
"""


def _markdown(value: object) -> str:
    text = html.escape(str(value), quote=False).replace("\r", "").replace("\n", " ")
    return re.sub(r"([\\`*_{}\[\]()#+.!|>-])", r"\\\1", text)


def _read_json(path: Path) -> dict:
    if not path.is_file():
        return {}
    value = json.loads(path.read_text(encoding="utf-8"))
    return value if isinstance(value, dict) else {}


class Report:
    def __init__(self, title: str):
        self.title = title
        self.markdown = [f"# {_markdown(title)}\n"]
        self.html = [f"<h1>{html.escape(title)}</h1>"]

    def heading(self, text: str) -> None:
        self.markdown.append(f"\n## {_markdown(text)}\n")
        self.html.append(f"<h2>{html.escape(text)}</h2>")

    def paragraph(self, text: object) -> None:
        self.markdown.append(_markdown(text) + "\n")
        self.html.append(f"<p>{html.escape(str(text))}</p>")

    def table(self, headers: list[str], rows: list[list[object]]) -> None:
        self.markdown.extend(["| " + " | ".join(_markdown(item) for item in headers) + " |",
                              "| " + " | ".join("---" for _ in headers) + " |"])
        self.html.append("<table><thead><tr>" + "".join(f"<th>{html.escape(item)}</th>" for item in headers) + "</tr></thead><tbody>")
        for row in rows:
            self.markdown.append("| " + " | ".join(_markdown(item) for item in row) + " |")
            self.html.append("<tr>" + "".join(f"<td>{html.escape(str(item))}</td>" for item in row) + "</tr>")
        self.markdown.append("")
        self.html.append("</tbody></table>")

    def code(self, text: str) -> None:
        self.markdown.append("\n" + "\n".join("    " + line for line in text.splitlines()) + "\n")
        self.html.append(f"<pre><code>{html.escape(text)}</code></pre>")

    def artifacts(self, directory: Path) -> None:
        self.heading("Detailed Evidence")
        self.paragraph("Files below are the recorded evidence. An empty log means no console output was captured; it does not by itself mean success or failure.")
        self.html.append("<ul>")
        for path in sorted(directory.iterdir()):
            if not path.is_file() or path.is_symlink() or path.suffix not in {".log", ".json", ".jsonl", ".txt", ".png", ".jpg", ".jpeg", ".csv"}:
                continue
            target = quote(path.name, safe="")
            description = " (no console output)" if path.suffix == ".log" and path.stat().st_size == 0 else ""
            self.markdown.append(f"- [{_markdown(path.name)}]({target}){description}")
            self.html.append(f'<li><a href="{html.escape(target, quote=True)}">{html.escape(path.name)}</a>{description}</li>')
        self.html.append("</ul>")

    def save(self, directory: Path) -> None:
        summary = directory / "summary.tmp"
        summary.write_text("\n".join(self.markdown).rstrip() + "\n", encoding="utf-8")
        summary.replace(directory / "summary.md")
        document = ("<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
                    '<meta name="viewport" content="width=device-width, initial-scale=1">'
                    '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'">'
                    f"<title>{html.escape(self.title)}</title><style>{_STYLE}</style></head><body><main>"
                    + "\n".join(self.html) + "</main></body></html>\n")
        page = directory / "report.tmp"
        page.write_text(document, encoding="utf-8")
        page.replace(directory / "report.html")


def write_session_report(directory: Path, result: dict, request: dict | None = None) -> None:
    request = request if request is not None else _read_json(directory / "request.json")
    profile = request.get("profile", {})
    state = result.get("state", "unknown")
    report = Report("Manual Testing Session Report")
    report.paragraph(_MEANINGS.get(state, "The recorded status needs manual review."))
    report.table(["Item", "Recorded Value"], [
        ["Environment status", state], ["Session ID", result.get("session_id", directory.name)],
        ["Project", profile.get("name", "Not recorded")],
        ["Started (UTC)", result.get("started_at", "Not recorded")],
        ["Expires (UTC)", result.get("expires_at", "Not recorded")],
        ["Report snapshot (UTC)", result.get("updated_at", "Not recorded")],
        ["Finished (UTC)", result.get("finished_at", "Not recorded")],
        ["Environment generation", result.get("generation", 0)],
        ["Scope", "Local manual testing; no automatic issue checks, verdicts, or fixes"],
    ])
    report.paragraph("This is a saved snapshot, not a live health display. Endpoints are usable only while the session is active.")
    report.heading("Session Details")
    report.paragraph(result.get("detail", "No further detail was recorded."))
    report.heading("Next Step")
    report.paragraph(_ACTIONS.get(state, "Review the tester observations, evidence, and cleanup confirmation with the project owner."))
    report.heading("Tester Access")
    endpoints = result.get("endpoints", [])
    report.table(["Endpoint", "Target", "Local Address"], [[item.get("name", ""), item.get("target", ""), item.get("url", "")]
        for item in endpoints] or [["Not available", "Environment may not have become ready", "Not recorded"]])
    if state in {"ready", "unhealthy"}:
        for endpoint in endpoints:
            address = endpoint.get("url", "")
            if re.fullmatch(r"https?://127\.0\.0\.1:[0-9]{4,5}", address):
                label = str(endpoint.get("name", "Application"))
                report.markdown.append(f"[{_markdown(label)}]({address})\n")
                report.html.append(f'<p><a href="{html.escape(address, quote=True)}">{html.escape(label)}</a></p>')
    report.paragraph("Application and dependency containers stay on an internal network. Only a fixed-destination gateway publishes reviewed localhost ports. Remote team access is not enabled.")
    report.heading("Tester-Recorded Results")
    cases = result.get("manual_results", [])
    if cases:
        report.table(["Test Case", "Human Outcome", "Tester", "Generation", "Recorded (UTC)"],
                     [[item.get("title", ""), item.get("outcome", ""), item.get("tester", "Not specified"),
                       item.get("generation", ""), item.get("recorded_at", "")] for item in cases])
        for item in cases:
            report.paragraph(item.get("title", "Test case"))
            report.code(item.get("notes", "No notes supplied."))
    else:
        report.paragraph("No manual test results have been recorded. Environment readiness does not mean tests passed.")
    report.paragraph("These outcomes are supplied by the tester. The simulator does not run functional tests or decide whether an issue was reproduced.")
    report.heading("Environment")
    report.table(["Item", "Configured Value"], [["Startup", shlex.join(profile.get("start", []))],
        ["Application directory", profile.get("application_dir", ".")], ["Memory reservation (MiB)", result.get("memory_mb", "Not recorded")],
        ["CPU reservation", result.get("cpus", "Not recorded")]])
    images = result.get("images", {})
    report.table(["Image", "Resolved Image ID"], [[name, identity] for name, identity in images.items()] or [["Not recorded", "Not recorded"]])
    services = profile.get("services", [])
    report.table(["Service", "Configured Image"], [[service.get("name", "Unknown"), service.get("image", "Unknown")] for service in services] or [["No additional services declared", "-"]])
    report.heading("Environment Fidelity")
    report.paragraph("This environment implements the reviewed local profile. Production equivalence has not been established.")
    for limitation in profile.get("limitations", []):
        report.paragraph(limitation)
    report.paragraph("Production data, credentials, identity providers, private APIs, network policies, and production-scale behavior are not inferred from source code. Source filtering excludes common generated and secret files; it is not a complete secret scanner.")
    if result.get("origin"):
        report.table(["Source", "Recorded Value"], [[key.replace("_", " ").title(), value] for key, value in result["origin"].items()])
    report.heading("Execution Steps")
    report.paragraph("These are environment setup, health, and evidence-capture operations, not functional test results. Completed means the command returned; inspect its exit code and log.")
    steps = directory / "steps.jsonl"
    if steps.is_file():
        rows = []
        for line in steps.read_text(encoding="utf-8").splitlines():
            step = json.loads(line)
            rows.append([step["stage"], step["outcome"], step["exit_code"], step["duration_seconds"], step["log"]])
        report.table(["Step", "Execution", "Exit Code", "Seconds", "Log File"], rows)
    else:
        report.paragraph("Step-level metadata was not recorded for this session.")
    report.heading("Cleanup and Diagnostics")
    cleanup = _read_json(directory / "cleanup.json")
    if cleanup:
        report.table(["Resource", "Remaining"], [[name.removesuffix("_remaining"), ", ".join(cleanup.get(name, [])) or "None"]
            for name in ("containers_remaining", "networks_remaining", "images_remaining")])
        for error in cleanup.get("errors", []):
            report.paragraph(error)
    elif state in {"starting", "ready", "unhealthy", "resetting", "stopping"}:
        report.paragraph("Resources are intentionally retained while this session is active. Stop or expiry triggers cleanup.")
    else:
        report.paragraph("Detailed cleanup confirmation was not recorded. Do not assume resources were removed.")
    diagnostics = _read_json(directory / "diagnostics.json")
    for error in diagnostics.get("errors", []):
        report.paragraph(error)
    if diagnostics and not diagnostics.get("errors"):
        report.paragraph("No diagnostic capture errors were recorded.")
    report.heading("Snapshot Identifiers")
    report.table(["Identifier", "Value"], [[key.replace("_", " ").title(), result.get(key, request.get(key, "Not recorded"))]
        for key in ("source_digest", "profile_digest", "commit")])
    report.artifacts(directory)
    report.save(directory)


def write_test_report(directory: Path, result: dict) -> None:
    report = Report("Simulator Test Suite Report")
    report.paragraph("This report checks the simulator software itself. It does not execute or assess a team's manual test cases.")
    report.table(["Item", "Recorded Value"], [
        ["Suite outcome", result["state"]], ["Started (UTC)", result["started_at"]],
        ["Finished (UTC)", result["finished_at"]], ["Duration (seconds)", result["duration_seconds"]],
        ["Discovered test cases", result["tests_discovered"]], ["Executed test cases", result["tests_run"]],
        ["Docker tests enabled", "Yes" if result["docker_enabled"] else "No"],
        ["Discovery pattern", result["pattern"]], ["Python version", result["python_version"]],
    ])
    report.heading("Counts")
    report.table(["Result", "Count"], [[status.replace("_", " ").title(), count] for status, count in result["counts"].items()])
    report.paragraph("Counts are per test case. Multiple failing subtests are listed under their parent test.")
    if result["counts"].get("skipped"):
        report.paragraph("Skipped tests were not verified. A successful suite with skips is not full coverage.")
    if result.get("error"):
        report.heading("Suite Error")
        report.code(result["error"])
    report.heading("Individual Tests")
    report.table(["Test", "Outcome", "Seconds"], [[entry["name"], entry["outcome"], entry["duration_seconds"]] for entry in result["tests"]])
    details = [entry for entry in result["tests"] if entry["details"]]
    if details:
        report.heading("Failures, Skips and Other Details")
        for entry in details:
            report.paragraph(entry["name"] + " - " + entry["outcome"])
            report.code("\n\n".join(entry["details"]))
    report.heading("Reading the Results")
    report.paragraph("Passed means the simulator self-test met its assertions. It says nothing about a project's manual test results.")
    report.paragraph("Expected failures are tests explicitly marked as known failures. Unexpected successes require review. Temporary fixture reports may be deleted by the tests; test.log retains the suite's console output.")
    report.artifacts(directory)
    report.save(directory)
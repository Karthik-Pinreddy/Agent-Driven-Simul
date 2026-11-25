"""Command-line interface."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="backslashreplace")
    p = argparse.ArgumentParser(prog="copilot-sim", description="Re-implement a Copilot Studio agent from its export, mock its dependencies, reproduce incidents locally.")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("inspect", help="Parse an export and print what was found")
    s.add_argument("export", help="Solution export .zip or extracted folder")
    s.add_argument("--json", action="store_true", help="Print the full Blueprint as JSON")

    s = sub.add_parser("plan", help="Create a workspace from an export OR an architecture diagram (+ notes)")
    s.add_argument("inputs", nargs="+", help="Solution export .zip/folder, or diagram files: .drawio/.xml, .vsdx, .mmd, .png/.jpg, .pdf, .docx, .md notes")
    s.add_argument("-o", "--out", required=True, help="Workspace folder to create")
    s.add_argument("--notes", default="", help="Free-text notes for the extractor (prompts, URLs, the incident, ...)")
    s.add_argument("--notes-file", default=None, help="File with notes for the extractor")
    s.add_argument("--no-llm", action="store_true", help="Use only offline heuristics for diagram extraction (draw.io/Visio/Mermaid)")
    s.add_argument("--force", action="store_true", help="Regenerate mocks/parameters/scenarios even if they exist")

    s = sub.add_parser("extract", help="Diagram → architecture.json only (review before synthesizing)")
    s.add_argument("inputs", nargs="+")
    s.add_argument("-o", "--out", required=True, help="Path of the architecture.json to write")
    s.add_argument("--notes", default="")
    s.add_argument("--notes-file", default=None)
    s.add_argument("--no-llm", action="store_true")

    s = sub.add_parser("synthesize", help="Rebuild a diagram workspace from its (edited) architecture.json")
    s.add_argument("workspace")

    s = sub.add_parser("portal", help="Run the web UI without a workspace: upload an architecture, then chat")
    s.add_argument("--workspaces-root", default="workspaces")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=None)

    s = sub.add_parser("serve", help="Run the agent + chat page for one workspace (mocks in-process unless SIM_MOCK_BASE_URL is set)")
    s.add_argument("workspace")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=None)

    s = sub.add_parser("mock-serve", help="Run only the mock server for a workspace")
    s.add_argument("workspace")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=None)

    s = sub.add_parser("chat", help="Chat with the agent in the terminal")
    s.add_argument("workspace")
    s.add_argument("--model", default=None, help="Override the model for every call (deployment/model name)")
    s.add_argument("--trace", action="store_true", help="Print a per-turn trace summary")

    s = sub.add_parser("bench", help="Replay a scenario across variants and write a comparison report")
    s.add_argument("workspace")
    s.add_argument("scenario", nargs="?", default=None, help="Scenario YAML (default: scenarios/sample.yaml)")
    s.add_argument("--variants", default=None, help="Comma-separated subset of variant names")
    s.add_argument("--repeat", type=int, default=None)
    s.add_argument("--out", default=None, help="Report folder (default: <workspace>/reports)")

    s = sub.add_parser("run-flow", help="Run one flow directly with JSON inputs (debugging)")
    s.add_argument("workspace")
    s.add_argument("flow", help="Flow name or id")
    s.add_argument("--inputs", default="{}", help="JSON object of trigger inputs")

    args = p.parse_args(argv)
    return {"inspect": _inspect, "plan": _plan, "extract": _extract, "synthesize": _synthesize, "portal": _portal, "serve": _serve,
            "mock-serve": _mock_serve, "chat": _chat, "bench": _bench, "run-flow": _run_flow}[args.cmd](args)


def _notes(args) -> str:
    notes = args.notes or ""
    if getattr(args, "notes_file", None):
        notes += ("\n" if notes else "") + Path(args.notes_file).read_text(encoding="utf-8")
    return notes


def _provider_for_intake(no_llm: bool):
    from .runtime.config import SimConfig, load_config
    from .runtime.llm import make_provider
    cfg = SimConfig() if no_llm else load_config()
    return make_provider(cfg)


def _inspect(args) -> int:
    from .blueprint import load_blueprint
    bp = load_blueprint(args.export)
    if args.json:
        print(json.dumps(bp.to_dict(), indent=2, default=str, ensure_ascii=False))
        return 0
    a = bp.agent
    print(f"Agent: {a.name}  (schema {a.schema_name})")
    print(f"  orchestration: {a.orchestration}   model id: {a.model_hint or '-'}   auth: {a.authentication_mode}   instructions: {len(a.instructions)} chars")
    print(f"  topics: {len(bp.topics)}   flows: {len(bp.flows)}   prompts: {len(bp.prompts)}   tools: {len(bp.tools)}   knowledge: {len(bp.knowledge)}   env vars: {len(bp.environment_variables)}")
    if bp.topics:
        print("\nTopics:")
        for t in bp.topics:
            phrases = f"  [{', '.join(t.trigger.trigger_queries[:3])}{'…' if len(t.trigger.trigger_queries) > 3 else ''}]" if t.trigger.trigger_queries else ""
            print(f"  - {t.name:40} {t.trigger.kind:22}{phrases}")
    if bp.prompts:
        print("\nAI Builder prompts:")
        for pr in bp.prompts:
            print(f"  - {pr.name:45} model={pr.model_type:14} inputs={[i.name for i in pr.inputs]} output={pr.output_format}")
    if bp.flows:
        print("\nFlows:")
        for f in bp.flows:
            print(f"  - {f.name:50} trigger={f.trigger_kind:7} http={len(f.http_calls):2} prompts={len(f.prompt_calls)} in={list((f.input_schema.get('properties') or {}).keys())[:4]}")
    if bp.tools:
        print("\nTools:")
        for t in bp.tools:
            print(f"  - {t.name:45} {t.kind}")
    print("\nDependencies to mock:")
    for d in bp.dependencies:
        print(f"  - {d.id:35} {d.kind:10} routes={len(d.routes):2} callers={len(d.callers):2}  {d.note}")
        for r in d.routes[:8]:
            print(f"        {r.method:5} {r.sample_path}")
        if len(d.routes) > 8:
            print(f"        … {len(d.routes) - 8} more")
    print("\nModels referenced:")
    for hint, uses in bp.models_in_use().items():
        print(f"  - {hint}: {', '.join(uses)}")
    if bp.assumptions:
        print("\nAssumptions:")
        for x in bp.assumptions:
            print(f"  * {x}")
    if bp.limitations:
        print("\nLimitations:")
        for x in bp.limitations:
            print(f"  ! {x}")
    return 0


def _plan(args) -> int:
    from .env import write_workspace
    from .intake import is_solution_export, run_intake
    exports = [i for i in args.inputs if is_solution_export(i)]
    if exports:
        bp, out = write_workspace(exports[0], args.out, force=args.force)
        print(f"Workspace created at {out} (from Copilot Studio export)")
        print(f"  agent: {bp.agent.name} | topics {len(bp.topics)} | flows {len(bp.flows)} | prompts {len(bp.prompts)} | mocked dependencies {sum(1 for d in bp.dependencies if d.mockable and d.kind not in ('ai_builder', 'knowledge'))}")
    else:
        provider = _provider_for_intake(args.no_llm)
        try:
            r = run_intake(args.inputs, args.out, notes=_notes(args), provider=provider, force=args.force)
        except ValueError as e:
            print(f"Could not extract an architecture: {e}", file=sys.stderr)
            return 2
        a = r.spec["agent"]
        print(f"Workspace created at {r.workspace} (from diagram, extraction={r.method})")
        print(f"  agent: {a['name']} | systems {len(r.spec['systems'])} | flows {len(r.spec['flows'])} | prompts {len(r.spec['prompts'])} | topics {len(r.spec['topics'])} | knowledge {len(r.spec['knowledge'])}")
        print(f"  {len(r.assumptions)} assumption(s) and {len(r.unknowns)} open question(s) → {r.report_path}")
        for w in r.warnings:
            print(f"  ! {w}")
        out = r.workspace
    print(f"  review {Path(out) / 'plan.md'}, edit mocks/ and .env, then: copilot-sim serve {out}")
    return 0


def _extract(args) -> int:
    from .intake import extract_spec, read_inputs
    from .intake.spec import dumps, summary
    inp = read_inputs(args.inputs, _notes(args))
    try:
        spec = extract_spec(inp, _provider_for_intake(args.no_llm))
    except ValueError as e:
        print(f"Could not extract an architecture: {e}", file=sys.stderr)
        return 2
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(dumps(spec), encoding="utf-8")
    print(summary(spec))
    print(f"\nWritten: {args.out}  (edit it, then: copilot-sim plan {args.out} -o <workspace>)")
    return 0


def _synthesize(args) -> int:
    from .intake import resynthesize
    r = resynthesize(args.workspace)
    print(f"Re-synthesized {r.workspace} from architecture.json: {len(r.spec['topics'])} topics, {len(r.spec['flows'])} flows, {len(r.spec['prompts'])} prompts; {len(r.assumptions)} assumption(s)")
    return 0


def _portal(args) -> int:
    import uvicorn
    from .runtime.config import load_config
    from .server.app import create_app
    cfg = load_config()
    app = create_app(workspaces_root=args.workspaces_root)
    port = args.port or cfg.agent_port
    print(f"Portal: http://{args.host}:{port}/  — upload an export or a diagram to create a simulation (workspaces in {args.workspaces_root})")
    uvicorn.run(app, host=args.host, port=port, log_level="warning")
    return 0


def _serve(args) -> int:
    import uvicorn
    from .runtime.factory import load_runtime
    from .server.app import create_app
    rt = load_runtime(args.workspace)
    app = create_app(args.workspace, rt, workspaces_root=Path(args.workspace).parent)
    port = args.port or rt.config.agent_port
    print(f"Agent '{rt.blueprint.agent.name}' · provider={rt.provider.name}")
    print(f"Chat page: http://{args.host}:{port}/")
    uvicorn.run(app, host=args.host, port=port, log_level="warning")
    return 0


def _mock_serve(args) -> int:
    import uvicorn
    from .mocks.server import create_mock_app
    from .runtime.config import load_config
    ws = Path(args.workspace)
    cfg = load_config(ws)
    app = create_mock_app(ws / "mocks")
    port = args.port or cfg.mock_port
    print(f"Mock server for {ws}: http://{args.host}:{port}/  (admin under /_admin/*)")
    uvicorn.run(app, host=args.host, port=port, log_level="warning")
    return 0


def _chat(args) -> int:
    from .runtime.factory import load_runtime
    rt = load_runtime(args.workspace)
    override = {"*": args.model} if args.model else {}
    conv, res = rt.agent.start(model_override=override)
    print(f"[{rt.blueprint.agent.name} · provider {rt.provider.name}] type /quit to exit, /trace to toggle trace, /new for a new conversation")
    _print_turn(res, args.trace)
    show_trace = args.trace
    while True:
        try:
            text = input("you> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if text in ("/quit", "/exit"):
            return 0
        if text == "/trace":
            show_trace = not show_trace
            continue
        if text == "/new" or conv.ended:
            conv, res = rt.agent.start(model_override=override)
            _print_turn(res, show_trace)
            if text == "/new":
                continue
        res = rt.agent.send(conv, text)
        _print_turn(res, show_trace)


def _print_turn(res, show_trace: bool) -> None:
    for m in res.messages:
        if m.kind == "event":
            print(f"      · event {m.meta}")
            continue
        if m.text:
            print(f"bot> {m.text}")
        for a in m.attachments:
            print(f"bot> [adaptive card] {json.dumps(a.get('content'), default=str)[:300]}…")
        if m.suggested_actions:
            print(f"      options: {' | '.join(m.suggested_actions)}")
    if show_trace:
        s = res.trace.summary()
        print(f"      · {s['total_ms']} ms total · model {s['llm_ms']} ms in {s['llm_calls']} call(s) · http {s['http_calls']} call(s) · topics {' → '.join(res.topic_path)}")
        for w in res.trace.warnings:
            print(f"      ! {w}")


def _bench(args) -> int:
    from .runtime.factory import load_runtime
    from .scenarios.runner import load_scenarios, run_bench, write_report
    ws = Path(args.workspace)
    rt = load_runtime(ws)
    scen_path = Path(args.scenario) if args.scenario else ws / "scenarios" / "sample.yaml"
    if not scen_path.is_absolute() and not scen_path.exists():
        scen_path = ws / scen_path
    scenarios = load_scenarios(scen_path)
    variants = [v.strip() for v in args.variants.split(",")] if args.variants else None
    print(f"Bench '{scenarios.name}' on {rt.blueprint.agent.name} (provider {rt.provider.name}); variants: {', '.join(v.name for v in scenarios.variants if not variants or v.name in variants)}")

    def progress(rec):
        bad = [c for c in rec.checks if not c["ok"]]
        flag = "ERR " if rec.error else ("FAIL" if bad else "ok  ")
        print(f"  {flag} {rec.variant:18} {rec.conversation[:24]:24} t{rec.turn_index + 1} {rec.total_ms:8.0f} ms  model {rec.llm_ms:7.0f} ms/{len(rec.llm_calls)}  {rec.user[:40]}")

    report = run_bench(rt, scenarios, variants=variants, repeat=args.repeat, progress=progress)
    jp, mp = write_report(report, Path(args.out) if args.out else ws / "reports")
    print(report.to_markdown())
    print(f"Report written: {mp}\n          JSON: {jp}")
    return 1 if report.issues else 0


def _run_flow(args) -> int:
    from .runtime.factory import load_runtime
    from .runtime.trace import Trace
    rt = load_runtime(args.workspace)
    flow = rt.blueprint.flow(args.flow) or next((f for f in rt.blueprint.flows if f.name.lower() == args.flow.lower()), None)
    if flow is None:
        print(f"Flow {args.flow} not found. Available: {[f.name for f in rt.blueprint.flows]}", file=sys.stderr)
        return 2
    trace = Trace()
    res = rt.agent.flows.run(flow, json.loads(args.inputs), trace)
    print(json.dumps({"status": res.status, "status_code": res.status_code, "outputs": res.outputs, "error": res.error, "duration_ms": round(res.duration_ms, 1),
                      "actions": res.actions, "http": trace.http_calls, "llm": trace.llm_calls, "warnings": trace.warnings}, indent=2, default=str))
    return 0 if res.status == "Succeeded" else 1

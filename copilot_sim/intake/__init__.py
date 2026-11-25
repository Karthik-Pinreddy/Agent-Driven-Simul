"""Intake: turn an architecture diagram (+ notes) into a runnable workspace.

diagram / notes → ArchitectureSpec (reviewable JSON, assumptions tagged) → synthetic Copilot Studio export → workspace.
"""
from __future__ import annotations

import json
import shutil
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..runtime.config import load_config
from ..runtime.llm import LLMProvider, make_provider
from .diagram import read_inputs
from .extract import extract_spec, spec_from_json
from .spec import dumps, summary
from .synthesize import synthesize_export, write_export_dir

EXPORT_MARKERS = ("solution.xml", "customizations.xml")


@dataclass
class IntakeResult:
    workspace: Path
    spec: dict[str, Any]
    assumptions: list[str] = field(default_factory=list)
    unknowns: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    method: str = ""
    report_path: Path | None = None


def is_solution_export(path: str | Path) -> bool:
    p = Path(path)
    if p.is_dir():
        return any((p / m).exists() for m in EXPORT_MARKERS) or any(p.glob("bots/*/bot.xml"))
    if p.suffix.lower() == ".zip" and p.is_file():
        try:
            with zipfile.ZipFile(p) as zf:
                names = zf.namelist()
            return any(n.endswith(EXPORT_MARKERS) or n.endswith("/bot.xml") or n == "bot.xml" for n in names)
        except zipfile.BadZipFile:
            return False
    return False


def run_intake(inputs: list[str | Path], out_dir: str | Path, *, notes: str = "", provider: LLMProvider | None = None,
               force: bool = False, prefer_llm: bool = True) -> IntakeResult:
    out = Path(out_dir)
    if out.exists() and any(out.iterdir()) and not force:
        raise FileExistsError(f"{out} is not empty; use --force to overwrite")
    out.mkdir(parents=True, exist_ok=True)
    if provider is None:
        provider = make_provider(load_config(out))
    spec = _spec_input(inputs)
    if spec is None:
        inp = read_inputs(inputs, notes)
        spec = extract_spec(inp, provider, prefer_llm=prefer_llm)
        warnings, files = inp.warnings, inp.files
    else:
        warnings, files = [], [Path(p) for p in inputs]
        spec.setdefault("source", {})["method"] = "architecture.json"
    inputs_dir = out / "inputs"
    inputs_dir.mkdir(exist_ok=True)
    for p in files:
        if p.resolve() != (inputs_dir / p.name).resolve():
            shutil.copy(p, inputs_dir / p.name)
    if notes:
        (inputs_dir / "notes.md").write_text(notes, encoding="utf-8")
    return _materialize(out, spec, warnings, force=True)


def _spec_input(inputs: list[str | Path]) -> dict[str, Any] | None:
    """A single .json input that already is an ArchitectureSpec skips extraction."""
    if len(inputs) != 1 or Path(inputs[0]).suffix.lower() != ".json":
        return None
    try:
        data = json.loads(Path(inputs[0]).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if isinstance(data, dict) and isinstance(data.get("agent"), dict) and any(k in data for k in ("systems", "flows", "topics", "knowledge")):
        return spec_from_json(json.dumps(data))
    return None


def resynthesize(workspace: str | Path) -> IntakeResult:
    """Rebuild export/ and the workspace from an edited architecture.json."""
    ws = Path(workspace)
    spec = spec_from_json((ws / "architecture.json").read_text(encoding="utf-8"))
    return _materialize(ws, spec, [], force=True)


def _materialize(out: Path, spec: dict[str, Any], warnings: list[str], *, force: bool) -> IntakeResult:
    from ..env import write_workspace
    (out / "architecture.json").write_text(dumps(spec), encoding="utf-8")
    files, added = synthesize_export(spec)
    export_dir = out / "export"
    if export_dir.exists():
        shutil.rmtree(export_dir)
    write_export_dir(files, export_dir)
    mocks_dir = out / "mocks"
    if mocks_dir.exists():
        # Regenerating from an edited spec may change dependencies; keep the previous hand-edited pack for reference.
        prev = out / "mocks.prev"
        if prev.exists():
            shutil.rmtree(prev)
        shutil.move(str(mocks_dir), str(prev))
    assumptions = list(dict.fromkeys(spec.get("assumptions", []) + added))
    result = IntakeResult(workspace=out, spec=spec, assumptions=assumptions, unknowns=list(spec.get("unknowns", [])), warnings=warnings,
                          method=str((spec.get("source") or {}).get("method", "")))
    report = _report(result)
    result.report_path = out / "intake-report.md"
    result.report_path.write_text(report, encoding="utf-8")
    write_workspace(export_dir, out, force=force, extra_assumptions=[f"[intake] {a}" for a in assumptions],
                    extra_sections={"Questions for the owning team": result.unknowns, "Intake warnings": warnings})
    return result


def _report(r: IntakeResult) -> str:
    L = [f"# Intake report — {r.spec['agent']['name']}", "",
         f"Extraction method: **{r.method or 'n/a'}**. Source files: {', '.join((r.spec.get('source') or {}).get('files', []))}", "",
         "## What was understood", "", "```", summary(r.spec), "```", "",
         "## Assumptions (please confirm or correct in `architecture.json`, then run `copilot-sim synthesize <workspace>`)", ""]
    L += [f"- {a}" for a in r.assumptions] or ["- none"]
    L += ["", "## Questions for the owning team", ""] + ([f"- {u}" for u in r.unknowns] or ["- none"])
    if r.warnings:
        L += ["", "## Input warnings", ""] + [f"- {w}" for w in r.warnings]
    L += ["", "## Generated artifacts", "", "- `architecture.json` — the reviewable spec (edit this)", "- `export/` — synthesized Copilot Studio-format topics, flows, prompts, env vars",
          "- `mocks/` — canned responses for every external system", "- `plan.md` — what runs, what is mocked, limitations", "- `scenarios/sample.yaml` — starter scenario for the bench", ""]
    return "\n".join(L)


def intake_result_dict(r: IntakeResult) -> dict[str, Any]:
    return {"workspace": str(r.workspace), "method": r.method, "summary": summary(r.spec), "assumptions": r.assumptions, "unknowns": r.unknowns,
            "warnings": r.warnings, "spec": r.spec, "report": r.report_path.read_text(encoding="utf-8") if r.report_path and r.report_path.exists() else ""}


__all__ = ["run_intake", "resynthesize", "is_solution_export", "IntakeResult", "intake_result_dict", "read_inputs", "extract_spec", "synthesize_export"]

"""Scenario replay and model/fault comparison bench.

A scenario file lists conversations (user turns with optional expectations) and variants (model
overrides and/or injected faults). The runner replays every conversation for every variant N times
and aggregates latency, model telemetry and check results into a report.
"""
from __future__ import annotations

import json
import re
import statistics
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from ..runtime.factory import Runtime


@dataclass
class Variant:
    name: str
    model_override: dict[str, str] = field(default_factory=dict)
    faults: list[dict[str, Any]] = field(default_factory=list)
    user: dict[str, Any] | None = None


@dataclass
class Turn:
    user: str | None = None
    value: Any = None
    expect: dict[str, Any] = field(default_factory=dict)


@dataclass
class ConversationScenario:
    name: str
    turns: list[Turn]
    user: dict[str, Any] | None = None


@dataclass
class ScenarioSet:
    name: str
    conversations: list[ConversationScenario]
    variants: list[Variant]
    repeat: int = 1
    description: str = ""


def load_scenarios(path: str | Path) -> ScenarioSet:
    doc = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    variants = [Variant(name=v.get("name", f"variant{i}"), model_override={str(k): str(x) for k, x in (v.get("model_override") or {}).items()},
                        faults=list(v.get("faults") or []), user=v.get("user")) for i, v in enumerate(doc.get("variants") or [])]
    if not variants:
        variants = [Variant(name="baseline")]
    convs = []
    for c in doc.get("conversations") or []:
        turns = [Turn(user=t.get("user"), value=t.get("value"), expect=t.get("expect") or {}) if isinstance(t, dict) else Turn(user=str(t))
                 for t in (c.get("turns") or [])]
        convs.append(ConversationScenario(name=c.get("name", f"conversation{len(convs) + 1}"), turns=turns, user=c.get("user")))
    return ScenarioSet(name=doc.get("name", Path(path).stem), conversations=convs, variants=variants,
                       repeat=int(doc.get("repeat", 1) or 1), description=doc.get("description", ""))


# --------------------------------------------------------------------------- checks

def run_checks(expect: dict[str, Any], reply: str, turn_result: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    low = reply.lower()

    def add(name, ok, detail=""):
        out.append({"check": name, "ok": bool(ok), "detail": detail})

    if "contains" in expect:
        needles = expect["contains"] if isinstance(expect["contains"], list) else [expect["contains"]]
        add("contains", any(str(n).lower() in low for n in needles), f"any of {needles}")
    if "contains_all" in expect:
        needles = expect["contains_all"] if isinstance(expect["contains_all"], list) else [expect["contains_all"]]
        add("contains_all", all(str(n).lower() in low for n in needles), f"all of {needles}")
    if "not_contains" in expect:
        needles = expect["not_contains"] if isinstance(expect["not_contains"], list) else [expect["not_contains"]]
        add("not_contains", not any(str(n).lower() in low for n in needles), f"none of {needles}")
    if "regex" in expect:
        try:
            add("regex", re.search(str(expect["regex"]), reply, re.I | re.S) is not None, expect["regex"])
        except re.error as e:
            add("regex", False, f"invalid regex: {e}")
    if expect.get("json"):
        try:
            json.loads(reply.strip())
            add("json", True)
        except json.JSONDecodeError:
            add("json", False, "reply is not valid JSON")
    if "max_latency_ms" in expect:
        total = turn_result["trace"]["summary"]["total_ms"]
        add("max_latency_ms", total <= float(expect["max_latency_ms"]), f"{total:.0f} ms vs {expect['max_latency_ms']}")
    if "max_chars" in expect:
        add("max_chars", len(reply) <= int(expect["max_chars"]), f"{len(reply)} chars")
    if "min_chars" in expect:
        add("min_chars", len(reply) >= int(expect["min_chars"]), f"{len(reply)} chars")
    if "topic" in expect:
        topics = [t.lower() for t in turn_result.get("topics") or []]
        add("topic", str(expect["topic"]).lower() in topics, f"topics: {turn_result.get('topics')}")
    if expect.get("no_warnings"):
        add("no_warnings", not turn_result["trace"]["warnings"], f"{len(turn_result['trace']['warnings'])} warning(s)")
    if expect.get("not_empty", True) and not expect:
        pass
    if expect.get("not_empty"):
        add("not_empty", bool(reply.strip()), "")
    return out


# --------------------------------------------------------------------------- bench

@dataclass
class TurnRecord:
    variant: str
    conversation: str
    repeat: int
    turn_index: int
    user: str
    reply: str
    total_ms: float
    llm_ms: float
    http_ms: float
    llm_calls: list[dict[str, Any]]
    topics: list[str]
    checks: list[dict[str, Any]]
    warnings: list[str]
    error: str | None = None


@dataclass
class BenchReport:
    scenario: str
    started_at: str
    provider: str
    variants: list[dict[str, Any]]
    records: list[TurnRecord]
    agent: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"scenario": self.scenario, "agent": self.agent, "started_at": self.started_at, "provider": self.provider,
                "variants": self.variants, "summary": self.summary(), "records": [asdict(r) for r in self.records]}

    # ---------------------------------------------------------------- aggregation
    def summary(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for v in self.variants:
            recs = [r for r in self.records if r.variant == v["name"]]
            if not recs:
                continue
            totals = [r.total_ms for r in recs]
            llm = [c for r in recs for c in r.llm_calls]
            checks = [c for r in recs for c in r.checks]
            by_label: dict[str, list[dict[str, Any]]] = {}
            for c in llm:
                by_label.setdefault(c.get("label", "?"), []).append(c)
            out[v["name"]] = {
                "turns": len(recs), "errors": sum(1 for r in recs if r.error), "warnings": sum(len(r.warnings) for r in recs),
                "turn_ms": _pct(totals), "llm_ms_per_turn": _pct([r.llm_ms for r in recs]), "http_ms_per_turn": _pct([r.http_ms for r in recs]),
                "llm_share": round(sum(r.llm_ms for r in recs) / max(1e-9, sum(totals)), 3),
                "checks": {"total": len(checks), "passed": sum(1 for c in checks if c["ok"]),
                           "pass_rate": round(sum(1 for c in checks if c["ok"]) / len(checks), 3) if checks else None},
                "models": sorted({c.get("model", "?") for c in llm}),
                "model_calls": {label: {"calls": len(cs), "latency_ms": _pct([c.get("latency_ms") or 0 for c in cs]),
                                        "ttft_ms": _pct([c["ttft_ms"] for c in cs if c.get("ttft_ms") is not None]),
                                        "completion_tokens": _pct([c["completion_tokens"] for c in cs if c.get("completion_tokens") is not None]),
                                        "prompt_tokens": _pct([c["prompt_tokens"] for c in cs if c.get("prompt_tokens") is not None]),
                                        "errors": sum(1 for c in cs if c.get("error")), "models": sorted({c.get("model", "?") for c in cs}),
                                        "hint": sorted({c.get("model_hint", "") for c in cs})}
                                for label, cs in sorted(by_label.items())},
            }
        return out

    def to_markdown(self) -> str:
        s = self.summary()
        lines = [f"# Bench report — {self.scenario}", "", f"- Agent: **{self.agent}**", f"- Provider: `{self.provider}`", f"- Started: {self.started_at}",
                 f"- Variants: {', '.join(v['name'] for v in self.variants)}", ""]
        lines += ["## Per-variant summary", "", "| variant | models | turns | turn p50 ms | turn p95 ms | model p50 ms | model share | http p50 ms | checks passed | errors | warnings |",
                  "|---|---|---|---|---|---|---|---|---|---|---|"]
        for name, v in s.items():
            lines.append(f"| {name} | {', '.join(v['models']) or '–'} | {v['turns']} | {v['turn_ms']['p50']} | {v['turn_ms']['p95']} | {v['llm_ms_per_turn']['p50']} | "
                         f"{v['llm_share'] * 100:.0f}% | {v['http_ms_per_turn']['p50']} | {v['checks']['passed']}/{v['checks']['total']} | {v['errors']} | {v['warnings']} |")
        labels = sorted({label for v in s.values() for label in v["model_calls"]})
        if labels:
            lines += ["", "## Model calls by prompt / role", "", "Each row is one place the agent calls a model (an AI Builder prompt, the orchestrator, knowledge summarisation).", ""]
            for label in labels:
                lines += [f"### `{label}`", "", "| variant | model | calls | p50 ms | p95 ms | ttft p50 ms | out tokens p50 | errors |", "|---|---|---|---|---|---|---|---|"]
                for name, v in s.items():
                    mc = v["model_calls"].get(label)
                    if not mc:
                        continue
                    lines.append(f"| {name} | {', '.join(mc['models'])} | {mc['calls']} | {mc['latency_ms']['p50']} | {mc['latency_ms']['p95']} | "
                                 f"{mc['ttft_ms']['p50'] if mc['ttft_ms']['n'] else '–'} | {mc['completion_tokens']['p50'] if mc['completion_tokens']['n'] else '–'} | {mc['errors']} |")
                lines.append("")
        failed = [r for r in self.records if any(not c["ok"] for c in r.checks) or r.error]
        if failed:
            lines += ["## Failed checks / errors", ""]
            for r in failed[:50]:
                bad = [f"{c['check']} ({c['detail']})" for c in r.checks if not c["ok"]]
                lines.append(f"- **{r.variant}** · {r.conversation} · turn {r.turn_index + 1} “{r.user[:60]}” → {'; '.join(bad) or r.error}")
            lines.append("")
        lines += ["## Reading this report", "",
                  "- *model share* is the fraction of turn time spent waiting on models; a high share with similar http time points at the model, not the backend.",
                  "- Compare the same prompt label across variants to see which model answers that prompt faster; check `checks passed` to make sure quality held.",
                  "- Absolute numbers include no Copilot Studio harness overhead; use them relatively.", ""]
        return "\n".join(lines)


def _pct(values: list[float]) -> dict[str, Any]:
    vals = [float(v) for v in values if v is not None]
    if not vals:
        return {"n": 0, "p50": None, "p95": None, "mean": None, "min": None, "max": None}
    vals.sort()
    return {"n": len(vals), "p50": round(_quantile(vals, 0.5), 1), "p95": round(_quantile(vals, 0.95), 1),
            "mean": round(statistics.fmean(vals), 1), "min": round(vals[0], 1), "max": round(vals[-1], 1)}


def _quantile(sorted_vals: list[float], q: float) -> float:
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = (len(sorted_vals) - 1) * q
    lo, hi = int(pos), min(int(pos) + 1, len(sorted_vals) - 1)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)


def run_bench(rt: Runtime, scenarios: ScenarioSet, variants: list[str] | None = None, repeat: int | None = None,
              progress=None) -> BenchReport:
    chosen = [v for v in scenarios.variants if not variants or v.name in variants]
    report = BenchReport(scenario=scenarios.name, started_at=datetime.now(timezone.utc).isoformat(), provider=rt.provider.name,
                         variants=[asdict(v) for v in chosen], records=[], agent=rt.blueprint.agent.name)
    reps = repeat or scenarios.repeat
    for variant in chosen:
        rt.registry.clear_faults()
        for f in variant.faults:
            rt.registry.add_fault(**f)
        for rep in range(reps):
            for conv_s in scenarios.conversations:
                conv, _ = rt.agent.start(user=conv_s.user or variant.user, model_override=variant.model_override)
                for i, turn in enumerate(conv_s.turns):
                    t0 = time.perf_counter()
                    err = None
                    try:
                        res = rt.agent.send(conv, turn.user or "", turn.value)
                        rd = res.to_dict()
                        reply = res.text()
                    except Exception as e:  # noqa: BLE001
                        err = f"{type(e).__name__}: {e}"
                        rd = {"trace": {"summary": {"total_ms": (time.perf_counter() - t0) * 1000, "llm_ms": 0, "http_ms": 0}, "llm_calls": [], "warnings": []}, "topics": []}
                        reply = ""
                    summ = rd["trace"]["summary"]
                    rec = TurnRecord(variant=variant.name, conversation=conv_s.name, repeat=rep, turn_index=i, user=turn.user or json.dumps(turn.value),
                                     reply=reply, total_ms=summ["total_ms"], llm_ms=summ["llm_ms"], http_ms=summ["http_ms"],
                                     llm_calls=rd["trace"]["llm_calls"], topics=rd.get("topics") or [],
                                     checks=run_checks(turn.expect, reply, rd) if not err else [], warnings=rd["trace"]["warnings"], error=err)
                    report.records.append(rec)
                    if progress:
                        progress(rec)
                    if conv.ended:
                        break
                rt.agent.conversations.pop(conv.id, None)
        rt.registry.clear_faults()
    return report


def write_report(report: BenchReport, out_dir: Path) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    base = re.sub(r"[^A-Za-z0-9]+", "-", report.scenario).strip("-").lower() or "bench"
    jp = out_dir / f"{base}-{stamp}.json"
    mp = out_dir / f"{base}-{stamp}.md"
    jp.write_text(json.dumps(report.to_dict(), indent=2, default=str), encoding="utf-8")
    mp.write_text(report.to_markdown(), encoding="utf-8")
    return jp, mp


def sample_scenario(rt: Runtime) -> dict[str, Any]:
    """A starter scenario derived from the export: starters/trigger phrases as turns, prompt models as variants."""
    bp = rt.blueprint
    turns: list[dict[str, Any]] = []
    for s in bp.agent.conversation_starters[:2]:
        if s.get("text") and not re.search(r"bye|start over|reset", s["text"], re.I):
            turns.append({"user": s["text"], "expect": {"not_empty": True}})
    skip = re.compile(r"bye|goodbye|start over|reset|escalat|end of", re.I)
    for t in bp.topics:
        if t.trigger.kind == "OnRecognizedIntent" and t.trigger.trigger_queries and len(turns) < 5 and not skip.search(t.name + " " + t.trigger.trigger_queries[0]):
            turns.append({"user": t.trigger.trigger_queries[0], "expect": {"topic": t.name}})
    if not turns:
        turns = [{"user": "Hello", "expect": {"not_empty": True}}, {"user": "What can you help me with?", "expect": {"not_empty": True}}]
    turns.append({"user": "I need help with a policy question about my leave balance", "expect": {"not_empty": True, "max_latency_ms": 15000}})
    hints = sorted({h for h in bp.models_in_use() if h})
    variants: list[dict[str, Any]] = [{"name": "baseline"}]
    variants.append({"name": "candidate-model", "model_override": {"*": "<deployment-to-compare>"}})
    http_dep = next((d for d in bp.dependencies if d.kind == "http" and d.routes), None)
    if http_dep:
        variants.append({"name": f"slow-{http_dep.id}", "faults": [{"dependency": http_dep.id, "path_regex": http_dep.routes[0].sample_path.split("/sample-")[0], "delay_ms": 3000}]})
        variants.append({"name": f"error-{http_dep.id}", "faults": [{"dependency": http_dep.id, "variant": "server_error"}]})
    return {"name": f"{bp.agent.name} — starter scenario", "description": "Edit the turns to match the incident you are reproducing. "
            "`model_override` keys are Copilot Studio model ids from the export" + (f" ({', '.join(hints)})" if hints else "") +
            " or '*' for every call; values are deployment names in your Azure OpenAI resource.",
            "repeat": 2, "variants": variants, "conversations": [{"name": "smoke", "turns": turns}]}

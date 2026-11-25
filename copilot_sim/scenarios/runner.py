"""Scenario replay and model/fault comparison bench.

A scenario file lists conversations (user turns with optional expectations) and variants (model
overrides and/or injected faults). The runner replays every conversation for every variant N times
and aggregates latency, model telemetry and check results into a report.
"""
from __future__ import annotations

import json
import random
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
    target_label: str = ""
    require_real_provider: bool = False
    prices_usd_per_million: dict[str, dict[str, float]] = field(default_factory=dict)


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
                       repeat=int(doc.get("repeat", 1)), description=doc.get("description", ""),
                       target_label=doc.get("target_label", ""), require_real_provider=doc.get("require_real_provider", False),
                       prices_usd_per_million=doc.get("prices_usd_per_million") or {})


# --------------------------------------------------------------------------- checks

def _validate_expect(expect: dict[str, Any]) -> None:
    if not isinstance(expect, dict):
        raise ValueError("Turn expectations must be an object")
    supported = {"contains", "contains_all", "not_contains", "regex", "json", "json_equals", "max_latency_ms",
                 "max_chars", "min_chars", "topic", "no_warnings", "not_empty", "prompt"}
    unknown = set(expect) - supported
    if unknown:
        raise ValueError("Unknown expectation(s): " + ", ".join(sorted(unknown)))
    if "prompt" in expect:
        spec = expect["prompt"]
        if not isinstance(spec, dict) or not isinstance(spec.get("label"), str) or not spec["label"] or not isinstance(spec.get("expect"), dict) or not spec["expect"]:
            raise ValueError("prompt expectation needs a label and non-empty expect object")
        allowed = {"contains", "contains_all", "not_contains", "regex", "json", "json_equals", "max_chars", "min_chars", "not_empty"}
        if set(spec["expect"]) - allowed:
            raise ValueError("Unsupported prompt output expectation")


def _strict_json(value: str) -> Any:
    def reject_constant(constant: str) -> None:
        raise ValueError(f"Invalid JSON constant: {constant}")

    return json.loads(value, parse_constant=reject_constant)


def run_checks(expect: dict[str, Any], reply: str, turn_result: dict[str, Any]) -> list[dict[str, Any]]:
    _validate_expect(expect)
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
            _strict_json(reply.strip())
            add("json", True)
        except ValueError:
            add("json", False, "reply is not valid JSON")
    if "json_equals" in expect:
        try:
            actual = _strict_json(reply.strip())
            actual_json = json.dumps(actual, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            expected_json = json.dumps(expect["json_equals"], sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            add("json_equals", actual_json == expected_json, "compare with reviewed expected JSON")
        except ValueError:
            add("json_equals", False, "reply is not valid JSON")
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
    if "prompt" in expect:
        spec = expect["prompt"]
        calls = [c for c in turn_result["trace"]["llm_calls"] if c.get("label") == spec["label"]]
        if not calls:
            add("prompt", False, f"{spec['label']} was not called in this turn")
        elif any(c.get("error") or "output_text" not in c for c in calls):
            add("prompt", False, "model call failed or prompt output capture is disabled")
        else:
            for index, call in enumerate(calls):
                for check in run_checks(spec["expect"], call["output_text"], turn_result):
                    add(f"prompt[{index}].{check['check']}", check["ok"], check["detail"])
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
    trace: dict[str, Any] = field(default_factory=dict)


def _trace_issues(trace: dict[str, Any]) -> list[str]:
    issues = []
    for call in trace.get("http_calls", []):
        matched = call.get("matched") or ""
        if call.get("via") == "blocked" or matched == "unmapped" or matched.split(" +fault:", 1)[0].endswith("/fallback"):
            issues.append(f"{call.get('method', '?')} {call.get('url', '?')}: blocked, unmapped, or fallback mock route")
    return issues


@dataclass
class BenchReport:
    scenario: str
    started_at: str
    provider: str
    variants: list[dict[str, Any]]
    records: list[TurnRecord]
    agent: str = ""
    issues: list[str] = field(default_factory=list)
    startups: list[dict[str, Any]] = field(default_factory=list)
    fault_hits: dict[str, list[int]] = field(default_factory=dict)
    prices_usd_per_million: dict[str, dict[str, float]] = field(default_factory=dict)
    experiment: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"scenario": self.scenario, "agent": self.agent, "started_at": self.started_at, "provider": self.provider,
                "variants": self.variants, "valid": not self.issues, "issues": self.issues, "startups": self.startups, "fault_hits": self.fault_hits,
                "prices_usd_per_million": self.prices_usd_per_million,
                "experiment": self.experiment,
                "summary": self.summary(), "records": [asdict(r) for r in self.records]}

    # ---------------------------------------------------------------- aggregation
    def summary(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for v in self.variants:
            recs = [r for r in self.records if r.variant == v["name"]]
            if not recs:
                continue
            totals = [r.total_ms for r in recs]
            llm = [c for r in recs for c in r.llm_calls]
            startup_calls = [c for s in self.startups if s["variant"] == v["name"] for c in s["trace"]["llm_calls"]]
            billed_calls = startup_calls + llm
            costs = []
            unpriced = 0
            for c in billed_calls:
                price = self.prices_usd_per_million.get(c.get("model"))
                if self.provider == "scripted" or c.get("error") or price is None or c.get("prompt_tokens") is None or c.get("completion_tokens") is None:
                    unpriced += 1
                else:
                    costs.append((c["prompt_tokens"] * price["input"] + c["completion_tokens"] * price["output"]) / 1_000_000)
            checks = [c for r in recs for c in r.checks]
            by_label: dict[str, list[dict[str, Any]]] = {}
            for c in llm:
                by_label.setdefault(c.get("label", "?"), []).append(c)
            out[v["name"]] = {
                "turns": len(recs), "errors": sum(1 for r in recs if r.error or any(c.get("error") for c in r.llm_calls)), "warnings": sum(len(r.warnings) for r in recs),
                "turn_ms": _pct(totals, confidence=True), "llm_ms_per_turn": _pct([r.llm_ms for r in recs]), "http_ms_per_turn": _pct([r.http_ms for r in recs]),
                "llm_share": round(sum(r.llm_ms for r in recs) / max(1e-9, sum(totals)), 3),
                "checks": {"total": len(checks), "passed": sum(1 for c in checks if c["ok"]),
                           "pass_rate": round(sum(1 for c in checks if c["ok"]) / len(checks), 3) if checks else None},
                "models": sorted({c.get("model", "?") for c in llm}),
                "estimated_cost_usd": round(sum(costs), 8) if billed_calls and not unpriced else None,
                "unpriced_calls": unpriced,
                "model_calls": {label: {"calls": len(cs), "latency_ms": _pct([c["latency_ms"] for c in cs if not c.get("error") and c.get("latency_ms") is not None], confidence=True),
                                        "ttft_ms": _pct([c["ttft_ms"] for c in cs if not c.get("error") and c.get("ttft_ms") is not None]),
                                        "completion_tokens": _pct([c["completion_tokens"] for c in cs if not c.get("error") and c.get("completion_tokens") is not None]),
                                        "prompt_tokens": _pct([c["prompt_tokens"] for c in cs if not c.get("error") and c.get("prompt_tokens") is not None]),
                                        "errors": sum(1 for c in cs if c.get("error")), "models": sorted({c.get("model", "?") for c in cs}),
                                        "hint": sorted({c.get("model_hint", "") for c in cs})}
                                for label, cs in sorted(by_label.items())},
            }
        return out

    def to_markdown(self) -> str:
        s = self.summary()
        lines = [f"# Bench report — {self.scenario}", "", f"- Agent: **{self.agent}**", f"- Provider: `{self.provider}`", f"- Started: {self.started_at}",
                 f"- Variants: {', '.join(v['name'] for v in self.variants)}",
                 f"- Status: {'INVALID' if self.issues else 'completed; quality still requires review'}",
                 "- Startup traces are recorded separately in JSON and are not included in turn latency.", ""]
        if self.provider == "scripted":
            lines += ["**Offline simulation: scripted timings and outputs are not real-model results.**", ""]
        if self.issues:
            lines += ["## Experiment issues", ""] + [f"- {issue}" for issue in self.issues] + [""]
        lines += ["## Per-variant summary", "", "| variant | models | turns | turn p50 ms (95% CI) | turn p95 ms (95% CI) | model p50 ms | model share | http p50 ms | checks passed | errors | warnings | estimated USD | unpriced calls |",
                  "|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
        for name, v in s.items():
            lines.append(f"| {name} | {', '.join(v['models']) or '–'} | {v['turns']} | {_estimate(v['turn_ms'], 'p50')} | {_estimate(v['turn_ms'], 'p95')} | {v['llm_ms_per_turn']['p50']} | "
                         f"{v['llm_share'] * 100:.0f}% | {v['http_ms_per_turn']['p50']} | {v['checks']['passed']}/{v['checks']['total']} | {v['errors']} | {v['warnings']} | "
                         f"{v['estimated_cost_usd'] if v['estimated_cost_usd'] is not None else 'n/a'} | {v['unpriced_calls']} |")
        labels = sorted({label for v in s.values() for label in v["model_calls"]})
        if labels:
            lines += ["", "## Model calls by prompt / role", "", "Each row is one place the agent calls a model (an AI Builder prompt, the orchestrator, knowledge summarisation).", ""]
            for label in labels:
                lines += [f"### `{label}`", "", "| variant | model | calls | p50 ms (95% CI) | p95 ms (95% CI) | ttft p50 ms | ttft p95 ms | input tokens p50 | out tokens p50 | errors |", "|---|---|---|---|---|---|---|---|---|---|"]
                for name, v in s.items():
                    mc = v["model_calls"].get(label)
                    if not mc:
                        continue
                    lines.append(f"| {name} | {', '.join(mc['models'])} | {mc['calls']} | {_estimate(mc['latency_ms'], 'p50')} | {_estimate(mc['latency_ms'], 'p95')} | "
                                 f"{mc['ttft_ms']['p50'] if mc['ttft_ms']['n'] else '–'} | {mc['ttft_ms']['p95'] if mc['ttft_ms']['n'] else '–'} | "
                                 f"{mc['prompt_tokens']['p50'] if mc['prompt_tokens']['n'] else '–'} | {mc['completion_tokens']['p50'] if mc['completion_tokens']['n'] else '–'} | {mc['errors']} |")
                lines.append("")
        failed = [r for r in self.records if any(not c["ok"] for c in r.checks) or r.error]
        if failed:
            lines += ["## Failed checks / errors", ""]
            for r in failed[:50]:
                bad = [f"{c['check']} ({c['detail']})" for c in r.checks if not c["ok"]]
                lines.append(f"- **{r.variant}** · {r.conversation} · turn {r.turn_index + 1} “{r.user[:60]}” → {'; '.join(bad) or r.error}")
            lines.append("")
        lines += ["## Reading this report", "",
                  "- Model share is an observation, not proof of root cause. Compare controlled interventions and production traces. Model-call latency and token distributions exclude failed calls.",
                  "- Passing simple checks does not establish accuracy, safety, or equivalence; review outputs against agreed criteria.",
                  "- Cost is an estimate based on supplied per-token prices and includes startup; missing prices/usage make the total unavailable. Verify actual billing and cached-token rates separately.",
                  "- CIs use 1,000 seeded percentile-bootstrap resamples when n >= 20, assuming independent observations; correlated turns, changing workload or small samples weaken them. Aggregates may mix different turns and cases.",
                  "- Sample sizes are shown; small-sample p95 values are not reliable. Absolute numbers exclude Copilot Studio harness overhead.", ""]
        return "\n".join(lines)


def _pct(values: list[float], *, confidence: bool = False) -> dict[str, Any]:
    vals = [float(v) for v in values if v is not None]
    if not vals:
        return {"n": 0, "p50": None, "p95": None, "mean": None, "min": None, "max": None}
    vals.sort()
    result = {"n": len(vals), "p50": round(_quantile(vals, 0.5), 1), "p95": round(_quantile(vals, 0.95), 1),
              "mean": round(statistics.fmean(vals), 1), "min": round(vals[0], 1), "max": round(vals[-1], 1)}
    if confidence and len(vals) >= 20:
        rng = random.Random(42)
        p50, p95 = [], []
        for _ in range(1000):
            sample = sorted(rng.choices(vals, k=len(vals)))
            p50.append(_quantile(sample, 0.5))
            p95.append(_quantile(sample, 0.95))
        for name, estimates in (("p50", p50), ("p95", p95)):
            estimates.sort()
            result[name + "_ci95"] = [round(_quantile(estimates, 0.025), 1), round(_quantile(estimates, 0.975), 1)]
    return result


def _estimate(stats: dict[str, Any], name: str) -> str:
    ci = stats.get(name + "_ci95")
    return f"{stats[name]} [{ci[0]}, {ci[1]}]" if ci else f"{stats[name]} [n/a]"


def _quantile(sorted_vals: list[float], q: float) -> float:
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = (len(sorted_vals) - 1) * q
    lo, hi = int(pos), min(int(pos) + 1, len(sorted_vals) - 1)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)


def run_bench(rt: Runtime, scenarios: ScenarioSet, variants: list[str] | None = None, repeat: int | None = None,
              progress=None) -> BenchReport:
    chosen = [v for v in scenarios.variants if not variants or v.name in variants]
    names = [v.name for v in scenarios.variants]
    if len(set(names)) != len(names):
        raise ValueError("Scenario variant names must be unique")
    if variants and set(variants) - set(names):
        raise ValueError("Unknown variants: " + ", ".join(sorted(set(variants) - set(names))))
    if not chosen or not scenarios.conversations or any(not c.turns for c in scenarios.conversations):
        raise ValueError("A benchmark needs variants and non-empty conversations")
    if not isinstance(scenarios.target_label, str) or not isinstance(scenarios.require_real_provider, bool):
        raise ValueError("target_label must be a string and require_real_provider must be a boolean")
    for conversation in scenarios.conversations:
        for turn in conversation.turns:
            _validate_expect(turn.expect)
    reps = scenarios.repeat if repeat is None else repeat
    if reps < 1:
        raise ValueError("Benchmark repeat must be at least 1")
    if rt.config.mock_base_url and any(v.faults for v in chosen):
        raise ValueError("Scenario faults require in-process mocks; remote mock faults are not controlled by the benchmark")
    fault_fields = {"id", "dependency", "route_id", "path_regex", "variant", "status", "delay_ms", "body", "remaining"}
    for variant in chosen:
        for fault in variant.faults:
            if not isinstance(fault, dict) or set(fault) - fault_fields:
                raise ValueError(f"{variant.name}: invalid fault fields")
            if fault.get("dependency") and fault["dependency"] not in rt.registry.pack["dependencies"]:
                raise ValueError(f"{variant.name}: unknown fault dependency {fault['dependency']}")
            try:
                if fault.get("path_regex"):
                    re.compile(fault["path_regex"])
            except (re.error, TypeError) as e:
                raise ValueError(f"{variant.name}: invalid fault path_regex: {e}") from e
            for key, lower, upper in (("delay_ms", 0, None), ("status", 100, 599), ("remaining", 1, None)):
                value = fault.get(key)
                if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value < lower or (upper is not None and value > upper)):
                    raise ValueError(f"{variant.name}: invalid fault {key}")
    if not isinstance(scenarios.prices_usd_per_million, dict):
        raise ValueError("prices_usd_per_million must map deployment names to input/output prices")
    for model, price in scenarios.prices_usd_per_million.items():
        if not isinstance(model, str) or not isinstance(price, dict) or set(price) != {"input", "output"} or any(
                isinstance(x, bool) or not isinstance(x, (int, float)) or not 0 <= x < float("inf") for x in price.values()):
            raise ValueError("Each price must have non-negative numeric input and output USD per million tokens")
    report = BenchReport(scenario=scenarios.name, started_at=datetime.now(timezone.utc).isoformat(), provider=rt.provider.name,
                         variants=[asdict(v) for v in chosen], records=[], agent=rt.blueprint.agent.name,
                         prices_usd_per_million=scenarios.prices_usd_per_million,
                         experiment={"repeat": reps, "target_label": scenarios.target_label,
                                     "require_real_provider": scenarios.require_real_provider,
                                     "order": "rotating interleaved variants per repetition",
                                     "default_model": rt.config.default_model, "model_map": rt.config.model_map,
                                     "role_models": rt.config.role_models, "timeout_s": rt.config.request_timeout_s,
                                     "prompt_output_capture": rt.config.capture_prompt_outputs})
    if scenarios.require_real_provider and rt.provider.name == "scripted":
        report.issues.append("A real provider was required, but the scripted provider is active")
    fault_hits = {v.name: [0] * len(v.faults) for v in chosen}
    for rep in range(reps):
        ordered = chosen[rep % len(chosen):] + chosen[:rep % len(chosen)]
        for variant in ordered:
            rt.registry.clear_faults()
            faults = [rt.registry.add_fault(**f) for f in variant.faults]
            try:
                for conv_s in scenarios.conversations:
                    conv, start = rt.agent.start(user=conv_s.user or variant.user, model_override=variant.model_override)
                    start_trace = start.trace.to_dict()
                    report.startups.append({"variant": variant.name, "conversation": conv_s.name, "repeat": rep, "trace": start_trace})
                    calls = []
                    if start_trace["warnings"] or any(c.get("error") for c in start_trace["llm_calls"]):
                        report.issues.append(f"{variant.name}/{conv_s.name} repeat {rep + 1}: startup warning or model error")
                    for issue in _trace_issues(start_trace):
                        report.issues.append(f"{variant.name}/{conv_s.name} repeat {rep + 1} startup: {issue}")
                    try:
                        for i, turn in enumerate(conv_s.turns):
                            t0 = time.perf_counter()
                            err = None
                            try:
                                res = rt.agent.send(conv, turn.user or "", turn.value)
                                elapsed_ms = (time.perf_counter() - t0) * 1000
                                rd = res.to_dict()
                                reply = res.text()
                                rd["trace"]["summary"]["total_ms"] = elapsed_ms
                            except Exception as e:  # Failures are retained as experiment data.
                                err = f"{type(e).__name__}: {e}"
                                rd = {"trace": {"summary": {"total_ms": (time.perf_counter() - t0) * 1000, "llm_ms": 0, "http_ms": 0}, "llm_calls": [], "warnings": []}, "topics": []}
                                reply = ""
                            summ = rd["trace"]["summary"]
                            calls.extend(rd["trace"]["llm_calls"])
                            rec = TurnRecord(variant=variant.name, conversation=conv_s.name, repeat=rep, turn_index=i, user=turn.user or json.dumps(turn.value),
                                             reply=reply, total_ms=summ["total_ms"], llm_ms=summ["llm_ms"], http_ms=summ["http_ms"],
                                             llm_calls=rd["trace"]["llm_calls"], topics=rd.get("topics") or [],
                                             checks=run_checks(turn.expect, reply, rd) if not err else [], warnings=rd["trace"]["warnings"], error=err,
                                             trace=rd["trace"])
                            report.records.append(rec)
                            if err or any(c.get("error") for c in rec.llm_calls) or any(not c["ok"] for c in rec.checks):
                                report.issues.append(f"{variant.name}/{conv_s.name} repeat {rep + 1} turn {i + 1}: error or failed check")
                            if rec.warnings:
                                report.issues.append(f"{variant.name}/{conv_s.name} repeat {rep + 1} turn {i + 1}: trace warning(s); review before comparison")
                            for issue in _trace_issues(rec.trace):
                                report.issues.append(f"{variant.name}/{conv_s.name} repeat {rep + 1} turn {i + 1}: {issue}")
                            if progress:
                                progress(rec)
                            if conv.ended:
                                if i + 1 < len(conv_s.turns):
                                    report.issues.append(f"{variant.name}/{conv_s.name} repeat {rep + 1}: conversation ended before all turns")
                                break
                        if scenarios.target_label:
                            target_calls = [c for c in calls if c.get("label") == scenarios.target_label and not c.get("error")]
                            if not target_calls:
                                report.issues.append(f"{variant.name}/{conv_s.name} repeat {rep + 1}: target model call {scenarios.target_label!r} not observed successfully")
                            expected_model = variant.model_override.get(scenarios.target_label)
                            if expected_model and rt.provider.name != "scripted" and any(c.get("model") != expected_model and not str(c.get("model")).endswith(":" + expected_model) for c in target_calls):
                                report.issues.append(f"{variant.name}/{conv_s.name} repeat {rep + 1}: target call did not use configured deployment {expected_model!r}")
                    finally:
                        rt.agent.conversations.pop(conv.id, None)
            finally:
                for i, fault in enumerate(faults):
                    fault_hits[variant.name][i] += fault.hits
                    if not fault.hits:
                        report.issues.append(f"{variant.name} repeat {rep + 1}: fault {i + 1} did not match any request")
                rt.registry.clear_faults()
    report.fault_hits = fault_hits
    return report


def write_report(report: BenchReport, out_dir: Path) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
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

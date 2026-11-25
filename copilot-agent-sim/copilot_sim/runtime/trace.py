"""Per-turn trace: every node, flow action, HTTP call and model call, with timings."""
from __future__ import annotations

import time
from dataclasses import dataclass, field, asdict
from typing import Any


@dataclass
class Span:
    kind: str                  # node | flow | flow_action | http | llm | prompt | knowledge | warning | message
    name: str
    started_at: float
    duration_ms: float = 0.0
    detail: dict[str, Any] = field(default_factory=dict)
    children: list["Span"] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        return d


class Trace:
    def __init__(self):
        self.root: list[Span] = []
        self._stack: list[Span] = []
        self.warnings: list[str] = []
        self.llm_calls: list[dict[str, Any]] = []
        self.http_calls: list[dict[str, Any]] = []
        self.messages: list[dict[str, Any]] = []

    def start(self, kind: str, name: str, **detail) -> Span:
        span = Span(kind=kind, name=name, started_at=time.perf_counter(), detail=detail)
        (self._stack[-1].children if self._stack else self.root).append(span)
        self._stack.append(span)
        return span

    def end(self, span: Span, **detail) -> None:
        span.duration_ms = (time.perf_counter() - span.started_at) * 1000
        span.detail.update(detail)
        if self._stack and self._stack[-1] is span:
            self._stack.pop()
        elif span in self._stack:
            while self._stack and self._stack[-1] is not span:
                self._stack.pop()
            self._stack.pop()

    def event(self, kind: str, name: str, **detail) -> Span:
        span = Span(kind=kind, name=name, started_at=time.perf_counter(), detail=detail)
        (self._stack[-1].children if self._stack else self.root).append(span)
        return span

    def warn(self, message: str) -> None:
        self.warnings.append(message)
        self.event("warning", message[:200])

    def llm(self, telemetry: dict[str, Any]) -> None:
        self.llm_calls.append(telemetry)

    def http(self, entry: dict[str, Any]) -> None:
        self.http_calls.append(entry)

    def to_dict(self) -> dict[str, Any]:
        return {"spans": [s.to_dict() for s in self.root], "warnings": self.warnings, "llm_calls": self.llm_calls,
                "http_calls": self.http_calls, "messages": self.messages,
                "summary": self.summary()}

    def summary(self) -> dict[str, Any]:
        llm_ms = sum(c.get("latency_ms", 0) or 0 for c in self.llm_calls)
        http_ms = sum(c.get("duration_ms", 0) or 0 for c in self.http_calls)
        total = sum(s.duration_ms for s in self.root)
        return {"total_ms": round(total, 1), "llm_ms": round(llm_ms, 1), "llm_calls": len(self.llm_calls),
                "http_ms": round(http_ms, 1), "http_calls": len(self.http_calls), "warnings": len(self.warnings),
                "llm_share": round(llm_ms / total, 3) if total else 0.0}

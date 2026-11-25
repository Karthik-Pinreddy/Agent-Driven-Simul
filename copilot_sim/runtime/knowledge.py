"""Knowledge retrieval for SearchAndSummarizeContent / generative answers.

Local keyword retrieval over the knowledge sources in the export plus any documents dropped into the
workspace `knowledge/` folder; the active LLM provider summarises the hits with citations.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..blueprint.model import Blueprint
from ..blueprint.parsers import extract_text
from .llm import LLMProvider
from .trace import Trace

_WORD = re.compile(r"[a-z0-9]{3,}")
_STOP = {"the", "and", "for", "with", "that", "this", "what", "how", "can", "are", "you", "about", "from", "have", "does", "will", "when", "where", "which", "there", "please", "need", "want", "know"}


@dataclass
class Chunk:
    source: str
    text: str
    order: int


class KnowledgeEngine:
    def __init__(self, blueprint: Blueprint, provider: LLMProvider, knowledge_dir: Path | None = None, chunk_chars: int = 900):
        self.provider = provider
        self.chunks: list[Chunk] = []
        for ks in blueprint.knowledge:
            if ks.content_text:
                self._add(ks.name, ks.content_text, chunk_chars)
        if knowledge_dir and knowledge_dir.exists():
            for f in sorted(knowledge_dir.iterdir()):
                if f.is_file():
                    text = extract_text(f.name, f.read_bytes())
                    if text:
                        self._add(f.name, text, chunk_chars)

    def _add(self, source: str, text: str, chunk_chars: int) -> None:
        paras = [p.strip() for p in re.split(r"\n\s*\n|\r\n\s*\r\n", text) if p.strip()]
        buf, order = "", 0
        for p in paras:
            if len(buf) + len(p) > chunk_chars and buf:
                self.chunks.append(Chunk(source, buf, order))
                order += 1
                buf = ""
            buf = (buf + "\n" + p).strip()
        if buf:
            self.chunks.append(Chunk(source, buf, order))

    @property
    def available(self) -> bool:
        return bool(self.chunks)

    @staticmethod
    def _terms(text: str) -> set[str]:
        return {w for w in _WORD.findall(text.lower()) if w not in _STOP}

    def retrieve(self, query: str, k: int = 4) -> list[tuple[float, Chunk]]:
        q = self._terms(query)
        if not q:
            return []
        scored = []
        for c in self.chunks:
            terms = self._terms(c.text)
            overlap = len(q & terms)
            if overlap:
                scored.append((overlap / (len(q) ** 0.5), c))
        scored.sort(key=lambda s: -s[0])
        return scored[:k]

    def answer(self, query: str, trace: Trace, *, instructions: str = "", model_override: dict[str, str] | None = None,
               model_hint: str = "") -> dict[str, Any] | None:
        span = trace.start("knowledge", "SearchAndSummarizeContent", query=query[:200])
        hits = self.retrieve(query)
        if not hits:
            trace.end(span, result="no_hits", chunks=len(self.chunks))
            return None
        context = "\n\n".join(f"[{i + 1}] ({c.source})\n{c.text}" for i, (_, c) in enumerate(hits))
        system = ("Answer the user's question using only the numbered sources below. Cite sources as [n]. "
                  "If the sources do not answer the question, reply exactly: NO_ANSWER.\n" + (instructions or ""))
        result = self.provider.chat(
            [{"role": "system", "content": system}, {"role": "user", "content": f"Sources:\n{context}\n\nQuestion: {query}"}],
            role="knowledge", label="knowledge:summarize", model_hint=model_hint, model_override=model_override)
        tele = result.telemetry.to_dict() if result.telemetry else {}
        trace.llm(tele)
        text = result.text.strip()
        if tele.get("provider") == "scripted":
            text = hits[0][1].text[:600] + f" [1]"
        trace.end(span, result="answered" if text and "NO_ANSWER" not in text else "no_answer", hits=len(hits), latency_ms=tele.get("latency_ms"))
        if not text or "NO_ANSWER" in text or tele.get("error"):
            return None
        return {"Text": text, "Citations": [{"Id": str(i + 1), "Title": c.source, "Text": c.text[:300]} for i, (_, c) in enumerate(hits)],
                "Sources": sorted({c.source for _, c in hits})}

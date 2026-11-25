"""AI Builder prompt execution: render the prompt from its segments and call the model."""
from __future__ import annotations

import re
from typing import Any

from ..blueprint.model import Prompt
from .llm import LLMProvider
from .trace import Trace


class PromptEngine:
    def __init__(self, provider: LLMProvider):
        self.provider = provider

    def render(self, prompt: Prompt, inputs: dict[str, Any]) -> str:
        lowered = {str(k).lower(): v for k, v in inputs.items()}
        parts = []
        for seg in prompt.segments:
            if seg.type == "literal":
                parts.append(seg.text)
            else:
                val = lowered.get(seg.id.lower())
                if val is None:
                    # Flow bindings sometimes use a different casing/alias than the prompt input id.
                    for k, v in lowered.items():
                        if k.replace("_", "") == seg.id.lower().replace("_", ""):
                            val = v
                            break
                parts.append("" if val is None else str(val))
        return "".join(parts)

    def run(self, prompt: Prompt, inputs: dict[str, Any], trace: Trace | None = None,
            model_override: dict[str, str] | None = None) -> dict[str, Any]:
        """Returns an AI Builder-shaped response: {"responsev2": {"predictionOutput": {"text": ...}}, ...}."""
        text_prompt = self.render(prompt, inputs)
        span = trace.start("prompt", prompt.name, model_hint=prompt.model_type, chars=len(text_prompt)) if trace else None
        wants_json = prompt.output_format == "json" or bool(re.search(r"return\s+only\s+(valid\s+)?json|output.*json", text_prompt, re.I))
        result = self.provider.chat(
            [{"role": "user", "content": text_prompt}], role="prompts", label=f"prompt:{prompt.name}",
            model_hint=prompt.model_type, temperature=prompt.temperature if prompt.temperature is not None else None,
            json_mode=False, model_override=model_override)
        tele = result.telemetry.to_dict() if result.telemetry else {}
        if self.provider.config.capture_prompt_outputs:
            tele["output_text"] = result.text
        if trace:
            trace.llm(tele)
            trace.end(span, latency_ms=tele.get("latency_ms"), model=tele.get("model"), output_chars=len(result.text), error=tele.get("error"))
            if tele.get("error"):
                trace.warn(f"Prompt {prompt.name} failed: {tele['error']}")
        structured = result.json() if wants_json else None
        return {"responsev2": {"predictionOutput": {"text": result.text, "structuredOutput": structured},
                               "operationStatus": "Error" if tele.get("error") else "Success",
                               "error": {"message": tele.get("error")} if tele.get("error") else None},
                "telemetry": tele}

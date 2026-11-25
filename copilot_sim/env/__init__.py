"""Create a workspace from an export: blueprint, editable mocks, parameters, Docker Compose, plan summary."""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any

import yaml

from ..blueprint import Blueprint, load_blueprint
from ..mocks.generator import generate_mock_pack, write_mock_pack
from ..runtime.factory import default_parameters


def write_workspace(export_path: str | Path, out_dir: str | Path, *, force: bool = False, extra_assumptions: list[str] | None = None,
                    extra_sections: dict[str, list[str]] | None = None) -> tuple[Blueprint, Path]:
    out = Path(out_dir)
    export_path = Path(export_path)
    in_place = export_path.exists() and export_path.resolve() == (out / "export").resolve()
    if out.exists() and any(out.iterdir()) and not force and not in_place:
        raise FileExistsError(f"{out} is not empty; use --force to overwrite generated files (your edited mocks are kept unless --force)")
    out.mkdir(parents=True, exist_ok=True)
    if in_place:
        pass
    elif export_path.is_file():
        shutil.copy(export_path, out / "export.zip")
    else:
        if (out / "export").exists():
            shutil.rmtree(out / "export")
        shutil.copytree(export_path, out / "export")
    bp = load_blueprint(export_path)
    bp.assumptions.extend(extra_assumptions or [])

    (out / "blueprint.json").write_text(json.dumps(bp.to_dict(), indent=2, default=str, ensure_ascii=False), encoding="utf-8")
    mocks_dir = out / "mocks"
    if force or not mocks_dir.exists():
        if mocks_dir.exists():
            shutil.rmtree(mocks_dir)
        write_mock_pack(generate_mock_pack(bp), mocks_dir)
    params = default_parameters(bp)
    if force or not (out / "parameters.json").exists():
        (out / "parameters.json").write_text(json.dumps(params, indent=2), encoding="utf-8")
    if not (out / "user.json").exists():
        (out / "user.json").write_text(json.dumps({"Id": "user-0001", "FirstName": "Alex", "LastName": "Tester", "DisplayName": "Alex Tester",
                                                   "Email": "alex.tester@example.com", "PrincipalName": "alex.tester@example.com", "Language": "en-US",
                                                   "IsLoggedIn": True}, indent=2), encoding="utf-8")
    (out / "knowledge").mkdir(exist_ok=True)
    (out / "knowledge" / "README.md").write_text("Drop .docx / .txt / .md documents here to ground SearchAndSummarizeContent and generative answers.\n", encoding="utf-8")
    if not (out / "scripted_responses.yaml").exists():
        (out / "scripted_responses.yaml").write_text(_scripted_template(bp), encoding="utf-8")
    (out / "scenarios").mkdir(exist_ok=True)
    if force or not (out / "scenarios" / "sample.yaml").exists():
        from ..runtime.factory import load_runtime
        from ..scenarios.runner import sample_scenario
        rt = load_runtime(out, sleep_in_mocks=False)
        (out / "scenarios" / "sample.yaml").write_text(yaml.safe_dump(sample_scenario(rt), sort_keys=False, allow_unicode=True, width=120), encoding="utf-8")
    if not (out / ".env").exists():
        (out / ".env").write_text(_env_template(bp), encoding="utf-8")
    (out / "docker-compose.yml").write_text(_compose(bp, out), encoding="utf-8")
    (out / "plan.md").write_text(plan_markdown(bp, params, extra_sections), encoding="utf-8")
    (out / ".gitignore").write_text(".env\nreports/\n", encoding="utf-8")
    return bp, out


def _env_template(bp: Blueprint) -> str:
    hints = sorted({h for h in bp.models_in_use() if h})
    example = json.dumps({h: "<provider:deployment>" for h in hints})
    return ("# Workspace overrides. Empty values inherit the project .env; offline scripted mode is the default when no provider is set (never commit real keys).\n"
            "# SIM_LLM_PROVIDER=scripted | azure_openai | openai | anthropic_foundry | multi\n"
            "AZURE_OPENAI_ENDPOINT=\nAZURE_OPENAI_API_KEY=\nAZURE_OPENAI_API_VERSION=\nAZURE_OPENAI_DEPLOYMENT=\n"
            "ANTHROPIC_FOUNDRY_BASE_URL=\nANTHROPIC_FOUNDRY_API_KEY=\nANTHROPIC_FOUNDRY_MODEL=\n"
            f"# Copilot Studio model ids found in the export → deployments (with multi, use provider:deployment). Example:\n# SIM_MODEL_MAP={example}\nSIM_MODEL_MAP={{}}\n"
            "SIM_MODEL_ORCHESTRATOR=\nSIM_MODEL_PROMPTS=\nSIM_MODEL_KNOWLEDGE=\n"
            "# Captured prompt outputs may contain sensitive data and are stored in traces/reports.\nSIM_CAPTURE_PROMPT_OUTPUTS=false\n"
            "# Simulated model latency when SIM_LLM_PROVIDER=scripted (ms)\nSIM_SCRIPTED_LATENCY_MS=0\n"
            "SIM_AGENT_PORT=8080\nSIM_MOCK_PORT=8090\n# Set when the agent runs in a separate container from the mocks (compose does this)\nSIM_MOCK_BASE_URL=\n")


def _scripted_template(bp: Blueprint) -> str:
    lines = ["# Pin deterministic model answers for offline runs (SIM_LLM_PROVIDER=scripted).",
             "# Each rule: a regex matched against '<label>\\n<system prompt>\\n<user prompt>' and the response to return.",
             "# Labels look like prompt:<AI Builder prompt name>, orchestration, knowledge:summarize.", "responses:"]
    for p in bp.prompts[:10]:
        lines.append(f"  # - match: 'prompt:{p.name}'\n  #   response: '<exact text the real model returns for this prompt>'")
    if not bp.prompts:
        lines.append("  # - match: 'orchestration.*vpn'\n  #   response: 'The VPN service is available.'")
    return "\n".join(lines) + "\n"


def _compose(bp: Blueprint, workspace: Path) -> str:
    repo_root = Path(__file__).resolve().parents[2]
    try:
        rel = os.path.relpath(repo_root, workspace.resolve()).replace("\\", "/")
    except ValueError:  # different drive on Windows
        rel = str(repo_root).replace("\\", "/")
    return f"""# Generated by copilot-sim for "{bp.agent.name}".
# Build context is the copilot-agent-sim repository (override with COPILOT_SIM_ROOT); this workspace is mounted at /workspace.
services:
  mocks:
    build:
      context: ${{COPILOT_SIM_ROOT:-{rel}}}
    command: ["mock-serve", "/workspace", "--host", "0.0.0.0", "--port", "8090"]
    volumes:
      - ./:/workspace
    ports:
      - "${{SIM_MOCK_PORT:-8090}}:8090"
    healthcheck:
      test: ["CMD", "python", "-c", "import urllib.request;urllib.request.urlopen('http://localhost:8090/_admin/health')"]
      interval: 5s
      timeout: 3s
      retries: 10

  agent:
    build:
      context: ${{COPILOT_SIM_ROOT:-{rel}}}
    command: ["serve", "/workspace", "--host", "0.0.0.0", "--port", "8080"]
    env_file:
      - .env
    environment:
      SIM_MOCK_BASE_URL: http://mocks:8090
    volumes:
      - ./:/workspace
    ports:
      - "${{SIM_AGENT_PORT:-8080}}:8080"
    depends_on:
      mocks:
        condition: service_healthy
"""


def plan_markdown(bp: Blueprint, params: dict[str, Any], extra_sections: dict[str, list[str]] | None = None) -> str:
    a = bp.agent
    L = [f"# Simulation plan — {a.name}", "",
         "This workspace re-implements the exported Copilot Studio agent locally. Everything below was derived from the export; "
         "items marked *assumed* are simulator defaults you may need to adjust.", "",
         "## Agent", "",
         f"- Schema name: `{a.schema_name}`", f"- Orchestration: **{a.orchestration}** (model id `{a.model_hint or 'n/a'}`)",
         f"- Authentication: {a.authentication_mode} → simulated signed-in user from `user.json` *(assumed)*",
         f"- Instructions: {len(a.instructions)} chars", f"- Conversation starters: {len(a.conversation_starters)}", "",
         "## What will run locally", "", "| Component | Count | How it is simulated |", "|---|---|---|",
         f"| Topics | {len(bp.topics)} | Interpreted node by node (Power Fx evaluated locally) |",
         f"| Power Automate flows | {len(bp.flows)} | Interpreted action by action; outbound HTTP goes to mocks |",
         f"| AI Builder prompts | {len(bp.prompts)} | Rendered from the export and sent to the configured LLM provider |",
         f"| Tools (MCP / connectors / flows) | {len(bp.tools)} | Flows run for real; MCP/connectors return canned data |",
         f"| Knowledge sources | {len(bp.knowledge)} | Local keyword retrieval + LLM summary (add files to `knowledge/`) |", "",
         "## Mocked dependencies", "", "| Dependency | Kind | Routes | Called from | Note |", "|---|---|---|---|---|"]
    for d in bp.dependencies:
        L.append(f"| `{d.id}` ({d.name}) | {d.kind} | {len(d.routes)} | {len(d.callers)} call site(s) | {d.note or ('mocked' if d.mockable else 'not mockable')} |")
    L += ["", "Edit `mocks/<dependency>/routes.json` to change canned responses; use fault variants to reproduce failures.", "",
          "## Environment variables → simulator values", "", "| Variable | Value in simulator | Used by |", "|---|---|---|"]
    for v in bp.environment_variables:
        name = v.display_name or v.name
        L.append(f"| `{name}` | `{params.get(name, '')}` | {', '.join(v.used_by_flows[:4]) or '–'} |")
    L += ["", "## Models referenced by the export", ""]
    for hint, uses in bp.models_in_use().items():
        L.append(f"- `{hint}` ← {', '.join(uses)}")
    L += ["", "Map these to your own deployments in `.env` (`SIM_MODEL_MAP`) and compare alternatives with `copilot-sim bench`.", "",
          "## Assumptions", ""] + [f"- {x}" for x in bp.assumptions] + ["", "## Limitations", ""] + [f"- {x}" for x in bp.limitations]
    for title, items in (extra_sections or {}).items():
        if items:
            L += ["", f"## {title}", ""] + [f"- {x}" for x in items]
    L += [
          "", "## Next steps", "",
          "1. `copilot-sim serve <workspace>` and open http://localhost:8080 to chat with the agent and inspect traces.",
          "2. Put the LLM credentials in `.env` (SIM_LLM_PROVIDER=azure_openai) to get real model behaviour.",
          "3. Describe the incident as a scenario in `scenarios/` and run `copilot-sim bench <workspace> scenarios/<file>.yaml`.",
          "4. Compare model variants / faults in the generated report under `reports/`.", ""]
    return "\n".join(L)

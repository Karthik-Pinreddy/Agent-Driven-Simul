# Copilot Agent Simulator

Upload a **Copilot Studio agent architecture** or solution export to generate a reviewable local simulation with configurable mocks. A diagram does not contain enough information to reproduce an incident faithfully by itself. Supply and review the real prompts, representative sanitized inputs, dependency behavior, settings and production traces before using the simulator to test hypotheses. Findings and model recommendations must be validated in the owning team's tenant.

```text
architecture diagram (+ notes)          Copilot Studio export (.zip)
        │ parse graph / vision LLM                │ parse
        ▼                                         │
ArchitectureSpec (architecture.json — reviewable, assumptions tagged)
        │ synthesize                              │
        ▼                                         ▼
synthetic Copilot Studio export (topics YAML · flows JSON · prompts · env vars)  ──►  same pipeline
        │  copilot-sim plan / portal
        ▼
Workspace: blueprint.json · mocks/<dependency>/routes.json · parameters.json · scenarios/ · plan.md · intake-report.md · docker-compose.yml
        │  copilot-sim serve / chat / bench
        ▼
Local agent runtime  ──►  mocked Workday / Salesforce / Cosmos / Entra / connectors (fault-injectable)
        └──────────────►  real LLM (Azure OpenAI / OpenAI / Anthropic Foundry) or offline scripted model, with per-call latency telemetry
        ▼
Trace per turn · request journal · bench report comparing models and faults
```

The parser, interpreter and mocks are approximations, not a complete Copilot Studio implementation. Review all assumptions and warnings; behavior not represented in the input or supported by the runtime cannot be assumed to match production.

## Two ways in

| Input | What happens | Fidelity |
|---|---|---|
| **Architecture diagram** (`.drawio`/`.xml`, `.vsdx`, `.mmd`, `.png/.jpg`, `.pdf`, `.docx` with an embedded diagram) + optional notes | Structured formats are parsed into a node/edge graph offline; images and notes are interpreted by a vision-capable model. The result is an `ArchitectureSpec` with every inferred item marked *assumed* and a list of **questions for the owning team**. A synthesizer then generates the agent in Copilot Studio format: topics with trigger phrases, flows that call each system (identity token first), AI Builder prompts with their model ids, env vars, system topics. | Architecture-level: integration shape, call order, where latency lives, model behaviour per prompt. Not the team's exact prompt text or payloads — until you paste them into `architecture.json` and re-synthesize. |
| **Copilot Studio export** (`.zip`) | Extracts supported agent metadata, topics, flows, tools, knowledge references, prompts and environment variables. | Partial local interpretation; unsupported behavior, tenant services and production configuration may differ. |

Both paths produce the same workspace, so mocks, chat, traces and the bench work identically.

## What it does

| Stage | What happens |
|---|---|
| **Derive dependencies** | Outbound HTTP calls inside flows are grouped by base URL / host / connector into *dependencies*, each with route patterns and an inferred response shape (from `Parse JSON` schemas and every `body('X')?['a']?['b']` the flow reads). |
| **Mock** | One editable `routes.json` per dependency with a canned success response and fault variants (`slow`, `server_error`, `timeout`, `unauthorized`, `business_error`). Faults are injected at runtime (UI / API / scenario). Every request is journaled. |
| **Run** | Topics are interpreted node by node (Power Fx evaluated locally; questions and Adaptive Cards pause for input; redirects, interruptions, system topics). Flows are interpreted action by action honouring `runAfter`, scopes, Try/Catch, loops, variables, `Terminate`. AI Builder prompts are rendered and sent to the model. Generative orchestration uses tool-calling over topics/tools/knowledge. |
| **Measure** | Every model call records role, Copilot Studio model id, local model used, latency, time-to-first-token, tokens, errors. Every HTTP call records target, status, duration. The trace tells you whether a slow turn was the model or the backend. |
| **Bench** | A YAML scenario replays conversations across *variants* (model overrides per Copilot Studio model id, injected faults) N times and writes a Markdown + JSON comparison: p50/p95 per turn and **per prompt**, model share, check pass-rate. |

## Install

```powershell
cd copilot-agent-sim
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
```

Requires Python 3.11+. Docker is optional (only for `docker compose`). PDF page rendering for the vision model needs `pip install pymupdf` (included in `requirements.txt`). An archived `.venv` may point to a different machine; do not share or reuse it. If it is broken, create a fresh environment under a different name rather than overwriting it, for example `python -m venv .venv-local`, then `.\.venv-local\Scripts\python.exe -m pip install -e . pytest`.

## Quick start — upload a diagram

```powershell
copilot-sim portal                      # http://127.0.0.1:8080 → "Upload architecture"
```

Pick the diagram (and any notes: prompts, URLs, the incident description), click **Create simulation**. You get the extracted architecture, the assumptions to confirm and the questions for the owning team; **Open the simulated agent** drops you into the chat with the trace panel. The same from the CLI:

```powershell
copilot-sim plan  diagrams\hr-agent.drawio --notes "case summary prompt runs on gpt-4o and is slow" -o workspaces\hr
copilot-sim extract diagrams\hr-agent.png -o review\architecture.json     # review/edit the spec first …
copilot-sim plan  review\architecture.json -o workspaces\hr               # … then build from it
copilot-sim synthesize workspaces\hr                                      # rebuild after editing workspaces\hr\architecture.json
```

For images, PDFs and free-text notes a vision-capable model must be configured (`.env`: `SIM_LLM_PROVIDER=azure_openai`, endpoint/key/deployment). draw.io, Visio and Mermaid files work fully offline through the structural heuristics; the model, when available, is used first and the heuristics are the fallback.

### Comparing models across providers (`multi`)

Set `SIM_LLM_PROVIDER=multi` with the credentials of each provider and `SIM_PRIMARY_PROVIDER` (default `azure_openai`). Model names may be prefixed `<provider>:<deployment>` (`azure_openai:gpt-4.1`, `anthropic_foundry:claude-sonnet-4-6`); unprefixed names use the primary provider. Scenario `model_override` values, `SIM_MODEL_MAP` and role models all accept prefixed names, and reports show the qualified name, so pricing keys must be qualified too. A provider that is referenced but not configured produces a recorded call error (the run is flagged invalid), not a silent fallback. Workspace `.env` files layer over the project `.env`; empty values are ignored so they inherit.

### Claude in Microsoft Foundry

Set `SIM_LLM_PROVIDER=anthropic_foundry`, `ANTHROPIC_FOUNDRY_API_KEY`, `ANTHROPIC_FOUNDRY_MODEL` (the **deployment name**), and either `ANTHROPIC_FOUNDRY_BASE_URL` or `ANTHROPIC_FOUNDRY_RESOURCE`. If both endpoint forms are set, the base URL wins. Values may be set in the process environment or the workspace `.env`; environment variables win, then workspace `.env`, then the project `.env`. Never paste credentials into scenarios, reports or chat; rotate exposed credentials. Provider configuration errors fail explicitly rather than switching to scripted mode. All real providers disable automatic SDK retries so failures remain visible; this can change behavior compared with the SDK default. Foundry uses the Anthropic Messages API with streaming; the SDK exposes no sampling parameters, so `temperature` is **not sent** to Foundry deployments (other providers receive it), which means outputs are not temperature-matched across providers; JSON mode requests JSON via instructions, not a provider-enforced schema. Compare like-for-like deployment settings and account for provider differences. API-key authentication is supported; Entra authentication is not yet implemented.

See [Anthropic's Foundry documentation](https://platform.claude.com/docs/en/build-with-claude/claude-in-microsoft-foundry) for deployment and regional availability. Support in this simulator does **not** establish that a deployment is selectable for the team's Copilot Studio or AI Builder prompt.

## Quick start — from an export

```powershell
copilot-sim inspect path\to\AgentExport.zip
copilot-sim plan path\to\AgentExport.zip -o workspaces\my-agent
copilot-sim serve workspaces\my-agent        # http://127.0.0.1:8080  — chat + trace + model calls + mocks tabs
copilot-sim chat  workspaces\my-agent --trace
```

Then plug in a real model (edit `workspaces\my-agent\.env`):

```text
SIM_LLM_PROVIDER=azure_openai
AZURE_OPENAI_ENDPOINT=https://<resource>.openai.azure.com
AZURE_OPENAI_API_KEY=...
AZURE_OPENAI_DEPLOYMENT=<default deployment>
SIM_MODEL_MAP={"GPT41": "gpt-4.1", "gpt-56-ceres": "gpt-4o"}     # Copilot Studio model ids → your deployments
```

and reproduce the incident / compare alternatives:

```powershell
copilot-sim bench workspaces\my-agent scenarios\sample.yaml --repeat 3
#    → workspaces\my-agent\reports\*.md
```

Fixtures included: `tests/fixtures/hpe_hr_agent.zip` and `tests/fixtures/it_support_agent.zip` (real exports), `tests/fixtures/hr_agent.drawio` and `tests/fixtures/it_helpdesk.mmd` (diagrams).

## The workspace

```text
workspaces/my-agent/
  inputs/                  the uploaded diagram / notes (diagram intake only)
  architecture.json        the extracted ArchitectureSpec — EDIT THIS and run `copilot-sim synthesize` (diagram intake only)
  intake-report.md         what was understood, assumptions to confirm, questions for the owning team (diagram intake only)
  export/ or export.zip    the (synthesized or uploaded) Copilot Studio export the runtime interprets
  blueprint.json           everything parsed (read-only reference)
  plan.md                  what will run, what is mocked, assumptions, limitations
  mocks/<dep>/routes.json  canned responses + fault variants — EDIT THESE to match real payloads
  parameters.json          environment-variable values (URL-like → mock://<dep>; set a real https:// URL to call the real system)
  user.json                the simulated signed-in user (System.User.*)
  knowledge/               drop .docx/.txt/.md here to ground SearchAndSummarizeContent / generative answers
  scripted_responses.yaml  pin exact model answers for offline runs (regex → response)
  scenarios/sample.yaml    starter scenario; edit turns/variants to describe the incident
  .env                     LLM provider + model map (never commit)
  docker-compose.yml       agent + mocks as two containers
  reports/                 bench output
```

### Improving a diagram-based simulation

The diagram gives the shape; the team gives the detail. The `intake-report.md` lists exactly what to ask for. As answers arrive, put them where they belong and re-synthesize (`copilot-sim synthesize <workspace>` or the **Intake** tab):

- real prompt text → `architecture.json › prompts[].instructions`
- trigger phrases / topic steps → `architecture.json › topics[]`
- API response payloads → `architecture.json › systems[].operations[].response_fields`, then adjust `mocks/<dep>/routes.json`
- documents → `knowledge/`
- model ids → `architecture.json › agent.model`, `prompts[].model`, mapped to your deployments in `.env`

## Scenarios and the bench

```yaml
name: Formatting latency — case summary prompt
repeat: 20
target_label: "prompt:Case Summary Formatter"
require_real_provider: true
# Optional, independently verified prices in USD per million tokens.
prices_usd_per_million:
  current-deployment: {input: 1.0, output: 2.0} # examples only; replace with actual prices
  candidate-deployment: {input: 1.0, output: 2.0}
variants:
  - name: current
    model_override: { "prompt:Case Summary Formatter": "current-deployment" }
  - name: candidate
    model_override: { "prompt:Case Summary Formatter": "candidate-deployment" }
conversations:
  - name: leave question
    turns:
      - user: create hr case
        expect:
          not_empty: true
          prompt:
            label: "prompt:Case Summary Formatter"
            expect:
              contains_all: ["reviewed expected detail"]
```

Replace all example inputs, deployments, prices and expectations with team-approved values. The named target must run successfully in **each conversation repetition** on a measured turn; startup calls are recorded separately. For `expect.prompt`, set `SIM_CAPTURE_PROMPT_OUTPUTS=true`: this opts in to storing prompt outputs in traces and JSON reports. Checks include `contains`, `contains_all`, `not_contains`, `regex`, `json`, `json_equals`, `max_latency_ms`, `max_chars`, `min_chars`, `topic`, `no_warnings`, `not_empty`, and prompt output checks using the applicable text/JSON checks. Exact JSON equality can validate reviewed examples; it is not a general schema, safety or semantic-accuracy evaluator.

Variants are interleaved by rotating their order each repetition. The JSON report preserves per-turn traces as well as startup traces; startup latency is separate from turn latency. The report includes sample counts, per-turn and per-call distributions, TTFT, tokens and optional estimated USD costs. At 20 or more observations, percentile bootstrap intervals for latency use 1,000 seeded resamples; they assume independent observations and can mislead for correlated turns, shifting workload or small samples. Missing prices or usage produce an unavailable cost, not zero. Billing, caching and other charges must be verified independently. The report flags missing targets, unmatched faults, blocked or fallback in-process mock routes, provider errors, failed checks and premature conversation endings; the CLI exits nonzero for invalid runs. Remote mock routes cannot be validated this way and remote mocks cannot be controlled by benchmark fault variants. Simple checks and small samples do not establish equivalence or reliable p95; collect representative cases and human review, and validate changes in the tenant.

The bench compares deployments within one configured provider. Cross-provider experiments need separately controlled runs and are not directly randomized together. It does not automatically infer root cause, enforce equal prompts or deployment settings, or validate safety/semantic accuracy. Check traces and compare a model-only variant with separate prompt-length and backend-delay interventions.

**Data handling:** use sanitized data only. Workspaces, mock journals, traces and reports can contain prompts, user inputs, outputs, URLs or sensitive identifiers. Prompt-output capture is disabled by default; enabling it exposes prompt outputs in traces and reports. Keep artifacts in an approved restricted location, remove them according to team policy and review all files before sharing. Workspace parameters can enable real HTTP calls, so inspect them before execution. `.env` and virtual environments must not be shared; recreate the virtual environment on the target machine.

## Mocks and faults

- Flows reach every external system through the mock registry: `mock://<dependency-id>/path` (set in `parameters.json`) or by host name (e.g. `login.microsoftonline.com` is recognised automatically).
- Inject faults from the **Mocks** tab, the API, or a scenario variant:
  `POST /api/mocks/faults {"dependency": "...", "path_regex": "/api/workday", "variant": "server_error" | "delay_ms": 3000 | "status": 503, "remaining": 1}`
- Response bodies support `{{uuid}}`, `{{now}}`, `{{request.path.N}}`, `{{request.body.<field>}}`, `{{request.query.<name>}}`.
- Switch one dependency to the **real** system by putting its real `https://` URL in `parameters.json`; everything else stays mocked.
- `copilot-sim mock-serve <workspace>` runs the mocks as a standalone server (`/_h/<dependency>/...`, admin under `/_admin/*`) — that is what the compose file does.

## HTTP API (used by the UI)

`POST /api/intake` (multipart: `files[]`, `name`, `notes`, `force`) · `GET /api/workspaces` · `POST /api/workspaces/{name}/activate` · `GET|PUT /api/workspaces/{name}/architecture` · `POST /api/workspaces/{name}/resynthesize` · `POST /api/conversations` · `POST /api/conversations/{id}/messages {text|value, model_override}` · `GET /api/conversations/{id}` · `GET /api/info` · `GET /api/blueprint` · `GET|POST|DELETE /api/mocks/faults` · `GET /api/mocks/requests` · `POST /api/mocks/reload` · `POST /api/bench {scenario, variants, repeat}`

## Docker

```powershell
cd workspaces\my-agent
docker compose up --build       # agent on :8080, mocks on :8090 (SIM_MOCK_BASE_URL wires them)
```

## How faithful is it?

Reproduced: topic logic and Power Fx, flow wiring and error handling (Try/Catch/Terminate), prompt text + model behaviour, dependency failure modes, where time goes in a turn.

From a **diagram** specifically: the integration shape (which systems, in which order, through which flows), which prompt runs on which model, and dependency latency/failure behaviour — enough to reproduce architecture- and model-level issues such as "the formatting prompt is slow on model X". Topic wording, prompt text and payloads are synthesized placeholders until the owning team supplies them (the intake report asks for exactly those).

Not reproduced (stated on every `plan.md`): Microsoft's orchestration harness (its system prompts, moderation, overhead — compare latencies *relatively*), the exact trigger-phrase recogniser (we use exact/fuzzy phrase matching plus the model), knowledge sources that live only in the tenant (SharePoint/Dataverse — add documents to `knowledge/`), MCP/connector semantics (canned), Entra sign-in (simulated user). Offline mode's scripted model routes by keyword overlap and answers from a prompt's own output spec; use `scripted_responses.yaml` to pin real answers, or configure a real model.

## Development

```powershell
.\.venv\Scripts\python.exe -m pip install -e . pytest
.\.venv\Scripts\python.exe -m pytest tests -q
```

Layout: `copilot_sim/intake` (diagram readers, ArchitectureSpec, LLM/heuristic extraction, synthesizer) · `blueprint` (export parsers, dependency derivation) · `expr` (Power Fx and Workflow-Definition-Language evaluators) · `mocks` (generator, registry, server) · `runtime` (agent/dialog engine, flow engine, prompt engine, knowledge, LLM providers, trace) · `scenarios` (bench) · `env` (workspace/compose generation) · `server` (FastAPI + single-page UI).

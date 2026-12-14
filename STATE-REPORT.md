# Project Sandbox — State Report

This report records earlier Docker-based verification, not the current runtime. The current runner uses Podman; see [README.md](README.md) for current requirements and commands.

**Date:** 23 November 2026
**Repository:** `Agent-Driven-Simul` (working copy, 2 upstream commits + uncommitted changes described here)
**Purpose of this document:** record where the project stood before this engagement, every change made, where it stands now, and the exact steps left to run it end to end for the SWAT root-cause use case.

---

## 1. The goal

Receive any codebase, spin up a local Docker environment with **mocked external dependencies**, so a SWAT engineer can reproduce an incident and perform root-cause analysis on their own machine, offline.

---

## 2. Earlier state (as of the 19 November 2026 commits)

### 2.1 What existed and worked

| Area | State | Notes |
| --- | --- | --- |
| Intake | Done | Multi-ZIP + read-only Git, hashed snapshots, 64 MiB / 10k file limits |
| LLM analysis loop | Done, well-engineered | Bounded read-only tools, byte budgets, checkpoints, 429 handling, strict schema validation of model output, evidence re-verification against source |
| Fact pack | Python-first | AST-based env/secret reads, listeners vs. scripts, runtime versions. Other languages: regex only |
| JSON 1 / JSON 2 | Done | Findings read-only; questions only for exact env names the program reads; encrypted inputs; model never sees secret values |
| Emulator register | Done | ~35 protocol-faithful containers (Redis, Postgres, Cosmos, Azurite, Kafka, Keycloak…) |
| Client → emulator matching | Python only | `CLIENT_MARKERS` covered `psycopg`, `pymongo`, `azure.storage.blob`… no .NET/Node/Java/Go |
| Provisioning | Done | prepare → commit → stack, startup order, TCP/process probes, integrity fingerprints |
| Network isolation | Done | Squid egress proxy; private/metadata ranges denied |
| Portal + gateway | Done | Isolated-origin app access, WebSocket proxy, per-user auth, session recovery, reports |

### 2.2 The gaps that mattered for the goal

| Gap | Impact on SWAT use |
| --- | --- |
| **External services could not be mocked.** Design explicitly said *"do not silently substitute a mock"*; the agent was told to ask the team for real endpoint + key. WireMock/MockServer images were *registered* but nothing generated stubs for them. | Offline reproduction impossible for anything touching Azure OpenAI, AI Search, Key Vault, Graph, third-party APIs |
| No Dockerfile / compose support — a hard blocker | Most real services ship a Dockerfile; they could not be provisioned |
| File-based configuration (`appsettings.json`, `application.yml`, `.env`) could not be bound — hard blocker | .NET / Spring / Node projects with file config could not be provisioned |
| Readiness was TCP/process only | "prepared" did not mean the app answered |
| No seed data into emulators | Reproduction against empty stores |
| No RCA tooling | Logs only in the post-stop report; no exec, no emulator queries, no view of what the app sent to externals |
| Failure log not fed back to the agent | Operator re-planned blind |
| Limits: 16 components / 8 services | |
| Test suite: 238 tests, **29 failing** on this machine | 72 errors from `Path.is_junction` (Python 3.12-only; machine has 3.11); ~20 stale fixtures from a refactor; 4 genuine bugs |
| Hygiene | Two scratch scripts at repo root with hard-coded IDs; four `agent/*.py` modules sharing an identical 72-line copy-pasted header |
| Live-model run | Never performed; `PLAN.md` said *"Live model analysis remains unverified"* |

---

## 3. Modifications made

### 3.1 Baseline hardening (Phase A)

| # | Change | Files |
| --- | --- | --- |
| A2 | Python 3.11 compatibility: `_is_link()` shim replacing `Path.is_junction` | `platform/discovery.py` |
| A2 | Stale test patches repointed from `platform.setup_agent.*` to `platform.agent.*`; ~20 fixtures updated to current wire contract (`consumers`, nested connections, derived ownership) | `tests/test_project_workflow.py`, `tests/test_analysis_reliability.py`, `tests/test_environment.py` |
| A2 | **Bug fix:** `analyze_project` loaded model settings before the unchanged-revision early return | `platform/controller.py` |
| A2 | **Bug fix:** module-level `BlobServiceClient.from_connection_string(os.getenv(...))` was not attributed to the blob emulator, so the team was wrongly asked for the connection string | `platform/emulators.py` |
| A2 | **Bug fix:** a setting moved to the component that imports its file left that file unreachable → analysis rejected | `platform/source_evidence.py` |
| A2 | **Bug fix:** default invalid-result cutoff of 2 contradicted README ("no fixed cutoff") | `platform/agent/loop.py` |
| A3 | **Dockerfile builds**: `ImageBuild` in profile; `build_image` in plan schema; `_build_image()` runs the classic builder on the proxied preparation network with the app's memory/CPU limits, non-secret build args, job-labelled image removed at stop; start falls back to image CMD/ENTRYPOINT + WorkingDir; `plan_proof` verifies the Dockerfile exists in the upload | `platform/profile.py`, `platform/environment.py`, `platform/plan_proof.py`, `platform/stages/plan/schema.py` |
| A4 | **Config-file overlays**: required settings read only from an uploaded JSON / properties / `.env` / flat YAML file are rendered into the container copy at runtime; snapshot untouched; overlaid files excluded from the integrity fingerprint. Replaces the former hard "unsupported configuration binding" rejection | new `platform/config_overlay.py`; `platform/stages/plan/validate.py`; `platform/environment.py` |
| A5 | **HTTP readiness probe** `{"probe":"http","port","path","status"}` executed from the proxy container via bash `/dev/tcp`; planner instructed to prefer it | `platform/profile.py`, `platform/environment.py`, `platform/stages/plan/{schema,commands,validate}.py` |
| A6 | Limits: execution groups 8→16, group members 16→32 (components/services already 32) | `platform/stages/plan/schema.py` |
| A7 | Removed `_check_start.py`, `_run_plan.py`; agent module headers consolidated into `platform/agent/_common.py` | repo root, `platform/agent/*` |

### 3.2 Mock external dependencies (Phase B)

| # | Change | Files |
| --- | --- | --- |
| B8 | **Mock policy** — every external dependency gets a mode in JSON 2 `setup.external_services`: `mock` (default), `record`, `real`. Policy flips `provisioning` to `mocked`/`external` and setting ownership to platform/team accordingly; original provisioning preserved so the choice is reversible without re-analysis. Applied at analysis, on project load, on input submit, and at planning. Findings view shows each decision. | new `platform/mock_policy.py`; `platform/controller.py`, `platform/project_inputs.py`, `platform/findings_view.py`, `platform/agent/tools.py` |
| B9/B10 | **WireMock engine** — response packs for Azure OpenAI, OpenAI, Anthropic, Azure AI Search, Key Vault, App Configuration, Microsoft Graph, Data Lake Gen2 (DFS), Content Safety, Document Intelligence, plus a generic JSON catch-all; pack chosen from the client library in source; planner may add bounded static `mock_routes`; platform injects one WireMock service per mocked dependency with dependency/platform bindings, limitations, HTTP readiness, and seeds mapping files before the container starts. **Verified against real WireMock in Docker.** | new `platform/mocks.py`; `platform/mock_policy.py`, `platform/stages/plan/{schema,validate}.py`, `platform/profile.py`, `platform/environment.py` |
| B12 | **Record & replay** — `record` mode: WireMock `--proxy-all` to the team's `upstream` via the egress proxy, `--record-mappings`; recordings exported to `reports/<session>/recordings/<service>/` and listed in the result; uploaded recordings replayed ahead of the pack via `mock_recordings` | `platform/mock_policy.py`, `platform/mocks.py`, `platform/environment.py`, `platform/sessions.py` |
| B13 | **Seed data** — `service_seeds` in the plan: uploaded `.sql` / Mongo `.json`/`.ndjson`/`.js` / `.redis` / `.cql` / `.cypher` / RabbitMQ definitions / ES `_bulk` fixtures loaded with the emulator's own client after readiness. **Verified live** (Redis fixture read back from the running emulator). | `platform/service_resources.py`, `platform/stages/plan/{schema,validate}.py`, `platform/profile.py`, `platform/environment.py` |
| B14 | **Multi-language detection** — `CLIENT_MARKERS` and `PACKAGE_TO_SERVICE` extended to .NET, Node, Java, Go; manifests parsed: `package.json`, `*.csproj`, `pom.xml`, `build.gradle`, `go.mod`, `pyproject.toml`; .NET `IConfiguration["..."]` / `GetConnectionString` reads become configuration facts | `platform/stages/services/match.py`, `platform/setting_facts.py` |

### 3.3 RCA tooling (Phase C)

| # | Change | Files |
| --- | --- | --- |
| C15 | Live log follow (cursor-based `docker logs --since`) | new `platform/live.py`; `platform/controller.py`, `platform/web.py`, `platform/web/portal.{html,js,css}` |
| C16 | Bounded, audited, non-interactive exec in any owned container (60 s, 256 KiB); appended to `rca-actions.jsonl` in the report | same |
| C17 | Mock request journal (`/__admin/requests`) read through the proxy container; credential headers stripped | same |
| C18 | Preset inspectors: SQL (Postgres/MySQL/MSSQL), `mongosh`, `redis-cli`, `rabbitmqctl`, ES/OpenSearch paths, CQL, Cypher | same |
| C19 | Incident inputs = seed fixtures (B13) + recordings (B12) attached to the upload | — |
| C20 | State snapshots (`pg_dumpall`, `mysqldump`, Mongo `insertMany` script, redis strings) into `reports/<session>/snapshots/` for later `service_seeds` | `platform/live.py` |
| C21 | **Failure → agent revision**: `POST /plan {revise_from_failure:true}` adds the retained failure detail + last log tails to planner setup concerns; planner must address them in `blocker_resolutions`; new plan needs fresh human approval | `platform/controller.py`, `platform/stages/plan/schema.py`, `platform/web/portal.{html,js}` |
| — | Live output redacted with the values injected into that environment (held in memory only for the session's lifetime) | `platform/controller.py` |
| — | Portal `projectBlockers()` added; Node tests (previously 10/17 failing, stale) now 17/17 | `platform/web/portal.js` |

### 3.4 Documentation

`README.md` (§1, §4, §8, new §9a, §10, new §10a, §13, §14, §15), `environment-setup-flow.md`, `PLAN.md` header updated to the delivered state.

### 3.5 Change inventory

- 34 tracked files modified (+1,591 / −515 lines), 2 deleted, 11 new files (5 modules ≈ 940 LOC, 6 test modules ≈ 570 LOC).
- Tests: **238 (29 failing) → 275 passing, 3 skipped** (Docker-gated). Node portal tests **7/17 → 17/17**.
- Real-Docker verification performed: WireMock packs served generated mappings; full `start-session` run with HTTP probes + seeded WireMock + config overlay reached `ready`; Redis fixture seeding read back inside the emulator; clean teardown (0 containers left).

---

## 4. Current state

### 4.1 Capability scorecard

| Capability | Before | Now |
| --- | --- | --- |
| Emulated infra (DB/cache/queue/storage) | ✅ | ✅ |
| External HTTP services | ❌ ask team for real creds | ✅ mock by default; record; real |
| Project Dockerfile | ❌ blocker | ✅ |
| File-based config | ❌ blocker | ✅ JSON / properties / .env / flat YAML (nested YAML: ❌) |
| Readiness | TCP/process | ✅ + HTTP |
| Seed data | ❌ | ✅ 11 emulator/format loaders |
| Non-Python stacks | 🟡 regex only | ✅ .NET / Node / Java / Go clients + manifests |
| Live logs / exec / inspectors / mock journal / snapshots | ❌ | ✅ |
| Failure → re-plan | ❌ | ✅ human-approved |
| `DefaultAzureCredential` identity shim | ❌ | ❌ (declined: needs metadata-IP exception) |
| Live-model validation | ❌ | ❌ **still the critical unknown** |
| Test health | 29 failing | all green |

### 4.2 Honest caveats

1. **Nothing model-facing has run against a real LLM.** All planner changes (new schema fields `build_image`, `mock_routes`, `service_seeds`, `mock_recordings`, HTTP probes, failure revision) are exercised only through fixtures. The first live run will almost certainly need prompt tuning.
2. Full Docker e2e was done via the CLI profile path, not the portal→agent→plan path (which requires the model).
3. Mock packs return canned placeholders; they prove the app's wiring and failure handling, not provider semantics. `record` exists for the latter.
4. Changes are **uncommitted** in the working copy.

---

## 5. TODO — to run it end to end

### 5.1 Must do (operator)

| # | Step | Command / detail |
| --- | --- | --- |
| 1 | Commit the work | `git add -A && git commit` (review `git diff` first) |
| 2 | Provide a model connection | Create `.env` at repo root with `SANDBOX_MODEL_ENDPOINT`, `SANDBOX_MODEL_NAME`, `SANDBOX_MODEL_API_KEY`, (`SANDBOX_MODEL_API_VERSION` for legacy Azure). Must support tool calling + strict structured outputs. **Never commit it.** |
| 3 | Build the proxy image | `py -3.11 -B -m platform build-platform-images` (already built on this machine) |
| 4 | Create a user | `py -3.11 -B -m platform create-user --name <name>` → copy the one-time token |
| 5 | Start the portal | `py -3.11 -B -m platform serve --memory-mb 12288 --cpus 6` → http://localhost:8088 |
| 6 | **First live-model run (A1)** | Upload a small known Python repo that calls Azure OpenAI + Redis. Expect: Redis emulated, Azure OpenAI listed under `setup.external_services` as `mock`, no team questions. Generate plan → approve → create → open Root-cause tools → check mock journal shows the chat call. |
| 7 | Second live run: Dockerfile + file config | A .NET or Node repo with its own Dockerfile and `appsettings.json`/`.env`. Expect `build_image` in the plan and `config_file_bindings` for file keys. |
| 8 | Third live run: record → replay | Switch the external to `record` with a real `upstream` + real key; use the app; stop; take `reports/<id>/recordings/*.json`; re-upload with the recordings and confirm they replay in `mock` mode. |
| 9 | Fourth live run: failure revision | Force an install failure (bad package pin in the repo), then use **Ask the agent to revise the plan from the failure log**; verify the resolution names the failed command. |
| 10 | Current Podman-gated tests | `$env:RUN_PODMAN_TESTS='1'; py -3.11 -B -m unittest discover -v` |

### 5.2 Likely follow-ups after the live runs

- Prompt tuning in `platform/stages/plan/schema.py` (`PLANNING_INSTRUCTIONS`) and `platform/agent/instructions.py` for the new fields, driven by what the model actually emits.
- Pack coverage: add packs for whatever external APIs the real SWAT repos call that currently fall to the generic catch-all.
- Nested YAML overlays (decide on a YAML parser dependency).
- Identity shim for `DefaultAzureCredential`-only apps (requires a reviewed exception to the proxy's metadata deny rule — explicitly declined in this pass).
- Phase D if the tool leaves individual laptops: SSO, quotas, audit log, managed vault.

### 5.3 Known environment notes

- Machine has Python 3.11 only; code now supports 3.11+. README examples use `py -3.13` — substitute `py -3.11`.
- Docker Engine 29 (Linux) confirmed; BuildKit's default builder cannot join a custom network, hence the classic builder for project Dockerfiles.
- Keep `--state-root` off OneDrive.

---

## 6. Where this lands

Before: a safe, evidence-driven *environment-preparation assistant* that still needed real cloud credentials for anything it could not emulate, supported Python-centric repos without their own Dockerfile, and left investigation to the `docker` CLI.

Now: a self-contained incident-reproduction sandbox — any mainstream-stack repo, its own Dockerfile, file or env config, infrastructure emulated and seeded with incident data, external APIs mocked/recorded/real per choice, with live logs, exec, emulator queries, the exact calls sent to externals, state snapshots, and an agent-assisted re-plan on failure — all behind the same approval gating, secret handling, and network isolation that already existed.

The single gating item to call it operational is the live-model run (§5.1 step 6 onward).

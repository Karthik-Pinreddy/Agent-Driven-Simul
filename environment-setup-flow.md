# Environment setup flow

This file explains the path the portal runs today. It is not a second specification. [problem-statement.md](problem-statement.md) and [target-architecture.md](target-architecture.md) are working drafts and are not approved. If they disagree with this file, follow this file and the current code.

A prepared environment means the approved setup steps finished. It does not mean the uploaded application was tested or that every external service accepted the supplied values.

## What you do

Start the portal from `agentic-simulation`, then open http://localhost:8088.

```powershell
py -3.13 -B -m platform serve --memory-mb 12288 --cpus 6
```

1. Sign in with a portal token created by `py -3.13 -B -m platform create-user --name <name>`.
2. Add one or more ZIP files, repository links, or both. Click **Analyze sources**. This imports the selection and starts the model. Loading `.env` does not start analysis.
3. Read **JSON 1**. It is read-only. It shows components, entrypoints, dependencies, evidence, and which settings the platform or the team owns.
4. Fill **JSON 2** only where a value is `null`, then click **Submit inputs**. Do not rename keys. `null` means unanswered. `{"$secret":"configured"}` means a saved secret should be kept. Runtime versions that the source does not state are under `setup.runtime_versions`. They are not application environment variables. Each external HTTP service the sandbox cannot emulate is listed under `setup.external_services` with a mode: `mock` (default, WireMock stand-in, nothing to fill), `record` (WireMock forwards to the `upstream` URL you enter and saves the exchange; fill the real credentials), or `real` (fill the real endpoint and credentials). Changing a mode re-shapes the question list; submit again to fill any new fields.
5. Click **Generate setup plan**. If the findings are blocked, that button is **Resolve simulator setup**. Resolution rereads only the unresolved parts and keeps compatible saved answers. New required answers pause planning.
6. Read the summary, commands, services, and limitations. Tick **I approve the generated setup and its limitations**.
7. Click **Create environment**. The platform builds only that approved plan. It does not invent a start command, package list, or service.
8. Open the application from its separate address. Use it manually. Open **Root-cause tools** on the session card for live logs, a bounded command runner, emulator queries, the mock request journal, and state snapshots. Record what you observed. Click **Stop environment** when finished.

If creation fails, the log stays with the session. Review it, then either use **Ask the agent to revise the plan from the failure log** (the agent must address the retained log; you approve the new plan before anything runs), or use **Resolve simulator setup** / **Generate setup plan** again.

**New environment** clears the intake view. It does not stop an environment that is already running. There is no saved-project picker. A `?project=` URL reopens that owned setup after refresh.

## Current path

```mermaid
flowchart TD
    R["1. Fresh ZIP files or repository links<br/>Repeatable side-by-side inputs"] --> A["2. Agent analyzes the code<br/>Components, dependencies and connections"]

    A --> V["Local cached verification<br/>Existing files, imports and configuration coverage"]
    V -->|Omissions or contradictions| A
    V -->|Verified| C["3. Show findings and required input names<br/>JSON 1 and JSON 2<br/>No full setup plan yet"]
    C -->|Unknown dependency or unsupported binding| B["Targeted reassessment<br/>Only unresolved components<br/>Read relevant source and compatibility documentation"]
    B --> C
    C -->|Required team values and unknown versions| U["4. Team fills JSON 2<br/>Application settings and separate runtime answers"]
    U --> S["Store secrets securely"]
    S --> P["5. Generate setup plan when versions are resolved<br/>No application values or secrets sent to model"]
    C -->|No required inputs| P

    P --> G["6. Validate inputs and setup safety<br/>Obtain required approval"]
    G -->|Approved| E["7. Platform provisions<br/>the approved environment"]
    S -->|Inject secrets where needed| E

    E -->|Setup steps finished| H["8. Open the environment<br/>Address, configuration, and logs"]
    E -->|Setup failed| F["Failure log is retained<br/>No new command is invented"]
    H -->|User selects Stop environment| X["Stop and remove temporary containers"]
```

JSON 2 is not every setting in the upload. It asks for an exact name the program reads from the environment or a secret map when the sandbox cannot simulate that service, and for a runtime version the source does not state. A JSON field, a commented-out read, a test-only name, an indirect `os.getenv(variable)`, a usable source default, and a simulated service address are not questions. An empty string is not a usable default. A process that stays up does not make an external input optional.

Keys keep the spelling and case from the code, scoped by repository and component. Saved secrets are encrypted. The portal shows a marker, not the value. The model receives names and availability, not submitted secrets. Saving answers does not clear a blocker or approve a plan. Changing a runtime answer invalidates the cached plan and its approval. The planner must use the recorded or supplied version. It must not try another version.

Initial analysis records executable runtime versions from source, or asks the team for them in JSON 2 `setup.runtime_versions`. The planner must not guess or try alternatives. It uses validated recorded/team-specified versions to choose matching images and perform local preparation. Runtime answers are setup metadata, not application environment variables; changing an answer invalidates cached setup and approval. **Resolve simulator setup** can reassess unresolved source decisions while retaining compatible saved values and version answers. Newly required answers pause planning. The generated plan remains internal, not a third mandatory JSON editor. See [PLAN.md](PLAN.md#5-the-two-json-views) for the input contract.

Operator model configuration lives in the ignored local configuration file, not in the intake UI. New environment creation starts from fresh imports, not saved snapshots. Healthy environments have no automatic expiry and remain active independently of browser tabs and new imports; the host and Docker supervisor must remain running.

## Responsibilities

| Part | Responsibility |
| --- | --- |
| Agent | Understand the related repositories, produce the extracted findings JSON, identify the required code variables for the editable JSON, and generate or adapt setup files. |
| Team | Fill required application values using their original names, and supply unknown runtime versions in the separate setup section of JSON 2. |
| Platform | Validate the input JSON against its analysis version and scoped variable requirements, store secrets outside model context, and execute the approved setup with permissions, isolation, limits, logging, manual stop, and cleanup. |
| User | Use the prepared environment and perform application testing manually. |

## Scope Boundaries

- The project determines the setup, not a fixed list of runtime or service recipes.
- Existing setup files from the supplied repositories can be reused or adapted by the agent.
- No predefined resource-group or resource inventory is required. Ask for resource details only when the project needs them.
- The team supplies external test resources and credentials; client credentials are not automatically reused.
- The two JSON views are project-specific. Do not invent generic credential field names or merge identical variable names from different components.
- Secret values stay out of model prompts, generated images, and reports.
- Unsupported requirements and failed setup steps remain visible blockers, not silent substitutions.
- Application workflows, tests, test verdicts, and application fixes are outside this flow.
- A prepared environment means the approved setup steps finished. It does not mean the application was verified.
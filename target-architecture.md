# Target architecture and folder structure

Working draft. This file was written while the simulator was being designed. It is not an approved specification, and it is not the current layout. No modules have been moved to the proposed tree below. The running behavior is in [README.md](README.md) and [environment-setup-flow.md](environment-setup-flow.md).

The intended shape is: the agent analyzes one or more ZIP files or repositories, decides which services can be simulated, fills JSON 2 with only the missing inputs, and writes the setup plan. After a person approves the summary, the platform builds that plan. The platform must not invent a start command, a package list, or a service. This draft also said that a creation failure should go back to the agent. That revision loop is not in the current portal. A failure is recorded with its log.

## Architecture

```mermaid
flowchart TD
    upload[User uploads one or more ZIP files or repositories]
    analysis[1 Project analysis]
    services[2 Service and runtime identification]
    inputs[3 Configuration and input collection]
    plan[4 Setup plan generation]
    summary[Show the summary of what will be created]
    approve[User reviews and approves]
    create[5 Environment creation]
    ready[Sandbox environment ready]
    stopped[Failure log is retained]

    upload --> analysis
    analysis --> services
    services --> inputs
    inputs -->|JSON 2 submitted| plan
    plan --> summary
    summary --> approve
    approve --> create
    create -->|approved plan is running| ready
    create -->|creation fails| stopped
```

JSON 1 is the read-only analysis from stages 1 and 2. JSON 2 is the editable input list from stage 3. Automatic revision after a creation failure is not in the current portal.

```mermaid
flowchart LR
    subgraph agentWork [Agent decides]
        a1[Project structure, execution flow, and links between uploads]
        a2[Services to simulate, services that need external inputs, runtime versions]
        a4[Setup plan: services, runtimes, connections, resources]
        a5[Intended only: revise the plan from the failure log]
    end

    subgraph platformWork [Platform supports and builds]
        facts[Verified facts from the uploaded files]
        json1[JSON 1]
        json2[JSON 2]
        check[Check the plan against the facts]
        build[Build the approved plan in Podman]
    end

    facts --> a1
    a1 --> json1
    facts --> a2
    a2 --> json1
    a2 --> json2
    json2 --> a4
    facts --> a4
    a4 --> check
    check --> build
    build -.-> a5
    a5 -.-> check
```

| Stage | Agent | Platform | Stored result |
|---|---|---|---|
| 1. Project analysis | Structure, execution flow, and how uploads depend on each other | Supplies file facts and records the decision | JSON 1 |
| 2. Service and runtime identification | Which services the project needs, which the sandbox can simulate, which need an external value, and which runtime versions are still unknown | Matches a client library to the emulator register | JSON 1, and the questions that become JSON 2 |
| 3. Configuration and input collection | Names every input it cannot determine | Saves the user's answers. Does not ask for a default, a function parameter, or a simulated service | JSON 2 |
| 4. Setup plan generation | Services to create, runtimes, dependencies, connections, and resources | Rejects a plan that contradicts the files. Does not rewrite it. Displays the summary | Approved plan |
| 5. Environment creation | Intended: revise the plan only when creation fails. Not built: the agent is not given the failure log automatically. | Builds the approved plan. Records the log on failure. | Running environment, or the failure log |

## Current code

The controller still runs the sequence. The files have not been split into the proposed tree.

```text
platform/
  controller.py          project sequence: import, analysis, inputs, plan, create, stop
  cli.py                 operator commands
  web.py, web/           portal and application gateway
  agent/                 model loop, tools, settings, and instructions
  setup_agent.py         analysis and planning entry
  stages/analysis/       analysis instructions
  stages/plan/           plan schema, checks, bindings, and commands
  stages/services/       service matching used by planning
  facts/                 language, program, and pack facts
  setting_facts.py       environment and secret-map reads
  source_evidence.py     finding checks against the uploaded files
  project_inputs.py      JSON 2 question rules and saved answers
  emulators.py           closed emulator register
  environment.py         Podman execution
  egress.py              proxy image and destination policy
  sessions.py            session state, stop, recovery, and reports
  auth.py, storage.py    login tokens and local state
```

## Proposed folder structure

The tree below is a sketch only. Most of these paths do not exist. Do not treat a missing file in this sketch as a missing feature in the running code.

```text
platform/
  controller.py                         runs the five stages in order and stores each result
  agent/
    loop.py                             the model loop used by analysis, the plan, and a failed creation
    tools.py                            list, search, and read the uploaded files
    corrections.py                      the fact, the file, the line, and the decision to change
  stages/
    analysis/
      instructions.py                   stage 1 only: structure, flow, and links between uploads
      findings.py                       JSON 1 contract
    services/
      instructions.py                   stage 2 only: simulate, ask the user, or record the runtime
      register.py                       emulator images, ports, and client libraries the sandbox can run
      match.py                          match a client import to one register entry
    inputs/
      questions.py                      JSON 2: values the agent could not determine
      answers.py                        save the submitted configuration
    plan/
      instructions.py                   stage 4 only: services, runtimes, connections, resources
      summary.py                        what will be created, shown before approval
      check.py                          reject a plan that the files do not support; do not edit it
    environment/
      create.py                         stage 5: build the approved plan
      report.py                         exit code and log when creation fails
  facts/
    pack.py                             reads, defaults, parameters, imports, and manifests from the files
    languages.py                        runtime versions present in the upload
    programs.py                         files that listen and files that exit
  runtime/
    environment.py                      containers, cleanup, and resource limits
    network.py                          service-to-service network and published ports
    sessions.py                         approval, stop, and lifetime
  portal/
    web.py                              upload, JSON 1, JSON 2, plan summary, and create
```

An error is shown once, in the status banner, as a short stage message: analyzing the project, generating the setup plan, or creating the environment. The banner does not include model request counts, token counts, or the raw validation log.

| Current file | Moves toward |
|---|---|
| `platform/sources.py` | upload handling used by `controller.py` |
| `platform/setting_facts.py`, `platform/source_evidence.py`, `platform/source_versions.py` | `facts/` |
| `platform/setup_agent.py` | `agent/` plus each stage's `instructions.py` |
| `platform/project_inputs.py` | `stages/inputs/` and `stages/analysis/findings.py` |
| `platform/emulators.py` | `stages/services/register.py` and `match.py` |
| `platform/project_plan.py` check | `stages/plan/check.py` and `summary.py` |
| `platform/project_plan.py` rewrites of start, install, and ports | removed once `check.py` is the live check |
| `platform/environment.py`, `platform/egress.py`, `platform/sessions.py` | `stages/environment/` and `runtime/` |
| `platform/controller.py` | stays the sequence across the five stages |
| `platform/web.py` | `portal/web.py` |

Each new module should stay near 400 lines. This layout is the target. The first code change is the fact pack the agent reads during analysis, not a move of the current files.

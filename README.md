# Project Sandbox

This document explains what the running simulator does, how to start it, and how one uploaded project moves from source to a prepared Podman environment.

[problem-statement.md](problem-statement.md) and [target-architecture.md](target-architecture.md) are working drafts. They were written while the simulator was being designed. They are not an approved specification. Where they differ from this guide, follow this guide and the current code.

[environment-setup-flow.md](environment-setup-flow.md) explains the current portal path in order. [PLAN.md](PLAN.md) records implementation notes and remaining work.

The product is generic. It is not a special setup for one uploaded application. An uploaded project is evidence. The platform must not invent a start command, a package list, a service, a runtime version, or a cloud identity that the source and the team did not supply.

## 1. What this system is

Project Sandbox prepares a temporary Linux Podman environment so a person can use, test, and root-cause an uploaded application offline.

An operator starts a local portal. A signed-in user imports one or more ZIP files and/or read-only Git links. A setup agent reads that source and writes findings. Services the sandbox can emulate (databases, caches, queues, storage) run as local containers. External HTTP services the sandbox cannot emulate are **mocked by default** with WireMock stand-ins; the team can switch any of them to **record** (forward to the real service and capture the exchange) or **real** (supply the real endpoint and credentials). The team fills only the values the sandbox cannot supply. The agent then writes a setup plan. After a person approves that plan, the platform provisions it. The person opens the running application, uses the root-cause tools (live logs, commands, emulator queries, mock request journal, state snapshots), records observations, and stops the environment.

Setup completion means the approved provisioning steps succeeded. It does not mean the application is correct, production-equivalent, or fully exercised.

The system does not:

- Run application workflows, automated tests, or automatic code fixes.
- Treat a process that stays up as proof that an external service worked.
- Present a mock as the real service. Every mocked dependency is listed as a limitation on the plan.
- Reuse credentials found in the uploaded source.
- Create cloud resources, tenants, client IDs, or tokens.
- Guess a runtime version when the source does not state one.
- Build a Dockerfile that is not in the upload. Builds use only the project's own Dockerfile, inside the proxied preparation network.

## 2. Roles

| Role | Responsibility |
| --- | --- |
| Operator | Installs Python and Podman, configures the model connection, creates portal users, and starts the controller. |
| Setup agent | Reads source, produces JSON 1, names the JSON 2 questions, and generates the setup plan. It does not receive saved secret values. |
| Team | Supplies external service values and any runtime version the source does not establish. Names must match the code. |
| Platform | Validates findings and plans, encrypts inputs, assigns emulators, provisions Podman, isolates networking, and retains logs. |
| Tester | Uses the prepared environment and records what was observed. |

## 3. End-to-end flow

```mermaid
flowchart TD
    A["Operator starts the portal"] --> B["User signs in"]
    B --> C["Import ZIP files and/or repository links"]
    C --> D["Analyze sources"]
    D --> E["JSON 1: read-only findings"]
    D --> F["JSON 2: external-service modes (mock / record / real), team values, unknown runtime versions"]
    F --> G["Submit inputs"]
    E --> H{"Blocked or unresolved service?"}
    H -->|Yes| I["Resolve simulator setup"]
    H -->|No| J["Generate setup plan"]
    G --> J
    I --> J
    J --> K["Review summary and limitations"]
    K --> L["Approve and create environment"]
    L --> M["Human uses the application, root-cause tools, and records evidence"]
    L -->|Provisioning fails| N["Failure and logs are retained. Optional: agent revises the plan; human approves again."]
    M --> O["Stop environment"]
```

The portal does not wait for a full execution plan before showing findings. JSON 1 and JSON 2 appear after analysis. Planning starts only after required values are present.
The planner no longer enforces fixed item-count caps for generated bindings, local secrets, and related plan collections; plan size is now constrained by host resources and execution limits rather than schema count thresholds.

## 4. Prerequisites

Run the controller on the host. Application containers run on a Linux Podman engine; Docker is not required.

- Python 3.11 or newer. On a Windows machine with several installations use the launcher, for example `py -3.13` or `py -3.11`. Bare `python` may select an older installation. The commands below use `py -3.13`; substitute your interpreter.
- The pinned controller dependencies in [requirements.txt](requirements.txt).
- Podman 5 or newer with a running Linux engine. `podman version` must show a Linux server, not only a client. Use a local engine or the default local Podman machine; remote connections are not supported.
- Git, for repository intake.
- A local state directory that is not synchronized. Do not put the SQLite database under OneDrive or a network share.
- An approved model connection that supports tool calling and strict structured output. There is no model-free analysis fallback.

On Windows, initialize a Podman machine if needed (`podman machine init`), then start it with `podman machine start`. Verify it with `podman machine list` and `podman info`. This repository does not install WSL, enable Windows features, or restart the machine. Podman Compose is not required. Configure Podman's short-name registry resolution for unqualified image names, or use fully qualified image references. The Linux service examples run Podman as the `sandbox` user; install and configure rootless Podman, subordinate UID/GID mappings, and user networking for that account. The services need user-namespace helpers and do not set `NoNewPrivileges`.

Supported workloads are Linux-compatible HTTP applications, APIs, and background workers whose images and commands are compatible with the runner. Windows desktop applications, real hardware, native client protocols, and arbitrary cloud infrastructure are not reproduced.

## 5. First-time setup

Run these commands from the repository root, `agentic-simulation`.

```powershell
py -3.13 -m pip install -r requirements.txt
py -3.13 -B -m platform build-platform-images
py -3.13 -B -m platform create-user --name alice
```

`create-user` prints a random login token once. Share it through a secure channel. Only a hash is stored. Do not put the token in chat, email, or source control.

Create or update the ignored root `.env` file before analysis. Process environment variables override the file. Do not commit this file. Do not paste its values into chat.

```text
SANDBOX_MODEL_ENDPOINT=
SANDBOX_MODEL_NAME=
SANDBOX_MODEL_API_KEY=
SANDBOX_MODEL_API_VERSION=
```

| Variable | Meaning |
| --- | --- |
| `SANDBOX_MODEL_ENDPOINT` | Approved HTTPS model API base URL. Azure OpenAI or OpenAI-compatible chat base URL, or an Anthropic Messages endpoint (`https://<resource>.services.ai.azure.com/anthropic` for a Claude deployment in Microsoft Foundry, or `https://api.anthropic.com`). A pasted `.../anthropic/v1/messages` URL is normalised. Not a project-management URL and not a full chat-completions request URL. |
| `SANDBOX_MODEL_NAME` | Existing deployment or model name. It must support tool calling; OpenAI-family models also need strict structured outputs. |
| `SANDBOX_MODEL_API_KEY` | Operator credential. Enter it only in the ignored file or the controller process environment. |
| `SANDBOX_MODEL_API_VERSION` | Required for a legacy versioned Azure OpenAI endpoint. Leave empty for an OpenAI-compatible `/v1` endpoint, an Azure `/openai/v1` endpoint, or an Anthropic endpoint. |
| `SANDBOX_MODEL_PROVIDER` | Optional override: `anthropic`, `azure_openai`, `openai_compatible`, or `openai_responses`. Normally detected from the endpoint. Use `openai_responses` for deployments requiring the Responses API for function tools; use an OpenAI v1 base URL. |

Claude deployments reached through Foundry may reject forced tool choice; the platform detects that once per pass and steers the model through instructions instead. Analysis still requires the model to answer with tool calls.

This model connection belongs to the operator. It is not an application setting and it is not injected into the uploaded project.

Optional operator budgets, also read from `.env` or the process environment:

| Variable | Default | Meaning |
| --- | --- | --- |
| `SANDBOX_MODEL_TOKEN_LIMIT` | `0` | No application cumulative-token cap. A positive value limits reported tokens for one pass. |
| `SANDBOX_MODEL_MAX_OUTPUT_TOKENS` | `0` | No explicit output-token limit is sent. The provider limit still applies. |
| `SANDBOX_MODEL_MAX_CALLS` | `96` | Maximum logical model requests per pass. HTTP 429 retries do not advance this counter. |
| `SANDBOX_MODEL_TIMEOUT` | `1800` | Seconds allowed for source analysis and reassessment. Setup-plan generation has no overall time limit. One model request waits at most 300 seconds, or less if the analysis deadline is closer. |
| `SANDBOX_MODEL_CONTEXT_BYTES` | `0` | No application conversation-byte cap. Bytes are not tokens. |
| `SANDBOX_MODEL_CHECKPOINT_BYTES` | `48000` | Raw source bytes the model may hold before it must compact them into a `save_setup_progress` checkpoint or finish. Values below 48000 are raised to it. Large-context models (Claude, GPT-4.1 class) analyse real repositories in far fewer calls with `200000`; a small threshold makes them re-read the same files after every compaction. |
| `SANDBOX_MODEL_MAX_INVALID_RESULTS` | `0` | No fixed cutoff for rejected final submissions. Validation is always enforced. |
| `SANDBOX_DOCUMENTATION_HOSTS` | built-in public hosts | Optional comma-separated host allowlist for compatibility documents. An empty value disables lookup. |
| `SANDBOX_GIT_TOKEN` | unset | Optional read-only token for private Git intake. Never commit it. |

A zero budget does not mean unlimited provider capacity. Deployment throughput, context limits, source limits, cancellation, and the pass bounds still apply.

If a pass still hits the provider output/context limit, the controller now retries automatically with a focused subset of setup-critical files. The saved findings include a limitation noting that focused fallback was used.

## 6. Start, restart, and stop the portal

Start from `agentic-simulation`:

```powershell
py -3.13 -B -m platform serve --memory-mb 12288 --cpus 6
```

Wait until the log says:

```text
Portal ready: http://localhost:8088
```

Open that address and sign in with the issued token.

| Port | Purpose |
| --- | --- |
| `8088` | Portal. Sign-in, intake, JSON 1, JSON 2, plan approval, and session list. |
| `8089` | Application gateway. Each running application uses a separate origin such as `SESSION_ID-0.sandbox.localhost:8089`. |

`--memory-mb` and `--cpus` are the host reservation available to environments, not a guarantee that every plan will fit. The defaults are 4096 MiB and 4 CPUs. The command above matches the larger local reservation used for recent runs. Lower it if the host cannot spare that capacity.

To run a second controller beside an existing one:

```powershell
py -3.13 -B -m platform serve --port 8092 --gateway-port 8093 --apps-port 8093
```

Use `http://localhost:8092/` for that instance. Do not point an old browser session at a new controller.

Stopping the controller also requests a stop for environments it is supervising. Finish or accept that stop before restarting after a code change. A refresh does not load new Python code. The portal process must be restarted.

Default state location:

- Windows: `%LOCALAPPDATA%\SandboxRunner`
- Linux: `$XDG_STATE_HOME/sandbox-runner` or `~/.local/state/sandbox-runner`

Override it on every command with the same `--state-root`. The directory contains `state.sqlite3`, imported sources, encrypted inputs, and `reports`.

## 7. Run one environment in the portal

1. Sign in.
2. In **ZIP files**, choose the first archive and use **+ Add ZIP file** for related archives. In **Repositories**, paste an HTTPS link and use **+ Add repository** for more links. Either or both source types may be used. Five or six uploads is an estimate, not a cap.
3. Click **Analyze sources**. This imports the current selection and starts model analysis. Analysis does not start merely because `.env` was loaded.
4. Read **JSON 1**. It is read-only. It shows components, entrypoints, dependencies, evidence, and which settings the platform or the team owns.
5. Fill **JSON 2** and click **Submit inputs**. Replace each required `null` with the real value. Leave `{"$secret":"configured"}` unchanged when retaining a previously saved secret. Do not rename keys.
6. Click **Generate setup plan**. If findings are blocked, the same button becomes **Resolve simulator setup**. Resolution reassesses unresolved source decisions and keeps compatible saved answers. New required answers pause planning.
7. Read the summary, commands, services, and limitations. Tick **I approve the generated setup and its limitations**.
8. Click **Create environment**. Wait until the environment is prepared. Open the application from its separate authenticated origin.
9. Use the application manually. Record steps, expected result, actual result, and an outcome of observation, passed, failed, or blocked. Attach a file only when useful.
10. Click **Stop environment** when finished. Download or inspect the retained report. **New environment** clears the current intake view. It does not stop an environment that is already running.

There is no saved-project picker. A `?project=PROJECT_ID` URL reopens that owned setup after refresh, subject to normal sign-in and ownership checks. A new environment requires a fresh import.

## 8. JSON 1 and JSON 2

JSON 1 is the analysis. JSON 2 is the question list. They are project-specific. Do not add a fixed set of endpoint or key fields.

JSON 2 asks for three kinds of information:

- A service the sandbox cannot simulate **and the team chose to use for real**, using the exact name the program reads from the environment or from a secret map.
- A runtime version that is not explicitly established in the source. Those answers go in `setup.runtime_versions`. They are setup metadata. They are not injected as application environment variables.
- The mode for each external service, in `setup.external_services`: `mock` (default), `record`, or `real`. See section 9a.

A value is a question only when all of these are true:

- The running program reads that exact name. A dictionary key passed indirectly, a commented-out read, a test file, or a JSON field such as `data.get("base_url")` is not a question.
- The source does not already provide a usable value. An empty string is not a usable default.
- The sandbox does not own the value. Redis, Cosmos DB, and the other registered emulators stay platform-owned, and so do the endpoint and key of a **mocked** external service. The team is not asked for their local addresses or generated keys.
- The setting is required. A process that remains running does not make an external input optional.

`null` in JSON 2 means unanswered. It is not a known URL or key. Required empty values are rejected. Supplied credentials are marked `supplied_unverified`. Accepting the format does not prove the external service accepted the credential.

Example shape. Identifiers and names always come from the current analysis:

```json
{
  "analysis_id": "<current-analysis-id>",
  "components": [
    {
      "repository_id": "<repository-id>",
      "component_id": "<component-id>",
      "values": {
        "SERVICE_ENDPOINT": null,
        "SERVICE_API_KEY": null
      }
    }
  ],
  "setup": {
    "runtime_versions": [
      {
        "repository_id": "<repository-id>",
        "component_id": "<component-id>",
        "versions": {
          "python": null
        }
      }
    ],
    "external_services": [
      {
        "repository_id": "<repository-id>",
        "component_id": "<component-id>",
        "dependency": "Azure OpenAI",
        "mode": "mock"
      }
    ]
  }
}
```

If the source already states Python 3.11, the platform keeps 3.11 and does not ask. If it does not state a version, the team must supply one. The planner must not try a nearby version.

Switching an external service from `mock` to `real` adds its settings to `components[].values` on the next load; fill them and submit again. Switching to `record` requires an `upstream` URL in the same entry (the real service WireMock forwards to) plus the real credential settings. Changing a mode invalidates the cached plan and its approval.

## 9. Services the sandbox can simulate

An emulator is attached only when source evidence shows that the program uses that client. Sharing a file, or a name appearing in a test, is not enough. The register is closed. A service that is not listed here is external unless the findings explicitly assess another compatible local substitute.

| ID | Service | Image | Port | Boundary |
| --- | --- | --- | --- | --- |
| `redis` | Redis | `redis:7.4.2-alpine` | 6379 | Redis protocol only. |
| `valkey` | Valkey | `valkey/valkey:8.0.1` | 6379 | Valkey protocol only. |
| `memcached` | Memcached | `memcached:1.6-alpine` | 11211 | Memcached protocol only. |
| `postgres` | PostgreSQL | `postgres:16.6-alpine` | 5432 | PostgreSQL only. |
| `mysql` | MySQL and MariaDB | `mysql:8.4.4` | 3306 | MySQL protocol only. |
| `mssql` | SQL Server | `mcr.microsoft.com/mssql/server:2022-CU14-ubuntu-22.04` | 1433 | SQL Server 2022 Linux. |
| `mongo` | MongoDB | `mongo:7.0.14` | 27017 | MongoDB protocol only. |
| `cosmos` | Cosmos DB | `mcr.microsoft.com/cosmosdb/linux/azure-cosmos-emulator:vnext-preview` | 8081 | Emulator only. |
| `blob` | Blob storage | Azurite | 10000 | Blob operations only. |
| `queue` | Azure Storage Queue | Azurite | 10001 | Queue operations only. |
| `table` | Azure Storage Table | Azurite | 10002 | Table operations only. |
| `s3` | S3-compatible storage | MinIO | 9000 | S3 API only. Not Azure Blob. |
| `servicebus` | Azure Service Bus | Service Bus emulator plus SQL Server | 5672 | Emulator only. |
| `eventhubs` | Azure Event Hubs | Event Hubs emulator plus Azurite | 5672 | Emulator only. |
| `rabbitmq` | RabbitMQ | `rabbitmq:3.13-management-alpine` | 5672 | AMQP only. |
| `kafka` | Kafka | `apache/kafka:3.8.0` | 9092 | Kafka protocol only. |
| `nats` | NATS | `nats:2.10.22` | 4222 | NATS protocol only. |
| `mqtt` | MQTT | `eclipse-mosquitto:2.0.21` | 1883 | Local broker only. |
| `activemq` | ActiveMQ | `apache/activemq-classic:5.18.6` | 61616 | OpenWire only. |
| `elasticsearch` | Elasticsearch | `elasticsearch:8.15.3` | 9200 | Elasticsearch API only. Not Azure AI Search. |
| `opensearch` | OpenSearch | `opensearchproject/opensearch:2.17.1` | 9200 | OpenSearch API only. |
| `solr` | Solr | `solr:9.7.0` | 8983 | Solr only. |
| `qdrant` | Qdrant | `qdrant/qdrant:v1.12.1` | 6333 | Qdrant only. |
| `milvus` | Milvus | `milvusdb/milvus:v2.4.13` | 19530 | Standalone only. |
| `dynamodb` | DynamoDB Local | `amazon/dynamodb-local:2.5.2` | 8000 | DynamoDB Local only. |
| `localstack` | LocalStack | `localstack/localstack:3.8.0` | 4566 | LocalStack AWS APIs only. |
| `couchdb` | CouchDB | `couchdb:3.4.2` | 5984 | CouchDB only. |
| `neo4j` | Neo4j | `neo4j:5.26.0` | 7687 | Bolt only. |
| `cassandra` | Cassandra | `cassandra:5.0.2` | 9042 | Single node only. |
| `firebase` | Firebase emulators | `andreysenov/firebase-tools:13.15.1` | 4000 | Emulator suite only. |
| `keycloak` | Keycloak | `quay.io/keycloak/keycloak:26.0.5` | 8080 | Local Keycloak with its database. |
| `smtp` | Mail catcher | `axllent/mailpit:v1.21` | 1025 | Local SMTP only. Mail is not delivered externally. |
| `wiremock` | WireMock | `wiremock/wiremock:3.9.1` | 8080 | HTTP stub only. |
| `mockserver` | MockServer | `mockserver/mockserver:5.15.0` | 1080 | HTTP stub only. |

Azure Data Lake, Azure AI Search, Azure OpenAI, and other external HTTP APIs are not in this register; they are handled by the mock policy below. `DefaultAzureCredential` is not simulated. The container has no managed identity, Azure CLI login, or interactive browser login. The platform must not invent a tenant, client ID, or token. An application that can only authenticate through `DefaultAzureCredential` needs a key-based path, or the `real` mode with a credential the code reads from a setting.

The platform owns emulator endpoints and generated local credentials. A team question for a simulated service is a defect in the question list, not a request the team should answer.

## 9a. External HTTP services: mock, record, or real

Every external dependency the register cannot emulate gets a mode in JSON 2 `setup.external_services`:

| Mode | What runs | What the team supplies | Use it for |
| --- | --- | --- | --- |
| `mock` (default) | A WireMock container per dependency, seeded with a response pack and any planner routes. The endpoint setting points at it; the key setting is a generated placeholder. | Nothing. | Offline reproduction; isolating the application from the provider. |
| `record` | The same WireMock container forwarding every call to the real service through the egress proxy and saving each exchange as a mapping. | The real `upstream` URL and the real credential settings. | Capturing real provider behaviour once, then replaying it. |
| `real` | No container. The application calls the provider directly through the egress proxy. | Endpoint, key, API version, deployment, as the code reads them. | When the incident depends on live provider behaviour. |

Built-in response packs: Azure OpenAI, OpenAI, Anthropic, Azure AI Search, Azure Key Vault, Azure App Configuration, Microsoft Graph, Azure Data Lake Storage Gen2 (DFS), Azure AI Content Safety, Azure AI Document Intelligence, and a generic JSON catch-all. The pack is chosen from the client library the component imports. For an API no pack knows, the planner adds `mock_routes` with the paths the source calls and the JSON shapes it parses; the catch-all answers anything else so an unexpected call shows up in the request journal instead of hanging.

Recordings from a `record` session are exported to the session report under `recordings/<service>/`. Attach those JSON files to a later upload and the planner lists them in `mock_recordings`; they are replayed ahead of the pack. Every mocked or recorded dependency appears in the plan's limitations. A mock returns canned data; it does not reproduce the provider's behaviour, data, or authentication.

## 10. What happens during creation

After approval, the runner:

1. Checks Podman and creates an internal `manual` network plus an `egress` network.
2. Starts the platform proxy. It allows public HTTP on port 80 and HTTPS CONNECT on port 443. It denies private, loopback, link-local, and metadata destinations, including `169.254.169.254`.
3. Builds any application whose plan names the upload's own Dockerfile (`build_image`). The Podman build runs on the proxied preparation network, with the application's memory and CPU limits, non-secret build args only, and a job-labelled image that is removed at stop.
4. Starts each approved emulator and mock, waits for its readiness probe, creates the named resources the source uses, and loads any `service_seeds` fixtures from the upload (SQL dumps, Mongo JSON, redis command files, and so on) with the emulator's own client.
5. Copies the imported source into the application container. Host source directories are not mounted.
6. Runs the approved install commands. Install-time internet uses the same protected proxy. Runtime secrets are not injected during installation.
7. Writes configuration overlays: a required setting that the program reads only from an uploaded JSON, properties, `.env`, or flat YAML file is rendered into the container's copy of that file. The uploaded snapshot is unchanged and the overlaid file is excluded from the integrity check.
8. Starts the application with `sleep infinity`, then executes the approved start command, or the Dockerfile's own command when the plan omits `start`. The platform does not invent that command.
9. Marks the environment prepared when the planned probes pass. A probe is `http` (a GET to a declared path with expected status codes), `tcp`, or `process`.

Container names start with `sandbox-runner-` and carry `sandbox-runner=1` and `sandbox-job=<session id>`.

Readiness is an HTTP, TCP, or process probe. It is not a business-workflow test. A learner that starts and then skips a cycle because an external call failed can still be marked prepared.

Generated files, when allowed, stay under `.sandbox/`. Uploaded repository files are not rewritten. Builds use only a Dockerfile that is in the upload.

## 10a. Root-cause tools

While an environment is `ready`, its owner can open **Root-cause tools** on the session card:

- **Live logs** of any application, emulator, or mock container, followed with a cursor.
- **Run command**: one bounded, non-interactive command inside a container (60 s, 256 KiB output). Every command is appended to `rca-actions.jsonl` in the session report.
- **Query**: a preset inspector for the emulator (SQL for PostgreSQL/MySQL/SQL Server, `mongosh` expressions, `redis-cli`, `rabbitmqctl`, Elasticsearch paths, CQL, Cypher).
- **Mock request journal**: what the application actually sent to each WireMock stand-in, with credential headers removed.
- **Snapshot state**: dump an emulator (`pg_dumpall`, `mysqldump`, Mongo collections as a `mongosh` script, redis string keys) into `snapshots/` in the session report, so a later environment can load it through `service_seeds`.

Output is redacted with the values the platform injected into that environment. These tools act only inside your own running environment; they do not change the approved plan.

If environment creation fails, the project offers **Ask the agent to revise the plan from the failure log**. The retained failure detail and the last log tails are added to the planner's setup concerns; the agent must address them in its blocker resolutions, and the new plan still requires your approval before anything runs.

## 11. Networking and secrets

Build the proxy image once, and again after its definition changes:

```powershell
py -3.13 -B -m platform build-platform-images
```

Workloads must honor the proxy environment variables injected by the runner. Arbitrary TCP, UDP, private endpoints, and real-time media protocols are not covered by this proxy.

Team secrets are encrypted before they are stored. The portal returns `{"$secret":"configured"}` instead of the value. On Windows the encryption key is protected with DPAPI for the service account. On Unix it is an owner-only key file. This is not a remote managed vault. Protect the state directory and the account that runs the portal.

The model receives setting names and availability. It does not receive submitted secret values, ciphertexts, or human test evidence.

Stopping an environment removes its containers, temporary volumes, networks, and prepared images. Shared base images remain cached. Source snapshots, project records, encrypted inputs, session records, and reports remain on the host until an operator deletes the finished project or session from the portal.

## 12. Operator commands

All commands accept `--state-root`. Use the same directory the portal uses.

```powershell
py -3.13 -B -m platform serve --port 8088 --gateway-port 8089 --memory-mb 12288 --cpus 6
py -3.13 -B -m platform build-platform-images
py -3.13 -B -m platform create-user --name alice
py -3.13 -B -m platform create-user --name alice --rotate
py -3.13 -B -m platform revoke-user --name alice
py -3.13 -B -m platform import-source --user alice --zip .\upload.zip
py -3.13 -B -m platform import-source --user alice --repo https://github.com/example/project --ref main
py -3.13 -B -m platform inspect-project --source .\examples\manual_web
py -3.13 -B -m platform session-status --id SESSION_ID
py -3.13 -B -m platform stop-session --id SESSION_ID
py -3.13 -B -m platform recover-session --id SESSION_ID
py -3.13 -B -m platform reap-sessions
```

Rotation and revocation invalidate existing login and browser grants. Revocation does not erase reports or silently destroy active sessions. Stop those sessions separately.

Repository intake allows `github.com`, `dev.azure.com`, and `gitlab.com` unless `--git-hosts` replaces that list.

The included [examples/manual_web](examples/manual_web) application is a small manual-profile example, not the portal. For a trusted local operator, the foreground CLI path is:

```powershell
$review = py -3.13 -B -m platform validate-profile --source .\examples\manual_web --profile .\examples\manual_web\profile.json | ConvertFrom-Json
py -3.13 -B -m platform start-session --source .\examples\manual_web --profile .\examples\manual_web\profile.json --approval $review.approval
```

Normal project work should use the portal. The CLI profile path does not replace analysis, JSON 2, or plan approval.

Shared-host examples are in [deployment](deployment): an nginx example, a portal service unit, and a reaper service. They are deployment templates. They are not required for the local Windows portal.

## 13. Code map

| Path | Responsibility |
| --- | --- |
| [platform/cli.py](platform/cli.py) | Operator commands. |
| [platform/web.py](platform/web.py) and [platform/web](platform/web) | Portal, gateway, and browser assets. |
| [platform/controller.py](platform/controller.py) | Project lifecycle: import, analysis, inputs, planning, provisioning, and stop. |
| [platform/setup_agent.py](platform/setup_agent.py) and [platform/agent](platform/agent) | Model loop, tools, and instructions. |
| [platform/stages](platform/stages) | Analysis and plan stages. |
| [platform/setting_facts.py](platform/setting_facts.py) | Detects real environment, secret-map, and .NET configuration reads. |
| [platform/source_evidence.py](platform/source_evidence.py) | Checks findings against source and ignores test paths. |
| [platform/project_inputs.py](platform/project_inputs.py) | Decides which names JSON 2 asks for and validates submitted values. |
| [platform/mock_policy.py](platform/mock_policy.py) and [platform/mocks.py](platform/mocks.py) | Mock/record/real decision per external service; WireMock packs, routes, recordings. |
| [platform/emulators.py](platform/emulators.py) | Closed emulator register and assignment. |
| [platform/stages/services/match.py](platform/stages/services/match.py) | Client-library and manifest markers for Python, Node, .NET, Java, and Go. |
| [platform/config_overlay.py](platform/config_overlay.py) | Renders required file settings into the container copy of a configuration file. |
| [platform/service_resources.py](platform/service_resources.py) | Named resources and fixture loaders for emulated services. |
| [platform/environment.py](platform/environment.py) | Podman execution: builds, probes, overlays, seeds, recordings export. |
| [platform/live.py](platform/live.py) | Root-cause tools on a running environment: logs, exec, inspectors, mock journal, snapshots. |
| [platform/egress.py](platform/egress.py) | Platform proxy image and destination policy. |
| [platform/sessions.py](platform/sessions.py) | Session state, stop, recovery, and reports. |
| [platform/storage.py](platform/storage.py) and [platform/auth.py](platform/auth.py) | State, approval, and login tokens. |
| [tests](tests) | Tests of this platform, not tests of an uploaded application. |

There are no intake size or file-count limits on uploaded ZIPs, repositories, or combined projects; the host's memory and disk are the only bound. The web server reads an upload fully into memory, and the nginx example sets `client_max_body_size 0` for the portal. Analysis text reads are still bounded per file (1 MiB). Analysis and plans support up to 32 components and 32 services, 16 execution groups, 64 mock routes, and 32 seed files. These are host and contract limits, not a claim that five or six ZIP files is the maximum intake.

## 14. Current boundaries

These are current limits of the running code.

- A prepared environment is not an application test result.
- If creation fails, the log is retained. The platform does not invent a different start command, package list, or service on its own. You can ask the agent to revise the plan from the retained log; the revised plan still needs your approval. **Resolve simulator setup** and **Generate setup plan** remain available.
- Nested YAML configuration keys cannot be overlaid without a YAML parser; use the framework's environment override. Single sign-on, quotas, an organisation-wide audit log, and a managed secret vault are not implemented (local DPAPI/owner-only key only). See [PLAN.md](PLAN.md).
- A mocked provider returns canned placeholders. Reproduce provider-specific behaviour with `record` (once) or `real`. `DefaultAzureCredential`-only authentication has no local token source.
- Root-cause commands run as the container's non-root user with the environment's limits; they are not a debugger attach and they cannot reach outside the environment network.
- JSON 2 cannot see a setting whose name is only a dictionary key passed through `os.getenv(variable)`, or a read that the uploaded project has commented out. That is a source-evidence limit. Do not add the name by hand for one project.
- Emulator connection strings must match the protocol the client uses. A Redis client expecting `redis://` must not be given an `http://` address. Verify injected non-secret bindings when a simulated client fails.
- Platform-owned values must be real local values. An empty placeholder such as `""` is not an account name or filesystem name.
- External calls can be denied by the proxy when they target a private, metadata, or otherwise disallowed destination. A 403 from the proxy is a network-policy result, not proof that the credential was rejected by the remote service.
- Live model quality, external credential correctness, and uploaded application behavior still require human review.

## 15. Troubleshooting

| Symptom | What to check |
| --- | --- |
| `python` fails or imports the wrong packages | Use `py -3.13` from `agentic-simulation`. |
| Portal does not open | Confirm the log says `Portal ready: http://localhost:8088`. Another process may own 8088 or 8089. |
| Analysis says the model is unavailable | Check `.env` or the process environment. Restart the portal after changing process environment variables. File changes are read for the next analysis. |
| Analysis fails after a correction | Read the progress and error text. Invalid findings are rejected. Retry analysis. Do not weaken validation for one upload. |
| JSON 2 asks for a name the team cannot match | Confirm the program reads that exact environment or secret-map name. A JSON field or a test-only name should not be there. |
| JSON 2 does not ask for a service the team expected | Confirm the running code reads the name. A commented-out read, an indirect `os.getenv(variable)`, a service the register emulates, or an external service left in `mock` mode will not be a team question. Switch the service to `real` in `setup.external_services` to be asked. |
| The application gets placeholder answers from a provider | That dependency is mocked. Open the mock request journal to see the calls; switch the service to `record` or `real` for live behaviour. |
| A Dockerfile build fails | Read the `*-image-build.log` in the session report. The Podman build runs behind the egress proxy; registries and package indexes must be public. |
| Environment is prepared but the application skips work | Read the application container log. A failed external call can leave the process running. |
| Proxy returns 403 | The destination may be private, metadata, malformed, or otherwise denied. This is expected for instance metadata. |
| Code change has no effect | Restart `platform serve`. A browser refresh keeps the old process. |
| SQLite errors or file locks | Move `--state-root` off OneDrive and other synchronized folders. |

Useful read-only checks:

```powershell
podman version
podman machine list
podman ps -a --filter label=sandbox-runner=1
py -3.13 -B -m platform session-status --id SESSION_ID
```

Do not print environment values from a running container into chat. They can contain team secrets.

## 16. Tests of the platform

These commands test the simulator itself. They do not certify an uploaded business application.

```powershell
py -3.13 -B -m unittest discover -v
node --test tests/portal_state.test.cjs
```

Podman-backed platform checks:

```powershell
$env:RUN_PODMAN_TESTS = '1'
py -3.13 -B -m unittest discover -v
Remove-Item Env:RUN_PODMAN_TESTS
```

## 17. Start checklist

- Confirm Podman reports a running Linux server, version 5 or newer.
- Install the pinned requirements with Python 3.13.
- Build the platform proxy image.
- Place the model connection in the ignored `.env` or the process environment. Confirm `.env` is not committed.
- Create portal users and deliver tokens securely.
- Start the portal and sign in at `http://localhost:8088`.
- Run one known small upload through analysis, JSON 2, approval, creation, use, and stop.
- Confirm state and reports are under `%LOCALAPPDATA%\SandboxRunner`, not under OneDrive.
- Keep question-rule changes generic to every uploaded project. [problem-statement.md](problem-statement.md) and [target-architecture.md](target-architecture.md) are drafts, not the running specification.

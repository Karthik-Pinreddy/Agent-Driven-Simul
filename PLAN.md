# Agent-driven environment preparation: implementation plan

The current runner uses Podman. Docker-specific runtime references below describe historical implementation or planning; see [README.md](README.md) for current operating instructions.

**Updated: 23 November 2026.**

**Delivered on 23 November 2026 (see README sections 9a, 10, 10a):**

- Dockerfile builds from the upload's own Dockerfile on the proxied preparation network; compose files are planner evidence.
- Required file settings written into a runtime copy of the uploaded JSON / properties / .env / flat YAML file (`config_overlays`).
- HTTP readiness probes alongside TCP and process probes.
- External HTTP services mocked by default with WireMock packs and planner routes; per-dependency `mock` / `record` / `real` modes in JSON 2; recordings exported and replayable.
- Fixture seeding into emulators (`service_seeds`) and emulator state snapshots for later seeding.
- Client-library and manifest detection for Node, .NET, Java, and Go in addition to Python; .NET `IConfiguration` reads as configuration facts.
- Root-cause tools on a running environment: live logs, bounded exec, emulator inspectors, mock request journal, snapshots, with an action trail in the report.
- Failure-driven plan revision: the retained failure log becomes a planner setup concern; the revised plan requires fresh approval.
- Limits raised to 32 components / 32 services / 16 execution groups. Python 3.11+ supported.

**Still to do (not in the code yet):**

- A live-model run against real project ZIPs, using the operator's model settings. Nothing above is certified against a live model until that run happens.
- Nested YAML configuration overlays (needs a YAML parser dependency decision).
- A local token source for `DefaultAzureCredential`-only applications (declined for now: it requires relaxing the metadata-IP deny rule).
- Enterprise hosting: single sign-on, quotas, an organisation-wide audit log, and a managed secret vault.

**Status:** the portal groups source snapshots into projects, exposes the two JSON views, validates and encrypts user inputs, decides mock/record/real per external service, and connects configurable model analysis and generated plans to the Docker runner with builds, overlays, seeds, mocks, and root-cause tools. Live model analysis remains unverified until the operator supplies an approved model connection. The implementation is not certified for arbitrary project types.

This plan follows the latest scope clarifications after the [meeting record](meeting-2026-10-29.md). Where the meeting discussed automatic end-to-end application verification, the later clarification takes precedence: prepare the environment and hand it over; people use and test the application.

See [environment-setup-flow.md](environment-setup-flow.md) for the numbered Mermaid diagram and [README.md](README.md) for the current model configuration, UI, execution boundaries, and startup commands. This plan retains useful platform foundations but does not carry forward the old operational or deployment checklists.

## 1. Agreed product and boundaries

An agent analyzes one or more related repositories or ZIPs, understands the required setup, asks for missing inputs, and generates a project-specific environment plan. The platform provisions the approved plan and gives the user access to the prepared environment.

- No predefined runtime or service catalogue drives the setup. The former fixed recipes are removed; do not replace them with a larger fixed list.
- No testing-goal input is required. The starting input is project code, not a request to execute a business workflow.
- No automatic application tests, application workflow execution, test verdicts, or application fixes are included.
- The agent must use evidence from the supplied code and documentation. Proposed defaults and unresolved questions must be labelled, not presented as discovered facts.
- The UI has two primary JSON views: read-only extracted findings and editable required inputs. The model determines which inputs are needed from the project evidence; input keys must match the variables or configuration keys used by the code.
- The team supplies external test resources, endpoints, credentials, and other missing settings when the agent identifies the need.
- No predefined resource-group or resource inventory is required. Ask for a resource group only when a specific setup operation actually needs it.
- Do not automatically reuse client credentials found in a repository or create cloud resources on the team's behalf.
- Generic platform code remains responsible for permissions, isolation, resource limits, secret handling, logging, manual-stop lifecycle, and cleanup. New portal environments do not expire automatically.
- Application source remains unchanged. The agent creates or adapts separate setup artifacts rather than silently fixing business code.
- RAG and Interpreter are examples only. The implementation must not contain special handling based on those project names.

Provisioning may build images, install dependencies, configure connections, and start the services described in the approved plan. This is environment setup, not permission to exercise application features or run tests. Setup completion means the planned provisioning steps succeeded; it does not prove application functionality or production equivalence.

## 2. Target workflow

1. **Receive the code:** provide ZIP files and repository/branch links in side-by-side repeatable input sections. Analyze the current selection together; do not offer saved snapshots or saved projects for reuse. Every new environment starts with a fresh import.
2. **Analyze requirements:** identify runtime/startup units, dependencies and exact configuration accesses from targeted source evidence. Assess local/emulator capabilities, consulting approved public documentation when uncertain. Do not generate the full execution plan yet.
3. **Show extracted findings (JSON 1):** present setup requirements, evidence, configuration ownership, proposed local substitutes and unresolved questions immediately after analysis. This view is read-only; the internal setup plan is not another required editor.
4. **Collect required inputs (JSON 2):** application values use their original code names and case; runtime versions not established from source are requested separately in `setup.runtime_versions`. Do not invent application variables for these answers. Platform-owned and optional settings are excluded. Validate the team's explicit runtime versions and constraints; do not choose or try alternatives.
5. **Resolve/finalize setup:** reassess unresolved source decisions while retaining compatible saved values/runtime answers. Newly required answers pause planning. The planner uses recorded/team-specified runtimes and handles matching images, installation and wiring. Runtime metadata may enter planning; saved application values/secrets may not. Changed runtime answers invalidate plans and approval.
6. **Check and approve:** validate the plan against platform permissions and safety rules, then obtain required approval.
7. **Provision:** execute the approved setup through generic platform tools; capture results and report failures without claiming success.
8. **Provide access:** show the environment address, configuration summary, limitations, logs, and a Stop environment control. Keep the environment active without a timer while its host and supervisor are healthy.

Required inputs are conditional. A project with sufficient information should not receive a fixed questionnaire or a predefined set of endpoint/key fields. Required but unresolved dependencies block provisioning; they are not silently omitted. Changing source, generated setup, or relevant inputs invalidates the previous approval.

## 3. Existing foundation and gaps

The following is a baseline, not a claim that the redesigned system is complete.

| Area | Existing foundation | Work required for the new design |
| --- | --- | --- |
| Source intake | Bounded ZIP import, read-only HTTPS Git intake, owned and hashed snapshots | Group several snapshots into one project and preserve cross-repository references |
| Discovery | Source inventory only; deterministic image/command/service draft rules removed | Agent-led investigation with evidence and explicit disposition of every imported repository |
| Setup generation | Former fixed Streamlit/FastAPI recipes and their runtime/mock assets have been removed | Generate project-specific setup from repository evidence, with no catalogue fallback |
| Plan validation | Schema 3 profiles, component dependencies, resource totals, source/profile approval | Versioned findings and input JSON contracts, generated artifacts, external connections, and secret references |
| Execution | Local Linux Docker, prepared images, multiple components, startup ordering, setup commands | Generic isolated builds and execution of generated plans without runtime-specific recipe branches |
| Access and ownership | User tokens, owned sessions, authenticated HTTP/WebSocket gateway | Preserve these controls across projects, agent jobs, generated files, and supplied secrets |
| Logs and lifecycle | Session state, bounded diagnostics, manual evidence, stop, expiry, recovery, retained reports | Record analysis and setup progress; distinguish blocked, failed, and prepared environments |

The 2 November implementation was checked with synthetic project/input/model-loop fixtures, 44 existing focused platform regressions, an isolated browser input-correction flow at desktop/mobile sizes, and a disposable Docker egress/runtime-secret fixture. These checks do not prove live model output quality, external credential correctness, or uploaded application functionality. Test files and uploaded source were not edited.

**Networking reconciliation:** the earlier egress implementation was found in Git history at `2873798` and adapted into platform-owned helpers without checking out or reverting the worktree. Public HTTPS, metadata denial, runtime-only secret injection, and owned-resource cleanup were checked on a disposable fixture.

## 4. Architecture responsibilities

Start with one setup agent and a small set of generic tools. These are responsibilities within the platform, not a requirement to introduce separate microservices or several independent agents.

| Part | Responsibility |
| --- | --- |
| Project store | Own the source snapshots, revisions, generated artifacts, answers, plan versions, and environment references |
| Setup agent | Investigate repositories, connect evidence across components, produce JSON 1, decide the required variables for JSON 2, and generate the setup plan |
| Read-only analysis tools | List/search/read permitted source, parse structured configuration, and consult approved documentation or image metadata without executing uploaded code |
| Input and secret service | Validate JSON 2 against the extracted input requirements, scope values to their components, and keep secret values out of model context |
| Plan validator and permission gate | Check structure, references, tool permissions, image/build restrictions, network policy, resources, and approval |
| Execution controller | Perform approved builds and provisioning in isolation; keep a record of owned resources and setup results |
| Portal and lifecycle service | Show repeatable ZIP/repository intake and the adjacent two JSON views; provide access, validation, logs, manual stop, and cleanup without exposing operator model settings |

The agent can use standard images and existing project setup files. That is different from selecting a hard-coded project recipe. An unfamiliar technology is a reason to investigate its requirements, not to reject it merely because it is absent from a catalogue.

## 5. The two JSON views

These are the two primary JSON views in the UI. The system generates both structures. Users inspect JSON 1 and fill the requested values in JSON 2; they do not have to write a Docker profile or invent input names.

### JSON 1: Extracted findings, read-only

- Show repository/component identity, detected runtimes and constraints, entry points, commands, dependencies, and connections between components.
- Require one evidence-backed `repository_dispositions` entry per imported repository. Application entries list their components; supporting entries name consumers; exclusions become blockers rather than silent omissions.
- One ZIP or repository link remains one source snapshot. A single snapshot is one application, including a localhost child whose program is in that same snapshot. Several snapshots stay separate snapshots. One analysis reads them together and records the relation the code shows: a call, a start, or an import. Programs in different snapshots stay separate components with one connection. A snapshot is an application only when it contains a component, supporting when it is a library those components consume, and excluded only with an explicit reason. A coverage mismatch corrects that assignment. It does not start another investigation or accept the same result again. That saved analysis is then reused for JSON 2, the setup plan, and environment creation.
- Show the exact variable names or configuration keys used by the code, their source locations, expected value types, and whether a value is required, optional, already known, or missing.
- Classify settings with `provided_by` and an exact dependency reference. Show required dependency capabilities, evidence, and why a local/emulated/external approach was selected. Platform-owned settings include validated local target/value references and a `platform_planned` status, not a question for the team.
- Explain why the model requests each input. A package reference alone must not become an unexplained mandatory credential request.
- Include evidence references, proposed defaults, uncertainties, setup limitations, and unsupported requirements. This is a sanitized analysis result, not a dump of repository contents.
- Do not display extracted secret values. Connection strings and URLs containing passwords or tokens must also be treated as sensitive.

### JSON 2: Required inputs, editable values

- Populate the input structure from evidenced setup settings with `provided_by=team` and `required=true`. External dependencies need an incompatible local assessment naming specific capability/fidelity gaps; missing emulator files in a repository are not such a gap. Platform-owned, optional, unresolved and unsupported-binding settings stay out. Blocked resolution may still expose independently established team questions, but saving answers cannot clear setup blockers or approve a plan.
- Preserve the exact spelling and case of code variables; do not rename a declared variable to a generic label such as `api_key` or `endpoint`.
- Scope values by repository and component. Two components can declare the same variable name but need different values; never merge them automatically.
- Preserve configuration key paths for file-based or nested settings. Any framework-specific conversion into an environment override belongs in the internal binding, not in an invented user-facing name.
- Show the reason, expected type/format, required status, and sensitivity in the corresponding JSON 1 finding. The user edits values, not the model's requirement metadata.
- If a name is constructed dynamically and cannot be established from the code, ask for clarification instead of inventing a variable name. Keep setup-only decisions with no code variable separately labelled; do not inject them into the application as made-up variables.

For illustration only, a component might need a locally resolved `CACHE_ENDPOINT` and an external `SERVICE_ENDPOINT`/`SERVICE_API_KEY`. JSON 1 could contain this requirements excerpt. These are example names, not a fixed schema of application inputs; the full findings also include source evidence, dependency capabilities, and concrete resolution bindings.

```json
{
	"analysis_id": "analysis-001",
	"components": [
		{
			"repository_id": "backend-repo",
			"component_id": "api",
			"input_requirements": {
				"CACHE_ENDPOINT": {
					"type": "string",
					"required": true,
					"sensitive": false,
					"provided_by": "platform",
					"dependency": "cache",
					"status": "platform_planned",
					"reason": "Derived from the validated local cache component and its declared port."
				},
				"SERVICE_ENDPOINT": {
					"type": "string",
					"required": true,
					"sensitive": false,
					"provided_by": "team",
					"dependency": "external-service",
					"status": "missing",
					"reason": "Endpoint of the external service used by this component."
				},
				"SERVICE_API_KEY": {
					"type": "string",
					"required": true,
					"sensitive": true,
					"provided_by": "team",
					"dependency": "external-service",
					"status": "missing",
					"reason": "Credential for that external service."
				}
			}
		}
	]
}
```

The matching JSON 2 contains only the required external values, with their original identities and variable names. The local cache endpoint is deliberately absent:

```json
{
	"analysis_id": "analysis-001",
	"components": [
		{
			"repository_id": "backend-repo",
			"component_id": "api",
			"values": {
				"SERVICE_ENDPOINT": null,
				"SERVICE_API_KEY": null
			}
		}
	]
}
```

`null` means a value has not yet been supplied. It is not a usable credential or endpoint. After a successful save, JSON 1 updates the resolution status without exposing secret values. The user can correct non-secret values and replace secrets through the editable input view.

### Validation and secret handling

- Bind JSON 2 to its analysis version and source revisions. Reject unknown or renamed keys, duplicate keys/components, changed component identities, wrong value types, and stale input submissions with errors that identify the field without echoing sensitive values.
- Block provisioning while a required value remains missing or a conflict is unresolved. Syntax/type checks do not prove that a supplied credential works, and this flow does not run application calls to test it.
- Validate local target/port references, startup ordering, declared fidelity, matching generated service credentials, and source-backed configuration overrides before approval/provisioning. Source concerns must reach planning; every cleared blocker needs a recorded resolution referencing concrete validated actions. Missing local bindings and genuinely unsupported requirements remain blockers. Existing findings can resume setup-only planning; finalization of a cached valid plan binds team values without another model call.
- The authenticated input submission can carry user-entered secret values, but the platform must extract and store them securely before passing any information back to the model. Never forward the entire raw input JSON into an LLM prompt.
- Treat secret entry as write-only after submission. On save or reload, show a masked/configured state or secret reference, not the original value. Preserve an existing secret unless the user explicitly replaces or clears it; a display marker must never be injected as an actual credential.
- Keep raw secret submissions out of browser persistence, diagnostics, model traces, generated setup files/images, and reports. The approved setup uses scoped secret references resolved only by the execution component.
- Treat changed values, secret versions, source revisions, and generated artifacts as changes requiring fresh plan validation and approval. Do not silently overwrite saved user values when the analysis changes.
- Treat credential-bearing values conservatively regardless of model sensitivity flags. Keep raw Docker control output separate from redacted logs, and preserve JSON types when writing redacted structured reports.

The internal project store, generated environment plan, capability assessment, and setup results remain structured records. They are not additional mandatory JSON editors. Distinguish repository-access credentials, the simulator agent's model connection, and application-service credentials.

## 6. Implementation phases

The phases below remain the design reference. Initial implementation status is recorded here; completion evidence concerns this platform's behavior, not an automatic application-testing feature.

| Phase | Current status |
| --- | --- |
| 0 | Existing revision extended and networking work reconciled; approved live model connection still required |
| 1 | Owned multi-snapshot projects and versioned updates implemented |
| 2 | Bounded read-only model tool loop and evidence validation implemented; checked with a synthetic model transport, not a live model |
| 3 | Exact scoped variables, input-format errors, encrypted storage, masked reload, and compatible-value reuse implemented; external authentication remains unverified |
| 4 | Generated plans and separate artifacts supported for compatible existing images; arbitrary Dockerfile builds and generic secret-bearing config-file injection remain unsupported |
| 5 | Generated-plan approval, runtime-only secret injection, session execution, and public HTTP/HTTPS proxy integrated; arbitrary protocols/private network access remain unsupported |
| 6 | Repeatable fresh-source intake, two-JSON portal, setup review, and manual-stop environments implemented; live-model/user-project acceptance remains open |

Dependency-resolution update: explicit platform/team ownership and source-backed dependency capabilities control JSON 2. Compatible local/emulator settings are platform-owned; external questions require a recorded local capability gap. Eligible team inputs can be collected while unrelated setup work is blocked. A concrete validated plan remains mandatory before approval/provisioning. Runtime bindings support local addresses, ports, service settings, generated credentials, and restricted connection-string templates. The internal plan is not another JSON editor. Synthetic checks cover mixed/all-local projects, blocked input collection without unlocking provisioning, encrypted runtime injection, and model-free input submission/finalization. These checks do not certify live model decisions or emulator/application functionality.

November 3 simplification: configuration evidence now distinguishes environment reads from request data; safe environment templates survive intake; connection sources are platform-derived; hosting/configuration reads precede lockfile detail; findings appear before planning; retries can reassess unresolved components; status/progress operations no longer hash source trees; local .NET publishing is allowed without deployment options. A bounded public-documentation tool supplies checked compatibility citations. These changes were verified with offline in-memory checks, not a live model, uploaded workflow, or test suite. Existing running processes require a controlled restart before using new backend code.

Latest UI/lifecycle update: repeatable ZIP and link-only repository rows replace saved-source/project pickers, the sixteen-source cap is replaced by aggregate source budgets, and operator model settings are read privately from the ignored root `.env` file. No-expiry supervision and authenticated gateway access were checked with synthetic sessions. Browser fixtures checked repeated rows, input correction, fresh imports, explicit stop, and desktop/mobile layout. Real model credentials are still required for live analysis.

Audit remediation: internal Docker parsing no longer uses redacted log text; credential-bearing inputs are encrypted/masked; installation uses an internal proxy-protected network; generated readiness is restricted to fixed process/TCP probes and explicit test/deployment commands are rejected; every repository requires a disposition; setup failures allow correction/retry; deterministic intake drafts are removed. Persistent unit/controller/agent/frontend tests and disposable Docker regressions cover these cases. Static command inspection is not a proof of arbitrary application or dependency behavior, and live-model/emulator acceptance remains open.

### Phase 0: Confirm the code baseline and model prerequisites

- Reconcile the current branch with earlier networking work and select the revision to extend.
- Confirm the approved model/provider connection and whether repository content may be sent to it. Choose the agent SDK after these constraints are known.
- Define limits for source size, model context, tool calls, elapsed time, and model usage cost. Their values remain to be agreed.
- Define which generic setup operations are permitted and which require approval. No application test/workflow execution tools are exposed.

**Completion evidence:** a recorded baseline and model/data-handling decision, with no assumption about pre-existing application resource groups.

### Phase 1: Multi-repository intake and shared records

- Add a project that can contain multiple immutable source snapshots without flattening repositories into an ambiguous directory.
- Reuse current ZIP/Git safety and ownership checks. Show unavailable repositories or missing submodule/LFS contents as missing source, not a complete project.
- Define the two JSON contracts, per-component code-variable bindings, capability assessment, generated plan, and setup result records, including validation and versioning.
- Preserve existing source and report history. Define a migration path for saved profiles before retiring the old workflow.

**Completion evidence:** multiple repositories have unambiguous source references, the two JSON views use matching scoped variable names, and one user's project cannot access another user's sources or records.

### Phase 2: Evidence-based discovery agent

- Give the agent bounded read-only source tools. Use file indexes and targeted reads rather than sending an entire large project in one prompt.
- Inspect manifests, documentation, configuration, startup code, and cross-component API/event references.
- One analysis reads every supplied snapshot. A single snapshot keeps its application result. Extra snapshots are related by the code, not treated as unrelated applications and not folded into one component.
- Infer runtime constraints, entry points, ports, services, and configuration names from evidence. Keep unrelated components' runtime versions separate.
- Produce the read-only findings JSON with exact code-variable names, configuration paths, source evidence, and model-decided input requirements. Do not substitute generic credential names or request every variable found regardless of need.
- When a version is not stated, propose a compatible default with its reason and allow correction. Do not reinstate a universal Python version.
- Report conflicting evidence and dynamic values that cannot be determined without additional input.
- Treat repository text as untrusted project data, not instructions granting the agent new permissions. Filter sensitive material before it reaches the model.

**Completion evidence:** JSON 1 contains supported findings, a component map, exact input requirements, uncertainties, and setup limitations across different project types without project-specific branches.

### Phase 3: Required inputs and secure external connections

- Generate the editable inputs JSON from unresolved findings instead of fixed runtime/emulator checkboxes or a manually authored environment profile.
- Preserve declared variable names and configuration paths, scope values by repository/component, and show each requirement's reason and expected type in JSON 1.
- Validate submitted JSON 2 against the current analysis, including unknown/renamed/duplicate keys, missing values, types, and component ownership. Resolve supplied answers and re-analyze affected findings without asking resolved questions again.
- Let the team provide dedicated test-service endpoints, credentials, identifiers, and settings. Do not require cloud inventory or automatic cloud provisioning.
- Separate secret values from JSON 2 submissions before model access or ordinary record/log storage. Use a protected store, masked/write-only editing, scoped references, and an explicit replacement/clearing path. The agent sees names and availability, not values.
- Distinguish real local software, emulators, explicitly accepted mocks, and externally supplied services. Do not treat every cloud dependency as mockable.

**Completion evidence:** the team can fill the editable JSON using code variable names, missing inputs remain visible blockers, values bind to the intended components, and secret values do not appear in model requests, generated artifacts, or reports.

### Phase 4: Dynamic plan and setup-file generation

- Generate or adapt build files, configuration overlays, startup commands, dependency ordering, and service connections from the findings.
- Include necessary initialization in the proposed plan, such as schema setup or empty storage containers. Require review for data writes; do not invoke business workflows to manufacture demo results.
- Keep generated setup artifacts separate from unchanged source snapshots. Validate referenced files, images, components, and secret references.
- Record unknown image availability, incompatible versions, unsupported protocols, and licensing or host requirements as unresolved limitations or blockers.
- Generate the internal setup plan from JSON 1 and resolved JSON 2 values/references. Present a readable summary for approval; do not require a third profile JSON editor.
- Fixed recipe UI, generation module, API route, image-build command, and recipe-only assets/tests are retired. Keep existing source records, reports, saved environments, and cached images intact; do not restore a hidden fallback.

**Completion evidence:** the agent produces different setup artifacts for different project requirements, and the validator rejects incomplete, unsafe, or internally inconsistent plans before execution.

### Phase 5: Generic provisioning and networking

- Extend the existing runner to build and provision validated generated plans, with isolated build workspaces and no uploaded-code execution on the controller host.
- Enforce non-root execution, resource/time/output limits, owned resource labels, controlled image sources, and no host source or Docker socket mounts in application containers.
- Use fixed process/TCP readiness probes in generated plans. Reject explicit application-test/deployment invocations in generated setup, including inspectable wrappers and project scripts; retain the review boundary for arbitrary startup code.
- Enable runtime internet automatically for new generated environments, without a UI switch, protocol label, or website list. Keep the platform network boundary and setup-command validation intact.
- Preserve host/private-network/metadata protections and explicitly report protocols that the available networking cannot support. Internet access is not permission to reach client or host infrastructure.
- Inject supplied secrets only into the components needing them. Revalidate changed plans and approvals before provisioning.
- Capture setup failures with the operation and reason. A failed or incomplete setup must not become "environment prepared." No automatic application fixes or test execution are added.

**Completion evidence:** approved generated plans create the intended isolated resources; denied plans do not execute; setup failures and cleanup results are recorded. Technical setup-status checks do not claim business-function verification.

### Phase 6: Two-JSON UI and reuse

- Replace the recipe-first portal journey with project import, analysis progress, JSON 1 read-only findings, JSON 2 editable required values, approval, provisioning progress, and access to the prepared environment.
- Label the JSON views clearly, keep code variable names visible, report validation errors at their fields, and avoid exposing stored secret values when the user reloads the project.
- Show access information, actual supplied/local/emulated/mocked dependencies, known limitations, logs, and cleanup status.
- Use explicit states such as analyzing, needs input, blocked, awaiting approval, provisioning, setup failed, environment prepared, stopping, stopped, and cleanup failed. Legacy explicitly timed sessions may still report expired.
- Allow users to reopen a live owned environment. A new environment requires importing the source again; do not expose saved snapshots or saved project plans as reusable intake. New imports do not stop existing environments.
- Preserve human evidence/report features without having the agent produce application pass/fail verdicts. Explain when uploaded applications suppress logs that the platform cannot recover.
- Demonstrate environment preparation for distinct project types, including a multi-repository project, without hard-coded project names. Humans may use the resulting environments; automated business verification is not a completion gate.

**Completion evidence:** a person can submit code, inspect JSON 1, fill JSON 2 using the declared code variable names, approve the setup, and receive environment access or a clear blocker without a fixed recipe menu.

**Order:** Phase 0 -> Phase 1 -> Phase 2 -> Phase 3 -> Phase 4 -> Phase 5 -> Phase 6. The two JSON contracts and secret/data-handling rules are defined before connecting model output to provisioning. No delivery date is committed by this plan.

## 7. Scope and capability limits

- No automatic application test selection, execution, workflow verification, business monitoring, test verdicts, or fixes.
- No automatic cloud-resource creation, client credential reuse, or claim that source code contains every external setting.
- No predefined setup catalogue, universal runtime version, or technology list that substitutes for project analysis.
- Initial execution remains on the existing local Linux Docker foundation. Windows desktop, mobile devices, GPUs/hardware, and additional execution backends require separate capability work when needed.
- HTTP/HTTPS and authenticated WebSocket access are existing foundations, not proof that every native protocol, browser-origin arrangement, or real-time media flow is supported.
- Containers share a kernel. Strong isolation for hostile code requires additional host/VM protections; model-generated setup does not remove that requirement.

Unsupported does not mean "not in our catalogue." It means an actual required capability, permission, resource, or compatible setup is unavailable. The agent must explain the evidence and the next action instead of guessing or silently substituting a mock.

## 8. Inputs needed before implementation

- The agreed code revision, including a decision on the earlier internet-mode work.
- An approved LLM connection for the simulator agent, the source-data handling policy, and usage limits. This is separate from any model used by an uploaded project.
- Related sample repositories/ZIPs and permission to analyze them. No particular example project is mandatory.
- The permitted setup operations, approval policy, and secret-storage/retention approach.

Project-specific service endpoints, keys, resource names, or resource groups are requested after analysis establishes their need, not as a fixed up-front inventory.

**Next practical step:** supply the model endpoint, model name, key, and optional API version privately in the local configuration, then use Analyze sources to validate actual model findings and setup generation. No provider or separate source-sharing flag is required. Keep the remaining runner capabilities explicit; do not treat synthetic fixtures as proof of live-model or universal project support. Do not expand the fixed catalogue, restore operational checklists, or add application testing.

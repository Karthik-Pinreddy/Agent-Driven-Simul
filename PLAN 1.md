## Recommended direction

**Build a shared internal testing platform that creates an isolated, temporary sandbox for each testing session.**

A tester should be able to submit code, review the proposed environment, open the application, perform their normal tests, and close the environment—without needing production access or installing the entire application stack locally.

### What is used currently?

The current project is a **Python command-line tool that controls a configured Linux Docker engine**. It does not provide a shared portal, tester-facing application URLs, or environments that remain available for manual testing.

### Selected execution approach: Docker-first

Use **Docker as the first execution backend**, extending the existing Python Docker runner rather than replacing it.

- **Shared team hosting:** dedicated internal Linux Docker workers managed by the shared platform.
- **Local development:** a Linux Docker engine or approved Docker Desktop installation configured for Linux containers.
- **Per-session isolation:** separate application/service containers, private networks, and temporary data. Mutable test data is not shared between sessions.
- **Human access:** expose only approved application endpoints through authenticated routing, without giving testers direct Docker access.
- **Manual lifecycle:** keep the environment running until the tester stops it or the session expires; do not remove it merely because an optional automated check finishes.
- **Initial workload scope:** Linux-compatible web applications, APIs, background workers, and reviewed container-compatible supporting services.
- **No LLM dependency:** use project inspection rules, reviewed environment profiles, and human input for missing information.

Docker-first does not mean Docker can reproduce every workload or cloud service. Windows desktop and hardware-dependent workloads remain outside the initial Docker backend. Untrusted code may require an additional disposable VM isolation boundary, as described below.

### Can we use sandboxes?

**Yes. That is the right foundation—but a sandbox provides isolation, not automatic infrastructure equivalence.**

Inside a sandbox, we can run:

- The actual application.
- Real database/cache/queue software where compatible.
- Emulators for supported cloud services.
- Explicitly identified mocks for unavailable integrations.

Windows desktop applications need a different approach, such as Windows virtual machines. Hardware-dependent applications may still require real test devices.

---

# Implementation plan

## 1. Define the target workflow

The completed system should support:

```text
Upload ZIP or provide an authenticated repository reference
                            ↓
Create an immutable source snapshot
                            ↓
Inspect application components and dependencies
                            ↓
Show the proposed environment and missing information
                            ↓
Human reviews and approves the setup
                            ↓
Create isolated infrastructure and start the application
                            ↓
Show “Ready” with application URLs / connection details
                            ↓
Human performs tests, inspects logs, and records findings
                            ↓
Optionally reset data and repeat tests
                            ↓
Stop manually or expire automatically
                            ↓
Keep the report; remove temporary resources
```

**Automated checks should become optional within a manual session—not a mandatory step that immediately destroys the environment.**

---

## 2. Use a layered architecture

| Layer | Responsibility |
|---|---|
| **Team portal and API** | Source submission, environment review, session controls, application access, logs, and reports. |
| **Controller** | Source inspection, environment planning, approvals, scheduling, permissions, and session records. |
| **Isolated workers** | Build and run applications without exposing the controller or repository credentials to application code. |
| **Sandbox backends** | Linux containers initially; VM-based environments for workloads that require them. |
| **Service catalogue** | Reviewed database, cache, queue, storage, identity, and integration options with documented limitations. |

For the first team deployment, a dedicated internal server or small worker pool is suitable. Kubernetes is not necessary initially.

For unknown or untrusted repositories, use stronger isolation, such as a disposable VM running the containers, rather than assuming ordinary Docker containers provide complete protection.

---

## 3. Deliver the work in phases

### Phase 1 — Build the missing manual-testing lifecycle

**This should be the first implementation milestone.**

Extend the existing runner with two explicit modes:

- **Automated reproduction:** preserve today’s behavior.
- **Manual testing session:** start the environment and leave it available.

Implement:

- Create, inspect status, stop, and expire a session.
- Separate provisioning timeouts from the human testing duration.
- Persistent session records and resource ownership.
- Readiness checks before declaring the environment usable.
- Optional automated checks that do not automatically end a manual session.
- Cleanup on stop, cancellation, expiry, or failure.

Suggested lifecycle:

```text
Requested → Preparing → Starting → Ready → Testing → Stopping → Stopped
                              ↘ Failed
```

**Completion criterion:** a known application remains available for a human until explicitly stopped or expired.

---

### Phase 2 — Add complete source intake

Support the sources you requested:

- ZIP archives.
- GitHub.
- Azure DevOps.
- GitLab.
- Approved generic Git servers.

Implement:

- Safe ZIP extraction with size, file-count, and path restrictions.
- Authenticated, read-only repository access.
- Branch/tag selection resolved to an exact commit.
- Source hashing and immutable snapshots.
- Clear handling of submodules and Git LFS where supported.
- Credential handling outside application sandboxes.
- Reviewed limits suitable for realistic projects.

Repository credentials must not be copied into application containers, images, or reports.

**Completion criterion:** each supported source can produce a traceable snapshot without modifying the original repository.

---

### Phase 3 — Turn discovery into an environment-planning workflow

The scanner must move beyond “this project mentions Redis.”

It should identify candidate:

- Frontends.
- APIs and backend services.
- Background workers and scheduled jobs.
- Databases, caches, queues, and storage.
- Build tools and runtime versions.
- Startup commands and health checks.
- Database migrations and data-seeding requirements.
- Authentication and external-service dependencies.

Use manifests, existing container definitions, configuration templates, and other deployment metadata as evidence.

When something cannot be determined, the system must ask for information rather than invent a configuration.

Produce a reviewed environment plan containing:

- Components and their dependencies.
- Images and verified runtime versions.
- Build/start commands.
- Internal connections and tester-facing endpoints.
- Configuration and secret references.
- Data initialization/reset instructions.
- Resource limits and expiry.
- Known differences from the original environment.

**Completion criterion:** required components are accounted for, and unresolved dependencies prevent a misleading “Ready” result.

---

### Phase 4 — Provision complete application stacks

Extend execution from one main application to multiple cooperating application components.

For example:

```text
Frontend → API → PostgreSQL
              → Redis
              → Background worker
```

Implement:

- Separate build/runtime environments per component.
- Dependency-aware startup.
- Private networking and service discovery.
- Application configuration pointing to sandbox services.
- Migrations and approved synthetic or sanitized test data.
- Health/readiness checks for every required component.
- Independent storage per session.
- Resetting the environment to a known starting state.

**Completion criterion:** the entire approved stack works together—not merely that its containers are running.

---

### Phase 5 — Provide human access and testing controls

Build a small portal with:

- Upload/repository submission.
- Discovery findings and missing-information forms.
- Environment review and approval.
- Start/status/stop controls.
- Application URLs and API connection information.
- Logs and startup errors.
- Data reset controls.
- Tester notes, test steps, outcomes, and attachments.
- Report download.

For shared access, add:

- Organizational sign-in.
- Session ownership and permissions.
- Authenticated application routing.
- An appropriate access mechanism for API tools such as Postman.
- Secure handling of temporary test credentials.

**Completion criterion:** a teammate can open the application and perform normal browser/API testing without production access or direct Docker access.

---

### Phase 6 — Build a validated infrastructure catalogue

Do not claim universal infrastructure simulation. Maintain explicit support categories:

| Dependency | Preferred approach |
|---|---|
| PostgreSQL, Redis, compatible databases/queues | Run reviewed versions of the actual software in containers. |
| Supported cloud storage/services | Use an appropriate emulator and document its differences. |
| Authentication | Use isolated test identities or a suitable test identity provider. |
| External business APIs | Use approved test endpoints or clearly labelled mocks. |
| Services with no faithful local equivalent | Mark unsupported, or require an explicitly approved real test service. |

Every environment should show whether each component is:

**Actual service software / Emulated / Mocked / Unavailable**

**Completion criterion:** testers know which test cases are meaningful in the sandbox and which cannot establish real-environment behavior.

---

### Phase 7 — Make shared operation reliable

Implement:

- Per-user and total resource quotas.
- Durable scheduling and session reservations.
- Expiry enforcement independent of the original worker process.
- Recovery after controller/worker crashes.
- Cleanup retries and visible cleanup failures.
- Isolation between concurrent sessions.
- Restricted network access.
- Secret redaction, audit records, and evidence retention policies.
- Operational monitoring.

Keep the existing SQLite approach only while using a suitable single-host architecture and local, non-synchronized storage. Revisit persistence and coordination before introducing distributed workers.

**Completion criterion:** concurrent sessions cannot interfere with each other, and crashes do not silently leave environments running indefinitely.

---

### Phase 8 — Expand beyond Linux/container workloads

“All types” should mean an extensible platform with a verified support matrix—not a promise that every application fits Docker.

| Workload | Planned approach |
|---|---|
| Linux-compatible web applications, APIs, workers | First supported execution backend: containers. |
| Windows desktop applications or Windows-specific services | Isolated Windows VM backend with controlled interactive access. |
| Other GUI or mobile workloads | Appropriate VM/emulator backend, after compatibility and licensing validation. |
| Hardware-dependent applications | Explicit simulators where valid; otherwise controlled access to real test hardware. |

Unsupported workloads must produce an actionable explanation, not a partially working environment presented as equivalent.

---

## 4. Reuse the current project rather than rewrite everything

The existing code provides useful foundations:

- Extend [profile.py](platform/profile.py) with a versioned manual-session/multi-component contract.
- Extend [discovery.py](platform/discovery.py) with richer evidence and missing-information handling.
- Refactor [environment.py](platform/environment.py) so provisioning, testing, and teardown are separate lifecycle operations.
- Extend [jobs.py](platform/jobs.py) for durable sessions, reservations, expiry, and recovery.
- Preserve the existing automatic reproduction behavior and its tests.

Source connectors, tester access, the portal/API, and additional sandbox backends are new capabilities.

---

## 5. How we will know it meets your requirement

The acceptance test must be the actual human workflow:

1. Submit a ZIP or authenticated repository.
2. Review a complete environment plan.
3. Start all required supported components.
4. Open the application using a tester account without production access.
5. Perform agreed test cases through the normal application interface.
6. Reset test data and repeat the cases.
7. Compare selected outcomes with the original team’s expected results.
8. Run two sessions without shared data or access.
9. Stop or expire sessions and verify resource removal.
10. Retain useful evidence after cleanup.

Passing the runner’s unit tests alone is not sufficient. Real sandbox integration tests and human acceptance testing are required.

### Recommended first milestone

**One complete web application/API/database environment that another team member can open, manually test, reset, and close.**

That proves the central missing capability before expanding to every repository provider, framework, and workload type.

**This is a plan only; no project files have been changed.**

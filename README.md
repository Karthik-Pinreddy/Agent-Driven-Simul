# Sandbox runner

The profile-based workflow supports local projects, mixed toolchains, supporting service containers, and a persistent job queue. It requires Python 3.12+ on the controller and a running Linux Docker engine. Application code, dependency installation, builds, and checks run only in containers. The Python controller manages Docker and writes local reports.

Start with the [profile workflow](#profile-based-workflow). The original GitHub command remains available below, but does not gain multi-service setup or full evidence retention automatically.

The current scope is simulation only: create the Docker environment, run one reproduction check, collect logs, and remove temporary resources. The simulator does not generate fixes, apply patches, or run an after-fix check.

The container is the sandbox. It is deleted at the end of the run. The runner decides whether the issue was reproduced from the check's exit code and the clue supplied by the team. No LLM is used for discovery, environment setup, or execution.

Nothing is pushed to GitHub. The run uses the repository https address and does not use a token.

## Required inputs

Supply the project source, issue description, reproduction check, and a failure clue copied from the issue. Profile runs also need reviewed runtime images, dependency/setup commands, local service settings, sample data where needed, protected check paths, and an approval digest. Discovery can suggest known setup patterns, but missing information must be supplied by the team.

No model endpoint, API key, or model deployment is required. Simulation commands do not load `.env` or send source or logs to a model. The LLM client, settings template/loader, prompt helpers, model-context collection, and obsolete fix code have been removed. Existing local configuration and historical reports are not deleted.

## Where to give the GitHub address

Pass the https address on the command, in `--repo`:

```powershell
python -m platform run `
  --repo https://github.com/org/project `
  --branch main `
  --issue .\issue.txt `
  --clue "the wrong result copied from the issue" `
  --check "python check.py"
```

The address must be one the container can clone without a login. No GitHub token is used.

The repository flow is:

1. The runner reads `--repo` and asks GitHub for the commit at the tip of `--branch`.
2. The sandbox clones that branch and verifies the commit matches.
3. The sandbox disconnects its network, runs the supplied check once, and records the result without applying a change.

## Verify the reference issue

```powershell
python -m platform verify-reference
```

This builds the reference image and runs a check that fails with `expected 11.06, got 11.05`. The expected verdict is `reproduced`, and the CLI exits with code 0 even though the check itself exits with code 1. The sample bug is deliberately left unchanged. This command does not use a GitHub address or model settings.

## Run a real issue

The issue file must contain the clue word for word. The clue is the wrong result or the failing test name.

```powershell
python -m platform run `
  --repo https://github.com/org/project `
  --branch main `
  --issue .\issue.txt `
  --clue "expected 11.06, got 11.05" `
  --check "python check.py"
```

`--check` is required. There is no model fallback for choosing commands. Prefer a failure-specific clue over a generic test name, which may appear in unrelated failures.

The runner asks GitHub for the commit at the tip of the supplied branch and clones that https address. No login is sent. Regardless of whether the clue appears, the run stops after the reproduction check and does not apply a fix.

## What the sandbox needs

Docker must be running. The sandbox has no setting in `.env` and no token.

The runner builds a container from `containers/runtime.Dockerfile`. That image contains Git and Python, which is enough for the reference check. A project that needs another language must pass `--image` with an image that already contains `git`, `sh`, `sleep`, and the tools for its check. `--run-as default` keeps that image's own user. The included images use uid 10001.

Each run writes a folder under `reports/`:

- `report.html` for a browser and printing/PDF
- `summary.md` for Markdown preview and team review
- `result.json` with the recorded result, timestamps and duration
- `request.json` and `baseline.log`
- `commit.txt` for repository runs
- `verdict.txt`

No `change.diff`, `fix-response.txt`, or `after.log` is generated. Existing reports from older fix runs are not deleted or rewritten.

Verdicts:

| Verdict | Meaning |
| --- | --- |
| `reproduced` | The check failed and its complete captured output contains the issue clue |
| `not_reproduced` | The check passed or failed without the issue clue |
| `setup_failure` | The check could not run |
| `output_limit` | The check exceeded its output limit; the saved excerpt is not sufficient to establish reproduction |

Exit code 0 means `reproduced`, not that the application is correct or fixed. Exit code 2 means another finished result or pending work. Exit code 1 means the command failed before producing a normal result. The legacy runner buffers command output and retains a bounded excerpt on excess; use the profile workflow for bounded streaming capture and service diagnostics.

`python -m platform cleanup` removes containers and networks left behind if a run is interrupted.

The `--diff` and `--use-model` options have been removed. Old queued fix jobs are marked `needs_review` without starting Docker; resubmit them as simulation-only jobs.

## Reading and sharing reports

Start with `report.html` or `summary.md` in the printed run folder. New simulation runs generate these automatically, including blocked/profile-review results and setup failures after a run folder has been created. Older report folders are left unchanged.

The report explains the outcome in plain English, shows the supplied issue and check, includes a bounded failure-log excerpt, lists configured/resolved images, and links to the detailed evidence. Profile-based runs also save `steps.jsonl` with each Docker command's stage, exit code, duration and log filename. Cleanup and diagnostic warnings are shown separately from the reproduction result. Missing evidence is labelled "Not recorded", never assumed successful.

An empty command log means that command produced no captured console output. For example, a successful source-copy command may have an empty log; its exit code and duration appear in the step table. "Completed" means a process returned, not that an application test passed.

The HTML has no external assets, scripts or server requirement. Open it directly in a browser; browser Print can save it as PDF. Share the entire run folder to preserve relative links to logs and JSON files. Review the evidence before sharing: configured secrets are redacted from simulation records, but this is not a complete secret scanner. Never include production credentials.

Simulation reports and test-suite reports have different meanings: `reproduced` means an application issue was recreated; `passed` means the simulator's test assertions succeeded. Neither means the simulator applied a fix.

## Profile-based workflow

No business repository is required to develop or test the simulator. At execution time, provide a local source checkout or export. The new commands do not fetch external repositories or deploy cloud resources. Private repository authentication remains outside this local-source workflow.

### Discover and review

```powershell
python -B -m platform inspect-project --source C:\projects\example
```

Discovery reads files without executing project scripts. It groups application directories and detects Python, Node, .NET, Go, Rust, Java, Ruby, PHP, CMake and Make metadata. Output contains evidence, candidate commands, dependency hints, missing information, and draft profiles. A dependency hint is not proof that a service is needed. Version constraints are not treated as exact runtime versions. Unknown formats return `needs_information`; mixed runtimes require a reviewed combined image.

An optional `--output` writes a new JSON discovery report, never overwriting an existing file. Its `applications[].profile` objects are drafts, not executable approvals. Complete a draft in a separate profile file, review it, then validate it. Profile data is ordinary JSON and never runs directly as a host script.

### Run the built-in profile

The reference profile is fully specified and needs no model credentials. Build its image once with the original reference check, then validate and run the profile:

```powershell
python -B -m platform verify-reference
$review = python -B -m platform validate-profile --profile verification/profile.json --source verification | ConvertFrom-Json
python -B -m platform run-project --source verification --profile verification/profile.json --approval $review.approval --issue verification/issue.txt --clue "expected 11.06, got 11.05"
```

The approval digest binds the complete profile and included source contents. Any change requires a new review and digest. A digest records explicit acceptance by the local operator; it is not authentication, a digital signature, or an organisation approval service. Include profiles in protected paths when they are inside the source snapshot. `validate-profile` does not execute commands or prove Docker compatibility.

### Profile contract

See [verification/profile.json](verification/profile.json) for a runnable example.

| Field | Meaning |
| --- | --- |
| `schema_version`, `name` | Version 1 and a project label |
| `repository` | Optional provenance: HTTPS URL without credentials and a full commit hash. Local snapshot hashes, not this declaration, identify the tested bytes. |
| `application_dir` | Application directory relative to the supplied source root |
| `runtimes`, `image` | Explicit language/toolchain versions and a reviewed, version-tagged or digest-pinned Linux image |
| `install` | Commands run once before the prepared application image is captured |
| `build` | Commands run before the reproduction check |
| `services` | Named service images, explicit non-root users, optional commands/environment, readiness probes, CPU and memory limits |
| `seed` | Commands that populate fresh dependency data for this simulation |
| `start`, `readiness` | Optional application background command and readiness probes |
| `check` | The reproduction check, run exactly once after setup is ready |
| `protected` | Source-root-relative paths or glob patterns for checks/configuration. Known test and build configuration paths are also protected. |
| `environment`, `user` | Synthetic test settings and an explicit non-root numeric UID:GID, default `10001:10001` |
| `limits` | Per-application memory/CPU, total job timeout, and captured-output quota |
| `install_network` | Default false. True explicitly permits general outbound connectivity during dependency installation only. It is not a domain allowlist. |

The obsolete `editable` and `clue_kind` fields are no longer accepted. Remove them from older profiles, then validate the profile and review its new approval digest. New discovery drafts and the reference profile contain only simulation settings.

Commands are objects such as `{"argv": ["python", "check.py"], "directory": ".", "timeout": 30}`. Commands use argument arrays, not a host shell. An explicitly reviewed interpreter command may contain a script. Command directories are relative to `application_dir`; service probes run at the service container's `/`. Probe timeouts include retries.

The profile application image must provide `sh`, `sleep`, `sha256sum`, the required toolchains, and compatible filesystem ownership. Git is not needed for patching because patches are never applied; the legacy repository flow still needs Git to clone. The runner verifies required utility/check executables but does not certify that declared runtime versions match installed tools. Official service images that require root at startup need a compatible non-root variant; the runner does not silently elevate them. Source files are copied with deterministic non-executable permissions; invoke script interpreters explicitly or use an approved install command to restore wrapper permissions.

Service example (replace the image and command placeholders with reviewed values):

```json
{
  "name": "database",
  "image": "organisation/nonroot-database:1.0",
  "user": "10001:10001",
  "environment": { "DATABASE_NAME": "synthetic_test" },
  "readiness": { "argv": ["database-healthcheck"], "timeout": 30 },
  "memory_mb": 512,
  "cpus": 0.5
}
```

The application reaches this service by the hostname `database`. This is a format example, not an included database image or a claim about a specific product's compatibility.

### Execution and evidence

1. Validate the profile, source snapshot, approval and protected paths.
2. Resolve reviewed image tags to immutable local image IDs; missing images may be pulled.
3. Copy source into an installation container without host mounts, run approved installation commands, and capture a job-local prepared image.
4. Create fresh service containers on a private, internal network; wait for readiness, build, seed data and check the issue.
5. Record whether the issue was reproduced and stop. There is no fix or retest stage.
6. Collect application/service diagnostics and remove owned containers, anonymous volumes, networks and prepared images. Shared base images remain cached.

Each job receives fresh application and service containers. Mutable service data, running processes and dependency volumes are not shared across jobs. There is no cross-project dependency cache. Startup and seed commands must recreate any required failure conditions. A single check cannot establish a statistical performance or concurrency result.

The profile workflow records requests (environment values redacted), source/profile hashes, image IDs, command/check logs, step timings, service logs, container states, cleanup status, and machine-readable plus human-readable reports in a unique directory under `reports/`. Logs below the configured capture quota are retained without the legacy tail truncation. Exceeding the check quota produces `output_limit`, not a reproduction verdict. Background container logs rotate with bounded storage and are diagnostic, not the sole evidence of reproduction.

Diagnostics are attempted before containers are removed, including setup failures, timeouts and cancellation. Each final log/state capture has a separate 256 KiB and 10-second limit so exhausting the main budget does not prevent all diagnostics. Missing or partial diagnostic captures are listed in `diagnostics.json`; cleanup still proceeds. Final diagnostics and cleanup can extend beyond the execution timeout.

Protected file contents are hashed before/after setup, builds and checks. Unexpected changes produce `integrity_failure`. The simulator never generates or applies source fixes. Approved install/build/seed commands may still write build outputs and test data inside the disposable sandbox; this is not a read-only filesystem. Review these commands to ensure they reproduce the original issue instead of altering it. This is not proof that arbitrary application code cannot influence a test runner; use reviewed images, checks and profiles.

Results include `reproduced`, `not_reproduced`, `setup_failure`, `integrity_failure`, `needs_information`, `needs_review`, `timeout`, `output_limit`, `cancelled`, and `cleanup_failure`. A `reproduced` result means the approved local check failed with the issue clue under the recorded conditions. It does not prove the real-world cause or claim that anything is fixed.

### No model required

Setup planning remains rule-based. No model is called to select files, propose commands, interpret the verdict, or generate a fix. Supply a completed, reviewed profile and an issue-specific check. An unfamiliar or incomplete setup requires team input, not a guessed configuration.

Never put production credentials in profiles or source snapshots. Common secret files are excluded, but filename filtering is not a complete secret scanner. Network access for image pulls, explicitly approved dependency installation, and the optional GitHub clone workflow remains separate from model access.

### Multiple jobs

```powershell
python -B -m platform submit-job --source verification --profile verification/profile.json --approval $review.approval --issue verification/issue.txt --clue "expected 11.06, got 11.05"
python -B -m platform work-jobs --workers 2 --memory-mb 2048 --cpus 2
python -B -m platform job-status
python -B -m platform cancel-job --id JOB_ID
python -B -m platform recover-job --id JOB_ID
```

Submission stores a durable job in `reports/jobs.sqlite3`. A worker checks source/profile approval again when claiming it. CPU and memory reservations include all declared services; running and cleanup-failed jobs retain their reservation. Jobs that do not fit stay queued. Budgets cover these jobs, not unrelated Docker workloads or image-pull disk usage. Run workers against one local database with the same host budgets. SQLite is not a distributed queue; keep its database on local, non-synchronised storage with `--database` if the workspace is on OneDrive or a network drive.

Workers drain available jobs and exit. Cancellation collects available diagnostics and removes resources through normal cleanup. After a worker crash, `recover-job` refuses a recently active heartbeat, then removes only resources labelled with that job's ID and marks it `interrupted`. Recovery does not rerun the simulation. Do not use the legacy global `cleanup` command while any new or legacy run is active. Access control for different organisation users and a web/API submission service are not provided by this local CLI.

### Validation and limits

Run the simulator's tests and save a combined report:

```powershell
python -B -m platform test
python -B -m platform test --docker
```

The first command skips Docker integration tests; the second enables them. Build the reference image with `python -B -m platform verify-reference` before running with `--docker`. Each invocation saves `report.html`, `summary.md`, `result.json`, and the complete test-runner stdout/stderr in `test.log` under a unique `reports/tests-<timestamp>-<suffix>/` folder. This is separate from application simulation reports.

The suite report includes per-test outcomes and durations, pass/fail/error/skip counts, failure traces, expected failures and unexpected successes. Skipped tests are explicitly unverified. An empty test selection is `no_tests`, not a pass. Counts are per test case, with failed subtests grouped under their parent. Exit code 0 means the selected suite passed (possibly with skips); failures, interruptions and empty selection return 1. Use `--pattern test_reports.py` for a targeted saved run or `--reports PATH` for another output directory.

The original `python -B -m unittest discover -v` command still works, but does not itself produce the combined report. Temporary fixture reports may be cleaned up by tests; the combined test log remains. The test log is a literal console capture, so test code must not print production secrets.

The Docker tests use the built reference image and cover concurrent Python/shell reproductions, a local HTTP dependency, seed data, startup/readiness, source preservation, timeout/output limits, collected logs and cleanup. Tests also verify that no model calls or patch stages occur and that old fix jobs/flags are rejected. Other language adapters produce reviewable suggestions; their full toolchains and database/emulator products require their own compatibility tests.

Linux Docker-compatible workloads are the current execution boundary. Source links/junctions, special files, files over 8 MiB, source snapshots over 64 MiB or 10,000 files, privileged containers, host mounts, Windows containers, production identities and cloud-only behavior are not silently supported. Exclusions and bounds are defined in `platform/discovery.py` and `platform/profile.py`. Provide a smaller exported application or a reviewed compatible image rather than bypassing these restrictions.

Use a dedicated Docker host for untrusted organisation workloads. Containers share a kernel and are not a complete security boundary against hostile code. Workers need Docker authority; application/service containers never receive the Docker socket. Review dependency-install network access carefully, and use OS-level disk quotas and external host monitoring for production operation.

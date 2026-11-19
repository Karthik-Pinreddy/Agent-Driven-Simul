# Problem statement: sandboxed environment generation

Working draft. This file was written while the simulator was being designed. It is not an approved specification. The running behavior is in [README.md](README.md) and [environment-setup-flow.md](environment-setup-flow.md). Where this draft differs from the code, the code is what runs today.

## Intended outcome

Build a sandbox that can analyze one or more uploaded ZIP files or repositories, decide which services can be simulated, collect only the missing inputs, generate a setup plan, and create that environment after a person approves the summary.

### 1. Project Analysis

- The agent should analyze the uploaded ZIP files or repositories.
- Identify the project structure, execution flow, and dependencies between multiple folders or repositories.
- Understand how different services interact and communicate with each other.

### 2. Service and Runtime Identification

- Identify all services required to run the project.
- Determine which services can be simulated within the sandbox and which require external inputs.
- Identify the required runtime versions and configurations.
- If the agent cannot determine certain values or configurations, it should request them from the user.

### 3. Configuration and Input Collection

Currently, we have two JSON files:

- **JSON 1:** Read-only project analysis data.
- **JSON 2:** Editable configuration JSON where users can provide or modify the required inputs.

The intended rule is to ask only for inputs that cannot be determined from the source or supplied by a simulated service. The current code is narrower than "every unknown value": JSON 2 asks for an exact environment or secret-map name when the sandbox cannot simulate that service, plus a runtime version when the source does not state one. A JSON field, a commented-out read, a test-only name, or an indirect `os.getenv(variable)` is not a question. After those values are submitted, the user can generate the setup plan.

### 4. Setup Plan Generation

This is one of the most critical stages.

The agent must generate a comprehensive setup plan by identifying:

- All services that need to be created from scratch.
- Required runtimes, dependencies, and configurations.
- Service-to-service connections and communication flows.
- Infrastructure and resources required to build a functional sandbox environment.

Once generated, the system should display a summary of everything that will be created.

### 5. Environment Creation

- The user reviews the generated setup plan and its summary.
- Once approved, the user proceeds with environment creation.
- The platform creates and configures the sandbox environment according to the approved plan.
- The platform must not invent a different start command, package list, or service.
- This draft also said that a creation failure should go back to the agent for a revised plan. That revision loop is not in the current portal. A failure is recorded with its log. The operator reviews the log and can request resolution or generate the plan again.

The intended result is a prepared environment for the uploaded project. A prepared environment is not proof that the application works.

## External identity

`DefaultAzureCredential` is an example of an external sign-in, not a special case for one uploaded project. It tries environment credentials, workload identity, managed identity, a saved token cache, editor or CLI logins, and an interactive browser login. A sandbox container does not have those sign-in methods. The platform must not invent a tenant, client ID, or token. JSON 2 can ask for those values only when the program actually reads them and the team has real values to enter. Supplying them does not create a local copy of the external service.

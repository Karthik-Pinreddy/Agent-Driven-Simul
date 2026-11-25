"""Blueprint: the structured, provider-neutral description of a Copilot Studio agent.

Everything the runtime, the mock generator and the reports consume is derived from this
model. Nothing in here is specific to one exported agent.
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Any


@dataclass
class Provenance:
    source: str          # "solution" (parsed from export), "assumed" (simulator default), "team" (supplied later)
    file: str = ""       # export-relative path the item came from
    note: str = ""


@dataclass
class Trigger:
    kind: str                                  # OnRecognizedIntent, OnConversationStart, OnUnknownIntent, OnRedirect, OnActivity, ...
    id: str = "main"
    display_name: str = ""
    trigger_queries: list[str] = field(default_factory=list)
    condition: str | None = None               # Power Fx, OnActivity only
    activity_type: str | None = None           # OnActivity only
    priority: int | None = None
    include_in_on_select_intent: bool = True


@dataclass
class Topic:
    id: str                                    # schema name, e.g. prefix_Agent.topic.Greeting
    name: str
    trigger: Trigger
    actions: list[dict[str, Any]]              # raw YAML action nodes, interpreted by the dialog engine
    model_description: str = ""
    input_type: dict[str, Any] = field(default_factory=dict)
    output_type: dict[str, Any] = field(default_factory=dict)
    node_kinds: list[str] = field(default_factory=list)
    provenance: Provenance = field(default_factory=lambda: Provenance("solution"))


@dataclass
class ToolInput:
    name: str
    display_name: str = ""
    description: str = ""
    type: str = "string"


@dataclass
class Tool:
    """Something the orchestrator or a topic can call: a flow, an MCP server, a connector, a prompt."""
    id: str
    name: str
    kind: str                                  # WorkflowTool | TaskDialog(flow) | McpTool | ConnectorTool | PromptTool
    description: str = ""
    flow_id: str | None = None
    ai_model_id: str | None = None
    connector_id: str | None = None
    operation_id: str | None = None
    inputs: list[ToolInput] = field(default_factory=list)
    outputs: list[ToolInput] = field(default_factory=list)
    provenance: Provenance = field(default_factory=lambda: Provenance("solution"))


@dataclass
class HttpCall:
    """One outbound HTTP call made by a flow action."""
    flow_id: str
    action_name: str
    method: str
    url_template: str                          # raw, with @{...} expressions
    host: str                                  # resolved host or "<param:NAME>" when the base comes from a parameter
    path_template: str                         # path with expression placeholders replaced by {expr}
    headers: dict[str, Any] = field(default_factory=dict)
    body: Any = None
    response_schema: dict[str, Any] | None = None     # JSON schema from a ParseJson that consumes this body
    response_paths: list[str] = field(default_factory=list)  # field paths read via body('X')?['a']?['b']


@dataclass
class PromptCall:
    flow_id: str
    action_name: str
    ai_model_id: str
    input_bindings: dict[str, Any]


@dataclass
class Flow:
    id: str
    name: str
    trigger_kind: str                          # Skills | Http | Manual | ...
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]              # merged shape of Response action bodies
    definition: dict[str, Any]                 # full Logic Apps definition (actions, triggers)
    parameters: list[str]                      # parameter names used (environment variables)
    http_calls: list[HttpCall] = field(default_factory=list)
    prompt_calls: list[PromptCall] = field(default_factory=list)
    connection_references: list[str] = field(default_factory=list)
    file: str = ""


@dataclass
class PromptSegment:
    type: str                                  # literal | inputVariable | data
    text: str = ""
    id: str = ""


@dataclass
class Prompt:
    """An AI Builder custom prompt (Prompt builder)."""
    id: str
    name: str
    segments: list[PromptSegment]
    inputs: list[ToolInput]
    output_format: str                         # text | json
    model_type: str                            # Copilot Studio model id as exported, e.g. gpt-56-ceres
    temperature: float | None = None
    raw: dict[str, Any] = field(default_factory=dict)

    def template(self) -> str:
        return "".join(s.text if s.type == "literal" else "{{" + s.id + "}}" for s in self.segments)


@dataclass
class KnowledgeSource:
    id: str
    name: str
    kind: str                                  # file | sharepoint | website | dataverse | search | unknown
    description: str = ""
    file_name: str | None = None
    content_text: str | None = None            # extracted text for local retrieval


@dataclass
class EnvironmentVariable:
    name: str                                  # schema name, e.g. pc_EV_Azure_APIBaseURL
    display_name: str = ""
    type: str = "string"
    default_value: str | None = None
    current_value: str | None = None
    used_by_flows: list[str] = field(default_factory=list)


@dataclass
class Route:
    method: str
    path_pattern: str                          # regex-safe path with {name} placeholders
    sample_path: str
    response_schema: dict[str, Any] | None
    response_paths: list[str]
    callers: list[str]                         # flow:action


@dataclass
class Dependency:
    """An external system the agent talks to, grouped by host or base-URL parameter."""
    id: str                                    # slug
    name: str
    base: str                                  # host or <param:NAME>
    kind: str                                  # http | identity | ai_builder | mcp | connector | knowledge
    routes: list[Route] = field(default_factory=list)
    callers: list[str] = field(default_factory=list)
    mockable: bool = True
    note: str = ""


@dataclass
class AgentSettings:
    schema_name: str
    name: str
    instructions: str = ""
    response_instructions: str = ""
    orchestration: str = "generative"          # generative | classic
    model_hint: str = ""                       # GPT41, Auto, ...
    authentication_mode: str = "none"
    conversation_starters: list[dict[str, str]] = field(default_factory=list)
    capabilities: dict[str, Any] = field(default_factory=dict)
    channels: list[str] = field(default_factory=list)
    language: str = "1033"


@dataclass
class Blueprint:
    agent: AgentSettings
    topics: list[Topic] = field(default_factory=list)
    tools: list[Tool] = field(default_factory=list)
    flows: list[Flow] = field(default_factory=list)
    prompts: list[Prompt] = field(default_factory=list)
    knowledge: list[KnowledgeSource] = field(default_factory=list)
    environment_variables: list[EnvironmentVariable] = field(default_factory=list)
    connection_references: list[dict[str, str]] = field(default_factory=list)
    dependencies: list[Dependency] = field(default_factory=list)
    assumptions: list[str] = field(default_factory=list)
    limitations: list[str] = field(default_factory=list)
    source_files: list[str] = field(default_factory=list)

    # --- lookups -------------------------------------------------------------
    def topic(self, topic_id: str) -> Topic | None:
        for t in self.topics:
            if t.id == topic_id or t.id.endswith("." + topic_id) or t.name == topic_id:
                return t
        return None

    def flow(self, flow_id: str) -> Flow | None:
        fid = flow_id.lower().strip("{}")
        for f in self.flows:
            if f.id.lower() == fid:
                return f
        return None

    def prompt(self, model_id: str) -> Prompt | None:
        mid = model_id.lower().strip("{}")
        for p in self.prompts:
            if p.id.lower() == mid:
                return p
        return None

    def tool(self, tool_id: str) -> Tool | None:
        for t in self.tools:
            if t.id == tool_id or t.name == tool_id:
                return t
        return None

    def env_var(self, name: str) -> EnvironmentVariable | None:
        n = name.lower()
        for v in self.environment_variables:
            if v.name.lower() == n or v.display_name.lower() == n or v.name.lower().endswith("_" + n):
                return v
        return None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def models_in_use(self) -> dict[str, list[str]]:
        """Copilot Studio model ids → where they are used. Drives the model-comparison bench."""
        out: dict[str, list[str]] = {}
        if self.agent.model_hint:
            out.setdefault(self.agent.model_hint, []).append("agent:orchestration")
        for p in self.prompts:
            out.setdefault(p.model_type or "unknown", []).append(f"prompt:{p.name}")
        return out

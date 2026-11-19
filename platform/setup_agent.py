"""Model loop. Implementation is split under platform.agent."""

from platform.agent.instructions import INSTRUCTIONS
from platform.agent.settings import AgentSettings, agent_status, _sanitize, _json_text, _source_page, _source_priority
from platform.agent.tools import RepositoryTools, _tool, _strict_schema, _findings_schema, _dependency_inputs, _one_requirement, _findings_arguments, _analysis_payload, _keep_external, _retain_unknown, _merge_reassessment, analysis_tools, _checkpoint, _discard_superseded_drafts, _retry_delay
from platform.agent.loop import _request_completion, _PLANNING_TOOLS, _planning_paths, _unread_snapshots, analyze

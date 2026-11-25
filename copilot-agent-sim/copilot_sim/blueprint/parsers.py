"""Parsers for the bot, its components (topics, tools, knowledge), flows and customizations."""
from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from typing import Any

import yaml

from .loader import text
from .model import (AgentSettings, EnvironmentVariable, Flow, HttpCall, KnowledgeSource, Prompt,
                    PromptCall, PromptSegment, Provenance, Tool, ToolInput, Topic, Trigger)

AUTH_MODES = {"0": "none", "1": "manual", "2": "integrated"}


def _yaml(src: str) -> Any:
    try:
        return yaml.safe_load(src)
    except yaml.YAMLError:
        return None


def _xml(src: str) -> ET.Element | None:
    try:
        return ET.fromstring(src)
    except ET.ParseError:
        return None


def _child_text(el: ET.Element | None, tag: str, default: str = "") -> str:
    if el is None:
        return default
    c = el.find(tag)
    return (c.text or default) if c is not None else default


# --------------------------------------------------------------------------- agent

def parse_agent(files: dict[str, bytes]) -> AgentSettings:
    bot_xml = next((k for k in files if k.startswith("bots/") and k.endswith("/bot.xml")), None)
    schema = bot_xml.split("/")[1] if bot_xml else "agent"
    settings = AgentSettings(schema_name=schema, name=schema)
    if bot_xml:
        root = _xml(text(files, bot_xml))
        if root is not None:
            settings.schema_name = root.get("schemaname", schema)
            settings.name = _child_text(root, "name", schema)
            settings.authentication_mode = AUTH_MODES.get(_child_text(root, "authenticationmode", "0"), "none")
            settings.language = _child_text(root, "language", "1033")
    cfg_path = bot_xml.replace("bot.xml", "configuration.json") if bot_xml else None
    if cfg_path and cfg_path in files:
        try:
            cfg = json.loads(text(files, cfg_path))
        except json.JSONDecodeError:
            cfg = {}
        settings.channels = [c.get("channelId", "") for c in cfg.get("channels", []) if isinstance(c, dict)]
        agent = cfg.get("agentSettings") or {}
        segs = ((agent.get("instructions") or {}).get("segments")) or []
        inst = "".join(s.get("value", "") for s in segs if isinstance(s, dict))
        if inst:
            settings.instructions = inst.strip()
        model = agent.get("model") or {}
        if model.get("series"):
            settings.model_hint = str(model["series"])
        if agent.get("web"):
            settings.capabilities["webSearch"] = bool(agent["web"].get("enableWebSearch"))
    gpt = next((k for k in files if ".gpt." in k and k.endswith("/data")), None)
    if gpt:
        meta = _yaml(text(files, gpt)) or {}
        if isinstance(meta, dict):
            settings.instructions = (meta.get("instructions") or settings.instructions or "").strip()
            settings.response_instructions = (meta.get("responseInstructions") or "") or ""
            settings.conversation_starters = [
                {"title": str(s.get("title", "")), "text": str(s.get("text", ""))}
                for s in (meta.get("conversationStarters") or []) if isinstance(s, dict)]
            caps = meta.get("gptCapabilities") or {}
            settings.capabilities.update({k: v for k, v in caps.items()})
            hint = (((meta.get("aISettings") or {}).get("model") or {}).get("modelNameHint"))
            if hint:
                settings.model_hint = str(hint)
            if meta.get("displayName"):
                settings.name = meta["displayName"]
    settings.orchestration = "generative" if (settings.instructions or settings.model_hint) else "classic"
    return settings


# --------------------------------------------------------------------------- components

def _component_dirs(files: dict[str, bytes]) -> dict[str, dict[str, str]]:
    """botcomponents/<schema>/{data,botcomponent.xml} grouped by schema name."""
    out: dict[str, dict[str, str]] = {}
    for k in files:
        if not k.startswith("botcomponents/"):
            continue
        parts = k.split("/")
        if len(parts) < 3:
            continue
        out.setdefault(parts[1], {})[ "/".join(parts[2:]) ] = k
    return out


def _component_meta(files, paths) -> tuple[str, str]:
    """(name, description) from botcomponent.xml."""
    xml_path = paths.get("botcomponent.xml")
    if not xml_path:
        return "", ""
    root = _xml(text(files, xml_path))
    return _child_text(root, "name"), _child_text(root, "description")


def _collect_kinds(node: Any, acc: list[str]) -> None:
    if isinstance(node, dict):
        if isinstance(node.get("kind"), str):
            acc.append(node["kind"])
        for v in node.values():
            _collect_kinds(v, acc)
    elif isinstance(node, list):
        for v in node:
            _collect_kinds(v, acc)


def parse_components(files: dict[str, bytes]) -> tuple[list[Topic], list[Tool], list[KnowledgeSource], list[str]]:
    topics: list[Topic] = []
    tools: list[Tool] = []
    knowledge: list[KnowledgeSource] = []
    notes: list[str] = []
    for schema, paths in sorted(_component_dirs(files).items()):
        data_path = paths.get("data")
        name, description = _component_meta(files, paths)
        doc = _yaml(text(files, data_path)) if data_path else None
        kind = doc.get("kind") if isinstance(doc, dict) else None
        short = schema.split(".")[-1]
        if kind == "AdaptiveDialog":
            begin = doc.get("beginDialog") or {}
            intent = begin.get("intent") or {}
            trig = Trigger(
                kind=begin.get("kind", "OnRedirect"), id=str(begin.get("id", "main")),
                display_name=(intent.get("displayName") if isinstance(intent, dict) else "") or name or short,
                trigger_queries=[str(q) for q in (intent.get("triggerQueries") or [])] if isinstance(intent, dict) else [],
                condition=begin.get("condition"), activity_type=begin.get("type"), priority=begin.get("priority"),
                include_in_on_select_intent=bool(intent.get("includeInOnSelectIntent", True)) if isinstance(intent, dict) else True)
            kinds: list[str] = []
            _collect_kinds(begin.get("actions") or [], kinds)
            topics.append(Topic(
                id=schema, name=name or short, trigger=trig, actions=begin.get("actions") or [],
                model_description=doc.get("modelDescription") or description or "",
                input_type=doc.get("inputType") or {}, output_type=doc.get("outputType") or {},
                node_kinds=sorted(set(kinds)), provenance=Provenance("solution", data_path or "")))
        elif kind == "TaskDialog":
            action = doc.get("action") or {}
            tools.append(Tool(
                id=schema, name=name or short, kind="TaskDialog", description=description,
                flow_id=str(action.get("flowId")) if action.get("flowId") else None,
                outputs=[ToolInput(name=o.get("propertyName", "")) for o in (doc.get("outputs") or []) if isinstance(o, dict)],
                provenance=Provenance("solution", data_path or "")))
        elif kind == "WorkflowTool":
            tools.append(Tool(
                id=schema, name=name or short, kind="WorkflowTool", description=description,
                flow_id=str(doc.get("workflowId")) if doc.get("workflowId") else None,
                inputs=[ToolInput(i.get("name", ""), i.get("displayName", ""), i.get("description", "")) for i in (doc.get("toolInputs") or [])],
                outputs=[ToolInput(o.get("name", ""), o.get("displayName", ""), o.get("description", "")) for o in (doc.get("toolOutputs") or [])],
                provenance=Provenance("solution", data_path or "")))
        elif kind == "McpTool":
            tools.append(Tool(
                id=schema, name=name or short, kind="McpTool", description=description or f"MCP server {doc.get('operationId', '')}",
                connector_id=doc.get("connectorId"), operation_id=doc.get("operationId"),
                provenance=Provenance("solution", data_path or "")))
        elif kind in ("ConnectorTool", "ConnectorAction", "OpenApiTool"):
            tools.append(Tool(
                id=schema, name=name or short, kind="ConnectorTool", description=description,
                connector_id=doc.get("connectorId"), operation_id=doc.get("operationId"),
                provenance=Provenance("solution", data_path or "")))
        elif kind in ("PromptTool", "AIBuilderTool"):
            tools.append(Tool(id=schema, name=name or short, kind="PromptTool", description=description,
                              ai_model_id=str(doc.get("aIModelId") or doc.get("modelId") or ""),
                              provenance=Provenance("solution", data_path or "")))
        elif ".file." in schema or kind in ("FileKnowledgeSource", "SharePointKnowledgeSource", "WebsiteKnowledgeSource", "DataverseKnowledgeSource"):
            file_name = None
            content_text = None
            xml_path = paths.get("botcomponent.xml")
            if xml_path:
                root = _xml(text(files, xml_path))
                fd = root.find("filedata") if root is not None else None
                if fd is not None and fd.text:
                    file_name = fd.text.strip()
            for rel, full in paths.items():
                if rel.startswith("filedata/"):
                    content_text = extract_text(full, files[full])
                    file_name = file_name or rel.split("/", 1)[1]
            knowledge.append(KnowledgeSource(
                id=schema, name=name or file_name or short,
                kind="file" if ".file." in schema else (kind or "unknown").replace("KnowledgeSource", "").lower(),
                description=description, file_name=file_name, content_text=content_text))
        elif kind in ("IQCapability",):
            notes.append(f"Work IQ capability '{doc.get('capability')}' ({doc.get('access')}) requires Microsoft 365 Copilot; "
                         "simulated as a tool that returns canned data.")
            tools.append(Tool(id=schema, name=f"workiq_{doc.get('capability')}", kind="IQCapability",
                              description=f"Microsoft 365 {doc.get('capability')} data access ({doc.get('access')})",
                              provenance=Provenance("solution", data_path or "")))
        elif kind == "GptComponentMetadata" or ".gpt." in schema:
            continue
        elif kind in ("DefaultFeedbackCollection", "FeedbackCollection") or ".BotSettingsComponent." in schema:
            continue
        elif ".entity." in schema:
            continue
        elif kind:
            notes.append(f"Component {schema} of kind {kind} is not interpreted.")
    return topics, tools, knowledge, notes


def extract_text(path: str, data: bytes) -> str | None:
    lower = path.lower()
    try:
        if lower.endswith(".docx"):
            import io
            from docx import Document  # python-docx
            doc = Document(io.BytesIO(data))
            parts = [p.text for p in doc.paragraphs if p.text.strip()]
            for table in doc.tables:
                for row in table.rows:
                    parts.append(" | ".join(c.text.strip() for c in row.cells))
            return "\n".join(parts)
        if lower.endswith((".txt", ".md", ".csv", ".json", ".html", ".htm")):
            return data.decode("utf-8", errors="replace")
    except Exception:  # noqa: BLE001 - knowledge extraction is best effort
        return None
    return None


# --------------------------------------------------------------------------- flows

_PARAM_RE = re.compile(r"parameters\('([^']+)'\)")
_BODY_PATH_RE = re.compile(r"(?:body|outputs)\('([^']+)'\)((?:\?\[(?:'[^']*'|\d+)\]|\['[^']*'\]|\[\d+\])+)?(?:\?\[\'body\'\])?")
_SEGMENT_RE = re.compile(r"\?\[(?:'([^']*)'|(\d+))\]|\['([^']*)'\]|\[(\d+)\]")
_EXPR_RE = re.compile(r"@\{(.*?)\}", re.S)


def _walk_actions(actions: dict[str, Any], visit) -> None:
    for name, action in (actions or {}).items():
        if not isinstance(action, dict):
            continue
        visit(name, action)
        for key in ("actions", "else"):
            sub = action.get(key)
            if isinstance(sub, dict):
                _walk_actions(sub.get("actions", sub) if key == "else" else sub, visit)
        cases = action.get("cases")
        if isinstance(cases, dict):
            for case in cases.values():
                if isinstance(case, dict):
                    _walk_actions(case.get("actions", {}), visit)
        default = action.get("default")
        if isinstance(default, dict):
            _walk_actions(default.get("actions", {}), visit)


def _split_url(url: str) -> tuple[str, str]:
    """Return (host-or-param, path_template) for a raw action URL."""
    m = re.match(r"^\s*@\{parameters\('([^']+)'\)\}(.*)$", url, re.S)
    if m:
        return f"<param:{m.group(1).split(' (')[0]}>", _placeholders(m.group(2))
    m = re.match(r"^\s*https?://([^/@]+)(/.*)?$", url, re.S)
    if m:
        return m.group(1), _placeholders(m.group(2) or "/")
    m = re.match(r"^\s*https?://(@\{[^}]*\})(/.*)?$", url, re.S)
    if m:
        return "<dynamic-host>", _placeholders(m.group(2) or "/")
    return "<unknown>", _placeholders(url)


def _placeholders(path: str) -> str:
    path = _EXPR_RE.sub(lambda m: "{" + _short_expr(m.group(1)) + "}", path)
    return path.split("?", 1)[0] or "/"


def _short_expr(expr: str) -> str:
    expr = expr.strip()
    m = _PARAM_RE.search(expr)
    if m:
        return m.group(1).split(" (")[0]
    m = re.search(r"triggerBody\(\)\??\['([^']+)'\]", expr)
    if m:
        return m.group(1)
    m = re.search(r"variables\('([^']+)'\)", expr)
    if m:
        return m.group(1)
    m = re.search(r"outputs\('([^']+)'\)", expr)
    if m:
        return m.group(1)
    return re.sub(r"[^A-Za-z0-9_]+", "_", expr)[:30].strip("_") or "value"


def _collect_body_paths(definition: dict[str, Any]) -> dict[str, set[str]]:
    """action name → set of JSON paths read from its body/outputs anywhere in the flow."""
    paths: dict[str, set[str]] = {}
    blob = json.dumps(definition)
    for m in _BODY_PATH_RE.finditer(blob):
        name, segs = m.group(1), m.group(2) or ""
        parts = []
        for s in _SEGMENT_RE.finditer(segs):
            key = s.group(1) or s.group(3)
            idx = s.group(2) or s.group(4)
            parts.append(key if key is not None else f"[{idx}]")
        if parts and parts[0] == "body":
            parts = parts[1:]
        if parts:
            paths.setdefault(name, set()).add(".".join(parts))
    return paths


def _response_shape(definition: dict[str, Any]) -> dict[str, Any]:
    shape: dict[str, Any] = {}

    def visit(name, action):
        if action.get("type") == "Response":
            body = (action.get("inputs") or {}).get("body")
            if isinstance(body, dict):
                for k, v in body.items():
                    shape.setdefault(k, "expression" if isinstance(v, str) and v.startswith("@") else type(v).__name__)
            schema = (action.get("inputs") or {}).get("schema")
            if isinstance(schema, dict):
                for k in (schema.get("properties") or {}):
                    shape.setdefault(k, (schema["properties"][k] or {}).get("type", "string"))
    _walk_actions(definition.get("actions", {}), visit)
    return shape


def parse_flows(files: dict[str, bytes]) -> list[Flow]:
    flows: list[Flow] = []
    for path in sorted(k for k in files if k.startswith("Workflows/") and k.endswith(".json")):
        try:
            doc = json.loads(text(files, path))
        except json.JSONDecodeError:
            continue
        props = doc.get("properties") or {}
        definition = props.get("definition") or {}
        file_name = path.rsplit("/", 1)[1][:-5]
        flow_id = file_name.rsplit("-", 5)[-5:]
        fid = "-".join(flow_id).lower() if len(flow_id) == 5 else file_name.lower()
        name = file_name[: -(len(fid) + 1)] if file_name.lower().endswith(fid) else file_name
        name = props.get("displayName") or name
        triggers = definition.get("triggers") or {}
        trigger = next(iter(triggers.values()), {}) if triggers else {}
        trigger_kind = trigger.get("kind") or trigger.get("type") or "Manual"
        input_schema = ((trigger.get("inputs") or {}).get("schema")) or {}
        params = sorted({m.group(1).split(" (")[0] for m in _PARAM_RE.finditer(json.dumps(definition)) if not m.group(1).startswith("$")})
        body_paths = _collect_body_paths(definition)
        parse_json_schema: dict[str, dict] = {}

        def pj(name, action):
            if action.get("type") == "ParseJson":
                content = str((action.get("inputs") or {}).get("content", ""))
                m = re.search(r"(?:body|outputs)\('([^']+)'\)", content)
                if m and isinstance((action.get("inputs") or {}).get("schema"), dict):
                    parse_json_schema[m.group(1)] = action["inputs"]["schema"]
                    # Fields read from the parsed output also describe the upstream response.
                    for p in body_paths.get(name, set()):
                        body_paths.setdefault(m.group(1), set()).add(p)
        _walk_actions(definition.get("actions", {}), pj)

        http_calls: list[HttpCall] = []
        prompt_calls: list[PromptCall] = []

        def visit(name, action):
            atype = action.get("type")
            inputs = action.get("inputs") or {}
            if atype == "Http":
                url = str(inputs.get("uri", ""))
                host, p = _split_url(url)
                http_calls.append(HttpCall(fid, name, str(inputs.get("method", "GET")).upper(), url, host, p,
                                           inputs.get("headers") or {}, inputs.get("body"),
                                           parse_json_schema.get(name), sorted(body_paths.get(name, set()))))
            elif atype == "OpenApiConnection":
                op = (inputs.get("host") or {}).get("operationId", "")
                pr = inputs.get("parameters") or {}
                if op == "InvokeHttp" or "request/url" in pr:
                    url = str(pr.get("request/url", ""))
                    host, p = _split_url(url)
                    http_calls.append(HttpCall(fid, name, str(pr.get("request/method", "GET")).upper(), url, host, p,
                                               pr.get("request/headers") or {}, pr.get("request/body"),
                                               parse_json_schema.get(name), sorted(body_paths.get(name, set()))))
                elif op.startswith("aibuilderpredict"):
                    model_id = str(pr.get("recordId") or pr.get("item/modelId") or pr.get("modelId") or "")
                    bindings = {k.rsplit("/", 1)[-1]: v for k, v in pr.items() if k.startswith("item/request")}
                    prompt_calls.append(PromptCall(fid, name, model_id.strip("{}").lower(), bindings))
                elif op:
                    # Any other connector operation (Outlook, Teams, Dataverse, ...) is an external call too.
                    api = str((inputs.get("host") or {}).get("apiId", "")).rsplit("/", 1)[-1] or "connector"
                    http_calls.append(HttpCall(fid, name, "POST", f"<connector:{api}>/{op}", f"<connector:{api}>", f"/{op}",
                                               {}, pr, parse_json_schema.get(name), sorted(body_paths.get(name, set()))))
        _walk_actions(definition.get("actions", {}), visit)

        flows.append(Flow(
            id=fid, name=name, trigger_kind=trigger_kind, input_schema=input_schema,
            output_schema=_response_shape(definition), definition=definition, parameters=params,
            http_calls=http_calls, prompt_calls=prompt_calls,
            connection_references=sorted((props.get("connectionReferences") or {}).keys()), file=path))
    return flows


# --------------------------------------------------------------------------- customizations

def parse_prompts(files: dict[str, bytes]) -> list[Prompt]:
    if "customizations.xml" not in files:
        return []
    root = _xml(text(files, "customizations.xml"))
    if root is None:
        return []
    prompts: list[Prompt] = []
    for model in root.iter("AIModel"):
        model_id = _child_text(model, "msdyn_aimodelid").strip("{}").lower()
        name = _child_text(model, "msdyn_name")
        active = _child_text(model, "msdyn_activerunconfigurationid").strip("{}").lower()
        chosen = None
        for cfg in model.iter("AIConfiguration"):
            custom = _child_text(cfg, "msdyn_customconfiguration")
            if not custom:
                continue
            cid = _child_text(cfg, "msdyn_aiconfigurationid").strip("{}").lower()
            if chosen is None or cid == active:
                chosen = custom
        if not chosen:
            continue
        try:
            cfg = json.loads(chosen)
        except json.JSONDecodeError:
            continue
        segments = [PromptSegment(type=s.get("type", "literal"), text=s.get("text", ""), id=s.get("id", ""))
                    for s in cfg.get("prompt", []) if isinstance(s, dict)]
        defs = cfg.get("definitions") or {}
        inputs = [ToolInput(i.get("id", ""), i.get("text", i.get("id", "")), "", i.get("type", "text")) for i in (defs.get("inputs") or [])]
        formats = ((defs.get("output") or {}).get("formats")) or ["text"]
        mp = cfg.get("modelParameters") or {}
        prompts.append(Prompt(
            id=model_id, name=name, segments=segments, inputs=inputs,
            output_format="json" if "json" in [f.lower() for f in formats] else "text",
            model_type=str(mp.get("modelType", "")), temperature=((mp.get("gptParameters") or {}).get("temperature")),
            raw={k: v for k, v in cfg.items() if k in ("version", "settings", "modelParameters")}))
    return prompts


def parse_environment_variables(files: dict[str, bytes], flows: list[Flow]) -> list[EnvironmentVariable]:
    out: dict[str, EnvironmentVariable] = {}
    for path in files:
        if path.startswith("environmentvariabledefinitions/") and path.endswith("environmentvariabledefinition.xml"):
            root = _xml(text(files, path))
            if root is None:
                continue
            schema = root.get("schemaname", path.split("/")[1])
            disp = root.find("displayname")
            display = disp.get("default", "") if disp is not None else ""
            prev = out.get(schema)
            out[schema] = EnvironmentVariable(name=schema, display_name=display or schema.split("_", 1)[-1],
                                              type=_child_text(root, "type", "string"), default_value=_child_text(root, "defaultvalue") or None,
                                              current_value=prev.current_value if prev else None)
        if path.startswith("environmentvariablevalues/") or path.endswith("environmentvariablevalues.json"):
            try:
                doc = json.loads(text(files, path))
            except json.JSONDecodeError:
                continue
            values = doc.get("environmentvariablevalues") if isinstance(doc, dict) else None
            entries = values.get("environmentvariablevalue", values) if isinstance(values, dict) else values
            if isinstance(entries, dict):
                entries = [entries]
            # The per-definition file sits next to its definition; the folder name is the schema name.
            folder_schema = path.split("/")[1] if path.startswith("environmentvariabledefinitions/") else None
            for v in entries or []:
                if not isinstance(v, dict):
                    continue
                name = v.get("schemaname") or v.get("environmentvariabledefinitionid.schemaname") or folder_schema
                if name:
                    out.setdefault(name, EnvironmentVariable(name=name, display_name=name)).current_value = v.get("value")
    for f in flows:
        for p in f.parameters:
            key = next((k for k, v in out.items() if v.display_name == p or k == p or k.endswith("_" + p)), None)
            if key is None:
                out[p] = EnvironmentVariable(name=p, display_name=p)
                key = p
            out[key].used_by_flows.append(f.name)
    return list(out.values())


def parse_connection_references(files: dict[str, bytes]) -> list[dict[str, str]]:
    if "customizations.xml" not in files:
        return []
    root = _xml(text(files, "customizations.xml"))
    refs = []
    for cr in root.iter("connectionreference") if root is not None else []:
        refs.append({"logical_name": cr.get("connectionreferencelogicalname", ""),
                     "connector": _child_text(cr, "connectorid").rsplit("/", 1)[-1],
                     "display_name": _child_text(cr, "connectionreferencedisplayname")})
    return refs

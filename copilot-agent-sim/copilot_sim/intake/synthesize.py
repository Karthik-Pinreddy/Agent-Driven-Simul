"""Synthesize a Copilot Studio-shaped export from an ArchitectureSpec.

The output is the same file layout a real export has (bot.xml, topic YAML, flow JSON, AI Builder prompts in
customizations.xml, environment variables), so the existing parser, mocks and runtime work unchanged and the
team can refine the generated artifacts in a format they already know.
"""
from __future__ import annotations

import json
import re
import uuid
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

import yaml

from .spec import slug

NS = uuid.UUID("6f1d4c4e-3a7a-4b1e-9f1e-2c9d8a7b6c5d")


def gid(*parts: str) -> str:
    return str(uuid.uuid5(NS, "|".join(parts)))


def synthesize_export(spec: dict[str, Any]) -> tuple[dict[str, bytes], list[str]]:
    """Return ({relative path: bytes}, assumptions added while synthesizing)."""
    added: list[str] = []
    agent = spec["agent"]
    schema = "sim_" + slug(agent["name"])[:40]
    files: dict[str, bytes] = {}

    env_vars = {s["name"]: _env_name(s["name"]) for s in spec["systems"] if s["kind"] not in ("knowledge", "channel", "model")}
    prompt_ids = {p["name"]: gid("prompt", p["name"]) for p in spec["prompts"]}
    flow_ids = {f["name"]: gid("flow", f["name"]) for f in spec["flows"]}

    instructions = agent.get("instructions") or _default_instructions(spec, added)
    files["solution.xml"] = _solution_xml(schema, agent["name"]).encode()
    files[f"bots/{schema}/bot.xml"] = _bot_xml(schema, agent).encode()
    files[f"bots/{schema}/configuration.json"] = json.dumps({
        "$kind": "BotConfiguration", "channels": [{"id": c, "channelId": c} for c in agent.get("channels", [])],
        "agentSettings": {"$kind": "AgentSettings", "model": {"$kind": "ModelConfig", "series": agent.get("model") or ""},
                          "instructions": {"$kind": "Instructions", "segments": [{"$kind": "StaticSegment", "value": instructions}]}}}, indent=1).encode()
    files[f"botcomponents/{schema}.gpt.default/data"] = yaml.safe_dump({
        "kind": "GptComponentMetadata", "displayName": agent["name"], "instructions": instructions,
        "conversationStarters": [{"title": "Hi", "text": "Hi"}, {"title": "Help", "text": "help"}],
        "aISettings": {"model": {"modelNameHint": agent.get("model") or ""}}}, sort_keys=False, allow_unicode=True, width=200).encode()
    files[f"botcomponents/{schema}.gpt.default/botcomponent.xml"] = _component_xml(f"{schema}.gpt.default", 15, agent["name"], agent.get("description", "")).encode()

    # --- flows -------------------------------------------------------------------------
    for f in spec["flows"]:
        definition = _flow_definition(f, spec, env_vars, prompt_ids, added)
        fid = flow_ids[f["name"]]
        files[f"Workflows/{slug(f['name'])}-{fid.upper()}.json"] = json.dumps({
            "properties": {"connectionReferences": {}, "displayName": f["name"], "definition": definition, "templateName": None}, "schemaVersion": "1.0.0.0"}, indent=1).encode()
        tool_schema = f"{schema}.tool.{slug(f['name'])}"
        files[f"botcomponents/{tool_schema}/data"] = yaml.safe_dump({
            "kind": "WorkflowTool", "workflowId": fid,
            "toolInputs": [{"name": i, "displayName": i, "description": f"{i} for {f['name']}"} for i in f["inputs"]],
            "toolOutputs": [{"name": o, "displayName": o} for o in f["outputs"]],
            "connectionProperties": {"$kind": "ConnectionProperties", "mode": "Invoker"}}, sort_keys=False, allow_unicode=True).encode()
        files[f"botcomponents/{tool_schema}/botcomponent.xml"] = _component_xml(tool_schema, 16, f["name"], f.get("description") or f"Flow {f['name']}" + (" (synthesized)" if f["provenance"] == "assumed" else "")).encode()

    # --- prompts -------------------------------------------------------------------------
    files["customizations.xml"] = _customizations_xml(spec, prompt_ids, added).encode()

    # --- topics ---------------------------------------------------------------------------
    topics = list(spec["topics"])
    for t in topics:
        if not t["trigger_phrases"]:
            t["trigger_phrases"] = _phrases(t["name"], t.get("description", ""))
            added.append(f"Trigger phrases for topic '{t['name']}' were generated from its name.")
    for t in topics:
        tschema = f"{schema}.topic.{slug(t['name'])}"
        files[f"botcomponents/{tschema}/data"] = yaml.safe_dump(_topic_yaml(t, spec, flow_ids, prompt_ids, added), sort_keys=False, allow_unicode=True, width=200).encode()
        files[f"botcomponents/{tschema}/botcomponent.xml"] = _component_xml(tschema, 9, t["name"], t.get("description", "")).encode()
    for name, doc in _system_topics(spec, added).items():
        tschema = f"{schema}.topic.{slug(name)}"
        files[f"botcomponents/{tschema}/data"] = yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, width=200).encode()
        files[f"botcomponents/{tschema}/botcomponent.xml"] = _component_xml(tschema, 9, name, "System topic (synthesized)").encode()

    # --- knowledge ------------------------------------------------------------------------
    for k in spec["knowledge"]:
        kschema = f"{schema}.file.{slug(k['name'])}"
        files[f"botcomponents/{kschema}/botcomponent.xml"] = (
            f'<botcomponent schemaname="{escape(kschema)}">\n  <componenttype>14</componenttype>\n  <description>{escape(k.get("description") or k["name"])}</description>\n'
            f'  <name>{escape(k["name"])}</name>\n  <parentbotid><schemaname>{schema}</schemaname></parentbotid>\n</botcomponent>\n').encode()
        added.append(f"Knowledge source '{k['name']}' is declared but has no content in the diagram; drop documents into knowledge/ to ground answers.")

    # --- environment variables --------------------------------------------------------------
    for sys_name, ev in env_vars.items():
        files[f"environmentvariabledefinitions/{ev}/environmentvariabledefinition.xml"] = (
            f'<environmentvariabledefinition schemaname="{ev}">\n  <displayname default="{ev}"><label description="{ev}" languagecode="1033" /></displayname>\n'
            f'  <isrequired>0</isrequired>\n  <secretstore>0</secretstore>\n  <type>100000000</type>\n</environmentvariabledefinition>\n').encode()
    return files, added


def write_export_dir(files: dict[str, bytes], out_dir: Path) -> None:
    for rel, data in files.items():
        p = out_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)


# --------------------------------------------------------------------------- pieces

def _env_name(system: str) -> str:
    return "EV_" + slug(system)[:40] + "_BaseURL"


def _default_instructions(spec: dict[str, Any], added: list[str]) -> str:
    a = spec["agent"]
    lines = [f"You are {a['name']}." + (f" {a['description']}" if a.get("description") else "")]
    if spec["topics"]:
        lines.append("You can help with: " + "; ".join(t["name"] for t in spec["topics"]) + ".")
    if spec["flows"]:
        lines.append("Use the available tools when the user needs data or an action: " + "; ".join(f"{f['name']} ({f.get('description') or ', '.join(c['system'] for c in f['calls']) or 'action'})" for f in spec["flows"]) + ".")
    if spec["knowledge"]:
        lines.append("Answer policy and how-to questions from the knowledge sources and cite them.")
    lines.append("Ask for missing information before calling a tool. Do not invent data.")
    added.append("Agent instructions were synthesized from the diagram; replace them with the real instructions when available.")
    return "\n".join(lines)


def _solution_xml(schema: str, name: str) -> str:
    return (f'<ImportExportXml version="9.2" SolutionPackageVersion="9.2" languagecode="1033" generatedBy="copilot-agent-sim">\n'
            f'  <SolutionManifest>\n    <UniqueName>{schema}</UniqueName>\n    <LocalizedNames><LocalizedName description="{escape(name)}" languagecode="1033" /></LocalizedNames>\n'
            f'    <Version>1.0.0.0</Version>\n    <Managed>0</Managed>\n  </SolutionManifest>\n</ImportExportXml>\n')


def _bot_xml(schema: str, agent: dict[str, Any]) -> str:
    mode = {"none": 0, "manual": 1, "integrated": 2}.get(agent.get("authentication", "none"), 0)
    return (f'<bot schemaname="{schema}">\n  <authenticationmode>{mode}</authenticationmode>\n  <language>1033</language>\n'
            f'  <name>{escape(agent["name"])}</name>\n  <runtimeprovider>0</runtimeprovider>\n  <template>default-2.1.0</template>\n</bot>\n')


def _component_xml(schema: str, ctype: int, name: str, description: str) -> str:
    return (f'<botcomponent schemaname="{escape(schema)}">\n  <componenttype>{ctype}</componenttype>\n  <description>{escape(description or "")}</description>\n'
            f'  <name>{escape(name)}</name>\n</botcomponent>\n')


def _phrases(name: str, description: str) -> list[str]:
    base = re.sub(r"[_\-]+", " ", name).strip()
    low = base.lower()
    phrases = [low, f"I need help with {low}", f"help me with {low}", f"{low} question", f"can you {low}"]
    words = [w for w in re.findall(r"[a-z]+", low) if len(w) > 3]
    if words:
        phrases.append(" ".join(words[:2]))
    if description:
        phrases.append(description.strip().rstrip(".")[:80].lower())
    return list(dict.fromkeys(p for p in phrases if p))


def _flow_definition(f: dict[str, Any], spec: dict[str, Any], env_vars: dict[str, str], prompt_ids: dict[str, str], added: list[str]) -> dict[str, Any]:
    # Path placeholders like /employee/{email} become flow inputs of the same name so topics can bind them sensibly.
    for call in f["calls"]:
        for ph in re.findall(r"\{([^}]+)\}", call.get("path") or ""):
            name = slug(ph)
            if name not in f["inputs"]:
                f["inputs"].append(name)
                added.append(f"Flow '{f['name']}' gained input '{name}' from the path placeholder {{{ph}}}.")
    inputs = f["inputs"]
    first = inputs[0]
    actions: dict[str, Any] = {}
    prev: str | None = None
    params: dict[str, Any] = {"$authentication": {"defaultValue": {}, "type": "SecureObject"}}
    body_refs: dict[str, str] = {}      # output name (lower) → expression
    kinds = {s["name"]: s["kind"] for s in spec["systems"]}
    # Identity (token) calls run first so later calls can carry the bearer token, like real flows do.
    calls = sorted(f["calls"], key=lambda c: 0 if kinds.get(c["system"]) == "identity" else 1)
    token_expr: str | None = None
    primary_call: str | None = None
    primary_fields: list[str] = []

    def after(name: str | None, statuses=("Succeeded",)) -> dict[str, Any]:
        return {name: list(statuses)} if name else {}

    for i, call in enumerate(calls, 1):
        ev = env_vars.get(call["system"])
        if not ev:
            continue
        pname = f"{ev} ({ev.lower()})"
        params[pname] = {"defaultValue": "", "type": "String"}
        path = call["path"] or "/" + slug(call["system"]).lower()
        path = re.sub(r"\{([^}]+)\}", lambda m: f"@{{encodeUriComponent(triggerBody()?['{slug(m.group(1))}'])}}", path)
        name = f"Call_{slug(call['system'])}_{i}"
        is_identity = kinds.get(call["system"]) == "identity"
        headers = {"Content-Type": "application/x-www-form-urlencoded" if is_identity else "application/json"}
        if not is_identity:
            headers["Authorization"] = f"Bearer {token_expr}" if token_expr else "Bearer sim-static-token"
        http: dict[str, Any] = {"method": call["method"], "uri": f"@{{parameters('{pname}')}}{path}", "headers": headers}
        if is_identity:
            http["method"] = "POST"
            http["body"] = "grant_type=client_credentials&client_id=sim-client&client_secret=sim-secret&scope=api://sim/.default"
        elif call["method"] in ("POST", "PUT", "PATCH"):
            http["body"] = {inp: f"@triggerBody()?['{inp}']" for inp in inputs}
        elif inputs and "{" not in (call["path"] or ""):
            http["queries"] = {first: f"@triggerBody()?['{first}']"}
        actions[name] = {"runAfter": after(prev), "type": "Http", "inputs": http}
        fields = call.get("response_fields") or _default_fields(call, spec)
        for fld in fields:
            body_refs.setdefault(fld.lower(), f"@{{body('{name}')?['{fld}']}}")
        # Reading the fields explicitly makes the mock generator return them.
        actions[f"Compose_{name}"] = {"runAfter": after(name), "type": "Compose", "inputs": {fld: f"@body('{name}')?['{fld}']" for fld in fields} or f"@body('{name}')"}
        prev = f"Compose_{name}"
        if is_identity:
            token_expr = f"@{{body('{name}')?['access_token']}}"
        else:
            primary_call, primary_fields = name, fields
        if not call.get("response_fields"):
            added.append(f"Response fields for {call['system']} {call['method']} {path} are unknown; the mock returns {fields}.")

    prompt_exprs: list[str] = []
    for j, pname_ in enumerate(f["prompts"], 1):
        prompt = next((p for p in spec["prompts"] if p["name"] == pname_), None)
        if not prompt:
            continue
        name = f"Run_a_prompt_{j}"
        req = {f"item/requestv2/{inp}": f"@triggerBody()?['{inputs[k] if k < len(inputs) else first}']" for k, inp in enumerate(prompt["inputs"])}
        actions[name] = {"runAfter": after(prev), "type": "OpenApiConnection",
                         "inputs": {"host": {"connectionName": "shared_commondataserviceforapps", "operationId": "aibuilderpredict_customprompt",
                                             "apiId": "/providers/Microsoft.PowerApps/apis/shared_commondataserviceforapps"},
                                    "parameters": {"recordId": prompt_ids[pname_], **req}, "authentication": "@parameters('$authentication')"}}
        prompt_exprs.append(f"@{{outputs('{name}')?['body/responsev2/predictionOutput/text']}}")
        prev = name

    outputs = list(f["outputs"])
    if outputs == ["result"]:
        # The diagram did not name outputs: expose the primary call's fields (and the prompt text) instead of one JSON blob.
        outputs = [slug(x) for x in primary_fields] if primary_fields else []
        if prompt_exprs:
            outputs.append("summary")
        if not outputs:
            outputs = ["result"]
        else:
            f["outputs"] = outputs
            added.append(f"Flow '{f['name']}' outputs were inferred as {outputs}.")
    body: dict[str, Any] = {}
    for out in outputs:
        expr = body_refs.get(out.lower())
        if expr is None:
            if out == "summary" and prompt_exprs:
                expr = prompt_exprs[0]
            elif prompt_exprs:
                expr = prompt_exprs[0]
            elif primary_call:
                expr = f"@{{string(body('{primary_call}'))}}"
            else:
                expr = f"{f['name']} completed"
        body[out] = expr
    actions["Respond_to_the_agent"] = {"runAfter": after(prev, ("Succeeded", "Failed", "TimedOut")) if prev else {}, "type": "Response", "kind": "Skills",
                                       "inputs": {"statusCode": 200, "body": body, "schema": {"type": "object", "properties": {o: {"type": "string"} for o in outputs}}}}
    return {"$schema": "https://schema.management.azure.com/providers/Microsoft.Logic/schemas/2016-06-01/workflowdefinition.json#", "contentVersion": "1.0.0.0",
            "parameters": params,
            "triggers": {"manual": {"kind": "Skills", "type": "Request", "inputs": {"schema": {"type": "object", "properties": {inp: {"type": "string", "title": inp} for inp in inputs}, "required": []}}}},
            "actions": actions, "outputs": {}}


def _default_fields(call: dict[str, Any], spec: dict[str, Any]) -> list[str]:
    sysd = next((s for s in spec["systems"] if s["name"] == call["system"]), None)
    kind = sysd["kind"] if sysd else "http"
    if sysd:
        for op in sysd["operations"]:
            if op["path"] == call["path"] and op.get("response_fields"):
                return op["response_fields"]
    return {"identity": ["access_token"], "crm": ["caseNumber", "status", "message"], "hris": ["employeeId", "name", "country", "isManager"],
            "search": ["answer", "references"], "database": ["id", "status"], "ticketing": ["ticketId", "status"]}.get(kind, ["status", "message", "id"])


def _customizations_xml(spec: dict[str, Any], prompt_ids: dict[str, str], added: list[str]) -> str:
    parts = ['<ImportExportXml version="9.2" languagecode="1033" generatedBy="copilot-agent-sim">', "  <AIModels>"]
    for p in spec["prompts"]:
        instructions = p.get("instructions") or _default_prompt(p, added)
        segments: list[dict[str, Any]] = [{"type": "literal", "text": instructions.rstrip() + "\n\n"}]
        for inp in p["inputs"]:
            segments.append({"type": "literal", "text": f"{inp}:\n"})
            segments.append({"type": "inputVariable", "id": inp})
            segments.append({"type": "literal", "text": "\n"})
        cfg = {"version": "GptDynamicPrompt-2", "prompt": segments,
               "definitions": {"inputs": [{"id": i, "text": i, "type": "text"} for i in p["inputs"]], "formulas": [], "data": [], "output": {"formats": [p["output_format"]]}},
               "modelParameters": {"modelType": p.get("model") or spec["agent"].get("model") or "", "gptParameters": {"temperature": 0.2}}, "settings": {}}
        mid, cid = prompt_ids[p["name"]], gid("cfg", p["name"])
        parts.append(f"    <AIModel>\n      <msdyn_aimodelid>{{{mid}}}</msdyn_aimodelid>\n      <msdyn_name>{escape(p['name'])}</msdyn_name>\n"
                     f"      <msdyn_activerunconfigurationid>{{{cid}}}</msdyn_activerunconfigurationid>\n      <AIConfigurations>\n        <AIConfiguration>\n"
                     f"          <msdyn_aiconfigurationid>{{{cid}}}</msdyn_aiconfigurationid>\n          <msdyn_customconfiguration>{escape(json.dumps(cfg, ensure_ascii=False))}</msdyn_customconfiguration>\n"
                     f"          <msdyn_type>190690001</msdyn_type>\n        </AIConfiguration>\n      </AIConfigurations>\n    </AIModel>")
    parts += ["  </AIModels>", "  <connectionreferences />", "</ImportExportXml>"]
    return "\n".join(parts) + "\n"


def _default_prompt(p: dict[str, Any], added: list[str]) -> str:
    added.append(f"Prompt text for '{p['name']}' is not in the diagram; a placeholder instruction was synthesized from its purpose.")
    purpose = p.get("purpose") or p["name"]
    if p["output_format"] == "json":
        return f"You are an assistant that performs this task: {purpose}.\nReturn ONLY valid JSON with the fields the task needs, no prose."
    return f"You are an assistant that performs this task: {purpose}.\nUse the inputs below and answer concisely in plain text."


def _topic_yaml(t: dict[str, Any], spec: dict[str, Any], flow_ids: dict[str, str], prompt_ids: dict[str, str], added: list[str]) -> dict[str, Any]:
    actions: list[dict[str, Any]] = []
    last_var: str | None = None
    produced: list[str] = []
    n = 0

    def nid(prefix: str) -> str:
        nonlocal n
        n += 1
        return f"{prefix}_{n}"

    for step in t["steps"]:
        st = step["type"]
        if st == "message":
            actions.append({"kind": "SendActivity", "id": nid("sendActivity"), "activity": step.get("text") or "…"})
            produced = []
        elif st == "question":
            var = slug(step.get("variable") or "Answer")
            entity = {"boolean": "BooleanPrebuiltEntity", "number": "NumberPrebuiltEntity", "email": "EmailPrebuiltEntity"}.get(str(step.get("entity", "string")).lower(), "StringPrebuiltEntity")
            actions.append({"kind": "Question", "id": nid("question"), "variable": f"init:Topic.{var}", "prompt": step.get("text") or f"Please provide {var}.", "entity": entity})
            last_var = var
        elif st == "call_flow":
            flow = next((f for f in spec["flows"] if f["name"] == step.get("flow")), None)
            if not flow:
                continue
            binding = {}
            for k, inp in enumerate(flow["inputs"]):
                given = (step.get("inputs") or {}).get(inp)
                if given:
                    binding[inp] = given if str(given).startswith("=") else f"=Topic.{slug(str(given))}"
                elif re.fullmatch(r"(user|employee)?[_-]?(e-?mail|upn|principal(name)?|id|name)", inp, re.I):
                    binding[inp] = "=System.User.Email" if re.search(r"mail|upn|principal", inp, re.I) else "=System.User.Id"
                elif k == 0 and last_var:
                    binding[inp] = f"=Topic.{last_var}"
                else:
                    binding[inp] = "=System.Activity.Text"
            out_binding = {o: ((step.get("outputs") or {}).get(o) or f"Topic.{slug(o)}") for o in flow["outputs"]}
            actions.append({"kind": "InvokeFlowAction", "id": nid("invokeFlowAction"), "input": {"binding": binding}, "output": {"binding": out_binding}, "flowId": flow_ids[flow["name"]]})
            produced = [v.replace("Topic.", "") for v in out_binding.values()]
        elif st == "call_prompt":
            prompt = next((p for p in spec["prompts"] if p["name"] == step.get("prompt")), None)
            if not prompt:
                continue
            var = slug(prompt["name"]) + "Output"
            binding = {inp: (f"=Topic.{last_var}" if last_var and k == 0 else "=System.Activity.Text") for k, inp in enumerate(prompt["inputs"])}
            actions.append({"kind": "InvokeAIBuilderModelAction", "id": nid("invokeAIBuilderModelAction"), "input": {"binding": binding},
                            "output": {"binding": {"predictionOutput": f"Topic.{var}"}}, "aIModelId": prompt_ids[prompt["name"]]})
            produced = [f"{var}.text"]
        elif st == "search_knowledge":
            actions.append({"kind": "SearchAndSummarizeContent", "id": nid("search"), "variable": "Topic.Answer", "userInput": "=System.Activity.Text"})
            actions.append({"kind": "ConditionGroup", "id": nid("conditionGroup"), "conditions": [
                {"id": nid("conditionItem"), "condition": "=!IsBlank(Topic.Answer)", "actions": [{"kind": "SendActivity", "id": nid("sendActivity"), "activity": "{Topic.Answer}"}]}],
                "elseActions": [{"kind": "SendActivity", "id": nid("sendActivity"), "activity": step.get("text") or "I couldn't find that in the knowledge sources."}]})
            produced = []
        elif st == "condition":
            cond = str(step.get("condition") or "true")
            actions.append({"kind": "ConditionGroup", "id": nid("conditionGroup"), "conditions": [
                {"id": nid("conditionItem"), "condition": cond if cond.startswith("=") else f"={cond}",
                 "actions": [{"kind": "SendActivity", "id": nid("sendActivity"), "activity": step.get("text") or "Condition met."}]}]})
        elif st == "end":
            actions.append({"kind": "EndDialog", "id": nid("endDialog")})
        elif st == "escalate":
            actions.append({"kind": "SendActivity", "id": nid("sendActivity"), "activity": step.get("text") or "Let me connect you with a person who can help."})
            actions.append({"kind": "EndConversation", "id": nid("endConversation")})
    if produced:
        # Nothing shows the results of the last call: tell the user what came back.
        actions.append({"kind": "SendActivity", "id": nid("sendActivity"), "activity": "\n".join(f"**{v.split('.')[0]}**: {{Topic.{v}}}" for v in produced)})
        added.append(f"Topic '{t['name']}' did not describe how results are presented; a summary message was added.")
    if not actions:
        actions.append({"kind": "SendActivity", "id": nid("sendActivity"), "activity": f"[{t['name']}] This topic has no steps yet."})
    return {"kind": "AdaptiveDialog", "modelDescription": t.get("description") or f"Handles: {t['name']}",
            "beginDialog": {"kind": "OnRecognizedIntent", "id": "main", "intent": {"displayName": t["name"], "triggerQueries": t["trigger_phrases"]}, "actions": actions}}


def _system_topics(spec: dict[str, Any], added: list[str]) -> dict[str, dict[str, Any]]:
    name = spec["agent"]["name"]
    fallback_actions: list[dict[str, Any]]
    if spec["knowledge"]:
        fallback_actions = [
            {"kind": "SearchAndSummarizeContent", "id": "search", "variable": "Topic.Answer", "userInput": "=System.Activity.Text"},
            {"kind": "ConditionGroup", "id": "hasAnswer", "conditions": [{"id": "yes", "condition": "=!IsBlank(Topic.Answer)",
                                                                           "actions": [{"kind": "SendActivity", "id": "answer", "activity": "{Topic.Answer}"}]}],
             "elseActions": [{"kind": "SendActivity", "id": "noAnswer", "activity": "I'm sorry, I couldn't find an answer to that. Could you rephrase?"}]}]
    else:
        fallback_actions = [{"kind": "SendActivity", "id": "noAnswer", "activity": "I'm sorry, I'm not sure how to help with that. Could you rephrase?"}]
    added.append("System topics (Conversation Start, Greeting, Goodbye, Fallback, Escalate) were synthesized with default Copilot Studio behaviour.")
    return {
        "Conversation Start": {"kind": "AdaptiveDialog", "beginDialog": {"kind": "OnConversationStart", "id": "main", "actions": [
            {"kind": "SendActivity", "id": "welcome", "activity": f"Hello {{System.User.FirstName}}, I'm {name}. How can I help you today?"}]}},
        "Greeting": {"kind": "AdaptiveDialog", "beginDialog": {"kind": "OnRecognizedIntent", "id": "main", "intent": {"displayName": "Greeting", "triggerQueries": ["hi", "hello", "hey", "good morning", "good afternoon"]},
                                                                "actions": [{"kind": "SendActivity", "id": "hello", "activity": f"Hi {{System.User.FirstName}}! I'm {name}. What can I do for you?"}]}},
        "Goodbye": {"kind": "AdaptiveDialog", "beginDialog": {"kind": "OnRecognizedIntent", "id": "main", "intent": {"displayName": "Goodbye", "triggerQueries": ["bye", "goodbye", "see you", "that's all"]},
                                                               "actions": [{"kind": "SendActivity", "id": "bye", "activity": "Goodbye! Have a great day."}, {"kind": "EndConversation", "id": "end"}]}},
        "Escalate": {"kind": "AdaptiveDialog", "beginDialog": {"kind": "OnEscalate", "id": "main", "intent": {"displayName": "Escalate", "triggerQueries": ["talk to agent", "talk to a person", "speak to a human", "escalate"]},
                                                                "actions": [{"kind": "SendActivity", "id": "esc", "activity": "I'll connect you with a person who can help."}, {"kind": "EndConversation", "id": "end"}]}},
        "Fallback": {"kind": "AdaptiveDialog", "beginDialog": {"kind": "OnUnknownIntent", "id": "main", "priority": 0, "actions": fallback_actions}},
    }

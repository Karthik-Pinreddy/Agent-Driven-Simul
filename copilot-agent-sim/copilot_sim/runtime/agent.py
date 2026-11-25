"""The agent runtime: conversation state, topic interpreter and generative orchestrator.

Topics are executed by Python generators so a Question or Adaptive Card prompt can pause the dialog
and resume with the next user message, exactly like the Copilot Studio dialog stack.
"""
from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Generator

from ..blueprint.model import Blueprint, Tool, Topic
from ..expr import powerfx
from .flow_engine import FlowEngine
from .knowledge import KnowledgeEngine
from .llm import LLMProvider, ToolCall
from .mocks_bridge import ToolBridge
from .prompt_engine import PromptEngine
from .trace import Trace

MAX_ORCHESTRATION_STEPS = 4
MAX_REDIRECT_DEPTH = 12


# --------------------------------------------------------------------------- control-flow signals

class _EndDialog(Exception):
    pass


class _CancelAll(Exception):
    def __init__(self, end_conversation: bool = False):
        super().__init__()
        self.end_conversation = end_conversation


class _ReplaceDialog(Exception):
    def __init__(self, dialog: str):
        super().__init__(dialog)
        self.dialog = dialog


class _Goto(Exception):
    def __init__(self, action_id: str):
        super().__init__(action_id)
        self.action_id = action_id


@dataclass
class Pause:
    """Yielded by the interpreter when it needs the next user input."""
    kind: str                       # question | card
    variable: str | None = None
    entity: Any = None
    bindings: dict[str, str] = field(default_factory=dict)


@dataclass
class Message:
    text: str = ""
    speak: str | None = None
    attachments: list[Any] = field(default_factory=list)
    suggested_actions: list[str] = field(default_factory=list)
    kind: str = "message"           # message | event
    meta: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        d = {"kind": self.kind, "text": self.text}
        if self.speak:
            d["speak"] = self.speak
        if self.attachments:
            d["attachments"] = self.attachments
        if self.suggested_actions:
            d["suggestedActions"] = self.suggested_actions
        if self.meta:
            d["meta"] = self.meta
        return d


@dataclass
class Frame:
    topic: Topic
    topic_vars: dict[str, Any] = field(default_factory=dict)


@dataclass
class Conversation:
    id: str
    user: dict[str, Any]
    global_vars: dict[str, Any] = field(default_factory=dict)
    history: list[dict[str, str]] = field(default_factory=list)
    pending: Generator | None = None            # paused topic generator
    pending_pause: Pause | None = None
    frames: list[Frame] = field(default_factory=list)
    model_override: dict[str, str] = field(default_factory=dict)
    started: bool = False
    ended: bool = False
    turns: list[dict[str, Any]] = field(default_factory=list)
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


@dataclass
class TurnResult:
    messages: list[Message]
    trace: Trace
    ended: bool = False
    topic_path: list[str] = field(default_factory=list)

    def text(self) -> str:
        return "\n".join(m.text for m in self.messages if m.kind == "message" and m.text)

    def to_dict(self) -> dict[str, Any]:
        return {"messages": [m.to_dict() for m in self.messages], "ended": self.ended, "topics": self.topic_path, "trace": self.trace.to_dict()}


# --------------------------------------------------------------------------- the agent

class Agent:
    def __init__(self, blueprint: Blueprint, provider: LLMProvider, flows: FlowEngine, prompts: PromptEngine,
                 knowledge: KnowledgeEngine, tools: ToolBridge, default_user: dict[str, Any] | None = None):
        self.bp = blueprint
        self.provider = provider
        self.flows = flows
        self.prompts = prompts
        self.knowledge = knowledge
        self.tools = tools
        self.default_user = default_user or {
            "Id": "user-0001", "FirstName": "Alex", "LastName": "Tester", "DisplayName": "Alex Tester",
            "Email": "alex.tester@example.com", "PrincipalName": "alex.tester@example.com", "Language": "en-US", "IsLoggedIn": True}
        self.conversations: dict[str, Conversation] = {}
        self._trigger_index = self._build_trigger_index()

    # ------------------------------------------------------------------ conversations
    def start(self, user: dict[str, Any] | None = None, model_override: dict[str, str] | None = None) -> tuple[Conversation, TurnResult]:
        conv = Conversation(id=str(uuid.uuid4()), user={**self.default_user, **(user or {})}, model_override=model_override or {})
        self.conversations[conv.id] = conv
        trace = Trace()
        out: list[Message] = []
        path: list[str] = []
        conv.started = True
        activity = {"Type": "conversationUpdate", "Text": "", "Value": None, "Attachments": []}
        turn = trace.start("turn", "conversation start")

        def run() -> None:
            for kind in ("OnConversationStart", "OnSignIn"):
                if kind == "OnSignIn" and self.bp.agent.authentication_mode != "manual":
                    continue
                for topic in self._topics_with_trigger(kind):
                    self._run_topic_to_pause(conv, topic, {}, out, trace, path, activity=activity)
        self._guarded(conv, run, activity, out, trace, path)
        trace.end(turn, messages=len(out), topics=path)
        for m in out:
            if m.kind == "message" and m.text:
                conv.history.append({"role": "assistant", "content": m.text})
        result = TurnResult(out, trace, conv.ended, path)
        conv.turns.append({"user": None, "result": result.to_dict()})
        return conv, result

    def send(self, conv: Conversation, text: str, value: Any = None) -> TurnResult:
        trace = Trace()
        out: list[Message] = []
        path: list[str] = []
        activity = {"Type": "message", "Text": text or "", "Value": value, "Attachments": [], "ChannelId": "simulator",
                    "Id": str(uuid.uuid4()), "Name": None}
        if value is None and text and text.strip()[:1] in "{[":
            try:
                activity["Value"] = json.loads(text)
                activity["Text"] = ""
            except json.JSONDecodeError:
                pass
        conv.history.append({"role": "user", "content": text or json.dumps(value)})
        turn = trace.start("turn", "user message", text=(text or "")[:200])

        def run() -> None:
            if conv.pending is not None:
                self._resume(conv, activity, out, trace, path)
            else:
                self._route(conv, activity, out, trace, path)
        self._guarded(conv, run, activity, out, trace, path)
        trace.end(turn, messages=len(out), topics=path)
        for m in out:
            if m.kind == "message" and m.text:
                conv.history.append({"role": "assistant", "content": m.text})
        result = TurnResult(out, trace, conv.ended, path)
        conv.turns.append({"user": text, "value": value, "result": result.to_dict()})
        return result

    def _guarded(self, conv: Conversation, run, activity: dict[str, Any], out: list[Message], trace: Trace, path: list[str]) -> None:
        """Run a turn; a runtime failure (e.g. a failed flow) is routed to the agent's OnError topic like Copilot Studio does."""
        try:
            run()
        except Exception as e:  # noqa: BLE001
            trace.warn(f"Unhandled runtime error: {type(e).__name__}: {e}")
            conv.pending = None
            conv.frames.clear()
            err_topics = self._topics_with_trigger("OnError")
            if err_topics:
                try:
                    self._run_topic_to_pause(conv, err_topics[0], {}, out, trace, path, activity=activity,
                                             system_extra={"Error": {"Message": str(e), "Code": type(e).__name__}})
                    return
                except Exception as inner:  # noqa: BLE001
                    trace.warn(f"OnError topic itself failed: {inner}")
            out.append(Message(text="Something went wrong. Please try again.", meta={"error": str(e)[:300]}))

    # ------------------------------------------------------------------ routing
    def _route(self, conv: Conversation, activity: dict[str, Any], out: list[Message], trace: Trace, path: list[str]) -> None:
        text = activity.get("Text") or ""
        # 1. Activity triggers (card submits, "any message" hooks).
        handled = False
        for topic in self._topics_with_trigger("OnActivity"):
            trig = topic.trigger
            if trig.activity_type and trig.activity_type.lower() != "message":
                continue
            if trig.condition:
                scope = self._scope(conv, Frame(topic), activity)
                if not powerfx.truthy(powerfx.evaluate(trig.condition, scope)):
                    continue
            before = len(out)
            self._run_topic_to_pause(conv, topic, {}, out, trace, path, activity=activity)
            if len(out) > before or conv.pending is not None:
                handled = True
        if handled or conv.ended and not text:
            return
        if activity.get("Value") is not None and not text:
            # A card submit nobody claimed.
            trace.warn("Card submission did not match any OnActivity topic")
            return
        # 2. Exact trigger phrase → topic (both orchestration modes honour explicit phrases).
        topic = self._match_phrase(text, exact=True)
        if topic is None and self.bp.agent.orchestration == "generative":
            if self._generative(conv, activity, out, trace, path):
                return
            topic = self._match_phrase(text)
        elif topic is None:
            topic = self._match_phrase(text)
        if topic is None:
            fallback = self._topics_with_trigger("OnUnknownIntent")
            if fallback:
                topic = sorted(fallback, key=lambda t: t.trigger.priority or 0)[0]
        if topic is None:
            if self.knowledge.available:
                ans = self.knowledge.answer(text, trace, model_override=conv.model_override, model_hint=self.bp.agent.model_hint)
                out.append(Message(text=ans["Text"] if ans else "I couldn't find an answer to that.", meta={"source": "knowledge"}))
            else:
                out.append(Message(text="I'm not sure how to help with that.", meta={"source": "no-topic"}))
            return
        self._run_topic_to_pause(conv, topic, {}, out, trace, path, activity=activity)

    def _generative(self, conv: Conversation, activity: dict[str, Any], out: list[Message], trace: Trace, path: list[str]) -> bool:
        """Generative orchestration: the model picks a topic/tool or answers directly. Returns True when handled."""
        tools = self._orchestration_tools()
        system = self._system_prompt()
        messages = [{"role": "system", "content": system}] + conv.history[-12:]
        span = trace.start("orchestration", "generative", tools=len(tools))
        for _ in range(MAX_ORCHESTRATION_STEPS):
            result = self.provider.chat(messages, role="orchestrator", label="orchestration", model_hint=self.bp.agent.model_hint,
                                        tools=tools or None, model_override=conv.model_override)
            tele = result.telemetry.to_dict() if result.telemetry else {}
            trace.llm(tele)
            if tele.get("error"):
                trace.warn(f"Orchestrator model error: {tele['error']}")
                trace.end(span, outcome="model_error")
                return False
            if result.tool_calls:
                call = result.tool_calls[0]
                kind, target = self._resolve_tool(call)
                if kind == "topic":
                    trace.end(span, outcome="topic", topic=target.name)
                    self._run_topic_to_pause(conv, target, {}, out, trace, path, activity=activity)
                    return True
                tool_output = self._run_orchestration_tool(kind, target, call, conv, trace, out, activity)
                messages.append({"role": "assistant", "content": None, "tool_calls": [{"id": call.id, "type": "function", "function": {"name": call.name, "arguments": json.dumps(call.arguments)}}]})
                messages.append({"role": "tool", "tool_call_id": call.id, "content": json.dumps(tool_output, default=str)[:6000]})
                continue
            if result.text.strip():
                out.append(Message(text=result.text.strip(), meta={"source": "generative"}))
                trace.end(span, outcome="answer")
                return True
            break
        trace.end(span, outcome="no_decision")
        return False

    def _system_prompt(self) -> str:
        parts = [self.bp.agent.instructions or f"You are {self.bp.agent.name}, a helpful assistant."]
        if self.bp.agent.response_instructions:
            parts.append(self.bp.agent.response_instructions)
        parts.append("Use a tool when the user's request matches its description. Topics are tools too: calling one hands the "
                     "conversation to that topic. When no tool applies and knowledge search is available, call search_knowledge "
                     "before answering from general knowledge.")
        return "\n\n".join(parts)

    def _orchestration_tools(self) -> list[dict[str, Any]]:
        tools = []
        for t in self.bp.topics:
            if t.trigger.kind != "OnRecognizedIntent":
                continue
            desc = t.model_description or ""
            if t.trigger.trigger_queries:
                desc += (" " if desc else "") + "Trigger phrases: " + "; ".join(t.trigger.trigger_queries[:12])
            tools.append({"type": "function", "function": {"name": _fn_name("topic", t.name), "description": (desc or t.name)[:1000],
                                                           "parameters": {"type": "object", "properties": {}}}})
        for tool in self.bp.tools:
            if tool.kind == "TaskDialog":
                continue  # used by topics, not by the orchestrator
            props = {i.name: {"type": "string", "description": f"{i.display_name or i.name}. {i.description}".strip()} for i in tool.inputs}
            if tool.kind in ("McpTool", "IQCapability", "ConnectorTool") and not props:
                props = {"request": {"type": "string", "description": "What to do"}}
            tools.append({"type": "function", "function": {"name": _fn_name("tool", tool.name), "description": (tool.description or tool.name)[:1000],
                                                           "parameters": {"type": "object", "properties": props}}})
        if self.knowledge.available:
            tools.append({"type": "function", "function": {"name": "search_knowledge", "description": "Search the agent's knowledge sources for an answer.",
                                                           "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}})
        return tools

    def _resolve_tool(self, call: ToolCall) -> tuple[str, Any]:
        if call.name == "search_knowledge":
            return "knowledge", None
        for t in self.bp.topics:
            if _fn_name("topic", t.name) == call.name:
                return "topic", t
        for tool in self.bp.tools:
            if _fn_name("tool", tool.name) == call.name:
                return "tool", tool
        return "unknown", None

    def _run_orchestration_tool(self, kind: str, target: Any, call: ToolCall, conv: Conversation, trace: Trace,
                                out: list[Message], activity: dict[str, Any]) -> Any:
        if kind == "knowledge":
            ans = self.knowledge.answer(str(call.arguments.get("query") or activity.get("Text") or ""), trace,
                                        model_override=conv.model_override, model_hint=self.bp.agent.model_hint)
            return ans or {"result": "NO_ANSWER"}
        if kind == "tool" and isinstance(target, Tool):
            return self.tools.invoke(target, call.arguments, trace, conv.model_override)
        trace.warn(f"Orchestrator called unknown tool {call.name}")
        return {"error": f"unknown tool {call.name}"}

    # ------------------------------------------------------------------ trigger phrases
    def _build_trigger_index(self) -> list[tuple[Topic, set[str], list[str]]]:
        index = []
        for t in self.bp.topics:
            if t.trigger.kind in ("OnRecognizedIntent", "OnEscalate"):
                phrases = [p.lower().strip() for p in t.trigger.trigger_queries]
                if t.trigger.kind == "OnEscalate" and not phrases:
                    phrases = ["talk to agent", "talk to a human", "speak to an agent", "escalate", "live agent"]
                index.append((t, {w for p in phrases for w in _words(p)}, phrases))
        return index

    def _match_phrase(self, text: str, exact: bool = False) -> Topic | None:
        norm = re.sub(r"[^a-z0-9 ]+", "", text.lower()).strip()
        if not norm:
            return None
        for t, _, phrases in self._trigger_index:
            if norm in phrases or norm in [re.sub(r"[^a-z0-9 ]+", "", p) for p in phrases]:
                return t
        if exact:
            return None
        words = _words(norm)
        best, score = None, 0.0
        for t, vocab, phrases in self._trigger_index:
            if not vocab:
                continue
            overlap = len(words & vocab) / max(1, len(words))
            for p in phrases:
                if p and (p in norm or norm in p) and len(p) > 3:
                    overlap = max(overlap, 0.9)
            if overlap > score:
                best, score = t, overlap
        return best if score >= 0.5 else None

    def _topics_with_trigger(self, kind: str) -> list[Topic]:
        return [t for t in self.bp.topics if t.trigger.kind == kind]

    # ------------------------------------------------------------------ topic execution
    def _run_topic_to_pause(self, conv: Conversation, topic: Topic, inputs: dict[str, Any], out: list[Message], trace: Trace,
                            path: list[str], activity: dict[str, Any], system_extra: dict[str, Any] | None = None) -> None:
        gen = self._topic_generator(conv, topic, inputs, out, trace, path, activity, system_extra)
        self._drive(conv, gen, None, out, trace)

    def _resume(self, conv: Conversation, activity: dict[str, Any], out: list[Message], trace: Trace, path: list[str]) -> None:
        gen, pause = conv.pending, conv.pending_pause
        conv.pending, conv.pending_pause = None, None
        # Interruption: while a question is pending, a message that matches a topic trigger (exactly, or fuzzily when it is
        # not a valid answer to the question) runs that topic first and then re-asks the question.
        text = activity.get("Text") or ""
        if pause and pause.kind in ("question", "card") and activity.get("Value") is None and text:
            interrupt = self._match_phrase(text, exact=True) is not None
            if not interrupt and pause.kind == "question" and pause.entity is not None:
                _, ok = _parse_entity(text, pause.entity, _entity_choices(pause.entity, self.bp))
                interrupt = not ok and (self._match_phrase(text) is not None or len(_words(text)) >= 4)
            elif not interrupt and pause.kind == "card":
                # Free text while a card is pending: Copilot Studio re-routes it unless it looks like a field value.
                interrupt = self._match_phrase(text) is not None or len(_words(text)) >= 4
            if interrupt:
                trace.event("interruption", text[:80], pending=pause.kind)
                self._route(conv, activity, out, trace, path)
                if conv.pending is None and not conv.ended:
                    conv.pending, conv.pending_pause = gen, pause
                    out.append(Message(kind="event", text="", meta={"event": "resumePendingQuestion"}))
                return
        conv.frames[-1:] and path.append(conv.frames[-1].topic.name)
        self._drive(conv, gen, activity, out, trace)

    def _drive(self, conv: Conversation, gen: Generator, activity: dict[str, Any] | None, out: list[Message], trace: Trace) -> None:
        try:
            pause = gen.send(activity) if activity is not None else next(gen)
            conv.pending, conv.pending_pause = gen, pause
        except StopIteration:
            conv.pending = None
        except _CancelAll as c:
            conv.pending = None
            conv.frames.clear()
            if c.end_conversation:
                conv.ended = True
                out.append(Message(kind="event", text="", meta={"event": "endConversation"}))

    def _topic_generator(self, conv: Conversation, topic: Topic, inputs: dict[str, Any], out: list[Message], trace: Trace,
                         path: list[str], activity: dict[str, Any], system_extra: dict[str, Any] | None = None) -> Generator:
        frame = Frame(topic, dict(inputs))
        conv.frames.append(frame)
        path.append(topic.name)
        span = trace.start("topic", topic.name, trigger=topic.trigger.kind)
        ctx = _Ctx(conv, frame, out, trace, path, activity, system_extra or {})
        try:
            yield from self._run_block(ctx, topic.actions, topic)
        except _EndDialog:
            pass
        except _ReplaceDialog as r:
            conv.frames.pop()
            trace.end(span, outcome="replaced", by=r.dialog)
            target = self.bp.topic(r.dialog)
            if target:
                yield from self._topic_generator(conv, target, {}, out, trace, path, activity)
            return
        finally:
            if conv.frames and conv.frames[-1] is frame:
                conv.frames.pop()
            trace.end(span)

    def _run_block(self, ctx: "_Ctx", actions: list[dict[str, Any]], topic: Topic, start: int = 0) -> Generator:
        i = start
        while i < len(actions):
            action = actions[i]
            try:
                yield from self._run_action(ctx, action, topic)
            except _Goto as g:
                chain = _find_action_chain(topic.actions, g.action_id)
                if chain is None:
                    ctx.trace.warn(f"GotoAction target {g.action_id} not found in {topic.name}")
                    return
                # Execute from the target to the end of its list, then unwind through the ancestors.
                for depth, (lst, idx) in enumerate(reversed(chain)):
                    yield from self._run_block(ctx, lst, topic, idx if depth == 0 else idx + 1)
                return
            i += 1

    def _run_action(self, ctx: "_Ctx", action: dict[str, Any], topic: Topic) -> Generator:  # noqa: C901 - node dispatch
        kind = str(action.get("kind", ""))
        conv, frame, out, trace = ctx.conv, ctx.frame, ctx.out, ctx.trace
        span = trace.start("node", f"{kind}:{action.get('id', '')}", node_kind=kind)
        scope = self._scope(conv, frame, ctx.activity, ctx.system_extra)
        try:
            if kind == "SendActivity":
                msg = self._render_activity(action.get("activity"), scope)
                out.append(msg)
                trace.messages.append(msg.to_dict())
            elif kind in ("SetVariable", "SetTextVariable"):
                self._set(conv, frame, str(action.get("variable")), powerfx.evaluate(action.get("value"), scope))
            elif kind == "SetMultipleVariables":
                for a in action.get("assignments") or []:
                    self._set(conv, frame, str(a.get("variable")), powerfx.evaluate(a.get("value"), scope))
                    scope = self._scope(conv, frame, ctx.activity, ctx.system_extra)
            elif kind == "ClearAllVariables":
                conv.global_vars.clear()
            elif kind == "ConditionGroup":
                taken = False
                for cond in action.get("conditions") or []:
                    expr = cond.get("condition")
                    if expr is None or powerfx.truthy(powerfx.evaluate(expr, scope)):
                        taken = True
                        trace.end(span, branch=cond.get("id"))
                        yield from self._run_block(ctx, cond.get("actions") or [], topic)
                        break
                if not taken:
                    trace.end(span, branch="else")
                    yield from self._run_block(ctx, action.get("elseActions") or [], topic)
                return
            elif kind == "Question":
                yield from self._question(ctx, action, topic)
            elif kind == "AdaptiveCardPrompt":
                yield from self._card_prompt(ctx, action)
            elif kind == "InvokeFlowAction":
                self._invoke_flow(ctx, action, scope)
            elif kind == "InvokeAIBuilderModelAction":
                self._invoke_prompt(ctx, action, scope)
            elif kind == "SearchAndSummarizeContent":
                query = powerfx.to_text(powerfx.evaluate(action.get("userInput") or "=System.Activity.Text", scope))
                ans = self.knowledge.answer(query, trace, instructions=powerfx.to_text(powerfx.evaluate(action.get("additionalInstructions"), scope)),
                                            model_override=conv.model_override, model_hint=self.bp.agent.model_hint) if self.knowledge.available else None
                if not self.knowledge.available:
                    trace.warn("SearchAndSummarizeContent: no knowledge sources available in the workspace (drop documents into knowledge/)")
                var = action.get("variable")
                if var:
                    self._set(conv, frame, str(var), ans["Text"] if ans else None)
                elif ans:
                    out.append(Message(text=ans["Text"], meta={"source": "knowledge"}))
            elif kind == "CreateSearchQuery":
                user_input = powerfx.to_text(powerfx.evaluate(action.get("userInput") or "=System.Activity.Text", scope))
                self._set(conv, frame, str(action.get("result") or "Topic.SearchQuery"), {"SearchQuery": user_input, "Intent": "Search"})
            elif kind == "BeginDialog":
                yield from self._begin_dialog(ctx, action, scope)
            elif kind == "ReplaceDialog":
                raise _ReplaceDialog(str(action.get("dialog")))
            elif kind == "EndDialog":
                raise _EndDialog()
            elif kind in ("CancelAllDialogs", "CancelDialog"):
                raise _CancelAll()
            elif kind == "EndConversation":
                raise _CancelAll(end_conversation=True)
            elif kind == "GotoAction":
                raise _Goto(str(action.get("actionId")))
            elif kind == "Foreach":
                items = powerfx.evaluate(action.get("items"), scope)
                rows = items if isinstance(items, list) else ([] if items is None else [items])
                for idx, item in enumerate(rows[:200]):
                    if action.get("value"):
                        self._set(conv, frame, str(action["value"]), item)
                    if action.get("index"):
                        self._set(conv, frame, str(action["index"]), float(idx))
                    yield from self._run_block(ctx, action.get("actions") or [], topic)
            elif kind == "LogCustomTelemetryEvent":
                trace.event("telemetry", str(action.get("eventName", "custom")), properties=_short(powerfx.evaluate(action.get("properties"), scope)))
            elif kind == "OAuthInput":
                conv.user["IsLoggedIn"] = True
                if action.get("variable"):
                    self._set(conv, frame, str(action["variable"]), {"Token": "mock-user-token", "IsLoggedIn": True})
            elif kind in ("TransferConversation", "TransferConversationV2"):
                out.append(Message(text=powerfx.to_text(powerfx.evaluate(action.get("messageToAgent") or "Transferring you to an agent.", scope)),
                                   kind="event", meta={"event": "handoff"}))
                raise _CancelAll(end_conversation=True)
            elif kind == "HttpRequestAction":
                self._http_node(ctx, action, scope)
            elif kind == "ParseValue":
                raw = powerfx.evaluate(action.get("value"), scope)
                if isinstance(raw, str):
                    try:
                        raw = json.loads(raw)
                    except json.JSONDecodeError:
                        pass
                self._set(conv, frame, str(action.get("variable")), raw)
            elif kind in ("CSATQuestion",):
                out.append(Message(text=powerfx.to_text(powerfx.evaluate(action.get("prompt") or "How would you rate this conversation?", scope)),
                                   suggested_actions=["1", "2", "3", "4", "5"]))
                answer = yield Pause("question", variable=None)
                self._set(conv, frame, "Topic.CSAT", (answer or {}).get("Text"))
            elif kind in ("DeleteActivity", "UpdateActivity", "SetSystemVariable", "SignOut", "DisconnectedNodeContainer"):
                pass
            else:
                trace.warn(f"Unsupported topic node kind {kind} in {topic.name}; skipped")
        finally:
            trace.end(span)

    # ------------------------------------------------------------------ node helpers
    def _question(self, ctx: "_Ctx", action: dict[str, Any], topic: Topic) -> Generator:
        conv, frame, out = ctx.conv, ctx.frame, ctx.out
        var = _strip_init(str(action.get("variable") or "Topic.Answer"))
        if action.get("skipQuestionIfVariableHasValue") and not powerfx.is_blank(self._get(conv, frame, var)):
            return
        if not action.get("alwaysPrompt", True) and not powerfx.is_blank(self._get(conv, frame, var)):
            return
        entity = action.get("entity")
        choices = _entity_choices(entity, self.bp)
        scope = self._scope(conv, frame, ctx.activity, ctx.system_extra)
        prompt_msg = self._render_activity(action.get("prompt"), scope)
        if choices:
            prompt_msg.suggested_actions = [c["displayName"] for c in choices]
        out.append(prompt_msg)
        ctx.trace.messages.append(prompt_msg.to_dict())
        attempts = int(action.get("repeatCount", 2) or 0) + 1
        for attempt in range(attempts):
            activity = yield Pause("question", variable=var, entity=entity)
            ctx.activity = activity
            raw = activity.get("Text") if activity.get("Value") is None else activity.get("Value")
            value, ok = _parse_entity(raw, entity, choices)
            if ok:
                self._set(conv, frame, var, value)
                return
            if attempt + 1 < attempts:
                reprompt = action.get("unrecognizedPrompt") or action.get("prompt")
                msg = self._render_activity(reprompt, self._scope(conv, frame, activity, ctx.system_extra))
                if choices:
                    msg.suggested_actions = [c["displayName"] for c in choices]
                out.append(msg)
        self._set(conv, frame, var, raw)   # give up: keep the raw input, like "set variable to user input" after retries

    def _card_prompt(self, ctx: "_Ctx", action: dict[str, Any]) -> Generator:
        conv, frame, out = ctx.conv, ctx.frame, ctx.out
        scope = self._scope(conv, frame, ctx.activity, ctx.system_extra)
        card = action.get("card")
        card_val = powerfx.evaluate(card, scope) if isinstance(card, str) else card
        if isinstance(card_val, str):
            try:
                card_val = json.loads(card_val)
            except json.JSONDecodeError:
                pass
        bindings = {k: str(v) for k, v in ((action.get("output") or {}).get("binding") or {}).items()}
        msg = Message(text="", attachments=[{"contentType": "application/vnd.microsoft.card.adaptive", "content": card_val}], meta={"prompt": "card", "fields": list(bindings)})
        out.append(msg)
        ctx.trace.messages.append(msg.to_dict())
        activity = yield Pause("card", bindings=bindings)
        ctx.activity = activity
        value = activity.get("Value")
        if value is None and activity.get("Text"):
            try:
                value = json.loads(activity["Text"])
            except json.JSONDecodeError:
                value = {next(iter(bindings), "text"): activity["Text"]}
        if not isinstance(value, dict):
            value = {}
        for field_name, var in bindings.items():
            self._set(conv, frame, var, value.get(field_name))

    def _begin_dialog(self, ctx: "_Ctx", action: dict[str, Any], scope: powerfx.Scope) -> Generator:
        conv, frame, trace = ctx.conv, ctx.frame, ctx.trace
        target_id = str(action.get("dialog"))
        inputs = {k: powerfx.evaluate(v, scope) for k, v in ((action.get("input") or {}).get("binding") or {}).items()}
        out_bind = (action.get("output") or {}).get("binding") or {}
        tool = self.bp.tool(target_id)
        if tool is not None and tool.kind == "TaskDialog":
            result = self.tools.invoke(tool, inputs, trace, conv.model_override)
            for key, var in out_bind.items():
                self._set(conv, frame, str(var), _ci_get(result, key))
            return
        topic = self.bp.topic(target_id)
        if topic is None:
            trace.warn(f"BeginDialog target {target_id} not found")
            return
        if len(conv.frames) > MAX_REDIRECT_DEPTH:
            trace.warn("Redirect depth exceeded; stopping to avoid a loop")
            return
        child_vars: dict[str, Any] = {}
        gen = self._topic_generator(conv, topic, inputs, ctx.out, trace, ctx.path, ctx.activity)
        # Capture the child frame to read its outputs when it finishes.
        try:
            activity = None
            while True:
                pause = gen.send(activity) if activity is not None else next(gen)
                child_vars = conv.frames[-1].topic_vars if conv.frames else {}
                activity = yield pause
        except StopIteration:
            pass
        if out_bind:
            # The child's Topic variables after completion.
            for key, var in out_bind.items():
                self._set(conv, frame, str(var), _ci_get(child_vars, key))

    def _invoke_flow(self, ctx: "_Ctx", action: dict[str, Any], scope: powerfx.Scope) -> None:
        conv, frame, trace = ctx.conv, ctx.frame, ctx.trace
        flow = self.bp.flow(str(action.get("flowId", "")))
        if flow is None:
            trace.warn(f"InvokeFlowAction: flow {action.get('flowId')} not in export")
            return
        inputs = {k: _flow_input(powerfx.evaluate(v, scope)) for k, v in ((action.get("input") or {}).get("binding") or {}).items()}
        res = self.flows.run(flow, inputs, trace, conv.model_override)
        if res.status != "Succeeded":
            trace.warn(f"Flow {flow.name} ended with {res.status}: {res.error}")
            raise RuntimeError(f"Flow {flow.name} failed: {json.dumps(res.error, default=str)[:200]}")
        for key, var in ((action.get("output") or {}).get("binding") or {}).items():
            self._set(conv, frame, str(var), _ci_get(res.outputs, key))

    def _invoke_prompt(self, ctx: "_Ctx", action: dict[str, Any], scope: powerfx.Scope) -> None:
        conv, frame, trace = ctx.conv, ctx.frame, ctx.trace
        prompt = self.bp.prompt(str(action.get("aIModelId", "")))
        if prompt is None:
            trace.warn(f"InvokeAIBuilderModelAction: model {action.get('aIModelId')} not in export")
            return
        inputs = {k: powerfx.evaluate(v, scope) for k, v in ((action.get("input") or {}).get("binding") or {}).items()}
        res = self.prompts.run(prompt, inputs, trace, conv.model_override)
        pred = res["responsev2"]["predictionOutput"]
        for key, var in ((action.get("output") or {}).get("binding") or {}).items():
            self._set(conv, frame, str(var), pred if key == "predictionOutput" else _ci_get(pred, key))

    def _http_node(self, ctx: "_Ctx", action: dict[str, Any], scope: powerfx.Scope) -> None:
        url = powerfx.to_text(powerfx.evaluate(action.get("url"), scope))
        headers = {str(h.get("key") or h.get("name")): powerfx.to_text(powerfx.evaluate(h.get("value"), scope)) for h in (action.get("headers") or []) if isinstance(h, dict)}
        body = powerfx.evaluate((action.get("body") or {}).get("content") if isinstance(action.get("body"), dict) else action.get("body"), scope)
        res = self.flows.http.request(str(action.get("method", "GET")).upper(), url, headers, body, trace=ctx.trace, label="HttpRequestAction")
        target = action.get("response") or action.get("responseVariable")
        if target:
            self._set(ctx.conv, ctx.frame, str(target), res.get("body"))
        if action.get("statusCodeVariable"):
            self._set(ctx.conv, ctx.frame, str(action["statusCodeVariable"]), res.get("statusCode"))

    # ------------------------------------------------------------------ variables
    def _scope(self, conv: Conversation, frame: Frame, activity: dict[str, Any] | None, system_extra: dict[str, Any] | None = None) -> powerfx.Scope:
        act = dict(activity or {"Type": "message", "Text": "", "Value": None, "Attachments": []})
        system = {"User": conv.user, "Activity": act, "Conversation": {"Id": conv.id, "InTestMode": False, "LocalTimeZone": "UTC"},
                  "Bot": {"Name": self.bp.agent.name}, "LastMessage": {"Text": act.get("Text", "")},
                  "Recognizer": {"TriggeringMessage": {"Text": act.get("Text", "")}, "SelectedIntent": frame.topic.name},
                  "ClientPluginActions": [], **(system_extra or {})}
        return powerfx.Scope({"Topic": frame.topic_vars, "Global": conv.global_vars, "System": system, "Env": {}}, warn=lambda m: None)

    def _set(self, conv: Conversation, frame: Frame, name: str, value: Any) -> None:
        name = _strip_init(name)
        root, _, rest = name.partition(".")
        target = {"Topic": frame.topic_vars, "Global": conv.global_vars}.get(root)
        if target is None or not rest:
            if root == "System" and rest.startswith("User."):
                conv.user[rest.split(".", 1)[1]] = value
            return
        parts = rest.split(".")
        for p in parts[:-1]:
            target = target.setdefault(p, {}) if isinstance(target.get(p), dict) or p not in target else target[p]
            if not isinstance(target, dict):
                return
        target[parts[-1]] = value

    def _get(self, conv: Conversation, frame: Frame, name: str) -> Any:
        name = _strip_init(name)
        root, _, rest = name.partition(".")
        src = {"Topic": frame.topic_vars, "Global": conv.global_vars}.get(root)
        for p in rest.split("."):
            if not isinstance(src, dict):
                return None
            src = src.get(p)
        return src

    def _render_activity(self, activity: Any, scope: powerfx.Scope) -> Message:
        if activity is None:
            return Message(text="")
        if isinstance(activity, str):
            return Message(text=powerfx.to_text(powerfx.evaluate(activity, scope)) if activity.startswith("=") else powerfx.interpolate(activity, scope))
        if isinstance(activity, list):
            return self._render_activity(activity[0] if activity else "", scope)
        if isinstance(activity, dict):
            text = activity.get("text")
            if isinstance(text, list):
                text = text[0] if text else ""
            speak = activity.get("speak")
            if isinstance(speak, list):
                speak = speak[0] if speak else None
            msg = Message(text=powerfx.interpolate(str(text or ""), scope), speak=powerfx.interpolate(str(speak), scope) if speak else None)
            for att in activity.get("attachments") or []:
                content = att.get("cardContent") if isinstance(att, dict) else att
                val = powerfx.evaluate(content, scope) if isinstance(content, str) else content
                if isinstance(val, str):
                    try:
                        val = json.loads(val)
                    except json.JSONDecodeError:
                        pass
                msg.attachments.append({"contentType": "application/vnd.microsoft.card.adaptive", "content": val})
            for qr in activity.get("quickReplies") or []:
                msg.suggested_actions.append(powerfx.interpolate(str(qr.get("text", qr) if isinstance(qr, dict) else qr), scope))
            return msg
        return Message(text=str(activity))


@dataclass
class _Ctx:
    conv: Conversation
    frame: Frame
    out: list[Message]
    trace: Trace
    path: list[str]
    activity: dict[str, Any]
    system_extra: dict[str, Any]


# --------------------------------------------------------------------------- helpers

def _fn_name(prefix: str, name: str) -> str:
    return (prefix + "_" + re.sub(r"[^A-Za-z0-9_]+", "_", name)).strip("_")[:64]


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 1}


def _strip_init(name: str) -> str:
    return name[5:] if name.startswith("init:") else name


def _ci_get(obj: Any, key: str) -> Any:
    if not isinstance(obj, dict):
        return None
    if key in obj:
        return obj[key]
    lk = key.lower()
    for k, v in obj.items():
        if str(k).lower() == lk:
            return v
    return None


def _flow_input(v: Any) -> Any:
    if isinstance(v, float) and v.is_integer():
        return int(v)
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False, default=str)
    return v


def _short(v: Any, limit: int = 400) -> Any:
    s = json.dumps(v, ensure_ascii=False, default=str)
    return v if len(s) <= limit else s[:limit] + "…"


def _find_action_chain(actions: list[dict[str, Any]], action_id: str) -> list[tuple[list, int]] | None:
    """Ancestor chain [(list, index), ...] from the topic root down to the action with the given id."""
    for i, a in enumerate(actions):
        if str(a.get("id")) == action_id:
            return [(actions, i)]
        for key in ("actions", "elseActions"):
            sub = a.get(key)
            if isinstance(sub, list):
                r = _find_action_chain(sub, action_id)
                if r:
                    return [(actions, i)] + r
        for cond in a.get("conditions") or []:
            r = _find_action_chain(cond.get("actions") or [], action_id)
            if r:
                return [(actions, i)] + r
    return None


_YES = {"yes", "y", "yeah", "yep", "sure", "ok", "okay", "true", "correct", "right", "please", "absolutely"}
_NO = {"no", "n", "nope", "nah", "false", "not", "never", "negative", "cancel"}


def _entity_choices(entity: Any, bp: Blueprint) -> list[dict[str, Any]]:
    if isinstance(entity, dict):
        definition = entity.get("definition") or entity
        items = definition.get("items") or []
        return [{"id": str(i.get("id", i.get("displayName"))), "displayName": str(i.get("displayName", i.get("id"))),
                 "synonyms": [str(s) for s in (i.get("synonyms") or [])]} for i in items if isinstance(i, dict)]
    return []


def _parse_entity(raw: Any, entity: Any, choices: list[dict[str, Any]]) -> tuple[Any, bool]:
    if isinstance(raw, dict):
        return raw, True
    text = ("" if raw is None else str(raw)).strip()
    name = entity if isinstance(entity, str) else (entity.get("kind") if isinstance(entity, dict) else "")
    name = str(name or "")
    if choices:
        low = text.lower()
        for c in choices:
            if low in (c["displayName"].lower(), c["id"].lower()) or low in [s.lower() for s in c["synonyms"]]:
                return c["id"], True
        for c in choices:
            if low and (low in c["displayName"].lower() or c["displayName"].lower() in low):
                return c["id"], True
        return text, False
    if name == "BooleanPrebuiltEntity":
        low = re.sub(r"[^a-z ]", "", text.lower())
        words = set(low.split())
        if words & _YES:
            return True, True
        if words & _NO:
            return False, True
        return None, False
    if name == "NumberPrebuiltEntity":
        m = re.search(r"-?\d+(?:\.\d+)?", text.replace(",", ""))
        return (float(m.group()), True) if m else (None, False)
    if name == "EmailPrebuiltEntity":
        m = re.search(r"[\w.+-]+@[\w-]+\.[\w.-]+", text)
        return (m.group(), True) if m else (None, False)
    if name in ("DateTimePrebuiltEntity", "DatePrebuiltEntity"):
        return (text, bool(text))
    if name in ("UrlPrebuiltEntity",):
        m = re.search(r"https?://\S+", text)
        return (m.group(), True) if m else (None, False)
    return text, bool(text)

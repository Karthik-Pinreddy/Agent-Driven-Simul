"""Expose the Responses API through the analysis loop's chat client interface."""

from types import SimpleNamespace

from openai import OpenAI
from openai.types.chat import ChatCompletionMessage

from platform.errors import RunnerError


class _Message(ChatCompletionMessage):
    responses_items: list[dict]


def _convert_messages(messages: list[dict]) -> list[dict]:
    result = []
    for message in messages:
        role = message.get("role")
        if role in {"system", "user", "developer"}:
            result.append({"role": role, "content": message.get("content") or ""})
        elif role == "tool":
            result.append({"type": "function_call_output", "call_id": message["tool_call_id"],
                           "output": message.get("content") or ""})
        elif role == "assistant":
            calls = message.get("tool_calls") or []
            if "responses_items" in message:
                retained = {call["id"] for call in calls}
                result.extend(item for item in message["responses_items"]
                              if item.get("type") != "function_call" or item.get("call_id") in retained)
            else:
                if message.get("content"):
                    result.append({"role": "assistant", "content": message["content"]})
                result.extend({"type": "function_call", "call_id": call["id"],
                               "name": call["function"]["name"], "arguments": call["function"]["arguments"]}
                              for call in calls)
    return result


def _convert_tools(tools: list[dict]) -> list[dict]:
    return [{"type": "function", "name": tool["function"]["name"],
             "description": tool["function"].get("description", ""),
             "parameters": tool["function"].get("parameters", {"type": "object", "properties": {}}),
             "strict": tool["function"].get("strict", False)} for tool in tools]


class _Completions:
    def __init__(self, client: OpenAI):
        self.client = client

    def create(self, *, model: str, messages: list[dict], tools: list | None = None, tool_choice=None,
               parallel_tool_calls: bool = False, max_completion_tokens: int | None = None,
               timeout: float | None = None, **_ignored):
        arguments = {"model": model, "input": _convert_messages(messages), "store": False,
                     "include": ["reasoning.encrypted_content"]}
        if tools:
            arguments.update(tools=_convert_tools(tools), parallel_tool_calls=parallel_tool_calls)
            if tool_choice is not None:
                arguments["tool_choice"] = ({"type": "function", "name": tool_choice["function"]["name"]}
                                            if isinstance(tool_choice, dict) else tool_choice)
        if max_completion_tokens is not None:
            arguments["max_output_tokens"] = max_completion_tokens
        if timeout is not None:
            arguments["timeout"] = timeout
        response = self.client.responses.create(**arguments)
        if response.status not in {"completed", "incomplete"}:
            raise RunnerError("The model service did not complete the Responses API request.")
        items = [item.model_dump(mode="json", exclude_none=True) for item in response.output]
        calls = [{"id": item["call_id"], "type": "function", "function": {"name": item["name"],
                 "arguments": item["arguments"]}} for item in items if item.get("type") == "function_call"]
        content = []
        refusal = None
        for item in items:
            if item.get("type") != "message":
                continue
            for block in item.get("content") or []:
                if block.get("type") == "output_text":
                    content.append(block.get("text", ""))
                elif block.get("type") == "refusal":
                    refusal = block.get("refusal") or "Model refused the request."
        reason = getattr(response.incomplete_details, "reason", None) if response.status == "incomplete" else None
        finish_reason = ("content_filter" if refusal or reason == "content_filter" else
                         "length" if response.status == "incomplete" else "tool_calls" if calls else "stop")
        message = _Message(role="assistant", content="".join(content) or None, refusal=refusal,
                           tool_calls=calls or None, responses_items=items)
        return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason=finish_reason)],
                               usage=response.usage)


class ResponsesChatClient:
    def __init__(self, endpoint: str, key: str, *, timeout: float = 300.0):
        self.client = OpenAI(base_url=endpoint, api_key=key, timeout=timeout, max_retries=0)
        self.chat = SimpleNamespace(completions=_Completions(self.client))

    def __enter__(self) -> "ResponsesChatClient":
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.client.close()
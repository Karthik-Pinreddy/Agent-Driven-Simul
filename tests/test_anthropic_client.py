import json
import unittest
from unittest.mock import patch

import httpx
from openai import APIStatusError

from platform.agent.anthropic_client import AnthropicChatClient, _convert_messages, _convert_tools
from platform.agent.settings import AgentSettings
from platform.errors import RunnerError


def _transport(handler):
    return httpx.MockTransport(handler)


class AnthropicAdapterTests(unittest.TestCase):
    def client(self, handler) -> AnthropicChatClient:
        client = AnthropicChatClient("https://example.test/anthropic", "key")
        client.http = httpx.Client(base_url=client.base_url, transport=_transport(handler),
                                   headers={"x-api-key": "key", "anthropic-version": "2023-06-01"})
        return client

    def test_openai_history_becomes_system_plus_alternating_blocks(self) -> None:
        system, converted = _convert_messages([
            {"role": "system", "content": "rules"},
            {"role": "user", "content": "go"},
            {"role": "assistant", "content": None, "tool_calls": [{"id": "t1", "type": "function", "function": {"name": "read_file", "arguments": "{\"path\":\"a\"}"}}]},
            {"role": "tool", "tool_call_id": "t1", "content": "{\"lines\":[]}"},
            {"role": "tool", "tool_call_id": "t1", "content": "second"},
            {"role": "user", "content": "continue"},
        ])
        self.assertEqual(system, "rules")
        self.assertEqual([item["role"] for item in converted], ["user", "assistant", "user"])
        self.assertEqual(converted[1]["content"][0], {"type": "tool_use", "id": "t1", "name": "read_file", "input": {"path": "a"}})
        self.assertEqual([block["type"] for block in converted[2]["content"]], ["tool_result", "tool_result", "text"])
        tools = _convert_tools([{"type": "function", "function": {"name": "f", "description": "d", "parameters": {"type": "object", "properties": {}}}}])
        self.assertEqual(tools[0]["input_schema"], {"type": "object", "properties": {}})

    def test_tool_use_blocks_map_to_openai_tool_calls_and_usage(self) -> None:
        bodies = []

        def handler(request):
            bodies.append(json.loads(request.content))
            return httpx.Response(200, json={"model": "claude", "stop_reason": "tool_use", "usage": {"input_tokens": 10, "output_tokens": 5},
                                             "content": [{"type": "text", "text": "thinking"},
                                                         {"type": "tool_use", "id": "toolu_1", "name": "list_files", "input": {"repository_id": "r"}}]})

        with self.client(handler) as client:
            response = client.chat.completions.create(model="claude", messages=[{"role": "system", "content": "s"}, {"role": "user", "content": "u"}],
                                                      tools=[{"type": "function", "function": {"name": "list_files", "parameters": {"type": "object", "properties": {}}}}],
                                                      tool_choice="required", parallel_tool_calls=False, max_completion_tokens=100)
        self.assertEqual(response.usage.total_tokens, 15)
        self.assertEqual(response.choices[0].finish_reason, "tool_calls")
        call = response.choices[0].message.tool_calls[0]
        self.assertEqual((call.id, call.function.name, json.loads(call.function.arguments)), ("toolu_1", "list_files", {"repository_id": "r"}))
        dumped = response.choices[0].message.model_dump(exclude_none=True)
        self.assertEqual(dumped["tool_calls"][0]["function"]["name"], "list_files")
        self.assertEqual(bodies[0]["tool_choice"], {"type": "any"})
        self.assertEqual(bodies[0]["max_tokens"], 100)
        self.assertEqual(bodies[0]["system"], "s")

    def test_forced_choice_rejection_downgrades_to_auto_with_steering_and_retries_prose(self) -> None:
        bodies = []

        def handler(request):
            body = json.loads(request.content)
            bodies.append(body)
            if body.get("tool_choice", {}).get("type") in {"any", "tool"}:
                return httpx.Response(400, json={"type": "error", "error": {"type": "invalid_request_error", "message": 'tool_choice: type "tool" and "any" are not supported for this model.'}})
            if len(bodies) == 2:
                return httpx.Response(200, json={"stop_reason": "end_turn", "usage": {}, "content": [{"type": "text", "text": "Sure, here is prose."}]})
            return httpx.Response(200, json={"stop_reason": "tool_use", "usage": {},
                                             "content": [{"type": "tool_use", "id": "toolu_2", "name": "save_setup_progress", "input": {}}]})

        with self.client(handler) as client:
            response = client.chat.completions.create(model="claude", messages=[{"role": "user", "content": "u"}],
                                                      tools=[{"type": "function", "function": {"name": "save_setup_progress", "parameters": {"type": "object", "properties": {}}}}],
                                                      tool_choice={"type": "function", "function": {"name": "save_setup_progress"}})
            self.assertFalse(client.forcing_supported)
        self.assertEqual([body["tool_choice"]["type"] for body in bodies], ["tool", "auto", "auto"])
        self.assertIn("save_setup_progress", bodies[1]["system"])
        self.assertEqual(bodies[2]["messages"][-1]["content"][0]["text"][:14], "That was prose")
        self.assertEqual(response.choices[0].message.tool_calls[0].function.name, "save_setup_progress")

    def test_forced_tool_on_an_auto_only_deployment_offers_only_that_tool_and_rejects_other_calls(self) -> None:
        bodies = []
        tools = [{"type": "function", "function": {"name": name, "parameters": {"type": "object", "properties": {}}}}
                 for name in ("read_source", "save_setup_progress", "finish_analysis")]

        def handler(request):
            body = json.loads(request.content)
            bodies.append(body)
            if len(bodies) == 1:
                return httpx.Response(200, json={"stop_reason": "tool_use", "usage": {},
                                                 "content": [{"type": "tool_use", "id": "toolu_9", "name": "read_source", "input": {"path": "x"}}]})
            return httpx.Response(200, json={"stop_reason": "tool_use", "usage": {},
                                             "content": [{"type": "tool_use", "id": "toolu_2", "name": "save_setup_progress", "input": {}}]})

        with self.client(handler) as client:
            client.forcing_supported = False
            response = client.chat.completions.create(model="claude", messages=[{"role": "user", "content": "u"}], tools=tools,
                                                      tool_choice={"type": "function", "function": {"name": "save_setup_progress"}})
        self.assertEqual([[tool["name"] for tool in body["tools"]] for body in bodies], [["save_setup_progress"]] * 2)
        retry = bodies[1]["messages"]
        self.assertEqual(retry[-2]["content"][0], {"type": "tool_use", "id": "toolu_9", "name": "read_source", "input": {"path": "x"}})
        self.assertEqual((retry[-1]["content"][0]["type"], retry[-1]["content"][0]["tool_use_id"], retry[-1]["content"][0]["is_error"]), ("tool_result", "toolu_9", True))
        self.assertIn("called a different tool", retry[-1]["content"][1]["text"])
        self.assertEqual(response.choices[0].message.tool_calls[0].function.name, "save_setup_progress")
        with self.client(handler) as client:
            client.forcing_supported = False
            bodies.clear()
            client.chat.completions.create(model="claude", messages=[{"role": "user", "content": "u"}], tools=tools, tool_choice="required")
        self.assertEqual(len(bodies[0]["tools"]), 3)

    def test_string_encoded_container_arguments_are_decoded_using_the_tool_schema(self) -> None:
        tools = [{"type": "function", "function": {"name": "save_setup_progress", "parameters": {
            "type": "object", "properties": {"repositories": {"type": "array"}, "unresolved": {"type": "string"}, "offset": {"type": "integer"}}}}}]

        def handler(request):
            return httpx.Response(200, json={"stop_reason": "tool_use", "usage": {}, "content": [{"type": "tool_use", "id": "toolu_3", "name": "save_setup_progress",
                                             "input": {"repositories": "[{\"repository_id\": \"r\"}]", "unresolved": "[]", "offset": "120"}}]})

        with self.client(handler) as client:
            response = client.chat.completions.create(model="claude", messages=[{"role": "user", "content": "u"}], tools=tools)
        self.assertEqual(json.loads(response.choices[0].message.tool_calls[0].function.arguments),
                         {"repositories": [{"repository_id": "r"}], "unresolved": "[]", "offset": 120})

    def test_other_errors_surface_as_openai_status_errors_for_the_retry_logic(self) -> None:
        def handler(request):
            return httpx.Response(429, headers={"retry-after": "3"}, json={"type": "error", "error": {"type": "rate_limit_error", "message": "slow down"}})

        with self.client(handler) as client, self.assertRaises(APIStatusError) as caught:
            client.chat.completions.create(model="claude", messages=[{"role": "user", "content": "u"}])
        self.assertEqual(caught.exception.status_code, 429)
        self.assertEqual(caught.exception.response.headers["retry-after"], "3")

    def test_settings_detect_anthropic_endpoints_and_normalise_the_base_url(self) -> None:
        cases = {
            "https://res.services.ai.azure.com/anthropic/v1/messages": "https://res.services.ai.azure.com/anthropic",
            "https://res.services.ai.azure.com/anthropic": "https://res.services.ai.azure.com/anthropic",
            "https://res.services.ai.azure.com/anthropic/v1": "https://res.services.ai.azure.com/anthropic",
            "https://api.anthropic.com": "https://api.anthropic.com",
        }
        for given, expected in cases.items():
            with self.subTest(given=given), patch("platform.agent.settings.dotenv_values", return_value={
                    "SANDBOX_MODEL_ENDPOINT": given, "SANDBOX_MODEL_NAME": "claude", "SANDBOX_MODEL_API_KEY": "k"}), \
                    patch.dict("os.environ", {}, clear=True):
                settings = AgentSettings.load()
                self.assertEqual((settings.provider, settings.endpoint, settings.api_version), ("anthropic", expected, ""))
                self.assertIsInstance(settings.client(), AnthropicChatClient)
        with patch("platform.agent.settings.dotenv_values", return_value={
                "SANDBOX_MODEL_ENDPOINT": "https://res.services.ai.azure.com/models", "SANDBOX_MODEL_NAME": "claude",
                "SANDBOX_MODEL_API_KEY": "k", "SANDBOX_MODEL_PROVIDER": "anthropic"}), patch.dict("os.environ", {}, clear=True):
            self.assertEqual(AgentSettings.load().endpoint, "https://res.services.ai.azure.com/models/anthropic")
        with patch("platform.agent.settings.dotenv_values", return_value={
                "SANDBOX_MODEL_ENDPOINT": "https://x.openai.azure.com", "SANDBOX_MODEL_NAME": "gpt", "SANDBOX_MODEL_API_KEY": "k",
                "SANDBOX_MODEL_PROVIDER": "bogus"}), patch.dict("os.environ", {}, clear=True), self.assertRaises(RunnerError):
            AgentSettings.load()


if __name__ == "__main__":
    unittest.main()

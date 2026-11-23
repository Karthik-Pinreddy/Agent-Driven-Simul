import json
import unittest

from platform.errors import RunnerError
from platform.mocks import (MOCK_PACKS, detect_mock_pack, mapping_files, mock_endpoint_value, mock_limitation, mock_service,
                            mock_service_name, route_mappings, validate_routes)


class MockPackTests(unittest.TestCase):
    def test_every_pack_renders_valid_wiremock_mappings(self) -> None:
        for name, factory in MOCK_PACKS.items():
            with self.subTest(pack=name):
                mappings = factory()
                self.assertTrue(mappings)
                for mapping in mappings:
                    self.assertIn(mapping["request"]["method"], {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"})
                    self.assertTrue(mapping["request"]["urlPathPattern"].startswith("/"))
                    self.assertTrue(100 <= mapping["response"]["status"] <= 599)
                files = mapping_files(name, [])
                for content in files.values():
                    json.loads(content)
                self.assertTrue(any(key.startswith("10-") for key in files))
                self.assertEqual("90-fallback.json" in files, name != "generic_http")

    def test_detection_prefers_specific_sdk_markers_over_generic(self) -> None:
        self.assertEqual(detect_mock_pack(["from openai import AzureOpenAI\nclient = AzureOpenAI(azure_endpoint=url)"]), "azure_openai")
        self.assertEqual(detect_mock_pack(["from openai import OpenAI\nclient = OpenAI()"]), "openai")
        self.assertEqual(detect_mock_pack(["from azure.search.documents import SearchClient"]), "azure_search")
        self.assertEqual(detect_mock_pack(["from azure.storage.filedatalake import DataLakeServiceClient"]), "datalake")
        self.assertEqual(detect_mock_pack(["requests.post(BASE_URL + '/orders')"]), "generic_http")
        self.assertEqual(detect_mock_pack([], "Azure Key Vault"), "azure_keyvault")
        self.assertEqual(detect_mock_pack([None, 42]), "generic_http")

    def test_mock_service_names_and_endpoints_are_stable_dns_labels(self) -> None:
        self.assertEqual(mock_service_name("Azure OpenAI (chat)"), "mock-azure-openai-chat")
        self.assertEqual(mock_endpoint_value("Azure OpenAI (chat)"), "http://mock-azure-openai-chat:8080")
        service = mock_service("Azure OpenAI (chat)")
        self.assertEqual(service["fidelity"], "mocked")
        self.assertEqual(service["readiness"]["probe"], "http")
        self.assertEqual(service["readiness"]["path"], "/__admin/health")
        self.assertIn("stand-in", mock_limitation("Azure OpenAI", "azure_openai"))

    def test_planner_routes_are_bounded_static_and_validated(self) -> None:
        routes = validate_routes([{"dependency": "orders-api", "method": "get", "path_pattern": "/orders/[0-9]+",
                                   "status": 200, "json_body": {"id": 1, "status": "shipped"}},
                                  {"dependency": "orders-api", "method": "POST", "path_pattern": "/orders", "status": 201,
                                   "json_body": '{"id": 2}'}])
        self.assertEqual(routes[0]["method"], "GET")
        self.assertEqual(routes[1]["json_body"], {"id": 2})
        mappings = route_mappings(routes)
        self.assertEqual(mappings[0]["request"]["urlPathPattern"], "/orders/[0-9]+")
        self.assertEqual(mappings[1]["response"]["jsonBody"], {"id": 2})
        files = mapping_files("generic_http", routes)
        self.assertIn("00-planned-routes.json", files)
        self.assertEqual(validate_routes(None), [])
        for bad in ([{"dependency": "x", "method": "GET", "path_pattern": "orders", "status": 200, "json_body": {}}],
                    [{"dependency": "x", "method": "TRACE", "path_pattern": "/", "status": 200, "json_body": {}}],
                    [{"dependency": "x", "method": "GET", "path_pattern": "/(", "status": 200, "json_body": {}}],
                    [{"dependency": "x", "method": "GET", "path_pattern": "/", "status": 200, "json_body": {}, "body": "x"}],
                    [{"dependency": "x", "method": "GET", "path_pattern": "/", "status": 200, "body": "{{request.path}}"}],
                    [{"dependency": "", "method": "GET", "path_pattern": "/", "status": 200, "json_body": {}}],
                    [{"dependency": "x", "method": "GET", "path_pattern": "/", "status": 999, "json_body": {}}]):
            with self.subTest(bad=bad), self.assertRaises(RunnerError):
                validate_routes(bad)
        with self.assertRaises(RunnerError):
            mapping_files("unknown", [])


if __name__ == "__main__":
    unittest.main()

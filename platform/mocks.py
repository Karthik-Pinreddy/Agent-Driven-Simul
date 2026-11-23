"""Mock external HTTP services with WireMock so an upload runs offline.

A mock is a stand-in, not the real service. Every mocked dependency carries that limitation into
the plan. Packs cover high-frequency SaaS surfaces deterministically; the planner may add bounded
routes for an API the packs do not know. Nothing here contacts the real service.
"""

import json
import re

from platform.errors import RunnerError

MOCK_IMAGE = "wiremock/wiremock:3.9.1"
MOCK_PORT = 8080
MOCK_MEMORY_MB = 256
MOCK_CPUS = 0.5
MOCK_KEY = "sandbox-mock-key"
MOCK_PREFIX = "mock-"
MOCK_ROOT = "/tmp/wiremock"
MAPPINGS_DIR = MOCK_ROOT + "/mappings"
RECORDINGS_FLAG = "--record-mappings"
MAX_ROUTES = 64
MAX_BODY_BYTES = 16000

# Client libraries, SDK namespaces, and host fragments that identify a mockable external surface.
# A variable or folder name alone is not evidence; these are read from source text.
MOCK_MARKERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("azure_openai", ("AzureOpenAI", "openai.azure.com", "azure-openai", "AZURE_OPENAI", "AzureChatOpenAI", "AzureOpenAIEmbeddings",
                      "Azure.AI.OpenAI", "@azure/openai")),
    ("openai", ("from openai", "import openai", "openai.OpenAI", "OpenAI(", "api.openai.com", "ChatOpenAI", "OpenAIEmbeddings",
                "require('openai')", 'require("openai")', "from 'openai'", 'from "openai"')),
    ("azure_search", ("azure.search.documents", "SearchClient", "SearchIndexClient", "search.windows.net", "Azure.Search.Documents",
                      "@azure/search-documents", "AzureSearch")),
    ("azure_keyvault", ("azure.keyvault", "SecretClient", "vault.azure.net", "Azure.Security.KeyVault", "@azure/keyvault-secrets")),
    ("azure_appconfig", ("azure.appconfiguration", "AzureAppConfigurationClient", "azconfig.io", "Azure.Data.AppConfiguration",
                         "@azure/app-configuration")),
    ("msgraph", ("msgraph", "graph.microsoft.com", "GraphServiceClient", "Microsoft.Graph", "@microsoft/microsoft-graph-client")),
    ("datalake", ("azure.storage.filedatalake", "DataLakeServiceClient", "DataLakeFileClient", "dfs.core.windows.net",
                  "Azure.Storage.Files.DataLake", "@azure/storage-file-datalake")),
    ("anthropic", ("import anthropic", "from anthropic", "api.anthropic.com", "Anthropic(", "ChatAnthropic")),
    ("azure_content_safety", ("azure.ai.contentsafety", "ContentSafetyClient", "cognitiveservices.azure.com/contentsafety", "CONTENT_SAFETY")),
    ("azure_document_intelligence", ("azure.ai.formrecognizer", "azure.ai.documentintelligence", "DocumentAnalysisClient",
                                     "DocumentIntelligenceClient", "FormRecognizerClient")),
)

PACK_LABELS = {
    "azure_openai": "Azure OpenAI", "openai": "OpenAI", "azure_search": "Azure AI Search", "azure_keyvault": "Azure Key Vault",
    "azure_appconfig": "Azure App Configuration", "msgraph": "Microsoft Graph", "datalake": "Azure Data Lake Storage Gen2",
    "anthropic": "Anthropic", "azure_content_safety": "Azure AI Content Safety",
    "azure_document_intelligence": "Azure AI Document Intelligence", "generic_http": "generic HTTP API",
}

_JSON_HEADERS = {"Content-Type": "application/json"}


def _mapping(method: str, pattern: str, body: object, status: int = 200, *, priority: int = 5,
             headers: dict | None = None, templated: bool = True) -> dict:
    response = {"status": status, "headers": {**_JSON_HEADERS, **(headers or {})}}
    if isinstance(body, (dict, list)):
        response["jsonBody"] = body
    elif body is not None:
        response["body"] = str(body)
    if templated:
        response["transformers"] = ["response-template"]
    return {"priority": priority, "request": {"method": method, "urlPathPattern": pattern}, "response": response}


def _chat_completion_body(prefix: str = "chatcmpl") -> dict:
    return {
        "id": prefix + "-sandbox-{{randomValue length=12 type='ALPHANUMERIC'}}", "object": "chat.completion",
        "created": "{{now format='unix'}}", "model": "{{request.path.[2]}}",
        "choices": [{"index": 0, "finish_reason": "stop",
                     "message": {"role": "assistant",
                                 "content": "[sandbox mock] This is a stubbed completion. The real model was not called."}}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


def _embedding_body() -> dict:
    return {"object": "list", "model": "sandbox-embedding",
            "data": [{"object": "embedding", "index": 0, "embedding": [0.01] * 16}],
            "usage": {"prompt_tokens": 1, "total_tokens": 1}}


def _pack_azure_openai() -> list[dict]:
    return [
        _mapping("POST", "/openai/deployments/[^/]+/chat/completions", _chat_completion_body()),
        _mapping("POST", "/openai/deployments/[^/]+/completions",
                 {"id": "cmpl-sandbox", "object": "text_completion", "created": "{{now format='unix'}}", "model": "{{request.path.[2]}}",
                  "choices": [{"text": "[sandbox mock] stubbed completion", "index": 0, "finish_reason": "stop"}],
                  "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}),
        _mapping("POST", "/openai/deployments/[^/]+/embeddings", _embedding_body()),
        _mapping("GET", "/openai/deployments", {"object": "list", "data": [{"id": "sandbox-deployment", "model": "sandbox", "status": "succeeded"}]}),
        _mapping("GET", "/openai/models", {"object": "list", "data": [{"id": "sandbox", "object": "model"}]}),
        # The v1-style Azure surface routes the same paths without the deployments segment.
        _mapping("POST", "/openai/v1/chat/completions", _chat_completion_body()),
        _mapping("POST", "/openai/v1/embeddings", _embedding_body()),
    ]


def _pack_openai() -> list[dict]:
    return [
        _mapping("POST", "/v1/chat/completions", _chat_completion_body()),
        _mapping("POST", "/v1/completions",
                 {"id": "cmpl-sandbox", "object": "text_completion", "created": "{{now format='unix'}}", "model": "sandbox",
                  "choices": [{"text": "[sandbox mock] stubbed completion", "index": 0, "finish_reason": "stop"}],
                  "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}),
        _mapping("POST", "/v1/embeddings", _embedding_body()),
        _mapping("POST", "/v1/responses",
                 {"id": "resp-sandbox", "object": "response", "status": "completed", "model": "sandbox",
                  "output": [{"type": "message", "role": "assistant",
                              "content": [{"type": "output_text", "text": "[sandbox mock] stubbed response"}]}],
                  "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}}),
        _mapping("GET", "/v1/models", {"object": "list", "data": [{"id": "sandbox", "object": "model", "owned_by": "sandbox"}]}),
        _mapping("GET", "/v1/models/[^/]+", {"id": "{{request.path.[2]}}", "object": "model", "owned_by": "sandbox"}),
    ]


def _pack_anthropic() -> list[dict]:
    return [
        _mapping("POST", "/v1/messages",
                 {"id": "msg-sandbox", "type": "message", "role": "assistant", "model": "sandbox",
                  "content": [{"type": "text", "text": "[sandbox mock] stubbed message"}], "stop_reason": "end_turn",
                  "usage": {"input_tokens": 1, "output_tokens": 1}}),
    ]


def _pack_azure_search() -> list[dict]:
    index = {"name": "{{request.path.[1]}}", "fields": [{"name": "id", "type": "Edm.String", "key": True}]}
    return [
        _mapping("GET", "/indexes", {"value": []}),
        _mapping("GET", "/indexes\\('[^']+'\\)", index),
        _mapping("GET", "/indexes/[^/]+", index),
        _mapping("PUT", "/indexes\\('[^']+'\\)", index, 201),
        _mapping("PUT", "/indexes/[^/]+", index, 201),
        _mapping("POST", "/indexes", index, 201),
        _mapping("DELETE", "/indexes\\('[^']+'\\)", None, 204, templated=False),
        _mapping("POST", "/indexes\\('[^']+'\\)/docs/search\\.post\\.search", {"@odata.count": 0, "value": []}),
        _mapping("POST", "/indexes/[^/]+/docs/search\\.post\\.search", {"@odata.count": 0, "value": []}),
        _mapping("GET", "/indexes\\('[^']+'\\)/docs", {"@odata.count": 0, "value": []}),
        _mapping("GET", "/indexes/[^/]+/docs", {"@odata.count": 0, "value": []}),
        _mapping("GET", "/indexes\\('[^']+'\\)/docs/\\$count", "0", headers={"Content-Type": "text/plain"}, templated=False),
        _mapping("POST", "/indexes\\('[^']+'\\)/docs/search\\.index", {"value": [{"key": "sandbox", "status": True, "statusCode": 200}]}),
        _mapping("POST", "/indexes/[^/]+/docs/search\\.index", {"value": [{"key": "sandbox", "status": True, "statusCode": 200}]}),
        _mapping("POST", "/indexes\\('[^']+'\\)/docs/index", {"value": [{"key": "sandbox", "status": True, "statusCode": 200}]}),
        _mapping("GET", "/indexers.*", {"value": []}),
        _mapping("GET", "/datasources.*", {"value": []}),
        _mapping("GET", "/skillsets.*", {"value": []}),
        _mapping("GET", "/servicestats", {"counters": {"documentCount": {"usage": 0}}, "limits": {}}),
    ]


def _pack_azure_keyvault() -> list[dict]:
    secret = {"value": "sandbox-mock-secret", "id": "http://{{request.host}}/secrets/{{request.path.[1]}}/sandbox",
              "attributes": {"enabled": True}}
    return [
        _mapping("GET", "/secrets/[^/]+(/[^/]+)?", secret),
        _mapping("PUT", "/secrets/[^/]+", secret),
        _mapping("GET", "/secrets", {"value": [], "nextLink": None}),
        _mapping("GET", "/keys/[^/]+(/[^/]+)?", {"key": {"kid": "http://{{request.host}}/keys/{{request.path.[1]}}/sandbox", "kty": "RSA"}, "attributes": {"enabled": True}}),
        _mapping("GET", "/certificates/[^/]+(/[^/]+)?", {"id": "http://{{request.host}}/certificates/{{request.path.[1]}}/sandbox", "attributes": {"enabled": True}}),
    ]


def _pack_azure_appconfig() -> list[dict]:
    return [
        _mapping("GET", "/kv", {"items": []}),
        _mapping("GET", "/kv/[^/]+", {"key": "{{request.path.[1]}}", "value": "sandbox-mock-value", "content_type": "", "etag": "sandbox", "locked": False}),
        _mapping("PUT", "/kv/[^/]+", {"key": "{{request.path.[1]}}", "value": "sandbox-mock-value", "etag": "sandbox", "locked": False}),
        _mapping("GET", "/keys", {"items": []}),
        _mapping("GET", "/labels", {"items": []}),
    ]


def _pack_msgraph() -> list[dict]:
    user = {"id": "00000000-0000-0000-0000-000000000001", "displayName": "Sandbox User", "mail": "sandbox@example.test",
            "userPrincipalName": "sandbox@example.test"}
    return [
        _mapping("GET", "/v1\\.0/me", user),
        _mapping("GET", "/v1\\.0/users", {"value": [user]}),
        _mapping("GET", "/v1\\.0/users/[^/]+", user),
        _mapping("GET", "/v1\\.0/groups", {"value": []}),
        _mapping("GET", "/v1\\.0/.*", {"value": []}, priority=9),
        _mapping("POST", "/v1\\.0/.*", {"id": "sandbox"}, 201, priority=9),
    ]


def _pack_datalake() -> list[dict]:
    """Gen2 DFS endpoint. Blob-protocol access to the same account should use the Azurite emulator instead."""
    return [
        _mapping("GET", "/", {"filesystems": [{"name": "sandbox", "lastModified": "Thu, 01 Jan 2026 00:00:00 GMT"}]}),
        _mapping("PUT", "/[^/]+", None, 201, headers={"ETag": "\"sandbox\"", "Last-Modified": "Thu, 01 Jan 2026 00:00:00 GMT"}, templated=False),
        _mapping("HEAD", "/[^/]+", None, 200, headers={"x-ms-properties": ""}, templated=False),
        _mapping("GET", "/[^/]+", {"paths": []}),
        _mapping("PUT", "/[^/]+/.+", None, 201, headers={"ETag": "\"sandbox\"", "Last-Modified": "Thu, 01 Jan 2026 00:00:00 GMT"}, templated=False),
        _mapping("PATCH", "/[^/]+/.+", None, 202, templated=False),
        _mapping("HEAD", "/[^/]+/.+", None, 200, headers={"Content-Length": "0", "x-ms-resource-type": "file"}, templated=False),
        _mapping("GET", "/[^/]+/.+", "", 200, headers={"Content-Type": "application/octet-stream", "Content-Length": "0"}, templated=False),
        _mapping("DELETE", "/[^/]+/.+", None, 200, templated=False),
        _mapping("DELETE", "/[^/]+", None, 202, templated=False),
    ]


def _pack_azure_content_safety() -> list[dict]:
    categories = [{"category": name, "severity": 0} for name in ("Hate", "SelfHarm", "Sexual", "Violence")]
    return [
        _mapping("POST", "/contentsafety/text:analyze", {"categoriesAnalysis": categories, "blocklistsMatch": []}),
        _mapping("POST", "/contentsafety/image:analyze", {"categoriesAnalysis": categories}),
        _mapping("POST", "/contentsafety/text:shieldPrompt", {"userPromptAnalysis": {"attackDetected": False}, "documentsAnalysis": []}),
    ]


def _pack_azure_document_intelligence() -> list[dict]:
    result = {"status": "succeeded", "createdDateTime": "2026-01-01T00:00:00Z", "lastUpdatedDateTime": "2026-01-01T00:00:00Z",
              "analyzeResult": {"apiVersion": "sandbox", "modelId": "{{request.path.[2]}}", "content": "[sandbox mock] no document text",
                                "pages": [], "paragraphs": [], "tables": [], "keyValuePairs": [], "documents": []}}
    return [
        _mapping("POST", "/(formrecognizer|documentintelligence)/documentModels/[^/]+:analyze", None, 202,
                 headers={"Operation-Location": "http://{{request.host}}/{{request.path.[0]}}/documentModels/{{request.path.[2]}}/analyzeResults/sandbox"}),
        _mapping("GET", "/(formrecognizer|documentintelligence)/documentModels/[^/]+/analyzeResults/[^/]+", result),
        _mapping("GET", "/(formrecognizer|documentintelligence)/documentModels/[^/]+", {"modelId": "{{request.path.[2]}}", "createdDateTime": "2026-01-01T00:00:00Z"}),
    ]


def _pack_generic_http() -> list[dict]:
    return [
        _mapping("GET", "/.*", {"sandbox_mock": True, "path": "{{request.path}}", "items": []}, priority=10),
        _mapping("POST", "/.*", {"sandbox_mock": True, "id": "sandbox-{{randomValue length=8 type='ALPHANUMERIC'}}", "status": "accepted"}, 200, priority=10),
        _mapping("PUT", "/.*", {"sandbox_mock": True, "status": "updated"}, 200, priority=10),
        _mapping("PATCH", "/.*", {"sandbox_mock": True, "status": "updated"}, 200, priority=10),
        _mapping("DELETE", "/.*", None, 204, priority=10, templated=False),
        _mapping("HEAD", "/.*", None, 200, priority=10, templated=False),
    ]


MOCK_PACKS = {
    "azure_openai": _pack_azure_openai, "openai": _pack_openai, "anthropic": _pack_anthropic,
    "azure_search": _pack_azure_search, "azure_keyvault": _pack_azure_keyvault, "azure_appconfig": _pack_azure_appconfig,
    "msgraph": _pack_msgraph, "datalake": _pack_datalake, "azure_content_safety": _pack_azure_content_safety,
    "azure_document_intelligence": _pack_azure_document_intelligence, "generic_http": _pack_generic_http,
}


def detect_mock_pack(text_sources, dependency_name: str = "") -> str:
    """Choose the pack whose client markers appear in the component's source. Unknown APIs get the generic pack."""
    scores: dict[str, int] = {}
    for text in text_sources:
        if not isinstance(text, str):
            continue
        for pack, markers in MOCK_MARKERS:
            hits = sum(1 for marker in markers if marker in text)
            if hits:
                scores[pack] = scores.get(pack, 0) + hits
    compact = re.sub(r"[^a-z0-9]", "", dependency_name.casefold())
    for pack, _markers in MOCK_MARKERS:
        token = pack.replace("_", "")
        short = token.removeprefix("azure")
        if compact and (token in compact or (len(short) > 5 and short in compact)):
            scores[pack] = scores.get(pack, 0) + 2
    if not scores:
        return "generic_http"
    # Azure OpenAI client text also contains plain OpenAI markers; prefer the more specific pack on a tie or better.
    if "azure_openai" in scores and scores.get("openai", 0) <= scores["azure_openai"] + 1:
        scores.pop("openai", None)
    return max(scores, key=lambda item: (scores[item], item))


def mock_service_name(dependency_name: str) -> str:
    stem = re.sub(r"[^a-z0-9]+", "-", dependency_name.casefold()).strip("-")[:30] or "service"
    return MOCK_PREFIX + stem


def mock_limitation(dependency_name: str, pack: str) -> str:
    return (f"{dependency_name} is a WireMock stand-in ({PACK_LABELS.get(pack, pack)} pack). Responses are canned placeholders; "
            "the real service was not called, and its behaviour, data, and authentication are not reproduced.")


def validate_routes(routes: object) -> list[dict]:
    """Planner-supplied routes for an API without a pack. Bounded, static, non-executable."""
    if routes is None:
        return []
    if not isinstance(routes, list) or len(routes) > MAX_ROUTES:
        raise RunnerError(f"mock_routes must be an array of at most {MAX_ROUTES} entries.")
    result = []
    for route in routes:
        if not isinstance(route, dict) or set(route) - {"dependency", "method", "path_pattern", "status", "json_body", "content_type", "body"}:
            raise RunnerError("Each mock route needs dependency, method, path_pattern, status, and a json_body or body.")
        dependency = route.get("dependency")
        method = str(route.get("method") or "").upper()
        pattern = route.get("path_pattern")
        status = route.get("status", 200)
        if not isinstance(dependency, str) or not dependency.strip():
            raise RunnerError("A mock route must name the external dependency it stands in for.")
        if method not in {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}:
            raise RunnerError("A mock route method must be a standard HTTP method.")
        if not isinstance(pattern, str) or not pattern.startswith("/") or len(pattern) > 500 or any(char in pattern for char in " \r\n\0"):
            raise RunnerError("A mock route path_pattern must be an absolute path regex without whitespace.")
        try:
            re.compile(pattern)
        except re.error:
            raise RunnerError("A mock route path_pattern must be a valid regular expression.") from None
        if type(status) is not int or not 100 <= status <= 599:
            raise RunnerError("A mock route status must be an HTTP status code.")
        body = route.get("json_body")
        raw = route.get("body")
        if body is not None and raw is not None:
            raise RunnerError("A mock route has either json_body or body, not both.")
        if isinstance(body, str):
            try:
                body = json.loads(body)
            except ValueError:
                raise RunnerError("A mock route json_body must be JSON.") from None
        encoded = json.dumps(body) if body is not None else (raw or "")
        if len(encoded.encode("utf-8")) > MAX_BODY_BYTES:
            raise RunnerError(f"A mock route body exceeds {MAX_BODY_BYTES} bytes.")
        if "{{" in encoded:
            raise RunnerError("Mock route bodies are static; templates are not allowed.")
        content_type = route.get("content_type") or ("application/json" if body is not None else "text/plain")
        if not isinstance(content_type, str) or not re.fullmatch(r"[\w.+-]+/[\w.+-]+(;\s*charset=[\w-]+)?", content_type):
            raise RunnerError("A mock route content_type must be a media type.")
        result.append({"dependency": dependency.strip(), "method": method, "path_pattern": pattern, "status": status,
                       "json_body": body, "body": raw if body is None else None, "content_type": content_type})
    return result


def route_mappings(routes: list[dict]) -> list[dict]:
    mappings = []
    for index, route in enumerate(routes):
        response = {"status": route["status"], "headers": {"Content-Type": route["content_type"]}}
        if route.get("json_body") is not None:
            response["jsonBody"] = route["json_body"]
        elif route.get("body"):
            response["body"] = route["body"]
        mappings.append({"priority": 1, "name": f"planned-route-{index}",
                         "request": {"method": route["method"], "urlPathPattern": route["path_pattern"]}, "response": response})
    return mappings


def mapping_files(pack: str, routes: list[dict]) -> dict[str, bytes]:
    """WireMock mapping files for one mocked dependency: planned routes first, then the pack, then a catch-all."""
    if pack not in MOCK_PACKS:
        raise RunnerError(f"Unknown mock pack {pack}.")
    files = {}
    if routes:
        files["00-planned-routes.json"] = json.dumps({"mappings": route_mappings(routes)}, indent=2).encode("utf-8")
    files[f"10-{pack}.json"] = json.dumps({"mappings": MOCK_PACKS[pack]()}, indent=2).encode("utf-8")
    if pack != "generic_http":
        # An unmatched call still answers, so an unexpected endpoint is visible in the request journal instead of a hang.
        files["90-fallback.json"] = json.dumps({"mappings": _pack_generic_http()}, indent=2).encode("utf-8")
    return files


def mock_service(dependency_name: str) -> dict:
    # The official image appends $WIREMOCK_OPTIONS to its command; a service command cannot start with an option.
    return {"name": mock_service_name(dependency_name), "image": MOCK_IMAGE, "fidelity": "mocked",
            "readiness": {"probe": "http", "port": MOCK_PORT, "path": "/__admin/health", "status": [200], "timeout": 90},
            "user": "10001:10001", "memory_mb": MOCK_MEMORY_MB, "cpus": MOCK_CPUS,
            "environment": {"WIREMOCK_OPTIONS": f"--root-dir {MOCK_ROOT} --global-response-templating --disable-banner --max-request-journal-entries 2000"}}


def mock_endpoint_value(dependency_name: str) -> str:
    return f"http://{mock_service_name(dependency_name)}:{MOCK_PORT}"

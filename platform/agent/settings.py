"""Operator model settings, source redaction, and source ordering for the analysis loop."""

import json
import os
import re
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import PurePosixPath
from urllib.parse import urlsplit

from detect_secrets.core.scan import scan_line
from detect_secrets.plugins.high_entropy_strings import HighEntropyStringsPlugin
from detect_secrets.settings import default_settings, get_plugins
from dotenv import dotenv_values
from openai import AzureOpenAI, OpenAI

from platform import ROOT
from platform.compatibility import DEFAULT_DOCUMENTATION_HOSTS
from platform.discovery import is_environment_template
from platform.errors import RunnerError
from platform.agent._common import _SCAN_LOCK, _SOURCE_BATCH_BYTES, _SOURCE_HINTS, _DEFERRED_SOURCE_DIRS

@dataclass(frozen=True)
class AgentSettings:
    provider: str
    endpoint: str
    model: str
    key: str = field(repr=False)
    api_version: str
    max_calls: int = 96
    timeout: int = 1800
    token_limit: int | None = None
    max_completion_tokens: int | None = None
    context_limit_bytes: int | None = None
    checkpoint_bytes: int | None = None
    max_invalid_finalizations: int | None = None
    documentation_hosts: tuple[str, ...] = DEFAULT_DOCUMENTATION_HOSTS
    insecure_ssl: bool = False

    @classmethod
    def load(cls) -> "AgentSettings":
        try:
            configuration = {**dotenv_values(ROOT / ".env", interpolate=False), **os.environ}
        except (OSError, UnicodeError) as error:
            raise RunnerError("The local model configuration could not be read.") from error
        endpoint = configuration.get("SANDBOX_MODEL_ENDPOINT") or ""
        model = configuration.get("SANDBOX_MODEL_NAME") or configuration.get("SANDBOX_MODEL_DEPLOYMENT") or ""
        key = configuration.get("SANDBOX_MODEL_API_KEY") or ""
        version = configuration.get("SANDBOX_MODEL_API_VERSION") or ""
        if not all((endpoint, model, key)):
            raise RunnerError("Configure the model endpoint, model name, and API key in the local .env file.")
        try:
            parsed = urlsplit(endpoint)
            valid = (parsed.scheme == "https" and parsed.hostname and not parsed.username and not parsed.password
                     and not parsed.query and not parsed.fragment and "\\" not in endpoint
                     and not any(character.isspace() or ord(character) < 32 for character in endpoint)
                     and (parsed.port is None or 1 <= parsed.port <= 65535))
        except ValueError:
            valid = False
        if not valid:
            raise RunnerError("The operator's model endpoint must be an HTTPS URL without embedded credentials or query parameters.")
        version_one = parsed.path.rstrip("/").endswith("/v1")
        path = parsed.path.rstrip("/")
        explicit = (configuration.get("SANDBOX_MODEL_PROVIDER") or "").strip().lower()
        if explicit and explicit not in {"anthropic", "azure_openai", "openai_compatible", "openai_responses"}:
            raise RunnerError("SANDBOX_MODEL_PROVIDER must be anthropic, azure_openai, openai_compatible, or openai_responses.")
        anthropic = explicit == "anthropic" or (not explicit and ("/anthropic" in path or parsed.hostname == "api.anthropic.com"))
        if anthropic:
            # Accept the resource root, .../anthropic, or a pasted .../anthropic/v1/messages URL; the client adds /v1/messages.
            for suffix in ("/v1/messages", "/v1"):
                if path.endswith(suffix):
                    path = path[: -len(suffix)]
            if parsed.hostname != "api.anthropic.com" and not path.endswith("/anthropic"):
                path = path + "/anthropic"
            endpoint = f"{parsed.scheme}://{parsed.netloc}{path}"
            version = ""
        azure_endpoint = parsed.hostname.endswith((".openai.azure.com", ".openai.azure.us", ".openai.azure.cn"))
        if not anthropic and azure_endpoint and not version_one and not version:
            raise RunnerError("This model endpoint requires an API version. Supply it or use the endpoint's /openai/v1 base URL.")
        provider = "anthropic" if anthropic else explicit or ("azure_openai" if version and not version_one else "openai_compatible")
        configured_hosts = configuration.get("SANDBOX_DOCUMENTATION_HOSTS")
        documentation_hosts = (DEFAULT_DOCUMENTATION_HOSTS if configured_hosts is None else
                               tuple(dict.fromkeys(host.strip().lower() for host in configured_hosts.split(",") if host.strip())))
        if len(documentation_hosts) > 64 or any(not re.fullmatch(
                r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?", host)
                for host in documentation_hosts):
            raise RunnerError("SANDBOX_DOCUMENTATION_HOSTS must contain at most 64 exact public hostnames, not URLs or wildcards.")

        def budget(name: str, default: int, minimum: int, maximum: int) -> int:
            raw = configuration.get(name)
            try:
                value = default if raw in (None, "") else int(raw)
            except (TypeError, ValueError):
                raise RunnerError(f"{name} must be an integer.") from None
            if not minimum <= value <= maximum:
                raise RunnerError(f"{name} must be between {minimum} and {maximum}.")
            return value

        def boolean(name: str, default: bool = False) -> bool:
            raw = configuration.get(name)
            if raw in (None, ""):
                return default
            value = str(raw).strip().lower()
            if value in {"1", "true", "yes", "on"}:
                return True
            if value in {"0", "false", "no", "off"}:
                return False
            raise RunnerError(f"{name} must be true or false.")

        return cls(provider, endpoint, model, key, version,
                   max_calls=budget("SANDBOX_MODEL_MAX_CALLS", 96, 1, 2000),
                   timeout=budget("SANDBOX_MODEL_TIMEOUT", 1800, 60, 14400),
                   token_limit=budget("SANDBOX_MODEL_TOKEN_LIMIT", 0, 0, 100000000) or None,
                   max_completion_tokens=budget("SANDBOX_MODEL_MAX_OUTPUT_TOKENS", 0, 0, 128000) or None,
                   context_limit_bytes=budget("SANDBOX_MODEL_CONTEXT_BYTES", 0, 0, 16000000) or None,
                   checkpoint_bytes=budget("SANDBOX_MODEL_CHECKPOINT_BYTES", 0, 0, 4000000) or None,
                   max_invalid_finalizations=budget("SANDBOX_MODEL_MAX_INVALID_RESULTS", 0, 0, 2000) or None,
                   documentation_hosts=documentation_hosts,
                   insecure_ssl=boolean("SANDBOX_MODEL_INSECURE_SSL", False))

    def client(self):
        options = {"api_key": self.key, "timeout": 300.0, "max_retries": 0}
        if self.provider == "anthropic":
            from platform.agent.anthropic_client import AnthropicChatClient
            return AnthropicChatClient(self.endpoint, self.key, timeout=300.0, verify=not self.insecure_ssl)
        if self.provider == "openai_responses":
            from platform.agent.responses_client import ResponsesChatClient
            return ResponsesChatClient(self.endpoint, self.key, timeout=300.0)
        if self.provider == "azure_openai":
            return AzureOpenAI(azure_endpoint=self.endpoint, api_version=self.api_version, **options)
        return OpenAI(base_url=self.endpoint, **options)


def agent_status() -> dict:
    try:
        settings = AgentSettings.load()
        return {"configured": True, "provider": settings.provider, "model": settings.model,
                "note": "Configured, not yet authenticated. Analysis uses the operator-approved model."}
    except (RunnerError, ValueError) as error:
        return {"configured": False, "note": str(error)}


def _sanitize(line: str) -> str:
    with _SCAN_LOCK:
        with default_settings() as settings:
            settings.disable_filters("detect_secrets.filters.common.is_ignored_due_to_verification_policies",
                                     "detect_secrets.filters.allowlist.is_line_allowlisted")
            source_entropy = {}
            for plugin in get_plugins():
                if not isinstance(plugin, HighEntropyStringsPlugin):
                    continue
                candidates = plugin.analyze_line(filename="source", line=line, enable_eager_search=False)
                with plugin.non_quoted_string_regex(is_exact_match=True):
                    candidates.update(plugin.analyze_line(filename="source", line=line.strip(), enable_eager_search=False))
                source_entropy[plugin.secret_type] = {secret.secret_value for secret in candidates}
            secrets = {secret.secret_value for secret in scan_line(line) if secret.secret_value
                       and (secret.type not in source_entropy or secret.secret_value in source_entropy[secret.type])}
    for secret in sorted(secrets, key=len, reverse=True):
        line = re.sub(r"(?<!\w)" + re.escape(secret) + r"(?!\w)", "[REDACTED_SECRET]", line)
    return line


def _json_text(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _source_page(values: list, offset: int, field: str, *, limit: int = 100, **metadata) -> dict:
    result = {field: [], "total": len(values), "next_offset": None, **metadata}
    for value in values[offset:offset + limit]:
        result[field].append(value)
        following = offset + len(result[field])
        result["next_offset"] = following if following < len(values) else None
        if len(_json_text(result).encode()) > _SOURCE_BATCH_BYTES - 128:
            result[field].pop()
            result["next_offset"] = offset + len(result[field])
            break
    if not result[field] and offset < len(values):
        raise RunnerError("Source metadata is too large for one page. Use a narrower prefix.")
    return result


def _source_priority(path: str) -> int:
    parts = PurePosixPath(path).parts
    directories = {part.casefold() for part in parts[:-1]}
    if directories & _DEFERRED_SOURCE_DIRS:
        return 9
    if is_environment_template(path):
        return 2
    name = parts[-1].casefold()
    for priority, patterns in enumerate(_SOURCE_HINTS):
        if any(fnmatchcase(name, pattern) for pattern in patterns):
            return priority
    if path.casefold().startswith(".github/workflows/") or directories & {"k8s", "kubernetes", "helm"}:
        return 1
    if directories & {"config", "configuration", "settings"}:
        return 2
    if directories & {"clients", "connectors", "adapters", "integrations"}:
        return 5
    return 9

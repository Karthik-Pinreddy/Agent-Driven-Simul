"""Named resources an emulated service must contain before the application uses it."""

import base64
import hashlib
import hmac
import re
from urllib.parse import quote

from platform.emulators import EMULATORS

_AZURE_ACCOUNT = "devstoreaccount1"
_AZURE_KEY = base64.b64decode("Eby8vdM02xNOcqFlqUwJPLlmEtlCDXJ1OUzFT50uSRZ6IFsuFq2UVErCz4I6tq/K1SZFPTOtr/KBHBeksoGMGw==")
_AZURE_VERSION = "2021-12-02"
_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{1,62}$")
_CALL = re.compile(r"""([A-Za-z_][\w.]*)\s*\(\s*["']([^"'\n]+)["']""")
_KEYWORD = re.compile(r"""\b([A-Za-z_][\w]*)\s*=\s*["']([^"'\n]+)["']""")
_SKIP_NAMES = {"true", "false", "none", "null", "default", "localhost", "http", "https", "utf", "blob", "queue",
               "table", "database", "index", "topic", "bucket", "get", "put", "post"}
_SKIP_DIRS = {"test", "tests", "__pycache__", "node_modules", "vendor", ".venv", "venv", "dist", "build", ".sandbox"}
_SOURCE_SUFFIXES = {".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".cs", ".java", ".go", ".rb", ".php", ".rs"}


def service_resources(analysis: dict, repositories: dict[str, dict[str, bytes]]) -> list[dict]:
    """Resource names the source passes to an emulated service and does not create itself."""
    by_service: dict[str, set[str]] = {}
    entries = {item["id"]: item for item in EMULATORS if item.get("resource")}
    for component in analysis.get("components") or []:
        files = repositories.get(component.get("repository_id"), {})
        text = _component_source(files, str(component.get("directory") or "."))
        for dependency in component.get("dependencies") or []:
            if not isinstance(dependency, dict) or dependency.get("provisioning") != "emulated":
                continue
            entry = _match(files, str(component.get("directory") or "."), entries)
            if entry is None:
                continue
            by_service.setdefault(entry["id"], set()).update(_names(text, entry["resource"]))
    resources = []
    for service, names in sorted(by_service.items()):
        label = entries[service]["resource"]["label"]
        for name in sorted(names):
            resources.append({"service": service, "name": name, "label": label})
    return resources


def resource_request(service: str, name: str) -> dict:
    """One request or command that creates the named resource inside its emulator."""
    entry = next(item for item in EMULATORS if item["id"] == service)
    spec = entry["resource"]
    kind = spec["prepare"]
    safe = _safe_name(name)
    if kind == "azurite-container":
        return _azure("PUT", entry["port"], f"/{_AZURE_ACCOUNT}/{safe}?restype=container")
    if kind == "azurite-queue":
        return _azure("PUT", entry["port"], f"/{_AZURE_ACCOUNT}/{safe}")
    if kind == "azurite-table":
        body = '{"TableName":"' + safe + '"}'
        return _azure("POST", entry["port"], f"/{_AZURE_ACCOUNT}/Tables", body=body, content_type="application/json")
    if kind == "http":
        return {"kind": "http", "port": entry["port"], "method": "PUT", "path": spec["path"].format(name=quote(safe)),
                "headers": {}, "body": ""}
    if kind == "exec":
        return {"kind": "exec", "argv": [part.format(name=safe) for part in spec["argv"]]}
    raise ValueError(f"Unsupported resource prepare {kind}")


# How an uploaded fixture is loaded into an emulated service, keyed by emulator id and file suffix.
# Commands run inside the service container with its own local client, after readiness and resource creation.
SEED_LOADERS: dict[str, dict[str, list[str]]] = {
    "postgres": {".sql": ["psql", "-U", "postgres", "-v", "ON_ERROR_STOP=1", "-d", "{database}", "-f", "{file}"]},
    "mysql": {".sql": ["sh", "-c", "mysql {database} < {file}"]},
    "mssql": {".sql": ["/opt/mssql-tools18/bin/sqlcmd", "-C", "-b", "-d", "{database}", "-i", "{file}"]},
    "mongo": {".json": ["mongoimport", "--quiet", "--db", "{database}", "--collection", "{collection}", "--file", "{file}", "--jsonArray"],
              ".ndjson": ["mongoimport", "--quiet", "--db", "{database}", "--collection", "{collection}", "--file", "{file}"],
              ".js": ["mongosh", "--quiet", "{database}", "{file}"]},
    "redis": {".redis": ["sh", "-c", "redis-cli < {file}"], ".txt": ["sh", "-c", "redis-cli < {file}"]},
    "valkey": {".redis": ["sh", "-c", "valkey-cli < {file}"], ".txt": ["sh", "-c", "valkey-cli < {file}"]},
    "rabbitmq": {".json": ["rabbitmqctl", "import_definitions", "{file}"]},
    "elasticsearch": {".ndjson": ["curl", "-sf", "-H", "Content-Type: application/x-ndjson", "-XPOST", "http://localhost:9200/_bulk", "--data-binary", "@{file}"]},
    "opensearch": {".ndjson": ["curl", "-sf", "-H", "Content-Type: application/x-ndjson", "-XPOST", "http://localhost:9200/_bulk", "--data-binary", "@{file}"]},
    "cassandra": {".cql": ["cqlsh", "-f", "{file}"]},
    "neo4j": {".cypher": ["sh", "-c", "cypher-shell -u neo4j -p \"$NEO4J_PASSWORD\" -f {file}"]},
}
SEED_DEFAULT_DATABASE = {"postgres": "postgres", "mysql": "mysql", "mssql": "master", "mongo": "app"}
SEED_MAX_BYTES = 8 * 1024 * 1024


def seed_loader(service: str, path: str) -> list[str] | None:
    """The loader argv template for this emulator and fixture suffix, or None when the pair is unsupported."""
    suffix = "." + path.rsplit(".", 1)[-1].casefold() if "." in path.rsplit("/", 1)[-1] else ""
    return SEED_LOADERS.get(service, {}).get(suffix)


def seed_request(seed: dict, container_path: str) -> list[str]:
    """The concrete command that loads one fixture file already copied into the service container."""
    template = seed_loader(seed["service"], seed["path"])
    if template is None:
        raise ValueError(f"No seed loader for {seed['service']} and {seed['path']}")
    stem = seed["path"].rsplit("/", 1)[-1].rsplit(".", 1)[0]
    values = {"file": container_path, "database": _safe_name(seed.get("database") or SEED_DEFAULT_DATABASE.get(seed["service"], "app")),
              "collection": _safe_name(seed.get("collection") or stem)}
    return [part.format(**values) for part in template]


def _match(files: dict[str, bytes], directory: str, entries: dict[str, dict]) -> dict | None:
    from platform.stages.services.match import client_ids
    found = [service_id for service_id in client_ids(files, directory) if service_id in entries]
    if len(found) != 1:
        return None
    return entries.get(found[0])


def _component_source(files: dict[str, bytes], directory: str) -> str:
    prefix = "" if directory in {"", "."} else directory.rstrip("/") + "/"
    parts = []
    for path, content in sorted(files.items()):
        suffix = path.rsplit(".", 1)[-1]
        if "." + suffix not in _SOURCE_SUFFIXES:
            continue
        folders = path.split("/")[:-1]
        if any(folder.casefold() in _SKIP_DIRS for folder in folders):
            continue
        if prefix and not path.startswith(prefix):
            continue
        if not content or len(content) > 256 * 1024 or b"\0" in content[:1024]:
            continue
        parts.append(content.decode("utf-8", "replace"))
    return "\n".join(parts)


def _names(text: str, resource: dict) -> set[str]:
    cues = tuple(item.casefold() for item in resource["cues"])
    parameters = {item.casefold() for item in resource["parameters"]}
    found = set()
    for match in _CALL.finditer(text):
        call = match.group(1).rsplit(".", 1)[-1].casefold()
        if any(cue in call for cue in cues):
            _keep(found, match.group(2))
    for match in _KEYWORD.finditer(text):
        if match.group(1).casefold() in parameters:
            _keep(found, match.group(2))
    return found


def _keep(found: set[str], value: str) -> None:
    name = value.strip()
    if _NAME.fullmatch(name) and name.casefold() not in _SKIP_NAMES:
        found.add(name)


def _safe_name(name: str) -> str:
    if not _NAME.fullmatch(name):
        raise ValueError("A service resource name is not a single identifier.")
    return name


def _azure(method: str, port: int, path: str, body: str = "", content_type: str = "") -> dict:
    from email.utils import formatdate
    headers = {"x-ms-date": formatdate(usegmt=True), "x-ms-version": _AZURE_VERSION, "Content-Length": str(len(body.encode("utf-8")))}
    if content_type:
        headers["Content-Type"] = content_type
    headers["Authorization"] = _shared_key(method, path, headers, body)
    return {"kind": "http", "port": port, "method": method, "path": path, "headers": headers, "body": body}


def _shared_key(method: str, path: str, headers: dict[str, str], body: str) -> str:
    resource, _, query = path.partition("?")
    canonical_headers = "".join(f"{name.lower()}:{headers[name]}\n" for name in sorted(headers) if name.lower().startswith("x-ms-"))
    canonical_resource = f"/{_AZURE_ACCOUNT}{resource}"
    if query:
        canonical_resource += "\n" + "\n".join(
            f"{key.lower()}:{value}" for key, _, value in (item.partition("=") for item in sorted(query.split("&"))))
    content_length = headers.get("Content-Length", "")
    if content_length == "0":
        content_length = ""
    content_type = headers.get("Content-Type", "")
    fields = [method, "", "", content_length, "", content_type, "", "", "", "", "", ""]
    signed = "\n".join(fields) + "\n" + canonical_headers + canonical_resource
    digest = hmac.new(_AZURE_KEY, signed.encode("utf-8"), hashlib.sha256).digest()
    return f"SharedKey {_AZURE_ACCOUNT}:{base64.b64encode(digest).decode('ascii')}"

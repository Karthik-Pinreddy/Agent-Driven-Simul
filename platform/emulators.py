"""Assign one Podman emulator container for each service this platform can simulate."""

import json
import re

from platform.project_inputs import external_required

_TEAM_VALUE = re.compile(r"(endpoint|url|uri|key|token|secret|password|credential|connection|version|engine|deployment)", re.I)
_SERVICE_QUESTION = re.compile(r"(endpoint|url|uri|connection|version|engine|deployment|(?:^|_)key$)", re.I)
_API_DATE = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")
_PACKAGE_VERSION = re.compile(r"^[0-9]+(?:\.[0-9A-Za-z]+)*")

# Images are oldest to newest. api is the newest service API that image accepts.
_AZURITE_IMAGES = (
    {"image": "mcr.microsoft.com/azure-storage/azurite:3.33.0", "api": ""},
    {"image": "mcr.microsoft.com/azure-storage/azurite:3.37.0", "api": "2026-06-06"},
)
# Package floor -> service API. Only floors stated by the client release notes.
_AZURITE_FLOORS = (
    ("azure-storage-blob", "12.31.0", "2026-10-06"),
    ("azure-storage-blob", "12.30.0", "2026-06-06"),
    ("azure.storage.blobs", "12.36.0", "2026-10-06"),
)


def _azurite_clients() -> dict:
    return {
        "names": {"azure-storage-blob", "azure-storage-queue", "azure-storage-file-share", "azure.storage.blobs", "azure.storage.queues"},
        "imports": ("azure.storage.blob", "azure.storage.queue", "azure.storage.fileshare"),
        "images": _AZURITE_IMAGES,
        "floors": _AZURITE_FLOORS,
    }


# One simulator set for every project. A service is selected from the client the source imports.
EMULATORS = (
    {"id": "blob", "label": "Blob and generic object storage", "image": "mcr.microsoft.com/azure-storage/azurite:3.33.0", "port": 10000,
     "limitation": "Blob operations only, using Azurite.",
     "connection": "DefaultEndpointsProtocol=http;AccountName=devstoreaccount1;AccountKey=Eby8vdM02xNOcqFlqUwJPLlmEtlCDXJ1OUzFT50uSRZ6IFsuFq2UVErCz4I6tq/K1SZFPTOtr/KBHBeksoGMGw==;BlobEndpoint=http://{host}:{port}/devstoreaccount1",
     "clients": _azurite_clients(),
     "resource": {"label": "container", "cues": ("blob", "container"), "parameters": ("container", "container_name"),
                  "prepare": "azurite-container"}},
    {"id": "queue", "label": "Azure Storage Queue", "image": "mcr.microsoft.com/azure-storage/azurite:3.33.0", "port": 10001,
     "limitation": "Queue operations only, using Azurite.",
     "clients": _azurite_clients(),
     "resource": {"label": "queue", "cues": ("queue",), "parameters": ("queue", "queue_name"),
                  "prepare": "azurite-queue"}},
    {"id": "table", "label": "Azure Storage Table", "image": "mcr.microsoft.com/azure-storage/azurite:3.33.0", "port": 10002,
     "limitation": "Table operations only, using Azurite.",
     "clients": _azurite_clients(),
     "resource": {"label": "table", "cues": ("table",), "parameters": ("table", "table_name"),
                  "prepare": "azurite-table"}},
    {"id": "s3", "label": "S3-compatible object storage", "image": "minio/minio:RELEASE.2024-12-18T13-15-44Z", "port": 9000,
     "limitation": "S3 API only, using MinIO. Not Azure Blob.",
     "resource": {"label": "bucket", "cues": ("bucket", "s3"), "parameters": ("bucket", "bucket_name"),
                  "prepare": "http", "path": "/{name}"}},
    {"id": "redis", "label": "Redis", "image": "redis:7.4.2-alpine", "port": 6379,
     "limitation": "Redis protocol only.",},
    {"id": "memcached", "label": "Memcached", "image": "memcached:1.6-alpine", "port": 11211,
     "limitation": "Memcached protocol only.",},
    {"id": "postgres", "label": "PostgreSQL", "image": "postgres:16.6-alpine", "port": 5432,
     "limitation": "PostgreSQL only.",
     "resource": {"label": "database", "cues": ("database", "postgres"), "parameters": ("database", "dbname"),
                  "prepare": "exec", "argv": ["psql", "-U", "postgres", "-d", "postgres", "-c", "CREATE DATABASE {name}"]}},
    {"id": "mysql", "label": "MySQL and MariaDB", "image": "mysql:8.4.4", "port": 3306,
     "limitation": "MySQL protocol only.",
     "resource": {"label": "database", "cues": ("database", "mysql"), "parameters": ("database", "dbname"),
                  "prepare": "exec", "argv": ["mysql", "-e", "CREATE DATABASE IF NOT EXISTS {name}"]}},
    {"id": "mssql", "label": "SQL Server", "image": "mcr.microsoft.com/mssql/server:2022-CU14-ubuntu-22.04", "port": 1433,
     "limitation": "SQL Server 2022 Linux. Endpoint and local credential are platform-owned.",
     "resource": {"label": "database", "cues": ("database", "mssql"), "parameters": ("database", "dbname"),
                  "prepare": "exec", "argv": ["/opt/mssql-tools18/bin/sqlcmd", "-C", "-Q", "IF DB_ID(N'{name}') IS NULL CREATE DATABASE [{name}]"]}},
    {"id": "mongo", "label": "MongoDB", "image": "mongo:7.0.14", "port": 27017,
     "limitation": "MongoDB protocol only.",
     "resource": {"label": "database", "cues": ("database", "mongo"), "parameters": ("database", "dbname"),
                  "prepare": "exec", "argv": ["mongosh", "--quiet", "--eval", "db.getSiblingDB('{name}')"]}},
    {"id": "rabbitmq", "label": "RabbitMQ", "image": "rabbitmq:3.13-management-alpine", "port": 5672,
     "limitation": "AMQP only, using RabbitMQ.",
     "resource": {"label": "queue", "cues": ("queue", "rabbit"), "parameters": ("queue", "queue_name"),
                  "prepare": "exec", "argv": ["rabbitmqadmin", "declare", "queue", "name={name}", "durable=true"]}},
    {"id": "kafka", "label": "Kafka", "image": "apache/kafka:3.8.0", "port": 9092,
     "limitation": "Kafka protocol only.",
     "resource": {"label": "topic", "cues": ("topic", "kafka"), "parameters": ("topic",),
                  "prepare": "exec", "argv": ["/opt/kafka/bin/kafka-topics.sh", "--bootstrap-server", "localhost:9092", "--create", "--if-not-exists", "--topic", "{name}"]}},
    {"id": "elasticsearch", "label": "Elasticsearch", "image": "elasticsearch:8.15.3", "port": 9200,
     "limitation": "Elasticsearch API only.",
     "resource": {"label": "index", "cues": ("index", "elastic"), "parameters": ("index",),
                  "prepare": "http", "path": "/{name}"}},
    {"id": "opensearch", "label": "OpenSearch", "image": "opensearchproject/opensearch:2.17.1", "port": 9200,
     "limitation": "OpenSearch API only.",
     "resource": {"label": "index", "cues": ("index", "opensearch"), "parameters": ("index",),
                  "prepare": "http", "path": "/{name}"}},
    {"id": "smtp", "label": "SMTP mail catcher", "image": "axllent/mailpit:v1.21", "port": 1025,
     "limitation": "Local SMTP catcher only, using Mailpit. Mail is not delivered externally.", "memory_mb": 128},
    {"id": "valkey", "label": "Valkey", "image": "valkey/valkey:8.0.1", "port": 6379,
     "limitation": "Valkey protocol only.", "memory_mb": 256},
    {"id": "nats", "label": "NATS", "image": "nats:2.10.22", "port": 4222,
     "limitation": "NATS protocol only.", "memory_mb": 256},
    {"id": "mqtt", "label": "MQTT", "image": "eclipse-mosquitto:2.0.21", "port": 1883,
     "limitation": "Local MQTT broker only.", "memory_mb": 128,
     "command": ["sh", "-c", "printf 'listener 1883\\nallow_anonymous true\\n' > /tmp/mosquitto.conf && exec mosquitto -c /tmp/mosquitto.conf"]},
    {"id": "activemq", "label": "ActiveMQ", "image": "apache/activemq-classic:5.18.6", "port": 61616,
     "limitation": "ActiveMQ OpenWire only.", "memory_mb": 512},
    {"id": "couchdb", "label": "CouchDB", "image": "couchdb:3.4.2", "port": 5984,
     "limitation": "CouchDB only.", "memory_mb": 512,
     "environment": {"COUCHDB_USER": "sandbox", "COUCHDB_PASSWORD": "{password}"}},
    {"id": "neo4j", "label": "Neo4j", "image": "neo4j:5.26.0", "port": 7687,
     "limitation": "Neo4j Bolt only.", "memory_mb": 1024,
     "environment": {"NEO4J_AUTH": "neo4j/{password}"}},
    {"id": "dynamodb", "label": "DynamoDB Local", "image": "amazon/dynamodb-local:2.5.2", "port": 8000,
     "limitation": "DynamoDB Local only.", "memory_mb": 512},
    {"id": "solr", "label": "Solr", "image": "solr:9.7.0", "port": 8983,
     "limitation": "Solr only.", "memory_mb": 1024},
    {"id": "qdrant", "label": "Qdrant", "image": "qdrant/qdrant:v1.12.1", "port": 6333,
     "limitation": "Qdrant only.", "memory_mb": 512},
    {"id": "wiremock", "label": "WireMock", "image": "wiremock/wiremock:3.9.1", "port": 8080,
     "limitation": "WireMock HTTP stub only.", "memory_mb": 256},
    {"id": "mockserver", "label": "MockServer", "image": "mockserver/mockserver:5.15.0", "port": 1080,
     "limitation": "MockServer HTTP stub only.", "memory_mb": 256},
    {"id": "cosmos", "label": "Cosmos DB", "image": "mcr.microsoft.com/cosmosdb/linux/azure-cosmos-emulator:vnext-preview", "port": 8081,
     "limitation": "Cosmos DB emulator only.", "memory_mb": 2048, "cpus": 1},
    {"id": "servicebus", "label": "Azure Service Bus", "image": "mcr.microsoft.com/azure-messaging/servicebus-emulator:1.1.2", "port": 5672,
     "limitation": "Service Bus emulator with its SQL dependency.", "memory_mb": 1024,
     "environment": {"SQL_SERVER": "servicebus-sql", "MSSQL_SA_PASSWORD": "{password}", "ACCEPT_EULA": "Y"},
     "companions": [{"name": "servicebus-sql", "image": "mcr.microsoft.com/mssql/server:2022-CU14-ubuntu-22.04", "port": 1433,
                     "memory_mb": 2048, "cpus": 1, "environment": {"ACCEPT_EULA": "Y", "MSSQL_SA_PASSWORD": "{password}"}}]},
    {"id": "eventhubs", "label": "Azure Event Hubs", "image": "mcr.microsoft.com/azure-messaging/eventhubs-emulator:1.2.0", "port": 5672,
     "limitation": "Event Hubs emulator with Azurite.", "memory_mb": 1024,
     "companions": [{"name": "eventhubs-blob", "image": "mcr.microsoft.com/azure-storage/azurite:3.33.0", "port": 10000, "memory_mb": 512}]},
    {"id": "firebase", "label": "Firebase emulators", "image": "andreysenov/firebase-tools:13.15.1", "port": 4000,
     "limitation": "Firebase emulator suite only.", "memory_mb": 1024},
    {"id": "localstack", "label": "LocalStack", "image": "localstack/localstack:3.8.0", "port": 4566,
     "limitation": "LocalStack AWS APIs only.", "memory_mb": 1024},
    {"id": "milvus", "label": "Milvus", "image": "milvusdb/milvus:v2.4.13", "port": 19530,
     "limitation": "Milvus standalone only.", "memory_mb": 2048, "cpus": 1,
     "command": ["milvus", "run", "standalone"]},
    {"id": "keycloak", "label": "Keycloak", "image": "quay.io/keycloak/keycloak:26.0.5", "port": 8080,
     "limitation": "Keycloak with its database.", "memory_mb": 1024,
     "command": ["start-dev"],
     "environment": {"KC_BOOTSTRAP_ADMIN_USERNAME": "admin", "KC_BOOTSTRAP_ADMIN_PASSWORD": "{password}", "KC_DB": "postgres",
                     "KC_DB_URL": "jdbc:postgresql://keycloak-db:5432/keycloak", "KC_DB_USERNAME": "keycloak", "KC_DB_PASSWORD": "{password}"},
     "companions": [{"name": "keycloak-db", "image": "postgres:16.6-alpine", "port": 5432, "memory_mb": 512,
                     "environment": {"POSTGRES_PASSWORD": "{password}", "POSTGRES_USER": "keycloak", "POSTGRES_DB": "keycloak"}}]},
    {"id": "cassandra", "label": "Cassandra", "image": "cassandra:5.0.2", "port": 9042,
     "limitation": "Single-node Cassandra only.", "memory_mb": 1024, "cpus": 1},
)

_BOOT = {
    "blob": {"memory_mb": 512, "cpus": 0.5},
    "queue": {"memory_mb": 512, "cpus": 0.5},
    "table": {"memory_mb": 512, "cpus": 0.5},
    "s3": {"memory_mb": 512, "cpus": 0.5, "command": ["server", "/data"],
           "environment": {"MINIO_ROOT_USER": "sandbox", "MINIO_ROOT_PASSWORD": "{password}"}},
    "redis": {"memory_mb": 256, "cpus": 0.25},
    "memcached": {"memory_mb": 128, "cpus": 0.25},
    "postgres": {"memory_mb": 512, "cpus": 0.5, "environment": {"POSTGRES_PASSWORD": "{password}"},
                 "connection": "postgresql://postgres:{credential}@{host}:{port}/postgres",
                 "password_variable": "POSTGRES_PASSWORD"},
    "mysql": {"memory_mb": 512, "cpus": 0.5, "environment": {"MYSQL_ROOT_PASSWORD": "{password}"},
              "connection": "mysql://root:{credential}@{host}:{port}/mysql",
              "password_variable": "MYSQL_ROOT_PASSWORD"},
    "mssql": {"memory_mb": 2048, "cpus": 1, "environment": {"ACCEPT_EULA": "Y", "MSSQL_SA_PASSWORD": "{password}"}},
    "mongo": {"memory_mb": 512, "cpus": 0.5},
    "rabbitmq": {"memory_mb": 512, "cpus": 0.5},
    "kafka": {"memory_mb": 1024, "cpus": 0.5, "environment": {"KAFKA_ADVERTISED_LISTENERS": "PLAINTEXT://{name}:9092"}},
    "elasticsearch": {"memory_mb": 1024, "cpus": 0.5,
                      "environment": {"discovery.type": "single-node", "xpack.security.enabled": "false", "ES_JAVA_OPTS": "-Xms256m -Xmx256m"}},
    "opensearch": {"memory_mb": 1024, "cpus": 0.5,
                   "environment": {"discovery.type": "single-node", "DISABLE_SECURITY_PLUGIN": "true"}},
}
for _entry in EMULATORS:
    if _BOOT.get(_entry["id"]):
        _entry.update(_BOOT[_entry["id"]])


def connection_template(entry: dict, service_names: set[str]) -> str | None:
    """Connection string for one emulator. Azurite includes every storage endpoint the plan starts."""
    template = entry.get("connection")
    if not template or entry["id"] != "blob":
        return template
    extra = []
    if "queue" in service_names:
        extra.append("QueueEndpoint=http://queue:10001/devstoreaccount1")
    if "table" in service_names:
        extra.append("TableEndpoint=http://table:10002/devstoreaccount1")
    return template if not extra else template + ";" + ";".join(extra)


def password_secret_name(service: str, variable: str) -> str:
    name = re.sub(r"[^a-z0-9]+", "-", f"{service}-{variable}".lower()).strip("-")[:40]
    return name if name[:1].isalpha() else "s" + name


def service_spec(name: str, image: str, port: int, entry: dict) -> dict:
    """One emulator container with the memory, command, and non-secret environment it needs."""
    spec = {"name": name, "image": image, "fidelity": "emulated",
            "readiness": {"probe": "tcp", "port": port, "timeout": 30},
            "memory_mb": entry.get("memory_mb", 256), "cpus": entry.get("cpus", 0.25), "user": "10001:10001"}
    environment = {}
    for key, value in (entry.get("environment") or {}).items():
        if "{password}" in value:
            continue
        environment[key] = value.replace("{name}", name)
    if environment:
        spec["environment"] = environment
    if entry.get("command"):
        spec["command"] = list(entry["command"])
    return spec


def registered_entry(name: str) -> dict | None:
    """The simulator register row for an emulator or one of its companion containers."""
    for entry in EMULATORS:
        if entry["id"] == name:
            return entry
        for companion in entry.get("companions") or []:
            if companion.get("name") == name:
                return companion
    return None


def apply_registered_runtime(service: dict, entry: dict) -> None:
    """Keep the account, listen command, and image the platform signs and connects to.

    A setup plan may name resources inside the emulator. It may not replace the account or the command.
    """
    image = service.get("image") or entry.get("image")
    spec = service_spec(str(service.get("name") or entry.get("id") or ""), str(image), int(entry.get("port") or 1), entry)
    service["image"] = spec["image"]
    if spec.get("environment"):
        service["environment"] = spec["environment"]
    else:
        service.pop("environment", None)
    if spec.get("command"):
        service["command"] = spec["command"]
    else:
        service.pop("command", None)


def declare_service_secrets(plan: dict, service: str, entry: dict) -> None:
    """A password the image requires is a generated secret, not a literal plan value."""
    secrets = plan.setdefault("local_secrets", [])
    for key, value in (entry.get("environment") or {}).items():
        if "{password}" not in value:
            continue
        name = password_secret_name(service, key)
        secret = next((item for item in secrets if item.get("name") == name), None)
        if secret is None:
            secret = {"name": name, "targets": []}
            secrets.append(secret)
        if any(item.get("target") == service and item.get("environment_variable") == key for item in secret["targets"]):
            continue
        target = {"target": service, "environment_variable": key}
        if value != "{password}":
            target["template"] = value.replace("{password}", "{secret}").replace("{name}", service)
        secret["targets"].append(target)


def emulator_instructions() -> str:
    """Prompt text kept identical to the simulator register."""
    lines = [
        "The platform can emulate the following services in Podman for any project. "
        "This is the platform simulator set, not a list taken from one uploaded project and not an application-framework catalogue. "
        "When the code needs one of these capabilities, mark that dependency emulated and do not ask the team for its endpoint, "
        "key, account, connection string, or local password. The platform creates the container, its address, port, and local credential, "
        "and any named resource the source uses inside that service.",
    ]
    for entry in EMULATORS:
        lines.append(f"- {entry['label']}: {entry['limitation']}")
    lines.append(
        "Ask the team for the inputs of a service that is not in this simulator set when the source reads those values and does not provide a usable value, and for a runtime version the source does not state. An empty string is not a usable value. A process that stays up does not make the input optional. "
        "The same source must produce the same questions on every analysis. "
        "Queue, Table, File, and Data Lake APIs are not blob operations. S3 is not Azure Blob. "
        "Unknown compatibility stays unknown and must not become a speculative credential question. "
        "Do not choose a simulator image tag or emulator version. During emulator assignment the platform reads the client and service API versions stated in manifests and source, and selects the registered image that supports them. The setup plan keeps the install command it was given. A pinned client newer than every registered image blocks assignment. "
        "A capability that is not listed here is not a supported container. Do not mark it emulated. When the source reads its endpoint, key, API version, or deployment or engine name, that value is a team input and is not pulled as an image."
    )
    return "\n".join(lines)


def is_endpoint_or_key(name: str) -> bool:
    return bool(_TEAM_VALUE.search(name or ""))


_EXTERNAL_SERVICE_INPUT = re.compile(
    r"(endpoint|url|uri|host|key|token|secret|password|credential|connection|account|"
    r"filesystem|index|model|deployment|engine|project|subscription|tenant|"
    r"client[-_]?id|database|(?:^|[-_])service(?:$|[-_])|(?:^|[-_])container(?:$|[-_])|version)",
    re.I)
_RUNTIME_LANGUAGE = {"python", "node", "nodejs", "go", "golang", "java", "dotnet", "ruby", "php", "rust"}


def is_external_service_input(name: str) -> bool:
    """A value an external service needs. A tuning flag or a language runtime is not one."""
    if not isinstance(name, str) or not name or name.casefold() in _RUNTIME_LANGUAGE:
        return False
    return bool(_EXTERNAL_SERVICE_INPUT.search(name))


def emulator_by_id(name: str) -> dict | None:
    """The register entry whose id is this service name. A description is not an id."""
    if not isinstance(name, str) or not name:
        return None
    token = name[4:] if name.startswith("emu-") else name
    return next((item for item in EMULATORS if item["id"] == token), None)


def emulator_from_client(files: dict[str, bytes], directory: str, variable: str) -> dict | None:
    """The emulator whose client uses this variable. Sharing a file is not enough."""
    if not files or not variable:
        return None
    hits = []
    for path, text in _program_sources(files, directory):
        hits.extend(_clients_using_variable(path, text, variable))
    found = set(hits)
    if len(found) != 1:
        return None
    return next((item for item in EMULATORS if item["id"] == next(iter(found))), None)


def _program_sources(files: dict[str, bytes], directory: str):
    from platform.source_evidence import _skipped_source
    prefix = "" if directory in {None, "", "."} else str(directory).rstrip("/") + "/"
    for path, content in files.items():
        if prefix and not path.startswith(prefix):
            continue
        if _skipped_source(path) or not content or len(content) > 200_000 or b"\x00" in content[:4096]:
            continue
        yield path, content.decode("utf-8", "replace")


def _name_identifies_service(variable: str, service_id: str) -> bool:
    folded = re.sub(r"[^a-z0-9]+", "", variable.casefold())
    token = re.sub(r"[^a-z0-9]+", "", service_id.casefold())
    return len(token) >= 3 and token in folded


def _clients_using_variable(path: str, text: str, variable: str) -> list[str]:
    from platform.stages.services.match import service_ids_in_text
    quoted = re.compile(r"""['"]%s['"]""" % re.escape(variable))
    if not quoted.search(text):
        return []
    if path.endswith(".py"):
        scoped = _python_clients_using_variable(text, variable, quoted)
        if scoped:
            return scoped
    present = service_ids_in_text(text)
    return [item for item in present if _name_identifies_service(variable, item)]


def _python_clients_using_variable(text: str, variable: str, quoted: re.Pattern) -> list[str]:
    import ast
    from platform.stages.services.match import service_ids_in_text
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    lines = text.splitlines()
    hits = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        body = "\n".join(lines[node.lineno - 1:getattr(node, "end_lineno", node.lineno)])
        if not quoted.search(body):
            continue
        present = service_ids_in_text(body)
        named = [item for item in present if _name_identifies_service(variable, item)]
        if len(present) == 1:
            hits.append(present[0])
        elif len(named) == 1:
            hits.append(named[0])
    hits.extend(_module_clients_using_variable(tree, lines, variable, quoted))
    return hits


def _module_clients_using_variable(tree, lines: list[str], variable: str, quoted: re.Pattern) -> list[str]:
    """Module-level reads count when the same statement, or a name it assigns, reaches one client."""
    import ast
    from platform.stages.services.match import service_ids_in_text

    def segment(node) -> str:
        return "\n".join(lines[node.lineno - 1:getattr(node, "end_lineno", node.lineno)])

    def single_client(text: str) -> str | None:
        present = service_ids_in_text(text)
        named = [item for item in present if _name_identifies_service(variable, item)]
        if len(present) == 1:
            return present[0]
        return named[0] if len(named) == 1 else None

    hits, aliases = [], set()
    statements = [node for node in tree.body
                  if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Import, ast.ImportFrom))]
    for node in statements:
        text = segment(node)
        if not quoted.search(text):
            continue
        client = single_client(text)
        if client:
            hits.append(client)
            continue
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            aliases.update(target.id for target in targets if isinstance(target, ast.Name))
    for node in statements:
        if not aliases:
            break
        loads = {child.id for child in ast.walk(node) if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Load)}
        if not loads & aliases:
            continue
        client = single_client(segment(node))
        if client:
            hits.append(client)
    return hits


_GENERIC_SETTING_TOKENS = {
    "endpoint", "url", "uri", "key", "token", "secret", "password", "credential", "connection",
    "string", "api", "engine", "version", "azure", "aws", "google", "cloud", "http", "https",
}


def _service_tokens(name: str) -> set[str]:
    return {part.casefold() for part in re.split(r"[^A-Za-z0-9]+", name)
            if len(part) >= 5 and part.casefold() not in _GENERIC_SETTING_TOKENS}


def _close_unknown_services(analysis: dict) -> None:
    """Finish a service the sandbox does not run.

    The same rule covers every project type. A client for a registered emulator, such as blob,
    queue, database, or cache, is already emulated. A cloud or internal service with no such
    client, such as speech, discovery, data lake, or another application, is external. A program
    switch or a language version is not a service and is left unchanged.
    """
    for component in analysis.get("components") or []:
        if not isinstance(component, dict):
            continue
        for dependency in component.get("dependencies") or []:
            if not isinstance(dependency, dict) or dependency.get("provisioning") != "unknown":
                continue
            _mark_external(dependency)


def _mark_external(dependency: dict) -> None:
    capabilities = [item for item in dependency.get("capabilities") or [] if isinstance(item, str) and item.strip()]
    dependency["provisioning"] = "external"
    dependency["local_assessment"] = {
        "candidate": "podman emulator", "outcome": "incompatible",
        "reason": "No Podman emulator covers these capabilities.",
        "unmet_capabilities": capabilities or ["external service API"]}


def _version_at_least(found: str, floor: str) -> bool:
    from packaging.version import Version
    try:
        return Version(found) >= Version(floor)
    except ValueError:
        return False


def _component_text(files: dict[str, bytes], directory: str) -> list[tuple[str, str]]:
    prefix = "" if directory in {None, "", "."} else str(directory).rstrip("/") + "/"
    texts = []
    for path, content in files.items():
        if prefix and not path.startswith(prefix):
            continue
        if not content or len(content) > 200_000 or b"\x00" in content[:4096]:
            continue
        texts.append((path.rsplit("/", 1)[-1].casefold(), content.decode("utf-8", "replace")))
    return texts


def _declared_packages(files: dict[str, bytes], directory: str) -> dict[str, str | None]:
    """Package name to a pinned version, or None when the name is present without a version."""
    found: dict[str, str | None] = {}

    def keep(name: str, version: str | None) -> None:
        key = name.strip().casefold()
        if not key or key.startswith(("-", "#")):
            return
        pin = version if version and _PACKAGE_VERSION.match(version) else None
        if key not in found or (pin and found[key] is None):
            found[key] = pin

    for leaf, text in _component_text(files, directory):
        if leaf == "requirements.txt" or leaf.startswith("requirements"):
            for line in text.splitlines():
                line = line.split("#", 1)[0].strip()
                if not line or line.startswith(("-", ".")):
                    continue
                match = re.match(r"([A-Za-z0-9_.-]+)(?:\[[^\]]*\])?\s*(?:==|>=|~=|<=|!=|===)?\s*([0-9][0-9A-Za-z.]*)?", line)
                if match:
                    keep(match.group(1), match.group(2))
        elif leaf == "pyproject.toml":
            for match in re.finditer(r"""["']([A-Za-z0-9_.-]+)(?:\[[^\]]*\])?\s*(?:==|>=|~=)?\s*([0-9][^"']*)?["']""", text):
                keep(match.group(1), match.group(2))
        elif leaf == "package.json":
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                parsed = {}
            for section in ("dependencies", "devDependencies"):
                values = parsed.get(section) or {}
                if isinstance(values, dict):
                    for name, version in values.items():
                        pin = version.lstrip("^~=>v ") if isinstance(version, str) else None
                        keep(name, pin)
        elif leaf.endswith(".csproj"):
            for match in re.finditer(r'Include="([^"]+)"[^>]*Version="([^"]+)"', text, re.I):
                keep(match.group(1), match.group(2))
        elif leaf == "go.mod":
            for match in re.finditer(r"(?m)^\s*require\s+(\S+)\s+v?([0-9][0-9A-Za-z.]*)", text):
                keep(match.group(1), match.group(2))
        elif leaf in {"pom.xml", "build.gradle", "build.gradle.kts"}:
            for match in re.finditer(r"<artifactId>([^<]+)</artifactId>\s*<version>([^<]+)</version>", text):
                keep(match.group(1), match.group(2))
    return found


def _stated_api_dates(files: dict[str, bytes], directory: str, clients: dict) -> set[str]:
    tokens = tuple(clients.get("imports") or ()) + tuple(clients.get("names") or ())
    dates = set()
    for _leaf, text in _component_text(files, directory):
        folded = text.casefold()
        if not any(token.casefold() in folded for token in tokens):
            continue
        dates.update(_API_DATE.findall(text))
    return dates


def _image_api(clients: dict, image: str) -> str:
    return next((item.get("api") or "" for item in clients.get("images") or [] if item.get("image") == image), "")


def _client_bounds(clients: dict, image: str, packages: dict[str, str | None]) -> list[dict]:
    """Cap an unpinned client at the newest release whose service API the image accepts."""
    from packaging.version import Version
    api = _image_api(clients, image)
    if not api:
        return []
    bounds = []
    for name, version in sorted(packages.items()):
        if version:
            continue
        ceilings = [floor for package, floor, needed in clients.get("floors") or [] if package == name and needed > api]
        if not ceilings:
            continue
        bounds.append({"package": name, "below": min(ceilings, key=Version)})
    return bounds


def _select_image(entry: dict, files: dict[str, bytes], directory: str) -> tuple[str | None, str | None, bool, list[dict]]:
    """Choose the registered image that supports the client version stated by the source."""
    clients = entry.get("clients")
    if not clients or not files:
        return entry["image"], None, False, []
    packages = _declared_packages(files, directory)
    if directory not in {"", "."}:
        for name, version in _declared_packages(files, ".").items():
            if name not in packages:
                packages[name] = version
    for token, package in (
        ("azure.storage.blob", "azure-storage-blob"),
        ("azure.storage.queue", "azure-storage-queue"),
        ("azure.storage.fileshare", "azure-storage-file-share"),
    ):
        if any(token in text for _leaf, text in _component_text(files, directory)) and package not in packages:
            packages[package] = None
    names = clients["names"]
    relevant = {name: version for name, version in packages.items() if name in names}
    apis = _stated_api_dates(files, directory, clients)
    for name, version in relevant.items():
        if not version:
            continue
        floors = [item for item in clients["floors"] if item[0] == name and _version_at_least(version, item[1])]
        if floors:
            apis.add(max(floors, key=lambda item: tuple(int(part) if part.isdigit() else 0 for part in item[1].split(".")))[2])
    if not relevant and not apis:
        return entry["image"], None, False, []
    if not apis:
        if any(version for version in relevant.values()):
            return entry["image"], None, False, []
        image = clients["images"][-1]["image"]
        return image, None, False, _client_bounds(clients, image, relevant)
    needed = max(apis)
    capable = [item for item in clients["images"] if item["api"] and item["api"] >= needed]
    if not capable:
        return None, needed, True, []
    image = min(capable, key=lambda item: item["api"])["image"]
    return image, needed, False, _client_bounds(clients, image, relevant)


def _align_image_family(containers: list[dict]) -> None:
    """Services that share one emulator image line use the newest image required by any of them."""
    from packaging.version import Version
    chosen = [item["image"] for item in containers if "/azurite:" in item.get("image", "")]
    if len(set(chosen)) < 2:
        return
    newest = max(chosen, key=lambda image: Version(image.rsplit(":", 1)[-1]))
    for item in containers:
        if "/azurite:" in item.get("image", ""):
            item["image"] = newest


def _uses_pgvector(files: dict[str, bytes], directory: str) -> bool:
    prefix = "" if directory in {"", "."} else directory.rstrip("/") + "/"
    return any(path.startswith(prefix) and b"pgvector" in content.lower() for path, content in files.items())


def _take_service(services: dict, containers: list, match: dict, component: dict,
                  repositories: dict[str, dict[str, bytes]] | None, analysis: dict) -> dict | None:
    files = (repositories or {}).get(component.get("repository_id"), {})
    image, api, unsupported, bounds = _select_image(match, files, component.get("directory") or ".")
    if match["id"] == "postgres" and _uses_pgvector(files, component.get("directory") or "."):
        image = "pgvector/pgvector:pg16"
    if unsupported:
        text = (f"The client for {match['label']} uses service API {api}. "
                "No registered simulator image supports that API.")
        blockers = analysis.setdefault("blockers", [])
        if text not in blockers:
            blockers.append(text)
        return None
    service = services.get(match["id"])
    if service is None:
        service = {"service": match["id"], "image": image, "port": match["port"], "limitation": match["limitation"],
                   "components": [component.get("component_id")]}
        if api:
            service["client_api"] = api
        if bounds:
            service["client_bounds"] = bounds
        services[match["id"]] = service
        containers.append(service)
        return service
    current = service["image"]
    if image != current and match.get("clients"):
        ranks = [item["image"] for item in match["clients"]["images"]]
        if image in ranks and (current not in ranks or ranks.index(image) > ranks.index(current)):
            service["image"] = image
            if api:
                service["client_api"] = api
    if bounds:
        current_bounds = service.setdefault("client_bounds", [])
        known = {item.get("package") for item in current_bounds}
        current_bounds.extend(item for item in bounds if item.get("package") not in known)
    owners = service.setdefault("components", [])
    if component.get("component_id") not in owners:
        owners.append(component.get("component_id"))
    return service


def assign_emulators(analysis: dict, repositories: dict[str, dict[str, bytes]] | None = None) -> None:
    """Record emulator containers and drop endpoint or key questions for services they cover."""
    containers = []
    services = {}
    for component in analysis.get("components", []):
        requirements = component.get("input_requirements") or {}
        for dependency in component.get("dependencies") or []:
            if not isinstance(dependency, dict):
                continue
            owned = [name for name, requirement in requirements.items()
                     if requirement.get("dependency") == dependency.get("name") and is_endpoint_or_key(name)]
            files = (repositories or {}).get(component.get("repository_id"), {})
            directory = component.get("directory") or "."
            from platform.stages.services.match import client_ids
            if files:
                for service_id in client_ids(files, directory):
                    entry = next((item for item in EMULATORS if item["id"] == service_id), None)
                    if entry is not None:
                        _take_service(services, containers, entry, component, repositories, analysis)
            by_client = {name: emulator_from_client(files, directory, name) if files else None for name in owned}
            match = None
            client_ids_found = {item["id"] for item in by_client.values() if item}
            if len(client_ids_found) == 1:
                chosen = next(item for item in by_client.values() if item)
                if match is None or match["id"] == chosen["id"]:
                    match = chosen
                else:
                    match = None
            elif len(client_ids_found) > 1:
                match = None
            if match is not None and (not owned or not client_ids_found or client_ids_found == {match["id"]}):
                service = _take_service(services, containers, match, component, repositories, analysis)
                if service is None:
                    continue
                covered_by_client = [name for name in owned if by_client.get(name) and by_client[name]["id"] == match["id"]]
                if not files or (owned and len(covered_by_client) == len(owned)):
                    dependency["provisioning"] = "emulated"
                    dependency["local_assessment"] = {
                        "candidate": service["image"], "outcome": "compatible",
                        "reason": f"The platform runs {service['image']} for these capabilities.",
                        "unmet_capabilities": []}
                for name in owned:
                    used = by_client.get(name)
                    if used is not None and used["id"] == match["id"]:
                        requirements[name]["provided_by"] = "platform"
                    elif not files:
                        requirements[name]["provided_by"] = "platform"
            else:
                for name, specific in by_client.items():
                    if specific is None:
                        continue
                    requirements[name]["provided_by"] = "platform"
                    _take_service(services, containers, specific, component, repositories, analysis)
                if dependency.get("provisioning") in {"unknown", "external"} and owned and not external_required(dependency):
                    _mark_external(dependency)
                    for name in owned:
                        if requirements[name].get("provided_by") == "platform":
                            continue
                        requirements[name]["provided_by"] = "team"
                        requirements[name]["required"] = True
                if match is None and dependency.get("provisioning") == "emulated":
                    dependency["provisioning"] = "local"
                if (match is None and dependency.get("provisioning") == "unknown" and not owned
                        and any(external_required(other) for other in component.get("dependencies") or [] if other is not dependency)):
                    dependency["provisioning"] = "local"
        covered = set()
        for dependency in component.get("dependencies") or []:
            if not external_required(dependency):
                continue
            for name, requirement in requirements.items():
                if requirement.get("dependency") == dependency.get("name") and is_endpoint_or_key(name):
                    covered.update(_service_tokens(name))
        for dependency in component.get("dependencies") or []:
            if dependency.get("provisioning") != "unknown" or not covered:
                continue
            owned_names = [name for name, requirement in requirements.items() if requirement.get("dependency") == dependency.get("name")]
            if any(_service_tokens(name) & covered for name in owned_names):
                _mark_external(dependency)
        for name, requirement in list(requirements.items()):
            if requirement.get("dependency") or not is_endpoint_or_key(name):
                continue
            files = (repositories or {}).get(component.get("repository_id"), {})
            match = emulator_from_client(files, component.get("directory") or ".", name) if files else None
            if match is None:
                continue
            requirement["provided_by"] = "platform"
            _take_service(services, containers, match, component, repositories, analysis)
    _close_unknown_services(analysis)
    _align_image_family(containers)
    if containers:
        analysis["emulator_containers"] = containers
    else:
        analysis.pop("emulator_containers", None)


def stabilize_questions(analysis: dict, repositories: dict[str, dict[str, bytes]]) -> None:
    """Make version and input questions follow the source, not one model's wording.

    The same files produce the same runtime questions. An endpoint, key, or
    connection string is a team question only when no Podman emulator covers it
    and the source actually reads that name. Names the model invented are removed.
    """
    from platform.source_evidence import SourceEvidence
    evidence = SourceEvidence(repositories)
    for component in analysis.get("components", []):
        repository_id = component.get("repository_id")
        if repository_id not in repositories:
            continue
        roots = [item.get("path") for item in component.get("evidence") or [] if isinstance(item, dict) and item.get("path")]
        roots.extend(item for item in component.get("entrypoints") or [] if isinstance(item, str))
        indexed = {}
        if roots:
            for item in evidence.summary(repository_id, roots):
                if item.get("kind") != "environment" or item.get("has_default"):
                    continue
                name = item.get("variable")
                if isinstance(name, str) and _SERVICE_QUESTION.search(name) and name not in indexed:
                    indexed[name] = {"path": item["path"], "line": item["line"]}
        requirements = component.setdefault("input_requirements", {})
        if indexed:
            for name in list(requirements):
                requirement = requirements[name]
                if requirement.get("provided_by") == "team" and _SERVICE_QUESTION.search(name) and name not in indexed:
                    requirements.pop(name, None)
        for name, citation in indexed.items():
            files = repositories[repository_id]
            client = emulator_from_client(files, str(component.get("directory") or "."), name)
            if client is not None:
                if name in requirements:
                    requirements[name]["provided_by"] = "platform"
                continue
            current = requirements.get(name)
            if current and current.get("provided_by") == "platform" and client is None:
                current = None
            dependency = current.get("dependency") if isinstance(current, dict) else None
            if not dependency:
                dependency = _external_dependency(component, citation)
            requirements[name] = {
                "type": "string", "required": True,
                "sensitive": bool(re.search(r"(key|token|secret|password|credential|connection)", name, re.I)),
                "reason": "The source reads this value and no Podman emulator covers it.",
                "binding": "environment", "provided_by": "team", "dependency": dependency,
                "evidence": [citation]}
    assign_emulators(analysis, repositories)
    from platform.project_inputs import require_start_settings
    require_start_settings(analysis, repositories)


def _external_dependency(component: dict, citation: dict) -> str:
    for dependency in component.setdefault("dependencies", []):
        if not isinstance(dependency, dict):
            continue
        if dependency.get("provisioning") == "external" and external_required(dependency):
            return dependency["name"]
    name = "external-service"
    if any(isinstance(item, dict) and item.get("name") == name for item in component["dependencies"]):
        return name
    component["dependencies"].append({
        "name": name, "provisioning": "external",
        "reason": "The source reads this value and no Podman emulator covers it.",
        "capabilities": ["external service"], "evidence": [citation],
        "local_assessment": {"candidate": "podman emulator", "outcome": "incompatible",
                             "reason": "No Podman emulator covers this setting.",
                             "unmet_capabilities": ["external service"]}})
    return name


def _collapse_emulator_aliases(plan: dict, analysis: dict) -> None:
    """Keep one container per emulator. A model service named for the same image is the same container."""
    profile = plan.get("profile") if isinstance(plan.get("profile"), dict) else {}
    services = profile.get("services")
    if not isinstance(services, list):
        return
    canonical = {}
    for item in analysis.get("emulator_containers") or []:
        if isinstance(item, dict) and item.get("image") and item.get("service"):
            canonical.setdefault(item["image"], item["service"])
    rename = {}
    kept = []
    for service in services:
        if not isinstance(service, dict):
            kept.append(service)
            continue
        canonical_name = canonical.get(service.get("image"))
        if canonical_name and service.get("name") != canonical_name:
            rename[service["name"]] = canonical_name
            continue
        kept.append(service)
    if not rename:
        return
    profile["services"] = kept

    def swap(name: object) -> object:
        return rename.get(name, name)

    for application in profile.get("applications") or []:
        if isinstance(application, dict) and isinstance(application.get("depends_on"), list):
            folded = []
            for name in application["depends_on"]:
                renamed = swap(name)
                if renamed not in folded:
                    folded.append(renamed)
            application["depends_on"] = folded
    for binding in plan.get("dependency_bindings") or []:
        if isinstance(binding, dict):
            binding["target"] = swap(binding.get("target"))


def registered_emulator_images(analysis: dict | None = None) -> set[str]:
    """Images this platform runs for emulated services. An invented image is not in this set."""
    images = set()
    for entry in EMULATORS:
        if entry.get("image"):
            images.add(entry["image"])
        for item in (entry.get("clients") or {}).get("images") or []:
            if isinstance(item, dict) and item.get("image"):
                images.add(item["image"])
    for item in (analysis or {}).get("emulator_containers") or []:
        if isinstance(item, dict) and item.get("image"):
            images.add(item["image"])
    return images


def drop_unassigned_services(plan: dict, analysis: dict) -> None:
    """Remove a container that is not a selected emulator.

    A service whose endpoint or key is already a team input does not get an image pull.
    Mocked services stay. Registered emulator images stay.
    """
    profile = plan.get("profile") if isinstance(plan.get("profile"), dict) else None
    services = profile.get("services") if profile else None
    if not isinstance(services, list):
        return
    allowed = registered_emulator_images(analysis)
    removed = set()
    kept = []
    for service in services:
        if not isinstance(service, dict):
            kept.append(service)
            continue
        image = service.get("image")
        if service.get("fidelity") == "mocked" or image in allowed:
            kept.append(service)
            continue
        removed.add(service.get("name"))
    if not removed:
        return
    profile["services"] = kept
    applications = [item.get("name") for item in profile.get("applications") or [] if isinstance(item, dict)]
    for group in ("applications", "services"):
        for item in profile.get(group) or []:
            if isinstance(item, dict) and isinstance(item.get("depends_on"), list):
                item["depends_on"] = [name for name in item["depends_on"] if name not in removed]
    for binding in plan.get("dependency_bindings") or []:
        if not isinstance(binding, dict) or binding.get("target") not in removed:
            continue
        target = binding.get("component_id") if binding.get("component_id") in applications else (applications[0] if applications else None)
        if target:
            binding["target"] = target
            binding["ports"] = {}


def apply_platform_plan(plan: dict, analysis: dict) -> None:
    """Insert emulator services and cross-repository links into a plan that has no blockers."""
    if plan.get("blockers"):
        return
    profile = plan.setdefault("profile", {})
    applications = {item.get("name"): item for item in profile.get("applications", []) if isinstance(item, dict)}
    services = profile.setdefault("services", [])
    _collapse_emulator_aliases(plan, analysis)
    services = profile.setdefault("services", [])
    present = {item.get("name") for item in services if isinstance(item, dict)}
    bindings = plan.setdefault("dependency_bindings", [])
    bound = {(item.get("repository_id"), item.get("component_id"), item.get("dependency")) for item in bindings}
    for item in analysis.get("emulator_containers") or []:
        name = item["service"]
        if name in applications:
            name = "emu-" + name
        entry = next((candidate for candidate in EMULATORS if candidate["id"] == item["service"]), None)
        if name not in present:
            services.append(service_spec(name, item["image"], item["port"], entry or {}))
            present.add(name)
        else:
            for service in services:
                if isinstance(service, dict) and service.get("name") == name:
                    service["image"] = item["image"]
                    if entry:
                        service["memory_mb"] = entry.get("memory_mb", service.get("memory_mb", 256))
                        service["cpus"] = entry.get("cpus", service.get("cpus", 0.25))
                        apply_registered_runtime(service, entry)
        parent = next(service for service in services if isinstance(service, dict) and service.get("name") == name)
        for companion in (entry or {}).get("companions") or []:
            companion_name = companion["name"]
            if companion_name not in present:
                services.append(service_spec(companion_name, companion["image"], companion["port"], companion))
                present.add(companion_name)
            depends = parent.setdefault("depends_on", [])
            if companion_name not in depends:
                depends.append(companion_name)
            declare_service_secrets(plan, companion_name, companion)
        if entry:
            declare_service_secrets(plan, name, entry)
        for component_id in item.get("components") or []:
            application = applications.get(component_id)
            if application is None:
                continue
            depends = application.setdefault("depends_on", [])
            if name not in depends:
                depends.append(name)
        item["service"] = name
    by_component: dict[str, list] = {}
    for item in analysis.get("emulator_containers") or []:
        for component_id in item.get("components") or []:
            by_component.setdefault(component_id, []).append(item)
    for component in analysis.get("components", []):
        owned = by_component.get(component.get("component_id"), [])
        if len(owned) != 1:
            continue
        item = owned[0]
        entry = emulator_by_id(str(item.get("service") or ""))
        if entry is None:
            continue
        service = item["service"] if item["service"] not in applications else "emu-" + item["service"]
        for dependency in component.get("dependencies") or []:
            if not isinstance(dependency, dict) or dependency.get("provisioning") != "emulated":
                continue
            identity = (component["repository_id"], component["component_id"], dependency["name"])
            if identity in bound:
                continue
            bindings.append({"repository_id": identity[0], "component_id": identity[1], "dependency": identity[2],
                             "target": service, "ports": {"service": entry["port"]}})
            bound.add(identity)
    for connection in analysis.get("connections") or []:
        source, target = connection.get("source"), connection.get("target")
        application = applications.get(source)
        if application is None or target not in applications or source == target:
            continue
        depends = application.setdefault("depends_on", [])
        if target not in depends:
            depends.append(target)
    for component in analysis.get("components") or []:
        if by_component.get(component.get("component_id")):
            continue
        for dependency in component.get("dependencies") or []:
            if isinstance(dependency, dict) and dependency.get("provisioning") == "emulated":
                dependency["provisioning"] = "local"
    drop_unassigned_services(plan, analysis)

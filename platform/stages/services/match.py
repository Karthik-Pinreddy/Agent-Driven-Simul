"""Client libraries that select a sandbox service. A variable or folder name does not."""

CLIENT_MARKERS = (
    ("blob", ("azure.storage.blob", "BlobServiceClient", "ContainerClient", "BlobClient")),
    ("queue", ("azure.storage.queue", "QueueServiceClient", "QueueClient")),
    ("table", ("azure.data.tables", "azure.storage.table", "TableServiceClient", "TableClient")),
    ("cosmos", ("azure.cosmos", "CosmosClient")),
    ("postgres", ("psycopg", "asyncpg", "psycopg2", "pg8000", "pgvector")),
    ("mysql", ("pymysql", "mysql.connector", "MySQLdb")),
    ("mongo", ("pymongo", "MongoClient")),
    ("redis", ("redis.Redis", "from redis", "import redis")),
    ("mssql", ("pyodbc", "pymssql")),
    ("kafka", ("confluent_kafka", "kafka.KafkaProducer", "kafka.KafkaConsumer")),
    ("rabbitmq", ("pika.", "import pika", "from pika")),
    ("elasticsearch", ("elasticsearch",)),
    ("s3", ("boto3.client(\"s3\"", "boto3.client('s3'", "minio")),
    ("keycloak", ("from keycloak", "import keycloak")),
    ("nats", ("import nats", "from nats")),
    ("mqtt", ("paho.mqtt",)),
    ("couchdb", ("import couchdb", "from couchdb")),
    ("neo4j", ("neo4j",)),
    ("dynamodb", ("boto3.client(\"dynamodb\"", "boto3.client('dynamodb'")),
    ("solr", ("import pysolr", "from pysolr")),
    ("qdrant", ("qdrant_client",)),
    ("cassandra", ("from cassandra", "import cassandra")),
    ("activemq", ("stomp",)),
)

PACKAGE_TO_SERVICE = {
    "azure-storage-blob": "blob",
    "azure-storage-queue": "queue",
    "azure-data-tables": "table",
    "azure-cosmos": "cosmos",
    "psycopg": "postgres",
    "psycopg2": "postgres",
    "asyncpg": "postgres",
    "pgvector": "postgres",
    "pymysql": "mysql",
    "pymongo": "mongo",
    "redis": "redis",
    "pyodbc": "mssql",
    "pymssql": "mssql",
    "confluent-kafka": "kafka",
    "pika": "rabbitmq",
    "elasticsearch": "elasticsearch",
    "python-keycloak": "keycloak",
    "nats-py": "nats",
    "paho-mqtt": "mqtt",
    "couchdb": "couchdb",
    "neo4j": "neo4j",
    "qdrant-client": "qdrant",
    "pysolr": "solr",
    "cassandra-driver": "cassandra",
}


def _texts(files: dict[str, bytes], directory: str):
    prefix = "" if directory in {None, "", "."} else str(directory).rstrip("/") + "/"
    for path, content in files.items():
        if prefix and path != prefix[:-1] and not path.startswith(prefix):
            continue
        if any(part.casefold() in {"test", "tests", "__tests__"} for part in path.split("/")[:-1]):
            continue
        if len(content) > 256_000 or b"\x00" in content[:1024]:
            continue
        yield path, content.decode("utf-8", "replace")


def service_ids_in_text(text: str) -> list[str]:
    """Service ids whose client library appears in this source text."""
    found = []
    for service_id, markers in CLIENT_MARKERS:
        if any(marker in text for marker in markers) and service_id not in found:
            found.append(service_id)
    return found


def service_id_for_text(text: str) -> str | None:
    found = service_ids_in_text(text)
    return found[0] if len(found) == 1 else None


def client_ids(files: dict[str, bytes], directory: str = ".") -> list[str]:
    """Services used by this folder. A declared package or a client import counts. A name alone does not."""
    found = []
    for _path, text in _texts(files, directory):
        for service_id in service_ids_in_text(text):
            if service_id not in found:
                found.append(service_id)
    prefix = "" if directory in {None, "", "."} else str(directory).rstrip("/") + "/"
    for path, content in files.items():
        if prefix and not path.startswith(prefix):
            continue
        if path.rsplit("/", 1)[-1].casefold() not in {"requirements.txt", "requirements.in"}:
            continue
        for line in content.decode("utf-8", "replace").splitlines():
            package = line.split("#", 1)[0].strip().casefold()
            for separator in ("==", ">=", "<=", "~=", "!=", ">", "<", "["):
                package = package.split(separator, 1)[0]
            service_id = PACKAGE_TO_SERVICE.get(package.strip())
            if service_id and service_id not in found:
                found.append(service_id)
    return found

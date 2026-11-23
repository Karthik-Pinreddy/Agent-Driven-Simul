"""Client libraries that select a sandbox service. A variable or folder name does not."""

import json
import re

CLIENT_MARKERS = (
    ("blob", ("azure.storage.blob", "BlobServiceClient", "ContainerClient", "BlobClient", "@azure/storage-blob", "Azure.Storage.Blobs",
              "com.azure.storage.blob", "azblob.")),
    ("queue", ("azure.storage.queue", "QueueServiceClient", "QueueClient", "@azure/storage-queue", "Azure.Storage.Queues", "com.azure.storage.queue")),
    ("table", ("azure.data.tables", "azure.storage.table", "TableServiceClient", "TableClient", "@azure/data-tables", "Azure.Data.Tables", "com.azure.data.tables")),
    ("cosmos", ("azure.cosmos", "CosmosClient", "@azure/cosmos", "Microsoft.Azure.Cosmos", "com.azure.cosmos", "azcosmos.")),
    ("postgres", ("psycopg", "asyncpg", "psycopg2", "pg8000", "pgvector", "Npgsql", "require('pg')", 'require("pg")', "from 'pg'", 'from "pg"',
                  "org.postgresql", "jdbc:postgresql", "github.com/jackc/pgx", "github.com/lib/pq", "postgresql://", "postgres://")),
    ("mysql", ("pymysql", "mysql.connector", "MySQLdb", "MySqlConnector", "MySql.Data", "require('mysql", 'require("mysql', "from 'mysql", 'from "mysql',
               "com.mysql.cj", "jdbc:mysql", "jdbc:mariadb", "github.com/go-sql-driver/mysql", "mysql://")),
    ("mongo", ("pymongo", "MongoClient", "mongoose", "MongoDB.Driver", "com.mongodb", "go.mongodb.org/mongo-driver", "mongodb://", "mongodb+srv://")),
    ("redis", ("redis.Redis", "from redis", "import redis", "StackExchange.Redis", "ioredis", "require('redis')", 'require("redis")', "from 'redis'",
               "io.lettuce", "redis.clients.jedis", "github.com/redis/go-redis", "github.com/go-redis/redis", "redis://")),
    ("mssql", ("pyodbc", "pymssql", "Microsoft.Data.SqlClient", "System.Data.SqlClient", "require('mssql')", 'require("mssql")', "from 'mssql'",
               "com.microsoft.sqlserver", "jdbc:sqlserver", "github.com/microsoft/go-mssqldb", "github.com/denisenkom/go-mssqldb")),
    ("kafka", ("confluent_kafka", "kafka.KafkaProducer", "kafka.KafkaConsumer", "kafkajs", "Confluent.Kafka", "org.apache.kafka",
               "org.springframework.kafka", "github.com/segmentio/kafka-go", "github.com/confluentinc/confluent-kafka-go", "github.com/IBM/sarama")),
    ("rabbitmq", ("pika.", "import pika", "from pika", "amqplib", "RabbitMQ.Client", "com.rabbitmq", "org.springframework.amqp", "github.com/rabbitmq/amqp091-go",
                  "github.com/streadway/amqp", "amqp://")),
    ("elasticsearch", ("elasticsearch", "@elastic/elasticsearch", "Elastic.Clients.Elasticsearch", "co.elastic.clients", "github.com/elastic/go-elasticsearch")),
    ("s3", ("boto3.client(\"s3\"", "boto3.client('s3'", "minio", "@aws-sdk/client-s3", "AWSSDK.S3", "software.amazon.awssdk.services.s3",
            "com.amazonaws.services.s3", "aws-sdk-go-v2/service/s3", "aws-sdk-go/service/s3")),
    ("keycloak", ("from keycloak", "import keycloak", "keycloak-connect", "keycloak-js", "Keycloak.AuthServices", "org.keycloak")),
    ("nats", ("import nats", "from nats", "require('nats')", 'require("nats")', "NATS.Client", "io.nats.client", "github.com/nats-io/nats.go")),
    ("mqtt", ("paho.mqtt", "require('mqtt')", 'require("mqtt")', "MQTTnet", "org.eclipse.paho", "github.com/eclipse/paho.mqtt.golang")),
    ("couchdb", ("import couchdb", "from couchdb", "require('nano')", 'require("nano")', "MyCouch", "org.ektorp")),
    ("neo4j", ("neo4j", "Neo4j.Driver", "org.neo4j.driver", "github.com/neo4j/neo4j-go-driver")),
    ("dynamodb", ("boto3.client(\"dynamodb\"", "boto3.client('dynamodb'", "boto3.resource(\"dynamodb\"", "boto3.resource('dynamodb'",
                  "@aws-sdk/client-dynamodb", "AWSSDK.DynamoDBv2", "software.amazon.awssdk.services.dynamodb", "aws-sdk-go-v2/service/dynamodb")),
    ("solr", ("import pysolr", "from pysolr", "SolrNet", "org.apache.solr.client.solrj")),
    ("qdrant", ("qdrant_client", "@qdrant/js-client-rest", "Qdrant.Client", "io.qdrant.client", "github.com/qdrant/go-client")),
    ("cassandra", ("from cassandra", "import cassandra", "cassandra-driver", "CassandraCSharpDriver", "com.datastax.oss.driver", "github.com/gocql/gocql")),
    ("activemq", ("stomp", "Apache.NMS", "org.apache.activemq")),
    ("memcached", ("pymemcache", "python-memcached", "EnyimMemcached", "net.spy.memcached", "github.com/bradfitz/gomemcache")),
    ("servicebus", ("azure.servicebus", "@azure/service-bus", "Azure.Messaging.ServiceBus", "com.azure.messaging.servicebus", "azservicebus.")),
    ("eventhubs", ("azure.eventhub", "@azure/event-hubs", "Azure.Messaging.EventHubs", "com.azure.messaging.eventhubs", "azeventhubs.")),
)

PACKAGE_TO_SERVICE = {
    # Python
    "azure-storage-blob": "blob", "azure-storage-queue": "queue", "azure-data-tables": "table", "azure-cosmos": "cosmos",
    "psycopg": "postgres", "psycopg2": "postgres", "psycopg2-binary": "postgres", "asyncpg": "postgres", "pgvector": "postgres",
    "pymysql": "mysql", "mysql-connector-python": "mysql", "pymongo": "mongo", "motor": "mongo", "redis": "redis",
    "pyodbc": "mssql", "pymssql": "mssql", "confluent-kafka": "kafka", "kafka-python": "kafka", "pika": "rabbitmq", "aio-pika": "rabbitmq",
    "elasticsearch": "elasticsearch", "python-keycloak": "keycloak", "nats-py": "nats", "paho-mqtt": "mqtt", "couchdb": "couchdb",
    "neo4j": "neo4j", "qdrant-client": "qdrant", "pysolr": "solr", "cassandra-driver": "cassandra", "pymemcache": "memcached",
    "azure-servicebus": "servicebus", "azure-eventhub": "eventhubs", "minio": "s3",
    # Node
    "@azure/storage-blob": "blob", "@azure/storage-queue": "queue", "@azure/data-tables": "table", "@azure/cosmos": "cosmos",
    "pg": "postgres", "postgres": "postgres", "mysql": "mysql", "mysql2": "mysql", "mongodb": "mongo", "mongoose": "mongo",
    "ioredis": "redis", "mssql": "mssql", "kafkajs": "kafka", "amqplib": "rabbitmq", "@elastic/elasticsearch": "elasticsearch",
    "@aws-sdk/client-s3": "s3", "@aws-sdk/client-dynamodb": "dynamodb", "nats": "nats", "mqtt": "mqtt", "nano": "couchdb",
    "neo4j-driver": "neo4j", "@qdrant/js-client-rest": "qdrant", "cassandra-driver": "cassandra", "memjs": "memcached",
    "@azure/service-bus": "servicebus", "@azure/event-hubs": "eventhubs",
    # .NET
    "azure.storage.blobs": "blob", "azure.storage.queues": "queue", "azure.data.tables": "table", "microsoft.azure.cosmos": "cosmos",
    "npgsql": "postgres", "npgsql.entityframeworkcore.postgresql": "postgres", "mysqlconnector": "mysql", "mysql.data": "mysql",
    "pomelo.entityframeworkcore.mysql": "mysql", "mongodb.driver": "mongo", "stackexchange.redis": "redis",
    "microsoft.extensions.caching.stackexchangeredis": "redis", "microsoft.data.sqlclient": "mssql", "system.data.sqlclient": "mssql",
    "microsoft.entityframeworkcore.sqlserver": "mssql", "confluent.kafka": "kafka", "rabbitmq.client": "rabbitmq",
    "elastic.clients.elasticsearch": "elasticsearch", "awssdk.s3": "s3", "awssdk.dynamodbv2": "dynamodb", "nats.client": "nats",
    "mqttnet": "mqtt", "neo4j.driver": "neo4j", "cassandracsharpdriver": "cassandra", "enyimmemcachedcore": "memcached",
    "azure.messaging.servicebus": "servicebus", "azure.messaging.eventhubs": "eventhubs",
    # Java (groupId:artifactId or artifactId)
    "com.azure:azure-storage-blob": "blob", "com.azure:azure-storage-queue": "queue", "com.azure:azure-data-tables": "table",
    "com.azure:azure-cosmos": "cosmos", "org.postgresql:postgresql": "postgres", "com.mysql:mysql-connector-j": "mysql",
    "mysql:mysql-connector-java": "mysql", "org.mariadb.jdbc:mariadb-java-client": "mysql", "org.mongodb:mongodb-driver-sync": "mongo",
    "io.lettuce:lettuce-core": "redis", "redis.clients:jedis": "redis", "org.springframework.boot:spring-boot-starter-data-redis": "redis",
    "com.microsoft.sqlserver:mssql-jdbc": "mssql", "org.apache.kafka:kafka-clients": "kafka", "org.springframework.kafka:spring-kafka": "kafka",
    "com.rabbitmq:amqp-client": "rabbitmq", "org.springframework.boot:spring-boot-starter-amqp": "rabbitmq",
    "co.elastic.clients:elasticsearch-java": "elasticsearch", "software.amazon.awssdk:s3": "s3", "software.amazon.awssdk:dynamodb": "dynamodb",
    "io.nats:jnats": "nats", "org.eclipse.paho:org.eclipse.paho.client.mqttv3": "mqtt", "org.neo4j.driver:neo4j-java-driver": "neo4j",
    "com.datastax.oss:java-driver-core": "cassandra", "org.apache.activemq:activemq-client": "activemq",
    "com.azure:azure-messaging-servicebus": "servicebus", "com.azure:azure-messaging-eventhubs": "eventhubs",
    # Go modules
    "github.com/jackc/pgx/v5": "postgres", "github.com/jackc/pgx/v4": "postgres", "github.com/lib/pq": "postgres",
    "github.com/go-sql-driver/mysql": "mysql", "go.mongodb.org/mongo-driver": "mongo", "github.com/redis/go-redis/v9": "redis",
    "github.com/go-redis/redis/v8": "redis", "github.com/microsoft/go-mssqldb": "mssql", "github.com/segmentio/kafka-go": "kafka",
    "github.com/confluentinc/confluent-kafka-go/v2": "kafka", "github.com/IBM/sarama": "kafka", "github.com/rabbitmq/amqp091-go": "rabbitmq",
    "github.com/elastic/go-elasticsearch/v8": "elasticsearch", "github.com/aws/aws-sdk-go-v2/service/s3": "s3",
    "github.com/aws/aws-sdk-go-v2/service/dynamodb": "dynamodb", "github.com/nats-io/nats.go": "nats",
    "github.com/eclipse/paho.mqtt.golang": "mqtt", "github.com/neo4j/neo4j-go-driver/v5": "neo4j", "github.com/gocql/gocql": "cassandra",
    "github.com/bradfitz/gomemcache": "memcached", "github.com/Azure/azure-sdk-for-go/sdk/storage/azblob": "blob",
    "github.com/Azure/azure-sdk-for-go/sdk/data/azcosmos": "cosmos", "github.com/Azure/azure-sdk-for-go/sdk/messaging/azservicebus": "servicebus",
    "github.com/Azure/azure-sdk-for-go/sdk/messaging/azeventhubs": "eventhubs",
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


def declared_packages(path: str, content: bytes) -> list[str]:
    """Package identifiers declared by one dependency manifest, lower-cased. Unknown manifests yield nothing."""
    name = path.rsplit("/", 1)[-1].casefold()
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        return []
    found: list[str] = []
    if name in {"requirements.txt", "requirements.in"} or name.startswith("requirements") and name.endswith(".txt"):
        for line in text.splitlines():
            package = line.split("#", 1)[0].strip().casefold()
            for separator in ("==", ">=", "<=", "~=", "!=", ">", "<", "[", ";", " "):
                package = package.split(separator, 1)[0]
            if package and not package.startswith("-"):
                found.append(package.strip())
    elif name == "pyproject.toml":
        found.extend(match.casefold() for match in re.findall(r'^\s*"?([A-Za-z0-9][A-Za-z0-9_.-]*)"?\s*(?:[=<>~!\[;]|$)', _toml_dependency_lines(text), re.M))
    elif name == "package.json":
        try:
            data = json.loads(text)
        except ValueError:
            return []
        for section in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
            block = data.get(section) if isinstance(data, dict) else None
            if isinstance(block, dict):
                found.extend(str(key).casefold() for key in block)
    elif name.endswith((".csproj", ".fsproj", ".vbproj", ".props", ".targets")):
        found.extend(match.casefold() for match in re.findall(r'<PackageReference\s+[^>]*Include="([^"]+)"', text))
    elif name == "pom.xml":
        for group, artifact in re.findall(r"<dependency>\s*<groupId>([^<]+)</groupId>\s*<artifactId>([^<]+)</artifactId>", text, re.S):
            found.append(f"{group.strip()}:{artifact.strip()}".casefold())
    elif name.startswith("build.gradle"):
        found.extend(f"{group}:{artifact}".casefold() for group, artifact in
                     re.findall(r"""['"]([A-Za-z0-9_.-]+):([A-Za-z0-9_.-]+)(?::[^'"]*)?['"]""", text))
    elif name == "go.mod":
        found.extend(match.casefold() for match in re.findall(r"^\s*([A-Za-z0-9][A-Za-z0-9_./-]+)\s+v[0-9]", text, re.M))
    return found


def _toml_dependency_lines(text: str) -> str:
    """Lines inside [project] dependencies / [tool.poetry.dependencies] / optional groups."""
    lines = []
    inside = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("["):
            inside = stripped.startswith(("[project]", "[project.optional-dependencies", "[tool.poetry.dependencies", "[tool.poetry.group"))
            continue
        if inside and stripped.startswith("dependencies"):
            inside = "dependencies-list"
            continue
        if inside:
            lines.append(stripped.strip(",").strip())
    return "\n".join(lines)


def _lookup_package(package: str) -> str | None:
    package = package.casefold().strip()
    service_id = PACKAGE_TO_SERVICE.get(package)
    if service_id:
        return service_id
    # Java coordinates may be declared with only the artifact; Go modules may carry a major-version suffix.
    for key, value in PACKAGE_TO_SERVICE.items():
        if ":" in key and key.split(":", 1)[1] == package:
            return value
        if key.startswith("github.com/") and package.startswith(key.rsplit("/v", 1)[0]) and package.rsplit("/v", 1)[0] == key.rsplit("/v", 1)[0]:
            return value
    return None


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
        for package in declared_packages(path, content):
            service_id = _lookup_package(package)
            if service_id and service_id not in found:
                found.append(service_id)
    return found

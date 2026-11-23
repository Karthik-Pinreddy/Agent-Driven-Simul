import unittest

from platform.setting_facts import inspect_source
from platform.stages.services.match import client_ids, declared_packages, service_ids_in_text


class MultiLanguageClientTests(unittest.TestCase):
    def test_client_markers_recognise_dotnet_node_java_and_go_libraries(self) -> None:
        cases = {
            'using StackExchange.Redis;\nvar mux = ConnectionMultiplexer.Connect(cs);': ["redis"],
            "const { Pool } = require('pg');": ["postgres"],
            "import { BlobServiceClient } from '@azure/storage-blob';": ["blob"],
            "import org.springframework.kafka.core.KafkaTemplate;": ["kafka"],
            'import "github.com/jackc/pgx/v5/pgxpool"': ["postgres"],
            "const mongoose = require('mongoose');": ["mongo"],
            "using Azure.Messaging.ServiceBus;": ["servicebus"],
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(service_ids_in_text(text), expected)

    def test_declared_packages_are_read_from_each_ecosystem_manifest(self) -> None:
        self.assertEqual(declared_packages("package.json", b'{"dependencies": {"ioredis": "^5", "express": "4"}}'), ["ioredis", "express"])
        self.assertEqual(declared_packages("Api/Api.csproj", b'<Project><ItemGroup><PackageReference Include="Npgsql" Version="8.0.0" /></ItemGroup></Project>'), ["npgsql"])
        self.assertEqual(declared_packages("pom.xml", b"<project><dependencies><dependency><groupId>org.postgresql</groupId><artifactId>postgresql</artifactId></dependency></dependencies></project>"),
                         ["org.postgresql:postgresql"])
        self.assertEqual(declared_packages("build.gradle", b"dependencies { implementation 'io.lettuce:lettuce-core:6.3.0' }"), ["io.lettuce:lettuce-core"])
        self.assertEqual(declared_packages("go.mod", b"module app\n\nrequire (\n\tgo.mongodb.org/mongo-driver v1.15.0\n)\n"), ["go.mongodb.org/mongo-driver"])
        self.assertEqual(declared_packages("requirements.txt", b"psycopg2-binary==2.9 ; python_version>'3'\n# comment\n-r base.txt\n"), ["psycopg2-binary"])
        self.assertEqual(declared_packages("pyproject.toml", b'[project]\ndependencies = [\n  "redis>=5",\n  "fastapi",\n]\n'), ["redis", "fastapi"])
        self.assertEqual(declared_packages("README.md", b"redis"), [])

    def test_client_ids_combine_source_and_manifests_across_languages(self) -> None:
        files = {
            "svc/Program.cs": b'var app = builder.Build();\n',
            "svc/svc.csproj": b'<Project><ItemGroup><PackageReference Include="Microsoft.Data.SqlClient" Version="5" /></ItemGroup></Project>',
            "web/package.json": b'{"dependencies": {"kafkajs": "2"}}',
            "web/index.js": b"const { Kafka } = require('kafkajs');",
            "worker/go.mod": b"module worker\nrequire github.com/redis/go-redis/v9 v9.5.1\n",
            "tests/test_x.py": b"import pymongo\n",
        }
        self.assertEqual(client_ids(files, "svc"), ["mssql"])
        self.assertEqual(client_ids(files, "web"), ["kafka"])
        self.assertEqual(client_ids(files, "worker"), ["redis"])
        self.assertEqual(client_ids(files, "tests"), [], "a test-only import does not select a service")

    def test_dotnet_configuration_reads_become_configuration_facts(self) -> None:
        source = (b'var cs = builder.Configuration.GetConnectionString("Main");\n'
                  b'var url = Configuration["Search:Endpoint"];\n'
                  b'var retries = config.GetValue<int>("Retries", 3);\n'
                  b'var key = Environment.GetEnvironmentVariable("API_KEY");\n'
                  b'// Configuration["Commented:Out"]\n')
        inspection = inspect_source("Api/Program.cs", source)
        self.assertEqual([(item.name, item.line) for item in inspection.configuration],
                         [("ConnectionStrings:Main", 1), ("Search:Endpoint", 2), ("Retries", 3)])
        self.assertIn("API_KEY", inspection.settings)


if __name__ == "__main__":
    unittest.main()

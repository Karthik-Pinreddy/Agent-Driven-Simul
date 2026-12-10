import io
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from platform.environment import DockerEnvironment, ExecResult, ExecutionFailure
from platform.errors import RunnerError
from platform.profile import ProjectProfile
from platform.service_resources import seed_loader, seed_request
from platform.stages.plan.validate import _service_seeds
from tests.test_profiles import manual_profile


class ServiceSeedTests(unittest.TestCase):
    def test_loaders_cover_each_emulator_and_reject_unknown_pairs(self) -> None:
        self.assertEqual(seed_request({"service": "postgres", "path": "seed/incident.sql", "database": "orders"}, "/tmp/sandbox-seed/00-incident.sql"),
                         ["psql", "-U", "postgres", "-v", "ON_ERROR_STOP=1", "-d", "orders", "-f", "/tmp/sandbox-seed/00-incident.sql"])
        self.assertEqual(seed_request({"service": "mongo", "path": "fixtures/customers.json"}, "/tmp/sandbox-seed/00-customers.json")[2:6],
                         ["--db", "app", "--collection", "customers"])
        self.assertIsNone(seed_loader("postgres", "data.json"))
        self.assertIsNone(seed_loader("blob", "data.sql"))
        with self.assertRaises(ValueError):
            seed_request({"service": "postgres", "path": "x.sql", "database": "bad name;"}, "/tmp/x")

    def test_plan_seeds_must_name_a_started_emulator_and_an_uploaded_file(self) -> None:
        profile = {"services": [{"name": "emu-postgres", "fidelity": "emulated"}, {"name": "mock-api", "fidelity": "mocked"}]}
        repositories = {"a" * 32: {"seed/incident.sql": b"insert into t values (1);", "notes.txt": b"x"}}
        seeds = _service_seeds([{"service": "postgres", "path": "seed/incident.sql", "database": "orders"}], profile, repositories)
        self.assertEqual(seeds, [{"service": "postgres", "path": f"repositories/{'a' * 32}/seed/incident.sql", "target": "emu-postgres", "database": "orders"}])
        self.assertEqual(_service_seeds([{"service": "postgres", "path": "incident.sql"}], profile, repositories)[0]["target"], "emu-postgres",
                         "a unique basename resolves to its uploaded path")
        self.assertEqual(_service_seeds([{"service": "postgres", "path": f"repositories/{'a' * 32}/seed/incident.sql"}], profile, repositories)[0]["path"],
                         f"repositories/{'a' * 32}/seed/incident.sql", "the container-style path the planner uses elsewhere is accepted")
        for bad in ([{"service": "mysql", "path": "seed/incident.sql"}], [{"service": "postgres", "path": "missing.sql"}],
                    [{"service": "postgres", "path": "notes.txt"}], [{"service": "postgres"}]):
            with self.subTest(bad=bad), self.assertRaises(RunnerError):
                _service_seeds(bad, profile, repositories)
        self.assertEqual(_service_seeds(None, profile, repositories), [])

    def test_runner_copies_fixtures_in_and_runs_the_loader_after_readiness(self) -> None:
        data = manual_profile()
        data["services"] = [{"name": "emu-postgres", "image": "postgres:16.6-alpine", "fidelity": "emulated", "readiness": {"probe": "tcp", "port": 5432}}]
        data["service_seeds"] = [{"service": "postgres", "path": "repositories/aa/seed/incident.sql", "target": "emu-postgres", "database": "orders"}]
        profile = ProjectProfile.parse(data)
        with tempfile.TemporaryDirectory() as directory:
            environment = DockerEnvironment(profile, Path(directory))
            environment.source_files = {"repositories/aa/seed/incident.sql": b"insert into t values (1);"}
            with patch.object(environment, "run", return_value=ExecResult(0, "")) as run:
                environment._seed_service("container", "emu-postgres")
            commands = [call.args[0] for call in run.call_args_list]
            self.assertEqual(commands[0][:3], ["exec", "container", "mkdir"])
            self.assertEqual(commands[1][:2], ["cp", "-a"])
            archive = tarfile.open(fileobj=io.BytesIO(run.call_args_list[1].kwargs["content"]))
            self.assertEqual(archive.getnames(), ["00-incident.sql"])
            self.assertEqual(commands[2][-2:], ["-f", "/tmp/sandbox-seed/00-incident.sql"])
            self.assertIn("orders", commands[2])
            with patch.object(environment, "run", return_value=ExecResult(1, "syntax error")), self.assertRaises(ExecutionFailure):
                environment._seed_service("container", "emu-postgres")
            environment.source_files = {}
            with patch.object(environment, "run", return_value=ExecResult(0, "")), self.assertRaises(ExecutionFailure):
                environment._seed_service("container", "emu-postgres")
        with self.assertRaises(RunnerError):
            ProjectProfile.parse(data | {"service_seeds": [{"service": "postgres", "path": "x.sql", "target": "web"}]})


if __name__ == "__main__":
    unittest.main()

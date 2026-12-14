import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from platform import live
from platform.errors import RunnerError

SESSION = "f" * 32
PREFIX = "sandbox-runner-0123456789abcdef"
PS_OUTPUT = (f"{PREFIX}-web-aaaaaa\tpython:3.12-slim\tUp 2 minutes\n"
             f"{PREFIX}-emu-postgres-bbbbbb\tpostgres:16.6-alpine\tUp 2 minutes\n"
             f"{PREFIX}-mock-azure-openai-cccccc\twiremock/wiremock:3.9.1\tUp 2 minutes\n"
             f"{PREFIX}-egress-proxy-dddddd\tmanual-sandbox-egress:x\tUp 2 minutes\n"
             f"{PREFIX}-access-gateway-eeeeee\thaproxy:3.2-alpine\tUp 2 minutes\n")


def completed(stdout: bytes = b"", returncode: int = 0, stderr: bytes = b"") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(["podman"], returncode, stdout, stderr)


class LiveInspectionTests(unittest.TestCase):
    def test_live_commands_use_podman(self) -> None:
        with patch("platform.live.subprocess.run", return_value=completed()) as run:
            live._podman(["ps"])
        self.assertEqual(run.call_args.args[0], ["podman", "ps"])

    def test_session_containers_come_from_labels_and_hide_platform_helpers(self) -> None:
        with patch.object(live, "_podman", return_value=completed(PS_OUTPUT.encode())) as docker:
            containers = live.session_containers(SESSION)
        self.assertIn(f"label=sandbox-job={SESSION}", docker.call_args.args[0])
        self.assertEqual([(item["alias"], item["kind"]) for item in containers],
                         [("web", "application"), ("mock-azure-openai", "mock"), ("emu-postgres", "service")])
        with self.assertRaises(RunnerError):
            live.session_containers("not-a-session")
        with patch.object(live, "_podman", return_value=completed(PS_OUTPUT.encode())):
            inspectors = live.available_inspectors(SESSION)
        self.assertEqual(inspectors, [{"alias": "emu-postgres", "service": "postgres", "label": "SQL", "snapshot": True}])

    def test_logs_follow_with_a_since_cursor_and_bounded_tail(self) -> None:
        log = b"2026-11-23T10:00:00.000000000Z first\n2026-11-23T10:00:01.000000000Z second\n"
        with patch.object(live, "_podman", side_effect=[completed(PS_OUTPUT.encode()), completed(log)]) as docker:
            result = live.container_logs(SESSION, "web", since="2026-11-23T09:59:00Z", tail=99999)
        args = docker.call_args.args[0]
        self.assertEqual(args[:2], ["logs", "--timestamps"])
        self.assertEqual(args[args.index("--tail") + 1], "5000")
        self.assertEqual(args[args.index("--since") + 1], "2026-11-23T09:59:00Z")
        self.assertTrue(args[-1].endswith("-web-aaaaaa"))
        self.assertEqual(result["next_since"], "2026-11-23T10:00:01.000000000Z")
        with patch.object(live, "_podman", return_value=completed(PS_OUTPUT.encode())), self.assertRaises(RunnerError):
            live.container_logs(SESSION, "egress-proxy")

    def test_exec_is_bounded_audited_and_non_interactive(self) -> None:
        with patch.object(live, "_podman", side_effect=[completed(PS_OUTPUT.encode()), completed(b"total 0\n", 0)]) as docker, \
                self.assertLogs(level="INFO") as logs:
            result = live.exec_command(SESSION, "web", ["ls", "-la"], user="alice", workdir="/work/source")
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["output"], "total 0\n")
        self.assertEqual(docker.call_args.args[0][:4], ["exec", "--workdir", "/work/source", f"{PREFIX}-web-aaaaaa"])
        self.assertEqual(docker.call_args.kwargs["timeout"], live.EXEC_TIMEOUT)
        self.assertTrue(any("alice" in line and "ls -la" in line for line in logs.output))
        for bad in ([], "ls", ["x" * 5000], [1]):
            with self.subTest(bad=bad), self.assertRaises(RunnerError):
                live.exec_command(SESSION, "web", bad, user="alice")
        with patch.object(live, "_podman", return_value=completed(PS_OUTPUT.encode())), self.assertRaises(RunnerError):
            live.exec_command(SESSION, "web", ["ls"], user="alice", workdir="relative")

    def test_inspectors_substitute_the_query_into_the_emulator_client(self) -> None:
        with patch.object(live, "_podman", side_effect=[completed(PS_OUTPUT.encode()), completed(PS_OUTPUT.encode()), completed(b" count \n 3\n")]) as docker:
            result = live.inspect_service(SESSION, "emu-postgres", "select count(*) from orders", user="alice", database="shop")
        self.assertEqual(docker.call_args.args[0][2:], ["psql", "-U", "postgres", "-d", "shop", "-c", "select count(*) from orders"])
        self.assertEqual(result["inspector"], "SQL")
        with patch.object(live, "_podman", return_value=completed(PS_OUTPUT.encode())):
            with self.assertRaises(RunnerError):
                live.inspect_service(SESSION, "web", "ls", user="alice")
            with self.assertRaises(RunnerError):
                live.inspect_service(SESSION, "emu-postgres", "x", user="alice", database="bad name")

    def test_mock_journal_is_read_through_the_proxy_container_and_strips_credentials(self) -> None:
        journal = {"requests": [{"request": {"method": "POST", "url": "/openai/deployments/x/chat/completions", "loggedDate": 1700000000000,
                                             "headers": {"api-key": "secret", "Content-Type": "application/json"}, "body": "{\"messages\":[]}"},
                                 "responseDefinition": {"status": 200}, "wasMatched": True, "stubMapping": {"name": "chat"}}]}
        raw = ("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\r\n" + json.dumps(journal)).encode()
        with patch.object(live, "_podman", side_effect=[completed(PS_OUTPUT.encode()), completed(f"{PREFIX}-egress-proxy-dddddd\n".encode()), completed(raw)]) as docker:
            result = live.mock_requests(SESSION, "mock-azure-openai")
        script = docker.call_args.args[0][-1]
        self.assertIn("/dev/tcp/mock-azure-openai/8080", script)
        self.assertIn("GET /__admin/requests?limit=200", script)
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["requests"][0]["headers"], {"Content-Type": "application/json"})
        self.assertEqual(result["requests"][0]["stub"], "chat")
        self.assertEqual(live._dechunk("5\r\nhello\r\n0\r\n\r\n"), "hello")
        with patch.object(live, "_podman", return_value=completed(PS_OUTPUT.encode())), self.assertRaises(RunnerError):
            live.mock_requests(SESSION, "web")

    def test_snapshots_dump_emulator_state_into_the_report(self) -> None:
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(live, "_podman", side_effect=[completed(PS_OUTPUT.encode()), completed(b"-- dump\nCREATE TABLE t();\n")]) as docker:
            result = live.snapshot_service(SESSION, "emu-postgres", Path(directory), user="alice")
            self.assertEqual(docker.call_args.args[0][2:4], ["pg_dumpall", "-U"])
            self.assertEqual(result["file"], "snapshots/emu-postgres/all-databases.sql")
            self.assertEqual((Path(directory) / result["file"]).read_bytes(), b"-- dump\nCREATE TABLE t();\n")
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(live, "_podman", side_effect=[completed(PS_OUTPUT.encode()), completed(b"", 1, b"boom")]), self.assertRaises(RunnerError):
            live.snapshot_service(SESSION, "emu-postgres", Path(directory), user="alice")
        with tempfile.TemporaryDirectory() as directory, patch.object(live, "_podman", return_value=completed(PS_OUTPUT.encode())), self.assertRaises(RunnerError):
            live.snapshot_service(SESSION, "mock-azure-openai", Path(directory), user="alice")


if __name__ == "__main__":
    unittest.main()

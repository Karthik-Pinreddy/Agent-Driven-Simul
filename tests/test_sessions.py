import io
import json
import sqlite3
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from platform.cli import main
from platform.discovery import source_files
from platform.environment import PodmanEnvironment, ExecutionFailure, RunningStack
from platform.errors import RunnerError
from platform.profile import ProjectProfile
from platform.sessions import SessionStore, reap_sessions, start_session
from platform.storage import approval_digest, connect_database
from tests.test_profiles import manual_profile


class ManualSessionTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / "source"
        self.source.mkdir()
        (self.source / "app.py").write_text("print('example')\n", encoding="utf-8")
        self.profile = ProjectProfile.parse(manual_profile())
        self.approval = approval_digest(self.profile, source_files(self.source))
        self.store = SessionStore(self.root / "state.sqlite3")
        self.environment = MagicMock(spec=PodmanEnvironment)
        self.environment.__enter__.return_value = self.environment
        self.environment.prepare.return_value = {"web": ("image-id", "fingerprint")}
        self.stack = RunningStack("network", {"web": "application"}, {"application"})
        self.environment.stack.return_value.__enter__.return_value = self.stack
        self.environment.collect_diagnostics.return_value = {"application": {"Running": True}}
        self.environment.endpoints.return_value = [{"application": "web", "name": "web", "url": "http://127.0.0.1:49152"}]
        self.environment.resolved_images = {"python:3.12-slim": "image-id"}
        self.environment.cleanup_errors = []
        self.environment.containers = {"application"}
        self.environment.networks = {"network"}
        self.environment.images = {"prepared:local"}

        def cleanup(*args):
            self.environment.containers.clear()
            self.environment.networks.clear()
            self.environment.images.clear()
            return False

        self.environment.__exit__.side_effect = cleanup

    def run_session(self, *, on_event=None, **options) -> dict:
        def stop_ready(event: dict) -> None:
            if event["state"] == "ready":
                self.store.request_stop(event["session_id"])

        with patch("platform.sessions.PodmanEnvironment", return_value=self.environment):
            return start_session(source=self.source, profile=self.profile, approval=self.approval,
                                 reports=self.root / "reports", store=self.store, user="alice",
                                 on_event=on_event or stop_ready, **options)

    def test_human_handoff_persists_until_stop_and_never_executes_application_tests(self) -> None:
        events = []

        def test_and_stop(event: dict) -> None:
            events.append(event["state"])
            if event["state"] == "ready":
                self.environment.__exit__.assert_not_called()
                self.assertEqual(self.store.status(event["session_id"])[0]["state"], "ready")
                self.store.request_stop(event["session_id"])

        with patch("urllib.request.urlopen") as network:
            result = self.run_session(on_event=test_and_stop)
            network.assert_not_called()
        self.assertEqual(events, ["preparing", "starting", "ready", "stopping"])
        self.assertEqual(result["state"], "stopped")
        self.environment.execute.assert_not_called()
        self.assertNotIn("verdict", result)
        self.assertNotIn("startup_check_exit", result)
        self.assertEqual((self.source / "app.py").read_text(), "print('example')\n")
        self.assertEqual(json.loads((Path(result["record"]) / "result.json").read_text())["state"], "stopped")

    def test_expiry_runs_without_stop_request(self) -> None:
        started = time.monotonic()
        result = self.run_session(on_event=lambda event: None, ttl_seconds=1)
        self.assertEqual(result["state"], "expired")
        self.assertGreaterEqual(time.monotonic() - started, 1)

    def test_changed_source_is_rejected_before_starting_docker(self) -> None:
        (self.source / "app.py").write_text("changed")
        with patch("platform.sessions.PodmanEnvironment") as factory:
            result = start_session(source=self.source, profile=self.profile, approval=self.approval,
                                   reports=self.root / "reports", store=self.store)
        self.assertEqual(result["state"], "needs_review")
        factory.assert_not_called()

    def test_lifetime_limits_are_enforced(self) -> None:
        for ttl in (0, True, 86401):
            with self.subTest(ttl=ttl), self.assertRaises(RunnerError):
                self.run_session(ttl_seconds=ttl)
        self.assertEqual(self.store.status(), [])

    def test_setup_failure_still_cleans_up(self) -> None:
        self.environment.prepare.side_effect = ExecutionFailure("setup_failure", "Image setup failed.")
        result = self.run_session()
        self.assertEqual(result["state"], "setup_failure")
        self.environment.__exit__.assert_called_once()

    def test_remaining_resources_keep_cleanup_failure_visible(self) -> None:
        self.environment.__exit__.side_effect = None
        self.environment.__exit__.return_value = False
        result = self.run_session()
        self.assertEqual(result["state"], "cleanup_failure")
        self.assertEqual(result["session_state"], "stopped")

    def test_monitor_database_failure_is_explicit(self) -> None:
        with patch.object(self.store, "poll", side_effect=sqlite3.OperationalError("database unavailable")):
            result = self.run_session(on_event=lambda event: None)
        self.assertEqual(result["state"], "setup_failure")
        self.assertIn("supervision failed", result["detail"])

    def test_evidence_is_human_reported_owned_and_retained_after_stop(self) -> None:
        result = self.run_session()
        session_id = result["session_id"]
        item = self.store.add_evidence(session_id, "alice", {
            "title": "Login error", "steps": "Open login", "expected": "Signed in", "actual": "Error", "outcome": "failed"})
        self.assertEqual(self.store.evidence(session_id, "alice"), [item])
        with self.assertRaises(RunnerError):
            self.store.evidence(session_id, "bob")
        with self.assertRaises(RunnerError):
            self.store.add_evidence(session_id, "alice", {"title": "x", "outcome": "reproduced"})
        self.assertEqual(self.store.status(session_id)[0]["state"], "stopped")

    def test_recovery_refuses_live_then_reaps_stale_owned_resources(self) -> None:
        def recover_live(event: dict) -> None:
            if event["state"] == "ready":
                with self.assertRaises(RunnerError):
                    self.store.recover(event["session_id"])
                self.store.request_stop(event["session_id"])
        result = self.run_session(on_event=recover_live)
        with connect_database(self.store.path) as connection:
            connection.execute("UPDATE sessions SET state='ready',updated=0 WHERE id=?", (result["session_id"],))
        with patch("platform.storage.subprocess.run", return_value=SimpleNamespace(stdout="")) as docker:
            recovered = reap_sessions(self.store)
            self.assertEqual(recovered[0]["state"], "interrupted")
            self.assertEqual(docker.call_count, 3)
            for call in docker.call_args_list:
                self.assertEqual(call.args[0][0], "podman")
                self.assertIn(f"label=sandbox-job={result['session_id']}", call.args[0])

    def test_live_expired_session_is_stopped_not_force_removed(self) -> None:
        def reap_ready(event: dict) -> None:
            if event["state"] == "ready":
                saved = dict(event, expires_at=time.time() - 1)
                with connect_database(self.store.path) as connection:
                    connection.execute("UPDATE sessions SET result=? WHERE id=?", (json.dumps(saved), event["session_id"]))
                with patch("platform.sessions.cleanup_session_resources") as cleanup:
                    reap_sessions(self.store)
                    cleanup.assert_not_called()
                self.assertTrue(self.store.status(event["session_id"])[0]["stop_requested"])
        self.assertEqual(self.run_session(on_event=reap_ready)["state"], "stopped")

    def test_capacity_includes_cleanup_failed_sessions(self) -> None:
        self.store.memory_mb = self.profile.total_memory_mb
        self.environment.__exit__.side_effect = None
        self.environment.__exit__.return_value = False
        self.assertEqual(self.run_session()["state"], "cleanup_failure")
        with self.assertRaises(RunnerError):
            self.run_session()

    def test_cli_no_longer_accepts_startup_check_arguments(self) -> None:
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(["session-status", "--state-root", str(self.root), "--id", "missing"]), 1)
        self.assertIn("No session has that ID", output.getvalue())


if __name__ == "__main__":
    unittest.main()

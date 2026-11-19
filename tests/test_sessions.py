import io
import json
import os
import tempfile
import threading
import time
import unittest
import zipfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.error import URLError
from urllib.request import Request, urlopen

from platform import ROOT
from platform.environment import ExecutionFailure
from platform.errors import RunnerError
from platform.intake import SourceSnapshot
from platform.profile import ProjectProfile, load_profile
from platform.sessions import SessionStore, approval_digest, recover_session, supervise_session
from tests.test_profiles import reference_profile


def snapshot() -> SourceSnapshot:
    return SourceSnapshot("example", {"service.py": b"application", "ready.py": b"readiness"}, {"kind": "directory"})


class SessionTests(unittest.TestCase):
    def create(self, root: Path, **changes):
        store = SessionStore(root / "state")
        profile = ProjectProfile.parse(reference_profile() | changes)
        source = snapshot()
        result = store.create(source, profile, approval_digest(profile, source.files), root / "reports")
        return store, profile, result

    def test_source_approval_is_checked_before_docker_and_secrets_stay_private(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store, profile, result = self.create(root, environment={"SYNTHETIC_SECRET": "secret\nwith-newline"})
            report = Path(result["record"])
            self.assertNotIn("with-newline", (report / "request.json").read_text())
            self.assertIn("[redacted]", (report / "request.json").read_text())
            self.assertEqual(result["mode"], "manual")
            self.assertTrue((report / "report.html").is_file())
            with patch("platform.sessions.DockerEnvironment") as docker, self.assertRaises(ExecutionFailure):
                store.create(snapshot(), profile, "obsolete", root / "reports")
            docker.assert_not_called()

    def test_reservations_cover_active_and_failed_cleanup_sessions(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store = SessionStore(root / "state")
            profile = ProjectProfile.parse(reference_profile())
            source = snapshot()
            result = store.create(source, profile, approval_digest(profile, source.files), root / "reports", memory_mb=576, cpus=1.25)
            with self.assertRaises(RunnerError):
                store.create(source, profile, approval_digest(profile, source.files), root / "reports", memory_mb=576, cpus=1.25)
            with self.assertRaises(RunnerError):
                store.create(source, profile, approval_digest(profile, source.files), root / "reports", memory_mb=8192, cpus=8)
            self.assertTrue(store.claim(result["session_id"], "owner"))
            self.assertFalse(store.claim(result["session_id"], "other"))
            with self.assertRaises(RunnerError):
                store.publish(result["session_id"], "other", result)
            result["state"] = "cleanup_failure"
            store.publish(result["session_id"], "owner", result)
            with self.assertRaises(RunnerError):
                store.create(source, profile, approval_digest(profile, source.files), root / "reports", memory_mb=576, cpus=1.25)
            result["state"] = "stopped"
            store.publish(result["session_id"], "owner", result)
            self.assertTrue(store.create(source, profile, approval_digest(profile, source.files), root / "reports", memory_mb=576, cpus=1.25))

    def test_stale_status_never_claims_the_environment_is_ready(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store, profile, result = self.create(Path(temporary))
            with store.connect() as connection:
                connection.execute("UPDATE sessions SET state='ready',heartbeat=0 WHERE id=?", (result["session_id"],))
            self.assertEqual(store.status(result["session_id"])[0]["state"], "supervisor_unavailable")
            with self.assertRaises(RunnerError):
                store.request(result["session_id"], "capture")

    def test_manual_actions_are_bounded_and_do_not_accept_commands(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store, profile, result = self.create(Path(temporary))
            identifier = result["session_id"]
            store.claim(identifier, "owner")
            result["state"] = "ready"
            store.publish(identifier, "owner", result)
            action = store.request(identifier, "result", {"title": "Submit an order", "outcome": "failed", "notes": "Duplicate order observed"})
            self.assertEqual(store.next_action(identifier)["id"], action)
            self.assertIsNone(store.next_action(identifier))
            store.finish_action(action, "completed")
            self.assertEqual(store.actions(identifier)[0]["state"], "completed")
            for kind, payload in (("execute", {}), ("reset", {"command": "bad"}), ("result", {"title": "case", "outcome": "reproduced"})):
                with self.subTest(kind=kind, payload=payload), self.assertRaises(RunnerError):
                    store.request(identifier, kind, payload)
            store.stop(identifier)
            with self.assertRaises(RunnerError):
                store.request(identifier, "capture")

    def test_supervisor_handles_ready_manual_result_reset_and_stop(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            store, profile, result = self.create(root)
            identifier = result["session_id"]
            actions = iter([
                {"id": "case", "kind": "result", "payload": {"title": "Human case", "outcome": "failed", "notes": "Observed by tester"}},
                {"id": "reset", "kind": "reset", "payload": {}},
                {"id": "capture", "kind": "capture", "payload": {}},
            ])

            def next_action(session):
                action = next(actions, None)
                if action is None:
                    store.stop(session)
                return action

            def finish_action(action, state, detail=""):
                published = store.get(identifier)["result"]
                if action == "case":
                    self.assertEqual(len(published["manual_results"]), 1)
                if action == "reset":
                    self.assertEqual(published["generation"], 1)
                    self.assertEqual(published["state"], "ready")

            with patch("platform.sessions.DockerEnvironment") as factory, patch.object(store, "next_action", side_effect=next_action), patch.object(store, "finish_action", side_effect=finish_action):
                environment = factory.return_value
                environment.prepare.return_value = ("image", "hash")
                environment.start_runtime.return_value = {"containers": {"application": "container"}, "endpoints": [{"name": "web", "url": "http://127.0.0.1:12345"}]}
                environment.resolved_images = {}
                environment.containers = environment.networks = environment.images = set()
                environment.cleanup_errors = []
                environment.diagnostic_errors = []
                environment.remaining_lifetime.return_value = 120
                final = supervise_session(store, identifier)
                self.assertEqual(final["state"], "stopped", final)
                self.assertEqual(final["generation"], 1)
                self.assertEqual(final["manual_results"][0]["outcome"], "failed")
                self.assertEqual(final["manual_results"][0]["generation"], 0)
                self.assertEqual(environment.start_runtime.call_count, 2)
                environment.stop_runtime.assert_called_once()
                environment.cleanup.assert_called_once()
                self.assertFalse(hasattr(profile, "check"))
            report = Path(result["record"])
            self.assertTrue((report / "manual-results.jsonl").is_file())
            self.assertFalse((report / "baseline.log").exists())

    def test_tampered_snapshot_is_rejected_before_startup(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store, profile, result = self.create(Path(temporary))
            (store.session_path(result["session_id"]) / "source" / "service.py").write_text("changed", encoding="utf-8")
            with patch("platform.sessions.DockerEnvironment") as environment:
                final = supervise_session(store, result["session_id"])
            self.assertEqual(final["state"], "needs_review")
            environment.assert_not_called()

    def test_expiry_and_report_write_failure_still_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store, profile, result = self.create(Path(temporary))
            identifier = result["session_id"]
            with store.connect() as connection:
                connection.execute("UPDATE sessions SET expires=0 WHERE id=?", (identifier,))
            with patch("platform.sessions.DockerEnvironment") as factory, patch("platform.sessions.write_session_report", side_effect=OSError("disk unavailable")):
                environment = factory.return_value
                environment.prepare.side_effect = ExecutionFailure("expired", "Lifetime elapsed")
                environment.containers = environment.networks = environment.images = set()
                environment.cleanup_errors = []
                final = supervise_session(store, identifier)
                self.assertEqual(final["state"], "expired")
                environment.cleanup.assert_called_once()
                self.assertIn("report_error", store.get(identifier)["result"])

    def test_recovery_refuses_live_workers_and_only_targets_owned_resources(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store, profile, result = self.create(Path(temporary))
            identifier = result["session_id"]
            with self.assertRaises(RunnerError):
                recover_session(store, identifier)
            with store.connect() as connection:
                connection.execute("UPDATE sessions SET heartbeat=0 WHERE id=?", (identifier,))
            with patch("platform.sessions.DockerEnvironment") as factory:
                environment = factory.return_value
                environment.run.return_value.log = ""
                environment.containers = environment.networks = environment.images = set()
                environment.cleanup_errors = []
                recovered = recover_session(store, identifier)
                self.assertEqual(recovered["state"], "interrupted")
                self.assertEqual(environment.run.call_count, 3)
                for call in environment.run.call_args_list:
                    self.assertIn(f"label=simulator-session={identifier}", call.args[0])


@unittest.skipUnless(os.environ.get("RUN_DOCKER_TESTS") == "1", "Real Docker session checks are opt-in")
class ManualSessionIntegrationTests(unittest.TestCase):
    def command(self, *arguments):
        from platform.cli import main
        output = io.StringIO()
        with redirect_stdout(output):
            status = main(list(arguments))
        result = json.loads(output.getvalue())
        self.assertEqual(status, 0, result)
        return result

    def test_zip_session_handoff_manual_evidence_reset_and_stop(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            state = root / "state"
            profile = root / "profile.json"
            data = load_profile(ROOT / "verification" / "profile.json").data
            data["limits"]["session_seconds"] = 180
            profile.write_text(json.dumps(data), encoding="utf-8")
            archive = root / "source.zip"
            with zipfile.ZipFile(archive, "w") as zipped:
                zipped.writestr("project/service.py", (ROOT / "verification" / "service.py").read_bytes())
            review = self.command("validate-profile", "--source", str(archive), "--profile", str(profile))
            session = self.command("create-session", "--source", str(archive), "--profile", str(profile), "--approval", review["approval"],
                                   "--state-dir", str(state), "--reports", str(root / "reports"), "--wait-seconds", "60")
            identifier = session["session_id"]
            try:
                self.assertEqual(session["state"], "ready", session)
                address = session["endpoints"][0]["url"]
                with urlopen(address + "/health", timeout=5) as response:
                    self.assertEqual(json.load(response)["status"], "ready")
                with urlopen(Request(address + "/observations", data=b'{"note":"temporary manual data"}', headers={"Content-Type": "application/json"}), timeout=5) as response:
                    self.assertEqual(response.status, 201)
                with urlopen(address + "/observations", timeout=5) as response:
                    self.assertEqual(json.load(response)["observations"], ["temporary manual data"])
                evidence = root / "observation.txt"
                evidence.write_text("Tester-entered evidence", encoding="utf-8")
                recorded = self.command("record-result", "--id", identifier, "--state-dir", str(state), "--title", "Manual observation",
                                        "--outcome", "failed", "--notes", "Recorded by a human", "--tester", "Example tester", "--attach", str(evidence))
                self.assertEqual(recorded["manual_results"][0]["outcome"], "failed")
                reset = self.command("reset-session", "--id", identifier, "--state-dir", str(state), "--wait-seconds", "60")
                self.assertEqual(reset["generation"], 1)
                with urlopen(reset["endpoints"][0]["url"] + "/observations", timeout=5) as response:
                    self.assertEqual(json.load(response)["observations"], [])
                self.assertEqual(len(reset["manual_results"]), 1)
                stopped = self.command("stop-session", "--id", identifier, "--state-dir", str(state), "--wait-seconds", "60")
                self.assertEqual(stopped["state"], "stopped")
                record = Path(stopped["record"])
                self.assertTrue(list(record.glob("attachment-*.txt")))
                cleanup = json.loads((record / "cleanup.json").read_text())
                self.assertEqual(cleanup["containers_remaining"], [])
                self.assertEqual(cleanup["networks_remaining"], [])
                self.assertEqual(cleanup["images_remaining"], [])
                self.assertFalse((record / "baseline.log").exists())
                with self.assertRaises((URLError, OSError)):
                    urlopen(reset["endpoints"][0]["url"], timeout=3)
            finally:
                store = SessionStore(state)
                if store.get(identifier)["state"] in {"starting", "ready", "unhealthy", "resetting", "stopping"}:
                    self.command("stop-session", "--id", identifier, "--state-dir", str(state), "--wait-seconds", "60")

    def test_idle_session_expires_without_a_tester_stop(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            profile = root / "profile.json"
            data = load_profile(ROOT / "verification" / "profile.json").data
            data["limits"]["session_seconds"] = 90
            profile.write_text(json.dumps(data), encoding="utf-8")
            review = self.command("validate-profile", "--source", str(ROOT / "verification"), "--profile", str(profile))
            state = root / "state"
            session = self.command("create-session", "--source", str(ROOT / "verification"), "--profile", str(profile), "--approval", review["approval"],
                                   "--state-dir", str(state), "--reports", str(root / "reports"), "--wait-seconds", "60")
            store = SessionStore(state)
            identifier = session["session_id"]
            try:
                self.assertEqual(session["state"], "ready", session)
                waiter = threading.Event()
                deadline = time.monotonic() + 120
                while store.get(identifier)["state"] in {"ready", "unhealthy", "stopping"} and time.monotonic() < deadline:
                    waiter.wait(0.2)
                final = store.get(identifier)["result"]
                self.assertEqual(final["state"], "expired", final)
                cleanup = json.loads((Path(final["record"]) / "cleanup.json").read_text())
                self.assertEqual(cleanup["containers_remaining"], [])
                self.assertEqual(final["manual_results"], [])
            finally:
                if store.get(identifier)["state"] in {"starting", "ready", "unhealthy", "resetting", "stopping"}:
                    self.command("stop-session", "--id", identifier, "--state-dir", str(state), "--wait-seconds", "60")


if __name__ == "__main__":
    unittest.main()
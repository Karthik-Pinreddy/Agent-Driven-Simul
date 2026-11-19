import json
import os
import queue
import subprocess
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from urllib.request import ProxyHandler, Request, build_opener

from platform import ROOT
from platform.discovery import source_digest, source_files
from platform.storage import approval_digest
from platform.profile import ProjectProfile, load_profile
from platform.sessions import ACTIVE_STATES, SessionStore, start_session


@unittest.skipUnless(os.environ.get("RUN_DOCKER_TESTS") == "1", "Set RUN_DOCKER_TESTS=1 to run real Docker integration tests")
class ManualDockerTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = ROOT / "examples" / "manual_web"
        self.profile = load_profile(self.source / "profile.json")
        self.store = SessionStore(self.root / "sessions.sqlite3")
        self.opener = build_opener(ProxyHandler({}))

    @contextmanager
    def session(self, *, ttl: int = 60):
        events = queue.Queue()
        identifier = None
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(
                start_session, source=self.source, profile=self.profile,
                approval=approval_digest(self.profile, source_files(self.source)),
                reports=self.root / "reports", store=self.store, ttl_seconds=ttl,
                on_event=events.put,
            )
            try:
                limit = time.monotonic() + 360
                while True:
                    try:
                        event = events.get(timeout=1)
                    except queue.Empty:
                        if future.done():
                            self.fail(f"Session ended before readiness: {future.result()}")
                        if time.monotonic() >= limit:
                            self.fail("Session did not become ready within the integration test budget.")
                        continue
                    identifier = event["session_id"]
                    if event["state"] == "ready":
                        yield event, future
                        break
            finally:
                if identifier and self.store.status(identifier)[0]["state"] in ACTIVE_STATES:
                    self.store.request_stop(identifier)
                result = future.result(timeout=180)
                self.assertIn(result["state"], ("stopped", "expired"), result)
                cleanup = json.loads((Path(result["record"]) / "cleanup.json").read_text())
                for resource in ("containers_remaining", "networks_remaining", "images_remaining"):
                    self.assertEqual(cleanup[resource], [], cleanup)
                for listing in (["ps", "-aq"], ["network", "ls", "-q"], ["image", "ls", "-q"]):
                    remaining = subprocess.run(
                        ["docker", *listing, "--filter", f"label=sandbox-job={result['session_id']}"],
                        capture_output=True, text=True, timeout=30, check=True,
                    )
                    self.assertEqual(remaining.stdout.strip(), "")

    def request(self, url: str, data: dict | None = None) -> dict:
        request = Request(url, data=None if data is None else json.dumps(data).encode(),
                          headers={} if data is None else {"Content-Type": "application/json"})
        with self.opener.open(request, timeout=10) as response:
            return json.loads(response.read())

    def test_two_manual_sessions_have_usable_distinct_endpoints_and_isolated_data(self) -> None:
        before = source_digest(source_files(self.source))
        with self.session() as (first, _), self.session() as (second, _):
            first_url = first["endpoints"][0]["url"]
            second_url = second["endpoints"][0]["url"]
            self.assertNotEqual(first_url, second_url)
            self.assertEqual(self.request(first_url + "/api/notes", {"text": "session one"})["id"], 1)
            self.assertEqual(self.request(second_url + "/api/notes"), {"notes": []})
            self.assertEqual(self.request(first_url + "/api/notes")["notes"][0]["text"], "session one")
            self.assertEqual(self.store.status(first["session_id"])[0]["state"], "ready")
            self.assertEqual(self.request(first_url + "/api/reset", {}), {"notes": []})
            with self.opener.open(first_url, timeout=10) as page:
                self.assertIn(b"Manual sandbox example", page.read())
        self.assertEqual(source_digest(source_files(self.source)), before)

    def test_manual_session_expires_without_executing_application_tests(self) -> None:
        with self.session(ttl=1) as (ready, future):
            self.assertNotIn("startup_check_exit", ready)
            self.assertEqual(future.result(timeout=60)["state"], "expired")

    def test_proxied_preparation_typed_readiness_and_boolean_settings(self) -> None:
        data = json.loads(json.dumps(self.profile.data))
        application = data["applications"][0]
        port = self.profile.applications[0].ports[0].container_port
        application["runtime_environment"] = {"FEATURE_FLAG": "false", "ZERO_SETTING": "0", "API_KEY": "synthetic-runtime-only"}
        application["install_network"] = True
        application["install"] = [{"argv": ["python", "-c",
            "import os\nfrom urllib.request import build_opener, ProxyHandler\nfrom urllib.error import HTTPError\n"
            "assert 'API_KEY' not in os.environ\nproxy = os.environ['HTTPS_PROXY']\n"
            "opener = build_opener(ProxyHandler({'http':proxy,'https':proxy}))\n"
            "assert opener.open('https://example.com/', timeout=20).status == 200\n"
            "try:\n    opener.open('http://169.254.169.254/', timeout=10)\n"
            "except HTTPError as error:\n    assert error.code == 403\n"
            "else:\n    raise AssertionError('Metadata destination was not blocked')"], "timeout": 60}]
        application["readiness"] = [{"probe": "process", "timeout": 30}, {"probe": "tcp", "port": port, "timeout": 30}]
        data["runtime_network"] = {"mode": "internet"}
        self.profile = ProjectProfile.parse(data)
        with self.session(ttl=60) as (ready, _):
            self.assertEqual(ready["state"], "ready")
            self.assertEqual(self.request(ready["endpoints"][0]["url"] + "/health")["status"], "ok")


if __name__ == "__main__":
    unittest.main()

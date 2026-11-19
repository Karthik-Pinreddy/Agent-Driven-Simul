import json
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from examples.manual_web.app import create_server


class ManualExampleTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.database = Path(temporary.name) / "notes.sqlite3"
        self.server = create_server(("127.0.0.1", 0), self.database)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.opener = build_opener(ProxyHandler({}))

    def close_server(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def request(self, path: str, data: object = None) -> tuple[int, dict]:
        request = Request(self.url + path, data=None if data is None else json.dumps(data).encode(),
                          headers={} if data is None else {"Content-Type": "application/json"})
        with self.opener.open(request, timeout=5) as response:
            return response.status, json.loads(response.read())

    def test_browser_page_and_health_endpoint(self) -> None:
        with self.opener.open(self.url, timeout=5) as response:
            page = response.read().decode()
            self.assertEqual(response.status, 200)
            self.assertIn('id="note-form"', page)
            self.assertIn('id="reset"', page)
        self.assertEqual(self.request("/health"), (200, {"status": "ok"}))

    def test_notes_persist_in_sqlite_and_reset_returns_a_fresh_state(self) -> None:
        self.assertEqual(self.request("/api/notes"), (200, {"notes": []}))
        self.assertEqual(self.request("/api/notes", {"text": "first note"}), (201, {"id": 1, "text": "first note"}))
        self.assertEqual(self.request("/api/notes"), (200, {"notes": [{"id": 1, "text": "first note"}]}))
        self.assertTrue(self.database.is_file())
        self.assertEqual(self.request("/api/reset", {}), (200, {"notes": []}))
        self.assertEqual(self.request("/api/notes", {"text": "new test"}), (201, {"id": 1, "text": "new test"}))

    def test_invalid_requests_return_explicit_errors(self) -> None:
        for path, data in (("/api/notes", {"text": ""}), ("/api/notes", {"text": "x" * 201}),
                           ("/api/notes", []), ("/api/reset", {"unexpected": True})):
            with self.subTest(path=path, data=data), self.assertRaises(HTTPError) as failure:
                self.request(path, data)
            self.assertEqual(failure.exception.code, 400)
            self.assertIn("error", json.loads(failure.exception.read()))
            failure.exception.close()
        with self.assertRaises(HTTPError) as missing:
            self.request("/missing")
        self.assertEqual(missing.exception.code, 404)
        missing.exception.close()


if __name__ == "__main__":
    unittest.main()

import http.client
import io
import json
import socket
import socketserver
import tempfile
import threading
import time
import unittest
import uuid
import zipfile
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

from examples.manual_web.app import create_server
from platform import ROOT
from platform.auth import AuthStore
from platform.controller import Controller
from platform.errors import RunnerError
from platform.environment import PodmanEnvironment, RunningStack
from platform.storage import connect_database
from platform.web import WebConfig, create_servers
from tests.test_sources import zip_bytes
from wsproto import ConnectionType, WSConnection
from wsproto.events import AcceptConnection, BytesMessage, CloseConnection, Ping, Pong, Request, TextMessage


@contextmanager
def websocket_backend():
    received = []

    class Echo(socketserver.BaseRequestHandler):
        def handle(self):
            protocol = WSConnection(ConnectionType.SERVER)
            self.request.settimeout(3)
            try:
                while data := self.request.recv(65536):
                    protocol.receive_data(data)
                    for event in protocol.events():
                        if isinstance(event, Request):
                            received.append(event)
                            self.request.sendall(protocol.send(AcceptConnection(subprotocol=event.subprotocols[0] if event.subprotocols else None)))
                        elif isinstance(event, (TextMessage, BytesMessage)):
                            self.request.sendall(protocol.send(type(event)(data=event.data, message_finished=event.message_finished)))
                        elif isinstance(event, Ping):
                            self.request.sendall(protocol.send(event.response()))
                        elif isinstance(event, CloseConnection):
                            self.request.sendall(protocol.send(event.response()))
                            return
            except OSError:
                return

    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Echo) as server:
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.server_address[1], received
        finally:
            server.shutdown()
            thread.join(timeout=5)


def websocket_event(connection, protocol, event_type):
    while True:
        for event in protocol.events():
            if isinstance(event, event_type):
                return event
        data = connection.recv(65536)
        if not data:
            raise AssertionError("WebSocket ended before the expected event.")
        protocol.receive_data(data)


class AuthTests(unittest.TestCase):
    def test_tokens_are_hashed_scoped_expiring_and_revocable(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "state.sqlite3"
            auth = AuthStore(database)
            token = auth.create_user("alice")
            self.assertEqual(auth.authenticate(token), "alice")
            self.assertNotIn(token.encode(), database.read_bytes())
            grant = auth.grant("alice", "portal", time.time() + 60)
            self.assertEqual(auth.resolve(grant, "portal"), "alice")
            self.assertIsNone(auth.resolve(grant, "app:other"))
            expired = auth.grant("alice", "portal", 0)
            self.assertIsNone(auth.resolve(expired, "portal"))
            ticket = auth.ticket("alice", "app:session:0")
            self.assertEqual(auth.consume_ticket(ticket, "app:session:0"), "alice")
            self.assertIsNone(auth.consume_ticket(ticket, "app:session:0"))
            replacement = auth.create_user("alice", rotate=True)
            self.assertIsNone(auth.authenticate(token))
            self.assertIsNone(auth.resolve(grant, "portal"))
            self.assertEqual(auth.authenticate(replacement), "alice")
            auth.revoke_user("alice")
            self.assertIsNone(auth.authenticate(replacement))


class PortalTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.controller = Controller(self.root)
        self.addCleanup(self.controller.close)
        self.token = self.controller.auth.create_user("alice")
        self.other_token = self.controller.auth.create_user("bob")
        self.config = WebConfig()
        self.portal, self.gateway = create_servers(self.controller, self.config, portal_port=0, gateway_port=0)
        self.threads = []
        for server in (self.portal, self.gateway):
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.threads.append(thread)
        self.addCleanup(self.close_servers)
        source = ROOT / "examples" / "manual_web"
        self.example = {path.name: path.read_bytes() for path in source.iterdir() if path.is_file()}

    def close_servers(self) -> None:
        for server in (self.portal, self.gateway):
            server.shutdown()
            server.server_close()
        for thread in self.threads:
            thread.join(timeout=5)

    def call(self, method, path, data=None, *, token=None, cookie=None, headers=None, raw=None, gateway_host=None):
        body = raw if raw is not None else (json.dumps(data).encode() if data is not None else None)
        request_headers = {"Host": gateway_host or "localhost:8088"}
        if data is not None:
            request_headers["Content-Type"] = "application/json"
        if token:
            request_headers["Authorization" if not gateway_host else "X-Sandbox-Token"] = ("Bearer " + token) if not gateway_host else token
        if cookie:
            request_headers["Cookie"] = cookie
        request_headers.update(headers or {})
        server = self.gateway if gateway_host else self.portal
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
        try:
            connection.request(method, path, body=body, headers=request_headers)
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    def import_example(self) -> dict:
        status, _, body = self.call("POST", "/api/sources/zip", raw=zip_bytes(self.example),
                                   token=self.token, headers={"X-Filename": "example.zip"})
        self.assertEqual(status, 201, body)
        return json.loads(body)

    def make_session(self, *, user="alice", endpoint="http://127.0.0.1:49152", state="ready") -> dict:
        session_id = uuid.uuid4().hex
        record = self.root / "reports" / session_id
        record.mkdir(parents=True)
        result = {"session_id": session_id, "user": user, "name": "example", "state": state,
                  "record": str(record), "memory_mb": 256, "cpus": 0.5,
                  "expires_at": time.time() + 300, "endpoints": [{"application": "web", "name": "web", "url": endpoint}],
                  "detail": "Ready for manual testing", "limitations": [], "services": []}
        self.controller.sessions.create("test-supervisor", result)
        return result

    def test_portal_assets_and_authentication(self) -> None:
        for path, content_type in (("/", "text/html"), ("/portal.js", "text/javascript"), ("/portal.css", "text/css")):
            status, headers, body = self.call("GET", path)
            self.assertEqual(status, 200)
            self.assertIn(content_type, headers["Content-Type"])
            self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
            self.assertTrue(body)
        self.assertEqual(self.call("GET", "/api/sessions")[0], 401)
        self.assertEqual(self.call("GET", "/api/me", token=self.token)[0], 200)
        self.assertEqual(self.call("GET", "/api/me", token=self.token, headers={"Host": "attacker.example"})[0], 400)

    def test_idle_browser_preconnection_timeout_can_be_logged_before_request_parsing(self) -> None:
        handler_type = self.gateway.RequestHandlerClass
        handler = handler_type.__new__(handler_type)
        handler.client_address = ("127.0.0.1", 12345)
        with self.assertLogs(level="WARNING") as logs:
            handler.log_message("Request timed out: %r", TimeoutError())
        self.assertIn("Incomplete or timed-out", logs.output[0])

    def test_cookie_login_csrf_and_logout(self) -> None:
        self.assertEqual(self.call("POST", "/api/login", {"token": self.token})[0], 403)
        status, headers, _ = self.call("POST", "/api/login", {"token": self.token},
                                     headers={"Origin": self.config.portal_url})
        self.assertEqual(status, 200)
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        self.assertNotIn("Domain=", headers["Set-Cookie"])
        cookie = headers["Set-Cookie"].split(";", 1)[0]
        self.assertEqual(self.call("GET", "/api/me", cookie=cookie)[0], 200)
        self.assertEqual(self.call("POST", "/api/logout", {}, cookie=cookie, headers={"Origin": "http://evil.localhost"})[0], 403)
        self.assertEqual(self.call("POST", "/api/logout", {}, cookie=cookie, headers={"Origin": self.config.portal_url})[0], 200)
        self.assertEqual(self.call("GET", "/api/me", cookie=cookie)[0], 401)

    def test_zip_review_binding_and_legacy_profile_rejection(self) -> None:
        source = self.import_example()
        status, _, body = self.call("POST", "/api/review", {"source_id": source["source_id"], "profile": source["profile"]}, token=self.token)
        self.assertEqual(status, 200, body)
        reviewed = json.loads(body)
        self.assertIn("approval", reviewed)
        saved = json.loads(self.call("GET", f"/api/sources/{source['source_id']}", token=self.token)[2])
        self.assertEqual(saved["profile"], source["profile"])
        self.assertEqual(json.loads(self.call("GET", "/api/sources", token=self.other_token)[2]), [])
        self.assertEqual(self.call("POST", "/api/review", {"source_id": source["source_id"], "profile": source["profile"]}, token=self.other_token)[0], 400)
        legacy = dict(source["profile"], check={"argv": ["python", "check.py"]})
        self.assertEqual(self.call("POST", "/api/review", {"source_id": source["source_id"], "profile": legacy}, token=self.token)[0], 400)
        bad_start = {"source_id": source["source_id"], "profile": source["profile"], "approval": "old", "ttl_seconds": 60}
        with patch("platform.controller.start_session") as start:
            self.assertEqual(self.call("POST", "/api/sessions", bad_start, token=self.token)[0], 400)
            start.assert_not_called()

    def test_retired_recipe_endpoint_is_unavailable(self) -> None:
        source = self.import_example()
        data = {"source_id": source["source_id"], "options": {"runtime": "streamlit", "entrypoint": "app.py", "blob": True, "mock_ai": True}}
        self.assertEqual(self.call("POST", "/api/recipe", data, token=self.other_token)[0], 404)
        with patch("platform.controller.start_session") as start:
            status, _, body = self.call("POST", "/api/recipe", data, token=self.token)
            self.assertEqual(status, 404, body)
            self.assertNotIn("profile", json.loads(body))
            start.assert_not_called()

    def test_root_cause_tools_are_owner_only_live_only_and_redacted(self) -> None:
        session = self.make_session()
        prefix = f"/api/sessions/{session['session_id']}"
        self.controller.live_secrets[session["session_id"]] = ["synthetic-live-secret"]
        containers = [{"name": "sandbox-runner-x-web-aaaaaa", "alias": "web", "image": "python:3.12-slim", "status": "Up", "kind": "application"}]
        with patch("platform.live.session_containers", return_value=containers), patch("platform.live.available_inspectors", return_value=[]):
            self.assertEqual(self.call("GET", prefix + "/containers", token=self.other_token)[0], 400)
            status, _, body = self.call("GET", prefix + "/containers", token=self.token)
            self.assertEqual(status, 200, body)
            self.assertEqual(json.loads(body)["containers"][0]["alias"], "web")
        with patch("platform.live.container_logs", return_value={"container": "web", "text": "key=synthetic-live-secret\n", "truncated": False, "next_since": "", "retrieved_at": 1}):
            status, _, body = self.call("POST", prefix + "/live-logs", {"container": "web"}, token=self.token)
            self.assertEqual(status, 200, body)
            self.assertNotIn(b"synthetic-live-secret", body)
            self.assertIn(b"[redacted]", body)
        with patch("platform.live.exec_command", return_value={"container": "web", "argv": ["ls"], "exit_code": 0, "output": "app.py\n", "seconds": 0.1}) as run:
            status, _, body = self.call("POST", prefix + "/exec", {"container": "web", "argv": ["ls"]}, token=self.token)
            self.assertEqual(status, 200, body)
            self.assertEqual(run.call_args.kwargs["user"], "alice")
            self.assertEqual(self.call("POST", prefix + "/exec", {"container": "web", "argv": ["ls"], "extra": 1}, token=self.token)[0], 400)
        trail = (self.root / "reports" / session["session_id"] / "rca-actions.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(json.loads(trail[0])["kind"], "exec")
        stopped = self.make_session(state="stopped")
        with patch("platform.live.session_containers", return_value=containers):
            self.assertEqual(self.call("GET", f"/api/sessions/{stopped['session_id']}/containers", token=self.token)[0], 400)

    def test_human_evidence_attachment_and_download_survive_stop(self) -> None:
        session = self.make_session(state="stopped")
        prefix = f"/api/sessions/{session['session_id']}"
        status, _, body = self.call("POST", prefix + "/attachment", raw=b"example screenshot bytes",
                                   token=self.token, headers={"X-Filename": "../../screenshot.txt"})
        self.assertEqual(status, 201, body)
        attachment = json.loads(body)["attachment"]
        self.assertNotIn("/", attachment)
        data = {"title": "Login issue", "steps": "Open login", "expected": "Signed in", "actual": "Failure",
                "outcome": "failed", "attachment": attachment}
        self.assertEqual(self.call("POST", prefix + "/evidence", data, token=self.token)[0], 201)
        status, _, body = self.call("GET", prefix + "/evidence", token=self.token)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)[0]["outcome"], "failed")
        self.assertEqual(self.call("GET", prefix + "/report", token=self.other_token)[0], 400)
        status, headers, body = self.call("GET", prefix + "/report", token=self.token)
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "application/zip")
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            self.assertIn("human-evidence.json", archive.namelist())
            self.assertIn("evidence/" + attachment, archive.namelist())

    def test_other_user_cannot_list_stop_or_open_a_session(self) -> None:
        session = self.make_session()
        prefix = f"/api/sessions/{session['session_id']}"
        self.assertEqual(json.loads(self.call("GET", "/api/sessions", token=self.other_token)[2]), [])
        for action in ("stop", "open", "recover"):
            self.assertEqual(self.call("POST", prefix + "/" + action, {"endpoint": 0}, token=self.other_token)[0], 400)

    def test_complete_portal_manual_flow_with_real_http_and_mocked_docker(self) -> None:
        source = self.import_example()
        reviewed = json.loads(self.call("POST", "/api/review", {
            "source_id": source["source_id"], "profile": source["profile"]}, token=self.token)[2])
        with create_server(("127.0.0.1", 0), self.root / "flow.sqlite3") as app:
            thread = threading.Thread(target=app.serve_forever, daemon=True)
            thread.start()
            environment = MagicMock(spec=PodmanEnvironment)
            environment.__enter__.return_value = environment
            environment.prepare.return_value = {"web": ("image", "fingerprint")}
            environment.stack.return_value.__enter__.return_value = RunningStack("network", {"web": "web"}, {"web"})
            environment.endpoints.return_value = [{"application": "web", "name": "web", "url": f"http://127.0.0.1:{app.server_port}"}]
            environment.resolved_images = {"python:3.12-slim": "image"}
            environment.images = environment.containers = environment.networks = set()
            environment.cleanup_errors = []
            try:
                with patch("platform.sessions.PodmanEnvironment", return_value=environment):
                    status, _, body = self.call("POST", "/api/sessions", {
                        "source_id": source["source_id"], "profile": source["profile"],
                        "approval": reviewed["approval"], "ttl_seconds": 30,
                    }, token=self.token)
                    self.assertEqual(status, 202, body)
                    session_id = json.loads(body)["session_id"]
                    deadline = time.monotonic() + 10
                    while self.controller.sessions.status(session_id)[0]["state"] != "ready":
                        self.assertLess(time.monotonic(), deadline, "Session did not reach manual readiness.")
                        time.sleep(0.05)
                    host = f"{session_id}-0.sandbox.localhost:8089"
                    status, _, body = self.call("POST", "/api/notes", {"text": "human testing"},
                                               token=self.token, gateway_host=host)
                    self.assertEqual(status, 201, body)
                    self.assertEqual(json.loads(body)["text"], "human testing")
                    prefix = f"/api/sessions/{session_id}"
                    self.assertEqual(self.call("POST", prefix + "/evidence",
                                              {"title": "Notes save", "outcome": "passed"}, token=self.token)[0], 201)
                    environment.execute.assert_not_called()
                    environment.__exit__.assert_not_called()
                    self.assertEqual(self.call("POST", prefix + "/stop", {}, token=self.token)[0], 200)
                    result = self.controller.futures[session_id].result(timeout=10)
                    self.assertEqual(result["state"], "stopped")
                    environment.__exit__.assert_called_once()
                    self.assertEqual(self.call("GET", "/api/notes", token=self.token, gateway_host=host)[0], 409)
                    self.assertEqual(self.call("GET", prefix + "/report", token=self.token)[0], 200)
            finally:
                app.shutdown()
                thread.join(timeout=5)

    def test_application_gateway_is_authenticated_and_does_not_forward_platform_tokens(self) -> None:
        with create_server(("127.0.0.1", 0), self.root / "example.sqlite3") as app:
            thread = threading.Thread(target=app.serve_forever, daemon=True)
            thread.start()
            try:
                session = self.make_session(endpoint=f"http://127.0.0.1:{app.server_port}")
                host = f"{session['session_id']}-0.sandbox.localhost:8089"
                self.assertEqual(self.call("GET", "/health", gateway_host=host)[0], 401)
                self.assertEqual(self.call("GET", "/health", token=self.other_token, gateway_host=host)[0], 400)
                status, _, body = self.call("GET", "/health", token=self.token, gateway_host=host)
                self.assertEqual(status, 200, body)
                self.assertEqual(json.loads(body), {"status": "ok"})
                status, _, body = self.call("POST", f"/api/sessions/{session['session_id']}/open", {"endpoint": 0}, token=self.token)
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(body)["url"], f"http://127.0.0.1:{app.server_port}")
                result = dict(session, expires_at=time.time() - 1)
                with connect_database(self.controller.database) as connection:
                    connection.execute("UPDATE sessions SET result=? WHERE id=?", (json.dumps(result), session["session_id"]))
                self.assertEqual(self.call("GET", "/health", token=self.token, gateway_host=host)[0], 409)
            finally:
                app.shutdown()
                thread.join(timeout=5)

    def test_websocket_upgrade_rejects_cross_origin_before_connecting(self) -> None:
        session = self.make_session()
        host = f"{session['session_id']}-0.sandbox.localhost:8089"
        for origin in (None, "http://other.sandbox.localhost:8089", self.config.portal_url):
            with self.subTest(origin=origin):
                headers = {"Upgrade": "websocket", "Connection": "Upgrade"}
                if origin is not None:
                    headers["Origin"] = origin
                status, _, _ = self.call("GET", "/socket", token=self.token,
                                         headers=headers, gateway_host=host)
                self.assertEqual(status, 403)

    def test_websocket_relays_text_binary_and_ping_without_platform_credentials(self) -> None:
        with websocket_backend() as (port, received):
            session = self.make_session(endpoint=f"http://127.0.0.1:{port}")
            host = f"{session['session_id']}-0.sandbox.localhost:8089"
            with socket.create_connection(("127.0.0.1", self.gateway.server_port), timeout=3) as connection:
                protocol = WSConnection(ConnectionType.CLIENT)
                connection.sendall(protocol.send(Request(host=host, target="/socket?name=test", subprotocols=["example"], extra_headers=[
                    (b"origin", ("http://" + host).encode()), (b"x-sandbox-token", self.token.encode()),
                    (b"cookie", b"sandbox_portal=private; sandbox_access=private; app_session=allowed")])) )
                self.assertEqual(websocket_event(connection, protocol, AcceptConnection).subprotocol, "example")
                for event in (TextMessage(data="hello"), BytesMessage(data=b"\x00\x01")):
                    connection.sendall(protocol.send(event))
                    self.assertEqual(websocket_event(connection, protocol, type(event)).data, event.data)
                connection.sendall(protocol.send(Ping(payload=b"alive")))
                self.assertEqual(websocket_event(connection, protocol, Pong).payload, b"alive")
                forwarded = dict(received[0].extra_headers)
                self.assertNotIn(b"x-sandbox-token", forwarded)
                self.assertEqual(forwarded[b"cookie"], b"app_session=allowed")
                self.assertEqual(received[0].target, "/socket?name=test")

    def test_websocket_closes_after_stop_expiry_or_revocation(self) -> None:
        with websocket_backend() as (port, _):
            for reason in ("stop", "expiry", "revocation"):
                with self.subTest(reason=reason):
                    session = self.make_session(endpoint=f"http://127.0.0.1:{port}")
                    host = f"{session['session_id']}-0.sandbox.localhost:8089"
                    with socket.create_connection(("127.0.0.1", self.gateway.server_port), timeout=3) as connection:
                        protocol = WSConnection(ConnectionType.CLIENT)
                        connection.sendall(protocol.send(Request(host=host, target="/socket", extra_headers=[
                            (b"origin", ("http://" + host).encode()), (b"x-sandbox-token", self.token.encode())])))
                        websocket_event(connection, protocol, AcceptConnection)
                        if reason == "stop":
                            self.controller.sessions.request_stop(session["session_id"])
                        elif reason == "expiry":
                            session["expires_at"] = time.time() - 1
                            with connect_database(self.controller.database) as database:
                                database.execute("UPDATE sessions SET result=? WHERE id=?", (json.dumps(session), session["session_id"]))
                        else:
                            self.controller.auth.revoke_user("alice")
                        self.assertEqual(websocket_event(connection, protocol, CloseConnection).code, 1008)

    def test_websocket_rejects_malformed_handshakes_and_oversized_messages(self) -> None:
        with websocket_backend() as (port, _):
            session = self.make_session(endpoint=f"http://127.0.0.1:{port}")
            host = f"{session['session_id']}-0.sandbox.localhost:8089"
            headers = {"Origin": "http://" + host, "Upgrade": "websocket", "Connection": "Upgrade"}
            self.assertEqual(self.call("GET", "/socket", token=self.token, headers=headers, gateway_host=host)[0], 400)
            with patch("platform.websocket.MAX_MESSAGE_BYTES", 1024):
                with socket.create_connection(("127.0.0.1", self.gateway.server_port), timeout=3) as connection:
                    protocol = WSConnection(ConnectionType.CLIENT)
                    connection.sendall(protocol.send(Request(host=host, target="/socket", extra_headers=[
                        (b"origin", ("http://" + host).encode()), (b"x-sandbox-token", self.token.encode())])))
                    websocket_event(connection, protocol, AcceptConnection)
                    connection.sendall(protocol.send(BytesMessage(data=b"x" * 1025)))
                    self.assertEqual(websocket_event(connection, protocol, CloseConnection).code, 1009)

    def test_gateway_connection_failure_is_an_explicit_502(self) -> None:
        with socket.socket() as unused:
            unused.bind(("127.0.0.1", 0))
            session = self.make_session(endpoint=f"http://127.0.0.1:{unused.getsockname()[1]}")
            host = f"{session['session_id']}-0.sandbox.localhost:8089"
            with self.assertLogs(level="ERROR"):
                status, _, body = self.call("GET", "/health", token=self.token, gateway_host=host)
        self.assertEqual(status, 502, body)

    def test_shared_web_config_requires_https_and_distinct_origins(self) -> None:
        for config in (WebConfig("http://shared.example", "apps.example", 80),
                       WebConfig("https://portal.apps.example", "apps.example", 443),
                       WebConfig("https://portal.example/path", "apps.example", 443)):
            with self.subTest(config=config), self.assertRaises(RunnerError):
                config.validate()
        WebConfig("https://portal.example", "apps.example", 443).validate()


if __name__ == "__main__":
    unittest.main()

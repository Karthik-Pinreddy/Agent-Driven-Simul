"""Loopback HTTP portal and isolated-origin application gateway for an HTTPS reverse proxy."""

import http.client
import json
import logging
import re
import socket
import threading
import time
from dataclasses import dataclass
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from platform.controller import Controller
from platform.errors import RunnerError
from platform.project_inputs import InputError, strict_json
from platform.sessions import ACTIVE_STATES
from platform.setup_agent import agent_status
from platform import websocket
from wsproto.events import AcceptConnection
from wsproto.utilities import LocalProtocolError, RemoteProtocolError

PORTAL_COOKIE = "sandbox_portal"
APP_COOKIE = "sandbox_access"
APP_GRANT_SECONDS = 86400
HOP_HEADERS = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te",
               "trailer", "transfer-encoding", "upgrade", "content-length"}


def session_available(session: dict) -> bool:
    expires = session.get("expires_at")
    return (session["state"] == "ready" and not session.get("stop_requested")
            and (expires is None or time.time() < expires))


class RequestError(RunnerError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class WebConfig:
    portal_url: str = "http://localhost:8088"
    apps_domain: str = "sandbox.localhost"
    apps_port: int = 8089

    def validate(self) -> None:
        url = urlsplit(self.portal_url)
        if (url.scheme not in {"http", "https"} or not url.hostname or url.path or url.query
                or url.fragment or url.username or url.password):
            raise RunnerError("portal-url must be an HTTP(S) origin with no path, query or credentials.")
        if not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", self.apps_domain) or ".." in self.apps_domain:
            raise RunnerError("Use a regular lowercase application DNS suffix.")
        if url.hostname == self.apps_domain or url.hostname.endswith("." + self.apps_domain):
            raise RunnerError("The portal must not use a sandbox application origin.")
        if not 1 <= self.apps_port <= 65535:
            raise RunnerError("Application public port is invalid.")
        if url.scheme != "https" and (url.hostname != "localhost" or not self.apps_domain.endswith(".localhost")):
            raise RunnerError("Shared access requires HTTPS. Plain HTTP is only supported for localhost development.")

    @property
    def secure(self) -> bool:
        return self.portal_url.startswith("https:")

    def application_origin(self, session_id: str, index: int) -> str:
        scheme = "https" if self.secure else "http"
        suffix = "" if self.apps_port == (443 if self.secure else 80) else f":{self.apps_port}"
        return f"{scheme}://{session_id}-{index}.{self.apps_domain}{suffix}"


class BoundedHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, handler):
        self.slots = threading.BoundedSemaphore(32)
        self.websocket_slots = threading.BoundedSemaphore(16)
        self.stopping = threading.Event()
        super().__init__(address, handler)

    def server_close(self):
        self.stopping.set()
        super().server_close()

    def get_request(self):
        client, address = super().get_request()
        client.settimeout(30)
        return client, address

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            request.close()
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


def create_servers(controller: Controller, config: WebConfig, *, portal_port: int = 8088,
                   gateway_port: int = 8089) -> tuple[BoundedHTTPServer, BoundedHTTPServer]:
    config.validate()
    portal_cookie = "__Host-sandbox-portal" if config.secure else PORTAL_COOKIE
    app_cookie = "__Host-sandbox-access" if config.secure else APP_COOKIE

    class Handler(BaseHTTPRequestHandler):
        gateway = False

        def log_message(self, format, *args) -> None:
            if not getattr(self, "command", None) or not hasattr(self, "path"):
                logging.warning("Incomplete or timed-out HTTP request from %s", self.client_address[0])
                return
            logging.info("%s %s %s", self.client_address[0], self.command, urlsplit(self.path).path)

        def cookie(self, name: str) -> str:
            cookie = SimpleCookie()
            try:
                cookie.load(self.headers.get("Cookie", ""))
            except CookieError:
                raise RequestError(400, "Invalid request cookies.") from None
            return cookie[name].value if name in cookie else ""

        def body(self, maximum: int | None) -> bytes:
            if self.headers.get("Transfer-Encoding"):
                raise RequestError(400, "Chunked request bodies are not supported.")
            if len(self.headers.get_all("Content-Length", [])) > 1:
                raise RequestError(400, "Duplicate Content-Length is not accepted.")
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                raise RequestError(400, "Invalid Content-Length.") from None
            if length < 0 or (maximum is not None and length > maximum):
                raise RequestError(413, "Request exceeds the configured size limit.")
            data = bytearray()
            while len(data) < length:
                chunk = self.rfile.read(min(65536, length - len(data)))
                if not chunk:
                    break
                data.extend(chunk)
            self.consumed_body = len(data)
            if len(data) != length:
                raise RequestError(400, "Request body ended early.")
            return bytes(data)

        def json_body(self) -> dict:
            if self.headers.get("Content-Type", "").split(";", 1)[0].strip() != "application/json":
                raise RequestError(415, "Use application/json.")
            data = strict_json(self.body(256000))
            if not isinstance(data, dict):
                raise RequestError(400, "A JSON object is required.")
            return data

        def reply(self, status: int, body: bytes, content_type: str = "application/json", headers: dict | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            if not self.gateway:
                self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def json_reply(self, data: object, status: int = 200, headers: dict | None = None) -> None:
            if status >= 400:
                # Unread small request bodies can turn a Windows error response into a TCP reset.
                try:
                    remaining = int(self.headers.get("Content-Length", "0")) - getattr(self, "consumed_body", 0)
                    if 0 < remaining <= 256000:
                        self.connection.settimeout(1)
                        self.rfile.read(remaining)
                except (ValueError, OSError):
                    logging.warning("Could not drain rejected request body.")
                finally:
                    self.connection.settimeout(30)
            self.reply(status, json.dumps(data).encode(), headers=headers)

        def set_cookie(self, name: str, value: str, age: int, *, same_site: str = "Strict") -> str:
            return f"{name}={value}; Path=/; HttpOnly; SameSite={same_site}; Max-Age={age}" + ("; Secure" if config.secure else "")

        def portal_user(self) -> str:
            auth = self.headers.get("Authorization", "")
            if auth.startswith("Bearer "):
                user = controller.auth.authenticate(auth[7:])
            else:
                user = controller.auth.resolve(self.cookie(portal_cookie), "portal")
                if self.command not in {"GET", "HEAD"} and self.headers.get("Origin") != config.portal_url:
                    raise RequestError(403, "The request origin does not match the portal.")
            if not user:
                raise RequestError(401, "Sign in with your operator-issued login token.")
            return user

        def dispatch(self) -> None:
            try:
                if self.gateway:
                    self.application_request()
                else:
                    self.portal_request()
            except RequestError as exc:
                self.json_reply({"error": str(exc)}, exc.status)
            except InputError as exc:
                self.json_reply({"error": str(exc), "fields": exc.fields}, 422)
            except (RunnerError, ValueError, TypeError, KeyError) as exc:
                self.json_reply({"error": str(exc)}, 400)
            except (BrokenPipeError, ConnectionResetError, socket.timeout):
                logging.warning("Client connection ended during %s", urlsplit(self.path).path)
            except Exception:
                logging.exception("Request failed: %s", urlsplit(self.path).path)
                self.json_reply({"error": "Internal controller error. Inspect the host log."}, 500)

        do_GET = dispatch
        do_HEAD = dispatch
        do_POST = dispatch
        do_PUT = dispatch
        do_PATCH = dispatch
        do_DELETE = dispatch
        do_OPTIONS = dispatch

        def portal_request(self) -> None:
            if self.headers.get("Host", "").lower() != urlsplit(config.portal_url).netloc.lower():
                raise RequestError(400, "Unexpected portal host.")
            path = urlsplit(self.path).path
            if self.command in {"GET", "HEAD"} and path in {"/", "/portal.js", "/portal.css"}:
                name = {"/": "portal.html", "/portal.js": "portal.js", "/portal.css": "portal.css"}[path]
                content_type = {"/": "text/html; charset=utf-8", "/portal.js": "text/javascript; charset=utf-8",
                                "/portal.css": "text/css; charset=utf-8"}[path]
                self.reply(200, (Path(__file__).parent / "web" / name).read_bytes(), content_type)
                return
            if path == "/api/login" and self.command == "POST":
                if self.headers.get("Origin") != config.portal_url:
                    raise RequestError(403, "Use the portal login page.")
                data = self.json_body()
                user = controller.auth.authenticate(data.get("token", ""))
                if not user:
                    raise RequestError(401, "Invalid login token.")
                token = controller.auth.grant(user, "portal", time.time() + 8 * 3600)
                self.json_reply({"user": user}, headers={"Set-Cookie": self.set_cookie(portal_cookie, token, 8 * 3600)})
                return
            user = self.portal_user()
            if path == "/api/me" and self.command == "GET":
                self.json_reply({"user": user, "git_hosts": list(controller.git_hosts),
                                 "janitor_error": controller.janitor_error, "agent": agent_status()})
            elif path == "/api/logout" and self.command == "POST":
                controller.auth.logout(self.cookie(portal_cookie))
                self.json_reply({"signed_out": True}, headers={"Set-Cookie": self.set_cookie(portal_cookie, "", 0)})
            elif path == "/api/sources/zip" and self.command == "POST":
                self.json_reply(controller.import_zip(user, self.body(None), self.headers.get("X-Filename", "source.zip")), 201)
            elif path == "/api/sources/git" and self.command == "POST":
                self.json_reply(controller.import_git(user, self.json_body()), 201)
            elif path == "/api/sources" and self.command == "GET":
                self.json_reply(controller.sources.list(user))
            elif path.startswith("/api/sources/") and self.command == "GET":
                _, metadata = controller.sources.get(path.removeprefix("/api/sources/"), user)
                self.json_reply(metadata)
            elif path == "/api/projects" and self.command == "GET":
                self.json_reply(controller.projects.list(user))
            elif path == "/api/projects" and self.command == "POST":
                self.json_reply(controller.create_project(user, self.json_body()), 201)
            elif path.startswith("/api/projects/"):
                parts = path.split("/")
                if len(parts) == 4 and self.command == "GET":
                    self.json_reply(controller.project(user, parts[3]))
                elif len(parts) == 5 and self.command == "POST":
                    if parts[4] == "analyze":
                        self.json_reply(controller.analyze_project(user, parts[3], self.json_body()), 202)
                    elif parts[4] == "inputs":
                        self.json_reply(controller.submit_project_inputs(user, parts[3], self.json_body()))
                    elif parts[4] == "plan":
                        self.json_reply(controller.generate_project_plan(user, parts[3], self.json_body()), 202)
                    elif parts[4] == "provision":
                        self.json_reply(controller.provision_project(user, parts[3], self.json_body()), 202)
                    elif parts[4] == "delete":
                        self.json_reply(controller.delete_environment(user, parts[3]))
                    else:
                        raise RequestError(404, "Project action not found.")
                else:
                    raise RequestError(404, "Project action not found.")
            elif path == "/api/review" and self.command == "POST":
                data = self.json_body()
                self.json_reply(controller.review(user, data["source_id"], data["profile"]))
            elif path == "/api/sessions" and self.command == "POST":
                self.json_reply(controller.start(user, self.json_body()), 202)
            elif path == "/api/sessions" and self.command == "GET":
                self.json_reply(controller.list_sessions(user))
            elif path.startswith("/api/sessions/"):
                parts = path.split("/")
                if len(parts) != 5:
                    raise RequestError(404, "Session action not found.")
                session_id, action = parts[3:]
                session = controller.sessions.owned(session_id, user)
                if action == "stop" and self.command == "POST":
                    controller.sessions.request_stop(session_id)
                    self.json_reply({"state": "stop_requested"})
                elif action == "delete" and self.command == "POST":
                    self.json_reply(controller.delete_stopped_session(user, session_id))
                elif action == "recover" and self.command == "POST":
                    self.json_reply(controller.sessions.recover(session_id))
                elif action == "evidence" and self.command == "GET":
                    self.json_reply(controller.sessions.evidence(session_id, user))
                elif action == "evidence" and self.command == "POST":
                    self.json_reply(controller.add_evidence(user, session_id, self.json_body()), 201)
                elif action == "attachment" and self.command == "POST":
                    self.json_reply(controller.attach(user, session_id, self.body(8 * 1024 * 1024),
                                                     self.headers.get("X-Filename", "attachment")), 201)
                elif action == "logs" and self.command == "GET":
                    self.json_reply(controller.logs(user, session_id))
                elif action == "containers" and self.command == "GET":
                    self.json_reply(controller.live_containers(user, session_id))
                elif action == "live-logs" and self.command == "POST":
                    self.json_reply(controller.live_logs(user, session_id, self.json_body()))
                elif action == "exec" and self.command == "POST":
                    self.json_reply(controller.live_exec(user, session_id, self.json_body()))
                elif action == "mock-requests" and self.command == "POST":
                    self.json_reply(controller.live_mock_requests(user, session_id, self.json_body()))
                elif action == "snapshot" and self.command == "POST":
                    self.json_reply(controller.live_snapshot(user, session_id, self.json_body()), 201)
                elif action == "report" and self.command == "GET":
                    self.reply(200, controller.report(user, session_id), "application/zip",
                               {"Content-Disposition": f'attachment; filename="sandbox-{session_id}.zip"'})
                elif action == "open" and self.command == "POST":
                    data = self.json_body()
                    index = data.get("endpoint")
                    if not session_available(session):
                        raise RequestError(409, "The environment is not available.")
                    if type(index) is not int or not 0 <= index < len(session["endpoints"]):
                        raise RequestError(400, "Unknown application endpoint.")
                    self.json_reply({"url": session["endpoints"][index]["url"]})
                else:
                    raise RequestError(404, "Unknown session action or method.")
            else:
                raise RequestError(404, "Unknown endpoint or method.")

        def application_request(self) -> None:
            host = self.headers.get("Host", "").lower()
            authority = urlsplit("//" + host)
            match = re.fullmatch(r"([a-f0-9]{32})-([0-9]{1,2})\." + re.escape(config.apps_domain), authority.hostname or "")
            if not match or authority.username or authority.port not in (None, config.apps_port):
                raise RequestError(404, "Unknown sandbox application host.")
            session_id, index_text = match.groups()
            index = int(index_text)
            scope = f"app:{session_id}:{index}"
            path = urlsplit(self.path)
            if path.scheme or path.netloc or not self.path.startswith("/") or self.path.startswith("//"):
                raise RequestError(400, "Use a relative application path.")
            if path.path == "/__sandbox/open" and self.command == "GET":
                ticket = parse_qs(path.query).get("ticket", [""])[0]
                user = controller.auth.consume_ticket(ticket, scope)
                if not user:
                    raise RequestError(401, "Application link expired or already used. Open it again from the portal.")
                session = controller.sessions.owned(session_id, user)
                if not session_available(session) or index >= len(session["endpoints"]):
                    raise RequestError(409, "The environment is not available.")
                grant_expires = time.time() + APP_GRANT_SECONDS
                if session["expires_at"] is not None:
                    grant_expires = min(grant_expires, session["expires_at"])
                token = controller.auth.grant(user, scope, grant_expires)
                app_grant_cookie = self.set_cookie(
                    app_cookie, token, max(1, int(grant_expires - time.time())), same_site="Lax")
                self.reply(303, b"", headers={"Location": "/", "Set-Cookie": app_grant_cookie})
                return
            token = self.headers.get("X-Sandbox-Token")
            user = controller.auth.authenticate(token) if token else controller.auth.resolve(self.cookie(app_cookie), scope)
            if not user:
                raise RequestError(401, "Open this application from the portal, or supply X-Sandbox-Token for API testing.")
            session = controller.sessions.owned(session_id, user)
            if not session_available(session) or index >= len(session["endpoints"]):
                raise RequestError(409, "The environment is not available.")
            if self.headers.get("Upgrade"):
                if self.headers.get_all("Origin", []) != [config.application_origin(session_id, index)]:
                    raise RequestError(403, "WebSocket connections must originate from this application.")
                if self.headers.get("Upgrade", "").lower() != "websocket":
                    raise RequestError(400, "Only WebSocket upgrades are supported.")
            endpoint = urlsplit(session["endpoints"][index]["url"])
            if endpoint.scheme not in {"http", "https"} or endpoint.hostname != "127.0.0.1" or endpoint.port is None:
                raise RequestError(502, "Invalid recorded application endpoint.")
            cookie = SimpleCookie()
            cookie.load(self.headers.get("Cookie", ""))
            for key in (APP_COOKIE, PORTAL_COOKIE, app_cookie, portal_cookie):
                if key in cookie:
                    del cookie[key]
            blocked = HOP_HEADERS | {"host", "cookie", "x-sandbox-token", "forwarded",
                                     "x-forwarded-host", "x-forwarded-for", "x-forwarded-proto"}
            blocked.update(value.strip().lower() for value in self.headers.get("Connection", "").split(","))
            headers = {key: value for key, value in self.headers.items() if key.lower() not in blocked}
            headers["Host"] = host
            if cookie:
                headers["Cookie"] = "; ".join(morsel.OutputString() for morsel in cookie.values())
            if self.headers.get("Upgrade"):
                self.body(0)
                grant = self.cookie(app_cookie)

                def active() -> bool:
                    if controller.shutdown.is_set() or self.server.stopping.is_set():
                        return False
                    try:
                        current_user = controller.auth.authenticate(token) if token else controller.auth.resolve(grant, scope)
                        current = controller.sessions.owned(session_id, user)
                        return (current_user == user and session_available(current)
                                and index < len(current["endpoints"])
                                and current["endpoints"][index]["url"] == session["endpoints"][index]["url"])
                    except Exception:
                        return False

                try:
                    protocol, request = websocket.client_request(self.command, self.path, self.headers)
                except ValueError as exc:
                    raise RequestError(400, str(exc)) from None
                if not self.server.websocket_slots.acquire(blocking=False):
                    raise RequestError(503, "WebSocket connection capacity is full.")
                try:
                    try:
                        upstream, upstream_protocol, accepted, pending = websocket.connect_upstream(endpoint, request, headers)
                    except (OSError, ValueError, LocalProtocolError, RemoteProtocolError):
                        raise RequestError(502, "Application WebSocket handshake failed.") from None
                    with upstream:
                        if not active():
                            raise RequestError(409, "The testing session is no longer available.")
                        self.close_connection = True
                        self.connection.sendall(protocol.send(AcceptConnection(subprotocol=accepted.subprotocol)))
                        websocket.relay(self.connection, protocol, upstream, upstream_protocol, active, pending)
                finally:
                    self.server.websocket_slots.release()
                return
            body = self.body(16 * 1024 * 1024)
            connection_type = http.client.HTTPSConnection if endpoint.scheme == "https" else http.client.HTTPConnection
            connection = connection_type(endpoint.hostname, endpoint.port, timeout=30)
            headers_sent = False
            try:
                connection.request(self.command, self.path, body=body or None, headers=headers)
                response = connection.getresponse()
                self.send_response(response.status)
                connection_headers = {value.strip().lower() for value in response.getheader("Connection", "").split(",")}
                for key, value in response.getheaders():
                    if key.lower() in HOP_HEADERS | connection_headers:
                        continue
                    if key.lower() == "set-cookie":
                        parsed = SimpleCookie()
                        parsed.load(value)
                        if not parsed:
                            continue
                        for morsel in parsed.values():
                            if morsel.key in {APP_COOKIE, PORTAL_COOKIE, app_cookie, portal_cookie}:
                                continue
                            morsel["domain"] = ""
                            self.send_header("Set-Cookie", morsel.OutputString())
                        continue
                    self.send_header(key, value)
                self.send_header("Connection", "close")
                self.end_headers()
                headers_sent = True
                self.close_connection = True
                if self.command != "HEAD":
                    while chunk := response.read(65536):
                        self.wfile.write(chunk)
            except (OSError, http.client.HTTPException):
                logging.exception("Application proxy failed for session %s", session_id)
                if not headers_sent:
                    raise RequestError(502, "Application connection failed; inspect session logs.") from None
            finally:
                connection.close()

    class GatewayHandler(Handler):
        gateway = True
        rbufsize = 0

    portal = BoundedHTTPServer(("127.0.0.1", portal_port), Handler)
    try:
        gateway = BoundedHTTPServer(("127.0.0.1", gateway_port), GatewayHandler)
    except OSError:
        portal.server_close()
        raise
    return portal, gateway


def serve(controller: Controller, config: WebConfig, *, portal_port: int = 8088, gateway_port: int = 8089) -> None:
    portal, gateway = create_servers(controller, config, portal_port=portal_port, gateway_port=gateway_port)
    thread = threading.Thread(target=gateway.serve_forever, name="application-gateway", daemon=True)
    thread.start()
    print(f"Portal ready: {config.portal_url}. Applications use separate origins under {config.apps_domain}.", flush=True)
    try:
        portal.serve_forever()
    except KeyboardInterrupt:
        print("Stopping the portal and its active testing sessions.", flush=True)
    finally:
        gateway.shutdown()
        gateway.server_close()
        thread.join()
        portal.server_close()
        controller.close()

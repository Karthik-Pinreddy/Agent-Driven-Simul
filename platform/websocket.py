"""Bounded WebSocket transport; protocol parsing and framing are handled by wsproto."""

import select
import socket
import ssl
import time
from collections.abc import Callable
from urllib.parse import SplitResult

from wsproto import ConnectionType, WSConnection
from wsproto.connection import ConnectionState
from wsproto.events import AcceptConnection, BytesMessage, CloseConnection, Ping, Request, TextMessage
from wsproto.utilities import LocalProtocolError, RemoteProtocolError

MAX_MESSAGE_BYTES = 16 * 1024 * 1024
IDLE_SECONDS = 300


def client_request(method: str, path: str, headers) -> tuple[WSConnection, Request]:
    if method != "GET":
        raise ValueError("WebSocket upgrades require GET.")
    protocol = WSConnection(ConnectionType.SERVER)
    request = method + " " + path + " HTTP/1.1\r\n"
    request += "".join(name + ": " + value + "\r\n" for name, value in headers.items()) + "\r\n"
    try:
        protocol.receive_data(request.encode("latin-1"))
        events = list(protocol.events())
    except (LocalProtocolError, RemoteProtocolError, UnicodeError) as exc:
        raise ValueError("Invalid WebSocket handshake.") from exc
    if len(events) != 1 or not isinstance(events[0], Request):
        raise ValueError("Invalid WebSocket handshake.")
    return protocol, events[0]


def connect_upstream(endpoint: SplitResult, request: Request, headers: dict):
    connection = socket.create_connection((endpoint.hostname, endpoint.port), timeout=5)
    try:
        if endpoint.scheme == "https":
            connection = ssl.create_default_context().wrap_socket(connection, server_hostname=endpoint.hostname)
        protocol = WSConnection(ConnectionType.CLIENT)
        extra = [(name.encode("ascii"), value.encode("latin-1")) for name, value in headers.items()
                 if name.lower() != "host" and not name.lower().startswith("sec-websocket-")]
        connection.sendall(protocol.send(Request(host=request.host, target=request.target,
                                                subprotocols=request.subprotocols, extra_headers=extra)))
        deadline = time.monotonic() + 5
        total = 0
        while time.monotonic() < deadline:
            connection.settimeout(max(0.01, deadline - time.monotonic()))
            data = connection.recv(65536)
            total += len(data)
            if not data or total > 65536:
                raise OSError("Application WebSocket handshake ended or exceeded its limit.")
            protocol.receive_data(data)
            events = list(protocol.events())
            if events:
                if not isinstance(events[0], AcceptConnection):
                    raise OSError("Application rejected the WebSocket handshake.")
                return connection, protocol, events[0], events[1:]
        raise OSError("Application WebSocket handshake timed out.")
    except Exception:
        connection.close()
        raise


def close_peer(connection: socket.socket, protocol: WSConnection, code: int = 1001) -> None:
    if protocol.state in {ConnectionState.OPEN, ConnectionState.REMOTE_CLOSING}:
        try:
            connection.sendall(protocol.send(CloseConnection(code=code)))
        except (OSError, LocalProtocolError):
            pass


def relay(client: socket.socket, client_protocol: WSConnection, upstream: socket.socket,
          upstream_protocol: WSConnection, active: Callable[[], bool], pending: list) -> None:
    peers = {client: (client_protocol, upstream, upstream_protocol),
             upstream: (upstream_protocol, client, client_protocol)}
    message_sizes = {client: 0, upstream: 0}
    for connection in peers:
        connection.settimeout(1)
    last_activity = time.monotonic()
    next_check = 0.0
    close_code = 1000

    def forward(connection: socket.socket, events: list) -> bool:
        nonlocal close_code
        protocol, destination, destination_protocol = peers[connection]
        for event in events:
            if isinstance(event, (TextMessage, BytesMessage)):
                message_sizes[connection] += len(event.data.encode("utf-8") if isinstance(event.data, str) else event.data)
                if message_sizes[connection] > MAX_MESSAGE_BYTES:
                    close_code = 1009
                    return False
                destination.sendall(destination_protocol.send(type(event)(data=event.data, message_finished=event.message_finished)))
                if event.message_finished:
                    message_sizes[connection] = 0
            elif isinstance(event, Ping):
                connection.sendall(protocol.send(event.response()))
            elif isinstance(event, CloseConnection):
                close_peer(connection, protocol, 1000)
                return False
        return True

    try:
        if not forward(upstream, pending):
            return
        while True:
            now = time.monotonic()
            if now >= next_check:
                if not active():
                    close_code = 1008
                    break
                next_check = now + 0.5
            if now - last_activity >= IDLE_SECONDS:
                close_code = 1001
                break
            readable, _, _ = select.select(list(peers), [], [], 0.2)
            for connection in readable:
                data = connection.recv(65536)
                if not data:
                    return
                last_activity = time.monotonic()
                protocol = peers[connection][0]
                protocol.receive_data(data)
                if not forward(connection, list(protocol.events())):
                    return
    except (OSError, LocalProtocolError, RemoteProtocolError):
        close_code = 1002
    finally:
        close_peer(client, client_protocol, close_code)
        close_peer(upstream, upstream_protocol, close_code)
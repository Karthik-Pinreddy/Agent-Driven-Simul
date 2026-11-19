"""Bounded, fixed-destination TCP access for local manual sessions."""

import json
import os
import socket
import socketserver
import sys
import threading


CONNECTIONS = threading.BoundedSemaphore(32)


class RelayHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        try:
            with socket.create_connection(self.server.destination, timeout=10) as upstream:
                self.request.settimeout(120)
                upstream.settimeout(120)

                def copy_stream(source: socket.socket, destination: socket.socket) -> None:
                    try:
                        while content := source.recv(65536):
                            destination.sendall(content)
                    except OSError:
                        pass
                    finally:
                        try:
                            destination.shutdown(socket.SHUT_WR)
                        except OSError:
                            pass

                outgoing = threading.Thread(target=copy_stream, args=(self.request, upstream), daemon=True)
                outgoing.start()
                copy_stream(upstream, self.request)
                try:
                    self.request.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                outgoing.join(timeout=1)
        except OSError as exc:
            print(f"Connection unavailable: {type(exc).__name__}", flush=True)


class RelayServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 16

    def verify_request(self, request: socket.socket, client_address: tuple) -> bool:
        return CONNECTIONS.acquire(blocking=False)

    def process_request_thread(self, request: socket.socket, client_address: tuple) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            CONNECTIONS.release()


def main() -> None:
    lifetime = int(sys.argv[1])
    mappings = json.loads(sys.argv[2])
    expiry = threading.Timer(lifetime, lambda: os._exit(0))
    expiry.daemon = True
    expiry.start()
    servers = []
    try:
        for mapping in mappings:
            server = RelayServer(("0.0.0.0", mapping["listen"]), RelayHandler)
            server.destination = (mapping["target"], mapping["port"])
            servers.append(server)
            threading.Thread(target=server.serve_forever, daemon=True).start()
        print("Local access gateway ready", flush=True)
        threading.Event().wait()
    finally:
        for server in servers:
            server.server_close()


if __name__ == "__main__":
    main()
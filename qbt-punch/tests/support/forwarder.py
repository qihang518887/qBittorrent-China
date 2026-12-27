"""Controllable loopback TCP forwarder used as a stand-in for a NAT mapping.

This is NOT TCP hole punching: it proves that the endpoint under test is *reachable* and
that a client can complete a BT handshake through it, and it lets a test cut the path to
observe loss/recovery. Any inbound-connection claim measured with this fixture is a
stand-in result, not real-NAT evidence.
"""

from __future__ import annotations

import socket
import socketserver
import threading
import select as _select
from dataclasses import dataclass, field


@dataclass
class ForwardedConnection:
    source: "tuple[str, int]"
    upstream_ok: bool
    bytes_up: int = 0
    bytes_down: int = 0
    upstream_source: tuple[str, int] | None = None
    error: str = ""


class _ForwardHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        server: "Forwarder" = self.server  # type: ignore[assignment]
        record = ForwardedConnection(self.client_address[:2], False)
        with server.lock:
            server.connections.append(record)
        if server.blocked or (server.admit is not None and not server.admit()):
            record.error = "blocked"
            self.request.close()
            return
        if server.hang:
            # Never answer: caller-side connect timeout test.
            while server.hang:
                threading.Event().wait(0.05)
            return
        try:
            upstream = socket.create_connection(server.upstream, timeout=server.timeout)
        except OSError as exc:
            record.error = f"{type(exc).__name__}: {exc}"
            self.request.close()
            return
        record.upstream_source = upstream.getsockname()[:2]
        record.upstream_ok = True
        try:
            sockets = [self.request, upstream]
            while True:
                try:
                    ready, _, _ = _select.select(sockets, [], [], 1.0)
                except OSError:
                    break
                if not ready:
                    continue
                for sock in ready:
                    try:
                        data = sock.recv(65536)
                    except (ConnectionResetError, ConnectionAbortedError) as exc:
                        record.error = f"{type(exc).__name__}: {exc}"
                        return
                    if not data:
                        return
                    other = upstream if sock is self.request else self.request
                    try:
                        other.sendall(data)
                    except OSError:
                        return
                    if sock is self.request:
                        record.bytes_up += len(data)
                    else:
                        record.bytes_down += len(data)
        finally:
            try:
                upstream.close()
            except OSError:
                pass


class Forwarder(socketserver.ThreadingTCPServer):
    """127.0.0.1:public_port -> upstream endpoint, with block/hang controls."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, upstream: "tuple[str, int]", host: str = "127.0.0.1", port: int = 0,
                 *, timeout: float = 3.0) -> None:
        self.upstream = upstream
        self.timeout = timeout
        self.blocked = False
        self.admit = None
        self.hang = False
        self.lock = threading.Lock()
        self.connections: list[ForwardedConnection] = []
        super().__init__((host, port), _ForwardHandler)
        self.public_port = self.server_address[1]
        self._thread = threading.Thread(target=self.serve_forever, daemon=True)
        self._thread.start()

    @property
    def endpoint(self) -> "tuple[str, int]":
        return ("127.0.0.1", self.public_port)

    def block(self) -> None:
        with self.lock:
            self.blocked = True

    def unblock(self) -> None:
        with self.lock:
            self.blocked = False

    def close(self) -> None:
        self.shutdown()
        self.server_close()
        self._thread.join(timeout=2.0)

    def __enter__(self) -> "Forwarder":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

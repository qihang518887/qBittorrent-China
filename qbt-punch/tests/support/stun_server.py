"""Loopback TCP STUN fixture modelled on EasyTier `spawn_tcp_stun_server`.

EasyTier's test helper accepts one connection, reads a 20-byte STUN header with the
length field claimed by the sender, then echoes the peer address. That is not enough to
test mapping rewriting, conflicts, silence or malformed replies, so this fixture keeps
the same wire contract (raw RFC 5389 STUN over the TCP stream, no RFC 4571 length
prefix) but makes the *mapping* and the *behaviour* pluggable:

  Behaviour.ECHO            reply XOR-MAPPED-ADDRESS = observed peer address
  Behaviour.FIXED           reply XOR-MAPPED-ADDRESS = `mapping` (bytes or (ip, port))
  Behaviour.SILENT          accept, read, never answer (timeout test)
  Behaviour.CLOSE           accept, read, close the connection (RST/EOF test)
  Behaviour.MALFORMED       reply with truncated / bad-cookie / wrong-tid garbage
  Behaviour.ERROR           reply with a Binding ErrorResponse
  Behaviour.MAPPED_ADDRESS  reply MAPPED-ADDRESS (0x0001) only, no XOR variant
  Behaviour.PLAIN_ADDRESS   XOR-MAPPED-ADDRESS carrying the used peer address (no NAT)

`mapping` may also be a callable `(peer_addr, connection_index) -> (ip, port) | bytes`,
which lets a test simulate a NAT whose mapping changes per connection.
"""

from __future__ import annotations

import ipaddress
import socket
import socketserver
import struct
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable, Union

STUN_MAGIC_COOKIE = 0x2112A442
BINDING_REQUEST = 0x0001
BINDING_SUCCESS = 0x0101
BINDING_ERROR = 0x0111
ATTR_MAPPED_ADDRESS = 0x0001
ATTR_XOR_MAPPED_ADDRESS = 0x0020
ATTR_ERROR_CODE = 0x0009
HEADER_SIZE = 20


class Behaviour(str, Enum):
    ECHO = "echo"
    FIXED = "fixed"
    SILENT = "silent"
    CLOSE = "close"
    MALFORMED = "malformed"
    ERROR = "error"
    MAPPED_ADDRESS = "mapped_address"
    PLAIN_ADDRESS = "plain_address"


MappingSpec = Union[None, bytes, "tuple[str, int]", "Callable[[tuple, int], object]"]


def encode_xor_mapped_address(addr: "tuple[str, int]", transaction_id: bytes) -> bytes:
    ip = ipaddress.ip_address(addr[0])
    if ip.version == 4:
        family, raw = 1, ip.packed
        mask = struct.pack("!I", STUN_MAGIC_COOKIE)
    else:
        family, raw = 2, ip.packed
        mask = struct.pack("!I", STUN_MAGIC_COOKIE) + transaction_id
    value = struct.pack("!BBH", 0, family, addr[1] ^ (STUN_MAGIC_COOKIE >> 16))
    value += bytes(a ^ b for a, b in zip(raw, mask))
    return struct.pack("!HH", ATTR_XOR_MAPPED_ADDRESS, len(value)) + value


def encode_mapped_address(addr: "tuple[str, int]") -> bytes:
    ip = ipaddress.ip_address(addr[0])
    family = 1 if ip.version == 4 else 2
    value = struct.pack("!BBH", 0, family, addr[1]) + ip.packed
    return struct.pack("!HH", ATTR_MAPPED_ADDRESS, len(value)) + value


def encode_error_code(code: int = 400, reason: bytes = b"Bad Request") -> bytes:
    value = struct.pack("!HBB", 0, code // 100, code % 100) + reason
    padded = value + b"\x00" * (-len(value) % 4)
    return struct.pack("!HH", ATTR_ERROR_CODE, len(value)) + padded


def build_header(msg_type: int, tid: bytes, body: bytes) -> bytes:
    return struct.pack("!HHI12s", msg_type, len(body), STUN_MAGIC_COOKIE, tid) + body


def recv_exact(conn: socket.socket, size: int, deadline: float) -> bytes:
    buf = b""
    while len(buf) < size:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise socket.timeout("stun fixture read deadline exceeded")
        conn.settimeout(remaining)
        chunk = conn.recv(size - len(buf))
        if not chunk:
            raise ConnectionError("peer closed before full STUN message")
        buf += chunk
    return buf


def read_request(conn: socket.socket, deadline: float) -> "tuple[int, bytes, bytes]":
    """Read one complete STUN message: (msg_type, transaction_id, declared_length)."""
    header = recv_exact(conn, HEADER_SIZE, deadline)
    msg_type, length = struct.unpack_from("!HH", header, 0)
    body = recv_exact(conn, length, deadline) if length else b""
    return msg_type, header[8:20], length


@dataclass
class ConnectionRecord:
    peer: "tuple[str, int]"
    request_type: int
    transaction_id: bytes
    declared_length: int
    answered: bool
    reply_bytes: int
    error: str = ""


@dataclass
class StunServerState:
    host: str = "127.0.0.1"
    port: int = 0
    connections: list = field(default_factory=list)

    @property
    def address(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"{host}:{self.port}"

    def endpoint(self) -> "tuple[str, int]":
        return (self.host, self.port)


class _StunHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:  # pragma: no cover - exercised via threads
        server: "StunServer" = self.server  # type: ignore[assignment]
        deadline = time.monotonic() + server.read_timeout
        peer = self.client_address[:2]
        record = ConnectionRecord(peer, 0, b"", 0, False, 0)
        with server.lock:
            index = server.connection_count
            server.connection_count += 1
            server.state.connections.append(record)
        try:
            msg_type, tid, length = read_request(self.request, deadline)
            record.request_type = msg_type
            record.transaction_id = tid
            record.declared_length = length
            if server.behaviour in (Behaviour.SILENT, Behaviour.CLOSE):
                if server.behaviour is Behaviour.CLOSE:
                    self.request.close()
                else:
                    # Hold the connection open without replying so the client's own
                    # timeout fires (closing here would look like EOF, not a timeout).
                    server.stop_event.wait(server.silence_hold)
                return
            reply = server.build_reply(peer, tid, length, msg_type, index)
            record.reply_bytes = len(reply)
            self.request.sendall(reply)
            record.answered = True
        except (OSError, ConnectionError) as exc:
            record.error = f"{type(exc).__name__}: {exc}"
        finally:
            with server.lock:
                server.done.set()


class StunServer(socketserver.ThreadingTCPServer):
    """Threaded TCP STUN server on a loopback address."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 0,
        *,
        behaviour: Behaviour | str = Behaviour.ECHO,
        mapping: MappingSpec = None,
        read_timeout: float = 3.0,
        drop_after_bytes: int = 0,
        bad_cookie: bool = False,
    ) -> None:
        if ":" in host:
            # Must be set before super().__init__; TCPServer reads this class attribute.
            self.address_family = socket.AF_INET6
        self.behaviour = Behaviour(behaviour)
        self.mapping = mapping
        self.read_timeout = read_timeout
        self.silence_hold = 10.0
        self.stop_event = threading.Event()
        self.drop_after_bytes = drop_after_bytes
        self.bad_cookie = bad_cookie
        self.lock = threading.Lock()
        self.done = threading.Event()
        self.connection_count = 0
        super().__init__((host, port), _StunHandler)
        self.state = StunServerState(host, self.server_address[1])
        self._thread = threading.Thread(target=self.serve_forever, daemon=True)
        self._thread.start()

    # ------------------------------------------------------------------ reply
    def _resolve_mapping(self, peer: "tuple[str, int]", index: int):
        spec = self.mapping
        if callable(spec):
            return spec(peer, index)
        if spec is None:
            return (peer[0], peer[1])
        return spec

    def build_reply(
        self,
        peer: "tuple[str, int]",
        tid: bytes,
        declared_length: int,
        msg_type: int,
        index: int,
    ) -> bytes:
        behaviour = self.behaviour
        if behaviour is Behaviour.MALFORMED:
            if self.drop_after_bytes:
                return build_header(BINDING_SUCCESS, tid, b"")[: self.drop_after_bytes]
            return b"\x01\x01\x00\x08\x00\x00\x00\x00"  # truncated header
        if behaviour is Behaviour.ERROR:
            return self._finish(build_header(BINDING_ERROR, tid, encode_error_code()), tid)
        mapping = self._resolve_mapping(peer, index)
        if isinstance(mapping, (bytes, bytearray)):
            return self._finish(build_header(BINDING_SUCCESS, tid, bytes(mapping)), tid)
        ip, port = mapping
        if behaviour is Behaviour.MAPPED_ADDRESS:
            body = encode_mapped_address((ip, port))
        elif behaviour is Behaviour.PLAIN_ADDRESS:
            body = encode_mapped_address((peer[0], peer[1]))
        else:
            body = encode_xor_mapped_address((ip, port), tid)
        return self._finish(build_header(BINDING_SUCCESS, tid, body), tid)

    @staticmethod
    def _finish(message: bytes, tid: bytes) -> bytes:
        return message

    # ------------------------------------------------------------------ lifecycle
    def close(self) -> None:
        self.stop_event.set()
        self.shutdown()
        self.server_close()
        self._thread.join(timeout=2.0)

    def __enter__(self) -> "StunServer":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class StunCluster:
    """Two+ independent STUN servers (independent sockets, same or differing mapping).

    `rewrite_to` sets a NAT public address that every server reports (simulated port
    rewriting / NAT), `conflict_ip` gives each server its own mapping (conflict test).
    """

    def __init__(
        self,
        count: int = 2,
        *,
        host: str = "127.0.0.1",
        mapping: MappingSpec = None,
        behaviour: Behaviour | str = Behaviour.ECHO,
    ) -> None:
        self.servers = [
            StunServer(host, 0, behaviour=behaviour, mapping=mapping) for _ in range(count)
        ]

    @property
    def endpoints(self) -> "list[str]":
        return [srv.state.address for srv in self.servers]

    @property
    def server(self) -> StunServer:
        assert len(self.servers) == 1, "cluster has more than one server"
        return self.servers[0]

    def close(self) -> None:
        for srv in self.servers:
            srv.close()

    def __enter__(self) -> "StunCluster":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def make_rewriting_cluster(count: int = 2, public: "tuple[str, int]" = ("127.0.0.1", 40000)):
    """Two servers that both report the same rewritten (Nat) address."""
    return StunCluster(count, mapping=public)


def make_conflicting_cluster(count: int = 2):
    """Two servers that each report a different mapping for the same client."""

    def mapping(peer, index):
        return ("127.0.0.1", 40000 + index)

    return StunCluster(count, mapping=mapping)


def make_drifting_cluster(count: int = 2):
    """Mapping changes per connection: symmetric-NAT style port drift."""
    counter = {"n": 0}

    def mapping(peer, index):
        with threading.Lock():
            counter["n"] += 1
            n = counter["n"]
        return ("127.0.0.1", 50000 + n)

    return StunCluster(count, mapping=mapping)

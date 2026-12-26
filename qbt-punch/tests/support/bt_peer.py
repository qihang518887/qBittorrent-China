"""Independent BT listener + handshake peer: the reachability half of the acceptance test.

`FakeBTListener` stands in for qBittorrent's inbound BT listener: it validates the BEP-3
handshake (pstr, info_hash, peer_id) and can speak a minimal keep-alive.

`bt_handshake_connect` stands in for an *uninvolved* external peer: it takes a peer list
from the tracker and completes a handshake with the announced endpoint. It never
participates in any hole-punch negotiation, so a pass proves
"tracker-returned endpoint -> TCP connect -> protocol-valid handshake" for this stand-in
only. With loopback + Forwarder it does NOT prove real-NAT inbound punch success.
"""

from __future__ import annotations

import hashlib
import socket
import struct
import threading
import time
from dataclasses import dataclass

PROTOCOL_PREFIX = b"BitTorrent protocol"
HANDSHAKE_FIXED = 1 + len(PROTOCOL_PREFIX) + 8
HANDSHAKE_LEN = HANDSHAKE_FIXED + 40  # 68 bytes: pstr + reserved + info_hash + peer_id


def build_handshake(info_hash: bytes, peer_id: bytes, reserved: bytes = b"\x00" * 8) -> bytes:
    if len(info_hash) != 20 or len(peer_id) != 20:
        raise ValueError("info_hash and peer_id must each be 20 bytes")
    return bytes([len(PROTOCOL_PREFIX)]) + PROTOCOL_PREFIX + reserved + info_hash + peer_id


def parse_handshake(data: bytes) -> dict:
    if len(data) < HANDSHAKE_LEN:
        raise ValueError("handshake truncated")
    plen = data[0]
    if data[1:1 + plen] != PROTOCOL_PREFIX:
        raise ValueError(f"bad protocol string {data[1:1 + plen]!r}")
    reserved = data[1 + plen:9 + plen]
    info_hash = data[9 + plen:29 + plen]
    peer_id = data[29 + plen:49 + plen]
    return {
        "protocol": data[1:1 + plen].decode("latin-1"),
        "reserved": reserved,
        "info_hash": info_hash,
        "peer_id": peer_id,
    }


@dataclass
class HandshakeAttempt:
    endpoint: "tuple[str, int]"
    ok: bool
    error: str = ""
    peer_id: bytes = b""
    latency_ms: float = 0.0


class FakeBTListener:
    """Minimal in-BT-protocol listener standing in for qBittorrent's incoming port."""

    def __init__(self, info_hash: bytes, *, host: str = "127.0.0.1", port: int = 0,
                 reject: bool = False, delay_handshake: float = 0.0) -> None:
        self.info_hash = info_hash
        self.reject = reject
        self.delay_handshake = delay_handshake
        self.handshakes: list[dict] = []
        self.raw_backlog: list[bytes] = []
        self._stop = threading.Event()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind((host, port))
        self.host = host
        self.port = self._sock.getsockname()[1]
        self._sock.listen(8)
        self._sock.settimeout(0.2)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, addr = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(conn, addr), daemon=True).start()

    def _handle(self, conn: socket.socket, addr) -> None:
        try:
            conn.settimeout(3.0)
            if self.delay_handshake:
                time.sleep(self.delay_handshake)
            if self.reject:
                conn.close()
                return
            header = self._recv_exact(conn, HANDSHAKE_LEN)
            parsed = parse_handshake(header)
            self.raw_backlog.append(header)
            if parsed["info_hash"] != self.info_hash:
                conn.close()   # wrong torrent: real clients drop the connection
                return
            self.handshakes.append(parsed)
            conn.sendall(build_handshake(self.info_hash, b"-QBTSE00000000000000"))
            self._pump_keepalive(conn)
        except (OSError, ValueError):
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    @staticmethod
    def _recv_exact(conn: socket.socket, size: int) -> bytes:
        buf = b""
        while len(buf) < size:
            chunk = conn.recv(size - len(buf))
            if not chunk:
                raise ConnectionError("closed during handshake")
            buf += chunk
        return buf

    def _pump_keepalive(self, conn: socket.socket) -> None:
        # Keep the socket open for the test duration; read until peer closes.
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            try:
                if conn.recv(64):
                    continue
                break
            except socket.timeout:
                continue
            except OSError:
                break

    def stop(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)

    def __enter__(self) -> "FakeBTListener":
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()


def bt_handshake_connect(endpoint: "tuple[str, int]", info_hash: bytes,
                         peer_id: bytes, *, timeout: float = 3.0) -> HandshakeAttempt:
    """Independent peer: TCP connect + BEP-3 handshake exchange with the announced endpoint."""
    started = time.monotonic()
    try:
        with socket.create_connection(endpoint, timeout=timeout) as sock:
            sock.settimeout(timeout)
            sock.sendall(build_handshake(info_hash, peer_id))
            reply = sock.recv(HANDSHAKE_LEN)
            latency = (time.monotonic() - started) * 1000.0
            if len(reply) < HANDSHAKE_LEN:
                return HandshakeAttempt(endpoint, False,
                                        f"incomplete handshake reply ({len(reply)} bytes)",
                                        latency_ms=latency)
            parsed = parse_handshake(reply)
            if parsed["info_hash"] != info_hash:
                return HandshakeAttempt(endpoint, False, "info_hash mismatch in reply",
                                        latency_ms=latency)
            return HandshakeAttempt(endpoint, True, "", peer_id=parsed["peer_id"],
                                    latency_ms=latency)
    except OSError as exc:
        return HandshakeAttempt(
            endpoint, False, f"{type(exc).__name__}: {exc}",
            latency_ms=(time.monotonic() - started) * 1000.0,
        )


def sha1_info_hash(name: str) -> bytes:
    return hashlib.sha1(name.encode()).digest()

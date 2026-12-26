"""TCP STUN Binding probing (raw STUN over TCP stream, RFC 5389 wire format) and consistency checks.

Wire framing matches EasyTier's TcpStunClient and spawn_tcp_stun_server: a 20-byte STUN
header followed immediately by message bytes on a TCP stream, without RFC 4571 2-byte
length framing. Only loopback targets are allowed by default.
"""

from __future__ import annotations

import ipaddress
import os
import socket
import struct
import time
from dataclasses import asdict, dataclass, field

STUN_MAGIC_COOKIE = 0x2112A442
BINDING_REQUEST = 0x0001
BINDING_SUCCESS = 0x0101
BINDING_ERROR_RESPONSE = 0x0111
ATTR_MAPPED_ADDRESS = 0x0001
ATTR_ERROR_CODE = 0x0009
ATTR_XOR_MAPPED_ADDRESS = 0x0020
STUN_HEADER_SIZE = 20
MAX_STUN_MESSAGE_SIZE = 4096


class StunError(Exception):
    """STUN protocol, framing or validation error."""


@dataclass(frozen=True)
class MappingCandidate:
    ip: str
    port: int

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class ProbeResult:
    server_host: str
    server_port: int
    ok: bool
    mapped_ip: str | None = None
    mapped_port: int | None = None
    local_ip: str | None = None
    local_port: int | None = None
    latency_ms: float | None = None
    error: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class ConsistencyResult:
    consistent: bool
    code: str
    detail: str
    candidate: MappingCandidate | None = None
    observed: list[list] = field(default_factory=list)
    ok_count: int = 0
    total_count: int = 0
    local_ports: list[int] = field(default_factory=list)
    port_rewritten: bool = False
    results: list[ProbeResult] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def parse_server_endpoint(server: str | tuple[str, int]) -> tuple[str, int]:
    if isinstance(server, str):
        text = server.strip()
        if text.startswith("["):
            end = text.find("]")
            if end < 0 or end + 1 >= len(text) or text[end + 1] != ":":
                raise ValueError(f"invalid IPv6 STUN endpoint: {server!r}")
            host, port_text = text[1:end], text[end + 2 :]
        else:
            host, sep, port_text = text.rpartition(":")
            if not sep or ":" in host:
                raise ValueError(
                    f"invalid STUN endpoint (IPv6 must use [addr]:port): {server!r}"
                )
        if not host or not port_text.isdigit():
            raise ValueError(f"invalid STUN endpoint: {server!r}")
        port = int(port_text)
    elif isinstance(server, (tuple, list)) and len(server) == 2:
        host = str(server[0])
        port = server[1]
        if not isinstance(port, int) or isinstance(port, bool):
            raise ValueError(f"invalid STUN port: {port!r}")
    else:
        raise ValueError(f"invalid STUN endpoint: {server!r}")
    if not (1 <= port <= 65535):
        raise ValueError(f"STUN port out of range: {port}")
    return host, port


def _canonical_host(host: str) -> str:
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        return host.strip().rstrip(".").lower()


def _ensure_loopback_host(host: str, *, allow_non_loopback: bool) -> None:
    if allow_non_loopback:
        return
    if host.lower() == "localhost":
        try:
            infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise ValueError(f"cannot resolve localhost locally: {exc}") from exc
        if not infos or any(
            not ipaddress.ip_address(info[4][0]).is_loopback for info in infos
        ):
            raise ValueError("localhost resolved to a non-loopback address")
        return
    try:
        ip = ipaddress.ip_address(host)
    except ValueError as exc:
        raise ValueError(
            "loopback-only mode refuses DNS names; pass an IP literal or localhost"
        ) from exc
    if not ip.is_loopback:
        raise ValueError(f"STUN target {host} is not loopback (local isolation only)")


def build_binding_request(transaction_id: bytes) -> bytes:
    if not isinstance(transaction_id, bytes) or len(transaction_id) != 12:
        raise ValueError("transaction_id must be exactly 12 bytes")
    return struct.pack("!HHI12s", BINDING_REQUEST, 0, STUN_MAGIC_COOKIE, transaction_id)


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    chunks: list[bytes] = []
    remaining = size
    while remaining > 0:
        chunk = sock.recv(remaining)
        if not chunk:
            raise StunError("TCP connection closed before complete STUN message")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def read_stun_message(sock: socket.socket, *, timeout: float = 3.0) -> bytes:
    sock.settimeout(timeout)
    header = _recv_exact(sock, STUN_HEADER_SIZE)
    msg_type, msg_len = struct.unpack_from("!HH", header, 0)
    if msg_type & 0xC000:
        raise StunError(f"invalid STUN message type 0x{msg_type:04x}")
    if msg_len % 4 != 0:
        raise StunError(f"STUN message length {msg_len} is not a multiple of 4")
    total = STUN_HEADER_SIZE + msg_len
    if total > MAX_STUN_MESSAGE_SIZE:
        raise StunError(f"STUN message size {total} exceeds {MAX_STUN_MESSAGE_SIZE}")
    body = _recv_exact(sock, msg_len) if msg_len else b""
    return header + body


def _decode_address_attr(
    value: bytes, *, cookie: int, transaction_id: bytes, is_xor: bool
) -> tuple[str, int]:
    if len(value) < 4:
        raise StunError("address attribute shorter than 4 bytes")
    family = value[1]
    port = struct.unpack_from("!H", value, 2)[0]
    if is_xor:
        port ^= (cookie >> 16) & 0xFFFF
    if family == 1:
        if len(value) != 8:
            raise StunError("IPv4 address attribute length must be 8")
        raw = value[4:8]
        if is_xor:
            mask = struct.pack("!I", cookie)
            raw = bytes(a ^ b for a, b in zip(raw, mask))
        ip_str = str(ipaddress.IPv4Address(raw))
    elif family == 2:
        if len(value) != 20:
            raise StunError("IPv6 address attribute length must be 20")
        raw = value[4:20]
        if is_xor:
            mask = struct.pack("!I", cookie) + transaction_id
            raw = bytes(a ^ b for a, b in zip(raw, mask))
        ip_str = str(ipaddress.IPv6Address(raw))
    else:
        raise StunError(f"unsupported address family {family} in STUN attribute")
    ip_obj = ipaddress.ip_address(ip_str)
    if ip_obj.is_unspecified or ip_obj.is_multicast:
        raise StunError(f"unusable mapped IP {ip_str}")
    if port == 0:
        raise StunError("mapped port is 0 (unusable for inbound BT)")
    return ip_str, port


def parse_binding_response(
    data: bytes, expected_transaction_id: bytes
) -> tuple[str, int]:
    """Validate a Binding SuccessResponse and return (mapped_ip, mapped_port).

    Prefers XOR-MAPPED-ADDRESS (0x0020) and falls back to MAPPED-ADDRESS (0x0001).
    """
    if len(expected_transaction_id) != 12:
        raise ValueError("expected_transaction_id must be 12 bytes")
    if len(data) < STUN_HEADER_SIZE:
        raise StunError("response shorter than STUN header")
    msg_type, msg_len, cookie = struct.unpack_from("!HHI", data, 0)
    if msg_type & 0xC000:
        raise StunError(f"invalid STUN message type 0x{msg_type:04x}")
    if msg_len % 4 != 0 or STUN_HEADER_SIZE + msg_len != len(data):
        raise StunError("STUN header length does not match payload size")
    if cookie != STUN_MAGIC_COOKIE:
        raise StunError(f"unexpected STUN magic cookie 0x{cookie:08x}")
    if data[8:20] != expected_transaction_id:
        raise StunError("STUN transaction ID mismatch")
    if msg_type != BINDING_SUCCESS:
        if msg_type == BINDING_ERROR_RESPONSE:
            code, reason = _extract_error_code(data)
            raise StunError(f"STUN Binding error {code}: {reason}")
        raise StunError(f"unexpected STUN message type 0x{msg_type:04x}")

    offset = STUN_HEADER_SIZE
    end = len(data)
    xor_addr: tuple[str, int] | None = None
    mapped_addr: tuple[str, int] | None = None
    while offset < end:
        if offset + 4 > end:
            raise StunError("truncated STUN attribute header")
        atype, alen = struct.unpack_from("!HH", data, offset)
        vstart = offset + 4
        vend = vstart + alen
        if vend > end:
            raise StunError("STUN attribute length exceeds message size")
        value = data[vstart:vend]
        if atype == ATTR_XOR_MAPPED_ADDRESS and xor_addr is None:
            xor_addr = _decode_address_attr(
                value,
                cookie=cookie,
                transaction_id=expected_transaction_id,
                is_xor=True,
            )
        elif atype == ATTR_MAPPED_ADDRESS and mapped_addr is None:
            mapped_addr = _decode_address_attr(
                value,
                cookie=cookie,
                transaction_id=expected_transaction_id,
                is_xor=False,
            )
        next_offset = vstart + ((alen + 3) & ~3)
        if next_offset > end:
            if vend != end:
                raise StunError("truncated STUN attribute padding")
            next_offset = end
        offset = next_offset

    chosen = xor_addr or mapped_addr
    if chosen is None:
        raise StunError("response contains neither XOR-MAPPED-ADDRESS nor MAPPED-ADDRESS")
    return chosen


def _extract_error_code(data: bytes) -> tuple[int | str, str]:
    offset = STUN_HEADER_SIZE
    end = len(data)
    while offset + 4 <= end:
        atype, alen = struct.unpack_from("!HH", data, offset)
        vstart, vend = offset + 4, offset + 4 + alen
        if vend > end:
            break
        if atype == ATTR_ERROR_CODE and alen >= 4:
            value = data[vstart:vend]
            return (value[2] & 0x07) * 100 + value[3], value[4:].decode(
                "utf-8", errors="replace"
            )
        offset = vstart + ((alen + 3) & ~3)
    return "unknown", ""


def probe_tcp_stun(
    server: str | tuple[str, int],
    *,
    source_port: int = 0,
    bind_ip: str | None = None,
    timeout: float = 3.0,
    connect_timeout: float | None = None,
    allow_non_loopback: bool = False,
    transaction_id: bytes | None = None,
    require_remote_close: bool = False,
) -> ProbeResult:
    """Run one TCP STUN Binding probe. Runtime/probe failures return ProbeResult(ok=False)."""
    host, port = parse_server_endpoint(server)
    _ensure_loopback_host(host, allow_non_loopback=allow_non_loopback)
    canonical_host = _canonical_host(host)
    if (
        not isinstance(source_port, int)
        or isinstance(source_port, bool)
        or not (0 <= source_port <= 65535)
    ):
        raise ValueError(f"invalid source_port: {source_port}")
    if bind_ip is not None:
        ipaddress.ip_address(bind_ip)  # validate literal; raises ValueError otherwise
    if timeout <= 0 or (connect_timeout is not None and connect_timeout <= 0):
        raise ValueError("timeouts must be positive")
    conn_timeout = timeout if connect_timeout is None else connect_timeout
    tid = transaction_id if transaction_id is not None else os.urandom(12)
    request = build_binding_request(tid)

    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        return ProbeResult(canonical_host, port, False, error=f"resolve failed: {exc}")

    if bind_ip is not None:
        bind_family = socket.AF_INET6 if ":" in bind_ip else socket.AF_INET
        infos = [info for info in infos if info[0] == bind_family]
        if not infos:
            raise ValueError(f"bind_ip {bind_ip} family does not match server {host}")

    last_error: Exception | None = None
    for family, socktype, proto, _, sockaddr in infos:
        sock = socket.socket(family, socktype, proto)
        try:
            # On Windows SO_REUSEADDR lets a later socket hijack an active listener or
            # bound port, so never set it there. On POSIX allow TIME_WAIT reuse only
            # when the caller explicitly binds a fixed non-zero source_port.
            # SO_REUSEPORT is never set.
            if os.name != "nt" and source_port != 0:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if source_port != 0 or bind_ip is not None:
                local_bind_ip = bind_ip
                if local_bind_ip is None:
                    local_bind_ip = "0.0.0.0" if family == socket.AF_INET else "::"
                sock.bind((local_bind_ip, source_port))
            sock.settimeout(conn_timeout)
            sock.connect(sockaddr)
            local_ip, local_port = sock.getsockname()[:2]
            started = time.monotonic()
            sock.sendall(request)
            response = read_stun_message(sock, timeout=timeout)
            mapped_ip, mapped_port = parse_binding_response(response, tid)
            if require_remote_close:
                sock.settimeout(timeout)
                if sock.recv(1):
                    raise StunError('expected remote FIN after STUN response')
            latency_ms = (time.monotonic() - started) * 1000.0
            return ProbeResult(
                server_host=canonical_host,
                server_port=port,
                ok=True,
                mapped_ip=mapped_ip,
                mapped_port=mapped_port,
                local_ip=local_ip,
                local_port=local_port,
                latency_ms=round(latency_ms, 3),
            )
        except (OSError, StunError) as exc:
            last_error = exc
        finally:
            sock.close()
    return ProbeResult(
        server_host=canonical_host,
        server_port=port,
        ok=False,
        error=(
            f"{type(last_error).__name__}: {last_error}"
            if last_error is not None
            else "no usable address"
        ),
    )


def evaluate_consistency(
    results: list[ProbeResult] | tuple[ProbeResult, ...],
    *,
    min_success: int = 2,
    require_all: bool = False,
    expected_port: int | None = None,
) -> ConsistencyResult:
    """Judge agreement of STUN observations; agreement alone is NOT proof of BT inbound.

    Port rewriting is reported via port_rewritten when expected_port is supplied, but does
    not make consistent mappings inconsistent: a rewritten public port is usable if an
    external verifier proves it reaches qBittorrent's BT listener.
    """
    results = list(results)
    if min_success < 1:
        raise ValueError("min_success must be >= 1")
    if expected_port is not None and not (0 <= expected_port <= 65535):
        raise ValueError(f"invalid expected_port: {expected_port}")

    # Only complete, valid observations count as successes. An ok=True result with
    # missing/invalid IP or unusable port is filtered into failures so it can neither
    # satisfy min_success nor produce a candidate.
    valid_pairs: list[tuple[str, int]] = []
    failures: list[ProbeResult] = []
    incomplete_count = 0
    local_port_set: set[int] = set()
    for r in results:
        pair: tuple[str, int] | None = None
        if r.ok and isinstance(r.mapped_ip, str):
            try:
                ip_obj = ipaddress.ip_address(r.mapped_ip)
            except ValueError:
                ip_obj = None
            if (
                ip_obj is not None
                and not ip_obj.is_unspecified
                and not ip_obj.is_multicast
                and isinstance(r.mapped_port, int)
                and not isinstance(r.mapped_port, bool)
                and 1 <= r.mapped_port <= 65535
            ):
                pair = (str(ip_obj), r.mapped_port)
        if pair is not None:
            valid_pairs.append(pair)
            if isinstance(r.local_port, int) and not isinstance(r.local_port, bool):
                local_port_set.add(r.local_port)
        else:
            failures.append(r)
            if r.ok:
                incomplete_count += 1

    valid_count = len(valid_pairs)
    observed_pairs = sorted(set(valid_pairs))
    observed = [[ip, port] for ip, port in observed_pairs]
    local_ports = sorted(local_port_set)

    base = dict(
        observed=observed,
        ok_count=valid_count,
        total_count=len(results),
        local_ports=local_ports,
        results=results,
    )
    if valid_count < min_success:
        return ConsistencyResult(
            False,
            "insufficient_success",
            f"only {valid_count} complete successful STUN responses (require >= {min_success}; "
            f"incomplete_ok_results={incomplete_count}); "
            f"failures={[r.error for r in failures]}",
            **base,
        )
    if require_all and failures:
        return ConsistencyResult(
            False,
            "partial_failure",
            f"{len(failures)} of {len(results)} STUN probes failed or returned incomplete mappings",
            **base,
        )
    if len(observed_pairs) != 1:
        return ConsistencyResult(
            False,
            "mapping_conflict",
            f"STUN servers reported conflicting mappings: {observed}",
            **base,
        )

    cand_ip, cand_port = observed_pairs[0]
    port_rewritten = expected_port is not None and cand_port != expected_port
    candidate = MappingCandidate(cand_ip, cand_port)
    detail = f"{valid_count}/{len(results)} STUN servers agree on {cand_ip}:{cand_port}"
    if port_rewritten:
        detail += f" (port rewritten from expected {expected_port})"
    return ConsistencyResult(
        True,
        "ok",
        detail,
        candidate=candidate,
        port_rewritten=port_rewritten,
        **base,
    )


def _resolved_endpoint_keys(
    host: str,
    port: int,
    *,
    bind_family: int | None = None,
    allow_non_loopback: bool = False,
) -> list[tuple[str, int]]:
    _ensure_loopback_host(host, allow_non_loopback=allow_non_loopback)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        return [(_canonical_host(host), port)]
    keys: list[tuple[str, int]] = []
    resolved_any = False
    for family, _, _, _, sockaddr in infos:
        try:
            ip_text = str(ipaddress.ip_address(sockaddr[0]))
        except ValueError:
            continue
        resolved_any = True
        if bind_family is not None and family != bind_family:
            continue
        key = (ip_text, port)
        if key not in keys:
            keys.append(key)
    if not resolved_any:
        return [(_canonical_host(host), port)]
    return keys


def probe_mapping(
    servers: list | tuple,
    *,
    source_port: int = 0,
    bind_ip: str | None = None,
    timeout: float = 3.0,
    connect_timeout: float | None = None,
    min_success: int = 2,
    require_all: bool = False,
    expected_port: int | None = None,
    allow_non_loopback: bool = False,
    require_remote_close: bool = False,
) -> ConsistencyResult:
    """Probe unique STUN endpoints sequentially and evaluate candidate consistency.

    Every input item is checked against loopback restrictions first, then resolved
    and filtered to bind_ip's address family (when bind_ip is given). Concrete resolved
    (IP, port) pairs are deduplicated individually so partially overlapping aliases
    never drop unprobed endpoints, and each unique concrete (IP, port) is probed once.
    """
    if not servers:
        raise ValueError("at least one STUN server is required")
    bind_family: int | None = None
    if bind_ip is not None:
        ipaddress.ip_address(bind_ip)
        bind_family = socket.AF_INET6 if ":" in bind_ip else socket.AF_INET

    unique: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()
    for item in servers:
        raw_host, port = parse_server_endpoint(item)
        for ep in _resolved_endpoint_keys(
            raw_host,
            port,
            bind_family=bind_family,
            allow_non_loopback=allow_non_loopback,
        ):
            if ep in seen:
                continue
            seen.add(ep)
            unique.append(ep)
    results = [
        probe_tcp_stun(
            ep,
            source_port=source_port,
            bind_ip=bind_ip,
            timeout=timeout,
            connect_timeout=connect_timeout,
            allow_non_loopback=allow_non_loopback,
            require_remote_close=require_remote_close,
        )
        for ep in unique
    ]
    return evaluate_consistency(
        results,
        min_success=min_success,
        require_all=require_all,
        expected_port=expected_port,
    )

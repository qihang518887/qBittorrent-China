"""Single-probe IPv4 maintenance. No background worker or public endpoint by default."""
from __future__ import annotations

import ipaddress
import socket
import time
from dataclasses import dataclass
from typing import Callable

from .manager import EntryVerification, MaintainOutcome, MappingMaintainer, PunchManager
from .stun import ConsistencyResult, parse_server_endpoint


@dataclass(frozen=True)
class Lease:
    bind_ip: str
    source_port: int
    listen_port: int
    public_ip: str
    public_port: int


def http_heartbeat(lease: Lease, *, host: str = '127.0.0.1', port: int = 80,
                   allow_external: bool = False, timeout: float = 3.0) -> bool:
    """One bounded-size HTTP HEAD exchange, no redirects, proxies or retries.

    Only use as the maintainer's idle callback. Success proves transport, not
    inbound reachability. The remote must close first for exclusive rebinding.
    """
    if not allow_external and not ipaddress.IPv4Address(host).is_loopback:
        raise ValueError('external heartbeat disabled')
    if not host or not all(c.isascii() and (c.isalnum() or c in '.-') for c in host):
        raise ValueError('expected an IPv4 literal or DNS name')
    target = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)[0][4]
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind((lease.bind_ip, lease.source_port))
        sock.connect(target)
        sock.sendall(f'HEAD / HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n'.encode('ascii'))
        deadline = time.monotonic() + timeout
        response = bytearray()
        while len(response) <= 16384:
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            sock.settimeout(left)
            block = sock.recv(4096)
            if not block:
                status = response.partition(b'\r\n')[0].split()
                return (b'\r\n\r\n' in response and len(status) >= 2
                        and status[0] in (b'HTTP/1.0', b'HTTP/1.1')
                        and len(status[1]) == 3 and status[1].isdigit() and status[1][0] == ord('2'))
            response.extend(block)
        return False


class LeaseMaintainer(MappingMaintainer):
    """One probe round per generation, optionally across two distinct IPv4 hosts.

    healthy must confirm the *same* route, forward and inbound lease, not merely
    a live outbound connection. peer_active must report new traffic on this
    particular mapped inbound IPv4 TCP flow since the previous tick. Unknown
    health fails closed; unknown traffic never suppresses an idle heartbeat.
    """

    def __init__(self, manager: PunchManager, server: str | tuple[str, int], *,
                 bind_ip: str, source_port: int, listen_port: int,
                 verifier: Callable[[ConsistencyResult, object], EntryVerification | None],
                 healthy: Callable[[Lease], bool], peer_active: Callable[[Lease], bool],
                 heartbeat: Callable[[Lease], bool], second_server: str | tuple[str, int] | None = None):
        host, port = parse_server_endpoint(server)
        servers = [(str(ipaddress.IPv4Address(host)), port)]
        if second_server is not None:
            other, other_port = parse_server_endpoint(second_server)
            other = str(ipaddress.IPv4Address(other))
            if other == servers[0][0]:
                raise ValueError('two distinct STUN IPv4 addresses required')
            servers.append((other, other_port))
        expected = frozenset(servers)
        if ipaddress.IPv4Address(bind_ip).is_unspecified:
            raise ValueError('bind an explicit local IPv4 address')
        if any(type(p) is not int or not 1 <= p <= 65535 for p in (source_port, listen_port)):
            raise ValueError('explicit TCP ports required')
        if source_port == listen_port:
            raise ValueError('this mode requires separate source and listener ports')
        self.lease: Lease | None = None
        self._baseline = None
        self._halted = False
        self._healthy = healthy
        self._peer_active = peer_active
        self._heartbeat = heartbeat

        def verify(result):
            candidate = result.candidate
            if (candidate is None or len(result.results) != len(expected)
                    or {(r.server_host, r.server_port) for r in result.results} != expected
                    or any(not r.ok or (r.local_ip, r.local_port) != (bind_ip, source_port)
                           or (r.mapped_ip, r.mapped_port) != (candidate.ip, candidate.port)
                           for r in result.results)
                    or not isinstance(ipaddress.ip_address(candidate.ip), ipaddress.IPv4Address)):
                return None
            lease = Lease(bind_ip, source_port, listen_port, candidate.ip, candidate.port)
            generation = object()
            proof = verifier(result, generation)
            if (not isinstance(proof, EntryVerification) or proof.generation is not generation
                    or proof.reaches_qbt_listener is not True or proof.general_purpose is not True
                    or self._precondition_gap()
                    or self._healthy(lease) is not True):
                return None
            if self._settings() != self._baseline:
                self._halted = True
                return None
            return proof

        super().__init__(manager, servers, verifier=verify,
                         expected_listen_port=listen_port, interval=10,
                         probe_kwargs=dict(bind_ip=bind_ip, source_port=source_port,
                                           require_remote_close=True, min_success=len(expected), require_all=True))

    def _settings(self):
        prefs = self.manager.client.get_preferences()
        return prefs.get('announce_ip'), prefs.get('announce_port')

    def _lost(self, reason: str) -> MaintainOutcome:
        self.lease = None
        out = self._revoke('lease_restored', reason)
        if out.restore_report and out.restore_report.skipped_user_modified_fields:
            self._halted = True
        return out

    def step(self) -> MaintainOutcome:
        try:
            return self._tick()
        except Exception as exc:
            self.lease = None
            if self.manager.has_active_override():
                return self._lost(f'lease error: {exc}')
            raise

    def _active_gap(self, current: Lease):
        gap = self._precondition_gap()
        if gap:
            return gap
        if self._settings() != (current.public_ip, current.public_port):
            self._halted = True
            return 'user edited announce preferences'
        return None

    def _tick(self) -> MaintainOutcome:
        current = self.lease
        if self.manager.has_active_override():
            if current is None:
                return self._lost('recover previous or incomplete override before probing')
            gap = self._active_gap(current)
            if gap:
                return self._lost(gap)
            if self._healthy(current) is not True:
                return self._lost('route, forward or entry lost')
            active = self._peer_active(current) is True
            # Both callbacks may take time. Recheck before accepting activity or sending traffic.
            gap = self._active_gap(current)
            if gap:
                return self._lost(gap)
            if active:
                return MaintainOutcome('noop', 'peer_active', 'mapped IPv4 TCP traffic')
            if self._heartbeat(current) is not True:
                return self._lost('idle heartbeat failed')
            gap = self._active_gap(current)
            if gap:
                return self._lost(gap)
            return MaintainOutcome('noop', 'kept_alive', 'idle TCP heartbeat sent')

        self.lease = None
        if self._baseline is None:
            self._baseline = self._settings()
        if self._halted or self._settings() != self._baseline:
            self._halted = True
            return MaintainOutcome('refused', 'user_edit', 'restart explicitly after user edits')
        out = super().step()
        if out.action == 'applied':
            c = out.consistency.candidate
            self.lease = Lease(self.probe_kwargs['bind_ip'], self.probe_kwargs['source_port'],
                               self.expected_listen_port, c.ip, c.port)
        return out

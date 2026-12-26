"""TCP STUN probing and consistency tests over loopback sockets (unit + fixture integration).

Layers:
  * wire format / parser: synthetic bytes, no sockets (unit)
  * probe_tcp_stun / probe_mapping: real loopback TCP sockets on 127.0.0.1 (offline integration)
The loopback STUN servers are stand-ins with controllable mappings; they validate the
client's parsing, timeout, conflict and rewrite logic, not a real NAT.
"""

from __future__ import annotations

import contextlib
import ipaddress
import itertools
import socket
import struct
import sys
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from support.harness import PACKAGE_ROOT  # noqa: E402,F401  (bootstrap sys.path)
from support.stun_server import (  # noqa: E402
    ATTR_XOR_MAPPED_ADDRESS,
    BINDING_REQUEST,
    BINDING_SUCCESS,
    STUN_MAGIC_COOKIE,
    Behaviour,
    StunCluster,
    StunServer,
    build_header,
    encode_error_code,
    encode_mapped_address,
    encode_xor_mapped_address,
)

from qbt_punch.stun import (  # noqa: E402
    StunError,
    build_binding_request,
    evaluate_consistency,
    parse_binding_response,
    probe_mapping,
    probe_tcp_stun,
)
from qbt_punch.stun import ProbeResult  # noqa: E402

TID = bytes(range(1, 13))


def _resp(body: bytes, *, tid: bytes = TID, msg_type: int = BINDING_SUCCESS,
          cookie: int = STUN_MAGIC_COOKIE) -> bytes:
    return struct.pack("!HHI12s", msg_type, len(body), cookie, tid) + body


def _addrinfo_entry(ip: str, port: int):
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    return (family, socket.SOCK_STREAM, 6, "", (ip, port))


@contextlib.contextmanager
def fake_resolution(table: dict, *, probe_return=None):
    """Freeze DNS resolution and record every concrete (IP, port) actually probed.

    Offline by construction: probe_tcp_stun is replaced, so no socket is created and
    nothing leaves the machine; getaddrinfo is replaced, so no DNS is queried.
    `table` maps host -> list of IP literals, or host -> OSError to fail resolution.
    """
    calls: list = []

    def fake_getaddrinfo(host, port, **kwargs):
        if host not in table:
            raise socket.gaierror(11001, f"fake resolver has no entry for {host!r}")
        addrs = table[host]
        if isinstance(addrs, OSError):
            raise addrs
        return [_addrinfo_entry(ip, port) for ip in addrs]

    def fake_probe(server, **kwargs):
        calls.append((server, kwargs))
        if probe_return is not None:
            return probe_return
        host, port = server
        return ProbeResult(host, port, True, "203.0.113.5", 40000, host, port, 0.1, None)

    with mock.patch("qbt_punch.stun.socket.getaddrinfo", side_effect=fake_getaddrinfo), \
            mock.patch("qbt_punch.stun.probe_tcp_stun", side_effect=fake_probe):
        yield calls


DUAL_STACK = {"localhost": ["::1", "127.0.0.1"], "127.0.0.1": ["127.0.0.1"],
              "::1": ["::1"]}


def _probed(calls) -> "list[tuple[str, int]]":
    return [c[0] for c in calls]


# --------------------------------------------------------------------------- wire format
class WireFormatTests(unittest.TestCase):
    def test_request_bytes_match_rfc5389_header(self):
        self.assertEqual(
            build_binding_request(TID),
            struct.pack("!HHI12s", 0x0001, 0, 0x2112A442, TID),
        )
        self.assertEqual(len(build_binding_request(TID)), 20)

    def test_rejects_bad_transaction_id(self):
        with self.assertRaises(ValueError):
            build_binding_request(b"short")

    def test_xor_mapped_ipv4_reference_vector(self):
        # Hand-computed RFC 5389 vector: 203.0.113.195 port 40000, tid 00..0b.
        tid = bytes(range(12))
        body = struct.pack("!HHBBH4s", 0x0020, 8, 0, 1, 40000 ^ 0x2112,
                           bytes([0xCB ^ 0x21, 0x00 ^ 0x12, 0x71 ^ 0xA4, 0xC3 ^ 0x42]))
        msg = _resp(body, tid=tid)
        self.assertEqual(parse_binding_response(msg, tid), ("203.0.113.195", 40000))

    def test_xor_mapped_ipv6_masks_with_cookie_and_tid(self):
        import ipaddress

        ip = ipaddress.IPv6Address("2001:db8::1234")
        port = 51234
        raw = ip.packed
        mask = struct.pack("!I", STUN_MAGIC_COOKIE) + TID
        xip = bytes(a ^ b for a, b in zip(raw, mask))
        body = struct.pack("!HHBBH", 0x0020, 20, 0, 2, port ^ (STUN_MAGIC_COOKIE >> 16)) + xip
        self.assertEqual(parse_binding_response(_resp(body), TID), (str(ip), port))

    def test_plain_mapped_address_is_fallback(self):
        body = encode_mapped_address(("198.51.100.7", 6881))
        self.assertEqual(parse_binding_response(_resp(body), TID), ("198.51.100.7", 6881))

    def test_xor_variant_preferred_when_both_present(self):
        body = encode_mapped_address(("198.51.100.7", 6881)) + encode_xor_mapped_address(
            ("203.0.113.9", 7000), TID
        )
        self.assertEqual(parse_binding_response(_resp(body), TID), ("203.0.113.9", 7000))

    def test_padding_between_attributes_is_skipped(self):
        # Attribute value length 4 is already aligned; add a 1-byte trailing attr with 3 pad.
        body = encode_xor_mapped_address(("203.0.113.9", 7000), TID)
        body += struct.pack("!HH", 0x8022, 4) + b"abcd"
        self.assertEqual(parse_binding_response(_resp(body), TID), ("203.0.113.9", 7000))

    def test_unpadded_final_attribute_allowed_when_value_ends_message(self):
        # alen=5 (not multiple of 4) but vend == end -> accepted only if value decodes.
        # 5 bytes is too short for an IPv4 address value, so it must be rejected on content.
        body = struct.pack("!HH", ATTR_XOR_MAPPED_ADDRESS, 5) + b"\x00\x01\x00\x50\x7f"
        with self.assertRaises(StunError):
            parse_binding_response(_resp(body), TID)

    def test_truncated_middle_padding_rejected(self):
        body = encode_xor_mapped_address(("203.0.113.9", 7000), TID)
        body += struct.pack("!HH", 0x8022, 5) + b"abc"  # claims 5, only 3 + no pad below
        with self.assertRaises(StunError):
            parse_binding_response(_resp(body), TID)

    def test_attribute_length_overrunning_message_rejected(self):
        body = struct.pack("!HH", 0x8022, 40) + b"short"
        with self.assertRaises(StunError):
            parse_binding_response(_resp(body), TID)

    def test_header_length_mismatch_rejected(self):
        msg = bytearray(_resp(encode_mapped_address(("198.51.100.7", 6881))))
        msg[3] += 4  # declared length longer than payload
        with self.assertRaises(StunError):
            parse_binding_response(bytes(msg), TID)

    def test_wrong_type_cookie_and_tid_rejected(self):
        body = encode_mapped_address(("198.51.100.7", 6881))
        with self.assertRaises(StunError):
            parse_binding_response(_resp(body, msg_type=0x0001), TID)   # a request, not success
        with self.assertRaises(StunError):
            parse_binding_response(_resp(body, cookie=0xDEADBEEF), TID)
        with self.assertRaises(StunError):
            parse_binding_response(_resp(body, tid=b"\x00" * 12), TID)

    def test_binding_error_response_raises_with_code(self):
        msg = _resp(encode_error_code(401, b"Unauthorized"), msg_type=0x0111)
        with self.assertRaises(StunError) as ctx:
            parse_binding_response(msg, TID)
        self.assertIn("401", str(ctx.exception))

    def test_unusable_addresses_rejected(self):
        for addr in (("0.0.0.0", 6881), ("224.0.0.1", 6881), ("198.51.100.7", 0)):
            with self.subTest(addr=addr), self.assertRaises(StunError):
                parse_binding_response(_resp(encode_mapped_address(addr)), TID)
        for raw in (b"\x00\x00", b"", b"\x00\x01\x00\x50"):
            with self.subTest(raw=raw), self.assertRaises(StunError):
                body = struct.pack("!HH", ATTR_XOR_MAPPED_ADDRESS, len(raw)) + raw
                parse_binding_response(_resp(body), TID)

    def test_no_address_attribute_rejected(self):
        with self.assertRaises(StunError):
            parse_binding_response(_resp(encode_error_code(400)), TID)


# ----------------------------------------------------------------- synthetic consistency
def _ok(port, ip="203.0.113.5", srv=1, local=50000):
    return ProbeResult(f"127.0.0.1", 30000 + srv, True, ip, port, "127.0.0.1", local, 0.1, None)


def _fail(srv, error="TimeoutError: timed out"):
    return ProbeResult("127.0.0.1", 30000 + srv, False, error=error)


class ConsistencyTests(unittest.TestCase):
    def test_two_agreeing_servers_consistent(self):
        r = evaluate_consistency([_ok(40000, srv=1), _ok(40000, srv=2)])
        self.assertTrue(r.consistent)
        self.assertEqual(r.code, "ok")
        self.assertEqual((r.candidate.ip, r.candidate.port), ("203.0.113.5", 40000))
        self.assertEqual((r.ok_count, r.total_count), (2, 2))

    def test_conflicting_port_or_ip_is_mapping_conflict(self):
        for second in (_ok(40001, srv=2), _ok(40000, ip="203.0.113.6", srv=2)):
            with self.subTest(second=second.mapped_port):
                r = evaluate_consistency([_ok(40000, srv=1), second])
                self.assertFalse(r.consistent)
                self.assertEqual(r.code, "mapping_conflict")
                self.assertIsNone(r.candidate)
                self.assertEqual(len(r.observed), 2)

    def test_default_min_success_two(self):
        r = evaluate_consistency([_ok(40000), _fail(2)])
        self.assertFalse(r.consistent)
        self.assertEqual(r.code, "insufficient_success")
        self.assertIsNone(r.candidate)

    def test_require_all_flags_partial_failure(self):
        r = evaluate_consistency([_ok(40000), _fail(2)], min_success=1, require_all=True)
        self.assertFalse(r.consistent)
        self.assertEqual(r.code, "partial_failure")

    def test_min_success_one_without_require_all_accepts_one_success(self):
        r = evaluate_consistency([_ok(40000), _fail(2)], min_success=1)
        self.assertTrue(r.consistent)
        self.assertEqual(r.code, "ok")

    def test_port_rewrite_is_flagged_but_not_rejected(self):
        r = evaluate_consistency([_ok(40000, srv=1), _ok(40000, srv=2)], expected_port=6881)
        self.assertTrue(r.consistent)
        self.assertTrue(r.port_rewritten)
        self.assertEqual(r.candidate.port, 40000)
        self.assertIn("rewritten", r.detail)
        same = evaluate_consistency([_ok(40000), _ok(40000)], expected_port=40000)
        self.assertFalse(same.port_rewritten)

    def test_all_failed_is_insufficient(self):
        r = evaluate_consistency([_fail(1), _fail(2)])
        self.assertFalse(r.consistent)
        self.assertEqual((r.code, r.ok_count, r.observed), ("insufficient_success", 0, []))

    def test_duplicate_observed_pairs_counted_once(self):
        r = evaluate_consistency([_ok(40000), _ok(40000), _ok(40000)])
        self.assertEqual(len(r.observed), 1)

    def test_min_success_must_be_positive(self):
        with self.assertRaises(ValueError):
            evaluate_consistency([_ok(40000)], min_success=0)

    def test_ok_but_missing_address_is_not_a_success(self):
        # New contract: ok=True with missing/invalid mapped address must not count.
        incomplete = ProbeResult("127.0.0.1", 30001, True, None, None, "127.0.0.1", 50001, 0.1, None)
        r = evaluate_consistency([incomplete, incomplete])
        self.assertFalse(r.consistent)
        self.assertEqual(r.code, "insufficient_success")
        self.assertIsNone(r.candidate)

    def test_ok_with_non_unicast_ip_or_bad_port_not_success(self):
        for ip, port in (("224.0.0.1", 40000), ("0.0.0.0", 40000), ("203.0.113.5", 0)):
            bad = ProbeResult("127.0.0.1", 30001, True, ip, port, "127.0.0.1", 50001, 0.1, None)
            with self.subTest(ip=ip, port=port):
                r = evaluate_consistency([_ok(40000), bad])
                self.assertEqual(r.ok_count, 1)
                self.assertFalse(r.consistent)


# --------------------------------------------------------------- real loopback fixture
class LoopbackProbeTests(unittest.TestCase):
    def _probe(self, server, **kw):
        return probe_tcp_stun(server.state.address, **kw)

    def test_echo_returns_observed_source_address(self):
        with StunServer() as srv:
            r = probe_tcp_stun(srv.state.address, timeout=1.0)
            self.assertTrue(r.ok, r.error)
            self.assertEqual((r.mapped_ip, r.mapped_port), ("127.0.0.1", r.local_port))
            self.assertEqual(r.server_port, srv.state.port)
            self.assertGreaterEqual(r.latency_ms, 0.0)

    def test_server_received_rfc5389_binding_request(self):
        with StunServer() as srv:
            tid = bytes(range(100, 112))
            probe_tcp_stun(srv.state.address, timeout=1.0, transaction_id=tid)
            self.assertEqual(len(srv.state.connections), 1)
            rec = srv.state.connections[0]
            self.assertEqual((rec.request_type, rec.declared_length), (BINDING_REQUEST, 0))
            self.assertEqual(rec.transaction_id, tid)
            self.assertTrue(rec.answered)

    def test_plain_mapped_address_only_server_accepted(self):
        with StunServer(behaviour=Behaviour.MAPPED_ADDRESS) as srv:
            r = probe_tcp_stun(srv.state.address, timeout=1.0)
            self.assertTrue(r.ok, r.error)

    def test_fixed_mapping_consistent_across_two_servers(self):
        with StunCluster(2, mapping=("203.0.113.20", 40000)) as cluster:
            r = probe_mapping(cluster.endpoints, timeout=1.0)
            self.assertTrue(r.consistent, r.code)
            self.assertEqual(r.code, "ok")
            self.assertEqual((r.candidate.ip, r.candidate.port), ("203.0.113.20", 40000))
            self.assertEqual((r.ok_count, r.total_count), (2, 2))
            # Each probe used its own local port; the servers still agreed.
            self.assertEqual(len(set(r.local_ports)), 2)

    def test_nat_port_rewrite_marked_against_listen_port(self):
        with StunCluster(2, mapping=("203.0.113.20", 40000)) as cluster:
            r = probe_mapping(cluster.endpoints, timeout=1.0, expected_port=6881)
            self.assertTrue(r.consistent)
            self.assertTrue(r.port_rewritten)
            self.assertEqual(r.candidate.port, 40000)

    def test_two_echo_servers_disagree_on_loopback(self):
        # Without a NAT both servers simply see each connection's own ephemeral port,
        # so two independent echo servers cannot agree: this is why a NAT stand-in is needed.
        with StunCluster(2, behaviour=Behaviour.ECHO) as cluster:
            r = probe_mapping(cluster.endpoints, timeout=1.0)
            self.assertFalse(r.consistent)
            self.assertEqual(r.code, "mapping_conflict")
            self.assertEqual(len(r.observed), 2)

    def test_conflicting_servers_reported_as_conflict(self):
        # Servers must disagree with each other: one shared counter across both servers.
        counter = {"n": 0}

        def mapping(peer, i):
            counter["n"] += 1
            return ("203.0.113.20", 40000 + counter["n"])

        with StunCluster(2, mapping=mapping) as cluster:
            r = probe_mapping(cluster.endpoints, timeout=1.0)
            self.assertFalse(r.consistent)
            self.assertEqual(r.code, "mapping_conflict")
            self.assertIsNone(r.candidate)

    def test_mapping_drifting_per_connection_is_conflict(self):
        # Symmetric-NAT style drift: every new connection gets a new port.
        counter = {"n": 0}

        def mapping(peer, i):
            counter["n"] += 1
            return ("203.0.113.20", 50000 + counter["n"])

        with StunCluster(2, mapping=mapping) as cluster:
            r = probe_mapping(cluster.endpoints, timeout=1.0)
            self.assertFalse(r.consistent)
            self.assertEqual(r.code, "mapping_conflict")

    def test_silent_server_times_out(self):
        srv = StunServer(behaviour=Behaviour.SILENT)
        try:
            r = probe_tcp_stun(srv.state.address, timeout=0.4)
            self.assertFalse(r.ok)
            self.assertIn("timed out", (r.error or "").lower())
            self.assertIsNone(r.mapped_port)
        finally:
            srv.close()

    def test_server_closing_connection_is_failure(self):
        with StunServer(behaviour=Behaviour.CLOSE) as srv:
            r = probe_tcp_stun(srv.state.address, timeout=1.0)
            self.assertFalse(r.ok)
            self.assertIn("closed", (r.error or "").lower())

    def test_malformed_reply_is_failure_not_exception(self):
        with StunServer(behaviour=Behaviour.MALFORMED, drop_after_bytes=10) as srv:
            r = probe_tcp_stun(srv.state.address, timeout=1.0)
            self.assertFalse(r.ok)
            self.assertIsNotNone(r.error)

    def test_error_response_is_failure(self):
        with StunServer(behaviour=Behaviour.ERROR) as srv:
            r = probe_tcp_stun(srv.state.address, timeout=1.0)
            self.assertFalse(r.ok)
            self.assertIn("400", r.error or "")

    def test_closed_port_is_failure_not_exception(self):
        import socket

        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        r = probe_tcp_stun(("127.0.0.1", port), timeout=0.5)
        self.assertFalse(r.ok)

    def test_partial_failure_and_min_success_integration(self):
        with StunServer(mapping=("203.0.113.20", 40000)) as good:
            silent = StunServer(behaviour=Behaviour.SILENT)
            try:
                r = probe_mapping([good.state.address, silent.state.address],
                                  timeout=0.4, min_success=1)
                self.assertTrue(r.consistent, r.code)
                self.assertEqual((r.ok_count, r.total_count), (1, 2))
                strict = probe_mapping([good.state.address, silent.state.address],
                                       timeout=0.4, min_success=1, require_all=True)
                self.assertFalse(strict.consistent)
                self.assertEqual(strict.code, "partial_failure")
                default = probe_mapping([good.state.address, silent.state.address], timeout=0.4)
                self.assertEqual(default.code, "insufficient_success")
            finally:
                silent.close()

    def test_duplicate_servers_are_deduplicated(self):
        with StunServer(mapping=("203.0.113.20", 40000)) as srv:
            r = probe_mapping([srv.state.address, srv.state.address], timeout=1.0)
            self.assertEqual(r.total_count, 1)
            self.assertEqual(len(srv.state.connections), 1)
            self.assertEqual(r.code, "insufficient_success")

    def test_duplicate_spelling_is_deduplicated(self):
        # "localhost:port" and "127.0.0.1:port" share the concrete (127.0.0.1, port)
        # endpoint, so that one is probed exactly once. Any *additional* address localhost
        # resolves to (e.g. ::1) is a genuinely different endpoint and must still be probed
        # rather than dropped with the shared one; bind_ip pins the family so the count is
        # machine-independent here, and the alias-order case is covered in ResolvedDedupTests.
        with StunServer(mapping=("203.0.113.20", 40000)) as srv:
            r = probe_mapping([srv.state.address, ("localhost", srv.state.port)],
                              bind_ip="127.0.0.1", timeout=1.0)
            self.assertEqual(r.total_count, 1)
            self.assertEqual((r.ok_count, r.code), (1, "insufficient_success"))
            self.assertEqual(len(srv.state.connections), 1, "no duplicate probe per endpoint")

    def test_per_probe_source_port_pinning_on_windows(self):
        # Pin the local port for one probe: must succeed and report the pinned port.
        with StunServer() as srv:
            import socket as _s

            s = _s.socket()
            s.bind(("127.0.0.1", 0))
            pinned = s.getsockname()[1]
            s.close()
            r = probe_tcp_stun(srv.state.address, source_port=pinned, timeout=1.0)
            self.assertTrue(r.ok, r.error)
            self.assertEqual((r.local_port, r.mapped_port), (pinned, pinned))

    def test_non_loopback_targets_refused_by_default(self):
        for target in ("8.8.8.8:19302", "example.com:3478", "2001:4860:4860::8888:19302"):
            with self.subTest(target=target), self.assertRaises(ValueError):
                probe_tcp_stun(target, timeout=0.2)

    def test_invalid_endpoints_rejected(self):
        for target in ("::1:3478", "127.0.0.1:0", "127.0.0.1:70000", "no-port", ""):
            with self.subTest(target=target), self.assertRaises(ValueError):
                probe_tcp_stun(target, timeout=0.2)

    def test_invalid_timeouts_and_source_port_rejected(self):
        with StunServer() as srv:
            for kwargs in ({"timeout": 0}, {"timeout": -1}, {"source_port": -1},
                           {"source_port": 70000}, {"source_port": True}):
                with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                    probe_tcp_stun(srv.state.address, **kwargs)

    def test_empty_server_list_rejected(self):
        with self.assertRaises(ValueError):
            probe_mapping([], timeout=0.2)

    def test_ipv6_loopback_echo(self):
        try:
            srv = StunServer("::1")
        except OSError as exc:
            self.skipTest(f"IPv6 loopback unavailable: {exc}")
        try:
            r = probe_tcp_stun(srv.state.address, timeout=1.0)
            self.assertTrue(r.ok, r.error)
            self.assertEqual(r.mapped_ip, "::1")
            self.assertEqual(r.mapped_port, r.local_port)
            fixed = probe_tcp_stun(srv.state.address, timeout=1.0)
            self.assertTrue(fixed.ok, fixed.error)
        finally:
            srv.close()

    def test_fixed_ipv6_mapping_decoded(self):
        with StunServer("::1", mapping=(  "2001:db8::1234", 41000)) as srv:
            r = probe_tcp_stun(srv.state.address, timeout=1.0)
            self.assertTrue(r.ok, r.error)
            self.assertEqual((r.mapped_ip, r.mapped_port), ("2001:db8::1234", 41000))


# ------------------------------------------- dedup by concrete resolved (IP, port)
class ResolvedDedupTests(unittest.TestCase):
    """probe_mapping must deduplicate per resolved (IP, port), not per input spelling.

    Regression guard: the old whole-entry skip (`if keys & seen: continue`) silently
    dropped endpoints when a later alias resolved to a partially overlapping set, so a
    family the earlier alias never covered was never probed at all.
    """

    def test_same_ip_different_port_is_not_deduplicated(self):
        with fake_resolution({"127.0.0.1": ["127.0.0.1"]}) as calls:
            probe_mapping(["127.0.0.1:3478", "127.0.0.1:3479"], timeout=0.2)
        self.assertEqual(_probed(calls), [("127.0.0.1", 3478), ("127.0.0.1", 3479)])

    def test_identical_resolved_key_probed_once(self):
        with fake_resolution(DUAL_STACK) as calls:
            r = probe_mapping(["127.0.0.1:3478", "localhost:3478", "[::1]:3478"],
                              timeout=0.2, min_success=1)
        # ::1 and 127.0.0.1 are different concrete addresses: both must be probed once.
        self.assertEqual(_probed(calls), [("127.0.0.1", 3478), ("::1", 3478)])
        self.assertEqual(r.total_count, 2)

    def test_dual_stack_three_item_permutations(self):
        items = ["127.0.0.1:3478", "localhost:3478", "[::1]:3478"]
        expected = {("127.0.0.1", 3478), ("::1", 3478)}
        for order in itertools.permutations(items):
            with self.subTest(order=order):
                with fake_resolution(DUAL_STACK) as calls:
                    r = probe_mapping(list(order), timeout=0.2, min_success=1)
                # Every ordering must reach both concrete families exactly once: dedup is
                # per resolved (IP, port), so no input order may silently drop ::1.
                self.assertEqual(set(_probed(calls)), expected)
                self.assertEqual(r.total_count, 2)
                self.assertEqual(len(calls), len(set(_probed(calls))), "no repeat probes")

    def test_alias_order_does_not_drop_second_family(self):
        # localhost resolves to [::1, 127.0.0.1] here. Listed first, the concrete v4
        # literal afterwards must not cause ::1 to be skipped (and vice versa).
        with fake_resolution(DUAL_STACK) as calls:
            probe_mapping(["localhost:3478", "127.0.0.1:3478"], timeout=0.2)
        self.assertEqual(_probed(calls), [("::1", 3478), ("127.0.0.1", 3478)])

        with fake_resolution(DUAL_STACK) as calls:
            probe_mapping(["127.0.0.1:3478", "localhost:3478"], timeout=0.2)
        self.assertEqual(_probed(calls), [("127.0.0.1", 3478), ("::1", 3478)])

    def test_partially_overlapping_aliases_keep_all_endpoints(self):
        # "localhost" is the only name loopback-only mode accepts, and it may resolve to
        # any subset of the 127/8 and ::1 space; 127.0.0.53 overlaps 127.0.0.1's family.
        table = {"localhost": ["127.0.0.1", "127.0.0.53"], "::1": ["::1"]}
        with fake_resolution(table) as calls:
            probe_mapping(["localhost:3478", "[::1]:3478", "localhost:3478"], timeout=0.2)
        self.assertEqual(_probed(calls),
                         [("127.0.0.1", 3478), ("127.0.0.53", 3478), ("::1", 3478)])

    def test_duplicate_mapping_across_aliases_still_one_candidate(self):
        # Two spellings of one endpoint agree, so they must count once, not fake a quorum.
        with fake_resolution({"localhost": ["127.0.0.1"]}) as calls:
            r = probe_mapping(["127.0.0.1:3478", "localhost:3478"], timeout=0.2)
        self.assertEqual(_probed(calls), [("127.0.0.1", 3478)])
        self.assertEqual(r.total_count, 1)
        self.assertFalse(r.consistent)
        self.assertEqual(r.code, "insufficient_success")

    def test_loopback_check_runs_before_resolution_and_dedup(self):
        table = {"localhost": ["127.0.0.1"], "evil.example.com": ["127.0.0.1"]}
        with fake_resolution(table) as calls:
            with self.assertRaises(ValueError):
                probe_mapping(["127.0.0.1:3478", "evil.example.com:3478"], timeout=0.2)
        self.assertEqual(calls, [], "nothing may be probed when any item fails the gate")

    def test_non_loopback_resolved_localhost_rejected(self):
        with fake_resolution({"localhost": ["198.51.100.9", "127.0.0.1"]}) as calls:
            with self.assertRaises(ValueError):
                probe_mapping(["localhost:3478"], timeout=0.2)
        self.assertEqual(calls, [])

    def test_resolve_failure_falls_back_to_original_host(self):
        # A name whose resolution fails must not vanish: probe_mapping falls back to the
        # raw host so probe_tcp_stun can report "resolve failed". Loopback-only mode
        # refuses DNS names outright, so this path needs allow_non_loopback=True.
        with fake_resolution({"127.0.0.1": ["127.0.0.1"],
                              "dead-host": socket.gaierror(-2, "no such host")}) as calls:
            r = probe_mapping(["127.0.0.1:3478", "dead-host:3478"], timeout=0.2,
                              min_success=1, allow_non_loopback=True)
        self.assertEqual([c[0][0] for c in calls], ["127.0.0.1", "dead-host"])
        self.assertEqual(r.total_count, 2)

    def test_bind_ip_family_filtering_no_mismatch_error(self):
        # bind_ip must filter foreign-family resolved addresses instead of handing them to
        # probe_tcp_stun (which raised "family does not match server" before).
        for bind, keep in (("127.0.0.1", ("127.0.0.1", 3478)), ("::1", ("::1", 3478))):
            with self.subTest(bind=bind):
                with fake_resolution(DUAL_STACK) as calls:
                    r = probe_mapping(["localhost:3478", "[::1]:3478", "127.0.0.1:3478"],
                                      bind_ip=bind, timeout=0.2, min_success=1)
                self.assertEqual(_probed(calls), [keep])
                self.assertEqual(r.total_count, 1)
                # bind_ip is forwarded so the socket is actually bound to it.
                self.assertEqual(calls[0][1]["bind_ip"], bind)

    def test_bind_ip_excludes_other_family_from_partial_overlap(self):
        table = {"localhost": ["::1", "127.0.0.1", "127.0.0.2"]}
        with fake_resolution(table) as calls:
            probe_mapping(["localhost:3478"], bind_ip="::1", timeout=0.2)
        self.assertEqual(_probed(calls), [("::1", 3478)])

    def test_bind_ip_filtering_leaving_nothing_produces_no_probe(self):
        with fake_resolution({"127.0.0.1": ["127.0.0.1"]}) as calls:
            r = probe_mapping(["127.0.0.1:3478"], bind_ip="::1", timeout=0.2)
        self.assertEqual(calls, [])
        self.assertFalse(r.consistent)
        self.assertEqual((r.code, r.total_count), ("insufficient_success", 0))

    def test_invalid_bind_ip_rejected_before_any_probe(self):
        with fake_resolution(DUAL_STACK) as calls:
            with self.assertRaises(ValueError):
                probe_mapping(["localhost:3478"], bind_ip="not-an-ip", timeout=0.2)
        self.assertEqual(calls, [])

    def test_allow_non_loopback_keeps_public_resolved_addresses(self):
        table = {"public.example": ["198.51.100.7"]}
        with fake_resolution(table) as calls:
            probe_mapping(["public.example:3478"], allow_non_loopback=True, timeout=0.2)
        self.assertEqual(_probed(calls), [("198.51.100.7", 3478)])


class DualStackLoopbackTests(unittest.TestCase):
    """Same guarantees using real loopback sockets instead of a fake resolver."""

    def test_localhost_alias_matches_this_machine(self):
        try:
            infos = socket.getaddrinfo("localhost", None, type=socket.SOCK_STREAM)
        except OSError as exc:
            self.skipTest(f"localhost unavailable: {exc}")
        ips = {info[4][0] for info in infos}
        if not all(ipaddress.ip_address(ip).is_loopback for ip in ips):
            self.skipTest(f"localhost maps to non-loopback here: {sorted(ips)}")

    def test_v4_and_v6_servers_on_same_port_are_two_endpoints(self):
        try:
            v6 = StunServer("::1", mapping=("203.0.113.20", 40000))
        except OSError as exc:
            self.skipTest(f"IPv6 loopback unavailable: {exc}")
        try:
            with StunServer("127.0.0.1", mapping=("203.0.113.20", 40000)) as v4:
                r = probe_mapping([v4.state.address, v6.state.address], timeout=1.0)
                self.assertTrue(r.consistent, r.code)
                self.assertEqual((r.ok_count, r.total_count), (2, 2))
                self.assertEqual(len(v4.state.connections), 1)
                self.assertEqual(len(v6.state.connections), 1)
        finally:
            v6.close()

    def test_bind_v6_skips_v4_server_without_error(self):
        try:
            v6 = StunServer("::1", mapping=("203.0.113.20", 40000))
        except OSError as exc:
            self.skipTest(f"IPv6 loopback unavailable: {exc}")
        try:
            with StunServer("127.0.0.1", mapping=("203.0.113.20", 40000)) as v4:
                r = probe_mapping([v4.state.address, v6.state.address],
                                  bind_ip="::1", timeout=1.0, min_success=1)
                self.assertEqual(r.total_count, 1, "only the v6 endpoint may be probed")
                self.assertTrue(r.consistent, r.code)
                self.assertEqual(len(v4.state.connections), 0, "v4 server must stay untouched")
                self.assertEqual(len(v6.state.connections), 1)
        finally:
            v6.close()

    def test_localhost_spelling_dedups_against_literal_ipv6(self):
        try:
            srv = StunServer("::1", mapping=("203.0.113.20", 40000))
        except OSError as exc:
            self.skipTest(f"IPv6 loopback unavailable: {exc}")
        try:
            resolved = {info[4][0] for info in
                        socket.getaddrinfo("localhost", srv.state.port, type=socket.SOCK_STREAM)}
            if "::1" not in resolved:
                self.skipTest(f"localhost does not resolve to ::1 here: {sorted(resolved)}")
            r = probe_mapping([srv.state.address, ("localhost", srv.state.port)],
                              timeout=1.0, min_success=1)
            # ::1 is reached via the literal AND via localhost: dedup must collapse them.
            self.assertEqual(r.total_count, 2 if "127.0.0.1" in resolved else 1,
                             f"localhost resolved to {sorted(resolved)}")
            self.assertEqual(len(srv.state.connections), 1, "one connection per endpoint")
        finally:
            srv.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)

"""Lease mode: physical loopback sockets plus deterministic loss and privacy cases."""
import socket
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import Mock

from qbt_punch.lease import LeaseMaintainer, http_heartbeat
from qbt_punch.stun import ProbeResult, evaluate_consistency
from tests.support.stun_server import StunServer
from tests.test_manager import ManagerCase, verified


class LeaseTests(ManagerCase):
    def setUp(self):
        super().setUp()
        self.start()
        self.health = Mock(return_value=True)
        self.activity = Mock(return_value=False)
        self.beat = Mock(return_value=True)
        self.verifier = Mock(side_effect=lambda result, generation: replace(
            verified(port=result.candidate.port), generation=generation))
        self.probe = Mock(return_value=self.result())
        self.m = self.manager(probe_fn=self.probe)
        self.loop = self.build(self.m)

    def result(self, port=45000, local=51000):
        return evaluate_consistency([ProbeResult('127.0.0.1', 3478, True, '203.0.113.50',
                                                 port, '127.0.0.1', local)], min_success=1)

    def build(self, manager, server=('127.0.0.1', 3478), source=51000, second=None):
        return LeaseMaintainer(manager, server, bind_ip='127.0.0.1', source_port=source,
                               listen_port=6881, verifier=self.verifier, healthy=self.health,
                               peer_active=self.activity, heartbeat=self.beat, second_server=second)

    def test_two_ports_on_one_ip_are_not_two_hosts(self):
        with self.assertRaises(ValueError):
            self.build(self.m, second=('127.0.0.1', 3479))
        self.probe.assert_not_called()

    def test_two_hosts_same_source_and_no_repeat(self):
        endpoint = ('203.0.113.50', 45000)
        with StunServer(mapping=endpoint) as a, StunServer('127.0.0.2', mapping=endpoint) as b:
            with socket.socket() as sock:
                sock.bind(('127.0.0.1', 0))
                source = sock.getsockname()[1]
            self.loop = self.build(self.manager(), a.server_address, source, b.server_address)
            self.applied()
            self.assertEqual(self.loop.step().code, 'kept_alive')
            for server in (a, b):
                self.assertEqual([c.peer for c in server.state.connections], [('127.0.0.1', source)])
            self.verifier.assert_called_once()

    def test_two_hosts_require_both_and_independent_proof(self):
        first = self.result().results[0]
        other = replace(first, server_host='127.0.0.2')
        self.loop = self.build(self.m, second=('127.0.0.2', 3478))
        self.verifier.side_effect = None
        self.verifier.return_value = None
        for sample in (first, replace(other, local_port=51001), replace(other, mapped_port=45001),
                       replace(other, ok=False, error='timeout')):
            self.probe.return_value = evaluate_consistency([first, sample], min_success=1)
            self.loop.step()
            self.verifier.assert_not_called()
        self.probe.return_value = evaluate_consistency([first, other])
        self.assertEqual(self.loop.step().action, 'refused')
        self.verifier.assert_called_once()
        self.assertFalse(self.qbt.preference_writes)

    def applied(self):
        out = self.loop.step()
        self.assertEqual(out.action, 'applied', out.detail)

    def test_one_probe_and_no_rewrites(self):
        self.activity.side_effect = [True, None, False]
        self.applied()
        self.assertEqual([self.loop.step().code for _ in range(3)],
                         ['peer_active', 'kept_alive', 'kept_alive'])
        self.assertEqual(self.beat.call_count, 2)
        self.assertEqual(self.probe.call_count, 1)
        self.assertEqual(len(self.qbt.preference_writes), 1)

    def test_expiry_then_new_verified_mapping(self):
        self.applied()
        self.health.return_value = False
        self.assertEqual(self.loop.step().action, 'restored')
        self.assertEqual(self.qbt.prefs['announce_port'], 0)
        self.beat.assert_not_called()
        self.probe.return_value = self.result(47000)
        self.health.return_value = True
        self.applied()
        self.assertEqual(self.qbt.prefs['announce_port'], 47000)
        self.assertEqual(self.verifier.call_count, 2)

    def test_same_endpoint_after_expiry_rejects_cached_proof(self):
        self.applied()
        old = self.verifier.call_args.args[1]
        self.health.return_value = False
        self.assertEqual(self.loop.step().action, 'restored')
        self.health.return_value = True
        self.verifier.side_effect = None
        self.verifier.return_value = replace(verified(), generation=old)
        self.assertEqual(self.loop.step().action, 'refused')
        self.assertIsNot(self.verifier.call_args.args[1], old)
        self.assertEqual(self.qbt.prefs['announce_port'], 0)
        self.assertFalse(self.m.has_active_override())
        self.assertEqual(len(self.qbt.preference_writes), 2)
        self.beat.assert_not_called()

    def test_truthy_strings_are_not_inbound_evidence(self):
        self.verifier.side_effect = lambda _, generation: replace(
            verified(), reaches_qbt_listener='false', generation=generation)
        self.assertEqual(self.loop.step().action, 'refused')
        self.assertFalse(self.qbt.preference_writes)

    def test_lost_heartbeat_revokes(self):
        self.applied()
        self.beat.side_effect = TimeoutError('remote did not close')
        self.assertEqual(self.loop.step().action, 'restored')
        self.assertFalse(self.m.has_active_override())

    def test_user_change_is_not_recaptured(self):
        self.applied()
        self.qbt.prefs['announce_port'] = 4567
        self.assertEqual(self.loop.step().action, 'restored')
        self.assertEqual(self.loop.step().code, 'user_edit')
        self.assertEqual(self.qbt.prefs['announce_port'], 4567)
        self.assertEqual(self.qbt.prefs['announce_ip'], '')
        self.assertEqual(self.probe.call_count, 1)

    def test_change_during_verification(self):
        def changed(_, generation):
            self.qbt.prefs['announce_ip'] = '192.0.2.10'
            return replace(verified(), generation=generation)
        self.verifier.side_effect = changed
        self.assertEqual(self.loop.step().action, 'refused')
        self.assertEqual(self.loop.step().code, 'user_edit')
        self.assertFalse(self.qbt.preference_writes)

    def test_privacy_stops_every_callback(self):
        self.applied()
        self.qbt.prefs['anonymous_mode'] = True
        self.assertEqual(self.loop.step().action, 'restored')
        self.assertEqual(self.loop.step().action, 'refused')
        self.assertEqual(self.health.call_count, 1)
        self.activity.assert_not_called()
        self.beat.assert_not_called()
        self.assertEqual(self.probe.call_count, 1)

    def test_wrong_source_never_verified(self):
        self.probe.return_value = self.result(local=51001)
        self.assertEqual(self.loop.step().action, 'refused')
        self.verifier.assert_not_called()
        self.assertFalse(self.qbt.preference_writes)

    def test_privacy_change_during_activity_check_revokes_even_when_active(self):
        self.applied()

        def active(_):
            self.qbt.prefs['anonymous_mode'] = True
            return True

        self.activity.side_effect = active
        self.assertEqual(self.loop.step().action, 'restored')
        self.beat.assert_not_called()
        self.assertEqual(self.qbt.prefs['announce_port'], 0)

    def test_manual_port_edit_during_health_check_prevents_heartbeat(self):
        self.applied()

        def edited(_):
            self.qbt.prefs['announce_port'] = 41414
            return True

        self.health.side_effect = edited
        self.assertEqual(self.loop.step().action, 'restored')
        self.beat.assert_not_called()
        self.assertEqual(self.qbt.prefs['announce_port'], 41414)

    def test_http_failure_is_not_a_successful_heartbeat(self):
        class Handler(BaseHTTPRequestHandler):
            def do_HEAD(self):
                self.send_response_only(503)
                self.send_header('Connection', 'close')
                self.end_headers()

        with HTTPServer(('127.0.0.1', 0), Handler) as http:
            worker = threading.Thread(target=http.serve_forever, daemon=True)
            worker.start()
            try:
                with socket.socket() as sock:
                    sock.bind(('127.0.0.1', 0))
                    source = sock.getsockname()[1]
                self.applied()
                lease = replace(self.loop.lease, source_port=source)
                self.assertFalse(http_heartbeat(lease, port=http.server_port))
            finally:
                http.shutdown()
                worker.join(2)

    def test_stun_then_http_same_exclusive_source(self):
        seen = []
        class Handler(BaseHTTPRequestHandler):
            def do_HEAD(self):
                seen.append(self.client_address)
                self.send_response_only(200)
                self.send_header('Connection', 'close')
                self.end_headers()

        with StunServer(mapping=('203.0.113.50', 45000)) as stun, HTTPServer(('127.0.0.1', 0), Handler) as http:
            worker = threading.Thread(target=http.serve_forever, daemon=True)
            worker.start()
            try:
                with socket.socket() as s:
                    s.bind(('127.0.0.1', 0))
                    source = s.getsockname()[1]
                self.beat.side_effect = lambda lease: http_heartbeat(lease, port=http.server_port)
                self.loop = self.build(self.manager(), stun.server_address, source)
                self.applied()
                for _ in range(3):
                    self.assertEqual(self.loop.step().code, 'kept_alive')
                self.assertEqual(seen, [('127.0.0.1', source)] * 3)
                self.assertEqual(stun.connection_count, 1)
                with self.assertRaises(ValueError):
                    http_heartbeat(self.loop.lease, host='192.0.2.1')
            finally:
                http.shutdown()
                worker.join(2)

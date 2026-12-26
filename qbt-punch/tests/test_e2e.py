"""End-to-end loopback scenario with stand-ins (NOT a real qBittorrent / real NAT / public test).

Chain exercised:
  loopback TCP STUN (simulated NAT mapping: same public endpoint from two servers)
    -> consistency candidate
    -> independent BT peer completes BEP-3 handshake through a controllable TCP forwarder
       to a FakeBTListener standing in for qBittorrent's inbound port  (EntryVerification)
    -> PunchManager writes announce_ip/announce_port through the Web API stand-in (HTTP 204)
    -> FakeAnnouncer reports loadLTSettings()-equivalent announce parameters to a local
       FakeTracker; a second, uninvolved BT peer takes the peer list from the tracker and
       completes a handshake with the announced endpoint
    -> mapping loss (verifier fails) revokes the override, announce reverts to baseline
    -> mapping recovers -> applied again with the original baseline.

What a pass proves: the module's own logic and its HTTP/STUN/TCP wiring on loopback.
What it does NOT prove: a real qBittorrent/libtorrent build announced the values, a real
NAT mapped the port, a real tracker forwarded it, or TCP hole punching succeeded.
The forwarder is port-forwarding, not TCP punching.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from support.bt_peer import FakeBTListener, bt_handshake_connect, sha1_info_hash  # noqa: E402
from support.fake_qbt import FakeQBittorrent  # noqa: E402
from support.forwarder import Forwarder  # noqa: E402
from support.harness import TempSandbox  # noqa: E402
from support.stun_server import StunCluster  # noqa: E402
from support.tracker import FakeAnnouncer, FakeTracker, discover_seeds  # noqa: E402

from qbt_punch.manager import EntryVerification, MappingMaintainer, PunchManager  # noqa: E402
from qbt_punch.override import load_state, restore_from_state  # noqa: E402
from qbt_punch.stun import probe_mapping  # noqa: E402
from qbt_punch.webapi import QBittorrentWebClient  # noqa: E402

INFO_HASH = sha1_info_hash("qbt-punch-loopback-standin")
PEER_A = b"-PA0001-aaaaaaaaaaaa"   # independent verifier peer
PEER_B = b"-PB0001-bbbbbbbbbbbb"   # uninvolved peer that only reads tracker peers


class E2ECase(unittest.TestCase):
    def setUp(self) -> None:
        self.box = TempSandbox()
        self.addCleanup(self.box.cleanup)
        self.info_hash = INFO_HASH
        self.listener = FakeBTListener(self.info_hash)
        self.addCleanup(self.listener.stop)
        self.fwd = Forwarder(("127.0.0.1", self.listener.port))
        self.addCleanup(self.fwd.close)
        self.qbt = FakeQBittorrent(
            self.box.path("qbt.json"), empty_status=204,
            prefs={"listen_port": self.listener.port},
        )
        self.addCleanup(self.qbt.close)
        # Two STUN servers both report the same simulated NAT mapping = the forwarder port.
        self.stun = StunCluster(2, mapping=("127.0.0.1", self.fwd.public_port))
        self.addCleanup(self.stun.close)
        self.tracker = FakeTracker(track_seeds=True)
        self.addCleanup(self.tracker.close)
        self.client = QBittorrentWebClient(self.qbt.base_url)
        self.state = self.box.path("state/override.json")
        self.announcer = FakeAnnouncer(self.qbt, self.tracker.announce_url,
                                        peer_id='-FB0011-abcdefghijkl', info_hash=self.info_hash.hex())
        self.candidate = ("127.0.0.1", self.fwd.public_port)

    # ------------------------------------------------------------- verification
    def independent_verify(self, consistency) -> EntryVerification | None:
        """Only an independent TCP client reaching the listener through the candidate
        endpoint can attest entry reachability. Here: a BT handshake via the forwarder."""
        if consistency is None or consistency.candidate is None:
            return None
        ip, port = consistency.candidate.ip, consistency.candidate.port
        attempt = bt_handshake_connect((ip, port), self.info_hash, PEER_A, timeout=1.5)
        reached = attempt.ok
        return EntryVerification(
            ip, port, reached, reached,
            method="stand-in: independent BT peer handshake through controllable forwarder",
            details=attempt.error or f"latency_ms={attempt.latency_ms:.2f}",
        )

    def probe(self):
        return probe_mapping(self.stun.endpoints, timeout=1.5,
                             expected_port=self.listener.port)

    # ------------------------------------------------------------- witnesses
    def announce_and_handshake(self, label: str) -> dict:
        """Emit one announce (model of loadLTSettings) and return what the tracker saw."""
        self.announcer.announce()
        record = self.tracker.last_announce()
        self.assertIsNotNone(record)
        self.assertEqual(record.params.get("event"), "started")
        return record


class StandInEndToEndTests(E2ECase):
    def test_isolated_runner_lease_sequence_with_standins(self):
        from tests.isolated_client import verify_and_restore, verify_idle_renewal

        def query(info_hash):
            return discover_seeds(self.tracker.announce_url, info_hash, PEER_B, 50501)

        def check(label, expected_port):
            self.announcer.announce()
            peers = query(self.info_hash)
            self.assertEqual(peers, [('127.0.0.1', expected_port)], label)
            self.assertTrue(bt_handshake_connect(peers[0], self.info_hash, PEER_B).ok)
            return self.info_hash

        check('baseline', self.listener.port)
        verify_and_restore(self.box.root, self.client, self.fwd, self.info_hash, check, query,
                           self.listener.port)
        self.assertEqual(self.qbt.prefs['announce_port'], 0)
        self.assertEqual(len(self.qbt.preference_writes), 2)
        self.fwd.unblock()
        now = [100.0]
        verify_idle_renewal(self.box.root, self.client, self.fwd, self.info_hash, check, query,
                            self.listener.port, clock=lambda: now[-1], wait=lambda delay: now.append(now[-1] + delay))
        self.assertEqual(self.qbt.prefs['announce_port'], 0)

    def test_two_hop_candidate_requires_both_forwarders(self):
        from tests.isolated_client import candidate_reachable

        with Forwarder(self.fwd.endpoint) as outer:
            for blocked in (outer, self.fwd):
                blocked.block()
                before = len(self.fwd.connections)
                self.assertFalse(candidate_reachable(outer.endpoint, self.info_hash))
                self.assertEqual(blocked.connections[-1].error, 'blocked')
                self.assertEqual(len(self.fwd.connections) - before, int(blocked is self.fwd))
                blocked.unblock()
                self.assertTrue(candidate_reachable(outer.endpoint, self.info_hash))
            self.assertEqual(len(self.listener.handshakes), 2)

    def test_probe_verify_announce_handshake_revoke_recover(self):
        # --- baseline: announce_port=0 -> listen port, no announce ip override
        base_ip, base_port, _ = self.qbt.effective_announce()
        self.assertEqual((base_ip, base_port), ("", self.listener.port))

        # --- 1. STUN consistency (simulated NAT reports the forwarder public endpoint)
        cons = self.probe()
        self.assertTrue(cons.consistent, cons.detail)
        self.assertEqual((cons.candidate.ip, cons.candidate.port), self.candidate)
        self.assertTrue(cons.port_rewritten)  # public port != listen port

        # --- 2. independent peering through candidate -> EntryVerification
        ver = self.independent_verify(cons)
        self.assertTrue(ver.reaches_qbt_listener)
        self.assertEqual(len(self.listener.handshakes), 1)
        self.assertEqual(self.listener.handshakes[0]["peer_id"], PEER_A)

        # --- 3. apply via manager (Web API stand-in returns 204 for setPreferences)
        mgr = PunchManager(self.client, state_path=str(self.state))
        try:
            result = mgr.apply_candidate(cons, ver)
            self.assertTrue(result.applied, result.detail)
            self.assertEqual((self.qbt.prefs["announce_ip"], self.qbt.prefs["announce_port"]),
                             self.candidate)
            self.assertEqual(self.qbt.prefs["listen_port"], self.listener.port)

            # --- 4. announce observed by local tracker: reported endpoint == candidate
            self.tracker.announces.clear()
            rec = self.announce_and_handshake("after apply")
            self.assertEqual((rec.reported_ip, rec.reported_port), self.candidate)

            # --- 5. uninvolved peer: only uses the tracker reply peers
            def discover(info_hash):
                return discover_seeds(self.tracker.announce_url, info_hash, PEER_B, 50501)

            self.assertEqual(discover(b'x' * 20), [])
            peers = discover(self.info_hash)
            self.assertEqual(peers, [self.candidate])
            attempt = bt_handshake_connect(peers[0], self.info_hash, PEER_B, timeout=1.5)
            self.assertTrue(attempt.ok, attempt.error)
            self.assertIn(PEER_B, [h["peer_id"] for h in self.listener.handshakes])

            # --- 6. entry lost: forwarder blocks (NAT forwarding gone). STUN still reports
            #        the same mapping, but independent inbound verification fails, so the
            #        override must be revoked as entry_unverified_restored.
            self.fwd.block()
            stale, = discover(self.info_hash)
            self.assertFalse(bt_handshake_connect(stale, self.info_hash, PEER_B, timeout=1.5).ok)
            self.tracker.announces.clear()
            ver_lost = self.independent_verify(cons)
            self.assertIsNotNone(ver_lost)
            self.assertFalse(ver_lost.reaches_qbt_listener)
            self.fwd.unblock()

            mt = MappingMaintainer(mgr, self.stun.endpoints,
                                   verifier=self.independent_verify,
                                   probe_kwargs={"timeout": 1.5,
                                                 "expected_port": self.listener.port})
            # force loss only for the verifier during this tick
            self.fwd.block()
            out = mt.step()
            self.fwd.unblock()
            self.assertEqual((out.action, out.code), ("restored", "entry_unverified_restored"))
            self.assertEqual((self.qbt.prefs["announce_ip"], self.qbt.prefs["announce_port"]),
                             ("", 0))
            self.assertFalse(load_state(self.state).active)

            # --- 7. announce reverted to baseline (port 0 -> listen port, no ip)
            rec2 = self.announce_and_handshake("after revoke")
            self.assertEqual((rec2.reported_ip, rec2.reported_port), ("", self.listener.port))
            self.assertEqual(discover(self.info_hash), [('127.0.0.1', self.listener.port)])

            # --- 8. recovery: mapping reachable again -> re-applied, baseline still original
            self.tracker.announces.clear()
            out = mt.step()
            self.assertEqual((out.action, out.code), ("applied", "applied"))
            self.assertEqual((self.qbt.prefs["announce_ip"], self.qbt.prefs["announce_port"]),
                             self.candidate)
            self.assertEqual(load_state(self.state).baseline_port, 0)
            rec3 = self.announce_and_handshake("after recovery")
            self.assertEqual((rec3.reported_ip, rec3.reported_port), self.candidate)

            # --- 9. real handshake still works through recovered endpoint
            recovered, = discover(self.info_hash)
            self.assertEqual(recovered, self.candidate)
            again = bt_handshake_connect(recovered, self.info_hash, PEER_B, timeout=1.5)
            self.assertTrue(again.ok, again.error)

            # --- 10. exit restores baseline
            mgr.close()
            self.assertEqual((self.qbt.prefs["announce_ip"], self.qbt.prefs["announce_port"]),
                             ("", 0))
        finally:
            try:
                mgr.close()
            except Exception:
                pass

    def test_mapping_drift_to_unreachable_port_restores_old_override(self):
        cons = self.probe()
        mgr = PunchManager(self.client, state_path=str(self.state))
        try:
            self.assertTrue(mgr.apply_candidate(cons, self.independent_verify(cons)).applied)
            # Both servers now report a different public port that nothing forwards.
            new_port = self.fwd.public_port + 1 if self.fwd.public_port < 65535 else 1
            for srv in self.stun.servers:
                srv.mapping = ("127.0.0.1", new_port)
            mt = MappingMaintainer(mgr, self.stun.endpoints,
                                   verifier=self.independent_verify,
                                   probe_kwargs={"timeout": 1.5})
            out = mt.step()
            # STUN consistent on new port, but independent verification fails.
            self.assertEqual((out.action, out.code), ("restored", "entry_unverified_restored"))
            self.assertEqual((self.qbt.prefs["announce_ip"], self.qbt.prefs["announce_port"]),
                             ("", 0))
        finally:
            mgr.close()

    def test_stun_alone_never_writes(self):
        cons = self.probe()
        self.assertTrue(cons.consistent)
        mgr = PunchManager(self.client, state_path=str(self.state))
        try:
            r1 = mgr.apply_candidate(cons, None)
            r2 = mgr.apply_candidate(cons, EntryVerification(*self.candidate, False, True, "m"))
            r3 = mgr.apply_candidate(cons, EntryVerification(*self.candidate, True, False, "m"))
            for r in (r1, r2, r3):
                self.assertFalse(r.applied)
            self.assertEqual(self.qbt.preference_writes, [])
        finally:
            mgr.close()

    def test_stun_conflict_while_active_restores(self):
        cons = self.probe()
        mgr = PunchManager(self.client, state_path=str(self.state))
        try:
            self.assertTrue(mgr.apply_candidate(cons, self.independent_verify(cons)).applied)
            # The two STUN servers start reporting different mappings.
            self.stun.servers[0].mapping = ("127.0.0.1", self.fwd.public_port)
            other = 40001 if self.fwd.public_port != 40001 else 40002
            self.stun.servers[1].mapping = ("127.0.0.1", other)
            mt = MappingMaintainer(mgr, self.stun.endpoints,
                                   verifier=self.independent_verify,
                                   probe_kwargs={"timeout": 1.5})
            out = mt.step()
            self.assertEqual((out.action, out.code), ("restored", "mapping_lost_restored"))
            self.assertEqual(self.qbt.preference_writes[-1], {"announce_ip": "", "announce_port": 0})
            self.assertEqual((self.qbt.prefs["announce_ip"], self.qbt.prefs["announce_port"]),
                             ("", 0))
        finally:
            mgr.close()

    def test_crash_recovery_end_to_end(self):
        cons = self.probe()
        mgr = PunchManager(self.client, state_path=str(self.state))
        self.assertTrue(mgr.apply_candidate(cons, self.independent_verify(cons)).applied)
        # Simulated abnormal exit: no close(). qBittorrent persisted the override.
        self.qbt.reload_from_disk()
        self.assertEqual(self.qbt.prefs["announce_port"], self.fwd.public_port)
        report = restore_from_state(QBittorrentWebClient(self.qbt.base_url), self.state)
        self.assertTrue(report.verified)
        self.assertEqual((self.qbt.prefs["announce_ip"], self.qbt.prefs["announce_port"]), ("", 0))
        self.assertEqual(self.announcer.announce()["peers"], [])
        self.assertEqual(self.tracker.last_announce().reported_port, self.listener.port)

    def test_user_edit_during_override_is_not_overwritten(self):
        cons = self.probe()
        mgr = PunchManager(self.client, state_path=str(self.state))
        try:
            self.assertTrue(mgr.apply_candidate(cons, self.independent_verify(cons)).applied)
            # User sets their own listen port preference mid-flight.
            self.client.set_preferences({"listen_port": 55222})
            self.qbt.prefs["announce_ip"] = "198.51.100.200"
            report = mgr.restore()
            self.assertTrue(report.verified)
            self.assertEqual(report.skipped_user_modified_fields, ["announce_ip"])
            self.assertEqual(self.qbt.prefs["announce_ip"], "198.51.100.200")
            self.assertEqual(self.qbt.prefs["announce_port"], 0)
            self.assertEqual(self.qbt.prefs["listen_port"], 55222)
        finally:
            mgr.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)

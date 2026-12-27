"""PunchManager gate + MappingMaintainer state machine against the FakeQBittorrent stand-in.

STUN is replaced by a scripted probe_fn here so each state transition is deterministic;
the real loopback STUN servers are exercised in test_stun.py and test_e2e.py.
"""

from __future__ import annotations

import inspect
import sys
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from support.fake_qbt import FakeQBittorrent  # noqa: E402
from support.harness import TempSandbox  # noqa: E402

from qbt_punch.manager import (  # noqa: E402
    EntryVerification,
    MappingMaintainer,
    PunchManager,
)
from qbt_punch.override import OverrideError, load_state  # noqa: E402
from qbt_punch.stun import (  # noqa: E402
    ConsistencyResult,
    MappingCandidate,
    ProbeResult,
    evaluate_consistency,
)
from qbt_punch.webapi import QBittorrentWebClient  # noqa: E402

SERVERS = ["127.0.0.1:30001", "127.0.0.1:30002"]


def consistent(ip: str = "203.0.113.50", port: int = 45000) -> ConsistencyResult:
    return evaluate_consistency([
        ProbeResult("127.0.0.1", 30001, True, ip, port, "127.0.0.1", 51000, 0.1, None),
        ProbeResult("127.0.0.1", 30002, True, ip, port, "127.0.0.1", 51001, 0.1, None),
    ])


def conflict() -> ConsistencyResult:
    return evaluate_consistency([
        ProbeResult("127.0.0.1", 30001, True, "203.0.113.50", 45000, "127.0.0.1", 51000, 0.1, None),
        ProbeResult("127.0.0.1", 30002, True, "203.0.113.50", 46000, "127.0.0.1", 51001, 0.1, None),
    ])


def failed() -> ConsistencyResult:
    return evaluate_consistency([
        ProbeResult("127.0.0.1", 30001, False, error="TimeoutError: timed out"),
        ProbeResult("127.0.0.1", 30002, False, error="TimeoutError: timed out"),
    ])


def verified(ip: str = "203.0.113.50", port: int = 45000, *,
             reaches: bool = True, general: bool = True) -> EntryVerification:
    return EntryVerification(ip, port, reaches, general, "stand-in inbound BT handshake")


class ManagerCase(unittest.TestCase):
    def setUp(self) -> None:
        self.box = TempSandbox()
        self.addCleanup(self.box.cleanup)
        self.qbt = None
        self.managers = []

    def tearDown(self) -> None:
        for m in self.managers:
            try:
                m.close()
            except Exception:
                pass
        if self.qbt is not None:
            self.qbt.close()

    def start(self, prefs: dict | None = None) -> FakeQBittorrent:
        self.qbt = FakeQBittorrent(self.box.path("qbt.json"), prefs=prefs, empty_status=204)
        return self.qbt

    def client(self) -> QBittorrentWebClient:
        return QBittorrentWebClient(self.qbt.base_url)

    def state(self) -> Path:
        return self.box.path("state/override.json")

    def manager(self, **kw) -> PunchManager:
        kw.setdefault("state_path", str(self.state()))
        m = PunchManager(self.client(), **kw)
        self.managers.append(m)
        return m

class GateTests(ManagerCase):
    def test_unverified_mapping_never_writes(self):
        cases = [
            ("no consistency", None, verified(), "inconsistent_mapping"),
            ("inconsistent conflict", conflict(), verified(), "inconsistent_mapping"),
            ("all failed", failed(), verified(), "inconsistent_mapping"),
            ("no verification", consistent(), None, "unverified_entry"),
            ("reaches False", consistent(), verified(reaches=False), "unverified_entry"),
            ("single-peer only", consistent(), verified(general=False), "unverified_entry"),
            ("wrong ip verified", consistent(), verified(ip="203.0.113.99"), "entry_candidate_mismatch"),
            ("wrong port verified", consistent(), verified(port=46000), "entry_candidate_mismatch"),
        ]
        self.start()
        m = self.manager()
        for name, cons, ver, code in cases:
            with self.subTest(name):
                result = m.apply_candidate(cons, ver)
                self.assertFalse(result.applied)
                self.assertEqual(result.code, code)
                self.assertEqual(self.qbt.preference_writes, [], "gate must not write")
                self.assertEqual((self.qbt.prefs["announce_ip"], self.qbt.prefs["announce_port"]), ("", 0))
                self.assertFalse(m.has_active_override())
                self.assertFalse(self.state().exists())

    def test_verified_candidate_applies_once_and_restores(self):
        self.start(prefs={"listen_port": 52100})
        m = self.manager()
        result = m.apply_candidate(consistent(), verified())
        self.assertTrue(result.applied, result.detail)
        self.assertEqual(result.code, "applied")
        self.assertEqual(self.qbt.preference_writes,
                         [{"announce_ip": "203.0.113.50", "announce_port": 45000}])
        self.assertTrue(m.has_active_override())
        report = m.restore()
        self.assertTrue(report.verified)
        self.assertEqual((self.qbt.prefs["announce_ip"], self.qbt.prefs["announce_port"]), ("", 0))
        self.assertEqual(self.qbt.prefs["listen_port"], 52100)

    def test_old_libtorrent_blocks_apply(self):
        self.start()
        self.qbt.build_info["libtorrent"] = "2.0.10"
        m = self.manager()
        result = m.apply_candidate(consistent(), verified())
        self.assertFalse(result.applied)
        self.assertEqual(result.code, "capability_gap")
        self.assertEqual(self.qbt.preference_writes, [])

    def test_proxy_and_anonymous_mode_block_apply(self):
        for prefs in ({"proxy_type": "SOCKS5", "proxy_bittorrent": True},
                      {"anonymous_mode": True}):
            with self.subTest(prefs=prefs):
                self.start(prefs=prefs)
                m = self.manager()
                result = m.apply_candidate(consistent(), verified())
                self.assertFalse(result.applied)
                self.assertEqual(result.code, "capability_gap")
                self.assertEqual(self.qbt.preference_writes, [])
                self.qbt.close()
                self.qbt = None

    def test_expected_listen_port_mismatch_blocks_apply(self):
        self.start(prefs={"listen_port": 52100})
        m = self.manager()
        result = m.apply_candidate(consistent(), verified(), expected_listen_port=6881)
        self.assertFalse(result.applied)
        self.assertEqual(result.code, "capability_gap")
        self.assertEqual(self.qbt.preference_writes, [])

    def test_user_edit_after_apply_blocks_overwrite(self):
        self.start()
        m = self.manager()
        self.assertTrue(m.apply_candidate(consistent(), verified()).applied)
        self.qbt.prefs["announce_port"] = 6001   # user changes it in the Web UI
        result = m.apply_candidate(consistent(port=46000), verified(port=46000))
        self.assertFalse(result.applied)
        self.assertEqual(result.code, "concurrent_setting_change")
        self.assertEqual(self.qbt.prefs["announce_port"], 6001)
        report = m.restore()
        self.assertTrue(report.verified)
        self.assertEqual(report.skipped_user_modified_fields, ["announce_port"])

    # ------------------------------------------- direct calls must honour binding/anon/proxy
    def test_direct_apply_candidate_refuses_binding_mismatch(self):
        """Calling apply_candidate() directly (bypassing the maintainer) must not write
        when qBittorrent is bound to an interface the probe did not use."""
        self.start(prefs={"current_interface_address": "192.0.2.10"})
        m = self.manager()
        result = m.apply_candidate(consistent(), verified())
        self.assertFalse(result.applied)
        self.assertEqual(result.code, "capability_gap")
        self.assertEqual(self.qbt.preference_writes, [])
        # With the matching bind_ip the same call is allowed.
        result = m.apply_candidate(consistent(), verified(), bind_ip="192.0.2.10")
        self.assertTrue(result.applied, result.detail)
        self.assertEqual(self.qbt.prefs["announce_port"], 45000)

    def test_direct_probe_refuses_binding_mismatch_without_calling_probe_fn(self):
        self.start(prefs={"current_interface_address": "192.0.2.10"})
        calls = []

        def probe_fn(servers, **kwargs):
            calls.append(kwargs)
            return consistent()

        m = self.manager(probe_fn=probe_fn)
        with self.assertRaises(Exception):
            m.probe(SERVERS)
        self.assertEqual(calls, [], "probe_fn must not run when the binding does not match")
        # Matching bind_ip lets the probe run.
        m.probe(SERVERS, bind_ip="192.0.2.10")
        self.assertEqual(len(calls), 1)

    def test_direct_apply_refuses_anonymous_and_proxy(self):
        for prefs in ({"anonymous_mode": True},
                      {"proxy_type": "SOCKS5", "proxy_bittorrent": True}):
            with self.subTest(prefs=prefs):
                self.start(prefs=prefs)
                m = self.manager()
                result = m.apply_candidate(consistent(), verified())
                self.assertFalse(result.applied)
                self.assertEqual(result.code, "capability_gap")
                self.assertEqual(self.qbt.preference_writes, [])
                self.qbt.close()
                self.qbt = None

    def test_manager_has_no_privacy_exemption_switch(self):
        """The old allow_proxy / allow_anonymous constructor flags are gone entirely."""
        params = inspect.signature(PunchManager.__init__).parameters
        self.assertNotIn("allow_proxy", params)
        self.assertNotIn("allow_anonymous", params)
        self.start()
        for kw in ({"allow_proxy": True}, {"allow_anonymous": True}):
            with self.subTest(kw=kw), self.assertRaises(TypeError):
                PunchManager(self.client(), state_path=str(self.state()), **kw)
        # The instance must not expose the flags as attributes either.
        m = PunchManager(self.client(), state_path=str(self.state()))
        self.assertFalse(hasattr(m, "allow_proxy"))
        self.assertFalse(hasattr(m, "allow_anonymous"))
        m.close()

    def test_probe_blocked_by_restricted_prefs_without_calling_probe_fn(self):
        # probe() takes **kwargs for the probe_fn contract, so an old allow_anonymous=True
        # cannot be rejected by TypeError; what must hold is that the gate still blocks and
        # the flag buys nothing: probe_fn never runs and nothing is written.
        self.start(prefs={"anonymous_mode": True})
        calls = []
        m = self.manager(probe_fn=lambda servers, **kw: calls.append(kw) or consistent())
        from qbt_punch.override import CapabilityError

        with self.assertRaises(CapabilityError):
            m.probe(SERVERS, allow_anonymous=True)
        self.assertEqual(calls, [], "probe_fn must not run under anonymous mode")
        self.assertEqual(self.qbt.preference_writes, [])
        # A consistent candidate obtained anyway is still refused at apply time.
        result = m.apply_candidate(consistent(), verified())
        self.assertFalse(result.applied)
        self.assertEqual(result.code, "capability_gap")

    def test_active_override_revoked_when_restrictions_appear(self):
        # The gate blocks new overrides but must never prevent revocation of an old one:
        # closing the manager restores the baseline even with proxy/anonymous switched on.
        self.start()
        m = self.manager()
        self.assertTrue(m.apply_candidate(consistent(), verified()).applied)
        self.qbt.prefs.update({"anonymous_mode": True, "proxy_type": "SOCKS5",
                               "proxy_bittorrent": True})
        m.close()
        self.assertEqual((self.qbt.prefs["announce_ip"], self.qbt.prefs["announce_port"]), ("", 0))
        self.assertFalse(load_state(self.state()).active)

    def test_probe_fn_di_contract(self):
        self.start()
        calls = []

        def probe_fn(servers, **kwargs):
            calls.append((list(servers), dict(kwargs)))
            return consistent()

        m = self.manager(probe_fn=probe_fn, allow_non_loopback_stun=False)
        out = m.probe(SERVERS, timeout=0.25)
        self.assertTrue(out.consistent)
        self.assertEqual(calls[0][0], SERVERS)
        self.assertEqual(calls[0][1], {"timeout": 0.25, "allow_non_loopback": False})

    def test_probe_fn_returning_wrong_type_raises_type_error(self):
        self.start()
        m = self.manager(probe_fn=lambda servers, **kw: {"consistent": True})
        with self.assertRaises(TypeError):
            m.probe(SERVERS)

    def test_non_boolean_attestation_never_writes(self):
        self.start()
        manager = self.manager()
        for flags in (('false', True), (True, 'false'), (True, 1)):
            proof = EntryVerification('203.0.113.50', 45000, *flags, 'invalid flags')
            self.assertEqual(manager.apply_candidate(consistent(), proof).code, 'unverified_entry')
        self.assertFalse(self.qbt.preference_writes)

    def test_entry_verification_rejects_bad_fields(self):
        for args in (("203.0.113.50", 0, True, True, "m"),
                     ("203.0.113.50", 45000, True, True, ""),
                     ("not-an-ip", 45000, True, True, "m")):
            with self.subTest(args=args), self.assertRaises(ValueError):
                EntryVerification(*args)

    def test_context_manager_restores_on_exit(self):
        self.start()
        with self.manager() as m:
            self.assertTrue(m.apply_candidate(consistent(), verified()).applied)
            self.assertEqual(self.qbt.prefs["announce_port"], 45000)
        self.assertEqual((self.qbt.prefs["announce_ip"], self.qbt.prefs["announce_port"]), ("", 0))


class MaintainerCase(ManagerCase):
    def setUp(self) -> None:
        super().setUp()
        self.start(prefs={"listen_port": 6881})
        self.probe_calls = 0
        self.current = consistent()
        self.verify_value = verified()
        self.verifier = None      # optional override hook; default returns verify_value

        def probe_fn(servers, **kwargs):
            self.probe_calls += 1
            return self.current

        self.manager_obj = self.manager(probe_fn=probe_fn)

    def maintainer(self, **kw) -> MappingMaintainer:  # type: ignore[override]
        def dispatch(cons):
            if self.verifier is not None:
                return self.verifier(cons)
            return self.verify_value

        return MappingMaintainer(self.manager_obj, SERVERS, verifier=dispatch,
                                 probe_kwargs={}, **kw)


class MaintainerFlowTests(MaintainerCase):
    def test_full_lifecycle_apply_loss_recover_exit(self):
        mt = self.maintainer()
        self.assertEqual(self.probe_calls, 0)
        out = mt.step()
        self.assertEqual((out.action, out.code), ("applied", "applied"))
        self.assertEqual((self.qbt.prefs["announce_ip"], self.qbt.prefs["announce_port"]),
                         ("203.0.113.50", 45000))
        self.assertTrue(load_state(self.state()).active)

        # Mapping drifts to a conflicting one -> active override revoked.
        self.current = conflict()
        out = mt.step()
        self.assertEqual((out.action, out.code), ("restored", "mapping_lost_restored"))
        self.assertEqual((self.qbt.prefs["announce_ip"], self.qbt.prefs["announce_port"]), ("", 0))
        self.assertFalse(load_state(self.state()).active)
        self.assertFalse(self.manager_obj.has_active_override())
        self.assertEqual(self.probe_calls, 2)

        # Mapping recovers -> re-applied with the ORIGINAL baseline.
        self.current = consistent()
        out = mt.step()
        self.assertEqual((out.action, out.code), ("applied", "applied"))
        self.assertEqual(self.qbt.prefs["announce_port"], 45000)
        self.assertEqual(load_state(self.state()).baseline_port, 0)
        self.assertEqual(self.probe_calls, 3)

        mt.close()
        self.assertEqual((self.qbt.prefs["announce_ip"], self.qbt.prefs["announce_port"]), ("", 0))

    def test_timeout_while_inactive_is_noop_then_loss_while_active_restores(self):
        mt = self.maintainer()
        self.current = failed()
        out = mt.step()
        self.assertEqual((out.action, out.code), ("noop", "insufficient_success"))
        self.assertEqual(self.qbt.preference_writes, [])

        self.current = consistent()
        self.assertEqual(mt.step().action, "applied")
        self.current = failed()
        out = mt.step()
        self.assertEqual((out.action, out.code), ("restored", "mapping_lost_restored"))

    def test_unverified_before_apply_is_refused_without_write(self):
        self.verify_value = None
        mt = self.maintainer()
        out = mt.step()
        self.assertEqual((out.action, out.code), ("refused", "unverified_entry"))
        self.assertEqual(self.qbt.preference_writes, [])

    def test_entry_unverified_while_active_restores(self):
        mt = self.maintainer()
        self.assertEqual(mt.step().action, "applied")
        self.verify_value = None
        out = mt.step()
        self.assertEqual((out.action, out.code), ("restored", "entry_unverified_restored"))
        self.assertEqual(self.qbt.prefs["announce_port"], 0)

    def test_single_peer_general_purpose_false_restores(self):
        mt = self.maintainer()
        self.assertEqual(mt.step().action, "applied")
        self.verify_value = verified(general=False)
        out = mt.step()
        self.assertEqual((out.action, out.code), ("restored", "entry_unverified_restored"))

    def test_verifier_exception_restores_then_reraises(self):
        mt = self.maintainer()
        self.assertEqual(mt.step().action, "applied")

        def boom(cons):
            raise RuntimeError("verifier crashed")

        self.verifier = boom
        with self.assertRaises(RuntimeError):
            mt.step()
        self.assertEqual((self.qbt.prefs["announce_ip"], self.qbt.prefs["announce_port"]), ("", 0))
        self.assertFalse(load_state(self.state()).active)

    def test_probe_exception_restores_then_reraises(self):
        mt = self.maintainer()
        self.assertEqual(mt.step().action, "applied")

        def boom(servers, **kwargs):
            raise OSError("stun probe exploded")

        self.manager_obj._probe_fn = boom
        with self.assertRaises(OSError):
            mt.step()
        self.assertEqual((self.qbt.prefs["announce_ip"], self.qbt.prefs["announce_port"]), ("", 0))
        self.assertFalse(load_state(self.state()).active)

    def test_mapping_update_to_new_port_keeps_baseline(self):
        mt = self.maintainer()
        self.assertEqual(mt.step().action, "applied")
        self.current = consistent(port=47000)
        self.verify_value = verified(port=47000)
        self.assertEqual(mt.step().action, "applied")
        self.assertEqual(self.qbt.prefs["announce_port"], 47000)
        self.assertEqual(load_state(self.state()).baseline_port, 0)
        mt.close()
        self.assertEqual((self.qbt.prefs["announce_ip"], self.qbt.prefs["announce_port"]), ("", 0))

    def test_expected_listen_port_mismatch_is_precondition_and_restores(self):
        # listen_port is now part of the pre-probe precondition check: an expected port that
        # no longer matches must stop probing and revoke the active override.
        mt = self.maintainer()
        self.assertEqual(mt.step().action, "applied")
        calls_before = self.probe_calls
        mt.expected_listen_port = 65000   # now mismatches the actual 6881
        out = mt.step()
        self.assertEqual(self.probe_calls, calls_before, "must not probe on mismatched listen_port")
        self.assertEqual((out.action, out.code), ("restored", "precondition_lost_restored"))
        self.assertEqual((self.qbt.prefs["announce_ip"], self.qbt.prefs["announce_port"]), ("", 0))

    def test_matching_expected_listen_port_applies(self):
        mt = self.maintainer(expected_listen_port=6881)
        self.assertEqual(mt.step().action, "applied")

    def test_mapping_update_failure_restores_previous_override(self):
        # Applied override exists, then the mapping moves but qBittorrent rejects (4xx) the
        # new write. A 4xx must not destroy the previous override; the maintainer then
        # restores it and reports update_failed_restored.
        mt = self.maintainer()
        self.assertEqual(mt.step().action, "applied")
        self.current = consistent(port=47000)
        self.verify_value = verified(port=47000)
        # Reject only the write of the NEW mapping; the revocation write must still succeed.
        self.qbt.reject_set_preferences = 403
        self.qbt.reject_port = 47000
        out = mt.step()
        self.assertEqual((out.action, out.code), ("restored", "update_failed_restored"))
        self.qbt.reject_set_preferences = 0
        self.qbt.reject_port = 0
        self.assertIsNotNone(out.attempt)
        self.assertEqual(out.attempt.code, "override_rejected")
        self.assertEqual((self.qbt.prefs["announce_ip"], self.qbt.prefs["announce_port"]),
                         ("", 0))
        self.assertFalse(load_state(self.state()).active)

    def test_update_failure_with_failing_restore_is_restore_incomplete(self):
        # The new write fails AND the revocation write fails (5xx on every setPreferences):
        # the old override must be reported as not revoked and stay retryable.
        mt = self.maintainer()
        self.assertEqual(mt.step().action, "applied")
        self.current = consistent(port=47000)
        self.verify_value = verified(port=47000)
        self.qbt.reject_set_preferences = 500
        out = mt.step()
        self.assertEqual((out.action, out.code), ("refused", "restore_incomplete"))
        self.assertTrue(load_state(self.state()).active)
        self.qbt.reject_set_preferences = 0
        out = mt.step()
        self.assertEqual((out.action, out.code), ("applied", "applied"))
        self.assertEqual(self.qbt.prefs["announce_port"], 47000)

    def test_restore_incomplete_is_reported_and_retryable(self):
        mt = self.maintainer()
        self.assertEqual(mt.step().action, "applied")
        self.qbt.apply_writes = False       # restore writes are acked but ignored
        self.current = conflict()
        out = mt.step()
        self.assertEqual((out.action, out.code), ("refused", "restore_incomplete"))
        self.assertTrue(load_state(self.state()).active)
        self.assertTrue(self.manager_obj.has_active_override())
        # Next tick with the server healthy again revokes the still-active override.
        self.qbt.apply_writes = True
        out = mt.step()
        self.assertEqual((out.action, out.code), ("restored", "mapping_lost_restored"))
        self.assertEqual((self.qbt.prefs["announce_ip"], self.qbt.prefs["announce_port"]), ("", 0))
        self.assertFalse(load_state(self.state()).active)


class PreconditionTests(MaintainerCase):
    def test_anonymous_mode_switch_stops_probing_and_restores(self):
        mt = self.maintainer()
        self.assertEqual(mt.step().action, "applied")
        calls_before = self.probe_calls
        self.qbt.prefs["anonymous_mode"] = True
        out = mt.step()
        self.assertEqual(self.probe_calls, calls_before, "must not probe under anonymous mode")
        self.assertEqual((out.action, out.code), ("restored", "precondition_lost_restored"))
        self.assertEqual((self.qbt.prefs["announce_ip"], self.qbt.prefs["announce_port"]), ("", 0))
        self.assertFalse(load_state(self.state()).active)

    def test_proxy_switch_stops_probing_and_restores(self):
        mt = self.maintainer()
        self.assertEqual(mt.step().action, "applied")
        calls_before = self.probe_calls
        self.qbt.prefs.update({"proxy_type": "SOCKS5", "proxy_bittorrent": True})
        out = mt.step()
        self.assertEqual(self.probe_calls, calls_before)
        self.assertEqual((out.action, out.code), ("restored", "precondition_lost_restored"))
        self.assertEqual(self.qbt.prefs["announce_port"], 0)

    def test_interface_address_change_stops_probing(self):
        mt = self.maintainer()
        self.assertEqual(mt.step().action, "applied")
        calls_before = self.probe_calls
        self.qbt.prefs["current_interface_address"] = "192.0.2.10"
        out = mt.step()
        self.assertEqual(self.probe_calls, calls_before)
        self.assertEqual((out.action, out.code), ("restored", "precondition_lost_restored"))
        self.assertEqual(self.qbt.prefs["announce_port"], 0)

    def test_interface_name_without_address_stops_probing(self):
        self.qbt.prefs["current_network_interface"] = "Ethernet 2"
        mt = self.maintainer()
        out = mt.step()
        self.assertEqual((out.action, out.code), ("refused", "precondition_gap"))
        self.assertEqual(self.probe_calls, 0)
        self.assertEqual(self.qbt.preference_writes, [])

    def test_old_libtorrent_precondition_skips_probe(self):
        self.qbt.build_info["libtorrent"] = "2.0.10"
        mt = self.maintainer()
        out = mt.step()
        self.assertEqual((out.action, out.code), ("refused", "precondition_gap"))
        self.assertEqual(self.probe_calls, 0)

    def test_restore_failure_during_precondition_revoke_is_refused(self):
        mt = self.maintainer()
        self.assertEqual(mt.step().action, "applied")
        self.qbt.prefs["anonymous_mode"] = True
        self.qbt.apply_writes = False
        out = mt.step()
        self.assertEqual((out.action, out.code), ("refused", "restore_incomplete"))
        self.assertTrue(load_state(self.state()).active)


class RunLoopTests(MaintainerCase):
    def test_run_uses_injected_clock_and_restores_on_exit(self):
        now = {"t": 100.0}
        sleeps: list[float] = []

        def sleep_fn(delay):
            sleeps.append(delay)
            now["t"] += delay

        mt = self.maintainer(sleep_fn=sleep_fn, clock=lambda: now["t"], interval=10.0)
        ticks = mt.run(max_ticks=3)
        self.assertEqual(ticks, 3)
        self.assertIsInstance(ticks, int)
        self.assertEqual(self.probe_calls, 3)
        self.assertEqual(sleeps, [10.0, 10.0, 10.0])
        self.assertEqual(self.qbt.prefs["announce_port"], 0)
        self.assertFalse(load_state(self.state()).active)

    def test_run_stop_event_breaks_loop(self):
        stop = threading.Event()
        calls = {"n": 0}

        def sleep_fn(delay):
            calls["n"] += 1
            if calls["n"] == 2:
                stop.set()

        mt = self.maintainer(sleep_fn=sleep_fn, interval=5.0)
        ticks = mt.run(stop_event=stop)
        self.assertEqual(ticks, 2)
        self.assertEqual(self.probe_calls, 2)

    def test_frozen_clock_does_not_spin(self):
        sleeps: list[float] = []
        mt = self.maintainer(sleep_fn=sleeps.append, clock=lambda: 5.0, interval=2.0)
        ticks = mt.run(max_ticks=2)
        self.assertEqual(ticks, 2)
        self.assertEqual(len(sleeps), 2)

    def test_run_exception_restores_and_propagates_original(self):
        count = {"n": 0}

        def flaky(cons):
            count["n"] += 1
            if count["n"] == 1:
                return verified()
            raise RuntimeError("second verification failed")

        self.verifier = flaky
        mt = self.maintainer()
        with self.assertRaises(RuntimeError) as ctx:
            mt.run(max_ticks=3)
        self.assertIn("second verification failed", str(ctx.exception))
        self.assertEqual((self.qbt.prefs["announce_ip"], self.qbt.prefs["announce_port"]), ("", 0))
        self.assertFalse(load_state(self.state()).active)

    def test_run_exit_restore_incomplete_raises_override_error(self):
        # Fresh instance in setUp; apply via a maintainer, then make the server ack
        # restores without actually applying them.
        mt = MappingMaintainer(
            self.manager_obj, SERVERS, verifier=lambda cons: verified(), probe_kwargs={}
        )
        self.assertEqual(mt.step().action, "applied")
        self.qbt.apply_writes = False
        with self.assertRaises(OverrideError):
            mt.run(max_ticks=0)
        self.assertTrue(load_state(self.state()).active)

    def test_run_restore_on_exit_false_keeps_override(self):
        mt = self.maintainer()
        mt.run(max_ticks=1, restore_on_exit=False)
        self.assertEqual(self.qbt.prefs["announce_port"], 45000)
        self.assertTrue(load_state(self.state()).active)


if __name__ == "__main__":
    unittest.main(verbosity=2)

"""Temporary announce override: baseline capture, CAS restore, user-edit protection,
crash recovery and persistence against the loopback FakeQBittorrent stand-in.

Tests marked "new contract" document behaviour announced for the persistence rework
(baseline never re-recorded after restart, state saved before dispatch, raw-value compare,
retryable restore). They fail against the pre-rework code and are regression tests once
the rework lands.
"""

from __future__ import annotations

import inspect
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from support.fake_qbt import FakeQBittorrent  # noqa: E402
from support.harness import TempSandbox  # noqa: E402

from qbt_punch.override import (  # noqa: E402
    OverrideConflict,
    OverrideError,
    OverrideSession,
    check_capabilities,
    load_state,
    parse_libtorrent_version,
    proxy_anonymous_gaps,
    restore_from_state,
)
from qbt_punch.webapi import QBittorrentWebClient, WebAPIError  # noqa: E402


class OverrideCase(unittest.TestCase):
    def setUp(self) -> None:
        self.box = TempSandbox()
        self.addCleanup(self.box.cleanup)
        self.qbt = None

    def tearDown(self) -> None:
        if self.qbt is not None:
            self.qbt.close()

    def start(self, *, empty_status: int = 204, prefs: dict | None = None,
              **extra) -> FakeQBittorrent:
        self.qbt = FakeQBittorrent(
            self.box.path("qbt.json"), prefs=prefs, empty_status=empty_status, **extra
        )
        return self.qbt

    def client(self, **kw) -> QBittorrentWebClient:
        return QBittorrentWebClient(self.qbt.base_url, **kw)

    def state_path(self) -> Path:
        return self.box.path("state/override.json")

    def user_sets(self, **fields) -> None:
        """An external actor (the user's Web UI) edits qBittorrent preferences."""
        self.qbt.prefs.update(fields)
        self.qbt._persist()


class CapabilityTests(OverrideCase):
    def test_healthy_204_server_is_capable(self):
        self.start()
        report = check_capabilities(self.client())
        self.assertTrue(report.ok, report.gaps)
        self.assertEqual(report.announce_port, 0)
        self.assertEqual(report.listen_port, 6881)
        self.assertTrue(report.supports_announce_port)

    def test_old_libtorrent_is_a_gap(self):
        self.start()
        self.qbt.build_info["libtorrent"] = "2.0.10"
        report = check_capabilities(self.client())
        self.assertFalse(report.ok)
        self.assertTrue(any("2.0.11" in gap for gap in report.gaps))

    def test_unparsable_version_is_a_gap(self):
        self.start()
        self.qbt.build_info["libtorrent"] = "unknown"
        report = check_capabilities(self.client())
        self.assertFalse(report.ok)
        self.assertIsNone(report.supports_announce_port)

    def test_version_parser(self):
        self.assertEqual(parse_libtorrent_version("2.0.11"), (2, 0, 11))
        self.assertEqual(parse_libtorrent_version(" 2.1.0.1 "), (2, 1, 0))
        self.assertIsNone(parse_libtorrent_version("nope"))
        self.assertIsNone(parse_libtorrent_version(None))

    def test_missing_or_wrong_typed_preferences_are_gaps(self):
        for prefs in ({"announce_ip": None}, {"announce_port": "0"},
                      {"announce_port": True}, {"announce_port": None}):
            with self.subTest(prefs=prefs):
                self.start(prefs=prefs)
                report = check_capabilities(self.client())
                self.assertFalse(report.ok)
                self.qbt.close()
                self.qbt = None

    def test_missing_keys_entirely_are_gaps(self):
        self.start()
        self.qbt.prefs.pop("announce_ip")
        self.qbt.prefs.pop("announce_port")
        report = check_capabilities(self.client())
        self.assertFalse(report.ok)
        self.assertEqual(len([g for g in report.gaps if "announce_" in g]), 2)

    def test_invalid_listen_port_is_a_gap(self):
        for value in (0, 70000, None, "6881", True):
            with self.subTest(value=value):
                self.start(prefs={"listen_port": value})
                report = check_capabilities(self.client())
                self.assertFalse(report.ok)
                self.assertTrue(any("listen_port" in g for g in report.gaps))
                self.qbt.close()
                self.qbt = None

    def test_proxy_for_bt_is_a_hard_gap_with_no_bypass_switch(self):
        # New contract (privacy hard gate): allow_proxy no longer exists; BT proxy
        # restrictions can never be waved through, so there is nothing to "allow".
        self.start(prefs={"proxy_type": "SOCKS5", "proxy_bittorrent": True})
        c = self.client()
        report = check_capabilities(c)
        self.assertFalse(report.ok)
        self.assertTrue(report.proxy_blocked)
        with self.assertRaises(TypeError):
            check_capabilities(c, allow_proxy=True)

    def test_proxy_configured_but_not_for_bt_is_not_a_gap(self):
        self.start(prefs={"proxy_type": "SOCKS5", "proxy_bittorrent": False,
                          "proxy_peer_connections": False})
        report = check_capabilities(self.client())
        self.assertTrue(report.ok, report.gaps)

    def test_anonymous_mode_is_a_hard_gap_with_no_bypass_switch(self):
        # New contract: allow_anonymous was removed; anonymous_mode always blocks.
        self.start(prefs={"anonymous_mode": True})
        c = self.client()
        report = check_capabilities(c)
        self.assertFalse(report.ok)
        self.assertTrue(report.anonymous_mode)
        with self.assertRaises(TypeError):
            check_capabilities(c, allow_anonymous=True)

    def test_interface_binding_only_warns(self):
        self.start(prefs={"current_interface_address": "192.0.2.10"})
        report = check_capabilities(self.client())
        self.assertTrue(report.ok, report.gaps)
        self.assertEqual(report.current_interface_address, "192.0.2.10")
        self.assertTrue(any("192.0.2.10" in w for w in report.warnings))


class NoBypassSwitchTests(OverrideCase):
    """Privacy gate hardening: the exemption switches are gone, not merely default-off.

    Bypass attempts must fail structurally (TypeError / no attribute) so no caller can
    re-enable them by passing a flag, and the gate must fire for every restricted shape.
    """

    def test_no_exemption_parameters_in_any_public_signature(self):
        for func in (proxy_anonymous_gaps, check_capabilities, OverrideSession.apply):
            params = inspect.signature(func).parameters
            with self.subTest(func=func.__qualname__):
                self.assertNotIn("allow_proxy", params)
                self.assertNotIn("allow_anonymous", params)
                self.assertNotIn("kwargs", params, "must not swallow exemptions silently")

    def test_check_capabilities_rejects_exemption_kwarg(self):
        self.start(prefs={"anonymous_mode": True})
        c = self.client()
        for kw in ({"allow_proxy": True}, {"allow_anonymous": True},
                   {"allow_proxy": True, "allow_anonymous": True}):
            with self.subTest(kw=kw), self.assertRaises(TypeError):
                check_capabilities(c, **kw)

    def test_apply_rejects_exemption_kwarg_and_writes_nothing(self):
        self.start(prefs={"proxy_type": "SOCKS5", "proxy_bittorrent": True})
        session = OverrideSession(self.client(), state_path=self.state_path())
        for kw in ({"allow_proxy": True}, {"allow_anonymous": True}):
            with self.subTest(kw=kw), self.assertRaises(TypeError):
                session.apply("203.0.113.50", 45000, **kw)
        self.assertEqual(self.qbt.preference_writes, [])
        self.assertFalse(self.state_path().exists())

    def test_proxy_peer_connections_only_is_still_a_gap(self):
        # proxy_bittorrent False but peer connections routed: still restricted.
        self.start(prefs={"proxy_type": "HTTP", "proxy_bittorrent": False,
                          "proxy_peer_connections": True})
        report = check_capabilities(self.client())
        self.assertFalse(report.ok)
        self.assertTrue(report.proxy_blocked)
        self.assertTrue(any("proxy" in g for g in report.gaps))

    def test_proxy_type_alone_defaults_to_restricted(self):
        # proxy_bittorrent is omitted from the payload: qBittorrent's own default routes
        # BT through the proxy, so the gate must fire rather than assume "off".
        self.assertEqual(len(proxy_anonymous_gaps({"proxy_type": "SOCKS5"})), 1)
        self.start(prefs={"proxy_type": "SOCKS5", "proxy_bittorrent": True})
        self.assertFalse(check_capabilities(self.client()).ok)

    def test_empty_or_none_proxy_type_is_not_restricted(self):
        for proxy_type in ("None", "", None):
            with self.subTest(proxy_type=proxy_type):
                self.assertEqual(
                    proxy_anonymous_gaps({"proxy_type": proxy_type,
                                          "proxy_bittorrent": True}), [])

    def test_anonymous_mode_must_be_true_bool(self):
        for value in ("true", 1, None, False):
            with self.subTest(value=value):
                self.assertEqual(proxy_anonymous_gaps({"anonymous_mode": value}), [])


class RestoreUnderRestrictionTests(OverrideCase):
    """Revocation is not gated: proxy/anonymous limits must never trap an old override.

    The gate applies to NEW overrides only. Once restrictions are switched on while an
    override is active, restore() must still return the announce fields to baseline, and
    values the user edited meanwhile must be preserved rather than clobbered.
    """

    def apply_clean(self) -> OverrideSession:
        self.start()
        session = OverrideSession(self.client(), state_path=self.state_path())
        session.apply("203.0.113.50", 45000)
        return session

    def test_proxy_enabled_after_apply_still_restores(self):
        session = self.apply_clean()
        self.user_sets(proxy_type="SOCKS5", proxy_bittorrent=True)
        report = session.restore()
        self.assertTrue(report.verified, report.notes)
        self.assertEqual((self.qbt.prefs["announce_ip"], self.qbt.prefs["announce_port"]), ("", 0))
        self.assertFalse(load_state(self.state_path()).active)
        # The user's proxy setting is ours to respect, not to undo.
        self.assertEqual(self.qbt.prefs["proxy_type"], "SOCKS5")
        self.assertTrue(self.qbt.prefs["proxy_bittorrent"])

    def test_anonymous_enabled_after_apply_still_restores(self):
        session = self.apply_clean()
        self.user_sets(anonymous_mode=True)
        report = session.restore()
        self.assertTrue(report.verified, report.notes)
        self.assertEqual((self.qbt.prefs["announce_ip"], self.qbt.prefs["announce_port"]), ("", 0))
        self.assertTrue(self.qbt.prefs["anonymous_mode"])

    def test_both_restrictions_enabled_after_apply_still_restores(self):
        session = self.apply_clean()
        self.user_sets(anonymous_mode=True, proxy_type="SOCKS5", proxy_bittorrent=True)
        report = session.restore()
        self.assertTrue(report.verified, report.notes)
        self.assertEqual(report.restored_fields, ["announce_ip", "announce_port"])
        self.assertEqual((self.qbt.prefs["announce_ip"], self.qbt.prefs["announce_port"]), ("", 0))

    def test_restore_skips_user_edited_ip_while_proxy_on(self):
        session = self.apply_clean()
        self.user_sets(proxy_type="SOCKS5", proxy_bittorrent=True,
                       announce_ip="198.51.100.77")
        report = session.restore()
        self.assertTrue(report.verified, report.notes)
        self.assertEqual(report.skipped_user_modified_fields, ["announce_ip"])
        self.assertEqual(report.restored_fields, ["announce_port"])
        self.assertEqual(self.qbt.prefs["announce_ip"], "198.51.100.77")
        self.assertEqual(self.qbt.prefs["announce_port"], 0)

    def test_restore_skips_user_edited_port_while_anonymous_on(self):
        session = self.apply_clean()
        self.user_sets(anonymous_mode=True, announce_port=6001)
        report = session.restore()
        self.assertTrue(report.verified, report.notes)
        self.assertEqual(report.skipped_user_modified_fields, ["announce_port"])
        self.assertEqual(self.qbt.prefs["announce_ip"], "")
        self.assertEqual(self.qbt.prefs["announce_port"], 6001)

    def test_restore_keeps_both_user_edits_under_restrictions(self):
        session = self.apply_clean()
        self.user_sets(anonymous_mode=True, proxy_type="SOCKS5", proxy_bittorrent=True,
                       announce_ip="198.51.100.77", announce_port=6001)
        before = len(self.qbt.preference_writes)
        report = session.restore()
        self.assertTrue(report.verified, report.notes)
        self.assertEqual(report.restored_fields, [])
        self.assertEqual(sorted(report.skipped_user_modified_fields),
                         ["announce_ip", "announce_port"])
        self.assertEqual(len(self.qbt.preference_writes), before, "no writes over user edits")
        self.assertEqual((self.qbt.prefs["announce_ip"], self.qbt.prefs["announce_port"]),
                         ("198.51.100.77", 6001))

    def test_crash_recovery_restores_even_after_restart_with_restrictions_on(self):
        # Override persisted to qBittorrent settings; restrictions turned on meanwhile.
        # Crash recovery through the state file must still revoke the stale override.
        self.start()
        session = OverrideSession(self.client(), state_path=self.state_path())
        session.apply("203.0.113.50", 45000)
        self.user_sets(proxy_type="SOCKS5", proxy_bittorrent=True, anonymous_mode=True)
        self.qbt.reload_from_disk()
        self.assertEqual(self.qbt.prefs["announce_port"], 45000)
        report = restore_from_state(self.client(), self.state_path())
        self.assertTrue(report.verified, report.notes)
        self.assertEqual((self.qbt.prefs["announce_ip"], self.qbt.prefs["announce_port"]), ("", 0))

    def test_session_context_manager_closes_under_restrictions(self):
        self.start()
        with OverrideSession(self.client(), state_path=self.state_path()) as session:
            session.apply("203.0.113.50", 45000)
            self.user_sets(anonymous_mode=True)
        self.assertEqual((self.qbt.prefs["announce_ip"], self.qbt.prefs["announce_port"]), ("", 0))
        self.assertFalse(load_state(self.state_path()).active)


class ApplyRestoreTests(OverrideCase):
    def test_apply_writes_both_fields_in_one_call_and_leaves_listen_port(self):
        self.start()
        session = OverrideSession(self.client(), state_path=self.state_path())
        rec = session.apply("203.0.113.50", 45000)
        self.assertEqual((rec.last_ip, rec.last_port), ("203.0.113.50", 45000))
        self.assertEqual((rec.baseline_ip, rec.baseline_port), ("", 0))
        self.assertEqual(rec.listen_port, 6881)
        self.assertEqual(self.qbt.preference_writes,
                         [{"announce_ip": "203.0.113.50", "announce_port": 45000}])
        self.assertEqual(self.qbt.prefs["listen_port"], 6881)

    def test_restore_returns_to_baseline_and_deactivates(self):
        self.start()
        session = OverrideSession(self.client(), state_path=self.state_path())
        session.apply("203.0.113.50", 45000)
        report = session.restore()
        self.assertTrue(report.verified)
        self.assertEqual(sorted(report.restored_fields), ["announce_ip", "announce_port"])
        self.assertEqual(report.skipped_user_modified_fields, [])
        self.assertEqual((self.qbt.prefs["announce_ip"], self.qbt.prefs["announce_port"]), ("", 0))
        self.assertFalse(load_state(self.state_path()).active)

    def test_mapping_update_keeps_original_baseline(self):
        self.start()
        session = OverrideSession(self.client(), state_path=self.state_path())
        first = session.apply("203.0.113.50", 45000)
        second = session.apply("203.0.113.50", 46000)
        self.assertEqual((second.baseline_ip, second.baseline_port), ("", 0))
        self.assertEqual((second.last_ip, second.last_port), ("203.0.113.50", 46000))
        session.restore()
        self.assertEqual((self.qbt.prefs["announce_ip"], self.qbt.prefs["announce_port"]), ("", 0))

    def test_restore_without_any_override_is_a_noop(self):
        self.start()
        session = OverrideSession(self.client())
        report = session.restore()
        self.assertTrue(report.verified)
        self.assertEqual(report.restored_fields, [])
        self.assertEqual(self.qbt.preference_writes, [])

    def test_state_file_never_contains_credentials(self):
        self.qbt = FakeQBittorrent(self.box.path("qbt.json"), username="admin",
                                   password="s3cret", empty_status=204)
        session = OverrideSession(self.client(username="admin", password="s3cret"),
                                  state_path=self.state_path())
        session.apply("203.0.113.50", 45000)
        text = self.state_path().read_text(encoding="utf-8")
        self.assertNotIn("s3cret", text)
        self.assertNotIn("password", text.lower())
        self.assertNotIn("admin", text.lower())

    def test_apply_rejects_invalid_targets(self):
        self.start()
        session = OverrideSession(self.client())
        for ip, port in (("", 45000), ("0.0.0.0", 45000), ("224.0.0.1", 45000),
                         ("203.0.113.50", 0), ("203.0.113.50", 70000),
                         ("203.0.113.50", True), ("not-an-ip", 45000)):
            with self.subTest(ip=ip, port=port), self.assertRaises(ValueError):
                session.apply(ip, port)
        self.assertEqual(self.qbt.preference_writes, [])

    def test_apply_refused_when_capability_gap(self):
        self.start()
        self.qbt.build_info["libtorrent"] = "2.0.10"
        session = OverrideSession(self.client())
        with self.assertRaises(OverrideError):
            session.apply("203.0.113.50", 45000)
        self.assertEqual(self.qbt.preference_writes, [])

    def test_expected_listen_port_mismatch_refused(self):
        self.start(prefs={"listen_port": 52100})
        session = OverrideSession(self.client())
        with self.assertRaises(OverrideError):
            session.apply("203.0.113.50", 45000, expected_listen_port=6881)
        self.assertEqual(self.qbt.preference_writes, [])
        ok = session.apply("203.0.113.50", 45000, expected_listen_port=52100)
        self.assertTrue(ok.active)

    def test_apply_with_204_login_session(self):
        self.qbt = FakeQBittorrent(self.box.path("qbt.json"), username="admin",
                                   password="s3cret", empty_status=204)
        session = OverrideSession(self.client(username="admin", password="s3cret"),
                                  state_path=self.state_path())
        session.apply("203.0.113.50", 45000)
        report = session.restore()
        self.assertTrue(report.verified)


class UserEditProtectionTests(OverrideCase):
    def setUp(self) -> None:
        super().setUp()
        self.start()
        self.session = OverrideSession(self.client(), state_path=self.state_path())
        self.session.apply("203.0.113.50", 45000)

    def test_user_changed_ip_only_is_preserved_port_restored(self):
        self.user_sets(announce_ip="198.51.100.77")
        report = self.session.restore()
        self.assertTrue(report.verified)
        self.assertEqual(report.skipped_user_modified_fields, ["announce_ip"])
        self.assertEqual(report.restored_fields, ["announce_port"])
        self.assertEqual(self.qbt.prefs["announce_ip"], "198.51.100.77")
        self.assertEqual(self.qbt.prefs["announce_port"], 0)
        self.assertEqual(report.current_ip, "198.51.100.77")

    def test_user_changed_port_only_is_preserved_ip_restored(self):
        self.user_sets(announce_port=6881)
        report = self.session.restore()
        self.assertTrue(report.verified)
        self.assertEqual(report.skipped_user_modified_fields, ["announce_port"])
        self.assertEqual(report.restored_fields, ["announce_ip"])
        self.assertEqual((self.qbt.prefs["announce_ip"], self.qbt.prefs["announce_port"]), ("", 6881))

    def test_user_changed_both_no_write_happens(self):
        self.user_sets(announce_ip="198.51.100.77", announce_port=6001)
        before = len(self.qbt.preference_writes)
        report = self.session.restore()
        self.assertTrue(report.verified)
        self.assertEqual(report.restored_fields, [])
        self.assertEqual(sorted(report.skipped_user_modified_fields),
                         ["announce_ip", "announce_port"])
        self.assertEqual(len(self.qbt.preference_writes), before)
        self.assertEqual((self.qbt.prefs["announce_ip"], self.qbt.prefs["announce_port"]),
                         ("198.51.100.77", 6001))

    def test_apply_after_user_change_raises_conflict_without_writing(self):
        self.user_sets(announce_port=6001)
        before = len(self.qbt.preference_writes)
        with self.assertRaises(OverrideConflict):
            self.session.apply("203.0.113.51", 46000)
        self.assertEqual(len(self.qbt.preference_writes), before)
        self.assertEqual(self.qbt.prefs["announce_port"], 6001)

    def test_user_reset_to_baseline_is_not_reported_as_skipped(self):
        self.user_sets(announce_ip="", announce_port=0)
        report = self.session.restore()
        self.assertTrue(report.verified)
        self.assertEqual((report.restored_fields, report.skipped_user_modified_fields), ([], []))

    def test_invalid_user_values_skipped_without_raising(self):
        # New contract: raw-value compare; illegal user values must not raise ValueError.
        for bad in ("bad-ip", None, -1, "abc"):
            with self.subTest(bad=bad):
                self.start()
                session = OverrideSession(self.client())
                session.apply("203.0.113.50", 45000)
                self.user_sets(announce_ip=bad)
                report = session.restore()
                self.assertIn("announce_ip", report.skipped_user_modified_fields)
                self.assertEqual(self.qbt.prefs["announce_ip"], bad)
                self.assertEqual(self.qbt.prefs["announce_port"], 0)
                self.qbt.close()
                self.qbt = None


class PersistenceTests(OverrideCase):
    def test_crash_recovery_from_state_file_restores_baseline(self):
        self.start()
        session = OverrideSession(self.client(), state_path=self.state_path())
        session.apply("203.0.113.50", 45000)
        # Simulated abnormal exit: state file and persisted prefs survive on disk.
        self.qbt.reload_from_disk()
        self.assertEqual(self.qbt.prefs["announce_port"], 45000)
        fresh_client = self.client()
        report = restore_from_state(fresh_client, self.state_path())
        self.assertTrue(report.verified)
        self.assertEqual((self.qbt.prefs["announce_ip"], self.qbt.prefs["announce_port"]), ("", 0))

    def test_restore_from_state_rejects_other_instance(self):
        self.start()
        session = OverrideSession(self.client(), state_path=self.state_path())
        session.apply("203.0.113.50", 45000)
        other = FakeQBittorrent(self.box.path("other.json"), empty_status=204)
        try:
            with self.assertRaises(OverrideConflict):
                restore_from_state(QBittorrentWebClient(other.base_url), self.state_path())
            self.assertEqual(other.preference_writes, [])
        finally:
            other.close()

    def test_restart_with_active_state_does_not_rebaseline(self):
        # New contract: constructing a session over an active state file must keep the
        # original baseline; a later apply must never adopt our own override as baseline.
        self.start()
        first = OverrideSession(self.client(), state_path=self.state_path())
        first.apply("203.0.113.50", 45000)
        second = OverrideSession(self.client(), state_path=self.state_path())
        rec = second.apply("203.0.113.51", 46000)
        self.assertEqual((rec.baseline_ip, rec.baseline_port), ("", 0))
        second.restore()
        self.assertEqual((self.qbt.prefs["announce_ip"], self.qbt.prefs["announce_port"]), ("", 0))

    def test_restart_with_active_state_restore_only(self):
        self.start()
        OverrideSession(self.client(), state_path=self.state_path()).apply("203.0.113.50", 45000)
        second = OverrideSession(self.client(), state_path=self.state_path())
        report = second.restore()
        self.assertTrue(report.verified)
        self.assertEqual((self.qbt.prefs["announce_ip"], self.qbt.prefs["announce_port"]), ("", 0))

    def test_corrupt_state_file_raises_override_error_and_keeps_file(self):
        self.start()
        state = self.state_path()
        state.parent.mkdir(parents=True, exist_ok=True)
        state.write_text("{not json", encoding="utf-8")
        before = state.read_text(encoding="utf-8")
        try:
            session = OverrideSession(self.client(), state_path=state)
            # Either construction or first use must fail with a clear OverrideError.
            session.apply("203.0.113.50", 45000)
            self.fail("corrupt state file was silently accepted")
        except OverrideError:
            pass
        self.assertEqual(state.read_text(encoding="utf-8"), before)
        self.assertEqual(self.qbt.preference_writes, [])

    def test_state_write_failure_prevents_dispatch(self):
        # New contract: persist pending state BEFORE calling setPreferences.
        self.start()
        state = self.box.root / "afile" / "state.json"
        (self.box.root / "afile").write_text("i am a file, not a directory", encoding="utf-8")
        session = OverrideSession(self.client(), state_path=state)
        with self.assertRaises(OverrideError):
            session.apply("203.0.113.50", 45000)
        self.assertEqual(self.qbt.preference_writes, [])
        self.assertEqual((self.qbt.prefs["announce_ip"], self.qbt.prefs["announce_port"]), ("", 0))

    def test_restore_failure_keeps_override_active_and_retryable(self):
        # New contract: failed restore keeps active=True in memory AND in the state file.
        self.start()
        session = OverrideSession(self.client(), state_path=self.state_path())
        session.apply("203.0.113.50", 45000)
        self.qbt.apply_writes = False       # server acks but does not change prefs
        report = session.restore()
        self.assertFalse(report.verified)
        self.assertTrue(load_state(self.state_path()).active)
        self.assertEqual((self.qbt.prefs["announce_ip"], self.qbt.prefs["announce_port"]),
                         ("203.0.113.50", 45000))
        self.qbt.apply_writes = True
        retry = session.restore()
        self.assertTrue(retry.verified)
        self.assertEqual((self.qbt.prefs["announce_ip"], self.qbt.prefs["announce_port"]), ("", 0))
        self.assertFalse(load_state(self.state_path()).active)

    def test_restore_transport_failure_keeps_state_active(self):
        self.start()
        session = OverrideSession(self.client(), state_path=self.state_path())
        session.apply("203.0.113.50", 45000)
        self.qbt.reject_set_preferences = 500
        with self.assertRaises(WebAPIError):
            session.restore()
        self.assertTrue(load_state(self.state_path()).active)
        self.qbt.reject_set_preferences = 0
        self.assertTrue(session.restore().verified)

    def test_restore_after_qbt_restart_with_new_launch_time(self):
        self.start()
        session = OverrideSession(self.client(), state_path=self.state_path())
        session.apply("203.0.113.50", 45000)
        # qBittorrent restarted (new launch_time); override persists in its settings.
        self.qbt.process_info["launch_time"] = 1700009999
        report = session.restore()
        self.assertTrue(report.verified)
        self.assertTrue(any("restart" in note.lower() for note in report.notes),
                        report.notes)

    def test_4xx_on_update_keeps_previous_override_active(self):
        # New contract: a rejected (4xx) update of an ACTIVE override must not destroy it;
        # baseline and last_* stay, pending_* is cleared, and a later restore still works.
        self.start()
        session = OverrideSession(self.client(), state_path=self.state_path())
        session.apply("203.0.113.50", 45000)
        self.qbt.reject_set_preferences = 403
        self.qbt.reject_port = 47000
        with self.assertRaises(WebAPIError) as ctx:
            session.apply("203.0.113.50", 47000)
        self.assertEqual(ctx.exception.status, 403)
        rec = load_state(self.state_path())
        self.assertTrue(rec.active)
        self.assertEqual((rec.baseline_ip, rec.baseline_port), ("", 0))
        self.assertEqual((rec.last_ip, rec.last_port), ("203.0.113.50", 45000))
        self.assertIsNone(rec.pending_port)
        self.assertEqual((self.qbt.prefs["announce_ip"], self.qbt.prefs["announce_port"]),
                         ("203.0.113.50", 45000))
        self.qbt.reject_set_preferences = 0
        self.qbt.reject_port = 0
        report = session.restore()
        self.assertTrue(report.verified)
        self.assertEqual((self.qbt.prefs["announce_ip"], self.qbt.prefs["announce_port"]), ("", 0))

    # ---------------------------------------------- state file read errors are retryable
    def test_state_read_oserror_is_retryable(self):
        """A temporarily unreadable state file must not be silently reset or overwritten;
        the underlying error surfaces and a later attempt with a readable file works."""
        self.start()
        session = OverrideSession(self.client(), state_path=self.state_path())
        session.apply("203.0.113.50", 45000)
        original = self.state_path().read_text(encoding="utf-8")

        import builtins

        real_open = builtins.open

        def failing_open(path, *args, **kwargs):
            if str(path) == str(self.state_path()):
                raise PermissionError(13, "denied by test")
            return real_open(path, *args, **kwargs)

        with mock.patch("builtins.open", side_effect=failing_open):
            with self.assertRaises(OSError):
                load_state(self.state_path())
            with self.assertRaises(OSError):
                restore_from_state(self.client(), self.state_path())
            # The unreadable file must be left untouched (still the original content).
            with real_open(self.state_path(), encoding="utf-8") as fh:
                self.assertEqual(fh.read(), original)
            # No writes happened while the file was unreadable.
            self.assertEqual((self.qbt.prefs["announce_ip"], self.qbt.prefs["announce_port"]),
                             ("203.0.113.50", 45000))

        # Retry once the file is readable again.
        report = restore_from_state(self.client(), self.state_path())
        self.assertTrue(report.verified)
        self.assertEqual((self.qbt.prefs["announce_ip"], self.qbt.prefs["announce_port"]), ("", 0))

    def test_session_over_oserror_state_file_does_not_write(self):
        self.start()
        self.state_path().parent.mkdir(parents=True, exist_ok=True)
        self.state_path().write_text("{}", encoding="utf-8")

        import builtins

        real_open = builtins.open

        def failing_open(path, *args, **kwargs):
            if str(path) == str(self.state_path()):
                raise PermissionError(13, "denied by test")
            return real_open(path, *args, **kwargs)

        with mock.patch("builtins.open", side_effect=failing_open):
            try:
                session = OverrideSession(self.client(), state_path=self.state_path())
                session.apply("203.0.113.50", 45000)
                self.fail("unreadable state file was silently accepted")
            except OSError:
                pass
            self.assertEqual(self.qbt.preference_writes, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)

"""CLI behaviour via real subprocess (`py -m qbt_punch ...`) against loopback fixtures.

Proves exit codes and JSON output, and that the read-only commands do not write prefs.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from support.fake_qbt import FakeQBittorrent  # noqa: E402
from support.harness import PROJECT_ROOT, TempSandbox  # noqa: E402
from support.stun_server import Behaviour, StunCluster, StunServer  # noqa: E402

from qbt_punch.override import OverrideSession  # noqa: E402
from qbt_punch.webapi import QBittorrentWebClient  # noqa: E402


def run_cli(*args: str, timeout: float = 40.0) -> "subprocess.CompletedProcess[str]":
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.run(
        [sys.executable, "-m", "qbt_punch", *args],
        cwd=str(PROJECT_ROOT), env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout,
    )


class CliProbeTests(unittest.TestCase):
    def test_probe_consistent_exit_zero_and_json(self):
        with StunCluster(2, mapping=("203.0.113.20", 40000)) as cluster:
            ep = cluster.endpoints
            proc = run_cli("probe", "--server", ep[0], "--server", ep[1],
                           "--timeout", "1.5", "--expected-port", "6881")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)
            self.assertTrue(data["consistent"])
            self.assertEqual(data["code"], "ok")
            self.assertEqual(data["candidate"], {"ip": "203.0.113.20", "port": 40000})
            self.assertTrue(data["port_rewritten"])
            self.assertEqual((data["ok_count"], data["total_count"]), (2, 2))

    def test_probe_conflict_exit_two(self):
        with StunCluster(2, behaviour=Behaviour.ECHO) as cluster:
            proc = run_cli("probe", "--server", cluster.endpoints[0],
                           "--server", cluster.endpoints[1], "--timeout", "1.5")
            self.assertEqual(proc.returncode, 2, proc.stderr)
            data = json.loads(proc.stdout)
            self.assertFalse(data["consistent"])
            self.assertEqual(data["code"], "mapping_conflict")

    def test_probe_timeout_exit_two(self):
        with StunServer(behaviour=Behaviour.SILENT) as silent, \
                StunServer(mapping=("203.0.113.20", 40000)) as good:
            proc = run_cli("probe", "--server", good.state.address,
                           "--server", silent.state.address, "--timeout", "0.4")
            self.assertEqual(proc.returncode, 2, proc.stderr)
            data = json.loads(proc.stdout)
            self.assertFalse(data["consistent"])
            self.assertEqual(data["ok_count"], 1)

    def test_probe_non_loopback_refused_exit_one_json_error(self):
        proc = run_cli("probe", "--server", "8.8.8.8:19302")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("error", json.loads(proc.stderr))
        self.assertNotIn("Traceback", proc.stderr)

    def test_probe_missing_server_is_usage_error(self):
        proc = run_cli("probe")
        self.assertNotEqual(proc.returncode, 0)


class CliCheckRestoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.box = TempSandbox()
        self.addCleanup(self.box.cleanup)
        self.qbt = None
        self.servers_with_cleanup = []

    def tearDown(self) -> None:
        if self.qbt is not None:
            self.qbt.close()

    def start(self, **kw) -> FakeQBittorrent:
        self.qbt = FakeQBittorrent(self.box.path("qbt.json"), **kw)
        return self.qbt

    def test_check_ok_on_204_server_exit_zero(self):
        self.start()
        proc = run_cli("check", "--url", self.qbt.base_url)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(proc.stdout)
        self.assertTrue(report["ok"])
        self.assertEqual(report["announce_port"], 0)
        self.assertEqual(self.qbt.preference_writes, [])

    def test_check_reports_gap_for_old_libtorrent(self):
        self.start()
        self.qbt.build_info["libtorrent"] = "2.0.10"
        proc = run_cli("check", "--url", self.qbt.base_url)
        self.assertEqual(proc.returncode, 2, proc.stderr)
        report = json.loads(proc.stdout)
        self.assertFalse(report["ok"])
        self.assertTrue(any("2.0.11" in g for g in report["gaps"]))

    def test_check_reports_proxy_and_anonymous_gaps(self):
        self.start(prefs={"proxy_type": "SOCKS5", "proxy_bittorrent": True,
                          "anonymous_mode": True})
        proc = run_cli("check", "--url", self.qbt.base_url)
        self.assertEqual(proc.returncode, 2, proc.stderr)
        report = json.loads(proc.stdout)
        self.assertFalse(report["ok"])
        self.assertTrue(any("proxy" in g for g in report["gaps"]))
        self.assertTrue(any("nonymous" in g for g in report["gaps"]))
        self.assertEqual(self.qbt.preference_writes, [])

    def test_check_with_204_session_login(self):
        self.start(username="admin", password="s3cret", empty_status=204)
        proc = run_cli("check", "--url", self.qbt.base_url,
                       "--username", "admin", "--password", "s3cret")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(json.loads(proc.stdout)["ok"])

    def test_check_unreachable_server_exit_one(self):
        proc = run_cli("check", "--url", "http://127.0.0.1:1", "--timeout", "0.5")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("error", json.loads(proc.stderr))
        self.assertNotIn("Traceback", proc.stderr)

    def test_restore_from_state_file_exit_zero_and_baseline_back(self):
        self.start(prefs={"announce_ip": "", "announce_port": 0, "listen_port": 52100})
        state = self.box.path("state/override.json")
        client = QBittorrentWebClient(self.qbt.base_url)
        OverrideSession(client, state_path=state).apply("203.0.113.50", 45000)
        self.assertEqual(self.qbt.prefs["announce_port"], 45000)
        proc = run_cli("restore", "--url", self.qbt.base_url, "--state-file", str(state))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(proc.stdout)
        self.assertTrue(report["verified"])
        self.assertEqual(sorted(report["restored_fields"]), ["announce_ip", "announce_port"])
        self.assertEqual((self.qbt.prefs["announce_ip"], self.qbt.prefs["announce_port"]), ("", 0))
        self.assertEqual(self.qbt.prefs["listen_port"], 52100)

    def test_restore_cli_preserves_user_modified_field(self):
        self.start()
        state = self.box.path("state/override.json")
        client = QBittorrentWebClient(self.qbt.base_url)
        OverrideSession(client, state_path=state).apply("203.0.113.50", 45000)
        self.qbt.prefs["announce_ip"] = "198.51.100.77"
        proc = run_cli("restore", "--url", self.qbt.base_url, "--state-file", str(state))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(proc.stdout)
        self.assertEqual(report["skipped_user_modified_fields"], ["announce_ip"])
        self.assertEqual(self.qbt.prefs["announce_ip"], "198.51.100.77")
        self.assertEqual(self.qbt.prefs["announce_port"], 0)

    def test_restore_missing_state_file_is_clean_error(self):
        self.start()
        proc = run_cli("restore", "--url", self.qbt.base_url,
                       "--state-file", str(self.box.path("missing.json")))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("error", json.loads(proc.stderr))
        self.assertNotIn("Traceback", proc.stderr)
        self.assertEqual(self.qbt.preference_writes, [])

    def test_restore_corrupt_state_file_is_clean_error(self):
        self.start()
        state = self.box.path("bad.json")
        state.write_text("{broken", encoding="utf-8")
        proc = run_cli("restore", "--url", self.qbt.base_url, "--state-file", str(state))
        self.assertEqual(proc.returncode, 1)
        self.assertIn("error", json.loads(proc.stderr))
        self.assertNotIn("Traceback", proc.stderr)
        self.assertEqual(self.qbt.preference_writes, [])

    def test_restore_state_from_other_instance_is_clean_error(self):
        self.start()
        other = FakeQBittorrent(self.box.path("other.json"), prefs={})
        try:
            state = self.box.path("state/override.json")
            OverrideSession(QBittorrentWebClient(self.qbt.base_url), state_path=state).apply(
                "203.0.113.50", 45000)
            proc = run_cli("restore", "--url", other.base_url, "--state-file", str(state))
            self.assertEqual(proc.returncode, 1)
            self.assertIn("error", json.loads(proc.stderr))
            self.assertNotIn("Traceback", proc.stderr)
            self.assertEqual(other.preference_writes, [])
        finally:
            other.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)

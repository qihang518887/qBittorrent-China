"""qbt_punch.webapi tests against the loopback FakeQBittorrent stand-in.

Real qBittorrent answers successful "empty result" actions with HTTP 204 No Content
(webapplication.cpp:404-407: `if (result.data.isNull()) response.status = {.code = 204}`).
loginAction (authcontroller.cpp:47/54) and setPreferencesAction (appcontroller.cpp:548)
never call setResult(), so the real client must accept 204 for both. 200/202 compatibility
and failure statuses are covered as well.

These are stand-in results. The status codes the stand-in returns were derived from
source, not measured on a running qBittorrent.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from support.fake_qbt import FakeQBittorrent  # noqa: E402
from support.harness import TempSandbox  # noqa: E402

from qbt_punch.webapi import QBittorrentWebClient, WebAPIError  # noqa: E402


class WebAPITestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.box = TempSandbox()
        self.addCleanup(self.box.cleanup)
        self.qbt = None
        self.client = None

    def tearDown(self) -> None:
        if self.qbt is not None:
            self.qbt.close()

    def start(self, *, empty_status: int = 204, login: bool = False, **prefs) -> FakeQBittorrent:
        kwargs = {}
        if login:
            kwargs.update(username="admin", password="s3cret")
        self.qbt = FakeQBittorrent(
            self.box.path("qbt.json"), prefs=prefs or None, empty_status=empty_status, **kwargs
        )
        if login:
            self.client = QBittorrentWebClient(
                self.qbt.base_url, username="admin", password="s3cret"
            )
        else:
            self.client = QBittorrentWebClient(self.qbt.base_url)
        return self.qbt

    def statuses(self) -> list[tuple[str, int]]:
        return list(self.qbt.status_log)


class UrlAndSessionTests(WebAPITestCase):
    def test_refuses_non_loopback_hosts(self):
        for url in ("http://192.168.1.10:8080", "http://example.com:8080",
                    "https://8.8.8.8", "http://10.0.0.1:8080"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                QBittorrentWebClient(url)

    def test_refuses_path_prefix_and_bad_scheme(self):
        for url in ("ftp://127.0.0.1:8080", "http://127.0.0.1:8080/api", "not-a-url"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                QBittorrentWebClient(url)

    def test_localhost_ipv6_and_port_accepted(self):
        self.assertEqual(QBittorrentWebClient("http://127.0.0.1:8080").base_url,
                         "http://127.0.0.1:8080")
        self.assertEqual(QBittorrentWebClient("http://[::1]:8080").base_url,
                         "http://[::1]:8080")
        self.assertTrue(QBittorrentWebClient("http://localhost:8080").base_url.endswith(":8080"))

    def test_get_preferences_round_trip(self):
        self.start(announce_ip="", announce_port=0, listen_port=52100)
        prefs = self.client.get_preferences()
        self.assertEqual(prefs["listen_port"], 52100)
        self.assertEqual(self.statuses(), [("/api/v2/app/preferences", 200)])

    def test_set_preferences_sends_json_form_field(self):
        self.start()
        self.client.set_preferences({"announce_ip": "127.0.0.1", "announce_port": 45000})
        self.assertEqual(self.qbt.preference_writes,
                         [{"announce_ip": "127.0.0.1", "announce_port": 45000}])
        self.assertEqual(self.qbt.prefs["announce_port"], 45000)
        self.assertEqual(self.qbt.prefs["listen_port"], 6881)   # untouched

    def test_empty_patch_rejected_locally(self):
        self.start()
        with self.assertRaises(ValueError):
            self.client.set_preferences({})
        self.assertEqual(self.qbt.requests, [])

    def test_no_origin_or_referer_headers_sent(self):
        self.start()
        self.client.get_preferences()
        headers = self.qbt.received_headers[-1]
        lowered = {k.lower() for k in headers}
        self.assertNotIn("origin", lowered)
        self.assertNotIn("referer", lowered)
        self.assertEqual(headers.get("Host"), f"127.0.0.1:{self.qbt.port}")

    def test_http_proxy_env_does_not_divert_loopback_requests(self):
        self.start()
        # A dead proxy would break the call if http.client honoured these variables.
        env = {"HTTP_PROXY": "http://127.0.0.1:1", "HTTPS_PROXY": "http://127.0.0.1:1",
               "ALL_PROXY": "http://127.0.0.1:1", "NO_PROXY": ""}
        with mock.patch.dict(os.environ, env):
            self.assertEqual(self.client.get_preferences()["listen_port"], 6881)


class LoginAndStatusTests(WebAPITestCase):
    def test_login_204_with_sid_cookie_is_success(self):
        """Real loginAction returns 204 + Set-Cookie QBT_SID_<port>. Must be accepted."""
        self.start(empty_status=204, login=True)
        self.client.login()
        self.assertEqual(self.statuses()[0], ("/api/v2/auth/login", 204))
        # The cookie must be stored and sent on the next request.
        prefs = self.client.get_preferences()
        self.assertEqual(prefs["listen_port"], 6881)
        self.assertIn("QBT_SID_", self.qbt.received_headers[-1].get("Cookie", ""))

    def test_login_204_without_sid_cookie_is_failure(self):
        self.start(empty_status=204, login=True)
        self.qbt.login_sets_cookie = False
        with self.assertRaises(WebAPIError) as ctx:
            self.client.login()
        self.assertEqual(ctx.exception.status, 204)

    def test_login_200_empty_body_and_legacy_ok_accepted(self):
        self.start(empty_status=200, login=True)
        self.client.login()
        self.assertEqual(self.statuses()[0], ("/api/v2/auth/login", 200))
        self.client.get_preferences()

    def test_login_wrong_password_401_raises_with_status(self):
        self.start(empty_status=204, login=True)
        self.client.password = "wrong"
        with self.assertRaises(WebAPIError) as ctx:
            self.client.login()
        self.assertEqual(ctx.exception.status, 401)

    def test_automatic_login_before_first_request(self):
        self.start(empty_status=204, login=True)
        self.client.get_preferences()   # no explicit login()
        paths = [p for _, p in self.qbt.requests]
        self.assertEqual(paths[:2], ["/api/v2/auth/login", "/api/v2/app/preferences"])
        self.assertNotIn("401", str(self.qbt.status_log))

    def test_set_preferences_204_is_success(self):
        self.start(empty_status=204)
        self.client.set_preferences({"announce_ip": "127.0.0.1", "announce_port": 45000})
        self.assertEqual(self.statuses(), [("/api/v2/app/setPreferences", 204)])
        self.assertEqual(self.qbt.prefs["announce_port"], 45000)

    def test_set_preferences_200_and_202_are_compat_success(self):
        for status in (200, 202):
            with self.subTest(status=status):
                self.start(empty_status=status)
                self.client.set_preferences({"announce_port": 45001})
                self.assertEqual(self.qbt.prefs["announce_port"], 45001)
                self.qbt.close()
                self.qbt = None

    def test_4xx_and_5xx_raise_with_actual_status(self):
        for status in (400, 403, 500, 503):
            with self.subTest(status=status):
                self.start(empty_status=200)
                self.qbt.reject_set_preferences = status
                with self.assertRaises(WebAPIError) as ctx:
                    self.client.set_preferences({"announce_port": 45002})
                self.assertEqual(ctx.exception.status, status)
                self.qbt.close()
                self.qbt = None

    def test_401_triggers_one_relogin_and_retry(self):
        self.start(empty_status=204, login=True)
        self.client.login()
        self.qbt.expire_next_request = True   # next GET -> 401
        prefs = self.client.get_preferences()
        self.assertEqual(prefs["listen_port"], 6881)
        logins = [p for _, p in self.qbt.requests if p == "/api/v2/auth/login"]
        self.assertEqual(len(logins), 2, "expected initial login + one re-login")

    def test_persistent_401_raises_401_and_does_not_loop(self):
        self.start(empty_status=204, login=True)
        self.client.login()
        self.qbt.always_401 = True
        with self.assertRaises(WebAPIError) as ctx:
            self.client.get_preferences()
        self.assertEqual(ctx.exception.status, 401)
        logins = [p for _, p in self.qbt.requests if p == "/api/v2/auth/login"]
        self.assertEqual(len(logins), 2)

    # ------------------------------------------------ session expiry: 403 re-login once
    def test_session_expiry_403_relogins_once_and_recovers(self):
        """Same-password client: one 403 on a non-auth path -> exactly one re-login,
        then the original request succeeds. Only one transient fault is injected."""
        self.start(empty_status=204, login=True)
        self.client.login()
        self.assertEqual(self.qbt.login_count(), 1)
        self.qbt.expire_status = 403
        self.qbt.expire_next_count = 1        # exactly one request fails with 403
        prefs = self.client.get_preferences()
        self.assertEqual(prefs["listen_port"], 6881)
        self.assertEqual(self.qbt.login_count(), 2, "expected initial + exactly one re-login")
        # Sequence: 403 on the first request, login, then a successful retry.
        tail = [(m, p, s) for (m, p), (_, s) in zip(self.qbt.requests, self.qbt.status_log)][-3:]
        self.assertIn(("/api/v2/auth/login", 204), [(p, s) for _, p, s in tail])

    def test_session_expiry_403_retries_at_most_once_per_request(self):
        """Persistent 403: one re-login attempt per request, then raise. No retry storm."""
        self.start(empty_status=204, login=True)
        self.client.login()
        self.assertEqual(self.qbt.login_count(), 1)
        self.qbt.persistent_expire_status = 403
        for _ in range(3):
            with self.assertRaises(WebAPIError) as ctx:
                self.client.get_preferences()
            self.assertEqual(ctx.exception.status, 403)
        # 1 initial login + at most 1 re-login per failing request (3 requests).
        self.assertLessEqual(self.qbt.login_count(), 1 + 3)
        # Each request must have produced at most 2 preference GETs (original + one retry).
        pref_gets = [p for _, p in self.qbt.requests if p == "/api/v2/app/preferences"]
        self.assertLessEqual(len(pref_gets), 6)

    def test_403_is_not_retried_for_api_key_client(self):
        self.qbt = FakeQBittorrent(self.box.path("key.json"), api_key="k-9", empty_status=204)
        self.client = QBittorrentWebClient(self.qbt.base_url, api_key="k-9")
        self.qbt.persistent_expire_status = 403
        with self.assertRaises(WebAPIError) as ctx:
            self.client.get_preferences()
        self.assertEqual(ctx.exception.status, 403)
        self.assertEqual(self.qbt.login_count(), 0, "api-key client must never log in")

    def test_401_still_relogins_once(self):
        self.start(empty_status=204, login=True)
        self.client.login()
        self.qbt.expire_status = 401
        self.qbt.expire_next_count = 1
        self.assertEqual(self.client.get_preferences()["listen_port"], 6881)
        self.assertEqual(self.qbt.login_count(), 2)

    # ------------------------------------------- idempotent login with an existing session
    def test_repeat_login_204_without_new_cookie_is_success(self):
        """authcontroller.cpp:45-49: an account that already has a session gets 204 with
        no new Set-Cookie. A repeat login() by an already-logged-in client must succeed."""
        self.start(empty_status=204, login=True)
        self.client.login()
        self.assertTrue(self.client._logged_in)
        self.qbt.session_valid = True       # server now short-circuits: 204, no cookie
        self.client.login()                  # must not raise
        self.assertEqual(self.qbt.login_count(), 2)
        # The previously obtained session cookie still works.
        self.assertEqual(self.client.get_preferences()["listen_port"], 6881)

    def test_first_login_204_without_cookie_still_fails(self):
        """A first login (no prior session) must not accept a cookie-less 204."""
        self.start(empty_status=204, login=True)
        self.qbt.login_sets_cookie = False
        with self.assertRaises(WebAPIError) as ctx:
            self.client.login()
        self.assertEqual(ctx.exception.status, 204)

    def test_api_key_bearer_header(self):
        self.qbt = FakeQBittorrent(self.box.path("key.json"), api_key="k-123", empty_status=200)
        self.client = QBittorrentWebClient(self.qbt.base_url, api_key="k-123")
        self.client.get_preferences()
        self.assertEqual(self.qbt.received_headers[-1].get("Authorization"), "Bearer k-123")

    def test_build_info_and_process_info(self):
        self.start()
        self.assertEqual(self.client.build_info()["libtorrent"], "2.1.0")
        self.assertEqual(self.client.process_info()["launch_time"], 1700000000)

    def test_invalid_json_body_raises_webapierror_not_json_error(self):
        self.start()
        # A 200 that is not JSON (e.g. captive portal / wrong service on port).
        import http.server, threading

        class Garbage(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                body = b"<html>not json</html>"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                return

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Garbage)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            c = QBittorrentWebClient(f"http://127.0.0.1:{srv.server_address[1]}")
            with self.assertRaises(WebAPIError):
                c.get_preferences()
        finally:
            srv.shutdown()
            srv.server_close()

    def test_transport_error_has_status_none(self):
        import socket as _socket

        s = _socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        c = QBittorrentWebClient(f"http://127.0.0.1:{port}", timeout=0.5)
        with self.assertRaises(WebAPIError) as ctx:
            c.get_preferences()
        self.assertIsNone(ctx.exception.status)


if __name__ == "__main__":
    unittest.main(verbosity=2)

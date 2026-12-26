"""Stand-in qBittorrent Web API server (loopback only) with persistent preferences.

Purpose: exercise `qbt_punch.webapi` / `override` / `manager` against an HTTP server that
behaves like the real Web UI API, including the property the acceptance rules depend on:
`setPreferences` writes are persisted to a settings file on disk, so a "crashed" client
process must be repaired through the state file rather than by luck.

The preference store is a JSON file in a temp dir. `announce_ip` / `announce_port` /
`listen_port` are real qBittorrent keys; the announce-emitting helper models
`SessionImpl::loadLTSettings()` so tests can check which endpoint the client *would*
report. That model is a stand-in: it is not libtorrent and it is not proof that a real
tracker received anything.
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

from .harness import PROJECT_ROOT  # noqa: F401  (keeps sys.path bootstrap in one place)

DEFAULT_PREFS: dict = {
    "announce_ip": "",
    "announce_port": 0,
    "listen_port": 6881,
    "proxy_type": "None",
    "proxy_bittorrent": False,
    "proxy_peer_connections": False,
    "anonymous_mode": False,
    "current_interface_address": "",
    "current_network_interface": "",
}

DEFAULT_BUILD: dict = {"libtorrent": "2.1.0", "boost": "1.87.0", "qt": "6.8.0"}
DEFAULT_PROCESS: dict = {"launch_time": 1700000000, "pid": 4242}

# Real qBittorrent returns 204 No Content for a successful action whose result data is
# null (webapplication.cpp:404-407 `if (result.data.isNull()) response.status = {204}`).
# loginAction (authcontroller.cpp:47,54) and setPreferencesAction (appcontroller.cpp:548)
# never call setResult(), so both succeed with 204. The stand-in mirrors that by default;
# `empty_status` is configurable so the 200-only assumption can be shown separately.
REAL_EMPTY_STATUS = 204


class FakeQBittorrent(ThreadingHTTPServer):
    """Threaded loopback HTTP server speaking the subset of Web API v2 that qbt_punch uses."""

    daemon_threads = True

    def __init__(
        self,
        settings_path: Path,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        prefs: dict | None = None,
        build_info: dict | None = None,
        process_info: dict | None = None,
        username: str | None = None,
        password: str | None = None,
        api_key: str | None = None,
        require_login: bool = False,
        empty_status: int = REAL_EMPTY_STATUS,
    ) -> None:
        self.settings_path = Path(settings_path)
        merged = dict(DEFAULT_PREFS)
        if prefs:
            merged.update(prefs)
        self.prefs = merged
        self.build_info = dict(build_info or DEFAULT_BUILD)
        self.process_info = dict(process_info or DEFAULT_PROCESS)
        self.username = username
        self.password = password
        self.api_key = api_key
        self.require_login = require_login or username is not None
        self._cookie: str | None = None
        self.lock = threading.Lock()
        self.requests: list[tuple[str, str]] = []
        self.preference_writes: list[dict] = []
        self.received_headers: list[dict] = []
        self.log_requests = True
        # Status code used for "no content" replies. Default mirrors the real server (204).
        self.empty_status = int(empty_status)
        self.status_log: list[tuple[str, int]] = []
        # Fault-injection switches, reset by `clear_faults()`.
        self.apply_writes = True          # False: return 200 but ignore the patch
        self.corrupt_on_write = False     # True: store an invalid announce_ip
        self.reject_set_preferences = 0   # HTTP status to return, 0 = disabled
        self.reject_port = 0              # only reject writes whose announce_port equals this
        self.expire_next_request = False  # True: one 401 to force re-login
        # Session-expiry fault: next N non-login requests answer with `expire_status`.
        self.expire_status = 401          # 401 (real UnauthorizedHTTPError) or 403
        self.expire_next_count = 0        # how many upcoming requests to fail
        self.persistent_expire_status = 0  # non-zero: EVERY non-login request fails this way
        self.session_valid = False        # True: login returns 204 with no new Set-Cookie
        self.always_401 = False           # True: every authorized GET gives 401
        self.login_sets_cookie = True     # False: login 204 without Set-Cookie header
        self._persist()
        super().__init__((host, port), _Handler)
        self.host, self.port = self.server_address[0], self.server_address[1]
        self._thread = threading.Thread(target=self.serve_forever, daemon=True)
        self._thread.start()

    # ------------------------------------------------------------------ helpers
    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def _persist(self) -> None:
        self.settings_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.settings_path.with_name(self.settings_path.name + ".tmp")
        tmp.write_text(
            json.dumps(self.prefs, indent=2, sort_keys=True), encoding="utf-8"
        )
        tmp.replace(self.settings_path)

    def reload_from_disk(self) -> None:
        """Simulate a qBittorrent restart: settings come back from the persisted file."""
        self.prefs = json.loads(self.settings_path.read_text(encoding="utf-8"))

    def clear_faults(self) -> None:
        self.apply_writes = True
        self.corrupt_on_write = False
        self.reject_set_preferences = 0
        self.reject_port = 0
        self.expire_next_request = False
        self.expire_next_count = 0
        self.persistent_expire_status = 0
        self.session_valid = False
        self.always_401 = False
        self.log_requests = True

    def _session_fault_status(self) -> int | None:
        """Status to fail an authorized request with, or None to serve normally."""
        with self.lock:
            if self.persistent_expire_status:
                return self.persistent_expire_status
            if self.expire_next_count > 0:
                self.expire_next_count -= 1
                return self.expire_status
            if self.expire_next_request:
                self.expire_next_request = False
                return self.expire_status
        return None

    def login_count(self) -> int:
        return sum(1 for _, path in self.requests if path == "/api/v2/auth/login")

    def effective_announce(self) -> "tuple[str, int, str]":
        """Model loadLTSettings(): returns (announce_ip, announce_port, note).

        announce_ip == "" -> libtorrent uses the connection source address (unknown here).
        announce_port == 0 -> the listening port is reported instead.
        """
        ip = self.prefs.get("announce_ip") or ""
        port = self.prefs.get("announce_port") or 0
        if port == 0:
            return ip, self.prefs.get("listen_port", 0), "announce_port=0 -> listen_port"
        return ip, port, "explicit announce_port"

    def close(self) -> None:
        self.shutdown()
        self.server_close()
        self._thread.join(timeout=2.0)

    def __enter__(self) -> "FakeQBittorrent":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class _Handler(BaseHTTPRequestHandler):
    server: FakeQBittorrent  # type: ignore[assignment]

    def log_message(self, fmt: str, *args: object) -> None:  # silence stderr noise
        if self.server.log_requests:
            return

    # ---------------------------------------------------------------- plumbing
    def _send(self, status: int, body: bytes = b"", ctype: str = "application/json",
              extra: "list[tuple[str, str]]" | None = None) -> None:
        path = getattr(self, "_tracking_path", "")
        self.send_response(status)
        server = getattr(self, "server", None)
        if server is not None and path:
            with server.lock:
                server.status_log.append((path, status))
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for name, value in extra or []:
            self.send_header(name, value)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _authorized(self) -> bool:
        if not self.server.require_login and not self.server.api_key:
            return True
        auth = self.headers.get("Authorization", "")
        if self.server.api_key and auth == f"Bearer {self.server.api_key}":
            return True
        cookie = self.headers.get("Cookie", "")
        if self.server._cookie is None:
            return False
        # Accept any cookie name; the client echoes back whatever Set-Cookie delivered
        # (real qBittorrent uses QBT_SID_<port>, see webapplication.cpp:77,506).
        return f"={self.server._cookie}" in cookie

    def _body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    # ---------------------------------------------------------------- handlers
    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        self._tracking_path = path
        with self.server.lock:
            self.server.requests.append(("GET", path))
            self.server.received_headers.append(dict(self.headers))
        if path != "/api/v2/auth/login":
            fault = self.server._session_fault_status()
            if fault:
                self._send(fault, b"Unauthorized", "text/plain")
                return
        if self.server.always_401 and path != "/api/v2/auth/login":
            self._send(401, b"Unauthorized", "text/plain")
            return
        if not self._authorized():
            self._send(401, b"Unauthorized", "text/plain")
            return
        if path == "/api/v2/app/preferences":
            self._send(200, json.dumps(self.server.prefs).encode())
        elif path == "/api/v2/app/buildInfo":
            self._send(200, json.dumps(self.server.build_info).encode())
        elif path == "/api/v2/app/processInfo":
            self._send(200, json.dumps(self.server.process_info).encode())
        elif path == "/api/v2/app/webapiVersion":
            self._send(200, b"v2.11.2", "text/plain")
        elif path == "/api/v2/app/version":
            self._send(200, b"v5.0.0", "text/plain")
        else:
            self._send(404, b'{"error":"not found"}')

    def do_POST(self) -> None:
        path = self.path.split("?", 1)[0]
        self._tracking_path = path
        raw = self._body()
        with self.server.lock:
            self.server.requests.append(("POST", path))
            self.server.received_headers.append(dict(self.headers))
        if path == "/api/v2/auth/login":
            form = {k: v[0] for k, v in parse_qs(raw.decode("utf-8", "replace")).items()}
            ok = (
                self.server.username is not None
                and form.get("username") == self.server.username
                and form.get("password") == self.server.password
            )
            if not ok:
                # authcontroller.cpp:58 throws APIError(Unauthorized) ->
                # webapplication.cpp:457-458 UnauthorizedHTTPError -> HTTP 401.
                self._send(401, b"Unauthorized", "text/plain")
                return
            if self.server.session_valid:
                # authcontroller.cpp:45-49: an existing session short-circuits with
                # setStatus(Ok) and no setSessionCookie -> 204 without a new Set-Cookie.
                self._send(self.server.empty_status, b"", "text/plain")
                return
            token = f"tok{int(time.time() * 1000) % 100000}"
            self.server._cookie = token
            # Real loginAction: no setResult() -> null data -> HTTP 204, plus
            # Set-Cookie: QBT_SID_<port>=<sid>. `empty_status` lets a test emit 200 instead.
            cookie_name = f"QBT_SID_{self.server.port}"
            headers = [("Set-Cookie", f"{cookie_name}={token}; Path=/; HttpOnly")]
            self._send(
                self.server.empty_status,
                b"",
                "text/plain",
                headers if self.server.login_sets_cookie else [],
            )
            return
        if path == "/api/v2/app/setPreferences":
            form = {k: v[0] for k, v in parse_qs(raw.decode("utf-8", "replace")).items()}
            try:
                patch = json.loads(form.get("json", "{}"))
            except json.JSONDecodeError:
                self._send(400, b'{"error":"bad json"}')
                return
            if not isinstance(patch, dict):
                self._send(400, b'{"error":"patch must be object"}')
                return
            # reject_port narrows the rejection to writes targeting one announce_port.
            if self.server.reject_set_preferences and (
                not self.server.reject_port
                or patch.get("announce_port") == self.server.reject_port
            ):
                self._send(self.server.reject_set_preferences, b"boom", "text/plain")
                return
            with self.server.lock:
                self.server.preference_writes.append(dict(patch))
                if self.server.apply_writes:
                    for key, value in patch.items():
                        if self.server.corrupt_on_write and key == "announce_ip":
                            self.server.prefs[key] = "not-an-ip"
                        elif self.server.corrupt_on_write and key == "announce_port":
                            self.server.prefs[key] = "not-a-port"
                        else:
                            self.server.prefs[key] = value
                    self.server._persist()
            self._send(self.server.empty_status, b"", "text/plain")
            return
        self._send(404, b'{"error":"not found"}')

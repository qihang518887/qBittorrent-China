"""Minimal qBittorrent Web API v2 client (stdlib http.client only, loopback-only).

http.client is used instead of urllib.request.urlopen so HTTP_PROXY / HTTPS_PROXY
environment variables can never divert local Web API requests.
"""

from __future__ import annotations

import http.client
import ipaddress
import json
import socket
import ssl
from typing import Any, Mapping
from urllib.parse import urlencode, urlsplit


class WebAPIError(Exception):
    def __init__(
        self, message: str, *, status: int | None = None, body: str = ""
    ):
        super().__init__(message)
        self.status = status
        self.body = body


class QBittorrentWebClient:
    """Talks to a loopback qBittorrent Web API instance.

    Supports either an API key (`Authorization: Bearer ...`) or username/password
    session cookie login (`/api/v2/auth/login`, cookie name `QBT_SID_<port>`).
    Loopback target check is unconditional to prevent touching remote instances.
    """

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8080",
        *,
        username: str | None = None,
        password: str | None = None,
        api_key: str | None = None,
        timeout: float = 5.0,
        host_header: str | None = None,
        insecure_tls: bool = False,
    ):
        parts = urlsplit(base_url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError(f"invalid Web API base_url: {base_url!r}")
        if parts.path not in ("", "/"):
            raise ValueError("base_url must not include a path prefix")
        hostname = parts.hostname
        self._validate_loopback_host(hostname)
        port = parts.port or (443 if parts.scheme == "https" else 80)
        if not (1 <= port <= 65535):
            raise ValueError(f"invalid Web API port: {port}")

        self.scheme = parts.scheme
        self.host = hostname
        self.port = port
        host_for_url = f"[{hostname}]" if ":" in hostname else hostname
        self.base_url = f"{self.scheme}://{host_for_url}:{port}"
        self.username = username
        self.password = password
        self.api_key = api_key
        self.timeout = timeout
        self.host_header = host_header
        self.insecure_tls = insecure_tls
        self._cookies: dict[str, str] = {}
        self._logged_in = False

    @staticmethod
    def _validate_loopback_host(hostname: str) -> None:
        if hostname.lower() == "localhost":
            infos = socket.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
            if not infos or any(
                not ipaddress.ip_address(info[4][0]).is_loopback for info in infos
            ):
                raise ValueError("localhost does not resolve exclusively to loopback")
            return
        try:
            ip = ipaddress.ip_address(hostname)
        except ValueError as exc:
            raise ValueError(
                "Web API base_url host must be a loopback IP literal or localhost"
            ) from exc
        if not ip.is_loopback:
            raise ValueError(f"refusing non-loopback Web API host {hostname}")

    def _connection(self) -> http.client.HTTPConnection:
        if self.scheme == "https":
            ctx = (
                ssl._create_unverified_context()
                if self.insecure_tls
                else ssl.create_default_context()
            )
            return http.client.HTTPSConnection(
                self.host, self.port, timeout=self.timeout, context=ctx
            )
        return http.client.HTTPConnection(
            self.host, self.port, timeout=self.timeout
        )

    def _store_cookies(self, header_list: list[tuple[str, str]]) -> None:
        for name, value in header_list:
            if name.lower() != "set-cookie":
                continue
            first = value.split(";", 1)[0]
            if "=" not in first:
                continue
            cname, cval = first.split("=", 1)
            cname, cval = cname.strip(), cval.strip()
            if not cval or "max-age=0" in value.lower().replace(" ", ""):
                self._cookies.pop(cname, None)
            else:
                self._cookies[cname] = cval

    def _raw(
        self,
        method: str,
        target: str,
        body: bytes | None,
        extra_headers: dict[str, str],
    ) -> tuple[int, list[tuple[str, str]], str]:
        headers = dict(extra_headers)
        if self.host_header:
            headers["Host"] = self.host_header
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        elif self._cookies:
            headers["Cookie"] = "; ".join(
                f"{k}={v}" for k, v in self._cookies.items()
            )
        conn = self._connection()
        try:
            conn.request(method, target, body=body, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            headers_list = resp.getheaders()
            status = resp.status
        except (OSError, http.client.HTTPException) as exc:
            raise WebAPIError(
                f"Web API transport error on {method} {target}: {exc}", status=None
            ) from exc
        finally:
            conn.close()
        self._store_cookies(headers_list)
        return status, headers_list, raw.decode("utf-8", errors="replace")

    def login(self) -> None:
        if self.api_key:
            self._logged_in = True
            return
        was_logged_in = self._logged_in
        body = urlencode(
            {"username": self.username or "", "password": self.password or ""}
        ).encode("utf-8")
        status, resp_headers, text = self._raw(
            "POST",
            "/api/v2/auth/login",
            body,
            {"Content-Type": "application/x-www-form-urlencoded"},
        )
        # webapplication.cpp:404-407 returns HTTP 204 when RegularAPIResult.data is null
        # (loginAction and setPreferencesAction never call setResult). An existing session
        # short-circuits in authcontroller.cpp:45-49 with 204 and no new Set-Cookie.
        # Accept 204+SID (first login) and idempotent 204 on an already-logged-in client,
        # while remaining compatible with HTTP 200 empty body or legacy "Ok.".
        has_sid_cookie = False
        for hname, hval in resp_headers:
            if hname.lower() != "set-cookie":
                continue
            pair = hval.split(";", 1)[0]
            if "=" in pair:
                cname, cval = pair.split("=", 1)
                cname, cval = cname.strip(), cval.strip()
                if cval and (cname == "SID" or cname.startswith("QBT_SID_")):
                    has_sid_cookie = True
        if status == 200 and text.strip() in ("", "Ok."):
            self._logged_in = True
            return
        if status == 204 and (has_sid_cookie or was_logged_in):
            self._logged_in = True
            return
        raise WebAPIError(
            f"Web API login failed (HTTP {status}): {text[:200]}",
            status=status,
            body=text,
        )

    def request_text(
        self, method: str, path: str, form: Mapping[str, Any] | None = None
    ) -> str:
        target = path
        body: bytes | None = None
        headers: dict[str, str] = {}
        if form is not None:
            encoded = urlencode(dict(form))
            if method.upper() == "GET":
                target = f"{path}?{encoded}"
            else:
                body = encoded.encode("utf-8")
                headers["Content-Type"] = "application/x-www-form-urlencoded"

        is_password_session = self.api_key is None and self.username is not None
        is_auth_path = path.startswith("/api/v2/auth/")
        for attempt in range(2):
            if is_password_session and not self._logged_in and not is_auth_path:
                self.login()
            status, _, text = self._raw(method.upper(), target, body, headers)
            if 200 <= status < 300:
                return text
            if (
                status in (401, 403)
                and attempt == 0
                and is_password_session
                and not is_auth_path
            ):
                # Session cookie may have expired or been rejected: re-login at most
                # once for this non-auth request, then raise on any further failure.
                # API-key clients never enter this branch and are never retried.
                self._cookies.clear()
                self._logged_in = False
                continue
            raise WebAPIError(
                f"Web API {method} {path} failed with HTTP {status}: {text[:200]}",
                status=status,
                body=text,
            )
        raise WebAPIError(f"unreachable retry state for {path}")

    def request_json(self, path: str) -> dict:
        text = self.request_text("GET", path)
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise WebAPIError(f"invalid JSON from {path}: {exc}") from exc
        if not isinstance(data, dict):
            raise WebAPIError(
                f"expected JSON object from {path}, got {type(data).__name__}"
            )
        return data

    def webapi_version(self) -> str:
        return self.request_text("GET", "/api/v2/app/webapiVersion").strip()

    def app_version(self) -> str:
        return self.request_text("GET", "/api/v2/app/version").strip()

    def build_info(self) -> dict:
        return self.request_json("/api/v2/app/buildInfo")

    def process_info(self) -> dict:
        return self.request_json("/api/v2/app/processInfo")

    def get_preferences(self) -> dict:
        return self.request_json("/api/v2/app/preferences")

    def network_interface_list(self) -> list:
        text = self.request_text("GET", "/api/v2/app/networkInterfaceList")
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise WebAPIError(f"invalid JSON from networkInterfaceList: {exc}") from exc
        if not isinstance(data, list):
            raise WebAPIError("expected JSON array from networkInterfaceList")
        return data

    def network_interface_addresses(self, iface: str) -> list[str]:
        # appcontroller.cpp:1476-1504: requireParams({"iface"}), returns JSON array of IP strings.
        target = f"/api/v2/app/networkInterfaceAddressList?{urlencode({'iface': iface})}"
        text = self.request_text("GET", target)
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise WebAPIError(f"invalid JSON from networkInterfaceAddressList: {exc}") from exc
        if not isinstance(data, list) or not all(isinstance(x, str) for x in data):
            raise WebAPIError("expected JSON string array from networkInterfaceAddressList")
        return data

    def set_preferences(self, patch: Mapping[str, Any]) -> None:
        if not patch:
            raise ValueError("refusing to send empty preference patch")
        self.request_text(
            "POST",
            "/api/v2/app/setPreferences",
            form={"json": json.dumps(dict(patch), separators=(",", ":"))},
        )

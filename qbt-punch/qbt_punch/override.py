"""Temporary announce_ip/announce_port override and safe, conflict-aware recovery."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import time
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from .webapi import QBittorrentWebClient, WebAPIError


class OverrideError(Exception):
    """Base error for temporary announcement override failures."""


class CapabilityError(OverrideError):
    """Missing Web API / libtorrent capability or violated safety preconditions."""


class OverrideConflict(OverrideError):
    """Current settings differ from recognized values (concurrent user/external change)."""


@dataclass
class CapabilityReport:
    ok: bool
    gaps: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    announce_ip: str = ""
    announce_port: int = 0
    listen_port: int = 0
    libtorrent_version: str = ""
    supports_announce_port: bool | None = None
    proxy_blocked: bool = False
    anonymous_mode: bool = False
    current_interface_address: str = ""
    current_network_interface: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class AnnounceOverride:
    base_url: str
    baseline_ip: str
    baseline_port: int
    last_ip: str
    last_port: int
    listen_port: int
    launch_time: int | None = None
    active: bool = True
    created_at: float = field(default_factory=time.time)
    pending_ip: str | None = None
    pending_port: int | None = None

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AnnounceOverride:
        if not isinstance(data, dict):
            raise ValueError("state must be a JSON object")
        base_url = data["base_url"]
        baseline_ip = data["baseline_ip"]
        baseline_port = data["baseline_port"]
        last_ip = data["last_ip"]
        last_port = data["last_port"]
        listen_port = data["listen_port"]
        if not isinstance(base_url, str) or not base_url:
            raise ValueError("state base_url must be a non-empty string")
        norm_base_ip = normalize_announce_ip(baseline_ip)
        norm_last_ip = normalize_announce_ip(last_ip)
        base_port = validate_port_value(baseline_port)
        last_p = validate_port_value(last_port)
        l_port = validate_port_value(listen_port)
        launch_time = data.get("launch_time")
        if launch_time is not None and (
            not isinstance(launch_time, int) or isinstance(launch_time, bool)
        ):
            raise ValueError("state launch_time must be an integer or null")
        active = data.get("active", True)
        if not isinstance(active, bool):
            raise ValueError("state active must be a boolean")
        created_at = data.get("created_at", time.time())
        if not isinstance(created_at, (int, float)) or isinstance(created_at, bool):
            raise ValueError("state created_at must be a number")
        pending_ip = data.get("pending_ip")
        pending_port = data.get("pending_port")
        if pending_ip is not None:
            pending_ip = normalize_announce_ip(pending_ip, allow_empty=False)
        if pending_port is not None:
            pending_port = validate_port_value(pending_port, allow_zero=False)
        return cls(
            base_url=base_url,
            baseline_ip=norm_base_ip,
            baseline_port=base_port,
            last_ip=norm_last_ip,
            last_port=last_p,
            listen_port=l_port,
            launch_time=launch_time,
            active=active,
            created_at=float(created_at),
            pending_ip=pending_ip,
            pending_port=pending_port,
        )


@dataclass
class RestoreReport:
    verified: bool
    restored_fields: list[str]
    skipped_user_modified_fields: list[str]
    current_ip: Any
    current_port: Any
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def parse_libtorrent_version(text: str) -> tuple[int, int, int] | None:
    if not isinstance(text, str):
        return None
    match = re.match(r"^\s*(\d+)\.(\d+)\.(\d+)", text)
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def normalize_announce_ip(value: Any, *, allow_empty: bool = True) -> str:
    if not isinstance(value, str):
        raise ValueError(f"announce_ip must be a string, got {type(value).__name__}")
    text = value.strip()
    if not text:
        if allow_empty:
            return ""
        raise ValueError("announce_ip must not be empty")
    ip = ipaddress.ip_address(text)
    if ip.is_unspecified or ip.is_multicast:
        raise ValueError(f"announce_ip must be a unicast IP, got {ip}")
    return str(ip)


def validate_port_value(port: Any, *, allow_zero: bool = True) -> int:
    if not isinstance(port, int) or isinstance(port, bool):
        raise ValueError(f"port must be an integer, got {port!r}")
    lower = 0 if allow_zero else 1
    if not (lower <= port <= 65535):
        raise ValueError(f"port out of range ({lower}..65535): {port}")
    return port


def _is_proxy_restricted(prefs: dict[str, Any]) -> bool:
    proxy_type = prefs.get("proxy_type", "None")
    if not proxy_type or proxy_type == "None":
        return False
    return bool(
        prefs.get("proxy_bittorrent", True)
        or prefs.get("proxy_peer_connections", False)
    )


def proxy_anonymous_gaps(prefs: dict[str, Any]) -> list[str]:
    gaps: list[str] = []
    if _is_proxy_restricted(prefs):
        gaps.append(
            f"proxy active for BT (proxy_type={prefs.get('proxy_type')!r}, "
            f"proxy_bittorrent={prefs.get('proxy_bittorrent')!r}, "
            f"proxy_peer_connections={prefs.get('proxy_peer_connections')!r}); "
            "refusing to probe/override around proxy restrictions"
        )
    if prefs.get("anonymous_mode") is True:
        gaps.append(
            "anonymous_mode is enabled; refusing to override announce address"
        )
    return gaps


def binding_compatibility_gaps(
    client: QBittorrentWebClient,
    prefs: dict[str, Any],
    *,
    bind_ip: str | None = None,
) -> list[str]:
    """Return gaps when probe/override traffic would bypass qBittorrent's interface binding."""
    gaps: list[str] = []
    iface_addr = prefs.get("current_interface_address")
    iface_addr = iface_addr if isinstance(iface_addr, str) and iface_addr.strip() else ""
    iface_name = prefs.get("current_network_interface")
    iface_name = iface_name if isinstance(iface_name, str) and iface_name.strip() else ""
    specific_addr = (
        iface_addr.strip()
        if iface_addr and iface_addr.strip() not in ("0.0.0.0", "::")
        else ""
    )
    norm_bind: str | None = None
    if isinstance(bind_ip, str) and bind_ip.strip():
        try:
            norm_bind = str(ipaddress.ip_address(bind_ip.strip()))
        except ValueError:
            norm_bind = None

    if specific_addr:
        try:
            expected_ip = str(ipaddress.ip_address(specific_addr))
        except ValueError:
            gaps.append(
                f"invalid current_interface_address in preferences: {iface_addr!r}"
            )
            return gaps
        if norm_bind != expected_ip:
            gaps.append(
                f"probe bind_ip {bind_ip!r} does not match qBittorrent "
                f"current_interface_address {iface_addr!r}"
            )
        return gaps

    if iface_name:
        if not (isinstance(bind_ip, str) and bind_ip.strip()):
            gaps.append(
                f"qBittorrent is bound to current_network_interface {iface_name!r} "
                "but probe bind_ip is not specified"
            )
            return gaps
        if norm_bind is None:
            gaps.append(f"invalid probe bind_ip: {bind_ip!r}")
            return gaps
        try:
            addrs = client.network_interface_addresses(iface_name)
        except Exception as exc:
            gaps.append(
                f"cannot verify addresses of current_network_interface {iface_name!r} "
                f"via networkInterfaceAddressList: {exc}"
            )
            return gaps
        canonical_addrs: set[str] = set()
        for a in addrs:
            try:
                canonical_addrs.add(str(ipaddress.ip_address(a)))
            except ValueError:
                continue
        if not canonical_addrs:
            gaps.append(
                f"current_network_interface {iface_name!r} has no usable IP addresses"
            )
        elif norm_bind not in canonical_addrs:
            gaps.append(
                f"probe bind_ip {bind_ip!r} does not belong to "
                f"current_network_interface {iface_name!r} {sorted(canonical_addrs)}"
            )
    return gaps


def check_capabilities(
    client: QBittorrentWebClient,
    prefs: dict[str, Any] | None = None,
    build_info: dict[str, Any] | None = None,
) -> CapabilityReport:
    """Check real Web API fields and libtorrent version for announce_ip / announce_port."""
    report = CapabilityReport(ok=False)
    if prefs is None:
        prefs = client.get_preferences()
    if build_info is None:
        try:
            build_info = client.build_info()
        except WebAPIError as exc:
            report.gaps.append(f"buildInfo_unavailable: {exc}")

    ip_key_ok = "announce_ip" in prefs and isinstance(prefs["announce_ip"], str)
    port_key_ok = (
        "announce_port" in prefs
        and isinstance(prefs["announce_port"], int)
        and not isinstance(prefs["announce_port"], bool)
    )
    if not ip_key_ok:
        report.gaps.append("preferences missing string field 'announce_ip'")
    if not port_key_ok:
        report.gaps.append("preferences missing integer field 'announce_port'")

    report.announce_ip = (
        prefs.get("announce_ip") if isinstance(prefs.get("announce_ip"), str) else ""
    )
    if port_key_ok:
        report.announce_port = prefs["announce_port"]
    raw_listen = prefs.get("listen_port")
    if (
        isinstance(raw_listen, int)
        and not isinstance(raw_listen, bool)
        and 1 <= raw_listen <= 65535
    ):
        report.listen_port = raw_listen
    else:
        report.gaps.append(
            f"invalid listen_port for BT listener check: {raw_listen!r}"
        )

    if build_info is not None:
        lt_text = build_info.get("libtorrent")
        report.libtorrent_version = str(lt_text) if lt_text is not None else ""
        parsed = parse_libtorrent_version(report.libtorrent_version)
        if parsed is None:
            report.supports_announce_port = None
            report.gaps.append(
                f"cannot parse libtorrent version {report.libtorrent_version!r}; "
                "cannot confirm LIBTORRENT_VERSION_NUM >= 20011"
            )
        else:
            report.supports_announce_port = parsed >= (2, 0, 11)
            if not report.supports_announce_port:
                report.gaps.append(
                    f"libtorrent {report.libtorrent_version} < 2.0.11: loadLTSettings() "
                    "only sets announce_port when LIBTORRENT_VERSION_NUM >= 20011"
                )

    report.proxy_blocked = _is_proxy_restricted(prefs)
    report.anonymous_mode = prefs.get("anonymous_mode") is True
    report.gaps.extend(proxy_anonymous_gaps(prefs))

    iface_addr = prefs.get("current_interface_address")
    if isinstance(iface_addr, str) and iface_addr:
        report.current_interface_address = iface_addr
    iface_name = prefs.get("current_network_interface")
    if isinstance(iface_name, str) and iface_name:
        report.current_network_interface = iface_name
    if report.current_interface_address or report.current_network_interface:
        report.warnings.append(
            f"qBittorrent interface binding is set (current_network_interface="
            f"{report.current_network_interface!r}, current_interface_address="
            f"{report.current_interface_address!r}); probes/overrides must match that path"
        )

    report.warnings.extend(
        [
            "Web API GET announce_ip/announce_port reads SessionImpl cached settings, not "
            "libtorrent's live settings_pack or what a Tracker actually received.",
            "setPreferences triggers configureDeferred() -> queued apply_settings(); "
            "HTTP 2xx precedes libtorrent applying the settings and re-announcing.",
            "m_announceIP/m_announcePort are CachedSettingValue backed by SettingsStorage; "
            "overrides persist to qBittorrent profile settings after the dirty timer/shutdown "
            "and survive a hard kill unless restored.",
            "Trackers may ignore or rewrite client-specified IP/port; verify actual announce "
            "query and peer-observed endpoint separately.",
        ]
    )
    report.ok = not report.gaps
    return report


def _save_state(path: Path, record: AnnounceOverride) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(record.to_dict(), fh, ensure_ascii=False, indent=2, sort_keys=True)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def load_state(path: str | os.PathLike[str]) -> AnnounceOverride:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except json.JSONDecodeError as exc:
        raise OverrideError(f"state file {path} is not valid JSON: {exc}") from exc
    try:
        return AnnounceOverride.from_dict(data)
    except (KeyError, TypeError, ValueError) as exc:
        raise OverrideError(f"state file {path} has invalid or missing fields: {exc}") from exc


def _restore_record(
    client: QBittorrentWebClient,
    record: AnnounceOverride,
    state_path: Path | None,
) -> tuple[AnnounceOverride, RestoreReport]:
    if record.base_url != client.base_url:
        raise OverrideConflict(
            f"state base_url {record.base_url} != client base_url {client.base_url}"
        )

    notes: list[str] = []
    if record.launch_time is not None:
        try:
            proc = client.process_info()
            if proc.get("launch_time") != record.launch_time:
                notes.append(
                    "qBittorrent process restarted since override (launch_time changed); "
                    "restoring values from persisted settings"
                )
        except WebAPIError:
            notes.append("processInfo unavailable during restore")

    own_ips = [
        v
        for v in (record.last_ip, record.pending_ip)
        if v is not None and v != record.baseline_ip
    ]
    own_ports = [
        v
        for v in (record.last_port, record.pending_port)
        if v is not None and v != record.baseline_port
    ]

    try:
        # Raw values on purpose: never run normalize/validate on values we might skip,
        # so illegal user-entered values are protected instead of raising ValueError.
        prefs = client.get_preferences()
        cur_ip = prefs.get("announce_ip")
        cur_port = prefs.get("announce_port")

        patch: dict[str, Any] = {}
        attempted: list[str] = []
        skipped: list[str] = []

        if cur_ip == record.baseline_ip:
            pass
        elif any(cur_ip == v for v in own_ips):
            patch["announce_ip"] = record.baseline_ip
            attempted.append("announce_ip")
        else:
            skipped.append("announce_ip")

        if cur_port == record.baseline_port:
            pass
        elif any(cur_port == v for v in own_ports):
            patch["announce_port"] = record.baseline_port
            attempted.append("announce_port")
        else:
            skipped.append("announce_port")

        if patch:
            client.set_preferences(patch)

        verify = client.get_preferences()
    except Exception as exc:
        retry = replace(record, active=True)
        _persist_retry(client, retry, state_path, exc)
        raise

    final_ip = verify.get("announce_ip")
    final_port = verify.get("announce_port")
    ip_clean = not any(final_ip == v for v in own_ips)
    port_clean = not any(final_port == v for v in own_ports)
    verified = ip_clean and port_clean

    restored: list[str] = []
    if "announce_ip" in attempted and final_ip == record.baseline_ip:
        restored.append("announce_ip")
    if "announce_port" in attempted and final_port == record.baseline_port:
        restored.append("announce_port")

    for fname, fval, base_val in (
        ("announce_ip", final_ip, record.baseline_ip),
        ("announce_port", final_port, record.baseline_port),
    ):
        if verified and fval != base_val and fname not in skipped:
            skipped.append(fname)
            notes.append(f"{fname} was changed externally during restore; left untouched")

    if skipped:
        notes.append(
            "fields changed by user/external party were left untouched: " + ", ".join(skipped)
        )

    if verified:
        done = replace(record, active=False, pending_ip=None, pending_port=None)
        if state_path is not None:
            try:
                _save_state(state_path, done)
            except OSError as exc:
                notes.append(
                    f"settings restored, but updating state file failed: {exc} "
                    "(re-running restore is idempotent)"
                )
        return done, RestoreReport(True, restored, skipped, final_ip, final_port, notes)

    retry = replace(record, active=True)
    notes.append(
        "override values are still present after restore attempt; "
        "active retry record retained for another restore() call"
    )
    if state_path is not None:
        try:
            _save_state(state_path, retry)
        except OSError as exc:
            notes.append(f"saving retry state file failed: {exc}")
    return retry, RestoreReport(False, restored, skipped, final_ip, final_port, notes)


def _persist_retry(
    client: QBittorrentWebClient,
    retry: AnnounceOverride,
    state_path: Path | None,
    cause: BaseException,
) -> None:
    if state_path is not None:
        try:
            _save_state(state_path, retry)
            cause.add_note("active retry record saved to state file (active=True)")
            return
        except OSError as save_exc:
            cause.add_note(f"saving retry record to state file failed: {save_exc}")
    cause.add_note("active retry record retained in OverrideSession.current (active=True)")


class OverrideSession:
    """Manages one active temporary (announce_ip, announce_port) override on a client.

    If state_path points to an existing state file, it is loaded and validated in
    __init__. An active record (active=True) for the same client.base_url is adopted
    into self.current, so restart + apply() never re-records baseline and close()/
    restore() can recover it.
    """

    def __init__(
        self,
        client: QBittorrentWebClient,
        *,
        state_path: str | os.PathLike[str] | None = None,
    ):
        self.client = client
        self.state_path = Path(state_path) if state_path is not None else None
        self.current: AnnounceOverride | None = None
        if self.state_path is not None and self.state_path.exists():
            record = load_state(self.state_path)
            if record.base_url != self.client.base_url:
                if record.active:
                    raise OverrideConflict(
                        f"state base_url {record.base_url} != client base_url {self.client.base_url}"
                    )
            elif record.active:
                self.current = record

    def apply(
        self,
        ip: str,
        port: int,
        *,
        expected_listen_port: int | None = None,
        bind_ip: str | None = None,
    ) -> AnnounceOverride:
        target_ip = normalize_announce_ip(ip, allow_empty=False)
        target_port = validate_port_value(port, allow_zero=False)

        prefs = self.client.get_preferences()
        caps = check_capabilities(
            self.client,
            prefs=prefs,
        )
        if not caps.ok:
            raise CapabilityError("; ".join(caps.gaps))
        binding_gaps = binding_compatibility_gaps(
            self.client, prefs, bind_ip=bind_ip
        )
        if binding_gaps:
            raise CapabilityError("; ".join(binding_gaps))
        if expected_listen_port is not None and caps.listen_port != expected_listen_port:
            raise CapabilityError(
                f"target listen_port {caps.listen_port} != expected {expected_listen_port}"
            )

        prev_record = (
            self.current if (self.current is not None and self.current.active) else None
        )
        if prev_record is None and self.state_path is not None and self.state_path.exists():
            try:
                stored = load_state(self.state_path)
            except OSError as exc:
                raise OverrideError(
                    f"cannot read existing state file before applying override: {exc}; "
                    "refusing to overwrite or re-record baseline"
                ) from exc
            if stored.active:
                if stored.base_url != self.client.base_url:
                    raise OverrideConflict(
                        f"active state file belongs to {stored.base_url}, "
                        f"not {self.client.base_url}; refusing to re-record baseline"
                    )
                prev_record = stored
                self.current = stored

        try:
            cur_ip = normalize_announce_ip(prefs.get("announce_ip"))
            cur_port = validate_port_value(prefs.get("announce_port"))
        except ValueError as exc:
            if prev_record is not None:
                raise OverrideConflict(
                    f"current settings ({prefs.get('announce_ip')!r}, "
                    f"{prefs.get('announce_port')!r}) are no longer valid announce values "
                    "(concurrent external change); refusing to overwrite"
                ) from exc
            raise
        if prev_record is not None:
            if prev_record.base_url != self.client.base_url:
                raise OverrideConflict("override belongs to a different Web API base_url")
            if prev_record.listen_port != caps.listen_port:
                raise CapabilityError(
                    f"listen_port changed from {prev_record.listen_port} to {caps.listen_port}; "
                    "refusing to continue old override"
                )
            known_pairs = {(prev_record.last_ip, prev_record.last_port)}
            if prev_record.pending_ip is not None and prev_record.pending_port is not None:
                known_pairs.add((prev_record.pending_ip, prev_record.pending_port))
            if (cur_ip, cur_port) not in known_pairs:
                raise OverrideConflict(
                    f"current settings ({cur_ip!r}, {cur_port}) differ from recognized "
                    f"last pair ({prev_record.last_ip!r}, {prev_record.last_port}) and "
                    f"pending pair ({prev_record.pending_ip!r}, {prev_record.pending_port}); "
                    "refusing to overwrite concurrent user/external changes"
                )
            # cur_ip/cur_port is the value actually on the server right now (possibly
            # an interrupted pending target from a previous attempt). Record it as
            # last_* so rollback and 4xx paths always return to actual pre-write state,
            # while baseline_* stays immutable.
            record = replace(
                prev_record,
                last_ip=cur_ip,
                last_port=cur_port,
                pending_ip=target_ip,
                pending_port=target_port,
                active=True,
            )
        else:
            launch_time = None
            try:
                proc = self.client.process_info()
                if isinstance(proc.get("launch_time"), int):
                    launch_time = proc["launch_time"]
            except WebAPIError:
                launch_time = None
            record = AnnounceOverride(
                base_url=self.client.base_url,
                baseline_ip=cur_ip,
                baseline_port=cur_port,
                last_ip=cur_ip,
                last_port=cur_port,
                listen_port=caps.listen_port,
                launch_time=launch_time,
                active=True,
                pending_ip=target_ip,
                pending_port=target_port,
            )

        # Persist baseline + pending target BEFORE sending anything to qBittorrent.
        # If writing to disk fails, nothing is sent to qBittorrent.
        if self.state_path is not None:
            try:
                _save_state(self.state_path, record)
            except OSError as exc:
                raise OverrideError(
                    f"cannot persist state file before applying override: {exc}; "
                    "nothing sent to qBittorrent"
                ) from exc
        self.current = record

        try:
            self.client.set_preferences(
                {"announce_ip": target_ip, "announce_port": target_port}
            )
        except WebAPIError as exc:
            if exc.status is not None and 400 <= exc.status < 500:
                # Explicit rejection: server refused the request. Do not damage an
                # already-active previous override (keep its baseline and active=True).
                if prev_record is not None:
                    reverted = replace(
                        prev_record,
                        last_ip=cur_ip,
                        last_port=cur_port,
                        pending_ip=None,
                        pending_port=None,
                        active=True,
                    )
                else:
                    reverted = replace(
                        record, active=False, pending_ip=None, pending_port=None
                    )
                self.current = reverted if reverted.active else None
                if self.state_path is not None:
                    try:
                        _save_state(self.state_path, reverted)
                    except OSError as save_exc:
                        exc.add_note(f"updating state file after 4xx failed: {save_exc}")
                raise
            # Transport error (status=None) or 5xx: outcome uncertain -> verify first.
            return self._handle_uncertain_write(
                record,
                prev_record,
                target_ip,
                target_port,
                exc,
                f"setPreferences failed (HTTP {exc.status})",
            )

        # 2xx received, but still verify via GET preferences (never assume write worked).
        try:
            after = self.client.get_preferences()
        except WebAPIError as verify_exc:
            return self._handle_uncertain_write(
                record,
                prev_record,
                target_ip,
                target_port,
                verify_exc,
                "post-write preferences verification read failed",
            )

        if after.get("announce_ip") == target_ip and after.get("announce_port") == target_port:
            confirmed = replace(
                record,
                last_ip=target_ip,
                last_port=target_port,
                pending_ip=None,
                pending_port=None,
                active=True,
            )
            self.current = confirmed
            if self.state_path is not None:
                try:
                    _save_state(self.state_path, confirmed)
                except OSError:
                    # Disk still holds the pending record with baseline + target,
                    # which is a complete and recoverable record on its own.
                    pass
            return confirmed

        mismatch_err = OverrideError(
            f"post-write preference verification failed: got "
            f"({after.get('announce_ip')!r}, {after.get('announce_port')!r}), "
            f"expected ({target_ip!r}, {target_port})"
        )
        return self._handle_uncertain_write(
            record,
            prev_record,
            target_ip,
            target_port,
            mismatch_err,
            "post-write preference verification mismatch",
            after=after,
        )

    def _handle_uncertain_write(
        self,
        record: AnnounceOverride,
        prev_record: AnnounceOverride | None,
        target_ip: str,
        target_port: int,
        cause: BaseException,
        message: str,
        *,
        after: dict[str, Any] | None = None,
    ) -> AnnounceOverride:
        if after is None:
            try:
                after = self.client.get_preferences()
            except Exception as verify_exc:
                cause.add_note(f"verification GET also failed: {verify_exc}")
                retry = replace(record, active=True)
                self.current = retry
                _persist_retry(self.client, retry, self.state_path, cause)
                raise OverrideError(
                    f"{message}; could not verify actual preferences; "
                    "active retry record preserved"
                ) from cause

        got_ip = after.get("announce_ip")
        got_port = after.get("announce_port")
        if got_ip == target_ip and got_port == target_port:
            confirmed = replace(
                record,
                last_ip=target_ip,
                last_port=target_port,
                pending_ip=None,
                pending_port=None,
                active=True,
            )
            self.current = confirmed
            if self.state_path is not None:
                try:
                    _save_state(self.state_path, confirmed)
                except OSError as save_exc:
                    cause.add_note(
                        f"verified applied, but saving confirmed state failed: {save_exc}"
                    )
            return confirmed

        # Not fully applied (or partially applied): roll back fields holding our
        # target back to the pre-write values stored in record.last_* (baseline when
        # there was no prior override), without touching third-party values.
        rollback_ip = record.last_ip
        rollback_port = record.last_port
        rollback_patch: dict[str, Any] = {}
        if got_ip != rollback_ip and got_ip == target_ip and target_ip != rollback_ip:
            rollback_patch["announce_ip"] = rollback_ip
        if (
            got_port != rollback_port
            and got_port == target_port
            and target_port != rollback_port
        ):
            rollback_patch["announce_port"] = rollback_port

        clean = False
        rollback_error: BaseException | None = None
        try:
            if rollback_patch:
                self.client.set_preferences(rollback_patch)
            check = self.client.get_preferences()
            rb_ip = check.get("announce_ip")
            rb_port = check.get("announce_port")
            clean = rb_ip == rollback_ip and rb_port == rollback_port
        except Exception as rb_exc:
            rollback_error = rb_exc
            cause.add_note(
                f"rollback to previous values raised {type(rb_exc).__name__}: {rb_exc}"
            )

        if clean:
            if prev_record is not None:
                done = replace(record, pending_ip=None, pending_port=None, active=True)
            else:
                done = replace(
                    record,
                    last_ip=record.baseline_ip,
                    last_port=record.baseline_port,
                    pending_ip=None,
                    pending_port=None,
                    active=False,
                )
            self.current = done
            if self.state_path is not None:
                try:
                    _save_state(self.state_path, done)
                except OSError as save_exc:
                    cause.add_note(
                        f"rolled back cleanly, but updating state file failed: {save_exc}"
                    )
            cause.add_note("previous values restored cleanly after failed update")
            raise cause

        if rollback_error is None:
            cause.add_note("rollback verification still shows target/unclean values")
        retry = replace(record, active=True)
        self.current = retry
        _persist_retry(self.client, retry, self.state_path, cause)
        if isinstance(cause, OverrideError) and rollback_error is None:
            raise OverrideError(
                f"{message}; rollback incomplete, active retry record preserved"
            ) from cause
        raise OverrideError(
            f"{message}; rollback incomplete, active retry record preserved"
        ) from (rollback_error if rollback_error is not None else cause)

    def restore(self) -> RestoreReport:
        record = self.current if (self.current is not None and self.current.active) else None
        if record is None and self.state_path is not None and self.state_path.exists():
            loaded = load_state(self.state_path)
            if loaded.base_url != self.client.base_url:
                if loaded.active:
                    raise OverrideConflict(
                        f"state base_url {loaded.base_url} != client base_url {self.client.base_url}"
                    )
            elif loaded.active:
                record = loaded
                self.current = record
        if record is None:
            prefs = self.client.get_preferences()
            return RestoreReport(
                True,
                [],
                [],
                prefs.get("announce_ip"),
                prefs.get("announce_port"),
                ["no active override recorded; nothing written"],
            )
        updated_record, report = _restore_record(self.client, record, self.state_path)
        self.current = updated_record
        return report

    def close(self) -> None:
        has_active = self.current is not None and self.current.active
        if not has_active and self.state_path is not None and self.state_path.exists():
            stored = load_state(self.state_path)
            if stored.base_url != self.client.base_url and stored.active:
                raise OverrideConflict(
                    f"state base_url {stored.base_url} != client base_url {self.client.base_url}"
                )
            has_active = stored.base_url == self.client.base_url and stored.active
        if not has_active:
            return
        report = self.restore()
        if not report.verified:
            raise OverrideError(
                "restore incomplete during close(); active retry record retained"
            )

    def __enter__(self) -> OverrideSession:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        try:
            self.close()
        except Exception as close_exc:
            if exc is not None:
                exc.add_note(f"close()/restore() during __exit__ also failed: {close_exc}")
            else:
                raise


def restore_from_state(
    client: QBittorrentWebClient, state_path: str | os.PathLike[str]
) -> RestoreReport:
    """Crash-recovery entry point using a previously saved state file (never stores credentials).

    OSError from missing/unreadable state files propagates to the caller (CLI formats
    it as a friendly JSON error). If recovery fails, active=True is kept in the state
    file so a later retry can finish restoring.
    """
    path = Path(state_path)
    record = load_state(path)  # validate format; OSError propagates to caller
    if record.base_url != client.base_url:
        raise OverrideConflict(
            f"state base_url {record.base_url} != client base_url {client.base_url}"
        )
    session = OverrideSession(client, state_path=path)
    return session.restore()

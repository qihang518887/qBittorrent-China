"""High-level gate connecting STUN mapping observations to temporary qBittorrent announce override.

Core safety invariant: STUN observation != TCP hole-punch success. A consistent STUN
candidate is never written to qBittorrent without an explicit EntryVerification
attestation from an external verifier proving inbound traffic to that exact endpoint
reaches qBittorrent's BT listener as a general-purpose endpoint.
"""

from __future__ import annotations

import ipaddress
import sys
import threading
import time
from dataclasses import asdict, dataclass
from typing import Any, Callable

from .override import (
    AnnounceOverride,
    CapabilityError,
    OverrideConflict,
    OverrideError,
    OverrideSession,
    RestoreReport,
    binding_compatibility_gaps,
    check_capabilities,
    proxy_anonymous_gaps,
)
from .stun import ConsistencyResult, probe_mapping
from .webapi import QBittorrentWebClient, WebAPIError


@dataclass(frozen=True)
class EntryVerification:
    """External attestation produced AFTER independent inbound verification.

    reaches_qbt_listener must only be set True by the caller after an independent TCP
    client (not involved in hole-punch coordination and not merely the STUN probe)
    connected to (candidate_ip, candidate_port) and reached qBittorrent's BT listener.
    general_purpose must be False for NAT mappings that only work toward one specific
    cooperating peer. qbt-punch never creates EntryVerification objects by itself.
    """

    candidate_ip: str
    candidate_port: int
    reaches_qbt_listener: bool
    general_purpose: bool
    method: str
    details: str = ""
    # Lease mode only: correlate the callback with this particular probe, not just IP:P.
    generation: object | None = None

    def __post_init__(self) -> None:
        ipaddress.ip_address(self.candidate_ip)
        if (
            not isinstance(self.candidate_port, int)
            or isinstance(self.candidate_port, bool)
            or not (1 <= self.candidate_port <= 65535)
        ):
            raise ValueError(f"invalid candidate_port: {self.candidate_port}")
        if not isinstance(self.method, str) or not self.method.strip():
            raise ValueError("EntryVerification.method must be a non-empty description")


@dataclass
class PunchAttemptResult:
    applied: bool
    code: str
    detail: str
    consistency: ConsistencyResult | None = None
    override_state: AnnounceOverride | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class PunchManager:
    """probe_fn contract: probe_fn(servers, **kwargs) -> ConsistencyResult.

    kwargs are the keyword arguments passed to PunchManager.probe() plus
    allow_non_loopback (set from allow_non_loopback_stun when not given). Returning
    anything other than ConsistencyResult raises TypeError.
    """

    def __init__(
        self,
        client: QBittorrentWebClient,
        *,
        state_path: str | None = None,
        allow_non_loopback_stun: bool = False,
        probe_fn: Callable[..., ConsistencyResult] | None = None,
    ):
        self.client = client
        self.allow_non_loopback_stun = allow_non_loopback_stun
        self._probe_fn = probe_fn if probe_fn is not None else probe_mapping
        self.override_session = OverrideSession(client, state_path=state_path)

    def probe(self, servers: list | tuple, **kwargs: Any) -> ConsistencyResult:
        prefs = self.client.get_preferences()
        gaps = proxy_anonymous_gaps(prefs) + binding_compatibility_gaps(
            self.client, prefs, bind_ip=kwargs.get("bind_ip")
        )
        if gaps:
            raise CapabilityError("; ".join(gaps))
        kwargs.setdefault("allow_non_loopback", self.allow_non_loopback_stun)
        result = self._probe_fn(servers, **kwargs)
        if not isinstance(result, ConsistencyResult):
            raise TypeError(
                f"probe_fn must return ConsistencyResult, got {type(result).__name__}"
            )
        return result

    def apply_candidate(
        self,
        consistency: ConsistencyResult | None,
        verification: EntryVerification | None,
        *,
        expected_listen_port: int | None = None,
        bind_ip: str | None = None,
    ) -> PunchAttemptResult:
        if (
            consistency is None
            or not consistency.consistent
            or consistency.candidate is None
        ):
            return PunchAttemptResult(
                False,
                "inconsistent_mapping",
                "STUN mapping candidates are missing, insufficient or conflicting; "
                "refusing to announce",
                consistency=consistency,
            )
        cand = consistency.candidate
        if (
            not isinstance(verification, EntryVerification)
            or verification.reaches_qbt_listener is not True
        ):
            return PunchAttemptResult(
                False,
                "unverified_entry",
                f"STUN observed {cand.ip}:{cand.port}, but STUN observation is not hole-punch "
                "success: no external verification that inbound connections to this endpoint "
                "reach qBittorrent's BT listener",
                consistency=consistency,
            )
        if verification.general_purpose is not True:
            return PunchAttemptResult(
                False,
                "unverified_entry",
                "mapping only works for a specific cooperating peer (general_purpose=False); "
                "refusing to announce it as a general BT inbound endpoint",
                consistency=consistency,
            )
        try:
            verified_ip = str(ipaddress.ip_address(verification.candidate_ip))
        except ValueError:
            return PunchAttemptResult(
                False,
                "entry_candidate_mismatch",
                f"verification.candidate_ip {verification.candidate_ip!r} is not a valid IP",
                consistency=consistency,
            )
        if (verified_ip, verification.candidate_port) != (cand.ip, cand.port):
            return PunchAttemptResult(
                False,
                "entry_candidate_mismatch",
                f"entry verification is for {verification.candidate_ip}:{verification.candidate_port}, "
                f"not consistent candidate {cand.ip}:{cand.port}",
                consistency=consistency,
            )
        try:
            cand_ip = str(ipaddress.ip_address(cand.ip))
            record = self.override_session.apply(
                cand_ip,
                cand.port,
                expected_listen_port=expected_listen_port,
                bind_ip=bind_ip,
            )
        except CapabilityError as exc:
            return PunchAttemptResult(
                False, "capability_gap", str(exc), consistency=consistency
            )
        except OverrideConflict as exc:
            return PunchAttemptResult(
                False, "concurrent_setting_change", str(exc), consistency=consistency
            )
        except WebAPIError as exc:
            code = (
                "override_rejected"
                if exc.status is not None and 400 <= exc.status < 500
                else "override_failed"
            )
            return PunchAttemptResult(
                False, code, f"{type(exc).__name__}: {exc}", consistency=consistency
            )
        except (OverrideError, ValueError, OSError) as exc:
            return PunchAttemptResult(
                False,
                "override_failed",
                f"{type(exc).__name__}: {exc}",
                consistency=consistency,
            )
        return PunchAttemptResult(
            True,
            "applied",
            f"session announce_ip/announce_port set to {cand_ip}:{cand.port} via verified entry "
            f"({verification.method}); libtorrent apply_settings is queued asynchronously — "
            "still verify actual Tracker announce parameters and an uninvolved peer's BT handshake",
            consistency=consistency,
            override_state=record,
        )

    def has_active_override(self) -> bool:
        cur = self.override_session.current
        return cur is not None and cur.active

    def restore(self) -> RestoreReport:
        return self.override_session.restore()

    def close(self) -> None:
        self.override_session.close()

    def __enter__(self) -> PunchManager:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.override_session.__exit__(exc_type, exc, tb)


@dataclass
class MaintainOutcome:
    action: str  # "noop" | "applied" | "restored" | "refused"
    code: str
    detail: str
    consistency: ConsistencyResult | None = None
    restore_report: RestoreReport | None = None
    attempt: PunchAttemptResult | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class MappingMaintainer:
    """Periodic mapping maintenance: update verified mappings, revoke on loss/change.

    verifier(consistency) is a caller-supplied dependency that re-checks inbound
    reachability for the CURRENT candidate on every step and returns EntryVerification
    (or None if unreachable/unverified). qbt-punch never generates it by itself.

    sleep_fn and clock are injectable so offline tests can drive run() with a fake clock.
    """

    def __init__(
        self,
        manager: PunchManager,
        servers: list | tuple,
        *,
        verifier: Callable[[ConsistencyResult], EntryVerification | None],
        interval: float = 10.0,
        probe_kwargs: dict[str, Any] | None = None,
        expected_listen_port: int | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        clock: Callable[[], float] | None = None,
    ):
        if interval <= 0:
            raise ValueError("interval must be positive")
        self.manager = manager
        self.servers = list(servers)
        self.verifier = verifier
        self.interval = interval
        self.probe_kwargs = dict(probe_kwargs or {})
        self.expected_listen_port = expected_listen_port
        self.sleep_fn = sleep_fn if sleep_fn is not None else time.sleep
        self.clock = clock if clock is not None else time.monotonic

    def _precondition_gap(self) -> str:
        try:
            prefs = self.manager.client.get_preferences()
            caps = check_capabilities(
                self.manager.client,
                prefs=prefs,
            )
            gaps = list(caps.gaps)
            if (
                self.expected_listen_port is not None
                and prefs.get("listen_port") != self.expected_listen_port
            ):
                gaps.append(
                    f"listen_port {prefs.get('listen_port')!r} != expected_listen_port "
                    f"{self.expected_listen_port}"
                )
            gaps.extend(
                binding_compatibility_gaps(
                    self.manager.client,
                    prefs,
                    bind_ip=self.probe_kwargs.get("bind_ip"),
                )
            )
            return "; ".join(gaps)
        except Exception as exc:
            return (
                f"pre-probe safety check failed ({type(exc).__name__}): {exc}"
            )

    def _revoke(
        self,
        restored_code: str,
        context_detail: str,
        *,
        consistency: ConsistencyResult | None = None,
        attempt: PunchAttemptResult | None = None,
    ) -> MaintainOutcome:
        try:
            report = self.manager.restore()
        except Exception as exc:
            return MaintainOutcome(
                "refused",
                "restore_incomplete",
                f"{context_detail}; restore raised {type(exc).__name__}: {exc} "
                "(active retry record retained)",
                consistency=consistency,
                attempt=attempt,
            )
        if report.verified:
            return MaintainOutcome(
                "restored",
                restored_code,
                context_detail,
                consistency=consistency,
                restore_report=report,
                attempt=attempt,
            )
        return MaintainOutcome(
            "refused",
            "restore_incomplete",
            f"{context_detail}; restore verification incomplete (active retry record retained)",
            consistency=consistency,
            restore_report=report,
            attempt=attempt,
        )

    def _revoke_for_exception(self, exc: BaseException) -> None:
        if not self.manager.has_active_override():
            return
        try:
            report = self.manager.restore()
            if not report.verified:
                exc.add_note(
                    "active override restore after step failure was incomplete "
                    "(active retry record retained)"
                )
        except Exception as r_exc:
            exc.add_note(
                f"active override restore after step failure also failed: "
                f"{type(r_exc).__name__}: {r_exc} (retry record retained)"
            )

    def step(self) -> MaintainOutcome:
        pre_gap = self._precondition_gap()
        if pre_gap:
            detail = f"pre-probe precondition/binding check failed (probe skipped): {pre_gap}"
            if self.manager.has_active_override():
                return self._revoke("precondition_lost_restored", detail)
            return MaintainOutcome("refused", "precondition_gap", detail)

        try:
            consistency = self.manager.probe(self.servers, **self.probe_kwargs)
        except Exception as exc:
            self._revoke_for_exception(exc)
            raise

        if not consistency.consistent or consistency.candidate is None:
            detail = f"mapping invalid ({consistency.code}): {consistency.detail}"
            if self.manager.has_active_override():
                return self._revoke(
                    "mapping_lost_restored", detail, consistency=consistency
                )
            return MaintainOutcome(
                "noop",
                consistency.code,
                "no consistent mapping and no active override",
                consistency=consistency,
            )

        try:
            verification = self.verifier(consistency)
        except Exception as exc:
            self._revoke_for_exception(exc)
            raise

        if (
            not isinstance(verification, EntryVerification)
            or verification.reaches_qbt_listener is not True
            or verification.general_purpose is not True
        ):
            detail = (
                "candidate entry reachability is not verified as a general-purpose BT entry "
                "for the current mapping"
            )
            if self.manager.has_active_override():
                return self._revoke(
                    "entry_unverified_restored", detail, consistency=consistency
                )
            return MaintainOutcome(
                "refused", "unverified_entry", detail, consistency=consistency
            )

        try:
            attempt = self.manager.apply_candidate(
                consistency,
                verification,
                expected_listen_port=self.expected_listen_port,
                bind_ip=self.probe_kwargs.get("bind_ip"),
            )
        except Exception as exc:
            self._revoke_for_exception(exc)
            raise

        if attempt.applied:
            return MaintainOutcome(
                "applied",
                attempt.code,
                attempt.detail,
                consistency=consistency,
                attempt=attempt,
            )

        detail = f"mapping update failed ({attempt.code}): {attempt.detail}"
        if self.manager.has_active_override():
            return self._revoke(
                "update_failed_restored",
                detail,
                consistency=consistency,
                attempt=attempt,
            )
        return MaintainOutcome(
            "refused",
            attempt.code,
            attempt.detail,
            consistency=consistency,
            attempt=attempt,
        )

    def close(self) -> None:
        self.manager.close()

    def __enter__(self) -> MappingMaintainer:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        try:
            self.close()
        except Exception as close_exc:
            if exc is not None:
                exc.add_note(f"maintainer close() failed: {close_exc}")
            else:
                raise

    def run(
        self,
        *,
        stop_event: threading.Event | None = None,
        max_ticks: int | None = None,
        restore_on_exit: bool = True,
    ) -> int:
        """Run step() on interval using injected clock/sleep_fn.

        Returns the integer number of completed ticks (step() invocations).
        restore_on_exit=True revokes any still-active temporary override when leaving
        the loop; an exception already propagating out of the loop is never masked by
        a restore failure.
        """
        ticks = 0
        next_at = self.clock()
        try:
            while True:
                if stop_event is not None and stop_event.is_set():
                    break
                if max_ticks is not None and ticks >= max_ticks:
                    break
                self.step()
                ticks += 1
                next_at += self.interval
                delay = next_at - self.clock()
                if delay > 0:
                    self.sleep_fn(delay)
                else:
                    # Avoid busy spin when fake clock does not advance.
                    next_at = self.clock()
        finally:
            if restore_on_exit:
                active_exc = sys.exc_info()[1]
                if active_exc is not None:
                    self._revoke_for_exception(active_exc)
                elif self.manager.has_active_override():
                    try:
                        report = self.manager.restore()
                    except Exception as exc:
                        raise OverrideError(
                            f"restore on run() exit raised {type(exc).__name__}: {exc}; "
                            "active retry record retained for retry"
                        ) from exc
                    if not report.verified:
                        raise OverrideError(
                            "restore on run() exit was incomplete; "
                            "active retry record retained"
                        )
        return ticks

"""Fault isolation, classification, and stream recovery controller."""

from __future__ import annotations

import threading

from agri_prescribe_fsm.farmland_wal_store.contracts import QuarantineStoreRecord
from agri_prescribe_fsm.farmland_wal_store.service import FarmlandWalStore
from agri_prescribe_fsm.nofly_zone_guard.contracts import GuardVerdict, ViolationCode
from agri_prescribe_fsm.outofbounds_quarantine.contracts import (
    QuarantineConfig,
    QuarantineDecision,
    QuarantineSeverity,
    QuarantineSummary,
    RecoveryAction,
)
from agri_prescribe_fsm.spray_mission_fsm.contracts import (
    MissionFault,
    MissionFaultCode,
    ParsedDirective,
)

_VIOLATION_PRIORITY: tuple[ViolationCode, ...] = (
    ViolationCode.STALE_FENCE_VERSION,
    ViolationCode.NOFLY_ZONE_BREACH,
    ViolationCode.NOFLY_BUFFER_BREACH,
    ViolationCode.ILLEGAL_CHEMICAL_CODE,
    ViolationCode.DOSAGE_REDLINE_EXCEEDED,
    ViolationCode.SEGMENT_TOTAL_VOLUME_EXCEEDED,
    ViolationCode.DEGENERATE_SPRAY_AREA,
)


def _select_primary_violation(violations: tuple[ViolationCode, ...]) -> ViolationCode:
    for candidate in _VIOLATION_PRIORITY:
        if candidate in violations:
            return candidate
    return violations[0] if violations else ViolationCode.NOFLY_ZONE_BREACH


class OutOfBoundsQuarantineService:
    """Isolates invalid or hazardous prescription frames without poisoning valid stream tails."""

    def __init__(
        self,
        wal_store: FarmlandWalStore,
        config: QuarantineConfig | None = None,
    ) -> None:
        self._wal = wal_store
        self._config = config or QuarantineConfig()
        self._config.validate()
        self._lock = threading.RLock()
        self._consecutive_by_session: dict[str, int] = {}

    def record_clean_frame(self, session_id: str) -> None:
        """Reset consecutive fault counter once a subsequent valid frame succeeds."""
        with self._lock:
            self._consecutive_by_session[session_id] = 0

    def consecutive_fault_count(self, session_id: str) -> int:
        with self._lock:
            return self._consecutive_by_session.get(session_id, 0)

    def quarantine_guard_verdict(
        self,
        *,
        session_id: str,
        tractor_id: str,
        directive: ParsedDirective,
        verdict: GuardVerdict,
        raw_excerpt: str = "",
    ) -> QuarantineDecision:
        primary = _select_primary_violation(verdict.violations)
        if primary == ViolationCode.STALE_FENCE_VERSION:
            fault_code = "STALE_FENCE_VERSION_INVALIDATED"
            severity = QuarantineSeverity.CRITICAL
            action = RecoveryAction.DROP_PARTIAL_REBIND_VERSION
        elif primary in (
            ViolationCode.NOFLY_ZONE_BREACH,
            ViolationCode.NOFLY_BUFFER_BREACH,
            ViolationCode.ILLEGAL_CHEMICAL_CODE,
        ):
            fault_code = primary.value
            severity = QuarantineSeverity.BLOCK
            action = RecoveryAction.CONTINUE_NEXT_FRAME
        else:
            fault_code = primary.value
            severity = QuarantineSeverity.BLOCK
            action = RecoveryAction.CONTINUE_NEXT_FRAME

        excerpt = raw_excerpt or (
            f"@SPRAY(chem={verdict.chem_code},rate={verdict.rate_ml_mu}) "
            f"verts={len(directive.polygon)}"
        )
        return self._persist_fault(
            session_id=session_id,
            tractor_id=tractor_id,
            fence_version=verdict.fence_version,
            fault_code=fault_code,
            severity=severity,
            detail=verdict.summary,
            raw_excerpt=excerpt,
            char_start=directive.char_start,
            char_end=directive.char_end,
            default_action=action,
        )

    def quarantine_mission_fault(
        self,
        *,
        session_id: str,
        tractor_id: str,
        fence_version: int,
        fault: MissionFault,
    ) -> QuarantineDecision:
        if fault.code == MissionFaultCode.TRUNCATED_DIRECTIVE_EOF:
            severity = QuarantineSeverity.BLOCK
            action = RecoveryAction.RESYNC_SEMICOLON
        elif fault.code in (
            MissionFaultCode.ILLEGAL_STATE_TRANSITION,
            MissionFaultCode.REPEATED_UTURN_CYCLE,
        ):
            severity = QuarantineSeverity.BLOCK
            action = RecoveryAction.CONTINUE_NEXT_FRAME
        elif fault.code in (
            MissionFaultCode.INVALID_POLYGON_COORDS,
            MissionFaultCode.MALFORMED_DIRECTIVE,
            MissionFaultCode.LEXICAL_FAULT,
            MissionFaultCode.DIRECTIVE_TOKEN_OVERFLOW,
        ):
            severity = QuarantineSeverity.BLOCK
            action = RecoveryAction.RESYNC_SEMICOLON
        else:
            severity = QuarantineSeverity.WARN
            action = RecoveryAction.CONTINUE_NEXT_FRAME

        return self._persist_fault(
            session_id=session_id,
            tractor_id=tractor_id,
            fence_version=fence_version,
            fault_code=fault.code.value,
            severity=severity,
            detail=fault.message,
            raw_excerpt=fault.raw_excerpt,
            char_start=fault.char_start,
            char_end=fault.char_end,
            default_action=action,
        )

    def quarantine_stale_partial(
        self,
        *,
        session_id: str,
        tractor_id: str,
        old_fence_version: int,
        new_fence_version: int,
        raw_excerpt: str,
        char_start: int,
        char_end: int,
    ) -> QuarantineDecision:
        detail = (
            f"Discarded uncommitted route frame from fence v{old_fence_version} "
            f"after geofence map transitioned to v{new_fence_version}"
        )
        return self._persist_fault(
            session_id=session_id,
            tractor_id=tractor_id,
            fence_version=old_fence_version,
            fault_code="STALE_FENCE_VERSION_INVALIDATED",
            severity=QuarantineSeverity.CRITICAL,
            detail=detail,
            raw_excerpt=raw_excerpt,
            char_start=char_start,
            char_end=char_end,
            default_action=RecoveryAction.DROP_PARTIAL_REBIND_VERSION,
        )

    def quarantine_safety_gate(
        self,
        *,
        session_id: str,
        tractor_id: str,
        fence_version: int,
        fault_code: str,
        detail: str,
        raw_excerpt: str,
        char_start: int,
        char_end: int,
        severity: QuarantineSeverity = QuarantineSeverity.BLOCK,
        default_action: RecoveryAction = RecoveryAction.CONTINUE_NEXT_FRAME,
    ) -> QuarantineDecision:
        """Persist an arbiter-level safety gate block (spray withholding / session halt).

        These faults count toward the consecutive-fault halt threshold just like guard
        and mission faults, but the caller pre-checks the halted state so an already
        halted session is recorded as a deterministic HALT_SESSION record.
        """
        return self._persist_fault(
            session_id=session_id,
            tractor_id=tractor_id,
            fence_version=fence_version,
            fault_code=fault_code,
            severity=severity,
            detail=detail,
            raw_excerpt=raw_excerpt,
            char_start=char_start,
            char_end=char_end,
            default_action=default_action,
        )

    def quarantine_encoding_anomaly(
        self,
        *,
        session_id: str,
        tractor_id: str,
        fence_version: int,
        issue_kind: str,
        byte_offset: int,
        char_offset: int,
        raw_hex: str,
    ) -> QuarantineDecision:
        detail = (
            f"Encoding recovery anomaly {issue_kind} at byte={byte_offset} "
            f"char={char_offset} raw=0x{raw_hex}"
        )
        return self._persist_fault(
            session_id=session_id,
            tractor_id=tractor_id,
            fence_version=fence_version,
            fault_code="ENCODING_RECOVERY_WARNING",
            severity=QuarantineSeverity.WARN,
            detail=detail,
            raw_excerpt=raw_hex,
            char_start=char_offset,
            char_end=char_offset + 1,
            default_action=RecoveryAction.CONTINUE_NEXT_FRAME,
            increment_consecutive=False,
        )

    def list_records(
        self, session_id: str | None = None, limit: int = 200
    ) -> list[QuarantineDecision]:
        rows = self._wal.list_quarantined_frames(session_id=session_id, limit=limit)
        return [self._from_store_record(row) for row in rows]

    def summarize(self, session_id: str | None = None) -> QuarantineSummary:
        rows = self._wal.list_quarantined_frames(session_id=session_id, limit=10000)
        by_code: dict[str, int] = {}
        by_sev: dict[str, int] = {}
        for row in rows:
            by_code[row.fault_code] = by_code.get(row.fault_code, 0) + 1
            by_sev[row.severity] = by_sev.get(row.severity, 0) + 1
        return QuarantineSummary(
            total_quarantined=len(rows),
            by_fault_code=by_code,
            by_severity=by_sev,
        )

    def _persist_fault(
        self,
        *,
        session_id: str,
        tractor_id: str,
        fence_version: int,
        fault_code: str,
        severity: QuarantineSeverity,
        detail: str,
        raw_excerpt: str,
        char_start: int,
        char_end: int,
        default_action: RecoveryAction,
        increment_consecutive: bool = True,
    ) -> QuarantineDecision:
        with self._lock:
            if increment_consecutive:
                count = self._consecutive_by_session.get(session_id, 0) + 1
                self._consecutive_by_session[session_id] = count
            else:
                count = self._consecutive_by_session.get(session_id, 0)

            action = default_action
            final_severity = severity
            if (
                increment_consecutive
                and count >= self._config.max_consecutive_faults
                and action != RecoveryAction.DROP_PARTIAL_REBIND_VERSION
            ):
                action = RecoveryAction.HALT_SESSION
                final_severity = QuarantineSeverity.CRITICAL

            stored = self._wal.record_quarantine(
                session_id=session_id,
                tractor_id=tractor_id,
                fence_version=fence_version,
                fault_code=fault_code,
                severity=final_severity.value,
                detail=detail,
                raw_excerpt=raw_excerpt[: self._config.excerpt_max_chars],
                char_start=char_start,
                char_end=char_end,
                recovery_action=action.value,
            )
            return QuarantineDecision(
                record_id=stored.record_id,
                session_id=stored.session_id,
                tractor_id=stored.tractor_id,
                fence_version=stored.fence_version,
                fault_code=stored.fault_code,
                severity=QuarantineSeverity(stored.severity),
                detail=stored.detail,
                raw_excerpt=stored.raw_excerpt,
                char_start=stored.char_start,
                char_end=stored.char_end,
                recovery_action=RecoveryAction(stored.recovery_action),
                consecutive_faults=count,
                created_at=stored.created_at,
            )

    def _from_store_record(self, row: QuarantineStoreRecord) -> QuarantineDecision:
        return QuarantineDecision(
            record_id=row.record_id,
            session_id=row.session_id,
            tractor_id=row.tractor_id,
            fence_version=row.fence_version,
            fault_code=row.fault_code,
            severity=QuarantineSeverity(row.severity),
            detail=row.detail,
            raw_excerpt=row.raw_excerpt,
            char_start=row.char_start,
            char_end=row.char_end,
            recovery_action=RecoveryAction(row.recovery_action),
            consecutive_faults=self.consecutive_fault_count(row.session_id),
            created_at=row.created_at,
        )

"""Early-emit vs buffered-validation arbiter with atomic geofence version enforcement."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import threading
from typing import Any

from agri_prescribe_fsm.farmland_wal_store.contracts import StaleFenceCommitError
from agri_prescribe_fsm.farmland_wal_store.service import FarmlandWalStore
from agri_prescribe_fsm.nofly_zone_guard.contracts import GuardVerdict
from agri_prescribe_fsm.nofly_zone_guard.service import NoFlyZoneGuardService
from agri_prescribe_fsm.outofbounds_quarantine.contracts import (
    QuarantineDecision,
    QuarantineSeverity,
    RecoveryAction,
)
from agri_prescribe_fsm.outofbounds_quarantine.service import (
    OutOfBoundsQuarantineService,
)
from agri_prescribe_fsm.route_emit_arbiter.contracts import (
    ArbiterConfig,
    ArbiterStats,
    EmitStage,
    RouteDecision,
    SessionSafetyState,
)
from agri_prescribe_fsm.spray_mission_fsm.contracts import (
    DirectiveKind,
    ParsedDirective,
)

# A spray command withheld because two high-risk spray alarms occurred with only
# compliant non-spray frames (e.g. @UTURN) in between and no spraying progress.
FAULT_SPRAY_WITHHELD = "SPRAY_WITHHELD_PENDING_REVIEW"
# Any action frame reaching the arbiter after the session crossed its halt threshold.
FAULT_SESSION_HALTED = "SESSION_HALT_THRESHOLD_REACHED"


def _derive_idempotency_key(
    session_id: str,
    tractor_id: str,
    directive: ParsedDirective,
) -> str:
    explicit = directive.fields.get("idemp")
    if isinstance(explicit, str) and explicit.strip():
        return f"idemp:{tractor_id}:{directive.plot_id}:{explicit.strip()}"
    body = {
        "session_id": session_id,
        "plot_id": directive.plot_id,
        "kind": directive.kind.value,
        "char_start": directive.char_start,
        "char_end": directive.char_end,
        "fields": directive.fields,
        "polygon": [pt.to_list() for pt in directive.polygon],
    }
    digest = hashlib.sha256(
        json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:20]
    return f"auto:{tractor_id}:{directive.kind.value.lower()}:{digest}"


@dataclass
class _SessionSafety:
    """Mutable per-session spray-progression safety bookkeeping (constant size)."""

    high_risk_alarms_since_spray: int = 0
    spray_withheld_armed: bool = False
    halted: bool = False

    def snapshot(self) -> SessionSafetyState:
        return SessionSafetyState(
            high_risk_alarms_since_spray=self.high_risk_alarms_since_spray,
            spray_withheld_armed=self.spray_withheld_armed,
            halted=self.halted,
        )


class RouteEmitArbiterService:
    """Separates fast read-only plot overviews from buffered safety-verified nozzle actions."""

    def __init__(
        self,
        wal_store: FarmlandWalStore,
        guard_service: NoFlyZoneGuardService,
        quarantine_service: OutOfBoundsQuarantineService,
        config: ArbiterConfig | None = None,
    ) -> None:
        self._wal = wal_store
        self._guard = guard_service
        self._quarantine = quarantine_service
        self._config = config or ArbiterConfig()
        self._config.validate()
        self._lock = threading.RLock()
        self._pending_actions: dict[str, list[ParsedDirective]] = {}
        self._safety: dict[str, _SessionSafety] = {}
        self._early_emitted: dict[str, int] = {}
        self._buffered_committed: dict[str, int] = {}
        self._idempotent_replays: dict[str, int] = {}
        self._quarantined: dict[str, int] = {}
        self._stale_invalidated: dict[str, int] = {}
        self._withheld: dict[str, int] = {}
        self._halt_blocks: dict[str, int] = {}

    def pending_action_count(self, session_id: str) -> int:
        with self._lock:
            return len(self._pending_actions.get(session_id, ()))

    def is_session_halted(self, session_id: str) -> bool:
        """Report whether a session already crossed its fault halt threshold."""
        with self._lock:
            return self._safety.get(session_id, _SessionSafety()).halted

    def mark_session_halted(self, session_id: str) -> None:
        """Latch the halted flag once quarantine escalates a frame to HALT_SESSION."""
        with self._lock:
            self._safety.setdefault(session_id, _SessionSafety()).halted = True

    def reset_session_safety(self, session_id: str) -> None:
        """Clear all spray-progression safety state (used when a session rebinds)."""
        with self._lock:
            self._safety.pop(session_id, None)

    def session_safety_state(self, session_id: str) -> SessionSafetyState:
        with self._lock:
            return self._safety.get(session_id, _SessionSafety()).snapshot()

    def arbitrate_directive(
        self,
        *,
        session_id: str,
        tractor_id: str,
        bound_fence_version: int,
        directive: ParsedDirective,
    ) -> RouteDecision | None:
        if directive.is_informational:
            return self._emit_informational(
                session_id=session_id,
                tractor_id=tractor_id,
                bound_fence_version=bound_fence_version,
                directive=directive,
            )

        if self._config.defer_action_batch_until_flush:
            with self._lock:
                bucket = self._pending_actions.setdefault(session_id, [])
                if len(bucket) >= self._config.max_pending_actions_per_session:
                    raise OverflowError(
                        f"Pending action queue exceeded {self._config.max_pending_actions_per_session}"
                    )
                bucket.append(directive)
            return None

        return self._validate_and_commit_action(
            session_id=session_id,
            tractor_id=tractor_id,
            bound_fence_version=bound_fence_version,
            directive=directive,
        )

    def stage_action(self, session_id: str, directive: ParsedDirective) -> int:
        """Explicitly buffer a high-risk nozzle/motion directive prior to batch verification."""
        if directive.is_informational:
            raise ValueError("Informational directives should early-emit instead of staging")
        with self._lock:
            bucket = self._pending_actions.setdefault(session_id, [])
            if len(bucket) >= self._config.max_pending_actions_per_session:
                raise OverflowError(
                    f"Pending action queue exceeded {self._config.max_pending_actions_per_session}"
                )
            bucket.append(directive)
            return len(bucket)

    def flush_staged_actions(
        self,
        *,
        session_id: str,
        tractor_id: str,
        bound_fence_version: int,
    ) -> list[tuple[RouteDecision, ParsedDirective]]:
        with self._lock:
            queued = list(self._pending_actions.pop(session_id, ()))
        decisions: list[tuple[RouteDecision, ParsedDirective]] = []
        for directive in queued:
            decision = self._validate_and_commit_action(
                session_id=session_id,
                tractor_id=tractor_id,
                bound_fence_version=bound_fence_version,
                directive=directive,
            )
            decisions.append((decision, directive))
        return decisions

    def invalidate_session_pending(
        self,
        *,
        session_id: str,
        tractor_id: str,
        old_fence_version: int,
        new_fence_version: int,
        partial_frame: tuple[str, int, int] | None = None,
    ) -> list[QuarantineDecision]:
        """Void all uncommitted staged actions and partial frames after a fence map update."""
        with self._lock:
            queued = list(self._pending_actions.pop(session_id, ()))
        records: list[QuarantineDecision] = []
        for directive in queued:
            rec = self._quarantine.quarantine_stale_partial(
                session_id=session_id,
                tractor_id=tractor_id,
                old_fence_version=old_fence_version,
                new_fence_version=new_fence_version,
                raw_excerpt=f"{directive.kind.value} plot={directive.plot_id}",
                char_start=directive.char_start,
                char_end=directive.char_end,
            )
            records.append(rec)
            self._inc(self._stale_invalidated, session_id)
            self._inc(self._quarantined, session_id)

        if partial_frame is not None:
            excerpt, c_start, c_end = partial_frame
            rec = self._quarantine.quarantine_stale_partial(
                session_id=session_id,
                tractor_id=tractor_id,
                old_fence_version=old_fence_version,
                new_fence_version=new_fence_version,
                raw_excerpt=excerpt,
                char_start=c_start,
                char_end=c_end,
            )
            records.append(rec)
            self._inc(self._stale_invalidated, session_id)
            self._inc(self._quarantined, session_id)
        return records

    def stats(self, session_id: str | None = None) -> ArbiterStats:
        with self._lock:
            if session_id is not None:
                return ArbiterStats(
                    early_emitted=self._early_emitted.get(session_id, 0),
                    buffered_committed=self._buffered_committed.get(session_id, 0),
                    idempotent_replays=self._idempotent_replays.get(session_id, 0),
                    quarantined=self._quarantined.get(session_id, 0),
                    stale_invalidated=self._stale_invalidated.get(session_id, 0),
                    withheld_sprays=self._withheld.get(session_id, 0),
                    halt_blocks=self._halt_blocks.get(session_id, 0),
                )
            return ArbiterStats(
                early_emitted=sum(self._early_emitted.values()),
                buffered_committed=sum(self._buffered_committed.values()),
                idempotent_replays=sum(self._idempotent_replays.values()),
                quarantined=sum(self._quarantined.values()),
                stale_invalidated=sum(self._stale_invalidated.values()),
                withheld_sprays=sum(self._withheld.values()),
                halt_blocks=sum(self._halt_blocks.values()),
            )

    def _emit_informational(
        self,
        *,
        session_id: str,
        tractor_id: str,
        bound_fence_version: int,
        directive: ParsedDirective,
    ) -> RouteDecision:
        # NOTE/PLOT are read-only status broadcasts: they must early-emit but never
        # clear the high-risk alarm or consecutive-fault bookkeeping for the tractor.
        idemp_key = _derive_idempotency_key(session_id, tractor_id, directive)
        payload = directive.to_dict()
        dedup = False
        if self._config.persist_informational_frames:
            _, dedup = self._wal.commit_route_segment(
                idempotency_key=idemp_key,
                session_id=session_id,
                tractor_id=tractor_id,
                plot_id=directive.plot_id,
                fence_version=bound_fence_version,
                directive_kind=directive.kind.value,
                chem_code="",
                rate_ml_mu=0.0,
                area_mu=float(directive.fields.get("area_mu", 0.0) or 0.0),
                total_ml=0.0,
                payload=payload,
                char_start=directive.char_start,
                char_end=directive.char_end,
                require_active_version=False,
            )
        self._inc(self._early_emitted, session_id)
        return RouteDecision(
            stage=EmitStage.EARLY_EMIT,
            approved=True,
            session_id=session_id,
            tractor_id=tractor_id,
            plot_id=directive.plot_id,
            directive_kind=directive.kind.value,
            fence_version=bound_fence_version,
            idempotency_key=idemp_key,
            deduplicated=dedup,
            char_start=directive.char_start,
            char_end=directive.char_end,
            payload=payload,
        )

    def _validate_and_commit_action(
        self,
        *,
        session_id: str,
        tractor_id: str,
        bound_fence_version: int,
        directive: ParsedDirective,
    ) -> RouteDecision:
        active_fence = self._wal.get_active_fence()
        idemp_key = _derive_idempotency_key(session_id, tractor_id, directive)
        payload: dict[str, Any] = directive.to_dict()

        # Rule: once the halt threshold is crossed, even later compliant sprays must
        # never land in the route journal. Informational frames still early-emit.
        with self._lock:
            safety = self._safety.setdefault(session_id, _SessionSafety())
            if safety.halted:
                return self._gate_block(
                    session_id=session_id,
                    tractor_id=tractor_id,
                    bound_fence_version=bound_fence_version,
                    directive=directive,
                    payload=payload,
                    idemp_key=idemp_key,
                    fault_code=FAULT_SESSION_HALTED,
                    severity=QuarantineSeverity.CRITICAL,
                    detail=(
                        "Session halted after fault threshold; all further action "
                        "frames are refused until the session is re-bound"
                    ),
                    counter=self._halt_blocks,
                    guard_verdict=None,
                )

            # Rule: two high-risk spray alarms with only compliant non-spray frames
            # in between -> the next spray command is withheld pending review.
            if directive.kind == DirectiveKind.SPRAY and safety.spray_withheld_armed:
                return self._gate_block(
                    session_id=session_id,
                    tractor_id=tractor_id,
                    bound_fence_version=bound_fence_version,
                    directive=directive,
                    payload=payload,
                    idemp_key=idemp_key,
                    fault_code=FAULT_SPRAY_WITHHELD,
                    severity=QuarantineSeverity.BLOCK,
                    detail=(
                        "Spray withheld: repeated high-risk spray alarm without "
                        "intervening spraying progress"
                    ),
                    counter=self._withheld,
                    guard_verdict=None,
                )

        if bound_fence_version != active_fence.version:
            q_rec = self._quarantine.quarantine_stale_partial(
                session_id=session_id,
                tractor_id=tractor_id,
                old_fence_version=bound_fence_version,
                new_fence_version=active_fence.version,
                raw_excerpt=f"{directive.kind.value} plot={directive.plot_id}",
                char_start=directive.char_start,
                char_end=directive.char_end,
            )
            self._register_high_risk_spray(session_id, directive)
            self._inc(self._stale_invalidated, session_id)
            self._inc(self._quarantined, session_id)
            return RouteDecision(
                stage=EmitStage.QUARANTINED,
                approved=False,
                session_id=session_id,
                tractor_id=tractor_id,
                plot_id=directive.plot_id,
                directive_kind=directive.kind.value,
                fence_version=bound_fence_version,
                idempotency_key=idemp_key,
                deduplicated=False,
                char_start=directive.char_start,
                char_end=directive.char_end,
                payload=payload,
                quarantine=q_rec.to_dict(),
            )

        verdict: GuardVerdict | None = None
        chem_code = ""
        rate_ml_mu = 0.0
        area_mu = 0.0
        total_ml = 0.0

        if directive.kind == DirectiveKind.SPRAY:
            session_fence = self._wal.get_fence_version(bound_fence_version)
            verdict = self._guard.evaluate_spray(
                directive, session_fence, active_fence.version
            )
            if not verdict.approved:
                q_rec = self._quarantine.quarantine_guard_verdict(
                    session_id=session_id,
                    tractor_id=tractor_id,
                    directive=directive,
                    verdict=verdict,
                )
                self._register_high_risk_spray(session_id, directive)
                self._inc(self._quarantined, session_id)
                return RouteDecision(
                    stage=EmitStage.QUARANTINED,
                    approved=False,
                    session_id=session_id,
                    tractor_id=tractor_id,
                    plot_id=directive.plot_id,
                    directive_kind=directive.kind.value,
                    fence_version=bound_fence_version,
                    idempotency_key=idemp_key,
                    deduplicated=False,
                    char_start=directive.char_start,
                    char_end=directive.char_end,
                    payload=payload,
                    guard_verdict=verdict.to_dict(),
                    quarantine=q_rec.to_dict(),
                )
            chem_code = verdict.chem_code
            rate_ml_mu = verdict.rate_ml_mu
            area_mu = verdict.computed_area_mu
            total_ml = verdict.computed_total_ml

        try:
            _, deduplicated = self._wal.commit_route_segment(
                idempotency_key=idemp_key,
                session_id=session_id,
                tractor_id=tractor_id,
                plot_id=directive.plot_id,
                fence_version=bound_fence_version,
                directive_kind=directive.kind.value,
                chem_code=chem_code,
                rate_ml_mu=rate_ml_mu,
                area_mu=area_mu,
                total_ml=total_ml,
                payload=payload,
                char_start=directive.char_start,
                char_end=directive.char_end,
                require_active_version=True,
            )
        except StaleFenceCommitError as exc:
            q_rec = self._quarantine.quarantine_stale_partial(
                session_id=session_id,
                tractor_id=tractor_id,
                old_fence_version=exc.session_version,
                new_fence_version=exc.active_version,
                raw_excerpt=f"{directive.kind.value} plot={directive.plot_id}",
                char_start=directive.char_start,
                char_end=directive.char_end,
            )
            self._register_high_risk_spray(session_id, directive)
            self._inc(self._stale_invalidated, session_id)
            self._inc(self._quarantined, session_id)
            return RouteDecision(
                stage=EmitStage.QUARANTINED,
                approved=False,
                session_id=session_id,
                tractor_id=tractor_id,
                plot_id=directive.plot_id,
                directive_kind=directive.kind.value,
                fence_version=bound_fence_version,
                idempotency_key=idemp_key,
                deduplicated=False,
                char_start=directive.char_start,
                char_end=directive.char_end,
                payload=payload,
                guard_verdict=verdict.to_dict() if verdict else None,
                quarantine=q_rec.to_dict(),
            )

        # A landed action frame (including idempotent replays) is real clean progress.
        self._quarantine.record_clean_frame(session_id)
        if directive.kind == DirectiveKind.SPRAY:
            with self._lock:
                safety = self._safety.setdefault(session_id, _SessionSafety())
                safety.high_risk_alarms_since_spray = 0
                safety.spray_withheld_armed = False
        if deduplicated:
            self._inc(self._idempotent_replays, session_id)
            stage = EmitStage.IDEMPOTENT_REPLAY
        else:
            self._inc(self._buffered_committed, session_id)
            stage = EmitStage.BUFFERED_COMMIT

        return RouteDecision(
            stage=stage,
            approved=True,
            session_id=session_id,
            tractor_id=tractor_id,
            plot_id=directive.plot_id,
            directive_kind=directive.kind.value,
            fence_version=bound_fence_version,
            idempotency_key=idemp_key,
            deduplicated=deduplicated,
            char_start=directive.char_start,
            char_end=directive.char_end,
            payload=payload,
            guard_verdict=verdict.to_dict() if verdict else None,
        )

    def _register_high_risk_spray(
        self, session_id: str, directive: ParsedDirective
    ) -> None:
        """Count a blocked spray and arm withholding once a recurrence is observed.

        Only a spray that actually lands can clear this streak; compliant @UTURN,
        @ENTER, #NOTE frames deliberately leave it untouched.
        """
        if directive.kind != DirectiveKind.SPRAY:
            return
        with self._lock:
            safety = self._safety.setdefault(session_id, _SessionSafety())
            safety.high_risk_alarms_since_spray += 1
            if safety.high_risk_alarms_since_spray >= 2:
                safety.spray_withheld_armed = True

    def _gate_block(
        self,
        *,
        session_id: str,
        tractor_id: str,
        bound_fence_version: int,
        directive: ParsedDirective,
        payload: dict[str, Any],
        idemp_key: str,
        fault_code: str,
        severity: QuarantineSeverity,
        detail: str,
        counter: dict[str, int],
        guard_verdict: GuardVerdict | None,
    ) -> RouteDecision:
        q_rec = self._quarantine.quarantine_safety_gate(
            session_id=session_id,
            tractor_id=tractor_id,
            fence_version=bound_fence_version,
            fault_code=fault_code,
            detail=detail,
            raw_excerpt=f"{directive.kind.value} plot={directive.plot_id}",
            char_start=directive.char_start,
            char_end=directive.char_end,
            severity=severity,
            default_action=RecoveryAction.CONTINUE_NEXT_FRAME,
        )
        self._inc(self._quarantined, session_id)
        self._inc(counter, session_id)
        return RouteDecision(
            stage=EmitStage.QUARANTINED,
            approved=False,
            session_id=session_id,
            tractor_id=tractor_id,
            plot_id=directive.plot_id,
            directive_kind=directive.kind.value,
            fence_version=bound_fence_version,
            idempotency_key=idemp_key,
            deduplicated=False,
            char_start=directive.char_start,
            char_end=directive.char_end,
            payload=payload,
            guard_verdict=guard_verdict,
            quarantine=q_rec.to_dict(),
        )

    def _inc(self, counter: dict[str, int], session_id: str) -> None:
        with self._lock:
            counter[session_id] = counter.get(session_id, 0) + 1

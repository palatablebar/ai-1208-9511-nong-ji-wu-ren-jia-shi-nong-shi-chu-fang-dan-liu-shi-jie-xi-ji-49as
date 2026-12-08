"""Contracts for early-emit vs buffered-validation route arbitration."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class EmitStage(str, Enum):
    """Commit tier assigned to each evaluated agricultural directive."""

    EARLY_EMIT = "EARLY_EMIT"
    BUFFERED_COMMIT = "BUFFERED_COMMIT"
    IDEMPOTENT_REPLAY = "IDEMPOTENT_REPLAY"
    QUARANTINED = "QUARANTINED"


@dataclass(frozen=True)
class ArbiterConfig:
    """Behavior toggles for buffered action validation and idempotency scoping."""

    defer_action_batch_until_flush: bool = False
    persist_informational_frames: bool = False
    max_pending_actions_per_session: int = 256

    def validate(self) -> None:
        if self.max_pending_actions_per_session < 1:
            raise ValueError("max_pending_actions_per_session must be >= 1")


@dataclass(frozen=True)
class RouteDecision:
    """Arbitration outcome for a single parsed directive."""

    stage: EmitStage
    approved: bool
    session_id: str
    tractor_id: str
    plot_id: str
    directive_kind: str
    fence_version: int
    idempotency_key: str
    deduplicated: bool
    char_start: int
    char_end: int
    payload: dict[str, Any] = field(default_factory=dict)
    guard_verdict: dict[str, Any] | None = None
    quarantine: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage": self.stage.value,
            "approved": self.approved,
            "session_id": self.session_id,
            "tractor_id": self.tractor_id,
            "plot_id": self.plot_id,
            "directive_kind": self.directive_kind,
            "fence_version": self.fence_version,
            "idempotency_key": self.idempotency_key,
            "deduplicated": self.deduplicated,
            "char_start": self.char_start,
            "char_end": self.char_end,
            "payload": self.payload,
            "guard_verdict": self.guard_verdict,
            "quarantine": self.quarantine,
        }


@dataclass(frozen=True)
class ArbiterStats:
    """Counters summarizing early emits, buffered commits, deduplications, and blocks."""

    early_emitted: int = 0
    buffered_committed: int = 0
    idempotent_replays: int = 0
    quarantined: int = 0
    stale_invalidated: int = 0
    withheld_sprays: int = 0
    halt_blocks: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "early_emitted": self.early_emitted,
            "buffered_committed": self.buffered_committed,
            "idempotent_replays": self.idempotent_replays,
            "quarantined": self.quarantined,
            "stale_invalidated": self.stale_invalidated,
            "withheld_sprays": self.withheld_sprays,
            "halt_blocks": self.halt_blocks,
        }


@dataclass(frozen=True)
class SessionSafetyState:
    """Per-session spray-progression safety bookkeeping (bounded O(1) memory)."""

    high_risk_alarms_since_spray: int = 0
    spray_withheld_armed: bool = False
    halted: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "high_risk_alarms_since_spray": self.high_risk_alarms_since_spray,
            "spray_withheld_armed": self.spray_withheld_armed,
            "halted": self.halted,
        }

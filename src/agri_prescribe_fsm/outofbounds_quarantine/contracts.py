"""Contracts for fault quarantine, violation severity, and stream recovery actions."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any


class QuarantineSeverity(str, Enum):
    """Severity level assigned to quarantined prescription frames."""

    WARN = "WARN"
    BLOCK = "BLOCK"
    CRITICAL = "CRITICAL"


class RecoveryAction(str, Enum):
    """Deterministic resynchronization instruction following a quarantined frame."""

    CONTINUE_NEXT_FRAME = "CONTINUE_NEXT_FRAME"
    RESYNC_SEMICOLON = "RESYNC_SEMICOLON"
    DROP_PARTIAL_REBIND_VERSION = "DROP_PARTIAL_REBIND_VERSION"
    HALT_SESSION = "HALT_SESSION"


@dataclass(frozen=True)
class QuarantineConfig:
    """Quarantine thresholds for automatic session halt on excessive consecutive faults."""

    max_consecutive_faults: int = 16
    excerpt_max_chars: int = 180

    def validate(self) -> None:
        if self.max_consecutive_faults < 2:
            raise ValueError("max_consecutive_faults must be >= 2")
        if self.excerpt_max_chars < 32:
            raise ValueError("excerpt_max_chars must be >= 32")


@dataclass(frozen=True)
class QuarantineDecision:
    """Persisted fault isolation record and next-step stream recovery plan."""

    record_id: int
    session_id: str
    tractor_id: str
    fence_version: int
    fault_code: str
    severity: QuarantineSeverity
    detail: str
    raw_excerpt: str
    char_start: int
    char_end: int
    recovery_action: RecoveryAction
    consecutive_faults: int
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "record_id": self.record_id,
            "session_id": self.session_id,
            "tractor_id": self.tractor_id,
            "fence_version": self.fence_version,
            "fault_code": self.fault_code,
            "severity": self.severity.value,
            "detail": self.detail,
            "raw_excerpt": self.raw_excerpt,
            "char_start": self.char_start,
            "char_end": self.char_end,
            "recovery_action": self.recovery_action.value,
            "consecutive_faults": self.consecutive_faults,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class QuarantineSummary:
    """Aggregated quarantine telemetry grouped by fault code and severity."""

    total_quarantined: int
    by_fault_code: dict[str, int]
    by_severity: dict[str, int]

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_quarantined": self.total_quarantined,
            "by_fault_code": dict(sorted(self.by_fault_code.items())),
            "by_severity": dict(sorted(self.by_severity.items())),
        }

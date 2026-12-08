"""Contracts and typed errors for the SQLite WAL farmland persistence layer."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class ZoneCategory(str, Enum):
    """Protected geographic categories where pesticide discharge is forbidden."""

    WATER_SOURCE = "WATER_SOURCE"
    AQUACULTURE = "AQUACULTURE"
    VILLAGE = "VILLAGE"
    APIARY = "APIARY"
    ECO_RESERVE = "ECO_RESERVE"


class SessionStatus(str, Enum):
    """Lifecycle status of a tractor streaming prescription session."""

    ACTIVE = "ACTIVE"
    STALE_INVALIDATED = "STALE_INVALIDATED"
    CLOSED = "CLOSED"


class WalStoreError(Exception):
    """Base error raised by the farmland WAL storage layer."""


class OptimisticLockError(WalStoreError):
    """Raised when a geofence update or rollback collides with a newer version."""

    def __init__(self, expected_version: int, actual_version: int) -> None:
        self.expected_version = expected_version
        self.actual_version = actual_version
        super().__init__(
            f"Optimistic lock mismatch: expected fence version {expected_version}, "
            f"but active version is {actual_version}"
        )


class StaleFenceCommitError(WalStoreError):
    """Raised when attempting to commit a spray segment under an outdated fence version."""

    def __init__(self, session_version: int, active_version: int) -> None:
        self.session_version = session_version
        self.active_version = active_version
        super().__init__(
            f"Stale fence commit rejected: session bound to v{session_version}, "
            f"active fence is v{active_version}"
        )


class SessionNotFoundError(WalStoreError):
    """Raised when referencing a tractor session identifier absent from WAL storage."""


@dataclass(frozen=True)
class NoSprayZone:
    """Polygon boundary and safety buffer for a restricted agricultural zone."""

    zone_id: str
    name: str
    category: ZoneCategory
    polygon: tuple[tuple[float, float], ...]
    buffer_m: float = 15.0
    priority: int = 100

    def to_dict(self) -> dict[str, Any]:
        return {
            "zone_id": self.zone_id,
            "name": self.name,
            "category": self.category.value,
            "polygon": [[lon, lat] for lon, lat in self.polygon],
            "buffer_m": self.buffer_m,
            "priority": self.priority,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> NoSprayZone:
        pts = tuple((float(p[0]), float(p[1])) for p in payload["polygon"])
        if len(pts) < 3:
            raise ValueError(f"Zone {payload.get('zone_id')} requires at least 3 vertices")
        return cls(
            zone_id=str(payload["zone_id"]),
            name=str(payload["name"]),
            category=ZoneCategory(str(payload["category"])),
            polygon=pts,
            buffer_m=float(payload.get("buffer_m", 15.0)),
            priority=int(payload.get("priority", 100)),
        )


@dataclass(frozen=True)
class ChemicalPolicy:
    """Agronomic dosage ceiling and whitelist status for a crop-protection agent."""

    chem_code: str
    display_name: str
    max_rate_ml_mu: float
    banned: bool = False
    min_buffer_m: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "chem_code": self.chem_code,
            "display_name": self.display_name,
            "max_rate_ml_mu": self.max_rate_ml_mu,
            "banned": self.banned,
            "min_buffer_m": self.min_buffer_m,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> ChemicalPolicy:
        return cls(
            chem_code=str(payload["chem_code"]).upper(),
            display_name=str(payload.get("display_name", payload["chem_code"])),
            max_rate_ml_mu=float(payload["max_rate_ml_mu"]),
            banned=bool(payload.get("banned", False)),
            min_buffer_m=float(payload.get("min_buffer_m", 0.0)),
        )


@dataclass(frozen=True)
class FenceMapSnapshot:
    """Versioned immutable snapshot of active no-spray zones and chemical limits."""

    version: int
    version_hash: str
    published_by: str
    reason: str
    zones: tuple[NoSprayZone, ...]
    chemicals: dict[str, ChemicalPolicy]
    is_active: bool
    created_at: str
    source_version: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "version_hash": self.version_hash,
            "published_by": self.published_by,
            "reason": self.reason,
            "is_active": self.is_active,
            "created_at": self.created_at,
            "source_version": self.source_version,
            "zones": [z.to_dict() for z in self.zones],
            "chemicals": {k: v.to_dict() for k, v in sorted(self.chemicals.items())},
        }


@dataclass(frozen=True)
class TractorSessionRecord:
    """Persistent checkpoint metadata for an autonomous sprayer prescription stream."""

    session_id: str
    tractor_id: str
    bound_fence_version: int
    status: SessionStatus
    bytes_received: int
    chars_decoded: int
    frames_committed: int
    frames_quarantined: int
    last_checkpoint_offset: int
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "tractor_id": self.tractor_id,
            "bound_fence_version": self.bound_fence_version,
            "status": self.status.value,
            "bytes_received": self.bytes_received,
            "chars_decoded": self.chars_decoded,
            "frames_committed": self.frames_committed,
            "frames_quarantined": self.frames_quarantined,
            "last_checkpoint_offset": self.last_checkpoint_offset,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class CommittedRouteRecord:
    """Idempotently persisted field route directive approved for tractor execution."""

    record_id: int
    idempotency_key: str
    session_id: str
    tractor_id: str
    plot_id: str
    fence_version: int
    directive_kind: str
    chem_code: str
    rate_ml_mu: float
    area_mu: float
    total_ml: float
    payload: dict[str, Any] = field(default_factory=dict)
    char_start: int = 0
    char_end: int = 0
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "record_id": self.record_id,
            "idempotency_key": self.idempotency_key,
            "session_id": self.session_id,
            "tractor_id": self.tractor_id,
            "plot_id": self.plot_id,
            "fence_version": self.fence_version,
            "directive_kind": self.directive_kind,
            "chem_code": self.chem_code,
            "rate_ml_mu": self.rate_ml_mu,
            "area_mu": self.area_mu,
            "total_ml": self.total_ml,
            "payload": self.payload,
            "char_start": self.char_start,
            "char_end": self.char_end,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class QuarantineStoreRecord:
    """Persisted record of a rejected, out-of-bounds, or truncated prescription frame."""

    record_id: int
    session_id: str
    tractor_id: str
    fence_version: int
    fault_code: str
    severity: str
    detail: str
    raw_excerpt: str
    char_start: int
    char_end: int
    recovery_action: str
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "record_id": self.record_id,
            "session_id": self.session_id,
            "tractor_id": self.tractor_id,
            "fence_version": self.fence_version,
            "fault_code": self.fault_code,
            "severity": self.severity,
            "detail": self.detail,
            "raw_excerpt": self.raw_excerpt,
            "char_start": self.char_start,
            "char_end": self.char_end,
            "recovery_action": self.recovery_action,
            "created_at": self.created_at,
        }

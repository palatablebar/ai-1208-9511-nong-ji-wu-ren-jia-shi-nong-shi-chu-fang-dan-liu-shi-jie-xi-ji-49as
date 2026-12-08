"""Contracts for tractor stream intake, session isolation, and bounded buffers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


class IntakeError(Exception):
    """Base error for tractor stream intake and buffer management."""


class BufferQuotaExceededError(IntakeError):
    """Raised when incoming chunk bytes exceed session or global bounded limits."""

    def __init__(
        self,
        session_id: str,
        scope: str,
        attempted_bytes: int,
        limit_bytes: int,
    ) -> None:
        self.session_id = session_id
        self.scope = scope
        self.attempted_bytes = attempted_bytes
        self.limit_bytes = limit_bytes
        super().__init__(
            f"Backpressure limit exceeded ({scope}) on session {session_id}: "
            f"{attempted_bytes} > {limit_bytes} bytes"
        )


class SessionClosedError(IntakeError):
    """Raised when bytes are pushed to a closed or already EOF-terminated session."""


class SessionVersionStaleError(IntakeError):
    """Raised when a tractor session is still bound to a superseded geofence version."""

    def __init__(self, session_id: str, bound_version: int, active_version: int) -> None:
        self.session_id = session_id
        self.bound_version = bound_version
        self.active_version = active_version
        super().__init__(
            f"Session {session_id} bound to stale fence v{bound_version} "
            f"(active v{active_version})"
        )


@dataclass(frozen=True)
class IntakeConfig:
    """Bounded memory limits for streaming prescription intake buffers."""

    max_session_buffer_bytes: int = 65536
    max_global_buffer_bytes: int = 1048576
    compact_threshold_bytes: int = 4096

    def validate(self) -> None:
        if self.max_session_buffer_bytes <= 0:
            raise ValueError("max_session_buffer_bytes must be positive")
        if self.max_global_buffer_bytes < self.max_session_buffer_bytes:
            raise ValueError("max_global_buffer_bytes must be >= max_session_buffer_bytes")
        if self.compact_threshold_bytes <= 0:
            raise ValueError("compact_threshold_bytes must be positive")


@dataclass(frozen=True)
class IntakeChunkReceipt:
    """Acknowledgement returned when raw prescription bytes enter a session buffer."""

    session_id: str
    tractor_id: str
    bound_fence_version: int
    accepted_bytes: int
    buffered_bytes: int
    total_bytes_received: int
    compactions: int
    eof_marked: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "tractor_id": self.tractor_id,
            "bound_fence_version": self.bound_fence_version,
            "accepted_bytes": self.accepted_bytes,
            "buffered_bytes": self.buffered_bytes,
            "total_bytes_received": self.total_bytes_received,
            "compactions": self.compactions,
            "eof_marked": self.eof_marked,
        }


@dataclass(frozen=True)
class SessionBufferSnapshot:
    """Point-in-time telemetry snapshot of a single tractor intake session."""

    session_id: str
    tractor_id: str
    bound_fence_version: int
    active_fence_version: int
    is_stale: bool
    buffered_bytes: int
    total_bytes_received: int
    peak_buffered_bytes: int
    eof_marked: bool
    closed: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "tractor_id": self.tractor_id,
            "bound_fence_version": self.bound_fence_version,
            "active_fence_version": self.active_fence_version,
            "is_stale": self.is_stale,
            "buffered_bytes": self.buffered_bytes,
            "total_bytes_received": self.total_bytes_received,
            "peak_buffered_bytes": self.peak_buffered_bytes,
            "eof_marked": self.eof_marked,
            "closed": self.closed,
        }

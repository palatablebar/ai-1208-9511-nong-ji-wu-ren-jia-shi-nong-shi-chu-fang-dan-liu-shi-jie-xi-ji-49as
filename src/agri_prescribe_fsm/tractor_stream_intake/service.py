"""Bounded multi-session byte intake service for unmanned sprayer streams."""

from __future__ import annotations

from dataclasses import dataclass, field
import threading
import uuid

from agri_prescribe_fsm.farmland_wal_store.contracts import (
    SessionNotFoundError,
    SessionStatus,
)
from agri_prescribe_fsm.farmland_wal_store.service import FarmlandWalStore
from agri_prescribe_fsm.tractor_stream_intake.contracts import (
    BufferQuotaExceededError,
    IntakeChunkReceipt,
    IntakeConfig,
    SessionBufferSnapshot,
    SessionClosedError,
    SessionVersionStaleError,
)


class _BoundedByteBuffer:
    """Cursor-indexed bytearray buffer avoiding O(N^2) prefix slicing copies."""

    def __init__(self, compact_threshold: int) -> None:
        self._buf = bytearray()
        self._read_pos = 0
        self._compact_threshold = max(64, compact_threshold)
        self.peak_bytes = 0
        self.compactions = 0

    def unread_len(self) -> int:
        return len(self._buf) - self._read_pos

    def append(self, chunk: bytes) -> None:
        if chunk:
            self._buf.extend(chunk)
            cur = self.unread_len()
            if cur > self.peak_bytes:
                self.peak_bytes = cur

    def drain(self, max_bytes: int | None = None) -> bytes:
        avail = self.unread_len()
        if avail <= 0:
            return b""
        take = avail if max_bytes is None else min(avail, max(0, max_bytes))
        if take == 0:
            return b""
        end = self._read_pos + take
        out = bytes(memoryview(self._buf)[self._read_pos:end])
        self._read_pos = end
        self._maybe_compact()
        return out

    def clear(self) -> int:
        dropped = self.unread_len()
        self._buf.clear()
        self._read_pos = 0
        return dropped

    def _maybe_compact(self) -> None:
        if self._read_pos == len(self._buf):
            if self._buf:
                self._buf.clear()
                self.compactions += 1
            self._read_pos = 0
        elif self._read_pos >= self._compact_threshold and self._read_pos * 2 >= len(self._buf):
            del self._buf[: self._read_pos]
            self._read_pos = 0
            self.compactions += 1


@dataclass
class _SessionSlot:
    session_id: str
    tractor_id: str
    bound_fence_version: int
    buffer: _BoundedByteBuffer
    total_bytes_received: int = 0
    chars_decoded: int = 0
    last_persisted_bytes: int = 0
    eof_marked: bool = False
    closed: bool = False
    stale: bool = False
    backpressure_hits: int = 0
    history_versions: list[int] = field(default_factory=list)


class TractorStreamIntakeService:
    """Manages isolated tractor streaming sessions with version binding and backpressure."""

    def __init__(
        self,
        wal_store: FarmlandWalStore,
        config: IntakeConfig | None = None,
    ) -> None:
        self._wal = wal_store
        self._config = config or IntakeConfig()
        self._config.validate()
        self._lock = threading.RLock()
        self._sessions: dict[str, _SessionSlot] = {}
        self._global_buffered = 0

    @property
    def config(self) -> IntakeConfig:
        return self._config

    def open_session(
        self,
        tractor_id: str,
        session_id: str | None = None,
    ) -> SessionBufferSnapshot:
        sid = session_id or f"sess-{tractor_id}-{uuid.uuid4().hex[:8]}"
        with self._lock:
            if sid in self._sessions:
                raise ValueError(f"Duplicate tractor session id: {sid}")
            record = self._wal.create_session(sid, tractor_id)
            slot = _SessionSlot(
                session_id=record.session_id,
                tractor_id=record.tractor_id,
                bound_fence_version=record.bound_fence_version,
                buffer=_BoundedByteBuffer(self._config.compact_threshold_bytes),
                history_versions=[record.bound_fence_version],
            )
            self._sessions[sid] = slot
            return self._build_snapshot(slot, record.bound_fence_version)

    def push_bytes(
        self,
        session_id: str,
        chunk: bytes,
        *,
        eof: bool = False,
        reject_if_stale: bool = False,
    ) -> IntakeChunkReceipt:
        if not isinstance(chunk, (bytes, bytearray, memoryview)):
            raise TypeError("chunk must be bytes-like")
        raw = bytes(chunk)
        with self._lock:
            slot = self._require_slot(session_id)
            if slot.closed:
                raise SessionClosedError(f"Session {session_id} is closed")
            if slot.eof_marked and raw:
                raise SessionClosedError(f"Session {session_id} already received EOF")

            active_ver = self._wal.get_active_fence().version
            if slot.bound_fence_version != active_ver:
                slot.stale = True
                if reject_if_stale:
                    raise SessionVersionStaleError(
                        session_id, slot.bound_fence_version, active_ver
                    )

            projected_session = slot.buffer.unread_len() + len(raw)
            if projected_session > self._config.max_session_buffer_bytes:
                slot.backpressure_hits += 1
                raise BufferQuotaExceededError(
                    session_id=session_id,
                    scope="session",
                    attempted_bytes=projected_session,
                    limit_bytes=self._config.max_session_buffer_bytes,
                )

            projected_global = self._global_buffered + len(raw)
            if projected_global > self._config.max_global_buffer_bytes:
                slot.backpressure_hits += 1
                raise BufferQuotaExceededError(
                    session_id=session_id,
                    scope="global",
                    attempted_bytes=projected_global,
                    limit_bytes=self._config.max_global_buffer_bytes,
                )

            slot.buffer.append(raw)
            self._global_buffered += len(raw)
            slot.total_bytes_received += len(raw)
            if eof:
                slot.eof_marked = True

            if eof or (
                slot.total_bytes_received - slot.last_persisted_bytes
                >= self._config.compact_threshold_bytes
            ):
                slot.last_persisted_bytes = slot.total_bytes_received
                self._wal.update_session_checkpoint(
                    session_id=session_id,
                    bytes_received=slot.total_bytes_received,
                    chars_decoded=slot.chars_decoded,
                    last_checkpoint_offset=slot.total_bytes_received - slot.buffer.unread_len(),
                )
            return IntakeChunkReceipt(
                session_id=slot.session_id,
                tractor_id=slot.tractor_id,
                bound_fence_version=slot.bound_fence_version,
                accepted_bytes=len(raw),
                buffered_bytes=slot.buffer.unread_len(),
                total_bytes_received=slot.total_bytes_received,
                compactions=slot.buffer.compactions,
                eof_marked=slot.eof_marked,
            )

    def drain_bytes(self, session_id: str, max_bytes: int | None = None) -> bytes:
        with self._lock:
            slot = self._require_slot(session_id)
            drained = slot.buffer.drain(max_bytes)
            self._global_buffered = max(0, self._global_buffered - len(drained))
            return drained

    def record_decoded_progress(
        self, session_id: str, chars_decoded: int, *, force_persist: bool = False
    ) -> None:
        with self._lock:
            slot = self._require_slot(session_id)
            slot.chars_decoded = int(chars_decoded)
            if force_persist or slot.eof_marked:
                slot.last_persisted_bytes = slot.total_bytes_received
                self._wal.update_session_checkpoint(
                    session_id=session_id,
                    bytes_received=slot.total_bytes_received,
                    chars_decoded=slot.chars_decoded,
                    last_checkpoint_offset=slot.total_bytes_received - slot.buffer.unread_len(),
                )

    def evict_session_buffer(self, session_id: str) -> int:
        with self._lock:
            slot = self._require_slot(session_id)
            dropped = slot.buffer.clear()
            self._global_buffered = max(0, self._global_buffered - dropped)
            return dropped

    def sync_stale_sessions(self, new_fence_version: int) -> list[str]:
        with self._lock:
            stale_ids = set(self._wal.mark_stale_sessions(new_fence_version))
            for sid, slot in self._sessions.items():
                if not slot.closed and slot.bound_fence_version < new_fence_version:
                    slot.stale = True
                    stale_ids.add(sid)
            return sorted(stale_ids)

    def rebind_session(self, session_id: str) -> SessionBufferSnapshot:
        with self._lock:
            slot = self._require_slot(session_id)
            if slot.closed:
                raise SessionClosedError(f"Cannot rebind closed session {session_id}")
            dropped = slot.buffer.clear()
            self._global_buffered = max(0, self._global_buffered - dropped)
            updated = self._wal.rebind_session(session_id)
            slot.bound_fence_version = updated.bound_fence_version
            slot.stale = False
            slot.eof_marked = False
            slot.history_versions.append(updated.bound_fence_version)
            return self._build_snapshot(slot, updated.bound_fence_version)

    def close_session(self, session_id: str) -> SessionBufferSnapshot:
        with self._lock:
            slot = self._require_slot(session_id)
            dropped = slot.buffer.clear()
            self._global_buffered = max(0, self._global_buffered - dropped)
            slot.closed = True
            self._wal.update_session_checkpoint(
                session_id=session_id,
                bytes_received=slot.total_bytes_received,
                chars_decoded=slot.chars_decoded,
                last_checkpoint_offset=slot.total_bytes_received,
                status=SessionStatus.CLOSED,
            )
            active_ver = self._wal.get_active_fence().version
            return self._build_snapshot(slot, active_ver)

    def snapshot_session(self, session_id: str) -> SessionBufferSnapshot:
        with self._lock:
            slot = self._require_slot(session_id)
            active_ver = self._wal.get_active_fence().version
            return self._build_snapshot(slot, active_ver)

    def list_session_snapshots(self) -> list[SessionBufferSnapshot]:
        with self._lock:
            active_ver = self._wal.get_active_fence().version
            return [
                self._build_snapshot(slot, active_ver)
                for slot in self._sessions.values()
            ]

    def total_buffered_bytes(self) -> int:
        with self._lock:
            return self._global_buffered

    def bound_fence_version(self, session_id: str) -> int:
        with self._lock:
            return self._require_slot(session_id).bound_fence_version

    def tractor_id_for(self, session_id: str) -> str:
        with self._lock:
            return self._require_slot(session_id).tractor_id

    def _require_slot(self, session_id: str) -> _SessionSlot:
        slot = self._sessions.get(session_id)
        if slot is None:
            raise SessionNotFoundError(f"Intake session not registered: {session_id}")
        return slot

    def _build_snapshot(
        self, slot: _SessionSlot, active_ver: int
    ) -> SessionBufferSnapshot:
        is_stale = slot.stale or (slot.bound_fence_version != active_ver)
        return SessionBufferSnapshot(
            session_id=slot.session_id,
            tractor_id=slot.tractor_id,
            bound_fence_version=slot.bound_fence_version,
            active_fence_version=active_ver,
            is_stale=is_stale,
            buffered_bytes=slot.buffer.unread_len(),
            total_bytes_received=slot.total_bytes_received,
            peak_buffered_bytes=slot.buffer.peak_bytes,
            eof_marked=slot.eof_marked,
            closed=slot.closed,
        )

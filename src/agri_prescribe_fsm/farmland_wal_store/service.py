"""SQLite WAL persistence engine for geofence versions, sessions, and idempotent routes."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any, Iterable

from agri_prescribe_fsm.farmland_wal_store.contracts import (
    ChemicalPolicy,
    CommittedRouteRecord,
    FenceMapSnapshot,
    NoSprayZone,
    OptimisticLockError,
    QuarantineStoreRecord,
    SessionNotFoundError,
    SessionStatus,
    StaleFenceCommitError,
    TractorSessionRecord,
    WalStoreError,
    ZoneCategory,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _compute_fence_hash(
    zones: Iterable[NoSprayZone], chemicals: dict[str, ChemicalPolicy]
) -> str:
    canonical = {
        "zones": [z.to_dict() for z in sorted(zones, key=lambda item: item.zone_id)],
        "chemicals": {k: v.to_dict() for k, v in sorted(chemicals.items())},
    }
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:16]


def default_fence_seed() -> tuple[tuple[NoSprayZone, ...], dict[str, ChemicalPolicy]]:
    """Build default water-source / aquaculture zones and chemical redlines."""
    zones = (
        NoSprayZone(
            zone_id="WZ-01",
            name="东湾饮用水源涵养区",
            category=ZoneCategory.WATER_SOURCE,
            polygon=(
                (116.3260, 39.9100),
                (116.3295, 39.9100),
                (116.3295, 39.9130),
                (116.3260, 39.9130),
            ),
            buffer_m=20.0,
            priority=100,
        ),
        NoSprayZone(
            zone_id="AQ-02",
            name="河岸青虾养殖塘",
            category=ZoneCategory.AQUACULTURE,
            polygon=(
                (116.3200, 39.9145),
                (116.3235, 39.9145),
                (116.3235, 39.9170),
                (116.3200, 39.9170),
            ),
            buffer_m=15.0,
            priority=95,
        ),
    )
    chemicals = {
        "AZX-250": ChemicalPolicy(
            chem_code="AZX-250",
            display_name="嘧菌酯悬浮剂",
            max_rate_ml_mu=45.0,
            banned=False,
            min_buffer_m=15.0,
        ),
        "CLM-180": ChemicalPolicy(
            chem_code="CLM-180",
            display_name="氯虫苯甲酰胺",
            max_rate_ml_mu=30.0,
            banned=False,
            min_buffer_m=20.0,
        ),
        "GLY-100": ChemicalPolicy(
            chem_code="GLY-100",
            display_name="草甘膦异丙胺盐",
            max_rate_ml_mu=60.0,
            banned=False,
            min_buffer_m=25.0,
        ),
        "PRQ-999": ChemicalPolicy(
            chem_code="PRQ-999",
            display_name="百草枯水剂",
            max_rate_ml_mu=0.0,
            banned=True,
            min_buffer_m=100.0,
        ),
    }
    return zones, chemicals


class FarmlandWalStore:
    """Thread-safe SQLite WAL repository with optimistic locking and idempotent commits."""

    def __init__(self, db_path: str | Path, busy_timeout_ms: int = 5000) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._fence_cache: dict[int, FenceMapSnapshot] = {}
        self._active_fence_cache: FenceMapSnapshot | None = None
        self._conn = sqlite3.connect(
            str(self._db_path),
            timeout=max(1.0, busy_timeout_ms / 1000.0),
            isolation_level=None,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)};")
            self._init_schema()
            self._bootstrap_default_fence()

    @property
    def db_path(self) -> Path:
        return self._db_path

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS fence_versions (
                version INTEGER PRIMARY KEY,
                version_hash TEXT NOT NULL,
                published_by TEXT NOT NULL,
                reason TEXT NOT NULL,
                zones_json TEXT NOT NULL,
                chemicals_json TEXT NOT NULL,
                is_active INTEGER NOT NULL DEFAULT 0,
                source_version INTEGER,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS tractor_sessions (
                session_id TEXT PRIMARY KEY,
                tractor_id TEXT NOT NULL,
                bound_fence_version INTEGER NOT NULL,
                status TEXT NOT NULL,
                bytes_received INTEGER NOT NULL DEFAULT 0,
                chars_decoded INTEGER NOT NULL DEFAULT 0,
                frames_committed INTEGER NOT NULL DEFAULT 0,
                frames_quarantined INTEGER NOT NULL DEFAULT 0,
                last_checkpoint_offset INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(bound_fence_version) REFERENCES fence_versions(version)
            );

            CREATE TABLE IF NOT EXISTS committed_routes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                idempotency_key TEXT UNIQUE NOT NULL,
                session_id TEXT NOT NULL,
                tractor_id TEXT NOT NULL,
                plot_id TEXT NOT NULL,
                fence_version INTEGER NOT NULL,
                directive_kind TEXT NOT NULL,
                chem_code TEXT NOT NULL,
                rate_ml_mu REAL NOT NULL,
                area_mu REAL NOT NULL,
                total_ml REAL NOT NULL,
                payload_json TEXT NOT NULL,
                char_start INTEGER NOT NULL,
                char_end INTEGER NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_committed_session
                ON committed_routes(session_id, id);

            CREATE TABLE IF NOT EXISTS quarantined_frames (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                tractor_id TEXT NOT NULL,
                fence_version INTEGER NOT NULL,
                fault_code TEXT NOT NULL,
                severity TEXT NOT NULL,
                detail TEXT NOT NULL,
                raw_excerpt TEXT NOT NULL,
                char_start INTEGER NOT NULL,
                char_end INTEGER NOT NULL,
                recovery_action TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_quarantine_session
                ON quarantined_frames(session_id, id);
            """
        )

    def _bootstrap_default_fence(self) -> None:
        row = self._conn.execute("SELECT COUNT(*) AS cnt FROM fence_versions").fetchone()
        if row and int(row["cnt"]) > 0:
            return
        zones, chemicals = default_fence_seed()
        version_hash = _compute_fence_hash(zones, chemicals)
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._conn.execute(
                """
                INSERT INTO fence_versions(
                    version, version_hash, published_by, reason,
                    zones_json, chemicals_json, is_active, source_version, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 1, NULL, ?)
                """,
                (
                    1,
                    version_hash,
                    "system-bootstrap",
                    "initial farmland water-source and aquaculture no-spray fence",
                    json.dumps([z.to_dict() for z in zones], ensure_ascii=False),
                    json.dumps(
                        {k: v.to_dict() for k, v in chemicals.items()},
                        ensure_ascii=False,
                    ),
                    _utc_now_iso(),
                ),
            )
            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise

    def _row_to_fence(self, row: sqlite3.Row) -> FenceMapSnapshot:
        raw_zones = json.loads(row["zones_json"])
        raw_chems = json.loads(row["chemicals_json"])
        zones = tuple(NoSprayZone.from_dict(item) for item in raw_zones)
        chems = {k.upper(): ChemicalPolicy.from_dict(v) for k, v in raw_chems.items()}
        return FenceMapSnapshot(
            version=int(row["version"]),
            version_hash=str(row["version_hash"]),
            published_by=str(row["published_by"]),
            reason=str(row["reason"]),
            zones=zones,
            chemicals=chems,
            is_active=bool(row["is_active"]),
            created_at=str(row["created_at"]),
            source_version=(
                int(row["source_version"]) if row["source_version"] is not None else None
            ),
        )

    def _row_to_session(self, row: sqlite3.Row) -> TractorSessionRecord:
        return TractorSessionRecord(
            session_id=str(row["session_id"]),
            tractor_id=str(row["tractor_id"]),
            bound_fence_version=int(row["bound_fence_version"]),
            status=SessionStatus(str(row["status"])),
            bytes_received=int(row["bytes_received"]),
            chars_decoded=int(row["chars_decoded"]),
            frames_committed=int(row["frames_committed"]),
            frames_quarantined=int(row["frames_quarantined"]),
            last_checkpoint_offset=int(row["last_checkpoint_offset"]),
            updated_at=str(row["updated_at"]),
        )

    def _row_to_route(self, row: sqlite3.Row) -> CommittedRouteRecord:
        return CommittedRouteRecord(
            record_id=int(row["id"]),
            idempotency_key=str(row["idempotency_key"]),
            session_id=str(row["session_id"]),
            tractor_id=str(row["tractor_id"]),
            plot_id=str(row["plot_id"]),
            fence_version=int(row["fence_version"]),
            directive_kind=str(row["directive_kind"]),
            chem_code=str(row["chem_code"]),
            rate_ml_mu=float(row["rate_ml_mu"]),
            area_mu=float(row["area_mu"]),
            total_ml=float(row["total_ml"]),
            payload=json.loads(row["payload_json"]),
            char_start=int(row["char_start"]),
            char_end=int(row["char_end"]),
            created_at=str(row["created_at"]),
        )

    def _row_to_quarantine(self, row: sqlite3.Row) -> QuarantineStoreRecord:
        return QuarantineStoreRecord(
            record_id=int(row["id"]),
            session_id=str(row["session_id"]),
            tractor_id=str(row["tractor_id"]),
            fence_version=int(row["fence_version"]),
            fault_code=str(row["fault_code"]),
            severity=str(row["severity"]),
            detail=str(row["detail"]),
            raw_excerpt=str(row["raw_excerpt"]),
            char_start=int(row["char_start"]),
            char_end=int(row["char_end"]),
            recovery_action=str(row["recovery_action"]),
            created_at=str(row["created_at"]),
        )

    def get_active_fence(self) -> FenceMapSnapshot:
        with self._lock:
            if self._active_fence_cache is not None:
                return self._active_fence_cache
            row = self._conn.execute(
                "SELECT * FROM fence_versions WHERE is_active = 1 ORDER BY version DESC LIMIT 1"
            ).fetchone()
            if row is None:
                raise WalStoreError("No active geofence version found in WAL store")
            snap = self._row_to_fence(row)
            self._fence_cache[snap.version] = snap
            self._active_fence_cache = snap
            return snap

    def get_fence_version(self, version: int) -> FenceMapSnapshot:
        with self._lock:
            cached = self._fence_cache.get(int(version))
            if cached is not None:
                return cached
            row = self._conn.execute(
                "SELECT * FROM fence_versions WHERE version = ?", (int(version),)
            ).fetchone()
            if row is None:
                raise WalStoreError(f"Geofence version {version} does not exist")
            snap = self._row_to_fence(row)
            self._fence_cache[snap.version] = snap
            return snap

    def list_fence_versions(self) -> list[FenceMapSnapshot]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM fence_versions ORDER BY version ASC"
            ).fetchall()
            return [self._row_to_fence(r) for r in rows]

    def publish_fence_version(
        self,
        zones: Iterable[NoSprayZone],
        chemicals: dict[str, ChemicalPolicy],
        published_by: str,
        reason: str,
        expected_version: int,
    ) -> FenceMapSnapshot:
        zone_tuple = tuple(zones)
        chem_map = {k.upper(): v for k, v in chemicals.items()}
        version_hash = _compute_fence_hash(zone_tuple, chem_map)
        now = _utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self._conn.execute(
                    "SELECT version FROM fence_versions WHERE is_active = 1 LIMIT 1"
                ).fetchone()
                actual = int(cur["version"]) if cur else 0
                if actual != expected_version:
                    raise OptimisticLockError(expected_version, actual)
                max_row = self._conn.execute(
                    "SELECT COALESCE(MAX(version), 0) AS mv FROM fence_versions"
                ).fetchone()
                next_ver = int(max_row["mv"]) + 1
                self._conn.execute("UPDATE fence_versions SET is_active = 0 WHERE is_active = 1")
                self._conn.execute(
                    """
                    INSERT INTO fence_versions(
                        version, version_hash, published_by, reason,
                        zones_json, chemicals_json, is_active, source_version, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 1, NULL, ?)
                    """,
                    (
                        next_ver,
                        version_hash,
                        published_by,
                        reason,
                        json.dumps([z.to_dict() for z in zone_tuple], ensure_ascii=False),
                        json.dumps(
                            {k: v.to_dict() for k, v in chem_map.items()},
                            ensure_ascii=False,
                        ),
                        now,
                    ),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            self._fence_cache.clear()
            self._active_fence_cache = None
            return self.get_active_fence()

    def rollback_fence_version(
        self,
        target_version: int,
        published_by: str,
        reason: str,
        expected_version: int,
    ) -> FenceMapSnapshot:
        now = _utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self._conn.execute(
                    "SELECT version FROM fence_versions WHERE is_active = 1 LIMIT 1"
                ).fetchone()
                actual = int(cur["version"]) if cur else 0
                if actual != expected_version:
                    raise OptimisticLockError(expected_version, actual)
                target = self._conn.execute(
                    "SELECT * FROM fence_versions WHERE version = ?",
                    (int(target_version),),
                ).fetchone()
                if target is None:
                    raise WalStoreError(f"Rollback target version {target_version} not found")
                max_row = self._conn.execute(
                    "SELECT COALESCE(MAX(version), 0) AS mv FROM fence_versions"
                ).fetchone()
                next_ver = int(max_row["mv"]) + 1
                self._conn.execute("UPDATE fence_versions SET is_active = 0 WHERE is_active = 1")
                self._conn.execute(
                    """
                    INSERT INTO fence_versions(
                        version, version_hash, published_by, reason,
                        zones_json, chemicals_json, is_active, source_version, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
                    """,
                    (
                        next_ver,
                        str(target["version_hash"]),
                        published_by,
                        reason,
                        str(target["zones_json"]),
                        str(target["chemicals_json"]),
                        int(target_version),
                        now,
                    ),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            self._fence_cache.clear()
            self._active_fence_cache = None
            return self.get_active_fence()

    def create_session(
        self,
        session_id: str,
        tractor_id: str,
        bound_fence_version: int | None = None,
    ) -> TractorSessionRecord:
        now = _utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if bound_fence_version is None:
                    cur = self._conn.execute(
                        "SELECT version FROM fence_versions WHERE is_active = 1 LIMIT 1"
                    ).fetchone()
                    if cur is None:
                        raise WalStoreError("No active geofence version available")
                    fence_ver = int(cur["version"])
                else:
                    fence_ver = int(bound_fence_version)
                self._conn.execute(
                    """
                    INSERT INTO tractor_sessions(
                        session_id, tractor_id, bound_fence_version, status,
                        bytes_received, chars_decoded, frames_committed,
                        frames_quarantined, last_checkpoint_offset, updated_at
                    ) VALUES (?, ?, ?, ?, 0, 0, 0, 0, 0, ?)
                    """,
                    (session_id, tractor_id, fence_ver, SessionStatus.ACTIVE.value, now),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            return self.get_session(session_id)

    def get_session(self, session_id: str) -> TractorSessionRecord:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM tractor_sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            if row is None:
                raise SessionNotFoundError(f"Unknown tractor session: {session_id}")
            return self._row_to_session(row)

    def list_sessions(self) -> list[TractorSessionRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM tractor_sessions ORDER BY updated_at DESC, session_id ASC"
            ).fetchall()
            return [self._row_to_session(r) for r in rows]

    def update_session_checkpoint(
        self,
        session_id: str,
        bytes_received: int,
        chars_decoded: int,
        last_checkpoint_offset: int,
        status: SessionStatus | None = None,
    ) -> TractorSessionRecord:
        now = _utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if status is not None:
                    cur = self._conn.execute(
                        """
                        UPDATE tractor_sessions
                        SET bytes_received = ?, chars_decoded = ?,
                            last_checkpoint_offset = ?, status = ?, updated_at = ?
                        WHERE session_id = ?
                        """,
                        (
                            int(bytes_received),
                            int(chars_decoded),
                            int(last_checkpoint_offset),
                            status.value,
                            now,
                            session_id,
                        ),
                    )
                else:
                    cur = self._conn.execute(
                        """
                        UPDATE tractor_sessions
                        SET bytes_received = ?, chars_decoded = ?,
                            last_checkpoint_offset = ?, updated_at = ?
                        WHERE session_id = ?
                        """,
                        (
                            int(bytes_received),
                            int(chars_decoded),
                            int(last_checkpoint_offset),
                            now,
                            session_id,
                        ),
                    )
                if cur.rowcount == 0:
                    raise SessionNotFoundError(f"Unknown tractor session: {session_id}")
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            return self.get_session(session_id)

    def mark_stale_sessions(self, new_fence_version: int) -> list[str]:
        now = _utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                rows = self._conn.execute(
                    """
                    SELECT session_id FROM tractor_sessions
                    WHERE status = ? AND bound_fence_version < ?
                    """,
                    (SessionStatus.ACTIVE.value, int(new_fence_version)),
                ).fetchall()
                stale_ids = [str(r["session_id"]) for r in rows]
                if stale_ids:
                    self._conn.execute(
                        """
                        UPDATE tractor_sessions
                        SET status = ?, updated_at = ?
                        WHERE status = ? AND bound_fence_version < ?
                        """,
                        (
                            SessionStatus.STALE_INVALIDATED.value,
                            now,
                            SessionStatus.ACTIVE.value,
                            int(new_fence_version),
                        ),
                    )
                self._conn.execute("COMMIT")
                return stale_ids
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def rebind_session(self, session_id: str) -> TractorSessionRecord:
        now = _utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                active = self._conn.execute(
                    "SELECT version FROM fence_versions WHERE is_active = 1 LIMIT 1"
                ).fetchone()
                if active is None:
                    raise WalStoreError("No active geofence version available for rebind")
                cur = self._conn.execute(
                    """
                    UPDATE tractor_sessions
                    SET bound_fence_version = ?, status = ?, updated_at = ?
                    WHERE session_id = ?
                    """,
                    (int(active["version"]), SessionStatus.ACTIVE.value, now, session_id),
                )
                if cur.rowcount == 0:
                    raise SessionNotFoundError(f"Unknown tractor session: {session_id}")
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            return self.get_session(session_id)

    def commit_route_segment(
        self,
        *,
        idempotency_key: str,
        session_id: str,
        tractor_id: str,
        plot_id: str,
        fence_version: int,
        directive_kind: str,
        chem_code: str,
        rate_ml_mu: float,
        area_mu: float,
        total_ml: float,
        payload: dict[str, Any],
        char_start: int,
        char_end: int,
        require_active_version: bool = True,
    ) -> tuple[CommittedRouteRecord, bool]:
        """Atomically persist an approved route segment with idempotency deduplication."""
        now = _utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                existing = self._conn.execute(
                    "SELECT * FROM committed_routes WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
                if existing is not None:
                    self._conn.execute("COMMIT")
                    return self._row_to_route(existing), True

                if require_active_version:
                    active_row = self._conn.execute(
                        "SELECT version FROM fence_versions WHERE is_active = 1 LIMIT 1"
                    ).fetchone()
                    active_ver = int(active_row["version"]) if active_row else 0
                    if int(fence_version) != active_ver:
                        raise StaleFenceCommitError(int(fence_version), active_ver)

                cur = self._conn.execute(
                    """
                    INSERT INTO committed_routes(
                        idempotency_key, session_id, tractor_id, plot_id, fence_version,
                        directive_kind, chem_code, rate_ml_mu, area_mu, total_ml,
                        payload_json, char_start, char_end, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        idempotency_key,
                        session_id,
                        tractor_id,
                        plot_id,
                        int(fence_version),
                        directive_kind,
                        chem_code,
                        float(rate_ml_mu),
                        float(area_mu),
                        float(total_ml),
                        json.dumps(payload, ensure_ascii=False, sort_keys=True),
                        int(char_start),
                        int(char_end),
                        now,
                    ),
                )
                row_id = int(cur.lastrowid)
                self._conn.execute(
                    """
                    UPDATE tractor_sessions
                    SET frames_committed = frames_committed + 1, updated_at = ?
                    WHERE session_id = ?
                    """,
                    (now, session_id),
                )
                inserted = self._conn.execute(
                    "SELECT * FROM committed_routes WHERE id = ?", (row_id,)
                ).fetchone()
                self._conn.execute("COMMIT")
                return self._row_to_route(inserted), False
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def record_quarantine(
        self,
        *,
        session_id: str,
        tractor_id: str,
        fence_version: int,
        fault_code: str,
        severity: str,
        detail: str,
        raw_excerpt: str,
        char_start: int,
        char_end: int,
        recovery_action: str,
    ) -> QuarantineStoreRecord:
        now = _utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self._conn.execute(
                    """
                    INSERT INTO quarantined_frames(
                        session_id, tractor_id, fence_version, fault_code,
                        severity, detail, raw_excerpt, char_start, char_end,
                        recovery_action, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        session_id,
                        tractor_id,
                        int(fence_version),
                        fault_code,
                        severity,
                        detail,
                        raw_excerpt[:240],
                        int(char_start),
                        int(char_end),
                        recovery_action,
                        now,
                    ),
                )
                row_id = int(cur.lastrowid)
                self._conn.execute(
                    """
                    UPDATE tractor_sessions
                    SET frames_quarantined = frames_quarantined + 1, updated_at = ?
                    WHERE session_id = ?
                    """,
                    (now, session_id),
                )
                row = self._conn.execute(
                    "SELECT * FROM quarantined_frames WHERE id = ?", (row_id,)
                ).fetchone()
                self._conn.execute("COMMIT")
                return self._row_to_quarantine(row)
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def list_committed_routes(
        self, session_id: str | None = None, limit: int = 200
    ) -> list[CommittedRouteRecord]:
        with self._lock:
            if session_id is not None:
                rows = self._conn.execute(
                    """
                    SELECT * FROM committed_routes
                    WHERE session_id = ?
                    ORDER BY id ASC LIMIT ?
                    """,
                    (session_id, int(limit)),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM committed_routes ORDER BY id ASC LIMIT ?",
                    (int(limit),),
                ).fetchall()
            return [self._row_to_route(r) for r in rows]

    def list_quarantined_frames(
        self, session_id: str | None = None, limit: int = 200
    ) -> list[QuarantineStoreRecord]:
        with self._lock:
            if session_id is not None:
                rows = self._conn.execute(
                    """
                    SELECT * FROM quarantined_frames
                    WHERE session_id = ?
                    ORDER BY id ASC LIMIT ?
                    """,
                    (session_id, int(limit)),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM quarantined_frames ORDER BY id ASC LIMIT ?",
                    (int(limit),),
                ).fetchall()
            return [self._row_to_quarantine(r) for r in rows]

    def journal_mode(self) -> str:
        with self._lock:
            row = self._conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else ""

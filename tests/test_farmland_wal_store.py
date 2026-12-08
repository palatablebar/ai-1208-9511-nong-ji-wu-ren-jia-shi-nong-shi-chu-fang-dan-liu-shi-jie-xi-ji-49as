"""Unit tests for farmland_wal_store SQLite WAL persistence and locking."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from agri_prescribe_fsm.farmland_wal_store import (
    FarmlandWalStore,
    NoSprayZone,
    OptimisticLockError,
    SessionStatus,
    StaleFenceCommitError,
    ZoneCategory,
)


class TestFarmlandWalStore(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_wal_")
        self.store = FarmlandWalStore(Path(self._tmp.name) / "wal.sqlite3")

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_wal_mode_and_default_fence_bootstrap(self) -> None:
        self.assertEqual(self.store.journal_mode(), "wal")
        active = self.store.get_active_fence()
        self.assertEqual(active.version, 1)
        self.assertTrue(active.is_active)
        self.assertGreaterEqual(len(active.zones), 2)
        self.assertIn("AZX-250", active.chemicals)
        self.assertTrue(active.chemicals["PRQ-999"].banned)

    def test_optimistic_lock_rejects_stale_fence_publish(self) -> None:
        v1 = self.store.get_active_fence()
        extra = NoSprayZone(
            zone_id="AP-03",
            name="河东养蜂场",
            category=ZoneCategory.APIARY,
            polygon=(
                (116.332, 39.910),
                (116.334, 39.910),
                (116.334, 39.912),
                (116.332, 39.912),
            ),
            buffer_m=30.0,
        )
        v2 = self.store.publish_fence_version(
            zones=(*v1.zones, extra),
            chemicals=v1.chemicals,
            published_by="ops-a",
            reason="add apiary exclusion",
            expected_version=1,
        )
        self.assertEqual(v2.version, 2)
        with self.assertRaises(OptimisticLockError) as ctx:
            self.store.publish_fence_version(
                zones=v1.zones,
                chemicals=v1.chemicals,
                published_by="ops-b",
                reason="stale overwrite attempt",
                expected_version=1,
            )
        self.assertEqual(ctx.exception.expected_version, 1)
        self.assertEqual(ctx.exception.actual_version, 2)
        self.assertEqual(self.store.get_active_fence().version, 2)

    def test_rollback_creates_monotonic_fence_version_and_marks_stale_sessions(self) -> None:
        v1 = self.store.get_active_fence()
        s1 = self.store.create_session("sess-v1", "TR-01")
        self.assertEqual(s1.bound_fence_version, 1)

        v2 = self.store.publish_fence_version(
            zones=v1.zones[:1],
            chemicals=v1.chemicals,
            published_by="ops",
            reason="temporarily trim zone",
            expected_version=1,
        )
        stale = self.store.mark_stale_sessions(v2.version)
        self.assertEqual(stale, ["sess-v1"])
        self.assertEqual(
            self.store.get_session("sess-v1").status, SessionStatus.STALE_INVALIDATED
        )

        v3 = self.store.rollback_fence_version(
            target_version=1,
            published_by="ops",
            reason="restore water and aquaculture fence",
            expected_version=2,
        )
        self.assertEqual(v3.version, 3)
        self.assertEqual(v3.source_version, 1)
        self.assertEqual(v3.version_hash, v1.version_hash)

    def test_idempotent_route_commit_deduplicates_retransmitted_spray(self) -> None:
        self.store.create_session("sess-idem", "TR-02")
        first, dup1 = self.store.commit_route_segment(
            idempotency_key="idemp:TR-02:P-1:seg-01",
            session_id="sess-idem",
            tractor_id="TR-02",
            plot_id="P-1",
            fence_version=1,
            directive_kind="SPRAY",
            chem_code="AZX-250",
            rate_ml_mu=35.0,
            area_mu=4.2,
            total_ml=147.0,
            payload={"chem": "AZX-250"},
            char_start=10,
            char_end=95,
        )
        second, dup2 = self.store.commit_route_segment(
            idempotency_key="idemp:TR-02:P-1:seg-01",
            session_id="sess-idem",
            tractor_id="TR-02",
            plot_id="P-1",
            fence_version=1,
            directive_kind="SPRAY",
            chem_code="AZX-250",
            rate_ml_mu=35.0,
            area_mu=4.2,
            total_ml=147.0,
            payload={"chem": "AZX-250"},
            char_start=10,
            char_end=95,
        )
        self.assertFalse(dup1)
        self.assertTrue(dup2)
        self.assertEqual(first.record_id, second.record_id)
        self.assertEqual(len(self.store.list_committed_routes("sess-idem")), 1)
        self.assertEqual(self.store.get_session("sess-idem").frames_committed, 1)

    def test_stale_fence_commit_rejected_inside_transaction(self) -> None:
        v1 = self.store.get_active_fence()
        self.store.create_session("sess-stale", "TR-03")
        self.store.publish_fence_version(
            zones=v1.zones,
            chemicals=v1.chemicals,
            published_by="ops",
            reason="rotate fence epoch",
            expected_version=1,
        )
        with self.assertRaises(StaleFenceCommitError) as ctx:
            self.store.commit_route_segment(
                idempotency_key="idemp:TR-03:P-1:stale",
                session_id="sess-stale",
                tractor_id="TR-03",
                plot_id="P-1",
                fence_version=1,
                directive_kind="SPRAY",
                chem_code="AZX-250",
                rate_ml_mu=30.0,
                area_mu=2.0,
                total_ml=60.0,
                payload={},
                char_start=0,
                char_end=40,
            )
        self.assertEqual(ctx.exception.session_version, 1)
        self.assertEqual(ctx.exception.active_version, 2)
        self.assertEqual(len(self.store.list_committed_routes("sess-stale")), 0)

    def test_quarantine_audit_and_session_rebind_persistence(self) -> None:
        v1 = self.store.get_active_fence()
        self.store.create_session("sess-q", "TR-04")
        q = self.store.record_quarantine(
            session_id="sess-q",
            tractor_id="TR-04",
            fence_version=1,
            fault_code="NOFLY_ZONE_BREACH",
            severity="BLOCK",
            detail="overlaps WZ-01",
            raw_excerpt="@SPRAY(...)",
            char_start=12,
            char_end=88,
            recovery_action="CONTINUE_NEXT_FRAME",
        )
        self.assertEqual(q.fault_code, "NOFLY_ZONE_BREACH")
        self.assertEqual(self.store.get_session("sess-q").frames_quarantined, 1)

        v2 = self.store.publish_fence_version(
            zones=v1.zones,
            chemicals=v1.chemicals,
            published_by="ops",
            reason="v2",
            expected_version=1,
        )
        self.store.mark_stale_sessions(v2.version)
        rebound = self.store.rebind_session("sess-q")
        self.assertEqual(rebound.bound_fence_version, 2)
        self.assertEqual(rebound.status, SessionStatus.ACTIVE)


if __name__ == "__main__":
    unittest.main()

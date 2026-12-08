"""Unit tests for tractor_stream_intake session isolation and bounded buffers."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from agri_prescribe_fsm.farmland_wal_store import FarmlandWalStore
from agri_prescribe_fsm.tractor_stream_intake import (
    BufferQuotaExceededError,
    IntakeConfig,
    SessionClosedError,
    SessionVersionStaleError,
    TractorStreamIntakeService,
)


class TestTractorStreamIntake(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_intake_")
        self.wal = FarmlandWalStore(Path(self._tmp.name) / "intake.sqlite3")
        self.intake = TractorStreamIntakeService(
            self.wal,
            config=IntakeConfig(
                max_session_buffer_bytes=256,
                max_global_buffer_bytes=384,
                compact_threshold_bytes=64,
            ),
        )

    def tearDown(self) -> None:
        self.wal.close()
        self._tmp.cleanup()

    def test_multi_tractor_sessions_isolated_with_bound_versions(self) -> None:
        s1 = self.intake.open_session("TR-A", session_id="s-a")
        s2 = self.intake.open_session("TR-B", session_id="s-b")
        self.assertEqual(s1.bound_fence_version, 1)
        self.assertEqual(s2.bound_fence_version, 1)

        self.intake.push_bytes("s-a", b"#PLOT A;")
        self.intake.push_bytes("s-b", b"#PLOT B;")
        self.assertEqual(self.intake.drain_bytes("s-a"), b"#PLOT A;")
        self.assertEqual(self.intake.drain_bytes("s-b"), b"#PLOT B;")
        self.assertEqual(self.intake.total_buffered_bytes(), 0)

    def test_session_buffer_quota_enforces_backpressure(self) -> None:
        self.intake.open_session("TR-CAP", session_id="s-cap")
        self.intake.push_bytes("s-cap", b"x" * 200)
        with self.assertRaises(BufferQuotaExceededError) as ctx:
            self.intake.push_bytes("s-cap", b"y" * 100)
        self.assertEqual(ctx.exception.scope, "session")
        self.assertEqual(ctx.exception.limit_bytes, 256)
        self.assertEqual(self.intake.snapshot_session("s-cap").buffered_bytes, 200)

        # Draining restores headroom cleanly
        drained = self.intake.drain_bytes("s-cap", 120)
        self.assertEqual(len(drained), 120)
        receipt = self.intake.push_bytes("s-cap", b"y" * 100)
        self.assertEqual(receipt.buffered_bytes, 180)

    def test_global_buffer_quota_protects_concurrent_sessions(self) -> None:
        self.intake.open_session("TR-1", session_id="g-1")
        self.intake.open_session("TR-2", session_id="g-2")
        self.intake.push_bytes("g-1", b"a" * 220)
        with self.assertRaises(BufferQuotaExceededError) as ctx:
            self.intake.push_bytes("g-2", b"b" * 200)
        self.assertEqual(ctx.exception.scope, "global")
        self.assertEqual(self.intake.total_buffered_bytes(), 220)

    def test_cursor_compaction_avoids_unbounded_growth(self) -> None:
        self.intake.open_session("TR-COMP", session_id="s-comp")
        total = b""
        for i in range(16):
            chunk = f"chunk-{i:02d}-abcdefghij".encode("ascii")
            self.intake.push_bytes("s-comp", chunk)
            out = self.intake.drain_bytes("s-comp", 10)
            total += out
        total += self.intake.drain_bytes("s-comp")
        snap = self.intake.snapshot_session("s-comp")
        self.assertEqual(snap.buffered_bytes, 0)
        self.assertEqual(len(total), snap.total_bytes_received)
        self.assertLessEqual(snap.peak_buffered_bytes, 256)

    def test_sync_stale_sessions_and_rebind_evicts_unread_bytes(self) -> None:
        self.intake.open_session("TR-VER", session_id="s-ver")
        self.intake.push_bytes("s-ver", b"@SPRAY(chem=\"AZX-250\"")
        v1 = self.wal.get_active_fence()
        v2 = self.wal.publish_fence_version(
            zones=v1.zones,
            chemicals=v1.chemicals,
            published_by="ops",
            reason="upgrade fence",
            expected_version=1,
        )
        stale_ids = self.intake.sync_stale_sessions(v2.version)
        self.assertEqual(stale_ids, ["s-ver"])

        with self.assertRaises(SessionVersionStaleError):
            self.intake.push_bytes("s-ver", b")", reject_if_stale=True)

        rebound = self.intake.rebind_session("s-ver")
        self.assertEqual(rebound.bound_fence_version, 2)
        self.assertFalse(rebound.is_stale)
        self.assertEqual(rebound.buffered_bytes, 0)
        self.assertEqual(self.intake.total_buffered_bytes(), 0)

    def test_closed_and_eof_session_rejects_trailing_bytes(self) -> None:
        self.intake.open_session("TR-END", session_id="s-end")
        self.intake.push_bytes("s-end", b"#NOTE text=\"ok\";", eof=True)
        with self.assertRaises(SessionClosedError):
            self.intake.push_bytes("s-end", b"extra")
        closed = self.intake.close_session("s-end")
        self.assertTrue(closed.closed)
        with self.assertRaises(SessionClosedError):
            self.intake.push_bytes("s-end", b"")


if __name__ == "__main__":
    unittest.main()

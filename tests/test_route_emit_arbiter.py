"""Unit tests for route_emit_arbiter early-emit vs buffered-validation arbitration."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from agri_prescribe_fsm.farmland_wal_store import FarmlandWalStore
from agri_prescribe_fsm.nofly_zone_guard import NoFlyZoneGuardService
from agri_prescribe_fsm.outofbounds_quarantine import OutOfBoundsQuarantineService
from agri_prescribe_fsm.route_emit_arbiter import (
    ArbiterConfig,
    EmitStage,
    RouteEmitArbiterService,
)
from agri_prescribe_fsm.spray_mission_fsm import (
    DirectiveKind,
    GeoPoint,
    MissionState,
    ParsedDirective,
)


def _plot_directive() -> ParsedDirective:
    return ParsedDirective(
        kind=DirectiveKind.PLOT,
        plot_id="P-A1",
        fields={"id": "P-A1", "name": "东湾稻田🌾", "area_mu": 24.0},
        char_start=0,
        char_end=45,
        state_before=MissionState.IDLE,
        state_after=MissionState.PLOT_BOUND,
        is_informational=True,
    )


def _spray_directive(
    *,
    in_water_zone: bool = False,
    idemp: str = "seg-01",
    char_start: int = 60,
) -> ParsedDirective:
    if in_water_zone:
        poly = (
            GeoPoint(116.3262, 39.9105),
            GeoPoint(116.3282, 39.9105),
            GeoPoint(116.3282, 39.9120),
            GeoPoint(116.3262, 39.9120),
        )
    else:
        poly = (
            GeoPoint(116.3205, 39.9105),
            GeoPoint(116.3225, 39.9105),
            GeoPoint(116.3225, 39.9120),
            GeoPoint(116.3205, 39.9120),
        )
    return ParsedDirective(
        kind=DirectiveKind.SPRAY,
        plot_id="P-A1",
        fields={"chem": "AZX-250", "rate_ml_mu": 32.0, "swath_m": 6.0, "idemp": idemp},
        polygon=poly,
        char_start=char_start,
        char_end=char_start + 90,
        state_before=MissionState.IN_FIELD,
        state_after=MissionState.SPRAYING,
        is_informational=False,
    )


class TestRouteEmitArbiter(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_arb_")
        self.wal = FarmlandWalStore(Path(self._tmp.name) / "arb.sqlite3")
        self.wal.create_session("s-arb", "TR-ARB")
        self.guard = NoFlyZoneGuardService()
        self.quar = OutOfBoundsQuarantineService(self.wal)
        self.arbiter = RouteEmitArbiterService(self.wal, self.guard, self.quar)

    def tearDown(self) -> None:
        self.wal.close()
        self._tmp.cleanup()

    def test_plot_and_note_early_emit_without_waiting_for_spray(self) -> None:
        dec_plot = self.arbiter.arbitrate_directive(
            session_id="s-arb",
            tractor_id="TR-ARB",
            bound_fence_version=1,
            directive=_plot_directive(),
        )
        note = ParsedDirective(
            kind=DirectiveKind.NOTE,
            plot_id="P-A1",
            fields={"channel": "weather", "text": "风速正常"},
            char_start=46,
            char_end=70,
            is_informational=True,
        )
        dec_note = self.arbiter.arbitrate_directive(
            session_id="s-arb",
            tractor_id="TR-ARB",
            bound_fence_version=1,
            directive=note,
        )
        self.assertIsNotNone(dec_plot)
        self.assertIsNotNone(dec_note)
        self.assertEqual(dec_plot.stage, EmitStage.EARLY_EMIT)
        self.assertEqual(dec_note.stage, EmitStage.EARLY_EMIT)
        self.assertEqual(self.arbiter.stats("s-arb").early_emitted, 2)

    def test_spray_buffered_validation_commits_safe_and_quarantines_breach(self) -> None:
        ok_dec = self.arbiter.arbitrate_directive(
            session_id="s-arb",
            tractor_id="TR-ARB",
            bound_fence_version=1,
            directive=_spray_directive(in_water_zone=False, idemp="safe-1"),
        )
        bad_dec = self.arbiter.arbitrate_directive(
            session_id="s-arb",
            tractor_id="TR-ARB",
            bound_fence_version=1,
            directive=_spray_directive(in_water_zone=True, idemp="bad-1", char_start=160),
        )
        self.assertEqual(ok_dec.stage, EmitStage.BUFFERED_COMMIT)
        self.assertTrue(ok_dec.approved)
        self.assertEqual(bad_dec.stage, EmitStage.QUARANTINED)
        self.assertFalse(bad_dec.approved)
        self.assertEqual(bad_dec.quarantine["fault_code"], "NOFLY_ZONE_BREACH")
        self.assertEqual(len(self.wal.list_committed_routes("s-arb")), 1)

    def test_idempotent_spray_replay_deduplicates_without_duplicate_row(self) -> None:
        d1 = self.arbiter.arbitrate_directive(
            session_id="s-arb",
            tractor_id="TR-ARB",
            bound_fence_version=1,
            directive=_spray_directive(in_water_zone=False, idemp="dup-seg"),
        )
        d2 = self.arbiter.arbitrate_directive(
            session_id="s-arb",
            tractor_id="TR-ARB",
            bound_fence_version=1,
            directive=_spray_directive(in_water_zone=False, idemp="dup-seg"),
        )
        self.assertEqual(d1.stage, EmitStage.BUFFERED_COMMIT)
        self.assertFalse(d1.deduplicated)
        self.assertEqual(d2.stage, EmitStage.IDEMPOTENT_REPLAY)
        self.assertTrue(d2.deduplicated)
        self.assertEqual(len(self.wal.list_committed_routes("s-arb")), 1)

    def test_fence_upgrade_invalidates_staged_actions_and_blocks_stale_commit(self) -> None:
        self.arbiter.stage_action("s-arb", _spray_directive(idemp="staged-1"))
        self.assertEqual(self.arbiter.pending_action_count("s-arb"), 1)

        v1 = self.wal.get_active_fence()
        v2 = self.wal.publish_fence_version(
            zones=v1.zones,
            chemicals=v1.chemicals,
            published_by="ops",
            reason="urgent update",
            expected_version=1,
        )
        invalidated = self.arbiter.invalidate_session_pending(
            session_id="s-arb",
            tractor_id="TR-ARB",
            old_fence_version=1,
            new_fence_version=v2.version,
            partial_frame=("@SPRAY partial", 200, 230),
        )
        self.assertEqual(len(invalidated), 2)
        self.assertEqual(self.arbiter.pending_action_count("s-arb"), 0)

        # Even a directly submitted v1 spray directive is now quarantined as stale
        stale_dec = self.arbiter.arbitrate_directive(
            session_id="s-arb",
            tractor_id="TR-ARB",
            bound_fence_version=1,
            directive=_spray_directive(idemp="late-v1", char_start=250),
        )
        self.assertEqual(stale_dec.stage, EmitStage.QUARANTINED)
        self.assertEqual(
            stale_dec.quarantine["fault_code"], "STALE_FENCE_VERSION_INVALIDATED"
        )
        self.assertEqual(len(self.wal.list_committed_routes("s-arb")), 0)

    def test_deferred_action_batch_flushes_atomically_on_eof(self) -> None:
        deferred = RouteEmitArbiterService(
            self.wal,
            self.guard,
            self.quar,
            config=ArbiterConfig(defer_action_batch_until_flush=True),
        )
        # Informational plot still early-emits immediately
        early = deferred.arbitrate_directive(
            session_id="s-arb",
            tractor_id="TR-ARB",
            bound_fence_version=1,
            directive=_plot_directive(),
        )
        self.assertIsNotNone(early)
        self.assertEqual(early.stage, EmitStage.EARLY_EMIT)

        # Action frame is buffered until flush
        staged = deferred.arbitrate_directive(
            session_id="s-arb",
            tractor_id="TR-ARB",
            bound_fence_version=1,
            directive=_spray_directive(idemp="batch-1"),
        )
        self.assertIsNone(staged)
        self.assertEqual(deferred.pending_action_count("s-arb"), 1)
        flushed = deferred.flush_staged_actions(
            session_id="s-arb", tractor_id="TR-ARB", bound_fence_version=1
        )
        self.assertEqual(len(flushed), 1)
        self.assertEqual(flushed[0][0].stage, EmitStage.BUFFERED_COMMIT)

    def test_arbiter_stats_track_all_commit_and_quarantine_stages(self) -> None:
        self.arbiter.arbitrate_directive(
            session_id="s-arb", tractor_id="TR-ARB", bound_fence_version=1, directive=_plot_directive()
        )
        self.arbiter.arbitrate_directive(
            session_id="s-arb", tractor_id="TR-ARB", bound_fence_version=1, directive=_spray_directive(idemp="st-1")
        )
        self.arbiter.arbitrate_directive(
            session_id="s-arb", tractor_id="TR-ARB", bound_fence_version=1, directive=_spray_directive(idemp="st-1")
        )
        self.arbiter.arbitrate_directive(
            session_id="s-arb",
            tractor_id="TR-ARB",
            bound_fence_version=1,
            directive=_spray_directive(in_water_zone=True, idemp="st-bad"),
        )
        stats = self.arbiter.stats("s-arb")
        self.assertEqual(stats.early_emitted, 1)
        self.assertEqual(stats.buffered_committed, 1)
        self.assertEqual(stats.idempotent_replays, 1)
        self.assertEqual(stats.quarantined, 1)

    def test_note_does_not_reset_high_risk_alarm_and_second_alarm_withholds(self) -> None:
        note = ParsedDirective(
            kind=DirectiveKind.NOTE,
            plot_id="P-A1",
            fields={"channel": "weather", "text": "备注不得清除高危告警"},
            char_start=10,
            char_end=40,
            is_informational=True,
        )
        first = self.arbiter.arbitrate_directive(
            session_id="s-arb",
            tractor_id="TR-ARB",
            bound_fence_version=1,
            directive=_spray_directive(in_water_zone=True, idemp="alarm-1", char_start=100),
        )
        self.assertEqual(first.quarantine["fault_code"], "NOFLY_ZONE_BREACH")
        # An informational note early-emits but must not touch the alarm streak.
        note_dec = self.arbiter.arbitrate_directive(
            session_id="s-arb", tractor_id="TR-ARB", bound_fence_version=1, directive=note
        )
        self.assertEqual(note_dec.stage, EmitStage.EARLY_EMIT)
        state = self.arbiter.session_safety_state("s-arb")
        self.assertEqual(state.high_risk_alarms_since_spray, 1)
        self.assertFalse(state.spray_withheld_armed)

        second = self.arbiter.arbitrate_directive(
            session_id="s-arb",
            tractor_id="TR-ARB",
            bound_fence_version=1,
            directive=_spray_directive(in_water_zone=True, idemp="alarm-2", char_start=200),
        )
        self.assertEqual(second.quarantine["fault_code"], "NOFLY_ZONE_BREACH")
        self.assertTrue(self.arbiter.session_safety_state("s-arb").spray_withheld_armed)

        # The next nominally safe spray is withheld before any geometry evaluation.
        held = self.arbiter.arbitrate_directive(
            session_id="s-arb",
            tractor_id="TR-ARB",
            bound_fence_version=1,
            directive=_spray_directive(in_water_zone=False, idemp="held-1", char_start=300),
        )
        self.assertEqual(held.stage, EmitStage.QUARANTINED)
        self.assertEqual(held.quarantine["fault_code"], "SPRAY_WITHHELD_PENDING_REVIEW")
        self.assertEqual(self.arbiter.stats("s-arb").withheld_sprays, 1)
        self.assertEqual(len(self.wal.list_committed_routes("s-arb")), 0)

    def test_halted_session_refuses_even_compliant_action_until_rebind(self) -> None:
        self.arbiter.mark_session_halted("s-arb")
        self.assertTrue(self.arbiter.is_session_halted("s-arb"))
        blocked = self.arbiter.arbitrate_directive(
            session_id="s-arb",
            tractor_id="TR-ARB",
            bound_fence_version=1,
            directive=_spray_directive(in_water_zone=False, idemp="post-halt", char_start=12),
        )
        self.assertFalse(blocked.approved)
        self.assertEqual(
            blocked.quarantine["fault_code"], "SESSION_HALT_THRESHOLD_REACHED"
        )
        self.assertEqual(self.arbiter.stats("s-arb").halt_blocks, 1)
        self.assertEqual(len(self.wal.list_committed_routes("s-arb")), 0)

        # Rebind clears the latch and the same compliant spray can now land.
        self.arbiter.reset_session_safety("s-arb")
        self.assertFalse(self.arbiter.is_session_halted("s-arb"))
        approved = self.arbiter.arbitrate_directive(
            session_id="s-arb",
            tractor_id="TR-ARB",
            bound_fence_version=1,
            directive=_spray_directive(in_water_zone=False, idemp="post-rebind", char_start=14),
        )
        self.assertEqual(approved.stage, EmitStage.BUFFERED_COMMIT)
        self.assertEqual(len(self.wal.list_committed_routes("s-arb")), 1)

    def test_single_high_risk_alarm_allows_next_safe_spray_to_commit(self) -> None:
        bad = self.arbiter.arbitrate_directive(
            session_id="s-arb",
            tractor_id="TR-ARB",
            bound_fence_version=1,
            directive=_spray_directive(in_water_zone=True, idemp="one-alarm", char_start=50),
        )
        self.assertFalse(bad.approved)
        self.assertFalse(self.arbiter.session_safety_state("s-arb").spray_withheld_armed)
        good = self.arbiter.arbitrate_directive(
            session_id="s-arb",
            tractor_id="TR-ARB",
            bound_fence_version=1,
            directive=_spray_directive(in_water_zone=False, idemp="resume", char_start=150),
        )
        self.assertEqual(good.stage, EmitStage.BUFFERED_COMMIT)
        # A landed spray clears the alarm streak entirely.
        self.assertEqual(
            self.arbiter.session_safety_state("s-arb").high_risk_alarms_since_spray, 0
        )


if __name__ == "__main__":
    unittest.main()

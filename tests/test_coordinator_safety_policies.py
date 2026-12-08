"""End-to-end safety-policy tests for the streaming prescription coordinator.

Covers the six operational guarantees:

1. A spray blocked by the safety arbiter must not reset the no-spray-progress
   u-turn streak, so the next @UTURN can never be approved on its strength.
2. Informational #NOTE / #PLOT frames never clear the tractor's high-risk alarms.
3. After the halt threshold is crossed, even later compliant sprays are refused.
4. Two high-risk spray alarms with only compliant u-turns between them cause the
   next spray command to be withheld pending review.
5. An isolated bad frame still resumes spraying as fast as possible.
6. Byte-by-byte / random-chunk / whole-packet feeds produce identical verdicts
   with no extra buffering.
"""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from agri_prescribe_fsm.coordinator import (
    PrescriptionPipelineCoordinator,
    verify_chunk_split_equivalence,
)
from agri_prescribe_fsm.outofbounds_quarantine import (
    QuarantineConfig,
    RecoveryAction,
)
from agri_prescribe_fsm.route_emit_arbiter import ArbiterConfig
from agri_prescribe_fsm.spray_mission_fsm import (
    FsmConfig,
    SprayMissionStateMachine,
)

SAFE_POLY = (
    "[poly:(116.3205,39.9105),(116.3225,39.9105),"
    "(116.3225,39.9120),(116.3205,39.9120)]"
)
BREACH_POLY = (
    "[poly:(116.3262,39.9105),(116.3282,39.9105),"
    "(116.3282,39.9120),(116.3262,39.9120)]"
)
HEADER = (
    '#PLOT id="P-SAFE" name="安全策略验证田" area_mu=30.0;\n'
    '@ENTER gate=(116.3205, 39.9102) heading=90.0;\n'
)


def _spray(idemp: str, *, breach: bool = False, chem: str = "AZX-250", rate: float = 30.0) -> str:
    poly = BREACH_POLY if breach else SAFE_POLY
    return f'@SPRAY(chem="{chem}", rate_ml_mu={rate}, idemp="{idemp}") {poly};\n'


def _uturn(idx: int) -> str:
    return f"@UTURN pivot=(116.3230, 39.9115) radius_m=4.0 next_heading=270.0;\n"


def _note(text: str) -> str:
    return f'#NOTE channel="ops" text="{text}";\n'


def _feed_all(coord: PrescriptionPipelineCoordinator, session_id: str, payload: bytes, step: int = 5) -> dict:
    early, committed, quarantined = [], [], []
    for off in range(0, len(payload), step):
        res = coord.feed_chunk(
            session_id, payload[off : off + step], eof=off + step >= len(payload)
        )
        early.extend(res.early_emitted)
        committed.extend(res.committed_actions)
        quarantined.extend(res.quarantined)
    return {
        "early": early,
        "committed": committed,
        "quarantined": quarantined,
    }


class TestCoordinatorSafetyPolicies(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_safety_")
        self.data_dir = Path(self._tmp.name) / "case"

    def tearDown(self) -> None:
        if hasattr(self, "_coord"):
            self._coord.close()
        self._tmp.cleanup()

    def _build_coordinator(self, **kwargs) -> PrescriptionPipelineCoordinator:
        self._coord = PrescriptionPipelineCoordinator(self.data_dir, **kwargs)
        return self._coord

    def test_fsm_restore_uturn_streak_hook_reapplies_blocked_spray_progress(self) -> None:
        fsm = SprayMissionStateMachine(FsmConfig(max_consecutive_uturns=3))
        self.assertEqual(fsm.consecutive_uturns, 0)
        fsm.restore_uturn_streak(3)
        self.assertEqual(fsm.consecutive_uturns, 3)
        # Negative values are clamped to a valid non-negative streak.
        fsm.restore_uturn_streak(-9)
        self.assertEqual(fsm.consecutive_uturns, 0)

    def test_blocked_spray_does_not_allow_fourth_uturn_to_be_approved(self) -> None:
        # Three u-turns consume the whole allowance (limit = 3). The next spray is
        # syntactically valid but breaches the no-fly zone, so it must not reset the
        # streak; the following u-turn then has to be rejected.
        coord = self._build_coordinator()
        snap = coord.open_session(tractor_id="TR-U1")
        payload = (
            HEADER
            + _uturn(1) + _uturn(2) + _uturn(3)
            + _spray(idemp="breach-after-uturns", breach=True)
            + _uturn(4)
            + _spray(idemp="safe-resume")
        ).encode("utf-8")
        out = _feed_all(coord, snap.session_id, payload)

        codes = [q["fault_code"] for q in out["quarantined"]]
        self.assertIn("NOFLY_ZONE_BREACH", codes)
        self.assertIn("REPEATED_UTURN_CYCLE", codes)
        # The blocked spray is not a committed route, and the safe spray after it
        # still resumes work normally.
        committed_kinds = [d.directive_kind for d in out["committed"]]
        self.assertEqual(committed_kinds.count("UTURN"), 3)
        self.assertEqual(committed_kinds.count("SPRAY"), 1)
        self.assertEqual(committed_kinds[-1], "SPRAY")

    def test_note_frames_do_not_clear_high_risk_alarm_streak(self) -> None:
        coord = self._build_coordinator()
        snap = coord.open_session(tractor_id="TR-N1")
        payload = (
            HEADER
            + _spray("ok-before-alarm")
            + _spray("breach-1", breach=True)
            + _note("天气备注，不应当作清洁帧")
            + _note("第二条备注同样不能清除高危告警")
            + _spray(idemp="breach-2", breach=True)
            + _spray(idemp="would-be-safe")
        ).encode("utf-8")
        out = _feed_all(coord, snap.session_id, payload)
        codes = [q["fault_code"] for q in out["quarantined"]]
        self.assertEqual(codes.count("NOFLY_ZONE_BREACH"), 2)
        # The notes failed to clear the alarm streak, so the second recurrence arms
        # withholding and the subsequent nominally-safe spray is held.
        self.assertIn("SPRAY_WITHHELD_PENDING_REVIEW", codes)
        safety = coord.session_state(snap.session_id)["safety_state"]
        self.assertEqual(safety["high_risk_alarms_since_spray"], 2)
        self.assertTrue(safety["spray_withheld_armed"])
        # Only the first safe spray reached the route journal.
        self.assertEqual(
            sum(1 for d in out["committed"] if d.directive_kind == "SPRAY"), 1
        )

    def test_halt_threshold_blocks_all_later_compliant_sprays_from_disk(self) -> None:
        # A low consecutive-fault threshold forces HALT_SESSION quickly.
        coord = self._build_coordinator(
            quarantine_config=QuarantineConfig(max_consecutive_faults=3)
        )
        snap = coord.open_session(tractor_id="TR-H1")
        # Three malformed polygons in a row cross the halt threshold.
        bad_poly = (
            "@SPRAY(chem=\"AZX-250\", rate_ml_mu=30.0, idemp=\"bad-{i}\") "
            "[poly:(116.321,39.910),(116.322,39.910),(116.323,39.910)];\n"
        )
        payload = (
            HEADER
            + "".join(bad_poly.format(i=i) for i in range(3))
            + _spray(idemp="fully-compliant-after-halt")
        ).encode("utf-8")
        out = _feed_all(coord, snap.session_id, payload)
        actions = [q["recovery_action"] for q in out["quarantined"]]
        self.assertIn(RecoveryAction.HALT_SESSION.value, actions)
        self.assertTrue(coord.arbiter.is_session_halted(snap.session_id))

        # The later fully compliant spray must be refused and never land in WAL.
        last = out["quarantined"][-1]
        self.assertEqual(last["fault_code"], "SESSION_HALT_THRESHOLD_REACHED")
        routes = coord.list_committed_routes(snap.session_id)
        self.assertFalse(
            any(r.idempotency_key.endswith("fully-compliant-after-halt") for r in routes)
        )
        self.assertFalse(
            any(r.directive_kind == "SPRAY" for r in routes)
        )

        # Rebinding explicitly clears the halt latch and spraying can land again.
        coord.rebind_session(snap.session_id)
        self.assertFalse(coord.arbiter.is_session_halted(snap.session_id))
        resume_payload = (
            '#PLOT id="P-SAFE-2" name="重绑后新田块" area_mu=12.0;\n'
            '@ENTER gate=(116.3205, 39.9102);\n'
            + _spray(idemp="after-rebind")
        ).encode("utf-8")
        res = coord.feed_chunk(snap.session_id, resume_payload, eof=True)
        self.assertEqual(
            [d.directive_kind for d in res.committed_actions].count("SPRAY"), 1
        )

    def test_two_high_risk_alarms_with_only_uturn_between_withhold_next_spray(self) -> None:
        coord = self._build_coordinator()
        snap = coord.open_session(tractor_id="TR-W1")
        payload = (
            HEADER
            + _spray("clean-progress")
            + _spray(idemp="first-alarm", breach=True)
            + _uturn(1)
            + _spray(idemp="second-alarm", chem="PRQ-999", rate=10.0)
            + _spray(idemp="held-spray")
        ).encode("utf-8")
        out = _feed_all(coord, snap.session_id, payload)
        codes = [q["fault_code"] for q in out["quarantined"]]
        self.assertIn("NOFLY_ZONE_BREACH", codes)
        self.assertIn("ILLEGAL_CHEMICAL_CODE", codes)
        held = [q for q in out["quarantined"] if q["fault_code"] == "SPRAY_WITHHELD_PENDING_REVIEW"]
        self.assertEqual(len(held), 1)
        # The compliant u-turn between the alarms was still accepted.
        self.assertIn(
            "UTURN", [d.directive_kind for d in out["committed"]]
        )
        # The held spray never reached disk.
        routes = coord.list_committed_routes(snap.session_id)
        self.assertFalse(
            any("held-spray" in r.idempotency_key for r in routes)
        )

    def test_isolated_bad_frame_resumes_spraying_on_next_semicolon(self) -> None:
        coord = self._build_coordinator()
        snap = coord.open_session(tractor_id="TR-R1")
        payload = (
            HEADER
            + _spray("good-before")
            + _spray(idemp="bad-frame", breach=True)
            + _spray(idemp="good-after-1")
            + _spray(idemp="good-after-2")
        ).encode("utf-8")
        out = _feed_all(coord, snap.session_id, payload)
        codes = [q["fault_code"] for q in out["quarantined"]]
        self.assertEqual(codes, ["NOFLY_ZONE_BREACH"])
        # A single high-risk alarm does not arm withholding, and the stream resumes.
        committed_sprays = [d for d in out["committed"] if d.directive_kind == "SPRAY"]
        self.assertEqual(len(committed_sprays), 3)
        self.assertEqual(
            coord.session_state(snap.session_id)["safety_state"]["high_risk_alarms_since_spray"],
            0,
        )

    def test_deferred_flush_still_rolls_back_uturn_streak_on_blocked_spray(self) -> None:
        coord = self._build_coordinator(
            arbiter_config=ArbiterConfig(defer_action_batch_until_flush=True)
        )
        snap = coord.open_session(tractor_id="TR-D1")
        payload = (
            HEADER
            + _uturn(1) + _uturn(2) + _uturn(3)
            + _spray(idemp="deferred-breach", breach=True)
            + _uturn(4)
        ).encode("utf-8")
        out = _feed_all(coord, snap.session_id, payload)
        codes = [q["fault_code"] for q in out["quarantined"]]
        self.assertIn("NOFLY_ZONE_BREACH", codes)
        # In deferred-batch mode all arbiter verdicts land at the EOF flush, so the
        # parse-time FSM could not know the spray would be blocked. The rollback hook
        # still restores the no-progress streak after flush, gating every later frame.
        fsm = coord._pipelines[snap.session_id].fsm  # noqa: SLF001
        self.assertEqual(fsm.consecutive_uturns, 3)
        self.assertFalse(
            any(d.directive_kind == "SPRAY" for d in out["committed"])
        )

    def test_identical_verdict_across_byte_random_and_whole_packet_feeds(self) -> None:
        payload = (
            b"\xef\xbb\xbf"
            + (
                '#PLOT id="P-EQ2" name="分块等价稻田🌾-é" area_mu=22.0;\n'
                '#NOTE channel="wind" text="阵风 2.0m/s";\n'
                '@ENTER gate=(116.3205, 39.9102);\n'
                + _spray("eq-safe")
                + _spray(idemp="eq-breach", breach=True)
                + _uturn(1)
                + _spray(idemp="eq-breach-2", breach=True)
                + _spray(idemp="eq-held")
                + '@RETURN dock=(116.3200, 39.9100) tank_flush=true;\n'
            ).encode("utf-8")
        )
        report = verify_chunk_split_equivalence(payload, seed=7)
        self.assertTrue(report["equivalent"], msg=str(report["diffs"]))
        # Two breach alarms plus the withheld spray are all isolated identically.
        self.assertEqual(report["quarantined_count"], 3)


if __name__ == "__main__":
    unittest.main()

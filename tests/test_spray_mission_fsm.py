"""Unit tests for spray_mission_fsm state transitions and fault recovery."""

from __future__ import annotations

import unittest

from agri_prescribe_fsm.geo_directive_lexer import IncrementalGeoDirectiveLexer
from agri_prescribe_fsm.spray_mission_fsm import (
    DirectiveKind,
    FsmConfig,
    MissionFaultCode,
    MissionState,
    SprayMissionStateMachine,
)


def _run_fsm(
    text: str, config: FsmConfig | None = None, step_chars: int = 5
) -> tuple[list, list, SprayMissionStateMachine]:
    lexer = IncrementalGeoDirectiveLexer()
    fsm = SprayMissionStateMachine(config=config)
    directives = []
    faults = []
    pos = 0
    while pos < len(text):
        nxt = min(len(text), pos + step_chars)
        batch = lexer.feed_text(text[pos:nxt], eof=nxt >= len(text))
        res = fsm.feed_lex_batch(batch)
        directives.extend(res.directives)
        faults.extend(res.faults)
        pos = nxt
    return directives, faults, fsm


class TestSprayMissionFsm(unittest.TestCase):
    def test_nominal_mission_lifecycle_and_multi_plot_transition(self) -> None:
        src = (
            '#PLOT id="P-01" name="东湾1号" area_mu=12.0;\n'
            '@ENTER gate=(116.3205, 39.9102) heading=90.0;\n'
            '@SPRAY(chem="AZX-250", rate_ml_mu=34.0) '
            '[poly:(116.321,39.9105),(116.323,39.9105),(116.323,39.912),(116.321,39.912)];\n'
            '@UTURN pivot=(116.323, 39.912) radius_m=4.0;\n'
            '@SPRAY(chem="AZX-250", rate_ml_mu=32.0) '
            '[poly:(116.321,39.912),(116.323,39.912),(116.323,39.913),(116.321,39.913)];\n'
            '@RETURN dock=(116.320, 39.910) tank_flush=true;\n'
            '#PLOT id="P-02" name="东湾2号" area_mu=8.0;\n'
        )
        directives, faults, fsm = _run_fsm(src, step_chars=3)
        self.assertEqual(faults, [])
        self.assertEqual(
            [d.kind for d in directives],
            [
                DirectiveKind.PLOT,
                DirectiveKind.ENTER,
                DirectiveKind.SPRAY,
                DirectiveKind.UTURN,
                DirectiveKind.SPRAY,
                DirectiveKind.RETURN,
                DirectiveKind.PLOT,
            ],
        )
        self.assertEqual(fsm.state, MissionState.PLOT_BOUND)
        self.assertEqual(fsm.current_plot_id, "P-02")

    def test_illegal_transition_blocked_without_corrupting_state(self) -> None:
        # Attempt @SPRAY before @ENTER, and again after @RETURN
        src = (
            '#PLOT id="P-10" name="试验田";\n'
            '@SPRAY(chem="AZX-250", rate_ml_mu=30.0) '
            '[poly:(116.321,39.9105),(116.323,39.9105),(116.322,39.912)];\n'
            '@ENTER gate=(116.3205, 39.9102);\n'
            '@RETURN dock=(116.320, 39.910);\n'
            '@SPRAY(chem="AZX-250", rate_ml_mu=30.0) '
            '[poly:(116.321,39.9105),(116.323,39.9105),(116.322,39.912)];\n'
        )
        directives, faults, fsm = _run_fsm(src, step_chars=4)
        self.assertEqual(
            [d.kind for d in directives],
            [DirectiveKind.PLOT, DirectiveKind.ENTER, DirectiveKind.RETURN],
        )
        self.assertEqual(len(faults), 2)
        self.assertTrue(
            all(f.code == MissionFaultCode.ILLEGAL_STATE_TRANSITION for f in faults)
        )
        self.assertEqual(fsm.state, MissionState.RETURNED)

    def test_repeated_uturn_loop_blocked_and_recovered_on_spray(self) -> None:
        src = (
            '#PLOT id="P-11" name="掉头测试田";\n'
            '@ENTER gate=(116.3205, 39.9102);\n'
            '@UTURN pivot=(116.321, 39.911);\n'
            '@UTURN pivot=(116.321, 39.911);\n'
            '@UTURN pivot=(116.321, 39.911);\n'
            '@SPRAY(chem="AZX-250", rate_ml_mu=28.0) '
            '[poly:(116.321,39.9105),(116.323,39.9105),(116.322,39.912)];\n'
            '@UTURN pivot=(116.323, 39.912);\n'
        )
        directives, faults, _ = _run_fsm(
            src, config=FsmConfig(max_consecutive_uturns=2), step_chars=7
        )
        self.assertEqual(len(faults), 1)
        self.assertEqual(faults[0].code, MissionFaultCode.REPEATED_UTURN_CYCLE)
        # After @SPRAY resets the uturn counter, the trailing @UTURN is accepted
        self.assertEqual(directives[-1].kind, DirectiveKind.UTURN)

    def test_truncated_directive_and_coordinates_detected_at_eof(self) -> None:
        src = (
            '#PLOT id="P-12" name="尾包截断田";\n'
            '@ENTER gate=(116.3205, 39.9102);\n'
            '@SPRAY(chem="AZX-250", rate_ml_mu=30.0) [poly:(116.321, 39.9105),(116.322,'
        )
        directives, faults, _ = _run_fsm(src, step_chars=2)
        self.assertEqual(len(directives), 2)
        self.assertTrue(
            any(
                f.code
                in (MissionFaultCode.TRUNCATED_DIRECTIVE_EOF, MissionFaultCode.LEXICAL_FAULT)
                for f in faults
            )
        )

    def test_degenerate_and_out_of_range_polygon_resyncs_next_frame(self) -> None:
        src = (
            '#PLOT id="P-13" name="坐标校验田";\n'
            '@ENTER gate=(116.3205, 39.9102);\n'
            '@SPRAY(chem="AZX-250", rate_ml_mu=25.0) '
            '[poly:(116.321,39.910),(116.322,39.910),(116.323,39.910)];\n'
            '@SPRAY(chem="AZX-250", rate_ml_mu=25.0) '
            '[poly:(210.0,39.910),(116.322,39.910),(116.322,39.912)];\n'
            '@SPRAY(chem="AZX-250", rate_ml_mu=25.0) '
            '[poly:(116.321,39.9105),(116.323,39.9105),(116.322,39.912)];\n'
        )
        directives, faults, fsm = _run_fsm(src, step_chars=9)
        self.assertEqual(len(faults), 2)
        self.assertTrue(
            all(f.code == MissionFaultCode.INVALID_POLYGON_COORDS for f in faults)
        )
        self.assertEqual(directives[-1].kind, DirectiveKind.SPRAY)
        self.assertEqual(fsm.state, MissionState.SPRAYING)

    def test_abort_partial_frame_clears_uncommitted_tokens(self) -> None:
        lexer = IncrementalGeoDirectiveLexer()
        fsm = SprayMissionStateMachine()
        fsm.feed_lex_batch(lexer.feed_text('#PLOT id="P-14" name="半截田";\n@ENTER gate=(116.32,39.91);\n'))
        fsm.feed_lex_batch(lexer.feed_text('@SPRAY(chem="AZX-250", rate_ml_mu=30.0)'))
        self.assertTrue(fsm.has_partial_frame())
        aborted = fsm.abort_partial_frame()
        self.assertIsNotNone(aborted)
        self.assertFalse(fsm.has_partial_frame())
        self.assertIn("@SPRAY", aborted[0])

    def test_spray_carries_pre_spray_uturn_snapshot_for_rollback(self) -> None:
        src = (
            '#PLOT id="P-15" name="回滚计数田";\n'
            '@ENTER gate=(116.3205, 39.9102);\n'
            '@UTURN pivot=(116.321, 39.911);\n'
            '@UTURN pivot=(116.321, 39.911);\n'
            '@SPRAY(chem="AZX-250", rate_ml_mu=28.0) '
            '[poly:(116.321,39.9105),(116.323,39.9105),(116.322,39.912)];\n'
        )
        directives, faults, fsm = _run_fsm(src, step_chars=6)
        self.assertEqual(faults, [])
        spray = next(d for d in directives if d.kind == DirectiveKind.SPRAY)
        # The snapshot freezes the no-progress streak at the moment before the spray.
        self.assertEqual(spray.pre_spray_uturns, 2)
        # FSM provisionally clears the streak on a syntactically valid spray...
        self.assertEqual(fsm.consecutive_uturns, 0)
        # ...and the arbiter can re-apply it when the spray is rejected downstream.
        fsm.restore_uturn_streak(spray.pre_spray_uturns)
        self.assertEqual(fsm.consecutive_uturns, 2)


if __name__ == "__main__":
    unittest.main()

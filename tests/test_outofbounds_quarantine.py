"""Unit tests for outofbounds_quarantine fault classification and recovery control."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from agri_prescribe_fsm.farmland_wal_store import FarmlandWalStore
from agri_prescribe_fsm.nofly_zone_guard import GuardVerdict, ViolationCode
from agri_prescribe_fsm.outofbounds_quarantine import (
    OutOfBoundsQuarantineService,
    QuarantineConfig,
    QuarantineSeverity,
    RecoveryAction,
)
from agri_prescribe_fsm.spray_mission_fsm import (
    DirectiveKind,
    GeoPoint,
    MissionFault,
    MissionFaultCode,
    MissionState,
    ParsedDirective,
)


class TestOutOfBoundsQuarantine(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test_quar_")
        self.wal = FarmlandWalStore(Path(self._tmp.name) / "quar.sqlite3")
        self.wal.create_session("s-q1", "TR-Q1")
        self.svc = OutOfBoundsQuarantineService(
            self.wal, config=QuarantineConfig(max_consecutive_faults=3)
        )

    def tearDown(self) -> None:
        self.wal.close()
        self._tmp.cleanup()

    def _sample_spray(self) -> ParsedDirective:
        return ParsedDirective(
            kind=DirectiveKind.SPRAY,
            plot_id="P-Q1",
            fields={"chem": "AZX-250", "rate_ml_mu": 80.0},
            polygon=(
                GeoPoint(116.326, 39.911),
                GeoPoint(116.328, 39.911),
                GeoPoint(116.327, 39.912),
            ),
            char_start=20,
            char_end=110,
        )

    def test_quarantine_guard_verdict_prioritizes_water_breach(self) -> None:
        verdict = GuardVerdict(
            approved=False,
            fence_version=1,
            active_fence_version=1,
            chem_code="AZX-250",
            rate_ml_mu=80.0,
            computed_area_mu=3.5,
            computed_total_ml=280.0,
            violations=(
                ViolationCode.DOSAGE_REDLINE_EXCEEDED,
                ViolationCode.NOFLY_ZONE_BREACH,
            ),
            breaches=(),
            summary="water zone and dosage violation",
        )
        decision = self.svc.quarantine_guard_verdict(
            session_id="s-q1",
            tractor_id="TR-Q1",
            directive=self._sample_spray(),
            verdict=verdict,
        )
        self.assertEqual(decision.fault_code, "NOFLY_ZONE_BREACH")
        self.assertEqual(decision.severity, QuarantineSeverity.BLOCK)
        self.assertEqual(decision.recovery_action, RecoveryAction.CONTINUE_NEXT_FRAME)

    def test_quarantine_mission_fault_assigns_resync_action(self) -> None:
        fault = MissionFault(
            code=MissionFaultCode.TRUNCATED_DIRECTIVE_EOF,
            message="missing semicolon before EOF",
            state=MissionState.IN_FIELD,
            char_start=50,
            char_end=75,
            line=3,
            col=1,
            raw_excerpt="@SPRAY(chem=\"AZX-250\"",
        )
        decision = self.svc.quarantine_mission_fault(
            session_id="s-q1",
            tractor_id="TR-Q1",
            fence_version=1,
            fault=fault,
        )
        self.assertEqual(decision.fault_code, "TRUNCATED_DIRECTIVE_EOF")
        self.assertEqual(decision.recovery_action, RecoveryAction.RESYNC_SEMICOLON)

    def test_quarantine_stale_partial_records_rebind_action(self) -> None:
        decision = self.svc.quarantine_stale_partial(
            session_id="s-q1",
            tractor_id="TR-Q1",
            old_fence_version=1,
            new_fence_version=2,
            raw_excerpt="@SPRAY half route",
            char_start=100,
            char_end=140,
        )
        self.assertEqual(decision.fault_code, "STALE_FENCE_VERSION_INVALIDATED")
        self.assertEqual(decision.severity, QuarantineSeverity.CRITICAL)
        self.assertEqual(
            decision.recovery_action, RecoveryAction.DROP_PARTIAL_REBIND_VERSION
        )

    def test_consecutive_fault_threshold_escalates_to_halt(self) -> None:
        fault = MissionFault(
            code=MissionFaultCode.INVALID_POLYGON_COORDS,
            message="bad polygon",
            state=MissionState.IN_FIELD,
            char_start=0,
            char_end=20,
            line=1,
            col=1,
            raw_excerpt="[poly:]",
        )
        d1 = self.svc.quarantine_mission_fault(
            session_id="s-q1", tractor_id="TR-Q1", fence_version=1, fault=fault
        )
        d2 = self.svc.quarantine_mission_fault(
            session_id="s-q1", tractor_id="TR-Q1", fence_version=1, fault=fault
        )
        d3 = self.svc.quarantine_mission_fault(
            session_id="s-q1", tractor_id="TR-Q1", fence_version=1, fault=fault
        )
        self.assertEqual(d1.recovery_action, RecoveryAction.RESYNC_SEMICOLON)
        self.assertEqual(d2.recovery_action, RecoveryAction.RESYNC_SEMICOLON)
        self.assertEqual(d3.recovery_action, RecoveryAction.HALT_SESSION)
        self.assertEqual(d3.severity, QuarantineSeverity.CRITICAL)

    def test_clean_frame_resets_consecutive_fault_streak(self) -> None:
        fault = MissionFault(
            code=MissionFaultCode.ILLEGAL_STATE_TRANSITION,
            message="bad transition",
            state=MissionState.IDLE,
            char_start=0,
            char_end=10,
            line=1,
            col=1,
        )
        self.svc.quarantine_mission_fault(
            session_id="s-q1", tractor_id="TR-Q1", fence_version=1, fault=fault
        )
        self.svc.quarantine_mission_fault(
            session_id="s-q1", tractor_id="TR-Q1", fence_version=1, fault=fault
        )
        self.assertEqual(self.svc.consecutive_fault_count("s-q1"), 2)
        self.svc.record_clean_frame("s-q1")
        self.assertEqual(self.svc.consecutive_fault_count("s-q1"), 0)

    def test_quarantine_summary_groups_fault_codes_and_severities(self) -> None:
        self.svc.quarantine_encoding_anomaly(
            session_id="s-q1",
            tractor_id="TR-Q1",
            fence_version=1,
            issue_kind="INVALID_UTF8_BYTE",
            byte_offset=4,
            char_offset=4,
            raw_hex="80",
        )
        self.svc.quarantine_stale_partial(
            session_id="s-q1",
            tractor_id="TR-Q1",
            old_fence_version=1,
            new_fence_version=2,
            raw_excerpt="stale",
            char_start=5,
            char_end=15,
        )
        summary = self.svc.summarize("s-q1")
        self.assertEqual(summary.total_quarantined, 2)
        self.assertEqual(summary.by_fault_code["ENCODING_RECOVERY_WARNING"], 1)
        self.assertEqual(summary.by_fault_code["STALE_FENCE_VERSION_INVALIDATED"], 1)
        self.assertEqual(len(self.svc.list_records("s-q1")), 2)


if __name__ == "__main__":
    unittest.main()

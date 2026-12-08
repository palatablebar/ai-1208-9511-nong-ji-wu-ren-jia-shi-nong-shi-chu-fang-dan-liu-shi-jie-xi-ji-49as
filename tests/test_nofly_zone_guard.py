"""Unit tests for nofly_zone_guard geometry, buffer distance, and dosage redlines."""

from __future__ import annotations

import unittest

from agri_prescribe_fsm.farmland_wal_store import (
    FenceMapSnapshot,
    default_fence_seed,
)
from agri_prescribe_fsm.nofly_zone_guard import (
    BreachRelation,
    GuardConfig,
    NoFlyZoneGuardService,
    ViolationCode,
    compute_polygon_area_mu,
    point_in_or_on_polygon,
    segments_intersect,
)
from agri_prescribe_fsm.spray_mission_fsm import (
    DirectiveKind,
    GeoPoint,
    MissionState,
    ParsedDirective,
)


def _make_fence(version: int = 1) -> FenceMapSnapshot:
    zones, chems = default_fence_seed()
    return FenceMapSnapshot(
        version=version,
        version_hash="abc123",
        published_by="test",
        reason="seed",
        zones=zones,
        chemicals=chems,
        is_active=True,
        created_at="2026-12-08T00:00:00Z",
    )


def _make_spray(
    coords: list[tuple[float, float]],
    *,
    chem: str = "AZX-250",
    rate: float = 35.0,
) -> ParsedDirective:
    return ParsedDirective(
        kind=DirectiveKind.SPRAY,
        plot_id="P-G1",
        fields={"chem": chem, "rate_ml_mu": rate, "swath_m": 6.0},
        polygon=tuple(GeoPoint(lon, lat) for lon, lat in coords),
        char_start=0,
        char_end=80,
        state_before=MissionState.IN_FIELD,
        state_after=MissionState.SPRAYING,
        is_informational=False,
    )


class TestNoFlyZoneGuard(unittest.TestCase):
    def setUp(self) -> None:
        self.guard = NoFlyZoneGuardService(GuardConfig(default_buffer_m=15.0))
        self.fence = _make_fence(version=1)

    def test_safe_spray_polygon_approved_with_accurate_mu_area(self) -> None:
        # Safe rectangle well west of WZ-01 (lon 116.3260) and south of AQ-02 (lat 39.9145)
        spray = _make_spray(
            [
                (116.3205, 39.9105),
                (116.3230, 39.9105),
                (116.3230, 39.9125),
                (116.3205, 39.9125),
            ],
            chem="AZX-250",
            rate=36.0,
        )
        verdict = self.guard.evaluate_spray(spray, self.fence, active_fence_version=1)
        self.assertTrue(verdict.approved)
        self.assertEqual(verdict.violations, ())
        area_mu = compute_polygon_area_mu(spray.polygon)
        self.assertGreater(area_mu, 50.0)
        self.assertAlmostEqual(verdict.computed_total_ml, area_mu * 36.0, places=2)

    def test_water_source_overlap_and_boundary_touch_blocked(self) -> None:
        # Overlaps WZ-01 [116.3260..116.3295, 39.9100..39.9130]
        overlap = _make_spray(
            [
                (116.3250, 39.9105),
                (116.3270, 39.9105),
                (116.3270, 39.9120),
                (116.3250, 39.9120),
            ]
        )
        v_over = self.guard.evaluate_spray(overlap, self.fence, active_fence_version=1)
        self.assertFalse(v_over.approved)
        self.assertIn(ViolationCode.NOFLY_ZONE_BREACH, v_over.violations)
        self.assertEqual(v_over.breaches[0].zone_id, "WZ-01")
        self.assertEqual(v_over.breaches[0].relation, BreachRelation.OVERLAP)

        # Fully contained inside WZ-01
        contained = _make_spray(
            [
                (116.3265, 39.9105),
                (116.3285, 39.9105),
                (116.3285, 39.9125),
                (116.3265, 39.9125),
            ]
        )
        v_in = self.guard.evaluate_spray(contained, self.fence, active_fence_version=1)
        self.assertFalse(v_in.approved)
        self.assertEqual(v_in.breaches[0].relation, BreachRelation.CONTAINED)
        self.assertTrue(point_in_or_on_polygon((0.0, 0.0), [(0.0, 0.0), (10.0, 0.0), (5.0, 10.0)]))
        self.assertTrue(segments_intersect((0.0, 0.0), (10.0, 10.0), (0.0, 10.0), (10.0, 0.0)))

    def test_buffer_proximity_breach_detected_in_meters(self) -> None:
        # Just 8 meters west of WZ-01 (0.0001 deg lon at lat 39.9 is ~8.5 meters; required buffer >= 20m)
        near = _make_spray(
            [
                (116.3248, 39.9105),
                (116.3259, 39.9105),
                (116.3259, 39.9120),
                (116.3248, 39.9120),
            ]
        )
        verdict = self.guard.evaluate_spray(near, self.fence, active_fence_version=1)
        self.assertFalse(verdict.approved)
        self.assertIn(ViolationCode.NOFLY_BUFFER_BREACH, verdict.violations)
        self.assertEqual(verdict.breaches[0].relation, BreachRelation.BUFFER_PROXIMITY)
        self.assertLess(verdict.breaches[0].min_distance_m, 20.0)

    def test_dosage_redline_and_banned_chemical_rejected(self) -> None:
        safe_poly = [
            (116.3205, 39.9105),
            (116.3220, 39.9105),
            (116.3220, 39.9120),
            (116.3205, 39.9120),
        ]
        # Over max_rate_ml_mu (45.0 for AZX-250)
        over_rate = _make_spray(safe_poly, chem="AZX-250", rate=58.0)
        v_rate = self.guard.evaluate_spray(over_rate, self.fence, active_fence_version=1)
        self.assertFalse(v_rate.approved)
        self.assertIn(ViolationCode.DOSAGE_REDLINE_EXCEEDED, v_rate.violations)

        # Banned chemical PRQ-999 and unknown chemical UNK-001
        v_banned = self.guard.evaluate_spray(
            _make_spray(safe_poly, chem="PRQ-999", rate=10.0), self.fence, 1
        )
        v_unknown = self.guard.evaluate_spray(
            _make_spray(safe_poly, chem="UNK-001", rate=10.0), self.fence, 1
        )
        self.assertIn(ViolationCode.ILLEGAL_CHEMICAL_CODE, v_banned.violations)
        self.assertIn(ViolationCode.ILLEGAL_CHEMICAL_CODE, v_unknown.violations)

    def test_multi_rule_conflict_prioritizes_safety_blocking(self) -> None:
        # Simultaneously violates water source zone AND exceeds dosage redline
        conflict = _make_spray(
            [
                (116.3255, 39.9105),
                (116.3275, 39.9105),
                (116.3275, 39.9125),
                (116.3255, 39.9125),
            ],
            chem="CLM-180",
            rate=99.0,
        )
        verdict = self.guard.evaluate_spray(conflict, self.fence, active_fence_version=1)
        self.assertFalse(verdict.approved)
        self.assertIn(ViolationCode.NOFLY_ZONE_BREACH, verdict.violations)
        self.assertIn(ViolationCode.DOSAGE_REDLINE_EXCEEDED, verdict.violations)

    def test_stale_fence_version_rejected_by_guard(self) -> None:
        safe_spray = _make_spray(
            [
                (116.3205, 39.9105),
                (116.3220, 39.9105),
                (116.3220, 39.9120),
                (116.3205, 39.9120),
            ],
            chem="AZX-250",
            rate=30.0,
        )
        verdict = self.guard.evaluate_spray(safe_spray, self.fence, active_fence_version=2)
        self.assertFalse(verdict.approved)
        self.assertIn(ViolationCode.STALE_FENCE_VERSION, verdict.violations)


if __name__ == "__main__":
    unittest.main()

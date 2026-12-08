"""Public facade for no-spray geofence geometry and dosage redline validation."""

from agri_prescribe_fsm.nofly_zone_guard.contracts import (
    BreachRelation,
    GuardConfig,
    GuardVerdict,
    ViolationCode,
    ZoneBreachDetail,
)
from agri_prescribe_fsm.nofly_zone_guard.service import (
    NoFlyZoneGuardService,
    compute_polygon_area_mu,
    point_in_or_on_polygon,
    segments_intersect,
)

__all__ = [
    "BreachRelation",
    "GuardConfig",
    "GuardVerdict",
    "NoFlyZoneGuardService",
    "ViolationCode",
    "ZoneBreachDetail",
    "compute_polygon_area_mu",
    "point_in_or_on_polygon",
    "segments_intersect",
]

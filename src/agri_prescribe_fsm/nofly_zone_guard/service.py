"""Computational geometry and agronomic redline guard against no-spray violations."""

from __future__ import annotations

import math
from typing import Sequence

from agri_prescribe_fsm.farmland_wal_store.contracts import (
    ChemicalPolicy,
    FenceMapSnapshot,
    NoSprayZone,
)
from agri_prescribe_fsm.nofly_zone_guard.contracts import (
    BreachRelation,
    GuardConfig,
    GuardVerdict,
    ViolationCode,
    ZoneBreachDetail,
)
from agri_prescribe_fsm.spray_mission_fsm.contracts import (
    DirectiveKind,
    GeoPoint,
    ParsedDirective,
)

_METERS_PER_DEG_LAT = 110_574.0
_METERS_PER_DEG_LON_EQ = 111_320.0
_SQ_METERS_PER_MU = 2000.0 / 3.0


def _project_ring(
    ring: Sequence[tuple[float, float]], ref_lon: float, ref_lat: float
) -> list[tuple[float, float]]:
    cos_lat = max(0.05, math.cos(math.radians(ref_lat)))
    lon_scale = _METERS_PER_DEG_LON_EQ * cos_lat
    return [
        ((lon - ref_lon) * lon_scale, (lat - ref_lat) * _METERS_PER_DEG_LAT)
        for lon, lat in ring
    ]


def compute_polygon_area_mu(points: Sequence[GeoPoint]) -> float:
    """Compute geodesic-projected polygon area in Chinese mu (1 mu = 666.67 m^2)."""
    if len(points) < 3:
        return 0.0
    ref_lon = sum(p.lon for p in points) / len(points)
    ref_lat = sum(p.lat for p in points) / len(points)
    projected = _project_ring([(p.lon, p.lat) for p in points], ref_lon, ref_lat)
    area2 = 0.0
    n = len(projected)
    for i in range(n):
        x1, y1 = projected[i]
        x2, y2 = projected[(i + 1) % n]
        area2 += x1 * y2 - x2 * y1
    return (abs(area2) * 0.5) / _SQ_METERS_PER_MU


def _orientation(
    a: tuple[float, float], b: tuple[float, float], c: tuple[float, float]
) -> float:
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def _point_on_segment(
    p: tuple[float, float],
    a: tuple[float, float],
    b: tuple[float, float],
    eps: float = 1e-6,
) -> bool:
    if abs(_orientation(a, b, p)) > eps * max(1.0, math.hypot(b[0] - a[0], b[1] - a[1])):
        return False
    return (
        min(a[0], b[0]) - eps <= p[0] <= max(a[0], b[0]) + eps
        and min(a[1], b[1]) - eps <= p[1] <= max(a[1], b[1]) + eps
    )


def segments_intersect(
    a1: tuple[float, float],
    a2: tuple[float, float],
    b1: tuple[float, float],
    b2: tuple[float, float],
) -> bool:
    """Exact 2D segment-segment intersection test including collinear boundary contact."""
    o1 = _orientation(a1, a2, b1)
    o2 = _orientation(a1, a2, b2)
    o3 = _orientation(b1, b2, a1)
    o4 = _orientation(b1, b2, a2)
    eps = 1e-9

    if ((o1 > eps and o2 < -eps) or (o1 < -eps and o2 > eps)) and (
        (o3 > eps and o4 < -eps) or (o3 < -eps and o4 > eps)
    ):
        return True
    if abs(o1) <= eps and _point_on_segment(b1, a1, a2):
        return True
    if abs(o2) <= eps and _point_on_segment(b2, a1, a2):
        return True
    if abs(o3) <= eps and _point_on_segment(a1, b1, b2):
        return True
    if abs(o4) <= eps and _point_on_segment(a2, b1, b2):
        return True
    return False


def point_in_or_on_polygon(
    pt: tuple[float, float], poly: Sequence[tuple[float, float]]
) -> bool:
    """Ray-casting point-in-polygon treating boundary contact conservatively as inside."""
    n = len(poly)
    if n < 3:
        return False
    px, py = pt
    inside = False
    for i in range(n):
        a = poly[i]
        b = poly[(i + 1) % n]
        if _point_on_segment(pt, a, b):
            return True
        if (a[1] > py) != (b[1] > py):
            x_cross = a[0] + (py - a[1]) * (b[0] - a[0]) / (b[1] - a[1])
            if px <= x_cross:
                inside = not inside
    return inside


def _point_to_segment_dist(
    pt: tuple[float, float], a: tuple[float, float], b: tuple[float, float]
) -> float:
    vx = b[0] - a[0]
    vy = b[1] - a[1]
    wx = pt[0] - a[0]
    wy = pt[1] - a[1]
    seg_len2 = vx * vx + vy * vy
    if seg_len2 <= 1e-12:
        return math.hypot(wx, wy)
    t = max(0.0, min(1.0, (wx * vx + wy * vy) / seg_len2))
    proj_x = a[0] + t * vx
    proj_y = a[1] + t * vy
    return math.hypot(pt[0] - proj_x, pt[1] - proj_y)


def _polygon_spatial_check(
    spray_ring: Sequence[tuple[float, float]],
    zone_ring: Sequence[tuple[float, float]],
) -> tuple[BreachRelation | None, float]:
    ref_lon = (spray_ring[0][0] + zone_ring[0][0]) * 0.5
    ref_lat = (spray_ring[0][1] + zone_ring[0][1]) * 0.5
    sp_m = _project_ring(spray_ring, ref_lon, ref_lat)
    zn_m = _project_ring(zone_ring, ref_lon, ref_lat)

    all_sp_inside = all(point_in_or_on_polygon(pt, zn_m) for pt in sp_m)
    if all_sp_inside:
        return BreachRelation.CONTAINED, 0.0

    any_sp_inside = any(point_in_or_on_polygon(pt, zn_m) for pt in sp_m)
    any_zn_inside = any(point_in_or_on_polygon(pt, sp_m) for pt in zn_m)
    if any_sp_inside or any_zn_inside:
        return BreachRelation.OVERLAP, 0.0

    n_sp = len(sp_m)
    n_zn = len(zn_m)
    for i in range(n_sp):
        a1, a2 = sp_m[i], sp_m[(i + 1) % n_sp]
        for j in range(n_zn):
            b1, b2 = zn_m[j], zn_m[(j + 1) % n_zn]
            if segments_intersect(a1, a2, b1, b2):
                return BreachRelation.OVERLAP, 0.0

    min_dist = float("inf")
    for pt in sp_m:
        for j in range(n_zn):
            d = _point_to_segment_dist(pt, zn_m[j], zn_m[(j + 1) % n_zn])
            if d < min_dist:
                min_dist = d
    for pt in zn_m:
        for i in range(n_sp):
            d = _point_to_segment_dist(pt, sp_m[i], sp_m[(i + 1) % n_sp])
            if d < min_dist:
                min_dist = d
    return None, min_dist


def _aabb_disjoint(
    spray_ring: Sequence[tuple[float, float]],
    zone_ring: Sequence[tuple[float, float]],
    buffer_m: float,
) -> bool:
    s_lons = [p[0] for p in spray_ring]
    s_lats = [p[1] for p in spray_ring]
    z_lons = [p[0] for p in zone_ring]
    z_lats = [p[1] for p in zone_ring]
    ref_lat = (min(s_lats) + max(s_lats)) * 0.5
    pad_lat = (buffer_m + 5.0) / _METERS_PER_DEG_LAT
    pad_lon = (buffer_m + 5.0) / (_METERS_PER_DEG_LON_EQ * max(0.05, math.cos(math.radians(ref_lat))))
    return (
        max(s_lons) + pad_lon < min(z_lons)
        or min(s_lons) - pad_lon > max(z_lons)
        or max(s_lats) + pad_lat < min(z_lats)
        or min(s_lats) - pad_lat > max(z_lats)
    )


class NoFlyZoneGuardService:
    """Evaluates variable-rate spray directives against versioned geofence policies."""

    def __init__(self, config: GuardConfig | None = None) -> None:
        self._config = config or GuardConfig()
        self._config.validate()

    def evaluate_spray(
        self,
        directive: ParsedDirective,
        session_fence: FenceMapSnapshot,
        active_fence_version: int,
    ) -> GuardVerdict:
        if directive.kind != DirectiveKind.SPRAY:
            raise ValueError(f"Expected SPRAY directive, got {directive.kind.value}")

        violations: list[ViolationCode] = []
        breaches: list[ZoneBreachDetail] = []

        if session_fence.version != active_fence_version:
            violations.append(ViolationCode.STALE_FENCE_VERSION)

        chem_code = str(directive.fields.get("chem", "")).upper()
        rate_ml_mu = float(directive.fields.get("rate_ml_mu", 0.0))
        area_mu = compute_polygon_area_mu(directive.polygon)
        total_ml = max(0.0, rate_ml_mu * area_mu)

        if area_mu <= 1e-6:
            violations.append(ViolationCode.DEGENERATE_SPRAY_AREA)

        chem_policy: ChemicalPolicy | None = session_fence.chemicals.get(chem_code)
        if chem_policy is None or chem_policy.banned:
            violations.append(ViolationCode.ILLEGAL_CHEMICAL_CODE)

        spray_ring = [(p.lon, p.lat) for p in directive.polygon]
        ordered_zones: list[NoSprayZone] = sorted(
            session_fence.zones,
            key=lambda z: (-z.priority, z.zone_id),
        )
        chem_buf = chem_policy.min_buffer_m if chem_policy is not None else 0.0

        for zone in ordered_zones:
            req_buf = max(
                zone.buffer_m if zone.buffer_m > 0 else self._config.default_buffer_m,
                chem_buf,
            )
            if _aabb_disjoint(spray_ring, zone.polygon, req_buf):
                continue
            relation, min_dist_m = _polygon_spatial_check(spray_ring, zone.polygon)
            if relation is not None:
                breaches.append(
                    ZoneBreachDetail(
                        zone_id=zone.zone_id,
                        zone_name=zone.name,
                        category=zone.category.value,
                        relation=relation,
                        min_distance_m=0.0,
                        required_buffer_m=req_buf,
                    )
                )
                if ViolationCode.NOFLY_ZONE_BREACH not in violations:
                    violations.append(ViolationCode.NOFLY_ZONE_BREACH)
            elif min_dist_m < req_buf:
                breaches.append(
                    ZoneBreachDetail(
                        zone_id=zone.zone_id,
                        zone_name=zone.name,
                        category=zone.category.value,
                        relation=BreachRelation.BUFFER_PROXIMITY,
                        min_distance_m=min_dist_m,
                        required_buffer_m=req_buf,
                    )
                )
                if ViolationCode.NOFLY_BUFFER_BREACH not in violations:
                    violations.append(ViolationCode.NOFLY_BUFFER_BREACH)

        if chem_policy is not None and not chem_policy.banned:
            if rate_ml_mu <= 0.0 or rate_ml_mu > chem_policy.max_rate_ml_mu:
                violations.append(ViolationCode.DOSAGE_REDLINE_EXCEEDED)
            if total_ml > self._config.max_segment_total_ml:
                violations.append(ViolationCode.SEGMENT_TOTAL_VOLUME_EXCEEDED)

        approved = not violations
        if approved:
            summary = (
                f"Approved {chem_code} @ {rate_ml_mu:.2f} mL/mu across "
                f"{area_mu:.3f} mu ({total_ml:.1f} mL) under fence v{session_fence.version}"
            )
        else:
            codes = ",".join(v.value for v in violations)
            zone_note = (
                f" zones=[{','.join(b.zone_id for b in breaches)}]" if breaches else ""
            )
            summary = f"Blocked {chem_code}: {codes}{zone_note}"

        return GuardVerdict(
            approved=approved,
            fence_version=session_fence.version,
            active_fence_version=active_fence_version,
            chem_code=chem_code,
            rate_ml_mu=rate_ml_mu,
            computed_area_mu=area_mu,
            computed_total_ml=total_ml,
            violations=tuple(violations),
            breaches=tuple(breaches),
            summary=summary,
        )

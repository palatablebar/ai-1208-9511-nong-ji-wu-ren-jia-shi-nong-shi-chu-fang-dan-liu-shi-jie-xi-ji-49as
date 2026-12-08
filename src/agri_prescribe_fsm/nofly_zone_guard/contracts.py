"""Contracts for geometric no-spray zone validation and dosage redline checks."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any


class ViolationCode(str, Enum):
    """Safety rejection codes produced by the no-spray zone guard."""

    STALE_FENCE_VERSION = "STALE_FENCE_VERSION"
    ILLEGAL_CHEMICAL_CODE = "ILLEGAL_CHEMICAL_CODE"
    NOFLY_ZONE_BREACH = "NOFLY_ZONE_BREACH"
    NOFLY_BUFFER_BREACH = "NOFLY_BUFFER_BREACH"
    DOSAGE_REDLINE_EXCEEDED = "DOSAGE_REDLINE_EXCEEDED"
    SEGMENT_TOTAL_VOLUME_EXCEEDED = "SEGMENT_TOTAL_VOLUME_EXCEEDED"
    DEGENERATE_SPRAY_AREA = "DEGENERATE_SPRAY_AREA"


class BreachRelation(str, Enum):
    """Spatial relationship between a spray polygon and a protected no-spray zone."""

    OVERLAP = "OVERLAP"
    CONTAINED = "CONTAINED"
    BUFFER_PROXIMITY = "BUFFER_PROXIMITY"


@dataclass(frozen=True)
class GuardConfig:
    """Safety buffer and segment volume ceilings for variable-rate spraying."""

    default_buffer_m: float = 15.0
    max_segment_total_ml: float = 50000.0

    def validate(self) -> None:
        if self.default_buffer_m < 0.0:
            raise ValueError("default_buffer_m cannot be negative")
        if self.max_segment_total_ml <= 0.0:
            raise ValueError("max_segment_total_ml must be positive")


@dataclass(frozen=True)
class ZoneBreachDetail:
    """Detailed spatial violation diagnostics against a single protected zone."""

    zone_id: str
    zone_name: str
    category: str
    relation: BreachRelation
    min_distance_m: float
    required_buffer_m: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "zone_id": self.zone_id,
            "zone_name": self.zone_name,
            "category": self.category,
            "relation": self.relation.value,
            "min_distance_m": round(self.min_distance_m, 3),
            "required_buffer_m": round(self.required_buffer_m, 3),
        }


@dataclass(frozen=True)
class GuardVerdict:
    """Complete agronomic and geometric safety verdict for a spray directive."""

    approved: bool
    fence_version: int
    active_fence_version: int
    chem_code: str
    rate_ml_mu: float
    computed_area_mu: float
    computed_total_ml: float
    violations: tuple[ViolationCode, ...]
    breaches: tuple[ZoneBreachDetail, ...]
    summary: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "approved": self.approved,
            "fence_version": self.fence_version,
            "active_fence_version": self.active_fence_version,
            "chem_code": self.chem_code,
            "rate_ml_mu": round(self.rate_ml_mu, 4),
            "computed_area_mu": round(self.computed_area_mu, 4),
            "computed_total_ml": round(self.computed_total_ml, 3),
            "violations": [v.value for v in self.violations],
            "breaches": [b.to_dict() for b in self.breaches],
            "summary": self.summary,
        }

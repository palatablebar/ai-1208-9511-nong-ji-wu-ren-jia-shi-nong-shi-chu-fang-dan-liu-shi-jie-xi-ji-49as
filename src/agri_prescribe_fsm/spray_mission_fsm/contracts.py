"""Contracts for the agricultural spray mission finite state machine."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import math
from typing import Any


class MissionState(str, Enum):
    """Operational states of an autonomous field spraying mission."""

    IDLE = "IDLE"
    PLOT_BOUND = "PLOT_BOUND"
    IN_FIELD = "IN_FIELD"
    SPRAYING = "SPRAYING"
    TURNING = "TURNING"
    RETURNED = "RETURNED"


class DirectiveKind(str, Enum):
    """Supported Geo-Command prescription directive types."""

    PLOT = "PLOT"
    NOTE = "NOTE"
    ENTER = "ENTER"
    SPRAY = "SPRAY"
    UTURN = "UTURN"
    RETURN = "RETURN"


class MissionFaultCode(str, Enum):
    """Structured state machine and directive syntax fault classifications."""

    ILLEGAL_STATE_TRANSITION = "ILLEGAL_STATE_TRANSITION"
    REPEATED_UTURN_CYCLE = "REPEATED_UTURN_CYCLE"
    UNKNOWN_DIRECTIVE = "UNKNOWN_DIRECTIVE"
    MALFORMED_DIRECTIVE = "MALFORMED_DIRECTIVE"
    INVALID_POLYGON_COORDS = "INVALID_POLYGON_COORDS"
    TRUNCATED_DIRECTIVE_EOF = "TRUNCATED_DIRECTIVE_EOF"
    LEXICAL_FAULT = "LEXICAL_FAULT"
    DIRECTIVE_TOKEN_OVERFLOW = "DIRECTIVE_TOKEN_OVERFLOW"


@dataclass(frozen=True)
class FsmConfig:
    """Validation boundaries for directive assembly and state transitions."""

    max_directive_tokens: int = 512
    max_consecutive_uturns: int = 3
    min_polygon_vertices: int = 3

    def validate(self) -> None:
        if self.max_directive_tokens < 16:
            raise ValueError("max_directive_tokens must be >= 16")
        if self.max_consecutive_uturns < 1:
            raise ValueError("max_consecutive_uturns must be >= 1")
        if self.min_polygon_vertices < 3:
            raise ValueError("min_polygon_vertices must be >= 3")


@dataclass(frozen=True)
class GeoPoint:
    """WGS-84 longitude/latitude coordinate pair."""

    lon: float
    lat: float

    def validate(self) -> None:
        if not (math.isfinite(self.lon) and math.isfinite(self.lat)):
            raise ValueError("Coordinate values must be finite")
        if not (-180.0 <= self.lon <= 180.0 and -90.0 <= self.lat <= 90.0):
            raise ValueError(f"Coordinate out of WGS-84 bounds: ({self.lon}, {self.lat})")

    def to_list(self) -> list[float]:
        return [self.lon, self.lat]


@dataclass(frozen=True)
class ParsedDirective:
    """Validated Geo-Command directive emitted by the agricultural mission FSM."""

    kind: DirectiveKind
    plot_id: str
    fields: dict[str, Any] = field(default_factory=dict)
    polygon: tuple[GeoPoint, ...] = ()
    char_start: int = 0
    char_end: int = 0
    line: int = 1
    col: int = 1
    state_before: MissionState = MissionState.IDLE
    state_after: MissionState = MissionState.IDLE
    is_informational: bool = False
    pre_spray_uturns: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "plot_id": self.plot_id,
            "fields": self.fields,
            "polygon": [pt.to_list() for pt in self.polygon],
            "char_start": self.char_start,
            "char_end": self.char_end,
            "line": self.line,
            "col": self.col,
            "state_before": self.state_before.value,
            "state_after": self.state_after.value,
            "is_informational": self.is_informational,
            "pre_spray_uturns": self.pre_spray_uturns,
        }


@dataclass(frozen=True)
class MissionFault:
    """Structured error emitted when a frame violates protocol syntax or state rules."""

    code: MissionFaultCode
    message: str
    state: MissionState
    char_start: int
    char_end: int
    line: int
    col: int
    raw_excerpt: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code.value,
            "message": self.message,
            "state": self.state.value,
            "char_start": self.char_start,
            "char_end": self.char_end,
            "line": self.line,
            "col": self.col,
            "raw_excerpt": self.raw_excerpt,
        }


@dataclass(frozen=True)
class FsmStepResult:
    """Directives and faults produced from one incremental lexer token batch."""

    directives: tuple[ParsedDirective, ...]
    faults: tuple[MissionFault, ...]
    state: MissionState
    current_plot_id: str
    pending_token_count: int
    stream_events: tuple[ParsedDirective | MissionFault, ...] = ()

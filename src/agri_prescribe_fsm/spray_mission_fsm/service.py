"""Incremental Geo-Command directive parser and agricultural mission state machine."""

from __future__ import annotations

import math
from typing import Any

from agri_prescribe_fsm.geo_directive_lexer.contracts import (
    LexBatch,
    LexError,
    LexErrorCode,
    LexToken,
    TokenKind,
)
from agri_prescribe_fsm.spray_mission_fsm.contracts import (
    DirectiveKind,
    FsmConfig,
    FsmStepResult,
    GeoPoint,
    MissionFault,
    MissionFaultCode,
    MissionState,
    ParsedDirective,
)

_DIRECTIVE_MAP: dict[str, DirectiveKind] = {
    "#PLOT": DirectiveKind.PLOT,
    "#NOTE": DirectiveKind.NOTE,
    "@ENTER": DirectiveKind.ENTER,
    "@SPRAY": DirectiveKind.SPRAY,
    "@UTURN": DirectiveKind.UTURN,
    "@RETURN": DirectiveKind.RETURN,
}

_ALLOWED_TRANSITIONS: dict[MissionState, dict[DirectiveKind, MissionState]] = {
    MissionState.IDLE: {
        DirectiveKind.PLOT: MissionState.PLOT_BOUND,
        DirectiveKind.NOTE: MissionState.IDLE,
    },
    MissionState.PLOT_BOUND: {
        DirectiveKind.PLOT: MissionState.PLOT_BOUND,
        DirectiveKind.NOTE: MissionState.PLOT_BOUND,
        DirectiveKind.ENTER: MissionState.IN_FIELD,
    },
    MissionState.IN_FIELD: {
        DirectiveKind.NOTE: MissionState.IN_FIELD,
        DirectiveKind.SPRAY: MissionState.SPRAYING,
        DirectiveKind.UTURN: MissionState.TURNING,
        DirectiveKind.RETURN: MissionState.RETURNED,
    },
    MissionState.SPRAYING: {
        DirectiveKind.NOTE: MissionState.SPRAYING,
        DirectiveKind.SPRAY: MissionState.SPRAYING,
        DirectiveKind.UTURN: MissionState.TURNING,
        DirectiveKind.RETURN: MissionState.RETURNED,
    },
    MissionState.TURNING: {
        DirectiveKind.NOTE: MissionState.TURNING,
        DirectiveKind.SPRAY: MissionState.SPRAYING,
        DirectiveKind.UTURN: MissionState.TURNING,
        DirectiveKind.RETURN: MissionState.RETURNED,
    },
    MissionState.RETURNED: {
        DirectiveKind.NOTE: MissionState.RETURNED,
        DirectiveKind.PLOT: MissionState.PLOT_BOUND,
    },
}

_TRUNCATION_LEX_CODES = frozenset(
    {
        LexErrorCode.UNCLOSED_STRING,
        LexErrorCode.UNCLOSED_BLOCK_COMMENT,
    }
)


def _shoelace_area_deg2(points: tuple[GeoPoint, ...]) -> float:
    n = len(points)
    if n < 3:
        return 0.0
    acc = 0.0
    for i in range(n):
        p1 = points[i]
        p2 = points[(i + 1) % n]
        acc += p1.lon * p2.lat - p2.lon * p1.lat
    return abs(acc) * 0.5


class _FrameSyntaxError(Exception):
    def __init__(self, code: MissionFaultCode, message: str) -> None:
        self.code = code
        super().__init__(message)


class SprayMissionStateMachine:
    """Stateful incremental assembler enforcing agricultural mission protocol transitions."""

    def __init__(self, config: FsmConfig | None = None) -> None:
        self._config = config or FsmConfig()
        self._config.validate()
        self.reset()

    def reset(self) -> None:
        self._state = MissionState.IDLE
        self._current_plot_id = ""
        self._consecutive_uturns = 0
        self._pending_tokens: list[LexToken] = []
        self._frame_corrupted = False
        self._active_events: list[ParsedDirective | MissionFault] | None = None

    @property
    def state(self) -> MissionState:
        return self._state

    @property
    def current_plot_id(self) -> str:
        return self._current_plot_id

    @property
    def consecutive_uturns(self) -> int:
        """Consecutive @UTURN frames since the last *committed* spraying progress."""
        return self._consecutive_uturns

    def restore_uturn_streak(self, count: int) -> None:
        """Restore the no-spray-progress streak after an upstream spray rejection.

        A syntactically valid @SPRAY clears the streak inside the FSM, but when the
        safety arbiter blocks that spray (no-fly breach, redline, stale fence, or a
        withholding gate) it never becomes real spraying progress. The coordinator
        calls this hook so a blocked spray cannot let the next @UTURN slip past the
        ``REPEATED_UTURN_CYCLE`` limit.
        """
        self._consecutive_uturns = max(0, int(count))

    def has_partial_frame(self) -> bool:
        return bool(self._pending_tokens)

    def abort_partial_frame(self) -> tuple[str, int, int] | None:
        if not self._pending_tokens:
            self._frame_corrupted = False
            return None
        start = self._pending_tokens[0].char_start
        end = self._pending_tokens[-1].char_end
        excerpt = " ".join(tok.raw for tok in self._pending_tokens[:12])
        self._pending_tokens.clear()
        self._frame_corrupted = False
        return excerpt, start, end

    def feed_lex_batch(self, batch: LexBatch) -> FsmStepResult:
        directives: list[ParsedDirective] = []
        faults: list[MissionFault] = []
        step_events: list[ParsedDirective | MissionFault] = []
        self._active_events = step_events

        events = (
            batch.stream_events
            if batch.stream_events
            else (*batch.errors, *batch.tokens)
        )

        for item in events:
            if isinstance(item, LexError):
                self._push_fault(faults, self._map_lex_error(item))
                self._frame_corrupted = True
                continue

            token = item
            if token.kind == TokenKind.EOF:
                if self._pending_tokens:
                    if not self._frame_corrupted:
                        start_tok = self._pending_tokens[0]
                        excerpt = " ".join(t.raw for t in self._pending_tokens[:12])
                        self._push_fault(
                            faults,
                            MissionFault(
                                code=MissionFaultCode.TRUNCATED_DIRECTIVE_EOF,
                                message="Directive truncated before ';' terminator at EOF",
                                state=self._state,
                                char_start=start_tok.char_start,
                                char_end=token.char_end,
                                line=start_tok.line,
                                col=start_tok.col,
                                raw_excerpt=excerpt,
                            ),
                        )
                    self._pending_tokens.clear()
                self._frame_corrupted = False
                continue

            if token.kind == TokenKind.SEMICOLON:
                if self._frame_corrupted:
                    self._pending_tokens.clear()
                    self._frame_corrupted = False
                    continue
                if self._pending_tokens:
                    self._commit_directive(self._pending_tokens, token, directives, faults)
                    self._pending_tokens.clear()
                continue

            if self._frame_corrupted:
                continue

            self._pending_tokens.append(token)
            if len(self._pending_tokens) > self._config.max_directive_tokens:
                start_tok = self._pending_tokens[0]
                self._push_fault(
                    faults,
                    MissionFault(
                        code=MissionFaultCode.DIRECTIVE_TOKEN_OVERFLOW,
                        message=(
                            f"Directive exceeded max_directive_tokens="
                            f"{self._config.max_directive_tokens}"
                        ),
                        state=self._state,
                        char_start=start_tok.char_start,
                        char_end=token.char_end,
                        line=start_tok.line,
                        col=start_tok.col,
                        raw_excerpt=start_tok.raw,
                    ),
                )
                self._pending_tokens.clear()
                self._frame_corrupted = True

        self._active_events = None
        return FsmStepResult(
            directives=tuple(directives),
            faults=tuple(faults),
            state=self._state,
            current_plot_id=self._current_plot_id,
            pending_token_count=len(self._pending_tokens),
            stream_events=tuple(step_events),
        )

    def _push_directive(
        self, directives: list[ParsedDirective], directive: ParsedDirective
    ) -> None:
        list.append(directives, directive)
        if self._active_events is not None:
            self._active_events.append(directive)

    def _push_fault(
        self, faults: list[MissionFault], fault: MissionFault
    ) -> None:
        list.append(faults, fault)
        if self._active_events is not None:
            self._active_events.append(fault)

    def _map_lex_error(self, err: LexError) -> MissionFault:
        if err.code in _TRUNCATION_LEX_CODES or "at EOF" in err.message:
            code = MissionFaultCode.TRUNCATED_DIRECTIVE_EOF
        else:
            code = MissionFaultCode.LEXICAL_FAULT
        return MissionFault(
            code=code,
            message=f"{err.code.value}: {err.message}",
            state=self._state,
            char_start=err.char_start,
            char_end=err.char_end,
            line=err.line,
            col=err.col,
            raw_excerpt=err.raw_excerpt,
        )

    def _commit_directive(
        self,
        tokens: list[LexToken],
        semi: LexToken,
        directives: list[ParsedDirective],
        faults: list[MissionFault],
    ) -> None:
        head = tokens[0]
        excerpt = " ".join(t.raw for t in tokens[:14])
        if head.kind != TokenKind.DIRECTIVE:
            self._push_fault(faults, 
                MissionFault(
                    code=MissionFaultCode.MALFORMED_DIRECTIVE,
                    message=f"Directive must start with # or @ command, got {head.raw!r}",
                    state=self._state,
                    char_start=head.char_start,
                    char_end=semi.char_end,
                    line=head.line,
                    col=head.col,
                    raw_excerpt=excerpt,
                )
            )
            return

        kind = _DIRECTIVE_MAP.get(str(head.value))
        if kind is None:
            self._push_fault(faults, 
                MissionFault(
                    code=MissionFaultCode.UNKNOWN_DIRECTIVE,
                    message=f"Unsupported Geo-Command directive {head.raw!r}",
                    state=self._state,
                    char_start=head.char_start,
                    char_end=semi.char_end,
                    line=head.line,
                    col=head.col,
                    raw_excerpt=excerpt,
                )
            )
            return

        try:
            fields, polygon = self._parse_directive_body(kind, tokens[1:])
        except _FrameSyntaxError as exc:
            self._push_fault(faults, 
                MissionFault(
                    code=exc.code,
                    message=str(exc),
                    state=self._state,
                    char_start=head.char_start,
                    char_end=semi.char_end,
                    line=head.line,
                    col=head.col,
                    raw_excerpt=excerpt,
                )
            )
            return

        allowed = _ALLOWED_TRANSITIONS.get(self._state, {})
        if kind not in allowed:
            self._push_fault(faults, 
                MissionFault(
                    code=MissionFaultCode.ILLEGAL_STATE_TRANSITION,
                    message=(
                        f"Directive {kind.value} is illegal in state {self._state.value}"
                    ),
                    state=self._state,
                    char_start=head.char_start,
                    char_end=semi.char_end,
                    line=head.line,
                    col=head.col,
                    raw_excerpt=excerpt,
                )
            )
            return

        if kind == DirectiveKind.UTURN:
            if self._consecutive_uturns >= self._config.max_consecutive_uturns:
                self._push_fault(faults,
                    MissionFault(
                        code=MissionFaultCode.REPEATED_UTURN_CYCLE,
                        message=(
                            f"Consecutive @UTURN count exceeded limit "
                            f"{self._config.max_consecutive_uturns} without spraying progress"
                        ),
                        state=self._state,
                        char_start=head.char_start,
                        char_end=semi.char_end,
                        line=head.line,
                        col=head.col,
                        raw_excerpt=excerpt,
                    )
                )
                return
            self._consecutive_uturns += 1
        elif kind in (DirectiveKind.PLOT, DirectiveKind.ENTER, DirectiveKind.RETURN):
            self._consecutive_uturns = 0
        # SPRAY only resets the streak provisionally here; if the arbiter rejects it,
        # coordinator.restore_uturn_streak(directive.pre_spray_uturns) re-applies the
        # pre-spray value so blocked sprays never count as spraying progress.
        pre_spray_uturns = self._consecutive_uturns
        if kind == DirectiveKind.SPRAY:
            self._consecutive_uturns = 0

        state_before = self._state
        state_after = allowed[kind]
        if kind == DirectiveKind.PLOT:
            self._current_plot_id = str(fields["id"])
        self._state = state_after

        self._push_directive(directives,
            ParsedDirective(
                kind=kind,
                plot_id=self._current_plot_id,
                fields=fields,
                polygon=polygon,
                char_start=head.char_start,
                char_end=semi.char_end,
                line=head.line,
                col=head.col,
                state_before=state_before,
                state_after=state_after,
                is_informational=kind in (DirectiveKind.PLOT, DirectiveKind.NOTE),
                pre_spray_uturns=pre_spray_uturns,
            )
        )

    def _parse_directive_body(
        self, kind: DirectiveKind, body: list[LexToken]
    ) -> tuple[dict[str, Any], tuple[GeoPoint, ...]]:
        pos = 0
        fields: dict[str, Any] = {}
        polygon: tuple[GeoPoint, ...] = ()

        if kind == DirectiveKind.SPRAY:
            if pos >= len(body) or body[pos].kind != TokenKind.LPAREN:
                raise _FrameSyntaxError(
                    MissionFaultCode.MALFORMED_DIRECTIVE,
                    "@SPRAY requires parenthesized parameter list (...)",
                )
            pos += 1
            fields, pos = self._parse_kv_sequence(body, pos, stop_kind=TokenKind.RPAREN)
            if pos >= len(body) or body[pos].kind != TokenKind.RPAREN:
                raise _FrameSyntaxError(
                    MissionFaultCode.MALFORMED_DIRECTIVE,
                    "@SPRAY parameter list missing closing ')'",
                )
            pos += 1
            polygon, pos = self._parse_poly_block(body, pos)
            if pos != len(body):
                raise _FrameSyntaxError(
                    MissionFaultCode.MALFORMED_DIRECTIVE,
                    f"Unexpected trailing token {body[pos].raw!r} after @SPRAY polygon",
                )
            self._validate_spray_fields(fields, polygon)
            return fields, polygon

        while pos < len(body):
            if body[pos].kind == TokenKind.LBRACKET:
                polygon, pos = self._parse_poly_block(body, pos)
                continue
            key, val, pos = self._parse_single_kv(body, pos)
            fields[key] = val
            if pos < len(body) and body[pos].kind == TokenKind.COMMA:
                pos += 1

        self._validate_non_spray_fields(kind, fields, polygon)
        return fields, polygon

    def _parse_kv_sequence(
        self,
        tokens: list[LexToken],
        pos: int,
        stop_kind: TokenKind,
    ) -> tuple[dict[str, Any], int]:
        fields: dict[str, Any] = {}
        while pos < len(tokens) and tokens[pos].kind != stop_kind:
            key, val, pos = self._parse_single_kv(tokens, pos)
            fields[key] = val
            if pos < len(tokens) and tokens[pos].kind == TokenKind.COMMA:
                pos += 1
            elif pos < len(tokens) and tokens[pos].kind != stop_kind:
                raise _FrameSyntaxError(
                    MissionFaultCode.MALFORMED_DIRECTIVE,
                    f"Expected ',' or ')' in parameter list, got {tokens[pos].raw!r}",
                )
        return fields, pos

    def _parse_single_kv(
        self, tokens: list[LexToken], pos: int
    ) -> tuple[str, Any, int]:
        if pos >= len(tokens) or tokens[pos].kind != TokenKind.IDENT:
            got = tokens[pos].raw if pos < len(tokens) else "EOF"
            raise _FrameSyntaxError(
                MissionFaultCode.MALFORMED_DIRECTIVE,
                f"Expected field identifier, got {got!r}",
            )
        key = str(tokens[pos].value)
        pos += 1
        if pos >= len(tokens) or tokens[pos].kind != TokenKind.EQUALS:
            raise _FrameSyntaxError(
                MissionFaultCode.MALFORMED_DIRECTIVE,
                f"Expected '=' after field {key!r}",
            )
        pos += 1
        if pos >= len(tokens):
            raise _FrameSyntaxError(
                MissionFaultCode.MALFORMED_DIRECTIVE,
                f"Missing value for field {key!r}",
            )
        tok = tokens[pos]
        if tok.kind in (TokenKind.STRING, TokenKind.NUMBER, TokenKind.BOOL, TokenKind.IDENT):
            return key, tok.value, pos + 1
        if tok.kind == TokenKind.LPAREN:
            pt, next_pos = self._parse_geo_point(tokens, pos)
            return key, pt.to_list(), next_pos
        raise _FrameSyntaxError(
            MissionFaultCode.MALFORMED_DIRECTIVE,
            f"Invalid value token {tok.raw!r} for field {key!r}",
        )

    def _parse_geo_point(
        self, tokens: list[LexToken], pos: int
    ) -> tuple[GeoPoint, int]:
        if pos + 4 >= len(tokens):
            raise _FrameSyntaxError(
                MissionFaultCode.INVALID_POLYGON_COORDS,
                "Truncated coordinate tuple; expected (lon, lat)",
            )
        if (
            tokens[pos].kind != TokenKind.LPAREN
            or tokens[pos + 1].kind != TokenKind.NUMBER
            or tokens[pos + 2].kind != TokenKind.COMMA
            or tokens[pos + 3].kind != TokenKind.NUMBER
            or tokens[pos + 4].kind != TokenKind.RPAREN
        ):
            raise _FrameSyntaxError(
                MissionFaultCode.INVALID_POLYGON_COORDS,
                f"Malformed coordinate tuple near {tokens[pos].raw!r}",
            )
        pt = GeoPoint(float(tokens[pos + 1].value), float(tokens[pos + 3].value))
        try:
            pt.validate()
        except ValueError as exc:
            raise _FrameSyntaxError(MissionFaultCode.INVALID_POLYGON_COORDS, str(exc)) from exc
        return pt, pos + 5

    def _parse_poly_block(
        self, tokens: list[LexToken], pos: int
    ) -> tuple[tuple[GeoPoint, ...], int]:
        if (
            pos + 2 >= len(tokens)
            or tokens[pos].kind != TokenKind.LBRACKET
            or tokens[pos + 1].kind != TokenKind.IDENT
            or str(tokens[pos + 1].value).lower() != "poly"
            or tokens[pos + 2].kind != TokenKind.COLON
        ):
            raise _FrameSyntaxError(
                MissionFaultCode.INVALID_POLYGON_COORDS,
                "Expected [poly:(lon,lat),...] block",
            )
        pos += 3
        points: list[GeoPoint] = []
        while pos < len(tokens) and tokens[pos].kind != TokenKind.RBRACKET:
            pt, pos = self._parse_geo_point(tokens, pos)
            points.append(pt)
            if pos < len(tokens) and tokens[pos].kind == TokenKind.COMMA:
                pos += 1
            elif pos < len(tokens) and tokens[pos].kind != TokenKind.RBRACKET:
                raise _FrameSyntaxError(
                    MissionFaultCode.INVALID_POLYGON_COORDS,
                    f"Expected ',' or ']' in polygon block, got {tokens[pos].raw!r}",
                )
        if pos >= len(tokens) or tokens[pos].kind != TokenKind.RBRACKET:
            raise _FrameSyntaxError(
                MissionFaultCode.INVALID_POLYGON_COORDS,
                "Unclosed [poly:...] block missing ']'",
            )
        pts_tuple = tuple(points)
        if len(pts_tuple) < self._config.min_polygon_vertices:
            raise _FrameSyntaxError(
                MissionFaultCode.INVALID_POLYGON_COORDS,
                f"Polygon requires at least {self._config.min_polygon_vertices} vertices, got {len(pts_tuple)}",
            )
        if _shoelace_area_deg2(pts_tuple) <= 1e-12:
            raise _FrameSyntaxError(
                MissionFaultCode.INVALID_POLYGON_COORDS,
                "Degenerate zero-area spray polygon rejected",
            )
        return pts_tuple, pos + 1

    def _validate_spray_fields(
        self, fields: dict[str, Any], polygon: tuple[GeoPoint, ...]
    ) -> None:
        chem = fields.get("chem")
        rate = fields.get("rate_ml_mu")
        if not isinstance(chem, str) or not chem.strip():
            raise _FrameSyntaxError(
                MissionFaultCode.MALFORMED_DIRECTIVE,
                "@SPRAY requires non-empty string field 'chem'",
            )
        if not isinstance(rate, (int, float)) or not math.isfinite(float(rate)):
            raise _FrameSyntaxError(
                MissionFaultCode.MALFORMED_DIRECTIVE,
                "@SPRAY requires finite numeric field 'rate_ml_mu'",
            )
        fields["chem"] = chem.strip().upper()
        fields["rate_ml_mu"] = float(rate)
        swath = fields.get("swath_m", 6.0)
        if not isinstance(swath, (int, float)) or float(swath) <= 0:
            raise _FrameSyntaxError(
                MissionFaultCode.MALFORMED_DIRECTIVE,
                "@SPRAY field 'swath_m' must be positive",
            )
        fields["swath_m"] = float(swath)
        if len(polygon) < self._config.min_polygon_vertices:
            raise _FrameSyntaxError(
                MissionFaultCode.INVALID_POLYGON_COORDS,
                "@SPRAY requires a valid [poly:...] block",
            )

    def _validate_non_spray_fields(
        self,
        kind: DirectiveKind,
        fields: dict[str, Any],
        polygon: tuple[GeoPoint, ...],
    ) -> None:
        if kind == DirectiveKind.PLOT:
            if not isinstance(fields.get("id"), str) or not str(fields["id"]).strip():
                raise _FrameSyntaxError(
                    MissionFaultCode.MALFORMED_DIRECTIVE, "#PLOT requires string 'id'"
                )
            if not isinstance(fields.get("name"), str) or not str(fields["name"]).strip():
                raise _FrameSyntaxError(
                    MissionFaultCode.MALFORMED_DIRECTIVE, "#PLOT requires string 'name'"
                )
            if "area_mu" in fields:
                area = fields["area_mu"]
                if not isinstance(area, (int, float)) or float(area) <= 0:
                    raise _FrameSyntaxError(
                        MissionFaultCode.MALFORMED_DIRECTIVE, "#PLOT 'area_mu' must be > 0"
                    )
        elif kind == DirectiveKind.NOTE:
            if not isinstance(fields.get("text"), str):
                raise _FrameSyntaxError(
                    MissionFaultCode.MALFORMED_DIRECTIVE, "#NOTE requires string 'text'"
                )
        elif kind == DirectiveKind.ENTER:
            if not isinstance(fields.get("gate"), list):
                raise _FrameSyntaxError(
                    MissionFaultCode.MALFORMED_DIRECTIVE, "@ENTER requires coordinate 'gate'"
                )
        elif kind == DirectiveKind.UTURN:
            if not isinstance(fields.get("pivot"), list):
                raise _FrameSyntaxError(
                    MissionFaultCode.MALFORMED_DIRECTIVE, "@UTURN requires coordinate 'pivot'"
                )
        elif kind == DirectiveKind.RETURN:
            if not isinstance(fields.get("dock"), list):
                raise _FrameSyntaxError(
                    MissionFaultCode.MALFORMED_DIRECTIVE, "@RETURN requires coordinate 'dock'"
                )
        _ = polygon

"""Incremental character-by-character Geo-Command lexical state machine."""

from __future__ import annotations

from enum import IntEnum
import re

from agri_prescribe_fsm.geo_directive_lexer.contracts import (
    LexBatch,
    LexError,
    LexErrorCode,
    LexerConfig,
    LexToken,
    TokenKind,
)
from agri_prescribe_fsm.utf8_field_decoder.contracts import DecodedChunk

_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")
_VALID_NUM_RE = re.compile(
    r"^[+-]?(?:\d(?:_?\d)*(?:\.\d(?:_?\d)*)?)(?:[eE][+-]?\d(?:_?\d)*)?$"
)


class _ScanState(IntEnum):
    READY = 0
    DIRECTIVE = 1
    IDENT = 2
    SIGN_PENDING = 3
    NUMBER = 4
    STRING = 5
    STRING_ESC = 6
    STRING_UNI = 7
    SLASH_PENDING = 8
    LINE_COMMENT = 9
    BLOCK_COMMENT = 10
    BLOCK_STAR = 11
    BLOCK_SLASH = 12
    RESYNC_SEMI = 13


class IncrementalGeoDirectiveLexer:
    """Zero-lookahead incremental lexer guaranteeing chunk-split token equivalence."""

    def __init__(self, config: LexerConfig | None = None) -> None:
        self._config = config or LexerConfig()
        self._config.validate()
        self.reset()

    def reset(self) -> None:
        self._state = _ScanState.READY
        self._char_offset = 0
        self._line = 1
        self._col = 1
        self._tok_start = 0
        self._tok_line = 1
        self._tok_col = 1
        self._raw_buf: list[str] = []
        self._val_buf: list[str] = []
        self._uni_buf: list[str] = []
        self._bracket_stack: list[tuple[str, int, int, int]] = []
        self._comment_depth = 0
        self._comment_start = (0, 1, 1)
        self._eof_emitted = False
        self._active_events: list[LexToken | LexError] | None = None

    def feed_chunk(self, chunk: DecodedChunk, *, eof: bool = False) -> LexBatch:
        return self.feed_text(chunk.text, eof=eof)

    def feed_text(self, text: str, *, eof: bool = False) -> LexBatch:
        tokens: list[LexToken] = []
        errors: list[LexError] = []
        events: list[LexToken | LexError] = []
        self._active_events = events
        for ch in text:
            idx = self._char_offset
            line = self._line
            col = self._col
            self._char_offset += 1
            if ch == "\n":
                self._line += 1
                self._col = 1
            else:
                self._col += 1
            self._step_char(ch, idx, line, col, tokens, errors)

        if eof:
            self._finalize_eof(tokens, errors)

        self._active_events = None
        return LexBatch(
            tokens=tuple(tokens),
            errors=tuple(errors),
            nesting_depth=len(self._bracket_stack),
            comment_depth=self._comment_depth,
            resyncing=self._state == _ScanState.RESYNC_SEMI,
            stream_events=tuple(events),
        )

    def _push_token(self, tokens: list[LexToken], token: LexToken) -> None:
        list.append(tokens, token)
        if self._active_events is not None:
            self._active_events.append(token)

    def _push_error(self, errors: list[LexError], error: LexError) -> None:
        list.append(errors, error)
        if self._active_events is not None:
            self._active_events.append(error)

    def finish(self) -> LexBatch:
        return self.feed_text("", eof=True)

    def _begin_token(self, state: _ScanState, ch: str, idx: int, line: int, col: int) -> None:
        self._state = state
        self._tok_start = idx
        self._tok_line = line
        self._tok_col = col
        self._raw_buf = [ch]
        self._val_buf = []

    def _check_len(
        self, end_idx: int, errors: list[LexError]
    ) -> bool:
        if len(self._raw_buf) <= self._config.max_token_chars:
            return True
        self._push_error(errors, 
            LexError(
                code=LexErrorCode.TOKEN_TOO_LONG,
                message=f"Token exceeded max_token_chars={self._config.max_token_chars}",
                char_start=self._tok_start,
                char_end=end_idx,
                line=self._tok_line,
                col=self._tok_col,
                raw_excerpt="".join(self._raw_buf[:48]),
            )
        )
        self._raw_buf.clear()
        self._val_buf.clear()
        self._uni_buf.clear()
        self._state = _ScanState.RESYNC_SEMI
        return False

    def _step_char(
        self,
        ch: str,
        idx: int,
        line: int,
        col: int,
        tokens: list[LexToken],
        errors: list[LexError],
    ) -> None:
        while True:
            st = self._state
            if st == _ScanState.READY:
                self._step_ready(ch, idx, line, col, tokens, errors)
                return

            if st == _ScanState.RESYNC_SEMI:
                if ch == ";":
                    self._bracket_stack.clear()
                    self._push_token(tokens, 
                        LexToken(TokenKind.SEMICOLON, ";", ";", idx, idx + 1, line, col)
                    )
                    self._state = _ScanState.READY
                return

            if st == _ScanState.DIRECTIVE:
                if ch.isalnum() or ch == "_":
                    self._raw_buf.append(ch)
                    self._check_len(idx + 1, errors)
                    return
                self._emit_directive(idx, tokens, errors)
                self._state = _ScanState.READY
                continue

            if st == _ScanState.IDENT:
                if ch.isalnum() or ch in ("_", "-"):
                    self._raw_buf.append(ch)
                    self._check_len(idx + 1, errors)
                    return
                self._emit_ident(idx, tokens)
                self._state = _ScanState.READY
                continue

            if st == _ScanState.SIGN_PENDING:
                if ch.isdigit():
                    self._raw_buf.append(ch)
                    self._state = _ScanState.NUMBER
                    return
                raw = "".join(self._raw_buf)
                self._raw_buf.clear()
                self._push_error(errors, 
                    LexError(
                        code=LexErrorCode.UNEXPECTED_CHAR,
                        message=f"Stray sign {raw!r} not followed by digit",
                        char_start=self._tok_start,
                        char_end=idx,
                        line=self._tok_line,
                        col=self._tok_col,
                        raw_excerpt=raw,
                    )
                )
                self._state = _ScanState.READY
                continue

            if st == _ScanState.NUMBER:
                prev = self._raw_buf[-1]
                if ch.isdigit() or ch in (".", "_", "e", "E"):
                    self._raw_buf.append(ch)
                    self._check_len(idx + 1, errors)
                    return
                if ch in ("+", "-") and prev in ("e", "E"):
                    self._raw_buf.append(ch)
                    self._check_len(idx + 1, errors)
                    return
                self._emit_number(idx, tokens, errors)
                self._state = _ScanState.READY
                continue

            if st == _ScanState.STRING:
                self._raw_buf.append(ch)
                if not self._check_len(idx + 1, errors):
                    return
                if ch == '"':
                    raw = "".join(self._raw_buf)
                    val = "".join(self._val_buf)
                    self._raw_buf.clear()
                    self._val_buf.clear()
                    self._push_token(tokens, 
                        LexToken(
                            TokenKind.STRING,
                            val,
                            raw,
                            self._tok_start,
                            idx + 1,
                            self._tok_line,
                            self._tok_col,
                        )
                    )
                    self._state = _ScanState.READY
                    return
                if ch == "\\":
                    self._state = _ScanState.STRING_ESC
                    return
                self._val_buf.append(ch)
                return

            if st == _ScanState.STRING_ESC:
                self._raw_buf.append(ch)
                if not self._check_len(idx + 1, errors):
                    return
                esc_map = {'"': '"', "\\": "\\", "/": "/", "n": "\n", "t": "\t", "r": "\r"}
                if ch in esc_map:
                    self._val_buf.append(esc_map[ch])
                    self._state = _ScanState.STRING
                    return
                if ch == "u":
                    self._uni_buf = []
                    self._state = _ScanState.STRING_UNI
                    return
                self._push_error(errors, 
                    LexError(
                        code=LexErrorCode.INVALID_ESCAPE,
                        message=f"Unsupported escape sequence \\{ch}",
                        char_start=idx - 1,
                        char_end=idx + 1,
                        line=line,
                        col=max(1, col - 1),
                        raw_excerpt=f"\\{ch}",
                    )
                )
                self._val_buf.append(ch)
                self._state = _ScanState.STRING
                return

            if st == _ScanState.STRING_UNI:
                self._raw_buf.append(ch)
                if not self._check_len(idx + 1, errors):
                    return
                if ch in _HEX_DIGITS:
                    self._uni_buf.append(ch)
                    if len(self._uni_buf) == 4:
                        codepoint = int("".join(self._uni_buf), 16)
                        self._uni_buf.clear()
                        self._val_buf.append(chr(codepoint))
                        self._state = _ScanState.STRING
                    return
                bad = "".join(self._uni_buf) + ch
                self._uni_buf.clear()
                self._push_error(errors, 
                    LexError(
                        code=LexErrorCode.INVALID_ESCAPE,
                        message=f"Malformed unicode escape \\u{bad}",
                        char_start=max(0, idx - len(bad)),
                        char_end=idx + 1,
                        line=line,
                        col=col,
                        raw_excerpt=f"\\u{bad}",
                    )
                )
                self._state = _ScanState.STRING
                if ch == '"':
                    raw = "".join(self._raw_buf)
                    val = "".join(self._val_buf)
                    self._raw_buf.clear()
                    self._val_buf.clear()
                    self._push_token(tokens, 
                        LexToken(
                            TokenKind.STRING,
                            val,
                            raw,
                            self._tok_start,
                            idx + 1,
                            self._tok_line,
                            self._tok_col,
                        )
                    )
                    self._state = _ScanState.READY
                return

            if st == _ScanState.SLASH_PENDING:
                if ch == "/":
                    self._state = _ScanState.LINE_COMMENT
                    return
                if ch == "*":
                    self._comment_depth = 1
                    self._comment_start = (self._tok_start, self._tok_line, self._tok_col)
                    self._state = _ScanState.BLOCK_COMMENT
                    return
                self._push_error(errors, 
                    LexError(
                        code=LexErrorCode.UNEXPECTED_CHAR,
                        message="Unexpected '/' outside comment",
                        char_start=self._tok_start,
                        char_end=idx,
                        line=self._tok_line,
                        col=self._tok_col,
                        raw_excerpt="/",
                    )
                )
                self._state = _ScanState.READY
                continue

            if st == _ScanState.LINE_COMMENT:
                if ch == "\n":
                    self._state = _ScanState.READY
                return

            if st == _ScanState.BLOCK_COMMENT:
                if ch == "*":
                    self._state = _ScanState.BLOCK_STAR
                elif ch == "/":
                    self._state = _ScanState.BLOCK_SLASH
                return

            if st == _ScanState.BLOCK_STAR:
                if ch == "/":
                    self._comment_depth -= 1
                    self._state = (
                        _ScanState.READY if self._comment_depth <= 0 else _ScanState.BLOCK_COMMENT
                    )
                elif ch != "*":
                    self._state = _ScanState.BLOCK_COMMENT
                return

            if st == _ScanState.BLOCK_SLASH:
                if ch == "*":
                    self._comment_depth += 1
                    if self._comment_depth > self._config.max_comment_depth:
                        self._push_error(errors, 
                            LexError(
                                code=LexErrorCode.COMMENT_DEPTH_EXCEEDED,
                                message=(
                                    f"Nested block comment depth exceeded "
                                    f"{self._config.max_comment_depth}"
                                ),
                                char_start=idx - 1,
                                char_end=idx + 1,
                                line=line,
                                col=max(1, col - 1),
                                raw_excerpt="/*",
                            )
                        )
                    self._state = _ScanState.BLOCK_COMMENT
                elif ch != "/":
                    self._state = _ScanState.BLOCK_COMMENT
                return

    def _step_ready(
        self,
        ch: str,
        idx: int,
        line: int,
        col: int,
        tokens: list[LexToken],
        errors: list[LexError],
    ) -> None:
        if ch in " \t\r\n":
            return
        if ch in ("#", "@"):
            self._begin_token(_ScanState.DIRECTIVE, ch, idx, line, col)
            return
        if ch == '"':
            self._begin_token(_ScanState.STRING, ch, idx, line, col)
            return
        if ch == "/":
            self._tok_start = idx
            self._tok_line = line
            self._tok_col = col
            self._state = _ScanState.SLASH_PENDING
            return
        if ch in ("-", "+"):
            self._begin_token(_ScanState.SIGN_PENDING, ch, idx, line, col)
            return
        if ch.isdigit():
            self._begin_token(_ScanState.NUMBER, ch, idx, line, col)
            return
        if ch.isalpha() or ch == "_":
            self._begin_token(_ScanState.IDENT, ch, idx, line, col)
            return
        if ch in ("(", "["):
            self._bracket_stack.append((ch, idx, line, col))
            if len(self._bracket_stack) > self._config.max_nesting_depth:
                self._push_error(errors, 
                    LexError(
                        code=LexErrorCode.NESTING_DEPTH_EXCEEDED,
                        message=(
                            f"Bracket nesting depth exceeded {self._config.max_nesting_depth}"
                        ),
                        char_start=idx,
                        char_end=idx + 1,
                        line=line,
                        col=col,
                        raw_excerpt=ch,
                    )
                )
                self._state = _ScanState.RESYNC_SEMI
                return
            kind = TokenKind.LPAREN if ch == "(" else TokenKind.LBRACKET
            self._push_token(tokens, LexToken(kind, ch, ch, idx, idx + 1, line, col))
            return
        if ch in (")", "]"):
            expected_open = "(" if ch == ")" else "["
            if not self._bracket_stack or self._bracket_stack[-1][0] != expected_open:
                self._push_error(errors, 
                    LexError(
                        code=LexErrorCode.UNBALANCED_CLOSER,
                        message=f"Unbalanced closing delimiter {ch!r}",
                        char_start=idx,
                        char_end=idx + 1,
                        line=line,
                        col=col,
                        raw_excerpt=ch,
                    )
                )
            else:
                self._bracket_stack.pop()
            kind = TokenKind.RPAREN if ch == ")" else TokenKind.RBRACKET
            self._push_token(tokens, LexToken(kind, ch, ch, idx, idx + 1, line, col))
            return
        single_map = {
            ":": TokenKind.COLON,
            ",": TokenKind.COMMA,
            "=": TokenKind.EQUALS,
            ";": TokenKind.SEMICOLON,
        }
        if ch in single_map:
            if ch == ";" and self._bracket_stack:
                opener, o_idx, o_line, o_col = self._bracket_stack[-1]
                self._push_error(errors, 
                    LexError(
                        code=LexErrorCode.UNBALANCED_CLOSER,
                        message=f"Unclosed {opener!r} before directive terminator ';'",
                        char_start=o_idx,
                        char_end=idx,
                        line=o_line,
                        col=o_col,
                        raw_excerpt=opener,
                    )
                )
                self._bracket_stack.clear()
            self._push_token(tokens, LexToken(single_map[ch], ch, ch, idx, idx + 1, line, col))
            return
        self._push_error(errors, 
            LexError(
                code=LexErrorCode.UNEXPECTED_CHAR,
                message=f"Unexpected character {ch!r} in Geo-Command stream",
                char_start=idx,
                char_end=idx + 1,
                line=line,
                col=col,
                raw_excerpt=ch,
            )
        )

    def _emit_directive(
        self, end_idx: int, tokens: list[LexToken], errors: list[LexError]
    ) -> None:
        raw = "".join(self._raw_buf)
        self._raw_buf.clear()
        if len(raw) < 2:
            self._push_error(errors, 
                LexError(
                    code=LexErrorCode.UNEXPECTED_CHAR,
                    message=f"Bare directive prefix {raw!r} missing command name",
                    char_start=self._tok_start,
                    char_end=end_idx,
                    line=self._tok_line,
                    col=self._tok_col,
                    raw_excerpt=raw,
                )
            )
            return
        self._push_token(tokens, 
            LexToken(
                TokenKind.DIRECTIVE,
                raw.upper(),
                raw,
                self._tok_start,
                end_idx,
                self._tok_line,
                self._tok_col,
            )
        )

    def _emit_ident(self, end_idx: int, tokens: list[LexToken]) -> None:
        raw = "".join(self._raw_buf)
        self._raw_buf.clear()
        low = raw.lower()
        if low in ("true", "false"):
            self._push_token(tokens, 
                LexToken(
                    TokenKind.BOOL,
                    low == "true",
                    raw,
                    self._tok_start,
                    end_idx,
                    self._tok_line,
                    self._tok_col,
                )
            )
            return
        self._push_token(tokens, 
            LexToken(
                TokenKind.IDENT,
                raw,
                raw,
                self._tok_start,
                end_idx,
                self._tok_line,
                self._tok_col,
            )
        )

    def _emit_number(
        self, end_idx: int, tokens: list[LexToken], errors: list[LexError]
    ) -> None:
        raw = "".join(self._raw_buf)
        self._raw_buf.clear()
        if not _VALID_NUM_RE.match(raw):
            self._push_error(errors, 
                LexError(
                    code=LexErrorCode.INVALID_NUMBER,
                    message=f"Malformed numeric literal {raw!r}",
                    char_start=self._tok_start,
                    char_end=end_idx,
                    line=self._tok_line,
                    col=self._tok_col,
                    raw_excerpt=raw,
                )
            )
            return
        clean = raw.replace("_", "")
        value: int | float = (
            float(clean) if ("." in clean or "e" in clean or "E" in clean) else int(clean)
        )
        self._push_token(tokens, 
            LexToken(
                TokenKind.NUMBER,
                value,
                raw,
                self._tok_start,
                end_idx,
                self._tok_line,
                self._tok_col,
            )
        )

    def _finalize_eof(
        self, tokens: list[LexToken], errors: list[LexError]
    ) -> None:
        if self._eof_emitted:
            return
        end_idx = self._char_offset
        if self._state == _ScanState.DIRECTIVE:
            self._emit_directive(end_idx, tokens, errors)
        elif self._state == _ScanState.IDENT:
            self._emit_ident(end_idx, tokens)
        elif self._state == _ScanState.NUMBER:
            self._emit_number(end_idx, tokens, errors)
        elif self._state == _ScanState.SIGN_PENDING:
            raw = "".join(self._raw_buf)
            self._raw_buf.clear()
            self._push_error(errors, 
                LexError(
                    code=LexErrorCode.UNEXPECTED_CHAR,
                    message=f"Trailing sign {raw!r} at EOF",
                    char_start=self._tok_start,
                    char_end=end_idx,
                    line=self._tok_line,
                    col=self._tok_col,
                    raw_excerpt=raw,
                )
            )
        elif self._state in (_ScanState.STRING, _ScanState.STRING_ESC, _ScanState.STRING_UNI):
            raw = "".join(self._raw_buf[:64])
            self._raw_buf.clear()
            self._val_buf.clear()
            self._uni_buf.clear()
            self._push_error(errors, 
                LexError(
                    code=LexErrorCode.UNCLOSED_STRING,
                    message="Unterminated string literal at EOF",
                    char_start=self._tok_start,
                    char_end=end_idx,
                    line=self._tok_line,
                    col=self._tok_col,
                    raw_excerpt=raw,
                )
            )
        elif self._state in (_ScanState.BLOCK_COMMENT, _ScanState.BLOCK_STAR, _ScanState.BLOCK_SLASH):
            c_idx, c_line, c_col = self._comment_start
            self._push_error(errors, 
                LexError(
                    code=LexErrorCode.UNCLOSED_BLOCK_COMMENT,
                    message=f"Unclosed block comment (depth={self._comment_depth}) at EOF",
                    char_start=c_idx,
                    char_end=end_idx,
                    line=c_line,
                    col=c_col,
                    raw_excerpt="/*",
                )
            )
            self._comment_depth = 0
        elif self._state == _ScanState.SLASH_PENDING:
            self._push_error(errors, 
                LexError(
                    code=LexErrorCode.UNEXPECTED_CHAR,
                    message="Trailing '/' at EOF",
                    char_start=self._tok_start,
                    char_end=end_idx,
                    line=self._tok_line,
                    col=self._tok_col,
                    raw_excerpt="/",
                )
            )

        if self._bracket_stack:
            opener, o_idx, o_line, o_col = self._bracket_stack[-1]
            self._push_error(errors, 
                LexError(
                    code=LexErrorCode.UNBALANCED_CLOSER,
                    message=f"Unclosed delimiter {opener!r} at EOF",
                    char_start=o_idx,
                    char_end=end_idx,
                    line=o_line,
                    col=o_col,
                    raw_excerpt=opener,
                )
            )
            self._bracket_stack.clear()

        self._state = _ScanState.READY
        self._eof_emitted = True
        self._push_token(tokens, 
            LexToken(TokenKind.EOF, None, "", end_idx, end_idx, self._line, self._col)
        )

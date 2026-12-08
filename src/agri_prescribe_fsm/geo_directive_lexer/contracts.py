"""Contracts for the incremental Geo-Command lexical scanner."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any


class TokenKind(str, Enum):
    """Lexical token kinds emitted by the Geo-Command scanner."""

    DIRECTIVE = "DIRECTIVE"
    IDENT = "IDENT"
    STRING = "STRING"
    NUMBER = "NUMBER"
    BOOL = "BOOL"
    LPAREN = "LPAREN"
    RPAREN = "RPAREN"
    LBRACKET = "LBRACKET"
    RBRACKET = "RBRACKET"
    COLON = "COLON"
    COMMA = "COMMA"
    EQUALS = "EQUALS"
    SEMICOLON = "SEMICOLON"
    EOF = "EOF"


class LexErrorCode(str, Enum):
    """Structured lexical error codes for malformed or truncated streams."""

    UNCLOSED_STRING = "UNCLOSED_STRING"
    UNCLOSED_BLOCK_COMMENT = "UNCLOSED_BLOCK_COMMENT"
    INVALID_ESCAPE = "INVALID_ESCAPE"
    INVALID_NUMBER = "INVALID_NUMBER"
    NESTING_DEPTH_EXCEEDED = "NESTING_DEPTH_EXCEEDED"
    COMMENT_DEPTH_EXCEEDED = "COMMENT_DEPTH_EXCEEDED"
    TOKEN_TOO_LONG = "TOKEN_TOO_LONG"
    UNEXPECTED_CHAR = "UNEXPECTED_CHAR"
    UNBALANCED_CLOSER = "UNBALANCED_CLOSER"


@dataclass(frozen=True)
class LexerConfig:
    """Resource and nesting safety limits for incremental tokenization."""

    max_token_chars: int = 4096
    max_nesting_depth: int = 12
    max_comment_depth: int = 8

    def validate(self) -> None:
        if self.max_token_chars < 32:
            raise ValueError("max_token_chars must be >= 32")
        if self.max_nesting_depth < 2:
            raise ValueError("max_nesting_depth must be >= 2")
        if self.max_comment_depth < 1:
            raise ValueError("max_comment_depth must be >= 1")


@dataclass(frozen=True)
class LexToken:
    """Single lexical token with exact character span in the decoded stream."""

    kind: TokenKind
    value: Any
    raw: str
    char_start: int
    char_end: int
    line: int
    col: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "value": self.value,
            "raw": self.raw,
            "char_start": self.char_start,
            "char_end": self.char_end,
            "line": self.line,
            "col": self.col,
        }


@dataclass(frozen=True)
class LexError:
    """Structured lexical fault preserving exact source coordinates."""

    code: LexErrorCode
    message: str
    char_start: int
    char_end: int
    line: int
    col: int
    raw_excerpt: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code.value,
            "message": self.message,
            "char_start": self.char_start,
            "char_end": self.char_end,
            "line": self.line,
            "col": self.col,
            "raw_excerpt": self.raw_excerpt,
        }


@dataclass(frozen=True)
class LexBatch:
    """Incremental lexer output produced for one decoded chunk or EOF flush."""

    tokens: tuple[LexToken, ...]
    errors: tuple[LexError, ...]
    nesting_depth: int
    comment_depth: int
    resyncing: bool
    stream_events: tuple[LexToken | LexError, ...] = ()

"""Contracts for incremental UTF-8 field decoding, BOM handling, and error diagnostics."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any


class EncodingIssueKind(str, Enum):
    """Classification of encoding anomalies encountered during incremental decoding."""

    BOM_STRIPPED = "BOM_STRIPPED"
    INVALID_UTF8_BYTE = "INVALID_UTF8_BYTE"
    OVERLONG_UTF8 = "OVERLONG_UTF8"
    SURROGATE_CODEPOINT = "SURROGATE_CODEPOINT"
    GB18030_FALLBACK = "GB18030_FALLBACK"
    TRUNCATED_MULTIBYTE_EOF = "TRUNCATED_MULTIBYTE_EOF"


@dataclass(frozen=True)
class DecoderConfig:
    """Configuration flags for the byte-level incremental UTF-8 decoder."""

    strip_leading_bom: bool = True
    enable_gb18030_fallback: bool = True


@dataclass(frozen=True)
class EncodingDiagnostic:
    """Structured record emitted when decoding strips a BOM or recovers invalid bytes."""

    kind: EncodingIssueKind
    byte_offset: int
    char_offset: int
    line: int
    col: int
    raw_hex: str
    recovered_text: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "byte_offset": self.byte_offset,
            "char_offset": self.char_offset,
            "line": self.line,
            "col": self.col,
            "raw_hex": self.raw_hex,
            "recovered_text": self.recovered_text,
        }


@dataclass(frozen=True)
class DecodedChunk:
    """Result of feeding a raw byte slice through the incremental field decoder."""

    text: str
    start_char_offset: int
    end_char_offset: int
    start_byte_offset: int
    end_byte_offset: int
    start_line: int
    start_col: int
    end_line: int
    end_col: int
    diagnostics: tuple[EncodingDiagnostic, ...]
    bom_stripped: bool
    pending_bytes: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "start_char_offset": self.start_char_offset,
            "end_char_offset": self.end_char_offset,
            "start_byte_offset": self.start_byte_offset,
            "end_byte_offset": self.end_byte_offset,
            "start_line": self.start_line,
            "start_col": self.start_col,
            "end_line": self.end_line,
            "end_col": self.end_col,
            "diagnostics": [d.to_dict() for d in self.diagnostics],
            "bom_stripped": self.bom_stripped,
            "pending_bytes": self.pending_bytes,
        }


@dataclass(frozen=True)
class DecoderSnapshot:
    """Serializable diagnostic state of an incremental decoder instance."""

    byte_offset: int
    char_offset: int
    line: int
    col: int
    bom_checked: bool
    bom_stripped: bool
    pending_utf8_len: int
    pending_fallback_len: int
    diagnostic_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "byte_offset": self.byte_offset,
            "char_offset": self.char_offset,
            "line": self.line,
            "col": self.col,
            "bom_checked": self.bom_checked,
            "bom_stripped": self.bom_stripped,
            "pending_utf8_len": self.pending_utf8_len,
            "pending_fallback_len": self.pending_fallback_len,
            "diagnostic_count": self.diagnostic_count,
        }

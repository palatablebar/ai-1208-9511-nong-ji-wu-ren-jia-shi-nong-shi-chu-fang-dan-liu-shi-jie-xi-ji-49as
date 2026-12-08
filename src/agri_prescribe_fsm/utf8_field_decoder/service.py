"""Chunk-split-invariant byte-level UTF-8 decoder with BOM strip and GB18030 fallback."""

from __future__ import annotations

from agri_prescribe_fsm.utf8_field_decoder.contracts import (
    DecodedChunk,
    DecoderConfig,
    DecoderSnapshot,
    EncodingDiagnostic,
    EncodingIssueKind,
)

_UTF8_BOM = (0xEF, 0xBB, 0xBF)


def _utf8_expected_len(lead: int) -> int:
    if 0xC2 <= lead <= 0xDF:
        return 2
    if 0xE0 <= lead <= 0xEF:
        return 3
    if 0xF0 <= lead <= 0xF4:
        return 4
    return 0


def _valid_second_byte(lead: int, second: int) -> tuple[bool, EncodingIssueKind]:
    if lead == 0xE0:
        if 0xA0 <= second <= 0xBF:
            return True, EncodingIssueKind.INVALID_UTF8_BYTE
        if 0x80 <= second <= 0x9F:
            return False, EncodingIssueKind.OVERLONG_UTF8
        return False, EncodingIssueKind.INVALID_UTF8_BYTE
    if lead == 0xED:
        if 0x80 <= second <= 0x9F:
            return True, EncodingIssueKind.INVALID_UTF8_BYTE
        if 0xA0 <= second <= 0xBF:
            return False, EncodingIssueKind.SURROGATE_CODEPOINT
        return False, EncodingIssueKind.INVALID_UTF8_BYTE
    if lead == 0xF0:
        if 0x90 <= second <= 0xBF:
            return True, EncodingIssueKind.INVALID_UTF8_BYTE
        if 0x80 <= second <= 0x8F:
            return False, EncodingIssueKind.OVERLONG_UTF8
        return False, EncodingIssueKind.INVALID_UTF8_BYTE
    if lead == 0xF4:
        if 0x80 <= second <= 0x8F:
            return True, EncodingIssueKind.INVALID_UTF8_BYTE
        return False, EncodingIssueKind.INVALID_UTF8_BYTE
    if 0x80 <= second <= 0xBF:
        return True, EncodingIssueKind.INVALID_UTF8_BYTE
    return False, EncodingIssueKind.INVALID_UTF8_BYTE


def _try_gb18030_pair(first: int, second: int) -> str | None:
    if not (0x81 <= first <= 0xFE):
        return None
    if not (0x40 <= second <= 0xFE and second != 0x7F):
        return None
    try:
        decoded = bytes((first, second)).decode("gb18030")
    except UnicodeDecodeError:
        return None
    if len(decoded) == 1 and decoded != "\ufffd":
        return decoded
    return None


class IncrementalUtf8FieldDecoder:
    """Deterministic byte-by-byte UTF-8 transducer preserving exact char/line offsets."""

    def __init__(self, config: DecoderConfig | None = None) -> None:
        self._config = config or DecoderConfig()
        self.reset()

    def reset(self) -> None:
        self._byte_offset = 0
        self._char_offset = 0
        self._line = 1
        self._col = 1
        self._bom_phase = self._config.strip_leading_bom
        self._bom_buf: list[tuple[int, int]] = []
        self._bom_stripped = False
        self._utf8_buf = bytearray()
        self._utf8_expected = 0
        self._utf8_start_byte = 0
        self._fb_buf = bytearray()
        self._fb_start_byte = 0
        self._diagnostic_count = 0

    def snapshot(self) -> DecoderSnapshot:
        return DecoderSnapshot(
            byte_offset=self._byte_offset,
            char_offset=self._char_offset,
            line=self._line,
            col=self._col,
            bom_checked=not self._bom_phase,
            bom_stripped=self._bom_stripped,
            pending_utf8_len=len(self._utf8_buf) + len(self._bom_buf),
            pending_fallback_len=len(self._fb_buf),
            diagnostic_count=self._diagnostic_count,
        )

    def feed(self, data: bytes, *, eof: bool = False) -> DecodedChunk:
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError("data must be bytes-like")
        start_char = self._char_offset
        start_byte = self._byte_offset
        start_line = self._line
        start_col = self._col
        chars: list[str] = []
        diagnostics: list[EncodingDiagnostic] = []
        bom_stripped_here = False

        if (
            not self._bom_phase
            and not self._utf8_buf
            and not self._fb_buf
            and isinstance(data, (bytes, bytearray))
            and data.isascii()
        ):
            raw_len = len(data)
            if raw_len:
                ascii_text = data.decode("ascii")
                self._byte_offset += raw_len
                self._char_offset += raw_len
                nl_count = ascii_text.count("\n")
                if nl_count:
                    self._line += nl_count
                    self._col = raw_len - ascii_text.rfind("\n")
                else:
                    self._col += raw_len
                chars.append(ascii_text)
        else:
            for raw_byte in data:
                byte_pos = self._byte_offset
                self._byte_offset += 1
                if self._bom_phase:
                    bom_stripped_here = self._step_bom(
                        raw_byte, byte_pos, chars, diagnostics
                    ) or bom_stripped_here
                else:
                    self._step_content_byte(raw_byte, byte_pos, chars, diagnostics)

        if eof:
            self._flush_eof(chars, diagnostics)

        pending = len(self._bom_buf) + len(self._utf8_buf) + len(self._fb_buf)
        return DecodedChunk(
            text="".join(chars),
            start_char_offset=start_char,
            end_char_offset=self._char_offset,
            start_byte_offset=start_byte,
            end_byte_offset=self._byte_offset,
            start_line=start_line,
            start_col=start_col,
            end_line=self._line,
            end_col=self._col,
            diagnostics=tuple(diagnostics),
            bom_stripped=bom_stripped_here,
            pending_bytes=pending,
        )

    def flush(self) -> DecodedChunk:
        return self.feed(b"", eof=True)

    def _emit_char(self, ch: str, chars: list[str]) -> None:
        chars.append(ch)
        self._char_offset += 1
        if ch == "\n":
            self._line += 1
            self._col = 1
        else:
            self._col += 1

    def _record_diag(
        self,
        kind: EncodingIssueKind,
        byte_pos: int,
        raw: bytes,
        recovered: str,
        diagnostics: list[EncodingDiagnostic],
    ) -> None:
        self._diagnostic_count += 1
        diagnostics.append(
            EncodingDiagnostic(
                kind=kind,
                byte_offset=byte_pos,
                char_offset=self._char_offset,
                line=self._line,
                col=self._col,
                raw_hex=raw.hex(),
                recovered_text=recovered,
            )
        )

    def _step_bom(
        self,
        byte_val: int,
        byte_pos: int,
        chars: list[str],
        diagnostics: list[EncodingDiagnostic],
    ) -> bool:
        idx = len(self._bom_buf)
        if byte_val == _UTF8_BOM[idx]:
            self._bom_buf.append((byte_val, byte_pos))
            if len(self._bom_buf) == 3:
                self._bom_phase = False
                self._bom_stripped = True
                self._bom_buf.clear()
                self._record_diag(
                    EncodingIssueKind.BOM_STRIPPED,
                    0,
                    b"\xef\xbb\xbf",
                    "",
                    diagnostics,
                )
                return True
            return False

        self._bom_phase = False
        buffered = list(self._bom_buf)
        self._bom_buf.clear()
        for prev_byte, prev_pos in buffered:
            self._step_content_byte(prev_byte, prev_pos, chars, diagnostics)
        self._step_content_byte(byte_val, byte_pos, chars, diagnostics)
        return False

    def _step_content_byte(
        self,
        byte_val: int,
        byte_pos: int,
        chars: list[str],
        diagnostics: list[EncodingDiagnostic],
    ) -> None:
        while True:
            if self._utf8_buf:
                cur_len = len(self._utf8_buf)
                lead = self._utf8_buf[0]
                if cur_len == 1:
                    ok, err_kind = _valid_second_byte(lead, byte_val)
                else:
                    ok = 0x80 <= byte_val <= 0xBF
                    err_kind = EncodingIssueKind.INVALID_UTF8_BYTE

                if ok:
                    self._utf8_buf.append(byte_val)
                    if len(self._utf8_buf) == self._utf8_expected:
                        decoded = bytes(self._utf8_buf).decode("utf-8")
                        self._utf8_buf.clear()
                        self._utf8_expected = 0
                        self._emit_char(decoded, chars)
                    return

                if (
                    cur_len == 1
                    and self._config.enable_gb18030_fallback
                    and err_kind == EncodingIssueKind.INVALID_UTF8_BYTE
                ):
                    gb_char = _try_gb18030_pair(lead, byte_val)
                    if gb_char is not None:
                        pair = bytes((lead, byte_val))
                        start_b = self._utf8_start_byte
                        self._utf8_buf.clear()
                        self._utf8_expected = 0
                        self._record_diag(
                            EncodingIssueKind.GB18030_FALLBACK,
                            start_b,
                            pair,
                            gb_char,
                            diagnostics,
                        )
                        self._emit_char(gb_char, chars)
                        return

                bad_raw = bytes(self._utf8_buf)
                start_b = self._utf8_start_byte
                self._utf8_buf.clear()
                self._utf8_expected = 0
                self._record_diag(err_kind, start_b, bad_raw, "\ufffd", diagnostics)
                self._emit_char("\ufffd", chars)
                continue

            if self._fb_buf:
                lead = self._fb_buf[0]
                start_b = self._fb_start_byte
                self._fb_buf.clear()
                gb_char = _try_gb18030_pair(lead, byte_val)
                if gb_char is not None:
                    self._record_diag(
                        EncodingIssueKind.GB18030_FALLBACK,
                        start_b,
                        bytes((lead, byte_val)),
                        gb_char,
                        diagnostics,
                    )
                    self._emit_char(gb_char, chars)
                    return
                self._record_diag(
                    EncodingIssueKind.INVALID_UTF8_BYTE,
                    start_b,
                    bytes((lead,)),
                    "\ufffd",
                    diagnostics,
                )
                self._emit_char("\ufffd", chars)
                continue

            if byte_val < 0x80:
                self._emit_char(chr(byte_val), chars)
                return

            expected = _utf8_expected_len(byte_val)
            if expected > 0:
                self._utf8_buf.append(byte_val)
                self._utf8_expected = expected
                self._utf8_start_byte = byte_pos
                return

            if self._config.enable_gb18030_fallback and 0x81 <= byte_val <= 0xFE:
                self._fb_buf.append(byte_val)
                self._fb_start_byte = byte_pos
                return

            issue = (
                EncodingIssueKind.OVERLONG_UTF8
                if byte_val in (0xC0, 0xC1)
                else EncodingIssueKind.INVALID_UTF8_BYTE
            )
            self._record_diag(issue, byte_pos, bytes((byte_val,)), "\ufffd", diagnostics)
            self._emit_char("\ufffd", chars)
            return

    def _flush_eof(
        self, chars: list[str], diagnostics: list[EncodingDiagnostic]
    ) -> None:
        if self._bom_buf:
            self._bom_phase = False
            buffered = list(self._bom_buf)
            self._bom_buf.clear()
            for prev_byte, prev_pos in buffered:
                self._step_content_byte(prev_byte, prev_pos, chars, diagnostics)
        if self._utf8_buf:
            raw = bytes(self._utf8_buf)
            start_b = self._utf8_start_byte
            self._utf8_buf.clear()
            self._utf8_expected = 0
            self._record_diag(
                EncodingIssueKind.TRUNCATED_MULTIBYTE_EOF,
                start_b,
                raw,
                "\ufffd",
                diagnostics,
            )
            self._emit_char("\ufffd", chars)
        if self._fb_buf:
            raw = bytes(self._fb_buf)
            start_b = self._fb_start_byte
            self._fb_buf.clear()
            self._record_diag(
                EncodingIssueKind.TRUNCATED_MULTIBYTE_EOF,
                start_b,
                raw,
                "\ufffd",
                diagnostics,
            )
            self._emit_char("\ufffd", chars)

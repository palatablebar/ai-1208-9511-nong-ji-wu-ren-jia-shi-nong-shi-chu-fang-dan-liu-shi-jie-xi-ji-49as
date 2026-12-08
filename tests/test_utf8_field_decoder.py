"""Unit tests for utf8_field_decoder byte-level incremental decoding."""

from __future__ import annotations

import random
import unittest

from agri_prescribe_fsm.utf8_field_decoder import (
    DecoderConfig,
    EncodingIssueKind,
    IncrementalUtf8FieldDecoder,
)


def _decode_with_splits(
    raw: bytes, chunk_sizes: list[int], config: DecoderConfig | None = None
) -> tuple[str, list[dict]]:
    dec = IncrementalUtf8FieldDecoder(config=config)
    text_parts: list[str] = []
    diags: list[dict] = []
    pos = 0
    idx = 0
    while pos < len(raw):
        sz = chunk_sizes[idx % len(chunk_sizes)]
        nxt = min(len(raw), pos + sz)
        is_last = nxt >= len(raw)
        res = dec.feed(raw[pos:nxt], eof=is_last)
        text_parts.append(res.text)
        diags.extend(d.to_dict() for d in res.diagnostics)
        pos = nxt
        idx += 1
    if not raw:
        res = dec.flush()
        text_parts.append(res.text)
        diags.extend(d.to_dict() for d in res.diagnostics)
    return "".join(text_parts), diags


class TestUtf8FieldDecoder(unittest.TestCase):
    def test_cross_chunk_bom_stripped_without_offset_shift(self) -> None:
        raw = b"\xef\xbb\xbf" + '#PLOT id="P-1" name="东湾";'.encode("utf-8")
        full_text, full_diags = _decode_with_splits(raw, [len(raw)])
        byte_text, byte_diags = _decode_with_splits(raw, [1])
        self.assertEqual(full_text, '#PLOT id="P-1" name="东湾";')
        self.assertEqual(byte_text, full_text)
        self.assertEqual(byte_diags, full_diags)
        self.assertEqual(byte_diags[0]["kind"], EncodingIssueKind.BOM_STRIPPED.value)
        self.assertEqual(byte_diags[0]["char_offset"], 0)

    def test_bom_prefix_divergence_preserves_fullwidth_comma(self) -> None:
        # Fullwidth comma '，' is 0xEF 0xBC 0x8C, sharing first byte 0xEF with UTF-8 BOM
        raw = "，东湾稻田".encode("utf-8")
        full_text, full_diags = _decode_with_splits(raw, [len(raw)])
        byte_text, byte_diags = _decode_with_splits(raw, [1])
        self.assertEqual(full_text, "，东湾稻田")
        self.assertEqual(byte_text, full_text)
        self.assertEqual(full_diags, [])
        self.assertEqual(byte_diags, [])

    def test_cjk_emoji_combining_byte_by_byte_equivalence(self) -> None:
        text = '#PLOT name="东湾早稻🌾🚜-cafe\u0301-全角（测试）";\n'
        raw = text.encode("utf-8")
        rng = random.Random(101)
        rand_sizes = [rng.randint(1, 5) for _ in range(32)]
        single_t, single_d = _decode_with_splits(raw, [len(raw)])
        one_t, one_d = _decode_with_splits(raw, [1])
        rand_t, rand_d = _decode_with_splits(raw, rand_sizes)
        self.assertEqual(single_t, text)
        self.assertEqual(one_t, text)
        self.assertEqual(rand_t, text)
        self.assertEqual(single_d, one_d)
        self.assertEqual(single_d, rand_d)

    def test_gb18030_mixed_encoding_incremental_recovery(self) -> None:
        # Mix GB18030 Chinese plot name bytes inside UTF-8 directive
        raw = b'#PLOT name="' + "东湾稻田".encode("gb18030") + b'-UTF8\xe7\x94\xb0";'
        single_t, single_d = _decode_with_splits(raw, [len(raw)])
        one_t, one_d = _decode_with_splits(raw, [1])
        two_t, two_d = _decode_with_splits(raw, [2, 3, 1])
        self.assertEqual(single_t, '#PLOT name="东湾稻田-UTF8田";')
        self.assertEqual(one_t, single_t)
        self.assertEqual(two_t, single_t)
        self.assertEqual(one_d, single_d)
        self.assertEqual(two_d, single_d)
        self.assertTrue(
            any(d["kind"] == EncodingIssueKind.GB18030_FALLBACK.value for d in single_d)
        )

    def test_invalid_utf8_overlong_and_surrogate_recovery(self) -> None:
        # 0xC0 overlong, 0xED 0xA0 0x80 UTF-16 surrogate, 0x80 stray continuation
        raw = b"A\xc0B\xed\xa0\x80C\x80D"
        cfg = DecoderConfig(strip_leading_bom=True, enable_gb18030_fallback=False)
        single_t, single_d = _decode_with_splits(raw, [len(raw)], config=cfg)
        one_t, one_d = _decode_with_splits(raw, [1], config=cfg)
        self.assertEqual(one_t, single_t)
        self.assertEqual(one_d, single_d)
        self.assertIn("A", single_t)
        self.assertIn("D", single_t)
        kinds = {d["kind"] for d in single_d}
        self.assertIn(EncodingIssueKind.OVERLONG_UTF8.value, kinds)
        self.assertIn(EncodingIssueKind.SURROGATE_CODEPOINT.value, kinds)
        self.assertIn(EncodingIssueKind.INVALID_UTF8_BYTE.value, kinds)

    def test_truncated_multibyte_flushed_at_eof_with_diagnostic(self) -> None:
        # First 2 bytes of 3-byte UTF-8 '东' (0xE4 0xB8 0x9C) truncated at EOF
        raw = b"#PLOT " + b"\xe4\xb8"
        single_t, single_d = _decode_with_splits(raw, [len(raw)])
        one_t, one_d = _decode_with_splits(raw, [1])
        self.assertEqual(single_t, "#PLOT \ufffd")
        self.assertEqual(one_t, single_t)
        self.assertEqual(one_d, single_d)
        self.assertEqual(
            single_d[-1]["kind"], EncodingIssueKind.TRUNCATED_MULTIBYTE_EOF.value
        )


if __name__ == "__main__":
    unittest.main()

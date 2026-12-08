"""Unit tests for geo_directive_lexer incremental tokenization and span fidelity."""

from __future__ import annotations

import random
import unittest

from agri_prescribe_fsm.geo_directive_lexer import (
    IncrementalGeoDirectiveLexer,
    LexErrorCode,
    LexerConfig,
    TokenKind,
)


def _lex_with_splits(
    text: str, sizes: list[int], config: LexerConfig | None = None
) -> tuple[list[dict], list[dict]]:
    lexer = IncrementalGeoDirectiveLexer(config=config)
    tokens: list[dict] = []
    errors: list[dict] = []
    pos = 0
    idx = 0
    while pos < len(text):
        sz = sizes[idx % len(sizes)]
        nxt = min(len(text), pos + sz)
        batch = lexer.feed_text(text[pos:nxt], eof=nxt >= len(text))
        tokens.extend(t.to_dict() for t in batch.tokens)
        errors.extend(e.to_dict() for e in batch.errors)
        pos = nxt
        idx += 1
    if not text:
        batch = lexer.finish()
        tokens.extend(t.to_dict() for t in batch.tokens)
        errors.extend(e.to_dict() for e in batch.errors)
    return tokens, errors


class TestGeoDirectiveLexer(unittest.TestCase):
    def test_exact_char_span_fidelity_with_cjk_emoji_and_combining(self) -> None:
        source = (
            '#PLOT id="P-901" name="东湾稻田🌾-e\u0301\\"核心区\\"" '
            'area_mu=1_250.5 origin=(116.3205, -39.9102);\n'
        )
        single_toks, single_errs = _lex_with_splits(source, [len(source)])
        char_toks, char_errs = _lex_with_splits(source, [1])
        self.assertEqual(single_errs, [])
        self.assertEqual(char_errs, [])
        self.assertEqual(char_toks, single_toks)
        for tok in single_toks:
            if tok["kind"] == TokenKind.EOF.value:
                continue
            sliced = source[tok["char_start"] : tok["char_end"]]
            self.assertEqual(sliced, tok["raw"])

    def test_cross_chunk_floats_underscores_and_escapes_equivalence(self) -> None:
        source = (
            '@SPRAY(chem="AZX-250", rate_ml_mu=1_200.5e-2, note="line1\\n\\u7a3b\\tok") '
            '[poly:(116.3205,39.9105),(116.3235,39.9105),(116.3220,39.9125)];\n'
        )
        rng = random.Random(77)
        rand_sizes = [rng.randint(1, 7) for _ in range(40)]
        single_toks, single_errs = _lex_with_splits(source, [len(source)])
        one_toks, one_errs = _lex_with_splits(source, [1])
        rand_toks, rand_errs = _lex_with_splits(source, rand_sizes)

        self.assertEqual(single_errs, [])
        self.assertEqual(one_errs, [])
        self.assertEqual(rand_errs, [])
        self.assertEqual(one_toks, single_toks)
        self.assertEqual(rand_toks, single_toks)
        nums = [t["value"] for t in single_toks if t["kind"] == TokenKind.NUMBER.value]
        self.assertAlmostEqual(nums[0], 12.005, places=6)
        strs = [t["value"] for t in single_toks if t["kind"] == TokenKind.STRING.value]
        self.assertIn("line1\n稻\tok", strs)

    def test_nested_block_comments_and_unclosed_comment_eof(self) -> None:
        ok_src = "/* outer /* inner */ still outer */ #NOTE text=\"ok\";"
        toks, errs = _lex_with_splits(ok_src, [1])
        self.assertEqual(errs, [])
        self.assertEqual(toks[0]["value"], "#NOTE")

        unclosed_src = '#NOTE text="a"; /* outer /* inner */ missing close'
        _, u_errs_full = _lex_with_splits(unclosed_src, [len(unclosed_src)])
        _, u_errs_one = _lex_with_splits(unclosed_src, [1])
        self.assertEqual(u_errs_one, u_errs_full)
        self.assertTrue(
            any(e["code"] == LexErrorCode.UNCLOSED_BLOCK_COMMENT.value for e in u_errs_one)
        )

    def test_excessive_bracket_nesting_resynchronizes_at_semicolon(self) -> None:
        cfg = LexerConfig(max_nesting_depth=4)
        src = '@SPRAY((((((bad)))))); #NOTE text="recovered";'
        toks_full, errs_full = _lex_with_splits(src, [len(src)], config=cfg)
        toks_one, errs_one = _lex_with_splits(src, [1], config=cfg)
        self.assertEqual(toks_one, toks_full)
        self.assertEqual(errs_one, errs_full)
        self.assertTrue(
            any(e["code"] == LexErrorCode.NESTING_DEPTH_EXCEEDED.value for e in errs_one)
        )
        directives = [t["value"] for t in toks_one if t["kind"] == TokenKind.DIRECTIVE.value]
        self.assertEqual(directives, ["@SPRAY", "#NOTE"])

    def test_unclosed_string_and_unbalanced_closer_at_eof(self) -> None:
        src = '#PLOT id="P-1" name="unterminated'
        _, errs_full = _lex_with_splits(src, [len(src)])
        _, errs_one = _lex_with_splits(src, [1])
        self.assertEqual(errs_one, errs_full)
        self.assertTrue(
            any(e["code"] == LexErrorCode.UNCLOSED_STRING.value for e in errs_one)
        )

        src_unbal = "@SPRAY(chem=\"AZX-250\""
        _, u_errs = _lex_with_splits(src_unbal, [1])
        self.assertTrue(
            any(e["code"] == LexErrorCode.UNBALANCED_CLOSER.value for e in u_errs)
        )

    def test_invalid_number_and_unicode_escape_handling(self) -> None:
        src = '#PLOT area_mu=12..34 name="bad\\u12zz";'
        toks, errs = _lex_with_splits(src, [2])
        codes = {e["code"] for e in errs}
        self.assertIn(LexErrorCode.INVALID_NUMBER.value, codes)
        self.assertIn(LexErrorCode.INVALID_ESCAPE.value, codes)
        self.assertTrue(any(t["kind"] == TokenKind.SEMICOLON.value for t in toks))


if __name__ == "__main__":
    unittest.main()

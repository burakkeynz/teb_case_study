"""Sonuç karşılaştırma, oran ve maliyet hesapları."""

import unittest
from datetime import date

from eval.compare import Match, compare_rows
from eval.pricing import cost_of, price_on
from eval.score import percentile, rate
from kuzey.llm.reply import TokenUsage


class CompareTests(unittest.TestCase):
    def assert_match(self, expected_match, actual, expected, kinds, ordered=False):
        self.assertIs(compare_rows(actual, expected, kinds, ordered), expected_match)

    def test_numbers(self):
        for actual, expected, kind, match in (
            (107.0, 107, "count", Match.SAME),
            (108, 107, "count", Match.DIFFERENT),
            (107.01, 107, "count", Match.DIFFERENT),
            ("107", 107, "count", Match.DIFFERENT),
            (10.004, 10.0, "money", Match.SAME),
            (10.01, 10.0, "money", Match.SAME),
            (10.02, 10.0, "money", Match.DIFFERENT),
        ):
            with self.subTest(actual=actual, kind=kind):
                self.assert_match(match, [[actual]], [[expected]], [kind])

    def test_empty_zero_and_null_are_different(self):
        values = ([], [[0]], [[None]])
        for actual in values:
            for expected in values:
                with self.subTest(actual=actual, expected=expected):
                    match = Match.SAME if actual is expected else Match.DIFFERENT
                    self.assert_match(match, actual, expected, ["count"])

    def test_row_order_matters_only_when_asked(self):
        rows, reordered = [["a", 1], ["b", 2]], [["b", 2], ["a", 1]]
        self.assert_match(Match.SAME, reordered, rows, ["text", "count"])
        self.assert_match(Match.WRONG_ORDER, reordered, rows, ["text", "count"], ordered=True)

    def test_repeated_rows_are_counted(self):
        self.assert_match(Match.DIFFERENT, [["a"], ["b"], ["b"]], [["a"], ["a"], ["b"]], ["text"])
        self.assert_match(Match.DIFFERENT, [["a"]], [["a"], ["a"]], ["text"])

    def test_columns(self):
        kinds = ["text", "count"]
        self.assert_match(Match.SAME, [[1, "a"]], [["a", 1]], kinds)
        self.assert_match(Match.EXTRA_COLUMNS, [[7, "a", 1]], [["a", 1]], kinds)
        self.assert_match(Match.DIFFERENT, [["a"]], [["a", 1]], kinds)
        self.assertFalse(Match.EXTRA_COLUMNS.is_correct)


class MeasureTests(unittest.TestCase):
    def test_rate_shows_uncertainty(self):
        self.assertEqual(rate(24, 26), "24/26 (%92; %95 GA %76-98)")
        self.assertEqual(rate(0, 0), "0/0 (ölçülemedi)")

    def test_percentile_returns_a_measured_value(self):
        values = [5.0, 1.0, 3.0, 2.0, 4.0]
        self.assertEqual((percentile(values, 50), percentile(values, 95)), (3.0, 5.0))

    def test_cost_follows_price_change(self):
        usage = TokenUsage("gemini-3.8-flash", 2785, None, 201, 600, 6.7)
        for day, expected in ((date(2026, 12, 31), 0.005092), (date(2027, 1, 1), 0.010185)):
            with self.subTest(day):
                self.assertAlmostEqual(cost_of(usage, price_on(usage.model, day)), expected, 6)

    def test_cached_tokens_are_cheaper(self):
        usage = TokenUsage("gemini-3.8-flash", 1000, 1000, 0, 0, 1.0)
        price = price_on(usage.model, date(2026, 12, 31))
        self.assertAlmostEqual(cost_of(usage, price), 0.000075)

    def test_unknown_cost_is_not_zero(self):
        price = price_on("gemini-3.8-flash", date(2026, 12, 31))
        self.assertIsNone(cost_of(TokenUsage("m", None, None, None, None, 1.0), price))
        self.assertIsNone(price_on("bilinmeyen-model", date(2026, 12, 31)))

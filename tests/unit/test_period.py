"""Soru, modelin bildirdiği dönem ve SQL'in tarih aralığı birlikte denetleniyor mu?"""

import unittest
from datetime import date

from kuzey.llm.reply import ModelReply
from kuzey.semantics.checks import review_query
from kuzey.semantics.known_values import KnownValues
from kuzey.semantics.period import asked_period
from kuzey.semantics.review import Period

TWO_YEARS = KnownValues({}, (), "2024-01-05", "2025-12-30")
ONE_YEAR = KnownValues({}, (), "2025-01-05", "2025-12-30")
MARCH = Period(date(2025, 3, 1), date(2025, 4, 1))
YEAR = Period(date(2025, 1, 1), date(2026, 1, 1))

LOCAL_DAY = "date(o.order_ts, '+3 hours')"
LOCAL_MONTH = "strftime('%Y-%m', o.order_ts, '+3 hours')"
SALES = """SELECT SUM(oi.quantity * oi.unit_price - oi.discount_amount)
    FROM order_items oi JOIN orders o ON o.order_id = oi.order_id
    WHERE o.status <> 'cancelled' AND """

SAME_MONTH = [
    f"{LOCAL_DAY} >= '2025-03-01' AND {LOCAL_DAY} < '2025-04-01'",
    f"{LOCAL_DAY} BETWEEN '2025-03-01' AND '2025-03-31'",
    f"'2025-03-01' <= {LOCAL_DAY} AND '2025-04-01' > {LOCAL_DAY}",
    f"{LOCAL_MONTH} = '2025-03'",
    "substr(datetime(o.order_ts, '+3 hours'), 1, 7) = '2025-03'",
    "datetime(o.order_ts, '+3 hours') LIKE '2025-03%'",
    "o.order_ts >= '2025-02-28 21:00:00' AND o.order_ts < '2025-03-31 21:00:00'",
    "o.order_ts BETWEEN '2025-02-28 21:00:00' AND '2025-03-31 20:59:59'",
    """o.order_ts >= datetime('2025-03-01', '-3 hours')
       AND o.order_ts < datetime('2025-03-01', '+1 month', '-3 hours')""",
]
OTHER_PERIODS = [
    f"{LOCAL_MONTH} = '2025-04'",
    f"{LOCAL_MONTH} = '2024-03'",
    f"{LOCAL_DAY} BETWEEN '2025-03-01' AND '2025-04-01'",
    f"{LOCAL_DAY} > '2025-03-01' AND {LOCAL_DAY} < '2025-04-01'",
    f"{LOCAL_DAY} >= '2025-03-01'",
    "strftime('%Y', o.order_ts, '+3 hours') = '2025'",
    "1 = 1",
]


def review(question, sql, known_values=TWO_YEARS, **reply):
    result = review_query(ModelReply(kind="sql", sql=sql, **reply), question, known_values)
    assert result is not None
    return result


class AskedPeriodTests(unittest.TestCase):
    def test_single_month_or_year_is_read(self):
        for question, expected in {
            "Mart 2025 cirosu ne kadar?": MARCH,
            "2025 Mart ayında kaç sipariş verildi?": MARCH,
            "2025'in Mart ayında kaç farklı müşteri alışveriş yaptı?": MARCH,
            "2025 yılının toplam cirosu ne kadar?": YEAR,
            "2025'te cirosu en yüksek ilk 5 ürün hangisi?": YEAR,
            "Mart 2025 net cirosu? İadeleri ödendikleri aya yaz.": MARCH,
            "Aralık 2025 cirosu?": Period(date(2025, 12, 1), date(2026, 1, 1)),
        }.items():
            with self.subTest(question):
                self.assertEqual(asked_period(question, TWO_YEARS), expected)

    def test_month_without_year_needs_data_from_a_single_year(self):
        question = "Mart ayında ciro ne kadardı?"
        self.assertEqual(asked_period(question, ONE_YEAR), MARCH)
        self.assertIsNone(asked_period(question, TWO_YEARS))

    def test_unclear_or_compound_periods_are_not_guessed(self):
        for question in (
            "Eylül Şahin kaç sipariş verdi?",
            "2024 ve 2025 cirosunu göster.",
            "Mart ve Nisan 2025 cirosu?",
            "2025'in ilk çeyreğindeki ciro?",
            "2025'in son 3 ayındaki ciro?",
            "15 Mart 2025 cirosu?",
            "Mart 2025'ten sonra kaç sipariş var?",
            "2025 yılına kadar kaç müşteri kaydoldu?",
            "Mart 2025 cirosunu önceki ayla karşılaştır.",
            "2025 numaralı ürünün cirosu?",
            "2025 TL üzerindeki siparişler?",
            "Geçen ay ciro ne kadardı?",
        ):
            with self.subTest(question):
                self.assertIsNone(asked_period(question, ONE_YEAR))


class PeriodCheckTests(unittest.TestCase):
    def test_equivalent_limits_are_accepted_without_any_reply_field(self):
        for condition in SAME_MONTH:
            with self.subTest(condition):
                result = review("Mart 2025 cirosu ne kadar?", SALES + condition)
                self.assertEqual((result.violations, result.undecided), ([], []))
                self.assertEqual(result.period, MARCH)

    def test_other_periods_are_violations_without_any_reply_field(self):
        for condition in OTHER_PERIODS:
            with self.subTest(condition):
                result = review("Mart 2025 cirosu ne kadar?", SALES + condition)
                self.assertEqual(result.violations, ["period"])
                self.assertIsNone(result.period)

    def test_utc_day_limits_break_both_rules(self):
        condition = "o.order_ts >= '2025-03-01' AND o.order_ts < '2025-04-01'"
        result = review("Mart 2025 cirosu?", SALES + condition)
        self.assertEqual(result.violations, ["local_time", "period"])

    def test_wrong_reply_cannot_overrule_the_question(self):
        april = {"period_start": "2025-04-01", "period_end": "2025-05-01"}
        right = review("Mart 2025 cirosu?", SALES + SAME_MONTH[0], **april)
        self.assertEqual((right.violations, right.period), ([], MARCH))
        wrong = review("Mart 2025 cirosu?", SALES + f"{LOCAL_MONTH} = '2025-04'", **april)
        self.assertEqual(wrong.violations, ["period"])

    def test_reply_is_compared_when_the_question_is_not_explicit(self):
        quarter = {"period_start": "2025-01-01", "period_end": "2025-04-01"}
        year = f"{LOCAL_DAY} >= '2025-01-01' AND {LOCAL_DAY} < '2026-01-01'"
        result = review("2025'in ilk çeyreğindeki ciro?", SALES + year, **quarter)
        self.assertEqual(result.violations, ["period"])
        right = f"{LOCAL_DAY} >= '2025-01-01' AND {LOCAL_DAY} < '2025-04-01'"
        result = review("2025'in ilk çeyreğindeki ciro?", SALES + right, **quarter)
        self.assertEqual(result.violations, [])

    def test_filter_may_be_missing_only_if_the_data_has_no_other_year(self):
        self.assertEqual(review("2025 cirosu?", SALES + "1 = 1", ONE_YEAR).violations, [])
        self.assertEqual(review("2025 cirosu?", SALES + "1 = 1", TWO_YEARS).violations, ["period"])

    def test_limits_are_followed_through_ctes_and_subqueries(self):
        amount = "SUM(oi.quantity * oi.unit_price - oi.discount_amount)"
        for month, violations in (("2025-03", []), ("2025-04", ["period"])):
            for sql in (
                f"""WITH valid AS (SELECT order_id, {LOCAL_MONTH} AS month FROM orders o
                    WHERE status <> 'cancelled')
                    SELECT {amount} FROM order_items oi JOIN valid USING (order_id)
                    WHERE month = '{month}'""",
                f"""SELECT {amount} FROM order_items oi WHERE order_id IN (
                    SELECT order_id FROM orders o
                    WHERE status <> 'cancelled' AND {LOCAL_MONTH} = '{month}')""",
            ):
                with self.subTest(sql):
                    self.assertEqual(review("Mart 2025 cirosu?", sql).violations, violations)

    def test_dates_of_a_customer_or_product_group_are_not_the_period(self):
        month = LOCAL_MONTH.replace("o.", "x.") + " = '2025-03'"
        groups = {
            "customers": f"o.customer_id IN (SELECT x.customer_id FROM orders x WHERE {month})",
            "correlated": f"""EXISTS (SELECT 1 FROM orders x
                WHERE x.customer_id = o.customer_id AND {month})""",
            "products": f"""oi.product_id IN (SELECT i.product_id FROM order_items i
                JOIN orders x ON x.order_id = i.order_id WHERE {month})""",
            "signup": """o.customer_id IN (SELECT customer_id FROM customers
                WHERE signup_date >= '2025-03-01' AND signup_date < '2025-04-01')""",
        }
        for name, condition in groups.items():
            with self.subTest(name):
                result = review("Mart 2025 cirosu ne kadar?", SALES + condition)
                self.assertEqual((result.violations, result.period), (["period"], None))
                # Satışın kendi dönemi de yazılmışsa grup koşulu zarar vermez.
                both = review("Mart 2025 cirosu?", f"{SALES}{condition} AND {SAME_MONTH[0]}")
                self.assertEqual((both.violations, both.period), ([], MARCH))

    def test_group_named_in_the_question_is_not_rejected_or_called_the_period(self):
        condition = f"o.customer_id IN (SELECT o.customer_id FROM orders o WHERE {SAME_MONTH[0]})"
        result = review("Mart 2025'te sipariş veren müşterilerin cirosu?", SALES + condition)
        self.assertEqual((result.violations, result.undecided), ([], ["period"]))
        self.assertIsNone(result.period)

    def test_customers_are_counted_by_the_dates_of_their_orders(self):
        for sql in (
            f"""SELECT COUNT(*) FROM customers WHERE is_deleted = 0 AND customer_id IN
                (SELECT customer_id FROM orders o WHERE {SAME_MONTH[0]})""",
            f"""SELECT COUNT(DISTINCT o.customer_id) FROM orders o JOIN customers c
                ON c.customer_id = o.customer_id WHERE c.is_deleted = 0 AND {SAME_MONTH[0]}""",
        ):
            with self.subTest(sql):
                result = review("Mart 2025'te kaç müşteri sipariş verdi?", sql)
                self.assertEqual((result.violations, result.period), ([], MARCH))

    def test_negated_or_optional_subquery_does_not_prove_the_period(self):
        orders = f"(SELECT order_id FROM orders o WHERE {SAME_MONTH[0]})"
        for condition in (f"o.order_id NOT IN {orders}", f"(o.order_id IN {orders} OR 1 = 1)"):
            with self.subTest(condition):
                result = review("Mart 2025 cirosu?", SALES + condition)
                self.assertEqual((result.undecided, result.period), (["period"], None))

    def test_unproven_forms_are_undecided_not_rejected(self):
        for condition in (
            f"({LOCAL_MONTH} = '2025-03' OR {LOCAL_MONTH} = '2025-03')",
            """strftime('%Y', o.order_ts, '+3 hours') = '2025'
               AND strftime('%m', o.order_ts, '+3 hours') = '03'""",
        ):
            with self.subTest(condition):
                result = review("Mart 2025 cirosu?", SALES + condition)
                self.assertEqual((result.violations, result.undecided), ([], ["period"]))

    def test_refunds_of_all_time_do_not_belong_to_one_year(self):
        year = f"{LOCAL_DAY} >= '2025-01-01' AND {LOCAL_DAY} < '2026-01-01'"
        refunds = "SELECT SUM(refund_amount) FROM returns"
        limited = "WHERE return_date >= '2025-01-01' AND return_date < '2026-01-01'"
        for sql, violations in (
            (f"SELECT ({SALES}{year}) - ({refunds} {limited})", []),
            (f"SELECT ({SALES}{year}) - ({refunds})", ["period"]),
        ):
            with self.subTest(sql):
                self.assertEqual(review("2025 net ciro?", sql).violations, violations)


if __name__ == "__main__":
    unittest.main()

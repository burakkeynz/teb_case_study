"""Semantik karar ile sorgunun gerçek sonucu uyuşuyor mu?

Eşdeğer yazımlar aynı tutarı vermeli ve kabul edilmeli. Yanlış yazımlar başka tutar vermeli ve
reddedilmeli. Tutarlar sentetik veriden elle hesaplandı.
"""

import tempfile
import unittest
from pathlib import Path

from kuzey.config import QueryLimits
from kuzey.llm.reply import ModelReply
from kuzey.query import run_query
from kuzey.semantics.checks import find_violations
from kuzey.semantics.known_values import KnownValues
from tests.support import create_market_db

AMOUNT = "oi.quantity * oi.unit_price - oi.discount_amount"
ITEMS = "order_items oi JOIN orders o ON o.order_id = oi.order_id"
VALID = "WHERE o.status <> 'cancelled'"
SALES = f"SELECT SUM({AMOUNT}) AS total FROM {ITEMS} {VALID}"
REFUNDS = "SELECT SUM(refund_amount) AS total FROM returns"

# 3×10-3 + 5 + 100 + 500 + 7. İptal edilen 80 dahil değildir.
REVENUE = 639
CORRECT_REVENUE = [
    SALES,
    f"SELECT SUM(-oi.discount_amount + oi.unit_price * oi.quantity) FROM {ITEMS} {VALID}",
    f"SELECT SUM(oi.quantity * oi.unit_price) - SUM(oi.discount_amount) FROM {ITEMS} {VALID}",
    f"SELECT SUM(oi.quantity * oi.unit_price + -1 * oi.discount_amount) FROM {ITEMS} {VALID}",
    f"SELECT -SUM(oi.discount_amount - oi.quantity * oi.unit_price) FROM {ITEMS} {VALID}",
    f"""SELECT ROUND(SUM(COALESCE(oi.quantity, 0) * oi.unit_price
        - COALESCE(oi.discount_amount, 0)), 2) FROM {ITEMS} {VALID}""",
    f"""SELECT SUM(oi.quantity * (oi.unit_price - oi.discount_amount / oi.quantity))
        FROM {ITEMS} {VALID}""",
    f"""WITH lines AS (SELECT oi.quantity AS q, oi.unit_price AS p, oi.discount_amount AS d
        FROM {ITEMS} {VALID}) SELECT SUM(q * p - d) FROM lines""",
    f"""WITH gross AS (SELECT SUM(oi.quantity * oi.unit_price) AS total FROM {ITEMS} {VALID}),
        cuts AS (SELECT SUM(oi.discount_amount) AS total FROM {ITEMS} {VALID})
        SELECT gross.total - cuts.total FROM gross CROSS JOIN cuts""",
    f"""SELECT SUM(amount) FROM (SELECT oi.quantity * oi.unit_price AS amount FROM {ITEMS} {VALID}
        UNION ALL SELECT -oi.discount_amount FROM {ITEMS} {VALID})""",
    f"""SELECT SUM(total) FROM (SELECT o.order_id, SUM({AMOUNT}) AS total
        FROM {ITEMS} {VALID} GROUP BY o.order_id)""",
]
WRONG_REVENUE = [
    f"SELECT SUM(oi.quantity * oi.unit_price) FROM {ITEMS} {VALID}",
    f"SELECT SUM(oi.unit_price - oi.discount_amount) FROM {ITEMS} {VALID}",
    f"SELECT SUM(oi.quantity * oi.unit_price + oi.discount_amount) FROM {ITEMS} {VALID}",
    f"SELECT SUM({AMOUNT}) FROM {ITEMS} WHERE o.status = 'delivered'",
]

# Aynı satırın 9'ar liralık iki iadesi var.
NET_REVENUE = REVENUE - 18
CORRECT_NET_REVENUE = [
    f"SELECT ({SALES}) - ({REFUNDS})",
    f"SELECT -({REFUNDS}) + ({SALES})",
    f"SELECT ({SALES}) + -1 * ({REFUNDS})",
    f"SELECT ({SALES}) + (SELECT SUM(-refund_amount) FROM returns)",
    f"""WITH s AS ({SALES}), r AS ({REFUNDS})
        SELECT ROUND(s.total - COALESCE(r.total, 0), 2) FROM s CROSS JOIN r""",
    f"""SELECT SUM(amount) FROM (SELECT {AMOUNT} AS amount FROM {ITEMS} {VALID}
        UNION ALL SELECT -refund_amount FROM returns)""",
    f"""SELECT SUM(amount) FROM (SELECT {AMOUNT} AS amount FROM {ITEMS} {VALID}
        UNION ALL SELECT refund_amount * -1.0 FROM returns)""",
    f"""SELECT SUM(sold) - SUM(refunded) FROM (
        SELECT {AMOUNT} AS sold, 0 AS refunded FROM {ITEMS} {VALID}
        UNION ALL SELECT 0, refund_amount FROM returns)""",
]
WRONG_NET_REVENUE = [
    SALES,
    f"SELECT ({SALES}) + ({REFUNDS})",
    f"""SELECT SUM(amount) FROM (SELECT {AMOUNT} AS amount FROM {ITEMS} {VALID}
        UNION ALL SELECT refund_amount FROM returns)""",
    f"""SELECT SUM(sold) + SUM(refunded) FROM (
        SELECT {AMOUNT} AS sold, 0 AS refunded FROM {ITEMS} {VALID}
        UNION ALL SELECT 0, refund_amount FROM returns)""",
]


class EquivalenceTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / "market.db"
        create_market_db(self.db)

    def test_equivalent_queries_give_the_same_amount_and_are_accepted(self):
        for metric, expected, queries in (
            ("revenue", REVENUE, CORRECT_REVENUE),
            ("net_revenue", NET_REVENUE, CORRECT_NET_REVENUE),
        ):
            for sql in queries:
                with self.subTest(sql), self.assertNoLogs("kuzey.semantics.checks", "INFO"):
                    self.assertAlmostEqual(self.amount(sql), expected)
                    self.assertEqual(self.violations(metric, sql), [])

    def test_wrong_queries_give_another_amount_and_are_rejected(self):
        for metric, expected, queries in (
            ("revenue", REVENUE, WRONG_REVENUE),
            ("net_revenue", NET_REVENUE, WRONG_NET_REVENUE),
        ):
            for sql in queries:
                with self.subTest(sql):
                    self.assertNotAlmostEqual(self.amount(sql), expected)
                    self.assertEqual(len(self.violations(metric, sql)), 1)

    def test_group_conditions_change_the_amount_and_are_rejected(self):
        december = "strftime('%Y-%m', {}.order_ts, '+3 hours') = '2025-12'"
        known = KnownValues({}, (), "2025-01-01", "2026-01-01")
        for key, column, amount, violations in (
            ("order_id", "o.order_id", 7, []),
            ("customer_id", "o.customer_id", 539, ["period"]),
        ):
            sql = f"{SALES} AND {column} IN (SELECT x.{key} FROM orders x WHERE {december})"
            sql = sql.format("x")
            with self.subTest(key):
                self.assertAlmostEqual(self.amount(sql), amount)
                reply = ModelReply(kind="sql", metric="revenue", sql=sql)
                found = find_violations(reply, "Aralık 2025 cirosu ne kadar?", known)
                self.assertEqual(found, violations)

    def test_line_average_is_not_the_basket(self):
        lines = f"SELECT AVG({AMOUNT}) FROM {ITEMS} {VALID}"
        orders = f"SELECT SUM({AMOUNT}) / COUNT(DISTINCT o.order_id) FROM {ITEMS} {VALID}"
        # 639 lira: 5 satır, 4 sipariş
        for sql, amount, count in ((lines, 639 / 5, 1), (orders, 639 / 4, 0)):
            with self.subTest(sql):
                self.assertAlmostEqual(self.amount(sql), amount)
                self.assertEqual(len(self.violations("average_basket", sql)), count)

    def amount(self, sql):
        [(value,)] = run_query(self.db, sql, QueryLimits()).rows
        return value

    def violations(self, metric, sql):
        reply = ModelReply(kind="sql", metric=metric, sql=sql)
        return find_violations(reply, "Toplam ne kadar?", KnownValues({}))


if __name__ == "__main__":
    unittest.main()

"""Sorulan ölçü ile sorgunun hesabı ve satır düzeyi."""

import unittest

from tests.unit.test_review import AMOUNT, ITEMS, VALID, review

TOTAL = "Toplam ciro ne kadar?"
BASKET = "Ortalama sepet tutarı ne kadar?"
PER_ORDER = f"SELECT o.order_id, SUM({AMOUNT}) AS value {ITEMS} {VALID} GROUP BY o.order_id"


class ContradictingMetricTests(unittest.TestCase):
    def test_clearly_different_calculations_are_violations(self):
        for question, sql in (
            (TOTAL, "SELECT COUNT(*) FROM products"),
            (TOTAL, "SELECT SUM(list_price) FROM products"),
            # Satış fiyatı okunuyor ama toplanmıyor.
            (TOTAL, f"SELECT COUNT(oi.unit_price) {ITEMS} {VALID}"),
            (TOTAL, f"SELECT AVG({AMOUNT}) {ITEMS} {VALID}"),
            (TOTAL, f"SELECT MAX({AMOUNT}) {ITEMS} {VALID}"),
            (TOTAL, f"SELECT {AMOUNT} {ITEMS} {VALID}"),
            # Sipariş toplamları hesaplanıyor ama sonuçta yalnız sayıları var.
            (TOTAL, f"SELECT COUNT(value) FROM ({PER_ORDER})"),
            # Tek toplam yerine sipariş başına satır
            (TOTAL, PER_ORDER),
            (BASKET, "SELECT COUNT(*) FROM orders"),
            ("Kaç müşteri sipariş verdi?", "SELECT COUNT(*) FROM orders"),
            ("Kaç müşteri sipariş verdi?", "SELECT COUNT(customer_id) FROM orders"),
            ("Kaç sipariş verildi?", f"SELECT COUNT(*) {ITEMS}"),
        ):
            with self.subTest(question, sql=sql):
                self.assertIn("metric", review(question, sql).violations)

    def test_alternative_calculations_are_accepted(self):
        amount_of_order = f"SELECT SUM({AMOUNT}) FROM order_items oi WHERE oi.order_id = o.order_id"
        for question, sql in (
            (TOTAL, f"SELECT SUM(value) FROM ({PER_ORDER})"),
            (TOTAL, f"SELECT AVG({AMOUNT}) * COUNT(*) {ITEMS} {VALID}"),
            (TOTAL, f"SELECT DISTINCT SUM({AMOUNT}) OVER () {ITEMS} {VALID}"),
            (TOTAL, f"SELECT SUM(({amount_of_order})) FROM orders o {VALID}"),
            ("Sipariş başına ciro ne kadar?", PER_ORDER),
            ("Kaç sipariş verildi?", f"SELECT COUNT(DISTINCT o.order_id) {ITEMS}"),
            ("Kaç sipariş kalemi var?", "SELECT COUNT(*) FROM order_items"),
            (
                "Kaç müşteri sipariş verdi?",
                """SELECT COUNT(*) FROM (SELECT DISTINCT o.customer_id FROM orders o
                   JOIN customers c ON c.customer_id = o.customer_id WHERE c.is_deleted = 0)""",
            ),
            (
                "Hiç sipariş vermemiş kaç müşterimiz var?",
                """SELECT COUNT(*) FROM customers c LEFT JOIN orders o
                   ON o.customer_id = c.customer_id
                   WHERE o.order_id IS NULL AND c.is_deleted = 0""",
            ),
            (
                "Hiç ciro getirmeyen ürünler hangileri?",
                "SELECT name FROM products WHERE product_id NOT IN "
                "(SELECT product_id FROM order_items)",
            ),
            ("İadelerin cirodan götürdüğü tutar?", "SELECT SUM(refund_amount) FROM returns"),
        ):
            with self.subTest(question, sql=sql):
                self.assertEqual(review(question, sql).violations, [])


class AverageBasketTests(unittest.TestCase):
    def test_average_per_order_is_accepted_and_labelled(self):
        for sql in (
            f"SELECT SUM({AMOUNT}) / COUNT(DISTINCT o.order_id) {ITEMS} {VALID}",
            f"SELECT SUM({AMOUNT}) * 1.0 / NULLIF(COUNT(DISTINCT oi.order_id), 0) {ITEMS} {VALID}",
            f"SELECT ROUND(AVG(value), 2) FROM ({PER_ORDER})",
            f"WITH totals AS ({PER_ORDER}) SELECT SUM(value) / COUNT(*) FROM totals",
            f"""SELECT total / orders FROM (SELECT SUM({AMOUNT}) AS total,
                COUNT(DISTINCT o.order_id) AS orders {ITEMS} {VALID})""",
        ):
            with self.subTest(sql):
                result = review(BASKET, sql)
                self.assertEqual((result.violations, result.undecided), ([], []))
                self.assertEqual([c.label for c in result.columns], ["ortalama sepet tutarı"])

    def test_average_per_line_is_a_violation(self):
        for sql in (
            f"SELECT AVG({AMOUNT}) {ITEMS} {VALID}",
            f"SELECT SUM({AMOUNT}) / COUNT(*) {ITEMS} {VALID}",
            f"SELECT SUM({AMOUNT}) / COUNT(o.order_id) {ITEMS} {VALID}",
            f"SELECT AVG(v) FROM (SELECT {AMOUNT} AS v {ITEMS} {VALID})",
            f"SELECT SUM({AMOUNT}) {ITEMS} {VALID}",
        ):
            with self.subTest(sql):
                result = review(BASKET, sql)
                self.assertEqual(result.violations, ["average_basket"])
                self.assertNotIn("ortalama sepet tutarı", [c.label for c in result.columns])

    def test_order_count_must_leave_out_the_same_orders_as_the_sales(self):
        sales = f"(SELECT SUM({AMOUNT}) {ITEMS} {VALID})"
        for condition, expected in (
            ("", ["exclude_cancelled"]),
            ("WHERE status <> 'cancelled'", []),
        ):
            with self.subTest(condition):
                sql = f"SELECT {sales} / (SELECT COUNT(*) FROM orders {condition})"
                self.assertEqual(review(BASKET, sql).violations, expected)

    def test_other_averages_are_not_called_a_basket(self):
        per_customer = PER_ORDER.replace("order_id, SUM", "customer_id, SUM").replace(
            "GROUP BY o.order_id", "GROUP BY o.customer_id"
        )
        result = review(BASKET, f"SELECT AVG(value) FROM ({per_customer})")
        self.assertEqual((result.violations, result.undecided), ([], ["average_basket"]))
        self.assertEqual([c.label for c in result.columns], ["ortalama tutar"])


if __name__ == "__main__":
    unittest.main()

"""Eksik bildirilen ölçü, istisnanın gerçekten uygulanması ve kanıtlanan bilgiler."""

import time
import unittest

from kuzey.llm.reply import ModelReply, RuleException
from kuzey.semantics.checks import review_query
from kuzey.semantics.known_values import KnownValues

VALUES = KnownValues({}, (), "2024-01-05", "2025-12-30")
AMOUNT = "oi.quantity * oi.unit_price - oi.discount_amount"
ITEMS = "FROM order_items oi JOIN orders o ON o.order_id = oi.order_id"
VALID = "WHERE o.status <> 'cancelled'"
SALES = f"SELECT SUM({AMOUNT}) {ITEMS} {VALID}"
ALL_SALES = f"SELECT SUM({AMOUNT}) {ITEMS}"
NET = f"SELECT ({SALES}) - (SELECT SUM(refund_amount) FROM returns)"


def review(question, sql, metric="other", **exceptions):
    reply = ModelReply(
        kind="sql",
        metric=metric,
        sql=sql,
        rule_exceptions=tuple(
            RuleException(rule=rule, user_words=words) for rule, words in exceptions.items()
        ),
    )
    result = review_query(reply, question, VALUES)
    assert result is not None
    return result


class UndeclaredMetricTests(unittest.TestCase):
    def test_question_and_sql_together_reveal_the_metric(self):
        basket = f"SELECT SUM({AMOUNT}) / COUNT(DISTINCT o.order_id) {ITEMS}"
        for question, sql, metric, violations in (
            ("Toplam ciro?", ALL_SALES, "revenue", ["exclude_cancelled"]),
            ("Toplam ciro?", SALES, "revenue", []),
            ("Net ciro?", SALES, "net_revenue", ["returns_separate"]),
            ("Net ciro?", NET, "net_revenue", []),
            ("Ortalama sepet?", basket, "average_basket", ["exclude_cancelled"]),
            (
                "Kaç müşterimiz var?",
                "SELECT COUNT(*) FROM customers",
                "customer_count",
                ["exclude_deleted_customers"],
            ),
            (
                "Kaç müşteri sipariş verdi?",
                "SELECT COUNT(DISTINCT customer_id) FROM orders",
                "customer_count",
                ["exclude_deleted_customers"],
            ),
        ):
            with self.subTest(question=question, sql=sql):
                result = review(question, sql)
                self.assertEqual((result.metric, result.violations), (metric, violations))

    def test_a_word_alone_does_not_apply_the_rules(self):
        for question, sql in (
            (
                "Hiç ciro getirmeyen ürünler hangileri?",
                """SELECT name FROM products p WHERE NOT EXISTS
                   (SELECT 1 FROM order_items i WHERE i.product_id = p.product_id)""",
            ),
            ("Müşteri sayısı en çok olan şehir?", "SELECT MAX(city) FROM customers"),
            ("Kaç müşterinin siparişi iptal?", "SELECT COUNT(*) FROM orders"),
        ):
            with self.subTest(question):
                self.assertEqual(review(question, sql).metric, "other")

    def test_correct_net_query_is_not_rejected_for_a_wrong_label(self):
        result = review("Net ciro?", NET, metric="revenue")
        self.assertEqual((result.metric, result.violations), ("net_revenue", []))


class AppliedExceptionTests(unittest.TestCase):
    def test_requested_exception_must_be_visible_in_the_sql(self):
        fee = "(SELECT SUM(shipping_fee) FROM orders WHERE status <> 'cancelled')"
        multiplied = f"SELECT SUM({AMOUNT}) + SUM(o.shipping_fee) {ITEMS} {VALID}"
        gross = f"SELECT SUM(oi.quantity * oi.unit_price) {ITEMS} {VALID}"
        customers = "SELECT COUNT(*) FROM customers"
        cases = {
            "exclude_cancelled": ("Ciro, iptaller dahil?", "iptaller dahil", ALL_SALES, [SALES]),
            "shipping_excluded": (
                "Ciro, kargo dahil?",
                "kargo dahil",
                f"SELECT ({SALES}) + {fee}",
                [SALES, multiplied],
            ),
            "revenue_formula": ("İndirimsiz ciro?", "İndirimsiz", gross, [SALES]),
            "returns_separate": ("Ciro, iadeler düşülsün.", "iadeler düşülsün", NET, [SALES]),
            "exclude_deleted_customers": (
                "Silinenler dahil kaç müşteri var?",
                "Silinenler dahil",
                customers,
                [f"{customers} WHERE is_deleted = 0"],
            ),
        }
        for rule, (question, words, applied, not_applied) in cases.items():
            with self.subTest(rule, applied=True):
                result = review(question, applied, **{rule: words})
                self.assertEqual((result.exceptions, result.violations), ({rule}, []))
            for sql in not_applied:
                with self.subTest(rule, sql=sql):
                    self.assertEqual(review(question, sql, **{rule: words}).violations, [rule])

    def test_only_cancelled_orders_can_be_requested(self):
        question = "İptal edilen siparişlerin cirosu?"
        words = {"exclude_cancelled": "İptal edilen siparişlerin"}
        only_cancelled = f"{ALL_SALES} WHERE o.status = 'cancelled'"
        self.assertEqual(review(question, only_cancelled, **words).violations, [])
        self.assertEqual(review(question, ALL_SALES, **words).violations, ["exclude_cancelled"])

    def test_status_named_in_the_question_must_match_the_filter(self):
        question = "Teslim edilen siparişlerin cirosu?"
        delivered = review(question, f"{ALL_SALES} WHERE o.status = 'delivered'")
        self.assertEqual((delivered.violations, delivered.undecided), ([], []))
        pending = review(question, f"{ALL_SALES} WHERE o.status = 'pending'")
        self.assertEqual(pending.violations, ["order_status"])


class ProvenFactTests(unittest.TestCase):
    def test_facts_come_from_the_sql_not_from_the_request(self):
        accepted = review("Ciro, iptaller dahil?", SALES, exclude_cancelled="iptaller dahil")
        self.assertIn("exclude_cancelled", accepted.exceptions)
        self.assertIn("cancelled_excluded", accepted.facts)
        self.assertNotIn("cancelled_included", accepted.facts)

    def test_no_claim_unless_every_amount_follows_it(self):
        mixed = f"SELECT ({SALES}), ({ALL_SALES})"
        facts = review("Ciro?", mixed).facts
        self.assertTrue(facts.isdisjoint({"cancelled_excluded", "cancelled_included"}))

    def test_refund_date_basis_is_told_apart_inside_a_union(self):
        day = "date(o.order_ts, '+3 hours')"
        for date_column, fact in (
            ("r.return_date", "returns_by_return_date"),
            (day, "returns_by_order_date"),
        ):
            with self.subTest(fact):
                sql = f"""WITH moves AS (
                    SELECT {day} AS d, {AMOUNT} AS amount {ITEMS} {VALID}
                    UNION ALL
                    SELECT {date_column}, -r.refund_amount FROM returns r
                    JOIN order_items i ON i.order_item_id = r.order_item_id
                    JOIN orders o ON o.order_id = i.order_id WHERE o.status <> 'cancelled')
                    SELECT SUM(amount) FROM moves WHERE d >= '2025-12-01' AND d < '2026-01-01'"""
                result = review("Aralık 2025 net cirosu?", sql)
                self.assertEqual(result.violations, [])
                self.assertIn(fact, result.facts)
                self.assertIn("returns_subtracted", result.facts)

    def test_subcategories_are_claimed_only_for_a_descending_tree(self):
        tree = """WITH RECURSIVE tree(id) AS (
            SELECT category_id FROM categories WHERE name = 'Bahçe' UNION {step})
            SELECT COUNT(*) FROM products WHERE category_id IN (SELECT id FROM tree)"""
        down = "SELECT c.category_id FROM categories c JOIN tree t ON c.parent_id = t.id"
        up = "SELECT c.parent_id FROM categories c JOIN tree t ON c.category_id = t.id"
        self.assertIn("subcategories_included", review("?", tree.format(step=down)).facts)
        from_parent = tree.replace(
            "SELECT category_id FROM categories WHERE", "SELECT parent_id FROM categories WHERE"
        )
        self.assertNotIn("subcategories_included", review("?", from_parent.format(step=down)).facts)
        siblings = "SELECT c.parent_id FROM categories c JOIN tree t ON c.parent_id = t.id"
        for step in (up, siblings):
            with self.subTest(step):
                facts = review("?", tree.format(step=step)).facts
                self.assertNotIn("subcategories_included", facts)


class ReviewTimeTests(unittest.TestCase):
    def test_branching_ctes_do_not_grow_the_review_exponentially(self):
        # Her adım öncekini iki kez okuduğu için 20 adımda bir milyondan fazla yol oluşur.
        steps = [f"c0 AS (SELECT date(o.order_ts, '+3 hours') AS d, {AMOUNT} AS a {ITEMS} {VALID})"]
        for n in range(1, 21):
            part = f"SELECT x.d, x.a FROM c{n - 1} x"
            steps.append(f"c{n} AS ({part} UNION ALL {part})")
        chain = (
            f"WITH {', '.join(steps)} SELECT d, SUM(a) FROM c20 WHERE d >= '2025-01-01' GROUP BY d"
        )
        started = time.perf_counter()
        review("2025 cirosu?", chain)
        self.assertLess(time.perf_counter() - started, 5)


class OutputColumnTests(unittest.TestCase):
    def test_label_and_unit_ignore_the_alias_of_the_model(self):
        for sql, expected in (
            (f"SELECT SUM({AMOUNT}) AS net_ciro {ITEMS}", ("ciro", "money")),
            (NET, ("net ciro", "money")),
            ("SELECT COUNT(*) AS ciro_tl FROM orders", ("sipariş sayısı", "count")),
            ("SELECT SUM(quantity) FROM returns", ("iade adedi", "count")),
            ("SELECT SUM(refund_amount) FROM returns", ("iade tutarı", "money")),
            ("SELECT AVG(list_price) FROM products", ("ortalama liste fiyatı", "money")),
            ("SELECT full_name FROM customers", ("müşteri", None)),
            ("SELECT strftime('%Y-%m', order_ts, '+3 hours') FROM orders", ("ay", None)),
            (
                "SELECT 100.0 * SUM(r.quantity) / SUM(oi.quantity) FROM returns r, order_items oi",
                ("oran", "percent"),
            ),
            ("SELECT 1 + 1 AS ciro", ("değer", "number")),
            ("SELECT name FROM products UNION SELECT SUM(refund_amount) FROM returns", None),
        ):
            with self.subTest(sql):
                [column] = review("?", sql).columns
                self.assertEqual((column.label, column.unit), expected or ("değer", None))

    def test_rows_of_a_join_are_not_called_orders(self):
        [column] = review("?", f"SELECT COUNT(*) {ITEMS}").columns
        self.assertEqual(column.label, "kayıt sayısı")


if __name__ == "__main__":
    unittest.main()

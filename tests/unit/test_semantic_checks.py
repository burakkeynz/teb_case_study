"""Her iş kuralı için doğru sorgu, yanlış sorgu, eşdeğer yazım ve belirsiz durum."""

import contextlib
import sqlite3
import time
import unittest

from kuzey.guardrails.sql_validator import validate_sql
from kuzey.llm.reply import ModelReply, RuleException
from kuzey.semantics.checks import find_violations
from kuzey.semantics.known_values import KnownValues

LOGGER = "kuzey.semantics.checks"
AMOUNT = "oi.quantity * oi.unit_price - oi.discount_amount"
ITEMS = "order_items oi JOIN orders o ON o.order_id = oi.order_id"
NO_VALUES = KnownValues({})


def violations(sql, metric="other", question="", exceptions=(), known_values=NO_VALUES):
    # Kurallar yalnız güvenlik denetiminden geçebilen sorgular için anlamlıdır.
    validate_sql(sql, 32_768)
    reply = ModelReply(kind="sql", metric=metric, sql=sql, rule_exceptions=tuple(exceptions))
    return find_violations(reply, question, known_values)


class RuleTestCase(unittest.TestCase):
    metric = "other"
    known_values = NO_VALUES

    def assert_accepted(self, queries):
        for sql in queries:
            with self.subTest(sql), self.assertNoLogs(LOGGER, "INFO"):
                self.assertEqual(self.check(sql), [])

    def assert_rejected(self, rule, queries):
        for sql in queries:
            with self.subTest(sql):
                self.assertEqual(self.check(sql), [rule])

    def assert_undecided(self, rule, queries):
        """Sorgu engellenmez ama karar verilemediği kaydedilir."""
        for sql in queries:
            with self.subTest(sql), self.assertLogs(LOGGER, "INFO") as logs:
                self.assertEqual(self.check(sql), [])
            self.assertIn(rule, "\n".join(logs.output))

    def check(self, sql):
        return violations(sql, self.metric, known_values=self.known_values)


class CancelledOrderTests(RuleTestCase):
    metric = "revenue"

    def test_equivalent_filters_are_accepted(self):
        self.assert_accepted(
            [
                f"SELECT SUM({AMOUNT}) FROM {ITEMS} WHERE o.status <> 'cancelled'",
                f"SELECT SUM({AMOUNT}) FROM {ITEMS} WHERE 'cancelled' != o.status",
                f"SELECT SUM({AMOUNT}) FROM {ITEMS} WHERE NOT o.status = 'cancelled'",
                f"SELECT SUM({AMOUNT}) FROM {ITEMS} WHERE o.status NOT IN ('cancelled')",
                f"SELECT SUM({AMOUNT}) FROM {ITEMS} WHERE o.status IS NOT 'cancelled'",
                f"SELECT SUM({AMOUNT}) FROM {ITEMS} "
                "WHERE o.status IN ('pending', 'shipped', 'delivered')",
                f"SELECT SUM({AMOUNT}) FROM {ITEMS} WHERE UPPER(TRIM(o.status)) <> 'CANCELLED'",
                f"SELECT SUM({AMOUNT}) FROM order_items oi JOIN orders o "
                "ON o.order_id = oi.order_id AND o.status <> 'cancelled'",
                f"SELECT SUM({AMOUNT}) FILTER (WHERE o.status <> 'cancelled') FROM {ITEMS}",
                f"SELECT SUM({AMOUNT}) FROM order_items oi WHERE oi.order_id IN "
                "(SELECT order_id FROM orders WHERE status <> 'cancelled')",
                f"WITH sales AS (SELECT o.status AS state, {AMOUNT} AS amount FROM {ITEMS}) "
                "SELECT SUM(amount) FROM sales WHERE state <> 'cancelled'",
                "WITH valid AS (SELECT * FROM orders WHERE status <> 'cancelled') "
                f"SELECT SUM({AMOUNT}) FROM order_items oi JOIN valid USING (order_id)",
            ]
        )

    def test_missing_or_ineffective_filter_is_a_violation(self):
        self.assert_rejected(
            "exclude_cancelled",
            [
                f"SELECT SUM({AMOUNT}) FROM order_items oi",
                f"SELECT SUM({AMOUNT}) FROM {ITEMS} WHERE o.status = 'cancelled'",
                f"SELECT SUM({AMOUNT}) FROM {ITEMS} WHERE o.status <> 'pending'",
                # Yazımı farklı olan değer hiçbir satırı elemez.
                f"SELECT SUM({AMOUNT}) FROM {ITEMS} WHERE o.status <> 'Cancelled'",
                # Kolon sorguda var ama yalnız gösteriliyor.
                "SELECT SUM(amount) FROM "
                f"(SELECT o.status AS state, {AMOUNT} AS amount FROM {ITEMS})",
            ],
        )

    def test_uncertain_uses_are_logged_and_not_blocked(self):
        self.assert_undecided(
            "exclude_cancelled",
            [
                f"SELECT SUM(CASE WHEN o.status = 'cancelled' THEN 0 ELSE {AMOUNT} END) "
                f"FROM {ITEMS}",
                f"SELECT SUM({AMOUNT}) FROM order_items oi WHERE oi.order_id NOT IN "
                "(SELECT order_id FROM orders WHERE status = 'cancelled')",
                # NOT IN koşulu tersine çevirdiği için burada yalnız iptal edilenler kalır.
                f"SELECT SUM({AMOUNT}) FROM order_items oi WHERE oi.order_id NOT IN "
                "(SELECT order_id FROM orders WHERE status <> 'cancelled')",
                "WITH cancelled AS (SELECT order_id FROM orders WHERE status = 'cancelled') "
                f"SELECT SUM({AMOUNT}) FROM order_items oi WHERE NOT EXISTS "
                "(SELECT 1 FROM cancelled c WHERE c.order_id = oi.order_id)",
                f"SELECT o.status, SUM({AMOUNT}) FROM {ITEMS} GROUP BY o.status",
                f"SELECT SUM({AMOUNT}) FROM {ITEMS} WHERE INSTR(o.status, 'cancel') = 0",
                f"SELECT SUM({AMOUNT}) FROM order_items oi LEFT JOIN orders o "
                "ON o.order_id = oi.order_id AND o.status <> 'cancelled'",
                f"SELECT SUM({AMOUNT}) FROM {ITEMS} WHERE o.status <> 'cancelled' OR 1 = 1",
            ],
        )

    def test_other_metrics_do_not_need_the_filter(self):
        count = "SELECT COUNT(*) FROM orders"
        self.assertEqual(violations(count, "order_count"), [])

    def test_sales_total_under_another_metric_is_logged(self):
        with self.assertLogs(LOGGER, "INFO") as logs:
            self.assertEqual(violations(f"SELECT SUM({AMOUNT}) FROM order_items oi"), [])
        self.assertIn("ölçü other", logs.output[0])


class DeletedCustomerTests(RuleTestCase):
    metric = "customer_count"

    def test_equivalent_filters_are_accepted(self):
        self.assert_accepted(
            [
                "SELECT COUNT(*) FROM customers WHERE is_deleted = 0",
                "SELECT COUNT(*) FROM customers WHERE is_deleted <> 1",
                "SELECT COUNT(*) FROM customers WHERE NOT is_deleted",
                "SELECT COUNT(*) FROM customers WHERE is_deleted IS FALSE",
                "SELECT COUNT(*) FROM customers WHERE COALESCE(is_deleted, 0) = 0",
                "SELECT COUNT(DISTINCT o.customer_id) FROM orders o "
                "JOIN customers c USING (customer_id) WHERE c.is_deleted = 0",
            ]
        )

    def test_counting_deleted_accounts_is_a_violation(self):
        self.assert_rejected(
            "exclude_deleted_customers",
            [
                "SELECT COUNT(*) FROM customers",
                "SELECT COUNT(DISTINCT customer_id) FROM orders",
                "SELECT COUNT(*) FROM customers WHERE is_deleted = 1",
                "SELECT COUNT(*) FROM customers WHERE is_deleted",
                "SELECT COUNT(*) FROM (SELECT customer_id, is_deleted FROM customers)",
            ],
        )

    def test_uncertain_uses_are_logged_and_not_blocked(self):
        self.assert_undecided(
            "exclude_deleted_customers",
            [
                "SELECT SUM(1 - is_deleted) FROM customers",
                "SELECT is_deleted, COUNT(*) FROM customers GROUP BY is_deleted",
                "SELECT COUNT(*) FROM customers WHERE is_deleted < 1",
                "SELECT customer_id FROM customers",
            ],
        )


class ReturnTests(RuleTestCase):
    SALES = f"SELECT SUM({AMOUNT}) FROM {ITEMS} WHERE o.status <> 'cancelled'"

    def test_net_revenue_with_separate_totals_is_accepted(self):
        self.metric = "net_revenue"
        self.assert_accepted(
            [
                f"SELECT ({self.SALES}) - (SELECT SUM(refund_amount) FROM returns)",
                f"WITH s AS ({self.SALES.replace('FROM', 'AS total FROM', 1)}), "
                "r AS (SELECT SUM(refund_amount) AS total FROM returns) "
                "SELECT s.total - COALESCE(r.total, 0) FROM s CROSS JOIN r",
                f"SELECT SUM(amount) FROM (SELECT {AMOUNT} AS amount FROM {ITEMS} "
                "WHERE o.status <> 'cancelled' UNION ALL SELECT -refund_amount FROM returns)",
                f"SELECT SUM({AMOUNT} - COALESCE((SELECT SUM(r.refund_amount) FROM returns r "
                f"WHERE r.order_item_id = oi.order_item_id), 0)) FROM {ITEMS} "
                "WHERE o.status <> 'cancelled'",
            ]
        )

    def test_net_revenue_without_refunds_or_with_multiplied_sales_is_a_violation(self):
        self.metric = "net_revenue"
        joined = f"{ITEMS} LEFT JOIN returns r ON r.order_item_id = oi.order_item_id"
        self.assert_rejected(
            "returns_separate",
            [
                self.SALES,
                f"{self.SALES} AND oi.order_item_id IN "
                "(SELECT order_item_id FROM returns WHERE refund_amount > 0)",
                f"SELECT SUM({AMOUNT}) - SUM(r.refund_amount) FROM {joined} "
                "WHERE o.status <> 'cancelled'",
                f"SELECT SUM({AMOUNT} - COALESCE(r.refund_amount, 0)) FROM {joined} "
                "WHERE o.status <> 'cancelled'",
            ],
        )

    def test_net_revenue_used_only_for_ordering_is_not_blocked(self):
        self.metric = "net_revenue"
        self.assert_undecided(
            "returns_separate",
            [
                f"WITH s AS (SELECT oi.product_id, SUM({AMOUNT}) AS total FROM {ITEMS} "
                "WHERE o.status <> 'cancelled' GROUP BY oi.product_id) "
                "SELECT s.product_id FROM s LEFT JOIN (SELECT oi.product_id, "
                "SUM(r.refund_amount) AS total FROM returns r JOIN order_items oi "
                "USING (order_item_id) GROUP BY oi.product_id) r USING (product_id) "
                "ORDER BY s.total - COALESCE(r.total, 0) DESC LIMIT 1"
            ],
        )

    def test_plain_revenue_may_show_refunds_separately(self):
        self.metric = "revenue"
        self.assert_accepted(
            [
                self.SALES,
                f"SELECT ({self.SALES}) AS revenue, (SELECT SUM(refund_amount) FROM returns)",
                # İade adedi × fiyat satışı çoğaltmaz, iade edilen malın değeridir.
                f"SELECT ({self.SALES}) AS revenue, (SELECT SUM(r.quantity * oi.unit_price) - "
                "SUM(r.refund_amount) FROM returns r JOIN order_items oi "
                "USING (order_item_id)) AS difference",
            ]
        )

    def test_subtracting_refunds_from_plain_revenue_is_a_violation(self):
        self.metric = "revenue"
        self.assert_rejected(
            "returns_separate",
            [
                f"SELECT ({self.SALES}) - (SELECT SUM(refund_amount) FROM returns)",
                f"SELECT SUM(amount) FROM (SELECT {AMOUNT} AS amount FROM {ITEMS} "
                "WHERE o.status <> 'cancelled' UNION ALL SELECT -refund_amount FROM returns)",
            ],
        )


class ShippingTests(RuleTestCase):
    metric = "revenue"

    def test_separate_shipping_column_is_accepted(self):
        self.assert_accepted(
            [
                f"SELECT SUM({AMOUNT}), (SELECT SUM(shipping_fee) FROM orders) FROM {ITEMS} "
                "WHERE o.status <> 'cancelled'",
                f"SELECT SUM({AMOUNT}) FROM {ITEMS} "
                "WHERE o.status <> 'cancelled' AND o.shipping_fee > 0",
            ]
        )

    def test_adding_shipping_to_sales_is_a_violation(self):
        self.assert_rejected(
            "shipping_excluded",
            [
                f"SELECT SUM({AMOUNT} + o.shipping_fee) FROM {ITEMS} WHERE o.status <> 'cancelled'",
                "WITH t AS (SELECT o.order_id, MAX(o.shipping_fee) AS fee, "
                f"SUM({AMOUNT}) AS amount FROM {ITEMS} WHERE o.status <> 'cancelled' "
                "GROUP BY o.order_id) SELECT SUM(fee + amount) FROM t",
            ],
        )

    def test_unclear_combination_is_not_blocked(self):
        self.assert_undecided(
            "shipping_excluded",
            [
                f"SELECT SUM({AMOUNT}) / SUM(o.shipping_fee) FROM {ITEMS} "
                "WHERE o.status <> 'cancelled'"
            ],
        )


class LocalTimeTests(RuleTestCase):
    def test_equivalent_conversions_are_accepted(self):
        self.assert_accepted(
            [
                "SELECT COUNT(*) FROM orders WHERE date(order_ts, '+3 hours') >= '2025-03-01'",
                "SELECT COUNT(*) FROM orders "
                "WHERE strftime('%Y-%m', order_ts, '+03:00') = '2025-03'",
                "SELECT COUNT(*) FROM orders "
                "WHERE strftime('%Y-%m', datetime(order_ts, '+180 minutes')) = '2025-03'",
                "SELECT COUNT(*) FROM orders "
                "WHERE order_ts >= '2025-02-28 21:00:00' AND order_ts < '2025-03-31 21:00:00'",
                "SELECT COUNT(*) FROM orders "
                "WHERE order_ts BETWEEN '2025-02-28 21:00:00' AND '2025-03-31 20:59:59'",
                "SELECT COUNT(*) FROM orders WHERE order_ts >= datetime('2025-03-01', '-3 hours')",
                "WITH local AS (SELECT datetime(order_ts, '+3 hours') AS order_ts FROM orders) "
                "SELECT substr(order_ts, 1, 7) AS month, COUNT(*) FROM local GROUP BY month",
                "SELECT date(MAX(order_ts), '+3 hours') FROM orders",
                "SELECT order_id, order_ts FROM orders ORDER BY order_ts",
                "SELECT COUNT(*) FROM returns WHERE return_date >= '2025-03-01'",
            ]
        )

    def test_utc_days_and_months_are_violations(self):
        self.assert_rejected(
            "local_time",
            [
                "SELECT COUNT(*) FROM orders WHERE date(order_ts) >= '2025-03-01'",
                "SELECT COUNT(*) FROM orders WHERE strftime('%Y-%m', order_ts) = '2025-03'",
                "SELECT COUNT(*) FROM orders WHERE substr(order_ts, 1, 7) = '2025-03'",
                "SELECT COUNT(*) FROM orders WHERE order_ts LIKE '2025-03%'",
                "SELECT COUNT(*) FROM orders "
                "WHERE order_ts >= '2025-03-01' AND order_ts < '2025-04-01'",
                "SELECT COUNT(*) FROM orders WHERE order_ts >= '2025-03-01 00:00:00'",
                "SELECT COUNT(*) FROM orders WHERE date(order_ts, '+2 hours') = '2025-03-01'",
                "WITH o AS (SELECT order_ts AS moment FROM orders) "
                "SELECT COUNT(*) FROM o WHERE date(moment) = '2025-03-01'",
                # Doğru filtre, UTC'ye göre gruplamayı düzeltmez.
                "SELECT strftime('%Y-%m', order_ts) AS month, COUNT(*) FROM orders "
                "WHERE date(order_ts, '+3 hours') >= '2025-01-01' GROUP BY month",
                # Kolonun gösterilmesi dönemin doğru hesaplandığını kanıtlamaz.
                "SELECT order_ts FROM orders WHERE date(order_ts) = '2025-03-01'",
            ],
        )

    def test_uncertain_conversions_are_logged_and_not_blocked(self):
        self.assert_undecided(
            "local_time",
            [
                "SELECT COUNT(*) FROM orders "
                "WHERE date(julianday(order_ts) + 0.125) = '2025-03-01'",
                "SELECT COUNT(*) FROM orders WHERE date(order_ts, 'localtime') = '2025-03-01'",
                "SELECT COUNT(*) FROM orders "
                "WHERE date(order_ts, 'start of month', '+3 hours') = '2025-03-01'",
                "SELECT COUNT(*) FROM orders WHERE order_ts >= '2025-02-28' "
                "AND date(order_ts, '+3 hours') >= '2025-03-01'",
                "SELECT COUNT(*) FROM orders WHERE order_ts >= '2025-03-01 09:30:00'",
            ],
        )


class DistinctValueTests(RuleTestCase):
    known_values = KnownValues(
        {"categories.name": ("Kır", "Kir", "Ev & Yaşam"), "returns.reason": ("Hasarlı",)}
    )

    def test_exact_matches_and_harmless_keys_are_accepted(self):
        self.assert_accepted(
            [
                "SELECT category_id FROM categories WHERE name = 'Kır'",
                "SELECT category_id FROM categories WHERE name IN ('Kır', 'Kir')",
                "SELECT category_id FROM categories WHERE tr_key(name) = tr_key('EV & YAŞAM')",
                "SELECT tr_key(reason), COUNT(*) FROM returns GROUP BY tr_key(reason)",
                "SELECT COUNT(*) FROM customers WHERE tr_key(city) = tr_key('kır')",
            ]
        )

    def test_merging_different_values_is_a_violation(self):
        self.assert_rejected(
            "distinct_values",
            [
                "SELECT category_id FROM categories WHERE tr_key(name) = tr_key('Kır')",
                "SELECT category_id FROM categories WHERE 'kir' = tr_key(name)",
                "SELECT category_id FROM categories WHERE tr_key(name) IN ('ev & yasam', 'kir')",
                "SELECT tr_key(name), COUNT(*) FROM categories GROUP BY tr_key(name)",
            ],
        )

    def test_unlisted_column_cannot_be_decided(self):
        self.known_values = NO_VALUES
        self.assert_undecided(
            "distinct_values",
            ["SELECT category_id FROM categories WHERE tr_key(name) = tr_key('Kır')"],
        )


class ExceptionTests(unittest.TestCase):
    ALL_ORDERS = f"SELECT SUM({AMOUNT}) FROM {ITEMS}"

    def test_requested_exception_affects_only_its_own_rule(self):
        sql = f"{self.ALL_ORDERS} WHERE date(o.order_ts) >= '2025-03-01'"
        question = "Mart cirosu, iptaller DÂHİL ne kadar?"
        exception = RuleException(rule="exclude_cancelled", user_words="iptaller dahil")
        self.assertEqual(violations(sql, "revenue", question), ["local_time", "exclude_cancelled"])
        self.assertEqual(violations(sql, "revenue", question, [exception]), ["local_time"])

    def test_exception_without_support_in_the_question_is_ignored(self):
        for words in ("iptaller dahil", "ne"):
            with self.subTest(words), self.assertLogs(LOGGER, "WARNING"):
                exception = RuleException(rule="exclude_cancelled", user_words=words)
                found = violations(self.ALL_ORDERS, "revenue", "Ciro ne kadar?", [exception])
                self.assertEqual(found, ["exclude_cancelled"])


class RevenueFormulaTests(RuleTestCase):
    metric = "revenue"
    VALID = "WHERE o.status <> 'cancelled'"

    def test_missing_or_misused_components_are_violations(self):
        self.assert_rejected(
            "revenue_formula",
            [
                f"SELECT SUM(oi.quantity * oi.unit_price) FROM {ITEMS} {self.VALID}",
                f"SELECT SUM(oi.unit_price - oi.discount_amount) FROM {ITEMS} {self.VALID}",
                f"SELECT SUM(oi.unit_price) FROM {ITEMS} {self.VALID}",
                f"SELECT SUM(oi.quantity * oi.unit_price + oi.discount_amount) "
                f"FROM {ITEMS} {self.VALID}",
                # Kolonun yalnız filtrede veya ayrı bir kolonda bulunması yeterli değildir.
                f"SELECT SUM(oi.quantity * oi.unit_price) FROM {ITEMS} {self.VALID} "
                "AND oi.discount_amount > 0",
                "SELECT SUM(oi.quantity), SUM(oi.unit_price - oi.discount_amount) "
                f"FROM {ITEMS} {self.VALID}",
            ],
        )

    def test_current_list_price_is_not_the_sale_price(self):
        sql = (
            "SELECT SUM(oi.quantity * p.list_price - oi.discount_amount) "
            f"FROM {ITEMS} JOIN products p ON p.product_id = oi.product_id {self.VALID}"
        )
        self.assertEqual(self.check(sql), ["revenue_formula"])

    def test_unclear_formulas_are_logged_and_not_blocked(self):
        self.assert_undecided(
            "revenue_formula",
            [
                # Brüt tutar ve indirim ayrı gösteriliyor, birleştirilmiyor.
                "SELECT SUM(oi.quantity * oi.unit_price), SUM(oi.discount_amount) "
                f"FROM {ITEMS} {self.VALID}",
                "SELECT SUM(oi.discount_amount) / SUM(oi.quantity * oi.unit_price) "
                f"FROM {ITEMS} {self.VALID}",
            ],
        )

    def test_dropping_valid_orders_is_a_violation_unless_the_user_named_a_status(self):
        for condition in (
            "o.status = 'delivered'",
            "o.status IN ('delivered', 'shipped')",
            "o.status <> 'cancelled' AND o.status = 'delivered'",
        ):
            sql = f"SELECT SUM({AMOUNT}) FROM {ITEMS} WHERE {condition}"
            with self.subTest(condition):
                self.assertEqual(
                    violations(sql, "revenue", "Mart cirosu ne kadar?"), ["exclude_cancelled"]
                )
                asked = "Teslim edilen siparişlerin cirosu ne kadar?"
                # Kullanıcı yalnız teslim edilenleri istediği için yoldakiler fazladır.
                expected = ["order_status"] if "shipped" in condition else []
                self.assertEqual(violations(sql, "revenue", asked), expected)

    def test_dropping_valid_orders_in_a_cte_is_a_violation(self):
        sql = (
            "WITH valid AS (SELECT * FROM orders WHERE status = 'delivered') "
            f"SELECT SUM({AMOUNT}) FROM order_items oi JOIN valid USING (order_id)"
        )
        self.assertEqual(self.check(sql), ["exclude_cancelled"])

    def test_delivered_total_may_be_shown_next_to_the_full_total(self):
        sql = (
            f"SELECT SUM({AMOUNT}), SUM({AMOUNT}) FILTER (WHERE o.status = 'delivered') "
            f"FROM {ITEMS} {self.VALID}"
        )
        self.assertEqual(self.check(sql), [])

    def test_gross_revenue_needs_an_explicit_request(self):
        sql = f"SELECT SUM(oi.quantity * oi.unit_price) FROM {ITEMS} {self.VALID}"
        words = "indirimler düşülmeden"
        exception = RuleException(rule="revenue_formula", user_words=words)
        self.assertEqual(violations(sql, "revenue", f"{words} ciro?", [exception]), [])


class RefundSignTests(RuleTestCase):
    metric = "net_revenue"
    LINES = f"SELECT 'satış' AS kind, {AMOUNT} AS amount FROM {ITEMS} WHERE o.status <> 'cancelled'"
    REFUNDS = "SELECT 'iade', refund_amount FROM returns"

    def test_added_refunds_are_violations(self):
        total = self.LINES.replace("'satış' AS kind, ", "")
        self.assert_rejected(
            "returns_separate",
            [
                f"SELECT (SELECT SUM(amount) FROM ({total})) "
                "+ (SELECT SUM(refund_amount) FROM returns)",
                f"SELECT SUM(amount) FROM ({total} UNION ALL SELECT refund_amount FROM returns)",
                f"SELECT (SELECT SUM(amount) FROM ({total})) "
                "- (SELECT -SUM(refund_amount) FROM returns)",
            ],
        )

    def test_unclear_signs_are_logged_and_not_blocked(self):
        rows = f"({self.LINES} UNION ALL {self.REFUNDS})"
        self.assert_undecided(
            "returns_separate",
            [
                f"SELECT SUM(CASE WHEN kind = 'satış' THEN amount ELSE -amount END) FROM {rows}",
                "SELECT SUM(amount) FILTER (WHERE kind = 'satış') "
                f"- SUM(amount) FILTER (WHERE kind = 'iade') FROM {rows}",
                f"SELECT kind, SUM(amount) FROM {rows} GROUP BY kind",
                "SELECT (SELECT SUM(refund_amount) FROM returns) / "
                f"(SELECT SUM(amount) FROM ({self.LINES}))",
                # Fark doğru ama yönü ters, iade satışa eklenmiyor.
                "SELECT (SELECT SUM(refund_amount) FROM returns) "
                f"- (SELECT SUM(amount) FROM ({self.LINES}))",
            ],
        )


class NumberComparisonTests(unittest.TestCase):
    """Beklenti elle yazılmaz, silinmiş hesabın sayılıp sayılmadığını SQLite söyler."""

    CONDITIONS = (
        "is_deleted <> 1",
        "is_deleted <> 1.0",
        "is_deleted = 1.0",
        "is_deleted = 0.0",
        "is_deleted = 1e0",
        "is_deleted = 01",
        "is_deleted = +0",
        "is_deleted <> -1",
        "is_deleted <> '1'",
        "is_deleted <> '1.0'",
        "is_deleted <> 'bir'",
        "1.0 <> is_deleted",
        "is_deleted IN (0.0)",
        "is_deleted NOT IN (1.0)",
        "is_deleted NOT IN ('1.0', 2)",
        "is_deleted IS NOT 1.0",
        "NOT is_deleted = 1.0",
        # İşlev ve CAST sonucunda SQLite'ın tür çevirmesi değişir.
        "COALESCE(is_deleted, 0) <> 1.0",
        "COALESCE(is_deleted, 0) <> '1'",
        "TRIM(is_deleted) <> 1",
        "TRIM(is_deleted) <> '1'",
        "CAST(is_deleted AS TEXT) <> '1.0'",
        "CAST(is_deleted AS TEXT) <> 1",
        "CAST(is_deleted AS INTEGER) <> '1.0'",
    )

    def test_verdict_agrees_with_sqlite(self):
        with contextlib.closing(sqlite3.connect(":memory:")) as connection:
            connection.execute("CREATE TABLE customers (is_deleted INTEGER)")
            connection.execute("INSERT INTO customers VALUES (1)")
            for condition in self.CONDITIONS:
                sql = f"SELECT COUNT(*) FROM customers WHERE {condition}"
                with self.subTest(condition), self.assertNoLogs(LOGGER, "INFO"):
                    [(deleted_count,)] = connection.execute(sql)
                    expected = ["exclude_deleted_customers"] if deleted_count else []
                    self.assertEqual(violations(sql, "customer_count"), expected)

    def test_number_never_matches_a_status_text(self):
        for value in ("1", "0.0"):
            sql = f"SELECT SUM({AMOUNT}) FROM {ITEMS} WHERE o.status <> {value}"
            self.assertEqual(violations(sql, "revenue"), ["exclude_cancelled"])

    def test_case_changing_functions_are_applied_exactly(self):
        # LOWER sonucu büyük harfli bir metne hiçbir zaman eşit olmaz, filtre etkisizdir.
        sql = f"SELECT SUM({AMOUNT}) FROM {ITEMS} WHERE LOWER(o.status) <> 'CANCELLED'"
        self.assertEqual(violations(sql, "revenue"), ["exclude_cancelled"])


class RobustnessTests(unittest.TestCase):
    def test_replies_without_sql_have_no_violations(self):
        reply = ModelReply(kind="refusal", refusal_reason="out_of_scope")
        self.assertEqual(find_violations(reply, "", NO_VALUES), [])

    def test_incomplete_function_calls_do_not_crash(self):
        for sql in (
            "SELECT substr(order_ts) FROM orders",
            "SELECT strftime(order_ts) FROM orders",
            "SELECT category_id FROM categories WHERE tr_key(name) = tr_key()",
        ):
            with self.subTest(sql):
                violations(sql)

    def test_long_cte_chain_is_checked_quickly(self):
        # Her adım bir öncekini iki kez kullandığı için bütün yolları gezmek 2^40 adım sürerdi.
        steps = [f"c0 AS (SELECT {AMOUNT} AS x FROM order_items oi)"]
        steps += [f"c{i} AS (SELECT x + x AS x FROM c{i - 1})" for i in range(1, 41)]
        sql = f"WITH {', '.join(steps)} SELECT SUM(x) FROM c40"
        started = time.monotonic()
        self.assertEqual(violations(sql, "revenue"), ["exclude_cancelled"])
        self.assertLess(time.monotonic() - started, 5)


if __name__ == "__main__":
    unittest.main()

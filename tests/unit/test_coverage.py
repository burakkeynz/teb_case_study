"""İstenen sipariş durumları ve müşteri hesapları ile sorgunun gerçekten saydıkları."""

import unittest

from kuzey.guardrails.policy import READABLE_COLUMNS
from kuzey.semantics.coverage import (
    CUSTOMER_FIELDS,
    CustomerScope,
    asked_customers,
    asked_statuses,
)
from tests.unit.test_review import AMOUNT, ITEMS, review

VALID = {"pending", "shipped", "delivered"}
SALES = f"SELECT SUM({AMOUNT}) {ITEMS} WHERE o.status"
ORDERS = "SELECT COUNT(*) FROM orders"
CUSTOMERS = "SELECT COUNT(*) FROM customers"


class CustomerFieldTests(unittest.TestCase):
    def test_every_readable_customer_attribute_can_be_requested(self):
        """Yeni bir kolon izin listesine eklenirse sorudaki adları da tanımlanmalıdır."""
        attributes = set(READABLE_COLUMNS["customers"]) - {"customer_id", "full_name"}
        self.assertEqual(set(CUSTOMER_FIELDS), {f"customers.{name}" for name in attributes})


class AskedStatusTests(unittest.TestCase):
    def test_named_statuses_are_read(self):
        for question, expected in (
            ("Teslim edilen siparişlerin cirosu?", {"delivered"}),
            ("Kargodaki ve teslim edilen siparişler?", {"shipped", "delivered"}),
            ("Bekleyen kaç sipariş var?", {"pending"}),
            ("Kaç sipariş iptal edildi?", {"cancelled"}),
            ("İptaller dahil kaç sipariş var?", VALID | {"cancelled"}),
            ("İptaller hariç kaç sipariş var?", VALID),
            ("İptal edilmeyen kaç sipariş var?", VALID),
            ("Kargo ücreti hariç ciro?", set()),
            ("Toplam ciro?", set()),
        ):
            with self.subTest(question):
                self.assertEqual(asked_statuses(question), expected)

    def test_unclear_wording_is_not_guessed(self):
        for question in (
            "Teslim edilmeyen siparişlerin cirosu?",
            "Tamamlanan siparişlerin cirosu?",
            "Teslim edilen siparişlerin oranı?",
            "Kaç sipariş verildi, kaçı iptal edildi?",
        ):
            with self.subTest(question):
                self.assertIsNone(asked_statuses(question))


class OrderStatusTests(unittest.TestCase):
    def test_revenue_must_cover_exactly_the_named_statuses(self):
        question = "Kargodaki ve teslim edilen siparişlerin cirosu?"
        for condition, expected in (
            ("IN ('delivered', 'shipped')", []),
            ("NOT IN ('pending', 'cancelled')", []),
            ("= 'delivered'", ["order_status"]),
            # İkinci koşul okunamıyor ama yoldakiler zaten kesin olarak dışarıda.
            ("= 'delivered' AND INSTR(o.status, 'd') > 0", ["order_status"]),
            ("<> 'cancelled'", ["order_status"]),
        ):
            with self.subTest(condition):
                self.assertEqual(review(question, f"{SALES} {condition}").violations, expected)

    def test_order_counts_follow_the_same_rule(self):
        for question, condition, expected in (
            ("Teslim edilen kaç sipariş var?", "WHERE status = 'delivered'", []),
            ("Teslim edilen kaç sipariş var?", "WHERE status = 'shipped'", ["order_status"]),
            ("Teslim edilen kaç sipariş var?", "", ["order_status"]),
            ("Kaç sipariş iptal edildi?", "WHERE status = 'cancelled'", []),
            ("İptaller dahil kaç sipariş var?", "WHERE status <> 'cancelled'", ["order_status"]),
            # Durum söylenmediyse sipariş sayısında varsayılan bir filtre yoktur.
            ("Kaç sipariş var?", "", []),
            ("Durumlara göre sipariş sayısı?", "GROUP BY status", []),
        ):
            with self.subTest(question, condition=condition):
                self.assertEqual(review(question, f"{ORDERS} {condition}").violations, expected)

    def test_conditional_and_split_totals_are_not_rejected(self):
        both = "Kargodaki ve teslim edilen siparişlerin cirosu?"
        filtered = f"{ORDERS.replace('(*)', '(*) FILTER (WHERE status = {!r})')}"
        for question, sql, undecided in (
            ("Teslim edilen kaç sipariş var?", filtered.format("delivered"), []),
            (
                "Teslim edilen kaç sipariş var?",
                "SELECT SUM(CASE WHEN status = 'delivered' THEN 1 ELSE 0 END) FROM orders",
                ["order_status"],
            ),
            (
                "İptaller dahil kaç sipariş var?",
                "SELECT SUM(CASE WHEN status = 'delivered' THEN 1 ELSE 0 END) FROM orders",
                ["order_status"],
            ),
            (both, f"SELECT ({SALES} = 'delivered') + ({SALES} = 'shipped')", ["order_status"]),
        ):
            with self.subTest(sql):
                metric = "revenue" if question == both else "order_count"
                result = review(question, sql, metric)
                self.assertEqual((result.violations, result.undecided), ([], undecided))

    def test_status_of_a_customer_group_is_not_the_status_of_the_sales(self):
        question = "Siparişi teslim edilen müşterilerin toplam cirosu?"
        group = "(SELECT customer_id FROM orders WHERE status = 'delivered')"
        result = review(question, f"{SALES} <> 'cancelled' AND o.customer_id IN {group}")
        self.assertEqual((result.violations, result.undecided), ([], ["order_status"]))


class CancelledFilterScopeTests(unittest.TestCase):
    """İptal filtresi ölçülen satışları mı, yalnız bir grubu mu eliyor?"""

    ALL = f"SELECT SUM({AMOUNT}) {ITEMS} WHERE"

    def test_filter_on_the_measured_orders_is_accepted(self):
        for condition in (
            "o.order_id IN (SELECT order_id FROM orders WHERE status <> 'cancelled')",
            """EXISTS (SELECT 1 FROM orders x
               WHERE x.order_id = o.order_id AND x.status <> 'cancelled')""",
        ):
            with self.subTest(condition):
                result = review("Toplam ciro?", f"{self.ALL} {condition}")
                self.assertEqual((result.violations, result.undecided), ([], []))
                self.assertIn("cancelled_excluded", result.facts)

    def test_filter_on_a_customer_or_product_group_is_a_violation(self):
        for condition in (
            "o.customer_id IN (SELECT customer_id FROM orders WHERE status <> 'cancelled')",
            """oi.product_id IN (SELECT i.product_id FROM order_items i
               JOIN orders x ON x.order_id = i.order_id WHERE x.status <> 'cancelled')""",
        ):
            with self.subTest(condition):
                result = review("Toplam ciro?", f"{self.ALL} {condition}")
                self.assertEqual(result.violations, ["exclude_cancelled"])
                self.assertNotIn("cancelled_excluded", result.facts)

    def test_unproven_scope_is_undecided(self):
        for condition in (
            "o.order_id NOT IN (SELECT order_id FROM orders WHERE status = 'cancelled')",
            "(SELECT x.status FROM orders x WHERE x.order_id = o.order_id) <> 'cancelled'",
        ):
            with self.subTest(condition):
                result = review("Toplam ciro?", f"{self.ALL} {condition}")
                self.assertEqual((result.violations, result.undecided), ([], ["exclude_cancelled"]))


class CustomerScopeTests(unittest.TestCase):
    def test_scope_is_read_from_the_question(self):
        for question, expected in (
            ("Kaç müşterimiz var?", CustomerScope.ACTIVE),
            ("Hesabı silinmemiş kaç müşteri var?", CustomerScope.ACTIVE),
            ("Silinmişler hariç kaç müşteri var?", CustomerScope.ACTIVE),
            ("Silinenleri sayma, kaç müşteri var?", CustomerScope.ACTIVE),
            ("Hesabı silinmiş kaç müşterimiz var?", CustomerScope.DELETED),
            ("Kaç müşteri hesabını sildi?", CustomerScope.DELETED),
            ("Silinenler dahil kaç müşteri var?", CustomerScope.ALL),
            ("Aktif ve silinmiş kaç müşteri var?", None),
            ("Kaç müşteri var, silinenler dahil mi?", None),
        ):
            with self.subTest(question):
                self.assertEqual(asked_customers(question), expected)

    def test_query_must_count_exactly_the_asked_accounts(self):
        filters = {
            CustomerScope.ACTIVE: "WHERE is_deleted = 0",
            CustomerScope.DELETED: "WHERE is_deleted = 1",
            CustomerScope.ALL: "",
        }
        questions = {
            CustomerScope.ACTIVE: "Kaç müşterimiz var?",
            CustomerScope.DELETED: "Hesabı silinmiş kaç müşterimiz var?",
            CustomerScope.ALL: "Silinenler dahil kaç müşterimiz var?",
        }
        for asked, question in questions.items():
            for counted, condition in filters.items():
                with self.subTest(question, counted=counted.name):
                    # Model istisna bildirmese de kapsam sorudan okunur.
                    result = review(question, f"{CUSTOMERS} {condition}")
                    expected = [] if counted is asked else ["exclude_deleted_customers"]
                    self.assertEqual(result.violations, expected)

    def test_every_way_of_counting_rows_is_understood(self):
        for count in ("COUNT(*)", "COUNT(1)", "SUM(1)", "COUNT(customer_id)"):
            sql = f"SELECT {count} FROM customers"
            with self.subTest(count):
                self.assertEqual(
                    review("Kaç müşteri var?", sql, "customer_count").violations,
                    ["exclude_deleted_customers"],
                )
                active = review("Kaç müşteri var?", f"{sql} WHERE is_deleted = 0", "customer_count")
                self.assertEqual((active.violations, active.undecided), ([], []))

    def test_unclear_scope_does_not_block_the_query(self):
        result = review("Aktif ve silinmiş kaç müşteri var?", CUSTOMERS)
        self.assertEqual((result.violations, result.undecided), ([], ["exclude_deleted_customers"]))


if __name__ == "__main__":
    unittest.main()

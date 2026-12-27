import contextlib
import sqlite3
import tempfile
import unittest
from pathlib import Path

from kuzey.config import QueryLimits
from kuzey.semantics.known_values import read_known_values
from tests.support import create_market_db


class KnownValueTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / "market.db"
        create_market_db(self.db)

    def read(self, script="", **limits):
        with contextlib.closing(sqlite3.connect(self.db)) as connection:
            connection.executescript(script)
        return read_known_values(self.db, QueryLimits(**limits))

    def test_short_lists_and_local_order_days_are_read(self):
        known = self.read()
        self.assertEqual(
            dict(known.values),
            {
                "categories.name": ("Akıllı", "Elektronik", "Kitap", "Telefon"),
                "orders.status": ("cancelled", "delivered", "pending", "shipped"),
                "returns.reason": ("R",),
                "orders.coupon_code": ("X",),
            },
        )
        # 31 Aralık 21:00 UTC, Türkiye'de ertesi gündür.
        self.assertEqual(
            (known.first_order_day, known.last_order_day), ("2025-01-01", "2026-01-01")
        )

    def test_customer_and_product_texts_are_never_listed(self):
        self.assertEqual(
            set(self.read().values),
            {"categories.name", "orders.status", "returns.reason", "orders.coupon_code"},
        )

    def test_unsuitable_column_is_omitted_as_a_whole(self):
        many = "".join(
            f"INSERT INTO categories VALUES ({i}, 'K{i}', NULL);" for i in range(500, 550)
        )
        for name, script in (
            ("long value", f"UPDATE categories SET name = '{'a' * 61}' WHERE category_id = 31"),
            ("several lines", "UPDATE categories SET name = 'a' || char(10) || 'b'"),
            ("address", "UPDATE categories SET name = 'x@ornek.test' WHERE category_id = 31"),
            ("too many values", many),
        ):
            with self.subTest(name):
                self.db.unlink()
                create_market_db(self.db)
                known = self.read(script)
                self.assertEqual(known.omitted, ("categories.name",))
                self.assertNotIn("categories.name", known.values)
                self.assertIn("orders.status", known.values)

    def test_row_limit_never_produces_a_partial_list(self):
        self.assertIn("categories.name", self.read(max_rows=3).omitted)

    def test_total_size_is_limited(self):
        script = "".join(
            f"INSERT INTO categories VALUES ({i}, '{i}{'k' * 55}', NULL);"
            f"INSERT INTO returns VALUES ({i}, 61, '2025-01-02', 1, '{i}{'r' * 55}', 1);"
            for i in range(500, 540)
        )
        known = self.read(script)
        self.assertEqual(known.omitted, ("returns.reason",))

    def test_similar_values_are_reported_and_not_merged(self):
        known = self.read(
            "INSERT INTO categories VALUES (501, 'KİTAP', NULL), (502, 'Kitap ', NULL)"
        )
        self.assertEqual(known.similar_values("categories.name"), [("Kitap", "Kitap ", "KİTAP")])
        self.assertEqual(known.spellings("categories.name", "telefon"), ("Telefon",))

    def test_empty_database_has_no_values_or_days(self):
        known = self.read(
            "DELETE FROM returns; DELETE FROM order_items; DELETE FROM orders; "
            "DELETE FROM categories;"
        )
        self.assertEqual(known.values["categories.name"], ())
        self.assertIsNone(known.last_order_day)


if __name__ == "__main__":
    unittest.main()

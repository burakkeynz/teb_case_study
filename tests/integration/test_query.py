"""Metin, AST, SQLite ve sonuç denetimini birlikte dener."""

import contextlib
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from kuzey import query
from kuzey.config import QueryLimits
from kuzey.errors import ErrorCode, QueryError
from tests.support import ALLOWED_QUERIES, create_market_db, file_digest


class RunQueryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / "pazar.db"
        create_market_db(self.db)

    def run_query(self, sql):
        return query.run_query(self.db, sql, QueryLimits())

    def test_reporting_queries_pass_every_layer_and_leave_the_file_unchanged(self):
        before = file_digest(self.db)
        for name, sql in ALLOWED_QUERIES.items():
            with self.subTest(name):
                self.run_query(sql)
        self.assertEqual(file_digest(self.db), before)

    def test_values_are_returned_as_stored(self):
        result = self.run_query(
            "SELECT order_id, coupon_code FROM orders ORDER BY order_id LIMIT 2"
        )
        self.assertEqual(result.columns, ["order_id", "coupon_code"])
        self.assertEqual(result.rows, [(81, None), (82, "X")])
        self.assertFalse(result.truncated)

    def test_rejected_sql_never_reaches_the_database(self):
        with mock.patch.object(query, "execute_query") as execute:
            for sql in ("DELETE FROM orders", "SELECT email FROM customers", "SELECT 'a@b.co'"):
                with self.subTest(sql), self.assertRaises(QueryError):
                    self.run_query(sql)
        execute.assert_not_called()

    def test_address_hidden_in_free_text_is_blocked(self):
        with contextlib.closing(sqlite3.connect(self.db)) as connection:
            connection.execute("UPDATE products SET description = 'Bilgi: destek@ornek.test'")
            connection.commit()
        with self.assertRaises(QueryError) as caught:
            self.run_query("SELECT description FROM products")
        self.assertEqual(caught.exception.code, ErrorCode.PRIVACY)
        self.assertNotIn("destek", str(caught.exception))

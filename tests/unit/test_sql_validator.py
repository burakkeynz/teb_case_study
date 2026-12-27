"""AST denetimi. Hiçbir test veritabanı açmaz çünkü bu katman tek başına yeterli olmalıdır."""

import time
import unittest

from kuzey.config import QueryLimits
from kuzey.errors import ErrorCode, QueryError
from kuzey.guardrails.sql_validator import validate_sql
from tests.support import ALLOWED_QUERIES

MAX_BYTES = QueryLimits().max_sql_bytes


class SqlValidatorTests(unittest.TestCase):
    def assert_rejected(self, code, queries):
        for sql in queries:
            with self.subTest(sql[:120]):
                with self.assertRaises(QueryError) as caught:
                    validate_sql(sql, MAX_BYTES)
                self.assertEqual(caught.exception.code, code)

    def test_reporting_queries_are_accepted(self):
        for name, sql in ALLOWED_QUERIES.items():
            with self.subTest(name):
                validate_sql(sql, MAX_BYTES)

    def test_anything_but_one_read_query_is_a_policy_violation(self):
        self.assert_rejected(
            ErrorCode.POLICY,
            [
                "DELETE FROM orders",
                "UPDATE products SET list_price = 0",
                "INSERT INTO categories VALUES (1, 'x', NULL)",
                "REPLACE INTO categories VALUES (1, 'x', NULL)",
                "WITH x AS (SELECT 1) DELETE FROM orders",
                "DROP TABLE orders",
                "ALTER TABLE orders ADD COLUMN x",
                "CREATE TABLE x (y)",
                "CREATE TRIGGER t AFTER INSERT ON orders BEGIN DELETE FROM orders; END",
                "ATTACH DATABASE 'x.db' AS x",
                "PRAGMA query_only = OFF",
                "VACUUM INTO 'x.db'",
                "EXPLAIN SELECT 1",
                "BEGIN",
                "SELECT 1; DELETE FROM orders",
                "SELECT 1; SELECT 2",
            ],
        )

    def test_text_that_is_not_a_query_is_a_syntax_error(self):
        self.assert_rejected(
            ErrorCode.SYNTAX,
            [
                "",
                "  ",
                "-- yorum",
                "SELEC x",
                "merhaba",
                "SELECT FROM WHERE",
                "SELECT ?",
                "SELECT :x",
            ],
        )

    def test_restricted_column_is_found_wherever_it_is_used(self):
        self.assert_rejected(
            ErrorCode.AUTHORIZATION,
            [
                "SELECT email FROM customers",
                'SELECT "EMAIL" FROM customers',
                "SELECT c.email AS city FROM customers c",
                "SELECT * FROM customers",
                "SELECT c.* FROM orders o JOIN customers c ON c.customer_id = o.customer_id",
                "SELECT x FROM (SELECT email AS x FROM customers)",
                "WITH c AS (SELECT * FROM customers) SELECT full_name FROM c",
                "WITH c(a, x) AS (SELECT city, email FROM customers) SELECT x FROM c",
                "SELECT 1 FROM customers WHERE email LIKE 'a%'",
                "SELECT COUNT(*) FROM customers GROUP BY email",
                "SELECT full_name FROM customers ORDER BY email",
                "SELECT COUNT(*) OVER (PARTITION BY email) FROM customers",
                "SELECT (SELECT c.email) FROM customers c",
                "SELECT order_id FROM orders UNION SELECT email FROM customers",
                "WITH g(email) AS (SELECT 'x') SELECT city FROM customers JOIN g USING (email)",
                "WITH g(email) AS (SELECT 'x') SELECT full_name FROM customers NATURAL JOIN g",
            ],
        )

    def test_schema_names_and_table_functions_are_rejected(self):
        self.assert_rejected(
            ErrorCode.AUTHORIZATION,
            [
                "SELECT full_name FROM main.customers",
                "SELECT COUNT(*) FROM temp.customers",
                "SELECT * FROM pragma_table_info('customers')",
                "SELECT value FROM json_each('[1]')",
                "SELECT 1 WHERE 1 IN generate_series(1, 9)",
            ],
        )

    def test_functions_outside_the_allowlist_are_rejected(self):
        for call in (
            "load_extension('x')",
            "LOAD_EXTENSION('x')",
            '"load_extension"(1)',
            "readfile('x')",
            "randomblob(9)",
            "char(64)",
            "hex(city)",
            "json_extract('{}', '$')",
            "'{}' -> 'a'",
            "sqlite_version()",
        ):
            with self.subTest(call):
                with self.assertRaises(QueryError) as caught:
                    validate_sql(f"SELECT {call} FROM customers", MAX_BYTES)
                self.assertEqual(caught.exception.code, ErrorCode.AUTHORIZATION)

    def test_unknown_names_are_schema_errors_with_the_name(self):
        for sql, name in (
            ("SELECT x FROM secrets", "secrets"),
            ("SELECT sql FROM sqlite_master", "sqlite_master"),
            ("SELECT price FROM products", "price"),
            ('SELECT order_id FROM orders WHERE status = "delivered"', "delivered"),
            ("SELECT rowid FROM customers", "rowid"),
        ):
            with self.subTest(sql):
                with self.assertRaises(QueryError) as caught:
                    validate_sql(sql, MAX_BYTES)
                self.assertEqual(caught.exception.code, ErrorCode.SCHEMA)
                self.assertEqual(caught.exception.hint, name)

    def test_costly_sql_is_rejected_quickly(self):
        """SQLite'ın süre sınırı denetimi kapsamadığı için denetim kendi süresini sınırlamalıdır."""
        chain = "".join(f", a{i}+a{i} AS a{i + 1}" for i in range(40))
        joins = " ".join(f"NATURAL JOIN orders o{i}" for i in range(500))
        for name, sql in {
            "length": "SELECT '" + "x" * MAX_BYTES + "'",
            "nesting": "SELECT " + "(" * 3000 + "1" + ")" * 3000,
            "nodes": "SELECT 1" + "+1" * 10_000,
            "alias expansion": f"SELECT order_id AS a0{chain} FROM orders",
            "joins": f"SELECT COUNT(*) FROM orders {joins}",
        }.items():
            with self.subTest(name):
                start = time.monotonic()
                with self.assertRaises(QueryError):
                    validate_sql(sql, MAX_BYTES)
                self.assertLess(time.monotonic() - start, 2)

    def test_rejected_sql_does_not_reach_logs_or_the_exception_chain(self):
        for sql in (
            "VACUUM INTO 'gizli'",
            "SELECT 'gizli' FROM (",
            'SELECT "gizli metin" FROM orders',
        ):
            with self.subTest(sql), self.assertNoLogs():
                with self.assertRaises(QueryError) as caught:
                    validate_sql(sql, MAX_BYTES)
                error = caught.exception
                self.assertNotIn("gizli", f"{error} {error.hint}")
                self.assertTrue(
                    error.__cause__ is None
                    and error.__suppress_context__
                    or error.__context__ is None
                )

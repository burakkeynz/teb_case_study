"""SQLite katmanı. Sorgular AST denetiminden geçmeden doğrudan yürütücüye verilir."""

import contextlib
import dataclasses
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from kuzey.config import QueryLimits
from kuzey.database import connection as connection_module
from kuzey.database import executor
from kuzey.database.catalog import check_database
from kuzey.database.connection import open_database
from kuzey.database.executor import execute_query
from kuzey.errors import ErrorCode, InputError, QueryError
from tests.support import ALLOWED_QUERIES, create_market_db, file_digest

ENDLESS = "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n) SELECT {} FROM n"


class DatabaseTestCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.db = self.folder / "pazar yeri #1?.db"
        create_market_db(self.db)
        self.limits = QueryLimits()

    def change_db(self, script):
        with contextlib.closing(sqlite3.connect(self.db)) as connection:
            connection.executescript(script)

    def execute(self, sql, **limits):
        return execute_query(self.db, sql, dataclasses.replace(self.limits, **limits))

    def error_of(self, sql, **limits):
        with self.assertRaises(QueryError) as caught:
            self.execute(sql, **limits)
        return caught.exception


class AuthorizationTests(DatabaseTestCase):
    def test_reporting_queries_run(self):
        for name, sql in ALLOWED_QUERIES.items():
            with self.subTest(name):
                self.assertTrue(self.execute(sql).columns)

    def test_writes_are_denied_and_the_file_does_not_change(self):
        before = file_digest(self.db)
        for sql in (
            "DELETE FROM orders",
            "DELETE FROM main.orders",
            "UPDATE products SET list_price = 0",
            "INSERT INTO categories VALUES (1, 'x', NULL)",
            "WITH x AS (SELECT 1) DELETE FROM orders",
            "DROP TABLE orders",
            "DROP VIEW orders",
            "CREATE TABLE x (y)",
            "CREATE TEMP TABLE x (y)",
            "ATTACH DATABASE 'yeni.db' AS x",
            "PRAGMA query_only = OFF",
            "PRAGMA database_list",
            "BEGIN",
            f"VACUUM INTO '{self.folder / 'kopya.db'}'",
            "SELECT 1; DELETE FROM orders",
        ):
            with self.subTest(sql):
                self.error_of(sql)
        self.assertEqual(file_digest(self.db), before)
        self.assertEqual([path.name for path in self.folder.iterdir()], [self.db.name])

    def test_trusted_connection_cannot_write_either(self):
        """Authorizer olmadan da dosya salt okunurdur."""
        with open_database(self.db, self.limits) as (connection, schema):
            with self.assertRaisesRegex(sqlite3.OperationalError, "readonly"):
                connection.execute("CREATE TEMP TABLE x (y)")  # query_only
            connection.execute("PRAGMA query_only = OFF")
            with self.assertRaisesRegex(sqlite3.OperationalError, "readonly"):
                connection.execute(f"DELETE FROM {schema}.orders")

    def test_restricted_column_cannot_be_read(self):
        guess = "WITH g(email) AS (SELECT 'x')"
        for sql in (
            "SELECT email FROM customers",
            "SELECT x FROM (SELECT email AS x FROM customers)",
            "SELECT 1 FROM customers WHERE email LIKE 'k%'",
            "SELECT email FROM main.customers",
            f"{guess} SELECT email FROM g FULL JOIN customers USING (email)",
            f"{guess} SELECT email FROM g FULL JOIN main.customers USING (email)",
        ):
            with self.subTest(sql):
                self.error_of(sql)

    def test_schema_name_changes_on_every_connection(self):
        with (
            open_database(self.db, self.limits) as (_, first),
            open_database(self.db, self.limits) as (_, second),
        ):
            self.assertNotEqual(first, second)

    def test_natural_join_does_not_compare_the_restricted_column(self):
        sql = """WITH g(email) AS (SELECT 'kisi94@ornek.test')
            SELECT COUNT(*) FROM customers NATURAL JOIN g"""
        # E-posta görünseydi yalnız bir müşteri eşleşirdi.
        self.assertEqual(self.execute(sql).rows, [(4,)])

    def test_wildcard_returns_only_readable_columns(self):
        self.assertNotIn("email", self.execute("SELECT * FROM customers").columns)

    def test_other_tables_and_metadata_are_denied(self):
        self.change_db("CREATE TABLE secrets (x); CREATE VIEW leak AS SELECT email FROM customers;")
        for sql in (
            "SELECT x FROM secrets",
            "SELECT COUNT(*) FROM secrets",
            "SELECT * FROM leak",
            "SELECT COUNT(*) FROM leak",
            "SELECT sql FROM sqlite_master",
            "SELECT sql FROM sqlite_temp_master",
            "SELECT COUNT(*) FROM sqlite_master",
            "SELECT name FROM pragma_table_info('customers')",
            "SELECT * FROM pragma_database_list",
            "SELECT value FROM json_each('[1]')",
        ):
            with self.subTest(sql):
                self.error_of(sql)

    def test_turkish_key_works_in_every_new_connection(self):
        sql = "SELECT customer_id FROM customers WHERE tr_key(city) = tr_key('istanbul')"
        for _ in range(2):
            self.assertEqual(self.execute(sql).rows, [(91,), (92,)])

    def test_missing_cities_do_not_match_each_other(self):
        self.change_db("UPDATE customers SET city = ' ' WHERE customer_id = 94")
        sql = "SELECT COUNT(*) FROM customers WHERE tr_key(city) {}"
        self.assertEqual(self.execute(sql.format("IS NULL")).rows, [(2,)])
        self.assertEqual(self.execute(sql.format("= tr_key('')")).rows, [(0,)])

    def test_turkish_key_is_deterministic_for_sqlite(self):
        # SQLite yalnız deterministik işlevi sabit argümanla bir kez çalıştırır.
        calls = []

        def counting_key(value):
            calls.append(value)
            return value

        with mock.patch.object(connection_module, "tr_key", counting_key):
            self.execute("SELECT customer_id FROM customers WHERE city = tr_key('x')")
        self.assertEqual(calls, ["x"])

    def test_functions_outside_the_allowlist_are_denied(self):
        for call in ("load_extension('x')", "randomblob(9)", "char(64)", "hex('a')", "'{}' -> 'a'"):
            with self.subTest(call):
                self.assertEqual(self.error_of(f"SELECT {call}").code, ErrorCode.AUTHORIZATION)


class LimitTests(DatabaseTestCase):
    def test_rows_beyond_the_limit_are_cut_and_reported(self):
        for limit, rows, truncated in ((4, 4, True), (5, 5, False), (6, 5, False)):
            with self.subTest(limit=limit):
                result = self.execute("SELECT order_id FROM orders", max_rows=limit)
                self.assertEqual((len(result.rows), result.truncated), (rows, truncated))

    def test_endless_query_is_cut_at_the_row_limit(self):
        result = self.execute(ENDLESS.format("i"))
        self.assertEqual((len(result.rows), result.truncated), (1000, True))

    def test_timeout_covers_execution_and_fetching(self):
        slow_first_row = ENDLESS.format("COUNT(*)")
        slow_later_row = ENDLESS.format("i") + " WHERE i < 3 OR i < 0"
        for sql in (slow_first_row, slow_later_row):
            with self.subTest(sql):
                start = time.monotonic()
                self.assertEqual(self.error_of(sql, timeout_seconds=0.2).code, ErrorCode.TIMEOUT)
                self.assertLess(time.monotonic() - start, 2)

    def test_result_is_rejected_when_time_runs_out_during_a_short_query(self):
        """Bu sorgular SQLite'ın süre denetimine uğramayacak kadar kısadır."""
        for sql in (
            "SELECT order_id FROM orders WHERE 0",
            "SELECT COUNT(*) FROM orders",
            "SELECT order_id FROM orders",
        ):
            with self.subTest(sql):
                clock = mock.Mock(**{"monotonic.return_value": 0.0})

                @contextlib.contextmanager
                def open_and_watch(*args, sql=sql, clock=clock):
                    def expire(statement):
                        if statement == sql:
                            clock.monotonic.return_value = 5.0

                    with open_database(*args) as (connection, schema):
                        connection.set_trace_callback(expire)
                        yield connection, schema

                with (
                    mock.patch.object(executor, "time", clock),
                    mock.patch.object(executor, "open_database", open_and_watch),
                ):
                    error = self.error_of(sql, timeout_seconds=5.0, max_rows=1)
                self.assertEqual(error.code, ErrorCode.TIMEOUT)

    def test_large_values_are_rejected(self):
        for sql in (
            "SELECT replace(printf('%.60000c', 'x'), 'x', 'yy')",
            "SELECT group_concat(i) FROM (" + ENDLESS.format("i") + " LIMIT 50000)",
        ):
            with self.subTest(sql):
                self.assertEqual(self.error_of(sql).code, ErrorCode.LIMIT)

    def test_total_size_is_limited(self):
        sql = ENDLESS.format("printf('%.100c', 'ş')")
        result = self.execute(sql, max_result_bytes=1050)
        self.assertTrue(result.truncated)
        self.assertLessEqual(sum(len(row[0].encode()) for row in result.rows), 1050)
        # Hiç satır sığmazsa boş liste "kayıt yok" sanılırdı.
        self.assertEqual(self.error_of(sql, max_result_bytes=10).code, ErrorCode.LIMIT)

    def test_values_that_json_cannot_hold_are_rejected(self):
        for value in ("x'00'", "9e999"):
            with self.subTest(value):
                self.assertEqual(self.error_of(f"SELECT {value}").code, ErrorCode.DATABASE)


class ErrorTests(DatabaseTestCase):
    def test_sqlite_errors_become_codes_without_their_text(self):
        for sql, code, hint in (
            ("", ErrorCode.SYNTAX, None),
            ("SELEC 'gizli'", ErrorCode.SYNTAX, None),
            ("SELECT price FROM products", ErrorCode.SCHEMA, "price"),
            ("SELECT customer_id FROM customers, orders", ErrorCode.SCHEMA, "customer_id"),
            ('SELECT "gizli metin" FROM orders', ErrorCode.SCHEMA, None),
            ("SELECT ?", ErrorCode.POLICY, None),
        ):
            with self.subTest(sql):
                error = self.error_of(sql)
                self.assertEqual((error.code, error.hint), (code, hint))
                self.assertNotIn("gizli", str(error))
                self.assertIsNone(error.__cause__)

    def test_locked_database_fails_after_the_lock_timeout(self):
        with contextlib.closing(sqlite3.connect(self.db)) as writer:
            writer.execute("BEGIN EXCLUSIVE")
            start = time.monotonic()
            error = self.error_of("SELECT COUNT(*) FROM orders", lock_timeout_seconds=0.1)
            self.assertLess(time.monotonic() - start, 1)
        self.assertEqual(error.code, ErrorCode.DATABASE)

    def test_connection_is_closed_after_success_and_failure(self):
        opened = []
        connect = sqlite3.connect

        def record(*args, **kwargs):
            opened.append(connect(*args, **kwargs))
            return opened[-1]

        with mock.patch.object(connection_module.sqlite3, "connect", record):
            self.execute("SELECT COUNT(*) FROM orders")
            self.error_of("SELECT email FROM customers")
            self.error_of(ENDLESS.format("COUNT(*)"), timeout_seconds=0.05)
        self.assertEqual(len(opened), 3)
        for connection in opened:
            with self.assertRaisesRegex(sqlite3.ProgrammingError, "closed"):
                connection.execute("SELECT 1")


class SchemaTests(DatabaseTestCase):
    def test_query_fails_when_the_file_lacks_an_unrelated_table_or_column(self):
        for change in ("ALTER TABLE returns DROP COLUMN reason;", "DROP TABLE returns;"):
            with self.subTest(change):
                self.change_db(change)
                error = self.error_of("SELECT COUNT(*) FROM orders")
                self.assertEqual(error.code, ErrorCode.DATABASE)

    def test_schema_cannot_change_between_the_check_and_the_query(self):
        find_missing = executor.find_missing

        def check_then_interfere(*args):
            missing = find_missing(*args)
            with contextlib.closing(sqlite3.connect(self.db, timeout=0)) as writer:
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    writer.execute("DROP TABLE returns")
            return missing

        with mock.patch.object(executor, "find_missing", check_then_interfere):
            self.assertEqual(self.execute("SELECT COUNT(*) FROM returns").rows, [(2,)])

    def test_expected_schema_with_extra_objects_is_accepted(self):
        self.change_db("CREATE TABLE extra (x); ALTER TABLE orders ADD COLUMN note TEXT;")
        check_database(self.db, self.limits)

    def test_unusable_files_are_input_errors(self):
        not_a_database = self.folder / "metin.db"
        not_a_database.write_text("veritabanı değil " * 100, encoding="utf-8")
        empty = self.folder / "boş.db"
        empty.touch()
        for path in (not_a_database, empty, self.folder / "yok.db"):
            with self.subTest(path.name), self.assertRaises(InputError):
                check_database(path, self.limits)
        self.assertFalse((self.folder / "yok.db").exists())

    def test_missing_names_are_reported(self):
        self.change_db("ALTER TABLE orders RENAME COLUMN status TO state;")
        with self.assertRaisesRegex(InputError, "orders.status"):
            check_database(self.db, self.limits)
        self.change_db("DROP TABLE orders;")
        with self.assertRaisesRegex(InputError, "orders"):
            check_database(self.db, self.limits)

    def test_view_in_place_of_a_table_is_rejected(self):
        self.change_db("""ALTER TABLE customers RENAME TO people;
            CREATE VIEW customers AS SELECT customer_id, email AS full_name, city, signup_date,
            is_deleted FROM people;""")
        with self.assertRaisesRegex(InputError, "customers"):
            check_database(self.db, self.limits)

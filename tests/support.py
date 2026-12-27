"""Veritabanı testlerinin ortak hazırlığı."""

import contextlib
import hashlib
import os
import sqlite3
from pathlib import Path
from unittest import mock

FIXTURE = Path(__file__).parent / "fixtures" / "market.sql"

# Raporlamada gereken yazımlar. Güvenlik denetimi bunların hiçbirini engellememeli.
ALLOWED_QUERIES = {
    "count": "SELECT COUNT(*) FROM customers",
    "wildcard": "SELECT * FROM orders",
    "qualified wildcard": "SELECT o.* FROM orders AS o",
    "distinct": "SELECT DISTINCT status FROM orders",
    "count distinct": "SELECT COUNT(DISTINCT customer_id) FROM orders",
    "inner join": """SELECT c.full_name, o.order_id FROM customers c
        JOIN orders o ON o.customer_id = c.customer_id""",
    "left join": """SELECT c.customer_id, COUNT(o.order_id) FROM customers c
        LEFT JOIN orders o ON o.customer_id = c.customer_id GROUP BY c.customer_id""",
    "using": "SELECT full_name, order_id FROM customers JOIN orders USING (customer_id)",
    "having": """SELECT customer_id, COUNT(*) AS n FROM orders
        GROUP BY customer_id HAVING n > 1 ORDER BY n DESC""",
    "case": """SELECT SUM(CASE WHEN status = 'cancelled' AND shipping_fee > 0 THEN 1 ELSE 0 END)
        FROM orders""",
    "local time": """SELECT strftime('%Y-%m', datetime(order_ts, '+3 hours')) AS month, COUNT(*)
        FROM orders WHERE date(order_ts, '+3 hours') >= date('2025-01-01') GROUP BY month""",
    "aggregates": """SELECT ROUND(SUM(quantity * unit_price - discount_amount), 2), AVG(unit_price),
        MIN(unit_price), MAX(unit_price), TOTAL(quantity) FROM order_items""",
    "filtered aggregate": "SELECT COUNT(*) FILTER (WHERE status = 'delivered') FROM orders",
    "window": """SELECT order_id, ROW_NUMBER() OVER (PARTITION BY customer_id ORDER BY order_ts),
        SUM(shipping_fee) OVER w FROM orders WINDOW w AS (ORDER BY order_id)""",
    "from subquery": """SELECT name FROM (SELECT name, RANK() OVER (ORDER BY list_price) AS r
        FROM products) WHERE r = 1""",
    "correlated subquery": """SELECT full_name FROM customers c WHERE NOT EXISTS
        (SELECT 1 FROM orders WHERE customer_id = c.customer_id)""",
    "cte": """WITH spent AS (SELECT order_id, SUM(unit_price) AS total_price FROM order_items
        GROUP BY order_id) SELECT o.status, s.total_price FROM orders o JOIN spent s
        ON s.order_id = o.order_id""",
    "cte named like a table": "WITH orders AS (SELECT 1 AS n) SELECT n FROM orders",
    "recursive cte": """WITH RECURSIVE tree(id) AS (
        SELECT category_id FROM categories WHERE name = 'Elektronik'
        UNION ALL SELECT c.category_id FROM categories c JOIN tree ON c.parent_id = tree.id)
        SELECT COUNT(*) FROM products WHERE category_id IN (SELECT id FROM tree)""",
    "union all": """SELECT order_id AS id FROM orders UNION ALL
        SELECT return_id FROM returns ORDER BY id""",
    "null handling": "SELECT COALESCE(city, ''), IFNULL(city, 0), NULLIF(city, '') FROM customers",
    "text": """SELECT UPPER(TRIM(city)) || ' ' || LENGTH(city), CAST(customer_id AS TEXT)
        FROM customers WHERE city LIKE '%i%' OR REPLACE(city, 'İ', 'i') GLOB 'i*'""",
    "turkish key": "SELECT COUNT(*) FROM customers WHERE tr_key(city) = tr_key('İSTANBUL')",
    "keywords inside text": "SELECT COUNT(*) FROM orders WHERE status = 'delete; drop table x'",
    "trailing semicolon and comment": "SELECT COUNT(*) FROM orders; -- son",
    "upper case names": "SELECT CITY FROM CUSTOMERS",
}


def create_market_db(path):
    """Sentetik verili bir dosya oluşturur. Müşterilere sahte e-posta yazar."""
    with contextlib.closing(sqlite3.connect(path)) as connection:
        connection.executescript(FIXTURE.read_text(encoding="utf-8"))
        connection.execute("UPDATE customers SET email = 'kisi' || customer_id || '@ornek.test'")
        connection.commit()


def ignore_system_proxy(test_case):
    """Sahte taşıyıcı kullanan testi makinenin proxy ayarından yalıtır.

    HTTP kütüphanesi, taşıyıcı verilse bile ortamdaki proxy'yi onun önüne koyar. NO_PROXY=*
    macOS ve Windows'un sistem ayarını da devre dışı bırakır. Uygulama bu ayarlara uymayı
    sürdürür.
    """
    environ = mock.patch.dict(os.environ, {"NO_PROXY": "*", "no_proxy": "*"})
    environ.start()
    test_case.addCleanup(environ.stop)


def file_digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()

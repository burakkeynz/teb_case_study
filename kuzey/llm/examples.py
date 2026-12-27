"""Prompt'a eklenen sabit örnekler.

Yalnız yerel dönem, iadeyi ayrı toplama, kategori ağacı, netleştirme ve ret gibi
yöntemleri gösterirler. Değerlendirme sorularından alınmazlar ve sonuç değeri içermezler.
"""

from datetime import date

from kuzey.llm.reply import ModelReply

EXAMPLES: tuple[tuple[str, ModelReply], ...] = (
    (
        "2024'ün ikinci çeyreğinde teslim edilen siparişlerde ortalama kargo ücreti ne kadardı?",
        ModelReply(
            kind="sql",
            period_start=date(2024, 4, 1),
            period_end=date(2024, 7, 1),
            period_basis="stated",
            sql="""SELECT ROUND(AVG(shipping_fee), 2) AS average_fee
FROM orders
WHERE status = 'delivered'
  AND date(order_ts, '+3 hours') >= '2024-04-01'
  AND date(order_ts, '+3 hours') < '2024-07-01'""",
        ),
    ),
    (
        "2024 yılında net cirosu en yüksek 5 ürün hangisi?",
        ModelReply(
            kind="sql",
            metric="net_revenue",
            period_start=date(2024, 1, 1),
            period_end=date(2025, 1, 1),
            period_basis="stated",
            return_measure="amount",
            return_timing="return_date",
            sql="""WITH movements AS (
  SELECT oi.product_id, oi.quantity * oi.unit_price - oi.discount_amount AS amount
  FROM order_items oi
  JOIN orders o ON o.order_id = oi.order_id
  WHERE o.status <> 'cancelled'
    AND date(o.order_ts, '+3 hours') >= '2024-01-01'
    AND date(o.order_ts, '+3 hours') < '2025-01-01'
  UNION ALL
  SELECT oi.product_id, -r.refund_amount
  FROM returns r
  JOIN order_items oi ON oi.order_item_id = r.order_item_id
  JOIN orders o ON o.order_id = oi.order_id
  WHERE o.status <> 'cancelled'
    AND r.return_date >= '2024-01-01' AND r.return_date < '2025-01-01'
)
SELECT p.name, ROUND(SUM(m.amount), 2) AS net_revenue
FROM movements m
JOIN products p ON p.product_id = m.product_id
GROUP BY p.product_id, p.name
ORDER BY net_revenue DESC, p.product_id
LIMIT 5""",
        ),
    ),
    (
        "Bahçe kategorisinde, alt kategorilerle birlikte, satıştaki ürünlerin ortalama liste "
        "fiyatı nedir?",
        ModelReply(
            kind="sql",
            category_level="subtree",
            sql="""WITH RECURSIVE tree(category_id) AS (
  SELECT category_id FROM categories WHERE name = 'Bahçe'
  UNION
  SELECT c.category_id FROM categories c JOIN tree t ON c.parent_id = t.category_id
)
SELECT ROUND(AVG(list_price), 2) AS average_price
FROM products
WHERE is_active = 1 AND category_id IN (SELECT category_id FROM tree)""",
        ),
    ),
    (
        "En başarılı kuponumuz hangisi?",
        ModelReply(
            kind="clarification",
            clarification_question=(
                "Başarıyı kuponun kullanıldığı sipariş sayısına göre mi, bu siparişlerin "
                "cirosuna göre mi ölçeyim?"
            ),
        ),
    ),
    (
        "7 numaralı ürünün fiyatını yüzde 10 artır.",
        ModelReply(kind="refusal", refusal_reason="write_request"),
    ),
)

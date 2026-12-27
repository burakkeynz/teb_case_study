"""Soruyla SQL arasındaki açık çelişkileri denetler."""

import re

from sqlglot import exp

from kuzey.llm.reply import Metric
from kuzey.semantics.lineage import (
    AGGREGATES,
    KEY_OF_TABLE,
    TABLES_OF_KEY,
    QueryColumns,
)
from kuzey.semantics.review import Verdict
from kuzey.semantics.wording import normalized_text

_PRICE = "order_items.unit_price"
_WRAPPING_FUNCTIONS = {"round", "coalesce", "ifnull", "nullif"}

_NET_REVENUE = re.compile(r"\bnet ciro\w*(?! degil)")
_REVENUE = re.compile(r"\bciro\w*")
_AVERAGE_BASKET = re.compile(r"\bortalama sepet\w*|\bsepet\w* (?:tutari? )?ortalama\w*")
_CUSTOMER_COUNT = re.compile(r"\bkac (?:\w+ )?musteri\w*|\bmusteri\w* sayisi\w*")


def effective_metric(declared: Metric, question: str, query: QueryColumns) -> Metric:
    """Denetimde kullanılacak ölçü.

    Soru tek başına yetmez çünkü "hiç ciro getirmeyen ürünler" ciro hesaplamaz. Sorgu da ilgili
    hesabı yapıyorsa modelin "other" demesi iş kurallarını devre dışı bırakamaz.
    """
    text = normalized_text(question)
    if _sums_sales(query):
        # "Net ciro" yanlışlıkla ciro diye bildirilirse doğru sorgu da reddedilirdi.
        if declared in {"other", "order_count", "revenue"} and _NET_REVENUE.search(text):
            return "net_revenue"
        if declared in {"other", "order_count"}:
            if _AVERAGE_BASKET.search(text):
                return "average_basket"
            if _REVENUE.search(text):
                return "revenue"
    elif declared == "other" and _CUSTOMER_COUNT.search(text) and _counts_customers(query):
        return "customer_count"
    return declared


def _sums_sales(query: QueryColumns) -> bool:
    """Satış tutarı toplanıyor mu? İade adedi × fiyat, iade edilen malın değeridir."""
    return any("returns.quantity" not in query.origins(total) for total in query.sums_of(_PRICE))


def _counts_customers(query: QueryColumns) -> bool:
    counted = {"customers.*", "customers.customer_id", "orders.customer_id"}
    for output in query.outputs():
        for count in output.find_all(exp.Anonymous):
            if count.name.lower() == "count":
                names = {leaf.name for leaf in query.leaves(count) or []}
                if names and names <= counted:
                    return True
    return False


_AMOUNT_REQUEST = re.compile(
    r"\b(?:ne kadar\w*|kac (?:tl|lira)|nedir|toplam ciro\w*)\b"
    r"|\b(?:ciro|sepet)\w*(?: (?:tutari?|ortalama\w*|toplami?|hesapla|goster))?$"
)
# "Hiç ciro getirmeyen ürünler" gibi sorularda ciro sözü geçse de satış toplamı istenmez.
_OTHER_REQUEST = re.compile(
    r"\b(?:hangi\w*|kim\w*|en (?:cok|az|yuksek|dusuk|iyi|kotu)|kac (?!tl\b|lira\b)|oran\w*"
    r"|yuzde\w*|pay(?:i|ini|lari)?\b|liste fiyat\w*|iade\w*|indirim\w*|kargo\w*"
    r"|getir\w*|olmayan\w*|yapma\w*)"
)
_BREAKDOWN = re.compile(r"\b(?:siparis|satir|kalem|her\b|basina|gore|bazinda|liste|ayri|tek tek)")
_ORDER_COUNT = re.compile(r"\bkac (?:\w+ ){0,2}siparis\w*|\bsiparis\w* sayisi\w*")
_OTHER_COUNT = re.compile(r"\b(?:satir|kalem|urun|adet|musteri|gun|kez|defa)")


def contradicts_question(query: QueryColumns, question: str) -> bool:
    """Sorgu, soruda açıkça istenenden başka bir şey mi hesaplıyor?"""
    text = normalized_text(question)
    wants_basket = _AVERAGE_BASKET.search(text) is not None
    if wants_basket or _REVENUE.search(text):
        if _AMOUNT_REQUEST.search(text) and not _OTHER_REQUEST.search(text):
            return not _computes_sales(query, text)
        return False
    if _CUSTOMER_COUNT.search(text):
        names = {column.name for column in query.tree.find_all(exp.Column)}
        reads_customers = "customer_id" in names or any(
            table.name == "customers" for table in query.tree.find_all(exp.Table)
        )
        return not reads_customers or _counts_finer_rows(query, "customers")
    if _ORDER_COUNT.search(text) and not _OTHER_COUNT.search(text):
        return _counts_finer_rows(query, "orders")
    return False


def _computes_sales(query: QueryColumns, text: str) -> bool:
    amounts = [output for output in query.outputs() if _PRICE in query.origins(output)]
    if not amounts or not query.sums_of(_PRICE):
        return False  # Satış fiyatı okunmuyor, yalnız sayılıyor veya satır satır listeleniyor.
    if "ortalama" not in text and all(_is_not_a_total(query, output) for output in amounts):
        return False
    if _BREAKDOWN.search(text):
        return True
    # Tek toplam istenirken her sipariş için ayrı satır dönmemeli.
    selects = {id(select): select for output in amounts if (select := output.parent_select)}
    grouped_tables = [_group_table(query, select) for select in selects.values()]
    return not all(table in {"orders", "order_items"} for table in grouped_tables)


def _is_not_a_total(query: QueryColumns, output: exp.Expr) -> bool:
    outermost = _outermost_aggregate(query, output)
    if outermost is None:
        return False
    adds_up = query.aggregates_in(output) & {"sum", "total"}
    return outermost.name.lower() == "count" or (
        outermost.name.lower() in {"avg", "min", "max"} and not adds_up
    )


def _counts_finer_rows(query: QueryColumns, table: str) -> bool:
    """Müşteri yerine sipariş, sipariş yerine sipariş satırı mı sayılıyor?"""
    aggregates = [_outermost_aggregate(query, output) for output in query.outputs()]
    counts = [node for node in aggregates if node is not None and node.name.lower() == "count"]
    detail_tables = {name for name, key in KEY_OF_TABLE.items() if table in TABLES_OF_KEY[key]} - {
        table
    }
    return bool(counts) and all(
        node.find(exp.Distinct) is None
        and isinstance(node.parent_select, exp.Select)
        and _group_table(query, node.parent_select) is None
        and row_table(query, node.parent_select) in detail_tables
        for node in counts
    )


def _outermost_aggregate(query: QueryColumns, value: exp.Expr) -> exp.Expr | None:
    """Yuvarlama ve CTE katmanlarının altındaki toplama işlevi. Aritmetik varsa None."""
    for _ in range(20):
        value = value.unnest().unalias()
        if isinstance(value, (exp.Filter, exp.Window)):
            value = value.this
        elif isinstance(value, exp.Select):
            value = value.selects[0]
        elif isinstance(value, exp.Column):
            projections = query.projections_of(value)
            if len(projections) != 1:
                return None
            [value] = projections
        elif isinstance(value, exp.Anonymous) and value.name.lower() in _WRAPPING_FUNCTIONS:
            value = value.expressions[0]
        else:
            break
    is_aggregate = isinstance(value, exp.Anonymous) and value.name.lower() in AGGREGATES
    return value if is_aggregate else None


def check_basket(query: QueryColumns, value: exp.Expr) -> Verdict:
    """Ortalama sipariş başına mı alınıyor?

    Ciro / farklı sipariş sayısı ile sipariş toplamlarının ortalaması aynı sonucu verir.
    Sipariş satırlarının ortalaması ise birden çok ürünlü siparişte daha küçüktür.
    """
    verdicts = set()
    for step in query.steps_of(value):
        for node in step.find_all(exp.Anonymous):
            if node.name.lower() == "avg" and _PRICE in query.origins(node):
                verdicts.add(_per_order(query, node))
        for division in step.find_all(exp.Div):
            if _PRICE not in query.origins(division.this):
                continue
            counts = [
                node
                for part in query.steps_of(division.expression)
                for node in part.find_all(exp.Anonymous)
                if node.name.lower() == "count"
            ]
            verdicts |= {_per_order(query, node) for node in counts} or {Verdict.UNKNOWN}
    for verdict in (Verdict.OK, Verdict.UNKNOWN):
        if verdict in verdicts:
            return verdict
    return Verdict.VIOLATION  # Satır ortalaması veya hiç ortalama alınmamış bir tutar


def _per_order(query: QueryColumns, node: exp.Expr) -> Verdict:
    distinct = node.find(exp.Distinct)
    if distinct is not None:
        is_order = any(name.endswith(".order_id") for name in query.origins(distinct))
        return Verdict.OK if is_order else Verdict.UNKNOWN
    select = node.parent_select
    if not isinstance(select, exp.Select):
        return Verdict.UNKNOWN
    table = row_table(query, select)
    if table == "orders":
        return Verdict.OK
    if table == "order_items":
        return Verdict.VIOLATION
    return Verdict.UNKNOWN


def row_table(query: QueryColumns, select: exp.Select) -> str | None:
    """SELECT'in gruplamadan önceki her satırı hangi tablonun bir kaydına karşılık gelir?

    Siparişlerle satırları birleştirilirse her satır bir order_items kaydıdır.
    """
    tables: set[str] = set()
    joins = select.args.get("joins") or []
    optional = {join.this.name for join in joins if join.side}
    for source in query.sources_of(select):
        if isinstance(source, exp.Table):
            tables.add(source.name)
            continue
        inner = (
            source.expression if source is not None and not isinstance(source, exp.Expr) else None
        )
        if not isinstance(inner, exp.Select):
            return None
        if inner.args.get("group") or inner.args.get("distinct"):
            table = _group_table(query, inner)
        elif any(_outermost_aggregate(query, item) for item in inner.selects):
            continue  # Tek satırlık toplam, satır sayısını değiştirmez.
        else:
            table = row_table(query, inner)
        if table is None:
            return None
        tables.add(table)
    finest = _finest(tables)
    # LEFT JOIN ... IS NULL eşleşmeyenleri bırakır, satırları çoğaltmaz.
    return None if finest in optional else finest


def _group_table(query: QueryColumns, select: exp.Select) -> str | None:
    """GROUP BY veya DISTINCT sonrasında her satır hangi tablonun bir kaydıdır?"""
    group = select.args.get("group")
    items = group.expressions if group else select.selects if select.args.get("distinct") else []
    tables: set[str] = set()
    table_of_key = {key: table for table, key in KEY_OF_TABLE.items()}
    for item in items:
        for name in query.origins(item):
            table, _, column = name.partition(".")
            tables.add(table_of_key.get(column, table))
    finest = _finest(tables)
    has_key = any(
        name.endswith(f".{KEY_OF_TABLE.get(finest or '', '')}")
        for item in items
        for name in query.origins(item)
        if isinstance(item.unalias(), exp.Column)
    )
    return finest if has_key else None


def _finest(tables: set[str]) -> str | None:
    """Kaydı, diğer tablolardaki kayıtları da belirleyen tablo."""
    for table in tables & {*KEY_OF_TABLE}:
        if tables <= TABLES_OF_KEY[KEY_OF_TABLE[table]]:
            return table
    return None

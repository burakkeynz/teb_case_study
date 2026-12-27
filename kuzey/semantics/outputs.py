"""Sonuç kolonlarının Türkçe adını ve birimini, okundukları tablo kolonlarından bulur.

Modelin yazdığı takma ad doğrulanmamış metindir ve "net_ciro" adı hesabın net ciro olduğunu
göstermez. Anlaşılamayan kolona "değer" denir ve birim yazılmaz.
"""

from dataclasses import dataclass

from sqlglot import exp

from kuzey.llm.reply import Metric
from kuzey.semantics.lineage import QueryColumns
from kuzey.semantics.metric import check_basket
from kuzey.semantics.period import date_grain
from kuzey.semantics.review import OutputColumn, Unit, Verdict

_COLUMN_LABELS = {
    "customers.customer_id": "müşteri numarası",
    "customers.full_name": "müşteri",
    "customers.city": "şehir",
    "customers.signup_date": "kayıt günü",
    "orders.order_id": "sipariş numarası",
    "orders.customer_id": "müşteri numarası",
    "orders.order_ts": "sipariş zamanı (UTC)",
    "orders.status": "sipariş durumu",
    "orders.coupon_code": "kupon",
    "orders.shipping_fee": "kargo ücreti",
    "order_items.order_item_id": "satır numarası",
    "order_items.order_id": "sipariş numarası",
    "order_items.product_id": "ürün numarası",
    "order_items.quantity": "satış adedi",
    "order_items.unit_price": "satış fiyatı",
    "order_items.discount_amount": "indirim tutarı",
    "products.product_id": "ürün numarası",
    "products.name": "ürün",
    "products.category_id": "kategori numarası",
    "products.list_price": "liste fiyatı",
    "products.description": "ürün açıklaması",
    "categories.category_id": "kategori numarası",
    "categories.name": "kategori",
    "categories.parent_id": "üst kategori numarası",
    "returns.return_id": "iade numarası",
    "returns.order_item_id": "satır numarası",
    "returns.return_date": "iade günü",
    "returns.quantity": "iade adedi",
    "returns.reason": "iade nedeni",
    "returns.refund_amount": "iade tutarı",
}
_COUNT_LABELS = {
    "customers.*": "müşteri sayısı",
    "customers.customer_id": "müşteri sayısı",
    "orders.customer_id": "müşteri sayısı",
    "orders.*": "sipariş sayısı",
    "orders.order_id": "sipariş sayısı",
    "order_items.order_id": "sipariş sayısı",
    "products.*": "ürün sayısı",
    "products.product_id": "ürün sayısı",
    "order_items.product_id": "ürün sayısı",
    "categories.*": "kategori sayısı",
    "categories.category_id": "kategori sayısı",
    "returns.*": "iade kaydı sayısı",
    "returns.return_id": "iade kaydı sayısı",
}
_MONEY = {
    "orders.shipping_fee",
    "order_items.unit_price",
    "order_items.discount_amount",
    "products.list_price",
    "returns.refund_amount",
}
_QUANTITIES = {"order_items.quantity", "returns.quantity"}
_SALES = {"order_items.unit_price", "order_items.quantity", "order_items.discount_amount"}
_GRAIN_LABELS = {"year": "yıl", "month": "ay", "day": "gün"}
_AGGREGATE_PREFIXES = {"avg": "ortalama ", "min": "en düşük ", "max": "en yüksek "}
# Girdisinin birimini koruyan işlevler.
_UNIT_KEEPING = set("sum total avg min max round coalesce ifnull nullif abs".split())
_WRAPPERS = (exp.Paren, exp.Alias, exp.Cast, exp.Subquery, exp.Filter, exp.Window)


@dataclass(frozen=True, slots=True)
class _Kind:
    """unit None ise sabit sayıdır ve yanındaki değerin birimini değiştirmez."""

    unit: Unit | None


_PLAIN = _Kind("number")
_LITERAL = _Kind(None)


def describe_outputs(query: QueryColumns, metric: Metric) -> tuple[OutputColumn, ...]:
    columns = []
    for parts in query.output_columns():
        # UNION'ın parçaları farklı şeyler gösteriyorsa ortak bir ad veya birim yoktur.
        descriptions = {_describe(query, part.unalias(), metric) for part in parts}
        columns.append(
            descriptions.pop() if len(descriptions) == 1 else OutputColumn("değer", None)
        )
    return tuple(columns)


def hidden_rankings(query: QueryColumns, metric: Metric) -> tuple[str, ...]:
    """Sıralamayı belirleyen ama sonuçta görünmeyen toplam veya sayıların adları."""
    shown = {column.label for column in describe_outputs(query, metric)}
    labels: list[str] = []
    for order in query.tree.find_all(exp.Order):
        key = _aliased_value(order.expressions[0].this)
        if query.aggregates_in(key):
            labels.append(_describe(query, key, metric).label)
    return tuple(dict.fromkeys(label for label in labels if label not in shown))


def _aliased_value(key: exp.Expr) -> exp.Expr:
    """ORDER BY içindeki takma adın gösterdiği ifade."""
    select = key.find_ancestor(exp.Select)
    if isinstance(key, exp.Column) and not key.table and select is not None:
        for projection in select.selects:
            if projection.alias == key.name:
                return projection.unalias()
    return key


def _describe(query: QueryColumns, value: exp.Expr, metric: Metric) -> OutputColumn:
    grain = date_grain(query, value)
    if grain in _GRAIN_LABELS:
        return OutputColumn(_GRAIN_LABELS[grain], None)
    source = _carried_column(query, value)
    if source is not None and source not in _MONEY | _QUANTITIES:
        return OutputColumn(_COLUMN_LABELS.get(source, "değer"), None)
    unit = _Units(query).unit_of(value)
    if unit is None:
        return OutputColumn("değer", None)
    return OutputColumn(_label(query, value, unit, metric), unit)


def _carried_column(query: QueryColumns, value: exp.Expr) -> str | None:
    """İfade bir tablo kolonunu değiştirmeden taşıyorsa adı."""
    return query.once("carried column", value, lambda: _find_carried(query, value))


def _find_carried(query: QueryColumns, value: exp.Expr) -> str | None:
    value = value.unnest().unalias()
    if not isinstance(value, exp.Column):
        return None
    name = query.table_column(value)
    if name is not None:
        return name
    names = {_carried_column(query, projection) for projection in query.projections_of(value)}
    return names.pop() if len(names) == 1 else None


def _label(query: QueryColumns, value: exp.Expr, unit: Unit, metric: Metric) -> str:
    if unit == "percent":
        return "oran"
    if unit == "number":
        return "değer"
    names = query.origins(value)
    if unit == "count":
        return _count_label(query, value, names)
    if names & {"order_items.unit_price"}:
        return _sales_label(query, value, names, metric)
    amounts = names & _MONEY
    if len(amounts) != 1 or _divides(query, value):
        return "tutar"
    [amount] = amounts
    return _aggregate_prefix(query, value) + _COLUMN_LABELS[amount]


def _count_label(query: QueryColumns, value: exp.Expr, names: set[str]) -> str:
    if names and names <= _QUANTITIES and len(names) == 1:
        return _COLUMN_LABELS[names.pop()]
    counts = list(value.find_all(exp.Anonymous))
    if any(node.name.lower() == "count" for node in counts):
        leaves = query.leaves(value) or []
        if any(leaf.name.endswith("*") and leaf.selects[0].args.get("joins") for leaf in leaves):
            return "kayıt sayısı"  # JOIN sonrasında satırlar sipariş veya müşteri değildir.
        labels = {_COUNT_LABELS.get(leaf.name) for leaf in leaves}
        label = labels.pop() if len(labels) == 1 else None
        is_distinct = value.find(exp.Distinct) is not None
        if label and (is_distinct or all(leaf.name.endswith(".*") for leaf in leaves)):
            return label
        return "kayıt sayısı"
    return "adet"


def _sales_label(query: QueryColumns, value: exp.Expr, names: set[str], metric: Metric) -> str:
    formula = names & (_MONEY | _QUANTITIES)
    if metric == "average_basket" and check_basket(query, value) is Verdict.OK:
        return "ortalama sepet tutarı"
    if _divides(query, value):
        return "tutar"
    # Sipariş toplamlarının ortalaması da bir ortalamadır, ciro değildir.
    aggregates = query.aggregates_in(value) & {*_AGGREGATE_PREFIXES}
    if aggregates:
        return f"{_AGGREGATE_PREFIXES[aggregates.pop()]}tutar" if len(aggregates) == 1 else "tutar"
    if formula == _SALES:
        return "ciro"
    is_net = formula == _SALES | {"returns.refund_amount"}
    if is_net and query.signs_of(value, "returns.refund_amount") == {-1}:
        return "net ciro"
    return "tutar"


def _divides(query: QueryColumns, value: exp.Expr) -> bool:
    return any(step.find(exp.Div) for step in query.steps_of(value))


def _aggregate_prefix(query: QueryColumns, value: exp.Expr) -> str:
    aggregates = query.aggregates_in(value) - {"count"}
    return _AGGREGATE_PREFIXES.get(aggregates.pop(), "") if len(aggregates) == 1 else ""


class _Units:
    """Birim hesabı: TL + TL = TL, TL / adet = TL, TL / TL = oran."""

    def __init__(self, query: QueryColumns) -> None:
        self._query = query
        self._known: dict[int, _Kind] = {}

    def unit_of(self, value: exp.Expr) -> Unit | None:
        try:
            unit = self._kind(value).unit
        except RecursionError:
            return None
        if unit == "percent" and not _is_scaled(self._query, value):
            return "number"  # 0,25 gibi yüzle çarpılmamış oran
        return unit

    def _kind(self, node: exp.Expr) -> _Kind:
        known = self._known.get(id(node))
        if known is None:
            # Özyinelemeli CTE kendine dönerse belirsiz sayılır.
            self._known[id(node)] = _PLAIN
            known = self._known[id(node)] = self._find_kind(node)
        return known

    def _find_kind(self, node: exp.Expr) -> _Kind:
        if isinstance(node, exp.Literal):
            return _LITERAL
        if isinstance(node, exp.Null):
            return _LITERAL
        if isinstance(node, exp.Column):
            name = self._query.table_column(node)
            if name is None:
                return self._common(self._query.projections_of(node))
            if name in _MONEY:
                return _Kind("money")
            return _Kind("count") if name in _QUANTITIES else _PLAIN
        if isinstance(node, (*_WRAPPERS, exp.Neg)):
            return self._kind(node.this)
        if isinstance(node, exp.Select):
            return self._common(node.selects[:1])
        if isinstance(node, (exp.Add, exp.Sub)):
            return self._common([node.this, node.expression])
        if isinstance(node, exp.Case):
            branches = [branch.args["true"] for branch in node.args["ifs"]]
            default = node.args.get("default")
            return self._common([*branches, *([default] if default is not None else [])])
        if isinstance(node, (exp.Mul, exp.Div)):
            return self._combine(node)
        if isinstance(node, exp.Anonymous):
            name = node.name.lower()
            if name == "count":
                return _Kind("count")
            if name in _UNIT_KEEPING and node.expressions:
                return self._kind(node.expressions[0])
        return _PLAIN

    def _common(self, nodes: list[exp.Expr]) -> _Kind:
        kinds = {self._kind(node) for node in nodes} - {_LITERAL}
        return kinds.pop() if len(kinds) == 1 else _PLAIN

    def _combine(self, node: exp.Binary) -> _Kind:
        left, right = self._kind(node.this), self._kind(node.expression)
        if right == _LITERAL:
            return left
        if isinstance(node, exp.Mul):
            if left == _LITERAL:
                return right
            kinds = {left, right}
            return _Kind("money") if kinds == {_Kind("money"), _Kind("count")} else _PLAIN
        if left == right and left != _PLAIN:
            return _Kind("percent")
        return left if left == _Kind("money") and right == _Kind("count") else _PLAIN


def _is_scaled(query: QueryColumns, value: exp.Expr) -> bool:
    """Oran 100 ile çarpılmış mı?"""
    return any(
        literal.name in {"100", "100.0"} and isinstance(literal.parent, exp.Mul)
        for step in query.steps_of(value)
        for literal in step.find_all(exp.Literal)
    )

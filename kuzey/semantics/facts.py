"""Cevapta kullanıcıya söylenebilecek, sorgunun kendisinden kanıtlanan bilgiler.

Kural kararından daha katıdır ve sonuçtaki her tutarın veya sayının koşula uyduğu gösterilemezse
bilgi verilmez.
"""

from collections.abc import Callable

from sqlglot import exp

from kuzey.semantics.filters import Value, lets_through
from kuzey.semantics.lineage import (
    Leaf,
    QueryColumns,
    RowLink,
    condition_parts,
    is_in_condition,
)
from kuzey.semantics.period import DATE_COLUMNS, has_date_limit, limiting_dates
from kuzey.semantics.review import Fact

_PRICE = "order_items.unit_price"
_DISCOUNT = "order_items.discount_amount"
_REFUND = "returns.refund_amount"
_SHIPPING = "orders.shipping_fee"
_OTHER_STATUSES = ("pending", "shipped", "delivered")


def proven_facts(query: QueryColumns) -> frozenset[Fact]:
    leaves = query.output_leaves()
    if leaves is None:
        return frozenset()
    facts = _status_facts(query, leaves) | _customer_facts(query, leaves) | _amount_facts(query)
    facts |= _return_date_facts(query, leaves)
    has_orders = any(leaf.table in {"orders", "order_items"} for leaf in leaves)
    if has_orders and not has_date_limit(query):
        facts.add("no_date_limit")
    if _walks_down_categories(query):
        facts.add("subcategories_included")
    if reads_returns(query):
        facts.add("date_limited" if _is_limited_by_date(query) else "no_date_limit")
        if _shows_own_category(query, leaves):
            facts.add("own_category_only")
    return frozenset(facts)


def reads_returns(query: QueryColumns) -> bool:
    return any(table.name == "returns" for table in query.tree.find_all(exp.Table))


def _is_limited_by_date(query: QueryColumns) -> bool:
    """Tarih satır seçiyor mu? Yalnız gösterilen veya gruplanan tarih sınır değildir."""
    return any(_affects_rows(query, name) for name in DATE_COLUMNS)


def _status_facts(query: QueryColumns, leaves: list[Leaf]) -> set[Fact]:
    sold = [leaf for leaf in leaves if leaf.table in {"orders", "order_items"}]
    if not sold:
        return set()
    name = "orders.status"
    if not _affects_rows(query, name):
        return {"cancelled_included"}
    if all(_excludes(query, leaf, name, "cancelled") for leaf in sold):
        return {"cancelled_excluded"}
    if all(_excludes(query, leaf, name, status) for leaf in sold for status in _OTHER_STATUSES):
        return {"only_cancelled"}
    return set()


def _customer_facts(query: QueryColumns, leaves: list[Leaf]) -> set[Fact]:
    counted = [leaf for leaf in leaves if leaf.name.endswith((".customer_id", "customers.*"))]
    if not counted:
        return set()
    if not _affects_rows(query, "customers.is_deleted"):
        return {"deleted_included"}
    if all(_excludes(query, leaf, "customers.is_deleted", 1) for leaf in counted):
        return {"deleted_excluded"}
    return set()


def _return_date_facts(query: QueryColumns, leaves: list[Leaf]) -> set[Fact]:
    """İadenin dönemi iade gününden mi, siparişin tarihinden mi geliyor?"""
    dates = [limiting_dates(query, leaf) for leaf in leaves if leaf.table == "returns"]
    if dates and all(names == {"returns.return_date"} for names in dates):
        return {"returns_by_return_date"}
    if dates and all(names == {"orders.order_ts"} for names in dates):
        return {"returns_by_order_date"}
    return set()


def _amount_facts(query: QueryColumns) -> set[Fact]:
    sales = [output for output in query.outputs() if _PRICE in query.origins(output)]
    if not sales:
        return set()
    facts: set[Fact] = set()

    def in_every_sale(test: Callable[[exp.Expr], bool]) -> bool:
        return all(test(output) for output in sales)

    if in_every_sale(lambda output: _REFUND not in query.origins(output)):
        facts.add("returns_not_subtracted")
    elif in_every_sale(lambda output: query.signs_of(output, _REFUND) == {-1}):
        facts.add("returns_subtracted")
    if in_every_sale(lambda output: _SHIPPING not in query.origins(output)):
        facts.add("shipping_excluded")
    elif in_every_sale(lambda output: query.signs_of(output, _SHIPPING) == {1}):
        facts.add("shipping_added")
    if in_every_sale(lambda output: _DISCOUNT not in query.origins(output)):
        facts.add("discount_not_subtracted")
    return facts


def _affects_rows(query: QueryColumns, name: str) -> bool:
    """Kolon satır seçiminde veya koşullu hesapta kullanılıyor mu?"""
    return any(
        is_in_condition(column, query.tree) or column.find_ancestor(exp.Case, exp.Filter)
        for column in query.uses_of(name)
    )


def _excludes(query: QueryColumns, leaf: Leaf, name: str, value: Value) -> bool:
    """Bu yoldan okunan satırlarda name kolonu value olabilir mi? Olamazsa True."""
    table = name.split(".")[0]
    return any(
        lets_through(column, value) is False and query.link_of(leaf, column, table) is RowLink.OWN
        for column in query.uses_of(name)
        if column.find_ancestor(exp.Filter) is None
    )


def _shows_own_category(query: QueryColumns, leaves: list[Leaf]) -> bool:
    """Gösterilen kategori, ürünün doğrudan bağlı olduğu satırdan mı okunuyor?"""
    names = [leaf for leaf in leaves if leaf.name == "categories.name"]
    return bool(names) and all(_joins_product(query, leaf) for leaf in names)


def _joins_product(query: QueryColumns, leaf: Leaf) -> bool:
    select = leaf.selects[-1]
    # Dış JOIN satır elemez ama kategoriyi yine ürüne bağlar.
    outer = [join.args.get("on") for join in select.args.get("joins") or [] if join.side == "LEFT"]
    for part in [*condition_parts(select), *outer]:
        if not isinstance(part, exp.EQ):
            continue
        left, right = part.this.unnest(), part.expression.unnest()
        for category, product in ((left, right), (right, left)):
            if (
                isinstance(category, exp.Column)
                and category.table == leaf.sources[-1]
                and query.table_column(category) == "categories.category_id"
                and isinstance(product, exp.Column)
                and query.origins(product) == {"products.category_id"}
            ):
                return True
    return False


def _walks_down_categories(query: QueryColumns) -> bool:
    """Özyinelemeli CTE üst kategoriden alt kategorilere mi iniyor?"""
    for equality in query.tree.find_all(exp.EQ):
        left, right = equality.this.unnest(), equality.expression.unnest()
        if not (isinstance(left, exp.Column) and isinstance(right, exp.Column)):
            continue
        for parent, carried in ((left, right), (right, left)):
            if (
                query.table_column(parent) == "categories.parent_id"
                and query.table_column(carried) is None
                and query.origins(carried) == {"categories.category_id"}
                and _is_recursive(parent)
                and _returns_child(query, parent)
            ):
                return True
    return False


def _returns_child(query: QueryColumns, parent: exp.Column) -> bool:
    """Adım, üstü eşleşen satırın kendi kimliğini mi taşıyor? Aksi halde ağaçta inilmez."""
    step = parent.parent_select
    if not isinstance(step, exp.Select):
        return False
    return any(
        isinstance(value, exp.Column)
        and value.table == parent.table
        and query.table_column(value) == "categories.category_id"
        for value in (projection.unalias() for projection in step.selects)
    )


def _is_recursive(node: exp.Expr) -> bool:
    cte = node.find_ancestor(exp.CTE)
    return cte is not None and any(table.name == cte.alias for table in cte.find_all(exp.Table))

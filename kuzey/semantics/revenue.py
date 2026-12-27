"""Ciro, net ciro ve ortalama sepet denetimleri."""

from sqlglot import exp

from kuzey.llm.reply import Metric
from kuzey.semantics.coverage import check_cancelled, check_named_statuses
from kuzey.semantics.lineage import QueryColumns, is_in_condition
from kuzey.semantics.metric import check_basket
from kuzey.semantics.review import Verdict

_PRICE = "order_items.unit_price"
_QUANTITY = "order_items.quantity"
_DISCOUNT = "order_items.discount_amount"
_REFUND = "returns.refund_amount"
_SHIPPING = "orders.shipping_fee"


def check_revenue(
    query: QueryColumns, question: str, metric: Metric, exceptions: set[str]
) -> dict[str, Verdict]:
    """Kullanıcının istediği istisnada kural kalkmaz, istenen hesabın yapıldığı aranır."""
    wants_net = metric == "net_revenue" or "returns_separate" in exceptions
    include_cancelled = "exclude_cancelled" in exceptions
    sales = query.sums_of(_PRICE)
    verdicts = {
        "revenue_formula": _check_revenue_formula(query, "revenue_formula" in exceptions),
        "exclude_cancelled": check_cancelled(query, sales, question, is_excepted=include_cancelled),
        "shipping_excluded": (
            _check_shipping_added(query)
            if "shipping_excluded" in exceptions
            else _check_shipping(query)
        ),
        "returns_separate": _check_returns(query, wants_net),
    }
    statuses = check_named_statuses(query, sales, question, is_sales=True)
    if statuses is not None:
        verdicts["order_status"] = statuses
    if metric == "average_basket":
        verdicts["average_basket"] = _check_average_basket(query)
        # Paydadaki sipariş sayısı da aynı siparişleri kapsamalı.
        orders = [node for node in query.counts_and_sums() if node.name.lower() == "count"]
        if check_cancelled(query, orders, question, include_cancelled) is Verdict.VIOLATION:
            verdicts["exclude_cancelled"] = Verdict.VIOLATION
    return verdicts


def _check_average_basket(query: QueryColumns) -> Verdict:
    """Sonuçtaki tutarlardan birinin sipariş başına ortalama olması yeter."""
    amounts = [output for output in query.outputs() if _PRICE in query.origins(output)]
    verdicts = {check_basket(query, amount) for amount in amounts}
    for verdict in (Verdict.OK, Verdict.UNKNOWN, Verdict.VIOLATION):
        if verdict in verdicts:
            return verdict
    return Verdict.UNKNOWN


def _check_revenue_formula(query: QueryColumns, is_gross: bool) -> Verdict:
    """Ciro adet × birim fiyattan indirim düşülerek hesaplanmalı.

    is_gross, kullanıcının indirim düşülmemiş tutarı istediğini bildirir. Adet yine gerekir.
    """
    discount = _check_discount(query)
    if is_gross:
        discount = Verdict.VIOLATION if _is_calculated(query, _DISCOUNT) else Verdict.OK
    verdicts = (_check_quantity(query), discount)
    if not _is_calculated(query, _PRICE) or Verdict.VIOLATION in verdicts:
        return Verdict.VIOLATION
    return Verdict.UNKNOWN if Verdict.UNKNOWN in verdicts else Verdict.OK


def _is_calculated(query: QueryColumns, name: str) -> bool:
    """Kolon, filtre koşulları dışında bir yerde okunuyor mu?"""
    return any(not is_in_condition(column, query.tree) for column in query.uses_of(name))


def _combines_price(query: QueryColumns, operation: exp.Expr, other: str) -> bool:
    """Fiyat ile aranan kolon aynı işlemin karşılıklı taraflarında mı?"""
    left = query.origins(operation.this)
    right = query.origins(operation.expression)
    return (_PRICE in left and other in right) or (other in left and _PRICE in right)


def _check_quantity(query: QueryColumns) -> Verdict:
    if any(_combines_price(query, product, _QUANTITY) for product in query.tree.find_all(exp.Mul)):
        return Verdict.OK
    amounts = [names for names in query.output_origins() if _PRICE in names]
    if not amounts or any(_QUANTITY in names for names in amounts):
        return Verdict.UNKNOWN
    return Verdict.VIOLATION


def _check_discount(query: QueryColumns) -> Verdict:
    if not _is_calculated(query, _DISCOUNT):
        return Verdict.VIOLATION
    return _check_subtracted(query, _DISCOUNT)


def _check_subtracted(query: QueryColumns, name: str) -> Verdict:
    """Ara toplamlar da gösterilebilir. Kesintiyi içeren tek bir doğru sonuç yeterlidir."""
    verdicts = set()
    for output in query.outputs():
        price_signs = query.signs_of(output, _PRICE)
        deduction_signs = query.signs_of(output, name)
        if not price_signs or not deduction_signs:
            continue
        if price_signs == {1} and deduction_signs == {-1}:
            return Verdict.OK
        is_added = price_signs == deduction_signs and price_signs in ({1}, {-1})
        verdicts.add(Verdict.VIOLATION if is_added else Verdict.UNKNOWN)
    # Satırlar etiketliyse iki tutar toplanmıyor, ayrı ayrı gösteriliyor olabilir.
    if verdicts == {Verdict.VIOLATION} and not query.has_row_labels():
        return Verdict.VIOLATION
    return Verdict.UNKNOWN


def _check_returns(query: QueryColumns, wants_net: bool) -> Verdict:
    """Çoklu iadeler satışı çoğaltmamalı. İadeler yalnız net ciroda düşülür."""
    if _is_multiplied_by_returns(query):
        return Verdict.VIOLATION
    if not wants_net:
        return _check_not_mixed(query, _REFUND, (exp.Sub,))
    if not _is_calculated(query, _REFUND):
        return Verdict.VIOLATION
    return _check_subtracted(query, _REFUND)


def _check_shipping(query: QueryColumns) -> Verdict:
    """Kargo satış tutarına eklenmemeli."""
    return _check_not_mixed(query, _SHIPPING, (exp.Add, exp.Sub))


def _check_shipping_added(query: QueryColumns) -> Verdict:
    """Kullanıcı kargoyu da istediyse tutara eklenmeli ama satır sayısı kadar çoğalmamalı."""
    if _share_a_select(query, _SHIPPING):
        return Verdict.VIOLATION
    outputs = [names for names in query.output_origins() if _PRICE in names]
    if outputs and not any(_SHIPPING in names for names in outputs):
        return Verdict.VIOLATION
    is_added = all(query.signs_of(output, _SHIPPING) <= {1} for output in query.outputs())
    return Verdict.OK if outputs and is_added else Verdict.UNKNOWN


def _share_a_select(query: QueryColumns, name: str) -> bool:
    """Satış satırları ve name aynı SELECT'te doğrudan tablodan mı toplanıyor?"""
    selects = [
        {
            id(total.find_ancestor(exp.Select))
            for total in query.sums_of(column)
            if column in query.table_columns(total, total.find_ancestor(exp.Select))
        }
        for column in (_PRICE, name)
    ]
    return not selects[0].isdisjoint(selects[1])


def _check_not_mixed(
    query: QueryColumns, unwanted: str, operators: tuple[type[exp.Binary], ...]
) -> Verdict:
    outputs = query.output_origins()
    if any(_PRICE in names and unwanted not in names for names in outputs):
        return Verdict.OK  # Ciro ayrı bir kolonda doğru veriliyor.
    if not any({_PRICE, unwanted} <= names for names in outputs):
        # Satış tutarı sonuçta yoksa yalnız sıralamada kullanılmış olabilir.
        return Verdict.UNKNOWN
    if any(
        _combines_price(query, operation, unwanted) for operation in query.tree.find_all(*operators)
    ):
        return Verdict.VIOLATION
    negated = any(unwanted in query.origins(node) for node in query.tree.find_all(exp.Neg))
    return Verdict.VIOLATION if negated else Verdict.UNKNOWN


def _is_multiplied_by_returns(query: QueryColumns) -> bool:
    """Aynı SELECT hem satış satırlarını hem iade tutarını doğrudan tablolardan topluyor mu?

    Bir satırın iki iadesi varsa JOIN satışı iki kez üretir ve toplam yanlış olur.
    """
    sales = set()
    refunds = set()
    for total in {*query.sums_of(_PRICE), *query.sums_of(_REFUND)}:
        select = total.find_ancestor(exp.Select)
        names = query.table_columns(total, select)
        # İade adedi × fiyat, satışı değil iade edilen malın değerini hesaplar.
        if _PRICE in names and "returns.quantity" not in names:
            sales.add(id(select))
        if _REFUND in names:
            refunds.add(id(select))
    return not sales.isdisjoint(refunds)

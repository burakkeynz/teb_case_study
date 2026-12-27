"""Soruda istenen sipariş durumları ve müşteri hesapları ile sorgunun saydıklarını karşılaştırır.

Bir koşulun sorguda bulunması yetmez, ölçülen satırın kendisini elemesi gerekir. Yalnız
müşteri veya ürün grubunu seçen koşul hesaba giren satırları değiştirmez.
"""

import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from enum import Enum

from sqlglot import exp

from kuzey.database.functions import tr_key
from kuzey.guardrails.policy import READABLE_COLUMNS
from kuzey.semantics.filters import Value, lets_through
from kuzey.semantics.lineage import (
    Leaf,
    QueryColumns,
    RowLink,
    condition_parts,
    is_in_condition,
)
from kuzey.semantics.review import Verdict
from kuzey.semantics.wording import describes_group, normalized_text

_VALID = frozenset({"pending", "shipped", "delivered"})
_ALL = _VALID | {"cancelled"}
_NOTHING: frozenset[str] = frozenset()


class CustomerScope(Enum):
    """Sayılması istenen hesaplar. Değerler is_deleted kolonunun değerleridir."""

    ACTIVE = frozenset({0})
    DELETED = frozenset({1})
    ALL = frozenset({0, 1})


_DONE = r"(?:edil(?:en|mis|di)\w*|olan\w*|olmus\w*)"
_NAMED_STATUS = {
    "delivered": re.compile(rf"\bteslim {_DONE}|\bdelivered\b"),
    "shipped": re.compile(
        r"\bkargoda(?:ki\w*)?\b|\bkargolan(?:an|mis|di)\w*|\bkargoya veril(?:en|mis|di)\w*"
        r"|\byolda(?:ki\w*)?\b|\bshipped\b"
    ),
    "pending": re.compile(r"\bbekle(?:yen|mede)\w*|\bbekliyor\w*|\bpending\b"),
    "cancelled": re.compile(rf"\biptal {_DONE}|\biptaller\w*|\biptal siparis\w*|\bcancelled\b"),
}
# "Teslim edilmeyen" ve "tamamlanan" gibi sözlerde hangi durumun istendiği kesin değil.
_STATUS_HINT = re.compile(
    r"\b(?:teslim|kargo(?:da|la|ya)|yolda|gonderil|bekle|bekli|hazirlan|tamamlan|onayla|iptal)"
)
_NOT_CANCELLED = re.compile(r"\biptal (?:edilme|olma)(?:y[ae]n|mis)\w*")
_LEFT_OUT = re.compile(r"\b(?:haric|disinda|cikar|dusul|degil|saymadan)")
_INCLUDED = re.compile(r"\b(?:dahil(?! (?:degil|edilme|etme))|ekle(?!me)|birlikte|beraber)")
# Karşılaştırma sorularında tek bir durum filtresi beklemeyiz.
_COMPARED = re.compile(r"\b(?:oran|yuzde|kaci\b|karsilastir|fark)|\bkac\b.*\bkac\b")


def asked_statuses(question: str) -> frozenset[str] | None:
    """Soruda açıkça istenen sipariş durumları. Söz edilmiyorsa boş, kesin değilse None."""
    text = normalized_text(question)
    if _NOT_CANCELLED.search(text):
        text = _NOT_CANCELLED.sub("iptaller haric", text)
    statuses = {status for status, words in _NAMED_STATUS.items() if words.search(text)}
    unmatched_text = text
    for words in _NAMED_STATUS.values():
        unmatched_text = words.sub(" ", unmatched_text)
    if _STATUS_HINT.search(unmatched_text) or (statuses and _COMPARED.search(text)):
        return None
    leaves_out, includes = _LEFT_OUT.search(text), _INCLUDED.search(text)
    if statuses and (leaves_out or includes):
        # "Kargo dahil, teslim edilenlerin cirosu" derken dahil sözünün konusu kesin değil.
        if statuses != {"cancelled"} or (leaves_out and includes):
            return None
        return _VALID if leaves_out else _ALL
    return frozenset(statuses)


_DELETED = re.compile(r"\bsil(?:in)?(?:mis|en|di)\w*")
_NOT_COUNTED = re.compile(r"\b(?:dahil (?:edilme|etme)|ekleme|sayma|katma)")
_OTHER_ACCOUNT = re.compile(r"\b(?:aktif|silinme(?:mis|yen))\w*")


def asked_customers(question: str) -> CustomerScope | None:
    """Hangi hesaplar sayılmalı? Söz edilmiyorsa kural gereği yalnız silinmemişler.

    None, silinmiş hesaplardan söz edildiğini ama isteğin kesin olmadığını bildirir.
    """
    text = normalized_text(question)
    deleted = _DELETED.search(text)
    if deleted is None:
        return CustomerScope.ACTIVE
    after = text[deleted.start() :]
    if re.search(r"\b(?:dahil|haric) mi\b", after) or _COMPARED.search(text):
        return None
    if _LEFT_OUT.search(after) or _NOT_COUNTED.search(after):
        return CustomerScope.ACTIVE
    if _INCLUDED.search(text):
        return CustomerScope.ALL
    return None if _OTHER_ACCOUNT.search(text) else CustomerScope.DELETED


@dataclass(frozen=True, slots=True)
class _Coverage:
    """Tek bir toplamın okuduğu satırlarda kolonun alabileceği değerler."""

    kept: frozenset[Value]
    dropped: frozenset[Value]
    # False ise kept içindeki bazı değerler de elenmiş olabilir.
    is_certain: bool


def check_named_statuses(
    query: QueryColumns, totals: Sequence[exp.Expr], question: str, is_sales: bool
) -> Verdict | None:
    """Kullanıcının adını verdiği durumlar. None, soruda ayrı bir durum istenmediğini bildirir.

    Ciroda iptallere check_cancelled baktığı için burada yalnız diğer durumlar denetlenir.
    """
    asked = asked_statuses(question)
    if asked is None:
        return Verdict.UNKNOWN
    universe = _VALID if is_sales else _ALL
    asked &= universe
    if not asked or asked == _VALID == universe:
        return None
    verdict = _compare(_coverages(query, totals, "orders.status", universe), asked)
    if verdict is Verdict.VIOLATION and describes_group(question):
        return Verdict.UNKNOWN
    return verdict


def check_cancelled(
    query: QueryColumns, totals: Sequence[exp.Expr], question: str, is_excepted: bool
) -> Verdict:
    """Ciroda iptaller hariç, diğer bütün durumlar dahildir.

    Kullanıcı iptalleri istediyse kural kalkmaz. "İptaller dahil" denirse bütün siparişlerin,
    "iptal edilenlerin" denirse yalnız onların sayıldığı aranır.
    """
    asked = asked_statuses(question)
    if is_excepted:
        wanted = asked if asked and "cancelled" in asked else _ALL
        return _compare(_coverages(query, totals, "orders.status", _ALL), wanted)
    # Kullanıcı durum söylediyse diğer durumların eksik olması ayrıca değerlendirilir.
    names_status = asked is None or bool(asked & _VALID)
    universe = frozenset({"cancelled"}) if names_status else _ALL
    wanted = _NOTHING if names_status else _VALID
    return _compare(_coverages(query, totals, "orders.status", universe), wanted)


def check_customers(query: QueryColumns, scope: CustomerScope | None) -> Verdict:
    if scope is None:
        return Verdict.UNKNOWN
    everyone = CustomerScope.ALL.value
    counts = query.counts_and_sums()
    return _compare(_coverages(query, counts, "customers.is_deleted", everyone), scope.value)


def _compare(coverages: Sequence[_Coverage], asked: Collection[Value]) -> Verdict:
    """Bir toplamın doğru olması yeter ve yanında başka toplamlar da gösterilebilir."""
    if not coverages:
        return Verdict.UNKNOWN
    wanted = frozenset(asked)
    verdicts = [_compare_one(coverage, wanted) for coverage in coverages]
    for verdict in (Verdict.OK, Verdict.UNKNOWN):
        if verdict in verdicts:
            return verdict
    kept = [coverage.kept for coverage in coverages]
    # Teslim edilenler ile yoldakiler ayrı toplanıp sonra birleştirilmiş olabilir.
    is_split = all(part < wanted for part in kept) and frozenset().union(*kept) == wanted
    return Verdict.UNKNOWN if is_split else Verdict.VIOLATION


def _compare_one(coverage: _Coverage, wanted: frozenset[Value]) -> Verdict:
    if not wanted <= coverage.kept:
        return Verdict.VIOLATION
    if coverage.is_certain:
        return Verdict.OK if coverage.kept == wanted else Verdict.VIOLATION
    # Fazlalık kesin elendiyse kalan belirsizlik yalnız istenen değerlerle ilgilidir.
    is_filtered = coverage.kept == wanted and bool(coverage.dropped)
    return Verdict.OK if is_filtered else Verdict.UNKNOWN


def _coverages(
    query: QueryColumns, totals: Sequence[exp.Expr], name: str, values: Collection[Value]
) -> list[_Coverage]:
    filters = [
        (column, name.split(".")[0])
        for column in query.uses_of(name)
        # Yalnız gösterilen veya sıralanan kolon satır elemez. Koşul içindeki
        # (SELECT status ...) ise karşılaştırılan değerdir.
        if not isinstance(column.parent, (exp.Alias, exp.Select, exp.Ordered))
        or _is_compared_result(query, column)
    ]
    if not filters:
        return [_Coverage(frozenset(values), frozenset(), is_certain=True)] if totals else []
    coverages = []
    for total in totals:
        leaves = query.leaves(total)
        if leaves is None:
            return []
        if any(leaf.name == "order_items.unit_price" for leaf in leaves):
            leaves = [leaf for leaf in leaves if leaf.name == "order_items.unit_price"]
        select = total.find_ancestor(exp.Select)
        if not leaves and isinstance(select, exp.Select):
            leaves = query.counted_rows(select, (select,))  # COUNT(1)
        coverages += [_coverage(query, total, leaf, filters, values) for leaf in leaves]
    return coverages


def _coverage(
    query: QueryColumns,
    total: exp.Expr,
    leaf: Leaf,
    filters: Sequence[tuple[exp.Column, str]],
    values: Collection[Value],
) -> _Coverage:
    dropped: set[Value] = set()
    is_certain = True
    for column, table in filters:
        link = query.link_of(leaf, column, table)
        own_filter = column.find_ancestor(exp.Filter, exp.Select)
        if link is RowLink.GROUP or (link is None and _is_separate_amount(column)):
            continue
        if isinstance(own_filter, exp.Filter) and own_filter is not total.parent:
            # FILTER yalnız kendi toplamını etkiler. İç sorgudaki ise bu toplamı da değiştirir.
            is_certain &= own_filter.parent_select is total.parent_select
            continue
        for value in values:
            passes = lets_through(column, value)
            if passes is False and link is RowLink.OWN:
                dropped.add(value)
            elif passes is None or link is not RowLink.OWN:
                is_certain = False
    return _Coverage(frozenset(values) - dropped, frozenset(dropped), is_certain)


def _is_compared_result(query: QueryColumns, column: exp.Column) -> bool:
    select = column.find_ancestor(exp.Select)
    return select is not None and is_in_condition(select, query.tree)


def _is_separate_amount(column: exp.Column) -> bool:
    """Kolon, sonuçta ayrı bir değer hesaplayan alt sorguda mı? (SELECT ...) - (SELECT ...)"""
    select = column.find_ancestor(exp.Select)
    outer = select.find_ancestor(exp.Select) if select is not None else None
    return (
        select is not None
        and outer is not None
        and select.find_ancestor(exp.CTE, exp.From, exp.Join, exp.Select) is outer
        and not is_in_condition(select, outer)
    )


# Kişiyi belirten kolonlar. İsim gösterilebilir ama yanındaki her nitelik ayrıca istenmelidir.
_IDENTITY = {"customers.customer_id", "customers.full_name", "orders.customer_id"}
_ATTRIBUTES = {f"customers.{name}" for name in READABLE_COLUMNS["customers"]} - _IDENTITY


@dataclass(frozen=True, slots=True)
class _Field:
    label: str
    # Alanın sorudaki adları.
    words: re.Pattern[str]


# Burada karşılığı olmayan nitelik hiçbir soruda istenmiş sayılmaz.
CUSTOMER_FIELDS = {
    "customers.city": _Field(
        "şehir", re.compile(r"\b(?:sehi?r\w*|il(?:i|in|de|den|inde|inden|ler\w*)?|nere\w*|city)\b")
    ),
    "customers.signup_date": _Field(
        "kayıt tarihi",
        re.compile(
            r"\b(?:tarih\w*|uyelik\w*|uye ol\w*|kaydol\w*|kayit (?:ol|gun)\w*|ne zaman"
            r"|(?:eski|yeni)\w*|signup_date)\b"
        ),
    ),
    "customers.is_deleted": _Field(
        "hesap durumu",
        re.compile(
            r"\b(?:sil(?:in|en|mis|di)\w*|aktif\w*|pasif\w*|hesa[bp]\w* (?:durum|acik|kapali)\w*"
            r"|is_deleted)\b"
        ),
    ),
}
# "Şehir fark etmez", "tarihi gösterme". "Vermeyen" gibi sıfatlar müşteriyi anlatır, alanı değil.
_NOT_WANTED = re.compile(
    r"\b(?:degil|yok|haric|\w+m[ae](?:d[ae]n|z|sin|yin(?:iz)?)|\w+m[iu]yor\w*"
    r"|(?:goster|listele|yaz|ver|ekle|getir)m[ae])\b"
)
_FIELD_CLAUSE_END = re.compile(r"[,;:.?!()\n]|\b(?:ama|fakat|ancak)\b")
_SUMMARIES = {"count", "sum", "total", "avg"}


def unrequested_customer_fields(query: QueryColumns, question: str) -> tuple[str, ...]:
    """Kişi düzeyindeki sonuçta gösterilen ama soruda istenmeyen müşteri nitelikleri.

    Gerekçe yalnız sorudan gelir. Kolonun WHERE, ORDER BY veya LIMIT ile kullanılması onu
    gösterme ihtiyacını kanıtlamaz çünkü o ifadeleri de model yazmıştır.
    """
    shown = _shown_columns(query, _SUMMARIES)
    if shown.keys() & _IDENTITY:
        # Kişi başına toplam, tek kaydın değerini olduğu gibi verir. Yalnız sayım gizler.
        shown = _shown_columns(query, {"count"})
    elif any(_is_summary(query, output) for output in query.outputs()):
        return ()  # Şehre göre müşteri sayısı gibi özetler kişiyi göstermez.
    unrequested = [
        name
        for name in sorted(shown.keys() & _ATTRIBUTES)
        if not _is_requested(name, question)
        and not all(_has_users_value(column, question) for column in shown[name])
    ]
    return tuple(CUSTOMER_FIELDS[name].label for name in unrequested)


def _shown_columns(
    query: QueryColumns, hiding_functions: Collection[str]
) -> dict[str, list[exp.Column]]:
    """Değeri sonuçta görülebilen tablo kolonları ve okundukları yerler."""
    shown: dict[str, list[exp.Column]] = {}
    visited: set[int] = set()
    pending = query.outputs()
    while pending:
        value = pending.pop()
        for column in value.find_all(exp.Column):
            if id(column) in visited or is_in_condition(column, value):
                continue
            if _is_inside(column, value, hiding_functions):
                continue
            visited.add(id(column))
            name = query.table_column(column)
            if name is not None:
                shown.setdefault(name, []).append(column)
            pending += query.projections_of(column)
    return shown


def _is_inside(column: exp.Expr, top: exp.Expr, functions: Collection[str]) -> bool:
    node: exp.Expr | None = column
    while node is not None and node is not top.parent:
        if isinstance(node, exp.Anonymous) and node.name.lower() in functions:
            return True
        node = node.parent
    return False


def _is_summary(query: QueryColumns, output: exp.Expr) -> bool:
    """Birden çok müşterinin satırlarını birleştiren bir hesap mı?"""
    return any(
        node.name.lower() in _SUMMARIES | {"min", "max"} and _merges_customers(query, node, step)
        for step in query.steps_of(output)
        for node in step.find_all(exp.Anonymous)
    )


def _merges_customers(query: QueryColumns, aggregate: exp.Expr, step: exp.Expr) -> bool:
    # Pencere işlevi ve ifadenin içindeki alt sorgu, dıştaki satırları olduğu gibi bırakır.
    if aggregate.find_ancestor(exp.Window) or aggregate.parent_select is not step.parent_select:
        return False
    group = aggregate.parent_select and aggregate.parent_select.args.get("group")
    return not (group and any(query.origins(key) & _IDENTITY for key in group.expressions))


def _is_requested(name: str, question: str) -> bool:
    field_pattern = CUSTOMER_FIELDS[name].words
    for clause in _FIELD_CLAUSE_END.split(tr_key(question) or ""):
        text = " ".join(re.findall(r"\w+", clause))
        match = field_pattern.search(text)
        if match and not _NOT_WANTED.search(text, match.end()):
            return True
    return False


def _has_users_value(column: exp.Column, question: str) -> bool:
    """Kolon, kullanıcının soruda yazdığı bir değere eşitlenmiş mi? O değer zaten biliniyor."""
    select = column.parent_select
    if not isinstance(select, exp.Select):
        return False
    text = " " + normalized_text(question)
    for part in condition_parts(select):
        # "city = 'İzmir' OR city = 'Ankara'" de olur ama olumsuz veya başka bir koşul olmaz.
        equalities = (exp.EQ, exp.In)
        if part.find(exp.Not) or not all(
            isinstance(node, equalities) for node in part.find_all(exp.Predicate)
        ):
            continue
        columns = {(node.table, node.name) for node in part.find_all(exp.Column)}
        values = list(part.find_all(exp.Literal))
        if (
            columns == {(column.table, column.name)}
            and values
            and all(value.is_string and _is_written(value.name, text) for value in values)
        ):
            return True
    return False


def _is_written(value: str, text: str) -> bool:
    words = normalized_text(value)
    return len(words) > 1 and f" {words}" in text

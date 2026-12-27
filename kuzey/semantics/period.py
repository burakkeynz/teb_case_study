"""Soruda istenen dönem ile sorgunun gerçekten okuduğu tarih aralığını karşılaştırır.

Yalnız açık ay ve yıl yazımları yorumlanır. "İlk çeyrek", "geçen ay" ve karşılaştırma içeren
sorularda dönem sorudan çıkarılmaz, modelin bildirdiği dönem sorguyla karşılaştırılır.
"""

import contextlib
import re
import sqlite3
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Literal

from sqlglot import exp

from kuzey.database.functions import tr_key
from kuzey.llm.reply import ModelReply
from kuzey.semantics.filters import COMPARISONS, EQUAL, literal_text
from kuzey.semantics.known_values import KnownValues
from kuzey.semantics.lineage import (
    Leaf,
    QueryColumns,
    RowLink,
    condition_parts,
    is_in_condition,
)
from kuzey.semantics.review import Period, Verdict
from kuzey.semantics.wording import describes_group, normalized_text

# Türkiye saati UTC+3'tür. SQLite aynı kaymayı birkaç biçimde kabul eder.
_THREE_HOURS = r"0?3(?:\.0+)? hours?|0?3:00(?::00)?|180 minutes?|10800 seconds?"
TO_LOCAL = re.compile(rf"\+?(?:{_THREE_HOURS})")
TO_UTC = re.compile(rf"-(?:{_THREE_HOURS})")
_UTC_OFFSET = timedelta(hours=3)

MONTHS = (
    "Ocak", "Şubat", "Mart", "Nisan", "Mayıs", "Haziran",
    "Temmuz", "Ağustos", "Eylül", "Ekim", "Kasım", "Aralık",
)  # fmt: skip
_MONTH_KEYS = [tr_key(name) or "" for name in MONTHS]


@dataclass(frozen=True, slots=True)
class PeriodCheck:
    # None ise ne soruda ne modelin cevabında karşılaştırılacak dönem vardır.
    verdict: Verdict | None
    expected: Period | None = None
    asked: Period | None = None


def check_period(
    query: QueryColumns, question: str, reply: ModelReply, known_values: KnownValues, in_utc: bool
) -> PeriodCheck:
    """in_utc, kullanıcı UTC istediyse UTC sınırlarının kaydırılmadan okunmasını sağlar."""
    asked = asked_period(question, known_values)
    declared = _declared_period(reply)
    expected = asked or declared
    if expected is None:
        return PeriodCheck(None)
    verdict = _compare(query, expected, known_values, in_utc)
    if asked is None and verdict is Verdict.VIOLATION and _may_be_inclusive(query, expected):
        verdict = Verdict.UNKNOWN
    if verdict is Verdict.UNKNOWN:
        if not describes_group(question) and _dates_only_select_group(query):
            verdict = Verdict.VIOLATION
        elif asked and declared and asked != declared:
            verdict = Verdict.VIOLATION  # Model soruyu başka bir dönem olarak anlamış.
    return PeriodCheck(verdict, expected, asked)


def _declared_period(reply: ModelReply) -> Period | None:
    if reply.period_start is None or reply.period_end is None:
        return None
    return Period(reply.period_start, reply.period_end)


def _dates_only_select_group(query: QueryColumns) -> bool:
    """Aralık cirosu yerine aralıkta alışveriş yapanların tüm cirosu gibi kapsam hataları."""
    leaves = _measured_leaves(query)
    dates = (column for name in DATE_COLUMNS for column in query.uses_of(name))
    if not leaves or not all(is_in_condition(column, query.tree) for column in dates):
        return False
    return all(_dates_only_a_group(query, leaf) for leaf in leaves)


_MONTH = "|".join(_MONTH_KEYS)
_CASE = r"(?:da|de|ta|te|dan|den|tan|ten|in|un|nin|nun|i|u|a)"
_YEAR = re.compile(
    r"(?<!urun )(?<!siparis )(?<!musteri )(?<!numara )\b(20\d\d)\b"
    r"(?! (?:tl|lira|adet|numarali|nolu|no|id)\b)"
)
_MONTH_WORD = re.compile(rf"\b({_MONTH})(?:{_CASE}|inda|unda)?\b")
_MONTH_YEAR = re.compile(rf"\b({_MONTH})(?:{_CASE})?(?: ay\w*)? (20\d\d)\b")
_YEAR_MONTH = re.compile(rf"\b(20\d\d)(?: (?:{_CASE}|yili\w*))* ({_MONTH})(?:{_CASE})?\b")
# Yıl yazılmadıysa ay adı "Eylül Şahin" gibi bir kişinin adı da olabilir.
_MONTH_ALONE = re.compile(
    rf"\b({_MONTH})(?: ?(?:da|de|ta|te)\b| ay(?:i|in|inda|indaki)?\b"
    r"| (?=ciro|siparis|iade|satis))"
)
# Dönemi daraltan, genişleten veya başka bir dönemle karşılaştıran sözler.
_OTHER_PERIOD = re.compile(
    r"\b(?:"
    r"beri|itibaren|sonra\w*|once\w*|(?<!ne )kadar|dek|gecen|ayni"
    r"|ceyre\w*|yari\w*|hafta\w*|dun|bugun\w*"
    r"|karsilastir\w*|kiyasla\w*|fark(?!li)\w*|degisim\w*|artis\w*|azalis\w*"
    r"|mevsim\w*|\w*bahar|(?:yaz|kis) ay\w*|(?<=\d )(?:yaz|kis)\w*"
    r"|(?:son|ilk)(?! \d+ (?!ay|gun|hafta|yil))"
    rf"|\d{{1,2}} (?:{_MONTH})"
    r")\b"
)


def asked_period(question: str, known_values: KnownValues) -> Period | None:
    """Soruda tek ve açık bir ay veya yıl varsa onun aralığı."""
    text = normalized_text(question)
    if _OTHER_PERIOD.search(text):
        return None
    years = _YEAR.findall(text)
    months = _MONTH_WORD.findall(text)
    if len(years) > 1 or len(months) > 1:
        return None
    if not months:
        return _year(int(years[0])) if years else None
    if years:
        named = _MONTH_YEAR.search(text) or _YEAR_MONTH.search(text)
        return _month(int(years[0]), months[0]) if named else None
    # Yıl yazılmamışsa ancak bütün siparişler aynı yıldaysa bellidir.
    first, last = known_values.first_order_day, known_values.last_order_day
    if first and last and first[:4] == last[:4] and _MONTH_ALONE.search(text):
        return _month(int(first[:4]), months[0])
    return None


def _year(year: int) -> Period:
    return Period(date(year, 1, 1), date(year + 1, 1, 1))


def _month(year: int, key: str) -> Period:
    number = _MONTH_KEYS.index(key) + 1
    return Period(date(year, number, 1), date(year + number // 12, number % 12 + 1, 1))


DATE_COLUMNS = {"orders.order_ts", "returns.return_date", "customers.signup_date"}
_FACT_TABLES = {"orders", "order_items", "returns"}
_Grain = Literal["year", "month", "day", "instant"]


@dataclass(frozen=True, slots=True)
class _Form:
    """Tarih ifadesinin ayrıntı düzeyi ve hangi saat dilimine göre olduğu."""

    grain: _Grain
    is_utc: bool


@dataclass(frozen=True, slots=True)
class _Interval:
    start: datetime = datetime.min
    end: datetime = datetime.max

    def within(self, other: "_Interval") -> "_Interval":
        return _Interval(max(self.start, other.start), min(self.end, other.end))


_NO_LIMIT = _Interval()


def has_date_limit(query: QueryColumns) -> bool:
    """Sorgu herhangi bir yerde tarih kolonuna bakıyor mu?"""
    return any(query.uses_of(name) for name in DATE_COLUMNS)


def limiting_dates(query: QueryColumns, leaf: Leaf) -> set[str]:
    """Kolonun okunduğu satırları hangi tarih kolonları daraltıyor?"""
    return {
        name
        for _, links in _date_conditions(query, leaf)
        for name, link in links.items()
        if link is RowLink.OWN
    }


def _date_conditions(
    query: QueryColumns, leaf: Leaf
) -> Iterator[tuple[exp.Expr, dict[str, RowLink]]]:
    """Kolonun satırlarıyla ilişkili tarih koşulları ve baktıkları tarih kolonları."""
    for part, columns in _dated_parts(query):
        links: dict[str, RowLink] = {}
        for column in columns:
            for name in query.origins_along(column, leaf.selects) & DATE_COLUMNS:
                link = query.link_of(leaf, column, name.split(".")[0])
                if link is None:
                    continue
                if name == "customers.signup_date" and leaf.table != "customers":
                    link = RowLink.GROUP  # Üyelik günü satışın veya iadenin dönemi değildir.
                links[name] = min(link, links.get(name, link))
        if links and not _joins_dates(query, part, leaf):
            yield part, links


def _dated_parts(query: QueryColumns) -> list[tuple[exp.Expr, list[exp.Column]]]:
    def find() -> list[tuple[exp.Expr, list[exp.Column]]]:
        date_conditions = []
        for select in query.tree.find_all(exp.Select):
            for part in condition_parts(select):
                columns = [
                    column
                    for column in part.find_all(exp.Column)
                    if column.parent_select is select and query.origins(column) & DATE_COLUMNS
                ]
                if columns:
                    date_conditions.append((part, columns))
        return date_conditions

    return query.once("dated parts", query.tree, find) or []


def _compare(
    query: QueryColumns, expected: Period, known_values: KnownValues, in_utc: bool
) -> Verdict:
    if _has_date_logic_elsewhere(query):
        return Verdict.UNKNOWN
    leaves = _measured_leaves(query)
    if not leaves:
        return Verdict.UNKNOWN
    wanted = _Interval(_midnight(expected.start), _midnight(expected.end))
    order_days = _order_days(known_values)
    period_checks: list[tuple[Leaf, _Interval, bool]] = []
    for leaf in leaves:
        interval = _interval_of(query, leaf, wanted, in_utc)
        if interval is None:
            return Verdict.UNKNOWN
        matches = _matches_period(leaf, interval, wanted, order_days)
        period_checks.append((leaf, interval, matches))
    if all(matches for _, _, matches in period_checks):
        return Verdict.OK
    if any(matches for _, _, matches in period_checks):
        return (
            Verdict.VIOLATION if _refunds_ignore_period(query, period_checks) else Verdict.UNKNOWN
        )
    intervals = {interval for _, interval, _ in period_checks}
    if len(intervals) > 1:
        return Verdict.UNKNOWN  # İki dönem karşılaştırılıyor olabilir.
    if intervals == {_NO_LIMIT} and has_date_limit(query):
        return Verdict.UNKNOWN  # Filtre yok ama bütün aylar listeleniyor olabilir.
    return Verdict.VIOLATION


def _matches_period(
    leaf: Leaf, interval: _Interval, wanted: _Interval, order_days: _Interval | None
) -> bool:
    if interval == wanted:
        return True
    if order_days is None or leaf.table not in {"orders", "order_items"}:
        return False
    # Örneğin bütün satışlar 2025'teyse 2025 filtresinin eksikliği toplamı değiştirmez.
    overlap = wanted.within(order_days)
    return overlap.start < overlap.end and interval.within(order_days) == overlap


def _refunds_ignore_period(
    query: QueryColumns, period_checks: Iterable[tuple[Leaf, _Interval, bool]]
) -> bool:
    """Dönemin satışından bütün zamanların iadesi mi düşülüyor?"""
    in_period = {leaf.name for leaf, _, matches in period_checks if matches}
    outside = {leaf.name for leaf, _, matches in period_checks if not matches}
    if "order_items.unit_price" not in in_period or outside != {"returns.refund_amount"}:
        return False
    return any(
        query.signs_of(output, "order_items.unit_price")
        and query.signs_of(output, "returns.refund_amount")
        for output in query.outputs()
    )


def _may_be_inclusive(query: QueryColumns, expected: Period) -> bool:
    """Model bitiş gününü dahil sayarak bildirmişse fark tam bir gündür."""
    longer = Period(expected.start, expected.end + timedelta(days=1))
    return _compare(query, longer, KnownValues({}), in_utc=False) is Verdict.OK


def _measured_leaves(query: QueryColumns) -> list[Leaf]:
    leaves = query.output_leaves() or []
    # Ürün adı gibi tanım kolonları dönem taşımadığı için varsa sipariş ve iadeye bakılır.
    facts = [leaf for leaf in leaves if leaf.table in _FACT_TABLES]
    return facts or leaves


def _has_date_logic_elsewhere(query: QueryColumns) -> bool:
    """Tarih CASE, HAVING, FILTER veya dış JOIN içinde karşılaştırılıyor mu?"""
    for name in DATE_COLUMNS:
        for column in query.uses_of(name):
            node: exp.Expr | None = column
            compared = False
            while node is not None and not isinstance(node, exp.Select):
                if isinstance(node, (exp.Case, exp.Having, exp.Filter)):
                    return True
                if isinstance(node, exp.Join) and node.side and compared:
                    return True
                compared |= isinstance(node, (*COMPARISONS, exp.In, exp.Like))
                if isinstance(node, (exp.Where, exp.Join)):
                    compared = False
                node = node.parent
            if compared:
                return True
    return False


def _interval_of(
    query: QueryColumns, leaf: Leaf, wanted: _Interval, in_utc: bool
) -> _Interval | None:
    """Kolonun okunduğu satırların tarih aralığı. Kesin değilse None."""
    by_column: dict[str, _Interval] = {}
    for condition, links in _date_conditions(query, leaf):
        limited = [name for name, link in links.items() if link is not RowLink.GROUP]
        if not limited:
            continue
        if any(links[name] is RowLink.UNCLEAR for name in limited):
            return None
        interval = _read_condition(query, condition.unnest(), in_utc)
        if interval is None:
            return None
        for name in limited:
            by_column[name] = interval.within(by_column.get(name, _NO_LIMIT))
    intervals = set(by_column.values()) or {_NO_LIMIT}
    if len(intervals) == 1:
        return intervals.pop()
    # Sipariş ve iade tarihi ayrı aralıklardaysa hangisinin sorulduğu bilinemez.
    return None if wanted in intervals else intervals.pop()


def _joins_dates(query: QueryColumns, node: exp.Expr, leaf: Leaf) -> bool:
    """s.month = r.month gibi iki tarafı da tarih olan eşleştirme dönem belirlemez."""

    def has_date(side: exp.Expr) -> bool:
        columns = side.find_all(exp.Column)
        return any(query.origins_along(column, leaf.selects) & DATE_COLUMNS for column in columns)

    return isinstance(node, exp.EQ) and has_date(node.this) and has_date(node.expression)


def _dates_only_a_group(query: QueryColumns, leaf: Leaf) -> bool:
    """Tarih yalnız müşteri veya ürün grubunu mu seçiyor, ölçülen satırlar sınırsız mı?"""
    links = [
        link for _, column_links in _date_conditions(query, leaf) for link in column_links.values()
    ]
    return bool(links) and set(links) == {RowLink.GROUP}


def _read_condition(query: QueryColumns, node: exp.Expr, in_utc: bool) -> _Interval | None:
    if isinstance(node, exp.Between):
        lower = _limit(query, node.this, exp.GTE, node.args["low"], in_utc)
        upper = _limit(query, node.this, exp.LTE, node.args["high"], in_utc)
        return lower.within(upper) if lower and upper else None
    if isinstance(node, exp.In):
        items = node.expressions
        return _limit(query, node.this, exp.EQ, items[0], in_utc) if len(items) == 1 else None
    if isinstance(node, exp.Like):
        return _read_prefix(query, node, in_utc)
    if not isinstance(node, (*EQUAL, exp.GT, exp.GTE, exp.LT, exp.LTE)):
        return None
    operator = exp.EQ if isinstance(node, EQUAL) else type(node)
    if node.this.find(exp.Column):
        return _limit(query, node.this, operator, node.expression, in_utc)
    mirrored = {exp.GT: exp.LT, exp.GTE: exp.LTE, exp.LT: exp.GT, exp.LTE: exp.GTE}
    return _limit(query, node.expression, mirrored.get(operator, operator), node.this, in_utc)


_FORMATS: dict[_Grain, tuple[str, ...]] = {
    "year": ("%Y",),
    "month": ("%Y-%m",),
    "day": ("%Y-%m-%d",),
    "instant": ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"),
}


def _limit(
    query: QueryColumns, value: exp.Expr, operator: type[exp.Expr], limit: exp.Expr, in_utc: bool
) -> _Interval | None:
    """Tek bir karşılaştırmanın izin verdiği yerel aralık."""
    form = _form_of(query, value)
    text = _constant_date(limit)
    if form is None or text is None:
        return None
    for pattern in _FORMATS[form.grain]:
        with contextlib.suppress(ValueError):
            start = datetime.strptime(text, pattern)
            if start.strftime(pattern) == text:  # "2025-3" metin olarak başka sıralanır.
                break
    else:
        return None
    after = _next(start, form.grain)
    if form.grain == "instant" and pattern == "%Y-%m-%d":
        # Metin karşılaştırmasında "2025-03-01 00:00:00", "2025-03-01"den büyüktür.
        if operator is exp.EQ:
            return None
        after = start
    intervals: dict[type[exp.Expr], _Interval] = {
        exp.EQ: _Interval(start, after),
        exp.GTE: _Interval(start=start),
        exp.GT: _Interval(start=after),
        exp.LT: _Interval(end=start),
        exp.LTE: _Interval(end=after),
    }
    interval = intervals[operator]
    return _to_local(interval) if form.is_utc and not in_utc else interval


def _read_prefix(query: QueryColumns, node: exp.Like, in_utc: bool) -> _Interval | None:
    form = _form_of(query, node.this)
    prefix = re.fullmatch(r"(\d{4}(?:-\d\d){0,2})[- ]?%", literal_text(node.expression) or "")
    if form is None or prefix is None:
        return None
    grains: dict[int, _Grain] = {4: "year", 7: "month", 10: "day"}
    grain = grains[len(prefix[1])]
    try:
        start = datetime.strptime(prefix[1], _FORMATS[grain][0])
    except ValueError:
        return None
    interval = _Interval(start, _next(start, grain))
    return _to_local(interval) if form.is_utc and not in_utc else interval


def _next(start: datetime, grain: _Grain) -> datetime:
    if grain == "year":
        return start.replace(year=start.year + 1)
    if grain == "month":
        return start.replace(year=start.year + start.month // 12, month=start.month % 12 + 1)
    return start + (timedelta(days=1) if grain == "day" else timedelta(seconds=1))


def _to_local(interval: _Interval) -> _Interval:
    start, end = interval.start, interval.end
    return _Interval(
        start if start == datetime.min else start + _UTC_OFFSET,
        end if end == datetime.max else end + _UTC_OFFSET,
    )


def date_grain(query: QueryColumns, node: exp.Expr) -> _Grain | None:
    form = _form_of(query, node.unalias())
    return form.grain if form else None


def _form_of(query: QueryColumns, node: exp.Expr) -> _Form | None:
    """Kolonu CTE'ler boyunca izleyerek tarih ifadesini tanır."""
    return query.once("date form", node, lambda: _find_form(query, node))


def _find_form(query: QueryColumns, node: exp.Expr) -> _Form | None:
    for _ in range(20):  # CTE zinciri bundan uzunsa karar verilmez.
        node = node.unnest().unalias()
        if not isinstance(node, exp.Column):
            break
        name = query.table_column(node)
        if name in DATE_COLUMNS:
            is_order = name == "orders.order_ts"
            return _Form("instant" if is_order else "day", is_utc=is_order)
        projections = query.projections_of(node)
        if len(projections) > 1:
            # UNION'ın satış ve iade günleri aynı biçimdeyse birlikte yorumlanır.
            forms = {_form_of(query, item) for item in projections}
            return forms.pop() if len(forms) == 1 else None
        if not projections:
            return None
        node = projections[0]
    if isinstance(node, exp.Cast):
        form = _form_of(query, node.this)
        return form if form and form.grain == "year" else None
    if not isinstance(node, exp.Anonymous) or not node.expressions:
        return None
    return _form_of_function(query, node.name.lower(), node.expressions)


def _form_of_function(query: QueryColumns, name: str, arguments: list[exp.Expr]) -> _Form | None:
    grains: dict[str | None, _Grain]
    if name in {"substr", "substring"} and len(arguments) == 3:
        form = _form_of(query, arguments[0])
        grains = {"4": "year", "7": "month", "10": "day"}
        grain = grains.get(literal_text(arguments[2]))
        starts_at_one = literal_text(arguments[1]) == "1"
        return _Form(grain, form.is_utc) if form and grain and starts_at_one else None
    if name == "strftime":
        grains = {"%Y": "year", "%Y-%m": "month", "%Y-%m-%d": "day"}
        grain = grains.get(literal_text(arguments[0]))
        arguments = arguments[1:]
    else:
        grain = {"date": "day", "datetime": "instant"}.get(name)  # type: ignore[assignment]
    form = _form_of(query, arguments[0]) if arguments and grain else None
    if form is None or grain is None:
        return None
    for modifier in arguments[1:]:
        text = (literal_text(modifier) or "").strip().lower()
        if not form.is_utc or not TO_LOCAL.fullmatch(text):
            return None
        form = _Form(form.grain, is_utc=False)
    return _Form(grain, form.is_utc)


def _constant_date(node: exp.Expr) -> str | None:
    """Sabit tarih metni. date('2025-03-01', '+1 month') gibi sabit ifadeyi SQLite hesaplar."""
    node = node.unnest()
    if isinstance(node, exp.Literal):
        return str(node.name)
    if not isinstance(node, exp.Anonymous) or node.name.lower() not in {"date", "datetime"}:
        return None
    arguments = [literal_text(argument) for argument in node.expressions]
    texts = [argument for argument in arguments if argument is not None]
    if len(texts) != len(arguments) or not texts or not re.match(r"\d{4}-", texts[0]):
        return None  # 'now' gibi değişen değerler sabit değildir.
    placeholders = ", ".join("?" * len(texts))
    with contextlib.closing(sqlite3.connect(":memory:")) as connection:
        [value] = connection.execute(f"SELECT {node.name}({placeholders})", texts).fetchone()
    return value if isinstance(value, str) else None


def _order_days(known_values: KnownValues) -> _Interval | None:
    first, last = known_values.first_order_day, known_values.last_order_day
    if first is None or last is None:
        return None
    start = _midnight(date.fromisoformat(first))
    return _Interval(start, _midnight(date.fromisoformat(last)) + timedelta(days=1))


def _midnight(day: date) -> datetime:
    return datetime.combine(day, time.min)

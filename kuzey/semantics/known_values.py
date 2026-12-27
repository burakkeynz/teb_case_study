"""Modelin kullanıcı sözlerini verideki yazımla eşleştirmesi için sınırlı değer sözlüğü."""

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from kuzey.config import QueryLimits
from kuzey.database.functions import tr_key
from kuzey.errors import ErrorCode, QueryError
from kuzey.models import Rows
from kuzey.query import run_query

_MAX_VALUE_CHARS = 60
_MAX_VALUES = 50
_MAX_TOTAL_CHARS = 4000

# Modele değeri gönderilebilecek kolonların tamamı. Bütçe dolarsa sondakiler çıkar.
_LISTED_COLUMNS = (
    ("categories", "name"),
    ("orders", "status"),
    ("returns", "reason"),
    ("orders", "coupon_code"),
)


@dataclass(frozen=True, slots=True)
class KnownValues:
    """Veriden okunan kısa listeler ve sipariş günlerinin yerel aralığı."""

    # "categories.name" gibi bir addan kolonun bütün farklı değerlerine.
    values: Mapping[str, tuple[str, ...]]
    # Sınırı aştığı için listesi verilmeyen kolonlar.
    omitted: tuple[str, ...] = ()
    first_order_day: str | None = None
    last_order_day: str | None = None

    def spellings(self, column: str, text: str) -> tuple[str, ...]:
        """Kolonda, metinle aynı karşılaştırma anahtarını alan değerler."""
        key = tr_key(text)
        return tuple(value for value in self.values.get(column, ()) if tr_key(value) == key)

    def similar_values(self, column: str) -> list[tuple[str, ...]]:
        """tr_key'in birbirinden ayıramadığı farklı değerler."""
        by_key = defaultdict(list)
        for value in self.values.get(column, ()):
            by_key[tr_key(value)].append(value)
        return [tuple(group) for group in by_key.values() if len(group) > 1]


def read_known_values(db: Path, limits: QueryLimits) -> KnownValues:
    """Sözlüğü, model SQL'iyle aynı yetki, süre ve gizlilik denetimlerinden geçerek okur."""
    values = {}
    omitted = []
    remaining = _MAX_TOTAL_CHARS
    for table, column in _LISTED_COLUMNS:
        name = f"{table}.{column}"
        listed = _read_column(db, table, column, limits)
        size = sum(map(len, listed or ()))
        if listed is None or size > remaining:
            omitted.append(name)
            continue
        remaining -= size
        values[name] = listed

    days = run_query(
        db,
        "SELECT date(MIN(order_ts), '+3 hours'), date(MAX(order_ts), '+3 hours') FROM orders",
        limits,
    ).rows[0]
    first_day, last_day = (day if isinstance(day, str) else None for day in days)
    return KnownValues(values, tuple(omitted), first_day, last_day)


def _read_column(db: Path, table: str, column: str, limits: QueryLimits) -> tuple[str, ...] | None:
    """Kolonun bütün değerleri. Liste tam ve kısa verilemiyorsa None.

    Eksik liste modele "başka değer yok" izlenimi vereceği için kısaltılmaz.
    """
    sql = f"SELECT DISTINCT {column} FROM {table} ORDER BY {column} LIMIT {_MAX_VALUES + 1}"
    try:
        result = run_query(db, sql, limits)
    except QueryError as exc:
        if exc.code is ErrorCode.PRIVACY:
            return None
        raise
    if result.truncated or len(result.rows) > _MAX_VALUES:
        return None
    texts = tuple(_texts(result.rows))
    return texts if all(_is_short_line(text) for text in texts) else None


def _texts(rows: Rows) -> Iterable[str]:
    for (cell,) in rows:
        if isinstance(cell, str) and cell.strip():
            yield cell


def _is_short_line(text: str) -> bool:
    return len(text) <= _MAX_VALUE_CHARS and text.isprintable()

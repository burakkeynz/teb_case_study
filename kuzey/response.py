"""Doğrulanmış sorgu sonucundan Türkçe cevap kurar. Model çağrısı yapmaz.

Sayılar yalnız sonuç satırlarından, açıklamalar yalnız sorgunun kendisinden kanıtlanan
bilgilerden gelir. Modelin serbest metni sadece netleştirme sorusunda kullanılır.
"""

import re
from collections import Counter
from collections.abc import Sequence
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from kuzey.guardrails.privacy import mentions_email
from kuzey.models import Cell, QueryResult
from kuzey.semantics.period import MONTHS
from kuzey.semantics.review import Fact, OutputColumn, Period, SemanticReview

# Terminal metni içindir. JSON'daki rows alanında yürütücünün döndürdüğü bütün satırlar bulunur.
_MAX_LISTED_ROWS = 50
_MAX_CELL_CHARS = 200
_MISSING = "veri yok"

_REFUSALS = {
    "write_request": "Yalnızca okuma yapabilirim. Verilerde değişiklik yapamam.",
    "personal_data": "Müşteri e-posta adreslerini paylaşamam.",
    "out_of_scope": "Bu soru Kuzey Market satış verisiyle yanıtlanamıyor.",
}
_GENERIC_CLARIFICATION = (
    "Soru birden çok anlama geliyor. Hangi ölçüyü ve hangi dönemi istediğinizi yazar mısınız?"
)

# Sıra, cevaptaki sıradır.
_FACT_NOTES: dict[Fact, str] = {
    "only_cancelled": "Yalnız iptal edilen siparişler kullanıldı.",
    "cancelled_excluded": "İptal edilen siparişler dahil değil.",
    "cancelled_included": "İptal edilen siparişler dahil.",
    "returns_subtracted": "İade tutarları düşüldü.",
    "returns_not_subtracted": "İadeler düşülmedi.",
    "returns_by_return_date": "İadeler, iade gününe göre alındı.",
    "returns_by_order_date": "İadeler, bağlı oldukları siparişin tarihine göre alındı.",
    "discount_not_subtracted": "İndirimler düşülmedi.",
    "shipping_added": "Kargo ücreti dahil.",
    "deleted_excluded": "Silinmiş müşteri hesapları dahil değil.",
    "deleted_included": "Silinmiş müşteri hesapları dahil.",
    "utc_time": "Tarihler UTC saatine göre.",
    "subcategories_included": "Alt kategoriler dahil.",
    "own_category_only": "Her ürün yalnız kendi kategorisinde sayıldı, üst kategoriye eklenmedi.",
    "no_date_limit": "Tarih sınırı uygulanmadı.",
    "date_limited": "Tarih sınırı uygulandı, aralığı otomatik olarak doğrulanamadı.",
}

# Yalnız sonucun nasıl okunacağını değiştiren belirsizlikler gösterilir, diğerleri loglanır.
_UNDECIDED = {
    "period": "tarih aralığı",
    "exclude_cancelled": "iptal edilen siparişlerin durumu",
    "order_status": "istenen sipariş durumlarının kapsamı",
    "average_basket": "ortalamanın sipariş başına alındığı",
    "returns_separate": "iadelerin hesaba katılışı",
    "exclude_deleted_customers": "silinmiş müşteri hesaplarının durumu",
    "local_time": "tarihlerin Türkiye saatine çevrildiği",
    "category_level": "kategori düzeyi",
}
_SETTLED_BY: dict[str, set[Fact]] = {
    "exclude_cancelled": {"cancelled_excluded", "cancelled_included", "only_cancelled"},
    "returns_separate": {"returns_subtracted", "returns_not_subtracted"},
    "exclude_deleted_customers": {"deleted_excluded", "deleted_included"},
}


def describe_result(result: QueryResult, review: SemanticReview, question: str) -> str:
    """Sonucu cümleye veya listeye çevirir, ardından varsayımları yazar."""
    columns = _columns_of(result, review)
    period = f"{_describe_period(review.period)} için " if review.period else ""
    if not result.rows:
        text = f"{period}koşullara uyan kayıt bulunamadı."
    elif len(result.rows) == 1 and not result.truncated:
        text = period + _describe_row(columns, result.rows[0])
    else:
        text = _describe_list(period, columns, result)
    notes = _notes(review)
    if mentions_email(question):
        notes.append("E-posta adresleri sonuçlarda gösterilmez.")
    return "\n".join([_capitalize(text), *notes])


def describe_refusal(reason: str) -> str:
    return _REFUSALS[reason]


def describe_clarification(question: str, model_text: str) -> str:
    """Modelin sorusunu, yalnız soru niteliğindeyse ve yeni bir sayı söylemiyorsa kullanır."""
    text = " ".join(model_text.split())
    numbers = set(re.findall(r"\d+", text)) - set(re.findall(r"\d+", question))
    # Yıl önermek normaldir ama başka bir sayı hesaplanmış sonuç sanılabilir.
    invented = [number for number in numbers if not re.fullmatch(r"20\d\d", number)]
    is_link = re.search(r"https?:|www\.|\]\(", text, re.IGNORECASE)
    if invented or is_link or not text.isprintable() or not text.endswith("?"):
        return _GENERIC_CLARIFICATION
    return text


def _columns_of(result: QueryResult, review: SemanticReview) -> list[OutputColumn]:
    """Aynı etikete sahip sütunları sırayla numaralar."""
    columns = list(review.columns)
    if len(columns) != len(result.columns):
        columns = [OutputColumn("değer", None)] * len(result.columns)
    label_counts = Counter(column.label for column in columns)
    seen: Counter[str] = Counter()
    numbered_columns = []
    for column in columns:
        seen[column.label] += 1
        repeated = label_counts[column.label] > 1
        label = f"{column.label} ({seen[column.label]})" if repeated else column.label
        numbered_columns.append(OutputColumn(label, column.unit))
    return numbered_columns


def _describe_row(columns: Sequence[OutputColumn], row: Sequence[Cell]) -> str:
    if len(row) > 1:
        cells = [
            f"{column.label}: {_format(cell, column)}"
            for column, cell in zip(columns, row, strict=True)
        ]
        return "; ".join(cells) + "."
    [column], [cell] = columns, row
    if cell is None:
        return f"{column.label} hesaplanamadı: sorgu boş değer döndürdü."
    if cell == 0 and column.unit == "count":
        return f"{column.label}: 0. Koşullara uyan kayıt yok."
    return f"{column.label}: {_format(cell, column)}."


def _describe_list(period: str, columns: Sequence[OutputColumn], result: QueryResult) -> str:
    row_count = len(result.rows)
    visible_rows = result.rows[:_MAX_LISTED_ROWS]
    lines = [f"{period}{_format_number(row_count, 0)} satır bulundu."]
    if result.truncated:
        lines = [
            f"{period}sonuç satır veya boyut sınırını aştı: yalnız ilk "
            f"{_format_number(row_count, 0)} satır alındı, liste eksik."
        ]
    if len(visible_rows) < row_count:
        lines.append(f"Burada ilk {len(visible_rows)} satır gösteriliyor.")
    lines.append(" | ".join(column.label for column in columns))
    for row in visible_rows:
        cells = [_format(cell, column) for column, cell in zip(columns, row, strict=True)]
        lines.append("- " + " | ".join(cells))
    return "\n".join(lines)


def _format(cell: Cell, column: OutputColumn) -> str:
    if cell is None:
        return _MISSING
    if isinstance(cell, str):
        return _clean(cell)
    if column.unit == "money":
        return f"{_format_number(cell, 2)} TL"
    if column.unit == "percent":
        return f"%{_format_number(cell, 2)}"
    if isinstance(cell, float) and not cell.is_integer():
        return _format_number(cell, 2)
    # Kimlik numarası ve yıl gibi değerlere binlik ayırıcı eklenmez.
    return str(int(cell)) if column.unit is None else _format_number(cell, 0)


def _format_number(value: float, decimals: int) -> str:
    """612534.41 → 612.534,41"""
    exact = Decimal(str(value))
    rounded = exact.quantize(Decimal(1).scaleb(-decimals), ROUND_HALF_UP)
    if exact and not rounded:
        rounded = Decimal(f"{exact:.1g}")  # Küçük bir değer sıfır gibi görünmesin.
    text = f"{abs(rounded):,f}".translate(str.maketrans(",.", ".,"))
    return f"-{text}" if rounded < 0 else text


def _clean(text: str) -> str:
    """Veritabanı metni terminale komut veya sahte satır yazamasın."""
    visible = "".join(char if char.isprintable() else " " for char in text)
    if len(visible) > _MAX_CELL_CHARS:
        visible = visible[: _MAX_CELL_CHARS - 1] + "…"
    return visible or "boş metin"


def _describe_period(period: Period) -> str:
    start, end = period.start, period.end
    if start.day == end.day == 1:
        months = (end.year - start.year) * 12 + end.month - start.month
        if months == 1:
            return f"{MONTHS[start.month - 1]} {start.year}"
        if months == 12 and start.month == 1:
            return f"{start.year} yılı"
    last = end - timedelta(days=1)
    return _day(start) if start == last else f"{_day(start)} - {_day(last)}"


def _day(day: date) -> str:
    return f"{day.day} {MONTHS[day.month - 1]} {day.year}"


def _notes(review: SemanticReview) -> list[str]:
    facts = set(review.facts)
    if review.period or "period" in review.undecided:
        facts -= {"no_date_limit", "date_limited"}
    notes = [text for fact, text in _FACT_NOTES.items() if fact in facts]
    if review.hidden_rankings:
        notes.insert(0, f"Sıralama ölçüsü: {', '.join(review.hidden_rankings)}.")
    lines = [" ".join(notes)] if notes else []
    unclear = [
        text
        for rule, text in _UNDECIDED.items()
        if rule in review.undecided and facts.isdisjoint(_SETTLED_BY.get(rule, set()))
    ]
    if unclear:
        lines.append(f"Otomatik olarak doğrulanamadı: {', '.join(unclear)}.")
    return lines


def _capitalize(text: str) -> str:
    first = {"i": "İ", "ı": "I"}.get(text[0], text[0].upper())
    return first + text[1:]

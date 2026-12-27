"""İki sonuç kümesini karşılaştırır. SQL metnine bakmaz."""

from collections.abc import Sequence
from decimal import Decimal
from enum import Enum
from itertools import permutations

from eval.references import Kind
from kuzey.models import Cell, Rows

# Yuvarlamanın nerede yapıldığı son kuruşu değiştirebilir.
_MONEY_TOLERANCE = Decimal("0.01")
# Kolon eşleştirmelerinin sayısını sınırlar.
_MAX_COLUMNS = 6


class Match(Enum):
    SAME = "doğru"
    WRONG_ORDER = "satır sırası yanlış"
    EXTRA_COLUMNS = "fazla kolon"
    DIFFERENT = "yanlış sonuç"

    @property
    def is_correct(self) -> bool:
        return self is Match.SAME


def compare_rows(actual: Rows, expected: Rows, kinds: Sequence[Kind], ordered: bool) -> Match:
    """Kolon adları ve kolon sırası önemsizdir, satır tekrarları sayılır."""
    if len(actual) != len(expected):
        return Match.DIFFERENT
    if not expected:
        return Match.SAME
    width = len(actual[0])
    if not len(kinds) <= width <= _MAX_COLUMNS:
        return Match.DIFFERENT
    found = Match.DIFFERENT
    for positions in permutations(range(width), len(kinds)):
        picked = [[row[position] for position in positions] for row in actual]
        if _same_in_order(picked, expected, kinds):
            found = Match.SAME
        elif _same_as_set(picked, expected, kinds):
            found = Match.WRONG_ORDER if ordered else Match.SAME
        if found is Match.SAME:
            break
    if found is Match.SAME and width > len(kinds):
        return Match.EXTRA_COLUMNS
    return found


def _same_in_order(actual: Rows, expected: Rows, kinds: Sequence[Kind]) -> bool:
    return all(_same_row(a, e, kinds) for a, e in zip(actual, expected, strict=True))


def _same_as_set(actual: Rows, expected: Rows, kinds: Sequence[Kind]) -> bool:
    remaining = list(actual)
    for row in expected:
        match = next((i for i, other in enumerate(remaining) if _same_row(other, row, kinds)), None)
        if match is None:
            return False
        del remaining[match]
    return True


def _same_row(actual: Sequence[Cell], expected: Sequence[Cell], kinds: Sequence[Kind]) -> bool:
    return all(_same_cell(a, e, kind) for a, e, kind in zip(actual, expected, kinds, strict=True))


def _same_cell(actual: Cell, expected: Cell, kind: Kind) -> bool:
    if actual is None or expected is None:
        return actual is expected
    if kind == "text" or isinstance(actual, str) or isinstance(expected, str):
        # "107" metni 107 sayısına eşit değildir.
        return type(actual) is type(expected) and actual == expected
    difference = abs(Decimal(str(actual)) - Decimal(str(expected)))
    return difference <= (_MONEY_TOLERANCE if kind == "money" else 0)

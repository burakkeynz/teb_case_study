"""Bir koşulun, kolonun belirli bir değerini eleyip elemediğini SQLite'ın kurallarıyla okur."""

import re
from collections.abc import Callable

from sqlglot import exp

from kuzey.database.functions import tr_key

EQUAL = (exp.EQ, exp.Is, exp.NullSafeEQ)
NOT_EQUAL = (exp.NEQ, exp.NullSafeNEQ)
COMPARISONS = (*EQUAL, *NOT_EQUAL, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Between)
_CONDITIONS = (exp.Where, exp.Having, exp.Join)

# Kolonun kendisi yerine karşılaştırılabilen işlevler. Sonuçları yerelde hesaplanabilir.
_TEXT_FUNCTIONS: dict[str, Callable[[str], str | None]] = {
    "lower": str.lower,
    "upper": str.upper,
    "trim": str.strip,
    "tr_key": tr_key,
}
_NUMBER = re.compile(r"\s*[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?\s*")
Value = str | float


def lets_through(column: exp.Column, value: Value) -> bool | None:
    """Kolon value olduğunda satır filtreden geçer mi? Kesin değilse None."""
    operand, accepted = _accepts(column, value)
    if accepted is None:
        return None

    node = operand if _is_truth_test(operand) else operand.parent
    joined = False
    while node is not None and node.parent is not None:
        node = node.parent
        if isinstance(node, exp.Not) and not joined:
            accepted = not accepted
        elif isinstance(node, exp.And):
            joined = True
        elif isinstance(node, exp.Paren):
            continue
        else:
            break
    if not isinstance(node, _CONDITIONS):
        return None
    if isinstance(node, exp.Join) and node.side:
        return None  # LEFT JOIN koşulu soldaki satırı elemez.
    # NOT IN (SELECT ...) gibi bir çevrede koşulun anlamı tersine dönebilir.
    if node.find_ancestor(exp.Not, exp.Or, exp.Case, exp.Except):
        return None
    return accepted


def _is_truth_test(operand: exp.Expr) -> bool:
    """WHERE is_deleted gibi, karşılaştırma olmadan koşul sayılan kolon."""
    return isinstance(operand.parent, (exp.Not, exp.And, exp.Where, exp.Having))


def _accepts(column: exp.Column, value: Value) -> tuple[exp.Expr, bool | None]:
    """Kolon value olduğunda karşılaştırma doğru mu? Karşılaştırılan ifadeyle birlikte verir.

    SQLite'ın tür kuralına göre sayısal kolon '1' metnini sayıya, metin kolonu 1 sayısını
    metne çevirir. Bir işlevin sonucunda çevirme yoktur, 1 ile '1' eşit değildir.
    """
    operand: exp.Expr = column
    current: Value | None = value
    convert: Callable[[Value], Value] | None = _to_text if isinstance(value, str) else _to_number
    while current is not None:
        parent = operand.parent
        if isinstance(parent, exp.Cast):
            convert = _to_text if parent.is_type("text") else _to_number
            current = convert(current)
        elif isinstance(parent, (exp.Anonymous, exp.Trim)):
            current = _apply_function(parent, operand, current)
            convert = None
        elif not isinstance(parent, exp.Paren):
            break
        operand = parent
    if current is None:
        return operand, None

    if _is_truth_test(operand):
        # WHERE is_deleted koşulunda 1 geçer, 0 elenir. Başka değerler için karar verilmez.
        return operand, {1: True, 0: False}.get(current)  # type: ignore[call-overload]
    test = operand.parent
    if isinstance(test, exp.In):
        others = test.expressions if test.this is operand else []
    elif isinstance(test, (*EQUAL, *NOT_EQUAL)):
        others = [test.expression if test.this is operand else test.this]
    else:
        others = []
    options = [_constant(item) for item in others]
    if not options or None in options:
        return operand, None
    if convert is not None:
        options = [convert(option) for option in options if option is not None]
    return operand, (current in options) != isinstance(test, NOT_EQUAL)


def _apply_function(function: exp.Expr, operand: exp.Expr, value: Value) -> Value | None:
    name = "trim" if isinstance(function, exp.Trim) else function.name.lower()
    if name in {"coalesce", "ifnull"}:
        return value if function.expressions[0] is operand else None
    arguments = [*function.expressions, function.args.get("expression")]
    if name not in _TEXT_FUNCTIONS or sum(item is not None for item in arguments) > 1:
        return None
    if name == "tr_key" and not isinstance(value, str):
        return None  # tr_key metin olmayan değer için NULL verir.
    return _TEXT_FUNCTIONS[name](str(value))


def _constant(node: exp.Expr) -> Value | None:
    """Sabitin değeri. Tırnaklı '1' metin, tırnaksız 1 ve 1.0 aynı sayıdır."""
    node = node.unnest()
    if isinstance(node, exp.Boolean):
        return 1 if node.this else 0
    if isinstance(node, (exp.Neg, exp.Pos)):
        number = _constant(node.this)
        if number is None or isinstance(number, str):
            return None
        return -number if isinstance(node, exp.Neg) else number
    if isinstance(node, exp.Literal) and not node.is_string:
        return int(node.name) if node.name.isdigit() else float(node.name)
    return literal_text(node)


def _to_number(value: Value) -> Value:
    return float(value) if isinstance(value, str) and _NUMBER.fullmatch(value) else value


def _to_text(value: Value) -> Value:
    return str(value)


def literal_text(node: exp.Expr) -> str | None:
    """Sabitin sorguda yazılı metnini, tr_key('...') için ise anahtarını verir."""
    node = node.unnest()
    if isinstance(node, exp.Anonymous) and node.name.lower() == "tr_key" and node.expressions:
        return tr_key(literal_text(node.expressions[0]))
    return node.name if isinstance(node, exp.Literal) else None

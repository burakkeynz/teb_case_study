"""Gemini liste fiyatları ve maliyet hesabı.

Kaynak: https://aistudio.google.com/docs/pricing (27 Aralık 2026'da okundu). Standart katman,
1 milyon token için dolar, vergi hariç. Düşünme token'ları çıktı fiyatındandır.
"""

from dataclasses import dataclass
from datetime import date

from kuzey.llm.reply import TokenUsage


@dataclass(frozen=True, slots=True)
class Price:
    input: float
    cached: float
    output: float


_PRICE_CHANGE = date(2027, 1, 1)
_PRICES = {"gemini-3.8-flash": (Price(0.75, 0.075, 3.75), Price(1.50, 0.15, 7.50))}


def price_on(model: str, day: date) -> Price | None:
    """Fiyatı bilinmeyen modelde maliyet sıfır sayılmaz ve None döner."""
    prices = _PRICES.get(model)
    return prices[day >= _PRICE_CHANGE] if prices else None


def cost_of(usage: TokenUsage, price: Price) -> float | None:
    """Dolar. Girdi veya çıktı bildirilmediyse None."""
    if usage.input_tokens is None or usage.output_tokens is None:
        return None
    cached = usage.cached_tokens or 0
    output = usage.output_tokens + (usage.thinking_tokens or 0)
    fresh = usage.input_tokens - cached
    total = fresh * price.input + cached * price.cached + output * price.output
    return total / 1_000_000

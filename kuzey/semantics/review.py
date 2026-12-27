"""Semantik incelemenin sonuç tipleri."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from enum import Enum, auto
from typing import Literal

from kuzey.llm.reply import Metric


class Verdict(Enum):
    OK = auto()
    VIOLATION = auto()
    UNKNOWN = auto()


@dataclass(frozen=True, slots=True)
class Period:
    """Yerel takvim günleri. Başlangıç dahil, bitiş hariç."""

    start: date
    end: date


# Sorgunun kendisinden kanıtlanan bilgiler. Modelin beyanı veya kullanıcının isteği yetmez.
Fact = Literal[
    "cancelled_excluded",
    "cancelled_included",
    "only_cancelled",
    "deleted_excluded",
    "deleted_included",
    "returns_subtracted",
    "returns_not_subtracted",
    "returns_by_return_date",
    "returns_by_order_date",
    "shipping_added",
    "shipping_excluded",
    "discount_not_subtracted",
    "local_time",
    "utc_time",
    "subcategories_included",
    "own_category_only",
    "no_date_limit",
    "date_limited",
]
Unit = Literal["money", "count", "percent", "number"]


@dataclass(frozen=True, slots=True)
class OutputColumn:
    """Sonuç kolonunun Türkçe adı ve birimi. Modelin yazdığı takma ad kullanılmaz."""

    label: str
    # None ise ad, tarih ve kimlik gibi değerler olduğu gibi yazılır.
    unit: Unit | None


@dataclass(frozen=True, slots=True)
class SemanticReview:
    """Kural kararları ve cevapta söylenebilecek kanıtlanmış bilgiler."""

    metric: Metric
    verdicts: Mapping[str, Verdict]
    # Kullanıcının istediği istisnalar. Sorgunun onları uyguladığını facts gösterir.
    exceptions: frozenset[str] = frozenset()
    # Sorguda gerçekten uygulandığı doğrulanan dönem.
    period: Period | None = None
    # Soruda açıkça yazan dönem.
    asked_period: Period | None = None
    facts: frozenset[Fact] = frozenset()
    columns: tuple[OutputColumn, ...] = field(default=())
    # İade adedi gibi sonuçta gösterilmeyen sıralama ölçüleri.
    hidden_rankings: tuple[str, ...] = ()
    # Şehir gibi sonuçta gösterilen ama soruda istenmeyen müşteri alanları.
    unrequested_customer_fields: tuple[str, ...] = ()

    @property
    def violations(self) -> list[str]:
        return self._rules_with(Verdict.VIOLATION)

    @property
    def undecided(self) -> list[str]:
        return self._rules_with(Verdict.UNKNOWN)

    def _rules_with(self, wanted: Verdict) -> list[str]:
        return [rule for rule, verdict in self.verdicts.items() if verdict is wanted]

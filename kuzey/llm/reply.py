"""Modelden beklenen cevabın biçimi."""

from dataclasses import dataclass
from datetime import date
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, StringConstraints, model_validator

# "type" ile tanımlansalar Pydantic her birini şemada ayrı bir $ref yapardı.
Metric = Literal[
    "revenue", "net_revenue", "average_basket", "order_count", "customer_count", "other"
]
# Kullanıcının açık isteğiyle esnetilebilen kurallar. Güvenlik ve gizlilik burada yoktur.
BusinessRule = Literal[
    "revenue_formula",
    "exclude_cancelled",
    "local_time",
    "exclude_deleted_customers",
    "returns_separate",
    "shipping_excluded",
]

_Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
_ShortText = Annotated[_Text, StringConstraints(max_length=300)]


class RuleException(BaseModel):
    """Kullanıcının istediği tek bir kural istisnası ve bunu istediği sözler."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    rule: BusinessRule
    user_words: _ShortText


class ModelReply(BaseModel):
    """Modelin tek bir soruya verdiği cevap.

    Yorum alanları sql'den önce gelir çünkü model önce soruyu yorumlar sonra sorguyu yazar.
    Serbest metin yalnız netleştirme sorusundadır. Diğer açıklamalar sabit
    seçeneklerdir ve kullanıcıya gösterilecek cümleyi uygulama kurar.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["sql", "clarification", "refusal"]
    metric: Metric = "other"
    # Yerel takvim günleri. Başlangıç dahil, bitiş hariç.
    period_start: date | None = None
    period_end: date | None = None
    period_basis: Literal["stated", "relative_to_last_order", "all_data"] | None = None
    return_measure: Literal["quantity", "amount", "records", "orders"] | None = None
    return_timing: Literal["return_date", "order_date"] | None = None
    category_level: Literal["direct", "root", "subtree"] | None = None
    rule_exceptions: tuple[RuleException, ...] = ()
    sql: _Text | None = None
    clarification_question: _ShortText | None = None
    refusal_reason: Literal["write_request", "personal_data", "out_of_scope"] | None = None

    @model_validator(mode="after")
    def _check_consistency(self) -> Self:
        contents = {
            "sql": self.sql,
            "clarification": self.clarification_question,
            "refusal": self.refusal_reason,
        }
        filled = [kind for kind, content in contents.items() if content is not None]
        if filled != [self.kind]:
            raise ValueError("yalnız kind ile belirtilen içerik dolu olmalı")
        if self.period_start and self.period_end and self.period_start >= self.period_end:
            raise ValueError("dönemin başlangıcı bitişinden önce olmalı")
        return self


@dataclass(frozen=True, slots=True)
class TokenUsage:
    """Sağlayıcının bildirdiği tüketim. None "bildirilmedi" demektir, sıfır değildir."""

    model: str
    input_tokens: int | None
    cached_tokens: int | None
    output_tokens: int | None
    thinking_tokens: int | None
    seconds: float


@dataclass(frozen=True, slots=True)
class Generation:
    """Tek bir model çağrısının sonucu."""

    reply: ModelReply
    usage: TokenUsage


def reply_schema() -> dict[str, Any]:
    """Sağlayıcıya verilecek JSON Schema. Bütün alanlar zorunludur, boş olan null yazılır."""
    schema: dict[str, Any] = _without_unsent_keywords(ModelReply.model_json_schema())
    for definition in (schema, *schema["$defs"].values()):
        definition["required"] = list(definition["properties"])
    return schema


# Gemini varsayılan değeri ve metin uzunluğunu desteklemediği için uzunluğu cevap gelince
# Pydantic denetler. Başlık ve açıklama yalnız token harcar, alanları prompt anlatır.
_UNSENT_KEYWORDS = {"default", "minLength", "maxLength", "title", "description"}


def _without_unsent_keywords(node: Any) -> Any:
    if isinstance(node, dict):
        return {
            key: _without_unsent_keywords(value)
            for key, value in node.items()
            if key not in _UNSENT_KEYWORDS
        }
    if isinstance(node, list):
        return [_without_unsent_keywords(item) for item in node]
    return node

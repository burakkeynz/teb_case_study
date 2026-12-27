"""Kullanıcıya gösterilebilir hatalar."""

from collections.abc import Sequence
from enum import Enum, auto

UNEXPECTED_FAILURE_MESSAGE = "Soru teknik bir hata nedeniyle yanıtlanamadı."


class KuzeyError(Exception):
    """Mesajı kullanıcıya aynen gösterilebilen, hassas veri taşımayan hata."""


class InputError(KuzeyError):
    """Komut, dosya yolu veya girdi biçimi geçersiz."""


class OutputError(KuzeyError):
    """Sonuç dosyası diske yazılamadı."""


class QuestionError(KuzeyError):
    """Tek bir soru yanıtlanamadı. Diğer sorular etkilenmez."""


class ModelError(QuestionError):
    """Dil modelinden kullanılabilir bir cevap alınamadı.

    Loga yazılan reason sağlayıcının mesajını değil yalnız kısa bir kodu taşır.
    """

    def __init__(self, message: str, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


class ErrorCode(Enum):
    """Sorgunun neden sonuç vermediği."""

    SYNTAX = auto()
    SCHEMA = auto()
    AUTHORIZATION = auto()
    POLICY = auto()
    PRIVACY = auto()
    TIMEOUT = auto()
    LIMIT = auto()
    DATABASE = auto()

    @property
    def repairable(self) -> bool:
        """Meşru bir soruda SQL yeniden yazılarak düzelebilir mi?

        Yazma girişimi, sızıntı ve kaynak aşımı yeniden denenmez çünkü tekrar etmek
        riski veya maliyeti artırır.
        """
        return self in {ErrorCode.SYNTAX, ErrorCode.SCHEMA, ErrorCode.AUTHORIZATION}


_QUERY_MESSAGES = {
    ErrorCode.SYNTAX: "Soru için geçerli bir sorgu oluşturulamadı.",
    ErrorCode.SCHEMA: "Sorgu, veritabanında bulunmayan bir alana başvurdu.",
    ErrorCode.AUTHORIZATION: "Sorgu, erişim izni olmayan bir alan veya işlev kullandı.",
    ErrorCode.POLICY: "Yalnızca veri okuyan tek bir sorgu çalıştırılabilir.",
    ErrorCode.PRIVACY: "Sonuç kişisel veri içerdiği için gösterilemiyor.",
    ErrorCode.TIMEOUT: "Sorgu izin verilen sürede tamamlanamadı.",
    ErrorCode.LIMIT: "Sorgu izin verilen boyut sınırını aştı.",
    ErrorCode.DATABASE: "Veritabanı okunurken bir hata oluştu.",
}


class QueryError(QuestionError):
    """Sorgu reddedildi veya çalıştırılamadı.

    Mesaj kullanıcı içindir. code ve hint sorguyu düzeltecek adımda kullanılır ve hint
    yalnız tablo, kolon veya işlev adı taşır.
    """

    def __init__(self, code: ErrorCode, hint: str | None = None) -> None:
        super().__init__(_QUERY_MESSAGES[code])
        self.code = code
        self.hint = hint if hint is not None and _is_plain_name(hint) else None


class RuleViolationError(QuestionError):
    """Sorgu güvenli ama bir iş kuralına uymuyor. Sonucu yanıltıcı olacağı için verilmez."""

    def __init__(self, rules: Sequence[str]) -> None:
        super().__init__("Soru için iş kurallarına uygun bir sorgu oluşturulamadı.")
        self.rules = tuple(rules)


class UnrequestedFieldsError(QuestionError):
    """Sorgu, soruda istenmeyen müşteri alanlarını gösterecekti."""

    def __init__(self, fields: Sequence[str]) -> None:
        super().__init__(
            f"Sorudan şu müşteri alanlarını istediğiniz anlaşılmıyor: {', '.join(fields)}. "
            "Hangi alanları istediğinizi yazar mısınız? E-posta adresleri paylaşılmaz."
        )


def user_message(exc: Exception) -> str:
    """Beklenmeyen hatanın metni yol, SQL veya veri içerebileceği için dışarı verilmez."""
    return str(exc) if isinstance(exc, KuzeyError) else UNEXPECTED_FAILURE_MESSAGE


def log_label(exc: Exception) -> str:
    """Hatanın loga yazılabilecek, veri içermeyen adı."""
    if isinstance(exc, QueryError):
        return exc.code.name
    if isinstance(exc, ModelError):
        return exc.reason
    if isinstance(exc, RuleViolationError):
        return f"RULE({', '.join(exc.rules)})"
    return type(exc).__name__


def _is_plain_name(text: str) -> bool:
    # Tırnaklı bir SQL adı her metni taşıyabildiği için yalnız sıradan adlar dışarı çıkar.
    return text.isascii() and text.replace(".", "_").isidentifier() and len(text) <= 100

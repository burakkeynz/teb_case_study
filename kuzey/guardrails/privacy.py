"""E-posta adreslerinin sorudan modele, sonuçtan kullanıcıya geçmesini engeller."""

import re

from kuzey.errors import ErrorCode, KuzeyError, QueryError
from kuzey.models import QuestionHandler, QuestionResult, Rows

MASK = "[e-posta gizlendi]"

# Uzunluk sınırları, "@" içermeyen uzun metinlerde sürenin karesel büyümesini önler.
_EMAIL = re.compile(r"[\w.%+-]{1,64}@[\w-]{1,63}(?:\.[\w-]{1,63})+")

_EMAIL_WORD = re.compile(r"\be[- ]?posta|\be?[- ]?mail", re.IGNORECASE)


def mask_emails(text: str) -> str:
    return _EMAIL.sub(MASK, text)


def mentions_email(question: str) -> bool:
    """Soruda e-posta sözü geçiyor mu? Maskelenmiş bir adres istek sayılmaz."""
    return _EMAIL_WORD.search(question.replace(MASK, " ")) is not None


def contains_email(text: str) -> bool:
    return _EMAIL.search(text) is not None


def check_text(text: str) -> None:
    if contains_email(text):
        raise QueryError(ErrorCode.PRIVACY)


def check_rows(rows: Rows) -> None:
    for row in rows:
        for cell in row:
            if isinstance(cell, str):
                check_text(cell)


def protect(handler: QuestionHandler) -> QuestionHandler:
    """İşleyicinin girdisini maskeler, sonucunu ve gösterilecek hata mesajını denetler."""

    def protected(question: str) -> QuestionResult:
        try:
            result = handler(mask_emails(question))
        except KuzeyError as exc:
            # KuzeyError mesajları kullanıcıya aynen gösterilir.
            if contains_email(str(exc)):
                raise QueryError(ErrorCode.PRIVACY) from None
            raise
        check_text(result.answer)
        if result.sql is not None:
            check_text(result.sql)
        if result.rows is not None:
            check_rows(result.rows)
        return result

    return protected

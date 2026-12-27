"""Toplu soru işleme ve sonuç dosyasının atomik yazımı."""

import json
import logging
import os
import stat
from collections.abc import Iterable
from dataclasses import asdict
from pathlib import Path
from tempfile import NamedTemporaryFile

from kuzey.errors import InputError, OutputError, log_label, user_message
from kuzey.guardrails.privacy import mask_emails
from kuzey.models import BatchItem, BatchRecord, QuestionHandler, QuestionResult, Status

logger = logging.getLogger(__name__)

_MISSING_QUESTION = "question alanı eksik veya boş."


def load_items(path: Path) -> list[BatchItem]:
    """Dosyanın bütünü bozuksa InputError verir. Tek öğedeki hata yalnız o öğeyi etkiler."""
    try:
        # utf-8-sig, Windows araçlarının eklediği BOM işaretini de kabul eder.
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except OSError as exc:
        raise InputError(f"Soru dosyası okunamadı: {path}") from exc
    except (ValueError, RecursionError) as exc:
        raise InputError(f"Soru dosyası geçerli bir UTF-8 JSON değil: {path}") from exc
    if not isinstance(payload, list):
        raise InputError("Soru dosyası bir JSON listesi olmalı.")
    return [_parse_item(entry) for entry in payload]


def run_batch(
    items: Iterable[BatchItem], handler: QuestionHandler
) -> tuple[list[BatchRecord], bool]:
    """Her girdi için aynı sırada tek kayıt üretir.

    İkinci değer, geçerli soruların tamamının teknik hatayla bittiğini bildirir. Ret,
    netleştirme ve biçimi bozuk öğe teknik hata sayılmaz.
    """
    records = []
    valid_statuses = []
    for position, item in enumerate(items, start=1):
        result = _answer(position, item, handler)
        if item.problem is None:
            valid_statuses.append(result.status)
        item_id = mask_emails(item.id) if isinstance(item.id, str) else item.id
        question = mask_emails(item.question) if item.question is not None else None
        record = BatchRecord(item_id, question, result.sql, result.rows, result.answer)
        records.append(record)
    all_failed = bool(valid_statuses) and all(status is Status.ERROR for status in valid_statuses)
    return records, all_failed


def write_records(path: Path, records: Iterable[BatchRecord]) -> None:
    """Kayıtları JSON listesi olarak yazar. Yazma yarıda kalırsa eski dosya bozulmaz."""
    payload = [asdict(record) for record in records]
    text = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False)
    try:
        _replace_file(path, text + "\n")
    except OSError as exc:
        raise OutputError(f"Sonuç dosyası yazılamadı: {path}") from exc


def _parse_item(entry: object) -> BatchItem:
    if not isinstance(entry, dict):
        return BatchItem(None, None, "Girdi öğesi id ve question alanları olan bir nesne olmalı.")
    raw_id = entry.get("id")
    raw_question = entry.get("question")
    # Python'da bool int'in alt sınıfı olduğu için kimlik olarak kabul edilmez.
    valid_id = isinstance(raw_id, (str, int)) and not isinstance(raw_id, bool)
    item_id = raw_id if valid_id else None
    question = raw_question if isinstance(raw_question, str) else None
    if not valid_id:
        return BatchItem(item_id, question, "id alanı eksik veya geçersiz.")
    if question is None or not question.strip():
        return BatchItem(item_id, question, _MISSING_QUESTION)
    return BatchItem(item_id, question)


def _answer(position: int, item: BatchItem, handler: QuestionHandler) -> QuestionResult:
    if item.problem is not None or item.question is None:
        return QuestionResult(Status.ERROR, item.problem or _MISSING_QUESTION)
    try:
        return handler(item.question)
    except Exception as exc:
        # Diğer sorulara devam et. Günlüğe soru veya hata metni yazma.
        logger.error("%d. soru yanıtlanamadı (%s)", position, log_label(exc))
        return QuestionResult(Status.ERROR, user_message(exc))


def _replace_file(path: Path, text: str) -> None:
    # Atomik değişim için geçici dosyayı hedefle aynı dizinde tut.
    temporary = NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        # Eşi olmayan surrogate UTF-8'e yazılamadığı için geçerli JSON kaçışına çevrilir.
        errors="backslashreplace",
        dir=path.parent,
        prefix=".kuzey-",
        suffix=".tmp",
        delete=False,
    )
    try:
        with temporary:
            temporary.write(text)
            temporary.flush()
            os.fsync(temporary.fileno())
        os.chmod(temporary.name, _final_mode(path))
        os.replace(temporary.name, path)
    finally:
        Path(temporary.name).unlink(missing_ok=True)


def _final_mode(path: Path) -> int:
    """Var olan dosyanın iznini korur, yeni dosyada kullanıcının umask ayarına uyar."""
    if path.exists():
        return stat.S_IMODE(path.stat().st_mode)
    # umask ancak değiştirilerek okunabildiği için hemen eski değerine döndürülür.
    umask = os.umask(0o077)
    os.umask(umask)
    return 0o666 & ~umask

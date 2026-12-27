"""Kuzey Market komut satırı arayüzü."""

import argparse
import logging
import os
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

from kuzey import batch
from kuzey.app import build_question_handler
from kuzey.config import load_log_level
from kuzey.errors import InputError, KuzeyError, QuestionError, user_message
from kuzey.models import QuestionHandler, Status
from kuzey.paths import database_files, resolve_input, resolve_output

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_USAGE = 2  # argparse da hatalı kullanımda 2 döndürür.

logger = logging.getLogger("kuzey.cli")

type HandlerFactory = Callable[[Path], QuestionHandler]


def main(
    argv: Sequence[str] | None = None,
    handler_factory: HandlerFactory = build_question_handler,
) -> int:
    args = _parse_args(argv)
    try:
        _configure_logging(load_log_level(os.environ))
        db = resolve_input(args.db, "Veritabanı")
        if args.question is not None:
            _run_single(db, args.question, handler_factory)
        else:
            _run_batch(db, args.batch, args.out, handler_factory)
    except InputError as exc:
        print(f"Hata: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except Exception as exc:
        if not isinstance(exc, KuzeyError):
            logger.error("İşlem tamamlanamadı (%s)", type(exc).__name__)
        print(f"Hata: {user_message(exc)}", file=sys.stderr)
        return EXIT_FAILURE
    return EXIT_OK


def _configure_logging(level: str | None) -> None:
    # SDK günlükleri sorgu veya sunucu yanıtı içerebilir.
    if level is None:
        return
    console = logging.StreamHandler()
    console.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    app_logger = logging.getLogger("kuzey")
    app_logger.handlers = [console]
    app_logger.setLevel(level)


def _run_single(db: Path, question: str, handler_factory: HandlerFactory) -> None:
    if not question.strip():
        raise InputError("Soru boş olamaz.")
    handler = handler_factory(db)
    result = handler(question)
    if result.status is Status.ERROR:
        raise QuestionError(result.answer)
    print(result.answer)


def _run_batch(
    db: Path, batch_path: Path, output_path: Path, handler_factory: HandlerFactory
) -> None:
    # İlk ücretli çağrıdan önce dosya yollarını ve JSON biçimini kontrol et.
    questions_file = resolve_input(batch_path, "Soru dosyası")
    output_file = resolve_output(output_path, [*database_files(db), questions_file])
    items = batch.load_items(questions_file)
    handler = handler_factory(db)
    records, all_failed = batch.run_batch(items, handler)
    batch.write_records(output_file, records)
    if all_failed:
        raise QuestionError(f"Hiçbir soru yanıtlanamadı. Nedenleri sonuç dosyasında: {output_path}")


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="ask.py",
        description="Kuzey Market verisine Türkçe soru sorun.",
        allow_abbrev=False,
    )
    parser.add_argument("--db", type=Path, required=True, help="SQLite veritabanı yolu")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--question", help="Tek soru")
    mode.add_argument("--batch", type=Path, help="Soru listesini içeren JSON dosyası")
    parser.add_argument("--out", type=Path, help="Batch sonuçlarının yazılacağı JSON dosyası")
    args = parser.parse_args(argv)
    if args.batch is not None and args.out is None:
        parser.error("--batch ile birlikte --out gerekli")
    if args.batch is None and args.out is not None:
        parser.error("--out yalnız --batch ile kullanılabilir")
    return args


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    sys.exit(main())

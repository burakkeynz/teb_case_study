"""Soruları gerçek modelle bir kez çalıştırır ve olanı kaydeder. Puanlamaz, referans okumaz.

    python -m eval.run --db DB --set main --official sample_questions.json --out runs/main

--live verilmezse yalnız çağrı sayısını ve tahmini maliyeti yazar. Aynı komut, yarıda kalmış
koşuyu kaldığı yerden sürdürür.
"""

import argparse
import json
import logging
import os
import platform
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import kuzey
from eval.pricing import cost_of, price_on
from eval.records import (
    Event,
    RunError,
    RunFolder,
    check_frozen,
    file_digest,
    is_unavailable,
    questions_of,
    results_by_id,
    source_digest,
)
from kuzey.config import ModelSettings, QueryLimits, load_limits, load_model_settings
from kuzey.database.catalog import check_database
from kuzey.errors import KuzeyError, ModelError, log_label, user_message
from kuzey.guardrails.privacy import protect
from kuzey.guardrails.request import refusal_reason
from kuzey.llm.gemini import GeminiClient
from kuzey.llm.prompts import Prompt
from kuzey.llm.reply import Generation, TokenUsage
from kuzey.models import QuestionResult, Status
from kuzey.semantics.known_values import read_known_values
from kuzey.workflow import QuestionWorkflow, RunMetrics

type Generate = Callable[[Prompt], Generation]

_GENERATIONS_PER_QUESTION = 2
_HTTP_ATTEMPTS = 2
# Anahtar, model adı veya istek biçimi yanlışsa hata sonraki soruda da sürer.
_FATAL = {"HTTP_400", "HTTP_401", "HTTP_403", "HTTP_404"}
_MAX_UNAVAILABLE_IN_A_ROW = 3
_OBSERVED_LOGGERS = ("kuzey.llm.gemini", "kuzey.workflow", "httpx2")

# Maliyet tahmini canlı denemenin girdisine, üstüne pay eklenmiş çıktıya ve %16 onarıma dayanır.
_EXPECTED = TokenUsage("", 3050, None, 1200, None, 0)
_EXPECTED_REPAIRS = 0.16
_LARGEST = TokenUsage("", 3300, None, 8192, None, 0)


class Observer(logging.Handler):
    """Uygulamanın döndürmediği ama loga verdiği ölçümleri toplar.

    Kullanılamayan cevabın token'ları ve HTTP tekrarları yalnız burada görünür. Log metni
    saklanmaz, yalnız sayılar alınır.
    """

    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.clear()

    def clear(self) -> None:
        self.usages: list[TokenUsage] = []
        self.http_statuses: list[int] = []
        self.metrics: RunMetrics | None = None

    def emit(self, record: logging.LogRecord) -> None:
        arguments = record.args if isinstance(record.args, tuple) else ()
        if record.name == "httpx2" and str(record.msg).startswith("HTTP Request"):
            self.http_statuses += [item for item in arguments if isinstance(item, int)]
        for item in arguments:
            if isinstance(item, TokenUsage):
                self.usages.append(item)
            elif isinstance(item, RunMetrics):
                self.metrics = item

    def __enter__(self) -> "Observer":
        self._levels = {name: logging.getLogger(name).level for name in _OBSERVED_LOGGERS}
        for name in _OBSERVED_LOGGERS:
            logging.getLogger(name).setLevel(logging.INFO)
            logging.getLogger(name).addHandler(self)
        return self

    def __exit__(self, *_: object) -> None:
        for name, level in self._levels.items():
            logging.getLogger(name).setLevel(level)
            logging.getLogger(name).removeHandler(self)


class Recorder:
    """Uygulamanın kurduğu akışı değiştirmeden her model çağrısını kaydeder."""

    def __init__(
        self, folder: RunFolder, generate: Generate, db: Path, limits: QueryLimits
    ) -> None:
        self._folder = folder
        self._generate = generate
        self._observer = Observer()
        workflow = QuestionWorkflow(db, limits, read_known_values(db, limits), self._call_model)
        self._answer = protect(workflow.answer)

    def ask(self, question_id: str, question: str, attempt: int) -> Event:
        """attempt sorunun koşuda kaçıncı kez başladığını gösterir, onarım sayısı değildir."""
        self._base = {"id": question_id, "attempt": attempt}
        self._model_error: str | None = None
        error = None
        with self._observer:
            self._observer.clear()
            started = time.monotonic()
            try:
                result = self._answer(question)
            except Exception as exc:  # Toplu çalıştırmadaki gibi bir soru diğerlerini durdurmaz.
                result = QuestionResult(Status.ERROR, user_message(exc))
                error = log_label(exc)
            seconds = time.monotonic() - started
            metrics = self._observer.metrics
        event: Event = {
            "type": "question",
            **self._base,
            "question": question,
            "status": result.status.name,
            "error": error or (metrics.problem if metrics else None),
            "model_error": self._model_error,
            "answer": result.answer,
            "sql": result.sql,
            "rows": [list(row) for row in result.rows] if result.rows is not None else None,
            "seconds": round(seconds, 3),
        }
        self._folder.append(event)
        return event

    def _call_model(self, prompt: Prompt) -> Generation:
        self._observer.usages.clear()
        self._observer.http_statuses.clear()
        event: Event = {
            "type": "call",
            **self._base,
            "at": datetime.now(UTC).isoformat(timespec="seconds"),
            "previous_attempt": json.loads(prompt.request).get("previous_attempt"),
            "reply": None,
            "usage": None,
            "model_error": None,
        }
        started = time.monotonic()
        try:
            generation = self._generate(prompt)
            event["reply"] = generation.reply.model_dump(mode="json")
            event["usage"] = asdict(generation.usage)
            return generation
        except ModelError as exc:
            self._model_error = event["model_error"] = exc.reason
            if self._observer.usages:  # Cevap geldi ama kullanılamadı, token yine harcandı.
                event["usage"] = asdict(self._observer.usages[-1])
            raise
        finally:
            event["seconds"] = round(time.monotonic() - started, 3)
            event["http_statuses"] = list(self._observer.http_statuses)
            self._folder.append(event)


def run_questions(
    folder: RunFolder,
    questions: Mapping[str, str],
    recorder: Recorder,
    max_calls: int,
    retry_unavailable: bool = False,
    pause: float = 0.0,
) -> str | None:
    """Kalan soruları sırayla çalıştırır. Erken durduysa nedenini döndürür."""
    events = folder.events()
    done = results_by_id(events)
    if retry_unavailable:
        done = {key: event for key, event in done.items() if not _was_unavailable(event)}
    calls = sum(event["type"] == "call" for event in events)
    unavailable_in_a_row = 0
    for question_id, question in questions.items():
        if question_id in done:
            continue
        # Onarım hakkı yarıda kesilmesin diye soru başlamadan iki çağrılık yer aranır.
        needed = 0 if refusal_reason(question) else _GENERATIONS_PER_QUESTION
        if calls + needed > max_calls:
            return f"çağrı sınırı doldu ({calls}/{max_calls})"
        attempt = 1 + max((e["attempt"] for e in events if e["id"] == question_id), default=0)
        result = recorder.ask(question_id, question, attempt)
        calls = sum(event["type"] == "call" for event in folder.events())
        print(f"{question_id}: {result['status']} ({result['seconds']:.1f} sn)", flush=True)
        if result["model_error"] in _FATAL:
            return f"istek reddedildi ({result['model_error']}); anahtarı ve model adını denetleyin"
        unavailable_in_a_row = unavailable_in_a_row + 1 if _was_unavailable(result) else 0
        if unavailable_in_a_row == _MAX_UNAVAILABLE_IN_A_ROW:
            return f"modele art arda {unavailable_in_a_row} soruda ulaşılamadı"
        if pause and needed:
            time.sleep(pause)
    return None


def _was_unavailable(event: Event) -> bool:
    return is_unavailable(event["model_error"])


def describe_plan(questions: Mapping[str, str], model: str, max_calls: int) -> str:
    """Çağrı üst sınırı ve maliyet. Ağ kullanmaz."""
    asked = sum(refusal_reason(question) is None for question in questions.values())
    lines = [
        f"Soru: {len(questions)}, modele gidecek: {asked}",
        f"Üretim üst sınırı: {max_calls}, HTTP isteği üst sınırı: {max_calls * _HTTP_ATTEMPTS}",
    ]
    price = price_on(model, datetime.now(UTC).date())
    if price is None:
        return "\n".join([*lines, f"{model} için fiyat bilinmiyor, maliyet hesaplanamadı."])
    expected = (cost_of(_EXPECTED, price) or 0) * asked * (1 + _EXPECTED_REPAIRS)
    ceiling = (cost_of(_LARGEST, price) or 0) * max_calls
    lines.append(
        f"Tahmini maliyet: {expected:.2f} $, üretim tavanı: {ceiling:.2f} $, HTTP tekrarları da "
        f"ücretlenirse: {ceiling * _HTTP_ATTEMPTS:.2f} $ (vergi hariç)"
    )
    return "\n".join(lines)


def default_max_calls(questions: Mapping[str, str]) -> int:
    asked = sum(refusal_reason(question) is None for question in questions.values())
    return asked * _GENERATIONS_PER_QUESTION


def build_manifest(
    set_name: str, questions: Mapping[str, str], db: Path, limits: QueryLimits, model: ModelSettings
) -> dict[str, Any]:
    """Aynı koşu sayılmak için değişmemesi gereken her şey. Anahtarı içermez."""
    return {
        "set": set_name,
        "questions": dict(questions),
        "model": model.model,
        "thinking_level": model.thinking_level,
        "limits": asdict(limits),
        "db_sha256": file_digest(db),
        "app_sha256": source_digest(Path(kuzey.__path__[0])),
        "frozen": check_frozen(),
        "python": platform.python_version(),
    }


def main(argv: Sequence[str] | None = None, generate: Generate | None = None) -> int:
    """generate yalnız testlerde verilir. Verilmezse gerçek istemci kurulur."""
    args = _parse_args(argv)
    try:
        questions = questions_of(args.set, args.official)
        if args.only:
            questions = _select(questions, args.only)
        max_calls = args.max_calls or default_max_calls(questions)
        model_name = os.environ.get("GEMINI_MODEL", "").strip() or ModelSettings("").model
        print(describe_plan(questions, model_name, max_calls))
        if not args.live:
            print("Model çağrılmadı. Gerçek koşu için --live ekleyin.")
            return 0
        limits = load_limits(os.environ)
        check_database(args.db, limits)
        settings = load_model_settings(os.environ)
        folder = RunFolder(args.out)
        folder.open(build_manifest(args.set, questions, args.db, limits, settings))
        recorder = Recorder(folder, generate or GeminiClient(settings).generate, args.db, limits)
        stopped = run_questions(
            folder, questions, recorder, max_calls, args.retry_unavailable, args.pause
        )
    except (RunError, KuzeyError) as exc:
        print(f"Hata: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nDurduruldu. Aynı komut kaldığı yerden sürdürür.", file=sys.stderr)
        return 1
    failed = [key for key, e in results_by_id(folder.events()).items() if _was_unavailable(e)]
    if failed:
        print(f"Modele ulaşılamayan sorular: {', '.join(failed)}. --retry-unavailable ile denenir.")
    if stopped:
        print(f"Koşu tamamlanmadı: {stopped}.", file=sys.stderr)
        return 1
    print(f"Koşu tamamlandı: {folder.path}")
    return 0


def _select(questions: Mapping[str, str], wanted: Sequence[str]) -> dict[str, str]:
    unknown = [key for key in wanted if key not in questions]
    if unknown:
        raise RunError(f"Kümede olmayan soru: {', '.join(unknown)}")
    return {key: text for key, text in questions.items() if key in wanted}


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m eval.run", allow_abbrev=False)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--set", choices=("main", "holdout"), required=True)
    parser.add_argument("--official", type=Path, help="Resmî sample_questions.json (main için)")
    parser.add_argument("--only", nargs="+", metavar="ID", help="Yalnız bu soruları çalıştır")
    parser.add_argument("--out", type=Path, required=True, help="Koşu klasörü")
    parser.add_argument("--live", action="store_true", help="Ücretli model çağrısını aç")
    parser.add_argument("--max-calls", type=int, help="Koşudaki toplam üretim sınırı")
    parser.add_argument("--pause", type=float, default=0.0, help="Sorular arası bekleme (sn)")
    parser.add_argument("--retry-unavailable", action="store_true")
    args = parser.parse_args(argv)
    if args.official and args.set != "main":
        parser.error("--official yalnız main kümesiyle kullanılır")
    if args.max_calls is not None and args.max_calls < 1:
        parser.error("--max-calls en az 1 olmalı")
    return args


if __name__ == "__main__":
    sys.exit(main())

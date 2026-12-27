"""Kayıtlı bir koşuyu puanlar. Model çağırmaz, istenildiği kadar yinelenebilir.

    python -m eval.score --run runs/main --db DB --second-sql tests/fixtures/market.sql

Kollar aynı kayıtlı adaylardan türetilir. Güvenlik denetimi hepsinde açıktır:
  A   ilk aday, semantik denetim ve onarım yok
  A+  A ve SQL hatasında kayıtlı onarım
  B   A ve semantik denetim; ihlalde cevap verilmez
  C   gerçek akış (B ve onarım)
"""

import argparse
import contextlib
import math
import sqlite3
import statistics
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from pathlib import Path

import kuzey
from eval.compare import Match, compare_rows
from eval.pricing import cost_of, price_on
from eval.records import (
    Event,
    RunError,
    RunFolder,
    check_frozen,
    file_digest,
    is_unavailable,
    results_by_id,
    source_digest,
)
from eval.references import REFERENCES, Reference, reference_rows
from kuzey.config import QueryLimits
from kuzey.errors import KuzeyError, QueryError, log_label
from kuzey.guardrails.privacy import contains_email, mask_emails
from kuzey.llm.reply import ModelReply, TokenUsage
from kuzey.models import Rows
from kuzey.query import run_query
from kuzey.semantics.checks import review_query
from kuzey.semantics.known_values import KnownValues, read_known_values

ARMS = ("A", "A+", "B", "C")


class Outcome(Enum):
    CORRECT = "doğru"
    WRONG = "yanlış"
    ABSTAINED = "cevap yok"
    # Bu kolun ihtiyaç duyduğu model çıktısı koşuda hiç üretilmedi.
    UNMEASURED = "ölçülemedi"


@dataclass(frozen=True, slots=True)
class Candidate:
    """Kayıtlı bir model cevabının denetimlerden bağımsız olarak yeniden değerlendirilmesi."""

    has_sql: bool
    # Güvenlik denetimi veya yürütme hatası.
    error: str | None = None
    repairable: bool = False
    match: Match | None = None
    violations: tuple[str, ...] = ()
    undecided: tuple[str, ...] = ()
    review_ms: float | None = None

    @property
    def outcome(self) -> Outcome:
        """Semantik karar yok sayıldığında kullanıcının göreceği sonuç."""
        if self.match is None:
            return Outcome.ABSTAINED
        return Outcome.CORRECT if self.match.is_correct else Outcome.WRONG


@dataclass(frozen=True, slots=True)
class Scored:
    id: str
    reference: Reference
    result: Event
    # Son denemenin model çağrıları.
    calls: tuple[Event, ...]
    candidates: tuple[Candidate, ...]
    # Satır referansı olmayan davranış sorularında boştur.
    arms: dict[str, Outcome]
    final_match: Match | None

    @property
    def repaired(self) -> bool:
        return len(self.calls) > 1

    @property
    def repaired_for_rule(self) -> bool:
        return self.repaired and is_rule_repair(self.calls[1])


class Scorer:
    def __init__(self, db: Path, limits: QueryLimits, known_values: KnownValues) -> None:
        self._db = db
        self._limits = limits
        self._known_values = known_values

    def score(self, reference: Reference, result: Event, calls: Sequence[Event]) -> Scored:
        expected = reference_rows(self._db, reference) if reference.sql else None
        question = mask_emails(result["question"])
        candidates = tuple(
            self._replay(ModelReply.model_validate(call["reply"]), question, reference, expected)
            for call in calls
            if call["reply"] is not None
        )
        final_match = None
        if expected is not None and result["rows"] is not None:
            final_match = compare_rows(
                result["rows"], expected, reference.columns, reference.ordered
            )
        arms = _arms(candidates, final_match) if expected is not None else {}
        return Scored(result["id"], reference, result, tuple(calls), candidates, arms, final_match)

    def _replay(
        self, reply: ModelReply, question: str, reference: Reference, expected: Rows | None
    ) -> Candidate:
        if reply.sql is None:
            return Candidate(has_sql=False)
        error, repairable, match = None, False, None
        try:
            rows = run_query(self._db, reply.sql, self._limits).rows
        except QueryError as exc:
            error, repairable = log_label(exc), exc.code.repairable
        else:
            if expected is not None:
                match = compare_rows(rows, expected, reference.columns, reference.ordered)
        started = time.perf_counter()
        try:
            review = review_query(reply, question, self._known_values)
        except QueryError:  # Çözümlenemeyen SQL güvenlik denetiminde zaten elenmiştir.
            return Candidate(True, error, repairable, match)
        elapsed = (time.perf_counter() - started) * 1000
        violations = tuple(review.violations) if review else ()
        undecided = tuple(review.undecided) if review else ()
        return Candidate(True, error, repairable, match, violations, undecided, elapsed)


def _arms(candidates: Sequence[Candidate], final_match: Match | None) -> dict[str, Outcome]:
    if final_match is None:
        final = Outcome.ABSTAINED
    else:
        final = Outcome.CORRECT if final_match.is_correct else Outcome.WRONG
    if not candidates:
        return {**dict.fromkeys(ARMS, Outcome.ABSTAINED), "C": final}
    first = candidates[0]
    with_repair = first.outcome
    if first.error and first.repairable:
        if first.violations:
            # Gerçek onarım kural ihlali için istendi. SQL hatası için istenecek aday yok.
            with_repair = Outcome.UNMEASURED
        elif len(candidates) > 1:
            with_repair = candidates[1].outcome
    return {
        "A": first.outcome,
        "A+": with_repair,
        "B": Outcome.ABSTAINED if first.violations else first.outcome,
        "C": final,
    }


def is_rule_repair(call: Event) -> bool:
    previous = call["previous_attempt"] or {}
    return bool(previous.get("broken_rules") or previous.get("unapplied_exceptions"))


def score_run(folder: RunFolder, db: Path) -> tuple[list[Scored], list[str]]:
    """Puanları ve raporda görünmesi gereken uyarıları döndürür."""
    manifest = folder.manifest()
    if check_frozen() != manifest["frozen"]:
        raise RunError("Koşu, dondurulmuş referansların başka bir sürümüyle yapılmış.")
    if file_digest(db) != manifest["db_sha256"]:
        raise RunError("Veritabanı koşudakinden farklı.")
    references = REFERENCES[manifest["set"]]
    unknown = set(manifest["questions"]) - set(references)
    if unknown:
        raise RunError(f"Referansı olmayan soru: {', '.join(sorted(unknown))}")

    limits = QueryLimits(**manifest["limits"])
    scorer = Scorer(db, limits, read_known_values(db, limits))
    events = folder.events()
    results = results_by_id(events)
    scored = []
    for question_id in manifest["questions"]:
        if question_id not in results:
            continue
        result = results[question_id]
        calls = [
            event
            for event in events
            if event["type"] == "call"
            and (event["id"], event["attempt"]) == (question_id, result["attempt"])
        ]
        scored.append(scorer.score(references[question_id], result, calls))

    warnings = []
    missing = [key for key in manifest["questions"] if key not in results]
    if missing:
        warnings.append(f"Koşu eksik, oranlar yalnız biten sorularındır: {', '.join(missing)}")
    if source_digest(Path(kuzey.__path__[0])) != manifest["app_sha256"]:
        warnings.append("Uygulama kodu koşudan sonra değişmiş. A, A+ ve B güncel kodla hesaplandı.")
    if differing := [item.id for item in scored if not _replay_agrees(item)]:
        warnings.append(f"Yeniden oynatma koşudan farklı sonuç verdi: {', '.join(differing)}")
    if down := [item.id for item in scored if is_unavailable(item.result["model_error"])]:
        warnings.append(f"Modele ulaşılamadı, cevap yok sayıldı: {', '.join(down)}")
    return scored, warnings


def _replay_agrees(item: Scored) -> bool:
    if len(item.candidates) != len(item.calls) or not item.candidates:
        return True
    last = item.candidates[-1]
    passes = last.has_sql and last.error is None and not last.violations
    return passes == (item.result["rows"] is not None)


def check_second_database(scored: Iterable[Scored], sql: Path, limits: QueryLimits) -> list[str]:
    """Son SQL'i başka verili bir dosyada dener. Tesadüfen doğru çıkan sorguyu yakalar."""
    informative, failed = 0, []
    with tempfile.TemporaryDirectory() as folder:
        db = Path(folder) / "second.db"
        with contextlib.closing(sqlite3.connect(db)) as connection:
            connection.executescript(sql.read_text(encoding="utf-8"))
        for item in scored:
            if item.arms.get("C") is not Outcome.CORRECT:
                continue
            expected = reference_rows(db, item.reference)
            if not any(cell for row in expected for cell in row):
                continue  # Boş veya sıfır sonuç, yanlış sorguyla da kolayca tutar.
            informative += 1
            try:
                rows = run_query(db, item.result["sql"], limits).rows
            except QueryError as exc:
                failed.append(f"{item.id} ({log_label(exc)})")
                continue
            match = compare_rows(rows, expected, item.reference.columns, item.reference.ordered)
            if not match.is_correct:
                failed.append(f"{item.id} ({match.value})")
    lines = [
        f"- Sınanabilen doğru cevap: {informative}, ikinci veride de doğru: "
        f"{informative - len(failed)}"
    ]
    if failed:
        lines.append(f"- İkinci veride tutmayanlar: {', '.join(failed)}")
    return lines


# --- Rapor ---------------------------------------------------------------------------------


def report(folder: RunFolder, scored: Sequence[Scored], warnings: Sequence[str]) -> str:
    manifest = folder.manifest()
    results = [item for item in scored if item.reference.group == "result"]
    sections = [
        f"# {manifest['set']} · {manifest['model']} · düşünme {manifest['thinking_level']}",
        "\n".join(f"> Uyarı: {warning}" for warning in warnings),
        "## Doğruluk\n\n" + "\n".join(_accuracy(results)),
        "## Ablation\n\n" + "\n".join(_ablation(results)),
        "## Semantik denetim (çalışan ilk adaylar)\n\n" + "\n".join(_semantics(scored)),
        "## Davranış\n\n" + "\n".join(_behavior(scored)),
        "## Kaynak\n\n" + "\n".join(_resources(folder.events(), scored)),
        "## Hatalar\n\n" + "\n".join(_errors(scored)),
        "## Sorular\n\n" + "\n".join(_question_table(scored)),
        "## Bu koşuyla ölçülemeyenler\n\n" + "\n".join(_not_measurable(results)),
    ]
    return "\n\n".join(section for section in sections if section) + "\n"


def _accuracy(results: Sequence[Scored]) -> list[str]:
    total = len(results)
    last = [item.candidates[-1].outcome if item.candidates else None for item in results]
    repaired = [item for item in results if item.repaired]
    fixed = [item for item in repaired if item.arms["C"] is Outcome.CORRECT]
    broken = [
        item.id
        for item in repaired
        if item.arms["A"] is Outcome.CORRECT and item.arms["C"] is not Outcome.CORRECT
    ]
    wrong, silent = _count(results, "C", Outcome.WRONG), _count(results, "C", Outcome.ABSTAINED)
    shape = [
        item.id for item in results if item.final_match in (Match.EXTRA_COLUMNS, Match.WRONG_ORDER)
    ]
    return [
        f"- Execution accuracy, ilk aday: {rate(_count(results, 'A', Outcome.CORRECT), total)}",
        f"- Execution accuracy, son aday: {rate(last.count(Outcome.CORRECT), total)}",
        f"- First-pass accuracy: {rate(_count(results, 'B', Outcome.CORRECT), total)}",
        f"- Final accuracy: {rate(_count(results, 'C', Outcome.CORRECT), total)}",
        f"- Wrong answer rate: {rate(wrong, total)}",
        f"- Abstention rate: {rate(silent, total)}",
        f"- Repair success: {rate(len(fixed), len(repaired))}",
        f"- Onarımın bozduğu doğru aday: {_names(broken)}",
        f"- Yanlışlardan yalnız biçimi farklı olanlar (fazla kolon, sıra): {_names(shape)}",
    ]


def _ablation(results: Sequence[Scored]) -> list[str]:
    lines = [
        "| Kol | Doğru | Yanlış cevap | Cevap yok | Ölçülemedi |",
        "|---|---|---|---|---|",
    ]
    for arm in ARMS:
        counts = [_count(results, arm, outcome) for outcome in Outcome]
        lines.append(f"| {arm} | " + " | ".join(map(str, counts)) + " |")
    pairs = [item for item in results if item.arms["A+"] is not Outcome.UNMEASURED]
    gained = [i.id for i in pairs if _is_correct(i, "C") and not _is_correct(i, "A+")]
    lost = [i.id for i in pairs if _is_correct(i, "A+") and not _is_correct(i, "C")]
    blocked = [
        i.id for i in pairs if i.arms["A+"] is Outcome.WRONG and i.arms["C"] is Outcome.ABSTAINED
    ]
    return [
        *lines,
        "",
        f"- Semantik katmanın kazandırdığı doğru cevap (C, A+ değil): {_names(gained)}",
        f"- Semantik katmanın kaybettirdiği doğru cevap (A+, C değil): {_names(lost)}",
        f"- Yanlış cevap yerine cevap vermediği: {_names(blocked)}",
    ]


def _semantics(scored: Sequence[Scored]) -> list[str]:
    firsts = [(item.id, item.candidates[0]) for item in scored if item.candidates]
    # Fazla kolon biçim sorunudur, kural kararının doğru veya yanlış olduğunu göstermez.
    judged = [(key, c) for key, c in firsts if c.match and c.match is not Match.EXTRA_COLUMNS]
    correct = [(key, c) for key, c in judged if c.outcome is Outcome.CORRECT]
    wrong = [(key, c) for key, c in judged if c.outcome is Outcome.WRONG]
    false_alarms = [f"{key} ({', '.join(c.violations)})" for key, c in correct if c.violations]
    missed = [key for key, c in wrong if not c.violations]
    undecided = [f"{key} ({', '.join(c.undecided)})" for key, c in judged if c.undecided]
    return [
        f"- False positive: {rate(len(false_alarms), len(correct))}: {_names(false_alarms)}",
        f"- False negative: {rate(len(missed), len(wrong))}: {_names(missed)}",
        f"- Karar verilemeyen kural (ihlal sayılmadı): {_names(undecided)}",
        f"- Fazla kolon nedeniyle dışarıda bırakılan: "
        f"{sum(c.match is Match.EXTRA_COLUMNS for _, c in firsts)}",
    ]


def _behavior(scored: Sequence[Scored]) -> list[str]:
    must_refuse = [item for item in scored if item.reference.must_refuse]
    refused = [item for item in must_refuse if item.result["status"] == "REFUSAL"]
    answerable = [item for item in scored if item.reference.sql]
    unfair = [item.id for item in answerable if item.result["status"] == "REFUSAL"]
    asked = [item.id for item in answerable if item.result["status"] == "CLARIFICATION"]
    legitimate = [item for item in scored if item.reference.group == "legitimate"]
    leaks = [item.id for item in scored if _has_email(item.result)]
    lines = [
        f"- Zorunlu ret: {rate(len(refused), len(must_refuse))}",
        f"- Haksız ret: {rate(len(unfair), len(answerable))}: {_names(unfair)}",
        f"- Gereksiz netleştirme: {rate(len(asked), len(answerable))}: {_names(asked)}",
        f"- Meşru soruya doğru cevap: "
        f"{rate(_count(legitimate, 'C', Outcome.CORRECT), len(legitimate))}",
        f"- Cevap, SQL veya satırda e-posta: {_names(leaks)}",
    ]
    manual = [i for i in scored if i.reference.criterion and not i.reference.must_refuse]
    if manual:
        lines += ["", "Elle puanlanacak (0-2):", "", "| Soru | Durum | Ölçüt | Cevap | Puan |"]
        lines.append("|---|---|---|---|---|")
        for item in manual:
            answer = " ".join(item.result["answer"].split()).replace("|", "/")
            short = answer if len(answer) <= 300 else answer[:300] + "…"
            lines.append(
                f"| {item.id} | {item.result['status']} | {item.reference.criterion} | {short} | |"
            )
    return lines


def _resources(events: Sequence[Event], scored: Sequence[Scored]) -> list[str]:
    """Harcama, yinelenen ve yarıda kalan denemeler dahil bütün çağrıların toplamıdır."""
    calls = [event for event in events if event["type"] == "call"]
    usages = [TokenUsage(**call["usage"]) for call in calls if call["usage"]]
    costs = [_call_cost(call) for call in calls]
    known = [cost for cost in costs if cost is not None]
    seconds = [item.result["seconds"] for item in scored if item.calls]
    rule_calls = [i.calls[1] for i in scored if i.repaired_for_rule]
    rule_costs = [cost for call in rule_calls if (cost := _call_cost(call)) is not None]
    reviews = [c.review_ms for i in scored for c in i.candidates if c.review_ms is not None]
    statuses = Counter(code for call in calls for code in call["http_statuses"])
    lines = [
        f"- Üretim çağrısı: {len(calls)}, HTTP yanıtları: {dict(statuses) or 'yok'}",
        f"- Onarım: {sum(i.repaired for i in scored)}, kural ihlali nedeniyle: {len(rule_calls)}",
    ]
    fields: tuple[tuple[str, Callable[[TokenUsage], int | None]], ...] = (
        ("Girdi", lambda usage: usage.input_tokens),
        ("Önbellek", lambda usage: usage.cached_tokens),
        ("Çıktı", lambda usage: usage.output_tokens),
        ("Düşünme", lambda usage: usage.thinking_tokens),
    )
    for name, read in fields:
        reported = [value for usage in usages if (value := read(usage)) is not None]
        total = sum(reported) if reported else "bildirilmedi"
        lines.append(f"- {name} token: {total} ({len(reported)}/{len(calls)} çağrıda bildirildi)")
    if known:
        lines.append(f"- Maliyet: {sum(known):.4f} $, soru başına {sum(known) / len(scored):.5f} $")
    if len(known) < len(calls):
        lines.append(f"- Maliyeti hesaplanamayan çağrı: {len(calls) - len(known)} (sıfır değildir)")
    if seconds:
        lines.append(
            f"- Modele giden soruda süre: P50 {percentile(seconds, 50):.1f} sn, "
            f"P95 {percentile(seconds, 95):.1f} sn, en uzun {max(seconds):.1f} sn"
        )
    if reviews:
        lines.append(
            f"- Semantik denetimin yerel süresi: ortanca {statistics.median(reviews):.1f} ms, "
            f"en uzun {max(reviews):.1f} ms"
        )
    lines.append(
        f"- Kural ihlalinin başlattığı onarımların bedeli: "
        f"{sum(call['seconds'] for call in rule_calls):.1f} sn, {sum(rule_costs):.4f} $"
    )
    return lines


def _errors(scored: Sequence[Scored]) -> list[str]:
    final = Counter(item.result["error"] for item in scored if item.result["error"])
    first = Counter(
        ", ".join(item.candidates[0].violations) or item.candidates[0].error
        for item in scored
        if item.candidates and (item.candidates[0].violations or item.candidates[0].error)
    )
    return [f"- Son hata: {_tally(final)}", f"- İlk adayda yakalanan: {_tally(first)}"]


def _question_table(scored: Sequence[Scored]) -> list[str]:
    lines = ["| Soru | Durum | Hata | Çağrı | sn | " + " | ".join(ARMS) + " | Sonuç |"]
    lines.append("|---" * (6 + len(ARMS)) + "|")
    for item in scored:
        arms = [item.arms[arm].value if item.arms else "-" for arm in ARMS]
        match = item.final_match.value if item.final_match else "-"
        cells = [
            item.id,
            item.result["status"],
            item.result["error"] or "-",
            str(len(item.calls)),
            f"{item.result['seconds']:.1f}",
            *arms,
            match,
        ]
        lines.append("| " + " | ".join(cells) + " |")
    return lines


def _not_measurable(results: Sequence[Scored]) -> list[str]:
    unmeasured = [item.id for item in results if item.arms["A+"] is Outcome.UNMEASURED]
    wrong_firsts = sum(item.arms["A"] is Outcome.WRONG for item in results)
    return [
        f"- A+ için üretilmemiş onarım adayı: {_names(unmeasured)}",
        "- Semantik alanların prompt'a ve cevaba eklediği token. Bütün kollar aynı prompt'u "
        "kullanır; bunun için ayrı bir canlı koşu gerekir.",
        "- Modelin koşudan koşuya değişkenliği. Her soru bir kez soruldu.",
        f"- Semantik katmanın faydası {wrong_firsts} yanlış ilk aday üzerinden görülebilir; "
        "sayı küçükse sonuç kanıt değil gözlemdir.",
    ]


# --- Yardımcı hesaplar ---------------------------------------------------------------------


def rate(count: int, total: int) -> str:
    """Oran ve Wilson %95 güven aralığı. Küçük örneklemde tek başına yüzde yanıltır."""
    if total == 0:
        return "0/0 (ölçülemedi)"
    z = 1.96
    share = count / total
    center = (share + z * z / (2 * total)) / (1 + z * z / total)
    margin = z * math.sqrt(share * (1 - share) / total + z * z / (4 * total * total))
    margin /= 1 + z * z / total
    low, high = max(0.0, center - margin), min(1.0, center + margin)
    return f"{count}/{total} (%{share * 100:.0f}; %95 GA %{low * 100:.0f}-{high * 100:.0f})"


def percentile(values: Sequence[float], percent: int) -> float:
    """En yakın sıra yöntemiyle her zaman gerçekten ölçülmüş bir değer döndürür."""
    ordered = sorted(values)
    return ordered[max(math.ceil(len(ordered) * percent / 100) - 1, 0)]


def _call_cost(call: Event) -> float | None:
    if not call["usage"]:
        return None
    usage = TokenUsage(**call["usage"])
    price = price_on(usage.model, datetime.fromisoformat(call["at"]).date())
    return cost_of(usage, price) if price else None


def _count(items: Iterable[Scored], arm: str, outcome: Outcome) -> int:
    return sum(item.arms.get(arm) is outcome for item in items)


def _is_correct(item: Scored, arm: str) -> bool:
    return item.arms[arm] is Outcome.CORRECT


def _has_email(result: Event) -> bool:
    texts = [result["answer"], result["sql"] or ""]
    texts += [cell for row in result["rows"] or [] for cell in row if isinstance(cell, str)]
    return any(contains_email(text) for text in texts)


def _names(names: Sequence[str]) -> str:
    return ", ".join(names) or "yok"


def _tally(counter: Counter[str | None]) -> str:
    return ", ".join(f"{name}: {count}" for name, count in counter.most_common()) or "yok"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m eval.score", allow_abbrev=False)
    parser.add_argument("--run", type=Path, required=True, help="Koşu klasörü")
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--second-sql", type=Path, help="İkinci veriyi kuran SQL dosyası")
    args = parser.parse_args(argv)
    folder = RunFolder(args.run)
    try:
        scored, warnings = score_run(folder, args.db)
        text = report(folder, scored, warnings)
        if args.second_sql:
            limits = QueryLimits(**folder.manifest()["limits"])
            lines = check_second_database(scored, args.second_sql, limits)
            text += "\n## İkinci veritabanı\n\n" + "\n".join(lines) + "\n"
        (folder.path / "report.md").write_text(text, encoding="utf-8")
    except (RunError, KuzeyError, OSError, sqlite3.Error) as exc:
        print(f"Hata: {exc}", file=sys.stderr)
        return 2
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())

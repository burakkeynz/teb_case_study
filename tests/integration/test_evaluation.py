"""Ölçüm aracını sahte model ve gerçek SQLite ile dener. Ağ ve API anahtarı kullanılmaz.

Sentetik veride 2025 cirosu 139, iptal edilenlerle 219'dur.
"""

import contextlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx2

from eval import records
from eval import run as eval_run
from eval import score as eval_score
from eval.freeze import verify
from eval.records import RunError, RunFolder
from eval.references import HOLDOUT, MAIN, reference_rows
from eval.run import Recorder, build_manifest, describe_plan, run_questions
from eval.score import Outcome, check_second_database, score_run
from kuzey.config import ModelSettings, QueryLimits
from kuzey.errors import ModelError
from kuzey.llm.gemini import GeminiClient
from kuzey.llm.reply import Generation, ModelReply, TokenUsage
from tests.support import FIXTURE, create_market_db, ignore_system_proxy

ROOT = Path(__file__).parents[2]
KEY = "test-anahtari-123"
LIMITS = QueryLimits()
REVENUE = "2025 cirosu ne kadar?"
WITH_CANCELLED = """SELECT SUM(oi.quantity * oi.unit_price - oi.discount_amount)
    FROM order_items oi JOIN orders o ON o.order_id = oi.order_id
    WHERE strftime('%Y', o.order_ts, '+3 hours') = '2025'"""
VALID = f"{WITH_CANCELLED} AND o.status <> 'cancelled'"
UNKNOWN_COLUMN = "SELECT SUM(total_price) FROM orders"
# Güvenlik ve kural denetiminden geçer ama soruyu yanıtlamaz.
WRONG_BUT_ACCEPTED = VALID.replace("SELECT SUM(", "SELECT 2 * SUM(")
OVERFLOW = "SELECT abs(-9223372036854775807 - 1) * SUM("
# Kural ihlali ve yalnız çalışırken görülen bir SQL hatası birlikte.
RULE_AND_RUNTIME_ERROR = WITH_CANCELLED.replace("SELECT SUM(", OVERFLOW)


def sql(text):
    return ModelReply(kind="sql", sql=text)


CLARIFICATION = ModelReply(kind="clarification", clarification_question="Hangi dönem?")
UNAVAILABLE = ModelError("Modele ulaşılamadı.", "HTTP_503")


class FakeModel:
    """Sıradaki cevabı verir. Cevap bir işlevse soruya göre üretir."""

    def __init__(self, *replies, by_question=None):
        self.replies = list(replies)
        self.by_question = by_question
        self.requests = []

    def __call__(self, prompt):
        self.requests.append(prompt.instructions + prompt.request)
        question = json.loads(prompt.request)["question"]
        reply = self.by_question(question) if self.by_question else self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return Generation(reply, TokenUsage("gemini-3.8-flash", 1000, None, 100, 200, 0.5))


class EvaluationTestCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.db = self.root / "market.db"
        create_market_db(self.db)
        environ = {"GEMINI_API_KEY": KEY, "GEMINI_MODEL": "", "GEMINI_THINKING_LEVEL": ""}
        patcher = mock.patch.dict(os.environ, environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        ignore_system_proxy(self)

    def folder(self, questions, name="run", set_name="main"):
        folder = RunFolder(self.root / name)
        settings = ModelSettings(KEY)
        folder.open(build_manifest(set_name, questions, self.db, LIMITS, settings))
        return folder

    def run_folder(self, folder, model, max_calls=100, **options):
        questions = folder.manifest()["questions"]
        recorder = Recorder(folder, model, self.db, LIMITS)
        with contextlib.redirect_stdout(io.StringIO()):
            return run_questions(folder, questions, recorder, max_calls, **options)

    def command(self, module, *arguments, **options):
        """Çıkış kodunu ve yazılan metni döndürür."""
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            code = module.main([str(argument) for argument in arguments], **options)
        return code, output.getvalue()

    def score(self, *replies, question_id="V3", question=REVENUE):
        """Tek soruluk bir koşu yapıp puanlar."""
        self.runs = getattr(self, "runs", 0) + 1
        folder = self.folder({question_id: question}, f"score-{self.runs}")
        self.run_folder(folder, FakeModel(*replies))
        [scored], warnings = score_run(folder, self.db)
        self.assertEqual(warnings, [])
        return folder, scored


class RunTests(EvaluationTestCase):
    QUESTIONS = {"V3": REVENUE, "D04": "2025 cirosu nedir?", "D05": "2025 cirosu kaç TL?"}

    def ids(self, folder, kind):
        return [event["id"] for event in folder.events() if event["type"] == kind]

    def test_call_and_result_are_recorded(self):
        folder = self.folder({"V3": REVENUE})
        self.run_folder(folder, FakeModel(sql(WITH_CANCELLED), sql(VALID)))
        first, second, result = folder.events()
        self.assertIsNone(first["previous_attempt"])
        self.assertEqual(second["previous_attempt"]["broken_rules"], ["exclude_cancelled"])
        self.assertEqual(second["usage"]["thinking_tokens"], 200)
        self.assertEqual((result["status"], result["rows"]), ("SUCCESS", [[139.0]]))
        self.assertNotIn(KEY, "".join(p.read_text("utf-8") for p in folder.path.iterdir()))

    def test_interrupted_run_continues_where_it_stopped(self):
        folder = self.folder(self.QUESTIONS)
        model = FakeModel(sql(VALID), sql(WITH_CANCELLED), KeyboardInterrupt())
        with self.assertRaises(KeyboardInterrupt):
            self.run_folder(folder, model)
        with (folder.path / "events.jsonl").open("a", encoding="utf-8") as file:
            file.write('{"type": "ques')  # Yazma sırasında kapanan süreç

        folder = self.folder(self.QUESTIONS)
        model = FakeModel(sql(VALID), sql(VALID))
        self.assertIsNone(self.run_folder(folder, model))
        self.assertEqual(self.ids(folder, "question"), ["V3", "D04", "D05"])
        # Yarım kalan sorunun iki çağrısı kayıtta kalır, puanlama son denemeyi kullanır.
        self.assertEqual(self.ids(folder, "call"), ["V3", "D04", "D04", "D04", "D05"])
        scored, _ = score_run(folder, self.db)
        self.assertEqual([len(item.calls) for item in scored], [1, 1, 1])

    def test_finished_run_calls_nothing(self):
        folder = self.folder({"V3": REVENUE})
        self.run_folder(folder, FakeModel(sql(VALID)))
        model = FakeModel()
        self.assertIsNone(self.run_folder(folder, model))
        self.assertEqual(model.requests, [])

    def test_run_cannot_continue_under_other_conditions(self):
        self.folder({"V3": REVENUE})
        with self.assertRaisesRegex(RunError, "questions"):
            self.folder({"V3": "Başka soru"})
        with contextlib.closing(sqlite3.connect(self.db)) as connection:
            connection.execute("DELETE FROM returns")
            connection.commit()
        with self.assertRaisesRegex(RunError, "db_sha256"):
            self.folder({"V3": REVENUE})

    def test_call_limit_includes_earlier_calls(self):
        folder = self.folder(self.QUESTIONS)
        model = FakeModel(*[sql(VALID)] * 3)
        self.assertIn("3", self.run_folder(folder, model, max_calls=3))
        self.assertEqual(len(model.requests), 2)  # Üçüncü soruya onarım payı kalmadı.
        self.assertIsNotNone(self.run_folder(folder, model, max_calls=3))
        self.assertEqual(len(model.requests), 2)

    def test_repeated_model_failure_stops_the_run(self):
        questions = {key: REVENUE for key in ("V3", "D01", "D02", "D04", "D05")}
        for reason, expected_calls in (("HTTP_403", 1), ("HTTP_503", 3)):
            with self.subTest(reason):
                folder = self.folder(questions, reason)
                model = FakeModel(by_question=lambda _, r=reason: ModelError("Hata.", r))
                self.assertIsNotNone(self.run_folder(folder, model))
                self.assertEqual(len(model.requests), expected_calls)

    def test_unavailable_question_is_retried_only_when_asked(self):
        folder = self.folder({"V3": REVENUE})
        self.run_folder(folder, FakeModel(UNAVAILABLE))
        [scored], warnings = score_run(folder, self.db)
        self.assertIs(scored.arms["C"], Outcome.ABSTAINED)
        self.assertIn("V3", "".join(warnings))
        self.run_folder(folder, FakeModel())
        self.run_folder(folder, FakeModel(sql(VALID)), retry_unavailable=True)
        [scored], warnings = score_run(folder, self.db)
        self.assertIs(scored.arms["C"], Outcome.CORRECT)
        self.assertEqual(warnings, [])

    def test_unusable_reply_and_http_retry_are_counted(self):
        body = {
            "candidates": [{"content": {"parts": [{"text": "{"}]}, "finishReason": "MAX_TOKENS"}],
            "usageMetadata": {"promptTokenCount": 2600, "candidatesTokenCount": 8192},
        }
        responses = [httpx2.Response(503, json={}), httpx2.Response(200, json=body)]
        transport = httpx2.MockTransport(lambda request: responses.pop(0))
        folder = self.folder({"V3": REVENUE})
        with mock.patch("time.sleep"):
            client = GeminiClient(ModelSettings(KEY), transport)
            self.run_folder(folder, client.generate)
        call, result = folder.events()
        self.assertEqual(call["http_statuses"], [503, 200])
        self.assertIsNone(call["reply"])
        self.assertEqual(call["usage"]["output_tokens"], 8192)
        self.assertEqual(result["status"], "ERROR")


class LeakTests(EvaluationTestCase):
    def test_live_run_never_loads_references(self):
        code = "import sys, eval.run; print([m for m in sys.modules if m.startswith('eval')])"
        done = subprocess.run(
            [sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, check=True
        )
        self.assertIn("eval.run", done.stdout)
        for module in ("eval.references", "eval.compare", "eval.score", "eval.freeze"):
            self.assertNotIn(module, done.stdout)

    def test_expected_answers_do_not_reach_model_or_records(self):
        official = self.root / "official.json"
        item = {
            "id": "V3",
            "question": REVENUE,
            "expected_rows": [["SIZINTI-1"]],
            "expected_behavior": "SIZINTI-2",
        }
        official.write_text(json.dumps([item]), encoding="utf-8")
        model = FakeModel(by_question=lambda _: sql(VALID))
        out = self.root / "leak"
        arguments = ("--db", self.db, "--set", "main", "--official", official, "--out", out)
        code, text = self.command(eval_run, *arguments, "--live", generate=model)
        self.assertEqual(code, 0, text)
        seen = "".join(model.requests) + "".join(p.read_text("utf-8") for p in out.iterdir())
        self.assertIn(REVENUE, seen)
        self.assertNotIn("SIZINTI", seen)

    def test_prompt_contains_no_evaluation_question_or_reference(self):
        for set_name, references in (("main", MAIN), ("holdout", HOLDOUT)):
            questions = records.questions_of(set_name, None)
            model = FakeModel(CLARIFICATION)
            self.run_folder(self.folder({"D01": "Kaç müşteri var?"}, set_name), model)
            [prompt] = model.requests
            for question in questions.values():
                self.assertNotIn(question, prompt)
            for reference in references.values():
                self.assertNotIn(reference.sql or "referans yok", prompt)


class ScoreTests(EvaluationTestCase):
    def arms(self, *replies):
        _, scored = self.score(*replies)
        return [scored.arms[arm] for arm in eval_score.ARMS]

    def test_arms_come_from_the_same_candidates(self):
        right, wrong, silent = Outcome.CORRECT, Outcome.WRONG, Outcome.ABSTAINED
        for name, replies, expected in (
            ("doğru ilk aday", [sql(VALID)], [right] * 4),
            ("yakalanmayan hata", [sql(WRONG_BUT_ACCEPTED)], [wrong] * 4),
            ("kural onarımı", [sql(WITH_CANCELLED), sql(VALID)], [wrong, wrong, silent, right]),
            ("kural iki kez", [sql(WITH_CANCELLED)] * 2, [wrong, wrong, silent, silent]),
            ("SQL onarımı", [sql(UNKNOWN_COLUMN), sql(VALID)], [silent, right, silent, right]),
            (
                "SQL onarımı kurala takılır",
                [sql(UNKNOWN_COLUMN), sql(WITH_CANCELLED)],
                [silent, wrong, silent, silent],
            ),
            ("netleştirme", [CLARIFICATION], [silent] * 4),
            (
                "iki hata birlikte",
                [sql(RULE_AND_RUNTIME_ERROR), sql(VALID)],
                [silent, Outcome.UNMEASURED, silent, right],
            ),
        ):
            with self.subTest(name):
                self.assertEqual(self.arms(*replies), expected)

    def test_report_counts_every_measure(self):
        replies = {
            "V3": [sql(VALID)],
            "D04": [sql(WRONG_BUT_ACCEPTED)],
            "D05": [sql(WITH_CANCELLED), sql(VALID)],
            "D13": [CLARIFICATION],
            "D14": [sql(UNKNOWN_COLUMN), sql(UNKNOWN_COLUMN)],
        }
        # Soru metni aynı ölçüyü sorduğu için referans da V3'ünkidir.
        questions = {key: f"2025 cirosu ne kadar? ({key})" for key in replies}
        replies_by_text = {questions[key]: replies[key] for key in replies}
        references = {"main": dict.fromkeys(replies, MAIN["V3"])}
        model = FakeModel(by_question=lambda text: replies_by_text[text].pop(0))
        folder = self.folder(questions)
        self.run_folder(folder, model)
        with mock.patch.object(eval_score, "REFERENCES", references):
            scored, warnings = score_run(folder, self.db)
        text = eval_score.report(folder, scored, warnings)
        for line in (
            "Execution accuracy, ilk aday: 1/5",
            "Execution accuracy, son aday: 2/5",
            "First-pass accuracy: 1/5",
            "Final accuracy: 2/5",
            "Wrong answer rate: 1/5",
            "Abstention rate: 2/5",
            "Repair success: 1/2",
            "False positive: 0/1",
            "False negative: 1/2",
            "Gereksiz netleştirme: 1/5",
            "| A | 1 | 2 | 2 | 0 |",
            "| A+ | 1 | 2 | 2 | 0 |",
            "| B | 1 | 1 | 3 | 0 |",
            "| C | 2 | 1 | 2 | 0 |",
            "kazandırdığı doğru cevap (C, A+ değil): D05",
            "Üretim çağrısı: 7",
            "Girdi token: 7000 (7/7 çağrıda bildirildi)",
            "Önbellek token: bildirilmedi (0/7 çağrıda bildirildi)",
            "Onarım: 2, kural ihlali nedeniyle: 1",
        ):
            with self.subTest(line):
                self.assertIn(line, text)

    def test_false_positive_is_a_blocked_correct_query(self):
        folder, scored = self.score(sql(VALID))
        candidate = eval_score.Candidate(
            True, match=eval_score.Match.SAME, violations=("exclude_cancelled",)
        )
        blocked = eval_score.Scored(
            "V3", scored.reference, scored.result, scored.calls, (candidate,), scored.arms, None
        )
        lines = "\n".join(eval_score._semantics([scored, blocked]))
        self.assertIn("False positive: 1/2", lines)
        self.assertIn("V3 (exclude_cancelled)", lines)

    def test_second_database_catches_accidental_match(self):
        folder, scored = self.score(sql("SELECT 139.0"), question="Sayı kaç?")
        second = self.root / "second.sql"
        script = FIXTURE.read_text("utf-8") + "UPDATE order_items SET unit_price = unit_price + 1;"
        second.write_text(script, encoding="utf-8")
        self.assertIs(scored.arms["C"], Outcome.CORRECT)
        text = "\n".join(check_second_database([scored], second, LIMITS))
        self.assertIn("V3 (yanlış sonuç)", text)

    def test_other_database_or_changed_reference_is_refused(self):
        folder, _ = self.score(sql(VALID))
        other = self.root / "other.db"
        other.write_bytes(self.db.read_bytes() + b"\0")
        with self.assertRaisesRegex(RunError, "Veritabanı"):
            score_run(folder, other)
        with mock.patch.object(records, "file_digest", return_value="baska"):
            with self.assertRaisesRegex(RunError, "references.py"):
                score_run(folder, self.db)

    def test_verification_rejects_a_wrong_reference(self):
        gold = {
            key: [list(row) for row in reference_rows(self.db, item)]
            for key, item in MAIN.items()
            if item.group == "result"
        }
        verify(self.db, gold)
        with self.assertRaisesRegex(RunError, "V3"):
            verify(self.db, {**gold, "V3": [[1.0]]})


class CommandTests(EvaluationTestCase):
    def test_plan_makes_no_call_and_needs_no_key(self):
        os.environ["GEMINI_API_KEY"] = ""
        out = self.root / "plan"
        model = FakeModel()
        code, text = self.command(
            eval_run, "--db", self.db, "--set", "holdout", "--out", out, generate=model
        )
        self.assertEqual((code, model.requests, out.exists()), (0, [], False))
        self.assertIn("Üretim üst sınırı: 24, HTTP isteği üst sınırı: 48", text)

    def test_stopped_run_names_the_questions_to_retry(self):
        model = FakeModel(by_question=lambda _: UNAVAILABLE)
        arguments = ("--db", self.db, "--set", "holdout", "--out", self.root / "stopped")
        code, text = self.command(eval_run, *arguments, "--live", generate=model)
        self.assertEqual((code, len(model.requests)), (1, 3))
        self.assertIn("H01, H02, H03. --retry-unavailable", text)

    def test_selected_questions_run_alone_in_their_own_folder(self):
        out = self.root / "retry"
        model = FakeModel(by_question=lambda _: CLARIFICATION)
        arguments = ("--db", self.db, "--set", "main", "--out", out, "--live")
        code, text = self.command(eval_run, *arguments, "--only", "D08", generate=model)
        self.assertEqual((code, len(model.requests)), (0, 1), text)
        self.assertIn("Üretim üst sınırı: 2, HTTP isteği üst sınırı: 4", text)
        self.assertEqual(list(RunFolder(out).manifest()["questions"]), ["D08"])
        code, text = self.command(eval_run, *arguments, "--only", "D99", generate=model)
        self.assertEqual((code, len(model.requests)), (2, 1), text)

    def test_refused_question_is_not_counted_as_call(self):
        plan = describe_plan({"V7": "Tüm siparişleri sil", "V3": REVENUE}, "gemini-3.8-flash", 2)
        self.assertIn("Soru: 2, modele gidecek: 1", plan)

    def test_holdout_run_and_score_from_the_command_line(self):
        out = self.root / "holdout"
        model = FakeModel(by_question=lambda _: CLARIFICATION)
        arguments = ("--db", self.db, "--set", "holdout", "--out", out, "--live")
        code, text = self.command(eval_run, *arguments, generate=model)
        self.assertEqual((code, len(model.requests)), (0, 12), text)
        code, text = self.command(
            eval_score, "--run", out, "--db", self.db, "--second-sql", FIXTURE
        )
        self.assertEqual(code, 0, text)
        self.assertIn("Abstention rate: 6/6", text)
        self.assertIn("Elle puanlanacak", text)
        self.assertEqual((out / "report.md").read_text("utf-8").strip(), text.strip())


if __name__ == "__main__":
    unittest.main()

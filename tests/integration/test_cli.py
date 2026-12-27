"""CLI'yi baştan sona dener. Sahte işleyici yalnız burada vardır."""

import contextlib
import hashlib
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

import ask
from kuzey.app import build_question_handler
from kuzey.errors import QueryError, QuestionError
from kuzey.guardrails.privacy import protect
from kuzey.llm.reply import Generation, ModelReply, TokenUsage
from kuzey.models import QuestionResult, Status

ROOT = Path(__file__).resolve().parents[2]


class FakeFactory:
    """İstenen veritabanını ve gelen soruları kaydeden sahte işleyici."""

    def __init__(self):
        self.databases = []
        self.questions = []

    def __call__(self, db):
        self.databases.append(db)
        return self.answer

    def answer(self, question):
        self.questions.append(question)
        if question == "hata":
            raise QuestionError("Bu soru yanıtlanamadı.")
        if question == "çökme":
            raise RuntimeError("gizli ayrıntı")
        if question == "teknik hata":
            return QuestionResult(Status.ERROR, "Şu an yanıtlanamıyor.")
        if question == "sızıntı":
            raise QuestionError("Müşteri bulunamadı: ali@example.com")
        if question == "sil":
            return QuestionResult(Status.REFUSAL, "Yalnızca okuma yapabilirim.")
        if question == "belirsiz":
            return QuestionResult(Status.CLARIFICATION, "Hangi yıl?")
        if question == "boş":
            return QuestionResult(Status.SUCCESS, "Kayıt yok.", "SELECT 1 WHERE 0", [])
        return QuestionResult(Status.SUCCESS, "Üç sipariş var.", "SELECT 3", [[3]])


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class CliTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve() / "Şube verisi"
        self.root.mkdir()
        self.db = self.root / "pazar yeri ğ.db"
        fixture = (ROOT / "tests/fixtures/market.sql").read_text(encoding="utf-8")
        with contextlib.closing(sqlite3.connect(self.db)) as connection:
            connection.executescript(fixture)
        self.batch = self.root / "sorular.json"
        self.out = self.root / "sonuçlar.json"
        self.factory = FakeFactory()

    def run_cli(self, *args):
        """Çıkış kodu, stdout ve stderr döndürür."""
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                code = ask.main([str(arg) for arg in args], self.factory)
            except SystemExit as exc:  # argparse kendi hatalarında böyle çıkar.
                code = exc.code
        return code, stdout.getvalue(), stderr.getvalue()

    def run_batch(self, out):
        return self.run_cli("--db", self.db, "--batch", self.batch, "--out", out)

    def write_batch(self, *questions):
        items = [{"id": f"Q{n}", "question": text} for n, text in enumerate(questions, 1)]
        self.batch.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")

    def test_single_question_uses_given_database(self):
        code, stdout, stderr = self.run_cli("--db", self.db, "--question", "Kaç sipariş?")
        self.assertEqual((code, stdout, stderr), (0, "Üç sipariş var.\n", ""))
        self.assertEqual(self.factory.databases, [self.db])
        self.assertEqual(self.factory.questions, ["Kaç sipariş?"])

    def test_another_database_path_is_respected(self):
        other = self.root / "diger.db"
        other.write_bytes(self.db.read_bytes())
        code, _, _ = self.run_cli("--db", other, "--question", "x")
        self.assertEqual(code, 0)
        self.assertEqual(self.factory.databases, [other])

    def test_user_may_supply_files_from_any_folder(self):
        # Sınır uygulama kodunadır, kullanıcının açıkça verdiği yola değil.
        for name in ("private", "eval", "tests"):
            with self.subTest(name):
                folder = self.root / name
                folder.mkdir()
                db, questions, out = (folder / n for n in ("veri.db", "soru.json", "out.json"))
                db.write_bytes(self.db.read_bytes())
                questions.write_text('[{"id": "Q1", "question": "kaç?"}]', encoding="utf-8")
                code, _, stderr = self.run_cli("--db", db, "--batch", questions, "--out", out)
                self.assertEqual((code, stderr), (0, ""))
                self.assertEqual(json.loads(out.read_text(encoding="utf-8"))[0]["rows"], [[3]])

    def test_single_question_failure_sets_exit_code(self):
        code, stdout, stderr = self.run_cli("--db", self.db, "--question", "hata")
        self.assertEqual((code, stdout, stderr), (1, "", "Hata: Bu soru yanıtlanamadı.\n"))

    def test_error_status_is_a_failure_but_refusal_and_clarification_are_not(self):
        for question, expected in (
            ("teknik hata", (1, "", "Hata: Şu an yanıtlanamıyor.\n")),
            ("sil", (0, "Yalnızca okuma yapabilirim.\n", "")),
            ("belirsiz", (0, "Hangi yıl?\n", "")),
        ):
            with self.subTest(question):
                result = self.run_cli("--db", self.db, "--question", question)
                self.assertEqual(result, expected)

    def test_batch_without_any_answer_keeps_its_output_and_fails(self):
        self.write_batch("hata", "teknik hata")
        with self.assertLogs("kuzey.batch", "ERROR"):
            code, stdout, stderr = self.run_batch(self.out)
        self.assertEqual((code, stdout), (1, ""))
        self.assertIn("Hiçbir soru yanıtlanamadı", stderr)
        results = json.loads(self.out.read_text(encoding="utf-8"))
        self.assertEqual(
            [result["answer"] for result in results],
            ["Bu soru yanıtlanamadı.", "Şu an yanıtlanamıyor."],
        )

    def test_address_in_a_handler_error_reaches_no_output(self):
        self.write_batch("sızıntı", "kaç?")
        self.factory.answer = protect(self.factory.answer)
        code, stdout, stderr = self.run_cli("--db", self.db, "--question", "sızıntı")
        self.assertEqual(code, 1)
        with self.assertLogs("kuzey.batch", "ERROR") as logs:
            batch_code, _, batch_stderr = self.run_batch(self.out)
        self.assertEqual(batch_code, 0)
        written = self.out.read_text(encoding="utf-8")
        everything = stdout + stderr + batch_stderr + written + "".join(logs.output)
        self.assertNotIn("ali@example.com", everything)

    def test_unexpected_failure_hides_details(self):
        with self.assertLogs("kuzey.cli", "ERROR") as logs:
            code, stdout, stderr = self.run_cli("--db", self.db, "--question", "çökme")
        self.assertEqual((code, stdout), (1, ""))
        self.assertNotIn("gizli ayrıntı", stderr + "".join(logs.output))

    def test_batch_writes_every_result_in_order(self):
        self.write_batch("kaç?", "hata", "sil", "boş", "belirsiz", "kaç?")
        with self.assertLogs("kuzey.batch", "ERROR"):
            code, stdout, _ = self.run_batch(self.out)
        self.assertEqual((code, stdout), (0, ""))
        results = json.loads(self.out.read_text(encoding="utf-8"))
        self.assertEqual([result["id"] for result in results], ["Q1", "Q2", "Q3", "Q4", "Q5", "Q6"])
        self.assertEqual(
            [result["rows"] for result in results], [[[3]], None, None, [], None, [[3]]]
        )
        for result in results:
            self.assertEqual(list(result), ["id", "question", "sql", "rows", "answer"])
        self.assertEqual(self.factory.databases, [self.db])

    def test_invalid_usage_stops_before_any_question(self):
        self.write_batch("x")
        missing = self.root / "yok.db"
        broken = self.root / "bozuk.json"
        broken.write_text("[{", encoding="utf-8")
        db, batch, out = ("--db", self.db), ("--batch", self.batch), ("--out", self.out)
        cases = {
            "db yok": ["--question", "x"],
            "soru ve batch yok": [*db],
            "ikisi birden": [*db, "--question", "x", *batch, *out],
            "out eksik": [*db, *batch],
            "gereksiz out": [*db, "--question", "x", *out],
            "boş soru": [*db, "--question", "  "],
            "olmayan db": ["--db", missing, "--question", "x"],
            "olmayan batch": [*db, "--batch", self.root / "yok.json", *out],
            "bozuk json": [*db, "--batch", broken, *out],
        }
        for name, args in cases.items():
            with self.subTest(name):
                code, stdout, stderr = self.run_cli(*args)
                self.assertEqual((code, stdout), (2, ""))
                self.assertTrue(stderr.strip())
        self.assertEqual(self.factory.databases, [])
        self.assertFalse(missing.exists())
        self.assertFalse(self.out.exists())

    def test_output_never_overwrites_database_or_questions(self):
        self.write_batch("x")
        link = self.root / "link.json"
        link.symlink_to(self.db)
        before = digest(self.db), digest(self.batch)
        for target in (self.db, self.batch, link):
            with self.subTest(target=target.name):
                code, _, _ = self.run_batch(target)
                self.assertEqual(code, 2)
        self.assertEqual((digest(self.db), digest(self.batch)), before)
        self.assertEqual(self.factory.questions, [])

    def test_disk_failure_is_a_runtime_error_not_a_usage_error(self):
        self.write_batch("x")
        with mock.patch("os.fsync", side_effect=OSError("disk dolu")):
            code, _, stderr = self.run_batch(self.out)
        self.assertEqual(code, 1)
        self.assertIn("yazılamadı", stderr)
        self.assertFalse(self.out.exists())

    def run_command(self, *mode, **environ):
        """Gerçek ask.py'yi başka klasörden ve ASCII terminalden, ağsız çalıştırır."""
        inherited = {name: value for name, value in os.environ.items() if name != "GEMINI_API_KEY"}
        return subprocess.run(
            [sys.executable, str(ROOT / "ask.py"), "--db", str(self.db), *map(str, mode)],
            cwd=self.root,
            env={**inherited, "PYTHONIOENCODING": "ascii", **environ},
            capture_output=True,
            timeout=60,
            check=False,
        )

    def test_real_command_without_a_key_stops_before_any_question(self):
        self.write_batch("x")
        for mode in (
            ["--question", "Kaç sipariş var?"],
            ["--batch", self.batch, "--out", self.out],
        ):
            with self.subTest(mode=mode[0]):
                done = self.run_command(*mode)
                self.assertEqual((done.returncode, done.stdout), (2, b""))
                self.assertIn("GEMINI_API_KEY ortam değişkeni tanımlı", done.stderr.decode())
        self.assertFalse(self.out.exists())

    def test_real_command_reports_an_unreachable_model_as_a_failure(self):
        # Kapalı bir yerel port kullanıldığı için istek makineden çıkmaz.
        closed = "http://127.0.0.1:9"
        proxies = {
            name: closed for name in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")
        }
        done = self.run_command(
            "--question",
            "Kaç sipariş var?",
            GEMINI_API_KEY="test-anahtari-123",
            KUZEY_LOG_LEVEL="INFO",
            NO_PROXY="",
            no_proxy="",
            **proxies,
        )
        stderr = done.stderr.decode()
        self.assertEqual((done.returncode, done.stdout), (1, b""))
        self.assertIn("Dil modeline şu anda ulaşılamıyor", stderr)
        self.assertIn("generation_attempts=1", stderr)
        for private in ("test-anahtari-123", "Kaç sipariş var?", "Traceback"):
            self.assertNotIn(private, stderr)

    def test_real_factory_answers_with_a_fake_transport(self):
        sql = "SELECT COUNT(*) FROM orders"
        reply = Generation(
            ModelReply(kind="sql", metric="order_count", sql=sql),
            TokenUsage("sahte", 1, None, 1, 1, 0.1),
        )
        self.write_batch("Kaç sipariş var?", "Toplam kaç sipariş verildi?")
        stdout = io.StringIO()
        with (
            mock.patch.dict(os.environ, {"GEMINI_API_KEY": "test"}),
            mock.patch("kuzey.app.GeminiClient") as client,
            contextlib.redirect_stdout(stdout),
        ):
            client.return_value.generate.return_value = reply
            single = ask.main(["--db", str(self.db), "--question", "Kaç sipariş var?"])
            batch = ask.main(
                ["--db", str(self.db), "--batch", str(self.batch), "--out", str(self.out)]
            )
        self.assertEqual((single, batch), (0, 0))
        self.assertIn("Sipariş sayısı: 5.", stdout.getvalue())
        records = json.loads(self.out.read_text(encoding="utf-8"))
        self.assertEqual([(item["sql"], item["rows"]) for item in records], [(sql, [[5]])] * 2)

    def test_real_factory_protects_the_output(self):
        # Model adresi soruda görmese de uydurabilir.
        reply = ModelReply(
            kind="clarification", clarification_question="ali@example.com mu kastediliyor?"
        )
        usage = TokenUsage("sahte", 1, None, 1, 1, 0.1)
        with (
            mock.patch.dict(os.environ, {"GEMINI_API_KEY": "test"}),
            mock.patch("kuzey.app.GeminiClient") as client,
        ):
            client.return_value.generate.return_value = Generation(reply, usage)
            handler = build_question_handler(self.db)
            with self.assertRaises(QueryError) as caught:
                handler("Kim?")
        self.assertNotIn("@", str(caught.exception))

    def test_file_that_is_not_the_expected_database_is_a_usage_error(self):
        other = self.root / "metin.db"
        other.write_text("veritabanı değil " * 100, encoding="utf-8")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = ask.main(["--db", str(other), "--question", "x"])
        self.assertEqual(code, 2)
        self.assertIn("Veritabanı açılamadı", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()

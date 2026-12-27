import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from kuzey import batch
from kuzey.errors import (
    UNEXPECTED_FAILURE_MESSAGE,
    ErrorCode,
    InputError,
    OutputError,
    QueryError,
    QuestionError,
)
from kuzey.guardrails.privacy import MASK
from kuzey.models import BatchItem, BatchRecord, QuestionResult, Status


def echo(question):
    return QuestionResult(Status.SUCCESS, f"Cevap: {question}", "SELECT 1", [[1]])


class TemporaryFolderTestCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()


class LoadItemsTests(TemporaryFolderTestCase):
    def load(self, content):
        path = self.root / "sorular.json"
        path.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
        return batch.load_items(path)

    def test_broken_documents_are_rejected(self):
        cases = {
            "bozuk": "[{",
            "liste değil": '{"id": "1", "question": "x"}',
            "utf-8 değil": '["ş"]'.encode("cp1254"),
            "aşırı derin": "[" * 200_000,
        }
        for name, content in cases.items():
            with self.subTest(name), self.assertRaises(InputError):
                self.load(content)

    def test_turkish_text_and_bom_are_accepted(self):
        text = '[{"id": "Q1", "question": "İğdır\'da kaç müşteri?"}]'
        for encoding in ("utf-8", "utf-8-sig"):
            with self.subTest(encoding):
                items = self.load(text.encode(encoding))
                self.assertEqual(items, [BatchItem("Q1", "İğdır'da kaç müşteri?")])

    def test_empty_list_is_valid(self):
        self.assertEqual(self.load("[]"), [])

    def test_bad_item_keeps_its_place_and_usable_fields(self):
        items = self.load(
            '[{"id": "A", "question": "x"}, {"id": "B"}, {"id": "C", "question": " "},'
            ' {"id": true, "question": "y"}, "metin", {"id": 7, "question": "z"}]'
        )
        self.assertEqual(
            [(item.id, item.question, item.problem is None) for item in items],
            [
                ("A", "x", True),
                ("B", None, False),
                ("C", " ", False),
                (None, "y", False),
                (None, None, False),
                (7, "z", True),
            ],
        )


class RunBatchTests(unittest.TestCase):
    def test_order_ids_and_questions_are_preserved(self):
        items = [BatchItem("2", " İlk? "), BatchItem(1, "Son?"), BatchItem("2", "Tekrar?")]
        records, _ = batch.run_batch(items, echo)
        self.assertEqual(
            [(record.id, record.question) for record in records],
            [("2", " İlk? "), (1, "Son?"), ("2", "Tekrar?")],
        )

    def test_one_failure_does_not_stop_the_others(self):
        def handler(question):
            if question == "beklenen":
                raise QuestionError("Dönem anlaşılamadı.")
            if question == "beklenmeyen":
                raise RuntimeError("gizli: ali@example.com")
            return echo(question)

        questions = ["ilk", "beklenen", "beklenmeyen", "son"]
        items = [BatchItem(number, question) for number, question in enumerate(questions)]
        with self.assertLogs("kuzey.batch", "ERROR") as logs:
            records, _ = batch.run_batch(items, handler)

        self.assertEqual(
            [record.answer for record in records],
            ["Cevap: ilk", "Dönem anlaşılamadı.", UNEXPECTED_FAILURE_MESSAGE, "Cevap: son"],
        )
        self.assertEqual(
            [(record.sql, record.rows) for record in records],
            [("SELECT 1", [[1]]), (None, None), (None, None), ("SELECT 1", [[1]])],
        )
        self.assertNotIn("ali@example.com", "".join(logs.output) + repr(records))

    def test_address_in_the_question_is_not_written_back(self):
        items = [BatchItem("Q1", "ali@example.com kim?"), BatchItem(None, "a@b.co", "Hatalı.")]
        records, _ = batch.run_batch(items, echo)
        for record in records:
            self.assertNotIn("@", record.question)

    def test_address_in_an_id_is_masked_and_other_ids_are_kept(self):
        ids = ["ali@example.com", "Q-1", "şube 7", "3@5", 42, 0]
        records, _ = batch.run_batch([BatchItem(item_id, "soru") for item_id in ids], echo)
        self.assertEqual([record.id for record in records], [MASK, *ids[1:]])

    def test_batch_fails_only_when_every_valid_question_has_a_technical_error(self):
        results = {
            "hata": QuestionResult(Status.ERROR, "Olmadı."),
            "ret": QuestionResult(Status.REFUSAL, "Olmaz."),
            "belirsiz": QuestionResult(Status.CLARIFICATION, "Hangi yıl?"),
            "tamam": echo("tamam"),
        }
        invalid = BatchItem("X", None, "Eksik.")
        for questions, extra, expected in (
            (["hata", "hata"], [], True),
            (["hata"], [invalid], True),
            (["hata", "tamam"], [], False),
            (["hata", "ret"], [], False),
            (["hata", "belirsiz"], [], False),
            (["ret", "belirsiz"], [], False),
            ([], [invalid], False),
            ([], [], False),
        ):
            with self.subTest(questions, invalid=len(extra)):
                items = [BatchItem(text, text) for text in questions] + extra
                _, all_failed = batch.run_batch(items, results.__getitem__)
                self.assertIs(all_failed, expected)

    def test_query_failure_is_logged_with_its_code_only(self):
        handler = mock.Mock(side_effect=QueryError(ErrorCode.SCHEMA, "gizli_ad"))
        with self.assertLogs("kuzey.batch", "ERROR") as logs:
            batch.run_batch([BatchItem("Q1", "soru")], handler)
        self.assertIn("SCHEMA", logs.output[0])
        self.assertNotIn("gizli_ad", logs.output[0])

    def test_invalid_item_never_reaches_the_handler(self):
        handler = mock.Mock()
        records, _ = batch.run_batch([BatchItem("A", None, "Eksik.")], handler)
        handler.assert_not_called()
        self.assertEqual(records, [BatchRecord("A", None, None, None, "Eksik.")])


class WriteRecordsTests(TemporaryFolderTestCase):
    def test_contract_fields_and_values(self):
        out = self.root / "sonuç.json"
        batch.write_records(
            out,
            [
                BatchRecord("Q1", "Kaç şube?", "SELECT 1", [["İzmir", 1.5, None]], "Bir."),
                BatchRecord("Q2", "Boş?", "SELECT 2", [], "Yok."),
                BatchRecord("Q3", "Sil", None, None, "Silemem."),
            ],
        )
        text = out.read_text(encoding="utf-8")
        self.assertIn("İzmir", text)  # \u kaçışı değil, okunabilir Türkçe
        self.assertEqual(
            json.loads(text),
            [
                {
                    "id": "Q1",
                    "question": "Kaç şube?",
                    "sql": "SELECT 1",
                    "rows": [["İzmir", 1.5, None]],
                    "answer": "Bir.",
                },
                {"id": "Q2", "question": "Boş?", "sql": "SELECT 2", "rows": [], "answer": "Yok."},
                {"id": "Q3", "question": "Sil", "sql": None, "rows": None, "answer": "Silemem."},
            ],
        )

    def test_lone_surrogate_does_not_lose_the_batch(self):
        out = self.root / "out.json"
        question = json.loads('"bozuk \\ud800"')
        batch.write_records(out, [BatchRecord("Q", question, None, None, "x")])
        self.assertEqual(json.loads(out.read_text(encoding="utf-8"))[0]["question"], question)

    def test_failed_write_keeps_old_file_and_leaves_no_temporary(self):
        out = self.root / "out.json"
        out.write_text("eski", encoding="utf-8")
        for step in ("os.fsync", "os.chmod", "os.replace"):
            with (
                self.subTest(step),
                mock.patch(step, side_effect=OSError("disk dolu")),
                self.assertRaises(OutputError),
            ):
                batch.write_records(out, [])
            self.assertEqual(out.read_text(encoding="utf-8"), "eski")
            self.assertEqual(list(self.root.iterdir()), [out])

    def test_cleanup_never_touches_files_of_others(self):
        out = self.root / "out.json"
        other = self.root / ".kuzey-baska.tmp"
        other.write_text("başka işlem", encoding="utf-8")
        for step in ("kuzey.batch.NamedTemporaryFile", "os.replace"):
            with (
                self.subTest(step),
                mock.patch(step, side_effect=FileExistsError("ad kullanımda")),
                self.assertRaises(OutputError),
            ):
                batch.write_records(out, [])
            self.assertEqual(list(self.root.iterdir()), [other])
        batch.write_records(out, [])
        self.assertEqual(other.read_text(encoding="utf-8"), "başka işlem")

    @unittest.skipIf(os.name == "nt", "POSIX izinleri")
    def test_temporary_file_is_private_while_writing(self):
        modes = []

        def record_mode(descriptor):
            modes.append(stat.S_IMODE(os.fstat(descriptor).st_mode))

        with mock.patch("os.fsync", side_effect=record_mode):
            batch.write_records(self.root / "out.json", [])
        self.assertEqual(modes, [0o600])

    @unittest.skipIf(os.name == "nt", "POSIX izinleri")
    def test_new_file_follows_the_umask(self):
        out = self.root / "out.json"
        self.addCleanup(os.umask, os.umask(0o027))
        batch.write_records(out, [])
        self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o640)
        self.assertEqual(os.umask(0o027), 0o027)  # Ayar değişmeden kaldı.

    @unittest.skipIf(os.name == "nt", "POSIX izinleri")
    def test_existing_permissions_are_kept(self):
        out = self.root / "out.json"
        out.write_text("eski", encoding="utf-8")
        out.chmod(0o600)
        batch.write_records(out, [])
        self.assertEqual(out.stat().st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()

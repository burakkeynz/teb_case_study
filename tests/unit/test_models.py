import unittest
from dataclasses import fields

from kuzey.models import BatchRecord, QuestionResult, Status


class QuestionResultTests(unittest.TestCase):
    def test_empty_result_and_missing_result_are_different(self):
        empty = QuestionResult(Status.SUCCESS, "Kayıt yok.", "SELECT 1", [])
        self.assertEqual(empty.rows, [])
        for status in (Status.REFUSAL, Status.CLARIFICATION, Status.ERROR):
            with self.subTest(status):
                self.assertIsNone(QuestionResult(status, "Açıklama.").rows)

    def test_success_needs_both_sql_and_rows(self):
        for given in ({}, {"sql": "SELECT 1"}, {"rows": []}):
            with self.subTest(given=given), self.assertRaises(ValueError):
                QuestionResult(Status.SUCCESS, "x", **given)

    def test_other_statuses_cannot_carry_query_output(self):
        for status in (Status.REFUSAL, Status.CLARIFICATION, Status.ERROR):
            for given in ({"sql": "SELECT 1"}, {"rows": []}, {"sql": "SELECT 1", "rows": [[1]]}):
                with self.subTest(status, given=given), self.assertRaises(ValueError):
                    QuestionResult(status, "x", **given)

    def test_json_cells_are_accepted(self):
        rows = [["ş", 1, 1.5, None]]
        self.assertIs(QuestionResult(Status.SUCCESS, "x", "SELECT 1", rows).rows, rows)

    def test_cells_that_json_cannot_hold_are_rejected(self):
        for cell in (b"blob", float("inf"), float("nan"), object()):
            with self.subTest(cell=cell), self.assertRaises(ValueError):
                QuestionResult(Status.SUCCESS, "x", "SELECT 1", [[cell]])


class BatchRecordTests(unittest.TestCase):
    def test_json_contract_has_exactly_five_fields(self):
        names = [field.name for field in fields(BatchRecord)]
        self.assertEqual(names, ["id", "question", "sql", "rows", "answer"])


if __name__ == "__main__":
    unittest.main()

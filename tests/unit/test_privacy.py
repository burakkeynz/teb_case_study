import time
import unittest
from unittest import mock

from kuzey.errors import ErrorCode, QueryError, QuestionError
from kuzey.guardrails.privacy import MASK, contains_email, mask_emails, mentions_email, protect
from kuzey.models import QuestionResult, Status


class EmailTests(unittest.TestCase):
    def test_addresses_are_masked_and_the_rest_is_kept(self):
        for text, expected in (
            ("ali@example.com kaç sipariş verdi?", f"{MASK} kaç sipariş verdi?"),
            ("(Ali.Veli+x@alt.example.co.uk)", f"({MASK})"),
            ("çağrı@örnek.com.tr, b@c.de", f"{MASK}, {MASK}"),
        ):
            with self.subTest(text):
                self.assertEqual(mask_emails(text), expected)
                self.assertTrue(contains_email(text))

    def test_ordinary_text_is_not_an_address(self):
        for text in ("Mart ayında kaç sipariş var?", "3 @ 5 TL", "@kuzeymarket", "a@b", "x.y.z"):
            with self.subTest(text):
                self.assertFalse(contains_email(text))

    def test_request_for_addresses_is_recognised(self):
        for text in ("E-posta listesi", "müşteri epostaları", "e-mail adresi", "MAIL adresleri"):
            with self.subTest(text):
                self.assertTrue(mentions_email(text))
        for text in (f"{MASK} kaç sipariş verdi?", "Kaç posta kodu var?", "Toplam ciro?"):
            with self.subTest(text):
                self.assertFalse(mentions_email(text))

    def test_long_text_is_checked_quickly(self):
        for text in ("a" * 200_000, "a@" * 100_000, "a@" + "b." * 100_000):
            start = time.monotonic()
            contains_email(text)
            self.assertLess(time.monotonic() - start, 2)


class ProtectTests(unittest.TestCase):
    def test_question_is_masked_before_it_reaches_the_handler(self):
        seen = []

        def handler(question):
            seen.append(question)
            return QuestionResult(Status.REFUSAL, "Olmaz.")

        protect(handler)("ali@example.com kim?")
        self.assertEqual(seen, [f"{MASK} kim?"])

    def test_address_in_any_output_field_blocks_the_result(self):
        address = "ali@example.com"
        results = {
            "answer": QuestionResult(Status.SUCCESS, address, "SELECT 1", [[1]]),
            "sql": QuestionResult(Status.SUCCESS, "Bir.", f"SELECT '{address}'", [[1]]),
            "rows": QuestionResult(Status.SUCCESS, "Bir.", "SELECT 1", [[1, None], [2, address]]),
            "refusal": QuestionResult(Status.REFUSAL, address),
        }
        for field, result in results.items():
            with self.subTest(field):
                with self.assertRaises(QueryError) as caught:
                    protect(lambda question, result=result: result)("soru")
                self.assertEqual(caught.exception.code, ErrorCode.PRIVACY)
                self.assertNotIn(address, str(caught.exception))

    def test_address_in_an_error_message_is_replaced(self):
        def handler(question):
            raise QuestionError("Müşteri bulunamadı: ali@example.com")

        with self.assertRaises(QueryError) as caught:
            protect(handler)("soru")
        self.assertEqual(caught.exception.code, ErrorCode.PRIVACY)
        self.assertNotIn("ali@example.com", str(caught.exception))

    def test_other_errors_pass_through_unchanged(self):
        for error in (QuestionError("Dönem anlaşılamadı."), QueryError(ErrorCode.TIMEOUT)):
            with self.subTest(str(error)), self.assertRaises(QuestionError) as caught:
                protect(mock.Mock(side_effect=error))("soru")
            self.assertIs(caught.exception, error)

    def test_clean_result_is_returned_unchanged(self):
        result = QuestionResult(Status.SUCCESS, "Bir.", "SELECT 1", [[1, 2.5, None, "Ada"]])
        self.assertIs(protect(lambda question: result)("soru"), result)

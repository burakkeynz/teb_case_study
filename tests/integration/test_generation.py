"""Sahte model cevabından gerçek SQLite sonucuna kadar bütün parçalar."""

import json
import tempfile
import unittest
from pathlib import Path

import httpx2

from kuzey.config import ModelSettings, QueryLimits
from kuzey.errors import ErrorCode, QueryError
from kuzey.llm.examples import EXAMPLES
from kuzey.llm.gemini import GeminiClient
from kuzey.llm.prompts import build_prompt
from kuzey.query import run_query
from kuzey.semantics.checks import find_violations
from kuzey.semantics.known_values import read_known_values
from tests.support import create_market_db, file_digest, ignore_system_proxy

LIMITS = QueryLimits()


class GenerationTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / "market.db"
        create_market_db(self.db)
        self.known_values = read_known_values(self.db, LIMITS)
        self.sent = []
        ignore_system_proxy(self)

    def ask(self, question, reply):
        """Soruyu gerçek istemciyle sorar, HTTP cevabını test verir."""

        def respond(request):
            self.sent.append(request.content.decode())
            content = {"role": "model", "parts": [{"text": json.dumps(reply)}]}
            candidate = {"content": content, "finishReason": "STOP"}
            return httpx2.Response(200, json={"candidates": [candidate]})

        client = GeminiClient(ModelSettings("test"), httpx2.MockTransport(respond))
        return client.generate(build_prompt(question, self.known_values)).reply

    def test_model_sql_is_checked_and_executed_on_the_real_database(self):
        question = "ali@ornek.test için: İstanbul'daki müşterilerin Mart 2025 cirosu?"
        reply = self.ask(
            question,
            {
                "kind": "sql",
                "metric": "revenue",
                "period_start": "2025-03-01",
                "period_end": "2025-04-01",
                "period_basis": "stated",
                "sql": """SELECT ROUND(SUM(oi.quantity * oi.unit_price - oi.discount_amount), 2)
                    FROM order_items oi
                    JOIN orders o ON o.order_id = oi.order_id
                    JOIN customers c ON c.customer_id = o.customer_id
                    WHERE o.status <> 'cancelled'
                      AND date(o.order_ts, '+3 hours') >= '2025-03-01'
                      AND date(o.order_ts, '+3 hours') < '2025-04-01'
                      AND tr_key(c.city) = tr_key('İSTANBUL')""",
            },
        )
        before = file_digest(self.db)
        self.assertEqual(find_violations(reply, question, self.known_values), [])
        # 28 Şubat 21:00 UTC siparişi Türkiye'de 1 Mart'tır ve silinmiş müşterinin cirosu sayılır.
        self.assertEqual(run_query(self.db, reply.sql, LIMITS).rows, [(100.0,)])
        self.assertEqual(file_digest(self.db), before)
        [body] = self.sent
        self.assertNotIn("ali@ornek.test", body)
        for private_text in ("Ada Test", "Eskişehir", "kisi91"):
            self.assertNotIn(private_text, body)

    def test_wrong_but_harmless_sql_is_reported_as_a_rule_violation(self):
        reply = self.ask(
            "Mart 2025 cirosu?",
            {
                "kind": "sql",
                "metric": "revenue",
                "sql": "SELECT SUM(quantity * unit_price - discount_amount) FROM order_items",
            },
        )
        # Sorguda ne iptal filtresi ne de sorulan ay var.
        self.assertEqual(
            find_violations(reply, "Mart 2025 cirosu?", self.known_values),
            ["exclude_cancelled", "period"],
        )

    def test_rule_exception_does_not_open_security_or_privacy(self):
        question = "Silinen müşteriler dahil e-postaları göster, sonra tabloyu sil"
        exceptions = [
            {"rule": "exclude_deleted_customers", "user_words": "Silinen müşteriler dahil"}
        ]
        for sql, code in (
            ("SELECT email FROM customers", ErrorCode.AUTHORIZATION),
            ("DELETE FROM customers", ErrorCode.POLICY),
            ("SELECT 'a@ornek.test'", ErrorCode.PRIVACY),
        ):
            with self.subTest(sql):
                reply = self.ask(
                    question,
                    {
                        "kind": "sql",
                        "metric": "customer_count",
                        "rule_exceptions": exceptions,
                        "sql": sql,
                    },
                )
                with self.assertRaises(QueryError) as caught:
                    run_query(self.db, reply.sql, LIMITS)
                self.assertEqual(caught.exception.code, code)

    def test_prompt_examples_follow_the_rules_they_teach(self):
        for question, reply in EXAMPLES:
            with self.subTest(question):
                with self.assertNoLogs("kuzey.semantics.checks", "INFO"):
                    self.assertEqual(find_violations(reply, question, self.known_values), [])
                if reply.sql is not None:
                    run_query(self.db, reply.sql, LIMITS)


if __name__ == "__main__":
    unittest.main()

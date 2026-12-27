"""Gerçek SDK, sahte bir HTTP taşıyıcısıyla. Ağ bağlantısı kurulmaz."""

import json
import logging
import os
import traceback
import unittest
from unittest import mock

import httpx2

from kuzey.config import ModelSettings, QueryLimits
from kuzey.errors import InputError, ModelError, log_label
from kuzey.llm.gemini import GeminiClient
from kuzey.llm.prompts import Prompt
from tests.support import ignore_system_proxy

KEY = "test-anahtari-123"
PROMPT = Prompt("GIZLI-TALIMAT", "GIZLI-SORU")
REPLY = {"kind": "sql", "metric": "order_count", "sql": "SELECT COUNT(*) FROM orders"}


def success(reply=REPLY, finish_reason="STOP", usage=True):
    body = {
        "candidates": [
            {
                "content": {"role": "model", "parts": [{"text": json.dumps(reply)}]},
                "finishReason": finish_reason,
            }
        ],
        "modelVersion": "gemini-3.8-flash",
    }
    if usage:
        body["usageMetadata"] = {
            "promptTokenCount": 2600,
            "candidatesTokenCount": 120,
            "thoughtsTokenCount": 340,
            "totalTokenCount": 3060,
        }
    return httpx2.Response(200, json=body)


def failure(status):
    # Sunucu mesajı isteğin bir parçasını veya anahtarı tekrarlayabilir.
    message = f"hata: {KEY} GIZLI-SORU"
    return httpx2.Response(status, json={"error": {"code": status, "message": message}})


class GeminiTestCase(unittest.TestCase):
    def setUp(self):
        self.requests = []
        # Tekrarlar arasındaki bekleme testi yavaşlatmasın.
        sleep = mock.patch("time.sleep")
        self.sleep = sleep.start()
        self.addCleanup(sleep.stop)
        ignore_system_proxy(self)

    def client(self, *responses, **settings):
        remaining = list(responses)

        def respond(request):
            self.requests.append(request)
            response = remaining.pop(0) if len(remaining) > 1 else remaining[0]
            if isinstance(response, Exception):
                raise response
            return response

        return GeminiClient(ModelSettings(KEY, **settings), httpx2.MockTransport(respond))

    def error_of(self, *responses):
        with self.assertRaises(ModelError) as caught:
            self.client(*responses).generate(PROMPT)
        return caught.exception


class RequestTests(GeminiTestCase):
    def test_request_asks_for_one_structured_reply(self):
        self.client(success(), model="gemini-3.5-flash-lite", thinking_level="low").generate(PROMPT)
        [request] = self.requests
        self.assertEqual(request.url.host, "generativelanguage.googleapis.com")
        self.assertTrue(request.url.path.endswith("/gemini-3.5-flash-lite:generateContent"))
        self.assertNotIn(KEY, str(request.url))

        body = json.loads(request.content)
        self.assertEqual(body["systemInstruction"]["parts"], [{"text": "GIZLI-TALIMAT"}])
        self.assertEqual(body["contents"][0]["parts"], [{"text": "GIZLI-SORU"}])
        config = body["generationConfig"]
        self.assertEqual(config["responseMimeType"], "application/json")
        self.assertIn("sql", config["responseJsonSchema"]["properties"])
        self.assertEqual(config["thinkingConfig"], {"thinking_level": "LOW"})
        self.assertNotIn("temperature", config)

    def test_thinking_level_is_left_to_the_model_by_default(self):
        self.client(success()).generate(PROMPT)
        config = json.loads(self.requests[0].content)["generationConfig"]
        self.assertNotIn("thinkingConfig", config)

    def test_environment_cannot_redirect_the_client_to_another_service(self):
        environ = {"GOOGLE_GENAI_USE_VERTEXAI": "true", "GOOGLE_API_KEY": "baska-anahtar"}
        with mock.patch.dict(os.environ, environ):
            self.client(success()).generate(PROMPT)
        self.assertEqual(self.requests[0].url.host, "generativelanguage.googleapis.com")
        self.assertEqual(self.requests[0].headers["x-goog-api-key"], KEY)

    def test_missing_socks_package_is_explained(self):
        with (
            mock.patch("kuzey.llm.gemini.genai.Client", side_effect=ImportError("socksio")),
            self.assertRaisesRegex(InputError, r"\[socks\]"),
        ):
            GeminiClient(ModelSettings(KEY))

    def test_tests_do_not_depend_on_the_proxy_of_the_machine(self):
        # SOCKS adresi ek paket ister, HTTP adresi ise sahte taşıyıcının önüne geçerdi.
        for proxy in ("socks5://127.0.0.1:9", "http://127.0.0.1:9"):
            with self.subTest(proxy), mock.patch.dict(os.environ, {"ALL_PROXY": proxy}):
                self.client(success()).generate(PROMPT)
        self.assertEqual(len(self.requests), 2)


class ReplyTests(GeminiTestCase):
    def test_reply_and_reported_usage_are_returned(self):
        generation = self.client(success()).generate(PROMPT)
        self.assertEqual(generation.reply.sql, "SELECT COUNT(*) FROM orders")
        usage = generation.usage
        self.assertEqual(usage.model, "gemini-3.8-flash")
        self.assertEqual(
            (usage.input_tokens, usage.output_tokens, usage.thinking_tokens), (2600, 120, 340)
        )
        self.assertIsNone(usage.cached_tokens)

    def test_unreported_usage_is_not_shown_as_zero(self):
        usage = self.client(success(usage=False)).generate(PROMPT).usage
        self.assertIsNone(usage.input_tokens)

    def test_unusable_replies_are_errors(self):
        for response, reason in (
            (success({"kind": "sql"}), "INVALID_REPLY"),
            (success("SELECT 1"), "INVALID_REPLY"),
            (success(finish_reason="MAX_TOKENS"), "FINISH_MAX_TOKENS"),
            (success(finish_reason="SAFETY"), "FINISH_SAFETY"),
            (httpx2.Response(200, json={"candidates": [{"content": 5}]}), "INVALID_RESPONSE"),
            (httpx2.Response(200, json={"promptFeedback": {"blockReason": "OTHER"}}), "BLOCKED"),
            (httpx2.Response(200, text="<html>"), "INVALID_RESPONSE"),
        ):
            with self.subTest(reason):
                self.requests.clear()
                self.assertEqual(log_label(self.error_of(response)), reason)
                self.assertEqual(len(self.requests), 1)

    def test_tokens_of_an_unusable_reply_are_still_logged(self):
        with self.assertLogs("kuzey.llm.gemini", "INFO") as logs:
            self.error_of(success({"kind": "sql"}))
        self.assertIn("input_tokens=2600", logs.output[0])


class RetryTests(GeminiTestCase):
    def test_temporary_failure_is_retried_once(self):
        generation = self.client(failure(503), success()).generate(PROMPT)
        self.assertEqual(generation.reply.kind, "sql")
        self.assertEqual(len(self.requests), 2)

    def test_attempts_do_not_multiply(self):
        for response, reason in (
            (failure(429), "HTTP_429"),
            (failure(503), "HTTP_503"),
            (httpx2.ReadTimeout("GIZLI-SORU"), "MODEL_TIMEOUT"),
            (httpx2.ConnectError("GIZLI-SORU"), "NETWORK"),
        ):
            with self.subTest(reason):
                self.requests.clear()
                self.assertEqual(self.error_of(response).reason, reason)
                self.assertEqual(len(self.requests), 2)

    def test_unfinished_reply_does_not_start_another_request(self):
        body = json.loads(success(finish_reason="CONTINUATION").content)
        body["candidates"][0]["continuationToken"] = "dG9rZW4="
        error = self.error_of(httpx2.Response(200, json=body), success())
        self.assertEqual(error.reason, "FINISH_CONTINUATION")
        self.assertEqual(len(self.requests), 1)

    def test_rejected_request_is_not_retried(self):
        for status in (400, 401, 403, 404):
            with self.subTest(status):
                self.requests.clear()
                self.assertEqual(self.error_of(failure(status)).reason, f"HTTP_{status}")
                self.assertEqual(len(self.requests), 1)


class SecrecyTests(GeminiTestCase):
    def test_key_prompt_and_server_message_stay_out_of_errors_and_logs(self):
        for response in (
            failure(400),
            failure(503),
            httpx2.ReadTimeout(f"{KEY} GIZLI-SORU"),
            success({"kind": "GIZLI-SORU"}),
            success(),
        ):
            # Kök logger DEBUG düzeyinde olduğu için SDK ve HTTP kütüphanesinin kayıtları da dahil.
            with self.subTest(response), self.assertLogs(level=logging.DEBUG) as logs:
                logging.getLogger().debug("başladı")
                client = self.client(response)
                shown = repr(client) + repr(vars(client))
                try:
                    client.generate(PROMPT)
                except ModelError as exc:
                    shown += "".join(traceback.format_exception(exc)) + repr(exc)
            shown += "\n".join(logs.output)
            for secret in (KEY, "GIZLI-SORU", "GIZLI-TALIMAT"):
                self.assertNotIn(secret, shown)


class TimeLimitTests(GeminiTestCase):
    def test_server_gets_one_minute_and_attempts_stay_at_two(self):
        self.assertEqual(self.error_of(failure(504)).reason, "HTTP_504")
        # SDK süreyi sunucuya bu başlıkla bildirir ve süre dolunca sunucu 504 döner.
        limits = [request.headers["X-Server-Timeout"] for request in self.requests]
        self.assertEqual(limits, ["60", "60"])
        timeouts = self.requests[0].extensions["timeout"]
        self.assertEqual(timeouts["read"], 60)

    def test_database_limit_is_separate(self):
        self.assertEqual(QueryLimits().timeout_seconds, 5.0)


if __name__ == "__main__":
    unittest.main()

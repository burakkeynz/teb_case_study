import unittest

from kuzey.config import QueryLimits, load_limits, load_log_level, load_model_settings
from kuzey.errors import InputError


class LimitTests(unittest.TestCase):
    def test_defaults_are_used_unless_the_environment_overrides_them(self):
        self.assertEqual(load_limits({}), QueryLimits())
        limits = load_limits({"KUZEY_MAX_ROWS": "20", "KUZEY_TIMEOUT_SECONDS": "0.5"})
        self.assertEqual((limits.max_rows, limits.timeout_seconds), (20, 0.5))
        self.assertEqual(limits.max_sql_bytes, QueryLimits().max_sql_bytes)

    def test_a_limit_cannot_be_disabled_or_malformed(self):
        for name, value in (
            ("KUZEY_MAX_ROWS", "0"),
            ("KUZEY_MAX_ROWS", "-1"),
            ("KUZEY_MAX_ROWS", "çok"),
            ("KUZEY_MAX_ROWS", "1.5"),
            ("KUZEY_TIMEOUT_SECONDS", "inf"),
            ("KUZEY_TIMEOUT_SECONDS", "nan"),
        ):
            with self.subTest(name, value=value), self.assertRaises(InputError):
                load_limits({name: value})


class LogLevelTests(unittest.TestCase):
    def test_level_is_optional_and_checked(self):
        self.assertIsNone(load_log_level({}))
        self.assertEqual(load_log_level({"KUZEY_LOG_LEVEL": " info "}), "INFO")
        # Kütüphaneler DEBUG düzeyinde istek içeriği yazabildiği için o düzey yoktur.
        for level in ("DEBUG", "çok"):
            with self.subTest(level), self.assertRaises(InputError):
                load_log_level({"KUZEY_LOG_LEVEL": level})


class ModelSettingsTests(unittest.TestCase):
    KEY = "test-anahtari-123"

    def test_model_can_be_changed_from_the_environment(self):
        settings = load_model_settings({"GEMINI_API_KEY": self.KEY})
        self.assertEqual((settings.model, settings.thinking_level), ("gemini-3.8-flash", None))
        settings = load_model_settings(
            {
                "GEMINI_API_KEY": self.KEY,
                "GEMINI_MODEL": "gemini-3.5-flash-lite",
                "GEMINI_THINKING_LEVEL": "LOW",
            }
        )
        self.assertEqual(
            (settings.model, settings.thinking_level), ("gemini-3.5-flash-lite", "low")
        )

    def test_empty_optional_settings_use_the_defaults(self):
        environ = {"GEMINI_API_KEY": self.KEY, "GEMINI_MODEL": "", "GEMINI_THINKING_LEVEL": " "}
        settings = load_model_settings(environ)
        self.assertEqual((settings.model, settings.thinking_level), ("gemini-3.8-flash", None))

    def test_unusable_settings_are_input_errors(self):
        for environ in (
            {},
            {"GEMINI_API_KEY": "  "},
            {"GEMINI_API_KEY": self.KEY, "GEMINI_THINKING_LEVEL": "çok"},
        ):
            with self.subTest(environ), self.assertRaises(InputError):
                load_model_settings(environ)

    def test_key_is_not_shown_in_repr_or_errors(self):
        self.assertNotIn(self.KEY, repr(load_model_settings({"GEMINI_API_KEY": self.KEY})))
        for environ in (
            {"GEMINI_API_KEY": f"{self.KEY}\nX-Header: 1"},
            {"GEMINI_API_KEY": self.KEY, "GEMINI_THINKING_LEVEL": "çok"},
        ):
            with self.subTest(environ), self.assertRaises(InputError) as caught:
                load_model_settings(environ)
            self.assertNotIn(self.KEY, str(caught.exception))

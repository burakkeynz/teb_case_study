import json
import unittest

from pydantic import ValidationError

from kuzey.llm.reply import ModelReply, reply_schema

# Gemini'nin JSON Schema belgesindeki desteklenen anahtarlar.
SUPPORTED_KEYWORDS = {
    "$defs", "$ref", "additionalProperties", "anyOf", "enum", "format", "items", "properties",
    "required", "type",
}  # fmt: skip


def parse(**fields):
    return ModelReply.model_validate_json(json.dumps(fields))


class ReplyTests(unittest.TestCase):
    def test_each_kind_carries_only_its_own_content(self):
        parse(kind="sql", sql="SELECT 1")
        parse(kind="clarification", clarification_question="Hangi yıl?")
        parse(kind="refusal", refusal_reason="write_request")
        for fields in (
            {"kind": "sql"},
            {"kind": "sql", "sql": "  "},
            {"kind": "sql", "refusal_reason": "write_request"},
            {"kind": "refusal", "refusal_reason": "write_request", "sql": "SELECT 1"},
            {"kind": "clarification", "sql": "SELECT 1", "clarification_question": "Hangi yıl?"},
        ):
            with self.subTest(fields), self.assertRaises(ValidationError):
                parse(**fields)

    def test_free_text_and_unknown_choices_are_rejected(self):
        for fields in (
            {"answer": "Ciro 5 TL"},
            {"assumptions": ["Ciro 5 TL"]},
            {"metric": "profit"},
            {"return_measure": "yaklaşık 100 adet"},
            {"rule_exceptions": [{"rule": "privacy", "user_words": "e-postalar"}]},
            {"rule_exceptions": [{"rule": "distinct_values", "user_words": "hepsi"}]},
        ):
            with self.subTest(fields), self.assertRaises(ValidationError):
                parse(kind="sql", sql="SELECT 1", **fields)

    def test_clarification_length_is_limited(self):
        with self.assertRaises(ValidationError):
            parse(kind="clarification", clarification_question="a" * 301)

    def test_period_must_be_ordered_calendar_days(self):
        parse(kind="sql", sql="SELECT 1", period_start="2025-03-01", period_end="2025-04-01")
        for start, end in (("2025-04-01", "2025-03-01"), ("2025-02-30", None), ("Mart", None)):
            with self.subTest(start=start), self.assertRaises(ValidationError):
                parse(kind="sql", sql="SELECT 1", period_start=start, period_end=end)


class SchemaTests(unittest.TestCase):
    def test_schema_uses_only_supported_keywords_and_requires_every_field(self):
        schema = reply_schema()
        self.assertEqual(schema["required"], list(ModelReply.model_fields))
        definitions = [schema, *schema["$defs"].values()]
        for definition in definitions:
            self.assertEqual(set(definition["required"]), set(definition["properties"]))
        nodes = definitions
        while nodes:
            node = nodes.pop()
            self.assertLessEqual(set(node), SUPPORTED_KEYWORDS)
            nodes += node.get("properties", {}).values()
            nodes += node.get("anyOf", [])
            nodes += [node["items"]] if "items" in node else []

    def test_interpretation_comes_before_the_query(self):
        fields = list(reply_schema()["properties"])
        self.assertLess(fields.index("metric"), fields.index("sql"))
        self.assertLess(fields.index("period_start"), fields.index("sql"))


if __name__ == "__main__":
    unittest.main()

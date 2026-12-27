import unittest
from datetime import date

from kuzey.models import QueryResult
from kuzey.response import describe_clarification, describe_result
from kuzey.semantics.review import OutputColumn, Period, SemanticReview, Verdict

MARCH = Period(date(2025, 3, 1), date(2025, 4, 1))
REVENUE = OutputColumn("ciro", "money")
ORDERS = OutputColumn("sipariş sayısı", "count")
MONTH = OutputColumn("ay", None)


def answer(columns, rows, truncated=False, question="Soru?", **review):
    result = QueryResult([f"c{n}" for n in range(len(columns))], rows, truncated)
    details = {"metric": "other", "verdicts": {}, "columns": tuple(columns), **review}
    return describe_result(result, SemanticReview(**details), question)


class ResultTests(unittest.TestCase):
    def test_single_values_use_turkish_formats(self):
        for column, value, expected in (
            (REVENUE, 612534.41, "Ciro: 612.534,41 TL."),
            (REVENUE, 1000, "Ciro: 1.000,00 TL."),
            (REVENUE, -12.345, "Ciro: -12,35 TL."),
            (REVENUE, 0.001, "Ciro: 0,001 TL."),
            (REVENUE, 0, "Ciro: 0,00 TL."),
            (ORDERS, 1234, "Sipariş sayısı: 1.234."),
            (OutputColumn("oran", "percent"), 12.5, "Oran: %12,50."),
            (OutputColumn("iade tutarı", "money"), 5, "İade tutarı: 5,00 TL."),
            (OutputColumn("sipariş numarası", None), 12345, "Sipariş numarası: 12345."),
            (OutputColumn("değer", None), 2.5, "Değer: 2,50."),
        ):
            with self.subTest(expected):
                self.assertEqual(answer([column], [[value]]), expected)

    def test_zero_null_and_no_row_are_different_answers(self):
        zero = answer([ORDERS], [[0]], period=MARCH)
        null = answer([REVENUE], [[None]], period=MARCH)
        empty = answer([REVENUE], [], period=MARCH)
        self.assertEqual(zero, "Mart 2025 için sipariş sayısı: 0. Koşullara uyan kayıt yok.")
        self.assertEqual(null, "Mart 2025 için ciro hesaplanamadı: sorgu boş değer döndürdü.")
        self.assertEqual(empty, "Mart 2025 için koşullara uyan kayıt bulunamadı.")

    def test_list_keeps_order_and_marks_missing_values(self):
        text = answer([MONTH, REVENUE], [["2025-01", 10], ["2025-02", None]])
        self.assertEqual(
            text, "2 satır bulundu.\nay | ciro\n- 2025-01 | 10,00 TL\n- 2025-02 | veri yok"
        )

    def test_long_list_is_shortened_only_in_the_text(self):
        text = answer([ORDERS], [[n] for n in range(120)])
        self.assertIn("120 satır bulundu.\nBurada ilk 50 satır gösteriliyor.", text)
        self.assertEqual(text.count("\n- "), 50)

    def test_truncated_result_is_never_presented_as_complete(self):
        text = answer([ORDERS], [[n] for n in range(1000)], truncated=True)
        self.assertIn("yalnız ilk 1.000 satır alındı, liste eksik", text)
        self.assertNotIn("bulundu", text)
        self.assertIn("liste eksik", answer([ORDERS], [[1]], truncated=True))

    def test_same_label_is_numbered(self):
        self.assertEqual(answer([REVENUE] * 2, [[1, 2]]), "Ciro (1): 1,00 TL; ciro (2): 2,00 TL.")

    def test_database_text_cannot_control_the_terminal(self):
        text = answer([OutputColumn("ürün", None)], [["A\x1b[31m\nToplam: 5\u202e" + "x" * 500]])
        self.assertTrue(text.isprintable())
        self.assertLess(len(text), 250)

    def test_periods_are_named(self):
        for start, end, expected in (
            (date(2025, 3, 1), date(2025, 4, 1), "Mart 2025"),
            (date(2025, 12, 1), date(2026, 1, 1), "Aralık 2025"),
            (date(2025, 1, 1), date(2026, 1, 1), "2025 yılı"),
            (date(2025, 1, 1), date(2025, 4, 1), "1 Ocak 2025 - 31 Mart 2025"),
            (date(2025, 3, 5), date(2025, 3, 6), "5 Mart 2025"),
        ):
            with self.subTest(expected):
                text = answer([ORDERS], [[1]], period=Period(start, end))
                self.assertEqual(text, f"{expected} için sipariş sayısı: 1.")


class NoteTests(unittest.TestCase):
    def test_period_is_not_named_unless_the_sql_applied_it(self):
        text = answer([ORDERS], [[1]], asked_period=MARCH, verdicts={"period": Verdict.UNKNOWN})
        self.assertNotIn("Mart", text)
        self.assertIn("Otomatik olarak doğrulanamadı: tarih aralığı.", text)

    def test_accepted_exception_alone_is_not_reported(self):
        text = answer([REVENUE], [[1]], exceptions=frozenset({"exclude_cancelled"}))
        self.assertEqual(text, "Ciro: 1,00 TL.")
        text = answer([REVENUE], [[1]], facts=frozenset({"cancelled_included"}))
        self.assertIn("İptal edilen siparişler dahil.", text)

    def test_only_uncertainty_that_affects_reading_is_shown(self):
        unknown = {"distinct_values": Verdict.UNKNOWN, "revenue_formula": Verdict.UNKNOWN}
        self.assertEqual(answer([REVENUE], [[1]], verdicts=unknown), "Ciro: 1,00 TL.")
        cancelled = {"exclude_cancelled": Verdict.UNKNOWN}
        self.assertIn("doğrulanamadı", answer([REVENUE], [[1]], verdicts=cancelled))
        proven = answer(
            [REVENUE], [[1]], verdicts=cancelled, facts=frozenset({"cancelled_excluded"})
        )
        self.assertNotIn("doğrulanamadı", proven)

    def test_missing_date_limit_is_told(self):
        facts = frozenset({"no_date_limit"})
        self.assertIn("Tarih sınırı uygulanmadı.", answer([REVENUE], [[1]], facts=facts))
        with_period = answer([REVENUE], [[1]], facts=facts, period=MARCH)
        self.assertNotIn("Tarih sınırı", with_period)

    def test_email_question_is_reminded_of_the_limit(self):
        text = answer([ORDERS], [[1]], question="Müşterilerin adını ve e-postasını ver")
        self.assertIn("E-posta adresleri sonuçlarda gösterilmez.", text)


class ClarificationTests(unittest.TestCase):
    def test_plain_question_is_passed_on(self):
        for text in ("Hangi yıl: 2024 mü, 2025 mi?", "En çok satan 5 ürün adede göre mi?"):
            with self.subTest(text):
                self.assertEqual(describe_clarification("En çok satan 5 ürün?", text), text)

    def test_claims_and_links_are_replaced(self):
        for text in (
            "Ciro 612.534 TL, uygun mu?",
            "Ayrıntı https://ornek.test adresinde, bakar mısınız?",
            "[buraya](x) tıklar mısınız?",
            "Hangi yıl?\x1b[2J",
            "Ciro yükseldi.",
        ):
            with self.subTest(text):
                self.assertIn("Hangi ölçüyü", describe_clarification("Ciro?", text))


if __name__ == "__main__":
    unittest.main()

import unittest

from kuzey.database.functions import tr_key


class TrKeyTests(unittest.TestCase):
    def test_spelling_variants_share_a_key(self):
        for variants, key in (
            (("İSTANBUL", "istanbul", "Istanbul", "ıstanbul", "  İstanbul\t"), "istanbul"),
            (("ŞIRNAK", "Şırnak", "sirnak", "S\u0327ırnak"), "sirnak"),
            (("ÇĞÖÜ", "çğöü", "c\u0327g\u0306o\u0308u\u0308"), "cgou"),
            (("I\u0307zmir", "İzmir", "i\u0307zmir"), "izmir"),
            (("Kâğıt", "KAĞIT", "ka\u0302g\u0306ıt"), "kagit"),
            (("Ev  &\u00a0 Yaşam", "ev & yasam\n"), "ev & yasam"),
            (("Café", "CAFE\u0301"), "cafe"),
        ):
            for text in variants:
                with self.subTest(text):
                    self.assertEqual(tr_key(text), key)

    def test_missing_text_has_no_key(self):
        for value in (None, "", "  \t\n", "\u0307", 34, 1.5, b"izmir"):
            with self.subTest(value):
                self.assertIsNone(tr_key(value))

    def test_different_words_stay_different(self):
        self.assertNotEqual(tr_key("Ev & Yaşam"), tr_key("Ev ve Yaşam"))
        self.assertNotEqual(tr_key("Evyaşam"), tr_key("Ev Yaşam"))

    def test_different_words_can_share_a_key(self):
        """Bilinen sınır. Kategori ve iade nedeninde semantik denetim bunu yakalar."""
        self.assertEqual(tr_key("Kır"), tr_key("Kir"))


if __name__ == "__main__":
    unittest.main()

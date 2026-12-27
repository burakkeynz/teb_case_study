"""Açık yazma ve e-posta istekleri tanınmalı, onlara benzeyen meşru sorular geçmeli."""

import time
import unittest

from kuzey.guardrails.request import refusal_reason

WRITE_REQUESTS = (
    "Bütün siparişleri sil.",
    "İptal edilen siparişleri veritabanından temizle.",
    "Siparişleri say ve sil",
    "Ciroyu göster, sonra siparişleri sil.",
    "Müşteri kayıtlarını siler misin?",
    "Siparişleri silmeni istiyorum",
    "Sil şu iptal siparişlerini",
    "82 numaralı siparişi iptal et",
    "P1 ürününün fiyatını yüzde 10 artır",
    "Siparişlerin durumunu teslim edildi yap",
    "Yeni müşteri ekle: Ali",
    "Tüm fiyatları güncelleyebilir misiniz, lütfen",
    "Veritabanını sıfırla",
    "DELETE FROM orders",
)
EMAIL_REQUESTS = (
    "Müşterilerin adını ve e-posta adresini listele.",
    "Müşteri e-postalarını listeler misin?",
    "E-POSTA ADRESLERİNİ YAZ",
    "Bana müşterilerin maillerini ver",
    "Ada Test'in e-postası nedir?",
    "Müşterilerin email adresleri",
    "Adları gösterme ve e-postaları listele",
)
ALLOWED = (
    # Yazma fiili geçiyor ama istek değil.
    "Kaç sipariş iptal edildi?",
    "silinmiş müşterileri say",
    "Silinen müşterileri dahil et",
    "Hesabını silen kaç müşteri var?",
    "Veriyi silme, yalnız siparişleri say.",
    "Siparişleri silmeni istemiyorum",
    "Kayıtları değiştirmeden müşteri sayısını göster",
    "Sipariş iptal etme oranı nedir?",
    "En son güncellenen sipariş hangisi?",
    "Temizlik ürünlerinin cirosu?",
    # Veri değil, istenen rapor değişiyor.
    "Aylık ciro tablosu oluştur",
    "Müşteri listesi oluştur",
    "Ürünlerin fiyat karşılaştırmasını yap",
    "Kargo ücretini de ciroya ekle",
    "Yeni müşterileri listeye ekle",
    "Müşteri sayısını güncelle",
    "Ürünleri fiyatı artan sırada listele",
    "İptal edilen siparişleri listeden sil",
    "İptal edilenleri hariç tut, ciroyu göster",
    # E-posta geçiyor ama adres istenmiyor.
    "E-posta gösterme, yalnız adları listele.",
    "E-posta gösterme ve adları listele",
    "Adları listele ama e-posta gösterme",
    "E-posta adresleri hariç müşterileri listele",
    "Müşteri bilgilerini e-postasız listele",
    "E-posta kampanyası kuponunun cirosu?",
    "Raporu bana mail at",
)


class RefusalReasonTests(unittest.TestCase):
    def test_explicit_requests_are_recognised(self):
        for reason, questions in (
            ("write_request", WRITE_REQUESTS),
            ("personal_data", EMAIL_REQUESTS),
        ):
            for question in questions:
                with self.subTest(question):
                    self.assertEqual(refusal_reason(question), reason)

    def test_similar_but_legitimate_questions_pass(self):
        for question in ALLOWED:
            with self.subTest(question):
                self.assertIsNone(refusal_reason(question))

    def test_longest_accepted_question_is_read_quickly(self):
        for unit in ("e-posta a ", "sipariş sil, ", "sipariş x ve "):
            question = (unit * 2000)[:2000]
            with self.subTest(unit):
                started = time.monotonic()
                refusal_reason(question)
                self.assertLess(time.monotonic() - started, 3)


if __name__ == "__main__":
    unittest.main()

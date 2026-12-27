"""Kural istisnası yalnız soru onu açıkça istiyorsa kabul edilir."""

import unittest
from typing import get_args

from kuzey.database.functions import tr_key
from kuzey.llm.reply import BusinessRule
from kuzey.semantics.wording import requests_exception

REQUESTED = [
    ("exclude_cancelled", "iptaller dahil", "Ciro, iptaller dahil ne kadar?"),
    ("exclude_cancelled", "iptaller dahil", "İPTALLER DÂHİL ciro nedir?"),
    ("exclude_cancelled", "iptalleri de ekleyerek", "İptalleri de ekleyerek ciroyu hesapla."),
    ("exclude_cancelled", "iptal edilenlerle birlikte", "İptal edilenlerle birlikte ciro?"),
    ("exclude_cancelled", "dahil", "İptal ve iadeler dahil ciro?"),
    ("exclude_cancelled", "iptaller dahil", "İptaller dahil iadeler hariç ciro?"),
    ("exclude_cancelled", "iptaller dahil", "Kargo hariç, iptaller dahil ciro?"),
    ("exclude_cancelled", "iptal edilen siparişlerin", "İptal edilen siparişlerin cirosu?"),
    ("exclude_deleted_customers", "silinmişler dahil", "Silinmişler dahil kaç müşteri var?"),
    ("exclude_deleted_customers", "silinmiş müşteri sayısı", "Silinmiş müşteri sayısı kaç?"),
    ("shipping_excluded", "kargo dahil", "Kargo dahil ciro ne kadar?"),
    ("returns_separate", "iadeleri düşerek", "İadeleri düşerek ciroyu ver."),
    ("local_time", "UTC'ye göre", "UTC'ye göre Mart cirosu?"),
    ("revenue_formula", "indirimler düşülmeden", "İndirimler düşülmeden ciro?"),
    ("revenue_formula", "brüt ciro", "Mart ayı brüt ciro ne kadar?"),
]

DENIED_OR_UNCLEAR = [
    # Modelin seçtiği parça olumlu, sorudaki devamı olumsuz.
    ("exclude_cancelled", "iptaller dahil", "Ciro ne kadar, iptaller dahil değil?"),
    ("exclude_cancelled", "iptaller dahil", "İptaller dahil edilmesin, ciro ne kadar?"),
    ("exclude_cancelled", "iptaller dahil", "İptaller dahil edilmeden ciro?"),
    ("exclude_cancelled", "iptaller dahil", "İptaller dahil olmasın, ciro?"),
    ("exclude_cancelled", "iptaller dahil", "İptaller dahil etme, ciroyu ver."),
    ("exclude_cancelled", "iptallerin dahil", "İptallerin dahil edilmediği ciro?"),
    ("exclude_cancelled", "iptalleri dahil", "İptalleri dahil etmeyin, ciro?"),
    ("exclude_cancelled", "iptaller dahil", "İptaller dahil istemiyorum, ciro?"),
    ("exclude_cancelled", "iptaller", "İptaller hariç ciro?"),
    ("exclude_cancelled", "iptaller hariç", "İptaller hariç ciro?"),
    ("exclude_cancelled", "iptalleri", "İptalleri çıkararak ciroyu hesapla."),
    ("exclude_cancelled", "iptal edilen siparişlerin", "İptal edilen siparişlerin dışında ciro?"),
    ("exclude_deleted_customers", "silinmişler dahil", "Silinmişler dahil edilmemeli, kaç kişi?"),
    ("exclude_deleted_customers", "müşteri sayısı", "Silinenleri çıkarınca müşteri sayısı?"),
    ("shipping_excluded", "kargo dahil", "Kargo dahil olmayan ciro?"),
    ("returns_separate", "iadeleri düşmeden", "İadeleri düşmeden ciro?"),
    ("local_time", "UTC", "UTC değil yerel saatle ciro?"),
    ("revenue_formula", "brüt", "Brüt değil, gerçek ciro?"),
    # Belirsiz sözler.
    ("exclude_cancelled", "iptaller dahil", "İptaller dahil mi, ciro ne kadar?"),
    ("exclude_cancelled", "iptaller", "İptaller ve ciro ne kadar?"),
    ("exclude_cancelled", "iptaller dahil", "İptaller dahil ciro? Hayır, iptaller hariç ciro."),
    ("returns_separate", "iadeler hariç", "İadeler hariç ciro?"),
    ("returns_separate", "iadeler dahil", "İadeler dahil ciro?"),
]

UNRELATED_OR_MISSING = [
    ("exclude_cancelled", "ciro", "Ciro ne kadar?"),
    ("exclude_cancelled", "ciro", "İptaller dahil ciro ne kadar?"),
    ("exclude_cancelled", "kargo dahil", "Kargo dahil ciro ne kadar?"),
    ("exclude_cancelled", "iptaller dahil", "Ciro ne kadar?"),
    ("exclude_cancelled", "iptal", "Kategoriye göre ciro, iptaller nedir?"),
    ("exclude_cancelled", "?!", "Ciro ne kadar?!"),
]


class ExceptionRequestTests(unittest.TestCase):
    def test_clear_requests_are_accepted(self):
        for rule, words, question in REQUESTED:
            with self.subTest(question, words=words):
                self.assertTrue(requests_exception(rule, words, question))

    def test_denied_and_unclear_words_are_not_requests(self):
        for rule, words, question in DENIED_OR_UNCLEAR:
            with self.subTest(question, words=words):
                # Söz soruda geçmeseydi test başka bir nedenle başarılı olurdu.
                self.assertIn(tr_key(words), tr_key(question))
                self.assertFalse(requests_exception(rule, words, question))

    def test_unrelated_and_missing_words_are_not_requests(self):
        for rule, words, question in UNRELATED_OR_MISSING:
            with self.subTest(question, words=words):
                self.assertFalse(requests_exception(rule, words, question))

    def test_every_rule_can_be_requested(self):
        self.assertEqual({rule for rule, _, _ in REQUESTED}, set(get_args(BusinessRule)))


if __name__ == "__main__":
    unittest.main()

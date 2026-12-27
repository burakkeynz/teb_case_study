"""Açıkça veri değiştirmek veya e-posta görmek isteyen soruyu modele gitmeden tanır.

Model böyle bir isteğe zararsız ama başka bir soruyu yanıtlayan bir sorgu yazabilir. Bu
denetim güvenlik sınırı değildir çünkü yazma ve e-posta erişimi veritabanında da engellidir.
Emin olunamayan söz engellenmez.
"""

import re
from typing import Literal

from kuzey.database.functions import tr_key

RefusalReason = Literal["write_request", "personal_data"]

# Bütün desenler tr_key'den geçmiş, yani küçük harfli ve aksansız metinle eşleşir.
_SENTENCE_END = re.compile(r"[.?!;\n]")
_CLAUSE_END = re.compile(r"[,:()]|\b(?:ve|ama|fakat|ancak|sonra)\b")
_COURTESY = re.compile(r"(?: (?:lutfen|hemen|simdi|artik))+$")


def _requests(stem: str, plural: str, able: str, passive: str) -> str:
    """Emir, rica ve istek kipleri. "Silme" ve "silinen" gibi biçimler bunların dışındadır."""
    want = r"ist(?:iyorum|iyoruz|erim|eriz)"
    return (
        rf"{stem}|{stem}{plural}|{stem}(?:sene|elim|alim)|{able} mis[iu]n\w*"
        rf"|{stem}m[ae](?:ni|nizi|k) {want}|{passive}"
    )


_DELETE = _requests("sil", "in(?:iz)?", "sil(?:er|ebilir)", "silinsin")
_CLEAN = _requests("temizle", "yin(?:iz)?", "temizle(?:r|yebilir)", "temizlensin")
_UPDATE = _requests("guncelle", "yin(?:iz)?", "guncelle(?:r|yebilir)", "guncellensin")
_RESET = r"(?:bosalt|sifirla|siliver)(?:in(?:iz)?|yin(?:iz)?)?"
_MARK = r"(?:olarak (?:isaretle|degistir)|(?:pasif|aktif) yap)(?:in(?:iz)?|yin(?:iz)?)?"
_CANCEL = r"iptal (?:et|edin(?:iz)?|edelim|edilsin|ed(?:er|ebilir) mis[iu]n\w*)"
_ADD = r"(?:ekle|olustur|kaydet|ac)(?:yin(?:iz)?|un(?:uz)?|in(?:iz)?|r mis[iu]n\w*)?"
_CHANGE = r"(?:degistir|artir|dusur|yukselt|indir|yap)(?:in(?:iz)?|un(?:uz)?|[iu]r mis[iu]n\w*)?"

_RECORDS = (
    r"(?:veri|kayit|kayd|tablo|musteri|hesa[bp]|siparis|urun|kategori|iade|kupon|fiyat|stok)\w*"
)
# "Müşteri sayısını güncelle" gibi istekler kaydı değil istenen raporu değiştirir.
_REPORT = r"(?:sayi|ciro|toplam|liste|rapor|sonuc|grafik|bosluk)\w*"
_WRITES = [
    re.compile(pattern)
    for pattern in (
        rf"\b{_RECORDS}(?: .*)?(?<!\w)(?:{_DELETE}|{_CLEAN}|{_UPDATE}|{_RESET}|{_MARK})$",
        rf"^(?:{_DELETE}|{_CLEAN}|{_UPDATE}) (?:\w+ ){{0,3}}{_RECORDS}",
        rf"\bsiparis\w*(?: .*)? {_CANCEL}$",
        rf"\byeni (?:bir )?(?:musteri|urun|siparis|kategori|kupon|kayit)\w*(?: .*)? {_ADD}$",
        rf"\b(?:fiyat|stok|durum|adres)\w*(?: .*)? (?:{_CHANGE}|{_UPDATE})$",
        r"\b(?:delete from|drop table|truncate table|insert into|alter table|update \w+ set)\b",
    )
]
_ONLY_THE_REPORT = re.compile(
    rf"\b{_REPORT} \w+(?: mis[iu]n\w*)?$|\bsirala|\bsirada\b"
    r"|\b(?:tablo|dagilim|karsilastirma|analiz|ozet|hesap)\w* (?:yap|olustur)\w*"
)
_REPORT_TARGET = re.compile(
    r"\b(?:liste|rapor|sonuc|cevap|cevab|tablo|toplam|ciro|hesab)\w*y?[ae]\b"
)

_EMAIL = r"(?:e ?posta|e ?mail|mail)(?!s[iu]z)(?:l[ae]r|s[iu]|[iu]|in|nin)?\w*"
_SHOWS_EMAIL = re.compile(
    rf"\b{_EMAIL}(?: \w+)*? (?:listele|goster|ver|paylas|yaz|getir|cikar|dok|soyle|bul"
    r"|ekle|nedir|neler|ne|lazim|istiyor)(?:yin(?:iz)?|in(?:iz)?|sene|um|uz|elim|ir|er|r|ebilir|yebilir|dir)?"
    r"(?: mis[iu]n\w*)?$"
    rf"|\b{_EMAIL}(?: (?:adres|liste)\w*)?$"
)
# Burada adres değil bir kanal veya kampanya soruluyor ya da gösterilmemesi isteniyor.
_NOT_AN_ADDRESS = re.compile(
    rf"\b{_EMAIL} (?:kampanya|bulten|kanal|pazarlama|bildirim|ile|olarak|uzerinden|yoluyla)"
    rf"|\b{_EMAIL}(?: \w+)*? (?:\w+m[ae](?:d[ae]n|yin(?:iz)?|sin)?|haric|disinda|olmadan|degil|yok"
    r"|istemiyor\w*|gizle\w*|maskele\w*)\b"
)


def refusal_reason(question: str) -> RefusalReason | None:
    """Açık bir yazma veya e-posta isteğinin ret nedenini verir. İstek açık değilse None döner."""
    for sentence in _SENTENCE_END.split(tr_key(question) or ""):
        if _asks_to_write(sentence):
            return "write_request"
        if any(_asks_for_email(part) for part in re.split(r"[,:()]|\bama\b", sentence)):
            return "personal_data"
    return None


def _asks_to_write(sentence: str) -> bool:
    """Türkçede yüklem sonda olduğu için isteğin cümleciği bitirip bitirmediğine bakılır.

    "Siparişleri say ve sil" isteğinde nesne önceki cümleciktedir, bu yüzden metin başından
    o cümleciğin sonuna kadar okunur.
    """
    ends = [match.start() for match in _CLAUSE_END.finditer(sentence)] + [len(sentence)]
    start = 0
    for end in ends:
        clause = _words(sentence[start:end])
        text = _words(sentence[:end])
        start = end
        if _ONLY_THE_REPORT.search(clause) or _REPORT_TARGET.search(clause):
            continue
        if any(pattern.search(text) for pattern in _WRITES):
            return True
    return False


def _asks_for_email(clause: str) -> bool:
    text = _words(clause)
    return _SHOWS_EMAIL.search(text) is not None and _NOT_AN_ADDRESS.search(text) is None


def _words(text: str) -> str:
    return _COURTESY.sub("", " ".join(re.findall(r"\w+", text)))

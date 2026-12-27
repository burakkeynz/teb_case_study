"""Türkçe sorularda grupları ve açıkça istenen kural istisnalarını tanır."""

import re
from collections.abc import Iterator
from dataclasses import dataclass

from kuzey.database.functions import tr_key
from kuzey.llm.reply import BusinessRule

# Virgül ve karşıtlık bağlacı, bir isteğin etkisini sonraki söze taşımaz.
_CLAUSE_END = re.compile(r"[,;:.?!()\n]|\b(?:ama|fakat|ancak)\b")
_WORD = re.compile(r"\w+")

# Bütün desenler tr_key'den geçmiş, yani küçük harfli ve aksansız kelimelerle eşleşir.
# "İptaller dahil mi?" bir istek olmadığı için soru eki de karşıt sayılır.
_DENIAL = r"degil\w*|yok|hayir|asla|sakin|mi|mu"
_NEGATIVE_VERB = (
    r"\w+m[ae](?:d[ae]n|di\w*|mis\w*|z|m[ae]li|sin(?:l[ae]r)?|yin(?:iz)?|y[ae]\w+)"
    r"|\w+m[iu]yor\w*|(?:al|ekle|et|kat|say|tut)m[ae]"
)
_INCLUDE = (
    r"dahil\w*|ekle\w*|birlikte|beraber|alarak|alinsin|sayarak|sayilsin"
    r"|kat(?:arak|ip|in|iniz|alim|ilarak|ilsin|ilmis)"
)
_LEAVE_OUT = r"haric\w*|disinda\w*|disla\w*|cikar\w*|dus\w*|ayikla\w*|\w+s[iu]z"


@dataclass(frozen=True, slots=True)
class _Wording:
    topic: re.Pattern[str]
    request: re.Pattern[str]
    opposite: re.Pattern[str]


def _wording(topic: str, request: str, opposite: str) -> _Wording:
    return _Wording(re.compile(topic), re.compile(request), re.compile(opposite))


_WORDINGS: dict[BusinessRule, _Wording] = {
    # "İptal edilen siparişlerin cirosu" ve "silinmiş müşteri sayısı" da kuralın dışını ister.
    "exclude_cancelled": _wording(
        r"iptal\w*", rf"{_INCLUDE}|siparislerin", rf"{_DENIAL}|{_NEGATIVE_VERB}|{_LEAVE_OUT}"
    ),
    "exclude_deleted_customers": _wording(
        r"silin\w*", rf"{_INCLUDE}|sayisi|musteri\w*", rf"{_DENIAL}|{_NEGATIVE_VERB}|{_LEAVE_OUT}"
    ),
    "shipping_excluded": _wording(
        r"kargo\w*", _INCLUDE, rf"{_DENIAL}|{_NEGATIVE_VERB}|{_LEAVE_OUT}"
    ),
    # "İadeler dahil" ve "iadeler hariç" iki anlama da gelebilir, istek sayılmaz.
    "returns_separate": _wording(
        r"iade\w*", r"cikar\w*|dus\w*", rf"{_DENIAL}|{_NEGATIVE_VERB}|{_INCLUDE}|haric\w*"
    ),
    "local_time": _wording(r"utc|gmt", r"utc|gmt", rf"{_DENIAL}|{_NEGATIVE_VERB}|haric\w*"),
    # Burada istek "indirimler düşülmeden" gibi olumsuz fiille söylenir.
    "revenue_formula": _wording(
        r"indirim\w*|brut",
        r"indirimsiz|brut|oncesi\w*|dus(?:ul)?meden|cikar(?:il)?madan|uygula(?:n)?madan",
        rf"{_DENIAL}|haric\w*",
    ),
}


# "Aralık'ta alışveriş yapanların cirosu" derken tarih veya durum bir gruba ait olabilir.
_GROUP = re.compile(
    r"\b(?:musteri|uye|kisi|kullanici|alici|urun|kategori)\w*"
    r"|\b(?:alan|veren|yapan|eden|olan)l[ae]r\w*"
)


def normalized_text(text: str) -> str:
    """Büyük harf, noktalama ve aksan farklarını kaldırıp sözcükleri tek boşlukla birleştirir."""
    return " ".join(_words(text))


def describes_group(question: str) -> bool:
    """Soru satış kayıtlarından değil, bir müşteri veya ürün grubundan da söz ediyor mu?"""
    return _GROUP.search(tr_key(question) or "") is not None


def requests_exception(rule: BusinessRule, user_words: str, question: str) -> bool:
    """user_words soruda geçiyor ve soru bu kural için açıkça istisna istiyor mu?

    Modelin seçtiği parça "değil" gibi bir sözü dışarıda bırakabilir. Bu yüzden parçanın
    kendisi değil, konunun soruda geçtiği her yerin devamı incelenir.
    """
    wording = _WORDINGS[rule]
    quoted = _words(user_words)
    if not quoted or f" {' '.join(quoted)} " not in f" {normalized_text(question)} ":
        return False
    if not any(wording.topic.fullmatch(word) or wording.request.fullmatch(word) for word in quoted):
        return False  # Söz soruda var ama bu kuralla ilgisi yok.

    requested = False
    for words in _topic_passages(wording, question):
        if any(wording.opposite.fullmatch(word) for word in words):
            return False
        requested |= any(wording.request.fullmatch(word) for word in words)
    return requested


def _topic_passages(wording: _Wording, question: str) -> Iterator[list[str]]:
    """Konu kelimesinden cümleciğin sonuna veya sözü tamamlanmışsa başka bir konuya kadar."""
    for clause in _CLAUSE_END.split(tr_key(question) or ""):
        words = _words(clause)
        for start, word in enumerate(words):
            if not wording.topic.fullmatch(word):
                continue
            passage: list[str] = []
            for following in words[start:]:
                if _is_other_topic(following, wording) and _is_complete(passage, wording):
                    break  # "İptaller dahil iadeler hariç" derken hariç sözü iptallere ait değil.
                passage.append(following)
            yield passage


def _is_other_topic(word: str, wording: _Wording) -> bool:
    return any(other is not wording and other.topic.fullmatch(word) for other in _WORDINGS.values())


def _is_complete(passage: list[str], wording: _Wording) -> bool:
    return any(
        wording.request.fullmatch(word) or wording.opposite.fullmatch(word) for word in passage
    )


def _words(text: str) -> list[str]:
    return _WORD.findall(tr_key(text) or "")

"""Model SQL'inin kullanabildiği, uygulamanın tanımladığı SQL işlevleri."""

import unicodedata


def tr_key(value: object) -> str | None:
    """Türkçe metni karşılaştırma anahtarına çevirir: "  İSTANBUL " → "istanbul".

    Büyük-küçük harf, aksan ve boşluk farkını yok sayar. NULL, boş metin ve metin olmayan
    değer NULL olur. Böylece iki eksik değer birbirine eşit sayılmaz.

    Anahtar yalnız karşılaştırma içindir. Farklı yazılmış iki değer aynı anahtarı
    alabilir ("Kır" ve "Kir"), bu yüzden kimlik olarak kullanılmaz.
    """
    if not isinstance(value, str):
        return None
    decomposed = unicodedata.normalize("NFD", value.casefold())
    letters = "".join(char for char in decomposed if not unicodedata.combining(char))
    # Noktasız ı'nın ayrılabilir bir aksanı yoktur, elle çevrilir.
    return " ".join(letters.replace("ı", "i").split()) or None

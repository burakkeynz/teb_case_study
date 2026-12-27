import math
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from typing import Any

from kuzey.errors import InputError

_ENV_PREFIX = "KUZEY_"
_DEFAULT_MODEL = "gemini-3.8-flash"
_LOG_LEVELS = ("INFO", "WARNING", "ERROR")
_THINKING_LEVELS = ("minimal", "low", "medium", "high")


@dataclass(frozen=True, slots=True)
class QueryLimits:
    """Tek bir sorgunun kullanabileceği en fazla kaynak."""

    max_rows: int = 1000
    # Çalıştırma ve satır okuma birlikte bu süreye sığmalı.
    timeout_seconds: float = 5.0
    # Başka bir işlem dosyayı kilitlediyse beklenecek süre.
    lock_timeout_seconds: float = 1.0
    # Örnek verideki en uzun metin birkaç yüz bayt. 64 KiB, group_concat gibi birleştirmelere
    # pay bırakır ama tek hücrede yüzlerce MB üretilmesini engeller.
    max_value_bytes: int = 64 * 1024
    # 1.000 satırlık geniş bir listenin birkaç katı.
    max_result_bytes: int = 1024 * 1024
    max_sql_bytes: int = 32 * 1024
    # LIKE süresi desen ve metin uzunluğunun çarpımıyla büyür ve yarıda kesilemez.
    max_like_pattern_bytes: int = 1000

    def __post_init__(self) -> None:
        for limit in fields(self):
            value = getattr(self, limit.name)
            if not math.isfinite(value) or value <= 0:
                raise InputError(f"Geçersiz sınır: {limit.name} sıfırdan büyük olmalı.")


def load_limits(environ: Mapping[str, str]) -> QueryLimits:
    """Varsayılan sınırları KUZEY_MAX_ROWS gibi ortam değişkenleriyle değiştirir."""
    overrides: dict[str, Any] = {}
    for limit in fields(QueryLimits):
        variable = _ENV_PREFIX + limit.name.upper()
        text = environ.get(variable)
        if text is None:
            continue
        number_type = int if isinstance(limit.default, int) else float
        try:
            overrides[limit.name] = number_type(text)
        except ValueError:
            raise InputError(f"{variable} bir sayı olmalı.") from None
    return QueryLimits(**overrides)


def load_log_level(environ: Mapping[str, str]) -> str | None:
    """KUZEY_LOG_LEVEL. Tanımlı değilse None, yalnız uyarı ve hatalar yazılır."""
    level = environ.get("KUZEY_LOG_LEVEL", "").strip().upper()
    if level and level not in _LOG_LEVELS:
        raise InputError(f"KUZEY_LOG_LEVEL şunlardan biri olmalı: {', '.join(_LOG_LEVELS)}")
    return level or None


@dataclass(frozen=True, slots=True)
class ModelSettings:
    api_key: str = field(repr=False)
    model: str = _DEFAULT_MODEL
    # None ise modelin kendi varsayılanı kullanılır.
    thinking_level: str | None = None


def load_model_settings(environ: Mapping[str, str]) -> ModelSettings:
    """Hata mesajları değişkenin adını söyler, değerini hiçbir durumda göstermez."""
    api_key = environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise InputError("GEMINI_API_KEY ortam değişkeni tanımlı değil.")
    if not (api_key.isascii() and api_key.isprintable()):
        # HTTP başlığına yazılamaz ve kütüphanenin hatası anahtarı gösterebilir.
        raise InputError("GEMINI_API_KEY geçersiz karakter içeriyor.")
    thinking_level = environ.get("GEMINI_THINKING_LEVEL", "").strip().lower() or None
    if thinking_level is not None and thinking_level not in _THINKING_LEVELS:
        choices = ", ".join(_THINKING_LEVELS)
        raise InputError(f"GEMINI_THINKING_LEVEL şunlardan biri olmalı: {choices}")
    model = environ.get("GEMINI_MODEL", "").strip() or _DEFAULT_MODEL
    return ModelSettings(api_key, model, thinking_level)

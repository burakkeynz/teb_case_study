"""Gemini istemcisi. Sağlayıcının SDK'sını bilen tek modül."""

import json
import logging
import time

import httpx2
from google import genai
from google.genai import errors, types
from pydantic import ValidationError

from kuzey.config import ModelSettings
from kuzey.errors import InputError, ModelError
from kuzey.llm.prompts import Prompt
from kuzey.llm.reply import Generation, ModelReply, TokenUsage, reply_schema

logger = logging.getLogger(__name__)
# SDK, tekrar denerken sunucunun hata metnini loga yazar. Metin isteği veya anahtarı içerebilir.
logging.getLogger("google_genai").setLevel(logging.CRITICAL)

# Tek HTTP isteği için. SDK bu süreyi sunucuya da bildirir ve süre dolunca sunucu 504 döner.
_TIMEOUT_MS = 60_000
# İlk istek dahil. Yalnız geçici ağ hatası içindir ve SQL onarımından ayrıdır.
_ATTEMPTS = 2
_TRANSIENT_STATUSES = [429, 500, 502, 503, 504]
# Düşünme token'ları da bu sınıra dahildir.
_MAX_OUTPUT_TOKENS = 8192

_UNAVAILABLE = "Dil modeline şu anda ulaşılamıyor. Daha sonra yeniden deneyin."
_REJECTED = "Dil modeli isteği kabul etmedi. API anahtarını ve model adını denetleyin."
_UNUSABLE = "Dil modeli bu soru için kullanılabilir bir cevap üretmedi."


class GeminiClient:
    """Bir prompt için tek bir yapılandırılmış cevap ister."""

    def __init__(
        self, settings: ModelSettings, transport: httpx2.BaseTransport | None = None
    ) -> None:
        self._model = settings.model
        http_options = types.HttpOptions(
            timeout=_TIMEOUT_MS,
            retry_options=types.HttpRetryOptions(
                attempts=_ATTEMPTS,
                initial_delay=1.0,
                max_delay=5.0,
                http_status_codes=_TRANSIENT_STATUSES,
            ),
            client_args={"transport": transport} if transport else None,
        )
        try:
            # vertexai verilmezse bir ortam değişkeni istekleri başka bir Google servisine
            # yöneltebilir.
            self._client = genai.Client(
                api_key=settings.api_key, vertexai=False, http_options=http_options
            )
        except ImportError:  # Ortamdaki proxy SOCKS ama ek paket kurulmamış.
            raise InputError(
                "Proxy adresi SOCKS kullanıyor. Ek paketi kurun: pip install -e '.[socks]'"
            ) from None
        self._thinking = None
        if settings.thinking_level is not None:
            level = types.ThinkingLevel(settings.thinking_level.upper())
            self._thinking = types.ThinkingConfig(thinking_level=level)

    def generate(self, prompt: Prompt) -> Generation:
        """Kullanılabilir cevap yoksa ModelError verir."""
        started = time.monotonic()
        response = self._send(prompt)
        usage = self._read_usage(response, time.monotonic() - started)
        # Cevap kullanılamasa da token harcandığı için kayıt denetimden önce yapılır.
        logger.info("Model çağrısı: %s", usage)
        return Generation(_read_reply(response), usage)

    def _send(self, prompt: Prompt) -> types.GenerateContentResponse:
        config = types.GenerateContentConfig(
            system_instruction=prompt.instructions,
            response_mime_type="application/json",
            response_json_schema=reply_schema(),
            max_output_tokens=_MAX_OUTPUT_TOKENS,
            thinking_config=self._thinking,
            # Açık kalırsa SDK tek çağrıda kendiliğinden başka istekler gönderebilir.
            automatic_continuation=False,
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        )
        # SDK hatalarının metni sunucu cevabını içerebilir. Dışarı yalnız kod çıkar.
        try:
            return self._client.models.generate_content(
                model=self._model, contents=prompt.request, config=config
            )
        except errors.APIError as exc:
            temporary = exc.code in _TRANSIENT_STATUSES
            message = _UNAVAILABLE if temporary else _REJECTED
            raise ModelError(message, f"HTTP_{exc.code}") from None
        except (errors.UnknownApiResponseError, json.JSONDecodeError, ValidationError):
            raise ModelError(_UNUSABLE, "INVALID_RESPONSE") from None
        except httpx2.TimeoutException:
            raise ModelError(_UNAVAILABLE, "MODEL_TIMEOUT") from None
        except httpx2.HTTPError:
            raise ModelError(_UNAVAILABLE, "NETWORK") from None

    def _read_usage(self, response: types.GenerateContentResponse, seconds: float) -> TokenUsage:
        metadata = response.usage_metadata or types.GenerateContentResponseUsageMetadata()
        return TokenUsage(
            model=response.model_version or self._model,
            input_tokens=metadata.prompt_token_count,
            cached_tokens=metadata.cached_content_token_count,
            output_tokens=metadata.candidates_token_count,
            thinking_tokens=metadata.thoughts_token_count,
            seconds=round(seconds, 3),
        )


def _read_reply(response: types.GenerateContentResponse) -> ModelReply:
    if not response.candidates:
        raise ModelError(_UNUSABLE, "BLOCKED")
    finish_reason = response.candidates[0].finish_reason
    if finish_reason is not types.FinishReason.STOP:
        # Yarım kalan JSON bazen geçerli göründüğü için önce bitiş nedenine bakılır.
        reason = finish_reason.value if finish_reason else "UNKNOWN"
        raise ModelError(_UNUSABLE, f"FINISH_{reason}")
    try:
        return ModelReply.model_validate_json(response.text or "")
    except ValidationError:
        raise ModelError(_UNUSABLE, "INVALID_REPLY") from None

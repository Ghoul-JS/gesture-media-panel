"""Groq Whisper cloud speech-to-text adapter and hybrid Groq+local orchestrator."""

from __future__ import annotations

import io
import json
import logging
import math
import os
import threading
import time
import urllib.error
import urllib.request
import uuid
import wave
from collections.abc import Callable
from typing import Any

from gesture_media_panel.adapters.voice.stt_worker import DEFAULT_WHISPER_INITIAL_PROMPT
from gesture_media_panel.ports.voice import SpeechToTextPort, TranscriptionResult

logger = logging.getLogger(__name__)

GROQ_TRANSCRIPTIONS_URL: str = "https://api.groq.com/openai/v1/audio/transcriptions"
DEFAULT_GROQ_STT_MODEL: str = "whisper-large-v3-turbo"
FALLBACK_GROQ_STT_MODEL: str = "whisper-large-v3"
DEFAULT_GROQ_TIMEOUT_S: float = 8.0
DEFAULT_GROQ_FALLBACK_CONFIDENCE: float = 0.92
DEFAULT_GROQ_RATE_LIMIT_COOLDOWN_S: float = 60.0
GROQ_USER_AGENT: str = "gesture-media-panel/0.1"
TARGET_SAMPLE_RATE_HZ: int = 16_000
VALID_STT_PROVIDERS: frozenset[str] = frozenset({"auto", "groq", "local"})

OpenerFn = Callable[..., Any]


class GroqSTTError(RuntimeError):
    """Raised when a Groq Whisper transcription request fails."""


def _clamp01(value: float) -> float:
    if value < 0.0:
        return 0.0
    if value > 1.0:
        return 1.0
    return value


def _pcm16_to_wav_bytes(pcm16_audio: bytes, sample_rate_hz: int) -> bytes:
    """Wrap raw mono little-endian PCM16 samples in an in-memory RIFF/WAV container."""
    aligned_len = (len(pcm16_audio) // 2) * 2
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(max(1, int(sample_rate_hz)))
        wav_file.writeframes(pcm16_audio[:aligned_len])
    return buf.getvalue()


def _build_multipart_form_data(
    fields: list[tuple[str, str]],
    *,
    file_field_name: str,
    filename: str,
    file_content_type: str,
    file_bytes: bytes,
) -> tuple[bytes, str]:
    """Encode text fields and a single binary file as a ``multipart/form-data`` body."""
    boundary = f"----GestureMediaPanel{uuid.uuid4().hex}"
    chunks: list[bytes] = []

    for name, value in fields:
        chunks.append(f"--{boundary}\r\n".encode("ascii"))
        chunks.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode())
        chunks.append(value.encode("utf-8"))
        chunks.append(b"\r\n")

    chunks.append(f"--{boundary}\r\n".encode("ascii"))
    chunks.append(
        (
            f'Content-Disposition: form-data; name="{file_field_name}"; '
            f'filename="{filename}"\r\n'
        ).encode()
    )
    chunks.append(f"Content-Type: {file_content_type}\r\n\r\n".encode("ascii"))
    chunks.append(file_bytes)
    chunks.append(f"\r\n--{boundary}--\r\n".encode("ascii"))

    body = b"".join(chunks)
    content_type = f"multipart/form-data; boundary={boundary}"
    return body, content_type


def _extract_groq_confidence(payload: dict[str, Any], text: str) -> float:
    """Compute mean segment confidence from Groq ``verbose_json`` or default fallback."""
    if not text:
        return 0.0

    segments = payload.get("segments")
    if isinstance(segments, list) and segments:
        probs: list[float] = []
        for seg in segments:
            if not isinstance(seg, dict):
                continue
            if seg.get("confidence") is not None:
                probs.append(_clamp01(float(seg["confidence"])))
            elif seg.get("probability") is not None:
                probs.append(_clamp01(float(seg["probability"])))
            elif seg.get("avg_logprob") is not None:
                probs.append(_clamp01(math.exp(float(seg["avg_logprob"]))))
        if probs:
            return float(sum(probs) / len(probs))

    return DEFAULT_GROQ_FALLBACK_CONFIDENCE


def _parse_retry_after_seconds(
    headers: Any,
    *,
    default_s: float = DEFAULT_GROQ_RATE_LIMIT_COOLDOWN_S,
) -> float:
    """Parse HTTP ``Retry-After`` seconds header, falling back cleanly to ``default_s``."""
    if headers is None:
        return default_s
    raw_value: Any = None
    getter = getattr(headers, "get", None)
    if callable(getter):
        raw_value = getter("Retry-After")
        if raw_value is None:
            raw_value = getter("retry-after")
    if raw_value is None:
        return default_s
    try:
        parsed = float(str(raw_value).strip())
    except (TypeError, ValueError):
        return default_s
    if not math.isfinite(parsed) or parsed <= 0.0:
        return default_s
    return min(3600.0, parsed)


class GroqWhisperSTT:
    """Cloud SpeechToTextPort backed by Groq's OpenAI-compatible Whisper endpoint."""

    def __init__(
        self,
        api_key: str = "",
        model: str = DEFAULT_GROQ_STT_MODEL,
        timeout_s: float = DEFAULT_GROQ_TIMEOUT_S,
        initial_prompt: str = DEFAULT_WHISPER_INITIAL_PROMPT,
        opener_fn: OpenerFn | None = None,
        *,
        raise_on_error: bool = True,
        clock_fn: Callable[[], float] | None = None,
    ) -> None:
        self._api_key = str(api_key or "").strip()
        self._model = str(model or DEFAULT_GROQ_STT_MODEL).strip() or DEFAULT_GROQ_STT_MODEL
        self._timeout_s = max(0.5, float(timeout_s))
        self._initial_prompt = initial_prompt
        self._opener_fn = opener_fn
        self._raise_on_error = bool(raise_on_error)
        self._clock_fn: Callable[[], float] = clock_fn or time.monotonic
        self._rate_limited_until: dict[str, float] = {}
        self._lock = threading.RLock()

    def _resolve_api_key(self) -> str:
        with self._lock:
            configured = self._api_key
        return configured or os.environ.get("GROQ_API_KEY", "").strip()

    def _candidate_models_locked(self) -> tuple[str, ...]:
        if self._model != FALLBACK_GROQ_STT_MODEL:
            return (self._model, FALLBACK_GROQ_STT_MODEL)
        return (self._model,)

    def _is_model_rate_limited_locked(self, model_name: str, now_mono: float) -> bool:
        limited_until = self._rate_limited_until.get(model_name, 0.0)
        return limited_until > 0.0 and now_mono < limited_until

    @property
    def model(self) -> str:
        with self._lock:
            return self._model

    @property
    def is_available(self) -> bool:
        if not self._resolve_api_key():
            return False
        now_mono = self._clock_fn()
        with self._lock:
            return any(
                not self._is_model_rate_limited_locked(model_name, now_mono)
                for model_name in self._candidate_models_locked()
            )

    @property
    def is_loaded(self) -> bool:
        return self.is_available

    def load(self, model_name: str) -> None:
        cleaned = str(model_name or "").strip()
        if cleaned:
            with self._lock:
                self._model = cleaned

    def warmup(self) -> None:
        return None

    def unload(self) -> None:
        return None

    def configure(
        self,
        api_key: str | None = None,
        model: str | None = None,
        *,
        initial_prompt: str | None = None,
    ) -> None:
        """Hot-update Groq API credentials, model name, or initial prompt."""
        with self._lock:
            if api_key is not None:
                cleaned_key = str(api_key).strip()
                if cleaned_key != self._api_key:
                    self._rate_limited_until.clear()
                self._api_key = cleaned_key
            if model is not None:
                cleaned_model = str(model).strip()
                if cleaned_model:
                    self._model = cleaned_model
            if initial_prompt is not None:
                self._initial_prompt = initial_prompt

    def transcribe(
        self,
        pcm16_audio: bytes,
        *,
        sample_rate_hz: int = TARGET_SAMPLE_RATE_HZ,
        language: str = "es",
        raise_on_error: bool | None = None,
    ) -> TranscriptionResult:
        if not pcm16_audio or len(pcm16_audio) < 2:
            return TranscriptionResult(
                text="",
                language=language,
                confidence=0.0,
                latency_ms=0.0,
            )

        started_at = time.perf_counter()
        should_raise = self._raise_on_error if raise_on_error is None else bool(raise_on_error)
        api_key = self._resolve_api_key()
        if not api_key:
            err = GroqSTTError("Groq API key is not configured.")
            if should_raise:
                raise err
            logger.warning("%s", err)
            return TranscriptionResult(
                text="",
                language=language,
                confidence=0.0,
                latency_ms=(time.perf_counter() - started_at) * 1000.0,
            )

        now_mono = self._clock_fn()
        with self._lock:
            candidate_models = self._candidate_models_locked()
            available_models = [
                model_name
                for model_name in candidate_models
                if not self._is_model_rate_limited_locked(model_name, now_mono)
            ]
            if not available_models:
                remaining_s = min(
                    max(0.0, self._rate_limited_until.get(model_name, 0.0) - now_mono)
                    for model_name in candidate_models
                )
            else:
                remaining_s = 0.0
            prompt = self._initial_prompt
            timeout_s = self._timeout_s
            opener = self._opener_fn or urllib.request.urlopen

        if not available_models:
            err = GroqSTTError(f"Groq STT rate limited; retry after {remaining_s:.1f}s.")
            if should_raise:
                raise err
            return TranscriptionResult(
                text="",
                language=language,
                confidence=0.0,
                latency_ms=(time.perf_counter() - started_at) * 1000.0,
            )

        wav_bytes = _pcm16_to_wav_bytes(pcm16_audio, sample_rate_hz=sample_rate_hz)
        payload: dict[str, Any] | None = None

        for idx, active_model in enumerate(available_models):
            fields: list[tuple[str, str]] = [("model", active_model)]
            if language:
                fields.append(("language", language))
            if prompt:
                fields.append(("prompt", prompt))
            fields.append(("response_format", "verbose_json"))
            fields.append(("temperature", "0"))

            body, content_type = _build_multipart_form_data(
                fields,
                file_field_name="file",
                filename="audio.wav",
                file_content_type="audio/wav",
                file_bytes=wav_bytes,
            )
            headers = {
                "Authorization": f"Bearer {api_key}",
                "Content-Type": content_type,
                "User-Agent": GROQ_USER_AGENT,
                "Accept": "application/json",
            }
            request = urllib.request.Request(
                GROQ_TRANSCRIPTIONS_URL,
                data=body,
                headers=headers,
                method="POST",
            )

            try:
                raw_resp = opener(request, timeout=timeout_s)
                if hasattr(raw_resp, "__enter__"):
                    with raw_resp as resp:
                        raw_body = resp.read()
                else:
                    try:
                        raw_body = raw_resp.read()
                    finally:
                        close_fn = getattr(raw_resp, "close", None)
                        if callable(close_fn):
                            close_fn()

                decoded = (
                    raw_body.decode("utf-8") if isinstance(raw_body, bytes) else str(raw_body)
                )
                parsed_payload = json.loads(decoded)
                if not isinstance(parsed_payload, dict):
                    raise ValueError("Groq STT response must be a JSON object.")
                payload = parsed_payload
                break
            except urllib.error.HTTPError as exc:
                detail = ""
                try:
                    err_bytes = exc.read()
                    detail = (
                        err_bytes.decode("utf-8", errors="replace").strip()[:300]
                        if isinstance(err_bytes, bytes)
                        else str(err_bytes)[:300]
                    )
                except Exception:
                    detail = str(exc.reason or "")
                if exc.code == 429:
                    retry_after_s = _parse_retry_after_seconds(getattr(exc, "headers", None))
                    with self._lock:
                        self._rate_limited_until[active_model] = self._clock_fn() + retry_after_s
                    if idx + 1 < len(available_models):
                        next_model = available_models[idx + 1]
                        logger.warning(
                            "Groq STT model=%s rate limited (HTTP 429, backoff %.1fs); "
                            "trying fallback model=%s.",
                            active_model,
                            retry_after_s,
                            next_model,
                        )
                        continue
                    logger.warning(
                        "Groq STT model=%s rate limited (HTTP 429); backing off for %.1fs.",
                        active_model,
                        retry_after_s,
                    )
                err = GroqSTTError(f"Groq STT HTTP {exc.code}: {detail}")
                if should_raise:
                    raise err from exc
                logger.warning("%s", err)
                return TranscriptionResult(
                    text="",
                    language=language,
                    confidence=0.0,
                    latency_ms=(time.perf_counter() - started_at) * 1000.0,
                )
            except Exception as exc:
                err = (
                    exc
                    if isinstance(exc, GroqSTTError)
                    else GroqSTTError(f"Groq STT request failed: {exc}")
                )
                if should_raise:
                    raise err from exc
                logger.warning("%s", err)
                return TranscriptionResult(
                    text="",
                    language=language,
                    confidence=0.0,
                    latency_ms=(time.perf_counter() - started_at) * 1000.0,
                )

        assert payload is not None

        text = str(payload.get("text", "")).strip()
        detected_lang = str(payload.get("language") or language)
        confidence = _extract_groq_confidence(payload, text)
        latency_ms = (time.perf_counter() - started_at) * 1000.0

        return TranscriptionResult(
            text=text,
            language=detected_lang,
            confidence=confidence,
            latency_ms=latency_ms,
        )


def _normalize_provider(provider: str) -> str:
    cleaned = str(provider or "").strip().lower()
    if cleaned not in VALID_STT_PROVIDERS:
        raise ValueError(
            f"provider must be one of {sorted(VALID_STT_PROVIDERS)}, got {provider!r}"
        )
    return cleaned


class HybridSpeechToText:
    """SpeechToTextPort combining Groq cloud Whisper with local faster-whisper fallback."""

    def __init__(
        self,
        local_stt: SpeechToTextPort,
        groq_stt: GroqWhisperSTT,
        provider: str = "auto",
    ) -> None:
        self._local_stt = local_stt
        self._groq_stt = groq_stt
        self._provider = _normalize_provider(provider)
        self._lock = threading.RLock()

    @property
    def provider(self) -> str:
        with self._lock:
            return self._provider

    @property
    def local_stt(self) -> SpeechToTextPort:
        return self._local_stt

    @property
    def groq_stt(self) -> GroqWhisperSTT:
        return self._groq_stt

    def _local_is_available(self) -> bool:
        return bool(getattr(self._local_stt, "is_available", False))

    @property
    def is_available(self) -> bool:
        with self._lock:
            provider = self._provider
        if provider == "groq":
            return self._groq_stt.is_available
        if provider == "local":
            return self._local_is_available()
        return self._groq_stt.is_available or self._local_is_available()

    @property
    def is_loaded(self) -> bool:
        with self._lock:
            provider = self._provider
        if provider == "groq":
            return self._groq_stt.is_loaded
        if provider == "local":
            return self._local_stt.is_loaded
        return self._groq_stt.is_loaded or self._local_stt.is_loaded

    @property
    def should_warmup_local(self) -> bool:
        with self._lock:
            provider = self._provider
        if provider == "local":
            return True
        return provider == "auto" and not self._groq_stt.is_available

    def configure(
        self,
        provider: str,
        *,
        groq_api_key: str | None = None,
        groq_model: str | None = None,
        local_model_size: str | None = None,
    ) -> None:
        """Hot-update active provider mode and underlying Groq/local STT settings."""
        normalized = _normalize_provider(provider)
        with self._lock:
            self._provider = normalized
            if groq_api_key is not None or groq_model is not None:
                self._groq_stt.configure(api_key=groq_api_key, model=groq_model)
            if local_model_size is not None:
                cleaned_size = str(local_model_size).strip()
                if cleaned_size:
                    reconfigure_fn = getattr(self._local_stt, "reconfigure", None)
                    if callable(reconfigure_fn):
                        reconfigure_fn(cleaned_size)

    def load(self, model_name: str = "") -> None:
        if not self.should_warmup_local:
            return
        if model_name:
            self._local_stt.load(model_name)
            return
        warmup_fn = getattr(self._local_stt, "warmup", None)
        if callable(warmup_fn):
            warmup_fn()
        else:
            default_size = str(getattr(self._local_stt, "model_size", "base"))
            self._local_stt.load(default_size)

    def warmup(self) -> None:
        self.load()

    def unload(self) -> None:
        self._local_stt.unload()
        self._groq_stt.unload()

    def _call_groq(
        self,
        pcm16_audio: bytes,
        *,
        sample_rate_hz: int,
        language: str,
    ) -> TranscriptionResult:
        if isinstance(self._groq_stt, GroqWhisperSTT):
            return self._groq_stt.transcribe(
                pcm16_audio,
                sample_rate_hz=sample_rate_hz,
                language=language,
                raise_on_error=True,
            )
        return self._groq_stt.transcribe(
            pcm16_audio,
            sample_rate_hz=sample_rate_hz,
            language=language,
        )

    def transcribe(
        self,
        audio_pcm16: bytes,
        *,
        sample_rate_hz: int = TARGET_SAMPLE_RATE_HZ,
        language: str = "es",
    ) -> TranscriptionResult:
        if not audio_pcm16 or len(audio_pcm16) < 2:
            return TranscriptionResult(
                text="",
                language=language,
                confidence=0.0,
                latency_ms=0.0,
            )

        with self._lock:
            provider = self._provider

        if provider == "local":
            return self._local_stt.transcribe(
                audio_pcm16,
                sample_rate_hz=sample_rate_hz,
                language=language,
            )

        if provider == "groq":
            started_at = time.perf_counter()
            try:
                return self._call_groq(
                    audio_pcm16,
                    sample_rate_hz=sample_rate_hz,
                    language=language,
                )
            except Exception as exc:
                logger.warning("Groq STT failed in groq-only mode: %s", exc)
                return TranscriptionResult(
                    text="",
                    language=language,
                    confidence=0.0,
                    latency_ms=(time.perf_counter() - started_at) * 1000.0,
                )

        # Auto mode: prefer Groq when available, fall back transparently to local Whisper on error.
        if self._groq_stt.is_available:
            try:
                return self._call_groq(
                    audio_pcm16,
                    sample_rate_hz=sample_rate_hz,
                    language=language,
                )
            except Exception as exc:
                logger.warning(
                    "Groq STT failed (%s); falling back to local Whisper STT.",
                    exc,
                )

        return self._local_stt.transcribe(
            audio_pcm16,
            sample_rate_hz=sample_rate_hz,
            language=language,
        )

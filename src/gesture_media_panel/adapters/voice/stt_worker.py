"""Isolated persistent subprocess worker for faster-whisper (CTranslate2) inference.

Runs in a clean Python process without MediaPipe / OpenCV / pycaw / pystray to
avoid Windows native DLL conflicts (access violation between ctranslate2 and
LiteRT/XNNPACK) while keeping Whisper loaded in memory across requests.

Protocol (newline-delimited JSON over stdin/stdout; stderr reserved for logs):
  Startup -> stdout: {"type": "ready", "model": "<size>"}
  Request <- stdin:  {"type": "transcribe", "pcm16_b64": "...", "sample_rate_hz": 16000,
                      "language": "es"}
  Reply   -> stdout: {"type": "result", "text": "...", "language": "es",
                      "confidence": 0.95, "latency_ms": 123.4}
  Error   -> stdout: {"type": "error", "message": "..."}
  Stop    <- stdin:  {"type": "shutdown"}
"""

from __future__ import annotations

import argparse
import base64
import inspect
import json
import logging
import math
import os
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any, TextIO

import numpy as np

# Configure safe Windows native-runtime defaults before importing faster_whisper/ctranslate2.
os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
os.environ.setdefault("HF_HUB_DISABLE_XET", "1")

logger = logging.getLogger("gesture_media_panel.adapters.voice.stt_worker")

TARGET_SAMPLE_RATE_HZ: int = 16_000
DEFAULT_WHISPER_BEAM_SIZE: int = 1
DEFAULT_WHISPER_MAX_NEW_TOKENS: int = 64
DEFAULT_WHISPER_NO_SPEECH_THRESHOLD: float = 0.6
DEFAULT_WHISPER_INITIAL_PROMPT: str = (
    "Numbana, oye Numbana, comandos de voz en español para controlar Windows: subir volumen, "
    "bajar volumen, poner el volumen al 40%, silenciar, desmutear, pausar, reproducir, "
    "siguiente canción, canción anterior, adelantar 30 segundos, atrasar 15 segundos, "
    "Spotify, YouTube, Opera, Chrome, Edge, Discord, VLC, GitHub, ChatGPT, Descargas, "
    "captura de pantalla, brillo, batería, modo estudio."
)


def configure_worker_env() -> None:
    """Ensure required CTranslate2 / HuggingFace environment variables are set."""
    os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
    os.environ.setdefault("HF_HUB_DISABLE_XET", "1")


def _default_model_dir() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    base_dir = Path(local_app_data) if local_app_data else Path.home() / ".local" / "share"
    return base_dir / "gesture-media-panel" / "models" / "whisper"


def _pcm16_to_float32(audio_pcm16: bytes) -> np.ndarray:
    """Convert raw little-endian PCM16 bytes to float32 normalized in [-1.0, 1.0]."""
    sample_count = len(audio_pcm16) // 2
    if sample_count == 0:
        return np.empty(0, dtype=np.float32)
    samples = np.frombuffer(audio_pcm16[: sample_count * 2], dtype="<i2")
    normalized = samples.astype(np.float32) / np.float32(32768.0)
    return np.clip(normalized, -1.0, 1.0)


def _resample_to_16k(audio: np.ndarray, source_rate_hz: int) -> np.ndarray:
    """Linearly resample a 1D float32 audio buffer to 16 kHz when needed."""
    if source_rate_hz == TARGET_SAMPLE_RATE_HZ or source_rate_hz <= 0 or audio.size == 0:
        return audio
    target_len = max(1, int(round(audio.size * (TARGET_SAMPLE_RATE_HZ / float(source_rate_hz)))))
    src_positions = np.linspace(0.0, 1.0, num=audio.size, dtype=np.float64)
    dst_positions = np.linspace(0.0, 1.0, num=target_len, dtype=np.float64)
    return np.interp(dst_positions, src_positions, audio).astype(np.float32)


def _normalize_audio_f32(
    audio: np.ndarray,
    *,
    target_peak: float = 0.75,
    max_gain: float = 6.0,
    min_rms: float = 120.0 / 32768.0,
) -> np.ndarray:
    """Lightly boost quiet float32 speech audio while leaving loud speech and silence untouched."""
    if audio.size == 0:
        return audio
    rms = float(np.sqrt(np.mean(audio.astype(np.float64) ** 2)))
    if rms < min_rms:
        return audio
    peak = float(np.max(np.abs(audio)))
    if peak <= 0.0 or peak >= target_peak:
        return audio
    gain = min(target_peak / peak, max_gain)
    if gain <= 1.0:
        return audio
    return np.clip(audio * np.float32(gain), -1.0, 1.0).astype(np.float32)


def _clamp01(value: float) -> float:
    if value < 0.0:
        return 0.0
    if value > 1.0:
        return 1.0
    return value


def _segment_probability(segment: Any) -> float | None:
    """Extract a [0, 1] confidence score from a faster-whisper or fake segment."""
    confidence = getattr(segment, "confidence", None)
    if confidence is not None:
        return _clamp01(float(confidence))
    probability = getattr(segment, "probability", None)
    if probability is not None:
        return _clamp01(float(probability))
    avg_logprob = getattr(segment, "avg_logprob", None)
    if avg_logprob is not None:
        return _clamp01(math.exp(float(avg_logprob)))
    return None


def load_whisper_model(
    model_size: str,
    *,
    device: str = "cpu",
    compute_type: str = "int8",
    model_dir: str | Path | None = None,
) -> Any:
    """Load ``faster_whisper.WhisperModel`` preferring local cache with remote fallback."""
    configure_worker_env()
    from faster_whisper import WhisperModel  # noqa: PLC0415

    download_root = str(Path(model_dir) if model_dir is not None else _default_model_dir())
    Path(download_root).mkdir(parents=True, exist_ok=True)
    try:
        return WhisperModel(
            model_size,
            device=device,
            compute_type=compute_type,
            download_root=download_root,
            local_files_only=True,
        )
    except Exception as exc:
        logger.info(
            "Whisper model=%s not in local cache (%s); falling back to remote download.",
            model_size,
            exc,
        )
        return WhisperModel(
            model_size,
            device=device,
            compute_type=compute_type,
            download_root=download_root,
            local_files_only=False,
        )


def build_whisper_transcribe_kwargs(
    model: Any,
    *,
    language: str,
    beam_size: int = DEFAULT_WHISPER_BEAM_SIZE,
    initial_prompt: str | None = None,
) -> dict[str, Any]:
    """Build fast CPU transcribe kwargs, passing optional parameters when supported by ``model``."""
    effective_prompt = (
        initial_prompt.strip() if isinstance(initial_prompt, str) and initial_prompt.strip() else ""
    ) or DEFAULT_WHISPER_INITIAL_PROMPT

    kwargs: dict[str, Any] = {
        "language": language or None,
        "beam_size": max(1, int(beam_size)),
        "initial_prompt": effective_prompt,
        "vad_filter": True,
        "condition_on_previous_text": False,
    }
    optional_fast_kwargs: dict[str, Any] = {
        "without_timestamps": True,
        "no_speech_threshold": DEFAULT_WHISPER_NO_SPEECH_THRESHOLD,
        "max_new_tokens": DEFAULT_WHISPER_MAX_NEW_TOKENS,
    }
    try:
        params = inspect.signature(model.transcribe).parameters
        accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        for key, value in optional_fast_kwargs.items():
            if accepts_var_kw or key in params:
                kwargs[key] = value
    except (TypeError, ValueError):
        kwargs.update(optional_fast_kwargs)
    return kwargs


def transcribe_pcm16_with_model(
    model: Any,
    pcm16_audio: bytes,
    *,
    sample_rate_hz: int = TARGET_SAMPLE_RATE_HZ,
    language: str = "es",
    beam_size: int = DEFAULT_WHISPER_BEAM_SIZE,
    initial_prompt: str | None = None,
) -> dict[str, Any]:
    """Run Whisper inference on PCM16 bytes and return a protocol result dictionary."""
    if not pcm16_audio or len(pcm16_audio) < 2:
        return {
            "type": "result",
            "text": "",
            "language": language,
            "confidence": 0.0,
            "latency_ms": 0.0,
        }

    started_at = time.perf_counter()
    audio_f32 = _pcm16_to_float32(pcm16_audio)
    if sample_rate_hz != TARGET_SAMPLE_RATE_HZ:
        audio_f32 = _resample_to_16k(audio_f32, sample_rate_hz)
    audio_f32 = _normalize_audio_f32(audio_f32)

    transcribe_kwargs = build_whisper_transcribe_kwargs(
        model,
        language=language,
        beam_size=beam_size,
        initial_prompt=initial_prompt,
    )
    segments_iter, info = model.transcribe(audio_f32, **transcribe_kwargs)

    texts: list[str] = []
    probs: list[float] = []
    for segment in segments_iter:
        piece = str(getattr(segment, "text", "")).strip()
        if not piece:
            continue
        texts.append(piece)
        prob = _segment_probability(segment)
        if prob is not None:
            probs.append(prob)

    joined_text = " ".join(texts)
    detected_lang = str(getattr(info, "language", "") or language)

    if probs:
        confidence = float(sum(probs) / len(probs))
    elif joined_text:
        lang_prob = getattr(info, "language_probability", None)
        confidence = _clamp01(float(lang_prob)) if lang_prob is not None else 1.0
    else:
        confidence = 0.0

    latency_ms = (time.perf_counter() - started_at) * 1000.0
    return {
        "type": "result",
        "text": joined_text,
        "language": detected_lang,
        "confidence": confidence,
        "latency_ms": latency_ms,
    }


def handle_request(model: Any, request: Any) -> tuple[dict[str, Any] | None, bool]:
    """Process one parsed JSON request and return ``(response_dict, should_exit)``."""
    if not isinstance(request, dict):
        return ({"type": "error", "message": "Request must be a JSON object."}, False)

    req_type = request.get("type")
    if req_type == "shutdown":
        return (None, True)

    if req_type == "transcribe":
        try:
            pcm16_b64 = request.get("pcm16_b64", "")
            if not isinstance(pcm16_b64, str):
                raise ValueError("pcm16_b64 must be a base64 string.")
            pcm16_bytes = base64.b64decode(pcm16_b64) if pcm16_b64 else b""
            sample_rate_hz = int(request.get("sample_rate_hz", TARGET_SAMPLE_RATE_HZ))
            raw_language = request.get("language", "es")
            language = "" if raw_language is None else str(raw_language)
            req_prompt = request.get("initial_prompt")
            raw_beam_size = request.get("beam_size")
            req_beam_size = (
                max(1, int(raw_beam_size))
                if raw_beam_size is not None
                else DEFAULT_WHISPER_BEAM_SIZE
            )
            result = transcribe_pcm16_with_model(
                model,
                pcm16_bytes,
                sample_rate_hz=sample_rate_hz,
                language=language,
                beam_size=req_beam_size,
                initial_prompt=req_prompt if isinstance(req_prompt, str) else None,
            )
            return (result, False)
        except Exception as exc:  # noqa: BLE001
            logger.warning("STT worker transcribe request failed: %s", exc, exc_info=True)
            return ({"type": "error", "message": str(exc)}, False)

    return ({"type": "error", "message": f"Unknown request type: {req_type!r}"}, False)


def _write_json_line(stream: TextIO, payload: dict[str, Any]) -> None:
    stream.write(json.dumps(payload, ensure_ascii=True) + "\n")
    stream.flush()


def run_worker_loop(
    model: Any,
    *,
    stdin: TextIO,
    stdout: TextIO,
    model_size: str,
) -> int:
    """Emit ready message and serve newline-delimited JSON requests until shutdown or EOF."""
    _write_json_line(stdout, {"type": "ready", "model": model_size})

    for raw_line in stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except Exception as exc:  # noqa: BLE001
            _write_json_line(stdout, {"type": "error", "message": f"Invalid JSON: {exc}"})
            continue

        response, should_exit = handle_request(model, request)
        if response is not None:
            _write_json_line(stdout, response)
        if should_exit:
            return 0

    return 0


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gesture-media-panel-stt-worker",
        description="Isolated persistent faster-whisper STT worker process.",
    )
    parser.add_argument("--model", default="base", help="Whisper model size (default: base).")
    parser.add_argument("--device", default="cpu", help="Inference device (default: cpu).")
    parser.add_argument(
        "--compute-type",
        default="int8",
        help="CTranslate2 compute type (default: int8).",
    )
    parser.add_argument(
        "--model-dir",
        default=str(_default_model_dir()),
        help="Model download/cache directory.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for the isolated STT worker subprocess."""
    # Reserve the real stdout exclusively for protocol JSON lines; route logs & prints to stderr.
    protocol_out: TextIO = sys.stdout
    sys.stdout = sys.stderr

    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="%(asctime)s [%(levelname)s] stt_worker: %(message)s",
        datefmt="%H:%M:%S",
    )

    configure_worker_env()
    args = _build_arg_parser().parse_args(argv)

    try:
        model = load_whisper_model(
            args.model,
            device=args.device,
            compute_type=args.compute_type,
            model_dir=args.model_dir,
        )
    except Exception as exc:  # noqa: BLE001
        logger.error("Failed to load Whisper model=%s: %s", args.model, exc, exc_info=True)
        _write_json_line(protocol_out, {"type": "error", "message": str(exc)})
        return 1

    return run_worker_loop(
        model,
        stdin=sys.stdin,
        stdout=protocol_out,
        model_size=args.model,
    )


if __name__ == "__main__":
    raise SystemExit(main())

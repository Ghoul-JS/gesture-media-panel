"""Local faster-whisper speech-to-text adapter implementing SpeechToTextPort."""

from __future__ import annotations

import atexit
import base64
import contextlib
import importlib.util
import json
import logging
import math
import os
import queue
import subprocess
import sys
import threading
import time
import weakref
from collections import deque
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import numpy as np

from gesture_media_panel.adapters.voice.stt_worker import (
    DEFAULT_WHISPER_BEAM_SIZE,
    DEFAULT_WHISPER_INITIAL_PROMPT,
    build_whisper_transcribe_kwargs,
)
from gesture_media_panel.ports.voice import TranscriptionResult

logger = logging.getLogger(__name__)

DEFAULT_WHISPER_MODEL_SIZE: str = "base"
DEFAULT_WHISPER_DEVICE: str = "cpu"
DEFAULT_WHISPER_COMPUTE_TYPE: str = "int8"
TARGET_SAMPLE_RATE_HZ: int = 16_000
DEFAULT_WORKER_STARTUP_TIMEOUT_S: float = 180.0
DEFAULT_WORKER_REQUEST_TIMEOUT_S: float = 60.0
DEFAULT_WORKER_SHUTDOWN_TIMEOUT_S: float = 2.0

WhisperModelFactory = Callable[[str, str, str, str], Any]
PopenFactory = Callable[..., Any]


def resolve_whisper_model_dir(*, env: Mapping[str, str] | None = None) -> Path:
    """Resolve %LOCALAPPDATA%\\gesture-media-panel\\models\\whisper or POSIX home fallback."""
    environ = env if env is not None else os.environ
    local_app_data = environ.get("LOCALAPPDATA", "").strip()
    base_dir = Path(local_app_data) if local_app_data else Path.home() / ".local" / "share"
    return base_dir / "gesture-media-panel" / "models" / "whisper"


def pcm16_to_float32(audio_pcm16: bytes) -> np.ndarray:
    """Convert raw little-endian PCM16 bytes directly to float32 in [-1.0, 1.0]."""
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


def _configure_whisper_runtime_env() -> None:
    """Set safe Windows native-runtime defaults before importing faster_whisper."""
    os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
    os.environ.setdefault("HF_HUB_DISABLE_XET", "1")


def _build_worker_env() -> dict[str, str]:
    """Build a clean environment for the isolated STT worker subprocess."""
    env = os.environ.copy()
    env.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")
    env.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
    env.setdefault("HF_HUB_DISABLE_XET", "1")
    env["PYTHONUNBUFFERED"] = "1"

    if not getattr(sys, "frozen", False):
        package_root = str(Path(__file__).resolve().parents[3])
        existing_pythonpath = env.get("PYTHONPATH", "")
        parts = [p for p in existing_pythonpath.split(os.pathsep) if p]
        if package_root not in parts:
            env["PYTHONPATH"] = os.pathsep.join([package_root, *parts]) if parts else package_root
    return env


def _default_whisper_model_factory(
    model_size: str,
    device: str,
    compute_type: str,
    download_root: str,
) -> Any:
    """Instantiate ``faster_whisper.WhisperModel`` lazily, preferring local cache."""
    _configure_whisper_runtime_env()
    from faster_whisper import WhisperModel  # noqa: PLC0415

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


def _is_faster_whisper_installed() -> bool:
    try:
        return importlib.util.find_spec("faster_whisper") is not None
    except Exception:
        return False


def _stdout_reader_loop(stream: Any, out_queue: queue.Queue[str | None]) -> None:
    """Drain protocol JSON lines from worker stdout into a thread-safe queue."""
    try:
        while True:
            line = stream.readline()
            if not line:
                break
            out_queue.put(line)
    except Exception as exc:  # noqa: BLE001
        logger.debug("STT worker stdout reader stopped: %s", exc)
    finally:
        out_queue.put(None)


def _stderr_reader_loop(stream: Any, stderr_tail: deque[str]) -> None:
    """Drain worker stderr to prevent OS pipe deadlocks and retain recent diagnostics."""
    try:
        while True:
            line = stream.readline()
            if not line:
                break
            cleaned = line.rstrip()
            if cleaned:
                stderr_tail.append(cleaned)
                logger.debug("stt_worker: %s", cleaned)
    except Exception as exc:  # noqa: BLE001
        logger.debug("STT worker stderr reader stopped: %s", exc)


def _cleanup_stt_on_exit(stt_ref: weakref.ReferenceType[FasterWhisperSTT]) -> None:
    instance = stt_ref()
    if instance is not None:
        with contextlib.suppress(Exception):
            instance.unload()


class NullSpeechToText:
    """No-op fallback SpeechToTextPort used when faster-whisper is unavailable."""

    @property
    def is_available(self) -> bool:
        return False

    @property
    def is_loaded(self) -> bool:
        return False

    def load(self, model_name: str) -> None:
        _ = model_name

    def warmup(self) -> None:
        return None

    def unload(self) -> None:
        return None

    def reconfigure(self, model_size: str) -> None:
        _ = model_size
        return None

    def transcribe(
        self,
        audio_pcm16: bytes,
        *,
        sample_rate_hz: int = TARGET_SAMPLE_RATE_HZ,
        language: str = "es",
    ) -> TranscriptionResult:
        _ = (audio_pcm16, sample_rate_hz)
        return TranscriptionResult(
            text="",
            language=language,
            confidence=0.0,
            latency_ms=0.0,
        )


class FasterWhisperSTT:
    """SpeechToTextPort backed by local CTranslate2 ``faster-whisper`` inference.

    In production (``model_factory is None``), inference runs in an isolated persistent
    subprocess (``stt_worker.py``) to prevent Windows native DLL access violations between
    ``ctranslate2`` and ``mediapipe``/``LiteRT``. When a custom ``model_factory`` is
    injected (e.g., unit tests), inference runs directly in-process.
    """

    def __init__(
        self,
        *,
        model_size: str = DEFAULT_WHISPER_MODEL_SIZE,
        device: str = DEFAULT_WHISPER_DEVICE,
        compute_type: str = DEFAULT_WHISPER_COMPUTE_TYPE,
        model_dir: Path | str | None = None,
        initial_prompt: str = DEFAULT_WHISPER_INITIAL_PROMPT,
        beam_size: int = DEFAULT_WHISPER_BEAM_SIZE,
        model_factory: WhisperModelFactory | None = None,
        popen_factory: PopenFactory | None = None,
        startup_timeout_s: float = DEFAULT_WORKER_STARTUP_TIMEOUT_S,
        request_timeout_s: float = DEFAULT_WORKER_REQUEST_TIMEOUT_S,
    ) -> None:
        self._model_size = model_size
        self._device = device
        self._compute_type = compute_type
        self._model_dir = Path(model_dir) if model_dir is not None else resolve_whisper_model_dir()
        self._initial_prompt = initial_prompt or DEFAULT_WHISPER_INITIAL_PROMPT
        self._beam_size = max(1, int(beam_size))
        self._custom_factory = model_factory is not None
        self._use_subprocess = model_factory is None
        self._model_factory: WhisperModelFactory = model_factory or _default_whisper_model_factory
        self._popen_factory: PopenFactory | None = popen_factory
        self._startup_timeout_s = max(0.5, float(startup_timeout_s))
        self._request_timeout_s = max(0.5, float(request_timeout_s))

        self._model: Any | None = None
        self._loaded_model_name: str | None = None
        self._is_loaded: bool = False
        self._lock = threading.RLock()

        # Subprocess worker state (guarded by self._lock)
        self._worker_proc: Any | None = None
        self._stdout_queue: queue.Queue[str | None] | None = None
        self._stderr_tail: deque[str] = deque(maxlen=20)
        self._stdout_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None

        if self._use_subprocess:
            atexit.register(_cleanup_stt_on_exit, weakref.ref(self))

    @property
    def model_dir(self) -> Path:
        return self._model_dir

    @property
    def model_size(self) -> str:
        with self._lock:
            return self._model_size

    @property
    def is_available(self) -> bool:
        return (
            self._custom_factory
            or self._popen_factory is not None
            or _is_faster_whisper_installed()
        )

    @property
    def is_loaded(self) -> bool:
        with self._lock:
            if self._use_subprocess:
                return self._is_loaded and self._is_worker_alive_locked()
            return self._model is not None

    def load(self, model_name: str) -> None:
        with self._lock:
            if not self._use_subprocess:
                if self._model is not None and self._loaded_model_name == model_name:
                    return
                _configure_whisper_runtime_env()
                self._model = self._model_factory(
                    model_name,
                    self._device,
                    self._compute_type,
                    str(self._model_dir),
                )
                self._model_size = model_name
                self._loaded_model_name = model_name
                self._is_loaded = True
                logger.info(
                    "FasterWhisperSTT loaded model=%s device=%s compute_type=%s dir=%s",
                    model_name,
                    self._device,
                    self._compute_type,
                    self._model_dir,
                )
                return

            if (
                self._is_loaded
                and self._loaded_model_name == model_name
                and self._is_worker_alive_locked()
            ):
                return

            self._start_worker_locked(model_name)

    def warmup(self) -> None:
        """Eagerly load the configured Whisper model."""
        self.load(self._model_size)

    def unload(self) -> None:
        with self._lock:
            if not self._use_subprocess:
                self._model = None
                self._loaded_model_name = None
                self._is_loaded = False
                return
            self._stop_worker_locked()

    def reconfigure(
        self,
        model_size: str,
        *,
        initial_prompt: str | None = None,
    ) -> None:
        """Update Whisper model size (and optional prompt), unloading active worker on change."""
        cleaned = str(model_size).strip()
        with self._lock:
            if initial_prompt is not None:
                self._initial_prompt = initial_prompt.strip() or DEFAULT_WHISPER_INITIAL_PROMPT
            if not cleaned:
                return
            changed = cleaned != self._model_size or (
                self._loaded_model_name is not None and self._loaded_model_name != cleaned
            )
            self._model_size = cleaned
            if changed:
                logger.info(
                    "FasterWhisperSTT reconfigured model_size=%s; unloading previous worker.",
                    cleaned,
                )
                self.unload()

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

        if self._use_subprocess:
            return self._transcribe_subprocess(
                audio_pcm16,
                sample_rate_hz=sample_rate_hz,
                language=language,
            )

        return self._transcribe_in_process(
            audio_pcm16,
            sample_rate_hz=sample_rate_hz,
            language=language,
        )

    # ------------------------------------------------------------------
    # In-process inference (injected model_factory)
    # ------------------------------------------------------------------

    def _transcribe_in_process(
        self,
        audio_pcm16: bytes,
        *,
        sample_rate_hz: int,
        language: str,
    ) -> TranscriptionResult:
        started_at = time.perf_counter()
        with self._lock:
            try:
                if self._model is None:
                    self.load(self._model_size)
                model = self._model
                if model is None:
                    raise RuntimeError("Whisper model failed to initialize.")

                audio_f32 = pcm16_to_float32(audio_pcm16)
                if sample_rate_hz != TARGET_SAMPLE_RATE_HZ:
                    audio_f32 = _resample_to_16k(audio_f32, sample_rate_hz)

                transcribe_kwargs = build_whisper_transcribe_kwargs(
                    model,
                    language=language,
                    beam_size=self._beam_size,
                    initial_prompt=self._initial_prompt or DEFAULT_WHISPER_INITIAL_PROMPT,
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
                return TranscriptionResult(
                    text=joined_text,
                    language=detected_lang,
                    confidence=confidence,
                    latency_ms=latency_ms,
                )
            except Exception:
                latency_ms = (time.perf_counter() - started_at) * 1000.0
                logger.warning("FasterWhisperSTT transcription failed.", exc_info=True)
                return TranscriptionResult(
                    text="",
                    language=language,
                    confidence=0.0,
                    latency_ms=latency_ms,
                )

    # ------------------------------------------------------------------
    # Isolated subprocess worker lifecycle & IPC
    # ------------------------------------------------------------------

    def _is_worker_alive_locked(self) -> bool:
        proc = self._worker_proc
        return proc is not None and proc.poll() is None

    def _start_worker_locked(self, model_name: str) -> None:
        self._stop_worker_locked()
        self._model_dir.mkdir(parents=True, exist_ok=True)

        worker_args = [
            "--model",
            model_name,
            "--device",
            self._device,
            "--compute-type",
            self._compute_type,
            "--model-dir",
            str(self._model_dir),
        ]
        if getattr(sys, "frozen", False):
            cmd = [sys.executable, "--worker-stt", *worker_args]
        else:
            cmd = [
                sys.executable,
                "-m",
                "gesture_media_panel.adapters.voice.stt_worker",
                *worker_args,
            ]
        popen_kwargs: dict[str, Any] = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "bufsize": 1,
            "env": _build_worker_env(),
        }
        if sys.platform == "win32":
            create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            if create_no_window:
                popen_kwargs["creationflags"] = create_no_window

        popen_fn = self._popen_factory or subprocess.Popen
        proc = popen_fn(cmd, **popen_kwargs)

        stdout_q: queue.Queue[str | None] = queue.Queue()
        stderr_tail: deque[str] = deque(maxlen=20)

        self._worker_proc = proc
        self._stdout_queue = stdout_q
        self._stderr_tail = stderr_tail

        stdout_thread = threading.Thread(
            target=_stdout_reader_loop,
            args=(proc.stdout, stdout_q),
            name="STTWorkerStdout",
            daemon=True,
        )
        stdout_thread.start()
        self._stdout_thread = stdout_thread

        if proc.stderr is not None:
            stderr_thread = threading.Thread(
                target=_stderr_reader_loop,
                args=(proc.stderr, stderr_tail),
                name="STTWorkerStderr",
                daemon=True,
            )
            stderr_thread.start()
            self._stderr_thread = stderr_thread

        deadline = time.monotonic() + self._startup_timeout_s
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        f"Timed out after {self._startup_timeout_s:.1f}s waiting for STT worker."
                    )
                try:
                    raw_line = stdout_q.get(timeout=remaining)
                except queue.Empty as exc:
                    raise TimeoutError(
                        f"Timed out after {self._startup_timeout_s:.1f}s waiting for STT worker."
                    ) from exc

                if raw_line is None:
                    tail = " | ".join(stderr_tail)
                    raise RuntimeError(
                        f"STT worker exited before becoming ready (code={proc.poll()}): {tail}"
                    )

                line = raw_line.strip()
                if not line:
                    continue
                try:
                    message = json.loads(line)
                except json.JSONDecodeError:
                    logger.debug("Ignoring non-JSON line from STT worker startup: %r", line)
                    continue

                if not isinstance(message, dict):
                    continue

                msg_type = message.get("type")
                if msg_type == "ready":
                    self._model_size = model_name
                    self._loaded_model_name = model_name
                    self._is_loaded = True
                    logger.info(
                        "FasterWhisperSTT isolated worker ready model=%s device=%s "
                        "compute_type=%s dir=%s pid=%s",
                        model_name,
                        self._device,
                        self._compute_type,
                        self._model_dir,
                        getattr(proc, "pid", None),
                    )
                    return

                if msg_type == "error":
                    raise RuntimeError(
                        str(message.get("message") or "STT worker failed during initialization.")
                    )
        except Exception:
            self._stop_worker_locked()
            raise

    def _stop_worker_locked(self) -> None:
        proc = self._worker_proc
        self._worker_proc = None
        self._stdout_queue = None
        self._loaded_model_name = None
        self._is_loaded = False

        if proc is None:
            return

        stdin = getattr(proc, "stdin", None)
        if stdin is not None:
            with contextlib.suppress(OSError, ValueError):
                if proc.poll() is None:
                    stdin.write(json.dumps({"type": "shutdown"}) + "\n")
                    stdin.flush()
            with contextlib.suppress(OSError, ValueError):
                stdin.close()

        if proc.poll() is None:
            try:
                proc.wait(timeout=DEFAULT_WORKER_SHUTDOWN_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                logger.debug("STT worker did not exit gracefully; terminating.")
                with contextlib.suppress(OSError):
                    proc.terminate()
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    logger.warning("STT worker did not terminate; killing.")
                    with contextlib.suppress(OSError):
                        proc.kill()
                    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                        proc.wait(timeout=1.0)

        for pipe in (getattr(proc, "stdout", None), getattr(proc, "stderr", None)):
            if pipe is not None:
                with contextlib.suppress(OSError, ValueError):
                    pipe.close()

        for thread in (self._stdout_thread, self._stderr_thread):
            if thread is not None and thread.is_alive():
                thread.join(timeout=0.2)
        self._stdout_thread = None
        self._stderr_thread = None

    def _transcribe_subprocess(
        self,
        audio_pcm16: bytes,
        *,
        sample_rate_hz: int,
        language: str,
    ) -> TranscriptionResult:
        started_at = time.perf_counter()
        with self._lock:
            payload = {
                "type": "transcribe",
                "pcm16_b64": base64.b64encode(audio_pcm16).decode("ascii"),
                "sample_rate_hz": int(sample_rate_hz),
                "language": language,
                "beam_size": self._beam_size,
                "initial_prompt": self._initial_prompt or DEFAULT_WHISPER_INITIAL_PROMPT,
            }
            encoded_request = json.dumps(payload, ensure_ascii=True) + "\n"

            try:
                for attempt in range(2):
                    if not self._is_loaded or not self._is_worker_alive_locked():
                        self.load(self._model_size)

                    proc = self._worker_proc
                    stdout_q = self._stdout_queue
                    if proc is None or stdout_q is None or proc.stdin is None:
                        raise RuntimeError("STT worker process is not initialized.")

                    try:
                        proc.stdin.write(encoded_request)
                        proc.stdin.flush()
                    except (BrokenPipeError, OSError, ValueError) as exc:
                        self._stop_worker_locked()
                        if attempt == 0:
                            logger.warning(
                                "STT worker pipe failed (%s); restarting worker once.", exc
                            )
                            continue
                        raise

                    try:
                        raw_line = stdout_q.get(timeout=self._request_timeout_s)
                    except queue.Empty as exc:
                        self._stop_worker_locked()
                        raise TimeoutError(
                            f"STT worker timed out after {self._request_timeout_s:.1f}s."
                        ) from exc

                    if raw_line is None:
                        self._stop_worker_locked()
                        if attempt == 0:
                            logger.warning("STT worker exited unexpectedly; restarting once.")
                            continue
                        raise RuntimeError("STT worker exited unexpectedly during transcription.")

                    response = json.loads(raw_line)
                    if not isinstance(response, dict):
                        raise RuntimeError(f"Unexpected STT worker response: {response!r}")

                    msg_type = response.get("type")
                    if msg_type == "result":
                        latency_ms = float(
                            response.get("latency_ms", (time.perf_counter() - started_at) * 1000.0)
                        )
                        return TranscriptionResult(
                            text=str(response.get("text", "")),
                            language=str(response.get("language", language) or language),
                            confidence=_clamp01(float(response.get("confidence", 0.0))),
                            latency_ms=latency_ms,
                        )

                    if msg_type == "error":
                        logger.warning(
                            "FasterWhisperSTT worker reported error: %s",
                            response.get("message", "unknown error"),
                        )
                        return TranscriptionResult(
                            text="",
                            language=language,
                            confidence=0.0,
                            latency_ms=(time.perf_counter() - started_at) * 1000.0,
                        )

                    raise RuntimeError(f"Unexpected STT worker message type: {msg_type!r}")

                raise RuntimeError("STT worker failed after restart attempt.")
            except Exception:
                latency_ms = (time.perf_counter() - started_at) * 1000.0
                logger.warning("FasterWhisperSTT transcription failed.", exc_info=True)
                return TranscriptionResult(
                    text="",
                    language=language,
                    confidence=0.0,
                    latency_ms=latency_ms,
                )


def create_speech_to_text(
    model_size: str = DEFAULT_WHISPER_MODEL_SIZE,
    *,
    device: str = DEFAULT_WHISPER_DEVICE,
    compute_type: str = DEFAULT_WHISPER_COMPUTE_TYPE,
    model_dir: Path | str | None = None,
    initial_prompt: str = DEFAULT_WHISPER_INITIAL_PROMPT,
    beam_size: int = DEFAULT_WHISPER_BEAM_SIZE,
    model_factory: WhisperModelFactory | None = None,
    startup_timeout_s: float = DEFAULT_WORKER_STARTUP_TIMEOUT_S,
) -> FasterWhisperSTT | NullSpeechToText:
    """Create a ``FasterWhisperSTT`` adapter if available, else ``NullSpeechToText``."""
    stt = FasterWhisperSTT(
        model_size=model_size,
        device=device,
        compute_type=compute_type,
        model_dir=model_dir,
        initial_prompt=initial_prompt,
        beam_size=beam_size,
        model_factory=model_factory,
        startup_timeout_s=startup_timeout_s,
    )
    if stt.is_available:
        return stt
    logger.info("faster-whisper is not installed; falling back to NullSpeechToText.")
    return NullSpeechToText()

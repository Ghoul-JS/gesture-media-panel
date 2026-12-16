"""Always-on OpenWakeWord listener adapter implementing WakeWordListenerPort."""

from __future__ import annotations

import atexit
import contextlib
import importlib.util
import json
import logging
import os
import subprocess
import sys
import threading
import time
import weakref
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np

from gesture_media_panel.adapters.voice.mic_capture import (
    DEFAULT_PRE_GAIN,
    DEFAULT_SAMPLE_RATE_HZ,
    SoundDeviceLoader,
    _default_sounddevice_loader,
    _normalize_device_spec,
    apply_pcm16_pre_gain,
    resample_pcm16_mono,
)

logger = logging.getLogger(__name__)

WAKEWORD_FRAME_MS: int = 80
WAKEWORD_FRAME_SAMPLES_16K: int = 1280  # 80 ms @ 16 kHz
DEFAULT_WAKE_WORD: str = "hey_jarvis"
DEFAULT_WAKEWORD_THRESHOLD: float = 0.35
DEFAULT_COOLDOWN_S: float = 1.2
DEFAULT_WAKEWORD_PRE_GAIN: float = DEFAULT_PRE_GAIN
DEFAULT_WORKER_STARTUP_TIMEOUT_S: float = 30.0
DEFAULT_WORKER_SHUTDOWN_TIMEOUT_S: float = 2.0

SUPPORTED_WAKE_WORDS: dict[str, str] = {
    "hey_jarvis": "hey_jarvis_v0.1.onnx",
    "alexa": "alexa_v0.1.onnx",
    "hey_mycroft": "hey_mycroft_v0.1.onnx",
}

ModelFactory = Callable[[Path, Path], Any]
OnWakeWordDetected = Callable[[str, float], None]
PopenFactory = Callable[..., Any]
_UNSET: Any = object()


def resolve_wakeword_model_dir(model_dir: Path | str | None = None) -> Path:
    """Resolve the wake-word ONNX model directory under %LOCALAPPDATA% by default."""
    if model_dir is not None:
        return Path(model_dir)
    local_appdata = os.environ.get("LOCALAPPDATA")
    base = Path(local_appdata) if local_appdata else Path.home()
    return base / "gesture-media-panel" / "models" / "wakeword"


def resolve_wakeword_model_path(
    wake_word: str,
    model_dir: Path | str | None = None,
) -> Path:
    """Resolve the ONNX model file path for ``wake_word`` inside ``model_dir``."""
    directory = resolve_wakeword_model_dir(model_dir)
    key = wake_word.strip().lower().replace(" ", "_")
    filename = SUPPORTED_WAKE_WORDS.get(key)
    if filename is not None:
        return directory / filename
    candidate_v01 = directory / f"{key}_v0.1.onnx"
    if candidate_v01.is_file():
        return candidate_v01
    if key.endswith(".onnx"):
        return directory / key
    return candidate_v01


def _is_openwakeword_importable() -> bool:
    """Check if openwakeword and onnxruntime are installed without importing them.

    Using ``importlib.util.find_spec`` avoids loading ``onnxruntime`` native DLLs in the
    main process alongside MediaPipe/LiteRT.
    """
    try:
        return (
            importlib.util.find_spec("openwakeword") is not None
            and importlib.util.find_spec("onnxruntime") is not None
        )
    except Exception:
        return False


def _build_worker_env() -> dict[str, str]:
    """Build a clean environment for the isolated wake-word worker subprocess."""
    env = os.environ.copy()
    env.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")
    env["PYTHONUNBUFFERED"] = "1"

    if not getattr(sys, "frozen", False):
        package_root = str(Path(__file__).resolve().parents[3])
        existing_pythonpath = env.get("PYTHONPATH", "")
        parts = [p for p in existing_pythonpath.split(os.pathsep) if p]
        if package_root not in parts:
            env["PYTHONPATH"] = os.pathsep.join([package_root, *parts]) if parts else package_root
    return env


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
                logger.debug("wakeword_worker: %s", cleaned)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Wake-word worker stderr reader stopped: %s", exc)


def _cleanup_listener_on_exit(listener_ref: weakref.ReferenceType[OpenWakeWordListener]) -> None:
    instance = listener_ref()
    if instance is not None:
        with contextlib.suppress(Exception):
            instance.stop()


def _default_model_factory(onnx_path: Path, model_dir: Path) -> Any:
    """Instantiate ``openwakeword.model.Model`` with explicit ONNX feature paths when present."""
    from openwakeword.model import Model  # noqa: PLC0415

    kwargs: dict[str, Any] = {
        "wakeword_models": [str(onnx_path)],
        "inference_framework": "onnx",
    }
    melspec_path = model_dir / "melspectrogram.onnx"
    embedding_path = model_dir / "embedding_model.onnx"
    if melspec_path.is_file():
        kwargs["melspec_model_path"] = str(melspec_path)
    if embedding_path.is_file():
        kwargs["embedding_model_path"] = str(embedding_path)

    return Model(**kwargs)


class NullWakeWordListener:
    """No-op fallback WakeWordListenerPort when openwakeword or model files are unavailable."""

    @property
    def is_available(self) -> bool:
        return False

    @property
    def is_running(self) -> bool:
        return False

    def start(self, on_detected: OnWakeWordDetected) -> bool:
        _ = on_detected
        return False

    def stop(self) -> None:
        return None

    def pause(self) -> None:
        return None

    def resume(self) -> None:
        return None

    def reconfigure(
        self,
        *,
        wake_word: str | None = None,
        threshold: float | None = None,
        device: int | str | None = None,
        pre_gain: float | None = None,
    ) -> None:
        _ = (wake_word, threshold, device, pre_gain)
        return None


class OpenWakeWordListener:
    """OpenWakeWord listener with mic-safe ``pause()`` / ``resume()``.

    In production (``model_factory is None and sd_loader is None``), inference and audio
    streaming run in an isolated subprocess (``wakeword_worker.py``) so the main process
    never loads ``onnxruntime`` DLLs alongside MediaPipe/LiteRT. When a custom
    ``model_factory`` or ``sd_loader`` is injected (e.g., unit tests), it runs in-process.
    """

    def __init__(
        self,
        *,
        wake_word: str = DEFAULT_WAKE_WORD,
        threshold: float = DEFAULT_WAKEWORD_THRESHOLD,
        cooldown_s: float = DEFAULT_COOLDOWN_S,
        pre_gain: float = DEFAULT_WAKEWORD_PRE_GAIN,
        device: int | str | None = None,
        model_dir: Path | str | None = None,
        sd_loader: SoundDeviceLoader | None = None,
        model_factory: ModelFactory | None = None,
        clock: Callable[[], float] | None = None,
        popen_factory: PopenFactory | None = None,
        startup_timeout_s: float = DEFAULT_WORKER_STARTUP_TIMEOUT_S,
    ) -> None:
        self._wake_word: str = wake_word.strip().lower().replace(" ", "_") or DEFAULT_WAKE_WORD
        self._threshold: float = max(0.0, min(1.0, float(threshold)))
        self._cooldown_s: float = max(0.0, float(cooldown_s))
        self._pre_gain: float = max(0.5, min(6.0, float(pre_gain)))
        self._device: int | str | None = _normalize_device_spec(device)
        self._model_dir: Path = resolve_wakeword_model_dir(model_dir)
        self._sd_loader: SoundDeviceLoader = sd_loader or _default_sounddevice_loader
        self._model_factory: ModelFactory = model_factory or _default_model_factory
        self._custom_model_factory: bool = model_factory is not None
        self._use_subprocess: bool = model_factory is None and sd_loader is None
        self._popen_factory: PopenFactory | None = popen_factory
        self._startup_timeout_s: float = max(0.5, float(startup_timeout_s))
        self._clock: Callable[[], float] = clock or time.monotonic

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._paused_event = threading.Event()
        self._resume_signal = threading.Event()
        self._resume_signal.set()
        self._stream_closed_event = threading.Event()
        self._stream_closed_event.set()
        self._paused_ack_event = threading.Event()
        self._paused_ack_event.set()

        self._thread: threading.Thread | None = None
        self._running: bool = False
        self._model: Any | None = None
        self._on_detected: OnWakeWordDetected | None = None
        self._last_trigger_s: float = float("-inf")
        self._active_stream: Any | None = None

        # Isolated subprocess worker state
        self._worker_proc: Any | None = None
        self._stdout_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._stderr_tail: deque[str] = deque(maxlen=20)

        if self._use_subprocess:
            atexit.register(_cleanup_listener_on_exit, weakref.ref(self))

    def _load_sounddevice(self) -> Any | None:
        try:
            return self._sd_loader()
        except Exception:
            logger.debug("sounddevice loader failed in OpenWakeWordListener.", exc_info=True)
            return None

    def _has_input_device(self, sd: Any) -> bool:
        try:
            devices = sd.query_devices()
        except Exception:
            return False
        if isinstance(devices, dict):
            return int(devices.get("max_input_channels", 0)) > 0
        try:
            return any(int(dev.get("max_input_channels", 0)) > 0 for dev in devices)
        except Exception:
            return False

    def _resolve_model_path(self) -> Path:
        return resolve_wakeword_model_path(self._wake_word, self._model_dir)

    @property
    def wake_word(self) -> str:
        with self._lock:
            return self._wake_word

    @property
    def threshold(self) -> float:
        with self._lock:
            return self._threshold

    @property
    def pre_gain(self) -> float:
        with self._lock:
            return self._pre_gain

    @property
    def device(self) -> int | str | None:
        with self._lock:
            return self._device

    @property
    def is_available(self) -> bool:
        if self._use_subprocess and self._popen_factory is not None:
            return self._resolve_model_path().is_file()
        sd = self._load_sounddevice()
        if sd is None or not self._has_input_device(sd):
            return False
        if not self._custom_model_factory and not _is_openwakeword_importable():
            return False
        return self._resolve_model_path().is_file()

    @property
    def is_running(self) -> bool:
        with self._lock:
            if self._use_subprocess:
                return (
                    self._running
                    and self._worker_proc is not None
                    and self._worker_proc.poll() is None
                )
            return self._running and self._thread is not None and self._thread.is_alive()

    @property
    def is_paused(self) -> bool:
        return self._paused_event.is_set()

    def start(self, on_detected: OnWakeWordDetected) -> bool:
        if self._use_subprocess:
            return self._start_subprocess(on_detected)

        with self._lock:
            if self.is_running:
                self.stop()

            sd = self._load_sounddevice()
            if sd is None or not self._has_input_device(sd):
                logger.info("OpenWakeWordListener cannot start: microphone unavailable.")
                return False

            onnx_path = self._resolve_model_path()
            if not onnx_path.is_file():
                logger.info(
                    "OpenWakeWordListener cannot start: model file not found at %s.",
                    onnx_path,
                )
                return False

            if not self._custom_model_factory and not _is_openwakeword_importable():
                logger.info("OpenWakeWordListener cannot start: openwakeword not installed.")
                return False

            try:
                model = self._model_factory(onnx_path, self._model_dir)
            except Exception:
                logger.warning("Failed to load OpenWakeWord model %s.", onnx_path, exc_info=True)
                return False

            self._model = model
            self._on_detected = on_detected
            self._last_trigger_s = float("-inf")
            self._stop_event.clear()
            self._paused_event.clear()
            self._resume_signal.set()
            self._stream_closed_event.clear()
            self._running = True

            ready_event = threading.Event()
            thread = threading.Thread(
                target=self._listen_loop,
                args=(sd, model, on_detected, ready_event),
                name="OpenWakeWordListener",
                daemon=True,
            )
            self._thread = thread
            thread.start()

        ready_event.wait(timeout=2.0)
        return self.is_running

    def stop(self) -> None:
        if self._use_subprocess:
            self._stop_subprocess()
            return

        with self._lock:
            thread = self._thread
            stream = self._active_stream
            self._stop_event.set()
            self._paused_event.clear()
            self._resume_signal.set()

        if stream is not None:
            self._abort_stream_safely(stream)

        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)

        with self._lock:
            self._running = False
            self._thread = None
            self._active_stream = None
            self._model = None
            self._stream_closed_event.set()

    def pause(self) -> None:
        """Close the microphone stream cleanly so another capture can own the mic."""
        self._paused_event.set()
        self._resume_signal.clear()

        if self._use_subprocess:
            self._paused_ack_event.clear()
            sent = self._send_worker_command({"type": "pause"})
            if not sent or threading.current_thread() is self._stdout_thread:
                return
            self._paused_ack_event.wait(timeout=0.5)
            return

        if threading.current_thread() is self._thread:
            return

        # Wait briefly for the 80 ms frame read to exit the context manager cleanly.
        if not self._stream_closed_event.wait(timeout=0.35):
            with self._lock:
                stream = self._active_stream
            if stream is not None:
                self._abort_stream_safely(stream)
            self._stream_closed_event.wait(timeout=0.5)

    def resume(self) -> None:
        """Reset model state, enforce post-resume cooldown debounce, and reopen the stream."""
        if self._use_subprocess:
            self._paused_event.clear()
            self._resume_signal.set()
            self._send_worker_command({"type": "resume"})
            return

        with self._lock:
            model = self._model
            if model is not None:
                self._reset_model_safely(model)
            self._last_trigger_s = self._clock()
        self._paused_event.clear()
        self._resume_signal.set()

    def reconfigure(
        self,
        *,
        wake_word: Any = _UNSET,
        threshold: Any = _UNSET,
        device: Any = _UNSET,
        pre_gain: Any = _UNSET,
    ) -> None:
        """Update wake word, threshold, pre-gain, and/or audio input device."""
        needs_restart = False
        threshold_changed = False
        pre_gain_changed = False
        with self._lock:
            was_running = self.is_running
            callback = self._on_detected

            if wake_word is not _UNSET and wake_word is not None:
                normalized_ww = str(wake_word).strip().lower().replace(" ", "_")
                if normalized_ww and normalized_ww != self._wake_word:
                    self._wake_word = normalized_ww
                    needs_restart = True

            if threshold is not _UNSET and threshold is not None:
                new_threshold = max(0.0, min(1.0, float(threshold)))
                if new_threshold != self._threshold:
                    self._threshold = new_threshold
                    threshold_changed = True

            if pre_gain is not _UNSET and pre_gain is not None:
                new_pre_gain = max(0.5, min(6.0, float(pre_gain)))
                if abs(new_pre_gain - self._pre_gain) >= 1e-4:
                    self._pre_gain = new_pre_gain
                    pre_gain_changed = True

            if device is not _UNSET:
                normalized_dev = _normalize_device_spec(device)
                if normalized_dev != self._device:
                    self._device = normalized_dev
                    needs_restart = True

            current_threshold = self._threshold
            current_pre_gain = self._pre_gain

        if was_running and needs_restart and callback is not None:
            self.stop()
            self.start(callback)
        elif was_running and self._use_subprocess:
            if threshold_changed:
                self._send_worker_command({"type": "threshold", "threshold": current_threshold})
            if pre_gain_changed:
                self._send_worker_command({"type": "pre_gain", "pre_gain": current_pre_gain})

    # ------------------------------------------------------------------
    # Isolated subprocess worker lifecycle & IPC
    # ------------------------------------------------------------------

    def _send_worker_command(self, payload: dict[str, Any]) -> bool:
        with self._lock:
            proc = self._worker_proc
            if proc is None or proc.poll() is not None:
                return False
            stdin = getattr(proc, "stdin", None)
            if stdin is None:
                return False
            try:
                stdin.write(json.dumps(payload, ensure_ascii=True) + "\n")
                stdin.flush()
                return True
            except (BrokenPipeError, OSError, ValueError):
                logger.debug(
                    "Failed to send %r command to wake-word worker.",
                    payload.get("type"),
                )
                return False

    def _subprocess_stdout_loop(
        self,
        proc: Any,
        on_detected: OnWakeWordDetected,
        ready_event: threading.Event,
        ready_state: dict[str, Any],
    ) -> None:
        stream = getattr(proc, "stdout", None)
        try:
            if stream is None:
                return
            while True:
                line = stream.readline()
                if not line:
                    break
                cleaned = line.strip()
                if not cleaned:
                    continue
                try:
                    message = json.loads(cleaned)
                except json.JSONDecodeError:
                    logger.debug("Ignoring non-JSON line from wakeword worker: %r", cleaned)
                    continue
                if not isinstance(message, dict):
                    continue

                msg_type = message.get("type")
                if msg_type == "ready":
                    ready_state["ready"] = True
                    ready_event.set()
                elif msg_type == "error":
                    ready_state["error"] = str(
                        message.get("message") or "Wake-word worker failed during initialization."
                    )
                    ready_event.set()
                elif msg_type == "paused":
                    self._paused_ack_event.set()
                elif msg_type == "detected":
                    model_name = str(message.get("model") or self._wake_word)
                    try:
                        score = float(message.get("score", 0.0))
                    except (TypeError, ValueError):
                        score = 0.0
                    try:
                        on_detected(model_name, score)
                    except Exception:
                        logger.exception("Error inside wake-word detection callback.")
        except Exception as exc:  # noqa: BLE001
            logger.debug("Wake-word worker stdout reader stopped: %s", exc)
        finally:
            ready_event.set()
            self._paused_ack_event.set()
            with self._lock:
                if self._worker_proc is proc:
                    self._running = False

    def _start_subprocess(self, on_detected: OnWakeWordDetected) -> bool:
        if self.is_running:
            self._stop_subprocess()

        with self._lock:
            if self._popen_factory is None:
                sd = self._load_sounddevice()
                if sd is None or not self._has_input_device(sd):
                    logger.info("OpenWakeWordListener cannot start: microphone unavailable.")
                    return False

            onnx_path = self._resolve_model_path()
            if not onnx_path.is_file():
                logger.info(
                    "OpenWakeWordListener cannot start: model file not found at %s.",
                    onnx_path,
                )
                return False

            if self._popen_factory is None and not _is_openwakeword_importable():
                logger.info(
                    "OpenWakeWordListener cannot start: openwakeword/onnxruntime not installed."
                )
                return False

            device_arg = "default" if self._device is None else str(self._device)
            worker_args = [
                "--wake-word",
                self._wake_word,
                "--model-dir",
                str(self._model_dir),
                "--threshold",
                str(self._threshold),
                "--cooldown",
                str(self._cooldown_s),
                "--pre-gain",
                str(self._pre_gain),
                "--device",
                device_arg,
            ]
            if getattr(sys, "frozen", False):
                cmd = [sys.executable, "--worker-wakeword", *worker_args]
            else:
                cmd = [
                    sys.executable,
                    "-m",
                    "gesture_media_panel.adapters.voice.wakeword_worker",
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
            try:
                proc = popen_fn(cmd, **popen_kwargs)
            except Exception:
                logger.warning("Failed to spawn wake-word worker subprocess.", exc_info=True)
                return False

            stderr_tail: deque[str] = deque(maxlen=20)
            ready_event = threading.Event()
            ready_state: dict[str, Any] = {"ready": False, "error": None}

            self._worker_proc = proc
            self._stderr_tail = stderr_tail
            self._on_detected = on_detected
            self._stop_event.clear()
            self._paused_event.clear()
            self._resume_signal.set()
            self._paused_ack_event.set()
            self._running = True

            stdout_thread = threading.Thread(
                target=self._subprocess_stdout_loop,
                args=(proc, on_detected, ready_event, ready_state),
                name="WakeWordWorkerStdout",
                daemon=True,
            )
            self._stdout_thread = stdout_thread
            stdout_thread.start()

            if getattr(proc, "stderr", None) is not None:
                stderr_thread = threading.Thread(
                    target=_stderr_reader_loop,
                    args=(proc.stderr, stderr_tail),
                    name="WakeWordWorkerStderr",
                    daemon=True,
                )
                self._stderr_thread = stderr_thread
                stderr_thread.start()

        signalled = ready_event.wait(timeout=self._startup_timeout_s)
        if (
            not signalled
            or not ready_state["ready"]
            or ready_state["error"] is not None
            or self._stop_event.is_set()
            or proc.poll() is not None
        ):
            tail = " | ".join(stderr_tail)
            reason = ready_state["error"] or (
                f"timed out after {self._startup_timeout_s:.1f}s"
                if not signalled
                else f"exited early (code={proc.poll()})"
            )
            logger.warning(
                "Wake-word worker failed to start (%s)%s",
                reason,
                f": {tail}" if tail else "",
            )
            self._stop_subprocess()
            return False

        logger.info(
            "OpenWakeWordListener isolated worker ready wake_word=%s threshold=%.2f pid=%s",
            self._wake_word,
            self._threshold,
            getattr(proc, "pid", None),
        )
        return self.is_running

    def _stop_subprocess(self) -> None:
        with self._lock:
            proc = self._worker_proc
            stdout_thread = self._stdout_thread
            stderr_thread = self._stderr_thread
            self._worker_proc = None
            self._stdout_thread = None
            self._stderr_thread = None
            self._running = False
            self._stop_event.set()
            self._paused_event.clear()
            self._resume_signal.set()
            self._paused_ack_event.set()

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
                logger.debug("Wake-word worker did not exit gracefully; terminating.")
                with contextlib.suppress(OSError):
                    proc.terminate()
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    logger.warning("Wake-word worker did not terminate; killing.")
                    with contextlib.suppress(OSError):
                        proc.kill()
                    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                        proc.wait(timeout=1.0)

        for pipe in (getattr(proc, "stdout", None), getattr(proc, "stderr", None)):
            if pipe is not None:
                with contextlib.suppress(OSError, ValueError):
                    pipe.close()

        current = threading.current_thread()
        for thread in (stdout_thread, stderr_thread):
            if thread is not None and thread is not current and thread.is_alive():
                thread.join(timeout=0.5)

    # ------------------------------------------------------------------
    # Internal audio loop helpers
    # ------------------------------------------------------------------

    def _resolve_capture_samplerate(self, sd: Any, device: int | str | None) -> int:
        info: Any | None = None
        try:
            if device is not None:
                try:
                    info = sd.query_devices(device, "input")
                except TypeError:
                    info = sd.query_devices(device)
            else:
                info = sd.query_devices(kind="input")
        except Exception:
            info = None

        if isinstance(info, dict):
            raw_rate = info.get("default_samplerate")
            if raw_rate is not None:
                try:
                    rate = int(round(float(raw_rate)))
                    if 8_000 <= rate <= 192_000:
                        return rate
                except Exception:
                    pass
        return DEFAULT_SAMPLE_RATE_HZ

    @staticmethod
    def _reset_model_safely(model: Any) -> None:
        reset_fn = getattr(model, "reset", None)
        if callable(reset_fn):
            try:
                reset_fn()
            except Exception:
                logger.debug("OpenWakeWord model.reset() failed.", exc_info=True)

    @staticmethod
    def _abort_stream_safely(stream: Any) -> None:
        for method_name in ("abort", "close"):
            fn = getattr(stream, method_name, None)
            if callable(fn):
                try:
                    fn()
                    return
                except Exception:
                    logger.debug("Stream.%s() failed during stop/pause.", method_name)

    def _listen_loop(
        self,
        sd: Any,
        model: Any,
        on_detected: OnWakeWordDetected,
        ready_event: threading.Event,
    ) -> None:
        try:
            while not self._stop_event.is_set():
                if self._paused_event.is_set():
                    self._stream_closed_event.set()
                    ready_event.set()
                    self._resume_signal.wait(timeout=0.05)
                    continue

                with self._lock:
                    current_device = self._device

                capture_rate_hz = self._resolve_capture_samplerate(sd, current_device)
                capture_samples = max(1, (capture_rate_hz * WAKEWORD_FRAME_MS) // 1000)

                self._stream_closed_event.clear()
                try:
                    stream = sd.RawInputStream(
                        samplerate=capture_rate_hz,
                        blocksize=capture_samples,
                        channels=1,
                        dtype="int16",
                        device=current_device,
                    )
                    with self._lock:
                        self._active_stream = stream

                    with stream:
                        ready_event.set()
                        while not self._stop_event.is_set() and not self._paused_event.is_set():
                            try:
                                data, _overflowed = stream.read(capture_samples)
                            except Exception:
                                if self._stop_event.is_set() or self._paused_event.is_set():
                                    break
                                logger.warning(
                                    "Wake-word stream read error; reopening.",
                                    exc_info=True,
                                )
                                break

                            if self._stop_event.is_set() or self._paused_event.is_set():
                                break

                            raw_bytes = bytes(data)
                            if not raw_bytes:
                                # End-of-stream (e.g. finite test fixture)
                                if self._paused_event.is_set() or self._stop_event.is_set():
                                    break
                                time.sleep(0.005)
                                continue

                            self._process_frame(raw_bytes, capture_rate_hz, model, on_detected)
                except Exception:
                    ready_event.set()
                    if not self._stop_event.is_set() and not self._paused_event.is_set():
                        logger.warning(
                            "Failed to open wake-word audio stream; retrying briefly.",
                            exc_info=True,
                        )
                        self._stop_event.wait(timeout=0.25)
                finally:
                    with self._lock:
                        self._active_stream = None
                    self._stream_closed_event.set()
        finally:
            ready_event.set()
            with self._lock:
                self._running = False
                self._active_stream = None
            self._stream_closed_event.set()

    def _process_frame(
        self,
        raw_pcm16: bytes,
        capture_rate_hz: int,
        model: Any,
        on_detected: OnWakeWordDetected,
    ) -> None:
        pcm_16k = (
            resample_pcm16_mono(raw_pcm16, capture_rate_hz, DEFAULT_SAMPLE_RATE_HZ)
            if capture_rate_hz != DEFAULT_SAMPLE_RATE_HZ
            else raw_pcm16
        )
        with self._lock:
            pre_gain = self._pre_gain
        pcm_16k = apply_pcm16_pre_gain(pcm_16k, pre_gain)
        sample_count = len(pcm_16k) // 2
        if sample_count == 0:
            return

        samples = np.frombuffer(pcm_16k[: sample_count * 2], dtype="<i2")
        try:
            scores = model.predict(samples)
        except Exception:
            logger.debug("OpenWakeWord predict() failed on frame.", exc_info=True)
            return

        if not isinstance(scores, dict) or not scores:
            return

        best_name = ""
        best_score = float("-inf")
        for name, raw_score in scores.items():
            try:
                score_val = float(raw_score)
            except (TypeError, ValueError):
                continue
            if score_val > best_score:
                best_score = score_val
                best_name = str(name)

        with self._lock:
            threshold = self._threshold
            cooldown_s = self._cooldown_s
            last_trigger_s = self._last_trigger_s
            now = self._clock()
            if best_score < threshold or (now - last_trigger_s) < cooldown_s:
                return
            self._last_trigger_s = now

        self._reset_model_safely(model)
        try:
            on_detected(best_name or self._wake_word, best_score)
        except Exception:
            logger.exception("Error inside wake-word detection callback.")


def create_wakeword_listener(
    *,
    wake_word: str = DEFAULT_WAKE_WORD,
    threshold: float = DEFAULT_WAKEWORD_THRESHOLD,
    cooldown_s: float = DEFAULT_COOLDOWN_S,
    pre_gain: float = DEFAULT_WAKEWORD_PRE_GAIN,
    device: int | str | None = None,
    model_dir: Path | str | None = None,
    sd_loader: SoundDeviceLoader | None = None,
    model_factory: ModelFactory | None = None,
    clock: Callable[[], float] | None = None,
) -> OpenWakeWordListener | NullWakeWordListener:
    """Create ``OpenWakeWordListener`` if ready, else fall back to ``NullWakeWordListener``."""
    listener = OpenWakeWordListener(
        wake_word=wake_word,
        threshold=threshold,
        cooldown_s=cooldown_s,
        pre_gain=pre_gain,
        device=device,
        model_dir=model_dir,
        sd_loader=sd_loader,
        model_factory=model_factory,
        clock=clock,
    )
    if listener.is_available:
        return listener
    logger.info(
        "Wake-word listener unavailable (wake_word=%s); falling back to NullWakeWordListener.",
        wake_word,
    )
    return NullWakeWordListener()

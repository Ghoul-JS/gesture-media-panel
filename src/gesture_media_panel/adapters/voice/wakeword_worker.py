"""Isolated persistent subprocess worker for OpenWakeWord (ONNX Runtime) detection.

Runs in a clean Python process without MediaPipe / LiteRT / OpenCV / pycaw / pystray to
avoid Windows native DLL conflicts (access violation in ``onnxruntime/capi/_pybind_state.py``
when imported alongside ``mediapipe``).

Protocol (newline-delimited JSON over stdin/stdout; stderr reserved for logs):
  Startup   -> stdout: {"type": "ready", "wake_word": "<name>"}
  Detection -> stdout: {"type": "detected", "model": "<model_key>", "score": 0.91}
  Pause ack -> stdout: {"type": "paused"}
  Error     -> stdout: {"type": "error", "message": "..."}
  Control   <- stdin:  {"type": "pause"}
                       {"type": "resume"}
                       {"type": "threshold", "threshold": 0.6}
                       {"type": "shutdown"}
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, TextIO

import numpy as np

from gesture_media_panel.adapters.voice.mic_capture import (
    DEFAULT_PRE_GAIN,
    DEFAULT_SAMPLE_RATE_HZ,
    _default_sounddevice_loader,
    _normalize_device_spec,
    apply_pcm16_pre_gain,
    resample_pcm16_mono,
)
from gesture_media_panel.adapters.voice.wakeword_listener import (
    DEFAULT_COOLDOWN_S,
    DEFAULT_WAKE_WORD,
    DEFAULT_WAKEWORD_THRESHOLD,
    WAKEWORD_FRAME_MS,
    resolve_wakeword_model_dir,
    resolve_wakeword_model_path,
)

# Configure safe Windows native-runtime defaults before importing openwakeword/onnxruntime.
os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")

logger = logging.getLogger("gesture_media_panel.adapters.voice.wakeword_worker")


def configure_worker_env() -> None:
    """Ensure required ONNX Runtime / OpenMP environment variables are set."""
    os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")


def load_wakeword_model(onnx_path: Path, model_dir: Path) -> Any:
    """Instantiate ``openwakeword.model.Model`` with explicit ONNX feature paths when present."""
    configure_worker_env()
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


def _write_json_line(stream: TextIO, payload: dict[str, Any]) -> None:
    stream.write(json.dumps(payload, ensure_ascii=True) + "\n")
    stream.flush()


def _resolve_capture_samplerate(sd: Any, device: int | str | None) -> int:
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


def _reset_model_safely(model: Any) -> None:
    reset_fn = getattr(model, "reset", None)
    if callable(reset_fn):
        try:
            reset_fn()
        except Exception:
            logger.debug("OpenWakeWord model.reset() failed.", exc_info=True)


def _abort_stream_safely(stream: Any) -> None:
    for method_name in ("abort", "close"):
        fn = getattr(stream, method_name, None)
        if callable(fn):
            try:
                fn()
                return
            except Exception:
                logger.debug("Stream.%s() failed during stop/pause.", method_name)


def run_worker_loop(
    model: Any,
    sd: Any,
    *,
    stdin: TextIO,
    stdout: TextIO,
    wake_word: str = DEFAULT_WAKE_WORD,
    threshold: float = DEFAULT_WAKEWORD_THRESHOLD,
    cooldown_s: float = DEFAULT_COOLDOWN_S,
    pre_gain: float = DEFAULT_PRE_GAIN,
    device: int | str | None = None,
    clock: Callable[[], float] | None = None,
) -> int:
    """Emit ready message and run the 80 ms wake-word loop until shutdown or stdin EOF."""
    state_lock = threading.RLock()
    out_lock = threading.Lock()
    stop_event = threading.Event()
    paused_event = threading.Event()
    resume_signal = threading.Event()
    resume_signal.set()
    stream_closed_event = threading.Event()
    stream_closed_event.set()

    active_stream: list[Any | None] = [None]
    current_threshold: list[float] = [max(0.0, min(1.0, float(threshold)))]
    current_pre_gain: list[float] = [max(0.5, min(6.0, float(pre_gain)))]
    cooldown_val = max(0.0, float(cooldown_s))
    last_trigger_s: list[float] = [float("-inf")]
    clock_fn = clock or time.monotonic
    normalized_device = _normalize_device_spec(device)

    def write_event(payload: dict[str, Any]) -> None:
        with out_lock:
            _write_json_line(stdout, payload)

    def stdin_control_loop() -> None:
        try:
            for raw_line in stdin:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Ignoring invalid JSON command on wakeword stdin: %s", exc)
                    continue
                if not isinstance(msg, dict):
                    continue

                cmd_type = msg.get("type")
                if cmd_type == "pause":
                    paused_event.set()
                    resume_signal.clear()
                    if not stream_closed_event.wait(timeout=0.35):
                        with state_lock:
                            stream = active_stream[0]
                        if stream is not None:
                            _abort_stream_safely(stream)
                        stream_closed_event.wait(timeout=0.5)
                    write_event({"type": "paused"})
                elif cmd_type == "resume":
                    with state_lock:
                        _reset_model_safely(model)
                        last_trigger_s[0] = clock_fn()
                    paused_event.clear()
                    resume_signal.set()
                elif cmd_type == "threshold":
                    raw_val = msg.get("threshold", msg.get("value"))
                    if raw_val is not None:
                        try:
                            clamped = max(0.0, min(1.0, float(raw_val)))
                            with state_lock:
                                current_threshold[0] = clamped
                        except (TypeError, ValueError):
                            pass
                elif cmd_type == "pre_gain":
                    raw_gain = msg.get("pre_gain", msg.get("value"))
                    if raw_gain is not None:
                        try:
                            clamped_gain = max(0.5, min(6.0, float(raw_gain)))
                            with state_lock:
                                current_pre_gain[0] = clamped_gain
                        except (TypeError, ValueError):
                            pass
                elif cmd_type == "shutdown":
                    break
        except Exception as exc:  # noqa: BLE001
            logger.debug("Wake-word stdin reader stopped: %s", exc)
        finally:
            stop_event.set()
            paused_event.clear()
            resume_signal.set()
            with state_lock:
                stream = active_stream[0]
            if stream is not None:
                _abort_stream_safely(stream)

    write_event({"type": "ready", "wake_word": wake_word})

    stdin_thread = threading.Thread(
        target=stdin_control_loop,
        name="WakeWordWorkerStdin",
        daemon=True,
    )
    stdin_thread.start()

    while not stop_event.is_set():
        if paused_event.is_set():
            stream_closed_event.set()
            resume_signal.wait(timeout=0.05)
            continue

        capture_rate_hz = _resolve_capture_samplerate(sd, normalized_device)
        capture_samples = max(1, (capture_rate_hz * WAKEWORD_FRAME_MS) // 1000)

        stream_closed_event.clear()
        try:
            stream = sd.RawInputStream(
                samplerate=capture_rate_hz,
                blocksize=capture_samples,
                channels=1,
                dtype="int16",
                device=normalized_device,
            )
            with state_lock:
                active_stream[0] = stream

            with stream:
                while not stop_event.is_set() and not paused_event.is_set():
                    try:
                        data, _overflowed = stream.read(capture_samples)
                    except Exception:
                        if stop_event.is_set() or paused_event.is_set():
                            break
                        logger.warning(
                            "Wake-word stream read error; reopening.",
                            exc_info=True,
                        )
                        break

                    if stop_event.is_set() or paused_event.is_set():
                        break

                    raw_bytes = bytes(data)
                    if not raw_bytes:
                        if paused_event.is_set() or stop_event.is_set():
                            break
                        time.sleep(0.005)
                        continue

                    pcm_16k = (
                        resample_pcm16_mono(raw_bytes, capture_rate_hz, DEFAULT_SAMPLE_RATE_HZ)
                        if capture_rate_hz != DEFAULT_SAMPLE_RATE_HZ
                        else raw_bytes
                    )
                    with state_lock:
                        gain_val = current_pre_gain[0]
                    pcm_16k = apply_pcm16_pre_gain(pcm_16k, gain_val)
                    sample_count = len(pcm_16k) // 2
                    if sample_count == 0:
                        continue

                    samples = np.frombuffer(pcm_16k[: sample_count * 2], dtype="<i2")
                    try:
                        scores = model.predict(samples)
                    except Exception:
                        logger.debug("OpenWakeWord predict() failed on frame.", exc_info=True)
                        continue

                    if not isinstance(scores, dict) or not scores:
                        continue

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

                    with state_lock:
                        thresh = current_threshold[0]
                        now = clock_fn()
                        if best_score < thresh or (now - last_trigger_s[0]) < cooldown_val:
                            continue
                        last_trigger_s[0] = now

                    _reset_model_safely(model)
                    write_event(
                        {
                            "type": "detected",
                            "model": best_name or wake_word,
                            "score": float(best_score),
                        }
                    )
        except Exception:
            if not stop_event.is_set() and not paused_event.is_set():
                logger.warning(
                    "Failed to open wake-word audio stream; retrying briefly.",
                    exc_info=True,
                )
                stop_event.wait(timeout=0.25)
        finally:
            with state_lock:
                active_stream[0] = None
            stream_closed_event.set()

    return 0


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gesture-media-panel-wakeword-worker",
        description="Isolated persistent OpenWakeWord (ONNX Runtime) worker process.",
    )
    parser.add_argument(
        "--wake-word",
        default=DEFAULT_WAKE_WORD,
        help="Wake word name (default: hey_jarvis).",
    )
    parser.add_argument(
        "--model-dir",
        default=str(resolve_wakeword_model_dir()),
        help="Directory containing wake-word ONNX models.",
    )
    parser.add_argument(
        "--threshold",
        type=float,
        default=DEFAULT_WAKEWORD_THRESHOLD,
        help="Detection score threshold in [0.0, 1.0].",
    )
    parser.add_argument(
        "--cooldown",
        type=float,
        default=DEFAULT_COOLDOWN_S,
        help="Minimum cooldown in seconds between detections / post-resume.",
    )
    parser.add_argument(
        "--pre-gain",
        type=float,
        default=DEFAULT_PRE_GAIN,
        help="Software pre-gain multiplier [0.5..6.0] applied before inference.",
    )
    parser.add_argument(
        "--device",
        default="",
        help="Optional sounddevice input device index or name (empty/default for OS default).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for the isolated OpenWakeWord worker subprocess."""
    # Reserve the real stdout exclusively for protocol JSON lines; route logs & prints to stderr.
    protocol_out: TextIO = sys.stdout
    sys.stdout = sys.stderr

    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="%(asctime)s [%(levelname)s] wakeword_worker: %(message)s",
        datefmt="%H:%M:%S",
    )

    configure_worker_env()
    args = _build_arg_parser().parse_args(argv)
    wake_word = str(args.wake_word).strip().lower().replace(" ", "_") or DEFAULT_WAKE_WORD
    model_dir = resolve_wakeword_model_dir(args.model_dir)
    onnx_path = resolve_wakeword_model_path(wake_word, model_dir)

    if not onnx_path.is_file():
        msg = f"Wake-word ONNX model file not found at {onnx_path}"
        logger.error(msg)
        _write_json_line(protocol_out, {"type": "error", "message": msg})
        return 1

    sd = _default_sounddevice_loader()
    if sd is None:
        msg = "sounddevice is not available in wakeword worker."
        logger.error(msg)
        _write_json_line(protocol_out, {"type": "error", "message": msg})
        return 1

    try:
        model = load_wakeword_model(onnx_path, model_dir)
    except Exception as exc:  # noqa: BLE001
        logger.error("Failed to load OpenWakeWord model %s: %s", onnx_path, exc, exc_info=True)
        _write_json_line(protocol_out, {"type": "error", "message": str(exc)})
        return 1

    return run_worker_loop(
        model,
        sd,
        stdin=sys.stdin,
        stdout=protocol_out,
        wake_word=wake_word,
        threshold=args.threshold,
        cooldown_s=args.cooldown,
        pre_gain=args.pre_gain,
        device=args.device,
    )


if __name__ == "__main__":
    raise SystemExit(main())

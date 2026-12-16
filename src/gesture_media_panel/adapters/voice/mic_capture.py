"""Microphone audio capture adapter using sounddevice with energy-based VAD."""

from __future__ import annotations

import logging
import math
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from typing import Any

import numpy as np

from gesture_media_panel.domain.voice_router import extract_numbana_wake_command
from gesture_media_panel.ports.voice import SpeechToTextPort

logger = logging.getLogger(__name__)

DEFAULT_SAMPLE_RATE_HZ: int = 16_000
DEFAULT_CHANNELS: int = 1
DEFAULT_FRAME_MS: int = 30
DEFAULT_PRE_ROLL_MS: int = 300
DEFAULT_RMS_THRESHOLD: float = 140.0
DEFAULT_PRE_GAIN: float = 1.8
MAX_ONSET_WAIT_MS: int = 3_500
DEFAULT_NUMBANA_SILENCE_MS: int = 450
DEFAULT_NUMBANA_MAX_BURST_MS: int = 4_000
DEFAULT_NUMBANA_MIN_SPEECH_MS: int = 180

_MAPPER_DEVICE_PREFIXES: tuple[str, ...] = (
    "microsoft sound mapper",
    "primary sound capture",
)

SoundDeviceLoader = Callable[[], Any | None]
OnWakeDetected = Callable[[str, float], None]
OnInlineCommand = Callable[[str, str], None]
_UNSET: Any = object()


def _default_sounddevice_loader() -> Any | None:
    """Import ``sounddevice`` lazily, returning None if unavailable."""
    try:
        import sounddevice  # noqa: PLC0415
    except Exception:
        return None
    return sounddevice


def apply_pcm16_pre_gain(pcm16: bytes, gain: float) -> bytes:
    """Multiply mono PCM16 samples by clamped gain [0.5..6.0] with safe int16 clipping."""
    sample_count = len(pcm16) // 2
    if sample_count == 0:
        return b""
    aligned = pcm16[: sample_count * 2]
    clamped_gain = max(0.5, min(6.0, float(gain)))
    if abs(clamped_gain - 1.0) < 1e-3:
        return aligned
    samples = np.frombuffer(aligned, dtype="<i2").astype(np.float64)
    scaled = np.clip(np.rint(samples * clamped_gain), -32768.0, 32767.0).astype("<i2")
    return scaled.tobytes()


def compute_pcm16_rms(frame: bytes) -> float:
    """Compute RMS amplitude on int16 scale (0..32768) for a PCM16 little-endian frame."""
    sample_count = len(frame) // 2
    if sample_count == 0:
        return 0.0
    samples = np.frombuffer(frame[: sample_count * 2], dtype="<i2").astype(np.float64)
    return float(np.sqrt(np.mean(samples * samples)))


def resample_pcm16_mono(
    pcm16: bytes,
    src_rate: int,
    dst_rate: int = DEFAULT_SAMPLE_RATE_HZ,
) -> bytes:
    """Resample mono little-endian PCM16 audio via anti-aliased linear interpolation."""
    sample_count = len(pcm16) // 2
    if sample_count == 0:
        return b""
    aligned = pcm16[: sample_count * 2]
    if src_rate <= 0 or dst_rate <= 0 or src_rate == dst_rate:
        return aligned

    samples = np.frombuffer(aligned, dtype="<i2").astype(np.float64)
    ratio = float(src_rate) / float(dst_rate)

    # Gentle edge-padded moving-average low-pass filter before >=2x downsampling.
    if ratio >= 2.0 and samples.size >= 2:
        kernel_size = min(samples.size, max(2, int(math.floor(ratio))))
        pad_left = kernel_size // 2
        pad_right = kernel_size - 1 - pad_left
        padded = np.pad(samples, (pad_left, pad_right), mode="edge")
        kernel = np.ones(kernel_size, dtype=np.float64) / float(kernel_size)
        samples = np.convolve(padded, kernel, mode="valid")

    target_len = max(1, int(round(samples.size * (float(dst_rate) / float(src_rate)))))
    if samples.size == 1:
        resampled = np.full(target_len, samples[0], dtype=np.float64)
    else:
        src_positions = np.arange(samples.size, dtype=np.float64)
        dst_positions = np.arange(target_len, dtype=np.float64) * ratio
        resampled = np.interp(dst_positions, src_positions, samples)

    clipped = np.clip(np.rint(resampled), -32768.0, 32767.0).astype("<i2")
    return clipped.tobytes()


def normalize_pcm16_gain(
    pcm16: bytes,
    *,
    target_peak: float = 0.75,
    max_gain: float = 6.0,
    min_rms: float = 120.0,
) -> bytes:
    """Gently boost quiet speech PCM16 audio toward ``target_peak`` without clipping."""
    sample_count = len(pcm16) // 2
    if sample_count == 0:
        return b""
    aligned = pcm16[: sample_count * 2]
    samples = np.frombuffer(aligned, dtype="<i2").astype(np.float64)

    rms = float(np.sqrt(np.mean(samples * samples)))
    if rms < min_rms:
        return aligned

    peak = float(np.max(np.abs(samples)))
    if peak <= 0.0:
        return aligned

    desired_peak = max(0.0, min(1.0, float(target_peak))) * 32767.0
    gain = desired_peak / peak
    if gain <= 1.0 or max_gain <= 1.0:
        return aligned

    applied_gain = min(gain, float(max_gain))
    scaled = np.clip(np.rint(samples * applied_gain), -32768.0, 32767.0).astype("<i2")
    return scaled.tobytes()


def _hostapi_priority(hostapi_name: str) -> int:
    lowered = hostapi_name.lower()
    if "wasapi" in lowered:
        return 4
    if "directsound" in lowered:
        return 3
    if "wdm-ks" in lowered:
        return 0
    if "mme" in lowered:
        return 2
    return 2


def _extract_default_input_index(sd: Any) -> int | None:
    try:
        default_obj = getattr(sd, "default", None)
        default_dev = getattr(default_obj, "device", None)
        if default_dev is None:
            return None
        candidate = default_dev if isinstance(default_dev, int) else default_dev[0]
        if candidate is None:
            return None
        idx = int(candidate)
        return idx if idx >= 0 else None
    except Exception:
        return None


def list_input_devices(sd_loader: SoundDeviceLoader | None = None) -> list[dict[str, Any]]:
    """Return a clean, deduplicated list of available input microphones."""
    loader = sd_loader or _default_sounddevice_loader
    try:
        sd = loader()
    except Exception:
        logger.debug("sounddevice loader failed while listing input devices", exc_info=True)
        return []
    if sd is None:
        return []

    try:
        raw_devices = sd.query_devices()
    except Exception:
        logger.debug("sounddevice.query_devices() failed", exc_info=True)
        return []

    device_list = [raw_devices] if isinstance(raw_devices, dict) else list(raw_devices)

    hostapi_names: list[str] = []
    try:
        raw_hostapis = sd.query_hostapis()
        if isinstance(raw_hostapis, dict):
            raw_hostapis = [raw_hostapis]
        hostapi_names = [str(api.get("name", "")).strip() for api in raw_hostapis]
    except Exception:
        hostapi_names = []

    default_input_idx = _extract_default_input_index(sd)

    deduped: list[dict[str, Any]] = []
    seen_index_by_key: dict[str, int] = {}
    seen_rank_by_key: dict[str, tuple[int, int, int]] = {}

    for seq_idx, dev in enumerate(device_list):
        if not isinstance(dev, dict):
            continue
        try:
            max_inputs = int(dev.get("max_input_channels", 0))
        except Exception:
            continue
        if max_inputs <= 0:
            continue

        name = str(dev.get("name", "")).strip()
        if not name:
            continue

        lowered_name = name.casefold()
        if any(lowered_name.startswith(prefix) for prefix in _MAPPER_DEVICE_PREFIXES):
            continue

        raw_index = dev.get("index", seq_idx)
        try:
            device_index = int(raw_index)
        except Exception:
            device_index = seq_idx

        raw_hostapi = dev.get("hostapi")
        if isinstance(raw_hostapi, str):
            hostapi_name = raw_hostapi.strip()
        elif isinstance(raw_hostapi, int) and 0 <= raw_hostapi < len(hostapi_names):
            hostapi_name = hostapi_names[raw_hostapi]
        else:
            hostapi_name = ""

        try:
            samplerate = int(round(float(dev.get("default_samplerate", DEFAULT_SAMPLE_RATE_HZ))))
        except Exception:
            samplerate = DEFAULT_SAMPLE_RATE_HZ
        if samplerate <= 0:
            samplerate = DEFAULT_SAMPLE_RATE_HZ

        is_default = default_input_idx is not None and device_index == default_input_idx
        entry: dict[str, Any] = {
            "id": str(device_index),
            "name": name,
            "hostapi": hostapi_name,
            "samplerate": samplerate,
            "is_default": is_default,
        }
        rank = (_hostapi_priority(hostapi_name), 1 if is_default else 0, -device_index)

        if lowered_name not in seen_index_by_key:
            seen_index_by_key[lowered_name] = len(deduped)
            seen_rank_by_key[lowered_name] = rank
            deduped.append(entry)
        else:
            existing_pos = seen_index_by_key[lowered_name]
            existing_default = bool(deduped[existing_pos]["is_default"])
            if rank > seen_rank_by_key[lowered_name]:
                entry["is_default"] = is_default or existing_default
                deduped[existing_pos] = entry
                seen_rank_by_key[lowered_name] = rank
            elif is_default and not existing_default:
                deduped[existing_pos]["is_default"] = True

    return deduped


def _normalize_device_spec(device: int | str | None) -> int | str | None:
    """Normalize a user-configured device identifier for ``sounddevice``."""
    if device is None:
        return None
    if isinstance(device, int):
        return device
    cleaned = str(device).strip()
    if not cleaned or cleaned.lower() == "default":
        return None
    if cleaned.isdigit():
        return int(cleaned)
    return cleaned


def extract_utterance_from_frames(
    frames: Iterable[bytes],
    *,
    frame_ms: int = DEFAULT_FRAME_MS,
    silence_timeout_ms: int = 800,
    max_capture_ms: int = 8000,
    rms_threshold: float = DEFAULT_RMS_THRESHOLD,
    pre_roll_ms: int = DEFAULT_PRE_ROLL_MS,
    adaptive_noise_floor: bool = False,
    pre_gain: float = 1.0,
    cancel_event: threading.Event | None = None,
) -> bytes:
    """Extract a single speech utterance from a stream of PCM16 frames using energy VAD.

    Applies ``pre_gain`` to each incoming frame BEFORE computing RMS/VAD so quiet laptop
    microphones trigger speech detection reliably. Waits up to ``min(max_capture_ms, 3500)``
    ms for speech onset while retaining a ``pre_roll_ms`` ring buffer. Once speech starts,
    records until ``silence_timeout_ms`` of consecutive silence, ``max_capture_ms`` elapsed,
    or ``cancel_event`` is set. Returns raw PCM16 bytes (or ``b""`` if no speech was detected
    or capture was cancelled).
    """
    if frame_ms <= 0 or max_capture_ms <= 0:
        return b""

    onset_wait_limit_ms = min(max_capture_ms, MAX_ONSET_WAIT_MS)
    pre_roll_capacity = max(0, pre_roll_ms // frame_ms)
    pre_roll: deque[bytes] = deque(maxlen=pre_roll_capacity) if pre_roll_capacity > 0 else deque()

    captured: list[bytes] = []
    speech_started = False
    elapsed_ms = 0
    consecutive_silence_ms = 0
    noise_floor: float | None = None

    for frame in frames:
        if cancel_event is not None and cancel_event.is_set():
            return b""
        if not frame:
            continue

        boosted_frame = apply_pcm16_pre_gain(frame, pre_gain)
        if not boosted_frame:
            continue

        elapsed_ms += frame_ms
        rms = compute_pcm16_rms(boosted_frame)
        effective_threshold = float(rms_threshold)
        if adaptive_noise_floor and noise_floor is not None:
            effective_threshold = max(effective_threshold, noise_floor * 2.0)

        is_speech = rms >= effective_threshold

        if not speech_started:
            if is_speech:
                speech_started = True
                if pre_roll_capacity > 0 and pre_roll:
                    captured.extend(pre_roll)
                    pre_roll.clear()
                captured.append(boosted_frame)
                consecutive_silence_ms = 0
            else:
                if adaptive_noise_floor:
                    noise_floor = rms if noise_floor is None else (0.85 * noise_floor + 0.15 * rms)
                if pre_roll_capacity > 0:
                    pre_roll.append(boosted_frame)
                if elapsed_ms >= onset_wait_limit_ms:
                    break
        else:
            captured.append(boosted_frame)
            if is_speech:
                consecutive_silence_ms = 0
            else:
                consecutive_silence_ms += frame_ms
                if consecutive_silence_ms >= silence_timeout_ms:
                    break

        if elapsed_ms >= max_capture_ms:
            break

    if cancel_event is not None and cancel_event.is_set():
        return b""
    if not speech_started or not captured:
        return b""
    return b"".join(captured)


class NullAudioCapture:
    """No-op fallback AudioCapturePort used when microphone capture is unavailable."""

    @property
    def is_running(self) -> bool:
        return False

    @property
    def is_available(self) -> bool:
        return False

    def start(self) -> None:
        return None

    def stop(self) -> None:
        return None

    def capture_utterance(
        self,
        *,
        silence_timeout_ms: int = 800,
        max_capture_ms: int = 8000,
    ) -> bytes:
        _ = (silence_timeout_ms, max_capture_ms)
        return b""

    def cancel_capture(self) -> None:
        return None

    def cancel(self) -> None:
        self.cancel_capture()

    def set_device(self, device: str | int | None) -> None:
        _ = device
        return None

    def configure(
        self,
        device: int | str | None = None,
        rms_threshold: float | None = None,
        pre_gain: float | None = None,
    ) -> None:
        _ = (device, rms_threshold, pre_gain)
        return None


class SoundDeviceAudioCapture:
    """AudioCapturePort implementation backed by ``sounddevice.RawInputStream``."""

    def __init__(
        self,
        *,
        sample_rate_hz: int = DEFAULT_SAMPLE_RATE_HZ,
        channels: int = DEFAULT_CHANNELS,
        frame_ms: int = DEFAULT_FRAME_MS,
        pre_roll_ms: int = DEFAULT_PRE_ROLL_MS,
        rms_threshold: float = DEFAULT_RMS_THRESHOLD,
        pre_gain: float = DEFAULT_PRE_GAIN,
        adaptive_noise_floor: bool = True,
        device: int | str | None = None,
        sd_loader: SoundDeviceLoader | None = None,
    ) -> None:
        self._sample_rate_hz = int(sample_rate_hz)
        self._channels = int(channels)
        self._frame_ms = int(frame_ms)
        self._pre_roll_ms = int(pre_roll_ms)
        self._rms_threshold = max(20.0, min(2000.0, float(rms_threshold)))
        self._pre_gain = max(0.5, min(6.0, float(pre_gain)))
        self._adaptive_noise_floor = bool(adaptive_noise_floor)
        self._device: int | str | None = _normalize_device_spec(device)
        self._sd_loader: SoundDeviceLoader = sd_loader or _default_sounddevice_loader
        self._lock = threading.Lock()
        self._running = False
        self._cancel_event = threading.Event()

    def _load_sounddevice(self) -> Any | None:
        try:
            return self._sd_loader()
        except Exception:
            logger.debug("sounddevice loader failed", exc_info=True)
            return None

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._running

    @property
    def is_available(self) -> bool:
        sd = self._load_sounddevice()
        if sd is None:
            return False
        try:
            devices = sd.query_devices()
        except Exception:
            logger.debug("sounddevice.query_devices() failed", exc_info=True)
            return False

        if isinstance(devices, dict):
            return int(devices.get("max_input_channels", 0)) > 0
        try:
            return any(int(dev.get("max_input_channels", 0)) > 0 for dev in devices)
        except Exception:
            return False

    def start(self) -> None:
        with self._lock:
            self._cancel_event.clear()
            self._running = True

    def stop(self) -> None:
        with self._lock:
            self._running = False
            self._cancel_event.set()

    def cancel_capture(self) -> None:
        self._cancel_event.set()

    def cancel(self) -> None:
        self.cancel_capture()

    @property
    def device(self) -> int | str | None:
        with self._lock:
            return self._device

    @property
    def rms_threshold(self) -> float:
        with self._lock:
            return self._rms_threshold

    @property
    def pre_gain(self) -> float:
        with self._lock:
            return self._pre_gain

    def set_device(self, device: str | int | None) -> None:
        """Hot-update the microphone device used for subsequent utterances."""
        with self._lock:
            self._device = _normalize_device_spec(device)

    def configure(
        self,
        device: int | str | None = None,
        rms_threshold: float | None = None,
        pre_gain: float | None = None,
    ) -> None:
        """Hot-update microphone device, VAD RMS threshold, and/or software pre-gain."""
        with self._lock:
            if device is not None:
                self._device = _normalize_device_spec(device)
            if rms_threshold is not None:
                self._rms_threshold = max(20.0, min(2000.0, float(rms_threshold)))
            if pre_gain is not None:
                self._pre_gain = max(0.5, min(6.0, float(pre_gain)))

    def _resolve_capture_samplerate(self, sd: Any, device: int | str | None) -> int:
        """Query the target input device's native sample rate, falling back to target rate."""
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
        return self._sample_rate_hz

    def _iter_stream_frames(self, stream: Any, samples_per_frame: int) -> Iterator[bytes]:
        while not self._cancel_event.is_set():
            data, _overflowed = stream.read(samples_per_frame)
            frame_bytes = bytes(data)
            if not frame_bytes:
                break
            yield frame_bytes

    def capture_utterance(
        self,
        *,
        silence_timeout_ms: int = 800,
        max_capture_ms: int = 8000,
    ) -> bytes:
        sd = self._load_sounddevice()
        if sd is None:
            return b""

        with self._lock:
            current_device = self._device
            current_rms_threshold = self._rms_threshold
            current_pre_gain = self._pre_gain

        capture_rate_hz = self._resolve_capture_samplerate(sd, current_device)
        samples_per_frame = max(1, (capture_rate_hz * self._frame_ms) // 1000)
        self._cancel_event.clear()

        try:
            with sd.RawInputStream(
                samplerate=capture_rate_hz,
                blocksize=samples_per_frame,
                channels=self._channels,
                dtype="int16",
                device=current_device,
            ) as stream:
                raw_pcm = extract_utterance_from_frames(
                    self._iter_stream_frames(stream, samples_per_frame),
                    frame_ms=self._frame_ms,
                    silence_timeout_ms=silence_timeout_ms,
                    max_capture_ms=max_capture_ms,
                    rms_threshold=current_rms_threshold,
                    pre_roll_ms=self._pre_roll_ms,
                    adaptive_noise_floor=self._adaptive_noise_floor,
                    pre_gain=current_pre_gain,
                    cancel_event=self._cancel_event,
                )
        except Exception:
            logger.warning("Microphone capture failed; returning empty utterance.", exc_info=True)
            return b""

        if not raw_pcm:
            return b""

        if capture_rate_hz != self._sample_rate_hz:
            raw_pcm = resample_pcm16_mono(raw_pcm, capture_rate_hz, self._sample_rate_hz)

        return normalize_pcm16_gain(raw_pcm)


class ContinuousNumbanaListener:
    """Single-stream continuous VAD + STT wake listener for zero dead-zone ``Numbana`` wake.

    Implements ``WakeWordListenerPort`` plus an optional ``on_inline_command(command, full_text)``
    callback so one-breath utterances like ``"Numbana, abrí Spotify y bajá el volumen"`` execute
    immediately without closing/reopening the microphone stream.
    """

    def __init__(
        self,
        *,
        stt: SpeechToTextPort,
        assistant_name: str = "Numbana",
        language: str = "es",
        on_inline_command: OnInlineCommand | None = None,
        on_command: OnInlineCommand | None = None,
        sample_rate_hz: int = DEFAULT_SAMPLE_RATE_HZ,
        channels: int = DEFAULT_CHANNELS,
        frame_ms: int = DEFAULT_FRAME_MS,
        pre_roll_ms: int = DEFAULT_PRE_ROLL_MS,
        silence_timeout_ms: int = DEFAULT_NUMBANA_SILENCE_MS,
        max_burst_ms: int = DEFAULT_NUMBANA_MAX_BURST_MS,
        min_speech_ms: int = DEFAULT_NUMBANA_MIN_SPEECH_MS,
        rms_threshold: float = DEFAULT_RMS_THRESHOLD,
        pre_gain: float = DEFAULT_PRE_GAIN,
        adaptive_noise_floor: bool = True,
        device: int | str | None = None,
        sd_loader: SoundDeviceLoader | None = None,
    ) -> None:
        self._stt = stt
        self._assistant_name = str(assistant_name or "Numbana").strip() or "Numbana"
        self._language = str(language or "es").strip() or "es"
        self._on_inline_command: OnInlineCommand | None = on_inline_command or on_command
        self._sample_rate_hz = int(sample_rate_hz)
        self._channels = int(channels)
        self._frame_ms = max(10, int(frame_ms))
        self._pre_roll_ms = max(0, int(pre_roll_ms))
        self._silence_timeout_ms = max(150, int(silence_timeout_ms))
        self._max_burst_ms = max(1000, int(max_burst_ms))
        self._min_speech_ms = max(self._frame_ms, int(min_speech_ms))
        self._rms_threshold = max(20.0, min(2000.0, float(rms_threshold)))
        self._pre_gain = max(0.5, min(6.0, float(pre_gain)))
        self._adaptive_noise_floor = bool(adaptive_noise_floor)
        self._device: int | str | None = _normalize_device_spec(device)
        self._sd_loader: SoundDeviceLoader = sd_loader or _default_sounddevice_loader

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._paused_event = threading.Event()
        self._resume_signal = threading.Event()
        self._resume_signal.set()
        self._stream_closed_event = threading.Event()
        self._stream_closed_event.set()

        self._running: bool = False
        self._thread: threading.Thread | None = None
        self._active_stream: Any | None = None
        self._on_detected: OnWakeDetected | None = None

    def _load_sounddevice(self) -> Any | None:
        try:
            return self._sd_loader()
        except Exception:
            logger.debug("sounddevice loader failed in ContinuousNumbanaListener.", exc_info=True)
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

    @property
    def assistant_name(self) -> str:
        with self._lock:
            return self._assistant_name

    @property
    def is_available(self) -> bool:
        sd = self._load_sounddevice()
        if sd is None or not self._has_input_device(sd):
            return False
        return bool(getattr(self._stt, "is_available", True))

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._running and self._thread is not None and self._thread.is_alive()

    @property
    def is_paused(self) -> bool:
        return self._paused_event.is_set()

    def set_on_inline_command(self, callback: OnInlineCommand | None) -> None:
        with self._lock:
            self._on_inline_command = callback

    def configure(
        self,
        *,
        assistant_name: Any = _UNSET,
        language: Any = _UNSET,
        device: Any = _UNSET,
        rms_threshold: Any = _UNSET,
        pre_gain: Any = _UNSET,
        silence_timeout_ms: Any = _UNSET,
    ) -> None:
        """Hot-update Numbana continuous listener settings (restarts stream if device changed)."""
        needs_restart = False
        with self._lock:
            was_running = self.is_running
            on_detected = self._on_detected

            if assistant_name is not _UNSET and assistant_name is not None:
                cleaned = str(assistant_name).strip()
                if cleaned:
                    self._assistant_name = cleaned
            if language is not _UNSET and language is not None:
                cleaned_lang = str(language).strip()
                if cleaned_lang:
                    self._language = cleaned_lang
            if rms_threshold is not _UNSET and rms_threshold is not None:
                self._rms_threshold = max(20.0, min(2000.0, float(rms_threshold)))
            if pre_gain is not _UNSET and pre_gain is not None:
                self._pre_gain = max(0.5, min(6.0, float(pre_gain)))
            if silence_timeout_ms is not _UNSET and silence_timeout_ms is not None:
                self._silence_timeout_ms = max(150, int(silence_timeout_ms))
            if device is not _UNSET:
                normalized_dev = _normalize_device_spec(device)
                if normalized_dev != self._device:
                    self._device = normalized_dev
                    needs_restart = True

        if was_running and needs_restart and on_detected is not None:
            self.stop()
            self.start(on_detected)

    def reconfigure(
        self,
        *,
        wake_word: Any = _UNSET,
        threshold: Any = _UNSET,
        device: Any = _UNSET,
        assistant_name: Any = _UNSET,
        rms_threshold: Any = _UNSET,
        pre_gain: Any = _UNSET,
    ) -> None:
        """Compatibility alias matching ``OpenWakeWordListener.reconfigure``."""
        _ = (wake_word, threshold)
        self.configure(
            assistant_name=assistant_name,
            device=device,
            rms_threshold=rms_threshold,
            pre_gain=pre_gain,
        )

    def start(
        self,
        on_detected: OnWakeDetected,
        on_inline_command: OnInlineCommand | None = None,
    ) -> bool:
        with self._lock:
            if self.is_running:
                self.stop()

            sd = self._load_sounddevice()
            if sd is None or not self._has_input_device(sd):
                logger.info("ContinuousNumbanaListener cannot start: microphone unavailable.")
                return False

            if not getattr(self._stt, "is_available", True):
                logger.info("ContinuousNumbanaListener cannot start: STT unavailable.")
                return False

            self._on_detected = on_detected
            if on_inline_command is not None:
                self._on_inline_command = on_inline_command
            self._stop_event.clear()
            self._paused_event.clear()
            self._resume_signal.set()
            self._stream_closed_event.clear()
            self._running = True

            ready_event = threading.Event()
            thread = threading.Thread(
                target=self._listen_loop,
                args=(sd, on_detected, ready_event),
                name="ContinuousNumbanaListener",
                daemon=True,
            )
            self._thread = thread
            thread.start()

        ready_event.wait(timeout=2.0)
        return self.is_running

    def stop(self) -> None:
        with self._lock:
            thread = self._thread
            stream = self._active_stream
            self._stop_event.set()
            self._paused_event.clear()
            self._resume_signal.set()

        if stream is not None:
            self._abort_stream_safely(stream)

        if thread is not None and thread is not threading.current_thread() and thread.is_alive():
            thread.join(timeout=2.0)

        with self._lock:
            self._running = False
            self._thread = None
            self._active_stream = None
            self._stream_closed_event.set()

    def pause(self) -> None:
        """Pause mic listening cleanly (e.g. while Numbana speaks TTS or captures follow-up)."""
        self._paused_event.set()
        self._resume_signal.clear()

        if threading.current_thread() is self._thread:
            return

        if not self._stream_closed_event.wait(timeout=0.35):
            with self._lock:
                stream = self._active_stream
            if stream is not None:
                self._abort_stream_safely(stream)
            self._stream_closed_event.wait(timeout=0.5)

    def resume(self) -> None:
        """Resume continuous listening and reopen the single audio stream."""
        self._paused_event.clear()
        self._resume_signal.set()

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
        return self._sample_rate_hz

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

    def _handle_speech_burst(
        self,
        raw_pcm: bytes,
        capture_rate_hz: int,
        on_detected: OnWakeDetected,
    ) -> None:
        if not raw_pcm or self._stop_event.is_set() or self._paused_event.is_set():
            return

        pcm_16k = (
            resample_pcm16_mono(raw_pcm, capture_rate_hz, self._sample_rate_hz)
            if capture_rate_hz != self._sample_rate_hz
            else raw_pcm
        )
        pcm_16k = normalize_pcm16_gain(pcm_16k)
        if not pcm_16k:
            return

        with self._lock:
            language = self._language
            assistant_name = self._assistant_name
            on_inline = self._on_inline_command

        try:
            result = self._stt.transcribe(
                pcm_16k,
                sample_rate_hz=self._sample_rate_hz,
                language=language,
            )
        except Exception:
            logger.debug("ContinuousNumbanaListener STT transcribe failed.", exc_info=True)
            return

        if self._stop_event.is_set() or self._paused_event.is_set():
            return

        transcript = str(getattr(result, "text", "") or "").strip()
        if not transcript:
            return

        matched, remainder = extract_numbana_wake_command(
            transcript,
            assistant_name=assistant_name,
        )
        if not matched:
            return

        if remainder:
            if on_inline is not None:
                try:
                    on_inline(remainder, transcript)
                except Exception:
                    logger.exception("Error inside ContinuousNumbanaListener inline callback.")
                return
            # Fallback if no inline handler was registered: notify wake detection
            try:
                on_detected(assistant_name, 1.0)
            except Exception:
                logger.exception("Error inside ContinuousNumbanaListener detected callback.")
            return

        try:
            on_detected(assistant_name, 1.0)
        except Exception:
            logger.exception("Error inside ContinuousNumbanaListener detected callback.")

    def _listen_loop(
        self,
        sd: Any,
        on_detected: OnWakeDetected,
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
                samples_per_frame = max(1, (capture_rate_hz * self._frame_ms) // 1000)
                pre_roll_capacity = max(0, self._pre_roll_ms // self._frame_ms)
                pre_roll: deque[bytes] = (
                    deque(maxlen=pre_roll_capacity) if pre_roll_capacity > 0 else deque()
                )
                burst_frames: list[bytes] = []
                in_speech = False
                speech_ms = 0
                burst_ms = 0
                silence_ms = 0
                noise_floor: float | None = None

                self._stream_closed_event.clear()
                try:
                    stream = sd.RawInputStream(
                        samplerate=capture_rate_hz,
                        blocksize=samples_per_frame,
                        channels=self._channels,
                        dtype="int16",
                        device=current_device,
                    )
                    with self._lock:
                        self._active_stream = stream

                    with stream:
                        ready_event.set()
                        while not self._stop_event.is_set() and not self._paused_event.is_set():
                            try:
                                data, _overflowed = stream.read(samples_per_frame)
                            except Exception:
                                if self._stop_event.is_set() or self._paused_event.is_set():
                                    break
                                logger.warning(
                                    "ContinuousNumbanaListener read error; reopening.",
                                    exc_info=True,
                                )
                                break

                            if self._stop_event.is_set() or self._paused_event.is_set():
                                break

                            raw_bytes = bytes(data)
                            if not raw_bytes:
                                if self._stop_event.is_set() or self._paused_event.is_set():
                                    break
                                time.sleep(0.005)
                                continue

                            with self._lock:
                                current_pre_gain = self._pre_gain
                                current_rms_thresh = self._rms_threshold
                                current_silence_ms = self._silence_timeout_ms

                            boosted = apply_pcm16_pre_gain(raw_bytes, current_pre_gain)
                            if not boosted:
                                continue

                            rms = compute_pcm16_rms(boosted)
                            effective_threshold = current_rms_thresh
                            if self._adaptive_noise_floor and noise_floor is not None:
                                effective_threshold = max(effective_threshold, noise_floor * 2.0)

                            is_speech = rms >= effective_threshold
                            if not in_speech:
                                if is_speech:
                                    in_speech = True
                                    burst_frames = list(pre_roll)
                                    pre_roll.clear()
                                    burst_frames.append(boosted)
                                    speech_ms = self._frame_ms
                                    burst_ms = self._frame_ms
                                    silence_ms = 0
                                else:
                                    if self._adaptive_noise_floor:
                                        noise_floor = (
                                            rms
                                            if noise_floor is None
                                            else (0.85 * noise_floor + 0.15 * rms)
                                        )
                                    if pre_roll_capacity > 0:
                                        pre_roll.append(boosted)
                            else:
                                burst_frames.append(boosted)
                                burst_ms += self._frame_ms
                                if is_speech:
                                    speech_ms += self._frame_ms
                                    silence_ms = 0
                                else:
                                    silence_ms += self._frame_ms

                                if (
                                    silence_ms >= current_silence_ms
                                    or burst_ms >= self._max_burst_ms
                                ):
                                    completed_pcm = b"".join(burst_frames)
                                    completed_speech_ms = speech_ms
                                    burst_frames = []
                                    in_speech = False
                                    speech_ms = 0
                                    burst_ms = 0
                                    silence_ms = 0
                                    if completed_speech_ms >= self._min_speech_ms:
                                        self._handle_speech_burst(
                                            completed_pcm,
                                            capture_rate_hz,
                                            on_detected,
                                        )
                except Exception:
                    ready_event.set()
                    if not self._stop_event.is_set() and not self._paused_event.is_set():
                        logger.warning(
                            "Failed to open ContinuousNumbanaListener stream; retrying briefly.",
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


def create_audio_capture(
    *,
    sample_rate_hz: int = DEFAULT_SAMPLE_RATE_HZ,
    channels: int = DEFAULT_CHANNELS,
    frame_ms: int = DEFAULT_FRAME_MS,
    pre_roll_ms: int = DEFAULT_PRE_ROLL_MS,
    rms_threshold: float = DEFAULT_RMS_THRESHOLD,
    pre_gain: float = DEFAULT_PRE_GAIN,
    adaptive_noise_floor: bool = True,
    device: int | str | None = None,
    sd_loader: SoundDeviceLoader | None = None,
) -> SoundDeviceAudioCapture | NullAudioCapture:
    """Create a ``SoundDeviceAudioCapture`` if available, else ``NullAudioCapture``."""
    capture = SoundDeviceAudioCapture(
        sample_rate_hz=sample_rate_hz,
        channels=channels,
        frame_ms=frame_ms,
        pre_roll_ms=pre_roll_ms,
        rms_threshold=rms_threshold,
        pre_gain=pre_gain,
        adaptive_noise_floor=adaptive_noise_floor,
        device=device,
        sd_loader=sd_loader,
    )
    if capture.is_available:
        return capture
    logger.info("Audio input unavailable; falling back to NullAudioCapture.")
    return NullAudioCapture()

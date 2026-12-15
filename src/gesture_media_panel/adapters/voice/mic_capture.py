"""Microphone audio capture adapter using sounddevice with energy-based VAD."""

from __future__ import annotations

import logging
import math
import threading
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)

DEFAULT_SAMPLE_RATE_HZ: int = 16_000
DEFAULT_CHANNELS: int = 1
DEFAULT_FRAME_MS: int = 30
DEFAULT_PRE_ROLL_MS: int = 300
DEFAULT_RMS_THRESHOLD: float = 350.0
MAX_ONSET_WAIT_MS: int = 3_500

_MAPPER_DEVICE_PREFIXES: tuple[str, ...] = (
    "microsoft sound mapper",
    "primary sound capture",
)

SoundDeviceLoader = Callable[[], Any | None]


def _default_sounddevice_loader() -> Any | None:
    """Import ``sounddevice`` lazily, returning None if unavailable."""
    try:
        import sounddevice  # noqa: PLC0415
    except Exception:
        return None
    return sounddevice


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
    cancel_event: threading.Event | None = None,
) -> bytes:
    """Extract a single speech utterance from a stream of PCM16 frames using energy VAD.

    Waits up to ``min(max_capture_ms, 3500)`` ms for speech onset while retaining a
    ``pre_roll_ms`` ring buffer. Once speech starts, records until ``silence_timeout_ms``
    of consecutive silence, ``max_capture_ms`` elapsed, or ``cancel_event`` is set.
    Returns raw PCM16 bytes (or ``b""`` if no speech was detected or capture was cancelled).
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

        elapsed_ms += frame_ms
        rms = compute_pcm16_rms(frame)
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
                captured.append(frame)
                consecutive_silence_ms = 0
            else:
                if adaptive_noise_floor:
                    noise_floor = rms if noise_floor is None else (0.85 * noise_floor + 0.15 * rms)
                if pre_roll_capacity > 0:
                    pre_roll.append(frame)
                if elapsed_ms >= onset_wait_limit_ms:
                    break
        else:
            captured.append(frame)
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
        adaptive_noise_floor: bool = True,
        device: int | str | None = None,
        sd_loader: SoundDeviceLoader | None = None,
    ) -> None:
        self._sample_rate_hz = int(sample_rate_hz)
        self._channels = int(channels)
        self._frame_ms = int(frame_ms)
        self._pre_roll_ms = int(pre_roll_ms)
        self._rms_threshold = float(rms_threshold)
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

    def set_device(self, device: str | int | None) -> None:
        """Hot-update the microphone device used for subsequent utterances."""
        with self._lock:
            self._device = _normalize_device_spec(device)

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
                    rms_threshold=self._rms_threshold,
                    pre_roll_ms=self._pre_roll_ms,
                    adaptive_noise_floor=self._adaptive_noise_floor,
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


def create_audio_capture(
    *,
    sample_rate_hz: int = DEFAULT_SAMPLE_RATE_HZ,
    channels: int = DEFAULT_CHANNELS,
    frame_ms: int = DEFAULT_FRAME_MS,
    pre_roll_ms: int = DEFAULT_PRE_ROLL_MS,
    rms_threshold: float = DEFAULT_RMS_THRESHOLD,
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
        adaptive_noise_floor=adaptive_noise_floor,
        device=device,
        sd_loader=sd_loader,
    )
    if capture.is_available:
        return capture
    logger.info("Audio input unavailable; falling back to NullAudioCapture.")
    return NullAudioCapture()

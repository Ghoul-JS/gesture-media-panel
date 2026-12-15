"""Non-blocking Windows audio chimes backed by stdlib ``winsound.Beep``."""

from __future__ import annotations

import logging
import sys
import threading
import time
from collections.abc import Callable, Sequence

logger = logging.getLogger(__name__)

BeepFn = Callable[[int, int], object]
SleepFn = Callable[[float], object]
ToneSpec = tuple[int, int, int]  # (frequency_hz, duration_ms, pause_after_ms)

MIN_BEEP_HZ: int = 37
MAX_BEEP_HZ: int = 32_767

LISTEN_TONES: tuple[ToneSpec, ...] = (
    (660, 55, 15),
    (880, 65, 0),
)
SUCCESS_TONES: tuple[ToneSpec, ...] = ((880, 50, 0),)
CONFIRM_TONES: tuple[ToneSpec, ...] = (
    (520, 70, 50),
    (520, 70, 0),
)
ERROR_TONES: tuple[ToneSpec, ...] = ((330, 90, 0),)
TIMER_TONES: tuple[ToneSpec, ...] = (
    (784, 90, 40),
    (988, 90, 40),
    (1175, 140, 0),
)

_playback_lock = threading.Lock()
_chimes_enabled_lock = threading.Lock()
_chimes_enabled: bool = True


def _default_beep_fn() -> BeepFn | None:
    """Resolve ``winsound.Beep`` lazily on Windows, returning None elsewhere."""
    if sys.platform != "win32":
        return None
    try:
        import winsound  # noqa: PLC0415
    except Exception:
        return None
    return winsound.Beep


def set_chimes_enabled(enabled: bool) -> None:
    """Globally enable or disable module-level chime playback."""
    global _chimes_enabled
    with _chimes_enabled_lock:
        _chimes_enabled = bool(enabled)


def are_chimes_enabled() -> bool:
    """Return whether module-level chimes are currently enabled."""
    with _chimes_enabled_lock:
        return _chimes_enabled


def _clamp_frequency(freq_hz: int) -> int:
    return max(MIN_BEEP_HZ, min(MAX_BEEP_HZ, int(freq_hz)))


def _clamp_duration(duration_ms: int) -> int:
    return max(1, int(duration_ms))


def _play_sequence_async(
    tones: Sequence[ToneSpec],
    *,
    enabled: bool = True,
    beep_fn: BeepFn | None = None,
    sleep_fn: SleepFn | None = None,
    lock: threading.Lock | None = None,
    name: str = "VoiceChime",
) -> threading.Thread | None:
    """Spawn a tiny daemon thread to play ``tones`` without blocking the caller."""
    if not enabled or not tones:
        return None

    resolved_beep = beep_fn if beep_fn is not None else _default_beep_fn()
    if resolved_beep is None:
        return None

    resolved_sleep: SleepFn = sleep_fn or time.sleep
    resolved_lock = lock if lock is not None else _playback_lock
    tone_tuple = tuple(tones)

    def _worker() -> None:
        with resolved_lock:
            for freq_hz, duration_ms, pause_after_ms in tone_tuple:
                try:
                    resolved_beep(_clamp_frequency(freq_hz), _clamp_duration(duration_ms))
                except Exception:
                    logger.debug("Chime beep failed safely.", exc_info=True)
                    return
                if pause_after_ms > 0:
                    try:
                        resolved_sleep(pause_after_ms / 1000.0)
                    except Exception:
                        logger.debug("Chime pause interrupted.", exc_info=True)
                        return

    thread = threading.Thread(target=_worker, name=name, daemon=True)
    thread.start()
    return thread


class ChimePlayer:
    """Configurable non-blocking chime player with an ``enabled`` toggle."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        beep_fn: BeepFn | None = None,
        sleep_fn: SleepFn | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._enabled = bool(enabled)
        self._beep_fn = beep_fn
        self._sleep_fn = sleep_fn

    @property
    def enabled(self) -> bool:
        return self._enabled

    @enabled.setter
    def enabled(self, value: bool) -> None:
        self._enabled = bool(value)

    def play_listen_chime(self) -> threading.Thread | None:
        return _play_sequence_async(
            LISTEN_TONES,
            enabled=self._enabled,
            beep_fn=self._beep_fn,
            sleep_fn=self._sleep_fn,
            lock=self._lock,
            name="ChimeListen",
        )

    def play_success_chime(self) -> threading.Thread | None:
        return _play_sequence_async(
            SUCCESS_TONES,
            enabled=self._enabled,
            beep_fn=self._beep_fn,
            sleep_fn=self._sleep_fn,
            lock=self._lock,
            name="ChimeSuccess",
        )

    def play_confirm_chime(self) -> threading.Thread | None:
        return _play_sequence_async(
            CONFIRM_TONES,
            enabled=self._enabled,
            beep_fn=self._beep_fn,
            sleep_fn=self._sleep_fn,
            lock=self._lock,
            name="ChimeConfirm",
        )

    def play_error_chime(self) -> threading.Thread | None:
        return _play_sequence_async(
            ERROR_TONES,
            enabled=self._enabled,
            beep_fn=self._beep_fn,
            sleep_fn=self._sleep_fn,
            lock=self._lock,
            name="ChimeError",
        )

    def play_timer_chime(self) -> threading.Thread | None:
        return _play_sequence_async(
            TIMER_TONES,
            enabled=self._enabled,
            beep_fn=self._beep_fn,
            sleep_fn=self._sleep_fn,
            lock=self._lock,
            name="ChimeTimer",
        )

    def play_listen(self) -> threading.Thread | None:
        return self.play_listen_chime()

    def play_success(self) -> threading.Thread | None:
        return self.play_success_chime()

    def play_confirm(self) -> threading.Thread | None:
        return self.play_confirm_chime()

    def play_error(self) -> threading.Thread | None:
        return self.play_error_chime()

    def play_timer(self) -> threading.Thread | None:
        return self.play_timer_chime()


def play_listen_chime(
    *,
    enabled: bool = True,
    beep_fn: BeepFn | None = None,
    sleep_fn: SleepFn | None = None,
) -> threading.Thread | None:
    """Play rising crisp 2-tone cue (660 Hz 55 ms -> 880 Hz 65 ms)."""
    return _play_sequence_async(
        LISTEN_TONES,
        enabled=bool(enabled) and are_chimes_enabled(),
        beep_fn=beep_fn,
        sleep_fn=sleep_fn,
        name="ChimeListen",
    )


def play_success_chime(
    *,
    enabled: bool = True,
    beep_fn: BeepFn | None = None,
    sleep_fn: SleepFn | None = None,
) -> threading.Thread | None:
    """Play gentle confirmation cue (880 Hz 50 ms)."""
    return _play_sequence_async(
        SUCCESS_TONES,
        enabled=bool(enabled) and are_chimes_enabled(),
        beep_fn=beep_fn,
        sleep_fn=sleep_fn,
        name="ChimeSuccess",
    )


def play_confirm_chime(
    *,
    enabled: bool = True,
    beep_fn: BeepFn | None = None,
    sleep_fn: SleepFn | None = None,
) -> threading.Thread | None:
    """Play double alert cue (520 Hz 70 ms -> 520 Hz 70 ms)."""
    return _play_sequence_async(
        CONFIRM_TONES,
        enabled=bool(enabled) and are_chimes_enabled(),
        beep_fn=beep_fn,
        sleep_fn=sleep_fn,
        name="ChimeConfirm",
    )


def play_error_chime(
    *,
    enabled: bool = True,
    beep_fn: BeepFn | None = None,
    sleep_fn: SleepFn | None = None,
) -> threading.Thread | None:
    """Play low error cue (330 Hz 90 ms)."""
    return _play_sequence_async(
        ERROR_TONES,
        enabled=bool(enabled) and are_chimes_enabled(),
        beep_fn=beep_fn,
        sleep_fn=sleep_fn,
        name="ChimeError",
    )


def play_timer_chime(
    *,
    enabled: bool = True,
    beep_fn: BeepFn | None = None,
    sleep_fn: SleepFn | None = None,
) -> threading.Thread | None:
    """Play 3-note timer completion melody."""
    return _play_sequence_async(
        TIMER_TONES,
        enabled=bool(enabled) and are_chimes_enabled(),
        beep_fn=beep_fn,
        sleep_fn=sleep_fn,
        name="ChimeTimer",
    )

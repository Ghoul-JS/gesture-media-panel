"""Optional Windows SMTC Now Playing provider with silent Null fallback (WIN-REQ-08)."""

from __future__ import annotations

import asyncio
import datetime
import importlib
import inspect
import logging
import math
import re
import threading
import time
from collections.abc import Callable, Coroutine
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from gesture_media_panel.domain.events import SeekScrubPhase
from gesture_media_panel.domain.models import MediaCommand, NowPlayingTrack

logger = logging.getLogger(__name__)

DEFAULT_SMTC_CACHE_TTL_S: float = 1.5
DEFAULT_SMTC_TIMEOUT_S: float = 1.0
DEFAULT_SMTC_SEEK_TIMEOUT_S: float = 0.25
_TICKS_PER_SECOND: int = 10_000_000

UNAVAILABLE_TRACK = NowPlayingTrack(
    title="",
    artist="",
    app_id="",
    playback_status="UNKNOWN",
    available=False,
)

# Windows.Media.Control.GlobalSystemMediaTransportControlsSessionPlaybackStatus
_PLAYBACK_STATUS_INT_MAP: dict[int, str] = {
    0: "STOPPED",  # Closed
    1: "STOPPED",  # Opened
    2: "UNKNOWN",  # Changing
    3: "STOPPED",  # Stopped
    4: "PLAYING",  # Playing
    5: "PAUSED",  # Paused
}

_SMTC_SUPPORTED_COMMANDS: frozenset[MediaCommand] = frozenset(
    {
        MediaCommand.PLAY_PAUSE,
        MediaCommand.NEXT_TRACK,
        MediaCommand.PREV_TRACK,
    }
)

_BROWSER_APP_SUBSTRINGS: tuple[str, ...] = (
    "opera",
    "chrome",
    "chromium",
    "msedge",
    "edge",
    "brave",
    "vivaldi",
    "firefox",
    "waterfox",
)

_BROWSER_APP_EXACT_TOKENS: frozenset[str] = frozenset(
    {
        "arc",
        "arcbrowser",
        "zen",
        "zenbrowser",
    }
)

_TARGET_APP_ALIASES: dict[str, tuple[str, ...]] = {
    "msedge": ("edge",),
    "edge": ("msedge",),
    "operagx": ("opera",),
    "opera": ("operagx",),
}


def is_browser_app_id(app_id: str) -> bool:
    """Return True if a Windows AUMID or process name matches a known web browser."""
    raw = (app_id or "").strip().lower()
    if not raw:
        return False
    if raw.endswith(".exe"):
        raw = raw[:-4]
    norm = re.sub(r"[^a-z0-9]+", "", raw)
    if not norm:
        return False
    if any(browser in norm for browser in _BROWSER_APP_SUBSTRINGS):
        return True
    tokens = [tok for tok in re.split(r"[^a-z0-9]+", raw) if tok]
    return any(tok in _BROWSER_APP_EXACT_TOKENS for tok in tokens)


def _session_matches_target(aumid: str, target_app: str) -> bool:
    """Return True if an SMTC session AUMID matches the requested target_app."""
    raw_target = (target_app or "").strip().lower()
    if raw_target.endswith(".exe"):
        raw_target = raw_target[:-4]
    stem = re.sub(r"[^a-z0-9]+", "", raw_target)
    if not stem:
        return False

    norm_aumid = re.sub(r"[^a-z0-9]+", "", (aumid or "").lower())
    if not norm_aumid:
        return False

    candidates = (stem, *_TARGET_APP_ALIASES.get(stem, ()))
    return any(candidate in norm_aumid for candidate in candidates)


def _select_session(manager: Any, target_app: str = "master") -> Any | None:
    """Select the SMTC session for ``target_app``, or None when an explicit target is absent."""
    if manager is None:
        return None

    normalized_target = (target_app or "").strip().lower()
    if normalized_target in ("", "master"):
        return manager.get_current_session()

    sessions: list[Any] = []
    get_sessions = getattr(manager, "get_sessions", None)
    if callable(get_sessions):
        raw_sessions = get_sessions()
        if raw_sessions is not None:
            sessions = list(raw_sessions)
    else:
        current = manager.get_current_session()
        if current is not None:
            sessions = [current]

    matches: list[Any] = []
    for session in sessions:
        if session is None:
            continue
        aumid = str(getattr(session, "source_app_user_model_id", "") or "")
        if _session_matches_target(aumid, target_app):
            matches.append(session)

    if not matches:
        return None

    if len(matches) == 1:
        return matches[0]

    for session in matches:
        try:
            playback_info = session.get_playback_info()
            raw_status = (
                getattr(playback_info, "playback_status", None)
                if playback_info is not None
                else None
            )
            if map_smtc_playback_status(raw_status) == "PLAYING":
                return session
        except Exception:  # noqa: BLE001
            continue

    return matches[0]


def map_smtc_playback_status(raw_status: Any) -> str:
    """Normalize a WinRT SMTC playback status value to PLAYING | PAUSED | STOPPED | UNKNOWN."""
    if raw_status is None:
        return "UNKNOWN"
    if isinstance(raw_status, int) and not isinstance(raw_status, bool):
        return _PLAYBACK_STATUS_INT_MAP.get(raw_status, "UNKNOWN")
    name = getattr(raw_status, "name", None)
    if isinstance(name, str):
        upper = name.strip().upper()
        if upper in ("PLAYING", "PAUSED", "STOPPED"):
            return upper
        if upper in ("CLOSED", "OPENED"):
            return "STOPPED"
        return "UNKNOWN"
    try:
        return _PLAYBACK_STATUS_INT_MAP.get(int(raw_status), "UNKNOWN")
    except (TypeError, ValueError):
        upper = str(raw_status).strip().upper()
        if upper in ("PLAYING", "PAUSED", "STOPPED"):
            return upper
        return "UNKNOWN"


def _default_winrt_loader() -> Any:
    importlib.import_module("winrt.windows.foundation")
    importlib.import_module("winrt.windows.foundation.collections")
    return importlib.import_module("winrt.windows.media.control")


def _run_coroutine_sync(coro: Coroutine[Any, Any, Any], timeout_s: float) -> Any:
    """Execute a WinRT/asyncio coroutine safely from sync code or inside an active loop."""

    async def _with_timeout() -> Any:
        return await asyncio.wait_for(coro, timeout=timeout_s)

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(_with_timeout())

    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="WinSMTC") as pool:
        future = pool.submit(asyncio.run, _with_timeout())
        return future.result(timeout=timeout_s + 0.5)


async def _await_if_needed(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _timespan_to_ticks(value: Any) -> int | None:
    """Convert a WinRT TimeSpan (timedelta, .duration struct, or int ticks) to 100-ns ticks."""
    if value is None:
        return None
    if isinstance(value, datetime.timedelta):
        return int(round(value.total_seconds() * _TICKS_PER_SECOND))
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    duration = getattr(value, "duration", None)
    if isinstance(duration, int) and not isinstance(duration, bool):
        return int(duration)
    return None


class NullNowPlayingProvider:
    """Silent no-op NowPlayingProvider / SeekController / MediaController fallback."""

    @property
    def is_available(self) -> bool:
        return False

    def get_now_playing(self) -> NowPlayingTrack:
        return UNAVAILABLE_TRACK

    def get_active_session_app_id(self, *, timeout_s: float | None = None) -> str | None:
        del timeout_s
        return None

    def supports(self, command: MediaCommand) -> bool:
        del command
        return False

    def send_command(self, command: MediaCommand, *, target_app: str = "master") -> bool:
        del command, target_app
        return False

    def seek_relative(self, delta_seconds: float, *, target_app: str = "master") -> bool:
        del delta_seconds, target_app
        return False

    def read_seek_anchor(
        self,
        timeout_s: float | None = None,
        *,
        target_app: str = "master",
    ) -> tuple[int, int, int] | None:
        del timeout_s, target_app
        return None

    def seek_absolute_ticks(
        self,
        target_ticks: int,
        timeout_s: float | None = None,
        *,
        target_app: str = "master",
    ) -> bool:
        del target_ticks, timeout_s, target_app
        return False


class WinSMTCProvider:
    """Optional Windows SMTC adapter using winrt-Windows.Media.Control with bounded caching."""

    def __init__(
        self,
        *,
        winrt_module_loader: Callable[[], Any] | None = None,
        clock_s: Callable[[], float] | None = None,
        cache_ttl_s: float = DEFAULT_SMTC_CACHE_TTL_S,
        timeout_s: float = DEFAULT_SMTC_TIMEOUT_S,
        seek_timeout_s: float = DEFAULT_SMTC_SEEK_TIMEOUT_S,
    ) -> None:
        self._loader: Callable[[], Any] = winrt_module_loader or _default_winrt_loader
        self._clock_s: Callable[[], float] = clock_s or time.monotonic
        self._cache_ttl_s: float = max(0.0, float(cache_ttl_s))
        self._timeout_s: float = max(0.05, float(timeout_s))
        self._seek_timeout_s: float = max(0.01, float(seek_timeout_s))

        self._control_module: Any | None = None
        self._session_manager_cls: Any | None = None
        self._available: bool = False
        self._cached_track: NowPlayingTrack = UNAVAILABLE_TRACK
        self._cache_ts_s: float | None = None

        self._initialize_module()

    def _initialize_module(self) -> None:
        try:
            module = self._loader()
        except ImportError:
            logger.debug(
                "winrt-Windows.Media.Control is not installed; SMTC Now Playing disabled."
            )
            self._available = False
            return
        except Exception as exc:  # noqa: BLE001
            logger.debug("WinRT SMTC module load failed; degrading silently: %s", exc)
            self._available = False
            return

        manager_cls = getattr(
            module,
            "GlobalSystemMediaTransportControlsSessionManager",
            None,
        )
        if manager_cls is None:
            logger.debug(
                "WinRT SMTC module missing SessionManager class; disabling Now Playing."
            )
            self._available = False
            return

        self._control_module = module
        self._session_manager_cls = manager_cls
        self._available = True

    @property
    def is_available(self) -> bool:
        return self._available

    def get_active_session_app_id(self, *, timeout_s: float | None = None) -> str | None:
        """Return the AUMID of the current OS SMTC session, or None when unavailable."""
        if not self.is_available or self._session_manager_cls is None:
            return None

        effective_timeout = (
            self._seek_timeout_s if timeout_s is None else max(0.01, float(timeout_s))
        )
        try:
            return _run_coroutine_sync(
                self._get_active_session_app_id_async(),
                timeout_s=effective_timeout,
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("WinSMTCProvider.get_active_session_app_id failed: %s", exc)
            return None

    async def _get_active_session_app_id_async(self) -> str | None:
        assert self._session_manager_cls is not None
        manager = await _await_if_needed(self._session_manager_cls.request_async())
        if manager is None:
            return None

        session = manager.get_current_session()
        if session is None:
            return None

        app_id = str(getattr(session, "source_app_user_model_id", "") or "").strip()
        return app_id or None

    def supports(self, command: MediaCommand) -> bool:
        """Return True for SMTC transport commands when WinRT SMTC is available."""
        return self.is_available and command in _SMTC_SUPPORTED_COMMANDS

    def send_command(self, command: MediaCommand, *, target_app: str = "master") -> bool:
        """Dispatch a transport command (PLAY_PAUSE/NEXT_TRACK/PREV_TRACK) to the target session."""
        if not self.supports(command) or self._session_manager_cls is None:
            return False

        try:
            return bool(
                _run_coroutine_sync(
                    self._send_command_async(command, target_app=target_app),
                    timeout_s=self._seek_timeout_s,
                )
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug(
                "WinSMTCProvider.send_command(%s, target=%s) failed: %s",
                command.value,
                target_app,
                exc,
            )
            return False

    async def _send_command_async(
        self,
        command: MediaCommand,
        *,
        target_app: str = "master",
    ) -> bool:
        assert self._session_manager_cls is not None
        manager = await _await_if_needed(self._session_manager_cls.request_async())
        session = _select_session(manager, target_app)
        if session is None:
            return False

        if command == MediaCommand.PLAY_PAUSE:
            result = await _await_if_needed(session.try_toggle_play_pause_async())
        elif command == MediaCommand.NEXT_TRACK:
            result = await _await_if_needed(session.try_skip_next_async())
        elif command == MediaCommand.PREV_TRACK:
            result = await _await_if_needed(session.try_skip_previous_async())
        else:
            return False
        return bool(result)

    def seek_relative(self, delta_seconds: float, *, target_app: str = "master") -> bool:
        """Seek the matching SMTC media session relatively by delta_seconds."""
        if (
            not self.is_available
            or self._session_manager_cls is None
            or not math.isfinite(delta_seconds)
            or delta_seconds == 0.0
        ):
            return False

        try:
            return bool(
                _run_coroutine_sync(
                    self._seek_relative_async(delta_seconds, target_app=target_app),
                    timeout_s=self._seek_timeout_s,
                )
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug(
                "WinSMTCProvider.seek_relative(%.2fs, target=%s) failed: %s",
                delta_seconds,
                target_app,
                exc,
            )
            return False

    @staticmethod
    def _extract_timeline_ticks(session: Any) -> tuple[int, int, int] | None:
        playback_info = session.get_playback_info()
        controls = getattr(playback_info, "controls", None) if playback_info is not None else None
        if (
            controls is not None
            and getattr(controls, "is_playback_position_enabled", None) is False
        ):
            return None

        timeline = session.get_timeline_properties()
        if timeline is None:
            return None

        position_ticks = _timespan_to_ticks(getattr(timeline, "position", None))
        min_ticks = _timespan_to_ticks(getattr(timeline, "min_seek_time", None))
        if min_ticks is None:
            min_ticks = _timespan_to_ticks(getattr(timeline, "start_time", None))
        if min_ticks is None:
            min_ticks = 0

        max_ticks = _timespan_to_ticks(getattr(timeline, "max_seek_time", None))
        if max_ticks is None:
            max_ticks = _timespan_to_ticks(getattr(timeline, "end_time", None))

        if position_ticks is None or max_ticks is None or max_ticks <= min_ticks:
            return None

        return (position_ticks, min_ticks, max_ticks)

    def read_seek_anchor(
        self,
        timeout_s: float | None = None,
        *,
        target_app: str = "master",
    ) -> tuple[int, int, int] | None:
        """Read (position_ticks, min_ticks, max_ticks) from the matching SMTC session."""
        if not self.is_available or self._session_manager_cls is None:
            return None

        effective_timeout = (
            self._seek_timeout_s if timeout_s is None else max(0.01, float(timeout_s))
        )
        try:
            return _run_coroutine_sync(
                self._read_seek_anchor_async(target_app=target_app),
                timeout_s=effective_timeout,
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug(
                "WinSMTCProvider.read_seek_anchor(target=%s) failed: %s",
                target_app,
                exc,
            )
            return None

    async def _read_seek_anchor_async(
        self,
        *,
        target_app: str = "master",
    ) -> tuple[int, int, int] | None:
        assert self._session_manager_cls is not None
        manager = await _await_if_needed(self._session_manager_cls.request_async())
        session = _select_session(manager, target_app)
        if session is None:
            return None

        return self._extract_timeline_ticks(session)

    def seek_absolute_ticks(
        self,
        target_ticks: int,
        timeout_s: float | None = None,
        *,
        target_app: str = "master",
    ) -> bool:
        """Seek the matching SMTC session to an absolute 100-ns tick timestamp."""
        if not self.is_available or self._session_manager_cls is None:
            return False

        effective_timeout = (
            self._seek_timeout_s if timeout_s is None else max(0.01, float(timeout_s))
        )
        try:
            return bool(
                _run_coroutine_sync(
                    self._seek_absolute_ticks_async(int(target_ticks), target_app=target_app),
                    timeout_s=effective_timeout,
                )
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug(
                "WinSMTCProvider.seek_absolute_ticks(%d, target=%s) failed: %s",
                target_ticks,
                target_app,
                exc,
            )
            return False

    async def _seek_absolute_ticks_async(
        self,
        target_ticks: int,
        *,
        target_app: str = "master",
    ) -> bool:
        assert self._session_manager_cls is not None
        manager = await _await_if_needed(self._session_manager_cls.request_async())
        session = _select_session(manager, target_app)
        if session is None:
            return False

        result = await _await_if_needed(
            session.try_change_playback_position_async(int(target_ticks))
        )
        return bool(result)

    async def _seek_relative_async(
        self,
        delta_seconds: float,
        *,
        target_app: str = "master",
    ) -> bool:
        assert self._session_manager_cls is not None
        manager = await _await_if_needed(self._session_manager_cls.request_async())
        session = _select_session(manager, target_app)
        if session is None:
            return False

        anchor = self._extract_timeline_ticks(session)
        if anchor is None:
            return False

        position_ticks, min_ticks, max_ticks = anchor
        delta_ticks = int(round(delta_seconds * _TICKS_PER_SECOND))
        target_ticks = max(min_ticks, min(max_ticks, position_ticks + delta_ticks))

        result = await _await_if_needed(session.try_change_playback_position_async(target_ticks))
        return bool(result)

    def get_now_playing(self, *, force_refresh: bool = False) -> NowPlayingTrack:
        """Read active SMTC track metadata with bounded TTL caching (default 1.5 s)."""
        if not self._available or self._control_module is None:
            return UNAVAILABLE_TRACK

        now_s = self._clock_s()
        if (
            not force_refresh
            and self._cache_ts_s is not None
            and (now_s - self._cache_ts_s) < self._cache_ttl_s
        ):
            return self._cached_track

        try:
            track = _run_coroutine_sync(self._fetch_track_async(), timeout_s=self._timeout_s)
        except Exception as exc:  # noqa: BLE001
            logger.debug("WinSMTCProvider read failed; returning unavailable track: %s", exc)
            track = UNAVAILABLE_TRACK

        self._cached_track = track
        self._cache_ts_s = self._clock_s()
        return track

    async def _fetch_track_async(self) -> NowPlayingTrack:
        assert self._control_module is not None
        manager_cls = self._control_module.GlobalSystemMediaTransportControlsSessionManager
        manager = await _await_if_needed(manager_cls.request_async())
        if manager is None:
            return UNAVAILABLE_TRACK

        session = manager.get_current_session()
        if session is None:
            return UNAVAILABLE_TRACK

        props = await _await_if_needed(session.try_get_media_properties_async())
        title = str(getattr(props, "title", "") or "").strip() if props is not None else ""
        artist = str(getattr(props, "artist", "") or "").strip() if props is not None else ""
        app_id = str(getattr(session, "source_app_user_model_id", "") or "").strip()

        playback_info = session.get_playback_info()
        raw_status = (
            getattr(playback_info, "playback_status", None)
            if playback_info is not None
            else None
        )
        playback_status = map_smtc_playback_status(raw_status)

        return NowPlayingTrack(
            title=title,
            artist=artist,
            app_id=app_id,
            playback_status=playback_status,
            available=True,
        )


class SMTCScrubWorker:
    """Non-blocking 1-slot coalescing SMTC continuous scrub worker."""

    def __init__(
        self,
        provider: WinSMTCProvider | NullNowPlayingProvider,
        *,
        anchor_timeout_s: float = DEFAULT_SMTC_SEEK_TIMEOUT_S,
        seek_timeout_s: float = DEFAULT_SMTC_SEEK_TIMEOUT_S,
    ) -> None:
        self._provider = provider
        self._anchor_timeout_s: float = max(0.01, float(anchor_timeout_s))
        self._seek_timeout_s: float = max(0.01, float(seek_timeout_s))

        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._anchor: tuple[int, int, int] | None = None
        self._anchor_target_app: str = "master"
        self._pending_ticks: int | None = None
        self._pending_target_app: str = "master"

    @property
    def is_available(self) -> bool:
        return bool(self._provider.is_available)

    def get_active_session_app_id(self) -> str | None:
        """Return the AUMID of the current OS SMTC session via the underlying provider."""
        getter = getattr(self._provider, "get_active_session_app_id", None)
        if not callable(getter):
            return None
        return getter()

    def start(self) -> None:
        """Start the dedicated background SMTC scrub thread (idempotent)."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._worker_loop,
                name="SMTCScrubWorker",
                daemon=True,
            )
            self._thread.start()

    def stop(self, *, timeout_s: float = 2.0) -> None:
        """Stop the background SMTC scrub thread cleanly."""
        self._stop_event.set()
        self._wake.set()

        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout_s)

        with self._lock:
            self._thread = None
            self._anchor = None
            self._anchor_target_app = "master"
            self._pending_ticks = None
            self._pending_target_app = "master"

    def scrub(
        self,
        phase: SeekScrubPhase,
        delta_seconds: float,
        *,
        normalized_delta: float = 0.0,
        target_app: str = "master",
    ) -> bool:
        """Anchor on start, coalesce absolute target ticks on move, and commit on end."""
        del normalized_delta
        if not self.is_available or not math.isfinite(delta_seconds):
            return False

        effective_target = (target_app or "master").strip() or "master"

        if phase == "start":
            anchor = self._provider.read_seek_anchor(
                target_app=effective_target,
                timeout_s=self._anchor_timeout_s,
            )
            if anchor is None:
                with self._lock:
                    self._anchor = None
                    self._anchor_target_app = "master"
                return False
            with self._lock:
                self._anchor = anchor
                self._anchor_target_app = effective_target
                self._pending_ticks = None
                self._pending_target_app = effective_target
            self.start()
            return True

        if phase == "move":
            with self._lock:
                if self._anchor is None:
                    return False
                pos_ticks, min_ticks, max_ticks = self._anchor
                target_ticks = max(
                    min_ticks,
                    min(max_ticks, pos_ticks + int(round(delta_seconds * _TICKS_PER_SECOND))),
                )
                self._pending_ticks = target_ticks
                self._pending_target_app = self._anchor_target_app
            self._wake.set()
            return True

        if phase == "end":
            with self._lock:
                if self._anchor is None:
                    return False
                pos_ticks, min_ticks, max_ticks = self._anchor
                target_ticks = max(
                    min_ticks,
                    min(max_ticks, pos_ticks + int(round(delta_seconds * _TICKS_PER_SECOND))),
                )
                self._pending_ticks = target_ticks
                self._pending_target_app = self._anchor_target_app
                self._anchor = None
            self._wake.set()
            return True

        return False

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            self._wake.wait()
            if self._stop_event.is_set():
                break
            while not self._stop_event.is_set():
                with self._lock:
                    ticks = self._pending_ticks
                    target_app = self._pending_target_app
                    self._pending_ticks = None
                    if ticks is None:
                        self._wake.clear()
                        break
                try:
                    ok = self._provider.seek_absolute_ticks(
                        ticks,
                        target_app=target_app,
                        timeout_s=self._seek_timeout_s,
                    )
                    if not ok:
                        logger.debug(
                            "SMTCScrubWorker.seek_absolute_ticks(%d, target=%s) returned False.",
                            ticks,
                            target_app,
                        )
                except Exception as exc:  # noqa: BLE001
                    logger.debug(
                        "SMTCScrubWorker.seek_absolute_ticks(%d, target=%s) failed: %s",
                        ticks,
                        target_app,
                        exc,
                    )


def create_now_playing_provider(
    *,
    winrt_module_loader: Callable[[], Any] | None = None,
    clock_s: Callable[[], float] | None = None,
    cache_ttl_s: float = DEFAULT_SMTC_CACHE_TTL_S,
) -> WinSMTCProvider | NullNowPlayingProvider:
    """Create WinSMTCProvider when winrt is available, otherwise NullNowPlayingProvider."""
    provider = WinSMTCProvider(
        winrt_module_loader=winrt_module_loader,
        clock_s=clock_s,
        cache_ttl_s=cache_ttl_s,
    )
    if provider.is_available:
        return provider
    return NullNowPlayingProvider()

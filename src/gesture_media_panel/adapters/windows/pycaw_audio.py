"""WASAPI audio controller using pycaw with multi-session targeting and COMError recovery."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

from gesture_media_panel.domain.events import SystemStatusEvent
from gesture_media_panel.domain.models import (
    AudioSessionInfo,
    AudioState,
    FSMState,
    SystemHealthState,
)

logger = logging.getLogger(__name__)

MASTER_TARGET: str = "master"
EFFECTIVE_MASTER_FALLBACK: str = "master_fallback"
EFFECTIVE_TARGET_UNAVAILABLE: str = "target_unavailable"

DEFAULT_SESSIONS_CACHE_TTL_S: float = 2.0
DEFAULT_RETRY_BACKOFF_S: float = 0.05  # 50 ms per WIN-REQ-06

_SESSION_STATE_ACTIVE: int = 1


def clamp_scalar(value: float) -> float:
    """Defensively clamp any volume scalar into [0.0, 1.0] before passing to WASAPI."""
    return max(0.0, min(1.0, float(value)))


def _default_com_error_types() -> tuple[type[BaseException], ...]:
    try:
        from comtypes import COMError

        return (COMError, OSError)
    except Exception:  # noqa: BLE001
        return (OSError,)


def _default_audio_utilities() -> Any:
    from pycaw.pycaw import AudioUtilities

    return AudioUtilities


def _resolve_endpoint_volume(speakers: Any) -> Any:
    """Acquire IAudioEndpointVolume from either modern pycaw AudioDevice or raw IMMDevice."""
    if hasattr(speakers, "EndpointVolume"):
        return speakers.EndpointVolume

    from comtypes import CLSCTX_ALL
    from pycaw.pycaw import IAudioEndpointVolume

    interface = speakers.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
    if hasattr(interface, "QueryInterface"):
        return interface.QueryInterface(IAudioEndpointVolume)
    return interface


def _extract_process_name(session: Any) -> str | None:
    """Safely extract process executable name from a pycaw AudioSession."""
    process = getattr(session, "Process", None)
    if process is None:
        return None
    try:
        name = process.name()
    except Exception:  # noqa: BLE001
        return None
    if not name or not isinstance(name, str):
        return None
    return name.strip()


def _format_display_name(raw_display_name: Any, process_name: str) -> str:
    """Normalize Windows session DisplayName, ignoring indirect @resource strings."""
    if isinstance(raw_display_name, str):
        cleaned = raw_display_name.strip()
        if cleaned and not cleaned.startswith("@"):
            return cleaned
    stem = process_name
    if stem.lower().endswith(".exe"):
        stem = stem[:-4]
    return stem[:1].upper() + stem[1:] if stem else process_name


def _is_session_active(session: Any) -> bool:
    try:
        return int(getattr(session, "State", 0)) == _SESSION_STATE_ACTIVE
    except Exception:  # noqa: BLE001
        return False


class PycawAudioController:
    """Synchronous WASAPI Master and per-session controller (must run on COM AudioWorker thread)."""

    def __init__(
        self,
        *,
        audio_utilities: Any | None = None,
        endpoint_resolver: Callable[[Any], Any] | None = None,
        com_error_types: tuple[type[BaseException], ...] | None = None,
        clock_s: Callable[[], float] | None = None,
        sleep_s: Callable[[float], None] | None = None,
        retry_backoff_s: float = DEFAULT_RETRY_BACKOFF_S,
        sessions_cache_ttl_s: float = DEFAULT_SESSIONS_CACHE_TTL_S,
        initial_target: str = MASTER_TARGET,
        fallback_to_master: bool = True,
        on_status_change: Callable[[SystemStatusEvent], None] | None = None,
    ) -> None:
        self._audio_utilities = audio_utilities
        self._endpoint_resolver = endpoint_resolver or _resolve_endpoint_volume
        self._com_error_types = com_error_types or _default_com_error_types()
        self._clock_s: Callable[[], float] = clock_s or time.monotonic
        self._sleep_s: Callable[[float], None] = sleep_s or time.sleep
        self._retry_backoff_s = max(0.0, float(retry_backoff_s))
        self._sessions_cache_ttl_s = max(0.0, float(sessions_cache_ttl_s))
        self._on_status_change = on_status_change

        self._configured_target: str = self._normalize_target(initial_target)
        self._fallback_to_master: bool = bool(fallback_to_master)
        self._endpoint_volume: Any | None = None

        self._sessions_cache: tuple[AudioSessionInfo, ...] = ()
        self._sessions_cache_ts: float | None = None

        self._health: SystemHealthState = SystemHealthState.OK
        self._last_state: AudioState = AudioState(
            configured_target=self._configured_target,
            effective_target=self._configured_target,
            volume=0.5,
            muted=False,
            available_sessions=(),
        )

    @property
    def health(self) -> SystemHealthState:
        return self._health

    @property
    def last_state(self) -> AudioState:
        return self._last_state

    def start(self) -> None:
        """No-op lifecycle hook (COM initialization is managed by AudioWorker)."""

    def stop(self) -> None:
        """Release cached COM references cleanly."""
        self.invalidate_handles()

    def invalidate_handles(self) -> None:
        """Discard cached COM endpoint pointer and invalidate sessions cache."""
        self._endpoint_volume = None
        self._sessions_cache_ts = None

    def set_volume(
        self,
        level_scalar: float,
        target_app: str,
        *,
        fallback_to_master: bool = True,
    ) -> AudioState:
        """Set volume scalar [0.0, 1.0] on Master or all matching sessions of target_app."""
        clamped = clamp_scalar(level_scalar)
        target = self._normalize_target(target_app)
        self._configured_target = target
        self._fallback_to_master = bool(fallback_to_master)

        def _op() -> AudioState:
            if target == MASTER_TARGET:
                endpoint = self._get_endpoint_volume()
                endpoint.SetMasterVolumeLevelScalar(clamped, None)
                muted = bool(endpoint.GetMute())
                return self._update_last_state(
                    configured_target=MASTER_TARGET,
                    effective_target=MASTER_TARGET,
                    volume=clamped,
                    muted=muted,
                )

            matching = self._find_matching_sessions(target)
            if matching:
                for session in matching:
                    session.SimpleAudioVolume.SetMasterVolume(clamped, None)
                muted = all(bool(s.SimpleAudioVolume.GetMute()) for s in matching)
                return self._update_last_state(
                    configured_target=target,
                    effective_target=target,
                    volume=clamped,
                    muted=muted,
                )

            if self._fallback_to_master:
                endpoint = self._get_endpoint_volume()
                endpoint.SetMasterVolumeLevelScalar(clamped, None)
                muted = bool(endpoint.GetMute())
                return self._update_last_state(
                    configured_target=target,
                    effective_target=EFFECTIVE_MASTER_FALLBACK,
                    volume=clamped,
                    muted=muted,
                )

            return self._update_last_state(
                configured_target=target,
                effective_target=EFFECTIVE_TARGET_UNAVAILABLE,
                volume=self._last_state.volume,
                muted=self._last_state.muted,
            )

        return self._execute_with_recovery("set_volume", _op, fallback_result=self._last_state)

    def set_mute(
        self,
        muted: bool,
        target_app: str,
        *,
        fallback_to_master: bool = True,
    ) -> AudioState:
        """Explicitly set mute state on Master or all matching sessions of target_app."""
        target = self._normalize_target(target_app)
        desired = bool(muted)
        self._configured_target = target
        self._fallback_to_master = bool(fallback_to_master)

        def _op() -> AudioState:
            if target == MASTER_TARGET:
                endpoint = self._get_endpoint_volume()
                endpoint.SetMute(int(desired), None)
                volume = clamp_scalar(endpoint.GetMasterVolumeLevelScalar())
                return self._update_last_state(
                    configured_target=MASTER_TARGET,
                    effective_target=MASTER_TARGET,
                    volume=volume,
                    muted=desired,
                )

            matching = self._find_matching_sessions(target)
            if matching:
                for session in matching:
                    session.SimpleAudioVolume.SetMute(int(desired), None)
                volume = self._read_matching_sessions_volume(matching)
                return self._update_last_state(
                    configured_target=target,
                    effective_target=target,
                    volume=volume,
                    muted=desired,
                )

            if self._fallback_to_master:
                endpoint = self._get_endpoint_volume()
                endpoint.SetMute(int(desired), None)
                volume = clamp_scalar(endpoint.GetMasterVolumeLevelScalar())
                return self._update_last_state(
                    configured_target=target,
                    effective_target=EFFECTIVE_MASTER_FALLBACK,
                    volume=volume,
                    muted=desired,
                )

            return self._update_last_state(
                configured_target=target,
                effective_target=EFFECTIVE_TARGET_UNAVAILABLE,
                volume=self._last_state.volume,
                muted=self._last_state.muted,
            )

        return self._execute_with_recovery("set_mute", _op, fallback_result=self._last_state)

    def toggle_mute(
        self,
        target_app: str,
        *,
        fallback_to_master: bool = True,
    ) -> AudioState:
        """Toggle mute state on Master or all matching sessions of target_app."""
        target = self._normalize_target(target_app)
        self._configured_target = target
        self._fallback_to_master = bool(fallback_to_master)

        def _op() -> AudioState:
            if target == MASTER_TARGET:
                endpoint = self._get_endpoint_volume()
                new_muted = not bool(endpoint.GetMute())
                endpoint.SetMute(int(new_muted), None)
                volume = clamp_scalar(endpoint.GetMasterVolumeLevelScalar())
                return self._update_last_state(
                    configured_target=MASTER_TARGET,
                    effective_target=MASTER_TARGET,
                    volume=volume,
                    muted=new_muted,
                )

            matching = self._find_matching_sessions(target)
            if matching:
                currently_muted = all(bool(s.SimpleAudioVolume.GetMute()) for s in matching)
                new_muted = not currently_muted
                for session in matching:
                    session.SimpleAudioVolume.SetMute(int(new_muted), None)
                volume = self._read_matching_sessions_volume(matching)
                return self._update_last_state(
                    configured_target=target,
                    effective_target=target,
                    volume=volume,
                    muted=new_muted,
                )

            if self._fallback_to_master:
                endpoint = self._get_endpoint_volume()
                new_muted = not bool(endpoint.GetMute())
                endpoint.SetMute(int(new_muted), None)
                volume = clamp_scalar(endpoint.GetMasterVolumeLevelScalar())
                return self._update_last_state(
                    configured_target=target,
                    effective_target=EFFECTIVE_MASTER_FALLBACK,
                    volume=volume,
                    muted=new_muted,
                )

            return self._update_last_state(
                configured_target=target,
                effective_target=EFFECTIVE_TARGET_UNAVAILABLE,
                volume=self._last_state.volume,
                muted=self._last_state.muted,
            )

        return self._execute_with_recovery("toggle_mute", _op, fallback_result=self._last_state)

    def select_target(
        self,
        target_app: str,
        *,
        fallback_to_master: bool = True,
    ) -> AudioState:
        """Change configured target and immediately query its effective audio state."""
        self._configured_target = self._normalize_target(target_app)
        self._fallback_to_master = bool(fallback_to_master)
        return self.get_state()

    def get_state(self) -> AudioState:
        """Query current WASAPI volume, mute, and effective target for configured_target."""
        target = self._configured_target
        fallback = self._fallback_to_master

        def _op() -> AudioState:
            if target == MASTER_TARGET:
                endpoint = self._get_endpoint_volume()
                volume = clamp_scalar(endpoint.GetMasterVolumeLevelScalar())
                muted = bool(endpoint.GetMute())
                return self._update_last_state(
                    configured_target=MASTER_TARGET,
                    effective_target=MASTER_TARGET,
                    volume=volume,
                    muted=muted,
                )

            matching = self._find_matching_sessions(target)
            if matching:
                volume = self._read_matching_sessions_volume(matching)
                muted = all(bool(s.SimpleAudioVolume.GetMute()) for s in matching)
                return self._update_last_state(
                    configured_target=target,
                    effective_target=target,
                    volume=volume,
                    muted=muted,
                )

            if fallback:
                endpoint = self._get_endpoint_volume()
                volume = clamp_scalar(endpoint.GetMasterVolumeLevelScalar())
                muted = bool(endpoint.GetMute())
                return self._update_last_state(
                    configured_target=target,
                    effective_target=EFFECTIVE_MASTER_FALLBACK,
                    volume=volume,
                    muted=muted,
                )

            return self._update_last_state(
                configured_target=target,
                effective_target=EFFECTIVE_TARGET_UNAVAILABLE,
                volume=self._last_state.volume,
                muted=self._last_state.muted,
            )

        return self._execute_with_recovery("get_state", _op, fallback_result=self._last_state)

    def list_sessions(self, *, force_refresh: bool = False) -> tuple[AudioSessionInfo, ...]:
        """Enumerate deduplicated, sorted WASAPI sessions with TTL caching (default 2.0 s)."""
        now_s = self._clock_s()
        if (
            not force_refresh
            and self._sessions_cache_ts is not None
            and (now_s - self._sessions_cache_ts) < self._sessions_cache_ttl_s
        ):
            return self._sessions_cache

        def _op() -> tuple[AudioSessionInfo, ...]:
            raw_sessions = self._get_all_sessions()
            grouped: dict[str, list[tuple[str, Any]]] = {}

            for session in raw_sessions:
                proc_name = _extract_process_name(session)
                if proc_name is None:
                    continue
                grouped.setdefault(proc_name.lower(), []).append((proc_name, session))

            infos: list[AudioSessionInfo] = []
            for key in sorted(grouped.keys()):
                entries = grouped[key]
                canonical_name = entries[0][0]
                sessions_for_proc = [entry[1] for entry in entries]

                active = any(_is_session_active(s) for s in sessions_for_proc)
                volume = self._read_matching_sessions_volume(sessions_for_proc)
                muted = all(bool(s.SimpleAudioVolume.GetMute()) for s in sessions_for_proc)

                raw_display = ""
                for s in sessions_for_proc:
                    candidate = getattr(s, "DisplayName", "")
                    if isinstance(candidate, str):
                        cleaned = candidate.strip()
                        if cleaned and not cleaned.startswith("@"):
                            raw_display = cleaned
                            break
                display_name = _format_display_name(raw_display, canonical_name)

                infos.append(
                    AudioSessionInfo(
                        process_name=canonical_name,
                        display_name=display_name,
                        volume=volume,
                        muted=muted,
                        active=active,
                    )
                )

            result = tuple(infos)
            self._sessions_cache = result
            self._sessions_cache_ts = self._clock_s()
            self._last_state = AudioState(
                configured_target=self._last_state.configured_target,
                effective_target=self._last_state.effective_target,
                volume=self._last_state.volume,
                muted=self._last_state.muted,
                available_sessions=result,
            )
            return result

        return self._execute_with_recovery(
            "list_sessions",
            _op,
            fallback_result=self._sessions_cache,
        )

    def _normalize_target(self, target_app: str) -> str:
        cleaned = (target_app or MASTER_TARGET).strip()
        if not cleaned or cleaned.lower() == MASTER_TARGET:
            return MASTER_TARGET
        return cleaned

    def _get_audio_utilities(self) -> Any:
        if self._audio_utilities is None:
            self._audio_utilities = _default_audio_utilities()
        return self._audio_utilities

    def _get_endpoint_volume(self) -> Any:
        if self._endpoint_volume is None:
            utils = self._get_audio_utilities()
            speakers = utils.GetSpeakers()
            if speakers is None:
                raise OSError("No default audio render device returned by GetSpeakers()")
            self._endpoint_volume = self._endpoint_resolver(speakers)
        return self._endpoint_volume

    def _get_all_sessions(self) -> list[Any]:
        utils = self._get_audio_utilities()
        sessions = utils.GetAllSessions()
        return list(sessions) if sessions is not None else []

    def _find_matching_sessions(self, target_app: str) -> list[Any]:
        target_lower = target_app.lower()
        matching: list[Any] = []
        for session in self._get_all_sessions():
            proc_name = _extract_process_name(session)
            if proc_name is None:
                continue
            if proc_name.lower() == target_lower:
                matching.append(session)
        return matching

    def _read_matching_sessions_volume(self, sessions: list[Any]) -> float:
        for session in sessions:
            if _is_session_active(session):
                return clamp_scalar(session.SimpleAudioVolume.GetMasterVolume())
        return clamp_scalar(sessions[0].SimpleAudioVolume.GetMasterVolume())

    def _update_last_state(
        self,
        *,
        configured_target: str,
        effective_target: str,
        volume: float,
        muted: bool,
    ) -> AudioState:
        self._last_state = AudioState(
            configured_target=configured_target,
            effective_target=effective_target,
            volume=clamp_scalar(volume),
            muted=bool(muted),
            available_sessions=self._sessions_cache,
        )
        return self._last_state

    def _emit_status(
        self,
        *,
        health: SystemHealthState,
        code: str,
        message: str,
        recoverable: bool = True,
    ) -> None:
        self._health = health
        if self._on_status_change is None:
            return
        event = SystemStatusEvent(
            timestamp_ms=int(self._clock_s() * 1000.0),
            health=health,
            fsm_state=FSMState.IDLE,
            code=code,
            message=message,
            recoverable=recoverable,
        )
        try:
            self._on_status_change(event)
        except Exception as exc:  # noqa: BLE001
            logger.debug("on_status_change callback failed: %s", exc)

    def _execute_with_recovery(
        self,
        operation_name: str,
        operation: Callable[[], Any],
        *,
        fallback_result: Any,
    ) -> Any:
        try:
            result = operation()
            if self._health != SystemHealthState.OK:
                self._emit_status(
                    health=SystemHealthState.OK,
                    code="OK",
                    message="Windows audio device recovered.",
                    recoverable=True,
                )
            return result
        except self._com_error_types as first_exc:
            logger.info(
                "WASAPI %s encountered COM/device error (%s); invalidating handle and retrying.",
                operation_name,
                first_exc,
            )
            self.invalidate_handles()
            self._emit_status(
                health=SystemHealthState.AUDIO_RECOVERING,
                code="AUDIO_DEVICE_CHANGED",
                message=f"Audio device invalidated during {operation_name}; re-acquiring endpoint.",
                recoverable=True,
            )

            if self._retry_backoff_s > 0.0:
                self._sleep_s(self._retry_backoff_s)

            try:
                result = operation()
                self._emit_status(
                    health=SystemHealthState.OK,
                    code="OK",
                    message="Audio endpoint re-acquired successfully after hot-swap.",
                    recoverable=True,
                )
                return result
            except self._com_error_types as retry_exc:
                self.invalidate_handles()
                logger.warning(
                    "WASAPI %s failed after retry; marking AUDIO_UNAVAILABLE: %s",
                    operation_name,
                    retry_exc,
                )
                self._emit_status(
                    health=SystemHealthState.AUDIO_UNAVAILABLE,
                    code="AUDIO_UNAVAILABLE",
                    message=f"Windows audio endpoint unavailable ({retry_exc}).",
                    recoverable=True,
                )
                return fallback_result

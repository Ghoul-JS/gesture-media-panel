"""CommandDispatcher: routes domain events to Windows adapters with Phase 2 hook (WIN-REQ-09)."""

from __future__ import annotations

import logging
import math
import re
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from dataclasses import dataclass
from typing import Literal

from gesture_media_panel.domain.events import (
    DomainEvent,
    GestureEvent,
    MediaCommandEvent,
    SeekScrubEvent,
    SeekScrubPhase,
    SystemStatusEvent,
    VolumeDeltaEvent,
    VolumeSetEvent,
)
from gesture_media_panel.domain.models import (
    AppConfig,
    AudioState,
    MediaCommand,
    SystemHealthState,
)
from gesture_media_panel.ports.audio import AudioController
from gesture_media_panel.ports.media import MediaController, ScrubController, SeekController
from gesture_media_panel.ports.telemetry import EventPublisher

logger = logging.getLogger(__name__)

RouteSource = Literal[
    "win32_sendinput",
    "win32_sendinput_arrow",
    "win_smtc",
    "pycaw_wasapi",
    "browser_extension",
    "voice_trigger",
    "none",
]

DEFAULT_EXTENSION_TIMEOUT_MS: int = 150

_SMTC_TRANSPORT_COMMANDS: frozenset[MediaCommand] = frozenset(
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


def _is_browser_app_id(app_id: str) -> bool:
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


@dataclass(frozen=True, slots=True)
class DispatchResult:
    """Outcome metadata of dispatching a single DomainEvent."""

    handled: bool
    routed_via: RouteSource
    latency_ms: float
    fallback_used: bool = False
    command: MediaCommand | None = None
    target_app: str = ""


class CommandDispatcher:
    """Routes VolumeSetEvent and MediaCommandEvent without blocking VisionWorker."""

    def __init__(
        self,
        *,
        audio_controller: AudioController,
        media_controller: MediaController,
        smtc_media_controller: MediaController | None = None,
        smtc_seek_controller: SeekController | None = None,
        arrow_seek_controller: MediaController | None = None,
        extension_scrub_controller: ScrubController | None = None,
        smtc_scrub_controller: ScrubController | None = None,
        config: AppConfig | None = None,
        event_publisher: EventPublisher | None = None,
        optional_extension_controller: MediaController | None = None,
        extension_timeout_ms: int = DEFAULT_EXTENSION_TIMEOUT_MS,
        mute_fallback_to_sendinput: bool = False,
        on_dispatch: Callable[[DomainEvent, DispatchResult], None] | None = None,
        clock_s: Callable[[], float] | None = None,
        voice_trigger_fn: Callable[[str], bool] | None = None,
    ) -> None:
        if extension_timeout_ms < 1:
            raise ValueError("extension_timeout_ms must be >= 1")

        cfg = config or AppConfig()
        self._config = cfg
        self._audio_controller = audio_controller
        self._media_controller = media_controller
        self._smtc_media_controller = smtc_media_controller
        self._smtc_seek_controller = smtc_seek_controller
        self._arrow_seek_controller = arrow_seek_controller
        self._extension_scrub_controller = extension_scrub_controller
        self._smtc_scrub_controller = smtc_scrub_controller
        self._event_publisher = event_publisher
        self._optional_extension_controller = optional_extension_controller
        self._extension_timeout_s = float(extension_timeout_ms) / 1000.0
        self._mute_fallback_to_sendinput = bool(mute_fallback_to_sendinput)
        self._on_dispatch = on_dispatch
        self._clock_s: Callable[[], float] = clock_s or time.monotonic
        self._voice_trigger_fn: Callable[[str], bool] | None = voice_trigger_fn

        self._lock = threading.RLock()
        self._fallback_to_master: bool = cfg.volume.fallback_to_master
        self._default_target_app: str = cfg.volume.target_app
        self._last_result: DispatchResult | None = None
        self._extension_executor: ThreadPoolExecutor | None = None
        self._scrub_route: (
            Literal["browser_extension", "win_smtc", "win32_sendinput_arrow"] | None
        ) = None
        self._arrow_fallback_step_index: int = 0

    @property
    def last_result(self) -> DispatchResult | None:
        with self._lock:
            return self._last_result

    @property
    def last_routed_via(self) -> RouteSource:
        with self._lock:
            return self._last_result.routed_via if self._last_result is not None else "none"

    @property
    def has_extension_controller(self) -> bool:
        with self._lock:
            return self._optional_extension_controller is not None

    def set_extension_controller(self, controller: MediaController | None) -> None:
        """Attach or detach an optional Phase 2 browser extension controller at runtime."""
        with self._lock:
            self._optional_extension_controller = controller

    def set_extension_scrub_controller(self, controller: ScrubController | None) -> None:
        """Attach or detach an optional browser extension continuous scrub controller."""
        with self._lock:
            self._extension_scrub_controller = controller

    def set_voice_trigger(self, fn: Callable[[str], bool] | None) -> None:
        """Attach or detach a gesture-to-voice listen trigger callback at runtime."""
        with self._lock:
            self._voice_trigger_fn = fn

    def update_config(self, config: AppConfig) -> None:
        """Hot-apply updated volume target, master fallback policy, and thresholds."""
        with self._lock:
            self._config = config
            self._fallback_to_master = config.volume.fallback_to_master
            self._default_target_app = config.volume.target_app

    def select_audio_target(
        self,
        target_app: str,
        *,
        fallback_to_master: bool | None = None,
    ) -> AudioState:
        """Update active audio target on AudioController (used by Panel Web and Tray)."""
        with self._lock:
            effective_fallback = (
                self._fallback_to_master
                if fallback_to_master is None
                else bool(fallback_to_master)
            )
            self._default_target_app = target_app
            self._fallback_to_master = effective_fallback
        return self._audio_controller.select_target(
            target_app,
            fallback_to_master=effective_fallback,
        )

    def close(self) -> None:
        """Release the lazy Phase 2 extension executor if it was ever created."""
        with self._lock:
            executor = self._extension_executor
            self._extension_executor = None
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)

    def dispatch(self, event: DomainEvent) -> DispatchResult:
        """Dispatch a DomainEvent cleanly without blocking VisionWorker."""
        start_s = self._clock_s()

        if isinstance(event, VolumeSetEvent):
            result = self._dispatch_volume_set(event, start_s)
        elif isinstance(event, MediaCommandEvent):
            result = self._dispatch_media_command(event, start_s)
        elif isinstance(event, SeekScrubEvent):
            result = self._dispatch_seek_scrub(event, start_s)
        elif isinstance(event, (VolumeDeltaEvent, GestureEvent, SystemStatusEvent)):
            result = DispatchResult(
                handled=False,
                routed_via="none",
                latency_ms=self._elapsed_ms(start_s),
            )
        else:
            logger.debug("Ignoring unrecognized event type: %r", type(event).__name__)
            result = DispatchResult(
                handled=False,
                routed_via="none",
                latency_ms=self._elapsed_ms(start_s),
            )

        self._record_dispatch(event, result)
        return result

    def _dispatch_volume_set(self, event: VolumeSetEvent, start_s: float) -> DispatchResult:
        with self._lock:
            fallback_to_master = self._fallback_to_master
            target = event.target_app or self._default_target_app

        try:
            self._audio_controller.set_volume(
                event.level_scalar,
                target,
                fallback_to_master=fallback_to_master,
            )
            return DispatchResult(
                handled=True,
                routed_via="pycaw_wasapi",
                latency_ms=self._elapsed_ms(start_s),
                target_app=target,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("AudioController.set_volume failed for target=%s: %s", target, exc)
            return DispatchResult(
                handled=False,
                routed_via="none",
                latency_ms=self._elapsed_ms(start_s),
                target_app=target,
            )

    def _dispatch_media_command(self, event: MediaCommandEvent, start_s: float) -> DispatchResult:
        cmd = event.command
        with self._lock:
            fallback_to_master = self._fallback_to_master
            target = event.target_app or self._default_target_app
            extension_ctrl = self._optional_extension_controller
            seek_step_seconds = self._config.thresholds.seek_step_seconds
            voice_trigger_fn = self._voice_trigger_fn

        if cmd == MediaCommand.NOOP:
            return DispatchResult(
                handled=False,
                routed_via="none",
                latency_ms=self._elapsed_ms(start_s),
                command=cmd,
                target_app=target,
            )

        if cmd == MediaCommand.VOICE_LISTEN:
            started = False
            if voice_trigger_fn is not None:
                try:
                    started = bool(voice_trigger_fn("gesture"))
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Voice trigger callback failed: %s", exc)
                    started = False
            return DispatchResult(
                handled=started,
                routed_via="voice_trigger" if started else "none",
                latency_ms=self._elapsed_ms(start_s),
                command=cmd,
                target_app=target,
            )

        # Phase 2 hook: try optional browser extension first with bounded 150 ms timeout.
        extension_attempted = False
        if (
            extension_ctrl is not None
            and self._safe_supports_target(extension_ctrl, target)
            and self._safe_supports(extension_ctrl, cmd)
        ):
            extension_attempted = True
            if self._try_extension_command(extension_ctrl, cmd, target):
                return DispatchResult(
                    handled=True,
                    routed_via="browser_extension",
                    latency_ms=self._elapsed_ms(start_s),
                    fallback_used=False,
                    command=cmd,
                    target_app=target,
                )

        # Primary Windows route for TOGGLE_MUTE: WASAPI via AudioController.
        if cmd == MediaCommand.TOGGLE_MUTE:
            return self._dispatch_toggle_mute(
                target=target,
                fallback_to_master=fallback_to_master,
                extension_attempted=extension_attempted,
                start_s=start_s,
            )

        # Windows seek route: SMTC relative seek first, then Win32 Arrow key fallback.
        smtc_attempted = False
        if cmd in (MediaCommand.SEEK_FORWARD, MediaCommand.SEEK_BACKWARD):
            delta = (
                seek_step_seconds if cmd == MediaCommand.SEEK_FORWARD else -seek_step_seconds
            )
            if self._smtc_seek_controller is not None:
                smtc_available = False
                try:
                    smtc_available = bool(self._smtc_seek_controller.is_available)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("SeekController.is_available raised: %s", exc)
                    smtc_attempted = True

                if smtc_available:
                    smtc_attempted = True
                    try:
                        if bool(
                            self._smtc_seek_controller.seek_relative(delta, target_app=target)
                        ):
                            return DispatchResult(
                                handled=True,
                                routed_via="win_smtc",
                                latency_ms=self._elapsed_ms(start_s),
                                fallback_used=extension_attempted,
                                command=cmd,
                                target_app=target,
                            )
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            "SeekController.seek_relative(%s) raised: %s",
                            cmd.value,
                            exc,
                        )

            if self._arrow_seek_controller is not None and self._safe_supports(
                self._arrow_seek_controller, cmd
            ):
                try:
                    arrow_ok = bool(
                        self._arrow_seek_controller.send_command(cmd, target_app=target)
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "ArrowSeekController.send_command(%s) raised: %s",
                        cmd.value,
                        exc,
                    )
                    arrow_ok = False
                if arrow_ok:
                    return DispatchResult(
                        handled=True,
                        routed_via="win32_sendinput_arrow",
                        latency_ms=self._elapsed_ms(start_s),
                        fallback_used=(extension_attempted or smtc_attempted),
                        command=cmd,
                        target_app=target,
                    )

        # Per-app SMTC transport routing for explicit non-master targets.
        if (
            cmd in _SMTC_TRANSPORT_COMMANDS
            and target.strip().lower() not in ("", "master")
            and self._smtc_media_controller is not None
            and self._safe_supports(self._smtc_media_controller, cmd)
        ):
            smtc_attempted = True
            try:
                smtc_ok = bool(
                    self._smtc_media_controller.send_command(cmd, target_app=target)
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "SMTC MediaController.send_command(%s, target=%s) raised: %s",
                    cmd.value,
                    target,
                    exc,
                )
                smtc_ok = False
            if smtc_ok:
                return DispatchResult(
                    handled=True,
                    routed_via="win_smtc",
                    latency_ms=self._elapsed_ms(start_s),
                    fallback_used=extension_attempted,
                    command=cmd,
                    target_app=target,
                )
            if not fallback_to_master:
                return DispatchResult(
                    handled=False,
                    routed_via="none",
                    latency_ms=self._elapsed_ms(start_s),
                    fallback_used=extension_attempted,
                    command=cmd,
                    target_app=target,
                )

        # Primary Windows route for transport commands: Win32 SendInput.
        if self._safe_supports(self._media_controller, cmd):
            try:
                ok = bool(self._media_controller.send_command(cmd, target_app=target))
            except Exception as exc:  # noqa: BLE001
                logger.warning("MediaController.send_command(%s) raised: %s", cmd.value, exc)
                ok = False
            return DispatchResult(
                handled=ok,
                routed_via="win32_sendinput" if ok else "none",
                latency_ms=self._elapsed_ms(start_s),
                fallback_used=(extension_attempted or smtc_attempted) and ok,
                command=cmd,
                target_app=target,
            )

        # Unhandled command when no active adapter supports it.
        logger.debug("Command %s unsupported by active media adapters.", cmd.value)
        return DispatchResult(
            handled=False,
            routed_via="none",
            latency_ms=self._elapsed_ms(start_s),
            fallback_used=(extension_attempted or smtc_attempted),
            command=cmd,
            target_app=target,
        )

    def _dispatch_seek_scrub(self, event: SeekScrubEvent, start_s: float) -> DispatchResult:
        with self._lock:
            target = (event.target_app or self._default_target_app or "master").strip()
            ext_ctrl = self._extension_scrub_controller
            smtc_ctrl = self._smtc_scrub_controller
            step_s = max(self._config.thresholds.seek_step_seconds, 1.0)
            locked_route = self._scrub_route

        if not math.isfinite(event.delta_seconds):
            return DispatchResult(
                handled=False,
                routed_via="none",
                latency_ms=self._elapsed_ms(start_s),
                target_app=target,
            )

        if event.phase == "start":
            ext_supports_target = ext_ctrl is not None and self._safe_supports_target(
                ext_ctrl, target
            )
            prefer_smtc_first = not ext_supports_target
            smtc_prechecked = False
            smtc_available = False
            smtc_errored = False

            if not prefer_smtc_first and target.lower() in ("", "master") and smtc_ctrl is not None:
                smtc_available, smtc_errored = self._safe_scrub_available(smtc_ctrl)
                smtc_prechecked = True
                if smtc_available:
                    active_id = self._safe_active_session_app_id(smtc_ctrl)
                    if active_id and not _is_browser_app_id(active_id):
                        prefer_smtc_first = True

            ext_attempted = False
            smtc_attempted = False

            if prefer_smtc_first:
                if smtc_ctrl is not None:
                    if not smtc_prechecked:
                        smtc_available, smtc_errored = self._safe_scrub_available(smtc_ctrl)
                    smtc_attempted = smtc_available or smtc_errored
                    if smtc_available and self._safe_scrub(smtc_ctrl, event, target=target):
                        with self._lock:
                            self._scrub_route = "win_smtc"
                            self._arrow_fallback_step_index = 0
                        return DispatchResult(
                            handled=True,
                            routed_via="win_smtc",
                            latency_ms=self._elapsed_ms(start_s),
                            fallback_used=False,
                            target_app=target,
                        )

                if ext_ctrl is not None and ext_supports_target:
                    ext_available, ext_errored = self._safe_scrub_available(ext_ctrl)
                    ext_attempted = ext_available or ext_errored
                    if ext_available and self._safe_scrub(ext_ctrl, event, target=target):
                        with self._lock:
                            self._scrub_route = "browser_extension"
                            self._arrow_fallback_step_index = 0
                        return DispatchResult(
                            handled=True,
                            routed_via="browser_extension",
                            latency_ms=self._elapsed_ms(start_s),
                            fallback_used=smtc_attempted,
                            target_app=target,
                        )
            else:
                if ext_ctrl is not None and ext_supports_target:
                    ext_available, ext_errored = self._safe_scrub_available(ext_ctrl)
                    ext_attempted = ext_available or ext_errored
                    if ext_available and self._safe_scrub(ext_ctrl, event, target=target):
                        with self._lock:
                            self._scrub_route = "browser_extension"
                            self._arrow_fallback_step_index = 0
                        return DispatchResult(
                            handled=True,
                            routed_via="browser_extension",
                            latency_ms=self._elapsed_ms(start_s),
                            fallback_used=False,
                            target_app=target,
                        )

                if smtc_ctrl is not None:
                    if not smtc_prechecked:
                        smtc_available, smtc_errored = self._safe_scrub_available(smtc_ctrl)
                    smtc_attempted = smtc_available or smtc_errored
                    if smtc_available and self._safe_scrub(smtc_ctrl, event, target=target):
                        with self._lock:
                            self._scrub_route = "win_smtc"
                            self._arrow_fallback_step_index = 0
                        return DispatchResult(
                            handled=True,
                            routed_via="win_smtc",
                            latency_ms=self._elapsed_ms(start_s),
                            fallback_used=ext_attempted,
                            target_app=target,
                        )

            if self._arrow_seek_controller is not None:
                with self._lock:
                    self._scrub_route = "win32_sendinput_arrow"
                    self._arrow_fallback_step_index = 0
                return DispatchResult(
                    handled=True,
                    routed_via="win32_sendinput_arrow",
                    latency_ms=self._elapsed_ms(start_s),
                    fallback_used=(ext_attempted or smtc_attempted),
                    target_app=target,
                )

            with self._lock:
                self._scrub_route = None
                self._arrow_fallback_step_index = 0
            return DispatchResult(
                handled=False,
                routed_via="none",
                latency_ms=self._elapsed_ms(start_s),
                fallback_used=(ext_attempted or smtc_attempted),
                target_app=target,
            )

        if event.phase == "move":
            if locked_route == "browser_extension":
                if ext_ctrl is not None:
                    ext_available, _ = self._safe_scrub_available(ext_ctrl)
                    if ext_available and self._safe_scrub(ext_ctrl, event, target=target):
                        return DispatchResult(
                            handled=True,
                            routed_via="browser_extension",
                            latency_ms=self._elapsed_ms(start_s),
                            fallback_used=False,
                            target_app=target,
                        )

                # Extension disconnected or failed mid-scrub -> degrade to SMTC or arrow.
                if smtc_ctrl is not None:
                    smtc_available, _ = self._safe_scrub_available(smtc_ctrl)
                    if (
                        smtc_available
                        and self._safe_scrub(smtc_ctrl, event, target=target, phase="start")
                        and self._safe_scrub(smtc_ctrl, event, target=target, phase="move")
                    ):
                        with self._lock:
                            self._scrub_route = "win_smtc"
                        return DispatchResult(
                            handled=True,
                            routed_via="win_smtc",
                            latency_ms=self._elapsed_ms(start_s),
                            fallback_used=True,
                            target_app=target,
                        )

                if self._arrow_seek_controller is not None:
                    with self._lock:
                        self._scrub_route = "win32_sendinput_arrow"
                        self._arrow_fallback_step_index = 0
                    return self._dispatch_arrow_scrub_move(
                        event.delta_seconds,
                        step_s=step_s,
                        target=target,
                        start_s=start_s,
                        fallback_used=True,
                    )

                with self._lock:
                    self._scrub_route = None
                return DispatchResult(
                    handled=False,
                    routed_via="none",
                    latency_ms=self._elapsed_ms(start_s),
                    fallback_used=True,
                    target_app=target,
                )

            if locked_route == "win_smtc":
                ok = False
                if smtc_ctrl is not None:
                    smtc_available, _ = self._safe_scrub_available(smtc_ctrl)
                    if smtc_available:
                        ok = self._safe_scrub(smtc_ctrl, event, target=target)
                return DispatchResult(
                    handled=ok,
                    routed_via="win_smtc" if ok else "none",
                    latency_ms=self._elapsed_ms(start_s),
                    fallback_used=False,
                    target_app=target,
                )

            if locked_route == "win32_sendinput_arrow":
                return self._dispatch_arrow_scrub_move(
                    event.delta_seconds,
                    step_s=step_s,
                    target=target,
                    start_s=start_s,
                    fallback_used=False,
                )

            return DispatchResult(
                handled=False,
                routed_via="none",
                latency_ms=self._elapsed_ms(start_s),
                target_app=target,
            )

        if event.phase == "end":
            with self._lock:
                self._scrub_route = None
                self._arrow_fallback_step_index = 0

            if locked_route == "browser_extension":
                ok = False
                if ext_ctrl is not None:
                    ext_available, _ = self._safe_scrub_available(ext_ctrl)
                    if ext_available:
                        ok = self._safe_scrub(ext_ctrl, event, target=target)
                return DispatchResult(
                    handled=ok,
                    routed_via="browser_extension" if ok else "none",
                    latency_ms=self._elapsed_ms(start_s),
                    target_app=target,
                )

            if locked_route == "win_smtc":
                ok = False
                if smtc_ctrl is not None:
                    smtc_available, _ = self._safe_scrub_available(smtc_ctrl)
                    if smtc_available:
                        ok = self._safe_scrub(smtc_ctrl, event, target=target)
                return DispatchResult(
                    handled=ok,
                    routed_via="win_smtc" if ok else "none",
                    latency_ms=self._elapsed_ms(start_s),
                    target_app=target,
                )

            if locked_route == "win32_sendinput_arrow":
                return DispatchResult(
                    handled=True,
                    routed_via="win32_sendinput_arrow",
                    latency_ms=self._elapsed_ms(start_s),
                    target_app=target,
                )

            return DispatchResult(
                handled=False,
                routed_via="none",
                latency_ms=self._elapsed_ms(start_s),
                target_app=target,
            )

        return DispatchResult(
            handled=False,
            routed_via="none",
            latency_ms=self._elapsed_ms(start_s),
            target_app=target,
        )

    def _dispatch_arrow_scrub_move(
        self,
        delta_seconds: float,
        *,
        step_s: float,
        target: str,
        start_s: float,
        fallback_used: bool,
    ) -> DispatchResult:
        if self._arrow_seek_controller is None:
            return DispatchResult(
                handled=False,
                routed_via="none",
                latency_ms=self._elapsed_ms(start_s),
                fallback_used=fallback_used,
                target_app=target,
            )

        target_step = int(delta_seconds / step_s)
        last_cmd: MediaCommand | None = None
        keys_sent = 0
        max_keys_per_frame = 2

        while keys_sent < max_keys_per_frame:
            with self._lock:
                current_step = self._arrow_fallback_step_index
                if current_step < target_step:
                    cmd = MediaCommand.SEEK_FORWARD
                    next_step = current_step + 1
                elif current_step > target_step:
                    cmd = MediaCommand.SEEK_BACKWARD
                    next_step = current_step - 1
                else:
                    break

            if not self._safe_supports(self._arrow_seek_controller, cmd):
                break
            try:
                ok = bool(self._arrow_seek_controller.send_command(cmd, target_app=target))
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "ArrowSeekController.send_command(%s) raised: %s",
                    cmd.value,
                    exc,
                )
                ok = False
            if not ok:
                break

            with self._lock:
                self._arrow_fallback_step_index = next_step
            last_cmd = cmd
            keys_sent += 1

        return DispatchResult(
            handled=True,
            routed_via="win32_sendinput_arrow",
            latency_ms=self._elapsed_ms(start_s),
            fallback_used=fallback_used,
            command=last_cmd,
            target_app=target,
        )

    def _safe_scrub_available(self, controller: ScrubController) -> tuple[bool, bool]:
        try:
            return bool(controller.is_available), False
        except Exception as exc:  # noqa: BLE001
            logger.warning("ScrubController.is_available raised: %s", exc)
            return False, True

    def _safe_scrub(
        self,
        controller: ScrubController,
        event: SeekScrubEvent,
        *,
        target: str,
        phase: SeekScrubPhase | None = None,
    ) -> bool:
        effective_phase = event.phase if phase is None else phase
        try:
            return bool(
                controller.scrub(
                    effective_phase,
                    event.delta_seconds,
                    normalized_delta=event.normalized_delta,
                    target_app=target,
                )
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("ScrubController.scrub(%s) raised: %s", effective_phase, exc)
            return False

    def _dispatch_toggle_mute(
        self,
        *,
        target: str,
        fallback_to_master: bool,
        extension_attempted: bool,
        start_s: float,
    ) -> DispatchResult:
        audio_health = getattr(self._audio_controller, "health", SystemHealthState.OK)
        audio_unavailable = audio_health == SystemHealthState.AUDIO_UNAVAILABLE

        if not audio_unavailable:
            try:
                self._audio_controller.toggle_mute(
                    target,
                    fallback_to_master=fallback_to_master,
                )
                return DispatchResult(
                    handled=True,
                    routed_via="pycaw_wasapi",
                    latency_ms=self._elapsed_ms(start_s),
                    fallback_used=extension_attempted,
                    command=MediaCommand.TOGGLE_MUTE,
                    target_app=target,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("AudioController.toggle_mute failed: %s", exc)
                audio_unavailable = True

        if (
            audio_unavailable
            and self._mute_fallback_to_sendinput
            and self._safe_supports(self._media_controller, MediaCommand.TOGGLE_MUTE)
        ):
            try:
                ok = bool(
                    self._media_controller.send_command(
                        MediaCommand.TOGGLE_MUTE,
                        target_app=target,
                    )
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("SendInput fallback for TOGGLE_MUTE failed: %s", exc)
                ok = False
            return DispatchResult(
                handled=ok,
                routed_via="win32_sendinput" if ok else "none",
                latency_ms=self._elapsed_ms(start_s),
                fallback_used=True,
                command=MediaCommand.TOGGLE_MUTE,
                target_app=target,
            )

        return DispatchResult(
            handled=False,
            routed_via="none",
            latency_ms=self._elapsed_ms(start_s),
            fallback_used=extension_attempted,
            command=MediaCommand.TOGGLE_MUTE,
            target_app=target,
        )

    def _try_extension_command(
        self,
        extension_ctrl: MediaController,
        cmd: MediaCommand,
        target: str,
    ) -> bool:
        executor = self._get_extension_executor()
        future = executor.submit(extension_ctrl.send_command, cmd, target_app=target)
        try:
            return bool(future.result(timeout=self._extension_timeout_s))
        except FuturesTimeoutError:
            future.cancel()
            logger.warning(
                "Browser extension controller timed out (>%.0f ms) for %s; falling back to OS.",
                self._extension_timeout_s * 1000.0,
                cmd.value,
            )
            return False
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Browser extension controller failed for %s (%s); falling back to OS.",
                cmd.value,
                exc,
            )
            return False

    def _get_extension_executor(self) -> ThreadPoolExecutor:
        with self._lock:
            if self._extension_executor is None:
                self._extension_executor = ThreadPoolExecutor(
                    max_workers=2,
                    thread_name_prefix="ExtensionHook",
                )
            return self._extension_executor

    def _safe_supports(self, controller: MediaController, cmd: MediaCommand) -> bool:
        try:
            return bool(controller.supports(cmd))
        except Exception as exc:  # noqa: BLE001
            logger.debug("Controller.supports(%s) raised: %s", cmd.value, exc)
            return False

    def _safe_supports_target(self, controller: object, target: str) -> bool:
        checker = getattr(controller, "supports_target", None)
        if not callable(checker):
            return True
        try:
            return bool(checker(target))
        except Exception as exc:  # noqa: BLE001
            logger.debug("Controller.supports_target(%s) raised: %s", target, exc)
            return False

    def _safe_active_session_app_id(self, controller: object) -> str | None:
        getter = getattr(controller, "get_active_session_app_id", None)
        if not callable(getter):
            return None
        try:
            raw = getter()
        except Exception as exc:  # noqa: BLE001
            logger.debug("Controller.get_active_session_app_id() raised: %s", exc)
            return None
        if not isinstance(raw, str):
            return None
        cleaned = raw.strip()
        return cleaned or None

    def _elapsed_ms(self, start_s: float) -> float:
        return max(0.0, (self._clock_s() - start_s) * 1000.0)

    def _record_dispatch(self, event: DomainEvent, result: DispatchResult) -> None:
        with self._lock:
            self._last_result = result

        if self._event_publisher is not None:
            record_route = getattr(self._event_publisher, "record_route", None)
            if callable(record_route):
                try:
                    record_route(event, result.routed_via)
                except Exception as exc:  # noqa: BLE001
                    logger.debug("EventPublisher.record_route failed: %s", exc)

        if self._on_dispatch is not None:
            try:
                self._on_dispatch(event, result)
            except Exception as exc:  # noqa: BLE001
                logger.debug("on_dispatch callback failed: %s", exc)

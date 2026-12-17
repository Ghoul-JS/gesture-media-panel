"""Adaptive FPS scheduler and VisionWorker orchestrator (VIS-REQ-04, 06, 07, 08, 09, 10)."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from enum import Enum
from pathlib import Path
from typing import Protocol, runtime_checkable

from gesture_media_panel.application.model_manager import ModelManager
from gesture_media_panel.domain.events import (
    DomainEvent,
    MediaCommandEvent,
    SeekScrubEvent,
    SystemStatusEvent,
    VolumeSetEvent,
)
from gesture_media_panel.domain.fsm import GestureFSM
from gesture_media_panel.domain.models import (
    AppConfig,
    AudioState,
    CameraConfig,
    FSMState,
    SystemHealthState,
)
from gesture_media_panel.ports.audio import AudioController
from gesture_media_panel.ports.telemetry import EventPublisher
from gesture_media_panel.ports.vision import VisionSource

logger = logging.getLogger(__name__)

DEFAULT_MAX_CONSECUTIVE_READ_FAILURES: int = 5
DEFAULT_BACKOFF_SCHEDULE_S: tuple[float, ...] = (2.0, 5.0, 10.0)


@runtime_checkable
class CommandDispatcherPort(Protocol):
    """Application-layer sink contract fulfilled by CommandDispatcher (Phase 4)."""

    def dispatch(self, event: DomainEvent) -> None: ...


class SchedulerMode(str, Enum):
    """Operating cadence modes of AdaptiveFPSScheduler."""

    PAUSED = "PAUSED"
    IDLE = "IDLE"
    ACTIVE = "ACTIVE"


class AdaptiveFPSScheduler:
    """Regulates vision loop cadence: 0 Hz PAUSED, 10-12 Hz IDLE, 25-30 Hz ACTIVE."""

    def __init__(self, camera_config: CameraConfig | None = None) -> None:
        cfg = camera_config or CameraConfig()
        self._idle_fps: int = cfg.idle_fps
        self._active_fps: int = cfg.active_fps
        self._idle_downgrade_ms: int = cfg.idle_downgrade_ms
        self._mode: SchedulerMode = SchedulerMode.IDLE
        self._last_hand_seen_ms: int | None = None

    @property
    def mode(self) -> SchedulerMode:
        return self._mode

    @property
    def target_fps(self) -> int:
        if self._mode == SchedulerMode.PAUSED:
            return 0
        if self._mode == SchedulerMode.ACTIVE:
            return self._active_fps
        return self._idle_fps

    @property
    def target_period_s(self) -> float | None:
        fps = self.target_fps
        if fps <= 0:
            return None
        return 1.0 / float(fps)

    def update_config(self, camera_config: CameraConfig) -> None:
        """Hot-apply updated idle/active FPS and downgrade timeout."""
        self._idle_fps = camera_config.idle_fps
        self._active_fps = camera_config.active_fps
        self._idle_downgrade_ms = camera_config.idle_downgrade_ms

    def set_paused(self, paused: bool) -> None:
        """Switch scheduler into or out of 0 Hz PAUSED mode."""
        if paused:
            self._mode = SchedulerMode.PAUSED
            self._last_hand_seen_ms = None
        elif self._mode == SchedulerMode.PAUSED:
            self._mode = SchedulerMode.IDLE
            self._last_hand_seen_ms = None

    def reset(self) -> None:
        """Reset back to IDLE with no remembered hand presence timestamp."""
        if self._mode != SchedulerMode.PAUSED:
            self._mode = SchedulerMode.IDLE
        self._last_hand_seen_ms = None

    def record_frame(
        self,
        *,
        hand_present: bool,
        timestamp_ms: int,
        fsm_state: FSMState = FSMState.IDLE,
    ) -> SchedulerMode:
        """Update mode immediately on hand presence or downgrade after idle_downgrade_ms."""
        if self._mode == SchedulerMode.PAUSED:
            return self._mode

        if hand_present:
            self._last_hand_seen_ms = timestamp_ms
            self._mode = SchedulerMode.ACTIVE
            return self._mode

        if fsm_state in (FSMState.ARMED, FSMState.ACTIVE_VOLUME, FSMState.ACTIVE_SEEK):
            self._mode = SchedulerMode.ACTIVE
            return self._mode

        if self._last_hand_seen_ms is None:
            self._mode = SchedulerMode.IDLE
            return self._mode

        elapsed_without_hand_ms = timestamp_ms - self._last_hand_seen_ms
        if elapsed_without_hand_ms >= self._idle_downgrade_ms:
            self._mode = SchedulerMode.IDLE
        else:
            self._mode = SchedulerMode.ACTIVE
        return self._mode

    def compute_sleep_s(self, iter_elapsed_s: float) -> float | None:
        """Return remaining interruptible sleep duration for the current iteration."""
        period = self.target_period_s
        if period is None:
            return None
        return max(0.0, period - max(0.0, iter_elapsed_s))


class VisionOrchestrator:
    """Dedicated VisionWorker coordinator managing capture, FSM, dispatch, and resilience."""

    def __init__(
        self,
        *,
        vision_source: VisionSource,
        config: AppConfig | None = None,
        model_manager: ModelManager | None = None,
        fsm: GestureFSM | None = None,
        command_dispatcher: CommandDispatcherPort | None = None,
        audio_controller: AudioController | None = None,
        event_publisher: EventPublisher | None = None,
        shutdown_event: threading.Event | None = None,
        start_paused: bool = False,
        max_consecutive_read_failures: int = DEFAULT_MAX_CONSECUTIVE_READ_FAILURES,
        backoff_schedule_s: tuple[float, ...] = DEFAULT_BACKOFF_SCHEDULE_S,
        clock_s: Callable[[], float] | None = None,
    ) -> None:
        if max_consecutive_read_failures < 1:
            raise ValueError("max_consecutive_read_failures must be >= 1")
        if not backoff_schedule_s or any(delay <= 0.0 for delay in backoff_schedule_s):
            raise ValueError("backoff_schedule_s must be a non-empty tuple of positive seconds")

        self._vision_source = vision_source
        self._config = config or AppConfig()
        self._model_manager = model_manager
        self._fsm = fsm or GestureFSM(
            self._config,
            initial_state=FSMState.DISABLED if start_paused else FSMState.IDLE,
        )
        self._command_dispatcher = command_dispatcher
        self._audio_controller = audio_controller
        self._event_publisher = event_publisher
        self._shutdown_event = shutdown_event
        self._clock_s: Callable[[], float] = clock_s or time.monotonic

        self._max_consecutive_read_failures = int(max_consecutive_read_failures)
        self._backoff_schedule_s = tuple(float(d) for d in backoff_schedule_s)

        self._scheduler = AdaptiveFPSScheduler(self._config.camera)
        if start_paused:
            self._scheduler.set_paused(True)
            self._fsm.disable()

        self._lock = threading.RLock()
        self._wakeup_event = threading.Event()
        self._stop_event = threading.Event()
        self._camera_released_event = threading.Event()
        if start_paused:
            self._camera_released_event.set()

        self._paused: bool = start_paused
        self._health: SystemHealthState = (
            SystemHealthState.PAUSED if start_paused else SystemHealthState.OK
        )
        self._last_announced_health: SystemHealthState | None = None
        self._model_path: Path | None = None
        self._model_missing_announced: bool = False
        self._pending_camera_config: CameraConfig | None = None

        self._consecutive_read_failures: int = 0
        self._backoff_index: int = 0
        self._next_retry_at_s: float | None = None
        self._thread: threading.Thread | None = None

    @property
    def health(self) -> SystemHealthState:
        with self._lock:
            return self._health

    @property
    def fsm_state(self) -> FSMState:
        with self._lock:
            return self._fsm.state

    @property
    def is_paused(self) -> bool:
        with self._lock:
            return self._paused

    @property
    def camera_enabled(self) -> bool:
        with self._lock:
            return not self._paused

    @property
    def config(self) -> AppConfig:
        with self._lock:
            return self._config

    @property
    def scheduler(self) -> AdaptiveFPSScheduler:
        return self._scheduler

    @property
    def current_target_fps(self) -> int:
        return self._scheduler.target_fps

    @property
    def consecutive_read_failures(self) -> int:
        with self._lock:
            return self._consecutive_read_failures

    @property
    def next_retry_at_s(self) -> float | None:
        with self._lock:
            return self._next_retry_at_s

    @property
    def is_worker_alive(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    def start(self) -> None:
        """Start the dedicated VisionWorker background thread (idempotent)."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._wakeup_event.clear()
            self._thread = threading.Thread(
                target=self._worker_loop,
                name="VisionWorker",
                daemon=True,
            )
            self._thread.start()

    def stop(self, *, timeout_s: float = 2.0) -> None:
        """Signal VisionWorker to stop, release webcam hardware, and close HandTracker."""
        self._stop_event.set()
        self._wakeup_event.set()

        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout_s)
        self._thread = None

        # Guarantee hardware release + tracker close even if worker was never started
        self._close_vision_source()

    def pause(self) -> None:
        """Pause vision processing, cancel any backoff, and wake worker to run cap.release()."""
        with self._lock:
            self._paused = True
            self._consecutive_read_failures = 0
            self._backoff_index = 0
            self._next_retry_at_s = None
            self._scheduler.set_paused(True)
            self._fsm.disable()
            self._health = SystemHealthState.PAUSED
            if not self._vision_source.is_running:
                self._camera_released_event.set()
            else:
                self._camera_released_event.clear()
        self._wakeup_event.set()

    def wait_until_camera_released(self, timeout_s: float = 1.0) -> bool:
        """Block up to timeout_s until VisionWorker has completed cap.release()."""
        return self._camera_released_event.wait(timeout=timeout_s)

    def resume(self) -> None:
        """Resume camera capture cleanly with reset smoothers and zeroed backoff."""
        wakeup = True
        with self._lock:
            if (
                not self._paused
                and self._vision_source.is_running
                and self._health == SystemHealthState.OK
            ):
                if self._fsm.state == FSMState.DISABLED:
                    self._fsm.enable()
                else:
                    wakeup = False
            else:
                was_paused = self._paused
                self._paused = False
                self._consecutive_read_failures = 0
                self._backoff_index = 0
                self._next_retry_at_s = None
                self._model_missing_announced = False
                self._scheduler.set_paused(False)
                self._scheduler.reset()
                if self._vision_source.is_running and self._health in (
                    SystemHealthState.OK,
                    SystemHealthState.PAUSED,
                ):
                    self._health = SystemHealthState.OK
                    if self._fsm.state == FSMState.DISABLED:
                        self._fsm.enable()
                elif was_paused or self._health != SystemHealthState.OK:
                    self._fsm.disable()
        if wakeup:
            self._wakeup_event.set()

    def toggle_pause(self) -> bool:
        """Toggle pause/resume and return new camera_enabled state."""
        with self._lock:
            currently_paused = self._paused
        if currently_paused:
            self.resume()
            return True
        self.pause()
        return False

    def retry_now(self) -> None:
        """Cancel pending CAMERA_BUSY/MODEL_MISSING wait and attempt recovery immediately."""
        with self._lock:
            self._paused = False
            self._consecutive_read_failures = 0
            self._backoff_index = 0
            self._next_retry_at_s = None
            self._model_missing_announced = False
            self._scheduler.set_paused(False)
            self._scheduler.reset()
        self._wakeup_event.set()

    def update_config(self, config: AppConfig) -> None:
        """Hot-apply validated AppConfig across FSM, scheduler, and VisionSource."""
        with self._lock:
            self._config = config
            self._fsm.update_config(config)
            self._scheduler.update_config(config.camera)
            self._pending_camera_config = config.camera
        self._wakeup_event.set()

    def _is_stopping(self) -> bool:
        return self._stop_event.is_set() or (
            self._shutdown_event is not None and self._shutdown_event.is_set()
        )

    def _now_ms(self) -> int:
        return int(self._clock_s() * 1000.0)

    def _get_audio_state(self) -> AudioState:
        if self._audio_controller is not None:
            try:
                return self._audio_controller.get_state()
            except Exception as exc:  # noqa: BLE001
                logger.debug("AudioController.get_state() failed: %s", exc)
        target = self._config.volume.target_app
        return AudioState(
            configured_target=target,
            effective_target=target,
            volume=0.5,
            muted=False,
            available_sessions=(),
        )

    def _publish_status(
        self,
        *,
        health: SystemHealthState,
        code: str,
        message: str,
        recoverable: bool = True,
    ) -> None:
        if self._event_publisher is None:
            return
        status_event = SystemStatusEvent(
            timestamp_ms=self._now_ms(),
            health=health,
            fsm_state=self._fsm.state,
            code=code,
            message=message,
            recoverable=recoverable,
        )
        self._event_publisher.publish_event(status_event)
        self._publish_snapshot(health=health)

    def _publish_snapshot(self, *, health: SystemHealthState | None = None) -> None:
        if self._event_publisher is None:
            return
        effective_health = health if health is not None else self._health
        preview_active = bool(self._event_publisher.has_preview_subscribers())
        self._event_publisher.publish_state_snapshot(
            health=effective_health,
            fsm_state=self._fsm.state,
            camera_enabled=not self._paused,
            preview_active=preview_active,
            audio_state=self._get_audio_state(),
            config=self._config,
        )

    def _stop_camera_only(self) -> None:
        try:
            self._vision_source.stop()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Ignoring error while stopping VisionSource: %s", exc)
        finally:
            self._camera_released_event.set()

    def _close_vision_source(self) -> None:
        close_fn = getattr(self._vision_source, "close", None)
        try:
            if callable(close_fn):
                close_fn()
            else:
                self._vision_source.stop()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Ignoring error while closing VisionSource: %s", exc)
        finally:
            self._camera_released_event.set()

    def _enter_camera_error(
        self,
        *,
        reason: str,
        disconnected: bool = False,
    ) -> float:
        now_s = self._clock_s()
        self._stop_camera_only()
        with self._lock:
            self._fsm.disable()
            self._scheduler.reset()
            self._consecutive_read_failures = 0
            health = (
                SystemHealthState.CAMERA_DISCONNECTED
                if disconnected
                else SystemHealthState.CAMERA_BUSY
            )
            delay_s = self._backoff_schedule_s[
                min(self._backoff_index, len(self._backoff_schedule_s) - 1)
            ]
            self._backoff_index = min(self._backoff_index + 1, len(self._backoff_schedule_s) - 1)
            self._next_retry_at_s = now_s + delay_s
            self._health = health
            self._last_announced_health = health

        logger.warning(
            "Vision entered %s (%s); retrying in %.1fs.",
            health.value,
            reason,
            delay_s,
        )
        self._publish_status(
            health=health,
            code=health.value,
            message=f"{reason} (retrying in {delay_s:.0f}s)",
            recoverable=True,
        )
        return delay_s

    def _apply_pending_camera_config(self) -> None:
        with self._lock:
            pending = self._pending_camera_config
            self._pending_camera_config = None
        if pending is None:
            return
        try:
            self._vision_source.update_config(pending)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Hot update of VisionSource config failed: %s", exc)

    def _ensure_model_ready(self) -> bool:
        if self._model_manager is None or self._model_path is not None:
            return True

        result = self._model_manager.ensure_model()
        if not result.available or result.model_path is None:
            if self._vision_source.is_running:
                self._stop_camera_only()
            with self._lock:
                self._fsm.disable()
                self._scheduler.reset()
                self._health = SystemHealthState.MODEL_MISSING
                should_announce = not self._model_missing_announced
                self._model_missing_announced = True
                self._last_announced_health = SystemHealthState.MODEL_MISSING
            if should_announce:
                self._publish_status(
                    health=SystemHealthState.MODEL_MISSING,
                    code="MODEL_MISSING",
                    message=result.error_message or "MediaPipe HandLandmarker model is missing.",
                    recoverable=True,
                )
            return False

        self._model_path = result.model_path
        self._model_missing_announced = False
        set_model_path = getattr(self._vision_source, "set_model_path", None)
        if callable(set_model_path):
            set_model_path(result.model_path)
        return True

    def run_once(self) -> float | None:
        """Execute a single VisionWorker step; returns interruptible sleep timeout (or None)."""
        if self._is_stopping():
            self._stop_camera_only()
            return 0.0

        self._apply_pending_camera_config()

        # 1. Paused state: release camera immediately, 0 Hz, zero frame grabs
        with self._lock:
            paused = self._paused
        if paused:
            if self._vision_source.is_running:
                self._stop_camera_only()
            else:
                self._camera_released_event.set()
            with self._lock:
                self._fsm.disable()
                self._scheduler.set_paused(True)
                self._health = SystemHealthState.PAUSED
                announce = self._last_announced_health != SystemHealthState.PAUSED
                self._last_announced_health = SystemHealthState.PAUSED
            if announce:
                self._publish_status(
                    health=SystemHealthState.PAUSED,
                    code="PAUSED",
                    message="Camera paused and hardware handle released.",
                    recoverable=True,
                )
            return None

        # 2. Ensure MediaPipe model is provisioned before touching webcam
        if not self._ensure_model_ready():
            return None

        # 3. Open camera on initial boot, resume, or after CAMERA_BUSY backoff expires
        recovering_from_error = False
        if not self._vision_source.is_running:
            now_s = self._clock_s()
            with self._lock:
                next_retry = self._next_retry_at_s
                camera_cfg = self._config.camera
                recovering_from_error = self._health in (
                    SystemHealthState.CAMERA_BUSY,
                    SystemHealthState.CAMERA_DISCONNECTED,
                )

            if next_retry is not None and now_s < next_retry:
                return max(0.0, next_retry - now_s)

            try:
                self._vision_source.start(camera_cfg)
                self._camera_released_event.clear()
            except Exception as exc:  # noqa: BLE001
                disconnected = isinstance(exc, FileNotFoundError) or bool(
                    getattr(exc, "disconnected", False)
                )
                return self._enter_camera_error(reason=str(exc), disconnected=disconnected)

            if not recovering_from_error:
                with self._lock:
                    self._consecutive_read_failures = 0
                    self._backoff_index = 0
                    self._next_retry_at_s = None
                    self._scheduler.set_paused(False)
                    self._scheduler.reset()
                    self._fsm.disable()
                    self._fsm.enable()
                    self._health = SystemHealthState.OK
                    announce = self._last_announced_health != SystemHealthState.OK
                    self._last_announced_health = SystemHealthState.OK
                if announce:
                    self._publish_status(
                        health=SystemHealthState.OK,
                        code="OK",
                        message="Camera active.",
                        recoverable=True,
                    )

        # Enforce invariant: a running, unpaused camera outside error recovery must
        # never stay in PAUSED health or DISABLED FSM state (e.g. rapid pause->resume).
        if not paused and self._vision_source.is_running and not recovering_from_error:
            announce_ok = False
            re_enabled_fsm = False
            with self._lock:
                if self._health == SystemHealthState.PAUSED:
                    self._health = SystemHealthState.OK
                if self._health == SystemHealthState.OK:
                    if self._fsm.state == FSMState.DISABLED:
                        self._fsm.enable()
                        re_enabled_fsm = True
                    if self._last_announced_health != SystemHealthState.OK:
                        self._last_announced_health = SystemHealthState.OK
                        announce_ok = True
            if announce_ok:
                self._publish_status(
                    health=SystemHealthState.OK,
                    code="OK",
                    message="Camera active.",
                    recoverable=True,
                )
            elif re_enabled_fsm:
                self._publish_snapshot(health=SystemHealthState.OK)

        # 4. Capture, infer, process FSM (always including hand_present=False), dispatch, publish
        iter_start_s = self._clock_s()
        need_preview = bool(
            self._event_publisher is not None and self._event_publisher.has_preview_subscribers()
        )
        try:
            captured = self._vision_source.read_hand_frame(encode_preview_jpeg=need_preview)
        except Exception as exc:  # noqa: BLE001
            if recovering_from_error:
                return self._enter_camera_error(
                    reason=f"Camera recovery read failed: {exc}",
                    disconnected=False,
                )
            with self._lock:
                self._consecutive_read_failures += 1
                failures = self._consecutive_read_failures
            if failures >= self._max_consecutive_read_failures:
                return self._enter_camera_error(
                    reason=(
                        f"Camera failed {failures} consecutive reads "
                        f"({exc})"
                    ),
                    disconnected=False,
                )
            elapsed_s = self._clock_s() - iter_start_s
            return self._scheduler.compute_sleep_s(elapsed_s)

        # Valid frame read succeeded!
        if recovering_from_error:
            with self._lock:
                self._consecutive_read_failures = 0
                self._backoff_index = 0
                self._next_retry_at_s = None
                self._scheduler.set_paused(False)
                self._scheduler.reset()
                self._fsm.disable()
                self._fsm.enable()
                self._health = SystemHealthState.OK
                self._last_announced_health = SystemHealthState.OK
            self._publish_status(
                health=SystemHealthState.OK,
                code="OK",
                message="Camera recovered.",
                recoverable=True,
            )
        else:
            with self._lock:
                self._consecutive_read_failures = 0

        hand_frame = captured.hand_frame
        audio_state = self._get_audio_state()
        with self._lock:
            fsm_output = self._fsm.process_frame(hand_frame, audio_state)
            self._scheduler.record_frame(
                hand_present=hand_frame.hand_present,
                timestamp_ms=hand_frame.timestamp_ms,
                fsm_state=fsm_output.state,
            )
            current_health = self._health

        for event in fsm_output.events:
            if (
                self._command_dispatcher is not None
                and isinstance(event, (VolumeSetEvent, MediaCommandEvent, SeekScrubEvent))
            ):
                self._command_dispatcher.dispatch(event)
            if self._event_publisher is not None:
                self._event_publisher.publish_event(event)

        if self._event_publisher is not None:
            if fsm_output.state != fsm_output.previous_state:
                self._publish_snapshot(health=current_health)

            if self._event_publisher.has_telemetry_subscribers():
                latency_ms = max(0.0, (self._clock_s() - iter_start_s) * 1000.0)
                self._event_publisher.publish_landmarks(
                    hand_frame,
                    health=current_health,
                    fsm_state=fsm_output.state,
                    candidate_gesture=fsm_output.candidate_gesture,
                    hold_progress=fsm_output.hold_progress,
                    pinch_ratio=fsm_output.pinch_ratio,
                    audio_state=audio_state,
                    latency_ms=latency_ms,
                )

            if captured.preview_jpeg is not None:
                self._event_publisher.publish_preview_jpeg(
                    captured.preview_jpeg,
                    hand_frame.timestamp_ms,
                )

        elapsed_s = self._clock_s() - iter_start_s
        return self._scheduler.compute_sleep_s(elapsed_s)

    def _worker_loop(self) -> None:
        logger.info("VisionWorker thread started.")
        try:
            while not self._is_stopping():
                # Clear before reading state to prevent lost wakeups across concurrent calls
                self._wakeup_event.clear()
                timeout = self.run_once()
                if self._is_stopping():
                    break
                if timeout is None:
                    self._wakeup_event.wait()
                elif timeout > 0.0:
                    self._wakeup_event.wait(timeout=timeout)
        finally:
            self._close_vision_source()
            logger.info("VisionWorker thread stopped cleanly.")

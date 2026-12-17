"""Unit and threaded tests for AdaptiveFPSScheduler and VisionOrchestrator (VIS-REQ-04..10)."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest

from fixtures.hand_landmarks import (
    make_hand_frame,
    make_open_palm,
    make_pinch_hand,
    make_victory_hand,
)
from gesture_media_panel.application.model_manager import (
    MIN_MODEL_SIZE_BYTES,
    ModelManager,
)
from gesture_media_panel.application.vision_orchestrator import (
    AdaptiveFPSScheduler,
    SchedulerMode,
    VisionOrchestrator,
)
from gesture_media_panel.domain.events import (
    DomainEvent,
    HandFrame,
    MediaCommandEvent,
    SystemStatusEvent,
)
from gesture_media_panel.domain.models import (
    AppConfig,
    AudioState,
    CameraConfig,
    FSMState,
    GestureType,
    MediaCommand,
    NowPlayingTrack,
    SystemHealthState,
)
from gesture_media_panel.ports.vision import CapturedVisionFrame


class _FakeVisionSource:
    def __init__(self, clock_ms) -> None:
        self._clock_ms = clock_ms
        self._running = False
        self.start_calls: list[CameraConfig] = []
        self.stop_calls: int = 0
        self.close_calls: int = 0
        self.update_config_calls: list[CameraConfig] = []
        self.model_paths: list[Path] = []
        self.read_calls: int = 0
        self.encode_preview_flags: list[bool] = []

        self.fail_start: bool = False
        self.fail_reads: bool = False
        self.next_frames: list[CapturedVisionFrame] = []
        self.default_hand_present: bool = False
        self.default_preview_bytes: bytes | None = b"\xff\xd8JPEG\xff\xd9"
        self._frame_id = 0

    @property
    def is_running(self) -> bool:
        return self._running

    def set_model_path(self, model_path: str | Path) -> None:
        self.model_paths.append(Path(model_path))

    def start(self, config: CameraConfig) -> None:
        self.start_calls.append(config)
        if self.fail_start:
            self._running = False
            raise RuntimeError("Camera device busy")
        self._running = True

    def stop(self) -> None:
        self.stop_calls += 1
        self._running = False

    def close(self) -> None:
        self.close_calls += 1
        self._running = False

    def update_config(self, config: CameraConfig) -> None:
        self.update_config_calls.append(config)

    def read_hand_frame(self, *, encode_preview_jpeg: bool = False) -> CapturedVisionFrame:
        self.read_calls += 1
        self.encode_preview_flags.append(encode_preview_jpeg)
        if self.fail_reads:
            raise RuntimeError("Frame grab returned False")
        if self.next_frames:
            frame = self.next_frames.pop(0)
            if encode_preview_jpeg and frame.preview_jpeg is None:
                return CapturedVisionFrame(
                    hand_frame=frame.hand_frame,
                    preview_jpeg=self.default_preview_bytes,
                )
            return frame

        self._frame_id += 1
        ts = self._clock_ms()
        landmarks = make_open_palm() if self.default_hand_present else None
        hf = make_hand_frame(landmarks, timestamp_ms=ts, frame_id=self._frame_id)
        return CapturedVisionFrame(
            hand_frame=hf,
            preview_jpeg=self.default_preview_bytes if encode_preview_jpeg else None,
        )


class _SpyPublisher:
    def __init__(self, *, telemetry: bool = False, preview: bool = False) -> None:
        self.telemetry_enabled = telemetry
        self.preview_enabled = preview
        self.landmarks_published: list[dict[str, Any]] = []
        self.events_published: list[DomainEvent] = []
        self.snapshots_published: list[dict[str, Any]] = []
        self.previews_published: list[tuple[bytes, int]] = []

    def has_telemetry_subscribers(self) -> bool:
        return self.telemetry_enabled

    def has_preview_subscribers(self) -> bool:
        return self.preview_enabled

    def publish_landmarks(
        self,
        hand_frame: HandFrame,
        *,
        health: SystemHealthState,
        fsm_state: FSMState,
        candidate_gesture: GestureType,
        hold_progress: float,
        pinch_ratio: float | None,
        audio_state: AudioState,
        latency_ms: float = 0.0,
    ) -> None:
        self.landmarks_published.append(
            {
                "hand_frame": hand_frame,
                "health": health,
                "fsm_state": fsm_state,
                "candidate_gesture": candidate_gesture,
                "hold_progress": hold_progress,
                "pinch_ratio": pinch_ratio,
                "audio_state": audio_state,
                "latency_ms": latency_ms,
            }
        )

    def publish_event(self, event: DomainEvent) -> None:
        self.events_published.append(event)

    def publish_state_snapshot(
        self,
        *,
        health: SystemHealthState,
        fsm_state: FSMState,
        camera_enabled: bool,
        preview_active: bool,
        audio_state: AudioState,
        config: AppConfig,
        extension_connected: bool = False,
    ) -> None:
        self.snapshots_published.append(
            {
                "health": health,
                "fsm_state": fsm_state,
                "camera_enabled": camera_enabled,
                "preview_active": preview_active,
                "audio_state": audio_state,
                "config": config,
            }
        )

    def publish_now_playing(self, track: NowPlayingTrack | None) -> None:
        pass

    def publish_preview_jpeg(self, jpeg_bytes: bytes, timestamp_ms: int) -> None:
        self.previews_published.append((jpeg_bytes, timestamp_ms))


class _SpyDispatcher:
    def __init__(self) -> None:
        self.dispatched: list[DomainEvent] = []

    def dispatch(self, event: DomainEvent) -> None:
        self.dispatched.append(event)


class _FakeAudioController:
    def __init__(self, volume: float = 0.5) -> None:
        self.volume = volume

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def set_volume(
        self, level_scalar: float, target_app: str, *, fallback_to_master: bool = True
    ) -> None:
        self.volume = level_scalar

    def toggle_mute(self, target_app: str, *, fallback_to_master: bool = True) -> None:
        pass

    def set_mute(self, muted: bool, target_app: str, *, fallback_to_master: bool = True) -> None:
        pass

    def select_target(self, target_app: str, *, fallback_to_master: bool = True) -> AudioState:
        return self.get_state()

    def get_state(self) -> AudioState:
        return AudioState(
            configured_target="master",
            effective_target="master",
            volume=self.volume,
            muted=False,
        )

    def list_sessions(self) -> tuple[Any, ...]:
        return ()


def test_adaptive_fps_scheduler_transitions_idle_active_and_paused() -> None:
    scheduler = AdaptiveFPSScheduler(
        CameraConfig(idle_fps=12, active_fps=30, idle_downgrade_ms=2000)
    )

    assert scheduler.mode == SchedulerMode.IDLE
    assert scheduler.target_fps == 12
    assert scheduler.target_period_s == pytest.approx(1.0 / 12.0)

    # Immediate promotion on hand presence (VIS-REQ-06 Escenario 6.2)
    mode = scheduler.record_frame(hand_present=True, timestamp_ms=1000)
    assert mode == SchedulerMode.ACTIVE
    assert scheduler.target_fps == 30
    assert scheduler.target_period_s <= 0.040

    # Stays ACTIVE while absence < 2000 ms
    mode = scheduler.record_frame(hand_present=False, timestamp_ms=2500)
    assert mode == SchedulerMode.ACTIVE
    assert scheduler.target_fps == 30

    # Downgrades to IDLE after >= 2000 ms (VIS-REQ-06 Escenario 6.1: 2.1 s)
    mode = scheduler.record_frame(hand_present=False, timestamp_ms=3100)
    assert mode == SchedulerMode.IDLE
    assert 10 <= scheduler.target_fps <= 12

    # Immediate re-promotion on next hand frame
    mode = scheduler.record_frame(hand_present=True, timestamp_ms=3183)
    assert mode == SchedulerMode.ACTIVE
    assert scheduler.target_fps == 30

    # PAUSED -> 0 Hz
    scheduler.set_paused(True)
    assert scheduler.mode == SchedulerMode.PAUSED
    assert scheduler.target_fps == 0
    assert scheduler.target_period_s is None
    assert scheduler.compute_sleep_s(0.01) is None


def test_orchestrator_adaptive_fps_downgrade_and_instant_promotion(fake_clock) -> None:
    vision = _FakeVisionSource(fake_clock.monotonic_ms)
    orch = VisionOrchestrator(
        vision_source=vision,
        config=AppConfig(camera=CameraConfig(idle_fps=12, active_fps=30, idle_downgrade_ms=2000)),
        clock_s=fake_clock.monotonic,
    )

    # Frame 1: hand present -> immediate 30 Hz
    vision.default_hand_present = True
    sleep_active = orch.run_once()
    assert orch.current_target_fps == 30
    assert sleep_active is not None and sleep_active <= (1.0 / 30.0) + 1e-9

    # 2.1 s without hand -> downgrades to 12 Hz
    vision.default_hand_present = False
    fake_clock.advance_ms(2100)
    sleep_idle = orch.run_once()
    assert orch.current_target_fps == 12
    assert sleep_idle is not None and 0.080 <= sleep_idle <= 0.100

    # Hand returns -> promotes immediately back to 30 Hz in the same iteration
    vision.default_hand_present = True
    fake_clock.advance_ms(83)
    sleep_promoted = orch.run_once()
    assert orch.current_target_fps == 30
    assert sleep_promoted is not None and sleep_promoted <= 0.040


def test_orchestrator_always_forwards_absent_hand_frames_for_fsm_timers(fake_clock) -> None:
    vision = _FakeVisionSource(fake_clock.monotonic_ms)
    audio = _FakeAudioController(volume=0.5)
    orch = VisionOrchestrator(
        vision_source=vision,
        audio_controller=audio,
        clock_s=fake_clock.monotonic,
    )

    # Arm FSM via OPEN_PALM held 360 ms, then converge EMA pinch_ratio < 0.32 -> ACTIVE_VOLUME
    vision.next_frames = [
        CapturedVisionFrame(make_hand_frame(make_open_palm(), timestamp_ms=1000, frame_id=1)),
        CapturedVisionFrame(make_hand_frame(make_open_palm(), timestamp_ms=1360, frame_id=2)),
        *[
            CapturedVisionFrame(
                make_hand_frame(
                    make_pinch_hand(pinch_ratio=0.18),
                    timestamp_ms=1400 + i * 33,
                    frame_id=3 + i,
                )
            )
            for i in range(5)
        ],
        # Last present hand at 1532 ms; brief micro-loss (100 ms < 200 ms) -> stays ACTIVE_VOLUME
        CapturedVisionFrame(make_hand_frame(None, timestamp_ms=1632, frame_id=8)),
        # Sustained absence (250 ms >= 200 ms, < 800 ms) -> drops cleanly to ARMED
        CapturedVisionFrame(make_hand_frame(None, timestamp_ms=1782, frame_id=9)),
        # Sustained absence (850 ms >= 800 ms since 1532 ms) -> resets cleanly to IDLE
        CapturedVisionFrame(make_hand_frame(None, timestamp_ms=2382, frame_id=10)),
    ]

    orch.run_once()
    orch.run_once()
    assert orch.fsm_state == FSMState.ARMED

    for _ in range(5):
        orch.run_once()
    assert orch.fsm_state == FSMState.ACTIVE_VOLUME

    # Micro-loss < 200 ms preserves ACTIVE_VOLUME
    orch.run_once()
    assert orch.fsm_state == FSMState.ACTIVE_VOLUME

    # >= 200 ms absence drops ACTIVE_VOLUME -> ARMED
    orch.run_once()
    assert orch.fsm_state == FSMState.ARMED

    # >= 800 ms absence resets ARMED -> IDLE
    orch.run_once()
    assert orch.fsm_state == FSMState.IDLE


def test_camera_busy_after_5_failures_backoff_and_auto_recovery(fake_clock) -> None:
    vision = _FakeVisionSource(fake_clock.monotonic_ms)
    publisher = _SpyPublisher()
    orch = VisionOrchestrator(
        vision_source=vision,
        event_publisher=publisher,
        max_consecutive_read_failures=5,
        backoff_schedule_s=(2.0, 5.0, 10.0),
        clock_s=fake_clock.monotonic,
    )

    # First healthy frame opens camera
    orch.run_once()
    assert orch.health == SystemHealthState.OK
    assert vision.is_running is True

    # 4 consecutive failures stay OK (threshold is 5)
    vision.fail_reads = True
    for _ in range(4):
        fake_clock.advance_ms(83)
        orch.run_once()
        assert orch.health == SystemHealthState.OK
        assert vision.is_running is True

    # 5th failure triggers CAMERA_BUSY, calls stop(), disables FSM, schedules 2 s backoff
    fake_clock.advance_ms(83)
    delay_1 = orch.run_once()
    assert delay_1 == pytest.approx(2.0)
    assert orch.health == SystemHealthState.CAMERA_BUSY
    assert orch.fsm_state == FSMState.DISABLED
    assert vision.is_running is False
    assert vision.stop_calls == 1
    assert any(
        isinstance(ev, SystemStatusEvent) and ev.health == SystemHealthState.CAMERA_BUSY
        for ev in publisher.events_published
    )

    # Before 2 s elapses, no retry attempt happens
    starts_before = len(vision.start_calls)
    fake_clock.advance_ms(1000)
    remaining = orch.run_once()
    assert remaining == pytest.approx(1.0)
    assert len(vision.start_calls) == starts_before

    # Retry at +2 s fails -> escalates to 5 s
    vision.fail_start = True
    fake_clock.advance_ms(1000)
    delay_2 = orch.run_once()
    assert delay_2 == pytest.approx(5.0)
    assert len(vision.start_calls) == starts_before + 1

    # Retry at +5 s fails -> escalates to 10 s (cap)
    fake_clock.advance_ms(5000)
    delay_3 = orch.run_once()
    assert delay_3 == pytest.approx(10.0)

    # Retry at +10 s fails -> stays capped at 10 s
    fake_clock.advance_ms(10000)
    delay_4 = orch.run_once()
    assert delay_4 == pytest.approx(10.0)

    # External app closes webcam; retry at +10 s succeeds and reads valid frame -> OK / IDLE
    vision.fail_start = False
    vision.fail_reads = False
    fake_clock.advance_ms(10000)
    orch.run_once()
    assert orch.health == SystemHealthState.OK
    assert orch.fsm_state == FSMState.IDLE
    assert vision.is_running is True

    # Verify backoff reset back to 2 s on subsequent error
    vision.fail_reads = True
    for _ in range(5):
        fake_clock.advance_ms(83)
        delay_reset = orch.run_once()
    assert delay_reset == pytest.approx(2.0)


def test_manual_pause_cancels_camera_busy_backoff_and_stops_retries(fake_clock) -> None:
    vision = _FakeVisionSource(fake_clock.monotonic_ms)
    vision.fail_start = True
    orch = VisionOrchestrator(
        vision_source=vision,
        backoff_schedule_s=(2.0, 5.0, 10.0),
        clock_s=fake_clock.monotonic,
    )

    orch.run_once()
    assert orch.health == SystemHealthState.CAMERA_BUSY
    attempts_before_pause = len(vision.start_calls)

    # VIS-REQ-08 Escenario 8.3: manual pause cancels retries
    orch.pause()
    sleep_paused = orch.run_once()
    assert sleep_paused is None
    assert orch.health == SystemHealthState.PAUSED
    assert orch.current_target_fps == 0

    fake_clock.advance_ms(30_000)
    assert orch.run_once() is None
    assert len(vision.start_calls) == attempts_before_pause

    # Resuming retries cleanly
    vision.fail_start = False
    orch.resume()
    orch.run_once()
    assert orch.health == SystemHealthState.OK
    assert orch.fsm_state == FSMState.IDLE
    assert len(vision.start_calls) == attempts_before_pause + 1


def test_retry_now_bypasses_camera_busy_backoff_immediately(fake_clock) -> None:
    vision = _FakeVisionSource(fake_clock.monotonic_ms)
    vision.fail_start = True
    orch = VisionOrchestrator(
        vision_source=vision,
        backoff_schedule_s=(2.0, 5.0, 10.0),
        clock_s=fake_clock.monotonic,
    )

    orch.run_once()
    assert orch.health == SystemHealthState.CAMERA_BUSY

    vision.fail_start = False
    orch.retry_now()
    # No clock advancement required: retry_now clears backoff immediately
    orch.run_once()
    assert orch.health == SystemHealthState.OK
    assert vision.is_running is True


def test_model_missing_degrades_gracefully_and_recovers_on_retry(
    fake_clock, temp_app_paths
) -> None:
    offline = True

    def _downloader(url: str, dst_part: Path, timeout_s: float) -> None:
        if offline:
            raise OSError("No internet connection")
        dst_part.write_bytes(b"X" * (MIN_MODEL_SIZE_BYTES + 1024))

    model_manager = ModelManager(model_path=temp_app_paths.model_path, downloader=_downloader)
    vision = _FakeVisionSource(fake_clock.monotonic_ms)
    publisher = _SpyPublisher()
    orch = VisionOrchestrator(
        vision_source=vision,
        model_manager=model_manager,
        event_publisher=publisher,
        clock_s=fake_clock.monotonic,
    )

    timeout = orch.run_once()
    assert timeout is None
    assert orch.health == SystemHealthState.MODEL_MISSING
    assert orch.fsm_state == FSMState.DISABLED
    assert len(vision.start_calls) == 0
    assert any(
        isinstance(ev, SystemStatusEvent) and ev.code == "MODEL_MISSING"
        for ev in publisher.events_published
    )

    # Network returns and user triggers retry_now()
    offline = False
    orch.retry_now()
    orch.run_once()
    assert orch.health == SystemHealthState.OK
    assert orch.fsm_state == FSMState.IDLE
    assert vision.model_paths == [temp_app_paths.model_path]
    assert len(vision.start_calls) == 1


def test_threaded_pause_wakes_idle_sleep_under_50ms_and_releases_camera() -> None:
    vision = _FakeVisionSource(lambda: int(time.monotonic() * 1000.0))
    orch = VisionOrchestrator(
        vision_source=vision,
        config=AppConfig(camera=CameraConfig(idle_fps=10, active_fps=30)),
    )
    orch.start()
    try:
        # Wait until worker opens camera and enters IDLE sleep (~100 ms period)
        deadline = time.monotonic() + 1.0
        while not vision.is_running and time.monotonic() < deadline:
            time.sleep(0.005)
        assert vision.is_running is True
        # Give worker a moment to enter Event.wait(0.100)
        time.sleep(0.015)

        t0 = time.monotonic()
        orch.pause()
        released = orch.wait_until_camera_released(timeout_s=0.5)
        elapsed_ms = (time.monotonic() - t0) * 1000.0

        assert released is True
        # VIS-REQ-06 Escenario 6.3 (< 20 ms wakeup) + VIS-REQ-07 (< 1 s release)
        assert elapsed_ms < 50.0
        assert vision.is_running is False
        assert vision.stop_calls >= 1

        # Verify zero frame grabs while paused
        reads_at_pause = vision.read_calls
        time.sleep(0.06)
        assert vision.read_calls == reads_at_pause
    finally:
        orch.stop(timeout_s=1.0)
    assert vision.close_calls >= 1


def test_zero_client_telemetry_and_on_demand_mjpeg_plus_command_dispatch(fake_clock) -> None:
    vision = _FakeVisionSource(fake_clock.monotonic_ms)
    publisher = _SpyPublisher(telemetry=False, preview=False)
    dispatcher = _SpyDispatcher()
    orch = VisionOrchestrator(
        vision_source=vision,
        event_publisher=publisher,
        command_dispatcher=dispatcher,
        clock_s=fake_clock.monotonic,
    )

    # Arm with OPEN_PALM (350 ms) then confirm VICTORY (250 ms) -> PLAY_PAUSE
    vision.next_frames = [
        CapturedVisionFrame(make_hand_frame(make_open_palm(), timestamp_ms=1000, frame_id=1)),
        CapturedVisionFrame(make_hand_frame(make_open_palm(), timestamp_ms=1360, frame_id=2)),
        CapturedVisionFrame(make_hand_frame(make_victory_hand(), timestamp_ms=1400, frame_id=3)),
        CapturedVisionFrame(make_hand_frame(make_victory_hand(), timestamp_ms=1660, frame_id=4)),
    ]

    for _ in range(4):
        orch.run_once()

    # Zero clients: 0 landmarks published, 0 preview encodes requested
    assert publisher.landmarks_published == []
    assert publisher.previews_published == []
    assert vision.encode_preview_flags == [False, False, False, False]

    # Command was dispatched to CommandDispatcherPort
    assert any(
        isinstance(ev, MediaCommandEvent) and ev.command == MediaCommand.PLAY_PAUSE
        for ev in dispatcher.dispatched
    )

    # Enable telemetry + preview subscribers and verify forwarding
    publisher.telemetry_enabled = True
    publisher.preview_enabled = True
    fake_clock.advance_ms(100)
    orch.run_once()
    assert vision.encode_preview_flags[-1] is True
    assert len(publisher.landmarks_published) == 1
    assert len(publisher.previews_published) == 1


def test_hot_update_config_propagates_to_vision_source_scheduler_and_fsm(fake_clock) -> None:
    vision = _FakeVisionSource(fake_clock.monotonic_ms)
    orch = VisionOrchestrator(
        vision_source=vision,
        config=AppConfig(camera=CameraConfig(mirror_x=True, idle_fps=12, active_fps=30)),
        clock_s=fake_clock.monotonic,
    )
    orch.run_once()

    updated = AppConfig(camera=CameraConfig(mirror_x=False, idle_fps=10, active_fps=25))
    orch.update_config(updated)
    orch.run_once()

    assert vision.update_config_calls == [updated.camera]
    assert orch.config.camera.mirror_x is False
    assert orch.scheduler.target_fps in (10, 25)


def test_resume_while_running_and_ok_is_idempotent_and_preserves_fsm_state(fake_clock) -> None:
    vision = _FakeVisionSource(fake_clock.monotonic_ms)
    dispatcher = _SpyDispatcher()
    publisher = _SpyPublisher()
    orch = VisionOrchestrator(
        vision_source=vision,
        command_dispatcher=dispatcher,
        event_publisher=publisher,
        clock_s=fake_clock.monotonic,
    )

    # Boot camera cleanly into OK / IDLE
    orch.run_once()
    assert vision.is_running is True
    assert orch.health == SystemHealthState.OK
    assert orch.fsm_state == FSMState.IDLE

    # Redundant resume() while running & OK must NOT lock FSM into DISABLED
    orch.resume()
    assert orch.health == SystemHealthState.OK
    assert orch.fsm_state == FSMState.IDLE

    # Arm FSM via OPEN_PALM (350 ms hold)
    vision.next_frames = [
        CapturedVisionFrame(make_hand_frame(make_open_palm(), timestamp_ms=1000, frame_id=1)),
        CapturedVisionFrame(make_hand_frame(make_open_palm(), timestamp_ms=1360, frame_id=2)),
        CapturedVisionFrame(make_hand_frame(make_victory_hand(), timestamp_ms=1400, frame_id=3)),
        CapturedVisionFrame(make_hand_frame(make_victory_hand(), timestamp_ms=1660, frame_id=4)),
    ]
    orch.run_once()
    orch.run_once()
    assert orch.fsm_state == FSMState.ARMED

    # Redundant resume() while ARMED must preserve active gesture state
    orch.resume()
    assert orch.health == SystemHealthState.OK
    assert orch.fsm_state == FSMState.ARMED

    # Subsequent hand frames continue processing and dispatch PLAY_PAUSE normally
    orch.run_once()
    orch.run_once()
    assert any(
        isinstance(ev, MediaCommandEvent) and ev.command == MediaCommand.PLAY_PAUSE
        for ev in dispatcher.dispatched
    )

    # Invariant check: even if FSM were unexpectedly DISABLED while camera is running & OK,
    # run_once() automatically re-enables it instead of leaving it stranded.
    orch._fsm.disable()  # noqa: SLF001
    assert orch.fsm_state == FSMState.DISABLED
    fake_clock.advance_ms(100)
    orch.run_once()
    assert orch.health == SystemHealthState.OK
    assert orch.fsm_state == FSMState.IDLE


def test_rapid_pause_then_resume_before_camera_stops_recovers_health_and_fsm(fake_clock) -> None:
    vision = _FakeVisionSource(fake_clock.monotonic_ms)
    publisher = _SpyPublisher()
    orch = VisionOrchestrator(
        vision_source=vision,
        event_publisher=publisher,
        clock_s=fake_clock.monotonic,
    )

    # Start camera normally
    orch.run_once()
    assert vision.is_running is True
    assert orch.health == SystemHealthState.OK
    assert orch.fsm_state == FSMState.IDLE
    starts_before = len(vision.start_calls)

    # Rapid pause() -> resume() BEFORE run_once() can execute stop() on the camera
    orch.pause()
    assert vision.is_running is True
    assert orch.health == SystemHealthState.PAUSED
    assert orch.fsm_state == FSMState.DISABLED

    orch.resume()
    assert orch.is_paused is False
    assert orch.health == SystemHealthState.OK
    assert orch.fsm_state == FSMState.IDLE

    # Next run_once() processes frames normally without being stuck in PAUSED or DISABLED
    vision.next_frames = [
        CapturedVisionFrame(make_hand_frame(make_open_palm(), timestamp_ms=2000, frame_id=10)),
        CapturedVisionFrame(make_hand_frame(make_open_palm(), timestamp_ms=2360, frame_id=11)),
    ]
    orch.run_once()
    orch.run_once()
    assert orch.health == SystemHealthState.OK
    assert orch.fsm_state == FSMState.ARMED
    assert vision.is_running is True
    assert len(vision.start_calls) == starts_before
    assert vision.stop_calls == 0


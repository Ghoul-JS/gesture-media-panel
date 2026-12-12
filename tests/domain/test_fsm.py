"""Deterministic unit & adversarial Midas Touch tests for GestureFSM (GES-REQ-04..10)."""

from __future__ import annotations

import pytest

from fixtures.hand_landmarks import (
    make_closed_fist,
    make_diagonal_sequence,
    make_frame_sequence,
    make_hand_frame,
    make_neutral_hand,
    make_open_palm,
    make_pinch_hand,
    make_swipe_sequence,
    make_victory_hand,
)
from gesture_media_panel.domain.events import (
    DomainEvent,
    GestureEvent,
    HandFrame,
    MediaCommandEvent,
    SeekScrubEvent,
    VolumeSetEvent,
)
from gesture_media_panel.domain.fsm import FSMOutput, GestureFSM
from gesture_media_panel.domain.models import (
    AppConfig,
    AudioState,
    FSMState,
    GestureThresholds,
    GestureType,
    MediaCommand,
    VolumeConfig,
)


def _audio(volume: float = 0.40, target: str = "master") -> AudioState:
    return AudioState(
        configured_target=target,
        effective_target=target,
        volume=volume,
        muted=False,
    )


def _feed(
    fsm: GestureFSM,
    frames: list[HandFrame],
    audio_state: AudioState | None = None,
) -> list[FSMOutput]:
    return [fsm.process_frame(frame, audio_state) for frame in frames]


def _events_of_type(outputs: list[FSMOutput], event_cls: type[DomainEvent]) -> list[DomainEvent]:
    return [evt for out in outputs for evt in out.events if isinstance(evt, event_cls)]


def _arm_fsm(
    fsm: GestureFSM,
    *,
    start_ms: int = 0,
    fps: int = 30,
    center: tuple[float, float] = (0.5, 0.5),
) -> int:
    """Drive IDLE -> ARMED via stable OPEN_PALM hold and return the timestamp when armed."""
    frames = make_frame_sequence(
        lambda _i, _t: make_open_palm(center=center),
        start_ms=start_ms,
        duration_ms=fsm.config.thresholds.wake_hold_ms + 40,
        fps=fps,
    )
    for frame in frames:
        out = fsm.process_frame(frame)
        if out.state == FSMState.ARMED:
            return frame.timestamp_ms
    raise AssertionError("FSM failed to arm via OPEN_PALM clutch")


# ---------------------------------------------------------------------------
# GES-REQ-01: Determinism
# ---------------------------------------------------------------------------


def test_fsm_is_100_percent_deterministic_across_identical_runs() -> None:
    """GES-REQ-01 Scenario 1.1: identical HandFrame sequences yield identical states & events."""
    frames = [
        *make_frame_sequence(lambda _i, _t: make_open_palm(), start_ms=0, duration_ms=400, fps=30),
        *make_frame_sequence(
            lambda _i, _t: make_victory_hand(), start_ms=433, duration_ms=300, fps=30
        ),
        *make_frame_sequence(
            lambda _i, _t: make_neutral_hand(), start_ms=766, duration_ms=800, fps=30
        ),
        *make_swipe_sequence("right", start_ms=1600, duration_ms=220, fps=30),
    ]

    fsm_a = GestureFSM(AppConfig())
    fsm_b = GestureFSM(AppConfig())

    out_a = _feed(fsm_a, frames, _audio(0.50))
    out_b = _feed(fsm_b, frames, _audio(0.50))

    assert out_a == out_b


# ---------------------------------------------------------------------------
# GES-REQ-04: Lifecycle, DISABLED <-> IDLE, timeouts, micro-loss grace window
# ---------------------------------------------------------------------------


def test_disabled_transitions_cancel_active_state_without_emitting() -> None:
    fsm = GestureFSM(AppConfig(), initial_state=FSMState.DISABLED)
    assert fsm.state == FSMState.DISABLED

    out = fsm.process_frame(make_hand_frame(make_open_palm(), timestamp_ms=100))
    assert out.state == FSMState.DISABLED
    assert out.events == ()

    fsm.enable()
    assert fsm.state == FSMState.IDLE
    armed_ts = _arm_fsm(fsm, start_ms=200)
    assert fsm.state == FSMState.ARMED

    # Engage volume then pause camera -> immediate DISABLED, zero commands emitted
    fsm.process_frame(
        make_hand_frame(make_pinch_hand(pinch_ratio=0.10), timestamp_ms=armed_ts + 33),
        _audio(0.50),
    )
    fsm.disable()
    assert fsm.state == FSMState.DISABLED
    assert fsm.y_anchor is None
    assert fsm.vol_anchor is None

    fsm.set_enabled(True)
    assert fsm.state == FSMState.IDLE


def test_armed_timeout_returns_to_idle_without_commands() -> None:
    """GES-REQ-04 Scenario 4.1: 4001 ms in ARMED with neutral hand -> IDLE, 0 commands."""
    fsm = GestureFSM(AppConfig())
    armed_ts = _arm_fsm(fsm, start_ms=0)

    frames = make_frame_sequence(
        lambda _i, _t: make_neutral_hand(),
        start_ms=armed_ts + 33,
        duration_ms=4050,
        fps=30,
    )
    outputs = _feed(fsm, frames)

    assert fsm.state == FSMState.IDLE
    assert _events_of_type(outputs, MediaCommandEvent) == []
    assert _events_of_type(outputs, VolumeSetEvent) == []


def test_armed_hand_absent_800ms_returns_to_idle() -> None:
    """GES-REQ-04 #4: hand absent >= 800 ms in ARMED -> IDLE."""
    fsm = GestureFSM(AppConfig())
    armed_ts = _arm_fsm(fsm, start_ms=0)

    # Absent for 700 ms -> still ARMED
    out_before = fsm.process_frame(make_hand_frame(None, timestamp_ms=armed_ts + 700))
    assert out_before.state == FSMState.ARMED

    # Absent for 800 ms -> IDLE
    out_after = fsm.process_frame(make_hand_frame(None, timestamp_ms=armed_ts + 800))
    assert out_after.state == FSMState.IDLE


def test_micro_loss_under_200ms_preserves_active_volume_anchor() -> None:
    """GES-REQ-04 Scenario 4.2: 4 absent frames over 150 ms + reappear at 180 ms keeps anchor."""
    cfg = AppConfig(
        thresholds=GestureThresholds(ema_alpha_pinch=1.0, ema_alpha_position=1.0),
    )
    fsm = GestureFSM(cfg)
    armed_ts = _arm_fsm(fsm, start_ms=0, center=(0.50, 0.50))

    # Enter ACTIVE_VOLUME at y=0.50, vol=0.40
    t0 = armed_ts + 33
    engage = fsm.process_frame(
        make_hand_frame(make_pinch_hand(center=(0.50, 0.50), pinch_ratio=0.25), timestamp_ms=t0),
        _audio(0.40),
    )
    assert engage.state == FSMState.ACTIVE_VOLUME
    assert fsm.y_anchor == pytest.approx(0.50)
    assert fsm.vol_anchor == pytest.approx(0.40)

    # 4 consecutive absent frames spanning 150 ms
    for offset in (37, 75, 112, 150):
        lost = fsm.process_frame(make_hand_frame(None, timestamp_ms=t0 + offset))
        assert lost.state == FSMState.ACTIVE_VOLUME
        assert lost.events == ()
        assert fsm.y_anchor == pytest.approx(0.50)
        assert fsm.vol_anchor == pytest.approx(0.40)

    # Hand reappears at 180 ms (< 200 ms) in pinch at y=0.45 -> continues smoothly from same anchor
    reappear = fsm.process_frame(
        make_hand_frame(
            make_pinch_hand(center=(0.50, 0.45), pinch_ratio=0.25),
            timestamp_ms=t0 + 180,
        ),
        _audio(0.40),
    )
    assert reappear.state == FSMState.ACTIVE_VOLUME
    assert fsm.y_anchor == pytest.approx(0.50)
    assert fsm.vol_anchor == pytest.approx(0.40)
    vol_events = [e for e in reappear.events if isinstance(e, VolumeSetEvent)]
    assert len(vol_events) == 1
    # raw_dy = 0.05, effective_dy = 0.035, delta = 0.035 / 0.35 = +0.10 -> 0.50
    assert vol_events[0].level_scalar == pytest.approx(0.50, abs=1e-6)


def test_sustained_loss_220ms_releases_active_volume_then_800ms_returns_to_idle() -> None:
    """GES-REQ-04 Scenario 4.3: >= 200 ms absence -> ARMED cleanly; >= 800 ms -> IDLE."""
    cfg = AppConfig(thresholds=GestureThresholds(ema_alpha_pinch=1.0, ema_alpha_position=1.0))
    fsm = GestureFSM(cfg)
    armed_ts = _arm_fsm(fsm, start_ms=0)

    t0 = armed_ts + 33
    fsm.process_frame(
        make_hand_frame(make_pinch_hand(center=(0.50, 0.50), pinch_ratio=0.25), timestamp_ms=t0),
        _audio(0.40),
    )
    assert fsm.state == FSMState.ACTIVE_VOLUME

    # Absent 220 ms -> release ACTIVE_VOLUME to ARMED without spurious volume jump
    out_220 = fsm.process_frame(make_hand_frame(None, timestamp_ms=t0 + 220))
    assert out_220.state == FSMState.ARMED
    assert out_220.events == ()
    assert fsm.y_anchor is None

    # Continued absence to 800 ms -> IDLE
    out_800 = fsm.process_frame(make_hand_frame(None, timestamp_ms=t0 + 800))
    assert out_800.state == FSMState.IDLE
    assert out_800.events == ()


# ---------------------------------------------------------------------------
# GES-REQ-05 & GES-REQ-09: Clutch OPEN_PALM, hold_progress, max_wake_speed, FPS invariance
# ---------------------------------------------------------------------------


def test_clutch_open_palm_exposes_hold_progress_and_arms_at_350ms() -> None:
    """GES-REQ-05 Scenario 5.1: hold_progress ~0.50 at 175 ms, ARMED at 360 ms with 0 commands."""
    fsm = GestureFSM(AppConfig())

    out_0 = fsm.process_frame(make_hand_frame(make_open_palm(), timestamp_ms=0))
    assert out_0.state == FSMState.IDLE
    assert out_0.hold_progress == pytest.approx(0.0)

    out_175 = fsm.process_frame(make_hand_frame(make_open_palm(), timestamp_ms=175))
    assert out_175.state == FSMState.IDLE
    assert out_175.candidate_gesture == GestureType.OPEN_PALM
    assert out_175.hold_progress == pytest.approx(0.50, abs=1e-6)

    out_349 = fsm.process_frame(make_hand_frame(make_open_palm(), timestamp_ms=349))
    assert out_349.state == FSMState.IDLE

    out_360 = fsm.process_frame(make_hand_frame(make_open_palm(), timestamp_ms=360))
    assert out_360.state == FSMState.ARMED
    assert out_360.hold_progress == pytest.approx(1.0)
    assert [e for e in out_360.events if isinstance(e, MediaCommandEvent)] == []
    assert [e for e in out_360.events if isinstance(e, VolumeSetEvent)] == []
    assert any(
        isinstance(e, GestureEvent) and e.gesture == GestureType.OPEN_PALM
        for e in out_360.events
    )


def test_clutch_rejects_moving_open_palm_exceeding_max_wake_speed() -> None:
    """GES-REQ-05 #2: waving OPEN_PALM faster than max_wake_speed (0.45 units/s) never arms."""
    fsm = GestureFSM(AppConfig())

    # Move OPEN_PALM horizontally at 1.2 units/s across 500 ms (> 350 ms)
    frames = make_frame_sequence(
        lambda _i, ts: make_open_palm(center=(0.20 + (ts / 1000.0) * 1.2, 0.50)),
        start_ms=0,
        duration_ms=500,
        fps=30,
    )
    outputs = _feed(fsm, frames)
    assert all(out.state == FSMState.IDLE for out in outputs)
    assert fsm.state == FSMState.IDLE


@pytest.mark.parametrize("fps", [12, 15, 30])
def test_clutch_hold_is_fps_independent_using_monotonic_timestamps(fps: int) -> None:
    """GES-REQ-09 Scenario 9.1: IDLE -> ARMED fires at first frame >= t0 + 350 ms across FPS."""
    fsm = GestureFSM(AppConfig())
    t0 = 1000
    frames = make_frame_sequence(
        lambda _i, _t: make_open_palm(),
        start_ms=t0,
        duration_ms=500,
        fps=fps,
    )

    armed_at: int | None = None
    for frame in frames:
        out = fsm.process_frame(frame)
        if frame.timestamp_ms < t0 + 350:
            assert out.state == FSMState.IDLE
        elif armed_at is None:
            assert out.state == FSMState.ARMED
            armed_at = frame.timestamp_ms
            break

    assert armed_at is not None
    assert armed_at >= t0 + 350


# ---------------------------------------------------------------------------
# GES-REQ-06: Relative PINCH_DRAG volume control
# ---------------------------------------------------------------------------


def test_pinch_drag_anchors_without_jump_on_engage() -> None:
    """GES-REQ-06 Scenario 6.1: pinching near top (y=0.20) at vol=0.35 keeps 0.35 with 0 jumps."""
    cfg = AppConfig(thresholds=GestureThresholds(ema_alpha_pinch=1.0, ema_alpha_position=1.0))
    fsm = GestureFSM(cfg)
    armed_ts = _arm_fsm(fsm, start_ms=0, center=(0.50, 0.20))

    engage = fsm.process_frame(
        make_hand_frame(
            make_pinch_hand(center=(0.50, 0.20), pinch_ratio=0.25),
            timestamp_ms=armed_ts + 33,
        ),
        _audio(0.35),
    )
    assert engage.state == FSMState.ACTIVE_VOLUME
    assert fsm.y_anchor == pytest.approx(0.20)
    assert fsm.vol_anchor == pytest.approx(0.35)
    assert [e for e in engage.events if isinstance(e, VolumeSetEvent)] == []


def test_pinch_drag_relative_movement_deadzone_rate_limit_and_extrema() -> None:
    """GES-REQ-06 Scenario 6.2 + #4: deadzone, +0.50 -> 0.90, clamp 0.0/1.0, rate-limit 33 ms."""
    cfg = AppConfig(
        thresholds=GestureThresholds(ema_alpha_pinch=1.0, ema_alpha_position=1.0),
        volume=VolumeConfig(
            target_app="chrome.exe",
            deadzone_y=0.015,
            vertical_span=0.35,
            min_step_scalar=0.01,
            min_emit_interval_ms=33,
        ),
    )
    fsm = GestureFSM(cfg)
    armed_ts = _arm_fsm(fsm, start_ms=0, center=(0.50, 0.50))

    # Engage at y=0.50, vol=0.40
    t0 = armed_ts + 33
    fsm.process_frame(
        make_hand_frame(make_pinch_hand(center=(0.50, 0.50), pinch_ratio=0.25), timestamp_ms=t0),
        _audio(0.40, target="chrome.exe"),
    )

    # Inside deadzone (y=0.49, |raw_dy|=0.010 <= 0.015) -> 0 VolumeSetEvent
    out_dz = fsm.process_frame(
        make_hand_frame(
            make_pinch_hand(center=(0.50, 0.49), pinch_ratio=0.25),
            timestamp_ms=t0 + 40,
        )
    )
    assert _events_of_type([out_dz], VolumeSetEvent) == []

    # Up to y=0.31 -> VolumeSetEvent(level_scalar=0.90)
    out_up = fsm.process_frame(
        make_hand_frame(
            make_pinch_hand(center=(0.50, 0.31), pinch_ratio=0.25),
            timestamp_ms=t0 + 80,
        )
    )
    vol_up = _events_of_type([out_up], VolumeSetEvent)
    assert len(vol_up) == 1
    assert isinstance(vol_up[0], VolumeSetEvent)
    assert vol_up[0].level_scalar == pytest.approx(0.90, abs=1e-6)
    assert vol_up[0].target_app == "chrome.exe"

    # Rate limit: 10 ms later (< 33 ms) should be suppressed
    out_too_soon = fsm.process_frame(
        make_hand_frame(
            make_pinch_hand(center=(0.50, 0.25), pinch_ratio=0.25),
            timestamp_ms=t0 + 90,
        )
    )
    assert _events_of_type([out_too_soon], VolumeSetEvent) == []

    # Reaching extremum 1.0 even if step from 0.996 < min_step_scalar (0.01) still emits 1.0
    out_near_max = fsm.process_frame(
        make_hand_frame(
            make_pinch_hand(center=(0.50, 0.2764), pinch_ratio=0.25),
            timestamp_ms=t0 + 130,
        )
    )
    vol_near = _events_of_type([out_near_max], VolumeSetEvent)
    assert len(vol_near) == 1
    assert isinstance(vol_near[0], VolumeSetEvent)
    assert 0.99 < vol_near[0].level_scalar < 1.0

    out_max = fsm.process_frame(
        make_hand_frame(
            make_pinch_hand(center=(0.50, 0.15), pinch_ratio=0.25),
            timestamp_ms=t0 + 170,
        )
    )
    vol_max = _events_of_type([out_max], VolumeSetEvent)
    assert len(vol_max) == 1
    assert isinstance(vol_max[0], VolumeSetEvent)
    assert vol_max[0].level_scalar == 1.0

    # Down to y=0.80 -> clamped strictly to 0.0
    out_min = fsm.process_frame(
        make_hand_frame(
            make_pinch_hand(center=(0.50, 0.80), pinch_ratio=0.25),
            timestamp_ms=t0 + 210,
        )
    )
    vol_min = _events_of_type([out_min], VolumeSetEvent)
    assert len(vol_min) == 1
    assert isinstance(vol_min[0], VolumeSetEvent)
    assert vol_min[0].level_scalar == 0.0


def test_pinch_hysteresis_exit_and_swipe_exclusion_during_active_volume() -> None:
    """GES-REQ-06 6.3 + GES-REQ-08 #6: deadband [0.32, 0.48] holds, >0.48 exits, no swipes."""
    cfg = AppConfig(thresholds=GestureThresholds(ema_alpha_pinch=1.0, ema_alpha_position=1.0))
    fsm = GestureFSM(cfg)
    armed_ts = _arm_fsm(fsm, start_ms=0)

    t0 = armed_ts + 33
    fsm.process_frame(
        make_hand_frame(make_pinch_hand(center=(0.35, 0.50), pinch_ratio=0.25), timestamp_ms=t0),
        _audio(0.50),
    )
    assert fsm.state == FSMState.ACTIVE_VOLUME

    # Lock vertical axis with upward drag while pinch_ratio=0.42 (inside deadband [0.32, 0.48])
    lock_out = fsm.process_frame(
        make_hand_frame(
            make_pinch_hand(center=(0.35, 0.45), pinch_ratio=0.42),
            timestamp_ms=t0 + 33,
        )
    )
    assert lock_out.state == FSMState.ACTIVE_VOLUME
    assert fsm.pinch_axis == "vertical"

    # Horizontal sweep + pinch_ratio=0.42 (inside deadband) -> stays ACTIVE_VOLUME, 0 swipes/seeks
    outputs = []
    for idx in range(2, 8):
        x = 0.35 + (idx - 1) * 0.05
        out = fsm.process_frame(
            make_hand_frame(
                make_pinch_hand(center=(x, 0.45), pinch_ratio=0.42),
                timestamp_ms=t0 + idx * 33,
            )
        )
        outputs.append(out)
        assert out.state == FSMState.ACTIVE_VOLUME
    assert _events_of_type(outputs, MediaCommandEvent) == []
    assert all(
        not (isinstance(evt, GestureEvent) and evt.gesture == GestureType.SWIPE_RIGHT)
        for out in outputs
        for evt in out.events
    )

    # Open fingers beyond pinch_exit (0.50 > 0.48) -> returns to ARMED and resets armed_timeout
    exit_ts = t0 + 300
    out_exit = fsm.process_frame(
        make_hand_frame(
            make_pinch_hand(center=(0.65, 0.45), pinch_ratio=0.50),
            timestamp_ms=exit_ts,
        )
    )
    assert out_exit.state == FSMState.ARMED
    assert fsm.x_anchor is None
    assert fsm.y_anchor is None
    assert fsm.pinch_axis is None

    # Armed timeout was reset at exit_ts, so 3500 ms after exit_ts it is still ARMED
    still_armed = fsm.process_frame(
        make_hand_frame(make_neutral_hand(), timestamp_ms=exit_ts + 3500)
    )
    assert still_armed.state == FSMState.ARMED


# ---------------------------------------------------------------------------
# GES-REQ-07: VICTORY, CLOSED_FIST, and optional OPEN_PALM_TAP
# ---------------------------------------------------------------------------


def test_victory_triggers_play_pause_and_enters_700ms_cooldown() -> None:
    """GES-REQ-07 7.1 + GES-REQ-09 9.2: VICTORY 250 ms -> PLAY_PAUSE + 700 ms COOLDOWN."""
    fsm = GestureFSM(AppConfig())
    armed_ts = _arm_fsm(fsm, start_ms=0)

    start_v = armed_ts + 100
    out1 = fsm.process_frame(make_hand_frame(make_victory_hand(), timestamp_ms=start_v))
    assert out1.state == FSMState.ARMED
    assert out1.candidate_gesture == GestureType.VICTORY

    out_mid = fsm.process_frame(make_hand_frame(make_victory_hand(), timestamp_ms=start_v + 125))
    assert out_mid.state == FSMState.ARMED
    assert out_mid.hold_progress == pytest.approx(0.50, abs=1e-6)

    out_fire = fsm.process_frame(make_hand_frame(make_victory_hand(), timestamp_ms=start_v + 260))
    assert out_fire.state == FSMState.COOLDOWN
    cmds = _events_of_type([out_fire], MediaCommandEvent)
    assert len(cmds) == 1
    assert isinstance(cmds[0], MediaCommandEvent)
    assert cmds[0].command == MediaCommand.PLAY_PAUSE

    # Suppress repeated triggers throughout 700 ms cooldown (GES-REQ-09 Scenario 9.2)
    cooldown_frames = make_frame_sequence(
        lambda i, _t: make_victory_hand() if i % 2 == 0 else make_closed_fist(),
        start_ms=start_v + 300,
        duration_ms=600,
        fps=30,
    )
    cd_outputs = _feed(fsm, cooldown_frames)
    assert all(out.state == FSMState.COOLDOWN for out in cd_outputs)
    assert _events_of_type(cd_outputs, MediaCommandEvent) == []

    # After cooldown expires (>= start_v + 260 + 700), returns to ARMED
    out_done = fsm.process_frame(
        make_hand_frame(make_neutral_hand(), timestamp_ms=start_v + 260 + 700)
    )
    assert out_done.state == FSMState.ARMED


def test_closed_fist_requires_full_hold_before_toggle_mute() -> None:
    """GES-REQ-07 Scenario 7.2: 180 ms fist emits 0; 360 ms sustained fist emits TOGGLE_MUTE."""
    fsm = GestureFSM(AppConfig())
    armed_ts = _arm_fsm(fsm, start_ms=0)

    t1 = armed_ts + 100
    fsm.process_frame(make_hand_frame(make_closed_fist(), timestamp_ms=t1))
    out_short = fsm.process_frame(make_hand_frame(make_closed_fist(), timestamp_ms=t1 + 180))
    assert out_short.state == FSMState.ARMED
    assert _events_of_type([out_short], MediaCommandEvent) == []

    # Open hand -> hold resets to 0.0
    out_reset = fsm.process_frame(make_hand_frame(make_neutral_hand(), timestamp_ms=t1 + 210))
    assert out_reset.hold_progress == 0.0

    # Sustain CLOSED_FIST for 360 ms -> TOGGLE_MUTE + 800 ms cooldown
    t2 = t1 + 300
    fsm.process_frame(make_hand_frame(make_closed_fist(), timestamp_ms=t2))
    out_fire = fsm.process_frame(make_hand_frame(make_closed_fist(), timestamp_ms=t2 + 360))
    assert out_fire.state == FSMState.COOLDOWN
    cmds = _events_of_type([out_fire], MediaCommandEvent)
    assert len(cmds) == 1
    assert isinstance(cmds[0], MediaCommandEvent)
    assert cmds[0].command == MediaCommand.TOGGLE_MUTE


def test_open_palm_tap_does_not_auto_trigger_immediately_after_clutch() -> None:
    """GES-REQ-07 Scenario 7.3: OPEN_PALM_TAP needs non-OPEN_PALM -> OPEN_PALM after Clutch."""
    cfg = AppConfig(
        gesture_map={
            GestureType.VICTORY: MediaCommand.PLAY_PAUSE,
            GestureType.CLOSED_FIST: MediaCommand.TOGGLE_MUTE,
            GestureType.SWIPE_RIGHT: MediaCommand.NEXT_TRACK,
            GestureType.SWIPE_LEFT: MediaCommand.PREV_TRACK,
            GestureType.OPEN_PALM_TAP: MediaCommand.PLAY_PAUSE,
        }
    )
    fsm = GestureFSM(cfg)
    armed_ts = _arm_fsm(fsm, start_ms=0)

    # Continuing to hold OPEN_PALM right after Clutch MUST NOT trigger OPEN_PALM_TAP
    still_palm = make_frame_sequence(
        lambda _i, _t: make_open_palm(),
        start_ms=armed_ts + 33,
        duration_ms=400,
        fps=30,
    )
    still_outputs = _feed(fsm, still_palm)
    assert _events_of_type(still_outputs, MediaCommandEvent) == []
    assert fsm.state == FSMState.ARMED

    # Briefly relax to neutral, then show OPEN_PALM for 250 ms -> emits PLAY_PAUSE
    t_relax = armed_ts + 500
    fsm.process_frame(make_hand_frame(make_neutral_hand(), timestamp_ms=t_relax))
    t_tap = t_relax + 40
    fsm.process_frame(make_hand_frame(make_open_palm(), timestamp_ms=t_tap))
    out_fire = fsm.process_frame(make_hand_frame(make_open_palm(), timestamp_ms=t_tap + 260))

    assert out_fire.state == FSMState.COOLDOWN
    cmds = _events_of_type([out_fire], MediaCommandEvent)
    assert len(cmds) == 1
    assert isinstance(cmds[0], MediaCommandEvent)
    assert cmds[0].command == MediaCommand.PLAY_PAUSE
    assert cmds[0].source_gesture == GestureType.OPEN_PALM_TAP


# ---------------------------------------------------------------------------
# GES-REQ-08: SWIPE_RIGHT / SWIPE_LEFT, diagonal rejection, anti-rebound
# ---------------------------------------------------------------------------


def test_swipe_right_and_rebound_return_does_not_trigger_swipe_left() -> None:
    """GES-REQ-08 8.1 & 8.4: SWIPE_RIGHT -> NEXT_TRACK; return sweep during cooldown emits 0."""
    fsm = GestureFSM(AppConfig())
    armed_ts = _arm_fsm(fsm, start_ms=0, center=(0.35, 0.50))

    swipe_frames = make_swipe_sequence(
        "right",
        start_ms=armed_ts + 100,
        duration_ms=220,
        fps=30,
        start_x=0.35,
        end_x=0.58,
        start_y=0.50,
        end_y=0.52,
    )
    swipe_outputs = _feed(fsm, swipe_frames)
    cmds = _events_of_type(swipe_outputs, MediaCommandEvent)
    assert len(cmds) == 1
    assert isinstance(cmds[0], MediaCommandEvent)
    assert cmds[0].command == MediaCommand.NEXT_TRACK
    assert fsm.state == FSMState.COOLDOWN

    fire_ts = cmds[0].timestamp_ms
    # Return hand back from x=0.65 to x=0.35 during COOLDOWN (800 ms)
    rebound_frames = make_swipe_sequence(
        "left",
        start_ms=fire_ts + 100,
        duration_ms=250,
        fps=30,
        start_x=0.65,
        end_x=0.35,
        start_y=0.50,
        end_y=0.50,
    )
    # Followed by resting at x=0.35 past cooldown expiration
    rest_frames = make_frame_sequence(
        lambda _i, _t: make_neutral_hand(center=(0.35, 0.50)),
        start_ms=fire_ts + 400,
        duration_ms=550,
        fps=30,
    )
    after_outputs = _feed(fsm, rebound_frames + rest_frames)
    assert _events_of_type(after_outputs, MediaCommandEvent) == []
    assert fsm.state == FSMState.ARMED


def test_swipe_left_emits_prev_track() -> None:
    """GES-REQ-08 Scenario 8.2: fast leftward swipe emits PREV_TRACK."""
    fsm = GestureFSM(AppConfig())
    armed_ts = _arm_fsm(fsm, start_ms=0, center=(0.65, 0.50))

    frames = make_swipe_sequence(
        "left",
        start_ms=armed_ts + 100,
        duration_ms=240,
        fps=30,
        start_x=0.65,
        end_x=0.42,
        start_y=0.50,
        end_y=0.48,
    )
    outputs = _feed(fsm, frames)
    cmds = _events_of_type(outputs, MediaCommandEvent)
    assert len(cmds) == 1
    assert isinstance(cmds[0], MediaCommandEvent)
    assert cmds[0].command == MediaCommand.PREV_TRACK
    assert fsm.state == FSMState.COOLDOWN


def test_diagonal_movement_in_armed_is_rejected() -> None:
    """GES-REQ-08 Scenario 8.3: diagonal movement emits 0 commands."""
    fsm = GestureFSM(AppConfig())
    armed_ts = _arm_fsm(fsm, start_ms=0, center=(0.40, 0.30))

    frames = make_diagonal_sequence(start_ms=armed_ts + 100, duration_ms=200, fps=30)
    outputs = _feed(fsm, frames)
    assert _events_of_type(outputs, MediaCommandEvent) == []
    assert fsm.state == FSMState.ARMED


def test_smoother_reset_after_250ms_absence_prevents_false_swipe() -> None:
    """GES-REQ-03 Scenario 3.2: 250 ms absence then reappearing at x=0.80 prevents false swipe."""
    fsm = GestureFSM(AppConfig())
    armed_ts = _arm_fsm(fsm, start_ms=0, center=(0.20, 0.50))

    t1 = armed_ts + 33
    fsm.process_frame(make_hand_frame(make_neutral_hand(center=(0.20, 0.50)), timestamp_ms=t1))
    # Absent for 250 ms (>= 200 ms)
    fsm.process_frame(make_hand_frame(None, timestamp_ms=t1 + 250))
    # Reappear at x=0.80 (still < 800 ms, so still ARMED, but smoothers + swipe buffer were reset)
    out = fsm.process_frame(
        make_hand_frame(make_neutral_hand(center=(0.80, 0.50)), timestamp_ms=t1 + 280)
    )
    assert out.state == FSMState.ARMED
    assert _events_of_type([out], MediaCommandEvent) == []


# ---------------------------------------------------------------------------
# GES-REQ-10: Remapping, NOOP disable, and hot config reload
# ---------------------------------------------------------------------------


def test_remapped_swipes_and_noop_closed_fist_in_fsm() -> None:
    """GES-REQ-10 Scenarios 10.1 & 10.2: inverted swipes and NOOP CLOSED_FIST without COOLDOWN."""
    fsm = GestureFSM(AppConfig())
    armed_ts = _arm_fsm(fsm, start_ms=0, center=(0.35, 0.50))

    # Hot-apply new config while ARMED
    fsm.update_config(
        AppConfig(
            gesture_map={
                GestureType.VICTORY: MediaCommand.PLAY_PAUSE,
                GestureType.CLOSED_FIST: MediaCommand.NOOP,
                GestureType.SWIPE_RIGHT: MediaCommand.PREV_TRACK,
                GestureType.SWIPE_LEFT: MediaCommand.NEXT_TRACK,
                GestureType.OPEN_PALM_TAP: MediaCommand.NOOP,
            }
        )
    )
    assert fsm.state == FSMState.ARMED

    # Scenario 10.2: hold CLOSED_FIST for 500 ms -> 0 commands and stays ARMED (no COOLDOWN)
    fist_frames = make_frame_sequence(
        lambda _i, _t: make_closed_fist(center=(0.35, 0.50)),
        start_ms=armed_ts + 50,
        duration_ms=500,
        fps=30,
    )
    fist_outputs = _feed(fsm, fist_frames)
    assert _events_of_type(fist_outputs, MediaCommandEvent) == []
    assert all(out.state == FSMState.ARMED for out in fist_outputs)

    # Scenario 10.1: SWIPE_RIGHT now emits PREV_TRACK
    swipe_frames = make_swipe_sequence(
        "right",
        start_ms=armed_ts + 650,
        duration_ms=220,
        fps=30,
        start_x=0.35,
        end_x=0.58,
    )
    swipe_outputs = _feed(fsm, swipe_frames)
    cmds = _events_of_type(swipe_outputs, MediaCommandEvent)
    assert len(cmds) == 1
    assert isinstance(cmds[0], MediaCommandEvent)
    assert cmds[0].command == MediaCommand.PREV_TRACK


# ---------------------------------------------------------------------------
# GES-REQ-05 & design.md §7.1: Adversarial Midas Touch Suite (0 false triggers)
# ---------------------------------------------------------------------------


def test_adversarial_midas_touch_suite_emits_zero_commands() -> None:
    """GES-REQ-05 Scenario 5.2 + 10 everyday scenarios in IDLE produce strictly 0 commands."""
    fsm = GestureFSM(AppConfig())
    t = 0
    all_outputs: list[FSMOutput] = []

    def _run(frames: list[HandFrame]) -> None:
        nonlocal t
        all_outputs.extend(_feed(fsm, frames, _audio(0.50)))
        t = frames[-1].timestamp_ms + 33

    # 1. Sustained CLOSED_FIST for 1000 ms in IDLE
    _run(make_frame_sequence(lambda _i, _ts: make_closed_fist(), start_ms=t, duration_ms=1000))
    # 2. Sustained VICTORY for 500 ms in IDLE
    _run(make_frame_sequence(lambda _i, _ts: make_victory_hand(), start_ms=t, duration_ms=500))
    # 3. Fast SWIPE_RIGHT in IDLE
    _run(make_swipe_sequence("right", start_ms=t, duration_ms=220))
    # 4. Fast SWIPE_LEFT in IDLE
    _run(make_swipe_sequence("left", start_ms=t, duration_ms=220))
    # 5. Fleeting OPEN_PALM for 200 ms (< 350 ms) then drop hand
    _run(make_frame_sequence(lambda _i, _ts: make_open_palm(), start_ms=t, duration_ms=200))
    _run(make_frame_sequence(lambda _i, _ts: None, start_ms=t, duration_ms=200))
    # 6. Pinching fingers up and down in IDLE
    _run(
        make_frame_sequence(
            lambda i, _ts: make_pinch_hand(center=(0.50, 0.50 - i * 0.02), pinch_ratio=0.20),
            start_ms=t,
            duration_ms=400,
        )
    )
    # 7. Fast waving OPEN_PALM across frame (> max_wake_speed)
    _run(
        make_frame_sequence(
            lambda _i, ts: make_open_palm(center=(0.20 + ((ts - t) / 1000.0) * 1.1, 0.50)),
            start_ms=t,
            duration_ms=500,
        )
    )
    # 8. Vertical hand motion (drinking beverage)
    _run(
        make_diagonal_sequence(
            start_ms=t,
            duration_ms=300,
            start_pos=(0.50, 0.80),
            end_pos=(0.52, 0.25),
        )
    )
    # 9. Intermittent OPEN_PALM interrupted by 150 ms absence (never reaches 350 ms continuously)
    _run(make_frame_sequence(lambda _i, _ts: make_open_palm(), start_ms=t, duration_ms=250))
    _run(make_frame_sequence(lambda _i, _ts: None, start_ms=t, duration_ms=150))
    _run(make_frame_sequence(lambda _i, _ts: make_open_palm(), start_ms=t, duration_ms=250))
    # 10. Rapid posture jitter (alternating OPEN_PALM / CLOSED_FIST every frame)
    _run(
        make_frame_sequence(
            lambda i, _ts: make_open_palm() if i % 2 == 0 else make_closed_fist(),
            start_ms=t,
            duration_ms=600,
        )
    )

    assert all(out.state == FSMState.IDLE for out in all_outputs)
    assert _events_of_type(all_outputs, MediaCommandEvent) == []
    assert _events_of_type(all_outputs, VolumeSetEvent) == []


def test_cooldown_expires_to_idle_when_hand_absent_800ms() -> None:
    """GES-REQ-09 #2: COOLDOWN transitions to IDLE if hand remained absent >= 800 ms."""
    fsm = GestureFSM(AppConfig())
    armed_ts = _arm_fsm(fsm, start_ms=0)

    t1 = armed_ts + 50
    fsm.process_frame(make_hand_frame(make_victory_hand(), timestamp_ms=t1))
    out_cd = fsm.process_frame(make_hand_frame(make_victory_hand(), timestamp_ms=t1 + 260))
    assert out_cd.state == FSMState.COOLDOWN

    # Hand disappears immediately past both cooldown (700 ms) and absent reset (800 ms)
    t_fire = t1 + 260
    fsm.process_frame(make_hand_frame(None, timestamp_ms=t_fire + 50))
    out_idle = fsm.process_frame(make_hand_frame(None, timestamp_ms=t_fire + 850))
    assert out_idle.state == FSMState.IDLE


def test_clutch_hold_tolerates_micro_loss_under_100ms_and_resets_at_100ms() -> None:
    """GES-REQ-05 #4: micro-loss < 100 ms preserves wake hold; >= 100 ms resets hold to 0.0."""
    fsm = GestureFSM(AppConfig())

    fsm.process_frame(make_hand_frame(make_open_palm(), timestamp_ms=0))
    out_150 = fsm.process_frame(make_hand_frame(make_open_palm(), timestamp_ms=150))
    assert out_150.hold_progress == pytest.approx(150 / 350, abs=1e-6)

    # 60 ms micro-loss (< 100 ms) preserves hold progress and still arms at 360 ms
    fsm.process_frame(make_hand_frame(None, timestamp_ms=180))
    out_resume = fsm.process_frame(make_hand_frame(make_open_palm(), timestamp_ms=210))
    assert out_resume.state == FSMState.IDLE
    assert out_resume.hold_progress == pytest.approx(210 / 350, abs=1e-6)
    out_arm = fsm.process_frame(make_hand_frame(make_open_palm(), timestamp_ms=360))
    assert out_arm.state == FSMState.ARMED

    # Now test >= 100 ms absence resets hold in IDLE
    fsm2 = GestureFSM(AppConfig())
    fsm2.process_frame(make_hand_frame(make_open_palm(), timestamp_ms=0))
    fsm2.process_frame(make_hand_frame(make_open_palm(), timestamp_ms=200))
    out_lost = fsm2.process_frame(make_hand_frame(None, timestamp_ms=320))
    assert out_lost.hold_progress == 0.0
    out_after = fsm2.process_frame(make_hand_frame(make_open_palm(), timestamp_ms=360))
    assert out_after.state == FSMState.IDLE
    assert out_after.hold_progress == 0.0


def test_pinch_drag_converges_smoothly_with_default_ema_alpha() -> None:
    """GES-REQ-03 + GES-REQ-06: default EMA (0.35) smoothly engages pinch and converges to 0.90."""
    fsm = GestureFSM(AppConfig())
    armed_ts = _arm_fsm(fsm, start_ms=0, center=(0.50, 0.50))

    # Feed pinch frames at y=0.50 until EMA pinch_ratio drops below 0.32
    t = armed_ts + 33
    engaged_ts: int | None = None
    for _ in range(10):
        out = fsm.process_frame(
            make_hand_frame(make_pinch_hand(center=(0.50, 0.50), pinch_ratio=0.20), timestamp_ms=t),
            _audio(0.40),
        )
        if out.state == FSMState.ACTIVE_VOLUME:
            engaged_ts = t
            break
        t += 33
    assert engaged_ts is not None
    assert fsm.vol_anchor == pytest.approx(0.40)

    # Hold hand steady at y=0.31 for 15 frames at 30 FPS -> EMA converges close to 0.90
    drag_frames = make_frame_sequence(
        lambda _i, _ts: make_pinch_hand(center=(0.50, 0.31), pinch_ratio=0.20),
        start_ms=engaged_ts + 33,
        duration_ms=500,
        fps=30,
    )
    drag_outputs = _feed(fsm, drag_frames)
    vol_events = _events_of_type(drag_outputs, VolumeSetEvent)
    assert len(vol_events) >= 3
    levels = [evt.level_scalar for evt in vol_events if isinstance(evt, VolumeSetEvent)]
    # Strictly monotonic increase without overshoot above 0.90
    assert levels == sorted(levels)
    assert levels[-1] == pytest.approx(0.90, abs=0.01)


# ---------------------------------------------------------------------------
# Dual-axis PINCH_DRAG: horizontal continuous anchored ACTIVE_SEEK with axis lock
# ---------------------------------------------------------------------------


def test_gesture_thresholds_validates_seek_parameters() -> None:
    """Validate defaults and range bounds for all legacy and continuous seek thresholds."""
    defaults = GestureThresholds()
    assert defaults.seek_deadzone_x == pytest.approx(0.04)
    assert defaults.seek_axis_dominance == pytest.approx(1.35)
    assert defaults.seek_step_dx == pytest.approx(0.06)
    assert defaults.seek_min_interval_ms == 220
    assert defaults.seek_step_seconds == pytest.approx(5.0)
    assert defaults.seek_horizontal_span == pytest.approx(0.35)
    assert defaults.seek_scrub_span_seconds == pytest.approx(60.0)
    assert defaults.seek_scrub_interval_ms == 80
    assert defaults.seek_min_delta_seconds == pytest.approx(0.25)

    with pytest.raises(ValueError, match="seek_deadzone_x"):
        GestureThresholds(seek_deadzone_x=0.0)
    with pytest.raises(ValueError, match="seek_deadzone_x"):
        GestureThresholds(seek_deadzone_x=0.26)
    with pytest.raises(ValueError, match="seek_axis_dominance"):
        GestureThresholds(seek_axis_dominance=0.99)
    with pytest.raises(ValueError, match="seek_axis_dominance"):
        GestureThresholds(seek_axis_dominance=4.1)
    with pytest.raises(ValueError, match="seek_step_dx"):
        GestureThresholds(seek_step_dx=0.005)
    with pytest.raises(ValueError, match="seek_step_dx"):
        GestureThresholds(seek_step_dx=0.31)
    with pytest.raises(ValueError, match="seek_min_interval_ms"):
        GestureThresholds(seek_min_interval_ms=49)
    with pytest.raises(ValueError, match="seek_min_interval_ms"):
        GestureThresholds(seek_min_interval_ms=2001)
    with pytest.raises(ValueError, match="seek_step_seconds"):
        GestureThresholds(seek_step_seconds=0.5)
    with pytest.raises(ValueError, match="seek_step_seconds"):
        GestureThresholds(seek_step_seconds=61.0)
    with pytest.raises(ValueError, match="seek_horizontal_span"):
        GestureThresholds(seek_horizontal_span=0.09)
    with pytest.raises(ValueError, match="seek_horizontal_span"):
        GestureThresholds(seek_horizontal_span=0.81)
    with pytest.raises(ValueError, match="seek_scrub_span_seconds"):
        GestureThresholds(seek_scrub_span_seconds=4.9)
    with pytest.raises(ValueError, match="seek_scrub_span_seconds"):
        GestureThresholds(seek_scrub_span_seconds=601.0)
    with pytest.raises(ValueError, match="seek_scrub_interval_ms"):
        GestureThresholds(seek_scrub_interval_ms=32)
    with pytest.raises(ValueError, match="seek_scrub_interval_ms"):
        GestureThresholds(seek_scrub_interval_ms=501)
    with pytest.raises(ValueError, match="seek_min_delta_seconds"):
        GestureThresholds(seek_min_delta_seconds=0.04)
    with pytest.raises(ValueError, match="seek_min_delta_seconds"):
        GestureThresholds(seek_min_delta_seconds=5.1)


def test_horizontal_pinch_lock_emits_start_and_optional_immediate_move() -> None:
    """Locking horizontal emits GestureEvent + start; immediate move emits only past min delta."""
    cfg = AppConfig(
        thresholds=GestureThresholds(ema_alpha_pinch=1.0, ema_alpha_position=1.0),
        volume=VolumeConfig(target_app="chrome.exe"),
    )
    fsm = GestureFSM(cfg)
    armed_ts = _arm_fsm(fsm, start_ms=0, center=(0.40, 0.50))

    t0 = armed_ts + 33
    engage = fsm.process_frame(
        make_hand_frame(make_pinch_hand(center=(0.40, 0.50), pinch_ratio=0.25), timestamp_ms=t0),
        _audio(0.45, target="chrome.exe"),
    )
    assert engage.state == FSMState.ACTIVE_VOLUME
    assert fsm.x_anchor == pytest.approx(0.40)
    assert fsm.pinch_axis is None

    # Inside horizontal deadzone (dx=0.03 < 0.04) -> stays unlocked ACTIVE_VOLUME, 0 events
    out_dz = fsm.process_frame(
        make_hand_frame(
            make_pinch_hand(center=(0.43, 0.50), pinch_ratio=0.25),
            timestamp_ms=t0 + 40,
        )
    )
    assert out_dz.state == FSMState.ACTIVE_VOLUME
    assert fsm.pinch_axis is None
    assert out_dz.events == ()

    # Lock right at deadzone boundary (dx=0.04 -> delta_s=0.0 < 0.25) -> GestureEvent + start only
    out_lock = fsm.process_frame(
        make_hand_frame(
            make_pinch_hand(center=(0.44, 0.50), pinch_ratio=0.25),
            timestamp_ms=t0 + 80,
        )
    )
    assert out_lock.state == FSMState.ACTIVE_SEEK
    assert out_lock.previous_state == FSMState.ACTIVE_VOLUME
    assert fsm.pinch_axis == "horizontal"
    assert len(out_lock.events) == 2
    assert isinstance(out_lock.events[0], GestureEvent)
    assert out_lock.events[0].gesture == GestureType.PINCH_DRAG
    assert out_lock.events[0].previous_state == FSMState.ACTIVE_VOLUME
    assert out_lock.events[0].current_state == FSMState.ACTIVE_SEEK
    assert isinstance(out_lock.events[1], SeekScrubEvent)
    assert out_lock.events[1].phase == "start"
    assert out_lock.events[1].delta_seconds == pytest.approx(0.0)
    assert out_lock.events[1].normalized_delta == pytest.approx(0.0)
    assert out_lock.events[1].target_app == "chrome.exe"

    # Separate session: single-frame jump past deadzone + min delta -> GestureEvent + start + move
    fsm2 = GestureFSM(cfg)
    armed_ts2 = _arm_fsm(fsm2, start_ms=0, center=(0.40, 0.50))
    t2 = armed_ts2 + 33
    fsm2.process_frame(
        make_hand_frame(make_pinch_hand(center=(0.40, 0.50), pinch_ratio=0.25), timestamp_ms=t2),
        _audio(0.45, target="chrome.exe"),
    )
    # x=0.51 -> raw_dx=+0.11, effective_dx=+0.07, norm=+0.20, delta=+12.0s
    out_jump = fsm2.process_frame(
        make_hand_frame(
            make_pinch_hand(center=(0.51, 0.50), pinch_ratio=0.25),
            timestamp_ms=t2 + 40,
        )
    )
    assert out_jump.state == FSMState.ACTIVE_SEEK
    assert len(out_jump.events) == 3
    assert isinstance(out_jump.events[0], GestureEvent)
    assert isinstance(out_jump.events[1], SeekScrubEvent)
    assert out_jump.events[1].phase == "start"
    assert isinstance(out_jump.events[2], SeekScrubEvent)
    assert out_jump.events[2].phase == "move"
    assert out_jump.events[2].normalized_delta == pytest.approx(0.20, abs=1e-6)
    assert out_jump.events[2].delta_seconds == pytest.approx(12.0, abs=1e-6)
    assert out_jump.events[2].target_app == "chrome.exe"
    assert _events_of_type([out_lock, out_jump], VolumeSetEvent) == []
    assert _events_of_type([out_lock, out_jump], MediaCommandEvent) == []


def test_continuous_seek_scrub_forward_and_reverse_through_zero_relative_to_anchor() -> None:
    """Continuous scrubbing moves smoothly forward, back to 0, and negative relative to x_anchor."""
    cfg = AppConfig(
        thresholds=GestureThresholds(
            ema_alpha_pinch=1.0,
            ema_alpha_position=1.0,
            seek_scrub_interval_ms=80,
        ),
        volume=VolumeConfig(target_app="spotify.exe"),
    )
    fsm = GestureFSM(cfg)
    armed_ts = _arm_fsm(fsm, start_ms=0, center=(0.50, 0.50))

    t0 = armed_ts + 33
    fsm.process_frame(
        make_hand_frame(make_pinch_hand(center=(0.50, 0.50), pinch_ratio=0.25), timestamp_ms=t0),
        _audio(0.50, target="spotify.exe"),
    )

    # Lock & scrub right: x=0.61 -> raw_dx=+0.11, eff=+0.07, norm=+0.2, delta=+12.0s
    out1 = fsm.process_frame(
        make_hand_frame(
            make_pinch_hand(center=(0.61, 0.50), pinch_ratio=0.25),
            timestamp_ms=t0 + 40,
        )
    )
    scrubs1 = _events_of_type([out1], SeekScrubEvent)
    assert [s.phase for s in scrubs1 if isinstance(s, SeekScrubEvent)] == ["start", "move"]
    assert isinstance(scrubs1[1], SeekScrubEvent)
    assert scrubs1[1].delta_seconds == pytest.approx(12.0, abs=1e-6)

    # Scrub further right: x=0.715 -> raw_dx=+0.215, eff=+0.175, norm=+0.5, delta=+30.0s
    out2 = fsm.process_frame(
        make_hand_frame(
            make_pinch_hand(center=(0.715, 0.50), pinch_ratio=0.25),
            timestamp_ms=t0 + 130,
        )
    )
    scrubs2 = _events_of_type([out2], SeekScrubEvent)
    assert len(scrubs2) == 1
    assert isinstance(scrubs2[0], SeekScrubEvent)
    assert scrubs2[0].phase == "move"
    assert scrubs2[0].delta_seconds == pytest.approx(30.0, abs=1e-6)
    assert scrubs2[0].normalized_delta == pytest.approx(0.5, abs=1e-6)

    # Reverse smoothly back into anchor deadzone (x=0.50) -> delta_seconds returns to 0.0
    out3 = fsm.process_frame(
        make_hand_frame(
            make_pinch_hand(center=(0.50, 0.50), pinch_ratio=0.25),
            timestamp_ms=t0 + 220,
        )
    )
    scrubs3 = _events_of_type([out3], SeekScrubEvent)
    assert len(scrubs3) == 1
    assert isinstance(scrubs3[0], SeekScrubEvent)
    assert scrubs3[0].phase == "move"
    assert scrubs3[0].delta_seconds == pytest.approx(0.0, abs=1e-9)
    assert scrubs3[0].normalized_delta == pytest.approx(0.0, abs=1e-9)

    # Continue left past anchor to x=0.39 -> raw_dx=-0.11, eff=-0.07, norm=-0.2, delta=-12.0s
    out4 = fsm.process_frame(
        make_hand_frame(
            make_pinch_hand(center=(0.39, 0.50), pinch_ratio=0.25),
            timestamp_ms=t0 + 310,
        )
    )
    scrubs4 = _events_of_type([out4], SeekScrubEvent)
    assert len(scrubs4) == 1
    assert isinstance(scrubs4[0], SeekScrubEvent)
    assert scrubs4[0].phase == "move"
    assert scrubs4[0].delta_seconds == pytest.approx(-12.0, abs=1e-6)
    assert scrubs4[0].normalized_delta == pytest.approx(-0.2, abs=1e-6)
    assert scrubs4[0].target_app == "spotify.exe"
    assert _events_of_type([out1, out2, out3, out4], VolumeSetEvent) == []
    assert _events_of_type([out1, out2, out3, out4], MediaCommandEvent) == []


def test_active_seek_rate_limiting_and_jitter_filtering() -> None:
    """Scrub moves enforce seek_scrub_interval_ms rate limit and seek_min_delta_seconds filter."""
    cfg = AppConfig(
        thresholds=GestureThresholds(
            ema_alpha_pinch=1.0,
            ema_alpha_position=1.0,
            seek_scrub_interval_ms=80,
            seek_min_delta_seconds=0.25,
        )
    )
    fsm = GestureFSM(cfg)
    armed_ts = _arm_fsm(fsm, start_ms=0, center=(0.30, 0.50))

    t0 = armed_ts + 33
    fsm.process_frame(
        make_hand_frame(make_pinch_hand(center=(0.30, 0.50), pinch_ratio=0.25), timestamp_ms=t0),
        _audio(0.50),
    )

    # First lock + move at t1 (x=0.41 -> eff=0.07 -> delta=+12.0s)
    t1 = t0 + 40
    out1 = fsm.process_frame(
        make_hand_frame(make_pinch_hand(center=(0.41, 0.50), pinch_ratio=0.25), timestamp_ms=t1)
    )
    scrubs1 = _events_of_type([out1], SeekScrubEvent)
    assert [e.phase for e in scrubs1 if isinstance(e, SeekScrubEvent)] == ["start", "move"]

    # Large move 50 ms later (< 80 ms) -> suppressed by interval
    out_too_soon = fsm.process_frame(
        make_hand_frame(
            make_pinch_hand(center=(0.55, 0.50), pinch_ratio=0.25),
            timestamp_ms=t1 + 50,
        )
    )
    assert out_too_soon.state == FSMState.ACTIVE_SEEK
    assert _events_of_type([out_too_soon], SeekScrubEvent) == []

    # At t1 + 79 ms -> still suppressed
    out_almost = fsm.process_frame(
        make_hand_frame(
            make_pinch_hand(center=(0.55, 0.50), pinch_ratio=0.25),
            timestamp_ms=t1 + 79,
        )
    )
    assert _events_of_type([out_almost], SeekScrubEvent) == []

    # At t1 + 80 ms with tiny jitter (+0.001 => ~0.17s < 0.25s) -> suppressed by min delta
    out_jitter = fsm.process_frame(
        make_hand_frame(
            make_pinch_hand(center=(0.411, 0.50), pinch_ratio=0.25),
            timestamp_ms=t1 + 80,
        )
    )
    assert _events_of_type([out_jitter], SeekScrubEvent) == []

    # At t1 + 90 ms with meaningful move (x=0.445 -> eff=0.105 -> +18.0s) -> emits move
    out_ok = fsm.process_frame(
        make_hand_frame(
            make_pinch_hand(center=(0.445, 0.50), pinch_ratio=0.25),
            timestamp_ms=t1 + 90,
        )
    )
    scrubs_ok = _events_of_type([out_ok], SeekScrubEvent)
    assert len(scrubs_ok) == 1
    assert isinstance(scrubs_ok[0], SeekScrubEvent)
    assert scrubs_ok[0].phase == "move"
    assert scrubs_ok[0].delta_seconds == pytest.approx(18.0, abs=1e-6)


def test_pinch_axis_lock_isolation_vertical_and_horizontal() -> None:
    """Locking vertical ignores horizontal drift; locking horizontal ignores vertical drift."""
    cfg = AppConfig(thresholds=GestureThresholds(ema_alpha_pinch=1.0, ema_alpha_position=1.0))

    # Case A: Vertical lock ignores subsequent large horizontal drift
    fsm_v = GestureFSM(cfg)
    armed_v = _arm_fsm(fsm_v, start_ms=0, center=(0.50, 0.50))
    t0 = armed_v + 33
    fsm_v.process_frame(
        make_hand_frame(make_pinch_hand(center=(0.50, 0.50), pinch_ratio=0.25), timestamp_ms=t0),
        _audio(0.40),
    )
    out_v = fsm_v.process_frame(
        make_hand_frame(
            make_pinch_hand(center=(0.50, 0.44), pinch_ratio=0.25),
            timestamp_ms=t0 + 40,
        )
    )
    assert out_v.state == FSMState.ACTIVE_VOLUME
    assert fsm_v.pinch_axis == "vertical"
    assert len(_events_of_type([out_v], VolumeSetEvent)) == 1

    drift_v_outputs = []
    for idx, x in enumerate((0.60, 0.72, 0.84), start=1):
        out = fsm_v.process_frame(
            make_hand_frame(
                make_pinch_hand(center=(x, 0.44), pinch_ratio=0.25),
                timestamp_ms=t0 + 40 + idx * 100,
            )
        )
        drift_v_outputs.append(out)
        assert out.state == FSMState.ACTIVE_VOLUME
        assert fsm_v.pinch_axis == "vertical"
    assert _events_of_type(drift_v_outputs, SeekScrubEvent) == []
    assert _events_of_type(drift_v_outputs, MediaCommandEvent) == []

    # Case B: Horizontal lock ignores subsequent large vertical drift (zero VolumeSetEvent)
    fsm_h = GestureFSM(cfg)
    armed_h = _arm_fsm(fsm_h, start_ms=0, center=(0.50, 0.50))
    th0 = armed_h + 33
    fsm_h.process_frame(
        make_hand_frame(make_pinch_hand(center=(0.50, 0.50), pinch_ratio=0.25), timestamp_ms=th0),
        _audio(0.40),
    )
    out_h = fsm_h.process_frame(
        make_hand_frame(
            make_pinch_hand(center=(0.57, 0.50), pinch_ratio=0.25),
            timestamp_ms=th0 + 40,
        )
    )
    assert out_h.state == FSMState.ACTIVE_SEEK
    assert fsm_h.pinch_axis == "horizontal"
    assert _events_of_type([out_h], VolumeSetEvent) == []

    drift_h_outputs = []
    for idx, y in enumerate((0.20, 0.80, 0.15), start=1):
        out = fsm_h.process_frame(
            make_hand_frame(
                make_pinch_hand(center=(0.57, y), pinch_ratio=0.25),
                timestamp_ms=th0 + 40 + idx * 90,
            )
        )
        drift_h_outputs.append(out)
        assert out.state == FSMState.ACTIVE_SEEK
        assert fsm_h.pinch_axis == "horizontal"
    assert _events_of_type(drift_h_outputs, VolumeSetEvent) == []


def test_active_seek_release_hysteresis_emits_end_and_clears_anchors() -> None:
    """ACTIVE_SEEK holds inside [pinch_enter, pinch_exit] and emits end on > pinch_exit."""
    cfg = AppConfig(
        thresholds=GestureThresholds(ema_alpha_pinch=1.0, ema_alpha_position=1.0),
        volume=VolumeConfig(target_app="chrome.exe"),
    )
    fsm = GestureFSM(cfg)
    armed_ts = _arm_fsm(fsm, start_ms=0, center=(0.50, 0.50))

    t0 = armed_ts + 33
    fsm.process_frame(
        make_hand_frame(make_pinch_hand(center=(0.50, 0.50), pinch_ratio=0.25), timestamp_ms=t0),
        _audio(0.50, target="chrome.exe"),
    )
    # x=0.61 -> eff=+0.07, norm=+0.2, delta=+12.0s
    fsm.process_frame(
        make_hand_frame(
            make_pinch_hand(center=(0.61, 0.50), pinch_ratio=0.25),
            timestamp_ms=t0 + 40,
        )
    )
    assert fsm.state == FSMState.ACTIVE_SEEK

    # Inside hysteresis deadband (0.42 <= 0.48) -> stays ACTIVE_SEEK, no end event
    out_hold = fsm.process_frame(
        make_hand_frame(
            make_pinch_hand(center=(0.61, 0.50), pinch_ratio=0.42),
            timestamp_ms=t0 + 130,
        )
    )
    assert out_hold.state == FSMState.ACTIVE_SEEK
    assert out_hold.events == ()

    # Open beyond pinch_exit (0.50 > 0.48) -> ARMED, emits SeekScrubEvent(phase="end")
    exit_ts = t0 + 170
    out_exit = fsm.process_frame(
        make_hand_frame(
            make_pinch_hand(center=(0.61, 0.50), pinch_ratio=0.50),
            timestamp_ms=exit_ts,
        )
    )
    assert out_exit.state == FSMState.ARMED
    assert len(out_exit.events) == 1
    end_evt = out_exit.events[0]
    assert isinstance(end_evt, SeekScrubEvent)
    assert end_evt.phase == "end"
    assert end_evt.delta_seconds == pytest.approx(12.0, abs=1e-6)
    assert end_evt.normalized_delta == pytest.approx(0.2, abs=1e-6)
    assert end_evt.timestamp_ms == exit_ts
    assert end_evt.target_app == "chrome.exe"
    assert fsm.x_anchor is None
    assert fsm.y_anchor is None
    assert fsm.vol_anchor is None
    assert fsm.pinch_axis is None


def test_active_seek_micro_loss_preserves_state_and_sustained_loss_emits_end() -> None:
    """Micro-loss < 200 ms preserves ACTIVE_SEEK without end; >= 200 ms emits end and releases."""
    cfg = AppConfig(
        thresholds=GestureThresholds(ema_alpha_pinch=1.0, ema_alpha_position=1.0),
        volume=VolumeConfig(target_app="chrome.exe"),
    )
    fsm = GestureFSM(cfg)
    armed_ts = _arm_fsm(fsm, start_ms=0, center=(0.45, 0.50))

    t0 = armed_ts + 33
    fsm.process_frame(
        make_hand_frame(make_pinch_hand(center=(0.45, 0.50), pinch_ratio=0.25), timestamp_ms=t0),
        _audio(0.50, target="chrome.exe"),
    )
    # Lock ACTIVE_SEEK at x=0.56 -> raw_dx=+0.11, eff=+0.07, norm=+0.2, delta=+12.0s
    t_lock = t0 + 40
    out_lock = fsm.process_frame(
        make_hand_frame(
            make_pinch_hand(center=(0.56, 0.50), pinch_ratio=0.25),
            timestamp_ms=t_lock,
        )
    )
    assert out_lock.state == FSMState.ACTIVE_SEEK
    scrubs_lock = _events_of_type([out_lock], SeekScrubEvent)
    assert [e.phase for e in scrubs_lock if isinstance(e, SeekScrubEvent)] == ["start", "move"]

    # Micro-loss spanning 150 ms (< 200 ms) preserves ACTIVE_SEEK without emitting "end"
    for offset in (40, 90, 150):
        lost = fsm.process_frame(make_hand_frame(None, timestamp_ms=t_lock + offset))
        assert lost.state == FSMState.ACTIVE_SEEK
        assert lost.events == ()
        assert fsm.pinch_axis == "horizontal"
        assert fsm.x_anchor == pytest.approx(0.45)

    # Reappear at 180 ms (< 200 ms) at x=0.665 -> raw_dx=+0.215, eff=+0.175 -> +30.0s
    t_reappear = t_lock + 180
    out_reappear = fsm.process_frame(
        make_hand_frame(
            make_pinch_hand(center=(0.665, 0.50), pinch_ratio=0.25),
            timestamp_ms=t_reappear,
        )
    )
    assert out_reappear.state == FSMState.ACTIVE_SEEK
    scrubs_reappear = _events_of_type([out_reappear], SeekScrubEvent)
    assert len(scrubs_reappear) == 1
    assert isinstance(scrubs_reappear[0], SeekScrubEvent)
    assert scrubs_reappear[0].phase == "move"
    assert scrubs_reappear[0].delta_seconds == pytest.approx(30.0, abs=1e-6)

    # Sustained absence >= 200 ms -> ARMED cleanly AND emits SeekScrubEvent(phase="end")
    out_220 = fsm.process_frame(make_hand_frame(None, timestamp_ms=t_reappear + 220))
    assert out_220.state == FSMState.ARMED
    assert len(out_220.events) == 1
    end_evt = out_220.events[0]
    assert isinstance(end_evt, SeekScrubEvent)
    assert end_evt.phase == "end"
    assert end_evt.delta_seconds == pytest.approx(30.0, abs=1e-6)
    assert end_evt.normalized_delta == pytest.approx(0.5, abs=1e-6)
    assert end_evt.target_app == "chrome.exe"
    assert fsm.x_anchor is None
    assert fsm.y_anchor is None
    assert fsm.pinch_axis is None

    # Continued absence >= 800 ms -> IDLE with no duplicate end event
    out_800 = fsm.process_frame(make_hand_frame(None, timestamp_ms=t_reappear + 800))
    assert out_800.state == FSMState.IDLE
    assert out_800.events == ()

    # Also verify sustained loss detected on hand-reappear frame (>= 200 ms after micro-loss)
    fsm2 = GestureFSM(cfg)
    armed_ts2 = _arm_fsm(fsm2, start_ms=0, center=(0.45, 0.50))
    t2 = armed_ts2 + 33
    fsm2.process_frame(
        make_hand_frame(make_pinch_hand(center=(0.45, 0.50), pinch_ratio=0.25), timestamp_ms=t2),
        _audio(0.50, target="chrome.exe"),
    )
    fsm2.process_frame(
        make_hand_frame(
            make_pinch_hand(center=(0.56, 0.50), pinch_ratio=0.25),
            timestamp_ms=t2 + 40,
        )
    )
    # Brief absent frame at +100ms (< 200ms), then hand reappears at +260ms (>= 200ms)
    out_brief = fsm2.process_frame(make_hand_frame(None, timestamp_ms=t2 + 140))
    assert out_brief.state == FSMState.ACTIVE_SEEK
    assert out_brief.events == ()
    out_return = fsm2.process_frame(
        make_hand_frame(make_neutral_hand(center=(0.56, 0.50)), timestamp_ms=t2 + 300)
    )
    assert out_return.state == FSMState.ARMED
    end_evts = _events_of_type([out_return], SeekScrubEvent)
    assert len(end_evts) == 1
    assert isinstance(end_evts[0], SeekScrubEvent)
    assert end_evts[0].phase == "end"
    assert end_evts[0].delta_seconds == pytest.approx(12.0, abs=1e-6)
    assert end_evts[0].target_app == "chrome.exe"


def test_disable_cancels_active_seek_and_clears_anchors() -> None:
    """Calling disable() during ACTIVE_SEEK transitions to DISABLED and clears all anchors."""
    cfg = AppConfig(thresholds=GestureThresholds(ema_alpha_pinch=1.0, ema_alpha_position=1.0))
    fsm = GestureFSM(cfg)
    armed_ts = _arm_fsm(fsm, start_ms=0, center=(0.50, 0.50))

    t0 = armed_ts + 33
    fsm.process_frame(
        make_hand_frame(make_pinch_hand(center=(0.50, 0.50), pinch_ratio=0.25), timestamp_ms=t0),
        _audio(0.50),
    )
    fsm.process_frame(
        make_hand_frame(
            make_pinch_hand(center=(0.56, 0.50), pinch_ratio=0.25),
            timestamp_ms=t0 + 40,
        )
    )
    assert fsm.state == FSMState.ACTIVE_SEEK
    assert fsm.pinch_axis == "horizontal"

    fsm.disable()
    assert fsm.state == FSMState.DISABLED
    assert fsm.x_anchor is None
    assert fsm.y_anchor is None
    assert fsm.vol_anchor is None
    assert fsm.pinch_axis is None

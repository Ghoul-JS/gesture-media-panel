"""Unit tests for domain models, config invariants, ports, and GestureCommandMapper (GES-REQ-10)."""

from __future__ import annotations

from dataclasses import FrozenInstanceError

import pytest

from gesture_media_panel.domain.events import GestureEvent
from gesture_media_panel.domain.mapping import GestureCommandMapper
from gesture_media_panel.domain.models import (
    AppConfig,
    AudioSessionInfo,
    AudioState,
    CameraConfig,
    FSMState,
    GestureThresholds,
    GestureType,
    Landmark2D,
    MediaCommand,
    NowPlayingTrack,
    SystemHealthState,
    VolumeConfig,
)
from gesture_media_panel.ports import (
    AudioController,
    CapturedVisionFrame,
    ConfigRepository,
    EventPublisher,
    FrameSource,
    HandTracker,
    MediaController,
    NowPlayingProvider,
    VisionSource,
)


def test_default_models_instantiate_and_are_frozen() -> None:
    cfg = AppConfig()
    assert cfg.schema_version == 1
    assert cfg.host == "127.0.0.1"
    assert cfg.port == 8765
    assert cfg.gesture_map[GestureType.VICTORY] == MediaCommand.PLAY_PAUSE
    assert cfg.gesture_map[GestureType.CLOSED_FIST] == MediaCommand.TOGGLE_MUTE
    assert cfg.gesture_map[GestureType.SWIPE_RIGHT] == MediaCommand.NEXT_TRACK
    assert cfg.gesture_map[GestureType.SWIPE_LEFT] == MediaCommand.PREV_TRACK
    assert cfg.gesture_map[GestureType.OPEN_PALM_TAP] == MediaCommand.NOOP
    assert SystemHealthState.AUDIO_UNAVAILABLE.value == "AUDIO_UNAVAILABLE"

    with pytest.raises(FrozenInstanceError):
        cfg.port = 9999  # type: ignore[misc]

    # gesture_map is wrapped in MappingProxyType (immutable)
    with pytest.raises(TypeError):
        cfg.gesture_map[GestureType.VICTORY] = MediaCommand.NOOP  # type: ignore[index]

    lm = Landmark2D(0.5, 0.5, 0.0)
    with pytest.raises(FrozenInstanceError):
        lm.x = 0.1  # type: ignore[misc]

    session = AudioSessionInfo("chrome.exe", "Google Chrome", 0.5, False, True)
    audio = AudioState("chrome.exe", "chrome.exe", 0.5, False, (session,))
    track = NowPlayingTrack("Song", "Artist", "Spotify", "PLAYING", True)
    assert audio.available_sessions[0].process_name == "chrome.exe"
    assert track.available is True


@pytest.mark.parametrize(
    "kwargs",
    [
        {"pinch_enter": 0.50, "pinch_exit": 0.40},  # inverted hysteresis (Scenario 10.3)
        {"pinch_enter": 0.40, "pinch_exit": 0.44},  # margin < 0.05
        {"pinch_enter": 0.04, "pinch_exit": 0.48},  # below 0.05
        {"pinch_enter": 0.32, "pinch_exit": 1.25},  # above 1.2
        {"finger_extended_enter": 1.02, "finger_extended_exit": 1.15},  # inverted finger hysteresis
        {"finger_extended_enter": 1.10, "finger_extended_exit": 1.10},  # equal finger thresholds
        {"ema_alpha_pinch": 0.04},
        {"ema_alpha_position": 1.05},
        {"ema_alpha_swipe": 0.0},
        {"wake_hold_ms": 99},
        {"victory_hold_ms": 50},
        {"fist_hold_ms": 80},
        {"palm_tap_hold_ms": 50},
        {"armed_timeout_ms": 999},
        {"swipe_window_ms": 50},
        {"swipe_min_dx": 0.0},
        {"swipe_dominance_ratio": 0.9},
        {"max_wake_speed": 0.0},
    ],
)
def test_gesture_thresholds_reject_invalid_invariants(kwargs: dict[str, object]) -> None:
    """GES-REQ-10 Scenario 10.3: invalid thresholds raise ValueError."""
    with pytest.raises(ValueError):
        GestureThresholds(**kwargs)  # type: ignore[arg-type]


def test_gesture_thresholds_accept_exact_minimum_pinch_margin() -> None:
    th = GestureThresholds(pinch_enter=0.30, pinch_exit=0.35)
    assert th.pinch_exit - th.pinch_enter == pytest.approx(0.05)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"vertical_span": 0.09},
        {"vertical_span": 0.85},
        {"deadzone_y": -0.01},
        {"deadzone_y": 0.11},
        {"min_step_scalar": 0.0005},
        {"min_step_scalar": 0.15},
        {"min_emit_interval_ms": -1},
        {"target_app": "   "},
    ],
)
def test_volume_config_rejects_invalid_invariants(kwargs: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        VolumeConfig(**kwargs)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"device_index": -1},
        {"width": 0},
        {"height": -480},
        {"idle_fps": 0},
        {"idle_fps": 40, "active_fps": 30},
        {"min_detection_confidence": 0.0},
        {"min_tracking_confidence": 1.2},
    ],
)
def test_camera_config_rejects_invalid_invariants(kwargs: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        CameraConfig(**kwargs)  # type: ignore[arg-type]


def test_mapper_default_mapping_and_noop_filtering() -> None:
    mapper = GestureCommandMapper(AppConfig())

    assert mapper.is_gesture_enabled(GestureType.VICTORY) is True
    assert mapper.is_gesture_enabled(GestureType.OPEN_PALM_TAP) is False
    assert mapper.is_gesture_enabled(GestureType.OPEN_PALM) is False
    assert mapper.is_gesture_enabled(GestureType.PINCH_DRAG) is False

    victory_evt = GestureEvent(
        timestamp_ms=1260,
        gesture=GestureType.VICTORY,
        previous_state=FSMState.ARMED,
        current_state=FSMState.COOLDOWN,
        confidence=0.95,
        hold_ms=260,
    )
    cmd_evt = mapper.map_gesture_event(victory_evt)
    assert cmd_evt is not None
    assert cmd_evt.command == MediaCommand.PLAY_PAUSE
    assert cmd_evt.source_gesture == GestureType.VICTORY
    assert cmd_evt.target_app == "master"

    palm_tap_evt = GestureEvent(
        timestamp_ms=1500,
        gesture=GestureType.OPEN_PALM_TAP,
        previous_state=FSMState.ARMED,
        current_state=FSMState.COOLDOWN,
        confidence=0.95,
        hold_ms=260,
    )
    assert mapper.map_gesture_event(palm_tap_evt) is None


def test_mapper_hot_reload_swaps_swipes_and_disables_gestures() -> None:
    """GES-REQ-10 Scenarios 10.1 & 10.2: hot-reload remaps swipes and disables CLOSED_FIST."""
    mapper = GestureCommandMapper(AppConfig())

    updated = AppConfig(
        volume=VolumeConfig(target_app="chrome.exe"),
        gesture_map={
            GestureType.VICTORY: MediaCommand.PLAY_PAUSE,
            GestureType.CLOSED_FIST: MediaCommand.NOOP,
            GestureType.SWIPE_RIGHT: MediaCommand.PREV_TRACK,
            GestureType.SWIPE_LEFT: MediaCommand.NEXT_TRACK,
            GestureType.OPEN_PALM_TAP: MediaCommand.PLAY_PAUSE,
        },
    )
    mapper.update_config(updated)

    swipe_right = GestureEvent(
        1200, GestureType.SWIPE_RIGHT, FSMState.ARMED, FSMState.COOLDOWN, 0.9
    )
    mapped = mapper.map_gesture_event(swipe_right)
    assert mapped is not None
    assert mapped.command == MediaCommand.PREV_TRACK
    assert mapped.target_app == "chrome.exe"

    fist = GestureEvent(1500, GestureType.CLOSED_FIST, FSMState.ARMED, FSMState.COOLDOWN, 0.9, 360)
    assert mapper.map_gesture_event(fist) is None
    assert mapper.is_gesture_enabled(GestureType.CLOSED_FIST) is False
    assert mapper.is_gesture_enabled(GestureType.OPEN_PALM_TAP) is True


def test_all_port_protocols_are_runtime_checkable() -> None:
    protocols = (
        FrameSource,
        HandTracker,
        VisionSource,
        AudioController,
        MediaController,
        NowPlayingProvider,
        EventPublisher,
        ConfigRepository,
    )
    for proto in protocols:
        assert getattr(proto, "_is_runtime_protocol", False) is True
    assert CapturedVisionFrame is not None


def test_conftest_make_app_config_fixture(make_app_config) -> None:
    cfg = make_app_config(port=9000)
    assert isinstance(cfg, AppConfig)
    assert cfg.port == 9000

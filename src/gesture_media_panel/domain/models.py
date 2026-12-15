"""Pure domain models, enums, value objects, and validated config (GES-REQ-01, GES-REQ-10)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType

from gesture_media_panel.domain.voice_models import VoiceConfig

_PINCH_HYSTERESIS_MIN_MARGIN = 0.05
_FLOAT_TOLERANCE = 1e-9


class FSMState(str, Enum):
    """Finite state machine states for gesture control."""

    DISABLED = "DISABLED"
    IDLE = "IDLE"
    ARMED = "ARMED"
    ACTIVE_VOLUME = "ACTIVE_VOLUME"
    ACTIVE_SEEK = "ACTIVE_SEEK"
    COOLDOWN = "COOLDOWN"


class GestureType(str, Enum):
    """Canonical gestures recognized by the pure domain core."""

    NONE = "NONE"
    OPEN_PALM = "OPEN_PALM"
    PINCH_DRAG = "PINCH_DRAG"
    VICTORY = "VICTORY"  # Ergonomic alias: PEACE
    CLOSED_FIST = "CLOSED_FIST"
    SWIPE_LEFT = "SWIPE_LEFT"
    SWIPE_RIGHT = "SWIPE_RIGHT"
    OPEN_PALM_TAP = "OPEN_PALM_TAP"  # Optional remappable gesture (NOOP by default)


class MediaCommand(str, Enum):
    """Discrete media transport and audio commands."""

    NOOP = "NOOP"
    PLAY_PAUSE = "PLAY_PAUSE"
    NEXT_TRACK = "NEXT_TRACK"
    PREV_TRACK = "PREV_TRACK"
    TOGGLE_MUTE = "TOGGLE_MUTE"
    # Reserved for Phase 2 (Chrome/Edge Browser Extension):
    SEEK_FORWARD = "SEEK_FORWARD"
    SEEK_BACKWARD = "SEEK_BACKWARD"
    # Phase 3 (Voice Assistant trigger from remappable gesture):
    VOICE_LISTEN = "VOICE_LISTEN"


class SystemHealthState(str, Enum):
    """Operational health states of the local runtime."""

    OK = "OK"
    PAUSED = "PAUSED"
    CAMERA_BUSY = "CAMERA_BUSY"
    CAMERA_DISCONNECTED = "CAMERA_DISCONNECTED"
    MODEL_MISSING = "MODEL_MISSING"
    AUDIO_RECOVERING = "AUDIO_RECOVERING"
    AUDIO_UNAVAILABLE = "AUDIO_UNAVAILABLE"


@dataclass(frozen=True, slots=True)
class Landmark2D:
    """Normalized coordinate in [0.0, 1.0] in user-perspective space."""

    x: float
    y: float
    z: float = 0.0


@dataclass(frozen=True, slots=True)
class AudioSessionInfo:
    """Snapshot of a single Windows WASAPI audio session."""

    process_name: str  # e.g. "chrome.exe", "spotify.exe"
    display_name: str
    volume: float  # [0.0, 1.0]
    muted: bool
    active: bool


@dataclass(frozen=True, slots=True)
class AudioState:
    """Current audio control state across Master or per-app session target."""

    configured_target: str  # "master" or process name e.g. "chrome.exe"
    effective_target: str  # "master", "master_fallback", "target_unavailable", or process name
    volume: float  # [0.0, 1.0]
    muted: bool
    available_sessions: tuple[AudioSessionInfo, ...] = ()


@dataclass(frozen=True, slots=True)
class NowPlayingTrack:
    """Optional media metadata exposed by Windows SMTC or Phase 2 extension."""

    title: str
    artist: str
    app_id: str
    playback_status: str  # "PLAYING" | "PAUSED" | "STOPPED" | "UNKNOWN"
    available: bool = True


@dataclass(frozen=True, slots=True)
class GestureThresholds:
    """Validated timing, geometry, hysteresis, swipe, and smoothing thresholds."""

    wake_hold_ms: int = 350
    victory_hold_ms: int = 250
    fist_hold_ms: int = 350
    palm_tap_hold_ms: int = 250
    armed_timeout_ms: int = 4000
    hand_absent_reset_ms: int = 800
    volume_loss_grace_ms: int = 200
    victory_cooldown_ms: int = 700
    fist_cooldown_ms: int = 800
    palm_tap_cooldown_ms: int = 700
    swipe_cooldown_ms: int = 800
    pinch_enter: float = 0.32
    pinch_exit: float = 0.48
    finger_extended_enter: float = 1.15
    finger_extended_exit: float = 1.02
    victory_spread_min: float = 0.25
    max_wake_speed: float = 0.45  # Normalized units / second (FPS-independent)
    swipe_window_ms: int = 300
    swipe_min_dx: float = 0.18
    swipe_dominance_ratio: float = 1.8
    ema_alpha_pinch: float = 0.35
    ema_alpha_position: float = 0.35
    ema_alpha_swipe: float = 0.50
    seek_deadzone_x: float = 0.04
    seek_axis_dominance: float = 1.35
    seek_step_dx: float = 0.06
    seek_min_interval_ms: int = 220
    seek_step_seconds: float = 5.0
    seek_horizontal_span: float = 0.35
    seek_scrub_span_seconds: float = 60.0
    seek_scrub_interval_ms: int = 80
    seek_min_delta_seconds: float = 0.25

    def __post_init__(self) -> None:
        if (
            not (0.05 <= self.pinch_enter < self.pinch_exit <= 1.2)
            or (self.pinch_exit - self.pinch_enter)
            < (_PINCH_HYSTERESIS_MIN_MARGIN - _FLOAT_TOLERANCE)
        ):
            raise ValueError(
                "pinch_enter must be less than pinch_exit by at least 0.05 within [0.05, 1.2]"
            )
        if not (0.7 <= self.finger_extended_exit < self.finger_extended_enter <= 2.0):
            raise ValueError(
                "finger_extended_exit must be strictly less than finger_extended_enter"
            )
        if not (
            0.05 <= self.ema_alpha_pinch <= 1.0
            and 0.05 <= self.ema_alpha_position <= 1.0
            and 0.05 <= self.ema_alpha_swipe <= 1.0
        ):
            raise ValueError("EMA alpha values must be within [0.05, 1.0]")
        if (
            self.wake_hold_ms < 100
            or self.victory_hold_ms < 100
            or self.fist_hold_ms < 100
            or self.palm_tap_hold_ms < 100
        ):
            raise ValueError("Hold durations must be >= 100 ms")
        if self.armed_timeout_ms < 1000 or self.swipe_window_ms < 100:
            raise ValueError("armed_timeout_ms must be >= 1000 ms and swipe_window_ms >= 100 ms")
        if self.hand_absent_reset_ms < 100 or self.volume_loss_grace_ms < 0:
            raise ValueError(
                "hand_absent_reset_ms must be >= 100 ms and volume_loss_grace_ms >= 0 ms"
            )
        if (
            self.victory_cooldown_ms < 0
            or self.fist_cooldown_ms < 0
            or self.palm_tap_cooldown_ms < 0
            or self.swipe_cooldown_ms < 0
        ):
            raise ValueError("Cooldown durations must be >= 0 ms")
        if self.victory_spread_min <= 0.0 or self.max_wake_speed <= 0.0:
            raise ValueError("victory_spread_min and max_wake_speed must be > 0")
        if self.swipe_min_dx <= 0.0 or self.swipe_dominance_ratio < 1.0:
            raise ValueError("swipe_min_dx must be > 0 and swipe_dominance_ratio >= 1.0")
        if not (0.0 < self.seek_deadzone_x <= 0.25):
            raise ValueError("seek_deadzone_x must be within (0.0, 0.25]")
        if not (1.0 <= self.seek_axis_dominance <= 4.0):
            raise ValueError("seek_axis_dominance must be within [1.0, 4.0]")
        if not (0.01 <= self.seek_step_dx <= 0.30):
            raise ValueError("seek_step_dx must be within [0.01, 0.30]")
        if not (50 <= self.seek_min_interval_ms <= 2000):
            raise ValueError("seek_min_interval_ms must be within [50, 2000]")
        if not (1.0 <= self.seek_step_seconds <= 60.0):
            raise ValueError("seek_step_seconds must be within [1.0, 60.0]")
        if not (0.10 <= self.seek_horizontal_span <= 0.80):
            raise ValueError("seek_horizontal_span must be within [0.10, 0.80]")
        if not (5.0 <= self.seek_scrub_span_seconds <= 600.0):
            raise ValueError("seek_scrub_span_seconds must be within [5.0, 600.0]")
        if not (33 <= self.seek_scrub_interval_ms <= 500):
            raise ValueError("seek_scrub_interval_ms must be within [33, 500]")
        if not (0.05 <= self.seek_min_delta_seconds <= 5.0):
            raise ValueError("seek_min_delta_seconds must be within [0.05, 5.0]")


@dataclass(frozen=True, slots=True)
class VolumeConfig:
    """Validated relative volume control and target routing configuration."""

    target_app: str = "master"  # "master" | "chrome.exe" | "msedge.exe" | "spotify.exe" | ...
    fallback_to_master: bool = True
    vertical_span: float = 0.35  # 35% frame height => 100% volume range
    deadzone_y: float = 0.015
    min_step_scalar: float = 0.01  # Minimum 1% step (extrema 0.0 and 1.0 always emitted)
    min_emit_interval_ms: int = 33  # Rate limit ~30 Hz

    def __post_init__(self) -> None:
        if not self.target_app or not self.target_app.strip():
            raise ValueError("target_app must be a non-empty string")
        if not (0.10 <= self.vertical_span <= 0.80):
            raise ValueError("vertical_span must be within [0.10, 0.80]")
        if not (0.0 <= self.deadzone_y <= 0.10):
            raise ValueError("deadzone_y must be within [0.0, 0.10]")
        if not (0.001 <= self.min_step_scalar <= 0.10):
            raise ValueError("min_step_scalar must be within [0.001, 0.10]")
        if self.min_emit_interval_ms < 0:
            raise ValueError("min_emit_interval_ms must be >= 0")


@dataclass(frozen=True, slots=True)
class CameraConfig:
    """Validated camera capture, mirroring, adaptive FPS, and confidence parameters."""

    device_index: int = 0
    width: int = 640
    height: int = 480
    mirror_x: bool = True
    idle_fps: int = 12
    active_fps: int = 30
    idle_downgrade_ms: int = 2000
    min_detection_confidence: float = 0.60
    min_presence_confidence: float = 0.55
    min_tracking_confidence: float = 0.55

    def __post_init__(self) -> None:
        if self.device_index < 0:
            raise ValueError("device_index must be >= 0")
        if self.width <= 0 or self.height <= 0:
            raise ValueError("width and height must be > 0")
        if not (1 <= self.idle_fps <= self.active_fps <= 120):
            raise ValueError(
                "idle_fps and active_fps must satisfy 1 <= idle_fps <= active_fps <= 120"
            )
        if self.idle_downgrade_ms < 100:
            raise ValueError("idle_downgrade_ms must be >= 100 ms")
        if not (
            0.0 < self.min_detection_confidence <= 1.0
            and 0.0 < self.min_presence_confidence <= 1.0
            and 0.0 < self.min_tracking_confidence <= 1.0
        ):
            raise ValueError("Camera confidence thresholds must be within (0.0, 1.0]")


def default_gesture_map() -> Mapping[GestureType, MediaCommand]:
    """Return the canonical immutable default mapping from discrete gestures to media commands."""
    return MappingProxyType(
        {
            GestureType.VICTORY: MediaCommand.PLAY_PAUSE,
            GestureType.CLOSED_FIST: MediaCommand.TOGGLE_MUTE,
            GestureType.SWIPE_RIGHT: MediaCommand.NEXT_TRACK,
            GestureType.SWIPE_LEFT: MediaCommand.PREV_TRACK,
            GestureType.OPEN_PALM_TAP: MediaCommand.NOOP,
        }
    )


@dataclass(frozen=True, slots=True)
class AppConfig:
    """Root validated application configuration."""

    schema_version: int = 1
    host: str = "127.0.0.1"
    port: int = 8765
    camera: CameraConfig = field(default_factory=CameraConfig)
    volume: VolumeConfig = field(default_factory=VolumeConfig)
    thresholds: GestureThresholds = field(default_factory=GestureThresholds)
    gesture_map: Mapping[GestureType, MediaCommand] = field(default_factory=default_gesture_map)
    allowed_extension_origins: tuple[str, ...] = ()
    voice: VoiceConfig = field(default_factory=VoiceConfig)

    def __post_init__(self) -> None:
        if self.schema_version < 1:
            raise ValueError("schema_version must be >= 1")
        if not self.host or not self.host.strip():
            raise ValueError("host must be a non-empty string")
        if not (1 <= self.port <= 65535):
            raise ValueError("port must be within [1, 65535]")

        validated_map: dict[GestureType, MediaCommand] = {}
        for gesture, command in self.gesture_map.items():
            if not isinstance(gesture, GestureType):
                raise ValueError(f"Invalid gesture key in gesture_map: {gesture!r}")
            if not isinstance(command, MediaCommand):
                raise ValueError(f"Invalid command value in gesture_map: {command!r}")
            validated_map[gesture] = command
        object.__setattr__(self, "gesture_map", MappingProxyType(validated_map))
        object.__setattr__(
            self,
            "allowed_extension_origins",
            tuple(self.allowed_extension_origins),
        )

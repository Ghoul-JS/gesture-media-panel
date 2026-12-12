"""Immutable domain events emitted by the pure gesture core."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from gesture_media_panel.domain.models import (
    FSMState,
    GestureType,
    Landmark2D,
    MediaCommand,
    SystemHealthState,
)


@dataclass(frozen=True, slots=True)
class HandFrame:
    """Normalized snapshot of a frame processed by the vision pipeline."""

    frame_id: int
    timestamp_ms: int
    hand_present: bool
    landmarks: tuple[Landmark2D, ...] = ()  # 21 points if hand_present=True, else ()
    handedness: Literal["Left", "Right", "Unknown"] = "Unknown"
    confidence: float = 0.0
    mirrored: bool = True
    fps_actual: float = 0.0


@dataclass(frozen=True, slots=True)
class GestureEvent:
    """Event emitted when the FSM confirms a gesture or state transition."""

    timestamp_ms: int
    gesture: GestureType
    previous_state: FSMState
    current_state: FSMState
    confidence: float
    hold_ms: int = 0


@dataclass(frozen=True, slots=True)
class VolumeDeltaEvent:
    """Relative delta computed from the PINCH_DRAG anchor (for HUD and telemetry)."""

    timestamp_ms: int
    target_app: str
    delta_scalar: float  # Typical range [-1.0, 1.0]
    anchor_y: float
    current_y: float


@dataclass(frozen=True, slots=True)
class VolumeSetEvent:
    """Absolute volume target resulting from relative anchor calculation."""

    timestamp_ms: int
    target_app: str
    level_scalar: float  # Clamped in [0.0, 1.0]
    delta_event: VolumeDeltaEvent | None = None


@dataclass(frozen=True, slots=True)
class MediaCommandEvent:
    """Discrete media transport or mute command decoupled from OS adapters."""

    timestamp_ms: int
    command: MediaCommand
    source_gesture: GestureType
    target_app: str


SeekScrubPhase = Literal["start", "move", "end"]


@dataclass(frozen=True, slots=True)
class SeekScrubEvent:
    """Continuous horizontal pinch scrubbing event anchored to pinch lock position."""

    phase: SeekScrubPhase
    delta_seconds: float
    normalized_delta: float
    timestamp_ms: int
    target_app: str = "master"


@dataclass(frozen=True, slots=True)
class SystemStatusEvent:
    """Operational status or degradation event for UI and System Tray."""

    timestamp_ms: int
    health: SystemHealthState
    fsm_state: FSMState
    code: str  # e.g. "CAMERA_BUSY", "MODEL_MISSING", "AUDIO_DEVICE_CHANGED", "OK"
    message: str
    recoverable: bool = True


DomainEvent = (
    GestureEvent
    | VolumeDeltaEvent
    | VolumeSetEvent
    | MediaCommandEvent
    | SeekScrubEvent
    | SystemStatusEvent
)

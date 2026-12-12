"""Distance-invariant 2D hand geometry, finger hysteresis, and relative volume math."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

from gesture_media_panel.domain.models import Landmark2D

# Canonical MediaPipe 21-landmark indices
WRIST = 0
THUMB_CMC = 1
THUMB_MCP = 2
THUMB_IP = 3
THUMB_TIP = 4
INDEX_MCP = 5
INDEX_PIP = 6
INDEX_DIP = 7
INDEX_TIP = 8
MIDDLE_MCP = 9
MIDDLE_PIP = 10
MIDDLE_DIP = 11
MIDDLE_TIP = 12
RING_MCP = 13
RING_PIP = 14
RING_DIP = 15
RING_TIP = 16
PINKY_MCP = 17
PINKY_PIP = 18
PINKY_DIP = 19
PINKY_TIP = 20

EXPECTED_LANDMARK_COUNT = 21
PALM_CENTER_INDICES: tuple[int, ...] = (WRIST, INDEX_MCP, MIDDLE_MCP, PINKY_MCP)
GEOMETRY_EPSILON: float = 1e-4


def clamp(value: float, low: float, high: float) -> float:
    """Clamp numeric value into [low, high]."""
    if value < low:
        return low
    if value > high:
        return high
    return value


def dist_2d(a: Landmark2D, b: Landmark2D) -> float:
    """Euclidean 2D distance between two landmarks."""
    return math.hypot(a.x - b.x, a.y - b.y)


def _ensure_21_landmarks(landmarks: Sequence[Landmark2D]) -> None:
    if len(landmarks) != EXPECTED_LANDMARK_COUNT:
        raise ValueError(
            f"Expected exactly {EXPECTED_LANDMARK_COUNT} landmarks, got {len(landmarks)}"
        )


def palm_scale(landmarks: Sequence[Landmark2D]) -> float:
    """Distance-invariant palm scale: max(dist_2d(WRIST[0], MIDDLE_MCP[9]), 1e-4)."""
    _ensure_21_landmarks(landmarks)
    return max(dist_2d(landmarks[WRIST], landmarks[MIDDLE_MCP]), GEOMETRY_EPSILON)


def palm_center(landmarks: Sequence[Landmark2D]) -> tuple[float, float]:
    """Stable palm center computed as the 2D mean of [WRIST, INDEX_MCP, MIDDLE_MCP, PINKY_MCP]."""
    _ensure_21_landmarks(landmarks)
    count = float(len(PALM_CENTER_INDICES))
    cx = sum(landmarks[idx].x for idx in PALM_CENTER_INDICES) / count
    cy = sum(landmarks[idx].y for idx in PALM_CENTER_INDICES) / count
    return (cx, cy)


@dataclass(frozen=True, slots=True)
class FingerRatios:
    """Radial extension ratios dist(TIP, WRIST) / max(dist(PIP, WRIST), 1e-4) for 4 fingers."""

    index: float
    middle: float
    ring: float
    pinky: float


@dataclass(frozen=True, slots=True)
class FingerStates:
    """Binary extension state (True=EXTENDED, False=FOLDED) for the 4 main fingers."""

    index: bool = False
    middle: bool = False
    ring: bool = False
    pinky: bool = False


def finger_extension_ratios(landmarks: Sequence[Landmark2D]) -> FingerRatios:
    """Compute rotation-resilient radial extension ratios for index, middle, ring, and pinky."""
    _ensure_21_landmarks(landmarks)
    wrist = landmarks[WRIST]

    def _ratio(tip_idx: int, pip_idx: int) -> float:
        pip_dist = max(dist_2d(landmarks[pip_idx], wrist), GEOMETRY_EPSILON)
        return dist_2d(landmarks[tip_idx], wrist) / pip_dist

    return FingerRatios(
        index=_ratio(INDEX_TIP, INDEX_PIP),
        middle=_ratio(MIDDLE_TIP, MIDDLE_PIP),
        ring=_ratio(RING_TIP, RING_PIP),
        pinky=_ratio(PINKY_TIP, PINKY_PIP),
    )


class FingerHysteresisTracker:
    """Per-finger dual-threshold hysteresis tracker eliminating boundary chattering."""

    def __init__(
        self,
        *,
        enter_threshold: float = 1.15,
        exit_threshold: float = 1.02,
    ) -> None:
        self._validate_thresholds(enter_threshold, exit_threshold)
        self._enter = enter_threshold
        self._exit = exit_threshold
        self._state = FingerStates()

    @staticmethod
    def _validate_thresholds(enter_threshold: float, exit_threshold: float) -> None:
        if exit_threshold >= enter_threshold:
            raise ValueError("exit_threshold must be strictly less than enter_threshold")

    @property
    def state(self) -> FingerStates:
        return self._state

    def update_thresholds(self, *, enter_threshold: float, exit_threshold: float) -> None:
        self._validate_thresholds(enter_threshold, exit_threshold)
        self._enter = enter_threshold
        self._exit = exit_threshold

    def reset(self) -> None:
        self._state = FingerStates()

    def _step_finger(self, current: bool, ratio: float) -> bool:
        if current:
            return ratio >= self._exit
        return ratio > self._enter

    def update(self, ratios: FingerRatios) -> FingerStates:
        self._state = FingerStates(
            index=self._step_finger(self._state.index, ratios.index),
            middle=self._step_finger(self._state.middle, ratios.middle),
            ring=self._step_finger(self._state.ring, ratios.ring),
            pinky=self._step_finger(self._state.pinky, ratios.pinky),
        )
        return self._state


def pinch_ratio(landmarks: Sequence[Landmark2D]) -> float:
    """Normalized thumb-index pinch distance: dist_2d(THUMB_TIP[4], INDEX_TIP[8]) / palm_scale."""
    _ensure_21_landmarks(landmarks)
    return dist_2d(landmarks[THUMB_TIP], landmarks[INDEX_TIP]) / palm_scale(landmarks)


def victory_spread_ratio(landmarks: Sequence[Landmark2D]) -> float:
    """Normalized index-middle tip spread: dist_2d(INDEX_TIP[8], MIDDLE_TIP[12]) / palm_scale."""
    _ensure_21_landmarks(landmarks)
    return dist_2d(landmarks[INDEX_TIP], landmarks[MIDDLE_TIP]) / palm_scale(landmarks)


@dataclass(frozen=True, slots=True)
class HandGeometry:
    """Aggregated scale-invariant geometric features extracted from 21 hand landmarks."""

    palm_scale: float
    palm_center_x: float
    palm_center_y: float
    finger_ratios: FingerRatios
    pinch_ratio: float
    victory_spread_ratio: float


def extract_hand_geometry(landmarks: Sequence[Landmark2D]) -> HandGeometry:
    """Extract all distance-invariant features for a 21-landmark hand snapshot."""
    _ensure_21_landmarks(landmarks)
    scale = palm_scale(landmarks)
    cx, cy = palm_center(landmarks)
    ratios = finger_extension_ratios(landmarks)
    pinch = dist_2d(landmarks[THUMB_TIP], landmarks[INDEX_TIP]) / scale
    spread = dist_2d(landmarks[INDEX_TIP], landmarks[MIDDLE_TIP]) / scale
    return HandGeometry(
        palm_scale=scale,
        palm_center_x=cx,
        palm_center_y=cy,
        finger_ratios=ratios,
        pinch_ratio=pinch,
        victory_spread_ratio=spread,
    )


@dataclass(frozen=True, slots=True)
class RelativeVolumeResult:
    """Output of anchor-relative volume computation with deadzone and clamping."""

    level_scalar: float
    delta_scalar: float
    effective_delta_y: float
    in_deadzone: bool


def compute_relative_volume(
    y_anchor: float,
    y_current: float,
    vol_anchor: float,
    *,
    deadzone_y: float = 0.015,
    vertical_span: float = 0.35,
) -> RelativeVolumeResult:
    """Compute relative volume from anchor with post-deadzone continuity and [0.0, 1.0] clamping.

    Moving the hand upward decreases ``y_current`` so ``raw_dy = y_anchor - y_current > 0``,
    which increases volume.
    """
    if vertical_span <= 0.0:
        raise ValueError("vertical_span must be > 0")
    if deadzone_y < 0.0:
        raise ValueError("deadzone_y must be >= 0")

    clamped_anchor_vol = clamp(vol_anchor, 0.0, 1.0)
    raw_dy = y_anchor - y_current
    abs_dy = abs(raw_dy)

    if abs_dy <= deadzone_y + 1e-12:
        return RelativeVolumeResult(
            level_scalar=clamped_anchor_vol,
            delta_scalar=0.0,
            effective_delta_y=0.0,
            in_deadzone=True,
        )

    effective_dy = math.copysign(abs_dy - deadzone_y, raw_dy)
    delta_scalar = effective_dy / vertical_span
    level_scalar = clamp(clamped_anchor_vol + delta_scalar, 0.0, 1.0)
    return RelativeVolumeResult(
        level_scalar=level_scalar,
        delta_scalar=delta_scalar,
        effective_delta_y=effective_dy,
        in_deadzone=False,
    )


def compute_relative_seek(
    x_anchor: float,
    x_current: float,
    deadzone_x: float,
    horizontal_span: float,
    span_seconds: float,
) -> tuple[float, float]:
    """Compute continuous anchor-relative seek offset in seconds and normalized span delta.

    Returns ``(delta_seconds, normalized_delta)`` where ``normalized_delta`` is
    ``effective_dx / horizontal_span`` clamped to ``[-2.5, 2.5]``.
    """
    if horizontal_span <= 0.0:
        raise ValueError("horizontal_span must be > 0")
    if deadzone_x < 0.0:
        raise ValueError("deadzone_x must be >= 0")
    if span_seconds <= 0.0:
        raise ValueError("span_seconds must be > 0")

    raw_dx = x_current - x_anchor
    abs_dx = abs(raw_dx)
    if abs_dx <= deadzone_x + 1e-12:
        return (0.0, 0.0)

    effective_dx = math.copysign(abs_dx - deadzone_x, raw_dx)
    normalized = max(-2.5, min(2.5, effective_dx / horizontal_span))
    return (normalized * span_seconds, normalized)

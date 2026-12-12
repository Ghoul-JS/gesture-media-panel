"""Static geometric posture classifier and sliding-window swipe detector (GES-REQ-02, 07, 08)."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass

from gesture_media_panel.domain.geometry import (
    FingerHysteresisTracker,
    FingerStates,
    HandGeometry,
)
from gesture_media_panel.domain.models import GestureThresholds, GestureType


@dataclass(frozen=True, slots=True)
class PostureClassification:
    """Result of classifying a single frame's static hand posture."""

    gesture: GestureType
    fingers: FingerStates


class GeometricGestureClassifier:
    """Classifies static hand postures (OPEN_PALM, VICTORY, CLOSED_FIST, NONE) with hysteresis."""

    def __init__(self, thresholds: GestureThresholds | None = None) -> None:
        self._thresholds = thresholds or GestureThresholds()
        self._finger_tracker = FingerHysteresisTracker(
            enter_threshold=self._thresholds.finger_extended_enter,
            exit_threshold=self._thresholds.finger_extended_exit,
        )

    @property
    def finger_states(self) -> FingerStates:
        return self._finger_tracker.state

    def update_thresholds(self, thresholds: GestureThresholds) -> None:
        self._thresholds = thresholds
        self._finger_tracker.update_thresholds(
            enter_threshold=thresholds.finger_extended_enter,
            exit_threshold=thresholds.finger_extended_exit,
        )

    def reset(self) -> None:
        self._finger_tracker.reset()

    def classify_posture(self, geometry: HandGeometry) -> PostureClassification:
        fingers = self._finger_tracker.update(geometry.finger_ratios)

        if fingers.index and fingers.middle and fingers.ring and fingers.pinky:
            return PostureClassification(gesture=GestureType.OPEN_PALM, fingers=fingers)

        if (
            fingers.index
            and fingers.middle
            and not fingers.ring
            and not fingers.pinky
            and (geometry.victory_spread_ratio + 1e-12) >= self._thresholds.victory_spread_min
        ):
            return PostureClassification(gesture=GestureType.VICTORY, fingers=fingers)

        if not fingers.index and not fingers.middle and not fingers.ring and not fingers.pinky:
            return PostureClassification(gesture=GestureType.CLOSED_FIST, fingers=fingers)

        return PostureClassification(gesture=GestureType.NONE, fingers=fingers)


@dataclass(frozen=True, slots=True)
class SwipeSample:
    """Time-stamped smoothed palm position inside the swipe sliding window."""

    timestamp_ms: int
    x: float
    y: float


class SwipeWindowDetector:
    """Time-bounded sliding-window detector for dominant horizontal swipes (+X right, -X left)."""

    def __init__(self, thresholds: GestureThresholds | None = None) -> None:
        self._thresholds = thresholds or GestureThresholds()
        self._samples: deque[SwipeSample] = deque()

    def __len__(self) -> int:
        return len(self._samples)

    def update_thresholds(self, thresholds: GestureThresholds) -> None:
        self._thresholds = thresholds

    def clear(self) -> None:
        """Clear trajectory history (mandatory anti-rebound after swipe confirmation)."""
        self._samples.clear()

    def add_sample(self, timestamp_ms: int, x: float, y: float) -> GestureType:
        """Append a smoothed sample, prune expired history, and detect SWIPE_RIGHT / SWIPE_LEFT."""
        # Guard against non-monotonic timestamps in malformed inputs
        if self._samples and timestamp_ms < self._samples[-1].timestamp_ms:
            self._samples.clear()

        self._samples.append(SwipeSample(timestamp_ms=timestamp_ms, x=x, y=y))
        cutoff_ms = timestamp_ms - self._thresholds.swipe_window_ms
        while self._samples and self._samples[0].timestamp_ms < cutoff_ms:
            self._samples.popleft()

        if len(self._samples) < 2:
            return GestureType.NONE

        latest = self._samples[-1]
        min_dx = self._thresholds.swipe_min_dx
        dominance = self._thresholds.swipe_dominance_ratio

        for earlier in self._samples:
            if earlier is latest:
                break
            dx = latest.x - earlier.x
            abs_dx = abs(dx)
            if abs_dx < min_dx:
                continue
            abs_dy = abs(latest.y - earlier.y)
            if abs_dx >= dominance * abs_dy:
                return GestureType.SWIPE_RIGHT if dx > 0.0 else GestureType.SWIPE_LEFT

        return GestureType.NONE

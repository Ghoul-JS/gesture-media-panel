"""Unit tests for GeometricGestureClassifier and SwipeWindowDetector (GES-REQ-02, 07, 08)."""

from __future__ import annotations

from fixtures.hand_landmarks import (
    make_closed_fist,
    make_hand_with_finger_ratios,
    make_neutral_hand,
    make_open_palm,
    make_victory_hand,
)
from gesture_media_panel.domain.classifier import (
    GeometricGestureClassifier,
    SwipeWindowDetector,
)
from gesture_media_panel.domain.geometry import extract_hand_geometry
from gesture_media_panel.domain.models import GestureThresholds, GestureType


def test_classifier_identifies_open_palm_victory_closed_fist_and_none() -> None:
    clf = GeometricGestureClassifier(GestureThresholds())

    assert clf.classify_posture(extract_hand_geometry(make_open_palm())).gesture == (
        GestureType.OPEN_PALM
    )
    assert clf.classify_posture(
        extract_hand_geometry(make_victory_hand(spread_ratio=0.35))
    ).gesture == GestureType.VICTORY
    assert clf.classify_posture(extract_hand_geometry(make_closed_fist())).gesture == (
        GestureType.CLOSED_FIST
    )
    assert clf.classify_posture(extract_hand_geometry(make_neutral_hand())).gesture == (
        GestureType.NONE
    )


def test_classifier_rejects_victory_when_index_and_middle_are_too_close() -> None:
    """GES-REQ-07: VICTORY requires dist_2d(INDEX_TIP, MIDDLE_TIP) / palm_scale >= 0.25."""
    clf = GeometricGestureClassifier(GestureThresholds(victory_spread_min=0.25))

    close_fingers = extract_hand_geometry(make_victory_hand(spread_ratio=0.18))
    assert clf.classify_posture(close_fingers).gesture == GestureType.NONE

    boundary_spread = extract_hand_geometry(make_victory_hand(spread_ratio=0.25))
    assert clf.classify_posture(boundary_spread).gesture == GestureType.VICTORY


def test_classifier_preserves_finger_hysteresis_between_frames() -> None:
    clf = GeometricGestureClassifier(GestureThresholds())

    # Enter OPEN_PALM with clear extended ratios (> 1.15)
    assert clf.classify_posture(extract_hand_geometry(make_open_palm())).gesture == (
        GestureType.OPEN_PALM
    )

    # All 4 fingers dip into deadband [1.02, 1.15] -> must stay OPEN_PALM
    deadband_hand = make_hand_with_finger_ratios(index=1.08, middle=1.07, ring=1.05, pinky=1.09)
    assert clf.classify_posture(extract_hand_geometry(deadband_hand)).gesture == (
        GestureType.OPEN_PALM
    )

    # After reset(), the same deadband ratios are treated as folded (CLOSED_FIST)
    clf.reset()
    assert clf.classify_posture(extract_hand_geometry(deadband_hand)).gesture == (
        GestureType.CLOSED_FIST
    )


def test_swipe_detector_detects_right_and_left_within_window() -> None:
    """GES-REQ-08 Scenarios 8.1 & 8.2: +X -> SWIPE_RIGHT, -X -> SWIPE_LEFT within 300 ms."""
    detector = SwipeWindowDetector(GestureThresholds())

    # SWIPE_RIGHT: (0.35, 0.50) -> (0.58, 0.52) over 220 ms
    assert detector.add_sample(1000, 0.35, 0.50) == GestureType.NONE
    assert detector.add_sample(1110, 0.46, 0.51) == GestureType.NONE
    assert detector.add_sample(1220, 0.58, 0.52) == GestureType.SWIPE_RIGHT

    # Mandatory anti-rebound clear
    detector.clear()
    assert len(detector) == 0
    assert detector.add_sample(1250, 0.30, 0.50) == GestureType.NONE

    # SWIPE_LEFT: (0.65, 0.50) -> (0.42, 0.48) over 240 ms
    detector.clear()
    assert detector.add_sample(2000, 0.65, 0.50) == GestureType.NONE
    assert detector.add_sample(2120, 0.53, 0.49) == GestureType.NONE
    assert detector.add_sample(2240, 0.42, 0.48) == GestureType.SWIPE_LEFT


def test_swipe_detector_rejects_diagonal_and_vertical_movements() -> None:
    """GES-REQ-08 Scenario 8.3: diagonal (|dx|=0.20, |dy|=0.30, ratio 0.67 < 1.8) is rejected."""
    detector = SwipeWindowDetector(GestureThresholds())

    diagonal_points = [
        (1000, 0.40, 0.30),
        (1067, 0.47, 0.40),
        (1133, 0.53, 0.50),
        (1200, 0.60, 0.60),
    ]
    for ts, x, y in diagonal_points:
        assert detector.add_sample(ts, x, y) == GestureType.NONE

    detector.clear()
    vertical_points = [
        (2000, 0.50, 0.25),
        (2100, 0.51, 0.45),
        (2200, 0.52, 0.65),
    ]
    for ts, x, y in vertical_points:
        assert detector.add_sample(ts, x, y) == GestureType.NONE


def test_swipe_detector_prunes_samples_older_than_window() -> None:
    """Slow horizontal drift exceeding 300 ms window must not trigger a swipe."""
    detector = SwipeWindowDetector(GestureThresholds(swipe_window_ms=300, swipe_min_dx=0.18))

    # Move +0.24 slowly over 600 ms (only +0.12 within any 300 ms slice)
    for step in range(7):
        ts = 1000 + step * 100
        x = 0.30 + step * 0.04
        assert detector.add_sample(ts, x, 0.50) == GestureType.NONE

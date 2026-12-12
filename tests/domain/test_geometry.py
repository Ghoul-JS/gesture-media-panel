"""Unit tests for hand geometry, hysteresis, and relative volume (GES-REQ-02, 06, 07)."""

from __future__ import annotations

import pytest

from fixtures.hand_landmarks import (
    make_closed_fist,
    make_degenerate_hand,
    make_hand_with_finger_ratios,
    make_neutral_hand,
    make_open_palm,
    make_pinch_hand,
    make_victory_hand,
    scale_hand,
    translate_hand,
)
from gesture_media_panel.domain.geometry import (
    GEOMETRY_EPSILON,
    FingerHysteresisTracker,
    FingerRatios,
    compute_relative_seek,
    compute_relative_volume,
    extract_hand_geometry,
    finger_extension_ratios,
    palm_center,
    palm_scale,
    pinch_ratio,
    victory_spread_ratio,
)


@pytest.mark.parametrize(
    "landmarks",
    [
        make_open_palm(),
        make_pinch_hand(pinch_ratio=0.28),
        make_victory_hand(spread_ratio=0.35),
        make_closed_fist(),
        make_neutral_hand(),
    ],
)
def test_fixtures_produce_21_in_bounds_landmarks(landmarks) -> None:
    assert len(landmarks) == 21
    for lm in landmarks:
        assert 0.0 <= lm.x <= 1.0
        assert 0.0 <= lm.y <= 1.0


def test_pinch_ratio_and_finger_ratios_are_scale_invariant() -> None:
    """GES-REQ-02 Scenario 2.1: 0.5x and 2.0x scaling preserves pinch and finger ratios."""
    base = make_pinch_hand(center=(0.5, 0.5), scale=1.0, pinch_ratio=0.28)
    assert palm_scale(base) == pytest.approx(0.20, abs=1e-6)
    assert pinch_ratio(base) == pytest.approx(0.28, abs=1e-6)

    half = scale_hand(base, 0.5)
    double = scale_hand(base, 2.0)

    assert palm_scale(half) == pytest.approx(0.10, abs=1e-6)
    assert palm_scale(double) == pytest.approx(0.40, abs=1e-6)
    assert pinch_ratio(half) == pytest.approx(0.28, abs=1e-6)
    assert pinch_ratio(double) == pytest.approx(0.28, abs=1e-6)

    base_ratios = finger_extension_ratios(base)
    half_ratios = finger_extension_ratios(half)
    double_ratios = finger_extension_ratios(double)
    assert half_ratios.index == pytest.approx(base_ratios.index, abs=1e-6)
    assert half_ratios.middle == pytest.approx(base_ratios.middle, abs=1e-6)
    assert double_ratios.ring == pytest.approx(base_ratios.ring, abs=1e-6)
    assert double_ratios.pinky == pytest.approx(base_ratios.pinky, abs=1e-6)


def test_translation_preserves_ratios_and_shifts_palm_center() -> None:
    base = make_victory_hand(center=(0.40, 0.50), spread_ratio=0.32)
    shifted = translate_hand(base, dx=0.15, dy=-0.10)

    cx, cy = palm_center(shifted)
    assert cx == pytest.approx(0.55, abs=1e-6)
    assert cy == pytest.approx(0.40, abs=1e-6)
    assert victory_spread_ratio(shifted) == pytest.approx(0.32, abs=1e-6)
    assert pinch_ratio(shifted) == pytest.approx(pinch_ratio(base), abs=1e-6)


def test_finger_hysteresis_eliminates_boundary_chattering() -> None:
    """GES-REQ-02 Scenario 2.2: finger stays EXTENDED in [1.02, 1.15] and folds only < 1.02."""
    tracker = FingerHysteresisTracker(enter_threshold=1.15, exit_threshold=1.02)

    # Starts folded; ratio inside deadband [1.02, 1.15] must stay folded
    s0 = tracker.update(FingerRatios(index=1.10, middle=1.05, ring=1.14, pinky=1.02))
    assert (s0.index, s0.middle, s0.ring, s0.pinky) == (False, False, False, False)

    # Cross enter threshold (> 1.15) -> EXTENDED
    s1 = tracker.update(FingerRatios(index=1.20, middle=0.90, ring=0.80, pinky=0.80))
    assert s1.index is True

    # Fluctuate inside deadband [1.02, 1.15] -> remains stably EXTENDED
    for fluctuating_ratio in (1.10, 1.06, 1.12, 1.02):
        st = tracker.update(
            FingerRatios(index=fluctuating_ratio, middle=0.90, ring=0.80, pinky=0.80)
        )
        assert st.index is True

    # Drop strictly below exit threshold (< 1.02) -> FOLDED
    s_folded = tracker.update(FingerRatios(index=1.01, middle=0.90, ring=0.80, pinky=0.80))
    assert s_folded.index is False

    # Re-entering deadband does not flip back until > 1.15
    s_stay_folded = tracker.update(FingerRatios(index=1.12, middle=0.90, ring=0.80, pinky=0.80))
    assert s_stay_folded.index is False


def test_degenerate_zero_palm_scale_never_raises_zero_division() -> None:
    """GES-REQ-02 Scenario 2.3: coinciding WRIST and MIDDLE_MCP safely use epsilon 1e-4."""
    degenerate = make_degenerate_hand((0.5, 0.5))
    geom = extract_hand_geometry(degenerate)
    assert geom.palm_scale == pytest.approx(GEOMETRY_EPSILON)
    assert geom.pinch_ratio == pytest.approx(0.0)
    assert geom.victory_spread_ratio == pytest.approx(0.0)
    assert geom.finger_ratios == FingerRatios(index=0.0, middle=0.0, ring=0.0, pinky=0.0)


def test_extract_hand_geometry_rejects_wrong_landmark_count() -> None:
    with pytest.raises(ValueError, match="21"):
        extract_hand_geometry(make_open_palm()[:10])


def test_compute_relative_volume_deadzone_continuity_and_clamping() -> None:
    """GES-REQ-06 Scenario 6.2: deadzone +/-0.015, continuous delta, and clamping [0.0, 1.0]."""
    # Inside deadzone (|raw_dy| = 0.010 <= 0.015) -> exact vol_anchor, zero delta
    in_dz = compute_relative_volume(
        y_anchor=0.50,
        y_current=0.49,
        vol_anchor=0.40,
        deadzone_y=0.015,
        vertical_span=0.35,
    )
    assert in_dz.in_deadzone is True
    assert in_dz.delta_scalar == pytest.approx(0.0)
    assert in_dz.level_scalar == pytest.approx(0.40)

    # Exact deadzone boundary
    on_dz = compute_relative_volume(0.50, 0.485, 0.40, deadzone_y=0.015, vertical_span=0.35)
    assert on_dz.in_deadzone is True
    assert on_dz.level_scalar == pytest.approx(0.40)

    # Move hand UP to y=0.31: raw_dy = +0.19, effective_dy = +0.175, delta = +0.50 -> 0.90
    up = compute_relative_volume(0.50, 0.31, 0.40, deadzone_y=0.015, vertical_span=0.35)
    assert up.in_deadzone is False
    assert up.effective_delta_y == pytest.approx(0.175, abs=1e-9)
    assert up.delta_scalar == pytest.approx(0.50, abs=1e-9)
    assert up.level_scalar == pytest.approx(0.90, abs=1e-9)

    # Move hand further UP -> clamped to 1.0
    up_max = compute_relative_volume(0.50, 0.05, 0.40, deadzone_y=0.015, vertical_span=0.35)
    assert up_max.level_scalar == 1.0

    # Move hand DOWN to y=0.80 -> clamped to 0.0 (never negative)
    down_min = compute_relative_volume(0.50, 0.80, 0.40, deadzone_y=0.015, vertical_span=0.35)
    assert down_min.level_scalar == 0.0


def test_hand_with_custom_finger_ratios_matches_requested_values() -> None:
    lm = make_hand_with_finger_ratios(index=1.22, middle=1.08, ring=0.95, pinky=1.30)
    ratios = finger_extension_ratios(lm)
    assert ratios.index == pytest.approx(1.22, abs=1e-6)
    assert ratios.middle == pytest.approx(1.08, abs=1e-6)
    assert ratios.ring == pytest.approx(0.95, abs=1e-6)
    assert ratios.pinky == pytest.approx(1.30, abs=1e-6)


def test_compute_relative_seek_deadzone_linear_mapping_and_clamping() -> None:
    """Continuous seek maps post-deadzone X linearly and clamps normalized delta to [-2.5, 2.5]."""
    # Inside deadzone (|dx| = 0.03 <= 0.04) -> (0.0, 0.0)
    assert compute_relative_seek(0.50, 0.53, 0.04, 0.35, 60.0) == (0.0, 0.0)
    assert compute_relative_seek(0.50, 0.47, 0.04, 0.35, 60.0) == (0.0, 0.0)

    # Exact deadzone boundary -> (0.0, 0.0)
    assert compute_relative_seek(0.50, 0.54, 0.04, 0.35, 60.0) == (0.0, 0.0)
    assert compute_relative_seek(0.50, 0.46, 0.04, 0.35, 60.0) == (0.0, 0.0)

    # Positive linear mapping: raw_dx = +0.215, effective_dx = +0.175 = 0.5 * 0.35 -> +30.0s
    delta_pos, norm_pos = compute_relative_seek(0.50, 0.715, 0.04, 0.35, 60.0)
    assert norm_pos == pytest.approx(0.5, abs=1e-9)
    assert delta_pos == pytest.approx(30.0, abs=1e-9)

    # Negative linear mapping: raw_dx = -0.39, effective_dx = -0.35 = -1.0 * 0.35 -> -60.0s
    delta_neg, norm_neg = compute_relative_seek(0.50, 0.11, 0.04, 0.35, 60.0)
    assert norm_neg == pytest.approx(-1.0, abs=1e-9)
    assert delta_neg == pytest.approx(-60.0, abs=1e-9)

    # Clamping at +2.5 and -2.5 (e.g. narrow span 0.10, large displacement)
    delta_hi, norm_hi = compute_relative_seek(0.10, 0.90, 0.04, 0.10, 60.0)
    assert norm_hi == pytest.approx(2.5)
    assert delta_hi == pytest.approx(150.0)

    delta_lo, norm_lo = compute_relative_seek(0.90, 0.10, 0.04, 0.10, 60.0)
    assert norm_lo == pytest.approx(-2.5)
    assert delta_lo == pytest.approx(-150.0)

    # Invalid arguments raise ValueError
    with pytest.raises(ValueError, match="horizontal_span"):
        compute_relative_seek(0.50, 0.60, 0.04, 0.0, 60.0)
    with pytest.raises(ValueError, match="deadzone_x"):
        compute_relative_seek(0.50, 0.60, -0.01, 0.35, 60.0)
    with pytest.raises(ValueError, match="span_seconds"):
        compute_relative_seek(0.50, 0.60, 0.04, 0.35, 0.0)

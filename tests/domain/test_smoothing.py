"""Deterministic unit tests for EMA smoothing and HandSignalFilter (GES-REQ-03)."""

from __future__ import annotations

import pytest

from gesture_media_panel.domain.smoothing import (
    EMASmoother,
    ExponentialMovingAverage,
    HandSignalFilter,
    SignalSmoother,
)


def test_ema_implements_signal_smoother_protocol() -> None:
    ema = ExponentialMovingAverage(alpha=0.35)
    assert isinstance(ema, SignalSmoother)
    assert EMASmoother is ExponentialMovingAverage
    assert ema.value is None


def test_ema_attenuates_jitter_spike() -> None:
    """GES-REQ-03 Scenario 3.1: 0.50 -> 0.60 -> 0.50 yields 0.535 and 0.52275 (>60% attenuation)."""
    smoother = EMASmoother(alpha=0.35)

    s0 = smoother.update(0.50, timestamp_ms=0)
    s1 = smoother.update(0.60, timestamp_ms=33)
    s2 = smoother.update(0.50, timestamp_ms=66)

    assert s0 == pytest.approx(0.50, abs=1e-12)
    assert s1 == pytest.approx(0.535, abs=1e-12)
    assert s2 == pytest.approx(0.52275, abs=1e-12)
    # Peak noise attenuation: raw spike = 0.10, smoothed spike = 0.035 -> 65% reduction (> 60%)
    reduction = 1.0 - ((s1 - 0.50) / (0.60 - 0.50))
    assert reduction > 0.60


def test_ema_reset_avoids_interpolating_old_position() -> None:
    """GES-REQ-03 Scenario 3.2: after reset, first sample is exact with zero interpolation."""
    smoother = ExponentialMovingAverage(alpha=0.35)
    assert smoother.update(0.20) == pytest.approx(0.20)
    assert smoother.update(0.20) == pytest.approx(0.20)

    smoother.reset()
    assert smoother.value is None
    assert smoother.update(0.80) == pytest.approx(0.80, abs=1e-12)


@pytest.mark.parametrize("bad_alpha", [0.0, 0.049, -0.2, 1.01, 2.0])
def test_ema_rejects_out_of_range_alpha(bad_alpha: float) -> None:
    with pytest.raises(ValueError, match="alpha"):
        ExponentialMovingAverage(alpha=bad_alpha)


def test_hand_signal_filter_independent_channels_and_reset() -> None:
    filt = HandSignalFilter(alpha_pinch=0.35, alpha_position=0.35, alpha_swipe=0.50)
    assert filt.is_initialized is False

    out0 = filt.update(pinch_ratio=0.50, palm_x=0.20, palm_y=0.50, timestamp_ms=100)
    assert filt.is_initialized is True
    assert out0.pinch_ratio == pytest.approx(0.50)
    assert out0.palm_x == pytest.approx(0.20)
    assert out0.swipe_x == pytest.approx(0.20)

    out1 = filt.update(pinch_ratio=0.60, palm_x=0.40, palm_y=0.60, timestamp_ms=133)
    assert out1.pinch_ratio == pytest.approx(0.535)
    assert out1.palm_x == pytest.approx(0.27)
    assert out1.palm_y == pytest.approx(0.535)
    # Swipe uses higher alpha (0.50) for faster trajectory response
    assert out1.swipe_x == pytest.approx(0.30)
    assert out1.swipe_y == pytest.approx(0.55)

    # Hot-update alphas without clearing state
    filt.update_alphas(alpha_pinch=0.50, alpha_position=0.50, alpha_swipe=0.80)
    out2 = filt.update(pinch_ratio=0.535, palm_x=0.27, palm_y=0.535, timestamp_ms=166)
    assert out2.pinch_ratio == pytest.approx(0.535)

    # Clean reset after hand disappearance
    filt.reset()
    assert filt.is_initialized is False
    out3 = filt.update(pinch_ratio=0.25, palm_x=0.80, palm_y=0.30, timestamp_ms=500)
    assert out3.pinch_ratio == pytest.approx(0.25)
    assert out3.palm_x == pytest.approx(0.80)
    assert out3.swipe_x == pytest.approx(0.80)
    assert out3.palm_y == pytest.approx(0.30)

"""Signal smoothing contracts and EMA implementation for hand telemetry (GES-REQ-03)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable


@runtime_checkable
class SignalSmoother(Protocol):
    """Extensible smoothing interface (EMA in MVP; replaceable with One Euro Filter)."""

    def update(self, value: float, timestamp_ms: int | None = None) -> float: ...
    def reset(self) -> None: ...

    @property
    def value(self) -> float | None: ...


class ExponentialMovingAverage:
    """Exponential Moving Average (EMA): s_t = alpha * x_t + (1 - alpha) * s_{t-1}, s_0 = x_0."""

    def __init__(self, alpha: float) -> None:
        self._validate_alpha(alpha)
        self._alpha = alpha
        self._state: float | None = None

    @staticmethod
    def _validate_alpha(alpha: float) -> None:
        if not (0.05 <= alpha <= 1.0):
            raise ValueError(f"EMA alpha must be within [0.05, 1.0], got {alpha}")

    @property
    def alpha(self) -> float:
        return self._alpha

    @property
    def value(self) -> float | None:
        return self._state

    def set_alpha(self, alpha: float) -> None:
        self._validate_alpha(alpha)
        self._alpha = alpha

    def update(self, value: float, timestamp_ms: int | None = None) -> float:
        del timestamp_ms  # Unused by EMA; preserved for SignalSmoother / One Euro compatibility
        if self._state is None:
            self._state = float(value)
        else:
            self._state = (self._alpha * float(value)) + ((1.0 - self._alpha) * self._state)
        return self._state

    def reset(self) -> None:
        self._state = None


# Ergonomic alias referenced in specification scenarios
EMASmoother = ExponentialMovingAverage


@dataclass(frozen=True, slots=True)
class SmoothedHandSignals:
    """Smoothed hand metrics produced per frame by HandSignalFilter."""

    pinch_ratio: float
    palm_x: float
    palm_y: float
    swipe_x: float
    swipe_y: float


class HandSignalFilter:
    """Coordinates independent smoothers for pinch, palm position, and swipe trajectory."""

    def __init__(
        self,
        *,
        alpha_pinch: float = 0.35,
        alpha_position: float = 0.35,
        alpha_swipe: float = 0.50,
    ) -> None:
        self._pinch = ExponentialMovingAverage(alpha_pinch)
        self._palm_x = ExponentialMovingAverage(alpha_position)
        self._palm_y = ExponentialMovingAverage(alpha_position)
        self._swipe_x = ExponentialMovingAverage(alpha_swipe)
        self._swipe_y = ExponentialMovingAverage(alpha_swipe)

    @property
    def is_initialized(self) -> bool:
        return self._pinch.value is not None

    def update(
        self,
        *,
        pinch_ratio: float,
        palm_x: float,
        palm_y: float,
        timestamp_ms: int | None = None,
    ) -> SmoothedHandSignals:
        return SmoothedHandSignals(
            pinch_ratio=self._pinch.update(pinch_ratio, timestamp_ms),
            palm_x=self._palm_x.update(palm_x, timestamp_ms),
            palm_y=self._palm_y.update(palm_y, timestamp_ms),
            swipe_x=self._swipe_x.update(palm_x, timestamp_ms),
            swipe_y=self._swipe_y.update(palm_y, timestamp_ms),
        )

    def update_alphas(
        self,
        *,
        alpha_pinch: float,
        alpha_position: float,
        alpha_swipe: float,
    ) -> None:
        self._pinch.set_alpha(alpha_pinch)
        self._palm_x.set_alpha(alpha_position)
        self._palm_y.set_alpha(alpha_position)
        self._swipe_x.set_alpha(alpha_swipe)
        self._swipe_y.set_alpha(alpha_swipe)

    def reset(self) -> None:
        self._pinch.reset()
        self._palm_x.reset()
        self._palm_y.reset()
        self._swipe_x.reset()
        self._swipe_y.reset()

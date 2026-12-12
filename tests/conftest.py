"""Shared pytest fixtures and deterministic test helpers."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest


class FakeClock:
    """Deterministic monotonic clock for unit and orchestration tests."""

    def __init__(self, initial_ms: int = 0) -> None:
        if initial_ms < 0:
            raise ValueError("initial_ms must be >= 0")
        self._now_ms: int = int(initial_ms)

    @property
    def now_ms(self) -> int:
        return self._now_ms

    @property
    def now_s(self) -> float:
        return self._now_ms / 1000.0

    def advance_ms(self, delta_ms: int) -> int:
        if delta_ms < 0:
            raise ValueError("Monotonic clock cannot move backwards")
        self._now_ms += int(delta_ms)
        return self._now_ms

    def advance_s(self, delta_s: float) -> float:
        if delta_s < 0.0:
            raise ValueError("Monotonic clock cannot move backwards")
        self._now_ms += round(delta_s * 1000.0)
        return self.now_s

    def set_ms(self, timestamp_ms: int) -> int:
        if timestamp_ms < self._now_ms:
            raise ValueError("Monotonic clock cannot move backwards")
        self._now_ms = int(timestamp_ms)
        return self._now_ms

    def monotonic(self) -> float:
        return self.now_s

    def monotonic_ms(self) -> int:
        return self._now_ms

    def __call__(self) -> float:
        return self.now_s


@dataclass(frozen=True, slots=True)
class TempAppPaths:
    """Isolated temporary filesystem paths mirroring %LOCALAPPDATA%\\gesture-media-panel."""

    root_dir: Path
    config_path: Path
    models_dir: Path
    model_path: Path


@pytest.fixture
def fake_clock() -> FakeClock:
    """Provide a deterministic monotonic clock starting at 1000 ms."""
    return FakeClock(initial_ms=1000)


@pytest.fixture
def temp_app_paths(tmp_path: Path) -> TempAppPaths:
    """Provide isolated config and model paths under pytest's tmp_path."""
    root_dir = tmp_path / "gesture-media-panel"
    models_dir = root_dir / "models"
    root_dir.mkdir(parents=True, exist_ok=True)
    models_dir.mkdir(parents=True, exist_ok=True)
    return TempAppPaths(
        root_dir=root_dir,
        config_path=root_dir / "config.json",
        models_dir=models_dir,
        model_path=models_dir / "hand_landmarker.task",
    )


@pytest.fixture
def make_app_config() -> Callable[..., Any]:
    """Lazy factory for domain `AppConfig` instances with optional overrides."""

    def _factory(**overrides: Any) -> Any:
        from gesture_media_panel.domain.models import AppConfig

        return AppConfig(**overrides)

    return _factory

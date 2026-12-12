"""Configuration persistence port contract (UI-REQ-08)."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from gesture_media_panel.domain.models import AppConfig


@runtime_checkable
class ConfigRepository(Protocol):
    """Atomic, validated persistence for AppConfig."""

    def load(self) -> AppConfig: ...
    def save(self, config: AppConfig) -> None: ...
    def reset_defaults(self) -> AppConfig: ...

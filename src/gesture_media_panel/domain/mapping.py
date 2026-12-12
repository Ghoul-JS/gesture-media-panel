"""Configurable mapping from confirmed discrete gestures to MediaCommandEvent (GES-REQ-10)."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

from gesture_media_panel.domain.events import GestureEvent, MediaCommandEvent
from gesture_media_panel.domain.models import AppConfig, GestureType, MediaCommand

DISCRETE_GESTURES: frozenset[GestureType] = frozenset(
    {
        GestureType.VICTORY,
        GestureType.CLOSED_FIST,
        GestureType.SWIPE_RIGHT,
        GestureType.SWIPE_LEFT,
        GestureType.OPEN_PALM_TAP,
    }
)


class GestureCommandMapper:
    """Translates confirmed discrete GestureEvents into MediaCommandEvents per AppConfig."""

    def __init__(self, config: AppConfig | None = None) -> None:
        cfg = config or AppConfig()
        self._gesture_map: Mapping[GestureType, MediaCommand] = MappingProxyType(
            dict(cfg.gesture_map)
        )
        self._target_app: str = cfg.volume.target_app

    @property
    def gesture_map(self) -> Mapping[GestureType, MediaCommand]:
        return self._gesture_map

    @property
    def target_app(self) -> str:
        return self._target_app

    def update_config(self, config: AppConfig) -> None:
        """Hot-apply updated gesture mappings and target app without restarting."""
        self._gesture_map = MappingProxyType(dict(config.gesture_map))
        self._target_app = config.volume.target_app

    def resolve_command(self, gesture: GestureType) -> MediaCommand:
        """Resolve a gesture to its configured MediaCommand (defaults to NOOP)."""
        if gesture not in DISCRETE_GESTURES:
            return MediaCommand.NOOP
        return self._gesture_map.get(gesture, MediaCommand.NOOP)

    def is_gesture_enabled(self, gesture: GestureType) -> bool:
        """Return True iff the discrete gesture is mapped to an active command (!= NOOP)."""
        return self.resolve_command(gesture) != MediaCommand.NOOP

    def map_gesture_event(
        self,
        event: GestureEvent,
        *,
        target_app: str | None = None,
    ) -> MediaCommandEvent | None:
        """Translate a GestureEvent into a MediaCommandEvent, returning None for NOOP gestures."""
        command = self.resolve_command(event.gesture)
        if command == MediaCommand.NOOP:
            return None
        return MediaCommandEvent(
            timestamp_ms=event.timestamp_ms,
            command=command,
            source_gesture=event.gesture,
            target_app=target_app if target_app is not None else self._target_app,
        )

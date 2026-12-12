"""Telemetry and state publishing port contract (UI-REQ-04, UI-REQ-05)."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from gesture_media_panel.domain.events import DomainEvent, HandFrame
from gesture_media_panel.domain.models import (
    AppConfig,
    AudioState,
    FSMState,
    GestureType,
    NowPlayingTrack,
    SystemHealthState,
)


@runtime_checkable
class EventPublisher(Protocol):
    """Publisher toward WebSocket v1.0 UI and System Tray with zero-client optimization."""

    def has_telemetry_subscribers(self) -> bool: ...
    def has_preview_subscribers(self) -> bool: ...

    def publish_landmarks(
        self,
        hand_frame: HandFrame,
        *,
        health: SystemHealthState,
        fsm_state: FSMState,
        candidate_gesture: GestureType,
        hold_progress: float,
        pinch_ratio: float | None,
        audio_state: AudioState,
        latency_ms: float = 0.0,
    ) -> None: ...

    def publish_event(self, event: DomainEvent) -> None: ...

    def publish_state_snapshot(
        self,
        *,
        health: SystemHealthState,
        fsm_state: FSMState,
        camera_enabled: bool,
        preview_active: bool,
        audio_state: AudioState,
        config: AppConfig,
        extension_connected: bool = False,
    ) -> None: ...

    def publish_now_playing(self, track: NowPlayingTrack | None) -> None: ...
    def publish_preview_jpeg(self, jpeg_bytes: bytes, timestamp_ms: int) -> None: ...

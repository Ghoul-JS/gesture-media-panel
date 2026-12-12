"""Hexagonal port contracts (typing.Protocol definitions only)."""

from __future__ import annotations

from gesture_media_panel.ports.audio import AudioController
from gesture_media_panel.ports.config import ConfigRepository
from gesture_media_panel.ports.media import MediaController, NowPlayingProvider
from gesture_media_panel.ports.telemetry import EventPublisher
from gesture_media_panel.ports.vision import (
    CapturedVisionFrame,
    FrameSource,
    HandTracker,
    VisionSource,
)

__all__ = [
    "AudioController",
    "CapturedVisionFrame",
    "ConfigRepository",
    "EventPublisher",
    "FrameSource",
    "HandTracker",
    "MediaController",
    "NowPlayingProvider",
    "VisionSource",
]

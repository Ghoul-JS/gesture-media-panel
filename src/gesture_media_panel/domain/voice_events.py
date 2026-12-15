"""Immutable domain events emitted by the Voice Assistant pipeline."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from gesture_media_panel.domain.voice_models import ActionRisk, VoiceState

VoiceActionStatus = Literal[
    "executed",
    "awaiting_confirmation",
    "confirmed",
    "cancelled",
    "blocked",
    "unmatched",
    "failed",
]


@dataclass(frozen=True, slots=True)
class VoiceStateEvent:
    """Event emitted when the voice assistant transitions between states."""

    previous_state: VoiceState
    current_state: VoiceState
    timestamp_ms: int
    detail: str = ""


@dataclass(frozen=True, slots=True)
class VoiceTranscriptEvent:
    """Event emitted when speech-to-text produces a transcript."""

    text: str
    language: str
    confidence: float
    latency_ms: float
    timestamp_ms: int


@dataclass(frozen=True, slots=True)
class VoiceActionEvent:
    """Event emitted for voice command routing, confirmation, execution, or blocking."""

    transcript: str
    tool_name: str
    risk: ActionRisk
    status: VoiceActionStatus
    summary: str
    timestamp_ms: int
    detail: str = ""


VoiceDomainEvent = VoiceStateEvent | VoiceTranscriptEvent | VoiceActionEvent

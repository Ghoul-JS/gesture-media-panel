"""Voice assistant adapter port contracts (audio capture, STT, planner, hotkey, TTS)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from gesture_media_panel.domain.voice_models import ActionPlan


@dataclass(frozen=True, slots=True)
class TranscriptionResult:
    """Immutable speech-to-text transcription output."""

    text: str
    language: str
    confidence: float
    latency_ms: float


@runtime_checkable
class AudioCapturePort(Protocol):
    """Microphone capture port emitting 16 kHz mono PCM16 utterances."""

    def start(self) -> None: ...
    def stop(self) -> None: ...

    def capture_utterance(
        self,
        *,
        silence_timeout_ms: int,
        max_capture_ms: int,
    ) -> bytes: ...

    def cancel_capture(self) -> None: ...

    @property
    def is_running(self) -> bool: ...

    @property
    def is_available(self) -> bool: ...


@runtime_checkable
class SpeechToTextPort(Protocol):
    """Local or remote speech-to-text transcription port."""

    def load(self, model_name: str) -> None: ...
    def unload(self) -> None: ...

    def transcribe(
        self,
        audio_pcm16: bytes,
        *,
        sample_rate_hz: int = 16000,
        language: str = "es",
    ) -> TranscriptionResult: ...

    @property
    def is_loaded(self) -> bool: ...


@runtime_checkable
class IntentPlannerPort(Protocol):
    """Structured action planner port for utterances not handled by the fast router."""

    def plan(
        self,
        transcript: str,
        *,
        context: Mapping[str, Any] | None = None,
    ) -> ActionPlan | None: ...

    @property
    def is_available(self) -> bool: ...


@runtime_checkable
class HotkeyListenerPort(Protocol):
    """Global push-to-talk hotkey listener port."""

    def start(self, hotkey: str, on_trigger: Callable[[], None]) -> None: ...
    def stop(self) -> None: ...
    def update_hotkey(self, hotkey: str) -> None: ...

    @property
    def is_running(self) -> bool: ...


@runtime_checkable
class TextToSpeechPort(Protocol):
    """Optional spoken feedback synthesizer port."""

    def speak(self, text: str, *, language: str = "es") -> None: ...
    def stop(self) -> None: ...

    @property
    def is_available(self) -> bool: ...

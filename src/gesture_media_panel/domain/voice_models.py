"""Pure domain models, enums, and validated configuration for the Voice Assistant."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType
from typing import Any, Literal

VALID_WHISPER_MODELS: frozenset[str] = frozenset({"tiny", "base", "small", "medium"})
VALID_STT_PROVIDERS: frozenset[str] = frozenset({"auto", "groq", "local"})
VALID_LLM_PROVIDERS: frozenset[str] = frozenset({"groq", "gemini", "openrouter", "ollama", "none"})
VALID_WAKE_WORD_MODES: frozenset[str] = frozenset({"numbana", "openwakeword", "off"})
VALID_TTS_VOICES: frozenset[str] = frozenset(
    {
        "es-CO-SalomeNeural",
        "es-AR-ElenaNeural",
        "es-MX-DaliaNeural",
        "es-ES-ElviraNeural",
    }
)


class VoiceState(str, Enum):
    """Lifecycle states of the voice assistant pipeline."""

    OFF = "OFF"
    IDLE = "IDLE"
    LISTENING_WAKE = "LISTENING_WAKE"
    CAPTURING = "CAPTURING"
    THINKING = "THINKING"
    AWAITING_CONFIRMATION = "AWAITING_CONFIRMATION"
    SPEAKING = "SPEAKING"
    ERROR = "ERROR"


class ActionRisk(str, Enum):
    """Fail-closed safety classification for voice-triggered tool calls."""

    SAFE = "SAFE"
    CONFIRM = "CONFIRM"
    BLOCKED = "BLOCKED"


@dataclass(frozen=True, slots=True)
class VoiceConfig:
    """Validated configuration for voice capture, STT, routing, ducking, LLM, and TTS."""

    enabled: bool = False
    wake_word_enabled: bool = False
    wake_word: str = "hey_jarvis"
    ptt_hotkey: str = "ctrl+alt+space"
    language: str = "es"
    whisper_model: str = "base"
    ducking_enabled: bool = True
    ducking_level: float = 0.20
    silence_timeout_ms: int = 800
    max_capture_ms: int = 8000
    confirmation_timeout_ms: int = 8000
    llm_provider: str = "groq"
    llm_model: str = "openai/gpt-oss-20b"
    llm_base_url: str = "https://api.groq.com/openai/v1"
    tts_enabled: bool = False
    stt_provider: str = "auto"
    groq_api_key: str = ""
    groq_stt_model: str = "whisper-large-v3-turbo"
    input_device: str = "default"
    assistant_name: str = "Numbana"
    tts_voice: str = "es-CO-SalomeNeural"
    wake_word_mode: str = "numbana"
    wake_word_threshold: float = 0.35
    mic_rms_threshold: float = 140.0
    mic_gain: float = 1.8
    spotify_client_id: str = ""
    spotify_client_secret: str = ""

    def __post_init__(self) -> None:
        if not self.wake_word or not self.wake_word.strip():
            raise ValueError("wake_word must be a non-empty string")
        if not self.ptt_hotkey or not self.ptt_hotkey.strip():
            raise ValueError("ptt_hotkey must be a non-empty string")
        if not self.language or not self.language.strip():
            raise ValueError("language must be a non-empty string")
        if self.whisper_model not in VALID_WHISPER_MODELS:
            raise ValueError(
                f"whisper_model must be one of {sorted(VALID_WHISPER_MODELS)}, "
                f"got {self.whisper_model!r}"
            )
        if not (0.0 <= self.ducking_level <= 0.80):
            raise ValueError("ducking_level must be within [0.0, 0.80]")
        if not (300 <= self.silence_timeout_ms <= 3000):
            raise ValueError("silence_timeout_ms must be within [300, 3000]")
        if not (2000 <= self.max_capture_ms <= 20000):
            raise ValueError("max_capture_ms must be within [2000, 20000]")
        if not (3000 <= self.confirmation_timeout_ms <= 20000):
            raise ValueError("confirmation_timeout_ms must be within [3000, 20000]")
        if self.llm_provider not in VALID_LLM_PROVIDERS:
            raise ValueError(
                f"llm_provider must be one of {sorted(VALID_LLM_PROVIDERS)}, "
                f"got {self.llm_provider!r}"
            )
        if self.stt_provider not in VALID_STT_PROVIDERS:
            raise ValueError(
                f"stt_provider must be one of {sorted(VALID_STT_PROVIDERS)}, "
                f"got {self.stt_provider!r}"
            )
        if not isinstance(self.groq_api_key, str):
            raise ValueError(
                f"groq_api_key must be a string, got {type(self.groq_api_key).__name__}"
            )
        object.__setattr__(self, "groq_api_key", self.groq_api_key.strip())
        if not isinstance(self.groq_stt_model, str) or not self.groq_stt_model.strip():
            raise ValueError("groq_stt_model must be a non-empty string")
        if not isinstance(self.input_device, str) or not self.input_device.strip():
            raise ValueError("input_device must be a non-empty string")
        if not isinstance(self.assistant_name, str) or not self.assistant_name.strip():
            raise ValueError("assistant_name must be a non-empty string")
        object.__setattr__(self, "assistant_name", self.assistant_name.strip())
        if not isinstance(self.tts_voice, str) or not self.tts_voice.strip():
            raise ValueError("tts_voice must be a non-empty string")
        object.__setattr__(self, "tts_voice", self.tts_voice.strip())
        if self.wake_word_mode not in VALID_WAKE_WORD_MODES:
            raise ValueError(
                f"wake_word_mode must be one of {sorted(VALID_WAKE_WORD_MODES)}, "
                f"got {self.wake_word_mode!r}"
            )
        if isinstance(self.wake_word_threshold, bool) or not (
            0.10 <= self.wake_word_threshold <= 0.95
        ):
            raise ValueError("wake_word_threshold must be within [0.10, 0.95]")
        if isinstance(self.mic_rms_threshold, bool) or not (
            20.0 <= self.mic_rms_threshold <= 2000.0
        ):
            raise ValueError("mic_rms_threshold must be within [20.0, 2000.0]")
        if isinstance(self.mic_gain, bool) or not (0.5 <= self.mic_gain <= 6.0):
            raise ValueError("mic_gain must be within [0.5, 6.0]")
        if not isinstance(self.spotify_client_id, str):
            raise ValueError(
                "spotify_client_id must be a string, "
                f"got {type(self.spotify_client_id).__name__}"
            )
        object.__setattr__(self, "spotify_client_id", self.spotify_client_id.strip())
        if not isinstance(self.spotify_client_secret, str):
            raise ValueError(
                "spotify_client_secret must be a string, "
                f"got {type(self.spotify_client_secret).__name__}"
            )
        object.__setattr__(self, "spotify_client_secret", self.spotify_client_secret.strip())


@dataclass(frozen=True, slots=True)
class ToolCall:
    """Single structured tool invocation proposed by a router or planner."""

    tool_name: str
    args: Mapping[str, Any]
    risk: ActionRisk
    summary: str

    def __post_init__(self) -> None:
        if not self.tool_name or not self.tool_name.strip():
            raise ValueError("tool_name must be a non-empty string")
        if not isinstance(self.risk, ActionRisk):
            raise ValueError(f"risk must be an ActionRisk, got {self.risk!r}")
        object.__setattr__(self, "args", MappingProxyType(dict(self.args)))


@dataclass(frozen=True, slots=True)
class ActionPlan:
    """Immutable ordered sequence of tool calls produced from a voice transcript."""

    source: Literal["fast_router", "llm_planner"]
    transcript: str
    calls: tuple[ToolCall, ...]
    spoken_response: str = ""

    def __post_init__(self) -> None:
        if self.source not in ("fast_router", "llm_planner"):
            raise ValueError(
                f"source must be 'fast_router' or 'llm_planner', got {self.source!r}"
            )
        object.__setattr__(self, "calls", tuple(self.calls))

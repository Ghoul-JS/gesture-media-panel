"""Voice input and local/cloud speech-to-text adapters."""

from gesture_media_panel.adapters.voice.chime import ChimePlayer
from gesture_media_panel.adapters.voice.faster_whisper_stt import (
    DEFAULT_WHISPER_INITIAL_PROMPT,
    FasterWhisperSTT,
    NullSpeechToText,
    create_speech_to_text,
    pcm16_to_float32,
    resolve_whisper_model_dir,
)
from gesture_media_panel.adapters.voice.groq_stt import (
    GroqSTTError,
    GroqWhisperSTT,
    HybridSpeechToText,
)
from gesture_media_panel.adapters.voice.llm_planner import OpenAICompatibleIntentPlanner
from gesture_media_panel.adapters.voice.mic_capture import (
    NullAudioCapture,
    SoundDeviceAudioCapture,
    compute_pcm16_rms,
    create_audio_capture,
    extract_utterance_from_frames,
    list_input_devices,
    normalize_pcm16_gain,
    resample_pcm16_mono,
)
from gesture_media_panel.adapters.voice.wakeword_listener import (
    NullWakeWordListener,
    OpenWakeWordListener,
    create_wakeword_listener,
)

__all__ = [
    "ChimePlayer",
    "DEFAULT_WHISPER_INITIAL_PROMPT",
    "FasterWhisperSTT",
    "GroqSTTError",
    "GroqWhisperSTT",
    "HybridSpeechToText",
    "NullAudioCapture",
    "NullSpeechToText",
    "NullWakeWordListener",
    "OpenAICompatibleIntentPlanner",
    "OpenWakeWordListener",
    "SoundDeviceAudioCapture",
    "compute_pcm16_rms",
    "create_audio_capture",
    "create_speech_to_text",
    "create_wakeword_listener",
    "extract_utterance_from_frames",
    "list_input_devices",
    "normalize_pcm16_gain",
    "pcm16_to_float32",
    "resample_pcm16_mono",
    "resolve_whisper_model_dir",
]

"""Windows native adapters (WASAPI pycaw, Win32 SendInput, optional WinRT SMTC)."""

from __future__ import annotations

from gesture_media_panel.adapters.windows.audio_worker import AudioWorker
from gesture_media_panel.adapters.windows.pycaw_audio import (
    EFFECTIVE_MASTER_FALLBACK,
    EFFECTIVE_TARGET_UNAVAILABLE,
    MASTER_TARGET,
    PycawAudioController,
)
from gesture_media_panel.adapters.windows.win32_sendinput import (
    COMMAND_TO_VK,
    HARDWAREINPUT,
    INPUT,
    INPUT_KEYBOARD,
    INPUT_UNION,
    KEYBDINPUT,
    KEYEVENTF_EXTENDEDKEY,
    KEYEVENTF_KEYUP,
    MOUSEINPUT,
    VK_MEDIA_NEXT_TRACK,
    VK_MEDIA_PLAY_PAUSE,
    VK_MEDIA_PREV_TRACK,
    VK_VOLUME_MUTE,
    Win32SendInputController,
)
from gesture_media_panel.adapters.windows.win_smtc import (
    UNAVAILABLE_TRACK,
    NullNowPlayingProvider,
    WinSMTCProvider,
    create_now_playing_provider,
)

__all__ = [
    "AudioWorker",
    "COMMAND_TO_VK",
    "EFFECTIVE_MASTER_FALLBACK",
    "EFFECTIVE_TARGET_UNAVAILABLE",
    "HARDWAREINPUT",
    "INPUT",
    "INPUT_KEYBOARD",
    "INPUT_UNION",
    "KEYBDINPUT",
    "KEYEVENTF_EXTENDEDKEY",
    "KEYEVENTF_KEYUP",
    "MASTER_TARGET",
    "MOUSEINPUT",
    "NullNowPlayingProvider",
    "PycawAudioController",
    "UNAVAILABLE_TRACK",
    "VK_MEDIA_NEXT_TRACK",
    "VK_MEDIA_PLAY_PAUSE",
    "VK_MEDIA_PREV_TRACK",
    "VK_VOLUME_MUTE",
    "Win32SendInputController",
    "WinSMTCProvider",
    "create_now_playing_provider",
]

"""Win32 SendInput media transport adapter with strict x64 40-byte INPUT layout (WIN-REQ-07)."""

from __future__ import annotations

import ctypes
import logging
from collections.abc import Callable
from typing import Any

from gesture_media_panel.domain.models import MediaCommand

logger = logging.getLogger(__name__)

# Pointer-sized unsigned integer for 64-bit / 32-bit Windows compatibility.
ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32

INPUT_MOUSE: int = 0
INPUT_KEYBOARD: int = 1
INPUT_HARDWARE: int = 2

KEYEVENTF_EXTENDEDKEY: int = 0x0001
KEYEVENTF_KEYUP: int = 0x0002

VK_LEFT: int = 0x25
VK_RIGHT: int = 0x27
VK_VOLUME_MUTE: int = 0xAD
VK_MEDIA_NEXT_TRACK: int = 0xB0
VK_MEDIA_PREV_TRACK: int = 0xB1
VK_MEDIA_PLAY_PAUSE: int = 0xB3

COMMAND_TO_VK: dict[MediaCommand, int] = {
    MediaCommand.PLAY_PAUSE: VK_MEDIA_PLAY_PAUSE,
    MediaCommand.NEXT_TRACK: VK_MEDIA_NEXT_TRACK,
    MediaCommand.PREV_TRACK: VK_MEDIA_PREV_TRACK,
    MediaCommand.TOGGLE_MUTE: VK_VOLUME_MUTE,
}

ARROW_SEEK_TO_VK: dict[MediaCommand, int] = {
    MediaCommand.SEEK_FORWARD: VK_RIGHT,
    MediaCommand.SEEK_BACKWARD: VK_LEFT,
}


class MOUSEINPUT(ctypes.Structure):
    """Win32 MOUSEINPUT structure (32 bytes on Windows x64)."""

    _fields_ = [
        ("dx", ctypes.c_long),
        ("dy", ctypes.c_long),
        ("mouseData", ctypes.c_uint32),
        ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    """Win32 KEYBDINPUT structure (24 bytes on Windows x64)."""

    _fields_ = [
        ("wVk", ctypes.c_uint16),
        ("wScan", ctypes.c_uint16),
        ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    """Win32 HARDWAREINPUT structure (8 bytes on Windows x64)."""

    _fields_ = [
        ("uMsg", ctypes.c_uint32),
        ("wParamL", ctypes.c_uint16),
        ("wParamH", ctypes.c_uint16),
    ]


class INPUT_UNION(ctypes.Union):
    """Full Win32 INPUT union ensuring exact 32-byte payload alignment on x64."""

    _fields_ = [
        ("mi", MOUSEINPUT),
        ("ki", KEYBDINPUT),
        ("hi", HARDWAREINPUT),
    ]


class INPUT(ctypes.Structure):
    """Win32 INPUT structure (exactly 40 bytes on Windows x64)."""

    _anonymous_ = ("u",)
    _fields_ = [
        ("type", ctypes.c_uint32),
        ("u", INPUT_UNION),
    ]


SendInputCallable = Callable[[int, Any, int], int]
GetLastErrorCallable = Callable[[], int]


def _default_win32_send_input() -> SendInputCallable:
    """Resolve user32.SendInput with use_last_error=True and strict argtypes."""
    win_dll_cls = getattr(ctypes, "WinDLL", None)
    if win_dll_cls is None:
        raise RuntimeError("ctypes.WinDLL is unavailable on this platform")
    user32 = win_dll_cls("user32", use_last_error=True)
    send_input = user32.SendInput
    send_input.argtypes = (ctypes.c_uint, ctypes.POINTER(INPUT), ctypes.c_int)
    send_input.restype = ctypes.c_uint

    def _call(n_inputs: int, p_inputs: Any, cb_size: int) -> int:
        ctypes.set_last_error(0)
        return int(send_input(n_inputs, p_inputs, cb_size))

    return _call


def build_media_key_inputs(vk_code: int) -> ctypes.Array[INPUT]:
    """Build an atomic 2-element INPUT array for key-down + key-up of a media VK."""
    inputs = (INPUT * 2)()
    inputs[0].type = INPUT_KEYBOARD
    inputs[0].ki = KEYBDINPUT(
        wVk=vk_code,
        wScan=0,
        dwFlags=KEYEVENTF_EXTENDEDKEY,
        time=0,
        dwExtraInfo=0,
    )
    inputs[1].type = INPUT_KEYBOARD
    inputs[1].ki = KEYBDINPUT(
        wVk=vk_code,
        wScan=0,
        dwFlags=KEYEVENTF_EXTENDEDKEY | KEYEVENTF_KEYUP,
        time=0,
        dwExtraInfo=0,
    )
    return inputs


class Win32SendInputController:
    """MediaController adapter using Win32 user32.SendInput (focus-independent)."""

    def __init__(
        self,
        *,
        send_input_fn: SendInputCallable | None = None,
        get_last_error_fn: GetLastErrorCallable | None = None,
    ) -> None:
        self._send_input_fn = send_input_fn
        self._get_last_error_fn: GetLastErrorCallable = get_last_error_fn or ctypes.get_last_error

    def supports(self, command: MediaCommand) -> bool:
        """Return True if this Win32 SendInput adapter maps the requested MediaCommand."""
        return command in COMMAND_TO_VK

    def send_command(self, command: MediaCommand, *, target_app: str = "master") -> bool:
        """Atomically dispatch extended key-down + key-up for a global Windows media key."""
        vk_code = COMMAND_TO_VK.get(command)
        if vk_code is None:
            logger.debug("Win32SendInputController does not support command %s", command.value)
            return False

        send_fn = self._resolve_send_input()
        if send_fn is None:
            return False

        inputs = build_media_key_inputs(vk_code)
        cb_size = ctypes.sizeof(INPUT)

        try:
            sent = int(send_fn(2, inputs, cb_size))
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Win32 SendInput raised while dispatching %s (target=%s): %s",
                command.value,
                target_app,
                exc,
            )
            return False

        if sent != 2:
            last_error = self._get_last_error_fn()
            logger.warning(
                "Win32 SendInput delivered %d/2 events for %s (vk=0x%02X, GetLastError=%d); "
                "input may be blocked by UIPI (elevated foreground window).",
                sent,
                command.value,
                vk_code,
                last_error,
            )
            return False

        return True

    def _resolve_send_input(self) -> SendInputCallable | None:
        if self._send_input_fn is not None:
            return self._send_input_fn
        try:
            self._send_input_fn = _default_win32_send_input()
        except Exception as exc:  # noqa: BLE001
            logger.error("Failed to load user32.SendInput: %s", exc)
            return None
        return self._send_input_fn


class Win32ArrowSeekController:
    """MediaController fallback adapter sending Left/Right Arrow keys for relative seek."""

    def __init__(
        self,
        *,
        send_input_fn: SendInputCallable | None = None,
        get_last_error_fn: GetLastErrorCallable | None = None,
    ) -> None:
        self._send_input_fn = send_input_fn
        self._get_last_error_fn: GetLastErrorCallable = get_last_error_fn or ctypes.get_last_error

    def supports(self, command: MediaCommand) -> bool:
        """Return True ONLY for SEEK_FORWARD and SEEK_BACKWARD."""
        return command in ARROW_SEEK_TO_VK

    def send_command(self, command: MediaCommand, *, target_app: str = "master") -> bool:
        """Atomically dispatch extended key-down + key-up for VK_RIGHT or VK_LEFT."""
        vk_code = ARROW_SEEK_TO_VK.get(command)
        if vk_code is None:
            logger.debug("Win32ArrowSeekController does not support command %s", command.value)
            return False

        send_fn = self._resolve_send_input()
        if send_fn is None:
            return False

        inputs = build_media_key_inputs(vk_code)
        cb_size = ctypes.sizeof(INPUT)

        try:
            sent = int(send_fn(len(inputs), inputs, cb_size))
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Win32 Arrow SendInput raised while dispatching %s (target=%s): %s",
                command.value,
                target_app,
                exc,
            )
            return False

        if sent != len(inputs):
            last_error = self._get_last_error_fn()
            logger.warning(
                "Win32 Arrow SendInput delivered %d/%d events for %s (vk=0x%02X, GetLastError=%d); "
                "input may be blocked by UIPI (elevated foreground window).",
                sent,
                len(inputs),
                command.value,
                vk_code,
                last_error,
            )
            return False

        return True

    def _resolve_send_input(self) -> SendInputCallable | None:
        if self._send_input_fn is not None:
            return self._send_input_fn
        try:
            self._send_input_fn = _default_win32_send_input()
        except Exception as exc:  # noqa: BLE001
            logger.error("Failed to load user32.SendInput: %s", exc)
            return None
        return self._send_input_fn

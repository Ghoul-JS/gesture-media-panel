"""Unit and contract tests for Win32SendInputController (WIN-REQ-07)."""

from __future__ import annotations

import ctypes
import logging
import struct
from typing import Any

import pytest

from gesture_media_panel.adapters.windows.win32_sendinput import (
    ARROW_SEEK_TO_VK,
    HARDWAREINPUT,
    INPUT,
    INPUT_KEYBOARD,
    INPUT_UNION,
    KEYBDINPUT,
    KEYEVENTF_EXTENDEDKEY,
    KEYEVENTF_KEYUP,
    MOUSEINPUT,
    VK_LEFT,
    VK_MEDIA_NEXT_TRACK,
    VK_MEDIA_PLAY_PAUSE,
    VK_MEDIA_PREV_TRACK,
    VK_RIGHT,
    VK_VOLUME_MUTE,
    Win32ArrowSeekController,
    Win32SendInputController,
)
from gesture_media_panel.domain.models import MediaCommand
from gesture_media_panel.ports.media import MediaController


def test_win32_input_struct_sizes_strict_x64_contract() -> None:
    """WIN-REQ-07 Scenario 7.1: verify exact x64 alignment (INPUT == 40 bytes)."""
    assert struct.calcsize("P") == 8, "Expected 64-bit Python runtime on Windows AMD64"
    assert ctypes.sizeof(MOUSEINPUT) == 32
    assert ctypes.sizeof(KEYBDINPUT) == 24
    assert ctypes.sizeof(HARDWAREINPUT) == 8
    assert ctypes.sizeof(INPUT_UNION) == 32
    assert ctypes.sizeof(INPUT) == 40


def test_controller_conforms_to_media_controller_protocol() -> None:
    controller = Win32SendInputController(send_input_fn=lambda n, p, cb: n)
    assert isinstance(controller, MediaController)
    assert controller.supports(MediaCommand.PLAY_PAUSE) is True
    assert controller.supports(MediaCommand.NEXT_TRACK) is True
    assert controller.supports(MediaCommand.PREV_TRACK) is True
    assert controller.supports(MediaCommand.TOGGLE_MUTE) is True
    assert controller.supports(MediaCommand.NOOP) is False
    assert controller.supports(MediaCommand.SEEK_FORWARD) is False
    assert controller.supports(MediaCommand.SEEK_BACKWARD) is False


@pytest.mark.parametrize(
    ("command", "expected_vk"),
    [
        (MediaCommand.PLAY_PAUSE, VK_MEDIA_PLAY_PAUSE),
        (MediaCommand.NEXT_TRACK, VK_MEDIA_NEXT_TRACK),
        (MediaCommand.PREV_TRACK, VK_MEDIA_PREV_TRACK),
        (MediaCommand.TOGGLE_MUTE, VK_VOLUME_MUTE),
    ],
)
def test_send_command_dispatches_atomic_keydown_and_keyup(
    command: MediaCommand,
    expected_vk: int,
) -> None:
    """WIN-REQ-07 Scenario 7.2: verify exact atomic 2-event key-down + key-up payload."""
    captured: list[tuple[int, Any, int]] = []

    def fake_send_input(n_inputs: int, p_inputs: Any, cb_size: int) -> int:
        captured.append((n_inputs, p_inputs, cb_size))
        return 2

    controller = Win32SendInputController(send_input_fn=fake_send_input)
    result = controller.send_command(command, target_app="chrome.exe")

    assert result is True
    assert len(captured) == 1
    n_inputs, p_inputs, cb_size = captured[0]
    assert n_inputs == 2
    assert cb_size == 40
    assert len(p_inputs) == 2

    key_down = p_inputs[0]
    key_up = p_inputs[1]

    assert key_down.type == INPUT_KEYBOARD
    assert key_down.ki.wVk == expected_vk
    assert key_down.ki.wScan == 0
    assert key_down.ki.dwFlags == KEYEVENTF_EXTENDEDKEY
    assert key_down.ki.time == 0
    assert key_down.ki.dwExtraInfo == 0

    assert key_up.type == INPUT_KEYBOARD
    assert key_up.ki.wVk == expected_vk
    assert key_up.ki.wScan == 0
    assert key_up.ki.dwFlags == (KEYEVENTF_EXTENDEDKEY | KEYEVENTF_KEYUP)
    assert key_up.ki.time == 0
    assert key_up.ki.dwExtraInfo == 0


def test_send_command_uipi_zero_return_logs_last_error_and_returns_false(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """WIN-REQ-07 Scenario 7.3: UIPI block (return 0) logs GetLastError and never raises."""

    def blocked_send_input(n_inputs: int, p_inputs: Any, cb_size: int) -> int:
        return 0

    controller = Win32SendInputController(
        send_input_fn=blocked_send_input,
        get_last_error_fn=lambda: 5,  # ERROR_ACCESS_DENIED
    )

    with caplog.at_level(logging.WARNING):
        result = controller.send_command(MediaCommand.NEXT_TRACK)

    assert result is False
    assert any("GetLastError=5" in record.getMessage() for record in caplog.records)
    assert any("0/2" in record.getMessage() for record in caplog.records)


def test_send_command_partial_delivery_returns_false(
    caplog: pytest.LogCaptureFixture,
) -> None:
    controller = Win32SendInputController(
        send_input_fn=lambda n, p, cb: 1,
        get_last_error_fn=lambda: 87,
    )

    with caplog.at_level(logging.WARNING):
        assert controller.send_command(MediaCommand.PLAY_PAUSE) is False

    assert any("1/2" in record.getMessage() for record in caplog.records)


def test_unsupported_commands_do_not_invoke_send_input() -> None:
    called = False

    def spy_send_input(n_inputs: int, p_inputs: Any, cb_size: int) -> int:
        nonlocal called
        called = True
        return 2

    controller = Win32SendInputController(send_input_fn=spy_send_input)

    assert controller.send_command(MediaCommand.NOOP) is False
    assert controller.send_command(MediaCommand.SEEK_FORWARD) is False
    assert controller.send_command(MediaCommand.SEEK_BACKWARD) is False
    assert called is False


def test_send_input_exception_is_non_fatal() -> None:
    def exploding_send_input(n_inputs: int, p_inputs: Any, cb_size: int) -> int:
        raise OSError("Simulated user32 error")

    controller = Win32SendInputController(send_input_fn=exploding_send_input)
    assert controller.send_command(MediaCommand.PLAY_PAUSE) is False


def test_arrow_seek_controller_supports_only_seek_commands() -> None:
    controller = Win32ArrowSeekController(send_input_fn=lambda n, p, cb: n)
    assert isinstance(controller, MediaController)
    assert VK_LEFT == 0x25
    assert VK_RIGHT == 0x27
    assert ARROW_SEEK_TO_VK == {
        MediaCommand.SEEK_FORWARD: VK_RIGHT,
        MediaCommand.SEEK_BACKWARD: VK_LEFT,
    }
    assert controller.supports(MediaCommand.SEEK_FORWARD) is True
    assert controller.supports(MediaCommand.SEEK_BACKWARD) is True
    assert controller.supports(MediaCommand.PLAY_PAUSE) is False
    assert controller.supports(MediaCommand.NEXT_TRACK) is False
    assert controller.supports(MediaCommand.PREV_TRACK) is False
    assert controller.supports(MediaCommand.TOGGLE_MUTE) is False
    assert controller.supports(MediaCommand.NOOP) is False


@pytest.mark.parametrize(
    ("command", "expected_vk"),
    [
        (MediaCommand.SEEK_FORWARD, VK_RIGHT),
        (MediaCommand.SEEK_BACKWARD, VK_LEFT),
    ],
)
def test_arrow_seek_controller_dispatches_extended_arrow_keydown_and_keyup(
    command: MediaCommand,
    expected_vk: int,
) -> None:
    captured: list[tuple[int, Any, int]] = []

    def fake_send_input(n_inputs: int, p_inputs: Any, cb_size: int) -> int:
        captured.append((n_inputs, p_inputs, cb_size))
        return 2

    controller = Win32ArrowSeekController(send_input_fn=fake_send_input)
    assert controller.send_command(command, target_app="chrome.exe") is True
    assert len(captured) == 1

    n_inputs, p_inputs, cb_size = captured[0]
    assert n_inputs == 2
    assert cb_size == 40
    assert len(p_inputs) == 2

    key_down, key_up = p_inputs[0], p_inputs[1]
    assert key_down.type == INPUT_KEYBOARD
    assert key_down.ki.wVk == expected_vk
    assert key_down.ki.wScan == 0
    assert key_down.ki.dwFlags == KEYEVENTF_EXTENDEDKEY
    assert key_up.type == INPUT_KEYBOARD
    assert key_up.ki.wVk == expected_vk
    assert key_up.ki.wScan == 0
    assert key_up.ki.dwFlags == (KEYEVENTF_EXTENDEDKEY | KEYEVENTF_KEYUP)


def test_arrow_seek_controller_rejects_non_seek_and_handles_failures() -> None:
    called = False

    def spy_send_input(n_inputs: int, p_inputs: Any, cb_size: int) -> int:
        nonlocal called
        called = True
        return 2

    controller = Win32ArrowSeekController(send_input_fn=spy_send_input)
    assert controller.send_command(MediaCommand.PLAY_PAUSE) is False
    assert controller.send_command(MediaCommand.NEXT_TRACK) is False
    assert controller.send_command(MediaCommand.NOOP) is False
    assert called is False

    blocked = Win32ArrowSeekController(
        send_input_fn=lambda n, p, cb: 0,
        get_last_error_fn=lambda: 5,
    )
    assert blocked.send_command(MediaCommand.SEEK_FORWARD) is False

    exploding = Win32ArrowSeekController(
        send_input_fn=lambda n, p, cb: (_ for _ in ()).throw(OSError("boom")),
    )
    assert exploding.send_command(MediaCommand.SEEK_BACKWARD) is False

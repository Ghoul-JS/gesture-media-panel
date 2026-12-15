"""Unit and contract tests for Win32OSActionExecutor and NullOSActionExecutor."""

from __future__ import annotations

import ctypes
import subprocess
import threading
from pathlib import Path
from typing import Any

import pytest

from gesture_media_panel.adapters.windows.win32_sendinput import (
    INPUT,
    INPUT_KEYBOARD,
    KEYEVENTF_EXTENDEDKEY,
    KEYEVENTF_KEYUP,
    VK_LEFT,
    VK_RIGHT,
)
from gesture_media_panel.adapters.windows.win_os_actions import (
    KEYEVENTF_UNICODE,
    MAX_DICTATE_CHARS,
    PROTECTED_PROCESSES,
    SW_MAXIMIZE,
    SW_MINIMIZE,
    SW_RESTORE,
    VK_D,
    VK_LWIN,
    NullOSActionExecutor,
    Win32OSActionExecutor,
    WindowInfo,
)
from gesture_media_panel.ports.os_control import OSActionExecutorPort, OSActionResult


class FakeWindowBackend:
    """In-memory WindowBackend test double."""

    def __init__(
        self,
        windows: list[WindowInfo] | None = None,
        *,
        foreground_hwnd: int = 0,
    ) -> None:
        self.windows: list[WindowInfo] = list(windows or [])
        self.foreground_hwnd = foreground_hwnd
        self.shown: list[tuple[int, int]] = []
        self.focused: list[int] = []
        self.closed: list[int] = []

    def list_visible_windows(self) -> list[WindowInfo]:
        return list(self.windows)

    def show_window(self, hwnd: int, cmd_show: int) -> bool:
        self.shown.append((hwnd, cmd_show))
        return True

    def set_foreground(self, hwnd: int) -> bool:
        self.focused.append(hwnd)
        self.foreground_hwnd = hwnd
        return True

    def get_foreground_window(self) -> int:
        return self.foreground_hwnd

    def post_close(self, hwnd: int) -> bool:
        self.closed.append(hwnd)
        return True


class FakePowerBackend:
    """In-memory PowerBackend test double."""

    def __init__(self) -> None:
        self.locked = 0
        self.suspended = 0

    def lock_workstation(self) -> bool:
        self.locked += 1
        return True

    def suspend_system(self) -> bool:
        self.suspended += 1
        return True


def test_executors_conform_to_protocol() -> None:
    null_exec = NullOSActionExecutor()
    win_exec = Win32OSActionExecutor()

    assert isinstance(null_exec, OSActionExecutorPort)
    assert isinstance(win_exec, OSActionExecutorPort)

    assert null_exec.supports("open_app") is False
    res = null_exec.execute_tool("open_app", {"app_name": "calc"})
    assert res == OSActionResult(ok=False, message="OS actions unavailable")
    null_exec.stop()

    for tool in (
        "open_app",
        "close_app",
        "web_search",
        "window_action",
        "focus_window",
        "set_brightness",
        "dictate_text",
        "set_timer",
        "system_power",
    ):
        assert win_exec.supports(tool) is True
    assert win_exec.supports("delete_all_files") is False
    assert win_exec.execute_tool("delete_all_files", {}).ok is False


# ---------------------------------------------------------------------------
# open_app
# ---------------------------------------------------------------------------


def test_open_app_curated_aliases_and_no_shell(tmp_path: Path) -> None:
    startfile_calls: list[str] = []
    popen_calls: list[tuple[list[str], dict[str, Any]]] = []

    executor = Win32OSActionExecutor(
        startfile_fn=startfile_calls.append,
        popen_fn=lambda cmd, **kw: popen_calls.append((list(cmd), kw)),
        start_menu_dirs=[tmp_path],
        which_fn=lambda _name: None,
    )

    res_calc = executor.execute_tool("open_app", {"app_name": "Calculadora"})
    assert res_calc.ok is True
    assert popen_calls[-1][0] == ["calc.exe"]
    assert popen_calls[-1][1].get("shell") is not True

    res_code = executor.execute_tool("open_app", {"app_name": "VS Code"})
    assert res_code.ok is True
    assert popen_calls[-1][0] == ["code"]

    res_settings = executor.execute_tool("open_app", {"app_name": "Configuración"})
    assert res_settings.ok is True
    assert startfile_calls[-1] == "ms-settings:"

    res_paint = executor.execute_tool("open_app", {"app_name": "paint"})
    assert res_paint.ok is True
    assert popen_calls[-1][0] == ["mspaint.exe"]


def test_open_app_start_menu_lnk_accent_insensitive_priority(tmp_path: Path) -> None:
    programs = tmp_path / "Programs"
    programs.mkdir()
    (programs / "Música.lnk").write_bytes(b"lnk")
    (programs / "Spotify.lnk").write_bytes(b"lnk")
    (programs / "Spotify Lite.lnk").write_bytes(b"lnk")
    (programs / "Obsidian Notes.lnk").write_bytes(b"lnk")

    started: list[str] = []
    executor = Win32OSActionExecutor(
        startfile_fn=started.append,
        popen_fn=lambda cmd, **kw: None,
        start_menu_dirs=[programs],
        which_fn=lambda _name: None,
    )

    # Exact match wins over prefix match ("Spotify.lnk" over "Spotify Lite.lnk")
    res_spotify = executor.execute_tool("open_app", {"app_name": "spotify"})
    assert res_spotify.ok is True
    assert Path(started[-1]).name == "Spotify.lnk"

    # Accent-insensitive exact match ("musica" -> "Música.lnk")
    res_music = executor.execute_tool("open_app", {"app_name": "musica"})
    assert res_music.ok is True
    assert Path(started[-1]).name == "Música.lnk"

    # Substring match ("notes" -> "Obsidian Notes.lnk")
    res_sub = executor.execute_tool("open_app", {"app_name": "notes"})
    assert res_sub.ok is True
    assert Path(started[-1]).name == "Obsidian Notes.lnk"

    # Missing app fails cleanly
    res_missing = executor.execute_tool("open_app", {"app_name": "nonexistent_super_app_xyz"})
    assert res_missing.ok is False


# ---------------------------------------------------------------------------
# web_search
# ---------------------------------------------------------------------------


def test_web_search_google_and_youtube_url_encoding() -> None:
    opened_urls: list[str] = []
    executor = Win32OSActionExecutor(webbrowser_open_fn=opened_urls.append)

    res_google = executor.execute_tool(
        "web_search",
        {"query": "café & python 3.12", "engine": "google"},
    )
    assert res_google.ok is True
    assert (
        opened_urls[-1]
        == "https://www.google.com/search?q=caf%C3%A9+%26+python+3.12"
    )

    res_yt = executor.execute_tool(
        "web_search",
        {"query": "lofi hip hop beats", "engine": "youtube"},
    )
    assert res_yt.ok is True
    assert (
        opened_urls[-1]
        == "https://www.youtube.com/results?search_query=lofi+hip+hop+beats"
    )

    assert executor.execute_tool("web_search", {"query": "   "}).ok is False


# ---------------------------------------------------------------------------
# window_action & focus_window
# ---------------------------------------------------------------------------


def test_window_actions_focus_minimize_maximize_and_chords() -> None:
    backend = FakeWindowBackend(
        windows=[
            WindowInfo(hwnd=101, title="Spotify Premium", pid=1000, process_name="Spotify.exe"),
            WindowInfo(hwnd=202, title="Untitled - Notepad", pid=2000, process_name="notepad.exe"),
        ],
        foreground_hwnd=202,
    )
    sent_batches: list[tuple[int, Any, int]] = []

    def fake_send_input(n: int, p: Any, cb: int) -> int:
        sent_batches.append((n, p, cb))
        return n

    executor = Win32OSActionExecutor(
        window_backend=backend,
        send_input_fn=fake_send_input,
    )

    res_focus = executor.execute_tool("focus_window", {"app_name": "spotify"})
    assert res_focus.ok is True
    assert backend.shown[-1] == (101, SW_RESTORE)
    assert backend.focused[-1] == 101

    res_min = executor.execute_tool("window_action", {"action": "minimize", "app_name": "notepad"})
    assert res_min.ok is True
    assert backend.shown[-1] == (202, SW_MINIMIZE)

    res_max = executor.execute_tool("window_action", {"action": "maximize"})
    assert res_max.ok is True
    assert backend.shown[-1] == (101, SW_MAXIMIZE)

    # minimize_all => Win+D
    res_all = executor.execute_tool("window_action", {"action": "minimize_all"})
    assert res_all.ok is True
    n, p, cb = sent_batches[-1]
    assert n == 4
    assert cb == ctypes.sizeof(INPUT) == 40
    assert [p[i].ki.wVk for i in range(4)] == [VK_LWIN, VK_D, VK_D, VK_LWIN]
    assert p[0].ki.dwFlags == 0
    assert p[3].ki.dwFlags == KEYEVENTF_KEYUP

    # snap_left => Win+Left (extended)
    res_left = executor.execute_tool("window_action", {"action": "snap_left"})
    assert res_left.ok is True
    n, p, cb = sent_batches[-1]
    assert n == 4
    assert cb == 40
    assert [p[i].ki.wVk for i in range(4)] == [VK_LWIN, VK_LEFT, VK_LEFT, VK_LWIN]
    assert p[1].ki.dwFlags == KEYEVENTF_EXTENDEDKEY
    assert p[2].ki.dwFlags == (KEYEVENTF_EXTENDEDKEY | KEYEVENTF_KEYUP)

    # snap_right => Win+Right (extended)
    res_right = executor.execute_tool("window_action", {"action": "snap_right"})
    assert res_right.ok is True
    _, p, _ = sent_batches[-1]
    assert [p[i].ki.wVk for i in range(4)] == [VK_LWIN, VK_RIGHT, VK_RIGHT, VK_LWIN]


# ---------------------------------------------------------------------------
# close_app & protected system process denylist
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("protected", sorted(PROTECTED_PROCESSES))
def test_close_app_refuses_protected_system_processes(protected: str) -> None:
    backend = FakeWindowBackend(
        windows=[
            WindowInfo(hwnd=999, title=f"Window for {protected}", pid=4, process_name=protected),
        ]
    )
    executor = Win32OSActionExecutor(window_backend=backend)

    res = executor.execute_tool("close_app", {"app_name": protected})
    assert res.ok is False
    assert "protected" in res.message.lower()
    assert backend.closed == []

    # Also test matching via window title when underlying process is protected
    res_by_title = executor.execute_tool("close_app", {"app_name": f"Window for {protected}"})
    assert res_by_title.ok is False
    assert backend.closed == []


def test_close_app_posts_polite_wm_close_to_normal_window() -> None:
    backend = FakeWindowBackend(
        windows=[
            WindowInfo(
                hwnd=303,
                title="Document.txt - Notepad",
                pid=3333,
                process_name="notepad.exe",
            ),
            WindowInfo(hwnd=404, title="Desktop", pid=100, process_name="explorer.exe"),
        ]
    )
    executor = Win32OSActionExecutor(window_backend=backend)

    res = executor.execute_tool("close_app", {"app_name": "notepad"})
    assert res.ok is True
    assert backend.closed == [303]


# ---------------------------------------------------------------------------
# set_brightness
# ---------------------------------------------------------------------------


def test_set_brightness_clamping_and_delta() -> None:
    recorded_cmds: list[tuple[list[str], float]] = []
    current_brightness = [60]

    def fake_wmi(cmd: list[str], timeout_s: float) -> subprocess.CompletedProcess[str]:
        recorded_cmds.append((list(cmd), timeout_s))
        script = cmd[-1]
        if "CurrentBrightness" in script:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=f"{current_brightness[0]}\n",
                stderr="",
            )
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    executor = Win32OSActionExecutor(wmi_runner_fn=fake_wmi)

    # Clamps > 100 down to 100
    res_hi = executor.execute_tool("set_brightness", {"level_percent": 150})
    assert res_hi.ok is True
    assert res_hi.data["level_percent"] == 100
    assert "Brightness=100" in recorded_cmds[-1][0][-1]
    assert recorded_cmds[-1][1] == 4.0

    # Clamps < 0 up to 0
    res_lo = executor.execute_tool("set_brightness", {"level_percent": -25})
    assert res_lo.ok is True
    assert res_lo.data["level_percent"] == 0
    assert "Brightness=0" in recorded_cmds[-1][0][-1]

    # Delta +25 from 60 => 85
    res_delta = executor.execute_tool("set_brightness", {"delta_percent": 25})
    assert res_delta.ok is True
    assert res_delta.data["level_percent"] == 85
    assert "Brightness=85" in recorded_cmds[-1][0][-1]

    # Delta -90 from 60 => clamped to 0
    res_delta_lo = executor.execute_tool("set_brightness", {"delta_percent": -90})
    assert res_delta_lo.ok is True
    assert res_delta_lo.data["level_percent"] == 0

    # Rejects injection attempt / non-numeric string
    res_inject = executor.execute_tool("set_brightness", {"level_percent": "50; calc.exe"})
    assert res_inject.ok is False


# ---------------------------------------------------------------------------
# dictate_text
# ---------------------------------------------------------------------------


def test_dictate_text_dispatches_40_byte_unicode_inputs_and_caps_500_chars() -> None:
    captured: list[tuple[int, Any, int]] = []

    def fake_send_input(n: int, p: Any, cb: int) -> int:
        captured.append((n, p, cb))
        return n

    executor = Win32OSActionExecutor(send_input_fn=fake_send_input)

    sample = "Hola ñá!"
    res = executor.execute_tool("dictate_text", {"text": sample})
    assert res.ok is True
    assert res.data["length"] == len(sample)
    assert res.data["truncated"] is False

    n, p, cb = captured[-1]
    assert cb == ctypes.sizeof(INPUT) == 40
    assert n == 2 * len(sample)
    for idx, ch in enumerate(sample):
        down = p[idx * 2]
        up = p[idx * 2 + 1]
        assert down.type == INPUT_KEYBOARD
        assert down.ki.wVk == 0
        assert down.ki.wScan == ord(ch)
        assert down.ki.dwFlags == KEYEVENTF_UNICODE
        assert up.type == INPUT_KEYBOARD
        assert up.ki.wVk == 0
        assert up.ki.wScan == ord(ch)
        assert up.ki.dwFlags == (KEYEVENTF_UNICODE | KEYEVENTF_KEYUP)

    # Cap at 500 characters
    long_text = "a" * (MAX_DICTATE_CHARS + 123)
    res_long = executor.execute_tool("dictate_text", {"text": long_text})
    assert res_long.ok is True
    assert res_long.data["length"] == MAX_DICTATE_CHARS
    assert res_long.data["truncated"] is True
    assert captured[-1][0] == 2 * MAX_DICTATE_CHARS


# ---------------------------------------------------------------------------
# set_timer
# ---------------------------------------------------------------------------


def test_set_timer_validation_firing_and_stop_cancellation() -> None:
    fired_labels: list[str] = []
    fired_event = threading.Event()
    chime_count = [0]

    def on_finished(label: str) -> None:
        fired_labels.append(label)
        fired_event.set()

    def fast_timer_factory(_seconds: float, cb: Any) -> threading.Timer:
        t = threading.Timer(0.02, cb)
        t.daemon = True
        return t

    executor = Win32OSActionExecutor(
        on_timer_finished=on_finished,
        chime_fn=lambda: chime_count.__setitem__(0, chime_count[0] + 1),
        timer_factory=fast_timer_factory,
    )

    # Bounds validation
    assert executor.execute_tool("set_timer", {"seconds": 0}).ok is False
    assert executor.execute_tool("set_timer", {"seconds": -10}).ok is False
    assert executor.execute_tool("set_timer", {"seconds": 86_401}).ok is False
    assert executor.execute_tool("set_timer", {"seconds": True}).ok is False

    # Valid timer fires chime + callback
    res = executor.execute_tool("set_timer", {"seconds": 5, "label": "Pasta"})
    assert res.ok is True
    assert fired_event.wait(timeout=1.0) is True
    assert fired_labels == ["Pasta"]
    assert chime_count[0] == 1

    # Cancellation via stop() prevents firing
    cancelled_fired = threading.Event()
    slow_executor = Win32OSActionExecutor(
        on_timer_finished=lambda _label: cancelled_fired.set(),
        chime_fn=lambda: None,
    )
    res_cancel = slow_executor.execute_tool("set_timer", {"seconds": 60, "label": "Never"})
    assert res_cancel.ok is True
    slow_executor.stop()
    assert not slow_executor._active_timers
    assert cancelled_fired.wait(timeout=0.05) is False


# ---------------------------------------------------------------------------
# system_power
# ---------------------------------------------------------------------------


def test_system_power_allowlist_validation() -> None:
    power = FakePowerBackend()
    popen_calls: list[list[str]] = []

    executor = Win32OSActionExecutor(
        power_backend=power,
        popen_fn=lambda cmd, **_kw: popen_calls.append(list(cmd)),
    )

    assert executor.execute_tool("system_power", {"action": "lock"}).ok is True
    assert power.locked == 1

    assert executor.execute_tool("system_power", {"action": "sleep"}).ok is True
    assert power.suspended == 1

    assert executor.execute_tool("system_power", {"action": "shutdown"}).ok is True
    assert popen_calls[-1] == ["shutdown", "/s", "/t", "5"]

    assert executor.execute_tool("system_power", {"action": "restart"}).ok is True
    assert popen_calls[-1] == ["shutdown", "/r", "/t", "5"]

    # Non-allowlisted actions are strictly rejected
    for bad in ("", "hibernate", "logoff", "shutdown /f /t 0", "reboot"):
        res = executor.execute_tool("system_power", {"action": bad})
        assert res.ok is False

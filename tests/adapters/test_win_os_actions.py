"""Unit and contract tests for Win32OSActionExecutor and NullOSActionExecutor."""

from __future__ import annotations

import ctypes
import os
import struct
import subprocess
import threading
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image

from gesture_media_panel.adapters.windows.win32_sendinput import (
    INPUT,
    INPUT_KEYBOARD,
    INPUT_MOUSE,
    KEYEVENTF_EXTENDEDKEY,
    KEYEVENTF_KEYUP,
    VK_LEFT,
    VK_RIGHT,
)
from gesture_media_panel.adapters.windows.win_os_actions import (
    KEYEVENTF_UNICODE,
    MAX_CLIPBOARD_CHARS,
    MAX_DICTATE_CHARS,
    MOUSEEVENTF_WHEEL,
    PROTECTED_PROCESSES,
    SUPPORTED_OS_TOOLS,
    SW_MAXIMIZE,
    SW_MINIMIZE,
    SW_RESTORE,
    VK_CONTROL,
    VK_D,
    VK_END,
    VK_ESCAPE,
    VK_HOME,
    VK_LWIN,
    VK_MENU,
    VK_RETURN,
    VK_SHIFT,
    VK_TAB,
    WHEEL_DELTA,
    NullOSActionExecutor,
    Win32OSActionExecutor,
    WindowInfo,
    _AppEntry,
    _default_load_start_apps,
    _is_app_entry_target_valid,
    _parse_lnk_target_fast,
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

    expected_tools = (
        "open_app",
        "close_app",
        "web_search",
        "play_media",
        "window_action",
        "focus_window",
        "set_brightness",
        "dictate_text",
        "set_timer",
        "system_power",
        "press_hotkey",
        "open_url",
        "open_folder",
        "take_screenshot",
        "system_info",
        "clipboard_read",
        "scroll_page",
        "run_macro",
    )
    assert frozenset(expected_tools) == SUPPORTED_OS_TOOLS
    for tool in expected_tools:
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

    # Missing app fails cleanly in Spanish without .exe
    res_missing = executor.execute_tool("open_app", {"app_name": "nonexistent_super_app_xyz.exe"})
    assert res_missing.ok is False
    assert res_missing.message == "No encontré la aplicación nonexistent_super_app_xyz."
    assert ".exe" not in res_missing.message.lower()


def test_open_app_start_apps_uwp_spotify_and_fuzzy_spotifi(tmp_path: Path) -> None:
    popen_calls: list[list[str]] = []
    start_apps = [
        ("Spotify", "SpotifyAB.SpotifyMusic_zpdnekdrzrea0!Spotify"),
        ("Stremio", "SmartCodeLtd.Stremio!App"),
    ]
    executor = Win32OSActionExecutor(
        popen_fn=lambda cmd, **_kw: popen_calls.append(list(cmd)),
        start_menu_dirs=[tmp_path],
        start_apps_loader_fn=lambda: start_apps,
        which_fn=lambda _name: None,
    )

    res_spotify = executor.execute_tool("open_app", {"app_name": "Spotify"})
    assert res_spotify.ok is True
    assert res_spotify.message == "Abriendo Spotify."
    assert ".exe" not in res_spotify.message.lower()
    assert popen_calls[-1] == [
        "explorer.exe",
        r"shell:AppsFolder\SpotifyAB.SpotifyMusic_zpdnekdrzrea0!Spotify",
    ]
    assert res_spotify.data["source"] == "start_app"

    res_spotifi = executor.execute_tool("open_app", {"app_name": "Spotifi"})
    assert res_spotifi.ok is True
    assert res_spotifi.message == "Abriendo Spotify."
    assert ".exe" not in res_spotifi.message.lower()
    assert popen_calls[-1] == [
        "explorer.exe",
        r"shell:AppsFolder\SpotifyAB.SpotifyMusic_zpdnekdrzrea0!Spotify",
    ]

    res_estremio = executor.execute_tool("open_app", {"app_name": "Estremio"})
    assert res_estremio.ok is True
    assert res_estremio.message == "Abriendo Stremio."
    assert popen_calls[-1] == ["explorer.exe", r"shell:AppsFolder\SmartCodeLtd.Stremio!App"]


def test_open_app_league_of_legends_exact_acronym_nickname_and_fuzzy(tmp_path: Path) -> None:
    popen_calls: list[list[str]] = []
    start_apps = [
        ("League of Legends", r"RiotGames\LeagueOfLegends"),
        ("Grand Theft Auto", r"Rockstar\GTA"),
    ]
    executor = Win32OSActionExecutor(
        popen_fn=lambda cmd, **_kw: popen_calls.append(list(cmd)),
        start_menu_dirs=[tmp_path],
        start_apps_loader_fn=lambda: start_apps,
        which_fn=lambda _name: None,
    )

    for query in ("League of Legends", "lol", "el lol", "Leage of Legends"):
        res = executor.execute_tool("open_app", {"app_name": query})
        assert res.ok is True, f"Expected match for {query!r}"
        assert res.message == "Abriendo League of Legends."
        assert popen_calls[-1] == ["explorer.exe", r"shell:AppsFolder\RiotGames\LeagueOfLegends"]

    # Generic Tier-2 acronym matching (not in SPOKEN_APP_NICKNAMES)
    res_gta = executor.execute_tool("open_app", {"app_name": "gta"})
    assert res_gta.ok is True
    assert res_gta.message == "Abriendo Grand Theft Auto."
    assert popen_calls[-1] == ["explorer.exe", r"shell:AppsFolder\Rockstar\GTA"]


def test_open_app_steam_ignores_http_support_center_and_uninstallers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pf86 = tmp_path / "PF86"
    steam_exe = pf86 / "Steam" / "steam.exe"
    steam_exe.parent.mkdir(parents=True)
    steam_exe.write_bytes(b"MZ")
    monkeypatch.setenv("ProgramFiles(x86)", str(pf86))

    popen_calls: list[list[str]] = []
    start_apps = [
        ("Steam Support Center", "http://support.steampowered.com/"),
        ("Uninstall Steam", r"C:\Steam\uninstall.exe"),
        ("Steam Help", r"Steam\Help"),
        ("Steam", r"{7C5A40EF-A0FB-4BFC-874A-C0F2E0B9FA8E}\Steam\steam.exe"),
    ]
    executor = Win32OSActionExecutor(
        popen_fn=lambda cmd, **_kw: popen_calls.append(list(cmd)),
        start_menu_dirs=[tmp_path],
        start_apps_loader_fn=lambda: start_apps,
        which_fn=lambda _name: None,
    )

    res = executor.execute_tool("open_app", {"app_name": "Steam"})
    assert res.ok is True
    assert res.message == "Abriendo Steam."
    assert popen_calls[-1] == [
        "explorer.exe",
        r"shell:AppsFolder\{7C5A40EF-A0FB-4BFC-874A-C0F2E0B9FA8E}\Steam\steam.exe",
    ]

    # Ignored entries must never be matched even if queried directly
    res_support = executor.execute_tool("open_app", {"app_name": "Steam Support Center"})
    assert res_support.ok is False
    assert res_support.message == "No encontré la aplicación Steam Support Center."


def test_open_app_desktop_lnk_prefix_fl_studio_and_token_opera_gx(tmp_path: Path) -> None:
    desktop = tmp_path / "Desktop"
    desktop.mkdir()
    fl_lnk = desktop / "FL Studio 2024.lnk"
    fl_lnk.write_bytes(b"lnk")
    (desktop / "Uninstall FL Studio.lnk").write_bytes(b"lnk")

    started: list[str] = []
    popen_calls: list[list[str]] = []
    executor = Win32OSActionExecutor(
        startfile_fn=started.append,
        popen_fn=lambda cmd, **_kw: popen_calls.append(list(cmd)),
        start_menu_dirs=[],
        desktop_dirs=[desktop],
        start_apps_loader_fn=lambda: [
            ("Navegador Opera GX", "OperaSoftware.OperaGX!App"),
        ],
        which_fn=lambda _name: None,
    )

    res_fl = executor.execute_tool("open_app", {"app_name": "FL Studio"})
    assert res_fl.ok is True
    assert res_fl.message == "Abriendo FL Studio 2024."
    assert Path(started[-1]) == fl_lnk

    res_opera = executor.execute_tool("open_app", {"app_name": "Opera GX"})
    assert res_opera.ok is True
    assert res_opera.message == "Abriendo Navegador Opera GX."
    assert popen_calls[-1] == ["explorer.exe", r"shell:AppsFolder\OperaSoftware.OperaGX!App"]


def test_default_load_start_apps_parses_list_and_single_dict_and_filters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("gesture_media_panel.adapters.windows.win_os_actions.sys.platform", "win32")

    payload_list = (
        '[{"Name":"Spotify","AppID":"SpotifyAB.SpotifyMusic_zpdnekdrzrea0!Spotify"},'
        '{"Name":"Steam Support Center","AppID":"http://support.steampowered.com/"},'
        '{"Name":"Desinstalar Discord","AppID":"Discord.Uninstall"},'
        '{"Name":"Discord","AppID":"com.squirrel.Discord.Discord"}]'
    )
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, stdout=payload_list, stderr=""),
    )
    loaded = _default_load_start_apps()
    assert loaded == [
        ("Spotify", "SpotifyAB.SpotifyMusic_zpdnekdrzrea0!Spotify"),
        ("Discord", "com.squirrel.Discord.Discord"),
    ]

    # Single JSON object (PowerShell emits a dict instead of a 1-element list)
    payload_single = '{"Name":"Steam","AppID":"Valve.Steam"}'
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, stdout=payload_single, stderr=""),
    )
    assert _default_load_start_apps() == [("Steam", "Valve.Steam")]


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
    executor = Win32OSActionExecutor(window_backend=backend, process_iter_fn=list)

    res = executor.execute_tool("close_app", {"app_name": "notepad"})
    assert res.ok is True
    assert res.message == "Cerrando notepad."
    assert backend.closed == [303]


def test_close_app_tray_fallback_terminates_matching_process_and_protects_system_and_self() -> None:
    class FakeProcess:
        def __init__(self, pid: int, name: str) -> None:
            self.info = {"pid": pid, "name": name}
            self.terminated = False

        def terminate(self) -> None:
            self.terminated = True

    my_pid = os.getpid()
    spotify_main = FakeProcess(5001, "Spotify.exe")
    spotify_helper = FakeProcess(5002, "spotify.exe")
    own_proc = FakeProcess(my_pid, "Spotify.exe")
    explorer_proc = FakeProcess(100, "explorer.exe")
    chrome_proc = FakeProcess(6001, "chrome.exe")

    empty_backend = FakeWindowBackend(windows=[])
    executor = Win32OSActionExecutor(
        window_backend=empty_backend,
        process_iter_fn=lambda: [
            spotify_main,
            spotify_helper,
            own_proc,
            explorer_proc,
            chrome_proc,
        ],
    )

    # 0 visible windows matched -> falls back to psutil process termination for Spotify.exe
    res = executor.execute_tool("close_app", {"app_name": "Spotify.exe"})
    assert res.ok is True
    assert res.message == "Cerrando Spotify."
    assert spotify_main.terminated is True
    assert spotify_helper.terminated is True
    assert own_proc.terminated is False
    assert explorer_proc.terminated is False
    assert chrome_proc.terminated is False
    assert res.data["terminated_pids"] == [5001, 5002]

    # Protected process is still strictly blocked even with process fallback available
    res_protected = executor.execute_tool("close_app", {"app_name": "explorer.exe"})
    assert res_protected.ok is False
    assert explorer_proc.terminated is False

    # Missing process returns clean Spanish failure message
    res_missing = executor.execute_tool("close_app", {"app_name": "Discord.exe"})
    assert res_missing.ok is False
    assert res_missing.message == "No encontré Discord abierto."


def test_close_app_all_windows_closes_user_windows_and_protects_system_and_numbana() -> None:
    my_pid = os.getpid()
    backend = FakeWindowBackend(
        windows=[
            WindowInfo(hwnd=101, title="Notes - Notepad", pid=2001, process_name="notepad.exe"),
            WindowInfo(hwnd=102, title="YouTube - Opera", pid=2002, process_name="opera.exe"),
            WindowInfo(hwnd=201, title="Desktop", pid=100, process_name="explorer.exe"),
            WindowInfo(
                hwnd=202,
                title="Start",
                pid=101,
                process_name="StartMenuExperienceHost.exe",
            ),
            WindowInfo(hwnd=203, title="Search", pid=102, process_name="SearchHost.exe"),
            WindowInfo(hwnd=204, title="Shell", pid=103, process_name="ShellExperienceHost.exe"),
            WindowInfo(
                hwnd=205,
                title="UWP Host",
                pid=104,
                process_name="ApplicationFrameHost.exe",
            ),
            WindowInfo(hwnd=206, title="Touch Keyboard", pid=105, process_name="TextInputHost.exe"),
            WindowInfo(hwnd=301, title="Own Process Window", pid=my_pid, process_name="python.exe"),
            WindowInfo(
                hwnd=302,
                title="Numbana — Floating Orb",
                pid=4001,
                process_name="pythonw.exe",
            ),
            WindowInfo(
                hwnd=303,
                title="Gesture Media Panel — Studio Control Center",
                pid=4002,
                process_name="chrome.exe",
            ),
        ]
    )
    executor = Win32OSActionExecutor(window_backend=backend)

    res = executor.close_app("todas las ventanas del computador")
    assert res.ok is True
    assert res.message == "Cerrando 2 ventanas abiertas."
    assert backend.closed == [101, 102]

    # When only protected / self windows remain, report cleanly with ok=True
    empty_backend = FakeWindowBackend(
        windows=[
            WindowInfo(hwnd=201, title="Desktop", pid=100, process_name="explorer.exe"),
            WindowInfo(hwnd=302, title="Numbana Orb", pid=4001, process_name="python.exe"),
        ]
    )
    empty_executor = Win32OSActionExecutor(window_backend=empty_backend)
    res_empty = empty_executor.execute_tool("close_app", {"app_name": "todas las ventanas"})
    assert res_empty.ok is True
    assert res_empty.message == "No hay ventanas de usuario abiertas para cerrar."
    assert empty_backend.closed == []


@pytest.mark.parametrize(
    "bulk_target",
    [
        "todas las ventanas del PC",
        "todos los programas del PC",
        "todas las aplicaciones del equipo",
        "todos",
        "all windows",
    ],
)
def test_close_app_bulk_target_regex_variants_close_user_windows(bulk_target: str) -> None:
    backend = FakeWindowBackend(
        windows=[
            WindowInfo(hwnd=101, title="Notes - Notepad", pid=2001, process_name="notepad.exe"),
            WindowInfo(hwnd=102, title="Spotify", pid=2002, process_name="spotify.exe"),
            WindowInfo(hwnd=201, title="Desktop", pid=100, process_name="explorer.exe"),
            WindowInfo(hwnd=302, title="Numbana Orb", pid=4001, process_name="pythonw.exe"),
        ]
    )
    executor = Win32OSActionExecutor(window_backend=backend, process_iter_fn=list)

    res = executor.execute_tool("close_app", {"app_name": bulk_target})
    assert res.ok is True
    assert res.message == "Cerrando 2 ventanas abiertas."
    assert backend.closed == [101, 102]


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


# ---------------------------------------------------------------------------
# Phase 2: press_hotkey
# ---------------------------------------------------------------------------


def test_press_hotkey_chords_single_keys_and_reverse_modifier_release() -> None:
    sent_batches: list[tuple[int, Any, int]] = []

    def fake_send_input(n: int, p: Any, cb: int) -> int:
        sent_batches.append((n, p, cb))
        return n

    executor = Win32OSActionExecutor(send_input_fn=fake_send_input)

    # 2-key chord: ctrl+c
    res_copy = executor.execute_tool("press_hotkey", {"keys": "ctrl+c"})
    assert res_copy.ok is True
    n, p, cb = sent_batches[-1]
    assert n == 4
    assert cb == ctypes.sizeof(INPUT) == 40
    assert [p[i].ki.wVk for i in range(4)] == [VK_CONTROL, ord("C"), ord("C"), VK_CONTROL]
    assert [p[i].ki.dwFlags for i in range(4)] == [0, 0, KEYEVENTF_KEYUP, KEYEVENTF_KEYUP]

    # 3-key chord: win+shift+s (modifiers released in reverse order: shift then win)
    res_snip = executor.execute_tool("press_hotkey", {"keys": "win+shift+s"})
    assert res_snip.ok is True
    n, p, cb = sent_batches[-1]
    assert n == 6
    assert cb == 40
    assert [p[i].ki.wVk for i in range(6)] == [
        VK_LWIN,
        VK_SHIFT,
        ord("S"),
        ord("S"),
        VK_SHIFT,
        VK_LWIN,
    ]
    assert [p[i].ki.dwFlags for i in range(6)] == [
        0,
        0,
        0,
        KEYEVENTF_KEYUP,
        KEYEVENTF_KEYUP,
        KEYEVENTF_KEYUP,
    ]

    # Extended key chord: ctrl+home
    res_home = executor.execute_tool("press_hotkey", {"keys": "ctrl+home"})
    assert res_home.ok is True
    n, p, _ = sent_batches[-1]
    assert [p[i].ki.wVk for i in range(n)] == [VK_CONTROL, VK_HOME, VK_HOME, VK_CONTROL]
    assert p[1].ki.dwFlags == KEYEVENTF_EXTENDEDKEY
    assert p[2].ki.dwFlags == (KEYEVENTF_EXTENDEDKEY | KEYEVENTF_KEYUP)

    # Single keys: f11, enter, escape, alt+tab, alt+f4
    for combo, expected_vks in (
        ("f11", [0x7A, 0x7A]),
        ("enter", [VK_RETURN, VK_RETURN]),
        ("escape", [VK_ESCAPE, VK_ESCAPE]),
        ("alt+tab", [VK_MENU, VK_TAB, VK_TAB, VK_MENU]),
        ("alt+f4", [VK_MENU, 0x73, 0x73, VK_MENU]),
    ):
        res = executor.execute_tool("press_hotkey", {"keys": combo})
        assert res.ok is True
        n, p, cb = sent_batches[-1]
        assert cb == 40
        assert [p[i].ki.wVk for i in range(n)] == expected_vks


@pytest.mark.parametrize(
    "blocked_combo",
    [
        "ctrl+alt+del",
        "ctrl+alt+delete",
        "CTRL + ALT + DEL",
        "alt+ctrl+delete",
        "control+menu+del",
    ],
)
def test_press_hotkey_defensively_refuses_ctrl_alt_del(blocked_combo: str) -> None:
    sent_batches: list[Any] = []
    executor = Win32OSActionExecutor(send_input_fn=lambda n, p, cb: sent_batches.append(n) or n)

    res = executor.execute_tool("press_hotkey", {"keys": blocked_combo})
    assert res.ok is False
    assert res.data.get("blocked") is True
    assert sent_batches == []


def test_press_hotkey_rejects_invalid_combos() -> None:
    executor = Win32OSActionExecutor(send_input_fn=lambda n, _p, _cb: n)
    for bad in ("", "   ", "ctrl+", "ctrl+shift", "ctrl+a+b", "ctrl+unknownkey"):
        assert executor.execute_tool("press_hotkey", {"keys": bad}).ok is False


# ---------------------------------------------------------------------------
# Phase 2: open_url
# ---------------------------------------------------------------------------


def test_open_url_valid_http_https_and_rejects_unsafe_schemes() -> None:
    opened: list[str] = []
    executor = Win32OSActionExecutor(webbrowser_open_fn=opened.append)

    res_https = executor.execute_tool("open_url", {"url": "https://github.com/openai"})
    assert res_https.ok is True
    assert opened[-1] == "https://github.com/openai"

    res_http = executor.execute_tool("open_url", {"url": "http://example.com/docs?q=1"})
    assert res_http.ok is True
    assert opened[-1] == "http://example.com/docs?q=1"

    count_before = len(opened)
    for bad in (
        "",
        "   ",
        "file:///C:/Windows/System32/cmd.exe",
        "javascript:alert(1)",
        "ftp://example.com/file.zip",
        "ms-settings:",
        r"C:\Windows\System32\cmd.exe",
        "https://",
        "https://example.com/foo bar",
        "https://example.com/\nwhoami",
    ):
        res = executor.execute_tool("open_url", {"url": bad})
        assert res.ok is False
    assert len(opened) == count_before


def test_open_url_browser_targeted_launch_missing_fallback_and_scheme_guard() -> None:
    popen_calls: list[tuple[list[str], dict[str, Any]]] = []
    default_opened: list[str] = []

    def fake_browser_resolver(browser: str) -> str | None:
        if browser in {"opera", "opera gx"}:
            return r"C:\Users\Test\AppData\Local\Programs\Opera GX\opera.exe"
        return None

    executor = Win32OSActionExecutor(
        popen_fn=lambda cmd, **kw: popen_calls.append((list(cmd), kw)),
        webbrowser_open_fn=default_opened.append,
        browser_resolver_fn=fake_browser_resolver,
    )

    # 1. Installed browser launches [exe, url] directly with shell=False
    res_opera = executor.execute_tool(
        "open_url",
        {"url": "https://web.telegram.org", "browser": "opera"},
    )
    assert res_opera.ok is True
    assert res_opera.message == "Abriendo en Opera."
    assert popen_calls == [
        (
            [r"C:\Users\Test\AppData\Local\Programs\Opera GX\opera.exe", "https://web.telegram.org"],
            {},
        )
    ]
    assert popen_calls[-1][1].get("shell") is not True
    assert default_opened == []

    # 2. Missing browser falls back gracefully to default OS browser
    res_firefox = executor.execute_tool(
        "open_url",
        {"url": "https://web.telegram.org", "browser": "firefox"},
    )
    assert res_firefox.ok is True
    assert res_firefox.data["browser_fallback"] is True
    assert "No encontré Firefox instalado" in res_firefox.message
    assert default_opened == ["https://web.telegram.org"]

    # 3. Generic browser alias ("cualquier navegador") uses default OS browser cleanly
    res_any = executor.open_url("https://github.com", browser="cualquier navegador")
    assert res_any.ok is True
    assert default_opened[-1] == "https://github.com"

    # 4. Non-http(s) URL is still rejected even when browser="opera"
    popen_count = len(popen_calls)
    default_count = len(default_opened)
    for bad in ("file:///C:/Windows/win.ini", "javascript:alert(1)", "ftp://example.com/a"):
        res_bad = executor.open_url(bad, browser="opera")
        assert res_bad.ok is False
    assert len(popen_calls) == popen_count
    assert len(default_opened) == default_count


def test_open_app_web_fallback_desktop_priority_and_defensive_browser_split(
    tmp_path: Path,
) -> None:
    popen_calls: list[list[str]] = []
    default_opened: list[str] = []

    executor = Win32OSActionExecutor(
        popen_fn=lambda cmd, **_kw: popen_calls.append(list(cmd)),
        webbrowser_open_fn=default_opened.append,
        start_menu_dirs=[tmp_path],
        which_fn=lambda _name: None,
        browser_resolver_fn=lambda b: r"C:\Apps\opera.exe" if b == "opera" else None,
    )

    # 1. Desktop Telegram not installed -> smart fallback to Telegram Web
    res_tg = executor.execute_tool("open_app", {"app_name": "Telegram"})
    assert res_tg.ok is True
    assert res_tg.data["source"] == "web_fallback"
    assert res_tg.data["url"] == "https://web.telegram.org"
    assert default_opened == ["https://web.telegram.org"]
    assert "No encontré la app de escritorio de Telegram" in res_tg.message

    # 2. Defensive split if open_app ever receives "telegram en opera"
    res_split = executor.execute_tool("open_app", {"app_name": "telegram en opera"})
    assert res_split.ok is True
    assert popen_calls[-1] == [r"C:\Apps\opera.exe", "https://web.telegram.org"]

    # 3. If Telegram Desktop IS installed, desktop app still takes priority over web fallback
    programs = tmp_path / "Programs"
    programs.mkdir()
    tg_lnk = programs / "Telegram Desktop.lnk"
    tg_lnk.write_bytes(b"lnk")
    started: list[str] = []
    desktop_opened: list[str] = []
    desktop_exec = Win32OSActionExecutor(
        startfile_fn=started.append,
        webbrowser_open_fn=desktop_opened.append,
        start_menu_dirs=[programs],
        which_fn=lambda _name: None,
    )
    res_desktop = desktop_exec.open_app("Telegram")
    assert res_desktop.ok is True
    assert Path(started[-1]) == tg_lnk
    assert desktop_opened == []


# ---------------------------------------------------------------------------
# Phase 2: open_folder
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("query", "expected_subdir"),
    [
        ("downloads", "Downloads"),
        ("descargas", "Downloads"),
        ("documents", "Documents"),
        ("documentos", "Documents"),
        ("desktop", "Desktop"),
        ("escritorio", "Desktop"),
        ("pictures", "Pictures"),
        ("imagenes", "Pictures"),
        ("Imágenes", "Pictures"),
        ("music", "Music"),
        ("musica", "Music"),
        ("Música", "Music"),
        ("videos", "Videos"),
    ],
)
def test_open_folder_known_user_directories(
    tmp_path: Path,
    query: str,
    expected_subdir: str,
) -> None:
    started: list[str] = []
    executor = Win32OSActionExecutor(startfile_fn=started.append, home_dir=tmp_path)

    res = executor.execute_tool("open_folder", {"folder": query})
    assert res.ok is True
    expected_dir = tmp_path / expected_subdir
    assert expected_dir.is_dir()
    assert started == [str(expected_dir)]
    assert res.data["path"] == str(expected_dir)


def test_open_folder_rejects_unknown_and_traversal_paths(tmp_path: Path) -> None:
    started: list[str] = []
    executor = Win32OSActionExecutor(startfile_fn=started.append, home_dir=tmp_path)

    for bad in (
        "",
        "system32",
        "../Windows",
        r"C:\Windows\System32",
        "downloads/../../etc",
        "/etc/passwd",
    ):
        res = executor.execute_tool("open_folder", {"folder": bad})
        assert res.ok is False
    assert started == []


# ---------------------------------------------------------------------------
# Phase 2: take_screenshot
# ---------------------------------------------------------------------------


def test_take_screenshot_creates_png_in_pictures_screenshots(tmp_path: Path) -> None:
    fixed_time = datetime(2026, 4, 5, 14, 30, 22, 123456)
    executor = Win32OSActionExecutor(
        home_dir=tmp_path,
        screenshot_fn=lambda: Image.new("RGB", (8, 8), color=(12, 34, 56)),
        now_fn=lambda: fixed_time,
    )

    res = executor.execute_tool("take_screenshot", {"mode": "full"})
    assert res.ok is True
    expected_name = "numbana_20260405_143022.png"
    expected_path = tmp_path / "Pictures" / "Screenshots" / expected_name
    assert res.message == f"Captura guardada en {expected_name}"
    assert res.data["path"] == str(expected_path)
    assert expected_path.is_file()
    assert expected_path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")

    assert executor.execute_tool("take_screenshot", {"mode": "invalid_mode"}).ok is False


# ---------------------------------------------------------------------------
# Phase 2: system_info
# ---------------------------------------------------------------------------


def test_system_info_all_five_kinds() -> None:
    # Wednesday 2026-12-16 14:35
    fixed_dt = datetime(2026, 12, 16, 14, 35, 0)
    backend = FakeWindowBackend(
        windows=[
            WindowInfo(hwnd=1, title="Opera", pid=10, process_name="opera.exe"),
            WindowInfo(hwnd=2, title="Spotify", pid=20, process_name="spotify.exe"),
            WindowInfo(hwnd=3, title="VS Code", pid=30, process_name="code.exe"),
            WindowInfo(hwnd=4, title="Discord", pid=40, process_name="discord.exe"),
            WindowInfo(hwnd=5, title="Terminal", pid=50, process_name="wt.exe"),
            WindowInfo(hwnd=6, title="Extra Sixth Window", pid=60, process_name="notepad.exe"),
        ]
    )
    executor = Win32OSActionExecutor(
        now_fn=lambda: fixed_dt,
        battery_fn=lambda: SimpleNamespace(percent=82.4, power_plugged=True),
        resources_fn=lambda: (23.4, 64.6),
        window_backend=backend,
    )

    res_time = executor.execute_tool("system_info", {"kind": "time"})
    assert res_time.ok is True
    assert res_time.message == "Son las 14:35."

    res_date = executor.execute_tool("system_info", {"kind": "date"})
    assert res_date.ok is True
    assert res_date.message == "Hoy es miércoles 16 de diciembre de 2026."

    res_batt = executor.execute_tool("system_info", {"kind": "battery"})
    assert res_batt.ok is True
    assert res_batt.message == "Batería al 82%, conectada a corriente."

    res_res = executor.execute_tool("system_info", {"kind": "resources"})
    assert res_res.ok is True
    assert res_res.message == "CPU al 23% y memoria RAM al 65%."

    res_win = executor.execute_tool("system_info", {"kind": "windows"})
    assert res_win.ok is True
    assert res_win.message == "Tienes abiertas: Opera, Spotify, VS Code, Discord, Terminal."
    assert len(res_win.data["windows"]) == 5

    # Battery unplugged & desktop (None)
    unplugged_exec = Win32OSActionExecutor(
        battery_fn=lambda: SimpleNamespace(percent=45, power_plugged=False)
    )
    assert (
        unplugged_exec.execute_tool("system_info", {"kind": "battery"}).message
        == "Batería al 45%, usando batería."
    )

    desktop_exec = Win32OSActionExecutor(battery_fn=lambda: None)
    assert (
        desktop_exec.execute_tool("system_info", {"kind": "battery"}).message
        == "Sin batería detectada (PC de escritorio)."
    )

    # Unsupported kind rejected
    assert executor.execute_tool("system_info", {"kind": "secrets"}).ok is False


# ---------------------------------------------------------------------------
# Phase 2: clipboard_read
# ---------------------------------------------------------------------------


def test_clipboard_read_text_truncation_and_empty() -> None:
    exec_text = Win32OSActionExecutor(clipboard_read_fn=lambda: "   Hola mundo desde Numbana   ")
    res_ok = exec_text.execute_tool("clipboard_read", {})
    assert res_ok.ok is True
    assert res_ok.message == "Hola mundo desde Numbana"
    assert res_ok.data["empty"] is False
    assert res_ok.data["truncated"] is False

    long_clip = "x" * (MAX_CLIPBOARD_CHARS + 50)
    exec_long = Win32OSActionExecutor(clipboard_read_fn=lambda: long_clip)
    res_long = exec_long.execute_tool("clipboard_read", {})
    assert res_long.ok is True
    assert len(res_long.message) == MAX_CLIPBOARD_CHARS
    assert res_long.data["truncated"] is True

    exec_empty = Win32OSActionExecutor(clipboard_read_fn=lambda: "   \n\t  ")
    res_empty = exec_empty.execute_tool("clipboard_read", {})
    assert res_empty.ok is True
    assert res_empty.message == "El portapapeles está vacío."
    assert res_empty.data["empty"] is True


# ---------------------------------------------------------------------------
# Phase 2: scroll_page
# ---------------------------------------------------------------------------


def test_scroll_page_mouse_wheel_clamping_and_top_bottom() -> None:
    sent_batches: list[tuple[int, Any, int]] = []

    def fake_send_input(n: int, p: Any, cb: int) -> int:
        sent_batches.append((n, p, cb))
        return n

    executor = Win32OSActionExecutor(send_input_fn=fake_send_input)

    # Default scroll down (amount=3 => -360)
    res_down = executor.execute_tool("scroll_page", {"direction": "down"})
    assert res_down.ok is True
    n, p, cb = sent_batches[-1]
    assert n == 1
    assert cb == ctypes.sizeof(INPUT) == 40
    assert p[0].type == INPUT_MOUSE
    assert p[0].mi.dwFlags == MOUSEEVENTF_WHEEL
    assert ctypes.c_int32(p[0].mi.mouseData).value == -3 * WHEEL_DELTA

    # Scroll up with amount=5 => +600
    res_up = executor.execute_tool("scroll_page", {"direction": "up", "amount": 5})
    assert res_up.ok is True
    _, p, _ = sent_batches[-1]
    assert p[0].type == INPUT_MOUSE
    assert ctypes.c_int32(p[0].mi.mouseData).value == 5 * WHEEL_DELTA

    # Clamped upper bound (amount=50 -> 15) and lower bound (amount=-4 -> 1)
    res_hi = executor.execute_tool("scroll_page", {"direction": "up", "amount": 50})
    assert res_hi.ok is True
    assert res_hi.data["amount"] == 15
    assert ctypes.c_int32(sent_batches[-1][1][0].mi.mouseData).value == 15 * WHEEL_DELTA

    res_lo = executor.execute_tool("scroll_page", {"direction": "down", "amount": 0})
    assert res_lo.ok is True
    assert res_lo.data["amount"] == 1
    assert ctypes.c_int32(sent_batches[-1][1][0].mi.mouseData).value == -WHEEL_DELTA

    # top => ctrl+home
    res_top = executor.execute_tool("scroll_page", {"direction": "top"})
    assert res_top.ok is True
    assert res_top.message == "Yendo al inicio de la página."
    n, p, cb = sent_batches[-1]
    assert n == 4
    assert cb == 40
    assert [p[i].ki.wVk for i in range(4)] == [VK_CONTROL, VK_HOME, VK_HOME, VK_CONTROL]

    # bottom => ctrl+end
    res_bottom = executor.execute_tool("scroll_page", {"direction": "bottom"})
    assert res_bottom.ok is True
    assert res_bottom.message == "Yendo al final de la página."
    n, p, cb = sent_batches[-1]
    assert n == 4
    assert cb == 40
    assert [p[i].ki.wVk for i in range(4)] == [VK_CONTROL, VK_END, VK_END, VK_CONTROL]

    # Invalid direction & bool amount rejected
    assert executor.execute_tool("scroll_page", {"direction": "sideways"}).ok is False
    assert executor.execute_tool("scroll_page", {"direction": "down", "amount": True}).ok is False


# ---------------------------------------------------------------------------
# Phase 2: run_macro
# ---------------------------------------------------------------------------


def test_run_macro_builtin_routines_custom_and_unknown(tmp_path: Path) -> None:
    popen_calls: list[list[str]] = []
    opened_urls: list[str] = []
    brightness_cmds: list[str] = []
    sent_chords: list[list[int]] = []

    def fake_wmi(cmd: list[str], _timeout_s: float) -> subprocess.CompletedProcess[str]:
        brightness_cmds.append(cmd[-1])
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    def fake_send_input(n: int, p: Any, _cb: int) -> int:
        sent_chords.append([p[i].ki.wVk for i in range(n)])
        return n

    executor = Win32OSActionExecutor(
        popen_fn=lambda cmd, **_kw: popen_calls.append(list(cmd)),
        webbrowser_open_fn=opened_urls.append,
        wmi_runner_fn=fake_wmi,
        send_input_fn=fake_send_input,
        start_menu_dirs=[tmp_path],
        which_fn=lambda _name: None,
    )

    # modo_estudio: VS Code + brightness 70% + YouTube lofi search
    res_study = executor.execute_tool("run_macro", {"macro": "modo_estudio"})
    assert res_study.ok is True
    assert ["code"] in popen_calls
    assert any("Brightness=70" in cmd for cmd in brightness_cmds)
    assert any("youtube.com/results?search_query=" in url and "lofi" in url for url in opened_urls)
    assert len(res_study.data["executed"]) == 3

    # modo_gaming: brightness 100% + Discord
    res_gaming = executor.execute_tool("run_macro", {"macro": "modo_gaming"})
    assert res_gaming.ok is True
    assert any("Brightness=100" in cmd for cmd in brightness_cmds)
    assert ["discord.exe"] in popen_calls

    # modo_descanso: minimize_all (Win+D) + brightness 40%
    res_rest = executor.execute_tool("run_macro", {"macro": "modo_descanso"})
    assert res_rest.ok is True
    assert [VK_LWIN, VK_D, VK_D, VK_LWIN] in sent_chords
    assert any("Brightness=40" in cmd for cmd in brightness_cmds)

    # Unknown macro rejected
    res_unknown = executor.execute_tool("run_macro", {"macro": "modo_turbo_inexistente"})
    assert res_unknown.ok is False

    # Custom macro works and blocks disallowed recursive/power steps
    custom_exec = Win32OSActionExecutor(
        webbrowser_open_fn=opened_urls.append,
        macros={
            "mi_rutina": [
                ("open_url", {"url": "https://github.com"}),
                ("system_power", {"action": "shutdown"}),
                ("run_macro", {"macro": "mi_rutina"}),
            ]
        },
    )
    res_custom = custom_exec.execute_tool("run_macro", {"macro": "mi_rutina"})
    assert res_custom.ok is True
    assert opened_urls[-1] == "https://github.com"
    assert res_custom.data["failed"] == ["system_power", "run_macro"]


# ---------------------------------------------------------------------------
# play_media (Spotify Desktop & YouTube)
# ---------------------------------------------------------------------------


class _FakeUrlResponse:
    def __init__(self, body: bytes | str) -> None:
        self._body = body.encode("utf-8") if isinstance(body, str) else body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeUrlResponse:
        return self

    def __exit__(self, *_args: object) -> None:
        return None


def test_play_media_spotify_search_and_autoplay_with_oauth_and_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SPOTIFY_CLIENT_ID", raising=False)
    monkeypatch.delenv("SPOTIFY_CLIENT_SECRET", raising=False)

    started: list[str] = []
    browser_urls: list[str] = []
    http_calls: list[tuple[str, str]] = []

    def fake_opener(req: Any, *, timeout: float) -> _FakeUrlResponse:
        assert timeout == 5.0
        url = req.full_url
        method = req.get_method()
        http_calls.append((method, url))
        if url == "https://accounts.spotify.com/api/token":
            assert method == "POST"
            assert req.data == b"grant_type=client_credentials"
            assert req.get_header("Authorization").startswith("Basic ")
            return _FakeUrlResponse('{"access_token":"tok_abc123","expires_in":3600}')
        if url.startswith("https://api.spotify.com/v1/search"):
            assert req.get_header("Authorization") == "Bearer tok_abc123"
            assert "limit=10" in url
            if "q=Megadeth&" in url:
                return _FakeUrlResponse(
                    '{"tracks":{"items":[]},'
                    '"artists":{"items":[{"uri":"spotify:artist:1Yox196W7bzVNZI7RBaPnf",'
                    '"name":"Megadeth"}]}}'
                )
            return _FakeUrlResponse(
                '{"tracks":{"items":[{"uri":"spotify:track:7x8dCjCr0x6x2lXKujYD34",'
                '"name":"Dead Crush","artists":[{"name":"Megadeth"}]}]}}'
            )
        raise AssertionError(f"Unexpected URL: {url}")

    executor = Win32OSActionExecutor(
        startfile_fn=started.append,
        webbrowser_open_fn=browser_urls.append,
        url_opener_fn=fake_opener,
    )

    # 1. Spotify search (autoplay=False) opens spotify:search: URI natively (zero browser tabs)
    res_search = executor.execute_tool(
        "play_media",
        {"query": "Megadeth", "platform": "spotify", "autoplay": False},
    )
    assert res_search.ok is True
    assert started[-1] == "spotify:search:Megadeth"
    assert res_search.data == {"uri": "spotify:search:Megadeth"}
    assert browser_urls == []
    assert http_calls == []

    # 2. Spotify autoplay without credentials falls back to spotify:search: natively
    res_fallback = executor.execute_tool(
        "play_media",
        {"query": "Dead Crush", "platform": "spotify", "autoplay": True},
    )
    assert res_fallback.ok is True
    assert started[-1] == "spotify:search:Dead%20Crush"
    assert res_fallback.data == {"uri": "spotify:search:Dead%20Crush", "autoplay_fallback": True}
    assert "Client ID" in res_fallback.message
    assert browser_urls == []

    # 3. Configure credentials -> OAuth token + track search -> spotify:track:<id>:play
    executor.configure_spotify("cid_123", "csec_456")
    res_track = executor.execute_tool(
        "play_media",
        {"query": "Dead Crush de Megadeth", "platform": "spotify", "autoplay": True},
    )
    assert res_track.ok is True
    assert started[-1] == "spotify:track:7x8dCjCr0x6x2lXKujYD34:play"
    assert res_track.message == "Reproduciendo Dead Crush de Megadeth en Spotify."
    assert res_track.data == {"uri": "spotify:track:7x8dCjCr0x6x2lXKujYD34:play"}
    assert len(http_calls) == 2

    # 4. Second call reuses cached OAuth token (no second token POST) and falls back to artist URI
    res_artist = executor.execute_tool(
        "play_media",
        {"query": "Megadeth", "platform": "spotify", "autoplay": True},
    )
    assert res_artist.ok is True
    assert started[-1] == "spotify:artist:1Yox196W7bzVNZI7RBaPnf:play"
    assert res_artist.message == "Reproduciendo Megadeth en Spotify."
    assert len(http_calls) == 3  # Only 1 search GET added, token reused!
    assert browser_urls == []


def test_play_media_spotify_rejects_unrelated_garbage_and_falls_back_to_search() -> None:
    started: list[str] = []
    search_urls: list[str] = []

    def fake_opener(req: Any, *, timeout: float) -> _FakeUrlResponse:
        _ = timeout
        url = req.full_url
        if url == "https://accounts.spotify.com/api/token":
            return _FakeUrlResponse('{"access_token":"tok_guard","expires_in":3600}')
        search_urls.append(url)
        return _FakeUrlResponse(
            '{"tracks":{"items":['
            '{"uri":"spotify:track:1HuapZOr5mnU6nt1isZnOo","name":"El Grillo",'
            '"artists":[{"name":"Darío Gómez"}]},'
            '{"uri":"spotify:track:2IQBOMQ2GQLuT9yE3cCgZq","name":"Montañerísimo",'
            '"artists":[{"name":"Los 50 De Joselito"}]}'
            ']},"artists":{"items":['
            '{"uri":"spotify:artist:4otKDQdMIMEKTdZhh4ihql","name":"Cejaz Negraz"}'
            ']}}'
        )

    executor = Win32OSActionExecutor(
        startfile_fn=started.append,
        spotify_client_id="cid",
        spotify_client_secret="csec",
        url_opener_fn=fake_opener,
    )

    res = executor.execute_tool(
        "play_media",
        {"query": "Mormut Sangre Maldita", "platform": "spotify", "autoplay": True},
    )
    assert res.ok is True
    assert started == ["spotify:search:Mormut%20Sangre%20Maldita"]
    assert res.data == {
        "uri": "spotify:search:Mormut%20Sangre%20Maldita",
        "autoplay_fallback": True,
        "no_match": True,
    }
    assert "No encontré una coincidencia exacta" in res.message
    assert "El Grillo" not in res.message
    assert all("limit=10" in u for u in search_urls)


def test_play_media_spotify_strips_connector_and_fuzzy_matches_deathcrush_mayhem() -> None:
    started: list[str] = []
    search_urls: list[str] = []

    def fake_opener(req: Any, *, timeout: float) -> _FakeUrlResponse:
        _ = timeout
        url = req.full_url
        if url == "https://accounts.spotify.com/api/token":
            return _FakeUrlResponse('{"access_token":"tok_mayhem","expires_in":3600}')
        search_urls.append(url)
        return _FakeUrlResponse(
            '{"tracks":{"items":['
            '{"uri":"spotify:track:7Ie9W94M7OjPoZVV216Xus","name":"Not Afraid",'
            '"artists":[{"name":"Eminem"}]},'
            '{"uri":"spotify:track:26JGATuL9PiVya5TjNAsCe","name":"Deadcrush",'
            '"artists":[{"name":"alt-J"}]},'
            '{"uri":"spotify:track:4iSDXvl7Abf171lNOS7cZC","name":"Deathcrush (Live in Leipzig)",'
            '"artists":[{"name":"Mayhem"}]},'
            '{"uri":"spotify:track:5wWRdIjndDOh1j4OXAPpdD","name":"Deathcrush",'
            '"artists":[{"name":"Mayhem"}]}'
            ']},"artists":{"items":[]}}'
        )

    executor = Win32OSActionExecutor(
        startfile_fn=started.append,
        spotify_client_id="cid",
        spotify_client_secret="csec",
        url_opener_fn=fake_opener,
    )

    res = executor.execute_tool(
        "play_media",
        {"query": "Dead Crush de Mayhem", "platform": "spotify", "autoplay": True},
    )
    assert res.ok is True
    assert started[-1] == "spotify:track:5wWRdIjndDOh1j4OXAPpdD:play"
    assert res.message == "Reproduciendo Deathcrush de Mayhem en Spotify."
    # Connector 'de' stripped before querying Spotify; strong Pass 1 match skips Pass 2
    assert len(search_urls) == 1
    assert "q=Dead+Crush+Mayhem&" in search_urls[0]

    # Comma + extra article variant also resolves cleanly to studio Deathcrush by Mayhem
    res_comma = executor.execute_tool(
        "play_media",
        {"query": "Dead Crush, The Mayhem.", "platform": "spotify", "autoplay": True},
    )
    assert res_comma.ok is True
    assert started[-1] == "spotify:track:5wWRdIjndDOh1j4OXAPpdD:play"
    assert res_comma.message == "Reproduciendo Deathcrush de Mayhem en Spotify."


def test_play_media_spotify_multipass_recovers_misheard_artist_and_rejects_wrong_artist() -> None:
    started: list[str] = []
    queried_terms: list[str] = []

    def fake_opener(req: Any, *, timeout: float) -> _FakeUrlResponse:
        _ = timeout
        url = req.full_url
        if url == "https://accounts.spotify.com/api/token":
            return _FakeUrlResponse('{"access_token":"tok_mormoth","expires_in":3600}')
        queried_terms.append(url)
        if "q=Mormut+Sangre+Maldita&" in url:
            # Pass 1 misses real artist and returns noisy regional/partial results
            return _FakeUrlResponse(
                '{"tracks":{"items":['
                '{"uri":"spotify:track:1HuapZOr5mnU6nt1isZnOo","name":"El Grillo",'
                '"artists":[{"name":"Darío Gómez"}]},'
                '{"uri":"spotify:track:5lf8fdaR4z6We6ebP7ar7M","name":"Canción Maldita",'
                '"artists":[{"name":"Morte"}]}'
                ']},"artists":{"items":[]}}'
            )
        if "q=sangre+maldita&" in url.lower():
            # Pass 2 returns multiple "Sangre Maldita" tracks; Mormoth best matches "Mormut"
            return _FakeUrlResponse(
                '{"tracks":{"items":['
                '{"uri":"spotify:track:3EYDaBoF4iR7JMREhr5ct9","name":"Sangre Maldita",'
                '"artists":[{"name":"Pulse 13"}]},'
                '{"uri":"spotify:track:5rAFvNnvIX8HvuC0zzAXt9","name":"Sangre Maldita",'
                '"artists":[{"name":"Mormoth"}]}'
                ']},"artists":{"items":[]}}'
            )
        return _FakeUrlResponse(
            '{"tracks":{"items":['
            '{"uri":"spotify:track:3EYDaBoF4iR7JMREhr5ct9","name":"Sangre Maldita",'
            '"artists":[{"name":"Pulse 13"}]}'
            ']},"artists":{"items":[]}}'
        )

    executor = Win32OSActionExecutor(
        startfile_fn=started.append,
        spotify_client_id="cid",
        spotify_client_secret="csec",
        url_opener_fn=fake_opener,
    )

    res = executor.execute_tool(
        "play_media",
        {"query": "Mormut Sangre Maldita", "platform": "spotify", "autoplay": True},
    )
    assert res.ok is True
    assert started[-1] == "spotify:track:5rAFvNnvIX8HvuC0zzAXt9:play"
    assert res.message == "Reproduciendo Sangre Maldita de Mormoth en Spotify."
    assert len(queried_terms) == 2

    # Explicit artist mismatch ("Sangre Maldita de BandaInventada") must NOT play Pulse 13
    res_wrong_artist = executor.execute_tool(
        "play_media",
        {"query": "Sangre Maldita de BandaInventada", "platform": "spotify", "autoplay": True},
    )
    assert res_wrong_artist.ok is True
    assert started[-1] == "spotify:search:Sangre%20Maldita%20BandaInventada"
    assert res_wrong_artist.data["no_match"] is True


def test_play_media_youtube_autoplay_and_fallbacks() -> None:
    opened_urls: list[str] = []
    fail_http = False

    def fake_opener(req: Any, *, timeout: float) -> _FakeUrlResponse:
        assert timeout == 5.0
        assert req.full_url.startswith("https://www.youtube.com/results?search_query=")
        if fail_http:
            raise OSError("offline")
        return _FakeUrlResponse('<html><script>{"videoId":"K5jvUXij7nU"}</script></html>')

    executor = Win32OSActionExecutor(
        webbrowser_open_fn=opened_urls.append,
        url_opener_fn=fake_opener,
    )

    # 1. Autoplay extracts first videoId and opens watch?v=<id>
    res_play = executor.execute_tool(
        "play_media",
        {"query": "Symphony of Destruction", "platform": "youtube", "autoplay": True},
    )
    assert res_play.ok is True
    assert opened_urls[-1] == "https://www.youtube.com/watch?v=K5jvUXij7nU"
    assert res_play.message == "Reproduciendo Symphony of Destruction en YouTube."
    assert res_play.data == {"url": "https://www.youtube.com/watch?v=K5jvUXij7nU"}

    # 2. Search-only (autoplay=False) opens search results directly
    res_search = executor.execute_tool(
        "play_media",
        {"query": "Megadeth live", "platform": "youtube", "autoplay": False},
    )
    assert res_search.ok is True
    assert opened_urls[-1] == "https://www.youtube.com/results?search_query=Megadeth+live"

    # 3. Network error during autoplay falls back cleanly to search URL
    fail_http = True
    res_offline = executor.execute_tool(
        "play_media",
        {"query": "Holy Wars", "platform": "youtube", "autoplay": True},
    )
    assert res_offline.ok is True
    assert opened_urls[-1] == "https://www.youtube.com/results?search_query=Holy+Wars"
    assert res_offline.data["autoplay_fallback"] is True


# ---------------------------------------------------------------------------
# open_app target validation, version-aware ranking, fallback & friendly errors
# ---------------------------------------------------------------------------


def _build_synthetic_lnk(target_path: str) -> bytes:
    """Build a minimal valid MS-SHLLINK (.lnk) binary containing a Unicode LinkInfo target."""
    clsid = b"\x01\x14\x02\x00\x00\x00\x00\x00\xc0\x00\x00\x00\x00\x00\x00\x46"
    flags = 0x00000002  # HasLinkInfo
    header = struct.pack("<I", 0x4C) + clsid + struct.pack("<I", flags) + (b"\x00" * 52)
    assert len(header) == 76

    li_hdr_size = 0x24
    ansi_bytes = target_path.encode("cp1252", errors="replace") + b"\x00"
    cps_ansi = b"\x00"
    uni_bytes = target_path.encode("utf-16-le") + b"\x00\x00"
    cps_uni = b"\x00\x00"

    lbp_off = li_hdr_size
    cps_off = lbp_off + len(ansi_bytes)
    lbp_u_off = cps_off + len(cps_ansi)
    cps_u_off = lbp_u_off + len(uni_bytes)
    li_size = cps_u_off + len(cps_uni)

    link_info = (
        struct.pack(
            "<9I",
            li_size,
            li_hdr_size,
            0x01,  # VolumeIDAndLocalBasePath
            0,  # VolumeIDOffset
            lbp_off,
            0,  # CommonNetworkRelativeLinkOffset
            cps_off,
            lbp_u_off,
            cps_u_off,
        )
        + ansi_bytes
        + cps_ansi
        + uni_bytes
        + cps_uni
    )
    return header + link_info


def _make_winerror(code: int, message: str) -> OSError:
    exc = OSError(message)
    exc.winerror = code  # type: ignore[attr-defined]
    return exc


def test_open_app_skips_dead_lnk_in_favor_of_valid_fl_studio_2024(tmp_path: Path) -> None:
    programs = tmp_path / "Programs"
    programs.mkdir()

    missing_exe = tmp_path / "Image-Line" / "FL Studio 20" / "FL64.exe"
    valid_exe = tmp_path / "Image-Line" / "FL Studio 2024" / "FL64.exe"
    valid_exe.parent.mkdir(parents=True)
    valid_exe.write_bytes(b"MZ")

    dead_lnk = programs / "FL Studio 20.lnk"
    dead_lnk.write_bytes(_build_synthetic_lnk(str(missing_exe)))
    valid_lnk = programs / "FL Studio 2024.lnk"
    valid_lnk.write_bytes(_build_synthetic_lnk(str(valid_exe)))

    assert _parse_lnk_target_fast(dead_lnk) == str(missing_exe)
    assert _parse_lnk_target_fast(valid_lnk) == str(valid_exe)

    started: list[str] = []
    executor = Win32OSActionExecutor(
        startfile_fn=started.append,
        popen_fn=lambda _cmd, **_kw: None,
        start_menu_dirs=[programs],
        which_fn=lambda _name: None,
    )

    res = executor.execute_tool("open_app", {"app_name": "FL Studio"})
    assert res.ok is True
    assert res.message == "Abriendo FL Studio 2024."
    assert Path(started[-1]) == valid_lnk


def test_open_app_skips_stale_known_folder_startapp_and_picks_valid_version(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pf = tmp_path / "Program Files"
    valid_exe = pf / "Image-Line" / "FL Studio 2024" / "FL64.exe"
    valid_exe.parent.mkdir(parents=True)
    valid_exe.write_bytes(b"MZ")
    monkeypatch.setenv("ProgramFiles", str(pf))

    stale_app_id = r"{6D809377-6AF0-444B-8957-A3773F02200E}\Image-Line\FL Studio 20\FL64.exe"
    valid_app_id = r"{6D809377-6AF0-444B-8957-A3773F02200E}\Image-Line\FL Studio 2024\FL64.exe"
    uwp_app_id = "SpotifyAB.SpotifyMusic_zpdnekdrzrea0!Spotify"

    stale_entry = _AppEntry(
        "FL Studio 20",
        "fl studio 20",
        ("fl", "studio", "20"),
        "fs2",
        "start_app",
        stale_app_id,
    )
    valid_entry = _AppEntry(
        "FL Studio 2024",
        "fl studio 2024",
        ("fl", "studio", "2024"),
        "fs2",
        "start_app",
        valid_app_id,
    )
    assert _is_app_entry_target_valid(stale_entry) is False
    assert _is_app_entry_target_valid(valid_entry) is True
    assert (
        _is_app_entry_target_valid(
            _AppEntry("Spotify", "spotify", ("spotify",), "", "start_app", uwp_app_id)
        )
        is True
    )

    popen_calls: list[list[str]] = []
    executor = Win32OSActionExecutor(
        popen_fn=lambda cmd, **_kw: popen_calls.append(list(cmd)),
        start_menu_dirs=[tmp_path],
        start_apps_loader_fn=lambda: [
            ("FL Studio 20", stale_app_id),
            ("FL Studio 2024", valid_app_id),
            ("Spotify", uwp_app_id),
        ],
        which_fn=lambda _name: None,
    )

    res = executor.execute_tool("open_app", {"app_name": "FL Studio"})
    assert res.ok is True
    assert res.message == "Abriendo FL Studio 2024."
    assert popen_calls[-1] == ["explorer.exe", f"shell:AppsFolder\\{valid_app_id}"]


def test_open_app_version_aware_ranking_prefers_newer_unless_explicit(tmp_path: Path) -> None:
    programs = tmp_path / "Programs"
    programs.mkdir()

    exe_20 = tmp_path / "FL20" / "FL64.exe"
    exe_20.parent.mkdir(parents=True)
    exe_20.write_bytes(b"MZ")
    exe_2024 = tmp_path / "FL2024" / "FL64.exe"
    exe_2024.parent.mkdir(parents=True)
    exe_2024.write_bytes(b"MZ")

    lnk_20 = programs / "FL Studio 20.lnk"
    lnk_20.write_bytes(_build_synthetic_lnk(str(exe_20)))
    lnk_2024 = programs / "FL Studio 2024.lnk"
    lnk_2024.write_bytes(_build_synthetic_lnk(str(exe_2024)))

    started: list[str] = []
    executor = Win32OSActionExecutor(
        startfile_fn=started.append,
        popen_fn=lambda _cmd, **_kw: None,
        start_menu_dirs=[programs],
        which_fn=lambda _name: None,
    )

    # Generic query without version -> prefers newer numeric version (2024 > 20)
    res_generic = executor.execute_tool("open_app", {"app_name": "FL Studio"})
    assert res_generic.ok is True
    assert res_generic.message == "Abriendo FL Studio 2024."
    assert Path(started[-1]) == lnk_2024

    # Explicit version query -> respects "FL Studio 20"
    res_explicit = executor.execute_tool("open_app", {"app_name": "FL Studio 20"})
    assert res_explicit.ok is True
    assert res_explicit.message == "Abriendo FL Studio 20."
    assert Path(started[-1]) == lnk_20


def test_open_app_multi_candidate_fallback_on_winerror_1223(tmp_path: Path) -> None:
    programs = tmp_path / "Programs"
    programs.mkdir()
    fl_lnk = programs / "FL Studio 2024.lnk"
    fl_lnk.write_bytes(b"lnk")  # opaque shortcut -> passes validation, fails at launch time

    startfile_attempts: list[str] = []
    popen_calls: list[list[str]] = []

    def failing_startfile(target: str) -> None:
        startfile_attempts.append(target)
        raise _make_winerror(1223, "El usuario ha cancelado la operación")

    executor = Win32OSActionExecutor(
        startfile_fn=failing_startfile,
        popen_fn=lambda cmd, **_kw: popen_calls.append(list(cmd)),
        start_menu_dirs=[programs],
        start_apps_loader_fn=lambda: [
            ("FL Studio 2024", "ImageLine.FLStudio2024!App"),
        ],
        which_fn=lambda _name: None,
    )

    res = executor.execute_tool("open_app", {"app_name": "FL Studio"})
    assert res.ok is True
    assert res.message == "Abriendo FL Studio 2024."
    assert len(startfile_attempts) == 1
    assert popen_calls[-1] == ["explorer.exe", r"shell:AppsFolder\ImageLine.FLStudio2024!App"]


def test_open_app_all_candidates_fail_returns_friendly_spanish_errors(tmp_path: Path) -> None:
    programs = tmp_path / "Programs"
    programs.mkdir()
    (programs / "FL Studio 2024.lnk").write_bytes(b"lnk")

    # Case 1: WinError 1223
    exec_1223 = Win32OSActionExecutor(
        startfile_fn=lambda _t: (_ for _ in ()).throw(
            _make_winerror(1223, "El usuario ha cancelado la operación")
        ),
        popen_fn=lambda _cmd, **_kw: None,
        start_menu_dirs=[programs],
        which_fn=lambda _name: None,
    )
    res_1223 = exec_1223.execute_tool("open_app", {"app_name": "FL Studio"})
    assert res_1223.ok is False
    assert (
        res_1223.message
        == "No se pudo abrir FL Studio: el acceso directo no es válido "
        "o se canceló el permiso de administrador."
    )
    assert "WinError" not in res_1223.message
    assert "open_app failed" not in res_1223.message

    # Case 2: FileNotFoundError / WinError 2
    exec_fnf = Win32OSActionExecutor(
        startfile_fn=lambda _t: (_ for _ in ()).throw(FileNotFoundError("missing")),
        popen_fn=lambda _cmd, **_kw: None,
        start_menu_dirs=[programs],
        which_fn=lambda _name: None,
    )
    res_fnf = exec_fnf.execute_tool("open_app", {"app_name": "FL Studio"})
    assert res_fnf.ok is False
    assert (
        res_fnf.message
        == "No encontré el ejecutable de FL Studio (puede que haya sido desinstalada)."
    )

    # Case 3: Generic OSError
    exec_generic = Win32OSActionExecutor(
        startfile_fn=lambda _t: (_ for _ in ()).throw(OSError("access error")),
        popen_fn=lambda _cmd, **_kw: None,
        start_menu_dirs=[programs],
        which_fn=lambda _name: None,
    )
    res_generic = exec_generic.execute_tool("open_app", {"app_name": "FL Studio"})
    assert res_generic.ok is False
    assert res_generic.message == "No se pudo abrir FL Studio en este momento."

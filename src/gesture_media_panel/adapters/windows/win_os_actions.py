"""Windows OS control adapter implementing OSActionExecutorPort safely."""

from __future__ import annotations

import ctypes
import logging
import os
import re
import shutil
import struct
import subprocess
import sys
import threading
import unicodedata
import urllib.parse
import webbrowser
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from gesture_media_panel.adapters.voice.chime import play_timer_chime
from gesture_media_panel.adapters.windows.win32_sendinput import (
    INPUT,
    INPUT_KEYBOARD,
    KEYBDINPUT,
    KEYEVENTF_EXTENDEDKEY,
    KEYEVENTF_KEYUP,
    VK_LEFT,
    VK_RIGHT,
    SendInputCallable,
    _default_win32_send_input,
)
from gesture_media_panel.ports.os_control import OSActionResult

logger = logging.getLogger(__name__)

KEYEVENTF_UNICODE: int = 0x0004

VK_LWIN: int = 0x5B
VK_D: int = 0x44

WM_CLOSE: int = 0x0010
SW_MAXIMIZE: int = 3
SW_MINIMIZE: int = 6
SW_RESTORE: int = 9

CREATE_NO_WINDOW: int = int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))

MAX_DICTATE_CHARS: int = 500
MIN_TIMER_SECONDS: int = 1
MAX_TIMER_SECONDS: int = 86_400
WMI_TIMEOUT_SECONDS: float = 4.0

SUPPORTED_TOOLS: frozenset[str] = frozenset(
    {
        "open_app",
        "close_app",
        "web_search",
        "window_action",
        "focus_window",
        "set_brightness",
        "dictate_text",
        "set_timer",
        "system_power",
    }
)

PROTECTED_PROCESSES: frozenset[str] = frozenset(
    {
        "explorer.exe",
        "csrss.exe",
        "lsass.exe",
        "winlogon.exe",
        "svchost.exe",
        "dwm.exe",
        "system",
        "wininit.exe",
    }
)
_PROTECTED_STEMS: frozenset[str] = frozenset(
    name[:-4] if name.endswith(".exe") else name for name in PROTECTED_PROCESSES
)

ALLOWED_POWER_ACTIONS: frozenset[str] = frozenset({"lock", "sleep", "shutdown", "restart"})
ALLOWED_WINDOW_ACTIONS: frozenset[str] = frozenset(
    {"focus", "minimize", "maximize", "minimize_all", "snap_left", "snap_right"}
)

# Direct system aliases that launch known OS tools or URIs directly.
DIRECT_APP_ALIASES: dict[str, str] = {
    "calculadora": "calc.exe",
    "calc": "calc.exe",
    "calculator": "calc.exe",
    "bloc de notas": "notepad.exe",
    "notepad": "notepad.exe",
    "explorador": "explorer.exe",
    "explorador de archivos": "explorer.exe",
    "archivos": "explorer.exe",
    "explorer": "explorer.exe",
    "file explorer": "explorer.exe",
    "terminal": "powershell.exe",
    "powershell": "powershell.exe",
    "cmd": "cmd.exe",
    "consola": "cmd.exe",
    "vs code": "code",
    "vscode": "code",
    "visual studio code": "code",
    "paint": "mspaint.exe",
    "mspaint": "mspaint.exe",
    "configuracion": "ms-settings:",
    "settings": "ms-settings:",
    "ajustes": "ms-settings:",
}

# Popular apps: prefer Start Menu .lnk shortcut when indexed, else fall back to target.
POPULAR_APP_ALIASES: dict[str, tuple[str, str]] = {
    "spotify": ("spotify", "spotify.exe"),
    "opera": ("opera", "opera.exe"),
    "opera gx": ("opera gx", "opera.exe"),
    "chrome": ("google chrome", "chrome.exe"),
    "google chrome": ("google chrome", "chrome.exe"),
    "edge": ("microsoft edge", "msedge.exe"),
    "microsoft edge": ("microsoft edge", "msedge.exe"),
    "discord": ("discord", "discord.exe"),
    "vlc": ("vlc", "vlc.exe"),
    "vlc media player": ("vlc", "vlc.exe"),
    "steam": ("steam", "steam.exe"),
    "whatsapp": ("whatsapp", "whatsapp:"),
}

_SAFE_EXE_TOKEN_RE = re.compile(r"^[a-z0-9._-]+$")
_URI_SCHEME_RE = re.compile(r"^[a-z][a-z0-9+.-]*:$")
_NON_ALNUM_SPACE_RE = re.compile(r"[^a-z0-9]+")


def normalize_app_name(text: str) -> str:
    """Return an accent-insensitive, casefolded, single-space normalized label."""
    decomposed = unicodedata.normalize("NFKD", str(text or ""))
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    cleaned = _NON_ALNUM_SPACE_RE.sub(" ", stripped.casefold())
    return " ".join(cleaned.split())


def build_hotkey_chord_inputs(
    modifier_vk: int,
    key_vk: int,
    *,
    key_extended: bool = False,
) -> ctypes.Array[INPUT]:
    """Build an atomic 4-element x64 40-byte INPUT array for modifier+key press/release."""
    key_down_flags = KEYEVENTF_EXTENDEDKEY if key_extended else 0
    key_up_flags = key_down_flags | KEYEVENTF_KEYUP

    inputs = (INPUT * 4)()
    inputs[0].type = INPUT_KEYBOARD
    inputs[0].ki = KEYBDINPUT(wVk=modifier_vk, wScan=0, dwFlags=0, time=0, dwExtraInfo=0)

    inputs[1].type = INPUT_KEYBOARD
    inputs[1].ki = KEYBDINPUT(wVk=key_vk, wScan=0, dwFlags=key_down_flags, time=0, dwExtraInfo=0)

    inputs[2].type = INPUT_KEYBOARD
    inputs[2].ki = KEYBDINPUT(wVk=key_vk, wScan=0, dwFlags=key_up_flags, time=0, dwExtraInfo=0)

    inputs[3].type = INPUT_KEYBOARD
    inputs[3].ki = KEYBDINPUT(
        wVk=modifier_vk, wScan=0, dwFlags=KEYEVENTF_KEYUP, time=0, dwExtraInfo=0
    )
    return inputs


def build_unicode_text_inputs(text: str) -> ctypes.Array[INPUT]:
    """Build an atomic KEYEVENTF_UNICODE down+up INPUT array for ``text`` (UTF-16LE)."""
    raw_utf16 = text.encode("utf-16-le")
    unit_count = len(raw_utf16) // 2
    code_units = struct.unpack(f"<{unit_count}H", raw_utf16) if unit_count > 0 else ()

    inputs = (INPUT * (2 * len(code_units)))()
    for idx, unit in enumerate(code_units):
        down_slot = idx * 2
        up_slot = down_slot + 1

        inputs[down_slot].type = INPUT_KEYBOARD
        inputs[down_slot].ki = KEYBDINPUT(
            wVk=0,
            wScan=unit,
            dwFlags=KEYEVENTF_UNICODE,
            time=0,
            dwExtraInfo=0,
        )

        inputs[up_slot].type = INPUT_KEYBOARD
        inputs[up_slot].ki = KEYBDINPUT(
            wVk=0,
            wScan=unit,
            dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP,
            time=0,
            dwExtraInfo=0,
        )
    return inputs


@dataclass(frozen=True, slots=True)
class WindowInfo:
    """Metadata for a visible top-level desktop window."""

    hwnd: int
    title: str
    pid: int
    process_name: str


class WindowBackend(Protocol):
    """Injectable Win32 window enumeration and manipulation backend."""

    def list_visible_windows(self) -> list[WindowInfo]: ...
    def show_window(self, hwnd: int, cmd_show: int) -> bool: ...
    def set_foreground(self, hwnd: int) -> bool: ...
    def get_foreground_window(self) -> int: ...
    def post_close(self, hwnd: int) -> bool: ...


class PowerBackend(Protocol):
    """Injectable Win32 workstation lock / suspend backend."""

    def lock_workstation(self) -> bool: ...
    def suspend_system(self) -> bool: ...


class _Win32WindowBackend:
    """Real Win32 user32 + psutil implementation of ``WindowBackend``."""

    def __init__(self) -> None:
        win_dll_cls = getattr(ctypes, "WinDLL", None)
        if win_dll_cls is None:
            raise RuntimeError("ctypes.WinDLL is unavailable on this platform")
        user32 = win_dll_cls("user32", use_last_error=True)

        self._enum_windows_proc = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)
        self._enum_windows = user32.EnumWindows
        self._enum_windows.argtypes = (self._enum_windows_proc, ctypes.c_void_p)
        self._enum_windows.restype = ctypes.c_int

        self._is_window_visible = user32.IsWindowVisible
        self._is_window_visible.argtypes = (ctypes.c_void_p,)
        self._is_window_visible.restype = ctypes.c_int

        self._get_window_text_length = user32.GetWindowTextLengthW
        self._get_window_text_length.argtypes = (ctypes.c_void_p,)
        self._get_window_text_length.restype = ctypes.c_int

        self._get_window_text = user32.GetWindowTextW
        self._get_window_text.argtypes = (ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int)
        self._get_window_text.restype = ctypes.c_int

        self._get_window_thread_pid = user32.GetWindowThreadProcessId
        self._get_window_thread_pid.argtypes = (ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32))
        self._get_window_thread_pid.restype = ctypes.c_uint32

        self._show_window = user32.ShowWindow
        self._show_window.argtypes = (ctypes.c_void_p, ctypes.c_int)
        self._show_window.restype = ctypes.c_int

        self._set_foreground = user32.SetForegroundWindow
        self._set_foreground.argtypes = (ctypes.c_void_p,)
        self._set_foreground.restype = ctypes.c_int

        self._get_foreground = user32.GetForegroundWindow
        self._get_foreground.argtypes = ()
        self._get_foreground.restype = ctypes.c_void_p

        self._post_message = user32.PostMessageW
        self._post_message.argtypes = (
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_size_t,
            ctypes.c_ssize_t,
        )
        self._post_message.restype = ctypes.c_int

    def _resolve_process_name(self, pid: int) -> str:
        if pid <= 0:
            return ""
        try:
            import psutil  # noqa: PLC0415

            return str(psutil.Process(pid).name())
        except Exception:
            return ""

    def list_visible_windows(self) -> list[WindowInfo]:
        results: list[WindowInfo] = []

        def _callback(hwnd: int | None, _lparam: int | None) -> int:
            if not hwnd:
                return 1
            if not self._is_window_visible(hwnd):
                return 1
            length = int(self._get_window_text_length(hwnd))
            if length <= 0:
                return 1
            buffer = ctypes.create_unicode_buffer(length + 1)
            self._get_window_text(hwnd, buffer, length + 1)
            title = buffer.value.strip()
            if not title:
                return 1
            pid_val = ctypes.c_uint32(0)
            self._get_window_thread_pid(hwnd, ctypes.byref(pid_val))
            pid = int(pid_val.value)
            proc_name = self._resolve_process_name(pid)
            results.append(WindowInfo(hwnd=int(hwnd), title=title, pid=pid, process_name=proc_name))
            return 1

        cb = self._enum_windows_proc(_callback)
        self._enum_windows(cb, None)
        return results

    def show_window(self, hwnd: int, cmd_show: int) -> bool:
        self._show_window(hwnd, cmd_show)
        return True

    def set_foreground(self, hwnd: int) -> bool:
        return bool(self._set_foreground(hwnd))

    def get_foreground_window(self) -> int:
        hwnd = self._get_foreground()
        return int(hwnd) if hwnd else 0

    def post_close(self, hwnd: int) -> bool:
        return bool(self._post_message(hwnd, WM_CLOSE, 0, 0))


class _Win32PowerBackend:
    """Real Win32 LockWorkStation / SetSuspendState backend."""

    def lock_workstation(self) -> bool:
        win_dll_cls = getattr(ctypes, "WinDLL", None)
        if win_dll_cls is None:
            return False
        user32 = win_dll_cls("user32", use_last_error=True)
        lock_fn = user32.LockWorkStation
        lock_fn.argtypes = ()
        lock_fn.restype = ctypes.c_int
        return bool(lock_fn())

    def suspend_system(self) -> bool:
        win_dll_cls = getattr(ctypes, "WinDLL", None)
        if win_dll_cls is None:
            return False
        powrprof = win_dll_cls("powrprof", use_last_error=True)
        suspend_fn = powrprof.SetSuspendState
        suspend_fn.argtypes = (ctypes.c_ubyte, ctypes.c_ubyte, ctypes.c_ubyte)
        suspend_fn.restype = ctypes.c_ubyte
        return bool(suspend_fn(0, 1, 0))


def _default_start_menu_dirs() -> tuple[Path, ...]:
    dirs: list[Path] = []
    appdata = os.environ.get("APPDATA")
    if appdata:
        dirs.append(Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs")
    programdata = os.environ.get("PROGRAMDATA")
    if programdata:
        dirs.append(Path(programdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs")
    return tuple(dirs)


def _default_startfile(target: str) -> None:
    startfile = getattr(os, "startfile", None)
    if startfile is None:
        raise RuntimeError("os.startfile is unavailable on this platform")
    startfile(target)


def _default_popen(cmd: Sequence[str], **kwargs: Any) -> subprocess.Popen[Any]:
    creationflags = CREATE_NO_WINDOW if sys.platform == "win32" else 0
    kwargs.setdefault("creationflags", creationflags)
    return subprocess.Popen(list(cmd), **kwargs)


def _default_wmi_runner(
    cmd: list[str],
    timeout_s: float = WMI_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[str]:
    creationflags = CREATE_NO_WINDOW if sys.platform == "win32" else 0
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout_s,
        creationflags=creationflags,
        check=False,
    )


def _default_timer_factory(interval_s: float, callback: Callable[[], None]) -> threading.Timer:
    timer = threading.Timer(interval_s, callback)
    timer.daemon = True
    return timer


StartfileFn = Callable[[str], Any]
PopenFn = Callable[..., Any]
WebbrowserOpenFn = Callable[[str], Any]
WmiRunnerFn = Callable[[list[str], float], Any]
TimerFactoryFn = Callable[[float, Callable[[], None]], Any]


class NullOSActionExecutor:
    """No-op fallback OSActionExecutorPort used when OS control is disabled/unavailable."""

    def supports(self, tool_name: str) -> bool:
        _ = tool_name
        return False

    def execute_tool(self, tool_name: str, args: Mapping[str, Any]) -> OSActionResult:
        _ = (tool_name, args)
        return OSActionResult(ok=False, message="OS actions unavailable")

    def stop(self) -> None:
        return None


class Win32OSActionExecutor:
    """Safe Windows OS action executor implementing ``OSActionExecutorPort``."""

    def __init__(
        self,
        *,
        startfile_fn: StartfileFn | None = None,
        popen_fn: PopenFn | None = None,
        webbrowser_open_fn: WebbrowserOpenFn | None = None,
        send_input_fn: SendInputCallable | None = None,
        wmi_runner_fn: WmiRunnerFn | None = None,
        window_backend: WindowBackend | None = None,
        on_timer_finished: Callable[[str], None] | None = None,
        start_menu_dirs: Sequence[Path] | None = None,
        chime_fn: Callable[[], Any] | None = None,
        power_backend: PowerBackend | None = None,
        which_fn: Callable[[str], str | None] | None = None,
        timer_factory: TimerFactoryFn | None = None,
    ) -> None:
        self._startfile_fn: StartfileFn = startfile_fn or _default_startfile
        self._popen_fn: PopenFn = popen_fn or _default_popen
        self._custom_popen_injected: bool = popen_fn is not None
        self._webbrowser_open_fn: WebbrowserOpenFn = webbrowser_open_fn or webbrowser.open
        self._send_input_fn: SendInputCallable | None = send_input_fn
        self._wmi_runner_fn: WmiRunnerFn = wmi_runner_fn or _default_wmi_runner
        self._window_backend: WindowBackend | None = window_backend
        self._power_backend: PowerBackend | None = power_backend
        self._on_timer_finished = on_timer_finished
        self._start_menu_dirs: tuple[Path, ...] = (
            tuple(Path(p) for p in start_menu_dirs)
            if start_menu_dirs is not None
            else _default_start_menu_dirs()
        )
        self._chime_fn: Callable[[], Any] = chime_fn or play_timer_chime
        self._which_fn: Callable[[str], str | None] = which_fn or shutil.which
        self._timer_factory: TimerFactoryFn = timer_factory or _default_timer_factory

        self._app_index_lock = threading.Lock()
        self._app_index: dict[str, Path] | None = None

        self._timers_lock = threading.Lock()
        self._active_timers: set[Any] = set()

    def supports(self, tool_name: str) -> bool:
        return tool_name in SUPPORTED_TOOLS

    def execute_tool(self, tool_name: str, args: Mapping[str, Any]) -> OSActionResult:
        if tool_name not in SUPPORTED_TOOLS:
            return OSActionResult(ok=False, message=f"Unsupported OS tool: {tool_name}")

        safe_args = args if isinstance(args, Mapping) else {}
        try:
            if tool_name == "open_app":
                return self._open_app(str(safe_args.get("app_name", "")))
            if tool_name == "close_app":
                return self._close_app(str(safe_args.get("app_name", "")))
            if tool_name == "web_search":
                return self._web_search(
                    query=str(safe_args.get("query", "")),
                    engine=str(safe_args.get("engine", "google")),
                )
            if tool_name == "window_action":
                return self._window_action(
                    action=str(safe_args.get("action", "")),
                    app_name=str(safe_args.get("app_name", "")),
                )
            if tool_name == "focus_window":
                return self._focus_window(str(safe_args.get("app_name", "")))
            if tool_name == "set_brightness":
                return self._set_brightness(
                    level_percent=safe_args.get("level_percent"),
                    delta_percent=safe_args.get("delta_percent"),
                )
            if tool_name == "dictate_text":
                return self._dictate_text(str(safe_args.get("text", "")))
            if tool_name == "set_timer":
                return self._set_timer(
                    seconds=safe_args.get("seconds"),
                    label=str(safe_args.get("label", "")),
                )
            if tool_name == "system_power":
                return self._system_power(str(safe_args.get("action", "")))
        except Exception as exc:  # noqa: BLE001
            logger.warning("OS action %s failed: %s", tool_name, exc, exc_info=True)
            return OSActionResult(ok=False, message=f"{tool_name} failed: {exc}")

        return OSActionResult(ok=False, message=f"Unsupported OS tool: {tool_name}")

    def stop(self) -> None:
        """Cancel all pending timers cleanly."""
        with self._timers_lock:
            timers = list(self._active_timers)
            self._active_timers.clear()
        for timer in timers:
            try:
                timer.cancel()
            except Exception:
                logger.debug("Failed to cancel timer cleanly.", exc_info=True)

    # ------------------------------------------------------------------
    # Internal dependency resolvers
    # ------------------------------------------------------------------

    def _resolve_send_input(self) -> SendInputCallable | None:
        if self._send_input_fn is not None:
            return self._send_input_fn
        try:
            self._send_input_fn = _default_win32_send_input()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to resolve user32.SendInput: %s", exc)
            return None
        return self._send_input_fn

    def _resolve_window_backend(self) -> WindowBackend | None:
        if self._window_backend is not None:
            return self._window_backend
        if sys.platform != "win32":
            return None
        try:
            self._window_backend = _Win32WindowBackend()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to initialize Win32 window backend: %s", exc)
            return None
        return self._window_backend

    def _resolve_power_backend(self) -> PowerBackend | None:
        if self._power_backend is not None:
            return self._power_backend
        if sys.platform != "win32":
            return None
        self._power_backend = _Win32PowerBackend()
        return self._power_backend

    def _get_app_index(self) -> dict[str, Path]:
        with self._app_index_lock:
            if self._app_index is not None:
                return self._app_index
            index: dict[str, Path] = {}
            for root in self._start_menu_dirs:
                if not root.exists():
                    continue
                try:
                    for path in sorted(root.rglob("*.lnk")):
                        if not path.is_file():
                            continue
                        norm = normalize_app_name(path.stem)
                        if norm and norm not in index:
                            index[norm] = path
                except Exception:
                    logger.debug("Failed scanning Start Menu dir %s", root, exc_info=True)
            self._app_index = index
            return self._app_index

    def _match_indexed_shortcut(self, norm_query: str) -> tuple[str, Path] | None:
        if not norm_query:
            return None
        index = self._get_app_index()
        if not index:
            return None

        if norm_query in index:
            return (norm_query, index[norm_query])

        prefix_matches = [name for name in index if name.startswith(norm_query)]
        if prefix_matches:
            best = min(prefix_matches, key=lambda n: (len(n), n))
            return (best, index[best])

        substring_matches = [name for name in index if norm_query in name]
        if substring_matches:
            best = min(substring_matches, key=lambda n: (len(n), n))
            return (best, index[best])

        return None

    def _launch_target(self, target: str) -> None:
        lowered = target.lower()
        if lowered.endswith(".lnk") or _URI_SCHEME_RE.match(lowered):
            self._startfile_fn(target)
            return

        executable = target
        if not self._custom_popen_injected:
            resolved = self._which_fn(target)
            if resolved:
                executable = resolved

        self._popen_fn([executable])

    # ------------------------------------------------------------------
    # Tool implementations
    # ------------------------------------------------------------------

    def _open_app(self, app_name: str) -> OSActionResult:
        raw_name = app_name.strip()
        norm_query = normalize_app_name(raw_name)
        if not norm_query:
            return OSActionResult(ok=False, message="App name is required")

        # 1. Direct curated system aliases (calc, notepad, explorer, ms-settings:, code, ...)
        direct_target = DIRECT_APP_ALIASES.get(norm_query)
        if direct_target is not None:
            self._launch_target(direct_target)
            return OSActionResult(
                ok=True,
                message=f"Opened {raw_name}",
                data={"app": raw_name, "target": direct_target, "source": "alias"},
            )

        # 2. Popular app aliases: prefer Start Menu .lnk shortcut if present, else curated fallback
        popular = POPULAR_APP_ALIASES.get(norm_query)
        if popular is not None:
            shortcut_query, fallback_target = popular
            matched = self._match_indexed_shortcut(shortcut_query) or self._match_indexed_shortcut(
                norm_query
            )
            if matched is not None:
                _, lnk_path = matched
                self._launch_target(str(lnk_path))
                return OSActionResult(
                    ok=True,
                    message=f"Opened {lnk_path.stem}",
                    data={"app": lnk_path.stem, "target": str(lnk_path), "source": "shortcut"},
                )
            self._launch_target(fallback_target)
            return OSActionResult(
                ok=True,
                message=f"Opened {raw_name}",
                data={"app": raw_name, "target": fallback_target, "source": "alias"},
            )

        # 3. Start Menu .lnk index match (exact > prefix > substring)
        matched = self._match_indexed_shortcut(norm_query)
        if matched is not None:
            _, lnk_path = matched
            self._launch_target(str(lnk_path))
            return OSActionResult(
                ok=True,
                message=f"Opened {lnk_path.stem}",
                data={"app": lnk_path.stem, "target": str(lnk_path), "source": "shortcut"},
            )

        # 4. Safe PATH executable fallback for single-token names (no shell=True)
        token = norm_query.replace(" ", "")
        if _SAFE_EXE_TOKEN_RE.match(token):
            found = self._which_fn(f"{token}.exe") or self._which_fn(token)
            if found:
                self._popen_fn([found])
                return OSActionResult(
                    ok=True,
                    message=f"Opened {raw_name}",
                    data={"app": raw_name, "target": found, "source": "path"},
                )

        return OSActionResult(ok=False, message=f"Application not found: {raw_name}")

    def _web_search(self, *, query: str, engine: str = "google") -> OSActionResult:
        cleaned_query = query.strip()
        if not cleaned_query:
            return OSActionResult(ok=False, message="Search query is required")

        norm_engine = engine.strip().lower()
        encoded = urllib.parse.quote_plus(cleaned_query)
        if norm_engine in {"youtube", "yt"}:
            resolved_engine = "youtube"
            url = f"https://www.youtube.com/results?search_query={encoded}"
        else:
            resolved_engine = "google"
            url = f"https://www.google.com/search?q={encoded}"

        self._webbrowser_open_fn(url)
        return OSActionResult(
            ok=True,
            message=f"Searching {resolved_engine} for '{cleaned_query}'",
            data={"engine": resolved_engine, "query": cleaned_query, "url": url},
        )

    def _match_windows(self, windows: Sequence[WindowInfo], app_name: str) -> list[WindowInfo]:
        norm_query = normalize_app_name(app_name)
        if not norm_query:
            return []

        exact: list[WindowInfo] = []
        prefix: list[WindowInfo] = []
        substring: list[WindowInfo] = []

        for win in windows:
            proc_lower = win.process_name.strip().lower()
            proc_stem = proc_lower[:-4] if proc_lower.endswith(".exe") else proc_lower
            norm_proc = normalize_app_name(proc_stem)
            norm_title = normalize_app_name(win.title)

            if norm_query in {norm_proc, norm_title}:
                exact.append(win)
            elif (norm_proc and norm_proc.startswith(norm_query)) or (
                norm_title and norm_title.startswith(norm_query)
            ):
                prefix.append(win)
            elif (norm_proc and norm_query in norm_proc) or (
                norm_title and norm_query in norm_title
            ):
                substring.append(win)

        return exact or prefix or substring

    def _focus_window(self, app_name: str) -> OSActionResult:
        if not app_name.strip():
            return OSActionResult(ok=False, message="App name is required to focus window")
        return self._window_action(action="focus", app_name=app_name)

    def _dispatch_hotkey_chord(
        self,
        modifier_vk: int,
        key_vk: int,
        *,
        key_extended: bool = False,
    ) -> bool:
        send_fn = self._resolve_send_input()
        if send_fn is None:
            return False
        inputs = build_hotkey_chord_inputs(modifier_vk, key_vk, key_extended=key_extended)
        sent = int(send_fn(len(inputs), inputs, ctypes.sizeof(INPUT)))
        return sent == len(inputs)

    def _window_action(self, *, action: str, app_name: str = "") -> OSActionResult:
        norm_action = action.strip().lower()
        if norm_action not in ALLOWED_WINDOW_ACTIONS:
            return OSActionResult(ok=False, message=f"Unsupported window action: {action}")

        if norm_action == "minimize_all":
            ok = self._dispatch_hotkey_chord(VK_LWIN, VK_D, key_extended=False)
            return OSActionResult(
                ok=ok,
                message="Minimized all windows" if ok else "Failed to send Win+D shortcut",
                data={"action": norm_action},
            )

        if norm_action in {"snap_left", "snap_right"}:
            if app_name.strip():
                focus_res = self._window_action(action="focus", app_name=app_name)
                if not focus_res.ok:
                    return focus_res
            key_vk = VK_LEFT if norm_action == "snap_left" else VK_RIGHT
            ok = self._dispatch_hotkey_chord(VK_LWIN, key_vk, key_extended=True)
            return OSActionResult(
                ok=ok,
                message=(
                    f"Snapped window ({norm_action})"
                    if ok
                    else f"Failed to send {norm_action} shortcut"
                ),
                data={"action": norm_action, "app_name": app_name.strip()},
            )

        backend = self._resolve_window_backend()
        if backend is None:
            return OSActionResult(ok=False, message="Window management backend unavailable")

        cleaned_app = app_name.strip()
        target_hwnd = 0
        target_label = "active window"

        if cleaned_app:
            matches = self._match_windows(backend.list_visible_windows(), cleaned_app)
            if not matches:
                return OSActionResult(
                    ok=False,
                    message=f"No visible window found for {cleaned_app}",
                )
            target_win = matches[0]
            target_hwnd = target_win.hwnd
            target_label = target_win.title or target_win.process_name or cleaned_app
        else:
            if norm_action == "focus":
                return OSActionResult(ok=False, message="App name is required to focus window")
            target_hwnd = backend.get_foreground_window()
            if not target_hwnd:
                return OSActionResult(ok=False, message="No active foreground window found")

        if norm_action == "focus":
            backend.show_window(target_hwnd, SW_RESTORE)
            focused = backend.set_foreground(target_hwnd)
            return OSActionResult(
                ok=focused,
                message=(
                    f"Focused {target_label}"
                    if focused
                    else f"Could not bring {target_label} to foreground"
                ),
                data={"action": norm_action, "hwnd": target_hwnd, "target": target_label},
            )

        if norm_action == "minimize":
            backend.show_window(target_hwnd, SW_MINIMIZE)
            return OSActionResult(
                ok=True,
                message=f"Minimized {target_label}",
                data={"action": norm_action, "hwnd": target_hwnd, "target": target_label},
            )

        if norm_action == "maximize":
            backend.show_window(target_hwnd, SW_MAXIMIZE)
            return OSActionResult(
                ok=True,
                message=f"Maximized {target_label}",
                data={"action": norm_action, "hwnd": target_hwnd, "target": target_label},
            )

        return OSActionResult(ok=False, message=f"Unsupported window action: {action}")

    def _is_protected_query(self, raw_app_name: str) -> bool:
        lowered = raw_app_name.strip().lower()
        if lowered in PROTECTED_PROCESSES or lowered in _PROTECTED_STEMS:
            return True
        norm = normalize_app_name(raw_app_name)
        if norm in _PROTECTED_STEMS:
            return True
        if norm.endswith(" exe") and norm[:-4].strip() in _PROTECTED_STEMS:
            return True
        # Map Spanish alias for Windows Explorer as well
        return DIRECT_APP_ALIASES.get(norm) in PROTECTED_PROCESSES

    def _close_app(self, app_name: str) -> OSActionResult:
        cleaned = app_name.strip()
        if not cleaned:
            return OSActionResult(ok=False, message="App name is required to close")

        if self._is_protected_query(cleaned):
            return OSActionResult(
                ok=False,
                message=f"Refused to close protected system process: {cleaned}",
                data={"protected": True, "app_name": cleaned},
            )

        backend = self._resolve_window_backend()
        if backend is None:
            return OSActionResult(ok=False, message="Window management backend unavailable")

        matches = self._match_windows(backend.list_visible_windows(), cleaned)
        if not matches:
            return OSActionResult(ok=False, message=f"No open window found for {cleaned}")

        safe_matches = [
            win for win in matches if win.process_name.strip().lower() not in PROTECTED_PROCESSES
        ]
        if not safe_matches:
            blocked_proc = matches[0].process_name or cleaned
            return OSActionResult(
                ok=False,
                message=f"Refused to close protected system process: {blocked_proc}",
                data={"protected": True, "process": blocked_proc},
            )

        closed_hwnds: list[int] = []
        for win in safe_matches:
            if backend.post_close(win.hwnd):
                closed_hwnds.append(win.hwnd)

        if not closed_hwnds:
            return OSActionResult(ok=False, message=f"Failed to send close signal to {cleaned}")

        return OSActionResult(
            ok=True,
            message=f"Closed {cleaned}",
            data={"app_name": cleaned, "closed_hwnds": closed_hwnds, "count": len(closed_hwnds)},
        )

    def _parse_wmi_output(self, result: Any) -> tuple[bool, str]:
        if hasattr(result, "returncode") and hasattr(result, "stdout"):
            ok = int(result.returncode) == 0
            return (ok, str(result.stdout or "").strip())
        if isinstance(result, str):
            return (True, result.strip())
        if isinstance(result, int):
            return (True, str(result))
        return (False, "")

    def _set_brightness(
        self,
        *,
        level_percent: Any = None,
        delta_percent: Any = None,
    ) -> OSActionResult:
        if level_percent is None and delta_percent is None:
            return OSActionResult(
                ok=False,
                message="Either level_percent or delta_percent must be provided",
            )

        if level_percent is not None:
            if isinstance(level_percent, bool):
                return OSActionResult(ok=False, message="Invalid brightness level")
            try:
                target = max(0, min(100, int(round(float(level_percent)))))
            except (TypeError, ValueError):
                return OSActionResult(ok=False, message="Invalid brightness level")
        else:
            if isinstance(delta_percent, bool):
                return OSActionResult(ok=False, message="Invalid brightness delta")
            try:
                delta = int(round(float(delta_percent)))
            except (TypeError, ValueError):
                return OSActionResult(ok=False, message="Invalid brightness delta")

            get_cmd = [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "(Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightness "
                "| Select-Object -First 1 -ExpandProperty CurrentBrightness)",
            ]
            try:
                get_res = self._wmi_runner_fn(get_cmd, WMI_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                return OSActionResult(ok=False, message="Timed out reading display brightness")
            except Exception as exc:  # noqa: BLE001
                return OSActionResult(ok=False, message=f"Failed reading brightness: {exc}")

            ok, stdout = self._parse_wmi_output(get_res)
            if not ok or not stdout:
                return OSActionResult(
                    ok=False,
                    message="Brightness control is not supported on this display",
                )
            try:
                current = max(0, min(100, int(float(stdout.splitlines()[0].strip()))))
            except (TypeError, ValueError, IndexError):
                return OSActionResult(
                    ok=False,
                    message="Could not parse current display brightness",
                )
            target = max(0, min(100, current + delta))

        # Strict integer clamp guarantees zero command injection in PowerShell invocation.
        safe_level = max(0, min(100, int(target)))
        set_cmd = [
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            "Get-CimInstance -Namespace root/WMI -ClassName WmiMonitorBrightnessMethods "
            f"| Invoke-CimMethod -MethodName WmiSetBrightness "
            f"-Arguments @{{Timeout=1; Brightness={safe_level}}}",
        ]
        try:
            set_res = self._wmi_runner_fn(set_cmd, WMI_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            return OSActionResult(ok=False, message="Timed out setting display brightness")
        except Exception as exc:  # noqa: BLE001
            return OSActionResult(ok=False, message=f"Failed setting brightness: {exc}")

        ok, _ = self._parse_wmi_output(set_res)
        if not ok:
            return OSActionResult(
                ok=False,
                message="Brightness control is not supported on this display",
            )

        return OSActionResult(
            ok=True,
            message=f"Brightness set to {safe_level}%",
            data={"level_percent": safe_level},
        )

    def _dictate_text(self, text: str) -> OSActionResult:
        if not text:
            return OSActionResult(ok=False, message="Text to dictate must not be empty")

        truncated = len(text) > MAX_DICTATE_CHARS
        safe_text = text[:MAX_DICTATE_CHARS]

        send_fn = self._resolve_send_input()
        if send_fn is None:
            return OSActionResult(ok=False, message="SendInput unavailable for dictation")

        inputs = build_unicode_text_inputs(safe_text)
        expected = len(inputs)
        if expected == 0:
            return OSActionResult(ok=False, message="Text to dictate must not be empty")

        sent = int(send_fn(expected, inputs, ctypes.sizeof(INPUT)))
        if sent != expected:
            return OSActionResult(
                ok=False,
                message=f"Dictation partially blocked ({sent}/{expected} input events sent)",
                data={"sent": sent, "expected": expected},
            )

        return OSActionResult(
            ok=True,
            message=f"Dictated {len(safe_text)} characters",
            data={"length": len(safe_text), "truncated": truncated},
        )

    def _set_timer(self, *, seconds: Any, label: str = "") -> OSActionResult:
        if seconds is None or isinstance(seconds, bool):
            return OSActionResult(ok=False, message="Timer seconds must be a number")
        try:
            numeric = float(seconds)
        except (TypeError, ValueError):
            return OSActionResult(ok=False, message="Timer seconds must be a number")

        if numeric < MIN_TIMER_SECONDS or numeric > MAX_TIMER_SECONDS:
            return OSActionResult(
                ok=False,
                message=(
                    f"Timer duration must be between {MIN_TIMER_SECONDS} "
                    f"and {MAX_TIMER_SECONDS} seconds"
                ),
            )

        clean_label = label.strip()
        timer_holder: list[Any] = []

        def _on_fire() -> None:
            with self._timers_lock:
                if timer_holder:
                    self._active_timers.discard(timer_holder[0])
            try:
                self._chime_fn()
            except Exception:
                logger.debug("Timer chime failed safely.", exc_info=True)
            if self._on_timer_finished is not None:
                try:
                    self._on_timer_finished(clean_label)
                except Exception:
                    logger.warning("on_timer_finished callback failed.", exc_info=True)

        timer = self._timer_factory(numeric, _on_fire)
        timer_holder.append(timer)
        with self._timers_lock:
            self._active_timers.add(timer)
        timer.start()

        seconds_display = int(numeric) if numeric.is_integer() else numeric
        msg = (
            f"Timer set for {seconds_display}s ({clean_label})"
            if clean_label
            else f"Timer set for {seconds_display}s"
        )
        return OSActionResult(
            ok=True,
            message=msg,
            data={"seconds": seconds_display, "label": clean_label},
        )

    def _system_power(self, action: str) -> OSActionResult:
        norm_action = action.strip().lower()
        if norm_action not in ALLOWED_POWER_ACTIONS:
            return OSActionResult(ok=False, message=f"Unsupported power action: {action}")

        if norm_action == "lock":
            backend = self._resolve_power_backend()
            if backend is None:
                return OSActionResult(ok=False, message="Power backend unavailable")
            ok = backend.lock_workstation()
            return OSActionResult(
                ok=ok,
                message="Workstation locked" if ok else "Failed to lock workstation",
                data={"action": norm_action},
            )

        if norm_action == "sleep":
            backend = self._resolve_power_backend()
            if backend is None:
                return OSActionResult(ok=False, message="Power backend unavailable")
            ok = backend.suspend_system()
            return OSActionResult(
                ok=ok,
                message="System entering sleep" if ok else "Failed to suspend system",
                data={"action": norm_action},
            )

        if norm_action == "shutdown":
            self._popen_fn(["shutdown", "/s", "/t", "5"])
            return OSActionResult(
                ok=True,
                message="System shutdown scheduled in 5 seconds",
                data={"action": norm_action, "delay_seconds": 5},
            )

        if norm_action == "restart":
            self._popen_fn(["shutdown", "/r", "/t", "5"])
            return OSActionResult(
                ok=True,
                message="System restart scheduled in 5 seconds",
                data={"action": norm_action, "delay_seconds": 5},
            )

        return OSActionResult(ok=False, message=f"Unsupported power action: {action}")

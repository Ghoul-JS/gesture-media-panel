"""Win32 global Push-to-Talk hotkey listener implementing HotkeyListenerPort."""

from __future__ import annotations

import ctypes
import logging
import sys
import threading
import time
from collections.abc import Callable
from typing import Any, Protocol

logger = logging.getLogger(__name__)

# Pointer-sized integers for x64/x86 Windows compatibility.
ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32
LONG_PTR = ctypes.c_int64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_int32

MOD_ALT: int = 0x0001
MOD_CONTROL: int = 0x0002
MOD_SHIFT: int = 0x0004
MOD_WIN: int = 0x0008
MOD_NOREPEAT: int = 0x4000

WM_QUIT: int = 0x0012
WM_HOTKEY: int = 0x0312
PM_NOREMOVE: int = 0x0000

DEFAULT_HOTKEY_ID: int = 1
DEFAULT_DEBOUNCE_MS: float = 250.0

_MODIFIER_MAP: dict[str, int] = {
    "alt": MOD_ALT,
    "ctrl": MOD_CONTROL,
    "control": MOD_CONTROL,
    "shift": MOD_SHIFT,
    "win": MOD_WIN,
    "super": MOD_WIN,
    "meta": MOD_WIN,
}

_NAMED_VK_MAP: dict[str, int] = {
    "backspace": 0x08,
    "tab": 0x09,
    "enter": 0x0D,
    "return": 0x0D,
    "esc": 0x1B,
    "escape": 0x1B,
    "space": 0x20,
    "pageup": 0x21,
    "pagedown": 0x22,
    "end": 0x23,
    "home": 0x24,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "insert": 0x2D,
    "delete": 0x2E,
    **{chr(code): code for code in range(0x30, 0x3A)},  # 0-9
    **{chr(code).lower(): code for code in range(0x41, 0x5B)},  # a-z
    **{f"f{n}": 0x6F + n for n in range(1, 13)},  # f1-f12 (0x70-0x7B)
}


class POINT(ctypes.Structure):
    """Portable Win32 POINT layout."""

    _fields_ = [
        ("x", ctypes.c_long),
        ("y", ctypes.c_long),
    ]


class MSG(ctypes.Structure):
    """Portable Win32 MSG layout (48 bytes on x64 Windows)."""

    _fields_ = [
        ("hwnd", ctypes.c_void_p),
        ("message", ctypes.c_uint32),
        ("wParam", ULONG_PTR),
        ("lParam", LONG_PTR),
        ("time", ctypes.c_uint32),
        ("pt", POINT),
    ]


def parse_hotkey_spec(spec: str) -> tuple[int, int]:
    """Parse a hotkey spec like ``'ctrl+alt+space'`` into Win32 ``(modifiers, vk_code)``.

    Includes ``MOD_NOREPEAT`` in the returned modifier bitmask. Raises ``ValueError``
    when the specification is empty, malformed, missing a modifier/key, or uses
    unknown tokens.
    """
    if not isinstance(spec, str) or not spec.strip():
        raise ValueError("Hotkey spec must be a non-empty string")

    raw_parts = spec.split("+")
    modifiers = 0
    vk_code: int | None = None

    for raw_part in raw_parts:
        token = raw_part.strip().lower()
        if not token:
            raise ValueError(f"Invalid empty token in hotkey spec: {spec!r}")
        if token in _MODIFIER_MAP:
            modifiers |= _MODIFIER_MAP[token]
            continue
        if token in _NAMED_VK_MAP:
            if vk_code is not None:
                raise ValueError(f"Hotkey spec must contain exactly one primary key: {spec!r}")
            vk_code = _NAMED_VK_MAP[token]
            continue
        raise ValueError(f"Unknown hotkey token {token!r} in spec {spec!r}")

    if modifiers == 0:
        raise ValueError(f"Hotkey spec must include at least one modifier: {spec!r}")
    if vk_code is None:
        raise ValueError(f"Hotkey spec must include a primary key: {spec!r}")

    return (modifiers | MOD_NOREPEAT, vk_code)


class _Win32HotkeyApi(Protocol):
    """Minimal injectable Win32 user32 subset for deterministic unit testing."""

    def register_hotkey(self, hotkey_id: int, modifiers: int, vk_code: int) -> int: ...
    def unregister_hotkey(self, hotkey_id: int) -> int: ...
    def peek_message(self, msg_ptr: Any) -> int: ...
    def get_message(self, msg_ptr: Any) -> int: ...
    def post_quit(self, thread_id: int) -> int: ...
    def get_last_error(self) -> int: ...


class _RealWin32HotkeyApi:
    """Direct ctypes user32 bindings with strict argtypes/restypes."""

    def __init__(self) -> None:
        win_dll_cls = getattr(ctypes, "WinDLL", None)
        if win_dll_cls is None:
            raise RuntimeError("ctypes.WinDLL is unavailable on this platform")
        user32 = win_dll_cls("user32", use_last_error=True)

        self._register = user32.RegisterHotKey
        self._register.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.c_uint, ctypes.c_uint)
        self._register.restype = ctypes.c_int

        self._unregister = user32.UnregisterHotKey
        self._unregister.argtypes = (ctypes.c_void_p, ctypes.c_int)
        self._unregister.restype = ctypes.c_int

        self._peek_message = user32.PeekMessageW
        self._peek_message.argtypes = (
            ctypes.POINTER(MSG),
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_uint,
            ctypes.c_uint,
        )
        self._peek_message.restype = ctypes.c_int

        self._get_message = user32.GetMessageW
        self._get_message.argtypes = (
            ctypes.POINTER(MSG),
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_uint,
        )
        self._get_message.restype = ctypes.c_int

        self._post_thread_message = user32.PostThreadMessageW
        self._post_thread_message.argtypes = (
            ctypes.c_uint32,
            ctypes.c_uint,
            ULONG_PTR,
            LONG_PTR,
        )
        self._post_thread_message.restype = ctypes.c_int

    def register_hotkey(self, hotkey_id: int, modifiers: int, vk_code: int) -> int:
        ctypes.set_last_error(0)
        return int(self._register(None, hotkey_id, modifiers, vk_code))

    def unregister_hotkey(self, hotkey_id: int) -> int:
        return int(self._unregister(None, hotkey_id))

    def peek_message(self, msg_ptr: Any) -> int:
        return int(self._peek_message(msg_ptr, None, 0, 0, PM_NOREMOVE))

    def get_message(self, msg_ptr: Any) -> int:
        return int(self._get_message(msg_ptr, None, 0, 0))

    def post_quit(self, thread_id: int) -> int:
        return int(self._post_thread_message(thread_id, WM_QUIT, 0, 0))

    def get_last_error(self) -> int:
        return int(ctypes.get_last_error())


class NullHotkeyListener:
    """No-op fallback HotkeyListenerPort for non-Windows or disabled environments."""

    @property
    def is_running(self) -> bool:
        return False

    def start(self, hotkey: str, on_trigger: Callable[[], None]) -> None:
        _ = (hotkey, on_trigger)

    def stop(self) -> None:
        return None

    def update_hotkey(self, hotkey: str) -> None:
        _ = hotkey


class Win32HotkeyListener:
    """Global Win32 RegisterHotKey listener running on a dedicated message-pump thread."""

    def __init__(
        self,
        *,
        hotkey_id: int = DEFAULT_HOTKEY_ID,
        debounce_ms: float = DEFAULT_DEBOUNCE_MS,
        win32_api: _Win32HotkeyApi | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._hotkey_id = int(hotkey_id)
        self._debounce_s = max(0.0, float(debounce_ms) / 1000.0)
        self._injected_api = win32_api
        self._api: _Win32HotkeyApi | None = win32_api
        self._clock: Callable[[], float] = clock or time.monotonic

        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._thread_id: int | None = None
        self._running = False
        self._hotkey: str | None = None
        self._on_trigger: Callable[[], None] | None = None

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._running and self._thread is not None and self._thread.is_alive()

    def _resolve_api(self) -> _Win32HotkeyApi | None:
        if self._api is not None:
            return self._api
        if sys.platform != "win32":
            return None
        try:
            self._api = _RealWin32HotkeyApi()
        except Exception:
            logger.warning("Win32 user32 hotkey API unavailable.", exc_info=True)
            return None
        return self._api

    def start(self, hotkey: str, on_trigger: Callable[[], None]) -> None:
        modifiers, vk_code = parse_hotkey_spec(hotkey)
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                self.stop()

            self._hotkey = hotkey
            self._on_trigger = on_trigger

            api = self._resolve_api()
            if api is None:
                logger.warning(
                    "Win32HotkeyListener unavailable on platform %s; hotkey %r not registered.",
                    sys.platform,
                    hotkey,
                )
                return

            ready_event = threading.Event()
            thread = threading.Thread(
                target=self._message_loop,
                args=(api, hotkey, modifiers, vk_code, on_trigger, ready_event),
                name="Win32HotkeyListener",
                daemon=True,
            )
            self._thread = thread
            thread.start()

        ready_event.wait(timeout=2.0)

    def _message_loop(
        self,
        api: _Win32HotkeyApi,
        hotkey: str,
        modifiers: int,
        vk_code: int,
        on_trigger: Callable[[], None],
        ready_event: threading.Event,
    ) -> None:
        registered = False
        last_trigger_s = float("-inf")
        msg = MSG()

        try:
            thread_id = threading.get_native_id()
            # Ensure this thread owns a Win32 message queue before RegisterHotKey/PostThreadMessage.
            api.peek_message(ctypes.byref(msg))

            if api.register_hotkey(self._hotkey_id, modifiers, vk_code) == 0:
                err = api.get_last_error()
                logger.warning(
                    "Failed to register global hotkey %r (modifiers=0x%X, vk=0x%X, winerr=%d). "
                    "It may already be claimed by another application.",
                    hotkey,
                    modifiers,
                    vk_code,
                    err,
                )
                ready_event.set()
                return

            registered = True
            with self._lock:
                self._thread_id = thread_id
                self._running = True
            logger.info(
                "Registered global hotkey %r (modifiers=0x%X, vk=0x%X).",
                hotkey,
                modifiers,
                vk_code,
            )
            ready_event.set()

            while True:
                result = api.get_message(ctypes.byref(msg))
                if result <= 0:
                    break
                if msg.message == WM_HOTKEY and int(msg.wParam) == self._hotkey_id:
                    now = self._clock()
                    if (now - last_trigger_s) >= self._debounce_s:
                        last_trigger_s = now
                        try:
                            on_trigger()
                        except Exception:
                            logger.exception("Error inside global hotkey callback for %r.", hotkey)
        except Exception:
            logger.warning("Win32HotkeyListener loop terminated with error.", exc_info=True)
            ready_event.set()
        finally:
            if registered:
                try:
                    api.unregister_hotkey(self._hotkey_id)
                except Exception:
                    logger.debug("UnregisterHotKey failed during shutdown.", exc_info=True)
            with self._lock:
                self._running = False
                self._thread_id = None

    def stop(self) -> None:
        with self._lock:
            thread = self._thread
            thread_id = self._thread_id
            api = self._api

        if thread is not None and thread.is_alive():
            if api is not None and thread_id is not None:
                try:
                    api.post_quit(thread_id)
                except Exception:
                    logger.debug("PostThreadMessageW(WM_QUIT) failed.", exc_info=True)
            thread.join(timeout=2.0)

        with self._lock:
            self._running = False
            self._thread = None
            self._thread_id = None

    def update_hotkey(self, hotkey: str) -> None:
        # Validate eagerly even if listener is not currently started.
        parse_hotkey_spec(hotkey)
        with self._lock:
            was_running = self.is_running
            callback = self._on_trigger
            self._hotkey = hotkey

        if was_running and callback is not None:
            self.stop()
            self.start(hotkey, callback)


def create_hotkey_listener(
    *,
    hotkey_id: int = DEFAULT_HOTKEY_ID,
    debounce_ms: float = DEFAULT_DEBOUNCE_MS,
    win32_api: _Win32HotkeyApi | None = None,
) -> Win32HotkeyListener | NullHotkeyListener:
    """Create a ``Win32HotkeyListener`` on Windows/injected API, else ``NullHotkeyListener``."""
    if win32_api is not None or sys.platform == "win32":
        return Win32HotkeyListener(
            hotkey_id=hotkey_id,
            debounce_ms=debounce_ms,
            win32_api=win32_api,
        )
    return NullHotkeyListener()

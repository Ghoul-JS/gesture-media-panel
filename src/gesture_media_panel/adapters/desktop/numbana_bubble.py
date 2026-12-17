"""Numbana Floating Desktop Bubble (PySide6) + pure visual/layout helpers and REST client."""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import math
import sys
import threading
import time
import urllib.request
import webbrowser
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from urllib.parse import urlparse

from gesture_media_panel.adapters.desktop.icon_gen import ensure_numbana_ico

logger = logging.getLogger(__name__)

VALID_MODES: frozenset[str] = frozenset({"gestures", "voice", "both", "paused"})
VALID_CONFIRM_DECISIONS: frozenset[str] = frozenset({"confirm", "cancel"})

DEFAULT_BASE_URL: str = "http://127.0.0.1:8765"
DEFAULT_TIMEOUT_S: float = 1.5
DEFAULT_POLL_INTERVAL_S: float = 0.35
UPDATE_POLL_INTERVAL_S: float = 30.0
UPDATE_PENDING_RETRY_S: float = 5.0
ORB_SIZE_PX: int = 64
ORB_MARGIN_PX: int = 28
DRAG_THRESHOLD_PX: int = 6
POPOVER_WIDTH_PX: int = 320

_PRESET_AUDIO_TARGETS: tuple[tuple[str, str], ...] = (
    ("master", "Master"),
    ("opera.exe", "Opera"),
    ("spotify.exe", "Spotify"),
)


def _extract_mode(status: Mapping[str, Any]) -> str:
    raw_mode = status.get("mode")
    if isinstance(raw_mode, str) and raw_mode.strip():
        return raw_mode.strip().lower()

    camera_enabled = status.get("camera_enabled")
    voice = status.get("voice")
    voice_enabled: bool | None = None
    if isinstance(voice, Mapping) and "enabled" in voice:
        voice_enabled = bool(voice.get("enabled"))
    elif "voice_enabled" in status:
        voice_enabled = bool(status.get("voice_enabled"))

    if camera_enabled is not None and voice_enabled is not None:
        if camera_enabled and voice_enabled:
            return "both"
        if camera_enabled:
            return "gestures"
        if voice_enabled:
            return "voice"
        return "paused"
    return ""


def resolve_orb_visual(status: Mapping[str, Any]) -> tuple[str, str, bool]:
    """Map live backend status to (ring_hex_color, short_label, should_pulse).

    Pure function: safe to call in headless tests without any GUI or Qt dependency.
    """
    voice = status.get("voice") if isinstance(status.get("voice"), Mapping) else {}
    voice_state = str(
        voice.get("state") or status.get("voice_state") or status.get("state") or ""
    ).strip().upper()
    fsm_state = str(status.get("fsm_state") or status.get("state") or "").strip().upper()
    mode = str(status.get("mode") or "").strip().lower()
    health = str(status.get("health") or "").strip().upper()
    pending_confirmation = voice.get("pending_confirmation") or status.get("pending_confirmation")

    # Highest priority: live interactive voice states & pending confirmation
    if voice_state == "CAPTURING":
        return ("#a855f7", "Escuchando", True)
    if voice_state == "SPEAKING":
        return ("#a855f7", "Hablando", True)
    if voice_state == "AWAITING_CONFIRMATION" or bool(pending_confirmation):
        return ("#f59e0b", "Confirmar", True)
    if voice_state in ("TRANSCRIBING", "THINKING", "EXECUTING"):
        return ("#a855f7", "Procesando", True)

    # Explicit paused mode overrides passive gesture/wake states
    if mode == "paused":
        return ("#64748b", "Pausado", False)

    # Active hand-gesture states
    if fsm_state == "ACTIVE_SEEK":
        return ("#a855f7", "Scrubbing", True)
    if fsm_state == "ACTIVE_VOLUME":
        return ("#06b6d4", "Volumen", True)
    if fsm_state == "ARMED":
        return ("#22c55e", "Gesto armado", False)

    # Passive wake-word listening
    if voice_state == "LISTENING_WAKE":
        return ("#10b981", "Di Numbana", False)

    # Fallback paused detection when explicit `mode` is omitted
    if (
        not mode
        and (health == "PAUSED" or fsm_state == "DISABLED")
        and voice_state in ("", "OFF", "IDLE")
    ):
        return ("#64748b", "Pausado", False)

    return ("#3b82f6", "Listo", False)


def compute_popover_position(
    orb_rect: tuple[int, int, int, int],
    pop_size: tuple[int, int],
    screen_rect: tuple[int, int, int, int],
    gap: int = 12,
) -> tuple[int, int]:
    """Place the popover cleanly beside the orb and strictly clamped inside screen_rect.

    All rects use ``(x, y, width, height)`` coordinates; ``pop_size`` is ``(width, height)``.
    """
    ox, oy, ow, oh = (int(v) for v in orb_rect)
    pw, ph = (max(0, int(v)) for v in pop_size)
    sx, sy, sw, sh = (int(v) for v in screen_rect)
    spacing = max(0, int(gap))

    screen_right = sx + sw
    screen_bottom = sy + sh

    orb_cx = ox + ow / 2.0
    orb_cy = oy + oh / 2.0
    scr_cx = sx + sw / 2.0
    scr_cy = sy + sh / 2.0

    left_x = ox - spacing - pw
    right_x = ox + ow + spacing

    if orb_cx >= scr_cx:
        # Orb is on the right half: prefer placing popover to its left
        if left_x >= sx:
            x = left_x
        elif right_x + pw <= screen_right:
            x = right_x
        else:
            x = left_x
    else:
        # Orb is on the left half: prefer placing popover to its right
        if right_x + pw <= screen_right:
            x = right_x
        elif left_x >= sx:
            x = left_x
        else:
            x = right_x

    # Vertically align bottom-to-bottom in lower half, top-to-top in upper half
    y = oy + oh - ph if orb_cy >= scr_cy else oy

    # Clamp strictly within screen_rect so the popover never clips off-screen
    x = sx if sw <= pw else max(sx, min(x, screen_right - pw))
    y = sy if sh <= ph else max(sy, min(y, screen_bottom - ph))

    return (int(x), int(y))


def _normalize_base_url(base_url: str) -> tuple[str, str]:
    cleaned = base_url.strip().rstrip("/")
    if not cleaned:
        cleaned = DEFAULT_BASE_URL
    parsed = urlparse(cleaned)
    if not parsed.scheme or not parsed.netloc:
        raise ValueError(f"Invalid base_url: {base_url!r}")
    origin = f"{parsed.scheme.lower()}://{parsed.netloc}"
    return cleaned, origin


class BubbleApiClient:
    """Stdlib urllib.request HTTP client for the local Numbana FastAPI server."""

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        *,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        opener: Any | None = None,
    ) -> None:
        self._base_url, self._origin = _normalize_base_url(base_url)
        self._timeout_s = max(0.1, float(timeout_s))
        self._last_muted = False
        if opener is None:
            self._open: Callable[..., Any] = urllib.request.urlopen
        elif callable(opener):
            self._open = opener
        elif hasattr(opener, "open") and callable(opener.open):
            self._open = opener.open
        else:
            raise TypeError("opener must be callable or expose an .open(req, timeout=...) method")

    @property
    def base_url(self) -> str:
        return self._base_url

    @property
    def origin(self) -> str:
        return self._origin

    def _request_json(
        self,
        method: str,
        path: str,
        payload: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = f"{self._base_url}{path}"
        headers: dict[str, str] = {
            "Origin": self._origin,
            "Accept": "application/json",
        }
        data: bytes | None = None
        if payload is not None:
            data = json.dumps(dict(payload)).encode("utf-8")
            headers["Content-Type"] = "application/json"
        elif method.upper() in ("POST", "PUT", "PATCH"):
            data = b"{}"
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(
            url,
            data=data,
            headers=headers,
            method=method.upper(),
        )
        with self._open(req, timeout=self._timeout_s) as resp:
            raw = resp.read()
        if not raw:
            return {}
        decoded = json.loads(raw.decode("utf-8"))
        return decoded if isinstance(decoded, dict) else {"data": decoded}

    def fetch_state(self) -> dict[str, Any]:
        """Read /api/status, /api/voice/status, and /api/audio/sessions into one state dict."""
        try:
            status = self._request_json("GET", "/api/status")
        except Exception as exc:  # noqa: BLE001
            return {
                "connected": False,
                "error": str(exc),
            }

        voice: dict[str, Any] = (
            dict(status["voice"]) if isinstance(status.get("voice"), Mapping) else {}
        )
        with contextlib.suppress(Exception):
            voice_resp = self._request_json("GET", "/api/voice/status")
            if isinstance(voice_resp, dict):
                voice.update(voice_resp)

        sessions_payload: dict[str, Any] = {}
        with contextlib.suppress(Exception):
            sessions_resp = self._request_json("GET", "/api/audio/sessions")
            if isinstance(sessions_resp, dict):
                sessions_payload = sessions_resp

        merged: dict[str, Any] = dict(status)
        merged["voice"] = voice
        if sessions_payload:
            merged["audio_sessions_info"] = sessions_payload
            raw_sessions = sessions_payload.get("sessions")
            if isinstance(raw_sessions, list):
                merged["audio_sessions"] = raw_sessions
        elif isinstance(merged.get("audio"), Mapping):
            avail = merged["audio"].get("available_sessions")
            if isinstance(avail, list):
                merged["audio_sessions"] = avail

        if not merged.get("mode"):
            inferred = _extract_mode(merged)
            if inferred:
                merged["mode"] = inferred

        if isinstance(merged.get("audio"), Mapping) and "muted" in merged["audio"]:
            self._last_muted = bool(merged["audio"]["muted"])

        merged["connected"] = True
        return merged

    def set_mode(self, mode: str) -> dict[str, Any]:
        """Switch Numbana operating mode via POST /api/mode."""
        cleaned = str(mode).strip().lower()
        if cleaned not in VALID_MODES:
            raise ValueError(f"Unsupported mode {mode!r}; expected one of {sorted(VALID_MODES)}")
        return self._request_json("POST", "/api/mode", {"mode": cleaned})

    def trigger_listen(self) -> dict[str, Any]:
        """Trigger push-to-talk listening via POST /api/voice/listen."""
        return self._request_json("POST", "/api/voice/listen", {})

    def resolve_confirmation(self, decision: str) -> dict[str, Any]:
        """Confirm or cancel a pending voice action via POST /api/voice/confirm."""
        cleaned = str(decision).strip().lower()
        if cleaned not in VALID_CONFIRM_DECISIONS:
            raise ValueError(
                f"Unsupported decision {decision!r}; expected 'confirm' or 'cancel'"
            )
        return self._request_json("POST", "/api/voice/confirm", {"decision": cleaned})

    def set_volume(
        self,
        level_percent: int | float,
        target_app: str | None = None,
    ) -> dict[str, Any]:
        """Set target volume percentage (0..100) via POST /api/audio/volume."""
        clamped = max(0, min(100, int(round(float(level_percent)))))
        body: dict[str, Any] = {"level_percent": clamped}
        if target_app is not None and str(target_app).strip():
            body["target_app"] = str(target_app).strip()
        return self._request_json("POST", "/api/audio/volume", body)

    def toggle_mute(
        self,
        *,
        muted: bool | None = None,
        target_app: str | None = None,
    ) -> dict[str, Any]:
        """Toggle mute via POST /api/audio/volume using the 'muted' boolean field."""
        next_muted = (not self._last_muted) if muted is None else bool(muted)
        body: dict[str, Any] = {"muted": next_muted}
        if target_app is not None and str(target_app).strip():
            body["target_app"] = str(target_app).strip()
        resp = self._request_json("POST", "/api/audio/volume", body)
        self._last_muted = bool(resp.get("muted", next_muted))
        return resp

    def set_target_app(self, target_app: str) -> dict[str, Any]:
        """Select audio target application via PUT /api/config."""
        cleaned = str(target_app).strip()
        if not cleaned:
            raise ValueError("target_app must be a non-empty string")
        return self._request_json("PUT", "/api/config", {"volume": {"target_app": cleaned}})

    def set_hands_free(self, enabled: bool) -> bool:
        """Toggle continuous hands-free 'Numbana' wake-word listening via PUT /api/config."""
        want_enabled = bool(enabled)
        voice_patch: dict[str, Any] = (
            {
                "enabled": True,
                "wake_word_enabled": True,
                "wake_word_mode": "numbana",
            }
            if want_enabled
            else {"wake_word_enabled": False}
        )
        self._request_json("PUT", "/api/config", {"voice": voice_patch})
        return True

    def fetch_update_status(self) -> dict[str, Any]:
        """Read cached update check status via GET /api/updates/status."""
        try:
            resp = self._request_json("GET", "/api/updates/status")
            return resp if isinstance(resp, dict) else {}
        except Exception:  # noqa: BLE001
            return {}

    def check_updates_now(self) -> dict[str, Any]:
        """Trigger an immediate GitHub Releases check via POST /api/updates/check."""
        return self._request_json("POST", "/api/updates/check", {})


def is_safe_github_release_url(url: str) -> bool:
    """Allow opening only verified https://github.com/ URLs from the desktop bubble."""
    if not isinstance(url, str):
        return False
    cleaned = url.strip()
    if not cleaned or any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        return False
    if not cleaned.startswith("https://github.com/"):
        return False
    parsed = urlparse(cleaned)
    return (
        parsed.scheme == "https"
        and parsed.hostname == "github.com"
        and not parsed.username
        and not parsed.password
    )


def extract_update_banner_info(state: Mapping[str, Any]) -> tuple[bool, str, str]:
    """Extract (visible, banner_label, safe_download_url) from polled bubble state."""
    update = state.get("update")
    if not isinstance(update, Mapping):
        return (False, "", "")
    if not bool(update.get("update_available")):
        return (False, "", "")

    installer_url = str(update.get("installer_download_url") or "").strip()
    release_url = str(update.get("release_url") or "").strip()
    chosen_url = ""
    if is_safe_github_release_url(installer_url):
        chosen_url = installer_url
    elif is_safe_github_release_url(release_url):
        chosen_url = release_url

    if not chosen_url:
        return (False, "", "")

    latest = str(update.get("latest_version") or "").strip().lstrip("vV")
    label = f"Nueva versión v{latest} disponible" if latest else "Nueva versión disponible"
    return (True, label, chosen_url)


def open_update_download(
    url: str,
    *,
    opener: Callable[[str], Any] = webbrowser.open,
) -> bool:
    """Open a verified https://github.com/ update URL in the system browser."""
    if not is_safe_github_release_url(url):
        logger.warning("Refused to open non-GitHub update URL: %r", url)
        return False
    try:
        opener(url.strip())
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to open update URL %s: %s", url, exc)
        return False


def _extract_text_field(value: Any, keys: Sequence[str] = ("text",)) -> str:
    """Safely coerce a plain string or Mapping payload into display text, never a raw dict."""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, Mapping):
        for key in keys:
            candidate = value.get(key)
            if isinstance(candidate, str) and candidate.strip():
                return candidate.strip()
    return ""


def _extract_dialog_lines(state: Mapping[str, Any]) -> tuple[str, str]:
    """Extract (user_transcript, numbana_reply) strings cleanly from polled state."""
    voice = state.get("voice") if isinstance(state.get("voice"), Mapping) else {}
    transcript = _extract_text_field(voice.get("last_transcript"), ("text", "transcript"))

    reply = _extract_text_field(
        voice.get("last_reply"),
        ("reply", "text", "message", "summary", "detail"),
    )
    if not reply:
        reply = _extract_text_field(
            voice.get("last_action"),
            ("reply", "summary", "detail", "message", "text"),
        )

    return transcript, reply


def _extract_pending_text(state: Mapping[str, Any]) -> str | None:
    voice = state.get("voice") if isinstance(state.get("voice"), Mapping) else {}
    pending = voice.get("pending_confirmation")
    if not pending:
        return None
    text = _extract_text_field(pending, ("summary", "description", "prompt", "tool_name"))
    return text or "Confirmar acción pendiente"


def _is_hands_free_active(state: Mapping[str, Any]) -> bool:
    """Return True when continuous voice wake-word listening is active in polled state."""
    voice = state.get("voice") if isinstance(state.get("voice"), Mapping) else {}
    wake_mode = str(voice.get("wake_word_mode") or "numbana").strip().lower()
    return (
        bool(voice.get("enabled"))
        and bool(voice.get("wake_word_enabled"))
        and wake_mode != "off"
    )


def _create_bubble_windows(
    *,
    api: BubbleApiClient,
    run_async: Callable[[Callable[[], Any]], None],
    open_settings: Callable[[], None],
    quit_application: Callable[[], None],
    open_update_url: Callable[[str], bool] = open_update_download,
    on_popover_opened: Callable[[], None] | None = None,
) -> tuple[Any, Any]:
    """Instantiate the PySide6 (popover, orb) window pair with lazy Qt imports."""
    from PySide6.QtCore import QPoint, QRectF, Qt, QTimer
    from PySide6.QtGui import (
        QAction,
        QColor,
        QConicalGradient,
        QCursor,
        QMouseEvent,
        QPainter,
        QPainterPath,
        QPaintEvent,
        QPen,
        QRadialGradient,
    )
    from PySide6.QtWidgets import (
        QApplication,
        QCheckBox,
        QComboBox,
        QFrame,
        QHBoxLayout,
        QLabel,
        QMenu,
        QPushButton,
        QSlider,
        QVBoxLayout,
        QWidget,
    )

    _MENU_QSS = """
    QMenu {
        background-color: #0f131b;
        color: #e2e8f0;
        border: 1px solid rgba(148, 163, 184, 0.24);
        border-radius: 10px;
        padding: 6px;
        font-family: "Segoe UI", sans-serif;
        font-size: 13px;
    }
    QMenu::item {
        padding: 7px 14px;
        border-radius: 6px;
    }
    QMenu::item:selected {
        background-color: rgba(168, 85, 247, 0.24);
        color: #ffffff;
    }
    QMenu::separator {
        height: 1px;
        background: rgba(148, 163, 184, 0.16);
        margin: 5px 8px;
    }
    """

    _POPOVER_QSS = """
    QFrame#numbanaCard {
        background-color: rgba(15, 19, 27, 246);
        border: 1px solid rgba(148, 163, 184, 0.18);
        border-radius: 16px;
    }
    QLabel {
        color: #e2e8f0;
        font-family: "Segoe UI", sans-serif;
    }
    QLabel#brandTitle {
        font-size: 15px;
        font-weight: 700;
        color: #f8fafc;
        letter-spacing: 0.3px;
    }
    QLabel#statusBadge {
        font-size: 11px;
        font-weight: 600;
        padding: 3px 9px;
        border-radius: 9px;
        background-color: rgba(59, 130, 246, 0.18);
        color: #93c5fd;
        border: 1px solid rgba(59, 130, 246, 0.40);
    }
    QPushButton#closeBtn {
        background: transparent;
        color: #94a3b8;
        border: none;
        border-radius: 8px;
        font-size: 16px;
        font-weight: 600;
        min-width: 26px;
        max-width: 26px;
        min-height: 26px;
        max-height: 26px;
    }
    QPushButton#closeBtn:hover {
        background-color: rgba(148, 163, 184, 0.14);
        color: #f8fafc;
    }
    QFrame#modeBar {
        background-color: rgba(9, 13, 20, 220);
        border: 1px solid rgba(148, 163, 184, 0.12);
        border-radius: 10px;
    }
    QPushButton[modePill="true"] {
        background: transparent;
        color: #94a3b8;
        border: 1px solid transparent;
        border-radius: 8px;
        padding: 6px 4px;
        font-size: 11px;
        font-weight: 600;
    }
    QPushButton[modePill="true"]:hover {
        color: #e2e8f0;
        background-color: rgba(148, 163, 184, 0.10);
    }
    QPushButton[modePill="true"][active="true"] {
        background-color: rgba(59, 130, 246, 0.24);
        border: 1px solid rgba(96, 165, 250, 0.55);
        color: #f8fafc;
    }
    QPushButton#talkBtn {
        background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #3b82f6, stop:1 #a855f7);
        color: #ffffff;
        border: none;
        border-radius: 11px;
        padding: 10px 14px;
        font-size: 13px;
        font-weight: 700;
    }
    QPushButton#talkBtn:hover {
        background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #60a5fa, stop:1 #c084fc);
    }
    QPushButton#talkBtn[listening="true"] {
        background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #9333ea, stop:1 #c084fc);
        border: 1px solid rgba(233, 213, 255, 0.7);
    }
    QFrame#handsFreeRow {
        background-color: rgba(9, 13, 20, 210);
        border: 1px solid rgba(148, 163, 184, 0.14);
        border-radius: 9px;
    }
    QCheckBox#handsFreeToggle {
        color: #cbd5e1;
        font-family: "Segoe UI", sans-serif;
        font-size: 11px;
        font-weight: 600;
        spacing: 8px;
    }
    QCheckBox#handsFreeToggle::indicator {
        width: 15px;
        height: 15px;
        border-radius: 4px;
        border: 1px solid rgba(148, 163, 184, 0.40);
        background-color: rgba(15, 23, 42, 0.95);
    }
    QCheckBox#handsFreeToggle::indicator:hover {
        border: 1px solid rgba(52, 211, 153, 0.75);
    }
    QCheckBox#handsFreeToggle::indicator:checked {
        background-color: #10b981;
        border: 1px solid #34d399;
    }
    QFrame#dialogBox {
        background-color: rgba(9, 13, 20, 225);
        border: 1px solid rgba(148, 163, 184, 0.14);
        border-radius: 10px;
    }
    QLabel#dialogUser {
        font-size: 12px;
        color: #cbd5e1;
    }
    QLabel#dialogReply {
        font-size: 12px;
        color: #a5f3fc;
    }
    QFrame#confirmStrip {
        background-color: rgba(245, 158, 11, 0.14);
        border: 1px solid rgba(245, 158, 11, 0.45);
        border-radius: 10px;
    }
    QLabel#confirmText {
        font-size: 11px;
        font-weight: 600;
        color: #fde68a;
    }
    QPushButton#confirmYesBtn {
        background-color: #f59e0b;
        color: #0b0f18;
        border: none;
        border-radius: 7px;
        padding: 5px 10px;
        font-size: 11px;
        font-weight: 700;
    }
    QPushButton#confirmYesBtn:hover {
        background-color: #fbbf24;
    }
    QPushButton#confirmNoBtn {
        background-color: rgba(100, 116, 139, 0.28);
        color: #e2e8f0;
        border: 1px solid rgba(148, 163, 184, 0.25);
        border-radius: 7px;
        padding: 5px 10px;
        font-size: 11px;
        font-weight: 600;
    }
    QPushButton#confirmNoBtn:hover {
        background-color: rgba(148, 163, 184, 0.32);
    }
    QFrame#audioStrip {
        background-color: rgba(9, 13, 20, 210);
        border: 1px solid rgba(148, 163, 184, 0.12);
        border-radius: 10px;
    }
    QPushButton#muteBtn {
        background-color: rgba(30, 41, 59, 0.8);
        color: #e2e8f0;
        border: 1px solid rgba(148, 163, 184, 0.18);
        border-radius: 7px;
        min-width: 28px;
        max-width: 28px;
        min-height: 26px;
        max-height: 26px;
        font-size: 13px;
    }
    QPushButton#muteBtn:hover {
        background-color: rgba(51, 65, 85, 0.9);
    }
    QSlider::groove:horizontal {
        height: 5px;
        background: rgba(51, 65, 85, 0.9);
        border-radius: 2px;
    }
    QSlider::sub-page:horizontal {
        background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #22d3ee, stop:1 #a855f7);
        border-radius: 2px;
    }
    QSlider::handle:horizontal {
        background: #f8fafc;
        border: 2px solid #22d3ee;
        width: 13px;
        height: 13px;
        margin: -5px 0;
        border-radius: 7px;
    }
    QLabel#volPct {
        font-size: 11px;
        font-weight: 700;
        color: #94a3b8;
        min-width: 34px;
    }
    QComboBox#targetCombo {
        background-color: rgba(15, 23, 42, 0.95);
        color: #e2e8f0;
        border: 1px solid rgba(148, 163, 184, 0.20);
        border-radius: 7px;
        padding: 4px 8px;
        font-size: 11px;
    }
    QComboBox#targetCombo QAbstractItemView {
        background-color: #0f131b;
        color: #e2e8f0;
        selection-background-color: rgba(59, 130, 246, 0.35);
        border: 1px solid rgba(148, 163, 184, 0.25);
    }
    QLabel#connLabel {
        font-size: 11px;
        color: #64748b;
    }
    QPushButton#settingsBtn {
        background-color: rgba(30, 41, 59, 0.75);
        color: #cbd5e1;
        border: 1px solid rgba(148, 163, 184, 0.20);
        border-radius: 8px;
        padding: 5px 10px;
        font-size: 11px;
        font-weight: 600;
    }
    QPushButton#settingsBtn:hover {
        background-color: rgba(51, 65, 85, 0.95);
        color: #f8fafc;
    }
    QFrame#updateBanner {
        background-color: rgba(16, 185, 129, 0.14);
        border: 1px solid rgba(52, 211, 153, 0.45);
        border-radius: 10px;
    }
    QLabel#updateBannerLabel {
        font-size: 11px;
        font-weight: 600;
        color: #a7f3d0;
    }
    QPushButton#updateDownloadBtn {
        background-color: #10b981;
        color: #052e16;
        border: none;
        border-radius: 7px;
        padding: 4px 10px;
        font-size: 11px;
        font-weight: 700;
    }
    QPushButton#updateDownloadBtn:hover {
        background-color: #34d399;
    }
    """

    class NumbanaPopoverWindow(QFrame):
        """Obsidian Studio 320px frosted floating card controlled by the Numbana orb."""

        def __init__(self) -> None:
            super().__init__(
                None,
                Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint
                | Qt.WindowType.Tool,
            )
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            self.setFixedWidth(POPOVER_WIDTH_PX)
            self.setStyleSheet(_POPOVER_QSS)

            self._current_mode = ""
            self._is_muted = False
            self._slider_dragging = False
            self._updating_combo = False
            self._pending_volume: int | None = None
            self._update_download_url = ""

            self._vol_debounce = QTimer(self)
            self._vol_debounce.setSingleShot(True)
            self._vol_debounce.setInterval(85)
            self._vol_debounce.timeout.connect(self._flush_volume_update)

            outer = QVBoxLayout(self)
            outer.setContentsMargins(0, 0, 0, 0)

            card = QFrame(self)
            card.setObjectName("numbanaCard")
            outer.addWidget(card)

            layout = QVBoxLayout(card)
            layout.setContentsMargins(14, 12, 14, 12)
            layout.setSpacing(10)

            # 1. Header: "Numbana" + live status badge + collapse button
            header_row = QHBoxLayout()
            header_row.setSpacing(8)
            title = QLabel("Numbana", card)
            title.setObjectName("brandTitle")
            self._status_badge = QLabel("Listo", card)
            self._status_badge.setObjectName("statusBadge")

            close_btn = QPushButton("×", card)
            close_btn.setObjectName("closeBtn")
            close_btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
            close_btn.clicked.connect(self.hide)

            header_row.addWidget(title)
            header_row.addWidget(self._status_badge)
            header_row.addStretch(1)
            header_row.addWidget(close_btn)
            layout.addLayout(header_row)

            # 1b. Sleek compact update banner (hidden until update_available is True)
            self._update_banner = QFrame(card)
            self._update_banner.setObjectName("updateBanner")
            update_layout = QHBoxLayout(self._update_banner)
            update_layout.setContentsMargins(10, 7, 10, 7)
            update_layout.setSpacing(8)

            self._update_label = QLabel("", self._update_banner)
            self._update_label.setObjectName("updateBannerLabel")
            self._update_label.setWordWrap(True)

            self._update_download_btn = QPushButton("Descargar", self._update_banner)
            self._update_download_btn.setObjectName("updateDownloadBtn")
            self._update_download_btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
            self._update_download_btn.clicked.connect(self._on_update_download_clicked)

            update_layout.addWidget(self._update_label, 1)
            update_layout.addWidget(self._update_download_btn)
            self._update_banner.setVisible(False)
            layout.addWidget(self._update_banner)

            # 2. 4-Way Mode Selector: Gestos | Voz | Ambos | Pausar
            mode_bar = QFrame(card)
            mode_bar.setObjectName("modeBar")
            mode_layout = QHBoxLayout(mode_bar)
            mode_layout.setContentsMargins(4, 4, 4, 4)
            mode_layout.setSpacing(4)
            self._mode_buttons: dict[str, QPushButton] = {}
            for mode_key, mode_label in (
                ("gestures", "Gestos"),
                ("voice", "Voz"),
                ("both", "Ambos"),
                ("paused", "Pausar"),
            ):
                btn = QPushButton(mode_label, mode_bar)
                btn.setProperty("modePill", True)
                btn.setProperty("active", False)
                btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
                btn.clicked.connect(lambda _checked=False, m=mode_key: self._on_mode_clicked(m))
                mode_layout.addWidget(btn, 1)
                self._mode_buttons[mode_key] = btn
            layout.addWidget(mode_bar)

            # 3. Primary Talk Button
            self._talk_btn = QPushButton("Hablar con Numbana", card)
            self._talk_btn.setObjectName("talkBtn")
            self._talk_btn.setProperty("listening", False)
            self._talk_btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
            self._talk_btn.clicked.connect(self._on_talk_clicked)
            layout.addWidget(self._talk_btn)

            # 3b. Quick Hands-Free Toggle ("Numbana" continuous wake-word listening)
            hands_free_row = QFrame(card)
            hands_free_row.setObjectName("handsFreeRow")
            hands_free_layout = QHBoxLayout(hands_free_row)
            hands_free_layout.setContentsMargins(10, 6, 10, 6)
            hands_free_layout.setSpacing(6)

            self._hands_free_checkbox = QCheckBox(
                'Escucha manos libres ("Numbana")',
                hands_free_row,
            )
            self._hands_free_checkbox.setObjectName("handsFreeToggle")
            self._hands_free_checkbox.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
            self._hands_free_checkbox.toggled.connect(self._on_hands_free_toggled)

            hands_free_layout.addWidget(self._hands_free_checkbox, 1)
            layout.addWidget(hands_free_row)

            # 4. Live Mini Dialog Box
            dialog_box = QFrame(card)
            dialog_box.setObjectName("dialogBox")
            dialog_layout = QVBoxLayout(dialog_box)
            dialog_layout.setContentsMargins(10, 8, 10, 8)
            dialog_layout.setSpacing(4)

            self._dialog_user = QLabel("Tú: —", dialog_box)
            self._dialog_user.setObjectName("dialogUser")
            self._dialog_user.setWordWrap(True)

            self._dialog_reply = QLabel("Numbana: Listo para ayudarte.", dialog_box)
            self._dialog_reply.setObjectName("dialogReply")
            self._dialog_reply.setWordWrap(True)

            dialog_layout.addWidget(self._dialog_user)
            dialog_layout.addWidget(self._dialog_reply)
            layout.addWidget(dialog_box)

            # Inline amber confirmation strip (hidden until pending_confirmation is active)
            self._confirm_strip = QFrame(card)
            self._confirm_strip.setObjectName("confirmStrip")
            confirm_layout = QVBoxLayout(self._confirm_strip)
            confirm_layout.setContentsMargins(10, 8, 10, 8)
            confirm_layout.setSpacing(6)

            self._confirm_label = QLabel("", self._confirm_strip)
            self._confirm_label.setObjectName("confirmText")
            self._confirm_label.setWordWrap(True)
            confirm_layout.addWidget(self._confirm_label)

            confirm_btns = QHBoxLayout()
            confirm_btns.setSpacing(6)
            yes_btn = QPushButton("Confirmar", self._confirm_strip)
            yes_btn.setObjectName("confirmYesBtn")
            yes_btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
            yes_btn.clicked.connect(lambda: run_async(lambda: api.resolve_confirmation("confirm")))

            no_btn = QPushButton("Cancelar", self._confirm_strip)
            no_btn.setObjectName("confirmNoBtn")
            no_btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
            no_btn.clicked.connect(lambda: run_async(lambda: api.resolve_confirmation("cancel")))

            confirm_btns.addWidget(yes_btn, 1)
            confirm_btns.addWidget(no_btn, 1)
            confirm_layout.addLayout(confirm_btns)
            self._confirm_strip.setVisible(False)
            layout.addWidget(self._confirm_strip)

            # 5. Compact Audio Strip (mute + slider + % + target selector)
            audio_strip = QFrame(card)
            audio_strip.setObjectName("audioStrip")
            audio_layout = QVBoxLayout(audio_strip)
            audio_layout.setContentsMargins(10, 8, 10, 8)
            audio_layout.setSpacing(7)

            vol_row = QHBoxLayout()
            vol_row.setSpacing(8)
            self._mute_btn = QPushButton("🔊", audio_strip)
            self._mute_btn.setObjectName("muteBtn")
            self._mute_btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
            self._mute_btn.clicked.connect(self._on_mute_clicked)

            self._vol_slider = QSlider(Qt.Orientation.Horizontal, audio_strip)
            self._vol_slider.setRange(0, 100)
            self._vol_slider.setValue(50)
            self._vol_slider.sliderPressed.connect(self._on_slider_pressed)
            self._vol_slider.sliderReleased.connect(self._on_slider_released)
            self._vol_slider.valueChanged.connect(self._on_slider_changed)

            self._vol_pct = QLabel("50%", audio_strip)
            self._vol_pct.setObjectName("volPct")
            self._vol_pct.setAlignment(
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
            )

            vol_row.addWidget(self._mute_btn)
            vol_row.addWidget(self._vol_slider, 1)
            vol_row.addWidget(self._vol_pct)
            audio_layout.addLayout(vol_row)

            target_row = QHBoxLayout()
            target_row.setSpacing(8)
            target_lbl = QLabel("Audio:", audio_strip)
            target_lbl.setStyleSheet("font-size: 11px; color: #94a3b8;")
            self._target_combo = QComboBox(audio_strip)
            self._target_combo.setObjectName("targetCombo")
            for proc, disp in _PRESET_AUDIO_TARGETS:
                self._target_combo.addItem(disp, proc)
            self._target_combo.currentIndexChanged.connect(self._on_target_changed)

            target_row.addWidget(target_lbl)
            target_row.addWidget(self._target_combo, 1)
            audio_layout.addLayout(target_row)
            layout.addWidget(audio_strip)

            # 6. Footer: connection state + Settings button
            footer_row = QHBoxLayout()
            footer_row.setSpacing(8)
            self._conn_label = QLabel("Conectando…", card)
            self._conn_label.setObjectName("connLabel")

            settings_btn = QPushButton("⚙ Settings", card)
            settings_btn.setObjectName("settingsBtn")
            settings_btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
            settings_btn.clicked.connect(open_settings)

            footer_row.addWidget(self._conn_label)
            footer_row.addStretch(1)
            footer_row.addWidget(settings_btn)
            layout.addLayout(footer_row)

            self.adjustSize()

        def _set_active_mode_pill(self, mode: str) -> None:
            if mode == self._current_mode:
                return
            self._current_mode = mode
            for key, btn in self._mode_buttons.items():
                is_active = key == mode
                btn.setProperty("active", is_active)
                btn.style().unpolish(btn)
                btn.style().polish(btn)

        def _on_mode_clicked(self, mode: str) -> None:
            self._set_active_mode_pill(mode)
            run_async(lambda: api.set_mode(mode))

        def _on_talk_clicked(self) -> None:
            run_async(api.trigger_listen)

        def _on_hands_free_toggled(self, checked: bool) -> None:
            want_enabled = bool(checked)
            run_async(lambda: api.set_hands_free(want_enabled))

        def _on_update_download_clicked(self) -> None:
            if self._update_download_url:
                open_update_url(self._update_download_url)

        def _on_mute_clicked(self) -> None:
            next_muted = not self._is_muted
            self._is_muted = next_muted
            self._mute_btn.setText("🔇" if next_muted else "🔊")
            target = self._target_combo.currentData()
            target_str = str(target) if target else None
            run_async(lambda: api.toggle_mute(muted=next_muted, target_app=target_str))

        def _on_slider_pressed(self) -> None:
            self._slider_dragging = True

        def _on_slider_released(self) -> None:
            self._slider_dragging = False
            self._pending_volume = self._vol_slider.value()
            self._flush_volume_update()

        def _on_slider_changed(self, value: int) -> None:
            self._vol_pct.setText(f"{value}%")
            if self._slider_dragging:
                self._pending_volume = value
                self._vol_debounce.start()

        def _flush_volume_update(self) -> None:
            if self._pending_volume is None:
                return
            val = self._pending_volume
            self._pending_volume = None
            target = self._target_combo.currentData()
            target_str = str(target) if target else None
            run_async(lambda: api.set_volume(val, target_app=target_str))

        def _on_target_changed(self, index: int) -> None:
            if self._updating_combo or index < 0:
                return
            target = self._target_combo.itemData(index)
            if isinstance(target, str) and target.strip():
                run_async(lambda: api.set_target_app(target))

        def _sync_audio_targets(
            self,
            sessions: list[Mapping[str, Any]],
            configured_target: str,
        ) -> None:
            ordered: list[tuple[str, str]] = []
            seen: set[str] = set()
            for proc, disp in _PRESET_AUDIO_TARGETS:
                seen.add(proc.lower())
                ordered.append((proc, disp))

            for entry in sessions:
                if not isinstance(entry, Mapping):
                    continue
                proc = str(entry.get("process_name") or "").strip()
                if not proc:
                    continue
                key = proc.lower()
                if key in seen:
                    continue
                seen.add(key)
                disp = str(entry.get("display_name") or proc).strip()
                ordered.append((proc, disp))

            if configured_target and configured_target.lower() not in seen:
                ordered.append((configured_target, configured_target))

            existing = [
                (str(self._target_combo.itemData(i) or ""), self._target_combo.itemText(i))
                for i in range(self._target_combo.count())
            ]
            self._updating_combo = True
            try:
                if existing != ordered:
                    self._target_combo.clear()
                    for proc, disp in ordered:
                        self._target_combo.addItem(disp, proc)

                target_lower = configured_target.lower() if configured_target else "master"
                for idx in range(self._target_combo.count()):
                    if str(self._target_combo.itemData(idx) or "").lower() == target_lower:
                        if self._target_combo.currentIndex() != idx:
                            self._target_combo.setCurrentIndex(idx)
                        break
            finally:
                self._updating_combo = False

        def apply_state(self, state: Mapping[str, Any]) -> None:
            connected = bool(state.get("connected", False))
            if not connected:
                self._conn_label.setText("● Sin conexión")
                self._conn_label.setStyleSheet("font-size: 11px; color: #f87171;")
                self._status_badge.setText("Offline")
                return

            self._conn_label.setText("● Conectado")
            self._conn_label.setStyleSheet("font-size: 11px; color: #34d399;")

            ring_hex, short_label, _should_pulse = resolve_orb_visual(state)
            ring_col = QColor(ring_hex)
            r, g, b = ring_col.red(), ring_col.green(), ring_col.blue()
            self._status_badge.setText(short_label)
            self._status_badge.setStyleSheet(
                "font-size: 11px; font-weight: 600; padding: 3px 9px; border-radius: 9px;"
                f"background-color: rgba({r},{g},{b},46);"
                "color: #f8fafc;"
                f"border: 1px solid rgba({r},{g},{b},140);"
            )

            mode = _extract_mode(state)
            if mode in VALID_MODES:
                self._set_active_mode_pill(mode)

            voice = state.get("voice") if isinstance(state.get("voice"), Mapping) else {}
            voice_state = str(voice.get("state") or "").strip().upper()
            is_voice_active = voice_state in ("CAPTURING", "SPEAKING")
            if voice_state == "CAPTURING":
                self._talk_btn.setText("🎙 Escuchando…")
            elif voice_state == "SPEAKING":
                self._talk_btn.setText("🔊 Hablando…")
            else:
                self._talk_btn.setText("🎙 Hablar con Numbana")

            if bool(self._talk_btn.property("listening")) != is_voice_active:
                self._talk_btn.setProperty("listening", is_voice_active)
                self._talk_btn.style().unpolish(self._talk_btn)
                self._talk_btn.style().polish(self._talk_btn)

            hands_free_on = _is_hands_free_active(state)
            if self._hands_free_checkbox.isChecked() != hands_free_on:
                self._hands_free_checkbox.blockSignals(True)
                try:
                    self._hands_free_checkbox.setChecked(hands_free_on)
                finally:
                    self._hands_free_checkbox.blockSignals(False)

            transcript, reply = _extract_dialog_lines(state)
            self._dialog_user.setText(f"Tú: {transcript}" if transcript else "Tú: —")
            self._dialog_reply.setText(
                f"Numbana: {reply}" if reply else "Numbana: Di 'Numbana' o pulsa Hablar."
            )

            pending_text = _extract_pending_text(state)
            was_visible = self._confirm_strip.isVisible()
            if pending_text:
                self._confirm_label.setText(f"⚠ {pending_text}")
                self._confirm_strip.setVisible(True)
            else:
                self._confirm_strip.setVisible(False)

            has_update, update_label, update_url = extract_update_banner_info(state)
            update_was_visible = self._update_banner.isVisible()
            self._update_download_url = update_url
            if has_update:
                self._update_label.setText(update_label)
                self._update_banner.setVisible(True)
            else:
                self._update_banner.setVisible(False)

            if (
                was_visible != self._confirm_strip.isVisible()
                or update_was_visible != self._update_banner.isVisible()
            ):
                self.adjustSize()

            audio = state.get("audio") if isinstance(state.get("audio"), Mapping) else {}
            vol_raw = audio.get("volume")
            if isinstance(vol_raw, (int, float)) and not self._slider_dragging:
                pct = max(0, min(100, int(round(float(vol_raw) * 100.0))))
                if self._vol_slider.value() != pct:
                    self._vol_slider.blockSignals(True)
                    self._vol_slider.setValue(pct)
                    self._vol_slider.blockSignals(False)
                self._vol_pct.setText(f"{pct}%")

            muted = bool(audio.get("muted", False))
            self._is_muted = muted
            self._mute_btn.setText("🔇" if muted else "🔊")

            configured_target = str(audio.get("configured_target") or "master")
            sessions = state.get("audio_sessions")
            if isinstance(sessions, list):
                self._sync_audio_targets(sessions, configured_target)

    class NumbanaOrbWindow(QWidget):
        """64x64 floating Obsidian glass orb with glowing pulse ring, drag, and popover toggle."""

        def __init__(self, popover: NumbanaPopoverWindow) -> None:
            super().__init__(
                None,
                Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowStaysOnTopHint
                | Qt.WindowType.Tool,
            )
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            self.setFixedSize(ORB_SIZE_PX, ORB_SIZE_PX)
            self.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
            self.setToolTip("Numbana · Listo")

            self._popover = popover
            self._ring_color = QColor("#3b82f6")
            self._label = "Listo"
            self._should_pulse = False
            self._mode = "both"
            self._voice_active = False
            self._update_available = False

            self._pulse_phase = 0.0
            self._arc_angle = 0.0

            self._press_global: QPoint | None = None
            self._window_origin: QPoint | None = None
            self._dragging = False

            self._anim_timer = QTimer(self)
            self._anim_timer.setInterval(33)
            self._anim_timer.timeout.connect(self._tick_animation)

            self._dock_bottom_right()

        def _current_screen_rect(self) -> tuple[int, int, int, int]:
            screen = QApplication.screenAt(self.frameGeometry().center())
            if screen is None:
                screen = QApplication.primaryScreen()
            if screen is None:
                return (0, 0, 1920, 1080)
            g = screen.availableGeometry()
            return (g.x(), g.y(), g.width(), g.height())

        def _dock_bottom_right(self) -> None:
            sx, sy, sw, sh = self._current_screen_rect()
            self.move(
                sx + sw - self.width() - ORB_MARGIN_PX,
                sy + sh - self.height() - ORB_MARGIN_PX,
            )

        def _reposition_popover(self) -> None:
            self._popover.adjustSize()
            orb_rect = (self.x(), self.y(), self.width(), self.height())
            pop_size = (self._popover.width(), self._popover.sizeHint().height())
            screen_rect = self._current_screen_rect()
            px, py = compute_popover_position(orb_rect, pop_size, screen_rect, gap=12)
            self._popover.move(px, py)

        def _toggle_popover(self) -> None:
            if self._popover.isVisible():
                self._popover.hide()
            else:
                if on_popover_opened is not None:
                    on_popover_opened()
                self._reposition_popover()
                self._popover.show()
                self._popover.raise_()

        def _tick_animation(self) -> None:
            self._pulse_phase = (self._pulse_phase + 0.16) % (2.0 * math.pi)
            self._arc_angle = (self._arc_angle + 6.5) % 360.0
            self.update()

        def apply_state(self, state: Mapping[str, Any]) -> None:
            ring_hex, short_label, should_pulse = resolve_orb_visual(state)
            self._ring_color = QColor(ring_hex)
            self._label = short_label
            self._should_pulse = should_pulse
            self._mode = _extract_mode(state) or self._mode
            voice = state.get("voice") if isinstance(state.get("voice"), Mapping) else {}
            self._voice_active = str(voice.get("state") or "").upper() in (
                "CAPTURING",
                "SPEAKING",
                "LISTENING_WAKE",
            )
            has_update, _u_label, _u_url = extract_update_banner_info(state)
            self._update_available = has_update
            tooltip_suffix = " · Actualización disponible" if has_update else ""
            self.setToolTip(f"Numbana · {short_label}{tooltip_suffix}")

            if should_pulse and not self._anim_timer.isActive():
                self._anim_timer.start()
            elif not should_pulse and self._anim_timer.isActive():
                self._anim_timer.stop()
                self._pulse_phase = 0.0
            self.update()

        def paintEvent(self, _event: QPaintEvent) -> None:  # noqa: N802
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

            w = float(self.width())
            h = float(self.height())
            cx = w / 2.0
            cy = h / 2.0
            pulse_wave = 0.5 + 0.5 * math.sin(self._pulse_phase) if self._should_pulse else 0.0

            # 1. Soft radial ambient glow around the orb
            glow_radius = w * 0.50
            glow_grad = QRadialGradient(cx, cy, glow_radius)
            glow_center = QColor(self._ring_color)
            glow_center.setAlpha(int(120 + 80 * pulse_wave) if self._should_pulse else 88)
            glow_mid = QColor(self._ring_color)
            glow_mid.setAlpha(int(48 + 38 * pulse_wave) if self._should_pulse else 28)
            glow_edge = QColor(self._ring_color)
            glow_edge.setAlpha(0)
            glow_grad.setColorAt(0.55, glow_center)
            glow_grad.setColorAt(0.82, glow_mid)
            glow_grad.setColorAt(1.0, glow_edge)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(glow_grad)
            painter.drawEllipse(QRectF(0.0, 0.0, w, h))

            # 2. Dark glass body (#0b0f18)
            body_margin = 6.5
            body_rect = QRectF(
                body_margin,
                body_margin,
                w - 2.0 * body_margin,
                h - 2.0 * body_margin,
            )
            painter.setBrush(QColor("#0b0f18"))
            painter.drawEllipse(body_rect)

            # Subtle glass top highlight sheen
            sheen_grad = QRadialGradient(cx, body_rect.top() + body_rect.height() * 0.22, w * 0.36)
            sheen_grad.setColorAt(0.0, QColor(248, 250, 252, 42))
            sheen_grad.setColorAt(1.0, QColor(248, 250, 252, 0))
            painter.setBrush(sheen_grad)
            painter.drawEllipse(body_rect)

            # 3. Crisp status ring with cyan-to-accent gradient
            ring_rect = body_rect.adjusted(1.0, 1.0, -1.0, -1.0)
            conical = QConicalGradient(cx, cy, -self._arc_angle)
            accent_hi = QColor(self._ring_color).lighter(125)
            cyan_tint = QColor("#22d3ee") if self._mode != "paused" else QColor("#64748b")
            conical.setColorAt(0.0, accent_hi)
            conical.setColorAt(0.45, self._ring_color)
            conical.setColorAt(0.75, cyan_tint)
            conical.setColorAt(1.0, accent_hi)

            ring_pen = QPen(conical, 2.8)
            ring_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(ring_pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawEllipse(ring_rect)

            # 4. Rotating bright pulse arc when active
            if self._should_pulse:
                arc_color = QColor(self._ring_color).lighter(145)
                arc_color.setAlpha(int(180 + 75 * pulse_wave))
                arc_pen = QPen(arc_color, 3.2)
                arc_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                painter.setPen(arc_pen)
                start_16 = int((-self._arc_angle) * 16)
                span_16 = int(110 * 16)
                painter.drawArc(ring_rect, start_16, span_16)

            # 5. Crisp geometric white 'N' emblem in the center
            n_left = cx - 8.0
            n_right = cx + 8.0
            n_top = cy - 9.5
            n_bottom = cy + 9.5
            path = QPainterPath()
            path.moveTo(n_left, n_bottom)
            path.lineTo(n_left, n_top)
            path.lineTo(n_right, n_bottom)
            path.lineTo(n_right, n_top)
            n_pen = QPen(QColor("#f8fafc"), 3.2)
            n_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            n_pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(n_pen)
            painter.drawPath(path)

            # 6. Subtle mic/hand indicator dot on bottom-right rim
            dot_r = 4.2
            dot_x = body_rect.right() - 7.5
            dot_y = body_rect.bottom() - 7.5
            dot_fill = (
                QColor("#a855f7")
                if self._voice_active
                else (QColor("#64748b") if self._mode == "paused" else QColor("#22d3ee"))
            )
            painter.setPen(QPen(QColor("#0b0f18"), 1.6))
            painter.setBrush(dot_fill)
            painter.drawEllipse(QRectF(dot_x - dot_r, dot_y - dot_r, dot_r * 2.0, dot_r * 2.0))

            # 7. Subtle emerald update badge dot on top-right rim when an update is available
            if self._update_available:
                upd_r = 4.6
                upd_x = body_rect.right() - 7.5
                upd_y = body_rect.top() + 7.5
                painter.setPen(QPen(QColor("#0b0f18"), 1.8))
                painter.setBrush(QColor("#10b981"))
                painter.drawEllipse(
                    QRectF(upd_x - upd_r, upd_y - upd_r, upd_r * 2.0, upd_r * 2.0)
                )

        def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
            if event.button() == Qt.MouseButton.LeftButton:
                self._press_global = event.globalPosition().toPoint()
                self._window_origin = self.pos()
                self._dragging = False
                event.accept()
            elif event.button() == Qt.MouseButton.RightButton:
                self._open_context_menu(event.globalPosition().toPoint())
                event.accept()
            else:
                super().mousePressEvent(event)

        def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802
            if self._press_global is not None and self._window_origin is not None:
                delta = event.globalPosition().toPoint() - self._press_global
                if not self._dragging and math.hypot(delta.x(), delta.y()) >= DRAG_THRESHOLD_PX:
                    self._dragging = True
                    self.setCursor(QCursor(Qt.CursorShape.ClosedHandCursor))
                if self._dragging:
                    new_pos = self._window_origin + delta
                    self.move(new_pos)
                    if self._popover.isVisible():
                        self._reposition_popover()
                event.accept()
                return
            super().mouseMoveEvent(event)

        def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802
            if event.button() == Qt.MouseButton.LeftButton:
                was_dragging = self._dragging
                self._press_global = None
                self._window_origin = None
                self._dragging = False
                self.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
                if not was_dragging:
                    self._toggle_popover()
                event.accept()
                return
            super().mouseReleaseEvent(event)

        def _open_context_menu(self, global_pos: QPoint) -> None:
            menu = QMenu(self)
            menu.setStyleSheet(_MENU_QSS)

            act_talk = QAction("🎙 Hablar con Numbana", menu)
            act_talk.triggered.connect(lambda: run_async(api.trigger_listen))
            menu.addAction(act_talk)

            menu.addSeparator()

            for label, mode_val in (
                ("✋ Solo Gestos", "gestures"),
                ("🎙 Solo Voz", "voice"),
                ("✨ Ambos", "both"),
                ("⏸ Pausar todo", "paused"),
            ):
                act = QAction(label, menu)
                act.triggered.connect(
                    lambda _c=False, m=mode_val: run_async(lambda: api.set_mode(m))
                )
                menu.addAction(act)

            menu.addSeparator()

            act_settings = QAction("⚙ Abrir Settings", menu)
            act_settings.triggered.connect(open_settings)
            menu.addAction(act_settings)

            act_quit = QAction("Salir", menu)
            act_quit.triggered.connect(quit_application)
            menu.addAction(act_quit)

            menu.exec(global_pos)

    popover = NumbanaPopoverWindow()
    orb = NumbanaOrbWindow(popover)
    return popover, orb


def run_bubble_ui(
    base_url: str = DEFAULT_BASE_URL,
    *,
    on_quit: Callable[[], None] | None = None,
) -> int:
    """Launch the PySide6 floating Numbana orb and popover UI (lazy Qt import)."""
    from PySide6.QtCore import QObject, QTimer, Signal
    from PySide6.QtGui import QFont, QIcon
    from PySide6.QtWidgets import QApplication

    api = BubbleApiClient(base_url=base_url)
    settings_url = f"{api.base_url}/"
    stop_event = threading.Event()
    poll_wake_event = threading.Event()
    update_poll_event = threading.Event()
    executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="numbana-bubble-api")
    quit_called = threading.Event()

    update_state_lock = threading.Lock()
    cached_update_status: dict[str, Any] = {}

    class _StateBridge(QObject):
        state_updated = Signal(dict)

    bridge = _StateBridge()

    def _run_async(fn: Callable[[], Any]) -> None:
        def _task() -> None:
            try:
                fn()
            except Exception as exc:  # noqa: BLE001
                logger.debug("Numbana bubble API action failed: %s", exc)
            finally:
                poll_wake_event.set()

        executor.submit(_task)

    def _open_settings() -> None:
        try:
            webbrowser.open(settings_url)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to open Numbana settings URL %s: %s", settings_url, exc)

    def _on_popover_opened() -> None:
        with update_state_lock:
            status_val = str(cached_update_status.get("status") or "")
        if status_val in ("", "idle", "checking"):
            update_poll_event.set()
            poll_wake_event.set()

    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv)
    assert isinstance(app, QApplication)
    app.setApplicationName("Numbana")
    app.setQuitOnLastWindowClosed(False)
    app.setFont(QFont("Segoe UI", 10))

    with contextlib.suppress(Exception):
        ico_path = ensure_numbana_ico()
        app.setWindowIcon(QIcon(str(ico_path)))

    windows_holder: list[tuple[Any, Any]] = []

    def _quit_application() -> None:
        if quit_called.is_set():
            return
        quit_called.set()
        stop_event.set()
        poll_wake_event.set()
        if windows_holder:
            pop_w, orb_w = windows_holder[0]
            pop_w.hide()
            orb_w.hide()
        if on_quit is not None:
            with contextlib.suppress(Exception):
                on_quit()
        app.quit()

    popover, orb = _create_bubble_windows(
        api=api,
        run_async=_run_async,
        open_settings=_open_settings,
        quit_application=_quit_application,
        open_update_url=open_update_download,
        on_popover_opened=_on_popover_opened,
    )
    windows_holder.append((popover, orb))

    def _on_state_updated(state: dict[str, Any]) -> None:
        orb.apply_state(state)
        popover.apply_state(state)

    bridge.state_updated.connect(_on_state_updated)
    app.aboutToQuit.connect(_quit_application)

    def _poll_loop() -> None:
        has_polled_updates = False
        last_update_poll_s = 0.0
        while not stop_event.is_set():
            state = api.fetch_state()
            if stop_event.is_set():
                break

            if state.get("connected"):
                now_s = time.monotonic()
                with update_state_lock:
                    cur_status = str(cached_update_status.get("status") or "")
                elapsed_s = now_s - last_update_poll_s
                is_pending = cur_status in ("", "idle", "checking")
                should_poll_updates = (
                    update_poll_event.is_set()
                    or not has_polled_updates
                    or (is_pending and elapsed_s >= UPDATE_PENDING_RETRY_S)
                    or elapsed_s >= UPDATE_POLL_INTERVAL_S
                )
                if should_poll_updates:
                    update_poll_event.clear()
                    fetched_upd = api.fetch_update_status()
                    has_polled_updates = True
                    last_update_poll_s = now_s
                    if fetched_upd:
                        with update_state_lock:
                            cached_update_status.clear()
                            cached_update_status.update(fetched_upd)

                with update_state_lock:
                    if cached_update_status:
                        state["update"] = dict(cached_update_status)

            with contextlib.suppress(RuntimeError):
                bridge.state_updated.emit(state)
            poll_wake_event.wait(DEFAULT_POLL_INTERVAL_S)
            poll_wake_event.clear()

    poller_thread = threading.Thread(
        target=_poll_loop,
        name="numbana-bubble-poller",
        daemon=True,
    )
    poller_thread.start()

    # Keep Python signal handling responsive (e.g., Ctrl+C in terminal)
    sigint_timer = QTimer()
    sigint_timer.setInterval(250)
    sigint_timer.timeout.connect(lambda: None)
    sigint_timer.start()

    orb.show()
    try:
        return int(app.exec())
    finally:
        stop_event.set()
        poll_wake_event.set()
        sigint_timer.stop()
        executor.shutdown(wait=False, cancel_futures=True)
        poller_thread.join(timeout=1.0)


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m gesture_media_panel.adapters.desktop.numbana_bubble",
        description="Launch the Numbana floating PySide6 desktop orb.",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Loopback host of the Numbana API server (default: 127.0.0.1).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8765,
        help="Port of the Numbana API server (default: 8765).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for launching the Numbana floating bubble standalone."""
    args = _build_cli_parser().parse_args(list(argv) if argv is not None else None)
    base_url = f"http://{args.host}:{int(args.port)}"
    result = run_bubble_ui(base_url=base_url)
    return int(result) if isinstance(result, int) else 0


if __name__ == "__main__":
    raise SystemExit(main())

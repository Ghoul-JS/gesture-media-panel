"""System Tray adapter (pystray + Pillow dynamic state icons)."""

from __future__ import annotations

from gesture_media_panel.adapters.tray.pystray_adapter import (
    DEFAULT_ICON_SIZE,
    TRAY_STATE_COLORS,
    PystrayAdapter,
    TrayVisualState,
    create_tray_icon_image,
    resolve_tray_visual_state,
)

__all__ = [
    "DEFAULT_ICON_SIZE",
    "PystrayAdapter",
    "TRAY_STATE_COLORS",
    "TrayVisualState",
    "create_tray_icon_image",
    "resolve_tray_visual_state",
]

"""Desktop UI adapters for Numbana (floating PySide6 orb and pure-Pillow icon generator)."""

from __future__ import annotations

from gesture_media_panel.adapters.desktop.icon_gen import (
    ensure_numbana_ico,
    generate_numbana_icon_image,
)
from gesture_media_panel.adapters.desktop.numbana_bubble import (
    BubbleApiClient,
    compute_popover_position,
    extract_update_banner_info,
    is_safe_github_release_url,
    open_update_download,
    resolve_orb_visual,
    run_bubble_ui,
)

__all__ = [
    "BubbleApiClient",
    "compute_popover_position",
    "ensure_numbana_ico",
    "extract_update_banner_info",
    "generate_numbana_icon_image",
    "is_safe_github_release_url",
    "open_update_download",
    "resolve_orb_visual",
    "run_bubble_ui",
]

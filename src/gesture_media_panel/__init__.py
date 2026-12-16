"""Gesture Media Panel package metadata."""

from __future__ import annotations

from gesture_media_panel._version import __version__
from gesture_media_panel.runtime_guard import ensure_supported_python

__all__ = ["__version__", "ensure_supported_python"]

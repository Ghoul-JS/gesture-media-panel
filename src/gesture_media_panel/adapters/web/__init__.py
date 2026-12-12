"""Local web panel and WebSocket v1.0 server adapter (FastAPI + Uvicorn)."""

from __future__ import annotations

from gesture_media_panel.adapters.web.origin_guard import (
    build_allowed_origins,
    is_origin_allowed,
)
from gesture_media_panel.adapters.web.protocol import (
    PROTOCOL_VERSION,
    SUBSCRIBABLE_CHANNELS,
    AudioSelectTargetPayload,
    CameraPreviewPayload,
    CameraTogglePayload,
    ClientHelloPayload,
    ConfigUpdatePayload,
    ExtensionRegisterPayload,
    ExtensionRegistry,
    InvalidSchemaError,
    RegisteredExtension,
    UnsupportedVersionError,
    WSEnvelope,
    apply_config_patch,
    parse_ws_envelope,
)
from gesture_media_panel.adapters.web.server import (
    UvicornServerRunner,
    WebServerContext,
    create_web_app,
)

__all__ = [
    "AudioSelectTargetPayload",
    "CameraPreviewPayload",
    "CameraTogglePayload",
    "ClientHelloPayload",
    "ConfigUpdatePayload",
    "ExtensionRegisterPayload",
    "ExtensionRegistry",
    "InvalidSchemaError",
    "PROTOCOL_VERSION",
    "RegisteredExtension",
    "SUBSCRIBABLE_CHANNELS",
    "UnsupportedVersionError",
    "UvicornServerRunner",
    "WSEnvelope",
    "WebServerContext",
    "apply_config_patch",
    "build_allowed_origins",
    "create_web_app",
    "is_origin_allowed",
    "parse_ws_envelope",
]

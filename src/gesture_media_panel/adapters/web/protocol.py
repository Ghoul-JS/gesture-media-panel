"""Pydantic v2 schemas for WebSocket protocol v1.0, REST config, and ExtensionRegistry."""

from __future__ import annotations

import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from gesture_media_panel.domain.models import (
    AppConfig,
    CameraConfig,
    GestureThresholds,
    GestureType,
    MediaCommand,
    VolumeConfig,
)
from gesture_media_panel.domain.voice_models import VoiceConfig

PROTOCOL_VERSION: str = "1.0"

SUBSCRIBABLE_CHANNELS: frozenset[str] = frozenset(
    {
        "telemetry/landmarks",
        "event/gesture",
        "state/snapshot",
        "media/now_playing",
    }
)


class UnsupportedVersionError(ValueError):
    """Raised when an incoming WebSocket envelope declares an unsupported protocol version."""

    def __init__(self, version: str) -> None:
        super().__init__(
            f"Unsupported protocol version '{version}'; expected '{PROTOCOL_VERSION}'."
        )
        self.version = version


class InvalidSchemaError(ValueError):
    """Raised when an incoming WebSocket message fails envelope or payload validation."""


# ---------------------------------------------------------------------------
# Envelope
# ---------------------------------------------------------------------------


class WSEnvelope(BaseModel):
    """Canonical WebSocket v1.0 JSON envelope."""

    model_config = ConfigDict(extra="forbid")

    v: str
    type: str
    ts: int
    source: Literal["core", "panel", "browser_extension"]
    payload: dict[str, Any] = Field(default_factory=dict)


def parse_ws_envelope(raw: Any) -> WSEnvelope:
    """Validate outer WS envelope, distinguishing UNSUPPORTED_VERSION from INVALID_SCHEMA."""
    if not isinstance(raw, Mapping):
        raise InvalidSchemaError("WebSocket message must be a JSON object.")

    raw_version = raw.get("v")
    if isinstance(raw_version, str) and raw_version != PROTOCOL_VERSION:
        raise UnsupportedVersionError(raw_version)

    try:
        envelope = WSEnvelope.model_validate(raw)
    except ValidationError as exc:
        raise InvalidSchemaError(f"Invalid WebSocket envelope: {exc.errors()[0]['msg']}") from exc

    if envelope.v != PROTOCOL_VERSION:
        raise UnsupportedVersionError(envelope.v)
    return envelope


# ---------------------------------------------------------------------------
# Config Patch / Full Update Schemas (Pydantic v2 + Domain Invariants)
# ---------------------------------------------------------------------------


class CameraConfigPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    device_index: int | None = None
    width: int | None = None
    height: int | None = None
    mirror_x: bool | None = None
    idle_fps: int | None = None
    active_fps: int | None = None
    idle_downgrade_ms: int | None = None
    min_detection_confidence: float | None = None
    min_presence_confidence: float | None = None
    min_tracking_confidence: float | None = None


class VolumeConfigPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_app: str | None = None
    fallback_to_master: bool | None = None
    vertical_span: float | None = None
    deadzone_y: float | None = None
    min_step_scalar: float | None = None
    min_emit_interval_ms: int | None = None


class GestureThresholdsPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    wake_hold_ms: int | None = None
    victory_hold_ms: int | None = None
    fist_hold_ms: int | None = None
    palm_tap_hold_ms: int | None = None
    armed_timeout_ms: int | None = None
    hand_absent_reset_ms: int | None = None
    volume_loss_grace_ms: int | None = None
    victory_cooldown_ms: int | None = None
    fist_cooldown_ms: int | None = None
    palm_tap_cooldown_ms: int | None = None
    swipe_cooldown_ms: int | None = None
    pinch_enter: float | None = None
    pinch_exit: float | None = None
    finger_extended_enter: float | None = None
    finger_extended_exit: float | None = None
    victory_spread_min: float | None = None
    max_wake_speed: float | None = None
    swipe_window_ms: int | None = None
    swipe_min_dx: float | None = None
    swipe_dominance_ratio: float | None = None
    ema_alpha_pinch: float | None = None
    ema_alpha_position: float | None = None
    ema_alpha_swipe: float | None = None
    seek_deadzone_x: float | None = Field(default=None, gt=0.0, le=0.25)
    seek_axis_dominance: float | None = Field(default=None, ge=1.0, le=4.0)
    seek_step_dx: float | None = Field(default=None, ge=0.01, le=0.30)
    seek_min_interval_ms: int | None = Field(default=None, ge=50, le=2000)
    seek_step_seconds: float | None = Field(default=None, ge=1.0, le=60.0)
    seek_horizontal_span: float | None = Field(default=None, ge=0.10, le=0.80)
    seek_scrub_span_seconds: float | None = Field(default=None, ge=5.0, le=600.0)
    seek_scrub_interval_ms: int | None = Field(default=None, ge=33, le=500)
    seek_min_delta_seconds: float | None = Field(default=None, ge=0.05, le=5.0)


class VoiceConfigPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool | None = None
    wake_word_enabled: bool | None = None
    wake_word: str | None = Field(default=None, min_length=1)
    ptt_hotkey: str | None = Field(default=None, min_length=1)
    language: str | None = Field(default=None, min_length=1)
    whisper_model: Literal["tiny", "base", "small", "medium"] | None = None
    ducking_enabled: bool | None = None
    ducking_level: float | None = Field(default=None, ge=0.0, le=0.80)
    silence_timeout_ms: int | None = Field(default=None, ge=300, le=3000)
    max_capture_ms: int | None = Field(default=None, ge=2000, le=20000)
    confirmation_timeout_ms: int | None = Field(default=None, ge=3000, le=20000)
    llm_provider: Literal["groq", "gemini", "openrouter", "ollama", "none"] | None = None
    llm_model: str | None = None
    llm_base_url: str | None = None
    tts_enabled: bool | None = None
    stt_provider: Literal["auto", "groq", "local"] | None = None
    groq_api_key: str | None = None
    groq_stt_model: str | None = Field(default=None, min_length=1)
    input_device: str | None = Field(default=None, min_length=1)
    assistant_name: str | None = Field(default=None, min_length=1)
    tts_voice: str | None = Field(default=None, min_length=1)
    wake_word_mode: Literal["numbana", "openwakeword", "off"] | None = None
    wake_word_threshold: float | None = Field(default=None, ge=0.10, le=0.95)
    mic_rms_threshold: float | None = Field(default=None, ge=20.0, le=2000.0)
    mic_gain: float | None = Field(default=None, ge=0.5, le=6.0)
    spotify_client_id: str | None = None
    spotify_client_secret: str | None = None


class ConfigUpdatePayload(BaseModel):
    """Partial or full configuration update payload (WS config/update & REST PUT /api/config)."""

    model_config = ConfigDict(extra="forbid")

    schema_version: int | None = None
    host: str | None = None
    port: int | None = None
    camera: CameraConfigPatch | None = None
    volume: VolumeConfigPatch | None = None
    thresholds: GestureThresholdsPatch | None = None
    gesture_map: dict[str, str] | None = None
    allowed_extension_origins: list[str] | None = None
    voice: VoiceConfigPatch | None = None


def apply_config_patch(current: AppConfig, patch: ConfigUpdatePayload) -> AppConfig:
    """Merge a validated ConfigUpdatePayload into current AppConfig enforcing domain invariants."""
    if patch.schema_version is not None and patch.schema_version != current.schema_version:
        raise ValueError(
            f"Unsupported schema_version={patch.schema_version}; expected {current.schema_version}"
        )

    if patch.host is not None and patch.host not in ("127.0.0.1", "localhost"):
        raise ValueError("host must remain bound to loopback ('127.0.0.1' or 'localhost')")

    camera = current.camera
    if patch.camera is not None:
        cam_updates = patch.camera.model_dump(exclude_none=True)
        camera = CameraConfig(**{**_dc_dict(current.camera), **cam_updates})

    volume = current.volume
    if patch.volume is not None:
        vol_updates = patch.volume.model_dump(exclude_none=True)
        volume = VolumeConfig(**{**_dc_dict(current.volume), **vol_updates})

    thresholds = current.thresholds
    if patch.thresholds is not None:
        th_updates = patch.thresholds.model_dump(exclude_none=True)
        thresholds = GestureThresholds(**{**_dc_dict(current.thresholds), **th_updates})

    gesture_map: dict[GestureType, MediaCommand] = dict(current.gesture_map)
    if patch.gesture_map is not None:
        for raw_gesture, raw_command in patch.gesture_map.items():
            try:
                gesture = GestureType(raw_gesture)
            except ValueError as exc:
                raise ValueError(f"Unknown gesture '{raw_gesture}' in gesture_map") from exc
            try:
                command = MediaCommand(raw_command)
            except ValueError as exc:
                raise ValueError(f"Unknown command '{raw_command}' in gesture_map") from exc
            gesture_map[gesture] = command

    allowed_origins = (
        tuple(dict.fromkeys(_validate_extension_origin(o) for o in patch.allowed_extension_origins))
        if patch.allowed_extension_origins is not None
        else current.allowed_extension_origins
    )

    voice = current.voice
    if patch.voice is not None:
        voice_updates = patch.voice.model_dump(exclude_none=True)
        if patch.voice.groq_api_key is None:
            voice_updates.pop("groq_api_key", None)
        if patch.voice.spotify_client_secret is None:
            voice_updates.pop("spotify_client_secret", None)
        voice = VoiceConfig(**{**_dc_dict(current.voice), **voice_updates})

    return replace(
        current,
        host=patch.host if patch.host is not None else current.host,
        port=patch.port if patch.port is not None else current.port,
        camera=camera,
        volume=volume,
        thresholds=thresholds,
        gesture_map=gesture_map,
        allowed_extension_origins=allowed_origins,
        voice=voice,
    )


_ALLOWED_EXTENSION_ORIGIN_PREFIXES: tuple[str, ...] = (
    "chrome-extension://",
    "extension://",
    "edge-extension://",
    "moz-extension://",
)


def _validate_extension_origin(origin: str) -> str:
    if not origin or any(ch.isspace() for ch in origin) or "*" in origin:
        raise ValueError(
            f"Invalid extension origin {origin!r}: "
            "must not be empty, contain whitespace, or wildcards."
        )
    lowered = origin.lower()
    matched_prefix = next(
        (prefix for prefix in _ALLOWED_EXTENSION_ORIGIN_PREFIXES if lowered.startswith(prefix)),
        None,
    )
    if matched_prefix is None:
        raise ValueError(
            f"Invalid extension origin {origin!r}: must start with 'chrome-extension://' or 'extension://'."
        )
    host = origin[len(matched_prefix) :]
    if not host or "/" in host:
        raise ValueError(
            f"Invalid extension origin {origin!r}: "
            "must contain an extension ID without path or trailing slash."
        )
    return origin


def _dc_dict(instance: Any) -> dict[str, Any]:
    return {name: getattr(instance, name) for name in instance.__dataclass_fields__}


# ---------------------------------------------------------------------------
# Client -> Server Payloads
# ---------------------------------------------------------------------------


class ClientHelloPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: Literal["panel"] = "panel"
    subscribe: list[str] = Field(
        default_factory=lambda: sorted(SUBSCRIBABLE_CHANNELS),
    )


class ExtensionRegisterPayload(BaseModel):
    """Phase 2 Browser Extension registration handshake payload."""

    model_config = ConfigDict(extra="forbid")

    role: Literal["browser_extension"] = "browser_extension"
    extension_id: str = Field(min_length=1)
    version: str = Field(default="0.1.0", min_length=1)
    capabilities: list[str] = Field(default_factory=list)
    hosts: list[str] = Field(default_factory=list)
    subscribe: list[str] = Field(
        default_factory=lambda: ["event/gesture", "state/snapshot", "media/now_playing"],
    )


class CameraTogglePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool | None = None


class CameraPreviewPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool


class AudioSelectTargetPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_app: str = Field(min_length=1)
    fallback_to_master: bool | None = None


# ---------------------------------------------------------------------------
# Server -> Client Payloads
# ---------------------------------------------------------------------------


class ServerAckPayload(BaseModel):
    role: str
    protocol_version: str = PROTOCOL_VERSION
    subscribed: list[str] = Field(default_factory=list)
    extension_id: str | None = None
    capabilities: list[str] = Field(default_factory=list)


class TelemetryAudioPayload(BaseModel):
    effective_target: str
    volume: float
    muted: bool


class TelemetryLandmarksPayload(BaseModel):
    frame_id: int
    health: str
    hand_present: bool
    handedness: str
    confidence: float
    mirrored: bool
    fps: float
    latency_ms: float
    fsm_state: str
    candidate_gesture: str
    hold_progress: float
    pinch_ratio: float | None = None
    audio: TelemetryAudioPayload
    landmarks: list[list[float]] = Field(default_factory=list)


class EventGesturePayload(BaseModel):
    gesture: str
    previous_state: str
    current_state: str
    command: str
    target_app: str = ""
    hold_ms: int = 0
    confidence: float = 0.0
    routed_via: str = "none"
    level_scalar: float | None = None


class MediaNowPlayingPayload(BaseModel):
    available: bool
    title: str = ""
    artist: str = ""
    app_id: str = ""
    playback_status: str = "UNKNOWN"


class ErrorStatusPayload(BaseModel):
    severity: Literal["info", "warning", "error"] = "warning"
    health: str = "OK"
    code: str
    message: str
    recoverable: bool = True
    retry_in_ms: int = 0


class StateSnapshotPayload(BaseModel):
    health: str
    fsm_state: str
    camera_enabled: bool
    preview_active: bool
    mjpeg_url: str = "/api/camera/stream"
    extension_connected: bool = False
    extension_capabilities: list[str] = Field(default_factory=list)
    audio: dict[str, Any]
    config: dict[str, Any]
    voice: dict[str, Any] | None = None


# ---------------------------------------------------------------------------
# Phase 2 Extension Registry
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RegisteredExtension:
    """Metadata of a registered Phase 2 Chrome/Edge browser extension client."""

    client_id: str
    extension_id: str
    version: str
    capabilities: tuple[str, ...]
    hosts: tuple[str, ...]
    connected_at_ms: int


class ExtensionRegistry:
    """Thread-safe registry of connected Phase 2 browser_extension clients."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._extensions: dict[str, RegisteredExtension] = {}

    @property
    def is_connected(self) -> bool:
        with self._lock:
            return bool(self._extensions)

    @property
    def capabilities(self) -> tuple[str, ...]:
        with self._lock:
            merged: list[str] = []
            for ext in self._extensions.values():
                for cap in ext.capabilities:
                    if cap not in merged:
                        merged.append(cap)
            return tuple(merged)

    @property
    def hosts(self) -> tuple[str, ...]:
        with self._lock:
            merged: list[str] = []
            for ext in self._extensions.values():
                for host in ext.hosts:
                    if host not in merged:
                        merged.append(host)
            return tuple(merged)

    def register(
        self,
        client_id: str,
        payload: ExtensionRegisterPayload,
    ) -> RegisteredExtension:
        entry = RegisteredExtension(
            client_id=client_id,
            extension_id=payload.extension_id,
            version=payload.version,
            capabilities=tuple(payload.capabilities),
            hosts=tuple(payload.hosts),
            connected_at_ms=int(time.time() * 1000),
        )
        with self._lock:
            self._extensions[client_id] = entry
        return entry

    def unregister(self, client_id: str) -> RegisteredExtension | None:
        with self._lock:
            return self._extensions.pop(client_id, None)

    def list_extensions(self) -> tuple[RegisteredExtension, ...]:
        with self._lock:
            return tuple(self._extensions.values())

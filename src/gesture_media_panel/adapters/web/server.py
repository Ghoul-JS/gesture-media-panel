"""FastAPI + Uvicorn local server: REST API, WebSocket v1.0, CSWSH guard, and MJPEG on-demand."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import socket
import threading
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal

import uvicorn
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError

from gesture_media_panel import __version__
from gesture_media_panel.adapters.persistence.json_config_repository import app_config_to_dict
from gesture_media_panel.adapters.voice import list_input_devices
from gesture_media_panel.adapters.web.extension_bridge import WebSocketExtensionBridge
from gesture_media_panel.adapters.web.origin_guard import build_allowed_origins, is_origin_allowed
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
    UnsupportedVersionError,
    apply_config_patch,
    parse_ws_envelope,
)
from gesture_media_panel.application.telemetry_hub import ClientSubscription, TelemetryHub
from gesture_media_panel.domain.models import (
    AppConfig,
    AudioSessionInfo,
    AudioState,
    FSMState,
    NowPlayingTrack,
    SystemHealthState,
    VolumeConfig,
)
from gesture_media_panel.domain.update_models import UpdateStatus
from gesture_media_panel.ports.audio import AudioController
from gesture_media_panel.ports.config import ConfigRepository
from gesture_media_panel.ports.media import NowPlayingProvider

logger = logging.getLogger(__name__)

_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost"})
_UNAVAILABLE_STREAM_HEALTH: frozenset[SystemHealthState] = frozenset(
    {
        SystemHealthState.PAUSED,
        SystemHealthState.CAMERA_BUSY,
        SystemHealthState.CAMERA_DISCONNECTED,
        SystemHealthState.MODEL_MISSING,
    }
)
_DEFAULT_STATIC_DIR: Path = Path(__file__).resolve().parent / "static"


def _now_ms() -> int:
    return int(time.time() * 1000)


def _audio_state_to_dict(state: AudioState) -> dict[str, Any]:
    return {
        "configured_target": state.configured_target,
        "effective_target": state.effective_target,
        "volume": round(float(state.volume), 3),
        "muted": bool(state.muted),
        "available_sessions": [
            {
                "process_name": s.process_name,
                "display_name": s.display_name,
                "volume": round(float(s.volume), 3),
                "muted": bool(s.muted),
                "active": bool(s.active),
            }
            for s in state.available_sessions
        ],
    }


def _now_playing_to_dict(track: NowPlayingTrack | None) -> dict[str, Any]:
    if track is None or not track.available:
        return {
            "available": False,
            "title": "",
            "artist": "",
            "app_id": "",
            "playback_status": "UNKNOWN",
        }
    return {
        "available": True,
        "title": track.title,
        "artist": track.artist,
        "app_id": track.app_id,
        "playback_status": track.playback_status,
    }


def _safe_list_sessions(audio_controller: AudioController) -> tuple[AudioSessionInfo, ...]:
    try:
        return tuple(audio_controller.list_sessions(force_refresh=True))  # type: ignore[call-arg]
    except TypeError:
        return tuple(audio_controller.list_sessions())
    except Exception as exc:  # noqa: BLE001
        logger.warning("AudioController.list_sessions failed: %s", exc)
        return ()


def _safe_audio_state(audio_controller: AudioController, fallback_target: str) -> AudioState:
    try:
        return audio_controller.get_state()
    except Exception as exc:  # noqa: BLE001
        logger.debug("AudioController.get_state failed: %s", exc)
        return AudioState(
            configured_target=fallback_target,
            effective_target=fallback_target,
            volume=0.5,
            muted=False,
            available_sessions=(),
        )


def _safe_now_playing(provider: NowPlayingProvider | None) -> NowPlayingTrack | None:
    if provider is None or not provider.is_available:
        return None
    try:
        return provider.get_now_playing()
    except Exception as exc:  # noqa: BLE001
        logger.debug("NowPlayingProvider.get_now_playing failed: %s", exc)
        return None


def _public_config_dict(config: AppConfig) -> dict[str, Any]:
    """Serialize AppConfig for HTTP/WS responses while masking secret API keys."""
    data = app_config_to_dict(config)
    voice = data.get("voice")
    if isinstance(voice, dict):
        voice["groq_api_key"] = ""
        voice["groq_api_key_set"] = bool(config.voice.groq_api_key)
        voice["spotify_client_secret"] = ""
        voice["spotify_credentials_set"] = bool(
            config.voice.spotify_client_id and config.voice.spotify_client_secret
        )
    return data


def _default_voice_status(cfg: AppConfig) -> dict[str, Any]:
    vcfg = cfg.voice
    return {
        "enabled": False,
        "state": "OFF",
        "assistant_name": vcfg.assistant_name,
        "stt_available": False,
        "mic_available": False,
        "ptt_hotkey": vcfg.ptt_hotkey,
        "language": vcfg.language,
        "whisper_model": vcfg.whisper_model,
        "stt_provider": vcfg.stt_provider,
        "groq_api_key_set": bool(
            vcfg.groq_api_key or os.environ.get("GROQ_API_KEY", "").strip()
        ),
        "spotify_credentials_set": bool(
            (vcfg.spotify_client_id or os.environ.get("SPOTIFY_CLIENT_ID", "").strip())
            and (vcfg.spotify_client_secret or os.environ.get("SPOTIFY_CLIENT_SECRET", "").strip())
        ),
        "input_device": vcfg.input_device,
        "ducking_enabled": bool(vcfg.ducking_enabled),
        "wake_word_enabled": bool(vcfg.wake_word_enabled),
        "wake_word": vcfg.wake_word,
        "wake_word_mode": vcfg.wake_word_mode,
        "wake_word_threshold": float(vcfg.wake_word_threshold),
        "wake_word_available": False,
        "mic_rms_threshold": float(vcfg.mic_rms_threshold),
        "mic_gain": float(vcfg.mic_gain),
        "tts_enabled": bool(vcfg.tts_enabled),
        "tts_voice": vcfg.tts_voice,
        "tts_available": False,
        "llm_available": False,
        "llm_provider": vcfg.llm_provider,
        "os_actions_available": False,
        "last_transcript": None,
        "last_action": None,
        "last_reply": "",
        "pending_confirmation": None,
    }


_VALID_MODES: frozenset[str] = frozenset({"gestures", "voice", "both", "paused"})


def _is_camera_paused(ctx: WebServerContext) -> bool:
    orch = ctx.vision_orchestrator
    if orch is None:
        return True
    if hasattr(orch, "is_camera_paused"):
        return bool(orch.is_camera_paused)
    if hasattr(orch, "is_paused"):
        return bool(orch.is_paused)
    return not bool(getattr(orch, "camera_enabled", True))


def _resolve_current_mode(
    ctx: WebServerContext,
) -> Literal["gestures", "voice", "both", "paused"]:
    cam_active = not _is_camera_paused(ctx)
    voice_active = bool(ctx.config.voice.enabled)
    if cam_active and voice_active:
        return "both"
    if cam_active:
        return "gestures"
    if voice_active:
        return "voice"
    return "paused"


def _set_camera_active(ctx: WebServerContext, active: bool) -> None:
    orch = ctx.vision_orchestrator
    if orch is None:
        return
    if bool(_is_camera_paused(ctx)) != active:
        return
    if active:
        resume_camera = getattr(orch, "resume_camera", None)
        if callable(resume_camera):
            resume_camera()
            ctx.broadcast_snapshot()
        else:
            ctx.set_camera_enabled(True)
    else:
        pause_camera = getattr(orch, "pause_camera", None)
        if callable(pause_camera):
            pause_camera()
            ctx.telemetry_hub.jpeg_slot.wake_all()
            ctx.broadcast_snapshot()
        else:
            ctx.set_camera_enabled(False)


def _voice_action_to_dict(event: Any) -> dict[str, Any] | None:
    if event is None:
        return None
    if isinstance(event, dict):
        return dict(event)
    risk_val = getattr(event, "risk", None)
    if hasattr(risk_val, "value"):
        risk_val = risk_val.value
    return {
        "transcript": str(getattr(event, "transcript", "")),
        "tool_name": str(getattr(event, "tool_name", "none")),
        "risk": str(risk_val) if risk_val is not None else "SAFE",
        "status": str(getattr(event, "status", "")),
        "summary": str(getattr(event, "summary", "")),
        "timestamp_ms": int(getattr(event, "timestamp_ms", 0)),
        "detail": str(getattr(event, "detail", "")),
    }


def _check_rest_origin(request: Request, ctx: WebServerContext) -> JSONResponse | None:
    """Reject cross-origin browser requests on mutating REST routes (anti-CSWSH/CSRF)."""
    origin = request.headers.get("origin")
    if origin is not None and not is_origin_allowed(
        origin, ctx.active_port, ctx.config.allowed_extension_origins
    ):
        logger.warning("Rejected REST request from unauthorized Origin=%r", origin)
        return JSONResponse(status_code=403, content={"detail": "Forbidden Origin"})
    return None


class WebServerContext:
    """Shared application state wired into FastAPI route handlers."""

    def __init__(
        self,
        *,
        config_repository: ConfigRepository,
        telemetry_hub: TelemetryHub,
        vision_orchestrator: Any,
        audio_controller: AudioController,
        command_dispatcher: Any,
        voice_orchestrator: Any | None = None,
        now_playing_provider: NowPlayingProvider | None = None,
        extension_registry: ExtensionRegistry | None = None,
        extension_bridge: WebSocketExtensionBridge | None = None,
        update_checker: Any | None = None,
        initial_config: AppConfig | None = None,
        active_port: int | None = None,
        shutdown_event: threading.Event | None = None,
        on_config_changed: Callable[[AppConfig], None] | None = None,
        mjpeg_frame_timeout_s: float = 0.5,
        app_version: str = __version__,
    ) -> None:
        self.config_repository = config_repository
        self.telemetry_hub = telemetry_hub
        self.vision_orchestrator = vision_orchestrator
        self.audio_controller = audio_controller
        self.command_dispatcher = command_dispatcher
        self.voice_orchestrator = voice_orchestrator
        self.now_playing_provider = now_playing_provider
        self.extension_registry = extension_registry or ExtensionRegistry()
        self.extension_bridge = extension_bridge or WebSocketExtensionBridge()
        self.update_checker = update_checker
        self.shutdown_event = shutdown_event or threading.Event()
        self.on_config_changed = on_config_changed
        self.mjpeg_frame_timeout_s = max(0.05, float(mjpeg_frame_timeout_s))
        self.app_version = app_version

        self._lock = threading.RLock()
        self._config: AppConfig = (
            initial_config if initial_config is not None else self.config_repository.load()
        )
        self.active_port: int = int(active_port) if active_port is not None else self._config.port

    @property
    def config(self) -> AppConfig:
        with self._lock:
            return self._config

    def set_active_port(self, port: int) -> None:
        with self._lock:
            self.active_port = int(port)

    def current_health(self) -> SystemHealthState:
        return getattr(self.vision_orchestrator, "health", SystemHealthState.OK)

    def current_fsm_state(self) -> FSMState:
        return getattr(self.vision_orchestrator, "fsm_state", FSMState.IDLE)

    def is_camera_enabled(self) -> bool:
        return bool(getattr(self.vision_orchestrator, "camera_enabled", True))

    def get_voice_status(self) -> dict[str, Any]:
        if self.voice_orchestrator is not None:
            return dict(self.voice_orchestrator.get_status())
        return _default_voice_status(self.config)

    def build_snapshot_payload(self) -> dict[str, Any]:
        cfg = self.config
        audio_state = _safe_audio_state(self.audio_controller, cfg.volume.target_app)
        return {
            "health": self.current_health().value,
            "fsm_state": self.current_fsm_state().value,
            "camera_enabled": self.is_camera_enabled(),
            "preview_active": self.telemetry_hub.has_preview_subscribers(),
            "mjpeg_url": "/api/camera/stream",
            "extension_connected": self.extension_registry.is_connected,
            "extension_capabilities": list(self.extension_registry.capabilities),
            "audio": _audio_state_to_dict(audio_state),
            "config": _public_config_dict(cfg),
            "voice": (
                self.get_voice_status()
                if self.voice_orchestrator is not None
                else self.telemetry_hub.get_voice_snapshot()
            ),
        }

    def broadcast_snapshot(self) -> None:
        cfg = self.config
        audio_state = _safe_audio_state(self.audio_controller, cfg.volume.target_app)
        self.telemetry_hub.publish_state_snapshot(
            health=self.current_health(),
            fsm_state=self.current_fsm_state(),
            camera_enabled=self.is_camera_enabled(),
            preview_active=self.telemetry_hub.has_preview_subscribers(),
            audio_state=audio_state,
            config=cfg,
            extension_connected=self.extension_registry.is_connected,
            extension_capabilities=self.extension_registry.capabilities,
        )

    def apply_and_persist_config(self, new_config: AppConfig) -> AppConfig:
        with self._lock:
            prev_config = self._config
            self.config_repository.save(new_config)
            self._config = new_config

        update_vision = getattr(self.vision_orchestrator, "update_config", None)
        if callable(update_vision):
            update_vision(new_config)

        update_dispatcher = getattr(self.command_dispatcher, "update_config", None)
        if callable(update_dispatcher):
            update_dispatcher(new_config)

        if self.voice_orchestrator is not None:
            update_voice = getattr(self.voice_orchestrator, "update_config", None)
            if callable(update_voice):
                update_voice(new_config)

        if (
            prev_config.volume.target_app != new_config.volume.target_app
            or prev_config.volume.fallback_to_master != new_config.volume.fallback_to_master
        ):
            select_fn = getattr(self.command_dispatcher, "select_audio_target", None)
            if callable(select_fn):
                select_fn(
                    new_config.volume.target_app,
                    fallback_to_master=new_config.volume.fallback_to_master,
                )
            else:
                self.audio_controller.select_target(
                    new_config.volume.target_app,
                    fallback_to_master=new_config.volume.fallback_to_master,
                )

        if self.on_config_changed is not None:
            try:
                self.on_config_changed(new_config)
            except Exception as exc:  # noqa: BLE001
                logger.debug("on_config_changed callback raised: %s", exc)

        self.broadcast_snapshot()
        return new_config

    def reset_config(self) -> AppConfig:
        defaults = self.config_repository.reset_defaults()
        with self._lock:
            self._config = defaults

        update_vision = getattr(self.vision_orchestrator, "update_config", None)
        if callable(update_vision):
            update_vision(defaults)

        update_dispatcher = getattr(self.command_dispatcher, "update_config", None)
        if callable(update_dispatcher):
            update_dispatcher(defaults)

        if self.voice_orchestrator is not None:
            update_voice = getattr(self.voice_orchestrator, "update_config", None)
            if callable(update_voice):
                update_voice(defaults)

        select_fn = getattr(self.command_dispatcher, "select_audio_target", None)
        if callable(select_fn):
            select_fn(
                defaults.volume.target_app,
                fallback_to_master=defaults.volume.fallback_to_master,
            )
        else:
            self.audio_controller.select_target(
                defaults.volume.target_app,
                fallback_to_master=defaults.volume.fallback_to_master,
            )

        if self.on_config_changed is not None:
            try:
                self.on_config_changed(defaults)
            except Exception as exc:  # noqa: BLE001
                logger.debug("on_config_changed callback raised: %s", exc)

        self.broadcast_snapshot()
        return defaults

    def select_audio_target(
        self,
        target_app: str,
        *,
        fallback_to_master: bool | None = None,
    ) -> AudioState:
        cleaned_target = target_app.strip()
        if not cleaned_target:
            raise ValueError("target_app must be a non-empty string")

        cfg = self.config
        effective_fallback = (
            cfg.volume.fallback_to_master
            if fallback_to_master is None
            else bool(fallback_to_master)
        )
        updated_volume = VolumeConfig(
            target_app=cleaned_target,
            fallback_to_master=effective_fallback,
            vertical_span=cfg.volume.vertical_span,
            deadzone_y=cfg.volume.deadzone_y,
            min_step_scalar=cfg.volume.min_step_scalar,
            min_emit_interval_ms=cfg.volume.min_emit_interval_ms,
        )
        new_config = replace(cfg, volume=updated_volume)
        self.apply_and_persist_config(new_config)
        return _safe_audio_state(self.audio_controller, cleaned_target)

    def set_camera_enabled(self, enabled: bool | None) -> bool:
        if enabled is None:
            new_state = bool(self.vision_orchestrator.toggle_pause())
        elif enabled:
            if (
                not self.is_camera_enabled()
                or self.current_health() != SystemHealthState.OK
                or self.current_fsm_state() == FSMState.DISABLED
            ):
                self.vision_orchestrator.resume()
            new_state = True
        else:
            self.vision_orchestrator.pause()
            new_state = False

        if not new_state:
            self.telemetry_hub.jpeg_slot.wake_all()
        self.broadcast_snapshot()
        return new_state


def _make_error_envelope(
    *,
    code: str,
    message: str,
    health: SystemHealthState,
    severity: str = "warning",
    recoverable: bool = True,
    retry_in_ms: int = 0,
) -> dict[str, Any]:
    return {
        "v": PROTOCOL_VERSION,
        "type": "error/status",
        "ts": _now_ms(),
        "source": "core",
        "payload": {
            "severity": severity,
            "health": health.value,
            "code": code,
            "message": message,
            "recoverable": recoverable,
            "retry_in_ms": retry_in_ms,
        },
    }


async def _deny_websocket_origin(websocket: WebSocket, origin: str | None) -> None:
    logger.warning("Rejected CSWSH WebSocket handshake from unauthorized Origin=%r", origin)
    if hasattr(websocket, "send_denial_response"):
        try:
            await websocket.send_denial_response(
                PlainTextResponse("Forbidden WebSocket Origin", status_code=403)
            )
            return
        except Exception:  # noqa: BLE001 — fallback to policy violation close if unsupported
            pass
    await websocket.close(code=1008)


async def _ws_sender_loop(websocket: WebSocket, sub: ClientSubscription) -> None:
    """Drain control_queue with strict priority ahead of high-frequency telemetry_queue."""
    while True:
        # Always flush pending control messages before touching telemetry
        while not sub.control_queue.empty():
            ctrl_msg = sub.control_queue.get_nowait()
            await websocket.send_text(ctrl_msg)

        ctrl_task = asyncio.create_task(sub.control_queue.get())
        telem_task = asyncio.create_task(sub.telemetry_queue.get())
        try:
            done, pending = await asyncio.wait(
                {ctrl_task, telem_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
        except asyncio.CancelledError:
            ctrl_task.cancel()
            telem_task.cancel()
            raise

        for task in pending:
            task.cancel()

        # Deliver control first if both completed simultaneously
        if ctrl_task in done:
            await websocket.send_text(ctrl_task.result())
        if telem_task in done:
            await websocket.send_text(telem_task.result())


def create_web_app(
    *,
    config_repository: ConfigRepository,
    telemetry_hub: TelemetryHub,
    vision_orchestrator: Any,
    audio_controller: AudioController,
    command_dispatcher: Any,
    voice_orchestrator: Any | None = None,
    now_playing_provider: NowPlayingProvider | None = None,
    extension_registry: ExtensionRegistry | None = None,
    extension_bridge: WebSocketExtensionBridge | None = None,
    update_checker: Any | None = None,
    initial_config: AppConfig | None = None,
    port: int | None = None,
    shutdown_event: threading.Event | None = None,
    on_config_changed: Callable[[AppConfig], None] | None = None,
    static_dir: Path | None = None,
    mjpeg_frame_timeout_s: float = 0.5,
    app_version: str = __version__,
) -> FastAPI:
    """Build the local FastAPI application with strict loopback/CSWSH security."""
    ctx = WebServerContext(
        config_repository=config_repository,
        telemetry_hub=telemetry_hub,
        vision_orchestrator=vision_orchestrator,
        audio_controller=audio_controller,
        command_dispatcher=command_dispatcher,
        voice_orchestrator=voice_orchestrator,
        now_playing_provider=now_playing_provider,
        extension_registry=extension_registry,
        extension_bridge=extension_bridge,
        update_checker=update_checker,
        initial_config=initial_config,
        active_port=port,
        shutdown_event=shutdown_event,
        on_config_changed=on_config_changed,
        mjpeg_frame_timeout_s=mjpeg_frame_timeout_s,
        app_version=app_version,
    )

    app = FastAPI(
        title="Gesture Media Panel",
        version=app_version,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.ctx = ctx

    # Strict local-only CORS allowlist — NEVER wildcard '*' (UI-REQ-01)
    allowed_cors_origins = sorted(
        build_allowed_origins(ctx.active_port, ctx.config.allowed_extension_origins)
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=allowed_cors_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT"],
        allow_headers=["Content-Type"],
    )

    resolved_static_dir = Path(static_dir) if static_dir is not None else _DEFAULT_STATIC_DIR
    if resolved_static_dir.is_dir():
        app.mount("/static", StaticFiles(directory=str(resolved_static_dir)), name="static")

    @app.get("/", include_in_schema=False)
    async def serve_panel_index() -> Any:
        index_file = resolved_static_dir / "index.html"
        if not index_file.is_file():
            raise HTTPException(status_code=404, detail="Web panel index.html not found")
        return FileResponse(
            index_file,
            media_type="text/html; charset=utf-8",
            headers={"Cache-Control": "no-cache"},
        )

    @app.get("/api/status")
    async def get_status() -> dict[str, Any]:
        cfg = ctx.config
        audio_state = _safe_audio_state(ctx.audio_controller, cfg.volume.target_app)
        track = _safe_now_playing(ctx.now_playing_provider)
        smtc_available = bool(
            ctx.now_playing_provider is not None and ctx.now_playing_provider.is_available
        )
        payload: dict[str, Any] = {
            "mode": _resolve_current_mode(ctx),
            "health": ctx.current_health().value,
            "fsm_state": ctx.current_fsm_state().value,
            "camera_enabled": ctx.is_camera_enabled(),
            "preview_active": ctx.telemetry_hub.has_preview_subscribers(),
            "audio": _audio_state_to_dict(audio_state),
            "smtc_available": smtc_available,
            "now_playing": _now_playing_to_dict(track),
            "extension_connected": ctx.extension_registry.is_connected,
            "extension_capabilities": list(ctx.extension_registry.capabilities),
            "ws_clients": ctx.telemetry_hub.ws_client_count,
            "mjpeg_subscribers": ctx.telemetry_hub.mjpeg_subscribers,
            "version": ctx.app_version,
        }
        if ctx.voice_orchestrator is not None:
            payload["voice"] = ctx.voice_orchestrator.get_status()
        return payload

    @app.get("/api/updates/status")
    async def get_updates_status() -> dict[str, Any]:
        if ctx.update_checker is None:
            return UpdateStatus(status="idle", current_version=ctx.app_version).to_dict()
        status = ctx.update_checker.get_status()
        return status.to_dict() if hasattr(status, "to_dict") else dict(status)

    @app.post("/api/updates/check")
    async def post_updates_check(request: Request) -> JSONResponse:
        denied = _check_rest_origin(request, ctx)
        if denied is not None:
            return denied
        if ctx.update_checker is None:
            return JSONResponse(
                status_code=503,
                content=UpdateStatus(
                    status="error",
                    current_version=ctx.app_version,
                    error="Verificador de actualizaciones no disponible.",
                ).to_dict(),
            )
        status = await asyncio.to_thread(ctx.update_checker.check_now)
        payload = status.to_dict() if hasattr(status, "to_dict") else dict(status)
        return JSONResponse(status_code=200, content=payload)

    @app.get("/api/mode")
    async def get_mode() -> dict[str, Any]:
        return {
            "mode": _resolve_current_mode(ctx),
            "camera_paused": _is_camera_paused(ctx),
            "voice_enabled": bool(ctx.config.voice.enabled),
        }

    @app.post("/api/mode")
    async def post_mode(request: Request) -> JSONResponse:
        denied = _check_rest_origin(request, ctx)
        if denied is not None:
            return denied
        try:
            raw_body = await request.json()
        except Exception as exc:  # noqa: BLE001
            return JSONResponse(status_code=422, content={"detail": f"Invalid JSON body: {exc}"})

        mode = raw_body.get("mode") if isinstance(raw_body, dict) else None
        if not isinstance(mode, str) or mode not in _VALID_MODES:
            return JSONResponse(
                status_code=422,
                content={
                    "detail": (
                        "Field 'mode' must be one of 'gestures', 'voice', 'both', or 'paused'."
                    )
                },
            )

        want_camera = mode in ("gestures", "both")
        want_voice = mode in ("voice", "both")
        if bool(_is_camera_paused(ctx)) == want_camera:
            _set_camera_active(ctx, want_camera)

        cfg = ctx.config
        if bool(cfg.voice.enabled) != want_voice:
            updated_voice = replace(cfg.voice, enabled=want_voice)
            ctx.apply_and_persist_config(replace(cfg, voice=updated_voice))

        resolved = _resolve_current_mode(ctx)
        return JSONResponse(
            status_code=200,
            content={
                "mode": resolved,
                "camera_paused": _is_camera_paused(ctx),
                "voice_enabled": bool(ctx.config.voice.enabled),
            },
        )

    @app.get("/api/voice/status")
    async def get_voice_status() -> dict[str, Any]:
        return ctx.get_voice_status()

    @app.get("/api/voice/devices")
    async def get_voice_devices() -> dict[str, Any]:
        return {"devices": list_input_devices()}

    @app.post("/api/voice/listen")
    async def post_voice_listen(request: Request) -> JSONResponse:
        denied = _check_rest_origin(request, ctx)
        if denied is not None:
            return denied
        if ctx.voice_orchestrator is None:
            return JSONResponse(
                status_code=503,
                content={"detail": "Voice assistant is not available."},
            )
        started = bool(ctx.voice_orchestrator.trigger_listen_async(source="web_ui"))
        return JSONResponse(
            status_code=200,
            content={
                "started": started,
                "status": ctx.voice_orchestrator.get_status(),
            },
        )

    @app.post("/api/voice/command")
    async def post_voice_command(request: Request) -> JSONResponse:
        denied = _check_rest_origin(request, ctx)
        if denied is not None:
            return denied
        if ctx.voice_orchestrator is None:
            return JSONResponse(
                status_code=503,
                content={"detail": "Voice assistant is not available."},
            )
        try:
            raw_body = await request.json()
        except Exception as exc:  # noqa: BLE001
            return JSONResponse(status_code=422, content={"detail": f"Invalid JSON body: {exc}"})

        if not isinstance(raw_body, dict) or not isinstance(raw_body.get("text"), str):
            return JSONResponse(
                status_code=422,
                content={"detail": "Field 'text' must be a non-empty string."},
            )
        raw_text = raw_body["text"]
        cleaned_text = raw_text.strip()
        if not cleaned_text or len(raw_text) > 300:
            return JSONResponse(
                status_code=422,
                content={"detail": "Field 'text' must be between 1 and 300 characters."},
            )

        event = ctx.voice_orchestrator.trigger_text_command(cleaned_text)
        return JSONResponse(
            status_code=200,
            content={
                "action": _voice_action_to_dict(event),
                "status": ctx.voice_orchestrator.get_status(),
            },
        )

    @app.post("/api/voice/confirm")
    async def post_voice_confirm(request: Request) -> JSONResponse:
        denied = _check_rest_origin(request, ctx)
        if denied is not None:
            return denied
        if ctx.voice_orchestrator is None:
            return JSONResponse(
                status_code=503,
                content={"detail": "Voice assistant is not available."},
            )
        try:
            raw_body = await request.json()
        except Exception as exc:  # noqa: BLE001
            return JSONResponse(status_code=422, content={"detail": f"Invalid JSON body: {exc}"})

        decision = raw_body.get("decision") if isinstance(raw_body, dict) else None
        if decision not in ("confirm", "cancel"):
            return JSONResponse(
                status_code=422,
                content={"detail": "Field 'decision' must be 'confirm' or 'cancel'."},
            )

        event = ctx.voice_orchestrator.resolve_pending_confirmation(decision)
        return JSONResponse(
            status_code=200,
            content={
                "action": _voice_action_to_dict(event),
                "status": ctx.voice_orchestrator.get_status(),
            },
        )

    @app.get("/api/config")
    async def get_config() -> dict[str, Any]:
        return _public_config_dict(ctx.config)

    @app.put("/api/config")
    async def put_config(request: Request) -> JSONResponse:
        try:
            raw_body = await request.json()
        except Exception as exc:  # noqa: BLE001
            return JSONResponse(status_code=422, content={"detail": f"Invalid JSON body: {exc}"})

        try:
            patch = ConfigUpdatePayload.model_validate(raw_body)
            updated = apply_config_patch(ctx.config, patch)
        except ValidationError as exc:
            return JSONResponse(status_code=422, content={"detail": exc.errors()})
        except ValueError as exc:
            return JSONResponse(status_code=422, content={"detail": str(exc)})

        saved = ctx.apply_and_persist_config(updated)
        return JSONResponse(status_code=200, content=_public_config_dict(saved))

    @app.post("/api/config/reset")
    async def post_config_reset() -> dict[str, Any]:
        defaults = ctx.reset_config()
        return _public_config_dict(defaults)

    @app.get("/api/audio/sessions")
    async def get_audio_sessions() -> dict[str, Any]:
        cfg = ctx.config
        sessions = _safe_list_sessions(ctx.audio_controller)
        audio_state = _safe_audio_state(ctx.audio_controller, cfg.volume.target_app)

        session_entries: list[dict[str, Any]] = [
            {
                "process_name": "master",
                "display_name": "System Master",
                "volume": round(float(audio_state.volume), 3),
                "muted": bool(audio_state.muted),
                "active": True,
                "is_master": True,
            }
        ]
        for s in sessions:
            session_entries.append(
                {
                    "process_name": s.process_name,
                    "display_name": s.display_name,
                    "volume": round(float(s.volume), 3),
                    "muted": bool(s.muted),
                    "active": bool(s.active),
                    "is_master": False,
                }
            )
        return {
            "configured_target": audio_state.configured_target,
            "effective_target": audio_state.effective_target,
            "fallback_to_master": cfg.volume.fallback_to_master,
            "sessions": session_entries,
        }

    @app.post("/api/audio/mute")
    async def post_audio_mute() -> dict[str, Any]:
        cfg = ctx.config
        ctx.audio_controller.toggle_mute(
            cfg.volume.target_app,
            fallback_to_master=cfg.volume.fallback_to_master,
        )
        audio_state = _safe_audio_state(ctx.audio_controller, cfg.volume.target_app)
        ctx.broadcast_snapshot()
        return _audio_state_to_dict(audio_state)

    @app.post("/api/audio/volume")
    async def post_audio_volume(request: Request) -> JSONResponse:
        denied = _check_rest_origin(request, ctx)
        if denied is not None:
            return denied
        try:
            raw_body = await request.json()
        except Exception as exc:  # noqa: BLE001
            return JSONResponse(status_code=422, content={"detail": f"Invalid JSON body: {exc}"})

        if not isinstance(raw_body, dict):
            return JSONResponse(
                status_code=422,
                content={"detail": "Body must be a JSON object."},
            )

        has_level = "level_percent" in raw_body and raw_body["level_percent"] is not None
        has_muted = "muted" in raw_body and raw_body["muted"] is not None
        if not has_level and not has_muted:
            return JSONResponse(
                status_code=422,
                content={"detail": "Provide 'level_percent' (0..100) and/or 'muted' (bool)."},
            )

        cfg = ctx.config
        raw_target = raw_body.get("target_app")
        if raw_target is None:
            target_app = cfg.volume.target_app
        elif isinstance(raw_target, str) and raw_target.strip():
            target_app = raw_target.strip()
        else:
            return JSONResponse(
                status_code=422,
                content={"detail": "Field 'target_app' must be a non-empty string or null."},
            )

        if has_level:
            raw_level = raw_body["level_percent"]
            if isinstance(raw_level, bool) or not isinstance(raw_level, (int, float)):
                return JSONResponse(
                    status_code=422,
                    content={"detail": "Field 'level_percent' must be a number in [0, 100]."},
                )
            level_percent = float(raw_level)
            if not (0.0 <= level_percent <= 100.0):
                return JSONResponse(
                    status_code=422,
                    content={"detail": "Field 'level_percent' must be within [0, 100]."},
                )
            level_scalar = max(0.0, min(1.0, round(level_percent / 100.0, 4)))
            ctx.audio_controller.set_volume(
                level_scalar,
                target_app=target_app,
                fallback_to_master=cfg.volume.fallback_to_master,
            )

        if has_muted:
            raw_muted = raw_body["muted"]
            if not isinstance(raw_muted, bool):
                return JSONResponse(
                    status_code=422,
                    content={"detail": "Field 'muted' must be a boolean."},
                )
            ctx.audio_controller.set_mute(
                raw_muted,
                target_app=target_app,
                fallback_to_master=cfg.volume.fallback_to_master,
            )

        audio_state = _safe_audio_state(ctx.audio_controller, target_app)
        ctx.broadcast_snapshot()
        return JSONResponse(status_code=200, content=_audio_state_to_dict(audio_state))

    @app.post("/api/audio/target")
    async def post_audio_target(payload: AudioSelectTargetPayload) -> JSONResponse:
        try:
            audio_state = ctx.select_audio_target(
                payload.target_app,
                fallback_to_master=payload.fallback_to_master,
            )
        except ValueError as exc:
            return JSONResponse(status_code=422, content={"detail": str(exc)})
        return JSONResponse(status_code=200, content=_audio_state_to_dict(audio_state))

    @app.post("/api/camera/pause")
    async def post_camera_pause() -> dict[str, Any]:
        ctx.set_camera_enabled(False)
        return {
            "camera_enabled": False,
            "health": ctx.current_health().value,
            "fsm_state": ctx.current_fsm_state().value,
        }

    @app.post("/api/camera/resume")
    async def post_camera_resume() -> dict[str, Any]:
        ctx.set_camera_enabled(True)
        return {
            "camera_enabled": True,
            "health": ctx.current_health().value,
            "fsm_state": ctx.current_fsm_state().value,
        }

    @app.post("/api/camera/toggle")
    async def post_camera_toggle() -> dict[str, Any]:
        enabled = ctx.set_camera_enabled(None)
        return {
            "camera_enabled": enabled,
            "health": ctx.current_health().value,
            "fsm_state": ctx.current_fsm_state().value,
        }

    @app.get("/api/camera/stream")
    async def stream_camera_mjpeg(request: Request) -> Any:
        health = ctx.current_health()
        if not ctx.is_camera_enabled() or health in _UNAVAILABLE_STREAM_HEALTH:
            return JSONResponse(
                status_code=503,
                content={
                    "detail": f"Camera stream unavailable while state is {health.value}.",
                    "health": health.value,
                },
            )

        async def _mjpeg_generator() -> AsyncIterator[bytes]:
            ctx.telemetry_hub.acquire_preview()
            try:
                last_version = 0
                while not ctx.shutdown_event.is_set():
                    if await request.is_disconnected():
                        break
                    current_health = ctx.current_health()
                    if not ctx.is_camera_enabled() or current_health in _UNAVAILABLE_STREAM_HEALTH:
                        break
                    frame = await ctx.telemetry_hub.jpeg_slot.wait_for_frame(
                        last_version,
                        timeout_s=ctx.mjpeg_frame_timeout_s,
                    )
                    if frame is None:
                        continue
                    jpeg_bytes, _ts_ms, version = frame
                    last_version = version
                    header = (
                        b"--frame\r\n"
                        b"Content-Type: image/jpeg\r\n"
                        b"Content-Length: "
                        + str(len(jpeg_bytes)).encode("ascii")
                        + b"\r\n\r\n"
                    )
                    yield header + jpeg_bytes + b"\r\n"
            except asyncio.CancelledError:
                raise
            finally:
                ctx.telemetry_hub.release_preview()

        return StreamingResponse(
            _mjpeg_generator(),
            media_type="multipart/x-mixed-replace; boundary=frame",
            headers={
                "Cache-Control": "no-store, no-cache, must-revalidate",
                "Pragma": "no-cache",
            },
        )

    @app.websocket("/ws/v1")
    async def websocket_v1(websocket: WebSocket) -> None:
        origin = websocket.headers.get("origin")
        if not is_origin_allowed(origin, ctx.active_port, ctx.config.allowed_extension_origins):
            await _deny_websocket_origin(websocket, origin)
            return

        await websocket.accept()
        loop = asyncio.get_running_loop()
        # Register with empty channel list until client/hello or extension/register handshake
        sub = ctx.telemetry_hub.register_client(loop=loop, role="panel", subscribed=())
        sender_task = asyncio.create_task(_ws_sender_loop(websocket, sub))

        try:
            while not ctx.shutdown_event.is_set():
                raw_text = await websocket.receive_text()
                await _handle_ws_message(ctx, sub, raw_text, websocket=websocket)
        except WebSocketDisconnect:
            pass
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.debug("WebSocket client %s closed due to error: %s", sub.client_id, exc)
        finally:
            ctx.extension_bridge.detach(websocket)
            sender_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await sender_task
            ctx.telemetry_hub.unregister_client(sub.client_id)
            removed_ext = ctx.extension_registry.unregister(sub.client_id)
            if removed_ext is not None:
                ctx.broadcast_snapshot()

    return app


async def _handle_ws_message(
    ctx: WebServerContext,
    sub: ClientSubscription,
    raw_text: str,
    *,
    websocket: WebSocket | None = None,
) -> None:
    def _reply_error(code: str, message: str, *, severity: str = "warning") -> None:
        envelope = _make_error_envelope(
            code=code,
            message=message,
            health=ctx.current_health(),
            severity=severity,
        )
        ctx.telemetry_hub.send_direct_control(
            sub.client_id,
            envelope["type"],
            envelope["payload"],
            ts_ms=envelope["ts"],
        )

    try:
        decoded = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        _reply_error("INVALID_SCHEMA", f"Malformed JSON payload: {exc.msg}")
        return

    try:
        envelope = parse_ws_envelope(decoded)
    except UnsupportedVersionError as exc:
        _reply_error("UNSUPPORTED_VERSION", str(exc))
        return
    except InvalidSchemaError as exc:
        _reply_error("INVALID_SCHEMA", str(exc))
        return

    msg_type = envelope.type

    if msg_type == "client/hello":
        try:
            hello = ClientHelloPayload.model_validate(envelope.payload)
        except ValidationError as exc:
            _reply_error(
                "INVALID_SCHEMA",
                f"Invalid client/hello payload: {exc.errors()[0]['msg']}",
            )
            return
        subscribed = [ch for ch in hello.subscribe if ch in SUBSCRIBABLE_CHANNELS]
        if not subscribed:
            subscribed = sorted(SUBSCRIBABLE_CHANNELS)
        ctx.telemetry_hub.update_client_subscription(
            sub.client_id,
            role=hello.role,
            subscribed=subscribed,
        )
        ctx.telemetry_hub.send_direct_control(
            sub.client_id,
            "server/ack",
            {
                "role": hello.role,
                "protocol_version": PROTOCOL_VERSION,
                "subscribed": subscribed,
            },
        )
        ctx.telemetry_hub.send_direct_control(
            sub.client_id,
            "state/snapshot",
            ctx.build_snapshot_payload(),
        )
        if "media/now_playing" in subscribed:
            track = _safe_now_playing(ctx.now_playing_provider)
            ctx.telemetry_hub.send_direct_control(
                sub.client_id,
                "media/now_playing",
                _now_playing_to_dict(track),
            )
        return

    if msg_type == "extension/register":
        try:
            reg = ExtensionRegisterPayload.model_validate(envelope.payload)
        except ValidationError as exc:
            _reply_error(
                "INVALID_SCHEMA",
                f"Invalid extension/register payload: {exc.errors()[0]['msg']}",
            )
            return
        entry = ctx.extension_registry.register(sub.client_id, reg)
        if websocket is not None:
            ctx.extension_bridge.attach(
                websocket,
                asyncio.get_running_loop(),
                extension_id=entry.extension_id,
                capabilities=entry.capabilities,
            )
            set_scrub_fn = getattr(ctx.command_dispatcher, "set_extension_scrub_controller", None)
            if callable(set_scrub_fn):
                set_scrub_fn(ctx.extension_bridge)
        subscribed = [ch for ch in reg.subscribe if ch in SUBSCRIBABLE_CHANNELS]
        if not subscribed:
            subscribed = ["event/gesture", "state/snapshot", "media/now_playing"]
        ctx.telemetry_hub.update_client_subscription(
            sub.client_id,
            role="browser_extension",
            subscribed=subscribed,
        )
        ctx.telemetry_hub.send_direct_control(
            sub.client_id,
            "server/ack",
            {
                "role": "browser_extension",
                "protocol_version": PROTOCOL_VERSION,
                "subscribed": subscribed,
                "extension_id": entry.extension_id,
                "capabilities": list(entry.capabilities),
            },
        )
        ctx.broadcast_snapshot()
        return

    if msg_type == "config/update":
        try:
            patch = ConfigUpdatePayload.model_validate(envelope.payload)
            updated = apply_config_patch(ctx.config, patch)
        except ValidationError as exc:
            _reply_error(
                "CONFIG_INVALID",
                f"Configuration schema invalid: {exc.errors()[0]['msg']}",
            )
            return
        except ValueError as exc:
            _reply_error("CONFIG_INVALID", str(exc))
            return
        ctx.apply_and_persist_config(updated)
        return

    if msg_type == "camera/toggle":
        try:
            toggle = CameraTogglePayload.model_validate(envelope.payload)
        except ValidationError as exc:
            _reply_error(
                "INVALID_SCHEMA",
                f"Invalid camera/toggle payload: {exc.errors()[0]['msg']}",
            )
            return
        ctx.set_camera_enabled(toggle.enabled)
        return

    if msg_type == "camera/preview":
        try:
            _ = CameraPreviewPayload.model_validate(envelope.payload)
        except ValidationError as exc:
            _reply_error(
                "INVALID_SCHEMA",
                f"Invalid camera/preview payload: {exc.errors()[0]['msg']}",
            )
            return
        ctx.broadcast_snapshot()
        return

    if msg_type == "audio/select_target":
        try:
            sel = AudioSelectTargetPayload.model_validate(envelope.payload)
            ctx.select_audio_target(
                sel.target_app,
                fallback_to_master=sel.fallback_to_master,
            )
        except ValidationError as exc:
            _reply_error(
                "INVALID_SCHEMA",
                f"Invalid audio/select_target payload: {exc.errors()[0]['msg']}",
            )
            return
        except ValueError as exc:
            _reply_error("CONFIG_INVALID", str(exc))
            return
        return

    _reply_error("INVALID_MESSAGE", f"Unknown WebSocket message type '{msg_type}'.")


class UvicornServerRunner:
    """Runs FastAPI inside a dedicated UvicornServer thread bound strictly to loopback."""

    def __init__(
        self,
        app: FastAPI,
        *,
        host: str = "127.0.0.1",
        port: int = 8765,
        auto_port_fallback: bool = False,
        max_port_probes: int = 10,
        log_level: str = "warning",
    ) -> None:
        if host not in _LOOPBACK_HOSTS:
            raise ValueError(
                f"Refusing to bind web server to non-loopback host '{host}'. "
                "Only '127.0.0.1' or 'localhost' is permitted (UI-REQ-01)."
            )
        if not (1 <= int(port) <= 65535):
            raise ValueError(f"Invalid port: {port}")

        self._app = app
        self._host = "127.0.0.1" if host == "127.0.0.1" else host
        self._requested_port = int(port)
        self._active_port = int(port)
        self._auto_port_fallback = bool(auto_port_fallback)
        self._max_port_probes = max(1, int(max_port_probes))
        self._log_level = log_level

        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        self._started_event = threading.Event()
        self._startup_error: BaseException | None = None
        self._lock = threading.Lock()

    @property
    def host(self) -> str:
        return self._host

    @property
    def port(self) -> int:
        return self._active_port

    @property
    def url(self) -> str:
        return f"http://{self._host}:{self._active_port}/"

    @property
    def is_running(self) -> bool:
        thread = self._thread
        server = self._server
        return (
            thread is not None
            and thread.is_alive()
            and server is not None
            and bool(getattr(server, "started", False))
        )

    @property
    def uvicorn_server(self) -> uvicorn.Server | None:
        return self._server

    def _bind_listening_socket(self) -> socket.socket:
        candidates = (
            range(self._requested_port, min(65536, self._requested_port + self._max_port_probes))
            if self._auto_port_fallback
            else (self._requested_port,)
        )
        last_err: OSError | None = None
        for candidate_port in candidates:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.bind((self._host, candidate_port))
                sock.listen(64)
                sock.setblocking(False)
                self._active_port = candidate_port
                ctx = getattr(self._app.state, "ctx", None)
                if ctx is not None and hasattr(ctx, "set_active_port"):
                    ctx.set_active_port(candidate_port)
                return sock
            except OSError as exc:
                last_err = exc
                sock.close()

        raise RuntimeError(
            f"Unable to bind Gesture Media Panel server on {self._host}:{self._requested_port} "
            f"(port already in use or unavailable): {last_err}"
        ) from last_err

    def start(self, *, startup_timeout_s: float = 3.0) -> int:
        """Start UvicornServer in a dedicated thread; returns bound port or raises RuntimeError."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return self._active_port

            sock = self._bind_listening_socket()
            self._started_event.clear()
            self._startup_error = None

            config = uvicorn.Config(
                app=self._app,
                host=self._host,
                port=self._active_port,
                log_level=self._log_level,
                log_config=None,
                use_colors=False,
                access_log=False,
                lifespan="off",
            )
            server = uvicorn.Server(config)
            # Disable uvicorn's own signal handlers since Composition Root owns MainThread signals
            server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
            self._server = server

            def _serve() -> None:
                try:
                    asyncio.run(self._run_server(server, sock))
                except BaseException as exc:  # noqa: BLE001
                    self._startup_error = exc
                    self._started_event.set()
                finally:
                    with contextlib.suppress(OSError):
                        sock.close()

            self._thread = threading.Thread(
                target=_serve,
                name="UvicornServer",
                daemon=True,
            )
            self._thread.start()

        # Poll briefly until server.started becomes True or startup fails
        deadline = time.monotonic() + startup_timeout_s
        while time.monotonic() < deadline:
            if self._startup_error is not None:
                raise RuntimeError(
                    f"Uvicorn server failed to start on {self._host}:{self._active_port}: "
                    f"{self._startup_error}"
                ) from self._startup_error
            if self._server is not None and self._server.started:
                break
            if self._thread is not None and not self._thread.is_alive():
                break
            time.sleep(0.01)

        logger.info("Local web panel listening on %s", self.url)
        return self._active_port

    async def _run_server(self, server: uvicorn.Server, sock: socket.socket) -> None:
        self._started_event.set()
        await server.serve(sockets=[sock])

    def stop(self, *, timeout_s: float = 2.0) -> None:
        """Signal server.should_exit = True, wake MJPEG waiters, and join server thread."""
        ctx = getattr(self._app.state, "ctx", None)
        if ctx is not None:
            ctx.shutdown_event.set()
            ctx.telemetry_hub.jpeg_slot.wake_all()

        server = self._server
        if server is not None:
            server.should_exit = True

        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout_s)
        self._thread = None
        self._server = None

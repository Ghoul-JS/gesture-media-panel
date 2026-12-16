"""Atomic, schema-validated JSON persistence for AppConfig (UI-REQ-08)."""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import fields
from pathlib import Path
from typing import Any

from gesture_media_panel.domain.models import (
    AppConfig,
    CameraConfig,
    GestureThresholds,
    GestureType,
    MediaCommand,
    VolumeConfig,
    default_gesture_map,
)
from gesture_media_panel.domain.voice_models import VoiceConfig

logger = logging.getLogger(__name__)

CONFIG_PATH_ENV_VAR: str = "GMP_CONFIG_PATH"
DEFAULT_APP_DIR_NAME: str = "gesture-media-panel"
DEFAULT_CONFIG_FILENAME: str = "config.json"
SUPPORTED_SCHEMA_VERSION: int = 1
LEGACY_RETIRED_GROQ_LLM_MODEL: str = "llama-3.3-70b-versatile"


def resolve_app_data_dir(
    *,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Resolve %LOCALAPPDATA%\\gesture-media-panel (or home fallback)."""
    environ = env if env is not None else os.environ
    local_app_data = environ.get("LOCALAPPDATA", "").strip()
    base_dir = Path(local_app_data) if local_app_data else Path.home() / "AppData" / "Local"
    return base_dir / DEFAULT_APP_DIR_NAME


def resolve_default_config_path(
    *,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Resolve config path from GMP_CONFIG_PATH override or %LOCALAPPDATA%\\gesture-media-panel."""
    environ = env if env is not None else os.environ
    override = environ.get(CONFIG_PATH_ENV_VAR, "").strip()
    if override:
        return Path(override)
    return resolve_app_data_dir(env=environ) / DEFAULT_CONFIG_FILENAME


def _require_bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"Field '{name}' must be a boolean, got {type(value).__name__}")
    return value


def _require_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"Field '{name}' must be an integer, got {type(value).__name__}")
    return int(value)


def _require_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"Field '{name}' must be a number, got {type(value).__name__}")
    return float(value)


def _require_str(value: Any, name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"Field '{name}' must be a string, got {type(value).__name__}")
    return value


def _require_mapping(value: Any, name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError(f"Section '{name}' must be a JSON object, got {type(value).__name__}")
    return value


def _parse_camera_config(data: Mapping[str, Any]) -> CameraConfig:
    defaults = CameraConfig()
    return CameraConfig(
        device_index=_require_int(
            data.get("device_index", defaults.device_index),
            "camera.device_index",
        ),
        width=_require_int(data.get("width", defaults.width), "camera.width"),
        height=_require_int(data.get("height", defaults.height), "camera.height"),
        mirror_x=_require_bool(data.get("mirror_x", defaults.mirror_x), "camera.mirror_x"),
        idle_fps=_require_int(data.get("idle_fps", defaults.idle_fps), "camera.idle_fps"),
        active_fps=_require_int(data.get("active_fps", defaults.active_fps), "camera.active_fps"),
        idle_downgrade_ms=_require_int(
            data.get("idle_downgrade_ms", defaults.idle_downgrade_ms),
            "camera.idle_downgrade_ms",
        ),
        min_detection_confidence=_require_float(
            data.get("min_detection_confidence", defaults.min_detection_confidence),
            "camera.min_detection_confidence",
        ),
        min_presence_confidence=_require_float(
            data.get("min_presence_confidence", defaults.min_presence_confidence),
            "camera.min_presence_confidence",
        ),
        min_tracking_confidence=_require_float(
            data.get("min_tracking_confidence", defaults.min_tracking_confidence),
            "camera.min_tracking_confidence",
        ),
    )


def _parse_volume_config(data: Mapping[str, Any]) -> VolumeConfig:
    defaults = VolumeConfig()
    return VolumeConfig(
        target_app=_require_str(data.get("target_app", defaults.target_app), "volume.target_app"),
        fallback_to_master=_require_bool(
            data.get("fallback_to_master", defaults.fallback_to_master),
            "volume.fallback_to_master",
        ),
        vertical_span=_require_float(
            data.get("vertical_span", defaults.vertical_span),
            "volume.vertical_span",
        ),
        deadzone_y=_require_float(
            data.get("deadzone_y", defaults.deadzone_y),
            "volume.deadzone_y",
        ),
        min_step_scalar=_require_float(
            data.get("min_step_scalar", defaults.min_step_scalar),
            "volume.min_step_scalar",
        ),
        min_emit_interval_ms=_require_int(
            data.get("min_emit_interval_ms", defaults.min_emit_interval_ms),
            "volume.min_emit_interval_ms",
        ),
    )


def _parse_thresholds(data: Mapping[str, Any]) -> GestureThresholds:
    defaults = GestureThresholds()
    int_fields = {
        "wake_hold_ms",
        "victory_hold_ms",
        "fist_hold_ms",
        "palm_tap_hold_ms",
        "armed_timeout_ms",
        "hand_absent_reset_ms",
        "volume_loss_grace_ms",
        "victory_cooldown_ms",
        "fist_cooldown_ms",
        "palm_tap_cooldown_ms",
        "swipe_cooldown_ms",
        "swipe_window_ms",
        "seek_min_interval_ms",
        "seek_scrub_interval_ms",
    }
    kwargs: dict[str, Any] = {}
    for f in fields(GestureThresholds):
        raw = data.get(f.name, getattr(defaults, f.name))
        if f.name in int_fields:
            kwargs[f.name] = _require_int(raw, f"thresholds.{f.name}")
        else:
            kwargs[f.name] = _require_float(raw, f"thresholds.{f.name}")
    return GestureThresholds(**kwargs)


def _parse_gesture_map(data: Mapping[str, Any]) -> dict[GestureType, MediaCommand]:
    parsed: dict[GestureType, MediaCommand] = dict(default_gesture_map())
    for raw_gesture, raw_command in data.items():
        if not isinstance(raw_gesture, str) or not isinstance(raw_command, str):
            raise ValueError("gesture_map keys and values must be strings")
        try:
            gesture = GestureType(raw_gesture)
        except ValueError as exc:
            raise ValueError(f"Unknown gesture in gesture_map: {raw_gesture!r}") from exc
        try:
            command = MediaCommand(raw_command)
        except ValueError as exc:
            raise ValueError(f"Unknown command in gesture_map: {raw_command!r}") from exc
        parsed[gesture] = command
    return parsed


def _parse_voice_config(raw: Any) -> VoiceConfig:
    if raw is None:
        return VoiceConfig()
    data = _require_mapping(raw, "voice")
    defaults = VoiceConfig()
    raw_llm_model = _require_str(data.get("llm_model", defaults.llm_model), "voice.llm_model")
    if raw_llm_model.strip() == LEGACY_RETIRED_GROQ_LLM_MODEL:
        logger.info(
            "Migrating retired Groq llm_model %r to %r.",
            raw_llm_model,
            defaults.llm_model,
        )
        raw_llm_model = defaults.llm_model
    return VoiceConfig(
        enabled=_require_bool(data.get("enabled", defaults.enabled), "voice.enabled"),
        wake_word_enabled=_require_bool(
            data.get("wake_word_enabled", defaults.wake_word_enabled),
            "voice.wake_word_enabled",
        ),
        wake_word=_require_str(data.get("wake_word", defaults.wake_word), "voice.wake_word"),
        ptt_hotkey=_require_str(data.get("ptt_hotkey", defaults.ptt_hotkey), "voice.ptt_hotkey"),
        language=_require_str(data.get("language", defaults.language), "voice.language"),
        whisper_model=_require_str(
            data.get("whisper_model", defaults.whisper_model),
            "voice.whisper_model",
        ),
        ducking_enabled=_require_bool(
            data.get("ducking_enabled", defaults.ducking_enabled),
            "voice.ducking_enabled",
        ),
        ducking_level=_require_float(
            data.get("ducking_level", defaults.ducking_level),
            "voice.ducking_level",
        ),
        silence_timeout_ms=_require_int(
            data.get("silence_timeout_ms", defaults.silence_timeout_ms),
            "voice.silence_timeout_ms",
        ),
        max_capture_ms=_require_int(
            data.get("max_capture_ms", defaults.max_capture_ms),
            "voice.max_capture_ms",
        ),
        confirmation_timeout_ms=_require_int(
            data.get("confirmation_timeout_ms", defaults.confirmation_timeout_ms),
            "voice.confirmation_timeout_ms",
        ),
        llm_provider=_require_str(
            data.get("llm_provider", defaults.llm_provider),
            "voice.llm_provider",
        ),
        llm_model=raw_llm_model,
        llm_base_url=_require_str(
            data.get("llm_base_url", defaults.llm_base_url),
            "voice.llm_base_url",
        ),
        tts_enabled=_require_bool(
            data.get("tts_enabled", defaults.tts_enabled),
            "voice.tts_enabled",
        ),
        stt_provider=_require_str(
            data.get("stt_provider", defaults.stt_provider),
            "voice.stt_provider",
        ),
        groq_api_key=_require_str(
            data.get("groq_api_key", defaults.groq_api_key),
            "voice.groq_api_key",
        ),
        groq_stt_model=_require_str(
            data.get("groq_stt_model", defaults.groq_stt_model),
            "voice.groq_stt_model",
        ),
        input_device=_require_str(
            data.get("input_device", defaults.input_device),
            "voice.input_device",
        ),
        assistant_name=_require_str(
            data.get("assistant_name", defaults.assistant_name),
            "voice.assistant_name",
        ),
        tts_voice=_require_str(
            data.get("tts_voice", defaults.tts_voice),
            "voice.tts_voice",
        ),
        wake_word_mode=_require_str(
            data.get("wake_word_mode", defaults.wake_word_mode),
            "voice.wake_word_mode",
        ),
        wake_word_threshold=_require_float(
            data.get("wake_word_threshold", defaults.wake_word_threshold),
            "voice.wake_word_threshold",
        ),
        mic_rms_threshold=_require_float(
            data.get("mic_rms_threshold", defaults.mic_rms_threshold),
            "voice.mic_rms_threshold",
        ),
        mic_gain=_require_float(
            data.get("mic_gain", defaults.mic_gain),
            "voice.mic_gain",
        ),
        spotify_client_id=_require_str(
            data.get("spotify_client_id", defaults.spotify_client_id),
            "voice.spotify_client_id",
        ),
        spotify_client_secret=_require_str(
            data.get("spotify_client_secret", defaults.spotify_client_secret),
            "voice.spotify_client_secret",
        ),
    )


def app_config_to_dict(config: AppConfig) -> dict[str, Any]:
    """Serialize a domain AppConfig into a plain JSON-compatible dictionary."""
    return {
        "schema_version": config.schema_version,
        "host": config.host,
        "port": config.port,
        "camera": {
            "device_index": config.camera.device_index,
            "width": config.camera.width,
            "height": config.camera.height,
            "mirror_x": config.camera.mirror_x,
            "idle_fps": config.camera.idle_fps,
            "active_fps": config.camera.active_fps,
            "idle_downgrade_ms": config.camera.idle_downgrade_ms,
            "min_detection_confidence": config.camera.min_detection_confidence,
            "min_presence_confidence": config.camera.min_presence_confidence,
            "min_tracking_confidence": config.camera.min_tracking_confidence,
        },
        "volume": {
            "target_app": config.volume.target_app,
            "fallback_to_master": config.volume.fallback_to_master,
            "vertical_span": config.volume.vertical_span,
            "deadzone_y": config.volume.deadzone_y,
            "min_step_scalar": config.volume.min_step_scalar,
            "min_emit_interval_ms": config.volume.min_emit_interval_ms,
        },
        "thresholds": {
            f.name: getattr(config.thresholds, f.name) for f in fields(GestureThresholds)
        },
        "gesture_map": {
            gesture.value: command.value for gesture, command in config.gesture_map.items()
        },
        "allowed_extension_origins": list(config.allowed_extension_origins),
        "voice": {
            "enabled": config.voice.enabled,
            "wake_word_enabled": config.voice.wake_word_enabled,
            "wake_word": config.voice.wake_word,
            "ptt_hotkey": config.voice.ptt_hotkey,
            "language": config.voice.language,
            "whisper_model": config.voice.whisper_model,
            "ducking_enabled": config.voice.ducking_enabled,
            "ducking_level": config.voice.ducking_level,
            "silence_timeout_ms": config.voice.silence_timeout_ms,
            "max_capture_ms": config.voice.max_capture_ms,
            "confirmation_timeout_ms": config.voice.confirmation_timeout_ms,
            "llm_provider": config.voice.llm_provider,
            "llm_model": config.voice.llm_model,
            "llm_base_url": config.voice.llm_base_url,
            "tts_enabled": config.voice.tts_enabled,
            "stt_provider": config.voice.stt_provider,
            "groq_api_key": config.voice.groq_api_key,
            "groq_stt_model": config.voice.groq_stt_model,
            "input_device": config.voice.input_device,
            "assistant_name": config.voice.assistant_name,
            "tts_voice": config.voice.tts_voice,
            "wake_word_mode": config.voice.wake_word_mode,
            "wake_word_threshold": config.voice.wake_word_threshold,
            "mic_rms_threshold": config.voice.mic_rms_threshold,
            "mic_gain": config.voice.mic_gain,
            "spotify_client_id": config.voice.spotify_client_id,
            "spotify_client_secret": config.voice.spotify_client_secret,
        },
    }


def app_config_from_dict(data: Mapping[str, Any]) -> AppConfig:
    """Parse and validate a JSON dictionary into an immutable domain AppConfig."""
    root = _require_mapping(data, "root")
    defaults = AppConfig()

    schema_version = _require_int(
        root.get("schema_version", defaults.schema_version),
        "schema_version",
    )
    if schema_version != SUPPORTED_SCHEMA_VERSION:
        raise ValueError(
            f"Unsupported config schema_version={schema_version}; "
            f"expected {SUPPORTED_SCHEMA_VERSION}"
        )

    host = _require_str(root.get("host", defaults.host), "host")
    port = _require_int(root.get("port", defaults.port), "port")

    camera = (
        _parse_camera_config(_require_mapping(root["camera"], "camera"))
        if "camera" in root
        else defaults.camera
    )
    volume = (
        _parse_volume_config(_require_mapping(root["volume"], "volume"))
        if "volume" in root
        else defaults.volume
    )
    thresholds = (
        _parse_thresholds(_require_mapping(root["thresholds"], "thresholds"))
        if "thresholds" in root
        else defaults.thresholds
    )
    gesture_map = (
        _parse_gesture_map(_require_mapping(root["gesture_map"], "gesture_map"))
        if "gesture_map" in root
        else defaults.gesture_map
    )

    raw_origins = root.get("allowed_extension_origins", ())
    if not isinstance(raw_origins, (list, tuple)) or any(
        not isinstance(item, str) for item in raw_origins
    ):
        raise ValueError("allowed_extension_origins must be a list of strings")

    voice = _parse_voice_config(root["voice"]) if "voice" in root else defaults.voice

    return AppConfig(
        schema_version=schema_version,
        host=host,
        port=port,
        camera=camera,
        volume=volume,
        thresholds=thresholds,
        gesture_map=gesture_map,
        allowed_extension_origins=tuple(raw_origins),
        voice=voice,
    )


class JsonConfigRepository:
    """Atomic ConfigRepository backed by local JSON with corruption backup recovery."""

    def __init__(
        self,
        *,
        config_path: str | Path | None = None,
        on_corrupt_reset: Callable[[Path, str], None] | None = None,
        timestamp_ms_fn: Callable[[], int] | None = None,
    ) -> None:
        self._explicit_path: Path | None = Path(config_path) if config_path is not None else None
        self._on_corrupt_reset = on_corrupt_reset
        self._timestamp_ms_fn: Callable[[], int] = timestamp_ms_fn or (
            lambda: int(time.time() * 1000)
        )
        self._lock = threading.RLock()

    @property
    def config_path(self) -> Path:
        """Return the resolved path to config.json."""
        if self._explicit_path is not None:
            return self._explicit_path
        return resolve_default_config_path()

    def load(self) -> AppConfig:
        """Load AppConfig, creating defaults on first run or backing up corrupt files."""
        with self._lock:
            target = self.config_path
            if not target.exists():
                defaults = AppConfig()
                self.save(defaults)
                logger.info("Created default configuration at %s", target)
                return defaults

            try:
                raw_text = target.read_text(encoding="utf-8")
                parsed = json.loads(raw_text)
                if not isinstance(parsed, Mapping):
                    raise ValueError("Top-level config JSON must be an object")
                return app_config_from_dict(parsed)
            except Exception as exc:  # noqa: BLE001 — resilient startup recovery required
                reason = str(exc)
                backup_path = self._backup_corrupt_file(target)
                logger.warning(
                    "Corrupt or invalid config at %s (%s); backed up to %s and reset to defaults.",
                    target,
                    reason,
                    backup_path,
                )
                defaults = AppConfig()
                self.save(defaults)
                if self._on_corrupt_reset is not None:
                    try:
                        self._on_corrupt_reset(backup_path, reason)
                    except Exception as cb_exc:  # noqa: BLE001
                        logger.debug("on_corrupt_reset callback failed: %s", cb_exc)
                return defaults

    def save(self, config: AppConfig) -> None:
        """Persist AppConfig atomically using temp file + flush + os.fsync + os.replace."""
        if not isinstance(config, AppConfig):
            raise TypeError(f"Expected AppConfig, got {type(config).__name__}")

        payload = app_config_to_dict(config)
        serialized = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"

        with self._lock:
            target = self.config_path
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = target.with_name(f"{target.name}.tmp.{os.getpid()}")
            try:
                with tmp_path.open("w", encoding="utf-8", newline="\n") as handle:
                    handle.write(serialized)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp_path, target)
            except Exception:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    logger.debug("Failed to clean up temporary config file %s", tmp_path)
                raise

    def reset_defaults(self) -> AppConfig:
        """Reset configuration to canonical domain defaults and persist atomically."""
        with self._lock:
            defaults = AppConfig()
            self.save(defaults)
            return defaults

    def _backup_corrupt_file(self, target: Path) -> Path:
        ts = self._timestamp_ms_fn()
        backup = target.with_name(f"{target.name}.corrupt.{ts}.bak")
        counter = 1
        while backup.exists():
            backup = target.with_name(f"{target.name}.corrupt.{ts}.{counter}.bak")
            counter += 1
        try:
            os.replace(target, backup)
        except OSError as exc:
            logger.warning("Failed to rename corrupt config %s to %s: %s", target, backup, exc)
        return backup

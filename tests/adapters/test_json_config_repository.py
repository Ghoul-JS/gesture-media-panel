"""Tests for JsonConfigRepository atomic persistence and corruption recovery (UI-REQ-08)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from gesture_media_panel.adapters.persistence import (
    CONFIG_PATH_ENV_VAR,
    JsonConfigRepository,
    resolve_default_config_path,
)
from gesture_media_panel.domain.models import (
    AppConfig,
    CameraConfig,
    GestureThresholds,
    GestureType,
    MediaCommand,
    VolumeConfig,
)
from gesture_media_panel.domain.voice_models import VoiceConfig
from gesture_media_panel.ports.config import ConfigRepository


def test_implements_config_repository_protocol(tmp_path: Path) -> None:
    repo = JsonConfigRepository(config_path=tmp_path / "config.json")
    assert isinstance(repo, ConfigRepository)


def test_resolve_default_config_path_uses_env_override_or_localappdata(tmp_path: Path) -> None:
    custom = tmp_path / "portable" / "my_config.json"
    resolved_override = resolve_default_config_path(env={CONFIG_PATH_ENV_VAR: str(custom)})
    assert resolved_override == custom

    local_app = tmp_path / "LocalAppData"
    resolved_default = resolve_default_config_path(env={"LOCALAPPDATA": str(local_app)})
    assert resolved_default == local_app / "gesture-media-panel" / "config.json"


def test_first_boot_creates_directory_and_writes_schema_v1_defaults(tmp_path: Path) -> None:
    cfg_path = tmp_path / "nested" / "app" / "config.json"
    repo = JsonConfigRepository(config_path=cfg_path)

    loaded = repo.load()
    assert loaded == AppConfig()
    assert cfg_path.is_file()

    raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert raw["schema_version"] == 1
    assert raw["host"] == "127.0.0.1"
    assert raw["port"] == 8765


def test_round_trip_persists_custom_values_across_restarts(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.json"
    repo = JsonConfigRepository(config_path=cfg_path)

    custom = AppConfig(
        port=8899,
        camera=CameraConfig(
            device_index=1,
            width=640,
            height=480,
            mirror_x=False,
            idle_fps=10,
            active_fps=25,
        ),
        volume=VolumeConfig(
            target_app="chrome.exe",
            fallback_to_master=False,
            vertical_span=0.40,
            deadzone_y=0.02,
        ),
        thresholds=GestureThresholds(
            wake_hold_ms=400,
            pinch_enter=0.30,
            pinch_exit=0.50,
            swipe_min_dx=0.22,
        ),
        gesture_map={
            GestureType.VICTORY: MediaCommand.TOGGLE_MUTE,
            GestureType.CLOSED_FIST: MediaCommand.PLAY_PAUSE,
            GestureType.SWIPE_RIGHT: MediaCommand.PREV_TRACK,
            GestureType.SWIPE_LEFT: MediaCommand.NEXT_TRACK,
            GestureType.OPEN_PALM_TAP: MediaCommand.PLAY_PAUSE,
        },
        allowed_extension_origins=("chrome-extension://abcdefghijklmnop",),
    )

    repo.save(custom)

    # Simulate fresh process restart with a new repository instance
    reloaded = JsonConfigRepository(config_path=cfg_path).load()
    assert reloaded == custom
    assert reloaded.volume.target_app == "chrome.exe"
    assert reloaded.thresholds.wake_hold_ms == 400
    assert reloaded.camera.mirror_x is False
    assert reloaded.gesture_map[GestureType.SWIPE_RIGHT] == MediaCommand.PREV_TRACK
    assert reloaded.allowed_extension_origins == ("chrome-extension://abcdefghijklmnop",)


def test_atomic_save_calls_fsync_and_os_replace_leaving_no_tmp_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg_path = tmp_path / "config.json"
    repo = JsonConfigRepository(config_path=cfg_path)

    fsync_calls: list[int] = []
    replace_calls: list[tuple[Path, Path]] = []

    real_fsync = os.fsync
    real_replace = os.replace

    def spy_fsync(fd: int) -> None:
        fsync_calls.append(fd)
        real_fsync(fd)

    def spy_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        replace_calls.append((Path(src), Path(dst)))
        real_replace(src, dst)

    monkeypatch.setattr(os, "fsync", spy_fsync)
    monkeypatch.setattr(os, "replace", spy_replace)

    repo.save(AppConfig(volume=VolumeConfig(target_app="spotify.exe")))

    assert len(fsync_calls) == 1
    assert len(replace_calls) == 1
    src_path, dst_path = replace_calls[0]
    assert src_path.name == f"config.json.tmp.{os.getpid()}"
    assert dst_path == cfg_path
    assert not src_path.exists()
    assert cfg_path.is_file()


def test_corrupt_truncated_json_is_backed_up_and_reset_to_defaults(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text('{"schema_version": 1, "camera":', encoding="utf-8")

    corrupt_callbacks: list[tuple[Path, str]] = []
    repo = JsonConfigRepository(
        config_path=cfg_path,
        on_corrupt_reset=lambda backup, reason: corrupt_callbacks.append((backup, reason)),
        timestamp_ms_fn=lambda: 1734000000123,
    )

    loaded = repo.load()
    assert loaded == AppConfig()

    expected_backup = tmp_path / "config.json.corrupt.1734000000123.bak"
    assert expected_backup.is_file()
    assert expected_backup.read_text(encoding="utf-8") == '{"schema_version": 1, "camera":'
    assert len(corrupt_callbacks) == 1
    assert corrupt_callbacks[0][0] == expected_backup

    # New config.json must be valid JSON defaults
    reloaded = repo.load()
    assert reloaded == AppConfig()


def test_domain_invariant_violation_in_json_triggers_backup_and_reset(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.json"
    invalid_payload = {
        "schema_version": 1,
        "thresholds": {
            "pinch_enter": 0.60,
            "pinch_exit": 0.30,  # violates pinch_enter < pinch_exit
        },
    }
    cfg_path.write_text(json.dumps(invalid_payload), encoding="utf-8")

    repo = JsonConfigRepository(config_path=cfg_path, timestamp_ms_fn=lambda: 999999)
    loaded = repo.load()

    assert loaded == AppConfig()
    assert (tmp_path / "config.json.corrupt.999999.bak").is_file()


def test_reset_defaults_overwrites_custom_config(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.json"
    repo = JsonConfigRepository(config_path=cfg_path)
    repo.save(AppConfig(volume=VolumeConfig(target_app="firefox.exe")))

    defaults = repo.reset_defaults()
    assert defaults == AppConfig()
    assert repo.load() == AppConfig()


def test_legacy_config_without_seek_fields_loads_defaults_and_seek_round_trip_preserves_types(
    tmp_path: Path,
) -> None:
    cfg_path = tmp_path / "config.json"
    legacy_payload = {
        "schema_version": 1,
        "host": "127.0.0.1",
        "port": 8765,
        "thresholds": {
            "wake_hold_ms": 375,
            "pinch_enter": 0.30,
            "pinch_exit": 0.50,
        },
    }
    cfg_path.write_text(json.dumps(legacy_payload), encoding="utf-8")

    repo = JsonConfigRepository(config_path=cfg_path)
    loaded = repo.load()
    defaults = GestureThresholds()
    assert loaded.thresholds.wake_hold_ms == 375
    assert loaded.thresholds.seek_deadzone_x == defaults.seek_deadzone_x
    assert loaded.thresholds.seek_axis_dominance == defaults.seek_axis_dominance
    assert loaded.thresholds.seek_step_dx == defaults.seek_step_dx
    assert loaded.thresholds.seek_min_interval_ms == defaults.seek_min_interval_ms
    assert type(loaded.thresholds.seek_min_interval_ms) is int
    assert loaded.thresholds.seek_step_seconds == defaults.seek_step_seconds
    assert loaded.thresholds.seek_horizontal_span == defaults.seek_horizontal_span
    assert loaded.thresholds.seek_scrub_span_seconds == defaults.seek_scrub_span_seconds
    assert loaded.thresholds.seek_scrub_interval_ms == defaults.seek_scrub_interval_ms
    assert type(loaded.thresholds.seek_scrub_interval_ms) is int
    assert loaded.thresholds.seek_min_delta_seconds == defaults.seek_min_delta_seconds

    # Round-trip custom seek_* values
    custom = AppConfig(
        thresholds=GestureThresholds(
            seek_deadzone_x=0.05,
            seek_axis_dominance=1.75,
            seek_step_dx=0.09,
            seek_min_interval_ms=320,
            seek_step_seconds=12.5,
            seek_horizontal_span=0.45,
            seek_scrub_span_seconds=90.0,
            seek_scrub_interval_ms=66,
            seek_min_delta_seconds=0.35,
        )
    )
    repo.save(custom)
    reloaded = JsonConfigRepository(config_path=cfg_path).load()
    assert reloaded == custom
    assert reloaded.thresholds.seek_deadzone_x == 0.05
    assert reloaded.thresholds.seek_axis_dominance == 1.75
    assert reloaded.thresholds.seek_step_dx == 0.09
    assert reloaded.thresholds.seek_min_interval_ms == 320
    assert type(reloaded.thresholds.seek_min_interval_ms) is int
    assert reloaded.thresholds.seek_step_seconds == 12.5
    assert reloaded.thresholds.seek_horizontal_span == 0.45
    assert reloaded.thresholds.seek_scrub_span_seconds == 90.0
    assert reloaded.thresholds.seek_scrub_interval_ms == 66
    assert type(reloaded.thresholds.seek_scrub_interval_ms) is int
    assert reloaded.thresholds.seek_min_delta_seconds == 0.35


def test_legacy_config_without_voice_loads_defaults_and_voice_round_trip_preserves_types(
    tmp_path: Path,
) -> None:
    cfg_path = tmp_path / "config.json"
    legacy_payload = {
        "schema_version": 1,
        "host": "127.0.0.1",
        "port": 8765,
        "camera": {"mirror_x": False},
    }
    cfg_path.write_text(json.dumps(legacy_payload), encoding="utf-8")

    repo = JsonConfigRepository(config_path=cfg_path)
    loaded = repo.load()
    assert loaded.camera.mirror_x is False
    assert loaded.voice == VoiceConfig()

    custom_voice = VoiceConfig(
        enabled=True,
        wake_word_enabled=True,
        wake_word="oye_panel",
        ptt_hotkey="ctrl+shift+space",
        language="en",
        whisper_model="small",
        ducking_enabled=False,
        ducking_level=0.35,
        silence_timeout_ms=1250,
        max_capture_ms=12000,
        confirmation_timeout_ms=9500,
        llm_provider="ollama",
        llm_model="qwen2.5:7b",
        llm_base_url="http://127.0.0.1:11434/v1",
        tts_enabled=True,
        stt_provider="groq",
        groq_api_key="gsk_custom_test_key",
        groq_stt_model="whisper-large-v3",
        input_device="USB Microphone (2- Audio)",
        assistant_name="Numbana Pro",
        tts_voice="es-AR-ElenaNeural",
        wake_word_mode="openwakeword",
        wake_word_threshold=0.55,
        mic_rms_threshold=220.0,
        mic_gain=2.4,
    )
    custom = AppConfig(voice=custom_voice)
    repo.save(custom)

    reloaded = JsonConfigRepository(config_path=cfg_path).load()
    assert reloaded == custom
    assert reloaded.voice == custom_voice
    assert type(reloaded.voice.enabled) is bool
    assert type(reloaded.voice.wake_word_enabled) is bool
    assert type(reloaded.voice.ducking_enabled) is bool
    assert type(reloaded.voice.tts_enabled) is bool
    assert type(reloaded.voice.ducking_level) is float
    assert type(reloaded.voice.silence_timeout_ms) is int
    assert type(reloaded.voice.max_capture_ms) is int
    assert type(reloaded.voice.confirmation_timeout_ms) is int
    assert type(reloaded.voice.wake_word_threshold) is float
    assert type(reloaded.voice.mic_rms_threshold) is float
    assert type(reloaded.voice.mic_gain) is float
    assert reloaded.voice.whisper_model == "small"
    assert reloaded.voice.llm_provider == "ollama"
    assert reloaded.voice.stt_provider == "groq"
    assert reloaded.voice.groq_api_key == "gsk_custom_test_key"
    assert reloaded.voice.groq_stt_model == "whisper-large-v3"
    assert reloaded.voice.input_device == "USB Microphone (2- Audio)"
    assert reloaded.voice.assistant_name == "Numbana Pro"
    assert reloaded.voice.tts_voice == "es-AR-ElenaNeural"
    assert reloaded.voice.wake_word_mode == "openwakeword"
    assert reloaded.voice.wake_word_threshold == 0.55
    assert reloaded.voice.mic_rms_threshold == 220.0
    assert reloaded.voice.mic_gain == 2.4


def test_legacy_voice_section_without_stt_or_device_fields_loads_defaults(
    tmp_path: Path,
) -> None:
    cfg_path = tmp_path / "config.json"
    legacy_payload = {
        "schema_version": 1,
        "host": "127.0.0.1",
        "port": 8765,
        "voice": {
            "enabled": True,
            "language": "en",
            "whisper_model": "tiny",
            "llm_provider": "groq",
        },
    }
    cfg_path.write_text(json.dumps(legacy_payload), encoding="utf-8")

    loaded = JsonConfigRepository(config_path=cfg_path).load()
    defaults = VoiceConfig()
    assert loaded.voice.enabled is True
    assert loaded.voice.language == "en"
    assert loaded.voice.whisper_model == "tiny"
    assert loaded.voice.stt_provider == defaults.stt_provider == "auto"
    assert loaded.voice.groq_api_key == defaults.groq_api_key == ""
    assert loaded.voice.groq_stt_model == defaults.groq_stt_model == "whisper-large-v3-turbo"
    assert loaded.voice.input_device == defaults.input_device == "default"
    assert loaded.voice.assistant_name == defaults.assistant_name == "Numbana"
    assert loaded.voice.tts_voice == defaults.tts_voice == "es-CO-SalomeNeural"
    assert loaded.voice.wake_word_mode == defaults.wake_word_mode == "numbana"
    assert loaded.voice.wake_word_threshold == defaults.wake_word_threshold == 0.35
    assert loaded.voice.mic_rms_threshold == defaults.mic_rms_threshold == 140.0
    assert loaded.voice.mic_gain == defaults.mic_gain == 1.8


def test_invalid_numbana_voice_config_triggers_backup_and_reset(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.json"
    invalid_payload = {
        "schema_version": 1,
        "voice": {
            "wake_word_mode": "invalid_mode",
            "mic_gain": 9.5,
        },
    }
    cfg_path.write_text(json.dumps(invalid_payload), encoding="utf-8")

    repo = JsonConfigRepository(config_path=cfg_path, timestamp_ms_fn=lambda: 777777)
    loaded = repo.load()

    assert loaded == AppConfig()
    assert (tmp_path / "config.json.corrupt.777777.bak").is_file()


def test_legacy_retired_groq_llm_model_is_migrated_transparently(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.json"
    legacy_payload = {
        "schema_version": 1,
        "voice": {
            "enabled": True,
            "llm_provider": "groq",
            "llm_model": "llama-3.3-70b-versatile",
        },
    }
    cfg_path.write_text(json.dumps(legacy_payload), encoding="utf-8")

    loaded = JsonConfigRepository(config_path=cfg_path).load()
    assert loaded.voice.enabled is True
    assert loaded.voice.llm_provider == "groq"
    assert loaded.voice.llm_model == "openai/gpt-oss-20b"
    assert VoiceConfig().llm_model == "openai/gpt-oss-20b"

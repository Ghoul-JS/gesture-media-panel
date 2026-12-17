"""Tests for FastAPI server, WS v1.0 protocol, CSWSH Origin guard, and MJPEG (UI-REQ-01..07)."""

from __future__ import annotations

import asyncio
import re
import threading
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from starlette.testclient import TestClient

from gesture_media_panel.adapters.persistence import JsonConfigRepository
from gesture_media_panel.adapters.web import (
    ExtensionRegistry,
    UvicornServerRunner,
    create_web_app,
    is_origin_allowed,
)
from gesture_media_panel.adapters.web.extension_bridge import (
    WebSocketExtensionBridge,
    is_browser_target_app,
)
from gesture_media_panel.adapters.web.protocol import (
    ConfigUpdatePayload,
    apply_config_patch,
)
from gesture_media_panel.application.telemetry_hub import TelemetryHub
from gesture_media_panel.domain.models import (
    AppConfig,
    AudioSessionInfo,
    AudioState,
    FSMState,
    GestureType,
    MediaCommand,
    NowPlayingTrack,
    SystemHealthState,
)
from gesture_media_panel.domain.voice_events import VoiceActionEvent
from gesture_media_panel.domain.voice_models import ActionRisk


class FakeVisionOrchestrator:
    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.health = SystemHealthState.OK
        self.fsm_state = FSMState.IDLE
        self.camera_enabled = True
        self.config_updates: list[AppConfig] = []

    def pause(self) -> None:
        self.camera_enabled = False
        self.health = SystemHealthState.PAUSED
        self.fsm_state = FSMState.DISABLED

    def resume(self) -> None:
        self.camera_enabled = True
        self.health = SystemHealthState.OK
        self.fsm_state = FSMState.IDLE

    def toggle_pause(self) -> bool:
        if self.camera_enabled:
            self.pause()
        else:
            self.resume()
        return self.camera_enabled

    def update_config(self, config: AppConfig) -> None:
        self.config = config
        self.config_updates.append(config)


class FakeAudioController:
    def __init__(self) -> None:
        self.sessions: tuple[AudioSessionInfo, ...] = (
            AudioSessionInfo("chrome.exe", "Google Chrome", 0.65, False, True),
            AudioSessionInfo("spotify.exe", "Spotify", 0.80, False, False),
        )
        self.state = AudioState(
            configured_target="master",
            effective_target="master",
            volume=0.50,
            muted=False,
            available_sessions=self.sessions,
        )

    def start(self) -> None:
        return None

    def stop(self) -> None:
        return None

    def set_volume(
        self,
        level_scalar: float,
        target_app: str,
        *,
        fallback_to_master: bool = True,
    ) -> None:
        self.state = AudioState(
            configured_target=target_app,
            effective_target=target_app,
            volume=level_scalar,
            muted=self.state.muted,
            available_sessions=self.sessions,
        )

    def toggle_mute(self, target_app: str, *, fallback_to_master: bool = True) -> None:
        self.state = AudioState(
            configured_target=target_app,
            effective_target=target_app,
            volume=self.state.volume,
            muted=not self.state.muted,
            available_sessions=self.sessions,
        )

    def set_mute(self, muted: bool, target_app: str, *, fallback_to_master: bool = True) -> None:
        self.state = AudioState(
            configured_target=target_app,
            effective_target=target_app,
            volume=self.state.volume,
            muted=muted,
            available_sessions=self.sessions,
        )

    def select_target(self, target_app: str, *, fallback_to_master: bool = True) -> AudioState:
        self.state = AudioState(
            configured_target=target_app,
            effective_target=target_app,
            volume=self.state.volume,
            muted=self.state.muted,
            available_sessions=self.sessions,
        )
        return self.state

    def get_state(self) -> AudioState:
        return self.state

    def list_sessions(self, *, force_refresh: bool = False) -> tuple[AudioSessionInfo, ...]:
        return self.sessions


class FakeCommandDispatcher:
    def __init__(self, audio: FakeAudioController) -> None:
        self.audio = audio
        self.updated_configs: list[AppConfig] = []
        self.scrub_controllers: list[Any] = []

    def update_config(self, config: AppConfig) -> None:
        self.updated_configs.append(config)

    def set_extension_scrub_controller(self, controller: Any) -> None:
        self.scrub_controllers.append(controller)

    def select_audio_target(
        self,
        target_app: str,
        *,
        fallback_to_master: bool | None = None,
    ) -> AudioState:
        return self.audio.select_target(
            target_app,
            fallback_to_master=True if fallback_to_master is None else fallback_to_master,
        )


class FakeNowPlayingProvider:
    def __init__(self, available: bool = False) -> None:
        self._available = available

    @property
    def is_available(self) -> bool:
        return self._available

    def get_now_playing(self) -> NowPlayingTrack:
        if not self._available:
            return NowPlayingTrack("", "", "", "UNKNOWN", available=False)
        return NowPlayingTrack("Lofi Beats", "Lofi Girl", "chrome.exe", "PLAYING", available=True)


def _build_test_stack(
    tmp_path: Path,
    *,
    allowed_extension_origins: tuple[str, ...] = (),
    smtc_available: bool = False,
    voice_orchestrator: Any | None = None,
    update_checker: Any | None = None,
) -> tuple[
    Any,
    JsonConfigRepository,
    TelemetryHub,
    FakeVisionOrchestrator,
    FakeAudioController,
    FakeCommandDispatcher,
]:
    repo = JsonConfigRepository(config_path=tmp_path / "config.json")
    cfg = AppConfig(allowed_extension_origins=allowed_extension_origins)
    repo.save(cfg)

    hub = TelemetryHub()
    vision = FakeVisionOrchestrator(cfg)
    audio = FakeAudioController()
    dispatcher = FakeCommandDispatcher(audio)
    now_playing = FakeNowPlayingProvider(available=smtc_available)

    app = create_web_app(
        config_repository=repo,
        telemetry_hub=hub,
        vision_orchestrator=vision,
        audio_controller=audio,
        command_dispatcher=dispatcher,
        voice_orchestrator=voice_orchestrator,
        now_playing_provider=now_playing,
        extension_registry=ExtensionRegistry(),
        update_checker=update_checker,
        initial_config=cfg,
        port=8765,
        mjpeg_frame_timeout_s=0.1,
    )
    return app, repo, hub, vision, audio, dispatcher


# ---------------------------------------------------------------------------
# UI-REQ-01 & UI-REQ-02: Loopback binding, CORS, and Origin CSWSH Guard
# ---------------------------------------------------------------------------


def test_origin_guard_accepts_exact_local_and_allowlisted_extensions_only() -> None:
    assert is_origin_allowed("http://127.0.0.1:8765", 8765) is True
    assert is_origin_allowed("http://localhost:8765", 8765) is True
    assert (
        is_origin_allowed(
            "chrome-extension://abcdefghijklmnop",
            8765,
            ("chrome-extension://abcdefghijklmnop",),
        )
        is True
    )

    # Rejected cases
    for bad in (
        None,
        "",
        "null",
        "*",
        "https://evil.example",
        "http://127.0.0.1:9999",
        "http://localhost:3000",
        "http://127.0.0.1:8765/",
        "https://127.0.0.1:8765",
        "chrome-extension://not-in-allowlist",
    ):
        assert is_origin_allowed(bad, 8765, ("chrome-extension://abcdefghijklmnop",)) is False


def test_uvicorn_runner_refuses_non_loopback_host(tmp_path: Path) -> None:
    app, *_ = _build_test_stack(tmp_path)
    with pytest.raises(ValueError, match="non-loopback"):
        UvicornServerRunner(app, host="0.0.0.0", port=8765)


def test_rest_status_never_emits_wildcard_cors_header(tmp_path: Path) -> None:
    app, *_ = _build_test_stack(tmp_path)
    client = TestClient(app)

    resp = client.get("/api/status", headers={"Origin": "https://evil.example"})
    assert resp.status_code == 200
    assert resp.headers.get("access-control-allow-origin") != "*"
    assert resp.headers.get("access-control-allow-origin") is None

    body = resp.json()
    assert body["health"] == "OK"
    assert body["fsm_state"] == "IDLE"
    assert body["ws_clients"] == 0
    assert body["mjpeg_subscribers"] == 0


def test_ws_rejects_cswsh_origins_with_403_and_zero_registered_clients(tmp_path: Path) -> None:
    app, _, hub, *_ = _build_test_stack(tmp_path)
    client = TestClient(app)

    for headers in (
        {"Origin": "https://malicious-site.example"},
        {"Origin": "http://localhost:3000"},
        {"Origin": "null"},
        {},  # Missing Origin header
    ):
        with pytest.raises(Exception) as exc_info, client.websocket_connect(
            "/ws/v1", headers=headers
        ):
            pass
        status_code = getattr(exc_info.value, "status_code", None)
        ws_code = getattr(exc_info.value, "code", None)
        assert status_code == 403 or ws_code == 1008
        assert hub.ws_client_count == 0


# ---------------------------------------------------------------------------
# UI-REQ-03: Protocol v1.0 Handshake, Extension Register, Version Validation
# ---------------------------------------------------------------------------


def test_ws_client_hello_handshake_returns_ack_snapshot_and_now_playing(tmp_path: Path) -> None:
    app, _, hub, *_ = _build_test_stack(tmp_path, smtc_available=True)
    client = TestClient(app)

    with client.websocket_connect(
        "/ws/v1",
        headers={"Origin": "http://127.0.0.1:8765"},
    ) as ws:
        ws.send_json(
            {
                "v": "1.0",
                "type": "client/hello",
                "ts": 1000,
                "source": "panel",
                "payload": {
                    "role": "panel",
                    "subscribe": [
                        "telemetry/landmarks",
                        "event/gesture",
                        "state/snapshot",
                        "media/now_playing",
                    ],
                },
            }
        )
        ack = ws.receive_json()
        snapshot = ws.receive_json()
        now_playing = ws.receive_json()

        assert ack["v"] == "1.0"
        assert ack["type"] == "server/ack"
        assert ack["source"] == "core"
        assert ack["payload"]["role"] == "panel"
        assert ack["payload"]["protocol_version"] == "1.0"

        assert snapshot["type"] == "state/snapshot"
        assert snapshot["payload"]["health"] == "OK"
        assert snapshot["payload"]["extension_connected"] is False
        assert snapshot["payload"]["config"]["schema_version"] == 1

        assert now_playing["type"] == "media/now_playing"
        assert now_playing["payload"]["available"] is True
        assert now_playing["payload"]["title"] == "Lofi Beats"
        assert hub.has_telemetry_subscribers() is True

    # After close, subscriber counts return cleanly to 0
    assert hub.ws_client_count == 0
    assert hub.has_telemetry_subscribers() is False


def test_ws_extension_register_phase2_hook_updates_snapshot(tmp_path: Path) -> None:
    ext_origin = "chrome-extension://gmpphase2testid"
    app, *_ = _build_test_stack(tmp_path, allowed_extension_origins=(ext_origin,))
    client = TestClient(app)

    with client.websocket_connect("/ws/v1", headers={"Origin": ext_origin}) as ws:
        ws.send_json(
            {
                "v": "1.0",
                "type": "extension/register",
                "ts": 2000,
                "source": "browser_extension",
                "payload": {
                    "role": "browser_extension",
                    "extension_id": "gmp-chrome-mv3",
                    "version": "0.1.0",
                    "capabilities": ["PLAY_PAUSE", "SEEK_FORWARD"],
                    "hosts": ["youtube.com"],
                },
            }
        )
        ack = ws.receive_json()
        snapshot = ws.receive_json()

        assert ack["type"] == "server/ack"
        assert ack["payload"]["role"] == "browser_extension"
        assert ack["payload"]["capabilities"] == ["PLAY_PAUSE", "SEEK_FORWARD"]

        assert snapshot["type"] == "state/snapshot"
        assert snapshot["payload"]["extension_connected"] is True
        assert snapshot["payload"]["extension_capabilities"] == ["PLAY_PAUSE", "SEEK_FORWARD"]

    # After disconnect, /api/status reflects extension_connected == False
    status = client.get("/api/status").json()
    assert status["extension_connected"] is False


def test_ws_unsupported_version_and_invalid_config_return_structured_errors(
    tmp_path: Path,
) -> None:
    app, repo, *_ = _build_test_stack(tmp_path)
    client = TestClient(app)

    with client.websocket_connect(
        "/ws/v1",
        headers={"Origin": "http://localhost:8765"},
    ) as ws:
        # 1. Unsupported protocol version "9.9"
        ws.send_json(
            {
                "v": "9.9",
                "type": "client/hello",
                "ts": 1000,
                "source": "panel",
                "payload": {"role": "panel"},
            }
        )
        err_ver = ws.receive_json()
        assert err_ver["v"] == "1.0"
        assert err_ver["type"] == "error/status"
        assert err_ver["payload"]["code"] == "UNSUPPORTED_VERSION"

        # 2. Malformed JSON
        ws.send_text("{not-valid-json")
        err_json = ws.receive_json()
        assert err_json["type"] == "error/status"
        assert err_json["payload"]["code"] == "INVALID_SCHEMA"

        # 3. Invalid config/update (pinch_enter > pinch_exit)
        ws.send_json(
            {
                "v": "1.0",
                "type": "config/update",
                "ts": 1100,
                "source": "panel",
                "payload": {
                    "thresholds": {"pinch_enter": 0.60, "pinch_exit": 0.30},
                },
            }
        )
        err_cfg = ws.receive_json()
        assert err_cfg["type"] == "error/status"
        assert err_cfg["payload"]["code"] == "CONFIG_INVALID"
        # Disk config must remain untouched
        assert repo.load().thresholds.pinch_enter == 0.32


# ---------------------------------------------------------------------------
# UI-REQ-07: REST Config, Audio Sessions, and Camera Endpoints
# ---------------------------------------------------------------------------


def test_rest_put_config_valid_persists_hot_applies_and_rejects_422(tmp_path: Path) -> None:
    app, repo, _, vision, _, dispatcher = _build_test_stack(tmp_path)
    client = TestClient(app)

    # Valid hot-update
    resp = client.put(
        "/api/config",
        json={
            "camera": {"mirror_x": False},
            "gesture_map": {"SWIPE_RIGHT": "PREV_TRACK"},
            "volume": {"target_app": "chrome.exe"},
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["camera"]["mirror_x"] is False
    assert body["gesture_map"]["SWIPE_RIGHT"] == "PREV_TRACK"
    assert body["volume"]["target_app"] == "chrome.exe"

    # Verified persisted on disk & applied in-memory
    persisted = repo.load()
    assert persisted.camera.mirror_x is False
    assert persisted.gesture_map[GestureType.SWIPE_RIGHT] == MediaCommand.PREV_TRACK
    assert len(vision.config_updates) == 1
    assert len(dispatcher.updated_configs) == 1

    # Invalid invariant -> 422 without modifying memory or disk
    bad_resp = client.put(
        "/api/config",
        json={"thresholds": {"pinch_enter": 0.60, "pinch_exit": 0.30}},
    )
    assert bad_resp.status_code == 422
    assert repo.load().thresholds.pinch_enter == 0.32
    assert vision.config.thresholds.pinch_enter == 0.32

    # Reset restores defaults
    reset_resp = client.post("/api/config/reset")
    assert reset_resp.status_code == 200
    assert reset_resp.json()["camera"]["mirror_x"] is True
    assert repo.load().camera.mirror_x is True


def test_config_update_payload_accepts_valid_seek_thresholds_and_rejects_out_of_range(
    tmp_path: Path,
) -> None:
    base = AppConfig()
    patch = ConfigUpdatePayload.model_validate(
        {
            "thresholds": {
                "seek_deadzone_x": 0.05,
                "seek_axis_dominance": 1.6,
                "seek_step_dx": 0.08,
                "seek_min_interval_ms": 300,
                "seek_step_seconds": 10.0,
            }
        }
    )
    updated = apply_config_patch(base, patch)
    assert updated.thresholds.seek_deadzone_x == 0.05
    assert updated.thresholds.seek_axis_dominance == 1.6
    assert updated.thresholds.seek_step_dx == 0.08
    assert updated.thresholds.seek_min_interval_ms == 300
    assert updated.thresholds.seek_step_seconds == 10.0

    # Also verify end-to-end via REST PUT /api/config
    app, repo, *_ = _build_test_stack(tmp_path)
    client = TestClient(app)
    resp = client.put(
        "/api/config",
        json={
            "thresholds": {
                "seek_deadzone_x": 0.07,
                "seek_axis_dominance": 1.8,
                "seek_step_dx": 0.09,
                "seek_min_interval_ms": 250,
                "seek_step_seconds": 15.0,
            }
        },
    )
    assert resp.status_code == 200
    persisted = repo.load()
    assert persisted.thresholds.seek_step_dx == 0.09
    assert persisted.thresholds.seek_min_interval_ms == 250
    assert persisted.thresholds.seek_step_seconds == 15.0

    # Out-of-range values must fail schema validation and REST PUT with 422
    invalid_patches = [
        {"seek_deadzone_x": 0.0},
        {"seek_deadzone_x": 0.30},
        {"seek_axis_dominance": 0.9},
        {"seek_axis_dominance": 4.5},
        {"seek_step_dx": 0.005},
        {"seek_step_dx": 0.35},
        {"seek_min_interval_ms": 25},
        {"seek_min_interval_ms": 2500},
        {"seek_step_seconds": 0.5},
        {"seek_step_seconds": 65.0},
    ]
    for invalid_th in invalid_patches:
        with pytest.raises(ValidationError):
            ConfigUpdatePayload.model_validate({"thresholds": invalid_th})
        bad_resp = client.put("/api/config", json={"thresholds": invalid_th})
        assert bad_resp.status_code == 422


def test_rest_audio_sessions_and_camera_pause_resume_toggle(tmp_path: Path) -> None:
    app, _, _, vision, *_ = _build_test_stack(tmp_path)
    client = TestClient(app)

    sessions_resp = client.get("/api/audio/sessions")
    assert sessions_resp.status_code == 200
    names = [s["process_name"] for s in sessions_resp.json()["sessions"]]
    assert names == ["master", "chrome.exe", "spotify.exe"]

    assert client.post("/api/camera/pause").json()["camera_enabled"] is False
    assert vision.camera_enabled is False
    assert client.post("/api/camera/resume").json()["camera_enabled"] is True
    assert vision.camera_enabled is True
    assert client.post("/api/camera/toggle").json()["camera_enabled"] is False


# ---------------------------------------------------------------------------
# UI-REQ-05 & UI-REQ-06: On-Demand MJPEG Stream & Static Panel Serving
# ---------------------------------------------------------------------------


def test_mjpeg_stream_returns_503_when_paused_and_releases_subscriber_on_close(
    tmp_path: Path,
) -> None:
    app, _, hub, vision, *_ = _build_test_stack(tmp_path)
    client = TestClient(app)

    # 1. Paused -> 503 Service Unavailable
    vision.pause()
    paused_resp = client.get("/api/camera/stream")
    assert paused_resp.status_code == 503
    assert hub.mjpeg_subscribers == 0

    # 2. Active -> streams valid multipart JPEG and resets mjpeg_subscribers to 0 in finally
    vision.resume()

    def push_then_pause() -> None:
        # Wait briefly until stream acquires preview subscriber
        for _ in range(100):
            if hub.mjpeg_subscribers > 0:
                break
            threading.Event().wait(0.01)
        hub.publish_preview_jpeg(b"\xff\xd8\xff\xe0FAKEJPEG\xff\xd9", 1000)
        threading.Event().wait(0.05)
        vision.pause()
        hub.jpeg_slot.wake_all()

    feeder = threading.Thread(target=push_then_pause)
    feeder.start()

    with client.stream("GET", "/api/camera/stream") as stream_resp:
        assert stream_resp.status_code == 200
        assert "multipart/x-mixed-replace" in stream_resp.headers["content-type"]
        raw_bytes = b"".join(stream_resp.iter_bytes())

    feeder.join(timeout=2.0)
    assert b"--frame\r\n" in raw_bytes
    assert b"Content-Type: image/jpeg" in raw_bytes
    assert b"FAKEJPEG" in raw_bytes
    assert hub.mjpeg_subscribers == 0


def test_static_web_panel_served_cleanly_without_cdn_or_eager_mjpeg(tmp_path: Path) -> None:
    app, *_ = _build_test_stack(tmp_path)
    client = TestClient(app)

    html_resp = client.get("/")
    css_resp = client.get("/static/styles.css")
    js_resp = client.get("/static/app.js")

    assert html_resp.status_code == 200
    assert css_resp.status_code == 200
    assert js_resp.status_code == 200

    html = html_resp.text
    js = js_resp.text
    css = css_resp.text
    # Offline guarantee: zero external CDN links, zero xmlns, zero inline style=
    assert "http://" not in html
    assert "https://" not in html
    assert "xmlns" not in html
    assert 'style="' not in html
    # Camera preview must NOT eagerly load /api/camera/stream in HTML
    assert 'src="/api/camera/stream"' not in html
    assert 'id="handCanvas"' in html
    assert 'id="previewToggle"' in html
    assert 'id="scrubBadge"' in html
    assert 'id="seekScrubSpanSeconds"' in html
    assert 'id="seekHorizontalSpan"' in html
    assert 'id="tutorialModal"' in html
    assert 'id="tutorialCanvas"' in html
    assert 'id="tutorialOpenBtn"' in html
    assert 'id="topbarVoiceBtn"' in html
    assert 'id="voiceListenBtn"' in html
    assert 'id="voiceSttProvider"' in html
    assert 'id="voiceInputDevice"' in html
    assert 'id="voiceGroqApiKey"' in html
    assert 'id="voiceGroqKeyStatus"' in html
    assert 'id="voiceClearGroqKeyBtn"' in html
    assert 'id="voiceSpotifyClientId"' in html
    assert 'id="voiceSpotifyClientSecret"' in html
    assert 'id="voiceSpotifyKeyStatus"' in html
    assert 'id="voiceClearSpotifyKeyBtn"' in html
    assert 'id="refreshMicsBtn"' in html
    assert 'id="voiceWakeWordEnabled"' in html
    assert 'id="voiceWakeWord"' in html
    assert 'id="voiceWakeWordMode"' in html
    assert 'id="voiceTtsEnabled"' in html
    assert 'id="voiceTtsVoice"' in html
    assert 'id="voiceMicGain"' in html
    assert 'id="voiceMicGainOut"' in html
    assert 'id="voiceMicRms"' in html
    assert 'id="voiceMicRmsOut"' in html
    assert 'id="voiceLlmProvider"' in html
    assert 'data-config-tab="voice"' in html
    assert 'id="updateBanner"' in html
    assert 'id="updateDownloadLink"' in html
    assert 'id="checkUpdatesBtn"' in html
    assert 'id="generalAppVersion"' in html
    assert 'id="updateCheckStatus"' in html
    assert 'id="uiTooltip"' in html
    assert 'data-tooltip-key="ducking_level"' in html
    assert ".voice-state-SPEAKING" in css

    # 1:1 tooltip parity between index.html data-tooltip-key and app.js PARAM_TOOLTIPS
    html_tooltip_keys = set(re.findall(r'data-tooltip-key="([^"]+)"', html))
    tooltips_block_match = re.search(
        r"const PARAM_TOOLTIPS = \{(.*?)\n  \};",
        js,
        flags=re.DOTALL,
    )
    assert tooltips_block_match is not None
    js_tooltip_keys = set(
        re.findall(
            r"^\s{4}([a-zA-Z0-9_]+):\s*\{",
            tooltips_block_match.group(1),
            flags=re.MULTILINE,
        )
    )
    assert html_tooltip_keys == js_tooltip_keys
    assert {
        "tts_enabled",
        "tts_voice",
        "wake_word_mode",
        "mic_gain",
        "mic_rms_threshold",
        "spotify_client_id",
        "spotify_client_secret",
    }.issubset(html_tooltip_keys)


# ---------------------------------------------------------------------------
# Continuous Scrub Extension Bridge & Continuous Scrub Config Patch Tests
# ---------------------------------------------------------------------------


def test_websocket_extension_bridge_attach_scrub_detach_and_error_cleanup() -> None:
    sent: list[dict[str, Any]] = []
    fail_next = False

    class FakeWS:
        async def send_json(self, data: dict[str, Any]) -> None:
            if fail_next:
                raise RuntimeError("socket closed")
            sent.append(data)

    loop = asyncio.new_event_loop()
    loop_thread = threading.Thread(target=loop.run_forever, daemon=True)
    loop_thread.start()

    try:
        bridge = WebSocketExtensionBridge()
        assert bridge.is_available is False
        assert bridge.scrub("start", 0.0) is False

        ws = FakeWS()
        bridge.attach(
            ws,
            loop,
            extension_id="ext-123",
            capabilities=["SEEK_SCRUB", "SEEK_FORWARD"],
        )
        assert bridge.is_available is True
        assert bridge.supports(MediaCommand.SEEK_FORWARD) is True
        assert bridge.supports(MediaCommand.SEEK_BACKWARD) is False

        assert bridge.scrub("start", 0.0, normalized_delta=0.0, target_app="chrome.exe") is True
        assert (
            bridge.scrub("move", 12.3456, normalized_delta=0.20576, target_app="chrome.exe")
            is True
        )
        assert bridge.scrub("end", 15.0, normalized_delta=0.25, target_app="chrome.exe") is True
        assert bridge.send_command(MediaCommand.SEEK_FORWARD, target_app="chrome.exe") is True

        # Wait briefly for fire-and-forget tasks on loop thread
        done = asyncio.run_coroutine_threadsafe(asyncio.sleep(0.05), loop)
        done.result(timeout=1.0)

        assert len(sent) == 4
        assert sent[0]["type"] == "media/scrub"
        assert sent[0]["payload"]["phase"] == "start"
        assert sent[1]["payload"]["delta_seconds"] == 12.346
        assert sent[1]["payload"]["normalized_delta"] == 0.2058
        assert sent[2]["payload"]["phase"] == "end"
        assert sent[3]["type"] == "media/command"
        assert sent[3]["payload"]["command"] == "SEEK_FORWARD"

        # Send failure on start detaches bridge cleanly
        fail_next = True
        assert bridge.scrub("start", 0.0) is False
        assert bridge.is_available is False

        # Re-attach and explicitly detach
        fail_next = False
        bridge.attach(ws, loop, extension_id="ext-123", capabilities=["SEEK_SCRUB"])
        assert bridge.is_available is True
        bridge.detach(object())  # unrelated ws does not detach active one
        assert bridge.is_available is True
        bridge.detach(ws)
        assert bridge.is_available is False
    finally:
        loop.call_soon_threadsafe(loop.stop)
        loop_thread.join(timeout=2.0)
        loop.close()


def test_ws_extension_register_wires_bridge_forwards_scrub_and_detaches_on_close(
    tmp_path: Path,
) -> None:
    ext_origin = "chrome-extension://gmpscrubbridgetest"
    app, _, _, _, _, dispatcher = _build_test_stack(
        tmp_path,
        allowed_extension_origins=(ext_origin,),
    )
    client = TestClient(app)
    bridge: WebSocketExtensionBridge = app.state.ctx.extension_bridge

    assert bridge.is_available is False

    with client.websocket_connect("/ws/v1", headers={"Origin": ext_origin}) as ws:
        ws.send_json(
            {
                "v": "1.0",
                "type": "extension/register",
                "ts": 3000,
                "source": "browser_extension",
                "payload": {
                    "role": "browser_extension",
                    "extension_id": "gmpscrubbridgetest",
                    "version": "0.1.0",
                    "capabilities": ["SEEK_SCRUB", "SEEK_FORWARD", "SEEK_BACKWARD"],
                    "hosts": ["youtube.com"],
                },
            }
        )
        ack = ws.receive_json()
        snapshot = ws.receive_json()
        assert ack["type"] == "server/ack"
        assert snapshot["type"] == "state/snapshot"
        assert bridge.is_available is True
        assert dispatcher.scrub_controllers == [bridge]

        assert bridge.scrub("start", 0.0, normalized_delta=0.0, target_app="chrome.exe") is True
        scrub_start = ws.receive_json()
        assert scrub_start["type"] == "media/scrub"
        assert scrub_start["payload"] == {
            "phase": "start",
            "delta_seconds": 0.0,
            "normalized_delta": 0.0,
            "target_app": "chrome.exe",
        }

        assert bridge.scrub("move", 8.5, normalized_delta=0.1417, target_app="chrome.exe") is True
        scrub_move = ws.receive_json()
        assert scrub_move["type"] == "media/scrub"
        assert scrub_move["payload"]["phase"] == "move"
        assert scrub_move["payload"]["delta_seconds"] == 8.5

    assert bridge.is_available is False


def test_config_update_continuous_scrub_thresholds_and_extension_origins(tmp_path: Path) -> None:
    app, repo, *_ = _build_test_stack(tmp_path)
    client = TestClient(app)

    resp = client.put(
        "/api/config",
        json={
            "thresholds": {
                "seek_horizontal_span": 0.45,
                "seek_scrub_span_seconds": 90.0,
                "seek_scrub_interval_ms": 66,
                "seek_min_delta_seconds": 0.4,
            },
            "allowed_extension_origins": [
                "chrome-extension://abcdefghijklmnop",
                "extension://local-dev-ext",
            ],
        },
    )
    assert resp.status_code == 200
    persisted = repo.load()
    assert persisted.thresholds.seek_horizontal_span == 0.45
    assert persisted.thresholds.seek_scrub_span_seconds == 90.0
    assert persisted.thresholds.seek_scrub_interval_ms == 66
    assert type(persisted.thresholds.seek_scrub_interval_ms) is int
    assert persisted.thresholds.seek_min_delta_seconds == 0.4
    assert persisted.allowed_extension_origins == (
        "chrome-extension://abcdefghijklmnop",
        "extension://local-dev-ext",
    )

    for bad_th in (
        {"seek_horizontal_span": 0.05},
        {"seek_horizontal_span": 0.90},
        {"seek_scrub_span_seconds": 2.0},
        {"seek_scrub_span_seconds": 700.0},
        {"seek_scrub_interval_ms": 16},
        {"seek_scrub_interval_ms": 600},
        {"seek_min_delta_seconds": 0.01},
        {"seek_min_delta_seconds": 6.0},
    ):
        with pytest.raises(ValidationError):
            ConfigUpdatePayload.model_validate({"thresholds": bad_th})
        assert client.put("/api/config", json={"thresholds": bad_th}).status_code == 422

    for bad_origin in (
        "https://evil.example",
        "chrome-extension://has space",
        " chrome-extension://leading-space",
        "chrome-extension://*",
        "chrome-extension://",
        "chrome-extension://abc/path",
    ):
        assert (
            client.put("/api/config", json={"allowed_extension_origins": [bad_origin]}).status_code
            == 422
        )


def test_websocket_extension_bridge_rejects_non_browser_targets_and_allows_opera() -> None:
    sent: list[dict[str, Any]] = []

    class FakeWS:
        async def send_json(self, data: dict[str, Any]) -> None:
            sent.append(data)

    loop = asyncio.new_event_loop()
    loop_thread = threading.Thread(target=loop.run_forever, daemon=True)
    loop_thread.start()

    try:
        assert is_browser_target_app("opera.exe") is True
        assert is_browser_target_app("opera_gx.exe") is True
        assert is_browser_target_app("spotify.exe") is False
        assert is_browser_target_app("vlc.exe") is False

        bridge = WebSocketExtensionBridge()
        bridge.attach(
            FakeWS(),
            loop,
            extension_id="ext-opera",
            capabilities=["SEEK_SCRUB", "SEEK_FORWARD", "PLAY_PAUSE"],
        )

        assert bridge.supports_target("master") is True
        assert bridge.supports_target("opera.exe") is True
        assert bridge.supports_target("spotify.exe") is False
        assert bridge.supports_target("vlc.exe") is False

        # Explicit non-browser target MUST be rejected immediately without sending over WS
        assert bridge.scrub("start", 0.0, target_app="spotify.exe") is False
        assert bridge.send_command(MediaCommand.PLAY_PAUSE, target_app="spotify.exe") is False
        assert sent == []

        # Explicit browser target (opera.exe) succeeds and forwards over WS
        assert bridge.scrub("start", 0.0, target_app="opera.exe") is True
        assert bridge.scrub("move", 10.0, target_app="opera.exe") is True
        assert bridge.send_command(MediaCommand.PLAY_PAUSE, target_app="opera.exe") is True

        done = asyncio.run_coroutine_threadsafe(asyncio.sleep(0.05), loop)
        done.result(timeout=1.0)
        assert len(sent) == 3
        assert sent[0]["payload"]["target_app"] == "opera.exe"
        assert sent[2]["payload"]["command"] == "PLAY_PAUSE"
    finally:
        loop.call_soon_threadsafe(loop.stop)
        loop_thread.join(timeout=2.0)
        loop.close()


# ---------------------------------------------------------------------------
# Voice Assistant REST Endpoints & Anti-CSWSH Origin Security
# ---------------------------------------------------------------------------


class FakeVoiceOrchestrator:
    def __init__(self, config: AppConfig | None = None) -> None:
        self.config = config or AppConfig()
        self.state = "IDLE" if self.config.voice.enabled else "OFF"
        self.config_updates: list[AppConfig] = []
        self.listen_sources: list[str] = []
        self.commands: list[str] = []
        self.confirmations: list[str] = []
        self.pending_summary: str | None = None

    def update_config(self, config: AppConfig) -> None:
        self.config = config
        self.config_updates.append(config)
        self.state = "IDLE" if config.voice.enabled else "OFF"

    def trigger_listen_async(self, source: str = "manual") -> bool:
        self.listen_sources.append(source)
        if not self.config.voice.enabled:
            return False
        self.state = "CAPTURING"
        return True

    def trigger_text_command(self, text: str) -> VoiceActionEvent:
        self.commands.append(text)
        if "apagar" in text.lower():
            self.state = "AWAITING_CONFIRMATION"
            self.pending_summary = "Shutdown PC"
            return VoiceActionEvent(
                transcript=text,
                tool_name="system_shutdown",
                risk=ActionRisk.CONFIRM,
                status="awaiting_confirmation",
                summary="Shutdown PC",
                timestamp_ms=123456,
                detail="Confirmar apagado",
            )
        return VoiceActionEvent(
            transcript=text,
            tool_name="set_volume",
            risk=ActionRisk.SAFE,
            status="executed",
            summary="Set volume to 40%",
            timestamp_ms=123456,
            detail="volume=0.40 (spotify.exe)",
        )

    def resolve_pending_confirmation(self, decision: str) -> VoiceActionEvent | None:
        self.confirmations.append(decision)
        if self.pending_summary is None:
            return None
        summary = self.pending_summary
        self.pending_summary = None
        self.state = "IDLE"
        return VoiceActionEvent(
            transcript=summary,
            tool_name="system_shutdown",
            risk=ActionRisk.CONFIRM,
            status="confirmed" if decision == "confirm" else "cancelled",
            summary=summary,
            timestamp_ms=123457,
            detail=f"decision={decision}",
        )

    def get_status(self) -> dict[str, Any]:
        return {
            "enabled": bool(self.config.voice.enabled),
            "state": self.state,
            "stt_available": True,
            "mic_available": True,
            "ptt_hotkey": self.config.voice.ptt_hotkey,
            "language": self.config.voice.language,
            "whisper_model": self.config.voice.whisper_model,
            "ducking_enabled": bool(self.config.voice.ducking_enabled),
            "last_transcript": None,
            "last_action": None,
            "pending_confirmation": (
                {"summary": self.pending_summary} if self.pending_summary else None
            ),
        }


def test_voice_endpoints_return_disabled_defaults_and_503_when_unwired(tmp_path: Path) -> None:
    app, *_ = _build_test_stack(tmp_path, voice_orchestrator=None)
    client = TestClient(app)

    status_resp = client.get("/api/voice/status")
    assert status_resp.status_code == 200
    body = status_resp.json()
    assert body["enabled"] is False
    assert body["state"] == "OFF"

    assert client.post("/api/voice/listen").status_code == 503
    assert client.post("/api/voice/command", json={"text": "pausa"}).status_code == 503
    assert client.post("/api/voice/confirm", json={"decision": "confirm"}).status_code == 503


def test_voice_endpoints_happy_path_hot_config_and_validation(tmp_path: Path) -> None:
    voice = FakeVoiceOrchestrator()
    app, repo, *_ = _build_test_stack(tmp_path, voice_orchestrator=voice)
    client = TestClient(app)
    valid_headers = {"Origin": "http://127.0.0.1:8765"}

    # GET /api/status includes live voice status (ready out-of-the-box by default)
    st = client.get("/api/status").json()
    assert "voice" in st
    assert st["voice"]["enabled"] is True
    assert st["voice"]["state"] == "IDLE"

    # Hot-disable voice via PUT /api/config -> transitions to OFF
    disable_resp = client.put("/api/config", json={"voice": {"enabled": False}})
    assert disable_resp.status_code == 200
    assert repo.load().voice.enabled is False
    assert client.get("/api/voice/status").json()["state"] == "OFF"

    # Hot-apply voice config via PUT /api/config -> re-enables and applies new settings
    cfg_resp = client.put(
        "/api/config",
        json={
            "voice": {
                "enabled": True,
                "ptt_hotkey": "ctrl+shift+v",
                "ducking_enabled": True,
                "ducking_level": 0.25,
                "whisper_model": "tiny",
                "language": "en",
            }
        },
    )
    assert cfg_resp.status_code == 200
    assert len(voice.config_updates) == 2
    assert repo.load().voice.enabled is True
    assert repo.load().voice.ptt_hotkey == "ctrl+shift+v"
    assert client.get("/api/voice/status").json()["state"] == "IDLE"

    # POST /api/voice/listen triggers async listen
    listen_resp = client.post("/api/voice/listen", headers=valid_headers)
    assert listen_resp.status_code == 200
    assert listen_resp.json()["started"] is True
    assert listen_resp.json()["status"]["state"] == "CAPTURING"
    assert voice.listen_sources == ["web_ui"]

    # POST /api/voice/command executes text command
    cmd_resp = client.post(
        "/api/voice/command",
        json={"text": "poné el volumen al 40 en spotify"},
        headers=valid_headers,
    )
    assert cmd_resp.status_code == 200
    cmd_body = cmd_resp.json()
    assert cmd_body["action"]["tool_name"] == "set_volume"
    assert cmd_body["action"]["status"] == "executed"

    # Validation errors -> 422
    for bad_payload in ({"text": ""}, {"text": "   "}, {"text": "x" * 301}, {"text": 123}, {}):
        assert (
            client.post("/api/voice/command", json=bad_payload, headers=valid_headers).status_code
            == 422
        )

    # Trigger confirmation flow & resolve via POST /api/voice/confirm
    confirm_trigger = client.post(
        "/api/voice/command",
        json={"text": "apagar la pc"},
        headers=valid_headers,
    )
    assert confirm_trigger.status_code == 200
    assert confirm_trigger.json()["action"]["status"] == "awaiting_confirmation"
    assert confirm_trigger.json()["status"]["pending_confirmation"] == {"summary": "Shutdown PC"}

    bad_confirm = client.post(
        "/api/voice/confirm",
        json={"decision": "maybe"},
        headers=valid_headers,
    )
    assert bad_confirm.status_code == 422

    confirm_resp = client.post(
        "/api/voice/confirm",
        json={"decision": "confirm"},
        headers=valid_headers,
    )
    assert confirm_resp.status_code == 200
    assert confirm_resp.json()["action"]["status"] == "confirmed"
    assert confirm_resp.json()["status"]["pending_confirmation"] is None
    assert voice.confirmations == ["confirm"]


def test_voice_post_endpoints_reject_cswsh_origins_with_403(tmp_path: Path) -> None:
    voice = FakeVoiceOrchestrator()
    app, *_ = _build_test_stack(tmp_path, voice_orchestrator=voice)
    client = TestClient(app)

    bad_origins = (
        "https://evil.example",
        "http://localhost:3000",
        "null",
        "http://127.0.0.1:9999",
    )
    for bad_origin in bad_origins:
        headers = {"Origin": bad_origin}
        assert client.post("/api/voice/listen", headers=headers).status_code == 403
        assert (
            client.post("/api/voice/command", json={"text": "pausa"}, headers=headers).status_code
            == 403
        )
        assert (
            client.post(
                "/api/voice/confirm",
                json={"decision": "confirm"},
                headers=headers,
            ).status_code
            == 403
        )

    assert voice.listen_sources == []
    assert voice.commands == []
    assert voice.confirmations == []


def test_voice_devices_endpoint_and_config_masks_groq_api_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import gesture_media_panel.adapters.web.server as server_mod

    fake_devices = [
        {
            "id": "1",
            "name": "USB Studio Mic",
            "hostapi": "Windows WASAPI",
            "samplerate": 48000,
            "is_default": True,
        },
        {
            "id": "4",
            "name": "Headset Microphone",
            "hostapi": "Windows WASAPI",
            "samplerate": 44100,
            "is_default": False,
        },
    ]
    monkeypatch.setattr(server_mod, "list_input_devices", lambda: fake_devices)

    voice = FakeVoiceOrchestrator()
    app, repo, *_ = _build_test_stack(tmp_path, voice_orchestrator=voice)
    client = TestClient(app)

    # 1. GET /api/voice/devices returns normalized device list
    dev_resp = client.get("/api/voice/devices")
    assert dev_resp.status_code == 200
    assert dev_resp.json() == {"devices": fake_devices}

    # 2. PUT /api/config saves groq_api_key to disk but NEVER echoes it back over HTTP
    secret_key = "gsk_super_secret_test_token_123"
    put_resp = client.put(
        "/api/config",
        json={
            "voice": {
                "stt_provider": "groq",
                "groq_api_key": secret_key,
                "input_device": "1",
                "ducking_level": 0.0,
            }
        },
    )
    assert put_resp.status_code == 200
    put_body = put_resp.json()
    assert put_body["voice"]["stt_provider"] == "groq"
    assert put_body["voice"]["input_device"] == "1"
    assert put_body["voice"]["ducking_level"] == 0.0
    assert put_body["voice"]["groq_api_key"] == ""
    assert put_body["voice"]["groq_api_key_set"] is True

    # Real secret persists on disk
    assert repo.load().voice.groq_api_key == secret_key

    # 3. GET /api/config also masks groq_api_key
    get_resp = client.get("/api/config")
    assert get_resp.status_code == 200
    get_body = get_resp.json()
    assert get_body["voice"]["groq_api_key"] == ""
    assert get_body["voice"]["groq_api_key_set"] is True
    assert secret_key not in get_resp.text

    # 4. Subsequent PUT omitting groq_api_key preserves the stored key
    keep_resp = client.put("/api/config", json={"voice": {"language": "en"}})
    assert keep_resp.status_code == 200
    assert keep_resp.json()["voice"]["groq_api_key"] == ""
    assert keep_resp.json()["voice"]["groq_api_key_set"] is True
    assert repo.load().voice.groq_api_key == secret_key

    # 5. Explicit empty groq_api_key clears the stored key
    clear_resp = client.put("/api/config", json={"voice": {"groq_api_key": ""}})
    assert clear_resp.status_code == 200
    assert clear_resp.json()["voice"]["groq_api_key"] == ""
    assert clear_resp.json()["voice"]["groq_api_key_set"] is False
    assert repo.load().voice.groq_api_key == ""

    # 6. POST /api/config/reset also returns masked voice fields
    reset_resp = client.post("/api/config/reset")
    assert reset_resp.status_code == 200
    assert reset_resp.json()["voice"]["groq_api_key"] == ""
    assert reset_resp.json()["voice"]["groq_api_key_set"] is False


def test_config_and_ws_snapshot_mask_spotify_client_secret(tmp_path: Path) -> None:
    app, repo, *_ = _build_test_stack(tmp_path)
    client = TestClient(app)

    client_id = "spotify_pub_client_id_123"
    client_secret = "spotify_super_secret_xyz_999"

    # 1. PUT /api/config saves credentials to disk, exposes client_id & boolean, masks secret
    put_resp = client.put(
        "/api/config",
        json={
            "voice": {
                "spotify_client_id": client_id,
                "spotify_client_secret": client_secret,
            }
        },
    )
    assert put_resp.status_code == 200
    put_voice = put_resp.json()["voice"]
    assert put_voice["spotify_client_id"] == client_id
    assert put_voice["spotify_client_secret"] == ""
    assert put_voice["spotify_credentials_set"] is True
    assert client_secret not in put_resp.text

    persisted = repo.load()
    assert persisted.voice.spotify_client_id == client_id
    assert persisted.voice.spotify_client_secret == client_secret

    # 2. GET /api/config masks secret
    get_resp = client.get("/api/config")
    assert get_resp.status_code == 200
    get_voice = get_resp.json()["voice"]
    assert get_voice["spotify_client_id"] == client_id
    assert get_voice["spotify_client_secret"] == ""
    assert get_voice["spotify_credentials_set"] is True
    assert client_secret not in get_resp.text

    # 3. WS state/snapshot (handshake AND TelemetryHub broadcast serializer) masks secret
    from gesture_media_panel.application.telemetry_hub import _serialize_app_config

    hub_serialized = _serialize_app_config(repo.load())
    assert hub_serialized["voice"]["spotify_client_id"] == client_id
    assert hub_serialized["voice"]["spotify_client_secret"] == ""
    assert hub_serialized["voice"]["spotify_credentials_set"] is True

    with client.websocket_connect(
        "/ws/v1",
        headers={"Origin": "http://127.0.0.1:8765"},
    ) as ws:
        ws.send_json(
            {
                "v": "1.0",
                "type": "client/hello",
                "ts": 1000,
                "source": "panel",
                "payload": {"role": "panel", "subscribe": ["state/snapshot"]},
            }
        )
        _ack = ws.receive_json()
        snapshot = ws.receive_json()
        assert snapshot["type"] == "state/snapshot"
        snap_voice = snapshot["payload"]["config"]["voice"]
        assert snap_voice["spotify_client_id"] == client_id
        assert snap_voice["spotify_client_secret"] == ""
        assert snap_voice["spotify_credentials_set"] is True

    # 4. Subsequent PUT omitting spotify_client_secret preserves stored secret
    keep_resp = client.put("/api/config", json={"voice": {"language": "en"}})
    assert keep_resp.status_code == 200
    assert keep_resp.json()["voice"]["spotify_client_secret"] == ""
    assert keep_resp.json()["voice"]["spotify_credentials_set"] is True
    assert repo.load().voice.spotify_client_secret == client_secret

    # 5. Explicit empty secret clears credentials_set
    clear_resp = client.put(
        "/api/config",
        json={"voice": {"spotify_client_id": "", "spotify_client_secret": ""}},
    )
    assert clear_resp.status_code == 200
    assert clear_resp.json()["voice"]["spotify_client_id"] == ""
    assert clear_resp.json()["voice"]["spotify_client_secret"] == ""
    assert clear_resp.json()["voice"]["spotify_credentials_set"] is False
    assert repo.load().voice.spotify_client_secret == ""


def test_unified_mode_endpoints_all_four_modes_and_origin_guard(tmp_path: Path) -> None:
    voice = FakeVoiceOrchestrator()
    app, repo, _, vision, *_ = _build_test_stack(tmp_path, voice_orchestrator=voice)
    client = TestClient(app)
    valid_headers = {"Origin": "http://127.0.0.1:8765"}

    # Initial state: camera active, voice enabled out-of-the-box -> "both"
    initial_mode = client.get("/api/mode")
    assert initial_mode.status_code == 200
    assert initial_mode.json() == {
        "mode": "both",
        "camera_paused": False,
        "voice_enabled": True,
    }
    assert client.get("/api/status").json()["mode"] == "both"

    # Switch to all 4 unified modes (toggling voice OFF and back ON)
    cases = [
        ("gestures", False, False),
        ("paused", True, False),
        ("voice", True, True),
        ("both", False, True),
    ]
    for target_mode, expected_cam_paused, expected_voice_enabled in cases:
        resp = client.post("/api/mode", json={"mode": target_mode}, headers=valid_headers)
        assert resp.status_code == 200
        assert resp.json() == {
            "mode": target_mode,
            "camera_paused": expected_cam_paused,
            "voice_enabled": expected_voice_enabled,
        }
        assert vision.camera_enabled is (not expected_cam_paused)
        assert repo.load().voice.enabled is expected_voice_enabled
        assert client.get("/api/mode").json()["mode"] == target_mode
        assert client.get("/api/status").json()["mode"] == target_mode

    # Invalid mode -> 422
    assert (
        client.post("/api/mode", json={"mode": "turbo"}, headers=valid_headers).status_code == 422
    )
    assert client.post("/api/mode", json={}, headers=valid_headers).status_code == 422

    # Bad Origin -> 403
    for bad_origin in ("https://evil.example", "http://localhost:3000", "null"):
        resp_bad = client.post(
            "/api/mode",
            json={"mode": "both"},
            headers={"Origin": bad_origin},
        )
        assert resp_bad.status_code == 403


def test_audio_volume_endpoint_sets_level_mute_target_and_guards_origin(tmp_path: Path) -> None:
    app, _, _, _, audio, _ = _build_test_stack(tmp_path)
    client = TestClient(app)
    valid_headers = {"Origin": "http://127.0.0.1:8765"}

    # Set master volume to 65%
    resp_vol = client.post(
        "/api/audio/volume",
        json={"level_percent": 65},
        headers=valid_headers,
    )
    assert resp_vol.status_code == 200
    assert resp_vol.json()["volume"] == pytest.approx(0.65)
    assert audio.get_state().volume == pytest.approx(0.65)

    # Set explicit target app volume & mute
    resp_app = client.post(
        "/api/audio/volume",
        json={"level_percent": 30, "target_app": "spotify.exe", "muted": True},
        headers=valid_headers,
    )
    assert resp_app.status_code == 200
    body = resp_app.json()
    assert body["volume"] == pytest.approx(0.30)
    assert body["muted"] is True
    assert body["effective_target"] == "spotify.exe"

    # Unmute only (without changing volume)
    resp_unmute = client.post(
        "/api/audio/volume",
        json={"muted": False},
        headers=valid_headers,
    )
    assert resp_unmute.status_code == 200
    assert resp_unmute.json()["muted"] is False
    assert resp_unmute.json()["volume"] == pytest.approx(0.30)

    # Invalid payloads -> 422
    for bad in (
        {},
        {"level_percent": -5},
        {"level_percent": 105},
        {"level_percent": True},
        {"muted": "yes"},
        {"level_percent": 50, "target_app": "   "},
    ):
        assert (
            client.post("/api/audio/volume", json=bad, headers=valid_headers).status_code == 422
        )

    # Bad Origin -> 403
    assert (
        client.post(
            "/api/audio/volume",
            json={"level_percent": 50},
            headers={"Origin": "https://evil.example"},
        ).status_code
        == 403
    )


def test_updates_status_and_check_endpoints_with_origin_guard(tmp_path: Path) -> None:
    from gesture_media_panel.domain.update_models import UpdateStatus

    # 1. Default without update_checker configured -> idle on GET, 503 on POST
    app_default, *_ = _build_test_stack(tmp_path / "default")
    client_default = TestClient(app_default)
    idle_resp = client_default.get("/api/updates/status")
    assert idle_resp.status_code == 200
    assert idle_resp.json()["status"] == "idle"
    assert idle_resp.json()["update_available"] is False

    unavail_resp = client_default.post(
        "/api/updates/check",
        headers={"Origin": "http://127.0.0.1:8765"},
    )
    assert unavail_resp.status_code == 503

    # 2. Wired update_checker -> GET returns cached status, POST invokes check_now
    class _FakeUpdateChecker:
        def __init__(self) -> None:
            self.checks = 0
            self._status = UpdateStatus(status="idle", current_version="1.0.0")

        def get_status(self) -> UpdateStatus:
            return self._status

        def check_now(self) -> UpdateStatus:
            self.checks += 1
            self._status = UpdateStatus(
                status="update_available",
                current_version="1.0.0",
                latest_version="1.2.0",
                update_available=True,
                release_url="https://github.com/Ghoul-JS/gesture-media-panel/releases/tag/v1.2.0",
                installer_download_url=(
                    "https://github.com/Ghoul-JS/gesture-media-panel/releases/download/"
                    "v1.2.0/NumbanaSetup-1.2.0.exe"
                ),
                release_name="Numbana v1.2.0",
                checked_at_ms=999999,
            )
            return self._status

    checker = _FakeUpdateChecker()
    app, *_ = _build_test_stack(tmp_path / "wired", update_checker=checker)
    client = TestClient(app)

    assert client.get("/api/updates/status").json()["status"] == "idle"

    # Bad Origin on POST /api/updates/check -> 403
    bad_origin_resp = client.post(
        "/api/updates/check",
        headers={"Origin": "https://evil.example"},
    )
    assert bad_origin_resp.status_code == 403
    assert checker.checks == 0

    # Valid Origin -> runs check_now and returns update_available payload
    ok_resp = client.post(
        "/api/updates/check",
        headers={"Origin": "http://127.0.0.1:8765"},
    )
    assert ok_resp.status_code == 200
    body = ok_resp.json()
    assert checker.checks == 1
    assert body["status"] == "update_available"
    assert body["latest_version"] == "1.2.0"
    assert body["update_available"] is True
    assert body["installer_download_url"].endswith("NumbanaSetup-1.2.0.exe")

    # Subsequent GET reflects cached status
    assert client.get("/api/updates/status").json() == body


def test_post_mode_between_camera_active_modes_keeps_real_fsm_active(
    tmp_path: Path,
    fake_clock: Any,
) -> None:
    from fixtures.hand_landmarks import make_hand_frame, make_open_palm
    from gesture_media_panel.application.vision_orchestrator import VisionOrchestrator
    from gesture_media_panel.domain.models import CameraConfig
    from gesture_media_panel.ports.vision import CapturedVisionFrame

    class _InlineVisionSource:
        def __init__(self) -> None:
            self._running = False
            self.next_frames: list[CapturedVisionFrame] = []
            self._fid = 0

        @property
        def is_running(self) -> bool:
            return self._running

        def start(self, config: CameraConfig) -> None:
            self._running = True

        def stop(self) -> None:
            self._running = False

        def close(self) -> None:
            self._running = False

        def update_config(self, config: CameraConfig) -> None:
            return None

        def read_hand_frame(self, *, encode_preview_jpeg: bool = False) -> CapturedVisionFrame:
            if self.next_frames:
                return self.next_frames.pop(0)
            self._fid += 1
            return CapturedVisionFrame(
                hand_frame=make_hand_frame(
                    None,
                    timestamp_ms=fake_clock.monotonic_ms(),
                    frame_id=self._fid,
                ),
                preview_jpeg=None,
            )

    repo = JsonConfigRepository(config_path=tmp_path / "config.json")
    cfg = AppConfig()
    repo.save(cfg)
    hub = TelemetryHub()
    audio = FakeAudioController()
    dispatcher = FakeCommandDispatcher(audio)
    source = _InlineVisionSource()
    orch = VisionOrchestrator(
        vision_source=source,
        config=cfg,
        audio_controller=audio,
        event_publisher=hub,
        clock_s=fake_clock.monotonic,
    )

    # Spy on resume() calls to verify POST /api/mode guards redundant camera toggles
    resume_calls = 0
    real_resume = orch.resume

    def _tracked_resume() -> None:
        nonlocal resume_calls
        resume_calls += 1
        real_resume()

    orch.resume = _tracked_resume  # type: ignore[method-assign]

    # Open camera so it is running, health=OK, fsm_state=IDLE
    orch.run_once()
    assert source.is_running is True
    assert orch.health == SystemHealthState.OK
    assert orch.fsm_state == FSMState.IDLE

    app = create_web_app(
        config_repository=repo,
        telemetry_hub=hub,
        vision_orchestrator=orch,
        audio_controller=audio,
        command_dispatcher=dispatcher,
        voice_orchestrator=FakeVoiceOrchestrator(),
        now_playing_provider=FakeNowPlayingProvider(),
        extension_registry=ExtensionRegistry(),
        initial_config=cfg,
        port=8765,
        mjpeg_frame_timeout_s=0.1,
    )
    client = TestClient(app)
    headers = {"Origin": "http://127.0.0.1:8765"}

    # Transition "both" -> "gestures" -> "both" -> "both" while camera is active
    for target_mode in ("gestures", "both", "gestures", "both", "both"):
        resp = client.post("/api/mode", json={"mode": target_mode}, headers=headers)
        assert resp.status_code == 200
        assert resp.json()["mode"] == target_mode
        assert resp.json()["camera_paused"] is False
        assert orch.health == SystemHealthState.OK
        assert orch.fsm_state == FSMState.IDLE
        assert orch.fsm_state != FSMState.DISABLED

    # Guard prevented redundant camera resume calls during camera-active mode switches
    assert resume_calls == 0

    # Explicit redundant POST /api/camera/resume also keeps camera healthy & FSM IDLE
    resume_resp = client.post("/api/camera/resume")
    assert resume_resp.status_code == 200
    assert resume_resp.json()["health"] == "OK"
    assert resume_resp.json()["fsm_state"] == "IDLE"

    # Gestures still process normally after mode transitions
    source.next_frames = [
        CapturedVisionFrame(make_hand_frame(make_open_palm(), timestamp_ms=3000, frame_id=10)),
        CapturedVisionFrame(make_hand_frame(make_open_palm(), timestamp_ms=3360, frame_id=11)),
    ]
    orch.run_once()
    orch.run_once()
    assert orch.health == SystemHealthState.OK
    assert orch.fsm_state == FSMState.ARMED


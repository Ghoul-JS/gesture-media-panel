"""Unit tests for the Numbana desktop icon generator and floating bubble helpers/client."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any
from urllib.request import Request

import pytest
from PIL import Image

from gesture_media_panel.adapters.desktop import (
    BubbleApiClient,
    compute_popover_position,
    ensure_numbana_ico,
    extract_update_banner_info,
    generate_numbana_icon_image,
    is_safe_github_release_url,
    open_update_download,
    resolve_orb_visual,
    run_bubble_ui,
)
from gesture_media_panel.adapters.desktop.numbana_bubble import (
    _create_bubble_windows,
    _extract_dialog_lines,
    _is_hands_free_active,
)


class _FakeHttpResponse:
    """Minimal context-manager HTTP response stub for urllib.request tests."""

    def __init__(self, payload: dict[str, Any], status: int = 200) -> None:
        self._body = json.dumps(payload).encode("utf-8")
        self.status = status

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeHttpResponse:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None


class _RecordingOpener:
    """Mock urllib opener that records every Request and returns scripted JSON payloads."""

    def __init__(self, routes: dict[tuple[str, str], dict[str, Any]] | None = None) -> None:
        self.routes: dict[tuple[str, str], dict[str, Any]] = routes or {}
        self.calls: list[dict[str, Any]] = []

    def __call__(self, req: Request, timeout: float | None = None) -> _FakeHttpResponse:
        method = req.get_method().upper()
        url = req.full_url
        headers = {k.lower(): v for k, v in req.header_items()}
        body_raw = req.data.decode("utf-8") if isinstance(req.data, (bytes, bytearray)) else None
        body_json = json.loads(body_raw) if body_raw else None
        self.calls.append(
            {
                "method": method,
                "url": url,
                "headers": headers,
                "body": body_json,
                "timeout": timeout,
            }
        )
        # Match by (METHOD, path) suffix
        for (route_method, route_path), resp_payload in self.routes.items():
            if route_method.upper() == method and url.endswith(route_path):
                return _FakeHttpResponse(resp_payload)
        return _FakeHttpResponse({"ok": True})


class TestIconGenerator:
    """Tests for generate_numbana_icon_image and ensure_numbana_ico."""

    @pytest.mark.parametrize("size", [256, 128, 64, 32, 16])
    def test_generate_numbana_icon_image_returns_valid_rgba(self, size: int) -> None:
        img = generate_numbana_icon_image(size=size)
        assert isinstance(img, Image.Image)
        assert img.mode == "RGBA"
        assert img.size == (size, size)

        # Corner outside the circular orb should be transparent
        corner_alpha = img.getpixel((0, 0))[3]
        assert corner_alpha == 0

        # Center pixel inside the orb should be opaque
        center_alpha = img.getpixel((size // 2, size // 2))[3]
        assert center_alpha == 255

    def test_generate_numbana_icon_image_rejects_non_positive_size(self) -> None:
        with pytest.raises(ValueError, match="positive"):
            generate_numbana_icon_image(0)
        with pytest.raises(ValueError, match="positive"):
            generate_numbana_icon_image(-16)

    def test_ensure_numbana_ico_writes_valid_multires_ico(self, tmp_path: Path) -> None:
        target = tmp_path / "nested" / "numbana.ico"
        written = ensure_numbana_ico(target)

        assert written == target
        assert written.is_file()
        raw_bytes = written.read_bytes()
        assert len(raw_bytes) > 0

        with Image.open(io.BytesIO(raw_bytes)) as ico:
            assert ico.format == "ICO"
            sizes = ico.info.get("sizes") or set()
            assert (256, 256) in sizes
            assert (64, 64) in sizes
            assert (32, 32) in sizes
            assert (16, 16) in sizes


class TestResolveOrbVisual:
    """Tests for pure resolve_orb_visual across every Numbana visual state."""

    @pytest.mark.parametrize(
        ("status", "expected"),
        [
            ({"voice": {"state": "CAPTURING"}}, ("#a855f7", "Escuchando", True)),
            ({"voice": {"state": "SPEAKING"}}, ("#a855f7", "Hablando", True)),
            ({"voice": {"state": "AWAITING_CONFIRMATION"}}, ("#f59e0b", "Confirmar", True)),
            ({"fsm_state": "ACTIVE_SEEK"}, ("#a855f7", "Scrubbing", True)),
            ({"fsm_state": "ACTIVE_VOLUME"}, ("#06b6d4", "Volumen", True)),
            ({"fsm_state": "ARMED"}, ("#22c55e", "Gesto armado", False)),
            ({"voice": {"state": "LISTENING_WAKE"}}, ("#10b981", "Di Numbana", False)),
            ({"mode": "paused", "fsm_state": "IDLE"}, ("#64748b", "Pausado", False)),
            ({"fsm_state": "IDLE", "voice": {"state": "IDLE"}}, ("#3b82f6", "Listo", False)),
            ({}, ("#3b82f6", "Listo", False)),
        ],
    )
    def test_resolve_orb_visual_all_states(
        self,
        status: dict[str, Any],
        expected: tuple[str, str, bool],
    ) -> None:
        assert resolve_orb_visual(status) == expected

    def test_voice_capturing_takes_priority_over_gesture_armed(self) -> None:
        status = {
            "mode": "both",
            "fsm_state": "ARMED",
            "voice": {"state": "CAPTURING"},
        }
        assert resolve_orb_visual(status) == ("#a855f7", "Escuchando", True)

    def test_active_volume_takes_priority_over_passive_wake(self) -> None:
        status = {
            "mode": "both",
            "fsm_state": "ACTIVE_VOLUME",
            "voice": {"state": "LISTENING_WAKE"},
        }
        assert resolve_orb_visual(status) == ("#06b6d4", "Volumen", True)

    def test_voice_only_mode_with_paused_camera_shows_wake_not_paused(self) -> None:
        status = {
            "mode": "voice",
            "health": "PAUSED",
            "fsm_state": "DISABLED",
            "voice": {"state": "LISTENING_WAKE"},
        }
        assert resolve_orb_visual(status) == ("#10b981", "Di Numbana", False)


class TestComputePopoverPosition:
    """Tests for compute_popover_position clamping near all 4 screen edges."""

    @pytest.mark.parametrize(
        ("name", "orb_rect", "expected_side"),
        [
            ("bottom_right", (1828, 988, 64, 64), "left"),
            ("top_right", (1828, 28, 64, 64), "left"),
            ("top_left", (28, 28, 64, 64), "right"),
            ("bottom_left", (28, 988, 64, 64), "right"),
            ("overflow_top_left", (-20, -20, 64, 64), "right"),
            ("overflow_bottom_right", (1900, 1060, 64, 64), "left"),
        ],
    )
    def test_clamps_inside_primary_screen_edges(
        self,
        name: str,
        orb_rect: tuple[int, int, int, int],
        expected_side: str,
    ) -> None:
        screen = (0, 0, 1920, 1080)
        pop_w, pop_h = (320, 380)
        x, y = compute_popover_position(orb_rect, (pop_w, pop_h), screen, gap=12)

        # Must never clip off-screen
        assert screen[0] <= x <= screen[0] + screen[2] - pop_w, f"{name}: x={x} out of bounds"
        assert screen[1] <= y <= screen[1] + screen[3] - pop_h, f"{name}: y={y} out of bounds"

        if expected_side == "left":
            assert x + pop_w <= orb_rect[0] or x == screen[0]
        else:
            assert x >= orb_rect[0] + orb_rect[2] or x == screen[0] + screen[2] - pop_w

    def test_negative_secondary_monitor_origin_is_respected(self) -> None:
        screen = (-1920, 0, 1920, 1080)
        pop_w, pop_h = (320, 360)
        # Orb near left edge of negative-X monitor
        x, y = compute_popover_position((-1900, 1000, 64, 64), (pop_w, pop_h), screen, gap=12)
        assert -1920 <= x <= -320
        assert 0 <= y <= 1080 - pop_h


class TestBubbleApiClient:
    """Tests for BubbleApiClient REST requests and Origin headers."""

    def test_set_mode_posts_expected_json_and_origin(self) -> None:
        opener = _RecordingOpener({("POST", "/api/mode"): {"mode": "both"}})
        client = BubbleApiClient("http://127.0.0.1:8765/", opener=opener)

        resp = client.set_mode("both")
        assert resp == {"mode": "both"}
        assert len(opener.calls) == 1
        call = opener.calls[0]
        assert call["method"] == "POST"
        assert call["url"] == "http://127.0.0.1:8765/api/mode"
        assert call["headers"]["origin"] == "http://127.0.0.1:8765"
        assert call["headers"]["content-type"] == "application/json"
        assert call["body"] == {"mode": "both"}
        assert call["timeout"] == pytest.approx(1.5)

    def test_set_mode_rejects_invalid_mode(self) -> None:
        client = BubbleApiClient(opener=_RecordingOpener())
        with pytest.raises(ValueError, match="Unsupported mode"):
            client.set_mode("turbo")

    def test_trigger_listen_posts_voice_listen(self) -> None:
        opener = _RecordingOpener({("POST", "/api/voice/listen"): {"started": True}})
        client = BubbleApiClient("http://127.0.0.1:9001", opener=opener)

        resp = client.trigger_listen()
        assert resp == {"started": True}
        call = opener.calls[0]
        assert call["method"] == "POST"
        assert call["url"] == "http://127.0.0.1:9001/api/voice/listen"
        assert call["headers"]["origin"] == "http://127.0.0.1:9001"

    def test_resolve_confirmation_posts_decision(self) -> None:
        opener = _RecordingOpener({("POST", "/api/voice/confirm"): {"ok": True}})
        client = BubbleApiClient("http://127.0.0.1:8765", opener=opener)

        client.resolve_confirmation("confirm")
        assert opener.calls[0]["method"] == "POST"
        assert opener.calls[0]["url"].endswith("/api/voice/confirm")
        assert opener.calls[0]["body"] == {"decision": "confirm"}

        with pytest.raises(ValueError, match="Unsupported decision"):
            client.resolve_confirmation("maybe")

    def test_set_volume_and_toggle_mute_post_audio_volume(self) -> None:
        opener = _RecordingOpener({("POST", "/api/audio/volume"): {"volume": 0.72, "muted": True}})
        client = BubbleApiClient("http://127.0.0.1:8765", opener=opener)

        client.set_volume(72, target_app="spotify.exe")
        client.toggle_mute()
        client.toggle_mute()

        assert len(opener.calls) == 3
        assert opener.calls[0]["method"] == "POST"
        assert opener.calls[0]["url"] == "http://127.0.0.1:8765/api/audio/volume"
        assert opener.calls[0]["body"] == {"level_percent": 72, "target_app": "spotify.exe"}

        assert opener.calls[1]["method"] == "POST"
        assert opener.calls[1]["url"] == "http://127.0.0.1:8765/api/audio/volume"
        assert opener.calls[1]["body"] == {"muted": True}

        assert opener.calls[2]["method"] == "POST"
        assert opener.calls[2]["url"] == "http://127.0.0.1:8765/api/audio/volume"
        assert opener.calls[2]["body"] == {"muted": False}

    def test_set_target_app_puts_config(self) -> None:
        opener = _RecordingOpener({("PUT", "/api/config"): {"volume": {"target_app": "opera.exe"}}})
        client = BubbleApiClient("http://127.0.0.1:8765", opener=opener)

        client.set_target_app("opera.exe")
        assert opener.calls[0]["method"] == "PUT"
        assert opener.calls[0]["url"] == "http://127.0.0.1:8765/api/config"
        assert opener.calls[0]["body"] == {"volume": {"target_app": "opera.exe"}}

    def test_set_hands_free_puts_expected_voice_config_payloads(self) -> None:
        opener = _RecordingOpener({("PUT", "/api/config"): {"voice": {"enabled": True}}})
        client = BubbleApiClient("http://127.0.0.1:8765", opener=opener)

        assert client.set_hands_free(True) is True
        assert client.set_hands_free(False) is True

        assert len(opener.calls) == 2
        assert opener.calls[0]["method"] == "PUT"
        assert opener.calls[0]["url"] == "http://127.0.0.1:8765/api/config"
        assert opener.calls[0]["headers"]["origin"] == "http://127.0.0.1:8765"
        assert opener.calls[0]["body"] == {
            "voice": {
                "enabled": True,
                "wake_word_enabled": True,
                "wake_word_mode": "numbana",
            }
        }

        assert opener.calls[1]["method"] == "PUT"
        assert opener.calls[1]["url"] == "http://127.0.0.1:8765/api/config"
        assert opener.calls[1]["body"] == {"voice": {"wake_word_enabled": False}}

    def test_fetch_state_merges_status_voice_and_sessions(self) -> None:
        opener = _RecordingOpener(
            {
                ("GET", "/api/status"): {
                    "health": "OK",
                    "fsm_state": "IDLE",
                    "camera_enabled": True,
                    "audio": {"configured_target": "master", "volume": 0.55, "muted": False},
                },
                ("GET", "/api/voice/status"): {
                    "enabled": True,
                    "state": "LISTENING_WAKE",
                    "last_transcript": "hola numbana",
                },
                ("GET", "/api/audio/sessions"): {
                    "configured_target": "master",
                    "sessions": [{"process_name": "spotify.exe", "display_name": "Spotify"}],
                },
            }
        )
        client = BubbleApiClient("http://127.0.0.1:8765", opener=opener)

        state = client.fetch_state()
        assert state["connected"] is True
        assert state["mode"] == "both"
        assert state["voice"]["state"] == "LISTENING_WAKE"
        assert state["audio_sessions"][0]["process_name"] == "spotify.exe"
        assert len(opener.calls) == 3

    def test_fetch_state_handles_offline_backend_gracefully(self) -> None:
        def _boom(_req: Request, timeout: float | None = None) -> Any:
            raise ConnectionRefusedError("backend offline")

        client = BubbleApiClient("http://127.0.0.1:8765", opener=_boom)
        state = client.fetch_state()
        assert state["connected"] is False
        assert "backend offline" in state["error"]

    def test_fetch_and_check_update_status_endpoints(self) -> None:
        opener = _RecordingOpener(
            {
                ("GET", "/api/updates/status"): {
                    "status": "update_available",
                    "current_version": "1.0.0",
                    "latest_version": "1.2.0",
                    "update_available": True,
                },
                ("POST", "/api/updates/check"): {
                    "status": "up_to_date",
                    "current_version": "1.0.0",
                    "latest_version": "1.0.0",
                    "update_available": False,
                },
            }
        )
        client = BubbleApiClient("http://127.0.0.1:8765", opener=opener)

        got = client.fetch_update_status()
        assert got["update_available"] is True
        assert opener.calls[0]["method"] == "GET"
        assert opener.calls[0]["url"] == "http://127.0.0.1:8765/api/updates/status"

        checked = client.check_updates_now()
        assert checked["status"] == "up_to_date"
        assert opener.calls[1]["method"] == "POST"
        assert opener.calls[1]["url"] == "http://127.0.0.1:8765/api/updates/check"


class TestBubbleUpdateBanner:
    """Tests for update URL safety, banner extraction, and Qt popover/orb update UI."""

    def test_safe_github_url_and_open_download(self) -> None:
        good_url = (
            "https://github.com/Ghoul-JS/gesture-media-panel/releases/download/"
            "v1.2.0/NumbanaSetup-1.2.0.exe"
        )
        assert is_safe_github_release_url(good_url) is True
        assert is_safe_github_release_url("https://evil.example/NumbanaSetup.exe") is False
        assert is_safe_github_release_url("http://github.com/foo/bar") is False
        assert is_safe_github_release_url("https://github.com@evil.example/x") is False

        opened: list[str] = []
        assert open_update_download(good_url, opener=opened.append) is True
        assert opened == [good_url]

        assert open_update_download("https://evil.example/bad.exe", opener=opened.append) is False
        assert opened == [good_url]

    def test_extract_update_banner_info_prefers_installer_and_rejects_untrusted(self) -> None:
        installer_url = (
            "https://github.com/Ghoul-JS/gesture-media-panel/releases/download/"
            "v1.4.0/NumbanaSetup-1.4.0.exe"
        )
        release_url = "https://github.com/Ghoul-JS/gesture-media-panel/releases/tag/v1.4.0"

        visible, label, url = extract_update_banner_info(
            {
                "update": {
                    "update_available": True,
                    "latest_version": "1.4.0",
                    "installer_download_url": installer_url,
                    "release_url": release_url,
                }
            }
        )
        assert visible is True
        assert label == "Nueva versión v1.4.0 disponible"
        assert url == installer_url

        # Falls back to release_url if installer URL is untrusted
        visible_fb, _label_fb, url_fb = extract_update_banner_info(
            {
                "update": {
                    "update_available": True,
                    "latest_version": "1.4.0",
                    "installer_download_url": "https://evil.example/bad.exe",
                    "release_url": release_url,
                }
            }
        )
        assert visible_fb is True
        assert url_fb == release_url

        # Hidden when both URLs are untrusted or update_available is False
        assert extract_update_banner_info(
            {
                "update": {
                    "update_available": True,
                    "latest_version": "1.4.0",
                    "installer_download_url": "https://evil.example/bad.exe",
                    "release_url": "https://evil.example/release",
                }
            }
        ) == (False, "", "")
        assert extract_update_banner_info({"update": {"update_available": False}}) == (
            False,
            "",
            "",
        )

    def test_popover_update_banner_visibility_and_download_click(self) -> None:
        import os

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance() or QApplication([])
        assert app is not None

        opened_urls: list[str] = []

        def _fake_open(url: str) -> bool:
            opened_urls.append(url)
            return True

        client = BubbleApiClient("http://127.0.0.1:8765", opener=_RecordingOpener())
        popover, orb = _create_bubble_windows(
            api=client,
            run_async=lambda fn: fn(),
            open_settings=lambda: None,
            quit_application=lambda: None,
            open_update_url=_fake_open,
        )

        # Initially hidden
        assert popover._update_banner.isHidden() is True
        assert orb._update_available is False

        dl_url = (
            "https://github.com/Ghoul-JS/gesture-media-panel/releases/download/"
            "v1.5.0/NumbanaSetup-1.5.0.exe"
        )
        state_with_update = {
            "connected": True,
            "mode": "both",
            "fsm_state": "IDLE",
            "audio": {"volume": 0.5, "muted": False, "configured_target": "master"},
            "voice": {"state": "IDLE"},
            "update": {
                "status": "update_available",
                "current_version": "1.0.0",
                "latest_version": "1.5.0",
                "update_available": True,
                "release_url": "https://github.com/Ghoul-JS/gesture-media-panel/releases/tag/v1.5.0",
                "installer_download_url": dl_url,
            },
        }
        orb.apply_state(state_with_update)
        popover.apply_state(state_with_update)

        assert popover._update_banner.isHidden() is False
        assert popover._update_label.text() == "Nueva versión v1.5.0 disponible"
        assert orb._update_available is True
        assert "Actualización disponible" in orb.toolTip()

        # Clicking "Descargar" opens the verified GitHub installer URL
        popover._update_download_btn.click()
        assert opened_urls == [dl_url]

        # Applying up-to-date state hides the banner and clears orb badge
        state_up_to_date = dict(state_with_update)
        state_up_to_date["update"] = {
            "status": "up_to_date",
            "current_version": "1.5.0",
            "latest_version": "1.5.0",
            "update_available": False,
        }
        orb.apply_state(state_up_to_date)
        popover.apply_state(state_up_to_date)
        assert popover._update_banner.isHidden() is True
        assert orb._update_available is False

        popover.close()
        orb.close()


def test_extract_dialog_lines_handles_transcript_dict_and_plain_string() -> None:
    # Real /api/voice/status shape: last_transcript is a serialized dict
    state_dict = {
        "voice": {
            "last_transcript": {
                "text": "Ahora, FL Studio.",
                "language": "Spanish",
                "confidence": 0.439,
                "latency_ms": 215.4,
                "timestamp_ms": 1700000000000,
            },
            "last_reply": "Abriendo FL Studio 2024.",
        }
    }
    transcript, reply = _extract_dialog_lines(state_dict)
    assert transcript == "Ahora, FL Studio."
    assert reply == "Abriendo FL Studio 2024."
    assert "{" not in transcript
    assert "confidence" not in transcript

    # Backwards compatibility: plain string last_transcript + dict last_action fallback
    state_str = {
        "voice": {
            "last_transcript": "  hola numbana  ",
            "last_reply": "",
            "last_action": {
                "tool_name": "open_app",
                "summary": "Abriendo Spotify.",
                "detail": "ok",
            },
        }
    }
    transcript_str, reply_str = _extract_dialog_lines(state_str)
    assert transcript_str == "hola numbana"
    assert reply_str == "Abriendo Spotify."

    # Defensive: dicts lacking string keys must NEVER leak raw dict reprs
    state_weird = {
        "voice": {
            "last_transcript": {"confidence": 0.5, "language": "es"},
            "last_reply": {"nested": {"bad": True}},
            "last_action": {"summary": {"not_a_str": 123}},
        }
    }
    transcript_weird, reply_weird = _extract_dialog_lines(state_weird)
    assert transcript_weird == ""
    assert reply_weird == ""


def test_pyside6_import_and_lazy_entrypoint_available() -> None:
    import PySide6.QtWidgets as qt_widgets

    assert hasattr(qt_widgets, "QApplication")
    assert callable(run_bubble_ui)


class TestBubbleHandsFreeToggle:
    """Tests for the quick hands-free 'Numbana' checkbox in NumbanaPopoverWindow."""

    @pytest.mark.parametrize(
        ("voice", "expected"),
        [
            ({"enabled": True, "wake_word_enabled": True, "wake_word_mode": "numbana"}, True),
            ({"enabled": True, "wake_word_enabled": True}, True),
            ({"enabled": True, "wake_word_enabled": True, "wake_word_mode": "openwakeword"}, True),
            ({"enabled": True, "wake_word_enabled": True, "wake_word_mode": "off"}, False),
            ({"enabled": True, "wake_word_enabled": False, "wake_word_mode": "numbana"}, False),
            ({"enabled": False, "wake_word_enabled": True, "wake_word_mode": "numbana"}, False),
            ({}, False),
        ],
    )
    def test_is_hands_free_active_helper(self, voice: dict[str, Any], expected: bool) -> None:
        assert _is_hands_free_active({"voice": voice}) is expected

    def test_popover_hands_free_toggle_sync_no_loop_and_click_triggers_api(self) -> None:
        import os

        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance() or QApplication([])
        assert app is not None

        opener = _RecordingOpener({("PUT", "/api/config"): {"ok": True}})
        client = BubbleApiClient("http://127.0.0.1:8765", opener=opener)
        popover, orb = _create_bubble_windows(
            api=client,
            run_async=lambda fn: fn(),
            open_settings=lambda: None,
            quit_application=lambda: None,
        )

        checkbox = popover._hands_free_checkbox
        assert checkbox.text() == 'Escucha manos libres ("Numbana")'

        base_state: dict[str, Any] = {
            "connected": True,
            "mode": "both",
            "fsm_state": "IDLE",
            "audio": {"volume": 0.5, "muted": False, "configured_target": "master"},
            "voice": {
                "enabled": True,
                "state": "LISTENING_WAKE",
                "wake_word_enabled": True,
                "wake_word_mode": "numbana",
            },
        }

        # Polling syncs checkbox -> checked WITHOUT triggering PUT /api/config
        popover.apply_state(base_state)
        assert checkbox.isChecked() is True
        assert popover._status_badge.text() == "Di Numbana"
        assert opener.calls == []

        # Polling with wake_word_enabled=False -> unchecked WITHOUT triggering PUT /api/config
        state_wake_off = dict(base_state)
        state_wake_off["voice"] = {
            "enabled": True,
            "state": "IDLE",
            "wake_word_enabled": False,
            "wake_word_mode": "numbana",
        }
        popover.apply_state(state_wake_off)
        assert checkbox.isChecked() is False
        assert popover._status_badge.text() == "Listo"
        assert opener.calls == []

        # Polling with voice.enabled=False (even if wake_word_enabled=True) -> unchecked, no PUT
        state_voice_off = dict(base_state)
        state_voice_off["mode"] = "gestures"
        state_voice_off["voice"] = {
            "enabled": False,
            "state": "OFF",
            "wake_word_enabled": True,
            "wake_word_mode": "numbana",
        }
        popover.apply_state(state_voice_off)
        assert checkbox.isChecked() is False
        assert opener.calls == []

        # User clicks checkbox ON -> triggers PUT /api/config with full wake enable payload
        checkbox.click()
        assert checkbox.isChecked() is True
        assert len(opener.calls) == 1
        assert opener.calls[0]["method"] == "PUT"
        assert opener.calls[0]["url"] == "http://127.0.0.1:8765/api/config"
        assert opener.calls[0]["body"] == {
            "voice": {
                "enabled": True,
                "wake_word_enabled": True,
                "wake_word_mode": "numbana",
            }
        }

        # User clicks checkbox OFF -> triggers PUT /api/config disabling only wake_word_enabled
        checkbox.click()
        assert checkbox.isChecked() is False
        assert len(opener.calls) == 2
        assert opener.calls[1]["method"] == "PUT"
        assert opener.calls[1]["body"] == {"voice": {"wake_word_enabled": False}}

        # Popover height resizes cleanly without clipping
        popover.adjustSize()
        assert popover.width() == 320
        assert popover.sizeHint().height() > 0

        popover.close()
        orb.close()

"""Tests for Composition Root and strictly ordered coordinated shutdown < 3 s (UI-REQ-10)."""

from __future__ import annotations

import os
import socket
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from gesture_media_panel.adapters.persistence import JsonConfigRepository
from gesture_media_panel.adapters.web import UvicornServerRunner, create_web_app
from gesture_media_panel.adapters.windows.audio_worker import AudioWorker
from gesture_media_panel.application.command_dispatcher import CommandDispatcher
from gesture_media_panel.application.telemetry_hub import TelemetryHub
from gesture_media_panel.application.vision_orchestrator import VisionOrchestrator
from gesture_media_panel.domain.events import HandFrame
from gesture_media_panel.domain.models import AppConfig, AudioState, CameraConfig, MediaCommand
from gesture_media_panel.main import ApplicationRuntime, configure_mplconfigdir
from gesture_media_panel.ports.vision import CapturedVisionFrame


class _OrderRecorder:
    def __init__(self) -> None:
        self.events: list[str] = []
        self._lock = threading.Lock()

    def record(self, name: str) -> None:
        with self._lock:
            self.events.append(name)


def _find_free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_configure_mplconfigdir_sets_env_var_in_appdata(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MPLCONFIGDIR", raising=False)
    app_data = tmp_path / "gesture-media-panel"

    result = configure_mplconfigdir(app_data_dir=app_data)
    expected = app_data / "mplconfig"
    assert result == expected
    assert expected.is_dir()
    assert os.environ["MPLCONFIGDIR"] == str(expected)


def test_shutdown_sequence_follows_exact_normative_order_and_is_idempotent() -> None:
    rec = _OrderRecorder()
    shutdown_event = threading.Event()

    class MockVision:
        def start(self) -> None:
            rec.record("vision.start")

        def stop(self, *, timeout_s: float = 1.0) -> None:
            assert shutdown_event.is_set()
            rec.record("vision.stop")

    class MockUvicorn:
        host = "127.0.0.1"
        url = "http://127.0.0.1:8765/"

        def start(self) -> int:
            rec.record("uvicorn.start")
            return 8765

        def stop(self, *, timeout_s: float = 1.0) -> None:
            rec.record("uvicorn.stop")

    class MockAudio:
        def start(self) -> None:
            rec.record("audio.start")

        def stop(self, *, timeout_s: float = 1.0) -> None:
            rec.record("audio.stop")

    class MockDispatcher:
        def close(self) -> None:
            rec.record("dispatcher.close")

    class MockTray:
        def set_panel_url(self, _url: str) -> None:
            return None

        def run(self) -> None:
            rec.record("tray.run")
            # Simulate user clicking "Salir" on the tray menu
            runtime.request_shutdown()
            shutdown_event.wait(timeout=1.0)

        def stop(self) -> None:
            rec.record("tray.stop")

    runtime = ApplicationRuntime(
        config_repository=object(),
        telemetry_hub=TelemetryHub(),
        audio_worker=MockAudio(),
        command_dispatcher=MockDispatcher(),
        vision_orchestrator=MockVision(),
        uvicorn_runner=MockUvicorn(),
        tray_adapter=MockTray(),
        shutdown_event=shutdown_event,
    )

    t0 = time.monotonic()
    exit_code = runtime.run_blocking(headless=False)
    elapsed_s = time.monotonic() - t0

    assert exit_code == 0
    assert elapsed_s < 3.0

    # Startup order: Audio -> Uvicorn -> Vision -> Tray
    assert rec.events[:4] == [
        "audio.start",
        "uvicorn.start",
        "vision.start",
        "tray.run",
    ]
    # Shutdown order (UI-REQ-10): Vision -> Uvicorn -> Audio -> Dispatcher -> Tray
    assert rec.events[4:] == [
        "vision.stop",
        "uvicorn.stop",
        "audio.stop",
        "dispatcher.close",
        "tray.stop",
    ]

    # Idempotency check: second shutdown call is a no-op
    before_len = len(rec.events)
    runtime.shutdown()
    assert len(rec.events) == before_len


def test_real_threaded_headless_lifecycle_releases_camera_com_and_port_under_3s(
    tmp_path: Path,
) -> None:
    port = _find_free_loopback_port()
    shutdown_event = threading.Event()
    camera_opened = threading.Event()
    com_events: list[str] = []
    vision_events: list[str] = []

    class FakeVisionSource:
        def __init__(self) -> None:
            self._running = False
            self._frame_id = 0

        @property
        def is_running(self) -> bool:
            return self._running

        def start(self, config: CameraConfig) -> None:
            self._running = True
            vision_events.append("camera.open")
            camera_opened.set()

        def stop(self) -> None:
            if self._running:
                self._running = False
                vision_events.append("camera.release")

        def close(self) -> None:
            self.stop()
            vision_events.append("tracker.close")

        def update_config(self, config: CameraConfig) -> None:
            return None

        def read_hand_frame(self, *, encode_preview_jpeg: bool = False) -> CapturedVisionFrame:
            self._frame_id += 1
            return CapturedVisionFrame(
                hand_frame=HandFrame(
                    frame_id=self._frame_id,
                    timestamp_ms=int(time.monotonic() * 1000),
                    hand_present=False,
                ),
                preview_jpeg=None,
            )

    class FakeInnerAudio:
        def get_state(self) -> AudioState:
            return AudioState("master", "master", 0.5, False, ())

        def set_volume(
            self,
            level: float,
            target: str,
            *,
            fallback_to_master: bool = True,
        ) -> AudioState:
            return self.get_state()

        def toggle_mute(self, target: str, *, fallback_to_master: bool = True) -> AudioState:
            return self.get_state()

        def set_mute(
            self,
            muted: bool,
            target: str,
            *,
            fallback_to_master: bool = True,
        ) -> AudioState:
            return self.get_state()

        def select_target(self, target: str, *, fallback_to_master: bool = True) -> AudioState:
            return self.get_state()

        def list_sessions(self, *, force_refresh: bool = False) -> tuple[Any, ...]:
            return ()

    class FakeMediaController:
        def send_command(self, command: MediaCommand, *, target_app: str = "master") -> bool:
            return True

        def supports(self, command: MediaCommand) -> bool:
            return command != MediaCommand.NOOP

    repo = JsonConfigRepository(config_path=tmp_path / "config.json")
    config = AppConfig(port=port)
    repo.save(config)

    hub = TelemetryHub()
    audio_worker = AudioWorker(
        controller_factory=FakeInnerAudio,
        co_initialize=lambda: com_events.append("CoInitialize"),
        co_uninitialize=lambda: com_events.append("CoUninitialize"),
        event_publisher=hub,
    )
    dispatcher = CommandDispatcher(
        audio_controller=audio_worker,
        media_controller=FakeMediaController(),
        config=config,
        event_publisher=hub,
    )
    vision_orchestrator = VisionOrchestrator(
        vision_source=FakeVisionSource(),
        config=config,
        command_dispatcher=dispatcher,
        audio_controller=audio_worker,
        event_publisher=hub,
        shutdown_event=shutdown_event,
    )
    app = create_web_app(
        config_repository=repo,
        telemetry_hub=hub,
        vision_orchestrator=vision_orchestrator,
        audio_controller=audio_worker,
        command_dispatcher=dispatcher,
        initial_config=config,
        port=port,
        shutdown_event=shutdown_event,
    )
    uvicorn_runner = UvicornServerRunner(app, host="127.0.0.1", port=port)

    runtime = ApplicationRuntime(
        config_repository=repo,
        telemetry_hub=hub,
        audio_worker=audio_worker,
        command_dispatcher=dispatcher,
        vision_orchestrator=vision_orchestrator,
        uvicorn_runner=uvicorn_runner,
        tray_adapter=None,
        shutdown_event=shutdown_event,
    )

    # Trigger shutdown deterministically once the camera has actually opened
    shutdown_started_at: list[float] = []

    def trigger_stop() -> None:
        camera_opened.wait(timeout=3.0)
        shutdown_started_at.append(time.monotonic())
        runtime.request_shutdown()

    stopper = threading.Thread(target=trigger_stop, daemon=True)
    stopper.start()

    code = runtime.run_blocking(headless=True)
    finished_at = time.monotonic()
    stopper.join(timeout=2.0)

    assert code == 0
    assert camera_opened.is_set()
    assert shutdown_started_at and (finished_at - shutdown_started_at[0]) < 3.0
    assert not vision_orchestrator.is_worker_alive
    assert not audio_worker.is_alive
    assert not uvicorn_runner.is_running
    assert "camera.release" in vision_events
    assert "tracker.close" in vision_events
    assert com_events == ["CoInitialize", "CoUninitialize"]

    # Verify loopback port was released cleanly and can be re-bound immediately
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", port))


def test_shutdown_lifecycle_starts_and_stops_smtc_scrub_worker() -> None:
    rec = _OrderRecorder()
    shutdown_event = threading.Event()

    class MockWorker:
        def __init__(self, prefix: str) -> None:
            self._prefix = prefix

        def start(self) -> int | None:
            rec.record(f"{self._prefix}.start")
            return 8765 if self._prefix == "uvicorn" else None

        def stop(self, *, timeout_s: float = 1.0) -> None:
            rec.record(f"{self._prefix}.stop")

    class MockScrubWorker:
        def __init__(self, *, available: bool) -> None:
            self.is_available = available

        def start(self) -> None:
            rec.record("smtc_scrub.start")

        def stop(self, *, timeout_s: float = 1.0) -> None:
            rec.record("smtc_scrub.stop")

    class MockDispatcher:
        def close(self) -> None:
            rec.record("dispatcher.close")

    uvicorn = MockWorker("uvicorn")
    uvicorn.host = "127.0.0.1"  # type: ignore[attr-defined]
    uvicorn.url = "http://127.0.0.1:8765/"  # type: ignore[attr-defined]

    runtime = ApplicationRuntime(
        config_repository=object(),
        telemetry_hub=TelemetryHub(),
        audio_worker=MockWorker("audio"),
        command_dispatcher=MockDispatcher(),
        vision_orchestrator=MockWorker("vision"),
        uvicorn_runner=uvicorn,
        smtc_scrub_worker=MockScrubWorker(available=True),
        shutdown_event=shutdown_event,
    )

    runtime.start()
    runtime.shutdown()

    assert rec.events == [
        "audio.start",
        "smtc_scrub.start",
        "uvicorn.start",
        "vision.start",
        "vision.stop",
        "uvicorn.stop",
        "audio.stop",
        "smtc_scrub.stop",
        "dispatcher.close",
    ]

    # When unavailable, start() is skipped but stop() is still safely invoked on shutdown
    rec.events.clear()
    unavailable_runtime = ApplicationRuntime(
        config_repository=object(),
        telemetry_hub=TelemetryHub(),
        audio_worker=MockWorker("audio"),
        command_dispatcher=MockDispatcher(),
        vision_orchestrator=MockWorker("vision"),
        uvicorn_runner=uvicorn,
        smtc_scrub_worker=MockScrubWorker(available=False),
        shutdown_event=threading.Event(),
    )
    unavailable_runtime.start()
    unavailable_runtime.shutdown()

    assert "smtc_scrub.start" not in rec.events
    assert "smtc_scrub.stop" in rec.events


def test_shutdown_lifecycle_starts_and_stops_voice_orchestrator() -> None:
    rec = _OrderRecorder()
    shutdown_event = threading.Event()

    class MockWorker:
        def __init__(self, prefix: str) -> None:
            self._prefix = prefix

        def start(self) -> int | None:
            rec.record(f"{self._prefix}.start")
            return 8765 if self._prefix == "uvicorn" else None

        def stop(self, *, timeout_s: float = 1.0) -> None:
            rec.record(f"{self._prefix}.stop")

    class MockVoice:
        def start(self) -> None:
            rec.record("voice.start")

        def stop(self) -> None:
            rec.record("voice.stop")

    class MockDispatcher:
        def close(self) -> None:
            rec.record("dispatcher.close")

    uvicorn = MockWorker("uvicorn")
    uvicorn.host = "127.0.0.1"  # type: ignore[attr-defined]
    uvicorn.url = "http://127.0.0.1:8765/"  # type: ignore[attr-defined]

    runtime = ApplicationRuntime(
        config_repository=object(),
        telemetry_hub=TelemetryHub(),
        audio_worker=MockWorker("audio"),
        command_dispatcher=MockDispatcher(),
        vision_orchestrator=MockWorker("vision"),
        uvicorn_runner=uvicorn,
        voice_orchestrator=MockVoice(),
        shutdown_event=shutdown_event,
    )

    runtime.start()
    runtime.shutdown()

    assert rec.events == [
        "audio.start",
        "uvicorn.start",
        "vision.start",
        "voice.start",
        "vision.stop",
        "voice.stop",
        "uvicorn.stop",
        "audio.stop",
        "dispatcher.close",
    ]

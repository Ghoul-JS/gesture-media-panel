"""Tests for --bubble CLI/runtime wiring and PyInstaller frozen worker dispatch."""

from __future__ import annotations

import io
import json
import queue
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from gesture_media_panel import __main__ as pkg_main
from gesture_media_panel.adapters.voice.faster_whisper_stt import FasterWhisperSTT
from gesture_media_panel.adapters.voice.wakeword_listener import OpenWakeWordListener
from gesture_media_panel.application.telemetry_hub import TelemetryHub
from gesture_media_panel.main import (
    ApplicationRuntime,
    _build_bubble_worker_command,
    build_arg_parser,
)


def test_build_arg_parser_supports_bubble_flag() -> None:
    parser = build_arg_parser()
    assert parser.parse_args([]).bubble is False
    assert parser.parse_args(["--bubble"]).bubble is True
    assert parser.parse_args(["--bubble", "--port", "9001"]).port == 9001


def test_build_bubble_worker_command_dev_and_frozen(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    dev_cmd = _build_bubble_worker_command("127.0.0.1", 8765)
    assert dev_cmd == [
        sys.executable,
        "-m",
        "gesture_media_panel.adapters.desktop.numbana_bubble",
        "--host",
        "127.0.0.1",
        "--port",
        "8765",
    ]

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    frozen_cmd = _build_bubble_worker_command("127.0.0.1", 9001)
    assert frozen_cmd == [
        sys.executable,
        "--worker-bubble",
        "--host",
        "127.0.0.1",
        "--port",
        "9001",
    ]


def test_run_blocking_bubble_mode_spawns_subprocess_and_exits_when_bubble_quits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    events: list[str] = []
    captured: dict[str, Any] = {}
    shutdown_event = threading.Event()
    bubble_exit_gate = threading.Event()

    class MockWorker:
        def __init__(self, name: str) -> None:
            self._name = name

        def start(self) -> int | None:
            events.append(f"{self._name}.start")
            return 8765 if self._name == "uvicorn" else None

        def stop(self, *, timeout_s: float = 1.0) -> None:
            _ = timeout_s
            events.append(f"{self._name}.stop")

    class MockDispatcher:
        def close(self) -> None:
            events.append("dispatcher.close")

    class FakeBubbleProc:
        def __init__(self) -> None:
            self._returncode: int | None = None
            self.terminated = False

        def poll(self) -> int | None:
            return self._returncode

        def wait(self, timeout: float | None = None) -> int:
            bubble_exit_gate.wait(timeout=timeout or 2.0)
            self._returncode = 0
            return 0

        def terminate(self) -> None:
            self.terminated = True
            self._returncode = 0
            bubble_exit_gate.set()

        def kill(self) -> None:
            self._returncode = -9
            bubble_exit_gate.set()

    fake_proc = FakeBubbleProc()

    class MockTray:
        def set_panel_url(self, _url: str) -> None:
            return None

        def run_detached(self) -> None:
            events.append("tray.run_detached")

        def run(self) -> None:
            events.append("tray.run")
            # Simulate user clicking "Salir" inside the isolated bubble subprocess
            bubble_exit_gate.set()
            assert shutdown_event.wait(timeout=2.0)

        def stop(self) -> None:
            events.append("tray.stop")

    def fake_popen(cmd: list[str], **kwargs: Any) -> FakeBubbleProc:
        events.append("bubble.popen")
        captured["cmd"] = list(cmd)
        captured["kwargs"] = dict(kwargs)
        return fake_proc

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
        tray_adapter=MockTray(),
        shutdown_event=shutdown_event,
        bubble_popen_fn=fake_popen,
    )

    exit_code = runtime.run_blocking(headless=False, use_bubble=True)

    assert exit_code == 0
    assert captured["cmd"] == [
        sys.executable,
        "-m",
        "gesture_media_panel.adapters.desktop.numbana_bubble",
        "--host",
        "127.0.0.1",
        "--port",
        "8765",
    ]
    if sys.platform == "win32":
        assert captured["kwargs"].get("creationflags") == subprocess.CREATE_NO_WINDOW
    assert "tray.run_detached" not in events
    assert "tray.run" in events
    assert fake_proc.terminated is False
    assert events[:5] == [
        "audio.start",
        "uvicorn.start",
        "vision.start",
        "bubble.popen",
        "tray.run",
    ]
    assert events[5:] == [
        "vision.stop",
        "uvicorn.stop",
        "audio.stop",
        "dispatcher.close",
        "tray.stop",
    ]


def test_run_blocking_bubble_mode_terminates_bubble_subprocess_on_tray_shutdown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    events: list[str] = []
    captured: dict[str, Any] = {}
    shutdown_event = threading.Event()
    wait_unblock = threading.Event()

    class MockWorker:
        def __init__(self, name: str) -> None:
            self._name = name

        def start(self) -> int | None:
            events.append(f"{self._name}.start")
            return 8899 if self._name == "uvicorn" else None

        def stop(self, *, timeout_s: float = 1.0) -> None:
            _ = timeout_s
            events.append(f"{self._name}.stop")

    class FakeBubbleProc:
        def __init__(self) -> None:
            self._returncode: int | None = None

        def poll(self) -> int | None:
            return self._returncode

        def wait(self, timeout: float | None = None) -> int:
            wait_unblock.wait(timeout=timeout or 2.0)
            return 0 if self._returncode is None else self._returncode

        def terminate(self) -> None:
            events.append("bubble.terminate")
            self._returncode = 1
            wait_unblock.set()

        def kill(self) -> None:
            events.append("bubble.kill")
            self._returncode = -9
            wait_unblock.set()

    fake_proc = FakeBubbleProc()

    class MockTray:
        def set_panel_url(self, _url: str) -> None:
            return None

        def run(self) -> None:
            events.append("tray.run")
            # Simulate user clicking "Salir" on the Windows System Tray while bubble is open
            runtime.request_shutdown()
            assert shutdown_event.wait(timeout=2.0)

        def stop(self) -> None:
            events.append("tray.stop")

    def fake_popen(cmd: list[str], **kwargs: Any) -> FakeBubbleProc:
        events.append("bubble.popen")
        captured["cmd"] = list(cmd)
        captured["kwargs"] = dict(kwargs)
        return fake_proc

    uvicorn = MockWorker("uvicorn")
    uvicorn.host = "127.0.0.1"  # type: ignore[attr-defined]
    uvicorn.url = "http://127.0.0.1:8899/"  # type: ignore[attr-defined]

    runtime = ApplicationRuntime(
        config_repository=object(),
        telemetry_hub=TelemetryHub(),
        audio_worker=MockWorker("audio"),
        command_dispatcher=object(),
        vision_orchestrator=MockWorker("vision"),
        uvicorn_runner=uvicorn,
        tray_adapter=MockTray(),
        shutdown_event=shutdown_event,
        bubble_popen_fn=fake_popen,
    )

    exit_code = runtime.run_blocking(headless=False, use_bubble=True)

    assert exit_code == 0
    assert captured["cmd"] == [
        sys.executable,
        "--worker-bubble",
        "--host",
        "127.0.0.1",
        "--port",
        "8899",
    ]
    assert "bubble.terminate" in events
    assert "vision.stop" in events
    assert "uvicorn.stop" in events
    assert "audio.stop" in events
    assert "tray.stop" in events


def test_run_blocking_bubble_mode_shuts_down_even_if_bubble_popen_raises() -> None:
    events: list[str] = []

    class MockWorker:
        def __init__(self, name: str) -> None:
            self._name = name

        def start(self) -> int | None:
            events.append(f"{self._name}.start")
            return 8765 if self._name == "uvicorn" else None

        def stop(self, *, timeout_s: float = 1.0) -> None:
            _ = timeout_s
            events.append(f"{self._name}.stop")

    def exploding_popen(cmd: list[str], **_kwargs: Any) -> Any:
        _ = cmd
        raise RuntimeError("boom")

    uvicorn = MockWorker("uvicorn")
    uvicorn.host = "127.0.0.1"  # type: ignore[attr-defined]
    uvicorn.url = "http://127.0.0.1:8765/"  # type: ignore[attr-defined]

    runtime = ApplicationRuntime(
        config_repository=object(),
        telemetry_hub=TelemetryHub(),
        audio_worker=MockWorker("audio"),
        command_dispatcher=object(),
        vision_orchestrator=MockWorker("vision"),
        uvicorn_runner=uvicorn,
        tray_adapter=None,
        bubble_popen_fn=exploding_popen,
    )

    with pytest.raises(RuntimeError, match="boom"):
        runtime.run_blocking(use_bubble=True)

    assert "vision.stop" in events
    assert "uvicorn.stop" in events
    assert "audio.stop" in events


def test_main_module_dispatches_worker_stt_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    received: list[list[str]] = []

    import gesture_media_panel.adapters.voice.stt_worker as stt_worker

    def fake_stt_main(argv: list[str] | None = None) -> int:
        received.append(list(argv or []))
        return 0

    monkeypatch.setattr(stt_worker, "main", fake_stt_main)
    code = pkg_main._run(["--worker-stt", "--model", "tiny", "--device", "cpu"])
    assert code == 0
    assert received == [["--model", "tiny", "--device", "cpu"]]


def test_main_module_dispatches_worker_wakeword_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    received: list[list[str]] = []

    import gesture_media_panel.adapters.voice.wakeword_worker as wakeword_worker

    def fake_ww_main(argv: list[str] | None = None) -> int:
        received.append(list(argv or []))
        return 0

    monkeypatch.setattr(wakeword_worker, "main", fake_ww_main)
    code = pkg_main._run(["--worker-wakeword", "--wake-word", "hey_jarvis"])
    assert code == 0
    assert received == [["--wake-word", "hey_jarvis"]]


def test_main_module_dispatches_worker_bubble_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    received: list[list[str]] = []

    import gesture_media_panel.adapters.desktop.numbana_bubble as bubble_mod

    def fake_bubble_main(argv: list[str] | None = None) -> int:
        received.append(list(argv or []))
        return 0

    monkeypatch.setattr(bubble_mod, "main", fake_bubble_main)
    code = pkg_main._run(["--worker-bubble", "--host", "127.0.0.1", "--port", "9012"])
    assert code == 0
    assert received == [["--host", "127.0.0.1", "--port", "9012"]]


def test_numbana_bubble_main_parses_host_and_port(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[str] = []

    import gesture_media_panel.adapters.desktop.numbana_bubble as bubble_mod

    def fake_run_bubble_ui(*, base_url: str) -> int:
        captured.append(base_url)
        return 0

    monkeypatch.setattr(bubble_mod, "run_bubble_ui", fake_run_bubble_ui)
    code = bubble_mod.main(["--host", "127.0.0.1", "--port", "9123"])
    assert code == 0
    assert captured == ["http://127.0.0.1:9123"]


def test_main_bubble_prepends_bubble_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    received: list[list[str]] = []

    import gesture_media_panel.main as app_main

    def fake_main(argv: list[str] | None = None) -> int:
        received.append(list(argv or []))
        return 0

    monkeypatch.setattr(app_main, "main", fake_main)
    code = pkg_main.main_bubble(["--port", "8899"])
    assert code == 0
    assert received == [["--bubble", "--port", "8899"]]


def test_frozen_stt_and_wakeword_subprocess_commands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_cmds: list[list[str]] = []

    class FakeStdout:
        def __init__(self, first_line: str) -> None:
            self._q: queue.Queue[str] = queue.Queue()
            self._q.put(first_line)

        def readline(self) -> str:
            return self._q.get()

        def close(self) -> None:
            self._q.put("")

    class FakeProc:
        def __init__(self, ready_payload: dict[str, Any]) -> None:
            self.pid = 4242
            self.stdin = io.StringIO()
            self.stdout = FakeStdout(json.dumps(ready_payload) + "\n")
            self.stderr = io.StringIO("")
            self._alive = True

        def poll(self) -> int | None:
            return None if self._alive else 0

        def wait(self, timeout: float | None = None) -> int:
            _ = timeout
            self._alive = False
            self.stdout.close()
            return 0

        def terminate(self) -> None:
            self._alive = False
            self.stdout.close()

        def kill(self) -> None:
            self._alive = False
            self.stdout.close()

    def fake_stt_popen(cmd: list[str], **_kwargs: Any) -> FakeProc:
        captured_cmds.append(list(cmd))
        return FakeProc({"type": "ready", "model": "tiny"})

    def fake_ww_popen(cmd: list[str], **_kwargs: Any) -> FakeProc:
        captured_cmds.append(list(cmd))
        return FakeProc({"type": "ready", "wake_word": "hey_jarvis"})

    monkeypatch.setattr(sys, "frozen", True, raising=False)

    stt = FasterWhisperSTT(
        model_size="tiny",
        model_dir=tmp_path / "whisper",
        popen_factory=fake_stt_popen,
        startup_timeout_s=2.0,
    )
    stt.load("tiny")
    stt.unload()

    ww_dir = tmp_path / "wakeword"
    ww_dir.mkdir(parents=True, exist_ok=True)
    (ww_dir / "hey_jarvis_v0.1.onnx").write_bytes(b"fake-onnx")
    listener = OpenWakeWordListener(
        wake_word="hey_jarvis",
        model_dir=ww_dir,
        popen_factory=fake_ww_popen,
        startup_timeout_s=2.0,
    )
    started = listener.start(lambda _name, _score: None)
    listener.stop()

    assert started is True
    assert len(captured_cmds) == 2
    assert captured_cmds[0][:2] == [sys.executable, "--worker-stt"]
    assert "-m" not in captured_cmds[0]
    assert captured_cmds[1][:2] == [sys.executable, "--worker-wakeword"]
    assert "-m" not in captured_cmds[1]


def test_ensure_stdio_streams_redirects_none_streams_to_numbana_log(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    local_app_data = tmp_path / "LocalAppData"
    monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)

    opened_path = pkg_main._ensure_stdio_streams()
    try:
        expected = local_app_data / "Numbana" / "numbana.log"
        assert opened_path == expected
        assert sys.stdout is not None
        assert sys.stderr is not None
        print("windowless stdout probe")
        print("windowless stderr probe", file=sys.stderr)
        assert expected.is_file()
        content = expected.read_text(encoding="utf-8")
        assert "windowless stdout probe" in content
        assert "windowless stderr probe" in content
    finally:
        stream = sys.stdout
        if stream is not None and not stream.closed:
            stream.close()


def test_ensure_stdio_streams_falls_back_to_home_dot_numbana_when_localappdata_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = tmp_path / "FakeHome"
    fake_home.mkdir()
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: fake_home))
    monkeypatch.setattr(sys, "stderr", None)

    opened_path = pkg_main._ensure_stdio_streams()
    try:
        expected = fake_home / ".numbana" / "numbana.log"
        assert opened_path == expected
        assert sys.stderr is not None
        print("fallback probe", file=sys.stderr)
        assert "fallback probe" in expected.read_text(encoding="utf-8")
    finally:
        stream = sys.stderr
        if stream is not None and not stream.closed:
            stream.close()


def test_build_arg_parser_supports_self_check_profiles() -> None:
    parser = build_arg_parser()
    assert parser.parse_args([]).self_check is None
    assert parser.parse_args(["--self-check"]).self_check == "core"
    for profile in ("core", "bubble", "stt", "wakeword"):
        assert parser.parse_args([f"--self-check={profile}"]).self_check == profile
        assert parser.parse_args(["--self-check", profile]).self_check == profile


def test_frozen_entrypoint_dispatches_self_check_without_prepending_bubble(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import gesture_media_panel.main as app_main

    captured_profiles: list[str] = []

    def _forbidden_build(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("build_application_runtime must not be called during --self-check")

    def _fake_self_check(profile: str = "core") -> int:
        captured_profiles.append(profile)
        return 0

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(app_main, "build_application_runtime", _forbidden_build)
    monkeypatch.setattr(app_main, "run_self_check", _fake_self_check)

    assert pkg_main._run(["--self-check"]) == 0
    assert pkg_main._run(["--self-check=core"]) == 0
    assert pkg_main._run(["--self-check=bubble"]) == 0
    assert pkg_main._run(["--self-check=stt"]) == 0
    assert pkg_main._run(["--self-check=wakeword"]) == 0
    assert pkg_main._run(["--self-check", "stt"]) == 0
    assert captured_profiles == ["core", "core", "bubble", "stt", "wakeword", "stt"]


def test_run_self_check_profiles_are_isolated_and_validate_imports_and_assets(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import types

    import gesture_media_panel.main as app_main

    # Native DLL isolation invariant: core never imports PySide6 / ctranslate2 / onnxruntime
    core_mods = set(app_main.SELF_CHECK_PROFILES["core"])
    assert {"PySide6", "ctranslate2", "faster_whisper", "onnxruntime", "openwakeword"}.isdisjoint(
        core_mods
    )
    assert "mediapipe" not in set(app_main.SELF_CHECK_PROFILES["bubble"])
    assert "mediapipe" not in set(app_main.SELF_CHECK_PROFILES["stt"])
    assert "mediapipe" not in set(app_main.SELF_CHECK_PROFILES["wakeword"])

    static_dir = tmp_path / "static"
    static_dir.mkdir()
    for asset in app_main.SELF_CHECK_REQUIRED_STATIC_ASSETS:
        (static_dir / asset).write_text("ok", encoding="utf-8")

    imported: list[str] = []

    def _fake_import(name: str) -> Any:
        imported.append(name)
        mod = types.ModuleType(name)
        if name == "gesture_media_panel.adapters.vision.mediapipe_tracker":
            mod.MediaPipeHandTracker = object  # type: ignore[attr-defined]
        return mod

    for profile in ("core", "bubble", "stt", "wakeword"):
        imported.clear()
        code = app_main.run_self_check(profile, import_fn=_fake_import, static_dir=static_dir)
        assert code == 0
        assert imported == list(app_main.SELF_CHECK_PROFILES[profile])
        out = capsys.readouterr().out
        assert f"self-check[{profile}] OK" in out


def test_run_self_check_returns_nonzero_on_missing_module_or_static_asset(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import types

    import gesture_media_panel.main as app_main

    def _failing_import(name: str) -> Any:
        if name == "mediapipe":
            raise ModuleNotFoundError("No module named 'unittest'", name="unittest")
        return types.ModuleType(name)

    rc = app_main.run_self_check("core", import_fn=_failing_import, static_dir=tmp_path)
    assert rc == 1
    err = capsys.readouterr().err
    assert "No module named 'unittest'" in err
    assert "mediapipe" in err

    # Missing static asset fails core self-check
    empty_static = tmp_path / "empty_static"
    empty_static.mkdir()

    def _ok_import(name: str) -> Any:
        mod = types.ModuleType(name)
        if name == "gesture_media_panel.adapters.vision.mediapipe_tracker":
            mod.MediaPipeHandTracker = object  # type: ignore[attr-defined]
        return mod

    rc_missing = app_main.run_self_check("core", import_fn=_ok_import, static_dir=empty_static)
    assert rc_missing == 1
    err_missing = capsys.readouterr().err
    assert "missing static asset" in err_missing

    # Unknown profile fails cleanly
    rc_unknown = app_main.run_self_check("invalid-profile", import_fn=_ok_import)
    assert rc_unknown == 1
    assert "unknown profile" in capsys.readouterr().err

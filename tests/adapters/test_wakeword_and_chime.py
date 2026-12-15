"""Unit tests for OpenWakeWordListener, NullWakeWordListener, and non-blocking chimes."""

from __future__ import annotations

import importlib.util
import json
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from gesture_media_panel.adapters.voice import chime
from gesture_media_panel.adapters.voice.chime import (
    CONFIRM_TONES,
    ERROR_TONES,
    LISTEN_TONES,
    SUCCESS_TONES,
    TIMER_TONES,
    ChimePlayer,
    play_confirm_chime,
    play_error_chime,
    play_listen_chime,
    play_success_chime,
    play_timer_chime,
    set_chimes_enabled,
)
from gesture_media_panel.adapters.voice.wakeword_listener import (
    WAKEWORD_FRAME_SAMPLES_16K,
    NullWakeWordListener,
    OpenWakeWordListener,
    _default_model_factory,
    _is_openwakeword_importable,
    create_wakeword_listener,
)
from gesture_media_panel.ports.os_control import WakeWordListenerPort

# ---------------------------------------------------------------------------
# Test doubles for sounddevice & OpenWakeWord
# ---------------------------------------------------------------------------


class FakeRawInputStream:
    """Thread-safe fake sounddevice.RawInputStream tracking open/close lifecycle."""

    def __init__(
        self,
        frame_queue: queue.Queue[bytes],
        *,
        on_open: Any,
        on_close: Any,
    ) -> None:
        self._frame_queue = frame_queue
        self._on_open = on_open
        self._on_close = on_close
        self.closed = False

    def __enter__(self) -> FakeRawInputStream:
        self._on_open(self)
        return self

    def __exit__(self, *_exc: object) -> None:
        self.closed = True
        self._on_close(self)

    def read(self, _frames: int) -> tuple[bytes, bool]:
        if self.closed:
            return (b"", False)
        try:
            data = self._frame_queue.get(timeout=0.03)
            return (data, False)
        except queue.Empty:
            return (b"", False)

    def abort(self) -> None:
        self.closed = True


class FakeSoundDevice:
    """Controllable sounddevice module double."""

    def __init__(self, *, samplerate: int = 16_000, has_input: bool = True) -> None:
        self.samplerate = samplerate
        self.has_input = has_input
        self.frame_queue: queue.Queue[bytes] = queue.Queue()
        self.open_count = 0
        self.close_count = 0
        self.currently_open = 0
        self.opened_event = threading.Event()
        self.closed_event = threading.Event()

    def query_devices(self, device: Any = None, kind: str | None = None) -> Any:
        _ = (device, kind)
        if not self.has_input:
            return []
        dev = {
            "name": "Fake Mic",
            "max_input_channels": 1,
            "default_samplerate": float(self.samplerate),
        }
        return dev

    def RawInputStream(self, **_kwargs: Any) -> FakeRawInputStream:  # noqa: N802
        def _on_open(_stream: FakeRawInputStream) -> None:
            self.open_count += 1
            self.currently_open += 1
            self.opened_event.set()
            self.closed_event.clear()

        def _on_close(_stream: FakeRawInputStream) -> None:
            self.close_count += 1
            self.currently_open = max(0, self.currently_open - 1)
            if self.currently_open == 0:
                self.closed_event.set()

        return FakeRawInputStream(self.frame_queue, on_open=_on_open, on_close=_on_close)


class FakeWakeWordModel:
    """Fake openwakeword Model returning scripted scores per frame."""

    def __init__(self, scores: list[float], *, model_key: str = "hey_jarvis_v0.1") -> None:
        self._scores = list(scores)
        self._model_key = model_key
        self._idx = 0
        self.received_shapes: list[int] = []
        self.reset_calls = 0
        self.predicted_event = threading.Event()

    def predict(self, samples: np.ndarray) -> dict[str, float]:
        self.received_shapes.append(int(samples.size))
        if self._idx < len(self._scores):
            score = self._scores[self._idx]
            self._idx += 1
        else:
            score = 0.0
        self.predicted_event.set()
        return {self._model_key: score}

    def reset(self) -> None:
        self.reset_calls += 1


def _pcm16_frame(samples: int = WAKEWORD_FRAME_SAMPLES_16K) -> bytes:
    return np.full(samples, 500, dtype="<i2").tobytes()


# ---------------------------------------------------------------------------
# Protocol conformance & NullWakeWordListener
# ---------------------------------------------------------------------------


def test_wakeword_listeners_conform_to_protocol() -> None:
    null_listener = NullWakeWordListener()
    oww_listener = OpenWakeWordListener(sd_loader=lambda: None)

    assert isinstance(null_listener, WakeWordListenerPort)
    assert isinstance(oww_listener, WakeWordListenerPort)

    assert null_listener.is_available is False
    assert null_listener.is_running is False
    assert null_listener.start(lambda _w, _s: None) is False
    null_listener.pause()
    null_listener.resume()
    null_listener.stop()


# ---------------------------------------------------------------------------
# OpenWakeWordListener tests
# ---------------------------------------------------------------------------


def test_openwakeword_threshold_trigger_and_cooldown_debounce(tmp_path: Path) -> None:
    (tmp_path / "hey_jarvis_v0.1.onnx").write_bytes(b"fake-onnx")
    fake_sd = FakeSoundDevice(samplerate=16_000)
    # Script: below threshold (0.2), trigger (0.85), within cooldown (0.95), after cooldown (0.75)
    fake_model = FakeWakeWordModel([0.2, 0.85, 0.95, 0.75])

    now = [100.0]
    detections: list[tuple[str, float]] = []
    first_hit = threading.Event()
    second_hit = threading.Event()

    def on_detected(name: str, score: float) -> None:
        detections.append((name, score))
        if len(detections) == 1:
            first_hit.set()
        elif len(detections) == 2:
            second_hit.set()

    listener = OpenWakeWordListener(
        wake_word="hey_jarvis",
        threshold=0.5,
        cooldown_s=2.5,
        model_dir=tmp_path,
        sd_loader=lambda: fake_sd,
        model_factory=lambda _onnx, _dir: fake_model,
        clock=lambda: now[0],
    )

    assert listener.is_available is True
    assert listener.start(on_detected) is True
    assert listener.is_running is True

    try:
        # Frame 1: below threshold (0.2)
        fake_model.predicted_event.clear()
        fake_sd.frame_queue.put(_pcm16_frame())
        assert fake_model.predicted_event.wait(timeout=1.0)
        assert detections == []

        # Frame 2: above threshold (0.85) -> triggers
        fake_sd.frame_queue.put(_pcm16_frame())
        assert first_hit.wait(timeout=1.0)
        assert len(detections) == 1
        assert detections[0][0] == "hey_jarvis_v0.1"
        assert detections[0][1] == pytest.approx(0.85)
        assert fake_model.reset_calls >= 1

        # Frame 3: high score (0.95) only 1.0s later -> suppressed by 2.5s cooldown
        now[0] = 101.0
        fake_model.predicted_event.clear()
        fake_sd.frame_queue.put(_pcm16_frame())
        assert fake_model.predicted_event.wait(timeout=1.0)
        assert len(detections) == 1

        # Frame 4: high score (0.75) after 3.0s -> triggers again
        now[0] = 103.0
        fake_sd.frame_queue.put(_pcm16_frame())
        assert second_hit.wait(timeout=1.0)
        assert len(detections) == 2
        assert detections[1][1] == pytest.approx(0.75)
    finally:
        listener.stop()

    assert listener.is_running is False
    assert fake_sd.currently_open == 0


def test_openwakeword_pause_closes_stream_and_resume_reopens_with_cooldown(tmp_path: Path) -> None:
    (tmp_path / "hey_jarvis_v0.1.onnx").write_bytes(b"fake-onnx")
    fake_sd = FakeSoundDevice(samplerate=16_000)
    fake_model = FakeWakeWordModel([0.95, 0.95])

    now = [200.0]
    detections: list[tuple[str, float]] = []
    hit_event = threading.Event()

    def on_detected(name: str, score: float) -> None:
        detections.append((name, score))
        hit_event.set()

    listener = OpenWakeWordListener(
        wake_word="hey_jarvis",
        threshold=0.5,
        cooldown_s=2.5,
        model_dir=tmp_path,
        sd_loader=lambda: fake_sd,
        model_factory=lambda _onnx, _dir: fake_model,
        clock=lambda: now[0],
    )

    assert listener.start(on_detected) is True
    assert fake_sd.opened_event.wait(timeout=1.0)
    assert fake_sd.currently_open == 1

    try:
        # Pause must close the RawInputStream cleanly for mic handoff
        listener.pause()
        assert listener.is_paused is True
        assert fake_sd.closed_event.wait(timeout=1.0)
        assert fake_sd.currently_open == 0
        assert fake_sd.close_count >= 1

        # Resume resets model buffer, starts 2.5s cooldown, and reopens stream
        resets_before = fake_model.reset_calls
        fake_sd.opened_event.clear()
        listener.resume()
        assert listener.is_paused is False
        assert fake_model.reset_calls == resets_before + 1
        assert fake_sd.opened_event.wait(timeout=1.0)
        assert fake_sd.open_count >= 2

        # Immediate high score right after resume (0.5s later) is debounced
        now[0] = 200.5
        fake_model.predicted_event.clear()
        fake_sd.frame_queue.put(_pcm16_frame())
        assert fake_model.predicted_event.wait(timeout=1.0)
        assert detections == []

        # After 2.5s cooldown expires, detection fires normally
        now[0] = 203.0
        fake_sd.frame_queue.put(_pcm16_frame())
        assert hit_event.wait(timeout=1.0)
        assert len(detections) == 1
    finally:
        listener.stop()


def test_openwakeword_resamples_48khz_to_16khz_and_reconfigures(tmp_path: Path) -> None:
    (tmp_path / "hey_jarvis_v0.1.onnx").write_bytes(b"fake-onnx")
    (tmp_path / "alexa_v0.1.onnx").write_bytes(b"fake-onnx")
    fake_sd = FakeSoundDevice(samplerate=48_000)
    loaded_models: list[Path] = []
    fake_model = FakeWakeWordModel([0.1])

    def factory(onnx_path: Path, _model_dir: Path) -> FakeWakeWordModel:
        loaded_models.append(onnx_path)
        return fake_model

    listener = OpenWakeWordListener(
        wake_word="hey_jarvis",
        threshold=0.5,
        model_dir=tmp_path,
        sd_loader=lambda: fake_sd,
        model_factory=factory,
    )

    assert listener.start(lambda _w, _s: None) is True
    try:
        # 80 ms @ 48 kHz = 3840 samples -> resampled to 1280 samples @ 16 kHz
        fake_model.predicted_event.clear()
        fake_sd.frame_queue.put(_pcm16_frame(samples=3840))
        assert fake_model.predicted_event.wait(timeout=1.0)
        assert fake_model.received_shapes[0] == WAKEWORD_FRAME_SAMPLES_16K

        # Live threshold update does not restart model
        listener.reconfigure(threshold=0.75)
        assert listener.threshold == pytest.approx(0.75)
        assert len(loaded_models) == 1

        # Changing wake_word restarts and loads the new ONNX path
        listener.reconfigure(wake_word="alexa")
        assert listener.wake_word == "alexa"
        assert len(loaded_models) == 2
        assert loaded_models[-1].name == "alexa_v0.1.onnx"
    finally:
        listener.stop()


def test_default_model_factory_passes_melspec_and_embedding_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    onnx_path = tmp_path / "hey_jarvis_v0.1.onnx"
    melspec_path = tmp_path / "melspectrogram.onnx"
    embedding_path = tmp_path / "embedding_model.onnx"
    onnx_path.write_bytes(b"ww")
    melspec_path.write_bytes(b"mel")
    embedding_path.write_bytes(b"emb")

    captured_kwargs: dict[str, Any] = {}

    class StubModel:
        def __init__(self, **kwargs: Any) -> None:
            captured_kwargs.update(kwargs)

    fake_oww_model_mod = SimpleNamespace(Model=StubModel)
    fake_oww_pkg = SimpleNamespace(model=fake_oww_model_mod)
    monkeypatch.setitem(sys.modules, "openwakeword", fake_oww_pkg)
    monkeypatch.setitem(sys.modules, "openwakeword.model", fake_oww_model_mod)

    instance = _default_model_factory(onnx_path, tmp_path)
    assert isinstance(instance, StubModel)
    assert captured_kwargs == {
        "wakeword_models": [str(onnx_path)],
        "inference_framework": "onnx",
        "melspec_model_path": str(melspec_path),
        "embedding_model_path": str(embedding_path),
    }


def test_create_wakeword_listener_falls_back_to_null_when_missing_model_or_mic(
    tmp_path: Path,
) -> None:
    # Missing model file -> NullWakeWordListener
    fallback_missing_model = create_wakeword_listener(
        wake_word="hey_jarvis",
        model_dir=tmp_path,
        sd_loader=lambda: FakeSoundDevice(),
        model_factory=lambda _onnx, _dir: FakeWakeWordModel([]),
    )
    assert isinstance(fallback_missing_model, NullWakeWordListener)

    # Missing sounddevice -> NullWakeWordListener
    (tmp_path / "hey_jarvis_v0.1.onnx").write_bytes(b"fake")
    fallback_no_mic = create_wakeword_listener(
        wake_word="hey_jarvis",
        model_dir=tmp_path,
        sd_loader=lambda: None,
        model_factory=lambda _onnx, _dir: FakeWakeWordModel([]),
    )
    assert isinstance(fallback_no_mic, NullWakeWordListener)


def test_is_openwakeword_importable_uses_find_spec_without_importing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queried: list[str] = []
    present: set[str] = {"openwakeword", "onnxruntime"}

    def fake_find_spec(name: str) -> Any:
        queried.append(name)
        return object() if name in present else None

    monkeypatch.setattr(importlib.util, "find_spec", fake_find_spec)
    monkeypatch.delitem(sys.modules, "openwakeword", raising=False)
    monkeypatch.delitem(sys.modules, "onnxruntime", raising=False)

    assert _is_openwakeword_importable() is True
    assert queried == ["openwakeword", "onnxruntime"]
    assert "openwakeword" not in sys.modules
    assert "onnxruntime" not in sys.modules

    # Missing onnxruntime -> False
    queried.clear()
    present = {"openwakeword"}
    assert _is_openwakeword_importable() is False
    assert queried == ["openwakeword", "onnxruntime"]

    # Missing openwakeword -> short-circuits False
    queried.clear()
    present = {"onnxruntime"}
    assert _is_openwakeword_importable() is False
    assert queried == ["openwakeword"]


def test_openwakeword_subprocess_mode_ready_detected_pause_resume_and_stop(
    tmp_path: Path,
) -> None:
    (tmp_path / "hey_jarvis_v0.1.onnx").write_bytes(b"fake-onnx")
    spawned: list[dict[str, Any]] = []

    class FakePipeWriter:
        def __init__(self, on_line: Any) -> None:
            self._on_line = on_line
            self._closed = False
            self.written: list[str] = []

        def write(self, data: str) -> int:
            if self._closed:
                raise ValueError("I/O operation on closed file.")
            self.written.append(data)
            self._on_line(data)
            return len(data)

        def flush(self) -> None:
            return None

        def close(self) -> None:
            self._closed = True

    class FakePipeReader:
        def __init__(self, lines_queue: queue.Queue[str]) -> None:
            self._queue = lines_queue
            self._closed = False

        def readline(self) -> str:
            if self._closed:
                return ""
            return self._queue.get()

        def close(self) -> None:
            self._closed = True
            self._queue.put("")

    class FakeWakeWordWorkerProc:
        def __init__(self, cmd: list[str]) -> None:
            self.cmd = cmd
            self.pid = 51000
            self._returncode: int | None = None
            self._out_q: queue.Queue[str] = queue.Queue()
            self._err_q: queue.Queue[str] = queue.Queue()
            self.stdout = FakePipeReader(self._out_q)
            self.stderr = FakePipeReader(self._err_q)
            self.stdin = FakePipeWriter(self._handle_stdin_line)
            self.commands: list[dict[str, Any]] = []
            self._out_q.put(json.dumps({"type": "ready", "wake_word": "hey_jarvis"}) + "\n")

        def emit(self, payload: dict[str, Any]) -> None:
            self._out_q.put(json.dumps(payload) + "\n")

        def _handle_stdin_line(self, raw: str) -> None:
            msg = json.loads(raw)
            self.commands.append(msg)
            if msg["type"] == "pause":
                self._out_q.put(json.dumps({"type": "paused"}) + "\n")
            elif msg["type"] == "shutdown":
                self._returncode = 0
                self._out_q.put("")
                self._err_q.put("")

        def poll(self) -> int | None:
            return self._returncode

        def wait(self, timeout: float | None = None) -> int:
            _ = timeout
            if self._returncode is None:
                self._returncode = 0
            return self._returncode

        def terminate(self) -> None:
            self._returncode = -15
            self._out_q.put("")
            self._err_q.put("")

        def kill(self) -> None:
            self._returncode = -9
            self._out_q.put("")
            self._err_q.put("")

    def fake_popen(cmd: list[str], **kwargs: Any) -> FakeWakeWordWorkerProc:
        proc = FakeWakeWordWorkerProc(cmd)
        spawned.append({"cmd": cmd, "kwargs": kwargs, "proc": proc})
        return proc

    detections: list[tuple[str, float]] = []
    hit = threading.Event()

    def on_detected(model_name: str, score: float) -> None:
        detections.append((model_name, score))
        hit.set()

    listener = OpenWakeWordListener(
        wake_word="hey_jarvis",
        threshold=0.55,
        cooldown_s=2.0,
        device=3,
        model_dir=tmp_path,
        popen_factory=fake_popen,
        startup_timeout_s=5.0,
    )

    assert listener.is_available is True
    assert listener.start(on_detected) is True
    assert listener.is_running is True
    assert len(spawned) == 1

    cmd = spawned[0]["cmd"]
    kwargs = spawned[0]["kwargs"]
    proc = spawned[0]["proc"]
    assert cmd[:3] == [
        sys.executable,
        "-m",
        "gesture_media_panel.adapters.voice.wakeword_worker",
    ]
    assert "--wake-word" in cmd
    assert cmd[cmd.index("--wake-word") + 1] == "hey_jarvis"
    assert "--model-dir" in cmd
    assert cmd[cmd.index("--model-dir") + 1] == str(tmp_path)
    assert "--threshold" in cmd
    assert cmd[cmd.index("--threshold") + 1] == "0.55"
    assert "--cooldown" in cmd
    assert cmd[cmd.index("--cooldown") + 1] == "2.0"
    assert "--device" in cmd
    assert cmd[cmd.index("--device") + 1] == "3"
    assert kwargs["stdin"] is subprocess.PIPE
    assert kwargs["stdout"] is subprocess.PIPE
    assert kwargs["stderr"] is subprocess.PIPE
    assert kwargs["text"] is True
    assert kwargs["bufsize"] == 1
    if sys.platform == "win32":
        assert kwargs.get("creationflags") == getattr(subprocess, "CREATE_NO_WINDOW", 0)

    try:
        proc.emit({"type": "detected", "model": "hey_jarvis_v0.1", "score": 0.92})
        assert hit.wait(timeout=1.0)
        assert detections == [("hey_jarvis_v0.1", pytest.approx(0.92))]

        listener.pause()
        assert listener.is_paused is True
        listener.resume()
        assert listener.is_paused is False
        listener.reconfigure(threshold=0.72)
    finally:
        listener.stop()

    assert listener.is_running is False
    assert [c["type"] for c in proc.commands] == ["pause", "resume", "threshold", "shutdown"]
    assert proc.commands[2]["threshold"] == pytest.approx(0.72)


def test_openwakeword_real_subprocess_smoke(tmp_path: Path) -> None:
    """Smoke-test real subprocess IPC using wakeword_worker.run_worker_loop."""
    (tmp_path / "hey_jarvis_v0.1.onnx").write_bytes(b"fake-onnx")
    inline_worker = "\n".join(
        [
            "import sys, time, numpy as np",
            "from gesture_media_panel.adapters.voice import wakeword_worker",
            "proto_out = sys.stdout",
            "sys.stdout = sys.stderr",
            "print('stray stdout noise must go to stderr')",
            "class FakeStream:",
            "    def __init__(self):",
            "        self.closed = False",
            "        self._emitted = False",
            "    def __enter__(self):",
            "        return self",
            "    def __exit__(self, *a):",
            "        self.closed = True",
            "    def read(self, n):",
            "        if self.closed:",
            "            return (b'', False)",
            "        if not self._emitted:",
            "            self._emitted = True",
            "            return (np.full(n, 400, dtype='<i2').tobytes(), False)",
            "        time.sleep(0.02)",
            "        return (b'', False)",
            "    def abort(self):",
            "        self.closed = True",
            "class FakeSD:",
            "    def query_devices(self, device=None, kind=None):",
            "        return {'name': 'Fake', 'max_input_channels': 1,",
            "                'default_samplerate': 16000.0}",
            "    def RawInputStream(self, **kw):",
            "        return FakeStream()",
            "class FakeModel:",
            "    def __init__(self):",
            "        self.calls = 0",
            "    def predict(self, samples):",
            "        self.calls += 1",
            "        return {'hey_jarvis_v0.1': 0.88 if self.calls == 1 else 0.0}",
            "    def reset(self):",
            "        return None",
            "raise SystemExit(wakeword_worker.run_worker_loop(",
            "    FakeModel(), FakeSD(), stdin=sys.stdin, stdout=proto_out,",
            "    wake_word='hey_jarvis', threshold=0.5, cooldown_s=2.0))",
        ]
    )
    real_procs: list[subprocess.Popen[str]] = []

    def real_smoke_popen(_cmd: list[str], **kwargs: Any) -> subprocess.Popen[str]:
        proc = subprocess.Popen([sys.executable, "-c", inline_worker], **kwargs)
        real_procs.append(proc)
        return proc

    detections: list[tuple[str, float]] = []
    hit = threading.Event()

    def on_detected(model_name: str, score: float) -> None:
        detections.append((model_name, score))
        hit.set()

    listener = OpenWakeWordListener(
        wake_word="hey_jarvis",
        threshold=0.5,
        cooldown_s=2.0,
        model_dir=tmp_path,
        popen_factory=real_smoke_popen,
        startup_timeout_s=10.0,
    )
    try:
        assert listener.start(on_detected) is True
        assert listener.is_running is True
        assert hit.wait(timeout=5.0)
        assert len(detections) == 1
        assert detections[0][0] == "hey_jarvis_v0.1"
        assert detections[0][1] == pytest.approx(0.88)

        listener.pause()
        assert listener.is_paused is True
        listener.resume()
        assert listener.is_paused is False
    finally:
        listener.stop()

    assert listener.is_running is False
    assert len(real_procs) == 1
    assert real_procs[0].poll() == 0


# ---------------------------------------------------------------------------
# chime.py tests
# ---------------------------------------------------------------------------


def test_chimes_are_non_blocking_and_play_expected_tones() -> None:
    set_chimes_enabled(True)
    gate = threading.Event()
    started = threading.Event()
    recorded: list[tuple[int, int]] = []

    def blocking_beep(freq: int, dur: int) -> None:
        recorded.append((freq, dur))
        started.set()
        gate.wait(timeout=1.0)

    t0 = time.monotonic()
    thread = play_listen_chime(beep_fn=blocking_beep, sleep_fn=lambda _s: None)
    elapsed = time.monotonic() - t0

    assert thread is not None
    assert thread.daemon is True
    # Returned immediately without waiting for blocking_beep
    assert elapsed < 0.25
    assert started.wait(timeout=1.0)
    gate.set()
    thread.join(timeout=1.0)

    assert recorded == [(f, d) for f, d, _ in LISTEN_TONES]


@pytest.mark.parametrize(
    ("fn", "expected_tones"),
    [
        (play_listen_chime, LISTEN_TONES),
        (play_success_chime, SUCCESS_TONES),
        (play_confirm_chime, CONFIRM_TONES),
        (play_error_chime, ERROR_TONES),
        (play_timer_chime, TIMER_TONES),
    ],
)
def test_all_chime_cues_play_expected_sequences(fn: Any, expected_tones: Any) -> None:
    set_chimes_enabled(True)
    played: list[tuple[int, int]] = []
    thread = fn(
        beep_fn=lambda freq, dur: played.append((freq, dur)),
        sleep_fn=lambda _s: None,
    )
    assert thread is not None
    thread.join(timeout=1.0)
    assert played == [(f, d) for f, d, _ in expected_tones]


def test_chime_enabled_toggle_and_error_safety(monkeypatch: pytest.MonkeyPatch) -> None:
    played: list[tuple[int, int]] = []

    # Per-call enabled=False skips playback
    assert play_success_chime(enabled=False, beep_fn=lambda f, d: played.append((f, d))) is None
    assert played == []

    # ChimePlayer toggle
    player = ChimePlayer(
        enabled=False,
        beep_fn=lambda f, d: played.append((f, d)),
        sleep_fn=lambda _s: None,
    )
    assert player.play_timer_chime() is None
    assert played == []

    player.enabled = True
    thread = player.play_error_chime()
    assert thread is not None
    thread.join(timeout=1.0)
    assert played == [(330, 90)]

    # Global toggle
    set_chimes_enabled(False)
    try:
        assert play_listen_chime(beep_fn=lambda f, d: played.append((f, d))) is None
    finally:
        set_chimes_enabled(True)

    # Audio device failure is swallowed safely on daemon thread
    def exploding_beep(_freq: int, _dur: int) -> None:
        raise RuntimeError("No audio output device")

    err_thread = play_confirm_chime(beep_fn=exploding_beep, sleep_fn=lambda _s: None)
    assert err_thread is not None
    err_thread.join(timeout=1.0)

    # Non-Windows platform without injected beep_fn is a safe no-op
    monkeypatch.setattr(chime.sys, "platform", "linux")
    assert play_success_chime() is None

"""Unit tests for Phase 1 voice adapters (mic capture, faster-whisper STT, Win32 hotkey)."""

from __future__ import annotations

import base64
import io
import json
import math
import queue
import subprocess
import sys
import threading
import urllib.error
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from gesture_media_panel.adapters.voice import stt_worker
from gesture_media_panel.adapters.voice.faster_whisper_stt import (
    DEFAULT_WHISPER_INITIAL_PROMPT,
    DEFAULT_WORKER_STARTUP_TIMEOUT_S,
    FasterWhisperSTT,
    NullSpeechToText,
    create_speech_to_text,
    pcm16_to_float32,
    resolve_whisper_model_dir,
)
from gesture_media_panel.adapters.voice.groq_stt import (
    GROQ_TRANSCRIPTIONS_URL,
    GROQ_USER_AGENT,
    GroqSTTError,
    GroqWhisperSTT,
    HybridSpeechToText,
)
from gesture_media_panel.adapters.voice.mic_capture import (
    NullAudioCapture,
    SoundDeviceAudioCapture,
    compute_pcm16_rms,
    create_audio_capture,
    extract_utterance_from_frames,
    list_input_devices,
    normalize_pcm16_gain,
    resample_pcm16_mono,
)
from gesture_media_panel.adapters.windows.win_hotkey import (
    MOD_ALT,
    MOD_CONTROL,
    MOD_NOREPEAT,
    MOD_SHIFT,
    WM_HOTKEY,
    NullHotkeyListener,
    Win32HotkeyListener,
    parse_hotkey_spec,
)
from gesture_media_panel.ports.voice import (
    AudioCapturePort,
    HotkeyListenerPort,
    SpeechToTextPort,
    TranscriptionResult,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_pcm16_frame(amplitude: int, *, samples: int = 480) -> bytes:
    """Create a constant-amplitude PCM16 little-endian frame (default 30 ms @ 16 kHz)."""
    return np.full(samples, amplitude, dtype="<i2").tobytes()


# ---------------------------------------------------------------------------
# Protocol conformance
# ---------------------------------------------------------------------------


def test_voice_adapters_satisfy_port_protocols() -> None:
    assert isinstance(NullAudioCapture(), AudioCapturePort)
    assert isinstance(SoundDeviceAudioCapture(sd_loader=lambda: None), AudioCapturePort)
    assert isinstance(NullSpeechToText(), SpeechToTextPort)
    assert isinstance(FasterWhisperSTT(), SpeechToTextPort)
    assert isinstance(GroqWhisperSTT(), SpeechToTextPort)
    assert isinstance(HybridSpeechToText(NullSpeechToText(), GroqWhisperSTT()), SpeechToTextPort)
    assert isinstance(NullHotkeyListener(), HotkeyListenerPort)
    assert isinstance(Win32HotkeyListener(), HotkeyListenerPort)


# ---------------------------------------------------------------------------
# mic_capture.py tests
# ---------------------------------------------------------------------------


def test_extract_utterance_speech_and_trailing_silence_stops_early() -> None:
    silent = _make_pcm16_frame(0)
    speech = _make_pcm16_frame(2000)
    consumed = 0

    def frame_gen():
        nonlocal consumed
        sequence = [silent] * 2 + [speech] * 5 + [silent] * 50
        for frame in sequence:
            consumed += 1
            yield frame

    # silence_timeout_ms=300 => 10 frames of trailing silence should stop early.
    pcm = extract_utterance_from_frames(
        frame_gen(),
        frame_ms=30,
        silence_timeout_ms=300,
        max_capture_ms=8000,
        rms_threshold=350.0,
    )

    assert len(pcm) > 0
    # 2 pre-roll + 5 speech + 10 trailing silence = 17 frames total (not all 57).
    assert consumed == 17
    assert len(pcm) == 17 * len(speech)


def test_extract_utterance_all_silence_returns_empty_and_respects_onset_timeout() -> None:
    silent = _make_pcm16_frame(20)
    consumed = 0

    def infinite_silence():
        nonlocal consumed
        for _ in range(500):
            consumed += 1
            yield silent

    pcm = extract_utterance_from_frames(
        infinite_silence(),
        frame_ms=30,
        silence_timeout_ms=800,
        max_capture_ms=8000,
        rms_threshold=350.0,
    )

    assert pcm == b""
    # min(8000, 3500) = 3500 ms => ceil(3500 / 30) = 117 frames.
    assert consumed == 117


def test_extract_utterance_respects_max_capture_cap() -> None:
    speech = _make_pcm16_frame(3000)
    frames = [speech] * 100  # 3000 ms of continuous speech

    pcm = extract_utterance_from_frames(
        frames,
        frame_ms=30,
        silence_timeout_ms=800,
        max_capture_ms=600,  # 20 frames
        rms_threshold=350.0,
    )

    assert len(pcm) == 20 * len(speech)


def test_extract_utterance_preserves_pre_roll_window_only() -> None:
    # Distinct marker amplitudes below threshold (350) so we can verify exact pre-roll frames.
    old_frames = [_make_pcm16_frame(10 + i) for i in range(5)]  # Should be evicted
    kept_pre_roll = [_make_pcm16_frame(100 + i) for i in range(10)]  # 300 ms = 10 frames
    speech = [_make_pcm16_frame(2500)] * 3
    trailing = [_make_pcm16_frame(0)] * 10

    pcm = extract_utterance_from_frames(
        old_frames + kept_pre_roll + speech + trailing,
        frame_ms=30,
        silence_timeout_ms=300,
        max_capture_ms=8000,
        rms_threshold=350.0,
        pre_roll_ms=300,
    )

    frame_size = len(speech[0])
    chunks = [pcm[i : i + frame_size] for i in range(0, len(pcm), frame_size)]
    assert chunks[:10] == kept_pre_roll
    assert chunks[10:13] == speech
    assert chunks[13:] == trailing


def test_extract_utterance_cancel_event_returns_empty() -> None:
    cancel = threading.Event()
    speech = _make_pcm16_frame(2000)

    def frame_gen():
        yield speech
        cancel.set()
        yield speech

    pcm = extract_utterance_from_frames(
        frame_gen(),
        frame_ms=30,
        silence_timeout_ms=800,
        max_capture_ms=8000,
        cancel_event=cancel,
    )
    assert pcm == b""


def test_sounddevice_capture_with_fake_stream_and_null_fallback() -> None:
    speech = _make_pcm16_frame(1800)
    silent = _make_pcm16_frame(0)

    class FakeRawInputStream:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs
            self._frames = iter([silent, speech, speech, silent, silent, silent, silent])

        def __enter__(self) -> FakeRawInputStream:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def read(self, _frames: int) -> tuple[bytes, bool]:
            try:
                return (next(self._frames), False)
            except StopIteration:
                return (b"", False)

    class FakeSoundDevice:
        RawInputStream = FakeRawInputStream

        @staticmethod
        def query_devices() -> list[dict[str, Any]]:
            return [{"name": "Fake Mic", "max_input_channels": 1}]

    capture = create_audio_capture(sd_loader=lambda: FakeSoundDevice(), rms_threshold=350.0)
    assert isinstance(capture, SoundDeviceAudioCapture)
    assert capture.is_available is True

    capture.start()
    assert capture.is_running is True
    pcm = capture.capture_utterance(silence_timeout_ms=90, max_capture_ms=2000)
    assert len(pcm) == 6 * len(speech)  # 1 pre-roll + 2 speech + 3 silence (90 ms)
    capture.stop()
    assert capture.is_running is False

    # Missing sounddevice => NullAudioCapture
    fallback = create_audio_capture(sd_loader=lambda: None)
    assert isinstance(fallback, NullAudioCapture)
    assert fallback.is_available is False
    assert fallback.capture_utterance(silence_timeout_ms=800, max_capture_ms=4000) == b""
    assert compute_pcm16_rms(b"") == 0.0


# ---------------------------------------------------------------------------
# faster_whisper_stt.py tests
# ---------------------------------------------------------------------------


def test_pcm16_to_float32_normalization() -> None:
    raw = np.array([-32768, -16384, 0, 16384, 32767], dtype="<i2").tobytes()
    audio = pcm16_to_float32(raw)

    assert audio.dtype == np.float32
    assert audio.shape == (5,)
    assert audio[0] == pytest.approx(-1.0)
    assert audio[1] == pytest.approx(-0.5)
    assert audio[2] == pytest.approx(0.0)
    assert audio[3] == pytest.approx(0.5)
    assert audio[4] == pytest.approx(32767 / 32768.0)
    assert float(audio.min()) >= -1.0
    assert float(audio.max()) <= 1.0
    assert pcm16_to_float32(b"").size == 0


def test_resolve_whisper_model_dir_uses_localappdata_and_fallback() -> None:
    win_dir = resolve_whisper_model_dir(env={"LOCALAPPDATA": r"C:\Users\Test\AppData\Local"})
    expected_win = (
        Path(r"C:\Users\Test\AppData\Local") / "gesture-media-panel" / "models" / "whisper"
    )
    assert win_dir == expected_win

    posix_dir = resolve_whisper_model_dir(env={})
    expected_posix = (
        Path.home() / ".local" / "share" / "gesture-media-panel" / "models" / "whisper"
    )
    assert posix_dir == expected_posix


@dataclass
class _FakeSegment:
    text: str
    avg_logprob: float


@dataclass
class _FakeInfo:
    language: str
    language_probability: float


def test_faster_whisper_stt_lazy_init_segment_joining_and_empty_short_circuit(
    tmp_path: Path,
) -> None:
    factory_calls: list[tuple[str, str, str, str]] = []
    transcribe_calls: list[dict[str, Any]] = []

    class FakeWhisperModel:
        def transcribe(self, audio: np.ndarray, **kwargs: Any):
            transcribe_calls.append({"audio": audio, "kwargs": kwargs})
            segments = iter(
                [
                    _FakeSegment(text="  subi el ", avg_logprob=-0.2),
                    _FakeSegment(text="   ", avg_logprob=-1.0),
                    _FakeSegment(text="volumen al 50  ", avg_logprob=-0.4),
                ]
            )
            return segments, _FakeInfo(language="es", language_probability=0.98)

    def fake_factory(model_size: str, device: str, compute_type: str, download_root: str) -> Any:
        factory_calls.append((model_size, device, compute_type, download_root))
        return FakeWhisperModel()

    stt = FasterWhisperSTT(
        model_size="base",
        model_dir=tmp_path / "whisper",
        model_factory=fake_factory,
    )

    assert stt.is_available is True
    assert stt.is_loaded is False
    assert factory_calls == []

    # Empty audio short-circuits without loading model.
    empty_res = stt.transcribe(b"", language="es")
    assert empty_res == TranscriptionResult(text="", language="es", confidence=0.0, latency_ms=0.0)
    assert stt.is_loaded is False
    assert factory_calls == []

    # First real utterance triggers lazy model load once.
    pcm = _make_pcm16_frame(16384, samples=1600)
    res = stt.transcribe(pcm, sample_rate_hz=16000, language="es")

    assert stt.is_loaded is True
    assert len(factory_calls) == 1
    assert factory_calls[0] == ("base", "cpu", "int8", str(tmp_path / "whisper"))
    assert res.text == "subi el volumen al 50"
    assert res.language == "es"
    expected_conf = (math.exp(-0.2) + math.exp(-0.4)) / 2.0
    assert res.confidence == pytest.approx(expected_conf)
    assert res.latency_ms >= 0.0

    # Verify Whisper call options & in-memory float32 normalization.
    assert len(transcribe_calls) == 1
    assert transcribe_calls[0]["audio"].dtype == np.float32
    assert transcribe_calls[0]["kwargs"] == {
        "language": "es",
        "beam_size": 1,
        "initial_prompt": DEFAULT_WHISPER_INITIAL_PROMPT,
        "vad_filter": True,
        "condition_on_previous_text": False,
        "without_timestamps": True,
        "no_speech_threshold": 0.6,
        "max_new_tokens": 64,
    }

    # Second transcribe reuses loaded model.
    stt.transcribe(pcm, language="es")
    assert len(factory_calls) == 1

    stt.unload()
    assert stt.is_loaded is False


def test_faster_whisper_stt_default_and_custom_startup_timeout() -> None:
    assert float(DEFAULT_WORKER_STARTUP_TIMEOUT_S) == pytest.approx(180.0)

    default_stt = FasterWhisperSTT()
    assert default_stt._startup_timeout_s == pytest.approx(180.0)

    custom_stt = FasterWhisperSTT(startup_timeout_s=4.5)
    assert custom_stt._startup_timeout_s == pytest.approx(4.5)

    factory_stt = create_speech_to_text(
        "tiny",
        model_factory=lambda *_args: object(),
        startup_timeout_s=7.25,
    )
    assert isinstance(factory_stt, FasterWhisperSTT)
    assert factory_stt._startup_timeout_s == pytest.approx(7.25)


def test_faster_whisper_stt_handles_inference_errors_and_null_stt() -> None:
    class FailingModel:
        def transcribe(self, *_args: Any, **_kwargs: Any):
            raise RuntimeError("boom")

    stt = create_speech_to_text("tiny", model_factory=lambda *_a: FailingModel())
    assert isinstance(stt, FasterWhisperSTT)
    res = stt.transcribe(_make_pcm16_frame(1000), language="en")
    assert res.text == ""
    assert res.language == "en"
    assert res.confidence == 0.0
    assert res.latency_ms >= 0.0

    null_stt = NullSpeechToText()
    assert null_stt.is_available is False
    assert null_stt.is_loaded is False
    null_stt.load("base")
    null_stt.unload()
    assert null_stt.transcribe(_make_pcm16_frame(1000), language="es") == TranscriptionResult(
        text="",
        language="es",
        confidence=0.0,
        latency_ms=0.0,
    )


def test_stt_worker_protocol_loop_transcribe_errors_and_shutdown() -> None:
    transcribe_calls: list[dict[str, Any]] = []

    class FakeWorkerModel:
        def __init__(self) -> None:
            self.fail_next = False

        def transcribe(self, audio: np.ndarray, **kwargs: Any):
            transcribe_calls.append({"audio": audio, "kwargs": kwargs})
            if self.fail_next:
                self.fail_next = False
                raise RuntimeError("inference boom")
            segments = iter(
                [
                    _FakeSegment(text="  subí el ", avg_logprob=-0.2),
                    _FakeSegment(text="volumen ", avg_logprob=-0.4),
                ]
            )
            return segments, _FakeInfo(language="es", language_probability=0.97)

    model = FakeWorkerModel()
    pcm_b64 = base64.b64encode(_make_pcm16_frame(8192, samples=800)).decode("ascii")

    # Verify handle_request error resilience directly
    model.fail_next = True
    err_resp, should_exit = stt_worker.handle_request(
        model,
        {"type": "transcribe", "pcm16_b64": pcm_b64, "sample_rate_hz": 16000, "language": "es"},
    )
    assert should_exit is False
    assert err_resp == {"type": "error", "message": "inference boom"}

    # Verify NDJSON worker loop: ready -> invalid JSON -> unknown type -> transcribe -> shutdown
    stdin_lines = "\n".join(
        [
            "{not-valid-json",
            json.dumps({"type": "ping"}),
            json.dumps(
                {
                    "type": "transcribe",
                    "pcm16_b64": pcm_b64,
                    "sample_rate_hz": 16000,
                    "language": "es",
                }
            ),
            json.dumps({"type": "shutdown"}),
            json.dumps({"type": "transcribe", "pcm16_b64": pcm_b64}),  # ignored after shutdown
        ]
    ) + "\n"
    stdout_buf = io.StringIO()

    exit_code = stt_worker.run_worker_loop(
        model,
        stdin=io.StringIO(stdin_lines),
        stdout=stdout_buf,
        model_size="base",
    )

    assert exit_code == 0
    messages = [json.loads(line) for line in stdout_buf.getvalue().splitlines() if line.strip()]
    assert len(messages) == 4
    assert messages[0] == {"type": "ready", "model": "base"}
    assert messages[1]["type"] == "error"
    assert "Invalid JSON" in messages[1]["message"]
    assert messages[2]["type"] == "error"
    assert "Unknown request type" in messages[2]["message"]
    assert messages[3]["type"] == "result"
    assert messages[3]["text"] == "subí el volumen"
    assert messages[3]["language"] == "es"
    expected_conf = (math.exp(-0.2) + math.exp(-0.4)) / 2.0
    assert messages[3]["confidence"] == pytest.approx(expected_conf)
    assert messages[3]["latency_ms"] >= 0.0
    assert len(transcribe_calls) == 2
    assert transcribe_calls[-1]["kwargs"]["beam_size"] == 1
    assert transcribe_calls[-1]["kwargs"]["without_timestamps"] is True
    assert transcribe_calls[-1]["kwargs"]["no_speech_threshold"] == pytest.approx(0.6)
    assert transcribe_calls[-1]["kwargs"]["max_new_tokens"] == 64
    assert transcribe_calls[-1]["kwargs"]["initial_prompt"] == DEFAULT_WHISPER_INITIAL_PROMPT

    # Verify optional per-request beam_size override in stt_worker JSON request
    override_resp, override_exit = stt_worker.handle_request(
        model,
        {
            "type": "transcribe",
            "pcm16_b64": pcm_b64,
            "sample_rate_hz": 16000,
            "language": "es",
            "beam_size": 2,
        },
    )
    assert override_exit is False
    assert override_resp is not None and override_resp["type"] == "result"
    assert transcribe_calls[-1]["kwargs"]["beam_size"] == 2


def test_faster_whisper_stt_subprocess_mode_transcribe_restart_and_unload(tmp_path: Path) -> None:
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

    class FakeWorkerProcess:
        def __init__(self, cmd: list[str], *, die_on_first_transcribe: bool = False) -> None:
            self.cmd = cmd
            self.pid = 42000 + len(spawned)
            self._returncode: int | None = None
            self._die_on_first_transcribe = die_on_first_transcribe
            self._out_q: queue.Queue[str] = queue.Queue()
            self._err_q: queue.Queue[str] = queue.Queue()
            self.stdout = FakePipeReader(self._out_q)
            self.stderr = FakePipeReader(self._err_q)
            self.stdin = FakePipeWriter(self._handle_stdin_line)
            self.shutdown_received = False
            # Emit ready immediately on startup
            self._out_q.put(json.dumps({"type": "ready", "model": "base"}) + "\n")

        def _handle_stdin_line(self, raw: str) -> None:
            req = json.loads(raw)
            if req["type"] == "shutdown":
                self.shutdown_received = True
                self._returncode = 0
                self._out_q.put("")
                self._err_q.put("")
                return
            if req["type"] == "transcribe":
                if self._die_on_first_transcribe:
                    self._die_on_first_transcribe = False
                    self._returncode = 1
                    self._out_q.put("")
                    self._err_q.put("")
                    return
                pcm = base64.b64decode(req["pcm16_b64"])
                self._out_q.put(
                    json.dumps(
                        {
                            "type": "result",
                            "text": f"pausa spotify ({len(pcm)})",
                            "language": req["language"],
                            "confidence": 0.91,
                            "latency_ms": 12.5,
                        }
                    )
                    + "\n"
                )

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

    def fake_popen(cmd: list[str], **kwargs: Any) -> FakeWorkerProcess:
        die_first = len(spawned) == 0
        proc = FakeWorkerProcess(cmd, die_on_first_transcribe=die_first)
        spawned.append({"cmd": cmd, "kwargs": kwargs, "proc": proc})
        return proc

    stt = FasterWhisperSTT(
        model_size="base",
        model_dir=tmp_path / "whisper",
        popen_factory=fake_popen,
        startup_timeout_s=5.0,
        request_timeout_s=5.0,
    )

    assert stt.is_available is True
    assert stt.is_loaded is False

    # Empty audio short-circuits without spawning subprocess
    empty = stt.transcribe(b"", language="es")
    assert empty == TranscriptionResult(text="", language="es", confidence=0.0, latency_ms=0.0)
    assert spawned == []

    # First transcribe spawns worker #1 -> worker #1 dies mid-request -> cleanly restarts worker #2!
    pcm = _make_pcm16_frame(4000, samples=480)
    res = stt.transcribe(pcm, sample_rate_hz=16000, language="es")

    assert len(spawned) == 2
    assert spawned[0]["cmd"][:3] == [
        sys.executable,
        "-m",
        "gesture_media_panel.adapters.voice.stt_worker",
    ]
    assert "--model" in spawned[0]["cmd"]
    assert res.text == f"pausa spotify ({len(pcm)})"
    assert res.language == "es"
    assert res.confidence == pytest.approx(0.91)
    assert res.latency_ms == pytest.approx(12.5)
    assert stt.is_loaded is True

    # Second transcribe reuses persistent worker #2
    res2 = stt.transcribe(pcm, sample_rate_hz=16000, language="es")
    assert len(spawned) == 2
    assert res2.text == f"pausa spotify ({len(pcm)})"

    # Unload sends shutdown and cleans up worker cleanly
    stt.unload()
    assert stt.is_loaded is False
    assert spawned[1]["proc"].shutdown_received is True


def test_faster_whisper_stt_real_subprocess_smoke(tmp_path: Path) -> None:
    """Smoke-test real subprocess IPC & clean shutdown using stt_worker.run_worker_loop."""
    inline_worker = "\n".join(
        [
            "import sys",
            "from dataclasses import dataclass",
            "from gesture_media_panel.adapters.voice import stt_worker",
            "proto_out = sys.stdout",
            "sys.stdout = sys.stderr",
            "print('stray stdout noise must go to stderr')",
            "@dataclass",
            "class Seg:",
            "    text: str",
            "    avg_logprob: float",
            "@dataclass",
            "class Info:",
            "    language: str",
            "    language_probability: float",
            "class FakeModel:",
            "    def transcribe(self, audio, **kw):",
            "        lang = kw.get('language') or 'es'",
            "        return iter([Seg('subí el volumen', -0.1)]), Info(lang, 0.99)",
            "raise SystemExit(stt_worker.run_worker_loop(",
            "    FakeModel(), stdin=sys.stdin, stdout=proto_out, model_size='tiny'))",
        ]
    )
    real_procs: list[subprocess.Popen[str]] = []

    def real_smoke_popen(_cmd: list[str], **kwargs: Any) -> subprocess.Popen[str]:
        proc = subprocess.Popen([sys.executable, "-c", inline_worker], **kwargs)
        real_procs.append(proc)
        return proc

    stt = FasterWhisperSTT(
        model_size="tiny",
        model_dir=tmp_path / "whisper",
        popen_factory=real_smoke_popen,
        startup_timeout_s=10.0,
        request_timeout_s=10.0,
    )
    try:
        stt.warmup()
        assert stt.is_loaded is True
        res = stt.transcribe(_make_pcm16_frame(6000, samples=480), language="es")
        assert res.text == "subí el volumen"
        assert res.language == "es"
        assert res.confidence == pytest.approx(math.exp(-0.1))
        assert res.latency_ms >= 0.0
    finally:
        stt.unload()

    assert stt.is_loaded is False
    assert len(real_procs) == 1
    assert real_procs[0].poll() == 0


# ---------------------------------------------------------------------------
# win_hotkey.py tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("spec", "expected_mods", "expected_vk"),
    [
        ("ctrl+alt+space", MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, 0x20),
        ("ctrl+shift+v", MOD_CONTROL | MOD_SHIFT | MOD_NOREPEAT, 0x56),
        ("alt+f8", MOD_ALT | MOD_NOREPEAT, 0x77),
        ("alt+f9", MOD_ALT | MOD_NOREPEAT, 0x78),
        (" Ctrl + Shift + V ", MOD_CONTROL | MOD_SHIFT | MOD_NOREPEAT, 0x56),
    ],
)
def test_parse_hotkey_spec_valid(spec: str, expected_mods: int, expected_vk: int) -> None:
    mods, vk = parse_hotkey_spec(spec)
    assert mods == expected_mods
    assert vk == expected_vk


@pytest.mark.parametrize(
    "invalid_spec",
    [
        "",
        "   ",
        "space",  # missing modifier
        "a",  # missing modifier
        "ctrl+alt",  # missing primary key
        "ctrl+a+b",  # multiple primary keys
        "ctrl+unknown_key",
        "ctrl++space",
        "+space",
        "ctrl+",
    ],
)
def test_parse_hotkey_spec_invalid_raises_value_error(invalid_spec: str) -> None:
    with pytest.raises(ValueError):
        parse_hotkey_spec(invalid_spec)


def test_null_hotkey_listener_is_noop() -> None:
    listener = NullHotkeyListener()
    called = False

    def trigger() -> None:
        nonlocal called
        called = True

    assert listener.is_running is False
    listener.start("ctrl+alt+space", trigger)
    listener.update_hotkey("ctrl+shift+v")
    assert listener.is_running is False
    listener.stop()
    assert called is False


def test_win32_hotkey_listener_dispatches_debounces_and_stops_cleanly() -> None:
    class FakeWin32Api:
        def __init__(self, *, register_ok: bool = True) -> None:
            self.register_ok = register_ok
            self.registered: list[tuple[int, int, int]] = []
            self.unregistered: list[int] = []
            self.quit_posts: list[int] = []
            self.messages: queue.Queue[tuple[int, int] | None] = queue.Queue()

        def register_hotkey(self, hotkey_id: int, modifiers: int, vk_code: int) -> int:
            self.registered.append((hotkey_id, modifiers, vk_code))
            return 1 if self.register_ok else 0

        def unregister_hotkey(self, hotkey_id: int) -> int:
            self.unregistered.append(hotkey_id)
            return 1

        def peek_message(self, _msg_ptr: Any) -> int:
            return 0

        def get_message(self, msg_ptr: Any) -> int:
            item = self.messages.get(timeout=2.0)
            if item is None:
                return 0
            msg_code, wparam = item
            msg_ptr._obj.message = msg_code
            msg_ptr._obj.wParam = wparam
            return 1

        def post_quit(self, thread_id: int) -> int:
            self.quit_posts.append(thread_id)
            self.messages.put(None)
            return 1

        def get_last_error(self) -> int:
            return 1409  # ERROR_HOTKEY_ALREADY_REGISTERED

    now_s = [10.0]
    triggered = threading.Event()
    trigger_count = 0

    def on_trigger() -> None:
        nonlocal trigger_count
        trigger_count += 1
        triggered.set()

    api = FakeWin32Api(register_ok=True)
    listener = Win32HotkeyListener(
        hotkey_id=7,
        debounce_ms=250.0,
        win32_api=api,
        clock=lambda: now_s[0],
    )

    listener.start("ctrl+alt+space", on_trigger)
    assert listener.is_running is True
    assert api.registered == [(7, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, 0x20)]

    # First press fires; rapid duplicate within debounce window is ignored.
    api.messages.put((WM_HOTKEY, 7))
    assert triggered.wait(timeout=1.0)
    triggered.clear()

    now_s[0] = 10.10
    api.messages.put((WM_HOTKEY, 7))
    # Advance past debounce window and fire again.
    now_s[0] = 10.40
    api.messages.put((WM_HOTKEY, 7))
    assert triggered.wait(timeout=1.0)
    assert trigger_count == 2

    listener.update_hotkey("alt+f8")
    assert listener.is_running is True
    assert api.registered[-1] == (7, MOD_ALT | MOD_NOREPEAT, 0x77)

    listener.stop()
    assert listener.is_running is False
    assert len(api.quit_posts) == 2
    assert api.unregistered == [7, 7]

    # Graceful degradation when RegisterHotKey fails (returns 0).
    failing_api = FakeWin32Api(register_ok=False)
    failing_listener = Win32HotkeyListener(win32_api=failing_api)
    failing_listener.start("alt+f8", on_trigger)
    assert failing_listener.is_running is False
    assert failing_api.unregistered == []


# ---------------------------------------------------------------------------
# Audio quality helpers, device enumeration, and native-rate mic capture
# ---------------------------------------------------------------------------


def test_resample_pcm16_mono_44100_to_16000_length_and_waveform_fidelity() -> None:
    src_rate = 44_100
    dst_rate = 16_000
    duration_s = 1.0
    freq_hz = 440.0

    t_src = np.arange(int(src_rate * duration_s), dtype=np.float64) / float(src_rate)
    src_wave = np.rint(16000.0 * np.sin(2.0 * np.pi * freq_hz * t_src)).astype("<i2")
    resampled_bytes = resample_pcm16_mono(src_wave.tobytes(), src_rate, dst_rate)

    dst_samples = np.frombuffer(resampled_bytes, dtype="<i2").astype(np.float64)
    assert dst_samples.size == dst_rate

    t_dst = np.arange(dst_samples.size, dtype=np.float64) / float(dst_rate)
    expected_wave = 16000.0 * np.sin(2.0 * np.pi * freq_hz * t_dst)
    # Trim a tiny boundary margin and check high waveform correlation & amplitude fidelity.
    corr = float(np.corrcoef(dst_samples[20:-20], expected_wave[20:-20])[0, 1])
    assert corr > 0.995
    assert float(np.max(np.abs(dst_samples))) == pytest.approx(16000.0, rel=0.05)

    # Same rate is a clean pass-through; empty returns empty.
    same = resample_pcm16_mono(resampled_bytes, dst_rate, dst_rate)
    assert same == resampled_bytes
    assert resample_pcm16_mono(b"", src_rate, dst_rate) == b""


def test_normalize_pcm16_gain_boosts_quiet_caps_max_gain_and_skips_silence() -> None:
    # 1. Quiet speech (peak 5000, RMS ~3535) boosted toward 0.75 * 32767 ~= 24575.
    t = np.arange(1600, dtype=np.float64) / 16000.0
    quiet = np.rint(5000.0 * np.sin(2.0 * np.pi * 300.0 * t)).astype("<i2").tobytes()
    boosted = normalize_pcm16_gain(quiet, target_peak=0.75, max_gain=6.0, min_rms=120.0)
    boosted_samples = np.frombuffer(boosted, dtype="<i2")
    assert int(np.max(np.abs(boosted_samples))) == pytest.approx(int(0.75 * 32767), abs=15)

    # 2. Very quiet speech above min_rms is capped at max_gain (peak 1000 * 6 = 6000).
    very_quiet = np.rint(1000.0 * np.sin(2.0 * np.pi * 300.0 * t)).astype("<i2").tobytes()
    capped = normalize_pcm16_gain(very_quiet, target_peak=0.75, max_gain=6.0, min_rms=120.0)
    capped_samples = np.frombuffer(capped, dtype="<i2")
    assert int(np.max(np.abs(capped_samples))) == pytest.approx(6000, abs=10)

    # 3. Near-silence below min_rms is untouched.
    silence = _make_pcm16_frame(40, samples=480)
    assert normalize_pcm16_gain(silence, min_rms=120.0) == silence

    # 4. Already-loud speech above target_peak is untouched.
    loud = _make_pcm16_frame(30000, samples=480)
    assert normalize_pcm16_gain(loud, target_peak=0.75) == loud
    assert normalize_pcm16_gain(b"") == b""


def test_list_input_devices_filters_deduplicates_and_handles_missing_sounddevice() -> None:
    class FakeDefault:
        device = (2, 5)

    class FakeSoundDevice:
        default = FakeDefault()

        @staticmethod
        def query_hostapis() -> list[dict[str, Any]]:
            return [
                {"name": "MME"},
                {"name": "Windows WASAPI"},
                {"name": "Windows WDM-KS"},
            ]

        @staticmethod
        def query_devices() -> list[dict[str, Any]]:
            return [
                {
                    "index": 0,
                    "name": "Microsoft Sound Mapper - Input",
                    "hostapi": 0,
                    "max_input_channels": 2,
                    "default_samplerate": 44100.0,
                },
                {
                    "index": 1,
                    "name": "Speakers (Realtek)",
                    "hostapi": 1,
                    "max_input_channels": 0,
                    "default_samplerate": 48000.0,
                },
                {
                    "index": 2,
                    "name": "HyperX SoloCast",
                    "hostapi": 0,  # MME (OS default)
                    "max_input_channels": 1,
                    "default_samplerate": 44100.0,
                },
                {
                    "index": 3,
                    "name": "HyperX SoloCast",
                    "hostapi": 1,  # WASAPI (preferred over MME)
                    "max_input_channels": 1,
                    "default_samplerate": 48000.0,
                },
                {
                    "index": 4,
                    "name": "HyperX SoloCast",
                    "hostapi": 2,  # WDM-KS (lower priority)
                    "max_input_channels": 1,
                    "default_samplerate": 48000.0,
                },
                {
                    "index": 6,
                    "name": "Webcam Mic",
                    "hostapi": 1,
                    "max_input_channels": 1,
                    "default_samplerate": 44100.0,
                },
            ]

    devices = list_input_devices(sd_loader=lambda: FakeSoundDevice())
    assert devices == [
        {
            "id": "3",
            "name": "HyperX SoloCast",
            "hostapi": "Windows WASAPI",
            "samplerate": 48000,
            "is_default": True,
        },
        {
            "id": "6",
            "name": "Webcam Mic",
            "hostapi": "Windows WASAPI",
            "samplerate": 44100,
            "is_default": False,
        },
    ]

    assert list_input_devices(sd_loader=lambda: None) == []

    def exploding_loader() -> Any:
        raise RuntimeError("broken sounddevice")

    assert list_input_devices(sd_loader=exploding_loader) == []


def test_sounddevice_capture_uses_native_rate_resamples_normalizes_and_set_device() -> None:
    native_rate = 44_100
    native_frame_samples = (native_rate * 30) // 1000  # 1323 samples @ 30 ms
    opened_kwargs: list[dict[str, Any]] = []

    quiet_speech = _make_pcm16_frame(1200, samples=native_frame_samples)
    silent = _make_pcm16_frame(0, samples=native_frame_samples)

    class FakeRawInputStream:
        def __init__(self, **kwargs: Any) -> None:
            opened_kwargs.append(kwargs)
            self._frames = iter([silent, quiet_speech, quiet_speech, silent, silent, silent])

        def __enter__(self) -> FakeRawInputStream:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def read(self, _frames: int) -> tuple[bytes, bool]:
            try:
                return (next(self._frames), False)
            except StopIteration:
                return (b"", False)

    class FakeSoundDevice:
        RawInputStream = FakeRawInputStream

        @staticmethod
        def query_devices(device: Any = None, kind: str | None = None) -> Any:
            _ = (device, kind)
            return {
                "name": "USB Mic",
                "max_input_channels": 1,
                "default_samplerate": float(native_rate),
            }

    capture = SoundDeviceAudioCapture(
        sd_loader=lambda: FakeSoundDevice(),
        rms_threshold=350.0,
        pre_gain=1.0,
        adaptive_noise_floor=False,
    )
    capture.set_device("7")
    assert capture.device == 7

    pcm = capture.capture_utterance(silence_timeout_ms=90, max_capture_ms=2000)
    assert len(opened_kwargs) == 1
    assert opened_kwargs[0]["samplerate"] == native_rate
    assert opened_kwargs[0]["device"] == 7

    # 6 frames * 30 ms = 180 ms -> ~2880 samples @ 16 kHz (5760 bytes)
    out_samples = np.frombuffer(pcm, dtype="<i2")
    assert out_samples.size == pytest.approx(2880, abs=4)
    # Gain normalization boosted quiet 1200 amplitude by capped max_gain=6.0 -> ~7200
    assert int(np.max(np.abs(out_samples))) == pytest.approx(7200, rel=0.05)

    # NullAudioCapture supports set_device and configure as no-op
    NullAudioCapture().set_device("7")
    NullAudioCapture().configure(device="7", rms_threshold=140.0, pre_gain=1.8)


def test_extract_utterance_applies_pre_gain_before_vad_and_sounddevice_configure() -> None:
    # Quiet laptop speech at amplitude 100 is below 140 threshold without pre-gain,
    # but crosses 140 cleanly when pre_gain=1.8 is applied BEFORE RMS/VAD (100 * 1.8 = 180).
    quiet_speech = _make_pcm16_frame(100)
    silent = _make_pcm16_frame(0)
    frames = [silent] * 2 + [quiet_speech] * 5 + [silent] * 12

    dropped = extract_utterance_from_frames(
        frames,
        frame_ms=30,
        silence_timeout_ms=300,
        max_capture_ms=3000,
        rms_threshold=140.0,
        pre_gain=1.0,
    )
    assert dropped == b""

    captured = extract_utterance_from_frames(
        frames,
        frame_ms=30,
        silence_timeout_ms=300,
        max_capture_ms=3000,
        rms_threshold=140.0,
        pre_gain=1.8,
    )
    assert len(captured) > 0
    captured_samples = np.frombuffer(captured, dtype="<i2")
    assert int(np.max(np.abs(captured_samples))) == 180

    # Hot configure updates device, rms_threshold, and pre_gain with safe clamping
    mic = SoundDeviceAudioCapture(sd_loader=lambda: None)
    mic.configure(device="4", rms_threshold=120.0, pre_gain=2.5)
    assert mic.device == 4
    assert mic.rms_threshold == pytest.approx(120.0)
    assert mic.pre_gain == pytest.approx(2.5)


def test_faster_whisper_reconfigure_unloads_and_loads_new_model(tmp_path: Path) -> None:
    loaded_models: list[str] = []

    class FakeWhisperModel:
        def __init__(self, name: str) -> None:
            self.name = name

        def transcribe(self, audio: np.ndarray, **kwargs: Any):
            _ = (audio, kwargs)
            return iter([_FakeSegment(text=self.name, avg_logprob=-0.1)]), _FakeInfo("es", 0.99)

    def factory(model_size: str, _dev: str, _ct: str, _dir: str) -> Any:
        loaded_models.append(model_size)
        return FakeWhisperModel(model_size)

    stt = FasterWhisperSTT(
        model_size="base",
        model_dir=tmp_path / "whisper",
        model_factory=factory,
    )
    pcm = _make_pcm16_frame(4000, samples=800)

    res1 = stt.transcribe(pcm, language="es")
    assert res1.text == "base"
    assert stt.is_loaded is True
    assert loaded_models == ["base"]

    # Reconfiguring to same size keeps loaded model
    stt.reconfigure("base")
    assert stt.is_loaded is True

    # Reconfiguring to a different size unloads active model and next call loads new size
    stt.reconfigure("small")
    assert stt.is_loaded is False
    assert stt.model_size == "small"

    res2 = stt.transcribe(pcm, language="es")
    assert res2.text == "small"
    assert loaded_models == ["base", "small"]


# ---------------------------------------------------------------------------
# groq_stt.py tests (GroqWhisperSTT + HybridSpeechToText)
# ---------------------------------------------------------------------------


def _extract_wav_from_multipart(body: bytes, content_type: str) -> tuple[dict[str, str], bytes]:
    """Parse a multipart/form-data request body into text fields and the WAV file bytes."""
    boundary_token = content_type.split("boundary=")[1].strip()
    delimiter = f"--{boundary_token}".encode("ascii")
    parts = body.split(delimiter)

    fields: dict[str, str] = {}
    file_bytes = b""
    for raw_part in parts:
        part = raw_part.strip(b"\r\n")
        if not part or part == b"--":
            continue
        header_block, _, payload = part.partition(b"\r\n\r\n")
        headers_text = header_block.decode("utf-8")
        if 'filename="audio.wav"' in headers_text:
            file_bytes = payload
        else:
            name_part = headers_text.split('name="')[1].split('"')[0]
            fields[name_part] = payload.decode("utf-8")
    return fields, file_bytes


class _FakeHTTPResponse:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def read(self) -> bytes:
        return self._body


def test_groq_whisper_stt_multipart_wav_and_verbose_json_parsing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    captured_requests: list[tuple[Any, float | None]] = []

    response_payload: dict[str, Any] = {
        "text": "  subir volumen al 50  ",
        "language": "es",
        "segments": [
            {"text": "subir volumen", "avg_logprob": -0.15},
            {"text": "al 50", "avg_logprob": -0.25},
        ],
    }

    def fake_opener(req: Any, timeout: float | None = None) -> _FakeHTTPResponse:
        captured_requests.append((req, timeout))
        return _FakeHTTPResponse(json.dumps(response_payload).encode("utf-8"))

    stt = GroqWhisperSTT(
        api_key="gsk_test_key_123",
        model="whisper-large-v3-turbo",
        timeout_s=6.5,
        opener_fn=fake_opener,
    )
    assert stt.is_available is True
    assert stt.is_loaded is True

    # Empty audio short-circuits cleanly without network call
    assert stt.transcribe(b"", language="es") == TranscriptionResult(
        text="", language="es", confidence=0.0, latency_ms=0.0
    )
    assert captured_requests == []

    pcm = _make_pcm16_frame(5000, samples=1600)
    res = stt.transcribe(pcm, sample_rate_hz=16000, language="es")

    assert len(captured_requests) == 1
    req, timeout = captured_requests[0]
    assert req.full_url == GROQ_TRANSCRIPTIONS_URL
    assert timeout == pytest.approx(6.5)
    assert req.get_header("Authorization") == "Bearer gsk_test_key_123"
    assert req.get_header("User-agent") == GROQ_USER_AGENT

    fields, wav_bytes = _extract_wav_from_multipart(req.data, req.get_header("Content-type"))
    assert fields["model"] == "whisper-large-v3-turbo"
    assert fields["language"] == "es"
    assert fields["prompt"] == DEFAULT_WHISPER_INITIAL_PROMPT
    assert fields["response_format"] == "verbose_json"
    assert fields["temperature"] == "0"

    # Verify the uploaded file is a valid 16 kHz mono 16-bit WAV matching input PCM16.
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        assert wf.getframerate() == 16000
        assert wf.readframes(wf.getnframes()) == pcm

    expected_conf = (math.exp(-0.15) + math.exp(-0.25)) / 2.0
    assert res.text == "subir volumen al 50"
    assert res.language == "es"
    assert res.confidence == pytest.approx(expected_conf)
    assert res.latency_ms >= 0.0

    # When segments are omitted, default confidence of 0.92 is used.
    response_payload.clear()
    response_payload.update({"text": "pausar", "language": "es"})
    res_no_seg = stt.transcribe(pcm, language="es")
    assert res_no_seg.text == "pausar"
    assert res_no_seg.confidence == pytest.approx(0.92)


def test_groq_whisper_stt_missing_key_env_resolution_and_http_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    pcm = _make_pcm16_frame(4000, samples=800)

    stt = GroqWhisperSTT(api_key="", opener_fn=lambda *_a, **_kw: _FakeHTTPResponse(b"{}"))
    assert stt.is_available is False
    assert stt.is_loaded is False

    with pytest.raises(GroqSTTError, match="API key"):
        stt.transcribe(pcm, language="es")

    non_raising = stt.transcribe(pcm, language="es", raise_on_error=False)
    assert non_raising.text == ""
    assert non_raising.confidence == 0.0

    # Picks up GROQ_API_KEY from environment automatically.
    monkeypatch.setenv("GROQ_API_KEY", "gsk_from_env")
    assert stt.is_available is True

    # HTTP error raises GroqSTTError when raise_on_error=True, returns empty when False.
    def failing_opener(req: Any, timeout: float | None = None) -> Any:
        _ = timeout
        raise urllib.error.HTTPError(
            req.full_url,
            429,
            "Too Many Requests",
            hdrs=None,  # type: ignore[arg-type]
            fp=io.BytesIO(b'{"error": {"message": "rate limit"}}'),
        )

    err_stt = GroqWhisperSTT(api_key="gsk_test", opener_fn=failing_opener)
    with pytest.raises(GroqSTTError, match="HTTP 429"):
        err_stt.transcribe(pcm, language="es")

    fallback_res = err_stt.transcribe(pcm, language="es", raise_on_error=False)
    assert fallback_res.text == ""
    assert fallback_res.confidence == 0.0


def test_hybrid_speech_to_text_auto_fallback_local_and_hot_configure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    pcm = _make_pcm16_frame(4000, samples=800)

    class FakeLocalSTT:
        def __init__(self) -> None:
            self.is_available = True
            self.is_loaded = False
            self.model_size = "base"
            self.load_calls: list[str] = []
            self.unload_calls = 0
            self.transcribe_calls = 0
            self.reconfigured: list[str] = []

        def load(self, model_name: str) -> None:
            self.load_calls.append(model_name)
            self.is_loaded = True

        def warmup(self) -> None:
            self.load(self.model_size)

        def unload(self) -> None:
            self.unload_calls += 1
            self.is_loaded = False

        def reconfigure(self, model_size: str) -> None:
            self.reconfigured.append(model_size)
            self.model_size = model_size
            self.is_loaded = False

        def transcribe(
            self,
            audio_pcm16: bytes,
            *,
            sample_rate_hz: int = 16000,
            language: str = "es",
        ) -> TranscriptionResult:
            _ = (audio_pcm16, sample_rate_hz)
            self.transcribe_calls += 1
            return TranscriptionResult(
                text=f"local:{self.model_size}",
                language=language,
                confidence=0.88,
                latency_ms=15.0,
            )

    groq_calls = 0
    groq_should_fail = False

    def fake_opener(_req: Any, timeout: float | None = None) -> _FakeHTTPResponse:
        nonlocal groq_calls
        _ = timeout
        groq_calls += 1
        if groq_should_fail:
            raise OSError("network timeout")
        return _FakeHTTPResponse(json.dumps({"text": "groq:ok", "language": "es"}).encode("utf-8"))

    local = FakeLocalSTT()
    groq = GroqWhisperSTT(api_key="gsk_live", opener_fn=fake_opener)
    hybrid = HybridSpeechToText(local_stt=local, groq_stt=groq, provider="auto")

    # 1. auto + Groq key -> uses Groq, skips local warmup
    assert hybrid.is_available is True
    assert hybrid.should_warmup_local is False
    hybrid.load("base")
    assert local.load_calls == []

    res_auto = hybrid.transcribe(pcm, language="es")
    assert res_auto.text == "groq:ok"
    assert groq_calls == 1
    assert local.transcribe_calls == 0

    # 2. auto + Groq error -> transparently falls back to local Whisper
    groq_should_fail = True
    res_fallback = hybrid.transcribe(pcm, language="es")
    assert res_fallback.text == "local:base"
    assert groq_calls == 2
    assert local.transcribe_calls == 1

    # 3. local mode -> never calls Groq even when key is present
    groq_should_fail = False
    hybrid.configure("local", local_model_size="small")
    assert hybrid.provider == "local"
    assert hybrid.should_warmup_local is True
    assert local.reconfigured == ["small"]
    hybrid.load("small")
    assert local.load_calls == ["small"]

    res_local = hybrid.transcribe(pcm, language="es")
    assert res_local.text == "local:small"
    assert groq_calls == 2
    assert local.transcribe_calls == 2

    # 4. configure hot-switches to groq mode with new key & model; groq error returns empty
    hybrid.configure("groq", groq_api_key="gsk_updated", groq_model="whisper-large-v3")
    assert hybrid.provider == "groq"
    assert hybrid.should_warmup_local is False
    assert groq.model == "whisper-large-v3"

    groq_should_fail = True
    res_groq_err = hybrid.transcribe(pcm, language="es")
    assert res_groq_err.text == ""
    assert groq_calls == 3
    assert local.transcribe_calls == 2  # Never fell back in groq-only mode

    # 5. auto without Groq key -> should_warmup_local is True
    hybrid.configure("auto", groq_api_key="")
    assert hybrid.should_warmup_local is True

    # 6. unload always delegates to local
    hybrid.unload()
    assert local.unload_calls == 1


def test_groq_stt_429_cooldown_marks_unavailable_and_hybrid_falls_back_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    pcm = _make_pcm16_frame(4000, samples=800)
    now_s = [100.0]
    groq_attempts = 0
    return_429 = True

    def fake_opener(req: Any, timeout: float | None = None) -> _FakeHTTPResponse:
        nonlocal groq_attempts
        _ = timeout
        groq_attempts += 1
        if return_429:
            raise urllib.error.HTTPError(
                req.full_url,
                429,
                "Too Many Requests",
                hdrs={"Retry-After": "45"},  # type: ignore[arg-type]
                fp=io.BytesIO(b'{"error": {"message": "rate limit exceeded"}}'),
            )
        return _FakeHTTPResponse(json.dumps({"text": "groq:recovered", "language": "es"}).encode())

    class LocalFallbackSTT:
        def __init__(self) -> None:
            self.is_available = True
            self.is_loaded = True
            self.calls = 0

        def load(self, model_name: str) -> None:
            _ = model_name

        def unload(self) -> None:
            return None

        def transcribe(
            self,
            audio_pcm16: bytes,
            *,
            sample_rate_hz: int = 16000,
            language: str = "es",
        ) -> TranscriptionResult:
            _ = (audio_pcm16, sample_rate_hz)
            self.calls += 1
            return TranscriptionResult(
                text=f"local:{self.calls}",
                language=language,
                confidence=0.90,
                latency_ms=12.0,
            )

    local = LocalFallbackSTT()
    groq = GroqWhisperSTT(
        api_key="gsk_live",
        opener_fn=fake_opener,
        clock_fn=lambda: now_s[0],
    )
    hybrid = HybridSpeechToText(local_stt=local, groq_stt=groq, provider="auto")

    assert groq.is_available is True

    # 1. Primary + fallback both return HTTP 429 -> 45s cooldown & fallback to local Whisper
    res1 = hybrid.transcribe(pcm, language="es")
    assert res1.text == "local:1"
    assert groq_attempts == 2
    assert groq.is_available is False
    assert hybrid.is_available is True  # local Whisper is still available

    # 2. Subsequent calls during cooldown skip Groq completely (zero repeated 429 calls)
    now_s[0] += 20.0
    assert groq.is_available is False
    res2 = hybrid.transcribe(pcm, language="es")
    assert res2.text == "local:2"
    assert groq_attempts == 2

    # 3. Once Retry-After expires (100 + 45 = 145), Groq becomes available again
    now_s[0] = 146.0
    return_429 = False
    assert groq.is_available is True
    res3 = hybrid.transcribe(pcm, language="es")
    assert res3.text == "groq:recovered"
    assert groq_attempts == 3
    assert local.calls == 2


def test_groq_whisper_stt_429_falls_back_to_whisper_large_v3_before_local(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    pcm = _make_pcm16_frame(4000, samples=800)
    now_s = [200.0]
    requested_models: list[str] = []
    turbo_limited = True

    def fake_opener(req: Any, timeout: float | None = None) -> _FakeHTTPResponse:
        _ = timeout
        fields, _wav = _extract_wav_from_multipart(req.data, req.get_header("Content-type"))
        model_used = fields["model"]
        requested_models.append(model_used)
        if model_used == "whisper-large-v3-turbo" and turbo_limited:
            raise urllib.error.HTTPError(
                req.full_url,
                429,
                "Too Many Requests",
                hdrs={"Retry-After": "30"},  # type: ignore[arg-type]
                fp=io.BytesIO(b'{"error": {"message": "turbo RPD exhausted"}}'),
            )
        return _FakeHTTPResponse(
            json.dumps({"text": f"ok:{model_used}", "language": "es"}).encode("utf-8")
        )

    class NeverCalledLocalSTT:
        is_available = True
        is_loaded = True
        calls = 0

        def load(self, model_name: str) -> None:
            _ = model_name

        def unload(self) -> None:
            return None

        def transcribe(
            self,
            audio_pcm16: bytes,
            *,
            sample_rate_hz: int = 16000,
            language: str = "es",
        ) -> TranscriptionResult:
            _ = (audio_pcm16, sample_rate_hz, language)
            self.calls += 1
            return TranscriptionResult(text="local", language="es", confidence=0.5, latency_ms=1.0)

    local = NeverCalledLocalSTT()
    groq = GroqWhisperSTT(
        api_key="gsk_live",
        model="whisper-large-v3-turbo",
        opener_fn=fake_opener,
        clock_fn=lambda: now_s[0],
    )
    hybrid = HybridSpeechToText(local_stt=local, groq_stt=groq, provider="auto")

    # 1. Primary turbo gets 429 -> immediately retries whisper-large-v3 and succeeds!
    res1 = hybrid.transcribe(pcm, language="es")
    assert res1.text == "ok:whisper-large-v3"
    assert requested_models == ["whisper-large-v3-turbo", "whisper-large-v3"]
    assert local.calls == 0
    assert groq.is_available is True

    # 2. During turbo's 30s cooldown, goes straight to whisper-large-v3 in 1 HTTP call
    now_s[0] += 10.0
    res2 = hybrid.transcribe(pcm, language="es")
    assert res2.text == "ok:whisper-large-v3"
    assert requested_models == ["whisper-large-v3-turbo", "whisper-large-v3", "whisper-large-v3"]
    assert local.calls == 0

    # 3. After turbo's cooldown expires (200 + 30 = 230), tries primary turbo again
    now_s[0] = 235.0
    turbo_limited = False
    res3 = hybrid.transcribe(pcm, language="es")
    assert res3.text == "ok:whisper-large-v3-turbo"
    assert requested_models[-1] == "whisper-large-v3-turbo"
    assert local.calls == 0

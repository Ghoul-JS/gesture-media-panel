"""Unit tests for Numbana TTS engine, pre-gain VAD, ContinuousNumbanaListener, and wake upgrades."""

from __future__ import annotations

import io
import json
import queue
import threading
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from gesture_media_panel.adapters.voice import tts_engine as tts_engine_mod
from gesture_media_panel.adapters.voice import wakeword_worker
from gesture_media_panel.adapters.voice.mic_capture import (
    DEFAULT_NUMBANA_MAX_BURST_MS,
    DEFAULT_NUMBANA_SILENCE_MS,
    DEFAULT_PRE_GAIN,
    DEFAULT_RMS_THRESHOLD,
    ContinuousNumbanaListener,
    apply_pcm16_pre_gain,
)
from gesture_media_panel.adapters.voice.stt_worker import DEFAULT_WHISPER_INITIAL_PROMPT
from gesture_media_panel.adapters.voice.tts_engine import (
    DEFAULT_TTS_RATE,
    DEFAULT_TTS_VOICE,
    TTS_TEXT_ENV_VAR,
    TTS_VOICE_ENV_VAR,
    EdgeNeuralTTS,
    HybridTTS,
    NullTextToSpeech,
    WinSapiTTS,
    create_tts_engine,
    decode_mp3_to_float32,
)
from gesture_media_panel.adapters.voice.wakeword_listener import (
    DEFAULT_COOLDOWN_S,
    DEFAULT_WAKEWORD_PRE_GAIN,
    DEFAULT_WAKEWORD_THRESHOLD,
    WAKEWORD_FRAME_SAMPLES_16K,
    OpenWakeWordListener,
)
from gesture_media_panel.ports.os_control import WakeWordListenerPort
from gesture_media_panel.ports.voice import TextToSpeechPort, TranscriptionResult


def _make_pcm16_frame(amplitude: int, *, samples: int = 480) -> bytes:
    return np.full(samples, amplitude, dtype="<i2").tobytes()


# ---------------------------------------------------------------------------
# TTS Engine tests (NullTextToSpeech, EdgeNeuralTTS, WinSapiTTS, HybridTTS)
# ---------------------------------------------------------------------------


class TestNumbanaTTSEngine:
    def test_all_tts_implementations_conform_to_port_protocol(self) -> None:
        null_tts = NullTextToSpeech()
        edge_tts = EdgeNeuralTTS(
            synthesize_fn=lambda _t, _v: b"mp3",
            decode_fn=lambda _b: (np.zeros(16, dtype=np.float32), 24_000),
            play_fn=lambda _s, _sr: None,
        )
        sapi_tts = WinSapiTTS(popen_factory=lambda *_a, **_kw: None)
        hybrid_tts = HybridTTS(edge_tts=edge_tts, sapi_tts=sapi_tts)

        for engine in (null_tts, edge_tts, sapi_tts, hybrid_tts):
            assert isinstance(engine, TextToSpeechPort)

        assert null_tts.is_available is False
        assert null_tts.is_speaking is False
        assert null_tts.speak("Hola") is False
        null_tts.configure(voice="es-AR-ElenaNeural", enabled=True)
        null_tts.stop()

    def test_edge_neural_tts_synthesizes_decodes_plays_and_tracks_speaking(self) -> None:
        synthesized: list[tuple[str, str]] = []
        played: list[tuple[int, int]] = []
        speaking_events: list[bool] = []

        def fake_synth(text: str, voice: str) -> bytes:
            synthesized.append((text, voice))
            return b"fake-mp3-bytes"

        def fake_decode(mp3_bytes: bytes) -> tuple[np.ndarray, int]:
            assert mp3_bytes == b"fake-mp3-bytes"
            return np.linspace(-0.2, 0.2, 240, dtype=np.float32), 24_000

        def fake_play(samples: np.ndarray, sample_rate: int) -> None:
            assert samples.dtype == np.float32
            played.append((int(samples.size), sample_rate))

        tts = EdgeNeuralTTS(
            synthesize_fn=fake_synth,
            decode_fn=fake_decode,
            play_fn=fake_play,
            on_speaking_changed=speaking_events.append,
        )
        assert tts.voice == DEFAULT_TTS_VOICE == "es-CO-SalomeNeural"
        assert tts.is_available is True
        assert tts.is_speaking is False

        assert tts.speak("Listo, ya bajé el volumen.", blocking=True) is True
        assert synthesized == [("Listo, ya bajé el volumen.", "es-CO-SalomeNeural")]
        assert played == [(240, 24_000)]
        assert speaking_events == [True, False]
        assert tts.is_speaking is False

        # Reconfigure voice & disable
        tts.configure(voice="es-AR-ElenaNeural", enabled=True)
        assert tts.voice == "es-AR-ElenaNeural"
        assert tts.speak("Hola!", blocking=True) is True
        assert synthesized[-1] == ("Hola!", "es-AR-ElenaNeural")

        tts.configure(enabled=False)
        assert tts.is_available is False
        assert tts.speak("No debería hablar", blocking=True) is False
        assert decode_mp3_to_float32(b"")[0].size == 0

    def test_edge_neural_tts_ram_cache_skips_synthesis_and_prewarms_short_phrases(self) -> None:
        synthesized: list[tuple[str, str]] = []
        decoded: list[bytes] = []
        played: list[tuple[int, int]] = []

        def fake_synth(text: str, voice: str) -> bytes:
            synthesized.append((text, voice))
            return f"mp3:{voice}:{text}".encode()

        def fake_decode(mp3_bytes: bytes) -> tuple[np.ndarray, int]:
            decoded.append(mp3_bytes)
            return np.ones(128, dtype=np.float32) * 0.1, 24_000

        def fake_play(samples: np.ndarray, sample_rate: int) -> None:
            played.append((int(samples.size), sample_rate))

        tts = EdgeNeuralTTS(
            synthesize_fn=fake_synth,
            decode_fn=fake_decode,
            play_fn=fake_play,
        )
        assert tts.rate == DEFAULT_TTS_RATE == "+12%"

        # First call synthesizes & caches short phrase; second call hits RAM cache directly
        assert tts.speak("¿Sí, dime?", blocking=True) is True
        assert tts.speak("¿Sí, dime?", blocking=True) is True
        assert synthesized == [("¿Sí, dime?", DEFAULT_TTS_VOICE)]
        assert len(decoded) == 1
        assert played == [(128, 24_000), (128, 24_000)]

        # Pre-warming caches remaining short phrases without re-synthesizing already-cached ones
        hybrid = HybridTTS(
            edge_tts=tts,
            sapi_tts=WinSapiTTS(popen_factory=lambda *_a, **_kw: None),
        )
        warmed = hybrid.prewarm_phrases(("¿Sí, dime?", "Listo.", "Cancelado.", "x" * 80))
        assert warmed == 2
        assert synthesized == [
            ("¿Sí, dime?", DEFAULT_TTS_VOICE),
            ("Listo.", DEFAULT_TTS_VOICE),
            ("Cancelado.", DEFAULT_TTS_VOICE),
        ]

        # Speaking pre-warmed phrase plays straight from RAM without calling synthesize_fn
        assert hybrid.speak("Listo.", blocking=True) is True
        assert len(synthesized) == 3
        assert len(played) == 3

        # Changing voice uses separate cache key
        tts.configure(voice="es-AR-ElenaNeural")
        assert tts.speak("¿Sí, dime?", blocking=True) is True
        assert synthesized[-1] == ("¿Sí, dime?", "es-AR-ElenaNeural")

    def test_win_sapi_tts_passes_text_only_via_env_var_never_interpolated(self) -> None:
        captured: dict[str, Any] = {}

        class FakeProc:
            def __init__(self) -> None:
                self.terminated = False
                self._rc: int | None = None

            def poll(self) -> int | None:
                return self._rc

            def wait(self, timeout: float | None = None) -> int:
                _ = timeout
                self._rc = 0
                return 0

            def terminate(self) -> None:
                self.terminated = True
                self._rc = -15

        def fake_popen(cmd: list[str], **kwargs: Any) -> FakeProc:
            captured["cmd"] = cmd
            captured["kwargs"] = kwargs
            return FakeProc()

        dangerous_text = 'Hola"; Remove-Item -Recurse C:\\ ; $(whoami) \'test\''
        sapi = WinSapiTTS(voice="Sabina", popen_factory=fake_popen)
        assert sapi.is_available is True

        assert sapi.speak(dangerous_text, blocking=True) is True
        joined_cmd = " ".join(captured["cmd"])
        assert dangerous_text not in joined_cmd
        assert "Remove-Item" not in joined_cmd
        assert "whoami" not in joined_cmd
        assert "$env:NUMBANA_TTS_TEXT" in joined_cmd
        assert captured["kwargs"]["env"][TTS_TEXT_ENV_VAR] == dangerous_text
        assert captured["kwargs"]["env"][TTS_VOICE_ENV_VAR] == "Sabina"

    def test_win_sapi_tts_stop_terminates_active_process(self) -> None:
        started = threading.Event()
        unblock = threading.Event()
        terminated = threading.Event()

        class BlockingProc:
            def __init__(self) -> None:
                self._rc: int | None = None

            def poll(self) -> int | None:
                return self._rc

            def wait(self, timeout: float | None = None) -> int:
                _ = timeout
                started.set()
                unblock.wait(timeout=2.0)
                return 0 if self._rc is None else self._rc

            def terminate(self) -> None:
                self._rc = -15
                terminated.set()
                unblock.set()

        sapi = WinSapiTTS(popen_factory=lambda *_a, **_kw: BlockingProc())
        assert sapi.speak("Hablando largo...", blocking=False) is True
        assert started.wait(timeout=1.0)
        assert sapi.is_speaking is True

        sapi.stop()
        assert terminated.wait(timeout=1.0)
        assert sapi.is_speaking is False

    def test_hybrid_tts_falls_back_from_edge_error_to_sapi_with_single_speaking_hook(self) -> None:
        speaking_events: list[bool] = []
        sapi_spoken: list[str] = []

        def exploding_synth(_text: str, _voice: str) -> bytes:
            raise ConnectionError("network offline")

        class FakeSapiProc:
            def __init__(self, text: str) -> None:
                self._text = text

            def poll(self) -> int | None:
                return 0

            def wait(self, timeout: float | None = None) -> int:
                _ = timeout
                sapi_spoken.append(self._text)
                return 0

            def terminate(self) -> None:
                return None

        edge = EdgeNeuralTTS(
            synthesize_fn=exploding_synth,
            decode_fn=lambda _b: (np.zeros(8, dtype=np.float32), 24_000),
            play_fn=lambda _s, _sr: None,
        )
        sapi = WinSapiTTS(
            popen_factory=lambda _cmd, **kw: FakeSapiProc(kw["env"][TTS_TEXT_ENV_VAR])
        )
        hybrid = HybridTTS(
            edge_tts=edge,
            sapi_tts=sapi,
            on_speaking_changed=speaking_events.append,
        )

        assert hybrid.is_available is True
        assert hybrid.speak("Modo offline activo.", blocking=True) is True
        assert sapi_spoken == ["Modo offline activo."]
        # Anti-echo callback fires exactly once True -> False without flickering on fallback
        assert speaking_events == [True, False]
        assert hybrid.is_speaking is False

        # Factory returns HybridTTS or NullTextToSpeech depending on host backends
        enabled_engine = create_tts_engine(voice="es-MX-DaliaNeural", enabled=True)
        assert isinstance(enabled_engine, (HybridTTS, NullTextToSpeech))

    def test_create_tts_engine_supports_hot_enable_and_null_fallback(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        speaking_events: list[bool] = []

        # 1. WinSapiTTS available, Edge unavailable -> enabled=False still returns HybridTTS
        monkeypatch.setattr(tts_engine_mod, "_is_module_available", lambda _name: False)
        monkeypatch.setattr(tts_engine_mod.sys, "platform", "win32")

        sapi_only = create_tts_engine(
            voice="es-MX-DaliaNeural",
            enabled=False,
            on_speaking_changed=speaking_events.append,
        )
        assert isinstance(sapi_only, HybridTTS)
        assert sapi_only.voice == "es-MX-DaliaNeural"
        assert sapi_only.enabled is False
        assert sapi_only.is_available is False
        assert sapi_only.speak("Silencio", blocking=True) is False

        # Hot-enabling via Settings (configure) activates TTS immediately without restart
        sapi_only.configure(enabled=True)
        assert sapi_only.enabled is True
        assert sapi_only.is_available is True

        # 2. EdgeNeuralTTS available, SAPI unavailable -> enabled=False still returns HybridTTS
        monkeypatch.setattr(tts_engine_mod.sys, "platform", "linux")
        monkeypatch.setattr(
            tts_engine_mod,
            "_is_module_available",
            lambda name: name in {"edge_tts", "av"},
        )
        monkeypatch.setattr(tts_engine_mod, "_default_sounddevice_loader", lambda: object())

        edge_only = create_tts_engine(voice="es-CO-SalomeNeural", enabled=False)
        assert isinstance(edge_only, HybridTTS)
        assert edge_only.enabled is False
        assert edge_only.is_available is False

        edge_only.configure(enabled=True)
        assert edge_only.enabled is True
        assert edge_only.is_available is True

        # 3. Neither backend available -> NullTextToSpeech regardless of enabled flag
        monkeypatch.setattr(tts_engine_mod, "_is_module_available", lambda _name: False)
        monkeypatch.setattr(tts_engine_mod, "_default_sounddevice_loader", lambda: None)
        assert isinstance(create_tts_engine(enabled=False), NullTextToSpeech)
        assert isinstance(create_tts_engine(enabled=True), NullTextToSpeech)


# ---------------------------------------------------------------------------
# Pre-gain PCM16 helper tests
# ---------------------------------------------------------------------------


def test_apply_pcm16_pre_gain_scales_clips_and_preserves_unity() -> None:
    assert apply_pcm16_pre_gain(b"", 2.0) == b""

    raw = np.array([-20000, -100, 0, 100, 20000], dtype="<i2").tobytes()
    # Unity gain returns exact unchanged bytes
    assert apply_pcm16_pre_gain(raw, 1.0) == raw
    assert apply_pcm16_pre_gain(raw, 1.0001) == raw

    # Gain 2.0 scales safely with int16 clipping [-32768, 32767]
    boosted = apply_pcm16_pre_gain(raw, 2.0)
    samples = np.frombuffer(boosted, dtype="<i2")
    assert samples.tolist() == [-32768, -200, 0, 200, 32767]

    # Gain is clamped to [0.5, 6.0]
    quiet = np.array([1000], dtype="<i2").tobytes()
    assert int(np.frombuffer(apply_pcm16_pre_gain(quiet, 20.0), dtype="<i2")[0]) == 6000
    assert int(np.frombuffer(apply_pcm16_pre_gain(quiet, 0.1), dtype="<i2")[0]) == 500


# ---------------------------------------------------------------------------
# ContinuousNumbanaListener tests
# ---------------------------------------------------------------------------


class _FakeContinuousStream:
    def __init__(self, frame_queue: queue.Queue[bytes], on_open: Any, on_close: Any) -> None:
        self._q = frame_queue
        self._on_open = on_open
        self._on_close = on_close
        self.closed = False

    def __enter__(self) -> _FakeContinuousStream:
        self._on_open()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.closed = True
        self._on_close()

    def read(self, _samples: int) -> tuple[bytes, bool]:
        if self.closed:
            return (b"", False)
        try:
            return (self._q.get(timeout=0.03), False)
        except queue.Empty:
            return (b"", False)

    def abort(self) -> None:
        self.closed = True


class _FakeContinuousSoundDevice:
    def __init__(self, samplerate: int = 16_000) -> None:
        self.samplerate = samplerate
        self.frame_queue: queue.Queue[bytes] = queue.Queue()
        self.open_count = 0
        self.close_count = 0
        self.currently_open = 0
        self.opened_event = threading.Event()
        self.closed_event = threading.Event()

    def query_devices(self, device: Any = None, kind: str | None = None) -> dict[str, Any]:
        _ = (device, kind)
        return {
            "name": "Fake Laptop Mic",
            "max_input_channels": 1,
            "default_samplerate": float(self.samplerate),
        }

    def RawInputStream(self, **_kwargs: Any) -> _FakeContinuousStream:  # noqa: N802
        def _on_open() -> None:
            self.open_count += 1
            self.currently_open += 1
            self.opened_event.set()
            self.closed_event.clear()

        def _on_close() -> None:
            self.close_count += 1
            self.currently_open = max(0, self.currently_open - 1)
            if self.currently_open == 0:
                self.closed_event.set()

        return _FakeContinuousStream(self.frame_queue, _on_open, _on_close)


class _ScriptedSTT:
    def __init__(self, texts: list[str]) -> None:
        self._texts = list(texts)
        self._idx = 0
        self.is_available = True
        self.is_loaded = True
        self.calls: list[bytes] = []
        self.transcribed_event = threading.Event()

    def load(self, model_name: str) -> None:
        _ = model_name

    def unload(self) -> None:
        return None

    def transcribe(
        self,
        audio_pcm16: bytes,
        *,
        sample_rate_hz: int = 16_000,
        language: str = "es",
    ) -> TranscriptionResult:
        _ = sample_rate_hz
        self.calls.append(audio_pcm16)
        text = self._texts[self._idx] if self._idx < len(self._texts) else ""
        self._idx += 1
        self.transcribed_event.set()
        return TranscriptionResult(text=text, language=language, confidence=0.95, latency_ms=10.0)


def _push_burst(sd: _FakeContinuousSoundDevice, amplitude: int = 120) -> None:
    # 7 speech frames (210 ms >= min_speech_ms 180) + 12 silent frames (360 ms >= 300 ms timeout)
    speech = _make_pcm16_frame(amplitude)
    silent = _make_pcm16_frame(0)
    for _ in range(7):
        sd.frame_queue.put(speech)
    for _ in range(12):
        sd.frame_queue.put(silent)


def test_continuous_numbana_listener_inline_standalone_background_and_pause_resume() -> None:
    fake_sd = _FakeContinuousSoundDevice(samplerate=16_000)
    stt = _ScriptedSTT(
        [
            "Numbana, abrí Spotify y bajá el volumen",
            "Numbana",
            "qué lindo día hace hoy para caminar",
        ]
    )

    inline_events: list[tuple[str, str]] = []
    detected_events: list[tuple[str, float]] = []
    inline_hit = threading.Event()
    detected_hit = threading.Event()

    def on_inline(remainder: str, full_text: str) -> None:
        inline_events.append((remainder, full_text))
        inline_hit.set()

    def on_detected(name: str, score: float) -> None:
        detected_events.append((name, score))
        detected_hit.set()

    listener = ContinuousNumbanaListener(
        stt=stt,
        assistant_name="Numbana",
        on_inline_command=on_inline,
        silence_timeout_ms=300,
        min_speech_ms=180,
        rms_threshold=DEFAULT_RMS_THRESHOLD,
        pre_gain=DEFAULT_PRE_GAIN,
        adaptive_noise_floor=False,
        sd_loader=lambda: fake_sd,
    )

    assert isinstance(listener, WakeWordListenerPort)
    assert listener.is_available is True
    assert listener.start(on_detected) is True
    assert fake_sd.opened_event.wait(timeout=1.0)

    try:
        # 1. One-breath inline command with quiet laptop mic (amplitude 100 * 1.8 = 180 >= 140!)
        _push_burst(fake_sd, amplitude=100)
        assert inline_hit.wait(timeout=2.0)
        assert inline_events == [
            ("abrí Spotify y bajá el volumen", "Numbana, abrí Spotify y bajá el volumen")
        ]
        assert detected_events == []

        # 2. Standalone "Numbana" -> triggers on_detected follow-up capture
        _push_burst(fake_sd, amplitude=100)
        assert detected_hit.wait(timeout=2.0)
        assert detected_events == [("Numbana", 1.0)]
        assert len(inline_events) == 1

        # 3. Background speech without wake word -> transcribed and ignored
        stt.transcribed_event.clear()
        _push_burst(fake_sd, amplitude=100)
        assert stt.transcribed_event.wait(timeout=2.0)
        assert len(inline_events) == 1
        assert len(detected_events) == 1

        # 4. Pause closes stream cleanly; resume reopens cleanly
        listener.pause()
        assert listener.is_paused is True
        assert fake_sd.closed_event.wait(timeout=1.0)
        assert fake_sd.currently_open == 0

        fake_sd.opened_event.clear()
        listener.resume()
        assert listener.is_paused is False
        assert fake_sd.opened_event.wait(timeout=1.0)
        assert fake_sd.open_count >= 2
    finally:
        listener.stop()

    assert listener.is_running is False
    assert fake_sd.currently_open == 0


# ---------------------------------------------------------------------------
# WakeWord defaults, pre-gain, and Whisper initial prompt checks
# ---------------------------------------------------------------------------


def test_wakeword_upgraded_defaults_and_pre_gain_before_predict(tmp_path: Path) -> None:
    assert float(DEFAULT_RMS_THRESHOLD) == pytest.approx(140.0)
    assert float(DEFAULT_PRE_GAIN) == pytest.approx(1.8)
    assert int(DEFAULT_NUMBANA_SILENCE_MS) == 450
    assert int(DEFAULT_NUMBANA_MAX_BURST_MS) == 4_000
    assert float(DEFAULT_WAKEWORD_THRESHOLD) == pytest.approx(0.35)
    assert float(DEFAULT_COOLDOWN_S) == pytest.approx(1.2)
    assert float(DEFAULT_WAKEWORD_PRE_GAIN) == pytest.approx(1.8)

    # Whisper prompt includes Numbana + new Phase 2 PC keywords
    assert DEFAULT_WHISPER_INITIAL_PROMPT.startswith("Numbana, oye Numbana, ")
    for keyword in (
        "GitHub",
        "ChatGPT",
        "Descargas",
        "captura de pantalla",
        "brillo",
        "batería",
        "modo estudio",
    ):
        assert keyword in DEFAULT_WHISPER_INITIAL_PROMPT

    # Verify in-process OpenWakeWordListener applies pre_gain BEFORE model.predict(samples)
    (tmp_path / "hey_jarvis_v0.1.onnx").write_bytes(b"fake-onnx")
    fake_sd = _FakeContinuousSoundDevice(samplerate=16_000)
    observed_amplitudes: list[int] = []
    predicted = threading.Event()

    class InspectingModel:
        def predict(self, samples: np.ndarray) -> dict[str, float]:
            observed_amplitudes.append(int(np.max(np.abs(samples))))
            predicted.set()
            return {"hey_jarvis_v0.1": 0.1}

        def reset(self) -> None:
            return None

    listener = OpenWakeWordListener(
        wake_word="hey_jarvis",
        pre_gain=2.0,
        model_dir=tmp_path,
        sd_loader=lambda: fake_sd,
        model_factory=lambda _onnx, _dir: InspectingModel(),
    )
    assert listener.pre_gain == pytest.approx(2.0)
    assert listener.start(lambda _w, _s: None) is True
    try:
        fake_sd.frame_queue.put(_make_pcm16_frame(500, samples=WAKEWORD_FRAME_SAMPLES_16K))
        assert predicted.wait(timeout=1.5)
        assert observed_amplitudes[0] == 1000
    finally:
        listener.stop()


def test_wakeword_worker_cli_and_loop_apply_pre_gain() -> None:
    parsed = wakeword_worker._build_arg_parser().parse_args(["--pre-gain", "2.4"])
    assert parsed.pre_gain == pytest.approx(2.4)
    assert wakeword_worker._build_arg_parser().parse_args([]).pre_gain == pytest.approx(1.8)

    fake_sd = _FakeContinuousSoundDevice(samplerate=16_000)
    observed: list[int] = []
    predicted = threading.Event()

    class InspectingWorkerModel:
        def predict(self, samples: np.ndarray) -> dict[str, float]:
            observed.append(int(np.max(np.abs(samples))))
            predicted.set()
            return {"hey_jarvis_v0.1": 0.9}

        def reset(self) -> None:
            return None

    fake_sd.frame_queue.put(_make_pcm16_frame(400, samples=WAKEWORD_FRAME_SAMPLES_16K))
    stdout_buf = io.StringIO()

    class _ControlledStdin:
        def __init__(self) -> None:
            self._emitted = False

        def __iter__(self) -> _ControlledStdin:
            return self

        def __next__(self) -> str:
            if not self._emitted:
                self._emitted = True
                predicted.wait(timeout=2.0)
                return json.dumps({"type": "shutdown"}) + "\n"
            raise StopIteration

    rc = wakeword_worker.run_worker_loop(
        InspectingWorkerModel(),
        fake_sd,
        stdin=_ControlledStdin(),  # type: ignore[arg-type]
        stdout=stdout_buf,
        wake_word="hey_jarvis",
        threshold=0.35,
        cooldown_s=1.2,
        pre_gain=2.5,
    )
    assert rc == 0
    assert observed and observed[0] == 1000
    events = [json.loads(line) for line in stdout_buf.getvalue().splitlines() if line.strip()]
    assert events[0] == {"type": "ready", "wake_word": "hey_jarvis"}
    assert any(evt["type"] == "detected" for evt in events)

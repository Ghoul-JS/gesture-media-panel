"""Female neural TTS engine for Numbana: EdgeNeuralTTS + WinSapiTTS offline fallback + HybridTTS."""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import io
import logging
import os
import subprocess
import sys
import threading
from collections.abc import Callable, Sequence
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)

DEFAULT_TTS_VOICE: str = "es-CO-SalomeNeural"
DEFAULT_TTS_RATE: str = "+12%"
TTS_CACHE_MAX_ENTRIES: int = 32
TTS_CACHE_MAX_CHARS: int = 60
DEFAULT_SAPI_TIMEOUT_S: float = 30.0
TTS_TEXT_ENV_VAR: str = "NUMBANA_TTS_TEXT"
TTS_VOICE_ENV_VAR: str = "NUMBANA_TTS_VOICE"

# Static PowerShell script: text and voice hint are ALWAYS read from environment variables,
# NEVER interpolated into the command string (prevents any command/script injection).
_SAPI_POWERSHELL_SCRIPT: str = (
    "Add-Type -AssemblyName System.Speech; "
    "$synth = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
    "$voices = $synth.GetInstalledVoices() | Where-Object { $_.Enabled } "
    "| ForEach-Object { $_.VoiceInfo }; "
    "$pref = $env:NUMBANA_TTS_VOICE; "
    "$chosen = $null; "
    "if ($pref) { "
    "  $chosen = $voices | Where-Object { $_.Name -like \"*$pref*\" } | Select-Object -First 1 "
    "}; "
    "if (-not $chosen) { "
    "  foreach ($name in @('Sabina','Helena','Laura','Paloma','Elena','Salome')) { "
    "    $chosen = $voices | Where-Object { $_.Name -like \"*$name*\" } | Select-Object -First 1; "
    "    if ($chosen) { break } "
    "  } "
    "}; "
    "if (-not $chosen) { "
    "  $chosen = $voices | Where-Object { "
    "    $_.Culture.TwoLetterISOLanguageName -eq 'es' -and $_.Gender -eq 'Female' "
    "  } | Select-Object -First 1 "
    "}; "
    "if (-not $chosen) { "
    "  $chosen = $voices | Where-Object { $_.Culture.TwoLetterISOLanguageName -eq 'es' } "
    "  | Select-Object -First 1 "
    "}; "
    "if ($chosen) { $synth.SelectVoice($chosen.Name) }; "
    "$text = $env:NUMBANA_TTS_TEXT; "
    "if ($text) { $synth.Speak($text) }"
)

SoundDeviceLoader = Callable[[], Any | None]
SynthesizeFn = Callable[[str, str], bytes]
DecodeFn = Callable[[bytes], tuple[np.ndarray, int]]
PlayFn = Callable[[np.ndarray, int], None]
OnSpeakingChanged = Callable[[bool], None]
PopenFactory = Callable[..., Any]


def _default_sounddevice_loader() -> Any | None:
    """Import ``sounddevice`` lazily, returning None if unavailable."""
    try:
        import sounddevice  # noqa: PLC0415
    except Exception:
        return None
    return sounddevice


def _is_module_available(module_name: str) -> bool:
    try:
        return importlib.util.find_spec(module_name) is not None
    except Exception:
        return False


def _run_coro_in_clean_loop(coro: Any) -> Any:
    """Run ``coro`` cleanly, using SelectorEventLoop on Windows to prevent Proactor noise."""
    if sys.platform == "win32" and hasattr(asyncio, "SelectorEventLoop"):
        loop = asyncio.SelectorEventLoop()
        asyncio.set_event_loop(loop)
        try:
            return loop.run_until_complete(coro)
        finally:
            with contextlib.suppress(Exception):
                loop.run_until_complete(loop.shutdown_asyncgens())
            if hasattr(loop, "shutdown_default_executor"):
                with contextlib.suppress(Exception):
                    loop.run_until_complete(loop.shutdown_default_executor())
            asyncio.set_event_loop(None)
            loop.close()
    return asyncio.run(coro)


def _run_coroutine_safely(coro: Any) -> Any:
    """Run an async coroutine cleanly even if the caller thread already owns an event loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return _run_coro_in_clean_loop(coro)

    box: dict[str, Any] = {}

    def _runner() -> None:
        try:
            box["result"] = _run_coro_in_clean_loop(coro)
        except BaseException as exc:  # noqa: BLE001
            box["error"] = exc

    thread = threading.Thread(target=_runner, name="NumbanaTTSAsyncBridge", daemon=True)
    thread.start()
    thread.join()
    if "error" in box:
        raise box["error"]
    return box.get("result")


def _default_edge_synthesize(
    text: str,
    voice: str,
    rate: str = DEFAULT_TTS_RATE,
) -> bytes:
    """Synthesize text into in-memory MP3 bytes via ``edge_tts.Communicate``."""
    import edge_tts  # noqa: PLC0415

    async def _collect_mp3() -> bytes:
        communicate = edge_tts.Communicate(text, voice=voice, rate=rate)
        buffer = io.BytesIO()
        async for chunk in communicate.stream():
            if chunk.get("type") == "audio":
                data = chunk.get("data")
                if data:
                    buffer.write(data)
        return buffer.getvalue()

    mp3_bytes = _run_coroutine_safely(_collect_mp3())
    if not isinstance(mp3_bytes, (bytes, bytearray)) or not mp3_bytes:
        raise RuntimeError("Edge TTS returned empty audio payload.")
    return bytes(mp3_bytes)


def decode_mp3_to_float32(mp3_bytes: bytes) -> tuple[np.ndarray, int]:
    """Decode in-memory MP3 bytes into 1D float32 mono PCM samples and sample rate via PyAV."""
    if not mp3_bytes:
        return np.empty(0, dtype=np.float32), 24_000

    import av  # noqa: PLC0415

    chunks: list[np.ndarray] = []
    sample_rate = 24_000

    with av.open(io.BytesIO(mp3_bytes), format="mp3") as container:
        audio_streams = [s for s in container.streams if s.type == "audio"]
        if not audio_streams:
            raise RuntimeError("Decoded MP3 buffer contains no audio stream.")
        stream = audio_streams[0]
        if stream.rate:
            sample_rate = int(stream.rate)

        resampler = av.AudioResampler(format="flt", layout="mono", rate=sample_rate)
        for frame in container.decode(stream):
            resampled_frames = resampler.resample(frame)
            if resampled_frames is None:
                continue
            if not isinstance(resampled_frames, list):
                resampled_frames = [resampled_frames]
            for r_frame in resampled_frames:
                arr = np.asarray(r_frame.to_ndarray(), dtype=np.float32).reshape(-1)
                if arr.size > 0:
                    chunks.append(arr)

        # Flush any buffered samples from the resampler
        flushed = resampler.resample(None)
        if flushed:
            if not isinstance(flushed, list):
                flushed = [flushed]
            for r_frame in flushed:
                arr = np.asarray(r_frame.to_ndarray(), dtype=np.float32).reshape(-1)
                if arr.size > 0:
                    chunks.append(arr)

    if not chunks:
        return np.empty(0, dtype=np.float32), sample_rate
    return np.concatenate(chunks).astype(np.float32, copy=False), sample_rate


def _fire_speaking_callback(callback: OnSpeakingChanged | None, speaking: bool) -> None:
    if callback is None:
        return
    try:
        callback(speaking)
    except Exception:
        logger.debug("on_speaking_changed(%s) callback raised.", speaking, exc_info=True)


class NullTextToSpeech:
    """No-op TextToSpeechPort fallback when TTS is disabled or unavailable."""

    @property
    def is_available(self) -> bool:
        return False

    @property
    def is_speaking(self) -> bool:
        return False

    def speak(
        self,
        text: str,
        *,
        language: str = "es",
        blocking: bool = False,
    ) -> bool:
        _ = (text, language, blocking)
        return False

    def stop(self) -> None:
        return None

    def configure(
        self,
        *,
        voice: str | None = None,
        enabled: bool | None = None,
    ) -> None:
        _ = (voice, enabled)
        return None

    def prewarm_phrases(self, phrases: Sequence[str]) -> int:
        _ = phrases
        return 0


class EdgeNeuralTTS:
    """Neural TTS adapter using ``edge-tts`` -> PyAV in-memory decode -> ``sounddevice``."""

    def __init__(
        self,
        *,
        voice: str = DEFAULT_TTS_VOICE,
        rate: str = DEFAULT_TTS_RATE,
        enabled: bool = True,
        synthesize_fn: SynthesizeFn | None = None,
        decode_fn: DecodeFn | None = None,
        play_fn: PlayFn | None = None,
        sd_loader: SoundDeviceLoader | None = None,
        on_speaking_changed: OnSpeakingChanged | None = None,
    ) -> None:
        self._voice: str = str(voice or DEFAULT_TTS_VOICE).strip() or DEFAULT_TTS_VOICE
        self._rate: str = str(rate or DEFAULT_TTS_RATE).strip() or DEFAULT_TTS_RATE
        self._enabled: bool = bool(enabled)
        self._synthesize_fn: SynthesizeFn | None = synthesize_fn
        self._decode_fn: DecodeFn | None = decode_fn
        self._play_fn: PlayFn | None = play_fn
        self._sd_loader: SoundDeviceLoader = sd_loader or _default_sounddevice_loader
        self._on_speaking_changed: OnSpeakingChanged | None = on_speaking_changed

        self._lock = threading.RLock()
        self._cancel_event = threading.Event()
        self._speaking: bool = False
        self._generation: int = 0
        self._thread: threading.Thread | None = None
        self._pcm_cache: dict[tuple[str, str], tuple[np.ndarray, int]] = {}

    @property
    def voice(self) -> str:
        with self._lock:
            return self._voice

    @property
    def rate(self) -> str:
        with self._lock:
            return self._rate

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._enabled

    @property
    def is_speaking(self) -> bool:
        with self._lock:
            return self._speaking

    @property
    def is_backend_available(self) -> bool:
        has_synth = self._synthesize_fn is not None or _is_module_available("edge_tts")
        has_decode = self._decode_fn is not None or _is_module_available("av")
        has_play = self._play_fn is not None or (self._load_sounddevice() is not None)
        return bool(has_synth and has_decode and has_play)

    @property
    def is_available(self) -> bool:
        with self._lock:
            if not self._enabled:
                return False
        return self.is_backend_available

    def _load_sounddevice(self) -> Any | None:
        try:
            return self._sd_loader()
        except Exception:
            logger.debug("sounddevice loader failed in EdgeNeuralTTS.", exc_info=True)
            return None

    def _set_speaking(self, speaking: bool) -> None:
        changed = False
        with self._lock:
            if self._speaking != speaking:
                self._speaking = speaking
                changed = True
        if changed:
            _fire_speaking_callback(self._on_speaking_changed, speaking)

    def configure(
        self,
        *,
        voice: str | None = None,
        enabled: bool | None = None,
    ) -> None:
        should_stop = False
        with self._lock:
            if voice is not None:
                cleaned = str(voice).strip()
                if cleaned:
                    self._voice = cleaned
            if enabled is not None:
                self._enabled = bool(enabled)
                if not self._enabled:
                    should_stop = True
        if should_stop:
            self.stop()

    def stop(self) -> None:
        with self._lock:
            self._generation += 1
            self._cancel_event.set()
        if self._play_fn is None:
            sd = self._load_sounddevice()
            if sd is not None:
                with contextlib.suppress(Exception):
                    sd.stop()
        self._set_speaking(False)

    def _play_samples(self, samples: np.ndarray, sample_rate: int) -> None:
        if self._play_fn is not None:
            self._play_fn(samples, sample_rate)
            return
        sd = self._load_sounddevice()
        if sd is None:
            raise RuntimeError("sounddevice is unavailable for TTS playback.")
        sd.play(samples, samplerate=sample_rate)
        sd.wait()

    def _synthesize_and_decode(self, text: str, voice: str, rate: str) -> tuple[np.ndarray, int]:
        if self._synthesize_fn is not None:
            mp3_bytes = self._synthesize_fn(text, voice)
        else:
            mp3_bytes = _default_edge_synthesize(text, voice, rate=rate)
        if not mp3_bytes:
            return np.empty(0, dtype=np.float32), 24_000
        decoder = self._decode_fn or decode_mp3_to_float32
        samples, sample_rate = decoder(mp3_bytes)
        return samples, int(sample_rate)

    def _cache_pcm(self, voice: str, text: str, samples: np.ndarray, sample_rate: int) -> None:
        if len(text) > TTS_CACHE_MAX_CHARS or samples.size == 0:
            return
        cache_key = (voice, text)
        with self._lock:
            if cache_key in self._pcm_cache:
                del self._pcm_cache[cache_key]
            self._pcm_cache[cache_key] = (samples, int(sample_rate))
            while len(self._pcm_cache) > TTS_CACHE_MAX_ENTRIES:
                oldest_key = next(iter(self._pcm_cache))
                del self._pcm_cache[oldest_key]

    def prewarm_phrases(self, phrases: Sequence[str]) -> int:
        """Synthesize and cache short phrases into RAM for instant (<10 ms) playback."""
        if not self.is_available:
            return 0
        with self._lock:
            voice = self._voice
            rate = self._rate

        warmed = 0
        for phrase in phrases:
            cleaned = str(phrase or "").strip()
            if not cleaned or len(cleaned) > TTS_CACHE_MAX_CHARS:
                continue
            with self._lock:
                if (voice, cleaned) in self._pcm_cache:
                    continue
            try:
                samples, sample_rate = self._synthesize_and_decode(cleaned, voice, rate)
                if samples.size > 0:
                    self._cache_pcm(voice, cleaned, samples, sample_rate)
                    warmed += 1
            except Exception as exc:  # noqa: BLE001
                logger.debug("EdgeNeuralTTS prewarm skipped for %r: %s", cleaned, exc)
        return warmed

    def _speak_generation(self, text: str, voice: str, rate: str, gen_id: int) -> bool:
        self._set_speaking(True)
        try:
            if self._cancel_event.is_set() or self._generation != gen_id:
                return False

            with self._lock:
                cached = self._pcm_cache.get((voice, text))

            if cached is not None:
                samples, sample_rate = cached
            else:
                samples, sample_rate = self._synthesize_and_decode(text, voice, rate)
                if samples.size == 0 or self._cancel_event.is_set() or self._generation != gen_id:
                    return False
                self._cache_pcm(voice, text, samples, sample_rate)

            if samples.size == 0 or self._cancel_event.is_set() or self._generation != gen_id:
                return False

            self._play_samples(samples, int(sample_rate))
            return not self._cancel_event.is_set() and self._generation == gen_id
        except Exception as exc:  # noqa: BLE001
            logger.warning("EdgeNeuralTTS speak failed: %s", exc)
            return False
        finally:
            with self._lock:
                is_current = self._generation == gen_id
            if is_current:
                self._set_speaking(False)

    def speak(
        self,
        text: str,
        *,
        language: str = "es",
        blocking: bool = False,
    ) -> bool:
        _ = language
        cleaned = str(text or "").strip()
        if not cleaned or not self.is_available:
            return False

        self.stop()
        with self._lock:
            if not self._enabled:
                return False
            self._cancel_event.clear()
            self._generation += 1
            gen_id = self._generation
            voice = self._voice
            rate = self._rate

        if blocking:
            return self._speak_generation(cleaned, voice, rate, gen_id)

        thread = threading.Thread(
            target=self._speak_generation,
            args=(cleaned, voice, rate, gen_id),
            name="NumbanaEdgeTTS",
            daemon=True,
        )
        with self._lock:
            self._thread = thread
        thread.start()
        return True


class WinSapiTTS:
    """Offline Windows SAPI TTS via PowerShell using safe env-var text passing."""

    def __init__(
        self,
        *,
        voice: str = "",
        enabled: bool = True,
        popen_factory: PopenFactory | None = None,
        on_speaking_changed: OnSpeakingChanged | None = None,
        timeout_s: float = DEFAULT_SAPI_TIMEOUT_S,
    ) -> None:
        self._voice: str = str(voice or "").strip()
        self._enabled: bool = bool(enabled)
        self._popen_factory: PopenFactory | None = popen_factory
        self._on_speaking_changed: OnSpeakingChanged | None = on_speaking_changed
        self._timeout_s: float = max(1.0, float(timeout_s))

        self._lock = threading.RLock()
        self._cancel_event = threading.Event()
        self._speaking: bool = False
        self._generation: int = 0
        self._active_proc: Any | None = None
        self._thread: threading.Thread | None = None

    @property
    def voice(self) -> str:
        with self._lock:
            return self._voice

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._enabled

    @property
    def is_speaking(self) -> bool:
        with self._lock:
            return self._speaking

    @property
    def is_backend_available(self) -> bool:
        return self._popen_factory is not None or sys.platform == "win32"

    @property
    def is_available(self) -> bool:
        with self._lock:
            if not self._enabled:
                return False
        return self.is_backend_available

    def _set_speaking(self, speaking: bool) -> None:
        changed = False
        with self._lock:
            if self._speaking != speaking:
                self._speaking = speaking
                changed = True
        if changed:
            _fire_speaking_callback(self._on_speaking_changed, speaking)

    def configure(
        self,
        *,
        voice: str | None = None,
        enabled: bool | None = None,
    ) -> None:
        should_stop = False
        with self._lock:
            if voice is not None:
                self._voice = str(voice).strip()
            if enabled is not None:
                self._enabled = bool(enabled)
                if not self._enabled:
                    should_stop = True
        if should_stop:
            self.stop()

    def stop(self) -> None:
        with self._lock:
            self._generation += 1
            self._cancel_event.set()
            proc = self._active_proc
            self._active_proc = None
        if proc is not None:
            with contextlib.suppress(Exception):
                if proc.poll() is None:
                    proc.terminate()
        self._set_speaking(False)

    def _build_process_spec(self, text: str, voice: str) -> tuple[list[str], dict[str, Any]]:
        cmd = [
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            _SAPI_POWERSHELL_SCRIPT,
        ]
        env = os.environ.copy()
        env[TTS_TEXT_ENV_VAR] = text
        env[TTS_VOICE_ENV_VAR] = voice

        kwargs: dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "env": env,
        }
        if sys.platform == "win32":
            create_no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            if create_no_window:
                kwargs["creationflags"] = create_no_window
        return cmd, kwargs

    def _speak_generation(self, text: str, voice: str, gen_id: int) -> bool:
        self._set_speaking(True)
        proc: Any | None = None
        try:
            if self._cancel_event.is_set() or self._generation != gen_id:
                return False

            cmd, kwargs = self._build_process_spec(text, voice)
            popen_fn = self._popen_factory or subprocess.Popen
            proc = popen_fn(cmd, **kwargs)
            with self._lock:
                if self._cancel_event.is_set() or self._generation != gen_id:
                    with contextlib.suppress(Exception):
                        proc.terminate()
                    return False
                self._active_proc = proc

            returncode = proc.wait(timeout=self._timeout_s)
            return (
                returncode == 0
                and not self._cancel_event.is_set()
                and self._generation == gen_id
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("WinSapiTTS speak failed: %s", exc)
            if proc is not None:
                with contextlib.suppress(Exception):
                    proc.terminate()
            return False
        finally:
            with self._lock:
                if self._active_proc is proc:
                    self._active_proc = None
                is_current = self._generation == gen_id
            if is_current:
                self._set_speaking(False)

    def speak(
        self,
        text: str,
        *,
        language: str = "es",
        blocking: bool = False,
    ) -> bool:
        _ = language
        cleaned = str(text or "").strip()
        if not cleaned or not self.is_available:
            return False

        self.stop()
        with self._lock:
            if not self._enabled:
                return False
            self._cancel_event.clear()
            self._generation += 1
            gen_id = self._generation
            voice = self._voice

        if blocking:
            return self._speak_generation(cleaned, voice, gen_id)

        thread = threading.Thread(
            target=self._speak_generation,
            args=(cleaned, voice, gen_id),
            name="NumbanaSapiTTS",
            daemon=True,
        )
        with self._lock:
            self._thread = thread
        thread.start()
        return True


class HybridTTS:
    """TTS orchestrator trying EdgeNeuralTTS first with seamless WinSapiTTS offline fallback."""

    def __init__(
        self,
        *,
        edge_tts: EdgeNeuralTTS | None = None,
        sapi_tts: WinSapiTTS | None = None,
        voice: str = DEFAULT_TTS_VOICE,
        enabled: bool = True,
        on_speaking_changed: OnSpeakingChanged | None = None,
    ) -> None:
        self._voice: str = str(voice or DEFAULT_TTS_VOICE).strip() or DEFAULT_TTS_VOICE
        self._enabled: bool = bool(enabled)
        self._on_speaking_changed: OnSpeakingChanged | None = on_speaking_changed
        self._edge: Any = edge_tts if edge_tts is not None else EdgeNeuralTTS(
            voice=self._voice,
            enabled=self._enabled,
        )
        self._sapi: Any = sapi_tts if sapi_tts is not None else WinSapiTTS(
            enabled=self._enabled,
        )

        self._lock = threading.RLock()
        self._cancel_event = threading.Event()
        self._speaking: bool = False
        self._generation: int = 0
        self._thread: threading.Thread | None = None

    @property
    def voice(self) -> str:
        with self._lock:
            return self._voice

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._enabled

    @property
    def is_speaking(self) -> bool:
        with self._lock:
            return self._speaking

    @property
    def is_backend_available(self) -> bool:
        edge_ok = (
            self._edge.is_backend_available
            if hasattr(self._edge, "is_backend_available")
            else self._edge.is_available
        )
        if edge_ok:
            return True
        sapi_ok = (
            self._sapi.is_backend_available
            if hasattr(self._sapi, "is_backend_available")
            else self._sapi.is_available
        )
        return bool(sapi_ok)

    @property
    def is_available(self) -> bool:
        with self._lock:
            if not self._enabled:
                return False
        return bool(self._edge.is_available or self._sapi.is_available)

    def _set_speaking(self, speaking: bool) -> None:
        changed = False
        with self._lock:
            if self._speaking != speaking:
                self._speaking = speaking
                changed = True
        if changed:
            _fire_speaking_callback(self._on_speaking_changed, speaking)

    def configure(
        self,
        *,
        voice: str | None = None,
        enabled: bool | None = None,
    ) -> None:
        should_stop = False
        with self._lock:
            if voice is not None:
                cleaned = str(voice).strip()
                if cleaned:
                    self._voice = cleaned
            if enabled is not None:
                self._enabled = bool(enabled)
                if not self._enabled:
                    should_stop = True

        if hasattr(self._edge, "configure"):
            self._edge.configure(voice=voice, enabled=enabled)
        if hasattr(self._sapi, "configure"):
            self._sapi.configure(enabled=enabled)
        if should_stop:
            self.stop()

    def stop(self) -> None:
        with self._lock:
            self._generation += 1
            self._cancel_event.set()
        with contextlib.suppress(Exception):
            self._edge.stop()
        with contextlib.suppress(Exception):
            self._sapi.stop()
        self._set_speaking(False)

    def prewarm_phrases(self, phrases: Sequence[str]) -> int:
        """Delegate short-phrase RAM pre-warming to the underlying neural TTS engine."""
        with self._lock:
            if not self._enabled:
                return 0
        prewarm_fn = getattr(self._edge, "prewarm_phrases", None)
        if callable(prewarm_fn):
            return int(prewarm_fn(phrases))
        return 0

    def _speak_generation(self, text: str, language: str, gen_id: int) -> bool:
        self._set_speaking(True)
        try:
            if self._cancel_event.is_set() or self._generation != gen_id:
                return False

            edge_ok = False
            if self._edge.is_available:
                try:
                    edge_ok = bool(self._edge.speak(text, language=language, blocking=True))
                except Exception as exc:  # noqa: BLE001
                    logger.warning("EdgeNeuralTTS failed (%s); falling back to WinSapiTTS.", exc)
                    edge_ok = False

            if edge_ok:
                return not self._cancel_event.is_set() and self._generation == gen_id

            if self._cancel_event.is_set() or self._generation != gen_id:
                return False

            if self._sapi.is_available:
                try:
                    sapi_ok = bool(self._sapi.speak(text, language=language, blocking=True))
                except Exception as exc:  # noqa: BLE001
                    logger.warning("WinSapiTTS fallback failed: %s", exc)
                    sapi_ok = False
                return sapi_ok and not self._cancel_event.is_set() and self._generation == gen_id

            return False
        finally:
            with self._lock:
                is_current = self._generation == gen_id
            if is_current:
                self._set_speaking(False)

    def speak(
        self,
        text: str,
        *,
        language: str = "es",
        blocking: bool = False,
    ) -> bool:
        cleaned = str(text or "").strip()
        if not cleaned or not self.is_available:
            return False

        self.stop()
        with self._lock:
            if not self._enabled:
                return False
            self._cancel_event.clear()
            self._generation += 1
            gen_id = self._generation

        if blocking:
            return self._speak_generation(cleaned, language, gen_id)

        thread = threading.Thread(
            target=self._speak_generation,
            args=(cleaned, language, gen_id),
            name="NumbanaHybridTTS",
            daemon=True,
        )
        with self._lock:
            self._thread = thread
        thread.start()
        return True


def create_tts_engine(
    voice: str = DEFAULT_TTS_VOICE,
    enabled: bool = True,
    on_speaking_changed: OnSpeakingChanged | None = None,
) -> HybridTTS | NullTextToSpeech:
    """Create a ``HybridTTS`` engine when any backend is available, else ``NullTextToSpeech``.

    Even when ``enabled=False``, returns a disabled ``HybridTTS`` whenever either
    ``EdgeNeuralTTS`` or ``WinSapiTTS`` is available on the host so Settings can
    hot-enable speech via ``configure(enabled=True)`` without restarting.
    """
    engine = HybridTTS(
        voice=voice,
        enabled=bool(enabled),
        on_speaking_changed=on_speaking_changed,
    )
    if engine.is_backend_available:
        return engine
    logger.info("TTS unavailable (no Edge TTS or Windows SAPI); falling back to NullTextToSpeech.")
    return NullTextToSpeech()

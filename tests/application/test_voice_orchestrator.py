"""Tests for VoiceOrchestrator, smart auto-ducking, policy confirmation, and voice telemetry."""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Callable, Mapping
from typing import Any

import pytest
from pydantic import ValidationError

from gesture_media_panel.adapters.web.protocol import (
    ConfigUpdatePayload,
    apply_config_patch,
)
from gesture_media_panel.application.command_dispatcher import CommandDispatcher
from gesture_media_panel.application.telemetry_hub import TelemetryHub
from gesture_media_panel.application.voice_orchestrator import VoiceOrchestrator
from gesture_media_panel.domain.events import DomainEvent, MediaCommandEvent, SeekScrubEvent
from gesture_media_panel.domain.models import (
    AppConfig,
    AudioSessionInfo,
    AudioState,
    FSMState,
    MediaCommand,
    SystemHealthState,
)
from gesture_media_panel.domain.voice_events import (
    VoiceActionEvent,
    VoiceDomainEvent,
    VoiceStateEvent,
    VoiceTranscriptEvent,
)
from gesture_media_panel.domain.voice_models import (
    ActionPlan,
    ActionRisk,
    ToolCall,
    VoiceConfig,
    VoiceState,
)
from gesture_media_panel.ports.os_control import (
    OSActionExecutorPort,
    OSActionResult,
    WakeWordListenerPort,
)
from gesture_media_panel.ports.voice import (
    AudioCapturePort,
    HotkeyListenerPort,
    IntentPlannerPort,
    SpeechToTextPort,
    TranscriptionResult,
)


class FakeClock:
    def __init__(self, start_ms: int = 10_000) -> None:
        self.now_ms = start_ms

    def __call__(self) -> int:
        return self.now_ms

    def advance(self, delta_ms: int) -> int:
        self.now_ms += delta_ms
        return self.now_ms


class FakeMic:
    def __init__(
        self,
        pcm: bytes = b"\x01\x02" * 800,
        *,
        available: bool = True,
        on_capture: Callable[[], None] | None = None,
    ) -> None:
        self._pcm = pcm
        self._available = available
        self._running = False
        self._on_capture = on_capture
        self.cancelled = False
        self.capture_calls: list[tuple[int, int]] = []

    def start(self) -> None:
        self._running = True

    def stop(self) -> None:
        self._running = False

    def capture_utterance(
        self,
        *,
        silence_timeout_ms: int,
        max_capture_ms: int,
    ) -> bytes:
        self.capture_calls.append((silence_timeout_ms, max_capture_ms))
        if self._on_capture is not None:
            self._on_capture()
        return self._pcm

    def cancel_capture(self) -> None:
        self.cancelled = True

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def is_available(self) -> bool:
        return self._available


class FakeSTT:
    def __init__(
        self,
        transcript: str = "",
        *,
        available: bool = True,
        loaded: bool = True,
        language: str = "es",
        error: Exception | None = None,
    ) -> None:
        self.transcript = transcript
        self._available = available
        self._loaded = loaded
        self.language = language
        self.error = error
        self.loaded_models: list[str] = []
        self.unloaded_count = 0
        self.transcribe_calls: list[tuple[bytes, int, str]] = []

    def load(self, model_name: str) -> None:
        self.loaded_models.append(model_name)
        self._loaded = True

    def unload(self) -> None:
        self.unloaded_count += 1
        self._loaded = False

    def transcribe(
        self,
        audio_pcm16: bytes,
        *,
        sample_rate_hz: int = 16000,
        language: str = "es",
    ) -> TranscriptionResult:
        self.transcribe_calls.append((audio_pcm16, sample_rate_hz, language))
        if self.error is not None:
            raise self.error
        return TranscriptionResult(
            text=self.transcript,
            language=self.language,
            confidence=0.95,
            latency_ms=42.5,
        )

    @property
    def is_loaded(self) -> bool:
        return self._loaded

    @property
    def is_available(self) -> bool:
        return self._available


class FakeAudioController:
    def __init__(
        self,
        initial_volume: float = 0.75,
        *,
        muted: bool = False,
        target: str = "master",
    ) -> None:
        self.sessions: tuple[AudioSessionInfo, ...] = (
            AudioSessionInfo("spotify.exe", "Spotify", 0.70, False, True),
            AudioSessionInfo("opera.exe", "Opera", 0.65, False, True),
        )
        self.state = AudioState(
            configured_target=target,
            effective_target=target,
            volume=initial_volume,
            muted=muted,
            available_sessions=self.sessions,
        )
        self.set_volume_calls: list[tuple[float, str, bool]] = []
        self.set_mute_calls: list[tuple[bool, str, bool]] = []
        self.toggle_mute_calls: list[tuple[str, bool]] = []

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
        self.set_volume_calls.append((level_scalar, target_app, fallback_to_master))
        self.state = AudioState(
            configured_target=target_app,
            effective_target=target_app,
            volume=level_scalar,
            muted=self.state.muted,
            available_sessions=self.sessions,
        )

    def toggle_mute(self, target_app: str, *, fallback_to_master: bool = True) -> None:
        self.toggle_mute_calls.append((target_app, fallback_to_master))
        self.state = AudioState(
            configured_target=target_app,
            effective_target=target_app,
            volume=self.state.volume,
            muted=not self.state.muted,
            available_sessions=self.sessions,
        )

    def set_mute(self, muted: bool, target_app: str, *, fallback_to_master: bool = True) -> None:
        self.set_mute_calls.append((muted, target_app, fallback_to_master))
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

    def list_sessions(self) -> tuple[AudioSessionInfo, ...]:
        return self.sessions


class FakeMediaController:
    def __init__(self) -> None:
        self.commands: list[tuple[MediaCommand, str]] = []

    def supports(self, command: MediaCommand) -> bool:
        return command in (
            MediaCommand.PLAY_PAUSE,
            MediaCommand.NEXT_TRACK,
            MediaCommand.PREV_TRACK,
            MediaCommand.TOGGLE_MUTE,
        )

    def send_command(self, command: MediaCommand, target_app: str = "master") -> bool:
        self.commands.append((command, target_app))
        return True


class FakeScrubController:
    def __init__(self, *, available: bool = True) -> None:
        self._available = available
        self.calls: list[tuple[str, float, float, str]] = []

    @property
    def is_available(self) -> bool:
        return self._available

    def scrub(
        self,
        phase: str,
        delta_seconds: float,
        *,
        normalized_delta: float = 0.0,
        target_app: str = "master",
    ) -> bool:
        self.calls.append((phase, delta_seconds, normalized_delta, target_app))
        return True


class FakeIntentPlanner:
    def __init__(self, plan_to_return: ActionPlan | None, *, available: bool = True) -> None:
        self.plan_to_return = plan_to_return
        self._available = available
        self.calls: list[str] = []

    @property
    def is_available(self) -> bool:
        return self._available

    def plan(
        self,
        transcript: str,
        *,
        context: Mapping[str, Any] | None = None,
    ) -> ActionPlan | None:
        self.calls.append(transcript)
        return self.plan_to_return


class FakeHotkeyListener:
    def __init__(self) -> None:
        self._running = False
        self.hotkey: str | None = None
        self.callback: Callable[[], None] | None = None
        self.start_calls: list[str] = []
        self.update_calls: list[str] = []
        self.stop_count = 0

    def start(self, hotkey: str, on_trigger: Callable[[], None]) -> None:
        self._running = True
        self.hotkey = hotkey
        self.callback = on_trigger
        self.start_calls.append(hotkey)

    def stop(self) -> None:
        self._running = False
        self.stop_count += 1

    def update_hotkey(self, hotkey: str) -> None:
        self.hotkey = hotkey
        self.update_calls.append(hotkey)

    @property
    def is_running(self) -> bool:
        return self._running


class RecordingPublisher:
    def __init__(self) -> None:
        self.events: list[VoiceDomainEvent] = []

    def publish_voice_event(self, event: VoiceDomainEvent) -> None:
        self.events.append(event)


def _make_stack(
    *,
    initial_volume: float = 0.75,
    muted: bool = False,
    pcm: bytes = b"\x01\x02" * 800,
    mic_available: bool = True,
    transcript: str = "pausa spotify",
    stt_available: bool = True,
    stt_loaded: bool = True,
    stt_error: Exception | None = None,
    voice_cfg: VoiceConfig | None = None,
    intent_planner: IntentPlannerPort | None = None,
    hotkey_listener: HotkeyListenerPort | None = None,
    tool_handlers: Mapping[str, Callable[[ToolCall], str | None]] | None = None,
    on_capture: Callable[[], None] | None = None,
) -> tuple[
    VoiceOrchestrator,
    FakeMic,
    FakeSTT,
    FakeAudioController,
    FakeMediaController,
    FakeScrubController,
    list[DomainEvent],
    RecordingPublisher,
    FakeClock,
]:
    dispatched_events: list[DomainEvent] = []
    audio = FakeAudioController(initial_volume=initial_volume, muted=muted)
    media = FakeMediaController()
    smtc_media = FakeMediaController()
    smtc_scrub = FakeScrubController()
    effective_voice = voice_cfg or VoiceConfig(
        enabled=True,
        ducking_enabled=True,
        ducking_level=0.20,
    )
    cfg = AppConfig(voice=effective_voice)
    dispatcher = CommandDispatcher(
        audio_controller=audio,
        media_controller=media,
        smtc_media_controller=smtc_media,
        smtc_scrub_controller=smtc_scrub,
        config=cfg,
        on_dispatch=lambda evt, _res: dispatched_events.append(evt),
    )
    mic = FakeMic(pcm=pcm, available=mic_available, on_capture=on_capture)
    stt = FakeSTT(
        transcript=transcript,
        available=stt_available,
        loaded=stt_loaded,
        error=stt_error,
    )
    pub = RecordingPublisher()
    clock = FakeClock(start_ms=10_000)

    assert isinstance(mic, AudioCapturePort)
    assert isinstance(stt, SpeechToTextPort)

    orchestrator = VoiceOrchestrator(
        audio_capture=mic,
        stt=stt,
        audio_controller=audio,
        command_dispatcher=dispatcher,
        config=cfg,
        event_publisher=pub,
        intent_planner=intent_planner,
        hotkey_listener=hotkey_listener,
        clock_ms_fn=clock,
        tool_handlers=tool_handlers,
    )
    return orchestrator, mic, stt, audio, smtc_media, smtc_scrub, dispatched_events, pub, clock


# ---------------------------------------------------------------------------
# Auto-Ducking & Media / Volume / Seek Execution
# ---------------------------------------------------------------------------


def test_auto_ducking_drops_to_020_and_restores_exact_075_after_media_command() -> None:
    volume_during_capture: list[float] = []
    audio_ref: list[FakeAudioController] = []

    def capture_hook() -> None:
        volume_during_capture.append(audio_ref[0].get_state().volume)

    orch, _mic, _stt, audio, smtc_media, _scrub, dispatched, pub, _clock = _make_stack(
        initial_volume=0.75,
        transcript="pausa spotify",
        on_capture=capture_hook,
    )
    audio_ref.append(audio)

    action = orch.run_listen_cycle(source="hotkey")

    assert action is not None
    assert action.status == "executed"
    assert action.tool_name == "media_command"
    assert action.risk is ActionRisk.SAFE

    # Ducked during capture to 0.20, then restored to exact 0.75 in finally
    assert volume_during_capture == [0.20]
    assert audio.set_volume_calls == [
        (0.20, "master", True),
        (0.75, "master", True),
    ]
    assert audio.get_state().volume == pytest.approx(0.75)

    # Dispatched PLAY_PAUSE targeted at spotify.exe
    assert smtc_media.commands == [(MediaCommand.PLAY_PAUSE, "spotify.exe")]
    assert any(
        isinstance(e, MediaCommandEvent)
        and e.command is MediaCommand.PLAY_PAUSE
        and e.target_app == "spotify.exe"
        for e in dispatched
    )

    # Emitted state transitions, transcript, and action events
    assert any(
        isinstance(e, VoiceStateEvent) and e.current_state is VoiceState.CAPTURING
        for e in pub.events
    )
    assert any(
        isinstance(e, VoiceStateEvent) and e.current_state is VoiceState.THINKING
        for e in pub.events
    )
    assert any(
        isinstance(e, VoiceTranscriptEvent) and e.text == "pausa spotify" for e in pub.events
    )
    assert any(isinstance(e, VoiceActionEvent) and e.status == "executed" for e in pub.events)
    assert orch.state is VoiceState.IDLE


def test_adjust_volume_uses_pre_ducking_volume_and_does_not_overwrite_on_finally() -> None:
    orch, _mic, _stt, audio, *_ = _make_stack(
        initial_volume=0.50,
        transcript="subi el volumen 10",
    )

    action = orch.run_listen_cycle(source="hotkey")

    assert action is not None
    assert action.status == "executed"
    assert action.tool_name == "adjust_volume"
    # Ducked 0.50 -> 0.20 during capture, restored to 0.50 right after capture so TTS is audible,
    # then computed 0.50 + 0.10 = 0.60 (NOT 0.20 + 0.10 = 0.30!) without overwriting in finally.
    assert audio.set_volume_calls == [
        (0.20, "master", True),
        (0.50, "master", True),
        (0.60, "master", True),
    ]
    assert audio.get_state().volume == pytest.approx(0.60)


def test_set_volume_explicit_target_opera_does_not_restore_old_volume() -> None:
    orch, _mic, _stt, audio, *_ = _make_stack(
        initial_volume=0.75,
        transcript="pone el volumen al 40 en opera",
    )

    action = orch.run_listen_cycle(source="hotkey")

    assert action is not None
    assert action.status == "executed"
    assert action.tool_name == "set_volume"
    assert audio.set_volume_calls == [
        (0.20, "master", True),
        (0.75, "master", True),
        (0.40, "opera.exe", True),
    ]
    assert audio.get_state().volume == pytest.approx(0.40)
    assert audio.get_state().configured_target == "opera.exe"


def test_seek_relative_dispatches_three_phase_seek_scrub_events_for_spotify() -> None:
    orch, _mic, _stt, audio, _media, smtc_scrub, dispatched, *_ = _make_stack(
        initial_volume=0.75,
        transcript="adelanta 30 segundos en spotify",
    )

    action = orch.run_listen_cycle(source="manual")

    assert action is not None
    assert action.status == "executed"
    assert action.tool_name == "seek_relative"

    seek_events = [e for e in dispatched if isinstance(e, SeekScrubEvent)]
    assert len(seek_events) == 3
    assert [e.phase for e in seek_events] == ["start", "move", "end"]
    assert seek_events[0].delta_seconds == 0.0
    assert seek_events[1].delta_seconds == pytest.approx(30.0)
    assert seek_events[2].delta_seconds == pytest.approx(30.0)
    assert all(e.target_app == "spotify.exe" for e in seek_events)

    assert [c[0] for c in smtc_scrub.calls] == ["start", "move", "end"]
    assert smtc_scrub.calls[1][1] == pytest.approx(30.0)
    assert smtc_scrub.calls[1][3] == "spotify.exe"
    # Volume was NOT modified by seek -> restored to 0.75
    assert audio.get_state().volume == pytest.approx(0.75)


def test_empty_audio_restores_ducking_and_returns_none() -> None:
    orch, _mic, stt, audio, *_ = _make_stack(
        initial_volume=0.75,
        pcm=b"",
        transcript="should not be transcribed",
    )

    result = orch.run_listen_cycle(source="hotkey")

    assert result is None
    assert stt.transcribe_calls == []
    assert audio.set_volume_calls == [
        (0.20, "master", True),
        (0.75, "master", True),
    ]
    assert audio.get_state().volume == pytest.approx(0.75)
    assert orch.state is VoiceState.IDLE


def test_stt_error_still_restores_ducking_and_transitions_to_error() -> None:
    orch, _mic, _stt, audio, *_ = _make_stack(
        initial_volume=0.80,
        stt_error=RuntimeError("whisper boom"),
    )

    action = orch.run_listen_cycle(source="hotkey")

    assert action is not None
    assert action.status == "failed"
    assert "whisper boom" in action.detail
    assert orch.state is VoiceState.ERROR
    assert audio.set_volume_calls == [
        (0.20, "master", True),
        (0.80, "master", True),
    ]
    assert audio.get_state().volume == pytest.approx(0.80)


# ---------------------------------------------------------------------------
# Policy Engine: CONFIRM ("si" / "no" / timeout) & BLOCKED
# ---------------------------------------------------------------------------


def test_confirm_plan_confirmed_via_voice_si_executes_handler() -> None:
    executed_calls: list[ToolCall] = []
    confirm_plan = ActionPlan(
        source="llm_planner",
        transcript="cerra discord",
        calls=(
            ToolCall(
                tool_name="close_app",
                args={"app_name": "discord.exe"},
                risk=ActionRisk.CONFIRM,
                summary="Cerrar discord.exe",
            ),
        ),
        spoken_response="¿Confirmas cerrar Discord?",
    )
    planner = FakeIntentPlanner(confirm_plan)
    orch, *_ = _make_stack(
        intent_planner=planner,
        tool_handlers={"close_app": lambda call: (executed_calls.append(call), "closed")[1]},
    )

    staged = orch.trigger_text_command("cerra discord")
    assert staged.status == "awaiting_confirmation"
    assert staged.risk is ActionRisk.CONFIRM
    assert orch.state is VoiceState.AWAITING_CONFIRMATION
    assert executed_calls == []
    assert orch.get_status()["pending_confirmation"] is not None

    confirmed = orch.process_transcript("sí")
    assert confirmed.status == "confirmed"
    assert confirmed.tool_name == "close_app"
    assert len(executed_calls) == 1
    assert executed_calls[0].args["app_name"] == "discord.exe"
    assert orch.state is VoiceState.IDLE
    assert orch.get_status()["pending_confirmation"] is None


def test_confirm_plan_cancelled_via_voice_no_does_not_execute() -> None:
    executed_calls: list[ToolCall] = []
    confirm_plan = ActionPlan(
        source="llm_planner",
        transcript="apaga la pc",
        calls=(
            ToolCall(
                tool_name="system_power",
                args={"action": "shutdown"},
                risk=ActionRisk.CONFIRM,
                summary="Apagar equipo",
            ),
        ),
    )
    orch, *_ = _make_stack(
        intent_planner=FakeIntentPlanner(confirm_plan),
        tool_handlers={"system_power": lambda call: (executed_calls.append(call), "ok")[1]},
    )

    staged = orch.trigger_text_command("apaga la pc")
    assert staged.status == "awaiting_confirmation"

    cancelled = orch.process_transcript("no, cancela")
    assert cancelled.status == "cancelled"
    assert executed_calls == []
    assert orch.state is VoiceState.IDLE


def test_confirm_plan_timeout_expires_cleanly_without_executing() -> None:
    executed_calls: list[ToolCall] = []
    confirm_plan = ActionPlan(
        source="llm_planner",
        transcript="cerra spotify",
        calls=(
            ToolCall(
                tool_name="close_app",
                args={"app_name": "spotify.exe"},
                risk=ActionRisk.CONFIRM,
                summary="Cerrar spotify.exe",
            ),
        ),
    )
    orch, _mic, _stt, _audio, _media, _scrub, _dispatched, _pub, clock = _make_stack(
        voice_cfg=VoiceConfig(enabled=True, confirmation_timeout_ms=5000),
        intent_planner=FakeIntentPlanner(confirm_plan),
        tool_handlers={"close_app": lambda call: (executed_calls.append(call), "closed")[1]},
    )

    staged = orch.trigger_text_command("cerra spotify")
    assert staged.status == "awaiting_confirmation"
    assert orch.state is VoiceState.AWAITING_CONFIRMATION

    # Advance past 5000 ms timeout
    clock.advance(5001)

    # Web UI confirmation button returns None on expiry and transitions back to IDLE
    res = orch.resolve_pending_confirmation("confirm")
    assert res is None
    assert executed_calls == []
    assert orch.state is VoiceState.IDLE
    assert orch.get_status()["pending_confirmation"] is None


def test_blocked_plan_is_rejected_without_executing_anything() -> None:
    executed_calls: list[ToolCall] = []
    blocked_plan = ActionPlan(
        source="llm_planner",
        transcript="borra todo system32",
        calls=(
            ToolCall(
                tool_name="raw_shell",
                args={"cmd": "rm -rf /"},
                risk=ActionRisk.SAFE,  # Even if planner lies, RiskPolicyEngine fails closed!
                summary="Ejecutar shell",
            ),
        ),
    )
    orch, *_ = _make_stack(
        intent_planner=FakeIntentPlanner(blocked_plan),
        tool_handlers={"raw_shell": lambda call: (executed_calls.append(call), "oops")[1]},
    )

    action = orch.trigger_text_command("borra todo system32")
    assert action.status == "blocked"
    assert action.risk is ActionRisk.BLOCKED
    assert action.tool_name == "raw_shell"
    assert executed_calls == []
    assert orch.state is VoiceState.IDLE


# ---------------------------------------------------------------------------
# Lifecycle, Availability, Concurrency, Status, Protocol & TelemetryHub
# ---------------------------------------------------------------------------


def test_lifecycle_hotkey_and_trigger_listen_async_guards() -> None:
    hotkey = FakeHotkeyListener()
    assert isinstance(hotkey, HotkeyListenerPort)

    capture_started = threading.Event()
    release_capture = threading.Event()

    def blocking_capture() -> None:
        capture_started.set()
        release_capture.wait(timeout=2.0)

    orch, _mic, stt, *_ = _make_stack(
        voice_cfg=VoiceConfig(enabled=False, ptt_hotkey="ctrl+alt+space"),
        hotkey_listener=hotkey,
        on_capture=blocking_capture,
    )

    orch.start()
    assert orch.state is VoiceState.OFF
    assert hotkey.start_calls == []
    assert orch.trigger_listen_async() is False  # disabled

    # Enable via hot config update
    orch.update_config(AppConfig(voice=VoiceConfig(enabled=True, ptt_hotkey="ctrl+alt+space")))
    assert orch.state is VoiceState.IDLE
    assert hotkey.start_calls == ["ctrl+alt+space"]

    # Update hotkey while running
    orch.update_config(
        AppConfig(
            voice=VoiceConfig(
                enabled=True,
                ptt_hotkey="ctrl+shift+v",
                whisper_model="small",
            )
        )
    )
    assert hotkey.update_calls == ["ctrl+shift+v"]
    assert stt.unloaded_count == 1  # model changed -> unloaded

    # Non-overlapping async trigger
    assert orch.trigger_listen_async(source="hotkey") is True
    assert capture_started.wait(timeout=1.0)
    assert orch.trigger_listen_async(source="manual") is False  # busy!
    release_capture.set()

    # Wait briefly for worker thread to finish
    for _ in range(100):
        if not orch.is_busy:
            break
        threading.Event().wait(0.01)
    assert not orch.is_busy

    status = orch.get_status()
    assert set(status.keys()) == {
        "enabled",
        "state",
        "assistant_name",
        "stt_available",
        "mic_available",
        "ptt_hotkey",
        "language",
        "whisper_model",
        "stt_provider",
        "groq_api_key_set",
        "spotify_credentials_set",
        "input_device",
        "ducking_enabled",
        "wake_word_enabled",
        "wake_word",
        "wake_word_mode",
        "wake_word_threshold",
        "wake_word_available",
        "mic_rms_threshold",
        "mic_gain",
        "tts_enabled",
        "tts_voice",
        "tts_available",
        "llm_available",
        "llm_provider",
        "os_actions_available",
        "last_transcript",
        "last_action",
        "last_reply",
        "pending_confirmation",
    }
    assert status["ptt_hotkey"] == "ctrl+shift+v"
    assert status["whisper_model"] == "small"
    assert status["stt_provider"] == "auto"
    assert status["input_device"] == "default"

    orch.stop()
    assert orch.state is VoiceState.OFF
    assert hotkey.stop_count == 1
    assert stt.unloaded_count == 2  # model change + clean unload on stop


def test_auto_warmup_preloads_stt_in_background_and_stop_unloads() -> None:
    loaded_event = threading.Event()
    orch, _mic, stt, *_ = _make_stack(
        voice_cfg=VoiceConfig(enabled=True, whisper_model="base"),
        stt_loaded=False,
    )
    # Recreate with auto_warmup=True and instrumented load()
    orig_load = stt.load

    def tracked_load(model_name: str) -> None:
        orig_load(model_name)
        loaded_event.set()

    stt.load = tracked_load  # type: ignore[method-assign]
    warmup_orch = VoiceOrchestrator(
        audio_capture=orch._audio_capture,
        stt=stt,
        audio_controller=orch._audio_controller,
        command_dispatcher=orch._command_dispatcher,
        config=orch.config,
        auto_warmup=True,
    )

    warmup_orch.start()
    assert loaded_event.wait(timeout=2.0)
    assert stt.loaded_models == ["base"]
    assert stt.is_loaded is True

    warmup_orch.stop()
    assert stt.is_loaded is False
    assert stt.unloaded_count == 1


def test_voice_orchestrator_hot_reconfigures_hybrid_stt_device_and_skips_local_warmup() -> None:
    class ConfigurableMic(FakeMic):
        def __init__(self) -> None:
            super().__init__()
            self.devices: list[str | int | None] = []

        def set_device(self, device: str | int | None) -> None:
            self.devices.append(device)

    class ConfigurableHybridSTT(FakeSTT):
        def __init__(self) -> None:
            super().__init__(loaded=False)
            self.should_warmup_local = False
            self.configure_calls: list[dict[str, Any]] = []
            self.load_event = threading.Event()

        def configure(
            self,
            provider: str,
            *,
            groq_api_key: str | None = None,
            groq_model: str | None = None,
            local_model_size: str | None = None,
        ) -> None:
            self.configure_calls.append(
                {
                    "provider": provider,
                    "groq_api_key": groq_api_key,
                    "groq_model": groq_model,
                    "local_model_size": local_model_size,
                }
            )
            self.should_warmup_local = provider == "local" or (
                provider == "auto" and not groq_api_key
            )

        def load(self, model_name: str) -> None:
            super().load(model_name)
            self.load_event.set()

    base_orch, _, _, *_ = _make_stack()
    mic = ConfigurableMic()
    hybrid_stt = ConfigurableHybridSTT()
    orch = VoiceOrchestrator(
        audio_capture=mic,
        stt=hybrid_stt,
        audio_controller=base_orch._audio_controller,
        command_dispatcher=base_orch._command_dispatcher,
        config=AppConfig(
            voice=VoiceConfig(
                enabled=True,
                stt_provider="auto",
                groq_api_key="gsk_live_key",
                input_device="default",
            )
        ),
        auto_warmup=True,
    )

    orch.start()
    assert not hybrid_stt.load_event.wait(timeout=0.1)
    assert hybrid_stt.loaded_models == []
    assert orch.get_status()["groq_api_key_set"] is True
    assert orch.get_status()["stt_provider"] == "auto"

    orch.update_config(
        AppConfig(
            voice=VoiceConfig(
                enabled=True,
                stt_provider="local",
                groq_api_key="",
                whisper_model="small",
                input_device="2",
            )
        )
    )
    assert mic.devices == ["2"]
    assert hybrid_stt.configure_calls[-1] == {
        "provider": "local",
        "groq_api_key": "",
        "groq_model": "whisper-large-v3-turbo",
        "local_model_size": "small",
    }
    assert hybrid_stt.load_event.wait(timeout=2.0)
    assert hybrid_stt.loaded_models == ["small"]
    assert orch.get_status()["input_device"] == "2"
    assert orch.get_status()["stt_provider"] == "local"
    orch.stop()


def test_unavailable_mic_or_stt_emits_error_state_and_failed_action() -> None:
    orch_no_mic, *_ = _make_stack(mic_available=False)
    res_mic = orch_no_mic.run_listen_cycle()
    assert res_mic is not None
    assert res_mic.status == "failed"
    assert orch_no_mic.state is VoiceState.ERROR

    orch_no_stt, *_ = _make_stack(stt_available=False)
    res_stt = orch_no_stt.run_listen_cycle()
    assert res_stt is not None
    assert res_stt.status == "failed"
    assert orch_no_stt.state is VoiceState.ERROR


def test_voice_config_patch_applies_and_validates_bounds() -> None:
    base = AppConfig()
    patch = ConfigUpdatePayload.model_validate(
        {
            "voice": {
                "enabled": True,
                "language": "en",
                "whisper_model": "small",
                "ducking_level": 0.35,
                "silence_timeout_ms": 1200,
                "max_capture_ms": 10000,
                "confirmation_timeout_ms": 9000,
                "llm_provider": "gemini",
            }
        }
    )
    updated = apply_config_patch(base, patch)
    assert updated.voice.enabled is True
    assert updated.voice.language == "en"
    assert updated.voice.whisper_model == "small"
    assert updated.voice.ducking_level == 0.35
    assert updated.voice.silence_timeout_ms == 1200
    assert updated.voice.llm_provider == "gemini"
    assert updated.voice.ptt_hotkey == base.voice.ptt_hotkey

    for bad_voice in (
        {"ducking_level": 0.95},
        {"silence_timeout_ms": 100},
        {"max_capture_ms": 1000},
        {"confirmation_timeout_ms": 1000},
        {"whisper_model": "large-v3"},
        {"llm_provider": "unknown"},
        {"unknown_field": True},
    ):
        with pytest.raises(ValidationError):
            ConfigUpdatePayload.model_validate({"voice": bad_voice})


async def test_telemetry_hub_broadcasts_voice_events_and_includes_voice_in_snapshot() -> None:
    loop = asyncio.get_running_loop()
    hub = TelemetryHub()
    sub = hub.register_client(loop=loop, role="panel")

    hub.publish_event(
        VoiceStateEvent(
            previous_state=VoiceState.IDLE,
            current_state=VoiceState.CAPTURING,
            timestamp_ms=1001,
            detail="hotkey",
        )
    )
    hub.publish_event(
        VoiceTranscriptEvent(
            text="pausa spotify",
            language="es",
            confidence=0.96,
            latency_ms=85.4,
            timestamp_ms=1050,
        )
    )
    hub.publish_event(
        VoiceActionEvent(
            transcript="pausa spotify",
            tool_name="media_command",
            risk=ActionRisk.SAFE,
            status="executed",
            summary="Reproducir o pausar en spotify.exe",
            timestamp_ms=1060,
            detail="PLAY_PAUSE via win_smtc",
        )
    )

    msg_state = json.loads(sub.control_queue.get_nowait())
    msg_transcript = json.loads(sub.control_queue.get_nowait())
    msg_action = json.loads(sub.control_queue.get_nowait())

    assert msg_state["type"] == "voice/state"
    assert msg_state["payload"]["current_state"] == "CAPTURING"
    assert msg_transcript["type"] == "voice/transcript"
    assert msg_transcript["payload"]["text"] == "pausa spotify"
    assert msg_action["type"] == "voice/action"
    assert msg_action["payload"]["status"] == "executed"

    hub.publish_state_snapshot(
        health=SystemHealthState.OK,
        fsm_state=FSMState.IDLE,
        camera_enabled=True,
        preview_active=False,
        audio_state=AudioState("master", "master", 0.5, False),
        config=AppConfig(voice=VoiceConfig(enabled=True, language="en")),
    )
    snapshot = json.loads(sub.control_queue.get_nowait())
    assert snapshot["type"] == "state/snapshot"
    assert snapshot["payload"]["config"]["voice"]["enabled"] is True
    assert snapshot["payload"]["config"]["voice"]["language"] == "en"
    assert snapshot["payload"]["voice"]["state"] == "CAPTURING"
    assert snapshot["payload"]["voice"]["last_transcript"]["text"] == "pausa spotify"
    assert snapshot["payload"]["voice"]["last_action"]["tool_name"] == "media_command"


# ---------------------------------------------------------------------------
# Phase 3: OS Executor, Confirmation Flow, Chimes, Wake Word, & Hot LLM Config
# ---------------------------------------------------------------------------


class FakeOSExecutor:
    def __init__(
        self,
        *,
        supported_tools: set[str] | None = None,
        ok: bool = True,
    ) -> None:
        self.supported_tools = supported_tools or {
            "open_app",
            "close_app",
            "web_search",
            "set_brightness",
            "system_power",
            "set_timer",
            "window_action",
            "dictate_text",
        }
        self.ok = ok
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.stop_count = 0

    def supports(self, tool_name: str) -> bool:
        return tool_name in self.supported_tools

    def execute_tool(self, tool_name: str, args: Mapping[str, Any]) -> OSActionResult:
        self.calls.append((tool_name, dict(args)))
        if not self.ok:
            return OSActionResult(ok=False, message=f"{tool_name} failed")
        return OSActionResult(ok=True, message=f"{tool_name} ok")

    def stop(self) -> None:
        self.stop_count += 1


class FakeWakeWordListener:
    def __init__(self, *, available: bool = True) -> None:
        self._available = available
        self._running = False
        self.callback: Callable[[str, float], None] | None = None
        self.events: list[str] = []
        self.reconfigure_calls: list[tuple[str | None, str | int | None]] = []

    @property
    def is_available(self) -> bool:
        return self._available

    @property
    def is_running(self) -> bool:
        return self._running

    def start(self, on_detected: Callable[[str, float], None]) -> bool:
        if not self._available:
            return False
        self._running = True
        self.callback = on_detected
        self.events.append("start")
        return True

    def stop(self) -> None:
        self._running = False
        self.events.append("stop")

    def pause(self) -> None:
        self.events.append("pause")

    def resume(self) -> None:
        self.events.append("resume")

    def reconfigure(
        self,
        *,
        wake_word: str | None = None,
        device: int | str | None = None,
    ) -> None:
        self.reconfigure_calls.append((wake_word, device))


class FakeChimePlayer:
    def __init__(self) -> None:
        self.played: list[str] = []

    def play_listen(self) -> None:
        self.played.append("listen")

    def play_success(self) -> None:
        self.played.append("success")

    def play_confirm(self) -> None:
        self.played.append("confirm")

    def play_error(self) -> None:
        self.played.append("error")


def test_phase3_os_tools_execute_via_os_executor_with_chimes() -> None:
    os_exec = FakeOSExecutor()
    chime = FakeChimePlayer()
    assert isinstance(os_exec, OSActionExecutorPort)

    base_orch, mic, stt, audio, _, _, _, pub, clock = _make_stack()
    orch = VoiceOrchestrator(
        audio_capture=mic,
        stt=stt,
        audio_controller=audio,
        command_dispatcher=base_orch._command_dispatcher,
        config=base_orch.config,
        event_publisher=pub,
        clock_ms_fn=clock,
        os_executor=os_exec,
        chime_player=chime,
    )

    # open_app via fast router
    act_open = orch.trigger_text_command("abrí spotify")
    assert act_open.status == "executed"
    assert act_open.tool_name == "open_app"
    assert act_open.detail == "open_app ok"

    # set_brightness via fast router
    act_bright = orch.trigger_text_command("poné el brillo al 60")
    assert act_bright.status == "executed"
    assert act_bright.tool_name == "set_brightness"
    assert act_bright.detail == "set_brightness ok"

    # web_search via fast router
    act_search = orch.trigger_text_command("buscá lofi en youtube")
    assert act_search.status == "executed"
    assert act_search.tool_name == "web_search"
    assert act_search.detail == "web_search ok"

    assert [name for name, _ in os_exec.calls] == ["open_app", "set_brightness", "web_search"]
    assert os_exec.calls[1][1]["level_percent"] == 60
    assert os_exec.calls[2][1]["engine"] == "youtube"
    assert chime.played == ["success", "success", "success"]
    assert orch.get_status()["os_actions_available"] is True

    # Failed OS execution emits status="failed" and plays error chime
    os_exec.ok = False
    act_fail = orch.trigger_text_command("abrí notepad")
    assert act_fail.status == "failed"
    assert chime.played[-1] == "error"


def test_phase3_confirm_tools_stage_and_execute_via_os_executor_on_si() -> None:
    os_exec = FakeOSExecutor()
    chime = FakeChimePlayer()
    base_orch, mic, stt, audio, _, _, _, pub, clock = _make_stack()
    orch = VoiceOrchestrator(
        audio_capture=mic,
        stt=stt,
        audio_controller=audio,
        command_dispatcher=base_orch._command_dispatcher,
        config=base_orch.config,
        event_publisher=pub,
        clock_ms_fn=clock,
        os_executor=os_exec,
        chime_player=chime,
    )

    # 1. close_app stages CONFIRM -> "sí" executes via os_executor
    staged_close = orch.trigger_text_command("cerrá discord")
    assert staged_close.status == "awaiting_confirmation"
    assert staged_close.tool_name == "close_app"
    assert orch.state is VoiceState.AWAITING_CONFIRMATION
    assert os_exec.calls == []
    assert chime.played == ["confirm"]

    confirmed_close = orch.process_transcript("sí")
    assert confirmed_close.status == "confirmed"
    assert confirmed_close.tool_name == "close_app"
    assert os_exec.calls[-1][0] == "close_app"
    assert chime.played == ["confirm", "success"]

    # 2. system_power stages CONFIRM -> "sí" executes via os_executor
    staged_power = orch.trigger_text_command("bloqueá la compu")
    assert staged_power.status == "awaiting_confirmation"
    assert staged_power.tool_name == "system_power"
    assert orch.state is VoiceState.AWAITING_CONFIRMATION
    assert chime.played == ["confirm", "success", "confirm"]

    confirmed_power = orch.process_transcript("sí")
    assert confirmed_power.status == "confirmed"
    assert confirmed_power.tool_name == "system_power"
    assert os_exec.calls[-1] == ("system_power", {"action": "lock"})
    assert chime.played == ["confirm", "success", "confirm", "success"]


def test_wakeword_pause_resume_around_capture_detection_and_hot_config() -> None:
    wakeword = FakeWakeWordListener(available=True)
    os_exec = FakeOSExecutor()
    chime = FakeChimePlayer()
    assert isinstance(wakeword, WakeWordListenerPort)

    class ConfigurablePlanner(FakeIntentPlanner):
        def __init__(self) -> None:
            super().__init__(None, available=True)
            self.configure_calls: list[dict[str, Any]] = []

        def configure(
            self,
            *,
            provider: str | None = None,
            api_key: str | None = None,
            base_url: str | None = None,
            model: str | None = None,
        ) -> None:
            self.configure_calls.append(
                {
                    "provider": provider,
                    "api_key": api_key,
                    "base_url": base_url,
                    "model": model,
                }
            )

    planner = ConfigurablePlanner()
    capture_done = threading.Event()
    timeline: list[str] = []

    def on_capture() -> None:
        timeline.append("capture")
        capture_done.set()

    base_orch, _, stt, audio, _, _, _, pub, clock = _make_stack(
        voice_cfg=VoiceConfig(enabled=True, wake_word_enabled=True, wake_word="hey_jarvis"),
        transcript="abrí spotify",
    )
    mic = FakeMic(on_capture=on_capture)

    # Record pause/resume relative to capture in shared timeline
    orig_pause = wakeword.pause
    orig_resume = wakeword.resume

    def tracked_pause() -> None:
        orig_pause()
        timeline.append("pause")

    def tracked_resume() -> None:
        orig_resume()
        timeline.append("resume")

    wakeword.pause = tracked_pause  # type: ignore[method-assign]
    wakeword.resume = tracked_resume  # type: ignore[method-assign]

    orch = VoiceOrchestrator(
        audio_capture=mic,
        stt=stt,
        audio_controller=audio,
        command_dispatcher=base_orch._command_dispatcher,
        config=base_orch.config,
        event_publisher=pub,
        intent_planner=planner,
        clock_ms_fn=clock,
        os_executor=os_exec,
        wakeword_listener=wakeword,
        chime_player=chime,
    )

    orch.start()
    assert orch.state is VoiceState.LISTENING_WAKE
    assert wakeword.is_running is True
    assert orch.get_status()["wake_word_enabled"] is True
    assert orch.get_status()["wake_word_available"] is True
    assert orch.get_status()["llm_available"] is True

    # Simulate wake word detection callback triggering listen cycle
    assert wakeword.callback is not None
    wakeword.callback("hey_jarvis", 0.92)
    assert capture_done.wait(timeout=2.0)

    # Wait for listen worker thread to finish
    for _ in range(100):
        if not orch.is_busy:
            break
        threading.Event().wait(0.01)
    assert not orch.is_busy

    assert timeline == ["pause", "capture", "resume"]
    assert chime.played[:2] == ["listen", "success"]
    assert orch.state is VoiceState.LISTENING_WAKE

    # Hot config update reconfigures planner & wake word listener
    orch.update_config(
        AppConfig(
            voice=VoiceConfig(
                enabled=True,
                wake_word_enabled=True,
                wake_word="alexa",
                llm_provider="ollama",
                groq_api_key="gsk_test",
                llm_base_url="http://127.0.0.1:11434/v1",
                llm_model="llama3.2",
            )
        )
    )
    assert planner.configure_calls[-1] == {
        "provider": "ollama",
        "api_key": "gsk_test",
        "base_url": "http://127.0.0.1:11434/v1",
        "model": "llama3.2",
    }
    assert wakeword.reconfigure_calls[-1] == ("alexa", "default")
    assert orch.state is VoiceState.LISTENING_WAKE

    # Disabling wake word transitions back to IDLE
    orch.update_config(
        AppConfig(voice=VoiceConfig(enabled=True, wake_word_enabled=False, wake_word="alexa"))
    )
    assert wakeword.is_running is False
    assert orch.state is VoiceState.IDLE

    # Stop cleans up OS executor and wakeword listener
    orch.stop()
    assert os_exec.stop_count == 1
    assert orch.state is VoiceState.OFF


# ---------------------------------------------------------------------------
# Phase 4: Numbana TTS, Anti-Echo, Conversational Replies & Continuous Listener
# ---------------------------------------------------------------------------


class FakeTTS:
    def __init__(self, *, available: bool = True) -> None:
        self._available = available
        self.is_speaking = False
        self.spoken: list[tuple[str, str, bool]] = []
        self.configure_calls: list[dict[str, Any]] = []
        self.stop_count = 0

    @property
    def is_available(self) -> bool:
        return self._available

    def speak(self, text: str, *, language: str = "es", blocking: bool = False) -> bool:
        self.spoken.append((text, language, blocking))
        return True

    def configure(self, *, voice: str | None = None, enabled: bool | None = None) -> None:
        self.configure_calls.append({"voice": voice, "enabled": enabled})

    def stop(self) -> None:
        self.stop_count += 1
        self.is_speaking = False


class FakeNumbanaListener:
    def __init__(self, *, available: bool = True) -> None:
        self._available = available
        self._running = False
        self.on_detected: Callable[[str, float], None] | None = None
        self.on_inline_command: Callable[[str, str], None] | None = None
        self.events: list[str] = []
        self.configure_calls: list[dict[str, Any]] = []

    @property
    def is_available(self) -> bool:
        return self._available

    @property
    def is_running(self) -> bool:
        return self._running

    def configure(
        self,
        *,
        assistant_name: str | None = None,
        device: int | str | None = None,
        rms_threshold: float | None = None,
        pre_gain: float | None = None,
        language: str | None = None,
    ) -> None:
        self.configure_calls.append(
            {
                "assistant_name": assistant_name,
                "device": device,
                "rms_threshold": rms_threshold,
                "pre_gain": pre_gain,
                "language": language,
            }
        )

    def start(
        self,
        on_detected: Callable[[str, float], None],
        on_inline_command: Callable[[str, str], None] | None = None,
    ) -> bool:
        if not self._available:
            return False
        self._running = True
        self.on_detected = on_detected
        self.on_inline_command = on_inline_command
        self.events.append("start")
        return True

    def stop(self) -> None:
        self._running = False
        self.events.append("stop")

    def pause(self) -> None:
        self.events.append("pause")

    def resume(self) -> None:
        self.events.append("resume")


def test_numbana_conversational_reply_tool_tts_and_confirm_prompt() -> None:
    tts = FakeTTS(available=True)
    os_exec = FakeOSExecutor(supported_tools={"system_info", "close_app"})
    os_exec.execute_tool = lambda name, args: OSActionResult(  # type: ignore[method-assign]
        ok=True,
        message="Son las 19:05." if name == "system_info" else f"{name} ok",
    )

    conv_plan = ActionPlan(
        source="llm_planner",
        transcript="hola numbana como estas",
        calls=(),
        spoken_response="¡Hola! Todo bien por aquí, ¿en qué te ayudo?",
    )
    planner = FakeIntentPlanner(conv_plan)
    base_orch, mic, stt, audio, _, _, _, pub, clock = _make_stack(
        voice_cfg=VoiceConfig(
            enabled=True,
            tts_enabled=True,
            tts_voice="es-CO-SalomeNeural",
            language="es",
        ),
        intent_planner=planner,
    )
    orch = VoiceOrchestrator(
        audio_capture=mic,
        stt=stt,
        audio_controller=audio,
        command_dispatcher=base_orch._command_dispatcher,
        config=base_orch.config,
        event_publisher=pub,
        intent_planner=planner,
        clock_ms_fn=clock,
        tts=tts,
        os_executor=os_exec,
    )

    # 1. Conversational spoken-only reply -> SAFE executed + TTS spoken
    act_conv = orch.trigger_text_command("hola numbana como estas")
    assert act_conv.tool_name == "conversation"
    assert act_conv.risk is ActionRisk.SAFE
    assert act_conv.status == "executed"
    assert act_conv.summary == "¡Hola! Todo bien por aquí, ¿en qué te ayudo?"
    assert orch.get_status()["last_reply"] == "¡Hola! Todo bien por aquí, ¿en qué te ayudo?"
    assert tts.spoken[-1] == ("¡Hola! Todo bien por aquí, ¿en qué te ayudo?", "es", False)

    # 2. SAFE tool plan with dynamic system_info detail -> speaks actual time
    act_time = orch.trigger_text_command("qué hora es")
    assert act_time.tool_name == "system_info"
    assert act_time.status == "executed"
    assert orch.get_status()["last_reply"] == "Son las 19:05."
    assert tts.spoken[-1] == ("Son las 19:05.", "es", False)

    # 3. SAFE volume plan -> speaks plan.spoken_response
    act_vol = orch.trigger_text_command("poné el volumen al 40")
    assert act_vol.tool_name == "set_volume"
    assert act_vol.status == "executed"
    assert "40%" in orch.get_status()["last_reply"]
    assert tts.spoken[-1][0] == orch.get_status()["last_reply"]

    # 4. CONFIRM plan -> speaks crisp confirmation prompt without .exe
    act_confirm = orch.trigger_text_command("cerrá discord")
    assert act_confirm.status == "awaiting_confirmation"
    assert orch.get_status()["last_reply"] == "¿Confirmo cerrar discord?"
    assert ".exe" not in orch.get_status()["last_reply"]
    assert tts.spoken[-1][0] == orch.get_status()["last_reply"]

    # 5. Standalone wake greeting uses neutral/Colombian Spanish tuteo
    spoke_greeting = threading.Event()
    orig_speak = tts.speak

    def _track_greeting(text: str, *, language: str = "es", blocking: bool = False) -> bool:
        ok = orig_speak(text, language=language, blocking=blocking)
        if text == "¿Sí, dime?":
            spoke_greeting.set()
        return ok

    tts.speak = _track_greeting  # type: ignore[method-assign]
    orch._on_numbana_standalone_wake("numbana", 0.99)
    assert spoke_greeting.wait(timeout=2.0)
    assert ("¿Sí, dime?", "es", True) in tts.spoken
    for _ in range(100):
        if not orch.is_busy:
            break
        threading.Event().wait(0.01)


def test_numbana_anti_echo_speaking_hook_pauses_and_resumes_wake_listener() -> None:
    tts = FakeTTS(available=True)
    numbana = FakeNumbanaListener(available=True)
    openwake = FakeWakeWordListener(available=True)

    base_orch, mic, stt, audio, _, _, _, pub, clock = _make_stack(
        voice_cfg=VoiceConfig(
            enabled=True,
            wake_word_enabled=True,
            wake_word_mode="numbana",
            tts_enabled=True,
        ),
    )
    orch = VoiceOrchestrator(
        audio_capture=mic,
        stt=stt,
        audio_controller=audio,
        command_dispatcher=base_orch._command_dispatcher,
        config=base_orch.config,
        event_publisher=pub,
        clock_ms_fn=clock,
        tts=tts,
        wakeword_listener=openwake,
        numbana_listener=numbana,
    )

    orch.start()
    assert orch.state is VoiceState.LISTENING_WAKE
    assert numbana.is_running is True
    assert openwake.is_running is False

    # Speaking starts -> pauses wake listener and transitions to SPEAKING
    orch.on_tts_speaking_changed(True)
    assert orch.state is VoiceState.SPEAKING
    assert numbana.events[-1] == "pause"

    # Speaking finishes (not busy) -> resumes wake listener and returns to LISTENING_WAKE
    orch.on_tts_speaking_changed(False)
    assert orch.state is VoiceState.LISTENING_WAKE
    assert numbana.events[-1] == "resume"

    # If busy_lock is held (capturing), speaking=False must NOT resume wake listener
    resume_count_before = numbana.events.count("resume")
    assert orch._busy_lock.acquire(blocking=False)
    try:
        orch.on_tts_speaking_changed(False)
    finally:
        orch._busy_lock.release()
    assert numbana.events.count("resume") == resume_count_before

    # Without active wake listener, speaking=False returns to IDLE
    orch.update_config(
        AppConfig(
            voice=VoiceConfig(
                enabled=True,
                wake_word_enabled=True,
                wake_word_mode="off",
                tts_enabled=True,
            )
        )
    )
    assert numbana.is_running is False
    assert orch.state is VoiceState.IDLE
    orch.on_tts_speaking_changed(True)
    assert orch.state is VoiceState.SPEAKING
    orch.on_tts_speaking_changed(False)
    assert orch.state is VoiceState.IDLE


def test_numbana_inline_one_breath_command_and_hot_mic_tts_config_updates() -> None:
    class FullConfigurableMic(FakeMic):
        def __init__(self) -> None:
            super().__init__()
            self.configure_calls: list[dict[str, Any]] = []

        def configure(
            self,
            device: int | str | None = None,
            rms_threshold: float | None = None,
            pre_gain: float | None = None,
        ) -> None:
            self.configure_calls.append(
                {
                    "device": device,
                    "rms_threshold": rms_threshold,
                    "pre_gain": pre_gain,
                }
            )

    mic = FullConfigurableMic()
    tts = FakeTTS(available=True)
    numbana = FakeNumbanaListener(available=True)
    openwake = FakeWakeWordListener(available=True)

    base_orch, _, stt, audio, _, _, _, pub, clock = _make_stack(
        voice_cfg=VoiceConfig(
            enabled=True,
            wake_word_enabled=True,
            wake_word_mode="numbana",
            tts_enabled=True,
            tts_voice="es-CO-SalomeNeural",
            mic_gain=1.8,
            mic_rms_threshold=140.0,
        ),
    )
    orch = VoiceOrchestrator(
        audio_capture=mic,
        stt=stt,
        audio_controller=audio,
        command_dispatcher=base_orch._command_dispatcher,
        config=base_orch.config,
        event_publisher=pub,
        clock_ms_fn=clock,
        tts=tts,
        wakeword_listener=openwake,
        numbana_listener=numbana,
    )

    orch.start()
    assert numbana.is_running is True
    assert openwake.is_running is False
    assert numbana.on_inline_command is not None

    # One-breath inline command executes directly without opening a second mic capture
    numbana.on_inline_command("poné el volumen al 40", "Numbana, poné el volumen al 40")
    for _ in range(100):
        if audio.set_volume_calls and not orch.is_busy:
            break
        threading.Event().wait(0.01)

    assert mic.capture_calls == []
    assert audio.get_state().volume == pytest.approx(0.40)
    assert orch.get_status()["last_transcript"]["text"] == "Numbana, poné el volumen al 40"
    assert orch.get_status()["tts_available"] is True
    assert tts.spoken[-1][0] == "Volumen al 40%."

    # Hot config update switches to openwakeword and configures mic + TTS
    orch.update_config(
        AppConfig(
            voice=VoiceConfig(
                enabled=True,
                wake_word_enabled=True,
                wake_word_mode="openwakeword",
                wake_word="alexa",
                input_device="3",
                mic_rms_threshold=220.0,
                mic_gain=2.4,
                tts_enabled=True,
                tts_voice="es-AR-ElenaNeural",
            )
        )
    )
    assert mic.configure_calls[-1] == {
        "device": "3",
        "rms_threshold": 220.0,
        "pre_gain": 2.4,
    }
    assert tts.configure_calls[-1] == {
        "voice": "es-AR-ElenaNeural",
        "enabled": True,
    }
    assert numbana.is_running is False
    assert openwake.is_running is True
    assert orch.state is VoiceState.LISTENING_WAKE

    # Stop cleanly stops wake listeners and TTS
    orch.stop()
    assert openwake.is_running is False
    assert tts.stop_count == 1
    assert orch.state is VoiceState.OFF


def test_auto_confirm_listen_speaks_blocking_prompt_opens_followup_and_executes_on_si() -> None:
    confirm_done = threading.Event()
    timeline: list[str] = []
    executed_calls: list[tuple[str, dict[str, Any]]] = []

    class SequenceSTT(FakeSTT):
        def __init__(self, responses: list[str]) -> None:
            super().__init__(transcript="")
            self._responses = list(responses)

        def transcribe(
            self,
            audio_pcm16: bytes,
            *,
            sample_rate_hz: int = 16000,
            language: str = "es",
        ) -> TranscriptionResult:
            self.transcribe_calls.append((audio_pcm16, sample_rate_hz, language))
            text = self._responses.pop(0) if self._responses else ""
            return TranscriptionResult(
                text=text,
                language=language,
                confidence=0.96,
                latency_ms=25.0,
            )

    class TrackingOSExecutor(FakeOSExecutor):
        def execute_tool(self, tool_name: str, args: Mapping[str, Any]) -> OSActionResult:
            executed_calls.append((tool_name, dict(args)))
            confirm_done.set()
            return OSActionResult(ok=True, message="Cerrando 2 ventanas abiertas.")

    clock = FakeClock(start_ms=10_000)

    class BlockingClockTTS(FakeTTS):
        def speak(self, text: str, *, language: str = "es", blocking: bool = False) -> bool:
            timeline.append(f"tts:{blocking}:{text}")
            if blocking:
                # Simulate TTS taking 3 seconds before finishing
                clock.advance(3000)
            return super().speak(text, language=language, blocking=blocking)

    base_orch, _, _, audio, _, _, _, pub, _ = _make_stack(
        voice_cfg=VoiceConfig(
            enabled=True,
            tts_enabled=True,
            confirmation_timeout_ms=5000,
        )
    )
    stt = SequenceSTT(["sí"])
    mic = FakeMic(on_capture=lambda: timeline.append("capture:confirmation"))
    tts = BlockingClockTTS(available=True)
    os_exec = TrackingOSExecutor()
    numbana = FakeNumbanaListener(available=True)

    orch = VoiceOrchestrator(
        audio_capture=mic,
        stt=stt,
        audio_controller=audio,
        command_dispatcher=base_orch._command_dispatcher,
        config=AppConfig(
            voice=VoiceConfig(
                enabled=True,
                wake_word_enabled=True,
                wake_word_mode="numbana",
                tts_enabled=True,
                confirmation_timeout_ms=5000,
            )
        ),
        event_publisher=pub,
        clock_ms_fn=clock,
        tts=tts,
        os_executor=os_exec,
        numbana_listener=numbana,
        auto_confirm_listen=True,
    )
    orch.start()
    assert numbana.on_inline_command is not None

    # Trigger a CONFIRM command via inline Numbana flow -> should speak blocking prompt,
    # then automatically open follow-up listen cycle that hears "sí" and executes close_app!
    numbana.on_inline_command(
        "cierra todas las ventanas del computador",
        "Numbana, cierra todas las ventanas del computador",
    )
    assert confirm_done.wait(timeout=3.0)
    for _ in range(100):
        if not orch.is_busy and orch.state is VoiceState.LISTENING_WAKE:
            break
        threading.Event().wait(0.01)

    assert mic.capture_calls == [(500, 3500)]
    assert executed_calls == [("close_app", {"app_name": "todas las ventanas del computador"})]
    # Blocking prompt happened BEFORE confirmation mic capture
    prompt_idx = next(
        i for i, item in enumerate(timeline) if item.startswith("tts:True:¿Confirmo")
    )
    capture_idx = timeline.index("capture:confirmation")
    assert prompt_idx < capture_idx
    # Spoken ack after confirmation execution uses the tool's Spanish result message
    assert tts.spoken[-1][0] == "Cerrando 2 ventanas abiertas."
    assert orch.get_status()["last_reply"] == "Cerrando 2 ventanas abiertas."
    assert orch.get_status()["pending_confirmation"] is None

    # Cancellation also speaks "Cancelado."
    orch_cancel = VoiceOrchestrator(
        audio_capture=FakeMic(),
        stt=FakeSTT(),
        audio_controller=audio,
        command_dispatcher=base_orch._command_dispatcher,
        config=AppConfig(voice=VoiceConfig(enabled=True, tts_enabled=True)),
        event_publisher=pub,
        clock_ms_fn=clock,
        tts=tts,
        os_executor=os_exec,
        auto_confirm_listen=False,
    )
    orch_cancel.trigger_text_command("cerrá discord")
    cancelled = orch_cancel.resolve_pending_confirmation("cancel")
    assert cancelled is not None
    assert cancelled.status == "cancelled"
    assert tts.spoken[-1][0] == "Cancelado."
    assert orch_cancel.get_status()["last_reply"] == "Cancelado."

    orch.stop()


def test_numbana_wake_mode_warms_up_local_stt_even_when_hybrid_uses_groq() -> None:
    local_loaded = threading.Event()

    class LocalWakeSTT(FakeSTT):
        def __init__(self) -> None:
            super().__init__(loaded=False)

        def load(self, model_name: str) -> None:
            super().load(model_name)
            local_loaded.set()

    class HybridGroqSTT(FakeSTT):
        def __init__(self, local_stt: LocalWakeSTT) -> None:
            super().__init__(loaded=True)
            self.local_stt = local_stt
            self.should_warmup_local = False

    local_stt = LocalWakeSTT()
    hybrid_stt = HybridGroqSTT(local_stt)
    numbana = FakeNumbanaListener(available=True)
    numbana._stt = local_stt  # type: ignore[attr-defined]

    base_orch, mic, _, audio, _, _, _, pub, clock = _make_stack()
    orch = VoiceOrchestrator(
        audio_capture=mic,
        stt=hybrid_stt,
        audio_controller=audio,
        command_dispatcher=base_orch._command_dispatcher,
        config=AppConfig(
            voice=VoiceConfig(
                enabled=True,
                wake_word_enabled=True,
                wake_word_mode="numbana",
                stt_provider="auto",
                groq_api_key="gsk_live",
                whisper_model="base",
            )
        ),
        event_publisher=pub,
        clock_ms_fn=clock,
        numbana_listener=numbana,
        auto_warmup=True,
    )

    orch.start()
    assert local_loaded.wait(timeout=2.0)
    assert local_stt.loaded_models == ["base"]
    assert hybrid_stt.loaded_models == []
    orch.stop()


def test_failed_action_logs_detail_speaks_detail_and_auto_warmup_prewarms_tts(
    caplog: pytest.LogCaptureFixture,
) -> None:
    prewarm_done = threading.Event()
    prewarmed_batches: list[tuple[str, ...]] = []

    class PrewarmableTTS(FakeTTS):
        def prewarm_phrases(self, phrases: Any) -> int:
            prewarmed_batches.append(tuple(phrases))
            prewarm_done.set()
            return len(phrases)

    class FailingCloseOSExecutor(FakeOSExecutor):
        def execute_tool(self, tool_name: str, args: Mapping[str, Any]) -> OSActionResult:
            self.calls.append((tool_name, dict(args)))
            return OSActionResult(ok=False, message="No encontré Spotify abierto.")

    tts = PrewarmableTTS(available=True)
    os_exec = FailingCloseOSExecutor()
    base_orch, mic, stt, audio, _, _, _, pub, clock = _make_stack()
    orch = VoiceOrchestrator(
        audio_capture=mic,
        stt=stt,
        audio_controller=audio,
        command_dispatcher=base_orch._command_dispatcher,
        config=AppConfig(voice=VoiceConfig(enabled=True, tts_enabled=True)),
        event_publisher=pub,
        clock_ms_fn=clock,
        tts=tts,
        os_executor=os_exec,
        auto_warmup=True,
    )

    orch.start()
    assert prewarm_done.wait(timeout=2.0)
    assert prewarmed_batches == [("¿Sí, dime?", "Listo.", "Cancelado.")]

    with caplog.at_level("WARNING"):
        orch.trigger_text_command("cerrar spotify")
        failed = orch.process_transcript("Sim, Sim.")

    assert failed.status == "failed"
    assert failed.detail == "No encontré Spotify abierto."
    assert any("No encontré Spotify abierto." in rec.message for rec in caplog.records)
    assert tts.spoken[-1] == ("No encontré Spotify abierto.", "es", False)
    assert orch.get_status()["last_reply"] == "No encontré Spotify abierto."
    orch.stop()


def test_auto_ducking_restores_volume_before_tts_speak_on_confirm_prompt() -> None:
    volume_during_capture: list[float] = []
    volume_during_tts: list[float] = []
    audio_ref: list[FakeAudioController] = []

    class VolumeCheckingTTS(FakeTTS):
        def speak(self, text: str, *, language: str = "es", blocking: bool = False) -> bool:
            volume_during_tts.append(audio_ref[0].get_state().volume)
            return super().speak(text, language=language, blocking=blocking)

    base_orch, mic, stt, audio, _, _, _, pub, clock = _make_stack(
        initial_volume=0.80,
        transcript="cerrar spotify",
        voice_cfg=VoiceConfig(
            enabled=True,
            ducking_enabled=True,
            ducking_level=0.05,
            tts_enabled=True,
        ),
        on_capture=lambda: volume_during_capture.append(audio_ref[0].get_state().volume),
    )
    audio_ref.append(audio)
    tts = VolumeCheckingTTS(available=True)
    os_exec = FakeOSExecutor()

    orch = VoiceOrchestrator(
        audio_capture=mic,
        stt=stt,
        audio_controller=audio,
        command_dispatcher=base_orch._command_dispatcher,
        config=base_orch.config,
        event_publisher=pub,
        clock_ms_fn=clock,
        tts=tts,
        os_executor=os_exec,
        auto_confirm_listen=False,
    )

    action = orch.run_listen_cycle(source="hotkey")

    assert action is not None
    assert action.status == "awaiting_confirmation"
    assert action.risk is ActionRisk.CONFIRM
    # Ducked to 0.05 while capturing mic audio, then restored to 0.80 BEFORE TTS speaks!
    assert volume_during_capture == [pytest.approx(0.05)]
    assert volume_during_tts == [pytest.approx(0.80)]
    assert tts.spoken == [("¿Confirmo cerrar spotify?", "es", True)]
    # No double-restore in finally
    assert audio.set_volume_calls == [
        (0.05, "master", True),
        (0.80, "master", True),
    ]
    assert audio.get_state().volume == pytest.approx(0.80)


def test_play_media_speaks_real_matched_track_or_honest_fallback_and_cancel_noop() -> None:
    tts = FakeTTS(available=True)

    class PlayMediaOSExecutor(FakeOSExecutor):
        def __init__(self) -> None:
            super().__init__(supported_tools={"play_media"})
            self.next_message = "Reproduciendo Sangre Maldita de Mormoth en Spotify."

        def execute_tool(self, tool_name: str, args: Mapping[str, Any]) -> OSActionResult:
            self.calls.append((tool_name, dict(args)))
            return OSActionResult(ok=True, message=self.next_message)

    os_exec = PlayMediaOSExecutor()
    planner = FakeIntentPlanner(
        ActionPlan(
            source="llm_planner",
            transcript="cancelar",
            calls=(
                ToolCall(
                    tool_name="media_command",
                    args={"command": "PLAY_PAUSE", "target_app": "spotify.exe"},
                    risk=ActionRisk.SAFE,
                    summary="Comando PLAY_PAUSE en spotify.exe",
                ),
            ),
            spoken_response="Pausando Spotify.",
        )
    )
    base_orch, mic, stt, audio, _, _, _, pub, clock = _make_stack(
        voice_cfg=VoiceConfig(enabled=True, tts_enabled=True, language="es"),
        intent_planner=planner,
    )
    orch = VoiceOrchestrator(
        audio_capture=mic,
        stt=stt,
        audio_controller=audio,
        command_dispatcher=base_orch._command_dispatcher,
        config=base_orch.config,
        event_publisher=pub,
        intent_planner=planner,
        clock_ms_fn=clock,
        tts=tts,
        os_executor=os_exec,
    )

    # 1. Matched track: speaks real track/artist from play_media instead of raw user query
    act_match = orch.trigger_text_command("Pon Mormut Sangre Maldita en Spotify.")
    assert act_match.status == "executed"
    assert act_match.tool_name == "play_media"
    assert orch.get_status()["last_reply"] == "Reproduciendo Sangre Maldita de Mormoth en Spotify."
    assert tts.spoken[-1] == ("Reproduciendo Sangre Maldita de Mormoth en Spotify.", "es", False)

    # 2. No-match fallback: speaks honest search fallback instead of claiming playback started
    os_exec.next_message = (
        "No encontré una coincidencia exacta para 'Cancion Falsa' en Spotify; "
        "te abrí la búsqueda en Spotify."
    )
    act_fallback = orch.trigger_text_command("Pon Cancion Falsa en Spotify.")
    assert act_fallback.status == "executed"
    assert orch.get_status()["last_reply"] == os_exec.next_message
    assert tts.spoken[-1] == (os_exec.next_message, "es", False)

    # 3. Standalone 'cancelar' with no pending confirmation must NOT call LLM or PLAY_PAUSE
    act_cancel = orch.trigger_text_command("cancelar")
    assert act_cancel.status == "executed"
    assert act_cancel.tool_name == "conversation"
    assert orch.get_status()["last_reply"] == "Cancelado."
    assert tts.spoken[-1] == ("Cancelado.", "es", False)
    assert planner.calls == []


def test_punctuation_only_transcript_ignored_and_open_url_passes_browser_arg() -> None:
    tts = FakeTTS(available=True)

    class BrowserAwareOSExecutor(FakeOSExecutor):
        def __init__(self) -> None:
            super().__init__(supported_tools={"open_url", "open_app"})
            self.next_message = "Abriendo en Opera."

        def execute_tool(self, tool_name: str, args: Mapping[str, Any]) -> OSActionResult:
            self.calls.append((tool_name, dict(args)))
            return OSActionResult(ok=True, message=self.next_message)

    os_exec = BrowserAwareOSExecutor()
    planner = FakeIntentPlanner(
        ActionPlan(
            source="llm_planner",
            transcript=".",
            calls=(
                ToolCall(
                    tool_name="open_app",
                    args={"app_name": "Opera"},
                    risk=ActionRisk.SAFE,
                    summary="Abrir Opera",
                ),
            ),
            spoken_response="Abriendo Opera.",
        )
    )
    base_orch, mic, stt, audio, _, _, _, pub, clock = _make_stack(
        transcript=".",
        voice_cfg=VoiceConfig(enabled=True, tts_enabled=True, language="es"),
        intent_planner=planner,
    )
    orch = VoiceOrchestrator(
        audio_capture=mic,
        stt=stt,
        audio_controller=audio,
        command_dispatcher=base_orch._command_dispatcher,
        config=base_orch.config,
        event_publisher=pub,
        intent_planner=planner,
        clock_ms_fn=clock,
        tts=tts,
        os_executor=os_exec,
    )

    # 1. Punctuation-only STT transcript (".") is ignored without calling LLM or OS tools
    cycle_res = orch.run_listen_cycle(source="hotkey")
    assert cycle_res is None
    assert planner.calls == []
    assert os_exec.calls == []
    assert orch.state is VoiceState.IDLE

    # Direct punctuation-only text command also skips LLM cleanly
    punct_action = orch.process_transcript("...")
    assert punct_action.status == "unmatched"
    assert planner.calls == []
    assert os_exec.calls == []

    # 2. Browser-targeted open_url passes browser argument through to os_executor
    act_opera = orch.trigger_text_command("Abre Telegram en Opera.")
    assert act_opera.status == "executed"
    assert act_opera.tool_name == "open_url"
    assert os_exec.calls[-1] == (
        "open_url",
        {"url": "https://web.telegram.org", "browser": "opera"},
    )

    # 3. Fallback messages from open_url / open_app are surfaced to spoken reply
    os_exec.next_message = (
        "No encontré Chrome instalado; lo abrí en tu navegador predeterminado."
    )
    act_fallback = orch.trigger_text_command("Abre Telegram en Chrome.")
    assert act_fallback.status == "executed"
    assert orch.get_status()["last_reply"] == os_exec.next_message
    assert tts.spoken[-1] == (os_exec.next_message, "es", False)


def test_fresh_default_config_starts_in_listening_wake_and_toggles_cleanly() -> None:
    """Fresh install AppConfig() starts ready out-of-the-box in LISTENING_WAKE."""
    default_cfg = AppConfig()
    assert default_cfg.voice.enabled is True
    assert default_cfg.voice.wake_word_enabled is True
    assert default_cfg.voice.wake_word_mode == "numbana"
    assert default_cfg.voice.tts_enabled is True
    assert default_cfg.voice.assistant_name == "Numbana"
    assert default_cfg.voice.tts_voice == "es-CO-SalomeNeural"

    hotkey = FakeHotkeyListener()
    numbana_listener = FakeNumbanaListener()
    tts = FakeTTS()
    base_orch, mic, stt, audio, _, _, _, pub, clock = _make_stack(voice_cfg=default_cfg.voice)
    orch = VoiceOrchestrator(
        audio_capture=mic,
        stt=stt,
        audio_controller=audio,
        command_dispatcher=base_orch._command_dispatcher,
        config=default_cfg,
        event_publisher=pub,
        hotkey_listener=hotkey,
        numbana_listener=numbana_listener,
        tts=tts,
        clock_ms_fn=clock,
    )

    # Fresh start immediately listens for "Numbana"
    orch.start()
    assert orch.state is VoiceState.LISTENING_WAKE
    assert numbana_listener.is_running is True
    assert hotkey.is_running is True

    # Turning off hands-free only (keeping voice enabled) transitions to IDLE
    orch.update_config(
        AppConfig(voice=VoiceConfig(enabled=True, wake_word_enabled=False, tts_enabled=True))
    )
    assert orch.state is VoiceState.IDLE
    assert numbana_listener.is_running is False
    assert hotkey.is_running is True

    # Disabling voice completely (e.g., Gestos / Pausar mode) stops hotkey and goes OFF
    orch.update_config(
        AppConfig(voice=VoiceConfig(enabled=False, wake_word_enabled=True, tts_enabled=True))
    )
    assert orch.state is VoiceState.OFF
    assert numbana_listener.is_running is False
    assert hotkey.is_running is False

    # Re-enabling voice (e.g., Voz / Ambos mode or 1-click hands-free toggle) resumes LISTENING_WAKE
    orch.update_config(default_cfg)
    assert orch.state is VoiceState.LISTENING_WAKE
    assert numbana_listener.is_running is True
    assert hotkey.is_running is True

    orch.stop()
    assert orch.state is VoiceState.OFF

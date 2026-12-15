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
    # Ducked 0.50 -> 0.20, then computed 0.50 + 0.10 = 0.60 (NOT 0.20 + 0.10 = 0.30!),
    # and finally did NOT restore 0.50.
    assert audio.set_volume_calls == [
        (0.20, "master", True),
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
        spoken_response="¿Confirmás cerrar Discord?",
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
        "stt_available",
        "mic_available",
        "ptt_hotkey",
        "language",
        "whisper_model",
        "stt_provider",
        "groq_api_key_set",
        "input_device",
        "ducking_enabled",
        "wake_word_enabled",
        "wake_word",
        "wake_word_available",
        "llm_available",
        "llm_provider",
        "os_actions_available",
        "last_transcript",
        "last_action",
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

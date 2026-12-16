"""VoiceOrchestrator: coordinates PTT/capture, auto-ducking, STT, routing, policy, and dispatch."""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Literal

from gesture_media_panel.application.command_dispatcher import CommandDispatcher
from gesture_media_panel.domain.events import (
    MediaCommandEvent,
    SeekScrubEvent,
)
from gesture_media_panel.domain.models import AppConfig, GestureType, MediaCommand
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
from gesture_media_panel.domain.voice_policy import RiskPolicyEngine
from gesture_media_panel.domain.voice_router import (
    FastIntentRouter,
    parse_confirmation_reply,
)
from gesture_media_panel.domain.web_catalog import has_alphanumeric
from gesture_media_panel.ports.audio import AudioController
from gesture_media_panel.ports.os_control import OSActionExecutorPort, WakeWordListenerPort
from gesture_media_panel.ports.voice import (
    AudioCapturePort,
    HotkeyListenerPort,
    IntentPlannerPort,
    SpeechToTextPort,
    TextToSpeechPort,
)

logger = logging.getLogger(__name__)

ToolHandlerFn = Callable[[ToolCall], str | None]
DEFAULT_TTS_PREWARM_PHRASES: tuple[str, ...] = ("¿Sí, dime?", "Listo.", "Cancelado.")
CONFIRM_CAPTURE_SILENCE_MS: int = 500
CONFIRM_CAPTURE_MAX_MS: int = 3_500


def _serialize_transcript(event: VoiceTranscriptEvent | None) -> dict[str, Any] | None:
    if event is None:
        return None
    return {
        "text": event.text,
        "language": event.language,
        "confidence": round(float(event.confidence), 3),
        "latency_ms": round(float(event.latency_ms), 1),
        "timestamp_ms": int(event.timestamp_ms),
    }


def _serialize_action(event: VoiceActionEvent | None) -> dict[str, Any] | None:
    if event is None:
        return None
    return {
        "transcript": event.transcript,
        "tool_name": event.tool_name,
        "risk": event.risk.value,
        "status": event.status,
        "summary": event.summary,
        "timestamp_ms": int(event.timestamp_ms),
        "detail": event.detail,
    }


def _serialize_pending_plan(plan: ActionPlan | None) -> dict[str, Any] | None:
    if plan is None:
        return None
    return {
        "source": plan.source,
        "transcript": plan.transcript,
        "summary": "; ".join(call.summary for call in plan.calls),
        "spoken_response": plan.spoken_response,
        "calls": [
            {
                "tool_name": call.tool_name,
                "args": dict(call.args),
                "risk": call.risk.value,
                "summary": call.summary,
            }
            for call in plan.calls
        ],
    }


class VoiceOrchestrator:
    """Coordinates voice capture, smart auto-ducking, STT, intent routing, policy, and dispatch."""

    def __init__(
        self,
        audio_capture: AudioCapturePort,
        stt: SpeechToTextPort,
        audio_controller: AudioController,
        command_dispatcher: CommandDispatcher,
        config: AppConfig,
        event_publisher: Any | None = None,
        intent_planner: IntentPlannerPort | None = None,
        hotkey_listener: HotkeyListenerPort | None = None,
        clock_ms_fn: Callable[[], int] | None = None,
        *,
        router: FastIntentRouter | None = None,
        policy: RiskPolicyEngine | None = None,
        tts: TextToSpeechPort | None = None,
        tool_handlers: Mapping[str, ToolHandlerFn] | None = None,
        os_executor: OSActionExecutorPort | None = None,
        wakeword_listener: WakeWordListenerPort | None = None,
        numbana_listener: Any | None = None,
        chime_player: Any | None = None,
        auto_warmup: bool = False,
        auto_confirm_listen: bool = False,
    ) -> None:
        self._audio_capture = audio_capture
        self._stt = stt
        self._audio_controller = audio_controller
        self._command_dispatcher = command_dispatcher
        self._config = config
        self._event_publisher = event_publisher
        self._intent_planner = intent_planner
        self._hotkey_listener = hotkey_listener
        self._clock_ms: Callable[[], int] = clock_ms_fn or (lambda: int(time.time() * 1000))
        self._router = router or FastIntentRouter()
        self._policy = policy or RiskPolicyEngine()
        self._tts = tts
        self._tool_handlers: dict[str, ToolHandlerFn] = (
            dict(tool_handlers) if tool_handlers is not None else {}
        )
        self._os_executor = os_executor
        self._wakeword_listener = wakeword_listener
        self._numbana_listener = numbana_listener
        self._chime_player = chime_player
        self._auto_warmup: bool = bool(auto_warmup)
        self._auto_confirm_listen: bool = bool(auto_confirm_listen)

        self._state_lock = threading.RLock()
        self._busy_lock = threading.Lock()
        self._state: VoiceState = VoiceState.OFF
        self._running: bool = False
        self._last_transcript: VoiceTranscriptEvent | None = None
        self._last_action: VoiceActionEvent | None = None
        self._last_reply: str = ""
        self._tts_speaking: bool = False
        self._pending_followup_confirm_listen: bool = False
        self._worker_thread: threading.Thread | None = None
        self._warmup_thread: threading.Thread | None = None
        self._tts_warmup_thread: threading.Thread | None = None

        # Active listen-cycle ducking state (accessed only while _busy_lock is held)
        self._duck_base_volume: float | None = None
        self._duck_target_app: str | None = None
        self._volume_touched_by_command: bool = False

    @property
    def state(self) -> VoiceState:
        with self._state_lock:
            return self._state

    @property
    def config(self) -> AppConfig:
        with self._state_lock:
            return self._config

    @property
    def is_running(self) -> bool:
        with self._state_lock:
            return self._running

    @property
    def is_busy(self) -> bool:
        return self._busy_lock.locked()

    # ------------------------------------------------------------------
    # Lifecycle & Configuration
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Start the voice orchestrator, optional push-to-talk hotkey, and wake-word listener."""
        with self._state_lock:
            self._running = True
            voice_cfg = self._config.voice

        if voice_cfg.enabled:
            self._start_hotkey_listener(voice_cfg.ptt_hotkey)
            ready_state = self._sync_wakeword_listener(voice_cfg)
            self._transition_state(ready_state)
            self._maybe_schedule_warmup()
            self._maybe_schedule_tts_prewarm()
        else:
            self._stop_all_wake_listeners()
            self._transition_state(VoiceState.OFF)

    def stop(self) -> None:
        """Stop hotkey/wakeword/TTS/OS executor, cancel capture, unload STT, and reset to OFF."""
        with self._state_lock:
            self._running = False
            self._tts_speaking = False
            self._pending_followup_confirm_listen = False

        self._stop_hotkey_listener()
        self._stop_all_wake_listeners()
        self._stop_tts()
        self._stop_os_executor()
        try:
            self._audio_capture.cancel_capture()
        except Exception as exc:  # noqa: BLE001
            logger.debug("audio_capture.cancel_capture raised on stop: %s", exc)
        try:
            if self._audio_capture.is_running:
                self._audio_capture.stop()
        except Exception as exc:  # noqa: BLE001
            logger.debug("audio_capture.stop raised on stop: %s", exc)
        try:
            if hasattr(self._stt, "unload"):
                self._stt.unload()
        except Exception as exc:  # noqa: BLE001
            logger.debug("stt.unload raised on stop: %s", exc)

        self._policy.clear_pending()
        self._transition_state(VoiceState.OFF)

    def update_config(self, new_config: AppConfig) -> None:
        """Hot-apply updated AppConfig, toggling hotkey, wake-word, TTS, LLM planner, or STT."""
        with self._state_lock:
            old_voice = self._config.voice
            self._config = new_config
            new_voice = new_config.voice
            running = self._running

        if hasattr(self._audio_capture, "configure"):
            try:
                self._audio_capture.configure(
                    device=new_voice.input_device,
                    rms_threshold=new_voice.mic_rms_threshold,
                    pre_gain=new_voice.mic_gain,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to configure audio capture after config update: %s", exc)
        elif hasattr(self._audio_capture, "set_device"):
            try:
                self._audio_capture.set_device(new_voice.input_device)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to update audio capture device: %s", exc)

        if self._tts is not None and hasattr(self._tts, "configure"):
            try:
                self._tts.configure(
                    voice=new_voice.tts_voice,
                    enabled=new_voice.tts_enabled,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to configure TTS after config update: %s", exc)

        if self._intent_planner is not None and hasattr(self._intent_planner, "configure"):
            try:
                self._intent_planner.configure(
                    provider=new_voice.llm_provider,
                    api_key=new_voice.groq_api_key,
                    base_url=new_voice.llm_base_url,
                    model=new_voice.llm_model,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to configure intent planner after config update: %s", exc)

        if self._os_executor is not None and hasattr(self._os_executor, "configure_spotify"):
            try:
                self._os_executor.configure_spotify(
                    new_voice.spotify_client_id,
                    new_voice.spotify_client_secret,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Failed to configure Spotify credentials after config update: %s", exc
                )

        model_changed = new_voice.whisper_model != old_voice.whisper_model
        stt_changed = (
            model_changed
            or new_voice.stt_provider != old_voice.stt_provider
            or new_voice.groq_api_key != old_voice.groq_api_key
            or new_voice.groq_stt_model != old_voice.groq_stt_model
        )
        if hasattr(self._stt, "configure"):
            try:
                self._stt.configure(
                    provider=new_voice.stt_provider,
                    groq_api_key=new_voice.groq_api_key,
                    groq_model=new_voice.groq_stt_model,
                    local_model_size=new_voice.whisper_model,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to configure STT after config update: %s", exc)
        elif hasattr(self._stt, "reconfigure"):
            try:
                self._stt.reconfigure(new_voice.whisper_model)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to reconfigure STT after whisper_model change: %s", exc)
        elif model_changed:
            try:
                if self._stt.is_loaded:
                    self._stt.unload()
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to unload STT after whisper_model change: %s", exc)

        if not running:
            return

        if new_voice.enabled != old_voice.enabled:
            if new_voice.enabled:
                self._start_hotkey_listener(new_voice.ptt_hotkey)
                ready_state = self._sync_wakeword_listener(new_voice)
                self._transition_state(ready_state)
                self._maybe_schedule_warmup()
                self._maybe_schedule_tts_prewarm()
            else:
                self._stop_hotkey_listener()
                self._sync_wakeword_listener(new_voice)
                try:
                    self._audio_capture.cancel_capture()
                except Exception as exc:  # noqa: BLE001
                    logger.debug("audio_capture.cancel_capture raised on disable: %s", exc)
                self._policy.clear_pending()
                self._transition_state(VoiceState.OFF)
            return

        if new_voice.enabled and new_voice.ptt_hotkey != old_voice.ptt_hotkey:
            self._update_hotkey_listener(new_voice.ptt_hotkey)
        if new_voice.enabled:
            ready_state = self._sync_wakeword_listener(new_voice)
            if self.state in (VoiceState.IDLE, VoiceState.LISTENING_WAKE, VoiceState.OFF):
                self._transition_state(ready_state)
        numbana_wake_active = bool(
            new_voice.wake_word_enabled and new_voice.wake_word_mode == "numbana"
        )
        if new_voice.enabled and (stt_changed or numbana_wake_active):
            self._maybe_schedule_warmup()
        tts_changed = (
            new_voice.tts_enabled != old_voice.tts_enabled
            or new_voice.tts_voice != old_voice.tts_voice
        )
        if new_voice.enabled and new_voice.tts_enabled and tts_changed:
            self._maybe_schedule_tts_prewarm()

    # ------------------------------------------------------------------
    # Triggering & Listen Cycle
    # ------------------------------------------------------------------

    def trigger_listen_async(self, source: str = "manual") -> bool:
        """Spawn a daemon thread for a listen cycle if enabled and not already capturing."""
        with self._state_lock:
            if not self._config.voice.enabled:
                return False

        if not self._busy_lock.acquire(blocking=False):
            return False

        worker = threading.Thread(
            target=self._run_listen_worker,
            args=(source,),
            name="VoiceListenWorker",
            daemon=True,
        )
        with self._state_lock:
            self._worker_thread = worker
        worker.start()
        return True

    def _run_listen_worker(self, source: str) -> None:
        try:
            self._run_listen_cycle_locked(source=source)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Unhandled error in voice listen worker: %s", exc)
        finally:
            self._busy_lock.release()
            self._consume_followup_confirm_listen()

    def run_listen_cycle(self, source: str = "manual") -> VoiceActionEvent | None:
        """Run one full capture -> ducking -> STT -> route/policy -> execute cycle synchronously."""
        if not self._busy_lock.acquire(blocking=False):
            return None
        try:
            return self._run_listen_cycle_locked(source=source)
        finally:
            self._busy_lock.release()
            self._consume_followup_confirm_listen()

    def _run_listen_cycle_locked(self, *, source: str) -> VoiceActionEvent | None:
        with self._state_lock:
            cfg = self._config
        voice_cfg = cfg.voice
        vol_cfg = cfg.volume

        # 1. Check microphone & STT availability
        if not self._is_mic_available():
            detail = "Microphone is unavailable"
            self._play_chime("error")
            self._transition_state(VoiceState.ERROR, detail=detail)
            return self._record_and_publish_action(
                VoiceActionEvent(
                    transcript="",
                    tool_name="none",
                    risk=ActionRisk.SAFE,
                    status="failed",
                    summary="Microphone unavailable",
                    timestamp_ms=self._clock_ms(),
                    detail=detail,
                )
            )

        if not self._is_stt_available():
            detail = "Speech-to-text engine is unavailable"
            self._play_chime("error")
            self._transition_state(VoiceState.ERROR, detail=detail)
            return self._record_and_publish_action(
                VoiceActionEvent(
                    transcript="",
                    tool_name="none",
                    risk=ActionRisk.SAFE,
                    status="failed",
                    summary="Speech-to-text unavailable",
                    timestamp_ms=self._clock_ms(),
                    detail=detail,
                )
            )

        # 2. Pause active wake-word listener before opening mic & transition to CAPTURING
        paused_listeners = self._pause_active_wake_listener()

        # 3. Smart Auto-Ducking setup
        ducked = False
        pre_vol = 0.0
        pre_duck_volume: float | None = None
        duck_target = vol_cfg.target_app
        fallback = vol_cfg.fallback_to_master
        self._duck_base_volume = None
        self._duck_target_app = None
        self._volume_touched_by_command = False

        try:
            self._transition_state(VoiceState.CAPTURING, detail=source)
            self._play_chime("listen")

            if voice_cfg.ducking_enabled:
                try:
                    pre_state = self._audio_controller.get_state()
                    pre_vol = float(pre_state.volume)
                    pre_muted = bool(pre_state.muted)
                    if not pre_muted and pre_vol > voice_cfg.ducking_level:
                        self._audio_controller.set_volume(
                            voice_cfg.ducking_level,
                            target_app=duck_target,
                            fallback_to_master=fallback,
                        )
                        ducked = True
                        pre_duck_volume = pre_vol
                        self._duck_base_volume = pre_vol
                        self._duck_target_app = duck_target
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Auto-ducking failed prior to capture: %s", exc, exc_info=True)

            logger.info(
                "Voice listen started: source=%s ducked=%s pre_vol=%.2f",
                source,
                ducked,
                pre_vol,
            )

            # 4. Capture utterance PCM16
            capture_started = time.perf_counter()
            if source == "confirmation":
                capture_silence_ms = CONFIRM_CAPTURE_SILENCE_MS
                capture_max_ms = CONFIRM_CAPTURE_MAX_MS
            else:
                capture_silence_ms = voice_cfg.silence_timeout_ms
                capture_max_ms = voice_cfg.max_capture_ms
            pcm = self._audio_capture.capture_utterance(
                silence_timeout_ms=capture_silence_ms,
                max_capture_ms=capture_max_ms,
            )
            capture_duration_ms = (time.perf_counter() - capture_started) * 1000.0
            logger.info(
                "Voice capture finished: pcm_bytes=%d duration_ms=%.1f",
                len(pcm) if pcm else 0,
                capture_duration_ms,
            )

            # Restore ducked volume immediately after mic capture finishes so any
            # TTS prompt or spoken reply (e.g., CONFIRM prompt) plays at full volume.
            if ducked:
                try:
                    self._audio_controller.set_volume(
                        pre_vol,
                        target_app=duck_target,
                        fallback_to_master=fallback,
                    )
                    ducked = False
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "Failed to restore pre-ducking volume after capture: %s",
                        exc,
                        exc_info=True,
                    )
            if not pcm:
                next_state = (
                    VoiceState.AWAITING_CONFIRMATION
                    if source == "confirmation"
                    and self._policy.get_pending(self._clock_ms()) is not None
                    else self._idle_or_wake_state()
                )
                self._transition_state(next_state, detail="empty_audio")
                return None

            # 5. Transition to THINKING & run STT
            self._transition_state(VoiceState.THINKING)
            if not self._stt.is_loaded:
                self._stt.load(voice_cfg.whisper_model)

            result = self._stt.transcribe(
                pcm,
                sample_rate_hz=16000,
                language=voice_cfg.language,
            )
            transcript_evt = VoiceTranscriptEvent(
                text=result.text,
                language=result.language,
                confidence=float(result.confidence),
                latency_ms=float(result.latency_ms),
                timestamp_ms=self._clock_ms(),
            )
            with self._state_lock:
                self._last_transcript = transcript_evt
            self._publish(transcript_evt)
            logger.info(
                "Voice transcript ready: text=%r confidence=%.2f latency_ms=%.1f",
                result.text,
                float(result.confidence),
                float(result.latency_ms),
            )

            if not result.text or not has_alphanumeric(result.text):
                logger.info(
                    "Ignoring empty or punctuation-only voice transcript: %r",
                    result.text,
                )
                next_state = (
                    VoiceState.AWAITING_CONFIRMATION
                    if source == "confirmation"
                    and self._policy.get_pending(self._clock_ms()) is not None
                    else self._idle_or_wake_state()
                )
                self._transition_state(next_state, detail="empty_transcript")
                return None

            # 6. Process transcript (route, risk check, execute)
            return self.process_transcript(result.text, pre_duck_volume=pre_duck_volume)

        except Exception as exc:  # noqa: BLE001
            logger.warning("Voice listen cycle error: %s", exc, exc_info=True)
            self._play_chime("error")
            self._transition_state(VoiceState.ERROR, detail=str(exc))
            return self._record_and_publish_action(
                VoiceActionEvent(
                    transcript="",
                    tool_name="none",
                    risk=ActionRisk.SAFE,
                    status="failed",
                    summary="Voice cycle failed",
                    timestamp_ms=self._clock_ms(),
                    detail=str(exc),
                )
            )
        finally:
            if ducked and not self._volume_touched_by_command:
                try:
                    self._audio_controller.set_volume(
                        pre_vol,
                        target_app=duck_target,
                        fallback_to_master=fallback,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "Failed to restore pre-ducking volume: %s", exc, exc_info=True
                    )
            self._duck_base_volume = None
            self._duck_target_app = None
            self._volume_touched_by_command = False
            with self._state_lock:
                is_speaking_now = self._tts_speaking
                pending_confirm_listen = self._pending_followup_confirm_listen
            if (
                paused_listeners
                and not is_speaking_now
                and not pending_confirm_listen
                and not self._is_tts_speaking()
            ):
                self._resume_wake_listeners(paused_listeners)

    # ------------------------------------------------------------------
    # Transcript Processing, Confirmation & Execution
    # ------------------------------------------------------------------

    def trigger_text_command(self, text: str) -> VoiceActionEvent:
        """Process a typed text command (Web UI / tests without a microphone)."""
        with self._state_lock:
            language = self._config.voice.language
        transcript_evt = VoiceTranscriptEvent(
            text=text,
            language=language,
            confidence=1.0,
            latency_ms=0.0,
            timestamp_ms=self._clock_ms(),
        )
        with self._state_lock:
            self._last_transcript = transcript_evt
        self._publish(transcript_evt)
        return self.process_transcript(text)

    def process_transcript(
        self,
        text: str,
        *,
        pre_duck_volume: float | None = None,
    ) -> VoiceActionEvent:
        """Route a transcript, apply risk policy / confirmation, and execute SAFE tools."""
        if pre_duck_volume is not None:
            prev_duck_base = self._duck_base_volume
            self._duck_base_volume = float(pre_duck_volume)
            try:
                return self._process_transcript_impl(text)
            finally:
                self._duck_base_volume = prev_duck_base
        return self._process_transcript_impl(text)

    def _process_transcript_impl(self, text: str) -> VoiceActionEvent:
        now_ms = self._clock_ms()
        with self._state_lock:
            cfg = self._config
            was_awaiting = self._state == VoiceState.AWAITING_CONFIRMATION
        voice_cfg = cfg.voice

        # 0. Ignore empty or punctuation-only transcripts (e.g. ".", "...", "?")
        if not has_alphanumeric(text):
            logger.info("Ignoring empty or punctuation-only transcript: %r", text)
            action = self._record_and_publish_action(
                VoiceActionEvent(
                    transcript=text,
                    tool_name="none",
                    risk=ActionRisk.SAFE,
                    status="unmatched",
                    summary="Empty or punctuation-only transcript ignored",
                    timestamp_ms=now_ms,
                    detail="empty_transcript",
                )
            )
            if self._policy.get_pending(now_ms) is None:
                self._transition_state(self._idle_or_wake_state(), detail="empty_transcript")
            return action

        # 1. Check pending confirmation first
        pending = self._policy.get_pending(now_ms)
        if pending is None and was_awaiting:
            self._transition_state(self._idle_or_wake_state(), detail="confirmation_expired")

        if pending is not None:
            reply = parse_confirmation_reply(text)
            if reply in ("confirm", "cancel"):
                resolved = self._resolve_confirmation(reply, transcript_override=text)
                if resolved is not None:
                    return resolved

        # 2. Fast deterministic intent router, then optional LLM planner fallback
        plan = self._router.route(text, default_target_app=cfg.volume.target_app)
        if (
            plan is None
            and self._intent_planner is not None
            and self._intent_planner.is_available
        ):
            try:
                plan = self._intent_planner.plan(
                    text,
                    context={
                        "default_target_app": cfg.volume.target_app,
                        "language": voice_cfg.language,
                        "assistant_name": voice_cfg.assistant_name,
                    },
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("IntentPlannerPort.plan failed: %s", exc, exc_info=True)
                self._play_chime("error")
                action = self._record_and_publish_action(
                    VoiceActionEvent(
                        transcript=text,
                        tool_name="none",
                        risk=ActionRisk.SAFE,
                        status="failed",
                        summary="Intent planner error",
                        timestamp_ms=now_ms,
                        detail=str(exc),
                    )
                )
                self._transition_state(self._idle_or_wake_state())
                return action

        # 3. Unmatched utterance
        if plan is None:
            action = self._record_and_publish_action(
                VoiceActionEvent(
                    transcript=text,
                    tool_name="none",
                    risk=ActionRisk.SAFE,
                    status="unmatched",
                    summary="No matching voice command",
                    timestamp_ms=now_ms,
                )
            )
            if self._policy.get_pending(now_ms) is None:
                self._transition_state(self._idle_or_wake_state())
            return action

        # 4. Risk policy evaluation (fail-closed)
        risk = self._policy.evaluate_plan(plan)
        primary_tool = plan.calls[0].tool_name if plan.calls else "none"
        summary = "; ".join(call.summary for call in plan.calls) if plan.calls else "Empty plan"

        if risk is ActionRisk.BLOCKED:
            self._play_chime("error")
            action = self._record_and_publish_action(
                VoiceActionEvent(
                    transcript=text,
                    tool_name=primary_tool,
                    risk=ActionRisk.BLOCKED,
                    status="blocked",
                    summary=summary,
                    timestamp_ms=now_ms,
                    detail="Blocked by fail-closed risk policy",
                )
            )
            self._transition_state(self._idle_or_wake_state())
            return action

        if risk is ActionRisk.CONFIRM:
            confirm_timeout_ms = (
                max(voice_cfg.confirmation_timeout_ms, 12000)
                if self._auto_confirm_listen
                else voice_cfg.confirmation_timeout_ms
            )
            self._policy.stage_confirmation(
                plan,
                now_ms=now_ms,
                timeout_ms=confirm_timeout_ms,
            )
            self._play_chime("confirm")
            self._transition_state(VoiceState.AWAITING_CONFIRMATION, detail=summary)
            clean_summary = re.sub(r"\.exe\b", "", summary, flags=re.IGNORECASE).strip() or summary
            confirm_prompt = f"¿Confirmo {clean_summary.lower()}?"
            with self._state_lock:
                self._last_reply = confirm_prompt
            action = self._record_and_publish_action(
                VoiceActionEvent(
                    transcript=text,
                    tool_name=primary_tool,
                    risk=ActionRisk.CONFIRM,
                    status="awaiting_confirmation",
                    summary=summary,
                    timestamp_ms=now_ms,
                    detail=plan.spoken_response or confirm_prompt,
                )
            )
            if voice_cfg.tts_enabled and self._is_tts_available():
                self._speak(confirm_prompt, blocking=True)
                # Restage right after blocking TTS finishes so the user gets the full
                # confirmation window AFTER Numbana finishes asking.
                post_tts_now_ms = self._clock_ms()
                if self._policy.get_pending(post_tts_now_ms) is not None:
                    self._policy.stage_confirmation(
                        plan,
                        now_ms=post_tts_now_ms,
                        timeout_ms=confirm_timeout_ms,
                    )
                    if self.state != VoiceState.AWAITING_CONFIRMATION:
                        self._transition_state(VoiceState.AWAITING_CONFIRMATION, detail=summary)
            if (
                self._auto_confirm_listen
                and voice_cfg.enabled
                and self._policy.get_pending(self._clock_ms()) is not None
            ):
                if self._busy_lock.locked():
                    with self._state_lock:
                        self._pending_followup_confirm_listen = True
                else:
                    self._spawn_confirmation_listen()
            return action

        # Conversational reply (spoken-only plan with no tool calls, evaluated SAFE)
        if not plan.calls and plan.spoken_response.strip():
            spoken_reply = plan.spoken_response.strip()
            with self._state_lock:
                self._last_reply = spoken_reply
            action = self._record_and_publish_action(
                VoiceActionEvent(
                    transcript=text,
                    tool_name="conversation",
                    risk=ActionRisk.SAFE,
                    status="executed",
                    summary=spoken_reply,
                    timestamp_ms=now_ms,
                )
            )
            self._play_chime("success")
            self._transition_state(self._idle_or_wake_state())
            self._speak(spoken_reply)
            return action

        # ActionRisk.SAFE -> execute immediately
        try:
            ok, detail, last_detail, tool_details = self._execute_plan_with_details(
                plan,
                now_ms=now_ms,
            )
            if ok:
                action = self._record_and_publish_action(
                    VoiceActionEvent(
                        transcript=text,
                        tool_name=primary_tool,
                        risk=ActionRisk.SAFE,
                        status="executed",
                        summary=summary,
                        timestamp_ms=now_ms,
                        detail=detail,
                    )
                )
                self._play_chime("success")
                spoken_reply = self._select_spoken_reply(
                    plan=plan,
                    last_detail=last_detail,
                    detail=detail,
                    summary=summary,
                    tool_details=tool_details,
                )
                if spoken_reply:
                    with self._state_lock:
                        self._last_reply = spoken_reply
                self._transition_state(self._idle_or_wake_state())
                if spoken_reply:
                    self._speak(spoken_reply)
                return action

            self._play_chime("error")
            action = self._record_and_publish_action(
                VoiceActionEvent(
                    transcript=text,
                    tool_name=primary_tool,
                    risk=ActionRisk.SAFE,
                    status="failed",
                    summary=summary,
                    timestamp_ms=now_ms,
                    detail=detail,
                )
            )
            self._transition_state(self._idle_or_wake_state())
            if detail:
                self._speak(detail)
            return action
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Failed executing voice plan (%s): %s", primary_tool, exc, exc_info=True
            )
            self._play_chime("error")
            err_detail = str(exc)
            action = self._record_and_publish_action(
                VoiceActionEvent(
                    transcript=text,
                    tool_name=primary_tool,
                    risk=ActionRisk.SAFE,
                    status="failed",
                    summary=summary,
                    timestamp_ms=now_ms,
                    detail=err_detail,
                )
            )
            self._transition_state(self._idle_or_wake_state())
            if err_detail:
                self._speak(err_detail)
            return action

    def resolve_pending_confirmation(
        self,
        decision: Literal["confirm", "cancel"],
    ) -> VoiceActionEvent | None:
        """Confirm or cancel a staged confirmation plan (for Web UI confirmation buttons)."""
        return self._resolve_confirmation(decision, transcript_override=None)

    def _resolve_confirmation(
        self,
        decision: Literal["confirm", "cancel"],
        *,
        transcript_override: str | None,
    ) -> VoiceActionEvent | None:
        now_ms = self._clock_ms()
        resolution, plan = self._policy.resolve_confirmation(decision, now_ms=now_ms)

        if resolution == "none":
            return None

        if resolution == "expired":
            self._transition_state(self._idle_or_wake_state(), detail="confirmation_expired")
            return None

        assert plan is not None
        primary_tool = plan.calls[0].tool_name if plan.calls else "none"
        summary = "; ".join(call.summary for call in plan.calls) if plan.calls else ""
        transcript = transcript_override if transcript_override is not None else plan.transcript

        if resolution == "cancelled":
            with self._state_lock:
                self._last_reply = "Cancelado."
            action = self._record_and_publish_action(
                VoiceActionEvent(
                    transcript=transcript,
                    tool_name=primary_tool,
                    risk=ActionRisk.CONFIRM,
                    status="cancelled",
                    summary=summary,
                    timestamp_ms=now_ms,
                    detail="Confirmation cancelled",
                )
            )
            self._transition_state(self._idle_or_wake_state())
            self._speak("Cancelado.")
            return action

        # resolution == "confirmed"
        try:
            ok, detail, last_detail = self._execute_plan_with_last_detail(plan, now_ms=now_ms)
            if ok:
                action = self._record_and_publish_action(
                    VoiceActionEvent(
                        transcript=transcript,
                        tool_name=primary_tool,
                        risk=ActionRisk.CONFIRM,
                        status="confirmed",
                        summary=summary,
                        timestamp_ms=now_ms,
                        detail=detail,
                    )
                )
                self._play_chime("success")
                spoken_reply = self._select_confirmed_spoken_reply(
                    plan=plan,
                    last_detail=last_detail,
                    detail=detail,
                )
                if spoken_reply:
                    with self._state_lock:
                        self._last_reply = spoken_reply
                self._transition_state(self._idle_or_wake_state())
                if spoken_reply:
                    self._speak(spoken_reply)
                return action

            self._play_chime("error")
            action = self._record_and_publish_action(
                VoiceActionEvent(
                    transcript=transcript,
                    tool_name=primary_tool,
                    risk=ActionRisk.CONFIRM,
                    status="failed",
                    summary=summary,
                    timestamp_ms=now_ms,
                    detail=detail,
                )
            )
            self._transition_state(self._idle_or_wake_state())
            if detail:
                self._speak(detail)
            return action
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Confirmed plan execution failed (%s): %s", primary_tool, exc, exc_info=True
            )
            self._play_chime("error")
            err_detail = str(exc)
            action = self._record_and_publish_action(
                VoiceActionEvent(
                    transcript=transcript,
                    tool_name=primary_tool,
                    risk=ActionRisk.CONFIRM,
                    status="failed",
                    summary=summary,
                    timestamp_ms=now_ms,
                    detail=err_detail,
                )
            )
            self._transition_state(self._idle_or_wake_state())
            if err_detail:
                self._speak(err_detail)
            return action

    def _execute_plan(self, plan: ActionPlan, *, now_ms: int) -> tuple[bool, str]:
        all_ok, joined_detail, _last_detail = self._execute_plan_with_last_detail(
            plan,
            now_ms=now_ms,
        )
        return (all_ok, joined_detail)

    def _execute_plan_with_last_detail(
        self,
        plan: ActionPlan,
        *,
        now_ms: int,
    ) -> tuple[bool, str, str]:
        all_ok, joined_detail, last_detail, _tool_details = self._execute_plan_with_details(
            plan,
            now_ms=now_ms,
        )
        return (all_ok, joined_detail, last_detail)

    def _execute_plan_with_details(
        self,
        plan: ActionPlan,
        *,
        now_ms: int,
    ) -> tuple[bool, str, str, list[tuple[str, str]]]:
        all_ok = True
        details: list[str] = []
        last_detail = ""
        tool_details: list[tuple[str, str]] = []
        for call in plan.calls:
            ok, call_detail = self._execute_tool_call(call, now_ms=now_ms)
            if not ok:
                all_ok = False
            if call_detail:
                details.append(call_detail)
                last_detail = call_detail
                tool_details.append((call.tool_name, call_detail))
        return (all_ok, "; ".join(details), last_detail, tool_details)

    @staticmethod
    def _select_confirmed_spoken_reply(
        *,
        plan: ActionPlan,
        last_detail: str,
        detail: str,
    ) -> str:
        candidate = (last_detail or detail).strip()
        spanish_prefixes = (
            "Cerrando ",
            "No hay ",
            "Bloqueando",
            "Suspendiendo",
            "Reiniciando",
            "Apagando",
            "Listo",
        )
        if candidate and candidate.startswith(spanish_prefixes):
            return candidate
        plan_spoken = plan.spoken_response.strip()
        if plan_spoken and not plan_spoken.startswith("¿") and not plan_spoken.endswith("?"):
            return plan_spoken
        return "Listo."

    def _spawn_confirmation_listen(self) -> bool:
        with self._state_lock:
            enabled = bool(self._config.voice.enabled)
        if not enabled:
            return False
        if self._policy.get_pending(self._clock_ms()) is None:
            return False
        return self.trigger_listen_async(source="confirmation")

    def _consume_followup_confirm_listen(self) -> None:
        with self._state_lock:
            should_listen = self._pending_followup_confirm_listen
            self._pending_followup_confirm_listen = False
            enabled = bool(self._config.voice.enabled)
        if not should_listen:
            return
        if not enabled:
            self._resume_active_wake_listener()
            return
        if not self._spawn_confirmation_listen():
            self._resume_active_wake_listener()

    @staticmethod
    def _select_spoken_reply(
        *,
        plan: ActionPlan,
        last_detail: str,
        detail: str,
        summary: str,
        tool_details: Sequence[tuple[str, str]] = (),
    ) -> str:
        # Dynamic-outcome tools like play_media resolve the real track/artist or search
        # fallback at execution time; always speak that factual outcome rather than the
        # planner's optimistic pre-execution response.
        stub_media_details = {
            "play_media acknowledged",
            "play_media executed",
            "play_media ok",
        }
        for tool_name, call_detail in reversed(tool_details):
            cleaned_detail = call_detail.strip()
            if (
                tool_name == "play_media"
                and cleaned_detail
                and cleaned_detail.lower() not in stub_media_details
            ):
                return cleaned_detail
            if tool_name in {"open_url", "open_app"} and cleaned_detail.startswith("No encontré "):
                return cleaned_detail

        generic_query_placeholders = {
            "Consultando información del sistema.",
            "Leyendo el portapapeles.",
        }
        plan_spoken = plan.spoken_response.strip()
        if plan_spoken and plan_spoken not in generic_query_placeholders:
            return plan_spoken
        return (last_detail or detail or plan_spoken or summary).strip()

    def _execute_tool_call(self, call: ToolCall, *, now_ms: int) -> tuple[bool, str]:
        with self._state_lock:
            cfg = self._config

        vol_cfg = cfg.volume
        target = str(call.args.get("target_app") or vol_cfg.target_app)
        fallback = vol_cfg.fallback_to_master
        name = call.tool_name

        if name == "set_volume":
            level_percent = float(call.args["level_percent"])
            level_scalar = max(0.0, min(1.0, round(level_percent / 100.0, 4)))
            self._audio_controller.set_volume(
                level_scalar,
                target_app=target,
                fallback_to_master=fallback,
            )
            self._volume_touched_by_command = True
            self._duck_base_volume = level_scalar
            return (True, f"volume={level_scalar:.2f} ({target})")

        if name == "adjust_volume":
            delta_percent = float(call.args["delta_percent"])
            base_vol = self._resolve_base_volume(target, default_target=vol_cfg.target_app)
            new_vol = max(0.0, min(1.0, round(base_vol + (delta_percent / 100.0), 4)))
            self._audio_controller.set_volume(
                new_vol,
                target_app=target,
                fallback_to_master=fallback,
            )
            self._volume_touched_by_command = True
            self._duck_base_volume = new_vol
            return (True, f"volume={new_vol:.2f} ({target})")

        if name == "set_mute":
            muted = bool(call.args["muted"])
            self._audio_controller.set_mute(
                muted,
                target_app=target,
                fallback_to_master=fallback,
            )
            self._volume_touched_by_command = True
            return (True, f"muted={muted} ({target})")

        if name == "toggle_mute":
            self._audio_controller.toggle_mute(
                target_app=target,
                fallback_to_master=fallback,
            )
            self._volume_touched_by_command = True
            return (True, f"toggle_mute ({target})")

        if name == "media_command":
            raw_cmd = str(call.args["command"])
            cmd = MediaCommand[raw_cmd]
            event = MediaCommandEvent(
                timestamp_ms=now_ms,
                command=cmd,
                source_gesture=GestureType.NONE,
                target_app=target,
            )
            result = self._command_dispatcher.dispatch(event)
            return (True, f"{cmd.value} via {result.routed_via}")

        if name == "seek_relative":
            delta_seconds = float(call.args["delta_seconds"])
            span = max(float(cfg.thresholds.seek_scrub_span_seconds), 1.0)
            norm_delta = max(-1.0, min(1.0, delta_seconds / span))

            self._command_dispatcher.dispatch(
                SeekScrubEvent(
                    phase="start",
                    delta_seconds=0.0,
                    normalized_delta=0.0,
                    timestamp_ms=now_ms,
                    target_app=target,
                )
            )
            move_result = self._command_dispatcher.dispatch(
                SeekScrubEvent(
                    phase="move",
                    delta_seconds=delta_seconds,
                    normalized_delta=norm_delta,
                    timestamp_ms=now_ms,
                    target_app=target,
                )
            )
            self._command_dispatcher.dispatch(
                SeekScrubEvent(
                    phase="end",
                    delta_seconds=delta_seconds,
                    normalized_delta=norm_delta,
                    timestamp_ms=now_ms,
                    target_app=target,
                )
            )
            return (True, f"seek={delta_seconds:+.1f}s via {move_result.routed_via}")

        # Phase 3 Windows OS tools via OSActionExecutorPort
        if self._os_executor is not None and self._os_executor.supports(name):
            res = self._os_executor.execute_tool(name, call.args)
            return (bool(res.ok), str(res.message))

        # Custom / extended tool handler hook (e.g., confirmed OS actions)
        handler = self._tool_handlers.get(name)
        if handler is not None:
            result_detail = handler(call)
            return (True, str(result_detail) if result_detail is not None else f"{name} executed")

        logger.info("No runtime handler registered for approved voice tool %r", name)
        return (True, f"{name} acknowledged")

    def _resolve_base_volume(self, target: str, *, default_target: str) -> float:
        """Use pre-ducking volume when adjusting during auto-ducking instead of ducked level."""
        if self._duck_base_volume is not None and (
            target == self._duck_target_app or target == default_target
        ):
            return self._duck_base_volume

        state = self._audio_controller.get_state()
        target_norm = target.strip().lower()
        if (
            target_norm
            and target_norm != "master"
            and target_norm != state.effective_target.strip().lower()
        ):
            for session in state.available_sessions:
                if session.process_name.strip().lower() == target_norm:
                    return float(session.volume)

        if self._duck_base_volume is not None:
            return self._duck_base_volume
        return float(state.volume)

    # ------------------------------------------------------------------
    # Status & Introspection
    # ------------------------------------------------------------------

    def on_tts_speaking_changed(self, speaking: bool) -> None:
        """Anti-echo hook: pause active wake listener while Numbana speaks, resume after."""
        with self._state_lock:
            enabled = bool(self._config.voice.enabled)
            self._tts_speaking = bool(speaking)

        if speaking:
            self._pause_active_wake_listener()
            if enabled:
                self._transition_state(VoiceState.SPEAKING)
            return

        if not self._busy_lock.locked():
            self._resume_active_wake_listener()
            if enabled:
                pending = self._policy.get_pending(self._clock_ms())
                if pending is not None:
                    self._transition_state(VoiceState.AWAITING_CONFIRMATION)
                else:
                    self._transition_state(self._idle_or_wake_state())

    def get_status(self) -> dict[str, Any]:
        """Return a JSON-serializable snapshot of voice assistant configuration and state."""
        now_ms = self._clock_ms()
        pending = self._policy.get_pending(now_ms)
        with self._state_lock:
            if pending is None and self._state == VoiceState.AWAITING_CONFIRMATION:
                self._state = self._idle_or_wake_state()
            cfg = self._config.voice
            current_state = self._state
            last_transcript = self._last_transcript
            last_action = self._last_action
            last_reply = self._last_reply

        return {
            "enabled": bool(cfg.enabled),
            "state": current_state.value,
            "assistant_name": cfg.assistant_name,
            "stt_available": self._is_stt_available(),
            "mic_available": self._is_mic_available(),
            "ptt_hotkey": cfg.ptt_hotkey,
            "language": cfg.language,
            "whisper_model": cfg.whisper_model,
            "stt_provider": cfg.stt_provider,
            "groq_api_key_set": bool(
                cfg.groq_api_key or os.environ.get("GROQ_API_KEY", "").strip()
            ),
            "spotify_credentials_set": bool(
                (cfg.spotify_client_id or os.environ.get("SPOTIFY_CLIENT_ID", "").strip())
                and (
                    cfg.spotify_client_secret or os.environ.get("SPOTIFY_CLIENT_SECRET", "").strip()
                )
            ),
            "input_device": cfg.input_device,
            "ducking_enabled": bool(cfg.ducking_enabled),
            "wake_word_enabled": bool(cfg.wake_word_enabled),
            "wake_word": cfg.wake_word,
            "wake_word_mode": cfg.wake_word_mode,
            "wake_word_threshold": float(cfg.wake_word_threshold),
            "wake_word_available": self._is_wakeword_available(),
            "mic_rms_threshold": float(cfg.mic_rms_threshold),
            "mic_gain": float(cfg.mic_gain),
            "tts_enabled": bool(cfg.tts_enabled),
            "tts_voice": cfg.tts_voice,
            "tts_available": self._is_tts_available(),
            "llm_available": self._is_llm_available(),
            "llm_provider": cfg.llm_provider,
            "os_actions_available": self._os_executor is not None,
            "last_transcript": _serialize_transcript(last_transcript),
            "last_action": _serialize_action(last_action),
            "last_reply": last_reply,
            "pending_confirmation": _serialize_pending_plan(pending),
        }

    # ------------------------------------------------------------------
    # Internal Helpers
    # ------------------------------------------------------------------

    def _is_mic_available(self) -> bool:
        try:
            return bool(self._audio_capture.is_available)
        except Exception:  # noqa: BLE001
            return False

    def _is_stt_available(self) -> bool:
        try:
            if hasattr(self._stt, "is_available"):
                return bool(self._stt.is_available)
            return bool(self._stt.is_loaded)
        except Exception:  # noqa: BLE001
            return False

    @staticmethod
    def _is_listener_available(listener: Any | None) -> bool:
        if listener is None:
            return False
        try:
            return bool(listener.is_available)
        except Exception:  # noqa: BLE001
            return False

    def _is_wakeword_available(self) -> bool:
        with self._state_lock:
            mode = self._config.voice.wake_word_mode
        if mode == "off":
            return False
        if mode == "numbana" and self._numbana_listener is not None:
            return self._is_listener_available(self._numbana_listener)
        if mode == "openwakeword":
            return self._is_listener_available(self._wakeword_listener)
        return self._is_listener_available(self._wakeword_listener)

    def _is_tts_available(self) -> bool:
        if self._tts is None:
            return False
        try:
            return bool(self._tts.is_available)
        except Exception:  # noqa: BLE001
            return False

    def _is_tts_speaking(self) -> bool:
        if self._tts is None:
            return False
        try:
            return bool(getattr(self._tts, "is_speaking", False))
        except Exception:  # noqa: BLE001
            return False

    def _is_llm_available(self) -> bool:
        if self._intent_planner is None:
            return False
        try:
            return bool(self._intent_planner.is_available)
        except Exception:  # noqa: BLE001
            return False

    def _idle_or_wake_state(self) -> VoiceState:
        with self._state_lock:
            voice_cfg = self._config.voice
        if not voice_cfg.enabled:
            return VoiceState.OFF
        if voice_cfg.wake_word_enabled and voice_cfg.wake_word_mode != "off":
            for listener in (self._numbana_listener, self._wakeword_listener):
                if listener is None:
                    continue
                try:
                    if listener.is_running:
                        return VoiceState.LISTENING_WAKE
                except Exception:  # noqa: BLE001
                    pass
        return VoiceState.IDLE

    def _configure_numbana_listener(self, listener: Any, voice_cfg: VoiceConfig) -> None:
        if hasattr(listener, "configure"):
            try:
                listener.configure(
                    assistant_name=voice_cfg.assistant_name,
                    device=voice_cfg.input_device,
                    rms_threshold=voice_cfg.mic_rms_threshold,
                    pre_gain=voice_cfg.mic_gain,
                    language=voice_cfg.language,
                )
                return
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to configure Numbana listener: %s", exc)
        if hasattr(listener, "reconfigure"):
            try:
                listener.reconfigure(
                    assistant_name=voice_cfg.assistant_name,
                    device=voice_cfg.input_device,
                    rms_threshold=voice_cfg.mic_rms_threshold,
                    pre_gain=voice_cfg.mic_gain,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to reconfigure Numbana listener: %s", exc)

    def _reconfigure_openwakeword_listener(self, listener: Any, voice_cfg: VoiceConfig) -> None:
        if not hasattr(listener, "reconfigure"):
            return
        try:
            listener.reconfigure(
                wake_word=voice_cfg.wake_word,
                threshold=voice_cfg.wake_word_threshold,
                pre_gain=voice_cfg.mic_gain,
                device=voice_cfg.input_device,
            )
        except TypeError:
            try:
                listener.reconfigure(
                    wake_word=voice_cfg.wake_word,
                    device=voice_cfg.input_device,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to reconfigure wake-word listener: %s", exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to reconfigure wake-word listener: %s", exc)

    def _sync_wakeword_listener(self, voice_cfg: VoiceConfig) -> VoiceState:
        if not voice_cfg.enabled:
            self._stop_all_wake_listeners()
            return VoiceState.OFF

        if not voice_cfg.wake_word_enabled or voice_cfg.wake_word_mode == "off":
            self._stop_all_wake_listeners()
            return VoiceState.IDLE

        mode = voice_cfg.wake_word_mode
        if mode == "numbana" and self._numbana_listener is not None:
            self._stop_openwakeword_listener()
            listener = self._numbana_listener
            self._configure_numbana_listener(listener, voice_cfg)
            if self._is_listener_available(listener):
                try:
                    if listener.is_running:
                        return VoiceState.LISTENING_WAKE
                    if bool(
                        listener.start(
                            self._on_numbana_standalone_wake,
                            on_inline_command=self._on_numbana_inline_command,
                        )
                    ):
                        return VoiceState.LISTENING_WAKE
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Failed to start Numbana continuous listener: %s", exc)
            self._stop_numbana_listener()
            return VoiceState.IDLE

        if (
            mode == "openwakeword" or (mode == "numbana" and self._numbana_listener is None)
        ) and self._wakeword_listener is not None:
            self._stop_numbana_listener()
            listener = self._wakeword_listener
            self._reconfigure_openwakeword_listener(listener, voice_cfg)
            if self._is_listener_available(listener):
                try:
                    if listener.is_running:
                        return VoiceState.LISTENING_WAKE
                    if bool(listener.start(self._on_wakeword_detected)):
                        return VoiceState.LISTENING_WAKE
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Failed to start wake-word listener: %s", exc)
            self._stop_openwakeword_listener()
            return VoiceState.IDLE

        self._stop_all_wake_listeners()
        return VoiceState.IDLE

    def _pause_active_wake_listener(self) -> list[Any]:
        paused: list[Any] = []
        for listener in (self._numbana_listener, self._wakeword_listener):
            if listener is None:
                continue
            try:
                if listener.is_running:
                    listener.pause()
                    paused.append(listener)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to pause wake-word listener: %s", exc)
        return paused

    def _resume_wake_listeners(self, listeners: list[Any]) -> None:
        for listener in listeners:
            try:
                if listener.is_running:
                    listener.resume()
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to resume wake-word listener: %s", exc)

    def _resume_active_wake_listener(self) -> None:
        with self._state_lock:
            voice_cfg = self._config.voice
        if (
            not voice_cfg.enabled
            or not voice_cfg.wake_word_enabled
            or voice_cfg.wake_word_mode == "off"
        ):
            return
        for listener in (self._numbana_listener, self._wakeword_listener):
            if listener is None:
                continue
            try:
                if listener.is_running:
                    listener.resume()
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to resume wake-word listener: %s", exc)

    def _on_wakeword_detected(self, model_name: str, score: float) -> None:
        logger.info("Wake word detected: model=%s score=%.3f", model_name, float(score))
        self.trigger_listen_async(source=f"wakeword:{model_name}")

    def _on_numbana_standalone_wake(self, name: str, score: float) -> None:
        logger.info("Numbana standalone wake detected: name=%s score=%.3f", name, float(score))
        with self._state_lock:
            voice_cfg = self._config.voice
            should_greet = bool(voice_cfg.enabled and voice_cfg.tts_enabled)
        if should_greet and self._is_tts_available():

            def _greet_and_listen() -> None:
                self._speak("¿Sí, dime?", blocking=True)
                self.trigger_listen_async(source="numbana_wake")

            threading.Thread(
                target=_greet_and_listen,
                name="NumbanaWakeGreeting",
                daemon=True,
            ).start()
            return
        self.trigger_listen_async(source="numbana_wake")

    def _on_numbana_inline_command(self, command_text: str, full_transcript: str) -> None:
        cleaned = str(command_text or "").strip()
        if not cleaned or not has_alphanumeric(cleaned):
            return
        with self._state_lock:
            if not self._config.voice.enabled:
                return
            language = self._config.voice.language

        if not self._busy_lock.acquire(blocking=False):
            return

        def _run_inline() -> None:
            try:
                self._transition_state(VoiceState.THINKING, detail="numbana_inline")
                transcript_evt = VoiceTranscriptEvent(
                    text=str(full_transcript or cleaned).strip(),
                    language=language,
                    confidence=1.0,
                    latency_ms=0.0,
                    timestamp_ms=self._clock_ms(),
                )
                with self._state_lock:
                    self._last_transcript = transcript_evt
                self._publish(transcript_evt)
                self.process_transcript(cleaned)
            except Exception as exc:  # noqa: BLE001
                logger.exception("Unhandled error in Numbana inline command worker: %s", exc)
                self._play_chime("error")
                self._transition_state(VoiceState.ERROR, detail=str(exc))
            finally:
                self._busy_lock.release()
                self._consume_followup_confirm_listen()

        worker = threading.Thread(
            target=_run_inline,
            name="NumbanaInlineCommandWorker",
            daemon=True,
        )
        with self._state_lock:
            self._worker_thread = worker
        worker.start()

    def _stop_openwakeword_listener(self) -> None:
        listener = self._wakeword_listener
        if listener is None:
            return
        try:
            if listener.is_running:
                listener.stop()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to stop wake-word listener: %s", exc)

    def _stop_numbana_listener(self) -> None:
        listener = self._numbana_listener
        if listener is None:
            return
        try:
            if listener.is_running:
                listener.stop()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to stop Numbana continuous listener: %s", exc)

    def _stop_all_wake_listeners(self) -> None:
        self._stop_openwakeword_listener()
        self._stop_numbana_listener()

    def _stop_wakeword_listener(self) -> None:
        self._stop_all_wake_listeners()

    def _stop_tts(self) -> None:
        if self._tts is None:
            return
        try:
            self._tts.stop()
        except Exception as exc:  # noqa: BLE001
            logger.debug("tts.stop raised on stop: %s", exc)

    def _stop_os_executor(self) -> None:
        executor = self._os_executor
        if executor is None:
            return
        try:
            executor.stop()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to stop OS action executor: %s", exc)

    def _play_chime(self, kind: Literal["listen", "success", "confirm", "error"]) -> None:
        chime = self._chime_player
        if chime is None:
            return
        fn = getattr(chime, f"play_{kind}", None) or getattr(chime, f"play_{kind}_chime", None)
        if callable(fn):
            try:
                fn()
            except Exception as exc:  # noqa: BLE001
                logger.debug("Chime playback (%s) failed: %s", kind, exc)

    def _resolve_warmup_target_stt(self, voice_cfg: VoiceConfig) -> Any | None:
        if getattr(self._stt, "should_warmup_local", True) and self._is_stt_available():
            return self._stt
        if voice_cfg.wake_word_enabled and voice_cfg.wake_word_mode == "numbana":
            for candidate in (
                getattr(self._numbana_listener, "_stt", None),
                getattr(self._stt, "local_stt", None),
            ):
                if candidate is not None and bool(getattr(candidate, "is_available", False)):
                    return candidate
        return None

    def _maybe_schedule_warmup(self) -> None:
        """Pre-warm STT on a background daemon thread when ``auto_warmup=True``."""
        if not self._auto_warmup:
            return
        with self._state_lock:
            if not self._running or not self._config.voice.enabled:
                return
            voice_cfg = self._config.voice
            if self._warmup_thread is not None and self._warmup_thread.is_alive():
                return
            model_name = voice_cfg.whisper_model

        target_stt = self._resolve_warmup_target_stt(voice_cfg)
        if target_stt is None:
            return
        try:
            if target_stt.is_loaded:
                return
        except Exception:  # noqa: BLE001
            return

        with self._state_lock:
            if not self._running or not self._config.voice.enabled:
                return
            if self._warmup_thread is not None and self._warmup_thread.is_alive():
                return
            thread = threading.Thread(
                target=self._run_stt_warmup,
                args=(target_stt, model_name),
                name="VoiceSTTWarmup",
                daemon=True,
            )
            self._warmup_thread = thread
        thread.start()

    def _run_stt_warmup(self, target_stt: Any, model_name: str) -> None:
        try:
            with self._state_lock:
                if not self._running or not self._config.voice.enabled:
                    return
            if not target_stt.is_loaded:
                target_stt.load(model_name)
            with self._state_lock:
                still_running = self._running
            if not still_running and hasattr(target_stt, "unload"):
                target_stt.unload()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Background STT warmup failed for model=%s: %s", model_name, exc)

    def _maybe_schedule_tts_prewarm(self) -> None:
        """Pre-warm short neural TTS clips in RAM on a daemon thread when ``auto_warmup=True``."""
        if not self._auto_warmup:
            return
        with self._state_lock:
            if (
                not self._running
                or not self._config.voice.enabled
                or not self._config.voice.tts_enabled
            ):
                return
            if self._tts_warmup_thread is not None and self._tts_warmup_thread.is_alive():
                return
        tts = self._tts
        if tts is None or not hasattr(tts, "prewarm_phrases") or not self._is_tts_available():
            return
        with self._state_lock:
            if (
                not self._running
                or not self._config.voice.enabled
                or not self._config.voice.tts_enabled
            ):
                return
            if self._tts_warmup_thread is not None and self._tts_warmup_thread.is_alive():
                return
            thread = threading.Thread(
                target=self._run_tts_prewarm,
                args=(tts,),
                name="VoiceTTSPrewarm",
                daemon=True,
            )
            self._tts_warmup_thread = thread
        thread.start()

    def _run_tts_prewarm(self, tts: Any) -> None:
        try:
            with self._state_lock:
                if (
                    not self._running
                    or not self._config.voice.enabled
                    or not self._config.voice.tts_enabled
                ):
                    return
            tts.prewarm_phrases(DEFAULT_TTS_PREWARM_PHRASES)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Background TTS prewarm failed: %s", exc)

    def _on_hotkey_triggered(self) -> None:
        self.trigger_listen_async(source="hotkey")

    def _start_hotkey_listener(self, hotkey: str) -> None:
        if self._hotkey_listener is None:
            return
        try:
            self._hotkey_listener.start(hotkey, self._on_hotkey_triggered)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to start hotkey listener (%s): %s", hotkey, exc)

    def _stop_hotkey_listener(self) -> None:
        if self._hotkey_listener is None:
            return
        try:
            if self._hotkey_listener.is_running:
                self._hotkey_listener.stop()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to stop hotkey listener: %s", exc)

    def _update_hotkey_listener(self, hotkey: str) -> None:
        if self._hotkey_listener is None:
            return
        try:
            if self._hotkey_listener.is_running:
                self._hotkey_listener.update_hotkey(hotkey)
            else:
                self._hotkey_listener.start(hotkey, self._on_hotkey_triggered)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to update hotkey listener (%s): %s", hotkey, exc)

    def _speak(self, text: str, *, blocking: bool = False) -> None:
        cleaned = str(text or "").strip()
        if not cleaned:
            return
        with self._state_lock:
            voice_cfg = self._config.voice
            tts_enabled = bool(voice_cfg.tts_enabled)
            language = voice_cfg.language
        if not tts_enabled or self._tts is None or not self._is_tts_available():
            return
        with self._state_lock:
            self._last_reply = cleaned
        try:
            try:
                self._tts.speak(cleaned, language=language, blocking=blocking)
            except TypeError:
                self._tts.speak(cleaned, language=language)
        except Exception as exc:  # noqa: BLE001
            logger.debug("TTS speak failed: %s", exc)

    def _maybe_speak(self, text: str, tts_enabled: bool, language: str) -> None:
        if not tts_enabled:
            return
        _ = language
        self._speak(text, blocking=False)

    def _transition_state(self, new_state: VoiceState, detail: str = "") -> VoiceStateEvent | None:
        with self._state_lock:
            prev = self._state
            if prev == new_state and not detail:
                return None
            self._state = new_state
        evt = VoiceStateEvent(
            previous_state=prev,
            current_state=new_state,
            timestamp_ms=self._clock_ms(),
            detail=detail,
        )
        self._publish(evt)
        return evt

    def _record_and_publish_action(self, event: VoiceActionEvent) -> VoiceActionEvent:
        if event.status == "failed" and event.detail:
            logger.warning(
                "Voice action outcome: status=%s tool_name=%s summary=%r detail=%r",
                event.status,
                event.tool_name,
                event.summary,
                event.detail,
            )
        else:
            logger.info(
                "Voice action outcome: status=%s tool_name=%s summary=%r",
                event.status,
                event.tool_name,
                event.summary,
            )
        with self._state_lock:
            self._last_action = event
        self._publish(event)
        return event

    def _publish(self, event: VoiceDomainEvent) -> None:
        pub = self._event_publisher
        if pub is None:
            return
        try:
            if hasattr(pub, "publish_voice_event"):
                pub.publish_voice_event(event)
            elif hasattr(pub, "publish_event"):
                pub.publish_event(event)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Voice event publisher raised: %s", exc)

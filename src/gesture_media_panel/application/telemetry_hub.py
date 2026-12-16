"""Thread-safe TelemetryHub with zero-client short-circuit, drop-oldest, and LatestJpegSlot."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, fields
from typing import Any

from gesture_media_panel.domain.events import (
    DomainEvent,
    GestureEvent,
    HandFrame,
    MediaCommandEvent,
    SeekScrubEvent,
    SystemStatusEvent,
    VolumeDeltaEvent,
    VolumeSetEvent,
)
from gesture_media_panel.domain.models import (
    AppConfig,
    AudioState,
    FSMState,
    GestureThresholds,
    GestureType,
    NowPlayingTrack,
    SystemHealthState,
)
from gesture_media_panel.domain.voice_events import (
    VoiceActionEvent,
    VoiceDomainEvent,
    VoiceStateEvent,
    VoiceTranscriptEvent,
)
from gesture_media_panel.domain.voice_models import VoiceState

logger = logging.getLogger(__name__)

PROTOCOL_VERSION: str = "1.0"
DEFAULT_TELEMETRY_QUEUE_SIZE: int = 4
DEFAULT_CONTROL_QUEUE_SIZE: int = 32
DEFAULT_SUBSCRIPTIONS: frozenset[str] = frozenset(
    {
        "telemetry/landmarks",
        "event/gesture",
        "state/snapshot",
        "media/now_playing",
    }
)
_MAX_RECORDED_ROUTES: int = 64

JsonDumpsFn = Callable[[Any], str]
StateListenerFn = Callable[[SystemHealthState, FSMState], None]


def _compact_json_dumps(obj: Any) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


def _put_drop_oldest(queue: asyncio.Queue[str], item: str) -> bool:
    """Insert into a bounded asyncio.Queue on its owning loop, dropping oldest when full."""
    dropped = False
    while queue.full():
        try:
            queue.get_nowait()
            dropped = True
        except asyncio.QueueEmpty:
            break
    try:
        queue.put_nowait(item)
    except asyncio.QueueFull:
        return True
    return dropped


def _serialize_app_config(config: AppConfig) -> dict[str, Any]:
    return {
        "schema_version": config.schema_version,
        "host": config.host,
        "port": config.port,
        "camera": {
            "device_index": config.camera.device_index,
            "width": config.camera.width,
            "height": config.camera.height,
            "mirror_x": config.camera.mirror_x,
            "idle_fps": config.camera.idle_fps,
            "active_fps": config.camera.active_fps,
            "idle_downgrade_ms": config.camera.idle_downgrade_ms,
            "min_detection_confidence": config.camera.min_detection_confidence,
            "min_presence_confidence": config.camera.min_presence_confidence,
            "min_tracking_confidence": config.camera.min_tracking_confidence,
        },
        "volume": {
            "target_app": config.volume.target_app,
            "fallback_to_master": config.volume.fallback_to_master,
            "vertical_span": config.volume.vertical_span,
            "deadzone_y": config.volume.deadzone_y,
            "min_step_scalar": config.volume.min_step_scalar,
            "min_emit_interval_ms": config.volume.min_emit_interval_ms,
        },
        "thresholds": {
            f.name: getattr(config.thresholds, f.name) for f in fields(GestureThresholds)
        },
        "gesture_map": {
            gesture.value: command.value for gesture, command in config.gesture_map.items()
        },
        "allowed_extension_origins": list(config.allowed_extension_origins),
        "voice": {
            "enabled": config.voice.enabled,
            "wake_word_enabled": config.voice.wake_word_enabled,
            "wake_word": config.voice.wake_word,
            "ptt_hotkey": config.voice.ptt_hotkey,
            "language": config.voice.language,
            "whisper_model": config.voice.whisper_model,
            "ducking_enabled": config.voice.ducking_enabled,
            "ducking_level": config.voice.ducking_level,
            "silence_timeout_ms": config.voice.silence_timeout_ms,
            "max_capture_ms": config.voice.max_capture_ms,
            "confirmation_timeout_ms": config.voice.confirmation_timeout_ms,
            "llm_provider": config.voice.llm_provider,
            "llm_model": config.voice.llm_model,
            "llm_base_url": config.voice.llm_base_url,
            "tts_enabled": config.voice.tts_enabled,
            "stt_provider": config.voice.stt_provider,
            "groq_api_key_set": bool(config.voice.groq_api_key),
            "groq_stt_model": config.voice.groq_stt_model,
            "input_device": config.voice.input_device,
            "assistant_name": config.voice.assistant_name,
            "tts_voice": config.voice.tts_voice,
            "wake_word_mode": config.voice.wake_word_mode,
            "wake_word_threshold": config.voice.wake_word_threshold,
            "mic_rms_threshold": config.voice.mic_rms_threshold,
            "mic_gain": config.voice.mic_gain,
            "spotify_client_id": config.voice.spotify_client_id,
            "spotify_client_secret": "",
            "spotify_credentials_set": bool(
                config.voice.spotify_client_id and config.voice.spotify_client_secret
            ),
        },
    }


def _serialize_audio_state(audio_state: AudioState) -> dict[str, Any]:
    return {
        "configured_target": audio_state.configured_target,
        "effective_target": audio_state.effective_target,
        "volume": round(audio_state.volume, 3),
        "muted": audio_state.muted,
        "available_sessions": [
            {
                "process_name": s.process_name,
                "display_name": s.display_name,
                "volume": round(s.volume, 3),
                "muted": s.muted,
                "active": s.active,
            }
            for s in audio_state.available_sessions
        ],
    }


def _serialize_now_playing(track: NowPlayingTrack | None) -> dict[str, Any]:
    if track is None or not track.available:
        return {
            "available": False,
            "title": "",
            "artist": "",
            "app_id": "",
            "playback_status": "UNKNOWN",
        }
    return {
        "available": True,
        "title": track.title,
        "artist": track.artist,
        "app_id": track.app_id,
        "playback_status": track.playback_status,
    }


class LatestJpegSlot:
    """Single-slot thread-safe overwrite-in-place JPEG buffer with async waiter wakeup."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jpeg_bytes: bytes | None = None
        self._timestamp_ms: int = 0
        self._version: int = 0
        self._waiters: list[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = []

    @property
    def version(self) -> int:
        with self._lock:
            return self._version

    def put(self, jpeg_bytes: bytes, timestamp_ms: int) -> int:
        """Overwrite latest JPEG bytes in place and wake all async stream readers."""
        with self._lock:
            self._jpeg_bytes = jpeg_bytes
            self._timestamp_ms = int(timestamp_ms)
            self._version += 1
            version = self._version
            waiters = list(self._waiters)

        for loop, event in waiters:
            if not loop.is_closed():
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(event.set)
        return version

    def get_latest(self) -> tuple[bytes, int, int] | None:
        """Return (jpeg_bytes, timestamp_ms, version) or None if empty."""
        with self._lock:
            if self._jpeg_bytes is None:
                return None
            return (self._jpeg_bytes, self._timestamp_ms, self._version)

    def clear(self) -> None:
        """Clear stored JPEG frame and wake any waiting stream consumers."""
        with self._lock:
            self._jpeg_bytes = None
            waiters = list(self._waiters)
        for loop, event in waiters:
            if not loop.is_closed():
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(event.set)

    def wake_all(self) -> None:
        """Wake all active async stream waiters (e.g., on shutdown or camera pause)."""
        with self._lock:
            waiters = list(self._waiters)
        for loop, event in waiters:
            if not loop.is_closed():
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(event.set)

    async def wait_for_frame(
        self,
        last_version: int,
        *,
        timeout_s: float = 1.0,
    ) -> tuple[bytes, int, int] | None:
        """Await a frame newer than last_version, returning None on timeout."""
        loop = asyncio.get_running_loop()
        event = asyncio.Event()
        waiter = (loop, event)

        with self._lock:
            if self._jpeg_bytes is not None and self._version > last_version:
                return (self._jpeg_bytes, self._timestamp_ms, self._version)
            self._waiters.append(waiter)

        try:
            try:
                await asyncio.wait_for(event.wait(), timeout=timeout_s)
            except asyncio.TimeoutError:
                return None

            with self._lock:
                if self._jpeg_bytes is not None and self._version > last_version:
                    return (self._jpeg_bytes, self._timestamp_ms, self._version)
                return None
        finally:
            with self._lock, contextlib.suppress(ValueError):
                self._waiters.remove(waiter)


@dataclass(slots=True)
class ClientSubscription:
    """Active WebSocket client registration with separate telemetry and control queues."""

    client_id: str
    role: str
    subscribed: set[str]
    loop: asyncio.AbstractEventLoop
    telemetry_queue: asyncio.Queue[str]
    control_queue: asyncio.Queue[str]


class TelemetryHub:
    """Thread-safe EventPublisher bridging worker threads to FastAPI WebSockets & Tray."""

    def __init__(
        self,
        *,
        telemetry_queue_size: int = DEFAULT_TELEMETRY_QUEUE_SIZE,
        control_queue_size: int = DEFAULT_CONTROL_QUEUE_SIZE,
        json_dumps: JsonDumpsFn | None = None,
        clock_ms: Callable[[], int] | None = None,
        on_preview_change: Callable[[bool], None] | None = None,
    ) -> None:
        if telemetry_queue_size < 1:
            raise ValueError("telemetry_queue_size must be >= 1")
        if control_queue_size < 1:
            raise ValueError("control_queue_size must be >= 1")

        self._telemetry_queue_size = int(telemetry_queue_size)
        self._control_queue_size = int(control_queue_size)
        self._json_dumps: JsonDumpsFn = json_dumps or _compact_json_dumps
        self._clock_ms: Callable[[], int] = clock_ms or (lambda: int(time.time() * 1000))
        self._on_preview_change = on_preview_change

        self._lock = threading.RLock()
        self._clients: dict[str, ClientSubscription] = {}
        self._telemetry_subscriber_count: int = 0
        self._mjpeg_subscribers: int = 0
        self._jpeg_slot = LatestJpegSlot()

        self._state_listeners: list[StateListenerFn] = []
        self._last_health: SystemHealthState = SystemHealthState.OK
        self._last_fsm_state: FSMState = FSMState.IDLE
        self._state_initialized: bool = False
        self._last_now_playing: NowPlayingTrack | None = None

        # Voice assistant telemetry state (protected by self._lock)
        self._last_voice_state: VoiceState = VoiceState.OFF
        self._last_voice_detail: str = ""
        self._last_voice_transcript: dict[str, Any] | None = None
        self._last_voice_action: dict[str, Any] | None = None

        # Route tracking from CommandDispatcher (Phase 4 integration) + gesture coalescing
        self._recorded_routes: OrderedDict[int, str] = OrderedDict()
        self._pending_gesture_event: GestureEvent | None = None

    @property
    def ws_client_count(self) -> int:
        with self._lock:
            return len(self._clients)

    @property
    def telemetry_subscriber_count(self) -> int:
        with self._lock:
            return self._telemetry_subscriber_count

    @property
    def mjpeg_subscribers(self) -> int:
        with self._lock:
            return self._mjpeg_subscribers

    @property
    def jpeg_slot(self) -> LatestJpegSlot:
        return self._jpeg_slot

    @property
    def last_health(self) -> SystemHealthState:
        with self._lock:
            return self._last_health

    @property
    def last_fsm_state(self) -> FSMState:
        with self._lock:
            return self._last_fsm_state

    @property
    def last_now_playing(self) -> NowPlayingTrack | None:
        with self._lock:
            return self._last_now_playing

    @property
    def last_voice_state(self) -> VoiceState:
        with self._lock:
            return self._last_voice_state

    @property
    def last_voice_transcript(self) -> dict[str, Any] | None:
        with self._lock:
            return (
                dict(self._last_voice_transcript)
                if self._last_voice_transcript is not None
                else None
            )

    @property
    def last_voice_action(self) -> dict[str, Any] | None:
        with self._lock:
            return dict(self._last_voice_action) if self._last_voice_action is not None else None

    def get_voice_snapshot(self) -> dict[str, Any]:
        """Return latest voice state, transcript, and action snapshot."""
        with self._lock:
            return {
                "state": self._last_voice_state.value,
                "detail": self._last_voice_detail,
                "last_transcript": (
                    dict(self._last_voice_transcript)
                    if self._last_voice_transcript is not None
                    else None
                ),
                "last_action": (
                    dict(self._last_voice_action)
                    if self._last_voice_action is not None
                    else None
                ),
            }

    def has_telemetry_subscribers(self) -> bool:
        """O(1) zero-client check; VisionWorker skips serialization when False."""
        return self._telemetry_subscriber_count > 0

    def has_preview_subscribers(self) -> bool:
        """O(1) on-demand MJPEG check; VisionWorker encodes 0 JPEGs when False."""
        return self._mjpeg_subscribers > 0

    def register_client(
        self,
        *,
        loop: asyncio.AbstractEventLoop,
        role: str = "panel",
        subscribed: Iterable[str] | None = None,
        client_id: str | None = None,
    ) -> ClientSubscription:
        """Register a connected WebSocket client and its dedicated bounded queues."""
        cid = client_id or uuid.uuid4().hex
        channels = set(subscribed) if subscribed is not None else set(DEFAULT_SUBSCRIPTIONS)
        sub = ClientSubscription(
            client_id=cid,
            role=role,
            subscribed=channels,
            loop=loop,
            telemetry_queue=asyncio.Queue(maxsize=self._telemetry_queue_size),
            control_queue=asyncio.Queue(maxsize=self._control_queue_size),
        )
        with self._lock:
            previous = self._clients.get(cid)
            if previous is not None and "telemetry/landmarks" in previous.subscribed:
                self._telemetry_subscriber_count = max(0, self._telemetry_subscriber_count - 1)
            self._clients[cid] = sub
            if "telemetry/landmarks" in sub.subscribed:
                self._telemetry_subscriber_count += 1
        return sub

    def update_client_subscription(
        self,
        client_id: str,
        *,
        role: str | None = None,
        subscribed: Iterable[str] | None = None,
    ) -> ClientSubscription | None:
        """Update role and subscribed channels for an already registered WebSocket client."""
        with self._lock:
            sub = self._clients.get(client_id)
            if sub is None:
                return None
            had_telemetry = "telemetry/landmarks" in sub.subscribed
            if role is not None:
                sub.role = role
            if subscribed is not None:
                sub.subscribed = set(subscribed)
            has_telemetry = "telemetry/landmarks" in sub.subscribed
            if had_telemetry != has_telemetry:
                delta = 1 if has_telemetry else -1
                self._telemetry_subscriber_count = max(0, self._telemetry_subscriber_count + delta)
            return sub

    def unregister_client(self, client_id: str) -> None:
        """Remove a disconnected WebSocket client and update subscriber counts."""
        with self._lock:
            sub = self._clients.pop(client_id, None)
            if sub is not None and "telemetry/landmarks" in sub.subscribed:
                self._telemetry_subscriber_count = max(0, self._telemetry_subscriber_count - 1)

    def acquire_preview(self) -> int:
        """Atomically increment mjpeg_subscribers and notify callback on 0 -> 1."""
        notify_active = False
        with self._lock:
            prev = self._mjpeg_subscribers
            self._mjpeg_subscribers = prev + 1
            count = self._mjpeg_subscribers
            notify_active = prev == 0 and count == 1
        if notify_active and self._on_preview_change is not None:
            self._safe_preview_callback(True)
        return count

    def release_preview(self) -> int:
        """Atomically decrement mjpeg_subscribers (clamped >= 0) and notify on 1 -> 0."""
        notify_inactive = False
        with self._lock:
            prev = self._mjpeg_subscribers
            self._mjpeg_subscribers = max(0, prev - 1)
            count = self._mjpeg_subscribers
            notify_inactive = prev > 0 and count == 0
            if count == 0:
                self._jpeg_slot.clear()
        if notify_inactive and self._on_preview_change is not None:
            self._safe_preview_callback(False)
        return count

    def add_state_listener(self, listener: StateListenerFn) -> None:
        """Subscribe a listener (e.g., System Tray) to (health, fsm_state) transitions."""
        with self._lock:
            if listener not in self._state_listeners:
                self._state_listeners.append(listener)

    def remove_state_listener(self, listener: StateListenerFn) -> None:
        with self._lock, contextlib.suppress(ValueError):
            self._state_listeners.remove(listener)

    def record_route(self, event: DomainEvent, routed_via: str) -> None:
        """Record CommandDispatcher routing metadata without emitting a duplicate WS event."""
        key = id(event)
        with self._lock:
            self._recorded_routes[key] = routed_via
            self._recorded_routes.move_to_end(key)
            while len(self._recorded_routes) > _MAX_RECORDED_ROUTES:
                self._recorded_routes.popitem(last=False)

    def _pop_recorded_route(self, event: DomainEvent) -> str:
        with self._lock:
            return self._recorded_routes.pop(id(event), "none")

    def flush_pending_events(self) -> None:
        """Emit any buffered GestureEvent that did not have a paired MediaCommandEvent."""
        with self._lock:
            pending = self._pending_gesture_event
            self._pending_gesture_event = None
        if pending is not None:
            self._emit_gesture_payload(pending, command="NOOP", target_app="", routed_via="none")

    def publish_landmarks(
        self,
        hand_frame: HandFrame,
        *,
        health: SystemHealthState,
        fsm_state: FSMState,
        candidate_gesture: GestureType,
        hold_progress: float,
        pinch_ratio: float | None,
        audio_state: AudioState,
        latency_ms: float = 0.0,
    ) -> None:
        """Publish compact telemetry/landmarks (~650-1100 B) only when subscribers exist."""
        self.flush_pending_events()
        self._notify_state_if_changed(health, fsm_state)

        # Strict zero-client short-circuit: 0 JSON allocations & 0 serializations
        if not self.has_telemetry_subscribers():
            return

        with self._lock:
            targets = [
                sub for sub in self._clients.values() if "telemetry/landmarks" in sub.subscribed
            ]
        if not targets:
            return

        landmarks_compact = (
            [[round(lm.x, 3), round(lm.y, 3)] for lm in hand_frame.landmarks]
            if hand_frame.hand_present and hand_frame.landmarks
            else []
        )
        envelope = {
            "v": PROTOCOL_VERSION,
            "type": "telemetry/landmarks",
            "ts": int(hand_frame.timestamp_ms),
            "source": "core",
            "payload": {
                "frame_id": int(hand_frame.frame_id),
                "health": health.value,
                "hand_present": bool(hand_frame.hand_present),
                "handedness": hand_frame.handedness,
                "confidence": round(float(hand_frame.confidence), 3),
                "mirrored": bool(hand_frame.mirrored),
                "fps": round(float(hand_frame.fps_actual), 1),
                "latency_ms": round(float(latency_ms), 1),
                "fsm_state": fsm_state.value,
                "candidate_gesture": candidate_gesture.value,
                "hold_progress": round(float(hold_progress), 3),
                "pinch_ratio": round(float(pinch_ratio), 3) if pinch_ratio is not None else None,
                "audio": {
                    "effective_target": audio_state.effective_target,
                    "volume": round(float(audio_state.volume), 3),
                    "muted": bool(audio_state.muted),
                },
                "landmarks": landmarks_compact,
            },
        }
        serialized = self._json_dumps(envelope)
        for sub in targets:
            self._enqueue_on_loop(sub.loop, sub.telemetry_queue, serialized)

    def publish_voice_event(self, event: VoiceDomainEvent) -> None:
        """Store latest voice state/transcript/action and broadcast to subscribed WS clients."""
        if isinstance(event, VoiceStateEvent):
            with self._lock:
                self._last_voice_state = event.current_state
                self._last_voice_detail = event.detail
            self.broadcast_control(
                "voice/state",
                {
                    "previous_state": event.previous_state.value,
                    "current_state": event.current_state.value,
                    "detail": event.detail,
                },
                ts_ms=event.timestamp_ms,
                channel_filter="event/gesture",
            )
            return

        if isinstance(event, VoiceTranscriptEvent):
            payload = {
                "text": event.text,
                "language": event.language,
                "confidence": round(float(event.confidence), 3),
                "latency_ms": round(float(event.latency_ms), 1),
                "timestamp_ms": int(event.timestamp_ms),
            }
            with self._lock:
                self._last_voice_transcript = dict(payload)
            self.broadcast_control(
                "voice/transcript",
                payload,
                ts_ms=event.timestamp_ms,
                channel_filter="event/gesture",
            )
            return

        if isinstance(event, VoiceActionEvent):
            payload = {
                "transcript": event.transcript,
                "tool_name": event.tool_name,
                "risk": event.risk.value,
                "status": event.status,
                "summary": event.summary,
                "detail": event.detail,
                "timestamp_ms": int(event.timestamp_ms),
            }
            with self._lock:
                self._last_voice_action = dict(payload)
            self.broadcast_control(
                "voice/action",
                payload,
                ts_ms=event.timestamp_ms,
                channel_filter="event/gesture",
            )

    def publish_event(self, event: DomainEvent | VoiceDomainEvent) -> None:
        """Publish discrete domain events onto control queues without duplicating gestures."""
        if isinstance(event, (VoiceStateEvent, VoiceTranscriptEvent, VoiceActionEvent)):
            self.publish_voice_event(event)
            return

        if isinstance(event, VolumeDeltaEvent):
            return

        if isinstance(event, SystemStatusEvent):
            self.flush_pending_events()
            self._notify_state_if_changed(event.health, event.fsm_state)
            severity = self._severity_for_health(event.health, event.recoverable)
            self.broadcast_control(
                "error/status",
                {
                    "severity": severity,
                    "health": event.health.value,
                    "code": event.code,
                    "message": event.message,
                    "recoverable": bool(event.recoverable),
                    "retry_in_ms": 0,
                },
                ts_ms=event.timestamp_ms,
                channel_filter=None,  # Always deliver error/status to all connected WS clients
            )
            return

        if isinstance(event, GestureEvent):
            self._notify_state_if_changed(self._last_health, event.current_state)
            if event.current_state == FSMState.COOLDOWN:
                # Pair with immediately following MediaCommandEvent from the same frame
                previous_pending: GestureEvent | None = None
                with self._lock:
                    previous_pending = self._pending_gesture_event
                    self._pending_gesture_event = event
                if previous_pending is not None:
                    self._emit_gesture_payload(
                        previous_pending,
                        command="NOOP",
                        target_app="",
                        routed_via="none",
                    )
                return

            self.flush_pending_events()
            self._emit_gesture_payload(event, command="NOOP", target_app="", routed_via="none")
            return

        if isinstance(event, MediaCommandEvent):
            routed_via = self._pop_recorded_route(event)
            paired_gesture: GestureEvent | None = None
            unmatched_pending: GestureEvent | None = None
            with self._lock:
                pending = self._pending_gesture_event
                if pending is not None:
                    if (
                        pending.timestamp_ms == event.timestamp_ms
                        and pending.gesture == event.source_gesture
                    ):
                        paired_gesture = pending
                        self._pending_gesture_event = None
                    else:
                        unmatched_pending = pending
                        self._pending_gesture_event = None

            if unmatched_pending is not None:
                self._emit_gesture_payload(
                    unmatched_pending,
                    command="NOOP",
                    target_app="",
                    routed_via="none",
                )

            if paired_gesture is not None:
                self._emit_gesture_payload(
                    paired_gesture,
                    command=event.command.value,
                    target_app=event.target_app,
                    routed_via=routed_via,
                )
            else:
                with self._lock:
                    last_state = self._last_fsm_state
                if last_state in (FSMState.ACTIVE_SEEK, FSMState.ACTIVE_VOLUME):
                    prev_state = last_state.value
                    curr_state = last_state.value
                else:
                    prev_state = FSMState.ARMED.value
                    curr_state = FSMState.COOLDOWN.value
                self.broadcast_control(
                    "event/gesture",
                    {
                        "gesture": event.source_gesture.value,
                        "previous_state": prev_state,
                        "current_state": curr_state,
                        "command": event.command.value,
                        "target_app": event.target_app,
                        "hold_ms": 0,
                        "confidence": 1.0,
                        "routed_via": routed_via,
                    },
                    ts_ms=event.timestamp_ms,
                    channel_filter="event/gesture",
                )
            return

        if isinstance(event, SeekScrubEvent):
            routed_via = self._pop_recorded_route(event)
            delta_s = round(float(event.delta_seconds), 2)
            norm_delta = round(float(event.normalized_delta), 4)
            if event.phase in ("start", "end"):
                self.flush_pending_events()
                cmd = "SEEK_SCRUB_START" if event.phase == "start" else "SEEK_SCRUB_END"
                curr_state = (
                    FSMState.ACTIVE_SEEK.value
                    if event.phase == "start"
                    else FSMState.ARMED.value
                )
                self.broadcast_control(
                    "event/gesture",
                    {
                        "gesture": GestureType.PINCH_DRAG.value,
                        "previous_state": FSMState.ACTIVE_SEEK.value,
                        "current_state": curr_state,
                        "command": cmd,
                        "target_app": event.target_app,
                        "delta_seconds": delta_s,
                        "hold_ms": 0,
                        "confidence": 1.0,
                        "routed_via": routed_via,
                    },
                    ts_ms=event.timestamp_ms,
                    channel_filter="event/gesture",
                )
            self.broadcast_control(
                "event/seek",
                {
                    "phase": event.phase,
                    "delta_seconds": delta_s,
                    "normalized_delta": norm_delta,
                    "target_app": event.target_app,
                    "routed_via": routed_via,
                },
                ts_ms=event.timestamp_ms,
                channel_filter="event/gesture",
            )
            return

        if isinstance(event, VolumeSetEvent):
            self.flush_pending_events()
            routed_via = self._pop_recorded_route(event)
            self.broadcast_control(
                "event/gesture",
                {
                    "gesture": GestureType.PINCH_DRAG.value,
                    "previous_state": FSMState.ACTIVE_VOLUME.value,
                    "current_state": FSMState.ACTIVE_VOLUME.value,
                    "command": "VOLUME_SET",
                    "target_app": event.target_app,
                    "level_scalar": round(float(event.level_scalar), 3),
                    "hold_ms": 0,
                    "confidence": 1.0,
                    "routed_via": routed_via,
                },
                ts_ms=event.timestamp_ms,
                channel_filter="event/gesture",
            )

    def _emit_gesture_payload(
        self,
        event: GestureEvent,
        *,
        command: str,
        target_app: str,
        routed_via: str,
    ) -> None:
        self.broadcast_control(
            "event/gesture",
            {
                "gesture": event.gesture.value,
                "previous_state": event.previous_state.value,
                "current_state": event.current_state.value,
                "command": command,
                "target_app": target_app,
                "hold_ms": int(event.hold_ms),
                "confidence": round(float(event.confidence), 3),
                "routed_via": routed_via,
            },
            ts_ms=event.timestamp_ms,
            channel_filter="event/gesture",
        )

    def publish_state_snapshot(
        self,
        *,
        health: SystemHealthState,
        fsm_state: FSMState,
        camera_enabled: bool,
        preview_active: bool,
        audio_state: AudioState,
        config: AppConfig,
        extension_connected: bool = False,
        extension_capabilities: Iterable[str] = (),
    ) -> None:
        """Broadcast full state/snapshot to subscribed clients and notify Tray listeners."""
        self.flush_pending_events()
        self._notify_state_if_changed(health, fsm_state)

        payload = {
            "health": health.value,
            "fsm_state": fsm_state.value,
            "camera_enabled": bool(camera_enabled),
            "preview_active": bool(preview_active),
            "mjpeg_url": "/api/camera/stream",
            "extension_connected": bool(extension_connected),
            "extension_capabilities": list(extension_capabilities),
            "audio": _serialize_audio_state(audio_state),
            "config": _serialize_app_config(config),
            "voice": self.get_voice_snapshot(),
        }
        self.broadcast_control("state/snapshot", payload, channel_filter="state/snapshot")

    def publish_now_playing(self, track: NowPlayingTrack | None) -> None:
        """Cache and broadcast media/now_playing metadata."""
        with self._lock:
            self._last_now_playing = track
        payload = _serialize_now_playing(track)
        self.broadcast_control("media/now_playing", payload, channel_filter="media/now_playing")

    def publish_preview_jpeg(self, jpeg_bytes: bytes, timestamp_ms: int) -> None:
        """Overwrite LatestJpegSlot in place (0 allocation accumulation)."""
        self._jpeg_slot.put(jpeg_bytes, timestamp_ms)

    def broadcast_control(
        self,
        msg_type: str,
        payload: dict[str, Any],
        *,
        ts_ms: int | None = None,
        source: str = "core",
        channel_filter: str | None = None,
    ) -> None:
        """Serialize and enqueue a control message onto subscribed clients (0 work if 0 clients)."""
        with self._lock:
            if not self._clients:
                return
            targets = [
                sub
                for sub in self._clients.values()
                if channel_filter is None or channel_filter in sub.subscribed
            ]
        if not targets:
            return

        envelope = {
            "v": PROTOCOL_VERSION,
            "type": msg_type,
            "ts": int(ts_ms) if ts_ms is not None else self._clock_ms(),
            "source": source,
            "payload": payload,
        }
        serialized = self._json_dumps(envelope)
        for sub in targets:
            self._enqueue_on_loop(sub.loop, sub.control_queue, serialized)

    def send_direct_control(
        self,
        client_id: str,
        msg_type: str,
        payload: dict[str, Any],
        *,
        ts_ms: int | None = None,
        source: str = "core",
    ) -> bool:
        """Enqueue a control message directly to a single connected client."""
        with self._lock:
            sub = self._clients.get(client_id)
        if sub is None:
            return False
        envelope = {
            "v": PROTOCOL_VERSION,
            "type": msg_type,
            "ts": int(ts_ms) if ts_ms is not None else self._clock_ms(),
            "source": source,
            "payload": payload,
        }
        serialized = self._json_dumps(envelope)
        self._enqueue_on_loop(sub.loop, sub.control_queue, serialized)
        return True

    def _enqueue_on_loop(
        self,
        loop: asyncio.AbstractEventLoop,
        queue: asyncio.Queue[str],
        serialized: str,
    ) -> None:
        if loop.is_closed():
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None

        if running is loop:
            _put_drop_oldest(queue, serialized)
        else:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(_put_drop_oldest, queue, serialized)

    def _notify_state_if_changed(
        self,
        health: SystemHealthState,
        fsm_state: FSMState,
    ) -> None:
        with self._lock:
            changed = (
                not self._state_initialized
                or health != self._last_health
                or fsm_state != self._last_fsm_state
            )
            self._last_health = health
            self._last_fsm_state = fsm_state
            self._state_initialized = True
            listeners = list(self._state_listeners) if changed else []

        for listener in listeners:
            try:
                listener(health, fsm_state)
            except Exception as exc:  # noqa: BLE001
                logger.debug("TelemetryHub state listener raised: %s", exc)

    def _safe_preview_callback(self, active: bool) -> None:
        if self._on_preview_change is None:
            return
        try:
            self._on_preview_change(active)
        except Exception as exc:  # noqa: BLE001
            logger.debug("TelemetryHub preview change callback raised: %s", exc)

    @staticmethod
    def _severity_for_health(health: SystemHealthState, recoverable: bool) -> str:
        if health in (SystemHealthState.OK, SystemHealthState.PAUSED):
            return "info"
        if not recoverable or health in (
            SystemHealthState.MODEL_MISSING,
            SystemHealthState.AUDIO_UNAVAILABLE,
        ):
            return "error"
        return "warning"

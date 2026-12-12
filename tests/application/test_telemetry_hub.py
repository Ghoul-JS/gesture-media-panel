"""Tests for TelemetryHub zero-client optimization, drop-oldest, and MJPEG slot (UI-REQ-04/05)."""

from __future__ import annotations

import asyncio
import json
import threading
from typing import Any

from gesture_media_panel.application.telemetry_hub import LatestJpegSlot, TelemetryHub
from gesture_media_panel.domain.events import (
    GestureEvent,
    HandFrame,
    MediaCommandEvent,
    SeekScrubEvent,
    SystemStatusEvent,
    VolumeSetEvent,
)
from gesture_media_panel.domain.models import (
    AppConfig,
    AudioState,
    FSMState,
    GestureType,
    Landmark2D,
    MediaCommand,
    SystemHealthState,
)
from gesture_media_panel.ports.telemetry import EventPublisher


def _make_hand_frame(frame_id: int = 1, timestamp_ms: int = 1000) -> HandFrame:
    landmarks = tuple(
        Landmark2D(
            x=0.123456 + i * 0.031234,
            y=0.234567 + i * 0.029876,
            z=-0.012345,
        )
        for i in range(21)
    )
    return HandFrame(
        frame_id=frame_id,
        timestamp_ms=timestamp_ms,
        hand_present=True,
        landmarks=landmarks,
        handedness="Right",
        confidence=0.941234,
        mirrored=True,
        fps_actual=29.64,
    )


def _make_audio_state() -> AudioState:
    return AudioState(
        configured_target="chrome.exe",
        effective_target="chrome.exe",
        volume=0.6841,
        muted=False,
    )


def test_implements_event_publisher_protocol() -> None:
    hub = TelemetryHub()
    assert isinstance(hub, EventPublisher)


def test_zero_client_short_circuit_performs_zero_json_serializations() -> None:
    serialize_calls = 0

    def counting_dumps(obj: Any) -> str:
        nonlocal serialize_calls
        serialize_calls += 1
        return json.dumps(obj, separators=(",", ":"))

    hub = TelemetryHub(json_dumps=counting_dumps)
    assert hub.has_telemetry_subscribers() is False
    assert hub.ws_client_count == 0

    audio = _make_audio_state()
    for i in range(50):
        hub.publish_landmarks(
            _make_hand_frame(frame_id=i, timestamp_ms=1000 + i * 33),
            health=SystemHealthState.OK,
            fsm_state=FSMState.ARMED,
            candidate_gesture=GestureType.VICTORY,
            hold_progress=0.5,
            pinch_ratio=0.51234,
            audio_state=audio,
            latency_ms=12.4,
        )

    hub.publish_event(
        GestureEvent(
            timestamp_ms=3000,
            gesture=GestureType.OPEN_PALM,
            previous_state=FSMState.IDLE,
            current_state=FSMState.ARMED,
            confidence=0.95,
            hold_ms=350,
        )
    )
    hub.publish_state_snapshot(
        health=SystemHealthState.OK,
        fsm_state=FSMState.ARMED,
        camera_enabled=True,
        preview_active=False,
        audio_state=audio,
        config=AppConfig(),
    )

    assert serialize_calls == 0


async def test_telemetry_landmarks_payload_rounded_and_under_1536_bytes() -> None:
    loop = asyncio.get_running_loop()
    hub = TelemetryHub()
    sub = hub.register_client(loop=loop, role="panel")

    assert hub.has_telemetry_subscribers() is True
    hub.publish_landmarks(
        _make_hand_frame(frame_id=4821, timestamp_ms=1734000000123),
        health=SystemHealthState.OK,
        fsm_state=FSMState.ARMED,
        candidate_gesture=GestureType.VICTORY,
        hold_progress=0.64123,
        pinch_ratio=0.512345,
        audio_state=_make_audio_state(),
        latency_ms=14.234,
    )

    raw = await asyncio.wait_for(sub.telemetry_queue.get(), timeout=1.0)
    assert len(raw.encode("utf-8")) <= 1536

    data = json.loads(raw)
    assert data["v"] == "1.0"
    assert data["type"] == "telemetry/landmarks"
    assert data["source"] == "core"

    payload = data["payload"]
    assert payload["frame_id"] == 4821
    assert payload["health"] == "OK"
    assert payload["fsm_state"] == "ARMED"
    assert payload["fps"] == 29.6
    assert payload["latency_ms"] == 14.2
    assert payload["pinch_ratio"] == 0.512
    assert len(payload["landmarks"]) == 21
    assert payload["landmarks"][0] == [0.123, 0.235]


async def test_drop_oldest_backpressure_never_blocks_and_preserves_control_queue() -> None:
    loop = asyncio.get_running_loop()
    hub = TelemetryHub(telemetry_queue_size=4, control_queue_size=32)
    sub = hub.register_client(loop=loop, role="panel")
    audio = _make_audio_state()

    # Publish 10 telemetry frames from a background worker thread (simulating VisionWorker)
    def worker_burst() -> None:
        for fid in range(1, 11):
            hub.publish_landmarks(
                _make_hand_frame(frame_id=fid, timestamp_ms=1000 + fid * 33),
                health=SystemHealthState.OK,
                fsm_state=FSMState.ARMED,
                candidate_gesture=GestureType.NONE,
                hold_progress=0.0,
                pinch_ratio=0.5,
                audio_state=audio,
            )
        hub.publish_event(
            GestureEvent(
                timestamp_ms=2000,
                gesture=GestureType.OPEN_PALM,
                previous_state=FSMState.IDLE,
                current_state=FSMState.ARMED,
                confidence=0.95,
                hold_ms=355,
            )
        )

    worker = threading.Thread(target=worker_burst)
    worker.start()
    worker.join(timeout=2.0)
    assert not worker.is_alive()

    # Allow scheduled call_soon_threadsafe callbacks to run
    await asyncio.sleep(0.02)

    assert sub.telemetry_queue.qsize() == 4
    received_ids = [
        json.loads(sub.telemetry_queue.get_nowait())["payload"]["frame_id"] for _ in range(4)
    ]
    assert received_ids == [7, 8, 9, 10]

    # Control queue must still have the discrete gesture event untouched
    assert sub.control_queue.qsize() == 1
    ctrl = json.loads(sub.control_queue.get_nowait())
    assert ctrl["type"] == "event/gesture"
    assert ctrl["payload"]["gesture"] == "OPEN_PALM"


async def test_record_route_merges_gesture_and_command_without_duplicate_emission() -> None:
    loop = asyncio.get_running_loop()
    hub = TelemetryHub()
    sub = hub.register_client(loop=loop, role="panel")

    gesture_evt = GestureEvent(
        timestamp_ms=5000,
        gesture=GestureType.VICTORY,
        previous_state=FSMState.ARMED,
        current_state=FSMState.COOLDOWN,
        confidence=0.93,
        hold_ms=256,
    )
    cmd_evt = MediaCommandEvent(
        timestamp_ms=5000,
        command=MediaCommand.PLAY_PAUSE,
        source_gesture=GestureType.VICTORY,
        target_app="chrome.exe",
    )

    # Exact sequence emitted by VisionOrchestrator + CommandDispatcher
    hub.publish_event(gesture_evt)
    hub.record_route(cmd_evt, "win32_sendinput")
    hub.publish_event(cmd_evt)

    assert sub.control_queue.qsize() == 1
    msg = json.loads(sub.control_queue.get_nowait())
    assert msg["type"] == "event/gesture"
    assert msg["payload"] == {
        "gesture": "VICTORY",
        "previous_state": "ARMED",
        "current_state": "COOLDOWN",
        "command": "PLAY_PAUSE",
        "target_app": "chrome.exe",
        "hold_ms": 256,
        "confidence": 0.93,
        "routed_via": "win32_sendinput",
    }

    # VolumeSetEvent also captures recorded route accurately
    vol_evt = VolumeSetEvent(timestamp_ms=5100, target_app="chrome.exe", level_scalar=0.72)
    hub.record_route(vol_evt, "pycaw_wasapi")
    hub.publish_event(vol_evt)
    vol_msg = json.loads(sub.control_queue.get_nowait())
    assert vol_msg["payload"]["command"] == "VOLUME_SET"
    assert vol_msg["payload"]["routed_via"] == "pycaw_wasapi"
    assert vol_msg["payload"]["level_scalar"] == 0.72


async def test_media_command_event_during_active_seek_reports_active_seek_state() -> None:
    loop = asyncio.get_running_loop()
    hub = TelemetryHub()
    sub = hub.register_client(loop=loop, role="panel")

    # Enter ACTIVE_SEEK state via GestureEvent (non-COOLDOWN transition)
    enter_seek = GestureEvent(
        timestamp_ms=6000,
        gesture=GestureType.PINCH_DRAG,
        previous_state=FSMState.ARMED,
        current_state=FSMState.ACTIVE_SEEK,
        confidence=0.95,
        hold_ms=0,
    )
    hub.publish_event(enter_seek)
    enter_msg = json.loads(sub.control_queue.get_nowait())
    assert enter_msg["payload"]["current_state"] == "ACTIVE_SEEK"

    # Stepped MediaCommandEvent(SEEK_FORWARD) emitted while staying in ACTIVE_SEEK
    seek_evt = MediaCommandEvent(
        timestamp_ms=6250,
        command=MediaCommand.SEEK_FORWARD,
        source_gesture=GestureType.PINCH_DRAG,
        target_app="chrome.exe",
    )
    hub.record_route(seek_evt, "smtc_seek")
    hub.publish_event(seek_evt)

    assert sub.control_queue.qsize() == 1
    seek_msg = json.loads(sub.control_queue.get_nowait())
    assert seek_msg["type"] == "event/gesture"
    assert seek_msg["payload"] == {
        "gesture": "PINCH_DRAG",
        "previous_state": "ACTIVE_SEEK",
        "current_state": "ACTIVE_SEEK",
        "command": "SEEK_FORWARD",
        "target_app": "chrome.exe",
        "hold_ms": 0,
        "confidence": 1.0,
        "routed_via": "smtc_seek",
    }


async def test_mjpeg_preview_ref_count_and_latest_jpeg_slot_overwrite() -> None:
    toggles: list[bool] = []
    hub = TelemetryHub(on_preview_change=toggles.append)

    assert hub.has_preview_subscribers() is False
    assert hub.mjpeg_subscribers == 0

    assert hub.acquire_preview() == 1
    assert hub.has_preview_subscribers() is True
    assert hub.acquire_preview() == 2
    assert toggles == [True]

    hub.publish_preview_jpeg(b"frame-1", 100)
    hub.publish_preview_jpeg(b"frame-2", 200)
    latest = hub.jpeg_slot.get_latest()
    assert latest is not None
    assert latest[0] == b"frame-2"
    assert latest[1] == 200

    # Waiter receives next frame pushed from another thread
    def push_soon() -> None:
        hub.publish_preview_jpeg(b"frame-3", 300)

    waiter_task = asyncio.create_task(hub.jpeg_slot.wait_for_frame(latest[2], timeout_s=1.0))
    await asyncio.sleep(0.01)
    threading.Thread(target=push_soon).start()
    result = await waiter_task
    assert result is not None
    assert result[0] == b"frame-3"

    assert hub.release_preview() == 1
    assert hub.has_preview_subscribers() is True
    assert hub.release_preview() == 0
    assert hub.has_preview_subscribers() is False
    assert toggles == [True, False]
    assert hub.jpeg_slot.get_latest() is None

    # Extra release clamps cleanly at 0
    assert hub.release_preview() == 0


def test_latest_jpeg_slot_timeout_returns_none() -> None:
    slot = LatestJpegSlot()

    async def _run() -> tuple[bytes, int, int] | None:
        return await slot.wait_for_frame(0, timeout_s=0.02)

    assert asyncio.run(_run()) is None


def test_state_listener_notified_on_health_and_fsm_changes() -> None:
    hub = TelemetryHub()
    observed: list[tuple[SystemHealthState, FSMState]] = []
    hub.add_state_listener(lambda health, fsm: observed.append((health, fsm)))

    hub.publish_event(
        SystemStatusEvent(
            timestamp_ms=100,
            health=SystemHealthState.PAUSED,
            fsm_state=FSMState.DISABLED,
            code="PAUSED",
            message="Paused",
        )
    )
    # Duplicate state does not spam listener
    hub.publish_event(
        SystemStatusEvent(
            timestamp_ms=200,
            health=SystemHealthState.PAUSED,
            fsm_state=FSMState.DISABLED,
            code="PAUSED",
            message="Paused again",
        )
    )
    hub.publish_event(
        SystemStatusEvent(
            timestamp_ms=300,
            health=SystemHealthState.OK,
            fsm_state=FSMState.ARMED,
            code="OK",
            message="Resumed",
        )
    )

    assert observed == [
        (SystemHealthState.PAUSED, FSMState.DISABLED),
        (SystemHealthState.OK, FSMState.ARMED),
    ]


async def test_seek_scrub_event_emits_gesture_on_start_end_and_lightweight_seek_on_move() -> None:
    loop = asyncio.get_running_loop()
    hub = TelemetryHub()
    sub = hub.register_client(loop=loop, role="panel")

    start_evt = SeekScrubEvent(
        phase="start",
        delta_seconds=0.0,
        normalized_delta=0.0,
        timestamp_ms=7000,
        target_app="chrome.exe",
    )
    hub.record_route(start_evt, "extension_scrub")
    hub.publish_event(start_evt)

    start_gesture = json.loads(sub.control_queue.get_nowait())
    start_seek = json.loads(sub.control_queue.get_nowait())
    assert start_gesture["type"] == "event/gesture"
    assert start_gesture["payload"]["gesture"] == "PINCH_DRAG"
    assert start_gesture["payload"]["command"] == "SEEK_SCRUB_START"
    assert start_gesture["payload"]["delta_seconds"] == 0.0
    assert start_gesture["payload"]["routed_via"] == "extension_scrub"
    assert start_seek["type"] == "event/seek"
    assert start_seek["payload"]["phase"] == "start"

    # Move emits ONLY event/seek so discrete gesture log is not flooded
    move_evt = SeekScrubEvent(
        phase="move",
        delta_seconds=12.456,
        normalized_delta=0.20761,
        timestamp_ms=7080,
        target_app="chrome.exe",
    )
    hub.record_route(move_evt, "extension_scrub")
    hub.publish_event(move_evt)

    assert sub.control_queue.qsize() == 1
    move_seek = json.loads(sub.control_queue.get_nowait())
    assert move_seek["type"] == "event/seek"
    assert move_seek["payload"] == {
        "phase": "move",
        "delta_seconds": 12.46,
        "normalized_delta": 0.2076,
        "target_app": "chrome.exe",
        "routed_via": "extension_scrub",
    }

    # End emits both event/gesture (SEEK_SCRUB_END) and event/seek (phase="end")
    end_evt = SeekScrubEvent(
        phase="end",
        delta_seconds=14.2,
        normalized_delta=0.2367,
        timestamp_ms=7200,
        target_app="chrome.exe",
    )
    hub.record_route(end_evt, "extension_scrub")
    hub.publish_event(end_evt)

    end_gesture = json.loads(sub.control_queue.get_nowait())
    end_seek = json.loads(sub.control_queue.get_nowait())
    assert end_gesture["type"] == "event/gesture"
    assert end_gesture["payload"]["command"] == "SEEK_SCRUB_END"
    assert end_gesture["payload"]["delta_seconds"] == 14.2
    assert end_gesture["payload"]["previous_state"] == "ACTIVE_SEEK"
    assert end_gesture["payload"]["current_state"] == "ARMED"
    assert end_seek["type"] == "event/seek"
    assert end_seek["payload"]["phase"] == "end"

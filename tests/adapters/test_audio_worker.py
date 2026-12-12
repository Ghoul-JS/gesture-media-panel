"""Unit tests for AudioWorker COM thread lifecycle and coalescing (WIN-REQ-01, 02, 06)."""

from __future__ import annotations

import threading
import time
from typing import Any

import pytest

from gesture_media_panel.adapters.windows.audio_worker import AudioWorker
from gesture_media_panel.adapters.windows.pycaw_audio import PycawAudioController
from gesture_media_panel.domain.events import DomainEvent, SystemStatusEvent
from gesture_media_panel.domain.models import (
    AudioSessionInfo,
    AudioState,
    SystemHealthState,
)
from gesture_media_panel.ports.audio import AudioController


class FakeCOMController:
    """Thread-recording fake controller to verify COM thread affinity and coalescing."""

    def __init__(
        self,
        *,
        block_first_volume_gate: threading.Event | None = None,
        entered_first_volume: threading.Event | None = None,
    ) -> None:
        self.created_tid = threading.get_ident()
        self.call_tids: list[int] = []
        self.volume_history: list[float] = []
        self.events: list[tuple[str, Any]] = []
        self.volume: float = 0.50
        self.muted: bool = False
        self.target: str = "master"
        self.health: SystemHealthState = SystemHealthState.OK
        self.stopped = False

        self._block_first_volume_gate = block_first_volume_gate
        self._entered_first_volume = entered_first_volume
        self._first_volume_blocked = False

    def _record_tid(self) -> None:
        self.call_tids.append(threading.get_ident())

    def set_volume(
        self,
        level_scalar: float,
        target_app: str,
        *,
        fallback_to_master: bool = True,
    ) -> AudioState:
        self._record_tid()
        if (
            self._block_first_volume_gate is not None
            and not self._first_volume_blocked
        ):
            self._first_volume_blocked = True
            if self._entered_first_volume is not None:
                self._entered_first_volume.set()
            self._block_first_volume_gate.wait(timeout=2.0)

        self.volume = level_scalar
        self.target = target_app
        self.volume_history.append(level_scalar)
        self.events.append(("set_volume", level_scalar))
        return self.get_state()

    def toggle_mute(self, target_app: str, *, fallback_to_master: bool = True) -> AudioState:
        self._record_tid()
        self.muted = not self.muted
        self.target = target_app
        self.events.append(("toggle_mute", self.muted))
        return self.get_state()

    def set_mute(
        self,
        muted: bool,
        target_app: str,
        *,
        fallback_to_master: bool = True,
    ) -> AudioState:
        self._record_tid()
        self.muted = muted
        self.target = target_app
        self.events.append(("set_mute", muted))
        return self.get_state()

    def select_target(self, target_app: str, *, fallback_to_master: bool = True) -> AudioState:
        self._record_tid()
        self.target = target_app
        self.events.append(("select_target", target_app))
        return self.get_state()

    def get_state(self) -> AudioState:
        self._record_tid()
        return AudioState(
            configured_target=self.target,
            effective_target=self.target,
            volume=self.volume,
            muted=self.muted,
            available_sessions=self.list_sessions(),
        )

    def list_sessions(self, *, force_refresh: bool = False) -> tuple[AudioSessionInfo, ...]:
        self._record_tid()
        return (
            AudioSessionInfo(
                process_name="chrome.exe",
                display_name="Google Chrome",
                volume=0.70,
                muted=False,
                active=True,
            ),
        )

    def stop(self) -> None:
        self._record_tid()
        self.stopped = True


def _wait_until(predicate: Any, *, timeout_s: float = 1.5) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return False


def test_audio_worker_conforms_to_protocol_and_com_lifecycle() -> None:
    """WIN-REQ-01 Scenario 1.1: exactly 1 CoInitialize + 1 CoUninitialize on same COM thread."""
    co_init_tids: list[int] = []
    co_uninit_tids: list[int] = []
    created: list[FakeCOMController] = []

    def factory() -> FakeCOMController:
        # Must run AFTER CoInitialize on the same worker thread
        assert len(co_init_tids) == 1
        assert threading.get_ident() == co_init_tids[0]
        ctrl = FakeCOMController()
        created.append(ctrl)
        return ctrl

    worker = AudioWorker(
        controller_factory=factory,
        co_initialize=lambda: co_init_tids.append(threading.get_ident()),
        co_uninitialize=lambda: co_uninit_tids.append(threading.get_ident()),
    )

    assert isinstance(worker, AudioController)
    main_tid = threading.get_ident()

    worker.start()
    try:
        assert worker.is_alive is True
        assert worker.worker_thread_id is not None
        assert worker.worker_thread_id != main_tid

        worker.set_volume(0.75, "master")
        state = worker.select_target("chrome.exe")
        assert state.configured_target == "chrome.exe"

        sessions = worker.list_sessions(force_refresh=True)
        assert len(sessions) == 1
        assert sessions[0].process_name == "chrome.exe"

        # get_state() from caller thread NEVER touches COM off-thread
        ctrl = created[0]
        calls_before = len(ctrl.call_tids)
        cached = worker.get_state()
        assert cached.configured_target == "chrome.exe"
        assert len(ctrl.call_tids) == calls_before
    finally:
        worker.stop()

    assert worker.is_alive is False
    assert len(co_init_tids) == 1
    assert len(co_uninit_tids) == 1
    assert co_init_tids[0] == co_uninit_tids[0]
    assert created[0].created_tid == co_init_tids[0]
    assert all(tid == co_init_tids[0] for tid in created[0].call_tids)
    assert created[0].stopped is True


def test_audio_worker_coalesces_20_rapid_volume_updates_to_latest() -> None:
    """WIN-REQ-02 Scenario 2.1: 20 rapid updates while busy coalesce down to the latest value."""
    gate = threading.Event()
    entered = threading.Event()
    created: list[FakeCOMController] = []

    def factory() -> FakeCOMController:
        ctrl = FakeCOMController(
            block_first_volume_gate=gate,
            entered_first_volume=entered,
        )
        created.append(ctrl)
        return ctrl

    worker = AudioWorker(
        controller_factory=factory,
        co_initialize=lambda: None,
        co_uninitialize=lambda: None,
    )
    worker.start()
    try:
        # Trigger the first call so worker blocks inside COM call
        worker.set_volume(0.10, "master")
        assert entered.wait(timeout=1.0)

        # Enqueue 20 rapid updates while worker is busy
        for idx in range(1, 21):
            worker.set_volume(round(0.10 + idx * 0.04, 2), "master")

        # Release worker; only the final coalesced value (0.90) should be applied
        gate.set()
        ctrl = created[0]
        assert _wait_until(lambda: len(ctrl.volume_history) >= 2)
        time.sleep(0.03)

        assert ctrl.volume_history == [pytest.approx(0.10), pytest.approx(0.90)]
        assert worker.get_state().volume == pytest.approx(0.90)
    finally:
        gate.set()
        worker.stop()


def test_audio_worker_preserves_interleaved_toggle_mute_during_volume_coalescing() -> None:
    """WIN-REQ-02 Scenario 2.2: discrete toggle_mute is never dropped by volume coalescing."""
    gate = threading.Event()
    entered = threading.Event()
    created: list[FakeCOMController] = []

    def factory() -> FakeCOMController:
        ctrl = FakeCOMController(
            block_first_volume_gate=gate,
            entered_first_volume=entered,
        )
        created.append(ctrl)
        return ctrl

    worker = AudioWorker(
        controller_factory=factory,
        co_initialize=lambda: None,
        co_uninitialize=lambda: None,
    )
    worker.start()
    try:
        worker.set_volume(0.30, "master")
        assert entered.wait(timeout=1.0)

        # Interleave volume -> toggle_mute -> volume while busy
        worker.set_volume(0.40, "master")
        worker.toggle_mute("master")
        worker.set_volume(0.42, "master")

        gate.set()
        ctrl = created[0]
        assert _wait_until(
            lambda: ("toggle_mute", True) in ctrl.events and len(ctrl.volume_history) == 2
        )

        # 0.40 was discarded by coalescing, 0.42 applied, toggle_mute preserved!
        assert ctrl.volume_history == [pytest.approx(0.30), pytest.approx(0.42)]
        assert ("toggle_mute", True) in ctrl.events
        assert worker.get_state().muted is True
        assert worker.get_state().volume == pytest.approx(0.42)
    finally:
        gate.set()
        worker.stop()


def test_audio_worker_publishes_audio_unavailable_on_persistent_com_failure() -> None:
    """WIN-REQ-06 Scenario 6.2: AudioWorker stays alive and emits AUDIO_UNAVAILABLE."""
    published: list[DomainEvent] = []

    class FakePublisher:
        def publish_event(self, event: DomainEvent) -> None:
            published.append(event)

    class AlwaysFailCOMError(Exception):
        pass

    class FailingAudioUtils:
        def GetSpeakers(self) -> Any:  # noqa: N802
            raise AlwaysFailCOMError("All output devices disconnected")

        def GetAllSessions(self) -> list[Any]:  # noqa: N802
            return []

    worker = AudioWorker(
        co_initialize=lambda: None,
        co_uninitialize=lambda: None,
        event_publisher=FakePublisher(),  # type: ignore[arg-type]
        controller_factory=lambda: PycawAudioController(
            audio_utilities=FailingAudioUtils(),
            com_error_types=(AlwaysFailCOMError, OSError),
            sleep_s=lambda _: None,
            retry_backoff_s=0.0,
            on_status_change=worker._handle_status_event,
        ),
    )

    worker.start()
    try:
        worker.set_volume(0.55, "master")
        assert _wait_until(
            lambda: any(
                isinstance(e, SystemStatusEvent)
                and e.health == SystemHealthState.AUDIO_UNAVAILABLE
                for e in published
            )
        )
        assert worker.is_alive is True
        assert worker.health == SystemHealthState.AUDIO_UNAVAILABLE
    finally:
        worker.stop()

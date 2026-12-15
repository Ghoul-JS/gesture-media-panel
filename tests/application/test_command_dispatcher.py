"""Unit tests for CommandDispatcher routing, Phase 2 hook, and latency (WIN-REQ-09, GES-REQ-10)."""

from __future__ import annotations

import time

import pytest

from gesture_media_panel.application.command_dispatcher import (
    CommandDispatcher,
    RouteSource,
)
from gesture_media_panel.application.vision_orchestrator import CommandDispatcherPort
from gesture_media_panel.domain.events import (
    DomainEvent,
    GestureEvent,
    MediaCommandEvent,
    SeekScrubEvent,
    SeekScrubPhase,
    SystemStatusEvent,
    VolumeDeltaEvent,
    VolumeSetEvent,
)
from gesture_media_panel.domain.models import (
    AppConfig,
    AudioSessionInfo,
    AudioState,
    FSMState,
    GestureThresholds,
    GestureType,
    MediaCommand,
    SystemHealthState,
    VolumeConfig,
)


class FakeAudioController:
    def __init__(self, *, health: SystemHealthState = SystemHealthState.OK) -> None:
        self.health = health
        self.set_volume_calls: list[tuple[float, str, bool]] = []
        self.toggle_mute_calls: list[tuple[str, bool]] = []
        self.set_mute_calls: list[tuple[bool, str, bool]] = []
        self.select_target_calls: list[tuple[str, bool]] = []
        self.raise_on_mute: bool = False

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass

    def set_volume(
        self,
        level_scalar: float,
        target_app: str,
        *,
        fallback_to_master: bool = True,
    ) -> None:
        self.set_volume_calls.append((level_scalar, target_app, fallback_to_master))

    def toggle_mute(self, target_app: str, *, fallback_to_master: bool = True) -> None:
        if self.raise_on_mute:
            raise RuntimeError("WASAPI unavailable")
        self.toggle_mute_calls.append((target_app, fallback_to_master))

    def set_mute(
        self,
        muted: bool,
        target_app: str,
        *,
        fallback_to_master: bool = True,
    ) -> None:
        self.set_mute_calls.append((muted, target_app, fallback_to_master))

    def select_target(self, target_app: str, *, fallback_to_master: bool = True) -> AudioState:
        self.select_target_calls.append((target_app, fallback_to_master))
        return AudioState(
            configured_target=target_app,
            effective_target=target_app,
            volume=0.5,
            muted=False,
        )

    def get_state(self) -> AudioState:
        return AudioState(
            configured_target="master",
            effective_target="master",
            volume=0.5,
            muted=False,
        )

    def list_sessions(self) -> tuple[AudioSessionInfo, ...]:
        return ()


class FakeMediaController:
    def __init__(
        self,
        *,
        supported: set[MediaCommand] | None = None,
        return_value: bool = True,
        delay_s: float = 0.0,
        raise_error: bool = False,
    ) -> None:
        self.supported = (
            supported
            if supported is not None
            else {
                MediaCommand.PLAY_PAUSE,
                MediaCommand.NEXT_TRACK,
                MediaCommand.PREV_TRACK,
                MediaCommand.TOGGLE_MUTE,
            }
        )
        self.return_value = return_value
        self.delay_s = delay_s
        self.raise_error = raise_error
        self.calls: list[tuple[MediaCommand, str]] = []

    def supports(self, command: MediaCommand) -> bool:
        return command in self.supported

    def send_command(self, command: MediaCommand, *, target_app: str = "master") -> bool:
        self.calls.append((command, target_app))
        if self.delay_s > 0.0:
            time.sleep(self.delay_s)
        if self.raise_error:
            raise RuntimeError("Simulated media controller failure")
        return self.return_value


class FakeSeekController:
    def __init__(
        self,
        *,
        available: bool = True,
        return_value: bool = True,
        raise_error: bool = False,
    ) -> None:
        self._available = available
        self.return_value = return_value
        self.raise_error = raise_error
        self.calls: list[tuple[float, str]] = []

    @property
    def is_available(self) -> bool:
        return self._available

    def seek_relative(self, delta_seconds: float, *, target_app: str = "master") -> bool:
        self.calls.append((delta_seconds, target_app))
        if self.raise_error:
            raise RuntimeError("Simulated SMTC seek failure")
        return self.return_value


class FakeScrubController:
    def __init__(
        self,
        *,
        available: bool = True,
        return_value: bool = True,
        raise_error: bool = False,
    ) -> None:
        self._available = available
        self.return_value = return_value
        self.raise_error = raise_error
        self.calls: list[tuple[SeekScrubPhase, float, float, str]] = []

    @property
    def is_available(self) -> bool:
        return self._available

    def scrub(
        self,
        phase: SeekScrubPhase,
        delta_seconds: float,
        *,
        normalized_delta: float = 0.0,
        target_app: str = "master",
    ) -> bool:
        self.calls.append((phase, delta_seconds, normalized_delta, target_app))
        if self.raise_error:
            raise RuntimeError("Simulated scrub controller failure")
        return self.return_value


class FakeRoutePublisher:
    def __init__(self) -> None:
        self.routes: list[tuple[DomainEvent, RouteSource]] = []

    def record_route(self, event: DomainEvent, routed_via: RouteSource) -> None:
        self.routes.append((event, routed_via))


def test_dispatcher_conforms_to_vision_orchestrator_port() -> None:
    dispatcher = CommandDispatcher(
        audio_controller=FakeAudioController(),
        media_controller=FakeMediaController(),
    )
    assert isinstance(dispatcher, CommandDispatcherPort)


def test_routes_volume_and_discrete_commands_under_50ms_budget() -> None:
    """WIN-REQ-09: VolumeSetEvent -> pycaw, TOGGLE_MUTE -> pycaw, transport -> sendinput."""
    audio = FakeAudioController()
    media = FakeMediaController()
    publisher = FakeRoutePublisher()
    config = AppConfig(volume=VolumeConfig(target_app="chrome.exe", fallback_to_master=True))

    dispatcher = CommandDispatcher(
        audio_controller=audio,
        media_controller=media,
        config=config,
        event_publisher=publisher,  # type: ignore[arg-type]
    )

    vol_event = VolumeSetEvent(timestamp_ms=1000, target_app="chrome.exe", level_scalar=0.68)
    vol_res = dispatcher.dispatch(vol_event)
    assert vol_res.handled is True
    assert vol_res.routed_via == "pycaw_wasapi"
    assert vol_res.latency_ms < 50.0
    assert audio.set_volume_calls == [(pytest.approx(0.68), "chrome.exe", True)]

    mute_event = MediaCommandEvent(
        timestamp_ms=1050,
        command=MediaCommand.TOGGLE_MUTE,
        source_gesture=GestureType.CLOSED_FIST,
        target_app="chrome.exe",
    )
    mute_res = dispatcher.dispatch(mute_event)
    assert mute_res.handled is True
    assert mute_res.routed_via == "pycaw_wasapi"
    assert mute_res.latency_ms < 50.0
    assert audio.toggle_mute_calls == [("chrome.exe", True)]
    assert media.calls == []

    for cmd, gesture in [
        (MediaCommand.PLAY_PAUSE, GestureType.VICTORY),
        (MediaCommand.NEXT_TRACK, GestureType.SWIPE_RIGHT),
        (MediaCommand.PREV_TRACK, GestureType.SWIPE_LEFT),
    ]:
        ev = MediaCommandEvent(
            timestamp_ms=1100,
            command=cmd,
            source_gesture=gesture,
            target_app="chrome.exe",
        )
        res = dispatcher.dispatch(ev)
        assert res.handled is True
        assert res.routed_via == "win32_sendinput"
        assert res.latency_ms < 50.0

    assert [c for c, _ in media.calls] == [
        MediaCommand.PLAY_PAUSE,
        MediaCommand.NEXT_TRACK,
        MediaCommand.PREV_TRACK,
    ]
    assert [route for _, route in publisher.routes] == [
        "pycaw_wasapi",
        "pycaw_wasapi",
        "win32_sendinput",
        "win32_sendinput",
        "win32_sendinput",
    ]


def test_noop_and_informational_domain_events_are_ignored_cleanly() -> None:
    audio = FakeAudioController()
    media = FakeMediaController()
    publisher = FakeRoutePublisher()
    dispatcher = CommandDispatcher(
        audio_controller=audio,
        media_controller=media,
        event_publisher=publisher,  # type: ignore[arg-type]
    )

    events: list[DomainEvent] = [
        MediaCommandEvent(
            timestamp_ms=100,
            command=MediaCommand.NOOP,
            source_gesture=GestureType.OPEN_PALM_TAP,
            target_app="master",
        ),
        VolumeDeltaEvent(
            timestamp_ms=110,
            target_app="master",
            delta_scalar=0.1,
            anchor_y=0.5,
            current_y=0.45,
        ),
        GestureEvent(
            timestamp_ms=120,
            gesture=GestureType.OPEN_PALM,
            previous_state=FSMState.IDLE,
            current_state=FSMState.ARMED,
            confidence=0.95,
            hold_ms=350,
        ),
        SystemStatusEvent(
            timestamp_ms=130,
            health=SystemHealthState.OK,
            fsm_state=FSMState.IDLE,
            code="OK",
            message="Ready",
        ),
    ]

    for ev in events:
        res = dispatcher.dispatch(ev)
        assert res.handled is False
        assert res.routed_via == "none"

    assert audio.set_volume_calls == []
    assert audio.toggle_mute_calls == []
    assert media.calls == []
    assert all(route == "none" for _, route in publisher.routes)


def test_phase2_extension_priority_and_automatic_fallback_on_failure_or_timeout() -> None:
    """WIN-REQ-09: extension gets priority; returns False/raises/timeouts -> OS fallback."""
    audio = FakeAudioController()
    os_media = FakeMediaController()
    ext_fast = FakeMediaController(
        supported={MediaCommand.PLAY_PAUSE, MediaCommand.SEEK_FORWARD},
        return_value=True,
    )
    publisher = FakeRoutePublisher()
    dispatcher = CommandDispatcher(
        audio_controller=audio,
        media_controller=os_media,
        optional_extension_controller=ext_fast,
        extension_timeout_ms=80,
        event_publisher=publisher,  # type: ignore[arg-type]
    )
    try:
        # 1. Extension handles PLAY_PAUSE with priority over SendInput
        ev_play = MediaCommandEvent(
            timestamp_ms=1000,
            command=MediaCommand.PLAY_PAUSE,
            source_gesture=GestureType.VICTORY,
            target_app="chrome.exe",
        )
        res_play = dispatcher.dispatch(ev_play)
        assert res_play.handled is True
        assert res_play.routed_via == "browser_extension"
        assert res_play.fallback_used is False
        assert os_media.calls == []

        # 2. Extension handles Phase 2 SEEK_FORWARD
        ev_seek = MediaCommandEvent(
            timestamp_ms=1050,
            command=MediaCommand.SEEK_FORWARD,
            source_gesture=GestureType.SWIPE_RIGHT,
            target_app="chrome.exe",
        )
        res_seek = dispatcher.dispatch(ev_seek)
        assert res_seek.handled is True
        assert res_seek.routed_via == "browser_extension"

        # 3. Extension fails (returns False) -> automatic fallback to Win32 SendInput
        ext_fast.return_value = False
        res_fallback = dispatcher.dispatch(ev_play)
        assert res_fallback.handled is True
        assert res_fallback.routed_via == "win32_sendinput"
        assert res_fallback.fallback_used is True
        assert os_media.calls == [(MediaCommand.PLAY_PAUSE, "chrome.exe")]

        # 4. Extension times out (> 80 ms) -> automatic fallback to Win32 SendInput
        ext_slow = FakeMediaController(
            supported={MediaCommand.NEXT_TRACK},
            return_value=True,
            delay_s=0.30,
        )
        dispatcher.set_extension_controller(ext_slow)
        ev_next = MediaCommandEvent(
            timestamp_ms=1200,
            command=MediaCommand.NEXT_TRACK,
            source_gesture=GestureType.SWIPE_RIGHT,
            target_app="chrome.exe",
        )
        res_timeout = dispatcher.dispatch(ev_next)
        assert res_timeout.handled is True
        assert res_timeout.routed_via == "win32_sendinput"
        assert res_timeout.fallback_used is True
        assert res_timeout.latency_ms < 250.0  # bounded by timeout, did not wait full 300 ms
        assert os_media.calls[-1] == (MediaCommand.NEXT_TRACK, "chrome.exe")
    finally:
        dispatcher.close()


def test_toggle_mute_optional_fallback_to_sendinput_when_audio_unavailable() -> None:
    audio = FakeAudioController(health=SystemHealthState.AUDIO_UNAVAILABLE)
    media = FakeMediaController()
    dispatcher = CommandDispatcher(
        audio_controller=audio,
        media_controller=media,
        mute_fallback_to_sendinput=True,
    )

    ev = MediaCommandEvent(
        timestamp_ms=2000,
        command=MediaCommand.TOGGLE_MUTE,
        source_gesture=GestureType.CLOSED_FIST,
        target_app="master",
    )
    res = dispatcher.dispatch(ev)
    assert res.handled is True
    assert res.routed_via == "win32_sendinput"
    assert res.fallback_used is True
    assert audio.toggle_mute_calls == []
    assert media.calls == [(MediaCommand.TOGGLE_MUTE, "master")]


def test_update_config_and_select_audio_target() -> None:
    audio = FakeAudioController()
    media = FakeMediaController()
    dispatcher = CommandDispatcher(
        audio_controller=audio,
        media_controller=media,
    )

    dispatcher.update_config(
        AppConfig(volume=VolumeConfig(target_app="spotify.exe", fallback_to_master=False))
    )
    dispatcher.dispatch(VolumeSetEvent(timestamp_ms=10, target_app="spotify.exe", level_scalar=0.4))
    assert audio.set_volume_calls == [(pytest.approx(0.4), "spotify.exe", False)]

    state = dispatcher.select_audio_target("chrome.exe", fallback_to_master=True)
    assert state.configured_target == "chrome.exe"
    assert audio.select_target_calls == [("chrome.exe", True)]


def test_seek_routing_priority_extension_over_smtc_over_arrow() -> None:
    """Verify seek routing order: browser_extension > win_smtc > win32_sendinput_arrow."""
    audio = FakeAudioController()
    os_media = FakeMediaController()
    ext = FakeMediaController(
        supported={MediaCommand.SEEK_FORWARD, MediaCommand.SEEK_BACKWARD},
        return_value=True,
    )
    smtc = FakeSeekController(available=True, return_value=True)
    arrow = FakeMediaController(
        supported={MediaCommand.SEEK_FORWARD, MediaCommand.SEEK_BACKWARD},
        return_value=True,
    )
    publisher = FakeRoutePublisher()
    config = AppConfig(thresholds=GestureThresholds(seek_step_seconds=10.0))

    dispatcher = CommandDispatcher(
        audio_controller=audio,
        media_controller=os_media,
        smtc_seek_controller=smtc,
        arrow_seek_controller=arrow,
        optional_extension_controller=ext,
        config=config,
        event_publisher=publisher,  # type: ignore[arg-type]
    )
    try:
        ev_fwd = MediaCommandEvent(
            timestamp_ms=100,
            command=MediaCommand.SEEK_FORWARD,
            source_gesture=GestureType.PINCH_DRAG,
            target_app="chrome.exe",
        )
        ev_bwd = MediaCommandEvent(
            timestamp_ms=200,
            command=MediaCommand.SEEK_BACKWARD,
            source_gesture=GestureType.PINCH_DRAG,
            target_app="chrome.exe",
        )

        # 1. Extension succeeds -> routed_via="browser_extension", SMTC & arrow untouched
        res1 = dispatcher.dispatch(ev_fwd)
        assert res1.handled is True
        assert res1.routed_via == "browser_extension"
        assert res1.fallback_used is False
        assert smtc.calls == []
        assert arrow.calls == []

        # 2. Extension fails -> falls back to SMTC with +seek_step_seconds
        ext.return_value = False
        res2 = dispatcher.dispatch(ev_fwd)
        assert res2.handled is True
        assert res2.routed_via == "win_smtc"
        assert res2.fallback_used is True
        assert smtc.calls == [(pytest.approx(10.0), "chrome.exe")]
        assert arrow.calls == []

        # 3. Without extension -> SMTC handles SEEK_BACKWARD with -seek_step_seconds
        dispatcher.set_extension_controller(None)
        res3 = dispatcher.dispatch(ev_bwd)
        assert res3.handled is True
        assert res3.routed_via == "win_smtc"
        assert res3.fallback_used is False
        assert smtc.calls[-1] == (pytest.approx(-10.0), "chrome.exe")
        assert arrow.calls == []

        # 4. Hot-updated config changes seek_step_seconds passed to SMTC
        dispatcher.update_config(
            AppConfig(thresholds=GestureThresholds(seek_step_seconds=15.0))
        )
        res4 = dispatcher.dispatch(ev_fwd)
        assert res4.handled is True
        assert res4.routed_via == "win_smtc"
        assert smtc.calls[-1] == (pytest.approx(15.0), "chrome.exe")

        # 5. SMTC returns False -> falls back to Win32 Arrow key controller
        smtc.return_value = False
        res5 = dispatcher.dispatch(ev_fwd)
        assert res5.handled is True
        assert res5.routed_via == "win32_sendinput_arrow"
        assert res5.fallback_used is True
        assert arrow.calls == [(MediaCommand.SEEK_FORWARD, "chrome.exe")]

        # 6. SMTC raises -> falls back to Win32 Arrow key controller
        smtc.raise_error = True
        res6 = dispatcher.dispatch(ev_bwd)
        assert res6.handled is True
        assert res6.routed_via == "win32_sendinput_arrow"
        assert res6.fallback_used is True
        assert arrow.calls[-1] == (MediaCommand.SEEK_BACKWARD, "chrome.exe")

        assert [route for _, route in publisher.routes] == [
            "browser_extension",
            "win_smtc",
            "win_smtc",
            "win_smtc",
            "win32_sendinput_arrow",
            "win32_sendinput_arrow",
        ]
    finally:
        dispatcher.close()


def test_seek_routes_directly_to_arrow_when_smtc_unavailable_and_none_when_all_missing() -> None:
    audio = FakeAudioController()
    os_media = FakeMediaController()
    smtc_unavailable = FakeSeekController(available=False)
    arrow = FakeMediaController(
        supported={MediaCommand.SEEK_FORWARD, MediaCommand.SEEK_BACKWARD},
        return_value=True,
    )
    dispatcher = CommandDispatcher(
        audio_controller=audio,
        media_controller=os_media,
        smtc_seek_controller=smtc_unavailable,
        arrow_seek_controller=arrow,
    )
    ev = MediaCommandEvent(
        timestamp_ms=300,
        command=MediaCommand.SEEK_FORWARD,
        source_gesture=GestureType.PINCH_DRAG,
        target_app="spotify.exe",
    )

    res = dispatcher.dispatch(ev)
    assert res.handled is True
    assert res.routed_via == "win32_sendinput_arrow"
    assert res.fallback_used is False
    assert smtc_unavailable.calls == []
    assert arrow.calls == [(MediaCommand.SEEK_FORWARD, "spotify.exe")]

    # No seek controllers attached at all -> unhandled ("none")
    bare_dispatcher = CommandDispatcher(
        audio_controller=audio,
        media_controller=os_media,
    )
    res_none = bare_dispatcher.dispatch(ev)
    assert res_none.handled is False
    assert res_none.routed_via == "none"
    assert res_none.fallback_used is False


def test_scrub_routing_priority_extension_over_smtc_over_arrow() -> None:
    """Verify continuous scrub priority: browser_extension > win_smtc > win32_sendinput_arrow."""
    audio = FakeAudioController()
    os_media = FakeMediaController()
    ext_scrub = FakeScrubController(available=True, return_value=True)
    smtc_scrub = FakeScrubController(available=True, return_value=True)
    arrow = FakeMediaController(
        supported={MediaCommand.SEEK_FORWARD, MediaCommand.SEEK_BACKWARD},
        return_value=True,
    )
    publisher = FakeRoutePublisher()
    dispatcher = CommandDispatcher(
        audio_controller=audio,
        media_controller=os_media,
        extension_scrub_controller=ext_scrub,
        smtc_scrub_controller=smtc_scrub,
        arrow_seek_controller=arrow,
        config=AppConfig(thresholds=GestureThresholds(seek_step_seconds=5.0)),
        event_publisher=publisher,  # type: ignore[arg-type]
    )

    # 1. Extension handles full start -> move -> end lifecycle
    r_start = dispatcher.dispatch(
        SeekScrubEvent(
            phase="start",
            delta_seconds=0.0,
            normalized_delta=0.0,
            timestamp_ms=100,
            target_app="chrome.exe",
        )
    )
    r_move = dispatcher.dispatch(
        SeekScrubEvent(
            phase="move",
            delta_seconds=12.5,
            normalized_delta=0.25,
            timestamp_ms=133,
            target_app="chrome.exe",
        )
    )
    r_end = dispatcher.dispatch(
        SeekScrubEvent(
            phase="end",
            delta_seconds=15.0,
            normalized_delta=0.3,
            timestamp_ms=166,
            target_app="chrome.exe",
        )
    )
    assert (r_start.handled, r_start.routed_via, r_start.fallback_used) == (
        True,
        "browser_extension",
        False,
    )
    assert (r_move.handled, r_move.routed_via) == (True, "browser_extension")
    assert (r_end.handled, r_end.routed_via) == (True, "browser_extension")
    assert [c[0] for c in ext_scrub.calls] == ["start", "move", "end"]
    assert smtc_scrub.calls == []
    assert arrow.calls == []

    # 2. Extension fails on start -> falls back to SMTC for entire pinch
    ext_scrub.return_value = False
    r_s2 = dispatcher.dispatch(
        SeekScrubEvent(
            phase="start",
            delta_seconds=0.0,
            normalized_delta=0.0,
            timestamp_ms=200,
            target_app="spotify.exe",
        )
    )
    r_m2 = dispatcher.dispatch(
        SeekScrubEvent(
            phase="move",
            delta_seconds=-8.0,
            normalized_delta=-0.2,
            timestamp_ms=233,
            target_app="spotify.exe",
        )
    )
    r_e2 = dispatcher.dispatch(
        SeekScrubEvent(
            phase="end",
            delta_seconds=-10.0,
            normalized_delta=-0.25,
            timestamp_ms=266,
            target_app="spotify.exe",
        )
    )
    assert (r_s2.handled, r_s2.routed_via, r_s2.fallback_used) == (True, "win_smtc", True)
    assert (r_m2.handled, r_m2.routed_via) == (True, "win_smtc")
    assert (r_e2.handled, r_e2.routed_via) == (True, "win_smtc")
    assert [c[0] for c in smtc_scrub.calls] == ["start", "move", "end"]
    assert arrow.calls == []

    # 3. Detach extension via set_extension_scrub_controller(None) and make SMTC fail -> arrows
    dispatcher.set_extension_scrub_controller(None)
    smtc_scrub.return_value = False
    r_s3 = dispatcher.dispatch(
        SeekScrubEvent(
            phase="start",
            delta_seconds=0.0,
            normalized_delta=0.0,
            timestamp_ms=300,
            target_app="vlc.exe",
        )
    )
    assert (r_s3.handled, r_s3.routed_via, r_s3.fallback_used) == (
        True,
        "win32_sendinput_arrow",
        True,
    )
    r_m3 = dispatcher.dispatch(
        SeekScrubEvent(
            phase="move",
            delta_seconds=6.0,
            normalized_delta=0.15,
            timestamp_ms=333,
            target_app="vlc.exe",
        )
    )
    assert r_m3.handled is True
    assert r_m3.routed_via == "win32_sendinput_arrow"
    assert arrow.calls == [(MediaCommand.SEEK_FORWARD, "vlc.exe")]
    r_e3 = dispatcher.dispatch(
        SeekScrubEvent(
            phase="end",
            delta_seconds=6.0,
            normalized_delta=0.15,
            timestamp_ms=366,
            target_app="vlc.exe",
        )
    )
    assert r_e3.handled is True
    assert r_e3.routed_via == "win32_sendinput_arrow"

    # Re-attach extension at runtime via set_extension_scrub_controller
    ext_scrub2 = FakeScrubController(available=True, return_value=True)
    dispatcher.set_extension_scrub_controller(ext_scrub2)
    r_s4 = dispatcher.dispatch(
        SeekScrubEvent(
            phase="start",
            delta_seconds=0.0,
            normalized_delta=0.0,
            timestamp_ms=400,
            target_app="chrome.exe",
        )
    )
    assert (r_s4.handled, r_s4.routed_via, r_s4.fallback_used) == (
        True,
        "browser_extension",
        False,
    )
    assert len(ext_scrub2.calls) == 1
    assert publisher.routes[-1][1] == "browser_extension"


def test_scrub_arrow_fallback_stepped_direction_reversal_and_frame_cap() -> None:
    """Arrow fallback tracks step index across direction reversals and caps at 2 keys/frame."""
    audio = FakeAudioController()
    os_media = FakeMediaController()
    arrow = FakeMediaController(
        supported={MediaCommand.SEEK_FORWARD, MediaCommand.SEEK_BACKWARD},
        return_value=True,
    )
    dispatcher = CommandDispatcher(
        audio_controller=audio,
        media_controller=os_media,
        arrow_seek_controller=arrow,
        config=AppConfig(thresholds=GestureThresholds(seek_step_seconds=5.0)),
    )

    assert (
        dispatcher.dispatch(
            SeekScrubEvent(
                phase="start",
                delta_seconds=0.0,
                normalized_delta=0.0,
                timestamp_ms=100,
                target_app="vlc.exe",
            )
        ).routed_via
        == "win32_sendinput_arrow"
    )

    # Small move under 1 step -> no keys sent
    dispatcher.dispatch(
        SeekScrubEvent(phase="move", delta_seconds=4.9, normalized_delta=0.1, timestamp_ms=120)
    )
    assert arrow.calls == []

    # Move to +6s (step 1) -> 1 SEEK_FORWARD
    dispatcher.dispatch(
        SeekScrubEvent(phase="move", delta_seconds=6.0, normalized_delta=0.15, timestamp_ms=140)
    )
    assert [c for c, _ in arrow.calls] == [MediaCommand.SEEK_FORWARD]

    # Large jump to +50s (target_step=10) -> capped at max 2 keys in one frame (step 1 -> 3)
    arrow.calls.clear()
    dispatcher.dispatch(
        SeekScrubEvent(phase="move", delta_seconds=50.0, normalized_delta=1.0, timestamp_ms=160)
    )
    assert [c for c, _ in arrow.calls] == [
        MediaCommand.SEEK_FORWARD,
        MediaCommand.SEEK_FORWARD,
    ]

    # Direction reversal back to +6s (target_step=1) from step 3 -> 2 SEEK_BACKWARD keys
    arrow.calls.clear()
    dispatcher.dispatch(
        SeekScrubEvent(phase="move", delta_seconds=6.0, normalized_delta=0.15, timestamp_ms=180)
    )
    assert [c for c, _ in arrow.calls] == [
        MediaCommand.SEEK_BACKWARD,
        MediaCommand.SEEK_BACKWARD,
    ]

    # Cross zero to -6s (target_step=-1) from step 1 -> 2 SEEK_BACKWARD keys (1 -> 0 -> -1)
    arrow.calls.clear()
    dispatcher.dispatch(
        SeekScrubEvent(phase="move", delta_seconds=-6.0, normalized_delta=-0.15, timestamp_ms=200)
    )
    assert [c for c, _ in arrow.calls] == [
        MediaCommand.SEEK_BACKWARD,
        MediaCommand.SEEK_BACKWARD,
    ]

    # End resets step index so a fresh pinch starts from step 0
    dispatcher.dispatch(
        SeekScrubEvent(phase="end", delta_seconds=-6.0, normalized_delta=-0.15, timestamp_ms=220)
    )
    arrow.calls.clear()
    dispatcher.dispatch(
        SeekScrubEvent(phase="start", delta_seconds=0.0, normalized_delta=0.0, timestamp_ms=300)
    )
    dispatcher.dispatch(
        SeekScrubEvent(phase="move", delta_seconds=-5.5, normalized_delta=-0.1, timestamp_ms=320)
    )
    assert [c for c, _ in arrow.calls] == [MediaCommand.SEEK_BACKWARD]


def test_scrub_extension_disconnect_mid_session_degrades_gracefully() -> None:
    """If browser_extension fails mid-move, degrade cleanly to SMTC or arrow fallback."""
    audio = FakeAudioController()
    os_media = FakeMediaController()
    ext_scrub = FakeScrubController(available=True, return_value=True)
    smtc_scrub = FakeScrubController(available=True, return_value=True)
    dispatcher = CommandDispatcher(
        audio_controller=audio,
        media_controller=os_media,
        extension_scrub_controller=ext_scrub,
        smtc_scrub_controller=smtc_scrub,
    )

    assert (
        dispatcher.dispatch(
            SeekScrubEvent(phase="start", delta_seconds=0.0, normalized_delta=0.0, timestamp_ms=10)
        ).routed_via
        == "browser_extension"
    )

    # Simulate extension disconnect mid-scrub
    ext_scrub._available = False
    r_degraded = dispatcher.dispatch(
        SeekScrubEvent(phase="move", delta_seconds=8.0, normalized_delta=0.2, timestamp_ms=40)
    )
    assert r_degraded.handled is True
    assert r_degraded.routed_via == "win_smtc"
    assert r_degraded.fallback_used is True
    assert [c[0] for c in smtc_scrub.calls] == ["start", "move"]

    # End now goes to the degraded win_smtc route
    r_end = dispatcher.dispatch(
        SeekScrubEvent(phase="end", delta_seconds=10.0, normalized_delta=0.25, timestamp_ms=70)
    )
    assert r_end.handled is True
    assert r_end.routed_via == "win_smtc"
    assert [c[0] for c in smtc_scrub.calls] == ["start", "move", "end"]

    # Bare dispatcher with no scrub or arrow controllers returns handled=False, routed_via="none"
    bare = CommandDispatcher(audio_controller=audio, media_controller=os_media)
    r_none = bare.dispatch(
        SeekScrubEvent(phase="start", delta_seconds=0.0, normalized_delta=0.0, timestamp_ms=100)
    )
    assert r_none.handled is False
    assert r_none.routed_via == "none"


def test_per_app_transport_command_routes_via_smtc_and_respects_fallback_to_master() -> None:
    audio = FakeAudioController()
    os_media = FakeMediaController()
    smtc_media = FakeMediaController(
        supported={
            MediaCommand.PLAY_PAUSE,
            MediaCommand.NEXT_TRACK,
            MediaCommand.PREV_TRACK,
        },
        return_value=True,
    )
    config = AppConfig(volume=VolumeConfig(target_app="opera.exe", fallback_to_master=False))
    dispatcher = CommandDispatcher(
        audio_controller=audio,
        media_controller=os_media,
        smtc_media_controller=smtc_media,
        config=config,
    )

    # 1. Explicit target_app="opera.exe" routes to SMTC instead of global Win32 SendInput
    ev_opera = MediaCommandEvent(
        timestamp_ms=100,
        command=MediaCommand.PLAY_PAUSE,
        source_gesture=GestureType.VICTORY,
        target_app="opera.exe",
    )
    res_ok = dispatcher.dispatch(ev_opera)
    assert res_ok.handled is True
    assert res_ok.routed_via == "win_smtc"
    assert res_ok.fallback_used is False
    assert smtc_media.calls == [(MediaCommand.PLAY_PAUSE, "opera.exe")]
    assert os_media.calls == []

    # 2. Target SMTC session absent + fallback_to_master=False -> MUST NOT fire global SendInput
    smtc_media.return_value = False
    res_blocked = dispatcher.dispatch(ev_opera)
    assert res_blocked.handled is False
    assert res_blocked.routed_via == "none"
    assert os_media.calls == []

    # 3. Target SMTC session absent + fallback_to_master=True -> falls back to Win32 SendInput
    dispatcher.update_config(
        AppConfig(volume=VolumeConfig(target_app="opera.exe", fallback_to_master=True))
    )
    res_fallback = dispatcher.dispatch(ev_opera)
    assert res_fallback.handled is True
    assert res_fallback.routed_via == "win32_sendinput"
    assert res_fallback.fallback_used is True
    assert os_media.calls == [(MediaCommand.PLAY_PAUSE, "opera.exe")]


def test_scrub_skips_extension_for_explicit_spotify_and_prioritizes_active_smtc_in_master() -> None:
    class _BrowserOnlyScrubController(FakeScrubController):
        def supports_target(self, target_app: str) -> bool:
            norm = target_app.strip().lower()
            return norm in ("", "master", "opera.exe", "chrome.exe")

    class _SessionAwareSMTCScrubController(FakeScrubController):
        def __init__(self, active_app_id: str | None) -> None:
            super().__init__(available=True, return_value=True)
            self.active_app_id = active_app_id

        def get_active_session_app_id(self) -> str | None:
            return self.active_app_id

    audio = FakeAudioController()
    os_media = FakeMediaController()
    ext_scrub = _BrowserOnlyScrubController(available=True, return_value=True)
    smtc_scrub = _SessionAwareSMTCScrubController(
        active_app_id="SpotifyAB.SpotifyMusic_zpdnekdrzrea0!Spotify"
    )
    dispatcher = CommandDispatcher(
        audio_controller=audio,
        media_controller=os_media,
        extension_scrub_controller=ext_scrub,
        smtc_scrub_controller=smtc_scrub,
    )

    # 1. Explicit target_app="spotify.exe" skips extension completely and routes to SMTC
    r1 = dispatcher.dispatch(
        SeekScrubEvent(
            phase="start",
            delta_seconds=0.0,
            normalized_delta=0.0,
            timestamp_ms=100,
            target_app="spotify.exe",
        )
    )
    r1_end = dispatcher.dispatch(
        SeekScrubEvent(
            phase="end",
            delta_seconds=15.0,
            normalized_delta=0.25,
            timestamp_ms=150,
            target_app="spotify.exe",
        )
    )
    assert (r1.handled, r1.routed_via, r1.fallback_used) == (True, "win_smtc", False)
    assert (r1_end.handled, r1_end.routed_via) == (True, "win_smtc")
    assert ext_scrub.calls == []
    assert [c[0] for c in smtc_scrub.calls] == ["start", "end"]
    assert smtc_scrub.calls[0][3] == "spotify.exe"

    # 2. target_app="master" with Spotify active in SMTC routes to SMTC (not background Opera ext)
    smtc_scrub.calls.clear()
    r2 = dispatcher.dispatch(
        SeekScrubEvent(
            phase="start",
            delta_seconds=0.0,
            normalized_delta=0.0,
            timestamp_ms=200,
            target_app="master",
        )
    )
    dispatcher.dispatch(
        SeekScrubEvent(
            phase="end",
            delta_seconds=10.0,
            normalized_delta=0.2,
            timestamp_ms=250,
            target_app="master",
        )
    )
    assert (r2.handled, r2.routed_via, r2.fallback_used) == (True, "win_smtc", False)
    assert ext_scrub.calls == []
    assert [c[0] for c in smtc_scrub.calls] == ["start", "end"]

    # 3. target_app="master" with Opera GX active in SMTC routes to browser_extension
    smtc_scrub.calls.clear()
    smtc_scrub.active_app_id = "OperaSoftware.OperaGXWebBrowser.1637434584"
    r3 = dispatcher.dispatch(
        SeekScrubEvent(
            phase="start",
            delta_seconds=0.0,
            normalized_delta=0.0,
            timestamp_ms=300,
            target_app="master",
        )
    )
    dispatcher.dispatch(
        SeekScrubEvent(
            phase="end",
            delta_seconds=8.0,
            normalized_delta=0.15,
            timestamp_ms=350,
            target_app="master",
        )
    )
    assert (r3.handled, r3.routed_via, r3.fallback_used) == (True, "browser_extension", False)
    assert [c[0] for c in ext_scrub.calls] == ["start", "end"]
    assert smtc_scrub.calls == []


def test_voice_listen_command_routes_to_voice_trigger_fn() -> None:
    audio = FakeAudioController()
    os_media = FakeMediaController()
    publisher = FakeRoutePublisher()
    trigger_sources: list[str] = []

    dispatcher = CommandDispatcher(
        audio_controller=audio,
        media_controller=os_media,
        event_publisher=publisher,  # type: ignore[arg-type]
    )

    ev = MediaCommandEvent(
        timestamp_ms=500,
        command=MediaCommand.VOICE_LISTEN,
        source_gesture=GestureType.OPEN_PALM_TAP,
        target_app="master",
    )

    # Without voice trigger configured -> unhandled
    res_unwired = dispatcher.dispatch(ev)
    assert res_unwired.handled is False
    assert res_unwired.routed_via == "none"
    assert res_unwired.command is MediaCommand.VOICE_LISTEN
    assert os_media.calls == []

    # Attach voice trigger at runtime -> invokes fn("gesture") with routed_via="voice_trigger"
    def fake_trigger(source: str) -> bool:
        trigger_sources.append(source)
        return True

    dispatcher.set_voice_trigger(fake_trigger)
    res_ok = dispatcher.dispatch(ev)
    assert res_ok.handled is True
    assert res_ok.routed_via == "voice_trigger"
    assert res_ok.command is MediaCommand.VOICE_LISTEN
    assert trigger_sources == ["gesture"]
    assert publisher.routes[-1][1] == "voice_trigger"

    # Trigger returns False (voice disabled or busy) -> handled=False, routed_via="none"
    dispatcher.set_voice_trigger(lambda _src: False)
    res_busy = dispatcher.dispatch(ev)
    assert res_busy.handled is False
    assert res_busy.routed_via == "none"
    assert os_media.calls == []

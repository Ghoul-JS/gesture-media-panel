"""Unit tests for PycawAudioController (WIN-REQ-03, WIN-REQ-04, WIN-REQ-05, WIN-REQ-06)."""

from __future__ import annotations

import logging
from typing import Any

import pytest

from gesture_media_panel.adapters.windows.pycaw_audio import (
    EFFECTIVE_MASTER_FALLBACK,
    EFFECTIVE_TARGET_UNAVAILABLE,
    MASTER_TARGET,
    PycawAudioController,
)
from gesture_media_panel.domain.events import SystemStatusEvent
from gesture_media_panel.domain.models import SystemHealthState


class FakeCOMError(Exception):
    """Simulated comtypes.COMError for deterministic hot-swap testing."""


class FakeEndpointVolume:
    def __init__(
        self,
        volume: float = 0.5,
        muted: bool = False,
        *,
        fail_next: int = 0,
    ) -> None:
        self.volume = volume
        self.muted = muted
        self.fail_next = fail_next
        self.set_volume_calls: list[float] = []
        self.set_mute_calls: list[int] = []

    def _maybe_fail(self) -> None:
        if self.fail_next > 0:
            self.fail_next -= 1
            raise FakeCOMError("AUDCLNT_E_DEVICE_INVALIDATED")

    def SetMasterVolumeLevelScalar(self, level: float, ctx: Any) -> None:  # noqa: N802
        self._maybe_fail()
        if not (0.0 <= level <= 1.0):
            raise ValueError(f"Out of COM scalar range: {level}")
        self.volume = level
        self.set_volume_calls.append(level)

    def GetMasterVolumeLevelScalar(self) -> float:  # noqa: N802
        self._maybe_fail()
        return self.volume

    def GetMute(self) -> int:  # noqa: N802
        self._maybe_fail()
        return 1 if self.muted else 0

    def SetMute(self, muted: int, ctx: Any) -> None:  # noqa: N802
        self._maybe_fail()
        self.muted = bool(muted)
        self.set_mute_calls.append(int(muted))


class FakeAudioDevice:
    """Mimics modern pycaw AudioDevice exposing .EndpointVolume."""

    def __init__(self, endpoint: FakeEndpointVolume) -> None:
        self.EndpointVolume = endpoint


class FakeLegacyDevice:
    """Mimics legacy pycaw IMMDevice exposing .Activate().QueryInterface()."""

    def __init__(self, endpoint: FakeEndpointVolume) -> None:
        self._endpoint = endpoint
        self.activate_calls = 0

    def Activate(self, iid: Any, clsctx: Any, params: Any) -> FakeLegacyDevice:  # noqa: N802
        self.activate_calls += 1
        return self

    def QueryInterface(self, iface: Any) -> FakeEndpointVolume:  # noqa: N802
        return self._endpoint


class FakeProcess:
    def __init__(self, name: str, *, raise_on_name: bool = False) -> None:
        self._name = name
        self._raise_on_name = raise_on_name

    def name(self) -> str:
        if self._raise_on_name:
            raise OSError("Process exited")
        return self._name


class FakeSimpleAudioVolume:
    def __init__(self, volume: float = 0.5, muted: bool = False) -> None:
        self.volume = volume
        self.muted = muted
        self.set_volume_calls: list[float] = []
        self.set_mute_calls: list[int] = []

    def SetMasterVolume(self, level: float, ctx: Any) -> None:  # noqa: N802
        if not (0.0 <= level <= 1.0):
            raise ValueError(f"Out of range: {level}")
        self.volume = level
        self.set_volume_calls.append(level)

    def GetMasterVolume(self) -> float:  # noqa: N802
        return self.volume

    def GetMute(self) -> int:  # noqa: N802
        return 1 if self.muted else 0

    def SetMute(self, muted: int, ctx: Any) -> None:  # noqa: N802
        self.muted = bool(muted)
        self.set_mute_calls.append(int(muted))


class FakeSession:
    def __init__(
        self,
        process_name: str | None,
        *,
        volume: float = 0.5,
        muted: bool = False,
        state: int = 1,
        display_name: str = "",
        raise_on_name: bool = False,
    ) -> None:
        self.Process = (
            None
            if process_name is None
            else FakeProcess(process_name, raise_on_name=raise_on_name)
        )
        self.SimpleAudioVolume = FakeSimpleAudioVolume(volume=volume, muted=muted)
        self.State = state
        self.DisplayName = display_name


class FakeAudioUtilities:
    def __init__(
        self,
        speakers_sequence: list[Any],
        sessions: list[FakeSession] | None = None,
    ) -> None:
        self._speakers_sequence = list(speakers_sequence)
        self.sessions: list[FakeSession] = list(sessions or [])
        self.get_speakers_calls = 0
        self.get_all_sessions_calls = 0

    def GetSpeakers(self) -> Any:  # noqa: N802
        self.get_speakers_calls += 1
        if not self._speakers_sequence:
            raise FakeCOMError("No audio render endpoints available")
        item = (
            self._speakers_sequence.pop(0)
            if len(self._speakers_sequence) > 1
            else self._speakers_sequence[0]
        )
        if isinstance(item, BaseException):
            raise item
        return item

    def GetAllSessions(self) -> list[FakeSession]:  # noqa: N802
        self.get_all_sessions_calls += 1
        return list(self.sessions)


def test_master_volume_clamping_and_toggle_mute() -> None:
    """WIN-REQ-03 Scenarios 3.1 & 3.2: clamping [0.0, 1.0] and master mute toggle."""
    endpoint = FakeEndpointVolume(volume=0.5, muted=False)
    utils = FakeAudioUtilities([FakeAudioDevice(endpoint)])
    controller = PycawAudioController(
        audio_utilities=utils,
        com_error_types=(FakeCOMError, OSError),
        sleep_s=lambda _: None,
    )

    state = controller.set_volume(0.72, MASTER_TARGET)
    assert state.effective_target == MASTER_TARGET
    assert state.volume == pytest.approx(0.72)
    assert endpoint.set_volume_calls == [pytest.approx(0.72)]
    # Master volume updates should NOT enumerate sessions at 30 Hz
    assert utils.get_all_sessions_calls == 0

    state_high = controller.set_volume(1.25, MASTER_TARGET)
    state_low = controller.set_volume(-0.10, MASTER_TARGET)
    assert state_high.volume == pytest.approx(1.0)
    assert state_low.volume == pytest.approx(0.0)
    assert endpoint.set_volume_calls[-2:] == [1.0, 0.0]

    muted_state = controller.toggle_mute(MASTER_TARGET)
    assert muted_state.muted is True
    assert endpoint.set_mute_calls == [1]

    unmuted_state = controller.toggle_mute(MASTER_TARGET)
    assert unmuted_state.muted is False
    assert endpoint.set_mute_calls == [1, 0]


def test_multi_session_chrome_targeting_updates_all_matching_sessions() -> None:
    """WIN-REQ-04 Scenario 4.1: update all matching chrome.exe sessions without touching others."""
    endpoint = FakeEndpointVolume(volume=0.80, muted=False)
    chrome_1 = FakeSession("chrome.exe", volume=0.40, state=1, display_name="Google Chrome")
    chrome_2 = FakeSession("Chrome.EXE", volume=0.30, state=0, display_name="Google Chrome")
    spotify = FakeSession("spotify.exe", volume=0.90, state=1, display_name="Spotify")
    system_sounds = FakeSession(None, volume=1.0, state=0, display_name="System Sounds")

    utils = FakeAudioUtilities(
        [FakeAudioDevice(endpoint)],
        sessions=[system_sounds, chrome_1, chrome_2, spotify],
    )
    controller = PycawAudioController(
        audio_utilities=utils,
        com_error_types=(FakeCOMError, OSError),
        sleep_s=lambda _: None,
    )

    state = controller.set_volume(0.60, "chrome.exe")
    assert state.configured_target == "chrome.exe"
    assert state.effective_target == "chrome.exe"
    assert state.volume == pytest.approx(0.60)
    assert chrome_1.SimpleAudioVolume.set_volume_calls == [pytest.approx(0.60)]
    assert chrome_2.SimpleAudioVolume.set_volume_calls == [pytest.approx(0.60)]
    assert spotify.SimpleAudioVolume.set_volume_calls == []
    assert endpoint.set_volume_calls == []

    # Toggle mute updates ALL chrome sessions together
    muted = controller.toggle_mute("chrome.exe")
    assert muted.muted is True
    assert chrome_1.SimpleAudioVolume.muted is True
    assert chrome_2.SimpleAudioVolume.muted is True
    assert spotify.SimpleAudioVolume.muted is False
    assert endpoint.muted is False


def test_list_sessions_handles_none_process_deduplicates_and_caches_with_ttl(
    fake_clock: Any,
) -> None:
    """WIN-REQ-04 Scenario 4.2 + 2.0 s TTL cache and force_refresh."""
    clock = fake_clock
    clock.set_ms(10_000)
    endpoint = FakeEndpointVolume()
    sessions = [
        FakeSession(None, display_name="System Sounds"),
        FakeSession("ghost.exe", raise_on_name=True),
        FakeSession("spotify.exe", volume=0.75, muted=False, state=1, display_name="Spotify"),
        FakeSession("chrome.exe", volume=0.20, muted=False, state=0, display_name="@%SystemRoot%"),
        FakeSession("chrome.exe", volume=0.65, muted=False, state=1, display_name="Google Chrome"),
    ]
    utils = FakeAudioUtilities([FakeAudioDevice(endpoint)], sessions=sessions)
    controller = PycawAudioController(
        audio_utilities=utils,
        com_error_types=(FakeCOMError, OSError),
        clock_s=clock.monotonic,
        sleep_s=lambda _: None,
        sessions_cache_ttl_s=2.0,
    )

    first = controller.list_sessions()
    assert [s.process_name.lower() for s in first] == ["chrome.exe", "spotify.exe"]
    assert first[0].active is True
    assert first[0].volume == pytest.approx(0.65)
    assert first[0].display_name == "Google Chrome"
    assert utils.get_all_sessions_calls == 1

    # Within 2.0 s TTL -> served from cache without calling GetAllSessions()
    clock.advance_ms(1500)
    second = controller.list_sessions()
    assert second == first
    assert utils.get_all_sessions_calls == 1

    # Forced refresh bypasses TTL
    third = controller.list_sessions(force_refresh=True)
    assert third == first
    assert utils.get_all_sessions_calls == 2

    # After 2.0 s TTL -> re-enumerates automatically
    clock.advance_ms(2100)
    controller.list_sessions()
    assert utils.get_all_sessions_calls == 3


def test_fallback_to_master_and_automatic_recovery_when_app_returns() -> None:
    """WIN-REQ-05 Scenarios 5.1 & 5.2: master_fallback, target_unavailable, auto re-attach."""
    endpoint = FakeEndpointVolume(volume=0.40, muted=False)
    utils = FakeAudioUtilities([FakeAudioDevice(endpoint)], sessions=[])
    controller = PycawAudioController(
        audio_utilities=utils,
        com_error_types=(FakeCOMError, OSError),
        sleep_s=lambda _: None,
    )

    # Scenario 5.1: spotify.exe absent + fallback_to_master=True -> applies on Master
    fb_state = controller.set_volume(0.50, "spotify.exe", fallback_to_master=True)
    assert fb_state.configured_target == "spotify.exe"
    assert fb_state.effective_target == EFFECTIVE_MASTER_FALLBACK
    assert fb_state.volume == pytest.approx(0.50)
    assert endpoint.volume == pytest.approx(0.50)

    # Scenario 5.2: spotify.exe absent + fallback_to_master=False -> protects Master
    no_fb_state = controller.set_volume(0.95, "spotify.exe", fallback_to_master=False)
    assert no_fb_state.effective_target == EFFECTIVE_TARGET_UNAVAILABLE
    assert endpoint.volume == pytest.approx(0.50)  # Master untouched

    no_fb_mute = controller.toggle_mute("spotify.exe", fallback_to_master=False)
    assert no_fb_mute.effective_target == EFFECTIVE_TARGET_UNAVAILABLE
    assert endpoint.muted is False

    # App re-opens -> next command automatically targets spotify.exe again
    spotify = FakeSession("spotify.exe", volume=0.50, state=1)
    utils.sessions.append(spotify)
    recovered = controller.set_volume(0.82, "spotify.exe", fallback_to_master=True)
    assert recovered.effective_target == "spotify.exe"
    assert spotify.SimpleAudioVolume.volume == pytest.approx(0.82)
    assert endpoint.volume == pytest.approx(0.50)  # Master still untouched


def test_com_error_hot_swap_invalidates_endpoint_and_retries_once(fake_clock: Any) -> None:
    """WIN-REQ-06 Scenario 6.1: Bluetooth headset disconnect -> re-acquire GetSpeakers()."""
    clock = fake_clock
    sleeps: list[float] = []
    statuses: list[SystemStatusEvent] = []

    old_bluetooth = FakeEndpointVolume(volume=0.50, fail_next=1)
    builtin_speakers = FakeEndpointVolume(volume=0.30, muted=False)
    utils = FakeAudioUtilities(
        [FakeAudioDevice(old_bluetooth), FakeAudioDevice(builtin_speakers)]
    )

    controller = PycawAudioController(
        audio_utilities=utils,
        com_error_types=(FakeCOMError, OSError),
        clock_s=clock.monotonic,
        sleep_s=sleeps.append,
        retry_backoff_s=0.05,
        on_status_change=statuses.append,
    )

    # First acquire works for get_state (or fail directly on set_volume)
    state = controller.set_volume(0.45, MASTER_TARGET)

    assert state.volume == pytest.approx(0.45)
    assert builtin_speakers.volume == pytest.approx(0.45)
    assert utils.get_speakers_calls == 2
    assert sleeps == [pytest.approx(0.05)]
    assert controller.health == SystemHealthState.OK
    assert [s.health for s in statuses] == [
        SystemHealthState.AUDIO_RECOVERING,
        SystemHealthState.OK,
    ]
    assert statuses[0].code == "AUDIO_DEVICE_CHANGED"


def test_com_error_when_no_audio_device_reports_audio_unavailable_without_crashing(
    caplog: pytest.LogCaptureFixture,
    fake_clock: Any,
) -> None:
    """WIN-REQ-06 Scenario 6.2: persistent failure marks AUDIO_UNAVAILABLE non-fatally."""
    clock = fake_clock
    clock.set_ms(2000)
    statuses: list[SystemStatusEvent] = []
    utils = FakeAudioUtilities([FakeCOMError("No audio output devices")])

    controller = PycawAudioController(
        audio_utilities=utils,
        com_error_types=(FakeCOMError, OSError),
        clock_s=clock.monotonic,
        sleep_s=lambda _: None,
        retry_backoff_s=0.05,
        on_status_change=statuses.append,
    )

    with caplog.at_level(logging.WARNING):
        state = controller.set_volume(0.45, MASTER_TARGET)

    assert state is not None
    assert controller.health == SystemHealthState.AUDIO_UNAVAILABLE
    assert statuses[-1].health == SystemHealthState.AUDIO_UNAVAILABLE
    assert statuses[-1].code == "AUDIO_UNAVAILABLE"
    assert any("AUDIO_UNAVAILABLE" in rec.getMessage() for rec in caplog.records)

    # Later when a device is plugged back in, controller recovers automatically
    new_speakers = FakeEndpointVolume(volume=0.25)
    utils._speakers_sequence = [FakeAudioDevice(new_speakers)]
    recovered = controller.set_volume(0.60, MASTER_TARGET)
    assert recovered.volume == pytest.approx(0.60)
    assert controller.health == SystemHealthState.OK
    assert statuses[-1].health == SystemHealthState.OK


def test_legacy_immdevice_activate_fallback_path() -> None:
    """Verify compatibility if GetSpeakers() returns raw IMMDevice with Activate()."""
    endpoint = FakeEndpointVolume(volume=0.33, muted=False)
    legacy = FakeLegacyDevice(endpoint)
    utils = FakeAudioUtilities([legacy])

    controller = PycawAudioController(
        audio_utilities=utils,
        endpoint_resolver=lambda speakers: speakers.Activate(None, None, None).QueryInterface(None),
        com_error_types=(FakeCOMError, OSError),
        sleep_s=lambda _: None,
    )

    state = controller.get_state()
    assert state.volume == pytest.approx(0.33)
    assert legacy.activate_calls == 1

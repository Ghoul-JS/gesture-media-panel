"""Unit tests for WinSMTCProvider and NullNowPlayingProvider (WIN-REQ-08)."""

from __future__ import annotations

import asyncio
import datetime
import logging
import threading
import time
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import pytest

from gesture_media_panel.adapters.windows.win_smtc import (
    DEFAULT_SMTC_SEEK_TIMEOUT_S,
    UNAVAILABLE_TRACK,
    NullNowPlayingProvider,
    SMTCScrubWorker,
    WinSMTCProvider,
    create_now_playing_provider,
    map_smtc_playback_status,
)
from gesture_media_panel.ports.media import NowPlayingProvider, ScrubController, SeekController


@dataclass
class FakeMediaProperties:
    title: str
    artist: str


class FakeSMTCSession:
    def __init__(
        self,
        *,
        title: str = "Track",
        artist: str = "Artist",
        app_id: str = "Spotify.exe",
        playback_status: Any = 4,
        controls: Any = None,
        timeline: Any = None,
        seek_return: bool = True,
        seek_delay_s: float = 0.0,
        seek_error: Exception | None = None,
    ) -> None:
        self.source_app_user_model_id = app_id
        self._props = FakeMediaProperties(title=title, artist=artist)
        self._playback_status = playback_status
        self._controls = controls
        self._timeline = timeline
        self._seek_return = seek_return
        self._seek_delay_s = seek_delay_s
        self._seek_error = seek_error
        self.media_props_calls = 0
        self.seek_calls: list[int] = []

    async def try_get_media_properties_async(self) -> FakeMediaProperties:
        self.media_props_calls += 1
        return self._props

    def get_playback_info(self) -> Any:
        return SimpleNamespace(playback_status=self._playback_status, controls=self._controls)

    def get_timeline_properties(self) -> Any:
        return self._timeline

    async def try_change_playback_position_async(self, requested_position: int) -> bool:
        self.seek_calls.append(requested_position)
        if self._seek_delay_s > 0.0:
            await asyncio.sleep(self._seek_delay_s)
        if self._seek_error is not None:
            raise self._seek_error
        return self._seek_return


class FakeSMTCManager:
    def __init__(self, session: FakeSMTCSession | None) -> None:
        self._session = session
        self.get_session_calls = 0

    def get_current_session(self) -> FakeSMTCSession | None:
        self.get_session_calls += 1
        return self._session


def _build_fake_winrt_module(manager: FakeSMTCManager) -> Any:
    class FakeSessionManagerClass:
        @staticmethod
        async def request_async() -> FakeSMTCManager:
            return manager

    return SimpleNamespace(
        GlobalSystemMediaTransportControlsSessionManager=FakeSessionManagerClass
    )


def test_null_provider_conforms_to_protocol_and_returns_unavailable() -> None:
    provider = NullNowPlayingProvider()
    assert isinstance(provider, NowPlayingProvider)
    assert provider.is_available is False
    track = provider.get_now_playing()
    assert track == UNAVAILABLE_TRACK
    assert track.available is False
    assert track.playback_status == "UNKNOWN"


def test_win_smtc_degrades_silently_on_import_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """WIN-REQ-08 Scenario 8.1: clean silent degradation when winrt is absent."""

    def missing_winrt() -> Any:
        raise ImportError("No module named 'winrt'")

    with caplog.at_level(logging.WARNING):
        provider = WinSMTCProvider(winrt_module_loader=missing_winrt)
        assert isinstance(provider, NowPlayingProvider)
        assert provider.is_available is False
        assert provider.get_now_playing() == UNAVAILABLE_TRACK
        assert provider.get_now_playing() == UNAVAILABLE_TRACK

    # Must not emit repetitive WARNING/ERROR logs
    assert len(caplog.records) == 0


def test_factory_returns_null_provider_when_winrt_missing() -> None:
    def missing_winrt() -> Any:
        raise ImportError("No module named 'winrt'")

    provider = create_now_playing_provider(winrt_module_loader=missing_winrt)
    assert isinstance(provider, NullNowPlayingProvider)
    assert provider.is_available is False


def test_win_smtc_reads_active_track_and_respects_cache_ttl(fake_clock: Any) -> None:
    """WIN-REQ-08 Scenario 8.2: mocked Spotify session + 1.5 s polling cache."""
    clock = fake_clock
    clock.set_ms(5000)
    session = FakeSMTCSession(
        title="Bohemian Rhapsody",
        artist="Queen",
        app_id="Spotify.exe",
        playback_status=4,  # Playing
    )
    manager = FakeSMTCManager(session)
    module = _build_fake_winrt_module(manager)

    provider = create_now_playing_provider(
        winrt_module_loader=lambda: module,
        clock_s=clock.monotonic,
        cache_ttl_s=1.5,
    )
    assert isinstance(provider, WinSMTCProvider)
    assert provider.is_available is True

    track = provider.get_now_playing()
    assert track.available is True
    assert track.title == "Bohemian Rhapsody"
    assert track.artist == "Queen"
    assert track.app_id == "Spotify.exe"
    assert track.playback_status == "PLAYING"
    assert session.media_props_calls == 1

    # Within 1.5 s cache TTL -> no extra WinRT call
    clock.advance_ms(1000)
    cached = provider.get_now_playing()
    assert cached == track
    assert session.media_props_calls == 1

    # After 1.5 s TTL -> refreshes from SMTC
    session._props = FakeMediaProperties(title="Don't Stop Me Now", artist="Queen")
    session._playback_status = 5  # Paused
    clock.advance_ms(600)
    refreshed = provider.get_now_playing()
    assert refreshed.title == "Don't Stop Me Now"
    assert refreshed.playback_status == "PAUSED"
    assert session.media_props_calls == 2


def test_win_smtc_handles_no_current_session_and_runtime_errors(fake_clock: Any) -> None:
    clock = fake_clock
    empty_manager = FakeSMTCManager(None)
    provider = WinSMTCProvider(
        winrt_module_loader=lambda: _build_fake_winrt_module(empty_manager),
        clock_s=clock.monotonic,
        cache_ttl_s=1.5,
    )
    assert provider.is_available is True
    assert provider.get_now_playing() == UNAVAILABLE_TRACK

    class ExplodingManager:
        @staticmethod
        async def request_async() -> Any:
            raise RuntimeError("WinRT activation error")

    broken_provider = WinSMTCProvider(
        winrt_module_loader=lambda: SimpleNamespace(
            GlobalSystemMediaTransportControlsSessionManager=ExplodingManager
        ),
        clock_s=clock.monotonic,
    )
    assert broken_provider.is_available is True
    assert broken_provider.get_now_playing() == UNAVAILABLE_TRACK


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (0, "STOPPED"),
        (1, "STOPPED"),
        (2, "UNKNOWN"),
        (3, "STOPPED"),
        (4, "PLAYING"),
        (5, "PAUSED"),
        (SimpleNamespace(name="PLAYING"), "PLAYING"),
        (SimpleNamespace(name="PAUSED"), "PAUSED"),
        (SimpleNamespace(name="CLOSED"), "STOPPED"),
        ("PLAYING", "PLAYING"),
        (None, "UNKNOWN"),
        (99, "UNKNOWN"),
    ],
)
def test_playback_status_mapping(raw: Any, expected: str) -> None:
    assert map_smtc_playback_status(raw) == expected


def test_null_provider_seek_relative_conforms_and_returns_false() -> None:
    provider = NullNowPlayingProvider()
    assert isinstance(provider, SeekController)
    assert provider.seek_relative(5.0) is False
    assert provider.seek_relative(-5.0, target_app="spotify.exe") is False


def test_win_smtc_seek_relative_with_timedelta_timeline() -> None:
    timeline = SimpleNamespace(
        position=datetime.timedelta(seconds=30),
        min_seek_time=datetime.timedelta(seconds=0),
        max_seek_time=datetime.timedelta(seconds=180),
    )
    session = FakeSMTCSession(
        controls=SimpleNamespace(is_playback_position_enabled=True),
        timeline=timeline,
    )
    provider = WinSMTCProvider(
        winrt_module_loader=lambda: _build_fake_winrt_module(FakeSMTCManager(session)),
    )
    assert isinstance(provider, SeekController)
    assert provider._seek_timeout_s == pytest.approx(DEFAULT_SMTC_SEEK_TIMEOUT_S)

    assert provider.seek_relative(5.0) is True
    assert session.seek_calls == [35 * 10_000_000]

    assert provider.seek_relative(-10.0) is True
    assert session.seek_calls[-1] == 20 * 10_000_000

    # Zero delta is a no-op returning False
    assert provider.seek_relative(0.0) is False
    assert len(session.seek_calls) == 2


def test_win_smtc_seek_relative_with_duration_ticks_and_start_end_fallback() -> None:
    ticks = 10_000_000
    timeline = SimpleNamespace(
        position=SimpleNamespace(duration=50 * ticks),
        start_time=SimpleNamespace(duration=10 * ticks),
        end_time=SimpleNamespace(duration=120 * ticks),
    )
    session = FakeSMTCSession(timeline=timeline)
    provider = WinSMTCProvider(
        winrt_module_loader=lambda: _build_fake_winrt_module(FakeSMTCManager(session)),
    )

    assert provider.seek_relative(7.5) is True
    assert session.seek_calls == [int(round(57.5 * ticks))]


def test_win_smtc_seek_relative_clamps_to_min_and_max_seek_time() -> None:
    ticks = 10_000_000
    timeline = SimpleNamespace(
        position=datetime.timedelta(seconds=15),
        min_seek_time=datetime.timedelta(seconds=10),
        max_seek_time=datetime.timedelta(seconds=20),
    )
    session = FakeSMTCSession(timeline=timeline)
    provider = WinSMTCProvider(
        winrt_module_loader=lambda: _build_fake_winrt_module(FakeSMTCManager(session)),
    )

    assert provider.seek_relative(30.0) is True
    assert session.seek_calls[-1] == 20 * ticks

    assert provider.seek_relative(-30.0) is True
    assert session.seek_calls[-1] == 10 * ticks


def test_win_smtc_seek_relative_bails_when_position_control_disabled() -> None:
    timeline = SimpleNamespace(
        position=datetime.timedelta(seconds=30),
        min_seek_time=datetime.timedelta(seconds=0),
        max_seek_time=datetime.timedelta(seconds=180),
    )
    session = FakeSMTCSession(
        controls=SimpleNamespace(is_playback_position_enabled=False),
        timeline=timeline,
    )
    provider = WinSMTCProvider(
        winrt_module_loader=lambda: _build_fake_winrt_module(FakeSMTCManager(session)),
    )

    assert provider.seek_relative(5.0) is False
    assert session.seek_calls == []


@pytest.mark.parametrize(
    "timeline",
    [
        None,
        SimpleNamespace(
            position=datetime.timedelta(seconds=0),
            min_seek_time=datetime.timedelta(seconds=0),
            max_seek_time=datetime.timedelta(seconds=0),
        ),
        SimpleNamespace(
            position=datetime.timedelta(seconds=42),
            min_seek_time=datetime.timedelta(seconds=10),
            max_seek_time=datetime.timedelta(seconds=10),
        ),
        SimpleNamespace(
            position=None,
            min_seek_time=datetime.timedelta(seconds=0),
            max_seek_time=datetime.timedelta(seconds=100),
        ),
    ],
)
def test_win_smtc_seek_relative_bails_on_unpopulated_or_livestream_timeline(
    timeline: Any,
) -> None:
    session = FakeSMTCSession(timeline=timeline)
    provider = WinSMTCProvider(
        winrt_module_loader=lambda: _build_fake_winrt_module(FakeSMTCManager(session)),
    )

    assert provider.seek_relative(5.0) is False
    assert session.seek_calls == []


def test_win_smtc_seek_relative_handles_timeout_exception_and_unavailable() -> None:
    timeline = SimpleNamespace(
        position=datetime.timedelta(seconds=20),
        min_seek_time=datetime.timedelta(seconds=0),
        max_seek_time=datetime.timedelta(seconds=100),
    )

    # Timeout case
    slow_session = FakeSMTCSession(timeline=timeline, seek_delay_s=0.2)
    slow_provider = WinSMTCProvider(
        winrt_module_loader=lambda: _build_fake_winrt_module(FakeSMTCManager(slow_session)),
        seek_timeout_s=0.02,
    )
    assert slow_provider.seek_relative(5.0) is False

    # Exception case
    failing_session = FakeSMTCSession(
        timeline=timeline,
        seek_error=RuntimeError("SMTC COM call failed"),
    )
    failing_provider = WinSMTCProvider(
        winrt_module_loader=lambda: _build_fake_winrt_module(FakeSMTCManager(failing_session)),
    )
    assert failing_provider.seek_relative(5.0) is False

    # Unavailable provider case
    unavailable_provider = WinSMTCProvider(
        winrt_module_loader=lambda: (_ for _ in ()).throw(ImportError("no winrt")),
    )
    assert unavailable_provider.seek_relative(5.0) is False


def test_win_smtc_read_seek_anchor_and_seek_absolute_ticks() -> None:
    ticks = 10_000_000
    timeline = SimpleNamespace(
        position=datetime.timedelta(seconds=45),
        min_seek_time=datetime.timedelta(seconds=5),
        max_seek_time=datetime.timedelta(seconds=200),
    )
    session = FakeSMTCSession(
        controls=SimpleNamespace(is_playback_position_enabled=True),
        timeline=timeline,
    )
    provider = WinSMTCProvider(
        winrt_module_loader=lambda: _build_fake_winrt_module(FakeSMTCManager(session)),
    )

    assert provider.read_seek_anchor() == (45 * ticks, 5 * ticks, 200 * ticks)
    assert provider.seek_absolute_ticks(60 * ticks) is True
    assert session.seek_calls == [60 * ticks]

    # Disabled position control -> anchor is None
    session._controls = SimpleNamespace(is_playback_position_enabled=False)
    assert provider.read_seek_anchor() is None

    # Livestream / zero-length timeline -> anchor is None
    session._controls = SimpleNamespace(is_playback_position_enabled=True)
    session._timeline = SimpleNamespace(
        position=datetime.timedelta(seconds=10),
        min_seek_time=datetime.timedelta(seconds=10),
        max_seek_time=datetime.timedelta(seconds=10),
    )
    assert provider.read_seek_anchor() is None

    # Null provider returns None / False
    null_provider = NullNowPlayingProvider()
    assert null_provider.read_seek_anchor() is None
    assert null_provider.seek_absolute_ticks(10 * ticks) is False


def test_smtc_scrub_worker_anchors_once_coalesces_moves_clamps_and_commits_on_end() -> None:
    ticks = 10_000_000
    first_seek_started = threading.Event()
    allow_first_seek_finish = threading.Event()
    all_done = threading.Event()

    class _CoalescingFakeProvider:
        def __init__(self) -> None:
            self.is_available = True
            self.anchor_calls = 0
            self.seek_calls: list[int] = []
            self.anchor: tuple[int, int, int] | None = (50 * ticks, 10 * ticks, 100 * ticks)

        def read_seek_anchor(
            self,
            timeout_s: float | None = None,
        ) -> tuple[int, int, int] | None:
            del timeout_s
            self.anchor_calls += 1
            return self.anchor

        def seek_absolute_ticks(
            self,
            target_ticks: int,
            timeout_s: float | None = None,
        ) -> bool:
            del timeout_s
            self.seek_calls.append(target_ticks)
            if len(self.seek_calls) == 1:
                first_seek_started.set()
                allow_first_seek_finish.wait(timeout=2.0)
            if target_ticks == 75 * ticks:
                all_done.set()
            return True

    provider = _CoalescingFakeProvider()
    worker = SMTCScrubWorker(provider)  # type: ignore[arg-type]
    assert isinstance(worker, ScrubController)
    assert worker.is_available is True

    try:
        # Move before start fails cleanly
        assert worker.scrub("move", 5.0) is False

        # Start anchors once and lazily starts the background worker thread
        assert worker.scrub("start", 0.0) is True
        assert provider.anchor_calls == 1

        # First move wakes the worker and blocks inside the first seek
        assert worker.scrub("move", 10.0) is True
        assert first_seek_started.wait(timeout=2.0)

        # Rapid burst of moves while worker is busy -> must coalesce into latest clamped slot!
        assert worker.scrub("move", 15.0) is True
        assert worker.scrub("move", 20.0) is True
        assert worker.scrub("move", 500.0) is True  # clamps to max_ticks = 100s
        assert worker.scrub("move", -500.0) is True  # clamps to min_ticks = 10s
        assert worker.scrub("move", 25.0) is True  # 50 + 25 = 75s wins the single slot

        allow_first_seek_finish.set()
        assert all_done.wait(timeout=2.0)

        # Coalescing verified: only the first move (60s) and the latest coalesced move (75s) ran
        assert provider.seek_calls == [60 * ticks, 75 * ticks]
        assert provider.anchor_calls == 1

        # End commits final target (clamped) and clears anchor
        assert worker.scrub("end", 200.0) is True
        deadline = time.monotonic() + 2.0
        while len(provider.seek_calls) < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert provider.seek_calls[-1] == 100 * ticks

        # After end, anchor is cleared -> further moves return False
        assert worker.scrub("move", 5.0) is False
    finally:
        allow_first_seek_finish.set()
        worker.stop()


def test_smtc_scrub_worker_returns_false_on_unseekable_or_unavailable_provider() -> None:
    # Livestream / unseekable SMTC timeline
    livestream = SimpleNamespace(
        position=datetime.timedelta(seconds=0),
        min_seek_time=datetime.timedelta(seconds=0),
        max_seek_time=datetime.timedelta(seconds=0),
    )
    session = FakeSMTCSession(timeline=livestream)
    provider = WinSMTCProvider(
        winrt_module_loader=lambda: _build_fake_winrt_module(FakeSMTCManager(session)),
    )
    worker = SMTCScrubWorker(provider)
    try:
        assert worker.is_available is True
        assert worker.scrub("start", 0.0) is False
        assert worker.scrub("move", 5.0) is False
        assert worker.scrub("end", 5.0) is False
        assert session.seek_calls == []
    finally:
        worker.stop()

    # Null / unavailable provider
    null_worker = SMTCScrubWorker(NullNowPlayingProvider())
    try:
        assert null_worker.is_available is False
        assert null_worker.scrub("start", 0.0) is False
    finally:
        null_worker.stop()

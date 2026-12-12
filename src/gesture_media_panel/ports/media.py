"""Media transport and Now Playing metadata port contracts (WIN-REQ-07, WIN-REQ-08)."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from gesture_media_panel.domain.events import SeekScrubPhase
from gesture_media_panel.domain.models import MediaCommand, NowPlayingTrack


@runtime_checkable
class MediaController(Protocol):
    """Discrete media command dispatcher (Win32 SendInput in MVP; Extension in Phase 2)."""

    def send_command(self, command: MediaCommand, *, target_app: str = "master") -> bool: ...
    def supports(self, command: MediaCommand) -> bool: ...


@runtime_checkable
class NowPlayingProvider(Protocol):
    """Optional 'Now Playing' metadata provider (WinRT SMTC or Phase 2 extension)."""

    def get_now_playing(self) -> NowPlayingTrack | None: ...

    @property
    def is_available(self) -> bool: ...


@runtime_checkable
class SeekController(Protocol):
    """Optional relative timeline seek controller (e.g., Windows SMTC)."""

    @property
    def is_available(self) -> bool: ...

    def seek_relative(self, delta_seconds: float, *, target_app: str = "master") -> bool: ...


@runtime_checkable
class ScrubController(Protocol):
    """Optional continuous timeline scrub controller (Extension or Windows SMTC)."""

    @property
    def is_available(self) -> bool: ...

    def scrub(
        self,
        phase: SeekScrubPhase,
        delta_seconds: float,
        *,
        normalized_delta: float = 0.0,
        target_app: str = "master",
    ) -> bool: ...

"""Windows audio control port contract (WIN-REQ-01..06)."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from gesture_media_panel.domain.models import AudioSessionInfo, AudioState


@runtime_checkable
class AudioController(Protocol):
    """Master and per-application Windows volume/mute controller."""

    def start(self) -> None: ...
    def stop(self) -> None: ...

    def set_volume(
        self,
        level_scalar: float,
        target_app: str,
        *,
        fallback_to_master: bool = True,
    ) -> None: ...

    def toggle_mute(self, target_app: str, *, fallback_to_master: bool = True) -> None: ...

    def set_mute(
        self,
        muted: bool,
        target_app: str,
        *,
        fallback_to_master: bool = True,
    ) -> None: ...

    def select_target(
        self,
        target_app: str,
        *,
        fallback_to_master: bool = True,
    ) -> AudioState: ...

    def get_state(self) -> AudioState: ...
    def list_sessions(self) -> tuple[AudioSessionInfo, ...]: ...

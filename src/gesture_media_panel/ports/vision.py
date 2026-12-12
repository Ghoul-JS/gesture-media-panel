"""Vision acquisition port contracts (VIS-REQ-02, VIS-REQ-03)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from gesture_media_panel.domain.events import HandFrame
from gesture_media_panel.domain.models import CameraConfig


@dataclass(frozen=True, slots=True)
class CapturedVisionFrame:
    """Atomic vision capture result with optional JPEG bytes for on-demand MJPEG preview."""

    hand_frame: HandFrame
    preview_jpeg: bytes | None = None


@runtime_checkable
class FrameSource(Protocol):
    """Low-level camera capture sub-port (OpenCV DirectShow)."""

    def open(self, config: CameraConfig) -> None: ...
    def read(self) -> tuple[bool, Any | None, int]: ...
    def release(self) -> None: ...

    @property
    def is_open(self) -> bool: ...


@runtime_checkable
class HandTracker(Protocol):
    """Hand landmark detection sub-port (MediaPipe Tasks HandLandmarker)."""

    def initialize(self, model_path: str, config: CameraConfig) -> None: ...

    def detect(
        self,
        rgb_frame: Any,
        timestamp_ms: int,
        mirror_x: bool,
        frame_id: int,
        fps_actual: float,
    ) -> HandFrame: ...

    def close(self) -> None: ...


@runtime_checkable
class VisionSource(Protocol):
    """Primary HandFrame acquisition port with true hardware camera release."""

    def start(self, config: CameraConfig) -> None: ...
    def stop(self) -> None: ...
    def read_hand_frame(self, *, encode_preview_jpeg: bool = False) -> CapturedVisionFrame: ...
    def update_config(self, config: CameraConfig) -> None: ...

    @property
    def is_running(self) -> bool: ...

"""Composite OpenCV + MediaPipe VisionSource with on-demand MJPEG encoding (VIS-REQ-02,05,09,10)."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from gesture_media_panel.domain.models import CameraConfig
from gesture_media_panel.ports.vision import (
    CapturedVisionFrame,
    FrameSource,
    HandTracker,
)

logger = logging.getLogger(__name__)

DEFAULT_JPEG_QUALITY: int = 70
MIN_JPEG_QUALITY: int = 40
MAX_JPEG_QUALITY: int = 90
DEFAULT_PREVIEW_MAX_FPS: float = 15.0
_FPS_EMA_ALPHA: float = 0.25


class FrameReadError(RuntimeError):
    """Raised when FrameSource.read() fails to produce a frame (e.g. camera busy/disconnected)."""

    def __init__(self, message: str, *, timestamp_ms: int) -> None:
        super().__init__(message)
        self.timestamp_ms = timestamp_ms


def _import_cv2() -> Any:
    import cv2  # noqa: PLC0415

    return cv2


class OpenCVMediaPipeVisionSource:
    """Composes FrameSource + HandTracker with strict zero-disk privacy and on-demand JPEG."""

    def __init__(
        self,
        *,
        frame_source: FrameSource,
        hand_tracker: HandTracker,
        model_path: str | Path | None = None,
        jpeg_quality: int = DEFAULT_JPEG_QUALITY,
        preview_max_fps: float = DEFAULT_PREVIEW_MAX_FPS,
        cv2_module: Any | None = None,
    ) -> None:
        if not (MIN_JPEG_QUALITY <= jpeg_quality <= MAX_JPEG_QUALITY):
            raise ValueError(
                f"jpeg_quality must be within [{MIN_JPEG_QUALITY}, {MAX_JPEG_QUALITY}]"
            )
        if preview_max_fps <= 0.0:
            raise ValueError("preview_max_fps must be > 0")

        self._frame_source = frame_source
        self._hand_tracker = hand_tracker
        self._model_path: Path | None = Path(model_path) if model_path is not None else None
        self._jpeg_quality = int(jpeg_quality)
        self._preview_max_fps = float(preview_max_fps)
        self._preview_min_interval_ms: float = 1000.0 / self._preview_max_fps
        self._cv2: Any | None = cv2_module

        self._config: CameraConfig = CameraConfig()
        self._tracker_initialized: bool = False
        self._tracker_conf_key: tuple[str, float, float, float] | None = None
        self._running: bool = False
        self._frame_id: int = 0
        self._prev_frame_ts_ms: int | None = None
        self._fps_ema: float = 0.0
        self._last_preview_ts_ms: int | None = None

    @property
    def is_running(self) -> bool:
        """Return True iff the camera capture pipeline is actively open and running."""
        return self._running and self._frame_source.is_open

    @property
    def config(self) -> CameraConfig:
        return self._config

    @property
    def model_path(self) -> Path | None:
        return self._model_path

    def set_model_path(self, model_path: str | Path) -> None:
        """Set or update the local path to hand_landmarker.task."""
        resolved = Path(model_path)
        if self._model_path != resolved:
            self._model_path = resolved
            self._tracker_initialized = False
            self._tracker_conf_key = None

    def _get_cv2(self) -> Any:
        if self._cv2 is None:
            self._cv2 = _import_cv2()
        return self._cv2

    def _ensure_tracker_initialized(self, config: CameraConfig) -> None:
        if self._model_path is None:
            raise RuntimeError("Model path must be configured before starting VisionSource.")

        desired_key = (
            str(self._model_path),
            config.min_detection_confidence,
            config.min_presence_confidence,
            config.min_tracking_confidence,
        )
        if not self._tracker_initialized or self._tracker_conf_key != desired_key:
            self._hand_tracker.initialize(str(self._model_path), config)
            self._tracker_initialized = True
            self._tracker_conf_key = desired_key

    def start(self, config: CameraConfig) -> None:
        """Initialize HandTracker if needed and open hardware camera capture."""
        self._ensure_tracker_initialized(config)
        try:
            self._frame_source.open(config)
        except Exception:
            self._running = False
            raise

        self._config = config
        self._running = True
        self._prev_frame_ts_ms = None
        self._fps_ema = 0.0
        self._last_preview_ts_ms = None

    def stop(self) -> None:
        """Immediately release the hardware webcam handle while keeping tracker warm for resume."""
        self._running = False
        self._prev_frame_ts_ms = None
        self._fps_ema = 0.0
        self._last_preview_ts_ms = None
        self._frame_source.release()

    def close(self) -> None:
        """Full shutdown: release hardware webcam handle and close MediaPipe HandLandmarker."""
        self.stop()
        if self._tracker_initialized:
            self._hand_tracker.close()
            self._tracker_initialized = False
            self._tracker_conf_key = None

    def update_config(self, config: CameraConfig) -> None:
        """Hot-apply CameraConfig; mirror_x applies on the very next frame with zero restart."""
        prev = self._config
        self._config = config

        if not self._running:
            return

        camera_hw_changed = (
            prev.device_index != config.device_index
            or prev.width != config.width
            or prev.height != config.height
        )
        tracker_conf_changed = (
            prev.min_detection_confidence != config.min_detection_confidence
            or prev.min_presence_confidence != config.min_presence_confidence
            or prev.min_tracking_confidence != config.min_tracking_confidence
        )

        if tracker_conf_changed and self._model_path is not None:
            self._ensure_tracker_initialized(config)

        if camera_hw_changed:
            self._frame_source.release()
            self._frame_source.open(config)
            self._prev_frame_ts_ms = None
            self._last_preview_ts_ms = None

    def read_hand_frame(self, *, encode_preview_jpeg: bool = False) -> CapturedVisionFrame:
        """Read 1 frame, convert BGR->RGB, run HandTracker, and optionally encode throttled JPEG."""
        if not self._running:
            raise RuntimeError("VisionSource is not running; call start() first.")

        ok, bgr_frame, ts_ms = self._frame_source.read()
        if not ok or bgr_frame is None:
            raise FrameReadError(
                f"FrameSource failed to read frame at {ts_ms} ms.",
                timestamp_ms=ts_ms,
            )

        self._frame_id += 1
        fps_actual = self._update_fps(ts_ms)

        cv2 = self._get_cv2()
        rgb_frame = cv2.cvtColor(bgr_frame, cv2.COLOR_BGR2RGB)
        hand_frame = self._hand_tracker.detect(
            rgb_frame,
            ts_ms,
            self._config.mirror_x,
            self._frame_id,
            fps_actual,
        )

        preview_jpeg: bytes | None = None
        if encode_preview_jpeg and self._should_encode_preview(ts_ms):
            frame_for_jpeg = (
                cv2.flip(bgr_frame, 1) if self._config.mirror_x else bgr_frame
            )
            encoded_ok, buffer = cv2.imencode(
                ".jpg",
                frame_for_jpeg,
                [int(cv2.IMWRITE_JPEG_QUALITY), self._jpeg_quality],
            )
            if encoded_ok:
                preview_jpeg = bytes(buffer.tobytes())
                self._last_preview_ts_ms = ts_ms

        return CapturedVisionFrame(hand_frame=hand_frame, preview_jpeg=preview_jpeg)

    def _update_fps(self, ts_ms: int) -> float:
        if self._prev_frame_ts_ms is not None:
            dt_ms = ts_ms - self._prev_frame_ts_ms
            if dt_ms > 0:
                inst_fps = 1000.0 / float(dt_ms)
                if self._fps_ema <= 0.0:
                    self._fps_ema = inst_fps
                else:
                    self._fps_ema = (
                        _FPS_EMA_ALPHA * inst_fps + (1.0 - _FPS_EMA_ALPHA) * self._fps_ema
                    )
        self._prev_frame_ts_ms = ts_ms
        return round(self._fps_ema, 2)

    def _should_encode_preview(self, ts_ms: int) -> bool:
        if self._last_preview_ts_ms is None:
            return True
        return float(ts_ms - self._last_preview_ts_ms) >= self._preview_min_interval_ms

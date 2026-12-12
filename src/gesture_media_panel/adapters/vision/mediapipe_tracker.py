"""MediaPipe Tasks HandLandmarker adapter implementing HandTracker (VIS-REQ-03, VIS-REQ-05)."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any, Literal

from gesture_media_panel.domain.events import HandFrame
from gesture_media_panel.domain.models import CameraConfig, Landmark2D

logger = logging.getLogger(__name__)

_EXPECTED_LANDMARKS = 21

LandmarkerFactory = Callable[[str, CameraConfig], Any]
ImageFactory = Callable[[Any], Any]


def _clamp01(value: float) -> float:
    if value < 0.0:
        return 0.0
    if value > 1.0:
        return 1.0
    return value


def _default_landmarker_factory(model_path: str, config: CameraConfig) -> Any:
    """Create a MediaPipe Tasks HandLandmarker configured in RunningMode.VIDEO (num_hands=1)."""
    from mediapipe.tasks.python.core.base_options import BaseOptions  # noqa: PLC0415
    from mediapipe.tasks.python.vision.core.vision_task_running_mode import (  # noqa: PLC0415
        VisionTaskRunningMode,
    )
    from mediapipe.tasks.python.vision.hand_landmarker import (  # noqa: PLC0415
        HandLandmarker,
        HandLandmarkerOptions,
    )

    options = HandLandmarkerOptions(
        base_options=BaseOptions(model_asset_path=str(model_path)),
        running_mode=VisionTaskRunningMode.VIDEO,
        num_hands=1,
        min_hand_detection_confidence=float(config.min_detection_confidence),
        min_hand_presence_confidence=float(config.min_presence_confidence),
        min_tracking_confidence=float(config.min_tracking_confidence),
    )
    return HandLandmarker.create_from_options(options)


def _default_image_factory(rgb_frame: Any) -> Any:
    """Wrap a contiguous uint8 RGB ndarray into a MediaPipe Tasks Image."""
    import numpy as np  # noqa: PLC0415
    from mediapipe.tasks.python.vision.core.image import Image, ImageFormat  # noqa: PLC0415

    contiguous = np.ascontiguousarray(rgb_frame)
    return Image(image_format=ImageFormat.SRGB, data=contiguous)


class MediaPipeHandTracker:
    """HandTracker adapter over MediaPipe Tasks HandLandmarker in RunningMode.VIDEO."""

    def __init__(
        self,
        *,
        landmarker_factory: LandmarkerFactory | None = None,
        image_factory: ImageFactory | None = None,
    ) -> None:
        self._landmarker_factory: LandmarkerFactory = (
            landmarker_factory or _default_landmarker_factory
        )
        self._image_factory: ImageFactory = image_factory or _default_image_factory
        self._landmarker: Any | None = None
        self._last_timestamp_ms: int | None = None
        self._model_path: str | None = None

    @property
    def is_initialized(self) -> bool:
        """Return True iff the underlying HandLandmarker instance is active."""
        return self._landmarker is not None

    @property
    def last_timestamp_ms(self) -> int | None:
        """Last strictly monotonic timestamp delivered to detect_for_video()."""
        return self._last_timestamp_ms

    def initialize(self, model_path: str, config: CameraConfig) -> None:
        """Initialize (or re-initialize) HandLandmarker in RunningMode.VIDEO with num_hands=1."""
        if self._landmarker is not None:
            self.close()

        self._landmarker = self._landmarker_factory(str(model_path), config)
        self._model_path = str(model_path)
        self._last_timestamp_ms = None
        logger.info(
            "MediaPipeHandTracker initialized "
            "(mode=VIDEO, num_hands=1, det=%.2f, pres=%.2f, trk=%.2f).",
            config.min_detection_confidence,
            config.min_presence_confidence,
            config.min_tracking_confidence,
        )

    def detect(
        self,
        rgb_frame: Any,
        timestamp_ms: int,
        mirror_x: bool,
        frame_id: int,
        fps_actual: float,
    ) -> HandFrame:
        """Run synchronous VIDEO inference with strict timestamp monotonicity and mirror_x."""
        if self._landmarker is None:
            raise RuntimeError("MediaPipeHandTracker.initialize() must be called before detect().")

        ts = int(timestamp_ms)
        if self._last_timestamp_ms is not None and ts <= self._last_timestamp_ms:
            ts = self._last_timestamp_ms + 1
        self._last_timestamp_ms = ts

        mp_image = self._image_factory(rgb_frame)
        result = self._landmarker.detect_for_video(mp_image, ts)

        raw_hands = getattr(result, "hand_landmarks", None) or []
        if not raw_hands or len(raw_hands[0]) != _EXPECTED_LANDMARKS:
            return HandFrame(
                frame_id=frame_id,
                timestamp_ms=ts,
                hand_present=False,
                landmarks=(),
                handedness="Unknown",
                confidence=0.0,
                mirrored=mirror_x,
                fps_actual=fps_actual,
            )

        first_hand = raw_hands[0]
        landmarks = tuple(
            Landmark2D(
                x=_clamp01(1.0 - float(lm.x)) if mirror_x else _clamp01(float(lm.x)),
                y=_clamp01(float(lm.y)),
                z=float(getattr(lm, "z", 0.0)),
            )
            for lm in first_hand
        )

        handedness, confidence = self._extract_handedness(result)
        return HandFrame(
            frame_id=frame_id,
            timestamp_ms=ts,
            hand_present=True,
            landmarks=landmarks,
            handedness=handedness,
            confidence=confidence,
            mirrored=mirror_x,
            fps_actual=fps_actual,
        )

    def close(self) -> None:
        """Release underlying MediaPipe Tasks HandLandmarker resources cleanly."""
        landmarker = self._landmarker
        self._landmarker = None
        self._last_timestamp_ms = None
        if landmarker is None:
            return
        try:
            landmarker.close()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Ignoring error while closing HandLandmarker: %s", exc)

    @staticmethod
    def _extract_handedness(result: Any) -> tuple[Literal["Left", "Right", "Unknown"], float]:
        raw_handedness = getattr(result, "handedness", None) or []
        if not raw_handedness or not raw_handedness[0]:
            return ("Unknown", 0.0)

        category = raw_handedness[0][0]
        label = (
            getattr(category, "category_name", None)
            or getattr(category, "display_name", None)
            or "Unknown"
        )
        normalized: Literal["Left", "Right", "Unknown"]
        if label == "Left":
            normalized = "Left"
        elif label == "Right":
            normalized = "Right"
        else:
            normalized = "Unknown"

        score = _clamp01(float(getattr(category, "score", 0.0)))
        return (normalized, score)

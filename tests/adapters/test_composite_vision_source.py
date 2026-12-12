"""Offline unit tests for OpenCVMediaPipeVisionSource (VIS-REQ-02, 05, 09, 10)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
import pytest

from gesture_media_panel.adapters.vision.composite_vision_source import (
    FrameReadError,
    OpenCVMediaPipeVisionSource,
)
from gesture_media_panel.domain.events import HandFrame
from gesture_media_panel.domain.models import CameraConfig
from gesture_media_panel.ports.vision import VisionSource


class _FakeFrameSource:
    def __init__(self, clock_ms, *, fail_next_read: bool = False) -> None:
        self._clock_ms = clock_ms
        self._open = False
        self.open_calls: list[CameraConfig] = []
        self.release_calls: int = 0
        self.read_calls: int = 0
        self.fail_next_read = fail_next_read
        # Distinctive asymmetric BGR frame so BGR->RGB and horizontal flip are verifiable
        self._bgr = np.zeros((4, 6, 3), dtype=np.uint8)
        self._bgr[:, 0, :] = [10, 20, 30]  # left column: B=10, G=20, R=30
        self._bgr[:, -1, :] = [40, 50, 60]  # right column: B=40, G=50, R=60

    @property
    def is_open(self) -> bool:
        return self._open

    def open(self, config: CameraConfig) -> None:
        self.open_calls.append(config)
        self._open = True

    def read(self) -> tuple[bool, Any | None, int]:
        self.read_calls += 1
        ts = self._clock_ms()
        if not self._open or self.fail_next_read:
            return (False, None, ts)
        return (True, self._bgr.copy(), ts)

    def release(self) -> None:
        self.release_calls += 1
        self._open = False


class _FakeHandTracker:
    def __init__(self) -> None:
        self.init_calls: list[tuple[str, CameraConfig]] = []
        self.detect_calls: list[dict[str, Any]] = []
        self.close_calls: int = 0

    def initialize(self, model_path: str, config: CameraConfig) -> None:
        self.init_calls.append((model_path, config))

    def detect(
        self,
        rgb_frame: Any,
        timestamp_ms: int,
        mirror_x: bool,
        frame_id: int,
        fps_actual: float,
    ) -> HandFrame:
        self.detect_calls.append(
            {
                "rgb_frame": rgb_frame,
                "timestamp_ms": timestamp_ms,
                "mirror_x": mirror_x,
                "frame_id": frame_id,
                "fps_actual": fps_actual,
            }
        )
        return HandFrame(
            frame_id=frame_id,
            timestamp_ms=timestamp_ms,
            hand_present=False,
            landmarks=(),
            mirrored=mirror_x,
            fps_actual=fps_actual,
        )

    def close(self) -> None:
        self.close_calls += 1


class _SpyCV2:
    COLOR_BGR2RGB = 4
    IMWRITE_JPEG_QUALITY = 1

    def __init__(self) -> None:
        self.cvt_calls: int = 0
        self.flip_calls: list[int] = []
        self.imencode_calls: list[dict[str, Any]] = []

    def cvtColor(self, frame: np.ndarray, code: int) -> np.ndarray:  # noqa: N802
        assert code == self.COLOR_BGR2RGB
        self.cvt_calls += 1
        return frame[..., ::-1].copy()

    def flip(self, frame: np.ndarray, flip_code: int) -> np.ndarray:
        self.flip_calls.append(flip_code)
        return np.fliplr(frame).copy()

    def imencode(
        self,
        ext: str,
        frame: np.ndarray,
        params: list[int],
    ) -> tuple[bool, np.ndarray]:
        self.imencode_calls.append(
            {
                "ext": ext,
                "first_pixel": tuple(int(v) for v in frame[0, 0]),
                "params": list(params),
            }
        )
        return (True, np.frombuffer(b"\xff\xd8FAKEJPEG\xff\xd9", dtype=np.uint8))


def test_composite_vision_source_satisfies_protocol(fake_clock) -> None:
    src = OpenCVMediaPipeVisionSource(
        frame_source=_FakeFrameSource(fake_clock.monotonic_ms),
        hand_tracker=_FakeHandTracker(),
        model_path="model.task",
        cv2_module=_SpyCV2(),
    )
    assert isinstance(src, VisionSource)
    assert src.is_running is False


def test_zero_jpeg_encodes_over_100_frames_when_preview_disabled(fake_clock) -> None:
    frame_src = _FakeFrameSource(fake_clock.monotonic_ms)
    tracker = _FakeHandTracker()
    spy_cv2 = _SpyCV2()
    vision = OpenCVMediaPipeVisionSource(
        frame_source=frame_src,
        hand_tracker=tracker,
        model_path="hand_landmarker.task",
        cv2_module=spy_cv2,
    )
    vision.start(CameraConfig(mirror_x=True))

    for _ in range(100):
        fake_clock.advance_ms(33)
        captured = vision.read_hand_frame(encode_preview_jpeg=False)
        assert captured.preview_jpeg is None

    # BGR -> RGB verified on every frame (left pixel B=10,G=20,R=30 -> R=30,G=20,B=10)
    assert spy_cv2.cvt_calls == 100
    assert tuple(int(v) for v in tracker.detect_calls[0]["rgb_frame"][0, 0]) == (30, 20, 10)
    # Strict VIS-REQ-09 Escenario 9.1: 0 imencode and 0 flip calls
    assert len(spy_cv2.imencode_calls) == 0
    assert len(spy_cv2.flip_calls) == 0


def test_jpeg_preview_throttled_to_15_fps_and_mirrored_when_mirror_x_true(fake_clock) -> None:
    frame_src = _FakeFrameSource(fake_clock.monotonic_ms)
    tracker = _FakeHandTracker()
    spy_cv2 = _SpyCV2()
    vision = OpenCVMediaPipeVisionSource(
        frame_source=frame_src,
        hand_tracker=tracker,
        model_path="hand_landmarker.task",
        jpeg_quality=70,
        preview_max_fps=15.0,
        cv2_module=spy_cv2,
    )
    vision.start(CameraConfig(mirror_x=True))

    # VIS-REQ-09 Escenario 9.2: 30 frames over 1.0 s at 30 Hz -> <= 15 JPEG encodes
    encoded_frames = 0
    start_ms = fake_clock.now_ms
    for idx in range(30):
        fake_clock.set_ms(start_ms + round(idx * (1000.0 / 30.0)))
        captured = vision.read_hand_frame(encode_preview_jpeg=True)
        if captured.preview_jpeg is not None:
            encoded_frames += 1

    assert 1 <= encoded_frames <= 15
    assert len(spy_cv2.imencode_calls) == encoded_frames
    # Quality 70 and horizontal flip applied (right pixel [40,50,60] moved to left [0,0])
    assert all(
        call["ext"] == ".jpg" and call["params"] == [_SpyCV2.IMWRITE_JPEG_QUALITY, 70]
        for call in spy_cv2.imencode_calls
    )
    assert spy_cv2.flip_calls == [1] * encoded_frames
    assert spy_cv2.imencode_calls[0]["first_pixel"] == (40, 50, 60)

    # Disabling preview stops encoding on the very next frame
    fake_clock.advance_ms(200)
    captured_off = vision.read_hand_frame(encode_preview_jpeg=False)
    assert captured_off.preview_jpeg is None
    assert len(spy_cv2.imencode_calls) == encoded_frames


def test_hot_update_mirror_x_false_skips_cv2_flip_on_next_frame(fake_clock) -> None:
    frame_src = _FakeFrameSource(fake_clock.monotonic_ms)
    tracker = _FakeHandTracker()
    spy_cv2 = _SpyCV2()
    vision = OpenCVMediaPipeVisionSource(
        frame_source=frame_src,
        hand_tracker=tracker,
        model_path="hand_landmarker.task",
        cv2_module=spy_cv2,
    )
    vision.start(CameraConfig(mirror_x=True))
    vision.update_config(CameraConfig(mirror_x=False))

    captured = vision.read_hand_frame(encode_preview_jpeg=True)
    assert captured.preview_jpeg is not None
    assert spy_cv2.flip_calls == []
    # Unflipped left pixel remains [10, 20, 30]
    assert spy_cv2.imencode_calls[0]["first_pixel"] == (10, 20, 30)
    assert captured.hand_frame.mirrored is False
    # Hardware did not reopen for mirror_x-only change
    assert len(frame_src.open_calls) == 1


def test_failed_frame_read_raises_frame_read_error(fake_clock) -> None:
    frame_src = _FakeFrameSource(fake_clock.monotonic_ms, fail_next_read=True)
    vision = OpenCVMediaPipeVisionSource(
        frame_source=frame_src,
        hand_tracker=_FakeHandTracker(),
        model_path="hand_landmarker.task",
        cv2_module=_SpyCV2(),
    )
    vision.start(CameraConfig())

    with pytest.raises(FrameReadError) as exc_info:
        vision.read_hand_frame()
    assert exc_info.value.timestamp_ms == fake_clock.now_ms


def test_stop_releases_camera_only_and_close_also_closes_tracker(fake_clock) -> None:
    frame_src = _FakeFrameSource(fake_clock.monotonic_ms)
    tracker = _FakeHandTracker()
    vision = OpenCVMediaPipeVisionSource(
        frame_source=frame_src,
        hand_tracker=tracker,
        model_path="hand_landmarker.task",
        cv2_module=_SpyCV2(),
    )
    vision.start(CameraConfig())
    assert vision.is_running is True

    vision.stop()
    assert vision.is_running is False
    assert frame_src.release_calls == 1
    assert tracker.close_calls == 0

    vision.close()
    assert tracker.close_calls == 1


def test_composite_vision_source_never_writes_images_to_disk() -> None:
    src_path = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "gesture_media_panel"
        / "adapters"
        / "vision"
        / "composite_vision_source.py"
    )
    text = src_path.read_text(encoding="utf-8")
    assert "imwrite" not in text
    assert "matplotlib" not in text

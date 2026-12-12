"""Offline unit tests for MediaPipeHandTracker (VIS-REQ-03, VIS-REQ-05)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from gesture_media_panel.adapters.vision.mediapipe_tracker import MediaPipeHandTracker
from gesture_media_panel.domain.models import CameraConfig
from gesture_media_panel.ports.vision import HandTracker


@dataclass
class _FakeNormLandmark:
    x: float
    y: float
    z: float = 0.0


@dataclass
class _FakeCategory:
    category_name: str
    score: float


@dataclass
class _FakeResult:
    hand_landmarks: list[list[_FakeNormLandmark]]
    handedness: list[list[_FakeCategory]]


class _FakeHandLandmarker:
    def __init__(self, results: list[_FakeResult]) -> None:
        self._results = list(results)
        self.timestamps: list[int] = []
        self.close_calls: int = 0

    def detect_for_video(self, image: Any, timestamp_ms: int) -> _FakeResult:
        if self.timestamps and timestamp_ms <= self.timestamps[-1]:
            raise ValueError("Timestamps must be strictly increasing in VIDEO mode")
        self.timestamps.append(timestamp_ms)
        if self._results:
            return self._results.pop(0)
        return _FakeResult(hand_landmarks=[], handedness=[])

    def close(self) -> None:
        self.close_calls += 1


def _make_raw_hand(x_val: float, y_val: float = 0.5) -> list[_FakeNormLandmark]:
    return [_FakeNormLandmark(x=x_val, y=y_val, z=-0.01 * i) for i in range(21)]


def test_mediapipe_tracker_satisfies_hand_tracker_protocol() -> None:
    tracker = MediaPipeHandTracker(
        landmarker_factory=lambda _p, _c: _FakeHandLandmarker([]),
        image_factory=lambda frame: frame,
    )
    assert isinstance(tracker, HandTracker)
    assert tracker.is_initialized is False


def test_detect_before_initialize_raises_runtime_error() -> None:
    tracker = MediaPipeHandTracker(
        landmarker_factory=lambda _p, _c: _FakeHandLandmarker([]),
        image_factory=lambda frame: frame,
    )
    with pytest.raises(RuntimeError):
        tracker.detect(np.zeros((4, 4, 3), dtype=np.uint8), 1000, True, 1, 30.0)


def test_strictly_monotonic_timestamp_guard_handles_duplicate_and_backwards_timestamps() -> None:
    fake_landmarker = _FakeHandLandmarker(
        [
            _FakeResult(
                hand_landmarks=[_make_raw_hand(0.5)],
                handedness=[[_FakeCategory("Right", 0.94)]],
            ),
            _FakeResult(
                hand_landmarks=[_make_raw_hand(0.5)],
                handedness=[[_FakeCategory("Right", 0.94)]],
            ),
            _FakeResult(hand_landmarks=[], handedness=[]),
        ]
    )
    tracker = MediaPipeHandTracker(
        landmarker_factory=lambda _p, _c: fake_landmarker,
        image_factory=lambda frame: frame,
    )
    tracker.initialize("model.task", CameraConfig())
    dummy_rgb = np.zeros((480, 640, 3), dtype=np.uint8)

    f1 = tracker.detect(dummy_rgb, timestamp_ms=1000, mirror_x=True, frame_id=1, fps_actual=30.0)
    f2 = tracker.detect(dummy_rgb, timestamp_ms=1000, mirror_x=True, frame_id=2, fps_actual=30.0)
    f3 = tracker.detect(dummy_rgb, timestamp_ms=950, mirror_x=True, frame_id=3, fps_actual=30.0)

    assert fake_landmarker.timestamps == [1000, 1001, 1002]
    assert f1.timestamp_ms == 1000
    assert f2.timestamp_ms == 1001
    assert f3.timestamp_ms == 1002
    assert f1.hand_present is True
    assert len(f1.landmarks) == 21
    assert f3.hand_present is False
    assert f3.landmarks == ()


def test_mirror_x_true_and_false_canonical_normalization_and_clamping() -> None:
    fake_landmarker = _FakeHandLandmarker(
        [
            _FakeResult(
                hand_landmarks=[_make_raw_hand(0.70, 0.40)],
                handedness=[[_FakeCategory("Right", 0.92)]],
            ),
            _FakeResult(
                hand_landmarks=[_make_raw_hand(0.40, 0.40)],
                handedness=[[_FakeCategory("Right", 0.95)]],
            ),
            _FakeResult(
                hand_landmarks=[_make_raw_hand(0.25, 0.60)],
                handedness=[[_FakeCategory("Left", 0.88)]],
            ),
            _FakeResult(
                hand_landmarks=[_make_raw_hand(-0.08, 1.12)],
                handedness=[[_FakeCategory("Right", 1.2)]],
            ),
        ]
    )
    tracker = MediaPipeHandTracker(
        landmarker_factory=lambda _p, _c: fake_landmarker,
        image_factory=lambda frame: frame,
    )
    tracker.initialize("model.task", CameraConfig())
    dummy_rgb = np.zeros((16, 16, 3), dtype=np.uint8)

    # VIS-REQ-05 Escenario 5.1: mirror_x=True, x_raw 0.70 -> 0.40 yields x_user 0.30 -> 0.60 (+0.30)
    f1 = tracker.detect(dummy_rgb, 1000, mirror_x=True, frame_id=1, fps_actual=30.0)
    f2 = tracker.detect(dummy_rgb, 1033, mirror_x=True, frame_id=2, fps_actual=30.0)
    assert f1.mirrored is True
    assert pytest.approx(f1.landmarks[0].x, abs=1e-9) == 0.30
    assert pytest.approx(f2.landmarks[0].x, abs=1e-9) == 0.60
    assert (f2.landmarks[0].x - f1.landmarks[0].x) == pytest.approx(0.30, abs=1e-9)

    # VIS-REQ-05 Escenario 5.2: mirror_x=False preserves x_raw = 0.25
    f3 = tracker.detect(dummy_rgb, 1066, mirror_x=False, frame_id=3, fps_actual=30.0)
    assert f3.mirrored is False
    assert f3.handedness == "Left"
    assert pytest.approx(f3.confidence, abs=1e-9) == 0.88
    assert pytest.approx(f3.landmarks[0].x, abs=1e-9) == 0.25
    assert pytest.approx(f3.landmarks[0].y, abs=1e-9) == 0.60

    # Out-of-range coordinates clamped to [0.0, 1.0]
    f4 = tracker.detect(dummy_rgb, 1100, mirror_x=True, frame_id=4, fps_actual=30.0)
    assert f4.landmarks[0].x == 1.0
    assert f4.landmarks[0].y == 1.0
    assert f4.confidence == 1.0


def test_two_hands_in_result_emits_only_single_hand() -> None:
    fake_landmarker = _FakeHandLandmarker(
        [
            _FakeResult(
                hand_landmarks=[_make_raw_hand(0.30), _make_raw_hand(0.80)],
                handedness=[[_FakeCategory("Right", 0.91)], [_FakeCategory("Left", 0.72)]],
            )
        ]
    )
    tracker = MediaPipeHandTracker(
        landmarker_factory=lambda _p, _c: fake_landmarker,
        image_factory=lambda frame: frame,
    )
    tracker.initialize("model.task", CameraConfig())
    frame = tracker.detect(np.zeros((8, 8, 3), dtype=np.uint8), 1000, True, 1, 30.0)

    assert frame.hand_present is True
    assert len(frame.landmarks) == 21
    assert frame.handedness == "Right"
    assert pytest.approx(frame.landmarks[0].x, abs=1e-9) == 0.70


def test_close_releases_landmarker_and_is_idempotent() -> None:
    fake_landmarker = _FakeHandLandmarker([])
    tracker = MediaPipeHandTracker(
        landmarker_factory=lambda _p, _c: fake_landmarker,
        image_factory=lambda frame: frame,
    )
    tracker.initialize("model.task", CameraConfig())
    assert tracker.is_initialized is True

    tracker.close()
    assert tracker.is_initialized is False
    assert fake_landmarker.close_calls == 1

    tracker.close()
    assert fake_landmarker.close_calls == 1


def test_mediapipe_tracker_source_forbids_legacy_solutions_and_matplotlib() -> None:
    src_path = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "gesture_media_panel"
        / "adapters"
        / "vision"
        / "mediapipe_tracker.py"
    )
    text = src_path.read_text(encoding="utf-8")
    assert "solutions" not in text
    assert "matplotlib" not in text

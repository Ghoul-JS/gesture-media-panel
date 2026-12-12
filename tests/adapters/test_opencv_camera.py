"""Offline unit tests for OpenCVFrameSource (VIS-REQ-02, VIS-REQ-07)."""

from __future__ import annotations

import logging
from typing import Any

import numpy as np
import pytest

from gesture_media_panel.adapters.vision.opencv_camera import (
    CameraOpenError,
    OpenCVFrameSource,
)
from gesture_media_panel.domain.models import CameraConfig
from gesture_media_panel.ports.vision import FrameSource


class _FakeCapture:
    def __init__(
        self,
        *,
        opened: bool = True,
        frames: list[tuple[bool, Any]] | None = None,
    ) -> None:
        self._opened = opened
        self._frames = list(frames) if frames is not None else []
        self.set_calls: list[tuple[int, float]] = []
        self.release_calls: int = 0
        self.read_calls: int = 0

    def isOpened(self) -> bool:  # noqa: N802
        return self._opened

    def set(self, prop_id: int, value: float) -> bool:
        self.set_calls.append((prop_id, value))
        return True

    def read(self) -> tuple[bool, Any]:
        self.read_calls += 1
        if not self._opened:
            return (False, None)
        if self._frames:
            return self._frames.pop(0)
        return (True, np.zeros((480, 640, 3), dtype=np.uint8))

    def release(self) -> None:
        self.release_calls += 1
        self._opened = False


class _FakeCV2:
    CAP_DSHOW = 700
    CAP_ANY = 0
    CAP_PROP_FRAME_WIDTH = 3
    CAP_PROP_FRAME_HEIGHT = 4
    CAP_PROP_BUFFERSIZE = 38

    def __init__(self, captures_by_backend: dict[int, _FakeCapture]) -> None:
        self._captures_by_backend = captures_by_backend
        self.open_calls: list[tuple[int, int]] = []

    def VideoCapture(self, device_index: int, backend: int) -> _FakeCapture:  # noqa: N802
        self.open_calls.append((device_index, backend))
        return self._captures_by_backend[backend]


def test_opencv_frame_source_satisfies_frame_source_protocol() -> None:
    source = OpenCVFrameSource(cv2_module=_FakeCV2({}))
    assert isinstance(source, FrameSource)
    assert source.is_open is False


def test_open_uses_cap_dshow_and_sets_640x480_and_buffersize_1(fake_clock) -> None:
    dshow_cap = _FakeCapture(opened=True)
    fake_cv2 = _FakeCV2({_FakeCV2.CAP_DSHOW: dshow_cap})
    source = OpenCVFrameSource(cv2_module=fake_cv2, clock_ms=fake_clock.monotonic_ms)

    source.open(CameraConfig(device_index=0, width=640, height=480))

    assert source.is_open is True
    assert source.backend_name == "CAP_DSHOW"
    assert fake_cv2.open_calls == [(0, _FakeCV2.CAP_DSHOW)]
    assert dshow_cap.set_calls == [
        (_FakeCV2.CAP_PROP_FRAME_WIDTH, 640.0),
        (_FakeCV2.CAP_PROP_FRAME_HEIGHT, 480.0),
        (_FakeCV2.CAP_PROP_BUFFERSIZE, 1.0),
    ]

    ok, frame, ts_ms = source.read()
    assert ok is True
    assert frame is not None
    assert frame.shape == (480, 640, 3)
    assert ts_ms == fake_clock.now_ms


def test_open_falls_back_to_cap_any_when_dshow_fails(fake_clock, caplog) -> None:
    dshow_cap = _FakeCapture(opened=False)
    any_cap = _FakeCapture(opened=True)
    fake_cv2 = _FakeCV2({_FakeCV2.CAP_DSHOW: dshow_cap, _FakeCV2.CAP_ANY: any_cap})
    source = OpenCVFrameSource(cv2_module=fake_cv2, clock_ms=fake_clock.monotonic_ms)

    with caplog.at_level(logging.WARNING):
        source.open(CameraConfig(device_index=1, width=640, height=480))

    assert source.is_open is True
    assert source.backend_name == "CAP_ANY"
    assert fake_cv2.open_calls == [(1, _FakeCV2.CAP_DSHOW), (1, _FakeCV2.CAP_ANY)]
    assert dshow_cap.release_calls == 1
    assert any("CAP_DSHOW" in rec.message and "CAP_ANY" in rec.message for rec in caplog.records)
    assert any_cap.set_calls == [
        (_FakeCV2.CAP_PROP_FRAME_WIDTH, 640.0),
        (_FakeCV2.CAP_PROP_FRAME_HEIGHT, 480.0),
        (_FakeCV2.CAP_PROP_BUFFERSIZE, 1.0),
    ]


def test_open_raises_camera_open_error_when_both_backends_fail(fake_clock) -> None:
    dshow_cap = _FakeCapture(opened=False)
    any_cap = _FakeCapture(opened=False)
    fake_cv2 = _FakeCV2({_FakeCV2.CAP_DSHOW: dshow_cap, _FakeCV2.CAP_ANY: any_cap})
    source = OpenCVFrameSource(cv2_module=fake_cv2, clock_ms=fake_clock.monotonic_ms)

    with pytest.raises(CameraOpenError) as exc_info:
        source.open(CameraConfig(device_index=2))

    assert exc_info.value.device_index == 2
    assert source.is_open is False
    assert dshow_cap.release_calls == 1
    assert any_cap.release_calls == 1


def test_release_calls_cap_release_clears_handle_and_stops_grabs(fake_clock) -> None:
    dshow_cap = _FakeCapture(opened=True)
    fake_cv2 = _FakeCV2({_FakeCV2.CAP_DSHOW: dshow_cap})
    source = OpenCVFrameSource(cv2_module=fake_cv2, clock_ms=fake_clock.monotonic_ms)
    source.open(CameraConfig())

    ok, frame, _ = source.read()
    assert ok is True and frame is not None
    assert dshow_cap.read_calls == 1

    source.release()
    assert source.is_open is False
    assert dshow_cap.release_calls == 1

    # Idempotent repeated release
    source.release()
    assert dshow_cap.release_calls == 1

    # Zero frame grabs after release
    ok_after, frame_after, ts_after = source.read()
    assert ok_after is False
    assert frame_after is None
    assert ts_after == fake_clock.now_ms
    assert dshow_cap.read_calls == 1


def test_read_returns_false_when_driver_fails_frame(fake_clock) -> None:
    dshow_cap = _FakeCapture(opened=True, frames=[(False, None)])
    fake_cv2 = _FakeCV2({_FakeCV2.CAP_DSHOW: dshow_cap})
    source = OpenCVFrameSource(cv2_module=fake_cv2, clock_ms=fake_clock.monotonic_ms)
    source.open(CameraConfig())

    ok, frame, ts_ms = source.read()
    assert ok is False
    assert frame is None
    assert ts_ms == fake_clock.now_ms

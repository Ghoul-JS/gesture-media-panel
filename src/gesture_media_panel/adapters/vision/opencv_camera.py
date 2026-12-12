"""OpenCV DirectShow camera capture adapter implementing FrameSource (VIS-REQ-02, VIS-REQ-07)."""

from __future__ import annotations

import contextlib
import logging
import time
from collections.abc import Callable
from typing import Any

from gesture_media_panel.domain.models import CameraConfig

logger = logging.getLogger(__name__)


class CameraOpenError(RuntimeError):
    """Raised when the configured webcam device cannot be opened."""

    def __init__(self, message: str, *, device_index: int) -> None:
        super().__init__(message)
        self.device_index = device_index


def _default_monotonic_ms() -> int:
    return int(time.monotonic() * 1000.0)


def _import_cv2() -> Any:
    import cv2  # noqa: PLC0415

    return cv2


class OpenCVFrameSource:
    """Low-level OpenCV webcam adapter with CAP_DSHOW -> CAP_ANY fallback and real cap.release()."""

    def __init__(
        self,
        *,
        cv2_module: Any | None = None,
        clock_ms: Callable[[], int] | None = None,
    ) -> None:
        self._cv2: Any | None = cv2_module
        self._clock_ms: Callable[[], int] = clock_ms or _default_monotonic_ms
        self._cap: Any | None = None
        self._config: CameraConfig | None = None
        self._backend_name: str | None = None

    @property
    def is_open(self) -> bool:
        """Return True iff an active VideoCapture handle is open."""
        if self._cap is None:
            return False
        try:
            return bool(self._cap.isOpened())
        except Exception:  # noqa: BLE001
            return False

    @property
    def backend_name(self) -> str | None:
        """Name of the backend currently in use ('CAP_DSHOW' or 'CAP_ANY')."""
        return self._backend_name

    def _get_cv2(self) -> Any:
        if self._cv2 is None:
            self._cv2 = _import_cv2()
        return self._cv2

    def open(self, config: CameraConfig) -> None:
        """Open camera via CAP_DSHOW with automatic fallback to CAP_ANY, 640x480, buffer=1."""
        if self._cap is not None:
            self.release()

        cv2 = self._get_cv2()
        device_index = config.device_index
        backend_used = "CAP_DSHOW"

        cap = self._try_open_backend(cv2, device_index, cv2.CAP_DSHOW)
        if cap is None:
            logger.warning(
                "OpenCV CAP_DSHOW failed to open camera device %d; falling back to CAP_ANY.",
                device_index,
            )
            backend_used = "CAP_ANY"
            cap = self._try_open_backend(cv2, device_index, cv2.CAP_ANY)

        if cap is None:
            self._cap = None
            self._backend_name = None
            raise CameraOpenError(
                f"Unable to open camera device {device_index} with CAP_DSHOW or CAP_ANY.",
                device_index=device_index,
            )

        self._configure_capture(cv2, cap, config)
        self._cap = cap
        self._config = config
        self._backend_name = backend_used
        logger.info(
            "Camera device %d opened via %s (%dx%d, buffersize=1).",
            device_index,
            backend_used,
            config.width,
            config.height,
        )

    def read(self) -> tuple[bool, Any | None, int]:
        """Read a single BGR frame with monotonic timestamp; never grabs when released."""
        ts_ms = int(self._clock_ms())
        cap = self._cap
        if cap is None:
            return (False, None, ts_ms)

        try:
            ok, frame = cap.read()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Camera read raised exception: %s", exc)
            return (False, None, ts_ms)

        if not ok or frame is None:
            return (False, None, ts_ms)

        return (True, frame, ts_ms)

    def release(self) -> None:
        """Explicitly call cap.release() and clear handle so Windows frees the webcam device."""
        cap = self._cap
        self._cap = None
        self._backend_name = None
        if cap is None:
            return
        try:
            cap.release()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Ignoring error during cap.release(): %s", exc)

    @staticmethod
    def _try_open_backend(cv2: Any, device_index: int, backend: int) -> Any | None:
        cap: Any | None = None
        try:
            cap = cv2.VideoCapture(device_index, backend)
            if cap is not None and cap.isOpened():
                return cap
        except Exception as exc:  # noqa: BLE001
            logger.debug("VideoCapture(%d, %s) failed: %s", device_index, backend, exc)

        if cap is not None:
            with contextlib.suppress(Exception):
                cap.release()
        return None

    @staticmethod
    def _configure_capture(cv2: Any, cap: Any, config: CameraConfig) -> None:
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, float(config.width))
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, float(config.height))
        buffer_prop = getattr(cv2, "CAP_PROP_BUFFERSIZE", None)
        if buffer_prop is not None:
            try:
                cap.set(buffer_prop, 1.0)
            except Exception as exc:  # noqa: BLE001
                logger.debug("Driver rejected CAP_PROP_BUFFERSIZE=1: %s", exc)

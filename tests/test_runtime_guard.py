"""Unit tests for early Python runtime compatibility guard (VIS-REQ-01)."""

from __future__ import annotations

import sys

import pytest

from gesture_media_panel.runtime_guard import ensure_supported_python


@pytest.mark.parametrize(
    ("version_tuple", "expected"),
    [
        ((3, 10, 0), (3, 10, 0)),
        ((3, 10, 4), (3, 10, 4)),
        ((3, 11, 9), (3, 11, 9)),
        ((3, 12, 8), (3, 12, 8)),
        ((3, 10), (3, 10, 0)),
    ],
)
def test_supported_python_versions_pass(
    version_tuple: tuple[int, ...],
    expected: tuple[int, int, int],
) -> None:
    assert ensure_supported_python(version_tuple) == expected


@pytest.mark.parametrize(
    "unsupported_version",
    [
        (3, 9, 13),
        (3, 13, 0),
        (3, 14, 7),
        (4, 0, 0),
    ],
)
def test_unsupported_python_versions_raise_runtime_error(
    unsupported_version: tuple[int, int, int],
) -> None:
    with pytest.raises(RuntimeError) as exc_info:
        ensure_supported_python(unsupported_version)

    message = str(exc_info.value)
    assert ">=3.10,<3.13" in message
    assert "MediaPipe" in message
    assert ".venv" in message


def test_active_venv_interpreter_is_supported() -> None:
    detected = ensure_supported_python()
    assert detected[:2] == (sys.version_info.major, sys.version_info.minor)
    assert (3, 10) <= detected[:2] < (3, 13)

"""Early Python runtime compatibility guard for MediaPipe on Windows."""

from __future__ import annotations

import sys
from collections.abc import Sequence

MIN_PYTHON_VERSION: tuple[int, int] = (3, 10)
MAX_EXCLUSIVE_PYTHON_VERSION: tuple[int, int] = (3, 13)


def _format_version(version_info: Sequence[int]) -> str:
    return ".".join(str(part) for part in version_info[:3])


def ensure_supported_python(version_info: Sequence[int] | None = None) -> tuple[int, int, int]:
    """Validate that the active Python version is within >=3.10,<3.13.

    Must be called before importing ``mediapipe`` so incompatible runtimes
    (such as Python 3.14.x) fail fast with an actionable error message.
    """
    raw = sys.version_info if version_info is None else version_info
    major = int(raw[0])
    minor = int(raw[1])
    micro = int(raw[2]) if len(raw) >= 3 else 0
    major_minor = (major, minor)

    if major_minor < MIN_PYTHON_VERSION or major_minor >= MAX_EXCLUSIVE_PYTHON_VERSION:
        detected = _format_version((major, minor, micro))
        min_str = f"{MIN_PYTHON_VERSION[0]}.{MIN_PYTHON_VERSION[1]}"
        max_str = f"{MAX_EXCLUSIVE_PYTHON_VERSION[0]}.{MAX_EXCLUSIVE_PYTHON_VERSION[1]}"
        raise RuntimeError(
            f"Unsupported Python runtime {detected}. "
            f"Gesture Media Panel requires Python >={min_str},<{max_str} (64-bit) "
            "due to MediaPipe Windows wheel compatibility. "
            "Please activate or run via the project's Python 3.10 .venv "
            "(e.g., .venv\\Scripts\\python.exe or .\\scripts\\run_windows.ps1)."
        )

    return (major, minor, micro)

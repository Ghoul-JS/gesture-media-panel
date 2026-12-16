"""Early Python runtime compatibility guard for MediaPipe on Windows."""

from __future__ import annotations

import os
import sys
from collections.abc import Sequence
from pathlib import Path

MIN_PYTHON_VERSION: tuple[int, int] = (3, 10)
MAX_EXCLUSIVE_PYTHON_VERSION: tuple[int, int] = (3, 13)


def ensure_stdio_streams() -> Path | None:
    """Ensure ``sys.stdout`` and ``sys.stderr`` are writable streams under pythonw/windowed mode.

    Under Windows ``pythonw.exe`` and PyInstaller ``--windowed`` builds, ``sys.stdout`` and/or
    ``sys.stderr`` are ``None``, which causes logging/uvicorn/print calls to crash. Redirect any
    missing stream to ``%LOCALAPPDATA%\\Numbana\\numbana.log`` (falling back to
    ``~/.numbana/numbana.log``) in UTF-8 line-buffered append mode.
    """
    if sys.stdout is not None and sys.stderr is not None:
        return None

    candidates: list[Path] = []
    local_appdata = os.environ.get("LOCALAPPDATA", "").strip()
    if local_appdata:
        candidates.append(Path(local_appdata) / "Numbana" / "numbana.log")
    candidates.append(Path.home() / ".numbana" / "numbana.log")

    stream = None
    opened_path: Path | None = None
    for log_path in candidates:
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            stream = log_path.open("a", encoding="utf-8", buffering=1)  # noqa: SIM115
            opened_path = log_path
            break
        except OSError:
            continue

    if stream is None:
        stream = open(os.devnull, "a", encoding="utf-8", buffering=1)  # noqa: SIM115

    if sys.stdout is None:
        sys.stdout = stream
    if sys.stderr is None:
        sys.stderr = stream
    return opened_path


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

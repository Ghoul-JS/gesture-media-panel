"""Pure domain models and SemVer helpers for GitHub Releases update checks."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Literal

UpdateState = Literal["idle", "checking", "up_to_date", "update_available", "error"]

_SEMVER_CORE_RE = re.compile(
    r"^(?P<major>0|[1-9]\d*)\.(?P<minor>0|[1-9]\d*)(?:\.(?P<patch>0|[1-9]\d*))?$"
)
_PRERELEASE_ID_RE = re.compile(r"^[0-9A-Za-z-]+$")


def _split_semver(
    version_str: str,
) -> tuple[tuple[int, int, int], tuple[int | str, ...]] | None:
    """Parse a version string into ((major, minor, patch), prerelease_identifiers)."""
    if not isinstance(version_str, str):
        return None
    cleaned = version_str.strip()
    if not cleaned:
        return None
    if cleaned[0] in ("v", "V"):
        cleaned = cleaned[1:]
    if not cleaned:
        return None

    # Strip build metadata (+...)
    without_build = cleaned.split("+", 1)[0]
    if not without_build:
        return None

    # Split optional prerelease (-...)
    if "-" in without_build:
        core_part, pre_part = without_build.split("-", 1)
        if not pre_part:
            return None
        raw_ids = pre_part.split(".")
        parsed_ids: list[int | str] = []
        for ident in raw_ids:
            if not ident or not _PRERELEASE_ID_RE.match(ident):
                return None
            if ident.isdigit():
                parsed_ids.append(int(ident))
            else:
                parsed_ids.append(ident)
        prerelease: tuple[int | str, ...] = tuple(parsed_ids)
    else:
        core_part = without_build
        prerelease = ()

    match = _SEMVER_CORE_RE.match(core_part)
    if match is None:
        return None

    major = int(match.group("major"))
    minor = int(match.group("minor"))
    patch = int(match.group("patch")) if match.group("patch") is not None else 0
    return (major, minor, patch), prerelease


def parse_semver(version_str: str) -> tuple[int, int, int] | None:
    """Parse a SemVer string into a (major, minor, patch) tuple, or None if invalid.

    Strips a single leading ``v``/``V``, ignores prerelease/build metadata for the
    numeric tuple, and normalizes two-part versions like ``1.0`` to ``(1, 0, 0)``.
    """
    parts = _split_semver(version_str)
    if parts is None:
        return None
    return parts[0]


def _compare_prerelease(
    left: tuple[int | str, ...],
    right: tuple[int | str, ...],
) -> int:
    """Compare two prerelease tuples per SemVer 2.0.0 precedence (-1, 0, +1).

    An empty tuple represents a stable release, which has higher precedence than
    any prerelease on the same core version.
    """
    if not left and not right:
        return 0
    if not left:
        return 1
    if not right:
        return -1

    for a, b in zip(left, right, strict=False):
        if a == b:
            continue
        if isinstance(a, int) and isinstance(b, int):
            return -1 if a < b else 1
        if isinstance(a, int):
            return -1
        if isinstance(b, int):
            return 1
        return -1 if a < b else 1

    if len(left) == len(right):
        return 0
    return -1 if len(left) < len(right) else 1


def is_newer_version(current: str, latest: str) -> bool:
    """Return True strictly when ``latest`` has higher SemVer precedence than ``current``."""
    cur_parts = _split_semver(current)
    lat_parts = _split_semver(latest)
    if cur_parts is None or lat_parts is None:
        return False

    cur_core, cur_pre = cur_parts
    lat_core, lat_pre = lat_parts

    if lat_core != cur_core:
        return lat_core > cur_core
    return _compare_prerelease(lat_pre, cur_pre) > 0


@dataclass(frozen=True, slots=True)
class UpdateStatus:
    """Immutable snapshot of the latest update check result."""

    status: UpdateState
    current_version: str
    latest_version: str | None = None
    update_available: bool = False
    release_url: str = ""
    installer_download_url: str = ""
    release_name: str = ""
    error: str | None = None
    checked_at_ms: int | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize status into a JSON-compatible dictionary."""
        return {
            "status": self.status,
            "current_version": self.current_version,
            "latest_version": self.latest_version,
            "update_available": self.update_available,
            "release_url": self.release_url,
            "installer_download_url": self.installer_download_url,
            "release_name": self.release_name,
            "error": self.error,
            "checked_at_ms": self.checked_at_ms,
        }


__all__ = [
    "UpdateState",
    "UpdateStatus",
    "is_newer_version",
    "parse_semver",
]

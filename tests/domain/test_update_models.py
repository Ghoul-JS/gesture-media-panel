"""Unit tests for pure domain SemVer parsing, comparison, and UpdateStatus models."""

from __future__ import annotations

from dataclasses import FrozenInstanceError

import pytest

from gesture_media_panel.domain.update_models import (
    UpdateStatus,
    is_newer_version,
    parse_semver,
)


class TestParseSemver:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("1.0.0", (1, 0, 0)),
            ("v1.0.0", (1, 0, 0)),
            ("V2.10.4", (2, 10, 4)),
            ("1.0", (1, 0, 0)),
            ("v1.5", (1, 5, 0)),
            ("  v0.9.12  ", (0, 9, 12)),
            ("1.2.3-beta.1", (1, 2, 3)),
            ("v1.2.3-rc1+build.45", (1, 2, 3)),
            ("2.0.0+20261216", (2, 0, 0)),
        ],
    )
    def test_valid_versions(self, raw: str, expected: tuple[int, int, int]) -> None:
        assert parse_semver(raw) == expected

    @pytest.mark.parametrize(
        "raw",
        [
            "",
            "   ",
            "v",
            "1",
            "1.2.3.4",
            "abc",
            "v1.a.0",
            "vv1.0.0",
            "1..0",
            "-1.0.0",
            "1.0.0-",
            "01.0.0",
            "1.0.0-beta..1",
        ],
    )
    def test_malformed_versions_return_none(self, raw: str) -> None:
        assert parse_semver(raw) is None


class TestIsNewerVersion:
    @pytest.mark.parametrize(
        ("current", "latest", "expected"),
        [
            ("1.0.0", "1.0.1", True),
            ("1.0.0", "1.1.0", True),
            ("1.0.0", "2.0.0", True),
            ("v1.2.0", "v1.10.0", True),
            ("1.0", "1.0.1", True),
            ("1.0.0-beta.1", "1.0.0", True),
            ("1.0.0-rc1", "1.0.0", True),
            ("1.0.0-alpha.1", "1.0.0-beta.1", True),
            ("1.0.0-rc.1", "1.0.0-rc.2", True),
            ("1.0.0-rc.2", "1.0.0-rc.10", True),
            ("1.0.0", "1.0.0", False),
            ("v1.0.0", "1.0.0", False),
            ("1.0.0", "1.0.0+build.99", False),
            ("1.0.0", "1.0.0-rc1", False),
            ("1.0.1", "1.0.0", False),
            ("v1.10.0", "v1.2.0", False),
            ("invalid", "1.0.1", False),
            ("1.0.0", "not-a-version", False),
            ("", "1.0.0", False),
        ],
    )
    def test_semver_comparisons(self, current: str, latest: str, expected: bool) -> None:
        assert is_newer_version(current, latest) is expected


class TestUpdateStatus:
    def test_frozen_and_to_dict(self) -> None:
        status = UpdateStatus(
            status="update_available",
            current_version="1.0.0",
            latest_version="1.2.0",
            update_available=True,
            release_url="https://github.com/Ghoul-JS/gesture-media-panel/releases/tag/v1.2.0",
            installer_download_url=(
                "https://github.com/Ghoul-JS/gesture-media-panel/releases/download/"
                "v1.2.0/NumbanaSetup-1.2.0.exe"
            ),
            release_name="Numbana v1.2.0",
            error=None,
            checked_at_ms=1_700_000_000_000,
        )
        with pytest.raises(FrozenInstanceError):
            status.status = "idle"  # type: ignore[misc]

        assert status.to_dict() == {
            "status": "update_available",
            "current_version": "1.0.0",
            "latest_version": "1.2.0",
            "update_available": True,
            "release_url": "https://github.com/Ghoul-JS/gesture-media-panel/releases/tag/v1.2.0",
            "installer_download_url": (
                "https://github.com/Ghoul-JS/gesture-media-panel/releases/download/"
                "v1.2.0/NumbanaSetup-1.2.0.exe"
            ),
            "release_name": "Numbana v1.2.0",
            "error": None,
            "checked_at_ms": 1_700_000_000_000,
        }

"""Offline unit tests for ModelManager atomic provisioning and MODEL_MISSING degradation."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from gesture_media_panel.application.model_manager import (
    DEFAULT_MODEL_FILENAME,
    MIN_MODEL_SIZE_BYTES,
    MODEL_PATH_ENV_VAR,
    ModelManager,
    resolve_default_model_path,
)
from gesture_media_panel.domain.models import SystemHealthState


def _valid_model_bytes(size: int = MIN_MODEL_SIZE_BYTES + 4096) -> bytes:
    """Create deterministic non-empty payload larger than MIN_MODEL_SIZE_BYTES."""
    chunk = b"GMP-HAND-LANDMARKER-TEST-PAYLOAD"
    repeats = (size // len(chunk)) + 1
    return (chunk * repeats)[:size]


def test_resolve_default_model_path_uses_localappdata_and_env_override(tmp_path: Path) -> None:
    local_app = tmp_path / "LocalAppData"
    resolved = resolve_default_model_path(env={"LOCALAPPDATA": str(local_app)})
    assert resolved == local_app / "gesture-media-panel" / "models" / DEFAULT_MODEL_FILENAME

    custom_path = tmp_path / "custom" / "my_hand_landmarker.task"
    overridden = resolve_default_model_path(
        env={
            "LOCALAPPDATA": str(local_app),
            MODEL_PATH_ENV_VAR: str(custom_path),
        }
    )
    assert overridden == custom_path


def test_ensure_model_uses_existing_valid_cache_without_network(temp_app_paths) -> None:
    payload = _valid_model_bytes()
    expected_sha = hashlib.sha256(payload).hexdigest()
    temp_app_paths.model_path.write_bytes(payload)

    def _forbidden_downloader(url: str, part_path: Path, timeout_s: float) -> None:
        raise AssertionError(f"Network downloader must not be called on cache hit: {url}")

    manager = ModelManager(
        model_path=temp_app_paths.model_path,
        expected_sha256=expected_sha,
        downloader=_forbidden_downloader,
    )

    assert manager.is_model_cached() is True
    result = manager.ensure_model()

    assert result.available is True
    assert result.model_path == temp_app_paths.model_path
    assert result.health == SystemHealthState.OK
    assert result.source == "cache"
    assert result.sha256 == expected_sha
    assert result.error_message == ""


def test_ensure_model_atomic_download_writes_part_and_replaces(temp_app_paths) -> None:
    payload = _valid_model_bytes()
    expected_sha = hashlib.sha256(payload).hexdigest()
    observed_calls: list[tuple[str, Path, float]] = []

    def _mock_downloader(url: str, part_path: Path, timeout_s: float) -> None:
        observed_calls.append((url, part_path, timeout_s))
        assert part_path.name == f"{temp_app_paths.model_path.name}.part"
        assert not temp_app_paths.model_path.exists()
        part_path.write_bytes(payload)

    manager = ModelManager(
        model_path=temp_app_paths.model_path,
        expected_sha256=expected_sha,
        timeout_s=15.0,
        downloader=_mock_downloader,
    )

    result = manager.ensure_model()

    assert len(observed_calls) == 1
    assert observed_calls[0][2] == 15.0
    assert result.available is True
    assert result.model_path == temp_app_paths.model_path
    assert result.health == SystemHealthState.OK
    assert result.source == "downloaded"
    assert result.sha256 == expected_sha
    assert temp_app_paths.model_path.read_bytes() == payload
    part_file = temp_app_paths.model_path.with_name(f"{temp_app_paths.model_path.name}.part")
    assert not part_file.exists()


def test_ensure_model_network_failure_cleans_part_and_returns_model_missing(temp_app_paths) -> None:
    part_path = temp_app_paths.model_path.with_name(f"{temp_app_paths.model_path.name}.part")

    def _failing_downloader(url: str, dst_part: Path, timeout_s: float) -> None:
        dst_part.write_bytes(b"partial-corrupt-bytes")
        raise OSError("Network unreachable (offline)")

    manager = ModelManager(
        model_path=temp_app_paths.model_path,
        downloader=_failing_downloader,
    )

    result = manager.ensure_model()

    assert result.available is False
    assert result.model_path is None
    assert result.health == SystemHealthState.MODEL_MISSING
    assert result.source == "missing"
    assert "offline" in result.error_message.lower()
    assert not part_path.exists()
    assert not temp_app_paths.model_path.exists()


@pytest.mark.parametrize("bad_payload", [b"", b"too-small-file"])
def test_ensure_model_rejects_empty_or_undersized_download_and_cleans_part(
    temp_app_paths, bad_payload: bytes
) -> None:
    part_path = temp_app_paths.model_path.with_name(f"{temp_app_paths.model_path.name}.part")

    def _small_downloader(url: str, dst_part: Path, timeout_s: float) -> None:
        dst_part.write_bytes(bad_payload)

    manager = ModelManager(
        model_path=temp_app_paths.model_path,
        downloader=_small_downloader,
    )

    result = manager.ensure_model()

    assert result.available is False
    assert result.health == SystemHealthState.MODEL_MISSING
    assert result.model_path is None
    assert not part_path.exists()
    assert not temp_app_paths.model_path.exists()


def test_ensure_model_rejects_sha256_mismatch_and_cleans_part(temp_app_paths) -> None:
    payload = _valid_model_bytes()
    wrong_sha = "0" * 64
    part_path = temp_app_paths.model_path.with_name(f"{temp_app_paths.model_path.name}.part")

    def _mock_downloader(url: str, dst_part: Path, timeout_s: float) -> None:
        dst_part.write_bytes(payload)

    manager = ModelManager(
        model_path=temp_app_paths.model_path,
        expected_sha256=wrong_sha,
        downloader=_mock_downloader,
    )

    result = manager.ensure_model()

    assert result.available is False
    assert result.health == SystemHealthState.MODEL_MISSING
    assert "sha-256" in result.error_message.lower()
    assert not part_path.exists()
    assert not temp_app_paths.model_path.exists()


def test_ensure_model_redownloads_if_cached_file_is_corrupt(temp_app_paths) -> None:
    temp_app_paths.model_path.write_bytes(b"corrupted-short-cache")
    valid_payload = _valid_model_bytes()

    def _mock_downloader(url: str, dst_part: Path, timeout_s: float) -> None:
        dst_part.write_bytes(valid_payload)

    manager = ModelManager(
        model_path=temp_app_paths.model_path,
        downloader=_mock_downloader,
    )

    assert manager.is_model_cached() is False
    result = manager.ensure_model()

    assert result.available is True
    assert result.source == "downloaded"
    assert temp_app_paths.model_path.read_bytes() == valid_payload

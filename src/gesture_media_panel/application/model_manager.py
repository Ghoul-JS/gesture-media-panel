"""Atomic download, caching, and validation for hand_landmarker.task (VIS-REQ-04)."""

from __future__ import annotations

import hashlib
import logging
import os
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from gesture_media_panel.domain.models import SystemHealthState

logger = logging.getLogger(__name__)

DEFAULT_MODEL_URL: str = (
    "https://storage.googleapis.com/mediapipe-models/"
    "hand_landmarker/hand_landmarker/float16/1/hand_landmarker.task"
)
DEFAULT_MODEL_FILENAME: str = "hand_landmarker.task"
MODEL_PATH_ENV_VAR: str = "GMP_MODEL_PATH"
MIN_MODEL_SIZE_BYTES: int = 1_048_576  # > 1 MiB sanity check (official float16 model is ~7.5 MB)
_DOWNLOAD_CHUNK_BYTES: int = 65_536

DownloaderFn = Callable[[str, Path, float], None]


@dataclass(frozen=True, slots=True)
class ModelProvisionResult:
    """Structured outcome of ensuring the local MediaPipe HandLandmarker model file."""

    available: bool
    model_path: Path | None
    health: SystemHealthState
    source: Literal["cache", "downloaded", "missing"]
    error_message: str = ""
    sha256: str | None = None


def resolve_default_model_path(
    *,
    env: dict[str, str] | os._Environ[str] | None = None,
) -> Path:
    """Resolve model path from GMP_MODEL_PATH override or %LOCALAPPDATA%\\gesture-media-panel."""
    environ = env if env is not None else os.environ
    override = environ.get(MODEL_PATH_ENV_VAR, "").strip()
    if override:
        return Path(override)

    local_app_data = environ.get("LOCALAPPDATA", "").strip()
    base_dir = Path(local_app_data) if local_app_data else Path.home() / "AppData" / "Local"
    return base_dir / "gesture-media-panel" / "models" / DEFAULT_MODEL_FILENAME


def compute_sha256(path: Path) -> str:
    """Compute lowercase hexadecimal SHA-256 digest of a file in streaming chunks."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(_DOWNLOAD_CHUNK_BYTES)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _default_download_to_part(url: str, part_path: Path, timeout_s: float) -> None:
    """Download URL into ``part_path`` with flush + fsync prior to atomic replace."""
    with urllib.request.urlopen(url, timeout=timeout_s) as response:
        status = getattr(response, "status", 200)
        if status is not None and int(status) >= 400:
            raise OSError(f"HTTP error {status} downloading model from {url}")
        with part_path.open("wb") as out_file:
            while True:
                chunk = response.read(_DOWNLOAD_CHUNK_BYTES)
                if not chunk:
                    break
                out_file.write(chunk)
            out_file.flush()
            os.fsync(out_file.fileno())


class ModelManager:
    """Manages local caching, atomic download, and graceful MODEL_MISSING degradation."""

    def __init__(
        self,
        *,
        model_path: str | Path | None = None,
        model_url: str = DEFAULT_MODEL_URL,
        expected_sha256: str | None = None,
        min_size_bytes: int = MIN_MODEL_SIZE_BYTES,
        timeout_s: float = 30.0,
        downloader: DownloaderFn | None = None,
    ) -> None:
        if min_size_bytes <= 0:
            raise ValueError("min_size_bytes must be > 0")
        if timeout_s <= 0.0:
            raise ValueError("timeout_s must be > 0")

        self._explicit_model_path: Path | None = (
            Path(model_path) if model_path is not None else None
        )
        self._model_url = model_url
        self._expected_sha256 = (
            expected_sha256.strip().lower() if expected_sha256 and expected_sha256.strip() else None
        )
        self._min_size_bytes = int(min_size_bytes)
        self._timeout_s = float(timeout_s)
        self._downloader: DownloaderFn = downloader or _default_download_to_part

    @property
    def model_url(self) -> str:
        return self._model_url

    @property
    def expected_sha256(self) -> str | None:
        return self._expected_sha256

    @property
    def min_size_bytes(self) -> int:
        return self._min_size_bytes

    def resolve_model_path(self) -> Path:
        """Return the active target path for hand_landmarker.task."""
        if self._explicit_model_path is not None:
            return self._explicit_model_path
        return resolve_default_model_path()

    def validate_model_file(self, path: Path) -> tuple[bool, str, str | None]:
        """Validate existence, non-empty minimum size, and optional SHA-256 digest."""
        if not path.is_file():
            return (False, f"Model file does not exist: {path}", None)

        try:
            size = path.stat().st_size
        except OSError as exc:
            return (False, f"Unable to stat model file {path}: {exc}", None)

        if size <= 0 or size < self._min_size_bytes:
            return (
                False,
                (
                    f"Model file {path} is too small ({size} bytes; "
                    f"minimum {self._min_size_bytes} bytes)"
                ),
                None,
            )

        actual_sha: str | None = None
        if self._expected_sha256 is not None:
            try:
                actual_sha = compute_sha256(path)
            except OSError as exc:
                return (False, f"Unable to hash model file {path}: {exc}", None)
            if actual_sha != self._expected_sha256:
                return (
                    False,
                    (
                        f"Model SHA-256 mismatch for {path}: expected "
                        f"{self._expected_sha256}, got {actual_sha}"
                    ),
                    actual_sha,
                )

        return (True, "", actual_sha)

    def is_model_cached(self) -> bool:
        """Return True iff the cached model exists and passes local validation offline."""
        valid, _, _ = self.validate_model_file(self.resolve_model_path())
        return valid

    def ensure_model(self) -> ModelProvisionResult:
        """Return a valid cached model offline or download atomically; never raises on failure."""
        target_path = self.resolve_model_path()

        valid, reason, digest = self.validate_model_file(target_path)
        if valid:
            return ModelProvisionResult(
                available=True,
                model_path=target_path,
                health=SystemHealthState.OK,
                source="cache",
                sha256=digest,
            )

        if target_path.exists():
            logger.warning(
                "Cached model at %s failed validation (%s); re-downloading.",
                target_path,
                reason,
            )

        part_path = target_path.with_name(f"{target_path.name}.part")
        try:
            target_path.parent.mkdir(parents=True, exist_ok=True)
            self._cleanup_part_file(part_path)

            logger.info("Downloading MediaPipe HandLandmarker model to %s", part_path)
            self._downloader(self._model_url, part_path, self._timeout_s)

            part_valid, part_reason, part_digest = self.validate_model_file(part_path)
            if not part_valid:
                self._cleanup_part_file(part_path)
                logger.warning("Downloaded model failed validation: %s", part_reason)
                return ModelProvisionResult(
                    available=False,
                    model_path=None,
                    health=SystemHealthState.MODEL_MISSING,
                    source="missing",
                    error_message=part_reason,
                )

            os.replace(part_path, target_path)
            logger.info("MediaPipe HandLandmarker model provisioned atomically at %s", target_path)
            return ModelProvisionResult(
                available=True,
                model_path=target_path,
                health=SystemHealthState.OK,
                source="downloaded",
                sha256=part_digest,
            )
        except Exception as exc:  # noqa: BLE001 — graceful degradation required by VIS-REQ-04
            self._cleanup_part_file(part_path)
            message = f"Failed to provision hand_landmarker.task: {exc}"
            logger.warning("%s", message)
            return ModelProvisionResult(
                available=False,
                model_path=None,
                health=SystemHealthState.MODEL_MISSING,
                source="missing",
                error_message=message,
            )

    @staticmethod
    def _cleanup_part_file(part_path: Path) -> None:
        try:
            part_path.unlink(missing_ok=True)
        except OSError:
            logger.debug("Ignoring error while removing temporary file %s", part_path)

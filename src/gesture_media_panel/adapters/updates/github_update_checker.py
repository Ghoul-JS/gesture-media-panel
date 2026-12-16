"""GitHub Releases update checker adapter using stdlib urllib + optional certifi SSL."""

from __future__ import annotations

import json
import logging
import ssl
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any
from urllib.parse import urlparse

from gesture_media_panel._version import __version__
from gesture_media_panel.domain.update_models import (
    UpdateStatus,
    is_newer_version,
    parse_semver,
)

logger = logging.getLogger(__name__)

DEFAULT_GITHUB_REPO: str = "Ghoul-JS/gesture-media-panel"
DEFAULT_TIMEOUT_S: float = 5.0
_TRUSTED_URL_PREFIXES: tuple[str, ...] = (
    "https://github.com/",
    "https://objects.githubusercontent.com/",
)
_TRUSTED_HOSTNAMES: frozenset[str] = frozenset(
    {
        "github.com",
        "objects.githubusercontent.com",
    }
)


def is_trusted_github_url(url: str) -> bool:
    """Validate that a release/download URL strictly targets trusted GitHub HTTPS hosts."""
    if not isinstance(url, str):
        return False
    cleaned = url.strip()
    if not cleaned or any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        return False
    if not cleaned.startswith(_TRUSTED_URL_PREFIXES):
        return False
    parsed = urlparse(cleaned)
    if parsed.scheme != "https":
        return False
    if parsed.hostname not in _TRUSTED_HOSTNAMES:
        return False
    return not (parsed.username or parsed.password)


def _build_ssl_context() -> ssl.SSLContext:
    """Create a verified SSL context preferring certifi CA bundle for frozen Windows builds."""
    try:
        import certifi  # noqa: PLC0415

        return ssl.create_default_context(cafile=certifi.where())
    except Exception:  # noqa: BLE001
        return ssl.create_default_context()


def _normalize_version_label(raw: str) -> str:
    cleaned = str(raw or "").strip()
    if cleaned[:1] in ("v", "V"):
        return cleaned[1:]
    return cleaned


def _extract_installer_url(assets: Any) -> str:
    """Find a trusted NumbanaSetup *.exe asset download URL from GitHub release assets."""
    if not isinstance(assets, list):
        return ""
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "").strip().lower()
        if "numbanasetup" in name and name.endswith(".exe"):
            raw_url = str(asset.get("browser_download_url") or "").strip()
            if is_trusted_github_url(raw_url):
                return raw_url
    return ""


class GitHubUpdateChecker:
    """Thread-safe GitHub Releases update checker with non-blocking startup check."""

    def __init__(
        self,
        *,
        current_version: str = __version__,
        repo: str = DEFAULT_GITHUB_REPO,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        opener_fn: Callable[..., Any] | None = None,
        clock_ms_fn: Callable[[], int] | None = None,
    ) -> None:
        normalized_current = _normalize_version_label(current_version) or "0.0.0"
        cleaned_repo = repo.strip().strip("/")
        if not cleaned_repo or "/" not in cleaned_repo:
            raise ValueError(f"Invalid GitHub repo identifier: {repo!r}")

        self._current_version = normalized_current
        self._repo = cleaned_repo
        self._timeout_s = max(0.5, float(timeout_s))
        self._opener_fn = opener_fn
        self._clock_ms_fn: Callable[[], int] = clock_ms_fn or (lambda: int(time.time() * 1000))

        self._lock = threading.Lock()
        self._status: UpdateStatus = UpdateStatus(
            status="idle",
            current_version=self._current_version,
        )
        self._bg_thread: threading.Thread | None = None

    @property
    def current_version(self) -> str:
        return self._current_version

    @property
    def repo(self) -> str:
        return self._repo

    @property
    def api_url(self) -> str:
        return f"https://api.github.com/repos/{self._repo}/releases/latest"

    def get_status(self) -> UpdateStatus:
        """Return the latest cached UpdateStatus safely from any thread."""
        with self._lock:
            return self._status

    def _set_status(self, status: UpdateStatus) -> UpdateStatus:
        with self._lock:
            self._status = status
            return status

    def _open_request(self, req: urllib.request.Request) -> Any:
        if self._opener_fn is not None:
            return self._opener_fn(req, timeout=self._timeout_s)
        ssl_ctx = _build_ssl_context()
        return urllib.request.urlopen(req, timeout=self._timeout_s, context=ssl_ctx)

    def check_now(self) -> UpdateStatus:
        """Synchronously query GitHub Releases and cache the result without raising."""
        with self._lock:
            prev = self._status
            self._status = UpdateStatus(
                status="checking",
                current_version=self._current_version,
                latest_version=prev.latest_version,
                update_available=prev.update_available,
                release_url=prev.release_url,
                installer_download_url=prev.installer_download_url,
                release_name=prev.release_name,
                error=None,
                checked_at_ms=prev.checked_at_ms,
            )

        checked_ms = self._clock_ms_fn()
        req = urllib.request.Request(
            self.api_url,
            headers={
                "User-Agent": f"Numbana/{self._current_version}",
                "Accept": "application/vnd.github+json",
            },
            method="GET",
        )

        try:
            with self._open_request(req) as resp:
                raw_bytes = resp.read()
            payload = json.loads(raw_bytes.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                msg = "No hay versiones publicadas en GitHub Releases todavía."
            elif exc.code == 403:
                msg = "Límite temporal de consultas a GitHub alcanzado. Intenta más tarde."
            else:
                msg = f"GitHub respondió con error HTTP {exc.code}."
            logger.debug("GitHub update check HTTP error: %s", exc)
            return self._set_status(
                UpdateStatus(
                    status="error",
                    current_version=self._current_version,
                    error=msg,
                    checked_at_ms=checked_ms,
                )
            )
        except (urllib.error.URLError, TimeoutError, ssl.SSLError, OSError) as exc:
            logger.debug("GitHub update check network/SSL error: %s", exc)
            return self._set_status(
                UpdateStatus(
                    status="error",
                    current_version=self._current_version,
                    error="No se pudo conectar con GitHub para buscar actualizaciones.",
                    checked_at_ms=checked_ms,
                )
            )
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
            logger.debug("GitHub update check invalid JSON: %s", exc)
            return self._set_status(
                UpdateStatus(
                    status="error",
                    current_version=self._current_version,
                    error="La respuesta de GitHub Releases no tiene un formato válido.",
                    checked_at_ms=checked_ms,
                )
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("GitHub update check unexpected error: %s", exc)
            return self._set_status(
                UpdateStatus(
                    status="error",
                    current_version=self._current_version,
                    error="Error inesperado al buscar actualizaciones.",
                    checked_at_ms=checked_ms,
                )
            )

        if not isinstance(payload, dict):
            return self._set_status(
                UpdateStatus(
                    status="error",
                    current_version=self._current_version,
                    error="La respuesta de GitHub Releases no es un objeto válido.",
                    checked_at_ms=checked_ms,
                )
            )

        raw_tag = str(payload.get("tag_name") or "").strip()
        if not raw_tag or parse_semver(raw_tag) is None:
            return self._set_status(
                UpdateStatus(
                    status="error",
                    current_version=self._current_version,
                    error="La release de GitHub no contiene una versión SemVer válida.",
                    checked_at_ms=checked_ms,
                )
            )

        latest_version = _normalize_version_label(raw_tag)
        release_name = str(payload.get("name") or raw_tag).strip()
        raw_html_url = str(payload.get("html_url") or "").strip()

        # Defense-in-depth: strictly validate all external URLs before exposing them
        if raw_html_url and not is_trusted_github_url(raw_html_url):
            logger.warning("Rejected untrusted GitHub release html_url: %r", raw_html_url)
            return self._set_status(
                UpdateStatus(
                    status="error",
                    current_version=self._current_version,
                    error="Se rechazó una URL de descarga fuera de GitHub.",
                    checked_at_ms=checked_ms,
                )
            )

        release_url = raw_html_url if is_trusted_github_url(raw_html_url) else ""
        asset_url = _extract_installer_url(payload.get("assets"))
        installer_download_url = asset_url or release_url

        # Reject payload if an installer asset matched by name but pointed to an untrusted host
        raw_assets = payload.get("assets")
        if not asset_url and isinstance(raw_assets, list):
            for asset in raw_assets:
                if not isinstance(asset, dict):
                    continue
                name = str(asset.get("name") or "").strip().lower()
                raw_dl = str(asset.get("browser_download_url") or "").strip()
                if (
                    "numbanasetup" in name
                    and name.endswith(".exe")
                    and raw_dl
                    and not is_trusted_github_url(raw_dl)
                ):
                    logger.warning("Rejected untrusted installer asset URL: %r", raw_dl)
                    return self._set_status(
                        UpdateStatus(
                            status="error",
                            current_version=self._current_version,
                            error="Se rechazó una URL de instalador fuera de GitHub.",
                            checked_at_ms=checked_ms,
                        )
                    )

        newer = is_newer_version(self._current_version, raw_tag)
        if newer and not installer_download_url and not release_url:
            return self._set_status(
                UpdateStatus(
                    status="error",
                    current_version=self._current_version,
                    error="La nueva versión no incluye un enlace de descarga válido en GitHub.",
                    checked_at_ms=checked_ms,
                )
            )

        result = UpdateStatus(
            status="update_available" if newer else "up_to_date",
            current_version=self._current_version,
            latest_version=latest_version,
            update_available=newer,
            release_url=release_url,
            installer_download_url=installer_download_url,
            release_name=release_name,
            error=None,
            checked_at_ms=checked_ms,
        )
        return self._set_status(result)

    def start_background_check(
        self,
        *,
        delay_s: float = 3.0,
        stop_event: threading.Event | None = None,
    ) -> threading.Thread:
        """Launch a daemon thread that checks for updates after ``delay_s`` without blocking."""
        wait_s = max(0.0, float(delay_s))

        def _worker() -> None:
            if wait_s > 0.0:
                if stop_event is not None:
                    if stop_event.wait(timeout=wait_s):
                        return
                else:
                    time.sleep(wait_s)
            if stop_event is not None and stop_event.is_set():
                return
            self.check_now()

        thread = threading.Thread(
            target=_worker,
            name="GitHubUpdateChecker",
            daemon=True,
        )
        with self._lock:
            self._bg_thread = thread
        thread.start()
        return thread


__all__ = [
    "DEFAULT_GITHUB_REPO",
    "DEFAULT_TIMEOUT_S",
    "GitHubUpdateChecker",
    "is_trusted_github_url",
]

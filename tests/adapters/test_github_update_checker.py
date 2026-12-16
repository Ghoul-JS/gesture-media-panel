"""Offline unit tests for the GitHub Releases update checker adapter."""

from __future__ import annotations

import io
import json
import threading
import urllib.error
from typing import Any
from urllib.request import Request

import pytest

from gesture_media_panel.adapters.updates import (
    GitHubUpdateChecker,
    is_trusted_github_url,
)


class _FakeUrlResponse:
    def __init__(self, body: bytes | str) -> None:
        self._raw = body.encode("utf-8") if isinstance(body, str) else body

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> _FakeUrlResponse:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None


class TestTrustedGitHubUrl:
    @pytest.mark.parametrize(
        "url",
        [
            "https://github.com/Ghoul-JS/gesture-media-panel/releases/tag/v1.1.0",
            "https://github.com/Ghoul-JS/gesture-media-panel/releases/download/v1.1.0/NumbanaSetup-1.1.0.exe",
            "https://objects.githubusercontent.com/github-production-release-asset-2e65be/file.exe",
        ],
    )
    def test_accepts_trusted_github_https_urls(self, url: str) -> None:
        assert is_trusted_github_url(url) is True

    @pytest.mark.parametrize(
        "url",
        [
            "",
            "http://github.com/Ghoul-JS/gesture-media-panel/releases/tag/v1.1.0",
            "https://evil.example/NumbanaSetup-1.1.0.exe",
            "https://github.com.evil.example/releases/tag/v1.1.0",
            "https://github.com@evil.example/NumbanaSetup.exe",
            "javascript:alert(1)",
            "https://github.com/repo\nX-Injected: 1",
        ],
    )
    def test_rejects_untrusted_or_malformed_urls(self, url: str) -> None:
        assert is_trusted_github_url(url) is False


class TestGitHubUpdateChecker:
    def test_detects_newer_release_with_installer_asset_and_headers(self) -> None:
        recorded: list[dict[str, Any]] = []
        installer_url = (
            "https://github.com/Ghoul-JS/gesture-media-panel/releases/download/"
            "v1.2.0/NumbanaSetup-1.2.0.exe"
        )
        release_url = "https://github.com/Ghoul-JS/gesture-media-panel/releases/tag/v1.2.0"

        def _fake_opener(req: Request, timeout: float | None = None) -> _FakeUrlResponse:
            recorded.append(
                {
                    "url": req.full_url,
                    "headers": {k.lower(): v for k, v in req.header_items()},
                    "timeout": timeout,
                }
            )
            payload = {
                "tag_name": "v1.2.0",
                "name": "Numbana v1.2.0",
                "html_url": release_url,
                "assets": [
                    {
                        "name": "Numbana-1.2.0-windows-portable.zip",
                        "browser_download_url": (
                            "https://github.com/Ghoul-JS/gesture-media-panel/releases/download/"
                            "v1.2.0/Numbana-1.2.0-windows-portable.zip"
                        ),
                    },
                    {
                        "name": "NumbanaSetup-1.2.0.exe",
                        "browser_download_url": installer_url,
                    },
                ],
            }
            return _FakeUrlResponse(json.dumps(payload))

        checker = GitHubUpdateChecker(
            current_version="1.0.0",
            timeout_s=4.5,
            opener_fn=_fake_opener,
            clock_ms_fn=lambda: 123456,
        )
        assert checker.get_status().status == "idle"

        status = checker.check_now()
        assert status.status == "update_available"
        assert status.current_version == "1.0.0"
        assert status.latest_version == "1.2.0"
        assert status.update_available is True
        assert status.release_url == release_url
        assert status.installer_download_url == installer_url
        assert status.release_name == "Numbana v1.2.0"
        assert status.error is None
        assert status.checked_at_ms == 123456
        assert checker.get_status() == status

        assert len(recorded) == 1
        assert recorded[0]["url"] == (
            "https://api.github.com/repos/Ghoul-JS/gesture-media-panel/releases/latest"
        )
        assert recorded[0]["headers"]["user-agent"] == "Numbana/1.0.0"
        assert recorded[0]["headers"]["accept"] == "application/vnd.github+json"
        assert recorded[0]["timeout"] == pytest.approx(4.5)

    def test_falls_back_to_html_url_when_no_exe_asset(self) -> None:
        release_url = "https://github.com/Ghoul-JS/gesture-media-panel/releases/tag/v1.1.0"

        def _fake_opener(_req: Request, timeout: float | None = None) -> _FakeUrlResponse:
            return _FakeUrlResponse(
                json.dumps(
                    {
                        "tag_name": "v1.1.0",
                        "name": "Numbana v1.1.0",
                        "html_url": release_url,
                        "assets": [
                            {
                                "name": "SHA256SUMS.txt",
                                "browser_download_url": (
                                    "https://github.com/Ghoul-JS/gesture-media-panel/releases/"
                                    "download/v1.1.0/SHA256SUMS.txt"
                                ),
                            }
                        ],
                    }
                )
            )

        checker = GitHubUpdateChecker(current_version="1.0.0", opener_fn=_fake_opener)
        status = checker.check_now()
        assert status.status == "update_available"
        assert status.update_available is True
        assert status.installer_download_url == release_url
        assert status.release_url == release_url

    def test_up_to_date_when_same_version(self) -> None:
        release_url = "https://github.com/Ghoul-JS/gesture-media-panel/releases/tag/v1.0.0"

        def _fake_opener(_req: Request, timeout: float | None = None) -> _FakeUrlResponse:
            return _FakeUrlResponse(
                json.dumps(
                    {
                        "tag_name": "v1.0.0",
                        "name": "Numbana v1.0.0",
                        "html_url": release_url,
                        "assets": [],
                    }
                )
            )

        checker = GitHubUpdateChecker(current_version="1.0.0", opener_fn=_fake_opener)
        status = checker.check_now()
        assert status.status == "up_to_date"
        assert status.update_available is False
        assert status.latest_version == "1.0.0"
        assert status.error is None

    def test_handles_network_timeout_http_error_and_bad_json_safely(self) -> None:
        def _timeout_opener(_req: Request, timeout: float | None = None) -> Any:
            raise TimeoutError("timed out")

        checker_timeout = GitHubUpdateChecker(current_version="1.0.0", opener_fn=_timeout_opener)
        res_timeout = checker_timeout.check_now()
        assert res_timeout.status == "error"
        assert res_timeout.update_available is False
        assert res_timeout.error

        def _http_404_opener(_req: Request, timeout: float | None = None) -> Any:
            raise urllib.error.HTTPError(
                "https://api.github.com/repos/a/b/releases/latest",
                404,
                "Not Found",
                hdrs={},  # type: ignore[arg-type]
                fp=io.BytesIO(b""),
            )

        checker_404 = GitHubUpdateChecker(current_version="1.0.0", opener_fn=_http_404_opener)
        res_404 = checker_404.check_now()
        assert res_404.status == "error"
        assert "GitHub Releases" in (res_404.error or "")

        def _bad_json_opener(_req: Request, timeout: float | None = None) -> _FakeUrlResponse:
            return _FakeUrlResponse("{invalid-json")

        checker_json = GitHubUpdateChecker(current_version="1.0.0", opener_fn=_bad_json_opener)
        res_json = checker_json.check_now()
        assert res_json.status == "error"
        assert res_json.update_available is False

    def test_rejects_malicious_non_github_urls(self) -> None:
        def _evil_html_opener(_req: Request, timeout: float | None = None) -> _FakeUrlResponse:
            return _FakeUrlResponse(
                json.dumps(
                    {
                        "tag_name": "v9.9.9",
                        "name": "Spoofed Release",
                        "html_url": "https://evil.example/phish",
                        "assets": [],
                    }
                )
            )

        checker_html = GitHubUpdateChecker(current_version="1.0.0", opener_fn=_evil_html_opener)
        res_html = checker_html.check_now()
        assert res_html.status == "error"
        assert res_html.update_available is False
        assert res_html.release_url == ""
        assert res_html.installer_download_url == ""

        def _evil_asset_opener(_req: Request, timeout: float | None = None) -> _FakeUrlResponse:
            return _FakeUrlResponse(
                json.dumps(
                    {
                        "tag_name": "v9.9.9",
                        "name": "Spoofed Asset Release",
                        "html_url": "https://github.com/Ghoul-JS/gesture-media-panel/releases/tag/v9.9.9",
                        "assets": [
                            {
                                "name": "NumbanaSetup-9.9.9.exe",
                                "browser_download_url": "https://evil.example/malware.exe",
                            }
                        ],
                    }
                )
            )

        checker_asset = GitHubUpdateChecker(current_version="1.0.0", opener_fn=_evil_asset_opener)
        res_asset = checker_asset.check_now()
        assert res_asset.status == "error"
        assert res_asset.update_available is False
        assert res_asset.installer_download_url == ""

    def test_background_check_populates_thread_safe_status(self) -> None:
        done = threading.Event()

        def _fake_opener(_req: Request, timeout: float | None = None) -> _FakeUrlResponse:
            done.set()
            return _FakeUrlResponse(
                json.dumps(
                    {
                        "tag_name": "v1.3.0",
                        "name": "Numbana v1.3.0",
                        "html_url": "https://github.com/Ghoul-JS/gesture-media-panel/releases/tag/v1.3.0",
                        "assets": [],
                    }
                )
            )

        checker = GitHubUpdateChecker(current_version="1.0.0", opener_fn=_fake_opener)
        thread = checker.start_background_check(delay_s=0.0)
        assert thread.daemon is True
        assert done.wait(timeout=2.0) is True
        thread.join(timeout=2.0)

        status = checker.get_status()
        assert status.status == "update_available"
        assert status.latest_version == "1.3.0"
        assert status.update_available is True

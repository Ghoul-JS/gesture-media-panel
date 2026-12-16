"""Update checker adapters for Numbana."""

from __future__ import annotations

from gesture_media_panel.adapters.updates.github_update_checker import (
    DEFAULT_GITHUB_REPO,
    GitHubUpdateChecker,
    is_trusted_github_url,
)

__all__ = [
    "DEFAULT_GITHUB_REPO",
    "GitHubUpdateChecker",
    "is_trusted_github_url",
]

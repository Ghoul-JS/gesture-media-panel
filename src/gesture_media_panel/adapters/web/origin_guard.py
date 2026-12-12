"""Strict Origin validation guard for anti-CSWSH defense on /ws/v1 (UI-REQ-02)."""

from __future__ import annotations

from collections.abc import Sequence
from urllib.parse import urlparse

_ALLOWED_EXTENSION_SCHEMES: frozenset[str] = frozenset(
    {"chrome-extension", "edge-extension", "extension", "moz-extension"}
)


def _normalize_origin(raw: str) -> str | None:
    cleaned = raw.strip()
    if not cleaned or cleaned.lower() == "null" or "*" in cleaned:
        return None
    parsed = urlparse(cleaned)
    if not parsed.scheme or not parsed.netloc:
        return None
    # Origin headers MUST NOT carry paths, queries, fragments, or credentials
    if parsed.path not in ("", "/") or parsed.params or parsed.query or parsed.fragment:
        return None
    if parsed.username or parsed.password:
        return None
    scheme = parsed.scheme.lower()
    netloc = parsed.netloc.lower()
    return f"{scheme}://{netloc}"


def build_allowed_origins(
    port: int,
    allowed_extension_origins: Sequence[str] = (),
) -> frozenset[str]:
    """Return the exact set of permitted Origin headers for a given loopback port."""
    if not (1 <= int(port) <= 65535):
        raise ValueError(f"Invalid port: {port}")
    allowed: set[str] = {
        f"http://127.0.0.1:{int(port)}",
        f"http://localhost:{int(port)}",
    }
    for candidate in allowed_extension_origins:
        if not isinstance(candidate, str):
            continue
        normalized = _normalize_origin(candidate)
        if normalized is None:
            continue
        scheme = urlparse(normalized).scheme.lower()
        if scheme in _ALLOWED_EXTENSION_SCHEMES:
            allowed.add(normalized)
    return frozenset(allowed)


def is_origin_allowed(
    origin: str | None,
    port: int,
    allowed_extension_origins: Sequence[str] = (),
) -> bool:
    """Validate WebSocket Origin header strictly against local port & allowlisted extensions."""
    if origin is None or not isinstance(origin, str):
        return False
    cleaned = origin.strip()
    if not cleaned or cleaned.lower() == "null" or "*" in cleaned:
        return False
    # Reject trailing slash explicitly (real browsers never append '/' to Origin)
    if cleaned.endswith("/"):
        return False
    normalized = _normalize_origin(cleaned)
    if normalized is None:
        return False
    allowed = build_allowed_origins(port, allowed_extension_origins)
    return normalized in allowed

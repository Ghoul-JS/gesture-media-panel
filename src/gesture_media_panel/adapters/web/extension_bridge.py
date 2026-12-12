"""Thread-safe WebSocket bridge forwarding continuous scrub commands to the browser extension."""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import logging
import re
import threading
import time
from collections.abc import Iterable
from typing import Any

from gesture_media_panel.adapters.web.protocol import PROTOCOL_VERSION
from gesture_media_panel.domain.models import MediaCommand

logger = logging.getLogger(__name__)

_SCRUB_CAPABILITIES: frozenset[str] = frozenset({"SEEK_SCRUB", "SEEK_FORWARD"})
_START_WAIT_TIMEOUT_S: float = 0.12

_BROWSER_TARGET_EXACT: frozenset[str] = frozenset(
    {
        "opera",
        "operagx",
        "chrome",
        "msedge",
        "edge",
        "brave",
        "vivaldi",
        "arc",
        "firefox",
        "chromium",
    }
)

_BROWSER_TARGET_SUBSTRINGS: tuple[str, ...] = (
    "opera",
    "chrome",
    "chromium",
    "msedge",
    "edge",
    "brave",
    "vivaldi",
    "firefox",
)


def is_browser_target_app(target_app: str) -> bool:
    """Return True if ``target_app`` identifies a supported browser process/name."""
    raw = (target_app or "").strip().lower()
    if not raw:
        return False
    if raw.endswith(".exe"):
        raw = raw[:-4]
    norm = re.sub(r"[^a-z0-9]+", "", raw)
    if not norm:
        return False
    if norm in _BROWSER_TARGET_EXACT:
        return True
    return any(browser in norm for browser in _BROWSER_TARGET_SUBSTRINGS)


def _consume_future_exception(future: concurrent.futures.Future[Any]) -> None:
    """Prevent unhandled exception warnings on fire-and-forget cross-thread sends."""
    if future.cancelled():
        return
    with contextlib.suppress(Exception):
        future.exception()


class WebSocketExtensionBridge:
    """Bridge from synchronous worker threads to the active MV3 browser extension WebSocket.

    Structurally satisfies the ``ScrubController`` port (``is_available`` and ``scrub``)
    without importing ``ports.media`` directly.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._ws: Any | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._extension_id: str | None = None
        self._capabilities: frozenset[str] = frozenset()

    def attach(
        self,
        ws: Any,
        loop: asyncio.AbstractEventLoop,
        *,
        extension_id: str,
        capabilities: Iterable[str],
    ) -> None:
        """Bind an active registered browser extension WebSocket and its asyncio event loop."""
        caps = frozenset(str(cap) for cap in capabilities)
        with self._lock:
            self._ws = ws
            self._loop = loop
            self._extension_id = str(extension_id)
            self._capabilities = caps
        logger.info(
            "Attached browser extension bridge: extension_id=%s capabilities=%s",
            extension_id,
            sorted(caps),
        )

    def detach(self, ws: Any) -> None:
        """Unbind ``ws`` if it is currently the active extension connection."""
        detached_id: str | None = None
        with self._lock:
            if self._ws is ws:
                detached_id = self._extension_id
                self._ws = None
                self._loop = None
                self._extension_id = None
                self._capabilities = frozenset()
        if detached_id is not None:
            logger.info("Detached browser extension bridge: extension_id=%s", detached_id)

    @property
    def extension_id(self) -> str | None:
        with self._lock:
            return self._extension_id

    @property
    def capabilities(self) -> frozenset[str]:
        with self._lock:
            return self._capabilities

    @property
    def is_available(self) -> bool:
        """Return True when an extension WS is attached and advertises seek scrubbing."""
        with self._lock:
            if self._ws is None or self._loop is None:
                return False
            if self._loop.is_closed():
                return False
            return bool(self._capabilities & _SCRUB_CAPABILITIES)

    def supports_target(self, target_app: str) -> bool:
        """Return True for master or browser targets; False for explicit native desktop apps."""
        normalized = (target_app or "").strip().lower()
        if normalized in ("", "master"):
            return True
        return is_browser_target_app(target_app)

    def supports(self, command: MediaCommand) -> bool:
        """Return True when the attached extension advertises support for ``command``."""
        with self._lock:
            if self._ws is None or self._loop is None or self._loop.is_closed():
                return False
            return command.value in self._capabilities

    def scrub(
        self,
        phase: str,
        delta_seconds: float,
        *,
        normalized_delta: float = 0.0,
        target_app: str = "master",
    ) -> bool:
        """Forward a continuous scrub frame (start/move/end) to the connected browser extension."""
        if not self.supports_target(target_app):
            return False

        with self._lock:
            ws = self._ws
            loop = self._loop
            caps = self._capabilities

        if ws is None or loop is None or loop.is_closed():
            if ws is not None:
                self.detach(ws)
            return False
        if not (caps & _SCRUB_CAPABILITIES):
            return False

        now_ms = int(time.time() * 1000)
        message: dict[str, Any] = {
            "v": PROTOCOL_VERSION,
            "type": "media/scrub",
            "ts": now_ms,
            "ts_ms": now_ms,
            "source": "core",
            "payload": {
                "phase": phase,
                "delta_seconds": round(float(delta_seconds), 3),
                "normalized_delta": round(float(normalized_delta), 4),
                "target_app": target_app,
            },
        }
        return self._dispatch_json(ws, loop, message, wait_briefly=(phase == "start"))

    def send_command(
        self,
        command: MediaCommand,
        *,
        target_app: str = "master",
    ) -> bool:
        """Forward a discrete media command (e.g. SEEK_FORWARD/SEEK_BACKWARD) to the extension."""
        if not self.supports_target(target_app):
            return False

        with self._lock:
            ws = self._ws
            loop = self._loop
            caps = self._capabilities

        if ws is None or loop is None or loop.is_closed():
            if ws is not None:
                self.detach(ws)
            return False
        if command.value not in caps:
            return False

        now_ms = int(time.time() * 1000)
        message: dict[str, Any] = {
            "v": PROTOCOL_VERSION,
            "type": "media/command",
            "ts": now_ms,
            "ts_ms": now_ms,
            "source": "core",
            "payload": {
                "command": command.value,
                "target_app": target_app,
            },
        }
        return self._dispatch_json(ws, loop, message, wait_briefly=False)

    def _dispatch_json(
        self,
        ws: Any,
        loop: asyncio.AbstractEventLoop,
        message: dict[str, Any],
        *,
        wait_briefly: bool,
    ) -> bool:
        async def _send() -> None:
            try:
                await ws.send_json(message)
            except Exception as exc:  # noqa: BLE001
                logger.debug("WebSocketExtensionBridge send_json failed, detaching: %s", exc)
                self.detach(ws)
                raise

        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if running_loop is loop:
            try:
                task = loop.create_task(_send())
                task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
                return True
            except Exception as exc:  # noqa: BLE001
                logger.debug("WebSocketExtensionBridge create_task failed: %s", exc)
                self.detach(ws)
                return False

        try:
            future = asyncio.run_coroutine_threadsafe(_send(), loop)
        except Exception as exc:  # noqa: BLE001
            logger.debug("WebSocketExtensionBridge schedule failed: %s", exc)
            self.detach(ws)
            return False

        if wait_briefly:
            try:
                future.result(timeout=_START_WAIT_TIMEOUT_S)
            except concurrent.futures.TimeoutError:
                future.add_done_callback(_consume_future_exception)
                return True
            except Exception:  # noqa: BLE001
                return False
            return True

        future.add_done_callback(_consume_future_exception)
        return True

"""OS control and wake-word listener adapter port contracts."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable


@dataclass(frozen=True, slots=True)
class OSActionResult:
    """Immutable outcome returned by an OS action executor tool call."""

    ok: bool
    message: str
    data: Mapping[str, Any] = field(default_factory=dict)


@runtime_checkable
class OSActionExecutorPort(Protocol):
    """Port for executing validated operating-system tools (apps, windows, power, etc.)."""

    def execute_tool(self, tool_name: str, args: Mapping[str, Any]) -> OSActionResult: ...
    def supports(self, tool_name: str) -> bool: ...
    def stop(self) -> None: ...


@runtime_checkable
class WakeWordListenerPort(Protocol):
    """Always-on wake-word listener port with mic-sharing pause/resume support."""

    @property
    def is_available(self) -> bool: ...

    @property
    def is_running(self) -> bool: ...

    def start(self, on_detected: Callable[[str, float], None]) -> bool: ...
    def stop(self) -> None: ...
    def pause(self) -> None: ...
    def resume(self) -> None: ...

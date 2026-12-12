"""Dedicated single-threaded COM AudioWorker with volume coalescing (WIN-REQ-01, 02, 06)."""

from __future__ import annotations

import logging
import threading
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from gesture_media_panel.adapters.windows.pycaw_audio import (
    MASTER_TARGET,
    PycawAudioController,
)
from gesture_media_panel.domain.events import SystemStatusEvent
from gesture_media_panel.domain.models import (
    AudioSessionInfo,
    AudioState,
    SystemHealthState,
)
from gesture_media_panel.ports.telemetry import EventPublisher

logger = logging.getLogger(__name__)

DEFAULT_DISCRETE_QUEUE_SIZE: int = 32
DEFAULT_SYNC_CALL_TIMEOUT_S: float = 2.0


def _default_co_initialize() -> None:
    import comtypes

    comtypes.CoInitialize()


def _default_co_uninitialize() -> None:
    import comtypes

    comtypes.CoUninitialize()


@dataclass(frozen=True, slots=True)
class _VolumeUpdate:
    level_scalar: float
    target_app: str
    fallback_to_master: bool


@dataclass(slots=True)
class _DiscreteCommand:
    kind: str  # "toggle_mute" | "set_mute" | "select_target" | "list_sessions" | "refresh_state"
    target_app: str = MASTER_TARGET
    muted: bool = False
    fallback_to_master: bool = True
    force_refresh: bool = False
    done_event: threading.Event | None = None
    result: Any = None
    error: BaseException | None = None
    completed: bool = field(default=False)

    def complete(self, value: Any = None, *, error: BaseException | None = None) -> None:
        self.result = value
        self.error = error
        self.completed = True
        if self.done_event is not None:
            self.done_event.set()


class AudioWorker:
    """AudioController adapter running all pycaw/COM calls on one dedicated COM thread."""

    def __init__(
        self,
        *,
        controller_factory: Callable[[], Any] | None = None,
        co_initialize: Callable[[], None] | None = None,
        co_uninitialize: Callable[[], None] | None = None,
        event_publisher: EventPublisher | None = None,
        initial_target: str = MASTER_TARGET,
        fallback_to_master: bool = True,
        max_discrete_queue_size: int = DEFAULT_DISCRETE_QUEUE_SIZE,
        sync_call_timeout_s: float = DEFAULT_SYNC_CALL_TIMEOUT_S,
    ) -> None:
        if max_discrete_queue_size < 1:
            raise ValueError("max_discrete_queue_size must be >= 1")

        self._event_publisher = event_publisher
        self._initial_target = initial_target or MASTER_TARGET
        self._initial_fallback = bool(fallback_to_master)
        self._controller_factory = controller_factory or self._default_controller_factory
        self._co_initialize = co_initialize or _default_co_initialize
        self._co_uninitialize = co_uninitialize or _default_co_uninitialize
        self._max_discrete_queue_size = int(max_discrete_queue_size)
        self._sync_call_timeout_s = max(0.05, float(sync_call_timeout_s))

        self._lock = threading.Lock()
        self._condition = threading.Condition(self._lock)
        self._pending_volume: _VolumeUpdate | None = None
        self._discrete_queue: deque[_DiscreteCommand] = deque()
        self._stop_requested: bool = False
        self._prefer_volume_next: bool = False

        self._state_lock = threading.Lock()
        self._health: SystemHealthState = SystemHealthState.OK
        self._cached_state: AudioState = AudioState(
            configured_target=self._initial_target,
            effective_target=self._initial_target,
            volume=0.5,
            muted=False,
            available_sessions=(),
        )

        self._started_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._worker_thread_id: int | None = None

    @property
    def health(self) -> SystemHealthState:
        with self._state_lock:
            return self._health

    @property
    def is_alive(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    @property
    def worker_thread_id(self) -> int | None:
        return self._worker_thread_id

    def start(self) -> None:
        """Start the dedicated COM AudioWorker thread (idempotent)."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_requested = False
            self._pending_volume = None
            self._discrete_queue.clear()
            self._started_event.clear()
            self._thread = threading.Thread(
                target=self._run,
                name="AudioWorker",
                daemon=True,
            )
            self._thread.start()

        self._started_event.wait(timeout=self._sync_call_timeout_s)

    def stop(self, *, timeout_s: float = 2.0) -> None:
        """Signal shutdown, wake worker, join thread, and guarantee CoUninitialize()."""
        with self._condition:
            self._stop_requested = True
            self._condition.notify_all()

        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout_s)
        self._thread = None

    def set_volume(
        self,
        level_scalar: float,
        target_app: str,
        *,
        fallback_to_master: bool = True,
    ) -> None:
        """Coalesce continuous volume update into the single-slot mailbox (non-blocking)."""
        update = _VolumeUpdate(
            level_scalar=float(level_scalar),
            target_app=target_app,
            fallback_to_master=bool(fallback_to_master),
        )
        with self._condition:
            if self._stop_requested:
                return
            self._pending_volume = update
            self._condition.notify()

    def toggle_mute(self, target_app: str, *, fallback_to_master: bool = True) -> None:
        """Enqueue discrete FIFO toggle_mute command (never discarded by volume coalescing)."""
        self._enqueue_discrete(
            _DiscreteCommand(
                kind="toggle_mute",
                target_app=target_app,
                fallback_to_master=bool(fallback_to_master),
            )
        )

    def set_mute(
        self,
        muted: bool,
        target_app: str,
        *,
        fallback_to_master: bool = True,
    ) -> None:
        """Enqueue discrete FIFO set_mute command."""
        self._enqueue_discrete(
            _DiscreteCommand(
                kind="set_mute",
                target_app=target_app,
                muted=bool(muted),
                fallback_to_master=bool(fallback_to_master),
            )
        )

    def select_target(
        self,
        target_app: str,
        *,
        fallback_to_master: bool = True,
    ) -> AudioState:
        """Change active audio target on the COM thread and return updated AudioState."""
        if not self.is_alive:
            with self._state_lock:
                self._cached_state = AudioState(
                    configured_target=target_app,
                    effective_target=target_app,
                    volume=self._cached_state.volume,
                    muted=self._cached_state.muted,
                    available_sessions=self._cached_state.available_sessions,
                )
                return self._cached_state

        done = threading.Event()
        cmd = _DiscreteCommand(
            kind="select_target",
            target_app=target_app,
            fallback_to_master=bool(fallback_to_master),
            done_event=done,
        )
        self._enqueue_discrete(cmd, clear_pending_volume=True)
        if done.wait(timeout=self._sync_call_timeout_s) and isinstance(cmd.result, AudioState):
            return cmd.result
        return self.get_state()

    def get_state(self) -> AudioState:
        """Return latest thread-safe cached AudioState without touching COM off-thread."""
        with self._state_lock:
            return self._cached_state

    def list_sessions(self, *, force_refresh: bool = False) -> tuple[AudioSessionInfo, ...]:
        """Request WASAPI session list from the dedicated COM thread."""
        if not self.is_alive:
            return self.get_state().available_sessions

        done = threading.Event()
        cmd = _DiscreteCommand(
            kind="list_sessions",
            force_refresh=bool(force_refresh),
            done_event=done,
        )
        self._enqueue_discrete(cmd)
        if done.wait(timeout=self._sync_call_timeout_s) and isinstance(cmd.result, tuple):
            return cmd.result
        return self.get_state().available_sessions

    def _default_controller_factory(self) -> PycawAudioController:
        return PycawAudioController(
            initial_target=self._initial_target,
            fallback_to_master=self._initial_fallback,
            on_status_change=self._handle_status_event,
        )

    def _handle_status_event(self, event: SystemStatusEvent) -> None:
        with self._state_lock:
            self._health = event.health
        if self._event_publisher is not None:
            try:
                self._event_publisher.publish_event(event)
            except Exception as exc:  # noqa: BLE001
                logger.debug("EventPublisher failed to publish audio status event: %s", exc)

    def _enqueue_discrete(
        self,
        cmd: _DiscreteCommand,
        *,
        clear_pending_volume: bool = False,
    ) -> None:
        with self._condition:
            if self._stop_requested:
                cmd.complete(self.get_state())
                return
            if clear_pending_volume:
                self._pending_volume = None
            if len(self._discrete_queue) >= self._max_discrete_queue_size:
                dropped = self._discrete_queue.popleft()
                logger.warning(
                    "AudioWorker discrete queue saturated (maxsize=%d); dropped oldest '%s'.",
                    self._max_discrete_queue_size,
                    dropped.kind,
                )
                dropped.complete(None)
            self._discrete_queue.append(cmd)
            self._condition.notify()

    def _update_cached_state(self, state: AudioState | None, controller: Any) -> None:
        controller_health = getattr(controller, "health", None)
        with self._state_lock:
            if isinstance(state, AudioState):
                self._cached_state = state
            if isinstance(controller_health, SystemHealthState):
                self._health = controller_health

    def _run(self) -> None:
        self._worker_thread_id = threading.get_ident()
        co_initialized = False
        controller: Any | None = None

        try:
            self._co_initialize()
            co_initialized = True
            logger.info("AudioWorker COM thread started (tid=%s).", self._worker_thread_id)

            controller = self._controller_factory()
            try:
                initial_state = controller.get_state()
                self._update_cached_state(initial_state, controller)
            except Exception as exc:  # noqa: BLE001
                logger.warning("AudioWorker initial state sync failed: %s", exc)

            self._started_event.set()

            while True:
                next_discrete: _DiscreteCommand | None = None
                next_volume: _VolumeUpdate | None = None

                with self._condition:
                    while (
                        not self._stop_requested
                        and not self._discrete_queue
                        and self._pending_volume is None
                    ):
                        self._condition.wait()

                    if self._stop_requested:
                        break

                    has_discrete = bool(self._discrete_queue)
                    has_volume = self._pending_volume is not None

                    if has_discrete and has_volume:
                        if self._prefer_volume_next:
                            next_volume = self._pending_volume
                            self._pending_volume = None
                        else:
                            next_discrete = self._discrete_queue.popleft()
                        self._prefer_volume_next = not self._prefer_volume_next
                    elif has_discrete:
                        next_discrete = self._discrete_queue.popleft()
                    elif has_volume:
                        next_volume = self._pending_volume
                        self._pending_volume = None

                if next_volume is not None:
                    self._execute_volume(controller, next_volume)
                elif next_discrete is not None:
                    self._execute_discrete(controller, next_discrete)

        except Exception as exc:  # noqa: BLE001
            logger.exception("Unhandled error inside AudioWorker COM thread: %s", exc)
        finally:
            self._started_event.set()
            self._drain_pending_waiters()
            if controller is not None:
                try:
                    stop_fn = getattr(controller, "stop", None)
                    if callable(stop_fn):
                        stop_fn()
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Ignoring error stopping inner audio controller: %s", exc)
            if co_initialized:
                try:
                    self._co_uninitialize()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("CoUninitialize raised on AudioWorker exit: %s", exc)
            logger.info("AudioWorker COM thread stopped cleanly.")

    def _execute_volume(self, controller: Any, update: _VolumeUpdate) -> None:
        try:
            result = controller.set_volume(
                update.level_scalar,
                update.target_app,
                fallback_to_master=update.fallback_to_master,
            )
            if not isinstance(result, AudioState):
                result = controller.get_state()
            self._update_cached_state(result, controller)
        except Exception as exc:  # noqa: BLE001
            logger.warning("AudioWorker set_volume failed: %s", exc)

    def _execute_discrete(self, controller: Any, cmd: _DiscreteCommand) -> None:
        try:
            if cmd.kind == "toggle_mute":
                result = controller.toggle_mute(
                    cmd.target_app,
                    fallback_to_master=cmd.fallback_to_master,
                )
                if not isinstance(result, AudioState):
                    result = controller.get_state()
                self._update_cached_state(result, controller)
                cmd.complete(result)
            elif cmd.kind == "set_mute":
                result = controller.set_mute(
                    cmd.muted,
                    cmd.target_app,
                    fallback_to_master=cmd.fallback_to_master,
                )
                if not isinstance(result, AudioState):
                    result = controller.get_state()
                self._update_cached_state(result, controller)
                cmd.complete(result)
            elif cmd.kind == "select_target":
                state = controller.select_target(
                    cmd.target_app,
                    fallback_to_master=cmd.fallback_to_master,
                )
                self._update_cached_state(state, controller)
                cmd.complete(state)
            elif cmd.kind == "list_sessions":
                try:
                    sessions = controller.list_sessions(force_refresh=cmd.force_refresh)
                except TypeError:
                    sessions = controller.list_sessions()
                with self._state_lock:
                    self._cached_state = AudioState(
                        configured_target=self._cached_state.configured_target,
                        effective_target=self._cached_state.effective_target,
                        volume=self._cached_state.volume,
                        muted=self._cached_state.muted,
                        available_sessions=tuple(sessions),
                    )
                cmd.complete(tuple(sessions))
            else:
                cmd.complete(None)
        except Exception as exc:  # noqa: BLE001
            logger.warning("AudioWorker discrete command '%s' failed: %s", cmd.kind, exc)
            cmd.complete(None, error=exc)

    def _drain_pending_waiters(self) -> None:
        with self._condition:
            while self._discrete_queue:
                cmd = self._discrete_queue.popleft()
                cmd.complete(None)
            self._pending_volume = None

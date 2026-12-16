"""System Tray desktop adapter using pystray and in-memory Pillow icons (UI-REQ-09)."""

from __future__ import annotations

import logging
import threading
import webbrowser
from collections.abc import Callable, Sequence
from enum import Enum
from typing import Any

from PIL import Image, ImageDraw

from gesture_media_panel.domain.models import (
    AudioSessionInfo,
    FSMState,
    SystemHealthState,
)

logger = logging.getLogger(__name__)

DEFAULT_ICON_SIZE: int = 64


class TrayVisualState(str, Enum):
    """Canonical color-coded System Tray states."""

    PAUSED = "PAUSED"
    IDLE = "IDLE"
    ACTIVE = "ACTIVE"
    WARNING = "WARNING"
    ERROR = "ERROR"


TRAY_STATE_COLORS: dict[TrayVisualState, tuple[int, int, int, int]] = {
    TrayVisualState.PAUSED: (100, 116, 139, 255),  # Gray
    TrayVisualState.IDLE: (59, 130, 246, 255),  # Blue
    TrayVisualState.ACTIVE: (34, 197, 94, 255),  # Green
    TrayVisualState.WARNING: (245, 158, 11, 255),  # Amber
    TrayVisualState.ERROR: (239, 68, 68, 255),  # Red
}


def resolve_tray_visual_state(
    health: SystemHealthState,
    fsm_state: FSMState,
) -> TrayVisualState:
    """Map domain (health, fsm_state) pair to canonical TrayVisualState."""
    if health == SystemHealthState.PAUSED:
        return TrayVisualState.PAUSED
    if health in (SystemHealthState.MODEL_MISSING, SystemHealthState.AUDIO_UNAVAILABLE):
        return TrayVisualState.ERROR
    if health in (
        SystemHealthState.CAMERA_BUSY,
        SystemHealthState.CAMERA_DISCONNECTED,
        SystemHealthState.AUDIO_RECOVERING,
    ):
        return TrayVisualState.WARNING
    if fsm_state in (
        FSMState.ARMED,
        FSMState.ACTIVE_VOLUME,
        FSMState.ACTIVE_SEEK,
        FSMState.COOLDOWN,
    ):
        return TrayVisualState.ACTIVE
    if fsm_state == FSMState.DISABLED:
        return TrayVisualState.PAUSED
    return TrayVisualState.IDLE


def create_tray_icon_image(
    visual_state: TrayVisualState,
    *,
    size: int = DEFAULT_ICON_SIZE,
) -> Image.Image:
    """Generate a crisp 64x64 RGBA state icon purely in memory with Pillow."""
    color = TRAY_STATE_COLORS[visual_state]
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    pad = max(2, size // 16)
    # Dark outer bezel ring for contrast against both light and dark Windows taskbars
    draw.ellipse(
        (pad, pad, size - pad - 1, size - pad - 1),
        fill=(15, 23, 42, 245),
        outline=(226, 232, 240, 210),
        width=max(2, size // 24),
    )

    # Colored status disc
    inner = max(6, size // 6)
    draw.ellipse(
        (inner, inner, size - inner - 1, size - inner - 1),
        fill=color,
    )

    # Stylized center glyph (pause bars for PAUSED, exclamation for WARNING/ERROR, hand/wave dot)
    cx = size // 2
    cy = size // 2
    white = (248, 250, 252, 255)
    if visual_state == TrayVisualState.PAUSED:
        bar_w = max(3, size // 14)
        bar_h = max(10, size // 4)
        gap = max(3, size // 16)
        draw.rounded_rectangle(
            (cx - gap - bar_w, cy - bar_h // 2, cx - gap, cy + bar_h // 2),
            radius=2,
            fill=white,
        )
        draw.rounded_rectangle(
            (cx + gap, cy - bar_h // 2, cx + gap + bar_w, cy + bar_h // 2),
            radius=2,
            fill=white,
        )
    elif visual_state in (TrayVisualState.WARNING, TrayVisualState.ERROR):
        stem_w = max(3, size // 16)
        draw.rounded_rectangle(
            (cx - stem_w // 2, cy - size // 5, cx + stem_w // 2, cy + size // 16),
            radius=2,
            fill=white,
        )
        dot_r = max(2, size // 20)
        draw.ellipse(
            (cx - dot_r, cy + size // 8, cx + dot_r, cy + size // 8 + 2 * dot_r),
            fill=white,
        )
    else:
        # Clean centered circular pulse dot representing active hand tracking
        dot_r = max(5, size // 9)
        draw.ellipse((cx - dot_r, cy - dot_r, cx + dot_r, cy + dot_r), fill=white)

    return img


def _import_pystray() -> Any:
    import pystray  # noqa: PLC0415

    return pystray


class PystrayAdapter:
    """Windows System Tray adapter running pystray.Icon on the Main Thread."""

    def __init__(
        self,
        *,
        panel_url: str,
        on_toggle_camera: Callable[[], bool],
        is_camera_enabled: Callable[[], bool],
        get_audio_sessions: Callable[[], Sequence[AudioSessionInfo]],
        get_configured_audio_target: Callable[[], str],
        on_select_audio_target: Callable[[str], None],
        on_exit: Callable[[], None],
        initial_health: SystemHealthState = SystemHealthState.OK,
        initial_fsm_state: FSMState = FSMState.IDLE,
        browser_opener: Callable[[str], Any] | None = None,
        pystray_module: Any | None = None,
        icon_size: int = DEFAULT_ICON_SIZE,
    ) -> None:
        self._panel_url = panel_url
        self._on_toggle_camera = on_toggle_camera
        self._is_camera_enabled = is_camera_enabled
        self._get_audio_sessions = get_audio_sessions
        self._get_configured_audio_target = get_configured_audio_target
        self._on_select_audio_target = on_select_audio_target
        self._on_exit = on_exit
        self._browser_opener = browser_opener or webbrowser.open
        self._pystray = pystray_module
        self._icon_size = int(icon_size)

        self._lock = threading.RLock()
        self._health: SystemHealthState = initial_health
        self._fsm_state: FSMState = initial_fsm_state
        self._visual_state: TrayVisualState = resolve_tray_visual_state(
            initial_health,
            initial_fsm_state,
        )
        self._icon_cache: dict[TrayVisualState, Image.Image] = {}
        self._icon: Any | None = None
        self._stopped: bool = False

    @property
    def panel_url(self) -> str:
        return self._panel_url

    @property
    def visual_state(self) -> TrayVisualState:
        with self._lock:
            return self._visual_state

    @property
    def tooltip(self) -> str:
        with self._lock:
            return f"Gesture Media Panel — {self._health.value} ({self._fsm_state.value})"

    @property
    def icon(self) -> Any | None:
        with self._lock:
            return self._icon

    def set_panel_url(self, url: str) -> None:
        with self._lock:
            self._panel_url = url

    def _get_pystray(self) -> Any:
        if self._pystray is None:
            self._pystray = _import_pystray()
        return self._pystray

    def get_icon_image(self, visual_state: TrayVisualState | None = None) -> Image.Image:
        state = visual_state or self.visual_state
        with self._lock:
            cached = self._icon_cache.get(state)
            if cached is None:
                cached = create_tray_icon_image(state, size=self._icon_size)
                self._icon_cache[state] = cached
            return cached

    def open_panel(self, _icon: Any = None, _item: Any = None) -> None:
        """Open the local calibration web panel in the default browser."""
        try:
            self._browser_opener(self._panel_url)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to open panel URL %s: %s", self._panel_url, exc)

    def toggle_camera(self, _icon: Any = None, _item: Any = None) -> bool:
        """Pause or resume camera capture (releasing hardware handle on pause)."""
        enabled = bool(self._on_toggle_camera())
        self._refresh_menu()
        return enabled

    def select_audio_target(self, target_app: str) -> None:
        """Select and persist active Windows audio target."""
        try:
            self._on_select_audio_target(target_app)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Tray audio target selection '%s' failed: %s", target_app, exc)
        self._refresh_menu()

    def request_exit(self, _icon: Any = None, _item: Any = None) -> None:
        """Trigger coordinated application shutdown."""
        try:
            self._on_exit()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Tray exit callback raised: %s", exc)

    def get_camera_toggle_label(self, _item: Any = None) -> str:
        return "Pausar Cámara" if self._is_camera_enabled() else "Reanudar Cámara"

    def build_audio_target_items(self) -> list[Any]:
        """Build dynamic MenuItem entries for Master + active WASAPI sessions."""
        pystray = self._get_pystray()
        menu_item_cls = pystray.MenuItem

        def _make_target_action(target: str) -> Callable[..., None]:
            def _action(_icon: Any = None, _item: Any = None) -> None:
                self.select_audio_target(target)

            return _action

        def _make_checked(target: str) -> Callable[..., bool]:
            def _checked(_item: Any = None) -> bool:
                return self._get_configured_audio_target().lower() == target.lower()

            return _checked

        items: list[Any] = [
            menu_item_cls(
                "Master (Global)",
                _make_target_action("master"),
                checked=_make_checked("master"),
                radio=True,
            )
        ]

        seen: set[str] = {"master"}
        try:
            sessions = tuple(self._get_audio_sessions())
        except Exception as exc:  # noqa: BLE001
            logger.debug("Tray failed to enumerate audio sessions: %s", exc)
            sessions = ()

        for session in sessions:
            proc = session.process_name.strip()
            if not proc or proc.lower() in seen:
                continue
            seen.add(proc.lower())
            label = (
                f"{session.display_name} ({proc})"
                if session.display_name and session.display_name.lower() != proc.lower()
                else proc
            )
            items.append(
                menu_item_cls(
                    label,
                    _make_target_action(proc),
                    checked=_make_checked(proc),
                    radio=True,
                )
            )
        return items

    def build_menu(self) -> Any:
        pystray = self._get_pystray()
        menu_cls = pystray.Menu
        menu_item_cls = pystray.MenuItem

        return menu_cls(
            menu_item_cls("Abrir Panel", self.open_panel, default=True),
            menu_item_cls(self.get_camera_toggle_label, self.toggle_camera),
            menu_item_cls("Target de Audio", menu_cls(self.build_audio_target_items)),
            menu_cls.SEPARATOR,
            menu_item_cls("Salir", self.request_exit),
        )

    def create_icon(self) -> Any:
        """Instantiate the pystray.Icon object lazily."""
        pystray = self._get_pystray()
        with self._lock:
            if self._icon is None:
                self._icon = pystray.Icon(
                    name="gesture_media_panel",
                    icon=self.get_icon_image(self._visual_state),
                    title=self.tooltip,
                    menu=self.build_menu(),
                )
            return self._icon

    def update_state(self, health: SystemHealthState, fsm_state: FSMState) -> TrayVisualState:
        """Update icon color, tooltip, and menu dynamically on state transitions."""
        new_visual = resolve_tray_visual_state(health, fsm_state)
        with self._lock:
            self._health = health
            self._fsm_state = fsm_state
            self._visual_state = new_visual
            icon = self._icon
            title = self.tooltip

        if icon is not None:
            try:
                icon.icon = self.get_icon_image(new_visual)
                icon.title = title
                update_menu = getattr(icon, "update_menu", None)
                if callable(update_menu):
                    update_menu()
            except Exception as exc:  # noqa: BLE001
                logger.debug("Tray icon update skipped: %s", exc)
        return new_visual

    def _refresh_menu(self) -> None:
        with self._lock:
            icon = self._icon
        if icon is not None:
            update_menu = getattr(icon, "update_menu", None)
            if callable(update_menu):
                try:
                    update_menu()
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Tray update_menu failed: %s", exc)

    def run(self, *, setup: Callable[[Any], None] | None = None) -> None:
        """Run the blocking pystray message loop on the Main Thread."""
        icon = self.create_icon()
        if setup is not None:
            icon.run(setup=setup)
        else:
            icon.run()

    def run_detached(self, *, setup: Callable[[Any], None] | None = None) -> None:
        """Run the pystray message loop in a detached thread when supported."""
        icon = self.create_icon()
        detached_fn = getattr(icon, "run_detached", None)
        if not callable(detached_fn):
            logger.debug("pystray.Icon does not support run_detached(); skipping detached tray.")
            return
        if setup is not None:
            detached_fn(setup=setup)
        else:
            detached_fn()

    def stop(self) -> None:
        """Stop the System Tray icon cleanly (idempotent)."""
        with self._lock:
            if self._stopped:
                return
            self._stopped = True
            icon = self._icon

        if icon is not None:
            try:
                icon.stop()
            except Exception as exc:  # noqa: BLE001
                logger.debug("Ignoring error stopping pystray icon: %s", exc)

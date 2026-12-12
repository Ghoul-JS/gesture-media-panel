"""Tests for PystrayAdapter dynamic Pillow icons and contextual menu callbacks (UI-REQ-09)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pystray
from PIL import Image

from gesture_media_panel.adapters.tray import (
    TRAY_STATE_COLORS,
    PystrayAdapter,
    TrayVisualState,
    create_tray_icon_image,
    resolve_tray_visual_state,
)
from gesture_media_panel.domain.models import (
    AudioSessionInfo,
    FSMState,
    SystemHealthState,
)


class FakeMenuItem:
    def __init__(
        self,
        text: Any,
        action: Any,
        *,
        checked: Any = None,
        radio: bool = False,
        default: bool = False,
    ) -> None:
        self.text = text
        self.action = action
        self.checked = checked
        self.radio = radio
        self.default = default


class FakeMenu:
    SEPARATOR = object()

    def __init__(self, *items: Any) -> None:
        if len(items) == 1 and callable(items[0]):
            self.items_provider = items[0]
            self.items: tuple[Any, ...] = ()
        else:
            self.items_provider = None
            self.items = items


class FakeIcon:
    def __init__(self, *, name: str, icon: Image.Image, title: str, menu: FakeMenu) -> None:
        self.name = name
        self.icon = icon
        self.title = title
        self.menu = menu
        self.running = False
        self.stopped = False
        self.update_menu_calls = 0

    def run(self, setup: Any = None) -> None:
        self.running = True
        if setup is not None:
            setup(self)

    def stop(self) -> None:
        self.running = False
        self.stopped = True

    def update_menu(self) -> None:
        self.update_menu_calls += 1


def _fake_pystray_module() -> Any:
    return SimpleNamespace(Icon=FakeIcon, Menu=FakeMenu, MenuItem=FakeMenuItem)


def test_pillow_icons_generated_in_memory_with_distinct_colors_per_state() -> None:
    pixel_samples: dict[TrayVisualState, tuple[int, int, int, int]] = {}
    for visual_state in TrayVisualState:
        img = create_tray_icon_image(visual_state, size=64)
        assert isinstance(img, Image.Image)
        assert img.size == (64, 64)
        assert img.mode == "RGBA"
        # Sample colored status disc pixel (offset from center glyph)
        pixel = img.getpixel((18, 32))
        assert pixel == TRAY_STATE_COLORS[visual_state]
        pixel_samples[visual_state] = pixel

    assert len(set(pixel_samples.values())) == len(TrayVisualState)


def test_resolve_tray_visual_state_maps_all_health_and_fsm_states() -> None:
    assert (
        resolve_tray_visual_state(SystemHealthState.PAUSED, FSMState.DISABLED)
        == TrayVisualState.PAUSED
    )
    assert resolve_tray_visual_state(SystemHealthState.OK, FSMState.IDLE) == TrayVisualState.IDLE
    assert resolve_tray_visual_state(SystemHealthState.OK, FSMState.ARMED) == TrayVisualState.ACTIVE
    assert (
        resolve_tray_visual_state(SystemHealthState.OK, FSMState.ACTIVE_VOLUME)
        == TrayVisualState.ACTIVE
    )
    assert (
        resolve_tray_visual_state(SystemHealthState.OK, FSMState.ACTIVE_SEEK)
        == TrayVisualState.ACTIVE
    )
    assert (
        resolve_tray_visual_state(SystemHealthState.CAMERA_BUSY, FSMState.DISABLED)
        == TrayVisualState.WARNING
    )
    assert (
        resolve_tray_visual_state(SystemHealthState.MODEL_MISSING, FSMState.DISABLED)
        == TrayVisualState.ERROR
    )
    assert (
        resolve_tray_visual_state(SystemHealthState.AUDIO_UNAVAILABLE, FSMState.IDLE)
        == TrayVisualState.ERROR
    )


def test_tray_state_updates_and_menu_callbacks() -> None:
    camera_enabled = True
    selected_target = "master"
    opened_urls: list[str] = []
    exit_calls: list[bool] = []

    sessions = (
        AudioSessionInfo("chrome.exe", "Google Chrome", 0.7, False, True),
        AudioSessionInfo("spotify.exe", "Spotify", 0.8, False, False),
    )

    def toggle_cam() -> bool:
        nonlocal camera_enabled
        camera_enabled = not camera_enabled
        return camera_enabled

    def select_target(target: str) -> None:
        nonlocal selected_target
        selected_target = target

    adapter = PystrayAdapter(
        panel_url="http://127.0.0.1:8765/",
        on_toggle_camera=toggle_cam,
        is_camera_enabled=lambda: camera_enabled,
        get_audio_sessions=lambda: sessions,
        get_configured_audio_target=lambda: selected_target,
        on_select_audio_target=select_target,
        on_exit=lambda: exit_calls.append(True),
        browser_opener=opened_urls.append,
        pystray_module=_fake_pystray_module(),
    )

    icon = adapter.create_icon()
    assert adapter.visual_state == TrayVisualState.IDLE
    assert icon.icon.getpixel((18, 32)) == TRAY_STATE_COLORS[TrayVisualState.IDLE]

    # Transition IDLE -> ARMED (Blue -> Green)
    adapter.update_state(SystemHealthState.OK, FSMState.ARMED)
    assert adapter.visual_state == TrayVisualState.ACTIVE
    assert icon.icon.getpixel((18, 32)) == TRAY_STATE_COLORS[TrayVisualState.ACTIVE]
    assert "ARMED" in icon.title

    # Open panel action
    adapter.open_panel()
    assert opened_urls == ["http://127.0.0.1:8765/"]

    # Dynamic Pause/Resume label & callback
    assert adapter.get_camera_toggle_label() == "Pausar Cámara"
    assert adapter.toggle_camera() is False
    assert adapter.get_camera_toggle_label() == "Reanudar Cámara"
    adapter.update_state(SystemHealthState.PAUSED, FSMState.DISABLED)
    assert icon.icon.getpixel((18, 32)) == TRAY_STATE_COLORS[TrayVisualState.PAUSED]

    # Dynamic Audio Target submenu
    target_items = adapter.build_audio_target_items()
    assert len(target_items) == 3  # Master + chrome.exe + spotify.exe
    assert target_items[0].checked(target_items[0]) is True
    assert target_items[1].checked(target_items[1]) is False

    # Select chrome.exe via submenu item action
    target_items[1].action()
    assert selected_target == "chrome.exe"
    assert target_items[1].checked(target_items[1]) is True

    # Exit & stop
    adapter.request_exit()
    assert exit_calls == [True]
    adapter.stop()
    assert icon.stopped is True


def test_real_pystray_menu_and_dynamic_submenu_validation_and_invocation() -> None:
    """Regression test using real pystray.Menu / pystray.MenuItem signature validation.

    Ensures MenuItem._assert_action, MenuItem._assert_callable, dynamic Menu.items
    evaluation, radio/checked properties, and MenuItem.__call__ all succeed without
    launching a Windows GUI message loop.
    """
    camera_enabled = True
    selected_target = "master"
    opened_urls: list[str] = []
    exit_calls: list[bool] = []

    sessions: list[AudioSessionInfo] = [
        AudioSessionInfo("chrome.exe", "Google Chrome", 0.7, False, True),
        AudioSessionInfo("spotify.exe", "Spotify", 0.8, False, False),
    ]

    def toggle_cam() -> bool:
        nonlocal camera_enabled
        camera_enabled = not camera_enabled
        return camera_enabled

    def select_target(target: str) -> None:
        nonlocal selected_target
        selected_target = target

    adapter = PystrayAdapter(
        panel_url="http://127.0.0.1:8765/",
        on_toggle_camera=toggle_cam,
        is_camera_enabled=lambda: camera_enabled,
        get_audio_sessions=lambda: tuple(sessions),
        get_configured_audio_target=lambda: selected_target,
        on_select_audio_target=select_target,
        on_exit=lambda: exit_calls.append(True),
        browser_opener=opened_urls.append,
        pystray_module=pystray,
    )

    menu = adapter.build_menu()
    assert isinstance(menu, pystray.Menu)

    # Mirrors pystray._win32.Icon._create_menu evaluation order
    assert bool(menu) is True
    raw_items = list(menu.items)
    visible_items = list(menu)
    assert len(raw_items) == 5
    assert len(visible_items) == 5
    assert all(isinstance(item, pystray.MenuItem) for item in visible_items)

    fake_icon = SimpleNamespace(name="gesture_media_panel")

    # 1. Default action item ("Abrir Panel")
    open_item = visible_items[0]
    assert open_item.text == "Abrir Panel"
    assert open_item.default is True
    assert open_item.visible is True
    assert open_item.enabled is True
    assert open_item.checked is None
    assert open_item.radio is False
    open_item(fake_icon)
    assert opened_urls == ["http://127.0.0.1:8765/"]

    # Menu.__call__ activates the default item (left-click on tray icon)
    menu(fake_icon)
    assert opened_urls == ["http://127.0.0.1:8765/", "http://127.0.0.1:8765/"]

    # 2. Dynamic label + toggle camera action
    cam_item = visible_items[1]
    assert cam_item.text == "Pausar Cámara"
    cam_item(fake_icon)
    assert camera_enabled is False
    assert cam_item.text == "Reanudar Cámara"
    cam_item(fake_icon)
    assert camera_enabled is True
    assert cam_item.text == "Pausar Cámara"

    # 3. Dynamic Audio Target submenu
    audio_item = visible_items[2]
    assert audio_item.text == "Target de Audio"
    submenu = audio_item.submenu
    assert isinstance(submenu, pystray.Menu)
    assert bool(submenu) is True

    sub_items = list(submenu.items)
    visible_sub_items = list(submenu)
    assert len(sub_items) == 3
    assert len(visible_sub_items) == 3
    assert all(isinstance(item, pystray.MenuItem) for item in sub_items)

    assert [item.text for item in sub_items] == [
        "Master (Global)",
        "Google Chrome (chrome.exe)",
        "Spotify (spotify.exe)",
    ]
    assert [item.checked for item in sub_items] == [True, False, False]
    assert [item.radio for item in sub_items] == [True, True, True]

    # Invoke real MenuItem.__call__ on submenu entries and confirm closure binding
    sub_items[1](fake_icon)
    assert selected_target == "chrome.exe"
    assert [item.checked for item in sub_items] == [False, True, False]

    sub_items[2](fake_icon)
    assert selected_target == "spotify.exe"
    assert [item.checked for item in sub_items] == [False, False, True]

    sub_items[0](fake_icon)
    assert selected_target == "master"
    assert [item.checked for item in sub_items] == [True, False, False]

    # 4. Separator
    assert visible_items[3] is pystray.Menu.SEPARATOR

    # 5. Exit item
    exit_item = visible_items[4]
    assert exit_item.text == "Salir"
    exit_item(fake_icon)
    assert exit_calls == [True]

    # Recursive __str__ exercises all dynamic text & submenu iterators
    rendered = str(menu)
    assert "Abrir Panel" in rendered
    assert "Target de Audio" in rendered
    assert "Google Chrome (chrome.exe)" in rendered


def test_real_pystray_dynamic_submenu_refreshes_and_deduplicates_sessions() -> None:
    """Real pystray.Menu re-evaluates dynamic audio targets on every access."""
    selected_target = "master"
    sessions: list[AudioSessionInfo] = []

    def select_target(target: str) -> None:
        nonlocal selected_target
        selected_target = target

    adapter = PystrayAdapter(
        panel_url="http://127.0.0.1:8765/",
        on_toggle_camera=lambda: True,
        is_camera_enabled=lambda: True,
        get_audio_sessions=lambda: tuple(sessions),
        get_configured_audio_target=lambda: selected_target,
        on_select_audio_target=select_target,
        on_exit=lambda: None,
        pystray_module=pystray,
    )

    menu = adapter.build_menu()
    submenu = list(menu)[2].submenu
    assert isinstance(submenu, pystray.Menu)

    # Empty sessions -> only Master (Global)
    assert bool(submenu) is True
    initial_items = list(submenu.items)
    assert [item.text for item in initial_items] == ["Master (Global)"]
    assert initial_items[0].checked is True

    # New sessions appear dynamically (with case-insensitive deduplication + master skip)
    sessions.extend(
        [
            AudioSessionInfo("Master", "Master", 1.0, False, True),
            AudioSessionInfo("vlc.exe", "VLC", 0.5, False, True),
            AudioSessionInfo("VLC.EXE", "VLC Duplicate", 0.5, False, False),
            AudioSessionInfo("discord.exe", "discord.exe", 0.9, False, True),
        ]
    )
    refreshed_items = list(submenu.items)
    assert [item.text for item in refreshed_items] == [
        "Master (Global)",
        "VLC (vlc.exe)",
        "discord.exe",
    ]
    refreshed_items[1](SimpleNamespace())
    assert selected_target == "vlc.exe"
    assert [item.checked for item in refreshed_items] == [False, True, False]

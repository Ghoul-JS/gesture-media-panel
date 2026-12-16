# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller specification for Numbana (--onedir --windowed -> dist/Numbana/Numbana.exe)."""

from __future__ import annotations

import os
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

SPEC_DIR = Path(SPECPATH).resolve()
PROJECT_ROOT = SPEC_DIR.parent
SRC_DIR = PROJECT_ROOT / "src"
ENTRYPOINT = SRC_DIR / "gesture_media_panel" / "__main__.py"
STATIC_DIR = SRC_DIR / "gesture_media_panel" / "adapters" / "web" / "static"

_local_appdata = os.environ.get("LOCALAPPDATA", "").strip()
_candidate_icons = [
    SPEC_DIR / "numbana.ico",
    Path(_local_appdata) / "Numbana" / "numbana.ico" if _local_appdata else Path(),
]
ICON_PATH: Path | None = next((p for p in _candidate_icons if p and p.is_file()), None)

datas: list[tuple[str, str]] = [
    (str(STATIC_DIR), "gesture_media_panel/adapters/web/static"),
]
if ICON_PATH is not None:
    datas.append((str(ICON_PATH), "assets"))

for pkg in ("mediapipe", "openwakeword", "faster_whisper"):
    try:
        datas += collect_data_files(pkg)
    except Exception:
        pass

hiddenimports: list[str] = [
    # Internal frozen worker entrypoints
    "gesture_media_panel.adapters.voice.stt_worker",
    "gesture_media_panel.adapters.voice.wakeword_worker",
    # Web server & API
    "uvicorn",
    "uvicorn.logging",
    "uvicorn.loops",
    "uvicorn.loops.auto",
    "uvicorn.protocols",
    "uvicorn.protocols.http",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.websockets",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan",
    "uvicorn.lifespan.on",
    "uvicorn.lifespan.off",
    "fastapi",
    "starlette",
    "pydantic",
    # Vision & desktop
    "mediapipe",
    "cv2",
    "PIL",
    "pystray",
    "PySide6",
    "PySide6.QtCore",
    "PySide6.QtGui",
    "PySide6.QtWidgets",
    # Windows audio & SMTC
    "pycaw",
    "pycaw.pycaw",
    "comtypes",
    "winrt",
    "winrt.windows.foundation",
    "winrt.windows.foundation.collections",
    "winrt.windows.media.control",
    # Voice pipeline (TTS / STT / Wake-word)
    "edge_tts",
    "av",
    "sounddevice",
    "faster_whisper",
    "ctranslate2",
    "onnxruntime",
    "openwakeword",
]

for pkg in ("uvicorn", "pycaw", "winrt", "edge_tts", "openwakeword"):
    try:
        hiddenimports += collect_submodules(pkg)
    except Exception:
        pass

hiddenimports = sorted(set(hiddenimports))

a = Analysis(
    [str(ENTRYPOINT)],
    pathex=[str(SRC_DIR)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "unittest", "pytest"],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="Numbana",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    icon=str(ICON_PATH) if ICON_PATH is not None else None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="Numbana",
)

# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller specification for Numbana (--onedir --windowed -> dist/Numbana/Numbana.exe)."""

from __future__ import annotations

import os
from pathlib import Path

from PyInstaller.utils.hooks import (
    collect_data_files,
    collect_dynamic_libs,
    collect_submodules,
)

SPEC_DIR = Path(SPECPATH).resolve()
PROJECT_ROOT = SPEC_DIR.parent
SRC_DIR = PROJECT_ROOT / "src"
ENTRYPOINT = SRC_DIR / "gesture_media_panel" / "__main__.py"
STATIC_DIR = SRC_DIR / "gesture_media_panel" / "adapters" / "web" / "static"

_local_appdata = os.environ.get("LOCALAPPDATA", "").strip()
_candidate_icons: list[Path] = [SPEC_DIR / "numbana.ico"]
if _local_appdata:
    _candidate_icons.append(Path(_local_appdata) / "Numbana" / "numbana.ico")
ICON_PATH: Path | None = next((p for p in _candidate_icons if p.is_file()), None)

datas: list[tuple[str, str]] = [
    (str(STATIC_DIR), "gesture_media_panel/adapters/web/static"),
]
if ICON_PATH is not None:
    datas.append((str(ICON_PATH), "assets"))

for pkg in (
    "mediapipe",
    "openwakeword",
    "faster_whisper",
    "onnxruntime",
    "_sounddevice_data",
    "certifi",
    "tokenizers",
    "huggingface_hub",
    "edge_tts",
):
    try:
        datas += collect_data_files(pkg)
    except Exception:
        pass

binaries: list[tuple[str, str]] = []
for pkg in (
    "_sounddevice_data",
    "mediapipe",
    "cv2",
    "ctranslate2",
    "onnxruntime",
    "av",
    "tokenizers",
):
    try:
        binaries += collect_dynamic_libs(pkg)
    except Exception:
        pass

hiddenimports: list[str] = [
    # Stdlib modules required at runtime by transitive deps (pyparsing/matplotlib -> mediapipe, numpy.testing -> scipy/openwakeword)
    "unittest",
    "unittest.mock",
    # Internal frozen worker entrypoints & update checker
    "gesture_media_panel._version",
    "gesture_media_panel.adapters.updates.github_update_checker",
    "gesture_media_panel.adapters.voice.stt_worker",
    "gesture_media_panel.adapters.voice.wakeword_worker",
    "gesture_media_panel.adapters.desktop.numbana_bubble",
    "gesture_media_panel.adapters.desktop.icon_gen",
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
    "websockets",
    # Vision & desktop
    "mediapipe",
    "cv2",
    "PIL",
    "PIL.Image",
    "PIL.ImageDraw",
    "PIL.ImageFilter",
    "pystray",
    "pystray._win32",
    "pystray._util.win32",
    "PySide6",
    "PySide6.QtCore",
    "PySide6.QtGui",
    "PySide6.QtWidgets",
    # Windows audio, OS & SMTC
    "psutil",
    "pycaw",
    "pycaw.pycaw",
    "comtypes",
    "comtypes.stream",
    "winrt",
    "winrt.windows.foundation",
    "winrt.windows.foundation.collections",
    "winrt.windows.media.control",
    # Voice pipeline & HTTPS (TTS / STT / Wake-word / SSL certs)
    "edge_tts",
    "aiohttp",
    "certifi",
    "av",
    "sounddevice",
    "_sounddevice_data",
    "faster_whisper",
    "ctranslate2",
    "onnxruntime",
    "tokenizers",
    "huggingface_hub",
    "openwakeword",
]

for pkg in (
    "uvicorn",
    "websockets",
    "pycaw",
    "comtypes",
    "pystray",
    "winrt",
    "edge_tts",
    "aiohttp",
    "openwakeword",
    "faster_whisper",
    "onnxruntime",
    "mediapipe.tasks",
):
    try:
        hiddenimports += collect_submodules(pkg)
    except Exception:
        pass

hiddenimports = sorted(set(hiddenimports))

a = Analysis(
    [str(ENTRYPOINT)],
    pathex=[str(SRC_DIR)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    # Note: keep stdlib `unittest` bundled — `mediapipe` (via matplotlib->pyparsing)
    # and `openwakeword` (via scipy->numpy.testing) import `unittest` at runtime.
    excludes=["tkinter", "pytest"],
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

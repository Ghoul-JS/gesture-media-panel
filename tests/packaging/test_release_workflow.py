"""Offline validation tests for Windows release packaging and GitHub Actions workflow."""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path
from typing import Any

import pytest

from gesture_media_panel import __main__ as pkg_main
from gesture_media_panel import main as app_main

PROJECT_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_PATH = PROJECT_ROOT / ".github" / "workflows" / "release-windows.yml"
SPEC_PATH = PROJECT_ROOT / "packaging" / "numbana.spec"
ISS_PATH = PROJECT_ROOT / "packaging" / "installer.iss"


def _load_workflow() -> dict[str, Any]:
    raw = WORKFLOW_PATH.read_text(encoding="utf-8")
    try:
        import yaml  # noqa: PLC0415
    except ModuleNotFoundError:
        pytest.fail("PyYAML is expected to be installed to parse release-windows.yml")
    parsed = yaml.safe_load(raw)
    assert isinstance(parsed, dict)
    return parsed


def test_release_windows_workflow_structure_and_guards() -> None:
    assert WORKFLOW_PATH.is_file(), f"Missing workflow file: {WORKFLOW_PATH}"
    workflow = _load_workflow()

    # Permissions
    assert workflow.get("permissions", {}).get("contents") == "write"

    # Triggers (YAML 1.1 may parse unquoted `on` as boolean True)
    triggers = workflow.get("on") or workflow.get(True)
    assert isinstance(triggers, dict)
    assert "v*" in triggers.get("push", {}).get("tags", [])

    dispatch_inputs = triggers.get("workflow_dispatch", {}).get("inputs", {})
    assert "version" in dispatch_inputs
    assert "publish_release" in dispatch_inputs
    assert dispatch_inputs["publish_release"].get("type") == "boolean"
    assert dispatch_inputs["publish_release"].get("default") is False

    jobs = workflow.get("jobs", {})
    assert len(jobs) == 1
    job = next(iter(jobs.values()))
    assert job.get("runs-on") == "windows-latest"

    steps = job.get("steps", [])
    assert isinstance(steps, list) and len(steps) >= 8

    all_run = "\n".join(str(step.get("run", "")) for step in steps)
    all_uses = [str(step.get("uses", "")) for step in steps if step.get("uses")]

    # Required actions
    assert any(u.startswith("actions/checkout@v4") for u in all_uses)
    assert any(u.startswith("actions/setup-python@v5") for u in all_uses)
    assert any(u.startswith("actions/upload-artifact@v4") for u in all_uses)
    assert any(u.startswith("softprops/action-gh-release@v2") for u in all_uses)

    # Quality gate, icon generation, PyInstaller, smoke test, Inno Setup, checksums
    assert "ruff check src tests" in all_run
    assert "pytest tests" in all_run
    assert "ensure_numbana_ico" in all_run
    assert "packaging/numbana.ico" in all_run
    assert "_version.py" in all_run
    assert "pyinstaller --noconfirm --clean packaging/numbana.spec" in all_run
    assert all_run.index("_version.py") < all_run.index(
        "pyinstaller --noconfirm --clean packaging/numbana.spec"
    ), "CI must stamp APP_VERSION into _version.py BEFORE invoking PyInstaller"
    assert "--help" in all_run
    for self_check_arg in (
        "--self-check=core",
        "--self-check=bubble",
        "--self-check=stt",
        "--self-check=wakeword",
    ):
        assert self_check_arg in all_run, (
            f"CI smoke test must execute {self_check_arg} on frozen Numbana.exe"
        )
        assert all_run.index("pyinstaller --noconfirm --clean packaging/numbana.spec") < (
            all_run.index(self_check_arg)
        )
    assert "Compress-Archive" in all_run
    assert "/DMyAppVersion=" in all_run
    assert "packaging\\installer.iss" in all_run
    assert "SHA256SUMS.txt" in all_run

    # Artifact upload runs unconditionally (no `if:` gating it to tags only)
    upload_step = next(
        s for s in steps if str(s.get("uses", "")).startswith("actions/upload-artifact@v4")
    )
    assert "if" not in upload_step
    assert upload_step.get("with", {}).get("retention-days") == 14

    # Release step gated on tag push or publish_release input
    release_step = next(
        s for s in steps if str(s.get("uses", "")).startswith("softprops/action-gh-release@v2")
    )
    release_cond = str(release_step.get("if", ""))
    assert "refs/tags/v" in release_cond
    assert "publish_release" in release_cond

    release_files = str(release_step.get("with", {}).get("files", ""))
    assert "NumbanaSetup-" in release_files
    assert "windows-portable.zip" in release_files
    assert "SHA256SUMS.txt" in release_files


def test_numbana_spec_and_installer_iss_agree_on_paths_and_packaging_collects() -> None:
    assert SPEC_PATH.is_file()
    assert ISS_PATH.is_file()

    spec_text = SPEC_PATH.read_text(encoding="utf-8")
    iss_text = ISS_PATH.read_text(encoding="utf-8")

    # numbana.spec must be valid Python syntax
    spec_tree = ast.parse(spec_text, filename=str(SPEC_PATH))

    # Verify Analysis(..., excludes=[...]) does NOT exclude `unittest`
    analysis_calls = [
        node
        for node in ast.walk(spec_tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "Analysis"
    ]
    assert analysis_calls, "Expected Analysis(...) call in packaging/numbana.spec"
    excludes_kw = next(
        (kw for kw in analysis_calls[0].keywords if kw.arg == "excludes"),
        None,
    )
    assert excludes_kw is not None, "Expected excludes=[...] keyword in Analysis(...)"
    excluded_modules = ast.literal_eval(excludes_kw.value)
    assert isinstance(excluded_modules, list)
    assert "unittest" not in excluded_modules, (
        "`unittest` must NOT be excluded from numbana.spec: mediapipe "
        "(matplotlib->pyparsing) and openwakeword (scipy->numpy.testing) import it at runtime."
    )

    # Critical datas, binaries, and hiddenimports in numbana.spec
    for token in (
        '"unittest"',
        '"unittest.mock"',
        "gesture_media_panel/adapters/web/static",
        "numbana.ico",
        "collect_data_files",
        "collect_dynamic_libs",
        "collect_submodules",
        "_sounddevice_data",
        "certifi",
        "mediapipe",
        "cv2",
        "faster_whisper",
        "ctranslate2",
        "onnxruntime",
        "tokenizers",
        "huggingface_hub",
        "openwakeword",
        "edge_tts",
        "aiohttp",
        "PySide6",
        "winrt.windows.media.control",
        "pycaw",
        "comtypes",
        "pystray",
        "pystray._win32",
        "psutil",
        "websockets",
        "gesture_media_panel.adapters.voice.stt_worker",
        "gesture_media_panel.adapters.voice.wakeword_worker",
        "gesture_media_panel.adapters.desktop.numbana_bubble",
        'name="Numbana"',
        "binaries=binaries",
    ):
        assert token in spec_text, f"Expected {token!r} in packaging/numbana.spec"

    # installer.iss must guard MyAppVersion with #ifndef so /DMyAppVersion works
    assert re.search(
        r"#ifndef\s+MyAppVersion\s*\r?\n\s*#define\s+MyAppVersion\b",
        iss_text,
    ), "packaging/installer.iss must guard #define MyAppVersion with #ifndef MyAppVersion"

    # Agreement between numbana.spec and installer.iss
    assert '#define MyAppName "Numbana"' in iss_text
    assert '#define MyAppExeName "Numbana.exe"' in iss_text
    assert 'Source: "..\\dist\\Numbana\\*"' in iss_text
    assert "OutputDir=..\\dist\\installer" in iss_text
    assert "OutputBaseFilename=NumbanaSetup-{#MyAppVersion}" in iss_text
    assert "PrivilegesRequired=lowest" in iss_text
    assert "SetupIconFile=numbana.ico" in iss_text
    assert 'Name: "desktopicon"' in iss_text
    assert 'Name: "autostart"' in iss_text
    assert "uninsdeletevalue" in iss_text


def test_main_help_exits_cleanly_without_launching_runtime(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def _forbidden_build(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("build_application_runtime must not be called on --help")

    monkeypatch.setattr(app_main, "build_application_runtime", _forbidden_build)

    with pytest.raises(SystemExit) as exc_info:
        app_main.main(["--help"])
    assert exc_info.value.code == 0

    captured = capsys.readouterr()
    assert "--bubble" in captured.out
    assert "--headless" in captured.out


def test_frozen_entrypoint_help_exits_cleanly_without_launching_runtime(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def _forbidden_build(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("build_application_runtime must not be called on --help")

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(app_main, "build_application_runtime", _forbidden_build)

    with pytest.raises(SystemExit) as exc_info:
        pkg_main._run(["--help"])
    assert exc_info.value.code == 0

    captured = capsys.readouterr()
    assert "--bubble" in captured.out


def test_package_version_matches_pyproject_toml() -> None:
    from gesture_media_panel import __version__

    raw = (PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    match = re.search(r'^version\s*=\s*"([^"]+)"', raw, flags=re.MULTILINE)
    assert match is not None, "Expected version field in pyproject.toml"
    assert match.group(1) == __version__
    assert __version__ != "0.1.0"

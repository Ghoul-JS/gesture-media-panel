"""AST-based hexagonal architecture purity tests for `domain/` and `ports/` (GES-REQ-01)."""

from __future__ import annotations

import ast
import sys
from pathlib import Path
from typing import Literal

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SRC_PACKAGE_ROOT = PROJECT_ROOT / "src" / "gesture_media_panel"
DOMAIN_DIR = SRC_PACKAGE_ROOT / "domain"
PORTS_DIR = SRC_PACKAGE_ROOT / "ports"

FORBIDDEN_TOP_LEVEL_IMPORTS: frozenset[str] = frozenset(
    {
        "cv2",
        "mediapipe",
        "numpy",
        "pycaw",
        "comtypes",
        "ctypes",
        "fastapi",
        "uvicorn",
        "pydantic",
        "pystray",
        "PIL",
        "winrt",
    }
)

FORBIDDEN_CLOCK_FUNCS: frozenset[str] = frozenset(
    {
        "time",
        "monotonic",
        "perf_counter",
        "time_ns",
        "monotonic_ns",
        "perf_counter_ns",
    }
)

STDLIB_MODULES: frozenset[str] = frozenset(sys.stdlib_module_names) | {"__future__"}


def _iter_python_files(directory: Path) -> list[Path]:
    return sorted(path for path in directory.rglob("*.py") if path.is_file())


def _is_internal_import_allowed(module_name: str, layer: Literal["domain", "ports"]) -> bool:
    parts = module_name.split(".")
    if parts[0] != "gesture_media_panel":
        return False
    if len(parts) < 2:
        return False
    subpackage = parts[1]
    if layer == "domain":
        return subpackage == "domain"
    return subpackage in {"domain", "ports"}


def check_source_purity(
    source: str,
    *,
    layer: Literal["domain", "ports"],
    filename: str = "<memory>",
) -> list[str]:
    """Inspect Python source via AST and return any hexagonal purity violations."""
    tree = ast.parse(source, filename=filename)
    violations: list[str] = []

    time_module_aliases: set[str] = set()
    direct_clock_aliases: dict[str, str] = {}

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                full_name = alias.name
                top_level = full_name.split(".")[0]
                bound_name = alias.asname or top_level

                if top_level in FORBIDDEN_TOP_LEVEL_IMPORTS:
                    violations.append(
                        f"{filename}:{node.lineno}: forbidden import '{full_name}' in {layer}/"
                    )
                elif top_level == "gesture_media_panel":
                    if not _is_internal_import_allowed(full_name, layer):
                        violations.append(
                            f"{filename}:{node.lineno}: forbidden internal import "
                            f"'{full_name}' in {layer}/"
                        )
                elif top_level not in STDLIB_MODULES:
                    violations.append(
                        f"{filename}:{node.lineno}: non-stdlib import '{full_name}' in {layer}/"
                    )

                if full_name == "time":
                    time_module_aliases.add(bound_name)

        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                if node.module:
                    top_level = node.module.split(".")[0]
                    if top_level in FORBIDDEN_TOP_LEVEL_IMPORTS:
                        violations.append(
                            f"{filename}:{node.lineno}: forbidden relative import "
                            f"'{node.module}' in {layer}/"
                        )
                continue

            if not node.module:
                continue

            full_name = node.module
            top_level = full_name.split(".")[0]

            if top_level in FORBIDDEN_TOP_LEVEL_IMPORTS:
                violations.append(
                    f"{filename}:{node.lineno}: forbidden import from '{full_name}' in {layer}/"
                )
            elif top_level == "gesture_media_panel":
                if not _is_internal_import_allowed(full_name, layer):
                    violations.append(
                        f"{filename}:{node.lineno}: forbidden internal import from "
                        f"'{full_name}' in {layer}/"
                    )
            elif top_level not in STDLIB_MODULES:
                violations.append(
                    f"{filename}:{node.lineno}: non-stdlib import from '{full_name}' in {layer}/"
                )

            if full_name == "time":
                for alias in node.names:
                    if alias.name in FORBIDDEN_CLOCK_FUNCS:
                        direct_clock_aliases[alias.asname or alias.name] = f"time.{alias.name}"

    if layer == "domain":
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue

            func = node.func
            if (
                isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name)
                and func.value.id in time_module_aliases
                and func.attr in FORBIDDEN_CLOCK_FUNCS
            ):
                violations.append(
                    f"{filename}:{node.lineno}: direct wall/monotonic clock call "
                    f"'{func.value.id}.{func.attr}()' is forbidden in domain/"
                )
            elif isinstance(func, ast.Name) and func.id in direct_clock_aliases:
                violations.append(
                    f"{filename}:{node.lineno}: direct clock call "
                    f"'{func.id}()' ({direct_clock_aliases[func.id]}) is forbidden in domain/"
                )

    return violations


def test_domain_package_is_hexagonal_pure() -> None:
    files = _iter_python_files(DOMAIN_DIR)
    assert files, f"Expected Python files in {DOMAIN_DIR}"

    all_violations: list[str] = []
    for file_path in files:
        source = file_path.read_text(encoding="utf-8")
        rel = file_path.relative_to(PROJECT_ROOT).as_posix()
        all_violations.extend(check_source_purity(source, layer="domain", filename=rel))

    assert not all_violations, "Hexagonal purity violations in domain/:\n" + "\n".join(
        all_violations
    )


def test_ports_package_is_hexagonal_pure() -> None:
    files = _iter_python_files(PORTS_DIR)
    assert files, f"Expected Python files in {PORTS_DIR}"

    all_violations: list[str] = []
    for file_path in files:
        source = file_path.read_text(encoding="utf-8")
        rel = file_path.relative_to(PROJECT_ROOT).as_posix()
        all_violations.extend(check_source_purity(source, layer="ports", filename=rel))

    assert not all_violations, "Hexagonal purity violations in ports/:\n" + "\n".join(
        all_violations
    )


@pytest.mark.parametrize(
    "snippet",
    [
        "import cv2\n",
        "from mediapipe.tasks.python import vision\n",
        "import numpy as np\n",
        "import pycaw\n",
        "import comtypes\n",
        "import ctypes\n",
        "from fastapi import FastAPI\n",
        "import uvicorn\n",
        "from pydantic import BaseModel\n",
        "import pystray\n",
        "from PIL import Image\n",
        "import winrt\n",
        "from gesture_media_panel.adapters.vision import opencv_camera\n",
        "from gesture_media_panel.application import vision_orchestrator\n",
        "from gesture_media_panel.ports import vision\n",
        "import time\nx = time.monotonic()\n",
        "import time as t\nx = t.time()\n",
        "from time import monotonic as mono\nx = mono()\n",
    ],
)
def test_purity_checker_detects_domain_violations(snippet: str) -> None:
    violations = check_source_purity(snippet, layer="domain", filename="synthetic.py")
    assert violations, f"Expected purity violation for snippet:\n{snippet}"


def test_purity_checker_allows_pure_stdlib_domain_and_ports() -> None:
    domain_code = (
        "from __future__ import annotations\n"
        "from collections import deque\n"
        "from dataclasses import dataclass\n"
        "from enum import Enum\n"
        "import math\n"
        "from typing import Mapping\n"
    )
    ports_code = (
        "from __future__ import annotations\n"
        "from typing import Protocol, runtime_checkable\n"
        "from gesture_media_panel.domain.models import AppConfig\n"
    )
    assert check_source_purity(domain_code, layer="domain") == []
    assert check_source_purity(ports_code, layer="ports") == []

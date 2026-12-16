"""Package CLI entrypoint (`python -m gesture_media_panel`) and frozen worker dispatcher."""

from __future__ import annotations

import sys
from collections.abc import Sequence

from gesture_media_panel.runtime_guard import (
    ensure_stdio_streams as _ensure_stdio_streams,
)
from gesture_media_panel.runtime_guard import (
    ensure_supported_python,
)

_ensure_stdio_streams()


def _strip_flag(args: Sequence[str], flag: str) -> list[str]:
    items = list(args)
    idx = items.index(flag)
    return items[:idx] + items[idx + 1 :]


def _dispatch_internal_worker(argv: Sequence[str]) -> int | None:
    """Dispatch frozen/PyInstaller internal worker flags before importing the main app."""
    if "--worker-stt" in argv:
        remaining = _strip_flag(argv, "--worker-stt")
        from gesture_media_panel.adapters.voice.stt_worker import main as stt_worker_main

        return int(stt_worker_main(remaining))

    if "--worker-wakeword" in argv:
        remaining = _strip_flag(argv, "--worker-wakeword")
        from gesture_media_panel.adapters.voice.wakeword_worker import (
            main as wakeword_worker_main,
        )

        return int(wakeword_worker_main(remaining))

    if "--worker-bubble" in argv:
        remaining = _strip_flag(argv, "--worker-bubble")
        from gesture_media_panel.adapters.desktop.numbana_bubble import (
            main as bubble_worker_main,
        )

        return int(bubble_worker_main(remaining))

    return None


def _has_self_check_flag(args: Sequence[str]) -> bool:
    return any(arg == "--self-check" or arg.startswith("--self-check=") for arg in args)


def _run(argv: Sequence[str] | None = None) -> int:
    _ensure_stdio_streams()
    raw_argv = list(sys.argv[1:]) if argv is None else list(argv)

    worker_exit = _dispatch_internal_worker(raw_argv)
    if worker_exit is not None:
        return worker_exit

    # Always enforce Python >=3.10,<3.13 before importing mediapipe or adapters.
    ensure_supported_python()

    try:
        from gesture_media_panel.main import main
    except ModuleNotFoundError as exc:
        if exc.name == "gesture_media_panel.main":
            raise RuntimeError(
                "Application entrypoint `gesture_media_panel.main` is not yet implemented."
            ) from exc
        raise

    if (
        getattr(sys, "frozen", False)
        and not _has_self_check_flag(raw_argv)
        and "--bubble" not in raw_argv
        and "--headless" not in raw_argv
        and "-h" not in raw_argv
        and "--help" not in raw_argv
    ):
        raw_argv = ["--bubble", *raw_argv]

    result = main(raw_argv)
    return int(result) if isinstance(result, int) else 0


def main_bubble(argv: Sequence[str] | None = None) -> int:
    """Console script entrypoint (`numbana`) launching floating bubble UI mode."""
    _ensure_stdio_streams()
    extra_args = list(sys.argv[1:]) if argv is None else list(argv)

    worker_exit = _dispatch_internal_worker(extra_args)
    if worker_exit is not None:
        return worker_exit

    ensure_supported_python()
    from gesture_media_panel.main import main

    if (
        _has_self_check_flag(extra_args)
        or "--bubble" in extra_args
        or "-h" in extra_args
        or "--help" in extra_args
    ):
        bubble_argv = extra_args
    else:
        bubble_argv = ["--bubble", *extra_args]
    result = main(bubble_argv)
    return int(result) if isinstance(result, int) else 0


if __name__ == "__main__":
    try:
        raise SystemExit(_run())
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1) from None

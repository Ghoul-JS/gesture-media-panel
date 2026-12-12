"""Package CLI entrypoint (`python -m gesture_media_panel`)."""

from __future__ import annotations

import sys

from gesture_media_panel.runtime_guard import ensure_supported_python


def _run() -> int:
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

    result = main()
    return int(result) if isinstance(result, int) else 0


if __name__ == "__main__":
    try:
        raise SystemExit(_run())
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1) from None

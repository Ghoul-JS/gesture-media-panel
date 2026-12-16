"""Pure Pillow generator for the Numbana desktop orb icon and Windows .ico asset."""

from __future__ import annotations

import math
import os
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

_ICO_SIZES: tuple[tuple[int, int], ...] = (
    (256, 256),
    (128, 128),
    (64, 64),
    (48, 48),
    (32, 32),
    (16, 16),
)

_OBSIDIAN_BG: tuple[int, int, int, int] = (11, 15, 24, 255)  # #0b0f18
_CYAN_RGB: tuple[int, int, int] = (34, 211, 238)  # #22d3ee
_VIOLET_RGB: tuple[int, int, int] = (168, 85, 247)  # #a855f7
_MONOGRAM_WHITE: tuple[int, int, int, int] = (248, 250, 252, 255)  # #f8fafc


def _build_diagonal_gradient(size: int) -> Image.Image:
    """Create a smooth cyan (#22d3ee) -> violet (#a855f7) diagonal RGBA gradient."""
    grid = 32
    grad = Image.new("RGBA", (grid, grid))
    px = grad.load()
    assert px is not None
    denom = float(2 * (grid - 1))
    for y in range(grid):
        for x in range(grid):
            t = (x + y) / denom
            r = int(round(_CYAN_RGB[0] + (_VIOLET_RGB[0] - _CYAN_RGB[0]) * t))
            g = int(round(_CYAN_RGB[1] + (_VIOLET_RGB[1] - _CYAN_RGB[1]) * t))
            b = int(round(_CYAN_RGB[2] + (_VIOLET_RGB[2] - _CYAN_RGB[2]) * t))
            px[x, y] = (r, g, b, 255)
    return grad.resize((size, size), resample=Image.Resampling.BILINEAR)


def _draw_geometric_n(draw: ImageDraw.ImageDraw, size: int) -> None:
    """Draw a bold, balanced geometric 'N' monogram centered inside the orb."""
    left_x = size * 0.34
    right_x = size * 0.66
    top_y = size * 0.31
    bottom_y = size * 0.69
    stroke = max(4.0, size * 0.088)
    half_s = stroke / 2.0

    # Left vertical bar
    draw.rounded_rectangle(
        (left_x - half_s, top_y, left_x + half_s, bottom_y),
        radius=half_s,
        fill=_MONOGRAM_WHITE,
    )
    # Right vertical bar
    draw.rounded_rectangle(
        (right_x - half_s, top_y, right_x + half_s, bottom_y),
        radius=half_s,
        fill=_MONOGRAM_WHITE,
    )

    # Diagonal bar connecting top of left bar to bottom of right bar
    dx = right_x - left_x
    dy = (bottom_y - half_s) - (top_y + half_s)
    length = math.hypot(dx, dy)
    nx = -dy / length * (stroke * 0.48)
    ny = dx / length * (stroke * 0.48)

    p1 = (left_x, top_y + half_s)
    p2 = (right_x, bottom_y - half_s)
    polygon = [
        (p1[0] + nx, p1[1] + ny),
        (p2[0] + nx, p2[1] + ny),
        (p2[0] - nx, p2[1] - ny),
        (p1[0] - nx, p1[1] - ny),
    ]
    draw.polygon(polygon, fill=_MONOGRAM_WHITE)


def generate_numbana_icon_image(size: int = 256) -> Image.Image:
    """Generate a crisp circular Obsidian Numbana orb RGBA image via pure Pillow."""
    target = int(size)
    if target <= 0:
        raise ValueError(f"size must be a positive integer, got {size!r}")

    # Supersample for clean antialiasing at both large and small icon resolutions
    work = max(256, min(1024, target * 2))
    canvas = Image.new("RGBA", (work, work), (0, 0, 0, 0))
    gradient = _build_diagonal_gradient(work)

    # 1. Soft ambient outer glow halo around the cyan-to-violet ring
    glow_pad = int(work * 0.08)
    ring_width = max(8, int(work * 0.082))
    glow_mask = Image.new("L", (work, work), 0)
    glow_draw = ImageDraw.Draw(glow_mask)
    glow_draw.ellipse(
        (glow_pad, glow_pad, work - glow_pad - 1, work - glow_pad - 1),
        outline=175,
        width=int(ring_width * 1.45),
    )
    glow_mask = glow_mask.filter(ImageFilter.GaussianBlur(radius=max(2.0, work * 0.032)))
    glow_layer = Image.new("RGBA", (work, work), (0, 0, 0, 0))
    glow_layer.paste(gradient, (0, 0), mask=glow_mask)
    canvas = Image.alpha_composite(canvas, glow_layer)

    # 2. Inner Obsidian orb disc (#0b0f18)
    orb_pad = int(work * 0.095)
    body_layer = Image.new("RGBA", (work, work), (0, 0, 0, 0))
    body_draw = ImageDraw.Draw(body_layer)
    body_draw.ellipse(
        (orb_pad, orb_pad, work - orb_pad - 1, work - orb_pad - 1),
        fill=_OBSIDIAN_BG,
    )

    # Subtle glass top highlight inside the orb
    sheen_mask = Image.new("L", (work, work), 0)
    sheen_draw = ImageDraw.Draw(sheen_mask)
    sheen_draw.ellipse(
        (
            int(work * 0.20),
            int(work * 0.14),
            int(work * 0.80),
            int(work * 0.56),
        ),
        fill=36,
    )
    sheen_mask = sheen_mask.filter(ImageFilter.GaussianBlur(radius=max(2.0, work * 0.04)))
    sheen_layer = Image.new("RGBA", (work, work), (226, 232, 240, 255))
    sheen_clipped = Image.new("RGBA", (work, work), (0, 0, 0, 0))
    sheen_clipped.paste(sheen_layer, (0, 0), mask=sheen_mask)
    # Clip sheen strictly to the orb interior
    interior_mask = Image.new("L", (work, work), 0)
    ImageDraw.Draw(interior_mask).ellipse(
        (orb_pad, orb_pad, work - orb_pad - 1, work - orb_pad - 1),
        fill=255,
    )
    sheen_final = Image.new("RGBA", (work, work), (0, 0, 0, 0))
    sheen_final.paste(sheen_clipped, (0, 0), mask=interior_mask)
    body_layer = Image.alpha_composite(body_layer, sheen_final)
    canvas = Image.alpha_composite(canvas, body_layer)

    # 3. Crisp cyan-to-violet glowing ring on top of the orb rim
    ring_mask = Image.new("L", (work, work), 0)
    ImageDraw.Draw(ring_mask).ellipse(
        (orb_pad, orb_pad, work - orb_pad - 1, work - orb_pad - 1),
        outline=255,
        width=ring_width,
    )
    ring_layer = Image.new("RGBA", (work, work), (0, 0, 0, 0))
    ring_layer.paste(gradient, (0, 0), mask=ring_mask)
    canvas = Image.alpha_composite(canvas, ring_layer)

    # 4. Crisp geometric white 'N' monogram in the center
    mono_layer = Image.new("RGBA", (work, work), (0, 0, 0, 0))
    _draw_geometric_n(ImageDraw.Draw(mono_layer), work)
    canvas = Image.alpha_composite(canvas, mono_layer)

    if work != target:
        canvas = canvas.resize((target, target), resample=Image.Resampling.LANCZOS)
    return canvas


def default_numbana_ico_path() -> Path:
    """Return the default Windows %LOCALAPPDATA%\\Numbana\\numbana.ico location."""
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        return Path(local_app_data) / "Numbana" / "numbana.ico"
    return Path.home() / "AppData" / "Local" / "Numbana" / "numbana.ico"


def ensure_numbana_ico(target_path: Path | None = None) -> Path:
    """Ensure a multi-resolution Windows .ico file exists at target_path and return its Path."""
    path = Path(target_path) if target_path is not None else default_numbana_ico_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    base_icon = generate_numbana_icon_image(size=256)
    base_icon.save(path, format="ICO", sizes=list(_ICO_SIZES))
    return path

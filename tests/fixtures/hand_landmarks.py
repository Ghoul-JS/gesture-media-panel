"""Deterministic 21-landmark hand fixtures and HandFrame sequence builders (GES-REQ-01, 02)."""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from typing import Literal

from gesture_media_panel.domain.events import HandFrame
from gesture_media_panel.domain.geometry import (
    INDEX_DIP,
    INDEX_MCP,
    INDEX_PIP,
    INDEX_TIP,
    MIDDLE_DIP,
    MIDDLE_MCP,
    MIDDLE_PIP,
    MIDDLE_TIP,
    PALM_CENTER_INDICES,
    PINKY_DIP,
    PINKY_MCP,
    PINKY_PIP,
    PINKY_TIP,
    RING_DIP,
    RING_MCP,
    RING_PIP,
    RING_TIP,
    THUMB_CMC,
    THUMB_IP,
    THUMB_MCP,
    THUMB_TIP,
    WRIST,
    palm_center,
)
from gesture_media_panel.domain.models import Landmark2D

_BASE_PALM_SCALE = 0.20
_BASE_PIP_DIST = 0.22


def _build_hand(
    *,
    center: tuple[float, float] = (0.5, 0.5),
    scale: float = 1.0,
    finger_ratios: tuple[float, float, float, float] = (1.45, 1.45, 1.45, 1.45),
    pinch_ratio_target: float = 0.75,
    victory_spread_target: float | None = None,
) -> tuple[Landmark2D, ...]:
    """Build an exact 21-landmark hand at ``center`` with ``palm_scale == 0.20 * scale``."""
    pts: list[tuple[float, float]] = [(0.0, 0.0)] * 21

    palm_s = _BASE_PALM_SCALE * scale
    pip_d = _BASE_PIP_DIST * scale

    # Rigid palm anchors (WRIST[0] to MIDDLE_MCP[9] distance is exactly 0.20 * scale)
    wrist = (0.0, 0.10 * scale)
    pts[WRIST] = wrist
    pts[INDEX_MCP] = (-0.06 * scale, -0.09 * scale)
    pts[MIDDLE_MCP] = (0.0, -0.10 * scale)
    pts[RING_MCP] = (0.05 * scale, -0.09 * scale)
    pts[PINKY_MCP] = (0.09 * scale, -0.07 * scale)

    # Default upward finger ray angles (radians, -pi/2 is straight up in screen coords)
    if victory_spread_target is not None:
        tip_r = finger_ratios[0] * pip_d
        half_chord = 0.5 * victory_spread_target * palm_s
        sin_val = min(max(half_chord / max(tip_r, 1e-6), 0.0), 0.999)
        half_angle = math.asin(sin_val)
        index_angle = -math.pi / 2.0 - half_angle
        middle_angle = -math.pi / 2.0 + half_angle
    else:
        index_angle = -math.pi / 2.0 - 0.22
        middle_angle = -math.pi / 2.0
    ring_angle = -math.pi / 2.0 + 0.18
    pinky_angle = -math.pi / 2.0 + 0.36

    finger_specs = (
        (INDEX_PIP, INDEX_DIP, INDEX_TIP, finger_ratios[0], index_angle),
        (MIDDLE_PIP, MIDDLE_DIP, MIDDLE_TIP, finger_ratios[1], middle_angle),
        (RING_PIP, RING_DIP, RING_TIP, finger_ratios[2], ring_angle),
        (PINKY_PIP, PINKY_DIP, PINKY_TIP, finger_ratios[3], pinky_angle),
    )

    for pip_idx, dip_idx, tip_idx, ratio, angle in finger_specs:
        ux = math.cos(angle)
        uy = math.sin(angle)
        tip_d = ratio * pip_d
        dip_d = 0.5 * (pip_d + tip_d)
        pts[pip_idx] = (wrist[0] + ux * pip_d, wrist[1] + uy * pip_d)
        pts[dip_idx] = (wrist[0] + ux * dip_d, wrist[1] + uy * dip_d)
        pts[tip_idx] = (wrist[0] + ux * tip_d, wrist[1] + uy * tip_d)

    # Thumb positioned relative to INDEX_TIP so pinch_ratio equals pinch_ratio_target exactly
    index_tip = pts[INDEX_TIP]
    thumb_tip = (index_tip[0] - pinch_ratio_target * palm_s, index_tip[1])
    pts[THUMB_CMC] = (wrist[0] - 0.05 * scale, wrist[1] - 0.03 * scale)
    pts[THUMB_MCP] = (wrist[0] - 0.09 * scale, wrist[1] - 0.08 * scale)
    pts[THUMB_IP] = (
        0.5 * (pts[THUMB_MCP][0] + thumb_tip[0]),
        0.5 * (pts[THUMB_MCP][1] + thumb_tip[1]),
    )
    pts[THUMB_TIP] = thumb_tip

    # Shift all 21 points so palm_center == center exactly
    raw_cx = sum(pts[idx][0] for idx in PALM_CENTER_INDICES) / float(len(PALM_CENTER_INDICES))
    raw_cy = sum(pts[idx][1] for idx in PALM_CENTER_INDICES) / float(len(PALM_CENTER_INDICES))
    shift_x = center[0] - raw_cx
    shift_y = center[1] - raw_cy

    return tuple(Landmark2D(x=px + shift_x, y=py + shift_y, z=0.0) for px, py in pts)


def make_open_palm(
    *,
    center: tuple[float, float] = (0.5, 0.5),
    scale: float = 1.0,
) -> tuple[Landmark2D, ...]:
    """Generate an OPEN_PALM (all 4 main fingers extended, pinch open)."""
    return _build_hand(
        center=center,
        scale=scale,
        finger_ratios=(1.45, 1.45, 1.45, 1.45),
        pinch_ratio_target=0.80,
    )


def make_pinch_hand(
    *,
    center: tuple[float, float] = (0.5, 0.5),
    scale: float = 1.0,
    pinch_ratio: float = 0.25,
) -> tuple[Landmark2D, ...]:
    """Generate a PINCH_DRAG posture with exact normalized pinch_ratio."""
    return _build_hand(
        center=center,
        scale=scale,
        finger_ratios=(1.25, 1.40, 1.40, 1.40),
        pinch_ratio_target=pinch_ratio,
    )


def make_victory_hand(
    *,
    center: tuple[float, float] = (0.5, 0.5),
    scale: float = 1.0,
    spread_ratio: float = 0.35,
) -> tuple[Landmark2D, ...]:
    """Generate a VICTORY (PEACE) posture with exact normalized index-middle spread."""
    return _build_hand(
        center=center,
        scale=scale,
        finger_ratios=(1.45, 1.45, 0.70, 0.70),
        pinch_ratio_target=0.75,
        victory_spread_target=spread_ratio,
    )


def make_closed_fist(
    *,
    center: tuple[float, float] = (0.5, 0.5),
    scale: float = 1.0,
) -> tuple[Landmark2D, ...]:
    """Generate a CLOSED_FIST posture (4 main fingers folded, thumb separated from index tip)."""
    return _build_hand(
        center=center,
        scale=scale,
        finger_ratios=(0.70, 0.70, 0.70, 0.70),
        pinch_ratio_target=0.65,
    )


def make_neutral_hand(
    *,
    center: tuple[float, float] = (0.5, 0.5),
    scale: float = 1.0,
) -> tuple[Landmark2D, ...]:
    """Generate a neutral unclassified posture (only index extended; pinch open)."""
    return _build_hand(
        center=center,
        scale=scale,
        finger_ratios=(1.40, 0.75, 0.75, 0.75),
        pinch_ratio_target=0.75,
    )


def make_hand_with_finger_ratios(
    *,
    index: float = 1.45,
    middle: float = 1.45,
    ring: float = 1.45,
    pinky: float = 1.45,
    center: tuple[float, float] = (0.5, 0.5),
    scale: float = 1.0,
    pinch_ratio: float = 0.75,
    spread_ratio: float | None = None,
) -> tuple[Landmark2D, ...]:
    """Generate a hand with exact per-finger radial extension ratios."""
    return _build_hand(
        center=center,
        scale=scale,
        finger_ratios=(index, middle, ring, pinky),
        pinch_ratio_target=pinch_ratio,
        victory_spread_target=spread_ratio,
    )


def make_degenerate_hand(point: tuple[float, float] = (0.5, 0.5)) -> tuple[Landmark2D, ...]:
    """Generate a degenerate 21-landmark tuple where all points coincide (palm_scale == 0)."""
    return tuple(Landmark2D(x=point[0], y=point[1], z=0.0) for _ in range(21))


def scale_hand(
    landmarks: Sequence[Landmark2D],
    factor: float,
    *,
    origin: tuple[float, float] | None = None,
) -> tuple[Landmark2D, ...]:
    """Uniformly scale all 21 landmarks around ``origin`` (default: palm center)."""
    ox, oy = origin if origin is not None else palm_center(landmarks)
    return tuple(
        Landmark2D(
            x=ox + (lm.x - ox) * factor,
            y=oy + (lm.y - oy) * factor,
            z=lm.z * factor,
        )
        for lm in landmarks
    )


def translate_hand(
    landmarks: Sequence[Landmark2D],
    dx: float,
    dy: float,
) -> tuple[Landmark2D, ...]:
    """Translate all 21 landmarks by (dx, dy)."""
    return tuple(Landmark2D(x=lm.x + dx, y=lm.y + dy, z=lm.z) for lm in landmarks)


def make_hand_frame(
    landmarks: Sequence[Landmark2D] | None,
    *,
    timestamp_ms: int,
    frame_id: int = 1,
    handedness: Literal["Left", "Right", "Unknown"] = "Right",
    confidence: float = 0.95,
    mirrored: bool = True,
    fps_actual: float = 30.0,
) -> HandFrame:
    """Create a HandFrame from 21 landmarks or an absent-hand frame when landmarks is None."""
    if landmarks is None:
        return HandFrame(
            frame_id=frame_id,
            timestamp_ms=timestamp_ms,
            hand_present=False,
            landmarks=(),
            handedness="Unknown",
            confidence=0.0,
            mirrored=mirrored,
            fps_actual=fps_actual,
        )
    return HandFrame(
        frame_id=frame_id,
        timestamp_ms=timestamp_ms,
        hand_present=True,
        landmarks=tuple(landmarks),
        handedness=handedness,
        confidence=confidence,
        mirrored=mirrored,
        fps_actual=fps_actual,
    )


def make_frame_sequence(
    landmark_factory: Callable[[int, int], Sequence[Landmark2D] | None],
    *,
    start_ms: int,
    duration_ms: int,
    fps: int = 30,
    start_frame_id: int = 1,
) -> list[HandFrame]:
    """Build a deterministic HandFrame sequence over [start_ms, start_ms + duration_ms]."""
    step_ms = 1000.0 / float(fps)
    frames: list[HandFrame] = []
    idx = 0
    while True:
        ts = start_ms + round(idx * step_ms)
        landmarks = landmark_factory(idx, ts)
        frames.append(
            make_hand_frame(
                landmarks,
                timestamp_ms=ts,
                frame_id=start_frame_id + idx,
                fps_actual=float(fps),
            )
        )
        if ts >= start_ms + duration_ms:
            break
        idx += 1
    return frames


def make_swipe_sequence(
    direction: Literal["right", "left"],
    *,
    start_ms: int = 1000,
    duration_ms: int = 220,
    fps: int = 30,
    start_x: float | None = None,
    end_x: float | None = None,
    start_y: float = 0.50,
    end_y: float = 0.52,
    start_frame_id: int = 1,
) -> list[HandFrame]:
    """Build a smooth horizontal swipe HandFrame sequence using a neutral hand posture."""
    sx = start_x if start_x is not None else (0.35 if direction == "right" else 0.65)
    ex = end_x if end_x is not None else (0.58 if direction == "right" else 0.42)

    def _factory(_idx: int, ts: int) -> tuple[Landmark2D, ...]:
        progress = min(max((ts - start_ms) / float(max(duration_ms, 1)), 0.0), 1.0)
        cx = sx + (ex - sx) * progress
        cy = start_y + (end_y - start_y) * progress
        return make_neutral_hand(center=(cx, cy))

    return make_frame_sequence(
        _factory,
        start_ms=start_ms,
        duration_ms=duration_ms,
        fps=fps,
        start_frame_id=start_frame_id,
    )


def make_diagonal_sequence(
    *,
    start_ms: int = 1000,
    duration_ms: int = 200,
    fps: int = 30,
    start_pos: tuple[float, float] = (0.40, 0.30),
    end_pos: tuple[float, float] = (0.60, 0.60),
    start_frame_id: int = 1,
) -> list[HandFrame]:
    """Build a diagonal hand trajectory sequence (must be rejected by horizontal dominance)."""

    def _factory(_idx: int, ts: int) -> tuple[Landmark2D, ...]:
        progress = min(max((ts - start_ms) / float(max(duration_ms, 1)), 0.0), 1.0)
        cx = start_pos[0] + (end_pos[0] - start_pos[0]) * progress
        cy = start_pos[1] + (end_pos[1] - start_pos[1]) * progress
        return make_neutral_hand(center=(cx, cy))

    return make_frame_sequence(
        _factory,
        start_ms=start_ms,
        duration_ms=duration_ms,
        fps=fps,
        start_frame_id=start_frame_id,
    )

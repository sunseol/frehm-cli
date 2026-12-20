"""Engine-own NumPy compositor: anchors, keyframes, fade envelopes, crossfades, and Porter-Duff RGBA blending (no FFmpeg)."""

from __future__ import annotations

from fractions import Fraction
from typing import Any, Sequence

import numpy as np

from frehm.errors import FrehmError
from frehm.native import native_blend_onto_rgb24


def resolve_anchor(anchor: str, x: int, y: int, width: int, height: int) -> tuple[int, int]:
    """Resolve top-left (x0, y0) canvas coordinates from anchor point."""
    if anchor == "top_left":
        return x, y
    if anchor == "top_right":
        return x - width, y
    if anchor == "bottom_left":
        return x, y - height
    if anchor == "bottom_right":
        return x - width, y - height
    if anchor == "center":
        return x - width // 2, y - height // 2
    raise FrehmError("FREHM_E_SCHEMA_INVALID", f"Unknown anchor: {anchor!r}")


def evaluate_keyframes(
    keyframes: Sequence[dict[str, Any]],
    local_frame: int,
    *,
    defaults: dict[str, float],
) -> dict[str, float]:
    """Piecewise-linear keyframe interpolation for numeric properties (x, y, opacity, scale)."""
    out = dict(defaults)
    if not keyframes:
        return out
    ordered = sorted(keyframes, key=lambda k: int(k["time_offset_frames"]))
    for prop in list(defaults.keys()):
        pts = [(int(k["time_offset_frames"]), float(k[prop])) for k in ordered if prop in k and k[prop] is not None]
        if not pts:
            continue
        if local_frame <= pts[0][0]:
            out[prop] = pts[0][1]
            continue
        if local_frame >= pts[-1][0]:
            out[prop] = pts[-1][1]
            continue
        for i in range(len(pts) - 1):
            t0, v0 = pts[i]
            t1, v1 = pts[i + 1]
            if t0 <= local_frame <= t1:
                if t1 == t0:
                    out[prop] = v1
                else:
                    f0 = Fraction(v0).limit_denominator(1_000_000)
                    f1 = Fraction(v1).limit_denominator(1_000_000)
                    exact = f0 + (f1 - f0) * Fraction(local_frame - t0, t1 - t0)
                    out[prop] = float(exact)
                break
    return out


def compute_fade_opacity(
    local_frame: int,
    duration_frames: int,
    fade_in_frames: int = 0,
    fade_out_frames: int = 0,
    *,
    fade_in_offset_frames: int = 0,
    fade_out_tail_frames: int = 0,
) -> float:
    """Compute smooth linear fade-in / fade-out opacity multiplier in [0.0, 1.0] (split-invariant)."""
    mult = 1.0
    if fade_in_frames > 0:
        eff_in = local_frame + max(0, int(fade_in_offset_frames))
        if eff_in < fade_in_frames:
            mult = min(mult, (eff_in + 1) / float(fade_in_frames + 1))
    if fade_out_frames > 0 and duration_frames > 0:
        rem = (duration_frames - 1 - local_frame) + max(0, int(fade_out_tail_frames))
        if rem < fade_out_frames:
            mult = min(mult, (rem + 1) / float(fade_out_frames + 1))
    return max(0.0, min(1.0, mult))


def blend_rgba_onto_rgb(
    canvas_rgb: np.ndarray,
    overlay: np.ndarray,
    x0: int,
    y0: int,
    *,
    opacity: float = 1.0,
) -> None:
    """In-place Porter-Duff Source-Over composite of RGB or RGBA overlay onto RGB24 canvas."""
    if opacity <= 0.0:
        return
    if native_blend_onto_rgb24(canvas_rgb, overlay, int(x0), int(y0), opacity=float(opacity)):
        return
    ch, cw = canvas_rgb.shape[0], canvas_rgb.shape[1]
    oh, ow = overlay.shape[0], overlay.shape[1]

    # Compute clipped intersection between canvas and overlay
    cx0 = max(0, x0)
    cy0 = max(0, y0)
    cx1 = min(cw, x0 + ow)
    cy1 = min(ch, y0 + oh)
    if cx1 <= cx0 or cy1 <= cy0:
        return

    ox0 = cx0 - x0
    oy0 = cy0 - y0
    ox1 = ox0 + (cx1 - cx0)
    oy1 = oy0 + (cy1 - cy0)

    fg_patch = overlay[oy0:oy1, ox0:ox1]
    op_clamped = max(0.0, min(1.0, float(opacity)))

    if fg_patch.shape[2] == 3:
        if op_clamped >= 0.9999:
            canvas_rgb[cy0:cy1, cx0:cx1] = fg_patch
            return
        a_u16 = int(round(op_clamped * 255.0))
        inv = 255 - a_u16
        dst = canvas_rgb[cy0:cy1, cx0:cx1].astype(np.uint16)
        src = fg_patch.astype(np.uint16)
        canvas_rgb[cy0:cy1, cx0:cx1] = ((src * a_u16 + dst * inv + 127) // 255).astype(np.uint8)
        return

    # RGBA overlay
    alpha = fg_patch[:, :, 3]
    if op_clamped < 0.9999:
        alpha = np.clip(np.rint(alpha.astype(np.float32) * op_clamped), 0, 255).astype(np.uint8)

    if int(alpha.min()) == 255:
        canvas_rgb[cy0:cy1, cx0:cx1] = fg_patch[:, :, :3]
        return
    if int(alpha.max()) == 0:
        return

    a = alpha.astype(np.uint16)[:, :, None]
    inv = 255 - a
    dst = canvas_rgb[cy0:cy1, cx0:cx1].astype(np.uint16)
    src = fg_patch[:, :, :3].astype(np.uint16)
    canvas_rgb[cy0:cy1, cx0:cx1] = ((src * a + dst * inv + 127) // 255).astype(np.uint8)


def crossfade_rgb(frame_a: np.ndarray, frame_b: np.ndarray, progress: float) -> np.ndarray:
    """Linear crossfade blend between equal-shaped RGB24 frames (progress in [0.0, 1.0])."""
    p = max(0.0, min(1.0, float(progress)))
    if p <= 0.0:
        return frame_a
    if p >= 1.0:
        return frame_b
    w_b = int(round(p * 255.0))
    w_a = 255 - w_b
    return ((frame_a.astype(np.uint16) * w_a + frame_b.astype(np.uint16) * w_b + 127) // 255).astype(np.uint8)

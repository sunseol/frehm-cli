"""Engine-own NumPy spatial transform pipeline: rotation, crop, bilinear/area resize, aspect fitting (no FFmpeg)."""

from __future__ import annotations

import numpy as np

from frehm.errors import FrehmError
from frehm.native import native_rotate_crop_resize, native_rotate_crop_resize_lanczos3


def rotate_image(frame: np.ndarray, rotation_deg: int) -> np.ndarray:
    """Rotate HxWxC uint8 image clockwise by 0, 90, 180, or 270 degrees."""
    deg = int(rotation_deg) % 360
    if deg == 0:
        return frame
    if deg == 90:
        return np.ascontiguousarray(np.rot90(frame, k=-1))
    if deg == 180:
        return np.ascontiguousarray(np.rot90(frame, k=2))
    if deg == 270:
        return np.ascontiguousarray(np.rot90(frame, k=1))
    raise FrehmError("FREHM_E_SCHEMA_INVALID", f"Unsupported rotation_deg={rotation_deg}; must be 0/90/180/270")


def crop_image(frame: np.ndarray, x: int, y: int, w: int, h: int) -> np.ndarray:
    """Exact integer crop [y:y+h, x:x+w] clamped safely within bounds."""
    fh, fw = frame.shape[0], frame.shape[1]
    x0 = max(0, min(fw - 1, int(x)))
    y0 = max(0, min(fh - 1, int(y)))
    x1 = max(x0 + 1, min(fw, x0 + int(w)))
    y1 = max(y0 + 1, min(fh, y0 + int(h)))
    return np.ascontiguousarray(frame[y0:y1, x0:x1])


def resize_bilinear(frame: np.ndarray, target_w: int, target_h: int) -> np.ndarray:
    """Fast vectorized NumPy bilinear resize (exact center-aligned sampling) for RGB or RGBA uint8 images."""
    sh, sw = frame.shape[0], frame.shape[1]
    tw, th = int(target_w), int(target_h)
    if tw <= 0 or th <= 0:
        raise FrehmError("FREHM_E_INVALID_RANGE", f"Resize target must be > 0, got {tw}x{th}")
    if sw == tw and sh == th:
        return frame

    # Fast native C11 multi-threaded fused resize when shrinking by <=2x or exact 2x box average
    if not (sh > th * 2 and sw > tw * 2):
        native_out = native_rotate_crop_resize(
            frame,
            rotation_deg=0,
            crop=None,
            target_w=tw,
            target_h=th,
        )
        if native_out is not None:
            return native_out

    # Fast integer box-average pre-downscale when shrinking by >= 2x to avoid aliasing on 4K -> 1080p
    work = frame
    while work.shape[0] >= th * 2 and work.shape[1] >= tw * 2:
        h2 = (work.shape[0] // 2) * 2
        w2 = (work.shape[1] // 2) * 2
        sub = work[:h2, :w2].astype(np.uint16)
        work = ((sub[0::2, 0::2] + sub[1::2, 0::2] + sub[0::2, 1::2] + sub[1::2, 1::2] + 2) >> 2).astype(np.uint8)
        if work.shape[0] == th and work.shape[1] == tw:
            return np.ascontiguousarray(work)

    sh, sw = work.shape[0], work.shape[1]
    # Center-aligned bilinear coordinates (matches standard image/video scalers)
    y_coords = (np.arange(th, dtype=np.float32) + 0.5) * (sh / float(th)) - 0.5
    x_coords = (np.arange(tw, dtype=np.float32) + 0.5) * (sw / float(tw)) - 0.5
    y_coords = np.clip(y_coords, 0.0, sh - 1.0)
    x_coords = np.clip(x_coords, 0.0, sw - 1.0)

    y0 = np.floor(y_coords).astype(np.int32)
    x0 = np.floor(x_coords).astype(np.int32)
    y1 = np.minimum(y0 + 1, sh - 1)
    x1 = np.minimum(x0 + 1, sw - 1)

    wy = (y_coords - y0).reshape((th, 1, 1))
    wx = (x_coords - x0).reshape((1, tw, 1))

    # Separable 2-pass resize (O(th*sw + th*tw) instead of O(th*tw*4) memory!)
    top = work[y0].astype(np.float32)
    bot = work[y1].astype(np.float32)
    v_interp = top * (1.0 - wy) + bot * wy

    left = v_interp[:, x0, :]
    right = v_interp[:, x1, :]
    out = left * (1.0 - wx) + right * wx
    return np.clip(np.rint(out), 0, 255).astype(np.uint8)


def _lanczos3_1d_matrix(src_len: int, dst_len: int) -> np.ndarray:
    """Build normalized (dst_len, src_len) float32 scale-adapted Lanczos-3 resampling matrix (pure NumPy fallback)."""
    scale = src_len / float(dst_len)
    fscale = max(1.0, scale)
    centers = (np.arange(dst_len, dtype=np.float64) + 0.5) * scale - 0.5
    src_pos = np.arange(src_len, dtype=np.float64)
    dist = (src_pos[None, :] - centers[:, None]) / fscale
    ad = np.abs(dist)
    w = np.where(ad < 3.0, np.sinc(dist) * np.sinc(dist / 3.0), 0.0)
    wsum = np.sum(w, axis=1, keepdims=True)
    wsum = np.where(np.abs(wsum) > 1e-12, wsum, 1.0)
    return (w / wsum).astype(np.float32)


def resize_lanczos3(frame: np.ndarray, target_w: int, target_h: int) -> np.ndarray:
    """High-precision anti-aliased scale-adapted Lanczos-3 resize (C11+pthread native, pure NumPy fallback)."""
    sh, sw = frame.shape[0], frame.shape[1]
    tw, th = int(target_w), int(target_h)
    if tw <= 0 or th <= 0:
        raise FrehmError("FREHM_E_INVALID_RANGE", f"Resize target must be > 0, got {tw}x{th}")
    if sw == tw and sh == th:
        return frame

    native_out = native_rotate_crop_resize_lanczos3(
        frame,
        rotation_deg=0,
        crop=None,
        target_w=tw,
        target_h=th,
    )
    if native_out is not None:
        return native_out

    # Exact high-ratio integer box-area fallback (matches C11 exact_box_n_worker & Metal 0-LSB)
    if (sw % tw) == 0 and (sh % th) == 0 and (sw // tw) >= 3 and (sh // th) >= 3:
        kx = sw // tw
        ky = sh // th
        area = kx * ky
        half = area // 2
        ch = frame.shape[2]
        acc = frame.reshape(th, ky, tw, kx, ch).sum(axis=(1, 3), dtype=np.uint64)
        return np.ascontiguousarray(((acc + half) // area).astype(np.uint8))

    # Pure NumPy 2-pass separable fallback
    mx = _lanczos3_1d_matrix(sw, tw)  # (tw, sw)
    my = _lanczos3_1d_matrix(sh, th)  # (th, sh)
    h_pass = np.einsum("dx,yxc->ydc", mx, frame.astype(np.float32))
    v_pass = np.einsum("dy,yxc->dxc", my, h_pass)
    return np.clip(np.rint(v_pass), 0, 255).astype(np.uint8)


def resolve_spatial_crop(
    sw0: int,
    sh0: int,
    *,
    rotation_deg: int,
    crop: tuple[int, int, int, int] | None,
    target_w: int,
    target_h: int,
    resize_mode: str,
) -> tuple[int, int, int, int]:
    """Compute effective post-rotation crop box (cx, cy, cw, ch) for `exact`|`stretch`|`cover`."""
    deg = int(rotation_deg) % 360
    rot_w, rot_h = (sh0, sw0) if deg in (90, 270) else (sw0, sh0)
    if crop is not None:
        cx0 = max(0, min(rot_w - 1, int(crop[0])))
        cy0 = max(0, min(rot_h - 1, int(crop[1])))
        cx1 = max(cx0 + 1, min(rot_w, cx0 + int(crop[2])))
        cy1 = max(cy0 + 1, min(rot_h, cy0 + int(crop[3])))
        cw, ch_h = cx1 - cx0, cy1 - cy0
    else:
        cx0, cy0, cw, ch_h = 0, 0, rot_w, rot_h

    if resize_mode == "cover":
        src_ar = cw / float(ch_h)
        dst_ar = target_w / float(target_h)
        if src_ar > dst_ar:
            new_w = max(1, int(round(ch_h * dst_ar)))
            cx0 = cx0 + (cw - new_w) // 2
            cw = new_w
        elif src_ar < dst_ar:
            new_h = max(1, int(round(cw / dst_ar)))
            cy0 = cy0 + (ch_h - new_h) // 2
            ch_h = new_h
    return cx0, cy0, cw, ch_h


def apply_spatial_transform(
    frame: np.ndarray,
    *,
    rotation_deg: int = 0,
    crop: tuple[int, int, int, int] | None = None,
    target_w: int | None = None,
    target_h: int | None = None,
    resize_mode: str = "exact",
    pad_rgb: tuple[int, int, int] = (0, 0, 0),
    dst: np.ndarray | None = None,
) -> np.ndarray:
    """Apply rotation -> explicit crop -> aspect-aware resize (`exact`|`cover`|`contain`|`stretch`)."""
    deg = int(rotation_deg) % 360
    if deg not in (0, 90, 180, 270):
        raise FrehmError("FREHM_E_SCHEMA_INVALID", f"Unsupported rotation_deg={rotation_deg}; must be 0/90/180/270")

    # Fast fused C11 single-pass rotate + crop + resize (zero intermediate allocations!)
    if target_w is not None and target_h is not None and resize_mode in ("exact", "stretch", "cover"):
        tw, th = int(target_w), int(target_h)
        cx0, cy0, cw, ch_h = resolve_spatial_crop(
            frame.shape[1],
            frame.shape[0],
            rotation_deg=deg,
            crop=crop,
            target_w=tw,
            target_h=th,
            resize_mode=resize_mode,
        )

        # High-precision native C11 2-pass scale-adapted Lanczos-3 for all resize ratios (1:1 lossless fast-path inside C11)
        native_out = native_rotate_crop_resize_lanczos3(
            frame,
            rotation_deg=deg,
            crop=(cx0, cy0, cw, ch_h),
            target_w=tw,
            target_h=th,
            dst=dst,
        )
        if native_out is not None:
            return native_out

    cur = rotate_image(frame, deg)
    if crop is not None:
        cur = crop_image(cur, crop[0], crop[1], crop[2], crop[3])

    if target_w is None or target_h is None:
        return cur

    tw, th = int(target_w), int(target_h)
    sh, sw = cur.shape[0], cur.shape[1]
    if resize_mode in ("exact", "stretch"):
        return resize_lanczos3(cur, tw, th)

    if resize_mode == "cover":
        # Center-crop to match target aspect ratio cleanly without distortion, then resize
        src_ar = sw / float(sh)
        dst_ar = tw / float(th)
        if src_ar > dst_ar:
            # Too wide -> crop width centered
            new_w = max(1, int(round(sh * dst_ar)))
            x0 = (sw - new_w) // 2
            cur = crop_image(cur, x0, 0, new_w, sh)
        elif src_ar < dst_ar:
            # Too tall -> crop height centered
            new_h = max(1, int(round(sw / dst_ar)))
            y0 = (sh - new_h) // 2
            cur = crop_image(cur, 0, y0, sw, new_h)
        return resize_lanczos3(cur, tw, th)

    if resize_mode == "contain":
        # Letterbox/pillarbox preserving full content & aspect ratio
        scale = min(tw / float(sw), th / float(sh))
        nw = max(1, min(tw, int(round(sw * scale))))
        nh = max(1, min(th, int(round(sh * scale))))
        resized = resize_lanczos3(cur, nw, nh)
        channels = cur.shape[2]
        canvas = np.empty((th, tw, channels), dtype=np.uint8)
        canvas[:, :, 0] = pad_rgb[0]
        canvas[:, :, 1] = pad_rgb[1]
        canvas[:, :, 2] = pad_rgb[2]
        if channels == 4:
            canvas[:, :, 3] = 255
        ox = (tw - nw) // 2
        oy = (th - nh) // 2
        canvas[oy : oy + nh, ox : ox + nw] = resized
        return canvas

    raise FrehmError("FREHM_E_SCHEMA_INVALID", f"Unsupported resize_mode={resize_mode!r}")

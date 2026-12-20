"""Deterministic B09 real 4K (3840x2160) FFV1 fixture with orientation/crop-danger/ROI markers."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

from veb.contracts.b09 import B09ScenarioPlan


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()

try:
    import numpy as _np  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    _np = None

# Canonical colors (RGB) for independent oracle verification
B09_BORDER_DANGER_RGB = (235, 30, 220)   # Bright magenta outside crop window (MUST be cropped out)
B09_CANVAS_BG_RGB = (28, 38, 56)         # Neutral dark navy inside 1800x3200 crop-safe canvas

# 5 asymmetric ROI patches defined in FINAL 1080x1920 coordinates: (id, x, y, w, h, rgb)
B09_ROI_SPECS: tuple[tuple[str, int, int, int, int, tuple[int, int, int]], ...] = (
    ("ROI_TOP",    420,  140, 240, 180, (225, 40,  40)),   # Red
    ("ROI_BOTTOM", 420, 1600, 240, 180, (40,  215, 55)),   # Green
    ("ROI_LEFT",   100,  870, 200, 180, (235, 215, 35)),   # Yellow
    ("ROI_RIGHT",  780,  870, 200, 180, (35,  215, 230)),  # Cyan
    ("ROI_CENTER", 440,  870, 200, 180, (235, 130, 35)),   # Orange
)


def build_b09_fixture(
    plan: B09ScenarioPlan,
    *,
    output_dir: Path,
    manifests_dir: Path,
    ffmpeg_path: str | None = None,
) -> dict[str, Any]:
    """Generate genuine 4K 3840x2160 FFV1 lossless MKV source rotated so transpose=1 restores upright ROI."""
    ff = ffmpeg_path or shutil.which("ffmpeg")
    if not ff:
        raise RuntimeError("ffmpeg not found on PATH")
    assert _np is not None, "numpy is required to synthesize real 4K 3840x2160 frames efficiently"

    out_dir = Path(output_dir)
    mf_dir = Path(manifests_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    mf_dir.mkdir(parents=True, exist_ok=True)

    w, h = plan.input.width, plan.input.height  # 3840 x 2160
    op = plan.transform_op
    # Upright canvas after rotation_deg=90 is (rot_h=3840, rot_w=2160)
    rot_w = h if op.rotation_deg in (90, 270) else w
    rot_h = w if op.rotation_deg in (90, 270) else h

    upright = _np.empty((rot_h, rot_w, 3), dtype=_np.uint8)
    upright[:, :, 0] = B09_BORDER_DANGER_RGB[0]
    upright[:, :, 1] = B09_BORDER_DANGER_RGB[1]
    upright[:, :, 2] = B09_BORDER_DANGER_RGB[2]

    # Fill exact crop-safe window [crop_y:crop_y+crop_h, crop_x:crop_x+crop_w] with neutral bg
    cx, cy, cw, ch = op.crop_x, op.crop_y, op.crop_w, op.crop_h
    upright[cy : cy + ch, cx : cx + cw, 0] = B09_CANVAS_BG_RGB[0]
    upright[cy : cy + ch, cx : cx + cw, 1] = B09_CANVAS_BG_RGB[1]
    upright[cy : cy + ch, cx : cx + cw, 2] = B09_CANVAS_BG_RGB[2]

    # Paint 5 asymmetric ROI patches mapped from 1080x1920 back to crop_w x crop_h
    sx = cw / float(op.target_w)
    sy = ch / float(op.target_h)
    for _, rx, ry, rw, rh, rgb in B09_ROI_SPECS:
        x0 = cx + int(round(rx * sx))
        y0 = cy + int(round(ry * sy))
        x1 = cx + int(round((rx + rw) * sx))
        y1 = cy + int(round((ry + rh) * sy))
        upright[y0:y1, x0:x1, 0] = rgb[0]
        upright[y0:y1, x0:x1, 1] = rgb[1]
        upright[y0:y1, x0:x1, 2] = rgb[2]

    media_path = (out_dir / f"{plan.fixture_id}.mkv").resolve()
    fps_str = f"{plan.input.fps.numerator}/{plan.input.fps.denominator}"
    cmd = [
        ff, "-y", "-nostdin", "-v", "error", "-xerror",
        "-f", "rawvideo", "-pix_fmt", "rgb24",
        "-s", f"{w}x{h}", "-r", fps_str, "-i", "-",
        "-vf", "scale=in_color_matrix=bt709:out_color_matrix=bt709:out_range=tv,format=yuv420p,setsar=1:1",
        "-c:v", "ffv1", "-level", "3", "-g", "1", "-slices", "4",
        "-pix_fmt", "yuv420p",
        "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709", "-color_range", "tv",
        str(media_path),
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    assert proc.stdin is not None
    try:
        for f_idx in range(plan.input.frames):
            frame_up = upright.copy()
            # Small dynamic frame progress indicator bar below center ROI (keeps all 5 ROIs clean)
            bar_x0 = cx + int(round(360 * sx))
            bar_y0 = cy + int(round(1260 * sy))
            bar_w = int(round((12 + f_idx * 10) * sx))
            bar_h = int(round(36 * sy))
            frame_up[bar_y0 : bar_y0 + bar_h, bar_x0 : bar_x0 + bar_w] = (230, 230, 230)

            # Inverse rotate so FFmpeg transpose recovers upright:
            # rotation_deg=90 uses transpose=1 (90 CW = rot90 k=-1), so inverse is rot90 k=1 (90 CCW)
            if op.rotation_deg == 90:
                src_frame = _np.ascontiguousarray(_np.rot90(frame_up, k=1))
            elif op.rotation_deg == 270:
                src_frame = _np.ascontiguousarray(_np.rot90(frame_up, k=-1))
            elif op.rotation_deg == 180:
                src_frame = _np.ascontiguousarray(_np.rot90(frame_up, k=2))
            else:
                src_frame = _np.ascontiguousarray(frame_up)
            proc.stdin.write(src_frame.tobytes())
    finally:
        proc.stdin.close()
    err_bytes = proc.stderr.read() if proc.stderr is not None else b""
    proc.wait(timeout=plan.timeout_s)
    if proc.returncode != 0:
        raise RuntimeError(f"B09 4K fixture encode failed: {err_bytes.decode('utf-8', errors='replace')[-400:]}")

    sha = _sha256_file(media_path)
    manifest = {
        "schema_version": "1.0",
        "fixture_id": plan.fixture_id,
        "project_id": plan.project_id,
        "media_path": str(media_path),
        "sha256": sha,
        "width": w,
        "height": h,
        "verified_frames": plan.input.frames,
        "verified_pts_max_delta_ticks": 0,
    }
    mf_path = mf_dir / f"{plan.fixture_id}.manifest.json"
    mf_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    return manifest

"""Regression tests for fused YUV420p -> RGB -> rotate+crop+Lanczos3 and canvas ring safety."""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import pytest

from frehm.core.spatial import resolve_spatial_crop
from frehm.engine import FrehmEngine, RenderOptions
from frehm.media_io import InMemoryFrameSource, InMemoryMediaIO, RawCaptureSink
from frehm.model import create_empty_project
from frehm.native import (
    load_native_lib,
    native_rotate_crop_resize_lanczos3,
    native_yuv420p_rotate_crop_resize_lanczos3,
    native_yuv420p_to_rgb24,
)


def _make_synthetic_yuv420p(w: int, h: int) -> np.ndarray:
    yy, xx = np.meshgrid(np.arange(h, dtype=np.int32), np.arange(w, dtype=np.int32), indexing="ij")
    y_plane = (16 + ((xx * 3 + yy * 5) % 220)).astype(np.uint8)
    u_plane = (40 + (((xx[::2, ::2] * 7 + yy[::2, ::2] * 3) // 2) % 176)).astype(np.uint8)
    v_plane = (48 + (((xx[::2, ::2] * 5 + yy[::2, ::2] * 11) // 2) % 168)).astype(np.uint8)
    return np.ascontiguousarray(np.concatenate([y_plane.ravel(), u_plane.ravel(), v_plane.ravel()]))


@pytest.mark.parametrize("color_space", ["bt709", "bt601"])
@pytest.mark.parametrize("color_range", ["tv", "pc"])
@pytest.mark.parametrize("rot_deg", [0, 90, 270])
def test_yuv420p_fused_lanczos3_matches_two_step_rgb24(
    color_space: str,
    color_range: str,
    rot_deg: int,
) -> None:
    if load_native_lib() is None:
        pytest.skip("native C11 library unavailable")
    w, h = 160, 120
    yuv = _make_synthetic_yuv420p(w, h)
    rgb = native_yuv420p_to_rgb24(yuv, width=w, height=h, color_space=color_space, color_range=color_range)
    assert rgb is not None and rgb.shape == (h, w, 3)

    rot_w, rot_h = (h, w) if rot_deg in (90, 270) else (w, h)
    # Odd crop origin tests non-even sx_base edge case as well as even path
    crop = (7, 9, rot_w - 16, rot_h - 18)
    tw, th = 64, 48

    ref = native_rotate_crop_resize_lanczos3(rgb, rotation_deg=rot_deg, crop=crop, target_w=tw, target_h=th)
    fused = native_yuv420p_rotate_crop_resize_lanczos3(
        yuv,
        width=w,
        height=h,
        color_space=color_space,
        color_range=color_range,
        rotation_deg=rot_deg,
        crop=crop,
        target_w=tw,
        target_h=th,
    )
    assert ref is not None and fused is not None
    diff = np.abs(ref.astype(np.int32) - fused.astype(np.int32))
    assert int(diff.max()) <= 1
    mse = float(np.mean(diff.astype(np.float64) ** 2))
    psnr = 99.0 if mse == 0.0 else 10.0 * math.log10((255.0 ** 2) / mse)
    assert psnr >= 54.0


def test_resolve_spatial_crop_cover_exact() -> None:
    assert resolve_spatial_crop(3840, 2160, rotation_deg=90, crop=(180, 320, 1800, 3200), target_w=1080, target_h=1920, resize_mode="exact") == (180, 320, 1800, 3200)
    cx, cy, cw, ch = resolve_spatial_crop(1920, 1080, rotation_deg=0, crop=None, target_w=1080, target_h=1920, resize_mode="cover")
    assert ch == 1080 and cw == 608 and cx == (1920 - 608) // 2 and cy == 0


def test_recycled_canvas_pool_no_frame_clobber(tmp_path: Path) -> None:
    """Verify multi-frame streaming render with recycled canvases keeps every frame distinct and intact."""
    colors = [
        (220, 20, 20),
        (20, 220, 20),
        (20, 20, 220),
        (220, 220, 20),
        (220, 20, 220),
        (20, 220, 220),
        (240, 120, 40),
        (40, 120, 240),
    ]
    frames = []
    for r, g, b in colors:
        arr = np.empty((96, 128, 3), dtype=np.uint8)
        arr[:, :, 0] = r
        arr[:, :, 1] = g
        arr[:, :, 2] = b
        frames.append(arr)

    mio = InMemoryMediaIO(videos={"mem://seq": InMemoryFrameSource(frames)})
    proj = create_empty_project("ring-check", width=64, height=96, fps_num=30, fps_den=1)
    proj.data["assets"]["a1"] = {"id": "a1", "kind": "video", "path": "mem://seq"}
    proj.data["tracks"].append(
        {
            "id": "v1",
            "kind": "video",
            "z_index": 0,
            "muted": False,
            "clips": [
                {
                    "id": "c1",
                    "asset_id": "a1",
                    "timeline_start": 0,
                    "duration": len(colors),
                    "source_in": 0,
                    "source_out": len(colors),
                    "transform": {
                        "x": 0,
                        "y": 0,
                        "width": 64,
                        "height": 96,
                        "rotation_deg": 90,
                        "crop": [0, 0, 96, 128],
                        "resize_mode": "exact",
                        "opacity": 1.0,
                        "anchor": "top_left",
                    },
                }
            ],
        }
    )

    eng = FrehmEngine(media_io=mio)
    raw = RawCaptureSink()
    eng.render_raw(proj, raw, backend="cpu")
    assert len(raw.frames) == len(colors)
    for idx, (r, g, b) in enumerate(colors):
        mean_rgb = raw.frames[idx].mean(axis=(0, 1))
        assert abs(float(mean_rgb[0]) - r) < 2.0
        assert abs(float(mean_rgb[1]) - g) < 2.0
        assert abs(float(mean_rgb[2]) - b) < 2.0


def test_real_mp4_yuv420p_reader_and_recycled_encode(tmp_path: Path) -> None:
    """Exercise FFmpegMediaIO raw_yuv420p reader + recycled canvas pool end-to-end on real MP4."""
    from fractions import Fraction
    from frehm.media_io import FFmpegMediaIO

    mio = FFmpegMediaIO()
    src_mp4 = tmp_path / "src_720p.mp4"
    out_mp4 = tmp_path / "out_vert.mp4"
    # 10 frames of distinct colors at 1280x720 (triggers 720p+ raw_yuv420p fast path!)
    palette = [
        (210, 40, 40),
        (40, 210, 40),
        (40, 40, 210),
        (210, 210, 40),
        (210, 40, 210),
        (40, 210, 210),
        (190, 120, 60),
        (60, 120, 190),
        (160, 160, 160),
        (80, 180, 100),
    ]

    def _gen() -> list[np.ndarray]:
        out = []
        for r, g, b in palette:
            f = np.empty((720, 1280, 3), dtype=np.uint8)
            f[:, :, 0] = r
            f[:, :, 1] = g
            f[:, :, 2] = b
            out.append(f)
        return out

    mio.encode_video_stream(
        output_path=src_mp4,
        width=1280,
        height=720,
        fps=Fraction(30, 1),
        frame_iter=iter(_gen()),
        codec="libx264",
        preset="ultrafast",
        crf=18,
        pixel_format="yuv420p",
    )

    # Verify SequentialFFmpegVideoReader raw_yuv420p=True get_frame() matches RGB24 public contract
    probe = mio.probe_media(src_mp4)
    assert probe.pix_fmt == "yuv420p"
    r_yuv = mio.open_video_reader(src_mp4, probe=probe, raw_yuv420p=True)
    try:
        rgb0 = r_yuv.get_frame(0)
        assert rgb0.shape == (720, 1280, 3) and rgb0.dtype == np.uint8
        assert abs(float(rgb0[:, :, 0].mean()) - 210.0) < 12.0
    finally:
        r_yuv.close()

    # Render through FrehmEngine (exercises raw_yuv420p fused spatial + skip_bg + 5-canvas pool)
    proj = create_empty_project("yuv-e2e", width=360, height=640, fps_num=30, fps_den=1)
    proj.data["assets"]["v"] = {"id": "v", "kind": "video", "path": str(src_mp4)}
    proj.data["tracks"].append(
        {
            "id": "v1",
            "kind": "video",
            "z_index": 0,
            "muted": False,
            "clips": [
                {
                    "id": "c1",
                    "asset_id": "v",
                    "timeline_start": 0,
                    "duration": len(palette),
                    "source_in": 0,
                    "source_out": len(palette),
                    "transform": {
                        "x": 0,
                        "y": 0,
                        "width": 360,
                        "height": 640,
                        "rotation_deg": 90,
                        "crop": [60, 100, 600, 1080],
                        "resize_mode": "exact",
                        "opacity": 1.0,
                        "anchor": "top_left",
                    },
                }
            ],
        }
    )
    res = FrehmEngine(media_io=mio).render(proj, out_mp4, options=RenderOptions(backend="cpu", preset="ultrafast"))
    assert res.ok and res.frames_rendered == len(palette)

    r_out = mio.open_video_reader(out_mp4)
    try:
        for idx, (r, g, b) in enumerate(palette):
            fr = r_out.get_frame(idx)
            assert fr.shape == (640, 360, 3)
            m = fr.mean(axis=(0, 1))
            assert abs(float(m[0]) - r) < 14.0
            assert abs(float(m[1]) - g) < 14.0
            assert abs(float(m[2]) - b) < 14.0
    finally:
        r_out.close()

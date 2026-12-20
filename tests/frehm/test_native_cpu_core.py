"""Unit tests verifying Phase 2 native C11 CPU core matches NumPy reference across transforms and blending."""

from __future__ import annotations

import numpy as np
import pytest

from frehm.core.compositor import blend_rgba_onto_rgb
from frehm.core.spatial import apply_spatial_transform, crop_image, resize_bilinear, rotate_image
from frehm.native import (
    native_blend_onto_rgb24,
    native_cpu_info,
    native_rotate_crop_resize,
    native_rotate_crop_resize_lanczos3,
)


def test_native_c11_library_loads_and_reports_info() -> None:
    info = native_cpu_info()
    assert info["available"] is True, f"Native C11 library failed to compile/load: {info}"
    assert info["threads"] >= 1


@pytest.mark.parametrize("rot_deg", [0, 90, 180, 270])
def test_native_fused_rotate_crop_resize_matches_numpy_within_1lsb(rot_deg: int, monkeypatch: pytest.MonkeyPatch) -> None:
    rng = np.random.default_rng(1234 + rot_deg)
    src = rng.integers(0, 256, size=(120, 160, 3), dtype=np.uint8)
    rot_w, rot_h = (120, 160) if rot_deg in (90, 270) else (160, 120)
    crop = (10, 12, rot_w - 20, rot_h - 24)

    # Exact 2x downscale + arbitrary non-integer scale + 1:1
    for tw, th in [(crop[2] // 2, crop[3] // 2), (73, 51), (crop[2], crop[3])]:
        nat_l3 = native_rotate_crop_resize_lanczos3(src, rotation_deg=rot_deg, crop=crop, target_w=tw, target_h=th)
        assert nat_l3 is not None and nat_l3.shape == (th, tw, 3)

        monkeypatch.setenv("FREHM_DISABLE_NATIVE", "1")
        ref_l3 = apply_spatial_transform(src, rotation_deg=rot_deg, crop=crop, target_w=tw, target_h=th, resize_mode="exact")
        ref_bil = resize_bilinear(crop_image(rotate_image(src, rot_deg), *crop), tw, th)
        monkeypatch.delenv("FREHM_DISABLE_NATIVE", raising=False)

        max_diff_l3 = int(np.max(np.abs(nat_l3.astype(np.int16) - ref_l3.astype(np.int16))))
        assert max_diff_l3 <= 1, f"lanczos3 rot={rot_deg} target={tw}x{th}: max diff {max_diff_l3} > 1 LSB"

        nat_bil = native_rotate_crop_resize(src, rotation_deg=rot_deg, crop=crop, target_w=tw, target_h=th)
        assert nat_bil is not None and nat_bil.shape == (th, tw, 3)
        max_diff_bil = int(np.max(np.abs(nat_bil.astype(np.int16) - ref_bil.astype(np.int16))))
        assert max_diff_bil <= 1, f"bilinear rot={rot_deg} target={tw}x{th}: max diff {max_diff_bil} > 1 LSB"


def test_native_rgba_and_rgb_blender_matches_numpy_exact(monkeypatch: pytest.MonkeyPatch) -> None:
    rng = np.random.default_rng(5678)
    base = rng.integers(0, 256, size=(100, 140, 3), dtype=np.uint8)
    ov_rgba = rng.integers(0, 256, size=(60, 80, 4), dtype=np.uint8)
    ov_rgb = rng.integers(0, 256, size=(60, 80, 3), dtype=np.uint8)

    for ov in (ov_rgba, ov_rgb):
        for opacity in (1.0, 0.5, 0.25):
            for x0, y0 in [(15, 20), (-20, -10), (100, 70)]:
                c_nat = base.copy()
                ok = native_blend_onto_rgb24(c_nat, ov, x0, y0, opacity=opacity)
                assert ok is True

                c_ref = base.copy()
                monkeypatch.setenv("FREHM_DISABLE_NATIVE", "1")
                blend_rgba_onto_rgb(c_ref, ov, x0, y0, opacity=opacity)
                monkeypatch.delenv("FREHM_DISABLE_NATIVE", raising=False)

                max_diff = int(np.max(np.abs(c_nat.astype(np.int16) - c_ref.astype(np.int16))))
                assert max_diff <= 1, f"ch={ov.shape[2]} op={opacity} pos=({x0},{y0}): max diff {max_diff} > 1 LSB"

"""Independent precision & edge-case tests for B01 exact 8-bit YUV420p SSE PSNR calculator."""

from __future__ import annotations

import math
import shutil
import subprocess
from pathlib import Path

import pytest

from veb.validators.b01 import (
    PSNR_METHOD_VERSION,
    _measure_quality_metrics,
    compute_exact_yuv420p_psnr_and_rois,
    parse_psnr_stats_file,
)


def _encode_ffv1_raw(raw: bytes, width: int, height: int, out_mkv: Path) -> None:
    ff = shutil.which("ffmpeg")
    assert ff is not None
    subprocess.run(
        [
            ff,
            "-nostdin",
            "-y",
            "-v",
            "error",
            "-f",
            "rawvideo",
            "-s",
            f"{width}x{height}",
            "-pix_fmt",
            "yuv420p",
            "-r",
            "30",
            "-i",
            "-",
            "-c:v",
            "ffv1",
            "-level",
            "3",
            "-g",
            "1",
            "-pix_fmt",
            "yuv420p",
            str(out_mkv),
        ],
        input=raw,
        check=True,
    )


class TestB01ExactSsePsnr:
    @pytest.mark.parametrize("plane", ["Y", "U", "V"])
    def test_single_lsb_error_in_each_yuv_plane_is_exact_and_not_exact_match(
        self, tmp_path: Path, plane: str
    ) -> None:
        w, h = 64, 64
        y_sz = w * h
        uv_sz = (w // 2) * (h // 2)
        total_n = y_sz + 2 * uv_sz  # 6144
        ref = bytearray([128] * total_n)
        dist = bytearray(ref)
        if plane == "Y":
            dist[0] = 129
        elif plane == "U":
            dist[y_sz] = 129
        else:
            dist[y_sz + uv_sz] = 129

        ref_mkv = tmp_path / f"ref_{plane}.mkv"
        dist_mkv = tmp_path / f"dist_{plane}.mkv"
        _encode_ffv1_raw(bytes(ref), w, h, ref_mkv)
        _encode_ffv1_raw(bytes(dist), w, h, dist_mkv)

        ff = shutil.which("ffmpeg")
        assert ff is not None
        metrics, errors, _, _ = _measure_quality_metrics(
            ff,
            dist_mkv,
            ref_mkv,
            stream_index=0,
            expected_frames=1,
            require_vmaf=False,
            roi_boxes=None,
            work_dir=tmp_path / f"work_{plane}",
            timeout_s=30,
            measure_vmaf=False,
        )
        assert not errors
        psnr = metrics["psnr"]
        expected_db = 10.0 * math.log10((255 * 255 * total_n) / 1)
        assert psnr["exact_match"] is False
        assert psnr["sse_total"] == 1
        assert psnr["sample_count"] == total_n
        assert psnr["method_version"] == PSNR_METHOD_VERSION
        assert abs(psnr["psnr_db"] - expected_db) <= 1e-6
        assert abs(psnr["min_frame_psnr_db"] - expected_db) <= 1e-6

    def test_single_pixel_error_in_one_of_multiple_frames(self, tmp_path: Path) -> None:
        w, h, n_frames = 64, 64, 10
        frame_n = w * h * 3 // 2
        total_n = frame_n * n_frames
        ref = bytearray([128] * total_n)
        dist = bytearray(ref)
        # Flip 1 LSB in frame 6 only
        dist[6 * frame_n + 100] = 129

        ref_mkv = tmp_path / "ref_multi.mkv"
        dist_mkv = tmp_path / "dist_multi.mkv"
        _encode_ffv1_raw(bytes(ref), w, h, ref_mkv)
        _encode_ffv1_raw(bytes(dist), w, h, dist_mkv)

        ff = shutil.which("ffmpeg")
        assert ff is not None
        metrics, errors, _, _ = _measure_quality_metrics(
            ff,
            dist_mkv,
            ref_mkv,
            stream_index=0,
            expected_frames=n_frames,
            require_vmaf=False,
            roi_boxes=None,
            work_dir=tmp_path / "work_multi",
            timeout_s=30,
            measure_vmaf=False,
        )
        assert not errors
        psnr = metrics["psnr"]
        exp_global = 10.0 * math.log10((255 * 255 * total_n) / 1)
        exp_min_frame = 10.0 * math.log10((255 * 255 * frame_n) / 1)
        assert psnr["exact_match"] is False
        assert psnr["sse_total"] == 1
        assert psnr["sample_count"] == total_n
        assert abs(psnr["psnr_db"] - exp_global) <= 1e-6
        assert abs(psnr["min_frame_psnr_db"] - exp_min_frame) <= 1e-6

    def test_true_exact_match_reports_scope_and_zero_sse(self, tmp_path: Path) -> None:
        w, h = 64, 64
        frame_n = w * h * 3 // 2
        raw = bytes([128] * (frame_n * 3))
        ref_mkv = tmp_path / "ref_eq.mkv"
        dist_mkv = tmp_path / "dist_eq.mkv"
        _encode_ffv1_raw(raw, w, h, ref_mkv)
        _encode_ffv1_raw(raw, w, h, dist_mkv)

        ff = shutil.which("ffmpeg")
        assert ff is not None
        metrics, errors, _, _ = _measure_quality_metrics(
            ff,
            dist_mkv,
            ref_mkv,
            stream_index=0,
            expected_frames=3,
            require_vmaf=False,
            roi_boxes=None,
            work_dir=tmp_path / "work_eq",
            timeout_s=30,
            measure_vmaf=False,
        )
        assert not errors
        psnr = metrics["psnr"]
        assert psnr["exact_match"] is True
        assert psnr["sse_total"] == 0
        assert psnr["sample_count"] == frame_n * 3
        assert psnr["psnr_db"] is None
        assert psnr["exact_match_scope"] == "decoded_8bit_yuv420p_pixels_only"

    def test_roi_inside_and_outside_single_lsb_errors(self, tmp_path: Path) -> None:
        w, h = 64, 64
        y_sz = w * h
        frame_n = y_sz * 3 // 2
        roi_boxes = {
            "static_detail_text": {"x": 8, "y": 8, "w": 16, "h": 16},
            "color_patches": {"x": 32, "y": 32, "w": 16, "h": 16},
        }
        roi_n = 16 * 16 * 3 // 2  # 384 samples

        ref = bytearray([128] * frame_n)
        # Case A: 1 LSB error OUTSIDE static_detail_text (inside color_patches at y=34, x=34)
        dist = bytearray(ref)
        dist[34 * w + 34] = 129

        ref_mkv = tmp_path / "ref_roi.mkv"
        dist_mkv = tmp_path / "dist_roi.mkv"
        _encode_ffv1_raw(bytes(ref), w, h, ref_mkv)
        _encode_ffv1_raw(bytes(dist), w, h, dist_mkv)

        ff = shutil.which("ffmpeg")
        assert ff is not None
        metrics, errors, _, _ = _measure_quality_metrics(
            ff,
            dist_mkv,
            ref_mkv,
            stream_index=0,
            expected_frames=1,
            require_vmaf=False,
            roi_boxes=roi_boxes,
            work_dir=tmp_path / "work_roi",
            timeout_s=30,
            measure_vmaf=False,
        )
        assert not errors
        assert metrics["psnr"]["exact_match"] is False
        roi_clean = metrics["roi_metrics"]["static_detail_text"]["psnr"]
        roi_dirty = metrics["roi_metrics"]["color_patches"]["psnr"]
        assert roi_clean["exact_match"] is True
        assert roi_clean["sse_total"] == 0
        assert roi_clean["sample_count"] == roi_n
        assert roi_dirty["exact_match"] is False
        assert roi_dirty["sse_total"] == 1
        assert roi_dirty["sample_count"] == roi_n
        exp_roi_db = 10.0 * math.log10((255 * 255 * roi_n) / 1)
        assert abs(roi_dirty["psnr_db"] - exp_roi_db) <= 1e-6

    def test_empty_file_and_truncated_frame_count_are_unmeasurable(self, tmp_path: Path) -> None:
        w, h = 64, 64
        frame_n = w * h * 3 // 2
        ref_mkv = tmp_path / "ref_3f.mkv"
        short_mkv = tmp_path / "dist_2f.mkv"
        empty_file = tmp_path / "empty.mkv"
        empty_file.write_bytes(b"")
        _encode_ffv1_raw(bytes([128] * (frame_n * 3)), w, h, ref_mkv)
        _encode_ffv1_raw(bytes([128] * (frame_n * 2)), w, h, short_mkv)

        ff = shutil.which("ffmpeg")
        assert ff is not None

        # Truncated frame count (2 vs expected 3)
        psnr_short, _, errs_short = compute_exact_yuv420p_psnr_and_rois(
            ff, short_mkv, ref_mkv, stream_index=0, expected_frames=3, roi_boxes=None, timeout_s=30
        )
        assert errs_short
        assert psnr_short["exact_match"] is False
        assert psnr_short["status"] == "UNMEASURABLE"

        # Empty/corrupt file
        psnr_empty, _, errs_empty = compute_exact_yuv420p_psnr_and_rois(
            ff, empty_file, ref_mkv, stream_index=0, expected_frames=3, roi_boxes=None, timeout_s=30
        )
        assert errs_empty
        assert psnr_empty["exact_match"] is False
        assert psnr_empty["status"] == "UNMEASURABLE"

    def test_rounded_legacy_psnr_stats_log_never_claims_exact_match(self, tmp_path: Path) -> None:
        log = tmp_path / "legacy_zero.log"
        log.write_text("n:1 mse_avg:0.00 mse_y:0.00 mse_u:0.00 mse_v:0.00 psnr_avg:86.02 psnr_y:84.25 psnr_u:inf psnr_v:inf\n")
        res = parse_psnr_stats_file(log, expected_frames=1)
        assert res["exact_match"] is False
        assert res["status"] == "UNVERIFIED_ROUNDED_LOG_ZERO_MSE"

"""T03 unit & media tests for independent Oracle (ID + rational PTS) and Validator."""

from __future__ import annotations

import copy
import json
import subprocess
import shutil
from fractions import Fraction
from pathlib import Path

import pytest

from veb.contracts import validate_plan, validate_plan_file
from veb.fixtures import build_frame_id_fixture, encode_frame_id_bytes
from veb.oracle import (
    compute_output_oracle,
    compute_source_oracle,
    expected_pts_ticks,
)
from veb.validators import (
    ValidationReport,
    validate_media_against_oracle,
    validate_output_media,
    validate_raw_stream_against_oracle,
    validate_source_media,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
B02_PLAN_PATH = REPO_ROOT / "plans" / "b02.json"


class TestIndependentOracle:
    def test_b02_output_oracle_ids_and_rational_pts(self) -> None:
        plan = validate_plan_file(B02_PLAN_PATH)
        oracle = compute_output_oracle(plan)

        assert oracle.frame_count == 300
        assert oracle.width == 64
        assert oracle.height == 64
        assert oracle.pts_time_base == Fraction(1, 1000)

        assert oracle.frames[0].output_index == 0
        assert oracle.frames[0].frame_id == 300
        assert oracle.frames[0].output_time_s == Fraction(0, 1)
        assert oracle.frames[0].expected_pts == 0

        assert oracle.frames[1].frame_id == 301
        assert oracle.frames[1].output_time_s == Fraction(1, 30)
        assert oracle.frames[1].expected_pts == 33

        assert oracle.frames[2].frame_id == 302
        assert oracle.frames[2].output_time_s == Fraction(2, 30)
        assert oracle.frames[2].expected_pts == 67

        assert oracle.frames[3].frame_id == 303
        assert oracle.frames[3].output_time_s == Fraction(3, 30)
        assert oracle.frames[3].expected_pts == 100

        assert oracle.frames[299].output_index == 299
        assert oracle.frames[299].frame_id == 599
        assert oracle.frames[299].output_time_s == Fraction(299, 30)
        assert oracle.frames[299].expected_pts == 9967

    def test_source_oracle_covers_all_900_frames(self) -> None:
        plan = validate_plan_file(B02_PLAN_PATH)
        source_oracle = compute_source_oracle(plan)
        assert source_oracle.frame_count == 900
        assert source_oracle.frames[0].frame_id == 0
        assert source_oracle.frames[0].expected_pts == 0
        assert source_oracle.frames[300].frame_id == 300
        assert source_oracle.frames[300].expected_pts == 10000
        assert source_oracle.frames[899].frame_id == 899
        assert source_oracle.frames[899].expected_pts == 29967

    def test_exact_rational_rounding_modes_at_half_tick(self) -> None:
        # 1 frame at 2000 fps with 1/1000 time_base => 0.5 ticks
        # 3 frames at 2000 fps with 1/1000 time_base => 1.5 ticks
        assert expected_pts_ticks(1, Fraction(2000, 1), Fraction(1, 1000), "half_away_from_zero") == 1
        assert expected_pts_ticks(1, Fraction(2000, 1), Fraction(1, 1000), "half_even") == 0
        assert expected_pts_ticks(3, Fraction(2000, 1), Fraction(1, 1000), "half_even") == 2
        assert expected_pts_ticks(1, Fraction(2000, 1), Fraction(1, 1000), "floor") == 0
        assert expected_pts_ticks(1, Fraction(2000, 1), Fraction(1, 1000), "ceil") == 1


class TestRawStreamValidator:
    def _small_plan(self, *, pts_tolerance: int = 0, pixel_error: int = 0):
        raw = json.loads(B02_PLAN_PATH.read_text(encoding="utf-8"))
        raw["input"]["frames"] = 20
        raw["ops"] = [{"op": "trim", "start": 5, "end_exclusive": 15}]
        raw["expect"].update(
            {
                "first_id": 5,
                "last_id": 14,
                "count": 10,
                "pts_tolerance_ticks": pts_tolerance,
                "pixel_error": pixel_error,
            }
        )
        return validate_plan(raw)

    def test_passes_exact_frames_and_pts(self) -> None:
        plan = self._small_plan()
        oracle = compute_output_oracle(plan)
        raw_bytes = b"".join(
            encode_frame_id_bytes(f.frame_id, width=64, height=64) for f in oracle.frames
        )
        pts_list = [f.expected_pts for f in oracle.frames]

        report = validate_raw_stream_against_oracle(oracle, raw_bytes, pts_list)
        assert isinstance(report, ValidationReport)
        assert report.passed is True
        assert report.error_codes == []
        assert report.total_errors == 0

    def test_pts_tolerance_boundary_inside_and_outside(self) -> None:
        plan_tol1 = self._small_plan(pts_tolerance=1)
        oracle = compute_output_oracle(plan_tol1)
        raw_bytes = b"".join(
            encode_frame_id_bytes(f.frame_id, width=64, height=64) for f in oracle.frames
        )
        pts_inside = [f.expected_pts for f in oracle.frames]
        pts_inside[4] += 1  # exactly at tolerance boundary (1 tick)
        report_inside = validate_raw_stream_against_oracle(oracle, raw_bytes, pts_inside)
        assert report_inside.passed is True

        pts_outside = [f.expected_pts for f in oracle.frames]
        pts_outside[4] += 2  # outside tolerance (2 ticks > 1)
        report_outside = validate_raw_stream_against_oracle(oracle, raw_bytes, pts_outside)
        assert report_outside.passed is False
        assert "FAIL_PTS_MISMATCH" in report_outside.error_codes
        assert report_outside.first_pts_error is not None
        assert report_outside.first_pts_error["frame_index"] == 4

    def test_pixel_error_tolerance_boundary_inside_and_outside(self) -> None:
        plan_tol2 = self._small_plan(pixel_error=2)
        oracle = compute_output_oracle(plan_tol2)
        frames = [
            bytearray(encode_frame_id_bytes(f.frame_id, width=64, height=64))
            for f in oracle.frames
        ]
        pts_list = [f.expected_pts for f in oracle.frames]

        # Shift one pixel by +2 (within tolerance=2)
        frames[3][0] = (frames[3][0] + 2) % 256
        report_inside = validate_raw_stream_against_oracle(
            oracle, b"".join(bytes(f) for f in frames), pts_list
        )
        assert report_inside.passed is True

        # Shift one pixel by +3 (exceeds tolerance=2)
        frames[3][0] = (frames[3][0] + 1) % 256
        report_outside = validate_raw_stream_against_oracle(
            oracle, b"".join(bytes(f) for f in frames), pts_list
        )
        assert report_outside.passed is False
        assert "FAIL_FRAME_CONTENT_MISMATCH" in report_outside.error_codes
        assert report_outside.first_content_error is not None
        assert report_outside.first_content_error["frame_index"] == 3

    def test_detects_non_monotonic_pts(self) -> None:
        plan = self._small_plan(pts_tolerance=100)  # Even with huge tolerance, non-monotonic must fail
        oracle = compute_output_oracle(plan)
        raw_bytes = b"".join(
            encode_frame_id_bytes(f.frame_id, width=64, height=64) for f in oracle.frames
        )
        pts_list = [f.expected_pts for f in oracle.frames]
        pts_list[5] = pts_list[4]  # duplicate timestamp -> non-strictly-increasing
        report = validate_raw_stream_against_oracle(oracle, raw_bytes, pts_list)
        assert report.passed is False
        assert "FAIL_PTS_NON_MONOTONIC" in report.error_codes


class TestMediaFileValidation:
    def test_validates_source_and_trimmed_b02_mkv(self, tmp_path: Path) -> None:
        plan = validate_plan_file(B02_PLAN_PATH)
        manifest = build_frame_id_fixture(
            plan,
            output_dir=tmp_path / "fixtures",
            manifests_dir=tmp_path / "manifests",
        )
        in_mkv = Path(manifest["media_path"])

        # Validate normal source (all 900 frames ID + PTS)
        src_report = validate_source_media(plan, in_mkv)
        assert src_report.passed is True
        assert src_report.observed_frame_count == 900
        assert src_report.total_errors == 0

        # Produce normal B02 trim with ffmpeg and validate all 300 frames ID + PTS
        out_mkv = tmp_path / "out.mkv"
        ffmpeg = shutil.which("ffmpeg")
        assert ffmpeg is not None
        subprocess.run(
            [
                ffmpeg,
                "-nostdin",
                "-v",
                "error",
                "-y",
                "-i",
                str(in_mkv),
                "-vf",
                "trim=start_frame=300:end_frame=600,setpts=PTS-STARTPTS",
                "-c:v",
                "ffv1",
                str(out_mkv),
            ],
            check=True,
            timeout=30,
        )

        out_report = validate_output_media(plan, out_mkv)
        assert out_report.passed is True
        assert out_report.observed_frame_count == 300
        assert out_report.total_errors == 0
        assert out_report.stream_metadata["codec_name"] == "ffv1"
        assert out_report.stream_metadata["time_base"] == "1/1000"

    def test_detects_missing_setpts_reset_on_real_mkv(self, tmp_path: Path) -> None:
        """Trimming without setpts=PTS-STARTPTS leaves PTS at 10000ms instead of 0ms."""
        plan = validate_plan_file(B02_PLAN_PATH)
        manifest = build_frame_id_fixture(
            plan,
            output_dir=tmp_path / "fixtures",
            manifests_dir=tmp_path / "manifests",
        )
        in_mkv = Path(manifest["media_path"])
        bad_pts_mkv = tmp_path / "out_bad_pts.mkv"
        ffmpeg = shutil.which("ffmpeg")
        assert ffmpeg is not None
        subprocess.run(
            [
                ffmpeg,
                "-nostdin",
                "-v",
                "error",
                "-y",
                "-i",
                str(in_mkv),
                "-vf",
                "trim=start_frame=300:end_frame=600",
                "-c:v",
                "ffv1",
                str(bad_pts_mkv),
            ],
            check=True,
            timeout=30,
        )

        report = validate_output_media(plan, bad_pts_mkv)
        assert report.passed is False
        assert "FAIL_PTS_ORIGIN_MISMATCH" in report.error_codes
        assert "FAIL_PTS_MISMATCH" in report.error_codes
        # Pixels themselves are valid, so content error count should be 0
        assert report.content_error_count == 0
        assert report.pts_error_count == 300

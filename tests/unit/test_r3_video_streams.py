"""R3 regression tests for video stream count, default track disposition, and attached_pic policy."""

from __future__ import annotations

import copy
import subprocess
from pathlib import Path
from typing import Any

import pytest

from veb.adapters.ffmpeg import FFmpegAdapter
from veb.contracts import validate_plan, validate_plan_file
from veb.fixtures.frame_id import build_frame_id_fixture
from veb.validators.b02 import validate_output_media

REPO_ROOT = Path(__file__).resolve().parents[2]


def _make_small_b02_plan_dict(**output_overrides: Any) -> dict[str, Any]:
    out = {
        "container": "matroska",
        "codec": "ffv1",
        "pixel_format": "gray",
        "audio": False,
    }
    out.update(output_overrides)
    return {
        "schema_version": "1.0",
        "id": "B02_R3_TEST",
        "layer": "L2",
        "fixture_id": "r3-small-gray",
        "input": {
            "width": 64,
            "height": 64,
            "fps": [30, 1],
            "frames": 60,
        },
        "ops": [{"op": "trim", "start": 15, "end_exclusive": 45}],
        "output": out,
        "expect": {
            "first_id": 15,
            "last_id": 44,
            "count": 30,
            "pts_origin": 0,
            "pts_time_base": [1, 1000],
            "pts_rounding": "half_away_from_zero",
            "pts_tolerance_ticks": 0,
            "pixel_error": 0,
        },
        "timeout_s": 30,
        "required": True,
    }


@pytest.fixture(scope="module")
def r3_media_bundle(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """Build real MKV test assets covering single, dual, reverse-dual, multi-default, and attached_pic."""
    work = tmp_path_factory.mktemp("r3_video_streams")
    plan = validate_plan(_make_small_b02_plan_dict())

    manifest = build_frame_id_fixture(
        plan,
        output_dir=work / "fixtures",
        manifests_dir=work / "manifests",
    )
    src_path = Path(manifest["media_path"])

    adapter = FFmpegAdapter()
    job = adapter.prepare(plan, workdir=work / "job", input_path=src_path)
    spec = adapter.build(job)
    subprocess.run(spec.argv, check=True)
    if spec.post_argv:
        subprocess.run(spec.post_argv, check=True)
    control_path = job.output_path

    black_path = work / "black.mkv"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=64x64:r=30:d=1.0",
            "-frames:v",
            "30",
            "-c:v",
            "ffv1",
            "-pix_fmt",
            "yuv420p",
            str(black_path),
        ],
        check=True,
    )

    # Case 1: stream 0 valid (default=0), stream 1 black (default=1) -> dual.mkv pattern
    dual_path = work / "dual_valid0_black1_default1.mkv"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-i",
            str(control_path),
            "-i",
            str(black_path),
            "-map",
            "0:v:0",
            "-map",
            "1:v:0",
            "-c",
            "copy",
            "-disposition:v:0",
            "0",
            "-disposition:v:1",
            "default",
            str(dual_path),
        ],
        check=True,
    )

    # Case 2: reverse order -> stream 0 black (default=1), stream 1 valid (default=0)
    dual_rev_path = work / "dual_black0_default1_valid1.mkv"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-i",
            str(black_path),
            "-i",
            str(control_path),
            "-map",
            "0:v:0",
            "-map",
            "1:v:0",
            "-c",
            "copy",
            "-disposition:v:0",
            "default",
            "-disposition:v:1",
            "0",
            str(dual_rev_path),
        ],
        check=True,
    )

    # Case 3: multiple video streams both marked default=1
    multi_default_path = work / "dual_both_default.mkv"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-i",
            str(control_path),
            "-i",
            str(black_path),
            "-map",
            "0:v:0",
            "-map",
            "1:v:0",
            "-c",
            "copy",
            "-disposition:v:0",
            "default",
            "-disposition:v:1",
            "default",
            str(multi_default_path),
        ],
        check=True,
    )

    # Case 4: single valid video stream + attached_pic cover image
    cover_png = work / "cover.png"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=red:s=64x64:d=0.1",
            "-frames:v",
            "1",
            str(cover_png),
        ],
        check=True,
    )
    attached_pic_path = work / "single_with_attached_pic.mkv"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-i",
            str(control_path),
            "-c",
            "copy",
            "-attach",
            str(cover_png),
            "-metadata:s:t",
            "mimetype=image/png",
            "-metadata:s:t",
            "filename=cover.png",
            str(attached_pic_path),
        ],
        check=True,
    )

    return {
        "control": control_path,
        "dual": dual_path,
        "dual_rev": dual_rev_path,
        "multi_default": multi_default_path,
        "attached_pic": attached_pic_path,
    }


class TestR3VideoStreamContract:
    def test_b02_default_contract_specifies_single_video_zero_audio_no_attached_pic(self) -> None:
        plan = validate_plan_file(REPO_ROOT / "plans" / "b02.json")
        assert plan.output.video_stream_count == 1
        assert plan.output.audio is False
        assert plan.output.allow_attached_pic is False

    def test_single_normal_video_stream_passes(self, r3_media_bundle: dict[str, Path]) -> None:
        plan = validate_plan(_make_small_b02_plan_dict())
        report = validate_output_media(plan, r3_media_bundle["control"])
        assert report.passed is True
        assert report.error_codes == []

    def test_valid_first_track_plus_black_default_second_track_fails_stream_count(
        self, r3_media_bundle: dict[str, Path]
    ) -> None:
        """Reproduces VEB_Reaudit dual.mkv: valid v:0 (default=0) + black v:1 (default=1)."""
        plan = validate_plan(_make_small_b02_plan_dict())
        report = validate_output_media(plan, r3_media_bundle["dual"])
        assert report.passed is False
        assert "FAIL_VIDEO_STREAM_COUNT" in report.error_codes

    def test_reverse_order_black_default_first_track_plus_valid_second_track_fails_stream_count(
        self, r3_media_bundle: dict[str, Path]
    ) -> None:
        plan = validate_plan(_make_small_b02_plan_dict())
        report = validate_output_media(plan, r3_media_bundle["dual_rev"])
        assert report.passed is False
        assert "FAIL_VIDEO_STREAM_COUNT" in report.error_codes

    def test_multiple_default_video_streams_fails_stream_count_and_multiple_default(
        self, r3_media_bundle: dict[str, Path]
    ) -> None:
        plan = validate_plan(_make_small_b02_plan_dict())
        report = validate_output_media(plan, r3_media_bundle["multi_default"])
        assert report.passed is False
        assert "FAIL_VIDEO_STREAM_COUNT" in report.error_codes
        assert "FAIL_MULTIPLE_DEFAULT_VIDEO_STREAMS" in report.error_codes

    def test_attached_pic_rejected_by_default_and_allowed_only_when_plan_opts_in(
        self, r3_media_bundle: dict[str, Path]
    ) -> None:
        default_plan = validate_plan(_make_small_b02_plan_dict())
        rejected = validate_output_media(default_plan, r3_media_bundle["attached_pic"])
        assert rejected.passed is False
        assert "FAIL_ATTACHED_PIC_FORBIDDEN" in rejected.error_codes

        opt_in_raw = copy.deepcopy(_make_small_b02_plan_dict(allow_attached_pic=True, video_stream_count=1))
        opt_in_plan = validate_plan(opt_in_raw)
        allowed = validate_output_media(opt_in_plan, r3_media_bundle["attached_pic"])
        assert allowed.passed is True
        assert allowed.error_codes == []

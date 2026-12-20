"""P0-A tests for last display frame end-time oracle, validator boundaries, and CFR/VFR duration."""

from __future__ import annotations

import copy
import json
import shutil
import subprocess
from fractions import Fraction
from pathlib import Path

import pytest

from veb.adapters import FFmpegAdapter
from veb.contracts import ContractValidationError, validate_plan, validate_plan_file
from veb.fixtures import build_frame_id_fixture, encode_frame_id_bytes
from veb.oracle import compute_output_oracle, compute_source_oracle
from veb.runner import RunConfig, execute_run
from veb.validators import (
    validate_media_against_oracle,
    validate_output_media,
    validate_raw_stream_against_oracle,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
B02_PLAN_PATH = REPO_ROOT / "plans" / "b02.json"
B02_VFR_PLAN_PATH = REPO_ROOT / "plans" / "b02_vfr.json"


def _build_raw_and_pts(oracle) -> tuple[bytes, list[int]]:
    raw_bytes = b"".join(
        encode_frame_id_bytes(f.frame_id, width=oracle.width, height=oracle.height)
        for f in oracle.frames
    )
    pts_list = [f.expected_pts for f in oracle.frames]
    return raw_bytes, pts_list


class TestP0AEndTimeOracleAndContract:
    def test_cfr_expected_end_uses_exact_rational_not_per_frame_accumulation(self) -> None:
        from veb.oracle.b02 import expected_cfr_end_ticks

        # 30000/1001 fps, 300 frames -> exact = 300 * 1001 / 30 = 10010 ms
        assert (
            expected_cfr_end_ticks(
                300,
                Fraction(30000, 1001),
                Fraction(1, 1000),
                "half_away_from_zero",
                origin_ticks=0,
            )
            == 10010
        )
        # Non-zero origin
        assert (
            expected_cfr_end_ticks(
                300,
                Fraction(30, 1),
                Fraction(1, 1000),
                "half_away_from_zero",
                origin_ticks=500,
            )
            == 10500
        )
        # Single frame at 30fps -> round(1000/30) = 33
        assert (
            expected_cfr_end_ticks(
                1,
                Fraction(30, 1),
                Fraction(1, 1000),
                "half_away_from_zero",
                origin_ticks=0,
            )
            == 33
        )
        # 2 frames at 30fps -> round(2000/30) = 67 (NOT 33+33=66)
        assert (
            expected_cfr_end_ticks(
                2,
                Fraction(30, 1),
                Fraction(1, 1000),
                "half_away_from_zero",
                origin_ticks=0,
            )
            == 67
        )

    def test_vfr_expected_end_uses_exclusive_boundary_and_different_time_bases(self) -> None:
        plan = validate_plan_file(B02_VFR_PLAN_PATH)
        out_oracle = compute_output_oracle(plan)
        # PTS[60]=2100, PTS[119]=4553, PTS[120]=4620 => end=2520, last_dur=67
        assert out_oracle.expected_end_ticks == 2520
        assert out_oracle.frames[-1].expected_pts == 2453
        assert out_oracle.expected_last_duration_ticks == 67

        # Different source vfr_time_base (1/90000) vs output pts_time_base (1/1000)
        raw = json.loads(B02_VFR_PLAN_PATH.read_text(encoding="utf-8"))
        raw["input"]["frames"] = 4
        raw["input"]["vfr_time_base"] = [1, 90000]
        raw["input"]["vfr_pts_ticks"] = [0, 4500, 7200, 13230]  # 0ms, 50ms, 80ms, 147ms
        raw["input"]["source_end_pts_ticks"] = 18000  # 200ms
        raw["ops"] = [{"op": "trim", "start": 1, "end_exclusive": 3}]
        raw["expect"].update({"first_id": 1, "last_id": 2, "count": 2, "pts_origin": 100})
        tb_plan = validate_plan(raw)
        tb_oracle = compute_output_oracle(tb_plan)
        # Start=50ms -> origin 100, frame 2=80ms -> 130, exclusive end=147ms -> 100 + 97 = 197
        assert tb_oracle.frames[0].expected_pts == 100
        assert tb_oracle.frames[1].expected_pts == 130
        assert tb_oracle.expected_end_ticks == 197

    def test_vfr_last_source_frame_cut_with_and_without_end_basis(self) -> None:
        raw = json.loads(B02_VFR_PLAN_PATH.read_text(encoding="utf-8"))
        raw["input"]["source_end_pts_ticks"] = 7380
        raw["ops"] = [{"op": "trim", "start": 170, "end_exclusive": 180}]
        raw["expect"].update({"first_id": 170, "last_id": 179, "count": 10})
        plan_with_basis = validate_plan(raw)
        oracle_with_basis = compute_output_oracle(plan_with_basis)
        assert oracle_with_basis.expected_end_ticks == 7380 - raw["input"]["vfr_pts_ticks"][170]

        # Legacy VFR without source_end_pts_ticks or last_frame_duration_ticks
        raw_legacy = copy.deepcopy(raw)
        raw_legacy["input"].pop("source_end_pts_ticks", None)
        raw_legacy["input"].pop("last_frame_duration_ticks", None)
        legacy_plan = validate_plan(raw_legacy)
        legacy_oracle = compute_output_oracle(legacy_plan)
        assert legacy_oracle.expected_end_ticks is None
        assert legacy_oracle.end_time_basis_missing_reason is not None

        raw_bytes, pts_list = _build_raw_and_pts(legacy_oracle)
        rep = validate_raw_stream_against_oracle(
            legacy_oracle,
            raw_bytes,
            pts_list,
            last_frame_duration=25,
            check_end_time=True,
        )
        assert rep.passed is False
        assert "FAIL_END_TIME_BASIS_MISSING" in rep.error_codes

    def test_contract_rejects_invalid_vfr_end_boundary(self) -> None:
        raw = json.loads(B02_VFR_PLAN_PATH.read_text(encoding="utf-8"))
        raw["input"]["source_end_pts_ticks"] = raw["input"]["vfr_pts_ticks"][-1]
        with pytest.raises(ContractValidationError) as exc_info:
            validate_plan(raw)
        assert "E_CONTRACT_VFR_END_PTS_INVALID" in exc_info.value.codes

        raw_conflict = json.loads(B02_VFR_PLAN_PATH.read_text(encoding="utf-8"))
        raw_conflict["input"]["source_end_pts_ticks"] = raw_conflict["input"]["vfr_pts_ticks"][-1] + 50
        raw_conflict["input"]["last_frame_duration_ticks"] = 25
        with pytest.raises(ContractValidationError) as exc_info2:
            validate_plan(raw_conflict)
        assert "E_CONTRACT_VFR_END_PTS_CONFLICT" in exc_info2.value.codes


class TestP0AEndTimeValidatorBoundariesAndFaults:
    def test_tolerance_boundary_inside_and_outside(self) -> None:
        raw = json.loads(B02_PLAN_PATH.read_text(encoding="utf-8"))
        raw["input"]["frames"] = 20
        raw["ops"] = [{"op": "trim", "start": 5, "end_exclusive": 15}]
        raw["expect"].update(
            {"first_id": 5, "last_id": 14, "count": 10, "end_time_tolerance_ticks": 2}
        )
        plan = validate_plan(raw)
        oracle = compute_output_oracle(plan)
        raw_bytes, pts_list = _build_raw_and_pts(oracle)
        # Expected end = round(10/30*1000) = 333, last pts = 300 -> exact dur = 33
        assert oracle.expected_last_duration_ticks == 33

        for delta in (-2, 0, +2):
            rep_ok = validate_raw_stream_against_oracle(
                oracle, raw_bytes, pts_list, last_frame_duration=33 + delta, check_end_time=True
            )
            assert rep_ok.passed is True
            assert rep_ok.end_time_check is not None
            assert rep_ok.end_time_check["delta_ticks"] == delta
            for key in (
                "expected_end_ticks",
                "observed_end_ticks",
                "last_duration_ticks",
                "time_base",
                "duration_source",
                "delta_ticks",
            ):
                assert key in rep_ok.end_time_check

        for delta in (-3, +3):
            rep_fail = validate_raw_stream_against_oracle(
                oracle, raw_bytes, pts_list, last_frame_duration=33 + delta, check_end_time=True
            )
            assert rep_fail.passed is False
            assert "FAIL_END_TIME_MISMATCH" in rep_fail.error_codes
            assert rep_fail.end_time_check is not None
            assert rep_fail.end_time_check["delta_ticks"] == delta

    def test_missing_non_positive_and_conflicting_durations_fail_explicitly(self) -> None:
        plan = validate_plan_file(B02_PLAN_PATH)
        oracle = compute_output_oracle(plan)
        raw_bytes, pts_list = _build_raw_and_pts(oracle)

        rep_missing = validate_raw_stream_against_oracle(
            oracle, raw_bytes, pts_list, last_frame_duration=None, check_end_time=True
        )
        assert rep_missing.passed is False
        assert "FAIL_END_TIME_MISSING_DURATION" in rep_missing.error_codes

        for bad_dur in (0, -5):
            rep_bad = validate_raw_stream_against_oracle(
                oracle, raw_bytes, pts_list, last_frame_duration=bad_dur, check_end_time=True
            )
            assert rep_bad.passed is False
            assert "FAIL_END_TIME_INVALID_DURATION" in rep_bad.error_codes

        # Conflicting frame vs packet duration via internal evaluator
        from veb.validators.b02 import _evaluate_end_time

        info, err = _evaluate_end_time(
            oracle,
            last_frame_pts=9967,
            frame_duration=33,
            frame_pkt_duration=None,
            packet_duration=5000,
            observed_tb=Fraction(1, 1000),
        )
        assert info["passed"] is False
        assert err is not None
        assert err["code"] == "FAIL_END_TIME_DURATION_CONFLICT"

    def test_end_time_failure_does_not_mask_pixel_or_pts_errors(self) -> None:
        plan = validate_plan_file(B02_PLAN_PATH)
        oracle = compute_output_oracle(plan)
        raw_bytes, pts_list = _build_raw_and_pts(oracle)
        # Corrupt frame 0 pixels AND extend last frame duration
        mutated_raw = bytearray(raw_bytes)
        mutated_raw[0] ^= 0xFF
        rep = validate_raw_stream_against_oracle(
            oracle, bytes(mutated_raw), pts_list, last_frame_duration=5000, check_end_time=True
        )
        assert rep.passed is False
        assert "FAIL_FRAME_CONTENT_MISMATCH" in rep.error_codes
        assert "FAIL_END_TIME_MISMATCH" in rep.error_codes


class TestP0ARealMediaEdgeCases:
    def test_cfr_control_extended_and_shortened_real_mkv(self, tmp_path: Path) -> None:
        plan = validate_plan_file(B02_PLAN_PATH)
        manifests_dir = tmp_path / "manifests"
        build_frame_id_fixture(
            plan, output_dir=tmp_path / "fixtures", manifests_dir=manifests_dir
        )
        res = execute_run(
            plan=plan,
            adapter=FFmpegAdapter(),
            manifests_dir=manifests_dir,
            runs_dir=tmp_path / "runs",
            config=RunConfig(instrumentation_mode="bare"),
        )
        assert res.status == "PASS"
        assert res.output_path is not None

        control_rep = validate_output_media(plan, res.output_path)
        assert control_rep.passed is True
        assert control_rep.end_time_check is not None
        assert control_rep.end_time_check["expected_end_ticks"] == 10000
        assert control_rep.end_time_check["observed_end_ticks"] == 10000
        assert control_rep.end_time_check["last_duration_ticks"] == 33

        ffmpeg = shutil.which("ffmpeg")
        assert ffmpeg is not None
        for label, dur_ticks in (("extended", 5000), ("shortened", 10)):
            mut_mkv = tmp_path / f"{label}.mkv"
            subprocess.run(
                [
                    ffmpeg,
                    "-nostdin",
                    "-v",
                    "error",
                    "-y",
                    "-i",
                    str(res.output_path),
                    "-c:v",
                    "copy",
                    "-bsf:v",
                    f"setts=duration=if(eq(N\\,299)\\,{dur_ticks}\\,DURATION)",
                    str(mut_mkv),
                ],
                check=True,
                timeout=30,
            )
            rep = validate_output_media(plan, mut_mkv)
            assert rep.passed is False
            assert "FAIL_END_TIME_MISMATCH" in rep.error_codes
            assert rep.content_error_count == 0
            assert rep.pts_error_count == 0
            assert rep.end_time_check is not None
            assert rep.end_time_check["expected_end_ticks"] == 10000
            assert rep.end_time_check["observed_end_ticks"] == 9967 + dur_ticks
            assert rep.end_time_check["last_duration_ticks"] == dur_ticks

    def test_vfr_original_short_duration_fails_and_corrected_passes(self, tmp_path: Path) -> None:
        plan = validate_plan_file(B02_VFR_PLAN_PATH)
        manifests_dir = tmp_path / "manifests"
        build_frame_id_fixture(
            plan, output_dir=tmp_path / "fixtures", manifests_dir=manifests_dir
        )
        res = execute_run(
            plan=plan,
            adapter=FFmpegAdapter(),
            manifests_dir=manifests_dir,
            runs_dir=tmp_path / "runs",
            config=RunConfig(instrumentation_mode="bare"),
        )
        assert res.status == "PASS"
        assert res.output_path is not None
        ok_rep = validate_output_media(plan, res.output_path)
        assert ok_rep.passed is True
        assert ok_rep.end_time_check is not None
        assert ok_rep.end_time_check["expected_end_ticks"] == 2520
        assert ok_rep.end_time_check["observed_end_ticks"] == 2520
        assert ok_rep.end_time_check["last_duration_ticks"] == 67

        # Replicate vfr_original defect (last packet duration 33 instead of 67)
        ffmpeg = shutil.which("ffmpeg")
        assert ffmpeg is not None
        short_vfr = tmp_path / "vfr_short_last.mkv"
        subprocess.run(
            [
                ffmpeg,
                "-nostdin",
                "-v",
                "error",
                "-y",
                "-i",
                str(res.output_path),
                "-c:v",
                "copy",
                "-bsf:v",
                "setts=duration=if(eq(N\\,59)\\,33\\,DURATION)",
                str(short_vfr),
            ],
            check=True,
            timeout=30,
        )
        bad_rep = validate_output_media(plan, short_vfr)
        assert bad_rep.passed is False
        assert "FAIL_END_TIME_MISMATCH" in bad_rep.error_codes
        assert bad_rep.content_error_count == 0
        assert bad_rep.pts_error_count == 0
        assert bad_rep.end_time_check is not None
        assert bad_rep.end_time_check["expected_end_ticks"] == 2520
        assert bad_rep.end_time_check["observed_end_ticks"] == 2486
        assert bad_rep.end_time_check["last_duration_ticks"] == 33

    @pytest.mark.parametrize(
        "label,fps,frames,start,end_exc,origin",
        [
            ("single_frame", [30, 1], 10, 3, 4, 0),
            ("ntsc_29_97", [30000, 1001], 60, 0, 30, 0),
            ("nonzero_origin", [30, 1], 30, 3, 18, 500),
            ("cfr_last_cut_24fps", [24, 1], 20, 0, 20, 0),
            ("cfr_three_frames_30fps", [30, 1], 10, 0, 3, 0),
        ],
    )
    def test_edge_case_cfr_plans_end_to_end(
        self,
        tmp_path: Path,
        label: str,
        fps: list[int],
        frames: int,
        start: int,
        end_exc: int,
        origin: int,
    ) -> None:
        raw = json.loads(B02_PLAN_PATH.read_text(encoding="utf-8"))
        raw["id"] = f"B02_{label.upper()}"
        raw["fixture_id"] = f"fix-{label}"
        raw["input"].update({"width": 32, "height": 32, "fps": fps, "frames": frames})
        raw["ops"] = [{"op": "trim", "start": start, "end_exclusive": end_exc}]
        raw["expect"].update(
            {
                "first_id": start,
                "last_id": end_exc - 1,
                "count": end_exc - start,
                "pts_origin": origin,
                "pts_tolerance_ticks": 0,
            }
        )
        plan = validate_plan(raw)
        manifests_dir = tmp_path / "manifests"
        build_frame_id_fixture(
            plan, output_dir=tmp_path / "fixtures", manifests_dir=manifests_dir
        )
        res = execute_run(
            plan=plan,
            adapter=FFmpegAdapter(),
            manifests_dir=manifests_dir,
            runs_dir=tmp_path / "runs",
            config=RunConfig(instrumentation_mode="bare"),
        )
        assert res.status == "PASS", f"{label} failed: {res.reason_code} {res.reason}"
        assert res.output_path is not None
        rep = validate_output_media(plan, res.output_path)
        assert rep.passed is True
        assert rep.end_time_check is not None
        assert rep.end_time_check["delta_ticks"] == 0

    def test_vfr_cut_to_last_source_frame_end_to_end(self, tmp_path: Path) -> None:
        raw = json.loads(B02_VFR_PLAN_PATH.read_text(encoding="utf-8"))
        raw["id"] = "B02_VFR_LAST_CUT"
        raw["fixture_id"] = "fix-vfr-last-cut"
        raw["input"]["source_end_pts_ticks"] = 7380
        raw["ops"] = [{"op": "trim", "start": 160, "end_exclusive": 180}]
        raw["expect"].update({"first_id": 160, "last_id": 179, "count": 20})
        plan = validate_plan(raw)
        manifests_dir = tmp_path / "manifests"
        build_frame_id_fixture(
            plan, output_dir=tmp_path / "fixtures", manifests_dir=manifests_dir
        )
        res = execute_run(
            plan=plan,
            adapter=FFmpegAdapter(),
            manifests_dir=manifests_dir,
            runs_dir=tmp_path / "runs",
            config=RunConfig(instrumentation_mode="bare"),
        )
        assert res.status == "PASS", f"VFR last cut failed: {res.reason_code} {res.reason}"
        assert res.output_path is not None
        rep = validate_output_media(plan, res.output_path)
        assert rep.passed is True
        assert rep.end_time_check is not None
        assert rep.end_time_check["last_duration_ticks"] == 25

    def test_auxiliary_longer_audio_stream_does_not_fool_video_end_time(
        self, tmp_path: Path
    ) -> None:
        """Mux a 5s audio stream onto a 1s video stream; validator must read v:0 end-time (1000ms), not format.duration (5000ms)."""
        raw = json.loads(B02_PLAN_PATH.read_text(encoding="utf-8"))
        raw["id"] = "B02_AUX_AUDIO"
        raw["fixture_id"] = "fix-aux-audio"
        raw["input"].update({"width": 32, "height": 32, "fps": [30, 1], "frames": 30})
        raw["ops"] = [{"op": "trim", "start": 0, "end_exclusive": 30}]
        raw["output"]["audio"] = True
        raw["expect"].update({"first_id": 0, "last_id": 29, "count": 30})
        plan = validate_plan(raw)
        manifests_dir = tmp_path / "manifests"
        manifest = build_frame_id_fixture(
            plan, output_dir=tmp_path / "fixtures", manifests_dir=manifests_dir
        )
        video_mkv = Path(manifest["media_path"])
        ffmpeg = shutil.which("ffmpeg")
        assert ffmpeg is not None
        muxed_mkv = tmp_path / "video_1s_audio_5s.mkv"
        subprocess.run(
            [
                ffmpeg,
                "-nostdin",
                "-v",
                "error",
                "-y",
                "-i",
                str(video_mkv),
                "-f",
                "lavfi",
                "-i",
                "anullsrc=r=48000:cl=mono",
                "-t",
                "5",
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
                "-c:v",
                "copy",
                "-c:a",
                "pcm_s16le",
                str(muxed_mkv),
            ],
            check=True,
            timeout=30,
        )
        rep = validate_media_against_oracle(compute_output_oracle(plan), muxed_mkv)
        assert rep.passed is True, f"Auxiliary audio stream polluted video end-time: {rep.to_dict()}"
        assert rep.end_time_check is not None
        assert rep.end_time_check["expected_end_ticks"] == 1000
        assert rep.end_time_check["observed_end_ticks"] == 1000

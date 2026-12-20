"""B01 regression tests for contract, synthetic BT.709 fixture, validator, quality metrics, and mutations."""

from __future__ import annotations

import json
from fractions import Fraction
from pathlib import Path

import pytest

from veb.contracts import ContractValidationError

REPO_ROOT = Path(__file__).resolve().parents[2]


class TestB01ContractAndMetricsMath:
    def test_validates_b01_fixed_plan_and_rejects_invalid_fields(self) -> None:
        from veb.contracts.b01 import validate_b01_plan, validate_b01_plan_file

        plan = validate_b01_plan_file(REPO_ROOT / "plans" / "b01.json")
        assert plan.id == "B01"
        assert plan.scenario_kind == "b01"
        assert plan.input.width == 640
        assert plan.input.height == 360
        assert plan.input.frames == 300
        assert plan.input.fps == Fraction(30, 1)
        assert plan.output.color_primaries == "bt709"
        assert plan.output.color_range == "tv"
        assert plan.output.audio is False

        bad_raw = json.loads((REPO_ROOT / "plans" / "b01.json").read_text(encoding="utf-8"))
        bad_raw["unknown_extra_field"] = True
        with pytest.raises(ContractValidationError):
            validate_b01_plan(bad_raw)

    def test_exact_bitrate_and_fps_rtf_math(self) -> None:
        from veb.validators.b01 import compute_bitrate_bps, compute_fps_and_rtf

        assert compute_bitrate_bps(1_250_000, Fraction(10, 1)) == pytest.approx(1_000_000.0)
        fps, rtf = compute_fps_and_rtf(verified_frames=300, export_ns=2_000_000_000, source_duration_s=Fraction(10, 1))
        assert fps == pytest.approx(150.0)
        assert rtf == pytest.approx(0.2)

    def test_empty_or_truncated_quality_log_is_rejected(self, tmp_path: Path) -> None:
        from veb.validators.b01 import parse_psnr_stats_file, parse_ssim_stats_file

        empty_ssim = tmp_path / "empty_ssim.log"
        empty_ssim.write_text("", encoding="utf-8")
        with pytest.raises(ValueError, match="frame count"):
            parse_ssim_stats_file(empty_ssim, expected_frames=30)

        short_psnr = tmp_path / "short_psnr.log"
        short_psnr.write_text("n:1 mse_avg:0.00 mse_y:0.00 mse_u:0.00 mse_v:0.00 psnr_avg:inf\n", encoding="utf-8")
        with pytest.raises(ValueError, match="frame count"):
            parse_psnr_stats_file(short_psnr, expected_frames=30)


class TestB01FixtureValidatorAndMutations:
    def _small_b01_plan_dict(self, *, profile: str = "composite_sd", width: int = 320, height: int = 180, frames: int = 30) -> dict:
        return {
            "schema_version": "1.0",
            "scenario_kind": "b01",
            "id": "B01_SMALL_TEST",
            "layer": "L1",
            "fixture_id": f"b01-{profile}-{width}x{height}-{frames}",
            "project_id": f"veb-b01-{profile}",
            "seed": 202601,
            "input": {
                "width": width,
                "height": height,
                "fps": [30, 1],
                "frames": frames,
                "profile": profile,
                "pixel_format": "yuv420p",
                "color_primaries": "bt709",
                "color_trc": "bt709",
                "colorspace": "bt709",
                "color_range": "tv",
                "sar": "1:1",
                "audio": False,
            },
            "ops": [
                {
                    "op": "encode",
                    "encoder": "libx264",
                    "preset": "medium",
                    "crf": 23,
                    "gop": 30,
                    "bframes": 2,
                    "threads": 2,
                }
            ],
            "output": {
                "container": "mp4",
                "codec": "h264",
                "pixel_format": "yuv420p",
                "color_primaries": "bt709",
                "color_trc": "bt709",
                "colorspace": "bt709",
                "color_range": "tv",
                "sar": "1:1",
                "audio": False,
                "video_stream_count": 1,
                "allow_attached_pic": False,
            },
            "expect": {
                "count": frames,
                "pts_origin": 0,
                "pts_rounding": "half_away_from_zero",
                "pts_tolerance_ticks": 1,
                "end_time_tolerance_ticks": 1,
                "require_vmaf": False,
            },
            "timeout_s": 60,
            "required": True,
        }

    def test_self_comparison_degraded_control_and_all_b01_mutations(self, tmp_path: Path) -> None:
        from veb.adapters import FFmpegAdapter
        from veb.contracts.b01 import validate_b01_plan
        from veb.fixtures.b01 import build_b01_fixture
        from veb.mutations.b01 import evaluate_validator_on_b01_mutations
        from veb.validators.b01 import validate_b01_output, validate_b01_source

        plan = validate_b01_plan(self._small_b01_plan_dict())
        manifest = build_b01_fixture(
            plan,
            output_dir=tmp_path / "fixtures",
            manifests_dir=tmp_path / "manifests",
        )
        assert manifest["font_hash"]
        assert manifest["roi_boxes"]
        assert manifest["expected_positions"]
        src_mkv = Path(manifest["media_path"])

        src_report = validate_b01_source(plan, src_mkv)
        assert src_report.passed is True

        # Self-comparison: lossless source vs source must yield SSIM=1.0, MSE=0.0, explicit exact-match PSNR (no JSON inf)
        self_rep = validate_b01_output(
            plan,
            src_mkv,
            reference_media=src_mkv,
            source_manifest=manifest,
            work_dir=tmp_path / "self_cmp",
            check_output_codec=False,
        )
        assert self_rep.quality["ssim"]["mean"] == pytest.approx(1.0, abs=1e-6)
        assert self_rep.quality["psnr"]["mse_total"] == pytest.approx(0.0, abs=1e-9)
        assert self_rep.quality["psnr"]["psnr_db"] is None
        assert self_rep.quality["psnr"]["status"] == "EXACT_MATCH_MSE_ZERO"
        # Ensure JSON serialization has no NaN/Infinity
        json.dumps(self_rep.to_dict(), allow_nan=False)

        # Encode golden H.264 output via FFmpegAdapter
        adapter = FFmpegAdapter()
        job = adapter.prepare(plan, workdir=tmp_path / "golden_job", input_path=src_mkv)
        spec = adapter.build(job)
        import subprocess
        subprocess.run(spec.argv, check=True)
        golden_mp4 = spec.expected_output_path

        golden_rep = validate_b01_output(
            plan,
            golden_mp4,
            reference_media=src_mkv,
            source_manifest=manifest,
            work_dir=tmp_path / "golden_val",
        )
        assert golden_rep.passed is True
        assert golden_rep.error_codes == []
        assert golden_rep.size["file_size_bytes"] > 0
        assert golden_rep.size["video_stream_bytes"] > 0
        assert golden_rep.size["video_stream_bytes"] <= golden_rep.size["file_size_bytes"]
        assert golden_rep.quality["ssim"]["frame_count"] == 30
        assert golden_rep.quality["roi_metrics"]

        # Full B01 mutation suite must pass release gate (0 FN, 0 FP, 0 invalid injection)
        mut_summary = evaluate_validator_on_b01_mutations(
            plan=plan,
            golden_output_mp4=golden_mp4,
            source_manifest=manifest,
            work_dir=tmp_path / "mutations",
        )
        assert mut_summary.release_gate_passed is True
        assert mut_summary.invalid_injection_count == 0
        assert mut_summary.wrong_reason_count == 0
        assert mut_summary.fn == 0
        assert mut_summary.fp == 0

    def test_four_distinct_content_regime_profiles_produce_distinct_sources(
        self, tmp_path: Path
    ) -> None:
        from veb.contracts.b01 import validate_b01_plan
        from veb.fixtures.b01 import build_b01_fixture

        hashes: set[str] = set()
        pixel_hashes: set[str] = set()
        for profile in ("static_detail", "fast_motion", "low_light", "color_pattern"):
            plan = validate_b01_plan(
                self._small_b01_plan_dict(profile=profile, width=320, height=180, frames=10)
            )
            m = build_b01_fixture(
                plan,
                output_dir=tmp_path / "fixtures",
                manifests_dir=tmp_path / "manifests",
            )
            hashes.add(m["sha256"])
            assert m["decoded_pixels_format"] == "yuv420p"
            assert m["decoded_pixels_bytes"] == 320 * 180 * 3 // 2 * 10
            assert len(m["decoded_pixels_sha256"]) == 64
            pixel_hashes.add(m["decoded_pixels_sha256"])
        assert len(hashes) == 4
        assert len(pixel_hashes) == 4

    def test_official_1080p_four_profile_plans_validate_distinctly(self) -> None:
        from veb.contracts.b01 import validate_b01_plan_file

        expected_profiles = {
            "b01_1080p_static_detail.json": "static_detail",
            "b01_1080p_fast_motion.json": "fast_motion",
            "b01_1080p_low_light.json": "low_light",
            "b01_1080p_color_pattern.json": "color_pattern",
        }
        seen_ids: set[str] = set()
        seen_hashes: set[str] = set()
        for fname, prof in expected_profiles.items():
            p = validate_b01_plan_file(Path("plans") / fname)
            assert p.input.width == 1920
            assert p.input.height == 1080
            assert p.input.frames == 300
            assert p.input.profile == prof
            assert p.input.color_primaries == "bt709"
            assert p.input.color_range == "tv"
            assert p.input.pixel_format == "yuv420p"
            seen_ids.add(p.id)
            seen_hashes.add(p.sha256)
        assert len(seen_ids) == 4
        assert len(seen_hashes) == 4

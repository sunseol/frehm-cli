"""B01-Q equal-quality selection rule, boundary tests, and real CRF sweep + locked re-verification tests."""

from __future__ import annotations

import json
from fractions import Fraction
from pathlib import Path
from unittest.mock import patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


class TestB01QualitySelectionRules:
    def test_exact_boundary_tie_and_unreached_rules_match_reference_vectors(self) -> None:
        from veb.scenarios.b01_quality import select_equal_quality_candidate

        # Exact boundaries 0.948 and 0.952 legal; 0.94799 outside -> pick 22 (smallest bytes)
        sel1 = select_equal_quality_candidate(
            [
                {"crf": 18, "score": "0.952", "video_stream_bytes": 200},
                {"crf": 22, "score": "0.948", "video_stream_bytes": 150},
                {"crf": 26, "score": "0.94799", "video_stream_bytes": 90},
            ],
            target=Fraction(95, 100),
            tolerance=Fraction(2, 1000),
        )
        assert sel1["status"] == "SELECTED"
        assert sel1["selected_crf"] == 22

        # All outside [0.948, 0.952] -> TARGET_UNREACHED
        sel2 = select_equal_quality_candidate(
            [
                {"crf": 18, "score": "0.953", "video_stream_bytes": 100},
                {"crf": 26, "score": "0.947", "video_stream_bytes": 90},
            ],
            target=Fraction(95, 100),
            tolerance=Fraction(2, 1000),
        )
        assert sel2["status"] == "TARGET_UNREACHED"
        assert sel2["selected_crf"] is None

        # Exact byte tie -> pick lower CRF (20 over 24)
        sel3 = select_equal_quality_candidate(
            [
                {"crf": 24, "score": "0.950", "video_stream_bytes": 120},
                {"crf": 20, "score": "0.949", "video_stream_bytes": 120},
            ],
            target=Fraction(95, 100),
            tolerance=Fraction(2, 1000),
        )
        assert sel3["status"] == "SELECTED"
        assert sel3["selected_crf"] == 20

    def test_refinement_plan_covers_straddling_intervals_and_closest_neighbors(self) -> None:
        from veb.scenarios.b01_quality import compute_integer_refinement_crfs

        # Non-monotonic coarse points straddling 0.950 across two intervals
        coarse = [
            {"crf": 14, "score": 0.990},
            {"crf": 18, "score": 0.975},
            {"crf": 22, "score": 0.960},
            {"crf": 26, "score": 0.942},
            {"crf": 30, "score": 0.951},  # deliberate non-monotonic jump
            {"crf": 34, "score": 0.920},
            {"crf": 38, "score": 0.880},
        ]
        refine = compute_integer_refinement_crfs(coarse, target=0.950, tolerance=0.002)
        # Must include integers in (22..26), (26..30), (30..34) and neighbors of closest (30 -> 29, 31)
        for c in (23, 24, 25, 27, 28, 29, 31, 32, 33):
            assert c in refine


class TestB01QualityEndToEndAndUnsupported:
    def test_b01_quality_plan_validates_and_runs_sweep_plus_locked_reverify(
        self, tmp_path: Path
    ) -> None:
        from veb.adapters import FFmpegAdapter
        from veb.fixtures.b01 import build_b01_fixture
        from veb.runner import RunConfig, execute_run
        from veb.scenarios import load_any_plan_file

        plan = load_any_plan_file(REPO_ROOT / "plans" / "b01_quality.json")
        assert plan.id == "B01_QUALITY"
        assert plan.encode_op.op == "encode_quality_target"

        # Fast 30-frame derivative of b01_quality for unit-speed real sweep + locked reverify
        raw = json.loads((REPO_ROOT / "plans" / "b01_quality.json").read_text(encoding="utf-8"))
        raw["id"] = "B01_QUALITY_FAST"
        raw["fixture_id"] = "b01-quality-fast-30f"
        raw["input"]["width"] = 320
        raw["input"]["height"] = 180
        raw["input"]["frames"] = 30
        raw["expect"]["count"] = 30
        raw["ops"][0]["preset"] = "veryfast"
        from veb.contracts.b01 import validate_b01_plan

        fast_plan = validate_b01_plan(raw)
        manifests_dir = tmp_path / "manifests"
        build_b01_fixture(fast_plan, output_dir=tmp_path / "fixtures", manifests_dir=manifests_dir)

        res = execute_run(
            plan=fast_plan,
            adapter=FFmpegAdapter(),
            manifests_dir=manifests_dir,
            runs_dir=tmp_path / "runs",
            config=RunConfig(instrumentation_mode="bare", cache_mode="warm"),
        )
        assert res.status == "PASS"
        q_summary = json.loads((res.run_dir / "artifacts" / "b01_quality_summary.json").read_text("utf-8"))
        assert q_summary["selection"]["status"] == "SELECTED"
        assert q_summary["locked_reverify"]["passed"] is True
        assert q_summary["locked_reverify"]["within_target"] is True
        assert q_summary["search_summary"]["total_export_ns"] > 0
        assert q_summary["locked_reverify"]["export_ns"] > 0
        # Locked verification is a separate sub-run directory from search runs
        assert (res.run_dir / "subruns" / "locked_reverify").is_dir()

    def test_vmaf_required_profile_returns_unsupported_when_libvmaf_absent(
        self, tmp_path: Path
    ) -> None:
        from veb.adapters import FFmpegAdapter
        from veb.contracts.b01 import validate_b01_plan
        from veb.fixtures.b01 import build_b01_fixture
        from veb.runner import RunConfig, execute_run

        raw = json.loads((REPO_ROOT / "plans" / "b01.json").read_text(encoding="utf-8"))
        raw["id"] = "B01_VMAF_REQ"
        raw["fixture_id"] = "b01-vmaf-req-20f"
        raw["input"]["width"] = 320
        raw["input"]["height"] = 180
        raw["input"]["frames"] = 20
        raw["expect"]["count"] = 20
        raw["expect"]["require_vmaf"] = True
        plan = validate_b01_plan(raw)

        manifests_dir = tmp_path / "manifests"
        build_b01_fixture(plan, output_dir=tmp_path / "fixtures", manifests_dir=manifests_dir)

        with patch("veb.validators.b01.detect_libvmaf_support", return_value=(False, "libvmaf unavailable in mock env")):
            res = execute_run(
                plan=plan,
                adapter=FFmpegAdapter(),
                manifests_dir=manifests_dir,
                runs_dir=tmp_path / "runs",
                config=RunConfig(instrumentation_mode="bare", cache_mode="warm"),
            )
        assert res.status == "UNSUPPORTED"
        assert res.reason_code == "E_VMAF_UNSUPPORTED"

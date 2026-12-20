"""B03-V regression tests for 10-clip contract, independent oracle, fixture, concat execution, and 9-boundary checks."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from veb.contracts import ContractValidationError

REPO_ROOT = Path(__file__).resolve().parents[2]


class TestB03ContractAndOracle:
    def test_validates_b03_plan_and_oracle_matches_300_frames_and_9_joins(self) -> None:
        from veb.contracts.b03 import validate_b03_plan, validate_b03_plan_file
        from veb.oracle.b03 import compute_b03_oracle

        plan = validate_b03_plan_file(REPO_ROOT / "plans" / "b03.json")
        assert plan.id == "B03"
        assert plan.scenario_kind == "b03"
        assert [c.frames for c in plan.clips] == [1, 29, 31, 7, 53, 19, 60, 2, 43, 55]
        assert plan.expect.total_frames == 300
        assert plan.output.audio is False

        oracle = compute_b03_oracle(plan)
        assert oracle.total_frames == 300
        assert oracle.expected_pts_at(0) == 0
        assert oracle.expected_pts_at(299) == 9967
        assert oracle.expected_end_ticks == 10000
        assert len(oracle.joins) == 9

        expected_joins = [
            (1, (0, 0), (1, 0), 1600),
            (30, (1, 28), (2, 0), 48000),
            (61, (2, 30), (3, 0), 97600),
            (68, (3, 6), (4, 0), 108800),
            (121, (4, 52), (5, 0), 193600),
            (140, (5, 18), (6, 0), 224000),
            (200, (6, 59), (7, 0), 320000),
            (202, (7, 1), (8, 0), 323200),
            (245, (8, 42), (9, 0), 392000),
        ]
        for join, (g, left, right, asamp) in zip(oracle.joins, expected_joins):
            assert join.first_global == g
            assert (join.left_clip_id, join.left_local_index) == left
            assert (join.right_clip_id, join.right_local_index) == right
            assert join.audio_sample == asamp

        # Reject invalid clip_id in concat order
        bad_raw = json.loads((REPO_ROOT / "plans" / "b03.json").read_text(encoding="utf-8"))
        bad_raw["ops"][0]["order"] = [0, 99]
        with pytest.raises(ContractValidationError):
            validate_b03_plan(bad_raw)


class TestB03VideoConcatEndToEnd:
    def test_b03_v_10_clips_build_concat_and_verify_300_frames_9_boundaries(
        self, tmp_path: Path
    ) -> None:
        from veb.adapters import FFmpegAdapter
        from veb.contracts.b03 import validate_b03_plan, validate_b03_plan_file
        from veb.fixtures.b03 import build_b03_fixture
        from veb.runner import RunConfig, execute_run

        plan = validate_b03_plan_file(REPO_ROOT / "plans" / "b03.json")
        manifests_dir = tmp_path / "manifests"
        bundle = build_b03_fixture(
            plan,
            output_dir=tmp_path / "fixtures",
            manifests_dir=manifests_dir,
        )
        assert len(bundle["clips"]) == 10
        assert bundle["bundle_sha256"]
        assert bundle["source_set_hash"]
        assert bundle["verified_frames"] == 300

        # Reordering the same clips produces a DIFFERENT bundle_sha256 but SAME source_set_hash
        rev_raw = json.loads((REPO_ROOT / "plans" / "b03.json").read_text(encoding="utf-8"))
        rev_raw["id"] = "B03_REV"
        rev_raw["fixture_id"] = "b03-rev-check"
        rev_raw["ops"][0]["order"] = list(reversed(rev_raw["ops"][0]["order"]))
        rev_plan = validate_b03_plan(rev_raw)
        rev_bundle = build_b03_fixture(
            rev_plan,
            output_dir=tmp_path / "fixtures_rev",
            manifests_dir=manifests_dir,
        )
        assert rev_bundle["bundle_sha256"] != bundle["bundle_sha256"]
        assert rev_bundle["source_set_hash"] == bundle["source_set_hash"]

        # Execute real FFmpeg concat via shared runner
        res = execute_run(
            plan=plan,
            adapter=FFmpegAdapter(),
            manifests_dir=manifests_dir,
            runs_dir=tmp_path / "runs",
            config=RunConfig(instrumentation_mode="bare", cache_mode="warm"),
        )
        assert res.status == "PASS"
        checks = res.verdict["checks"]
        assert checks["passed"] is True
        assert checks["observed_frame_count"] == 300
        assert checks["end_time_check"]["observed_end_ticks"] == 10000
        assert len(checks["boundaries"]) == 9
        for b in checks["boundaries"]:
            assert b["passed"] is True
            assert len(b["window_frames"]) >= 2

    def test_b03_handles_korean_and_space_filenames(self, tmp_path: Path) -> None:
        from veb.adapters import FFmpegAdapter
        from veb.contracts.b03 import validate_b03_plan
        from veb.fixtures.b03 import build_b03_fixture
        from veb.runner import RunConfig, execute_run

        raw = json.loads((REPO_ROOT / "plans" / "b03.json").read_text(encoding="utf-8"))
        raw["id"] = "B03_UNICODE"
        raw["fixture_id"] = "b03-한글 공백-v1"
        raw["clips"] = [
            {"clip_id": 0, "frames": 3, "filename": "클립 00 시작.mkv"},
            {"clip_id": 1, "frames": 6, "filename": "클립 01 중간 테스트.mkv"},
            {"clip_id": 2, "frames": 6, "filename": "클립 02 끝.mkv"},
        ]
        raw["ops"][0]["order"] = [0, 1, 2]
        raw["expect"]["total_frames"] = 15
        plan = validate_b03_plan(raw)

        manifests_dir = tmp_path / "manifests"
        build_b03_fixture(plan, output_dir=tmp_path / "fixtures", manifests_dir=manifests_dir)
        res = execute_run(
            plan=plan,
            adapter=FFmpegAdapter(),
            manifests_dir=manifests_dir,
            runs_dir=tmp_path / "runs",
            config=RunConfig(instrumentation_mode="bare", cache_mode="warm"),
        )
        assert res.status == "PASS"
        assert res.verdict["checks"]["observed_frame_count"] == 15

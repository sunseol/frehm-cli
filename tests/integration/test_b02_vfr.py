"""T01/T02/T03/T04 tests for B02 VFR timestamp contract, fixture, oracle, adapter, and mutations."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from veb.adapters import FFmpegAdapter
from veb.contracts import ContractValidationError, validate_plan, validate_plan_file
from veb.fixtures import build_frame_id_fixture
from veb.mutations import evaluate_validator_on_b02_mutations, inject_vfr_avg_fps_drift_mutation
from veb.oracle import compute_output_oracle, compute_source_oracle
from veb.runner import RunConfig, execute_run
from veb.validators import validate_output_media, validate_source_media

REPO_ROOT = Path(__file__).resolve().parents[2]
B02_VFR_PLAN_PATH = REPO_ROOT / "plans" / "b02_vfr.json"


def _load_vfr_dict() -> dict:
    return json.loads(B02_VFR_PLAN_PATH.read_text(encoding="utf-8"))


class TestVfrContractValidation:
    def test_official_b02_vfr_plan_passes(self) -> None:
        plan = validate_plan_file(B02_VFR_PLAN_PATH)
        assert plan.id == "B02_VFR"
        assert plan.input.timing_mode == "vfr"
        assert plan.input.vfr_pts_ticks is not None
        assert len(plan.input.vfr_pts_ticks) == plan.input.frames

    def test_rejects_vfr_without_pts_list(self) -> None:
        raw = _load_vfr_dict()
        del raw["input"]["vfr_pts_ticks"]
        with pytest.raises(ContractValidationError) as exc_info:
            validate_plan(raw)
        assert "E_CONTRACT_VFR_PTS_REQUIRED" in exc_info.value.codes

    def test_rejects_cfr_with_vfr_pts_list(self) -> None:
        raw = _load_vfr_dict()
        raw["input"]["timing_mode"] = "cfr"
        with pytest.raises(ContractValidationError) as exc_info:
            validate_plan(raw)
        assert "E_CONTRACT_CFR_VFR_CONFLICT" in exc_info.value.codes

    def test_rejects_vfr_pts_length_mismatch(self) -> None:
        raw = _load_vfr_dict()
        raw["input"]["vfr_pts_ticks"] = raw["input"]["vfr_pts_ticks"][:-1]
        with pytest.raises(ContractValidationError) as exc_info:
            validate_plan(raw)
        assert "E_CONTRACT_VFR_LENGTH_MISMATCH" in exc_info.value.codes

    def test_rejects_vfr_non_monotonic_pts(self) -> None:
        raw = _load_vfr_dict()
        raw["input"]["vfr_pts_ticks"][10] = raw["input"]["vfr_pts_ticks"][9]
        with pytest.raises(ContractValidationError) as exc_info:
            validate_plan(raw)
        assert "E_CONTRACT_VFR_NON_MONOTONIC" in exc_info.value.codes


class TestVfrOracleFixtureAdapterAndMutations:
    def test_vfr_oracle_shifts_by_exact_source_pts_not_average_fps(self) -> None:
        plan = validate_plan_file(B02_VFR_PLAN_PATH)
        src_pts = plan.input.vfr_pts_ticks
        assert src_pts is not None
        trim = plan.trim_op

        src_oracle = compute_source_oracle(plan)
        assert [f.expected_pts for f in src_oracle.frames] == list(src_pts)

        out_oracle = compute_output_oracle(plan)
        start_pts = src_pts[trim.start]
        expected_shifted = [
            plan.expect.pts_origin + (src_pts[trim.start + j] - start_pts)
            for j in range(trim.end_exclusive - trim.start)
        ]
        assert [f.expected_pts for f in out_oracle.frames] == expected_shifted
        assert out_oracle.frames[0].expected_pts == 0

    def test_vfr_fixture_runner_and_avg_fps_fault_detection_end_to_end(self, tmp_path: Path) -> None:
        plan = validate_plan_file(B02_VFR_PLAN_PATH)
        manifests_dir = tmp_path / "manifests"
        manifest = build_frame_id_fixture(
            plan,
            output_dir=tmp_path / "fixtures_cache",
            manifests_dir=manifests_dir,
            project_id="veb-synthetic-b02-vfr",
        )
        assert manifest["roundtrip_verified"] is True
        assert manifest["verified_frames"] == plan.input.frames
        assert manifest["verified_pts_max_delta_ticks"] == 0

        # Source media passes full ID + VFR PTS validation
        src_rep = validate_source_media(plan, Path(manifest["media_path"]))
        assert src_rep.passed is True
        assert src_rep.total_errors == 0

        # FFmpegAdapter executed via T05 runner passes full VFR output validation
        run_res = execute_run(
            plan=plan,
            adapter=FFmpegAdapter(),
            manifests_dir=manifests_dir,
            runs_dir=tmp_path / "runs",
            config=RunConfig(instrumentation_mode="bare", cache_mode="cold"),
        )
        assert run_res.status == "PASS", run_res.reason
        assert run_res.output_path is not None

        # Inject VFR-specific fault: resample PTS using average FPS while keeping pixels identical
        bad_avg_fps_mkv = tmp_path / "vfr_avg_fps_fault.mkv"
        detail = inject_vfr_avg_fps_drift_mutation(run_res.output_path, bad_avg_fps_mkv, plan=plan)
        assert detail["verified"] is True
        fault_rep = validate_output_media(plan, bad_avg_fps_mkv)
        assert fault_rep.passed is False
        assert "FAIL_PTS_MISMATCH" in fault_rep.error_codes
        assert fault_rep.content_error_count == 0
        assert fault_rep.pts_error_count > 0

        # Full mutation suite on VFR golden output must pass release gate (including VFR fault)
        mut_summary = evaluate_validator_on_b02_mutations(
            plan=plan,
            golden_output_mkv=run_res.output_path,
            work_dir=tmp_path / "mutations_vfr",
        )
        assert mut_summary.release_gate_passed is True
        assert any(r.mutation_id == "M_VFR_AVG_FPS_DRIFT" for r in mut_summary.results)

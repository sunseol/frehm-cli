"""T04 Mutation Testing suite for B02 validator self-verification (M01, M02, M07, M08, M12, M15, PTS faults)."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from veb.contracts import validate_plan, validate_plan_file
from veb.fixtures import build_frame_id_fixture
from veb.mutations import (
    MutationSuiteSummary,
    evaluate_validator_on_b02_mutations,
    inject_m08_corrupt_stream_packets,
    inject_m08_pixel_corruption,
    inject_single_pts_offset_mutation,
    score_mutation_results,
)
from veb.validators import ValidationReport, ValidatorEnvironmentError, validate_output_media

REPO_ROOT = Path(__file__).resolve().parents[2]
B02_PLAN_PATH = REPO_ROOT / "plans" / "b02.json"
B02_VFR_PLAN_PATH = REPO_ROOT / "plans" / "b02_vfr.json"


def _build_normal_b02_output(tmp_path: Path) -> tuple[Path, Path]:
    plan = validate_plan_file(B02_PLAN_PATH)
    manifest = build_frame_id_fixture(
        plan,
        output_dir=tmp_path / "fixtures",
        manifests_dir=tmp_path / "manifests",
    )
    in_mkv = Path(manifest["media_path"])
    out_mkv = tmp_path / "golden_out.mkv"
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
    return in_mkv, out_mkv


class TestB02MutationSuite:
    def test_full_b02_mutation_suite_passes_release_gate(self, tmp_path: Path) -> None:
        plan = validate_plan_file(B02_PLAN_PATH)
        _, golden_out = _build_normal_b02_output(tmp_path)

        summary = evaluate_validator_on_b02_mutations(
            plan=plan,
            golden_output_mkv=golden_out,
            work_dir=tmp_path / "mutations",
        )
        assert isinstance(summary, MutationSuiteSummary)

        by_id = {r.mutation_id: r for r in summary.results}
        required_ids = {
            "M15",
            "M01",
            "M02",
            "M07",
            "M08",
            "M08_PIXEL",
            "M12",
            "M_PTS_ORIGIN",
            "M_PTS_DRIFT",
            "M_PTS_BOUNDARY_OUT",
        }
        assert required_ids.issubset(by_id.keys())

        # Every mutant must pass its own injection precondition check
        for mid, res in by_id.items():
            assert res.injection_verified is True, f"{mid} failed injection verification: {res.injection_detail}"
            assert res.validator_crashed is False, f"{mid} crashed validator"
            assert res.matched_expectation is True, (
                f"{mid} did not match expectation: expected={res.expected_verdict}/{res.expected_error_codes}, "
                f"observed={res.observed_verdict}/{res.observed_error_codes}"
            )

        # Specific frame-level diagnostic checks
        assert by_id["M15"].observed_verdict == "PASS"
        assert "FAIL_LENGTH_MISMATCH" in by_id["M01"].observed_error_codes
        assert by_id["M02"].report is not None
        assert by_id["M02"].report.first_content_error is not None
        assert by_id["M02"].report.first_content_error["frame_index"] == 150
        assert by_id["M02"].report.first_content_error["observed_id"] == 449

        assert by_id["M12"].report is not None
        assert by_id["M12"].report.first_content_error is not None
        assert by_id["M12"].report.first_content_error["frame_index"] == 0
        assert by_id["M12"].report.first_content_error["is_all_black"] is True

        assert "FAIL_PTS_ORIGIN_MISMATCH" in by_id["M_PTS_ORIGIN"].observed_error_codes
        assert by_id["M_PTS_DRIFT"].report is not None
        assert by_id["M_PTS_DRIFT"].report.first_pts_error is not None
        assert by_id["M_PTS_DRIFT"].report.first_pts_error["frame_index"] == 150

        assert by_id["M_PTS_BOUNDARY_OUT"].report is not None
        assert by_id["M_PTS_BOUNDARY_OUT"].report.first_pts_error is not None
        assert by_id["M_PTS_BOUNDARY_OUT"].report.first_pts_error["frame_index"] == 150
        assert by_id["M_PTS_BOUNDARY_OUT"].report.first_pts_error["delta_ticks"] == 1

        # Metrics and release gate checks (9 valid faults including M08_PIXEL + 1 clean control)
        assert summary.release_gate_passed is True
        assert summary.tp == 9
        assert summary.fn == 0
        assert summary.tn == 1
        assert summary.fp == 0
        assert summary.invalid_injection_count == 0
        assert summary.wrong_reason_count == 0
        assert summary.validator_crash_count == 0
        assert summary.env_error_count == 0
        assert summary.mutation_score == pytest.approx(1.0)
        assert summary.recall == pytest.approx(1.0)
        assert summary.precision == pytest.approx(1.0)
        assert summary.false_positive_rate == pytest.approx(0.0)
        assert summary.false_negative_rate == pytest.approx(0.0)
        assert summary.denominators["planned_fault_cases"] == 9
        assert summary.denominators["fault_cases"] == 9
        assert summary.denominators["invalid_injection_cases"] == 0
        assert summary.denominators["control_cases"] == 1
        assert by_id["M08"].observed_error_codes == ("FAIL_DECODE_ERROR",)
        assert by_id["M08"].rejected_by_validator is True
        assert by_id["M08"].matched_expected_reason is True
        assert "FAIL_FRAME_CONTENT_MISMATCH" in by_id["M08_PIXEL"].observed_error_codes
        assert "FAIL_DECODE_ERROR" not in by_id["M08_PIXEL"].observed_error_codes

    def test_pts_tolerance_boundary_in_vs_out_on_real_mkv(self, tmp_path: Path) -> None:
        """Verify +1 tick single-frame PTS offset fails at tol=0 and passes at tol=1."""
        plan_tol0 = validate_plan_file(B02_PLAN_PATH)
        raw_tol1 = json.loads(B02_PLAN_PATH.read_text(encoding="utf-8"))
        raw_tol1["expect"]["pts_tolerance_ticks"] = 1
        plan_tol1 = validate_plan(raw_tol1)

        _, golden_out = _build_normal_b02_output(tmp_path)
        mutated_mkv = tmp_path / "pts_plus1_frame150.mkv"
        detail = inject_single_pts_offset_mutation(
            golden_out,
            mutated_mkv,
            frame_index=150,
            offset_ticks=1,
        )
        assert detail["verified"] is True
        assert detail["observed_delta_ticks"] == 1

        # Outside tolerance (tol=0) -> FAIL
        report_tol0 = validate_output_media(plan_tol0, mutated_mkv)
        assert report_tol0.passed is False
        assert "FAIL_PTS_MISMATCH" in report_tol0.error_codes
        assert report_tol0.pts_error_count == 1
        assert report_tol0.content_error_count == 0

        # Inside tolerance (tol=1) -> PASS
        report_tol1 = validate_output_media(plan_tol1, mutated_mkv)
        assert report_tol1.passed is True
        assert report_tol1.total_errors == 0


class TestMutationScoringRules:
    def test_wrong_error_reason_and_crash_are_tallied_separately_and_fail_gate(self) -> None:
        """P0-B §2.3: wrong reason and validator crash are never TP, tallied separately from FN,
        and fail the release gate. (Replaces legacy 28f8587 assertion that lumped them into FN;
        valid-fault PASS -> FN is preserved as a separate negative control below.)
        """
        from veb.mutations.b02 import MutationCaseResult

        fake_wrong_reason = MutationCaseResult(
            mutation_id="M02",
            is_fault=True,
            description="duplicate frame",
            artifact_path="x.mkv",
            injection_verified=True,
            injection_detail={},
            expected_verdict="FAIL",
            expected_error_codes=("FAIL_FRAME_CONTENT_MISMATCH",),
            forbidden_error_codes=("FAIL_DECODE_ERROR",),
            observed_verdict="FAIL",
            observed_error_codes=("FAIL_DECODE_ERROR",),
            validator_crashed=False,
            matched_expectation=False,
            report=None,
            outcome_category="WRONG_REASON",
            rejected_by_validator=True,
            matched_expected_reason=False,
        )
        fake_crash = MutationCaseResult(
            mutation_id="M01",
            is_fault=True,
            description="dropped frame",
            artifact_path="y.mkv",
            injection_verified=True,
            injection_detail={},
            expected_verdict="FAIL",
            expected_error_codes=("FAIL_LENGTH_MISMATCH",),
            forbidden_error_codes=(),
            observed_verdict="CRASH",
            observed_error_codes=(),
            validator_crashed=True,
            matched_expectation=False,
            report=None,
            outcome_category="VALIDATOR_CRASH",
            rejected_by_validator=False,
            matched_expected_reason=False,
        )
        fake_control = MutationCaseResult(
            mutation_id="M15",
            is_fault=False,
            description="clean control",
            artifact_path="z.mkv",
            injection_verified=True,
            injection_detail={},
            expected_verdict="PASS",
            expected_error_codes=(),
            forbidden_error_codes=(),
            observed_verdict="PASS",
            observed_error_codes=(),
            validator_crashed=False,
            matched_expectation=True,
            report=None,
            outcome_category="TN",
            rejected_by_validator=False,
            matched_expected_reason=True,
        )
        summary = score_mutation_results([fake_wrong_reason, fake_crash, fake_control])
        assert summary.tp == 0
        assert summary.fn == 0
        assert summary.wrong_reason_count == 1
        assert summary.validator_crash_count == 1
        assert summary.tn == 1
        assert summary.fp == 0
        assert summary.mutation_score == pytest.approx(0.0)
        assert summary.recall == pytest.approx(0.0)
        assert summary.release_gate_passed is False

    def test_p0b_uncorrupted_copy_is_invalid_injection_holds_gate_without_fn(
        self, tmp_path: Path
    ) -> None:
        """P0-B table row 1: uncorrupted copy -> INVALID_INJECTION, gate held, FN not incremented."""
        from veb.mutations.b02 import verify_m08_strict_decode_precheck

        plan = validate_plan_file(B02_PLAN_PATH)
        _, golden_out = _build_normal_b02_output(tmp_path)
        uncorrupted_copy = tmp_path / "uncorrupted_m08.mkv"
        shutil.copy2(golden_out, uncorrupted_copy)

        pre = verify_m08_strict_decode_precheck(uncorrupted_copy)
        assert pre["is_real_decode_error"] is False
        assert pre["returncode"] == 0

        from veb.mutations.b02 import MutationCaseResult

        invalid_case = MutationCaseResult(
            mutation_id="M08",
            is_fault=True,
            description="uncorrupted copy supplied as M08",
            artifact_path=str(uncorrupted_copy),
            injection_verified=False,
            injection_detail={"verified": False, "precheck": pre},
            expected_verdict="FAIL",
            expected_error_codes=("FAIL_DECODE_ERROR",),
            forbidden_error_codes=(),
            observed_verdict="INVALID_INJECTION",
            observed_error_codes=(),
            validator_crashed=False,
            matched_expectation=False,
            report=None,
            outcome_category="INVALID_INJECTION",
            rejected_by_validator=False,
            matched_expected_reason=False,
        )
        clean_case = MutationCaseResult(
            mutation_id="M15",
            is_fault=False,
            description="clean control",
            artifact_path=str(golden_out),
            injection_verified=True,
            injection_detail={"verified": True},
            expected_verdict="PASS",
            expected_error_codes=(),
            forbidden_error_codes=(),
            observed_verdict="PASS",
            observed_error_codes=(),
            validator_crashed=False,
            matched_expectation=True,
            report=None,
            outcome_category="TN",
            rejected_by_validator=False,
            matched_expected_reason=True,
        )
        summary = score_mutation_results([invalid_case, clean_case])
        assert summary.invalid_injection_count == 1
        assert summary.fn == 0
        assert summary.tp == 0
        assert summary.denominators["planned_fault_cases"] == 1
        assert summary.denominators["fault_cases"] == 0
        assert summary.denominators["invalid_injection_cases"] == 1
        # All faults invalid -> detection rates must be None (JSON null)
        assert summary.mutation_score is None
        assert summary.recall is None
        assert summary.false_negative_rate is None
        assert summary.release_gate_passed is False

    def test_p0b_valid_fault_mock_pass_increments_fn_and_fails_gate(self, tmp_path: Path) -> None:
        """P0-B table row 2: valid fault with mock validator returning PASS -> FN increments, gate fails."""
        plan = validate_plan_file(B02_PLAN_PATH)
        _, golden_out = _build_normal_b02_output(tmp_path)

        def always_pass_validator(p, path):
            return ValidationReport(
                passed=True,
                error_codes=[],
                total_errors=0,
                expected_frame_count=p.expect.count,
                observed_frame_count=p.expect.count,
                observed_pts_count=p.expect.count,
                content_error_count=0,
                pts_error_count=0,
                non_monotonic_pts_count=0,
            )

        summary = evaluate_validator_on_b02_mutations(
            plan=plan,
            golden_output_mkv=golden_out,
            work_dir=tmp_path / "mut_mock_pass",
            validator_fn=always_pass_validator,
        )
        by_id = {r.mutation_id: r for r in summary.results}
        assert by_id["M08"].injection_verified is True
        assert by_id["M08"].outcome_category == "FN"
        assert by_id["M08"].rejected_by_validator is False
        assert by_id["M08"].matched_expected_reason is False
        assert summary.fn == 9
        assert summary.tp == 0
        assert summary.release_gate_passed is False

    def test_p0b_valid_fault_wrong_reason_recorded_and_fails_gate(self, tmp_path: Path) -> None:
        """P0-B table row 3: valid fault rejected with wrong error code -> WRONG_REASON, gate fails."""
        plan = validate_plan_file(B02_PLAN_PATH)
        _, golden_out = _build_normal_b02_output(tmp_path)

        def wrong_reason_validator(p, path):
            if path.name == "M15.mkv":
                return validate_output_media(p, path)
            return ValidationReport(
                passed=False,
                error_codes=["FAIL_FRAME_CONTENT_MISMATCH"],
                total_errors=1,
                expected_frame_count=p.expect.count,
                observed_frame_count=p.expect.count,
                observed_pts_count=p.expect.count,
                content_error_count=1,
                pts_error_count=0,
                non_monotonic_pts_count=0,
            )

        summary = evaluate_validator_on_b02_mutations(
            plan=plan,
            golden_output_mkv=golden_out,
            work_dir=tmp_path / "mut_wrong_reason",
            validator_fn=wrong_reason_validator,
        )
        by_id = {r.mutation_id: r for r in summary.results}
        assert by_id["M08"].injection_verified is True
        assert by_id["M08"].outcome_category == "WRONG_REASON"
        assert by_id["M08"].rejected_by_validator is True
        assert by_id["M08"].matched_expected_reason is False
        assert summary.wrong_reason_count >= 1
        assert summary.release_gate_passed is False

    def test_p0b_env_error_and_crash_recorded_and_block_pass(self, tmp_path: Path) -> None:
        """P0-B table row 4: missing tool (ValidatorEnvironmentError) or crash must block pass."""
        plan = validate_plan_file(B02_PLAN_PATH)
        _, golden_out = _build_normal_b02_output(tmp_path)

        def env_error_validator(_p, _path):
            raise ValidatorEnvironmentError("E_VALIDATOR_TOOL_MISSING", "ffmpeg missing")

        summary_env = evaluate_validator_on_b02_mutations(
            plan=plan,
            golden_output_mkv=golden_out,
            work_dir=tmp_path / "mut_env_err",
            validator_fn=env_error_validator,
        )
        assert summary_env.env_error_count > 0
        assert summary_env.release_gate_passed is False

        def crashing_validator(_p, _path):
            raise RuntimeError("simulated validator crash")

        summary_crash = evaluate_validator_on_b02_mutations(
            plan=plan,
            golden_output_mkv=golden_out,
            work_dir=tmp_path / "mut_crash",
            validator_fn=crashing_validator,
        )
        assert summary_crash.validator_crash_count > 0
        assert summary_crash.release_gate_passed is False

    def test_p0b_precheck_rejects_missing_file_as_not_decode_error(self, tmp_path: Path) -> None:
        """P0-B §2.2: missing file must NOT be accepted as evidence of video decode failure."""
        from veb.mutations.b02 import verify_m08_strict_decode_precheck

        missing = tmp_path / "does_not_exist.mkv"
        pre = verify_m08_strict_decode_precheck(missing)
        assert pre["is_real_decode_error"] is False
        assert pre["rejection_reason"] is not None

    def test_p0b_m08_and_m08_pixel_on_fresh_cfr_and_vfr_and_reread(self, tmp_path: Path) -> None:
        """P0-B table row 5: CFR and VFR local regeneration for both M08 and M08_PIXEL + direct file read."""
        from veb.adapters import FFmpegAdapter
        from veb.runner import RunConfig, execute_run

        for label, plan_path in (("cfr", B02_PLAN_PATH), ("vfr", B02_VFR_PLAN_PATH)):
            case_dir = tmp_path / label
            plan = validate_plan_file(plan_path)
            manifests_dir = case_dir / "manifests"
            build_frame_id_fixture(
                plan, output_dir=case_dir / "fixtures", manifests_dir=manifests_dir
            )
            res = execute_run(
                plan=plan,
                adapter=FFmpegAdapter(),
                manifests_dir=manifests_dir,
                runs_dir=case_dir / "runs",
                config=RunConfig(instrumentation_mode="bare"),
            )
            assert res.status == "PASS"
            assert res.output_path is not None

            m08_path = case_dir / f"{label}_m08.mkv"
            m08_detail = inject_m08_corrupt_stream_packets(res.output_path, m08_path, plan=plan)
            assert m08_detail["verified"] is True, f"{label} M08 failed: {m08_detail}"
            assert m08_detail["source_sha256"] != m08_detail["dest_sha256"]
            assert m08_detail["target_packet"]["payload_offset"] >= m08_detail["target_packet"]["pos"]
            assert m08_detail["precheck"]["is_real_decode_error"] is True
            assert "ffmpeg_version" in m08_detail
            assert "shared_dependency_note" in m08_detail

            # Direct read validation of saved corrupted artifact
            m08_rep = validate_output_media(plan, m08_path)
            assert m08_rep.passed is False
            assert m08_rep.error_codes == ["FAIL_DECODE_ERROR"]

            m08_px_path = case_dir / f"{label}_m08_pixel.mkv"
            px_detail = inject_m08_pixel_corruption(res.output_path, m08_px_path, plan=plan)
            assert px_detail["verified"] is True, f"{label} M08_PIXEL failed: {px_detail}"
            assert px_detail["strict_decode_returncode"] == 0
            assert px_detail["differing_pixels"] >= 1

            px_rep = validate_output_media(plan, m08_px_path)
            assert px_rep.passed is False
            assert "FAIL_FRAME_CONTENT_MISMATCH" in px_rep.error_codes
            assert "FAIL_DECODE_ERROR" not in px_rep.error_codes
            assert "FAIL_END_TIME_MISMATCH" not in px_rep.error_codes

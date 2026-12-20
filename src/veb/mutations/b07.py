"""B07 mutation test suite: M10 stale cache, wrong edit text, preserved region corruption, and clean control."""

from __future__ import annotations

import copy
import shutil
import subprocess
from pathlib import Path
from typing import Any

from veb.contracts.b04 import validate_b04_plan
from veb.contracts.b07 import B07ScenarioPlan
from veb.mutations.b02 import MutationCaseResult, MutationSuiteSummary
from veb.scenarios.b04 import build_b04_ffmpeg_argv, materialize_b04_overlay_sequence
from veb.validators.b07 import validate_b07_output


def _render_mutated_b04(
    raw_b04: dict[str, Any],
    source_video: Path,
    out_path: Path,
    work_dir: Path,
    ffmpeg_path: str,
) -> bool:
    plan_b04 = validate_b04_plan(raw_b04)
    pat, _ = materialize_b04_overlay_sequence(plan_b04, work_dir / "ov")
    if out_path.exists():
        out_path.unlink()
    argv = build_b04_ffmpeg_argv(
        ffmpeg_path,
        plan_b04,
        bg_input_path=source_video,
        overlay_pattern=pat,
        output_path=out_path,
    )
    proc = subprocess.run(list(argv), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=plan_b04.timeout_s)
    return proc.returncode == 0 and out_path.is_file()


def finalize_mutation_suite(results: list[MutationCaseResult]) -> MutationSuiteSummary:
    """Compute standardized MutationSuiteSummary from MutationCaseResult entries."""
    tp = sum(1 for r in results if r.outcome_category == "TP")
    fn = sum(1 for r in results if r.outcome_category == "FN")
    tn = sum(1 for r in results if r.outcome_category == "TN")
    fp = sum(1 for r in results if r.outcome_category == "FP")
    wrong_reason = sum(1 for r in results if r.outcome_category == "WRONG_REASON")
    invalid_inj = sum(1 for r in results if r.outcome_category == "INVALID_INJECTION")
    crash_cnt = sum(1 for r in results if r.outcome_category == "VALIDATOR_CRASH")
    env_cnt = sum(1 for r in results if r.outcome_category == "ENV_ERROR")

    valid_faults = tp + fn + wrong_reason
    valid_controls = tn + fp
    recall = (tp / valid_faults) if valid_faults > 0 else None
    precision = (tp / (tp + fp)) if (tp + fp) > 0 else None
    fpr = (fp / valid_controls) if valid_controls > 0 else None
    fnr = ((fn + wrong_reason) / valid_faults) if valid_faults > 0 else None
    gate_passed = (
        valid_faults > 0
        and valid_controls > 0
        and fn == 0
        and fp == 0
        and wrong_reason == 0
        and invalid_inj == 0
        and crash_cnt == 0
        and env_cnt == 0
    )
    return MutationSuiteSummary(
        results=tuple(results),
        tp=tp,
        fn=fn,
        tn=tn,
        fp=fp,
        denominators={
            "valid_faults": valid_faults,
            "valid_controls": valid_controls,
            "invalid_injections_excluded": invalid_inj,
        },
        mutation_score=recall,
        recall=recall,
        precision=precision,
        false_positive_rate=fpr,
        false_negative_rate=fnr,
        release_gate_passed=gate_passed,
        invalid_injection_count=invalid_inj,
        wrong_reason_count=wrong_reason,
        validator_crash_count=crash_cnt,
        env_error_count=env_cnt,
        release_gate_status="PASS" if gate_passed else "FAIL",
    )


def run_b07_mutation_suite(
    plan: B07ScenarioPlan,
    source_video: Path,
    baseline_video: Path,
    clean_edited_video: Path,
    work_dir: Path,
    *,
    ffmpeg_path: str | None = None,
) -> MutationSuiteSummary:
    ff = ffmpeg_path or shutil.which("ffmpeg")
    if not ff:
        raise RuntimeError("ffmpeg not found on PATH")
    wd = Path(work_dir)
    wd.mkdir(parents=True, exist_ok=True)

    stale_out = wd / "m10_stale_cache.mp4"
    shutil.copy2(baseline_video, stale_out)

    wrong_raw = copy.deepcopy(plan.edited_plan.raw)
    for ev in wrong_raw["ops"][0]["events"]:
        if ev["id"] == plan.edit_op.target_event_id:
            ev["text"] = "가격 90,000원"
            break
    wrong_out = wd / "m_wrong_edit.mp4"
    ok_wrong = _render_mutated_b04(wrong_raw, source_video, wrong_out, wd / "w_wrong", ff)

    corrupt_raw = copy.deepcopy(plan.edited_plan.raw)
    for ev in corrupt_raw["ops"][0]["events"]:
        if ev["id"] == "SUB_050":
            ev["text"] = "변조된 자막 99"
            break
    corrupt_out = wd / "m_preserved_corrupt.mp4"
    ok_corrupt = _render_mutated_b04(corrupt_raw, source_video, corrupt_out, wd / "w_corrupt", ff)

    specs: list[tuple[str, str, bool, tuple[str, ...], Path]] = [
        ("B07_M00_CLEAN", "Clean edited subtitle output", True, (), clean_edited_video),
        ("B07_M10_STALE_CACHE", "M10 stale pre-edit cached output returned", False, ("FAIL_STALE_CACHE_RETURNED",), stale_out),
        ("B07_M_WRONG_EDIT_TEXT", "Wrong edit text applied to target subtitle", False, ("FAIL_EDIT_NOT_APPLIED",), wrong_out if ok_wrong else Path("/nonexistent")),
        ("B07_M_PRESERVED_CORRUPT", "Preserved subtitle SUB_050 corrupted", False, ("FAIL_PRESERVED_REGION_CORRUPTED",), corrupt_out if ok_corrupt else Path("/nonexistent")),
    ]

    results: list[MutationCaseResult] = []
    for cid, desc, expect_pass, exp_codes, path in specs:
        if not path.is_file():
            results.append(
                MutationCaseResult(
                    mutation_id=cid, is_fault=not expect_pass, description=desc,
                    artifact_path=str(path), injection_verified=False, injection_detail={},
                    expected_verdict="PASS" if expect_pass else "FAIL",
                    expected_error_codes=exp_codes, forbidden_error_codes=(),
                    observed_verdict="FAIL", observed_error_codes=(),
                    validator_crashed=False, matched_expectation=False, report=None,  # type: ignore[arg-type]
                    outcome_category="INVALID_INJECTION", rejected_by_validator=False,
                    matched_expected_reason=False,
                )
            )
            continue
        rep = validate_b07_output(
            plan,
            edited_media=path,
            reference_bg_media=source_video,
            baseline_media=baseline_video,
            timeout_s=float(plan.timeout_s),
        )
        obs_codes = tuple(rep.error_codes)
        if expect_pass:
            matched = rep.passed
            outcome = "TN" if rep.passed else "FP"
        else:
            if rep.passed:
                matched = False
                outcome = "FN"
            elif any(c in obs_codes for c in exp_codes):
                matched = True
                outcome = "TP"
            else:
                matched = False
                outcome = "WRONG_REASON"
        results.append(
            MutationCaseResult(
                mutation_id=cid, is_fault=not expect_pass, description=desc,
                artifact_path=str(path), injection_verified=True,
                injection_detail={"observed_frames": rep.observed_frame_count},
                expected_verdict="PASS" if expect_pass else "FAIL",
                expected_error_codes=exp_codes, forbidden_error_codes=(),
                observed_verdict="PASS" if rep.passed else "FAIL",
                observed_error_codes=obs_codes, validator_crashed=False,
                matched_expectation=matched, report=rep,  # type: ignore[arg-type]
                outcome_category=outcome, rejected_by_validator=not rep.passed,
                matched_expected_reason=matched,
            )
        )
    return finalize_mutation_suite(results)

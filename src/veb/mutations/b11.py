"""B11 kill & recovery mutation suite: clean, corrupt final publish, residual temp leak, orphan process, baseline drift."""

from __future__ import annotations

import copy
import json
from pathlib import Path

from veb.contracts.b11 import B11ScenarioPlan
from veb.mutations.b02 import MutationCaseResult, MutationSuiteSummary
from veb.mutations.b07 import finalize_mutation_suite
from veb.validators.b11 import validate_b11_report


def run_b11_mutation_suite(
    plan: B11ScenarioPlan,
    clean_summary_path: Path,
    work_dir: Path,
) -> MutationSuiteSummary:
    wd = Path(work_dir)
    wd.mkdir(parents=True, exist_ok=True)
    base_data = json.loads(Path(clean_summary_path).read_text(encoding="utf-8"))

    # 1) Corrupt final published on killed attempt 1
    d_pub = copy.deepcopy(base_data)
    d_pub["attempt1_canonical_published"] = True
    p_pub = wd / "b11_m_corrupt_pub.json"
    p_pub.write_text(json.dumps(d_pub, indent=2), encoding="utf-8")

    # 2) Residual temp files not cleaned
    d_tmp = copy.deepcopy(base_data)
    d_tmp["residual_temp_after_cleanup"] = 2
    d_tmp["remaining_temp_files"] = ["attempt_001/tmp/out.mp4.part"]
    p_tmp = wd / "b11_m_residual_temp.json"
    p_tmp.write_text(json.dumps(d_tmp, indent=2), encoding="utf-8")

    # 3) Orphan process remaining
    d_orp = copy.deepcopy(base_data)
    d_orp["orphan_process_count"] = 1
    p_orp = wd / "b11_m_orphan.json"
    p_orp.write_text(json.dumps(d_orp, indent=2), encoding="utf-8")

    # 4) Recovery pixel drift from baseline
    d_drf = copy.deepcopy(base_data)
    d_drf["recovery_decoded_pixels_sha256"] = "0" * 64
    p_drf = wd / "b11_m_drift.json"
    p_drf.write_text(json.dumps(d_drf, indent=2), encoding="utf-8")

    specs = [
        ("B11_M00_CLEAN", "Clean SIGKILL + cleanup + baseline-identical recovery", True, (), clean_summary_path),
        ("B11_M_CORRUPT_FINAL_PUBLISHED", "Killed attempt published partial output", False, ("FAIL_CORRUPT_OUTPUT_PUBLISHED",), p_pub),
        ("B11_M_RESIDUAL_TEMP_LEAK", "Residual temp files left after cleanup", False, ("FAIL_RESIDUAL_TEMP_FILES",), p_tmp),
        ("B11_M_ORPHAN_PROCESS_RECORDED", "Orphan child process survived SIGKILL", False, ("FAIL_ORPHAN_PROCESS_REMAINING",), p_orp),
        ("B11_M_RECOVERY_OUTPUT_DRIFT", "Recovered video pixels differ from clean baseline", False, ("FAIL_RECOVERY_BASELINE_MISMATCH",), p_drf),
    ]

    results: list[MutationCaseResult] = []
    for cid, desc, expect_pass, exp_codes, path in specs:
        rep = validate_b11_report(plan, path)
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
                injection_detail={"orphans": rep.orphan_process_count, "matches_baseline": rep.recovery_matches_baseline},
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

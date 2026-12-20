"""B10 stability mutation suite: clean, failure-rate breach, RSS leak slope, time budget exceeded."""

from __future__ import annotations

import copy
import json
from pathlib import Path

from veb.contracts.b10 import B10ScenarioPlan
from veb.mutations.b02 import MutationCaseResult, MutationSuiteSummary
from veb.mutations.b07 import finalize_mutation_suite
from veb.validators.b10 import validate_b10_report


def run_b10_mutation_suite(
    plan: B10ScenarioPlan,
    clean_summary_path: Path,
    work_dir: Path,
) -> MutationSuiteSummary:
    wd = Path(work_dir)
    wd.mkdir(parents=True, exist_ok=True)
    base_data = json.loads(Path(clean_summary_path).read_text(encoding="utf-8"))

    # 1) Failure-rate breach
    d_fail = copy.deepcopy(base_data)
    d_fail["iterations"][3]["status"] = "FAIL"
    p_fail = wd / "b10_m_fail_rate.json"
    p_fail.write_text(json.dumps(d_fail, indent=2), encoding="utf-8")

    # 2) Monotonic memory leak (+25 MB/iter > 15 MB/iter slope cap, keeping peak under cap)
    d_leak = copy.deepcopy(base_data)
    for i, rec in enumerate(d_leak["iterations"]):
        rec["rss_mb"] = round(40.0 + i * 25.0, 2)
    p_leak = wd / "b10_m_rss_leak.json"
    p_leak.write_text(json.dumps(d_leak, indent=2), encoding="utf-8")

    # 3) Time budget exceeded
    d_time = copy.deepcopy(base_data)
    d_time["total_duration_s"] = plan.stability_op.max_total_duration_s + 15.0
    d_time["budget_exceeded"] = True
    p_time = wd / "b10_m_time_budget.json"
    p_time.write_text(json.dumps(d_time, indent=2), encoding="utf-8")

    specs = [
        ("B10_M00_CLEAN", "Clean stability summary", True, (), clean_summary_path),
        ("B10_M_FAILURE_RATE_BREACH", "Injected iteration failure", False, ("FAIL_STABILITY_FAILURE_RATE",), p_fail),
        ("B10_M_MEMORY_LEAK_TREND", "Injected +25MB/iter RSS leak slope", False, ("FAIL_STABILITY_RSS_SLOPE",), p_leak),
        ("B10_M_TIME_BUDGET_EXCEEDED", "Injected time budget overflow", False, ("FAIL_STABILITY_TIME_BUDGET",), p_time),
    ]

    results: list[MutationCaseResult] = []
    for cid, desc, expect_pass, exp_codes, path in specs:
        rep = validate_b10_report(plan, path)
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
                injection_detail={"failure_count": rep.failure_count, "rss_slope": rep.rss_slope_mb_per_iter},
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

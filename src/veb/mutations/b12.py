"""B12 mutation suite: clean, step state mismatch, external API forbidden, intervention exceeded, stale final video."""

from __future__ import annotations

import copy
import json
from pathlib import Path

from veb.contracts.b12 import B12ScenarioPlan
from veb.mutations.b02 import MutationCaseResult, MutationSuiteSummary
from veb.mutations.b07 import finalize_mutation_suite
from veb.scenarios.b12 import render_b12_state_to_video
from veb.validators.b12 import validate_b12_output


def run_b12_mutation_suite(
    plan: B12ScenarioPlan,
    clean_summary_path: Path,
    clean_final_video: Path,
    work_dir: Path,
    *,
    ffmpeg_path: str | None = None,
) -> MutationSuiteSummary:
    wd = Path(work_dir)
    wd.mkdir(parents=True, exist_ok=True)
    base_summary = json.loads(Path(clean_summary_path).read_text(encoding="utf-8"))

    # 1) Step 4 state mismatch (text edit missed in state record)
    d_step = copy.deepcopy(base_summary)
    for s in d_step["step_records"][3]["state_after"]["subtitles"]:
        if s["id"] == "SUB_2":
            s["text"] = "가격 10,000원"
    p_step = wd / "b12_m_step_mismatch.json"
    p_step.write_text(json.dumps(d_step, indent=2, ensure_ascii=False), encoding="utf-8")

    # 2) External API used (strictly forbidden)
    d_ext = copy.deepcopy(base_summary)
    d_ext["external_api_calls"] = 1
    d_ext["external_api_cost_usd"] = 0.05
    p_ext = wd / "b12_m_external_api.json"
    p_ext.write_text(json.dumps(d_ext, indent=2, ensure_ascii=False), encoding="utf-8")

    # 3) Human intervention budget exceeded
    d_int = copy.deepcopy(base_summary)
    d_int["human_interventions"] = plan.expect.max_human_interventions + 3
    p_int = wd / "b12_m_interventions.json"
    p_int.write_text(json.dumps(d_int, indent=2, ensure_ascii=False), encoding="utf-8")

    # 4) Final video rendered with stale pre-edit text ("가격 10,000원" instead of "가격 20,000원")
    stale_state = copy.deepcopy(base_summary["final_state"])
    for s in stale_state["subtitles"]:
        if s["id"] == "SUB_2":
            s["text"] = "가격 10,000원"
    stale_mp4 = wd / "b12_m_stale_final.mp4"
    render_b12_state_to_video(plan, stale_state, work_dir=wd / "stale_render", output_path=stale_mp4, ffmpeg_path=ffmpeg_path)

    specs = [
        ("B12_M00_CLEAN", "Clean 10-step sequential edit & final render", True, (), clean_summary_path, clean_final_video),
        ("B12_M_STEP_STATE_MISMATCH", "Step 4 subtitle edit missing in state", False, ("FAIL_STEP_STATE_MISMATCH",), p_step, clean_final_video),
        ("B12_M_EXTERNAL_API_USED", "Forbidden external paid API call recorded", False, ("FAIL_EXTERNAL_API_FORBIDDEN",), p_ext, clean_final_video),
        ("B12_M_INTERVENTION_EXCEEDED", "Human interventions exceed limit", False, ("FAIL_INTERVENTION_EXCEEDED",), p_int, clean_final_video),
        ("B12_M_FINAL_VIDEO_STALE_TEXT", "Final video rendered stale pre-edit subtitle", False, ("FAIL_FINAL_VIDEO_VERIFICATION",), clean_summary_path, stale_mp4),
    ]

    results: list[MutationCaseResult] = []
    for cid, desc, expect_pass, exp_codes, spath, vpath in specs:
        rep = validate_b12_output(plan, summary_path=spath, final_video_path=vpath, timeout_s=float(plan.timeout_s))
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
                artifact_path=str(vpath), injection_verified=True,
                injection_detail={"steps_verified": rep.steps_verified, "final_video_passed": rep.final_video_passed},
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

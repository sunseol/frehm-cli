"""B08 mutation test suite: M10 stale cache on move/restore, restore drift, preserved corruption, clean control."""

from __future__ import annotations

import copy
import shutil
import subprocess
from pathlib import Path
from typing import Any

from veb.contracts.b05 import validate_b05_plan
from veb.contracts.b08 import B08ScenarioPlan
from veb.mutations.b02 import MutationCaseResult, MutationSuiteSummary
from veb.mutations.b07 import finalize_mutation_suite
from veb.scenarios.b05 import build_b05_ffmpeg_argv
from veb.validators.b08 import validate_b08_output


def _render_mutated_b05(
    raw_b05: dict[str, Any],
    source_video: Path,
    layer_png_paths: dict[str, Path],
    out_path: Path,
    ffmpeg_path: str,
) -> bool:
    p = validate_b05_plan(raw_b05)
    if out_path.exists():
        out_path.unlink()
    sorted_layers = sorted(p.composite_op.layers, key=lambda ly: (ly.z_index, ly.id))
    ordered = [(ly, layer_png_paths[ly.id]) for ly in sorted_layers]
    argv = build_b05_ffmpeg_argv(
        ffmpeg_path,
        p,
        bg_input_path=source_video,
        layer_png_paths=ordered,
        output_path=out_path,
    )
    proc = subprocess.run(list(argv), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=p.timeout_s)
    return proc.returncode == 0 and out_path.is_file()


def run_b08_mutation_suite(
    plan: B08ScenarioPlan,
    source_video: Path,
    layer_png_paths: dict[str, Path],
    baseline_video: Path,
    clean_moved_video: Path,
    clean_restored_video: Path,
    work_dir: Path,
    *,
    ffmpeg_path: str | None = None,
) -> MutationSuiteSummary:
    ff = ffmpeg_path or shutil.which("ffmpeg")
    if not ff:
        raise RuntimeError("ffmpeg not found on PATH")
    wd = Path(work_dir)
    wd.mkdir(parents=True, exist_ok=True)

    drift_raw = copy.deepcopy(plan.base_plan.raw)
    for ly in drift_raw["ops"][0]["layers"]:
        if ly["id"] == plan.edit_op.target_layer_id:
            ly["x"] = int(ly["x"]) + 4
            break
    drift_out = wd / "m_restore_drift.mp4"
    ok_drift = _render_mutated_b05(drift_raw, source_video, layer_png_paths, drift_out, ff)

    pres_raw = copy.deepcopy(plan.moved_plan.raw)
    for ly in pres_raw["ops"][0]["layers"]:
        if ly["id"] != plan.edit_op.target_layer_id:
            ly["x"] = int(ly["x"]) + 12
            break
    pres_out = wd / "m_preserved_corrupt.mp4"
    ok_pres = _render_mutated_b05(pres_raw, source_video, layer_png_paths, pres_out, ff)

    specs: list[tuple[str, str, bool, tuple[str, ...], Path, Path]] = [
        ("B08_M00_CLEAN", "Clean 10px move and restore", True, (), clean_moved_video, clean_restored_video),
        ("B08_M10_STALE_CACHE_ON_MOVE", "M10 stale pre-move cache returned on move", False, ("FAIL_STALE_CACHE_RETURNED",), baseline_video, clean_restored_video),
        ("B08_M10_STALE_CACHE_ON_RESTORE", "M10 stale moved cache returned on restore", False, ("FAIL_STALE_CACHE_RETURNED",), clean_moved_video, clean_moved_video),
        ("B08_M_RESTORE_DRIFT", "Restore drifted by +4px", False, ("FAIL_RESTORE_DRIFT",), clean_moved_video, drift_out if ok_drift else Path("/nonexistent")),
        ("B08_M_PRESERVED_CORRUPT", "Preserved untouched layer shifted", False, ("FAIL_PRESERVED_REGION_CORRUPTED",), pres_out if ok_pres else Path("/nonexistent"), clean_restored_video),
    ]

    results: list[MutationCaseResult] = []
    for cid, desc, expect_pass, exp_codes, mv_path, rs_path in specs:
        if not mv_path.is_file() or not rs_path.is_file():
            results.append(
                MutationCaseResult(
                    mutation_id=cid, is_fault=not expect_pass, description=desc,
                    artifact_path=str(rs_path), injection_verified=False, injection_detail={},
                    expected_verdict="PASS" if expect_pass else "FAIL",
                    expected_error_codes=exp_codes, forbidden_error_codes=(),
                    observed_verdict="FAIL", observed_error_codes=(),
                    validator_crashed=False, matched_expectation=False, report=None,  # type: ignore[arg-type]
                    outcome_category="INVALID_INJECTION", rejected_by_validator=False,
                    matched_expected_reason=False,
                )
            )
            continue
        rep = validate_b08_output(
            plan,
            moved_media=mv_path,
            restored_media=rs_path,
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
                artifact_path=str(rs_path), injection_verified=True,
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

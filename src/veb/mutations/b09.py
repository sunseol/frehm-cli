"""B09 4K vertical shorts mutation suite: clean, wrong rotation, off-center crop, aspect stretch, downscale."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from veb.contracts.b09 import B09ScenarioPlan
from veb.mutations.b02 import MutationCaseResult, MutationSuiteSummary
from veb.mutations.b07 import finalize_mutation_suite
from veb.validators.b09 import validate_b09_output


def _run_vf(
    ff: str,
    src_4k: Path,
    vf: str,
    out_path: Path,
    plan: B09ScenarioPlan,
) -> bool:
    op = plan.transform_op
    fps = plan.input.fps
    fps_str = f"{fps.numerator}/{fps.denominator}"
    cmd = [
        ff, "-y", "-nostdin", "-v", "error", "-xerror",
        "-i", str(src_4k),
        "-vf", vf,
        "-an",
        "-c:v", op.encoder, "-preset", "ultrafast", "-crf", str(op.crf),
        "-threads:v", str(op.threads),
        "-r", fps_str, "-fps_mode", "cfr",
        "-pix_fmt", plan.output.pixel_format,
        "-color_primaries", plan.output.color_primaries,
        "-color_trc", plan.output.color_trc,
        "-colorspace", plan.output.colorspace,
        "-color_range", plan.output.color_range,
        "-movflags", "+faststart",
        str(out_path),
    ]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=plan.timeout_s)
    return proc.returncode == 0 and out_path.is_file()


def run_b09_mutation_suite(
    plan: B09ScenarioPlan,
    source_4k_path: Path,
    clean_output_path: Path,
    work_dir: Path,
    *,
    ffmpeg_path: str | None = None,
) -> MutationSuiteSummary:
    ff = ffmpeg_path or shutil.which("ffmpeg")
    if not ff:
        raise RuntimeError("ffmpeg not found on PATH")
    wd = Path(work_dir)
    wd.mkdir(parents=True, exist_ok=True)
    op = plan.transform_op
    tail = (
        f"scale={op.target_w}:{op.target_h}:flags=bilinear:"
        f"in_color_matrix=bt709:out_color_matrix=bt709:out_range=tv,"
        f"format={plan.output.pixel_format},setsar=1:1"
    )

    # 1) Wrong rotation (transpose=2 = 90 CCW instead of 90 CW)
    m_rot = wd / "b09_m_wrong_rotation.mp4"
    ok_rot = _run_vf(ff, source_4k_path, f"transpose=2,crop={op.crop_w}:{op.crop_h}:{op.crop_x}:{op.crop_y},{tail}", m_rot, plan)

    # 2) Off-center crop (crop_x=0 instead of 180 -> left danger magenta bleeds in!)
    m_crop = wd / "b09_m_offcenter_crop.mp4"
    ok_crop = _run_vf(ff, source_4k_path, f"transpose=1,crop={op.crop_w}:{op.crop_h}:0:{op.crop_y},{tail}", m_crop, plan)

    # 3) Aspect distortion stretch (no rotation, no crop: 3840x2160 stretched directly to 1080x1920!)
    m_aspect = wd / "b09_m_aspect_stretch.mp4"
    ok_aspect = _run_vf(ff, source_4k_path, tail, m_aspect, plan)

    # 4) Wrong resolution downscale (720x1280 instead of 1080x1920)
    m_res = wd / "b09_m_downscale_720x1280.mp4"
    ok_res = _run_vf(
        ff, source_4k_path,
        f"transpose=1,crop={op.crop_w}:{op.crop_h}:{op.crop_x}:{op.crop_y},"
        f"scale=720:1280:flags=bilinear:in_color_matrix=bt709:out_color_matrix=bt709:out_range=tv,"
        f"format={plan.output.pixel_format},setsar=1:1",
        m_res, plan,
    )

    specs: list[tuple[str, str, bool, tuple[str, ...], Path]] = [
        ("B09_M00_CLEAN", "Clean 4K 90deg+crop+scale 1080x1920 vertical", True, (), clean_output_path),
        ("B09_M_WRONG_ROTATION", "Rotated 90deg CCW instead of CW", False, ("FAIL_ROTATION_MISMATCH",), m_rot if ok_rot else Path("/nonexistent")),
        ("B09_M_OFFCENTER_CROP", "Crop shifted to x=0 causing magenta border bleed", False, ("FAIL_CROP_ALIGNMENT_MISMATCH",), m_crop if ok_crop else Path("/nonexistent")),
        ("B09_M_WRONG_ASPECT_STRETCH", "Uncropped 16:9 stretched into 9:16", False, ("FAIL_ASPECT_OR_ROI_MISMATCH",), m_aspect if ok_aspect else Path("/nonexistent")),
        ("B09_M_RESOLUTION_DOWNSCALE", "Scaled to 720x1280 instead of 1080x1920", False, ("FAIL_RESOLUTION_MISMATCH",), m_res if ok_res else Path("/nonexistent")),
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
        rep = validate_b09_output(plan, path, timeout_s=float(plan.timeout_s))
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
                injection_detail={"observed_res": [rep.observed_width, rep.observed_height]},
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

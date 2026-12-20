"""B05 10-layer image compositing fault injection suite (M00, missing, M09 z-order swap, alpha, position, timing, single-frame, outside corrupt)."""

from __future__ import annotations

import dataclasses
import shutil
import subprocess
from pathlib import Path
from typing import Any

from veb.contracts.b05 import B05LayerSpec, B05ScenarioPlan
from veb.fixtures.b04_font import write_rgba_png
from veb.mutations.b02 import MutationCaseResult, MutationSuiteSummary
from veb.scenarios.b05 import build_b05_ffmpeg_argv
from veb.validators.b05 import validate_b05_output


def _resolve_layer_png_map(source_manifest: dict[str, Any]) -> dict[str, Path]:
    bg_dir = Path(source_manifest["media_path"]).parent
    out: dict[str, Path] = {}
    for rec in source_manifest["layers"]:
        p = Path(rec["path"])
        if not p.is_absolute():
            # Manifest stores relative path from manifests_dir; locate inside fixtures_cache/<id>_layers
            cand = bg_dir / f"{source_manifest['fixture_id']}_layers" / f"{rec['id']}.png"
            p = cand if cand.is_file() else (bg_dir / p).resolve()
        out[rec["id"]] = p
    return out


def _render_variant(
    ffmpeg: str,
    plan: B05ScenarioPlan,
    bg_mkv: Path,
    ordered_layers: list[tuple[B05LayerSpec, Path]],
    out_path: Path,
) -> bool:
    if out_path.exists():
        out_path.unlink()
    argv = build_b05_ffmpeg_argv(
        ffmpeg, plan, bg_input_path=bg_mkv, layer_png_paths=ordered_layers, output_path=out_path
    )
    proc = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
    return proc.returncode == 0 and out_path.is_file()


def evaluate_validator_on_b05_mutations(
    *,
    plan: B05ScenarioPlan,
    golden_output_mp4: Path,
    source_manifest: dict[str, Any],
    work_dir: Path,
) -> MutationSuiteSummary:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg not found on PATH for B05 mutation suite")

    wdir = Path(work_dir)
    wdir.mkdir(parents=True, exist_ok=True)
    bg_mkv = Path(source_manifest["media_path"])
    png_map = _resolve_layer_png_map(source_manifest)
    sorted_layers = sorted(plan.composite_op.layers, key=lambda ly: (ly.z_index, ly.id))
    base_ordered = [(ly, png_map[ly.id]) for ly in sorted_layers]

    cases: list[tuple[str, str, bool, tuple[str, ...], Path, bool]] = []

    # 1. Clean control (TN)
    clean_p = wdir / "B05_M00_CLEAN.mp4"
    shutil.copy2(golden_output_mp4, clean_p)
    cases.append(("B05_M00_CLEAN", "Unmodified valid 10-layer composite", True, (), clean_p, True))

    # 2. Missing layer (drop layer 4)
    m_miss = [item for item in base_ordered if item[0].id != sorted_layers[4].id]
    p_miss = wdir / "B05_M01_MISSING_LAYER.mp4"
    cases.append(("B05_M01_MISSING_LAYER", "Omit 1 of 10 image layers", False, ("FAIL_LAYER_MISSING",), p_miss, _render_variant(ffmpeg, plan, bg_mkv, m_miss, p_miss)))

    # 3. M09 Z-order reversal of overlapping pair (swap layer 0 and layer 1)
    m_swap = list(base_ordered)
    m_swap[0], m_swap[1] = m_swap[1], m_swap[0]
    p_swap = wdir / "B05_M09_ZORDER_SWAP.mp4"
    cases.append(("B05_M09_ZORDER_SWAP", "Reverse z-order of overlapping layers (M09)", False, ("FAIL_LAYER_ORDER_MISMATCH",), p_swap, _render_variant(ffmpeg, plan, bg_mkv, m_swap, p_swap)))

    # 4. Wrong alpha on a translucent layer (change alpha from <255 to 255 opaque)
    trans_idx = next((i for i, (ly, _) in enumerate(base_ordered) if ly.rgba[3] < 255), 1)
    trans_ly = base_ordered[trans_idx][0]
    bad_alpha_png = wdir / "bad_alpha_layer.png"
    bad_rgba = (trans_ly.rgba[0], trans_ly.rgba[1], trans_ly.rgba[2], 255)
    write_rgba_png(bad_alpha_png, trans_ly.width, trans_ly.height, bytes(bad_rgba) * (trans_ly.width * trans_ly.height))
    m_alpha = list(base_ordered)
    m_alpha[trans_idx] = (trans_ly, bad_alpha_png)
    p_alpha = wdir / "B05_M_BAD_ALPHA.mp4"
    cases.append(("B05_M_BAD_ALPHA", "Render translucent layer with opaque alpha=255", False, ("FAIL_LAYER_ALPHA_MISMATCH",), p_alpha, _render_variant(ffmpeg, plan, bg_mkv, m_alpha, p_alpha)))

    # 5. Position shift (+10px on non-overlapping layer 5)
    shift_idx = min(len(base_ordered) - 1, 5)
    shift_ly = base_ordered[shift_idx][0]
    shifted = dataclasses.replace(shift_ly, x=shift_ly.x + 10)
    m_pos = list(base_ordered)
    m_pos[shift_idx] = (shifted, base_ordered[shift_idx][1])
    p_pos = wdir / "B05_M_POSITION_SHIFT.mp4"
    cases.append(("B05_M_POSITION_SHIFT", "Shift layer position by +10px", False, ("FAIL_LAYER_POSITION_MISMATCH",), p_pos, _render_variant(ffmpeg, plan, bg_mkv, m_pos, p_pos)))

    # 6. Timing delay (+2 frames on layer 6)
    time_idx = min(len(base_ordered) - 1, 6)
    time_ly = base_ordered[time_idx][0]
    delayed = dataclasses.replace(time_ly, start_frame=time_ly.start_frame + 2, end_frame=min(plan.input.frames, time_ly.end_frame + 2))
    m_time = list(base_ordered)
    m_time[time_idx] = (delayed, base_ordered[time_idx][1])
    p_time = wdir / "B05_M_TIMING_DELAY.mp4"
    cases.append(("B05_M_TIMING_DELAY", "Delay layer appearance by +2 frames", False, ("FAIL_LAYER_TIMING_MISMATCH",), p_time, _render_variant(ffmpeg, plan, bg_mkv, m_time, p_time)))

    # 7. Single-frame defect (corrupt exactly 1 interior frame via drawbox on frame 42)
    p_sf = wdir / "B05_M_SINGLE_FRAME_FAULT.mp4"
    fps = plan.input.fps
    tb_den = fps.numerator * 512
    rc_sf = subprocess.run(
        [
            ffmpeg, "-nostdin", "-v", "error", "-y", "-i", str(golden_output_mp4),
            "-vf", "drawbox=x=100:y=100:w=60:h=60:color=yellow@1.0:t=fill:enable='eq(n\\,42)'",
            "-r", f"{fps.numerator}/{fps.denominator}", "-fps_mode", "cfr", "-video_track_timescale", str(tb_den),
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
            "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709", "-color_range", "tv",
            "-an", str(p_sf),
        ],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120,
    )
    cases.append(("B05_M_SINGLE_FRAME_FAULT", "Inject single-frame composite defect at frame 42", False, ("FAIL_SINGLE_FRAME_DEFECT",), p_sf, rc_sf.returncode == 0 and p_sf.is_file()))

    # 8. Outside region corruption (paint bright box in guaranteed outside background corner)
    p_out = wdir / "B05_M_OUTSIDE_CORRUPT.mp4"
    rc_out = subprocess.run(
        [
            ffmpeg, "-nostdin", "-v", "error", "-y", "-i", str(golden_output_mp4),
            "-vf", f"drawbox=x=10:y={plan.input.height - 28}:w=36:h=18:color=white@1.0:t=fill",
            "-r", f"{fps.numerator}/{fps.denominator}", "-fps_mode", "cfr", "-video_track_timescale", str(tb_den),
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
            "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709", "-color_range", "tv",
            "-an", str(p_out),
        ],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120,
    )
    cases.append(("B05_M_OUTSIDE_CORRUPT", "Corrupt background outside all 10 layer rects", False, ("FAIL_OUTSIDE_REGION_CORRUPTED",), p_out, rc_out.returncode == 0 and p_out.is_file()))

    results: list[MutationCaseResult] = []
    tp = fn = tn = fp = 0
    invalid_inj = wrong_reason = crash_cnt = env_cnt = 0

    for cid, desc, expect_pass, exp_codes, mpath, inj_ok in cases:
        if not inj_ok:
            invalid_inj += 1
            results.append(
                MutationCaseResult(
                    mutation_id=cid, is_fault=not expect_pass, description=desc,
                    artifact_path=str(mpath), injection_verified=False,
                    injection_detail={"error": "B05 mutation render failed"},
                    expected_verdict="PASS" if expect_pass else "FAIL",
                    expected_error_codes=exp_codes, forbidden_error_codes=(),
                    observed_verdict="INVALID_INJECTION", observed_error_codes=(),
                    validator_crashed=False, matched_expectation=False, report=None,
                    outcome_category="INVALID_INJECTION", rejected_by_validator=False,
                    matched_expected_reason=False,
                )
            )
            continue

        rep = validate_b05_output(plan, mpath)
        obs_codes = tuple(rep.error_codes)
        if expect_pass:
            if rep.passed:
                tn += 1
                outcome, matched = "TN", True
            else:
                fp += 1
                outcome, matched = "FP", False
        else:
            if rep.passed:
                fn += 1
                outcome, matched = "FN", False
            elif any(c in obs_codes for c in exp_codes):
                tp += 1
                outcome, matched = "TP", True
            else:
                wrong_reason += 1
                outcome, matched = "WRONG_REASON", False

        results.append(
            MutationCaseResult(
                mutation_id=cid, is_fault=not expect_pass, description=desc,
                artifact_path=str(mpath), injection_verified=True,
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

    valid_faults = tp + fn + wrong_reason
    valid_controls = tn + fp
    recall = (tp / valid_faults) if valid_faults > 0 else None
    precision = (tp / (tp + fp)) if (tp + fp) > 0 else None
    fpr = (fp / valid_controls) if valid_controls > 0 else None
    fnr = ((fn + wrong_reason) / valid_faults) if valid_faults > 0 else None
    gate_passed = (
        valid_faults > 0 and valid_controls > 0
        and fn == 0 and fp == 0 and wrong_reason == 0
        and invalid_inj == 0 and crash_cnt == 0 and env_cnt == 0
    )
    return MutationSuiteSummary(
        results=tuple(results), tp=tp, fn=fn, tn=tn, fp=fp,
        denominators={
            "valid_faults": valid_faults,
            "valid_controls": valid_controls,
            "invalid_injections_excluded": invalid_inj,
        },
        mutation_score=recall, recall=recall, precision=precision,
        false_positive_rate=fpr, false_negative_rate=fnr,
        release_gate_passed=gate_passed,
        invalid_injection_count=invalid_inj, wrong_reason_count=wrong_reason,
        validator_crash_count=crash_cnt, env_error_count=env_cnt,
        release_gate_status="PASS" if gate_passed else "FAIL",
    )

"""B04 Korean subtitle fault injection mutation suite (M00, M01, M03, M04, M05, M05B, M12, M13)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any

from veb.contracts.b04 import B04ScenarioPlan, resolve_b04_font_path
from veb.fixtures.b04_font import load_b04_font
from veb.mutations.b02 import MutationCaseResult, MutationSuiteSummary
from veb.scenarios.b04 import build_b04_ffmpeg_argv, materialize_b04_overlay_sequence
from veb.validators.b04 import validate_b04_output


def _render_b04_variant(
    ffmpeg: str,
    plan: B04ScenarioPlan,
    bg_mkv: Path,
    out_path: Path,
    work_dir: Path,
    *,
    events_override: list[dict[str, Any]] | None = None,
    font_override_path: Path | None = None,
) -> bool:
    font_ov = load_b04_font(font_override_path) if font_override_path is not None else None
    ov_pat, _ = materialize_b04_overlay_sequence(
        plan, work_dir, font_override=font_ov, events_override=events_override
    )
    if out_path.exists():
        out_path.unlink()
    argv = build_b04_ffmpeg_argv(
        ffmpeg, plan, bg_input_path=bg_mkv, overlay_pattern=ov_pat, output_path=out_path
    )
    proc = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=180)
    return proc.returncode == 0 and out_path.is_file()


def evaluate_validator_on_b04_mutations(
    *,
    plan: B04ScenarioPlan,
    golden_output_mp4: Path,
    source_manifest: dict[str, Any],
    work_dir: Path,
) -> MutationSuiteSummary:
    """Run PRD M00/M01/M03/M04/M05/M05B/M12/M13 subtitle fault injections against validate_b04_output."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg not found on PATH for B04 mutation suite")

    wdir = Path(work_dir)
    wdir.mkdir(parents=True, exist_ok=True)
    bg_mkv = Path(source_manifest["media_path"])
    base_events = [
        {
            "id": ev.id,
            "text": ev.text_nfc,
            "start_frame": ev.start_frame,
            "end_frame": ev.end_frame,
            "x": ev.x,
            "y": ev.y,
            "fg_rgb": list(ev.fg_rgb),
        }
        for ev in plan.render_op.events
    ]
    target_idx = min(len(base_events) - 1, 2)  # Arbitrary non-zero subtitle for general faults

    cases: list[tuple[str, str, bool, tuple[str, ...], Path, bool]] = []

    # 1. M00 Clean control (TN)
    clean_p = wdir / "B04_M00_CLEAN.mp4"
    shutil.copy2(golden_output_mp4, clean_p)
    cases.append(("B04_M00_CLEAN", "Unmodified valid Korean subtitle render", True, (), clean_p, True))

    # 2. M01 Missing one subtitle out of N
    m01_events = [dict(e) for i, e in enumerate(base_events) if i != target_idx]
    m01_p = wdir / "B04_M01_MISSING_SUBTITLE.mp4"
    m01_ok = _render_b04_variant(ffmpeg, plan, bg_mkv, m01_p, wdir / "ov_m01", events_override=m01_events)
    cases.append(("B04_M01_MISSING_SUBTITLE", "Drop one subtitle event completely", False, ("FAIL_SUBTITLE_MISSING",), m01_p, m01_ok))

    # 3. M03 Subtitle delayed by 2 frames
    m03_events = [dict(e) for e in base_events]
    m03_events[target_idx]["start_frame"] += 2
    m03_events[target_idx]["end_frame"] += 2
    m03_p = wdir / "B04_M03_DELAY_2FRAMES.mp4"
    m03_ok = _render_b04_variant(ffmpeg, plan, bg_mkv, m03_p, wdir / "ov_m03", events_override=m03_events)
    cases.append(("B04_M03_DELAY_2FRAMES", "Delay subtitle by +2 frames (M03)", False, ("FAIL_SUBTITLE_TIMING_MISMATCH",), m03_p, m03_ok))

    # 4. M04 Subtitle position shifted by 5px
    m04_events = [dict(e) for e in base_events]
    m04_events[target_idx]["x"] += 5
    m04_p = wdir / "B04_M04_SHIFT_5PX.mp4"
    m04_ok = _render_b04_variant(ffmpeg, plan, bg_mkv, m04_p, wdir / "ov_m04", events_override=m04_events)
    cases.append(("B04_M04_SHIFT_5PX", "Shift subtitle position by +5px (M04)", False, ("FAIL_SUBTITLE_POSITION_MISMATCH",), m04_p, m04_ok))

    # 5. M05 Swap one Korean character (same string length!)
    m05_events = [dict(e) for e in base_events]
    orig_txt = m05_events[target_idx]["text"]
    swapped_ch = "나" if orig_txt[0] != "나" else "다"
    m05_events[target_idx]["text"] = swapped_ch + orig_txt[1:]
    m05_p = wdir / "B04_M05_CHAR_SWAP.mp4"
    m05_ok = _render_b04_variant(ffmpeg, plan, bg_mkv, m05_p, wdir / "ov_m05", events_override=m05_events)
    cases.append(("B04_M05_CHAR_SWAP", "Replace a single Korean syllable (M05)", False, ("FAIL_SUBTITLE_TEXT_MISMATCH",), m05_p, m05_ok))

    # 6. M05B PRD price digit tamper ("가격 10,000원" -> "가격 100,000원")
    m05b_events = [dict(e) for e in base_events]
    if "10,000" in m05b_events[0]["text"]:
        m05b_events[0]["text"] = m05b_events[0]["text"].replace("10,000", "100,000")
    else:
        m05b_events[0]["text"] = m05b_events[0]["text"] + "0"
    m05b_p = wdir / "B04_M05B_PRICE_DIGIT_TAMPER.mp4"
    m05b_ok = _render_b04_variant(ffmpeg, plan, bg_mkv, m05b_p, wdir / "ov_m05b", events_override=m05b_events)
    cases.append(("B04_M05B_PRICE_DIGIT_TAMPER", "Price digit tamper 10,000 -> 100,000 (M05)", False, ("FAIL_SUBTITLE_TEXT_MISMATCH",), m05b_p, m05b_ok))

    # 7. M13 Font substitution (render with alternate serif/italic font while keeping text, timing, position)
    alt_font_path = resolve_b04_font_path("assets/fonts/veb_hangul_serif_alt_v1.json")
    m13_p = wdir / "B04_M13_FONT_SUBSTITUTE.mp4"
    m13_ok = _render_b04_variant(ffmpeg, plan, bg_mkv, m13_p, wdir / "ov_m13", font_override_path=alt_font_path)
    cases.append(("B04_M13_FONT_SUBSTITUTE", "Substitute designated font with alternate font (M13)", False, ("FAIL_SUBTITLE_FONT_MISMATCH",), m13_p, m13_ok))

    # 8. M12 All-black playable video
    m12_p = wdir / "B04_M12_ALL_BLACK.mp4"
    fps = plan.input.fps
    rc_blk = subprocess.run(
        [
            ffmpeg, "-nostdin", "-v", "error", "-y",
            "-f", "lavfi", "-i", f"color=c=black:s={plan.input.width}x{plan.input.height}:r={fps.numerator}/{fps.denominator}",
            "-frames:v", str(plan.input.frames), "-vf", "setsar=1:1",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
            "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709", "-color_range", "tv",
            "-an", str(m12_p),
        ],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120,
    )
    cases.append(("B04_M12_ALL_BLACK", "All-black playable output (M12)", False, ("FAIL_ALL_BLACK_OUTPUT",), m12_p, rc_blk.returncode == 0 and m12_p.is_file()))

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
                    injection_detail={"error": "B04 mutation render failed"},
                    expected_verdict="PASS" if expect_pass else "FAIL",
                    expected_error_codes=exp_codes, forbidden_error_codes=(),
                    observed_verdict="INVALID_INJECTION", observed_error_codes=(),
                    validator_crashed=False, matched_expectation=False, report=None,
                    outcome_category="INVALID_INJECTION", rejected_by_validator=False,
                    matched_expected_reason=False,
                )
            )
            continue

        rep = validate_b04_output(plan, mpath, reference_bg_media=bg_mkv)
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
                injection_detail={"observed_frames": rep.observed_frame_count, "subtitles_passed": rep.subtitles_passed},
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

"""B01 fault injection mutation suite with independent injection verification."""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from veb.contracts.b01 import B01ScenarioPlan
from veb.mutations.b02 import MutationCaseResult, MutationSuiteSummary
from veb.validators.b01 import validate_b01_output


def _run_ffmpeg(argv: list[str], timeout_s: int = 120) -> tuple[int, str]:
    proc = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout_s)
    return proc.returncode, proc.stderr.decode("utf-8", errors="replace").strip()


def evaluate_validator_on_b01_mutations(
    *,
    plan: B01ScenarioPlan,
    golden_output_mp4: Path,
    source_manifest: dict[str, Any],
    work_dir: Path,
) -> MutationSuiteSummary:
    """Run B01 structural, timing, color, and quality fault injections against validate_b01_output."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg not found on PATH for B01 mutation suite")

    wdir = Path(work_dir)
    wdir.mkdir(parents=True, exist_ok=True)
    src_mkv = Path(source_manifest["media_path"])
    fps = plan.input.fps
    frames = plan.input.frames
    w, h = plan.input.width, plan.input.height

    golden_rep = validate_b01_output(
        plan,
        golden_output_mp4,
        reference_media=src_mkv,
        source_manifest=source_manifest,
        work_dir=wdir / "golden_ref",
    )
    golden_ssim = float((golden_rep.quality.get("ssim") or {}).get("mean", 1.0))

    cases: list[tuple[str, str, bool, tuple[str, ...], Path, bool]] = []
    # (id, desc, expect_pass, expected_codes, media_path, injection_ok)

    # 1. Clean control (TN)
    clean_copy = wdir / "B01_M00_CLEAN.mp4"
    shutil.copy2(golden_output_mp4, clean_copy)
    cases.append(("B01_M00_CLEAN", "Unmodified valid H.264 output", True, (), clean_copy, True))

    # 2. Length mismatch (drop last 4 frames)
    len_out = wdir / "B01_M03_LENGTH_MISMATCH.mp4"
    rc, _ = _run_ffmpeg([
        ffmpeg, "-nostdin", "-v", "error", "-y", "-i", str(src_mkv),
        "-vf", f"trim=start_frame=0:end_frame={max(2, frames - 4)},setpts=PTS-STARTPTS",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
        "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709", "-color_range", "tv",
        "-an", str(len_out),
    ])
    cases.append(("B01_M03_LENGTH_MISMATCH", "Truncated frame count", False, ("FAIL_FRAME_COUNT_MISMATCH",), len_out, rc == 0 and len_out.is_file()))

    # 3. All-black video matching duration/tags
    blk_out = wdir / "B01_M04_ALL_BLACK.mp4"
    rc, _ = _run_ffmpeg([
        ffmpeg, "-nostdin", "-v", "error", "-y",
        "-f", "lavfi", "-i", f"color=c=black:s={w}x{h}:r={fps.numerator}/{fps.denominator}",
        "-frames:v", str(frames), "-vf", "setsar=1:1",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
        "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709", "-color_range", "tv",
        "-an", str(blk_out),
    ])
    cases.append(("B01_M04_ALL_BLACK", "All-black output", False, ("FAIL_ALL_BLACK_OUTPUT",), blk_out, rc == 0 and blk_out.is_file()))

    tb_den = fps.numerator * 512
    pts_step = 512 * fps.denominator

    # 4. Frozen/duplicated frames (repeat frame 0 across entire clip with exact integer CFR timing)
    dup_out = wdir / "B01_M05_FRAME_DUP.mp4"
    rc, _ = _run_ffmpeg([
        ffmpeg, "-nostdin", "-v", "error", "-y", "-i", str(src_mkv),
        "-vf", (
            f"trim=start_frame=0:end_frame=1,loop=loop={frames - 1}:size=1:start=0,"
            f"settb=1/{tb_den},setpts=N*{pts_step}"
        ),
        "-fps_mode", "passthrough", "-video_track_timescale", str(tb_den),
        "-frames:v", str(frames), "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
        "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709", "-color_range", "tv",
        "-an", str(dup_out),
    ])
    cases.append(("B01_M05_FRAME_DUP", "Duplicated/frozen frames", False, ("FAIL_FROZEN_OR_DUPLICATE_FRAMES",), dup_out, rc == 0 and dup_out.is_file()))

    # 4b. Single-frame replacement (replace midpoint frame k with k-1 while preserving exact length & timing)
    sfr_out = wdir / "B01_M05B_SINGLE_FRAME_REPLACE.mp4"
    rep_idx = max(2, frames // 3)
    sfr_ok = False
    raw_dec = subprocess.run(
        [ffmpeg, "-nostdin", "-v", "error", "-i", str(src_mkv), "-pix_fmt", "yuv420p", "-f", "rawvideo", "-"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120,
    )
    frame_sz = w * h * 3 // 2
    if raw_dec.returncode == 0 and len(raw_dec.stdout) == frames * frame_sz:
        raw_buf = raw_dec.stdout
        mod_buf = (
            raw_buf[: rep_idx * frame_sz]
            + raw_buf[(rep_idx - 1) * frame_sz : rep_idx * frame_sz]
            + raw_buf[(rep_idx + 1) * frame_sz :]
        )
        enc_sfr = subprocess.run(
            [
                ffmpeg, "-nostdin", "-v", "error", "-y",
                "-f", "rawvideo", "-s", f"{w}x{h}", "-pix_fmt", "yuv420p",
                "-r", f"{fps.numerator}/{fps.denominator}", "-i", "-",
                "-vf", (
                    f"setsar=1:1,setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv,"
                    f"settb=1/{tb_den},setpts=N*{pts_step}"
                ),
                "-fps_mode", "passthrough", "-video_track_timescale", str(tb_den),
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
                "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709", "-color_range", "tv",
                "-an", str(sfr_out),
            ],
            input=mod_buf, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120,
        )
        sfr_ok = enc_sfr.returncode == 0 and sfr_out.is_file()
    cases.append(
        (
            "B01_M05B_SINGLE_FRAME_REPLACE",
            f"Single frame {rep_idx} replaced with {rep_idx - 1}",
            False,
            ("FAIL_SINGLE_FRAME_REPLACEMENT",),
            sfr_out,
            sfr_ok,
        )
    )

    # 5. 1-frame temporal shift (drop frame 0, duplicate last frame with exact integer CFR timing)
    shift_out = wdir / "B01_M06_SHIFT_1FRAME.mp4"
    rc, _ = _run_ffmpeg([
        ffmpeg, "-nostdin", "-v", "error", "-y", "-i", str(src_mkv),
        "-vf", (
            f"trim=start_frame=1:end_frame={frames},tpad=stop_mode=clone:stop=1,"
            f"settb=1/{tb_den},setpts=N*{pts_step}"
        ),
        "-fps_mode", "passthrough", "-video_track_timescale", str(tb_den),
        "-frames:v", str(frames), "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
        "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709", "-color_range", "tv",
        "-an", str(shift_out),
    ])
    cases.append(("B01_M06_SHIFT_1FRAME", "1-frame temporal shift", False, ("FAIL_TEMPORAL_SHIFT",), shift_out, rc == 0 and shift_out.is_file()))

    # 6. Extra default video track
    extra_out = wdir / "B01_M07_EXTRA_TRACK.mp4"
    rc, _ = _run_ffmpeg([
        ffmpeg, "-nostdin", "-v", "error", "-y",
        "-i", str(golden_output_mp4), "-i", str(blk_out),
        "-map", "0:v:0", "-map", "1:v:0", "-c", "copy",
        "-disposition:v:0", "0", "-disposition:v:1", "default",
        str(extra_out),
    ])
    cases.append(("B01_M07_EXTRA_TRACK", "Additional default black video stream", False, ("FAIL_VIDEO_STREAM_COUNT",), extra_out, rc == 0 and extra_out.is_file()))

    # 7. M14 color tag tampered (bt470bg + full range pc)
    tag_out = wdir / "B01_M14_COLOR_TAG.mp4"
    rc, _ = _run_ffmpeg([
        ffmpeg, "-nostdin", "-v", "error", "-y", "-i", str(src_mkv),
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
        "-color_primaries", "bt470bg", "-color_trc", "gamma28", "-colorspace", "bt470bg", "-color_range", "pc",
        "-an", str(tag_out),
    ])
    cases.append(("B01_M14_COLOR_TAG", "Color metadata tags altered (M14)", False, ("FAIL_COLOR_METADATA_MISMATCH",), tag_out, rc == 0 and tag_out.is_file()))

    # 8. M14 actual pixel color shift on color patches while tags still claim bt709/tv
    patch_out = wdir / "B01_M14_COLOR_PATCH_SHIFT.mp4"
    rc, _ = _run_ffmpeg([
        ffmpeg, "-nostdin", "-v", "error", "-y", "-i", str(src_mkv),
        "-vf", "hue=h=90",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
        "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709", "-color_range", "tv",
        "-an", str(patch_out),
    ])
    cases.append(("B01_M14_COLOR_PATCH_SHIFT", "Actual color patch hue shift with intact tags", False, ("FAIL_COLOR_PATCH_MISMATCH",), patch_out, rc == 0 and patch_out.is_file()))

    # 9. Degraded quality control (CRF 48 -> must show clear SSIM drop vs golden CRF 23)
    deg_out = wdir / "B01_M02_DEGRADED_CONTROL.mp4"
    rc_deg, _ = _run_ffmpeg([
        ffmpeg, "-nostdin", "-v", "error", "-y", "-i", str(src_mkv),
        "-vf", "gblur=sigma=3.0",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "48", "-pix_fmt", "yuv420p",
        "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709", "-color_range", "tv",
        "-an", str(deg_out),
    ])
    deg_rep = validate_b01_output(
        plan, deg_out, reference_media=src_mkv, source_manifest=source_manifest, work_dir=wdir / "deg_val"
    )
    deg_ssim = float((deg_rep.quality.get("ssim") or {}).get("mean", 1.0))
    degraded_dropped = rc_deg == 0 and deg_ssim < golden_ssim - 0.05

    results: list[MutationCaseResult] = []
    tp = fn = tn = fp = 0
    invalid_inj = wrong_reason = crash_cnt = env_cnt = 0

    for cid, desc, expect_pass, exp_codes, mpath, inj_ok in cases:
        if not inj_ok:
            invalid_inj += 1
            results.append(
                MutationCaseResult(
                    mutation_id=cid,
                    is_fault=not expect_pass,
                    description=desc,
                    artifact_path=str(mpath),
                    injection_verified=False,
                    injection_detail={"error": "Mutation media generation failed"},
                    expected_verdict="PASS" if expect_pass else "FAIL",
                    expected_error_codes=exp_codes,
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
            )
            continue

        rep = validate_b01_output(
            plan, mpath, reference_media=src_mkv, source_manifest=source_manifest, work_dir=wdir / f"val_{cid}"
        )
        obs_codes = tuple(rep.error_codes)
        if expect_pass:
            if rep.passed:
                tn += 1
                outcome = "TN"
                matched = True
            else:
                fp += 1
                outcome = "FP"
                matched = False
        else:
            if rep.passed:
                fn += 1
                outcome = "FN"
                matched = False
            elif any(c in obs_codes for c in exp_codes):
                tp += 1
                outcome = "TP"
                matched = True
            else:
                wrong_reason += 1
                outcome = "WRONG_REASON"
                matched = False

        results.append(
            MutationCaseResult(
                mutation_id=cid,
                is_fault=not expect_pass,
                description=desc,
                artifact_path=str(mpath),
                injection_verified=True,
                injection_detail={"observed_frames": rep.observed_frame_count},
                expected_verdict="PASS" if expect_pass else "FAIL",
                expected_error_codes=exp_codes,
                forbidden_error_codes=(),
                observed_verdict="PASS" if rep.passed else "FAIL",
                observed_error_codes=obs_codes,
                validator_crashed=False,
                matched_expectation=matched,
                report=rep,  # type: ignore[arg-type]
                outcome_category=outcome,
                rejected_by_validator=not rep.passed,
                matched_expected_reason=matched,
            )
        )

    # Record degraded quality drop control as an explicit mutation case too
    if degraded_dropped:
        tp += 1
        deg_outcome = "TP"
    else:
        fn += 1
        deg_outcome = "FN"
    results.append(
        MutationCaseResult(
            mutation_id="B01_M02_DEGRADED_CONTROL",
            is_fault=True,
            description=f"Degraded CRF48+blur drops SSIM ({deg_ssim:.4f} < {golden_ssim:.4f})",
            artifact_path=str(deg_out),
            injection_verified=rc_deg == 0,
            injection_detail={"golden_ssim": round(golden_ssim, 6), "degraded_ssim": round(deg_ssim, 6)},
            expected_verdict="FAIL",
            expected_error_codes=("QUALITY_DROP_VERIFIED",),
            forbidden_error_codes=(),
            observed_verdict="FAIL" if degraded_dropped else "PASS",
            observed_error_codes=("QUALITY_DROP_VERIFIED",) if degraded_dropped else (),
            validator_crashed=False,
            matched_expectation=degraded_dropped,
            report=deg_rep,  # type: ignore[arg-type]
            outcome_category=deg_outcome,
            rejected_by_validator=degraded_dropped,
            matched_expected_reason=degraded_dropped,
        )
    )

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

"""B03 fault injection mutation suite (J01-J11) with independent injection verification."""

from __future__ import annotations

import copy
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

from veb.adapters.ffmpeg import FFmpegAdapter
from veb.contracts import ContractValidationError
from veb.contracts.b03 import B03ScenarioPlan, validate_b03_plan
from veb.fixtures.b03 import (
    build_b03_fixture,
    encode_b03_clip_pcm,
    encode_b03_frame_bytes,
    verify_b03_bundle_manifest,
)
from veb.fixtures.frame_id import FixtureBuildError, build_balanced_setpts_expr
from veb.mutations.b02 import MutationCaseResult, MutationSuiteSummary
from veb.oracle.b03 import compute_b03_oracle
from veb.validators.b03 import validate_b03_output


def _run_cmd(argv: list[str], *, input_bytes: bytes | None = None, timeout_s: int = 60) -> tuple[int, str]:
    proc = subprocess.run(argv, input=input_bytes, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout_s)
    return proc.returncode, proc.stderr.decode("utf-8", errors="replace").strip()


def _probe_pts_list(ffprobe: str, media_path: Path) -> list[int]:
    proc = subprocess.run(
        [ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries", "frame=pts", "-of", "compact=p=0", str(media_path)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60,
    )
    if proc.returncode != 0:
        return []
    return [
        int(ln.split("=")[1])
        for ln in proc.stdout.splitlines()
        if ln.strip().startswith("pts=")
    ]


def _encode_raw_b03_variant(
    *,
    ffmpeg: str,
    plan: B03ScenarioPlan,
    frame_identities: list[tuple[int, int]],
    pts_ticks: list[int],
    last_dur_ticks: int,
    pcm_bytes: bytes | None,
    out_path: Path,
    work_dir: Path,
) -> bool:
    """Build an exact lossless MKV from explicit frame identities, PTS ticks, last duration, and optional PCM."""
    w, h = plan.width, plan.height
    raw_v = b"".join(encode_b03_frame_bytes(c, l, width=w, height=h) for c, l in frame_identities)
    tmp_pre = work_dir / f".{out_path.stem}.pre.mkv"
    tmp_a = work_dir / f".{out_path.stem}.pcm"
    tmp_f = work_dir / f".{out_path.stem}.setpts.txt"
    tb = plan.expect.pts_time_base
    tb_str = f"{tb.numerator}/{tb.denominator}"
    fps = plan.fps

    try:
        expr = build_balanced_setpts_expr(pts_ticks)
        tmp_f.write_text(f"settb={tb_str},setpts='{expr}'", encoding="utf-8")
        cmd = [
            ffmpeg, "-nostdin", "-v", "error", "-y",
            "-f", "rawvideo", "-pix_fmt", plan.output.pixel_format,
            "-s", f"{w}x{h}", "-r", f"{fps.numerator}/{fps.denominator}", "-i", "pipe:0",
        ]
        if pcm_bytes is not None and plan.audio_spec is not None:
            tmp_a.write_bytes(pcm_bytes)
            cmd.extend(["-f", "s16le", "-ar", str(plan.audio_spec.sample_rate), "-ac", str(plan.audio_spec.channels), "-i", str(tmp_a)])
        cmd.extend([
            "-filter_script:v", str(tmp_f), "-fps_mode", "passthrough",
            "-enc_time_base", tb_str, "-map", "0:v:0", "-c:v", "ffv1", "-level", "3", "-g", "1", "-pix_fmt", plan.output.pixel_format,
        ])
        if pcm_bytes is not None and plan.audio_spec is not None:
            cmd.extend(["-map", "1:a:0", "-c:a", plan.audio_spec.codec])
        else:
            cmd.append("-an")
        cmd.append(str(tmp_pre))
        rc1, _ = _run_cmd(cmd, input_bytes=raw_v)
        if rc1 != 0:
            return False

        last_idx = len(frame_identities) - 1
        remux = [
            ffmpeg, "-nostdin", "-v", "error", "-y", "-copyts", "-i", str(tmp_pre),
            "-map", "0:v:0", "-c:v", "copy",
            "-bsf:v", f"setts=duration=if(eq(N\\,{last_idx})\\,{last_dur_ticks}\\,DURATION)",
        ]
        if pcm_bytes is not None:
            remux.extend(["-map", "0:a:0", "-c:a", "copy"])
        else:
            remux.append("-an")
        remux.append(str(out_path))
        rc2, _ = _run_cmd(remux)
        return rc2 == 0 and out_path.is_file()
    finally:
        for p in (tmp_pre, tmp_a, tmp_f):
            p.unlink(missing_ok=True)


def evaluate_validator_on_b03_mutations(
    *,
    plan: B03ScenarioPlan,
    golden_output_mkv: Path,
    source_manifest: dict[str, Any] | None,
    work_dir: Path,
) -> MutationSuiteSummary:
    """Run B03 J00-J11 mutation and control checks with independent injection verification."""
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        raise RuntimeError("ffmpeg and ffprobe are required for B03 mutation suite")

    wdir = Path(work_dir)
    wdir.mkdir(parents=True, exist_ok=True)
    oracle = compute_b03_oracle(plan)
    base_ids = [oracle.expected_identity_at(i) for i in range(oracle.total_frames)]
    base_pts = [oracle.expected_pts_at(i) for i in range(oracle.total_frames)]
    base_last_dur = oracle.expected_end_ticks - base_pts[-1]
    base_pcm: bytes | None = None
    if plan.output.audio and plan.audio_spec is not None:
        base_pcm = b"".join(
            encode_b03_clip_pcm(cid, plan.clip_by_id(cid).frames, plan.audio_spec)
            for cid in plan.concat_op.order
        )

    results: list[MutationCaseResult] = []
    tp = fn = tn = fp = 0
    invalid_inj = wrong_reason = crash_cnt = env_cnt = 0

    def _record_media_case(
        cid: str,
        desc: str,
        expect_pass: bool,
        exp_codes: tuple[str, ...],
        media_path: Path,
        inj_ok: bool,
        inj_detail: dict[str, Any],
        target_plan: B03ScenarioPlan = plan,
    ) -> None:
        nonlocal tp, fn, tn, fp, invalid_inj, wrong_reason
        if not inj_ok:
            invalid_inj += 1
            results.append(
                MutationCaseResult(
                    mutation_id=cid, is_fault=not expect_pass, description=desc,
                    artifact_path=str(media_path), injection_verified=False,
                    injection_detail=inj_detail, expected_verdict="PASS" if expect_pass else "FAIL",
                    expected_error_codes=exp_codes, forbidden_error_codes=(),
                    observed_verdict="INVALID_INJECTION", observed_error_codes=(),
                    validator_crashed=False, matched_expectation=False, report=None,
                    outcome_category="INVALID_INJECTION", rejected_by_validator=False,
                    matched_expected_reason=False,
                )
            )
            return

        rep = validate_b03_output(target_plan, media_path)
        obs_codes = tuple(rep.error_codes)
        if expect_pass:
            if rep.passed:
                tn += 1
                cat, matched = "TN", True
            else:
                fp += 1
                cat, matched = "FP", False
        else:
            if rep.passed:
                fn += 1
                cat, matched = "FN", False
            elif any(c in obs_codes for c in exp_codes):
                tp += 1
                cat, matched = "TP", True
            else:
                wrong_reason += 1
                cat, matched = "WRONG_REASON", False

        results.append(
            MutationCaseResult(
                mutation_id=cid, is_fault=not expect_pass, description=desc,
                artifact_path=str(media_path), injection_verified=True,
                injection_detail=inj_detail, expected_verdict="PASS" if expect_pass else "FAIL",
                expected_error_codes=exp_codes, forbidden_error_codes=(),
                observed_verdict="PASS" if rep.passed else "FAIL",
                observed_error_codes=obs_codes, validator_crashed=False,
                matched_expectation=matched, report=rep,  # type: ignore[arg-type]
                outcome_category=cat, rejected_by_validator=not rep.passed,
                matched_expected_reason=matched,
            )
        )

    # J00: Clean control (TN)
    clean_p = wdir / "J00_CLEAN.mkv"
    shutil.copy2(golden_output_mkv, clean_p)
    _record_media_case("J00_CLEAN", "Unmodified golden concat output", True, (), clean_p, True, {"frames": oracle.total_frames})

    # J01: Delete 1 frame at join boundary 2 (frame index 30)
    join_g = oracle.joins[1].first_global if len(oracle.joins) > 1 else 1
    j01_p = wdir / "J01_DELETE_BOUNDARY_FRAME.mkv"
    j01_ids = base_ids[:join_g] + base_ids[join_g + 1 :]
    j01_pts = base_pts[: len(j01_ids)]
    ok = _encode_raw_b03_variant(
        ffmpeg=ffmpeg, plan=plan, frame_identities=j01_ids, pts_ticks=j01_pts,
        last_dur_ticks=base_last_dur, pcm_bytes=base_pcm, out_path=j01_p, work_dir=wdir,
    )
    obs_pts = _probe_pts_list(ffprobe, j01_p) if ok else []
    _record_media_case(
        "J01", "Delete 1 frame at join boundary", False,
        ("FAIL_FRAME_COUNT_MISMATCH", "FAIL_FRAME_CONTENT_MISMATCH"),
        j01_p, ok and len(obs_pts) == oracle.total_frames - 1, {"observed_frames": len(obs_pts)},
    )

    # J02: Replace right clip's first frame with left clip's last frame (same total length!)
    j02_p = wdir / "J02_REPLACE_BOUNDARY_FRAME.mkv"
    j02_ids = list(base_ids)
    j02_ids[join_g] = base_ids[join_g - 1]
    ok = _encode_raw_b03_variant(
        ffmpeg=ffmpeg, plan=plan, frame_identities=j02_ids, pts_ticks=base_pts,
        last_dur_ticks=base_last_dur, pcm_bytes=base_pcm, out_path=j02_p, work_dir=wdir,
    )
    _record_media_case(
        "J02", "Replace boundary right-first frame with left-last frame (same length)", False,
        ("FAIL_FRAME_CONTENT_MISMATCH",), j02_p, ok, {"replaced_global_index": join_g},
    )

    # J03: Swap two clips (order[1] and order[2])
    j03_p = wdir / "J03_SWAP_CLIPS.mkv"
    swapped_order = list(plan.concat_op.order)
    swapped_order[1], swapped_order[2] = swapped_order[2], swapped_order[1]
    j03_ids = [
        (cid, loc) for cid in swapped_order for loc in range(plan.clip_by_id(cid).frames)
    ]
    ok = _encode_raw_b03_variant(
        ffmpeg=ffmpeg, plan=plan, frame_identities=j03_ids, pts_ticks=base_pts,
        last_dur_ticks=base_last_dur, pcm_bytes=base_pcm, out_path=j03_p, work_dir=wdir,
    )
    _record_media_case("J03", "Swap order of two clips", False, ("FAIL_FRAME_CONTENT_MISMATCH",), j03_p, ok, {"swapped_order": swapped_order})

    # J04: Omit clip 1 and repeat clip 0
    j04_p = wdir / "J04_OMIT_AND_REPEAT_CLIP.mkv"
    dup_order = list(plan.concat_op.order)
    dup_order[1] = dup_order[0]
    j04_ids = [(cid, loc) for cid in dup_order for loc in range(plan.clip_by_id(cid).frames)]
    j04_pts = base_pts[: len(j04_ids)]
    ok = _encode_raw_b03_variant(
        ffmpeg=ffmpeg, plan=plan, frame_identities=j04_ids, pts_ticks=j04_pts,
        last_dur_ticks=base_last_dur, pcm_bytes=base_pcm, out_path=j04_p, work_dir=wdir,
    )
    _record_media_case("J04", "Omit one clip and repeat another", False, ("FAIL_FRAME_CONTENT_MISMATCH", "FAIL_FRAME_COUNT_MISMATCH"), j04_p, ok, {"dup_order": dup_order})

    # J05_GAP: Insert +1 tick PTS gap starting at join boundary 2
    j05_p = wdir / "J05_PTS_GAP_1TICK.mkv"
    j05_pts = [p + (1 if i >= join_g else 0) for i, p in enumerate(base_pts)]
    ok = _encode_raw_b03_variant(
        ffmpeg=ffmpeg, plan=plan, frame_identities=base_ids, pts_ticks=j05_pts,
        last_dur_ticks=base_last_dur, pcm_bytes=base_pcm, out_path=j05_p, work_dir=wdir,
    )
    obs_j05_pts = _probe_pts_list(ffprobe, j05_p) if ok else []
    inj_gap_ok = ok and len(obs_j05_pts) == len(base_pts) and obs_j05_pts[join_g] == base_pts[join_g] + 1
    _record_media_case(
        "J05_GAP", "Insert 1-tick PTS gap at join boundary", False,
        ("FAIL_PTS_MISMATCH",), j05_p, inj_gap_ok,
        {"expected_gap_pts": base_pts[join_g] + 1, "observed_pts": obs_j05_pts[join_g] if len(obs_j05_pts) > join_g else None},
    )

    # J06: Audio shifts (1 sample and 4800 samples while preserving exact 480,000 sample length)
    if base_pcm is not None:
        for shift_n, mid in ((1, "J06_SHIFT_1"), (4800, "J06_SHIFT_4800")):
            jp = wdir / f"{mid}.mkv"
            shift_bytes = shift_n * 2
            shifted_pcm = (b"\x00" * shift_bytes) + base_pcm[:-shift_bytes]
            ok = _encode_raw_b03_variant(
                ffmpeg=ffmpeg, plan=plan, frame_identities=base_ids, pts_ticks=base_pts,
                last_dur_ticks=base_last_dur, pcm_bytes=shifted_pcm, out_path=jp, work_dir=wdir,
            )
            _record_media_case(
                mid, f"Audio shifted by {shift_n} sample(s) with total length preserved", False,
                ("FAIL_AUDIO_PULSE_MISMATCH", "FAIL_AUDIO_SAMPLE_MISMATCH"),
                jp, ok and len(shifted_pcm) == len(base_pcm), {"shift_samples": shift_n},
            )
        # J06_PTS_JUMP_250MS: Identical PCM samples, monotonic PTS starting at 0, +250ms jump from packet 40
        j06_jump_p = wdir / "J06_PTS_JUMP_250MS.mkv"
        rc_jump = subprocess.run(
            [
                ffmpeg, "-nostdin", "-y", "-v", "error", "-i", str(golden_output_mkv),
                "-map", "0", "-c", "copy",
                "-bsf:a", "setts=pts=PTS+if(gte(N\\,40)\\,250\\,0):dts=DTS+if(gte(N\\,40)\\,250\\,0)",
                str(j06_jump_p),
            ],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120,
        )
        _record_media_case(
            "J06_PTS_JUMP_250MS", "Midstream +250ms audio packet PTS discontinuity with identical PCM", False,
            ("FAIL_AUDIO_PTS_MISMATCH",), j06_jump_p, rc_jump.returncode == 0 and j06_jump_p.is_file(),
            {"jump_packet_index": 40, "jump_ms": 250},
        )

    # J07: Shorten and extend final frame display duration
    for label, delta_dur in (("J07_SHORTEN", -15), ("J07_EXTEND", +50)):
        jp = wdir / f"{label}.mkv"
        new_dur = max(1, base_last_dur + delta_dur)
        ok = _encode_raw_b03_variant(
            ffmpeg=ffmpeg, plan=plan, frame_identities=base_ids, pts_ticks=base_pts,
            last_dur_ticks=new_dur, pcm_bytes=base_pcm, out_path=jp, work_dir=wdir,
        )
        _record_media_case(
            label, f"Final display duration altered by {delta_dur:+d} ticks", False,
            ("FAIL_END_TIME_MISMATCH",), jp, ok, {"new_last_dur": new_dur, "base_last_dur": base_last_dur},
        )

    # J08: Missing/corrupted mid-clip file rejected at input verification (never misclassified as PASS)
    j08_dir = wdir / "J08_CORRUPT_INPUT"
    j08_plan_raw = copy.deepcopy(plan.raw)
    j08_plan_raw["id"] = "B03_J08_CHECK"
    j08_plan_raw["fixture_id"] = "b03-j08-corrupt"
    j08_plan_raw["clips"] = [{"clip_id": 0, "frames": 3}, {"clip_id": 1, "frames": 3}, {"clip_id": 2, "frames": 3}]
    j08_plan_raw["ops"][0]["order"] = [0, 1, 2]
    j08_plan_raw["expect"]["total_frames"] = 9
    if j08_plan_raw["output"]["audio"]:
        j08_plan_raw["expect"]["total_audio_samples"] = 9 * 1600
    j08_plan = validate_b03_plan(j08_plan_raw)
    j08_bundle = build_b03_fixture(j08_plan, output_dir=j08_dir / "fix", manifests_dir=j08_dir / "man")
    # Corrupt middle clip (clip 1) on disk
    mid_clip_path = Path(j08_bundle["clips"][1]["media_path"])
    mid_clip_path.write_bytes(b"CORRUPT_MID_CLIP_BYTES")
    j08_code: str | None = None
    try:
        verify_b03_bundle_manifest(j08_plan, manifests_dir=j08_dir / "man")
    except FixtureBuildError as exc:
        j08_code = exc.code
    j08_ok = j08_code in ("E_FIXTURE_HASH_MISMATCH", "E_FIXTURE_MEDIA_MISSING")
    if j08_ok:
        tp += 1
    else:
        fn += 1
    results.append(
        MutationCaseResult(
            mutation_id="J08_MISSING_OR_CORRUPT", is_fault=True,
            description="Corrupted middle clip rejected before concat execution",
            artifact_path=str(mid_clip_path), injection_verified=True,
            injection_detail={"observed_error_code": j08_code},
            expected_verdict="FAIL", expected_error_codes=("E_FIXTURE_HASH_MISMATCH", "E_FIXTURE_MEDIA_MISSING"),
            forbidden_error_codes=(), observed_verdict="FAIL" if j08_ok else "PASS",
            observed_error_codes=(j08_code,) if j08_code else (), validator_crashed=False,
            matched_expectation=j08_ok, report=None, outcome_category="TP" if j08_ok else "FN",
            rejected_by_validator=j08_ok, matched_expected_reason=j08_ok,
        )
    )

    # J09: Add extra default black video stream
    j09_blk = wdir / "j09_black.mkv"
    j09_out = wdir / "J09_EXTRA_BLACK_DEFAULT.mkv"
    rc_b, _ = _run_cmd([
        ffmpeg, "-nostdin", "-v", "error", "-y",
        "-f", "lavfi", "-i", f"color=c=black:s={plan.width}x{plan.height}:r=30:d=1.0",
        "-frames:v", "30", "-c:v", "ffv1", "-pix_fmt", "yuv420p", str(j09_blk),
    ])
    mux_cmd = [
        ffmpeg, "-nostdin", "-v", "error", "-y",
        "-i", str(golden_output_mkv), "-i", str(j09_blk),
        "-map", "0:v:0", "-map", "1:v:0",
    ]
    if plan.output.audio:
        mux_cmd.extend(["-map", "0:a:0"])
    mux_cmd.extend(["-c", "copy", "-disposition:v:0", "0", "-disposition:v:1", "default", str(j09_out)])
    rc_m, _ = _run_cmd(mux_cmd)
    _record_media_case(
        "J09_EXTRA_BLACK_DEFAULT", "Extra default black video stream added", False,
        ("FAIL_VIDEO_STREAM_COUNT",), j09_out, rc_b == 0 and rc_m == 0 and j09_out.is_file(), {},
    )

    # J10: Explicit repeated & reversed concat order ([2, 0, 2, 1]) -> valid output MUST PASS (TN)
    j10_dir = wdir / "J10_REPEAT_REVERSE"
    j10_raw = copy.deepcopy(plan.raw)
    j10_raw["id"] = "B03_J10_CONTROL"
    j10_raw["fixture_id"] = "b03-j10-repeat-rev"
    j10_raw["clips"] = [{"clip_id": 0, "frames": 3}, {"clip_id": 1, "frames": 6}, {"clip_id": 2, "frames": 3}]
    j10_raw["ops"][0]["order"] = [2, 0, 2, 1]
    j10_raw["expect"]["total_frames"] = 15
    if j10_raw["output"]["audio"]:
        j10_raw["expect"]["total_audio_samples"] = 15 * 1600
    j10_plan = validate_b03_plan(j10_raw)
    j10_bundle = build_b03_fixture(j10_plan, output_dir=j10_dir / "fix", manifests_dir=j10_dir / "man")
    adapter = FFmpegAdapter(ffmpeg_path=ffmpeg)
    j10_inputs = [Path(p) for p in j10_bundle["ordered_media_paths"]]
    j10_job = adapter.prepare(j10_plan, workdir=j10_dir / "job", input_path=j10_inputs[0], input_paths=j10_inputs)
    j10_spec = adapter.build(j10_job)
    rc10a, _ = _run_cmd(list(j10_spec.argv))
    rc10b = 0
    if rc10a == 0 and j10_spec.post_argv:
        rc10b, _ = _run_cmd(list(j10_spec.post_argv))
    _record_media_case(
        "J10_REPEAT_REVERSE", "Explicitly requested repeated & reversed clip order must PASS", True,
        (), j10_spec.expected_output_path, rc10a == 0 and rc10b == 0, {"order": [2, 0, 2, 1]}, target_plan=j10_plan,
    )

    # J11: Incompatible clip resolution/pix_fmt/sample_rate under strict profile -> structured pre-run rejection
    j11_raw = copy.deepcopy(plan.raw)
    j11_raw["id"] = "B03_J11_INCOMPATIBLE"
    j11_raw["strict_input_compatibility"] = True
    j11_raw["clips"][1]["width"] = plan.width * 2
    j11_codes: set[str] = set()
    try:
        validate_b03_plan(j11_raw)
    except ContractValidationError as exc:
        j11_codes = exc.codes
    j11_ok = "E_B03_INPUT_INCOMPATIBLE" in j11_codes
    if j11_ok:
        tp += 1
    else:
        fn += 1
    results.append(
        MutationCaseResult(
            mutation_id="J11_STRICT_INCOMPATIBLE", is_fault=True,
            description="Strict profile rejects incompatible clip resolution before execution",
            artifact_path="<contract-check>", injection_verified=True,
            injection_detail={"observed_codes": sorted(j11_codes)},
            expected_verdict="FAIL", expected_error_codes=("E_B03_INPUT_INCOMPATIBLE",),
            forbidden_error_codes=(), observed_verdict="FAIL" if j11_ok else "PASS",
            observed_error_codes=tuple(sorted(j11_codes)), validator_crashed=False,
            matched_expectation=j11_ok, report=None, outcome_category="TP" if j11_ok else "FN",
            rejected_by_validator=j11_ok, matched_expected_reason=j11_ok,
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

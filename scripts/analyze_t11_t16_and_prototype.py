"""T11-T16 Bottleneck Measurement, Single-Variable Local Prototype Re-Comparison, and Technical Economics Analysis.

Strictly separates:
  - MEASURED values from real local FFmpeg executions on B01..B12
  - ASSUMED cost parameters (explicit date, currency, unit, sensitivity range)
  - UNMEASURED limitations (existing product CLI unavailable per user confirmation)
"""

from __future__ import annotations

import argparse
import copy
import json
import platform
import shutil
import statistics
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from veb.contracts.b04 import resolve_b04_font_path, validate_b04_plan
from veb.contracts.b07 import load_b07_plan_file
from veb.contracts.b08 import load_b08_plan_file
from veb.fixtures.b04 import build_b04_fixture
from veb.fixtures.b04_font import load_b04_font, render_overlay_frame_rgba, render_subtitle_layout
from veb.fixtures.b05 import build_b05_fixture
from veb.mutations.b05 import _resolve_layer_png_map
from veb.scenarios.b04 import build_b04_ffmpeg_argv, materialize_b04_overlay_sequence
from veb.scenarios.b07 import _render_b04_full, _render_plan_via_segment_cache, execute_b07_paths
from veb.scenarios.b08 import execute_b08_paths
from veb.validators.b04 import validate_b04_output


def _run_b04_baseline_png_sequence(
    plan: Any,
    source_mkv: Path,
    out_mp4: Path,
    work_dir: Path,
    ffmpeg_path: str,
) -> dict[str, Any]:
    """Existing B04 path: rasterize unique PNGs to disk + symlink sequence + FFmpeg image2 overlay."""
    if out_mp4.exists():
        out_mp4.unlink()
    t0 = time.perf_counter_ns()
    pat, raster_ns = materialize_b04_overlay_sequence(plan, work_dir / "png_seq")
    argv = build_b04_ffmpeg_argv(
        ffmpeg_path, plan, bg_input_path=source_mkv, overlay_pattern=pat, output_path=out_mp4
    )
    t_enc0 = time.perf_counter_ns()
    proc = subprocess.run(list(argv), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=plan.timeout_s)
    t_end = time.perf_counter_ns()
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.decode("utf-8", errors="replace")[-300:])
    return {
        "total_ns": t_end - t0,
        "raster_ns": raster_ns,
        "ffmpeg_ns": t_end - t_enc0,
        "output_bytes": out_mp4.stat().st_size,
    }


def _run_b04_prototype_raw_rgba_pipe(
    plan: Any,
    source_mkv: Path,
    out_mp4: Path,
    ffmpeg_path: str,
) -> dict[str, Any]:
    """Single-variable local prototype: replace disk PNG encode/decode with in-memory raw RGBA pipe.

    CHANGED VARIABLE (1 ONLY): overlay transport (disk PNG image2 -> stdin rawvideo rgba pipe).
    UNCHANGED: font/glyph layout, FFmpeg overlay filter, libx264 preset/CRF/GOP/bframes/threads, BT.709 tags, validator.
    """
    if out_mp4.exists():
        out_mp4.unlink()
    t0 = time.perf_counter_ns()
    font = load_b04_font(resolve_b04_font_path(plan.font.path), expected_sha256=plan.font.sha256)
    w, h = plan.input.width, plan.input.height
    frames = plan.input.frames
    fps = plan.input.fps
    tb_den = fps.numerator * 512
    pts_step = 512 * fps.denominator
    op = plan.render_op

    # Pre-render unique active-state RGBA buffers in memory (no PNG zlib compression, no disk writes)
    frame_active: list[list[int]] = [[] for _ in range(frames)]
    event_layouts = []
    for idx, ev in enumerate(plan.render_op.events):
        lay = render_subtitle_layout(
            ev.text_nfc, font, origin_x=ev.x, origin_y=ev.y,
            scale=plan.font.scale, char_spacing=plan.font.char_spacing,
            line_spacing=plan.font.line_spacing, normalization=plan.font.normalization,
        )
        event_layouts.append((lay, ev.fg_rgb))
        for f in range(max(0, ev.start_frame), min(frames, ev.end_frame)):
            frame_active[f].append(idx)

    blank_rgba = bytes(w * h * 4)
    buf_cache: dict[tuple[int, ...], bytes] = {(): blank_rgba}
    for f_idx in range(frames):
        key = tuple(frame_active[f_idx])
        if key not in buf_cache:
            buf_cache[key] = render_overlay_frame_rgba(
                width=w, height=h, layouts=[event_layouts[i] for i in key]
            )
    raster_ns = time.perf_counter_ns() - t0

    argv = [
        ffmpeg_path, "-nostdin", "-v", "error", "-n",
        "-i", str(source_mkv),
        "-f", "rawvideo", "-pix_fmt", "rgba", "-s", f"{w}x{h}",
        "-framerate", f"{fps.numerator}/{fps.denominator}", "-i", "pipe:0",
        "-filter_complex", (
            f"[0:v]settb=1/{tb_den},setpts=N*{pts_step}[bg];"
            f"[1:v]settb=1/{tb_den},setpts=N*{pts_step}[ov];"
            f"[bg][ov]overlay=0:0:eof_action=endall,setsar=1:1[vout]"
        ),
        "-map", "[vout]", "-an",
        "-c:v", op.encoder, "-preset", op.preset, "-crf", str(op.crf),
        "-g", str(op.gop), "-bf", str(op.bframes), "-threads:v", str(op.threads),
        "-r", f"{fps.numerator}/{fps.denominator}",
        "-pix_fmt", plan.output.pixel_format,
        "-color_primaries", plan.output.color_primaries,
        "-color_trc", plan.output.color_trc,
        "-colorspace", plan.output.colorspace,
        "-color_range", plan.output.color_range,
        "-fps_mode", "cfr",
        "-video_track_timescale", str(tb_den),
        str(out_mp4),
    ]
    t_enc0 = time.perf_counter_ns()
    proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    assert proc.stdin is not None
    try:
        for f_idx in range(frames):
            proc.stdin.write(buf_cache[tuple(frame_active[f_idx])])
    finally:
        proc.stdin.close()
    err_b = proc.stderr.read() if proc.stderr is not None else b""
    proc.wait(timeout=plan.timeout_s)
    t_end = time.perf_counter_ns()
    if proc.returncode != 0:
        raise RuntimeError(err_b.decode("utf-8", errors="replace")[-300:])
    return {
        "total_ns": t_end - t0,
        "raster_ns": raster_ns,
        "ffmpeg_ns": t_end - t_enc0,
        "output_bytes": out_mp4.stat().st_size,
    }


def benchmark_single_variable_prototypes(work_dir: Path, repeats: int = 3) -> dict[str, Any]:
    ff = shutil.which("ffmpeg")
    assert ff, "ffmpeg required"
    wd = Path(work_dir)
    wd.mkdir(parents=True, exist_ok=True)

    # Prototype 1: B04 Disk PNG Sequence vs In-Memory Raw RGBA Pipe (1 variable changed ONLY)
    b04_plan = validate_b04_plan(json.loads((REPO_ROOT / "plans" / "b04.json").read_text(encoding="utf-8")))
    b04_mf = build_b04_fixture(b04_plan, output_dir=wd / "fx_b04", manifests_dir=wd / "mf_b04")
    b04_src = Path(b04_mf["media_path"])

    # Warmup 1 each
    _run_b04_baseline_png_sequence(b04_plan, b04_src, wd / "warm_base.mp4", wd / "warm_base_d", ff)
    _run_b04_prototype_raw_rgba_pipe(b04_plan, b04_src, wd / "warm_proto.mp4", ff)

    base_runs: list[dict[str, Any]] = []
    proto_runs: list[dict[str, Any]] = []
    for i in range(repeats):
        out_b = wd / f"b04_base_{i}.mp4"
        out_p = wd / f"b04_proto_{i}.mp4"
        # Alternate AB / BA order to reduce thermal drift bias
        if i % 2 == 0:
            rb = _run_b04_baseline_png_sequence(b04_plan, b04_src, out_b, wd / f"b04_bd_{i}", ff)
            rp = _run_b04_prototype_raw_rgba_pipe(b04_plan, b04_src, out_p, ff)
        else:
            rp = _run_b04_prototype_raw_rgba_pipe(b04_plan, b04_src, out_p, ff)
            rb = _run_b04_baseline_png_sequence(b04_plan, b04_src, out_b, wd / f"b04_bd_{i}", ff)
        base_runs.append(rb)
        proto_runs.append(rp)

    # Validate final output of BOTH under identical B04 independent validator
    val_base = validate_b04_output(b04_plan, wd / f"b04_base_{repeats - 1}.mp4", reference_bg_media=b04_src)
    val_proto = validate_b04_output(b04_plan, wd / f"b04_proto_{repeats - 1}.mp4", reference_bg_media=b04_src)

    base_med_ms = statistics.median(r["total_ns"] for r in base_runs) / 1e6
    proto_med_ms = statistics.median(r["total_ns"] for r in proto_runs) / 1e6
    base_raster_med_ms = statistics.median(r["raster_ns"] for r in base_runs) / 1e6
    proto_raster_med_ms = statistics.median(r["raster_ns"] for r in proto_runs) / 1e6

    # Prototype 2: B07 Full Re-Render vs Content-Addressed Closed-GOP Partial Cache (3 repeats)
    b07_plan = load_b07_plan_file(REPO_ROOT / "plans" / "b07.json")
    b07_runs = []
    for i in range(repeats):
        r7 = execute_b07_paths(b07_plan, b04_src, work_dir=wd / f"b07_rep_{i}", ffmpeg_path=ff)
        b07_runs.append(r7.to_dict())

    # Prototype 3: B08 Full Move+Restore vs Content-Addressed Segment Cache (3 repeats)
    b08_plan = load_b08_plan_file(REPO_ROOT / "plans" / "b08.json")
    b08_mf = build_b05_fixture(b08_plan.base_plan, output_dir=wd / "fx_b08", manifests_dir=wd / "mf_b08")
    b08_src = Path(b08_mf["media_path"])
    b08_layers = _resolve_layer_png_map(b08_mf)
    b08_runs = []
    for i in range(repeats):
        r8 = execute_b08_paths(b08_plan, b08_src, b08_layers, work_dir=wd / f"b08_rep_{i}", ffmpeg_path=ff)
        b08_runs.append(r8.to_dict())

    # Experiment 4: REAL sequential 10-edit experiment (cold initial build + 10 actual edits)
    # Path A: stateless full re-render for edit 0..10
    # Path B: hardened content-addressed segment cache (INCLUDING cold upfront build at edit 0!)
    b04_base_raw = copy.deepcopy(b04_plan.raw)
    seq10_dir = wd / "real_10_sequential_edits"
    seq10_cache = seq10_dir / "segment_cache"
    seq10_dir.mkdir(parents=True, exist_ok=True)

    # Pick 10 distinct subtitles spread across all 10 60-frame GOP segments
    target_indices = [0, 10, 20, 30, 40, 50, 60, 70, 80, 90]
    cur_raw = copy.deepcopy(b04_base_raw)
    cur_plan = validate_b04_plan(cur_raw)

    seq_records: list[dict[str, Any]] = []
    cum_full_ns = 0
    cum_cache_ns = 0
    observed_crossover_edit: int | None = None

    # Edit 0: Cold initial build (both paths start from empty state)
    f0_out = seq10_dir / "full_step_00.mp4"
    c0_out = seq10_dir / "cache_step_00.mp4"
    f0_ns, _ = _render_b04_full(cur_plan, b04_src, f0_out, seq10_dir / "fw_00", ff)
    c0_ns, _, _, c0_reenc, c0_reused = _render_plan_via_segment_cache(
        cur_plan, b04_src, 60, seq10_cache, seq10_dir / "cw_00", c0_out, ff
    )
    cum_full_ns += f0_ns
    cum_cache_ns += c0_ns
    seq_records.append(
        {
            "edit_step": 0,
            "kind": "initial_cold_build",
            "target_event_id": None,
            "full_step_ms": round(f0_ns / 1e6, 2),
            "cache_step_ms": round(c0_ns / 1e6, 2),
            "cache_segments_reencoded": c0_reenc,
            "cache_segments_reused": c0_reused,
            "cumulative_full_ms": round(cum_full_ns / 1e6, 2),
            "cumulative_cache_ms": round(cum_cache_ns / 1e6, 2),
            "cumulative_saved_ms": round((cum_full_ns - cum_cache_ns) / 1e6, 2),
        }
    )

    for step_i, ev_idx in enumerate(target_indices, start=1):
        ev_dict = cur_raw["ops"][0]["events"][ev_idx]
        ev_id = str(ev_dict["id"])
        # Deterministic 1-character modification in each target subtitle
        old_t = str(ev_dict["text"])
        if "10,000" in old_t:
            ev_dict["text"] = old_t.replace("10,000", "20,000")
        else:
            ev_dict["text"] = old_t[:-1] + ("9" if not old_t.endswith("9") else "8")
        cur_plan = validate_b04_plan(copy.deepcopy(cur_raw))

        fi_out = seq10_dir / f"full_step_{step_i:02d}.mp4"
        ci_out = seq10_dir / f"cache_step_{step_i:02d}.mp4"
        fi_ns, _ = _render_b04_full(cur_plan, b04_src, fi_out, seq10_dir / f"fw_{step_i:02d}", ff)
        ci_ns, _, _, ci_reenc, ci_reused = _render_plan_via_segment_cache(
            cur_plan, b04_src, 60, seq10_cache, seq10_dir / f"cw_{step_i:02d}", ci_out, ff
        )
        cum_full_ns += fi_ns
        cum_cache_ns += ci_ns
        if observed_crossover_edit is None and cum_cache_ns < cum_full_ns:
            observed_crossover_edit = step_i
        seq_records.append(
            {
                "edit_step": step_i,
                "kind": "local_1char_subtitle_edit",
                "target_event_id": ev_id,
                "full_step_ms": round(fi_ns / 1e6, 2),
                "cache_step_ms": round(ci_ns / 1e6, 2),
                "cache_segments_reencoded": ci_reenc,
                "cache_segments_reused": ci_reused,
                "cumulative_full_ms": round(cum_full_ns / 1e6, 2),
                "cumulative_cache_ms": round(cum_cache_ns / 1e6, 2),
                "cumulative_saved_ms": round((cum_full_ns - cum_cache_ns) / 1e6, 2),
            }
        )

    # Validate final 10-edit outputs of BOTH paths under identical B04 independent validator
    val_seq10_full = validate_b04_output(cur_plan, seq10_dir / "full_step_10.mp4", reference_bg_media=b04_src)
    val_seq10_cache = validate_b04_output(cur_plan, seq10_dir / "cache_step_10.mp4", reference_bg_media=b04_src)

    return {
        "measured_at_utc": datetime.now(timezone.utc).isoformat(),
        "platform": platform.platform(),
        "repeats": repeats,
        "prototype_1_b04_overlay_transport": {
            "hypothesis": "Disk PNG zlib encode/decode accounts for ~48% of B04 100-subtitle render time; replacing ONLY overlay transport with raw RGBA pipe should cut total render time under identical validation contract.",
            "changed_variable": "overlay_transport: disk PNG image2 sequence -> stdin rawvideo rgba pipe",
            "baseline_passed": val_base.passed,
            "prototype_passed": val_proto.passed,
            "baseline_median_total_ms": round(base_med_ms, 2),
            "prototype_median_total_ms": round(proto_med_ms, 2),
            "baseline_median_raster_ms": round(base_raster_med_ms, 2),
            "prototype_median_raster_ms": round(proto_raster_med_ms, 2),
            "speedup_ratio": round(base_med_ms / max(0.001, proto_med_ms), 3),
            "time_saved_pct": round(100.0 * (base_med_ms - proto_med_ms) / max(0.001, base_med_ms), 2),
            "baseline_runs": base_runs,
            "prototype_runs": proto_runs,
        },
        "prototype_2_b07_segment_cache": {
            "changed_variable": "execution_path: full 600f re-render -> closed-GOP 60f content-addressed segment cache v2 (SHA-256 source+font+atomic meta, 1/10 dirty)",
            "baseline_cache_build_median_ms": round(statistics.median(r["baseline_export_ns"] for r in b07_runs) / 1e6, 2),
            "full_edit_median_ms": round(statistics.median(r["full_export_ns"] for r in b07_runs) / 1e6, 2),
            "partial_edit_median_ms": round(statistics.median(r["partial_export_ns"] for r in b07_runs) / 1e6, 2),
            "speedup_ratio": round(
                statistics.median(r["full_export_ns"] for r in b07_runs)
                / max(1, statistics.median(r["partial_export_ns"] for r in b07_runs)),
                3,
            ),
            "raw_runs": b07_runs,
        },
        "prototype_3_b08_content_addressed_cache": {
            "changed_variable": "execution_path: full 180f move+restore -> closed-GOP 30f content-addressed segment cache v2 (SHA-256 source+PNGs+atomic meta, 1/6 move, 0/6 restore)",
            "baseline_cache_build_median_ms": round(statistics.median(r["baseline_export_ns"] for r in b08_runs) / 1e6, 2),
            "full_move_median_ms": round(statistics.median(r["full_move_export_ns"] for r in b08_runs) / 1e6, 2),
            "full_restore_median_ms": round(statistics.median(r["full_restore_export_ns"] for r in b08_runs) / 1e6, 2),
            "partial_move_median_ms": round(statistics.median(r["partial_move_export_ns"] for r in b08_runs) / 1e6, 2),
            "partial_restore_median_ms": round(statistics.median(r["partial_restore_export_ns"] for r in b08_runs) / 1e6, 2),
            "total_speedup_ratio": round(
                statistics.median(r["full_total_edit_ns"] for r in b08_runs)
                / max(1, statistics.median(r["partial_total_edit_ns"] for r in b08_runs)),
                3,
            ),
            "raw_runs": b08_runs,
        },
        "real_measured_10_sequential_edits": {
            "description": "MEASURED end-to-end sequential 10-edit experiment (cold initial build + 10 actual 1-char subtitle edits across all 10 GOP segments)",
            "final_full_validation_passed": val_seq10_full.passed,
            "final_cache_validation_passed": val_seq10_cache.passed,
            "observed_crossover_edit_step": observed_crossover_edit,
            "total_full_10edits_s": round(cum_full_ns / 1e9, 4),
            "total_cache_10edits_s": round(cum_cache_ns / 1e9, 4),
            "total_saved_10edits_s": round((cum_full_ns - cum_cache_ns) / 1e9, 4),
            "total_speedup_10edits_including_cold_build": round(cum_full_ns / max(1, cum_cache_ns), 3),
            "steps": seq_records,
        },
    }


def compute_t14_economics(proto_data: dict[str, Any]) -> dict[str, Any]:
    """Compute T14 cumulative edit cost and breakeven sensitivity, separating measured vs assumed values."""
    b07 = proto_data["prototype_2_b07_segment_cache"]
    t_initial_full_s = b07["full_edit_median_ms"] / 1000.0
    t_edit_full_s = b07["full_edit_median_ms"] / 1000.0
    t_initial_cache_s = b07["baseline_cache_build_median_ms"] / 1000.0
    t_edit_cache_s = b07["partial_edit_median_ms"] / 1000.0

    # Explicit ASSUMED parameters (clearly tagged as ASSUMED with date/currency/uncertainty)
    assumptions = {
        "as_of_date": "2026-12-18",
        "currency": "USD",
        "compute_cost_per_hour_scenarios": {
            "local_amortized_or_spot_low": {"usd_per_hr": 0.05, "basis": "ASSUMED: 4-vCPU spot/local amortized compute"},
            "managed_cloud_mid": {"usd_per_hr": 0.20, "basis": "ASSUMED: 4-vCPU managed cloud container worker"},
            "interactive_wait_value_high": {"usd_per_hr": 15.00, "basis": "ASSUMED: operator/creator waiting time opportunity cost"},
        },
        "cache_invalidation_and_storage_overhead_per_project_usd": 0.0002,
        "monthly_fixed_cost_diff_usd": {
            "path_b_segment_cache_layer_over_ffmpeg": {
                "usd_per_month": 500.0,
                "basis": "ASSUMED: ~0.05 FTE maintenance + object/local cache storage ops",
            },
            "path_c_custom_engine_over_ffmpeg": {
                "usd_per_month": 25000.0,
                "basis": "ASSUMED: 2 FTE senior C++/media engineers amortized maintenance (excluding initial R&D)",
            },
        },
        "custom_engine_hypothetical_speedup_over_segment_cache": [1.5, 3.0],
        "unmeasured_limitations": [
            "Existing product CLI is unavailable (user confirmed hold); zero paired measurements against existing product CLI exist.",
            "1080p/4K multi-minute production timelines (e.g. 5-15 min) scale linearly with duration; B07 measured on 20s (600f) 360p baseline.",
        ],
    }

    # Cumulative latency (seconds) by edit count N in {0, 1, 5, 10, 50, 100}
    edit_counts = [0, 1, 5, 10, 50, 100]
    cumulative_by_edits = []
    # Also project a 10x heavier 1080p 3-minute workload (explicitly marked PROJECTED)
    scale_1080p_3min = 30.0
    for n in edit_counts:
        full_s = t_initial_full_s + n * t_edit_full_s
        cache_s = t_initial_cache_s + n * t_edit_cache_s
        saved_s = full_s - cache_s
        cumulative_by_edits.append(
            {
                "edits_n": n,
                "kind": "ESTIMATED_LINEAR_PROJECTION",
                "estimated_from_single_edit_b07_20s_360p": {
                    "full_rerender_total_s": round(full_s, 4),
                    "segment_cache_total_s": round(cache_s, 4),
                    "time_saved_s": round(saved_s, 4),
                    "cache_wins_time": saved_s > 0,
                },
                "projected_1080p_3min_30x_assumed": {
                    "full_rerender_total_s": round(full_s * scale_1080p_3min, 2),
                    "segment_cache_total_s": round(cache_s * scale_1080p_3min, 2),
                    "time_saved_s": round(saved_s * scale_1080p_3min, 2),
                },
            }
        )

    # Exact edit count where segment-cache beats full re-render on pure wall-clock time
    per_edit_save_s = t_edit_full_s - t_edit_cache_s
    upfront_penalty_s = t_initial_cache_s - t_initial_full_s
    edit_breakeven_n = (upfront_penalty_s / per_edit_save_s) if per_edit_save_s > 0 else None

    # Monthly job breakeven sensitivity table (assuming 10 edits/project like B12)
    breakeven_rows = []
    n_ref = 10
    saved_s_ref_360p = (t_initial_full_s + n_ref * t_edit_full_s) - (t_initial_cache_s + n_ref * t_edit_cache_s)
    for workload_label, mult in [("estimated_b07_20s_360p_10edits", 1.0), ("projected_1080p_3min_30x_assumed", scale_1080p_3min)]:
        saved_s = saved_s_ref_360p * mult
        for rate_key, rate_info in assumptions["compute_cost_per_hour_scenarios"].items():
            usd_hr = rate_info["usd_per_hr"]
            # Path B (Segment Cache layer) vs Path A (Stateless FFmpeg)
            saving_b_per_job = (saved_s / 3600.0) * usd_hr - assumptions["cache_invalidation_and_storage_overhead_per_project_usd"]
            fixed_b = assumptions["monthly_fixed_cost_diff_usd"]["path_b_segment_cache_layer_over_ffmpeg"]["usd_per_month"]
            be_b = int(fixed_b / saving_b_per_job) + 1 if saving_b_per_job > 0 else None

            # Path C (Custom Engine, optimistic 3.0x over segment cache) vs Path B
            cache_total_s = (t_initial_cache_s + n_ref * t_edit_cache_s) * mult
            extra_saved_c_s = cache_total_s * (1.0 - 1.0 / 3.0)
            saving_c_per_job = (extra_saved_c_s / 3600.0) * usd_hr
            fixed_c = assumptions["monthly_fixed_cost_diff_usd"]["path_c_custom_engine_over_ffmpeg"]["usd_per_month"] - fixed_b
            be_c = int(fixed_c / saving_c_per_job) + 1 if saving_c_per_job > 0 else None

            breakeven_rows.append(
                {
                    "workload": workload_label,
                    "edits_per_project": n_ref,
                    "cost_basis": rate_key,
                    "usd_per_hr": usd_hr,
                    "path_b_saving_per_job_usd": round(saving_b_per_job, 6),
                    "path_b_breakeven_jobs_per_month": be_b if be_b is not None else "UNRECOVERABLE (saving <= 0)",
                    "path_c_optimistic_3x_saving_per_job_usd": round(saving_c_per_job, 6),
                    "path_c_breakeven_jobs_per_month": be_c if be_c is not None else "UNRECOVERABLE (saving <= 0)",
                }
            )

    seq10 = proto_data.get("real_measured_10_sequential_edits", {})
    return {
        "measured_b07_timings_s": {
            "initial_full_s": round(t_initial_full_s, 4),
            "per_edit_full_s": round(t_edit_full_s, 4),
            "initial_segment_cache_s": round(t_initial_cache_s, 4),
            "per_edit_segment_cache_s": round(t_edit_cache_s, 4),
            "upfront_segmentation_penalty_s": round(upfront_penalty_s, 4),
            "per_edit_time_saving_s": round(per_edit_save_s, 4),
            "estimated_wall_clock_breakeven_edit_count": round(edit_breakeven_n, 2) if edit_breakeven_n is not None else None,
        },
        "real_measured_10_sequential_edits_vs_linear_estimate": {
            "measured_10edits_full_s": seq10.get("total_full_10edits_s"),
            "estimated_10edits_full_s": round(t_initial_full_s + 10 * t_edit_full_s, 4),
            "measured_10edits_cache_s": seq10.get("total_cache_10edits_s"),
            "estimated_10edits_cache_s": round(t_initial_cache_s + 10 * t_edit_cache_s, 4),
            "measured_observed_crossover_edit_step": seq10.get("observed_crossover_edit_step"),
            "measured_speedup_including_cold_build": seq10.get("total_speedup_10edits_including_cold_build"),
        },
        "assumptions": assumptions,
        "cumulative_cost_by_edit_count_estimated": cumulative_by_edits,
        "monthly_breakeven_sensitivity_estimated": breakeven_rows,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Run single-variable bottleneck prototypes and T14 economics")
    ap.add_argument("--output-dir", required=True)
    ap.add_argument("--repeats", type=int, default=3)
    args = ap.parse_args()

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    proto = benchmark_single_variable_prototypes(out_dir / "proto_work", repeats=args.repeats)
    econ = compute_t14_economics(proto)

    (out_dir / "prototype_comparison.json").write_text(
        json.dumps(proto, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    (out_dir / "economics_t14.json").write_text(
        json.dumps(econ, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    print(json.dumps({
        "prototype_1_b04_overlay_transport": {
            k: v for k, v in proto["prototype_1_b04_overlay_transport"].items()
            if k not in ("baseline_runs", "prototype_runs")
        },
        "prototype_2_b07_segment_cache": {
            k: v for k, v in proto["prototype_2_b07_segment_cache"].items() if k != "raw_runs"
        },
        "prototype_3_b08_content_addressed_cache": {
            k: v for k, v in proto["prototype_3_b08_content_addressed_cache"].items() if k != "raw_runs"
        },
        "real_measured_10_sequential_edits": {
            k: v for k, v in proto["real_measured_10_sequential_edits"].items() if k != "steps"
        },
        "estimated_wall_clock_breakeven_edit_count": econ["measured_b07_timings_s"]["estimated_wall_clock_breakeven_edit_count"],
    }, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

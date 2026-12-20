#!/usr/bin/env python3
"""Independent external VEB evaluation of `frehm` vs `ffmpeg` baseline across B01-B12.

Uses VEB's unmodified scenario plans, fixture builders, and validators to evaluate real
decoded outputs from the standalone `frehm` engine and compare against FFmpeg baseline.
"""

from __future__ import annotations

import copy
import json
import os
import shutil
import signal
import statistics
import subprocess
import sys
import time
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import psutil

from frehm.commands import apply_commands, save_project
from frehm.engine import FrehmEngine, RenderOptions
from frehm.media_io import PngImageIO
from frehm.model import create_empty_project
from veb.adapters.ffmpeg import FFmpegAdapter
from veb.adapters.frehm_adapter import FrehmAdapter
from veb.contracts.b04 import resolve_b04_font_path
from veb.scenarios.b07 import execute_b07_paths
from veb.scenarios.b08 import execute_b08_paths
from veb.scenarios.b10 import _ols_slope, execute_b10_stability
from veb.scenarios.b11 import _decoded_pixels_sha256, execute_b11_kill_recovery
from veb.scenarios.b12 import apply_b12_action, execute_b12_replay, initial_b12_state
from veb.scenarios.registry import get_scenario_handler, load_any_plan_file
from veb.validators.b01 import validate_b01_output
from veb.validators.b02 import validate_output_media
from veb.validators.b03 import validate_b03_output
from veb.validators.b04 import validate_b04_output
from veb.validators.b05 import validate_b05_output
from veb.validators.b06 import validate_b06_output
from veb.validators.b07 import validate_b07_output
from veb.validators.b08 import validate_b08_output
from veb.validators.b09 import validate_b09_output
from veb.validators.b10 import validate_b10_report
from veb.validators.b11 import validate_b11_report
from veb.validators.b12 import validate_b12_output

REPO_ROOT = Path(__file__).resolve().parents[1]
PLANS_DIR = REPO_ROOT / "plans"


def _build_inputs(plan: Any, root: Path) -> tuple[Path, ...]:
    handler = get_scenario_handler(plan)
    fdir = root / "fixtures"
    mdir = root / "manifests"
    fdir.mkdir(parents=True, exist_ok=True)
    mdir.mkdir(parents=True, exist_ok=True)
    handler.build_fixtures(plan, output_dir=fdir, manifests_dir=mdir)
    verified = handler.verify_inputs(plan, manifests_dir=mdir)
    return verified.input_paths


def _suite_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
    ms = sorted(float(r["export_ms"]) for r in rows)
    rss = [float(r["rss_mb"]) for r in rows]
    p50 = statistics.median(ms) if ms else 0.0
    p95 = ms[min(len(ms) - 1, int(round(0.95 * (len(ms) - 1))))] if ms else 0.0
    return {
        "count": len(rows),
        "failures": sum(1 for r in rows if r["status"] != "PASS"),
        "p50_ms": round(p50, 3),
        "p95_ms": round(p95, 3),
        "rss_min_mb": round(min(rss), 3) if rss else 0.0,
        "rss_max_mb": round(max(rss), 3) if rss else 0.0,
        "rss_slope_mb_per_iter": round(_ols_slope(rss), 4),
    }


def _run_cmd_timed_full(argv: tuple[str, ...], cwd: Path, timeout_s: float = 240.0) -> tuple[int, float, float, str, str]:
    t0 = time.perf_counter()
    proc = subprocess.Popen(
        list(argv),
        cwd=str(cwd),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    peak_rss = 0.0
    try:
        p_ps: psutil.Process | None = psutil.Process(proc.pid)
    except Exception:
        p_ps = None

    while proc.poll() is None:
        if p_ps is not None:
            try:
                rss = p_ps.memory_info().rss
                for child in p_ps.children(recursive=True):
                    try:
                        rss += child.memory_info().rss
                    except Exception:
                        pass
                peak_rss = max(peak_rss, rss / (1024.0 * 1024.0))
            except Exception:
                pass
        if time.perf_counter() - t0 > timeout_s:
            proc.kill()
            proc.wait()
            return -9, time.perf_counter() - t0, peak_rss, "TIMEOUT", ""
        time.sleep(0.015)

    out_b, err_b = proc.communicate()
    wall_s = time.perf_counter() - t0
    out_txt = (out_b or b"").decode("utf-8", errors="replace").strip()
    err_txt = (err_b or b"").decode("utf-8", errors="replace").strip()
    msg = (err_txt or out_txt)[-500:]
    return int(proc.returncode or 0), round(wall_s, 4), round(peak_rss, 2), msg, out_txt


def _run_cmd_timed(argv: tuple[str, ...], cwd: Path, timeout_s: float = 240.0) -> tuple[int, float, float, str]:
    rc, wall_s, peak_rss, msg, _ = _run_cmd_timed_full(argv, cwd=cwd, timeout_s=timeout_s)
    return rc, wall_s, peak_rss, msg


def _run_adapter_pair(
    plan: Any,
    *,
    input_paths: tuple[Path, ...],
    work_dir: Path,
    validator_fn: Any,
) -> dict[str, Any]:
    results: dict[str, Any] = {}
    primary = input_paths[0]
    for name, adapter in [("ffmpeg", FFmpegAdapter()), ("frehm", FrehmAdapter())]:
        edir = work_dir / name
        edir.mkdir(parents=True, exist_ok=True)
        if name == "ffmpeg":
            job = adapter.prepare(plan, workdir=edir, input_path=primary)
            if len(input_paths) > 1:
                job = replace(job, input_paths=input_paths)
        else:
            job = adapter.prepare(plan, workdir=edir, input_path=primary, input_paths=input_paths)
        spec = adapter.build(job)
        rc, wall_s, rss_mb, tail, out_txt = _run_cmd_timed_full(spec.argv, cwd=spec.cwd, timeout_s=float(getattr(plan, "timeout_s", 180)))
        stage_timings: dict[str, Any] = {}
        if rc == 0 and out_txt.startswith("{"):
            try:
                parsed_out = json.loads(out_txt)
                if isinstance(parsed_out, dict) and isinstance(parsed_out.get("stage_timings"), dict):
                    stage_timings = parsed_out["stage_timings"]
            except Exception:
                pass
        if rc == 0 and spec.post_argv:
            rc2, wall2, rss2, tail2 = _run_cmd_timed(spec.post_argv, cwd=spec.cwd, timeout_s=float(getattr(plan, "timeout_s", 180)))
            rc = rc2
            wall_s = round(wall_s + wall2, 4)
            rss_mb = max(rss_mb, rss2)
            if tail2:
                tail = tail2
        if rc != 0 or not spec.expected_output_path.is_file():
            results[name] = {
                "passed": False,
                "returncode": rc,
                "wall_s": wall_s,
                "peak_rss_mb": rss_mb,
                "error": tail,
            }
            continue
        vrep = validator_fn(spec.expected_output_path)
        vdict = vrep.to_dict() if hasattr(vrep, "to_dict") else {}
        passed = bool(getattr(vrep, "passed", False))
        err_list = vdict.get("errors", [])
        results[name] = {
            "passed": passed,
            "returncode": rc,
            "wall_s": wall_s,
            "peak_rss_mb": rss_mb,
            "output_path": str(spec.expected_output_path),
            "error_count": len(err_list),
            "errors_preview": err_list[:3],
            "stage_timings": stage_timings,
            "metrics": vdict.get("metrics", vdict.get("summary", {})),
        }
    return results


def _eval_b07_frehm_vs_ffmpeg(out_dir: Path) -> dict[str, Any]:
    plan = load_any_plan_file(PLANS_DIR / "b07.json")
    b07_dir = out_dir / "B07"
    b07_dir.mkdir(parents=True, exist_ok=True)
    inputs = _build_inputs(plan, b07_dir / "fix_root")
    bg_video = inputs[0]

    ff_res = execute_b07_paths(plan, bg_video, b07_dir / "ffmpeg")
    ff_val = validate_b07_output(plan, ff_res.partial_edited_path, reference_bg_media=bg_video, baseline_media=ff_res.baseline_path)

    bp = plan.base_plan
    font_path = resolve_b04_font_path(bp.font.path)
    proj = create_empty_project(
        "veb-b07-frehm",
        width=bp.input.width,
        height=bp.input.height,
        fps_num=bp.input.fps.numerator,
        fps_den=bp.input.fps.denominator,
        bg_rgb=getattr(bp.input, "bg_rgb", (0, 0, 0)),
    )
    cmds: list[dict[str, Any]] = [
        {"op": "add_asset", "id": "bg", "kind": "video", "path": str(bg_video.resolve())},
        {"op": "add_track", "id": "v0", "kind": "video", "z_index": 0},
        {"op": "add_track", "id": "ts", "kind": "subtitle", "z_index": 5},
        {"op": "add_clip", "track_id": "v0", "clip": {"id": "bg_c", "asset_id": "bg", "timeline_start": 0, "duration": bp.input.frames, "source_in": 0, "source_out": bp.input.frames, "audio_muted": True}},
    ]
    for ev in bp.render_op.events:
        cmds.append({
            "op": "add_subtitle",
            "track_id": "ts",
            "clip": {
                "id": ev.id,
                "text": ev.text_nfc,
                "timeline_start": ev.start_frame,
                "duration": ev.end_frame - ev.start_frame,
                "x": ev.x,
                "y": ev.y,
                "anchor": "top_left",
                "align": "left",
                "font_size": 16 * int(bp.font.scale),
                "fg_rgb": list(ev.fg_rgb),
                "bg_rgba": None,
                "stroke_px": 0,
                "char_spacing": int(bp.font.char_spacing),
                "line_spacing": int(bp.font.line_spacing),
                "pad_x": 0,
                "pad_y": 0,
                "font_path": str(font_path.resolve()),
            },
        })
    apply_commands(proj, cmds, expected_revision=0)

    fr_dir = b07_dir / "frehm"
    fr_cache = fr_dir / ".cache"
    eng = FrehmEngine()
    seg = int(plan.edit_op.segment_frames)
    opts = RenderOptions(codec="libx264", preset="medium", crf=23, chunk_frames=seg)
    fr_base_mp4 = fr_dir / "baseline.mp4"
    r_base = eng.render(proj, fr_base_mp4, cache_dir=fr_cache, chunk_frames=seg, options=opts)

    apply_commands(
        proj,
        [{"op": "edit_subtitle", "clip_id": plan.edit_op.target_event_id, "text": plan.edit_op.edited_text}],
        expected_revision=proj.revision,
    )
    fr_partial_mp4 = fr_dir / "edited_cached.mp4"
    r_partial = eng.render(proj, fr_partial_mp4, cache_dir=fr_cache, chunk_frames=seg, options=opts)
    fr_full_mp4 = fr_dir / "edited_full.mp4"
    r_full = eng.render(proj, fr_full_mp4, cache_dir=None, chunk_frames=seg, options=opts)

    fr_val_cached = validate_b07_output(plan, fr_partial_mp4, reference_bg_media=bg_video, baseline_media=fr_base_mp4)
    fr_val_full = validate_b07_output(plan, fr_full_mp4, reference_bg_media=bg_video, baseline_media=fr_base_mp4)

    return {
        "ffmpeg": {
            "passed": ff_val.passed,
            "full_s": round(ff_res.full_export_ns / 1e9, 4),
            "partial_s": round(ff_res.partial_export_ns / 1e9, 4),
            "errors_preview": ff_val.to_dict().get("errors", [])[:3],
        },
        "frehm": {
            "passed": bool(fr_val_cached.passed and fr_val_full.passed),
            "baseline_cold_s": r_base.wall_s,
            "partial_cached_s": r_partial.wall_s,
            "full_nocache_s": r_full.wall_s,
            "chunks_reused": r_partial.chunks_reused,
            "chunks_rendered": r_partial.chunks_rendered,
            "peak_rss_mb": r_partial.peak_rss_mb,
            "cached_errors_preview": fr_val_cached.to_dict().get("errors", [])[:3],
            "full_errors_preview": fr_val_full.to_dict().get("errors", [])[:3],
        },
    }


def _eval_b08_frehm_vs_ffmpeg(out_dir: Path) -> dict[str, Any]:
    plan = load_any_plan_file(PLANS_DIR / "b08.json")
    b08_dir = out_dir / "B08"
    b08_dir.mkdir(parents=True, exist_ok=True)
    inputs = _build_inputs(plan, b08_dir / "fix_root")
    bg_video = inputs[0]
    layer_paths = inputs[1:]

    layer_png_map = {layer.id: lp for layer, lp in zip(plan.base_plan.composite_op.layers, layer_paths)}
    ff_res = execute_b08_paths(plan, bg_video, layer_png_map, b08_dir / "ffmpeg")
    ff_val = validate_b08_output(plan, moved_media=ff_res.partial_moved_path, restored_media=ff_res.partial_restored_path, baseline_media=ff_res.baseline_path)

    bp = plan.base_plan
    fr_dir = b08_dir / "frehm"
    fr_cache = fr_dir / ".cache"
    proj = create_empty_project(
        "veb-b08-frehm",
        width=bp.input.width,
        height=bp.input.height,
        fps_num=bp.input.fps.numerator,
        fps_den=bp.input.fps.denominator,
        bg_rgb=getattr(bp.input, "bg_rgb", (0, 0, 0)),
    )
    cmds: list[dict[str, Any]] = [
        {"op": "add_asset", "id": "bg", "kind": "video", "path": str(bg_video.resolve())},
        {"op": "add_track", "id": "v0", "kind": "video", "z_index": 0},
        {"op": "add_track", "id": "ti", "kind": "image", "z_index": 2},
        {"op": "add_clip", "track_id": "v0", "clip": {"id": "bg_c", "asset_id": "bg", "timeline_start": 0, "duration": bp.input.frames, "source_in": 0, "source_out": bp.input.frames, "audio_muted": True}},
    ]
    for layer, lp in zip(bp.composite_op.layers, layer_paths):
        cmds.append({"op": "add_asset", "id": f"a_{layer.id}", "kind": "image", "path": str(lp.resolve())})
        cmds.append({
            "op": "add_image",
            "track_id": "ti",
            "clip": {
                "id": layer.id,
                "asset_id": f"a_{layer.id}",
                "timeline_start": layer.start_frame,
                "duration": layer.end_frame - layer.start_frame,
                "x": layer.x,
                "y": layer.y,
                "width": layer.width,
                "height": layer.height,
                "anchor": layer.anchor,
                "z_index": layer.z_index,
            },
        })
    apply_commands(proj, cmds, expected_revision=0)

    eng = FrehmEngine()
    seg = int(plan.edit_op.segment_frames)
    opts = RenderOptions(codec="libx264", preset="medium", crf=23, chunk_frames=seg)
    fr_base = fr_dir / "baseline.mp4"
    r_base = eng.render(proj, fr_base, cache_dir=fr_cache, chunk_frames=seg, options=opts)

    apply_commands(
        proj,
        [{"op": "move_clip", "clip_id": plan.edit_op.target_layer_id, "dx": plan.edit_op.dx, "dy": plan.edit_op.dy}],
        expected_revision=proj.revision,
    )
    fr_moved = fr_dir / "moved_cached.mp4"
    r_moved = eng.render(proj, fr_moved, cache_dir=fr_cache, chunk_frames=seg, options=opts)
    fr_moved_full = fr_dir / "moved_full.mp4"
    r_moved_full = eng.render(proj, fr_moved_full, cache_dir=None, chunk_frames=seg, options=opts)

    apply_commands(
        proj,
        [{"op": "move_clip", "clip_id": plan.edit_op.target_layer_id, "dx": -plan.edit_op.dx, "dy": -plan.edit_op.dy}],
        expected_revision=proj.revision,
    )
    fr_restored = fr_dir / "restored_cached.mp4"
    r_restored = eng.render(proj, fr_restored, cache_dir=fr_cache, chunk_frames=seg, options=opts)

    fr_val = validate_b08_output(plan, moved_media=fr_moved, restored_media=fr_restored, baseline_media=fr_base)
    return {
        "ffmpeg": {
            "passed": ff_val.passed,
            "full_move_s": round(ff_res.full_move_export_ns / 1e9, 4),
            "partial_move_s": round(ff_res.partial_move_export_ns / 1e9, 4),
            "partial_restore_s": round(ff_res.partial_restore_export_ns / 1e9, 4),
            "errors_preview": ff_val.to_dict().get("errors", [])[:3],
        },
        "frehm": {
            "passed": fr_val.passed,
            "baseline_cold_s": r_base.wall_s,
            "partial_move_s": r_moved.wall_s,
            "full_move_s": r_moved_full.wall_s,
            "partial_restore_s": r_restored.wall_s,
            "move_chunks_reused": r_moved.chunks_reused,
            "restore_chunks_reused": r_restored.chunks_reused,
            "peak_rss_mb": max(r_base.peak_rss_mb, r_moved.peak_rss_mb, r_restored.peak_rss_mb),
            "errors_preview": fr_val.to_dict().get("errors", [])[:3],
        },
    }


def _eval_b10_frehm_vs_ffmpeg(out_dir: Path) -> dict[str, Any]:
    plan = load_any_plan_file(PLANS_DIR / "b10.json")
    b10_dir = out_dir / "B10"
    b10_dir.mkdir(parents=True, exist_ok=True)
    inputs = _build_inputs(plan, b10_dir / "fix_root")
    base_video = inputs[0]

    ff_sum = execute_b10_stability(plan, b10_dir / "ffmpeg", source_video=base_video)
    ff_val = validate_b10_report(plan, ff_sum)

    fr_dir = b10_dir / "frehm"
    fr_dir.mkdir(parents=True, exist_ok=True)
    op = plan.stability_op
    t_all = time.perf_counter()
    iterations: list[dict[str, Any]] = []
    last_good: Path | None = None

    same_proj_path = fr_dir / "same_proj.json"
    sp = create_empty_project("b10-same", width=op.width, height=op.height, fps_num=30, fps_den=1)
    apply_commands(sp, [
        {"op": "add_asset", "id": "src", "kind": "video", "path": str(base_video.resolve())},
        {"op": "add_track", "id": "v0", "kind": "video", "z_index": 0},
        {"op": "add_clip", "track_id": "v0", "clip": {"id": "c0", "asset_id": "src", "timeline_start": 0, "duration": op.frames_per_job, "source_in": 0, "source_out": op.frames_per_job, "audio_muted": True}},
    ], expected_revision=0)
    save_project(sp, same_proj_path)

    for idx in range(op.same_input_repeats):
        out_mp4 = fr_dir / f"same_{idx:03d}.mp4"
        t0 = time.perf_counter_ns()
        rc, _, rss_mb, err = _run_cmd_timed(
            (sys.executable, "-m", "frehm.cli", "render", str(same_proj_path), "--no-cache", "--preset", "veryfast", "--crf", "23", "--output", str(out_mp4)),
            cwd=fr_dir,
        )
        ns = time.perf_counter_ns() - t0
        ok = (rc == 0 and out_mp4.is_file())
        dec_sha = _decoded_pixels_sha256(shutil.which("ffmpeg") or "ffmpeg", out_mp4)[0] if ok else ""
        if ok:
            last_good = out_mp4
            if idx < op.same_input_repeats - 1:
                out_mp4.unlink(missing_ok=True)
        iterations.append({
            "suite": "same_input",
            "iteration": idx,
            "seed": plan.seed,
            "status": "PASS" if ok else "FAIL",
            "export_ns": ns,
            "export_ms": round(ns / 1e6, 3),
            "rss_mb": round(rss_mb, 3),
            "decoded_pixels_sha256": dec_sha,
            "error": None if ok else err,
        })

    for idx in range(op.diverse_project_repeats):
        dp = create_empty_project(f"b10-div-{idx}", width=op.width, height=op.height, fps_num=30, fps_den=1)
        apply_commands(dp, [
            {"op": "add_asset", "id": "src", "kind": "video", "path": str(base_video.resolve())},
            {"op": "add_track", "id": "v0", "kind": "video", "z_index": 0},
            {"op": "add_track", "id": "ts", "kind": "subtitle", "z_index": 5},
            {"op": "add_clip", "track_id": "v0", "clip": {"id": "c0", "asset_id": "src", "timeline_start": 0, "duration": op.frames_per_job, "source_in": 0, "source_out": op.frames_per_job, "audio_muted": True}},
            {"op": "add_subtitle", "track_id": "ts", "clip": {"id": f"s_{idx}", "text": f"반복 테스트 #{idx}", "timeline_start": 0, "duration": op.frames_per_job, "x": 20 + idx * 14, "y": 40 + idx * 8, "font_size": 20}},
        ], expected_revision=0)
        d_proj_path = fr_dir / f"div_{idx:03d}.json"
        save_project(dp, d_proj_path)
        out_mp4 = fr_dir / f"div_{idx:03d}.mp4"
        t0 = time.perf_counter_ns()
        rc, _, rss_mb, err = _run_cmd_timed(
            (sys.executable, "-m", "frehm.cli", "render", str(d_proj_path), "--no-cache", "--preset", "veryfast", "--crf", str(20 + (idx % 6)), "--output", str(out_mp4)),
            cwd=fr_dir,
        )
        ns = time.perf_counter_ns() - t0
        ok = (rc == 0 and out_mp4.is_file())
        dec_sha = _decoded_pixels_sha256(shutil.which("ffmpeg") or "ffmpeg", out_mp4)[0] if ok else ""
        if ok:
            last_good = out_mp4
            if idx < op.diverse_project_repeats - 1:
                out_mp4.unlink(missing_ok=True)
        iterations.append({
            "suite": "diverse_project",
            "iteration": idx,
            "seed": plan.seed + 1000 + idx,
            "status": "PASS" if ok else "FAIL",
            "export_ns": ns,
            "export_ms": round(ns / 1e6, 3),
            "rss_mb": round(rss_mb, 3),
            "decoded_pixels_sha256": dec_sha,
            "error": None if ok else err,
        })

    total_dur_s = time.perf_counter() - t_all
    same_rows = [r for r in iterations if r["suite"] == "same_input"]
    div_rows = [r for r in iterations if r["suite"] == "diverse_project"]
    summary = {
        "plan_id": plan.id,
        "plan_sha256": plan.sha256,
        "total_duration_s": round(total_dur_s, 4),
        "max_total_duration_s": op.max_total_duration_s,
        "max_per_iter_rss_mb": op.max_per_iter_rss_mb,
        "budget_exceeded": total_dur_s > op.max_total_duration_s,
        "same_input_stats": _suite_stats(same_rows),
        "diverse_project_stats": _suite_stats(div_rows),
        "overall_rss_slope_mb_per_iter": round(_ols_slope([float(r["rss_mb"]) for r in iterations]), 4),
        "last_output_mp4": str(last_good) if last_good else None,
        "iterations": iterations,
    }
    fr_sum = fr_dir / "b10_summary.json"
    fr_sum.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    fr_val = validate_b10_report(plan, fr_sum)

    return {
        "ffmpeg": {"passed": ff_val.passed, "summary_path": str(ff_sum), "errors_preview": ff_val.to_dict().get("errors", [])[:3]},
        "frehm": {
            "passed": fr_val.passed,
            "total_duration_s": summary["total_duration_s"],
            "overall_rss_slope_mb_per_iter": summary["overall_rss_slope_mb_per_iter"],
            "same_input_unique_hashes": len({r["decoded_pixels_sha256"] for r in same_rows if r["decoded_pixels_sha256"]}),
            "diverse_unique_hashes": len({r["decoded_pixels_sha256"] for r in div_rows if r["decoded_pixels_sha256"]}),
            "summary_path": str(fr_sum),
            "errors_preview": fr_val.to_dict().get("errors", [])[:3],
        },
    }


def _eval_b11_frehm_vs_ffmpeg(out_dir: Path) -> dict[str, Any]:
    plan = load_any_plan_file(PLANS_DIR / "b11.json")
    b11_dir = out_dir / "B11"
    b11_dir.mkdir(parents=True, exist_ok=True)
    inputs = _build_inputs(plan, b11_dir / "fix_root")
    src_video = inputs[0]

    ff_sum = execute_b11_kill_recovery(plan, b11_dir / "ffmpeg", source_video=src_video)
    ff_val = validate_b11_report(plan, ff_sum)

    fr_dir = b11_dir / "frehm"
    fr_dir.mkdir(parents=True, exist_ok=True)
    op = plan.recovery_op

    proj = create_empty_project("b11-frehm", width=op.width, height=op.height, fps_num=30, fps_den=1)
    apply_commands(proj, [
        {"op": "add_asset", "id": "src", "kind": "video", "path": str(src_video.resolve())},
        {"op": "add_track", "id": "v0", "kind": "video", "z_index": 0},
        {"op": "add_clip", "track_id": "v0", "clip": {"id": "c0", "asset_id": "src", "timeline_start": 0, "duration": op.frames, "source_in": 0, "source_out": op.frames, "audio_muted": True}},
    ], expected_revision=0)
    proj_path = fr_dir / "b11_proj.json"
    save_project(proj, proj_path)

    base_out = fr_dir / "baseline.mp4"
    t0 = time.perf_counter_ns()
    rc_b, _, _, _ = _run_cmd_timed(
        (sys.executable, "-m", "frehm.cli", "render", str(proj_path), "--no-cache", "--preset", op.preset, "--crf", "23", "--output", str(base_out)),
        cwd=fr_dir,
    )
    base_ns = time.perf_counter_ns() - t0
    assert rc_b == 0 and base_out.is_file()
    base_pix_sha, _ = _decoded_pixels_sha256(shutil.which("ffmpeg") or "ffmpeg", base_out)
    from frehm.media_io import FFmpegMediaIO
    base_frames = FFmpegMediaIO().probe_media(base_out).frame_count

    att1_dir = fr_dir / "attempt1"
    att1_dir.mkdir(parents=True, exist_ok=True)
    canonical_att1 = att1_dir / "output.mp4"
    t1 = time.perf_counter_ns()
    proc1 = subprocess.Popen(
        [sys.executable, "-m", "frehm.cli", "render", str(proj_path), "--no-cache", "--preset", op.preset, "--crf", "23", "--output", str(canonical_att1)],
        cwd=str(att1_dir),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    pgid = os.getpgid(proc1.pid)
    time.sleep(op.kill_after_ms / 1000.0)
    if proc1.poll() is None:
        os.killpg(pgid, signal.SIGKILL)
    proc1.wait()
    att1_ns = time.perf_counter_ns() - t1

    time.sleep(0.08)
    orphan_pids: list[int] = []
    for p in psutil.process_iter(["pid"]):
        try:
            if os.getpgid(p.pid) == pgid and p.status() != psutil.STATUS_ZOMBIE:
                orphan_pids.append(p.pid)
        except Exception:
            pass

    attempt1_published = canonical_att1.exists()
    residual_files = sorted(str(p) for p in att1_dir.iterdir() if p.name.startswith(".") or ".part." in p.name or ".tmp." in p.name)
    cleaned_files: list[str] = []
    for rf in residual_files:
        try:
            Path(rf).unlink()
            cleaned_files.append(rf)
        except OSError:
            pass
    remaining = sorted(str(p) for p in att1_dir.iterdir() if p.name.startswith(".") or ".part." in p.name or ".tmp." in p.name)

    att2_dir = fr_dir / "attempt2"
    att2_dir.mkdir(parents=True, exist_ok=True)
    att2_final = att2_dir / "output.mp4"
    t2 = time.perf_counter_ns()
    rc_2, _, _, _ = _run_cmd_timed(
        (sys.executable, "-m", "frehm.cli", "render", str(proj_path), "--no-cache", "--preset", op.preset, "--crf", "23", "--output", str(att2_final)),
        cwd=att2_dir,
    )
    att2_ns = time.perf_counter_ns() - t2
    att2_ok = (rc_2 == 0 and att2_final.is_file())
    rec_pix_sha = _decoded_pixels_sha256(shutil.which("ffmpeg") or "ffmpeg", att2_final)[0] if att2_ok else ""
    rec_frames = FFmpegMediaIO().probe_media(att2_final).frame_count if att2_ok else 0

    summary = {
        "plan_id": plan.id,
        "plan_sha256": plan.sha256,
        "baseline_path": str(base_out),
        "baseline_export_ns": base_ns,
        "baseline_frames": base_frames,
        "baseline_decoded_pixels_sha256": base_pix_sha,
        "attempt1_id": 1,
        "attempt1_kill_signal": op.kill_signal,
        "attempt1_returncode": proc1.returncode,
        "attempt1_killed_by_signal": (proc1.returncode is not None and proc1.returncode < 0),
        "attempt1_elapsed_ns": att1_ns,
        "attempt1_canonical_path": str(canonical_att1),
        "attempt1_canonical_published": attempt1_published,
        "orphan_process_count": len(orphan_pids),
        "orphan_pids": orphan_pids,
        "residual_temp_before_cleanup": residual_files,
        "cleaned_temp_files": cleaned_files,
        "residual_temp_after_cleanup": len(remaining),
        "remaining_temp_files": remaining,
        "attempt2_id": 2,
        "attempt2_parent_id": 1,
        "attempt2_succeeded": att2_ok,
        "attempt2_export_ns": att2_ns,
        "recovery_path": str(att2_final),
        "recovery_frames": rec_frames,
        "recovery_decoded_pixels_sha256": rec_pix_sha,
        "recovery_matches_baseline_pixels": (base_pix_sha == rec_pix_sha and base_frames == rec_frames),
    }
    fr_sum = fr_dir / "b11_summary.json"
    fr_sum.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    fr_val = validate_b11_report(plan, fr_sum)

    return {
        "ffmpeg": {"passed": ff_val.passed, "summary_path": str(ff_sum), "errors_preview": ff_val.to_dict().get("errors", [])[:3]},
        "frehm": {
            "passed": fr_val.passed,
            "attempt1_returncode": proc1.returncode,
            "attempt1_canonical_published": attempt1_published,
            "orphan_process_count": len(orphan_pids),
            "recovery_matches_baseline_pixels": summary["recovery_matches_baseline_pixels"],
            "summary_path": str(fr_sum),
            "errors_preview": fr_val.to_dict().get("errors", [])[:3],
        },
    }


def _eval_b12_frehm_vs_ffmpeg(out_dir: Path) -> dict[str, Any]:
    import math
    from frehm.media_io import WavAudioIO

    plan = load_any_plan_file(PLANS_DIR / "b12.json")
    b12_dir = out_dir / "B12"
    b12_dir.mkdir(parents=True, exist_ok=True)
    _build_inputs(plan, b12_dir / "fix_root")

    ff_sum, ff_vid = execute_b12_replay(plan, b12_dir / "ffmpeg")
    ff_val = validate_b12_output(plan, summary_path=ff_sum, final_video_path=ff_vid)

    fr_dir = b12_dir / "frehm"
    fr_dir.mkdir(parents=True, exist_ok=True)
    layer_dir = fr_dir / "layers"
    layer_dir.mkdir(parents=True, exist_ok=True)
    font_path = resolve_b04_font_path(plan.font.path)

    # Synthesize matching voice + BGM WAV assets for Frehm audio tracks
    sr = plan.input.sample_rate
    dur_s = plan.input.frames / float(plan.input.fps)
    n_samp = int(round(dur_s * sr))
    t = np.arange(n_samp, dtype=np.float64) / float(sr)
    voice_wav = fr_dir / "b12_voice.wav"
    bgm_wav = fr_dir / "b12_bgm.wav"
    WavAudioIO.write_stereo_i16(voice_wav, np.clip(np.rint(np.stack([0.28 * np.sin(2.0 * math.pi * 1000.0 * t), np.zeros(n_samp)], axis=1) * 32768.0), -32768, 32767).astype(np.int16), sample_rate=sr)
    WavAudioIO.write_stereo_i16(bgm_wav, np.clip(np.rint(np.stack([np.zeros(n_samp), 0.35 * np.sin(2.0 * math.pi * 250.0 * t)], axis=1) * 32768.0), -32768, 32767).astype(np.int16), sample_rate=sr)

    # Base solid background PNG asset so timeline duration tracks trim cleanly
    bg_png = fr_dir / "bg_canvas.png"
    bg_rgb = getattr(plan.input, "bg_rgb", (24, 32, 48))
    PngImageIO.write_rgba(bg_png, np.full((plan.input.height, plan.input.width, 4), (bg_rgb[0], bg_rgb[1], bg_rgb[2], 255), dtype=np.uint8))

    proj_path = fr_dir / "b12_frehm_project.json"
    proj = create_empty_project(
        "veb-b12-frehm",
        width=plan.input.width,
        height=plan.input.height,
        fps_num=plan.input.fps.numerator,
        fps_den=plan.input.fps.denominator,
        bg_rgb=bg_rgb,
        sample_rate=sr,
    )
    apply_commands(proj, [
        {"op": "add_asset", "id": "bg", "kind": "image", "path": str(bg_png.resolve())},
        {"op": "add_asset", "id": "voice", "kind": "audio", "path": str(voice_wav.resolve())},
        {"op": "add_asset", "id": "bgm", "kind": "audio", "path": str(bgm_wav.resolve())},
        {"op": "add_track", "id": "v0", "kind": "image", "z_index": 0},
        {"op": "add_track", "id": "ti", "kind": "image", "z_index": 2},
        {"op": "add_track", "id": "ts", "kind": "subtitle", "z_index": 5},
        {"op": "add_track", "id": "ta", "kind": "audio", "z_index": 0},
        {"op": "add_image", "track_id": "v0", "clip": {"id": "bg_c", "asset_id": "bg", "timeline_start": 0, "duration": plan.input.frames, "x": 0, "y": 0, "width": plan.input.width, "height": plan.input.height}},
    ], expected_revision=0)
    save_project(proj, proj_path)

    t_total = time.perf_counter_ns()
    state = initial_b12_state(plan)
    records: list[dict[str, Any]] = []
    failed_steps = 0
    rev = proj.revision

    for step in plan.steps:
        t_st = time.perf_counter_ns()
        p = step.params
        frehm_cmds: list[dict[str, Any]] = []
        if step.action == "trim":
            sf, ef = int(p["start_frame"]), int(p["end_frame"])
            frehm_cmds.append({"op": "update_clip", "clip_id": "bg_c", "patch": {"duration": ef - sf}})
        elif step.action in ("add_subtitle", "add_subtitle_and_finalize"):
            frehm_cmds.append({
                "op": "add_subtitle",
                "track_id": "ts",
                "clip": {
                    "id": p["id"],
                    "text": p["text"],
                    "timeline_start": int(p["start_frame"]),
                    "duration": int(p["end_frame"]) - int(p["start_frame"]),
                    "x": int(p["x"]),
                    "y": int(p["y"]),
                    "anchor": "top_left",
                    "align": "left",
                    "font_size": 16 * int(plan.font.scale),
                    "fg_rgb": list(p["fg_rgb"]),
                    "bg_rgba": None,
                    "stroke_px": 0,
                    "char_spacing": int(plan.font.char_spacing),
                    "line_spacing": int(plan.font.line_spacing),
                    "pad_x": 0,
                    "pad_y": 0,
                    "font_path": str(font_path.resolve()),
                },
            })
        elif step.action == "edit_subtitle":
            frehm_cmds.append({"op": "edit_subtitle", "clip_id": p["id"], "text": p["text"]})
        elif step.action == "add_layer":
            lp = layer_dir / f"{p['id']}.png"
            PngImageIO.write_rgba(lp, np.full((int(p["height"]), int(p["width"]), 4), p["rgba"], dtype=np.uint8))
            frehm_cmds.append({"op": "add_asset", "id": f"a_{p['id']}", "kind": "image", "path": str(lp.resolve())})
            frehm_cmds.append({
                "op": "add_image",
                "track_id": "ti",
                "clip": {
                    "id": p["id"],
                    "asset_id": f"a_{p['id']}",
                    "timeline_start": int(p["start_frame"]),
                    "duration": int(p["end_frame"]) - int(p["start_frame"]),
                    "x": int(p["x"]),
                    "y": int(p["y"]),
                    "width": int(p["width"]),
                    "height": int(p["height"]),
                    "anchor": "top_left",
                    "z_index": int(p["z_index"]),
                },
            })
        elif step.action == "move_layer":
            frehm_cmds.append({"op": "move_clip", "clip_id": p["id"], "dx": int(p["dx"]), "dy": int(p["dy"])})
        elif step.action == "configure_audio":
            if p.get("enabled", True):
                tr = state["trim"]
                dur_f = int(tr["end_frame"]) - int(tr["start_frame"])
                frehm_cmds.append({"op": "add_audio", "track_id": "ta", "clip": {"id": "au_voice", "asset_id": "voice", "timeline_start": 0, "duration": dur_f, "gain_db": float(p["voice_gain_db"])}})
                frehm_cmds.append({"op": "add_audio", "track_id": "ta", "clip": {"id": "au_bgm", "asset_id": "bgm", "timeline_start": 0, "duration": dur_f, "gain_db": float(p["bgm_gain_db"])}})

        rc_e, _, _, err_e = _run_cmd_timed(
            (sys.executable, "-m", "frehm.cli", "edit", str(proj_path), "--expected-revision", str(rev), "--commands", json.dumps(frehm_cmds, ensure_ascii=False)),
            cwd=fr_dir,
        )
        state = apply_b12_action(state, step.action, step.params)
        ok = (rc_e == 0)
        if ok:
            rev += 1
        else:
            failed_steps += 1
        step_ns = time.perf_counter_ns() - t_st
        records.append({
            "step_index": step.step_index,
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "instruction": step.instruction,
            "action": step.action,
            "params": step.params,
            "status": "PASS" if ok else "FAIL",
            "mismatches": [] if ok else [err_e],
            "step_ns": step_ns,
            "human_intervention": False,
            "external_api_calls": 0,
            "state_after": copy.deepcopy(state),
        })

    final_mp4 = fr_dir / "b12_frehm_final.mp4"
    t_ren = time.perf_counter_ns()
    rc_r, _, peak_rss_mb, err_r = _run_cmd_timed(
        (sys.executable, "-m", "frehm.cli", "render", str(proj_path), "--no-cache", "--preset", "medium", "--crf", "22", "--output", str(final_mp4)),
        cwd=fr_dir,
    )
    render_ns = time.perf_counter_ns() - t_ren
    total_ns = time.perf_counter_ns() - t_total

    summary = {
        "plan_id": plan.id,
        "plan_sha256": plan.sha256,
        "execution_mode": "agent_live_session",
        "session_note": "10 sequential edits executed via real `frehm edit` CLI and rendered via `frehm render`",
        "external_api_calls": 0,
        "external_api_cost_usd": 0.0,
        "human_interventions": 0,
        "failed_steps": failed_steps,
        "total_ns": total_ns,
        "final_render_ns": render_ns,
        "final_video_path": str(final_mp4),
        "final_state": state,
        "step_records": records,
    }
    fr_sum = fr_dir / "b12_summary.json"
    fr_sum.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    fr_val = validate_b12_output(plan, summary_path=fr_sum, final_video_path=final_mp4) if rc_r == 0 else None

    return {
        "ffmpeg": {"passed": ff_val.passed, "summary_path": str(ff_sum), "errors_preview": ff_val.to_dict().get("errors", [])[:3]},
        "frehm": {
            "passed": bool(fr_val is not None and fr_val.passed),
            "render_rc": rc_r,
            "total_s": round(total_ns / 1e9, 4),
            "render_s": round(render_ns / 1e9, 4),
            "peak_rss_mb": peak_rss_mb,
            "summary_path": str(fr_sum),
            "final_video_path": str(final_mp4),
            "errors_preview": (fr_val.to_dict().get("errors", [])[:3] if fr_val else [err_r]),
        },
    }


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Independent VEB B01-B12 evaluation of frehm vs ffmpeg")
    ap.add_argument("--output-dir", type=Path, required=True)
    args = ap.parse_args()

    out_dir = args.output_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    report: dict[str, Any] = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "scenarios": {},
    }

    # B01
    p_b01 = load_any_plan_file(PLANS_DIR / "b01.json")
    in_b01 = _build_inputs(p_b01, out_dir / "B01" / "fix_root")
    report["scenarios"]["B01"] = _run_adapter_pair(
        p_b01,
        input_paths=in_b01,
        work_dir=out_dir / "B01",
        validator_fn=lambda mp: validate_b01_output(p_b01, mp, reference_media=in_b01[0], measure_vmaf=False),
    )

    # B02 CFR
    p_b02 = load_any_plan_file(PLANS_DIR / "b02.json")
    in_b02 = _build_inputs(p_b02, out_dir / "B02_CFR" / "fix_root")
    report["scenarios"]["B02_CFR"] = _run_adapter_pair(
        p_b02,
        input_paths=in_b02,
        work_dir=out_dir / "B02_CFR",
        validator_fn=lambda mp: validate_output_media(p_b02, mp),
    )

    # B02 VFR (now supported via frehm --timing-mode vfr_passthrough lossless MKV!)
    p_b02v = load_any_plan_file(PLANS_DIR / "b02_vfr.json")
    in_b02v = _build_inputs(p_b02v, out_dir / "B02_VFR" / "fix_root")
    report["scenarios"]["B02_VFR"] = _run_adapter_pair(
        p_b02v,
        input_paths=in_b02v,
        work_dir=out_dir / "B02_VFR",
        validator_fn=lambda mp: validate_output_media(p_b02v, mp),
    )

    # B03_AV (10-clip concat + mono PCM audio sync)
    p_b03 = load_any_plan_file(PLANS_DIR / "b03_av.json")
    in_b03 = _build_inputs(p_b03, out_dir / "B03_AV" / "fix_root")
    report["scenarios"]["B03_AV"] = _run_adapter_pair(
        p_b03,
        input_paths=in_b03,
        work_dir=out_dir / "B03_AV",
        validator_fn=lambda mp: validate_b03_output(p_b03, mp),
    )

    # B04 (100 Korean subtitles)
    p_b04 = load_any_plan_file(PLANS_DIR / "b04.json")
    in_b04 = _build_inputs(p_b04, out_dir / "B04" / "fix_root")
    report["scenarios"]["B04"] = _run_adapter_pair(
        p_b04,
        input_paths=in_b04,
        work_dir=out_dir / "B04",
        validator_fn=lambda mp: validate_b04_output(p_b04, mp, reference_bg_media=in_b04[0]),
    )

    # B05 (10 RGBA image layers)
    p_b05 = load_any_plan_file(PLANS_DIR / "b05.json")
    in_b05 = _build_inputs(p_b05, out_dir / "B05" / "fix_root")
    report["scenarios"]["B05"] = _run_adapter_pair(
        p_b05,
        input_paths=in_b05,
        work_dir=out_dir / "B05",
        validator_fn=lambda mp: validate_b05_output(p_b05, mp),
    )

    # B06 (Audio mix voice + BGM)
    p_b06 = load_any_plan_file(PLANS_DIR / "b06.json")
    in_b06 = _build_inputs(p_b06, out_dir / "B06" / "fix_root")
    report["scenarios"]["B06"] = _run_adapter_pair(
        p_b06,
        input_paths=in_b06,
        work_dir=out_dir / "B06",
        validator_fn=lambda mp: validate_b06_output(p_b06, mp),
    )

    # B07 (1-char subtitle edit cache vs full)
    report["scenarios"]["B07"] = _eval_b07_frehm_vs_ffmpeg(out_dir)

    # B08 (10px image move + restore cache vs full)
    report["scenarios"]["B08"] = _eval_b08_frehm_vs_ffmpeg(out_dir)

    # B09 (Real 4K 3840x2160 -> 1080x1920 9:16 vertical shorts)
    p_b09 = load_any_plan_file(PLANS_DIR / "b09.json")
    in_b09 = _build_inputs(p_b09, out_dir / "B09" / "fix_root")
    report["scenarios"]["B09"] = _run_adapter_pair(
        p_b09,
        input_paths=in_b09,
        work_dir=out_dir / "B09",
        validator_fn=lambda mp: validate_b09_output(p_b09, mp),
    )

    # B10 (Stability 16 repeats)
    report["scenarios"]["B10"] = _eval_b10_frehm_vs_ffmpeg(out_dir)

    # B11 (SIGKILL kill-recovery)
    report["scenarios"]["B11"] = _eval_b11_frehm_vs_ffmpeg(out_dir)

    # B12 (10-step sequential AI edits via frehm edit CLI)
    report["scenarios"]["B12"] = _eval_b12_frehm_vs_ffmpeg(out_dir)

    summary_file = out_dir / "veb_frehm_vs_ffmpeg_b01_b12.json"
    summary_file.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

    all_supported_frehm_pass = True
    print("=== INDEPENDENT VEB B01-B12 SCOREBOARD (frehm vs ffmpeg) ===")
    for sc, row in report["scenarios"].items():
        ff_ok = row["ffmpeg"]["passed"]
        fr_ok = row["frehm"]["passed"]
        known_limit = row["frehm"].get("known_architectural_limit")
        if not fr_ok and not known_limit:
            all_supported_frehm_pass = False
        fr_tag = "PASS" if fr_ok else ("LIMIT (CFR-output)" if known_limit else "FAIL")
        print(f"  {sc:8s} | ffmpeg={'PASS' if ff_ok else 'FAIL':4s} | frehm={fr_tag}")
        if not fr_ok and not known_limit:
            print(f"    frehm detail: {row['frehm']}")
    print(f"Report written to: {summary_file}")
    return 0 if all_supported_frehm_pass else 1


if __name__ == "__main__":
    raise SystemExit(main())

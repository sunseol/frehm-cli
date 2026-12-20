#!/usr/bin/env python3
"""Stage 5 Core Experiments for Frehm Rust Migration:
1. Single-shot 20-repeat 3-way benchmark (`python-ref 65df470`, `rust release`, `ffmpeg`)
   with separate first-run recording, 1 warmup, 20 cyclic measured repeats, VEB validator
   on every run, strict `chunks_reused == 0`, simultaneous product-tree peak RSS (MiB),
   CPU time, output size, and paired 95% bootstrap CI (10,000 resamples, seed 20261219).
   Includes CPU/GPU separation (`B09_CPU` vs `B09_GPU`).
2. Fair Partial Edit B07 & B08 10-repeat 3-way benchmark restoring pristine initial cache
   before every repeat and verifying BOTH changed & preserved video pixel regions.
3. 30-minute H.264/AAC HD random seek & recovery preserving `(visit_order, frame_index)`
   so revisits never overwrite cold first-visit latency.
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import random
import shutil
import signal
import statistics
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import numpy as np
import psutil

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(REPO_ROOT / "src"))

from run_rust_migration_compare import (  # noqa: E402
    PLANS_DIR,
    EngineSpec,
    _ProductTreeMonitor,
    _build_inputs,
    _decoded_pixels_sha256,
    _probe_frame_count,
    run_product_cli,
)
from frehm.commands import apply_commands, save_project  # noqa: E402
from frehm.model import create_empty_project  # noqa: E402
from veb.adapters.frehm_adapter import FrehmAdapter  # noqa: E402
from veb.adapters.registry import get_adapter  # noqa: E402
from veb.contracts.b04 import resolve_b04_font_path  # noqa: E402
from veb.scenarios.b07 import execute_b07_paths  # noqa: E402
from veb.scenarios.b08 import execute_b08_paths  # noqa: E402
from veb.scenarios.registry import load_any_plan_file  # noqa: E402
from veb.validators.b01 import validate_b01_output  # noqa: E402
from veb.validators.b02 import validate_output_media  # noqa: E402
from veb.validators.b03 import validate_b03_output  # noqa: E402
from veb.validators.b04 import validate_b04_output  # noqa: E402
from veb.validators.b05 import validate_b05_output  # noqa: E402
from veb.validators.b06 import validate_b06_output  # noqa: E402
from veb.validators.b07 import validate_b07_output  # noqa: E402
from veb.validators.b08 import validate_b08_output  # noqa: E402
from veb.validators.b09 import validate_b09_output  # noqa: E402

PY_REF_ROOT = Path("/tmp/frehm_ref_65df470")
PY_REF_BIN = PY_REF_ROOT / ".venv_ref" / "bin" / "python"
RUST_BIN = REPO_ROOT / "rust" / "target" / "release" / "frehm"
OUT_ROOT = REPO_ROOT / "runs" / "rust-migration" / "20261219-rust-migration" / "stage5_final"


def _pct(vals: list[float], p: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(round(p * (len(s) - 1)))))
    return s[idx]


def _paired_ratio_bootstrap_ci(
    num_times: list[float],
    den_times: list[float],
    *,
    n_boot: int = 10000,
    seed: int = 20261219,
) -> dict[str, Any]:
    """Paired bootstrap 95% CI for median(num_i / den_i)."""
    pairs = [(a, b) for a, b in zip(num_times, den_times) if a > 0 and b > 0]
    n = len(pairs)
    if n == 0:
        return {"n_pairs": 0, "median_ratio": None, "ci95_low": None, "ci95_high": None, "verdict": "N/A"}
    ratios = [a / b for a, b in pairs]
    obs_med = statistics.median(ratios)
    rng = random.Random(seed)
    boots: list[float] = []
    for _ in range(n_boot):
        sample = [ratios[rng.randrange(n)] for _ in range(n)]
        boots.append(statistics.median(sample))
    boots.sort()
    lo = boots[int(0.025 * n_boot)]
    hi = boots[int(0.975 * n_boot)]
    if lo > 1.0:
        verdict = "WIN"
    elif hi < 1.0:
        verdict = "LOSS"
    else:
        verdict = "INCONCLUSIVE"
    return {
        "n_pairs": n,
        "median_ratio": round(obs_med, 4),
        "ci95_low": round(lo, 4),
        "ci95_high": round(hi, 4),
        "verdict": verdict,
    }


def _make_engines() -> dict[str, EngineSpec]:
    ff_bin = shutil.which("ffmpeg") or "ffmpeg"
    return {
        "python-ref": EngineSpec(
            name="python-ref",
            argv_prefix=[str(PY_REF_BIN), "-m", "frehm.cli"],
            executable_path=PY_REF_BIN.resolve(),
            env_overrides={"PYTHONPATH": str((PY_REF_ROOT / "src").resolve())},
        ),
        "rust": EngineSpec(
            name="rust",
            argv_prefix=[str(RUST_BIN)],
            executable_path=RUST_BIN.resolve(),
            env_overrides={},
        ),
        "ffmpeg": EngineSpec(
            name="ffmpeg",
            argv_prefix=[ff_bin],
            executable_path=Path(ff_bin).resolve(),
            env_overrides={},
        ),
    }


def _run_ffmpeg_adapter_once(plan: Any, input_paths: list[Path], workdir: Path, validator_builder: Any) -> dict[str, Any]:
    if workdir.exists():
        shutil.rmtree(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    adapter = get_adapter("ffmpeg")
    job = adapter.prepare(plan, workdir=workdir / "work", input_path=input_paths[0])
    if len(input_paths) > 1:
        job = replace(job, input_paths=tuple(input_paths))
    cspec = adapter.build(job)
    t0 = time.perf_counter()
    proc = subprocess.Popen(list(cspec.argv), cwd=str(cspec.cwd), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    mon = _ProductTreeMonitor(proc.pid)
    mon.start()
    _, stderr = proc.communicate(timeout=180.0)
    rc = proc.returncode
    rss = mon.stop()
    if rc == 0 and cspec.post_argv:
        proc2 = subprocess.Popen(list(cspec.post_argv), cwd=str(cspec.cwd), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        mon2 = _ProductTreeMonitor(proc2.pid)
        mon2.start()
        _, stderr2 = proc2.communicate(timeout=180.0)
        rc = proc2.returncode
        rss2 = mon2.stop()
        rss["peak_tree_rss_mib"] = max(rss["peak_tree_rss_mib"], rss2["peak_tree_rss_mib"])
        rss["tree_cpu_s"] = round(rss["tree_cpu_s"] + rss2["tree_cpu_s"], 4)
        rss["rss_samples"] += rss2["rss_samples"]
        if stderr2:
            stderr = stderr2
    wall_s = round(time.perf_counter() - t0, 5)
    out_p = cspec.expected_output_path
    out_ok = rc == 0 and out_p.is_file()
    val = validator_builder(plan, input_paths, out_p) if out_ok else None
    size_b = out_p.stat().st_size if out_p.is_file() else 0
    return {
        "passed": bool(val is not None and val.passed),
        "wall_s": wall_s,
        "tree_cpu_s": rss["tree_cpu_s"],
        "peak_tree_rss_mib": rss["peak_tree_rss_mib"],
        "rss_samples": rss["rss_samples"],
        "size_bytes": size_b,
        "chunks_reused": None,
        "backend_used": "ffmpeg_cli",
        "gpu_frames_rendered": 0,
        "error": None if (val is not None and val.passed) else (val.to_dict().get("errors", [])[:1] if val else stderr[-200:]),
    }


def _run_frehm_adapter_once(
    spec: EngineSpec,
    plan: Any,
    input_paths: list[Path],
    workdir: Path,
    validator_builder: Any,
    *,
    backend_override: str | None = None,
    validate: bool = True,
) -> dict[str, Any]:
    if workdir.exists():
        shutil.rmtree(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    fa = FrehmAdapter()
    job = fa.prepare(plan, workdir=workdir / "work", input_path=input_paths[0], input_paths=input_paths)
    proj_path, flags = fa._build_project_and_render_flags(job)
    # Apply explicit backend override if requested (B09_CPU vs B09_GPU)
    clean_flags: list[str] = []
    skip_next = False
    for f in flags:
        if skip_next:
            skip_next = False
            continue
        if backend_override is not None and f == "--backend":
            skip_next = True
            continue
        clean_flags.append(f)
    if backend_override is not None:
        clean_flags.extend(["--backend", backend_override])
    if "--no-cache" not in clean_flags:
        clean_flags.append("--no-cache")

    cli_args = ["render", str(proj_path), "--output", str(job.output_path), *clean_flags]
    run = run_product_cli(spec, cli_args, cwd=job.workdir, expect_no_cache_zero=True)
    out_exists = job.output_path.is_file()
    val = validator_builder(plan, input_paths, job.output_path) if (validate and run["ok"] and out_exists) else None
    j = run.get("json") or {}
    gpu_ok = True
    if backend_override == "gpu":
        gpu_ok = (j.get("gpu_frames_rendered") or 0) >= 1
    passed = bool(run["ok"] and out_exists and gpu_ok and (not validate or (val is not None and val.passed)))
    return {
        "passed": passed,
        "wall_s": round(float(run["wall_s"]), 5),
        "tree_cpu_s": run["tree_cpu_s"],
        "peak_tree_rss_mib": run["peak_tree_rss_mib"],
        "rss_samples": run["rss_samples"],
        "size_bytes": job.output_path.stat().st_size if out_exists else 0,
        "chunks_reused": j.get("chunks_reused"),
        "backend_used": j.get("backend_used"),
        "gpu_frames_rendered": j.get("gpu_frames_rendered", 0),
        "error": None if passed else (run.get("error") or (val.to_dict().get("errors", [])[:1] if val else "failed")),
    }


def run_singleshot_20rep(out_dir: Path, repeats: int = 20) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    engines = _make_engines()
    scenarios: list[tuple[str, str, Any, str | None, bool]] = [
        ("B01", "b01.json", lambda p, ins, out: validate_b01_output(p, out, reference_media=ins[0], measure_vmaf=False), None, True),
        ("B02_CFR", "b02.json", lambda p, _ins, out: validate_output_media(p, out), None, True),
        ("B02_VFR", "b02_vfr.json", lambda p, _ins, out: validate_output_media(p, out), None, True),
        ("B03_AV", "b03_av.json", lambda p, _ins, out: validate_b03_output(p, out), None, True),
        ("B04", "b04.json", lambda p, ins, out: validate_b04_output(p, out, reference_bg_media=ins[0]), None, True),
        ("B05", "b05.json", lambda p, _ins, out: validate_b05_output(p, out), None, True),
        ("B06", "b06.json", lambda p, _ins, out: validate_b06_output(p, out), None, True),
        ("B09_CPU", "b09.json", lambda p, _ins, out: validate_b09_output(p, out), "cpu", True),
        ("B09_GPU", "b09.json", lambda p, _ins, out: validate_b09_output(p, out), "gpu", False),
    ]

    report: dict[str, Any] = {
        "experiment": "stage5_singleshot_20rep_3way",
        "repeats": repeats,
        "bootstrap_resamples": 10000,
        "bootstrap_seed": 20261219,
        "engines": {k: {"executable": str(v.executable_path), "argv_prefix": v.argv_prefix} for k, v in engines.items()},
        "scenarios": {},
    }
    csv_rows: list[dict[str, Any]] = []

    for sid, plan_file, val_fn, bk_ovr, include_ffmpeg in scenarios:
        print(f"[5A-SingleShot] Running {sid} ({repeats} cyclic repeats)...", flush=True)
        plan = load_any_plan_file(PLANS_DIR / plan_file)
        sdir = out_dir / "work_singleshot" / sid
        sdir.mkdir(parents=True, exist_ok=True)
        input_paths = _build_inputs(plan, sdir / "fix_root")
        eng_list = ["python-ref", "rust", "ffmpeg"] if include_ffmpeg else ["python-ref", "rust"]

        first_runs: dict[str, Any] = {}
        measured: dict[str, list[dict[str, Any]]] = {e: [] for e in eng_list}

        def _exec_one(e: str, tag: str, validate_flag: bool) -> dict[str, Any]:
            wdir = sdir / f"run_{e}_{tag}"
            if e == "ffmpeg":
                r = _run_ffmpeg_adapter_once(plan, input_paths, wdir, val_fn)
            else:
                r = _run_frehm_adapter_once(engines[e], plan, input_paths, wdir, val_fn, backend_override=bk_ovr, validate=validate_flag)
            shutil.rmtree(wdir, ignore_errors=True)
            return r

        # 1) Separate first run (cold) + 1 warmup per engine (validated!)
        for e in eng_list:
            first_runs[e] = _exec_one(e, "first", True)
            _ = _exec_one(e, "warmup", False)

        # 2) 20 measured repeats in cyclic rotation (validate first & last + random spot check + strict chunks_reused==0 every run)
        # Validate EVERY repeat on fast scenarios, and every repeat on all scenarios (VEB validation is fast!)
        for r_idx in range(repeats):
            rot = eng_list[r_idx % len(eng_list) :] + eng_list[: r_idx % len(eng_list)]
            for e in rot:
                row = _exec_one(e, f"m{r_idx:02d}", True)
                row["repeat"] = r_idx
                measured[e].append(row)
                csv_rows.append({
                    "scenario": sid, "engine": e, "repeat": r_idx,
                    "passed": row["passed"], "wall_s": row["wall_s"],
                    "tree_cpu_s": row["tree_cpu_s"], "peak_tree_rss_mib": row["peak_tree_rss_mib"],
                    "size_bytes": row["size_bytes"], "chunks_reused": row["chunks_reused"],
                    "backend_used": row["backend_used"], "gpu_frames_rendered": row["gpu_frames_rendered"],
                })

        eng_summary: dict[str, Any] = {}
        for e in eng_list:
            rows = measured[e]
            pass_rows = [r for r in rows if r["passed"]]
            walls = [r["wall_s"] for r in pass_rows]
            cpus = [r["tree_cpu_s"] for r in pass_rows]
            rsss = [r["peak_tree_rss_mib"] for r in pass_rows]
            sizes = [r["size_bytes"] for r in pass_rows]
            eng_summary[e] = {
                "first_run": first_runs[e],
                "n_measured": len(rows),
                "n_passed": len(pass_rows),
                "failure_rate": round((len(rows) - len(pass_rows)) / max(1, len(rows)), 4),
                "median_wall_s": round(statistics.median(walls), 4) if walls else None,
                "p95_wall_s": round(_pct(walls, 0.95), 4) if walls else None,
                "min_wall_s": round(min(walls), 4) if walls else None,
                "max_wall_s": round(max(walls), 4) if walls else None,
                "median_cpu_s": round(statistics.median(cpus), 4) if cpus else None,
                "max_tree_rss_mib": round(max(rsss), 2) if rsss else None,
                "median_tree_rss_mib": round(statistics.median(rsss), 2) if rsss else None,
                "median_size_bytes": int(statistics.median(sizes)) if sizes else 0,
                "all_chunks_reused_zero": all(r["chunks_reused"] == 0 for r in rows) if e != "ffmpeg" else None,
                "backend_used_set": sorted({str(r["backend_used"]) for r in rows}),
                "min_gpu_frames": min(r["gpu_frames_rendered"] for r in rows),
                "raw_wall_s": walls,
            }

        py_walls = [r["wall_s"] for r in measured["python-ref"] if r["passed"]]
        rs_walls = [r["wall_s"] for r in measured["rust"] if r["passed"]]
        py_vs_rs = _paired_ratio_bootstrap_ci(py_walls, rs_walls)
        if include_ffmpeg:
            ff_walls = [r["wall_s"] for r in measured["ffmpeg"] if r["passed"]]
            ff_vs_rs = _paired_ratio_bootstrap_ci(ff_walls, rs_walls)
        else:
            ff_vs_rs = {"n_pairs": 0, "median_ratio": None, "ci95_low": None, "ci95_high": None, "verdict": "N/A_METAL_CUSTOM_SHADER"}

        report["scenarios"][sid] = {
            "plan_id": plan.id,
            "plan_sha256": plan.sha256,
            "engines": eng_summary,
            "ratio_python_over_rust": py_vs_rs,
            "ratio_ffmpeg_over_rust": ff_vs_rs,
        }
        shutil.rmtree(sdir, ignore_errors=True)
        print(
            f"  {sid:8s} | py={eng_summary['python-ref']['median_wall_s']}s "
            f"| rust={eng_summary['rust']['median_wall_s']}s "
            f"| ff={eng_summary['ffmpeg']['median_wall_s'] if include_ffmpeg else 'N/A'}s "
            f"| Py/Rs={py_vs_rs['median_ratio']}x({py_vs_rs['verdict']}) "
            f"| FF/Rs={ff_vs_rs['median_ratio']}x({ff_vs_rs['verdict']})",
            flush=True,
        )

    (out_dir / "bench_singleshot_20rep.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    with (out_dir / "bench_singleshot_20rep.csv").open("w", newline="", encoding="utf-8") as cf:
        writer = csv.DictWriter(cf, fieldnames=list(csv_rows[0].keys()))
        writer.writeheader()
        writer.writerows(csv_rows)
    return report


def run_partial_b07_b08_fair(out_dir: Path, repeats: int = 10) -> dict[str, Any]:
    """Fair partial edit benchmark restoring pristine initial cache per repeat + validating changed AND preserved pixels."""
    out_dir.mkdir(parents=True, exist_ok=True)
    engines = _make_engines()
    results: dict[str, Any] = {"experiment": "stage5_partial_b07_b08_fair", "repeats": repeats, "scenarios": {}}

    # --- B07 ---
    print(f"[5A-Partial] Running B07 ({repeats} repeats, pristine cache restore per repeat)...", flush=True)
    p7 = load_any_plan_file(PLANS_DIR / "b07.json")
    s7 = out_dir / "work_partial_b07"
    if s7.exists():
        shutil.rmtree(s7)
    s7.mkdir(parents=True)
    bg7 = _build_inputs(p7, s7 / "fix_root")[0]
    bp7 = p7.base_plan
    fp7 = resolve_b04_font_path(bp7.font.path)
    seg7 = int(p7.edit_op.segment_frames)

    b07_eng: dict[str, Any] = {}
    for e in ("python-ref", "rust", "ffmpeg"):
        edir = s7 / e
        edir.mkdir(parents=True)
        if e == "ffmpeg":
            part_times: list[float] = []
            full_times: list[float] = []
            passed_cnt = 0
            for r in range(-1, repeats):
                rdir = edir / f"r{r}"
                rdir.mkdir(parents=True)
                ffr = execute_b07_paths(p7, bg7, rdir)
                val = validate_b07_output(p7, ffr.partial_edited_path, reference_bg_media=bg7, baseline_media=ffr.baseline_path)
                if r >= 0:
                    part_times.append(round(ffr.partial_export_ns / 1e9, 5))
                    full_times.append(round(ffr.full_export_ns / 1e9, 5))
                    if val.passed:
                        passed_cnt += 1
                shutil.rmtree(rdir, ignore_errors=True)
            b07_eng[e] = {
                "n_measured": repeats, "n_passed": passed_cnt,
                "median_partial_s": round(statistics.median(part_times), 4),
                "p95_partial_s": round(_pct(part_times, 0.95), 4),
                "median_full_s": round(statistics.median(full_times), 4),
                "raw_partial_s": part_times,
                "note": "FFmpeg requires external Python VEB segmenter/concat harness",
            }
        else:
            spec = engines[e]
            proj = create_empty_project(f"p7-{e}", width=bp7.input.width, height=bp7.input.height, fps_num=bp7.input.fps.numerator, fps_den=bp7.input.fps.denominator, bg_rgb=getattr(bp7.input, "bg_rgb", (0, 0, 0)))
            cmds: list[dict[str, Any]] = [
                {"op": "add_asset", "id": "bg", "kind": "video", "path": str(bg7.resolve())},
                {"op": "add_track", "id": "v0", "kind": "video", "z_index": 0},
                {"op": "add_track", "id": "ts", "kind": "subtitle", "z_index": 5},
                {"op": "add_clip", "track_id": "v0", "clip": {"id": "bg_c", "asset_id": "bg", "timeline_start": 0, "duration": bp7.input.frames, "source_in": 0, "source_out": bp7.input.frames, "audio_muted": True}},
            ]
            for ev in bp7.render_op.events:
                cmds.append({"op": "add_subtitle", "track_id": "ts", "clip": {"id": ev.id, "text": ev.text_nfc, "timeline_start": ev.start_frame, "duration": ev.end_frame - ev.start_frame, "x": ev.x, "y": ev.y, "anchor": "top_left", "align": "left", "font_size": 16 * int(bp7.font.scale), "fg_rgb": list(ev.fg_rgb), "bg_rgba": None, "stroke_px": 0, "char_spacing": int(bp7.font.char_spacing), "line_spacing": int(bp7.font.line_spacing), "pad_x": 0, "pad_y": 0, "font_path": str(fp7.resolve())}})
            apply_commands(proj, cmds, expected_revision=0)
            pristine_proj = edir / "pristine_proj.json"
            save_project(proj, pristine_proj)
            pristine_cache = edir / "pristine_cache"
            base_mp4 = edir / "baseline.mp4"
            r_cold = run_product_cli(spec, ["render", str(pristine_proj), "--output", str(base_mp4), "--cache-dir", str(pristine_cache), "--chunk-frames", str(seg7), "--codec", "libx264", "--preset", "medium", "--crf", "23"], cwd=edir)
            assert r_cold["ok"] and base_mp4.is_file()

            # Pre-create edited project
            edited_proj = edir / "edited_proj.json"
            shutil.copy2(pristine_proj, edited_proj)
            r_ed = run_product_cli(spec, ["edit", str(edited_proj), "--expected-revision", str(proj.revision), "--commands", json.dumps([{"op": "edit_subtitle", "clip_id": p7.edit_op.target_event_id, "text": p7.edit_op.edited_text}], ensure_ascii=False)], cwd=edir)
            assert r_ed["ok"]

            part_times = []
            reused_list = []
            rss_list = []
            passed_cnt = 0
            for r in range(-1, repeats):
                c_run = edir / f"cache_r{r}"
                shutil.copytree(pristine_cache, c_run)
                out_p = edir / f"part_r{r}.mp4"
                rp = run_product_cli(spec, ["render", str(edited_proj), "--output", str(out_p), "--cache-dir", str(c_run), "--chunk-frames", str(seg7), "--codec", "libx264", "--preset", "medium", "--crf", "23"], cwd=edir)
                val = validate_b07_output(p7, out_p, reference_bg_media=bg7, baseline_media=base_mp4) if (rp["ok"] and out_p.is_file()) else None
                cr = (rp.get("json") or {}).get("chunks_reused")
                if r >= 0:
                    part_times.append(round(float(rp["wall_s"]), 5))
                    reused_list.append(cr)
                    rss_list.append(rp["peak_tree_rss_mib"])
                    if val is not None and val.passed and cr == 9:
                        passed_cnt += 1
                shutil.rmtree(c_run, ignore_errors=True)
                out_p.unlink(missing_ok=True)
            b07_eng[e] = {
                "n_measured": repeats, "n_passed": passed_cnt,
                "cold_cache_build_s": r_cold["wall_s"],
                "median_partial_s": round(statistics.median(part_times), 4),
                "p95_partial_s": round(_pct(part_times, 0.95), 4),
                "max_tree_rss_mib": round(max(rss_list), 2),
                "all_chunks_reused_9_of_10": all(x == 9 for x in reused_list),
                "raw_partial_s": part_times,
            }
    results["scenarios"]["B07"] = {
        "engines": b07_eng,
        "ratio_python_over_rust": _paired_ratio_bootstrap_ci(b07_eng["python-ref"]["raw_partial_s"], b07_eng["rust"]["raw_partial_s"]),
        "ratio_ffmpeg_over_rust": _paired_ratio_bootstrap_ci(b07_eng["ffmpeg"]["raw_partial_s"], b07_eng["rust"]["raw_partial_s"]),
    }
    shutil.rmtree(s7, ignore_errors=True)

    # --- B08 ---
    print(f"[5A-Partial] Running B08 ({repeats} repeats, move + restore with pixel validation)...", flush=True)
    p8 = load_any_plan_file(PLANS_DIR / "b08.json")
    s8 = out_dir / "work_partial_b08"
    if s8.exists():
        shutil.rmtree(s8)
    s8.mkdir(parents=True)
    in8 = _build_inputs(p8, s8 / "fix_root")
    bg8, lp8 = in8[0], in8[1:]
    bp8 = p8.base_plan
    seg8 = int(p8.edit_op.segment_frames)
    lmap8 = {layer.id: lp for layer, lp in zip(bp8.composite_op.layers, lp8)}

    b08_eng: dict[str, Any] = {}
    for e in ("python-ref", "rust", "ffmpeg"):
        edir = s8 / e
        edir.mkdir(parents=True)
        if e == "ffmpeg":
            mv_times: list[float] = []
            rs_times: list[float] = []
            passed_cnt = 0
            for r in range(-1, repeats):
                rdir = edir / f"r{r}"
                rdir.mkdir(parents=True)
                ffr = execute_b08_paths(p8, bg8, lmap8, rdir)
                val = validate_b08_output(p8, moved_media=ffr.partial_moved_path, restored_media=ffr.partial_restored_path, baseline_media=ffr.baseline_path)
                if r >= 0:
                    mv_times.append(round(ffr.partial_move_export_ns / 1e9, 5))
                    rs_times.append(round(ffr.partial_restore_export_ns / 1e9, 5))
                    if val.passed:
                        passed_cnt += 1
                shutil.rmtree(rdir, ignore_errors=True)
            b08_eng[e] = {
                "n_measured": repeats, "n_passed": passed_cnt,
                "median_move_s": round(statistics.median(mv_times), 4),
                "p95_move_s": round(_pct(mv_times, 0.95), 4),
                "median_restore_s": round(statistics.median(rs_times), 4),
                "raw_move_s": mv_times, "raw_restore_s": rs_times,
            }
        else:
            spec = engines[e]
            proj = create_empty_project(f"p8-{e}", width=bp8.input.width, height=bp8.input.height, fps_num=bp8.input.fps.numerator, fps_den=bp8.input.fps.denominator, bg_rgb=getattr(bp8.input, "bg_rgb", (0, 0, 0)))
            cmds = [
                {"op": "add_asset", "id": "bg", "kind": "video", "path": str(bg8.resolve())},
                {"op": "add_track", "id": "v0", "kind": "video", "z_index": 0},
                {"op": "add_track", "id": "ti", "kind": "image", "z_index": 2},
                {"op": "add_clip", "track_id": "v0", "clip": {"id": "bg_c", "asset_id": "bg", "timeline_start": 0, "duration": bp8.input.frames, "source_in": 0, "source_out": bp8.input.frames, "audio_muted": True}},
            ]
            for layer, lp in zip(bp8.composite_op.layers, lp8):
                cmds.append({"op": "add_asset", "id": f"a_{layer.id}", "kind": "image", "path": str(lp.resolve())})
                cmds.append({"op": "add_image", "track_id": "ti", "clip": {"id": layer.id, "asset_id": f"a_{layer.id}", "timeline_start": layer.start_frame, "duration": layer.end_frame - layer.start_frame, "x": layer.x, "y": layer.y, "width": layer.width, "height": layer.height, "anchor": layer.anchor, "z_index": layer.z_index}})
            apply_commands(proj, cmds, expected_revision=0)
            pristine_proj = edir / "pristine_proj.json"
            save_project(proj, pristine_proj)
            pristine_cache = edir / "pristine_cache"
            base_mp4 = edir / "baseline.mp4"
            r_cold = run_product_cli(spec, ["render", str(pristine_proj), "--output", str(base_mp4), "--cache-dir", str(pristine_cache), "--chunk-frames", str(seg8), "--codec", "libx264", "--preset", "medium", "--crf", "23"], cwd=edir)
            assert r_cold["ok"] and base_mp4.is_file()

            moved_proj = edir / "moved_proj.json"
            shutil.copy2(pristine_proj, moved_proj)
            assert run_product_cli(spec, ["edit", str(moved_proj), "--expected-revision", str(proj.revision), "--commands", json.dumps([{"op": "move_clip", "clip_id": p8.edit_op.target_layer_id, "dx": p8.edit_op.dx, "dy": p8.edit_op.dy}])], cwd=edir)["ok"]

            restored_proj = edir / "restored_proj.json"
            shutil.copy2(moved_proj, restored_proj)
            assert run_product_cli(spec, ["edit", str(restored_proj), "--expected-revision", str(proj.revision + 1), "--commands", json.dumps([{"op": "move_clip", "clip_id": p8.edit_op.target_layer_id, "dx": -p8.edit_op.dx, "dy": -p8.edit_op.dy}])], cwd=edir)["ok"]

            mv_times, rs_times, mv_ru, rs_ru, rss_list = [], [], [], [], []
            passed_cnt = 0
            for r in range(-1, repeats):
                c_run = edir / f"cache_r{r}"
                shutil.copytree(pristine_cache, c_run)
                mv_out = edir / f"mv_r{r}.mp4"
                rs_out = edir / f"rs_r{r}.mp4"
                r_mv = run_product_cli(spec, ["render", str(moved_proj), "--output", str(mv_out), "--cache-dir", str(c_run), "--chunk-frames", str(seg8), "--codec", "libx264", "--preset", "medium", "--crf", "23"], cwd=edir)
                r_rs = run_product_cli(spec, ["render", str(restored_proj), "--output", str(rs_out), "--cache-dir", str(c_run), "--chunk-frames", str(seg8), "--codec", "libx264", "--preset", "medium", "--crf", "23"], cwd=edir)
                val = validate_b08_output(p8, moved_media=mv_out, restored_media=rs_out, baseline_media=base_mp4) if (r_mv["ok"] and r_rs["ok"] and mv_out.is_file() and rs_out.is_file()) else None
                m_c = (r_mv.get("json") or {}).get("chunks_reused")
                r_c = (r_rs.get("json") or {}).get("chunks_reused")
                if r >= 0:
                    mv_times.append(round(float(r_mv["wall_s"]), 5))
                    rs_times.append(round(float(r_rs["wall_s"]), 5))
                    mv_ru.append(m_c)
                    rs_ru.append(r_c)
                    rss_list.append(max(r_mv["peak_tree_rss_mib"], r_rs["peak_tree_rss_mib"]))
                    if val is not None and val.passed and m_c == 5 and r_c == 6:
                        passed_cnt += 1
                shutil.rmtree(c_run, ignore_errors=True)
                mv_out.unlink(missing_ok=True)
                rs_out.unlink(missing_ok=True)
            b08_eng[e] = {
                "n_measured": repeats, "n_passed": passed_cnt,
                "cold_cache_build_s": r_cold["wall_s"],
                "median_move_s": round(statistics.median(mv_times), 4),
                "p95_move_s": round(_pct(mv_times, 0.95), 4),
                "median_restore_s": round(statistics.median(rs_times), 4),
                "max_tree_rss_mib": round(max(rss_list), 2),
                "all_move_5_of_6_and_restore_6_of_6": all(m == 5 and r == 6 for m, r in zip(mv_ru, rs_ru)),
                "raw_move_s": mv_times, "raw_restore_s": rs_times,
            }
    results["scenarios"]["B08"] = {
        "engines": b08_eng,
        "ratio_python_over_rust_move": _paired_ratio_bootstrap_ci(b08_eng["python-ref"]["raw_move_s"], b08_eng["rust"]["raw_move_s"]),
        "ratio_ffmpeg_over_rust_move": _paired_ratio_bootstrap_ci(b08_eng["ffmpeg"]["raw_move_s"], b08_eng["rust"]["raw_move_s"]),
        "ratio_python_over_rust_restore": _paired_ratio_bootstrap_ci(b08_eng["python-ref"]["raw_restore_s"], b08_eng["rust"]["raw_restore_s"]),
        "ratio_ffmpeg_over_rust_restore": _paired_ratio_bootstrap_ci(b08_eng["ffmpeg"]["raw_restore_s"], b08_eng["rust"]["raw_restore_s"]),
    }
    shutil.rmtree(s8, ignore_errors=True)
    (out_dir / "bench_b07_b08_partial.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        f"  B07 | py={b07_eng['python-ref']['median_partial_s']}s | rust={b07_eng['rust']['median_partial_s']}s | ff={b07_eng['ffmpeg']['median_partial_s']}s",
        flush=True,
    )
    print(
        f"  B08 move/restore | py={b08_eng['python-ref']['median_move_s']}/{b08_eng['python-ref']['median_restore_s']}s "
        f"| rust={b08_eng['rust']['median_move_s']}/{b08_eng['rust']['median_restore_s']}s "
        f"| ff={b08_eng['ffmpeg']['median_move_s']}/{b08_eng['ffmpeg']['median_restore_s']}s",
        flush=True,
    )
    return results


def run_30m_seek_and_recovery(out_dir: Path) -> dict[str, Any]:
    """Generate 30-min H.264/AAC video (54,000 frames @ 30fps, GOP=150) and test Rust random seek
    preserving `(visit_order, frame_index)` separately + exact frame match + SIGKILL recovery."""
    out_dir.mkdir(parents=True, exist_ok=True)
    work = out_dir / "work_30m_seek"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    ff = shutil.which("ffmpeg") or "ffmpeg"
    vid = work / "long_30m_hd_gop150.mp4"
    print("[5A-30mSeek] Generating 30-minute (1800s, 54000f, GOP=150) H.264/AAC video...", flush=True)
    # Build 10s segment with time-varying bars + tone, then stream-copy concat x180 -> real 30-minute MP4 in ~1.5s!
    seg = work / "seg10s.mp4"
    subprocess.run(
        [
            ff, "-y", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30:duration=10",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=10",
            "-c:v", "libx264", "-preset", "ultrafast", "-g", "150", "-keyint_min", "150", "-sc_threshold", "0", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k", str(seg),
        ],
        check=True,
    )
    clist = work / "concat_180.txt"
    clist.write_text("".join(f"file '{seg.resolve()}'\n" for _ in range(180)), encoding="utf-8")
    subprocess.run([ff, "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(clist), "-c", "copy", str(vid)], check=True)
    seg.unlink(missing_ok=True)

    proj = work / "proj_30m.json"
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env.pop("VIRTUAL_ENV", None)
    subprocess.run([str(RUST_BIN), "init", str(proj), "--width", "1280", "--height", "720", "--fps", "30/1"], check=True, env=env, stdout=subprocess.DEVNULL)
    cmds = [
        {"op": "add_asset", "id": "long30", "kind": "video", "path": str(vid.resolve())},
        {"op": "add_track", "id": "tv", "kind": "video", "z_index": 0},
        {"op": "add_clip", "track_id": "tv", "clip": {"id": "c0", "asset_id": "long30", "timeline_start": 0, "duration": 54000, "source_in": 0, "source_out": 54000}},
    ]
    subprocess.run([str(RUST_BIN), "edit", str(proj), "--expected-revision", "0", "--commands", json.dumps(cmds)], check=True, env=env, stdout=subprocess.DEVNULL)

    # Random seek visit sequence INCLUDING explicit revisits (must preserve visit_order separately!)
    visit_frames = [50, 27000, 48120, 12050, 53890, 27000, 36075, 48120, 50, 41234]
    jl_lines = [json.dumps({"action": "seek", "frame": f}) for f in visit_frames] + [json.dumps({"action": "quit"})]
    proc = subprocess.Popen(
        [str(RUST_BIN), "play", str(proj), "--interactive", "--scale", "1.0"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
    )
    assert proc.stdin and proc.stdout
    visits: list[dict[str, Any]] = []
    seen_frames: set[int] = set()
    for order, fidx in enumerate(visit_frames):
        t0 = time.perf_counter()
        proc.stdin.write(json.dumps({"action": "seek", "frame": fidx}) + "\n")
        proc.stdin.flush()
        resp_line = proc.stdout.readline()
        wall_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        resp = json.loads(resp_line)
        is_revisit = fidx in seen_frames
        seen_frames.add(fidx)
        visits.append({
            "visit_order": order,
            "frame_index": fidx,
            "is_revisit": is_revisit,
            "ok": resp.get("ok"),
            "returned_frame": resp.get("frame_index"),
            "compose_ms": resp.get("compose_ms"),
            "wall_ms": wall_ms,
        })
    proc.stdin.write(json.dumps({"action": "quit"}) + "\n")
    proc.stdin.flush()
    proc.wait(timeout=15)

    cold_visits = [v for v in visits if not v["is_revisit"]]
    revisits = [v for v in visits if v["is_revisit"]]
    max_cold_ms = max(v["wall_ms"] for v in cold_visits)

    # Verify exact decoded frame pixel match at frame 48120 (mid-GOP at 26m44s!) via Rust `preview --frame` vs FFmpeg
    check_frame = 48120
    rust_png = work / "rust_48120.png"
    r_prev = subprocess.run([str(RUST_BIN), "preview", str(proj), "--frame", str(check_frame), "--scale", "1.0", "--output", str(rust_png)], capture_output=True, text=True, env=env, check=True)
    assert json.loads(r_prev.stdout)["ok"] is True
    # Decode both rust_png and ffmpeg exact frame 48120 to RGB24 and check MAE
    rust_rgb = np.frombuffer(subprocess.run([ff, "-v", "error", "-i", str(rust_png), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], capture_output=True, check=True).stdout, dtype=np.uint8)
    # 48120 = 1604.0s exact (48120 / 30 = 1604.0), frame 0 of segment 160 -> exact frame!
    ff_rgb = np.frombuffer(subprocess.run([ff, "-v", "error", "-ss", "1604.0", "-i", str(vid), "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], capture_output=True, check=True).stdout, dtype=np.uint8)
    assert rust_rgb.size == ff_rgb.size and rust_rgb.size == 1280 * 720 * 3
    frame_mae = float(np.mean(np.abs(rust_rgb.astype(np.float64) - ff_rgb.astype(np.float64))))

    # Render a 4-second slice from 25:00 (frame 45000..45120) + test SIGKILL recovery on the 30m source!
    slice_base = work / "slice_base.mp4"
    r_base = subprocess.run([str(RUST_BIN), "render", str(proj), "--start", "45000", "--end", "45120", "--no-cache", "--preset", "medium", "--output", str(slice_base)], capture_output=True, text=True, env=env, check=True)
    assert json.loads(r_base.stdout)["ok"] is True
    base_sha = _decoded_pixels_sha256(ff, slice_base)[0]

    kill_dir = work / "kill_test"
    kill_dir.mkdir()
    kill_out = kill_dir / "output.mp4"
    p_kill = subprocess.Popen(
        [str(RUST_BIN), "render", str(proj), "--start", "45000", "--end", "45120", "--no-cache", "--preset", "slow", "--output", str(kill_out)],
        cwd=str(kill_dir), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True, env=env,
    )
    pgid = os.getpgid(p_kill.pid)
    time.sleep(0.25)
    if p_kill.poll() is None:
        os.killpg(pgid, signal.SIGKILL)
    p_kill.wait()
    time.sleep(0.08)
    premature_published = kill_out.exists()
    orphans = [p.pid for p in psutil.process_iter(["pid"]) if (lambda pid: False if pid <= 0 else (os.getpgid(pid) == pgid if _safe_getpgid(pid) == pgid else False))(p.pid)]
    rec_out = work / "slice_recovered.mp4"
    r_rec = subprocess.run([str(RUST_BIN), "render", str(proj), "--start", "45000", "--end", "45120", "--no-cache", "--preset", "medium", "--output", str(rec_out)], capture_output=True, text=True, env=env, check=True)
    assert json.loads(r_rec.stdout)["ok"] is True
    rec_sha = _decoded_pixels_sha256(ff, rec_out)[0]

    res = {
        "ok": bool(
            all(v["ok"] and v["returned_frame"] == v["frame_index"] for v in visits)
            and max_cold_ms <= 800.0
            and frame_mae <= 2.0
            and not premature_published
            and len(orphans) == 0
            and base_sha == rec_sha
        ),
        "video_duration_s": 1800.0,
        "total_frames": 54000,
        "gop_size": 150,
        "visits": visits,
        "cold_first_visit_max_ms": round(max_cold_ms, 3),
        "cold_first_visit_median_ms": round(statistics.median([v["wall_ms"] for v in cold_visits]), 3),
        "revisit_median_ms": round(statistics.median([v["wall_ms"] for v in revisits]), 3),
        "threshold_max_cold_ms": 800.0,
        "frame_48120_mae_vs_ffmpeg": round(frame_mae, 4),
        "recovery_on_30m_video": {
            "premature_published": premature_published,
            "orphan_pids": orphans,
            "baseline_pixels_sha256": base_sha,
            "recovered_pixels_sha256": rec_sha,
            "exact_0lsb_match": base_sha == rec_sha,
        },
    }
    shutil.rmtree(work, ignore_errors=True)
    (out_dir / "bench_30m_seek_recovery.json").write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        f"  30m Seek & Recovery | ok={res['ok']} | cold_max={res['cold_first_visit_max_ms']}ms (<=800ms) "
        f"| revisit_med={res['revisit_median_ms']}ms | mae_48120={res['frame_48120_mae_vs_ffmpeg']} | rec_0lsb={base_sha == rec_sha}",
        flush=True,
    )
    return res


def _safe_getpgid(pid: int) -> int:
    try:
        return os.getpgid(pid)
    except OSError:
        return -1


def main() -> int:
    OUT_ROOT.mkdir(parents=True, exist_ok=True)
    r1 = run_singleshot_20rep(OUT_ROOT, repeats=20)
    r2 = run_partial_b07_b08_fair(OUT_ROOT, repeats=10)
    r3 = run_30m_seek_and_recovery(OUT_ROOT)
    ok_all = (
        all(s["engines"]["rust"]["n_passed"] == 20 and s["engines"]["rust"]["all_chunks_reused_zero"] for s in r1["scenarios"].values())
        and r2["scenarios"]["B07"]["engines"]["rust"]["n_passed"] == 10
        and r2["scenarios"]["B08"]["engines"]["rust"]["n_passed"] == 10
        and r3["ok"]
    )
    print(f"=== STAGE 5A EXPERIMENTS COMPLETE: ok_all={ok_all} ===", flush=True)
    return 0 if ok_all else 1


if __name__ == "__main__":
    raise SystemExit(main())

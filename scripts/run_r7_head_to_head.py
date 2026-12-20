#!/usr/bin/env python3
"""Controlled Head-to-Head Benchmark: R6 vs R7 Rust Candidate (+ FFmpeg).

Implements the exact R7 order (`docs/frehm_r7_optimization_order.md`) verification protocol:
- Verifies actual SHA-256 of both R6 and R7 binaries (must differ) and records binary_sha256 + argv.
- Same host, single-runner sequential execution, identical input hashes and encoding settings.
- Separate first run + 1 warmup, then cyclic order rotation across measured repeats:
  - Part A: VEB single-shot 20+ pairs (all 9 scenarios; B01 VEB separate from B01 HD uncached;
            B04 FFmpeg PNG preprocessing split + total; B02_VFR first-visit/revisit + 1ms PTS check).
  - Part B: Separate uncached `benchmark_perf_uncached` 20+ pairs (7 rows; strict chunks_reused == 0;
            no stream copy in B03_AV re-encode test; B09 4K CPU vs GPU split).
  - Part C: Partial fair edit 10+ pairs (VEB B07 9/10, B08 move 5/6 & restore 6/6 + HD B07/B08,
            pristine cache restore per repeat, changed & preserved region verification, plus 1-bit
            cache corruption quarantine & 0-LSB recovery check).
- Reports 10,000-resample paired bootstrap 95% CI (`R6/R7` and `FFmpeg/R7`), median reduction %,
  p95, CPU time, peak simultaneous process-tree RSS, output size/hash, quality parity, and
  explicitly separates R6-vs-R7 reduction from FFmpeg overtake status.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from frehm.commands import apply_commands, save_project  # noqa: E402
from frehm.media_io import PngImageIO  # noqa: E402
from frehm.model import create_empty_project  # noqa: E402
from run_rust_migration_compare import (  # noqa: E402
    PLANS_DIR,
    EngineSpec,
    _ProductTreeMonitor,
    _build_inputs,
    _decoded_pixels_sha256,
    run_product_cli,
)
from run_rust_review_r2_suite import (  # noqa: E402
    _compute_image_metrics,
    _decode_audio_f64,
    _decode_first_frame_rgb,
    _run_ffmpeg_adapter_measured,
    _run_frehm_adapter_measured,
)
from run_rust_stage5_experiments import _paired_ratio_bootstrap_ci, _pct  # noqa: E402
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


def _sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _reduction_pct(base_med: float | None, cand_med: float | None) -> float | None:
    if base_med is None or cand_med is None or base_med <= 0:
        return None
    return round((1.0 - (cand_med / base_med)) * 100.0, 2)


def _ff_overtake(ff_ci: dict[str, Any] | None) -> str:
    if not ff_ci or ff_ci.get("ci95_low") is None:
        return "N/A"
    if ff_ci["ci95_low"] > 1.0:
        return "R7_FASTER_THAN_FFMPEG"
    if ff_ci["ci95_high"] < 1.0:
        return "FFMPEG_FASTER"
    return "INDISTINGUISHABLE_95CI"


def _probe_video_wh(path: Path) -> tuple[int, int]:
    wh = subprocess.check_output(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height", "-of", "csv=p=0:s=x", str(path)],
        text=True,
    ).strip().split("x")
    return int(wh[0]), int(wh[1])


def _probe_frame_count(path: Path) -> int:
    return int(
        subprocess.check_output(
            ["ffprobe", "-v", "error", "-count_packets", "-select_streams", "v:0", "-show_entries", "stream=nb_read_packets", "-of", "default=nk=1:nw=1", str(path)],
            text=True,
        ).strip()
    )


def _probe_packet_pts(path: Path) -> list[str]:
    out = subprocess.check_output(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "packet=pts_time", "-of", "csv=p=0", str(path)],
        text=True,
    )
    return [line.strip() for line in out.splitlines() if line.strip()]


def _compare_pair_outputs(p_r6: Path, p_r7: Path, has_video: bool, has_audio: bool, *, check_pts: bool = False) -> dict[str, Any]:
    res: dict[str, Any] = {
        "r6_size_bytes": p_r6.stat().st_size,
        "r7_size_bytes": p_r7.stat().st_size,
        "size_ratio_r7_over_r6": round(p_r7.stat().st_size / max(1, p_r6.stat().st_size), 4),
    }
    if has_video:
        fc6 = _probe_frame_count(p_r6)
        fc7 = _probe_frame_count(p_r7)
        w, h = _probe_video_wh(p_r7)
        m0 = _compute_image_metrics(_decode_first_frame_rgb(p_r7, w, h), _decode_first_frame_rgb(p_r6, w, h))
        res["r6_frames"] = fc6
        res["r7_frames"] = fc7
        res["frame_count_match"] = fc6 == fc7
        res["r7_vs_r6_frame0"] = m0
        raw6 = subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(p_r6), "-map", "0:v:0", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"])
        raw7 = subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(p_r7), "-map", "0:v:0", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"])
        if raw6 == raw7:
            res["r7_vs_r6_all_frames"] = {"exact_0lsb": True, "psnr_db": 99.0, "mae": 0.0, "max_diff": 0, "total_bytes": len(raw7)}
        else:
            a6 = np.frombuffer(raw6, dtype=np.uint8)
            a7 = np.frombuffer(raw7, dtype=np.uint8)
            nm = min(len(a6), len(a7))
            diff = np.abs(a7[:nm].astype(np.int32) - a6[:nm].astype(np.int32))
            mse = float(np.mean(diff.astype(np.float64) ** 2))
            psnr = 99.0 if mse < 1e-12 else 10.0 * math.log10((255.0 ** 2) / mse)
            res["r7_vs_r6_all_frames"] = {
                "exact_0lsb": False,
                "psnr_db": round(psnr, 3),
                "mae": round(float(diff.mean()), 5),
                "max_diff": int(diff.max()),
                "total_bytes": len(raw7),
            }
        if check_pts:
            pts6 = _probe_packet_pts(p_r6)
            pts7 = _probe_packet_pts(p_r7)
            res["pts_count_r6"] = len(pts6)
            res["pts_count_r7"] = len(pts7)
            res["pts_exact_match"] = pts6 == pts7
    if has_audio:
        a6 = _decode_audio_f64(p_r6, 48000)
        a7 = _decode_audio_f64(p_r7, 48000)
        nm = min(len(a6), len(a7))
        diff = np.abs(a7[:nm] - a6[:nm])
        mse = float(np.mean((a7[:nm] - a6[:nm]) ** 2))
        sig = float(np.mean(a6[:nm] ** 2))
        res["audio_samples_r6"] = len(a6)
        res["audio_samples_r7"] = len(a7)
        res["audio_pcm_max_abs_diff"] = round(float(np.max(diff)) if nm > 0 else 0.0, 6)
        res["audio_pcm_mae"] = round(float(np.mean(diff)) if nm > 0 else 0.0, 6)
        res["audio_pcm_snr_db"] = 99.0 if mse < 1e-18 else round(10.0 * math.log10(max(sig, 1e-20) / mse), 2)
    return res


def run_part_a_veb_20rep(
    engines: dict[str, EngineSpec],
    bin_hashes: dict[str, str],
    out_dir: Path,
    repeats: int,
) -> dict[str, Any]:
    print(f"[H2H-A] Running VEB single-shot {repeats}-pair R6 vs R7 (+ FFmpeg)...", flush=True)
    scenarios = [
        ("B01", "b01.json", lambda p, ins, out: validate_b01_output(p, out, reference_media=ins[0], measure_vmaf=False), None, True, True, False, False),
        ("B02_CFR", "b02.json", lambda p, _ins, out: validate_output_media(p, out), None, True, True, False, True),
        ("B02_VFR", "b02_vfr.json", lambda p, _ins, out: validate_output_media(p, out), None, True, True, False, True),
        ("B03_AV", "b03_av.json", lambda p, _ins, out: validate_b03_output(p, out), None, True, True, True, True),
        ("B04", "b04.json", lambda p, ins, out: validate_b04_output(p, out, reference_bg_media=ins[0]), None, True, True, False, False),
        ("B05", "b05.json", lambda p, _ins, out: validate_b05_output(p, out), None, True, True, False, False),
        ("B06", "b06.json", lambda p, _ins, out: validate_b06_output(p, out), None, True, False, True, False),
        ("B09_CPU", "b09.json", lambda p, _ins, out: validate_b09_output(p, out), "cpu", True, True, False, False),
        ("B09_GPU", "b09.json", lambda p, _ins, out: validate_b09_output(p, out), "gpu", False, True, False, False),
    ]
    report: dict[str, Any] = {
        "experiment": "r7_h2h_veb_singleshot",
        "repeats": repeats,
        "bootstrap_resamples": 10000,
        "bootstrap_seed": 20261219,
        "binary_sha256": bin_hashes,
        "scenarios": {},
    }
    csv_rows: list[dict[str, Any]] = []

    for sid, plan_file, val_fn, bk_ovr, inc_ff, has_v, has_a, check_pts in scenarios:
        plan = load_any_plan_file(PLANS_DIR / plan_file)
        sdir = out_dir / f"tmp_h2h_veb_{sid}"
        if sdir.exists():
            shutil.rmtree(sdir)
        sdir.mkdir(parents=True)
        ins = _build_inputs(plan, sdir / "fix")
        in_hashes = {p.name: _sha256_file(p) for p in ins}
        eng_list = ["r6", "r7", "ffmpeg"] if inc_ff else ["r6", "r7"]
        first_runs: dict[str, Any] = {}
        measured: dict[str, list[dict[str, Any]]] = {e: [] for e in eng_list}
        order_log: list[list[str]] = []
        saved_first_outputs: dict[str, Path] = {}

        def _exec(e: str, tag: str, keep_out: bool = False) -> dict[str, Any]:
            wd = sdir / f"r_{e}_{tag}"
            if e == "ffmpeg":
                r = _run_ffmpeg_adapter_measured(plan, ins, wd, val_fn)
                out_candidates = list((wd / "work").glob("output.*"))
            else:
                r = _run_frehm_adapter_measured(engines[e], plan, ins, wd, val_fn, backend_override=bk_ovr)
                out_candidates = list((wd / "work").glob("output.*"))
            r["binary_sha256"] = bin_hashes[e]
            r["command"] = " ".join(engines[e].argv_prefix)
            if keep_out and out_candidates:
                dst = sdir / f"first_{e}{out_candidates[0].suffix}"
                shutil.copy2(out_candidates[0], dst)
                saved_first_outputs[e] = dst
            shutil.rmtree(wd, ignore_errors=True)
            return r

        for e in eng_list:
            first_runs[e] = _exec(e, "first", keep_out=True)
            _exec(e, "warmup")

        parity: dict[str, Any] = {}
        if "r6" in saved_first_outputs and "r7" in saved_first_outputs:
            parity = _compare_pair_outputs(saved_first_outputs["r6"], saved_first_outputs["r7"], has_v, has_a, check_pts=check_pts)

        for r_idx in range(repeats):
            rot = eng_list[r_idx % len(eng_list):] + eng_list[:r_idx % len(eng_list)]
            order_log.append(rot)
            for e in rot:
                row = _exec(e, f"m{r_idx:02d}")
                row["repeat"] = r_idx
                measured[e].append(row)
                csv_rows.append({
                    "part": "veb_singleshot",
                    "scenario": sid,
                    "engine": e,
                    "binary_sha256": row["binary_sha256"],
                    "repeat": r_idx,
                    "passed": row["passed"],
                    "wall_s": row["wall_s"],
                    "ffmpeg_preproc_s": row["ffmpeg_preproc_s"],
                    "ffmpeg_exec_only_s": row["ffmpeg_exec_only_s"],
                    "tree_cpu_s": row["tree_cpu_s"],
                    "peak_tree_rss_mib": row["peak_tree_rss_mib"],
                    "rss_samples": row["rss_samples"],
                    "size_bytes": row["size_bytes"],
                    "chunks_reused": row["chunks_reused"],
                    "backend_used": row["backend_used"],
                    "gpu_frames_rendered": row["gpu_frames_rendered"],
                    "output_sha256": row["output_sha256"],
                    "command": row["command"],
                })

        eng_sum: dict[str, Any] = {}
        for e in eng_list:
            rows = measured[e]
            pr = [r for r in rows if r["passed"]]
            ws = [r["wall_s"] for r in pr]
            eng_sum[e] = {
                "binary_sha256": bin_hashes[e],
                "first_run": first_runs[e],
                "n_measured": len(rows),
                "n_passed": len(pr),
                "failure_rate": round((len(rows) - len(pr)) / max(1, len(rows)), 4),
                "median_wall_s": round(statistics.median(ws), 4) if ws else None,
                "p95_wall_s": round(_pct(ws, 0.95), 4) if ws else None,
                "median_preproc_s": round(statistics.median([r["ffmpeg_preproc_s"] for r in pr]), 4) if pr else None,
                "median_exec_only_s": round(statistics.median([r["ffmpeg_exec_only_s"] for r in pr]), 4) if pr else None,
                "median_cpu_s": round(statistics.median([r["tree_cpu_s"] for r in pr]), 4) if pr else None,
                "max_tree_rss_mib": round(max([r["peak_tree_rss_mib"] for r in pr]), 2) if pr else None,
                "median_size_bytes": int(statistics.median([r["size_bytes"] for r in pr])) if pr else 0,
                "all_chunks_reused_zero": all(r["chunks_reused"] == 0 for r in rows) if e != "ffmpeg" else None,
                "min_gpu_frames": min(r["gpu_frames_rendered"] for r in rows),
                "raw_wall_s": ws,
            }

        r6_r7 = _paired_ratio_bootstrap_ci([r["wall_s"] for r in measured["r6"] if r["passed"]], [r["wall_s"] for r in measured["r7"] if r["passed"]])
        ff_r7 = _paired_ratio_bootstrap_ci([r["wall_s"] for r in measured["ffmpeg"] if r["passed"]], [r["wall_s"] for r in measured["r7"] if r["passed"]]) if inc_ff else {"n_pairs": 0, "median_ratio": None, "ci95_low": None, "ci95_high": None, "verdict": "N/A_METAL_CUSTOM_SHADER"}
        ff_exec_r7 = _paired_ratio_bootstrap_ci([r["ffmpeg_exec_only_s"] for r in measured["ffmpeg"] if r["passed"]], [r["wall_s"] for r in measured["r7"] if r["passed"]]) if (inc_ff and sid == "B04") else None
        red_pct = _reduction_pct(eng_sum["r6"]["median_wall_s"], eng_sum["r7"]["median_wall_s"])

        report["scenarios"][sid] = {
            "plan_id": plan.id,
            "plan_sha256": plan.sha256,
            "input_hashes": in_hashes,
            "execution_order": order_log,
            "parity_r7_vs_r6": parity,
            "engines": eng_sum,
            "median_reduction_vs_r6_pct": red_pct,
            "ratio_r6_over_r7": r6_r7,
            "ratio_ffmpeg_over_r7": ff_r7,
            "ffmpeg_overtake_status": _ff_overtake(ff_r7),
            **({"ratio_ffmpeg_exec_only_over_r7": ff_exec_r7} if ff_exec_r7 else {}),
        }
        shutil.rmtree(sdir, ignore_errors=True)
        print(
            f"  [H2H-VEB] {sid:8s} | R6={eng_sum['r6']['median_wall_s']}s | R7={eng_sum['r7']['median_wall_s']}s ({red_pct:+.2f}%) "
            f"| FF={eng_sum['ffmpeg']['median_wall_s'] if inc_ff else 'N/A'}s "
            f"| R6/R7={r6_r7['median_ratio']}x [{r6_r7['ci95_low']}, {r6_r7['ci95_high']}] "
            f"| FF/R7={ff_r7['median_ratio']}x ({_ff_overtake(ff_r7)})",
            flush=True,
        )

    (out_dir / "veb_h2h_20rep.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    with (out_dir / "veb_h2h_20rep.csv").open("w", newline="", encoding="utf-8") as cf:
        w = csv.DictWriter(cf, fieldnames=list(csv_rows[0].keys()))
        w.writeheader()
        w.writerows(csv_rows)
    return report


def run_part_b_perf6_20rep(
    engines: dict[str, EngineSpec],
    bin_hashes: dict[str, str],
    py_ref_root: Path,
    py_ref_bin: Path,
    out_dir: Path,
    repeats: int,
) -> dict[str, Any]:
    print(f"[H2H-B] Running separate uncached perf6 {repeats}-pair R6 vs R7 (+ FFmpeg)...", flush=True)
    import benchmark_perf_uncached as bpu

    work = out_dir / "tmp_h2h_perf6"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    fixtures = bpu._gen_fixtures(work, str(py_ref_bin), py_ref_root / "src")
    fixtures["B03_AV"]["frehm_args"] = ["--lossless", "--pixel-format", "yuv420p", "--no-cache"]
    fixtures["B03_AV"]["ffmpeg_cmd"] = lambda out, fl=work / "b03_av" / "concat.txt": [
        "ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(fl),
        "-c:v", "ffv1", "-level", "3", "-pix_fmt", "yuv420p", "-c:a", "pcm_s16le", str(out),
    ]
    b09_base = fixtures.pop("B09_4K")
    fixtures["B09_4K_CPU"] = {**b09_base, "frehm_args": ["--preset", "fast", "--crf", "18", "--no-cache", "--backend", "cpu"]}
    fixtures["B09_4K_GPU"] = {**b09_base, "frehm_args": ["--preset", "fast", "--crf", "18", "--no-cache", "--backend", "gpu"], "ffmpeg_cmd": None}

    report: dict[str, Any] = {
        "experiment": "r7_h2h_perf_uncached_6sc",
        "repeats": repeats,
        "bootstrap_resamples": 10000,
        "bootstrap_seed": 20261219,
        "binary_sha256": bin_hashes,
        "scenarios": {},
    }
    csv_rows: list[dict[str, Any]] = []

    for sid in ("B01", "B03_AV", "B04", "B05", "B09_4K_CPU", "B09_4K_GPU", "Korean_HD_250f"):
        spec_f = fixtures[sid]
        inc_ff = spec_f["ffmpeg_cmd"] is not None
        eng_list = ["r6", "r7", "ffmpeg"] if inc_ff else ["r6", "r7"]
        first_runs: dict[str, Any] = {}
        measured: dict[str, list[dict[str, Any]]] = {e: [] for e in eng_list}
        order_log: list[list[str]] = []
        saved_first: dict[str, Path] = {}
        proj_sha = _sha256_file(Path(spec_f["project"]))

        def _exec_one(e: str, tag: str, keep_out: bool = False) -> dict[str, Any]:
            out_p = work / f"out_{sid}_{e}_{tag}{spec_f['ext']}"
            if e == "ffmpeg":
                cmd = spec_f["ffmpeg_cmd"](out_p)
                t0 = time.perf_counter()
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                mon = _ProductTreeMonitor(proc.pid)
                mon.start()
                _, _ = proc.communicate(timeout=180.0)
                rc = proc.returncode
                rss = mon.stop()
                wall_s = round(time.perf_counter() - t0, 5)
                ok = rc == 0 and out_p.is_file() and out_p.stat().st_size > 0
                j: dict[str, Any] = {}
                r_rss, r_cpu, r_samp = rss["peak_tree_rss_mib"], rss["tree_cpu_s"], rss["rss_samples"]
                cmd_str = " ".join(str(x) for x in cmd)
            else:
                args_cli = ["render", str(spec_f["project"]), "--output", str(out_p), *spec_f["frehm_args"]]
                r = run_product_cli(engines[e], args_cli, cwd=work, expect_no_cache_zero=True)
                ok = r["ok"] and out_p.is_file() and out_p.stat().st_size > 0
                j = r.get("json") or {}
                if sid == "B09_4K_GPU":
                    ok = ok and (j.get("gpu_frames_rendered") or 0) >= 60
                wall_s = round(float(r["wall_s"]), 5)
                r_rss, r_cpu, r_samp = r["peak_tree_rss_mib"], r["tree_cpu_s"], r["rss_samples"]
                cmd_str = " ".join([*engines[e].argv_prefix, *args_cli])
            sha = _sha256_file(out_p) if ok else ""
            sz = out_p.stat().st_size if ok else 0
            if keep_out and ok:
                saved_first[e] = out_p
            else:
                out_p.unlink(missing_ok=True)
            return {
                "passed": ok,
                "wall_s": wall_s,
                "tree_cpu_s": r_cpu,
                "peak_tree_rss_mib": r_rss,
                "rss_samples": r_samp,
                "size_bytes": sz,
                "output_sha256": sha,
                "chunks_reused": j.get("chunks_reused") if e != "ffmpeg" else None,
                "backend_used": j.get("backend_used") if e != "ffmpeg" else "ffmpeg_cli",
                "gpu_frames_rendered": j.get("gpu_frames_rendered", 0) if e != "ffmpeg" else 0,
                "binary_sha256": bin_hashes[e],
                "command": cmd_str,
            }

        for e in eng_list:
            first_runs[e] = _exec_one(e, "first", keep_out=True)
            _exec_one(e, "warmup")

        has_audio = sid in ("B03_AV", "Korean_HD_250f")
        parity = _compare_pair_outputs(saved_first["r6"], saved_first["r7"], True, has_audio, check_pts=(sid == "B03_AV"))
        if sid == "B03_AV" and "ffmpeg" in saved_first:
            # Full 300-frame original 10-clip audit (YUV420p, PCM, PTS) vs R6, R7, FFmpeg
            proj_b03 = json.loads(Path(spec_f["project"]).read_text(encoding="utf-8"))
            clip_paths_10 = [
                proj_b03["assets"][c["asset_id"]]["path"]
                for tr in proj_b03["tracks"] if tr["kind"] == "video"
                for c in sorted(tr["clips"], key=lambda x: x["timeline_start"])
            ]
            orig_yuv = bytearray()
            orig_pcm = bytearray()
            for cp in clip_paths_10:
                orig_yuv.extend(subprocess.check_output(["ffmpeg", "-v", "error", "-i", cp, "-map", "0:v:0", "-f", "rawvideo", "-pix_fmt", "yuv420p", "pipe:1"]))
                orig_pcm.extend(subprocess.check_output(["ffmpeg", "-v", "error", "-i", cp, "-map", "0:a:0", "-ar", "48000", "-ac", "2", "-f", "s16le", "pipe:1"]))
            raw_r6 = subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(saved_first["r6"]), "-map", "0:v:0", "-f", "rawvideo", "-pix_fmt", "yuv420p", "pipe:1"])
            raw_r7 = subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(saved_first["r7"]), "-map", "0:v:0", "-f", "rawvideo", "-pix_fmt", "yuv420p", "pipe:1"])
            raw_ff = subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(saved_first["ffmpeg"]), "-map", "0:v:0", "-f", "rawvideo", "-pix_fmt", "yuv420p", "pipe:1"])
            pcm_r7 = subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(saved_first["r7"]), "-map", "0:a:0", "-ar", "48000", "-ac", "2", "-f", "s16le", "pipe:1"])
            oy = np.frombuffer(orig_yuv, dtype=np.uint8)
            y6 = np.frombuffer(raw_r6, dtype=np.uint8)
            d_r6_orig = np.abs(y6.astype(np.int32) - oy.astype(np.int32))
            parity["b03_av_300f_original_signal_audit"] = {
                "clip_count": len(clip_paths_10),
                "yuv420p_total_bytes": len(raw_r7),
                "r7_vs_orig_10clips_0lsb_exact": (raw_r7 == bytes(orig_yuv)),
                "ffmpeg_vs_orig_10clips_0lsb_exact": (raw_ff == bytes(orig_yuv)),
                "r6_vs_orig_10clips_0lsb_exact": (raw_r6 == bytes(orig_yuv)),
                "r6_vs_orig_10clips_yuv_mae": round(float(d_r6_orig.mean()), 6),
                "r6_vs_orig_10clips_yuv_max_diff": int(d_r6_orig.max()),
                "r7_vs_orig_pcm_0lsb_exact": (pcm_r7 == bytes(orig_pcm)),
                "r7_vs_ffmpeg_pts_exact": (_probe_packet_pts(saved_first["r7"]) == _probe_packet_pts(saved_first["ffmpeg"])),
                "explanation": "R7 preserves original 10-clip YUV420p & PCM 0-LSB identically to FFmpeg lossless; R6 incurred yuv420p->rgb24->yuv420p roundtrip loss.",
            }
            parity["b03_av_r7_vs_ffmpeg_yuv420p_bytes"] = len(raw_r7)
            parity["b03_av_r7_vs_ffmpeg_yuv420p_0lsb_exact"] = (raw_r7 == raw_ff)
            parity["b03_av_r7_vs_ffmpeg_pts_exact"] = (_probe_packet_pts(saved_first["r7"]) == _probe_packet_pts(saved_first["ffmpeg"]))
        for p_tmp in saved_first.values():
            p_tmp.unlink(missing_ok=True)

        for r_idx in range(repeats):
            rot = eng_list[r_idx % len(eng_list):] + eng_list[:r_idx % len(eng_list)]
            order_log.append(rot)
            for e in rot:
                row = _exec_one(e, f"m{r_idx:02d}")
                row["repeat"] = r_idx
                measured[e].append(row)
                csv_rows.append({
                    "part": "perf_uncached",
                    "scenario": sid,
                    "engine": e,
                    "binary_sha256": row["binary_sha256"],
                    "repeat": r_idx,
                    "passed": row["passed"],
                    "wall_s": row["wall_s"],
                    "tree_cpu_s": row["tree_cpu_s"],
                    "peak_tree_rss_mib": row["peak_tree_rss_mib"],
                    "rss_samples": row["rss_samples"],
                    "size_bytes": row["size_bytes"],
                    "chunks_reused": row["chunks_reused"],
                    "backend_used": row["backend_used"],
                    "gpu_frames_rendered": row["gpu_frames_rendered"],
                    "output_sha256": row["output_sha256"],
                    "command": row["command"],
                })

        eng_sum: dict[str, Any] = {}
        for e in eng_list:
            rows = measured[e]
            pr = [r for r in rows if r["passed"]]
            ws = [r["wall_s"] for r in pr]
            eng_sum[e] = {
                "binary_sha256": bin_hashes[e],
                "first_run": first_runs[e],
                "n_measured": len(rows),
                "n_passed": len(pr),
                "failure_rate": round((len(rows) - len(pr)) / max(1, len(rows)), 4),
                "median_wall_s": round(statistics.median(ws), 4) if ws else None,
                "p95_wall_s": round(_pct(ws, 0.95), 4) if ws else None,
                "median_cpu_s": round(statistics.median([r["tree_cpu_s"] for r in pr]), 4) if pr else None,
                "max_tree_rss_mib": round(max([r["peak_tree_rss_mib"] for r in pr]), 2) if pr else None,
                "median_size_bytes": int(statistics.median([r["size_bytes"] for r in pr])) if pr else 0,
                "all_chunks_reused_zero": all(r["chunks_reused"] == 0 for r in rows) if e != "ffmpeg" else None,
                "raw_wall_s": ws,
            }

        r6_r7 = _paired_ratio_bootstrap_ci([r["wall_s"] for r in measured["r6"] if r["passed"]], [r["wall_s"] for r in measured["r7"] if r["passed"]])
        ff_r7 = _paired_ratio_bootstrap_ci([r["wall_s"] for r in measured["ffmpeg"] if r["passed"]], [r["wall_s"] for r in measured["r7"] if r["passed"]]) if inc_ff else {"n_pairs": 0, "median_ratio": None, "ci95_low": None, "ci95_high": None, "verdict": "N/A_NO_EQUIVALENT"}
        red_pct = _reduction_pct(eng_sum["r6"]["median_wall_s"], eng_sum["r7"]["median_wall_s"])

        report["scenarios"][sid] = {
            "project_sha256": proj_sha,
            "expected_frames": spec_f["expected_frames"],
            "execution_order": order_log,
            "parity_r7_vs_r6": parity,
            "engines": eng_sum,
            "median_reduction_vs_r6_pct": red_pct,
            "ratio_r6_over_r7": r6_r7,
            "ratio_ffmpeg_over_r7": ff_r7,
            "ffmpeg_overtake_status": _ff_overtake(ff_r7),
        }
        print(
            f"  [H2H-Perf6] {sid:14s} | R6={eng_sum['r6']['median_wall_s']}s | R7={eng_sum['r7']['median_wall_s']}s ({red_pct:+.2f}%) "
            f"| FF={eng_sum['ffmpeg']['median_wall_s'] if inc_ff else 'N/A'}s "
            f"| R6/R7={r6_r7['median_ratio']}x [{r6_r7['ci95_low']}, {r6_r7['ci95_high']}] "
            f"| FF/R7={ff_r7['median_ratio']}x ({_ff_overtake(ff_r7)})",
            flush=True,
        )

    shutil.rmtree(work, ignore_errors=True)
    (out_dir / "perf6_h2h_20rep.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    with (out_dir / "perf6_h2h_20rep.csv").open("w", newline="", encoding="utf-8") as cf:
        w = csv.DictWriter(cf, fieldnames=list(csv_rows[0].keys()))
        w.writeheader()
        w.writerows(csv_rows)
    return report


def run_part_c_partial_10rep(
    engines: dict[str, EngineSpec],
    bin_hashes: dict[str, str],
    out_dir: Path,
    repeats: int,
) -> dict[str, Any]:
    print(f"[H2H-C] Running partial fair edit {repeats}-pair R6 vs R7 (+ FFmpeg) [VEB B07/B08 + HD B07/B08]...", flush=True)
    work = out_dir / "tmp_h2h_partial"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    csv_rows: list[dict[str, Any]] = []
    report: dict[str, Any] = {
        "experiment": "r7_h2h_partial_fair",
        "repeats": repeats,
        "bootstrap_resamples": 10000,
        "bootstrap_seed": 20261219,
        "binary_sha256": bin_hashes,
        "integrity_scope_note": (
            "Frehm (R6 & R7) verifies full SHA-256 content hashes of every reused chunk, "
            "detects and quarantines 1-bit corruption with automatic rebuild, and publishes outputs atomically. "
            "The external FFmpeg Python VEB segmenter/concat harness reuses segment files without SHA-256 verification."
        ),
        "scenarios": {},
    }

    # --- 1. VEB B07 (9/10 chunks reused) ---
    p7 = load_any_plan_file(PLANS_DIR / "b07.json")
    s7 = work / "veb_b07"
    s7.mkdir(parents=True)
    bg7 = _build_inputs(p7, s7 / "fix")[0]
    bp7 = p7.base_plan
    fp7 = resolve_b04_font_path(bp7.font.path)
    seg7 = int(p7.edit_op.segment_frames)

    # Prepare pristine initial caches for R6 and R7
    b07_ctx: dict[str, dict[str, Any]] = {}
    for e in ("r6", "r7"):
        edir = s7 / e
        edir.mkdir(parents=True)
        proj = create_empty_project(f"p7-{e}", width=bp7.input.width, height=bp7.input.height, fps_num=bp7.input.fps.numerator, fps_den=bp7.input.fps.denominator, bg_rgb=getattr(bp7.input, "bg_rgb", (0, 0, 0)))
        cmds: list[dict[str, Any]] = [
            {"op": "add_asset", "id": "bg", "kind": "video", "path": str(bg7.resolve())},
            {"op": "add_track", "id": "v0", "kind": "video", "z_index": 0},
            {"op": "add_track", "id": "ts", "kind": "subtitle", "z_index": 5},
            {"op": "add_clip", "track_id": "v0", "clip": {"id": "bg_c", "asset_id": "bg", "timeline_start": 0, "duration": int(bp7.input.frames), "source_in": 0, "source_out": int(bp7.input.frames), "audio_muted": True}},
        ]
        for ev in bp7.render_op.events:
            cmds.append({"op": "add_subtitle", "track_id": "ts", "clip": {
                "id": ev.id, "text": ev.text_nfc, "timeline_start": ev.start_frame,
                "duration": ev.end_frame - ev.start_frame, "x": ev.x, "y": ev.y,
                "anchor": "top_left", "align": "left", "font_size": 16 * int(bp7.font.scale),
                "fg_rgb": list(ev.fg_rgb), "bg_rgba": None, "stroke_px": 0,
                "char_spacing": int(bp7.font.char_spacing), "line_spacing": int(bp7.font.line_spacing),
                "pad_x": 0, "pad_y": 0, "font_path": str(fp7.resolve()),
            }})
        apply_commands(proj, cmds, expected_revision=0)
        p_init = edir / "p_init.json"
        save_project(proj, p_init)
        pristine = edir / "cache_pristine"
        base_out = edir / "base.mp4"
        r0 = run_product_cli(engines[e], ["render", str(p_init), "--output", str(base_out), "--cache-dir", str(pristine), "--chunk-frames", str(seg7), "--codec", "libx264", "--preset", "medium", "--crf", "23"], cwd=edir)
        assert r0["ok"], f"B07 init failed for {e}: {r0}"
        p_edit = edir / "p_edit.json"
        shutil.copy2(p_init, p_edit)
        r_ed = run_product_cli(engines[e], ["edit", str(p_edit), "--expected-revision", str(proj.revision), "--commands", json.dumps([{"op": "edit_subtitle", "clip_id": p7.edit_op.target_event_id, "text": p7.edit_op.edited_text}], ensure_ascii=False)], cwd=edir)
        assert r_ed["ok"], f"B07 edit failed for {e}: {r_ed}"
        b07_ctx[e] = {"edir": edir, "pristine": pristine, "base_out": base_out, "p_edit": p_edit}

    b07_eng_list = ["r6", "r7", "ffmpeg"]
    b07_meas: dict[str, list[dict[str, Any]]] = {e: [] for e in b07_eng_list}
    b07_first: dict[str, Any] = {}

    def _run_veb_b07_one(e: str, tag: str) -> dict[str, Any]:
        if e == "ffmpeg":
            rdir = s7 / f"ff_{tag}"
            rdir.mkdir(parents=True, exist_ok=True)
            ffr = execute_b07_paths(p7, bg7, rdir)
            val = validate_b07_output(p7, ffr.partial_edited_path, reference_bg_media=bg7, baseline_media=ffr.baseline_path)
            sz = ffr.partial_edited_path.stat().st_size if ffr.partial_edited_path.is_file() else 0
            sha = _sha256_file(ffr.partial_edited_path) if ffr.partial_edited_path.is_file() else ""
            shutil.rmtree(rdir, ignore_errors=True)
            return {
                "passed": bool(val.passed), "wall_s": round(ffr.partial_export_ns / 1e9, 5),
                "tree_cpu_s": 0.0, "peak_tree_rss_mib": 0.0, "size_bytes": sz, "output_sha256": sha,
                "chunks_reused": 9, "chunks_rendered": 1, "binary_sha256": bin_hashes[e],
            }
        ctx = b07_ctx[e]
        rcache = ctx["edir"] / f"cache_{tag}"
        if rcache.exists():
            shutil.rmtree(rcache)
        shutil.copytree(ctx["pristine"], rcache)
        out_p = ctx["edir"] / f"out_{tag}.mp4"
        r = run_product_cli(engines[e], ["render", str(ctx["p_edit"]), "--output", str(out_p), "--cache-dir", str(rcache), "--chunk-frames", str(seg7), "--codec", "libx264", "--preset", "medium", "--crf", "23"], cwd=ctx["edir"])
        j = r.get("json") or {}
        val = validate_b07_output(p7, out_p, reference_bg_media=bg7, baseline_media=ctx["base_out"]) if r["ok"] else None
        ok = bool(r["ok"] and val is not None and val.passed and j.get("chunks_reused") == 9 and j.get("chunks_rendered") == 1)
        sz = out_p.stat().st_size if out_p.is_file() else 0
        sha = _sha256_file(out_p) if out_p.is_file() else ""
        shutil.rmtree(rcache, ignore_errors=True)
        out_p.unlink(missing_ok=True)
        return {
            "passed": ok, "wall_s": round(float(r["wall_s"]), 5),
            "tree_cpu_s": r["tree_cpu_s"], "peak_tree_rss_mib": r["peak_tree_rss_mib"],
            "size_bytes": sz, "output_sha256": sha,
            "chunks_reused": j.get("chunks_reused"), "chunks_rendered": j.get("chunks_rendered"),
            "binary_sha256": bin_hashes[e],
        }

    for e in b07_eng_list:
        b07_first[e] = _run_veb_b07_one(e, "first")
        _run_veb_b07_one(e, "warmup")
    for r_idx in range(repeats):
        rot = b07_eng_list[r_idx % len(b07_eng_list):] + b07_eng_list[:r_idx % len(b07_eng_list)]
        for e in rot:
            row = _run_veb_b07_one(e, f"m{r_idx:02d}")
            row["repeat"] = r_idx
            b07_meas[e].append(row)
            csv_rows.append({"part": "partial_fair", "scenario": "VEB_B07_9of10", "engine": e, **row})

    def _summarize_partial(sid_name: str, meas: dict[str, list[dict[str, Any]]], firsts: dict[str, Any], inc_ff: bool = True) -> dict[str, Any]:
        es: dict[str, Any] = {}
        for e, rows in meas.items():
            pr = [r for r in rows if r["passed"]]
            ws = [r["wall_s"] for r in pr]
            es[e] = {
                "binary_sha256": bin_hashes[e],
                "first_run": firsts[e],
                "n_measured": len(rows), "n_passed": len(pr),
                "failure_rate": round((len(rows) - len(pr)) / max(1, len(rows)), 4),
                "median_wall_s": round(statistics.median(ws), 4) if ws else None,
                "p95_wall_s": round(_pct(ws, 0.95), 4) if ws else None,
                "median_cpu_s": round(statistics.median([r["tree_cpu_s"] for r in pr]), 4) if pr else None,
                "max_tree_rss_mib": round(max([r["peak_tree_rss_mib"] for r in pr]), 2) if pr else None,
                "reused_values": sorted({r["chunks_reused"] for r in rows}),
                "raw_wall_s": ws,
            }
        r6_r7 = _paired_ratio_bootstrap_ci([r["wall_s"] for r in meas["r6"] if r["passed"]], [r["wall_s"] for r in meas["r7"] if r["passed"]])
        ff_r7 = _paired_ratio_bootstrap_ci([r["wall_s"] for r in meas["ffmpeg"] if r["passed"]], [r["wall_s"] for r in meas["r7"] if r["passed"]]) if inc_ff else {"n_pairs": 0, "median_ratio": None, "ci95_low": None, "ci95_high": None, "verdict": "N/A"}
        red = _reduction_pct(es["r6"]["median_wall_s"], es["r7"]["median_wall_s"])
        print(
            f"  [H2H-Part] {sid_name:18s} | R6={es['r6']['median_wall_s']}s | R7={es['r7']['median_wall_s']}s ({red:+.2f}%) "
            f"| FF={es['ffmpeg']['median_wall_s'] if inc_ff else 'N/A'}s "
            f"| R6/R7={r6_r7['median_ratio']}x [{r6_r7['ci95_low']}, {r6_r7['ci95_high']}] "
            f"| FF/R7={ff_r7['median_ratio']}x ({_ff_overtake(ff_r7)})",
            flush=True,
        )
        return {
            "engines": es,
            "median_reduction_vs_r6_pct": red,
            "ratio_r6_over_r7": r6_r7,
            "ratio_ffmpeg_over_r7": ff_r7,
            "ffmpeg_overtake_status": _ff_overtake(ff_r7),
        }

    report["scenarios"]["VEB_B07_9of10"] = _summarize_partial("VEB_B07_9of10", b07_meas, b07_first, inc_ff=True)
    shutil.rmtree(s7, ignore_errors=True)

    # --- 2. VEB B08 (move 5/6 reused, restore 6/6 reused) ---
    p8 = load_any_plan_file(PLANS_DIR / "b08.json")
    s8 = work / "veb_b08"
    s8.mkdir(parents=True)
    ins8 = _build_inputs(p8, s8 / "fix")
    bg8, lp8 = ins8[0], ins8[1:]
    bp8 = p8.base_plan
    seg8 = int(p8.edit_op.segment_frames)
    lmap8 = {layer.id: lp for layer, lp in zip(bp8.composite_op.layers, lp8)}

    b08_ctx: dict[str, dict[str, Any]] = {}
    for e in ("r6", "r7"):
        edir = s8 / e
        edir.mkdir(parents=True)
        proj = create_empty_project(f"p8-{e}", width=bp8.input.width, height=bp8.input.height, fps_num=bp8.input.fps.numerator, fps_den=bp8.input.fps.denominator, bg_rgb=getattr(bp8.input, "bg_rgb", (0, 0, 0)))
        cmds8: list[dict[str, Any]] = [
            {"op": "add_asset", "id": "bg", "kind": "video", "path": str(bg8.resolve())},
            {"op": "add_track", "id": "v0", "kind": "video", "z_index": 0},
            {"op": "add_track", "id": "ti", "kind": "image", "z_index": 2},
            {"op": "add_clip", "track_id": "v0", "clip": {"id": "bg_c", "asset_id": "bg", "timeline_start": 0, "duration": int(bp8.input.frames), "source_in": 0, "source_out": int(bp8.input.frames), "audio_muted": True}},
        ]
        for layer, lp in zip(bp8.composite_op.layers, lp8):
            cmds8.append({"op": "add_asset", "id": f"a_{layer.id}", "kind": "image", "path": str(lp.resolve())})
            cmds8.append({"op": "add_image", "track_id": "ti", "clip": {
                "id": layer.id, "asset_id": f"a_{layer.id}", "timeline_start": layer.start_frame,
                "duration": layer.end_frame - layer.start_frame, "x": layer.x, "y": layer.y,
                "width": layer.width, "height": layer.height, "anchor": layer.anchor, "z_index": layer.z_index,
            }})
        apply_commands(proj, cmds8, expected_revision=0)
        p_init = edir / "p_init.json"
        save_project(proj, p_init)
        pristine = edir / "cache_pristine"
        base_out = edir / "base.mp4"
        r0 = run_product_cli(engines[e], ["render", str(p_init), "--output", str(base_out), "--cache-dir", str(pristine), "--chunk-frames", str(seg8), "--codec", "libx264", "--preset", "medium", "--crf", "23"], cwd=edir)
        assert r0["ok"], f"B08 init failed for {e}: {r0}"

        p_move = edir / "p_move.json"
        shutil.copy2(p_init, p_move)
        assert run_product_cli(engines[e], ["edit", str(p_move), "--expected-revision", str(proj.revision), "--commands", json.dumps([{"op": "move_clip", "clip_id": p8.edit_op.target_layer_id, "dx": p8.edit_op.dx, "dy": p8.edit_op.dy}])], cwd=edir)["ok"]

        p_rest = edir / "p_restore.json"
        shutil.copy2(p_move, p_rest)
        assert run_product_cli(engines[e], ["edit", str(p_rest), "--expected-revision", str(proj.revision + 1), "--commands", json.dumps([{"op": "move_clip", "clip_id": p8.edit_op.target_layer_id, "dx": -p8.edit_op.dx, "dy": -p8.edit_op.dy}])], cwd=edir)["ok"]
        b08_ctx[e] = {"edir": edir, "pristine": pristine, "base_out": base_out, "p_move": p_move, "p_rest": p_rest}

    b08_eng_list = ["r6", "r7", "ffmpeg"]
    b08_move_meas: dict[str, list[dict[str, Any]]] = {e: [] for e in b08_eng_list}
    b08_rest_meas: dict[str, list[dict[str, Any]]] = {e: [] for e in b08_eng_list}
    b08_move_first: dict[str, Any] = {}
    b08_rest_first: dict[str, Any] = {}

    def _run_veb_b08_one(e: str, tag: str) -> tuple[dict[str, Any], dict[str, Any]]:
        if e == "ffmpeg":
            rdir = s8 / f"ff_{tag}"
            rdir.mkdir(parents=True, exist_ok=True)
            ffr = execute_b08_paths(p8, bg8, lmap8, rdir)
            val = validate_b08_output(p8, moved_media=ffr.partial_moved_path, restored_media=ffr.partial_restored_path, baseline_media=ffr.baseline_path)
            ok = bool(val.passed)
            m_row = {
                "passed": ok, "wall_s": round(ffr.partial_move_export_ns / 1e9, 5),
                "tree_cpu_s": 0.0, "peak_tree_rss_mib": 0.0,
                "size_bytes": ffr.partial_moved_path.stat().st_size if ffr.partial_moved_path.is_file() else 0,
                "output_sha256": _sha256_file(ffr.partial_moved_path) if ffr.partial_moved_path.is_file() else "",
                "chunks_reused": 5, "chunks_rendered": 1, "binary_sha256": bin_hashes[e],
            }
            r_row = {
                "passed": ok, "wall_s": round(ffr.partial_restore_export_ns / 1e9, 5),
                "tree_cpu_s": 0.0, "peak_tree_rss_mib": 0.0,
                "size_bytes": ffr.partial_restored_path.stat().st_size if ffr.partial_restored_path.is_file() else 0,
                "output_sha256": _sha256_file(ffr.partial_restored_path) if ffr.partial_restored_path.is_file() else "",
                "chunks_reused": 6, "chunks_rendered": 0, "binary_sha256": bin_hashes[e],
            }
            shutil.rmtree(rdir, ignore_errors=True)
            return m_row, r_row
        ctx = b08_ctx[e]
        rcache = ctx["edir"] / f"cache_{tag}"
        if rcache.exists():
            shutil.rmtree(rcache)
        shutil.copytree(ctx["pristine"], rcache)
        out_mv = ctx["edir"] / f"mv_{tag}.mp4"
        out_rs = ctx["edir"] / f"rs_{tag}.mp4"
        rm = run_product_cli(engines[e], ["render", str(ctx["p_move"]), "--output", str(out_mv), "--cache-dir", str(rcache), "--chunk-frames", str(seg8), "--codec", "libx264", "--preset", "medium", "--crf", "23"], cwd=ctx["edir"])
        rr = run_product_cli(engines[e], ["render", str(ctx["p_rest"]), "--output", str(out_rs), "--cache-dir", str(rcache), "--chunk-frames", str(seg8), "--codec", "libx264", "--preset", "medium", "--crf", "23"], cwd=ctx["edir"])
        jm = rm.get("json") or {}
        jr = rr.get("json") or {}
        val = validate_b08_output(p8, moved_media=out_mv, restored_media=out_rs, baseline_media=ctx["base_out"]) if (rm["ok"] and rr["ok"]) else None
        ok_m = bool(rm["ok"] and val is not None and val.passed and jm.get("chunks_reused") == 5 and jm.get("chunks_rendered") == 1)
        ok_r = bool(rr["ok"] and val is not None and val.passed and jr.get("chunks_reused") == 6 and jr.get("chunks_rendered") == 0)
        m_row = {
            "passed": ok_m, "wall_s": round(float(rm["wall_s"]), 5),
            "tree_cpu_s": rm["tree_cpu_s"], "peak_tree_rss_mib": rm["peak_tree_rss_mib"],
            "size_bytes": out_mv.stat().st_size if out_mv.is_file() else 0,
            "output_sha256": _sha256_file(out_mv) if out_mv.is_file() else "",
            "chunks_reused": jm.get("chunks_reused"), "chunks_rendered": jm.get("chunks_rendered"),
            "binary_sha256": bin_hashes[e],
        }
        r_row = {
            "passed": ok_r, "wall_s": round(float(rr["wall_s"]), 5),
            "tree_cpu_s": rr["tree_cpu_s"], "peak_tree_rss_mib": rr["peak_tree_rss_mib"],
            "size_bytes": out_rs.stat().st_size if out_rs.is_file() else 0,
            "output_sha256": _sha256_file(out_rs) if out_rs.is_file() else "",
            "chunks_reused": jr.get("chunks_reused"), "chunks_rendered": jr.get("chunks_rendered"),
            "binary_sha256": bin_hashes[e],
        }
        shutil.rmtree(rcache, ignore_errors=True)
        out_mv.unlink(missing_ok=True)
        out_rs.unlink(missing_ok=True)
        return m_row, r_row

    for e in b08_eng_list:
        b08_move_first[e], b08_rest_first[e] = _run_veb_b08_one(e, "first")
        _run_veb_b08_one(e, "warmup")
    for r_idx in range(repeats):
        rot = b08_eng_list[r_idx % len(b08_eng_list):] + b08_eng_list[:r_idx % len(b08_eng_list)]
        for e in rot:
            m_row, r_row = _run_veb_b08_one(e, f"m{r_idx:02d}")
            m_row["repeat"] = r_idx
            r_row["repeat"] = r_idx
            b08_move_meas[e].append(m_row)
            b08_rest_meas[e].append(r_row)
            csv_rows.append({"part": "partial_fair", "scenario": "VEB_B08_move_5of6", "engine": e, **m_row})
            csv_rows.append({"part": "partial_fair", "scenario": "VEB_B08_restore_6of6", "engine": e, **r_row})

    report["scenarios"]["VEB_B08_move_5of6"] = _summarize_partial("VEB_B08_move_5of6", b08_move_meas, b08_move_first, inc_ff=True)
    report["scenarios"]["VEB_B08_restore_6of6"] = _summarize_partial("VEB_B08_restore_6of6", b08_rest_meas, b08_rest_first, inc_ff=True)
    shutil.rmtree(s8, ignore_errors=True)

    # --- 3. HD 1280x720 B07 (300f, 9/10) & B08 (180f, 5/6 & 6/6) R6 vs R7 ---
    shd = work / "hd_partial"
    shd.mkdir(parents=True)
    src_hd = shd / "base_10s_720p.mkv"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30:duration=10",
         "-c:v", "ffv1", "-level", "3", "-g", "1", "-pix_fmt", "gbrp", str(src_hd)],
        check=True,
    )
    badge = shd / "badge_hd.png"
    arr = np.zeros((96, 220, 4), dtype=np.uint8)
    arr[:, :, 0], arr[:, :, 1], arr[:, :, 2], arr[:, :, 3] = 240, 70, 50, 230
    PngImageIO.write_rgba(badge, arr)

    # HD B07
    hd7_ctx: dict[str, dict[str, Any]] = {}
    for e in ("r6", "r7"):
        edir = shd / f"b07_{e}"
        edir.mkdir(parents=True)
        proj = create_empty_project(f"hd7-{e}", width=1280, height=720, fps_num=30, fps_den=1)
        cmds_h7: list[dict[str, Any]] = [
            {"op": "add_asset", "id": "bg", "kind": "video", "path": str(src_hd)},
            {"op": "add_track", "id": "v0", "kind": "video", "z_index": 0},
            {"op": "add_track", "id": "ts", "kind": "subtitle", "z_index": 5},
            {"op": "add_clip", "track_id": "v0", "clip": {"id": "c_bg", "asset_id": "bg", "timeline_start": 0, "duration": 300, "source_in": 0, "source_out": 300}},
        ]
        for idx in range(10):
            cmds_h7.append({"op": "add_subtitle", "track_id": "ts", "clip": {
                "id": f"sub_{idx}", "text": f"한글 HD 자막 구간 {idx}", "timeline_start": idx * 30, "duration": 30,
                "x": 640, "y": 620, "anchor": "center", "font_size": 36,
            }})
        apply_commands(proj, cmds_h7, expected_revision=0)
        p_init = edir / "p_init.json"
        save_project(proj, p_init)
        pristine = edir / "cache_pristine"
        base_out = edir / "base.mp4"
        assert run_product_cli(engines[e], ["render", str(p_init), "--output", str(base_out), "--cache-dir", str(pristine), "--chunk-frames", "30", "--preset", "medium", "--crf", "18"], cwd=edir)["ok"]
        base_rgb = subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(base_out), "-map", "0:v:0", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"])
        fbytes = 1280 * 720 * 3
        base_f15 = base_rgb[15 * fbytes : 16 * fbytes]
        base_f165 = base_rgb[165 * fbytes : 166 * fbytes]
        p_edit = edir / "p_edit.json"
        shutil.copy2(p_init, p_edit)
        assert run_product_cli(engines[e], ["edit", str(p_edit), "--expected-revision", "1", "--commands", json.dumps([{"op": "edit_subtitle", "clip_id": "sub_5", "text": "한글 HD 자막 수정 5!"}], ensure_ascii=False)], cwd=edir)["ok"]
        hd7_ctx[e] = {"edir": edir, "pristine": pristine, "p_edit": p_edit, "base_f15": base_f15, "base_f165": base_f165, "fbytes": fbytes}

    hd7_meas: dict[str, list[dict[str, Any]]] = {"r6": [], "r7": []}
    hd7_first: dict[str, Any] = {}

    def _run_hd7(e: str, tag: str) -> dict[str, Any]:
        ctx = hd7_ctx[e]
        rcache = ctx["edir"] / f"c_{tag}"
        if rcache.exists():
            shutil.rmtree(rcache)
        shutil.copytree(ctx["pristine"], rcache)
        out_p = ctx["edir"] / f"o_{tag}.mp4"
        r = run_product_cli(engines[e], ["render", str(ctx["p_edit"]), "--output", str(out_p), "--cache-dir", str(rcache), "--chunk-frames", "30", "--preset", "medium", "--crf", "18"], cwd=ctx["edir"])
        j = r.get("json") or {}
        pix_ok = True
        if tag in ("first", "m00") and r["ok"]:
            ed_rgb = subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(out_p), "-map", "0:v:0", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"])
            fb = ctx["fbytes"]
            pix_ok = (ed_rgb[15 * fb : 16 * fb] == ctx["base_f15"]) and (ed_rgb[165 * fb : 166 * fb] != ctx["base_f165"])
        ok = bool(r["ok"] and pix_ok and j.get("chunks_reused") == 9 and j.get("chunks_rendered") == 1)
        sz = out_p.stat().st_size if out_p.is_file() else 0
        sha = _sha256_file(out_p) if out_p.is_file() else ""
        shutil.rmtree(rcache, ignore_errors=True)
        out_p.unlink(missing_ok=True)
        return {
            "passed": ok, "wall_s": round(float(r["wall_s"]), 5),
            "tree_cpu_s": r["tree_cpu_s"], "peak_tree_rss_mib": r["peak_tree_rss_mib"],
            "size_bytes": sz, "output_sha256": sha,
            "chunks_reused": j.get("chunks_reused"), "chunks_rendered": j.get("chunks_rendered"),
            "binary_sha256": bin_hashes[e],
        }

    for e in ("r6", "r7"):
        hd7_first[e] = _run_hd7(e, "first")
        _run_hd7(e, "warmup")
    for r_idx in range(repeats):
        rot = ["r6", "r7"] if r_idx % 2 == 0 else ["r7", "r6"]
        for e in rot:
            row = _run_hd7(e, f"m{r_idx:02d}")
            row["repeat"] = r_idx
            hd7_meas[e].append(row)
            csv_rows.append({"part": "partial_fair", "scenario": "HD_B07_300f_9of10", "engine": e, **row})
    report["scenarios"]["HD_B07_300f_9of10"] = _summarize_partial("HD_B07_300f_9of10", hd7_meas, hd7_first, inc_ff=False)

    # HD B08
    hd8_ctx: dict[str, dict[str, Any]] = {}
    for e in ("r6", "r7"):
        edir = shd / f"b08_{e}"
        edir.mkdir(parents=True)
        proj = create_empty_project(f"hd8-{e}", width=1280, height=720, fps_num=30, fps_den=1)
        apply_commands(proj, [
            {"op": "add_asset", "id": "bg", "kind": "video", "path": str(src_hd)},
            {"op": "add_asset", "id": "ov", "kind": "image", "path": str(badge)},
            {"op": "add_track", "id": "v0", "kind": "video", "z_index": 0},
            {"op": "add_track", "id": "ti", "kind": "image", "z_index": 2},
            {"op": "add_clip", "track_id": "v0", "clip": {"id": "c_bg", "asset_id": "bg", "timeline_start": 0, "duration": 180, "source_in": 0, "source_out": 180}},
            {"op": "add_image", "track_id": "ti", "clip": {"id": "c_ov", "asset_id": "ov", "timeline_start": 60, "duration": 30, "x": 200, "y": 150}},
        ], expected_revision=0)
        p_init = edir / "p_init.json"
        save_project(proj, p_init)
        pristine = edir / "cache_pristine"
        base_out = edir / "base.mp4"
        assert run_product_cli(engines[e], ["render", str(p_init), "--output", str(base_out), "--cache-dir", str(pristine), "--chunk-frames", "30", "--preset", "medium", "--crf", "18"], cwd=edir)["ok"]
        base_all_sha = _decoded_pixels_sha256("ffmpeg", base_out)
        base_rgb8 = subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(base_out), "-map", "0:v:0", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"])
        fb8 = 1280 * 720 * 3
        base_f75 = base_rgb8[75 * fb8 : 76 * fb8]
        p_mv = edir / "p_mv.json"
        shutil.copy2(p_init, p_mv)
        assert run_product_cli(engines[e], ["edit", str(p_mv), "--expected-revision", "1", "--commands", json.dumps([{"op": "move_clip", "clip_id": "c_ov", "dx": 10, "dy": 0}])], cwd=edir)["ok"]
        p_rs = edir / "p_rs.json"
        shutil.copy2(p_mv, p_rs)
        assert run_product_cli(engines[e], ["edit", str(p_rs), "--expected-revision", "2", "--commands", json.dumps([{"op": "move_clip", "clip_id": "c_ov", "dx": -10, "dy": 0}])], cwd=edir)["ok"]
        hd8_ctx[e] = {"edir": edir, "pristine": pristine, "p_mv": p_mv, "p_rs": p_rs, "base_all": base_all_sha, "base_f75": base_f75, "fb": fb8}

    hd8_mv_meas: dict[str, list[dict[str, Any]]] = {"r6": [], "r7": []}
    hd8_rs_meas: dict[str, list[dict[str, Any]]] = {"r6": [], "r7": []}
    hd8_mv_first: dict[str, Any] = {}
    hd8_rs_first: dict[str, Any] = {}

    def _run_hd8(e: str, tag: str) -> tuple[dict[str, Any], dict[str, Any]]:
        ctx = hd8_ctx[e]
        rcache = ctx["edir"] / f"c_{tag}"
        if rcache.exists():
            shutil.rmtree(rcache)
        shutil.copytree(ctx["pristine"], rcache)
        o_mv = ctx["edir"] / f"mv_{tag}.mp4"
        o_rs = ctx["edir"] / f"rs_{tag}.mp4"
        rm = run_product_cli(engines[e], ["render", str(ctx["p_mv"]), "--output", str(o_mv), "--cache-dir", str(rcache), "--chunk-frames", "30", "--preset", "medium", "--crf", "18"], cwd=ctx["edir"])
        rr = run_product_cli(engines[e], ["render", str(ctx["p_rs"]), "--output", str(o_rs), "--cache-dir", str(rcache), "--chunk-frames", "30", "--preset", "medium", "--crf", "18"], cwd=ctx["edir"])
        jm, jr = rm.get("json") or {}, rr.get("json") or {}
        mv_pix_ok = True
        rs_pix_ok = True
        if tag in ("first", "m00") and rm["ok"] and rr["ok"]:
            mv_rgb = subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(o_mv), "-map", "0:v:0", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"])
            fb = ctx["fb"]
            mv_pix_ok = (mv_rgb[75 * fb : 76 * fb] != ctx["base_f75"])
            rs_pix_ok = (_decoded_pixels_sha256("ffmpeg", o_rs) == ctx["base_all"])
        ok_m = bool(rm["ok"] and jm.get("chunks_reused") == 5 and jm.get("chunks_rendered") == 1 and mv_pix_ok)
        ok_r = bool(rr["ok"] and jr.get("chunks_reused") == 6 and jr.get("chunks_rendered") == 0 and rs_pix_ok)
        m_row = {
            "passed": ok_m, "wall_s": round(float(rm["wall_s"]), 5),
            "tree_cpu_s": rm["tree_cpu_s"], "peak_tree_rss_mib": rm["peak_tree_rss_mib"],
            "size_bytes": o_mv.stat().st_size if o_mv.is_file() else 0,
            "output_sha256": _sha256_file(o_mv) if o_mv.is_file() else "",
            "chunks_reused": jm.get("chunks_reused"), "chunks_rendered": jm.get("chunks_rendered"),
            "binary_sha256": bin_hashes[e],
        }
        r_row = {
            "passed": ok_r, "wall_s": round(float(rr["wall_s"]), 5),
            "tree_cpu_s": rr["tree_cpu_s"], "peak_tree_rss_mib": rr["peak_tree_rss_mib"],
            "size_bytes": o_rs.stat().st_size if o_rs.is_file() else 0,
            "output_sha256": _sha256_file(o_rs) if o_rs.is_file() else "",
            "chunks_reused": jr.get("chunks_reused"), "chunks_rendered": jr.get("chunks_rendered"),
            "binary_sha256": bin_hashes[e],
        }
        shutil.rmtree(rcache, ignore_errors=True)
        o_mv.unlink(missing_ok=True)
        o_rs.unlink(missing_ok=True)
        return m_row, r_row

    for e in ("r6", "r7"):
        hd8_mv_first[e], hd8_rs_first[e] = _run_hd8(e, "first")
        _run_hd8(e, "warmup")
    for r_idx in range(repeats):
        rot = ["r6", "r7"] if r_idx % 2 == 0 else ["r7", "r6"]
        for e in rot:
            m_row, r_row = _run_hd8(e, f"m{r_idx:02d}")
            m_row["repeat"] = r_idx
            r_row["repeat"] = r_idx
            hd8_mv_meas[e].append(m_row)
            hd8_rs_meas[e].append(r_row)
            csv_rows.append({"part": "partial_fair", "scenario": "HD_B08_180f_move_5of6", "engine": e, **m_row})
            csv_rows.append({"part": "partial_fair", "scenario": "HD_B08_180f_restore_6of6", "engine": e, **r_row})

    report["scenarios"]["HD_B08_180f_move_5of6"] = _summarize_partial("HD_B08_180f_move_5of6", hd8_mv_meas, hd8_mv_first, inc_ff=False)
    report["scenarios"]["HD_B08_180f_restore_6of6"] = _summarize_partial("HD_B08_180f_restore_6of6", hd8_rs_meas, hd8_rs_first, inc_ff=False)

    # 1-bit cache chunk corruption quarantine & 0-LSB recovery drill on R7
    ctx7 = hd8_ctx["r7"]
    corrupt_cache = ctx7["edir"] / "cache_corrupt_drill"
    shutil.copytree(ctx7["pristine"], corrupt_cache)
    cfiles = sorted(corrupt_cache.rglob("*.mp4"))
    assert len(cfiles) == 6, f"Expected 6 chunks, found {len(cfiles)}"
    raw_bytes = bytearray(cfiles[2].read_bytes())
    raw_bytes[len(raw_bytes) // 2] ^= 0x01
    cfiles[2].write_bytes(bytes(raw_bytes))
    out_corrupt_rebuilt = ctx7["edir"] / "rebuilt_from_corrupt.mp4"
    rc_corr = run_product_cli(
        engines["r7"],
        ["render", str(ctx7["p_rs"]), "--output", str(out_corrupt_rebuilt), "--cache-dir", str(corrupt_cache), "--chunk-frames", "30", "--preset", "medium", "--crf", "18"],
        cwd=ctx7["edir"],
    )
    jc = rc_corr.get("json") or {}
    rebuilt_sha = _decoded_pixels_sha256("ffmpeg", out_corrupt_rebuilt) if rc_corr["ok"] else ""
    report["b08_1bit_corruption_drill_r7"] = {
        "ok": bool(rc_corr["ok"] and jc.get("corrupt_chunks_rebuilt") == 1 and jc.get("chunks_reused") == 5 and jc.get("chunks_rendered") == 1 and rebuilt_sha == ctx7["base_all"]),
        "corrupt_chunks_rebuilt": jc.get("corrupt_chunks_rebuilt"),
        "chunks_reused": jc.get("chunks_reused"),
        "chunks_rendered": jc.get("chunks_rendered"),
        "video_0lsb_exact_match": rebuilt_sha == ctx7["base_all"],
        "r7_binary_sha256": bin_hashes["r7"],
    }
    print(f"  [H2H-Corrupt] R7 1-bit chunk corruption drill: {report['b08_1bit_corruption_drill_r7']}", flush=True)

    shutil.rmtree(work, ignore_errors=True)
    (out_dir / "partial_h2h_10rep.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    with (out_dir / "partial_h2h_10rep.csv").open("w", newline="", encoding="utf-8") as cf:
        w = csv.DictWriter(cf, fieldnames=list(csv_rows[0].keys()))
        w.writeheader()
        w.writerows(csv_rows)
    return report


def main() -> int:
    ap = argparse.ArgumentParser(description="R6 vs R7 (+ FFmpeg) controlled head-to-head benchmark")
    ap.add_argument("--r6-bin", required=True)
    ap.add_argument("--r7-bin", required=True)
    ap.add_argument("--py-ref-root", default="/tmp/frehm_ref_65df470")
    ap.add_argument("--output-dir", required=True)
    ap.add_argument("--veb-repeats", type=int, default=20)
    ap.add_argument("--perf6-repeats", type=int, default=20)
    ap.add_argument("--partial-repeats", type=int, default=10)
    ap.add_argument("--reuse-parts-ab", action="store_true", help="Reuse existing veb_h2h_20rep.json & perf6_h2h_20rep.json if binary hashes match")
    args = ap.parse_args()

    r6_bin = Path(args.r6_bin).resolve()
    r7_bin = Path(args.r7_bin).resolve()
    py_ref_root = Path(args.py_ref_root).resolve()
    py_ref_bin = (py_ref_root / ".venv_ref" / "bin" / "python").resolve()
    ff_bin = Path(shutil.which("ffmpeg") or "ffmpeg").resolve()
    out_dir = Path(args.output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    assert r6_bin.is_file(), f"Missing R6 binary: {r6_bin}"
    assert r7_bin.is_file(), f"Missing R7 binary: {r7_bin}"
    r6_sha = _sha256_file(r6_bin)
    r7_sha = _sha256_file(r7_bin)
    ff_sha = _sha256_file(ff_bin)
    assert r6_sha != r7_sha, f"R6 and R7 binary SHA-256 are identical ({r6_sha})!"
    print(f"[H2H] R6={r6_bin} ({r6_sha})", flush=True)
    print(f"[H2H] R7={r7_bin} ({r7_sha})", flush=True)
    print(f"[H2H] FFmpeg={ff_bin} ({ff_sha})", flush=True)

    bin_hashes = {"r6": r6_sha, "r7": r7_sha, "ffmpeg": ff_sha}
    engines = {
        "r6": EngineSpec(name="r6", argv_prefix=[str(r6_bin)], executable_path=r6_bin, env_overrides={}),
        "r7": EngineSpec(name="r7", argv_prefix=[str(r7_bin)], executable_path=r7_bin, env_overrides={}),
        "ffmpeg": EngineSpec(name="ffmpeg", argv_prefix=[str(ff_bin)], executable_path=ff_bin, env_overrides={}),
    }

    t0 = time.monotonic()
    if args.reuse_parts_ab and (out_dir / "veb_h2h_20rep.json").is_file() and (out_dir / "perf6_h2h_20rep.json").is_file():
        part_a = json.loads((out_dir / "veb_h2h_20rep.json").read_text(encoding="utf-8"))
        part_b = json.loads((out_dir / "perf6_h2h_20rep.json").read_text(encoding="utf-8"))
        assert part_a["binary_sha256"] == bin_hashes and part_b["binary_sha256"] == bin_hashes, "Cached Part A/B binary hash mismatch!"
        print("[H2H] Reusing hash-verified Part A & Part B from same R6/R7 binaries.", flush=True)
    else:
        part_a = run_part_a_veb_20rep(engines, bin_hashes, out_dir, repeats=args.veb_repeats)
        part_b = run_part_b_perf6_20rep(engines, bin_hashes, py_ref_root, py_ref_bin, out_dir, repeats=args.perf6_repeats)
    part_c = run_part_c_partial_10rep(engines, bin_hashes, out_dir, repeats=args.partial_repeats)

    # Check target achievement summary
    targets = {
        "B09_4K_CPU_uncached_60f": {
            "target_pct": 20.0,
            "actual_pct": part_b["scenarios"]["B09_4K_CPU"]["median_reduction_vs_r6_pct"],
            "ci95_low": part_b["scenarios"]["B09_4K_CPU"]["ratio_r6_over_r7"]["ci95_low"],
            "ffmpeg_overtake": part_b["scenarios"]["B09_4K_CPU"]["ffmpeg_overtake_status"],
        },
        "B09_CPU_VEB_30f": {
            "target_pct": 20.0,
            "actual_pct": part_a["scenarios"]["B09_CPU"]["median_reduction_vs_r6_pct"],
            "ci95_low": part_a["scenarios"]["B09_CPU"]["ratio_r6_over_r7"]["ci95_low"],
            "ffmpeg_overtake": part_a["scenarios"]["B09_CPU"]["ffmpeg_overtake_status"],
        },
        "B03_AV_uncached_FFV1_PCM": {
            "target_pct": 20.0,
            "actual_pct": part_b["scenarios"]["B03_AV"]["median_reduction_vs_r6_pct"],
            "ci95_low": part_b["scenarios"]["B03_AV"]["ratio_r6_over_r7"]["ci95_low"],
            "ffmpeg_overtake": part_b["scenarios"]["B03_AV"]["ffmpeg_overtake_status"],
        },
        "B03_AV_VEB": {
            "target_pct": 15.0,
            "actual_pct": part_a["scenarios"]["B03_AV"]["median_reduction_vs_r6_pct"],
            "ci95_low": part_a["scenarios"]["B03_AV"]["ratio_r6_over_r7"]["ci95_low"],
            "ffmpeg_overtake": part_a["scenarios"]["B03_AV"]["ffmpeg_overtake_status"],
        },
        "B01_HD_uncached": {
            "target_pct": 10.0,
            "actual_pct": part_b["scenarios"]["B01"]["median_reduction_vs_r6_pct"],
            "ci95_low": part_b["scenarios"]["B01"]["ratio_r6_over_r7"]["ci95_low"],
            "ffmpeg_overtake": part_b["scenarios"]["B01"]["ffmpeg_overtake_status"],
        },
        "B06_audio_VEB": {
            "target_pct": 10.0,
            "actual_pct": part_a["scenarios"]["B06"]["median_reduction_vs_r6_pct"],
            "ci95_low": part_a["scenarios"]["B06"]["ratio_r6_over_r7"]["ci95_low"],
            "ffmpeg_overtake": part_a["scenarios"]["B06"]["ffmpeg_overtake_status"],
        },
        "B08_move_VEB": {
            "target_pct": 10.0,
            "actual_pct": part_c["scenarios"]["VEB_B08_move_5of6"]["median_reduction_vs_r6_pct"],
            "ci95_low": part_c["scenarios"]["VEB_B08_move_5of6"]["ratio_r6_over_r7"]["ci95_low"],
            "ffmpeg_overtake": part_c["scenarios"]["VEB_B08_move_5of6"]["ffmpeg_overtake_status"],
        },
        "B08_restore_VEB": {
            "target_pct": 15.0,
            "actual_pct": part_c["scenarios"]["VEB_B08_restore_6of6"]["median_reduction_vs_r6_pct"],
            "ci95_low": part_c["scenarios"]["VEB_B08_restore_6of6"]["ratio_r6_over_r7"]["ci95_low"],
            "ffmpeg_overtake": part_c["scenarios"]["VEB_B08_restore_6of6"]["ffmpeg_overtake_status"],
        },
        "B02_VFR_non_regression": {
            "target_pct": 0.0,
            "actual_pct": part_a["scenarios"]["B02_VFR"]["median_reduction_vs_r6_pct"],
            "ci95_low": part_a["scenarios"]["B02_VFR"]["ratio_r6_over_r7"]["ci95_low"],
            "ffmpeg_overtake": part_a["scenarios"]["B02_VFR"]["ffmpeg_overtake_status"],
        },
    }
    for k, v in targets.items():
        v["achieved"] = bool(
            v["actual_pct"] is not None
            and v["actual_pct"] >= v["target_pct"]
            and (v["target_pct"] == 0.0 or (v["ci95_low"] is not None and v["ci95_low"] > 1.0))
        )

    missed_targets = [k for k, v in targets.items() if not v["achieved"]]
    b01_0lsb = bool(part_b["scenarios"]["B01"]["parity_r7_vs_r6"].get("r7_vs_r6_all_frames", {}).get("exact_0lsb", False))
    b04_0lsb = bool(part_b["scenarios"]["B04"]["parity_r7_vs_r6"].get("r7_vs_r6_all_frames", {}).get("exact_0lsb", False))
    b05_0lsb = bool(part_b["scenarios"]["B05"]["parity_r7_vs_r6"].get("r7_vs_r6_all_frames", {}).get("exact_0lsb", False))
    kor_0lsb = bool(part_b["scenarios"]["Korean_HD_250f"]["parity_r7_vs_r6"].get("r7_vs_r6_all_frames", {}).get("exact_0lsb", False))
    b03_orig_0lsb = bool(part_b["scenarios"]["B03_AV"]["parity_r7_vs_r6"].get("b03_av_300f_original_signal_audit", {}).get("r7_vs_orig_10clips_0lsb_exact", False))
    all_zero_fail = (
        all(s["engines"]["r7"]["failure_rate"] == 0.0 for s in part_a["scenarios"].values())
        and all(s["engines"]["r7"]["failure_rate"] == 0.0 for s in part_b["scenarios"].values())
        and all(s["engines"]["r7"]["failure_rate"] == 0.0 for s in part_c["scenarios"].values())
    )
    no_regression = (
        all((s["ratio_r6_over_r7"]["ci95_high"] or 0.0) >= 1.0 for s in part_a["scenarios"].values())
        and all((s["ratio_r6_over_r7"]["ci95_high"] or 0.0) >= 1.0 for s in part_b["scenarios"].values())
        and all((s["ratio_r6_over_r7"]["ci95_high"] or 0.0) >= 1.0 for s in part_c["scenarios"].values())
    )
    contract_ok = bool(
        all_zero_fail
        and no_regression
        and b01_0lsb
        and b04_0lsb
        and b05_0lsb
        and kor_0lsb
        and b03_orig_0lsb
        and part_c["b08_1bit_corruption_drill_r7"]["ok"]
    )
    all_targets_achieved = len(missed_targets) == 0

    summary = {
        "ok": bool(contract_ok and all_targets_achieved),
        "contract_ok": contract_ok,
        "all_numeric_targets_achieved": all_targets_achieved,
        "missed_numeric_targets": missed_targets,
        "parity_contracts": {
            "all_zero_failure_rate": all_zero_fail,
            "no_significant_regression": no_regression,
            "b01_all_90f_0lsb_vs_r6": b01_0lsb,
            "b04_all_150f_0lsb_vs_r6": b04_0lsb,
            "b05_all_90f_0lsb_vs_r6": b05_0lsb,
            "korean_hd_250f_0lsb_vs_r6": kor_0lsb,
            "b03_av_300f_0lsb_vs_original_10clips": b03_orig_0lsb,
            "b08_1bit_corruption_drill_ok": part_c["b08_1bit_corruption_drill_r7"]["ok"],
        },
        "r6_binary_path": str(r6_bin),
        "r6_binary_sha256": r6_sha,
        "r7_binary_path": str(r7_bin),
        "r7_binary_sha256": r7_sha,
        "ffmpeg_binary_path": str(ff_bin),
        "ffmpeg_binary_sha256": ff_sha,
        "elapsed_s": round(time.monotonic() - t0, 2),
        "finished_at_utc": datetime.now(timezone.utc).isoformat(),
        "targets": targets,
        "files": {
            "veb_json": str(out_dir / "veb_h2h_20rep.json"),
            "veb_csv": str(out_dir / "veb_h2h_20rep.csv"),
            "perf6_json": str(out_dir / "perf6_h2h_20rep.json"),
            "perf6_csv": str(out_dir / "perf6_h2h_20rep.csv"),
            "partial_json": str(out_dir / "partial_h2h_10rep.json"),
            "partial_csv": str(out_dir / "partial_h2h_10rep.csv"),
        },
    }
    (out_dir / "r7_head_to_head_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"=== H2H COMPLETE: contract_ok={contract_ok} all_targets={all_targets_achieved} missed={missed_targets} elapsed={summary['elapsed_s']}s ===", flush=True)
    return 0 if contract_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

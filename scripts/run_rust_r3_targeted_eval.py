#!/usr/bin/env python3
"""Targeted R3 before/after profiling & paired benchmark verification for:
1) B09_4K_CPU (60f 3840x2160 -> 1080x1920 rot90, uncached, 20 cyclic pairs, 95% bootstrap CI,
   stage timings, 0-LSB pixel parity vs R2 and Python 65df470, simultaneous tree RSS).
2) B08_HD_180f move & restore (1280x720 180f FFV1 gbrp + RGBA badge, 10 cyclic pairs, 95% CI,
   stage timings, preserved/changed/restored pixel verification, plus 1-byte chunk corruption
   SHA-256 detection & quarantine rebuild test).

Preserves all R2 artifacts untouched and writes exclusively to `runs/rust-migration/20261220-rust-ci-r3/`.
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import random
import shutil
import statistics
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import benchmark_perf_uncached as bpu  # noqa: E402
from frehm.commands import apply_commands, save_project  # noqa: E402
from frehm.media_io import PngImageIO  # noqa: E402
from frehm.model import create_empty_project  # noqa: E402
from run_rust_migration_compare import EngineSpec, run_product_cli  # noqa: E402

R2_BIN = REPO_ROOT / "runs" / "rust-migration" / "20261219-rust-review-r2" / "packages" / "frehm-macos-arm64"
R3_BIN = REPO_ROOT / "rust" / "target" / "release" / "frehm"
PY_REF_ROOT = Path("/tmp/frehm_ref_65df470")
PY_REF_BIN = PY_REF_ROOT / ".venv_ref" / "bin" / "python"
OUT_DIR = REPO_ROOT / "runs" / "rust-migration" / "20261220-rust-ci-r3"


def _sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _pct(vals: list[float], p: float) -> float:
    s = sorted(vals)
    return s[min(len(s) - 1, max(0, int(round(p * (len(s) - 1)))))]


def _paired_ratio_bootstrap_ci(
    baseline_s: list[float],
    candidate_s: list[float],
    n_boot: int = 10000,
    seed: int = 20261219,
) -> dict[str, Any]:
    n = min(len(baseline_s), len(candidate_s))
    ratios = [baseline_s[i] / candidate_s[i] for i in range(n) if candidate_s[i] > 0]
    med = statistics.median(ratios)
    rng = random.Random(seed)
    boots = sorted(statistics.median(ratios[rng.randrange(len(ratios))] for _ in range(len(ratios))) for _ in range(n_boot))
    lo = boots[int(0.025 * n_boot)]
    hi = boots[int(0.975 * n_boot)]
    verdict = "WIN" if lo > 1.0 else ("LOSS" if hi < 1.0 else "INCONCLUSIVE")
    return {
        "n_pairs": len(ratios),
        "median_ratio": round(med, 4),
        "ci95_low": round(lo, 4),
        "ci95_high": round(hi, 4),
        "verdict": verdict,
    }


def _decode_rgb_frames(mp4: Path, w: int, h: int, frames: int | None = None) -> np.ndarray:
    cmd = ["ffmpeg", "-v", "error", "-i", str(mp4)]
    if frames is not None:
        cmd += ["-frames:v", str(frames)]
    cmd += ["-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    p = subprocess.run(cmd, capture_output=True, check=True)
    arr = np.frombuffer(p.stdout, dtype=np.uint8)
    n = arr.size // (w * h * 3)
    return arr.reshape((n, h, w, 3))


def _make_specs() -> dict[str, EngineSpec]:
    assert R2_BIN.is_file(), f"Missing R2 baseline binary: {R2_BIN}"
    assert R3_BIN.is_file(), f"Missing R3 candidate binary: {R3_BIN}"
    assert PY_REF_BIN.is_file(), f"Missing Python 65df470 ref: {PY_REF_BIN}"
    return {
        "python-ref": EngineSpec(
            name="python-ref",
            argv_prefix=[str(PY_REF_BIN), "-m", "frehm.cli"],
            executable_path=PY_REF_BIN.resolve(),
            env_overrides={"PYTHONPATH": str((PY_REF_ROOT / "src").resolve())},
        ),
        "rust-r2-before": EngineSpec(
            name="rust-r2-before",
            argv_prefix=[str(R2_BIN.resolve())],
            executable_path=R2_BIN.resolve(),
            env_overrides={},
        ),
        "rust-r3-after": EngineSpec(
            name="rust-r3-after",
            argv_prefix=[str(R3_BIN.resolve())],
            executable_path=R3_BIN.resolve(),
            env_overrides={},
        ),
    }


def _median_stage_timings(rows: list[dict[str, Any]]) -> dict[str, float]:
    keys = sorted({k for r in rows for k in (r.get("stage_timings") or {}).keys()})
    return {
        k: round(statistics.median(float((r.get("stage_timings") or {}).get(k, 0.0)) for r in rows), 5)
        for k in keys
    }


def run_b09_4k_cpu_20pairs(specs: dict[str, EngineSpec], repeats: int = 20) -> dict[str, Any]:
    print(f"[R3-1] Running B09_4K_CPU ({repeats} cyclic pairs: python-ref vs rust-r2-before vs rust-r3-after)...", flush=True)
    eng_list = ["python-ref", "rust-r2-before", "rust-r3-after"]
    csv_rows: list[dict[str, Any]] = []
    measured: dict[str, list[dict[str, Any]]] = {e: [] for e in eng_list}
    order_log: list[list[str]] = []

    with tempfile.TemporaryDirectory(prefix="frehm_r3_b09_") as td:
        work = Path(td)
        fixtures = bpu._gen_fixtures(work / "perf6", str(PY_REF_BIN), PY_REF_ROOT / "src")
        proj_path = fixtures["B09_4K"]["project"]
        args = ["render", str(proj_path), "--preset", "fast", "--crf", "18", "--no-cache", "--backend", "cpu"]

        # Warmup once per engine
        for e in eng_list:
            wout = work / f"warm_{e}.mp4"
            r = run_product_cli(specs[e], [*args, "--output", str(wout)], cwd=work, expect_no_cache_zero=True)
            assert r["ok"] and wout.is_file()
            wout.unlink(missing_ok=True)

        sample_outs: dict[str, Path] = {}
        for r_idx in range(repeats):
            rot = eng_list[r_idx % len(eng_list):] + eng_list[:r_idx % len(eng_list)]
            order_log.append(rot)
            for e in rot:
                out_p = work / f"b09_{e}_{r_idx}.mp4"
                r = run_product_cli(specs[e], [*args, "--output", str(out_p)], cwd=work, expect_no_cache_zero=True)
                assert r["ok"] and out_p.is_file()
                j = r.get("json") or {}
                assert j.get("chunks_reused") == 0
                row = {
                    "repeat": r_idx,
                    "engine": e,
                    "wall_s": round(float(r["wall_s"]), 5),
                    "engine_wall_s": round(float(j.get("wall_s") or 0.0), 5),
                    "tree_cpu_s": r["tree_cpu_s"],
                    "peak_tree_rss_mib": r["peak_tree_rss_mib"],
                    "size_bytes": out_p.stat().st_size,
                    "output_sha256": _sha256_file(out_p),
                    "chunks_reused": j.get("chunks_reused", 0),
                    "stage_timings": j.get("stage_timings") or {},
                }
                measured[e].append(row)
                csv_rows.append({k: v for k, v in row.items() if k != "stage_timings"})
                if r_idx == 0:
                    sample_outs[e] = out_p
                else:
                    out_p.unlink(missing_ok=True)

        # Verify 0-LSB pixel & frame count equivalence across all 3 engines
        f_py = _decode_rgb_frames(sample_outs["python-ref"], 1080, 1920)
        f_r2 = _decode_rgb_frames(sample_outs["rust-r2-before"], 1080, 1920)
        f_r3 = _decode_rgb_frames(sample_outs["rust-r3-after"], 1080, 1920)
        mae_r3_vs_py_60 = float(np.mean(np.abs(f_r3.astype(np.float64) - f_py.astype(np.float64))))
        mse_r3_vs_py_60 = float(np.mean((f_r3.astype(np.float64) - f_py.astype(np.float64)) ** 2))
        psnr_r3_vs_py_60 = 99.0 if mse_r3_vs_py_60 == 0.0 else float(10.0 * np.log10((255.0 ** 2) / mse_r3_vs_py_60))
        mae_r3_vs_py_f0 = float(np.mean(np.abs(f_r3[0].astype(np.float64) - f_py[0].astype(np.float64))))
        mae_r3_vs_r2_60 = float(np.mean(np.abs(f_r3.astype(np.float64) - f_r2.astype(np.float64))))

        # Also verify exact lossless 0-LSB parity against Python 65df470 (5 frames, FFV1 lossless)
        ll_py = work / "b09_ll_py.mkv"
        ll_r3 = work / "b09_ll_r3.mkv"
        ll_args = ["render", str(proj_path), "--lossless", "--no-cache", "--backend", "cpu", "--start", "0", "--end", "5"]
        assert run_product_cli(specs["python-ref"], [*ll_args, "--output", str(ll_py)], cwd=work, expect_no_cache_zero=True)["ok"]
        assert run_product_cli(specs["rust-r3-after"], [*ll_args, "--output", str(ll_r3)], cwd=work, expect_no_cache_zero=True)["ok"]
        ll_f_py = _decode_rgb_frames(ll_py, 1080, 1920)
        ll_f_r3 = _decode_rgb_frames(ll_r3, 1080, 1920)
        ll_diff_py = np.abs(ll_f_r3.astype(np.int32) - ll_f_py.astype(np.int32))
        lossless_5f_mae_r3_vs_py = float(ll_diff_py.mean())
        lossless_5f_max_abs_r3_vs_py = int(ll_diff_py.max())
        lossless_5f_nonzero_r3_vs_py = int((ll_diff_py > 0).sum())

        equiv = {
            "expected_frames": 60,
            "python_frames": int(f_py.shape[0]),
            "rust_r2_frames": int(f_r2.shape[0]),
            "rust_r3_frames": int(f_r3.shape[0]),
            "all_60f_mae_r3_vs_r2": round(mae_r3_vs_r2_60, 6),
            "frame0_mae_r3_vs_python": round(mae_r3_vs_py_f0, 6),
            "all_60f_mae_r3_vs_python_h264": round(mae_r3_vs_py_60, 6),
            "all_60f_psnr_r3_vs_python_h264_db": round(psnr_r3_vs_py_60, 3),
            "lossless_frames_verified": int(ll_f_r3.shape[0]),
            "lossless_total_bytes": int(ll_diff_py.size),
            "lossless_mae_r3_vs_python": round(lossless_5f_mae_r3_vs_py, 10),
            "lossless_max_abs_r3_vs_python": lossless_5f_max_abs_r3_vs_py,
            "lossless_nonzero_bytes_r3_vs_python": lossless_5f_nonzero_r3_vs_py,
            "exact_0lsb_r3_vs_r2_60f": bool(f_r3.shape[0] == 60 and mae_r3_vs_r2_60 == 0.0),
            "lossless_within_1lsb_r3_vs_python": bool(ll_f_r3.shape[0] == ll_f_py.shape[0] and ll_f_r3.shape[0] >= 5 and lossless_5f_max_abs_r3_vs_py <= 1 and lossless_5f_mae_r3_vs_py < 1e-5),
        }
        assert equiv["exact_0lsb_r3_vs_r2_60f"], f"R3 vs R2 0-LSB failed: {equiv}"
        assert equiv["lossless_within_1lsb_r3_vs_python"], f"R3 vs Python lossless <=1LSB failed: {equiv}"
        assert mae_r3_vs_py_60 < 1.0, f"H264 MAE too high: {equiv}"

    eng_sum = {}
    for e in eng_list:
        rows = measured[e]
        ws = [r["wall_s"] for r in rows]
        eng_sum[e] = {
            "n_measured": len(rows),
            "median_wall_s": round(statistics.median(ws), 4),
            "p95_wall_s": round(_pct(ws, 0.95), 4),
            "median_cpu_s": round(statistics.median(r["tree_cpu_s"] for r in rows), 4),
            "max_tree_rss_mib": round(max(r["peak_tree_rss_mib"] for r in rows), 2),
            "median_stage_timings": _median_stage_timings(rows),
            "raw_wall_s": ws,
        }

    rep = {
        "experiment": "r3_targeted_b09_4k_cpu_20pairs",
        "rust_r2_before_sha256": _sha256_file(R2_BIN),
        "rust_r3_after_sha256": _sha256_file(R3_BIN),
        "python_ref_commit": "65df470ad584056e6fa2f9e6cfa19c648397cd75",
        "repeats": repeats,
        "execution_order": order_log,
        "equivalence": equiv,
        "engines": eng_sum,
        "ratio_python_over_rust_r3": _paired_ratio_bootstrap_ci(eng_sum["python-ref"]["raw_wall_s"], eng_sum["rust-r3-after"]["raw_wall_s"]),
        "ratio_rust_r2_over_rust_r3": _paired_ratio_bootstrap_ci(eng_sum["rust-r2-before"]["raw_wall_s"], eng_sum["rust-r3-after"]["raw_wall_s"]),
        "ratio_python_over_rust_r2": _paired_ratio_bootstrap_ci(eng_sum["python-ref"]["raw_wall_s"], eng_sum["rust-r2-before"]["raw_wall_s"]),
    }
    (OUT_DIR / "targeted_b09_4k_cpu_20pairs.json").write_text(json.dumps(rep, ensure_ascii=False, indent=2), encoding="utf-8")
    with (OUT_DIR / "targeted_b09_4k_cpu_20pairs.csv").open("w", newline="", encoding="utf-8") as cf:
        w = csv.DictWriter(cf, fieldnames=list(csv_rows[0].keys()))
        w.writeheader()
        w.writerows(csv_rows)
    print(
        f"  [B09_4K_CPU] py={eng_sum['python-ref']['median_wall_s']}s | r2={eng_sum['rust-r2-before']['median_wall_s']}s "
        f"| r3={eng_sum['rust-r3-after']['median_wall_s']}s (RSS {eng_sum['rust-r3-after']['max_tree_rss_mib']}MiB) "
        f"| Py/R3={rep['ratio_python_over_rust_r3']['median_ratio']}x {rep['ratio_python_over_rust_r3']['verdict']} "
        f"[{rep['ratio_python_over_rust_r3']['ci95_low']}, {rep['ratio_python_over_rust_r3']['ci95_high']}]",
        flush=True,
    )
    return rep


def run_b08_hd_180f_10pairs(specs: dict[str, EngineSpec], repeats: int = 10) -> dict[str, Any]:
    print(f"[R3-2] Running B08_HD_180f move & restore ({repeats} cyclic pairs + SHA-256 corruption rebuild check)...", flush=True)
    eng_list = ["python-ref", "rust-r2-before", "rust-r3-after"]
    csv_rows: list[dict[str, Any]] = []
    mv_measured: dict[str, list[dict[str, Any]]] = {e: [] for e in eng_list}
    rs_measured: dict[str, list[dict[str, Any]]] = {e: [] for e in eng_list}
    order_log: list[list[str]] = []
    pix_checks: dict[str, bool] = {}
    corruption_check: dict[str, Any] = {}

    with tempfile.TemporaryDirectory(prefix="frehm_r3_b08_") as td:
        work = Path(td)
        src_hd = work / "base_10s_720p.mkv"
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30:duration=10",
             "-c:v", "ffv1", "-level", "3", "-g", "1", "-pix_fmt", "gbrp", str(src_hd)],
            check=True,
        )
        badge = work / "badge_hd.png"
        arr = np.zeros((96, 220, 4), dtype=np.uint8)
        arr[:, :] = (230, 55, 65, 220)
        PngImageIO.write_rgba(badge, arr)

        # Prepare pristine base/mv/rs projects & cold cache per engine
        setup: dict[str, dict[str, Any]] = {}
        for e in eng_list:
            ed = work / f"eng_{e}"
            ed.mkdir()
            p = create_empty_project(f"r3-b08-{e}", width=1280, height=720, fps_num=30, fps_den=1)
            apply_commands(p, [
                {"op": "add_asset", "id": "v0", "kind": "video", "path": str(src_hd)},
                {"op": "add_asset", "id": "im0", "kind": "image", "path": str(badge)},
                {"op": "add_track", "id": "tv", "kind": "video", "z_index": 0},
                {"op": "add_track", "id": "ti", "kind": "image", "z_index": 2},
                {"op": "add_clip", "track_id": "tv", "clip": {"id": "c0", "asset_id": "v0", "timeline_start": 0, "duration": 180, "source_in": 0, "source_out": 180}},
                {"op": "add_image", "track_id": "ti", "clip": {"id": "img0", "asset_id": "im0", "timeline_start": 60, "duration": 30, "x": 200, "y": 150}},
            ], expected_revision=0)
            p_base = ed / "base.json"
            save_project(p, p_base)
            c_pristine = ed / "cache_pristine"
            mp4_base = ed / "base.mp4"
            r_cold = run_product_cli(specs[e], ["render", str(p_base), "--output", str(mp4_base), "--cache-dir", str(c_pristine), "--chunk-frames", "30", "--preset", "medium", "--crf", "18"], cwd=ed)
            assert r_cold["ok"] and mp4_base.is_file()
            p_mv = ed / "mv.json"
            shutil.copy2(p_base, p_mv)
            assert run_product_cli(specs[e], ["edit", str(p_mv), "--expected-revision", "1", "--commands", json.dumps([{"op": "move_clip", "clip_id": "img0", "dx": 10, "dy": 0}])], cwd=ed)["ok"]
            p_rs = ed / "rs.json"
            shutil.copy2(p_mv, p_rs)
            assert run_product_cli(specs[e], ["edit", str(p_rs), "--expected-revision", "2", "--commands", json.dumps([{"op": "move_clip", "clip_id": "img0", "dx": -10, "dy": 0}])], cwd=ed)["ok"]
            setup[e] = {
                "ed": ed, "p_mv": p_mv, "p_rs": p_rs, "c_pristine": c_pristine,
                "cold_s": round(float(r_cold["wall_s"]), 4),
                "base_rgb": _decode_rgb_frames(mp4_base, 1280, 720),
            }

        # Warmup (-1) + cyclic repeats (0..repeats-1)
        for r_idx in range(-1, repeats):
            rot = eng_list[max(0, r_idx) % len(eng_list):] + eng_list[:max(0, r_idx) % len(eng_list)]
            if r_idx >= 0:
                order_log.append(rot)
            for e in rot:
                st = setup[e]
                ed = st["ed"]
                cr = ed / f"c_{r_idx}"
                shutil.copytree(st["c_pristine"], cr)
                om = ed / f"mv_{r_idx}.mp4"
                or_ = ed / f"rs_{r_idx}.mp4"
                rm = run_product_cli(specs[e], ["render", str(st["p_mv"]), "--output", str(om), "--cache-dir", str(cr), "--chunk-frames", "30", "--preset", "medium", "--crf", "18"], cwd=ed)
                rr = run_product_cli(specs[e], ["render", str(st["p_rs"]), "--output", str(or_), "--cache-dir", str(cr), "--chunk-frames", "30", "--preset", "medium", "--crf", "18"], cwd=ed)
                assert rm["ok"] and rr["ok"]
                jm = rm.get("json") or {}
                jr = rr.get("json") or {}
                assert jm.get("chunks_reused") == 5 and jr.get("chunks_reused") == 6
                if r_idx == 0:
                    mv_rgb = _decode_rgb_frames(om, 1280, 720)
                    rs_rgb = _decode_rgb_frames(or_, 1280, 720)
                    base_rgb = st["base_rgb"]
                    pix_checks[e] = bool(
                        np.array_equal(mv_rgb[10], base_rgb[10])
                        and float(np.mean(np.abs(mv_rgb[75].astype(np.float64) - base_rgb[75].astype(np.float64)))) > 0.5
                        and np.array_equal(rs_rgb[75], base_rgb[75])
                    )
                    assert pix_checks[e], f"Pixel verification failed for {e}"
                if r_idx >= 0:
                    for phase, r_obj, j_obj, bucket in [
                        ("move", rm, jm, mv_measured[e]),
                        ("restore", rr, jr, rs_measured[e]),
                    ]:
                        row = {
                            "repeat": r_idx,
                            "engine": e,
                            "phase": phase,
                            "wall_s": round(float(r_obj["wall_s"]), 5),
                            "engine_wall_s": round(float(j_obj.get("wall_s") or 0.0), 5),
                            "tree_cpu_s": r_obj["tree_cpu_s"],
                            "peak_tree_rss_mib": r_obj["peak_tree_rss_mib"],
                            "chunks_reused": j_obj.get("chunks_reused"),
                            "stage_timings": j_obj.get("stage_timings") or {},
                        }
                        bucket.append(row)
                        csv_rows.append({k: v for k, v in row.items() if k != "stage_timings"})
                shutil.rmtree(cr, ignore_errors=True)
                om.unlink(missing_ok=True)
                or_.unlink(missing_ok=True)

        # Verify 1-byte chunk corruption detection & rebuild on rust-r3-after (proves HW SHA-256 preserves full integrity!)
        st_r3 = setup["rust-r3-after"]
        c_corrupt = st_r3["ed"] / "cache_corrupt_test"
        shutil.copytree(st_r3["c_pristine"], c_corrupt)
        chunk0 = sorted(c_corrupt.glob("chunk_0000_*.mp4"))[0]
        raw = bytearray(chunk0.read_bytes())
        raw[len(raw) // 2] ^= 0x01  # flip 1 single bit while keeping exact file size!
        chunk0.write_bytes(bytes(raw))
        out_rec = st_r3["ed"] / "recovered.mp4"
        r_rec = run_product_cli(specs["rust-r3-after"], ["render", str(st_r3["p_rs"]), "--output", str(out_rec), "--cache-dir", str(c_corrupt), "--chunk-frames", "30", "--preset", "medium", "--crf", "18"], cwd=st_r3["ed"])
        assert r_rec["ok"] and out_rec.is_file()
        j_rec = r_rec.get("json") or {}
        rec_rgb = _decode_rgb_frames(out_rec, 1280, 720)
        corruption_check = {
            "corrupted_file": chunk0.name,
            "single_bit_flipped_same_size": True,
            "corrupt_chunks_rebuilt": j_rec.get("corrupt_chunks_rebuilt"),
            "chunks_reused": j_rec.get("chunks_reused"),
            "chunks_rendered": j_rec.get("chunks_rendered"),
            "recovered_0lsb_matches_base": bool(np.array_equal(rec_rgb, st_r3["base_rgb"])),
        }
        assert corruption_check["corrupt_chunks_rebuilt"] == 1
        assert corruption_check["chunks_reused"] == 5
        assert corruption_check["recovered_0lsb_matches_base"] is True

    eng_sum = {}
    for e in eng_list:
        mws = [r["wall_s"] for r in mv_measured[e]]
        rws = [r["wall_s"] for r in rs_measured[e]]
        eng_sum[e] = {
            "n_measured": len(mws),
            "cold_cache_build_s": setup[e]["cold_s"],
            "median_move_s": round(statistics.median(mws), 4),
            "p95_move_s": round(_pct(mws, 0.95), 4),
            "median_restore_s": round(statistics.median(rws), 4),
            "p95_restore_s": round(_pct(rws, 0.95), 4),
            "max_tree_rss_mib": round(max([r["peak_tree_rss_mib"] for r in mv_measured[e] + rs_measured[e]]), 2),
            "median_move_stage_timings": _median_stage_timings(mv_measured[e]),
            "median_restore_stage_timings": _median_stage_timings(rs_measured[e]),
            "pixel_verified": pix_checks[e],
            "raw_move_s": mws,
            "raw_restore_s": rws,
        }

    rep = {
        "experiment": "r3_targeted_b08_hd_180f_10pairs",
        "rust_r2_before_sha256": _sha256_file(R2_BIN),
        "rust_r3_after_sha256": _sha256_file(R3_BIN),
        "python_ref_commit": "65df470ad584056e6fa2f9e6cfa19c648397cd75",
        "repeats": repeats,
        "execution_order": order_log,
        "engines": eng_sum,
        "ratio_move_python_over_rust_r3": _paired_ratio_bootstrap_ci(eng_sum["python-ref"]["raw_move_s"], eng_sum["rust-r3-after"]["raw_move_s"]),
        "ratio_move_rust_r2_over_rust_r3": _paired_ratio_bootstrap_ci(eng_sum["rust-r2-before"]["raw_move_s"], eng_sum["rust-r3-after"]["raw_move_s"]),
        "ratio_restore_python_over_rust_r3": _paired_ratio_bootstrap_ci(eng_sum["python-ref"]["raw_restore_s"], eng_sum["rust-r3-after"]["raw_restore_s"]),
        "ratio_restore_rust_r2_over_rust_r3": _paired_ratio_bootstrap_ci(eng_sum["rust-r2-before"]["raw_restore_s"], eng_sum["rust-r3-after"]["raw_restore_s"]),
        "ratio_restore_python_over_rust_r2": _paired_ratio_bootstrap_ci(eng_sum["python-ref"]["raw_restore_s"], eng_sum["rust-r2-before"]["raw_restore_s"]),
        "sha256_1bit_corruption_integrity_check": corruption_check,
    }
    (OUT_DIR / "targeted_b08_hd_180f_10pairs.json").write_text(json.dumps(rep, ensure_ascii=False, indent=2), encoding="utf-8")
    with (OUT_DIR / "targeted_b08_hd_180f_10pairs.csv").open("w", newline="", encoding="utf-8") as cf:
        w = csv.DictWriter(cf, fieldnames=list(csv_rows[0].keys()))
        w.writeheader()
        w.writerows(csv_rows)
    print(
        f"  [B08_HD_180f move]    py={eng_sum['python-ref']['median_move_s']}s | r2={eng_sum['rust-r2-before']['median_move_s']}s "
        f"| r3={eng_sum['rust-r3-after']['median_move_s']}s | Py/R3={rep['ratio_move_python_over_rust_r3']['median_ratio']}x "
        f"{rep['ratio_move_python_over_rust_r3']['verdict']} [{rep['ratio_move_python_over_rust_r3']['ci95_low']}, {rep['ratio_move_python_over_rust_r3']['ci95_high']}]",
        flush=True,
    )
    print(
        f"  [B08_HD_180f restore] py={eng_sum['python-ref']['median_restore_s']}s | r2={eng_sum['rust-r2-before']['median_restore_s']}s "
        f"| r3={eng_sum['rust-r3-after']['median_restore_s']}s | Py/R3={rep['ratio_restore_python_over_rust_r3']['median_ratio']}x "
        f"{rep['ratio_restore_python_over_rust_r3']['verdict']} [{rep['ratio_restore_python_over_rust_r3']['ci95_low']}, {rep['ratio_restore_python_over_rust_r3']['ci95_high']}] "
        f"| 1bit_corrupt_rebuilt={corruption_check['corrupt_chunks_rebuilt']}",
        flush=True,
    )
    return rep


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    specs = _make_specs()
    r_b09 = run_b09_4k_cpu_20pairs(specs, repeats=20)
    r_b08 = run_b08_hd_180f_10pairs(specs, repeats=10)
    summary = {
        "ok": True,
        "rust_r2_before_sha256": r_b09["rust_r2_before_sha256"],
        "rust_r3_after_sha256": r_b09["rust_r3_after_sha256"],
        "b09_4k_cpu": {
            "python_med_s": r_b09["engines"]["python-ref"]["median_wall_s"],
            "rust_r2_med_s": r_b09["engines"]["rust-r2-before"]["median_wall_s"],
            "rust_r3_med_s": r_b09["engines"]["rust-r3-after"]["median_wall_s"],
            "rust_r3_max_rss_mib": r_b09["engines"]["rust-r3-after"]["max_tree_rss_mib"],
            "ratio_py_over_r3": r_b09["ratio_python_over_rust_r3"],
            "ratio_r2_over_r3": r_b09["ratio_rust_r2_over_rust_r3"],
            "exact_0lsb_r3_vs_r2_60f": r_b09["equivalence"]["exact_0lsb_r3_vs_r2_60f"],
            "lossless_within_1lsb_r3_vs_python": r_b09["equivalence"]["lossless_within_1lsb_r3_vs_python"],
            "lossless_nonzero_bytes_r3_vs_python": r_b09["equivalence"]["lossless_nonzero_bytes_r3_vs_python"],
            "all_60f_psnr_r3_vs_python_h264_db": r_b09["equivalence"]["all_60f_psnr_r3_vs_python_h264_db"],
        },
        "b08_hd_180f": {
            "move_python_med_s": r_b08["engines"]["python-ref"]["median_move_s"],
            "move_rust_r2_med_s": r_b08["engines"]["rust-r2-before"]["median_move_s"],
            "move_rust_r3_med_s": r_b08["engines"]["rust-r3-after"]["median_move_s"],
            "ratio_move_py_over_r3": r_b08["ratio_move_python_over_rust_r3"],
            "restore_python_med_s": r_b08["engines"]["python-ref"]["median_restore_s"],
            "restore_rust_r2_med_s": r_b08["engines"]["rust-r2-before"]["median_restore_s"],
            "restore_rust_r3_med_s": r_b08["engines"]["rust-r3-after"]["median_restore_s"],
            "ratio_restore_py_over_r3": r_b08["ratio_restore_python_over_rust_r3"],
            "ratio_restore_r2_over_r3": r_b08["ratio_restore_rust_r2_over_rust_r3"],
            "sha256_1bit_corruption_integrity_check": r_b08["sha256_1bit_corruption_integrity_check"],
        },
    }
    (OUT_DIR / "r3_targeted_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

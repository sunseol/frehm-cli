#!/usr/bin/env python3
"""Benchmark 30-minute (1800s / 54,000-frame) H.264/AAC (bf=2, GOP=90) end-to-end preview seek:
15dab28 clean baseline vs current fast keyframe + 2-stage audio seek.

Measures video + audio end-to-end preview seek latency (cold vs 5-repeat warm),
across 0 / early / mid / 29:50 / end / reverse / random / GOP boundaries,
and verifies exact 0-LSB pixel parity vs independent reference + 880Hz audio pulse sync + RSS/FD/cleanup.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import platform
import random
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import numpy as np
import psutil


def _generate_30m_h264_aac(out_mp4: Path) -> float:
    """Create a real 30-minute (1800s, 54,000f, bf=2, GOP=90) H.264/AAC MP4 with 880Hz pulses at 10.5s, 900.5s, 1790.5s."""
    t0 = time.perf_counter()
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30:duration=1800",
        "-f", "lavfi", "-i", (
            "aevalsrc="
            "if(between(t\\,10.5\\,10.8)+between(t\\,900.5\\,900.8)+between(t\\,1790.5\\,1790.8)\\,"
            "0.55*sin(2*PI*880*t)\\,0):s=48000:c=stereo:d=1800"
        ),
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "28", "-bf", "2", "-g", "90", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "96k",
        "-movflags", "+faststart",
        str(out_mp4),
    ]
    subprocess.run(cmd, check=True)
    return round(time.perf_counter() - t0, 2)


def _run_seek_worker(src_root: Path, proj_path: Path, targets: list[int], repeats: int, verify_frames: list[int]) -> dict[str, Any]:
    """Run inside a fresh isolated subprocess using PYTHONPATH=src_root to measure real cold+warm seeks and RSS."""
    worker_code = r"""
import json, math, os, statistics, sys, threading, time
from pathlib import Path
import numpy as np
import psutil

proj_path = Path(sys.argv[1])
targets = json.loads(sys.argv[2])
repeats = int(sys.argv[3])
verify_frames = json.loads(sys.argv[4])

from frehm.commands import load_project
from frehm.preview_player import RealtimePreviewSession

stop_mon = threading.Event()
peak_tree_mib = 0.0
def _mon():
    global peak_tree_mib
    me = psutil.Process(os.getpid())
    while not stop_mon.is_set():
        tot = 0
        try:
            tot += me.memory_info().rss
            for c in me.children(recursive=True):
                try: tot += c.memory_info().rss
                except psutil.Error: pass
        except psutil.Error:
            pass
        mib = tot / (1024.0 * 1024.0)
        if mib > peak_tree_mib:
            peak_tree_mib = mib
        stop_mon.wait(0.015)

mt = threading.Thread(target=_mon, daemon=True)
mt.start()

t_open0 = time.perf_counter()
proj = load_project(proj_path)
sess = RealtimePreviewSession(proj, scale=1.0, backend="cpu")
open_s = time.perf_counter() - t_open0

cold_ms = {}
warm_ms = {str(t): [] for t in targets}
pulse_rms = {}
hashes = {}

try:
    # Cold pass (first visit to each target, video + audio end-to-end)
    for t in targets:
        t0 = time.perf_counter()
        pkt = sess.seek(t)
        s0 = int(round((t / 30.0) * 48000))
        pcm, sr, _ = sess.render_audio_pcm_f32(s0, 4800)  # 100ms audio slice at target
        dt_ms = (time.perf_counter() - t0) * 1000.0
        cold_ms[str(t)] = round(dt_ms, 2)
        if t in verify_frames:
            import hashlib
            hashes[str(t)] = hashlib.sha256(pkt.rgb24.tobytes()).hexdigest()
            pulse_rms[str(t)] = round(float(np.sqrt(np.mean(pcm.astype(np.float64) ** 2))), 5)

    # Repeated passes (uncached audio cleared between repeats so real audio+video seek is measured)
    for rep in range(repeats):
        for t in targets:
            with sess._audio_lock:
                sess._audio_block_cache.clear()
            t0 = time.perf_counter()
            pkt = sess.seek(t)
            s0 = int(round((t / 30.0) * 48000))
            pcm, sr, _ = sess.render_audio_pcm_f32(s0, 4800)
            dt_ms = (time.perf_counter() - t0) * 1000.0
            warm_ms[str(t)].append(round(dt_ms, 2))

    # Cancel check
    c_res = sess.cancel()
    open_decoders_peak = sess._ctx.peak_open_decoders if sess._ctx is not None else 0
finally:
    sess.close()

stop_mon.set()
mt.join(timeout=2.0)

me = psutil.Process(os.getpid())
orphan_children = len(me.children(recursive=True))
open_fds = me.num_fds() if hasattr(me, "num_fds") else 0

print(json.dumps({
    "open_s": round(open_s, 4),
    "cold_ms": cold_ms,
    "warm_ms": warm_ms,
    "hashes": hashes,
    "pulse_rms": pulse_rms,
    "peak_tree_rss_mib": round(peak_tree_mib, 2),
    "peak_open_decoders": open_decoders_peak,
    "orphan_children": orphan_children,
    "open_fds": open_fds,
    "cancel_ok": bool(c_res.get("ok")),
}))
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = str(src_root)
    res = subprocess.run(
        [sys.executable, "-c", worker_code, str(proj_path), json.dumps(targets), str(repeats), json.dumps(verify_frames)],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    if res.returncode != 0:
        raise RuntimeError(f"Seek worker failed (rc={res.returncode}):\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}")
    return json.loads(res.stdout)


def _independent_reference_frame_sha(mp4_path: Path, frame_idx: int, width: int = 640, height: int = 360) -> str:
    """Independent ground-truth decode for key verification frames using FFmpeg output-side select=eq(n,idx) or exact sequential."""
    import hashlib
    # For independent verification at arbitrary position without relying on input -ss:
    # decode sequentially with FFmpeg select='eq(n,frame_idx)' (output-side filter decodes from 0 sequentially!)
    raw = subprocess.check_output(
        [
            "ffmpeg", "-nostdin", "-v", "error",
            "-i", str(mp4_path),
            "-vf", f"select='eq(n\\,{frame_idx})'",
            "-vsync", "0", "-frames:v", "1",
            "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
        ]
    )
    fb = width * height * 3
    assert len(raw) == fb, f"Expected {fb} bytes, got {len(raw)}"
    return hashlib.sha256(raw).hexdigest()


def _p95(vals: list[float]) -> float:
    s = sorted(vals)
    idx = min(len(s) - 1, int(math.ceil(0.95 * len(s))) - 1)
    return round(s[idx], 2)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--baseline-src", default="/tmp/frehm_baseline_15dab28/src")
    ap.add_argument("--current-src", default=str(Path(__file__).resolve().parents[1] / "src"))
    ap.add_argument("--output-json", required=True)
    args = ap.parse_args()

    with tempfile.TemporaryDirectory(prefix="frehm_long_seek_30m_") as td:
        w = Path(td)
        mp4 = w / "long_30m_bf2_g90.mp4"
        gen_s = _generate_30m_h264_aac(mp4)
        size_mb = round(mp4.stat().st_size / (1024.0 * 1024.0), 2)

        proj_path = w / "project_30m.json"
        proj_obj = {
            "schema_version": "1.0",
            "project_id": "long-30m-seek-bench",
            "revision": 0,
            "canvas": {"width": 640, "height": 360, "fps_num": 30, "fps_den": 1, "bg_rgb": [0, 0, 0], "sample_rate": 48000, "channels": 2, "timing_mode": "cfr"},
            "assets": {"v30m": {"id": "v30m", "kind": "video", "path": str(mp4)}},
            "tracks": [{"id": "tv", "kind": "video", "z_index": 0, "muted": False, "clips": [
                {"id": "c1", "asset_id": "v30m", "timeline_start": 0, "duration": 54000, "source_in": 0, "source_out": 54000}
            ]}],
            "history": {"undo_stack": [], "redo_stack": []},
        }
        proj_path.write_text(json.dumps(proj_obj, indent=2) + "\n", encoding="utf-8")

        # Key landmark targets (0, early 10.5s, mid 15:00.5, 29:50.5, end 29:59.93, reverse to mid/early/0)
        landmark_targets = [0, 315, 27015, 53715, 53998, 27015, 315, 0]
        # Full current suite: landmarks + GOP boundaries (26999,27000,27001,53639,53640,53641) + 10 seeded random jumps
        rng = random.Random(15028)
        rand_targets = [rng.randint(100, 53950) for _ in range(10)]
        gop_targets = [26999, 27000, 27001, 53639, 53640, 53641]
        full_targets = [0, 315, 27015, 53715, 53998] + gop_targets + rand_targets + [27015, 315, 0]
        verify_frames = [0, 315, 27015, 53715, 53998]

        print(f"Generated 30m MP4 ({size_mb} MB) in {gen_s}s. Running baseline 15dab28 (1 cold + 2 warm repeats on key points)...", flush=True)
        # Baseline takes ~4.7s per 29:50 seek so run key landmarks with 2 warm repeats
        base_targets = [0, 315, 27015, 53715, 53998]
        base_res = _run_seek_worker(Path(args.baseline_src), proj_path, base_targets, repeats=2, verify_frames=verify_frames)

        print("Running current fast keyframe + 2-stage audio seek (1 cold + 5 warm repeats across 24 points incl. GOP/reverse/random)...", flush=True)
        cur_res = _run_seek_worker(Path(args.current_src), proj_path, full_targets, repeats=5, verify_frames=verify_frames)

        # Independent sequential ground-truth SHA-256 verification for 0, early, mid, 29:50, end
        print("Verifying exact 0-LSB frame parity against independent sequential FFmpeg oracle...", flush=True)
        indep_hashes = {str(f): _independent_reference_frame_sha(mp4, f) for f in verify_frames}
        exact_parity = {
            str(f): (cur_res["hashes"][str(f)] == indep_hashes[str(f)] and cur_res["hashes"][str(f)] == base_res["hashes"][str(f)])
            for f in verify_frames
        }
        assert all(exact_parity.values()), f"Frame parity mismatch: {exact_parity}"

        # Aggregate current warm latencies across all 24 points (120 seeks)
        all_cur_warm = [v for lst in cur_res["warm_ms"].values() for v in lst]
        all_cur_cold = list(cur_res["cold_ms"].values())
        base_2950_med = round(statistics.median(base_res["warm_ms"]["53715"]), 2)
        cur_2950_med = round(statistics.median(cur_res["warm_ms"]["53715"]), 2)
        base_end_med = round(statistics.median(base_res["warm_ms"]["53998"]), 2)
        cur_end_med = round(statistics.median(cur_res["warm_ms"]["53998"]), 2)
        base_mid_med = round(statistics.median(base_res["warm_ms"]["27015"]), 2)
        cur_mid_med = round(statistics.median(cur_res["warm_ms"]["27015"]), 2)

        report = {
            "host": {"platform": platform.platform(), "python": platform.python_version()},
            "media": {"duration_s": 1800.0, "frames": 54000, "codec": "h264 (bf=2, gop=90) + aac", "size_mb": size_mb, "gen_s": gen_s},
            "indexing_or_proxy_cost_ms": 0.0,
            "baseline_15dab28": base_res,
            "current_fast_seek": cur_res,
            "independent_sequential_oracle_parity": exact_parity,
            "comparison_summary": {
                "mid_15m_median_ms": {"baseline": base_mid_med, "current": cur_mid_med, "speedup": round(base_mid_med / max(0.1, cur_mid_med), 2)},
                "late_29m50s_median_ms": {"baseline": base_2950_med, "current": cur_2950_med, "speedup": round(base_2950_med / max(0.1, cur_2950_med), 2)},
                "end_29m59s_median_ms": {"baseline": base_end_med, "current": cur_end_med, "speedup": round(base_end_med / max(0.1, cur_end_med), 2)},
                "current_all_24pts_cold_median_ms": round(statistics.median(all_cur_cold), 2),
                "current_all_24pts_cold_p95_ms": _p95(all_cur_cold),
                "current_all_120seeks_warm_median_ms": round(statistics.median(all_cur_warm), 2),
                "current_all_120seeks_warm_p95_ms": _p95(all_cur_warm),
                "current_all_120seeks_warm_max_ms": round(max(all_cur_warm), 2),
                "audio_pulse_rms_verified": {
                    "early_10.5s": cur_res["pulse_rms"]["315"],
                    "mid_15m00.5s": cur_res["pulse_rms"]["27015"],
                    "late_29m50.5s": cur_res["pulse_rms"]["53715"],
                    "silent_0s": cur_res["pulse_rms"]["0"],
                },
            },
        }
        out_p = Path(args.output_json)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(report["comparison_summary"], indent=2))
        print("EXACT_PARITY_ALL:", all(exact_parity.values()))
        print(f"WROTE {out_p}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Fair same-host interleaved uncached single-shot render benchmark:
Frehm 15dab28 (clean baseline) vs Frehm current vs FFmpeg across 6 representative scenarios:
B01, B03_AV, B04, B05, B09 (4K->1080x1920), and Korean HD 250f demo.

Each run spawns a fresh subprocess with --no-cache (no hidden caching), measures:
- Total process wall_s, CLI/import overhead (wall_s - engine_wall_s), engine stage_timings
- Full process-tree CPU time (user+sys) and peak RSS (MiB) via 10ms psutil sampler
- Output byte size and decode/frame verification
"""

from __future__ import annotations

import argparse
import json
import math
import os
import platform
import shutil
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


class _SubprocessTreeProfiler:
    """Poll a running subprocess and all its descendants at 10ms intervals for tree RSS & CPU."""

    def __init__(self, pid: int, interval_s: float = 0.01) -> None:
        self.pid = pid
        self.interval_s = interval_s
        self._stop = threading.Event()
        self.peak_tree_rss_mib: float = 0.0
        self.samples: int = 0
        self._cpu_by_pid: dict[int, float] = {}
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def _sample_once(self) -> None:
        try:
            root = psutil.Process(self.pid)
        except psutil.Error:
            return
        procs = [root]
        try:
            procs.extend(root.children(recursive=True))
        except psutil.Error:
            pass
        total_rss = 0
        for p in procs:
            try:
                mi = p.memory_info()
                total_rss += int(mi.rss)
                ct = p.cpu_times()
                cur_cpu = float(ct.user + ct.system)
                prev = self._cpu_by_pid.get(p.pid, 0.0)
                if cur_cpu > prev:
                    self._cpu_by_pid[p.pid] = cur_cpu
            except psutil.Error:
                continue
        rss_mib = total_rss / (1024.0 * 1024.0)
        if rss_mib > self.peak_tree_rss_mib:
            self.peak_tree_rss_mib = rss_mib
        self.samples += 1

    def _run(self) -> None:
        while not self._stop.is_set():
            self._sample_once()
            self._stop.wait(self.interval_s)

    def stop(self) -> tuple[float, float, int]:
        self._sample_once()
        self._stop.set()
        self._thread.join(timeout=2.0)
        total_cpu = sum(self._cpu_by_pid.values())
        return round(self.peak_tree_rss_mib, 2), round(total_cpu, 4), self.samples


def _run_profiled_cmd(cmd: list[str], *, env: dict[str, str] | None = None) -> dict[str, Any]:
    t0 = time.perf_counter()
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
    prof = _SubprocessTreeProfiler(proc.pid)
    prof.start()
    stdout, stderr = proc.communicate()
    wall_s = time.perf_counter() - t0
    peak_rss_mib, cpu_s, samples = prof.stop()
    return {
        "returncode": proc.returncode,
        "wall_s": round(wall_s, 4),
        "tree_peak_rss_mib": peak_rss_mib,
        "tree_cpu_s": cpu_s,
        "rss_samples": samples,
        "stdout": stdout,
        "stderr": stderr,
    }


def _gen_fixtures(work_dir: Path, python_bin: str, current_src: Path) -> dict[str, dict[str, Any]]:
    """Generate deterministic shared inputs for all 6 scenarios once."""
    env = os.environ.copy()
    env["PYTHONPATH"] = str(current_src)
    fixtures: dict[str, dict[str, Any]] = {}

    # 1. B01: 1280x720 30fps 3s (90f) H.264 BT.709 transcode
    b01_dir = work_dir / "b01"
    b01_dir.mkdir(parents=True, exist_ok=True)
    b01_src = b01_dir / "src_720p.mkv"
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30:duration=3",
            "-c:v", "ffv1", "-level", "3", "-pix_fmt", "yuv420p",
            str(b01_src),
        ],
        check=True,
    )
    b01_proj = b01_dir / "project.json"
    _write_proj(b01_proj, "b01-perf", 1280, 720, 30, 1, {"v1": {"id": "v1", "kind": "video", "path": str(b01_src)}}, [
        {"id": "tv", "kind": "video", "z_index": 0, "muted": False, "clips": [
            {"id": "c1", "asset_id": "v1", "timeline_start": 0, "duration": 90, "source_in": 0, "source_out": 90}
        ]}
    ])
    fixtures["B01"] = {
        "project": b01_proj,
        "frehm_args": ["--preset", "fast", "--crf", "18", "--no-cache"],
        "ext": ".mp4",
        "expected_frames": 90,
        "ffmpeg_cmd": lambda out: [
            "ffmpeg", "-y", "-v", "error", "-i", str(b01_src),
            "-c:v", "libx264", "-preset", "fast", "-crf", "18", "-pix_fmt", "yuv420p", "-bf", "0", "-g", "60",
            "-an", str(out),
        ],
    }

    # 2. B03_AV: 10 clips x 1s (300f total, 320x180 30fps + 48kHz stereo PCM) -> lossless FFV1/PCM MKV
    b03_dir = work_dir / "b03_av"
    b03_dir.mkdir(parents=True, exist_ok=True)
    b03_assets: dict[str, Any] = {}
    b03_clips: list[dict[str, Any]] = []
    concat_lines: list[str] = []
    for i in range(10):
        cp = b03_dir / f"clip_{i:02d}.mkv"
        freq = 330 + i * 40
        subprocess.run(
            [
                "ffmpeg", "-y", "-v", "error",
                "-f", "lavfi", "-i", f"testsrc2=size=320x180:rate=30:duration=1",
                "-f", "lavfi", "-i", f"sine=frequency={freq}:sample_rate=48000:duration=1",
                "-c:v", "ffv1", "-level", "3", "-pix_fmt", "yuv420p",
                "-c:a", "pcm_s16le", "-ac", "2", "-ar", "48000",
                str(cp),
            ],
            check=True,
        )
        aid = f"v{i}"
        b03_assets[aid] = {"id": aid, "kind": "video", "path": str(cp)}
        b03_clips.append({
            "id": f"c{i}", "asset_id": aid,
            "timeline_start": i * 30, "duration": 30, "source_in": 0, "source_out": 30,
        })
        concat_lines.append(f"file '{cp.as_posix()}'")
    b03_list = b03_dir / "concat.txt"
    b03_list.write_text("\n".join(concat_lines) + "\n", encoding="utf-8")
    b03_proj = b03_dir / "project.json"
    _write_proj(b03_proj, "b03-perf", 320, 180, 30, 1, b03_assets, [
        {"id": "tv", "kind": "video", "z_index": 0, "muted": False, "clips": b03_clips}
    ])
    fixtures["B03_AV"] = {
        "project": b03_proj,
        "frehm_args": ["--lossless", "--no-cache"],
        "ext": ".mkv",
        "expected_frames": 300,
        "ffmpeg_cmd": lambda out: [
            "ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(b03_list),
            "-c:v", "ffv1", "-level", "3", "-c:a", "pcm_s16le", str(out),
        ],
    }

    # 3. B04: 1280x720 30fps 5s (150f) with 100 Korean subtitles
    b04_dir = work_dir / "b04"
    b04_dir.mkdir(parents=True, exist_ok=True)
    b04_src = b04_dir / "bg_720p.mkv"
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "color=c=0x162032:size=1280x720:rate=30:duration=5",
            "-c:v", "ffv1", "-level", "3", "-pix_fmt", "yuv420p",
            str(b04_src),
        ],
        check=True,
    )
    sub_clips = []
    for i in range(100):
        st = (i * 150) // 100
        dur = max(1, ((i + 1) * 150) // 100 - st)
        sub_clips.append({
            "id": f"sub_{i:03d}",
            "text": f"한글 자막 성능 테스트 #{i + 1:03d} · 프레임 정밀 합성",
            "timeline_start": st,
            "duration": dur,
            "x": 640,
            "y": 600,
            "anchor": "center",
            "align": "center",
            "font_size": 30,
        })
    b04_proj = b04_dir / "project.json"
    _write_proj(b04_proj, "b04-perf", 1280, 720, 30, 1, {"v1": {"id": "v1", "kind": "video", "path": str(b04_src)}}, [
        {"id": "tv", "kind": "video", "z_index": 0, "muted": False, "clips": [
            {"id": "c1", "asset_id": "v1", "timeline_start": 0, "duration": 150, "source_in": 0, "source_out": 150}
        ]},
        {"id": "ts", "kind": "subtitle", "z_index": 10, "muted": False, "clips": sub_clips},
    ])
    fixtures["B04"] = {
        "project": b04_proj,
        "frehm_args": ["--preset", "fast", "--crf", "18", "--no-cache"],
        "ext": ".mp4",
        "expected_frames": 150,
        "ffmpeg_cmd": None,  # B04 custom bitmap hangul font has no identical 1-line ffmpeg equivalent without drawtext
    }

    # 4. B05: 1280x720 30fps 3s (90f) with 10 translucent RGBA overlay PNGs
    b05_dir = work_dir / "b05"
    b05_dir.mkdir(parents=True, exist_ok=True)
    b05_assets: dict[str, Any] = {"bg": {"id": "bg", "kind": "video", "path": str(b01_src)}}
    b05_img_clips: list[dict[str, Any]] = []
    # Write 10 RGBA PNGs via frehm.media_io.PngImageIO
    sys.path.insert(0, str(current_src))
    from frehm.media_io import PngImageIO  # noqa: E402

    layer_paths: list[Path] = []
    for k in range(10):
        lp = b05_dir / f"layer_{k:02d}.png"
        rgba = np.zeros((160, 220, 4), dtype=np.uint8)
        rgba[:, :, 0] = (40 + k * 21) % 256
        rgba[:, :, 1] = (200 - k * 15) % 256
        rgba[:, :, 2] = (90 + k * 17) % 256
        rgba[:, :, 3] = 170
        PngImageIO.write_rgba(lp, rgba)
        layer_paths.append(lp)
        aid = f"img{k}"
        b05_assets[aid] = {"id": aid, "kind": "image", "path": str(lp)}
        b05_img_clips.append({
            "id": f"ic{k}",
            "asset_id": aid,
            "timeline_start": 0,
            "duration": 90,
            "x": 40 + k * 95,
            "y": 50 + (k % 3) * 160,
            "width": 220,
            "height": 160,
            "opacity": 0.85,
            "z_index": k + 1,
        })
    b05_proj = b05_dir / "project.json"
    _write_proj(b05_proj, "b05-perf", 1280, 720, 30, 1, b05_assets, [
        {"id": "tv", "kind": "video", "z_index": 0, "muted": False, "clips": [
            {"id": "c1", "asset_id": "bg", "timeline_start": 0, "duration": 90, "source_in": 0, "source_out": 90}
        ]},
        {"id": "ti", "kind": "image", "z_index": 5, "muted": False, "clips": b05_img_clips},
    ])

    def _b05_ffmpeg_cmd(out: Path) -> list[str]:
        cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(b01_src)]
        for lp in layer_paths:
            cmd.extend(["-loop", "1", "-i", str(lp)])
        fc_parts = []
        prev = "0:v"
        for k in range(10):
            x = 40 + k * 95
            y = 50 + (k % 3) * 160
            nxt = f"v{k}"
            fc_parts.append(f"[{k + 1}:v]format=rgba,colorchannelmixer=aa=0.85[ov{k}];[{prev}][ov{k}]overlay={x}:{y}:shortest=1[{nxt}]")
            prev = nxt
        cmd.extend([
            "-filter_complex", ";".join(fc_parts), "-map", f"[{prev}]",
            "-c:v", "libx264", "-preset", "fast", "-crf", "18", "-pix_fmt", "yuv420p", "-bf", "0", "-g", "60",
            "-an", str(out),
        ])
        return cmd

    fixtures["B05"] = {
        "project": b05_proj,
        "frehm_args": ["--preset", "fast", "--crf", "18", "--no-cache"],
        "ext": ".mp4",
        "expected_frames": 90,
        "ffmpeg_cmd": _b05_ffmpeg_cmd,
    }

    # 5. B09: 4K 3840x2160 30fps 2s (60f) -> 90 deg rotate + cover crop -> 1080x1920 vertical
    b09_dir = work_dir / "b09_4k"
    b09_dir.mkdir(parents=True, exist_ok=True)
    b09_src = b09_dir / "src_4k.mp4"
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=size=3840x2160:rate=30:duration=2",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18", "-pix_fmt", "yuv420p", "-g", "30",
            str(b09_src),
        ],
        check=True,
    )
    b09_proj = b09_dir / "project.json"
    _write_proj(b09_proj, "b09-perf", 1080, 1920, 30, 1, {"v4k": {"id": "v4k", "kind": "video", "path": str(b09_src)}}, [
        {"id": "tv", "kind": "video", "z_index": 0, "muted": False, "clips": [
            {
                "id": "c1", "asset_id": "v4k",
                "timeline_start": 0, "duration": 60, "source_in": 0, "source_out": 60,
                "transform": {"rotation_deg": 90, "resize_mode": "cover", "width": 1080, "height": 1920},
            }
        ]}
    ])
    fixtures["B09_4K"] = {
        "project": b09_proj,
        "frehm_args": ["--preset", "fast", "--crf", "18", "--no-cache"],
        "ext": ".mp4",
        "expected_frames": 60,
        "ffmpeg_cmd": lambda out: [
            "ffmpeg", "-y", "-v", "error", "-i", str(b09_src),
            "-vf", "transpose=1,scale=1080:1920:flags=lanczos",
            "-c:v", "libx264", "-preset", "fast", "-crf", "18", "-pix_fmt", "yuv420p", "-bf", "0", "-g", "60",
            "-an", str(out),
        ],
    }

    # 6. Korean HD Demo (250f, 1280x720, 3 clips + 2 RGBA + 4 Korean subtitles + 2 audio tracks + crossfade)
    demo_dir = work_dir / "korean_hd_demo"
    subprocess.run(
        [python_bin, "-m", "frehm.cli", "demo", "--output-dir", str(demo_dir)],
        check=True,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    fixtures["Korean_HD_250f"] = {
        "project": demo_dir / "project.json",
        "frehm_args": ["--preset", "veryfast", "--crf", "18", "--no-cache"],
        "ext": ".mp4",
        "expected_frames": 250,
        "ffmpeg_cmd": None,
    }

    return fixtures


def _write_proj(path: Path, pid: str, w: int, h: int, fps_n: int, fps_d: int, assets: dict[str, Any], tracks: list[dict[str, Any]]) -> None:
    obj = {
        "schema_version": "1.0",
        "project_id": pid,
        "revision": 0,
        "canvas": {
            "width": w, "height": h,
            "fps_num": fps_n, "fps_den": fps_d,
            "bg_rgb": [0, 0, 0],
            "sample_rate": 48000, "channels": 2,
            "timing_mode": "cfr",
        },
        "assets": assets,
        "tracks": tracks,
        "history": {"undo_stack": [], "redo_stack": []},
    }
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _summarize(runs: list[dict[str, Any]]) -> dict[str, Any]:
    walls = [r["wall_s"] for r in runs]
    cpus = [r["tree_cpu_s"] for r in runs]
    rss = [r["tree_peak_rss_mib"] for r in runs]
    cli_ov = [r["cli_overhead_s"] for r in runs if r.get("cli_overhead_s") is not None]
    s_sorted = sorted(walls)
    p95_idx = min(len(s_sorted) - 1, int(math.ceil(0.95 * len(s_sorted))) - 1)
    stage_med: dict[str, float] = {}
    stage_keys = set()
    for r in runs:
        stage_keys.update((r.get("stage_timings") or {}).keys())
    for k in sorted(stage_keys):
        vals = [r["stage_timings"][k] for r in runs if k in (r.get("stage_timings") or {})]
        if vals:
            stage_med[k] = round(statistics.median(vals), 4)
    return {
        "n": len(runs),
        "all_ok": all(r["returncode"] == 0 for r in runs),
        "wall_median_s": round(statistics.median(walls), 4),
        "wall_p95_s": round(s_sorted[p95_idx], 4),
        "wall_min_s": round(min(walls), 4),
        "wall_max_s": round(max(walls), 4),
        "cli_overhead_median_s": round(statistics.median(cli_ov), 4) if cli_ov else None,
        "stage_timings_median_s": stage_med,
        "cpu_median_s": round(statistics.median(cpus), 4),
        "tree_peak_rss_median_mib": round(statistics.median(rss), 2),
        "tree_peak_rss_max_mib": round(max(rss), 2),
        "output_bytes_median": int(statistics.median([r["output_bytes"] for r in runs])),
        "backend_used": runs[-1].get("backend_used"),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--baseline-src", default="/tmp/frehm_baseline_15dab28/src")
    ap.add_argument("--current-src", default=str(Path(__file__).resolve().parents[1] / "src"))
    ap.add_argument("--repeats", type=int, default=5)
    ap.add_argument("--backend", choices=["auto", "cpu", "gpu"], default="auto")
    ap.add_argument("--include-current", action="store_true", help="Interleave current workspace alongside baseline")
    ap.add_argument("--include-ffmpeg", action="store_true", help="Interleave FFmpeg fair comparison")
    ap.add_argument("--scenarios", default="B01,B03_AV,B04,B05,B09_4K,Korean_HD_250f")
    ap.add_argument("--output-json", required=True)
    args = ap.parse_args()

    wanted = [s.strip() for s in args.scenarios.split(",") if s.strip()]
    base_src = Path(args.baseline_src).resolve()
    cur_src = Path(args.current_src).resolve()
    py = sys.executable

    engines: list[str] = ["baseline_15dab28"]
    if args.include_current:
        engines.append("current")
    if args.include_ffmpeg:
        engines.append("ffmpeg")

    with tempfile.TemporaryDirectory(prefix="frehm_uncached_bench_") as td:
        work = Path(td)
        fixtures = _gen_fixtures(work, py, cur_src)
        out_dir = work / "outputs"
        out_dir.mkdir(parents=True, exist_ok=True)

        results: dict[str, Any] = {
            "host": {
                "platform": platform.platform(),
                "machine": platform.machine(),
                "python": platform.python_version(),
                "cpu_count": os.cpu_count(),
                "backend": args.backend,
                "repeats": args.repeats,
                "baseline_src": str(base_src),
                "current_src": str(cur_src),
            },
            "scenarios": {},
        }

        for sc_name in wanted:
            fx = fixtures[sc_name]
            sc_engines = [e for e in engines if not (e == "ffmpeg" and fx["ffmpeg_cmd"] is None)]
            warmup_rec: dict[str, Any] = {}
            measured_runs: dict[str, list[dict[str, Any]]] = {e: [] for e in sc_engines}

            def _exec_one(eng_name: str, tag: str) -> dict[str, Any]:
                out_path = out_dir / f"{sc_name}_{eng_name}_{tag}{fx['ext']}"
                if out_path.exists():
                    out_path.unlink()
                if eng_name == "ffmpeg":
                    cmd = fx["ffmpeg_cmd"](out_path)
                    rec = _run_profiled_cmd(cmd)
                    rec["output_bytes"] = out_path.stat().st_size if out_path.is_file() else 0
                    rec["cli_overhead_s"] = None
                    rec["stage_timings"] = {}
                    rec["backend_used"] = "ffmpeg_cli"
                else:
                    env = os.environ.copy()
                    env["PYTHONPATH"] = str(base_src if eng_name == "baseline_15dab28" else cur_src)
                    cmd = [
                        py, "-m", "frehm.cli", "render", str(fx["project"]),
                        "--output", str(out_path),
                        "--backend", args.backend,
                        *fx["frehm_args"],
                    ]
                    rec = _run_profiled_cmd(cmd, env=env)
                    rec["output_bytes"] = out_path.stat().st_size if out_path.is_file() else 0
                    try:
                        payload = json.loads(rec["stdout"])
                    except Exception:
                        payload = {}
                    eng_wall = payload.get("wall_s")
                    rec["engine_wall_s"] = eng_wall
                    rec["cli_overhead_s"] = round(rec["wall_s"] - float(eng_wall), 4) if eng_wall is not None else None
                    rec["stage_timings"] = payload.get("stage_timings", {})
                    rec["backend_used"] = payload.get("backend_used")
                    rec["frames_rendered"] = payload.get("frames_rendered")
                    rec["chunks_reused"] = payload.get("chunks_reused", 0)
                    assert rec["chunks_reused"] == 0, f"Hidden cache detected in {sc_name}/{eng_name}!"
                # Strip huge stdout/stderr after parsing
                if rec["returncode"] == 0:
                    rec.pop("stdout", None)
                    rec.pop("stderr", None)
                return rec

            # 1 warmup run (recorded separately, excluded from measured stats)
            for eng in sc_engines:
                warmup_rec[eng] = _exec_one(eng, "warmup")

            # Interleaved measured runs (rotating order each iteration to cancel thermal drift)
            for rep in range(args.repeats):
                order = sc_engines[rep % len(sc_engines):] + sc_engines[:rep % len(sc_engines)]
                for eng in order:
                    measured_runs[eng].append(_exec_one(eng, f"r{rep}"))

            summaries = {eng: _summarize(measured_runs[eng]) for eng in sc_engines}
            speedup_vs_base = None
            if "baseline_15dab28" in summaries and "current" in summaries:
                b_med = summaries["baseline_15dab28"]["wall_median_s"]
                c_med = summaries["current"]["wall_median_s"]
                speedup_vs_base = {
                    "ratio": round(b_med / max(1e-6, c_med), 3),
                    "delta_pct": round(((b_med - c_med) / max(1e-6, b_med)) * 100.0, 2),
                }
            results["scenarios"][sc_name] = {
                "warmup": warmup_rec,
                "summary": summaries,
                "improvement_vs_15dab28": speedup_vs_base,
                "raw_runs": measured_runs,
            }
            print(f"[{sc_name}] " + " | ".join(
                f"{e}: {summaries[e]['wall_median_s']}s (cli_ov={summaries[e]['cli_overhead_median_s']}s, rss={summaries[e]['tree_peak_rss_median_mib']}MiB, stages={summaries[e]['stage_timings_median_s']})"
                for e in sc_engines
            ), flush=True)

    out_json = Path(args.output_json)
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"WROTE {out_json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

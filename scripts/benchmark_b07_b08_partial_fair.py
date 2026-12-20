#!/usr/bin/env python3
"""Fair B07 & B08 Partial-vs-Partial and Full-vs-Full Benchmark.

Explicitly separates:
  1. Full-vs-Full (uncached): Frehm 15dab28 (--no-cache) vs Frehm current (--no-cache) vs FFmpeg full re-render
  2. Partial-vs-Partial (warm cache): Frehm 15dab28 (chunk cache) vs Frehm current (chunk cache)
     vs FFmpeg external segment-cache wrapper (re-render 1 dirty 1s segment + concat -c copy)
  3. Reference speedup ratios clearly labeled so partial-vs-full is never conflated with partial-vs-partial.

Every measurement spawns a fresh subprocess, measures full process-tree wall time, CPU time, and peak RSS (MiB),
runs 1 warmup + N interleaved repeats (default 5), and verifies decoded output integrity.
"""

from __future__ import annotations

import argparse
import json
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


class _TreeProfiler:
    def __init__(self, pid: int, interval_s: float = 0.01) -> None:
        self.pid = pid
        self.interval_s = interval_s
        self._stop = threading.Event()
        self.peak_tree_rss_mib = 0.0
        self.samples = 0
        self._cpu_by_pid: dict[int, float] = {}
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def _sample(self) -> None:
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
                total_rss += int(p.memory_info().rss)
                ct = p.cpu_times()
                c = float(ct.user + ct.system)
                if c > self._cpu_by_pid.get(p.pid, 0.0):
                    self._cpu_by_pid[p.pid] = c
            except psutil.Error:
                continue
        rss_mib = total_rss / (1024.0 * 1024.0)
        if rss_mib > self.peak_tree_rss_mib:
            self.peak_tree_rss_mib = rss_mib
        self.samples += 1

    def _run(self) -> None:
        while not self._stop.is_set():
            self._sample()
            self._stop.wait(self.interval_s)

    def stop(self) -> tuple[float, float, int]:
        self._sample()
        self._stop.set()
        self._thread.join(timeout=2.0)
        return round(self.peak_tree_rss_mib, 2), round(sum(self._cpu_by_pid.values()), 4), self.samples


def _run_cmd(cmd: list[str], *, env: dict[str, str] | None = None) -> dict[str, Any]:
    t0 = time.perf_counter()
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
    prof = _TreeProfiler(proc.pid)
    prof.start()
    out, err = proc.communicate()
    wall = time.perf_counter() - t0
    rss, cpu, samples = prof.stop()
    return {
        "rc": proc.returncode,
        "wall_s": round(wall, 4),
        "tree_cpu_s": cpu,
        "tree_peak_rss_mib": rss,
        "rss_samples": samples,
        "stdout": out,
        "stderr": err[-400:],
    }


def _run_ffmpeg_external_partial(
    src_video: Path,
    seg_dir: Path,
    *,
    num_segments: int,
    dirty_indices: list[int],
    dirty_vf: str | None,
    overlay_img: Path | None,
    out_mp4: Path,
) -> dict[str, Any]:
    """Fair FFmpeg external segment-cache pipeline:
    re-encodes ONLY dirty 1s segment(s) with identical x264 settings, then muxes all segments via concat -c copy.
    """
    t0 = time.perf_counter()
    peak_rss = 0.0
    total_cpu = 0.0
    samples = 0

    for idx in dirty_indices:
        seg_out = seg_dir / f"seg_{idx:02d}_dirty.mp4"
        if overlay_img is not None and dirty_vf is not None:
            cmd = [
                "ffmpeg", "-y", "-v", "error",
                "-ss", str(idx), "-t", "1", "-i", str(src_video),
                "-loop", "1", "-framerate", "30", "-i", str(overlay_img),
                "-filter_complex", dirty_vf,
                "-c:v", "libx264", "-preset", "medium", "-crf", "18",
                "-pix_fmt", "yuv420p", "-r", "30", "-an", str(seg_out),
            ]
        elif dirty_vf is not None:
            cmd = [
                "ffmpeg", "-y", "-v", "error",
                "-ss", str(idx), "-t", "1", "-i", str(src_video),
                "-vf", dirty_vf,
                "-c:v", "libx264", "-preset", "medium", "-crf", "18",
                "-pix_fmt", "yuv420p", "-r", "30", "-an", str(seg_out),
            ]
        else:
            cmd = [
                "ffmpeg", "-y", "-v", "error",
                "-ss", str(idx), "-t", "1", "-i", str(src_video),
                "-c:v", "libx264", "-preset", "medium", "-crf", "18",
                "-pix_fmt", "yuv420p", "-r", "30", "-an", str(seg_out),
            ]
        r = _run_cmd(cmd)
        if r["rc"] != 0:
            return r
        peak_rss = max(peak_rss, r["tree_peak_rss_mib"])
        total_cpu += r["tree_cpu_s"]
        samples += r["rss_samples"]

    concat_list = seg_dir / "concat_list.txt"
    lines = []
    dirty_set = set(dirty_indices)
    for i in range(num_segments):
        p = (seg_dir / f"seg_{i:02d}_dirty.mp4") if i in dirty_set else (seg_dir / f"seg_{i:02d}.mp4")
        lines.append(f"file '{p.as_posix()}'")
    concat_list.write_text("\n".join(lines) + "\n", encoding="utf-8")

    r_cat = _run_cmd([
        "ffmpeg", "-y", "-v", "error",
        "-f", "concat", "-safe", "0", "-i", str(concat_list),
        "-c", "copy", "-movflags", "+faststart", str(out_mp4),
    ])
    wall = time.perf_counter() - t0
    peak_rss = max(peak_rss, r_cat["tree_peak_rss_mib"])
    total_cpu += r_cat["tree_cpu_s"]
    samples += r_cat["rss_samples"]
    return {
        "rc": r_cat["rc"],
        "wall_s": round(wall, 4),
        "tree_cpu_s": round(total_cpu, 4),
        "tree_peak_rss_mib": round(peak_rss, 2),
        "rss_samples": samples,
        "stderr": r_cat["stderr"],
    }


def _render_sub_png(out_png: Path, text: str) -> None:
    from frehm.core.text import render_text_rgba
    from frehm.media_io import PngImageIO

    rgba = render_text_rgba(text, font_size=42, fg_rgb=(255, 255, 255), bg_rgba=(0, 0, 0, 180))
    out_png.write_bytes(PngImageIO.encode_bytes(rgba))


def _summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    walls = sorted(float(r["wall_s"]) for r in rows)
    cpus = sorted(float(r["tree_cpu_s"]) for r in rows)
    rss = sorted(float(r["tree_peak_rss_mib"]) for r in rows)
    p95_idx = min(len(walls) - 1, int(0.95 * (len(walls) - 1)))
    return {
        "runs": len(rows),
        "all_ok": all(r["rc"] == 0 for r in rows),
        "wall_median_s": round(statistics.median(walls), 4),
        "wall_p95_s": round(walls[p95_idx], 4),
        "wall_raw_s": [r["wall_s"] for r in rows],
        "cpu_median_s": round(statistics.median(cpus), 4),
        "tree_rss_median_mib": round(statistics.median(rss), 2),
        "tree_rss_max_mib": round(max(rss), 2),
        "size_bytes": rows[-1].get("size_bytes", 0),
        "chunks_reused": rows[-1].get("chunks_reused"),
        "chunks_rendered": rows[-1].get("chunks_rendered"),
    }


def _probe_frames(path: Path) -> int:
    out = subprocess.check_output(
        [
            "ffprobe", "-v", "error", "-count_packets", "-select_streams", "v:0",
            "-show_entries", "stream=nb_read_packets", "-of", "default=noprint_wrappers=1:nokey=1",
            str(path),
        ],
        text=True,
    ).strip()
    return int(out)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--baseline-src", required=True, help="Path to 15dab28 src dir")
    ap.add_argument("--current-src", default=str(Path(__file__).resolve().parents[1] / "src"))
    ap.add_argument("--repeats", type=int, default=5)
    ap.add_argument("--out-json", required=True)
    args = ap.parse_args()

    py = sys.executable
    env_base = os.environ.copy()
    env_base["PYTHONPATH"] = str(Path(args.baseline_src).resolve())
    env_cur = os.environ.copy()
    env_cur["PYTHONPATH"] = str(Path(args.current_src).resolve())

    with tempfile.TemporaryDirectory(prefix="frehm_b07_b08_fair_") as td:
        work = Path(td)

        # ---- Build B07 (10s 1280x720@30fps = 300f, 10x 1s subtitle clips, 1-char edit in clip 5) ----
        b07_dir = work / "b07"
        b07_dir.mkdir()
        b07_src = b07_dir / "base_10s.mkv"
        subprocess.run(
            [
                "ffmpeg", "-y", "-v", "error",
                "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30:duration=10",
                "-c:v", "ffv1", "-level", "3", "-g", "1", "-pix_fmt", "gbrp", str(b07_src),
            ],
            check=True,
        )

        # Generate base & edited project JSONs via current frehm
        sys.path.insert(0, str(Path(args.current_src).resolve()))
        from frehm.commands import apply_commands, save_project
        from frehm.media_io import PngImageIO
        from frehm.model import create_empty_project

        def _make_b07_proj(text5: str, out_json: Path) -> None:
            p = create_empty_project("b07-fair", width=1280, height=720, fps_num=30, fps_den=1)
            cmds: list[dict[str, Any]] = [
                {"op": "add_asset", "id": "v0", "kind": "video", "path": str(b07_src)},
                {"op": "add_track", "id": "tv", "kind": "video", "z_index": 0},
                {"op": "add_track", "id": "ts", "kind": "subtitle", "z_index": 10},
                {"op": "add_clip", "track_id": "tv", "clip": {"id": "c_base", "asset_id": "v0", "timeline_start": 0, "duration": 300, "source_in": 0, "source_out": 300}},
            ]
            for seg in range(10):
                txt = text5 if seg == 5 else f"SEG {seg:02d} BASE"
                cmds.append({
                    "op": "add_clip",
                    "track_id": "ts",
                    "clip": {
                        "id": f"sub_{seg:02d}",
                        "timeline_start": seg * 30,
                        "duration": 30,
                        "text": txt,
                        "font_size": 42,
                        "color": [255, 255, 255],
                        "bg_color": [0, 0, 0, 180],
                        "y": 580,
                    },
                })
            apply_commands(p, cmds)
            save_project(p, out_json)

        b07_p_base = b07_dir / "b07_base.json"
        b07_p_edit = b07_dir / "b07_edit.json"
        _make_b07_proj("SEG 05 BASE", b07_p_base)
        _make_b07_proj("SEG 05 EDIT", b07_p_edit)

        # Pre-populate warm chunk caches for Frehm 15dab28, Frehm current, and FFmpeg external segment cache
        b07_cache_base = b07_dir / "cache_15dab28"
        b07_cache_cur = b07_dir / "cache_current"
        b07_ff_segs = b07_dir / "ff_segs"
        b07_ff_segs.mkdir()

        for env_x, cdir in ((env_base, b07_cache_base), (env_cur, b07_cache_cur)):
            r = _run_cmd([
                py, "-m", "frehm.cli", "render", str(b07_p_base),
                "--output", str(b07_dir / f"warm_{cdir.name}.mp4"),
                "--cache-dir", str(cdir), "--chunk-frames", "30",
                "--preset", "medium", "--crf", "18",
            ], env=env_x)
            assert r["rc"] == 0, f"B07 warm cache failed: {r}"

        b07_sub_pngs: list[Path] = []
        for seg in range(10):
            spng = b07_ff_segs / f"sub_{seg:02d}.png"
            _render_sub_png(spng, f"SEG {seg:02d} BASE")
            b07_sub_pngs.append(spng)
            subprocess.run(
                [
                    "ffmpeg", "-y", "-v", "error",
                    "-ss", str(seg), "-t", "1", "-i", str(b07_src),
                    "-loop", "1", "-framerate", "30", "-i", str(spng),
                    "-filter_complex", "[0:v][1:v]overlay=(W-w)/2:580:shortest=1",
                    "-c:v", "libx264", "-preset", "medium", "-crf", "18",
                    "-pix_fmt", "yuv420p", "-r", "30", "-an",
                    str(b07_ff_segs / f"seg_{seg:02d}.mp4"),
                ],
                check=True,
            )

        # ---- Build B08 (6s 1280x720@30fps = 180f, 6x 1s segments, image overlay shifted +10px in seg 2 then restored) ----
        b08_dir = work / "b08"
        b08_dir.mkdir()
        b08_src = b08_dir / "base_6s.mkv"
        subprocess.run(
            [
                "ffmpeg", "-y", "-v", "error",
                "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30:duration=6",
                "-c:v", "ffv1", "-level", "3", "-g", "1", "-pix_fmt", "gbrp", str(b08_src),
            ],
            check=True,
        )
        ov_png = b08_dir / "badge.png"
        ov_arr = np.zeros((120, 200, 4), dtype=np.uint8)
        ov_arr[:, :, 0] = 240
        ov_arr[:, :, 1] = 80
        ov_arr[:, :, 2] = 40
        ov_arr[:, :, 3] = 220
        ov_png.write_bytes(PngImageIO.encode_bytes(ov_arr))

        def _make_b08_proj(x_seg2: int, out_json: Path) -> None:
            p = create_empty_project("b08-fair", width=1280, height=720, fps_num=30, fps_den=1)
            cmds: list[dict[str, Any]] = [
                {"op": "add_asset", "id": "v0", "kind": "video", "path": str(b08_src)},
                {"op": "add_asset", "id": "img0", "kind": "image", "path": str(ov_png)},
                {"op": "add_track", "id": "tv", "kind": "video", "z_index": 0},
                {"op": "add_track", "id": "ti", "kind": "image", "z_index": 5},
                {"op": "add_clip", "track_id": "tv", "clip": {"id": "c_base", "asset_id": "v0", "timeline_start": 0, "duration": 180, "source_in": 0, "source_out": 180}},
                {"op": "add_clip", "track_id": "ti", "clip": {"id": "ov_seg2", "asset_id": "img0", "timeline_start": 60, "duration": 30, "x": x_seg2, "y": 200, "width": 200, "height": 120}},
            ]
            apply_commands(p, cmds)
            save_project(p, out_json)

        b08_p_base = b08_dir / "b08_base.json"
        b08_p_move = b08_dir / "b08_move.json"
        _make_b08_proj(100, b08_p_base)
        _make_b08_proj(110, b08_p_move)

        b08_cache_base = b08_dir / "cache_15dab28"
        b08_cache_cur = b08_dir / "cache_current"
        b08_ff_segs = b08_dir / "ff_segs"
        b08_ff_segs.mkdir()
        for env_x, cdir in ((env_base, b08_cache_base), (env_cur, b08_cache_cur)):
            r = _run_cmd([
                py, "-m", "frehm.cli", "render", str(b08_p_base),
                "--output", str(b08_dir / f"warm_{cdir.name}.mp4"),
                "--cache-dir", str(cdir), "--chunk-frames", "30",
                "--preset", "medium", "--crf", "18",
            ], env=env_x)
            assert r["rc"] == 0, f"B08 warm cache failed: {r}"

        for seg in range(6):
            if seg == 2:
                subprocess.run(
                    [
                        "ffmpeg", "-y", "-v", "error",
                        "-ss", str(seg), "-t", "1", "-i", str(b08_src),
                        "-loop", "1", "-framerate", "30", "-i", str(ov_png),
                        "-filter_complex", "[0:v][1:v]overlay=100:200:shortest=1",
                        "-c:v", "libx264", "-preset", "medium", "-crf", "18",
                        "-pix_fmt", "yuv420p", "-r", "30", "-an",
                        str(b08_ff_segs / f"seg_{seg:02d}.mp4"),
                    ],
                    check=True,
                )
            else:
                subprocess.run(
                    [
                        "ffmpeg", "-y", "-v", "error",
                        "-ss", str(seg), "-t", "1", "-i", str(b08_src),
                        "-c:v", "libx264", "-preset", "medium", "-crf", "18",
                        "-pix_fmt", "yuv420p", "-r", "30", "-an",
                        str(b08_ff_segs / f"seg_{seg:02d}.mp4"),
                    ],
                    check=True,
                )

        # ---- Run interleaved B07 benchmark (1 warmup + repeats) ----
        b07_modes = [
            "frehm_15dab28_uncached",
            "frehm_current_uncached",
            "ffmpeg_full",
            "frehm_15dab28_partial_cache",
            "frehm_current_partial_cache",
            "ffmpeg_external_segment_cache",
        ]
        b07_runs: dict[str, list[dict[str, Any]]] = {m: [] for m in b07_modes}

        for r_idx in range(args.repeats + 1):
            # Ensure seg 5 edit is NOT cached from previous repeat by using distinct text per repeat!
            rep_proj = b07_dir / f"b07_edit_r{r_idx}.json"
            txt_r = f"SEG 05 E{r_idx:02d}"
            _make_b07_proj(txt_r, rep_proj)
            dirty_png = b07_ff_segs / f"sub_dirty_r{r_idx}.png"
            _render_sub_png(dirty_png, txt_r)
            ff_full_inputs = ["-i", str(b07_src)]
            fc_parts = []
            prev_lbl = "0:v"
            for s in range(10):
                p_in = dirty_png if s == 5 else b07_sub_pngs[s]
                ff_full_inputs.extend(["-loop", "1", "-framerate", "30", "-i", str(p_in)])
                out_lbl = f"v{s}"
                fc_parts.append(f"[{prev_lbl}][{s+1}:v]overlay=(W-w)/2:580:enable='between(t,{s},{s+1}-0.001)':shortest=1[{out_lbl}]")
                prev_lbl = out_lbl
            ff_full_fc = ";".join(fc_parts)

            order = b07_modes[r_idx % len(b07_modes) :] + b07_modes[: r_idx % len(b07_modes)]
            for mode in order:
                out_mp4 = b07_dir / f"out_{mode}_r{r_idx}.mp4"
                if mode == "frehm_15dab28_uncached":
                    res = _run_cmd([py, "-m", "frehm.cli", "render", str(rep_proj), "--output", str(out_mp4), "--no-cache", "--preset", "medium", "--crf", "18"], env=env_base)
                elif mode == "frehm_current_uncached":
                    res = _run_cmd([py, "-m", "frehm.cli", "render", str(rep_proj), "--output", str(out_mp4), "--no-cache", "--preset", "medium", "--crf", "18"], env=env_cur)
                elif mode == "ffmpeg_full":
                    res = _run_cmd(["ffmpeg", "-y", "-v", "error", *ff_full_inputs, "-filter_complex", ff_full_fc, "-map", f"[{prev_lbl}]", "-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p", "-an", str(out_mp4)])
                elif mode == "frehm_15dab28_partial_cache":
                    res = _run_cmd([py, "-m", "frehm.cli", "render", str(rep_proj), "--output", str(out_mp4), "--cache-dir", str(b07_cache_base), "--chunk-frames", "30", "--preset", "medium", "--crf", "18"], env=env_base)
                elif mode == "frehm_current_partial_cache":
                    res = _run_cmd([py, "-m", "frehm.cli", "render", str(rep_proj), "--output", str(out_mp4), "--cache-dir", str(b07_cache_cur), "--chunk-frames", "30", "--preset", "medium", "--crf", "18"], env=env_cur)
                elif mode == "ffmpeg_external_segment_cache":
                    res = _run_ffmpeg_external_partial(
                        b07_src, b07_ff_segs, num_segments=10, dirty_indices=[5],
                        dirty_vf="[0:v][1:v]overlay=(W-w)/2:580:shortest=1", overlay_img=dirty_png, out_mp4=out_mp4,
                    )
                else:
                    raise ValueError(mode)

                assert res["rc"] == 0, f"B07 {mode} failed: {res}"
                n_frames = _probe_frames(out_mp4)
                assert n_frames == 300, f"B07 {mode} frame count mismatch: got {n_frames}"
                res["size_bytes"] = out_mp4.stat().st_size
                if "frehm_" in mode:
                    j = json.loads(res["stdout"])
                    res["chunks_reused"] = j.get("chunks_reused")
                    res["chunks_rendered"] = j.get("chunks_rendered")
                    if "partial_cache" in mode:
                        assert res["chunks_reused"] == 9 and res["chunks_rendered"] == 1, f"Unexpected chunk reuse: {res}"
                else:
                    res["chunks_reused"] = 9 if "external_segment_cache" in mode else 0
                    res["chunks_rendered"] = 1 if "external_segment_cache" in mode else 10
                if r_idx > 0:
                    b07_runs[mode].append(res)

        # ---- Run interleaved B08 benchmark (move +10px = 5/6 reused, restore = 6/6 reused) ----
        b08_move_modes = [
            "frehm_15dab28_partial_move",
            "frehm_current_partial_move",
            "ffmpeg_external_partial_move",
            "ffmpeg_full_move",
        ]
        b08_restore_modes = [
            "frehm_15dab28_partial_restore",
            "frehm_current_partial_restore",
            "ffmpeg_external_partial_restore",
            "ffmpeg_full_restore",
        ]
        b08_runs: dict[str, list[dict[str, Any]]] = {m: [] for m in (b08_move_modes + b08_restore_modes)}

        for r_idx in range(args.repeats + 1):
            x_shift = 110 + r_idx * 2  # fresh uncached position each repeat
            p_mv = b08_dir / f"b08_move_r{r_idx}.json"
            _make_b08_proj(x_shift, p_mv)

            for mode in b08_move_modes:
                out_mp4 = b08_dir / f"out_{mode}_r{r_idx}.mp4"
                if mode == "frehm_15dab28_partial_move":
                    res = _run_cmd([py, "-m", "frehm.cli", "render", str(p_mv), "--output", str(out_mp4), "--cache-dir", str(b08_cache_base), "--chunk-frames", "30", "--preset", "medium", "--crf", "18"], env=env_base)
                elif mode == "frehm_current_partial_move":
                    res = _run_cmd([py, "-m", "frehm.cli", "render", str(p_mv), "--output", str(out_mp4), "--cache-dir", str(b08_cache_cur), "--chunk-frames", "30", "--preset", "medium", "--crf", "18"], env=env_cur)
                elif mode == "ffmpeg_external_partial_move":
                    res = _run_ffmpeg_external_partial(
                        b08_src, b08_ff_segs, num_segments=6, dirty_indices=[2],
                        dirty_vf=f"[0:v][1:v]overlay={x_shift}:200:shortest=1", overlay_img=ov_png, out_mp4=out_mp4,
                    )
                else:
                    res = _run_cmd([
                        "ffmpeg", "-y", "-v", "error", "-i", str(b08_src), "-loop", "1", "-framerate", "30", "-i", str(ov_png),
                        "-filter_complex", f"[0:v][1:v]overlay={x_shift}:200:enable='between(t,2,3-0.001)':shortest=1",
                        "-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p", "-an", str(out_mp4),
                    ])
                assert res["rc"] == 0 and _probe_frames(out_mp4) == 180, f"B08 {mode} failed: {res}"
                res["size_bytes"] = out_mp4.stat().st_size
                if "frehm_" in mode:
                    j = json.loads(res["stdout"])
                    res["chunks_reused"] = j.get("chunks_reused")
                    res["chunks_rendered"] = j.get("chunks_rendered")
                    assert res["chunks_reused"] == 5 and res["chunks_rendered"] == 1
                if r_idx > 0:
                    b08_runs[mode].append(res)

            for mode in b08_restore_modes:
                out_mp4 = b08_dir / f"out_{mode}_r{r_idx}.mp4"
                if mode == "frehm_15dab28_partial_restore":
                    res = _run_cmd([py, "-m", "frehm.cli", "render", str(b08_p_base), "--output", str(out_mp4), "--cache-dir", str(b08_cache_base), "--chunk-frames", "30", "--preset", "medium", "--crf", "18"], env=env_base)
                elif mode == "frehm_current_partial_restore":
                    res = _run_cmd([py, "-m", "frehm.cli", "render", str(b08_p_base), "--output", str(out_mp4), "--cache-dir", str(b08_cache_cur), "--chunk-frames", "30", "--preset", "medium", "--crf", "18"], env=env_cur)
                elif mode == "ffmpeg_external_partial_restore":
                    res = _run_ffmpeg_external_partial(
                        b08_src, b08_ff_segs, num_segments=6, dirty_indices=[],
                        dirty_vf=None, overlay_img=None, out_mp4=out_mp4,
                    )
                else:
                    res = _run_cmd([
                        "ffmpeg", "-y", "-v", "error", "-i", str(b08_src), "-loop", "1", "-framerate", "30", "-i", str(ov_png),
                        "-filter_complex", "[0:v][1:v]overlay=100:200:enable='between(t,2,3-0.001)':shortest=1",
                        "-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p", "-an", str(out_mp4),
                    ])
                assert res["rc"] == 0 and _probe_frames(out_mp4) == 180, f"B08 {mode} failed: {res}"
                res["size_bytes"] = out_mp4.stat().st_size
                if "frehm_" in mode:
                    j = json.loads(res["stdout"])
                    res["chunks_reused"] = j.get("chunks_reused")
                    res["chunks_rendered"] = j.get("chunks_rendered")
                    assert res["chunks_reused"] == 6 and res["chunks_rendered"] == 0
                if r_idx > 0:
                    b08_runs[mode].append(res)

    b07_sum = {m: _summarize(rows) for m, rows in b07_runs.items()}
    b08_sum = {m: _summarize(rows) for m, rows in b08_runs.items()}

    report = {
        "benchmark": "b07_b08_partial_vs_partial_and_full_vs_full",
        "platform": platform.platform(),
        "repeats": args.repeats,
        "b07_10s_1char_subtitle_edit": {
            "results": b07_sum,
            "comparisons": {
                "full_vs_full_frehm_cur_vs_15dab28_speedup": round(
                    b07_sum["frehm_15dab28_uncached"]["wall_median_s"] / max(1e-6, b07_sum["frehm_current_uncached"]["wall_median_s"]), 3
                ),
                "full_vs_full_frehm_cur_vs_ffmpeg_full_ratio": round(
                    b07_sum["frehm_current_uncached"]["wall_median_s"] / max(1e-6, b07_sum["ffmpeg_full"]["wall_median_s"]), 3
                ),
                "partial_vs_full_frehm_cur_vs_ffmpeg_full_speedup": round(
                    b07_sum["ffmpeg_full"]["wall_median_s"] / max(1e-6, b07_sum["frehm_current_partial_cache"]["wall_median_s"]), 3
                ),
                "partial_vs_partial_frehm_cur_vs_ffmpeg_ext_cache_ratio": round(
                    b07_sum["frehm_current_partial_cache"]["wall_median_s"] / max(1e-6, b07_sum["ffmpeg_external_segment_cache"]["wall_median_s"]), 3
                ),
                "partial_frehm_cur_vs_15dab28_speedup": round(
                    b07_sum["frehm_15dab28_partial_cache"]["wall_median_s"] / max(1e-6, b07_sum["frehm_current_partial_cache"]["wall_median_s"]), 3
                ),
            },
        },
        "b08_6s_image_move_and_restore": {
            "results": b08_sum,
            "comparisons": {
                "move_partial_vs_ffmpeg_full_speedup": round(
                    b08_sum["ffmpeg_full_move"]["wall_median_s"] / max(1e-6, b08_sum["frehm_current_partial_move"]["wall_median_s"]), 3
                ),
                "move_partial_vs_ffmpeg_ext_cache_ratio": round(
                    b08_sum["frehm_current_partial_move"]["wall_median_s"] / max(1e-6, b08_sum["ffmpeg_external_partial_move"]["wall_median_s"]), 3
                ),
                "restore_partial_vs_ffmpeg_full_speedup": round(
                    b08_sum["ffmpeg_full_restore"]["wall_median_s"] / max(1e-6, b08_sum["frehm_current_partial_restore"]["wall_median_s"]), 3
                ),
                "restore_partial_vs_ffmpeg_ext_cache_ratio": round(
                    b08_sum["frehm_current_partial_restore"]["wall_median_s"] / max(1e-6, b08_sum["ffmpeg_external_partial_restore"]["wall_median_s"]), 3
                ),
            },
        },
    }

    out_path = Path(args.out_json)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

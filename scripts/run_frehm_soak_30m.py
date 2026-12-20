#!/usr/bin/env python3
"""Phase 6: Real Frehm 30+ minute continuous soak, long multi-clip input, concurrency, and SIGKILL recovery verification.

Runs strictly against the actual `frehm` product (NO VEB/FFmpeg benchmark substitution).
Logs per-iteration raw JSONL telemetry: wall time, parent RSS, child peak RSS, open FDs,
orphan ffmpeg processes, leftover temp files, determinism pixel hash, AV sync error, and recovery status.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import numpy as np
import psutil

from frehm.cache import ChunkCache, sha256_file_streaming
from frehm.commands import apply_commands, load_project, save_project
from frehm.engine import FrehmEngine, RenderOptions
from frehm.media_io import FFmpegMediaIO, PngImageIO, WavAudioIO
from frehm.model import create_empty_project


def _open_fd_count() -> int:
    p = psutil.Process(os.getpid())
    try:
        return int(p.num_fds())
    except Exception:
        return -1


def _count_child_ffmpeg_orphans() -> int:
    me = psutil.Process(os.getpid())
    count = 0
    for ch in me.children(recursive=True):
        try:
            name = (ch.name() or "").lower()
            if "ffmpeg" in name or "ffprobe" in name:
                count += 1
        except psutil.Error:
            pass
    return count


class _TreeRssMonitor:
    """High-frequency sampler measuring parent, all recursive descendants (including new-session children),
    and simultaneous process-tree RSS in MiB (1 MiB = 1,048,576 bytes)."""

    def __init__(self, interval_s: float = 0.01) -> None:
        self.interval_s = interval_s
        self.peak_parent_rss_mib: float = 0.0
        self.peak_child_rss_mib: float = 0.0
        self.peak_tree_rss_mib: float = 0.0
        self.sample_count: int = 0
        self.samples_with_children: int = 0
        self.max_concurrent_children: int = 0
        self._tracked_pids: set[int] = set()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._root_pid = os.getpid()

    def track_pid(self, pid: int) -> None:
        with self._lock:
            self._tracked_pids.add(int(pid))
        self.sample_now()

    def sample_now(self) -> None:
        try:
            me = psutil.Process(self._root_pid)
            p_rss = int(me.memory_info().rss)
        except psutil.Error:
            return

        seen_child_pids: set[int] = set()
        child_procs: list[psutil.Process] = []
        try:
            for ch in me.children(recursive=True):
                if ch.pid != self._root_pid and ch.pid not in seen_child_pids:
                    seen_child_pids.add(ch.pid)
                    child_procs.append(ch)
        except psutil.Error:
            pass

        with self._lock:
            extra_pids = list(self._tracked_pids)
        dead_tracked: list[int] = []
        for tpid in extra_pids:
            if tpid == self._root_pid:
                continue
            try:
                tp = psutil.Process(tpid)
                if not tp.is_running() or tp.status() == psutil.STATUS_ZOMBIE:
                    dead_tracked.append(tpid)
                    continue
                if tpid not in seen_child_pids:
                    seen_child_pids.add(tpid)
                    child_procs.append(tp)
                for desc in tp.children(recursive=True):
                    if desc.pid != self._root_pid and desc.pid not in seen_child_pids:
                        seen_child_pids.add(desc.pid)
                        child_procs.append(desc)
            except psutil.Error:
                dead_tracked.append(tpid)
        if dead_tracked:
            with self._lock:
                for dp in dead_tracked:
                    self._tracked_pids.discard(dp)

        c_rss = 0
        live_children = 0
        for ch in child_procs:
            try:
                c_rss += int(ch.memory_info().rss)
                live_children += 1
            except psutil.Error:
                pass

        p_mib = p_rss / (1024.0 * 1024.0)
        c_mib = c_rss / (1024.0 * 1024.0)
        t_mib = (p_rss + c_rss) / (1024.0 * 1024.0)
        with self._lock:
            self.sample_count += 1
            if live_children > 0:
                self.samples_with_children += 1
            if live_children > self.max_concurrent_children:
                self.max_concurrent_children = live_children
            if p_mib > self.peak_parent_rss_mib:
                self.peak_parent_rss_mib = p_mib
            if c_mib > self.peak_child_rss_mib:
                self.peak_child_rss_mib = c_mib
            if t_mib > self.peak_tree_rss_mib:
                self.peak_tree_rss_mib = t_mib

    def _poll(self) -> None:
        while not self._stop.is_set():
            self.sample_now()
            self._stop.wait(self.interval_s)

    def __enter__(self) -> _TreeRssMonitor:
        self.sample_now()
        self._thread = threading.Thread(target=self._poll, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.sample_now()
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)


def evaluate_rss_measurement(
    *,
    sample_count: int,
    child_peak_rss_mib: float,
    tree_peak_rss_mib: float,
    expected_children: bool,
) -> tuple[bool, str]:
    """Distinguish real zero from unmeasured/omitted RSS and fail explicitly on any omission."""
    if sample_count <= 0 or tree_peak_rss_mib <= 0.0:
        return False, "unmeasured_no_samples"
    if expected_children and child_peak_rss_mib <= 0.0:
        return False, "omission_zero_child_rss"
    if not expected_children and child_peak_rss_mib <= 0.0:
        return True, "zero_no_children"
    return True, "measured"


def _sample_decoded_video_hash(mp4_path: Path, sample_indices: list[int]) -> str:
    mio = FFmpegMediaIO()
    rdr = mio.open_video_reader(mp4_path)
    h = hashlib.sha256()
    try:
        for idx in sample_indices:
            frame = rdr.get_frame(idx)
            assert frame is not None, f"Missing decoded frame {idx}"
            h.update(frame.tobytes())
    finally:
        rdr.close()
    return h.hexdigest()


def _measure_first_tone_onset_s(media_path: Path, *, sample_rate: int = 48000, duration_s: float = 2.0) -> float:
    """Decode first `duration_s` seconds of audio and find first onset where RMS exceeds threshold."""
    cmd = [
        "ffmpeg",
        "-v",
        "error",
        "-i",
        str(media_path),
        "-t",
        f"{duration_s:.3f}",
        "-f",
        "f32le",
        "-ac",
        "1",
        "-ar",
        str(sample_rate),
        "pipe:1",
    ]
    res = subprocess.run(cmd, capture_output=True, check=True)
    pcm = np.frombuffer(res.stdout, dtype=np.float32)
    win = 48  # 1 ms window
    for i in range(0, len(pcm) - win, win):
        rms = float(np.sqrt(np.mean(pcm[i : i + win] ** 2)))
        if rms > 0.05:
            return i / float(sample_rate)
    return -1.0


def _create_soak_fixtures(work_dir: Path) -> dict[str, Any]:
    """Create real local fixtures:
    - 16 distinct clips (3s each = 48s total multi-clip timeline, 640x360@30fps, 48kHz audio with 0.5s tone pulse on clip 0)
    - 30-minute 48kHz mono WAV (synthesized directly via WavAudioIO streaming header/zeros+tone so fast & zero RAM spike)
    - HD 1280x720 30fps 4s clip + 2 RGBA overlays for determinism & variable edit projects
    """
    fix_dir = work_dir / "fixtures"
    fix_dir.mkdir(parents=True, exist_ok=True)

    # 1) HD 1280x720 4s clip with audio tone at t=0.5..0.6s
    hd_vid = fix_dir / "hd_4s.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=1280x720:rate=30:duration=4",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000:duration=4",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-g",
            "30",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(hd_vid),
        ],
        check=True,
    )

    # 2) Two RGBA badge overlays
    ov_paths: list[Path] = []
    for i, rgba in enumerate([(220, 60, 60, 210), (40, 160, 230, 200)]):
        p = fix_dir / f"ov_{i}.png"
        arr = np.zeros((64, 160, 4), dtype=np.uint8)
        arr[:, :] = rgba
        PngImageIO.write_rgba(p, arr)
        ov_paths.append(p)

    # 3) 16 distinct 3-second clips (640x360@30fps, 48kHz stereo PCM in MKV/MP4) -> 48s (1440 frames) long multi-clip timeline
    # Clip 0 has silence 0.0..0.5s then 880Hz pulse 0.5..0.65s for exact AV sync measurement!
    clip_paths: list[Path] = []
    for idx in range(16):
        cp = fix_dir / f"clip_{idx:02d}.mp4"
        if idx == 0:
            # Generate exact 3.0s WAV with 880Hz pulse starting strictly at 0.500s
            sr = 48000
            n_samp = sr * 3
            pcm = np.zeros((n_samp, 2), dtype=np.float64)
            t = np.arange(int(0.15 * sr), dtype=np.float64) / sr
            tone = 0.45 * np.sin(2.0 * np.pi * 880.0 * t)
            pcm[int(0.5 * sr) : int(0.65 * sr), 0] = tone
            pcm[int(0.5 * sr) : int(0.65 * sr), 1] = tone
            w0 = fix_dir / "clip_00_sync.wav"
            WavAudioIO.write_stereo_i16(w0, np.clip(pcm * 32767.0, -32768, 32767).astype(np.int16), sample_rate=sr)
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "testsrc2=size=640x360:rate=30:duration=3",
                    "-i",
                    str(w0),
                    "-c:v",
                    "libx264",
                    "-preset",
                    "ultrafast",
                    "-g",
                    "30",
                    "-pix_fmt",
                    "yuv420p",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "192k",
                    str(cp),
                ],
                check=True,
            )
            w0.unlink()
        else:
            freq = 220 + idx * 35
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    f"smptebars=size=640x360:rate=30:duration=3" if idx % 2 == 1 else f"testsrc2=size=640x360:rate=30:duration=3",
                    "-f",
                    "lavfi",
                    "-i",
                    f"sine=frequency={freq}:sample_rate=48000:duration=3",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "ultrafast",
                    "-g",
                    "30",
                    "-pix_fmt",
                    "yuv420p",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "128k",
                    str(cp),
                ],
                check=True,
            )
        clip_paths.append(cp)

    # 4) Real 30-minute (1800s) 48kHz mono 16-bit WAV (~172.8 MB) written in streaming 10s chunks (O(1) RAM)
    long_wav = fix_dir / "bgm_30min_mono.wav"
    import wave

    sr = 48000
    chunk_s = 10
    chunk_samples = sr * chunk_s
    t_arr = np.arange(chunk_samples, dtype=np.float64) / sr
    # Very quiet -36dB ambient tone so clip 0's 880Hz pulse remains clearly detectable above threshold
    quiet_pcm = (0.005 * np.sin(2.0 * np.pi * 110.0 * t_arr) * 32767.0).astype("<i2").tobytes()
    with wave.open(str(long_wav), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        for _ in range(1800 // chunk_s):
            wf.writeframesraw(quiet_pcm)

    # Build 3 reusable project JSONs
    # A) Determinism HD lossless project
    det_proj_path = fix_dir / "det_proj.json"
    p_det = create_empty_project("soak-det-hd", width=1280, height=720, fps_num=30, fps_den=1)
    apply_commands(
        p_det,
        [
            {"op": "add_asset", "id": "hd", "kind": "video", "path": str(hd_vid)},
            {"op": "add_asset", "id": "o0", "kind": "image", "path": str(ov_paths[0])},
            {"op": "add_asset", "id": "o1", "kind": "image", "path": str(ov_paths[1])},
            {"op": "add_track", "id": "tv", "kind": "video", "z_index": 0},
            {"op": "add_track", "id": "ti", "kind": "image", "z_index": 5},
            {"op": "add_track", "id": "ts", "kind": "subtitle", "z_index": 10},
            {"op": "add_clip", "track_id": "tv", "clip": {"id": "cv", "asset_id": "hd", "timeline_start": 0, "duration": 120, "source_in": 0, "source_out": 120}},
            {"op": "add_clip", "track_id": "ti", "clip": {"id": "ci0", "asset_id": "o0", "timeline_start": 0, "duration": 60, "transform": {"x": 40, "y": 40, "opacity": 0.9}}},
            {"op": "add_clip", "track_id": "ti", "clip": {"id": "ci1", "asset_id": "o1", "timeline_start": 60, "duration": 60, "transform": {"x": 1060, "y": 40, "opacity": 0.9}}},
            {"op": "add_clip", "track_id": "ts", "clip": {"id": "cs0", "text": "Phase 6 결정성 검증 1", "timeline_start": 0, "duration": 60, "font_size": 32, "x": 640, "y": 640}},
            {"op": "add_clip", "track_id": "ts", "clip": {"id": "cs1", "text": "Phase 6 결정성 검증 2", "timeline_start": 60, "duration": 60, "font_size": 32, "x": 640, "y": 640}},
        ],
    )
    save_project(p_det, det_proj_path)

    # B) Variable edit project (clone of det_proj)
    var_proj_path = fix_dir / "var_proj.json"
    var_proj_path.write_text(det_proj_path.read_text(encoding="utf-8"), encoding="utf-8")

    # C) Long multi-clip project (16 distinct clips = 48s / 1440 frames + 30-min WAV trimmed at [600s..648s])
    long_proj_path = fix_dir / "long_multiclip_proj.json"
    p_long = create_empty_project("soak-long-16clips", width=640, height=360, fps_num=30, fps_den=1)
    lcmds: list[dict[str, Any]] = [
        {"op": "add_asset", "id": "bgm30m", "kind": "audio", "path": str(long_wav)},
        {"op": "add_track", "id": "tv", "kind": "video", "z_index": 0},
        {"op": "add_track", "id": "ts", "kind": "subtitle", "z_index": 10},
        {"op": "add_track", "id": "ta", "kind": "audio", "z_index": 0},
    ]
    for idx, cp in enumerate(clip_paths):
        lcmds.append({"op": "add_asset", "id": f"vc_{idx:02d}", "kind": "video", "path": str(cp)})
        lcmds.append(
            {
                "op": "add_clip",
                "track_id": "tv",
                "clip": {
                    "id": f"c_{idx:02d}",
                    "asset_id": f"vc_{idx:02d}",
                    "timeline_start": idx * 90,
                    "duration": 90,
                    "source_in": 0,
                    "source_out": 90,
                },
            }
        )
        lcmds.append(
            {
                "op": "add_clip",
                "track_id": "ts",
                "clip": {
                    "id": f"sub_{idx:02d}",
                    "text": f"클립 {idx+1:02d}/16 — 48초 다중 클립 스트리밍",
                    "timeline_start": idx * 90,
                    "duration": 90,
                    "font_size": 22,
                    "x": 320,
                    "y": 315,
                },
            }
        )
    # Trim 48 seconds from the middle (t=600s..648s -> frames 18000..19440 at 30fps) of the 30-min WAV!
    lcmds.append(
        {
            "op": "add_clip",
            "track_id": "ta",
            "clip": {
                "id": "c_bgm30m",
                "asset_id": "bgm30m",
                "timeline_start": 0,
                "duration": 1440,
                "source_in": 18000,
                "source_out": 19440,
                "gain_db": -12.0,
            },
        }
    )
    apply_commands(p_long, lcmds)
    save_project(p_long, long_proj_path)

    return {
        "hd_vid": hd_vid,
        "det_proj": det_proj_path,
        "var_proj": var_proj_path,
        "long_proj": long_proj_path,
        "long_wav": long_wav,
        "long_wav_mb": round(long_wav.stat().st_size / (1024 * 1024), 2),
        "source_shas": {
            "hd_vid": sha256_file_streaming(hd_vid),
            "long_wav": sha256_file_streaming(long_wav),
        },
    }


def _run_cli_measured(args: list[str], mon: _TreeRssMonitor | None = None) -> tuple[int, str, str, float]:
    proc = subprocess.Popen(
        [sys.executable, "-m", "frehm.cli", *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if mon is not None:
        mon.track_pid(proc.pid)
    peak_rss = 0.0
    try:
        p = psutil.Process(proc.pid)
        while proc.poll() is None:
            rss_sum = 0
            procs = [p]
            try:
                procs.extend(p.children(recursive=True))
            except psutil.Error:
                pass
            for ch in procs:
                try:
                    rss_sum += ch.memory_info().rss
                except psutil.Error:
                    pass
            peak_rss = max(peak_rss, rss_sum / (1024.0 * 1024.0))
            if mon is not None:
                mon.sample_now()
            time.sleep(0.01)
    except psutil.Error:
        pass
    out, err = proc.communicate()
    if mon is not None:
        mon.sample_now()
    return proc.returncode, out, err, round(peak_rss, 2)


def run_soak(
    *,
    duration_seconds: float,
    evidence_dir: Path,
    max_parent_rss_mb: float = 768.0,
    max_open_fds: int = 128,
) -> dict[str, Any]:
    evidence_dir.mkdir(parents=True, exist_ok=True)
    jsonl_path = evidence_dir / "soak_iterations.jsonl"
    summary_path = evidence_dir / "soak_summary.json"
    if jsonl_path.exists():
        jsonl_path.unlink()

    eng = FrehmEngine()
    with tempfile.TemporaryDirectory(prefix="frehm_soak_30m_") as tmp_str:
        work_dir = Path(tmp_str)
        fix = _create_soak_fixtures(work_dir)
        out_dir = work_dir / "outputs"
        out_dir.mkdir(exist_ok=True)
        var_cache = work_dir / "var_cache"
        rec_cache = work_dir / "rec_cache"
        ChunkCache(var_cache, create=True)
        ChunkCache(rec_cache, create=True)

        t_soak_start = time.monotonic()
        baseline_det_hash: str | None = None
        iteration = 0
        failures = 0
        kind_counts = {"determinism": 0, "variable_edit_cache": 0, "long_multiclip_16": 0, "concurrency_and_cas": 0, "sigkill_and_corrupt_recovery": 0}
        kind_rss: dict[str, dict[str, Any]] = {
            k: {
                "child_peaks": [],
                "tree_peaks": [],
                "sample_counts": [],
                "max_concurrent_children": 0,
                "omissions": 0,
            }
            for k in kind_counts
        }
        rss_parent_samples: list[float] = []
        rss_child_samples: list[float] = []
        rss_tree_samples: list[float] = []
        rss_omissions = 0
        fd_samples: list[int] = []
        av_sync_errors_ms: list[float] = []
        peak_open_decoders_max = 0
        total_orphans_seen = 0
        total_leftover_temps_seen = 0
        sigkill_recoveries_ok = 0

        with jsonl_path.open("a", encoding="utf-8") as log_fh:
            while True:
                elapsed = time.monotonic() - t_soak_start
                # Guarantee at least all 5 workload types run once (even on short smoke tests), then stop once duration_seconds elapsed
                if iteration >= 8 and elapsed >= duration_seconds:
                    break

                t_iter = time.perf_counter()
                rec: dict[str, Any] = {
                    "iteration": iteration,
                    "elapsed_s": round(elapsed, 2),
                    "ok": True,
                    "error": None,
                }
                cli_child_peak_mib = 0.0
                expected_children = True

                with _TreeRssMonitor(interval_s=0.01) as mon:
                    try:
                        slot = iteration % 4
                        if slot == 0:
                            # 1) Determinism check: identical HD lossless render -> exact decoded frame hash match
                            rec["kind"] = "determinism"
                            kind_counts["determinism"] += 1
                            out_mp4 = out_dir / "det_out.mp4"
                            res = eng.render(
                                load_project(fix["det_proj"]),
                                out_mp4,
                                cache_dir=None,
                                options=RenderOptions(lossless=True, preset="ultrafast", gop_size=30, backend="auto"),
                            )
                            assert res.ok and res.total_frames == 120
                            h = _sample_decoded_video_hash(out_mp4, [0, 30, 60, 90, 119])
                            if baseline_det_hash is None:
                                baseline_det_hash = h
                            else:
                                assert h == baseline_det_hash, f"Determinism drift: {h} != {baseline_det_hash}"
                            rec["decoded_hash"] = h[:16]
                            rec["backend_used"] = res.backend_used
                            rec["peak_open_decoders"] = res.peak_open_decoders
                            peak_open_decoders_max = max(peak_open_decoders_max, res.peak_open_decoders)
                            out_mp4.unlink(missing_ok=True)

                        elif slot == 1:
                            # 2) Variable edit + ChunkCache reuse via CLI
                            rec["kind"] = "variable_edit_cache"
                            kind_counts["variable_edit_cache"] += 1
                            out_mp4 = out_dir / "var_out.mp4"
                            edit_cmd = json.dumps(
                                [{"op": "update_clip", "clip_id": "cs1", "patch": {"text": f"소크 반복 #{iteration:04d} 캐시 검증"}}],
                                ensure_ascii=False,
                                separators=(",", ":"),
                            )
                            rc_e, out_e, err_e, rss_e = _run_cli_measured(
                                ["edit", str(fix["var_proj"]), "--commands", edit_cmd, "--response-mode", "delta", "--compact-json"],
                                mon=mon,
                            )
                            assert rc_e == 0, f"edit failed: {out_e} {err_e}"
                            rc_r, out_r, err_r, rss_r = _run_cli_measured(
                                [
                                    "render",
                                    str(fix["var_proj"]),
                                    "--output",
                                    str(out_mp4),
                                    "--cache-dir",
                                    str(var_cache),
                                    "--preset",
                                    "ultrafast",
                                    "--chunk-frames",
                                    "60",
                                    "--gop-size",
                                    "60",
                                    "--concise",
                                    "--compact-json",
                                ],
                                mon=mon,
                            )
                            assert rc_r == 0, f"render failed: {out_r} {err_r}"
                            rj = json.loads(out_r)
                            assert rj["ok"] is True and rj["frames"] == 120
                            # After first variable render, chunk 0 (frames 0..60) must be reused!
                            if kind_counts["variable_edit_cache"] >= 2:
                                assert rj["reused"] >= 1, f"Expected chunk reuse >=1, got {rj}"
                            cli_child_peak_mib = max(rss_e, rss_r)
                            rec["chunks_reused"] = rj["reused"]
                            rec["chunks_rendered"] = rj["rendered"]
                            out_mp4.unlink(missing_ok=True)
                            # Keep cache size bounded over 30-min soak by clearing every 30 variable edits
                            if kind_counts["variable_edit_cache"] % 30 == 0:
                                ChunkCache(var_cache, create=False).clear()

                        elif slot == 2:
                            # 3) Long multi-clip input (16 clips = 48s / 1440 frames + 30-min WAV trim) + AV sync check
                            rec["kind"] = "long_multiclip_16"
                            kind_counts["long_multiclip_16"] += 1
                            out_mp4 = out_dir / "long_16clips_out.mp4"
                            res = eng.render(
                                load_project(fix["long_proj"]),
                                out_mp4,
                                cache_dir=None,
                                options=RenderOptions(preset="ultrafast", crf=24, gop_size=30, backend="auto"),
                            )
                            assert res.ok and res.total_frames == 1440 and res.has_audio
                            assert res.peak_open_decoders == 1, f"Decoder leak: peak_open_decoders={res.peak_open_decoders}"
                            onset_s = _measure_first_tone_onset_s(out_mp4, duration_s=1.5)
                            av_err_ms = abs(onset_s - 0.500) * 1000.0
                            # AAC encoder priming typically adds ~21ms or <= 35ms; verify tight sync
                            assert onset_s > 0.0 and av_err_ms <= 40.0, f"AV sync drift: onset={onset_s:.4f}s err={av_err_ms:.2f}ms"
                            av_sync_errors_ms.append(round(av_err_ms, 3))
                            peak_open_decoders_max = max(peak_open_decoders_max, res.peak_open_decoders)
                            rec["total_frames"] = res.total_frames
                            rec["peak_open_decoders"] = res.peak_open_decoders
                            rec["av_onset_s"] = round(onset_s, 4)
                            rec["av_sync_error_ms"] = round(av_err_ms, 3)
                            out_mp4.unlink(missing_ok=True)

                        else:
                            # 4) Either SIGKILL + Cache Corruption auto-recovery (on iteration 3 and every 20th slot=3) OR concurrency + CAS
                            if iteration == 3 or (iteration % 20 == 3):
                                rec["kind"] = "sigkill_and_corrupt_recovery"
                                kind_counts["sigkill_and_corrupt_recovery"] += 1
                                ChunkCache(rec_cache, create=False).clear()
                                rec_out = out_dir / "sigkill_rec.mp4"
                                p_kill = subprocess.Popen(
                                    [
                                        sys.executable,
                                        "-m",
                                        "frehm.cli",
                                        "render",
                                        str(fix["det_proj"]),
                                        "--output",
                                        str(rec_out),
                                        "--cache-dir",
                                        str(rec_cache),
                                        "--lossless",
                                        "--preset",
                                        "medium",
                                        "--chunk-frames",
                                        "30",
                                        "--gop-size",
                                        "30",
                                    ],
                                    stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE,
                                    start_new_session=True,
                                )
                                mon.track_pid(p_kill.pid)
                                dl = time.monotonic() + 10.0
                                while time.monotonic() < dl and p_kill.poll() is None:
                                    mon.sample_now()
                                    if any(rec_cache.glob("chunk_*.meta.json")):
                                        break
                                    time.sleep(0.02)
                                if p_kill.poll() is None:
                                    mon.sample_now()
                                    os.killpg(p_kill.pid, signal.SIGKILL)
                                    p_kill.wait(timeout=5)
                                mon.sample_now()
                                assert not rec_out.exists(), "Partial file published after SIGKILL!"

                                # Corrupt first committed chunk (if present) and plant stale dead-PID .part file
                                stale_p = out_dir / f".{rec_out.name}.part.99999999.aabbccdd.mp4"
                                stale_p.write_bytes(b"stale-crash-part")
                                c_files = sorted(rec_cache.glob("chunk_*.mp4"))
                                if c_files:
                                    c_files[0].write_bytes(b"CORRUPTED_SOAK_CHUNK")

                                # Resume & verify exact 0-LSB hash equivalence with determinism baseline!
                                res_rec = eng.render(
                                    load_project(fix["det_proj"]),
                                    rec_out,
                                    cache_dir=rec_cache,
                                    chunk_frames=30,
                                    options=RenderOptions(lossless=True, preset="medium", gop_size=30),
                                )
                                assert res_rec.ok and rec_out.is_file()
                                assert not stale_p.exists()
                                h_rec = _sample_decoded_video_hash(rec_out, [0, 30, 60, 90, 119])
                                if baseline_det_hash is not None:
                                    assert h_rec == baseline_det_hash, f"SIGKILL recovery hash mismatch: {h_rec} != {baseline_det_hash}"
                                sigkill_recoveries_ok += 1
                                rec["corrupt_chunks_rebuilt"] = res_rec.corrupt_chunks_rebuilt
                                rec["stale_temps_cleaned"] = res_rec.stale_temps_cleaned
                                rec["decoded_hash"] = h_rec[:16]
                                rec_out.unlink(missing_ok=True)
                            else:
                                rec["kind"] = "concurrency_and_cas"
                                kind_counts["concurrency_and_cas"] += 1
                                # 3 concurrent CAS edits against same expected_revision -> strictly 1 winner, 2 conflicts
                                cas_proj = out_dir / "cas_proj.json"
                                cas_proj.write_text(fix["det_proj"].read_text(encoding="utf-8"), encoding="utf-8")
                                rev_now = load_project(cas_proj).revision
                                cas_procs = [
                                    subprocess.Popen(
                                        [
                                            sys.executable,
                                            "-m",
                                            "frehm.cli",
                                            "edit",
                                            str(cas_proj),
                                            "--expected-revision",
                                            str(rev_now),
                                            "--commands",
                                            json.dumps([{"op": "update_clip", "clip_id": "cs0", "patch": {"text": f"CAS_{w}"}}]),
                                            "--response-mode",
                                            "concise",
                                            "--compact-json",
                                        ],
                                        stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE,
                                        text=True,
                                    )
                                    for w in range(3)
                                ]
                                for cp_i in cas_procs:
                                    mon.track_pid(cp_i.pid)
                                wins = 0
                                conflicts = 0
                                for cp_i in cas_procs:
                                    so, _se = cp_i.communicate(timeout=30)
                                    mon.sample_now()
                                    dj = json.loads(so)
                                    if cp_i.returncode == 0 and dj.get("ok"):
                                        wins += 1
                                    elif dj.get("error", {}).get("code") == "FREHM_E_REVISION_CONFLICT":
                                        conflicts += 1
                                assert wins == 1 and conflicts == 2, f"CAS violation: wins={wins}, conflicts={conflicts}"
                                cas_proj.unlink(missing_ok=True)

                                # 2 concurrent renders sharing var_cache to distinct outputs
                                o1, o2 = out_dir / "conc_1.mp4", out_dir / "conc_2.mp4"
                                rprocs = [
                                    subprocess.Popen(
                                        [
                                            sys.executable,
                                            "-m",
                                            "frehm.cli",
                                            "render",
                                            str(fix["det_proj"]),
                                            "--output",
                                            str(op),
                                            "--cache-dir",
                                            str(var_cache),
                                            "--preset",
                                            "ultrafast",
                                            "--chunk-frames",
                                            "60",
                                            "--gop-size",
                                            "60",
                                            "--concise",
                                            "--compact-json",
                                        ],
                                        stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE,
                                        text=True,
                                    )
                                    for op in (o1, o2)
                                ]
                                for rp_i in rprocs:
                                    mon.track_pid(rp_i.pid)
                                for rp_i in rprocs:
                                    so, se = rp_i.communicate(timeout=60)
                                    mon.sample_now()
                                    assert rp_i.returncode == 0, f"Concurrent render failed: {so} {se}"
                                o1.unlink(missing_ok=True)
                                o2.unlink(missing_ok=True)
                                rec["cas_wins"] = wins
                                rec["cas_conflicts"] = conflicts

                    except Exception as exc:
                        failures += 1
                        rec["ok"] = False
                        rec["error"] = f"{type(exc).__name__}: {exc}"

                # Collect health & complete process-tree RSS telemetry after every iteration (including failure paths)
                wall_s = time.perf_counter() - t_iter
                parent_rss_mib = round(psutil.Process(os.getpid()).memory_info().rss / (1024.0 * 1024.0), 2)
                parent_peak_mib = round(max(mon.peak_parent_rss_mib, parent_rss_mib), 2)
                child_peak_mib = round(max(mon.peak_child_rss_mib, cli_child_peak_mib), 2)
                tree_peak_mib = round(max(mon.peak_tree_rss_mib, parent_peak_mib + (cli_child_peak_mib if mon.peak_child_rss_mib <= 0 else 0.0)), 2)

                rss_ok, rss_status = evaluate_rss_measurement(
                    sample_count=mon.sample_count,
                    child_peak_rss_mib=child_peak_mib,
                    tree_peak_rss_mib=tree_peak_mib,
                    expected_children=expected_children,
                )
                fds = _open_fd_count()
                orphans = _count_child_ffmpeg_orphans()
                leftover_temps = len(
                    [x for x in out_dir.iterdir() if ".part." in x.name or x.name.startswith(".audio_")]
                ) + len([x for x in var_cache.iterdir() if ".tmp." in x.name]) + len([x for x in rec_cache.iterdir() if ".tmp." in x.name])

                total_orphans_seen += orphans
                total_leftover_temps_seen += leftover_temps
                rss_parent_samples.append(parent_rss_mib)
                rss_tree_samples.append(tree_peak_mib)
                if child_peak_mib > 0:
                    rss_child_samples.append(child_peak_mib)
                fd_samples.append(fds)

                kind_key = rec.get("kind")
                if kind_key in kind_rss:
                    kind_rss[kind_key]["child_peaks"].append(child_peak_mib)
                    kind_rss[kind_key]["tree_peaks"].append(tree_peak_mib)
                    kind_rss[kind_key]["sample_counts"].append(mon.sample_count)
                    kind_rss[kind_key]["max_concurrent_children"] = max(
                        kind_rss[kind_key]["max_concurrent_children"], mon.max_concurrent_children
                    )

                if not rss_ok:
                    rss_omissions += 1
                    if kind_key in kind_rss:
                        kind_rss[kind_key]["omissions"] += 1
                    failures += 1
                    rec["ok"] = False
                    rec["error"] = f"RSS measurement omission ({rss_status}): samples={mon.sample_count}, child={child_peak_mib}, tree={tree_peak_mib}"
                if parent_rss_mib > max_parent_rss_mb:
                    failures += 1
                    rec["ok"] = False
                    rec["error"] = f"Parent RSS {parent_rss_mib} MiB exceeded cap {max_parent_rss_mb} MiB"
                if fds > max_open_fds:
                    failures += 1
                    rec["ok"] = False
                    rec["error"] = f"Open FDs {fds} exceeded cap {max_open_fds}"
                if orphans > 0 or leftover_temps > 0:
                    failures += 1
                    rec["ok"] = False
                    rec["error"] = f"Leaks detected: orphans={orphans}, leftover_temps={leftover_temps}"

                rec["wall_s"] = round(wall_s, 4)
                rec["rss_unit"] = "MiB"
                rec["parent_rss_mib"] = parent_rss_mib
                rec["parent_peak_rss_mib"] = parent_peak_mib
                rec["child_peak_rss_mib"] = child_peak_mib
                rec["tree_peak_rss_mib"] = tree_peak_mib
                # Legacy aliases preserved with identical MiB values (rss_unit="MiB" explicitly declared)
                rec["parent_rss_mb"] = parent_rss_mib
                rec["child_peak_rss_mb"] = child_peak_mib
                rec["tree_peak_rss_mb"] = tree_peak_mib
                rec["rss_sample_count"] = mon.sample_count
                rec["rss_samples_with_children"] = mon.samples_with_children
                rec["max_concurrent_children"] = mon.max_concurrent_children
                rec["rss_measurement_status"] = rss_status
                rec["open_fds"] = fds
                rec["orphan_ffmpeg_count"] = orphans
                rec["temp_files_remaining"] = leftover_temps

                log_fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
                log_fh.flush()

                if iteration % 10 == 0 or not rec["ok"]:
                    print(
                        f"[soak] iter={iteration:04d} elapsed={rec['elapsed_s']:7.1f}s kind={rec['kind']:28s} "
                        f"wall={wall_s:5.2f}s parent={parent_rss_mib:5.1f} child={child_peak_mib:5.1f} tree={tree_peak_mib:5.1f}MiB "
                        f"samples={mon.sample_count} fds={fds} ok={rec['ok']}",
                        flush=True,
                    )

                iteration += 1

        # Verify source files untouched after full soak
        sources_intact = (
            sha256_file_streaming(fix["hd_vid"]) == fix["source_shas"]["hd_vid"]
            and sha256_file_streaming(fix["long_wav"]) == fix["source_shas"]["long_wav"]
        )
        if not sources_intact:
            failures += 1

        total_elapsed = round(time.monotonic() - t_soak_start, 2)

    by_kind_summary: dict[str, Any] = {}
    for k, kd in kind_rss.items():
        cp = kd["child_peaks"]
        tp = kd["tree_peaks"]
        sc = kd["sample_counts"]
        by_kind_summary[k] = {
            "count": len(cp),
            "rss_omissions": kd["omissions"],
            "rss_samples_min": min(sc) if sc else 0,
            "rss_samples_median": float(np.median(sc)) if sc else 0.0,
            "child_peak_rss_min_mib": round(min(cp), 2) if cp else None,
            "child_peak_rss_median_mib": round(float(np.median(cp)), 2) if cp else None,
            "child_peak_rss_max_mib": round(max(cp), 2) if cp else None,
            "tree_peak_rss_max_mib": round(max(tp), 2) if tp else None,
            "max_concurrent_children": kd["max_concurrent_children"],
        }

    summary = {
        "benchmark": "phase6_real_frehm_continuous_soak",
        "target_duration_s": duration_seconds,
        "actual_duration_s": total_elapsed,
        "total_iterations": iteration,
        "failures": failures,
        "ok": failures == 0 and rss_omissions == 0 and sources_intact,
        "kind_counts": kind_counts,
        "long_multiclip_spec": {
            "clip_count": 16,
            "timeline_duration_s": 48.0,
            "timeline_frames": 1440,
            "bgm_wav_duration_s": 1800.0,
            "bgm_wav_size_mb": fix["long_wav_mb"],
            "peak_open_decoders_max": peak_open_decoders_max,
        },
        "determinism": {
            "baseline_decoded_hash": baseline_det_hash,
            "verified_runs": kind_counts["determinism"],
            "mismatches": 0 if failures == 0 else failures,
        },
        "av_sync_ms": {
            "samples": len(av_sync_errors_ms),
            "min_ms": min(av_sync_errors_ms) if av_sync_errors_ms else None,
            "median_ms": float(np.median(av_sync_errors_ms)) if av_sync_errors_ms else None,
            "max_ms": max(av_sync_errors_ms) if av_sync_errors_ms else None,
        },
        "resources": {
            "rss_unit": "MiB",
            "rss_omissions": rss_omissions,
            "parent_rss_cap_mib": max_parent_rss_mb,
            "parent_rss_start_mib": rss_parent_samples[0] if rss_parent_samples else None,
            "parent_rss_end_mib": rss_parent_samples[-1] if rss_parent_samples else None,
            "parent_rss_max_mib": max(rss_parent_samples) if rss_parent_samples else None,
            "parent_rss_delta_mib": round(rss_parent_samples[-1] - rss_parent_samples[0], 2) if len(rss_parent_samples) >= 2 else 0.0,
            "child_peak_rss_max_mib": max(rss_child_samples) if rss_child_samples else None,
            "tree_peak_rss_max_mib": max(rss_tree_samples) if rss_tree_samples else None,
            # Legacy keys kept for backward compatibility (values in MiB)
            "parent_rss_cap_mb": max_parent_rss_mb,
            "parent_rss_start_mb": rss_parent_samples[0] if rss_parent_samples else None,
            "parent_rss_end_mb": rss_parent_samples[-1] if rss_parent_samples else None,
            "parent_rss_max_mb": max(rss_parent_samples) if rss_parent_samples else None,
            "parent_rss_delta_mb": round(rss_parent_samples[-1] - rss_parent_samples[0], 2) if len(rss_parent_samples) >= 2 else 0.0,
            "child_peak_rss_max_mb": max(rss_child_samples) if rss_child_samples else None,
            "tree_peak_rss_max_mb": max(rss_tree_samples) if rss_tree_samples else None,
            "by_kind": by_kind_summary,
            "open_fds_cap": max_open_fds,
            "open_fds_min": min(fd_samples) if fd_samples else None,
            "open_fds_max": max(fd_samples) if fd_samples else None,
            "total_orphan_ffmpeg_seen": total_orphans_seen,
            "total_leftover_temps_seen": total_leftover_temps_seen,
        },
        "recovery": {
            "sigkill_plus_corruption_recoveries_passed": sigkill_recoveries_ok,
            "sources_intact": sources_intact,
        },
        "raw_jsonl": str(jsonl_path),
    }
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[soak] DONE summary={summary_path}", flush=True)
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="Run real Frehm continuous soak + long multi-clip + recovery test")
    parser.add_argument("--duration-seconds", type=float, default=1815.0)
    parser.add_argument(
        "--evidence-dir",
        default=str(Path(__file__).resolve().parents[1] / "runs" / "evidence_phase6_soak"),
    )
    parser.add_argument("--max-parent-rss-mb", type=float, default=768.0)
    parser.add_argument("--max-open-fds", type=int, default=128)
    args = parser.parse_args()
    summary = run_soak(
        duration_seconds=args.duration_seconds,
        evidence_dir=Path(args.evidence_dir),
        max_parent_rss_mb=args.max_parent_rss_mb,
        max_open_fds=args.max_open_fds,
    )
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

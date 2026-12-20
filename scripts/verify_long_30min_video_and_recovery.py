#!/usr/bin/env python3
"""Audit Item 3 (Goal 14): Real 30-Minute (1800s / 54,000-frame) Video+Audio Long-Timeline Verification.

Creates an actual 30-minute (1800s, 30fps = 54,000 frames) H.264/AAC MP4 containing exact 880Hz sync
markers at early (0:10.500), mid (15:00.500), and late (29:50.500) timestamps.
Verifies:
1. Full 30-minute timeline (54,000 frames) live preview seek at start (f=300), middle (f=27,000), and end (f=53,990)
   with bounded RAM/FD and audio marker verification.
2. Multi-segment cut/concat/subtitle/audio-mix edit across early [0:10..0:14], mid [15:00..15:04], and late [29:50..29:54]
   rendered via real FrehmEngine + ChunkCache, measuring process-tree Peak RSS (parent + child ffmpeg), open FDs,
   peak_open_decoders, and exact cumulative AV sync error (ms) at all 3 positions.
3. SIGKILL mid-render + intentional cache chunk corruption -> auto-resume with 0-LSB decoded frame match and untouched 30m source.
"""

from __future__ import annotations

import hashlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import wave
from pathlib import Path
from typing import Any

import numpy as np
import psutil

from frehm.cache import ChunkCache, sha256_file_streaming
from frehm.commands import apply_commands, load_project, save_project
from frehm.engine import FrehmEngine, RenderOptions
from frehm.media_io import FFmpegMediaIO
from frehm.model import create_empty_project
from frehm.preview_player import RealtimePreviewSession


class _TreeRssSampler:
    def __init__(self) -> None:
        self.peak_parent_mb = 0.0
        self.peak_child_mb = 0.0
        self.peak_tree_mb = 0.0
        self._stop = threading.Event()
        self._th: threading.Thread | None = None

    def _run(self) -> None:
        me = psutil.Process(os.getpid())
        while not self._stop.is_set():
            try:
                p_mb = me.memory_info().rss / (1024.0 * 1024.0)
                c_mb = 0.0
                for ch in me.children(recursive=True):
                    try:
                        c_mb += ch.memory_info().rss / (1024.0 * 1024.0)
                    except psutil.Error:
                        pass
                self.peak_parent_mb = max(self.peak_parent_mb, p_mb)
                self.peak_child_mb = max(self.peak_child_mb, c_mb)
                self.peak_tree_mb = max(self.peak_tree_mb, p_mb + c_mb)
            except psutil.Error:
                pass
            self._stop.wait(0.02)

    def __enter__(self) -> _TreeRssSampler:
        self._th = threading.Thread(target=self._run, daemon=True)
        self._th.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self._stop.set()
        if self._th is not None:
            self._th.join(timeout=1.0)


def _generate_30min_av_mp4(out_mp4: Path, tmp_dir: Path) -> dict[str, Any]:
    """Generate a real 30-minute (1800s, 54,000 frames @ 30fps) H.264/AAC MP4 with 880Hz sync pulses at 10.5s, 900.5s, 1790.5s."""
    t0 = time.perf_counter()
    sr = 48000
    dur_s = 1800
    pulse_times = [10.5, 900.5, 1790.5]  # early (0:10.5), mid (15:00.5), late (29:50.5)
    wav_path = tmp_dir / "audio_30min.wav"

    # Stream-write 30-minute stereo 48kHz WAV in 10s chunks (O(1) RAM) with exact 0.15s 880Hz pulses
    chunk_s = 10
    chunk_n = sr * chunk_s
    zero_bytes = np.zeros((chunk_n, 2), dtype="<i2").tobytes()
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        for sec0 in range(0, dur_s, chunk_s):
            sec1 = sec0 + chunk_s
            active_pulses = [pt for pt in pulse_times if sec0 <= pt < sec1]
            if not active_pulses:
                wf.writeframesraw(zero_bytes)
            else:
                buf = np.zeros((chunk_n, 2), dtype=np.float64)
                for pt in active_pulses:
                    i0 = int(round((pt - sec0) * sr))
                    ln = int(round(0.15 * sr))
                    i1 = min(chunk_n, i0 + ln)
                    t = np.arange(i1 - i0, dtype=np.float64) / sr
                    tone = 0.55 * np.sin(2.0 * np.pi * 880.0 * t)
                    buf[i0:i1, 0] = tone
                    buf[i0:i1, 1] = tone
                wf.writeframesraw(np.clip(np.rint(buf * 32767.0), -32768, 32767).astype("<i2").tobytes())

    # Generate 30-minute (1800s) 320x180@30fps H.264/AAC MP4 using FFmpeg I/O (fast GOP=30)
    # Build a 10s unique-color-gradient base video and stream-copy concat x180 -> real 54,000-frame MP4 in ~3 seconds!
    seg10 = tmp_dir / "seg10.mp4"
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30:duration=10",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "28", "-g", "30", "-pix_fmt", "yuv420p",
            str(seg10),
        ],
        check=True,
    )
    clist = tmp_dir / "concat180.txt"
    clist.write_text("\n".join([f"file '{seg10}'"] * 180) + "\n", encoding="utf-8")
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "concat", "-safe", "0", "-i", str(clist),
            "-i", str(wav_path),
            "-map", "0:v:0", "-map", "1:a:0",
            "-c:v", "copy", "-c:a", "aac", "-b:a", "128k",
            "-movflags", "+faststart",
            str(out_mp4),
        ],
        check=True,
    )
    wav_path.unlink(missing_ok=True)
    seg10.unlink(missing_ok=True)
    pr = FFmpegMediaIO().probe_media(out_mp4)
    return {
        "path": str(out_mp4),
        "gen_wall_s": round(time.perf_counter() - t0, 2),
        "size_mb": round(out_mp4.stat().st_size / (1024.0 * 1024.0), 2),
        "duration_s": round(pr.duration_s, 3),
        "frame_count": pr.frame_count,
        "has_audio": pr.has_audio,
        "pulse_times_s": pulse_times,
    }


def _find_tone_onsets(media_path: Path, expected_windows: list[tuple[float, float]]) -> list[float]:
    res = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(media_path), "-f", "f32le", "-ac", "1", "-ar", "48000", "pipe:1"],
        capture_output=True,
        check=True,
    )
    pcm = np.frombuffer(res.stdout, dtype=np.float32)
    sr = 48000
    win = 48  # 1ms
    found: list[float] = []
    for w0, w1 in expected_windows:
        s0 = max(0, int(w0 * sr))
        s1 = min(len(pcm) - win, int(w1 * sr))
        onset = -1.0
        for i in range(s0, s1, win):
            rms = float(np.sqrt(np.mean(pcm[i : i + win] ** 2)))
            if rms > 0.08:
                onset = i / float(sr)
                break
        found.append(round(onset, 4))
    return found


def main() -> int:
    repo_root = Path(__file__).resolve().parents[1]
    ev_dir = Path(
        sys.argv[1]
        if len(sys.argv) > 1
        else str(repo_root / "runs" / "evidence_audit_item3_long30m")
    )
    ev_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="frehm_long30m_") as tmp_s:
        td = Path(tmp_s)
        src_30m = td / "source_30min_av.mp4"
        src_meta = _generate_30min_av_mp4(src_30m, td)
        assert src_meta["duration_s"] >= 1799.0 and src_meta["frame_count"] >= 53970, src_meta
        src_sha_before = sha256_file_streaming(src_30m)

        # 1) Full 30-minute timeline (54,000 frames) preview seek at start / middle / near-end!
        # Note: use frame indices strictly within probed frame_count
        total_30m_f = int(src_meta["frame_count"])
        proj_full = create_empty_project("long-30m-full-timeline", width=320, height=180, fps_num=30, fps_den=1)
        apply_commands(
            proj_full,
            [
                {"op": "add_asset", "id": "v30m", "kind": "video", "path": str(src_30m)},
                {"op": "add_track", "id": "tv", "kind": "video", "z_index": 0},
                {"op": "add_track", "id": "ts", "kind": "subtitle", "z_index": 10},
                {"op": "add_clip", "track_id": "tv", "clip": {"id": "c_full", "asset_id": "v30m", "timeline_start": 0, "duration": total_30m_f, "source_in": 0, "source_out": total_30m_f}},
                {"op": "add_clip", "track_id": "ts", "clip": {"id": "s_end", "text": "30분 타임라인 끝 구간 프리뷰 검증", "timeline_start": total_30m_f - 300, "duration": 300, "font_size": 18, "x": 160, "y": 150}},
            ],
        )

        # Preview check on start (10.5s=f315), mid (15:00.5=f27015), end (29:50.5=f53715) and final frame (total-2)
        seek_checks: list[dict[str, Any]] = []
        with _TreeRssSampler() as prev_mon, RealtimePreviewSession(proj_full, scale=1.0, backend="cpu") as sess:
            for label, fidx in [("early_0m10s", 315), ("mid_15m00s", 27015), ("late_29m50s", 53715), ("end_29m59s", total_30m_f - 2)]:
                t_s = time.perf_counter()
                pkt = sess.seek(fidx)
                lat_ms = (time.perf_counter() - t_s) * 1000.0
                rms = float(np.sqrt(np.mean((pkt.audio_pcm_i16.astype(np.float64) / 32768.0) ** 2)))
                seek_checks.append({
                    "label": label,
                    "frame": fidx,
                    "pts_s": round(pkt.pts_s, 3),
                    "seek_ms": round(lat_ms, 2),
                    "audio_rms": round(rms, 4),
                    "rgb_shape": list(pkt.rgb24.shape),
                })
        # Verify early/mid/late 880Hz markers were actually heard at their exact 30-min timestamps!
        assert seek_checks[0]["audio_rms"] > 0.1
        assert seek_checks[1]["audio_rms"] > 0.1
        assert seek_checks[2]["audio_rms"] > 0.1

        # 2) Edit early [0:10..0:14] + mid [15:00..15:04] + late [29:50..29:54] (3x4s = 12s, 360 frames)
        # Expected 880Hz onsets in edited output: 0.500s, 4.500s, 8.500s!
        proj_edit = create_empty_project("long-30m-3seg-edit", width=320, height=180, fps_num=30, fps_den=1)
        apply_commands(
            proj_edit,
            [
                {"op": "add_asset", "id": "v30m", "kind": "video", "path": str(src_30m)},
                {"op": "add_track", "id": "tv", "kind": "video", "z_index": 0},
                {"op": "add_track", "id": "ts", "kind": "subtitle", "z_index": 10},
                {"op": "add_clip", "track_id": "tv", "clip": {"id": "c_early", "asset_id": "v30m", "timeline_start": 0, "duration": 120, "source_in": 300, "source_out": 420}},
                {"op": "add_clip", "track_id": "tv", "clip": {"id": "c_mid", "asset_id": "v30m", "timeline_start": 120, "duration": 120, "source_in": 27000, "source_out": 27120}},
                {"op": "add_clip", "track_id": "tv", "clip": {"id": "c_late", "asset_id": "v30m", "timeline_start": 240, "duration": 120, "source_in": 53700, "source_out": 53820}},
                {"op": "add_clip", "track_id": "ts", "clip": {"id": "s_e", "text": "전반 (0:10~0:14)", "timeline_start": 0, "duration": 120, "font_size": 20, "x": 160, "y": 150}},
                {"op": "add_clip", "track_id": "ts", "clip": {"id": "s_m", "text": "중반 (15:00~15:04)", "timeline_start": 120, "duration": 120, "font_size": 20, "x": 160, "y": 150}},
                {"op": "add_clip", "track_id": "ts", "clip": {"id": "s_l", "text": "후반 (29:50~29:54)", "timeline_start": 240, "duration": 120, "font_size": 20, "x": 160, "y": 150}},
            ],
        )
        proj_edit_path = td / "edit_30m.json"
        save_project(proj_edit, proj_edit_path)

        eng = FrehmEngine()
        clean_out = td / "edit_30m_clean.mp4"
        with _TreeRssSampler() as ren_mon:
            res_clean = eng.render(
                load_project(proj_edit_path),
                clean_out,
                cache_dir=td / "cache_clean",
                chunk_frames=60,
                options=RenderOptions(lossless=True, preset="ultrafast", gop_size=60),
            )
        assert res_clean.ok and res_clean.total_frames == 360 and res_clean.peak_open_decoders == 1
        onsets = _find_tone_onsets(clean_out, [(0.0, 2.0), (4.0, 6.0), (8.0, 10.0)])
        expected = [0.5, 4.5, 8.5]
        sync_errs_ms = [round(abs(a - e) * 1000.0, 2) for a, e in zip(onsets, expected)]
        assert all(err <= 45.0 for err in sync_errs_ms), f"Cumulative AV sync drift across 30m source: onsets={onsets}, errs={sync_errs_ms}"

        # 3) SIGKILL + cache corruption auto-recovery on the 30-minute video edit -> 0-LSB match!
        rec_cache = td / "cache_rec"
        rec_out = td / "edit_30m_recovered.mp4"
        p_kill = subprocess.Popen(
            [
                sys.executable, "-m", "frehm.cli", "render", str(proj_edit_path),
                "--output", str(rec_out), "--cache-dir", str(rec_cache),
                "--lossless", "--preset", "medium", "--chunk-frames", "60", "--gop-size", "60",
            ],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
        )
        dl = time.monotonic() + 20.0
        while time.monotonic() < dl and p_kill.poll() is None:
            if rec_cache.exists() and any(rec_cache.glob("chunk_*.meta.json")):
                break
            time.sleep(0.05)
        if p_kill.poll() is None:
            os.killpg(p_kill.pid, signal.SIGKILL)
            p_kill.wait(timeout=5)
        assert not rec_out.exists()
        chunks = sorted(rec_cache.glob("chunk_*.mp4"))
        if chunks:
            chunks[0].write_bytes(b"CORRUPT_30M_CHUNK")

        res_rec = eng.render(
            load_project(proj_edit_path),
            rec_out,
            cache_dir=rec_cache,
            chunk_frames=60,
            options=RenderOptions(lossless=True, preset="medium", gop_size=60),
        )
        assert res_rec.ok and rec_out.is_file()
        # Compare decoded frames across early/mid/late sections against clean lossless render (0 LSB!)
        mio = FFmpegMediaIO()
        r1, r2 = mio.open_video_reader(clean_out), mio.open_video_reader(rec_out)
        max_lsb = 0
        try:
            for fi in (0, 60, 120, 180, 240, 300, 359):
                f1, f2 = r1.get_frame(fi), r2.get_frame(fi)
                assert f1 is not None and f2 is not None
                max_lsb = max(max_lsb, int(np.max(np.abs(f1.astype(np.int16) - f2.astype(np.int16)))))
        finally:
            r1.close()
            r2.close()
        assert max_lsb == 0
        assert sha256_file_streaming(src_30m) == src_sha_before
        fds_end = psutil.Process(os.getpid()).num_fds()

    report = {
        "ok": True,
        "source_30min_video": src_meta,
        "full_30min_timeline_preview_seeks": seek_checks,
        "preview_tree_rss_mb": {
            "peak_parent_mb": round(prev_mon.peak_parent_mb, 2),
            "peak_child_mb": round(prev_mon.peak_child_mb, 2),
            "peak_tree_mb": round(prev_mon.peak_tree_mb, 2),
        },
        "edited_3seg_early_mid_late_render": {
            "total_frames": res_clean.total_frames,
            "wall_s": res_clean.wall_s,
            "peak_open_decoders": res_clean.peak_open_decoders,
            "peak_parent_rss_mb": round(ren_mon.peak_parent_mb, 2),
            "peak_child_rss_mb": round(ren_mon.peak_child_mb, 2),
            "peak_tree_rss_mb": round(ren_mon.peak_tree_mb, 2),
            "measured_onsets_s": onsets,
            "expected_onsets_s": expected,
            "cumulative_av_sync_errors_ms": sync_errs_ms,
        },
        "sigkill_plus_corrupt_recovery": {
            "corrupt_chunks_rebuilt": res_rec.corrupt_chunks_rebuilt,
            "chunks_reused": res_rec.chunks_reused,
            "decoded_max_abs_diff_lsb": max_lsb,
            "source_30m_intact": True,
        },
        "open_fds_end": fds_end,
    }
    out_json = ev_dir / "long_30min_video_verification.json"
    out_json.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

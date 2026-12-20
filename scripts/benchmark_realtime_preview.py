#!/usr/bin/env python3
"""Phase 4 real-time 1280x720 HD 30fps+ live timeline A/V preview benchmark & export-equivalence proof."""

from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import time
from pathlib import Path
from typing import Any

import numpy as np

from frehm.commands import apply_commands, save_project
from frehm.engine import FrehmEngine, RenderOptions
from frehm.media_io import PngImageIO, WavAudioIO
from frehm.model import create_empty_project
from frehm.preview_player import RealtimePreviewSession


def _make_hd_inputs(work: Path) -> tuple[Path, Path, Path]:
    work.mkdir(parents=True, exist_ok=True)
    # 1280x720 30fps 4s intra-only FFV1 video + 48kHz stereo tone WAV + RGBA overlay PNG
    vid = work / "hd_720p_30fps.mkv"
    subprocess.run(
        [
            "ffmpeg", "-y", "-nostdin", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30:duration=4",
            "-c:v", "ffv1", "-level", "3", "-pix_fmt", "yuv420p",
            str(vid),
        ],
        check=True,
    )
    sr = 48000
    t = np.arange(sr * 4, dtype=np.float64) / sr
    sig = (0.35 * np.sin(2.0 * np.pi * 440.0 * t) * 32767.0).astype(np.int16)
    wav = work / "bgm_4s.wav"
    WavAudioIO.write_stereo_i16(wav, np.stack([sig, sig], axis=1), sample_rate=sr)

    ov = np.zeros((120, 320, 4), dtype=np.uint8)
    ov[:, :, 0] = 30; ov[:, :, 1] = 160; ov[:, :, 2] = 240; ov[:, :, 3] = 200
    png = work / "badge.png"
    PngImageIO.write_rgba(png, ov)
    return vid, wav, png


def run_benchmark(out_dir: Path) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    vid, wav, png = _make_hd_inputs(out_dir / "inputs")

    report: dict[str, Any] = {"resolution": "1280x720", "target_fps": 30.0, "frames": 90, "backends": {}}

    for backend in ("gpu", "cpu"):
        proj = create_empty_project(f"rt-hd-{backend}", width=1280, height=720, fps_num=30, fps_den=1)
        apply_commands(
            proj,
            [
                {"op": "add_asset", "id": "v", "kind": "video", "path": str(vid)},
                {"op": "add_asset", "id": "ov", "kind": "image", "path": str(png)},
                {"op": "add_asset", "id": "bgm", "kind": "audio", "path": str(wav)},
                {"op": "add_track", "id": "tv", "kind": "video", "z_index": 0},
                {"op": "add_track", "id": "ti", "kind": "image", "z_index": 2},
                {"op": "add_track", "id": "ts", "kind": "subtitle", "z_index": 5},
                {"op": "add_track", "id": "ta", "kind": "audio", "z_index": 0},
                {"op": "add_clip", "track_id": "tv", "clip": {"id": "c1", "asset_id": "v", "timeline_start": 0, "duration": 90, "source_in": 0, "source_out": 90}},
                {"op": "add_image", "track_id": "ti", "clip": {"id": "i1", "asset_id": "ov", "timeline_start": 0, "duration": 90, "x": 40, "y": 40, "width": 320, "height": 120, "opacity": 0.9}},
                {"op": "add_subtitle", "track_id": "ts", "clip": {"id": "s1", "text": "HD 30fps 실시간 타임라인 프리뷰", "timeline_start": 0, "duration": 90, "x": 640, "y": 640, "anchor": "center", "font_size": 36}},
                {"op": "add_audio", "track_id": "ta", "clip": {"id": "a1", "asset_id": "bgm", "timeline_start": 0, "duration": 90, "gain_db": -6.0}},
            ],
            expected_revision=0,
        )
        eng = FrehmEngine()
        with RealtimePreviewSession(proj, engine=eng, scale=1.0, backend=backend) as sess:
            # 1. First frame latency
            pkt0 = sess.render_timeline_frame(0)
            first_frame_ms = sess.first_frame_ms

            # 2. Unpaced max throughput (90 HD frames live decode + composite + audio mix)
            unpaced = sess.play_range(start_frame=0, end_frame=90, realtime_pace=False)

            # 3. Real-time 30fps paced playback (60 HD frames = 2.0s real time)
            sess._frame_cache.clear()
            paced = sess.play_range(start_frame=0, end_frame=60, realtime_pace=True)

            # 4. Random seeks (forward & backward)
            sess._frame_cache.clear()
            seek_targets = [45, 75, 15, 88, 30, 5]
            for st in seek_targets:
                sess.seek(st)

            # 5. Live edit immediate reflection + export equivalence (lossless MKV export decoded frame!)
            before_f30 = sess.seek(30).rgb24.copy()
            _eres, after_pkt = sess.apply_live_edit(
                [{"op": "edit_subtitle", "clip_id": "s1", "text": "라이브 편집 즉시 반영 테스트!"}],
                expected_revision=proj.revision,
            )
            edit_changed_pixels = int(np.count_nonzero(np.any(before_f30 != after_pkt.rgb24, axis=2)))

            # Verify exact frame equivalence against lossless full export on frame 30
            exp_mkv = out_dir / f"export_{backend}.mkv"
            eng.render(proj, exp_mkv, options=RenderOptions(lossless=True, pixel_format="bgr0", backend=backend))
            raw_f30 = subprocess.check_output([
                "ffmpeg", "-nostdin", "-v", "error", "-ss", "1.0", "-i", str(exp_mkv),
                "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
            ])
            exp_arr = np.frombuffer(raw_f30, dtype=np.uint8).reshape(720, 1280, 3)
            export_max_diff = int(np.max(np.abs(after_pkt.rgb24.astype(np.int16) - exp_arr.astype(np.int16))))

            st_final = sess.get_state()
            sk = sorted(sess.seek_latencies_ms)
            report["backends"][backend] = {
                "backend_used": st_final["backend_used"],
                "gpu_device_name": st_final["gpu_device_name"],
                "first_frame_ms": first_frame_ms,
                "unpaced_90f_fps": unpaced["achieved_fps"],
                "unpaced_frame_median_ms": unpaced["frame_time_median_ms"],
                "unpaced_frame_p95_ms": unpaced["frame_time_p95_ms"],
                "paced_60f_achieved_fps": paced["achieved_fps"],
                "paced_60f_dropped_frames": paced["dropped_frames"],
                "paced_60f_drop_rate": paced["drop_rate"],
                "max_av_sync_error_ms": paced["max_av_sync_error_ms"],
                "seek_latency_median_ms": round(statistics.median(sk), 3),
                "seek_latency_p95_ms": round(sk[min(len(sk) - 1, int(0.95 * (len(sk) - 1)))], 3),
                "seek_latencies_ms": sess.seek_latencies_ms,
                "live_edit_reflect_ms": sess.live_edit_latencies_ms[-1],
                "live_edit_changed_pixels": edit_changed_pixels,
                "export_frame30_max_pixel_diff": export_max_diff,
            }

    out_json = out_dir / "realtime_preview_benchmark.json"
    out_json.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return report


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--output-dir", type=Path, required=True)
    args = ap.parse_args()
    run_benchmark(args.output_dir.resolve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

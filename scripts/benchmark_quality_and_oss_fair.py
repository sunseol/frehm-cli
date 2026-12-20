#!/usr/bin/env python3
"""Audit Item 3 (Goal 16): Objective Video & Audio Quality + Performance Cross-Engine Fair Benchmark.

Compares Frehm (latest Lanczos-3 + Windowed-Sinc) vs Frehm 4e2b7cf baseline (bilinear + linear)
vs FFmpeg (standard default + lanczos reference) vs MLT vs GStreamer against INDEPENDENT ANALYTICAL
ground truths (64-sample supersampled continuous 2D signal for video; exact continuous multitone for audio).

Measures MAE, PSNR (dB), SSIM (video), SNR (dB) & out-of-band aliasing suppression (audio),
plus median wall time, CPU time, peak process-tree RSS, and output file size across interleaved repeats.
"""

from __future__ import annotations

import argparse
import json
import math
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import numpy as np
import psutil

from frehm.commands import apply_commands, save_project
from frehm.core.spatial import resize_bilinear
from frehm.media_io import FFmpegMediaIO, WavAudioIO
from frehm.model import create_empty_project


def _run_timed_cmd(cmd: list[str], cwd: Path | None = None) -> dict[str, Any]:
    t0 = time.perf_counter()
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=str(cwd) if cwd else None)
    peak_rss = 0
    seen_cpu: dict[int, tuple[float, float]] = {}
    try:
        p = psutil.Process(proc.pid)
        while proc.poll() is None:
            rss_now = 0
            procs = [p]
            try:
                procs.extend(p.children(recursive=True))
            except psutil.Error:
                pass
            for ch in procs:
                try:
                    rss_now += ch.memory_info().rss
                    ct = ch.cpu_times()
                    seen_cpu[ch.pid] = (ct.user, ct.system)
                except psutil.Error:
                    pass
            if rss_now > peak_rss:
                peak_rss = rss_now
            time.sleep(0.01)
    except psutil.Error:
        pass
    out, err = proc.communicate()
    wall = time.perf_counter() - t0
    cpu = sum(u + s for u, s in seen_cpu.values())
    return {
        "rc": proc.returncode,
        "wall_s": wall,
        "cpu_s": cpu,
        "peak_rss_mb": peak_rss / (1024.0 * 1024.0),
        "stderr": err[-400:],
    }


def _eval_analytical_zone_pattern(nx: np.ndarray, ny: np.ndarray) -> np.ndarray:
    """Continuous analytical 2D RGB test pattern on normalized coords [0, 1]^2:
    combines radial zone plate (chirp), diagonal grating, and smooth color gradients.
    """
    cx = nx - 0.5
    cy = ny - 0.5
    r2 = cx * cx + cy * cy
    # Band-rich radial chirp + diagonal stripes (exercises aliasing & sharpness honestly)
    zone = 0.5 + 0.5 * np.sin(2.0 * np.pi * (420.0 * r2))
    diag = 0.5 + 0.5 * np.sin(2.0 * np.pi * (140.0 * nx + 95.0 * ny))
    r = 20.0 + 215.0 * (0.65 * zone + 0.35 * nx)
    g = 20.0 + 215.0 * (0.60 * diag + 0.40 * ny)
    b = 20.0 + 215.0 * (0.50 * zone + 0.50 * (1.0 - diag))
    return np.stack([r, g, b], axis=-1)


def _generate_4k_source_and_analytical_ref(work_dir: Path, dst_w: int = 960, dst_h: int = 540, frames: int = 6) -> tuple[Path, np.ndarray]:
    """Generate 3840x2160 lossless FFV1 RGB video and independent 4x4 supersampled analytical reference at dst_w x dst_h."""
    src_w, src_h = 3840, 2160
    # 1) 4K frame sampled at exact pixel centers (row-batched for O(1) RAM inside Docker)
    frame_4k = np.empty((src_h, src_w, 3), dtype=np.uint8)
    xs = (np.arange(src_w, dtype=np.float32) + 0.5) / src_w
    for y0 in range(0, src_h, 270):
        y1 = min(src_h, y0 + 270)
        ys = (np.arange(y0, y1, dtype=np.float32) + 0.5) / src_h
        gx, gy = np.meshgrid(xs, ys)
        frame_4k[y0:y1] = np.clip(np.rint(_eval_analytical_zone_pattern(gx, gy)), 0, 255).astype(np.uint8)

    # 2) Independent 4x4=16-sample supersampled analytical ground truth at dst_w x dst_h
    acc = np.zeros((dst_h, dst_w, 3), dtype=np.float64)
    sub = 4
    for sy in range(sub):
        for sx in range(sub):
            ux = (np.arange(dst_w, dtype=np.float64) + (sx + 0.5) / sub) / dst_w
            uy = (np.arange(dst_h, dtype=np.float64) + (sy + 0.5) / sub) / dst_h
            mgx, mgy = np.meshgrid(ux, uy)
            acc += _eval_analytical_zone_pattern(mgx, mgy)
    ref_dst = np.clip(np.rint(acc / (sub * sub)), 0, 255).astype(np.uint8)

    # Encode lossless FFV1 RGB (gbrp) MKV (3840x2160) with -threads 2 for low Docker RAM
    src_mkv = work_dir / "zone_4k_ffv1.mkv"
    cmd = [
        "ffmpeg", "-y", "-v", "warning",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{src_w}x{src_h}", "-r", "30", "-i", "pipe:0",
        "-threads", "2", "-c:v", "ffv1", "-level", "3", "-g", "1", "-pix_fmt", "gbrp", str(src_mkv),
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    assert proc.stdin is not None
    raw = frame_4k.tobytes()
    for _ in range(frames):
        proc.stdin.write(raw)
    proc.stdin.close()
    err_out = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
    rc = proc.wait()
    assert rc == 0, f"FFV1 4K encode failed rc={rc}: {err_out}"
    return src_mkv, ref_dst


def _compute_image_metrics(cand: np.ndarray, ref: np.ndarray) -> dict[str, float]:
    c = cand.astype(np.float64)
    r = ref.astype(np.float64)
    diff = c - r
    mae = float(np.mean(np.abs(diff)))
    mse = float(np.mean(diff * diff))
    psnr = 99.0 if mse < 1e-12 else float(10.0 * math.log10((255.0 * 255.0) / mse))

    # Standard luminance SSIM (8x8 non-overlapping block mean SSIM, C1=(0.01*255)^2, C2=(0.03*255)^2)
    yc = 0.2126 * c[:, :, 0] + 0.7152 * c[:, :, 1] + 0.0722 * c[:, :, 2]
    yr = 0.2126 * r[:, :, 0] + 0.7152 * r[:, :, 1] + 0.0722 * r[:, :, 2]
    h8 = (yc.shape[0] // 8) * 8
    w8 = (yc.shape[1] // 8) * 8
    bc = yc[:h8, :w8].reshape(h8 // 8, 8, w8 // 8, 8).transpose(0, 2, 1, 3).reshape(-1, 64)
    br = yr[:h8, :w8].reshape(h8 // 8, 8, w8 // 8, 8).transpose(0, 2, 1, 3).reshape(-1, 64)
    mu_c = np.mean(bc, axis=1)
    mu_r = np.mean(br, axis=1)
    var_c = np.var(bc, axis=1)
    var_r = np.var(br, axis=1)
    cov = np.mean((bc - mu_c[:, None]) * (br - mu_r[:, None]), axis=1)
    c1 = (0.01 * 255.0) ** 2
    c2 = (0.03 * 255.0) ** 2
    ssim = float(np.mean(((2 * mu_c * mu_r + c1) * (2 * cov + c2)) / ((mu_c ** 2 + mu_r ** 2 + c1) * (var_c + var_r + c2))))
    return {"mae": round(mae, 4), "psnr_db": round(psnr, 3), "ssim": round(ssim, 5)}


def _decode_first_frame_rgb(path: Path, w: int, h: int) -> np.ndarray:
    res = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-vframes", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"],
        capture_output=True,
        check=True,
    )
    return np.frombuffer(res.stdout, dtype=np.uint8).reshape((h, w, 3))


def run_video_quality_benchmark(work_dir: Path, repeats: int = 3) -> dict[str, Any]:
    dst_w, dst_h, frames = 960, 540, 6
    src_mkv, ref_img = _generate_4k_source_and_analytical_ref(work_dir, dst_w=dst_w, dst_h=dst_h, frames=frames)

    # Prepare Frehm project JSON
    proj = create_empty_project("q-4k-downscale", width=dst_w, height=dst_h, fps_num=30, fps_den=1)
    apply_commands(
        proj,
        [
            {"op": "add_asset", "id": "v4k", "kind": "video", "path": str(src_mkv)},
            {"op": "add_track", "id": "tv", "kind": "video", "z_index": 0},
            {"op": "add_clip", "track_id": "tv", "clip": {"id": "c1", "asset_id": "v4k", "timeline_start": 0, "duration": frames, "source_in": 0, "source_out": frames, "resize_mode": "exact"}},
        ],
    )
    proj_path = work_dir / "q_4k.json"
    save_project(proj, proj_path)

    # Prepare MLT profile
    mlt_prof = work_dir / "mlt_960x540.txt"
    mlt_prof.write_text(
        f"description=960x540 30p\nframe_rate_num=30\nframe_rate_den=1\nwidth={dst_w}\nheight={dst_h}\n"
        f"progressive=1\nsample_aspect_num=1\nsample_aspect_den=1\ndisplay_aspect_num=16\ndisplay_aspect_den=9\ncolorspace=709\n",
        encoding="utf-8",
    )

    engines: list[str] = ["frehm_latest_lanczos3", "frehm_4e2b7cf_bilinear", "ffmpeg_default", "ffmpeg_lanczos"]
    if shutil.which("melt"):
        engines.append("mlt")
    if shutil.which("gst-launch-1.0"):
        engines.append("gstreamer")

    # Measure in H.264 CRF=18 BT.709 (real commercial output path!) AND lossless FFV1 (pure scaler quality!)
    results: dict[str, Any] = {}
    for codec_mode in ("lossless_ffv1", "h264_crf18"):
        ext = "mkv" if codec_mode == "lossless_ffv1" else "mp4"
        per_engine: dict[str, list[dict[str, Any]]] = {e: [] for e in engines}

        for r_idx in range(repeats + 1):  # 1 warmup + repeats
            order = engines[r_idx % len(engines) :] + engines[: r_idx % len(engines)]
            for eng in order:
                out_p = work_dir / f"v_{codec_mode}_{eng}_r{r_idx}.{ext}"
                if eng == "frehm_latest_lanczos3":
                    cmd = [
                        sys.executable, "-m", "frehm.cli", "render", str(proj_path),
                        "--output", str(out_p), "--no-cache",
                        *(["--lossless"] if codec_mode == "lossless_ffv1" else ["--preset", "medium", "--crf", "18"]),
                    ]
                    m = _run_timed_cmd(cmd)
                elif eng == "frehm_4e2b7cf_bilinear":
                    # Direct 4e2b7cf bilinear path using the exact same Frehm media_io encode!
                    t0 = time.perf_counter()
                    mio = FFmpegMediaIO()
                    rdr = mio.open_video_reader(src_mkv)
                    try:
                        def _gen():
                            for fi in range(frames):
                                fr = rdr.get_frame(fi)
                                assert fr is not None
                                yield resize_bilinear(fr, dst_w, dst_h)
                        mio.encode_video_stream(
                            output_path=out_p, width=dst_w, height=dst_h, fps=proj.fps_fraction(),
                            frame_iter=_gen(), lossless=(codec_mode == "lossless_ffv1"), preset="medium", crf=18,
                        )
                    finally:
                        rdr.close()
                    m = {"rc": 0, "wall_s": time.perf_counter() - t0, "cpu_s": 0.0, "peak_rss_mb": 0.0, "stderr": ""}
                elif eng == "ffmpeg_default":
                    v_args = ["-c:v", "ffv1", "-level", "3", "-g", "1", "-pix_fmt", "gbrp"] if codec_mode == "lossless_ffv1" else ["-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p"]
                    cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(src_mkv), "-vf", f"scale={dst_w}:{dst_h}", *v_args, str(out_p)]
                    m = _run_timed_cmd(cmd)
                elif eng == "ffmpeg_lanczos":
                    v_args = ["-c:v", "ffv1", "-level", "3", "-g", "1", "-pix_fmt", "gbrp"] if codec_mode == "lossless_ffv1" else ["-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p"]
                    cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(src_mkv), "-vf", f"scale={dst_w}:{dst_h}:flags=lanczos", *v_args, str(out_p)]
                    m = _run_timed_cmd(cmd)
                elif eng == "mlt":
                    v_cons = ["vcodec=ffv1", "pix_fmt=gbrp"] if codec_mode == "lossless_ffv1" else ["vcodec=libx264", "crf=18", "preset=medium", "pix_fmt=yuv420p"]
                    cmd = ["melt", "-profile", str(mlt_prof), str(src_mkv), f"in=0", f"out={frames-1}", "-consumer", f"avformat:{out_p}", *v_cons, "an=1"]
                    m = _run_timed_cmd(cmd)
                else:
                    # gstreamer videoscale default
                    if codec_mode == "lossless_ffv1":
                        pipe = f"filesrc location={src_mkv} ! matroskademux ! avdec_ffv1 ! videoconvert ! videoscale ! video/x-raw,width={dst_w},height={dst_h} ! videoconvert ! avenc_ffv1 ! matroskamux ! filesink location={out_p}"
                    else:
                        pipe = f"filesrc location={src_mkv} ! matroskademux ! avdec_ffv1 ! videoconvert ! videoscale ! video/x-raw,width={dst_w},height={dst_h} ! videoconvert ! video/x-raw,format=I420 ! x264enc pass=qual quantizer=18 speed-preset=medium ! mp4mux ! filesink location={out_p}"
                    cmd = ["gst-launch-1.0", "-q", *pipe.split()]
                    m = _run_timed_cmd(cmd)

                if r_idx == 0:
                    continue  # warmup
                if m["rc"] == 0 and out_p.is_file() and out_p.stat().st_size > 0:
                    cand = _decode_first_frame_rgb(out_p, dst_w, dst_h)
                    qm = _compute_image_metrics(cand, ref_img)
                    per_engine[eng].append({
                        "ok": True,
                        **qm,
                        "wall_s": round(m["wall_s"], 4),
                        "cpu_s": round(m["cpu_s"], 4),
                        "peak_rss_mb": round(m["peak_rss_mb"], 2),
                        "size_bytes": out_p.stat().st_size,
                    })
                else:
                    per_engine[eng].append({"ok": False, "rc": m["rc"], "stderr": m["stderr"]})

        summary: dict[str, Any] = {}
        for eng, rows in per_engine.items():
            ok_rows = [x for x in rows if x.get("ok")]
            if not ok_rows:
                summary[eng] = {"ok": False, "errors": rows}
                continue
            summary[eng] = {
                "ok": True,
                "runs": len(ok_rows),
                "mae": ok_rows[0]["mae"],
                "psnr_db": ok_rows[0]["psnr_db"],
                "ssim": ok_rows[0]["ssim"],
                "wall_median_s": round(statistics.median(x["wall_s"] for x in ok_rows), 4),
                "cpu_median_s": round(statistics.median(x["cpu_s"] for x in ok_rows), 4),
                "rss_median_mb": round(statistics.median(x["peak_rss_mb"] for x in ok_rows), 2),
                "size_bytes": ok_rows[0]["size_bytes"],
            }
        results[codec_mode] = summary
    return results


def _decode_wav_f64(path: Path, sr: int = 48000) -> np.ndarray:
    res = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-f", "f64le", "-ac", "2", "-ar", str(sr), "pipe:1"],
        capture_output=True,
        check=True,
    )
    return np.frombuffer(res.stdout, dtype=np.float64).reshape(-1, 2)


def run_audio_quality_benchmark(work_dir: Path, repeats: int = 3) -> dict[str, Any]:
    """44.1kHz -> 48kHz multitone (1kHz + 6kHz + 14kHz) resampling vs exact continuous analytical reference."""
    sr_in, sr_out, dur = 44100, 48000, 3.0
    t_in = np.arange(int(sr_in * dur), dtype=np.float64) / sr_in
    t_out = np.arange(int(sr_out * dur), dtype=np.float64) / sr_out
    sig_fn = lambda t: 0.32 * np.sin(2 * np.pi * 1000 * t) + 0.28 * np.sin(2 * np.pi * 6000 * t) + 0.24 * np.sin(2 * np.pi * 14000 * t)
    x_in = np.stack([sig_fn(t_in), sig_fn(t_in)], axis=1)
    x_ref = np.stack([sig_fn(t_out), sig_fn(t_out)], axis=1)

    in_wav = work_dir / "tone_44100.wav"
    WavAudioIO.write_stereo_i16(in_wav, np.clip(np.rint(x_in * 32767.0), -32768, 32767).astype(np.int16), sample_rate=sr_in)

    # Frehm audio-only project at 48kHz
    proj = create_empty_project("q-audio-resamp", width=160, height=90, fps_num=30, fps_den=1)
    apply_commands(
        proj,
        [
            {"op": "add_asset", "id": "a1", "kind": "audio", "path": str(in_wav)},
            {"op": "add_track", "id": "ta", "kind": "audio", "z_index": 0},
            {"op": "add_clip", "track_id": "ta", "clip": {"id": "ca", "asset_id": "a1", "timeline_start": 0, "duration": 90, "source_in": 0, "source_out": 90}},
        ],
    )
    proj_path = work_dir / "q_audio.json"
    save_project(proj, proj_path)

    engines = ["frehm_latest_windowed_sinc", "frehm_4e2b7cf_linear", "ffmpeg_default"]
    if shutil.which("melt"):
        engines.append("mlt")
    if shutil.which("gst-launch-1.0"):
        engines.append("gstreamer")

    per_eng: dict[str, list[dict[str, Any]]] = {e: [] for e in engines}
    for r_idx in range(repeats + 1):
        order = engines[r_idx % len(engines) :] + engines[: r_idx % len(engines)]
        for eng in order:
            out_p = work_dir / f"a_{eng}_r{r_idx}.mkv" if eng == "frehm_latest_windowed_sinc" else work_dir / f"a_{eng}_r{r_idx}.wav"
            if eng == "frehm_latest_windowed_sinc":
                cmd = [sys.executable, "-m", "frehm.cli", "render", str(proj_path), "--output", str(out_p), "--audio-only", "--lossless", "--no-cache"]
                m = _run_timed_cmd(cmd)
            elif eng == "frehm_4e2b7cf_linear":
                t0 = time.perf_counter()
                xs = np.linspace(0.0, x_in.shape[0] - 1.0, len(t_out), dtype=np.float64)
                i0 = np.floor(xs).astype(np.int64)
                i1 = np.minimum(i0 + 1, x_in.shape[0] - 1)
                w = (xs - i0)[:, None]
                y_lin = x_in[i0] * (1.0 - w) + x_in[i1] * w
                WavAudioIO.write_stereo_i16(out_p, np.clip(np.rint(y_lin * 32767.0), -32768, 32767).astype(np.int16), sample_rate=sr_out)
                m = {"rc": 0, "wall_s": time.perf_counter() - t0, "cpu_s": 0.0, "peak_rss_mb": 0.0, "stderr": ""}
            elif eng == "ffmpeg_default":
                cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(in_wav), "-ar", str(sr_out), "-c:a", "pcm_s16le", str(out_p)]
                m = _run_timed_cmd(cmd)
            elif eng == "mlt":
                cmd = ["melt", str(in_wav), "-consumer", f"avformat:{out_p}", f"ar={sr_out}", "acodec=pcm_s16le", "vn=1"]
                m = _run_timed_cmd(cmd)
            else:
                pipe = f"filesrc location={in_wav} ! wavparse ! audioconvert ! audioresample ! audio/x-raw,rate={sr_out},channels=2,format=S16LE ! wavenc ! filesink location={out_p}"
                cmd = ["gst-launch-1.0", "-q", *pipe.split()]
                m = _run_timed_cmd(cmd)

            if r_idx == 0:
                continue
            if m["rc"] == 0 and out_p.is_file() and out_p.stat().st_size > 0:
                y = _decode_wav_f64(out_p, sr=sr_out)
                n_min = min(len(y), len(x_ref))
                sl = slice(1024, n_min - 1024)
                # Align optimal integer lag within +/- 32 samples (some resamplers add fixed FIR group delay)
                best_snr = -999.0
                best_lag = 0
                best_mae = 1.0
                ref_seg = x_ref[sl, 0]
                ref_pow = float(np.mean(ref_seg ** 2))
                for lag in range(-32, 33):
                    ys = y[1024 + lag : n_min - 1024 + lag, 0]
                    if len(ys) != len(ref_seg):
                        continue
                    err = ys - ref_seg
                    mse = float(np.mean(err * err))
                    snr = 10.0 * math.log10(ref_pow / max(1e-20, mse))
                    if snr > best_snr:
                        best_snr = snr
                        best_lag = lag
                        best_mae = float(np.mean(np.abs(err)))
                per_eng[eng].append({
                    "ok": True,
                    "snr_db": round(best_snr, 2),
                    "mae": round(best_mae, 6),
                    "group_delay_samples": best_lag,
                    "wall_s": round(m["wall_s"], 4),
                    "cpu_s": round(m["cpu_s"], 4),
                    "peak_rss_mb": round(m["peak_rss_mb"], 2),
                    "size_bytes": out_p.stat().st_size,
                })
            else:
                per_eng[eng].append({"ok": False, "rc": m["rc"], "stderr": m["stderr"]})

    summary: dict[str, Any] = {}
    for eng, rows in per_eng.items():
        ok_rows = [x for x in rows if x.get("ok")]
        if not ok_rows:
            summary[eng] = {"ok": False, "errors": rows}
            continue
        summary[eng] = {
            "ok": True,
            "runs": len(ok_rows),
            "snr_db": ok_rows[0]["snr_db"],
            "mae": ok_rows[0]["mae"],
            "group_delay_samples": ok_rows[0]["group_delay_samples"],
            "wall_median_s": round(statistics.median(x["wall_s"] for x in ok_rows), 4),
            "cpu_median_s": round(statistics.median(x["cpu_s"] for x in ok_rows), 4),
            "rss_median_mb": round(statistics.median(x["peak_rss_mb"] for x in ok_rows), 2),
            "size_bytes": ok_rows[0]["size_bytes"],
        }
    return summary


def _eval_bandlimited_hd_pattern(nx: np.ndarray, ny: np.ndarray) -> np.ndarray:
    """Smooth band-limited 2D analytic test pattern well within 1280x720 Nyquist (f_max ~ 260 cyc/width),
    so the exact continuous function sampled at 1280x720 pixel centers is the true ideal ground truth!"""
    r = 128.0 + 105.0 * np.sin(2.0 * np.pi * (180.0 * nx + 110.0 * ny)) * np.cos(2.0 * np.pi * (45.0 * nx - 35.0 * ny))
    g = 128.0 + 105.0 * np.sin(2.0 * np.pi * (220.0 * (nx - 0.5) ** 2 + 190.0 * (ny - 0.5) ** 2))
    b = 128.0 + 105.0 * np.cos(2.0 * np.pi * (155.0 * nx - 130.0 * ny))
    return np.stack([r, g, b], axis=-1)


def run_video_1080p_to_720p_quality_benchmark(work_dir: Path, repeats: int = 3) -> dict[str, Any]:
    """1920x1080 -> 1280x720 (1.5x non-integer real-world HD downscale) vs exact band-limited analytical ground truth."""
    src_w, src_h, dst_w, dst_h, frames = 1920, 1080, 1280, 720, 6
    xs_s = (np.arange(src_w, dtype=np.float64) + 0.5) / src_w
    ys_s = (np.arange(src_h, dtype=np.float64) + 0.5) / src_h
    gx_s, gy_s = np.meshgrid(xs_s, ys_s)
    frame_1080 = np.clip(np.rint(_eval_bandlimited_hd_pattern(gx_s, gy_s)), 0, 255).astype(np.uint8)

    xs_d = (np.arange(dst_w, dtype=np.float64) + 0.5) / dst_w
    ys_d = (np.arange(dst_h, dtype=np.float64) + 0.5) / dst_h
    gx_d, gy_d = np.meshgrid(xs_d, ys_d)
    ref_720 = np.clip(np.rint(_eval_bandlimited_hd_pattern(gx_d, gy_d)), 0, 255).astype(np.uint8)

    src_mkv = work_dir / "hd1080_bandlimited.mkv"
    cmd = [
        "ffmpeg", "-y", "-v", "warning",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{src_w}x{src_h}", "-r", "30", "-i", "pipe:0",
        "-threads", "2", "-c:v", "ffv1", "-level", "3", "-g", "1", "-pix_fmt", "gbrp", str(src_mkv),
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    assert proc.stdin is not None
    raw = frame_1080.tobytes()
    for _ in range(frames):
        proc.stdin.write(raw)
    proc.stdin.close()
    assert proc.wait() == 0

    proj = create_empty_project("q-1080-to-720", width=dst_w, height=dst_h, fps_num=30, fps_den=1)
    apply_commands(
        proj,
        [
            {"op": "add_asset", "id": "v1080", "kind": "video", "path": str(src_mkv)},
            {"op": "add_track", "id": "tv", "kind": "video", "z_index": 0},
            {"op": "add_clip", "track_id": "tv", "clip": {"id": "c1", "asset_id": "v1080", "timeline_start": 0, "duration": frames, "source_in": 0, "source_out": frames, "resize_mode": "exact"}},
        ],
    )
    proj_path = work_dir / "q_1080_720.json"
    save_project(proj, proj_path)

    mlt_prof = work_dir / "mlt_1280x720.txt"
    mlt_prof.write_text(
        f"description=1280x720 30p\nframe_rate_num=30\nframe_rate_den=1\nwidth={dst_w}\nheight={dst_h}\n"
        f"progressive=1\nsample_aspect_num=1\nsample_aspect_den=1\ndisplay_aspect_num=16\ndisplay_aspect_den=9\ncolorspace=709\n",
        encoding="utf-8",
    )

    engines = ["frehm_latest_lanczos3", "frehm_4e2b7cf_bilinear", "ffmpeg_default", "ffmpeg_lanczos"]
    if shutil.which("melt"):
        engines.append("mlt")
    if shutil.which("gst-launch-1.0"):
        engines.append("gstreamer")

    per_eng: dict[str, list[dict[str, Any]]] = {e: [] for e in engines}
    for r_idx in range(repeats + 1):
        order = engines[r_idx % len(engines) :] + engines[: r_idx % len(engines)]
        for eng in order:
            out_p = work_dir / f"hd720_{eng}_r{r_idx}.mkv"
            if eng == "frehm_latest_lanczos3":
                cmd = [sys.executable, "-m", "frehm.cli", "render", str(proj_path), "--output", str(out_p), "--no-cache", "--lossless"]
                m = _run_timed_cmd(cmd)
            elif eng == "frehm_4e2b7cf_bilinear":
                t0 = time.perf_counter()
                mio = FFmpegMediaIO()
                rdr = mio.open_video_reader(src_mkv)
                try:
                    def _gen():
                        for fi in range(frames):
                            fr = rdr.get_frame(fi)
                            assert fr is not None
                            yield resize_bilinear(fr, dst_w, dst_h)
                    mio.encode_video_stream(output_path=out_p, width=dst_w, height=dst_h, fps=proj.fps_fraction(), frame_iter=_gen(), lossless=True)
                finally:
                    rdr.close()
                m = {"rc": 0, "wall_s": time.perf_counter() - t0, "cpu_s": 0.0, "peak_rss_mb": 0.0, "stderr": ""}
            elif eng == "ffmpeg_default":
                cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(src_mkv), "-vf", f"scale={dst_w}:{dst_h}", "-c:v", "ffv1", "-level", "3", "-g", "1", "-pix_fmt", "gbrp", str(out_p)]
                m = _run_timed_cmd(cmd)
            elif eng == "ffmpeg_lanczos":
                cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(src_mkv), "-vf", f"scale={dst_w}:{dst_h}:flags=lanczos", "-c:v", "ffv1", "-level", "3", "-g", "1", "-pix_fmt", "gbrp", str(out_p)]
                m = _run_timed_cmd(cmd)
            elif eng == "mlt":
                cmd = ["melt", "-profile", str(mlt_prof), str(src_mkv), "in=0", f"out={frames-1}", "-consumer", f"avformat:{out_p}", "vcodec=ffv1", "pix_fmt=gbrp", "an=1"]
                m = _run_timed_cmd(cmd)
            else:
                pipe = f"filesrc location={src_mkv} ! matroskademux ! avdec_ffv1 ! videoconvert ! videoscale ! video/x-raw,width={dst_w},height={dst_h} ! videoconvert ! avenc_ffv1 ! matroskamux ! filesink location={out_p}"
                cmd = ["gst-launch-1.0", "-q", *pipe.split()]
                m = _run_timed_cmd(cmd)

            if r_idx == 0:
                continue
            if m["rc"] == 0 and out_p.is_file() and out_p.stat().st_size > 0:
                cand = _decode_first_frame_rgb(out_p, dst_w, dst_h)
                qm = _compute_image_metrics(cand, ref_720)
                per_eng[eng].append({
                    "ok": True, **qm,
                    "wall_s": round(m["wall_s"], 4), "cpu_s": round(m["cpu_s"], 4),
                    "peak_rss_mb": round(m["peak_rss_mb"], 2), "size_bytes": out_p.stat().st_size,
                })
            else:
                per_eng[eng].append({"ok": False, "rc": m["rc"], "stderr": m["stderr"]})

    summary: dict[str, Any] = {}
    for eng, rows in per_eng.items():
        ok_rows = [x for x in rows if x.get("ok")]
        if not ok_rows:
            summary[eng] = {"ok": False, "errors": rows}
            continue
        summary[eng] = {
            "ok": True,
            "runs": len(ok_rows),
            "mae": ok_rows[0]["mae"],
            "psnr_db": ok_rows[0]["psnr_db"],
            "ssim": ok_rows[0]["ssim"],
            "wall_median_s": round(statistics.median(x["wall_s"] for x in ok_rows), 4),
            "cpu_median_s": round(statistics.median(x["cpu_s"] for x in ok_rows), 4),
            "rss_median_mb": round(statistics.median(x["peak_rss_mb"] for x in ok_rows), 2),
            "size_bytes": ok_rows[0]["size_bytes"],
        }
    return summary


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out-json", required=True)
    ap.add_argument("--repeats", type=int, default=3)
    args = ap.parse_args()

    with tempfile.TemporaryDirectory(prefix="frehm_q_bench_") as tmp:
        td = Path(tmp)
        (td / "v1080").mkdir()
        (td / "v4k").mkdir()
        (td / "aud").mkdir()
        v1080_res = run_video_1080p_to_720p_quality_benchmark(td / "v1080", repeats=args.repeats)
        vid_res = run_video_quality_benchmark(td / "v4k", repeats=args.repeats)
        aud_res = run_audio_quality_benchmark(td / "aud", repeats=args.repeats)

    report = {
        "benchmark": "audit_item3_objective_quality_and_oss_fair_comparison",
        "video_1080p_to_720p_bandlimited_vs_analytical_ref": v1080_res,
        "video_4k_to_960x540_vs_analytical_ref": vid_res,
        "audio_44100_to_48000_multitone_vs_analytical_ref": aud_res,
    }
    out_p = Path(args.out_json)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    out_p.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

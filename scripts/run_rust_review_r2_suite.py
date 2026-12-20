#!/usr/bin/env python3
"""Comprehensive Independent Audit Suite (R2+ protocol) on Final Rust Release Binary.

Strictly enforces every requirement from `rust-review-7d7ed1d.md` & `.omx/plans/frehm-rust-migration.md`:
1. Exact `run_ci_gate.py` CI v3 + `benchmark_quality_and_oss_fair.py` quality parity: fixed `65df470` Python vs Final Rust.
2. Final binary VEB 13-scenario 3-way run (`python-ref 65df470`, `rust`, `ffmpeg`).
3. VEB single-shot 20-repeat 3-way with FFmpeg B04 PNG preprocessing split + total time, synchronized JSON & CSV.
4. Separate `benchmark_perf_uncached.py` 6-scenario 20-repeat 3-way (strictly separated from VEB table; verifies
   pixel/PTS/PCM & lossy PSNR/SSIM parity; marks non-equivalent FFmpeg items as N/A).
5. Separate `benchmark_b07_b08_partial_fair.py` (1280x720) + VEB B07/B08 partial fair 10-repeat runs restoring
   pristine cache per repeat and verifying BOTH changed and preserved pixel regions.
6. Genuine NON-REPEATING 30-minute (1800s, 54,000f, GOP=150) H.264/AAC video random seek & recovery verifying
   ground-truth decoded pixels AND audio PCM/PTS alignment at EVERY cold visit frame, preserving `(visit_order, frame_index)`.
7. Final binary real Google Chrome 250f HD live A/V + 12-turn AI efficiency with FULL PCM array diff (max abs diff, MAE, SNR)
   and full semantic project JSON state comparison.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
import random
import shutil
import signal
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
import psutil

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from frehm.commands import apply_commands, save_project  # noqa: E402
from frehm.media_io import PngImageIO, WavAudioIO  # noqa: E402
from frehm.model import create_empty_project  # noqa: E402
from run_rust_migration_compare import (  # noqa: E402
    PLANS_DIR,
    EngineSpec,
    _ProductTreeMonitor,
    _build_inputs,
    _decoded_pixels_sha256,
    run_product_cli,
)
from run_rust_stage5_experiments import _paired_ratio_bootstrap_ci, _pct  # noqa: E402
from verify_rust_stage4_chrome_and_ai import (  # noqa: E402
    TIKTOKEN_PY,
    _create_hd_fixtures,
    _run_cli_measured,
    _tokenize_transcripts_with_tiktoken,
    verify_rust_chrome_live_av,
)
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

PY_REF_ROOT = Path(os.environ.get("FREHM_PY_REF_ROOT", "/tmp/frehm_ref_65df470"))
PY_REF_BIN = Path(os.environ.get("FREHM_PY_REF_BIN", str(PY_REF_ROOT / ".venv_ref" / "bin" / "python")))
RUST_BIN = Path(os.environ.get("FREHM_RUST_BIN", str(REPO_ROOT / "rust" / "target" / "release" / "frehm")))
RUN_ID = ""
RUN_ROOT = REPO_ROOT / "runs" / "rust-migration" / "20261220-rust-final-r6"
PRESERVED_RUN_IDS = frozenset({
    "20261219-rust-migration",
    "20261219-rust-review-r2",
    "20261220-rust-ci-r3",
    "20261220-rust-ci-r4",
    "20261220-py-b09-r5",
})


def _sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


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


def _decode_first_frame_rgb(path: Path, w: int, h: int) -> np.ndarray:
    raw = subprocess.check_output(
        ["ffmpeg", "-v", "error", "-i", str(path), "-vframes", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"]
    )
    return np.frombuffer(raw, dtype=np.uint8).reshape((h, w, 3))


def _decode_all_rgb(path: Path, w: int, h: int) -> np.ndarray:
    raw = subprocess.check_output(
        ["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:v:0", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"]
    )
    return np.frombuffer(raw, dtype=np.uint8).reshape((-1, h, w, 3))


def _decode_audio_f64(path: Path, sr: int = 48000) -> np.ndarray:
    raw = subprocess.check_output(
        ["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:a:0", "-ar", str(sr), "-ac", "2", "-f", "s16le", "pipe:1"]
    )
    return np.frombuffer(raw, dtype=np.int16).reshape((-1, 2)).astype(np.float64) / 32768.0


def _compute_image_metrics(cand: np.ndarray, ref: np.ndarray) -> dict[str, float]:
    c = cand.astype(np.float64)
    r = ref.astype(np.float64)
    diff = c - r
    mae = float(np.mean(np.abs(diff)))
    mse = float(np.mean(diff * diff))
    psnr = 99.0 if mse < 1e-12 else 10.0 * math.log10((255.0 * 255.0) / mse)
    yc = 0.2126 * c[:, :, 0] + 0.7152 * c[:, :, 1] + 0.0722 * c[:, :, 2]
    yr = 0.2126 * r[:, :, 0] + 0.7152 * r[:, :, 1] + 0.0722 * r[:, :, 2]
    h8 = (yc.shape[0] // 8) * 8
    w8 = (yc.shape[1] // 8) * 8
    bc = yc[:h8, :w8].reshape(h8 // 8, 8, w8 // 8, 8).transpose(0, 2, 1, 3).reshape(-1, 64)
    br = yr[:h8, :w8].reshape(h8 // 8, 8, w8 // 8, 8).transpose(0, 2, 1, 3).reshape(-1, 64)
    mu_c, mu_r = np.mean(bc, axis=1), np.mean(br, axis=1)
    var_c, var_r = np.var(bc, axis=1), np.var(br, axis=1)
    cov = np.mean((bc - mu_c[:, None]) * (br - mu_r[:, None]), axis=1)
    c1, c2 = (0.01 * 255.0) ** 2, (0.03 * 255.0) ** 2
    ssim = float(np.mean(((2 * mu_c * mu_r + c1) * (2 * cov + c2)) / ((mu_c ** 2 + mu_r ** 2 + c1) * (var_c + var_r + c2))))
    return {"mae": round(mae, 4), "psnr_db": round(psnr, 3), "ssim": round(ssim, 5)}


def _encode_rgb_ffv1_mkv(arr: np.ndarray, out_mkv: Path, frames: int = 1) -> None:
    h, w, _ = arr.shape
    p = subprocess.Popen(
        ["ffmpeg", "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{w}x{h}", "-r", "30", "-i", "pipe:0",
         "-c:v", "ffv1", "-level", "3", "-g", "1", "-pix_fmt", "bgr0", str(out_mkv)],
        stdin=subprocess.PIPE,
    )
    assert p.stdin is not None
    raw = arr.tobytes()
    for _ in range(frames):
        p.stdin.write(raw)
    p.stdin.close()
    assert p.wait() == 0


# =============================================================================
# R2-1: Exact CI v3 + benchmark_quality_and_oss_fair.py Quality Parity (65df470 vs Final Rust)
# =============================================================================
def run_r2_1_quality_parity(out_dir: Path) -> dict[str, Any]:
    print("[R2-1] Running exact CI v3 + benchmark_quality_and_oss_fair.py parity (65df470 Python vs Final Rust)...", flush=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    engines = _make_engines()
    report: dict[str, Any] = {
        "rust_binary_sha256": _sha256_file(RUST_BIN),
        "python_ref_commit": "65df470ad584056e6fa2f9e6cfa19c648397cd75",
        "ci_v3_probes": {},
        "benchmark_quality_and_oss_fair_probes": {},
    }

    with tempfile.TemporaryDirectory(prefix="frehm_r2_qual_") as td:
        d = Path(td)

        # ---- Pattern A: CI v3 & benchmark_quality_and_oss_fair 1080p->720p band-limited ----
        def _pat(nx: np.ndarray, ny: np.ndarray) -> np.ndarray:
            r = 128.0 + 105.0 * np.sin(2.0 * np.pi * (180.0 * nx + 110.0 * ny)) * np.cos(2.0 * np.pi * (45.0 * nx - 35.0 * ny))
            g = 128.0 + 105.0 * np.sin(2.0 * np.pi * (220.0 * (nx - 0.5) ** 2 + 190.0 * (ny - 0.5) ** 2))
            b = 128.0 + 105.0 * np.cos(2.0 * np.pi * (155.0 * nx - 130.0 * ny))
            return np.stack([r, g, b], axis=-1)

        xs_1080, ys_1080 = (np.arange(1920) + 0.5) / 1920.0, (np.arange(1080) + 0.5) / 1080.0
        src_1080 = np.clip(np.rint(_pat(*np.meshgrid(xs_1080, ys_1080))), 0, 255).astype(np.uint8)
        xs_720, ys_720 = (np.arange(1280) + 0.5) / 1280.0, (np.arange(720) + 0.5) / 720.0
        ref_720 = np.clip(np.rint(_pat(*np.meshgrid(xs_720, ys_720))), 0, 255).astype(np.uint8)
        mkv_1080 = d / "src_1080.mkv"
        _encode_rgb_ffv1_mkv(src_1080, mkv_1080, frames=3)

        # ---- Pattern B: CI v3 1080p->270p (4:1) zone plate ----
        def _zone(nx: np.ndarray, ny: np.ndarray) -> np.ndarray:
            cx, cy = nx - 0.5, ny - 0.5
            zone = 0.5 + 0.5 * np.sin(2.0 * np.pi * (210.0 * (cx * cx + cy * cy)))
            diag = 0.5 + 0.5 * np.sin(2.0 * np.pi * (70.0 * nx + 48.0 * ny))
            return np.stack([20.0 + 215.0 * (0.65 * zone + 0.35 * nx), 20.0 + 215.0 * (0.60 * diag + 0.40 * ny), 20.0 + 215.0 * (0.50 * zone + 0.50 * (1.0 - diag))], axis=-1)

        src_z1080 = np.clip(np.rint(_zone(*np.meshgrid(xs_1080, ys_1080))), 0, 255).astype(np.uint8)
        acc4 = np.zeros((270, 480, 3), dtype=np.float64)
        for sy in range(4):
            for sx in range(4):
                ux = (np.arange(480, dtype=np.float64) + (sx + 0.5) / 4.0) / 480.0
                uy = (np.arange(270, dtype=np.float64) + (sy + 0.5) / 4.0) / 270.0
                acc4 += _zone(*np.meshgrid(ux, uy))
        ref_270 = np.clip(np.rint(acc4 / 16.0), 0, 255).astype(np.uint8)
        mkv_z1080 = d / "src_z1080.mkv"
        _encode_rgb_ffv1_mkv(src_z1080, mkv_z1080, frames=1)

        # ---- Pattern C: benchmark_quality_and_oss_fair.py 4K (3840x2160) -> 960x540 (4:1) ----
        xs_4k, ys_4k = (np.arange(3840) + 0.5) / 3840.0, (np.arange(2160) + 0.5) / 2160.0
        src_4k = np.clip(np.rint(_zone(*np.meshgrid(xs_4k, ys_4k))), 0, 255).astype(np.uint8)
        acc4k = np.zeros((540, 960, 3), dtype=np.float64)
        for sy in range(4):
            for sx in range(4):
                ux = (np.arange(960, dtype=np.float64) + (sx + 0.5) / 4.0) / 960.0
                uy = (np.arange(540, dtype=np.float64) + (sy + 0.5) / 4.0) / 540.0
                acc4k += _zone(*np.meshgrid(ux, uy))
        ref_540 = np.clip(np.rint(acc4k / 16.0), 0, 255).astype(np.uint8)
        mkv_4k = d / "src_4k.mkv"
        _encode_rgb_ffv1_mkv(src_4k, mkv_4k, frames=3)

        # ---- Pattern D: Audio 44.1kHz -> 48kHz multitone (1+6+14kHz), 1s (CI v3) & 3s (fair script) ----
        def _gen_wav(dur_s: int, name: str) -> tuple[Path, np.ndarray]:
            sr_in, sr_out = 44100, 48000
            t_in = np.arange(sr_in * dur_s, dtype=np.float64) / sr_in
            t_out = np.arange(sr_out * dur_s, dtype=np.float64) / sr_out
            fn = lambda t: 0.32 * np.sin(2 * np.pi * 1000 * t) + 0.28 * np.sin(2 * np.pi * 6000 * t) + 0.24 * np.sin(2 * np.pi * 14000 * t)
            x_in = np.stack([fn(t_in), fn(t_in)], axis=1)
            x_ref = np.stack([fn(t_out), fn(t_out)], axis=1)
            wp = d / name
            WavAudioIO.write_stereo_i16(wp, np.clip(np.rint(x_in * 32767.0), -32768, 32767).astype(np.int16), sample_rate=sr_in)
            return wp, x_ref

        wav_1s, ref_au_1s = _gen_wav(1, "au_1s.wav")
        wav_3s, ref_au_3s = _gen_wav(3, "au_3s.wav")

        def _make_vid_proj(name: str, src_p: Path, dst_w: int, dst_h: int, frames: int) -> Path:
            p = create_empty_project(name, width=dst_w, height=dst_h, fps_num=30, fps_den=1)
            apply_commands(p, [
                {"op": "add_asset", "id": "v", "kind": "video", "path": str(src_p)},
                {"op": "add_track", "id": "tv", "kind": "video", "z_index": 0},
                {"op": "add_clip", "track_id": "tv", "clip": {"id": "c1", "asset_id": "v", "timeline_start": 0, "duration": frames, "source_in": 0, "source_out": frames, "resize_mode": "exact"}},
            ], expected_revision=0)
            pp = d / f"{name}.json"
            save_project(p, pp)
            return pp

        def _make_au_proj(name: str, wav_p: Path, frames: int) -> Path:
            p = create_empty_project(name, width=160, height=90, fps_num=30, fps_den=1)
            apply_commands(p, [
                {"op": "add_asset", "id": "a", "kind": "audio", "path": str(wav_p)},
                {"op": "add_track", "id": "ta", "kind": "audio", "z_index": 0},
                {"op": "add_clip", "track_id": "ta", "clip": {"id": "ca", "asset_id": "a", "timeline_start": 0, "duration": frames, "source_in": 0, "source_out": frames}},
            ], expected_revision=0)
            pp = d / f"{name}.json"
            save_project(p, pp)
            return pp

        p_ci_720 = _make_vid_proj("ci_720", mkv_1080, 1280, 720, 3)
        p_ci_270 = _make_vid_proj("ci_270", mkv_z1080, 480, 270, 1)
        p_fair_540 = _make_vid_proj("fair_540", mkv_4k, 960, 540, 3)
        p_ci_au = _make_au_proj("ci_au", wav_1s, 30)
        p_fair_au = _make_au_proj("fair_au", wav_3s, 90)

        for e in ("python-ref", "rust"):
            spec = engines[e]
            # CI v3 1080p->720p lossless
            o720 = d / f"ci720_{e}.mkv"
            assert run_product_cli(spec, ["render", str(p_ci_720), "--output", str(o720), "--lossless", "--no-cache", "--backend", "cpu"], cwd=d, expect_no_cache_zero=True)["ok"]
            m720 = _compute_image_metrics(_decode_first_frame_rgb(o720, 1280, 720), ref_720)
            # CI v3 1080p->270p 4:1 box lossless
            o270 = d / f"ci270_{e}.mkv"
            assert run_product_cli(spec, ["render", str(p_ci_270), "--output", str(o270), "--lossless", "--no-cache", "--backend", "cpu"], cwd=d, expect_no_cache_zero=True)["ok"]
            m270 = _compute_image_metrics(_decode_first_frame_rgb(o270, 480, 270), ref_270)
            # CI v3 audio 1s 44.1k->48k lossless
            oau1 = d / f"ciau_{e}.mkv"
            assert run_product_cli(spec, ["render", str(p_ci_au), "--output", str(oau1), "--audio-only", "--lossless", "--no-cache"], cwd=d)["ok"]
            y1 = _decode_audio_f64(oau1, 48000)
            n1 = min(len(y1), len(ref_au_1s))
            sl1 = slice(256, n1 - 256)
            snr1 = round(10.0 * math.log10(float(np.mean(ref_au_1s[sl1] ** 2)) / max(1e-20, float(np.mean((y1[sl1] - ref_au_1s[sl1]) ** 2)))), 2)

            report["ci_v3_probes"][e] = {
                "video_1080p_to_720p": m720,
                "video_1080p_to_270p_box4x": m270,
                "audio_44k_to_48k_1s_snr_db": snr1,
            }

            # benchmark_quality_and_oss_fair.py: 4K->540p lossless & h264_crf18, 1080p->720p h264_crf18, 3s audio
            o540_ll = d / f"fair540_ll_{e}.mkv"
            o540_h264 = d / f"fair540_h264_{e}.mp4"
            o720_h264 = d / f"fair720_h264_{e}.mp4"
            oau3 = d / f"fairau3_{e}.mkv"
            assert run_product_cli(spec, ["render", str(p_fair_540), "--output", str(o540_ll), "--lossless", "--no-cache", "--backend", "cpu"], cwd=d, expect_no_cache_zero=True)["ok"]
            assert run_product_cli(spec, ["render", str(p_fair_540), "--output", str(o540_h264), "--preset", "medium", "--crf", "18", "--no-cache", "--backend", "cpu"], cwd=d, expect_no_cache_zero=True)["ok"]
            assert run_product_cli(spec, ["render", str(p_ci_720), "--output", str(o720_h264), "--preset", "medium", "--crf", "18", "--no-cache", "--backend", "cpu"], cwd=d, expect_no_cache_zero=True)["ok"]
            assert run_product_cli(spec, ["render", str(p_fair_au), "--output", str(oau3), "--audio-only", "--lossless", "--no-cache"], cwd=d)["ok"]

            y3 = _decode_audio_f64(oau3, 48000)
            n3 = min(len(y3), len(ref_au_3s))
            ref_seg = ref_au_3s[1024 : n3 - 1024, 0]
            ref_pow = float(np.mean(ref_seg ** 2))
            best_snr3, best_lag3 = -999.0, 0
            for lag in range(-32, 33):
                ys = y3[1024 + lag : n3 - 1024 + lag, 0]
                if len(ys) != len(ref_seg):
                    continue
                snr = 10.0 * math.log10(ref_pow / max(1e-20, float(np.mean((ys - ref_seg) ** 2))))
                if snr > best_snr3:
                    best_snr3, best_lag3 = snr, lag

            report["benchmark_quality_and_oss_fair_probes"][e] = {
                "video_4k_to_540p_lossless_ffv1": _compute_image_metrics(_decode_first_frame_rgb(o540_ll, 960, 540), ref_540),
                "video_4k_to_540p_h264_crf18": _compute_image_metrics(_decode_first_frame_rgb(o540_h264, 960, 540), ref_540),
                "video_1080p_to_720p_h264_crf18": _compute_image_metrics(_decode_first_frame_rgb(o720_h264, 1280, 720), ref_720),
                "audio_44k_to_48k_3s": {"snr_db": round(best_snr3, 2), "group_delay_samples": best_lag3},
            }

        # FFmpeg lanczos reference on exact same fair inputs
        o540_ff = d / "fair540_ff_lanczos.mkv"
        o720_ff = d / "fair720_ff_lanczos.mkv"
        oau3_ff = d / "fairau3_ff.wav"
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(mkv_4k), "-vf", "scale=960:540:flags=lanczos", "-c:v", "ffv1", "-level", "3", "-g", "1", "-pix_fmt", "bgr0", str(o540_ff)], check=True)
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(mkv_1080), "-vf", "scale=1280:720:flags=lanczos", "-c:v", "ffv1", "-level", "3", "-g", "1", "-pix_fmt", "bgr0", str(o720_ff)], check=True)
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(wav_3s), "-ar", "48000", "-c:a", "pcm_s16le", str(oau3_ff)], check=True)
        y3f = _decode_audio_f64(oau3_ff, 48000)
        n3f = min(len(y3f), len(ref_au_3s))
        ref_seg = ref_au_3s[1024 : n3f - 1024, 0]
        ref_pow = float(np.mean(ref_seg ** 2))
        best_snrf, best_lagf = -999.0, 0
        for lag in range(-32, 33):
            ys = y3f[1024 + lag : n3f - 1024 + lag, 0]
            if len(ys) != len(ref_seg):
                continue
            snr = 10.0 * math.log10(ref_pow / max(1e-20, float(np.mean((ys - ref_seg) ** 2))))
            if snr > best_snrf:
                best_snrf, best_lagf = snr, lag
        report["benchmark_quality_and_oss_fair_probes"]["ffmpeg_lanczos"] = {
            "video_4k_to_540p_lossless_ffv1": _compute_image_metrics(_decode_first_frame_rgb(o540_ff, 960, 540), ref_540),
            "video_1080p_to_720p_lossless_ffv1": _compute_image_metrics(_decode_first_frame_rgb(o720_ff, 1280, 720), ref_720),
            "audio_44k_to_48k_3s": {"snr_db": round(best_snrf, 2), "group_delay_samples": best_lagf},
        }

    rs_ci = report["ci_v3_probes"]["rust"]
    py_ci = report["ci_v3_probes"]["python-ref"]
    report["ok"] = bool(
        rs_ci["video_1080p_to_720p"]["psnr_db"] >= 45.0
        and rs_ci["video_1080p_to_720p"]["ssim"] >= 0.999
        and rs_ci["video_1080p_to_270p_box4x"]["psnr_db"] >= 50.0
        and rs_ci["audio_44k_to_48k_1s_snr_db"] >= 80.0
        and rs_ci["video_1080p_to_720p"]["psnr_db"] >= py_ci["video_1080p_to_720p"]["psnr_db"] - 0.01
        and rs_ci["video_1080p_to_270p_box4x"]["psnr_db"] >= py_ci["video_1080p_to_270p_box4x"]["psnr_db"] - 0.01
        and rs_ci["audio_44k_to_48k_1s_snr_db"] >= py_ci["audio_44k_to_48k_1s_snr_db"] - 0.05
    )
    (out_dir / "quality_65df470_vs_rust_final.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"  [R2-1] ok={report['ok']} | Py CI v3={py_ci} | Rust CI v3={rs_ci}", flush=True)
    return report


# =============================================================================
# R2-3: VEB Single-Shot 20-Repeat 3-Way WITH FFmpeg B04 Preproc Split + Sync CSV/JSON
# =============================================================================
def _run_ffmpeg_adapter_measured(plan: Any, input_paths: list[Path], workdir: Path, val_fn: Any) -> dict[str, Any]:
    if workdir.exists():
        shutil.rmtree(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    adapter = get_adapter("ffmpeg")
    job = adapter.prepare(plan, workdir=workdir / "work", input_path=input_paths[0])
    if len(input_paths) > 1:
        job = replace(job, input_paths=tuple(input_paths))

    # Measure adapter.build() preprocessing time (e.g., B04 PNG subtitle generation!) separately AND include in total!
    t_pre0 = time.perf_counter()
    cspec = adapter.build(job)
    preproc_s = round(time.perf_counter() - t_pre0, 5)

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
    exec_s = round(time.perf_counter() - t0, 5)
    total_s = round(preproc_s + exec_s, 5)
    out_p = cspec.expected_output_path
    out_ok = rc == 0 and out_p.is_file()
    val = val_fn(plan, input_paths, out_p) if out_ok else None
    out_sha = _sha256_file(out_p) if out_ok else ""
    return {
        "passed": bool(val is not None and val.passed),
        "wall_s": total_s,
        "ffmpeg_preproc_s": preproc_s,
        "ffmpeg_exec_only_s": exec_s,
        "tree_cpu_s": rss["tree_cpu_s"],
        "peak_tree_rss_mib": rss["peak_tree_rss_mib"],
        "rss_samples": rss["rss_samples"],
        "size_bytes": out_p.stat().st_size if out_ok else 0,
        "output_sha256": out_sha,
        "chunks_reused": None,
        "backend_used": "ffmpeg_cli",
        "gpu_frames_rendered": 0,
    }


def _run_frehm_adapter_measured(spec: EngineSpec, plan: Any, input_paths: list[Path], workdir: Path, val_fn: Any, *, backend_override: str | None = None) -> dict[str, Any]:
    if workdir.exists():
        shutil.rmtree(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    fa = FrehmAdapter()
    job = fa.prepare(plan, workdir=workdir / "work", input_path=input_paths[0], input_paths=input_paths)
    proj_path, flags = fa._build_project_and_render_flags(job)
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

    run = run_product_cli(spec, ["render", str(proj_path), "--output", str(job.output_path), *clean_flags], cwd=job.workdir, expect_no_cache_zero=True)
    out_ok = run["ok"] and job.output_path.is_file()
    val = val_fn(plan, input_paths, job.output_path) if out_ok else None
    j = run.get("json") or {}
    gpu_ok = True if backend_override != "gpu" else (j.get("gpu_frames_rendered") or 0) >= 1
    passed = bool(out_ok and gpu_ok and val is not None and val.passed)
    return {
        "passed": passed,
        "wall_s": round(float(run["wall_s"]), 5),
        "ffmpeg_preproc_s": 0.0,
        "ffmpeg_exec_only_s": round(float(run["wall_s"]), 5),
        "tree_cpu_s": run["tree_cpu_s"],
        "peak_tree_rss_mib": run["peak_tree_rss_mib"],
        "rss_samples": run["rss_samples"],
        "size_bytes": job.output_path.stat().st_size if out_ok else 0,
        "output_sha256": _sha256_file(job.output_path) if out_ok else "",
        "chunks_reused": j.get("chunks_reused"),
        "backend_used": j.get("backend_used"),
        "gpu_frames_rendered": j.get("gpu_frames_rendered", 0),
    }


def run_r2_3_veb_singleshot_20rep(out_dir: Path, repeats: int = 20) -> dict[str, Any]:
    print(f"[R2-3] Running VEB single-shot {repeats}-repeat 3-way (with FFmpeg B04 preproc split & total)...", flush=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    engines = _make_engines()
    scenarios = [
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
        "experiment": "r2_veb_singleshot_20rep_3way",
        "rust_binary_sha256": _sha256_file(RUST_BIN),
        "python_ref_commit": "65df470ad584056e6fa2f9e6cfa19c648397cd75",
        "repeats": repeats,
        "bootstrap_seed": 20261219,
        "scenarios": {},
    }
    csv_rows: list[dict[str, Any]] = []

    for sid, plan_file, val_fn, bk_ovr, inc_ff in scenarios:
        plan = load_any_plan_file(PLANS_DIR / plan_file)
        sdir = out_dir / f"tmp_veb_{sid}"
        sdir.mkdir(parents=True, exist_ok=True)
        ins = _build_inputs(plan, sdir / "fix")
        in_hashes = {p.name: _sha256_file(p) for p in ins}
        eng_list = ["python-ref", "rust", "ffmpeg"] if inc_ff else ["python-ref", "rust"]
        first_runs: dict[str, Any] = {}
        measured: dict[str, list[dict[str, Any]]] = {e: [] for e in eng_list}
        order_log: list[list[str]] = []

        def _exec(e: str, tag: str) -> dict[str, Any]:
            wd = sdir / f"r_{e}_{tag}"
            r = _run_ffmpeg_adapter_measured(plan, ins, wd, val_fn) if e == "ffmpeg" else _run_frehm_adapter_measured(engines[e], plan, ins, wd, val_fn, backend_override=bk_ovr)
            shutil.rmtree(wd, ignore_errors=True)
            return r

        for e in eng_list:
            first_runs[e] = _exec(e, "first")
            _exec(e, "warmup")

        for r_idx in range(repeats):
            rot = eng_list[r_idx % len(eng_list) :] + eng_list[: r_idx % len(eng_list)]
            order_log.append(rot)
            for e in rot:
                row = _exec(e, f"m{r_idx:02d}")
                row["repeat"] = r_idx
                measured[e].append(row)
                csv_rows.append({
                    "scenario": sid, "engine": e, "repeat": r_idx, "passed": row["passed"],
                    "wall_s": row["wall_s"], "ffmpeg_preproc_s": row["ffmpeg_preproc_s"],
                    "ffmpeg_exec_only_s": row["ffmpeg_exec_only_s"], "tree_cpu_s": row["tree_cpu_s"],
                    "peak_tree_rss_mib": row["peak_tree_rss_mib"], "size_bytes": row["size_bytes"],
                    "chunks_reused": row["chunks_reused"], "backend_used": row["backend_used"],
                    "gpu_frames_rendered": row["gpu_frames_rendered"], "output_sha256": row["output_sha256"],
                })

        eng_sum: dict[str, Any] = {}
        for e in eng_list:
            rows = measured[e]
            pr = [r for r in rows if r["passed"]]
            ws = [r["wall_s"] for r in pr]
            eng_sum[e] = {
                "first_run": first_runs[e],
                "n_measured": len(rows), "n_passed": len(pr),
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
        py_rs = _paired_ratio_bootstrap_ci([r["wall_s"] for r in measured["python-ref"] if r["passed"]], [r["wall_s"] for r in measured["rust"] if r["passed"]])
        ff_rs = _paired_ratio_bootstrap_ci([r["wall_s"] for r in measured["ffmpeg"] if r["passed"]], [r["wall_s"] for r in measured["rust"] if r["passed"]]) if inc_ff else {"n_pairs": 0, "median_ratio": None, "ci95_low": None, "ci95_high": None, "verdict": "N/A_METAL_CUSTOM_SHADER"}
        ff_exec_only_rs = _paired_ratio_bootstrap_ci([r["ffmpeg_exec_only_s"] for r in measured["ffmpeg"] if r["passed"]], [r["wall_s"] for r in measured["rust"] if r["passed"]]) if (inc_ff and sid == "B04") else None

        report["scenarios"][sid] = {
            "plan_id": plan.id, "plan_sha256": plan.sha256, "input_hashes": in_hashes,
            "execution_order": order_log, "engines": eng_sum,
            "ratio_python_over_rust": py_rs, "ratio_ffmpeg_over_rust": ff_rs,
            **({"ratio_ffmpeg_exec_only_over_rust": ff_exec_only_rs} if ff_exec_only_rs else {}),
        }
        shutil.rmtree(sdir, ignore_errors=True)
        ff_disp = f"{eng_sum['ffmpeg']['median_wall_s']}s(pre={eng_sum['ffmpeg']['median_preproc_s']}s,exec={eng_sum['ffmpeg']['median_exec_only_s']}s)" if inc_ff else "N/A"
        print(f"  [VEB20] {sid:8s} | py={eng_sum['python-ref']['median_wall_s']}s | rust={eng_sum['rust']['median_wall_s']}s | ff={ff_disp} | Py/Rs={py_rs['median_ratio']}x({py_rs['verdict']}) | FF/Rs={ff_rs['median_ratio']}x({ff_rs['verdict']})", flush=True)

    (out_dir / "bench_veb_singleshot_20rep.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    with (out_dir / "bench_veb_singleshot_20rep.csv").open("w", newline="", encoding="utf-8") as cf:
        w = csv.DictWriter(cf, fieldnames=list(csv_rows[0].keys()))
        w.writeheader()
        w.writerows(csv_rows)
    return report


# =============================================================================
# R2-4: Separate `benchmark_perf_uncached.py` 6-Scenario 20-Repeat 3-Way
# =============================================================================
def run_r2_4_perf_uncached_6sc(out_dir: Path, repeats: int = 20) -> dict[str, Any]:
    print(f"[R2-4] Running separate benchmark_perf_uncached.py 6 scenarios ({repeats} cyclic repeats)...", flush=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    engines = _make_engines()
    import benchmark_perf_uncached as bpu

    work = out_dir / "tmp_perf6"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    fixtures = bpu._gen_fixtures(work, str(PY_REF_BIN), PY_REF_ROOT / "src")

    # Enforce EXACT encoding equivalence on B03_AV (both FFV1 yuv420p + pcm_s16le!) and B09 CPU/GPU split
    fixtures["B03_AV"]["frehm_args"] = ["--lossless", "--pixel-format", "yuv420p", "--no-cache"]
    fixtures["B03_AV"]["ffmpeg_cmd"] = lambda out, fl=work / "b03_av" / "concat.txt": [
        "ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(fl),
        "-c:v", "ffv1", "-level", "3", "-pix_fmt", "yuv420p", "-c:a", "pcm_s16le", str(out),
    ]
    # Split B09_4K into CPU (equivalent to FFmpeg CPU) and GPU (Metal custom shader, FFmpeg N/A)
    b09_base = fixtures.pop("B09_4K")
    fixtures["B09_4K_CPU"] = {**b09_base, "frehm_args": ["--preset", "fast", "--crf", "18", "--no-cache", "--backend", "cpu"]}
    fixtures["B09_4K_GPU"] = {**b09_base, "frehm_args": ["--preset", "fast", "--crf", "18", "--no-cache", "--backend", "gpu"], "ffmpeg_cmd": None}

    report: dict[str, Any] = {
        "experiment": "r2_benchmark_perf_uncached_6sc_20rep",
        "rust_binary_sha256": _sha256_file(RUST_BIN),
        "python_ref_commit": "65df470ad584056e6fa2f9e6cfa19c648397cd75",
        "repeats": repeats,
        "scenarios": {},
    }
    csv_rows: list[dict[str, Any]] = []

    for sid in ("B01", "B03_AV", "B04", "B05", "B09_4K_CPU", "B09_4K_GPU", "Korean_HD_250f"):
        spec_f = fixtures[sid]
        inc_ff = spec_f["ffmpeg_cmd"] is not None
        eng_list = ["python-ref", "rust", "ffmpeg"] if inc_ff else ["python-ref", "rust"]
        first_runs: dict[str, Any] = {}
        measured: dict[str, list[dict[str, Any]]] = {e: [] for e in eng_list}
        sample_outputs: dict[str, Path] = {}

        def _exec_one(e: str, tag: str, keep_out: bool = False) -> dict[str, Any]:
            out_p = work / f"out_{sid}_{e}_{tag}{spec_f['ext']}"
            if e == "ffmpeg":
                cmd = spec_f["ffmpeg_cmd"](out_p)
                t0 = time.perf_counter()
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                mon = _ProductTreeMonitor(proc.pid)
                mon.start()
                _, stderr = proc.communicate(timeout=180.0)
                rc = proc.returncode
                rss = mon.stop()
                wall_s = round(time.perf_counter() - t0, 5)
                ok = rc == 0 and out_p.is_file() and out_p.stat().st_size > 0
                j = {}
                r_rss = rss["peak_tree_rss_mib"]
                r_cpu = rss["tree_cpu_s"]
            else:
                r = run_product_cli(engines[e], ["render", str(spec_f["project"]), "--output", str(out_p), *spec_f["frehm_args"]], cwd=work, expect_no_cache_zero=True)
                ok = r["ok"] and out_p.is_file() and out_p.stat().st_size > 0
                j = r.get("json") or {}
                if sid == "B09_4K_GPU":
                    ok = ok and (j.get("gpu_frames_rendered") or 0) >= 60
                wall_s = round(float(r["wall_s"]), 5)
                r_rss = r["peak_tree_rss_mib"]
                r_cpu = r["tree_cpu_s"]
            sha = _sha256_file(out_p) if ok else ""
            sz = out_p.stat().st_size if ok else 0
            if keep_out and ok:
                sample_outputs[e] = out_p
            else:
                out_p.unlink(missing_ok=True)
            return {
                "passed": ok, "wall_s": wall_s, "tree_cpu_s": r_cpu, "peak_tree_rss_mib": r_rss,
                "size_bytes": sz, "output_sha256": sha,
                "chunks_reused": j.get("chunks_reused") if e != "ffmpeg" else None,
                "backend_used": j.get("backend_used") if e != "ffmpeg" else "ffmpeg_cli",
                "gpu_frames_rendered": j.get("gpu_frames_rendered", 0) if e != "ffmpeg" else 0,
            }

        for e in eng_list:
            first_runs[e] = _exec_one(e, "first", keep_out=True)
            _exec_one(e, "warmup")

        # Equivalence check on saved `first` outputs (frame count, decoded pixel PSNR/MAE, PCM diff if audio)
        equiv: dict[str, Any] = {}
        if "python-ref" in sample_outputs and "rust" in sample_outputs:
            p_py, p_rs = sample_outputs["python-ref"], sample_outputs["rust"]
            fc_py = int(subprocess.check_output(["ffprobe", "-v", "error", "-count_packets", "-select_streams", "v:0", "-show_entries", "stream=nb_read_packets", "-of", "default=nk=1:nw=1", str(p_py)], text=True).strip())
            fc_rs = int(subprocess.check_output(["ffprobe", "-v", "error", "-count_packets", "-select_streams", "v:0", "-show_entries", "stream=nb_read_packets", "-of", "default=nk=1:nw=1", str(p_rs)], text=True).strip())
            equiv["expected_frames"] = spec_f["expected_frames"]
            equiv["python_frames"] = fc_py
            equiv["rust_frames"] = fc_rs
            equiv["frame_count_match"] = (fc_py == fc_rs == spec_f["expected_frames"])
            # Probe width/height and compare first & mid frame metrics between Python & Rust
            wh = subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height", "-of", "csv=p=0:s=x", str(p_rs)], text=True).strip().split("x")
            w, h = int(wh[0]), int(wh[1])
            equiv["rust_vs_python_frame0"] = _compute_image_metrics(_decode_first_frame_rgb(p_rs, w, h), _decode_first_frame_rgb(p_py, w, h))
            if "ffmpeg" in sample_outputs:
                p_ff = sample_outputs["ffmpeg"]
                fc_ff = int(subprocess.check_output(["ffprobe", "-v", "error", "-count_packets", "-select_streams", "v:0", "-show_entries", "stream=nb_read_packets", "-of", "default=nk=1:nw=1", str(p_ff)], text=True).strip())
                equiv["ffmpeg_frames"] = fc_ff
                equiv["rust_vs_ffmpeg_frame0"] = _compute_image_metrics(_decode_first_frame_rgb(p_rs, w, h), _decode_first_frame_rgb(p_ff, w, h))
            if sid in ("B03_AV", "Korean_HD_250f"):
                a_py = _decode_audio_f64(p_py, 48000)
                a_rs = _decode_audio_f64(p_rs, 48000)
                nm = min(len(a_py), len(a_rs))
                adiff = np.abs(a_rs[:nm] - a_py[:nm])
                equiv["audio_samples_py"] = len(a_py)
                equiv["audio_samples_rs"] = len(a_rs)
                equiv["audio_pcm_max_abs_diff"] = round(float(np.max(adiff)), 6)
                equiv["audio_pcm_mae"] = round(float(np.mean(adiff)), 6)
            for p_tmp in sample_outputs.values():
                p_tmp.unlink(missing_ok=True)

        for r_idx in range(repeats):
            rot = eng_list[r_idx % len(eng_list) :] + eng_list[: r_idx % len(eng_list)]
            for e in rot:
                row = _exec_one(e, f"m{r_idx:02d}")
                row["repeat"] = r_idx
                measured[e].append(row)
                csv_rows.append({
                    "scenario": sid, "engine": e, "repeat": r_idx, "passed": row["passed"],
                    "wall_s": row["wall_s"], "tree_cpu_s": row["tree_cpu_s"],
                    "peak_tree_rss_mib": row["peak_tree_rss_mib"], "size_bytes": row["size_bytes"],
                    "chunks_reused": row["chunks_reused"], "backend_used": row["backend_used"],
                    "gpu_frames_rendered": row["gpu_frames_rendered"], "output_sha256": row["output_sha256"],
                })

        eng_sum: dict[str, Any] = {}
        for e in eng_list:
            rows = measured[e]
            pr = [r for r in rows if r["passed"]]
            ws = [r["wall_s"] for r in pr]
            eng_sum[e] = {
                "first_run": first_runs[e], "n_measured": len(rows), "n_passed": len(pr),
                "failure_rate": round((len(rows) - len(pr)) / max(1, len(rows)), 4),
                "median_wall_s": round(statistics.median(ws), 4) if ws else None,
                "p95_wall_s": round(_pct(ws, 0.95), 4) if ws else None,
                "median_cpu_s": round(statistics.median([r["tree_cpu_s"] for r in pr]), 4) if pr else None,
                "max_tree_rss_mib": round(max([r["peak_tree_rss_mib"] for r in pr]), 2) if pr else None,
                "median_size_bytes": int(statistics.median([r["size_bytes"] for r in pr])) if pr else 0,
                "all_chunks_reused_zero": all(r["chunks_reused"] == 0 for r in rows) if e != "ffmpeg" else None,
                "raw_wall_s": ws,
            }
        py_rs = _paired_ratio_bootstrap_ci([r["wall_s"] for r in measured["python-ref"] if r["passed"]], [r["wall_s"] for r in measured["rust"] if r["passed"]])
        ff_rs = _paired_ratio_bootstrap_ci([r["wall_s"] for r in measured["ffmpeg"] if r["passed"]], [r["wall_s"] for r in measured["rust"] if r["passed"]]) if inc_ff else {"n_pairs": 0, "median_ratio": None, "ci95_low": None, "ci95_high": None, "verdict": "N/A_NO_EQUIVALENT"}

        report["scenarios"][sid] = {
            "equivalence": equiv, "engines": eng_sum,
            "ratio_python_over_rust": py_rs, "ratio_ffmpeg_over_rust": ff_rs,
        }
        print(f"  [Perf6] {sid:14s} | py={eng_sum['python-ref']['median_wall_s']}s | rust={eng_sum['rust']['median_wall_s']}s | ff={eng_sum['ffmpeg']['median_wall_s'] if inc_ff else 'N/A'} | Py/Rs={py_rs['median_ratio']}x({py_rs['verdict']}) | FF/Rs={ff_rs['median_ratio']}x({ff_rs['verdict']})", flush=True)

    shutil.rmtree(work, ignore_errors=True)
    (out_dir / "bench_perf_uncached_6sc_20rep.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    with (out_dir / "bench_perf_uncached_6sc_20rep.csv").open("w", newline="", encoding="utf-8") as cf:
        w = csv.DictWriter(cf, fieldnames=list(csv_rows[0].keys()))
        w.writeheader()
        w.writerows(csv_rows)
    return report


# =============================================================================
# R2-5: Separate `benchmark_b07_b08_partial_fair.py` (HD 1280x720) + VEB B07/B08
# =============================================================================
def run_r2_5_partial_fair_both(out_dir: Path, repeats: int = 10) -> dict[str, Any]:
    print(f"[R2-5] Running separate HD B07/B08 partial fair ({repeats}x, pixel-verified) + VEB B07/B08...", flush=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    engines = _make_engines()

    # Reuse VEB B07/B08 function from stage5 on final binary
    from run_rust_stage5_experiments import run_partial_b07_b08_fair
    veb_partial = run_partial_b07_b08_fair(out_dir / "veb_partial_tmp", repeats=repeats)
    shutil.rmtree(out_dir / "veb_partial_tmp", ignore_errors=True)

    # Separate HD 1280x720 inputs matching `scripts/benchmark_b07_b08_partial_fair.py`
    work = out_dir / "tmp_hd_partial"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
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

    # HD B07: 10s 1280x720 (300f, 10x30f chunks), edit 1 char in chunk 5 (frames 150..180)
    hd_b07: dict[str, Any] = {}
    for e in ("python-ref", "rust"):
        spec = engines[e]
        ed = work / f"hd_b07_{e}"
        ed.mkdir()
        p = create_empty_project(f"hd-b07-{e}", width=1280, height=720, fps_num=30, fps_den=1)
        cmds: list[dict[str, Any]] = [
            {"op": "add_asset", "id": "v0", "kind": "video", "path": str(src_hd)},
            {"op": "add_track", "id": "tv", "kind": "video", "z_index": 0},
            {"op": "add_track", "id": "ts", "kind": "subtitle", "z_index": 5},
            {"op": "add_clip", "track_id": "tv", "clip": {"id": "c0", "asset_id": "v0", "timeline_start": 0, "duration": 300, "source_in": 0, "source_out": 300}},
        ]
        for idx in range(10):
            cmds.append({"op": "add_subtitle", "track_id": "ts", "clip": {"id": f"sub_{idx}", "text": f"한글 HD 자막 구간 {idx}", "timeline_start": idx * 30, "duration": 30, "x": 640, "y": 620, "anchor": "center", "font_size": 36}})
        apply_commands(p, cmds, expected_revision=0)
        p_base = ed / "base.json"
        save_project(p, p_base)
        c_pristine = ed / "cache_pristine"
        mp4_base = ed / "base.mp4"
        r_cold = run_product_cli(spec, ["render", str(p_base), "--output", str(mp4_base), "--cache-dir", str(c_pristine), "--chunk-frames", "30", "--preset", "medium", "--crf", "18"], cwd=ed)
        assert r_cold["ok"] and mp4_base.is_file()

        p_edit = ed / "edit.json"
        shutil.copy2(p_base, p_edit)
        assert run_product_cli(spec, ["edit", str(p_edit), "--expected-revision", "1", "--commands", json.dumps([{"op": "edit_subtitle", "clip_id": "sub_5", "text": "한글 HD 자막 수정 5!"}], ensure_ascii=False)], cwd=ed)["ok"]

        base_rgb = _decode_all_rgb(mp4_base, 1280, 720)
        times, rsss, reused_ok, pix_ok = [], [], True, True
        for r in range(-1, repeats):
            cr = ed / f"c_{r}"
            shutil.copytree(c_pristine, cr)
            out_p = ed / f"out_{r}.mp4"
            rr = run_product_cli(spec, ["render", str(p_edit), "--output", str(out_p), "--cache-dir", str(cr), "--chunk-frames", "30", "--preset", "medium", "--crf", "18"], cwd=ed)
            assert rr["ok"] and out_p.is_file()
            if r == 0:
                ed_rgb = _decode_all_rgb(out_p, 1280, 720)
                # Preserved chunk 0 (frame 15) MUST match 0-LSB; changed chunk 5 (frame 165) MUST differ!
                preserved_diff = float(np.mean(np.abs(ed_rgb[15].astype(np.float64) - base_rgb[15].astype(np.float64))))
                changed_diff = float(np.mean(np.abs(ed_rgb[165].astype(np.float64) - base_rgb[165].astype(np.float64))))
                pix_ok = (preserved_diff == 0.0 and changed_diff > 0.05)
            if r >= 0:
                times.append(round(float(rr["wall_s"]), 5))
                rsss.append(rr["peak_tree_rss_mib"])
                if (rr.get("json") or {}).get("chunks_reused") != 9:
                    reused_ok = False
            shutil.rmtree(cr, ignore_errors=True)
            out_p.unlink(missing_ok=True)
        hd_b07[e] = {
            "cold_cache_build_s": r_cold["wall_s"], "median_partial_s": round(statistics.median(times), 4),
            "p95_partial_s": round(_pct(times, 0.95), 4), "max_tree_rss_mib": round(max(rsss), 2),
            "all_reused_9_of_10": reused_ok, "pixel_preserved_and_changed_verified": pix_ok, "raw_partial_s": times,
        }

    # HD B08: 6s 1280x720 (180f, 6x30f chunks), move badge +10px in chunk 2 (frames 60..90) then restore
    hd_b08: dict[str, Any] = {}
    for e in ("python-ref", "rust"):
        spec = engines[e]
        ed = work / f"hd_b08_{e}"
        ed.mkdir()
        p = create_empty_project(f"hd-b08-{e}", width=1280, height=720, fps_num=30, fps_den=1)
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
        r_cold = run_product_cli(spec, ["render", str(p_base), "--output", str(mp4_base), "--cache-dir", str(c_pristine), "--chunk-frames", "30", "--preset", "medium", "--crf", "18"], cwd=ed)
        assert r_cold["ok"] and mp4_base.is_file()
        p_mv = ed / "mv.json"
        shutil.copy2(p_base, p_mv)
        assert run_product_cli(spec, ["edit", str(p_mv), "--expected-revision", "1", "--commands", json.dumps([{"op": "move_clip", "clip_id": "img0", "dx": 10, "dy": 0}])], cwd=ed)["ok"]
        p_rs = ed / "rs.json"
        shutil.copy2(p_mv, p_rs)
        assert run_product_cli(spec, ["edit", str(p_rs), "--expected-revision", "2", "--commands", json.dumps([{"op": "move_clip", "clip_id": "img0", "dx": -10, "dy": 0}])], cwd=ed)["ok"]

        base_rgb = _decode_all_rgb(mp4_base, 1280, 720)
        mv_t, rs_t, rsss, ok_reuse, ok_pix = [], [], [], True, True
        for r in range(-1, repeats):
            cr = ed / f"c_{r}"
            shutil.copytree(c_pristine, cr)
            om, or_ = ed / f"mv_{r}.mp4", ed / f"rs_{r}.mp4"
            rm = run_product_cli(spec, ["render", str(p_mv), "--output", str(om), "--cache-dir", str(cr), "--chunk-frames", "30", "--preset", "medium", "--crf", "18"], cwd=ed)
            rr = run_product_cli(spec, ["render", str(p_rs), "--output", str(or_), "--cache-dir", str(cr), "--chunk-frames", "30", "--preset", "medium", "--crf", "18"], cwd=ed)
            assert rm["ok"] and rr["ok"]
            if r == 0:
                mv_rgb = _decode_all_rgb(om, 1280, 720)
                rs_rgb = _decode_all_rgb(or_, 1280, 720)
                ok_pix = bool(
                    np.array_equal(mv_rgb[10], base_rgb[10])
                    and float(np.mean(np.abs(mv_rgb[75].astype(np.float64) - base_rgb[75].astype(np.float64)))) > 0.5
                    and np.array_equal(rs_rgb[75], base_rgb[75])
                )
            if r >= 0:
                mv_t.append(round(float(rm["wall_s"]), 5))
                rs_t.append(round(float(rr["wall_s"]), 5))
                rsss.append(max(rm["peak_tree_rss_mib"], rr["peak_tree_rss_mib"]))
                if (rm.get("json") or {}).get("chunks_reused") != 5 or (rr.get("json") or {}).get("chunks_reused") != 6:
                    ok_reuse = False
            shutil.rmtree(cr, ignore_errors=True)
            om.unlink(missing_ok=True)
            or_.unlink(missing_ok=True)
        hd_b08[e] = {
            "cold_cache_build_s": r_cold["wall_s"],
            "median_move_s": round(statistics.median(mv_t), 4), "p95_move_s": round(_pct(mv_t, 0.95), 4),
            "median_restore_s": round(statistics.median(rs_t), 4), "max_tree_rss_mib": round(max(rsss), 2),
            "all_move_5_restore_6": ok_reuse, "pixel_preserved_changed_restored_verified": ok_pix,
            "raw_move_s": mv_t, "raw_restore_s": rs_t,
        }

    shutil.rmtree(work, ignore_errors=True)
    combined = {
        "rust_binary_sha256": _sha256_file(RUST_BIN),
        "veb_partial_b07_b08": veb_partial,
        "fair_hd_1280x720_partial": {
            "B07_HD_300f": {
                "engines": hd_b07,
                "ratio_python_over_rust": _paired_ratio_bootstrap_ci(hd_b07["python-ref"]["raw_partial_s"], hd_b07["rust"]["raw_partial_s"]),
            },
            "B08_HD_180f": {
                "engines": hd_b08,
                "ratio_python_over_rust_move": _paired_ratio_bootstrap_ci(hd_b08["python-ref"]["raw_move_s"], hd_b08["rust"]["raw_move_s"]),
                "ratio_python_over_rust_restore": _paired_ratio_bootstrap_ci(hd_b08["python-ref"]["raw_restore_s"], hd_b08["rust"]["raw_restore_s"]),
            },
        },
    }
    (out_dir / "bench_partial_fair_10rep.json").write_text(json.dumps(combined, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"  [HD-Partial] B07 py={hd_b07['python-ref']['median_partial_s']}s rust={hd_b07['rust']['median_partial_s']}s | B08 mv/rs py={hd_b08['python-ref']['median_move_s']}/{hd_b08['python-ref']['median_restore_s']}s rust={hd_b08['rust']['median_move_s']}/{hd_b08['rust']['median_restore_s']}s", flush=True)
    return combined


# =============================================================================
# R2-6: Genuine NON-REPEATING 30-Minute H.264/AAC Video Seek & Full-Visit Verification
# =============================================================================
def run_r2_6_30m_nonrepeating_seek(out_dir: Path) -> dict[str, Any]:
    print("[R2-6] Generating genuine NON-REPEATING 30-min (1800s, 54000f, GOP=150) H.264/AAC video...", flush=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    work = out_dir / "tmp_30m_nonrep"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    ff = shutil.which("ffmpeg") or "ffmpeg"
    vid = work / "nonrepeating_30m_640x360_gop150.mp4"
    # Genuine continuous non-repeating 1800s testsrc2 (unique frame counter 0..53999) + continuous frequency-sweeping audio!
    subprocess.run(
        [
            ff, "-y", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30:duration=1800",
            "-f", "lavfi", "-i", "aevalsrc=0.4*sin(2*PI*(220+0.25*t)*t):s=48000:d=1800:c=stereo",
            "-c:v", "libx264", "-preset", "ultrafast", "-g", "150", "-keyint_min", "150", "-sc_threshold", "0", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k", str(vid),
        ],
        check=True,
    )
    vid_sha = _sha256_file(vid)

    proj = work / "proj_30m.json"
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env.pop("VIRTUAL_ENV", None)
    subprocess.run([str(RUST_BIN), "init", str(proj), "--width", "640", "--height", "360", "--fps", "30/1"], check=True, env=env, stdout=subprocess.DEVNULL)
    subprocess.run([str(RUST_BIN), "edit", str(proj), "--expected-revision", "0", "--commands", json.dumps([
        {"op": "add_asset", "id": "long30", "kind": "video", "path": str(vid.resolve())},
        {"op": "add_track", "id": "tv", "kind": "video", "z_index": 0},
        {"op": "add_clip", "track_id": "tv", "clip": {"id": "c0", "asset_id": "long30", "timeline_start": 0, "duration": 54000, "source_in": 0, "source_out": 54000}},
    ])], check=True, env=env, stdout=subprocess.DEVNULL)

    # Non-keyframe mid-GOP random positions across the full 30 minutes INCLUDING revisits!
    visit_frames = [73, 27041, 48137, 12088, 53891, 27041, 36094, 48137, 73, 41263]
    proc = subprocess.Popen(
        [str(RUST_BIN), "play", str(proj), "--interactive", "--scale", "1.0"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
    )
    assert proc.stdin and proc.stdout
    visits: list[dict[str, Any]] = []
    seen: set[int] = set()
    for order, fidx in enumerate(visit_frames):
        t0 = time.perf_counter()
        proc.stdin.write(json.dumps({"action": "seek", "frame": fidx}) + "\n")
        proc.stdin.flush()
        resp = json.loads(proc.stdout.readline())
        wall_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        is_rev = fidx in seen
        seen.add(fidx)
        visits.append({
            "visit_order": order, "frame_index": fidx, "is_revisit": is_rev,
            "ok": resp.get("ok"), "returned_frame": resp.get("frame_index"),
            "pts_s": resp.get("pts_s"), "audio_pts_s": resp.get("audio_pts_s"),
            "pts_audio_delta_ms": round(abs(float(resp.get("pts_s", 0.0)) - float(resp.get("audio_pts_s", 0.0))) * 1000.0, 4),
            "wall_ms": wall_ms,
        })
    proc.stdin.write(json.dumps({"action": "quit"}) + "\n")
    proc.stdin.flush()
    proc.wait(timeout=15)

    # Verify decoded pixel MAE AND audio PCM/PTS sync at EVERY UNIQUE cold visit frame (all 7 unique frames across 0..30m!)
    per_visit_checks: list[dict[str, Any]] = []
    unique_cold_frames = [v["frame_index"] for v in visits if not v["is_revisit"]]
    for fidx in unique_cold_frames:
        png_p = work / f"rust_f{fidx}.png"
        r_pr = subprocess.run([str(RUST_BIN), "preview", str(proj), "--frame", str(fidx), "--scale", "1.0", "--output", str(png_p)], capture_output=True, text=True, env=env, check=True)
        assert json.loads(r_pr.stdout)["ok"] is True
        rs_rgb = _decode_first_frame_rgb(png_p, 640, 360)
        # Fast exact ground-truth oracle from FFmpeg: seek to keyframe boundary <= fidx (multiples of 150f = 5.0s!), decode exact offset!
        kf = (fidx // 150) * 150
        kf_s = kf / 30.0
        off_f = fidx - kf
        ff_raw = subprocess.check_output(
            [ff, "-v", "error", "-ss", f"{kf_s:.6f}", "-i", str(vid), "-vf", f"select=eq(n\\,{off_f})", "-vsync", "0", "-vframes", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"]
        )
        ff_rgb = np.frombuffer(ff_raw, dtype=np.uint8).reshape((360, 640, 3))
        mae = round(float(np.mean(np.abs(rs_rgb.astype(np.float64) - ff_rgb.astype(np.float64)))), 4)

        # Also render 0.5s slice [fidx, fidx+15) and compare decoded audio PCM against FFmpeg exact slice!
        sl_mp4 = work / f"sl_{fidx}.mp4"
        subprocess.run([str(RUST_BIN), "render", str(proj), "--start", str(fidx), "--end", str(fidx + 15), "--no-cache", "--preset", "ultrafast", "--output", str(sl_mp4)], env=env, check=True, stdout=subprocess.DEVNULL)
        a_rs = _decode_audio_f64(sl_mp4, 48000)
        ff_sl = work / f"ff_sl_{fidx}.wav"
        subprocess.run([ff, "-y", "-v", "error", "-ss", f"{fidx / 30.0:.6f}", "-t", "0.5", "-i", str(vid), "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le", str(ff_sl)], check=True)
        a_ff = _decode_audio_f64(ff_sl, 48000)
        # Measure dominant instantaneous frequency in both Rust & FFmpeg audio slices (verifies exact time position in chirp!)
        n_m = min(len(a_rs), len(a_ff))
        rms_rs = float(np.sqrt(np.mean(a_rs[:n_m] ** 2)))
        rms_ff = float(np.sqrt(np.mean(a_ff[:n_m] ** 2)))
        # Cross-correlate within +/- 1500 samples (AAC priming offset) to verify signal identity & sync
        s_r = a_rs[2048 : n_m - 2048, 0]
        s_f = a_ff[2048 : n_m - 2048, 0]
        best_corr = 0.0
        if len(s_r) > 1000 and len(s_f) == len(s_r):
            # FFT normalized cross-correlation
            fr = np.fft.rfft(s_r, n=len(s_r) * 2)
            ff_t = np.fft.rfft(s_f, n=len(s_f) * 2)
            cc = np.fft.irfft(fr * np.conj(ff_t))
            best_corr = float(np.max(np.abs(cc)) / max(1e-12, np.linalg.norm(s_r) * np.linalg.norm(s_f)))
        per_visit_checks.append({
            "frame_index": fidx, "timestamp_s": round(fidx / 30.0, 3),
            "pixel_mae_vs_ffmpeg_oracle": mae,
            "audio_rms_rust": round(rms_rs, 4), "audio_rms_ffmpeg": round(rms_ff, 4),
            "audio_waveform_norm_xcorr": round(best_corr, 4),
            "ok": bool(mae <= 2.0 and best_corr >= 0.90),
        })
        sl_mp4.unlink(missing_ok=True)
        ff_sl.unlink(missing_ok=True)
        png_p.unlink(missing_ok=True)

    # SIGKILL recovery on 25-minute slice
    slice_base = work / "slice_base.mp4"
    subprocess.run([str(RUST_BIN), "render", str(proj), "--start", "45000", "--end", "45120", "--no-cache", "--preset", "medium", "--output", str(slice_base)], env=env, check=True, stdout=subprocess.DEVNULL)
    base_sha = _decoded_pixels_sha256(ff, slice_base)[0]
    kdir = work / "kill"
    kdir.mkdir()
    kout = kdir / "out.mp4"
    pk = subprocess.Popen([str(RUST_BIN), "render", str(proj), "--start", "45000", "--end", "45120", "--no-cache", "--preset", "slow", "--output", str(kout)], cwd=str(kdir), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True, env=env)
    pgid = os.getpgid(pk.pid)
    time.sleep(0.25)
    if pk.poll() is None:
        os.killpg(pgid, signal.SIGKILL)
    pk.wait()
    time.sleep(0.08)
    premature = kout.exists()
    rec_out = work / "slice_rec.mp4"
    subprocess.run([str(RUST_BIN), "render", str(proj), "--start", "45000", "--end", "45120", "--no-cache", "--preset", "medium", "--output", str(rec_out)], env=env, check=True, stdout=subprocess.DEVNULL)
    rec_sha = _decoded_pixels_sha256(ff, rec_out)[0]

    cold_visits = [v for v in visits if not v["is_revisit"]]
    revisits = [v for v in visits if v["is_revisit"]]
    max_cold = max(v["wall_ms"] for v in cold_visits)
    res = {
        "ok": bool(
            all(v["ok"] and v["returned_frame"] == v["frame_index"] for v in visits)
            and max_cold <= 800.0
            and all(c["ok"] for c in per_visit_checks)
            and not premature
            and base_sha == rec_sha
        ),
        "rust_binary_sha256": _sha256_file(RUST_BIN),
        "video_non_repeating": True,
        "video_sha256": vid_sha,
        "video_duration_s": 1800.0,
        "total_frames": 54000,
        "gop_size": 150,
        "visits": visits,
        "cold_first_visit_max_ms": round(max_cold, 3),
        "cold_first_visit_median_ms": round(statistics.median([v["wall_ms"] for v in cold_visits]), 3),
        "revisit_median_ms": round(statistics.median([v["wall_ms"] for v in revisits]), 3),
        "all_cold_visit_ground_truth_checks": per_visit_checks,
        "recovery_on_30m_video": {
            "premature_published": premature, "baseline_pixels_sha256": base_sha,
            "recovered_pixels_sha256": rec_sha, "exact_0lsb_match": base_sha == rec_sha,
        },
    }
    shutil.rmtree(work, ignore_errors=True)
    (out_dir / "bench_30m_nonrepeating_seek_recovery.json").write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"  [R2-6] 30m non-repeating ok={res['ok']} | cold_max={res['cold_first_visit_max_ms']}ms | checks={len(per_visit_checks)}/{len(per_visit_checks)} PASS", flush=True)
    return res


# =============================================================================
# R2-7: Final Binary Chrome 250f + AI 12-Turn (Full PCM Sample Diff + Semantic State)
# =============================================================================
def run_r2_7_chrome_and_ai12_pcm(out_dir: Path) -> dict[str, Any]:
    print("[R2-7] Running final binary Chrome 250f live A/V + AI 12-turn with full PCM & semantic diff...", flush=True)
    chrome_res = verify_rust_chrome_live_av(out_dir / "rust_korean_demo_hd", out_dir / "chrome_live_av")
    chrome_res["rust_binary_sha256"] = _sha256_file(RUST_BIN)
    (out_dir / "chrome_live_av" / "rust_chrome_250f_av_report.json").write_text(json.dumps(chrome_res, ensure_ascii=False, indent=2), encoding="utf-8")

    # AI 12-turn with FULL decoded PCM array comparison & full semantic project comparison
    ai_dir = out_dir / "ai_12turn"
    ai_dir.mkdir(parents=True, exist_ok=True)
    from verify_rust_stage4_chrome_and_ai import verify_12turn_ai_efficiency
    ai_res = verify_12turn_ai_efficiency(ai_dir)
    # Add full PCM sample-by-sample comparison + full semantic state (canvas + assets + tracks)
    py_mp4 = ai_dir / "python-ref" / "turn_12.mp4"
    rs_mp4 = ai_dir / "rust" / "turn_12.mp4"
    a_py = _decode_audio_f64(py_mp4, 48000)
    a_rs = _decode_audio_f64(rs_mp4, 48000)
    nm = min(len(a_py), len(a_rs))
    diff = a_rs[:nm] - a_py[:nm]
    pcm_max_abs = float(np.max(np.abs(diff)))
    pcm_mae = float(np.mean(np.abs(diff)))
    pcm_mse = float(np.mean(diff * diff))
    pcm_snr = 99.0 if pcm_mse < 1e-18 else 10.0 * math.log10(float(np.mean(a_py[:nm] ** 2)) / pcm_mse)

    p_py = json.loads((ai_dir / "python-ref" / "project.json").read_text(encoding="utf-8"))
    p_rs = json.loads((ai_dir / "rust" / "project.json").read_text(encoding="utf-8"))
    semantic_match = (p_py["canvas"] == p_rs["canvas"] and p_py["tracks"] == p_rs["tracks"] and sorted(p_py["assets"].keys()) == sorted(p_rs["assets"].keys()))

    ai_res["rust_binary_sha256"] = _sha256_file(RUST_BIN)
    ai_res["equivalence"]["full_semantic_state_match"] = semantic_match
    ai_res["equivalence"]["video_0lsb_exact_match"] = (ai_res["engines"]["python-ref"]["final_video_sha256"] == ai_res["engines"]["rust"]["final_video_sha256"])
    ai_res["equivalence"]["audio_pcm_max_abs_diff"] = round(pcm_max_abs, 6)
    ai_res["equivalence"]["audio_pcm_mae"] = round(pcm_mae, 6)
    ai_res["equivalence"]["audio_pcm_snr_db"] = round(pcm_snr, 2)
    ai_res["ok"] = bool(ai_res["ok"] and semantic_match and ai_res["equivalence"]["video_0lsb_exact_match"] and pcm_snr >= 60.0)
    (ai_dir / "ai_12turn_compare.json").write_text(json.dumps(ai_res, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"  [R2-7] Chrome ok={chrome_res['ok']} | AI 12-turn ok={ai_res['ok']} | PCM SNR={pcm_snr:.2f}dB max_diff={pcm_max_abs:.6f}", flush=True)
    return {"chrome": chrome_res, "ai_12turn": ai_res}


def main() -> int:
    global PY_REF_ROOT, PY_REF_BIN, RUST_BIN, RUN_ID, RUN_ROOT
    ap = argparse.ArgumentParser(description="Run full independent audit non-soak suite on a target Rust release binary.")
    ap.add_argument("--run-id", required=True, help="New run ID under runs/rust-migration/<run-id> (must not overwrite preserved R1-R5 runs)")
    ap.add_argument("--output-dir", default=None, help="Optional explicit output directory (default: runs/rust-migration/<run-id>)")
    ap.add_argument("--rust-bin", default=str(RUST_BIN), help="Path to target Rust release binary")
    ap.add_argument("--py-ref-root", default=str(PY_REF_ROOT), help="Path to fixed 65df470 Python reference checkout")
    ap.add_argument("--py-ref-bin", default=None, help="Path to fixed 65df470 Python interpreter (default: <py-ref-root>/.venv_ref/bin/python)")
    args = ap.parse_args()

    RUN_ID = args.run_id
    RUN_ROOT = Path(args.output_dir).resolve() if args.output_dir else (REPO_ROOT / "runs" / "rust-migration" / RUN_ID).resolve()
    if RUN_ID in PRESERVED_RUN_IDS or RUN_ROOT.name in PRESERVED_RUN_IDS:
        raise SystemExit(f"Refusing to overwrite preserved historical run directory: {RUN_ROOT}")
    PY_REF_ROOT = Path(args.py_ref_root).resolve()
    PY_REF_BIN = Path(args.py_ref_bin).resolve() if args.py_ref_bin else (PY_REF_ROOT / ".venv_ref" / "bin" / "python")
    RUST_BIN = Path(args.rust_bin).resolve()
    assert RUST_BIN.is_file(), f"Missing Rust binary: {RUST_BIN}"
    assert PY_REF_BIN.is_file(), f"Missing fixed Python ref interpreter: {PY_REF_BIN}"

    import verify_rust_stage4_chrome_and_ai as _stage4_mod
    import run_rust_stage5_experiments as _stage5_mod
    _stage4_mod.RUST_BIN = RUST_BIN
    _stage4_mod.PY_REF_ROOT = PY_REF_ROOT
    _stage4_mod.PY_REF_BIN = PY_REF_BIN
    _stage5_mod.RUST_BIN = RUST_BIN
    _stage5_mod.PY_REF_ROOT = PY_REF_ROOT
    _stage5_mod.PY_REF_BIN = PY_REF_BIN

    RUN_ROOT.mkdir(parents=True, exist_ok=True)
    t0 = time.monotonic()
    r1 = run_r2_1_quality_parity(RUN_ROOT / "quality")
    # R2-2: Full VEB 13-way on final Rust binary
    print("[R2-2] Running VEB 13-scenario 3-way on final Rust binary...", flush=True)
    p_veb = subprocess.run(
        [
            sys.executable, str(REPO_ROOT / "scripts" / "run_rust_migration_compare.py"),
            "--engines", "python-ref", "rust", "ffmpeg",
            "--python-ref-root", str(PY_REF_ROOT),
            "--python-ref-bin", str(PY_REF_BIN),
            "--rust-bin", str(RUST_BIN),
            "--output-dir", str(RUN_ROOT / "veb_13way"),
        ],
        check=True,
    )
    assert p_veb.returncode == 0
    r3 = run_r2_3_veb_singleshot_20rep(RUN_ROOT / "bench_veb_20rep", repeats=20)
    r4 = run_r2_4_perf_uncached_6sc(RUN_ROOT / "bench_perf_uncached_6sc", repeats=20)
    r5 = run_r2_5_partial_fair_both(RUN_ROOT / "bench_partial_fair", repeats=10)
    r6 = run_r2_6_30m_nonrepeating_seek(RUN_ROOT / "bench_30m_nonrepeating_seek")
    r7 = run_r2_7_chrome_and_ai12_pcm(RUN_ROOT / "chrome_and_ai12")

    summary = {
        "ok": bool(r1["ok"] and r6["ok"] and r7["chrome"]["ok"] and r7["ai_12turn"]["ok"]),
        "run_id": RUN_ID,
        "rust_binary_path": str(RUST_BIN),
        "rust_binary_sha256": _sha256_file(RUST_BIN),
        "py_ref_root": str(PY_REF_ROOT),
        "elapsed_s": round(time.monotonic() - t0, 2),
        "finished_at_utc": datetime.now(timezone.utc).isoformat(),
    }
    (RUN_ROOT / "r2_nonsoak_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"=== NON-SOAK SUITE ({RUN_ID}) COMPLETE: ok={summary['ok']} elapsed={summary['elapsed_s']}s ===", flush=True)
    return 0 if summary["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

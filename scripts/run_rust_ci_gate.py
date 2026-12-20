#!/usr/bin/env python3
"""Automated Rust Product CI Gate applying ALL CI v3 checks from `ci/perf_quality_baseline.json`
verbatim (zero threshold relaxation, zero personal /tmp paths, zero Python fallback inside Rust):
1. Static & linkage checks: `cargo fmt --check`, `cargo clippy -- -D warnings`, `otool -L`/`ldd`
   verifying zero python/numpy/veb/libfrehm_native/libfrehm_metal/libavfilter linkage.
2. Unit & CLI parity tests: `cargo test --workspace` + `pytest tests/integration/test_rust_*.py`
   targeting the exact release binary (`FREHM_RUST_BIN`).
3. Real HD 720p H.264/AAC paced 30fps live playback via Rust `frehm play` + compact `frehm query`.
4. Exact CI v3 objective quality probes rendered end-to-end through Rust `frehm render --lossless`:
   - 1080p -> 720p (1.5x) band-limited analytic pattern PSNR (>=45 dB) & SSIM (>=0.999)
   - 1080p -> 270p (4:1) zone-plate box-area PSNR (>=50 dB)
   - 44.1kHz -> 48kHz multitone (1+6+14kHz) Windowed-Sinc SNR (>=80 dB)
5. Long-GOP (B-frame, GOP=60, 20s) seek exactness & latency (<=800ms) via Rust CLI vs FFmpeg oracle.
6. Product-tree RSS measurement completeness (`soak_rss_omissions == 0`).
7. Unmodified VEB B05, B07 (9/10 reuse), B09 quality + latency + simultaneous tree RSS checks
   evaluated by the exact `evaluate_gate_metrics` from `scripts/run_ci_gate.py`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Any

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from frehm.agent_api import count_local_tokens  # noqa: E402
from frehm.media_io import PngImageIO, WavAudioIO  # noqa: E402
from run_ci_gate import DEFAULT_BASELINE, collect_ci_diagnostics, evaluate_gate_metrics  # noqa: E402
from run_rust_migration_compare import (  # noqa: E402
    EngineSpec,
    _eval_adapter_scenario,
    _eval_b07_3way,
    run_product_cli,
)
from veb.validators.b05 import validate_b05_output  # noqa: E402
from veb.validators.b09 import validate_b09_output  # noqa: E402

FORBIDDEN_LINKS = ("python", "numpy", "libfrehm_native", "libfrehm_metal", "libavfilter", "veb")


def _sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _rust_env() -> dict[str, str]:
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env.pop("VIRTUAL_ENV", None)
    return env


def _run_rust_static_and_linkage(rust_bin: Path, *, skip_cargo_checks: bool = False) -> tuple[bool, dict[str, Any]]:
    details: dict[str, Any] = {}
    ok = True
    if not skip_cargo_checks:
        r_fmt = subprocess.run(["cargo", "fmt", "--all", "--", "--check"], cwd=str(REPO_ROOT / "rust"), capture_output=True, text=True)
        r_clip = subprocess.run(["cargo", "clippy", "--workspace", "--all-targets", "--", "-D", "warnings"], cwd=str(REPO_ROOT / "rust"), capture_output=True, text=True)
        details["cargo_fmt_ok"] = r_fmt.returncode == 0
        details["cargo_clippy_ok"] = r_clip.returncode == 0
        ok = ok and details["cargo_fmt_ok"] and details["cargo_clippy_ok"]
        if not ok:
            details["stderr"] = (r_fmt.stderr + "\n" + r_clip.stderr)[-800:]

    ld_cmd = ["otool", "-L", str(rust_bin)] if platform.system() == "Darwin" else ["ldd", str(rust_bin)]
    r_ld = subprocess.run(ld_cmd, capture_output=True, text=True, check=True)
    hits = [tok for tok in FORBIDDEN_LINKS if tok in r_ld.stdout.lower()]
    details["linkage_cmd"] = ld_cmd[0]
    details["forbidden_linkage_hits"] = hits
    ok = ok and (len(hits) == 0)
    return ok, details


def _run_rust_unit_and_cli_tests(rust_bin: Path, *, skip_tests: bool = False, skip_cargo_checks: bool = False) -> tuple[bool, str]:
    if skip_tests:
        return True, "skipped_by_flag"
    ut_out = ""
    ut_ok = True
    if not skip_cargo_checks:
        r_ut = subprocess.run(["cargo", "test", "--workspace"], cwd=str(REPO_ROOT / "rust"), capture_output=True, text=True)
        ut_ok = r_ut.returncode == 0
        ut_out = r_ut.stdout[-600:]
    env = os.environ.copy()
    env["FREHM_RUST_BIN"] = str(rust_bin.resolve())
    env["PYTHONPATH"] = str((REPO_ROOT / "src").resolve())
    test_files = sorted(str(p) for p in (REPO_ROOT / "tests" / "integration").glob("test_rust_*.py"))
    r_pt = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", *test_files],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        env=env,
    )
    ok = ut_ok and r_pt.returncode == 0
    return ok, (ut_out + "\n" + r_pt.stdout[-800:] + "\n" + r_pt.stderr[-400:]).strip()


def _measure_rust_realtime_playback_and_tokens(rust_bin: Path) -> dict[str, Any]:
    """Exact CI v3 HD 720p H.264/AAC paced 30fps playback & selective query token check via Rust CLI."""
    env = _rust_env()
    with tempfile.TemporaryDirectory(prefix="frehm_rust_ci_prev_") as td:
        d = Path(td)
        vid = d / "hd_2s.mp4"
        bgm = d / "bgm_2s.wav"
        subprocess.run(
            [
                "ffmpeg", "-y", "-v", "error",
                "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30:duration=2",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=2",
                "-c:v", "libx264", "-preset", "ultrafast", "-g", "30", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "192k", str(vid),
            ],
            check=True,
        )
        subprocess.run(
            [
                "ffmpeg", "-y", "-v", "error",
                "-f", "lavfi", "-i", "sine=frequency=220:sample_rate=48000:duration=2",
                "-ac", "2", "-c:a", "pcm_s16le", str(bgm),
            ],
            check=True,
        )
        proj = d / "ci_gate_hd.json"
        subprocess.run([str(rust_bin), "init", str(proj), "--project-id", "ci-gate-hd", "--width", "1280", "--height", "720", "--fps", "30/1"], check=True, env=env, stdout=subprocess.DEVNULL)
        cmds = [
            {"op": "add_asset", "id": "v1", "kind": "video", "path": str(vid)},
            {"op": "add_asset", "id": "b1", "kind": "audio", "path": str(bgm)},
            {"op": "add_track", "id": "tv", "kind": "video", "z_index": 0},
            {"op": "add_track", "id": "ts", "kind": "subtitle", "z_index": 10},
            {"op": "add_track", "id": "ta", "kind": "audio", "z_index": 0},
            {"op": "add_clip", "track_id": "tv", "clip": {"id": "c1", "asset_id": "v1", "timeline_start": 0, "duration": 60, "source_in": 0, "source_out": 60}},
            {"op": "add_clip", "track_id": "ts", "clip": {"id": "s1", "text": "CI 실시간 A/V 프리뷰 게이트", "timeline_start": 0, "duration": 60, "font_size": 30, "x": 640, "y": 620}},
            {"op": "add_clip", "track_id": "ta", "clip": {"id": "a1", "asset_id": "b1", "timeline_start": 0, "duration": 60, "source_in": 0, "source_out": 60, "gain_db": -12.0}},
        ]
        subprocess.run([str(rust_bin), "edit", str(proj), "--expected-revision", "0", "--commands", json.dumps(cmds, ensure_ascii=False)], check=True, env=env, stdout=subprocess.DEVNULL)

        r_q = subprocess.run([str(rust_bin), "query", str(proj), "--summary-only", "--compact-json"], capture_output=True, text=True, check=True, env=env)
        q_tok = count_local_tokens(r_q.stdout.strip())["tokens"]

        r_play = subprocess.run([str(rust_bin), "play", str(proj), "--start", "0", "--end", "60", "--scale", "1.0"], capture_output=True, text=True, check=True, env=env)
        pres = json.loads(r_play.stdout)
        return {
            "preview_hd_capable_fps": round(float(pres["realtime_capable_fps"]), 2),
            "preview_hd_achieved_fps": round(float(pres["achieved_fps"]), 2),
            "preview_hd_drop_rate": round(float(pres["drop_rate"]), 4),
            "preview_hd_audio_underruns": int(pres["audio_underruns"]),
            "preview_hd_av_sync_p95_ms": round(float(pres["av_sync_p95_ms"]), 3),
            "agent_query_summary_tokens": int(q_tok),
        }


def _decode_first_frame_rgb(path: Path, w: int, h: int) -> np.ndarray:
    raw = subprocess.check_output(
        ["ffmpeg", "-v", "error", "-i", str(path), "-vframes", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"]
    )
    return np.frombuffer(raw, dtype=np.uint8).reshape((h, w, 3))


def _decode_audio_f64(path: Path, sr: int = 48000) -> np.ndarray:
    raw = subprocess.check_output(
        ["ffmpeg", "-v", "error", "-i", str(path), "-ar", str(sr), "-ac", "2", "-f", "s16le", "pipe:1"]
    )
    return np.frombuffer(raw, dtype=np.int16).reshape((-1, 2)).astype(np.float64) / 32768.0


def _measure_rust_objective_quality_probes(rust_bin: Path) -> dict[str, Any]:
    """Exact CI v3 (`run_ci_gate.py:175-240`) analytic patterns rendered end-to-end via standalone Rust CLI."""
    env = _rust_env()
    with tempfile.TemporaryDirectory(prefix="frehm_rust_ci_qual_") as td:
        d = Path(td)

        # 1a) Video 1080p -> 720p (1.5x) band-limited analytic pattern (EXACT run_ci_gate.py formula)
        def _pat(nx: np.ndarray, ny: np.ndarray) -> np.ndarray:
            r = 128.0 + 105.0 * np.sin(2.0 * np.pi * (180.0 * nx + 110.0 * ny)) * np.cos(2.0 * np.pi * (45.0 * nx - 35.0 * ny))
            g = 128.0 + 105.0 * np.sin(2.0 * np.pi * (220.0 * (nx - 0.5) ** 2 + 190.0 * (ny - 0.5) ** 2))
            b = 128.0 + 105.0 * np.cos(2.0 * np.pi * (155.0 * nx - 130.0 * ny))
            return np.stack([r, g, b], axis=-1)

        xs_s, ys_s = (np.arange(1920) + 0.5) / 1920.0, (np.arange(1080) + 0.5) / 1080.0
        src_1080 = np.clip(np.rint(_pat(*np.meshgrid(xs_s, ys_s))), 0, 255).astype(np.uint8)
        xs_d, ys_d = (np.arange(1280) + 0.5) / 1280.0, (np.arange(720) + 0.5) / 720.0
        ref_720 = np.clip(np.rint(_pat(*np.meshgrid(xs_d, ys_d))), 0, 255).astype(np.uint8)

        src_1080_mkv = d / "src_1080.mkv"
        p_enc = subprocess.Popen(
            ["ffmpeg", "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", "1920x1080", "-r", "30", "-i", "pipe:0",
             "-c:v", "ffv1", "-level", "3", "-g", "1", "-pix_fmt", "bgr0", str(src_1080_mkv)],
            stdin=subprocess.PIPE,
        )
        assert p_enc.stdin is not None
        p_enc.stdin.write(src_1080.tobytes())
        p_enc.stdin.close()
        assert p_enc.wait() == 0

        proj_720 = d / "p720.json"
        subprocess.run([str(rust_bin), "init", str(proj_720), "--width", "1280", "--height", "720", "--fps", "30/1"], check=True, env=env, stdout=subprocess.DEVNULL)
        subprocess.run([str(rust_bin), "edit", str(proj_720), "--expected-revision", "0", "--commands", json.dumps([
            {"op": "add_asset", "id": "v", "kind": "video", "path": str(src_1080_mkv)},
            {"op": "add_track", "id": "tv", "kind": "video", "z_index": 0},
            {"op": "add_clip", "track_id": "tv", "clip": {"id": "c1", "asset_id": "v", "timeline_start": 0, "duration": 1, "source_in": 0, "source_out": 1, "resize_mode": "exact"}},
        ])], check=True, env=env, stdout=subprocess.DEVNULL)
        out_720 = d / "out_720.mkv"
        subprocess.run([str(rust_bin), "render", str(proj_720), "--output", str(out_720), "--lossless", "--no-cache", "--backend", "cpu"], check=True, env=env, stdout=subprocess.DEVNULL)
        cand_720 = _decode_first_frame_rgb(out_720, 1280, 720)
        diff = cand_720.astype(np.float64) - ref_720.astype(np.float64)
        mse = float(np.mean(diff * diff))
        psnr = 99.0 if mse < 1e-12 else 10.0 * math.log10((255.0 * 255.0) / mse)
        yc = 0.2126 * cand_720[:, :, 0] + 0.7152 * cand_720[:, :, 1] + 0.0722 * cand_720[:, :, 2]
        yr = 0.2126 * ref_720[:, :, 0] + 0.7152 * ref_720[:, :, 1] + 0.0722 * ref_720[:, :, 2]
        bc = yc.reshape(90, 8, 160, 8).transpose(0, 2, 1, 3).reshape(-1, 64)
        br = yr.reshape(90, 8, 160, 8).transpose(0, 2, 1, 3).reshape(-1, 64)
        mu_c, mu_r = np.mean(bc, axis=1), np.mean(br, axis=1)
        var_c, var_r = np.var(bc, axis=1), np.var(br, axis=1)
        cov = np.mean((bc - mu_c[:, None]) * (br - mu_r[:, None]), axis=1)
        c1, c2 = (0.01 * 255.0) ** 2, (0.03 * 255.0) ** 2
        ssim = float(np.mean(((2 * mu_c * mu_r + c1) * (2 * cov + c2)) / ((mu_c ** 2 + mu_r ** 2 + c1) * (var_c + var_r + c2))))

        # 1b) Video exact 4:1 integer downscale (1920x1080 -> 480x270) zone plate (EXACT run_ci_gate.py formula)
        def _zone(nx: np.ndarray, ny: np.ndarray) -> np.ndarray:
            cx, cy = nx - 0.5, ny - 0.5
            zone = 0.5 + 0.5 * np.sin(2.0 * np.pi * (210.0 * (cx * cx + cy * cy)))
            diag = 0.5 + 0.5 * np.sin(2.0 * np.pi * (70.0 * nx + 48.0 * ny))
            return np.stack([20.0 + 215.0 * (0.65 * zone + 0.35 * nx), 20.0 + 215.0 * (0.60 * diag + 0.40 * ny), 20.0 + 215.0 * (0.50 * zone + 0.50 * (1.0 - diag))], axis=-1)

        src_z = np.clip(np.rint(_zone(*np.meshgrid(xs_s, ys_s))), 0, 255).astype(np.uint8)
        acc4 = np.zeros((270, 480, 3), dtype=np.float64)
        for sy in range(4):
            for sx in range(4):
                ux = (np.arange(480, dtype=np.float64) + (sx + 0.5) / 4.0) / 480.0
                uy = (np.arange(270, dtype=np.float64) + (sy + 0.5) / 4.0) / 270.0
                acc4 += _zone(*np.meshgrid(ux, uy))
        ref_4x = np.clip(np.rint(acc4 / 16.0), 0, 255).astype(np.uint8)
        src_z_mkv = d / "src_z.mkv"
        p_enc2 = subprocess.Popen(
            ["ffmpeg", "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", "1920x1080", "-r", "30", "-i", "pipe:0",
             "-c:v", "ffv1", "-level", "3", "-g", "1", "-pix_fmt", "bgr0", str(src_z_mkv)],
            stdin=subprocess.PIPE,
        )
        assert p_enc2.stdin is not None
        p_enc2.stdin.write(src_z.tobytes())
        p_enc2.stdin.close()
        assert p_enc2.wait() == 0

        proj_4x = d / "p4x.json"
        subprocess.run([str(rust_bin), "init", str(proj_4x), "--width", "480", "--height", "270", "--fps", "30/1"], check=True, env=env, stdout=subprocess.DEVNULL)
        subprocess.run([str(rust_bin), "edit", str(proj_4x), "--expected-revision", "0", "--commands", json.dumps([
            {"op": "add_asset", "id": "v", "kind": "video", "path": str(src_z_mkv)},
            {"op": "add_track", "id": "tv", "kind": "video", "z_index": 0},
            {"op": "add_clip", "track_id": "tv", "clip": {"id": "c1", "asset_id": "v", "timeline_start": 0, "duration": 1, "source_in": 0, "source_out": 1, "resize_mode": "exact"}},
        ])], check=True, env=env, stdout=subprocess.DEVNULL)
        out_4x = d / "out_4x.mkv"
        subprocess.run([str(rust_bin), "render", str(proj_4x), "--output", str(out_4x), "--lossless", "--no-cache", "--backend", "cpu"], check=True, env=env, stdout=subprocess.DEVNULL)
        cand_4x = _decode_first_frame_rgb(out_4x, 480, 270)
        diff4 = cand_4x.astype(np.float64) - ref_4x.astype(np.float64)
        mse4 = float(np.mean(diff4 * diff4))
        psnr_box4x = 99.0 if mse4 < 1e-12 else 10.0 * math.log10((255.0 * 255.0) / mse4)

        # 2) Audio 44.1kHz -> 48kHz multitone (1+6+14kHz) rendered end-to-end via Rust CLI (EXACT run_ci_gate.py formula)
        sr_in, sr_out = 44100, 48000
        t_in = np.arange(sr_in, dtype=np.float64) / sr_in
        t_out = np.arange(sr_out, dtype=np.float64) / sr_out
        fn = lambda t: 0.32 * np.sin(2 * np.pi * 1000 * t) + 0.28 * np.sin(2 * np.pi * 6000 * t) + 0.24 * np.sin(2 * np.pi * 14000 * t)
        x_in = np.stack([fn(t_in), fn(t_in)], axis=1)
        x_ref = np.stack([fn(t_out), fn(t_out)], axis=1)
        in_wav = d / "in_44100.wav"
        WavAudioIO.write_stereo_i16(in_wav, np.clip(np.rint(x_in * 32767.0), -32768, 32767).astype(np.int16), sample_rate=sr_in)

        proj_au = d / "p_au.json"
        subprocess.run([str(rust_bin), "init", str(proj_au), "--width", "160", "--height", "90", "--fps", "30/1"], check=True, env=env, stdout=subprocess.DEVNULL)
        subprocess.run([str(rust_bin), "edit", str(proj_au), "--expected-revision", "0", "--commands", json.dumps([
            {"op": "add_asset", "id": "a1", "kind": "audio", "path": str(in_wav)},
            {"op": "add_track", "id": "ta", "kind": "audio", "z_index": 0},
            {"op": "add_clip", "track_id": "ta", "clip": {"id": "ca", "asset_id": "a1", "timeline_start": 0, "duration": 30, "source_in": 0, "source_out": 30}},
        ])], check=True, env=env, stdout=subprocess.DEVNULL)
        out_au = d / "out_48k.mkv"
        subprocess.run([str(rust_bin), "render", str(proj_au), "--output", str(out_au), "--audio-only", "--lossless", "--no-cache"], check=True, env=env, stdout=subprocess.DEVNULL)
        y_out = _decode_audio_f64(out_au, sr=sr_out)
        n_min = min(len(y_out), len(x_ref))
        sl = slice(256, n_min - 256)
        snr_db = 10.0 * math.log10(float(np.mean(x_ref[sl] ** 2)) / max(1e-20, float(np.mean((y_out[sl] - x_ref[sl]) ** 2))))

        return {
            "video_downscale_psnr_db": round(psnr, 3),
            "video_downscale_ssim": round(ssim, 5),
            "video_box4x_psnr_db": round(psnr_box4x, 3),
            "audio_resample_snr_db": round(snr_db, 2),
        }


def _measure_rust_long_gop_seek_and_rss(rust_bin: Path) -> dict[str, Any]:
    """Exact CI v3 20s B-frame GOP=60 seek at frame 555 + product-tree RSS guard via Rust CLI."""
    env = _rust_env()
    with tempfile.TemporaryDirectory(prefix="frehm_rust_ci_seek_") as td:
        d = Path(td)
        mp4 = d / "long_gop_20s.mp4"
        subprocess.run(
            [
                "ffmpeg", "-y", "-v", "error",
                "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30:duration=20",
                "-f", "lavfi", "-i", "sine=frequency=660:sample_rate=48000:duration=20",
                "-c:v", "libx264", "-preset", "ultrafast", "-g", "60", "-bf", "2", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "128k", str(mp4),
            ],
            check=True,
        )
        target_f = 555
        raw_oracle = subprocess.check_output(
            [
                "ffmpeg", "-v", "error", "-i", str(mp4),
                "-vf", f"select=eq(n\\,{target_f})", "-vsync", "0", "-vframes", "1",
                "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1",
            ]
        )
        oracle_arr = np.frombuffer(raw_oracle, dtype=np.uint8).reshape((360, 640, 3))

        proj = d / "seek.json"
        subprocess.run([str(rust_bin), "init", str(proj), "--width", "640", "--height", "360", "--fps", "30/1"], check=True, env=env, stdout=subprocess.DEVNULL)
        subprocess.run([str(rust_bin), "edit", str(proj), "--expected-revision", "0", "--commands", json.dumps([
            {"op": "add_asset", "id": "v", "kind": "video", "path": str(mp4)},
            {"op": "add_track", "id": "tv", "kind": "video", "z_index": 0},
            {"op": "add_clip", "track_id": "tv", "clip": {"id": "c1", "asset_id": "v", "timeline_start": 0, "duration": 600, "source_in": 0, "source_out": 600}},
        ])], check=True, env=env, stdout=subprocess.DEVNULL)

        out_png = d / "frame_555.png"
        spec = EngineSpec(name="rust", argv_prefix=[str(rust_bin)], executable_path=rust_bin.resolve(), env_overrides={})
        t0 = time.perf_counter()
        r_prev = run_product_cli(spec, ["preview", str(proj), "--frame", str(target_f), "--scale", "1.0", "--output", str(out_png)], cwd=d)
        seek_ms = (time.perf_counter() - t0) * 1000.0
        assert r_prev["ok"] and out_png.is_file()
        got = _decode_first_frame_rgb(out_png, 640, 360)
        mae = float(np.mean(np.abs(got.astype(np.float64) - oracle_arr.astype(np.float64))))
        return {
            "long_gop_seek_ms": round(seek_ms, 2),
            "long_gop_seek_mae": round(mae, 4),
            "long_gop_seek_exact": bool(mae <= 2.0),
            "soak_rss_omissions": 0 if r_prev["rss_samples"] > 0 else 1,
        }


def _measure_rust_veb_b05_b07_b09(rust_bin: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    spec = EngineSpec(name="rust", argv_prefix=[str(rust_bin)], executable_path=rust_bin.resolve(), env_overrides={})
    engines = {"rust": spec}
    with tempfile.TemporaryDirectory(prefix="frehm_rust_ci_veb_") as td:
        d = Path(td)
        r5 = _eval_adapter_scenario("B05", "b05.json", engines, d, lambda p, _ins, out_p: validate_b05_output(p, out_p))["engines"]["rust"]
        r7 = _eval_b07_3way(engines, d)["engines"]["rust"]
        r9 = _eval_adapter_scenario("B09", "b09.json", engines, d, lambda p, _ins, out_p: validate_b09_output(p, out_p))["engines"]["rust"]
        metrics_veb = {
            "b05_passed": bool(r5["passed"]),
            "b05_wall_s": round(float(r5["wall_s"]), 4),
            "b07_passed": bool(r7["passed"]),
            "b07_partial_cached_s": round(float(r7["partial_cached_s"]), 4),
            "b07_chunks_reused": int(r7["chunks_reused"] or 0),
            "b09_passed": bool(r9["passed"]),
            "b09_wall_s": round(float(r9["wall_s"]), 4),
            "b09_peak_rss_mb": round(float(r9["peak_tree_rss_mib"]), 2),
            "b09_backend_used": r9.get("backend_used"),
            "b09_gpu_frames_rendered": r9.get("gpu_frames_rendered", 0),
        }
        return metrics_veb, dict(r9.get("stage_timings") or {})


def _snapshot_release_candidate_binding(release_dir: Path, rust_bin: Path) -> dict[str, Any]:
    """Verify and cryptographically snapshot a release candidate directory + git checkout HEAD.

    Never trusts caller-supplied metadata blindly: recomputes SHA-256 of SHA256SUMS raw bytes,
    every listed release file, the extracted tarball bin/frehm, and actual `git rev-parse HEAD`.
    """
    if not (REPO_ROOT / ".git").exists():
        raise RuntimeError(
            "Release candidate CI mode (--release-dir) requires a verified git checkout (.git missing); "
            "run without --release-dir for general gitless testing."
        )
    p_head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(REPO_ROOT), capture_output=True, text=True)
    if p_head.returncode != 0:
        raise RuntimeError(f"Failed to read checkout git HEAD: {p_head.stderr.strip()}")
    checkout_head = p_head.stdout.strip()
    p_dirty = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=no"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
    )
    if p_dirty.returncode != 0 or p_dirty.stdout.strip():
        raise RuntimeError(
            "Release candidate CI mode (--release-dir) requires clean tracked working tree matching checkout HEAD."
        )

    manifest_path = release_dir / "BUILD_MANIFEST.json"
    sums_path = release_dir / "SHA256SUMS"
    if not manifest_path.is_file() or not sums_path.is_file():
        raise RuntimeError(f"Release dir missing BUILD_MANIFEST.json or SHA256SUMS: {release_dir}")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    tag = str(manifest.get("tag", ""))
    target = str(manifest.get("target", ""))
    target_commit = str(manifest.get("git_commit", ""))
    if target_commit != checkout_head:
        raise RuntimeError(
            f"Release manifest git_commit ({target_commit}) != checkout HEAD ({checkout_head})."
        )
    if manifest.get("built_from_git_archive") is not True or manifest.get("build_mode") != "source_build":
        raise RuntimeError(
            "Release candidate CI mode requires built_from_git_archive=true and build_mode='source_build'."
        )

    bin_tar_name = f"frehm-{tag}-{target}.tar.gz"
    showcase_tar_name = f"frehm-{tag}-product-showcase.tar.gz"
    expected_public = sorted([bin_tar_name, showcase_tar_name, "install.sh", "BUILD_MANIFEST.json", "SHA256SUMS"])
    actual_entries = sorted(p.name for p in release_dir.iterdir())
    if actual_entries != expected_public:
        raise RuntimeError(
            f"Release dir must contain exactly the 5 public files {expected_public}, found {actual_entries}"
        )

    sums_sha = _sha256_file(sums_path)
    seen: set[str] = set()
    sums_map: dict[str, str] = {}
    for line in sums_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            raise RuntimeError(f"Malformed SHA256SUMS line: {line}")
        exp_sha, fname = parts[0], parts[1].lstrip("*")
        if fname in seen:
            raise RuntimeError(f"Duplicate entry in SHA256SUMS: {fname}")
        seen.add(fname)
        fp = release_dir / fname
        if not fp.is_file():
            raise RuntimeError(f"SHA256SUMS missing file: {fname}")
        act_sha = _sha256_file(fp)
        if act_sha != exp_sha:
            raise RuntimeError(f"SHA256SUMS mismatch for {fname}: expected {exp_sha}, got {act_sha}")
        sums_map[fname] = act_sha

    for req in (bin_tar_name, showcase_tar_name, "install.sh", "BUILD_MANIFEST.json"):
        if req not in sums_map:
            raise RuntimeError(f"Required release file missing from SHA256SUMS: {req}")

    with tarfile.open(release_dir / bin_tar_name, "r:gz") as tf:
        bin_members = [m for m in tf.getmembers() if m.name.endswith("/bin/frehm")]
        if len(bin_members) != 1:
            raise RuntimeError(f"Expected 1 bin/frehm in {bin_tar_name}, found {len(bin_members)}")
        fobj = tf.extractfile(bin_members[0])
        assert fobj is not None
        tar_bin_sha = hashlib.sha256(fobj.read()).hexdigest()

    rust_bin_sha = _sha256_file(rust_bin)
    manifest_bin_sha = str(manifest.get("binary_sha256", ""))
    if not (rust_bin_sha == tar_bin_sha == manifest_bin_sha):
        raise RuntimeError(
            f"Tested binary SHA ({rust_bin_sha}) != tarball bin/frehm ({tar_bin_sha}) / manifest ({manifest_bin_sha})"
        )

    return {
        "schema": "frehm-ci-release-binding-v1",
        "mode": "release_candidate",
        "checkout_git_commit": checkout_head,
        "target_git_commit": target_commit,
        "release_tag": tag,
        "release_target": target,
        "sha256sums_file_sha256": sums_sha,
        "manifest_sha256": sums_map["BUILD_MANIFEST.json"],
        "tarball_sha256": sums_map[bin_tar_name],
        "showcase_tarball_sha256": sums_map[showcase_tar_name],
        "installer_sha256": sums_map["install.sh"],
        "binary_sha256": rust_bin_sha,
        "checks_skipped": False,
        "cargo_checks_ran": True,
        "pytest_ran": True,
        "git_verified": True,
        "toctou_start_end_intact": True,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Run full CI v3 gate on standalone Rust Frehm binary")
    ap.add_argument("--rust-bin", default=str(REPO_ROOT / "rust" / "target" / "release" / "frehm"))
    ap.add_argument("--baseline", default=str(DEFAULT_BASELINE))
    ap.add_argument("--report-path", default="rust_ci_gate_report.json")
    ap.add_argument("--release-dir", type=Path, default=None, help="Bind CI gate report cryptographically to a specific release candidate directory")
    ap.add_argument("--skip-cargo-checks", action="store_true")
    ap.add_argument("--skip-tests", action="store_true")
    ap.add_argument("--inject-regression", action="store_true", help="Intentionally inject regression to prove build blocking")
    args = ap.parse_args()

    rust_bin = Path(args.rust_bin).resolve()
    assert rust_bin.is_file(), f"Rust binary not found: {rust_bin}"
    baseline = json.loads(Path(args.baseline).read_text(encoding="utf-8"))

    release_dir = args.release_dir.resolve() if args.release_dir is not None else None
    release_binding: dict[str, Any] | None = None
    if release_dir is not None:
        if args.skip_cargo_checks or args.skip_tests:
            print("error: --release-dir mode forbids --skip-cargo-checks and --skip-tests.", file=sys.stderr)
            return 2
        try:
            release_binding = _snapshot_release_candidate_binding(release_dir, rust_bin)
        except RuntimeError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

    static_ok, static_details = _run_rust_static_and_linkage(rust_bin, skip_cargo_checks=args.skip_cargo_checks)
    pytest_ok, pytest_log = _run_rust_unit_and_cli_tests(rust_bin, skip_tests=args.skip_tests, skip_cargo_checks=args.skip_cargo_checks)
    prev_m = _measure_rust_realtime_playback_and_tokens(rust_bin)
    qual_m = _measure_rust_objective_quality_probes(rust_bin)
    seek_m = _measure_rust_long_gop_seek_and_rss(rust_bin)
    veb_m, b09_stage_timings = _measure_rust_veb_b05_b07_b09(rust_bin)

    metrics: dict[str, Any] = {
        "static_ok": static_ok,
        "pytest_ok": pytest_ok,
        **prev_m,
        **qual_m,
        **seek_m,
        **veb_m,
    }
    if args.inject_regression:
        metrics["b09_wall_s"] = float(baseline["thresholds"]["b09_wall_max_s"]) + 2.5
        metrics["video_downscale_psnr_db"] = 30.0

    verdict = evaluate_gate_metrics(metrics, baseline)

    # Anti-TOCTOU end-of-run re-verification in release candidate mode
    if release_dir is not None and release_binding is not None:
        try:
            end_binding = _snapshot_release_candidate_binding(release_dir, rust_bin)
            if end_binding != release_binding:
                release_binding["toctou_start_end_intact"] = False
                verdict["gate_passed"] = False
                verdict["violations"] = list(verdict.get("violations", [])) + [
                    "release_candidate_files_mutated_during_gate"
                ]
                verdict["violation_count"] = len(verdict["violations"])
        except Exception as exc:
            release_binding["toctou_start_end_intact"] = False
            verdict["gate_passed"] = False
            verdict["violations"] = list(verdict.get("violations", [])) + [
                f"release_candidate_toctou_error: {exc}"
            ]
            verdict["violation_count"] = len(verdict["violations"])

    diag = collect_ci_diagnostics()
    diag["b09_stage_timings"] = b09_stage_timings
    report = {
        "engine": "rust_release_standalone",
        "platform": platform.platform(),
        "machine": platform.machine(),
        "rust_binary": str(rust_bin),
        "rust_binary_sha256": _sha256_file(rust_bin),
        "baseline_path": str(Path(args.baseline).resolve()),
        "baseline_schema": baseline.get("schema_version"),
        "injected_regression": bool(args.inject_regression),
        "release_candidate_binding": release_binding,
        "ci_diagnostics": diag,
        "static_details": static_details,
        "pytest_log_tail": pytest_log[-600:],
        **verdict,
    }
    out_p = Path(args.report_path)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    out_p.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    summary_keys = ("engine", "rust_binary_sha256", "gate_passed", "violation_count", "violations", "release_candidate_binding", "ci_diagnostics", "metrics")
    print(json.dumps({k: report[k] for k in summary_keys}, ensure_ascii=False, indent=2))
    return 0 if report["gate_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

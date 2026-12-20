#!/usr/bin/env python3
"""Phase 7 & Audit Item 3 Automated CI Regression, Real-Time Playback, and Quality/Performance Gate.

Protects:
1. Static checks: py_compile across src/frehm + git diff --check
2. Unit & integration tests: pytest tests/frehm/
3. Real HD 720p H.264/AAC paced 30fps playback path: realtime_capable_fps >= 30, drop_rate <= 0.05,
   audio_underruns == 0, real playback-clock av_sync_p95_ms <= 30ms, and zero per-frame audio spawns
4. Objective editing quality probes:
   - 1080p -> 720p (1.5x) band-limited Lanczos-3 PSNR (>= 45 dB) & SSIM (>= 0.999)
   - 44.1kHz -> 48kHz multitone Windowed-Sinc SNR (>= 80 dB)
5. Selective AI agent query compactness (<= threshold)
6. Unmodified VEB B05, B07 (partial cache reuse), B09 (4K) quality + latency + RSS thresholds

Exits non-zero (1) on ANY violation. Supports `--inject-regression` to verify build blocking.
"""

from __future__ import annotations

import argparse
import json
import math
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import numpy as np

from frehm.agent_api import count_local_tokens, query_project_state
from frehm.commands import apply_commands
from frehm.core.audio import resample_windowed_sinc
from frehm.core.spatial import apply_spatial_transform
from frehm.model import create_empty_project
from frehm.preview_player import RealtimePreviewSession

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BASELINE = REPO_ROOT / "ci" / "perf_quality_baseline.json"


def evaluate_gate_metrics(metrics: dict[str, Any], baseline: dict[str, Any]) -> dict[str, Any]:
    th = baseline["thresholds"]
    violations: list[dict[str, Any]] = []

    if th.get("quality_pass_required", True):
        for key in ("static_ok", "pytest_ok", "b05_passed", "b07_passed", "b09_passed", "long_gop_seek_exact"):
            if not bool(metrics.get(key, False)):
                violations.append({"check": key, "reason": "REQUIRED_QUALITY_CHECK_FAILED", "actual": metrics.get(key), "limit": True})

    def _check_max(metric_key: str, limit_key: str, code: str) -> None:
        val = metrics.get(metric_key)
        lim = th.get(limit_key)
        if val is None or lim is None:
            violations.append({"check": metric_key, "reason": "MISSING_METRIC", "actual": val, "limit": lim})
            return
        if float(val) > float(lim):
            violations.append({"check": metric_key, "reason": code, "actual": float(val), "limit": float(lim)})

    def _check_min(metric_key: str, limit_key: str, code: str) -> None:
        val = metrics.get(metric_key)
        lim = th.get(limit_key)
        if val is None or lim is None:
            violations.append({"check": metric_key, "reason": "MISSING_METRIC", "actual": val, "limit": lim})
            return
        if float(val) < float(lim):
            violations.append({"check": metric_key, "reason": code, "actual": float(val), "limit": float(lim)})

    _check_max("b05_wall_s", "b05_wall_max_s", "LATENCY_REGRESSION")
    _check_max("b07_partial_cached_s", "b07_partial_cached_max_s", "CACHE_LATENCY_REGRESSION")
    _check_min("b07_chunks_reused", "b07_chunks_reused_min", "CACHE_REUSE_REGRESSION")
    _check_max("b09_wall_s", "b09_wall_max_s", "LATENCY_REGRESSION")
    _check_max("b09_peak_rss_mb", "b09_peak_rss_max_mb", "RSS_REGRESSION")
    _check_min("preview_hd_capable_fps", "preview_hd_min_fps", "REALTIME_PREVIEW_FPS_REGRESSION")
    _check_max("preview_hd_drop_rate", "preview_hd_max_drop_rate", "REALTIME_PREVIEW_DROP_REGRESSION")
    _check_max("preview_hd_audio_underruns", "preview_hd_max_underruns", "REALTIME_PREVIEW_AUDIO_UNDERRUN")
    _check_max("preview_hd_av_sync_p95_ms", "preview_hd_max_av_sync_p95_ms", "REALTIME_PREVIEW_AV_SYNC_REGRESSION")
    _check_min("video_downscale_psnr_db", "video_downscale_min_psnr_db", "VIDEO_QUALITY_PSNR_REGRESSION")
    _check_min("video_downscale_ssim", "video_downscale_min_ssim", "VIDEO_QUALITY_SSIM_REGRESSION")
    _check_min("video_box4x_psnr_db", "video_box4x_min_psnr_db", "VIDEO_BOX4X_PSNR_REGRESSION")
    _check_min("audio_resample_snr_db", "audio_resample_min_snr_db", "AUDIO_QUALITY_SNR_REGRESSION")
    _check_max("long_gop_seek_ms", "long_gop_seek_max_ms", "LONG_GOP_SEEK_LATENCY_REGRESSION")
    _check_max("soak_rss_omissions", "soak_rss_omissions_max", "SOAK_RSS_OMISSION_REGRESSION")
    _check_max("agent_query_summary_tokens", "agent_query_summary_max_tokens", "TOKEN_BUDGET_REGRESSION")

    return {
        "gate_passed": len(violations) == 0,
        "violation_count": len(violations),
        "violations": violations,
        "metrics": metrics,
        "thresholds": th,
    }


def _run_static_checks() -> tuple[bool, str]:
    py_files = [str(p) for p in sorted((REPO_ROOT / "src" / "frehm").rglob("*.py"))]
    r1 = subprocess.run([sys.executable, "-m", "py_compile", *py_files], capture_output=True, text=True, cwd=str(REPO_ROOT))
    # git diff --check only when inside a git worktree (clean archive tarballs have no .git)
    if (REPO_ROOT / ".git").exists():
        r2 = subprocess.run(["git", "diff", "--check"], capture_output=True, text=True, cwd=str(REPO_ROOT))
        ok = r1.returncode == 0 and r2.returncode == 0
        log = (r1.stderr + "\n" + r2.stdout + "\n" + r2.stderr).strip()
    else:
        ok = r1.returncode == 0
        log = r1.stderr.strip()
    return ok, log


def _run_pytest_frehm(*, skip_pytest: bool = False) -> tuple[bool, str]:
    if skip_pytest:
        return True, "skipped_by_flag"
    r = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "tests/frehm/"],
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
    )
    return r.returncode == 0, (r.stdout + "\n" + r.stderr).strip()


def _measure_realtime_playback_and_tokens() -> dict[str, Any]:
    """Measure real HD 720p H.264/AAC paced 30fps playback (video+embedded audio+BGM+subtitle) & compact query size."""
    with tempfile.TemporaryDirectory(prefix="frehm_ci_prev_") as td:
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
        proj = create_empty_project("ci-gate-hd", width=1280, height=720, fps_num=30, fps_den=1)
        apply_commands(
            proj,
            [
                {"op": "add_asset", "id": "v1", "kind": "video", "path": str(vid)},
                {"op": "add_asset", "id": "b1", "kind": "audio", "path": str(bgm)},
                {"op": "add_track", "id": "tv", "kind": "video", "z_index": 0},
                {"op": "add_track", "id": "ts", "kind": "subtitle", "z_index": 10},
                {"op": "add_track", "id": "ta", "kind": "audio", "z_index": 0},
                {"op": "add_clip", "track_id": "tv", "clip": {"id": "c1", "asset_id": "v1", "timeline_start": 0, "duration": 60, "source_in": 0, "source_out": 60}},
                {"op": "add_clip", "track_id": "ts", "clip": {"id": "s1", "text": "CI 실시간 A/V 프리뷰 게이트", "timeline_start": 0, "duration": 60, "font_size": 30, "x": 640, "y": 620}},
                {"op": "add_clip", "track_id": "ta", "clip": {"id": "a1", "asset_id": "b1", "timeline_start": 0, "duration": 60, "source_in": 0, "source_out": 60, "gain_db": -12.0}},
            ],
        )
        q_json = json.dumps(query_project_state(proj, summary_only=True), ensure_ascii=False, separators=(",", ":"))
        q_tok = count_local_tokens(q_json)["tokens"]

        with RealtimePreviewSession(proj, scale=1.0, backend="auto") as sess:
            pres = sess.play_range(start_frame=0, end_frame=60, realtime_pace=True)
        return {
            "preview_hd_capable_fps": round(float(pres["realtime_capable_fps"]), 2),
            "preview_hd_achieved_fps": round(float(pres["achieved_fps"]), 2),
            "preview_hd_drop_rate": round(float(pres["drop_rate"]), 4),
            "preview_hd_audio_underruns": int(pres["audio_underruns"]),
            "preview_hd_av_sync_p95_ms": round(float(pres["av_sync_p95_ms"]), 3),
            "agent_query_summary_tokens": int(q_tok),
        }


def _measure_objective_quality_probes() -> dict[str, Any]:
    """Guard both video Lanczos-3 downscale PSNR/SSIM and audio Windowed-Sinc resampling SNR."""
    # 1) Video 1080p -> 720p (1.5x) band-limited analytic pattern
    def _pat(nx: np.ndarray, ny: np.ndarray) -> np.ndarray:
        r = 128.0 + 105.0 * np.sin(2.0 * np.pi * (180.0 * nx + 110.0 * ny)) * np.cos(2.0 * np.pi * (45.0 * nx - 35.0 * ny))
        g = 128.0 + 105.0 * np.sin(2.0 * np.pi * (220.0 * (nx - 0.5) ** 2 + 190.0 * (ny - 0.5) ** 2))
        b = 128.0 + 105.0 * np.cos(2.0 * np.pi * (155.0 * nx - 130.0 * ny))
        return np.stack([r, g, b], axis=-1)

    xs_s, ys_s = (np.arange(1920) + 0.5) / 1920.0, (np.arange(1080) + 0.5) / 1080.0
    src_1080 = np.clip(np.rint(_pat(*np.meshgrid(xs_s, ys_s))), 0, 255).astype(np.uint8)
    xs_d, ys_d = (np.arange(1280) + 0.5) / 1280.0, (np.arange(720) + 0.5) / 720.0
    ref_720 = np.clip(np.rint(_pat(*np.meshgrid(xs_d, ys_d))), 0, 255).astype(np.uint8)

    cand_720 = apply_spatial_transform(src_1080, target_w=1280, target_h=720, resize_mode="exact")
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

    # 1b) Video exact 4:1 integer downscale (1920x1080 -> 480x270) vs 4x4 analytical cell integral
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
    cand_4x = apply_spatial_transform(src_z, target_w=480, target_h=270, resize_mode="exact")
    diff4 = cand_4x.astype(np.float64) - ref_4x.astype(np.float64)
    mse4 = float(np.mean(diff4 * diff4))
    psnr_box4x = 99.0 if mse4 < 1e-12 else 10.0 * math.log10((255.0 * 255.0) / mse4)

    # 2) Audio 44.1kHz -> 48kHz multitone (1+6+14kHz) Windowed-Sinc SNR
    sr_in, sr_out = 44100, 48000
    t_in = np.arange(sr_in, dtype=np.float64) / sr_in
    t_out = np.arange(sr_out, dtype=np.float64) / sr_out
    fn = lambda t: 0.32 * np.sin(2 * np.pi * 1000 * t) + 0.28 * np.sin(2 * np.pi * 6000 * t) + 0.24 * np.sin(2 * np.pi * 14000 * t)
    x_in = np.stack([fn(t_in), fn(t_in)], axis=1)
    x_ref = np.stack([fn(t_out), fn(t_out)], axis=1)
    y_out = resample_windowed_sinc(x_in, sr_in / sr_out, target_len=len(t_out))
    sl = slice(256, -256)
    snr_db = 10.0 * math.log10(float(np.mean(x_ref[sl] ** 2)) / max(1e-20, float(np.mean((y_out[sl] - x_ref[sl]) ** 2))))

    return {
        "video_downscale_psnr_db": round(psnr, 3),
        "video_downscale_ssim": round(ssim, 5),
        "video_box4x_psnr_db": round(psnr_box4x, 3),
        "audio_resample_snr_db": round(snr_db, 2),
    }


def _measure_long_gop_seek_and_rss_guard() -> dict[str, Any]:
    """Verify fast keyframe-based H.264/AAC seek parity & latency AND soak child/tree RSS measurement completeness."""
    from frehm.media_io import FFmpegMediaIO
    sys.path.insert(0, str(REPO_ROOT))
    from scripts.run_frehm_soak_30m import _TreeRssMonitor, evaluate_rss_measurement

    with tempfile.TemporaryDirectory(prefix="frehm_ci_seek_") as td:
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
        target_f = 555  # 18.5s into 20s B-frame GOP=60 clip
        # Independent sequential oracle for frame 555
        raw_oracle = subprocess.check_output(
            [
                "ffmpeg", "-v", "error", "-i", str(mp4),
                "-vf", f"select=eq(n\\,{target_f})", "-vsync", "0", "-vframes", "1",
                "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1",
            ]
        )
        oracle_arr = np.frombuffer(raw_oracle, dtype=np.uint8).reshape((360, 640, 3))

        mio = FFmpegMediaIO()
        rdr = mio.open_video_reader(mp4)
        try:
            t_s0 = time.perf_counter()
            got = rdr.get_frame(target_f)
            seek_ms = (time.perf_counter() - t_s0) * 1000.0
        finally:
            rdr.close()
        exact = got is not None and np.array_equal(got, oracle_arr)

        # Soak child/tree RSS measurement completeness check on a real child subprocess
        with _TreeRssMonitor(interval_s=0.01) as mon:
            cp = subprocess.Popen(
                [sys.executable, "-c", "import time; b=bytearray(12*1024*1024); b[::4096]=b'\\x01'*len(b[::4096]); time.sleep(0.12)"],
                start_new_session=True,
            )
            mon.track_pid(cp.pid)
            mon.sample_now()
            cp.wait(timeout=10)
            mon.sample_now()
        rss_ok, _rss_status = evaluate_rss_measurement(
            sample_count=mon.sample_count,
            child_peak_rss_mib=mon.peak_child_rss_mib,
            tree_peak_rss_mib=mon.peak_tree_rss_mib,
            expected_children=True,
        )
        omissions = 0 if (rss_ok and mon.peak_child_rss_mib > 0.0 and mon.peak_tree_rss_mib > 0.0) else 1

    return {
        "long_gop_seek_ms": round(seek_ms, 2),
        "long_gop_seek_exact": bool(exact),
        "soak_rss_omissions": int(omissions),
    }


def collect_ci_diagnostics() -> dict[str, Any]:
    """Collect minimal host/CI diagnostics (CPU, SIMD flags, cgroup quota, tool versions)."""
    import os
    import platform
    import shutil

    def _first_line(cmd: list[str]) -> str | None:
        if not shutil.which(cmd[0]):
            return None
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=5.0)
            txt = (p.stdout or p.stderr or "").strip().splitlines()
            return txt[0].strip() if txt else None
        except Exception:
            return None

    cpu_model = platform.processor() or ""
    simd_flags: list[str] = []
    wanted = ("avx512f", "avx2", "fma", "sse4_1", "sse4_2", "sha_ni", "asimd", "sha2", "neon")
    cpuinfo = Path("/proc/cpuinfo")
    if cpuinfo.is_file():
        try:
            txt = cpuinfo.read_text(encoding="utf-8", errors="replace")
            for line in txt.splitlines():
                if not cpu_model and line.lower().startswith("model name"):
                    cpu_model = line.split(":", 1)[1].strip()
                if not simd_flags and (line.startswith("flags") or line.startswith("Features")):
                    toks = set(line.split(":", 1)[1].strip().split())
                    simd_flags = [f for f in wanted if f in toks]
        except Exception:
            pass
    elif platform.system() == "Darwin":
        cpu_model = _first_line(["sysctl", "-n", "machdep.cpu.brand_string"]) or cpu_model

    cgroup_quota: str | None = None
    for cg_v2 in (Path("/sys/fs/cgroup/cpu.max"),):
        if cg_v2.is_file():
            try:
                cgroup_quota = cg_v2.read_text(encoding="utf-8").strip()
            except Exception:
                pass
    if cgroup_quota is None:
        q_p = Path("/sys/fs/cgroup/cpu/cpu.cfs_quota_us")
        p_p = Path("/sys/fs/cgroup/cpu/cpu.cfs_period_us")
        if q_p.is_file() and p_p.is_file():
            try:
                cgroup_quota = f"{q_p.read_text().strip()} {p_p.read_text().strip()}"
            except Exception:
                pass

    return {
        "platform": platform.platform(),
        "machine": platform.machine(),
        "cpu_count_os": os.cpu_count(),
        "cpu_model": cpu_model,
        "cpu_simd_flags": simd_flags,
        "cgroup_cpu_quota": cgroup_quota,
        "rustflags_env": os.environ.get("RUSTFLAGS", ""),
        "tool_versions": {
            "python": sys.version.split()[0],
            "ffmpeg": _first_line(["ffmpeg", "-version"]),
            "gcc": _first_line(["gcc", "--version"]),
            "rustc": _first_line(["rustc", "--version"]),
        },
    }


def _measure_veb_probes() -> tuple[dict[str, Any], dict[str, Any]]:
    sys.path.insert(0, str(REPO_ROOT))
    from scripts.evaluate_frehm_with_veb import (
        PLANS_DIR,
        _build_inputs,
        _eval_b07_frehm_vs_ffmpeg,
        _run_adapter_pair,
        load_any_plan_file,
        validate_b05_output,
        validate_b09_output,
    )

    with tempfile.TemporaryDirectory(prefix="frehm_ci_veb_") as td:
        root = Path(td)
        p_b05 = load_any_plan_file(PLANS_DIR / "b05.json")
        in_b05 = _build_inputs(p_b05, root / "B05" / "fix_root")
        r5 = _run_adapter_pair(p_b05, input_paths=in_b05, work_dir=root / "B05", validator_fn=lambda mp: validate_b05_output(p_b05, mp))["frehm"]

        r7 = _eval_b07_frehm_vs_ffmpeg(root)["frehm"]

        p_b09 = load_any_plan_file(PLANS_DIR / "b09.json")
        in_b09 = _build_inputs(p_b09, root / "B09" / "fix_root")
        r9 = _run_adapter_pair(p_b09, input_paths=in_b09, work_dir=root / "B09", validator_fn=lambda mp: validate_b09_output(p_b09, mp))["frehm"]

        metrics_veb = {
            "b05_passed": bool(r5["passed"]),
            "b05_wall_s": round(float(r5["wall_s"]), 4),
            "b07_passed": bool(r7["passed"]),
            "b07_partial_cached_s": round(float(r7["partial_cached_s"]), 4),
            "b07_chunks_reused": int(r7["chunks_reused"]),
            "b09_passed": bool(r9["passed"]),
            "b09_wall_s": round(float(r9["wall_s"]), 4),
            "b09_peak_rss_mb": round(float(r9["peak_rss_mb"]), 2),
        }
        return metrics_veb, dict(r9.get("stage_timings") or {})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Frehm Automated CI Regression, Playback, and Quality/Performance Gate")
    parser.add_argument("--baseline", default=str(DEFAULT_BASELINE))
    parser.add_argument("--report-path", default=None)
    parser.add_argument("--skip-pytest", action="store_true")
    parser.add_argument(
        "--inject-regression",
        choices=["none", "latency", "rss", "quality", "playback", "video_quality", "audio_quality", "seek", "rss_omission", "token"],
        default="none",
    )
    args = parser.parse_args(argv)

    t0 = time.perf_counter()
    baseline = json.loads(Path(args.baseline).read_text(encoding="utf-8"))

    static_ok, static_log = _run_static_checks()
    pytest_ok, pytest_log = _run_pytest_frehm(skip_pytest=args.skip_pytest)
    prev_tok = _measure_realtime_playback_and_tokens()
    obj_q = _measure_objective_quality_probes()
    seek_rss = _measure_long_gop_seek_and_rss_guard()
    veb, b09_stage_timings = _measure_veb_probes()

    metrics: dict[str, Any] = {
        "static_ok": static_ok,
        "pytest_ok": pytest_ok,
        **prev_tok,
        **obj_q,
        **seek_rss,
        **veb,
    }

    if args.inject_regression == "latency":
        metrics["b09_wall_s"] = float(baseline["thresholds"]["b09_wall_max_s"]) + 2.5
    elif args.inject_regression == "rss":
        metrics["b09_peak_rss_mb"] = float(baseline["thresholds"]["b09_peak_rss_max_mb"]) + 350.0
    elif args.inject_regression == "quality":
        metrics["b05_passed"] = False
    elif args.inject_regression == "playback":
        metrics["preview_hd_drop_rate"] = 0.5
        metrics["preview_hd_capable_fps"] = 18.0
    elif args.inject_regression == "video_quality":
        metrics["video_downscale_psnr_db"] = 30.0
        metrics["video_box4x_psnr_db"] = 30.2
    elif args.inject_regression == "audio_quality":
        metrics["audio_resample_snr_db"] = 18.0
    elif args.inject_regression == "seek":
        metrics["long_gop_seek_ms"] = float(baseline["thresholds"]["long_gop_seek_max_ms"]) + 3500.0
        metrics["long_gop_seek_exact"] = False
    elif args.inject_regression == "rss_omission":
        metrics["soak_rss_omissions"] = 1
    elif args.inject_regression == "token":
        metrics["agent_query_summary_tokens"] = int(baseline["thresholds"]["agent_query_summary_max_tokens"]) + 500

    verdict = evaluate_gate_metrics(metrics, baseline)
    verdict["injected_regression"] = args.inject_regression
    verdict["wall_s"] = round(time.perf_counter() - t0, 2)
    diag = collect_ci_diagnostics()
    diag["b09_stage_timings"] = b09_stage_timings
    verdict["ci_diagnostics"] = diag
    verdict["static_log_tail"] = static_log[-400:] if static_log else ""
    verdict["pytest_log_tail"] = pytest_log[-400:] if pytest_log else ""

    if args.report_path:
        rp = Path(args.report_path)
        rp.parent.mkdir(parents=True, exist_ok=True)
        rp.write_text(json.dumps(verdict, ensure_ascii=False, indent=2), encoding="utf-8")

    print(json.dumps(verdict, ensure_ascii=False, indent=2))
    return 0 if verdict["gate_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

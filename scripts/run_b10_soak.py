"""B10 dedicated long-run continuous soak profile (>=30 minutes, separate from short 16-iter regression).

Continuously alternates identical-input and diverse-project real FFmpeg encodes inside a
long-lived parent process, recording per-iteration raw JSONL telemetry:
  - parent_rss_mb, child_peak_rss_mb, parent_open_fds, export_ns/ms, status,
    decoded_pixels_sha256, temp_dir_bytes_after_cleanup

Enforces safe resource caps and cleans up per-iteration temporary MP4 files immediately.
NOT executed by default pytest; invoked explicitly for soak certification.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import statistics
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import psutil

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from veb.scenarios.b10 import _decoded_pixels_sha256, _run_ffmpeg_with_rss
from veb.validators.b10 import _ols_slope


def _build_soak_source(ff: str, out_mkv: Path, width: int, height: int, frames: int) -> str:
    out_mkv.parent.mkdir(parents=True, exist_ok=True)
    dur_s = frames / 30.0
    cmd = [
        ff, "-y", "-nostdin", "-v", "error", "-xerror",
        "-f", "lavfi", "-i", f"testsrc2=size={width}x{height}:rate=30:duration={dur_s:.6f}",
        "-frames:v", str(frames),
        "-vf", "scale=in_color_matrix=bt709:out_color_matrix=bt709:out_range=tv,format=yuv420p,setsar=1:1",
        "-c:v", "ffv1", "-level", "3", "-g", "1",
        "-pix_fmt", "yuv420p",
        "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709", "-color_range", "tv",
        str(out_mkv),
    ]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
    if proc.returncode != 0:
        raise RuntimeError(f"Soak source build failed: {proc.stderr.decode('utf-8', errors='replace')[-300:]}")
    h = hashlib.sha256()
    with out_mkv.open("rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def _dir_bytes(path: Path) -> int:
    if not path.is_dir():
        return 0
    total = 0
    for p in path.rglob("*"):
        if p.is_file():
            try:
                total += p.stat().st_size
            except OSError:
                pass
    return total


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, int(round(pct * (len(sorted_vals) - 1))))
    return sorted_vals[idx]


def run_b10_soak(
    *,
    output_dir: Path,
    target_duration_s: float = 1830.0,
    width: int = 640,
    height: int = 360,
    frames_per_job: int = 90,
    preset: str = "medium",
    max_parent_rss_mb: float = 512.0,
    max_child_rss_mb: float = 1024.0,
    max_open_fds: int = 256,
    max_consecutive_failures: int = 3,
    seed: int = 20261399,
) -> Path:
    ff = shutil.which("ffmpeg")
    if not ff:
        raise RuntimeError("ffmpeg not found on PATH")

    out_dir = Path(output_dir).resolve()
    tmp_dir = out_dir / "iter_tmp"
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir.mkdir(parents=True, exist_ok=True)

    src_mkv = out_dir / "soak_same_input_source.mkv"
    src_sha = _build_soak_source(ff, src_mkv, width, height, frames_per_job)

    parent_proc = psutil.Process(os.getpid())
    jsonl_path = out_dir / "b10_soak_iterations.jsonl"
    summary_path = out_dir / "b10_soak_summary.json"

    diverse_sources = ["testsrc2", "smptebars", "yuvtestsrc", "rgbtestsrc"]
    started_utc = datetime.now(timezone.utc).isoformat()
    t_start = time.monotonic()
    hard_limit_s = target_duration_s + 120.0

    same_idx = 0
    div_idx = 0
    seq_idx = 0
    consecutive_failures = 0
    cap_breaches: list[dict[str, Any]] = []
    aborted_early = False

    # Compact in-memory trend lists (raw full records stream directly to JSONL for O(1)-ish memory!)
    same_ms: list[float] = []
    div_ms: list[float] = []
    all_ms: list[float] = []
    parent_rss_series: list[float] = []
    child_rss_series: list[float] = []
    open_fds_series: list[int] = []
    same_hashes: set[str] = set()
    div_hashes: set[str] = set()
    same_failures = 0
    div_failures = 0

    with jsonl_path.open("w", encoding="utf-8") as jf:
        while True:
            elapsed = time.monotonic() - t_start
            if elapsed >= target_duration_s or elapsed >= hard_limit_s:
                break

            is_same = (seq_idx % 2 == 0)
            out_mp4 = tmp_dir / f"iter_{seq_idx:06d}.mp4"
            if is_same:
                suite = "same_input"
                s_iter = same_idx
                iter_seed = seed
                gen_name = "fixed_ffv1_source"
                crf = 23
                hue_deg = 0
                cmd = [
                    ff, "-y", "-nostdin", "-v", "error", "-xerror",
                    "-i", str(src_mkv),
                    "-c:v", "libx264", "-preset", preset, "-crf", str(crf), "-threads:v", "2",
                    "-r", "30", "-fps_mode", "cfr", "-pix_fmt", "yuv420p",
                    "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709", "-color_range", "tv",
                    "-movflags", "+faststart", str(out_mp4),
                ]
            else:
                suite = "diverse_project"
                s_iter = div_idx
                iter_seed = seed + 100000 + div_idx
                gen_name = diverse_sources[div_idx % len(diverse_sources)]
                crf = 19 + (div_idx % 8)
                hue_deg = (div_idx * 41) % 360
                dur_s = frames_per_job / 30.0
                cmd = [
                    ff, "-y", "-nostdin", "-v", "error", "-xerror",
                    "-f", "lavfi", "-i", f"{gen_name}=size={width}x{height}:rate=30:duration={dur_s:.6f}",
                    "-frames:v", str(frames_per_job),
                    "-vf", f"hue=h={hue_deg},scale=in_color_matrix=bt709:out_color_matrix=bt709:out_range=tv,format=yuv420p,setsar=1:1",
                    "-c:v", "libx264", "-preset", preset, "-crf", str(crf), "-threads:v", "2",
                    "-r", "30", "-fps_mode", "cfr", "-pix_fmt", "yuv420p",
                    "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709", "-color_range", "tv",
                    "-movflags", "+faststart", str(out_mp4),
                ]

            rc, enc_ns, child_peak_rss_mb, err_tail = _run_ffmpeg_with_rss(cmd, timeout_s=60)
            ok = rc == 0 and out_mp4.is_file() and out_mp4.stat().st_size > 0
            dec_sha = None
            if ok:
                try:
                    dec_sha, _ = _decoded_pixels_sha256(ff, out_mp4, timeout_s=60)
                except Exception as exc:
                    ok = False
                    err_tail = str(exc)

            # Immediately clean per-iteration temporary output to keep disk usage O(1)
            if out_mp4.exists():
                try:
                    out_mp4.unlink()
                except OSError:
                    pass

            temp_bytes_after = _dir_bytes(tmp_dir)
            p_rss_mb = parent_proc.memory_info().rss / (1024.0 * 1024.0)
            open_fds = parent_proc.num_fds() if hasattr(parent_proc, "num_fds") else -1
            now_elapsed = time.monotonic() - t_start
            exp_ms = enc_ns / 1e6

            rec = {
                "seq_index": seq_idx,
                "suite": suite,
                "suite_iteration": s_iter,
                "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                "elapsed_s": round(now_elapsed, 3),
                "seed": iter_seed,
                "generator": gen_name,
                "crf": crf,
                "hue_deg": hue_deg,
                "status": "PASS" if ok else "FAIL",
                "export_ns": enc_ns,
                "export_ms": round(exp_ms, 3),
                "parent_rss_mb": round(p_rss_mb, 3),
                "child_peak_rss_mb": round(child_peak_rss_mb, 3),
                "parent_open_fds": open_fds,
                "temp_dir_bytes_after_cleanup": temp_bytes_after,
                "decoded_pixels_sha256": dec_sha,
                "error": None if ok else err_tail,
            }
            jf.write(json.dumps(rec, ensure_ascii=False) + "\n")
            jf.flush()

            all_ms.append(exp_ms)
            parent_rss_series.append(p_rss_mb)
            child_rss_series.append(child_peak_rss_mb)
            if open_fds >= 0:
                open_fds_series.append(open_fds)

            if is_same:
                same_idx += 1
                same_ms.append(exp_ms)
                if ok and dec_sha:
                    same_hashes.add(dec_sha)
                elif not ok:
                    same_failures += 1
            else:
                div_idx += 1
                div_ms.append(exp_ms)
                if ok and dec_sha:
                    div_hashes.add(dec_sha)
                elif not ok:
                    div_failures += 1

            seq_idx += 1
            if ok:
                consecutive_failures = 0
            else:
                consecutive_failures += 1

            # Safe resource caps check
            if p_rss_mb > max_parent_rss_mb:
                cap_breaches.append({"seq_index": seq_idx - 1, "cap": "max_parent_rss_mb", "observed": round(p_rss_mb, 2), "limit": max_parent_rss_mb})
                aborted_early = True
                break
            if child_peak_rss_mb > max_child_rss_mb:
                cap_breaches.append({"seq_index": seq_idx - 1, "cap": "max_child_rss_mb", "observed": round(child_peak_rss_mb, 2), "limit": max_child_rss_mb})
                aborted_early = True
                break
            if open_fds >= 0 and open_fds > max_open_fds:
                cap_breaches.append({"seq_index": seq_idx - 1, "cap": "max_open_fds", "observed": open_fds, "limit": max_open_fds})
                aborted_early = True
                break
            if consecutive_failures >= max_consecutive_failures:
                cap_breaches.append({"seq_index": seq_idx - 1, "cap": "max_consecutive_failures", "observed": consecutive_failures, "limit": max_consecutive_failures})
                aborted_early = True
                break

    actual_duration_s = time.monotonic() - t_start
    remaining_tmp = [str(p.relative_to(out_dir)) for p in tmp_dir.rglob("*") if p.is_file()]
    total_failures = same_failures + div_failures

    def _latency_summary(vals: list[float]) -> dict[str, Any]:
        s = sorted(vals)
        return {
            "count": len(vals),
            "min_ms": round(s[0], 3) if s else 0.0,
            "p50_ms": round(statistics.median(s), 3) if s else 0.0,
            "p95_ms": round(_percentile(s, 0.95), 3) if s else 0.0,
            "p99_ms": round(_percentile(s, 0.99), 3) if s else 0.0,
            "max_ms": round(s[-1], 3) if s else 0.0,
            "slope_ms_per_1000_iters": round(_ols_slope(vals) * 1000.0, 4),
        }

    passed = (
        not aborted_early
        and len(cap_breaches) == 0
        and total_failures == 0
        and actual_duration_s >= target_duration_s
        and len(same_hashes) == 1
        and (len(div_hashes) >= 2 if div_idx >= 2 else True)
        and len(remaining_tmp) == 0
    )

    summary = {
        "profile": "b10_long_soak_30m" if target_duration_s >= 1800.0 else "b10_soak_custom",
        "started_utc": started_utc,
        "completed_utc": datetime.now(timezone.utc).isoformat(),
        "platform": platform.platform(),
        "python_version": platform.python_version(),
        "source_sha256": src_sha,
        "config": {
            "target_duration_s": target_duration_s,
            "width": width,
            "height": height,
            "frames_per_job": frames_per_job,
            "preset": preset,
            "max_parent_rss_mb": max_parent_rss_mb,
            "max_child_rss_mb": max_child_rss_mb,
            "max_open_fds": max_open_fds,
            "max_consecutive_failures": max_consecutive_failures,
            "seed": seed,
        },
        "reproduction_command": (
            f"python scripts/run_b10_soak.py --output-dir ./b10_soak_out "
            f"--target-duration-s {int(target_duration_s)} --frames-per-job {frames_per_job} --preset {preset}"
        ),
        "actual_duration_s": round(actual_duration_s, 3),
        "total_iterations": seq_idx,
        "same_input_count": same_idx,
        "diverse_project_count": div_idx,
        "total_failures": total_failures,
        "same_input_failures": same_failures,
        "diverse_project_failures": div_failures,
        "failure_rate": round(total_failures / max(1, seq_idx), 6),
        "same_input_unique_hashes_count": len(same_hashes),
        "same_input_hash": next(iter(same_hashes)) if len(same_hashes) == 1 else None,
        "diverse_project_unique_hashes_count": len(div_hashes),
        "latency_same_input": _latency_summary(same_ms),
        "latency_diverse_project": _latency_summary(div_ms),
        "latency_overall": _latency_summary(all_ms),
        "parent_rss_mb": {
            "start": round(parent_rss_series[0], 3) if parent_rss_series else None,
            "end": round(parent_rss_series[-1], 3) if parent_rss_series else None,
            "min": round(min(parent_rss_series), 3) if parent_rss_series else None,
            "max": round(max(parent_rss_series), 3) if parent_rss_series else None,
            "slope_mb_per_1000_iters": round(_ols_slope(parent_rss_series) * 1000.0, 4),
        },
        "child_peak_rss_mb": {
            "min": round(min(child_rss_series), 3) if child_rss_series else None,
            "max": round(max(child_rss_series), 3) if child_rss_series else None,
            "p50": round(statistics.median(child_rss_series), 3) if child_rss_series else None,
            "slope_mb_per_1000_iters": round(_ols_slope(child_rss_series) * 1000.0, 4),
        },
        "parent_open_fds": {
            "min": min(open_fds_series) if open_fds_series else None,
            "max": max(open_fds_series) if open_fds_series else None,
            "start": open_fds_series[0] if open_fds_series else None,
            "end": open_fds_series[-1] if open_fds_series else None,
            "slope_per_1000_iters": round(_ols_slope([float(x) for x in open_fds_series]) * 1000.0, 4),
        },
        "temp_files_remaining_after_run": len(remaining_tmp),
        "remaining_temp_files": remaining_tmp,
        "aborted_early": aborted_early,
        "cap_breaches": cap_breaches,
        "raw_jsonl_path": str(jsonl_path),
        "passed": passed,
    }
    summary_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    return summary_path


def main() -> int:
    ap = argparse.ArgumentParser(description="Run dedicated B10 long-run continuous soak profile")
    ap.add_argument("--output-dir", required=True)
    ap.add_argument("--target-duration-s", type=float, default=1830.0)
    ap.add_argument("--frames-per-job", type=int, default=90)
    ap.add_argument("--preset", default="medium")
    ap.add_argument("--max-parent-rss-mb", type=float, default=512.0)
    ap.add_argument("--max-child-rss-mb", type=float, default=1024.0)
    ap.add_argument("--max-open-fds", type=int, default=256)
    args = ap.parse_args()

    sp = run_b10_soak(
        output_dir=Path(args.output_dir),
        target_duration_s=args.target_duration_s,
        frames_per_job=args.frames_per_job,
        preset=args.preset,
        max_parent_rss_mb=args.max_parent_rss_mb,
        max_child_rss_mb=args.max_child_rss_mb,
        max_open_fds=args.max_open_fds,
    )
    data = json.loads(sp.read_text(encoding="utf-8"))
    print(json.dumps({k: data[k] for k in (
        "profile", "actual_duration_s", "total_iterations", "same_input_count", "diverse_project_count",
        "total_failures", "same_input_unique_hashes_count", "diverse_project_unique_hashes_count",
        "parent_rss_mb", "child_peak_rss_mb", "parent_open_fds", "temp_files_remaining_after_run",
        "cap_breaches", "passed"
    )}, indent=2, ensure_ascii=False))
    return 0 if data["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

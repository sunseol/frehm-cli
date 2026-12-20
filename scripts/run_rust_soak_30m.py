#!/usr/bin/env python3
"""Stage 5B Genuine 30+ Minute Continuous Soak Harness (Engine x Platform):
- Supports:
    1) `rust-macos`        : Standalone macOS Rust release binary (>=1805s continuous soak)
    2) `python-macos`      : Fixed Python reference 65df470 (>=1805s continuous soak)
    3) `rust-linux-docker` : Standalone Linux aarch64 Rust binary inside ZERO-Python
                             Debian 13 (`postgres:16` + `ffmpeg`) `--init` container (>=1805s)
- Measures simultaneous product PID + all recursive descendants RSS in MiB (excluding verifier),
  distinguishing 0 live children from missing samples, tracking failure count, RSS omission count,
  orphan process count, RSS OLS slope, and same-input decoded pixel determinism.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import psutil

REPO_ROOT = Path(__file__).resolve().parents[1]
RUST_MAC_BIN = REPO_ROOT / "rust" / "target" / "release" / "frehm"
RUST_LINUX_BIN_ENV = os.environ.get("FREHM_RUST_LINUX_BIN")
PY_REF_ROOT = Path(os.environ.get("FREHM_PY_REF_ROOT", "/tmp/frehm_ref_65df470"))
PY_REF_BIN = PY_REF_ROOT / ".venv_ref" / "bin" / "python"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _ols_slope(vals: list[float]) -> float:
    n = len(vals)
    if n < 2:
        return 0.0
    xm = (n - 1) / 2.0
    ym = sum(vals) / n
    num = sum((i - xm) * (v - ym) for i, v in enumerate(vals))
    den = sum((i - xm) ** 2 for i in range(n))
    return num / den if den > 0 else 0.0


def _pct(vals: list[float], p: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    return s[min(len(s) - 1, max(0, int(round(p * (len(s) - 1)))))]


def _decoded_video_sha256(media: Path) -> str:
    ff = shutil.which("ffmpeg") or "ffmpeg"
    p = subprocess.run(
        [ff, "-v", "error", "-i", str(media), "-map", "0:v:0", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        capture_output=True,
        check=True,
        timeout=60,
    )
    return hashlib.sha256(p.stdout).hexdigest()


class _TreeMonitor:
    def __init__(self, pid: int, interval_s: float = 0.015) -> None:
        self.pid = pid
        self.interval_s = interval_s
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.samples = 0
        self.peak_tree_rss_b = 0
        self.peak_root_rss_b = 0
        self.peak_children_rss_b = 0
        self.max_live_children = 0
        self._cpu: dict[int, float] = {}

    def _sample_once(self) -> None:
        try:
            root = psutil.Process(self.pid)
            r_rss = root.memory_info().rss
            ct = root.cpu_times()
            self._cpu[self.pid] = ct.user + ct.system
        except psutil.Error:
            return
        c_rss = 0
        c_cnt = 0
        try:
            for ch in root.children(recursive=True):
                try:
                    c_rss += ch.memory_info().rss
                    c_cnt += 1
                    cct = ch.cpu_times()
                    self._cpu[ch.pid] = cct.user + cct.system
                except psutil.Error:
                    pass
        except psutil.Error:
            pass
        self.samples += 1
        tot = r_rss + c_rss
        if tot > self.peak_tree_rss_b:
            self.peak_tree_rss_b = tot
        if r_rss > self.peak_root_rss_b:
            self.peak_root_rss_b = r_rss
        if c_rss > self.peak_children_rss_b:
            self.peak_children_rss_b = c_rss
        if c_cnt > self.max_live_children:
            self.max_live_children = c_cnt

    def start(self) -> None:
        self._sample_once()
        def _loop() -> None:
            while not self._stop.is_set():
                self._sample_once()
                self._stop.wait(self.interval_s)
        self._thread = threading.Thread(target=_loop, daemon=True)
        self._thread.start()

    def stop(self) -> dict[str, Any]:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        return {
            "rss_samples": self.samples,
            "rss_measurement_status": "measured" if self.samples > 0 else "omitted",
            "peak_tree_rss_mib": round(self.peak_tree_rss_b / (1024.0 * 1024.0), 3),
            "peak_root_rss_mib": round(self.peak_root_rss_b / (1024.0 * 1024.0), 3),
            "peak_children_rss_mib": round(self.peak_children_rss_b / (1024.0 * 1024.0), 3),
            "max_live_children": self.max_live_children,
            "tree_cpu_s": round(sum(self._cpu.values()), 4),
        }


def _safe_getpgid(pid: int) -> int:
    try:
        return os.getpgid(pid)
    except OSError:
        return -1


def _run_monitored(argv: list[str], cwd: Path, env: dict[str, str], timeout_s: float = 120.0) -> dict[str, Any]:
    t0 = time.perf_counter()
    proc = subprocess.Popen(
        argv, cwd=str(cwd), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        start_new_session=True, env=env,
    )
    pgid = _safe_getpgid(proc.pid)
    mon = _TreeMonitor(proc.pid)
    mon.start()
    try:
        stdout, stderr = proc.communicate(timeout=timeout_s)
        rc = proc.returncode
    except subprocess.TimeoutExpired:
        proc.kill()
        stdout, stderr = proc.communicate()
        rc = -9
    rss = mon.stop()
    wall_s = round(time.perf_counter() - t0, 4)

    orphans: list[int] = []
    if pgid > 0:
        for p in psutil.process_iter(["pid", "status"]):
            try:
                if _safe_getpgid(p.pid) == pgid and p.info.get("status") != psutil.STATUS_ZOMBIE:
                    orphans.append(p.pid)
            except psutil.Error:
                pass
    parsed = None
    try:
        parsed = json.loads(stdout)
    except Exception:
        pass
    return {
        "ok": bool(rc == 0 and isinstance(parsed, dict) and parsed.get("ok") is True),
        "rc": rc,
        "wall_s": wall_s,
        "json": parsed,
        "stderr_tail": stderr[-200:] if stderr else "",
        "orphan_pids": orphans,
        **rss,
    }


def _run_host_soak(engine: str, min_duration_s: float, out_dir: Path, rust_bin: Path | None = None) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    if engine == "rust-macos":
        rbin = (rust_bin or RUST_MAC_BIN).resolve()
        assert rbin.is_file(), f"Missing Rust binary: {rbin}"
        argv_prefix = [str(rbin)]
        env = os.environ.copy()
        env.pop("PYTHONPATH", None)
        env.pop("VIRTUAL_ENV", None)
        exe_path = str(rbin)
        exe_sha = _sha256_file(rbin)
    elif engine == "python-macos":
        argv_prefix = [str(PY_REF_BIN), "-m", "frehm.cli"]
        env = os.environ.copy()
        env["PYTHONPATH"] = str((PY_REF_ROOT / "src").resolve())
        exe_path = str(PY_REF_BIN.resolve())
        exe_sha = "python-ref-65df470ad584056e6fa2f9e6cfa19c648397cd75"
    else:
        raise ValueError(engine)

    work = Path(tempfile.mkdtemp(prefix=f"frehm_soak_{engine}_"))
    jsonl_path = out_dir / "iterations.jsonl"
    ff = shutil.which("ffmpeg") or "ffmpeg"
    try:
        # Build clean fixtures once (1280x720@30fps 4s clip, RGBA overlay, stereo BGM WAV)
        src_vid = work / "src_hd_4s.mp4"
        subprocess.run(
            [ff, "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30:duration=4",
             "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=4",
             "-c:v", "libx264", "-preset", "ultrafast", "-g", "30", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k", str(src_vid)],
            check=True,
        )
        bgm_wav = work / "bgm_4s.wav"
        subprocess.run(
            [ff, "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=220:sample_rate=48000:duration=4",
             "-ac", "2", "-c:a", "pcm_s16le", str(bgm_wav)],
            check=True,
        )
        badge_png = work / "badge.png"
        subprocess.run(
            [ff, "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=0xE04050:s=160x64:d=0.1", "-frames:v", "1", str(badge_png)],
            check=True,
        )

        # Static same-input project for determinism verification across the whole 30m soak
        same_proj = work / "same_proj.json"
        assert _run_monitored([*argv_prefix, "init", str(same_proj), "--width", "1280", "--height", "720", "--fps", "30/1"], work, env)["ok"]
        same_cmds = [
            {"op": "add_asset", "id": "v", "kind": "video", "path": str(src_vid)},
            {"op": "add_asset", "id": "im", "kind": "image", "path": str(badge_png)},
            {"op": "add_asset", "id": "au", "kind": "audio", "path": str(bgm_wav)},
            {"op": "add_track", "id": "tv", "kind": "video", "z_index": 0},
            {"op": "add_track", "id": "ti", "kind": "image", "z_index": 2},
            {"op": "add_track", "id": "ts", "kind": "subtitle", "z_index": 5},
            {"op": "add_track", "id": "ta", "kind": "audio", "z_index": 0},
            {"op": "add_clip", "track_id": "tv", "clip": {"id": "cv", "asset_id": "v", "timeline_start": 0, "duration": 120, "source_in": 0, "source_out": 120, "audio_muted": False}},
            {"op": "add_image", "track_id": "ti", "clip": {"id": "ci", "asset_id": "im", "timeline_start": 0, "duration": 120, "x": 40, "y": 40}},
            {"op": "add_subtitle", "track_id": "ts", "clip": {"id": "cs", "text": "30분 연속 소크 결정성 검증", "timeline_start": 0, "duration": 120, "x": 640, "y": 640, "anchor": "center", "font_size": 30}},
            {"op": "add_audio", "track_id": "ta", "clip": {"id": "ca", "asset_id": "au", "timeline_start": 0, "duration": 120, "gain_db": -12.0}},
        ]
        assert _run_monitored([*argv_prefix, "edit", str(same_proj), "--expected-revision", "0", "--commands", json.dumps(same_cmds, ensure_ascii=False)], work, env)["ok"]

        # Persistent cached project for partial edit iterations
        cache_proj = work / "cache_proj.json"
        shutil.copy2(same_proj, cache_proj)
        cache_dir = work / "soak_cache"
        warm_mp4 = work / "warm.mp4"
        assert _run_monitored([*argv_prefix, "render", str(cache_proj), "--output", str(warm_mp4), "--cache-dir", str(cache_dir), "--chunk-frames", "60", "--preset", "veryfast", "--crf", "23"], work, env)["ok"]
        warm_mp4.unlink(missing_ok=True)
        cache_rev = 1

        started_utc = datetime.now(timezone.utc).isoformat()
        t_start = time.monotonic()
        iter_idx = 0
        failures = 0
        rss_omissions = 0
        total_orphans = 0
        same_input_hashes: set[str] = set()
        same_input_hash_verified_count = 0
        all_rss: list[float] = []
        all_walls: list[float] = []
        mode_counts = {"same_input_cfr": 0, "diverse_korean_edit": 0, "cached_partial_edit": 0}

        with jsonl_path.open("w", encoding="utf-8") as jf:
            while (time.monotonic() - t_start) < min_duration_s:
                mode_sel = iter_idx % 3
                if mode_sel == 0:
                    mode = "same_input_cfr"
                    out_mp4 = work / f"same_{iter_idx}.mp4"
                    r = _run_monitored(
                        [*argv_prefix, "render", str(same_proj), "--output", str(out_mp4), "--no-cache", "--preset", "veryfast", "--crf", "23"],
                        work, env,
                    )
                    det_sha = None
                    if r["ok"] and out_mp4.is_file():
                        # Hash decoded video every 10th same_input iter (plus iter 0) to keep soak fast while proving determinism
                        if mode_counts[mode] == 0 or mode_counts[mode] % 10 == 0:
                            det_sha = _decoded_video_sha256(out_mp4)
                            same_input_hashes.add(det_sha)
                            same_input_hash_verified_count += 1
                    out_mp4.unlink(missing_ok=True)
                elif mode_sel == 1:
                    mode = "diverse_korean_edit"
                    dp = work / f"div_{iter_idx}.json"
                    shutil.copy2(same_proj, dp)
                    dx = ((iter_idx % 7) - 3) * 8
                    re_ed = _run_monitored(
                        [*argv_prefix, "edit", str(dp), "--expected-revision", "1", "--commands",
                         json.dumps([
                             {"op": "edit_subtitle", "clip_id": "cs", "text": f"소크 반복 #{iter_idx} 한글 검증"},
                             {"op": "move_clip", "clip_id": "ci", "dx": dx, "dy": 0},
                         ], ensure_ascii=False)],
                        work, env,
                    )
                    out_mp4 = work / f"div_{iter_idx}.mp4"
                    r = _run_monitored(
                        [*argv_prefix, "render", str(dp), "--output", str(out_mp4), "--no-cache", "--preset", "veryfast", "--crf", str(21 + (iter_idx % 5))],
                        work, env,
                    )
                    r["ok"] = bool(re_ed["ok"] and r["ok"] and out_mp4.is_file())
                    out_mp4.unlink(missing_ok=True)
                    dp.unlink(missing_ok=True)
                    det_sha = None
                else:
                    mode = "cached_partial_edit"
                    # Edit subtitle active only in chunk 1 (frames 60..120) on first partial edit, or update chunk 1 subtitle text
                    re_ed = _run_monitored(
                        [*argv_prefix, "edit", str(cache_proj), "--expected-revision", str(cache_rev), "--commands",
                         json.dumps([{"op": "update_clip", "clip_id": "cs", "patch": {"timeline_start": 60, "duration": 60, "text": f"부분 캐시 #{iter_idx}"}}], ensure_ascii=False)],
                        work, env,
                    )
                    if re_ed["ok"]:
                        cache_rev += 1
                    out_mp4 = work / f"part_{iter_idx}.mp4"
                    r = _run_monitored(
                        [*argv_prefix, "render", str(cache_proj), "--output", str(out_mp4), "--cache-dir", str(cache_dir), "--chunk-frames", "60", "--preset", "veryfast", "--crf", "23"],
                        work, env,
                    )
                    # Keep cache bounded every 120 partial iterations so disk doesn't grow unbounded
                    if mode_counts[mode] > 0 and mode_counts[mode] % 120 == 0:
                        _run_monitored([*argv_prefix, "cache", "clear", "--cache-dir", str(cache_dir)], work, env)
                    r["ok"] = bool(re_ed["ok"] and r["ok"] and out_mp4.is_file())
                    out_mp4.unlink(missing_ok=True)
                    det_sha = None

                mode_counts[mode] += 1
                if not r["ok"]:
                    failures += 1
                if r["rss_measurement_status"] != "measured":
                    rss_omissions += 1
                total_orphans += len(r["orphan_pids"])
                all_rss.append(r["peak_tree_rss_mib"])
                all_walls.append(r["wall_s"])

                rec = {
                    "iter": iter_idx,
                    "elapsed_s": round(time.monotonic() - t_start, 2),
                    "mode": mode,
                    "ok": r["ok"],
                    "wall_s": r["wall_s"],
                    "peak_tree_rss_mib": r["peak_tree_rss_mib"],
                    "peak_root_rss_mib": r["peak_root_rss_mib"],
                    "peak_children_rss_mib": r["peak_children_rss_mib"],
                    "max_live_children": r["max_live_children"],
                    "rss_samples": r["rss_samples"],
                    "rss_measurement_status": r["rss_measurement_status"],
                    "tree_cpu_s": r["tree_cpu_s"],
                    "orphan_count": len(r["orphan_pids"]),
                    "chunks_reused": (r.get("json") or {}).get("chunks_reused"),
                    "decoded_video_sha256": det_sha,
                }
                jf.write(json.dumps(rec, ensure_ascii=False) + "\n")
                if iter_idx % 50 == 0:
                    jf.flush()
                    print(
                        f"[Soak {engine}] iter={iter_idx} elapsed={rec['elapsed_s']:.0f}s/{min_duration_s:.0f}s "
                        f"fails={failures} rss_omit={rss_omissions} orphans={total_orphans} "
                        f"med_rss={statistics.median(all_rss):.1f}MiB",
                        flush=True,
                    )
                iter_idx += 1

        total_elapsed = round(time.monotonic() - t_start, 2)
        summary = {
            "ok": bool(
                total_elapsed >= 1800.0
                and iter_idx >= 50
                and failures == 0
                and rss_omissions == 0
                and total_orphans == 0
                and len(same_input_hashes) == 1
            ),
            "engine": engine,
            "executable_path": exe_path,
            "binary_sha256": exe_sha,
            "started_at_utc": started_utc,
            "finished_at_utc": datetime.now(timezone.utc).isoformat(),
            "total_duration_s": total_elapsed,
            "total_iterations": iter_idx,
            "mode_counts": mode_counts,
            "failures": failures,
            "rss_omissions": rss_omissions,
            "total_orphans": total_orphans,
            "same_input_total_iters": mode_counts["same_input_cfr"],
            "same_input_hash_verified_count": same_input_hash_verified_count,
            "same_input_unique_decoded_hashes": sorted(same_input_hashes),
            "same_input_deterministic": len(same_input_hashes) == 1 and same_input_hash_verified_count >= 1,
            "wall_s_median": round(statistics.median(all_walls), 4),
            "wall_s_p95": round(_pct(all_walls, 0.95), 4),
            "tree_rss_mib_min": round(min(all_rss), 2),
            "tree_rss_mib_median": round(statistics.median(all_rss), 2),
            "tree_rss_mib_p95": round(_pct(all_rss, 0.95), 2),
            "tree_rss_mib_max": round(max(all_rss), 2),
            "tree_rss_slope_mib_per_iter": round(_ols_slope(all_rss), 6),
            "iterations_jsonl": str(jsonl_path),
        }
        (out_dir / "soak_30m_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[Soak {engine}] DONE: ok={summary['ok']} dur={total_elapsed}s iters={iter_idx} fails={failures} rss_max={summary['tree_rss_mib_max']}MiB slope={summary['tree_rss_slope_mib_per_iter']}", flush=True)
        return summary
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _run_linux_docker_soak(min_duration_s: float, out_dir: Path, rust_bin: Path | None = None) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    candidate = rust_bin or (Path(RUST_LINUX_BIN_ENV) if RUST_LINUX_BIN_ENV else None)
    if candidate is None:
        raise ValueError("rust-linux-docker soak requires --rust-bin <path-to-frehm-linux-aarch64> or FREHM_RUST_LINUX_BIN")
    linux_bin = candidate.resolve()
    assert linux_bin.is_file(), f"Missing Linux binary: {linux_bin}"
    linux_sha = _sha256_file(linux_bin)

    # Pure POSIX bash + /proc RSS sampler inside ZERO-Python Debian 13 (`postgres:16` + `ffmpeg`) `--init` container!
    container_script = r"""
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq --no-install-recommends ffmpeg procps >/dev/null

if command -v python3 >/dev/null 2>&1 || command -v python >/dev/null 2>&1; then
  echo "ERROR: Python present in Linux soak container!"
  exit 99
fi

cp /pkg/frehm-linux-aarch64 /usr/local/bin/frehm
chmod +x /usr/local/bin/frehm

W=/tmp/soak_work
mkdir -p "$W"
cd "$W"

ffmpeg -y -v error -f lavfi -i testsrc2=size=1280x720:rate=30:duration=4 \
  -f lavfi -i sine=frequency=440:sample_rate=48000:duration=4 \
  -c:v libx264 -preset ultrafast -g 30 -pix_fmt yuv420p -c:a aac -b:a 128k "$W/src.mp4"
ffmpeg -y -v error -f lavfi -i sine=frequency=220:sample_rate=48000:duration=4 \
  -ac 2 -c:a pcm_s16le "$W/bgm.wav"
ffmpeg -y -v error -f lavfi -i color=c=0xE04050:s=160x64:d=0.1 -frames:v 1 "$W/badge.png"

frehm init "$W/same.json" --width 1280 --height 720 --fps 30/1 >/dev/null
frehm edit "$W/same.json" --expected-revision 0 --commands "[
  {\"op\":\"add_asset\",\"id\":\"v\",\"kind\":\"video\",\"path\":\"$W/src.mp4\"},
  {\"op\":\"add_asset\",\"id\":\"im\",\"kind\":\"image\",\"path\":\"$W/badge.png\"},
  {\"op\":\"add_asset\",\"id\":\"au\",\"kind\":\"audio\",\"path\":\"$W/bgm.wav\"},
  {\"op\":\"add_track\",\"id\":\"tv\",\"kind\":\"video\",\"z_index\":0},
  {\"op\":\"add_track\",\"id\":\"ti\",\"kind\":\"image\",\"z_index\":2},
  {\"op\":\"add_track\",\"id\":\"ts\",\"kind\":\"subtitle\",\"z_index\":5},
  {\"op\":\"add_track\",\"id\":\"ta\",\"kind\":\"audio\",\"z_index\":0},
  {\"op\":\"add_clip\",\"track_id\":\"tv\",\"clip\":{\"id\":\"cv\",\"asset_id\":\"v\",\"timeline_start\":0,\"duration\":120,\"source_in\":0,\"source_out\":120,\"audio_muted\":false}},
  {\"op\":\"add_image\",\"track_id\":\"ti\",\"clip\":{\"id\":\"ci\",\"asset_id\":\"im\",\"timeline_start\":0,\"duration\":120,\"x\":40,\"y\":40}},
  {\"op\":\"add_subtitle\",\"track_id\":\"ts\",\"clip\":{\"id\":\"cs\",\"text\":\"Linux 30분 연속 소크 결정성\",\"timeline_start\":0,\"duration\":120,\"x\":640,\"y\":640,\"anchor\":\"center\",\"font_size\":30}},
  {\"op\":\"add_audio\",\"track_id\":\"ta\",\"clip\":{\"id\":\"ca\",\"asset_id\":\"au\",\"timeline_start\":0,\"duration\":120,\"gain_db\":-12.0}}
]" >/dev/null

cp "$W/same.json" "$W/cache_proj.json"
frehm render "$W/cache_proj.json" --output "$W/warm.mp4" --cache-dir "$W/soak_cache" --chunk-frames 60 --preset veryfast --crf 23 >/dev/null
rm -f "$W/warm.mp4"

# Helper: sample simultaneous root + recursive children VmRSS (kB) from /proc while PID runs
run_measured_frehm() {
  local out_json="$1"
  shift
  local t0_ns=$(date +%s%N)
  frehm "$@" >"$out_json" 2>"$W/last.err" &
  local pid=$!
  local samples=0
  local peak_kb=0
  local max_ch=0
  while kill -0 "$pid" 2>/dev/null; do
    # Gather root + direct/recursive children RSS simultaneously via ps (atomic snapshot)
    local snap
    snap=$(ps -eo pid=,ppid=,rss= 2>/dev/null | awk -v r="$pid" '
      { ppid[$1]=$2; rss[$1]=$3; all[$1]=1 }
      END {
        if (!(r in all)) { print "0 0 0"; exit }
        in_tree[r]=1
        changed=1
        while (changed) {
          changed=0
          for (p in all) {
            if (!(p in in_tree) && (ppid[p] in in_tree)) { in_tree[p]=1; changed=1 }
          }
        }
        tot=0; cnt=0
        for (p in in_tree) { tot += rss[p]; if (p != r) cnt++ }
        print "1 " tot " " cnt
      }')
    local ok_s kb_s ch_s
    read -r ok_s kb_s ch_s <<< "$snap"
    if [ "${ok_s:-0}" = "1" ]; then
      samples=$((samples + 1))
      if [ "$kb_s" -gt "$peak_kb" ]; then peak_kb="$kb_s"; fi
      if [ "$ch_s" -gt "$max_ch" ]; then max_ch="$ch_s"; fi
    fi
    sleep 0.03
  done
  local rc=0
  wait "$pid" || rc=$?
  local t1_ns=$(date +%s%N)
  local wall_ms=$(( (t1_ns - t0_ns) / 1000000 ))
  # Check orphan frehm/ffmpeg processes (must be 0!)
  local orphans
  orphans=$( (ps -eo comm= | grep -E '^(frehm|ffmpeg)$' || true) | wc -l | tr -d ' ')
  LAST_RC="$rc"
  LAST_WALL_MS="$wall_ms"
  LAST_PEAK_KB="$peak_kb"
  LAST_SAMPLES="$samples"
  LAST_MAX_CH="$max_ch"
  LAST_ORPHANS="$orphans"
}

JSONL=/out/iterations.jsonl
: > "$JSONL"
START_S=$(date +%s)
MIN_S="${MIN_DURATION_S:-1805}"
ITER=0
CACHE_REV=1
SAME_CNT=0
PART_CNT=0

while true; do
  NOW_S=$(date +%s)
  ELAPSED=$((NOW_S - START_S))
  if [ "$ELAPSED" -ge "$MIN_S" ]; then
    break
  fi
  MOD=$((ITER % 3))
  DET_SHA=""
  OK=1
  if [ "$MOD" -eq 0 ]; then
    MODE="same_input_cfr"
    run_measured_frehm "$W/out.json" render "$W/same.json" --output "$W/out.mp4" --no-cache --preset veryfast --crf 23
    if [ "$LAST_RC" -ne 0 ] || [ ! -s "$W/out.mp4" ] || ! grep -q '"ok": true' "$W/out.json"; then OK=0; fi
    if [ "$OK" -eq 1 ] && [ $((SAME_CNT % 10)) -eq 0 ]; then
      DET_SHA=$(ffmpeg -v error -i "$W/out.mp4" -map 0:v:0 -f rawvideo -pix_fmt rgb24 - | sha256sum | awk '{print $1}')
    fi
    rm -f "$W/out.mp4"
    SAME_CNT=$((SAME_CNT + 1))
  elif [ "$MOD" -eq 1 ]; then
    MODE="diverse_korean_edit"
    cp "$W/same.json" "$W/div.json"
    DX=$(( ((ITER % 7) - 3) * 8 ))
    frehm edit "$W/div.json" --expected-revision 1 --commands "[{\"op\":\"edit_subtitle\",\"clip_id\":\"cs\",\"text\":\"Linux 소크 #$ITER\"},{\"op\":\"move_clip\",\"clip_id\":\"ci\",\"dx\":$DX,\"dy\":0}]" >/dev/null || OK=0
    CRF=$((21 + (ITER % 5)))
    run_measured_frehm "$W/out.json" render "$W/div.json" --output "$W/div.mp4" --no-cache --preset veryfast --crf "$CRF"
    if [ "$LAST_RC" -ne 0 ] || [ ! -s "$W/div.mp4" ] || ! grep -q '"ok": true' "$W/out.json"; then OK=0; fi
    rm -f "$W/div.mp4" "$W/div.json"
  else
    MODE="cached_partial_edit"
    if frehm edit "$W/cache_proj.json" --expected-revision "$CACHE_REV" --commands "[{\"op\":\"update_clip\",\"clip_id\":\"cs\",\"patch\":{\"timeline_start\":60,\"duration\":60,\"text\":\"Linux 부분캐시 #$ITER\"}}]" >/dev/null; then
      CACHE_REV=$((CACHE_REV + 1))
    else
      OK=0
    fi
    run_measured_frehm "$W/out.json" render "$W/cache_proj.json" --output "$W/part.mp4" --cache-dir "$W/soak_cache" --chunk-frames 60 --preset veryfast --crf 23
    if [ "$LAST_RC" -ne 0 ] || [ ! -s "$W/part.mp4" ] || ! grep -q '"ok": true' "$W/out.json"; then OK=0; fi
    rm -f "$W/part.mp4"
    PART_CNT=$((PART_CNT + 1))
    if [ $((PART_CNT % 120)) -eq 0 ]; then
      frehm cache clear --cache-dir "$W/soak_cache" >/dev/null || true
    fi
  fi
  NOW_E=$(($(date +%s) - START_S))
  echo "{\"iter\":$ITER,\"elapsed_s\":$NOW_E,\"mode\":\"$MODE\",\"ok\":$([ "$OK" -eq 1 ] && echo true || echo false),\"wall_ms\":$LAST_WALL_MS,\"peak_tree_rss_kb\":$LAST_PEAK_KB,\"rss_samples\":$LAST_SAMPLES,\"max_live_children\":$LAST_MAX_CH,\"orphan_count\":$LAST_ORPHANS,\"decoded_video_sha256\":\"$DET_SHA\"}" >> "$JSONL"
  if [ $((ITER % 50)) -eq 0 ]; then
    echo "[Soak rust-linux-docker] iter=$ITER elapsed=${NOW_E}s/${MIN_S}s ok=$OK rss_kb=$LAST_PEAK_KB samples=$LAST_SAMPLES orphans=$LAST_ORPHANS"
  fi
  ITER=$((ITER + 1))
done
echo "LINUX_SOAK_COMPLETE elapsed=$(($(date +%s) - START_S)) iters=$ITER"
"""
    started_utc = datetime.now(timezone.utc).isoformat()
    t0 = time.monotonic()
    p = subprocess.run(
        [
            "docker", "run", "--rm", "--init",
            "-e", f"MIN_DURATION_S={int(min_duration_s)}",
            "-v", f"{linux_bin.parent}:/pkg:ro",
            "-e", f"RUST_BIN_NAME={linux_bin.name}",
            "-v", f"{out_dir.resolve()}:/out",
            "postgres:16",
            "bash", "-lc", container_script.replace("/pkg/frehm-linux-aarch64", '/pkg/${RUST_BIN_NAME}'),
        ],
        capture_output=False,
        text=True,
        timeout=int(min_duration_s) + 600,
    )
    assert p.returncode == 0, f"Linux Docker soak failed rc={p.returncode}"
    total_elapsed = round(time.monotonic() - t0, 2)

    jsonl_path = out_dir / "iterations.jsonl"
    rows = [json.loads(line) for line in jsonl_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    failures = sum(1 for r in rows if not r["ok"])
    rss_omissions = sum(1 for r in rows if r["rss_samples"] <= 0)
    total_orphans = sum(int(r["orphan_count"]) for r in rows)
    hashes = sorted({r["decoded_video_sha256"] for r in rows if r.get("decoded_video_sha256")})
    same_input_hash_verified_count = sum(1 for r in rows if r.get("decoded_video_sha256"))
    rss_mibs = [round(r["peak_tree_rss_kb"] / 1024.0, 3) for r in rows]
    walls = [round(r["wall_ms"] / 1000.0, 4) for r in rows]
    modes = {}
    for r in rows:
        modes[r["mode"]] = modes.get(r["mode"], 0) + 1

    summary = {
        "ok": bool(
            total_elapsed >= 1800.0
            and len(rows) >= 50
            and failures == 0
            and rss_omissions == 0
            and total_orphans == 0
            and len(hashes) == 1
            and same_input_hash_verified_count >= 1
        ),
        "engine": "rust-linux-docker",
        "container_image": "postgres:16 (Debian 13 trixie + ffmpeg only, zero python)",
        "executable_path": str(linux_bin),
        "binary_sha256": linux_sha,
        "started_at_utc": started_utc,
        "finished_at_utc": datetime.now(timezone.utc).isoformat(),
        "total_duration_s": total_elapsed,
        "total_iterations": len(rows),
        "mode_counts": modes,
        "failures": failures,
        "rss_omissions": rss_omissions,
        "total_orphans": total_orphans,
        "same_input_total_iters": modes.get("same_input_cfr", 0),
        "same_input_hash_verified_count": same_input_hash_verified_count,
        "same_input_unique_decoded_hashes": hashes,
        "same_input_deterministic": len(hashes) == 1 and same_input_hash_verified_count >= 1,
        "wall_s_median": round(statistics.median(walls), 4),
        "wall_s_p95": round(_pct(walls, 0.95), 4),
        "tree_rss_mib_min": round(min(rss_mibs), 2),
        "tree_rss_mib_median": round(statistics.median(rss_mibs), 2),
        "tree_rss_mib_p95": round(_pct(rss_mibs, 0.95), 2),
        "tree_rss_mib_max": round(max(rss_mibs), 2),
        "tree_rss_slope_mib_per_iter": round(_ols_slope(rss_mibs), 6),
        "iterations_jsonl": str(jsonl_path),
    }
    (out_dir / "soak_30m_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[Soak rust-linux-docker] DONE: ok={summary['ok']} dur={total_elapsed}s iters={len(rows)} fails={failures} rss_max={summary['tree_rss_mib_max']}MiB slope={summary['tree_rss_slope_mib_per_iter']}", flush=True)
    return summary


def _run_python_linux_docker_soak(min_duration_s: float, out_dir: Path) -> dict[str, Any]:
    """Run fixed Python reference 65df470 inside Linux Docker --init (`frehm-oss-compare:local`) for >=1805s."""
    out_dir.mkdir(parents=True, exist_ok=True)
    ref_commit = "65df470ad584056e6fa2f9e6cfa19c648397cd75"
    ref_tar = out_dir / "_pyref_65df470.tar"
    subprocess.run(
        ["git", "-C", str(REPO_ROOT), "archive", "--format=tar", "-o", str(ref_tar), ref_commit],
        check=True,
    )

    container_script = r"""
set -euo pipefail
mkdir -p /tmp/pyref
tar -xf /out/_pyref_65df470.tar -C /tmp/pyref
python3 -m venv /tmp/py_soak_venv
/tmp/py_soak_venv/bin/pip install -q -r /tmp/pyref/requirements.lock
PY=/tmp/py_soak_venv/bin/python
export PYTHONPATH=/tmp/pyref/src

W=/tmp/soak_work
mkdir -p "$W"
cd "$W"

ffmpeg -y -v error -f lavfi -i testsrc2=size=1280x720:rate=30:duration=4 \
  -f lavfi -i sine=frequency=440:sample_rate=48000:duration=4 \
  -c:v libx264 -preset ultrafast -g 30 -pix_fmt yuv420p -c:a aac -b:a 128k "$W/src.mp4"
ffmpeg -y -v error -f lavfi -i sine=frequency=220:sample_rate=48000:duration=4 \
  -ac 2 -c:a pcm_s16le "$W/bgm.wav"
ffmpeg -y -v error -f lavfi -i color=c=0xE04050:s=160x64:d=0.1 -frames:v 1 "$W/badge.png"

"$PY" -m frehm.cli init "$W/same.json" --width 1280 --height 720 --fps 30/1 >/dev/null
"$PY" -m frehm.cli edit "$W/same.json" --expected-revision 0 --commands "[
  {\"op\":\"add_asset\",\"id\":\"v\",\"kind\":\"video\",\"path\":\"$W/src.mp4\"},
  {\"op\":\"add_asset\",\"id\":\"im\",\"kind\":\"image\",\"path\":\"$W/badge.png\"},
  {\"op\":\"add_asset\",\"id\":\"au\",\"kind\":\"audio\",\"path\":\"$W/bgm.wav\"},
  {\"op\":\"add_track\",\"id\":\"tv\",\"kind\":\"video\",\"z_index\":0},
  {\"op\":\"add_track\",\"id\":\"ti\",\"kind\":\"image\",\"z_index\":2},
  {\"op\":\"add_track\",\"id\":\"ts\",\"kind\":\"subtitle\",\"z_index\":5},
  {\"op\":\"add_track\",\"id\":\"ta\",\"kind\":\"audio\",\"z_index\":0},
  {\"op\":\"add_clip\",\"track_id\":\"tv\",\"clip\":{\"id\":\"cv\",\"asset_id\":\"v\",\"timeline_start\":0,\"duration\":120,\"source_in\":0,\"source_out\":120,\"audio_muted\":false}},
  {\"op\":\"add_image\",\"track_id\":\"ti\",\"clip\":{\"id\":\"ci\",\"asset_id\":\"im\",\"timeline_start\":0,\"duration\":120,\"x\":40,\"y\":40}},
  {\"op\":\"add_subtitle\",\"track_id\":\"ts\",\"clip\":{\"id\":\"cs\",\"text\":\"Linux Python 30분 연속 소크 결정성\",\"timeline_start\":0,\"duration\":120,\"x\":640,\"y\":640,\"anchor\":\"center\",\"font_size\":30}},
  {\"op\":\"add_audio\",\"track_id\":\"ta\",\"clip\":{\"id\":\"ca\",\"asset_id\":\"au\",\"timeline_start\":0,\"duration\":120,\"gain_db\":-12.0}}
]" >/dev/null

cp "$W/same.json" "$W/cache_proj.json"
"$PY" -m frehm.cli render "$W/cache_proj.json" --output "$W/warm.mp4" --cache-dir "$W/soak_cache" --chunk-frames 60 --preset veryfast --crf 23 >/dev/null
rm -f "$W/warm.mp4"

run_measured_py() {
  local out_json="$1"
  shift
  local t0_ns=$(date +%s%N)
  "$PY" -m frehm.cli "$@" >"$out_json" 2>"$W/last.err" &
  local pid=$!
  local samples=0
  local peak_kb=0
  local max_ch=0
  while kill -0 "$pid" 2>/dev/null; do
    local snap
    snap=$(ps -eo pid=,ppid=,rss= 2>/dev/null | awk -v r="$pid" '
      { ppid[$1]=$2; rss[$1]=$3; all[$1]=1 }
      END {
        if (!(r in all)) { print "0 0 0"; exit }
        in_tree[r]=1
        changed=1
        while (changed) {
          changed=0
          for (p in all) {
            if (!(p in in_tree) && (ppid[p] in in_tree)) { in_tree[p]=1; changed=1 }
          }
        }
        tot=0; cnt=0
        for (p in in_tree) { tot += rss[p]; if (p != r) cnt++ }
        print "1 " tot " " cnt
      }')
    local ok_s kb_s ch_s
    read -r ok_s kb_s ch_s <<< "$snap"
    if [ "${ok_s:-0}" = "1" ]; then
      samples=$((samples + 1))
      if [ "$kb_s" -gt "$peak_kb" ]; then peak_kb="$kb_s"; fi
      if [ "$ch_s" -gt "$max_ch" ]; then max_ch="$ch_s"; fi
    fi
    sleep 0.03
  done
  local rc=0
  wait "$pid" || rc=$?
  local t1_ns=$(date +%s%N)
  local wall_ms=$(( (t1_ns - t0_ns) / 1000000 ))
  local orphans
  orphans=$( (ps -eo comm=,args= | grep -E '(frehm\.cli|ffmpeg)' | grep -v grep || true) | wc -l | tr -d ' ')
  LAST_RC="$rc"
  LAST_WALL_MS="$wall_ms"
  LAST_PEAK_KB="$peak_kb"
  LAST_SAMPLES="$samples"
  LAST_MAX_CH="$max_ch"
  LAST_ORPHANS="$orphans"
}

JSONL=/out/iterations.jsonl
: > "$JSONL"
START_S=$(date +%s)
MIN_S="${MIN_DURATION_S:-1805}"
ITER=0
CACHE_REV=1
SAME_CNT=0
PART_CNT=0

while true; do
  NOW_S=$(date +%s)
  ELAPSED=$((NOW_S - START_S))
  if [ "$ELAPSED" -ge "$MIN_S" ]; then
    break
  fi
  MOD=$((ITER % 3))
  DET_SHA=""
  OK=1
  if [ "$MOD" -eq 0 ]; then
    MODE="same_input_cfr"
    run_measured_py "$W/out.json" render "$W/same.json" --output "$W/out.mp4" --no-cache --preset veryfast --crf 23
    if [ "$LAST_RC" -ne 0 ] || [ ! -s "$W/out.mp4" ] || ! grep -q '"ok": true' "$W/out.json"; then OK=0; fi
    if [ "$OK" -eq 1 ] && [ $((SAME_CNT % 10)) -eq 0 ]; then
      DET_SHA=$(ffmpeg -v error -i "$W/out.mp4" -map 0:v:0 -f rawvideo -pix_fmt rgb24 - | sha256sum | awk '{print $1}')
    fi
    rm -f "$W/out.mp4"
    SAME_CNT=$((SAME_CNT + 1))
  elif [ "$MOD" -eq 1 ]; then
    MODE="diverse_korean_edit"
    cp "$W/same.json" "$W/div.json"
    DX=$(( ((ITER % 7) - 3) * 8 ))
    "$PY" -m frehm.cli edit "$W/div.json" --expected-revision 1 --commands "[{\"op\":\"edit_subtitle\",\"clip_id\":\"cs\",\"text\":\"Linux Python 소크 #$ITER\"},{\"op\":\"move_clip\",\"clip_id\":\"ci\",\"dx\":$DX,\"dy\":0}]" >/dev/null || OK=0
    CRF=$((21 + (ITER % 5)))
    run_measured_py "$W/out.json" render "$W/div.json" --output "$W/div.mp4" --no-cache --preset veryfast --crf "$CRF"
    if [ "$LAST_RC" -ne 0 ] || [ ! -s "$W/div.mp4" ] || ! grep -q '"ok": true' "$W/out.json"; then OK=0; fi
    rm -f "$W/div.mp4" "$W/div.json"
  else
    MODE="cached_partial_edit"
    if "$PY" -m frehm.cli edit "$W/cache_proj.json" --expected-revision "$CACHE_REV" --commands "[{\"op\":\"update_clip\",\"clip_id\":\"cs\",\"patch\":{\"timeline_start\":60,\"duration\":60,\"text\":\"Linux Python 부분캐시 #$ITER\"}}]" >/dev/null; then
      CACHE_REV=$((CACHE_REV + 1))
    else
      OK=0
    fi
    run_measured_py "$W/out.json" render "$W/cache_proj.json" --output "$W/part.mp4" --cache-dir "$W/soak_cache" --chunk-frames 60 --preset veryfast --crf 23
    if [ "$LAST_RC" -ne 0 ] || [ ! -s "$W/part.mp4" ] || ! grep -q '"ok": true' "$W/out.json"; then OK=0; fi
    rm -f "$W/part.mp4"
    PART_CNT=$((PART_CNT + 1))
    if [ $((PART_CNT % 120)) -eq 0 ]; then
      "$PY" -m frehm.cli cache clear --cache-dir "$W/soak_cache" >/dev/null || true
    fi
  fi
  NOW_E=$(($(date +%s) - START_S))
  echo "{\"iter\":$ITER,\"elapsed_s\":$NOW_E,\"mode\":\"$MODE\",\"ok\":$([ "$OK" -eq 1 ] && echo true || echo false),\"wall_ms\":$LAST_WALL_MS,\"peak_tree_rss_kb\":$LAST_PEAK_KB,\"rss_samples\":$LAST_SAMPLES,\"max_live_children\":$LAST_MAX_CH,\"orphan_count\":$LAST_ORPHANS,\"decoded_video_sha256\":\"$DET_SHA\"}" >> "$JSONL"
  if [ $((ITER % 50)) -eq 0 ]; then
    echo "[Soak python-linux-docker] iter=$ITER elapsed=${NOW_E}s/${MIN_S}s ok=$OK rss_kb=$LAST_PEAK_KB samples=$LAST_SAMPLES orphans=$LAST_ORPHANS"
  fi
  ITER=$((ITER + 1))
done
echo "PYTHON_LINUX_SOAK_COMPLETE elapsed=$(($(date +%s) - START_S)) iters=$ITER"
"""
    started_utc = datetime.now(timezone.utc).isoformat()
    t0 = time.monotonic()
    try:
        p = subprocess.run(
            [
                "docker", "run", "--rm", "--init",
                "-e", f"MIN_DURATION_S={int(min_duration_s)}",
                "-v", f"{out_dir.resolve()}:/out",
                "frehm-oss-compare:local",
                "bash", "-lc", container_script,
            ],
            capture_output=False,
            text=True,
            timeout=int(min_duration_s) + 600,
        )
    finally:
        ref_tar.unlink(missing_ok=True)
    assert p.returncode == 0, f"Python Linux Docker soak failed rc={p.returncode}"
    total_elapsed = round(time.monotonic() - t0, 2)

    jsonl_path = out_dir / "iterations.jsonl"
    rows = [json.loads(line) for line in jsonl_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    failures = sum(1 for r in rows if not r["ok"])
    rss_omissions = sum(1 for r in rows if r["rss_samples"] <= 0)
    total_orphans = sum(int(r["orphan_count"]) for r in rows)
    hashes = sorted({r["decoded_video_sha256"] for r in rows if r.get("decoded_video_sha256")})
    same_input_hash_verified_count = sum(1 for r in rows if r.get("decoded_video_sha256"))
    rss_mibs = [round(r["peak_tree_rss_kb"] / 1024.0, 3) for r in rows]
    walls = [round(r["wall_ms"] / 1000.0, 4) for r in rows]
    modes: dict[str, int] = {}
    for r in rows:
        modes[r["mode"]] = modes.get(r["mode"], 0) + 1

    summary = {
        "ok": bool(
            total_elapsed >= 1800.0
            and len(rows) >= 50
            and failures == 0
            and rss_omissions == 0
            and total_orphans == 0
            and len(hashes) == 1
            and same_input_hash_verified_count >= 1
        ),
        "engine": "python-linux-docker",
        "container_image": "frehm-oss-compare:local (Linux aarch64 --init + Python ref 65df470)",
        "executable_path": "python3 -m frehm.cli (ref 65df470ad584056e6fa2f9e6cfa19c648397cd75)",
        "binary_sha256": "python-ref-65df470ad584056e6fa2f9e6cfa19c648397cd75",
        "started_at_utc": started_utc,
        "finished_at_utc": datetime.now(timezone.utc).isoformat(),
        "total_duration_s": total_elapsed,
        "total_iterations": len(rows),
        "mode_counts": modes,
        "failures": failures,
        "rss_omissions": rss_omissions,
        "total_orphans": total_orphans,
        "same_input_total_iters": modes.get("same_input_cfr", 0),
        "same_input_hash_verified_count": same_input_hash_verified_count,
        "same_input_unique_decoded_hashes": hashes,
        "same_input_deterministic": len(hashes) == 1 and same_input_hash_verified_count >= 1,
        "wall_s_median": round(statistics.median(walls), 4),
        "wall_s_p95": round(_pct(walls, 0.95), 4),
        "tree_rss_mib_min": round(min(rss_mibs), 2),
        "tree_rss_mib_median": round(statistics.median(rss_mibs), 2),
        "tree_rss_mib_p95": round(_pct(rss_mibs, 0.95), 2),
        "tree_rss_mib_max": round(max(rss_mibs), 2),
        "tree_rss_slope_mib_per_iter": round(_ols_slope(rss_mibs), 6),
        "iterations_jsonl": str(jsonl_path),
    }
    (out_dir / "soak_30m_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[Soak python-linux-docker] DONE: ok={summary['ok']} dur={total_elapsed}s iters={len(rows)} fails={failures} rss_max={summary['tree_rss_mib_max']}MiB slope={summary['tree_rss_slope_mib_per_iter']}", flush=True)
    return summary


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--engine", required=True, choices=["rust-macos", "python-macos", "rust-linux-docker", "python-linux-docker"])
    ap.add_argument("--min-duration-s", type=float, default=1805.0)
    ap.add_argument("--output-dir", required=True)
    ap.add_argument("--rust-bin", default=None)
    args = ap.parse_args()
    out_dir = Path(args.output_dir)
    rust_bin = Path(args.rust_bin) if args.rust_bin else None
    if args.engine == "rust-linux-docker":
        s = _run_linux_docker_soak(args.min_duration_s, out_dir, rust_bin=rust_bin)
    elif args.engine == "python-linux-docker":
        s = _run_python_linux_docker_soak(args.min_duration_s, out_dir)
    else:
        s = _run_host_soak(args.engine, args.min_duration_s, out_dir, rust_bin=rust_bin)
    return 0 if s["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

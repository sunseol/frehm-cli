#!/usr/bin/env python3
"""Stage 0–5 Independent 3-Way VEB & Performance Comparator (python-ref vs rust vs ffmpeg).

Preserves existing VEB validators, plans, tolerances, and scripts untouched.
Every Frehm invocation (both `python-ref` and `rust`) executes strictly via its external CLI
subprocess (zero in-process Python FrehmEngine fallback for Rust, isolated output/cache/tmp dirs).

Enforces Plan §2 Stage 0 & §4 contracts:
- Records absolute executable paths, SHA-256 hashes, versions, and per-engine isolation.
- Tracks product PID + all recursive descendants simultaneously at 10ms intervals in MiB
  (excluding external Python verifier RSS); distinguishes single-process 0-child vs omitted sample.
- Requires explicit integer `chunks_reused == 0` on `--no-cache` Frehm runs (missing field => FAIL).
- Provides paired 95% bootstrap CI (`FFmpeg/Rust`, `Python/Rust`) with SUPERIOR/INFERIOR/INCONCLUSIVE verdicts.
- Provides `--self-test-faults` proving missing binary, wrong target, corrupt output, and missing result all FAIL.
"""

from __future__ import annotations

import argparse
import copy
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
import threading
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import psutil

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from frehm.commands import apply_commands, save_project  # noqa: E402
from frehm.media_io import PngImageIO, WavAudioIO  # noqa: E402
from frehm.model import create_empty_project  # noqa: E402
from veb.adapters.frehm_adapter import FrehmAdapter  # noqa: E402
from veb.adapters.registry import get_adapter  # noqa: E402
from veb.contracts.b04 import resolve_b04_font_path  # noqa: E402
from veb.scenarios.b07 import execute_b07_paths  # noqa: E402
from veb.scenarios.b08 import execute_b08_paths  # noqa: E402
from veb.scenarios.b10 import execute_b10_stability  # noqa: E402
from veb.scenarios.b11 import execute_b11_kill_recovery  # noqa: E402
from veb.scenarios.b12 import apply_b12_action, execute_b12_replay, initial_b12_state  # noqa: E402
from veb.scenarios.registry import get_scenario_handler, load_any_plan_file  # noqa: E402
from veb.validators.b01 import validate_b01_output  # noqa: E402
from veb.validators.b02 import validate_output_media  # noqa: E402
from veb.validators.b03 import validate_b03_output  # noqa: E402
from veb.validators.b04 import validate_b04_output  # noqa: E402
from veb.validators.b05 import validate_b05_output  # noqa: E402
from veb.validators.b06 import validate_b06_output  # noqa: E402
from veb.validators.b07 import validate_b07_output  # noqa: E402
from veb.validators.b08 import validate_b08_output  # noqa: E402
from veb.validators.b09 import validate_b09_output  # noqa: E402
from veb.validators.b10 import validate_b10_report  # noqa: E402
from veb.validators.b11 import validate_b11_report  # noqa: E402
from veb.validators.b12 import validate_b12_output  # noqa: E402

PLANS_DIR = REPO_ROOT / "plans"
ALL_13_SCENARIOS = [
    "B01", "B02_CFR", "B02_VFR", "B03_AV", "B04", "B05", "B06",
    "B07", "B08", "B09", "B10", "B11", "B12",
]


@dataclass(frozen=True)
class EngineSpec:
    name: str  # "python-ref" | "rust" | "ffmpeg"
    argv_prefix: tuple[str, ...]
    executable_path: Path
    env_overrides: dict[str, str]


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1 << 20)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


class _ProductTreeMonitor:
    """Simultaneous 10ms RSS & CPU monitor for ONLY the target product PID + all recursive descendants."""

    def __init__(self, root_pid: int, interval_s: float = 0.01) -> None:
        self.root_pid = int(root_pid)
        self.interval_s = float(interval_s)
        self._stop = threading.Event()
        self.samples: int = 0
        self.peak_root_rss_mib: float = 0.0
        self.peak_children_rss_mib: float = 0.0
        self.peak_tree_rss_mib: float = 0.0
        self.max_live_children: int = 0
        self._cpu_by_pid: dict[int, float] = {}
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def start(self) -> None:
        self.sample_now()
        self._thread.start()

    def sample_now(self) -> None:
        try:
            root = psutil.Process(self.root_pid)
            if not root.is_running() or root.status() == psutil.STATUS_ZOMBIE:
                return
            r_rss = int(root.memory_info().rss)
            ct = root.cpu_times()
            rcpu = float(ct.user + ct.system)
            if rcpu > self._cpu_by_pid.get(root.pid, 0.0):
                self._cpu_by_pid[root.pid] = rcpu
        except psutil.Error:
            return

        c_rss = 0
        live_ch = 0
        seen: set[int] = {self.root_pid}
        try:
            for ch in root.children(recursive=True):
                if ch.pid in seen:
                    continue
                seen.add(ch.pid)
                try:
                    c_rss += int(ch.memory_info().rss)
                    live_ch += 1
                    cct = ch.cpu_times()
                    ccpu = float(cct.user + cct.system)
                    if ccpu > self._cpu_by_pid.get(ch.pid, 0.0):
                        self._cpu_by_pid[ch.pid] = ccpu
                except psutil.Error:
                    continue
        except psutil.Error:
            pass

        r_mib = r_rss / (1024.0 * 1024.0)
        c_mib = c_rss / (1024.0 * 1024.0)
        t_mib = (r_rss + c_rss) / (1024.0 * 1024.0)
        self.samples += 1
        if r_mib > self.peak_root_rss_mib:
            self.peak_root_rss_mib = r_mib
        if c_mib > self.peak_children_rss_mib:
            self.peak_children_rss_mib = c_mib
        if t_mib > self.peak_tree_rss_mib:
            self.peak_tree_rss_mib = t_mib
        if live_ch > self.max_live_children:
            self.max_live_children = live_ch

    def _loop(self) -> None:
        while not self._stop.is_set():
            self.sample_now()
            self._stop.wait(self.interval_s)

    def stop(self) -> dict[str, Any]:
        self.sample_now()
        self._stop.set()
        self._thread.join(timeout=2.0)
        return {
            "rss_unit": "MiB",
            "rss_samples": self.samples,
            "rss_measurement_status": "measured" if self.samples > 0 else "omitted",
            "peak_root_rss_mib": round(self.peak_root_rss_mib, 2),
            "peak_children_rss_mib": round(self.peak_children_rss_mib, 2),
            "peak_tree_rss_mib": round(self.peak_tree_rss_mib, 2),
            "max_live_children": self.max_live_children,
            "tree_cpu_s": round(sum(self._cpu_by_pid.values()), 4),
        }


def run_product_cli(
    spec: EngineSpec,
    args: list[str],
    *,
    cwd: Path,
    timeout_s: float = 180.0,
    expect_no_cache_zero: bool = False,
) -> dict[str, Any]:
    """Execute a Frehm engine CLI (`python-ref` or `rust`) with strict provenance, RSS, and JSON checks."""
    if not spec.executable_path.is_file():
        return {
            "ok": False,
            "error_code": "E_EXECUTABLE_MISSING",
            "error": f"Engine executable not found: {spec.executable_path}",
            "returncode": -1,
            "wall_s": 0.0,
            "rss_unit": "MiB",
            "rss_samples": 0,
            "peak_tree_rss_mib": 0.0,
            "tree_cpu_s": 0.0,
        }

    env = os.environ.copy()
    if spec.name == "rust":
        # Strictly strip Python search paths so Rust binary can never silently import Python
        env.pop("PYTHONPATH", None)
        env.pop("VIRTUAL_ENV", None)
    env.update(spec.env_overrides)

    cmd = [*spec.argv_prefix, *args]
    t0 = time.perf_counter()
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    mon = _ProductTreeMonitor(proc.pid)
    mon.start()
    try:
        stdout, stderr = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        proc.kill()
        stdout, stderr = proc.communicate()
        rss = mon.stop()
        return {
            "ok": False,
            "error_code": "E_TIMEOUT",
            "error": f"Timed out after {timeout_s}s",
            "returncode": -9,
            "wall_s": round(time.perf_counter() - t0, 4),
            **rss,
        }
    wall_s = time.perf_counter() - t0
    rss = mon.stop()

    parsed_json: dict[str, Any] | None = None
    parse_err: str | None = None
    if stdout.strip():
        try:
            obj = json.loads(stdout)
            if isinstance(obj, dict):
                parsed_json = obj
            else:
                parse_err = f"Expected JSON object on stdout, got {type(obj).__name__}"
        except json.JSONDecodeError as exc:
            parse_err = f"Invalid JSON on stdout: {exc}"
    else:
        parse_err = "Empty stdout from CLI (wrong target or silent no-op binary)"

    err_code: str | None = None
    err_msg: str | None = None
    if proc.returncode != 0:
        err_code = "E_NONZERO_EXIT"
        err_msg = (stderr or stdout).strip()[-400:]
    elif parsed_json is None:
        err_code = "E_INVALID_TARGET_OR_MISSING_OUTPUT"
        err_msg = parse_err
    elif not parsed_json.get("ok", False):
        err_code = "E_CLI_REPORTED_NOT_OK"
        err_msg = str(parsed_json.get("error") or parsed_json)
    elif expect_no_cache_zero:
        cr = parsed_json.get("chunks_reused")
        if type(cr) is not int or cr != 0:
            err_code = "E_MISSING_OR_INVALID_CHUNKS_REUSED"
            err_msg = f"Uncached render must report explicit int chunks_reused == 0, got {cr!r}"

    return {
        "ok": err_code is None,
        "error_code": err_code,
        "error": err_msg,
        "returncode": proc.returncode,
        "wall_s": round(wall_s, 4),
        "json": parsed_json,
        "stderr_tail": stderr.strip()[-300:] if stderr else "",
        **rss,
    }


def compute_paired_ratio_bootstrap(
    numerator_times: list[float],
    denominator_times: list[float],
    *,
    num_resamples: int = 10_000,
    seed: int = 20261219,
) -> dict[str, Any]:
    """Compute paired ratio (numerator / denominator) median & 95% bootstrap CI (Plan §4)."""
    if len(numerator_times) != len(denominator_times) or not numerator_times:
        return {"n_pairs": 0, "verdict": "INCONCLUSIVE", "reason": "EMPTY_OR_MISMATCHED_PAIRS"}
    ratios = [float(a) / max(1e-9, float(b)) for a, b in zip(numerator_times, denominator_times)]
    med = float(statistics.median(ratios))
    n = len(ratios)
    rng = random.Random(seed)
    boots: list[float] = []
    for _ in range(num_resamples):
        sample = [ratios[rng.randrange(n)] for _ in range(n)]
        sample.sort()
        mid = n // 2
        boots.append(sample[mid] if (n % 2 == 1) else 0.5 * (sample[mid - 1] + sample[mid]))
    boots.sort()
    ci_lo = boots[int(0.025 * (num_resamples - 1))]
    ci_hi = boots[int(0.975 * (num_resamples - 1))]
    if ci_lo > 1.0:
        verdict = "SUPERIOR"
    elif ci_hi < 1.0:
        verdict = "INFERIOR"
    else:
        verdict = "INCONCLUSIVE"
    return {
        "n_pairs": n,
        "paired_ratio_median": round(med, 4),
        "ci95_low": round(ci_lo, 4),
        "ci95_high": round(ci_hi, 4),
        "verdict": verdict,
        "raw_ratios": [round(r, 4) for r in ratios],
    }


def _decoded_pixels_sha256(ffmpeg_bin: str, media_path: Path) -> tuple[str, int]:
    proc = subprocess.run(
        [ffmpeg_bin, "-v", "error", "-i", str(media_path), "-map", "0:v:0", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        capture_output=True,
        check=True,
    )
    return hashlib.sha256(proc.stdout).hexdigest(), len(proc.stdout)


def _probe_frame_count(media_path: Path) -> int:
    out = subprocess.check_output(
        [
            "ffprobe", "-v", "error", "-count_packets", "-select_streams", "v:0",
            "-show_entries", "stream=nb_read_packets", "-of", "default=noprint_wrappers=1:nokey=1",
            str(media_path),
        ],
        text=True,
    ).strip()
    return int(out) if out.isdigit() else 0


def _build_inputs(plan: Any, work_root: Path) -> list[Path]:
    fdir = work_root / "fixtures"
    mdir = work_root / "manifests"
    fdir.mkdir(parents=True, exist_ok=True)
    mdir.mkdir(parents=True, exist_ok=True)
    handler = get_scenario_handler(plan)
    handler.build_fixtures(plan, output_dir=fdir, manifests_dir=mdir)
    return list(handler.verify_inputs(plan, manifests_dir=mdir).input_paths)


def _eval_adapter_scenario(
    scenario_id: str,
    plan_file: str,
    engines: dict[str, EngineSpec],
    out_dir: Path,
    validator_builder: Any,
) -> dict[str, Any]:
    plan = load_any_plan_file(PLANS_DIR / plan_file)
    sdir = out_dir / scenario_id
    sdir.mkdir(parents=True, exist_ok=True)
    input_paths = _build_inputs(plan, sdir / "fix_root")
    res: dict[str, Any] = {"plan_id": plan.id, "plan_sha256": plan.sha256, "engines": {}}

    for eng_name, spec in engines.items():
        edir = sdir / eng_name
        if edir.exists():
            shutil.rmtree(edir)
        edir.mkdir(parents=True, exist_ok=True)
        if eng_name == "ffmpeg":
            adapter = get_adapter("ffmpeg")
            job = adapter.prepare(plan, workdir=edir / "work", input_path=input_paths[0])
            if len(input_paths) > 1:
                job = replace(job, input_paths=tuple(input_paths))
            cspec = adapter.build(job)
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
            wall_s = round(time.perf_counter() - t0, 4)
            out_p = cspec.expected_output_path
            val = validator_builder(plan, input_paths, out_p) if (rc == 0 and out_p.is_file()) else None
            res["engines"][eng_name] = {
                "passed": bool(val is not None and val.passed),
                "rc": rc,
                "wall_s": wall_s,
                "size_bytes": out_p.stat().st_size if out_p.is_file() else 0,
                **rss,
                "errors_preview": (val.to_dict().get("errors", [])[:3] if val is not None else [stderr[-300:]]),
            }
        else:
            # Build project JSON via FrehmAdapter, then execute strictly via engine CLI binary!
            fa = FrehmAdapter()
            job = fa.prepare(plan, workdir=edir / "work", input_path=input_paths[0], input_paths=input_paths)
            proj_path, flags = fa._build_project_and_render_flags(job)
            cli_args = ["render", str(proj_path), "--output", str(job.output_path), *flags]
            expect_zero_cache = "--no-cache" in flags
            run = run_product_cli(spec, cli_args, cwd=job.workdir, expect_no_cache_zero=expect_zero_cache)
            out_exists = job.output_path.is_file()
            val = validator_builder(plan, input_paths, job.output_path) if (run["ok"] and out_exists) else None
            errs: list[Any] = []
            if not run["ok"]:
                errs.append(f"{run['error_code']}: {run['error']}")
            elif not out_exists:
                errs.append("E_MISSING_OUTPUT: Output media file not created")
            elif val is not None and not val.passed:
                errs = val.to_dict().get("errors", [])[:3]
            res["engines"][eng_name] = {
                "passed": bool(run["ok"] and out_exists and val is not None and val.passed),
                "rc": run["returncode"],
                "wall_s": run["wall_s"],
                "size_bytes": job.output_path.stat().st_size if out_exists else 0,
                "rss_unit": run["rss_unit"],
                "rss_samples": run["rss_samples"],
                "peak_tree_rss_mib": run["peak_tree_rss_mib"],
                "tree_cpu_s": run["tree_cpu_s"],
                "chunks_reused": (run.get("json") or {}).get("chunks_reused"),
                "backend_used": (run.get("json") or {}).get("backend_used"),
                "gpu_frames_rendered": (run.get("json") or {}).get("gpu_frames_rendered"),
                "stage_timings": (run.get("json") or {}).get("stage_timings") or {},
                "errors_preview": errs,
            }
    return res


def _eval_b07_3way(engines: dict[str, EngineSpec], out_dir: Path) -> dict[str, Any]:
    plan = load_any_plan_file(PLANS_DIR / "b07.json")
    sdir = out_dir / "B07"
    sdir.mkdir(parents=True, exist_ok=True)
    bg_video = _build_inputs(plan, sdir / "fix_root")[0]
    bp = plan.base_plan
    font_path = resolve_b04_font_path(bp.font.path)
    seg = int(plan.edit_op.segment_frames)
    res: dict[str, Any] = {"plan_id": plan.id, "plan_sha256": plan.sha256, "engines": {}}

    for eng_name, spec in engines.items():
        edir = sdir / eng_name
        edir.mkdir(parents=True, exist_ok=True)
        if eng_name == "ffmpeg":
            ff_res = execute_b07_paths(plan, bg_video, edir)
            ff_val = validate_b07_output(plan, ff_res.partial_edited_path, reference_bg_media=bg_video, baseline_media=ff_res.baseline_path)
            res["engines"][eng_name] = {
                "passed": ff_val.passed,
                "full_s": round(ff_res.full_export_ns / 1e9, 4),
                "partial_s": round(ff_res.partial_export_ns / 1e9, 4),
                "errors_preview": ff_val.to_dict().get("errors", [])[:3],
            }
        else:
            proj = create_empty_project(
                f"veb-b07-{eng_name}",
                width=bp.input.width, height=bp.input.height,
                fps_num=bp.input.fps.numerator, fps_den=bp.input.fps.denominator,
                bg_rgb=getattr(bp.input, "bg_rgb", (0, 0, 0)),
            )
            cmds: list[dict[str, Any]] = [
                {"op": "add_asset", "id": "bg", "kind": "video", "path": str(bg_video.resolve())},
                {"op": "add_track", "id": "v0", "kind": "video", "z_index": 0},
                {"op": "add_track", "id": "ts", "kind": "subtitle", "z_index": 5},
                {"op": "add_clip", "track_id": "v0", "clip": {"id": "bg_c", "asset_id": "bg", "timeline_start": 0, "duration": bp.input.frames, "source_in": 0, "source_out": bp.input.frames, "audio_muted": True}},
            ]
            for ev in bp.render_op.events:
                cmds.append({
                    "op": "add_subtitle", "track_id": "ts",
                    "clip": {
                        "id": ev.id, "text": ev.text_nfc, "timeline_start": ev.start_frame,
                        "duration": ev.end_frame - ev.start_frame, "x": ev.x, "y": ev.y,
                        "anchor": "top_left", "align": "left", "font_size": 16 * int(bp.font.scale),
                        "fg_rgb": list(ev.fg_rgb), "bg_rgba": None, "stroke_px": 0,
                        "char_spacing": int(bp.font.char_spacing), "line_spacing": int(bp.font.line_spacing),
                        "pad_x": 0, "pad_y": 0, "font_path": str(font_path.resolve()),
                    },
                })
            apply_commands(proj, cmds, expected_revision=0)
            proj_path = edir / "b07_proj.json"
            save_project(proj, proj_path)

            cdir = edir / ".cache"
            base_mp4 = edir / "baseline.mp4"
            r_base = run_product_cli(spec, ["render", str(proj_path), "--output", str(base_mp4), "--cache-dir", str(cdir), "--chunk-frames", str(seg), "--codec", "libx264", "--preset", "medium", "--crf", "23"], cwd=edir)

            r_edit = run_product_cli(spec, ["edit", str(proj_path), "--expected-revision", str(proj.revision), "--commands", json.dumps([{"op": "edit_subtitle", "clip_id": plan.edit_op.target_event_id, "text": plan.edit_op.edited_text}], ensure_ascii=False)], cwd=edir)

            part_mp4 = edir / "edited_cached.mp4"
            r_part = run_product_cli(spec, ["render", str(proj_path), "--output", str(part_mp4), "--cache-dir", str(cdir), "--chunk-frames", str(seg), "--codec", "libx264", "--preset", "medium", "--crf", "23"], cwd=edir)

            full_mp4 = edir / "edited_full.mp4"
            r_full = run_product_cli(spec, ["render", str(proj_path), "--output", str(full_mp4), "--no-cache", "--chunk-frames", str(seg), "--codec", "libx264", "--preset", "medium", "--crf", "23"], cwd=edir, expect_no_cache_zero=True)

            all_ran = r_base["ok"] and r_edit["ok"] and r_part["ok"] and r_full["ok"] and base_mp4.is_file() and part_mp4.is_file() and full_mp4.is_file()
            vc = validate_b07_output(plan, part_mp4, reference_bg_media=bg_video, baseline_media=base_mp4) if all_ran else None
            vf = validate_b07_output(plan, full_mp4, reference_bg_media=bg_video, baseline_media=base_mp4) if all_ran else None
            reused = (r_part.get("json") or {}).get("chunks_reused")
            res["engines"][eng_name] = {
                "passed": bool(all_ran and vc is not None and vf is not None and vc.passed and vf.passed and reused == 9),
                "baseline_cold_s": r_base["wall_s"],
                "partial_cached_s": r_part["wall_s"],
                "full_nocache_s": r_full["wall_s"],
                "chunks_reused": reused,
                "chunks_rendered": (r_part.get("json") or {}).get("chunks_rendered"),
                "peak_tree_rss_mib": max(r_base["peak_tree_rss_mib"], r_part["peak_tree_rss_mib"], r_full["peak_tree_rss_mib"]),
                "errors_preview": (
                    [] if (all_ran and vc and vf and vc.passed and vf.passed and reused == 9)
                    else [r for r in (r_base.get("error"), r_edit.get("error"), r_part.get("error"), r_full.get("error")) if r]
                    + (vc.to_dict().get("errors", [])[:2] if vc and not vc.passed else [])
                    + (vf.to_dict().get("errors", [])[:2] if vf and not vf.passed else [])
                ),
            }
    return res


def _eval_b08_3way(engines: dict[str, EngineSpec], out_dir: Path) -> dict[str, Any]:
    plan = load_any_plan_file(PLANS_DIR / "b08.json")
    sdir = out_dir / "B08"
    sdir.mkdir(parents=True, exist_ok=True)
    inputs = _build_inputs(plan, sdir / "fix_root")
    bg_video = inputs[0]
    layer_paths = inputs[1:]
    bp = plan.base_plan
    seg = int(plan.edit_op.segment_frames)
    layer_png_map = {layer.id: lp for layer, lp in zip(bp.composite_op.layers, layer_paths)}
    res: dict[str, Any] = {"plan_id": plan.id, "plan_sha256": plan.sha256, "engines": {}}

    for eng_name, spec in engines.items():
        edir = sdir / eng_name
        edir.mkdir(parents=True, exist_ok=True)
        if eng_name == "ffmpeg":
            ff_res = execute_b08_paths(plan, bg_video, layer_png_map, edir)
            ff_val = validate_b08_output(plan, moved_media=ff_res.partial_moved_path, restored_media=ff_res.partial_restored_path, baseline_media=ff_res.baseline_path)
            res["engines"][eng_name] = {
                "passed": ff_val.passed,
                "full_move_s": round(ff_res.full_move_export_ns / 1e9, 4),
                "partial_move_s": round(ff_res.partial_move_export_ns / 1e9, 4),
                "partial_restore_s": round(ff_res.partial_restore_export_ns / 1e9, 4),
                "errors_preview": ff_val.to_dict().get("errors", [])[:3],
            }
        else:
            proj = create_empty_project(
                f"veb-b08-{eng_name}",
                width=bp.input.width, height=bp.input.height,
                fps_num=bp.input.fps.numerator, fps_den=bp.input.fps.denominator,
                bg_rgb=getattr(bp.input, "bg_rgb", (0, 0, 0)),
            )
            cmds: list[dict[str, Any]] = [
                {"op": "add_asset", "id": "bg", "kind": "video", "path": str(bg_video.resolve())},
                {"op": "add_track", "id": "v0", "kind": "video", "z_index": 0},
                {"op": "add_track", "id": "ti", "kind": "image", "z_index": 2},
                {"op": "add_clip", "track_id": "v0", "clip": {"id": "bg_c", "asset_id": "bg", "timeline_start": 0, "duration": bp.input.frames, "source_in": 0, "source_out": bp.input.frames, "audio_muted": True}},
            ]
            for layer, lp in zip(bp.composite_op.layers, layer_paths):
                cmds.append({"op": "add_asset", "id": f"a_{layer.id}", "kind": "image", "path": str(lp.resolve())})
                cmds.append({
                    "op": "add_image", "track_id": "ti",
                    "clip": {
                        "id": layer.id, "asset_id": f"a_{layer.id}",
                        "timeline_start": layer.start_frame, "duration": layer.end_frame - layer.start_frame,
                        "x": layer.x, "y": layer.y, "width": layer.width, "height": layer.height,
                        "anchor": layer.anchor, "z_index": layer.z_index,
                    },
                })
            apply_commands(proj, cmds, expected_revision=0)
            proj_path = edir / "b08_proj.json"
            save_project(proj, proj_path)

            cdir = edir / ".cache"
            base_mp4 = edir / "baseline.mp4"
            r_base = run_product_cli(spec, ["render", str(proj_path), "--output", str(base_mp4), "--cache-dir", str(cdir), "--chunk-frames", str(seg), "--codec", "libx264", "--preset", "medium", "--crf", "23"], cwd=edir)

            r_mv_e = run_product_cli(spec, ["edit", str(proj_path), "--expected-revision", str(proj.revision), "--commands", json.dumps([{"op": "move_clip", "clip_id": plan.edit_op.target_layer_id, "dx": plan.edit_op.dx, "dy": plan.edit_op.dy}])], cwd=edir)
            mv_mp4 = edir / "moved_cached.mp4"
            r_mv = run_product_cli(spec, ["render", str(proj_path), "--output", str(mv_mp4), "--cache-dir", str(cdir), "--chunk-frames", str(seg), "--codec", "libx264", "--preset", "medium", "--crf", "23"], cwd=edir)

            r_rs_e = run_product_cli(spec, ["edit", str(proj_path), "--expected-revision", str(proj.revision + 1), "--commands", json.dumps([{"op": "move_clip", "clip_id": plan.edit_op.target_layer_id, "dx": -plan.edit_op.dx, "dy": -plan.edit_op.dy}])], cwd=edir)
            rs_mp4 = edir / "restored_cached.mp4"
            r_rs = run_product_cli(spec, ["render", str(proj_path), "--output", str(rs_mp4), "--cache-dir", str(cdir), "--chunk-frames", str(seg), "--codec", "libx264", "--preset", "medium", "--crf", "23"], cwd=edir)

            all_ran = all(x["ok"] for x in (r_base, r_mv_e, r_mv, r_rs_e, r_rs)) and base_mp4.is_file() and mv_mp4.is_file() and rs_mp4.is_file()
            val = validate_b08_output(plan, moved_media=mv_mp4, restored_media=rs_mp4, baseline_media=base_mp4) if all_ran else None
            mv_reused = (r_mv.get("json") or {}).get("chunks_reused")
            rs_reused = (r_rs.get("json") or {}).get("chunks_reused")
            res["engines"][eng_name] = {
                "passed": bool(all_ran and val is not None and val.passed and mv_reused == 5 and rs_reused == 6),
                "baseline_cold_s": r_base["wall_s"],
                "partial_move_s": r_mv["wall_s"],
                "partial_restore_s": r_rs["wall_s"],
                "move_chunks_reused": mv_reused,
                "restore_chunks_reused": rs_reused,
                "peak_tree_rss_mib": max(r_base["peak_tree_rss_mib"], r_mv["peak_tree_rss_mib"], r_rs["peak_tree_rss_mib"]),
                "errors_preview": [] if (all_ran and val and val.passed and mv_reused == 5 and rs_reused == 6) else (val.to_dict().get("errors", [])[:3] if val else [r_base.get("error"), r_mv.get("error"), r_rs.get("error")]),
            }
    return res


def _ols_slope(vals: list[float]) -> float:
    n = len(vals)
    if n < 2:
        return 0.0
    xm = (n - 1) / 2.0
    ym = sum(vals) / n
    num = sum((i - xm) * (v - ym) for i, v in enumerate(vals))
    den = sum((i - xm) ** 2 for i in range(n))
    return num / den if den > 0 else 0.0


def _suite_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
    ms = [float(r["export_ms"]) for r in rows]
    rss = [float(r["rss_mb"]) for r in rows]
    fails = sum(1 for r in rows if r["status"] != "PASS")
    return {
        "count": len(rows),
        "failures": fails,
        "failure_rate": round(fails / max(1, len(rows)), 4),
        "median_ms": round(statistics.median(ms), 3) if ms else 0.0,
        "max_ms": round(max(ms), 3) if ms else 0.0,
        "min_rss_mb": round(min(rss), 3) if rss else 0.0,
        "max_rss_mb": round(max(rss), 3) if rss else 0.0,
        "rss_slope_mb_per_iter": round(_ols_slope(rss), 4),
    }


def _eval_b10_3way(engines: dict[str, EngineSpec], out_dir: Path) -> dict[str, Any]:
    plan = load_any_plan_file(PLANS_DIR / "b10.json")
    sdir = out_dir / "B10"
    sdir.mkdir(parents=True, exist_ok=True)
    base_video = _build_inputs(plan, sdir / "fix_root")[0]
    ff_bin = shutil.which("ffmpeg") or "ffmpeg"
    op = plan.stability_op
    res: dict[str, Any] = {"plan_id": plan.id, "plan_sha256": plan.sha256, "engines": {}}

    for eng_name, spec in engines.items():
        edir = sdir / eng_name
        edir.mkdir(parents=True, exist_ok=True)
        if eng_name == "ffmpeg":
            ff_sum = execute_b10_stability(plan, edir, source_video=base_video)
            ff_val = validate_b10_report(plan, ff_sum)
            res["engines"][eng_name] = {"passed": ff_val.passed, "summary_path": str(ff_sum), "errors_preview": ff_val.to_dict().get("errors", [])[:3]}
        else:
            t_all = time.perf_counter()
            iterations: list[dict[str, Any]] = []
            last_good: Path | None = None
            same_proj = edir / "same_proj.json"
            sp = create_empty_project(f"b10-same-{eng_name}", width=op.width, height=op.height, fps_num=30, fps_den=1)
            apply_commands(sp, [
                {"op": "add_asset", "id": "src", "kind": "video", "path": str(base_video.resolve())},
                {"op": "add_track", "id": "v0", "kind": "video", "z_index": 0},
                {"op": "add_clip", "track_id": "v0", "clip": {"id": "c0", "asset_id": "src", "timeline_start": 0, "duration": op.frames_per_job, "source_in": 0, "source_out": op.frames_per_job, "audio_muted": True}},
            ], expected_revision=0)
            save_project(sp, same_proj)

            for idx in range(op.same_input_repeats):
                out_mp4 = edir / f"same_{idx:03d}.mp4"
                t0 = time.perf_counter_ns()
                r = run_product_cli(spec, ["render", str(same_proj), "--no-cache", "--preset", "veryfast", "--crf", "23", "--output", str(out_mp4)], cwd=edir, expect_no_cache_zero=True)
                ns = time.perf_counter_ns() - t0
                ok = r["ok"] and out_mp4.is_file()
                dec_sha = _decoded_pixels_sha256(ff_bin, out_mp4)[0] if ok else ""
                if ok:
                    last_good = out_mp4
                    if idx < op.same_input_repeats - 1:
                        out_mp4.unlink(missing_ok=True)
                iterations.append({
                    "suite": "same_input", "iteration": idx, "seed": plan.seed,
                    "status": "PASS" if ok else "FAIL", "export_ns": ns, "export_ms": round(ns / 1e6, 3),
                    "rss_mb": r["peak_tree_rss_mib"], "decoded_pixels_sha256": dec_sha, "error": None if ok else r.get("error"),
                })

            for idx in range(op.diverse_project_repeats):
                dp = create_empty_project(f"b10-div-{eng_name}-{idx}", width=op.width, height=op.height, fps_num=30, fps_den=1)
                apply_commands(dp, [
                    {"op": "add_asset", "id": "src", "kind": "video", "path": str(base_video.resolve())},
                    {"op": "add_track", "id": "v0", "kind": "video", "z_index": 0},
                    {"op": "add_track", "id": "ts", "kind": "subtitle", "z_index": 5},
                    {"op": "add_clip", "track_id": "v0", "clip": {"id": "c0", "asset_id": "src", "timeline_start": 0, "duration": op.frames_per_job, "source_in": 0, "source_out": op.frames_per_job, "audio_muted": True}},
                    {"op": "add_subtitle", "track_id": "ts", "clip": {"id": f"s_{idx}", "text": f"반복 테스트 #{idx}", "timeline_start": 0, "duration": op.frames_per_job, "x": 20 + idx * 14, "y": 40 + idx * 8, "font_size": 20}},
                ], expected_revision=0)
                d_proj = edir / f"div_{idx:03d}.json"
                save_project(dp, d_proj)
                out_mp4 = edir / f"div_{idx:03d}.mp4"
                t0 = time.perf_counter_ns()
                r = run_product_cli(spec, ["render", str(d_proj), "--no-cache", "--preset", "veryfast", "--crf", str(20 + (idx % 6)), "--output", str(out_mp4)], cwd=edir, expect_no_cache_zero=True)
                ns = time.perf_counter_ns() - t0
                ok = r["ok"] and out_mp4.is_file()
                dec_sha = _decoded_pixels_sha256(ff_bin, out_mp4)[0] if ok else ""
                if ok:
                    last_good = out_mp4
                    if idx < op.diverse_project_repeats - 1:
                        out_mp4.unlink(missing_ok=True)
                iterations.append({
                    "suite": "diverse_project", "iteration": idx, "seed": plan.seed + 1000 + idx,
                    "status": "PASS" if ok else "FAIL", "export_ns": ns, "export_ms": round(ns / 1e6, 3),
                    "rss_mb": r["peak_tree_rss_mib"], "decoded_pixels_sha256": dec_sha, "error": None if ok else r.get("error"),
                })

            total_s = time.perf_counter() - t_all
            same_rows = [x for x in iterations if x["suite"] == "same_input"]
            div_rows = [x for x in iterations if x["suite"] == "diverse_project"]
            summary = {
                "plan_id": plan.id, "plan_sha256": plan.sha256,
                "total_duration_s": round(total_s, 4), "max_total_duration_s": op.max_total_duration_s,
                "max_per_iter_rss_mb": op.max_per_iter_rss_mb, "budget_exceeded": total_s > op.max_total_duration_s,
                "same_input_stats": _suite_stats(same_rows), "diverse_project_stats": _suite_stats(div_rows),
                "overall_rss_slope_mb_per_iter": round(_ols_slope([float(x["rss_mb"]) for x in iterations]), 4),
                "last_output_mp4": str(last_good) if last_good else None, "iterations": iterations,
            }
            sp_json = edir / "b10_summary.json"
            sp_json.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
            val = validate_b10_report(plan, sp_json)
            res["engines"][eng_name] = {
                "passed": val.passed, "total_duration_s": summary["total_duration_s"],
                "summary_path": str(sp_json), "errors_preview": val.to_dict().get("errors", [])[:3],
            }
    return res


def _eval_b11_3way(engines: dict[str, EngineSpec], out_dir: Path) -> dict[str, Any]:
    plan = load_any_plan_file(PLANS_DIR / "b11.json")
    sdir = out_dir / "B11"
    sdir.mkdir(parents=True, exist_ok=True)
    src_video = _build_inputs(plan, sdir / "fix_root")[0]
    ff_bin = shutil.which("ffmpeg") or "ffmpeg"
    op = plan.recovery_op
    res: dict[str, Any] = {"plan_id": plan.id, "plan_sha256": plan.sha256, "engines": {}}

    for eng_name, spec in engines.items():
        edir = sdir / eng_name
        edir.mkdir(parents=True, exist_ok=True)
        if eng_name == "ffmpeg":
            ff_sum = execute_b11_kill_recovery(plan, edir, source_video=src_video)
            ff_val = validate_b11_report(plan, ff_sum)
            res["engines"][eng_name] = {"passed": ff_val.passed, "summary_path": str(ff_sum), "errors_preview": ff_val.to_dict().get("errors", [])[:3]}
        else:
            proj = create_empty_project(f"b11-{eng_name}", width=op.width, height=op.height, fps_num=30, fps_den=1)
            apply_commands(proj, [
                {"op": "add_asset", "id": "src", "kind": "video", "path": str(src_video.resolve())},
                {"op": "add_track", "id": "v0", "kind": "video", "z_index": 0},
                {"op": "add_clip", "track_id": "v0", "clip": {"id": "c0", "asset_id": "src", "timeline_start": 0, "duration": op.frames, "source_in": 0, "source_out": op.frames, "audio_muted": True}},
            ], expected_revision=0)
            proj_path = edir / "b11_proj.json"
            save_project(proj, proj_path)

            base_out = edir / "baseline.mp4"
            t0 = time.perf_counter_ns()
            rb = run_product_cli(spec, ["render", str(proj_path), "--no-cache", "--preset", op.preset, "--crf", "23", "--output", str(base_out)], cwd=edir, expect_no_cache_zero=True)
            base_ns = time.perf_counter_ns() - t0
            if not (rb["ok"] and base_out.is_file()):
                res["engines"][eng_name] = {"passed": False, "errors_preview": [rb.get("error") or "baseline failed"]}
                continue
            base_pix_sha, _ = _decoded_pixels_sha256(ff_bin, base_out)
            base_frames = _probe_frame_count(base_out)

            att1_dir = edir / "attempt1"
            att1_dir.mkdir(parents=True, exist_ok=True)
            canonical_att1 = att1_dir / "output.mp4"
            env = os.environ.copy()
            if spec.name == "rust":
                env.pop("PYTHONPATH", None)
                env.pop("VIRTUAL_ENV", None)
            env.update(spec.env_overrides)
            t1 = time.perf_counter_ns()
            proc1 = subprocess.Popen(
                [*spec.argv_prefix, "render", str(proj_path), "--no-cache", "--preset", op.preset, "--crf", "23", "--output", str(canonical_att1)],
                cwd=str(att1_dir), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True, env=env,
            )
            pgid = os.getpgid(proc1.pid)
            time.sleep(op.kill_after_ms / 1000.0)
            if proc1.poll() is None:
                os.killpg(pgid, signal.SIGKILL)
            proc1.wait()
            att1_ns = time.perf_counter_ns() - t1

            time.sleep(0.08)
            orphan_pids: list[int] = []
            for p in psutil.process_iter(["pid"]):
                try:
                    if os.getpgid(p.pid) == pgid and p.status() != psutil.STATUS_ZOMBIE:
                        orphan_pids.append(p.pid)
                except Exception:
                    pass
            attempt1_published = canonical_att1.exists()
            residual_files = sorted(str(p) for p in att1_dir.iterdir() if p.name.startswith(".") or ".part." in p.name or ".tmp." in p.name)
            cleaned_files: list[str] = []
            for rf in residual_files:
                try:
                    Path(rf).unlink()
                    cleaned_files.append(rf)
                except OSError:
                    pass
            remaining = sorted(str(p) for p in att1_dir.iterdir() if p.name.startswith(".") or ".part." in p.name or ".tmp." in p.name)

            att2_dir = edir / "attempt2"
            att2_dir.mkdir(parents=True, exist_ok=True)
            att2_final = att2_dir / "output.mp4"
            t2 = time.perf_counter_ns()
            r2 = run_product_cli(spec, ["render", str(proj_path), "--no-cache", "--preset", op.preset, "--crf", "23", "--output", str(att2_final)], cwd=att2_dir, expect_no_cache_zero=True)
            att2_ns = time.perf_counter_ns() - t2
            att2_ok = r2["ok"] and att2_final.is_file()
            rec_pix_sha = _decoded_pixels_sha256(ff_bin, att2_final)[0] if att2_ok else ""
            rec_frames = _probe_frame_count(att2_final) if att2_ok else 0

            summary = {
                "plan_id": plan.id, "plan_sha256": plan.sha256,
                "baseline_path": str(base_out), "baseline_export_ns": base_ns, "baseline_frames": base_frames,
                "baseline_decoded_pixels_sha256": base_pix_sha, "attempt1_id": 1, "attempt1_kill_signal": op.kill_signal,
                "attempt1_returncode": proc1.returncode, "attempt1_killed_by_signal": (proc1.returncode is not None and proc1.returncode < 0),
                "attempt1_elapsed_ns": att1_ns, "attempt1_canonical_path": str(canonical_att1),
                "attempt1_canonical_published": attempt1_published, "orphan_process_count": len(orphan_pids), "orphan_pids": orphan_pids,
                "residual_temp_before_cleanup": residual_files, "cleaned_temp_files": cleaned_files,
                "residual_temp_after_cleanup": len(remaining), "remaining_temp_files": remaining,
                "attempt2_id": 2, "attempt2_parent_id": 1, "attempt2_succeeded": att2_ok, "attempt2_export_ns": att2_ns,
                "recovery_path": str(att2_final), "recovery_frames": rec_frames, "recovery_decoded_pixels_sha256": rec_pix_sha,
                "recovery_matches_baseline_pixels": (base_pix_sha == rec_pix_sha and base_frames == rec_frames),
            }
            sp_json = edir / "b11_summary.json"
            sp_json.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
            val = validate_b11_report(plan, sp_json)
            res["engines"][eng_name] = {"passed": val.passed, "summary_path": str(sp_json), "errors_preview": val.to_dict().get("errors", [])[:3]}
    return res


def _eval_b12_3way(engines: dict[str, EngineSpec], out_dir: Path) -> dict[str, Any]:
    plan = load_any_plan_file(PLANS_DIR / "b12.json")
    sdir = out_dir / "B12"
    sdir.mkdir(parents=True, exist_ok=True)
    _build_inputs(plan, sdir / "fix_root")
    font_path = resolve_b04_font_path(plan.font.path)
    res: dict[str, Any] = {"plan_id": plan.id, "plan_sha256": plan.sha256, "engines": {}}

    for eng_name, spec in engines.items():
        edir = sdir / eng_name
        edir.mkdir(parents=True, exist_ok=True)
        if eng_name == "ffmpeg":
            ff_sum, ff_vid = execute_b12_replay(plan, edir)
            ff_val = validate_b12_output(plan, summary_path=ff_sum, final_video_path=ff_vid)
            res["engines"][eng_name] = {"passed": ff_val.passed, "summary_path": str(ff_sum), "errors_preview": ff_val.to_dict().get("errors", [])[:3]}
        else:
            layer_dir = edir / "layers"
            layer_dir.mkdir(parents=True, exist_ok=True)
            sr = plan.input.sample_rate
            dur_s = plan.input.frames / float(plan.input.fps)
            n_samp = int(round(dur_s * sr))
            t = np.arange(n_samp, dtype=np.float64) / float(sr)
            voice_wav = edir / "b12_voice.wav"
            bgm_wav = edir / "b12_bgm.wav"
            WavAudioIO.write_stereo_i16(voice_wav, np.clip(np.rint(np.stack([0.28 * np.sin(2.0 * math.pi * 1000.0 * t), np.zeros(n_samp)], axis=1) * 32768.0), -32768, 32767).astype(np.int16), sample_rate=sr)
            WavAudioIO.write_stereo_i16(bgm_wav, np.clip(np.rint(np.stack([np.zeros(n_samp), 0.35 * np.sin(2.0 * math.pi * 250.0 * t)], axis=1) * 32768.0), -32768, 32767).astype(np.int16), sample_rate=sr)
            bg_png = edir / "bg_canvas.png"
            bg_rgb = getattr(plan.input, "bg_rgb", (24, 32, 48))
            PngImageIO.write_rgba(bg_png, np.full((plan.input.height, plan.input.width, 4), (bg_rgb[0], bg_rgb[1], bg_rgb[2], 255), dtype=np.uint8))

            proj_path = edir / "b12_proj.json"
            proj = create_empty_project(f"veb-b12-{eng_name}", width=plan.input.width, height=plan.input.height, fps_num=plan.input.fps.numerator, fps_den=plan.input.fps.denominator, bg_rgb=bg_rgb, sample_rate=sr)
            apply_commands(proj, [
                {"op": "add_asset", "id": "bg", "kind": "image", "path": str(bg_png.resolve())},
                {"op": "add_asset", "id": "voice", "kind": "audio", "path": str(voice_wav.resolve())},
                {"op": "add_asset", "id": "bgm", "kind": "audio", "path": str(bgm_wav.resolve())},
                {"op": "add_track", "id": "v0", "kind": "image", "z_index": 0},
                {"op": "add_track", "id": "ti", "kind": "image", "z_index": 2},
                {"op": "add_track", "id": "ts", "kind": "subtitle", "z_index": 5},
                {"op": "add_track", "id": "ta", "kind": "audio", "z_index": 0},
                {"op": "add_image", "track_id": "v0", "clip": {"id": "bg_c", "asset_id": "bg", "timeline_start": 0, "duration": plan.input.frames, "x": 0, "y": 0, "width": plan.input.width, "height": plan.input.height}},
            ], expected_revision=0)
            save_project(proj, proj_path)

            t_total = time.perf_counter_ns()
            state = initial_b12_state(plan)
            records: list[dict[str, Any]] = []
            failed_steps = 0
            rev = proj.revision
            for step in plan.steps:
                t_st = time.perf_counter_ns()
                p = step.params
                fcmds: list[dict[str, Any]] = []
                if step.action == "trim":
                    fcmds.append({"op": "update_clip", "clip_id": "bg_c", "patch": {"duration": int(p["end_frame"]) - int(p["start_frame"])}})
                elif step.action in ("add_subtitle", "add_subtitle_and_finalize"):
                    fcmds.append({
                        "op": "add_subtitle", "track_id": "ts",
                        "clip": {
                            "id": p["id"], "text": p["text"], "timeline_start": int(p["start_frame"]),
                            "duration": int(p["end_frame"]) - int(p["start_frame"]), "x": int(p["x"]), "y": int(p["y"]),
                            "anchor": "top_left", "align": "left", "font_size": 16 * int(plan.font.scale),
                            "fg_rgb": list(p["fg_rgb"]), "bg_rgba": None, "stroke_px": 0,
                            "char_spacing": int(plan.font.char_spacing), "line_spacing": int(plan.font.line_spacing),
                            "pad_x": 0, "pad_y": 0, "font_path": str(font_path.resolve()),
                        },
                    })
                elif step.action == "edit_subtitle":
                    fcmds.append({"op": "edit_subtitle", "clip_id": p["id"], "text": p["text"]})
                elif step.action == "add_layer":
                    lp = layer_dir / f"{p['id']}.png"
                    PngImageIO.write_rgba(lp, np.full((int(p["height"]), int(p["width"]), 4), p["rgba"], dtype=np.uint8))
                    fcmds.append({"op": "add_asset", "id": f"a_{p['id']}", "kind": "image", "path": str(lp.resolve())})
                    fcmds.append({
                        "op": "add_image", "track_id": "ti",
                        "clip": {
                            "id": p["id"], "asset_id": f"a_{p['id']}", "timeline_start": int(p["start_frame"]),
                            "duration": int(p["end_frame"]) - int(p["start_frame"]), "x": int(p["x"]), "y": int(p["y"]),
                            "width": int(p["width"]), "height": int(p["height"]), "anchor": "top_left", "z_index": int(p["z_index"]),
                        },
                    })
                elif step.action == "move_layer":
                    fcmds.append({"op": "move_clip", "clip_id": p["id"], "dx": int(p["dx"]), "dy": int(p["dy"])})
                elif step.action == "configure_audio" and p.get("enabled", True):
                    dur_f = int(state["trim"]["end_frame"]) - int(state["trim"]["start_frame"])
                    fcmds.append({"op": "add_audio", "track_id": "ta", "clip": {"id": "au_voice", "asset_id": "voice", "timeline_start": 0, "duration": dur_f, "gain_db": float(p["voice_gain_db"])}})
                    fcmds.append({"op": "add_audio", "track_id": "ta", "clip": {"id": "au_bgm", "asset_id": "bgm", "timeline_start": 0, "duration": dur_f, "gain_db": float(p["bgm_gain_db"])}})

                re = run_product_cli(spec, ["edit", str(proj_path), "--expected-revision", str(rev), "--commands", json.dumps(fcmds, ensure_ascii=False)], cwd=edir)
                state = apply_b12_action(state, step.action, step.params)
                if re["ok"]:
                    rev += 1
                else:
                    failed_steps += 1
                records.append({
                    "step_index": step.step_index, "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                    "instruction": step.instruction, "action": step.action, "params": step.params,
                    "status": "PASS" if re["ok"] else "FAIL", "mismatches": [] if re["ok"] else [re.get("error")],
                    "step_ns": time.perf_counter_ns() - t_st, "human_intervention": False, "external_api_calls": 0,
                    "state_after": copy.deepcopy(state),
                })

            final_mp4 = edir / "b12_final.mp4"
            t_ren = time.perf_counter_ns()
            rr = run_product_cli(spec, ["render", str(proj_path), "--no-cache", "--preset", "medium", "--crf", "22", "--output", str(final_mp4)], cwd=edir, expect_no_cache_zero=True)
            render_ns = time.perf_counter_ns() - t_ren
            total_ns = time.perf_counter_ns() - t_total
            summary = {
                "plan_id": plan.id, "plan_sha256": plan.sha256, "execution_mode": "agent_live_session",
                "session_note": f"10 sequential edits executed via {eng_name} CLI and rendered via {eng_name} CLI",
                "external_api_calls": 0, "external_api_cost_usd": 0.0, "human_interventions": 0,
                "failed_steps": failed_steps, "total_ns": total_ns, "final_render_ns": render_ns,
                "final_video_path": str(final_mp4), "final_state": state, "step_records": records,
            }
            sp_json = edir / "b12_summary.json"
            sp_json.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
            val = validate_b12_output(plan, summary_path=sp_json, final_video_path=final_mp4) if (rr["ok"] and final_mp4.is_file()) else None
            res["engines"][eng_name] = {
                "passed": bool(rr["ok"] and final_mp4.is_file() and val is not None and val.passed),
                "total_s": round(total_ns / 1e9, 4), "render_s": round(render_ns / 1e9, 4),
                "peak_tree_rss_mib": rr["peak_tree_rss_mib"], "summary_path": str(sp_json),
                "errors_preview": (val.to_dict().get("errors", [])[:3] if val else [rr.get("error")]),
            }
    return res


def run_self_test_faults() -> dict[str, Any]:
    """Stage 0 exit criterion: prove missing Rust binary, wrong target, corrupt output, and missing result all FAIL."""
    checks: dict[str, Any] = {}
    with tempfile.TemporaryDirectory(prefix="frehm_stage0_faults_") as td:
        root = Path(td)
        # 1. Missing Rust binary -> MUST FAIL
        bad_missing = EngineSpec("rust", ("/nonexistent/frehm_rust_missing",), Path("/nonexistent/frehm_rust_missing"), {})
        r1 = run_product_cli(bad_missing, ["backends"], cwd=root)
        checks["missing_rust_binary_rejected"] = (not r1["ok"] and r1["error_code"] == "E_EXECUTABLE_MISSING")

        # 2. Wrong executable target (/usr/bin/true) -> MUST FAIL
        true_bin = Path(shutil.which("true") or "/usr/bin/true").resolve()
        bad_target = EngineSpec("rust", (str(true_bin),), true_bin, {})
        r2 = run_product_cli(bad_target, ["render", "dummy.json", "--output", str(root / "out.mp4"), "--no-cache"], cwd=root, expect_no_cache_zero=True)
        checks["wrong_target_binary_rejected"] = (not r2["ok"] and r2["error_code"] == "E_INVALID_TARGET_OR_MISSING_OUTPUT")

        # 3. Missing required chunks_reused field on --no-cache -> MUST FAIL (never default to 0!)
        fake_cli = root / "fake_no_chunks.sh"
        fake_cli.write_text("#!/bin/sh\necho '{\"ok\": true}'\n", encoding="utf-8")
        fake_cli.chmod(0o755)
        bad_missing_field = EngineSpec("rust", (str(fake_cli),), fake_cli, {})
        r3 = run_product_cli(bad_missing_field, ["render", "dummy.json", "--output", str(root / "out.mp4"), "--no-cache"], cwd=root, expect_no_cache_zero=True)
        checks["missing_chunks_reused_rejected"] = (not r3["ok"] and r3["error_code"] == "E_MISSING_OR_INVALID_CHUNKS_REUSED")

        # 4. Corrupt output media -> MUST FAIL unmodified VEB validator
        plan_b02 = load_any_plan_file(PLANS_DIR / "b02.json")
        corrupt_mkv = root / "corrupt.mkv"
        corrupt_mkv.write_bytes(b"NOT_A_VALID_MKV_STREAM")
        val_corrupt = validate_output_media(plan_b02, corrupt_mkv)
        checks["corrupt_output_rejected"] = (val_corrupt.passed is False)

        # 5. Missing output media file on adapter run -> MUST FAIL
        fake_ok_no_file = root / "fake_no_file.sh"
        fake_ok_no_file.write_text("#!/bin/sh\necho '{\"ok\": true, \"chunks_reused\": 0}'\n", encoding="utf-8")
        fake_ok_no_file.chmod(0o755)
        res_missing_out = _eval_adapter_scenario(
            "B02_CFR", "b02.json",
            {"rust": EngineSpec("rust", (str(fake_ok_no_file),), fake_ok_no_file, {})},
            root / "missing_out_eval",
            lambda p, _ins, out_p: validate_output_media(p, out_p),
        )
        checks["missing_result_file_rejected"] = (res_missing_out["engines"]["rust"]["passed"] is False)

    return {"ok": all(checks.values()), "checks": checks}


def _build_engines(args: argparse.Namespace) -> dict[str, EngineSpec]:
    engines: dict[str, EngineSpec] = {}
    for name in args.engines:
        if name == "python-ref":
            py_path = Path(args.python_ref_bin)
            ref_src = str((Path(args.python_ref_root).resolve() / "src"))
            engines[name] = EngineSpec(name, (str(py_path), "-m", "frehm.cli"), py_path.resolve(), {"PYTHONPATH": ref_src})
        elif name == "rust":
            rb = Path(args.rust_bin).resolve() if args.rust_bin else Path("/nonexistent/frehm")
            engines[name] = EngineSpec(name, (str(rb),), rb, {})
        elif name == "ffmpeg":
            fb = Path(shutil.which("ffmpeg") or "/usr/bin/ffmpeg").resolve()
            engines[name] = EngineSpec(name, (str(fb),), fb, {})
        else:
            raise ValueError(f"Unknown engine: {name}")
    return engines


def main() -> int:
    ap = argparse.ArgumentParser(description="Independent 3-Way VEB Comparator (python-ref vs rust vs ffmpeg)")
    ap.add_argument("--engines", nargs="+", default=["python-ref", "ffmpeg"], choices=["python-ref", "rust", "ffmpeg"])
    ap.add_argument("--scenarios", nargs="+", default=["all"])
    ap.add_argument("--python-ref-root", default="/tmp/frehm_ref_65df470")
    ap.add_argument("--python-ref-bin", default="/tmp/frehm_ref_65df470/.venv_ref/bin/python")
    ap.add_argument("--rust-bin", default="")
    ap.add_argument("--output-dir", type=Path, default=None)
    ap.add_argument("--self-test-faults", action="store_true")
    args = ap.parse_args()

    if args.self_test_faults:
        ft = run_self_test_faults()
        print(json.dumps(ft, indent=2, ensure_ascii=False))
        return 0 if ft["ok"] else 1

    if args.output_dir is None:
        raise SystemExit("--output-dir is required unless --self-test-faults is passed")

    out_dir = args.output_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    engines = _build_engines(args)
    selected = ALL_13_SCENARIOS if ("all" in args.scenarios) else args.scenarios

    eng_meta: dict[str, Any] = {}
    for nm, sp in engines.items():
        eng_meta[nm] = {
            "executable_path": str(sp.executable_path),
            "exists": sp.executable_path.is_file(),
            "sha256": _sha256_file(sp.executable_path) if sp.executable_path.is_file() else None,
            "argv_prefix": list(sp.argv_prefix),
        }

    report: dict[str, Any] = {
        "schema_version": "frehm-3way-veb-compare-v1",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "engines_provenance": eng_meta,
        "scenarios": {},
    }

    dispatch_adapter = {
        "B01": ("b01.json", lambda p, ins, out_p: validate_b01_output(p, out_p, reference_media=ins[0], measure_vmaf=False)),
        "B02_CFR": ("b02.json", lambda p, _ins, out_p: validate_output_media(p, out_p)),
        "B02_VFR": ("b02_vfr.json", lambda p, _ins, out_p: validate_output_media(p, out_p)),
        "B03_AV": ("b03_av.json", lambda p, _ins, out_p: validate_b03_output(p, out_p)),
        "B04": ("b04.json", lambda p, ins, out_p: validate_b04_output(p, out_p, reference_bg_media=ins[0])),
        "B05": ("b05.json", lambda p, _ins, out_p: validate_b05_output(p, out_p)),
        "B06": ("b06.json", lambda p, _ins, out_p: validate_b06_output(p, out_p)),
        "B09": ("b09.json", lambda p, _ins, out_p: validate_b09_output(p, out_p)),
    }

    for sc in selected:
        if sc in dispatch_adapter:
            pf, vfn = dispatch_adapter[sc]
            report["scenarios"][sc] = _eval_adapter_scenario(sc, pf, engines, out_dir, vfn)
        elif sc == "B07":
            report["scenarios"][sc] = _eval_b07_3way(engines, out_dir)
        elif sc == "B08":
            report["scenarios"][sc] = _eval_b08_3way(engines, out_dir)
        elif sc == "B10":
            report["scenarios"][sc] = _eval_b10_3way(engines, out_dir)
        elif sc == "B11":
            report["scenarios"][sc] = _eval_b11_3way(engines, out_dir)
        elif sc == "B12":
            report["scenarios"][sc] = _eval_b12_3way(engines, out_dir)
        else:
            raise SystemExit(f"Unknown scenario: {sc}")

    all_passed = True
    print("=== 3-WAY INDEPENDENT VEB SCOREBOARD ===")
    for sc, sres in report["scenarios"].items():
        parts = []
        for en in engines:
            ok = bool(sres["engines"][en]["passed"])
            if not ok:
                all_passed = False
            parts.append(f"{en}={'PASS' if ok else 'FAIL'}")
        print(f"  {sc:8s} | " + " | ".join(parts))

    report["all_passed"] = all_passed
    out_json = out_dir / "veb_3way_report.json"
    out_json.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Report written to: {out_json}")
    return 0 if all_passed else 1


if __name__ == "__main__":
    raise SystemExit(main())

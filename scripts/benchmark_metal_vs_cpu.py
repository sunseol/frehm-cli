#!/usr/bin/env python3
"""Phase 3 benchmark: real macOS Metal GPU shader compositor vs Native C11 CPU vs Pure NumPy,
plus end-to-end VEB B05 (10 RGBA layers) and B09 (4K -> 1080x1920) validation on GPU vs CPU.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import psutil

from frehm.core.compositor import blend_rgba_onto_rgb
from frehm.core.spatial import apply_spatial_transform
from frehm.native import native_cpu_info
from frehm.native.metal import MetalLayerOp, metal_compose_frame, metal_gpu_info, reset_metal_counters
from veb.adapters.frehm_adapter import FrehmAdapter
from veb.scenarios.registry import get_scenario_handler, load_any_plan_file
from veb.validators.b05 import validate_b05_output
from veb.validators.b09 import validate_b09_output

REPO_ROOT = Path(__file__).resolve().parents[1]
PLANS_DIR = REPO_ROOT / "plans"


def _bench_kernel_workload(
    *,
    name: str,
    src_w: int,
    src_h: int,
    dst_w: int,
    dst_h: int,
    rot_deg: int,
    n_layers: int,
    n_frames: int,
) -> dict[str, Any]:
    rng = np.random.default_rng(777)
    src = rng.integers(0, 256, size=(src_h, src_w, 3), dtype=np.uint8)
    overlays = [rng.integers(0, 256, size=(180, 240, 4), dtype=np.uint8) for _ in range(n_layers)]
    rot_w, rot_h = (src_h, src_w) if rot_deg in (90, 270) else (src_w, src_h)

    ops = [MetalLayerOp(image=src, dst_x=0, dst_y=0, dst_w=dst_w, dst_h=dst_h, rotation_deg=rot_deg, crop=(0, 0, rot_w, rot_h), opacity=1.0)]
    for i, ov in enumerate(overlays):
        ops.append(MetalLayerOp(image=ov, dst_x=30 + (i * 55) % max(1, dst_w - 240), dst_y=40 + (i * 95) % max(1, dst_h - 180), dst_w=240, dst_h=180, opacity=0.85))

    # 1. Metal GPU
    reset_metal_counters()
    gpu_buf = np.empty((dst_h, dst_w, 3), dtype=np.uint8)
    # Warmup 2 frames
    for _ in range(2):
        metal_compose_frame(width=dst_w, height=dst_h, bg_rgb=(0, 0, 0), layers=ops, out_rgb=gpu_buf)
    reset_metal_counters()
    t0 = time.perf_counter()
    for _ in range(n_frames):
        metal_compose_frame(width=dst_w, height=dst_h, bg_rgb=(0, 0, 0), layers=ops, out_rgb=gpu_buf)
    gpu_wall = time.perf_counter() - t0
    gpu_stats = metal_gpu_info()

    # 2. Native C11 CPU
    os.environ.pop("FREHM_DISABLE_NATIVE", None)
    cpu_buf = np.empty((dst_h, dst_w, 3), dtype=np.uint8)
    apply_spatial_transform(src, rotation_deg=rot_deg, crop=(0, 0, rot_w, rot_h), target_w=dst_w, target_h=dst_h, resize_mode="exact", dst=cpu_buf)
    t0 = time.perf_counter()
    for _ in range(n_frames):
        apply_spatial_transform(src, rotation_deg=rot_deg, crop=(0, 0, rot_w, rot_h), target_w=dst_w, target_h=dst_h, resize_mode="exact", dst=cpu_buf)
        for lay in ops[1:]:
            blend_rgba_onto_rgb(cpu_buf, lay.image, lay.dst_x, lay.dst_y, opacity=lay.opacity)
    c11_wall = time.perf_counter() - t0
    max_diff_vs_c11 = int(np.max(np.abs(gpu_buf.astype(np.int16) - cpu_buf.astype(np.int16))))

    # 3. Pure NumPy baseline (5 frames scaled to n_frames to avoid taking minutes on 4K)
    np_frames = min(5, n_frames)
    os.environ["FREHM_DISABLE_NATIVE"] = "1"
    try:
        t0 = time.perf_counter()
        np_buf = None
        for _ in range(np_frames):
            np_buf = apply_spatial_transform(src, rotation_deg=rot_deg, crop=(0, 0, rot_w, rot_h), target_w=dst_w, target_h=dst_h, resize_mode="exact").copy()
            for lay in ops[1:]:
                blend_rgba_onto_rgb(np_buf, lay.image, lay.dst_x, lay.dst_y, opacity=lay.opacity)
        np_wall_per_f = (time.perf_counter() - t0) / float(np_frames)
    finally:
        os.environ.pop("FREHM_DISABLE_NATIVE", None)

    assert np_buf is not None
    max_diff_vs_np = int(np.max(np.abs(gpu_buf.astype(np.int16) - np_buf.astype(np.int16))))
    return {
        "workload": name,
        "frames": n_frames,
        "gpu_wall_s": round(gpu_wall, 4),
        "gpu_fps": round(n_frames / gpu_wall, 1),
        "gpu_kernel_ms_total": gpu_stats["total_gpu_kernel_ms"],
        "gpu_kernel_ms_per_frame": round(gpu_stats["total_gpu_kernel_ms"] / n_frames, 3),
        "gpu_dispatches": gpu_stats["total_dispatches"],
        "native_c11_wall_s": round(c11_wall, 4),
        "native_c11_fps": round(n_frames / c11_wall, 1),
        "pure_numpy_est_wall_s": round(np_wall_per_f * n_frames, 4),
        "pure_numpy_fps": round(1.0 / np_wall_per_f, 1),
        "speedup_gpu_vs_c11": round(c11_wall / gpu_wall, 2),
        "speedup_gpu_vs_numpy": round((np_wall_per_f * n_frames) / gpu_wall, 2),
        "max_pixel_diff_gpu_vs_c11": max_diff_vs_c11,
        "max_pixel_diff_gpu_vs_numpy": max_diff_vs_np,
    }


def _bench_e2e_veb(out_dir: Path, sc_key: str, plan_name: str, validator_fn) -> dict[str, Any]:
    plan = load_any_plan_file(PLANS_DIR / plan_name)
    sdir = out_dir / sc_key
    handler = get_scenario_handler(plan)
    fdir = sdir / "fix"; mdir = sdir / "man"
    fdir.mkdir(parents=True, exist_ok=True); mdir.mkdir(parents=True, exist_ok=True)
    handler.build_fixtures(plan, output_dir=fdir, manifests_dir=mdir)
    inputs = handler.verify_inputs(plan, manifests_dir=mdir).input_paths
    adapter = FrehmAdapter()

    row: dict[str, Any] = {}
    for backend in ("gpu", "cpu"):
        bdir = sdir / backend
        job = adapter.prepare(plan, workdir=bdir, input_path=inputs[0], input_paths=inputs)
        spec = adapter.build(job)
        argv = list(spec.argv) + ["--backend", backend]
        # Warmup 1x then measured 3x
        subprocess.run(argv, cwd=str(spec.cwd), capture_output=True, text=True, check=True)
        walls = []
        last_j = {}
        for _ in range(3):
            t0 = time.perf_counter()
            r = subprocess.run(argv, cwd=str(spec.cwd), capture_output=True, text=True, check=True)
            walls.append(round(time.perf_counter() - t0, 4))
            last_j = json.loads(r.stdout)
        vrep = validator_fn(plan, spec.expected_output_path)
        walls.sort()
        row[backend] = {
            "veb_passed": bool(vrep.passed),
            "wall_median_s": walls[1],
            "wall_trials_s": walls,
            "peak_rss_mb": last_j.get("peak_rss_mb"),
            "backend_used": last_j.get("backend_used"),
            "gpu_device_name": last_j.get("gpu_device_name"),
            "gpu_dispatches": last_j.get("gpu_dispatches"),
            "gpu_frames_rendered": last_j.get("gpu_frames_rendered"),
            "gpu_kernel_ms": last_j.get("gpu_kernel_ms"),
            "stage_timings": last_j.get("stage_timings"),
        }
    return row


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--output-dir", type=Path, required=True)
    args = ap.parse_args()
    out_dir = args.output_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    report = {
        "hardware": {
            "metal_gpu": metal_gpu_info(),
            "native_cpu": native_cpu_info(),
        },
        "compositor_kernels": [
            _bench_kernel_workload(name="1080p_10_rgba_layers", src_w=1920, src_h=1080, dst_w=1920, dst_h=1080, rot_deg=0, n_layers=10, n_frames=60),
            _bench_kernel_workload(name="4k_rot90_crop_scale_1080x1920_plus_10_rgba_layers", src_w=3840, src_h=2160, dst_w=1080, dst_h=1920, rot_deg=90, n_layers=10, n_frames=30),
        ],
        "veb_e2e": {
            "B05": _bench_e2e_veb(out_dir, "B05", "b05.json", validate_b05_output),
            "B09": _bench_e2e_veb(out_dir, "B09", "b09.json", validate_b09_output),
        },
    }
    out_p = out_dir / "metal_vs_cpu_benchmark.json"
    out_p.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

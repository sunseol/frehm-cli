#!/usr/bin/env python3
"""Controlled R7 stage-level profiler for comparing R6 baseline vs R7 candidate binaries.

Measures wall_s, tree CPU_s, peak tree RSS (MiB), output bytes/SHA-256, and engine stage_timings
across all R7 target workloads (keeping overlapping timings strictly separate).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import statistics
import sys
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import benchmark_perf_uncached as bpu  # noqa: E402
from frehm.commands import apply_commands, save_project  # noqa: E402
from frehm.model import create_empty_project  # noqa: E402
from run_rust_migration_compare import PLANS_DIR, EngineSpec, _build_inputs, run_product_cli  # noqa: E402
from veb.adapters.frehm_adapter import FrehmAdapter  # noqa: E402
from veb.scenarios.registry import load_any_plan_file  # noqa: E402


def _sha256(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _measure(spec: EngineSpec, argv: list[str], cwd: Path, repeats: int) -> dict[str, Any]:
    runs = []
    for i in range(repeats + 1):
        res = run_product_cli(spec, argv, cwd=cwd, timeout_s=120)
        assert res["returncode"] == 0, f"CLI failed rc={res['returncode']}: {argv}\n{res}"
        data = res.get("json") or {}
        if i > 0:
            runs.append(
                {
                    "wall_s": round(float(res["wall_s"]), 5),
                    "cpu_s": round(float(res["tree_cpu_s"]), 5),
                    "peak_rss_mib": round(float(res["peak_tree_rss_mib"]), 2),
                    "stage_timings": {k: round(float(v), 5) for k, v in (data.get("stage_timings") or {}).items()},
                    "chunks_reused": data.get("chunks_reused"),
                    "chunks_rendered": data.get("chunks_rendered"),
                    "backend_used": data.get("backend_used"),
                }
            )
    mid = sorted(runs, key=lambda r: r["wall_s"])[len(runs) // 2]
    return {
        "repeats": repeats,
        "median_wall_s": round(statistics.median(r["wall_s"] for r in runs), 5),
        "median_cpu_s": round(statistics.median(r["cpu_s"] for r in runs), 5),
        "max_rss_mib": round(max(r["peak_rss_mib"] for r in runs), 2),
        "raw_wall_s": [r["wall_s"] for r in runs],
        "median_run": mid,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bin", required=True, help="Path to Frehm Rust binary to profile")
    ap.add_argument("--out", required=True, help="Output JSON report path")
    ap.add_argument("--repeats", type=int, default=5)
    ap.add_argument("--py-ref-root", default="/tmp/frehm_ref_65df470")
    ap.add_argument("--only", default="", help="Optional comma-separated subset of workloads")
    args = ap.parse_args()

    bin_path = Path(args.bin).resolve()
    assert bin_path.is_file(), f"Missing binary: {bin_path}"
    py_ref_root = Path(args.py_ref_root).resolve()
    py_ref_bin = py_ref_root / ".venv_ref" / "bin" / "python"
    only_set = {x.strip() for x in args.only.split(",") if x.strip()} if args.only else set()

    def want(name: str) -> bool:
        return (not only_set) or (name in only_set)

    spec = EngineSpec(name="rust", argv_prefix=(str(bin_path),), executable_path=bin_path, env_overrides={})
    out_data: dict[str, Any] = {
        "binary_path": str(bin_path),
        "binary_sha256": _sha256(bin_path),
        "repeats": args.repeats,
        "note_overlapping_timings": "stage_timings.encode_s spans the streaming render loop including decode_s and compose_s; do not sum them directly.",
        "workloads": {},
    }

    with tempfile.TemporaryDirectory(prefix="frehm_r7_prof_") as td:
        w = Path(td)
        if any(want(n) for n in ("perf6_B09_4K_CPU", "perf6_B09_4K_GPU", "perf6_B03_AV", "perf6_B01_HD")):
            pf_dir = w / "perf6"
            pf_dir.mkdir()
            fixtures = bpu._gen_fixtures(pf_dir, str(py_ref_bin), py_ref_root / "src")
            fixtures["B03_AV"]["frehm_args"] = ["--lossless", "--pixel-format", "yuv420p", "--no-cache"]
            for name, fkey, extra in [
                ("perf6_B09_4K_CPU", "B09_4K", ["--backend", "cpu"]),
                ("perf6_B09_4K_GPU", "B09_4K", ["--backend", "gpu"]),
                ("perf6_B03_AV", "B03_AV", []),
                ("perf6_B01_HD", "B01", []),
            ]:
                if not want(name):
                    continue
                fx = fixtures[fkey]
                outp = pf_dir / f"out_{name}{fx['ext']}"
                argv = ["render", str(fx["project"]), "--output", str(outp), *fx["frehm_args"], *extra]
                m = _measure(spec, argv, pf_dir, args.repeats)
                m["output_bytes"] = outp.stat().st_size
                m["output_sha256"] = _sha256(outp)
                out_data["workloads"][name] = m
                print(
                    f"[PROF] {name:18s}: wall={m['median_wall_s']*1000:7.1f}ms cpu={m['median_cpu_s']*1000:7.1f}ms rss={m['max_rss_mib']:6.1f}MiB stages={m['median_run']['stage_timings']}",
                    flush=True,
                )

        veb_dir = w / "veb"
        veb_dir.mkdir()
        adapter = FrehmAdapter()
        for sc, plan_file, extra in [
            ("veb_B09_CPU", "b09.json", ["--backend", "cpu"]),
            ("veb_B09_GPU", "b09.json", ["--backend", "gpu"]),
            ("veb_B03_AV", "b03_av.json", []),
            ("veb_B01", "b01.json", []),
            ("veb_B06", "b06.json", []),
            ("veb_B02_VFR", "b02_vfr.json", []),
        ]:
            if not want(sc):
                continue
            plan = load_any_plan_file(PLANS_DIR / plan_file)
            sdir = veb_dir / sc
            sdir.mkdir()
            inputs = _build_inputs(plan, sdir / "inputs")
            job = adapter.prepare(plan, workdir=sdir / "work", input_path=inputs[0])
            if len(inputs) > 1:
                job = replace(job, input_paths=tuple(inputs))
            cspec = adapter.build(job)
            raw_argv = list(cspec.argv)
            idx = raw_argv.index("render")
            argv = raw_argv[idx:] + list(extra)
            if "--no-cache" not in argv:
                argv.append("--no-cache")
            outp = Path(argv[argv.index("--output") + 1])
            m = _measure(spec, argv, cspec.cwd, args.repeats)
            m["output_bytes"] = outp.stat().st_size
            m["output_sha256"] = _sha256(outp)
            out_data["workloads"][sc] = m
            print(
                f"[PROF] {sc:18s}: wall={m['median_wall_s']*1000:7.1f}ms cpu={m['median_cpu_s']*1000:7.1f}ms rss={m['max_rss_mib']:6.1f}MiB stages={m['median_run']['stage_timings']}",
                flush=True,
            )

        if want("veb_B08_move") or want("veb_B08_restore"):
            p8 = load_any_plan_file(PLANS_DIR / "b08.json")
            s8 = veb_dir / "veb_B08"
            s8.mkdir()
            in8 = _build_inputs(p8, s8 / "inputs")
            bg8, lp8 = in8[0], in8[1:]
            bp8 = p8.base_plan
            seg8 = int(p8.edit_op.segment_frames)
            proj = create_empty_project(
                "p8-prof",
                width=bp8.input.width,
                height=bp8.input.height,
                fps_num=bp8.input.fps.numerator,
                fps_den=bp8.input.fps.denominator,
                bg_rgb=getattr(bp8.input, "bg_rgb", (0, 0, 0)),
            )
            cmds: list[dict[str, Any]] = [
                {"op": "add_asset", "id": "bg", "kind": "video", "path": str(bg8.resolve())},
                {"op": "add_track", "id": "v0", "kind": "video", "z_index": 0},
                {"op": "add_track", "id": "ti", "kind": "image", "z_index": 2},
                {"op": "add_clip", "track_id": "v0", "clip": {"id": "bg_c", "asset_id": "bg", "timeline_start": 0, "duration": bp8.input.frames, "source_in": 0, "source_out": bp8.input.frames, "audio_muted": True}},
            ]
            for layer, lp in zip(bp8.composite_op.layers, lp8):
                cmds.append({"op": "add_asset", "id": f"a_{layer.id}", "kind": "image", "path": str(lp.resolve())})
                cmds.append({"op": "add_image", "track_id": "ti", "clip": {"id": layer.id, "asset_id": f"a_{layer.id}", "timeline_start": layer.start_frame, "duration": layer.end_frame - layer.start_frame, "x": layer.x, "y": layer.y, "width": layer.width, "height": layer.height, "anchor": layer.anchor, "z_index": layer.z_index}})
            apply_commands(proj, cmds, expected_revision=0)
            p_v0 = s8 / "v0.json"
            save_project(proj, p_v0)
            pristine_cache = s8 / "pristine_cache"
            r_cold = run_product_cli(spec, ["render", str(p_v0), "--output", str(s8 / "base.mp4"), "--cache-dir", str(pristine_cache), "--chunk-frames", str(seg8), "--codec", "libx264", "--preset", "medium", "--crf", "23"], cwd=s8)
            assert r_cold["ok"]
            p_mv = s8 / "mv.json"
            shutil.copy2(p_v0, p_mv)
            assert run_product_cli(spec, ["edit", str(p_mv), "--expected-revision", str(proj.revision), "--commands", json.dumps([{"op": "move_clip", "clip_id": p8.edit_op.target_layer_id, "dx": p8.edit_op.dx, "dy": p8.edit_op.dy}])], cwd=s8)["ok"]
            p_rs = s8 / "rs.json"
            shutil.copy2(p_mv, p_rs)
            assert run_product_cli(spec, ["edit", str(p_rs), "--expected-revision", str(proj.revision + 1), "--commands", json.dumps([{"op": "move_clip", "clip_id": p8.edit_op.target_layer_id, "dx": -p8.edit_op.dx, "dy": -p8.edit_op.dy}])], cwd=s8)["ok"]

            mv_runs, rs_runs = [], []
            for i in range(args.repeats + 1):
                crun = s8 / f"cache_{i}"
                shutil.copytree(pristine_cache, crun)
                rm = run_product_cli(spec, ["render", str(p_mv), "--output", str(s8 / f"mv_{i}.mp4"), "--cache-dir", str(crun), "--chunk-frames", str(seg8), "--codec", "libx264", "--preset", "medium", "--crf", "23"], cwd=s8)
                rr = run_product_cli(spec, ["render", str(p_rs), "--output", str(s8 / f"rs_{i}.mp4"), "--cache-dir", str(crun), "--chunk-frames", str(seg8), "--codec", "libx264", "--preset", "medium", "--crf", "23"], cwd=s8)
                assert rm["ok"] and rr["ok"]
                if i > 0:
                    dm, dr = rm.get("json") or {}, rr.get("json") or {}
                    mv_runs.append({"wall_s": round(float(rm["wall_s"]), 5), "cpu_s": round(float(rm["tree_cpu_s"]), 5), "peak_rss_mib": round(float(rm["peak_tree_rss_mib"]), 2), "chunks_reused": dm.get("chunks_reused"), "stage_timings": {k: round(float(v), 5) for k, v in (dm.get("stage_timings") or {}).items()}})
                    rs_runs.append({"wall_s": round(float(rr["wall_s"]), 5), "cpu_s": round(float(rr["tree_cpu_s"]), 5), "peak_rss_mib": round(float(rr["peak_tree_rss_mib"]), 2), "chunks_reused": dr.get("chunks_reused"), "stage_timings": {k: round(float(v), 5) for k, v in (dr.get("stage_timings") or {}).items()}})
                shutil.rmtree(crun, ignore_errors=True)
            for name, runs in [("veb_B08_move", mv_runs), ("veb_B08_restore", rs_runs)]:
                if not want(name):
                    continue
                mid = sorted(runs, key=lambda r: r["wall_s"])[len(runs) // 2]
                m = {
                    "repeats": args.repeats,
                    "median_wall_s": round(statistics.median(r["wall_s"] for r in runs), 5),
                    "median_cpu_s": round(statistics.median(r["cpu_s"] for r in runs), 5),
                    "max_rss_mib": round(max(r["peak_rss_mib"] for r in runs), 2),
                    "raw_wall_s": [r["wall_s"] for r in runs],
                    "median_run": mid,
                }
                out_data["workloads"][name] = m
                print(f"[PROF] {name:18s}: wall={m['median_wall_s']*1000:7.1f}ms cpu={m['median_cpu_s']*1000:7.1f}ms rss={m['max_rss_mib']:6.1f}MiB reused={mid['chunks_reused']} stages={mid['stage_timings']}", flush=True)

    out_path = Path(args.out).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(out_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Saved profile to {out_path}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

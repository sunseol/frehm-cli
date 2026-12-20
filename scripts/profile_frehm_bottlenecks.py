#!/usr/bin/env python3
"""Phase 2 end-to-end bottleneck profiler for Frehm across B01, B03_AV, B05, B07, B08, B09."""

from __future__ import annotations

import argparse
import cProfile
import io
import json
import pstats
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from frehm.commands import apply_commands, load_project
from frehm.engine import FrehmEngine, RenderOptions
from frehm.model import create_empty_project
from veb.adapters.frehm_adapter import FrehmAdapter
from veb.contracts.b04 import resolve_b04_font_path
from veb.scenarios.registry import get_scenario_handler, load_any_plan_file

REPO_ROOT = Path(__file__).resolve().parents[1]
PLANS_DIR = REPO_ROOT / "plans"


def _build_inputs(plan: Any, root: Path) -> tuple[Path, ...]:
    handler = get_scenario_handler(plan)
    fdir = root / "fixtures"
    mdir = root / "manifests"
    fdir.mkdir(parents=True, exist_ok=True)
    mdir.mkdir(parents=True, exist_ok=True)
    handler.build_fixtures(plan, output_dir=fdir, manifests_dir=mdir)
    return handler.verify_inputs(plan, manifests_dir=mdir).input_paths


def _top_cprofile(fn) -> tuple[Any, list[str]]:
    pr = cProfile.Profile()
    pr.enable()
    res = fn()
    pr.disable()
    s = io.StringIO()
    pstats.Stats(pr, stream=s).sort_stats("cumtime").print_stats(12)
    lines = [ln for ln in s.getvalue().splitlines() if ln.strip()][:16]
    return res, lines


def profile_suite(out_dir: Path, label: str) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    adapter = FrehmAdapter()
    engine = FrehmEngine()
    results: dict[str, Any] = {"label": label, "scenarios": {}}

    for sc_key, plan_file in [
        ("B01", "b01.json"),
        ("B03_AV", "b03_av.json"),
        ("B05", "b05.json"),
        ("B09", "b09.json"),
    ]:
        plan = load_any_plan_file(PLANS_DIR / plan_file)
        sdir = out_dir / sc_key
        inputs = _build_inputs(plan, sdir / "fix")
        job = adapter.prepare(plan, workdir=sdir / "run", input_path=inputs[0], input_paths=inputs)
        proj_path, flags = adapter._build_project_and_render_flags(job)
        proj = load_project(proj_path)

        # Parse RenderOptions matching CLI flags
        opts_kw: dict[str, Any] = {}
        i = 0
        while i < len(flags):
            f = flags[i]
            if f == "--lossless":
                opts_kw["lossless"] = True
            elif f == "--no-anti-clip":
                opts_kw["anti_clip"] = False
            elif f == "--codec":
                opts_kw["codec"] = flags[i + 1]; i += 1
            elif f == "--preset":
                opts_kw["preset"] = flags[i + 1]; i += 1
            elif f == "--crf":
                opts_kw["crf"] = int(flags[i + 1]); i += 1
            elif f == "--gop-size":
                opts_kw["gop_size"] = int(flags[i + 1]); i += 1
            elif f == "--bframes":
                opts_kw["bframes"] = int(flags[i + 1]); i += 1
            elif f == "--pixel-format":
                opts_kw["pixel_format"] = flags[i + 1]; i += 1
            i += 1
        opts = RenderOptions(**opts_kw)

        # Warmup 1x (in-process) then profiled run + isolated subprocess RSS/wall run
        r_res, top_lines = _top_cprofile(lambda: engine.render(proj, job.output_path, cache_dir=None, options=opts))

        # Fresh subprocess measurement for true process peak RSS & cold-start wall_s
        spec = adapter.build(job)
        t0 = time.perf_counter()
        sub = subprocess.run(list(spec.argv), cwd=str(spec.cwd), capture_output=True, text=True, check=True)
        sub_wall = round(time.perf_counter() - t0, 4)
        sub_json = json.loads(sub.stdout)

        results["scenarios"][sc_key] = {
            "inproc_wall_s": r_res.wall_s,
            "subproc_wall_s": sub_wall,
            "subproc_reported_wall_s": sub_json.get("wall_s"),
            "subproc_peak_rss_mb": sub_json.get("peak_rss_mb"),
            "stage_timings": sub_json.get("stage_timings"),
            "top_cprofile": top_lines,
        }
        print(
            f"[{label}] {sc_key:7s} | sub_wall={sub_wall:.4f}s | rss={sub_json.get('peak_rss_mb')}MB | stages={sub_json.get('stage_timings')}",
            flush=True,
        )

    # B07 & B08 cached partial edit profiling
    for sc_key, plan_file in [("B07", "b07.json"), ("B08", "b08.json")]:
        plan = load_any_plan_file(PLANS_DIR / plan_file)
        sdir = out_dir / sc_key
        inputs = _build_inputs(plan, sdir / "fix")
        bg_video = inputs[0]
        bp = plan.base_plan
        proj = create_empty_project(
            f"prof-{sc_key}",
            width=bp.input.width,
            height=bp.input.height,
            fps_num=bp.input.fps.numerator,
            fps_den=bp.input.fps.denominator,
            bg_rgb=getattr(bp.input, "bg_rgb", (0, 0, 0)),
        )
        cmds: list[dict[str, Any]] = [
            {"op": "add_asset", "id": "bg", "kind": "video", "path": str(bg_video.resolve())},
            {"op": "add_track", "id": "v0", "kind": "video", "z_index": 0},
            {"op": "add_clip", "track_id": "v0", "clip": {"id": "bg_c", "asset_id": "bg", "timeline_start": 0, "duration": bp.input.frames, "source_in": 0, "source_out": bp.input.frames, "audio_muted": True}},
        ]
        if sc_key == "B07":
            font_path = resolve_b04_font_path(bp.font.path)
            cmds.append({"op": "add_track", "id": "ts", "kind": "subtitle", "z_index": 5})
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
        else:
            cmds.append({"op": "add_track", "id": "ti", "kind": "image", "z_index": 2})
            for layer, lp in zip(bp.composite_op.layers, inputs[1:]):
                cmds.append({"op": "add_asset", "id": f"a_{layer.id}", "kind": "image", "path": str(lp.resolve())})
                cmds.append({
                    "op": "add_image", "track_id": "ti",
                    "clip": {
                        "id": layer.id, "asset_id": f"a_{layer.id}", "timeline_start": layer.start_frame,
                        "duration": layer.end_frame - layer.start_frame, "x": layer.x, "y": layer.y,
                        "width": layer.width, "height": layer.height, "anchor": layer.anchor, "z_index": layer.z_index,
                    },
                })
        apply_commands(proj, cmds, expected_revision=0)
        seg = int(plan.edit_op.segment_frames)
        opts = RenderOptions(codec="libx264", preset="medium", crf=23, chunk_frames=seg)
        cache_dir = sdir / ".cache"
        r_cold = engine.render(proj, sdir / "base.mp4", cache_dir=cache_dir, chunk_frames=seg, options=opts)
        if sc_key == "B07":
            apply_commands(proj, [{"op": "edit_subtitle", "clip_id": plan.edit_op.target_event_id, "text": plan.edit_op.edited_text}], expected_revision=proj.revision)
        else:
            apply_commands(proj, [{"op": "move_clip", "clip_id": plan.edit_op.target_layer_id, "dx": plan.edit_op.dx, "dy": plan.edit_op.dy}], expected_revision=proj.revision)
        r_partial, top_p = _top_cprofile(lambda: engine.render(proj, sdir / "partial.mp4", cache_dir=cache_dir, chunk_frames=seg, options=opts))
        r_full = engine.render(proj, sdir / "full.mp4", cache_dir=None, chunk_frames=seg, options=opts)
        results["scenarios"][sc_key] = {
            "cold_wall_s": r_cold.wall_s,
            "partial_cached_wall_s": r_partial.wall_s,
            "full_nocache_wall_s": r_full.wall_s,
            "chunks_reused": r_partial.chunks_reused,
            "chunks_rendered": r_partial.chunks_rendered,
            "partial_stage_timings": r_partial.stage_timings,
            "top_cprofile": top_p,
        }
        print(
            f"[{label}] {sc_key:7s} | cold={r_cold.wall_s:.4f}s | partial={r_partial.wall_s:.4f}s (reused={r_partial.chunks_reused}) | full={r_full.wall_s:.4f}s | stages={r_partial.stage_timings}",
            flush=True,
        )

    out_json = out_dir / f"profile_{label}.json"
    out_json.write_text(json.dumps(results, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return results


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--output-dir", type=Path, required=True)
    ap.add_argument("--label", default="before")
    args = ap.parse_args()
    profile_suite(args.output_dir.resolve(), args.label)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

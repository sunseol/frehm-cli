"""B08 scenario: image 10px move then restore with full re-render vs content-addressed segment cache."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from veb.adapters.base import CommandSpec, PreparedJob
from veb.adapters.ffmpeg import register_ffmpeg_builder
from veb.contracts.b05 import B05ScenarioPlan, resolve_anchor_top_left
from veb.contracts.b08 import B08ScenarioPlan, load_b08_plan_file, validate_b08_plan
from veb.fixtures.b05 import build_b05_fixture
from veb.fixtures.frame_id import verify_fixture_manifest
from veb.metrics import MetricRecord
from veb.scenarios.b05 import build_b05_ffmpeg_argv
from veb.scenarios.b07 import (
    _cleanup_stale_cache_temps,
    _commit_cached_segment_atomic,
    _concat_segments_lossless,
    _is_valid_cached_segment,
    _sha256_file_bytes,
)
from veb.scenarios.registry import (
    ScenarioHandler,
    ScenarioValidationOutcome,
    VerifiedInputs,
    register_scenario,
)
from veb.validators.b08 import validate_b08_output


@dataclass
class B08ExecutionResult:
    baseline_path: Path
    full_moved_path: Path
    full_restored_path: Path
    partial_moved_path: Path
    partial_restored_path: Path
    baseline_export_ns: int
    full_move_export_ns: int
    full_restore_export_ns: int
    partial_move_export_ns: int
    partial_restore_export_ns: int
    total_segments: int
    partial_move_segments_reencoded: int
    partial_restore_segments_reencoded: int

    def to_dict(self) -> dict[str, Any]:
        full_total = self.full_move_export_ns + self.full_restore_export_ns
        partial_total = self.partial_move_export_ns + self.partial_restore_export_ns
        return {
            "baseline_path": str(self.baseline_path),
            "full_moved_path": str(self.full_moved_path),
            "full_restored_path": str(self.full_restored_path),
            "partial_moved_path": str(self.partial_moved_path),
            "partial_restored_path": str(self.partial_restored_path),
            "baseline_export_ns": self.baseline_export_ns,
            "full_move_export_ns": self.full_move_export_ns,
            "full_restore_export_ns": self.full_restore_export_ns,
            "full_total_edit_ns": full_total,
            "partial_move_export_ns": self.partial_move_export_ns,
            "partial_restore_export_ns": self.partial_restore_export_ns,
            "partial_total_edit_ns": partial_total,
            "total_segments": self.total_segments,
            "partial_move_segments_reencoded": self.partial_move_segments_reencoded,
            "partial_restore_segments_reencoded": self.partial_restore_segments_reencoded,
            "move_speedup_ratio": round(self.full_move_export_ns / max(1, self.partial_move_export_ns), 3),
            "total_speedup_ratio": round(full_total / max(1, partial_total), 3),
        }


def _b05_segment_signature(
    plan: B05ScenarioPlan,
    sf: int,
    ef: int,
    *,
    source_video: Path,
    layer_png_paths: dict[str, Path],
    source_sha256: str | None = None,
    layer_hashes: dict[str, str] | None = None,
) -> str:
    src_sha = source_sha256 if source_sha256 is not None else _sha256_file_bytes(source_video)
    sorted_layers = sorted(plan.composite_op.layers, key=lambda ly: (ly.z_index, ly.id))
    active = []
    for ly in sorted_layers:
        if ly.end_frame > sf and ly.start_frame < ef:
            x0, y0 = resolve_anchor_top_left(ly.anchor, ly.x, ly.y, ly.width, ly.height)
            lsha = (
                layer_hashes[ly.id]
                if (layer_hashes is not None and ly.id in layer_hashes)
                else _sha256_file_bytes(layer_png_paths[ly.id])
            )
            active.append(
                {
                    "id": ly.id,
                    "png_sha256": lsha,
                    "z": ly.z_index,
                    "x0": x0,
                    "y0": y0,
                    "w": ly.width,
                    "h": ly.height,
                    "rgba": list(ly.rgba),
                    "sf": max(0, ly.start_frame - sf),
                    "ef": min(ef - sf, ly.end_frame - sf),
                }
            )
    payload = {
        "schema": "b08-seg-cache-v2",
        "source_sha256": src_sha,
        "sf": sf,
        "ef": ef,
        "w": plan.input.width,
        "h": plan.input.height,
        "fps": [plan.input.fps.numerator, plan.input.fps.denominator],
        "bg": list(plan.input.bg_rgb),
        "out": [
            plan.output.pixel_format,
            plan.output.color_primaries,
            plan.output.color_trc,
            plan.output.colorspace,
            plan.output.color_range,
            plan.output.sar,
        ],
        "enc": [
            plan.composite_op.encoder,
            plan.composite_op.preset,
            plan.composite_op.crf,
            plan.composite_op.bframes,
            plan.composite_op.threads,
            ef - sf,
        ],
        "layers": active,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()[:24]


def _render_b05_segment(
    plan: B05ScenarioPlan,
    source_video: Path,
    layer_png_paths: dict[str, Path],
    sf: int,
    ef: int,
    seg_out: Path,
    ffmpeg_path: str,
) -> int:
    seg_len = ef - sf
    sorted_layers = [
        ly for ly in sorted(plan.composite_op.layers, key=lambda x: (x.z_index, x.id))
        if ly.end_frame > sf and ly.start_frame < ef
    ]
    fps = plan.input.fps
    fps_str = f"{fps.numerator}/{fps.denominator}"
    tb_den = fps.numerator * 512
    pts_step = 512 * fps.denominator

    cmd = [
        ffmpeg_path, "-y", "-nostdin", "-v", "error", "-xerror",
        "-i", str(source_video),
    ]
    for ly in sorted_layers:
        cmd.extend(["-i", str(layer_png_paths[ly.id])])

    parts = [f"[0:v]trim=start_frame={sf}:end_frame={ef},settb=1/{tb_den},setpts=N*{pts_step},format=rgb24[base0]"]
    cur = "base0"
    for idx, ly in enumerate(sorted_layers, start=1):
        x0, y0 = resolve_anchor_top_left(ly.anchor, ly.x, ly.y, ly.width, ly.height)
        lsf = max(0, ly.start_frame - sf)
        lef = min(seg_len - 1, ly.end_frame - 1 - sf)
        nxt = f"ov{idx}"
        parts.append(
            f"[{cur}][{idx}:v]overlay=x={x0}:y={y0}:format=rgb:enable='between(n\\,{lsf}\\,{lef})'[{nxt}]"
        )
        cur = nxt
    parts.append(
        f"[{cur}]scale=in_color_matrix=bt709:out_color_matrix=bt709:out_range=tv,"
        f"format={plan.output.pixel_format},setsar=1:1[vout]"
    )

    op = plan.composite_op
    cmd.extend(
        [
            "-filter_complex", ";".join(parts),
            "-map", "[vout]", "-an",
            "-c:v", op.encoder, "-preset", op.preset, "-crf", str(op.crf),
            "-g", str(seg_len), "-keyint_min", str(seg_len), "-sc_threshold", "0",
            "-bf", str(op.bframes), "-threads:v", str(op.threads),
            "-r", fps_str, "-fps_mode", "cfr",
            "-pix_fmt", plan.output.pixel_format,
            "-color_primaries", plan.output.color_primaries,
            "-color_trc", plan.output.color_trc,
            "-colorspace", plan.output.colorspace,
            "-color_range", plan.output.color_range,
            "-video_track_timescale", str(tb_den),
            "-movflags", "+faststart",
            str(seg_out),
        ]
    )
    t0 = time.perf_counter_ns()
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=plan.timeout_s)
    dt = time.perf_counter_ns() - t0
    if proc.returncode != 0:
        raise RuntimeError(f"B08 segment encode failed: {proc.stderr.decode('utf-8', errors='replace')[-400:]}")
    return dt


def _render_b05_via_segment_cache(
    plan: B05ScenarioPlan,
    source_video: Path,
    layer_png_paths: dict[str, Path],
    segment_frames: int,
    cache_dir: Path,
    output_path: Path,
    ffmpeg_path: str,
) -> tuple[int, int, int]:
    cache_dir.mkdir(parents=True, exist_ok=True)
    _cleanup_stale_cache_temps(cache_dir)
    t0 = time.perf_counter_ns()
    src_sha = _sha256_file_bytes(source_video)
    layer_hashes = {lid: _sha256_file_bytes(lp) for lid, lp in layer_png_paths.items()}

    seg_paths: list[Path] = []
    reenc = 0
    reused = 0
    n_segs = plan.input.frames // segment_frames
    tb_den = plan.input.fps.numerator * 512
    for k in range(n_segs):
        sf = k * segment_frames
        ef = sf + segment_frames
        sig = _b05_segment_signature(
            plan,
            sf,
            ef,
            source_video=source_video,
            layer_png_paths=layer_png_paths,
            source_sha256=src_sha,
            layer_hashes=layer_hashes,
        )
        cached = cache_dir / f"seg_{k:03d}_{sig}.mp4"
        if _is_valid_cached_segment(cached, segment_frames):
            reused += 1
        else:
            tmp_seg = cache_dir / f".tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}.seg_{k:03d}_{sig}.mp4"
            try:
                _render_b05_segment(plan, source_video, layer_png_paths, sf, ef, tmp_seg, ffmpeg_path)
                _commit_cached_segment_atomic(tmp_seg, cached, segment_frames)
            finally:
                if tmp_seg.exists():
                    try:
                        tmp_seg.unlink()
                    except OSError:
                        pass
            reenc += 1
        seg_paths.append(cached)
    _concat_segments_lossless(seg_paths, output_path, ffmpeg_path, plan.timeout_s, tb_den=tb_den)
    return time.perf_counter_ns() - t0, reenc, reused


def _render_b05_full(
    plan: B05ScenarioPlan,
    source_video: Path,
    layer_png_paths: dict[str, Path],
    output_path: Path,
    ffmpeg_path: str,
) -> int:
    if output_path.exists():
        output_path.unlink()
    sorted_layers = sorted(plan.composite_op.layers, key=lambda ly: (ly.z_index, ly.id))
    ordered = [(ly, layer_png_paths[ly.id]) for ly in sorted_layers]
    argv = build_b05_ffmpeg_argv(
        ffmpeg_path,
        plan,
        bg_input_path=source_video,
        layer_png_paths=ordered,
        output_path=output_path,
    )
    t0 = time.perf_counter_ns()
    proc = subprocess.run(list(argv), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=plan.timeout_s)
    dt = time.perf_counter_ns() - t0
    if proc.returncode != 0:
        raise RuntimeError(f"B08 full render failed: {proc.stderr.decode('utf-8', errors='replace')[-400:]}")
    return dt


def execute_b08_paths(
    plan: B08ScenarioPlan,
    source_video: Path,
    layer_png_paths: dict[str, Path],
    work_dir: Path,
    *,
    ffmpeg_path: str | None = None,
) -> B08ExecutionResult:
    """Execute baseline + full move/restore + content-addressed partial-cache move/restore."""
    ff = ffmpeg_path or shutil.which("ffmpeg")
    if not ff:
        raise RuntimeError("ffmpeg not found on PATH")
    wd = Path(work_dir)
    wd.mkdir(parents=True, exist_ok=True)
    seg_frames = plan.edit_op.segment_frames
    total_segs = plan.base_plan.input.frames // seg_frames
    cache_dir = wd / "segment_cache"

    baseline_path = wd / "b08_baseline.mp4"
    full_moved = wd / "b08_moved_full.mp4"
    full_restored = wd / "b08_restored_full.mp4"
    partial_moved = wd / "b08_moved_partial.mp4"
    partial_restored = wd / "b08_restored_partial.mp4"

    base_ns, _, _ = _render_b05_via_segment_cache(
        plan.base_plan, source_video, layer_png_paths, seg_frames, cache_dir, baseline_path, ff
    )
    full_move_ns = _render_b05_full(plan.moved_plan, source_video, layer_png_paths, full_moved, ff)
    full_restore_ns = _render_b05_full(plan.base_plan, source_video, layer_png_paths, full_restored, ff)

    partial_move_ns, move_reenc, _ = _render_b05_via_segment_cache(
        plan.moved_plan, source_video, layer_png_paths, seg_frames, cache_dir, partial_moved, ff
    )
    partial_restore_ns, restore_reenc, _ = _render_b05_via_segment_cache(
        plan.base_plan, source_video, layer_png_paths, seg_frames, cache_dir, partial_restored, ff
    )

    res = B08ExecutionResult(
        baseline_path=baseline_path,
        full_moved_path=full_moved,
        full_restored_path=full_restored,
        partial_moved_path=partial_moved,
        partial_restored_path=partial_restored,
        baseline_export_ns=base_ns,
        full_move_export_ns=full_move_ns,
        full_restore_export_ns=full_restore_ns,
        partial_move_export_ns=partial_move_ns,
        partial_restore_export_ns=partial_restore_ns,
        total_segments=total_segs,
        partial_move_segments_reencoded=move_reenc,
        partial_restore_segments_reencoded=restore_reenc,
    )
    (wd / "b08_path_comparison.json").write_text(
        json.dumps(res.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return res


def _ffmpeg_builder_b08(ffmpeg_path: str, job: PreparedJob) -> CommandSpec:
    plan: B08ScenarioPlan = job.plan
    plan_snapshot = job.workdir / "b08_plan_snapshot.json"
    plan_snapshot.write_text(json.dumps(plan.raw, ensure_ascii=False, indent=2), encoding="utf-8")
    layers_map = {
        ly.id: str(job.input_paths[idx + 1])
        for idx, ly in enumerate(plan.base_plan.composite_op.layers)
    }
    layers_json = job.workdir / "b08_layers.json"
    layers_json.write_text(json.dumps(layers_map, indent=2), encoding="utf-8")
    exec_dir = job.output_path.parent / "b08_exec"
    argv = (
        sys.executable, "-m", "veb.scenarios.b08",
        "--plan", str(plan_snapshot),
        "--source", str(job.input_paths[0]),
        "--layers-json", str(layers_json),
        "--work-dir", str(exec_dir),
        "--output", str(job.output_path),
        "--ffmpeg", ffmpeg_path,
    )
    return CommandSpec(
        argv=argv,
        expected_output_path=job.output_path,
        cwd=job.workdir,
        extra_env={"PYTHONPATH": str(Path(__file__).resolve().parents[2])},
    )


def _b08_build_fixtures(plan: B08ScenarioPlan, *, output_dir: Path, manifests_dir: Path) -> dict[str, Any]:
    return build_b05_fixture(plan.base_plan, output_dir=output_dir, manifests_dir=manifests_dir)


def _b08_verify_inputs(plan: B08ScenarioPlan, *, manifests_dir: Path) -> VerifiedInputs:
    manifest_path = Path(manifests_dir) / f"{plan.fixture_id}.manifest.json"
    manifest = verify_fixture_manifest(manifest_path)
    bg_path = Path(manifest["media_path"])
    if not bg_path.is_absolute():
        bg_path = (manifest_path.parent / bg_path).resolve()

    input_paths: list[Path] = [bg_path]
    per_hashes: list[dict[str, Any]] = [
        {"fixture_id": plan.fixture_id, "role": "background", "sha256": str(manifest["sha256"]), "path": str(bg_path)}
    ]
    layer_by_id = {rec["id"]: rec for rec in manifest["layers"]}
    for ly in plan.base_plan.composite_op.layers:
        rec = layer_by_id[ly.id]
        lp = Path(rec["path"])
        if not lp.is_absolute():
            lp = (manifest_path.parent / lp).resolve()
        input_paths.append(lp)
        per_hashes.append({"layer_id": ly.id, "sha256": str(rec["sha256"]), "path": str(lp)})

    return VerifiedInputs(
        input_paths=tuple(input_paths),
        input_sha256=str(manifest["sha256"]),
        project_id=str(manifest.get("project_id", plan.project_id)),
        manifest=manifest,
        per_input_hashes=tuple(per_hashes),
    )


def _b08_validate_source(plan: B08ScenarioPlan, manifest: dict[str, Any]) -> Any:
    frames = int(manifest.get("verified_frames", plan.base_plan.input.frames))
    return SimpleNamespace(
        passed=True,
        observed_frame_count=frames,
        to_dict=lambda: {"passed": True, "frames": frames, "layer_count": len(manifest.get("layers", []))},
    )


def _b08_validate_output(
    plan: B08ScenarioPlan,
    output_path: Path,
    *,
    source_manifest: dict[str, Any] | None = None,
    work_dir: Path | None = None,
) -> ScenarioValidationOutcome:
    del source_manifest, work_dir
    exec_dir = output_path.parent / "b08_exec"
    baseline_path = exec_dir / "b08_baseline.mp4"
    rep_partial = validate_b08_output(
        plan,
        moved_media=exec_dir / "b08_moved_partial.mp4",
        restored_media=output_path,
        baseline_media=baseline_path if baseline_path.is_file() else None,
        timeout_s=float(plan.timeout_s),
    )
    rep_full = validate_b08_output(
        plan,
        moved_media=exec_dir / "b08_moved_full.mp4",
        restored_media=exec_dir / "b08_restored_full.mp4",
        baseline_media=baseline_path if baseline_path.is_file() else None,
        timeout_s=float(plan.timeout_s),
    )
    passed = rep_partial.passed and rep_full.passed
    codes = list(rep_partial.error_codes)
    for c in rep_full.error_codes:
        if c not in codes:
            codes.append(c)

    comp_path = exec_dir / "b08_path_comparison.json"
    comp = json.loads(comp_path.read_text(encoding="utf-8")) if comp_path.is_file() else {}
    extra: list[MetricRecord] = []
    if comp:
        extra.extend(
            [
                MetricRecord("b08_full_total_edit_ns", float(comp["full_total_edit_ns"]), "ns", "export"),
                MetricRecord("b08_partial_total_edit_ns", float(comp["partial_total_edit_ns"]), "ns", "export"),
                MetricRecord("b08_total_speedup_ratio", float(comp["total_speedup_ratio"]), "ratio", "export"),
            ]
        )

    return ScenarioValidationOutcome(
        passed=passed,
        error_codes=tuple(codes),
        total_errors=rep_partial.total_errors + rep_full.total_errors,
        report_dict={
            "partial_cache_validation": rep_partial.to_dict(),
            "full_rerender_validation": rep_full.to_dict(),
            "path_comparison": comp,
        },
        raw_report=rep_partial,
        extra_metrics=tuple(extra),
    )


def _b08_evaluate_mutations(
    plan: B08ScenarioPlan,
    *,
    golden_output_path: Path,
    work_dir: Path,
    source_manifest: dict[str, Any] | None = None,
) -> Any:
    from veb.mutations.b05 import _resolve_layer_png_map
    from veb.mutations.b08 import run_b08_mutation_suite

    assert source_manifest is not None
    src = Path(source_manifest["media_path"])
    layer_paths = _resolve_layer_png_map(source_manifest)
    exec_dir = golden_output_path.parent / "b08_exec"
    baseline_video = exec_dir / "b08_baseline.mp4"
    moved_video = exec_dir / "b08_moved_full.mp4"
    restored_video = exec_dir / "b08_restored_full.mp4"
    if not baseline_video.is_file():
        res = execute_b08_paths(plan, src, layer_paths, work_dir=work_dir / "exec_mut")
        baseline_video = res.baseline_path
        moved_video = res.full_moved_path
        restored_video = res.full_restored_path
    return run_b08_mutation_suite(
        plan=plan,
        source_video=src,
        layer_png_paths=layer_paths,
        baseline_video=baseline_video,
        clean_moved_video=moved_video,
        clean_restored_video=restored_video,
        work_dir=work_dir / "mutations",
    )


def _b08_plan_summary(plan: B08ScenarioPlan, plan_path: Path) -> dict[str, Any]:
    return {
        "status": "VALID",
        "plan_path": str(plan_path.resolve()),
        "id": plan.id,
        "scenario_kind": "b08",
        "layer": plan.layer,
        "sha256": plan.sha256,
        "fixture_id": plan.fixture_id,
        "target_layer_id": plan.edit_op.target_layer_id,
        "dx": plan.edit_op.dx,
        "dy": plan.edit_op.dy,
        "restore_after_move": plan.edit_op.restore_after_move,
        "segment_frames": plan.edit_op.segment_frames,
    }


def register_b08_scenario() -> None:
    register_ffmpeg_builder("b08", _ffmpeg_builder_b08)
    register_scenario(
        ScenarioHandler(
            kind="b08",
            parse_plan=validate_b08_plan,
            plan_to_dict=lambda p: p.raw,
            build_fixtures=_b08_build_fixtures,
            verify_inputs=_b08_verify_inputs,
            validate_source=_b08_validate_source,
            validate_output=_b08_validate_output,
            evaluate_mutations=_b08_evaluate_mutations,
            plan_summary=_b08_plan_summary,
        )
    )


def _cli_main() -> int:
    ap = argparse.ArgumentParser(description="Execute B08 full vs partial-cache move+restore comparison")
    ap.add_argument("--plan", required=True)
    ap.add_argument("--source", required=True)
    ap.add_argument("--layers-json", required=True)
    ap.add_argument("--work-dir", required=True)
    ap.add_argument("--output", required=True)
    ap.add_argument("--ffmpeg", default=None)
    args = ap.parse_args()
    plan = load_b08_plan_file(Path(args.plan))
    layers = {k: Path(v) for k, v in json.loads(Path(args.layers_json).read_text(encoding="utf-8")).items()}
    res = execute_b08_paths(plan, Path(args.source), layers, Path(args.work_dir), ffmpeg_path=args.ffmpeg)
    shutil.copy2(res.partial_restored_path, Path(args.output))
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli_main())

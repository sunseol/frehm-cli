"""B05 10-layer image compositing scenario registration and FFmpeg 10-stage overlay chain builder."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from veb.adapters.base import CommandSpec, PreparedJob
from veb.adapters.ffmpeg import register_ffmpeg_builder
from veb.contracts.b05 import B05LayerSpec, B05ScenarioPlan, resolve_anchor_top_left, validate_b05_plan
from veb.fixtures.b05 import build_b05_fixture
from veb.fixtures.frame_id import verify_fixture_manifest
from veb.metrics import MetricRecord
from veb.scenarios.registry import (
    ScenarioHandler,
    ScenarioValidationOutcome,
    VerifiedInputs,
    register_scenario,
)
from veb.validators.b05 import validate_b05_output


def build_b05_ffmpeg_argv(
    ffmpeg_path: str,
    plan: B05ScenarioPlan,
    *,
    bg_input_path: Path,
    layer_png_paths: list[tuple[B05LayerSpec, Path]],
    output_path: Path,
) -> tuple[str, ...]:
    """Build real FFmpeg multi-stage RGB Porter-Duff overlay chain in z-index order."""
    op = plan.composite_op
    fps = plan.input.fps
    tb_den = fps.numerator * 512
    pts_step = 512 * fps.denominator

    argv: list[str] = [
        ffmpeg_path, "-nostdin", "-v", "error", "-n",
        "-i", str(bg_input_path),
    ]
    for _, png_path in layer_png_paths:
        argv.extend(["-i", str(png_path)])

    # Exact BT.709 limited->RGB conversion before RGB Source-Over overlays, then BT.709 limited YUV420p output
    filters: list[str] = [
        f"[0:v]scale=in_color_matrix=bt709:in_range=tv,format=rgb24,settb=1/{tb_den},setpts=N*{pts_step}[v0]"
    ]
    prev_lbl = "v0"
    for idx, (ly, _) in enumerate(layer_png_paths, start=1):
        x0, y0 = resolve_anchor_top_left(ly.anchor, ly.x, ly.y, ly.width, ly.height)
        out_lbl = f"v{idx}"
        # enable='between(n, start, end-1)' activates the layer on exact [start_frame, end_frame)
        filters.append(
            f"[{prev_lbl}][{idx}:v]overlay=x={x0}:y={y0}:format=rgb:"
            f"enable='between(n,{ly.start_frame},{ly.end_frame - 1})'[{out_lbl}]"
        )
        prev_lbl = out_lbl

    filters.append(
        f"[{prev_lbl}]setsar=1:1,scale=out_color_matrix=bt709:out_range=tv,"
        f"format=yuv420p,setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv[vout]"
    )

    argv.extend(["-filter_complex", ";".join(filters), "-map", "[vout]", "-an", "-c:v", op.encoder])
    if op.encoder == "libx264":
        argv.extend([
            "-preset", op.preset, "-crf", str(op.crf),
            "-g", str(op.gop), "-bf", str(op.bframes), "-threads:v", str(op.threads),
        ])
    else:
        argv.extend(["-level", "3", "-g", "1"])
    argv.extend([
        "-r", f"{fps.numerator}/{fps.denominator}",
        "-pix_fmt", plan.output.pixel_format,
        "-color_primaries", plan.output.color_primaries,
        "-color_trc", plan.output.color_trc,
        "-colorspace", plan.output.colorspace,
        "-color_range", plan.output.color_range,
        "-fps_mode", "cfr",
        "-video_track_timescale", str(tb_den),
        str(output_path),
    ])
    return tuple(argv)


def _ffmpeg_builder_b05(ffmpeg_path: str, job: PreparedJob) -> CommandSpec:
    plan: B05ScenarioPlan = job.plan
    # Sort layers deterministically by (z_index, id) and map to input_paths[1..]
    sorted_layers = sorted(plan.composite_op.layers, key=lambda ly: (ly.z_index, ly.id))
    # job.input_paths = (bg_mkv, layer_0.png, layer_1.png, ...) in plan.composite_op.layers order
    path_by_id = {
        ly.id: job.input_paths[idx + 1]
        for idx, ly in enumerate(plan.composite_op.layers)
    }
    ordered = [(ly, path_by_id[ly.id]) for ly in sorted_layers]
    argv = build_b05_ffmpeg_argv(
        ffmpeg_path, plan, bg_input_path=job.input_paths[0], layer_png_paths=ordered, output_path=job.output_path
    )
    return CommandSpec(argv=argv, expected_output_path=job.output_path, cwd=job.workdir)


def _b05_verify_inputs(plan: B05ScenarioPlan, *, manifests_dir: Path) -> VerifiedInputs:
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
    for ly in plan.composite_op.layers:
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


def _b05_validate_source(plan: B05ScenarioPlan, manifest: dict[str, Any]) -> Any:
    frames = int(manifest.get("verified_frames", plan.input.frames))
    return SimpleNamespace(
        passed=True,
        observed_frame_count=frames,
        to_dict=lambda: {
            "passed": True,
            "frames": frames,
            "layer_count": len(manifest.get("layers", [])),
            "decoded_pixels_sha256": manifest.get("decoded_pixels_sha256"),
        },
    )


def _b05_validate_output(
    plan: B05ScenarioPlan,
    output_path: Path,
    *,
    source_manifest: dict[str, Any] | None = None,
    work_dir: Path | None = None,
) -> ScenarioValidationOutcome:
    rep = validate_b05_output(plan, output_path)
    extra = [
        MetricRecord("layers_checked", rep.layers_checked, "count", "validator"),
        MetricRecord("max_patch_yuv_delta", rep.layer_summary.get("max_observed_patch_yuv_delta"), "yuv_units", "validator"),
        MetricRecord("max_outside_yuv_delta", rep.layer_summary.get("max_observed_outside_yuv_delta"), "yuv_units", "validator"),
    ]
    return ScenarioValidationOutcome(
        passed=rep.passed,
        error_codes=tuple(rep.error_codes),
        total_errors=rep.total_errors,
        report_dict=rep.to_dict(),
        raw_report=rep,
        extra_metrics=tuple(extra),
    )


def _b05_evaluate_mutations(
    plan: B05ScenarioPlan,
    *,
    golden_output_path: Path,
    work_dir: Path,
    source_manifest: dict[str, Any] | None = None,
) -> Any:
    from veb.mutations.b05 import evaluate_validator_on_b05_mutations

    assert source_manifest is not None
    return evaluate_validator_on_b05_mutations(
        plan=plan,
        golden_output_mp4=golden_output_path,
        source_manifest=source_manifest,
        work_dir=work_dir,
    )


def _b05_plan_summary(plan: B05ScenarioPlan, plan_path: Path) -> dict[str, Any]:
    return {
        "status": "VALID",
        "plan_path": str(plan_path.resolve()),
        "id": plan.id,
        "scenario_kind": "b05",
        "layer": plan.layer,
        "sha256": plan.sha256,
        "fixture_id": plan.fixture_id,
        "frames": plan.input.frames,
        "layer_count": len(plan.composite_op.layers),
    }


def register_b05_scenario() -> None:
    register_ffmpeg_builder("b05", _ffmpeg_builder_b05)
    register_scenario(
        ScenarioHandler(
            kind="b05",
            parse_plan=validate_b05_plan,
            plan_to_dict=lambda p: p.raw,
            build_fixtures=build_b05_fixture,
            verify_inputs=_b05_verify_inputs,
            validate_source=_b05_validate_source,
            validate_output=_b05_validate_output,
            evaluate_mutations=_b05_evaluate_mutations,
            plan_summary=_b05_plan_summary,
        )
    )

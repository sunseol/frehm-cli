"""B09 real 4K -> 1080x1920 9:16 vertical shorts scenario registration and FFmpeg command builder."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from veb.adapters.base import CommandSpec, PreparedJob
from veb.adapters.ffmpeg import register_ffmpeg_builder
from veb.contracts.b09 import B09ScenarioPlan, validate_b09_plan
from veb.fixtures.b09 import build_b09_fixture
from veb.fixtures.frame_id import verify_fixture_manifest
from veb.metrics import MetricRecord
from veb.scenarios.registry import (
    ScenarioHandler,
    ScenarioValidationOutcome,
    VerifiedInputs,
    register_scenario,
)
from veb.validators.b09 import validate_b09_output


def build_b09_ffmpeg_argv(
    ffmpeg_path: str,
    plan: B09ScenarioPlan,
    *,
    input_path: Path,
    output_path: Path,
) -> tuple[str, ...]:
    op = plan.transform_op
    fps = plan.input.fps
    fps_str = f"{fps.numerator}/{fps.denominator}"
    tb_den = fps.numerator * 512

    vf_parts: list[str] = []
    if op.rotation_deg == 90:
        vf_parts.append("transpose=1")
    elif op.rotation_deg == 270:
        vf_parts.append("transpose=2")
    elif op.rotation_deg == 180:
        vf_parts.append("hflip,vflip")
    vf_parts.append(f"crop={op.crop_w}:{op.crop_h}:{op.crop_x}:{op.crop_y}")
    vf_parts.append(
        f"scale={op.target_w}:{op.target_h}:flags=bilinear:"
        f"in_color_matrix=bt709:out_color_matrix=bt709:out_range=tv"
    )
    vf_parts.append(f"format={plan.output.pixel_format}")
    vf_parts.append("setsar=1:1")

    return (
        ffmpeg_path, "-y", "-nostdin", "-v", "error", "-xerror",
        "-i", str(input_path),
        "-vf", ",".join(vf_parts),
        "-an",
        "-c:v", op.encoder, "-preset", op.preset, "-crf", str(op.crf),
        "-threads:v", str(op.threads),
        "-r", fps_str, "-fps_mode", "cfr",
        "-pix_fmt", plan.output.pixel_format,
        "-color_primaries", plan.output.color_primaries,
        "-color_trc", plan.output.color_trc,
        "-colorspace", plan.output.colorspace,
        "-color_range", plan.output.color_range,
        "-video_track_timescale", str(tb_den),
        "-movflags", "+faststart",
        str(output_path),
    )


def _ffmpeg_builder_b09(ffmpeg_path: str, job: PreparedJob) -> CommandSpec:
    plan: B09ScenarioPlan = job.plan
    argv = build_b09_ffmpeg_argv(
        ffmpeg_path,
        plan,
        input_path=job.input_path,
        output_path=job.output_path,
    )
    return CommandSpec(argv=argv, expected_output_path=job.output_path, cwd=job.workdir)


def _b09_verify_inputs(plan: B09ScenarioPlan, *, manifests_dir: Path) -> VerifiedInputs:
    manifest_path = Path(manifests_dir) / f"{plan.fixture_id}.manifest.json"
    manifest = verify_fixture_manifest(manifest_path)
    src = Path(manifest["media_path"])
    if not src.is_absolute():
        src = (manifest_path.parent / src).resolve()
    sha = str(manifest["sha256"])
    return VerifiedInputs(
        input_paths=(src,),
        input_sha256=sha,
        project_id=str(manifest.get("project_id", plan.project_id)),
        manifest=manifest,
        per_input_hashes=({"fixture_id": plan.fixture_id, "sha256": sha, "path": str(src)},),
    )


def _b09_validate_source(plan: B09ScenarioPlan, manifest: dict[str, Any]) -> Any:
    frames = int(manifest.get("verified_frames", plan.input.frames))
    return SimpleNamespace(
        passed=True,
        observed_frame_count=frames,
        to_dict=lambda: {"passed": True, "width": manifest.get("width"), "height": manifest.get("height"), "frames": frames},
    )


def _b09_validate_output(
    plan: B09ScenarioPlan,
    output_path: Path,
    *,
    source_manifest: dict[str, Any] | None = None,
    work_dir: Path | None = None,
) -> ScenarioValidationOutcome:
    del source_manifest, work_dir
    rep = validate_b09_output(plan, output_path, timeout_s=float(plan.timeout_s))
    max_roi = max(rep.roi_deltas.values()) if rep.roi_deltas else 0.0
    extra = [
        MetricRecord("b09_max_roi_yuv_delta", round(max_roi, 4), "yuv_units", "validator"),
        MetricRecord("b09_border_bleed_ratio", rep.border_bleed_ratio, "ratio", "validator"),
    ]
    return ScenarioValidationOutcome(
        passed=rep.passed,
        error_codes=tuple(rep.error_codes),
        total_errors=rep.total_errors,
        report_dict=rep.to_dict(),
        raw_report=rep,
        extra_metrics=tuple(extra),
    )


def _b09_evaluate_mutations(
    plan: B09ScenarioPlan,
    *,
    golden_output_path: Path,
    work_dir: Path,
    source_manifest: dict[str, Any] | None = None,
) -> Any:
    from veb.mutations.b09 import run_b09_mutation_suite

    assert source_manifest is not None
    return run_b09_mutation_suite(
        plan=plan,
        source_4k_path=Path(source_manifest["media_path"]),
        clean_output_path=golden_output_path,
        work_dir=work_dir / "mutations",
    )


def _b09_plan_summary(plan: B09ScenarioPlan, plan_path: Path) -> dict[str, Any]:
    return {
        "status": "VALID",
        "plan_path": str(plan_path.resolve()),
        "id": plan.id,
        "scenario_kind": "b09",
        "layer": plan.layer,
        "sha256": plan.sha256,
        "fixture_id": plan.fixture_id,
        "source_resolution": f"{plan.input.width}x{plan.input.height}",
        "target_resolution": f"{plan.output.width}x{plan.output.height}",
        "rotation_deg": plan.transform_op.rotation_deg,
    }


def register_b09_scenario() -> None:
    register_ffmpeg_builder("b09", _ffmpeg_builder_b09)
    register_scenario(
        ScenarioHandler(
            kind="b09",
            parse_plan=validate_b09_plan,
            plan_to_dict=lambda p: p.raw,
            build_fixtures=build_b09_fixture,
            verify_inputs=_b09_verify_inputs,
            validate_source=_b09_validate_source,
            validate_output=_b09_validate_output,
            evaluate_mutations=_b09_evaluate_mutations,
            plan_summary=_b09_plan_summary,
        )
    )

"""B01 scenario registration (FFmpeg command builder + ScenarioHandler for B01-F & B01-Q)."""

from __future__ import annotations

import json
import os
import subprocess
import time
from fractions import Fraction
from pathlib import Path
from typing import Any

from veb.adapters.base import CommandSpec, PreparedJob
from veb.adapters.ffmpeg import register_ffmpeg_builder
from veb.contracts.b01 import B01ScenarioPlan, validate_b01_plan
from veb.evidence import seal_evidence_bundle, write_json_atomic, write_text_atomic
from veb.fixtures.b01 import build_b01_fixture
from veb.fixtures.frame_id import verify_fixture_manifest
from veb.metrics import MetricRecord
from veb.mutations.b01 import evaluate_validator_on_b01_mutations
from veb.scenarios.registry import (
    ScenarioHandler,
    ScenarioValidationOutcome,
    VerifiedInputs,
    register_scenario,
)
from veb.validators.b01 import (
    compute_fps_and_rtf,
    validate_b01_output,
    validate_b01_source,
)


def build_b01_ffmpeg_argv(
    ffmpeg_path: str,
    plan: B01ScenarioPlan,
    *,
    input_path: Path,
    output_path: Path,
    crf_override: int | None = None,
) -> tuple[str, ...]:
    """Build exact deterministic libx264 MP4 command per VEB_R1_B01_B03 §4.2."""
    op = plan.encode_op
    crf_val = crf_override if crf_override is not None else (op.crf if op.crf is not None else 23)
    return (
        ffmpeg_path,
        "-nostdin",
        "-v",
        "error",
        "-n",
        "-i",
        str(input_path),
        "-map",
        "0:v:0",
        "-an",
        "-c:v",
        op.encoder,
        "-preset",
        op.preset,
        "-crf",
        str(crf_val),
        "-g",
        str(op.gop),
        "-bf",
        str(op.bframes),
        "-threads:v",
        str(op.threads),
        "-pix_fmt",
        plan.output.pixel_format,
        "-color_primaries",
        plan.output.color_primaries,
        "-color_trc",
        plan.output.color_trc,
        "-colorspace",
        plan.output.colorspace,
        "-color_range",
        plan.output.color_range,
        "-fps_mode",
        "passthrough",
        str(output_path),
    )


def _ffmpeg_builder_b01(ffmpeg_path: str, job: PreparedJob) -> CommandSpec:
    plan: B01ScenarioPlan = job.plan
    crf_override = job.notes.get("crf_override")
    argv = build_b01_ffmpeg_argv(
        ffmpeg_path,
        plan,
        input_path=job.input_path,
        output_path=job.output_path,
        crf_override=int(crf_override) if crf_override is not None else None,
    )
    return CommandSpec(argv=argv, expected_output_path=job.output_path, cwd=job.workdir)


def _b01_verify_inputs(plan: B01ScenarioPlan, *, manifests_dir: Path) -> VerifiedInputs:
    manifest_path = Path(manifests_dir) / f"{plan.fixture_id}.manifest.json"
    manifest = verify_fixture_manifest(manifest_path)
    src_media = Path(manifest["media_path"])
    if not src_media.is_absolute():
        src_media = (manifest_path.parent / src_media).resolve()
    sha = str(manifest["sha256"])
    return VerifiedInputs(
        input_paths=(src_media,),
        input_sha256=sha,
        project_id=str(manifest.get("project_id", plan.project_id)),
        manifest=manifest,
        per_input_hashes=({"fixture_id": plan.fixture_id, "sha256": sha, "path": str(src_media)},),
    )


def _b01_validate_source(plan: B01ScenarioPlan, manifest: dict[str, Any]) -> Any:
    return validate_b01_source(plan, Path(manifest["media_path"]))


def _b01_validate_output(
    plan: B01ScenarioPlan,
    output_path: Path,
    *,
    source_manifest: dict[str, Any] | None = None,
    work_dir: Path | None = None,
) -> ScenarioValidationOutcome:
    ref_media = Path(source_manifest["media_path"]) if source_manifest and source_manifest.get("media_path") else None
    rep = validate_b01_output(
        plan,
        output_path,
        reference_media=ref_media,
        source_manifest=source_manifest,
        work_dir=work_dir,
    )
    extra: list[MetricRecord] = []
    if rep.size:
        extra.extend(
            [
                MetricRecord("file_size_bytes", rep.size.get("file_size_bytes"), "bytes", "filesystem"),
                MetricRecord("video_stream_bytes", rep.size.get("video_stream_bytes"), "bytes", "ffprobe_packets"),
                MetricRecord("video_bitrate_bps", rep.size.get("video_bitrate_bps"), "bit/s", "computed"),
            ]
        )
    if rep.quality.get("ssim"):
        extra.extend(
            [
                MetricRecord("ssim_mean", rep.quality["ssim"]["mean"], "ratio", "ffmpeg_ssim"),
                MetricRecord("ssim_p05", rep.quality["ssim"]["p05"], "ratio", "ffmpeg_ssim"),
                MetricRecord("ssim_min", rep.quality["ssim"]["min"], "ratio", "ffmpeg_ssim"),
            ]
        )
    if rep.quality.get("psnr"):
        extra.extend(
            [
                MetricRecord("mse_total", rep.quality["psnr"]["mse_total"], "mse", "exact_sse_yuv420p"),
                MetricRecord(
                    "psnr_db",
                    rep.quality["psnr"]["psnr_db"],
                    "dB",
                    "exact_sse_yuv420p",
                    missing_reason="Exact match (SSE=0, decoded 8-bit YUV420p pixels)" if rep.quality["psnr"]["exact_match"] else None,
                ),
            ]
        )
    vmaf = rep.quality.get("vmaf") or {}
    extra.append(
        MetricRecord(
            "vmaf_mean",
            vmaf.get("mean"),
            "score",
            "ffmpeg_libvmaf",
            missing_reason=vmaf.get("missing_reason"),
        )
    )
    return ScenarioValidationOutcome(
        passed=rep.passed,
        error_codes=tuple(rep.error_codes),
        total_errors=rep.total_errors,
        report_dict=rep.to_dict(),
        raw_report=rep,
        extra_metrics=tuple(extra),
        quality_measurement_ns=rep.quality_measurement_ns,
        status_override=rep.status_override,
    )


def _b01_evaluate_mutations(
    plan: B01ScenarioPlan,
    *,
    golden_output_path: Path,
    work_dir: Path,
    source_manifest: dict[str, Any] | None = None,
) -> Any:
    assert source_manifest is not None
    return evaluate_validator_on_b01_mutations(
        plan=plan,
        golden_output_mp4=golden_output_path,
        source_manifest=source_manifest,
        work_dir=work_dir,
    )


def _b01_plan_summary(plan: B01ScenarioPlan, plan_path: Path) -> dict[str, Any]:
    op = plan.encode_op
    return {
        "status": "VALID",
        "plan_path": str(plan_path.resolve()),
        "id": plan.id,
        "scenario_kind": "b01",
        "layer": plan.layer,
        "fixture_id": plan.fixture_id,
        "project_id": plan.project_id,
        "sha256": plan.sha256,
        "op": op.op,
        "encoder": op.encoder,
        "preset": op.preset,
        "crf": op.crf,
    }


def register_b01_scenario() -> None:
    from veb.scenarios.b01_quality import run_b01_dispatch

    register_ffmpeg_builder("b01", _ffmpeg_builder_b01)
    register_scenario(
        ScenarioHandler(
            kind="b01",
            parse_plan=validate_b01_plan,
            plan_to_dict=lambda p: p.raw,
            build_fixtures=build_b01_fixture,
            verify_inputs=_b01_verify_inputs,
            validate_source=_b01_validate_source,
            validate_output=_b01_validate_output,
            evaluate_mutations=_b01_evaluate_mutations,
            run_custom=run_b01_dispatch,
            plan_summary=_b01_plan_summary,
        )
    )

"""B03 scenario registration (FFmpeg concat command builder for B03-V/AV/VFR + ScenarioHandler)."""

from __future__ import annotations

from fractions import Fraction
from pathlib import Path
from typing import Any

from veb.adapters.base import CommandSpec, PreparedJob
from veb.adapters.ffmpeg import register_ffmpeg_builder
from veb.contracts.b03 import B03ScenarioPlan, validate_b03_plan
from veb.fixtures.b03 import build_b03_fixture, verify_b03_bundle_manifest
from veb.fixtures.frame_id import build_balanced_setpts_expr, round_rational_ticks
from veb.scenarios.registry import (
    ScenarioHandler,
    ScenarioValidationOutcome,
    VerifiedInputs,
    register_scenario,
)
from veb.validators.b03 import validate_b03_output


def _ffmpeg_builder_b03(ffmpeg_path: str, job: PreparedJob) -> CommandSpec:
    """Build deterministic FFmpeg concat command for B03-V (CFR), B03-AV, and B03-VFR."""
    plan: B03ScenarioPlan = job.plan
    inputs = job.all_input_paths
    n = len(inputs)
    tb = plan.expect.pts_time_base
    tb_str = f"{tb.numerator}/{tb.denominator}"
    fps = plan.fps
    total_frames = sum(plan.clip_by_id(cid).frames for cid in plan.concat_op.order)
    last_idx = total_frames - 1

    # Compute final display duration and (for VFR) exact global PTS directly from plan clip specs
    vfr_global_pts: list[int] = []
    if plan.timing_mode == "vfr":
        acc = plan.expect.pts_origin
        for cid in plan.concat_op.order:
            clip = plan.clip_by_id(cid)
            for dur in clip.vfr_durations_ticks:
                vfr_global_pts.append(acc)
                acc += dur
        last_dur = acc - vfr_global_pts[-1]
    else:
        last_pts = plan.expect.pts_origin + round_rational_ticks(
            (Fraction(last_idx, 1) / fps) / tb, plan.expect.pts_rounding
        )
        end_pts = plan.expect.pts_origin + round_rational_ticks(
            (Fraction(total_frames, 1) / fps) / tb, plan.expect.pts_rounding
        )
        last_dur = end_pts - last_pts

    argv: list[str] = [ffmpeg_path, "-nostdin", "-v", "error", "-n"]
    for p in inputs:
        argv.extend(["-i", str(p)])

    # Exact half_away_from_zero CFR PTS expression in target time_base (matches oracle to 0 ticks)
    tick_num = tb.denominator * fps.denominator
    tick_den = tb.numerator * fps.numerator
    cfr_setpts = f"floor(N*{tick_num}/{tick_den}+0.5)"

    filter_parts: list[str] = []
    v_inputs: list[str] = []
    a_inputs: list[str] = []
    for i in range(n):
        filter_parts.append(f"[{i}:v:0]settb={tb_str},setpts=PTS-STARTPTS[v{i}]")
        v_inputs.append(f"[v{i}]")
        if plan.output.audio:
            filter_parts.append(f"[{i}:a:0]asetpts=PTS-STARTPTS[a{i}]")
            a_inputs.append(f"[a{i}]")

    # Separate lossless video concat and audio concat prevent FFmpeg from padding audio
    # silence to compensate for 1ms Matroska video timestamp rounding on short clips.
    filter_parts.append(f"{''.join(v_inputs)}concat=n={n}:v=1:a=0[vcat]")
    if plan.timing_mode == "vfr":
        vfr_expr = build_balanced_setpts_expr(vfr_global_pts)
        filter_parts.append(f"[vcat]settb={tb_str},setpts='{vfr_expr}'[vout]")
    else:
        filter_parts.append(f"[vcat]settb={tb_str},setpts={cfr_setpts}[vout]")

    if plan.output.audio:
        filter_parts.append(f"{''.join(a_inputs)}concat=n={n}:v=0:a=1[acat]")
        filter_parts.append("[acat]asetpts=N/SR/TB[aout]")

    filter_complex = ";".join(filter_parts)
    filter_script_path = job.temp_dir / "b03_filter_complex.txt"
    filter_script_path.write_text(filter_complex, encoding="utf-8")
    pre_mux = job.temp_dir / f"pre_mux{job.output_path.suffix}"

    argv.extend(
        [
            "-filter_complex_script",
            str(filter_script_path),
            "-map",
            "[vout]",
            "-fps_mode",
            "passthrough",
            "-enc_time_base",
            tb_str,
            "-c:v",
            plan.output.codec,
            "-pix_fmt",
            plan.output.pixel_format,
        ]
    )
    if plan.output.audio and plan.audio_spec is not None:
        argv.extend(
            [
                "-map",
                "[aout]",
                "-c:a",
                plan.audio_spec.codec,
                "-ar",
                str(plan.audio_spec.sample_rate),
                "-ac",
                str(plan.audio_spec.channels),
            ]
        )
    else:
        argv.append("-an")
    argv.append(str(pre_mux))

    post_argv: list[str] = [
        ffmpeg_path,
        "-nostdin",
        "-v",
        "error",
        "-y",
        "-copyts",
        "-i",
        str(pre_mux),
        "-map",
        "0:v:0",
        "-c:v",
        "copy",
        "-bsf:v",
        f"setts=duration=if(eq(N\\,{last_idx})\\,{last_dur}\\,DURATION)",
    ]
    if plan.output.audio:
        post_argv.extend(["-map", "0:a:0", "-c:a", "copy"])
    else:
        post_argv.append("-an")
    post_argv.append(str(job.output_path))

    return CommandSpec(
        argv=tuple(argv),
        expected_output_path=job.output_path,
        cwd=job.workdir,
        post_argv=tuple(post_argv),
    )


def _b03_verify_inputs(plan: B03ScenarioPlan, *, manifests_dir: Path) -> VerifiedInputs:
    bundle = verify_b03_bundle_manifest(plan, manifests_dir=manifests_dir)
    ordered_paths = tuple(Path(p) for p in bundle["ordered_media_paths"])
    per_hashes = tuple(
        {
            "order_index": idx,
            "clip_id": cid,
            "sha256": bundle["clips_by_id"][cid]["sha256"],
            "path": bundle["clips_by_id"][cid]["media_path"],
        }
        for idx, cid in enumerate(plan.concat_op.order)
    )
    return VerifiedInputs(
        input_paths=ordered_paths,
        input_sha256=str(bundle["bundle_sha256"]),
        bundle_sha256=str(bundle["bundle_sha256"]),
        project_id=str(bundle.get("project_id", plan.project_id)),
        manifest=bundle,
        per_input_hashes=per_hashes,
        lineage_group=str(bundle.get("lineage_group")) if bundle.get("lineage_group") else None,
    )


class _B03SourceBundleReport:
    def __init__(self, passed: bool, total_frames: int, details: dict[str, Any]) -> None:
        self.passed = passed
        self.observed_frame_count = total_frames
        self._details = details

    def to_dict(self) -> dict[str, Any]:
        return {"passed": self.passed, "observed_frame_count": self.observed_frame_count, **self._details}


def _b03_validate_source(plan: B03ScenarioPlan, manifest: dict[str, Any]) -> Any:
    clips_by_id = manifest.get("clips_by_id") or {int(c["clip_id"]): c for c in manifest.get("clips", [])}
    missing = [cid for cid in plan.concat_op.order if cid not in clips_by_id]
    return _B03SourceBundleReport(
        passed=(len(missing) == 0),
        total_frames=plan.expect.total_frames,
        details={"clip_count": len(plan.clips), "order_len": len(plan.concat_op.order), "missing_clips": missing},
    )


def _b03_validate_output(
    plan: B03ScenarioPlan,
    output_path: Path,
    *,
    source_manifest: dict[str, Any] | None = None,
    work_dir: Path | None = None,
) -> ScenarioValidationOutcome:
    del source_manifest, work_dir
    rep = validate_b03_output(plan, output_path)
    return ScenarioValidationOutcome(
        passed=rep.passed,
        error_codes=tuple(rep.error_codes),
        total_errors=rep.total_errors,
        report_dict=rep.to_dict(),
        raw_report=rep,
    )


def _b03_evaluate_mutations(
    plan: B03ScenarioPlan,
    *,
    golden_output_path: Path,
    work_dir: Path,
    source_manifest: dict[str, Any] | None = None,
) -> Any:
    from veb.mutations.b03 import evaluate_validator_on_b03_mutations

    return evaluate_validator_on_b03_mutations(
        plan=plan,
        golden_output_mkv=golden_output_path,
        source_manifest=source_manifest,
        work_dir=work_dir,
    )


def _b03_plan_summary(plan: B03ScenarioPlan, plan_path: Path) -> dict[str, Any]:
    return {
        "status": "VALID",
        "plan_path": str(plan_path.resolve()),
        "id": plan.id,
        "scenario_kind": "b03",
        "layer": plan.layer,
        "fixture_id": plan.fixture_id,
        "timing_mode": plan.timing_mode,
        "audio": plan.output.audio,
        "clip_count": len(plan.clips),
        "total_frames": plan.expect.total_frames,
        "sha256": plan.sha256,
    }


def register_b03_scenario() -> None:
    register_ffmpeg_builder("b03", _ffmpeg_builder_b03)
    register_scenario(
        ScenarioHandler(
            kind="b03",
            parse_plan=validate_b03_plan,
            plan_to_dict=lambda p: p.raw,
            build_fixtures=build_b03_fixture,
            verify_inputs=_b03_verify_inputs,
            validate_source=_b03_validate_source,
            validate_output=_b03_validate_output,
            evaluate_mutations=_b03_evaluate_mutations,
            plan_summary=_b03_plan_summary,
        )
    )

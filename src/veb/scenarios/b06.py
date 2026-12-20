"""B06 audio mixing scenario registration and real FFmpeg volume+amix command builder."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from veb.adapters.base import CommandSpec, PreparedJob
from veb.adapters.ffmpeg import register_ffmpeg_builder
from veb.contracts.b06 import B06ScenarioPlan, validate_b06_plan
from veb.fixtures.b06 import build_b06_fixture
from veb.fixtures.frame_id import verify_fixture_manifest
from veb.metrics import MetricRecord
from veb.scenarios.registry import (
    ScenarioHandler,
    ScenarioValidationOutcome,
    VerifiedInputs,
    register_scenario,
)
from veb.validators.b06 import validate_b06_output


def build_b06_ffmpeg_argv(
    ffmpeg_path: str,
    plan: B06ScenarioPlan,
    *,
    voice_path: Path,
    bgm_path: Path,
    output_path: Path,
) -> tuple[str, ...]:
    op = plan.mix_op
    norm_flag = "1" if op.normalize else "0"
    fc = (
        f"[0:a]volume={op.voice_gain_db}dB[v];"
        f"[1:a]volume={op.bgm_gain_db}dB[b];"
        f"[v][b]amix=inputs=2:duration=longest:dropout_transition=0:normalize={norm_flag}[aout]"
    )
    return (
        ffmpeg_path, "-y", "-nostdin", "-v", "error", "-xerror",
        "-i", str(voice_path),
        "-i", str(bgm_path),
        "-filter_complex", fc,
        "-map", "[aout]",
        "-c:a", plan.output.codec,
        "-ar", str(plan.output.sample_rate),
        "-ac", str(plan.output.channels),
        str(output_path),
    )


def _ffmpeg_builder_b06(ffmpeg_path: str, job: PreparedJob) -> CommandSpec:
    plan: B06ScenarioPlan = job.plan
    argv = build_b06_ffmpeg_argv(
        ffmpeg_path,
        plan,
        voice_path=job.input_paths[0],
        bgm_path=job.input_paths[1],
        output_path=job.output_path,
    )
    return CommandSpec(argv=argv, expected_output_path=job.output_path, cwd=job.workdir)


def _b06_verify_inputs(plan: B06ScenarioPlan, *, manifests_dir: Path) -> VerifiedInputs:
    manifest_path = Path(manifests_dir) / f"{plan.fixture_id}.manifest.json"
    manifest = verify_fixture_manifest(manifest_path)
    voice_p = Path(manifest["voice_path"])
    bgm_p = Path(manifest["bgm_path"])
    return VerifiedInputs(
        input_paths=(voice_p, bgm_p),
        input_sha256=str(manifest["sha256"]),
        project_id=str(manifest.get("project_id", plan.project_id)),
        manifest=manifest,
        per_input_hashes=(
            {"role": "voice", "sha256": str(manifest["voice_sha256"]), "path": str(voice_p)},
            {"role": "bgm", "sha256": str(manifest["bgm_sha256"]), "path": str(bgm_p)},
        ),
    )


def _b06_validate_source(plan: B06ScenarioPlan, manifest: dict[str, Any]) -> Any:
    samples = int(manifest.get("total_samples", int(round(plan.input.duration_s * plan.input.sample_rate))))
    return SimpleNamespace(
        passed=True,
        observed_frame_count=samples,
        to_dict=lambda: {"passed": True, "total_samples": samples, "sample_rate": plan.input.sample_rate},
    )


def _b06_validate_output(
    plan: B06ScenarioPlan,
    output_path: Path,
    *,
    source_manifest: dict[str, Any] | None = None,
    work_dir: Path | None = None,
) -> ScenarioValidationOutcome:
    del source_manifest, work_dir
    rep = validate_b06_output(plan, output_path, timeout_s=float(plan.timeout_s))
    extra = [
        MetricRecord("b06_clipped_samples", rep.clipped_sample_count, "count", "validator"),
        MetricRecord("b06_max_sync_offset_samples", rep.max_sync_offset_samples, "samples", "validator"),
        MetricRecord("b06_left_rms_db", rep.left_rms_db, "dBFS", "validator"),
        MetricRecord("b06_right_rms_db", rep.right_rms_db, "dBFS", "validator"),
        MetricRecord("b06_channel_separation_db", rep.channel_separation_db, "dB", "validator"),
    ]
    return ScenarioValidationOutcome(
        passed=rep.passed,
        error_codes=tuple(rep.error_codes),
        total_errors=rep.total_errors,
        report_dict=rep.to_dict(),
        raw_report=rep,
        extra_metrics=tuple(extra),
    )


def _b06_evaluate_mutations(
    plan: B06ScenarioPlan,
    *,
    golden_output_path: Path,
    work_dir: Path,
    source_manifest: dict[str, Any] | None = None,
) -> Any:
    from veb.mutations.b06 import run_b06_mutation_suite

    assert source_manifest is not None
    return run_b06_mutation_suite(
        plan=plan,
        voice_path=Path(source_manifest["voice_path"]),
        bgm_path=Path(source_manifest["bgm_path"]),
        clean_output_path=golden_output_path,
        work_dir=work_dir / "mutations",
    )


def _b06_plan_summary(plan: B06ScenarioPlan, plan_path: Path) -> dict[str, Any]:
    return {
        "status": "VALID",
        "plan_path": str(plan_path.resolve()),
        "id": plan.id,
        "scenario_kind": "b06",
        "layer": plan.layer,
        "sha256": plan.sha256,
        "fixture_id": plan.fixture_id,
        "sample_rate": plan.input.sample_rate,
        "duration_s": plan.input.duration_s,
        "voice_gain_db": plan.mix_op.voice_gain_db,
        "bgm_gain_db": plan.mix_op.bgm_gain_db,
    }


def register_b06_scenario() -> None:
    register_ffmpeg_builder("b06", _ffmpeg_builder_b06)
    register_scenario(
        ScenarioHandler(
            kind="b06",
            parse_plan=validate_b06_plan,
            plan_to_dict=lambda p: p.raw,
            build_fixtures=build_b06_fixture,
            verify_inputs=_b06_verify_inputs,
            validate_source=_b06_validate_source,
            validate_output=_b06_validate_output,
            evaluate_mutations=_b06_evaluate_mutations,
            plan_summary=_b06_plan_summary,
        )
    )

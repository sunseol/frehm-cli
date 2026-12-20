"""Shared scenario registry decoupling runner, CLI, and adapters from scenario-specific code.

Supports B02/B02_VFR (v1.0 backward-compatible) and provides explicit registration points
for B01 (encoding & quality) and B03 (multi-clip concatenation & audio/VFR).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence

from veb.contracts import (
    ContractIssue,
    ContractValidationError,
    ScenarioPlan,
    validate_plan,
)
from veb.fixtures import build_frame_id_fixture, verify_fixture_manifest
from veb.metrics import MetricRecord
from veb.mutations import evaluate_validator_on_b02_mutations
from veb.validators import validate_output_media, validate_source_media


@dataclass(frozen=True)
class VerifiedInputs:
    """Normalized verified input asset descriptor returned by a scenario handler."""

    input_paths: tuple[Path, ...]
    input_sha256: str
    project_id: str
    manifest: dict[str, Any]
    bundle_sha256: str | None = None
    per_input_hashes: tuple[dict[str, Any], ...] = ()
    lineage_group: str | None = None


@dataclass(frozen=True)
class ScenarioValidationOutcome:
    """Uniform validation outcome returned to the shared runner."""

    passed: bool
    error_codes: tuple[str, ...]
    total_errors: int
    report_dict: dict[str, Any]
    raw_report: Any = None
    extra_metrics: tuple[MetricRecord, ...] = ()
    quality_measurement_ns: int | None = None
    reason_override: str | None = None
    status_override: str | None = None  # e.g. "UNSUPPORTED" if required capability absent


@dataclass(frozen=True)
class ScenarioHandler:
    """Explicit registration record for a benchmark scenario family."""

    kind: str
    parse_plan: Callable[..., Any]
    plan_to_dict: Callable[[Any], dict[str, Any]]
    build_fixtures: Callable[..., dict[str, Any]]
    verify_inputs: Callable[..., VerifiedInputs]
    validate_source: Callable[..., Any]
    validate_output: Callable[..., ScenarioValidationOutcome]
    evaluate_mutations: Callable[..., Any]
    run_custom: Callable[..., Any] | None = None
    plan_summary: Callable[[Any, Path], dict[str, Any]] | None = None


_SCENARIO_REGISTRY: dict[str, ScenarioHandler] = {}


def register_scenario(handler: ScenarioHandler) -> None:
    """Register or update a scenario handler explicitly by kind."""
    _SCENARIO_REGISTRY[handler.kind] = handler


def list_registered_scenarios() -> tuple[str, ...]:
    """Return sorted registered scenario kind identifiers."""
    return tuple(sorted(_SCENARIO_REGISTRY.keys()))


def detect_scenario_kind(raw: Any) -> str:
    """Detect scenario kind from a raw plan dict without weakening validation."""
    if not isinstance(raw, dict):
        raise ContractValidationError(
            [
                ContractIssue(
                    code="E_CONTRACT_SCHEMA",
                    message="Plan document must be a JSON object",
                    path="$",
                )
            ]
        )

    explicit = raw.get("scenario_kind")
    if explicit is not None:
        if isinstance(explicit, str) and explicit in _SCENARIO_REGISTRY:
            return explicit
        raise ContractValidationError(
            [
                ContractIssue(
                    code="E_CONTRACT_UNKNOWN_SCENARIO",
                    message=(
                        f"Unknown scenario_kind {explicit!r} "
                        f"(registered: {list(list_registered_scenarios())})"
                    ),
                    path="$.scenario_kind",
                )
            ]
        )

    # Backward-compatible detection for B02 v1.0 plans and op-based plans
    ops = raw.get("ops")
    if isinstance(ops, list) and ops and isinstance(ops[0], dict):
        op_name = ops[0].get("op")
        if op_name == "trim":
            return "b02"
        if op_name in ("encode", "encode_quality_target"):
            if "b01" in _SCENARIO_REGISTRY:
                return "b01"
            raise ContractValidationError(
                [
                    ContractIssue(
                        code="E_CONTRACT_UNKNOWN_SCENARIO",
                        message=f"Scenario handler for op {op_name!r} ('b01') is not registered",
                        path="$.ops[0].op",
                    )
                ]
            )
        if op_name == "concat":
            if "b03" in _SCENARIO_REGISTRY:
                return "b03"
            raise ContractValidationError(
                [
                    ContractIssue(
                        code="E_CONTRACT_UNKNOWN_SCENARIO",
                        message=f"Scenario handler for op {op_name!r} ('b03') is not registered",
                        path="$.ops[0].op",
                    )
                ]
            )
        raise ContractValidationError(
            [
                ContractIssue(
                    code="E_CONTRACT_UNKNOWN_SCENARIO",
                    message=f"Unsupported or unknown scenario operation {op_name!r}",
                    path="$.ops[0].op",
                )
            ]
        )

    # Fallback: legacy B02 schema validation will produce exact E_CONTRACT_SCHEMA errors
    if "fixture_id" in raw or "expect" in raw or "schema_version" in raw:
        return "b02"

    raise ContractValidationError(
        [
            ContractIssue(
                code="E_CONTRACT_UNKNOWN_SCENARIO",
                message="Could not determine scenario_kind from plan document",
                path="$",
            )
        ]
    )


def get_scenario_handler(plan_or_kind: Any) -> ScenarioHandler:
    """Resolve the registered ScenarioHandler for a plan object or scenario kind string."""
    if isinstance(plan_or_kind, str):
        kind = plan_or_kind
    else:
        kind = getattr(plan_or_kind, "scenario_kind", "b02")
    handler = _SCENARIO_REGISTRY.get(kind)
    if handler is None:
        raise ContractValidationError(
            [
                ContractIssue(
                    code="E_CONTRACT_UNKNOWN_SCENARIO",
                    message=f"No scenario handler registered for kind {kind!r}",
                    path="$",
                )
            ]
        )
    return handler


def load_any_plan(
    plan_data: Any,
    *,
    manifests_dir: Path | None = None,
) -> Any:
    """Parse and validate any registered scenario plan dict."""
    kind = detect_scenario_kind(plan_data)
    handler = get_scenario_handler(kind)
    return handler.parse_plan(plan_data, manifests_dir=manifests_dir)


def load_any_plan_file(
    path: Path,
    *,
    manifests_dir: Path | None = None,
) -> Any:
    """Load, detect kind, and validate any registered scenario plan JSON file."""
    plan_path = Path(path)
    if not plan_path.is_file():
        raise ContractValidationError(
            [
                ContractIssue(
                    code="E_CONTRACT_FILE_NOT_FOUND",
                    message=f"Plan file not found: {plan_path}",
                    path="$",
                )
            ]
        )
    try:
        data = json.loads(plan_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ContractValidationError(
            [
                ContractIssue(
                    code="E_CONTRACT_INVALID_JSON",
                    message=f"Invalid JSON in {plan_path}: {exc}",
                    path="$",
                )
            ]
        ) from exc
    return load_any_plan(data, manifests_dir=manifests_dir)


# ---------------------------------------------------------------------------
# Default B02 / B02_VFR handler (preserves v1.0 contract & hash verbatim)
# ---------------------------------------------------------------------------


def _b02_plan_to_dict(plan: ScenarioPlan) -> dict[str, Any]:
    inp_dict: dict[str, Any] = {
        "width": plan.input.width,
        "height": plan.input.height,
        "fps": [plan.input.fps.numerator, plan.input.fps.denominator],
        "frames": plan.input.frames,
    }
    if plan.input.timing_mode == "vfr":
        inp_dict["timing_mode"] = "vfr"
        if plan.input.vfr_pts_ticks is not None:
            inp_dict["vfr_pts_ticks"] = list(plan.input.vfr_pts_ticks)
        if plan.input.vfr_time_base is not None:
            inp_dict["vfr_time_base"] = [
                plan.input.vfr_time_base.numerator,
                plan.input.vfr_time_base.denominator,
            ]
        if plan.input.source_end_pts_ticks is not None:
            inp_dict["source_end_pts_ticks"] = plan.input.source_end_pts_ticks
        if plan.input.last_frame_duration_ticks is not None:
            inp_dict["last_frame_duration_ticks"] = plan.input.last_frame_duration_ticks

    out_dict: dict[str, Any] = {
        "container": plan.output.container,
        "codec": plan.output.codec,
        "pixel_format": plan.output.pixel_format,
        "audio": plan.output.audio,
    }
    if plan.output.video_stream_count != 1:
        out_dict["video_stream_count"] = plan.output.video_stream_count
    if plan.output.allow_attached_pic:
        out_dict["allow_attached_pic"] = True

    exp_dict: dict[str, Any] = {
        "first_id": plan.expect.first_id,
        "last_id": plan.expect.last_id,
        "count": plan.expect.count,
        "pts_origin": plan.expect.pts_origin,
        "pts_time_base": [
            plan.expect.pts_time_base.numerator,
            plan.expect.pts_time_base.denominator,
        ],
        "pts_rounding": plan.expect.pts_rounding,
        "pts_tolerance_ticks": plan.expect.pts_tolerance_ticks,
        "pixel_error": plan.expect.pixel_error,
    }
    if plan.expect.end_time_tolerance_ticks is not None:
        exp_dict["end_time_tolerance_ticks"] = plan.expect.end_time_tolerance_ticks

    return {
        "schema_version": plan.schema_version,
        "id": plan.id,
        "layer": plan.layer,
        "fixture_id": plan.fixture_id,
        "input": inp_dict,
        "ops": [
            {"op": op.op, "start": op.start, "end_exclusive": op.end_exclusive}
            for op in plan.ops
        ],
        "output": out_dict,
        "expect": exp_dict,
        "timeout_s": plan.timeout_s,
        "required": plan.required,
    }


def _b02_verify_inputs(plan: ScenarioPlan, *, manifests_dir: Path) -> VerifiedInputs:
    manifest_path = Path(manifests_dir) / f"{plan.fixture_id}.manifest.json"
    manifest = verify_fixture_manifest(manifest_path)
    source_media = Path(manifest["media_path"])
    if not source_media.is_absolute():
        source_media = (manifest_path.parent / source_media).resolve()
    sha = str(manifest["sha256"])
    return VerifiedInputs(
        input_paths=(source_media,),
        input_sha256=sha,
        project_id=str(manifest.get("project_id", "veb-synthetic-b02")),
        manifest=manifest,
        per_input_hashes=({"fixture_id": plan.fixture_id, "sha256": sha, "path": str(source_media)},),
    )


def _b02_validate_source(plan: ScenarioPlan, manifest: dict[str, Any]) -> Any:
    source_mkv = Path(manifest["media_path"])
    return validate_source_media(plan, source_mkv)


def _b02_validate_output(
    plan: ScenarioPlan,
    output_path: Path,
    *,
    source_manifest: dict[str, Any] | None = None,
    work_dir: Path | None = None,
) -> ScenarioValidationOutcome:
    del source_manifest, work_dir
    rep = validate_output_media(plan, output_path)
    return ScenarioValidationOutcome(
        passed=rep.passed,
        error_codes=tuple(rep.error_codes),
        total_errors=rep.total_errors,
        report_dict=rep.to_dict(),
        raw_report=rep,
    )


def _b02_evaluate_mutations(
    plan: ScenarioPlan,
    *,
    golden_output_path: Path,
    work_dir: Path,
    source_manifest: dict[str, Any] | None = None,
) -> Any:
    del source_manifest
    return evaluate_validator_on_b02_mutations(
        plan=plan,
        golden_output_mkv=golden_output_path,
        work_dir=work_dir,
    )


def _b02_plan_summary(plan: ScenarioPlan, plan_path: Path) -> dict[str, Any]:
    return {
        "status": "VALID",
        "plan_path": str(plan_path.resolve()),
        "id": plan.id,
        "layer": plan.layer,
        "fixture_id": plan.fixture_id,
        "sha256": plan.sha256,
        "expect": {
            "first_id": plan.expect.first_id,
            "last_id": plan.expect.last_id,
            "count": plan.expect.count,
            "pts_origin": plan.expect.pts_origin,
            "pts_time_base": [
                plan.expect.pts_time_base.numerator,
                plan.expect.pts_time_base.denominator,
            ],
            "pts_rounding": plan.expect.pts_rounding,
            "pts_tolerance_ticks": plan.expect.pts_tolerance_ticks,
            "pixel_error": plan.expect.pixel_error,
        },
    }


register_scenario(
    ScenarioHandler(
        kind="b02",
        parse_plan=validate_plan,
        plan_to_dict=_b02_plan_to_dict,
        build_fixtures=build_frame_id_fixture,
        verify_inputs=_b02_verify_inputs,
        validate_source=_b02_validate_source,
        validate_output=_b02_validate_output,
        evaluate_mutations=_b02_evaluate_mutations,
        plan_summary=_b02_plan_summary,
    )
)

"""B01 contract validation, canonical plan dataclasses, and SHA-256 pinning."""

from __future__ import annotations

import json
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from veb.contracts.validator import (
    ContractIssue,
    ContractValidationError,
    plan_sha256,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
B01_SCHEMA_PATH = REPO_ROOT / "schemas" / "b01_plan.schema.json"


@dataclass(frozen=True)
class B01InputSpec:
    width: int
    height: int
    fps: Fraction
    frames: int
    profile: str
    pixel_format: str
    color_primaries: str
    color_trc: str
    colorspace: str
    color_range: str
    sar: str
    audio: bool
    include_structural_markers: bool = False


@dataclass(frozen=True)
class B01EncodeOp:
    op: str  # "encode" or "encode_quality_target"
    encoder: str
    preset: str
    gop: int
    bframes: int
    threads: int
    crf: int | None = None
    target_metric: str | None = None
    target_value: float | None = None
    target_tolerance: float | None = None
    coarse_grid: tuple[int, ...] = ()
    bitrate_grid_kbps: tuple[int, ...] = ()


@dataclass(frozen=True)
class B01OutputSpec:
    container: str
    codec: str
    pixel_format: str
    color_primaries: str
    color_trc: str
    colorspace: str
    color_range: str
    sar: str
    audio: bool
    video_stream_count: int = 1
    allow_attached_pic: bool = False


@dataclass(frozen=True)
class B01ExpectSpec:
    count: int
    pts_origin: int
    pts_rounding: str
    pts_tolerance_ticks: int
    end_time_tolerance_ticks: int
    require_vmaf: bool = False
    min_ssim_mean: float | None = None
    max_color_patch_delta: float = 12.0


@dataclass(frozen=True)
class B01ScenarioPlan:
    schema_version: str
    scenario_kind: str
    id: str
    layer: str
    fixture_id: str
    project_id: str
    seed: int
    input: B01InputSpec
    ops: tuple[B01EncodeOp, ...]
    output: B01OutputSpec
    expect: B01ExpectSpec
    timeout_s: float
    required: bool
    sha256: str
    raw: dict[str, Any]
    required_capabilities: tuple[str, ...] = ()

    @property
    def encode_op(self) -> B01EncodeOp:
        return self.ops[0]


def validate_b01_plan(
    plan_data: Any,
    *,
    schema_path: Path = B01_SCHEMA_PATH,
    manifests_dir: Path | None = None,
) -> B01ScenarioPlan:
    """Validate a B01 plan dict against JSON Schema and semantic invariants."""
    if not schema_path.is_file():
        raise ContractValidationError(
            [ContractIssue("E_CONTRACT_SCHEMA_MISSING", f"Schema not found: {schema_path}")]
        )
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema)
    errors = sorted(validator.iter_errors(plan_data), key=lambda e: list(e.absolute_path))
    if errors:
        raise ContractValidationError(
            [
                ContractIssue(
                    code="E_CONTRACT_SCHEMA",
                    message=err.message,
                    path="$" + "".join(f"[{p}]" if isinstance(p, int) else f".{p}" for p in err.absolute_path),
                )
                for err in errors
            ]
        )

    issues: list[ContractIssue] = []
    inp = plan_data["input"]
    op_raw = plan_data["ops"][0]
    out = plan_data["output"]
    exp = plan_data["expect"]

    if exp["count"] != inp["frames"]:
        issues.append(
            ContractIssue(
                code="E_CONTRACT_SEMANTIC_EXPECT_MISMATCH",
                message=f"expect.count ({exp['count']}) != input.frames ({inp['frames']})",
                path="$.expect.count",
            )
        )

    if op_raw["op"] == "encode":
        if op_raw.get("crf") is None:
            issues.append(
                ContractIssue(
                    code="E_CONTRACT_B01_CRF_REQUIRED",
                    message="ops[0].crf is required for fixed 'encode' plans",
                    path="$.ops[0].crf",
                )
            )
    elif op_raw["op"] == "encode_quality_target":
        for req_field in ("target_metric", "target_value", "target_tolerance"):
            if op_raw.get(req_field) is None:
                issues.append(
                    ContractIssue(
                        code="E_CONTRACT_B01_QUALITY_TARGET_REQUIRED",
                        message=f"ops[0].{req_field} is required for 'encode_quality_target'",
                        path=f"$.ops[0].{req_field}",
                    )
                )
        if not op_raw.get("coarse_grid") and not op_raw.get("bitrate_grid_kbps"):
            issues.append(
                ContractIssue(
                    code="E_CONTRACT_B01_GRID_REQUIRED",
                    message="ops[0].coarse_grid or bitrate_grid_kbps is required for 'encode_quality_target'",
                    path="$.ops[0].coarse_grid",
                )
            )

    if manifests_dir is not None:
        mpath = Path(manifests_dir) / f"{plan_data['fixture_id']}.manifest.json"
        if not mpath.is_file():
            issues.append(
                ContractIssue(
                    code="E_CONTRACT_MISSING_ASSET",
                    message=f"Fixture manifest not found: {mpath}",
                    path="$.fixture_id",
                )
            )

    if issues:
        raise ContractValidationError(issues)

    return B01ScenarioPlan(
        schema_version=plan_data["schema_version"],
        scenario_kind=plan_data["scenario_kind"],
        id=plan_data["id"],
        layer=plan_data["layer"],
        fixture_id=plan_data["fixture_id"],
        project_id=plan_data["project_id"],
        seed=int(plan_data["seed"]),
        input=B01InputSpec(
            width=int(inp["width"]),
            height=int(inp["height"]),
            fps=Fraction(int(inp["fps"][0]), int(inp["fps"][1])),
            frames=int(inp["frames"]),
            profile=str(inp["profile"]),
            pixel_format=str(inp["pixel_format"]),
            color_primaries=str(inp["color_primaries"]),
            color_trc=str(inp["color_trc"]),
            colorspace=str(inp["colorspace"]),
            color_range=str(inp["color_range"]),
            sar=str(inp["sar"]),
            audio=bool(inp["audio"]),
            include_structural_markers=bool(inp.get("include_structural_markers", False)),
        ),
        ops=(
            B01EncodeOp(
                op=str(op_raw["op"]),
                encoder=str(op_raw["encoder"]),
                preset=str(op_raw["preset"]),
                gop=int(op_raw["gop"]),
                bframes=int(op_raw["bframes"]),
                threads=int(op_raw["threads"]),
                crf=int(op_raw["crf"]) if op_raw.get("crf") is not None else None,
                target_metric=str(op_raw["target_metric"]) if op_raw.get("target_metric") else None,
                target_value=float(op_raw["target_value"]) if op_raw.get("target_value") is not None else None,
                target_tolerance=float(op_raw["target_tolerance"]) if op_raw.get("target_tolerance") is not None else None,
                coarse_grid=tuple(int(x) for x in op_raw.get("coarse_grid", ())),
                bitrate_grid_kbps=tuple(int(x) for x in op_raw.get("bitrate_grid_kbps", ())),
            ),
        ),
        output=B01OutputSpec(
            container=str(out["container"]),
            codec=str(out["codec"]),
            pixel_format=str(out["pixel_format"]),
            color_primaries=str(out["color_primaries"]),
            color_trc=str(out["color_trc"]),
            colorspace=str(out["colorspace"]),
            color_range=str(out["color_range"]),
            sar=str(out["sar"]),
            audio=bool(out["audio"]),
            video_stream_count=int(out.get("video_stream_count", 1)),
            allow_attached_pic=bool(out.get("allow_attached_pic", False)),
        ),
        expect=B01ExpectSpec(
            count=int(exp["count"]),
            pts_origin=int(exp["pts_origin"]),
            pts_rounding=str(exp["pts_rounding"]),
            pts_tolerance_ticks=int(exp["pts_tolerance_ticks"]),
            end_time_tolerance_ticks=int(exp["end_time_tolerance_ticks"]),
            require_vmaf=bool(exp["require_vmaf"]),
            min_ssim_mean=float(exp["min_ssim_mean"]) if exp.get("min_ssim_mean") is not None else None,
            max_color_patch_delta=float(exp.get("max_color_patch_delta", 12.0)),
        ),
        timeout_s=float(plan_data["timeout_s"]),
        required=bool(plan_data["required"]),
        sha256=plan_sha256(plan_data),
        raw=json.loads(json.dumps(plan_data)),
        required_capabilities=tuple(plan_data.get("required_capabilities", ())),
    )


def validate_b01_plan_file(
    path: Path,
    *,
    schema_path: Path = B01_SCHEMA_PATH,
    manifests_dir: Path | None = None,
) -> B01ScenarioPlan:
    p = Path(path)
    if not p.is_file():
        raise ContractValidationError(
            [ContractIssue("E_CONTRACT_FILE_NOT_FOUND", f"Plan file not found: {p}")]
        )
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ContractValidationError(
            [ContractIssue("E_CONTRACT_INVALID_JSON", f"Invalid JSON in {p}: {exc}")]
        ) from exc
    return validate_b01_plan(data, schema_path=schema_path, manifests_dir=manifests_dir)

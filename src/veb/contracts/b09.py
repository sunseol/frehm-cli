"""Contract validation for B09 real 4K UHD to 9:16 vertical shorts transform."""

from __future__ import annotations

import json
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from veb.contracts.validator import ContractIssue, ContractValidationError, plan_sha256

REPO_ROOT = Path(__file__).resolve().parents[3]
B09_SCHEMA_PATH = REPO_ROOT / "schemas" / "b09_plan.schema.json"


@dataclass(frozen=True)
class B09InputSpec:
    width: int
    height: int
    fps: Fraction
    frames: int
    pixel_format: str
    color_primaries: str
    color_trc: str
    colorspace: str
    color_range: str


@dataclass(frozen=True)
class B09TransformOp:
    op: str
    rotation_deg: int
    crop_x: int
    crop_y: int
    crop_w: int
    crop_h: int
    target_w: int
    target_h: int
    encoder: str
    preset: str
    crf: int
    threads: int


@dataclass(frozen=True)
class B09OutputSpec:
    container: str
    codec: str
    width: int
    height: int
    pixel_format: str
    color_primaries: str
    color_trc: str
    colorspace: str
    color_range: str
    sar: str
    audio: bool


@dataclass(frozen=True)
class B09ExpectSpec:
    count: int
    target_dar: str
    max_roi_yuv_delta: float
    max_border_bleed_ratio: float


@dataclass(frozen=True)
class B09ScenarioPlan:
    schema_version: str
    scenario_kind: str
    id: str
    layer: str
    fixture_id: str
    project_id: str
    seed: int
    input: B09InputSpec
    transform_op: B09TransformOp
    output: B09OutputSpec
    expect: B09ExpectSpec
    timeout_s: int
    required: bool
    raw: dict[str, Any]
    sha256: str

    @property
    def ops(self) -> list[dict[str, Any]]:
        return list(self.raw["ops"])


def validate_b09_plan(
    data: Any,
    *,
    schema_path: Path = B09_SCHEMA_PATH,
    manifests_dir: Path | None = None,
) -> B09ScenarioPlan:
    del manifests_dir
    schema = json.loads(Path(schema_path).read_text(encoding="utf-8"))
    validator = Draft202012Validator(schema)
    issues: list[ContractIssue] = []
    for err in sorted(validator.iter_errors(data), key=lambda e: list(e.absolute_path)):
        p_str = ".".join(str(x) for x in err.absolute_path) or "$"
        issues.append(ContractIssue("E_SCHEMA", p_str, err.message))
    if issues:
        raise ContractValidationError(issues)

    inp = data["input"]
    op = data["ops"][0]
    out = data["output"]
    exp = data["expect"]

    rot = int(op["rotation_deg"])
    rot_w = int(inp["height"]) if rot in (90, 270) else int(inp["width"])
    rot_h = int(inp["width"]) if rot in (90, 270) else int(inp["height"])
    cx, cy, cw, ch = int(op["crop_x"]), int(op["crop_y"]), int(op["crop_w"]), int(op["crop_h"])
    if cx + cw > rot_w or cy + ch > rot_h:
        issues.append(
            ContractIssue("E_CROP_OUT_OF_BOUNDS", "ops.0", f"Crop ({cx},{cy},{cw},{ch}) exceeds rotated canvas ({rot_w}x{rot_h})")
        )
    if cw * 16 != ch * 9:
        issues.append(
            ContractIssue("E_CROP_ASPECT", "ops.0.crop_w", f"Crop {cw}x{ch} is not exact 9:16")
        )
    if int(exp["count"]) != int(inp["frames"]):
        issues.append(
            ContractIssue("E_FRAME_COUNT_MISMATCH", "expect.count", f"expect.count != input.frames")
        )
    if issues:
        raise ContractValidationError(issues)

    return B09ScenarioPlan(
        schema_version=str(data["schema_version"]),
        scenario_kind=str(data["scenario_kind"]),
        id=str(data["id"]),
        layer=str(data["layer"]),
        fixture_id=str(data["fixture_id"]),
        project_id=str(data["project_id"]),
        seed=int(data["seed"]),
        input=B09InputSpec(
            width=int(inp["width"]),
            height=int(inp["height"]),
            fps=Fraction(int(inp["fps"][0]), int(inp["fps"][1])),
            frames=int(inp["frames"]),
            pixel_format=str(inp["pixel_format"]),
            color_primaries=str(inp["color_primaries"]),
            color_trc=str(inp["color_trc"]),
            colorspace=str(inp["colorspace"]),
            color_range=str(inp["color_range"]),
        ),
        transform_op=B09TransformOp(
            op=str(op["op"]),
            rotation_deg=rot,
            crop_x=cx,
            crop_y=cy,
            crop_w=cw,
            crop_h=ch,
            target_w=int(op["target_w"]),
            target_h=int(op["target_h"]),
            encoder=str(op["encoder"]),
            preset=str(op["preset"]),
            crf=int(op["crf"]),
            threads=int(op["threads"]),
        ),
        output=B09OutputSpec(
            container=str(out["container"]),
            codec=str(out["codec"]),
            width=int(out["width"]),
            height=int(out["height"]),
            pixel_format=str(out["pixel_format"]),
            color_primaries=str(out["color_primaries"]),
            color_trc=str(out["color_trc"]),
            colorspace=str(out["colorspace"]),
            color_range=str(out["color_range"]),
            sar=str(out["sar"]),
            audio=bool(out["audio"]),
        ),
        expect=B09ExpectSpec(
            count=int(exp["count"]),
            target_dar=str(exp["target_dar"]),
            max_roi_yuv_delta=float(exp["max_roi_yuv_delta"]),
            max_border_bleed_ratio=float(exp["max_border_bleed_ratio"]),
        ),
        timeout_s=int(data["timeout_s"]),
        required=bool(data["required"]),
        raw=data,
        sha256=plan_sha256(data),
    )


def load_b09_plan_file(plan_path: Path) -> B09ScenarioPlan:
    p = Path(plan_path)
    if not p.is_file():
        raise ContractValidationError([ContractIssue("E_PLAN_MISSING", "$", f"Plan file not found: {p}")])
    return validate_b09_plan(json.loads(p.read_text(encoding="utf-8")))

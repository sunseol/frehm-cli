"""B05 10-layer image compositing contract parser and semantic validator."""

from __future__ import annotations

import json
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from veb.contracts.validator import ContractIssue, ContractValidationError, plan_sha256

REPO_ROOT = Path(__file__).resolve().parents[3]
B05_SCHEMA_PATH = REPO_ROOT / "schemas" / "b05_plan.schema.json"


@dataclass(frozen=True)
class B05InputSpec:
    width: int
    height: int
    fps: Fraction
    frames: int
    bg_rgb: tuple[int, int, int]
    pixel_format: str
    color_primaries: str
    color_trc: str
    colorspace: str
    color_range: str
    sar: str
    audio: bool


@dataclass(frozen=True)
class B05LayerSpec:
    id: str
    z_index: int
    anchor: str
    x: int
    y: int
    width: int
    height: int
    rgba: tuple[int, int, int, int]
    start_frame: int
    end_frame: int


@dataclass(frozen=True)
class B05CompositeOp:
    op: str
    encoder: str
    preset: str
    crf: int
    gop: int
    bframes: int
    threads: int
    layers: tuple[B05LayerSpec, ...]


@dataclass(frozen=True)
class B05OutputSpec:
    container: str
    codec: str
    pixel_format: str
    color_primaries: str
    color_trc: str
    colorspace: str
    color_range: str
    sar: str
    audio: bool
    video_stream_count: int
    allow_attached_pic: bool


@dataclass(frozen=True)
class B05ExpectSpec:
    count: int
    layer_count: int
    pts_origin: int
    pts_rounding: str
    pts_tolerance_ticks: int
    end_time_tolerance_ticks: int
    max_patch_yuv_delta: float
    max_outside_yuv_delta: float
    position_tolerance_px: int


@dataclass(frozen=True)
class B05ScenarioPlan:
    schema_version: str
    scenario_kind: str
    id: str
    layer: str
    fixture_id: str
    project_id: str
    seed: int
    input: B05InputSpec
    composite_op: B05CompositeOp
    output: B05OutputSpec
    expect: B05ExpectSpec
    timeout_s: float
    required: bool
    sha256: str
    raw: dict[str, Any]

    @property
    def ops(self) -> tuple[B05CompositeOp, ...]:
        return (self.composite_op,)


def resolve_anchor_top_left(anchor: str, x: int, y: int, width: int, height: int) -> tuple[int, int]:
    """Convert anchor-referenced (x, y) to top-left canvas coordinates."""
    if anchor == "top_left":
        return x, y
    if anchor == "center":
        return x - width // 2, y - height // 2
    if anchor == "top_right":
        return x - width, y
    if anchor == "bottom_left":
        return x, y - height
    if anchor == "bottom_right":
        return x - width, y - height
    raise ValueError(f"Unsupported anchor: {anchor}")


def validate_b05_plan(
    raw: dict[str, Any],
    *,
    manifests_dir: Path | None = None,
) -> B05ScenarioPlan:
    schema = json.loads(B05_SCHEMA_PATH.read_text(encoding="utf-8"))
    validator = Draft202012Validator(schema)
    issues: list[ContractIssue] = []
    for err in sorted(validator.iter_errors(raw), key=lambda e: list(e.path)):
        path = "$." + ".".join(str(p) for p in err.path) if err.path else "$"
        issues.append(ContractIssue(code="E_CONTRACT_SCHEMA", path=path, message=err.message))
    if issues:
        raise ContractValidationError(issues)

    inp = raw["input"]
    w, h = int(inp["width"]), int(inp["height"])
    frames = int(inp["frames"])
    if (w % 2) != 0 or (h % 2) != 0:
        issues.append(ContractIssue("E_CONTRACT_ODD_DIMS", "$.input", f"Even dimensions required, got {w}x{h}"))

    exp = raw["expect"]
    if int(exp["count"]) != frames:
        issues.append(ContractIssue("E_CONTRACT_COUNT_MISMATCH", "$.expect.count", f"{exp['count']} != {frames}"))

    op_raw = raw["ops"][0]
    layers_raw = op_raw["layers"]
    if int(exp["layer_count"]) != len(layers_raw):
        issues.append(
            ContractIssue("E_CONTRACT_LAYER_COUNT_MISMATCH", "$.expect.layer_count", f"{exp['layer_count']} != {len(layers_raw)}")
        )

    seen_ids: set[str] = set()
    parsed_layers: list[B05LayerSpec] = []
    for idx, lr in enumerate(layers_raw):
        lid = str(lr["id"])
        if lid in seen_ids:
            issues.append(ContractIssue("E_CONTRACT_DUPLICATE_LAYER_ID", f"$.ops[0].layers[{idx}].id", f"Duplicate layer id '{lid}'"))
        seen_ids.add(lid)
        sf, ef = int(lr["start_frame"]), int(lr["end_frame"])
        if sf >= ef:
            issues.append(ContractIssue("E_CONTRACT_INVALID_RANGE", f"$.ops[0].layers[{idx}]", f"start_frame ({sf}) >= end_frame ({ef})"))
        if ef > frames:
            issues.append(ContractIssue("E_CONTRACT_RANGE_EXCEEDS_INPUT", f"$.ops[0].layers[{idx}].end_frame", f"end_frame ({ef}) > frames ({frames})"))
        lx, ly = resolve_anchor_top_left(str(lr["anchor"]), int(lr["x"]), int(lr["y"]), int(lr["width"]), int(lr["height"]))
        if lx < 0 or ly < 0 or lx + int(lr["width"]) > w or ly + int(lr["height"]) > h:
            issues.append(
                ContractIssue(
                    "E_CONTRACT_LAYER_CLIPPED",
                    f"$.ops[0].layers[{idx}]",
                    f"Layer '{lid}' resolved rect ({lx},{ly},{lr['width']}x{lr['height']}) outside {w}x{h}",
                )
            )
        parsed_layers.append(
            B05LayerSpec(
                id=lid,
                z_index=int(lr["z_index"]),
                anchor=str(lr["anchor"]),
                x=int(lr["x"]),
                y=int(lr["y"]),
                width=int(lr["width"]),
                height=int(lr["height"]),
                rgba=(int(lr["rgba"][0]), int(lr["rgba"][1]), int(lr["rgba"][2]), int(lr["rgba"][3])),
                start_frame=sf,
                end_frame=ef,
            )
        )

    if issues:
        raise ContractValidationError(issues)

    out_raw = raw["output"]
    return B05ScenarioPlan(
        schema_version=str(raw["schema_version"]),
        scenario_kind="b05",
        id=str(raw["id"]),
        layer=str(raw["layer"]),
        fixture_id=str(raw["fixture_id"]),
        project_id=str(raw["project_id"]),
        seed=int(raw["seed"]),
        input=B05InputSpec(
            width=w,
            height=h,
            fps=Fraction(int(inp["fps"][0]), int(inp["fps"][1])),
            frames=frames,
            bg_rgb=(int(inp["bg_rgb"][0]), int(inp["bg_rgb"][1]), int(inp["bg_rgb"][2])),
            pixel_format=str(inp["pixel_format"]),
            color_primaries=str(inp["color_primaries"]),
            color_trc=str(inp["color_trc"]),
            colorspace=str(inp["colorspace"]),
            color_range=str(inp["color_range"]),
            sar=str(inp["sar"]),
            audio=bool(inp["audio"]),
        ),
        composite_op=B05CompositeOp(
            op=str(op_raw["op"]),
            encoder=str(op_raw["encoder"]),
            preset=str(op_raw["preset"]),
            crf=int(op_raw["crf"]),
            gop=int(op_raw["gop"]),
            bframes=int(op_raw["bframes"]),
            threads=int(op_raw["threads"]),
            layers=tuple(parsed_layers),
        ),
        output=B05OutputSpec(
            container=str(out_raw["container"]),
            codec=str(out_raw["codec"]),
            pixel_format=str(out_raw["pixel_format"]),
            color_primaries=str(out_raw["color_primaries"]),
            color_trc=str(out_raw["color_trc"]),
            colorspace=str(out_raw["colorspace"]),
            color_range=str(out_raw["color_range"]),
            sar=str(out_raw["sar"]),
            audio=bool(out_raw["audio"]),
            video_stream_count=int(out_raw["video_stream_count"]),
            allow_attached_pic=bool(out_raw["allow_attached_pic"]),
        ),
        expect=B05ExpectSpec(
            count=int(exp["count"]),
            layer_count=int(exp["layer_count"]),
            pts_origin=int(exp["pts_origin"]),
            pts_rounding=str(exp["pts_rounding"]),
            pts_tolerance_ticks=int(exp["pts_tolerance_ticks"]),
            end_time_tolerance_ticks=int(exp["end_time_tolerance_ticks"]),
            max_patch_yuv_delta=float(exp["max_patch_yuv_delta"]),
            max_outside_yuv_delta=float(exp["max_outside_yuv_delta"]),
            position_tolerance_px=int(exp["position_tolerance_px"]),
        ),
        timeout_s=float(raw["timeout_s"]),
        required=bool(raw["required"]),
        sha256=plan_sha256(raw),
        raw=raw,
    )


def validate_b05_plan_file(plan_path: Path) -> B05ScenarioPlan:
    p = Path(plan_path)
    if not p.is_file():
        raise ContractValidationError([ContractIssue("E_PLAN_NOT_FOUND", "$", f"Plan file not found: {p}")])
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ContractValidationError([ContractIssue("E_PLAN_JSON_INVALID", "$", f"Invalid JSON: {exc}")]) from exc
    return validate_b05_plan(raw)

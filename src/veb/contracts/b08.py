"""Contract validation for B08 image 10px move & restore incremental cache benchmark."""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from veb.contracts.b05 import B05ScenarioPlan, validate_b05_plan
from veb.contracts.validator import (
    ContractIssue as ValidationIssue,
    ContractValidationError,
    plan_sha256 as canonical_plan_sha256,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
B08_SCHEMA_PATH = REPO_ROOT / "schemas" / "b08_plan.schema.json"


@dataclass(frozen=True)
class B08MoveRestoreOp:
    target_layer_id: str
    dx: int
    dy: int
    restore_after_move: bool
    segment_frames: int


@dataclass(frozen=True)
class B08ExpectSpec:
    preserved_max_yuv_delta: float
    restore_max_yuv_delta: float


@dataclass(frozen=True)
class B08ScenarioPlan:
    schema_version: str
    scenario_kind: str
    id: str
    layer: str
    fixture_id: str
    project_id: str
    seed: int
    edit_op: B08MoveRestoreOp
    expect: B08ExpectSpec
    timeout_s: int
    required: bool
    base_plan: B05ScenarioPlan
    moved_plan: B05ScenarioPlan
    raw: dict[str, Any]
    sha256: str

    @property
    def ops(self) -> list[dict[str, Any]]:
        return list(self.raw["ops"])

    @property
    def output(self) -> Any:
        return self.base_plan.output

    @property
    def input(self) -> Any:
        return self.base_plan.input


def validate_b08_plan(
    data: Any,
    *,
    schema_path: Path = B08_SCHEMA_PATH,
    manifests_dir: Path | None = None,
) -> B08ScenarioPlan:
    del manifests_dir
    schema = json.loads(Path(schema_path).read_text(encoding="utf-8"))
    validator = Draft202012Validator(schema)
    issues: list[ValidationIssue] = []
    for err in sorted(validator.iter_errors(data), key=lambda e: list(e.absolute_path)):
        p_str = ".".join(str(x) for x in err.absolute_path) or "$"
        issues.append(ValidationIssue("E_SCHEMA", p_str, err.message))
    if issues:
        raise ContractValidationError(issues)

    op = data["ops"][0]
    target_id = str(op["target_layer_id"])
    dx = int(op["dx"])
    dy = int(op["dy"])
    restore_after_move = bool(op["restore_after_move"])
    seg_frames = int(op["segment_frames"])

    if dx == 0 and dy == 0:
        issues.append(ValidationIssue("E_ZERO_DISPLACEMENT", "ops.0.dx", "dx and dy cannot both be 0"))

    exp = data["expect"]
    b05_expect = {
        "count": exp["count"],
        "layer_count": exp["layer_count"],
        "pts_origin": exp["pts_origin"],
        "pts_rounding": exp["pts_rounding"],
        "pts_tolerance_ticks": exp["pts_tolerance_ticks"],
        "end_time_tolerance_ticks": exp["end_time_tolerance_ticks"],
        "max_patch_yuv_delta": exp["max_patch_yuv_delta"],
        "max_outside_yuv_delta": exp["max_outside_yuv_delta"],
        "position_tolerance_px": exp["position_tolerance_px"],
    }
    base_b05_raw = {
        "schema_version": "1.0",
        "scenario_kind": "b05",
        "id": f"{data['id']}_BASE",
        "layer": data["layer"],
        "fixture_id": data["fixture_id"],
        "project_id": data["project_id"],
        "seed": data["seed"],
        "input": copy.deepcopy(data["input"]),
        "ops": [copy.deepcopy(data["base_composite"])],
        "output": copy.deepcopy(data["output"]),
        "expect": copy.deepcopy(b05_expect),
        "timeout_s": data["timeout_s"],
        "required": data["required"],
    }
    base_plan = validate_b05_plan(base_b05_raw)

    if base_plan.input.frames % seg_frames != 0:
        issues.append(
            ValidationIssue(
                "E_SEGMENT_DIVISIBILITY",
                "ops.0.segment_frames",
                f"frames ({base_plan.input.frames}) must be divisible by segment_frames ({seg_frames})",
            )
        )

    moved_b05_raw = copy.deepcopy(base_b05_raw)
    moved_b05_raw["id"] = f"{data['id']}_MOVED"
    found = False
    for ly in moved_b05_raw["ops"][0]["layers"]:
        if ly["id"] == target_id:
            found = True
            ly["x"] = int(ly["x"]) + dx
            ly["y"] = int(ly["y"]) + dy
            break
    if not found:
        issues.append(
            ValidationIssue("E_TARGET_LAYER_NOT_FOUND", "ops.0.target_layer_id", f"Layer '{target_id}' not found")
        )
    if issues:
        raise ContractValidationError(issues)

    moved_plan = validate_b05_plan(moved_b05_raw)
    return B08ScenarioPlan(
        schema_version=str(data["schema_version"]),
        scenario_kind=str(data["scenario_kind"]),
        id=str(data["id"]),
        layer=str(data["layer"]),
        fixture_id=str(data["fixture_id"]),
        project_id=str(data["project_id"]),
        seed=int(data["seed"]),
        edit_op=B08MoveRestoreOp(
            target_layer_id=target_id,
            dx=dx,
            dy=dy,
            restore_after_move=restore_after_move,
            segment_frames=seg_frames,
        ),
        expect=B08ExpectSpec(
            preserved_max_yuv_delta=float(exp["preserved_max_yuv_delta"]),
            restore_max_yuv_delta=float(exp["restore_max_yuv_delta"]),
        ),
        timeout_s=int(data["timeout_s"]),
        required=bool(data["required"]),
        base_plan=base_plan,
        moved_plan=moved_plan,
        raw=data,
        sha256=canonical_plan_sha256(data),
    )


def load_b08_plan_file(plan_path: Path) -> B08ScenarioPlan:
    p = Path(plan_path)
    if not p.is_file():
        raise ContractValidationError([ValidationIssue("E_PLAN_MISSING", "$", f"Plan file not found: {p}")])
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ContractValidationError([ValidationIssue("E_JSON_SYNTAX", "$", f"Invalid JSON: {exc}")]) from exc
    return validate_b08_plan(data)

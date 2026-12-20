"""Contract validation for B11 isolated kill, cleanup, and recovery benchmark."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from veb.contracts.validator import ContractIssue, ContractValidationError, plan_sha256

REPO_ROOT = Path(__file__).resolve().parents[3]
B11_SCHEMA_PATH = REPO_ROOT / "schemas" / "b11_plan.schema.json"


@dataclass(frozen=True)
class B11RecoveryOp:
    op: str
    width: int
    height: int
    frames: int
    kill_signal: str
    kill_after_ms: int
    preset: str


@dataclass(frozen=True)
class B11OutputSpec:
    container: str
    codec: str
    pixel_format: str
    audio: bool


@dataclass(frozen=True)
class B11ExpectSpec:
    max_orphan_processes: int
    forbid_corrupt_final_publish: bool
    max_residual_temp_after_cleanup: int
    require_baseline_pixel_match: bool


@dataclass(frozen=True)
class B11ScenarioPlan:
    schema_version: str
    scenario_kind: str
    id: str
    layer: str
    fixture_id: str
    project_id: str
    seed: int
    recovery_op: B11RecoveryOp
    output: B11OutputSpec
    expect: B11ExpectSpec
    timeout_s: int
    required: bool
    raw: dict[str, Any]
    sha256: str

    @property
    def ops(self) -> list[dict[str, Any]]:
        return list(self.raw["ops"])


def validate_b11_plan(
    data: Any,
    *,
    schema_path: Path = B11_SCHEMA_PATH,
    manifests_dir: Path | None = None,
) -> B11ScenarioPlan:
    del manifests_dir
    schema = json.loads(Path(schema_path).read_text(encoding="utf-8"))
    validator = Draft202012Validator(schema)
    issues: list[ContractIssue] = []
    for err in sorted(validator.iter_errors(data), key=lambda e: list(e.absolute_path)):
        p_str = ".".join(str(x) for x in err.absolute_path) or "$"
        issues.append(ContractIssue("E_SCHEMA", p_str, err.message))
    if issues:
        raise ContractValidationError(issues)

    op = data["ops"][0]
    out = data["output"]
    exp = data["expect"]
    return B11ScenarioPlan(
        schema_version=str(data["schema_version"]),
        scenario_kind=str(data["scenario_kind"]),
        id=str(data["id"]),
        layer=str(data["layer"]),
        fixture_id=str(data["fixture_id"]),
        project_id=str(data["project_id"]),
        seed=int(data["seed"]),
        recovery_op=B11RecoveryOp(
            op=str(op["op"]),
            width=int(op["width"]),
            height=int(op["height"]),
            frames=int(op["frames"]),
            kill_signal=str(op["kill_signal"]),
            kill_after_ms=int(op["kill_after_ms"]),
            preset=str(op["preset"]),
        ),
        output=B11OutputSpec(
            container=str(out["container"]),
            codec=str(out["codec"]),
            pixel_format=str(out["pixel_format"]),
            audio=bool(out["audio"]),
        ),
        expect=B11ExpectSpec(
            max_orphan_processes=int(exp["max_orphan_processes"]),
            forbid_corrupt_final_publish=bool(exp["forbid_corrupt_final_publish"]),
            max_residual_temp_after_cleanup=int(exp["max_residual_temp_after_cleanup"]),
            require_baseline_pixel_match=bool(exp["require_baseline_pixel_match"]),
        ),
        timeout_s=int(data["timeout_s"]),
        required=bool(data["required"]),
        raw=data,
        sha256=plan_sha256(data),
    )


def load_b11_plan_file(plan_path: Path) -> B11ScenarioPlan:
    p = Path(plan_path)
    if not p.is_file():
        raise ContractValidationError([ContractIssue("E_PLAN_MISSING", "$", f"Plan not found: {p}")])
    return validate_b11_plan(json.loads(p.read_text(encoding="utf-8")))

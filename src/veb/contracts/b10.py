"""Contract validation for B10 repeat/long-run stability benchmark."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from veb.contracts.validator import ContractIssue, ContractValidationError, plan_sha256

REPO_ROOT = Path(__file__).resolve().parents[3]
B10_SCHEMA_PATH = REPO_ROOT / "schemas" / "b10_plan.schema.json"


@dataclass(frozen=True)
class B10StabilityOp:
    op: str
    same_input_repeats: int
    diverse_project_repeats: int
    frames_per_job: int
    width: int
    height: int
    max_total_duration_s: float
    max_per_iter_rss_mb: float


@dataclass(frozen=True)
class B10OutputSpec:
    container: str
    codec: str
    pixel_format: str
    audio: bool


@dataclass(frozen=True)
class B10ExpectSpec:
    max_failure_rate: float
    max_rss_slope_mb_per_iter: float
    require_same_input_determinism: bool


@dataclass(frozen=True)
class B10ScenarioPlan:
    schema_version: str
    scenario_kind: str
    id: str
    layer: str
    fixture_id: str
    project_id: str
    seed: int
    stability_op: B10StabilityOp
    output: B10OutputSpec
    expect: B10ExpectSpec
    timeout_s: int
    required: bool
    raw: dict[str, Any]
    sha256: str

    @property
    def ops(self) -> list[dict[str, Any]]:
        return list(self.raw["ops"])


def validate_b10_plan(
    data: Any,
    *,
    schema_path: Path = B10_SCHEMA_PATH,
    manifests_dir: Path | None = None,
) -> B10ScenarioPlan:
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
    return B10ScenarioPlan(
        schema_version=str(data["schema_version"]),
        scenario_kind=str(data["scenario_kind"]),
        id=str(data["id"]),
        layer=str(data["layer"]),
        fixture_id=str(data["fixture_id"]),
        project_id=str(data["project_id"]),
        seed=int(data["seed"]),
        stability_op=B10StabilityOp(
            op=str(op["op"]),
            same_input_repeats=int(op["same_input_repeats"]),
            diverse_project_repeats=int(op["diverse_project_repeats"]),
            frames_per_job=int(op["frames_per_job"]),
            width=int(op["width"]),
            height=int(op["height"]),
            max_total_duration_s=float(op["max_total_duration_s"]),
            max_per_iter_rss_mb=float(op["max_per_iter_rss_mb"]),
        ),
        output=B10OutputSpec(
            container=str(out["container"]),
            codec=str(out["codec"]),
            pixel_format=str(out["pixel_format"]),
            audio=bool(out["audio"]),
        ),
        expect=B10ExpectSpec(
            max_failure_rate=float(exp["max_failure_rate"]),
            max_rss_slope_mb_per_iter=float(exp["max_rss_slope_mb_per_iter"]),
            require_same_input_determinism=bool(exp["require_same_input_determinism"]),
        ),
        timeout_s=int(data["timeout_s"]),
        required=bool(data["required"]),
        raw=data,
        sha256=plan_sha256(data),
    )


def load_b10_plan_file(plan_path: Path) -> B10ScenarioPlan:
    p = Path(plan_path)
    if not p.is_file():
        raise ContractValidationError([ContractIssue("E_PLAN_MISSING", "$", f"Plan not found: {p}")])
    return validate_b10_plan(json.loads(p.read_text(encoding="utf-8")))

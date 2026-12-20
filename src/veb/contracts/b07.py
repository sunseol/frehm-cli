"""Contract validation for B07 single-character subtitle edit & cache benchmark."""

from __future__ import annotations

import copy
import json
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from veb.contracts.b04 import B04ScenarioPlan, validate_b04_plan
from veb.contracts.validator import (
    ContractIssue as ValidationIssue,
    ContractValidationError,
    plan_sha256 as canonical_plan_sha256,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
B07_SCHEMA_PATH = REPO_ROOT / "schemas" / "b07_plan.schema.json"


@dataclass(frozen=True)
class B07EditOp:
    target_event_id: str
    original_text: str
    edited_text: str
    segment_frames: int


@dataclass(frozen=True)
class B07ExpectSpec:
    changed_region_min_luma_delta: float
    preserved_region_max_luma_delta: float
    stale_cache_match_max_luma_delta: float


@dataclass(frozen=True)
class B07ScenarioPlan:
    schema_version: str
    scenario_kind: str
    id: str
    layer: str
    base_plan_path: str
    fixture_id: str
    project_id: str
    seed: int
    edit_op: B07EditOp
    expect: B07ExpectSpec
    timeout_s: int
    required: bool
    base_plan: B04ScenarioPlan
    edited_plan: B04ScenarioPlan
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


def _resolve_base_plan_path(base_plan_path: str) -> Path:
    p = Path(base_plan_path)
    if p.is_absolute():
        return p
    return (REPO_ROOT / p).resolve()


def validate_b07_plan(
    data: Any,
    *,
    schema_path: Path = B07_SCHEMA_PATH,
    manifests_dir: Path | None = None,
) -> B07ScenarioPlan:
    del manifests_dir
    schema = json.loads(Path(schema_path).read_text(encoding="utf-8"))
    validator = Draft202012Validator(schema)
    issues: list[ValidationIssue] = []
    for err in sorted(validator.iter_errors(data), key=lambda e: list(e.absolute_path)):
        p_str = ".".join(str(x) for x in err.absolute_path) or "$"
        issues.append(ValidationIssue("E_SCHEMA", p_str, err.message))
    if issues:
        raise ContractValidationError(issues)

    base_path = _resolve_base_plan_path(str(data["base_plan_path"]))
    if not base_path.is_file():
        raise ContractValidationError(
            [ValidationIssue("E_BASE_PLAN_MISSING", "base_plan_path", f"Not found: {base_path}")]
        )
    base_raw = json.loads(base_path.read_text(encoding="utf-8"))
    base_plan = validate_b04_plan(base_raw)

    op = data["ops"][0]
    target_id = str(op["target_event_id"])
    orig_text = unicodedata.normalize(base_plan.font.normalization, str(op["original_text"]))
    edit_text = unicodedata.normalize(base_plan.font.normalization, str(op["edited_text"]))
    seg_frames = int(op["segment_frames"])

    if orig_text == edit_text:
        issues.append(
            ValidationIssue("E_NOOP_EDIT", "ops.0.edited_text", "edited_text must differ from original_text")
        )
    if base_plan.input.frames % seg_frames != 0:
        issues.append(
            ValidationIssue(
                "E_SEGMENT_DIVISIBILITY",
                "ops.0.segment_frames",
                f"base frames ({base_plan.input.frames}) must be divisible by segment_frames ({seg_frames})",
            )
        )

    # Find target event in base_raw and construct edited_plan
    edited_raw = copy.deepcopy(base_raw)
    found = False
    for ev in edited_raw["ops"][0]["events"]:
        if ev["id"] == target_id:
            found = True
            cur_norm = unicodedata.normalize(base_plan.font.normalization, str(ev["text"]))
            if cur_norm != orig_text:
                issues.append(
                    ValidationIssue(
                        "E_ORIGINAL_TEXT_MISMATCH",
                        "ops.0.original_text",
                        f"Base plan event {target_id} text '{cur_norm}' != original_text '{orig_text}'",
                    )
                )
            ev["text"] = edit_text
            break
    if not found:
        issues.append(
            ValidationIssue("E_TARGET_EVENT_NOT_FOUND", "ops.0.target_event_id", f"Event '{target_id}' not in base plan")
        )
    if issues:
        raise ContractValidationError(issues)

    edited_raw["id"] = f"{data['id']}_EDITED"
    edited_plan = validate_b04_plan(edited_raw)

    exp = data["expect"]
    return B07ScenarioPlan(
        schema_version=str(data["schema_version"]),
        scenario_kind=str(data["scenario_kind"]),
        id=str(data["id"]),
        layer=str(data["layer"]),
        base_plan_path=str(data["base_plan_path"]),
        fixture_id=base_plan.fixture_id,
        project_id=str(data["project_id"]),
        seed=int(data["seed"]),
        edit_op=B07EditOp(
            target_event_id=target_id,
            original_text=orig_text,
            edited_text=edit_text,
            segment_frames=seg_frames,
        ),
        expect=B07ExpectSpec(
            changed_region_min_luma_delta=float(exp["changed_region_min_luma_delta"]),
            preserved_region_max_luma_delta=float(exp["preserved_region_max_luma_delta"]),
            stale_cache_match_max_luma_delta=float(exp["stale_cache_match_max_luma_delta"]),
        ),
        timeout_s=int(data["timeout_s"]),
        required=bool(data["required"]),
        base_plan=base_plan,
        edited_plan=edited_plan,
        raw=data,
        sha256=canonical_plan_sha256(data),
    )


def load_b07_plan_file(plan_path: Path) -> B07ScenarioPlan:
    p = Path(plan_path)
    if not p.is_file():
        raise ContractValidationError([ValidationIssue("E_PLAN_MISSING", "$", f"Plan file not found: {p}")])
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ContractValidationError([ValidationIssue("E_JSON_SYNTAX", "$", f"Invalid JSON: {exc}")]) from exc
    return validate_b07_plan(data)

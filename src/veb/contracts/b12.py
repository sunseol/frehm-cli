"""Contract validation for B12 10-step AI sequential editing benchmark."""

from __future__ import annotations

import json
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from veb.contracts.validator import ContractIssue, ContractValidationError, plan_sha256

REPO_ROOT = Path(__file__).resolve().parents[3]
B12_SCHEMA_PATH = REPO_ROOT / "schemas" / "b12_plan.schema.json"


@dataclass(frozen=True)
class B12StepSpec:
    step_index: int
    instruction: str
    action: str
    params: dict[str, Any]
    expected_assertions: dict[str, Any]


@dataclass(frozen=True)
class B12InputSpec:
    width: int
    height: int
    fps: Fraction
    frames: int
    bg_rgb: tuple[int, int, int]
    sample_rate: int


@dataclass(frozen=True)
class B12FontSpec:
    path: str
    sha256: str
    scale: int
    char_spacing: int
    line_spacing: int
    normalization: str


@dataclass(frozen=True)
class B12OutputSpec:
    container: str
    codec: str
    pixel_format: str
    audio: bool


@dataclass(frozen=True)
class B12ExpectSpec:
    final_frames: int
    max_failed_steps: int
    max_human_interventions: int
    forbid_external_api: bool
    max_patch_yuv_delta: float


@dataclass(frozen=True)
class B12ScenarioPlan:
    schema_version: str
    scenario_kind: str
    id: str
    layer: str
    fixture_id: str
    project_id: str
    seed: int
    input: B12InputSpec
    font: B12FontSpec
    steps: tuple[B12StepSpec, ...]
    output: B12OutputSpec
    expect: B12ExpectSpec
    timeout_s: int
    required: bool
    raw: dict[str, Any]
    sha256: str

    @property
    def ops(self) -> list[dict[str, Any]]:
        return list(self.raw["ops"])


def validate_b12_plan(
    data: Any,
    *,
    schema_path: Path = B12_SCHEMA_PATH,
    manifests_dir: Path | None = None,
) -> B12ScenarioPlan:
    del manifests_dir
    schema = json.loads(Path(schema_path).read_text(encoding="utf-8"))
    validator = Draft202012Validator(schema)
    issues: list[ContractIssue] = []
    for err in sorted(validator.iter_errors(data), key=lambda e: list(e.absolute_path)):
        p_str = ".".join(str(x) for x in err.absolute_path) or "$"
        issues.append(ContractIssue("E_SCHEMA", p_str, err.message))
    if issues:
        raise ContractValidationError(issues)

    steps_raw = data["ops"][0]["steps"]
    steps: list[B12StepSpec] = []
    for i, st in enumerate(steps_raw, start=1):
        if int(st["step_index"]) != i:
            issues.append(ContractIssue("E_STEP_ORDER", f"ops.0.steps.{i-1}.step_index", f"Expected {i}"))
        steps.append(
            B12StepSpec(
                step_index=int(st["step_index"]),
                instruction=str(st["instruction"]),
                action=str(st["action"]),
                params=dict(st["params"]),
                expected_assertions=dict(st["expected_assertions"]),
            )
        )
    if issues:
        raise ContractValidationError(issues)

    inp = data["input"]
    fnt = data["font"]
    out = data["output"]
    exp = data["expect"]
    return B12ScenarioPlan(
        schema_version=str(data["schema_version"]),
        scenario_kind=str(data["scenario_kind"]),
        id=str(data["id"]),
        layer=str(data["layer"]),
        fixture_id=str(data["fixture_id"]),
        project_id=str(data["project_id"]),
        seed=int(data["seed"]),
        input=B12InputSpec(
            width=int(inp["width"]),
            height=int(inp["height"]),
            fps=Fraction(int(inp["fps"][0]), int(inp["fps"][1])),
            frames=int(inp["frames"]),
            bg_rgb=(int(inp["bg_rgb"][0]), int(inp["bg_rgb"][1]), int(inp["bg_rgb"][2])),
            sample_rate=int(inp["sample_rate"]),
        ),
        font=B12FontSpec(
            path=str(fnt["path"]),
            sha256=str(fnt["sha256"]),
            scale=int(fnt["scale"]),
            char_spacing=int(fnt["char_spacing"]),
            line_spacing=int(fnt["line_spacing"]),
            normalization=str(fnt["normalization"]),
        ),
        steps=tuple(steps),
        output=B12OutputSpec(
            container=str(out["container"]),
            codec=str(out["codec"]),
            pixel_format=str(out["pixel_format"]),
            audio=bool(out["audio"]),
        ),
        expect=B12ExpectSpec(
            final_frames=int(exp["final_frames"]),
            max_failed_steps=int(exp["max_failed_steps"]),
            max_human_interventions=int(exp["max_human_interventions"]),
            forbid_external_api=bool(exp["forbid_external_api"]),
            max_patch_yuv_delta=float(exp["max_patch_yuv_delta"]),
        ),
        timeout_s=int(data["timeout_s"]),
        required=bool(data["required"]),
        raw=data,
        sha256=plan_sha256(data),
    )


def load_b12_plan_file(plan_path: Path) -> B12ScenarioPlan:
    p = Path(plan_path)
    if not p.is_file():
        raise ContractValidationError([ContractIssue("E_PLAN_MISSING", "$", f"Plan not found: {p}")])
    return validate_b12_plan(json.loads(p.read_text(encoding="utf-8")))


def initial_b12_state(plan: B12ScenarioPlan) -> dict[str, Any]:
    return {
        "trim": {"start_frame": 0, "end_frame": plan.input.frames},
        "subtitles": [],
        "layers": [],
        "audio": {"enabled": False, "voice_gain_db": 0.0, "bgm_gain_db": -6.0},
        "finalized": False,
    }


def apply_b12_action(state: dict[str, Any], action: str, params: dict[str, Any]) -> dict[str, Any]:
    """Deterministically apply a single timeline edit action to a B12 state snapshot."""
    import copy

    st = copy.deepcopy(state)
    if action == "trim":
        st["trim"] = {"start_frame": int(params["start_frame"]), "end_frame": int(params["end_frame"])}
    elif action == "add_subtitle":
        st["subtitles"].append(
            {
                "id": str(params["id"]),
                "text": str(params["text"]),
                "start_frame": int(params["start_frame"]),
                "end_frame": int(params["end_frame"]),
                "x": int(params["x"]),
                "y": int(params["y"]),
                "fg_rgb": list(params["fg_rgb"]),
            }
        )
    elif action == "edit_subtitle":
        sid = str(params["id"])
        for sub in st["subtitles"]:
            if sub["id"] == sid:
                sub["text"] = str(params["text"])
                break
        else:
            raise ValueError(f"Subtitle {sid} not found")
    elif action == "add_layer":
        st["layers"].append(
            {
                "id": str(params["id"]),
                "z_index": int(params["z_index"]),
                "x": int(params["x"]),
                "y": int(params["y"]),
                "width": int(params["width"]),
                "height": int(params["height"]),
                "rgba": list(params["rgba"]),
                "start_frame": int(params["start_frame"]),
                "end_frame": int(params["end_frame"]),
            }
        )
    elif action == "move_layer":
        lid = str(params["id"])
        dx = int(params["dx"])
        dy = int(params["dy"])
        for ly in st["layers"]:
            if ly["id"] == lid:
                ly["x"] = int(ly["x"]) + dx
                ly["y"] = int(ly["y"]) + dy
                break
        else:
            raise ValueError(f"Layer {lid} not found")
    elif action == "configure_audio":
        st["audio"] = {
            "enabled": bool(params["enabled"]),
            "voice_gain_db": float(params["voice_gain_db"]),
            "bgm_gain_db": float(params["bgm_gain_db"]),
        }
    elif action == "add_subtitle_and_finalize":
        st["subtitles"].append(
            {
                "id": str(params["id"]),
                "text": str(params["text"]),
                "start_frame": int(params["start_frame"]),
                "end_frame": int(params["end_frame"]),
                "x": int(params["x"]),
                "y": int(params["y"]),
                "fg_rgb": list(params["fg_rgb"]),
            }
        )
        st["finalized"] = True
    else:
        raise ValueError(f"Unsupported B12 action: {action}")
    return st

"""Contract validation for B06 audio mixing benchmark (gain, channel, sync, clipping)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from veb.contracts.validator import ContractIssue, ContractValidationError, plan_sha256

REPO_ROOT = Path(__file__).resolve().parents[3]
B06_SCHEMA_PATH = REPO_ROOT / "schemas" / "b06_plan.schema.json"


@dataclass(frozen=True)
class B06InputSpec:
    sample_rate: int
    channels: int
    duration_s: float
    voice_freq_hz: float
    voice_amp: float
    bgm_freq_hz: float
    bgm_amp: float
    pulse_times_s: tuple[float, ...]
    pulse_amp: float


@dataclass(frozen=True)
class B06MixOp:
    op: str
    voice_gain_db: float
    bgm_gain_db: float
    normalize: bool


@dataclass(frozen=True)
class B06OutputSpec:
    container: str
    codec: str
    sample_rate: int
    channels: int
    audio: bool
    pixel_format: str


@dataclass(frozen=True)
class B06ExpectSpec:
    gain_tolerance_db: float
    max_sync_offset_samples: int
    max_clipped_samples: int
    min_channel_separation_db: float
    sample_count_tolerance: int


@dataclass(frozen=True)
class B06ScenarioPlan:
    schema_version: str
    scenario_kind: str
    id: str
    layer: str
    fixture_id: str
    project_id: str
    seed: int
    input: B06InputSpec
    mix_op: B06MixOp
    output: B06OutputSpec
    expect: B06ExpectSpec
    timeout_s: int
    required: bool
    raw: dict[str, Any]
    sha256: str

    @property
    def ops(self) -> list[dict[str, Any]]:
        return list(self.raw["ops"])


def validate_b06_plan(
    data: Any,
    *,
    schema_path: Path = B06_SCHEMA_PATH,
    manifests_dir: Path | None = None,
) -> B06ScenarioPlan:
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
    dur = float(inp["duration_s"])
    pulses = tuple(float(t) for t in inp["pulse_times_s"])
    for idx, pt in enumerate(pulses):
        if pt >= dur - 0.1:
            issues.append(ContractIssue("E_PULSE_OUT_OF_RANGE", f"input.pulse_times_s.{idx}", f"Pulse {pt}s >= duration-0.1"))
    if issues:
        raise ContractValidationError(issues)

    op = data["ops"][0]
    out = data["output"]
    exp = data["expect"]
    return B06ScenarioPlan(
        schema_version=str(data["schema_version"]),
        scenario_kind=str(data["scenario_kind"]),
        id=str(data["id"]),
        layer=str(data["layer"]),
        fixture_id=str(data["fixture_id"]),
        project_id=str(data["project_id"]),
        seed=int(data["seed"]),
        input=B06InputSpec(
            sample_rate=int(inp["sample_rate"]),
            channels=int(inp["channels"]),
            duration_s=dur,
            voice_freq_hz=float(inp["voice_freq_hz"]),
            voice_amp=float(inp["voice_amp"]),
            bgm_freq_hz=float(inp["bgm_freq_hz"]),
            bgm_amp=float(inp["bgm_amp"]),
            pulse_times_s=pulses,
            pulse_amp=float(inp["pulse_amp"]),
        ),
        mix_op=B06MixOp(
            op=str(op["op"]),
            voice_gain_db=float(op["voice_gain_db"]),
            bgm_gain_db=float(op["bgm_gain_db"]),
            normalize=bool(op["normalize"]),
        ),
        output=B06OutputSpec(
            container=str(out["container"]),
            codec=str(out["codec"]),
            sample_rate=int(out["sample_rate"]),
            channels=int(out["channels"]),
            audio=bool(out["audio"]),
            pixel_format=str(out["pixel_format"]),
        ),
        expect=B06ExpectSpec(
            gain_tolerance_db=float(exp["gain_tolerance_db"]),
            max_sync_offset_samples=int(exp["max_sync_offset_samples"]),
            max_clipped_samples=int(exp["max_clipped_samples"]),
            min_channel_separation_db=float(exp["min_channel_separation_db"]),
            sample_count_tolerance=int(exp["sample_count_tolerance"]),
        ),
        timeout_s=int(data["timeout_s"]),
        required=bool(data["required"]),
        raw=data,
        sha256=plan_sha256(data),
    )


def load_b06_plan_file(plan_path: Path) -> B06ScenarioPlan:
    p = Path(plan_path)
    if not p.is_file():
        raise ContractValidationError([ContractIssue("E_PLAN_MISSING", "$", f"Plan file not found: {p}")])
    return validate_b06_plan(json.loads(p.read_text(encoding="utf-8")))

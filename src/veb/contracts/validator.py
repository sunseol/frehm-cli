"""T01 Contract validation, canonical serialization, and SHA-256 plan pinning."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any, Sequence

from jsonschema import Draft202012Validator


REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_SCHEMA_PATH = REPO_ROOT / "schemas" / "scenario_plan.schema.json"


@dataclass(frozen=True)
class ContractIssue:
    code: str
    message: str
    path: str = "$"

    def format(self) -> str:
        return f"[{self.code}] {self.path}: {self.message}"


class ContractValidationError(ValueError):
    """Raised when a scenario plan violates JSON Schema, semantic, or asset contracts."""

    def __init__(self, issues: Sequence[ContractIssue]) -> None:
        self.issues: tuple[ContractIssue, ...] = tuple(issues)
        summary = "; ".join(issue.format() for issue in self.issues)
        super().__init__(summary)

    @property
    def codes(self) -> set[str]:
        return {issue.code for issue in self.issues}


@dataclass(frozen=True)
class InputSpec:
    width: int
    height: int
    fps: Fraction
    frames: int
    timing_mode: str = "cfr"
    vfr_pts_ticks: tuple[int, ...] | None = None
    vfr_time_base: Fraction | None = None
    source_end_pts_ticks: int | None = None
    last_frame_duration_ticks: int | None = None


@dataclass(frozen=True)
class TrimOp:
    op: str
    start: int
    end_exclusive: int


@dataclass(frozen=True)
class OutputSpec:
    container: str
    codec: str
    pixel_format: str
    audio: bool
    video_stream_count: int = 1
    allow_attached_pic: bool = False


@dataclass(frozen=True)
class ExpectSpec:
    first_id: int
    last_id: int
    count: int
    pts_origin: int
    pts_time_base: Fraction
    pts_rounding: str
    pts_tolerance_ticks: int
    pixel_error: int
    end_time_tolerance_ticks: int | None = None

    @property
    def effective_end_time_tolerance_ticks(self) -> int:
        return (
            self.end_time_tolerance_ticks
            if self.end_time_tolerance_ticks is not None
            else self.pts_tolerance_ticks
        )


@dataclass(frozen=True)
class ScenarioPlan:
    schema_version: str
    id: str
    layer: str
    fixture_id: str
    input: InputSpec
    ops: tuple[TrimOp, ...]
    output: OutputSpec
    expect: ExpectSpec
    timeout_s: float
    required: bool
    sha256: str

    @property
    def fps(self) -> Fraction:
        return self.input.fps

    @property
    def pts_time_base(self) -> Fraction:
        return self.expect.pts_time_base

    @property
    def trim_op(self) -> TrimOp:
        return self.ops[0]


def canonical_plan_bytes(plan_data: dict[str, Any]) -> bytes:
    """Serialize plan dict deterministically as UTF-8 canonical JSON."""
    serialized = json.dumps(
        plan_data,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return serialized.encode("utf-8")


def plan_sha256(plan_data: dict[str, Any]) -> str:
    """Return SHA-256 hex digest of the canonical UTF-8 JSON plan."""
    return hashlib.sha256(canonical_plan_bytes(plan_data)).hexdigest()


def _load_schema_validator(schema_path: Path = DEFAULT_SCHEMA_PATH) -> Draft202012Validator:
    if not schema_path.is_file():
        raise ContractValidationError(
            [
                ContractIssue(
                    code="E_CONTRACT_SCHEMA_MISSING",
                    message=f"Schema file not found: {schema_path}",
                    path="$",
                )
            ]
        )
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


def _format_json_path(path_elements: Sequence[Any]) -> str:
    if not path_elements:
        return "$"
    parts = ["$"]
    for elem in path_elements:
        if isinstance(elem, int):
            parts.append(f"[{elem}]")
        else:
            parts.append(f".{elem}")
    return "".join(parts)


def _validate_manifest_asset(fixture_id: str, manifests_dir: Path) -> list[ContractIssue]:
    issues: list[ContractIssue] = []
    manifest_path = manifests_dir / f"{fixture_id}.manifest.json"
    if not manifest_path.is_file():
        issues.append(
            ContractIssue(
                code="E_CONTRACT_MISSING_ASSET",
                message=f"Fixture manifest not found: {manifest_path}",
                path="$.fixture_id",
            )
        )
        return issues

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        issues.append(
            ContractIssue(
                code="E_CONTRACT_MISSING_ASSET",
                message=f"Failed to read fixture manifest {manifest_path}: {exc}",
                path="$.fixture_id",
            )
        )
        return issues

    media_path_raw = manifest.get("media_path")
    if not isinstance(media_path_raw, str) or not media_path_raw:
        issues.append(
            ContractIssue(
                code="E_CONTRACT_MISSING_ASSET",
                message=f"Fixture manifest {manifest_path} is missing media_path",
                path="$.fixture_id",
            )
        )
        return issues

    media_path = Path(media_path_raw)
    if not media_path.is_absolute():
        media_path = (manifest_path.parent / media_path).resolve()
    if not media_path.is_file():
        issues.append(
            ContractIssue(
                code="E_CONTRACT_MISSING_ASSET",
                message=f"Fixture media file not found: {media_path}",
                path="$.fixture_id",
            )
        )
    return issues


def validate_plan(
    plan_data: Any,
    *,
    schema_path: Path = DEFAULT_SCHEMA_PATH,
    manifests_dir: Path | None = None,
) -> ScenarioPlan:
    """Validate a plan dict against JSON Schema, semantic invariants, and optional assets."""
    validator = _load_schema_validator(schema_path)
    schema_errors = sorted(validator.iter_errors(plan_data), key=lambda e: list(e.absolute_path))
    if schema_errors:
        issues = [
            ContractIssue(
                code="E_CONTRACT_SCHEMA",
                message=err.message,
                path=_format_json_path(list(err.absolute_path)),
            )
            for err in schema_errors
        ]
        raise ContractValidationError(issues)

    issues: list[ContractIssue] = []
    inp = plan_data["input"]
    width = inp["width"]
    height = inp["height"]
    frames = inp["frames"]
    fps = Fraction(inp["fps"][0], inp["fps"][1])
    timing_mode = inp.get("timing_mode", "cfr")
    vfr_pts_raw = inp.get("vfr_pts_ticks")
    vfr_tb_raw = inp.get("vfr_time_base")
    source_end_pts_raw = inp.get("source_end_pts_ticks")
    last_frame_dur_raw = inp.get("last_frame_duration_ticks")
    vfr_pts_tuple: tuple[int, ...] | None = None
    vfr_tb_frac: Fraction | None = (
        Fraction(vfr_tb_raw[0], vfr_tb_raw[1]) if vfr_tb_raw is not None else None
    )

    if timing_mode == "vfr":
        if vfr_pts_raw is None:
            issues.append(
                ContractIssue(
                    code="E_CONTRACT_VFR_PTS_REQUIRED",
                    message="input.vfr_pts_ticks is required when input.timing_mode == 'vfr'",
                    path="$.input.vfr_pts_ticks",
                )
            )
        else:
            if len(vfr_pts_raw) != frames:
                issues.append(
                    ContractIssue(
                        code="E_CONTRACT_VFR_LENGTH_MISMATCH",
                        message=(
                            f"len(input.vfr_pts_ticks) ({len(vfr_pts_raw)}) != input.frames ({frames})"
                        ),
                        path="$.input.vfr_pts_ticks",
                    )
                )
            for idx in range(1, len(vfr_pts_raw)):
                if vfr_pts_raw[idx] <= vfr_pts_raw[idx - 1]:
                    issues.append(
                        ContractIssue(
                            code="E_CONTRACT_VFR_NON_MONOTONIC",
                            message=(
                                f"vfr_pts_ticks must be strictly increasing: "
                                f"index {idx} ({vfr_pts_raw[idx]}) <= index {idx - 1} ({vfr_pts_raw[idx - 1]})"
                            ),
                            path=f"$.input.vfr_pts_ticks[{idx}]",
                        )
                    )
                    break
            vfr_pts_tuple = tuple(int(x) for x in vfr_pts_raw)

            if source_end_pts_raw is not None and vfr_pts_tuple:
                if int(source_end_pts_raw) <= vfr_pts_tuple[-1]:
                    issues.append(
                        ContractIssue(
                            code="E_CONTRACT_VFR_END_PTS_INVALID",
                            message=(
                                f"input.source_end_pts_ticks ({source_end_pts_raw}) must be strictly "
                                f"greater than last vfr_pts_ticks ({vfr_pts_tuple[-1]})"
                            ),
                            path="$.input.source_end_pts_ticks",
                        )
                    )
            if (
                source_end_pts_raw is not None
                and last_frame_dur_raw is not None
                and vfr_pts_tuple
                and vfr_pts_tuple[-1] + int(last_frame_dur_raw) != int(source_end_pts_raw)
            ):
                issues.append(
                    ContractIssue(
                        code="E_CONTRACT_VFR_END_PTS_CONFLICT",
                        message=(
                            f"vfr_pts_ticks[-1] ({vfr_pts_tuple[-1]}) + last_frame_duration_ticks "
                            f"({last_frame_dur_raw}) != source_end_pts_ticks ({source_end_pts_raw})"
                        ),
                        path="$.input.source_end_pts_ticks",
                    )
                )
    elif (
        vfr_pts_raw is not None
        or vfr_tb_raw is not None
        or source_end_pts_raw is not None
        or last_frame_dur_raw is not None
    ):
        issues.append(
            ContractIssue(
                code="E_CONTRACT_CFR_VFR_CONFLICT",
                message=(
                    "VFR-only fields (vfr_pts_ticks, vfr_time_base, source_end_pts_ticks, "
                    "last_frame_duration_ticks) must not be provided when input.timing_mode == 'cfr'"
                ),
                path="$.input",
            )
        )

    required_id_bytes = 2 if frames <= 65536 else 4
    if (width * height) % required_id_bytes != 0:
        issues.append(
            ContractIssue(
                code="E_CONTRACT_SEMANTIC_FRAME_SIZE",
                message=(
                    f"width*height ({width * height}) must be divisible by {required_id_bytes} "
                    f"for {required_id_bytes}-byte frame IDs (frames={frames})"
                ),
                path="$.input",
            )
        )

    ops_list: list[TrimOp] = []
    for idx, op_raw in enumerate(plan_data["ops"]):
        op_name = op_raw["op"]
        start = op_raw["start"]
        end_exclusive = op_raw["end_exclusive"]
        op_path = f"$.ops[{idx}]"

        if start < 0 or end_exclusive > frames:
            issues.append(
                ContractIssue(
                    code="E_CONTRACT_SEMANTIC_OUT_OF_RANGE",
                    message=(
                        f"Trim range [{start}, {end_exclusive}) exceeds valid frame bounds [0, {frames})"
                    ),
                    path=op_path,
                )
            )
        if start == end_exclusive:
            issues.append(
                ContractIssue(
                    code="E_CONTRACT_SEMANTIC_EMPTY_RANGE",
                    message=f"Trim range [{start}, {end_exclusive}) is empty (start == end_exclusive)",
                    path=op_path,
                )
            )
        elif start > end_exclusive:
            issues.append(
                ContractIssue(
                    code="E_CONTRACT_SEMANTIC_REVERSED_RANGE",
                    message=f"Trim range [{start}, {end_exclusive}) is reversed (start > end_exclusive)",
                    path=op_path,
                )
            )

        ops_list.append(TrimOp(op=op_name, start=start, end_exclusive=end_exclusive))

    exp = plan_data["expect"]
    if len(ops_list) == 1 and not any(
        i.code
        in {
            "E_CONTRACT_SEMANTIC_OUT_OF_RANGE",
            "E_CONTRACT_SEMANTIC_EMPTY_RANGE",
            "E_CONTRACT_SEMANTIC_REVERSED_RANGE",
        }
        for i in issues
    ):
        trim = ops_list[0]
        expected_count = trim.end_exclusive - trim.start
        expected_first = trim.start
        expected_last = trim.end_exclusive - 1
        if exp["count"] != expected_count:
            issues.append(
                ContractIssue(
                    code="E_CONTRACT_SEMANTIC_EXPECT_MISMATCH",
                    message=(
                        f"expect.count ({exp['count']}) != end_exclusive - start ({expected_count})"
                    ),
                    path="$.expect.count",
                )
            )
        if exp["first_id"] != expected_first:
            issues.append(
                ContractIssue(
                    code="E_CONTRACT_SEMANTIC_EXPECT_MISMATCH",
                    message=f"expect.first_id ({exp['first_id']}) != trim.start ({expected_first})",
                    path="$.expect.first_id",
                )
            )
        if exp["last_id"] != expected_last:
            issues.append(
                ContractIssue(
                    code="E_CONTRACT_SEMANTIC_EXPECT_MISMATCH",
                    message=(
                        f"expect.last_id ({exp['last_id']}) != trim.end_exclusive - 1 ({expected_last})"
                    ),
                    path="$.expect.last_id",
                )
            )

    if manifests_dir is not None:
        issues.extend(_validate_manifest_asset(plan_data["fixture_id"], manifests_dir))

    if issues:
        raise ContractValidationError(issues)

    out = plan_data["output"]
    return ScenarioPlan(
        schema_version=plan_data["schema_version"],
        id=plan_data["id"],
        layer=plan_data["layer"],
        fixture_id=plan_data["fixture_id"],
        input=InputSpec(
            width=width,
            height=height,
            fps=fps,
            frames=frames,
            timing_mode=timing_mode,
            vfr_pts_ticks=vfr_pts_tuple,
            vfr_time_base=vfr_tb_frac,
            source_end_pts_ticks=(
                int(source_end_pts_raw) if source_end_pts_raw is not None else None
            ),
            last_frame_duration_ticks=(
                int(last_frame_dur_raw) if last_frame_dur_raw is not None else None
            ),
        ),
        ops=tuple(ops_list),
        output=OutputSpec(
            container=out["container"],
            codec=out["codec"],
            pixel_format=out["pixel_format"],
            audio=out["audio"],
            video_stream_count=int(out.get("video_stream_count", 1)),
            allow_attached_pic=bool(out.get("allow_attached_pic", False)),
        ),
        expect=ExpectSpec(
            first_id=exp["first_id"],
            last_id=exp["last_id"],
            count=exp["count"],
            pts_origin=exp["pts_origin"],
            pts_time_base=Fraction(exp["pts_time_base"][0], exp["pts_time_base"][1]),
            pts_rounding=exp["pts_rounding"],
            pts_tolerance_ticks=exp["pts_tolerance_ticks"],
            pixel_error=exp["pixel_error"],
            end_time_tolerance_ticks=(
                int(exp["end_time_tolerance_ticks"])
                if exp.get("end_time_tolerance_ticks") is not None
                else None
            ),
        ),
        timeout_s=float(plan_data["timeout_s"]),
        required=bool(plan_data["required"]),
        sha256=plan_sha256(plan_data),
    )


def validate_plan_file(
    path: Path,
    *,
    schema_path: Path = DEFAULT_SCHEMA_PATH,
    manifests_dir: Path | None = None,
) -> ScenarioPlan:
    """Load and validate a JSON scenario plan file."""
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
    return validate_plan(data, schema_path=schema_path, manifests_dir=manifests_dir)


def validate_plan_collection(
    plans_data: Sequence[dict[str, Any]],
    *,
    schema_path: Path = DEFAULT_SCHEMA_PATH,
    manifests_dir: Path | None = None,
) -> list[ScenarioPlan]:
    """Validate a collection of plans and reject duplicate scenario IDs."""
    validated: list[ScenarioPlan] = []
    seen_ids: dict[str, int] = {}
    issues: list[ContractIssue] = []

    for idx, raw in enumerate(plans_data):
        try:
            plan = validate_plan(raw, schema_path=schema_path, manifests_dir=manifests_dir)
        except ContractValidationError as exc:
            for issue in exc.issues:
                issues.append(
                    ContractIssue(
                        code=issue.code,
                        message=issue.message,
                        path=f"$[{idx}]{issue.path.lstrip('$')}",
                    )
                )
            continue

        if plan.id in seen_ids:
            issues.append(
                ContractIssue(
                    code="E_CONTRACT_DUPLICATE_ID",
                    message=f"Duplicate scenario id '{plan.id}' (first seen at index {seen_ids[plan.id]})",
                    path=f"$[{idx}].id",
                )
            )
        else:
            seen_ids[plan.id] = idx
            validated.append(plan)

    if issues:
        raise ContractValidationError(issues)
    return validated

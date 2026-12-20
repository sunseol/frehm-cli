"""B03 multi-clip concatenation contract validation, strict input compatibility (J11), and SHA-256 pinning."""

from __future__ import annotations

import json
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from veb.contracts.validator import ContractIssue, ContractValidationError, plan_sha256

REPO_ROOT = Path(__file__).resolve().parents[3]
B03_SCHEMA_PATH = REPO_ROOT / "schemas" / "b03_plan.schema.json"
DEFAULT_VFR_CYCLE_MS = (20, 50, 33, 67)


@dataclass(frozen=True)
class B03ClipSpec:
    clip_id: int
    frames: int
    width: int
    height: int
    pixel_format: str
    filename: str
    sample_rate: int | None = None
    vfr_durations_ticks: tuple[int, ...] = ()
    vfr_phase: int = 0


@dataclass(frozen=True)
class B03AudioSpec:
    codec: str
    sample_rate: int
    channels: int
    samples_per_frame: int
    pulse_samples: int
    pulse_step_amplitude: int


@dataclass(frozen=True)
class B03ConcatOp:
    op: str
    order: tuple[int, ...]


@dataclass(frozen=True)
class B03OutputSpec:
    container: str
    codec: str
    pixel_format: str
    audio: bool
    audio_codec: str | None = None
    video_stream_count: int = 1
    allow_attached_pic: bool = False


@dataclass(frozen=True)
class B03ExpectSpec:
    total_frames: int
    pts_origin: int
    pts_time_base: Fraction
    pts_rounding: str
    pts_tolerance_ticks: int
    end_time_tolerance_ticks: int
    pixel_error: int
    total_audio_samples: int | None = None
    audio_pcm_tolerance: int = 0
    audio_pts_tolerance_ticks: int = 1


@dataclass(frozen=True)
class B03ScenarioPlan:
    schema_version: str
    scenario_kind: str
    id: str
    layer: str
    fixture_id: str
    project_id: str
    seed: int
    timing_mode: str  # "cfr" or "vfr"
    strict_input_compatibility: bool
    width: int
    height: int
    fps: Fraction
    pixel_format: str
    audio_spec: B03AudioSpec | None
    clips: tuple[B03ClipSpec, ...]
    ops: tuple[B03ConcatOp, ...]
    output: B03OutputSpec
    expect: B03ExpectSpec
    timeout_s: float
    required: bool
    sha256: str
    raw: dict[str, Any]

    @property
    def concat_op(self) -> B03ConcatOp:
        return self.ops[0]

    def clip_by_id(self, clip_id: int) -> B03ClipSpec:
        for c in self.clips:
            if c.clip_id == clip_id:
                return c
        raise KeyError(f"Unknown clip_id={clip_id}")


def build_vfr_cycle_durations(frames: int, *, phase: int = 0, cycle: tuple[int, ...] = DEFAULT_VFR_CYCLE_MS) -> tuple[int, ...]:
    n = len(cycle)
    return tuple(int(cycle[(phase + i) % n]) for i in range(frames))


def validate_b03_plan(
    plan_data: Any,
    *,
    schema_path: Path = B03_SCHEMA_PATH,
    manifests_dir: Path | None = None,
) -> B03ScenarioPlan:
    """Validate a B03 concat plan against schema, clip/order integrity, and strict compatibility (J11)."""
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
    iv = plan_data.get("input_video") or {"width": 64, "height": 64, "fps": [30, 1], "pixel_format": "gray"}
    base_w = int(iv["width"])
    base_h = int(iv["height"])
    base_fps = Fraction(int(iv["fps"][0]), int(iv["fps"][1]))
    base_pix = str(iv["pixel_format"])
    strict_compat = bool(plan_data.get("strict_input_compatibility", True))
    timing_mode = str(plan_data["timing_mode"])

    if (base_w * base_h) % 4 != 0:
        issues.append(
            ContractIssue(
                code="E_CONTRACT_SEMANTIC_FRAME_SIZE",
                message=f"width*height ({base_w * base_h}) must be divisible by 4 for (clip_id, local_index) pattern",
                path="$.input_video",
            )
        )

    out_raw = plan_data["output"]
    audio_enabled = bool(out_raw["audio"])
    audio_raw = plan_data.get("audio_spec")
    audio_spec: B03AudioSpec | None = None
    if audio_enabled:
        if not audio_raw:
            issues.append(
                ContractIssue(
                    code="E_CONTRACT_B03_AUDIO_SPEC_REQUIRED",
                    message="audio_spec is required when output.audio is true",
                    path="$.audio_spec",
                )
            )
        else:
            audio_spec = B03AudioSpec(
                codec=str(audio_raw["codec"]),
                sample_rate=int(audio_raw["sample_rate"]),
                channels=int(audio_raw["channels"]),
                samples_per_frame=int(audio_raw["samples_per_frame"]),
                pulse_samples=int(audio_raw["pulse_samples"]),
                pulse_step_amplitude=int(audio_raw["pulse_step_amplitude"]),
            )
    elif audio_raw is not None:
        issues.append(
            ContractIssue(
                code="E_CONTRACT_B03_AUDIO_CONFLICT",
                message="audio_spec must not be set when output.audio is false",
                path="$.audio_spec",
            )
        )

    seen_ids: set[int] = set()
    clip_specs: list[B03ClipSpec] = []
    for idx, c_raw in enumerate(plan_data["clips"]):
        cid = int(c_raw["clip_id"])
        if cid in seen_ids:
            issues.append(
                ContractIssue(
                    code="E_CONTRACT_DUPLICATE_CLIP_ID",
                    message=f"Duplicate clip_id {cid} in clips",
                    path=f"$.clips[{idx}].clip_id",
                )
            )
        seen_ids.add(cid)

        cw = int(c_raw.get("width", base_w))
        ch = int(c_raw.get("height", base_h))
        cpix = str(c_raw.get("pixel_format", base_pix))
        csr = int(c_raw["sample_rate"]) if c_raw.get("sample_rate") is not None else (audio_spec.sample_rate if audio_spec else None)
        cframes = int(c_raw["frames"])

        # J11: strict profile rejects mismatched clip dimensions/pix_fmt/sample_rate BEFORE execution
        if strict_compat:
            if cw != base_w or ch != base_h:
                issues.append(
                    ContractIssue(
                        code="E_B03_INPUT_INCOMPATIBLE",
                        message=f"Clip {cid} resolution {cw}x{ch} != base {base_w}x{base_h} under strict profile",
                        path=f"$.clips[{idx}]",
                    )
                )
            if cpix != base_pix:
                issues.append(
                    ContractIssue(
                        code="E_B03_INPUT_INCOMPATIBLE",
                        message=f"Clip {cid} pixel_format '{cpix}' != base '{base_pix}' under strict profile",
                        path=f"$.clips[{idx}]",
                    )
                )
            if audio_spec is not None and csr is not None and csr != audio_spec.sample_rate:
                issues.append(
                    ContractIssue(
                        code="E_B03_INPUT_INCOMPATIBLE",
                        message=f"Clip {cid} sample_rate {csr} != {audio_spec.sample_rate} under strict profile",
                        path=f"$.clips[{idx}]",
                    )
                )

        vfr_durs: tuple[int, ...] = ()
        vfr_phase = int(c_raw.get("vfr_phase", cid % len(DEFAULT_VFR_CYCLE_MS)))
        if timing_mode == "vfr":
            raw_durs = c_raw.get("vfr_durations_ticks")
            if raw_durs is not None:
                if len(raw_durs) != cframes:
                    issues.append(
                        ContractIssue(
                            code="E_CONTRACT_VFR_LENGTH_MISMATCH",
                            message=f"Clip {cid} vfr_durations_ticks length ({len(raw_durs)}) != frames ({cframes})",
                            path=f"$.clips[{idx}].vfr_durations_ticks",
                        )
                    )
                vfr_durs = tuple(int(x) for x in raw_durs)
            else:
                vfr_durs = build_vfr_cycle_durations(cframes, phase=vfr_phase)

        fname = str(c_raw.get("filename") or f"clip_{cid:02d}.mkv")
        clip_specs.append(
            B03ClipSpec(
                clip_id=cid,
                frames=cframes,
                width=cw,
                height=ch,
                pixel_format=cpix,
                filename=fname,
                sample_rate=csr,
                vfr_durations_ticks=vfr_durs,
                vfr_phase=vfr_phase,
            )
        )

    clip_map = {c.clip_id: c for c in clip_specs}
    order_raw = [int(x) for x in plan_data["ops"][0]["order"]]
    for o_idx, cid in enumerate(order_raw):
        if cid not in clip_map:
            issues.append(
                ContractIssue(
                    code="E_CONTRACT_B03_UNKNOWN_CLIP_ID",
                    message=f"ops[0].order[{o_idx}] references unknown clip_id {cid}",
                    path=f"$.ops[0].order[{o_idx}]",
                )
            )

    exp_raw = plan_data["expect"]
    if not any(i.code == "E_CONTRACT_B03_UNKNOWN_CLIP_ID" for i in issues):
        expected_total = sum(clip_map[cid].frames for cid in order_raw)
        if int(exp_raw["total_frames"]) != expected_total:
            issues.append(
                ContractIssue(
                    code="E_CONTRACT_SEMANTIC_EXPECT_MISMATCH",
                    message=f"expect.total_frames ({exp_raw['total_frames']}) != sum(order clip frames) ({expected_total})",
                    path="$.expect.total_frames",
                )
            )
        if audio_spec is not None:
            exp_samples = expected_total * audio_spec.samples_per_frame
            if exp_raw.get("total_audio_samples") is not None and int(exp_raw["total_audio_samples"]) != exp_samples:
                issues.append(
                    ContractIssue(
                        code="E_CONTRACT_SEMANTIC_EXPECT_MISMATCH",
                        message=f"expect.total_audio_samples ({exp_raw['total_audio_samples']}) != {exp_samples}",
                        path="$.expect.total_audio_samples",
                    )
                )

    if manifests_dir is not None:
        mpath = Path(manifests_dir) / f"{plan_data['fixture_id']}.manifest.json"
        if not mpath.is_file():
            issues.append(
                ContractIssue(
                    code="E_CONTRACT_MISSING_ASSET",
                    message=f"B03 bundle manifest not found: {mpath}",
                    path="$.fixture_id",
                )
            )

    if issues:
        raise ContractValidationError(issues)

    return B03ScenarioPlan(
        schema_version=plan_data["schema_version"],
        scenario_kind=plan_data["scenario_kind"],
        id=plan_data["id"],
        layer=plan_data["layer"],
        fixture_id=plan_data["fixture_id"],
        project_id=plan_data["project_id"],
        seed=int(plan_data["seed"]),
        timing_mode=timing_mode,
        strict_input_compatibility=strict_compat,
        width=base_w,
        height=base_h,
        fps=base_fps,
        pixel_format=base_pix,
        audio_spec=audio_spec,
        clips=tuple(clip_specs),
        ops=(B03ConcatOp(op="concat", order=tuple(order_raw)),),
        output=B03OutputSpec(
            container=str(out_raw["container"]),
            codec=str(out_raw["codec"]),
            pixel_format=str(out_raw["pixel_format"]),
            audio=audio_enabled,
            audio_codec=str(out_raw["audio_codec"]) if out_raw.get("audio_codec") else (audio_spec.codec if audio_spec else None),
            video_stream_count=int(out_raw.get("video_stream_count", 1)),
            allow_attached_pic=bool(out_raw.get("allow_attached_pic", False)),
        ),
        expect=B03ExpectSpec(
            total_frames=int(exp_raw["total_frames"]),
            pts_origin=int(exp_raw["pts_origin"]),
            pts_time_base=Fraction(int(exp_raw["pts_time_base"][0]), int(exp_raw["pts_time_base"][1])),
            pts_rounding=str(exp_raw["pts_rounding"]),
            pts_tolerance_ticks=int(exp_raw["pts_tolerance_ticks"]),
            end_time_tolerance_ticks=int(exp_raw["end_time_tolerance_ticks"]),
            pixel_error=int(exp_raw["pixel_error"]),
            total_audio_samples=(
                int(exp_raw["total_audio_samples"])
                if exp_raw.get("total_audio_samples") is not None
                else (int(exp_raw["total_frames"]) * audio_spec.samples_per_frame if audio_spec else None)
            ),
            audio_pcm_tolerance=int(exp_raw.get("audio_pcm_tolerance", 0)),
            audio_pts_tolerance_ticks=int(exp_raw.get("audio_pts_tolerance_ticks", 1)),
        ),
        timeout_s=float(plan_data["timeout_s"]),
        required=bool(plan_data["required"]),
        sha256=plan_sha256(plan_data),
        raw=json.loads(json.dumps(plan_data)),
    )


def validate_b03_plan_file(
    path: Path,
    *,
    schema_path: Path = B03_SCHEMA_PATH,
    manifests_dir: Path | None = None,
) -> B03ScenarioPlan:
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
    return validate_b03_plan(data, schema_path=schema_path, manifests_dir=manifests_dir)

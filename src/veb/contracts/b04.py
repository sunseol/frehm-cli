"""B04 Korean subtitle rendering scenario contract parser and semantic validator."""

from __future__ import annotations

import json
import unicodedata
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from veb.contracts.validator import ContractIssue, ContractValidationError, plan_sha256
from veb.fixtures.b04_font import FontVerificationError, load_b04_font, render_subtitle_layout

SCHEMA_PATH = Path(__file__).resolve().parents[3] / "schemas" / "b04_plan.schema.json"
REPO_ROOT = Path(__file__).resolve().parents[3]


@dataclass(frozen=True)
class B04InputSpec:
    width: int
    height: int
    fps: Fraction
    frames: int
    pixel_format: str
    color_primaries: str
    color_trc: str
    colorspace: str
    color_range: str
    sar: str
    audio: bool


@dataclass(frozen=True)
class B04FontSpec:
    path: str
    sha256: str
    family: str
    scale: int
    char_spacing: int
    line_spacing: int
    normalization: str


@dataclass(frozen=True)
class B04SubtitleEvent:
    id: str
    text: str
    text_nfc: str
    start_frame: int
    end_frame: int
    x: int
    y: int
    fg_rgb: tuple[int, int, int]


@dataclass(frozen=True)
class B04RenderOp:
    op: str
    encoder: str
    preset: str
    crf: int
    gop: int
    bframes: int
    threads: int
    events: tuple[B04SubtitleEvent, ...]


@dataclass(frozen=True)
class B04OutputSpec:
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
class B04ExpectSpec:
    count: int
    subtitle_count: int
    pts_origin: int
    pts_rounding: str
    pts_tolerance_ticks: int
    end_time_tolerance_ticks: int
    timing_tolerance_frames: int
    position_tolerance_px: int
    min_char_iou: float
    min_font_iou: float


@dataclass(frozen=True)
class B04ScenarioPlan:
    schema_version: str
    scenario_kind: str
    id: str
    layer: str
    fixture_id: str
    project_id: str
    seed: int
    input: B04InputSpec
    font: B04FontSpec
    render_op: B04RenderOp
    output: B04OutputSpec
    expect: B04ExpectSpec
    timeout_s: float
    required: bool
    sha256: str
    raw: dict[str, Any]

    @property
    def ops(self) -> tuple[B04RenderOp, ...]:
        return (self.render_op,)


def resolve_b04_font_path(font_path_str: str, *, base_dir: Path | None = None) -> Path:
    p = Path(font_path_str)
    if p.is_absolute():
        return p
    if base_dir is not None:
        cand = (base_dir / p).resolve()
        if cand.is_file():
            return cand
    return (REPO_ROOT / p).resolve()


def _load_schema() -> dict[str, Any]:
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


def validate_b04_plan(
    raw: dict[str, Any],
    *,
    base_dir: Path | None = None,
    manifests_dir: Path | None = None,
    verify_font: bool = True,
) -> B04ScenarioPlan:
    validator = Draft202012Validator(_load_schema())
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
        issues.append(ContractIssue("E_CONTRACT_ODD_DIMS", "$.input", f"Dimensions must be even for yuv420p, got {w}x{h}"))

    exp = raw["expect"]
    if int(exp["count"]) != frames:
        issues.append(
            ContractIssue("E_CONTRACT_COUNT_MISMATCH", "$.expect.count", f"expect.count={exp['count']} != input.frames={frames}")
        )

    f_raw = raw["font"]
    font_spec = B04FontSpec(
        path=str(f_raw["path"]),
        sha256=str(f_raw["sha256"]).lower(),
        family=str(f_raw["family"]),
        scale=int(f_raw["scale"]),
        char_spacing=int(f_raw["char_spacing"]),
        line_spacing=int(f_raw["line_spacing"]),
        normalization=str(f_raw["normalization"]),
    )

    loaded_font = None
    if verify_font:
        fpath = resolve_b04_font_path(font_spec.path, base_dir=base_dir)
        try:
            loaded_font = load_b04_font(fpath, expected_sha256=font_spec.sha256)
        except FontVerificationError as exc:
            issues.append(ContractIssue(exc.code, "$.font", exc.message))

    op_raw = raw["ops"][0]
    ev_raws = op_raw["events"]
    if int(exp["subtitle_count"]) != len(ev_raws):
        issues.append(
            ContractIssue(
                "E_CONTRACT_SUBTITLE_COUNT_MISMATCH",
                "$.expect.subtitle_count",
                f"expect.subtitle_count={exp['subtitle_count']} != len(ops[0].events)={len(ev_raws)}",
            )
        )

    seen_ids: set[str] = set()
    parsed_events: list[B04SubtitleEvent] = []
    for idx, er in enumerate(ev_raws):
        eid = str(er["id"])
        if eid in seen_ids:
            issues.append(ContractIssue("E_CONTRACT_DUPLICATE_EVENT_ID", f"$.ops[0].events[{idx}].id", f"Duplicate event id '{eid}'"))
        seen_ids.add(eid)
        txt = str(er["text"])
        if not txt.strip():
            issues.append(ContractIssue("E_CONTRACT_EMPTY_TEXT", f"$.ops[0].events[{idx}].text", "Subtitle text cannot be whitespace-only"))
        s_f = int(er["start_frame"])
        e_f = int(er["end_frame"])
        if s_f >= e_f:
            issues.append(ContractIssue("E_CONTRACT_INVALID_RANGE", f"$.ops[0].events[{idx}]", f"start_frame ({s_f}) must be < end_frame ({e_f})"))
        if e_f > frames:
            issues.append(ContractIssue("E_CONTRACT_RANGE_EXCEEDS_INPUT", f"$.ops[0].events[{idx}].end_frame", f"end_frame ({e_f}) exceeds input.frames ({frames})"))
        ex, ey = int(er["x"]), int(er["y"])
        if ex >= w or ey >= h:
            issues.append(ContractIssue("E_CONTRACT_OUT_OF_BOUNDS", f"$.ops[0].events[{idx}]", f"Origin ({ex},{ey}) outside {w}x{h}"))

        txt_nfc = unicodedata.normalize(font_spec.normalization, txt)
        if loaded_font is not None and ex < w and ey < h and txt.strip():
            layout = render_subtitle_layout(
                txt_nfc,
                loaded_font,
                origin_x=ex,
                origin_y=ey,
                scale=font_spec.scale,
                char_spacing=font_spec.char_spacing,
                line_spacing=font_spec.line_spacing,
                normalization=font_spec.normalization,
            )
            if ex + layout.width > w or ey + layout.height > h:
                issues.append(
                    ContractIssue(
                        "E_CONTRACT_SUBTITLE_CLIPPED",
                        f"$.ops[0].events[{idx}]",
                        f"Subtitle '{eid}' bbox ({ex},{ey},{layout.width}x{layout.height}) exceeds canvas {w}x{h}",
                    )
                )

        parsed_events.append(
            B04SubtitleEvent(
                id=eid,
                text=txt,
                text_nfc=txt_nfc,
                start_frame=s_f,
                end_frame=e_f,
                x=ex,
                y=ey,
                fg_rgb=(int(er["fg_rgb"][0]), int(er["fg_rgb"][1]), int(er["fg_rgb"][2])),
            )
        )

    out_raw = raw["output"]
    if (out_raw["container"] == "mp4" and out_raw["codec"] != "h264") or (
        out_raw["container"] == "mkv" and out_raw["codec"] not in ("h264", "ffv1")
    ):
        issues.append(
            ContractIssue("E_CONTRACT_CODEC_CONTAINER", "$.output", f"Unsupported container/codec pair: {out_raw['container']}/{out_raw['codec']}")
        )

    if issues:
        raise ContractValidationError(issues)

    return B04ScenarioPlan(
        schema_version=str(raw["schema_version"]),
        scenario_kind="b04",
        id=str(raw["id"]),
        layer=str(raw["layer"]),
        fixture_id=str(raw["fixture_id"]),
        project_id=str(raw["project_id"]),
        seed=int(raw["seed"]),
        input=B04InputSpec(
            width=w,
            height=h,
            fps=Fraction(int(inp["fps"][0]), int(inp["fps"][1])),
            frames=frames,
            pixel_format=str(inp["pixel_format"]),
            color_primaries=str(inp["color_primaries"]),
            color_trc=str(inp["color_trc"]),
            colorspace=str(inp["colorspace"]),
            color_range=str(inp["color_range"]),
            sar=str(inp["sar"]),
            audio=bool(inp["audio"]),
        ),
        font=font_spec,
        render_op=B04RenderOp(
            op=str(op_raw["op"]),
            encoder=str(op_raw["encoder"]),
            preset=str(op_raw["preset"]),
            crf=int(op_raw["crf"]),
            gop=int(op_raw["gop"]),
            bframes=int(op_raw["bframes"]),
            threads=int(op_raw["threads"]),
            events=tuple(parsed_events),
        ),
        output=B04OutputSpec(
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
        expect=B04ExpectSpec(
            count=int(exp["count"]),
            subtitle_count=int(exp["subtitle_count"]),
            pts_origin=int(exp["pts_origin"]),
            pts_rounding=str(exp["pts_rounding"]),
            pts_tolerance_ticks=int(exp["pts_tolerance_ticks"]),
            end_time_tolerance_ticks=int(exp["end_time_tolerance_ticks"]),
            timing_tolerance_frames=int(exp["timing_tolerance_frames"]),
            position_tolerance_px=int(exp["position_tolerance_px"]),
            min_char_iou=float(exp["min_char_iou"]),
            min_font_iou=float(exp["min_font_iou"]),
        ),
        timeout_s=float(raw["timeout_s"]),
        required=bool(raw["required"]),
        sha256=plan_sha256(raw),
        raw=raw,
    )


def validate_b04_plan_file(plan_path: Path, *, verify_font: bool = True) -> B04ScenarioPlan:
    p = Path(plan_path)
    if not p.is_file():
        raise ContractValidationError([ContractIssue("E_PLAN_NOT_FOUND", "$", f"Plan file not found: {p}")])
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ContractValidationError([ContractIssue("E_PLAN_JSON_INVALID", "$", f"Invalid JSON: {exc}")]) from exc
    return validate_b04_plan(raw, base_dir=p.parent.parent, verify_font=verify_font)

"""B04 Korean subtitle scenario registration, PNG overlay sequence builder, and FFmpeg overlay command."""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path
from typing import Any

from veb.adapters.base import CommandSpec, PreparedJob
from veb.adapters.ffmpeg import register_ffmpeg_builder
from veb.contracts.b04 import B04ScenarioPlan, resolve_b04_font_path, validate_b04_plan
from veb.fixtures.b04 import build_b04_fixture
from veb.fixtures.b04_font import (
    LoadedB04Font,
    load_b04_font,
    render_overlay_frame_rgba,
    render_subtitle_layout,
    write_rgba_png,
)
from veb.fixtures.frame_id import verify_fixture_manifest
from veb.metrics import MetricRecord
from veb.scenarios.registry import (
    ScenarioHandler,
    ScenarioValidationOutcome,
    VerifiedInputs,
    register_scenario,
)
from veb.validators.b04 import validate_b04_output


def materialize_b04_overlay_sequence(
    plan: B04ScenarioPlan,
    overlay_dir: Path,
    *,
    font_override: LoadedB04Font | None = None,
    events_override: list[dict[str, Any]] | None = None,
) -> tuple[Path, int]:
    """Rasterize unique subtitle PNGs and link exact per-frame sequence (O(unique_states) disk, 0 drift).

    Returns (pattern_path, raster_ns).
    """
    t0 = time.perf_counter_ns()
    ov_dir = Path(overlay_dir)
    ov_dir.mkdir(parents=True, exist_ok=True)

    font = font_override
    if font is None:
        fpath = resolve_b04_font_path(plan.font.path)
        font = load_b04_font(fpath, expected_sha256=plan.font.sha256)

    w, h = plan.input.width, plan.input.height
    frames = plan.input.frames

    # Build normalized event list (supports mutation overrides cleanly)
    ev_list: list[tuple[str, str, int, int, int, int, tuple[int, int, int]]] = []
    if events_override is not None:
        for e in events_override:
            ev_list.append(
                (
                    str(e["id"]),
                    str(e["text"]),
                    int(e["start_frame"]),
                    int(e["end_frame"]),
                    int(e["x"]),
                    int(e["y"]),
                    (int(e["fg_rgb"][0]), int(e["fg_rgb"][1]), int(e["fg_rgb"][2])),
                )
            )
    else:
        for ev in plan.render_op.events:
            ev_list.append((ev.id, ev.text_nfc, ev.start_frame, ev.end_frame, ev.x, ev.y, ev.fg_rgb))

    # Map each frame index to the tuple of active event indices
    frame_active: list[list[int]] = [[] for _ in range(frames)]
    for idx, (_, _, sf, ef, _, _, _) in enumerate(ev_list):
        for f in range(max(0, sf), min(frames, ef)):
            frame_active[f].append(idx)

    # Rasterize each unique active-event combination once as a compact PNG
    png_cache: dict[tuple[int, ...], Path] = {}
    unique_dir = ov_dir / "_unique"
    unique_dir.mkdir(parents=True, exist_ok=True)
    seq_dir = ov_dir / "_seq"
    seq_dir.mkdir(parents=True, exist_ok=True)

    blank_png = unique_dir / "state_blank.png"
    write_rgba_png(blank_png, w, h, bytes(w * h * 4))
    png_cache[()] = blank_png

    # Pre-render layouts per event once
    event_layouts = []
    for _, txt, _, _, ex, ey, fg in ev_list:
        lay = render_subtitle_layout(
            txt,
            font,
            origin_x=ex,
            origin_y=ey,
            scale=plan.font.scale,
            char_spacing=plan.font.char_spacing,
            line_spacing=plan.font.line_spacing,
            normalization=plan.font.normalization,
        )
        event_layouts.append((lay, fg))

    for f_idx in range(frames):
        key = tuple(frame_active[f_idx])
        target_png = png_cache.get(key)
        if target_png is None:
            rgba = render_overlay_frame_rgba(
                width=w, height=h, layouts=[event_layouts[i] for i in key]
            )
            state_name = "state_" + "_".join(str(i) for i in key) + ".png"
            target_png = unique_dir / state_name
            write_rgba_png(target_png, w, h, rgba)
            png_cache[key] = target_png

        link_path = seq_dir / f"frame_{f_idx:05d}.png"
        if link_path.exists() or link_path.is_symlink():
            link_path.unlink()
        os.symlink(target_png.resolve(), link_path)

    raster_ns = time.perf_counter_ns() - t0
    return seq_dir / "frame_%05d.png", raster_ns


def build_b04_ffmpeg_argv(
    ffmpeg_path: str,
    plan: B04ScenarioPlan,
    *,
    bg_input_path: Path,
    overlay_pattern: Path,
    output_path: Path,
) -> tuple[str, ...]:
    """Build cross-platform FFmpeg overlay command (works identically on macOS 8.1.2 & Linux 7.1.6)."""
    op = plan.render_op
    fps = plan.input.fps
    tb_den = fps.numerator * 512
    pts_step = 512 * fps.denominator
    argv = [
        ffmpeg_path, "-nostdin", "-v", "error", "-n",
        "-i", str(bg_input_path),
        "-framerate", f"{fps.numerator}/{fps.denominator}",
        "-start_number", "0",
        "-i", str(overlay_pattern),
        "-filter_complex", (
            f"[0:v]settb=1/{tb_den},setpts=N*{pts_step}[bg];"
            f"[1:v]settb=1/{tb_den},setpts=N*{pts_step}[ov];"
            f"[bg][ov]overlay=0:0:eof_action=endall,setsar=1:1[vout]"
        ),
        "-map", "[vout]",
        "-an",
        "-c:v", op.encoder,
    ]
    if op.encoder == "libx264":
        argv.extend([
            "-preset", op.preset,
            "-crf", str(op.crf),
            "-g", str(op.gop),
            "-bf", str(op.bframes),
            "-threads:v", str(op.threads),
        ])
    else:
        argv.extend(["-level", "3", "-g", "1"])
    argv.extend([
        "-r", f"{fps.numerator}/{fps.denominator}",
        "-pix_fmt", plan.output.pixel_format,
        "-color_primaries", plan.output.color_primaries,
        "-color_trc", plan.output.color_trc,
        "-colorspace", plan.output.colorspace,
        "-color_range", plan.output.color_range,
        "-fps_mode", "cfr",
        "-video_track_timescale", str(tb_den),
        str(output_path),
    ])
    return tuple(argv)


def _ffmpeg_builder_b04(ffmpeg_path: str, job: PreparedJob) -> CommandSpec:
    plan: B04ScenarioPlan = job.plan
    overlay_pattern, raster_ns = materialize_b04_overlay_sequence(plan, job.workdir / "overlay_assets")
    job.notes["subtitle_raster_ns"] = raster_ns
    argv = build_b04_ffmpeg_argv(
        ffmpeg_path,
        plan,
        bg_input_path=job.input_path,
        overlay_pattern=overlay_pattern,
        output_path=job.output_path,
    )
    return CommandSpec(argv=argv, expected_output_path=job.output_path, cwd=job.workdir)


def _b04_verify_inputs(plan: B04ScenarioPlan, *, manifests_dir: Path) -> VerifiedInputs:
    manifest_path = Path(manifests_dir) / f"{plan.fixture_id}.manifest.json"
    manifest = verify_fixture_manifest(manifest_path)
    src_media = Path(manifest["media_path"])
    if not src_media.is_absolute():
        src_media = (manifest_path.parent / src_media).resolve()
    sha = str(manifest["sha256"])
    return VerifiedInputs(
        input_paths=(src_media,),
        input_sha256=sha,
        project_id=str(manifest.get("project_id", plan.project_id)),
        manifest=manifest,
        per_input_hashes=({"fixture_id": plan.fixture_id, "sha256": sha, "path": str(src_media)},),
    )


def _b04_validate_source(plan: B04ScenarioPlan, manifest: dict[str, Any]) -> Any:
    from types import SimpleNamespace

    frames = int(manifest.get("verified_frames", plan.input.frames))
    return SimpleNamespace(
        passed=True,
        observed_frame_count=frames,
        to_dict=lambda: {
            "passed": True,
            "frames": frames,
            "decoded_pixels_sha256": manifest.get("decoded_pixels_sha256"),
            "font_sha256": manifest.get("font_sha256"),
        },
    )


def _b04_validate_output(
    plan: B04ScenarioPlan,
    output_path: Path,
    *,
    source_manifest: dict[str, Any] | None = None,
    work_dir: Path | None = None,
) -> ScenarioValidationOutcome:
    assert source_manifest is not None and source_manifest.get("media_path")
    ref_bg = Path(source_manifest["media_path"])
    rep = validate_b04_output(plan, output_path, reference_bg_media=ref_bg)
    mean_iou = rep.subtitle_summary.get("mean_char_iou")
    min_iou = rep.subtitle_summary.get("min_char_iou")
    extra = [
        MetricRecord("subtitles_checked", rep.subtitles_checked, "count", "validator"),
        MetricRecord("subtitles_passed", rep.subtitles_passed, "count", "validator"),
        MetricRecord(
            "mean_char_iou",
            mean_iou,
            "ratio",
            "validator",
            missing_reason="No valid subtitle frames evaluated" if mean_iou is None else None,
        ),
        MetricRecord(
            "min_char_iou",
            min_iou,
            "ratio",
            "validator",
            missing_reason="No valid subtitle frames evaluated" if min_iou is None else None,
        ),
    ]
    return ScenarioValidationOutcome(
        passed=rep.passed,
        error_codes=tuple(rep.error_codes),
        total_errors=rep.total_errors,
        report_dict=rep.to_dict(),
        raw_report=rep,
        extra_metrics=tuple(extra),
    )


def _b04_evaluate_mutations(
    plan: B04ScenarioPlan,
    *,
    golden_output_path: Path,
    work_dir: Path,
    source_manifest: dict[str, Any] | None = None,
) -> Any:
    from veb.mutations.b04 import evaluate_validator_on_b04_mutations

    assert source_manifest is not None
    return evaluate_validator_on_b04_mutations(
        plan=plan,
        golden_output_mp4=golden_output_path,
        source_manifest=source_manifest,
        work_dir=work_dir,
    )


def _b04_plan_summary(plan: B04ScenarioPlan, plan_path: Path) -> dict[str, Any]:
    return {
        "status": "VALID",
        "plan_path": str(plan_path.resolve()),
        "id": plan.id,
        "scenario_kind": "b04",
        "layer": plan.layer,
        "sha256": plan.sha256,
        "fixture_id": plan.fixture_id,
        "frames": plan.input.frames,
        "subtitle_count": len(plan.render_op.events),
        "font_sha256": plan.font.sha256,
    }


def register_b04_scenario() -> None:
    register_ffmpeg_builder("b04", _ffmpeg_builder_b04)
    register_scenario(
        ScenarioHandler(
            kind="b04",
            parse_plan=validate_b04_plan,
            plan_to_dict=lambda p: p.raw,
            build_fixtures=build_b04_fixture,
            verify_inputs=_b04_verify_inputs,
            validate_source=_b04_validate_source,
            validate_output=_b04_validate_output,
            evaluate_mutations=_b04_evaluate_mutations,
            plan_summary=_b04_plan_summary,
        )
    )

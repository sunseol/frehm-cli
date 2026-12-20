"""External VEB adapter driving the standalone `frehm` CLI as an independent candidate engine.

Note: Lives inside `src/veb/adapters/` (never inside `src/frehm`). Translates VEB scenario plans
into standard `frehm` v1.0 project JSON files and invokes `python -m frehm.cli render`.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path
from typing import Any

from frehm import __version__ as FREHM_VERSION
from frehm.commands import apply_commands, save_project
from frehm.model import create_empty_project
from veb.adapters.base import (
    AdapterCapabilities,
    AdapterInfo,
    CleanupReport,
    CommandSpec,
    EngineAdapter,
    PreparedJob,
)
from veb.contracts.b04 import resolve_b04_font_path


def _plan_kind(plan: Any) -> str:
    return str(getattr(plan, "scenario_kind", "b02"))


def _container_ext(container: str) -> str:
    c = container.lower()
    if c == "matroska":
        return "mkv"
    return c


class FrehmAdapter(EngineAdapter):
    """VEB EngineAdapter bridging VEB scenario plans to standalone `frehm` project + CLI execution."""

    def describe(self) -> AdapterInfo:
        exe = shutil.which("frehm") or sys.executable
        return AdapterInfo(
            name="frehm",
            build=f"frehm {FREHM_VERSION}",
            executable=exe,
            capabilities=AdapterCapabilities(
                layers=("L1", "L2"),
                ops=(
                    "encode",
                    "trim",
                    "concat",
                    "subtitle_render",
                    "composite_layers",
                    "audio_mix",
                    "vertical_shorts_4k",
                ),
                containers=("mp4", "matroska", "mov", "wav"),
                codecs=("h264", "ffv1", "pcm_s16le"),
                pixel_formats=("yuv420p", "gray", "rgb24", "bgr0"),
                audio_modes=(True, False),
            ),
            simulated=False,
            exclude_from_official_comparison=False,
        )

    def prepare(
        self,
        plan: Any,
        *,
        workdir: Path,
        input_path: Path,
        input_paths: tuple[Path, ...] = (),
    ) -> PreparedJob:
        workdir.mkdir(parents=True, exist_ok=True)
        temp_dir = workdir / "tmp"
        temp_dir.mkdir(parents=True, exist_ok=True)
        ext = _container_ext(plan.output.container)
        out_path = workdir / f"frehm_output.{ext}"
        return PreparedJob(
            plan=plan,
            workdir=workdir,
            input_path=input_path,
            output_path=out_path,
            temp_dir=temp_dir,
            input_paths=input_paths,
        )

    def _build_project_and_render_flags(self, job: PreparedJob) -> tuple[Path, list[str]]:
        plan = job.plan
        kind = _plan_kind(plan)
        proj_path = job.temp_dir / "frehm_project.json"
        flags: list[str] = ["--no-cache"]

        if kind == "b01":
            inp = plan.input
            enc = plan.encode_op
            proj = create_empty_project(
                f"veb-{plan.id}",
                width=inp.width,
                height=inp.height,
                fps_num=inp.fps.numerator,
                fps_den=inp.fps.denominator,
            )
            apply_commands(
                proj,
                [
                    {"op": "add_asset", "id": "src", "kind": "video", "path": str(job.input_path.resolve())},
                    {"op": "add_track", "id": "v0", "kind": "video", "z_index": 0},
                    {
                        "op": "add_clip",
                        "track_id": "v0",
                        "clip": {
                            "id": "c0",
                            "asset_id": "src",
                            "timeline_start": 0,
                            "duration": inp.frames,
                            "source_in": 0,
                            "source_out": inp.frames,
                            "audio_muted": not bool(plan.output.audio),
                        },
                    },
                ],
                expected_revision=0,
            )
            save_project(proj, proj_path)
            flags.extend([
                "--codec", enc.encoder,
                "--preset", enc.preset,
                "--crf", str(enc.crf),
                "--gop-size", str(enc.gop),
                "--bframes", str(enc.bframes),
                "--pixel-format", plan.output.pixel_format,
            ])
            return proj_path, flags

        if kind == "b02":
            inp = plan.input
            trim = plan.trim_op
            dur = trim.end_exclusive - trim.start
            proj = create_empty_project(
                f"veb-{plan.id}",
                width=inp.width,
                height=inp.height,
                fps_num=inp.fps.numerator,
                fps_den=inp.fps.denominator,
            )
            apply_commands(
                proj,
                [
                    {"op": "add_asset", "id": "src", "kind": "video", "path": str(job.input_path.resolve())},
                    {"op": "add_track", "id": "v0", "kind": "video", "z_index": 0},
                    {
                        "op": "add_clip",
                        "track_id": "v0",
                        "clip": {
                            "id": "c0",
                            "asset_id": "src",
                            "timeline_start": 0,
                            "duration": dur,
                            "source_in": trim.start,
                            "source_out": trim.end_exclusive,
                            "frame_selection_mode": "index",
                            "audio_muted": True,
                        },
                    },
                ],
                expected_revision=0,
            )
            save_project(proj, proj_path)
            flags.extend(["--lossless", "--pixel-format", plan.output.pixel_format])
            if getattr(inp, "timing_mode", "cfr") == "vfr":
                flags.extend(["--timing-mode", "vfr_passthrough"])
            return proj_path, flags

        if kind == "b03":
            has_audio = bool(plan.output.audio and plan.audio_spec is not None)
            channels = int(plan.audio_spec.channels) if has_audio and plan.audio_spec else 2
            sr = int(plan.audio_spec.sample_rate) if has_audio and plan.audio_spec else 48000
            proj = create_empty_project(
                f"veb-{plan.id}",
                width=plan.width,
                height=plan.height,
                fps_num=plan.fps.numerator,
                fps_den=plan.fps.denominator,
                sample_rate=sr,
                channels=channels,
            )
            cmds: list[dict[str, Any]] = [{"op": "add_track", "id": "v0", "kind": "video", "z_index": 0}]
            clip_by_id = {c.clip_id: c for c in plan.clips}
            paths_by_id = {c.clip_id: p for c, p in zip(plan.clips, job.all_input_paths)}
            cursor = 0
            for seq_idx, cid in enumerate(plan.ops[0].order):
                cspec = clip_by_id[cid]
                cpath = paths_by_id[cid]
                aid = f"clip_{cid}"
                cmds.append({"op": "add_asset", "id": aid, "kind": "video", "path": str(cpath.resolve()), "overwrite": True})
                cmds.append({
                    "op": "add_clip",
                    "track_id": "v0",
                    "clip": {
                        "id": f"c_{seq_idx}_{cid}",
                        "asset_id": aid,
                        "timeline_start": cursor,
                        "duration": cspec.frames,
                        "source_in": 0,
                        "source_out": cspec.frames,
                        "frame_selection_mode": "index",
                        "audio_muted": not has_audio,
                    },
                })
                cursor += cspec.frames
            apply_commands(proj, cmds, expected_revision=0)
            save_project(proj, proj_path)
            flags.extend(["--lossless", "--pixel-format", plan.output.pixel_format, "--no-anti-clip"])
            return proj_path, flags

        if kind == "b04":
            inp = plan.input
            rop = plan.render_op
            font_path = resolve_b04_font_path(plan.font.path)
            proj = create_empty_project(
                f"veb-{plan.id}",
                width=inp.width,
                height=inp.height,
                fps_num=inp.fps.numerator,
                fps_den=inp.fps.denominator,
                bg_rgb=getattr(inp, "bg_rgb", (0, 0, 0)),
            )
            cmds = [
                {"op": "add_asset", "id": "bg", "kind": "video", "path": str(job.input_path.resolve())},
                {"op": "add_track", "id": "v0", "kind": "video", "z_index": 0},
                {"op": "add_track", "id": "ts", "kind": "subtitle", "z_index": 5},
                {
                    "op": "add_clip",
                    "track_id": "v0",
                    "clip": {"id": "bg_clip", "asset_id": "bg", "timeline_start": 0, "duration": inp.frames, "source_in": 0, "source_out": inp.frames, "audio_muted": True},
                },
            ]
            for ev in rop.events:
                cmds.append({
                    "op": "add_subtitle",
                    "track_id": "ts",
                    "clip": {
                        "id": ev.id,
                        "text": ev.text_nfc,
                        "timeline_start": ev.start_frame,
                        "duration": ev.end_frame - ev.start_frame,
                        "x": ev.x,
                        "y": ev.y,
                        "anchor": "top_left",
                        "align": "left",
                        "font_size": 16 * int(plan.font.scale),
                        "fg_rgb": list(ev.fg_rgb),
                        "bg_rgba": None,
                        "stroke_px": 0,
                        "char_spacing": int(plan.font.char_spacing),
                        "line_spacing": int(plan.font.line_spacing),
                        "pad_x": 0,
                        "pad_y": 0,
                        "font_path": str(font_path.resolve()),
                    },
                })
            apply_commands(proj, cmds, expected_revision=0)
            save_project(proj, proj_path)
            flags.extend([
                "--codec", rop.encoder,
                "--preset", rop.preset,
                "--crf", str(rop.crf),
                "--gop-size", str(rop.gop),
                "--bframes", str(rop.bframes),
            ])
            return proj_path, flags

        if kind == "b05":
            inp = plan.input
            cop = plan.composite_op
            proj = create_empty_project(
                f"veb-{plan.id}",
                width=inp.width,
                height=inp.height,
                fps_num=inp.fps.numerator,
                fps_den=inp.fps.denominator,
                bg_rgb=getattr(inp, "bg_rgb", (0, 0, 0)),
            )
            layer_paths = job.all_input_paths[1:]
            cmds = [
                {"op": "add_asset", "id": "bg", "kind": "video", "path": str(job.input_path.resolve())},
                {"op": "add_track", "id": "v0", "kind": "video", "z_index": 0},
                {"op": "add_track", "id": "ti", "kind": "image", "z_index": 2},
                {
                    "op": "add_clip",
                    "track_id": "v0",
                    "clip": {"id": "bg_clip", "asset_id": "bg", "timeline_start": 0, "duration": inp.frames, "source_in": 0, "source_out": inp.frames, "audio_muted": True},
                },
            ]
            for layer, lpath in zip(cop.layers, layer_paths):
                aid = f"img_{layer.id}"
                cmds.append({"op": "add_asset", "id": aid, "kind": "image", "path": str(lpath.resolve())})
                cmds.append({
                    "op": "add_image",
                    "track_id": "ti",
                    "clip": {
                        "id": layer.id,
                        "asset_id": aid,
                        "timeline_start": layer.start_frame,
                        "duration": layer.end_frame - layer.start_frame,
                        "x": layer.x,
                        "y": layer.y,
                        "width": layer.width,
                        "height": layer.height,
                        "anchor": layer.anchor,
                        "z_index": layer.z_index,
                    },
                })
            apply_commands(proj, cmds, expected_revision=0)
            save_project(proj, proj_path)
            flags.extend([
                "--codec", cop.encoder,
                "--preset", cop.preset,
                "--crf", str(cop.crf),
                "--gop-size", str(cop.gop),
                "--bframes", str(cop.bframes),
            ])
            return proj_path, flags

        if kind == "b06":
            inp = plan.input
            mop = plan.mix_op
            dur_frames = int(round(inp.duration_s * 30.0))
            proj = create_empty_project(
                f"veb-{plan.id}",
                width=64,
                height=64,
                fps_num=30,
                fps_den=1,
                sample_rate=inp.sample_rate,
                channels=inp.channels,
            )
            voice_p, bgm_p = job.all_input_paths[0], job.all_input_paths[1]
            apply_commands(
                proj,
                [
                    {"op": "add_asset", "id": "voice", "kind": "audio", "path": str(voice_p.resolve())},
                    {"op": "add_asset", "id": "bgm", "kind": "audio", "path": str(bgm_p.resolve())},
                    {"op": "add_track", "id": "a_voice", "kind": "audio", "z_index": 0},
                    {"op": "add_track", "id": "a_bgm", "kind": "audio", "z_index": 0},
                    {"op": "add_audio", "track_id": "a_voice", "clip": {"id": "c_voice", "asset_id": "voice", "timeline_start": 0, "duration": dur_frames, "gain_db": mop.voice_gain_db}},
                    {"op": "add_audio", "track_id": "a_bgm", "clip": {"id": "c_bgm", "asset_id": "bgm", "timeline_start": 0, "duration": dur_frames, "gain_db": mop.bgm_gain_db}},
                ],
                expected_revision=0,
            )
            save_project(proj, proj_path)
            flags.extend(["--audio-only", "--lossless", "--no-anti-clip"])
            return proj_path, flags

        if kind == "b09":
            inp = plan.input
            vop = plan.transform_op
            proj = create_empty_project(
                f"veb-{plan.id}",
                width=vop.target_w,
                height=vop.target_h,
                fps_num=inp.fps.numerator,
                fps_den=inp.fps.denominator,
            )
            apply_commands(
                proj,
                [
                    {"op": "add_asset", "id": "src4k", "kind": "video", "path": str(job.input_path.resolve())},
                    {"op": "add_track", "id": "v0", "kind": "video", "z_index": 0},
                    {
                        "op": "add_clip",
                        "track_id": "v0",
                        "clip": {
                            "id": "c4k",
                            "asset_id": "src4k",
                            "timeline_start": 0,
                            "duration": inp.frames,
                            "source_in": 0,
                            "source_out": inp.frames,
                            "audio_muted": True,
                            "transform": {
                                "rotation_deg": vop.rotation_deg,
                                "crop": [vop.crop_x, vop.crop_y, vop.crop_w, vop.crop_h],
                                "resize_mode": "exact",
                                "width": vop.target_w,
                                "height": vop.target_h,
                                "x": 0,
                                "y": 0,
                                "anchor": "top_left",
                                "opacity": 1.0,
                            },
                        },
                    },
                ],
                expected_revision=0,
            )
            save_project(proj, proj_path)
            flags.extend([
                "--codec", vop.encoder,
                "--preset", vop.preset,
                "--crf", str(vop.crf),
                "--gop-size", "30",
            ])
            return proj_path, flags

        raise ValueError(f"FrehmAdapter does not directly build scenario kind {kind!r}")

    def build(self, job: PreparedJob) -> CommandSpec:
        proj_path, flags = self._build_project_and_render_flags(job)
        argv = (
            sys.executable,
            "-m",
            "frehm.cli",
            "render",
            str(proj_path),
            "--output",
            str(job.output_path),
            *flags,
        )
        return CommandSpec(
            argv=argv,
            expected_output_path=job.output_path,
            cwd=job.workdir,
        )

    def cleanup(self, job: PreparedJob) -> CleanupReport:
        removed: list[str] = []
        preserved: list[str] = []
        if job.temp_dir.exists():
            for p in sorted(job.temp_dir.rglob("*"), reverse=True):
                try:
                    if p.is_file():
                        p.unlink()
                        removed.append(str(p))
                except OSError:
                    pass
        if job.output_path.exists():
            preserved.append(str(job.output_path))
        return CleanupReport(removed_paths=tuple(removed), preserved_paths=tuple(preserved))

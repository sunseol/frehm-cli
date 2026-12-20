"""Phase 1 VEB adapter for GStreamer (`gst-launch-1.0` & `ges-launch-1.0`).

Executes genuine GStreamer / GStreamer Editing Services pipelines directly without wrapping
FFmpeg CLI. Unsupported scenarios are declared explicitly without substitution or fake PASS.
"""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from veb.adapters.base import (
    AdapterCapabilities,
    AdapterInfo,
    CleanupReport,
    CommandSpec,
    EngineAdapter,
    PreparedJob,
)


def _plan_kind(plan: Any) -> str:
    return str(getattr(plan, "scenario_kind", "b02")).strip().lower()


def _container_ext(container: str) -> str:
    c = str(container).lower()
    if c == "mp4":
        return ".mp4"
    if c == "wav":
        return ".wav"
    return ".mkv"


def _resolve_anchor_top_left(anchor: str, x: int, y: int, w: int, h: int) -> tuple[int, int]:
    a = str(anchor or "top_left").strip().lower()
    if a == "center":
        return int(round(x - w / 2.0)), int(round(y - h / 2.0))
    if a == "top_right":
        return int(x - w), int(y)
    if a == "bottom_left":
        return int(x), int(y - h)
    if a == "bottom_right":
        return int(x - w), int(y - h)
    if a == "bottom_center":
        return int(round(x - w / 2.0)), int(y - h)
    if a == "top_center":
        return int(round(x - w / 2.0)), int(y)
    return int(x), int(y)


def _detect_gst_version(executable: str | None) -> str:
    if not executable:
        return "unavailable"
    try:
        res = subprocess.run([executable, "--version"], capture_output=True, text=True, check=False, timeout=5.0)
        txt = (res.stdout or res.stderr or "").strip()
        return txt.splitlines()[0] if txt else "unknown"
    except Exception:
        return "unknown"


def _x264_preset_to_gst(preset: str) -> str:
    mapping = {
        "ultrafast": "ultrafast",
        "superfast": "superfast",
        "veryfast": "veryfast",
        "faster": "faster",
        "fast": "fast",
        "medium": "medium",
        "slow": "slow",
        "slower": "slower",
        "veryslow": "veryslow",
    }
    return mapping.get(str(preset).strip().lower(), "medium")


@dataclass
class GStreamerAdapter(EngineAdapter):
    """Real GStreamer (`gst-launch-1.0` / `ges-launch-1.0`) engine adapter for VEB."""

    gst_launch: str = "gst-launch-1.0"
    ges_launch: str = "ges-launch-1.0"

    def describe(self) -> AdapterInfo:
        gst_exe = shutil.which(self.gst_launch)
        return AdapterInfo(
            name="gstreamer",
            build=_detect_gst_version(gst_exe),
            executable=gst_exe,
            capabilities=AdapterCapabilities(
                layers=("L1", "L2"),
                ops=("encode", "trim", "concat", "composite_layers", "audio_mix", "vertical_shorts_4k"),
                containers=("mp4", "matroska", "wav"),
                codecs=("h264", "ffv1", "pcm_s16le"),
                pixel_formats=("yuv420p", "gray", "rgb24", "bgr0", "none"),
                audio_modes=(False, True),
            ),
            simulated=False,
            exclude_from_official_comparison=False,
        )

    def supports(self, plan: Any) -> tuple[bool, str | None]:
        kind = _plan_kind(plan)
        if kind == "b02" and getattr(getattr(plan, "input", None), "timing_mode", "cfr") == "vfr":
            return False, "GES timeline enforces fixed CFR caps; lossless VFR input PTS passthrough is unsupported"
        if kind == "b03" and getattr(plan, "timing_mode", "cfr") == "vfr":
            return False, "GES timeline enforces fixed CFR caps; VFR concat passthrough is unsupported"
        if kind == "b04":
            return False, "GStreamer has no native renderer for VEB custom JSON bitmap Hangul font (veb_hangul_gothic_v1.json)"
        if kind in ("b07", "b08", "b11", "b12"):
            return False, f"GStreamer/GES CLI has no built-in support for scenario '{kind}' (cache/atomic-recovery/agent-API)"
        return super().supports(plan)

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
        output_path = workdir / f"out{ext}"
        return PreparedJob(
            plan=plan,
            workdir=workdir,
            input_path=input_path,
            output_path=output_path,
            temp_dir=temp_dir,
            notes={"adapter": "gstreamer"},
            input_paths=input_paths if input_paths else (input_path,),
        )

    def build(self, job: PreparedJob) -> CommandSpec:
        plan = job.plan
        kind = _plan_kind(plan)
        gst = shutil.which(self.gst_launch) or self.gst_launch
        ges = shutil.which(self.ges_launch) or self.ges_launch

        if kind == "b01":
            enc = plan.encode_op
            preset = _x264_preset_to_gst(enc.preset)
            argv = (
                gst,
                "-q",
                "-e",
                "filesrc",
                f"location={job.input_path.resolve()}",
                "!",
                "matroskademux",
                "!",
                "avdec_ffv1",
                "!",
                "videoconvert",
                "!",
                "video/x-raw,format=I420,colorimetry=bt709",
                "!",
                "x264enc",
                "pass=qual",
                f"quantizer={int(enc.crf)}",
                f"speed-preset={preset}",
                f"key-int-max={int(enc.gop)}",
                f"bframes={int(enc.bframes)}",
                "option-string=scenecut=0:sar=1/1:colorprim=bt709:transfer=bt709:colormatrix=bt709:fullrange=off",
                "!",
                "mp4mux",
                "faststart=true",
                "!",
                "filesink",
                f"location={job.output_path.resolve()}",
            )
            return CommandSpec(argv=argv, expected_output_path=job.output_path, cwd=job.workdir)

        if kind == "b02":
            inp = plan.input
            if getattr(inp, "timing_mode", "cfr") == "vfr":
                raise ValueError("GStreamer GES does not support lossless VFR PTS passthrough")
            trim = plan.trim_op
            fps_f = float(inp.fps)
            inpoint_s = float(trim.start) / fps_f
            dur_s = float(trim.end_exclusive - trim.start) / fps_f
            fmt_caps = f"video/x-matroska:video/x-ffv,width={int(inp.width)},height={int(inp.height)},framerate={inp.fps.numerator}/{inp.fps.denominator}"
            argv = (
                ges,
                "+clip",
                str(job.input_path.resolve()),
                f"inpoint={inpoint_s:.9f}",
                f"duration={dur_s:.9f}",
                "--outputuri",
                job.output_path.resolve().as_uri(),
                f"--format={fmt_caps}",
            )
            return CommandSpec(argv=argv, expected_output_path=job.output_path, cwd=job.workdir)

        if kind == "b03":
            has_audio = bool(plan.output.audio and plan.audio_spec is not None)
            fps_f = float(plan.fps)
            clip_by_id = {c.clip_id: c for c in plan.clips}
            paths_by_id = {c.clip_id: p for c, p in zip(plan.clips, job.all_input_paths)}
            argv_list: list[str] = [ges]
            cursor_s = 0.0
            for cid in plan.ops[0].order:
                cspec = clip_by_id[cid]
                cpath = paths_by_id[cid].resolve()
                dur_s = float(cspec.frames) / fps_f
                argv_list.extend(["+clip", str(cpath), f"start={cursor_s:.9f}", f"duration={dur_s:.9f}"])
                cursor_s += dur_s
            v_caps = f"video/x-ffv,width={int(plan.width)},height={int(plan.height)},framerate={plan.fps.numerator}/{plan.fps.denominator}"
            if has_audio:
                sr = int(plan.audio_spec.sample_rate)
                ch = int(plan.audio_spec.channels)
                fmt_caps = f"video/x-matroska:{v_caps}:audio/x-raw,format=S16LE,rate={sr},channels={ch}"
            else:
                fmt_caps = f"video/x-matroska:{v_caps}"
            argv_list.extend([
                "--outputuri",
                job.output_path.resolve().as_uri(),
                f"--format={fmt_caps}",
            ])
            return CommandSpec(argv=tuple(argv_list), expected_output_path=job.output_path, cwd=job.workdir)

        if kind == "b05":
            inp = plan.input
            cop = plan.composite_op
            fps_f = float(inp.fps)
            dur_total_s = float(inp.frames) / fps_f
            layer_paths = list(job.all_input_paths[1:])
            paired = sorted(zip(cop.layers, layer_paths), key=lambda pair: (int(pair[0].z_index), str(pair[0].id)))
            n_layers = len(paired)
            # In GES, layer=0 is topmost and higher layer index is behind.
            argv_list = [
                ges,
                "+clip",
                str(job.input_path.resolve()),
                "start=0",
                f"duration={dur_total_s:.9f}",
                f"layer={n_layers}",
            ]
            for asc_idx, (layer, lpath) in enumerate(paired):
                ges_layer = n_layers - 1 - asc_idx
                x0, y0 = _resolve_anchor_top_left(layer.anchor, int(layer.x), int(layer.y), int(layer.width), int(layer.height))
                st_s = float(layer.start_frame) / fps_f
                d_s = float(layer.end_frame - layer.start_frame) / fps_f
                argv_list.extend([
                    "+clip",
                    str(lpath.resolve()),
                    f"start={st_s:.9f}",
                    f"duration={d_s:.9f}",
                    f"layer={ges_layer}",
                    "set-posx",
                    str(x0),
                    "set-posy",
                    str(y0),
                    "set-width",
                    str(int(layer.width)),
                    "set-height",
                    str(int(layer.height)),
                ])
            fmt_caps = (
                f"video/quicktime,variant=iso:"
                f"video/x-h264,width={int(inp.width)},height={int(inp.height)},"
                f"framerate={inp.fps.numerator}/{inp.fps.denominator}"
            )
            argv_list.extend([
                "--outputuri",
                job.output_path.resolve().as_uri(),
                f"--format={fmt_caps}",
            ])
            return CommandSpec(argv=tuple(argv_list), expected_output_path=job.output_path, cwd=job.workdir)

        if kind == "b06":
            inp = plan.input
            mop = plan.mix_op
            voice_p = job.all_input_paths[0].resolve()
            bgm_p = job.all_input_paths[1].resolve()
            v_lin = 10.0 ** (float(mop.voice_gain_db) / 20.0)
            b_lin = 10.0 ** (float(mop.bgm_gain_db) / 20.0)
            muxer = "wavenc" if job.output_path.suffix.lower() == ".wav" else "matroskamux"
            argv = (
                gst,
                "-q",
                "-e",
                "audiomixer",
                "name=mix",
                "!",
                f"audio/x-raw,format=S16LE,rate={int(inp.sample_rate)},channels={int(inp.channels)}",
                "!",
                muxer,
                "!",
                "filesink",
                f"location={job.output_path.resolve()}",
                "filesrc",
                f"location={voice_p}",
                "!",
                "wavparse",
                "!",
                "audioconvert",
                "!",
                "volume",
                f"volume={v_lin:.10f}",
                "!",
                "mix.",
                "filesrc",
                f"location={bgm_p}",
                "!",
                "wavparse",
                "!",
                "audioconvert",
                "!",
                "volume",
                f"volume={b_lin:.10f}",
                "!",
                "mix.",
            )
            return CommandSpec(argv=argv, expected_output_path=job.output_path, cwd=job.workdir)

        if kind == "b09":
            inp = plan.input
            vop = plan.transform_op
            rot = int(vop.rotation_deg) % 360
            # Source dimensions AFTER rotation
            rot_w, rot_h = (int(inp.height), int(inp.width)) if rot in (90, 270) else (int(inp.width), int(inp.height))
            crop_left = max(0, int(vop.crop_x))
            crop_top = max(0, int(vop.crop_y))
            crop_right = max(0, rot_w - crop_left - int(vop.crop_w))
            crop_bottom = max(0, rot_h - crop_top - int(vop.crop_h))

            flip_method = {0: "none", 90: "clockwise", 180: "rotate-180", 270: "counterclockwise"}.get(rot, "none")
            preset = _x264_preset_to_gst(vop.preset)
            argv = (
                gst,
                "-q",
                "-e",
                "filesrc",
                f"location={job.input_path.resolve()}",
                "!",
                "matroskademux",
                "!",
                "avdec_ffv1",
                "!",
                "videoflip",
                f"method={flip_method}",
                "!",
                "videocrop",
                f"left={crop_left}",
                f"right={crop_right}",
                f"top={crop_top}",
                f"bottom={crop_bottom}",
                "!",
                "videoscale",
                "!",
                "videoconvert",
                "!",
                f"video/x-raw,width={int(vop.target_w)},height={int(vop.target_h)},format=I420,colorimetry=bt709",
                "!",
                "x264enc",
                "pass=qual",
                f"quantizer={int(vop.crf)}",
                f"speed-preset={preset}",
                "key-int-max=30",
                "bframes=0",
                "option-string=scenecut=0:sar=1/1:colorprim=bt709:transfer=bt709:colormatrix=bt709:fullrange=off",
                "!",
                "mp4mux",
                "faststart=true",
                "!",
                "filesink",
                f"location={job.output_path.resolve()}",
            )
            return CommandSpec(argv=argv, expected_output_path=job.output_path, cwd=job.workdir)

        raise ValueError(f"GStreamerAdapter does not support scenario kind {kind!r}")

    def cleanup(self, job: PreparedJob) -> CleanupReport:
        removed: list[str] = []
        if job.temp_dir.exists():
            shutil.rmtree(job.temp_dir, ignore_errors=True)
            removed.append(str(job.temp_dir))
        preserved = [str(job.output_path)] if job.output_path.exists() else []
        return CleanupReport(removed_paths=tuple(removed), preserved_paths=tuple(preserved))

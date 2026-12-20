"""Phase 1 VEB adapter for MLT (`melt` CLI + native MLT XML timelines).

Executes real `melt` decoding, editing, compositing, audio mixing, and encoding directly
without wrapping FFmpeg CLI. Scenarios unsupported by MLT (e.g., variable-PTS VFR passthrough,
custom VEB JSON bitmap font subtitles, persistent partial segment cache) are reported explicitly
as unsupported rather than substituted or faked.
"""

from __future__ import annotations

import math
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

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


def _compute_mp4_timescale(fps_num: int, fps_den: int) -> int:
    if fps_den == 1:
        p2 = 1
        while fps_num * p2 < 12000:
            p2 *= 2
        return fps_num * p2 if fps_num * p2 <= 90000 else fps_num * max(1, math.ceil(12000 / float(fps_num)))
    return max(1000, fps_num)


def _detect_melt_version(executable: str | None) -> str:
    if not executable:
        return "unavailable"
    try:
        res = subprocess.run([executable, "--version"], capture_output=True, text=True, check=False, timeout=5.0)
        txt = (res.stdout or res.stderr or "").strip()
        return txt.splitlines()[0] if txt else "unknown"
    except Exception:
        return "unknown"


@dataclass
class MLTAdapter(EngineAdapter):
    """Real MLT (`melt`) engine adapter for VEB cross-engine benchmarking."""

    executable_name: str = "melt"

    def describe(self) -> AdapterInfo:
        exe = shutil.which(self.executable_name)
        return AdapterInfo(
            name="mlt",
            build=_detect_melt_version(exe),
            executable=exe,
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
            return False, "MLT profile enforces fixed rational CFR frame rate; lossless VFR PTS passthrough is unsupported"
        if kind == "b03" and getattr(plan, "timing_mode", "cfr") == "vfr":
            return False, "MLT profile enforces fixed rational CFR frame rate; VFR concat passthrough is unsupported"
        if kind == "b04":
            return False, "MLT has no native renderer for VEB custom JSON bitmap Hangul font (veb_hangul_gothic_v1.json)"
        if kind in ("b07", "b08", "b11", "b12"):
            return False, f"MLT CLI has no built-in support for scenario '{kind}' (cache/atomic-recovery/agent-API)"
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
            notes={"adapter": "mlt"},
            input_paths=input_paths if input_paths else (input_path,),
        )

    def _write_profile(
        self,
        temp_dir: Path,
        *,
        width: int,
        height: int,
        fps_num: int,
        fps_den: int,
        colorspace: int = 709,
    ) -> Path:
        prof = temp_dir / "mlt_profile.txt"
        prof.write_text(
            f"description=veb_{width}x{height}_{fps_num}_{fps_den}\n"
            f"frame_rate_num={int(fps_num)}\n"
            f"frame_rate_den={int(fps_den)}\n"
            f"width={int(width)}\n"
            f"height={int(height)}\n"
            f"progressive=1\n"
            f"sample_aspect_num=1\n"
            f"sample_aspect_den=1\n"
            f"display_aspect_num={int(width)}\n"
            f"display_aspect_den={int(height)}\n"
            f"colorspace={int(colorspace)}\n",
            encoding="utf-8",
        )
        return prof

    def _build_mlt_and_consumer_args(self, job: PreparedJob) -> tuple[Path, Path, list[str]]:
        plan = job.plan
        kind = _plan_kind(plan)
        mlt_path = job.temp_dir / "project.mlt"
        c_args: list[str] = []

        if kind == "b01":
            inp = plan.input
            enc = plan.encode_op
            w, h = int(inp.width), int(inp.height)
            fn, fd = int(inp.fps.numerator), int(inp.fps.denominator)
            n = int(inp.frames)
            prof_path = self._write_profile(job.temp_dir, width=w, height=h, fps_num=fn, fps_den=fd, colorspace=709)
            xml = (
                '<?xml version="1.0" encoding="utf-8"?>\n'
                "<mlt>\n"
                f'  <producer id="src"><property name="resource">{escape(str(job.input_path.resolve()))}</property></producer>\n'
                f'  <playlist id="p0"><entry producer="src" in="0" out="{n - 1}"/></playlist>\n'
                "</mlt>\n"
            )
            mlt_path.write_text(xml, encoding="utf-8")
            ts = _compute_mp4_timescale(fn, fd)
            c_args = [
                f"vcodec={enc.encoder}",
                f"crf={int(enc.crf)}",
                f"preset={enc.preset}",
                f"g={int(enc.gop)}",
                f"keyint_min={int(enc.gop)}",
                "sc_threshold=0",
                f"bf={int(enc.bframes)}",
                f"pix_fmt={plan.output.pixel_format}",
                "color_primaries=bt709",
                "color_trc=bt709",
                "colorspace=bt709",
                "color_range=tv",
                "x264-params=sar=1/1:colorprim=bt709:transfer=bt709:colormatrix=bt709:fullrange=off",
                f"video_track_timescale={ts}",
                "movflags=+faststart",
                "an=1",
                "f=mp4",
            ]
            return prof_path, mlt_path, c_args

        if kind == "b02":
            inp = plan.input
            if getattr(inp, "timing_mode", "cfr") == "vfr":
                raise ValueError("MLT does not support lossless VFR PTS passthrough")
            trim = plan.trim_op
            w, h = int(inp.width), int(inp.height)
            fn, fd = int(inp.fps.numerator), int(inp.fps.denominator)
            prof_path = self._write_profile(job.temp_dir, width=w, height=h, fps_num=fn, fps_den=fd, colorspace=709)
            xml = (
                '<?xml version="1.0" encoding="utf-8"?>\n'
                "<mlt>\n"
                f'  <producer id="src"><property name="resource">{escape(str(job.input_path.resolve()))}</property></producer>\n'
                f'  <playlist id="p0"><entry producer="src" in="{int(trim.start)}" out="{int(trim.end_exclusive) - 1}"/></playlist>\n'
                "</mlt>\n"
            )
            mlt_path.write_text(xml, encoding="utf-8")
            c_args = [
                "vcodec=ffv1",
                "level=3",
                f"pix_fmt={plan.output.pixel_format}",
                "an=1",
                "f=matroska",
            ]
            return prof_path, mlt_path, c_args

        if kind == "b03":
            has_audio = bool(plan.output.audio and plan.audio_spec is not None)
            w, h = int(plan.width), int(plan.height)
            fn, fd = int(plan.fps.numerator), int(plan.fps.denominator)
            prof_path = self._write_profile(job.temp_dir, width=w, height=h, fps_num=fn, fps_den=fd, colorspace=709)
            clip_by_id = {c.clip_id: c for c in plan.clips}
            paths_by_id = {c.clip_id: p for c, p in zip(plan.clips, job.all_input_paths)}
            producers: list[str] = []
            entries: list[str] = []
            for seq_idx, cid in enumerate(plan.ops[0].order):
                cspec = clip_by_id[cid]
                cpath = paths_by_id[cid].resolve()
                pid = f"p_{seq_idx}"
                producers.append(
                    f'  <producer id="{pid}"><property name="resource">{escape(str(cpath))}</property></producer>'
                )
                entries.append(f'    <entry producer="{pid}" in="0" out="{int(cspec.frames) - 1}"/>')
            xml = (
                '<?xml version="1.0" encoding="utf-8"?>\n'
                "<mlt>\n"
                + "\n".join(producers)
                + '\n  <playlist id="pl">\n'
                + "\n".join(entries)
                + "\n  </playlist>\n</mlt>\n"
            )
            mlt_path.write_text(xml, encoding="utf-8")
            c_args = [
                "vcodec=ffv1",
                "level=3",
                f"pix_fmt={plan.output.pixel_format}",
                "f=matroska",
            ]
            if has_audio:
                sr = int(plan.audio_spec.sample_rate)
                ch = int(plan.audio_spec.channels)
                c_args.extend(["acodec=pcm_s16le", f"ar={sr}", f"ac={ch}"])
            else:
                c_args.append("an=1")
            return prof_path, mlt_path, c_args

        if kind == "b05":
            inp = plan.input
            cop = plan.composite_op
            w, h = int(inp.width), int(inp.height)
            fn, fd = int(inp.fps.numerator), int(inp.fps.denominator)
            n = int(inp.frames)
            prof_path = self._write_profile(job.temp_dir, width=w, height=h, fps_num=fn, fps_den=fd, colorspace=709)
            layer_paths = list(job.all_input_paths[1:])
            paired = sorted(zip(cop.layers, layer_paths), key=lambda pair: (int(pair[0].z_index), str(pair[0].id)))

            lines = [
                '<?xml version="1.0" encoding="utf-8"?>',
                "<mlt>",
                f'  <producer id="bg"><property name="resource">{escape(str(job.input_path.resolve()))}</property></producer>',
            ]
            for idx, (layer, lpath) in enumerate(paired, start=1):
                lines.append(
                    f'  <producer id="img_{idx}">'
                    f'<property name="resource">{escape(str(lpath.resolve()))}</property>'
                    f'<property name="mlt_service">pixbuf</property>'
                    f"</producer>"
                )
            lines.append(f'  <playlist id="pl_0"><entry producer="bg" in="0" out="{n - 1}"/></playlist>')
            for idx, (layer, _lpath) in enumerate(paired, start=1):
                sf = int(layer.start_frame)
                ef = int(layer.end_frame)
                dur = max(1, ef - sf)
                blank = f'<blank length="{sf}"/>' if sf > 0 else ""
                lines.append(
                    f'  <playlist id="pl_{idx}">{blank}<entry producer="img_{idx}" in="0" out="{dur - 1}"/></playlist>'
                )
            lines.append('  <tractor id="tr_main">')
            lines.append("    <multitrack>")
            for idx in range(0, len(paired) + 1):
                lines.append(f'      <track producer="pl_{idx}"/>')
            lines.append("    </multitrack>")
            for idx, (layer, _lpath) in enumerate(paired, start=1):
                x0, y0 = _resolve_anchor_top_left(layer.anchor, int(layer.x), int(layer.y), int(layer.width), int(layer.height))
                sf = int(layer.start_frame)
                ef = int(layer.end_frame)
                lines.append(
                    f'    <transition mlt_service="affine" a_track="0" b_track="{idx}" in="{sf}" out="{ef - 1}">'
                    f'<property name="rect">{x0} {y0} {int(layer.width)} {int(layer.height)} 1</property>'
                    f'<property name="distort">1</property>'
                    f"</transition>"
                )
            lines.append("  </tractor>")
            lines.append("</mlt>\n")
            mlt_path.write_text("\n".join(lines), encoding="utf-8")

            ts = _compute_mp4_timescale(fn, fd)
            c_args = [
                f"vcodec={cop.encoder}",
                f"crf={int(cop.crf)}",
                f"preset={cop.preset}",
                f"g={int(cop.gop)}",
                f"keyint_min={int(cop.gop)}",
                "sc_threshold=0",
                f"bf={int(cop.bframes)}",
                "pix_fmt=yuv420p",
                "color_primaries=bt709",
                "color_trc=bt709",
                "colorspace=bt709",
                "color_range=tv",
                "x264-params=sar=1/1:colorprim=bt709:transfer=bt709:colormatrix=bt709:fullrange=off",
                f"video_track_timescale={ts}",
                "movflags=+faststart",
                "an=1",
                "f=mp4",
            ]
            return prof_path, mlt_path, c_args

        if kind == "b06":
            inp = plan.input
            mop = plan.mix_op
            voice_p = job.all_input_paths[0].resolve()
            bgm_p = job.all_input_paths[1].resolve()
            dur_frames = max(1, int(round(float(inp.duration_s) * 30.0)))
            prof_path = self._write_profile(job.temp_dir, width=64, height=64, fps_num=30, fps_den=1, colorspace=709)
            v_lin = 10.0 ** (float(mop.voice_gain_db) / 20.0)
            b_lin = 10.0 ** (float(mop.bgm_gain_db) / 20.0)
            xml = (
                '<?xml version="1.0" encoding="utf-8"?>\n'
                "<mlt>\n"
                f'  <producer id="voice"><property name="resource">{escape(str(voice_p))}</property>'
                f'<filter mlt_service="volume"><property name="gain">{v_lin:.10f}</property></filter></producer>\n'
                f'  <producer id="bgm"><property name="resource">{escape(str(bgm_p))}</property>'
                f'<filter mlt_service="volume"><property name="gain">{b_lin:.10f}</property></filter></producer>\n'
                f'  <playlist id="pv"><entry producer="voice" in="0" out="{dur_frames - 1}"/></playlist>\n'
                f'  <playlist id="pb"><entry producer="bgm" in="0" out="{dur_frames - 1}"/></playlist>\n'
                '  <tractor id="t0">\n'
                '    <multitrack><track producer="pv"/><track producer="pb"/></multitrack>\n'
                f'    <transition mlt_service="mix" a_track="0" b_track="1" in="0" out="{dur_frames - 1}">'
                '<property name="combine">1</property><property name="sum">1</property></transition>\n'
                "  </tractor>\n"
                "</mlt>\n"
            )
            mlt_path.write_text(xml, encoding="utf-8")
            fmt = "wav" if job.output_path.suffix.lower() == ".wav" else "matroska"
            c_args = [
                "vn=1",
                "acodec=pcm_s16le",
                f"ar={int(inp.sample_rate)}",
                f"ac={int(inp.channels)}",
                f"f={fmt}",
            ]
            return prof_path, mlt_path, c_args

        if kind == "b09":
            inp = plan.input
            vop = plan.transform_op
            tw, th = int(vop.target_w), int(vop.target_h)
            fn, fd = int(inp.fps.numerator), int(inp.fps.denominator)
            n = int(inp.frames)
            prof_path = self._write_profile(job.temp_dir, width=tw, height=th, fps_num=fn, fps_den=fd, colorspace=709)
            rot = int(vop.rotation_deg) % 360
            rot_filters = []
            if rot == 90:
                rot_filters.append('<filter mlt_service="avfilter.transpose"><property name="av.dir">clock</property></filter>')
            elif rot == 270:
                rot_filters.append('<filter mlt_service="avfilter.transpose"><property name="av.dir">cclock</property></filter>')
            elif rot == 180:
                rot_filters.append('<filter mlt_service="avfilter.hflip"/>')
                rot_filters.append('<filter mlt_service="avfilter.vflip"/>')
            crop_filter = (
                f'<filter mlt_service="avfilter.crop">'
                f'<property name="av.w">{int(vop.crop_w)}</property>'
                f'<property name="av.h">{int(vop.crop_h)}</property>'
                f'<property name="av.x">{int(vop.crop_x)}</property>'
                f'<property name="av.y">{int(vop.crop_y)}</property>'
                f"</filter>"
            )
            xml = (
                '<?xml version="1.0" encoding="utf-8"?>\n'
                "<mlt>\n"
                f'  <producer id="src"><property name="resource">{escape(str(job.input_path.resolve()))}</property>'
                + "".join(rot_filters)
                + crop_filter
                + "</producer>\n"
                f'  <playlist id="p0"><entry producer="src" in="0" out="{n - 1}"/></playlist>\n'
                "</mlt>\n"
            )
            mlt_path.write_text(xml, encoding="utf-8")
            ts = _compute_mp4_timescale(fn, fd)
            c_args = [
                f"vcodec={vop.encoder}",
                f"crf={int(vop.crf)}",
                f"preset={vop.preset}",
                "g=30",
                "keyint_min=30",
                "sc_threshold=0",
                "bf=0",
                "pix_fmt=yuv420p",
                "color_primaries=bt709",
                "color_trc=bt709",
                "colorspace=bt709",
                "color_range=tv",
                "x264-params=sar=1/1:colorprim=bt709:transfer=bt709:colormatrix=bt709:fullrange=off",
                f"video_track_timescale={ts}",
                "movflags=+faststart",
                "an=1",
                "f=mp4",
            ]
            return prof_path, mlt_path, c_args

        raise ValueError(f"MLTAdapter does not support scenario kind {kind!r}")

    def build(self, job: PreparedJob) -> CommandSpec:
        exe = shutil.which(self.executable_name) or self.executable_name
        prof_path, mlt_path, c_args = self._build_mlt_and_consumer_args(job)
        argv = (exe, "-profile", str(prof_path), str(mlt_path), "-consumer", f"avformat:{job.output_path}", *c_args)
        return CommandSpec(
            argv=argv,
            expected_output_path=job.output_path,
            cwd=job.workdir,
            extra_env={"MLT_LOG_LEVEL": "error"},
        )

    def cleanup(self, job: PreparedJob) -> CleanupReport:
        removed: list[str] = []
        if job.temp_dir.exists():
            shutil.rmtree(job.temp_dir, ignore_errors=True)
            removed.append(str(job.temp_dir))
        preserved = [str(job.output_path)] if job.output_path.exists() else []
        return CleanupReport(removed_paths=tuple(removed), preserved_paths=tuple(preserved))

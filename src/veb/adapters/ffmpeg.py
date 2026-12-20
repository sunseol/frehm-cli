"""T06 FFmpeg direct adapter for B02 (L2 trim + setpts + FFV1)."""

from __future__ import annotations

import shutil
import subprocess
from fractions import Fraction
from pathlib import Path
from typing import Any, Callable, Sequence

from veb.adapters.base import (
    AdapterCapabilities,
    AdapterError,
    AdapterInfo,
    CleanupReport,
    CommandSpec,
    EngineAdapter,
    PreparedJob,
)
from veb.contracts import ScenarioPlan
from veb.fixtures.frame_id import round_rational_ticks


_FFMPEG_BUILDERS: dict[str, Callable[[str, PreparedJob], CommandSpec]] = {}


def register_ffmpeg_builder(
    scenario_kind: str, builder: Callable[[str, PreparedJob], CommandSpec]
) -> None:
    """Register an FFmpeg command builder for a scenario kind (e.g. b01, b02, b03)."""
    _FFMPEG_BUILDERS[scenario_kind] = builder


class FFmpegAdapter(EngineAdapter):
    """Direct FFmpeg CLI adapter delegating scenario-specific command construction."""

    def __init__(self, ffmpeg_path: str | None = None) -> None:
        resolved = ffmpeg_path or shutil.which("ffmpeg")
        if not resolved:
            raise AdapterError(
                code="E_ADAPTER_FFMPEG_MISSING",
                message="ffmpeg executable was not found on PATH",
            )
        self._ffmpeg = resolved
        self._cached_info: AdapterInfo | None = None

    def describe(self) -> AdapterInfo:
        if self._cached_info is not None:
            return self._cached_info

        ver_proc = subprocess.run(
            [self._ffmpeg, "-version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=15,
        )
        if ver_proc.returncode != 0:
            raise AdapterError(
                code="E_ADAPTER_PROBE_FAILED",
                message=f"ffmpeg -version failed with exit code {ver_proc.returncode}",
            )
        build_text = ver_proc.stdout.decode("utf-8", errors="replace").strip()

        enc_proc = subprocess.run(
            [self._ffmpeg, "-hide_banner", "-h", "encoder=ffv1"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=15,
        )
        has_ffv1_gray = (
            enc_proc.returncode == 0
            and "gray" in enc_proc.stdout.decode("utf-8", errors="replace")
        )

        x264_proc = subprocess.run(
            [self._ffmpeg, "-hide_banner", "-h", "encoder=libx264"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=15,
        )
        has_libx264 = (
            x264_proc.returncode == 0
            and "yuv420p" in x264_proc.stdout.decode("utf-8", errors="replace")
        )

        codecs_list: list[str] = []
        pix_fmts_list: list[str] = []
        if has_ffv1_gray:
            codecs_list.append("ffv1")
            pix_fmts_list.extend(["gray", "yuv420p"])
        if has_libx264:
            codecs_list.extend(["libx264", "h264"])
            if "yuv420p" not in pix_fmts_list:
                pix_fmts_list.append("yuv420p")
        codecs_list.append("pcm_s16le")

        self._cached_info = AdapterInfo(
            name="ffmpeg",
            build=build_text,
            executable=self._ffmpeg,
            capabilities=AdapterCapabilities(
                layers=("L1", "L2"),
                ops=(
                    "trim",
                    "encode",
                    "encode_quality_target",
                    "concat",
                    "subtitle_render",
                    "composite_layers",
                    "audio_mix",
                    "subtitle_single_char_edit",
                    "layer_move_and_restore",
                    "vertical_shorts_4k",
                    "stability_repeat_suite",
                    "isolated_kill_recovery",
                    "ai_sequential_edits_10",
                ),
                containers=("matroska", "mp4"),
                codecs=tuple(codecs_list),
                pixel_formats=tuple(pix_fmts_list),
                audio_modes=(False, True),
            ),
            simulated=False,
            exclude_from_official_comparison=False,
        )
        return self._cached_info

    def supports(self, plan: Any) -> tuple[bool, str | None]:
        ok, reason = super().supports(plan)
        if not ok:
            return ok, reason
        kind = getattr(plan, "scenario_kind", "b02")
        if kind in ("b02", "b01", "b04", "b05") and getattr(plan.output, "audio", False):
            return False, f"FFmpegAdapter does not support audio=True for scenario '{kind}'"
        return True, None

    def prepare(
        self,
        plan: Any,
        *,
        workdir: Path,
        input_path: Path,
        input_paths: Sequence[Path] | None = None,
    ) -> PreparedJob:
        artifacts_dir = workdir / "artifacts"
        temp_dir = workdir / "tmp"
        artifacts_dir.mkdir(parents=True, exist_ok=True)
        temp_dir.mkdir(parents=True, exist_ok=True)
        container = plan.output.container
        ext = "mkv" if container == "matroska" else container
        output_path = (artifacts_dir / f"out.{ext}").resolve()
        resolved_inputs = (
            tuple(Path(p).resolve() for p in input_paths)
            if input_paths
            else (input_path.resolve(),)
        )
        return PreparedJob(
            plan=plan,
            workdir=workdir.resolve(),
            input_path=resolved_inputs[0],
            output_path=output_path,
            temp_dir=temp_dir.resolve(),
            input_paths=resolved_inputs,
        )

    def build(self, job: PreparedJob) -> CommandSpec:
        kind = getattr(job.plan, "scenario_kind", "b02")
        if kind not in _FFMPEG_BUILDERS and kind != "b02":
            import veb.scenarios  # noqa: F401 — triggers scenario builder registrations
        if kind in _FFMPEG_BUILDERS:
            return _FFMPEG_BUILDERS[kind](self._ffmpeg, job)
        if kind != "b02":
            raise AdapterError(
                code="E_ADAPTER_UNSUPPORTED_SCENARIO",
                message=f"No FFmpeg command builder registered for scenario_kind={kind!r}",
            )
        return self._build_b02_trim(job)

    def _build_b02_trim(self, job: PreparedJob) -> CommandSpec:
        plan = job.plan
        trim = plan.trim_op
        tb = plan.expect.pts_time_base
        tb_str = f"{tb.numerator}/{tb.denominator}"
        origin = plan.expect.pts_origin
        count = trim.end_exclusive - trim.start
        last_idx = count - 1

        if origin != 0:
            vf = (
                f"trim=start_frame={trim.start}:end_frame={trim.end_exclusive},"
                f"settb={tb_str},setpts=PTS-STARTPTS+{origin}"
            )
        else:
            vf = f"trim=start_frame={trim.start}:end_frame={trim.end_exclusive},setpts=PTS-STARTPTS"

        argv_list = [
            self._ffmpeg,
            "-nostdin",
            "-v",
            "error",
            "-n",
            "-i",
            str(job.input_path),
            "-vf",
            vf,
        ]

        # Compute exact last packet display duration at the cut boundary (P0-A §1.2.5)
        last_dur: int | None = None
        if plan.input.timing_mode == "vfr":
            argv_list.extend(
                [
                    "-fps_mode",
                    "passthrough",
                    "-enc_time_base",
                    tb_str,
                ]
            )
            vfr_pts = plan.input.vfr_pts_ticks
            if vfr_pts is not None:
                src_tb = plan.input.vfr_time_base or tb
                start_src = vfr_pts[trim.start]
                last_src = vfr_pts[trim.end_exclusive - 1]
                end_src: int | None = None
                if trim.end_exclusive < plan.input.frames:
                    end_src = vfr_pts[trim.end_exclusive]
                elif plan.input.source_end_pts_ticks is not None:
                    end_src = plan.input.source_end_pts_ticks
                elif plan.input.last_frame_duration_ticks is not None:
                    end_src = vfr_pts[-1] + plan.input.last_frame_duration_ticks
                if end_src is not None:
                    if src_tb == tb:
                        last_dur = end_src - last_src
                    else:
                        last_out_pts = round_rational_ticks(
                            (Fraction(last_src - start_src, 1) * src_tb) / tb,
                            plan.expect.pts_rounding,
                        )
                        end_out_pts = round_rational_ticks(
                            (Fraction(end_src - start_src, 1) * src_tb) / tb,
                            plan.expect.pts_rounding,
                        )
                        last_dur = end_out_pts - last_out_pts
        else:
            argv_list.extend(["-fps_mode", "passthrough", "-enc_time_base", tb_str])
            fps = plan.input.fps
            rounding = plan.expect.pts_rounding
            src_start_ticks = round_rational_ticks(
                (Fraction(trim.start, 1) / fps) / tb, rounding
            )
            src_last_ticks = round_rational_ticks(
                (Fraction(trim.end_exclusive - 1, 1) / fps) / tb, rounding
            )
            actual_last_out_pts = origin + (src_last_ticks - src_start_ticks)
            expected_end_ticks = origin + round_rational_ticks(
                (Fraction(count, 1) / fps) / tb, rounding
            )
            last_dur = expected_end_ticks - actual_last_out_pts

        post_argv: tuple[str, ...] = ()
        if last_dur is not None and last_dur > 0:
            # Encode to temp file inside job.temp_dir, then remux with -c:v copy -bsf:v setts
            # so Matroska BlockDuration is preserved identically on both FFmpeg 7.x and 8.x.
            # Runner times both steps inside export_ns per VEB_Fix_Order §1.2.5.
            pre_mux = job.temp_dir / f"pre_mux{job.output_path.suffix}"
            argv_list.extend(["-c:v", plan.output.codec, str(pre_mux)])
            post_argv = (
                self._ffmpeg,
                "-nostdin",
                "-v",
                "error",
                "-y",
                "-copyts",
                "-i",
                str(pre_mux),
                "-c:v",
                "copy",
                "-bsf:v",
                f"setts=duration=if(eq(N\\,{last_idx})\\,{last_dur}\\,DURATION)",
                str(job.output_path),
            )
        else:
            argv_list.extend(["-c:v", plan.output.codec, str(job.output_path)])
        return CommandSpec(
            argv=tuple(argv_list),
            expected_output_path=job.output_path,
            cwd=job.workdir,
            post_argv=post_argv,
        )

    def cleanup(self, job: PreparedJob) -> CleanupReport:
        removed: list[str] = []
        if job.temp_dir.exists():
            shutil.rmtree(job.temp_dir)
            removed.append(str(job.temp_dir))
        preserved = [str(job.output_path)] if job.output_path.exists() else []
        return CleanupReport(
            removed_paths=tuple(removed),
            preserved_paths=tuple(preserved),
        )

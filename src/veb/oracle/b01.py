"""B01 independent rational timing oracle (zero imports from execution adapters)."""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction

from veb.contracts.b01 import B01ScenarioPlan
from veb.fixtures.frame_id import round_rational_ticks


@dataclass(frozen=True)
class B01StreamOracle:
    scenario_id: str
    width: int
    height: int
    fps: Fraction
    frame_count: int
    codec: str
    pixel_format: str
    color_primaries: str
    color_trc: str
    colorspace: str
    color_range: str
    sar: str
    audio: bool
    expected_video_stream_count: int
    allow_attached_pic: bool
    pts_origin: int
    pts_rounding: str
    pts_tolerance_ticks: int
    end_time_tolerance_ticks: int
    require_vmaf: bool
    min_ssim_mean: float | None
    max_color_patch_delta: float

    @property
    def source_duration_s(self) -> Fraction:
        return Fraction(self.frame_count, 1) / self.fps

    def expected_pts_at(self, frame_index: int, *, output_time_base: Fraction) -> int:
        if frame_index < 0 or frame_index >= self.frame_count:
            raise IndexError(f"frame_index {frame_index} out of [0, {self.frame_count})")
        exact_s = Fraction(frame_index, 1) / self.fps
        return self.pts_origin + round_rational_ticks(exact_s / output_time_base, self.pts_rounding)

    def expected_end_ticks(self, *, output_time_base: Fraction) -> int:
        exact_s = Fraction(self.frame_count, 1) / self.fps
        return self.pts_origin + round_rational_ticks(exact_s / output_time_base, self.pts_rounding)


def compute_b01_oracle(plan: B01ScenarioPlan, *, role: str = "output") -> B01StreamOracle:
    codec = "ffv1" if role == "source" else plan.output.codec
    if codec == "libx264":
        codec = "h264"
    return B01StreamOracle(
        scenario_id=plan.id,
        width=plan.input.width,
        height=plan.input.height,
        fps=plan.input.fps,
        frame_count=plan.expect.count,
        codec=codec,
        pixel_format=plan.output.pixel_format,
        color_primaries=plan.output.color_primaries,
        color_trc=plan.output.color_trc,
        colorspace=plan.output.colorspace,
        color_range=plan.output.color_range,
        sar=plan.output.sar,
        audio=plan.output.audio,
        expected_video_stream_count=plan.output.video_stream_count,
        allow_attached_pic=plan.output.allow_attached_pic,
        pts_origin=plan.expect.pts_origin,
        pts_rounding=plan.expect.pts_rounding,
        pts_tolerance_ticks=plan.expect.pts_tolerance_ticks,
        end_time_tolerance_ticks=plan.expect.end_time_tolerance_ticks,
        require_vmaf=plan.expect.require_vmaf,
        min_ssim_mean=plan.expect.min_ssim_mean,
        max_color_patch_delta=plan.expect.max_color_patch_delta,
    )

"""Independent B04 Korean subtitle oracle (never imports any engine adapter)."""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

from veb.contracts.b04 import B04ScenarioPlan, B04SubtitleEvent, resolve_b04_font_path
from veb.fixtures.b04_font import LoadedB04Font, RenderedTextLayout, load_b04_font, render_subtitle_layout
from veb.fixtures.frame_id import round_rational_ticks


@dataclass(frozen=True)
class B04EventOracle:
    event: B04SubtitleEvent
    layout: RenderedTextLayout
    pre_start_frame: int | None
    start_frame: int
    mid_frame: int
    last_frame: int
    post_end_frame: int | None


@dataclass(frozen=True)
class B04StreamOracle:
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
    timing_tolerance_frames: int
    position_tolerance_px: int
    min_char_iou: float
    min_font_iou: float
    font: LoadedB04Font
    events: tuple[B04EventOracle, ...]

    def expected_pts_at(self, frame_idx: int, output_tb: Fraction) -> int:
        exact = Fraction(self.pts_origin) + (Fraction(frame_idx) / self.fps) / output_tb
        return round_rational_ticks(exact, self.pts_rounding)

    def expected_end_ticks(self, output_tb: Fraction) -> int:
        exact = Fraction(self.pts_origin) + (Fraction(self.frame_count) / self.fps) / output_tb
        return round_rational_ticks(exact, self.pts_rounding)

    def active_events_at(self, frame_idx: int) -> tuple[B04EventOracle, ...]:
        return tuple(ev for ev in self.events if ev.start_frame <= frame_idx < ev.event.end_frame)


def compute_b04_oracle(plan: B04ScenarioPlan, *, base_dir: Path | None = None) -> B04StreamOracle:
    """Compute independent expected subtitle layouts, tight bboxes, char masks, and boundary frames."""
    font_path = resolve_b04_font_path(plan.font.path, base_dir=base_dir)
    font = load_b04_font(font_path, expected_sha256=plan.font.sha256)
    ev_oracles: list[B04EventOracle] = []
    for ev in plan.render_op.events:
        layout = render_subtitle_layout(
            ev.text_nfc,
            font,
            origin_x=ev.x,
            origin_y=ev.y,
            scale=plan.font.scale,
            char_spacing=plan.font.char_spacing,
            line_spacing=plan.font.line_spacing,
            normalization=plan.font.normalization,
        )
        pre = (ev.start_frame - 1) if ev.start_frame > 0 else None
        post = ev.end_frame if ev.end_frame < plan.input.frames else None
        mid = (ev.start_frame + ev.end_frame - 1) // 2
        ev_oracles.append(
            B04EventOracle(
                event=ev,
                layout=layout,
                pre_start_frame=pre,
                start_frame=ev.start_frame,
                mid_frame=mid,
                last_frame=ev.end_frame - 1,
                post_end_frame=post,
            )
        )
    return B04StreamOracle(
        width=plan.input.width,
        height=plan.input.height,
        fps=plan.input.fps,
        frame_count=plan.input.frames,
        codec=plan.output.codec,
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
        timing_tolerance_frames=plan.expect.timing_tolerance_frames,
        position_tolerance_px=plan.expect.position_tolerance_px,
        min_char_iou=plan.expect.min_char_iou,
        min_font_iou=plan.expect.min_font_iou,
        font=font,
        events=tuple(ev_oracles),
    )

"""B03 independent mathematical oracle for multi-clip concatenation (CFR, AV, and VFR).

Computes expected (clip_id, local_index), rational global PTS, display end-time,
9+ join boundary descriptors, and audio pulse sample indices purely from the
B03ScenarioPlan without importing any execution adapter or external expected-vector file.
"""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction

from veb.contracts.b03 import B03AudioSpec, B03ScenarioPlan
from veb.fixtures.frame_id import round_rational_ticks


@dataclass(frozen=True)
class B03JoinPoint:
    boundary_index: int  # 1-based join index
    first_global: int
    left_clip_id: int
    left_local_index: int
    right_clip_id: int
    right_local_index: int
    audio_sample: int | None
    expected_right_pts_ticks: int


@dataclass(frozen=True)
class B03AudioPulse:
    order_position: int
    clip_id: int
    start_sample: int
    length_samples: int
    amplitude: int


@dataclass(frozen=True)
class B03ConcatOracle:
    scenario_id: str
    timing_mode: str
    width: int
    height: int
    fps: Fraction
    codec: str
    pixel_format: str
    audio: bool
    audio_spec: B03AudioSpec | None
    expected_video_stream_count: int
    allow_attached_pic: bool
    pts_origin: int
    pts_time_base: Fraction
    pts_rounding: str
    pts_tolerance_ticks: int
    end_time_tolerance_ticks: int
    pixel_error: int
    audio_pcm_tolerance: int
    audio_pts_tolerance_ticks: int
    total_frames: int
    total_audio_samples: int | None
    expected_end_ticks: int
    joins: tuple[B03JoinPoint, ...]
    audio_pulses: tuple[B03AudioPulse, ...]
    _frame_identities: tuple[tuple[int, int], ...]  # (clip_id, local_index)
    _vfr_global_pts_ticks: tuple[int, ...] | None = None

    @property
    def frame_byte_size(self) -> int:
        return self.width * self.height

    def expected_identity_at(self, global_index: int) -> tuple[int, int]:
        return self._frame_identities[global_index]

    def expected_pts_at(self, global_index: int) -> int:
        if global_index < 0 or global_index >= self.total_frames:
            raise IndexError(f"global_index {global_index} out of [0, {self.total_frames})")
        if self.timing_mode == "vfr":
            assert self._vfr_global_pts_ticks is not None
            return self._vfr_global_pts_ticks[global_index]
        exact_s = Fraction(global_index, 1) / self.fps
        return self.pts_origin + round_rational_ticks(exact_s / self.pts_time_base, self.pts_rounding)


def compute_b03_oracle(plan: B03ScenarioPlan) -> B03ConcatOracle:
    """Compute complete independent B03 oracle for CFR video, AV, or VFR concatenation."""
    order = plan.concat_op.order
    identities: list[tuple[int, int]] = []
    vfr_pts: list[int] = []
    pulses: list[B03AudioPulse] = []
    joins: list[B03JoinPoint] = []

    spf = plan.audio_spec.samples_per_frame if plan.audio_spec is not None else 1600
    global_cursor = 0
    vfr_clock = plan.expect.pts_origin

    for ord_idx, cid in enumerate(order):
        clip = plan.clip_by_id(cid)
        if ord_idx > 0:
            prev_cid, prev_local = identities[-1]
            right_pts = (
                vfr_clock
                if plan.timing_mode == "vfr"
                else plan.expect.pts_origin
                + round_rational_ticks((Fraction(global_cursor, 1) / plan.fps) / plan.expect.pts_time_base, plan.expect.pts_rounding)
            )
            joins.append(
                B03JoinPoint(
                    boundary_index=ord_idx,
                    first_global=global_cursor,
                    left_clip_id=prev_cid,
                    left_local_index=prev_local,
                    right_clip_id=cid,
                    right_local_index=0,
                    audio_sample=global_cursor * spf,
                    expected_right_pts_ticks=right_pts,
                )
            )

        if plan.audio_spec is not None:
            pulses.append(
                B03AudioPulse(
                    order_position=ord_idx,
                    clip_id=cid,
                    start_sample=global_cursor * spf,
                    length_samples=plan.audio_spec.pulse_samples,
                    amplitude=plan.audio_spec.pulse_step_amplitude * (cid + 1),
                )
            )

        if plan.timing_mode == "vfr":
            assert len(clip.vfr_durations_ticks) == clip.frames
            for local_idx in range(clip.frames):
                identities.append((cid, local_idx))
                vfr_pts.append(vfr_clock)
                vfr_clock += clip.vfr_durations_ticks[local_idx]
        else:
            for local_idx in range(clip.frames):
                identities.append((cid, local_idx))

        global_cursor += clip.frames

    total_frames = len(identities)
    if plan.timing_mode == "vfr":
        expected_end = vfr_clock
    else:
        exact_end_s = Fraction(total_frames, 1) / plan.fps
        expected_end = plan.expect.pts_origin + round_rational_ticks(
            exact_end_s / plan.expect.pts_time_base, plan.expect.pts_rounding
        )

    return B03ConcatOracle(
        scenario_id=plan.id,
        timing_mode=plan.timing_mode,
        width=plan.width,
        height=plan.height,
        fps=plan.fps,
        codec=plan.output.codec,
        pixel_format=plan.output.pixel_format,
        audio=plan.output.audio,
        audio_spec=plan.audio_spec,
        expected_video_stream_count=plan.output.video_stream_count,
        allow_attached_pic=plan.output.allow_attached_pic,
        pts_origin=plan.expect.pts_origin,
        pts_time_base=plan.expect.pts_time_base,
        pts_rounding=plan.expect.pts_rounding,
        pts_tolerance_ticks=plan.expect.pts_tolerance_ticks,
        end_time_tolerance_ticks=plan.expect.end_time_tolerance_ticks,
        pixel_error=plan.expect.pixel_error,
        audio_pcm_tolerance=plan.expect.audio_pcm_tolerance,
        audio_pts_tolerance_ticks=plan.expect.audio_pts_tolerance_ticks,
        total_frames=total_frames,
        total_audio_samples=(total_frames * spf if plan.output.audio and plan.audio_spec else None),
        expected_end_ticks=expected_end,
        joins=tuple(joins),
        audio_pulses=tuple(pulses),
        _frame_identities=tuple(identities),
        _vfr_global_pts_ticks=tuple(vfr_pts) if plan.timing_mode == "vfr" else None,
    )

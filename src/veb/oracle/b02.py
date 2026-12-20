"""T03/P0-A/P1-E Independent O(1)-memory mathematical oracle for frame IDs, rational PTS, and display end-time.

Computes expected frame identities, presentation timestamps, and exclusive display
end-times lazily on demand from the ScenarioPlan specification using exact rational
arithmetic (fractions.Fraction), without storing per-frame pixel or metadata arrays
in memory.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction
from typing import overload

from veb.contracts import ScenarioPlan
from veb.fixtures.frame_id import round_rational_ticks


@dataclass(frozen=True)
class ExpectedFrame:
    output_index: int
    frame_id: int
    source_time_s: Fraction
    output_time_s: Fraction
    expected_pts: int


class _LazyExpectedFrames(Sequence[ExpectedFrame]):
    """O(1)-memory read-only Sequence view computing ExpectedFrame on demand."""

    __slots__ = ("_oracle",)

    def __init__(self, oracle: FrameStreamOracle) -> None:
        self._oracle = oracle

    def __len__(self) -> int:
        return self._oracle.frame_count

    @overload
    def __getitem__(self, index: int) -> ExpectedFrame: ...

    @overload
    def __getitem__(self, index: slice) -> tuple[ExpectedFrame, ...]: ...

    def __getitem__(self, index: int | slice) -> ExpectedFrame | tuple[ExpectedFrame, ...]:
        if isinstance(index, slice):
            return tuple(
                self._oracle.expected_frame_at(i)
                for i in range(*index.indices(self._oracle.frame_count))
            )
        n = self._oracle.frame_count
        if index < 0:
            index += n
        if index < 0 or index >= n:
            raise IndexError(f"ExpectedFrame index out of range: {index}")
        return self._oracle.expected_frame_at(index)


@dataclass(frozen=True)
class FrameStreamOracle:
    scenario_id: str
    role: str  # "source" or "output"
    width: int
    height: int
    fps: Fraction
    codec: str
    pixel_format: str
    audio: bool
    pts_origin: int
    pts_time_base: Fraction
    pts_rounding: str
    pts_tolerance_ticks: int
    pixel_error: int
    frame_count: int
    start_frame_id: int = 0
    expected_video_stream_count: int = 1
    allow_attached_pic: bool = False
    timing_mode: str = "cfr"
    expected_end_ticks: int | None = None
    end_time_tolerance_ticks: int = 0
    end_time_basis_missing_reason: str | None = None
    end_time_contract_version: str = "display_end_v1"
    _vfr_source_pts_slice: tuple[int, ...] | None = None
    _vfr_start_pts: int = 0
    _vfr_src_tb: Fraction | None = None

    @property
    def frame_byte_size(self) -> int:
        return self.width * self.height

    @property
    def id_bytes(self) -> int:
        max_id = self.start_frame_id + max(0, self.frame_count - 1)
        return 2 if max_id <= 65535 else 4

    def expected_frame_id_at(self, index: int) -> int:
        if index < 0 or index >= self.frame_count:
            raise IndexError(f"frame index {index} out of range [0, {self.frame_count})")
        return self.start_frame_id + index

    def expected_pts_at(self, index: int) -> int:
        if index < 0 or index >= self.frame_count:
            raise IndexError(f"frame index {index} out of range [0, {self.frame_count})")
        if self.timing_mode == "vfr":
            assert self._vfr_source_pts_slice is not None
            src_tb = self._vfr_src_tb or self.pts_time_base
            delta_src = self._vfr_source_pts_slice[index] - self._vfr_start_pts
            return self.pts_origin + _convert_tick_delta(
                delta_src, src_tb, self.pts_time_base, self.pts_rounding
            )
        return expected_pts_ticks(
            index, self.fps, self.pts_time_base, self.pts_rounding, origin_ticks=self.pts_origin
        )

    def expected_frame_at(self, index: int) -> ExpectedFrame:
        fid = self.expected_frame_id_at(index)
        pts = self.expected_pts_at(index)
        if self.timing_mode == "vfr":
            assert self._vfr_source_pts_slice is not None
            src_tb = self._vfr_src_tb or self.pts_time_base
            src_t = Fraction(self._vfr_source_pts_slice[index], 1) * src_tb
            out_t = Fraction(self._vfr_source_pts_slice[index] - self._vfr_start_pts, 1) * src_tb
        else:
            src_t = Fraction(fid, 1) / self.fps
            out_t = Fraction(index, 1) / self.fps
        return ExpectedFrame(
            output_index=index,
            frame_id=fid,
            source_time_s=src_t,
            output_time_s=out_t,
            expected_pts=pts,
        )

    @property
    def frames(self) -> Sequence[ExpectedFrame]:
        return _LazyExpectedFrames(self)

    @property
    def expected_last_duration_ticks(self) -> int | None:
        if self.expected_end_ticks is None or self.frame_count <= 0:
            return None
        return self.expected_end_ticks - self.expected_pts_at(self.frame_count - 1)


def expected_pts_ticks(
    frame_index: int,
    fps: Fraction,
    time_base: Fraction,
    rounding: str,
    origin_ticks: int = 0,
) -> int:
    """Compute exact CFR presentation timestamp in container time_base ticks."""
    if frame_index < 0:
        raise ValueError(f"frame_index must be >= 0, got {frame_index}")
    exact_time_s = Fraction(frame_index, 1) / fps
    exact_ticks = exact_time_s / time_base
    return origin_ticks + round_rational_ticks(exact_ticks, rounding)


def expected_cfr_end_ticks(
    frame_count: int,
    fps: Fraction,
    time_base: Fraction,
    rounding: str,
    origin_ticks: int = 0,
) -> int:
    """Compute exact CFR display end-time: origin + round((end_exclusive - start) / fps / time_base).

    Never accumulates per-frame rounded durations.
    """
    if frame_count <= 0:
        raise ValueError(f"frame_count must be > 0, got {frame_count}")
    exact_duration_s = Fraction(frame_count, 1) / fps
    exact_ticks = exact_duration_s / time_base
    return origin_ticks + round_rational_ticks(exact_ticks, rounding)


def _convert_tick_delta(
    delta_src_ticks: int,
    src_tb: Fraction,
    dst_tb: Fraction,
    rounding: str,
) -> int:
    """Convert a tick delta across time bases via exact rational seconds."""
    if src_tb == dst_tb:
        return delta_src_ticks
    exact_s = Fraction(delta_src_ticks, 1) * src_tb
    return round_rational_ticks(exact_s / dst_tb, rounding)


def _resolve_vfr_source_end_ticks(plan: ScenarioPlan) -> tuple[int | None, str | None]:
    """Resolve the exclusive source display end boundary in source VFR time_base ticks."""
    assert plan.input.vfr_pts_ticks is not None
    if plan.input.source_end_pts_ticks is not None:
        return plan.input.source_end_pts_ticks, None
    if plan.input.last_frame_duration_ticks is not None:
        return plan.input.vfr_pts_ticks[-1] + plan.input.last_frame_duration_ticks, None
    return (
        None,
        "VFR plan reaches the last source frame without input.source_end_pts_ticks or "
        "input.last_frame_duration_ticks; cannot verify display end-time without guessing.",
    )


def compute_source_oracle(plan: ScenarioPlan) -> FrameStreamOracle:
    """Compute O(1)-memory lazy oracle for the entire source fixture [0, input.frames)."""
    fps = plan.input.fps
    dst_tb = plan.expect.pts_time_base
    src_tb = plan.input.vfr_time_base or dst_tb
    rounding = plan.expect.pts_rounding
    end_tol = plan.expect.effective_end_time_tolerance_ticks

    if plan.input.timing_mode == "vfr":
        assert plan.input.vfr_pts_ticks is not None
        src_end_ticks, missing_reason = _resolve_vfr_source_end_ticks(plan)
        expected_end = (
            _convert_tick_delta(src_end_ticks, src_tb, dst_tb, rounding)
            if src_end_ticks is not None
            else None
        )
        return FrameStreamOracle(
            scenario_id=plan.id,
            role="source",
            width=plan.input.width,
            height=plan.input.height,
            fps=fps,
            codec=plan.output.codec,
            pixel_format=plan.output.pixel_format,
            audio=plan.output.audio,
            pts_origin=0,
            pts_time_base=dst_tb,
            pts_rounding=rounding,
            pts_tolerance_ticks=plan.expect.pts_tolerance_ticks,
            pixel_error=plan.expect.pixel_error,
            frame_count=plan.input.frames,
            start_frame_id=0,
            expected_video_stream_count=plan.output.video_stream_count,
            allow_attached_pic=plan.output.allow_attached_pic,
            timing_mode="vfr",
            expected_end_ticks=expected_end,
            end_time_tolerance_ticks=end_tol,
            end_time_basis_missing_reason=missing_reason,
            _vfr_source_pts_slice=plan.input.vfr_pts_ticks,
            _vfr_start_pts=0,
            _vfr_src_tb=src_tb,
        )

    expected_end_cfr = expected_cfr_end_ticks(
        plan.input.frames, fps, dst_tb, rounding, origin_ticks=0
    )
    return FrameStreamOracle(
        scenario_id=plan.id,
        role="source",
        width=plan.input.width,
        height=plan.input.height,
        fps=fps,
        codec=plan.output.codec,
        pixel_format=plan.output.pixel_format,
        audio=plan.output.audio,
        pts_origin=0,
        pts_time_base=dst_tb,
        pts_rounding=rounding,
        pts_tolerance_ticks=plan.expect.pts_tolerance_ticks,
        pixel_error=plan.expect.pixel_error,
        frame_count=plan.input.frames,
        start_frame_id=0,
        expected_video_stream_count=plan.output.video_stream_count,
        allow_attached_pic=plan.output.allow_attached_pic,
        timing_mode="cfr",
        expected_end_ticks=expected_end_cfr,
        end_time_tolerance_ticks=end_tol,
    )


def compute_output_oracle(plan: ScenarioPlan) -> FrameStreamOracle:
    """Compute O(1)-memory lazy oracle for the post-operation output of a ScenarioPlan."""
    trim = plan.trim_op
    fps = plan.input.fps
    dst_tb = plan.expect.pts_time_base
    src_tb = plan.input.vfr_time_base or dst_tb
    rounding = plan.expect.pts_rounding
    origin = plan.expect.pts_origin
    count = trim.end_exclusive - trim.start
    end_tol = plan.expect.effective_end_time_tolerance_ticks

    if plan.input.timing_mode == "vfr":
        assert plan.input.vfr_pts_ticks is not None
        start_pts = plan.input.vfr_pts_ticks[trim.start]
        pts_slice = plan.input.vfr_pts_ticks[trim.start : trim.end_exclusive]
        if trim.end_exclusive < plan.input.frames:
            end_delta_src = plan.input.vfr_pts_ticks[trim.end_exclusive] - start_pts
            expected_end: int | None = origin + _convert_tick_delta(
                end_delta_src, src_tb, dst_tb, rounding
            )
            missing_reason: str | None = None
        else:
            src_end_ticks, missing_reason = _resolve_vfr_source_end_ticks(plan)
            expected_end = (
                origin + _convert_tick_delta(src_end_ticks - start_pts, src_tb, dst_tb, rounding)
                if src_end_ticks is not None
                else None
            )

        return FrameStreamOracle(
            scenario_id=plan.id,
            role="output",
            width=plan.input.width,
            height=plan.input.height,
            fps=fps,
            codec=plan.output.codec,
            pixel_format=plan.output.pixel_format,
            audio=plan.output.audio,
            pts_origin=origin,
            pts_time_base=dst_tb,
            pts_rounding=rounding,
            pts_tolerance_ticks=plan.expect.pts_tolerance_ticks,
            pixel_error=plan.expect.pixel_error,
            frame_count=count,
            start_frame_id=trim.start,
            expected_video_stream_count=plan.output.video_stream_count,
            allow_attached_pic=plan.output.allow_attached_pic,
            timing_mode="vfr",
            expected_end_ticks=expected_end,
            end_time_tolerance_ticks=end_tol,
            end_time_basis_missing_reason=missing_reason,
            _vfr_source_pts_slice=pts_slice,
            _vfr_start_pts=start_pts,
            _vfr_src_tb=src_tb,
        )

    expected_end_cfr = expected_cfr_end_ticks(count, fps, dst_tb, rounding, origin_ticks=origin)
    return FrameStreamOracle(
        scenario_id=plan.id,
        role="output",
        width=plan.input.width,
        height=plan.input.height,
        fps=fps,
        codec=plan.output.codec,
        pixel_format=plan.output.pixel_format,
        audio=plan.output.audio,
        pts_origin=origin,
        pts_time_base=dst_tb,
        pts_rounding=rounding,
        pts_tolerance_ticks=plan.expect.pts_tolerance_ticks,
        pixel_error=plan.expect.pixel_error,
        frame_count=count,
        start_frame_id=trim.start,
        expected_video_stream_count=plan.output.video_stream_count,
        allow_attached_pic=plan.output.allow_attached_pic,
        timing_mode="cfr",
        expected_end_ticks=expected_end_cfr,
        end_time_tolerance_ticks=end_tol,
    )

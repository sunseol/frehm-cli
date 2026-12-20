"""Exact rational timebase math and CFR/VFR source PTS frame selection (FFmpeg-free)."""

from __future__ import annotations

import bisect
from fractions import Fraction
from typing import Any, Sequence

from frehm.errors import FrehmError


def parse_rational(value: Any, *, field_name: str = "time") -> Fraction:
    """Parse int, [num, den], 'num/den', or float into an exact Fraction."""
    if isinstance(value, Fraction):
        return value
    if isinstance(value, bool):
        raise FrehmError("FREHM_E_SCHEMA_INVALID", f"{field_name} cannot be boolean")
    if isinstance(value, int):
        return Fraction(value, 1)
    if isinstance(value, (list, tuple)) and len(value) == 2:
        num, den = value
        if isinstance(num, bool) or isinstance(den, bool) or not isinstance(num, int) or not isinstance(den, int):
            raise FrehmError("FREHM_E_SCHEMA_INVALID", f"{field_name} rational pair must contain integers")
        if den <= 0:
            raise FrehmError("FREHM_E_SCHEMA_INVALID", f"{field_name} denominator must be > 0")
        return Fraction(num, den)
    if isinstance(value, str) and "/" in value:
        parts = value.split("/", 1)
        try:
            num, den = int(parts[0].strip()), int(parts[1].strip())
        except ValueError as exc:
            raise FrehmError("FREHM_E_SCHEMA_INVALID", f"Invalid rational string for {field_name}: {value!r}") from exc
        if den <= 0:
            raise FrehmError("FREHM_E_SCHEMA_INVALID", f"{field_name} denominator must be > 0")
        return Fraction(num, den)
    if isinstance(value, float):
        return Fraction(value).limit_denominator(1_000_000)
    raise FrehmError("FREHM_E_SCHEMA_INVALID", f"Unsupported rational value for {field_name}: {value!r}")


def round_half_away_from_zero(val: Fraction) -> int:
    """Deterministic half-away-from-zero integer rounding on exact Fraction."""
    if val >= 0:
        return int(val + Fraction(1, 2))
    return -int((-val) + Fraction(1, 2))


class RationalTime:
    """Exact rational timeline clock for frame <-> seconds <-> audio sample conversions."""

    def __init__(self, fps: Fraction) -> None:
        if fps <= 0:
            raise FrehmError("FREHM_E_SCHEMA_INVALID", f"FPS must be > 0, got {fps}")
        self.fps = fps

    def frame_to_seconds(self, frame_index: int) -> Fraction:
        return Fraction(frame_index, 1) / self.fps

    def seconds_to_frame(self, seconds: Fraction) -> int:
        return round_half_away_from_zero(seconds * self.fps)

    def frame_to_audio_sample(self, frame_index: int, sample_rate: int) -> int:
        return round_half_away_from_zero(self.frame_to_seconds(frame_index) * Fraction(sample_rate, 1))

    def frame_to_pts_ticks(self, frame_index: int, time_base: Fraction, origin: int = 0) -> int:
        return origin + round_half_away_from_zero(self.frame_to_seconds(frame_index) / time_base)


def select_vfr_source_frame(
    pts_ticks: Sequence[int],
    time_base: Fraction,
    target_seconds: Fraction,
) -> int:
    """Select the exact source frame index active at target_seconds from a VFR PTS table.

    Uses the largest frame index i such that pts_ticks[i] * time_base <= target_seconds,
    clamped to [0, len(pts_ticks) - 1]. Exact rational arithmetic with zero float drift.
    """
    if not pts_ticks:
        raise FrehmError("FREHM_E_INVALID_RANGE", "VFR PTS table is empty")
    if target_seconds <= Fraction(pts_ticks[0], 1) * time_base:
        return 0
    # Convert target_seconds to exact rational ticks in source time_base
    target_ticks_exact = target_seconds / time_base
    # Find largest index with pts_ticks[i] <= target_ticks_exact
    # floor(target_ticks_exact) is exact since pts_ticks are integers
    target_floor = target_ticks_exact.numerator // target_ticks_exact.denominator
    idx = bisect.bisect_right(pts_ticks, target_floor) - 1
    return max(0, min(len(pts_ticks) - 1, idx))


def select_source_frame_index(
    *,
    local_timeline_frame: int,
    timeline_fps: Fraction,
    source_in_frame: int = 0,
    source_out_frame: int | None = None,
    source_in_phase_frames: Fraction = Fraction(0, 1),
    source_in_sec: Fraction | None = None,
    source_out_sec: Fraction | None = None,
    speed: Any = 1.0,
    source_fps: Fraction = Fraction(30, 1),
    source_frame_count: int = 1,
    source_vfr_pts: Sequence[int] | None = None,
    source_time_base: Fraction | None = None,
) -> int:
    """Map a clip's local output frame index to an exact source frame index (CFR or VFR, arbitrary rational speed)."""
    speed_frac = parse_rational(speed, field_name="speed")
    if speed_frac <= 0:
        raise FrehmError("FREHM_E_INVALID_RANGE", f"Clip speed must be > 0, got {speed}")

    local_sec = (Fraction(local_timeline_frame, 1) / timeline_fps) * speed_frac

    if source_vfr_pts and source_time_base is not None:
        if source_in_sec is not None:
            base_sec = source_in_sec
        else:
            base_idx = max(0, min(len(source_vfr_pts) - 1, source_in_frame))
            base_sec = Fraction(source_vfr_pts[base_idx], 1) * source_time_base
            if source_in_phase_frames != 0:
                base_sec = base_sec + (source_in_phase_frames / source_fps)
        target_sec = base_sec + local_sec
        if source_out_sec is not None and target_sec >= source_out_sec:
            # Clamp strictly before source_out_sec
            eps = Fraction(1, 1_000_000)
            target_sec = max(base_sec, source_out_sec - eps)
        idx = select_vfr_source_frame(source_vfr_pts, source_time_base, target_sec)
    else:
        if source_in_sec is not None:
            exact = (source_in_sec + local_sec) * source_fps
        else:
            exact = Fraction(source_in_frame, 1) + source_in_phase_frames + local_sec * source_fps
        idx = exact.numerator // exact.denominator

    if source_out_frame is not None:
        hi = min(source_out_frame - 1, source_frame_count - 1)
    elif source_out_sec is not None and not (source_vfr_pts and source_time_base is not None):
        hi_exact = source_out_sec * source_fps
        hi_f = hi_exact.numerator // hi_exact.denominator
        if hi_exact.numerator % hi_exact.denominator == 0:
            hi_f -= 1
        hi = min(hi_f, source_frame_count - 1)
    else:
        hi = source_frame_count - 1

    lo = max(0, min(source_in_frame, hi)) if source_in_sec is None else 0
    return max(lo, min(hi, idx))

"""T12 Built-in random challenge generators for B02_CFR and B02_VFR."""

from __future__ import annotations

import random
from fractions import Fraction
from typing import Any

from veb.challenges.registry import register_challenge_generator

_CFR_RESOLUTIONS = ((32, 32), (48, 32), (64, 48), (64, 64), (80, 48), (96, 64))
_CFR_FPS_CHOICES = ((24, 1), (25, 1), (30, 1), (50, 1), (60, 1))
_VFR_RESOLUTIONS = ((32, 32), (48, 32), (64, 64), (80, 48))


@register_challenge_generator(
    "B02_CFR",
    version="1.0.0",
    description="Randomized CFR frame-exact trim scenarios across resolutions, FPS, and trim spans",
)
def _generate_b02_cfr(rng: random.Random, master_seed: int, index: int) -> dict[str, Any]:
    width, height = rng.choice(_CFR_RESOLUTIONS)
    fps_num, fps_den = rng.choice(_CFR_FPS_CHOICES)
    frames = rng.randint(60, 200)

    # Include edge-case cuts (start=0 or end=frames or single-frame) probabilistically
    mode = rng.randrange(4)
    if mode == 0:
        start = 0
        end_exclusive = rng.randint(1, frames // 2)
    elif mode == 1:
        start = rng.randint(frames // 2, frames - 1)
        end_exclusive = frames
    else:
        start = rng.randint(1, frames - 2)
        end_exclusive = rng.randint(start + 1, frames)

    # Pre-register mathematical Matroska 1ms quantization tolerance before execution:
    # 0 ticks when boundary aligns on an exact integer ms boundary, 1 tick otherwise.
    tb = Fraction(1, 1000)
    fps_frac = Fraction(fps_num, fps_den)
    start_ticks = Fraction(start, 1) / fps_frac / tb
    count_ticks = Fraction(end_exclusive - start, 1) / fps_frac / tb
    pts_tolerance = 0 if start_ticks.denominator == 1 else 1
    end_time_tolerance = 0 if (pts_tolerance == 0 and count_ticks.denominator == 1) else 1

    seed_tag = abs(master_seed) % 10_000_000
    case_id = f"RND-B02CFR-{seed_tag}-{index:02d}"
    fixture_id = f"rnd-b02cfr-{seed_tag}-{index:02d}"

    return {
        "schema_version": "1.0",
        "id": case_id,
        "layer": "L2",
        "fixture_id": fixture_id,
        "input": {
            "width": width,
            "height": height,
            "fps": [fps_num, fps_den],
            "frames": frames,
            "timing_mode": "cfr",
        },
        "ops": [
            {
                "op": "trim",
                "start": start,
                "end_exclusive": end_exclusive,
            }
        ],
        "output": {
            "container": "matroska",
            "codec": "ffv1",
            "pixel_format": "gray",
            "audio": False,
        },
        "expect": {
            "first_id": start,
            "last_id": end_exclusive - 1,
            "count": end_exclusive - start,
            "pts_origin": 0,
            "pts_time_base": [1, 1000],
            "pts_rounding": "half_away_from_zero",
            "pts_tolerance_ticks": pts_tolerance,
            "end_time_tolerance_ticks": end_time_tolerance,
            "pixel_error": 0,
        },
        "timeout_s": 30,
        "required": True,
    }


@register_challenge_generator(
    "B02_VFR",
    version="1.0.0",
    description="Randomized non-uniform VFR frame-exact trim scenarios defeating average-FPS shortcuts",
)
def _generate_b02_vfr(rng: random.Random, master_seed: int, index: int) -> dict[str, Any]:
    width, height = rng.choice(_VFR_RESOLUTIONS)
    frames = rng.randint(60, 160)

    # Build multi-regime non-uniform frame intervals (16ms..95ms)
    regime_count = rng.randint(3, 5)
    regime_deltas = [rng.randint(16, 95) for _ in range(regime_count)]
    # Guarantee at least two distinct regimes so average FPS never matches true VFR
    if len(set(regime_deltas)) < 2:
        regime_deltas[-1] = regime_deltas[0] + 27

    pts = [0]
    seg_len = max(1, (frames - 1) // regime_count)
    for i in range(frames - 1):
        regime_idx = min(regime_count - 1, i // seg_len)
        base_delta = regime_deltas[regime_idx]
        jitter = rng.randint(-3, 3)
        delta = max(10, base_delta + jitter)
        pts.append(pts[-1] + delta)

    start = rng.randint(5, frames // 2)
    end_exclusive = rng.randint(start + 10, frames)
    source_end_pts = pts[-1] + max(10, regime_deltas[-1])

    seed_tag = abs(master_seed) % 10_000_000
    case_id = f"RND-B02VFR-{seed_tag}-{index:02d}"
    fixture_id = f"rnd-b02vfr-{seed_tag}-{index:02d}"

    return {
        "schema_version": "1.0",
        "id": case_id,
        "layer": "L2",
        "fixture_id": fixture_id,
        "input": {
            "width": width,
            "height": height,
            "fps": [30, 1],
            "frames": frames,
            "timing_mode": "vfr",
            "vfr_pts_ticks": pts,
            "source_end_pts_ticks": source_end_pts,
        },
        "ops": [
            {
                "op": "trim",
                "start": start,
                "end_exclusive": end_exclusive,
            }
        ],
        "output": {
            "container": "matroska",
            "codec": "ffv1",
            "pixel_format": "gray",
            "audio": False,
        },
        "expect": {
            "first_id": start,
            "last_id": end_exclusive - 1,
            "count": end_exclusive - start,
            "pts_origin": 0,
            "pts_time_base": [1, 1000],
            "pts_rounding": "half_away_from_zero",
            "pts_tolerance_ticks": 0,
            "pixel_error": 0,
        },
        "timeout_s": 30,
        "required": True,
    }

"""Deterministic seeded B03 10-clip concatenation generator (seeds 1701-1720 regression scale)."""

from __future__ import annotations

import random
from typing import Any

from veb.contracts.b03 import B03ScenarioPlan, validate_b03_plan


def generate_b03_seeded_plan(
    seed: int,
    *,
    timing_mode: str = "vfr",
    audio: bool = False,
    clip_count: int = 10,
) -> B03ScenarioPlan:
    """Deterministically generate a 10-clip B03 plan varying clip lengths, order, and VFR phases.

    Note: 20 seeds (1701..1720) provide regression diversity only, not statistical generalization.
    """
    rng = random.Random(seed)
    # Include short 1-frame and 2-frame edge clips alongside varied lengths
    lengths = [1, 2] + [rng.randint(3, 25) for _ in range(max(0, clip_count - 2))]
    rng.shuffle(lengths)

    clips: list[dict[str, Any]] = []
    for cid in range(clip_count):
        entry: dict[str, Any] = {
            "clip_id": cid,
            "frames": lengths[cid],
        }
        if timing_mode == "vfr":
            entry["vfr_phase"] = rng.randrange(4)
        clips.append(entry)

    order = list(range(clip_count))
    rng.shuffle(order)
    total_frames = sum(lengths[cid] for cid in order)

    raw: dict[str, Any] = {
        "schema_version": "1.0",
        "scenario_kind": "b03",
        "id": f"B03_SEED_{seed}",
        "layer": "L2",
        "fixture_id": f"b03-{timing_mode}-seed-{seed}",
        "project_id": f"veb-b03-seed-{seed}",
        "seed": seed,
        "timing_mode": timing_mode,
        "strict_input_compatibility": True,
        "input_video": {
            "width": 64,
            "height": 64,
            "fps": [30, 1],
            "pixel_format": "gray",
        },
        "clips": clips,
        "ops": [{"op": "concat", "order": order}],
        "output": {
            "container": "matroska",
            "codec": "ffv1",
            "pixel_format": "gray",
            "audio": audio,
            "video_stream_count": 1,
            "allow_attached_pic": False,
        },
        "expect": {
            "total_frames": total_frames,
            "pts_origin": 0,
            "pts_time_base": [1, 1000],
            "pts_rounding": "half_away_from_zero",
            "pts_tolerance_ticks": 0,
            "end_time_tolerance_ticks": 0,
            "pixel_error": 0,
        },
        "timeout_s": 60,
        "required": True,
    }
    if audio:
        raw["audio_spec"] = {
            "codec": "pcm_s16le",
            "sample_rate": 48000,
            "channels": 1,
            "samples_per_frame": 1600,
            "pulse_samples": 16,
            "pulse_step_amplitude": 1000,
        }
        raw["output"]["audio_codec"] = "pcm_s16le"
        raw["expect"]["total_audio_samples"] = total_frames * 1600
        raw["expect"]["audio_pcm_tolerance"] = 0
        raw["expect"]["audio_pts_tolerance_ticks"] = 1

    return validate_b03_plan(raw)

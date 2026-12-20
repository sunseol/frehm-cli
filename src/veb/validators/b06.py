"""Independent B06 audio mixing validator: gain (dB), channel separation/swap, pulse sync offset, clipping."""

from __future__ import annotations

import json
import math
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from veb.contracts.b06 import B06ScenarioPlan
from veb.fixtures.b06 import PULSE_GUARD_S
from veb.validators.b01 import _require_tool

try:
    import numpy as _np  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    _np = None


@dataclass
class B06ValidationReport:
    passed: bool
    error_codes: list[str]
    total_errors: int
    observed_samples: int
    expected_samples: int
    clipped_sample_count: int = 0
    max_sync_offset_samples: int = 0
    left_rms_db: float | None = None
    right_rms_db: float | None = None
    expected_left_rms_db: float | None = None
    expected_right_rms_db: float | None = None
    channel_separation_db: float | None = None
    first_error: dict[str, Any] | None = None
    error_samples: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "error_codes": list(self.error_codes),
            "total_errors": self.total_errors,
            "observed_samples": self.observed_samples,
            "expected_samples": self.expected_samples,
            "clipped_sample_count": self.clipped_sample_count,
            "max_sync_offset_samples": self.max_sync_offset_samples,
            "left_rms_db": self.left_rms_db,
            "right_rms_db": self.right_rms_db,
            "expected_left_rms_db": self.expected_left_rms_db,
            "expected_right_rms_db": self.expected_right_rms_db,
            "channel_separation_db": self.channel_separation_db,
            "first_error": self.first_error,
            "error_samples": self.error_samples,
        }


def _record(codes: list[str], code: str) -> None:
    if code not in codes:
        codes.append(code)


def _tone_power(samples: Any, freq_hz: float, sr: int) -> float:
    """Exact DFT magnitude-squared power at freq_hz."""
    assert _np is not None
    n = samples.size
    t = _np.arange(n, dtype=_np.float64) / float(sr)
    angle = 2.0 * math.pi * freq_hz * t
    re = float(_np.dot(samples, _np.cos(angle))) / n
    im = float(_np.dot(samples, _np.sin(angle))) / n
    return 2.0 * (re * re + im * im)


def validate_b06_output(
    plan: B06ScenarioPlan,
    media_path: Path,
    *,
    timeout_s: float = 60.0,
) -> B06ValidationReport:
    ffmpeg_path = _require_tool("ffmpeg")
    ffprobe_path = _require_tool("ffprobe")
    target = Path(media_path)
    sr = plan.input.sample_rate
    expected_samples = int(round(plan.input.duration_s * sr))

    if not target.is_file():
        err = {"code": "FAIL_MEDIA_MISSING", "message": f"Audio output missing: {target}"}
        return B06ValidationReport(
            passed=False, error_codes=["FAIL_MEDIA_MISSING"], total_errors=1,
            observed_samples=0, expected_samples=expected_samples, first_error=err, error_samples=[err],
        )

    probe = subprocess.run(
        [ffprobe_path, "-v", "error", "-show_streams", "-of", "json", str(target)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout_s,
    )
    if probe.returncode != 0:
        err = {"code": "FAIL_DECODE_ERROR", "message": probe.stderr[-300:]}
        return B06ValidationReport(
            passed=False, error_codes=["FAIL_DECODE_ERROR"], total_errors=1,
            observed_samples=0, expected_samples=expected_samples, first_error=err, error_samples=[err],
        )
    streams = json.loads(probe.stdout).get("streams", [])
    astreams = [s for s in streams if s.get("codec_type") == "audio"]
    errors: list[dict[str, Any]] = []
    codes: list[str] = []
    if len(astreams) != 1:
        err = {"code": "FAIL_AUDIO_STREAM_COUNT", "expected": 1, "observed": len(astreams)}
        errors.append(err)
        _record(codes, err["code"])
        return B06ValidationReport(
            passed=False, error_codes=codes, total_errors=len(errors),
            observed_samples=0, expected_samples=expected_samples, first_error=errors[0], error_samples=errors,
        )
    ast = astreams[0]
    if int(ast.get("sample_rate", 0)) != sr:
        err = {"code": "FAIL_AUDIO_SAMPLE_RATE", "expected": sr, "observed": ast.get("sample_rate")}
        errors.append(err)
        _record(codes, err["code"])
    if int(ast.get("channels", 0)) != 2:
        err = {"code": "FAIL_AUDIO_CHANNEL_MISMATCH", "expected_channels": 2, "observed_channels": ast.get("channels")}
        errors.append(err)
        _record(codes, err["code"])
        return B06ValidationReport(
            passed=False, error_codes=codes, total_errors=len(errors),
            observed_samples=0, expected_samples=expected_samples, first_error=errors[0], error_samples=errors,
        )

    dec = subprocess.run(
        [
            ffmpeg_path, "-nostdin", "-v", "error", "-xerror",
            "-i", str(target), "-map", "0:a:0",
            "-f", "s16le", "-acodec", "pcm_s16le", "-ac", "2", "-ar", str(sr), "-",
        ],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout_s,
    )
    if dec.returncode != 0:
        err = {"code": "FAIL_DECODE_ERROR", "message": dec.stderr.decode("utf-8", errors="replace")[-300:]}
        errors.append(err)
        _record(codes, err["code"])
        return B06ValidationReport(
            passed=False, error_codes=codes, total_errors=len(errors),
            observed_samples=0, expected_samples=expected_samples, first_error=errors[0], error_samples=errors,
        )

    assert _np is not None
    raw_i16 = _np.frombuffer(dec.stdout, dtype="<i2")
    obs_samples = raw_i16.size // 2
    left_i16 = raw_i16[0::2]
    right_i16 = raw_i16[1::2]
    left = left_i16.astype(_np.float64) / 32767.0
    right = right_i16.astype(_np.float64) / 32767.0

    # 1) Clipping detection (int16 full-scale saturation)
    clipped_count = int((_np.abs(left_i16) >= 32766).sum() + (_np.abs(right_i16) >= 32766).sum())
    if clipped_count > plan.expect.max_clipped_samples:
        err = {
            "code": "FAIL_AUDIO_CLIPPING_DETECTED",
            "clipped_sample_count": clipped_count,
            "limit": plan.expect.max_clipped_samples,
        }
        errors.append(err)
        _record(codes, err["code"])

    # 2) Channel separation & L/R swap check (on steady-state window [0.1s..0.4s])
    w0 = int(0.10 * sr)
    w1 = min(obs_samples, int(0.40 * sr))
    p_l_voice = _tone_power(left[w0:w1], plan.input.voice_freq_hz, sr)
    p_l_bgm = _tone_power(left[w0:w1], plan.input.bgm_freq_hz, sr)
    p_r_voice = _tone_power(right[w0:w1], plan.input.voice_freq_hz, sr)
    p_r_bgm = _tone_power(right[w0:w1], plan.input.bgm_freq_hz, sr)

    sep_l_db = 10.0 * math.log10((p_l_voice + 1e-12) / (p_l_bgm + 1e-12))
    sep_r_db = 10.0 * math.log10((p_r_bgm + 1e-12) / (p_r_voice + 1e-12))
    min_sep_db = min(sep_l_db, sep_r_db)

    channel_fault = False
    if min_sep_db < plan.expect.min_channel_separation_db:
        channel_fault = True
        err = {
            "code": "FAIL_AUDIO_CHANNEL_MISMATCH",
            "sep_left_db": round(sep_l_db, 2),
            "sep_right_db": round(sep_r_db, 2),
            "min_required_db": plan.expect.min_channel_separation_db,
        }
        errors.append(err)
        _record(codes, err["code"])

    # 3) Sync offset check using deterministic pulses on Left channel
    max_offset = 0
    sync_offsets: list[int] = []
    if not channel_fault:
        search_radius = int(0.25 * sr)
        v_gain_lin = 10.0 ** (plan.mix_op.voice_gain_db / 20.0)
        exp_pulse_peak = plan.input.pulse_amp * v_gain_lin
        # Quiet baseline sine peak is voice_amp * v_gain_lin; threshold sits clearly above sine peak
        peak_thresh = max(plan.input.voice_amp * v_gain_lin * 1.35, exp_pulse_peak * 0.55)
        for pt in plan.input.pulse_times_s:
            exp_idx = int(round(pt * sr))
            s0 = max(0, exp_idx - search_radius)
            s1 = min(obs_samples, exp_idx + search_radius)
            seg = left[s0:s1]
            if seg.size == 0:
                sync_offsets.append(search_radius)
                max_offset = max(max_offset, search_radius)
                continue
            local_peak_i = int(_np.argmax(seg))
            peak_val = float(seg[local_peak_i])
            if peak_val < peak_thresh:
                sync_offsets.append(search_radius)
                max_offset = max(max_offset, search_radius)
            else:
                obs_idx = s0 + local_peak_i
                off = abs(obs_idx - exp_idx)
                sync_offsets.append(off)
                max_offset = max(max_offset, off)

        if max_offset > plan.expect.max_sync_offset_samples and clipped_count <= plan.expect.max_clipped_samples:
            err = {
                "code": "FAIL_AUDIO_SYNC_MISMATCH",
                "max_sync_offset_samples": max_offset,
                "max_sync_offset_ms": round(1000.0 * max_offset / sr, 3),
                "pulse_offsets_samples": sync_offsets,
                "limit_samples": plan.expect.max_sync_offset_samples,
            }
            errors.append(err)
            _record(codes, err["code"])

    # 4) Steady-state per-channel gain check (exclude pulse guard windows on Left)
    guard_n = int(round((PULSE_GUARD_S + 0.01) * sr))
    steady_mask = _np.ones(min(obs_samples, expected_samples), dtype=bool)
    for pt in plan.input.pulse_times_s:
        c = int(round(pt * sr))
        steady_mask[max(0, c - guard_n) : min(steady_mask.size, c + guard_n)] = False
    # Also skip first 0.15s so M06 100ms delay doesn't look like gain mismatch
    steady_mask[: int(0.15 * sr)] = False

    l_rms = float(_np.sqrt(_np.mean(left[: steady_mask.size][steady_mask] ** 2)))
    r_rms = float(_np.sqrt(_np.mean(right[: steady_mask.size][steady_mask] ** 2)))
    l_db = 20.0 * math.log10(max(l_rms, 1e-12))
    r_db = 20.0 * math.log10(max(r_rms, 1e-12))

    exp_l_rms = (plan.input.voice_amp / math.sqrt(2.0)) * (10.0 ** (plan.mix_op.voice_gain_db / 20.0))
    exp_r_rms = (plan.input.bgm_amp / math.sqrt(2.0)) * (10.0 ** (plan.mix_op.bgm_gain_db / 20.0))
    exp_l_db = 20.0 * math.log10(exp_l_rms)
    exp_r_db = 20.0 * math.log10(exp_r_rms)

    if not channel_fault and clipped_count <= plan.expect.max_clipped_samples:
        if abs(l_db - exp_l_db) > plan.expect.gain_tolerance_db or abs(r_db - exp_r_db) > plan.expect.gain_tolerance_db:
            err = {
                "code": "FAIL_AUDIO_GAIN_MISMATCH",
                "left_rms_db": round(l_db, 3),
                "expected_left_rms_db": round(exp_l_db, 3),
                "right_rms_db": round(r_db, 3),
                "expected_right_rms_db": round(exp_r_db, 3),
                "tolerance_db": plan.expect.gain_tolerance_db,
            }
            errors.append(err)
            _record(codes, err["code"])

    # 5) Sample count tolerance check (only flag if not already explained by M06 adelay extension)
    if abs(obs_samples - expected_samples) > plan.expect.sample_count_tolerance and "FAIL_AUDIO_SYNC_MISMATCH" not in codes:
        err = {
            "code": "FAIL_AUDIO_DURATION_MISMATCH",
            "expected_samples": expected_samples,
            "observed_samples": obs_samples,
        }
        errors.append(err)
        _record(codes, err["code"])

    return B06ValidationReport(
        passed=(len(codes) == 0),
        error_codes=codes,
        total_errors=len(errors),
        observed_samples=obs_samples,
        expected_samples=expected_samples,
        clipped_sample_count=clipped_count,
        max_sync_offset_samples=max_offset,
        left_rms_db=round(l_db, 3),
        right_rms_db=round(r_db, 3),
        expected_left_rms_db=round(exp_l_db, 3),
        expected_right_rms_db=round(exp_r_db, 3),
        channel_separation_db=round(min_sep_db, 2),
        first_error=errors[0] if errors else None,
        error_samples=errors[:16],
    )

"""B03 independent O(1)-memory streaming validator for multi-clip concat (video, audio PCM, VFR, 9 boundaries)."""

from __future__ import annotations

import json
import shutil
import struct
import subprocess
import tempfile
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Any

from veb.contracts.b03 import B03ScenarioPlan
from veb.fixtures.b03 import decode_b03_frame_identity, encode_b03_frame_bytes
from veb.oracle.b03 import B03ConcatOracle, compute_b03_oracle
from veb.validators.b02 import (
    ValidatorEnvironmentError,
    _parse_compact_kv_line,
    _parse_optional_int,
    _parse_rational,
    _read_exact,
)


def _require_tool(name: str) -> str:
    p = shutil.which(name)
    if not p:
        raise ValidatorEnvironmentError(
            code="E_VALIDATOR_TOOL_MISSING",
            message=f"Required validator tool '{name}' not found on PATH",
        )
    return p


@dataclass
class B03ValidationReport:
    passed: bool
    error_codes: list[str]
    total_errors: int
    expected_frame_count: int
    observed_frame_count: int
    content_error_count: int = 0
    pts_error_count: int = 0
    non_monotonic_pts_count: int = 0
    first_error: dict[str, Any] | None = None
    stream_errors: list[dict[str, Any]] = field(default_factory=list)
    end_time_check: dict[str, Any] | None = None
    boundaries: list[dict[str, Any]] = field(default_factory=list)
    audio_check: dict[str, Any] | None = None
    error_samples: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "error_codes": list(self.error_codes),
            "total_errors": self.total_errors,
            "expected_frame_count": self.expected_frame_count,
            "observed_frame_count": self.observed_frame_count,
            "content_error_count": self.content_error_count,
            "pts_error_count": self.pts_error_count,
            "non_monotonic_pts_count": self.non_monotonic_pts_count,
            "first_error": self.first_error,
            "stream_errors": self.stream_errors,
            "end_time_check": self.end_time_check,
            "boundaries": self.boundaries,
            "audio_check": self.audio_check,
            "error_samples": self.error_samples,
        }


def _record_code(codes: list[str], code: str) -> None:
    if code not in codes:
        codes.append(code)


def verify_b03_pts_timeline(
    pts_ticks: list[int],
    oracle: B03ConcatOracle,
) -> dict[str, Any]:
    """Pure raw-timeline checker for PTS monotonicity and oracle tick agreement."""
    codes: list[str] = []
    errors: list[dict[str, Any]] = []
    prev_pts: int | None = None
    pts_error_count = 0
    non_monotonic_count = 0

    for idx, pts in enumerate(pts_ticks):
        if prev_pts is not None and pts <= prev_pts:
            non_monotonic_count += 1
            _record_code(codes, "FAIL_PTS_NON_MONOTONIC")
            errors.append(
                {
                    "code": "FAIL_PTS_NON_MONOTONIC",
                    "frame_index": idx,
                    "prev_pts": prev_pts,
                    "observed_pts": pts,
                }
            )
        if idx < oracle.total_frames:
            exp_pts = oracle.expected_pts_at(idx)
            if abs(pts - exp_pts) > oracle.pts_tolerance_ticks:
                pts_error_count += 1
                _record_code(codes, "FAIL_PTS_MISMATCH")
                errors.append(
                    {
                        "code": "FAIL_PTS_MISMATCH",
                        "frame_index": idx,
                        "expected_pts": exp_pts,
                        "observed_pts": pts,
                        "delta_ticks": pts - exp_pts,
                    }
                )
        prev_pts = pts

    return {
        "passed": len(codes) == 0,
        "error_codes": codes,
        "pts_error_count": pts_error_count,
        "non_monotonic_pts_count": non_monotonic_count,
        "errors": errors,
    }


def validate_b03_audio_packets_timeline(
    *,
    packets: list[dict[str, Any]],
    audio_time_base: Fraction,
    contract_time_base: Fraction,
    sample_rate: int,
    channels: int,
    expected_total_samples: int,
    pts_origin: int,
    tolerance_ticks: int,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Validate every PCM s16le audio packet PTS, duration, gap/overlap, and end time.

    Computes each packet's expected timestamp in one rational step from the cumulative
    preceding sample count (`origin + cumulative_samples / sample_rate`), never by
    accumulating rounded per-packet container durations. Enforces the contract's physical
    tolerance ceiling (`tolerance_ticks * contract_time_base`) so coarser stream time_bases
    cannot silently inflate physical timing error.
    """
    errors: list[dict[str, Any]] = []
    bytes_per_sample_frame = channels * 2  # pcm_s16le
    contract_tol_sec = Fraction(tolerance_ticks) * contract_time_base
    origin_sec = Fraction(pts_origin) * contract_time_base
    tol_ms = round(float(contract_tol_sec * 1000), 6)

    if not packets:
        errors.append({"code": "FAIL_AUDIO_PTS_MISSING", "message": "No audio packets found"})
        return {
            "passed": False,
            "packet_count": 0,
            "audio_time_base": f"{audio_time_base.numerator}/{audio_time_base.denominator}",
            "first_audio_pts": None,
            "cumulative_packet_samples": 0,
            "max_error_ms": None,
            "max_error_ticks": None,
        }, errors

    first_audio_pts: int | None = None
    prev_audio_pts: int | None = None
    prev_obs_sec: Fraction | None = None
    prev_pkt_samples: int = 0
    last_pts: int | None = None
    last_obs_sec: Fraction | None = None
    last_pkt_samples: int = 0

    cumulative_samples = 0
    non_monotonic_count = 0
    missing_pts_packets: list[int] = []
    invalid_size_errors: list[dict[str, Any]] = []
    duration_errors: list[dict[str, Any]] = []
    pts_mismatch_count = 0
    first_pts_mismatch: dict[str, Any] | None = None

    max_abs_err_sec = Fraction(0)
    max_err_sec = Fraction(0)
    max_err_ticks = 0
    max_gap_sec: Fraction | None = None
    min_gap_sec: Fraction | None = None

    for pkt_idx, pkt in enumerate(packets):
        raw_size = pkt.get("size")
        size = int(raw_size) if raw_size is not None and str(raw_size).lstrip("-").isdigit() else None
        raw_pts = pkt.get("pts")
        pts = int(raw_pts) if raw_pts is not None and str(raw_pts).lstrip("-").isdigit() else None
        raw_dur = pkt.get("duration")
        dur = int(raw_dur) if raw_dur is not None and str(raw_dur).lstrip("-").isdigit() else None

        if size is None or size <= 0 or (size % bytes_per_sample_frame) != 0:
            if len(invalid_size_errors) < 8:
                invalid_size_errors.append(
                    {
                        "code": "FAIL_AUDIO_PACKET_SIZE_INVALID",
                        "packet_index": pkt_idx,
                        "size_bytes": size,
                        "bytes_per_sample_frame": bytes_per_sample_frame,
                    }
                )
            packet_samples = (size // bytes_per_sample_frame) if (size is not None and size > 0) else 0
        else:
            packet_samples = size // bytes_per_sample_frame

        if pts is None:
            missing_pts_packets.append(pkt_idx)
            cumulative_samples += packet_samples
            continue

        expected_sec = origin_sec + Fraction(cumulative_samples, sample_rate)
        expected_ticks_exact = expected_sec / audio_time_base
        expected_pts_rounded = int(round(expected_ticks_exact))
        observed_sec = Fraction(pts) * audio_time_base
        error_sec = observed_sec - expected_sec
        error_ticks = pts - expected_pts_rounded

        if abs(error_sec) >= max_abs_err_sec:
            max_abs_err_sec = abs(error_sec)
            max_err_sec = error_sec
            max_err_ticks = error_ticks

        if first_audio_pts is None:
            first_audio_pts = pts
            if abs(observed_sec - origin_sec) > contract_tol_sec:
                errors.append(
                    {
                        "code": "FAIL_AUDIO_PTS_ORIGIN_MISMATCH",
                        "expected": pts_origin,
                        "observed": pts,
                        "expected_ms": round(float(origin_sec * 1000), 3),
                        "observed_ms": round(float(observed_sec * 1000), 3),
                        "tolerance_ticks": tolerance_ticks,
                        "tolerance_ms": tol_ms,
                    }
                )

        if prev_audio_pts is not None and pts <= prev_audio_pts:
            non_monotonic_count += 1

        if prev_obs_sec is not None:
            prev_end_sec = prev_obs_sec + Fraction(prev_pkt_samples, sample_rate)
            gap_sec = observed_sec - prev_end_sec
            if max_gap_sec is None or gap_sec > max_gap_sec:
                max_gap_sec = gap_sec
            if min_gap_sec is None or gap_sec < min_gap_sec:
                min_gap_sec = gap_sec

        if abs(error_sec) > contract_tol_sec:
            pts_mismatch_count += 1
            if first_pts_mismatch is None:
                first_pts_mismatch = {
                    "code": "FAIL_AUDIO_PTS_MISMATCH",
                    "first_packet_index": pkt_idx,
                    "expected_pts": expected_pts_rounded,
                    "observed_pts": pts,
                    "expected_ms": round(float(expected_sec * 1000), 3),
                    "observed_ms": round(float(observed_sec * 1000), 3),
                    "error_ticks": error_ticks,
                    "error_ms": round(float(error_sec * 1000), 3),
                }

        if dur is not None and packet_samples > 0:
            expected_dur_sec = Fraction(packet_samples, sample_rate)
            observed_dur_sec = Fraction(dur) * audio_time_base
            if dur <= 0 or abs(observed_dur_sec - expected_dur_sec) > contract_tol_sec:
                if len(duration_errors) < 8:
                    duration_errors.append(
                        {
                            "code": "FAIL_AUDIO_DURATION_MISMATCH",
                            "packet_index": pkt_idx,
                            "packet_samples": packet_samples,
                            "expected_duration_ticks": int(round(expected_dur_sec / audio_time_base)),
                            "observed_duration_ticks": dur,
                            "expected_duration_ms": round(float(expected_dur_sec * 1000), 3),
                            "observed_duration_ms": round(float(observed_dur_sec * 1000), 3),
                        }
                    )

        prev_audio_pts = pts
        prev_obs_sec = observed_sec
        prev_pkt_samples = packet_samples
        last_pts = pts
        last_obs_sec = observed_sec
        last_pkt_samples = packet_samples
        cumulative_samples += packet_samples

    if invalid_size_errors:
        errors.append(invalid_size_errors[0])
    if missing_pts_packets:
        errors.append(
            {
                "code": "FAIL_AUDIO_PTS_MISSING",
                "first_packet_index": missing_pts_packets[0],
                "missing_count": len(missing_pts_packets),
            }
        )
    if non_monotonic_count > 0:
        errors.append({"code": "FAIL_AUDIO_PTS_NON_MONOTONIC", "count": non_monotonic_count})
    if first_pts_mismatch is not None:
        first_pts_mismatch["max_error_ticks"] = max_err_ticks
        first_pts_mismatch["max_error_ms"] = round(float(max_err_sec * 1000), 3)
        first_pts_mismatch["mismatch_packet_count"] = pts_mismatch_count
        first_pts_mismatch["audio_time_base"] = f"{audio_time_base.numerator}/{audio_time_base.denominator}"
        first_pts_mismatch["tolerance_ms"] = tol_ms
        errors.append(first_pts_mismatch)
    if duration_errors:
        errors.append(duration_errors[0])

    # Final audio end-time check: last packet start + exact sample duration of last packet
    expected_end_sec = origin_sec + Fraction(expected_total_samples, sample_rate)
    observed_end_sec: Fraction | None = None
    end_error_ms: float | None = None
    if last_obs_sec is not None:
        observed_end_sec = last_obs_sec + Fraction(last_pkt_samples, sample_rate)
        end_err_sec = observed_end_sec - expected_end_sec
        end_error_ms = round(float(end_err_sec * 1000), 3)
        if abs(end_err_sec) > contract_tol_sec:
            errors.append(
                {
                    "code": "FAIL_AUDIO_END_TIME_MISMATCH",
                    "last_packet_index": len(packets) - 1,
                    "last_packet_pts": last_pts,
                    "last_packet_samples": last_pkt_samples,
                    "expected_end_ms": round(float(expected_end_sec * 1000), 3),
                    "observed_end_ms": round(float(observed_end_sec * 1000), 3),
                    "error_ms": end_error_ms,
                    "tolerance_ms": tol_ms,
                }
            )

    summary = {
        "passed": len(errors) == 0,
        "packet_count": len(packets),
        "audio_time_base": f"{audio_time_base.numerator}/{audio_time_base.denominator}",
        "first_audio_pts": first_audio_pts,
        "cumulative_packet_samples": cumulative_samples,
        "pts_mismatch_count": pts_mismatch_count,
        "non_monotonic_count": non_monotonic_count,
        "max_error_ticks": max_err_ticks,
        "max_error_ms": round(float(max_err_sec * 1000), 3),
        "max_abs_error_ms": round(float(max_abs_err_sec * 1000), 3),
        "max_gap_ms": round(float(max_gap_sec * 1000), 3) if max_gap_sec is not None else 0.0,
        "min_gap_ms": round(float(min_gap_sec * 1000), 3) if min_gap_sec is not None else 0.0,
        "expected_end_ms": round(float(expected_end_sec * 1000), 3),
        "observed_end_ms": round(float(observed_end_sec * 1000), 3) if observed_end_sec is not None else None,
        "end_error_ms": end_error_ms,
    }
    return summary, errors


def _validate_b03_audio(
    ffmpeg_path: str,
    ffprobe_path: str,
    target: Path,
    audio_stream: dict[str, Any],
    oracle: B03ConcatOracle,
    timeout_s: float,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Full sample-by-sample 480,000-sample PCM & per-packet PTS/duration/end-time verification for B03-AV."""
    assert oracle.audio_spec is not None and oracle.total_audio_samples is not None
    spec = oracle.audio_spec
    audio_stream_index = int(audio_stream.get("index", 1))
    audio_tb = _parse_rational(audio_stream.get("time_base")) or oracle.pts_time_base
    expected_total = oracle.total_audio_samples
    errors: list[dict[str, Any]] = []

    # 1. Verify EVERY audio packet's PTS, duration, size, and end time against cumulative PCM sample count
    pkt_proc = subprocess.run(
        [
            ffprobe_path, "-v", "error", "-select_streams", str(audio_stream_index),
            "-show_entries", "packet=pts,dts,duration,size",
            "-of", "compact=p=0", str(target),
        ],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=min(timeout_s, 60.0),
    )
    first_audio_pts: int | None = None
    packet_timeline_summary: dict[str, Any] = {}
    if pkt_proc.returncode != 0:
        errors.append({"code": "FAIL_AUDIO_DECODE_ERROR", "message": pkt_proc.stderr.decode("utf-8", errors="replace").strip()})
    else:
        parsed_packets: list[dict[str, Any]] = []
        for line in pkt_proc.stdout.decode("utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            kv = _parse_compact_kv_line(line)
            parsed_packets.append(
                {
                    "pts": _parse_optional_int(kv.get("pts")),
                    "dts": _parse_optional_int(kv.get("dts")),
                    "duration": _parse_optional_int(kv.get("duration")),
                    "size": _parse_optional_int(kv.get("size")),
                }
            )
        packet_timeline_summary, pkt_errors = validate_b03_audio_packets_timeline(
            packets=parsed_packets,
            audio_time_base=audio_tb,
            contract_time_base=oracle.pts_time_base,
            sample_rate=spec.sample_rate,
            channels=spec.channels,
            expected_total_samples=expected_total,
            pts_origin=oracle.pts_origin,
            tolerance_ticks=oracle.audio_pts_tolerance_ticks,
        )
        first_audio_pts = packet_timeline_summary.get("first_audio_pts")
        errors.extend(pkt_errors)

    # 2. Decode raw s16le PCM and inspect EVERY sample (480,000 samples = 960 KB -> very fast)
    dec = subprocess.run(
        [
            ffmpeg_path, "-nostdin", "-v", "error", "-xerror",
            "-i", str(target), "-map", f"0:{audio_stream_index}",
            "-f", "s16le", "-",
        ],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=min(timeout_s, 60.0),
    )
    if dec.returncode != 0:
        errors.append({"code": "FAIL_AUDIO_DECODE_ERROR", "message": dec.stderr.decode("utf-8", errors="replace").strip()})
        return {"passed": False, "observed_samples": 0, "expected_samples": expected_total}, errors

    raw_pcm = dec.stdout
    if len(raw_pcm) % 2 != 0:
        errors.append({"code": "FAIL_AUDIO_TRUNCATED", "byte_length": len(raw_pcm)})
    observed_samples = len(raw_pcm) // 2
    if observed_samples != expected_total:
        errors.append(
            {
                "code": "FAIL_AUDIO_SAMPLE_COUNT_MISMATCH",
                "expected": expected_total,
                "observed": observed_samples,
            }
        )

    samples = struct.unpack(f"<{observed_samples}h", raw_pcm[: observed_samples * 2])

    # Build expected pulse map (exact O(1) lookup per sample range)
    pulse_intervals = [
        (p.start_sample, p.start_sample + p.length_samples, p.amplitude, p)
        for p in oracle.audio_pulses
    ]
    sample_mismatch_count = 0
    first_sample_error: dict[str, Any] | None = None
    tol = oracle.audio_pcm_tolerance

    # Check every pulse window AND every non-pulse silence gap across all observed_samples
    cursor = 0
    pulse_checks: list[dict[str, Any]] = []
    for p_start, p_end, amp, pulse_obj in pulse_intervals:
        # Check silence before pulse
        gap_end = min(p_start, observed_samples)
        for s_idx in range(cursor, gap_end):
            v = samples[s_idx]
            if abs(v) > tol:
                sample_mismatch_count += 1
                if first_sample_error is None:
                    first_sample_error = {
                        "code": "FAIL_AUDIO_SAMPLE_MISMATCH",
                        "sample_index": s_idx,
                        "expected": 0,
                        "observed": v,
                        "region": "silence_gap",
                    }
        # Check pulse samples
        p_ok = True
        p_first_obs = samples[p_start] if p_start < observed_samples else None
        for s_idx in range(min(p_start, observed_samples), min(p_end, observed_samples)):
            v = samples[s_idx]
            if abs(v - amp) > tol:
                p_ok = False
                sample_mismatch_count += 1
                if first_sample_error is None:
                    first_sample_error = {
                        "code": "FAIL_AUDIO_PULSE_MISMATCH",
                        "sample_index": s_idx,
                        "clip_id": pulse_obj.clip_id,
                        "expected": amp,
                        "observed": v,
                    }
        if p_end > observed_samples:
            p_ok = False
        pulse_checks.append(
            {
                "order_position": pulse_obj.order_position,
                "clip_id": pulse_obj.clip_id,
                "expected_start_sample": p_start,
                "expected_amplitude": amp,
                "observed_first_sample": p_first_obs,
                "passed": p_ok,
            }
        )
        cursor = min(p_end, observed_samples)

    # Check trailing silence after last pulse
    for s_idx in range(cursor, observed_samples):
        v = samples[s_idx]
        if abs(v) > tol:
            sample_mismatch_count += 1
            if first_sample_error is None:
                first_sample_error = {
                    "code": "FAIL_AUDIO_SAMPLE_MISMATCH",
                    "sample_index": s_idx,
                    "expected": 0,
                    "observed": v,
                    "region": "trailing_silence",
                }

    # Detect exact sample shift if first pulse appeared at a shifted index
    detected_shift_samples: int | None = None
    if first_sample_error is not None and oracle.audio_pulses:
        first_amp = oracle.audio_pulses[0].amplitude
        for s_idx in range(min(observed_samples, 20000)):
            if abs(samples[s_idx] - first_amp) <= tol:
                detected_shift_samples = s_idx - oracle.audio_pulses[0].start_sample
                break

    if first_sample_error is not None:
        if detected_shift_samples is not None and detected_shift_samples != 0:
            first_sample_error["detected_shift_samples"] = detected_shift_samples
        errors.append(first_sample_error)

    audio_summary = {
        "passed": len(errors) == 0,
        "expected_samples": expected_total,
        "observed_samples": observed_samples,
        "first_audio_pts": first_audio_pts,
        "packet_timeline": packet_timeline_summary,
        "sample_mismatch_count": sample_mismatch_count,
        "detected_shift_samples": detected_shift_samples,
        "first_sample_error": first_sample_error,
        "pulse_checks": pulse_checks,
    }
    return audio_summary, errors


def validate_b03_output(
    plan: B03ScenarioPlan,
    media_path: Path,
    *,
    timeout_s: float = 120.0,
) -> B03ValidationReport:
    """Validate concatenated B03 output (video IDs, PTS, end-time, 9 boundaries, and optional audio PCM)."""
    ffmpeg_path = _require_tool("ffmpeg")
    ffprobe_path = _require_tool("ffprobe")
    oracle = compute_b03_oracle(plan)
    target = Path(media_path)

    if not target.is_file():
        err = {"code": "FAIL_MEDIA_MISSING", "message": f"Media file not found: {target}"}
        return B03ValidationReport(
            passed=False,
            error_codes=["FAIL_MEDIA_MISSING"],
            total_errors=1,
            expected_frame_count=oracle.total_frames,
            observed_frame_count=0,
            first_error=err,
            stream_errors=[err],
            error_samples=[err],
        )

    probe = subprocess.run(
        [
            ffprobe_path, "-v", "error",
            "-show_entries",
            "stream=index,codec_type,codec_name,width,height,pix_fmt,time_base,sample_rate,channels:stream_disposition=default,attached_pic",
            "-of", "json", str(target),
        ],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=min(timeout_s, 60.0),
    )
    if probe.returncode != 0:
        err = {"code": "FAIL_DECODE_ERROR", "message": probe.stderr.decode("utf-8", errors="replace").strip()}
        return B03ValidationReport(
            passed=False, error_codes=["FAIL_DECODE_ERROR"], total_errors=1,
            expected_frame_count=oracle.total_frames, observed_frame_count=0,
            first_error=err, stream_errors=[err], error_samples=[err],
        )

    streams = json.loads(probe.stdout.decode("utf-8")).get("streams", [])
    raw_video = [s for s in streams if s.get("codec_type") == "video"]
    attached_pics = [s for s in raw_video if int((s.get("disposition") or {}).get("attached_pic", 0)) == 1]
    video_streams = [s for s in raw_video if int((s.get("disposition") or {}).get("attached_pic", 0)) != 1]
    default_videos = [s for s in video_streams if int((s.get("disposition") or {}).get("default", 0)) == 1]
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]

    stream_errors: list[dict[str, Any]] = []
    error_codes: list[str] = []
    error_samples: list[dict[str, Any]] = []

    if attached_pics and not oracle.allow_attached_pic:
        stream_errors.append({"code": "FAIL_ATTACHED_PIC_FORBIDDEN", "observed_count": len(attached_pics)})
    if not video_streams:
        stream_errors.append({"code": "FAIL_NO_VIDEO_STREAM", "message": f"No playable video stream in {target}"})
    elif len(video_streams) != oracle.expected_video_stream_count:
        stream_errors.append(
            {
                "code": "FAIL_VIDEO_STREAM_COUNT",
                "expected": oracle.expected_video_stream_count,
                "observed": len(video_streams),
            }
        )
    if len(default_videos) > 1:
        stream_errors.append({"code": "FAIL_MULTIPLE_DEFAULT_VIDEO_STREAMS", "count": len(default_videos)})
    if not oracle.audio and audio_streams:
        stream_errors.append({"code": "FAIL_AUDIO_CONTRACT", "message": f"Expected audio=false, found {len(audio_streams)}"})
    elif oracle.audio and len(audio_streams) != 1:
        stream_errors.append({"code": "FAIL_AUDIO_CONTRACT", "message": f"Expected 1 audio stream, found {len(audio_streams)}"})

    if stream_errors:
        for se in stream_errors:
            _record_code(error_codes, se["code"])
            error_samples.append(se)
        return B03ValidationReport(
            passed=False, error_codes=error_codes, total_errors=len(stream_errors),
            expected_frame_count=oracle.total_frames, observed_frame_count=0,
            first_error=stream_errors[0], stream_errors=stream_errors, error_samples=error_samples,
        )

    vs = video_streams[0]
    v_idx = int(vs.get("index", 0))
    if vs.get("codec_name") != oracle.codec:
        stream_errors.append({"code": "FAIL_CODEC_MISMATCH", "expected": oracle.codec, "observed": vs.get("codec_name")})
    if vs.get("width") != oracle.width or vs.get("height") != oracle.height:
        stream_errors.append({"code": "FAIL_RESOLUTION_MISMATCH", "expected": [oracle.width, oracle.height], "observed": [vs.get("width"), vs.get("height")]})
    if vs.get("pix_fmt") != oracle.pixel_format:
        stream_errors.append({"code": "FAIL_PIXEL_FORMAT_MISMATCH", "expected": oracle.pixel_format, "observed": vs.get("pix_fmt")})
    if _parse_rational(str(vs.get("time_base", ""))) != oracle.pts_time_base:
        stream_errors.append({"code": "FAIL_TIME_BASE_MISMATCH", "expected": f"{oracle.pts_time_base.numerator}/{oracle.pts_time_base.denominator}", "observed": vs.get("time_base")})

    if oracle.audio and oracle.audio_spec is not None:
        as_s = audio_streams[0]
        if as_s.get("codec_name") != oracle.audio_spec.codec:
            stream_errors.append({"code": "FAIL_AUDIO_CODEC_MISMATCH", "expected": oracle.audio_spec.codec, "observed": as_s.get("codec_name")})
        if int(as_s.get("sample_rate", 0)) != oracle.audio_spec.sample_rate:
            stream_errors.append({"code": "FAIL_AUDIO_SAMPLE_RATE_MISMATCH", "expected": oracle.audio_spec.sample_rate, "observed": as_s.get("sample_rate")})
        if int(as_s.get("channels", 0)) != oracle.audio_spec.channels:
            stream_errors.append({"code": "FAIL_AUDIO_CHANNELS_MISMATCH", "expected": oracle.audio_spec.channels, "observed": as_s.get("channels")})

    for se in stream_errors:
        _record_code(error_codes, se["code"])
        error_samples.append(se)

    if any(se["code"] in ("FAIL_RESOLUTION_MISMATCH", "FAIL_PIXEL_FORMAT_MISMATCH") for se in stream_errors):
        return B03ValidationReport(
            passed=False, error_codes=error_codes, total_errors=len(stream_errors),
            expected_frame_count=oracle.total_frames, observed_frame_count=0,
            first_error=stream_errors[0], stream_errors=stream_errors, error_samples=error_samples,
        )

    # Determine which global indices belong to any join boundary ±2 window (O(K) memory, never full video!)
    boundary_watch_indices: set[int] = set()
    for jp in oracle.joins:
        for g in range(max(0, jp.first_global - 2), min(oracle.total_frames, jp.first_global + 2)):
            boundary_watch_indices.add(g)
    watched_pts: dict[int, int] = {}
    watched_ids: dict[int, tuple[int, int] | None] = {}

    # Step 2: Stream video frame PTS & last duration
    f_proc = subprocess.Popen(
        [
            ffprobe_path, "-v", "error", "-select_streams", str(v_idx),
            "-show_entries", "frame=pts,duration,pkt_duration", "-of", "compact=p=0", str(target),
        ],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
    )
    assert f_proc.stdout is not None
    observed_pts_count = 0
    pts_error_count = 0
    non_monotonic_count = 0
    prev_pts: int | None = None
    last_pts: int | None = None
    last_frame_dur: int | None = None
    first_error: dict[str, Any] | None = stream_errors[0] if stream_errors else None

    for raw in f_proc.stdout:
        line = raw.strip()
        if not line:
            continue
        kv = _parse_compact_kv_line(line)
        pts = _parse_optional_int(kv.get("pts"))
        if pts is None:
            _record_code(error_codes, "FAIL_PTS_MISSING")
            continue
        idx = observed_pts_count
        observed_pts_count += 1
        if idx in boundary_watch_indices:
            watched_pts[idx] = pts
        if prev_pts is not None and pts <= prev_pts:
            non_monotonic_count += 1
            _record_code(error_codes, "FAIL_PTS_NON_MONOTONIC")
            err = {"code": "FAIL_PTS_NON_MONOTONIC", "frame_index": idx, "prev_pts": prev_pts, "observed_pts": pts}
            if first_error is None:
                first_error = err
            if len(error_samples) < 16:
                error_samples.append(err)
        if idx < oracle.total_frames:
            exp_pts = oracle.expected_pts_at(idx)
            if abs(pts - exp_pts) > oracle.pts_tolerance_ticks:
                pts_error_count += 1
                _record_code(error_codes, "FAIL_PTS_MISMATCH")
                err = {"code": "FAIL_PTS_MISMATCH", "frame_index": idx, "expected_pts": exp_pts, "observed_pts": pts, "delta_ticks": pts - exp_pts}
                if first_error is None:
                    first_error = err
                if len(error_samples) < 16:
                    error_samples.append(err)
        prev_pts = pts
        last_pts = pts
        last_frame_dur = _parse_optional_int(kv.get("duration")) or _parse_optional_int(kv.get("pkt_duration"))
    f_proc.wait(timeout=min(timeout_s, 60.0))

    # Packet duration check for final frame
    pkt_last_dur: int | None = None
    if last_pts is not None:
        pp = subprocess.run(
            [
                ffprobe_path, "-v", "error", "-select_streams", str(v_idx),
                "-show_entries", "packet=pts,duration", "-of", "compact=p=0", str(target),
            ],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=min(timeout_s, 60.0),
        )
        for line in pp.stdout.splitlines():
            kv = _parse_compact_kv_line(line.strip())
            if _parse_optional_int(kv.get("pts")) == last_pts:
                d = _parse_optional_int(kv.get("duration"))
                if d is not None:
                    pkt_last_dur = d

    effective_dur = last_frame_dur if last_frame_dur is not None else pkt_last_dur
    obs_end = (last_pts + effective_dur) if (last_pts is not None and effective_dur is not None) else None
    end_time_ok = obs_end is not None and abs(obs_end - oracle.expected_end_ticks) <= oracle.end_time_tolerance_ticks
    if obs_end is None:
        _record_code(error_codes, "FAIL_END_TIME_MISSING_DURATION")
        err = {"code": "FAIL_END_TIME_MISSING_DURATION", "expected_end_ticks": oracle.expected_end_ticks}
        if first_error is None:
            first_error = err
        error_samples.append(err)
    elif not end_time_ok:
        _record_code(error_codes, "FAIL_END_TIME_MISMATCH")
        err = {
            "code": "FAIL_END_TIME_MISMATCH",
            "expected_end_ticks": oracle.expected_end_ticks,
            "observed_end_ticks": obs_end,
            "delta_ticks": obs_end - oracle.expected_end_ticks,
        }
        if first_error is None:
            first_error = err
        error_samples.append(err)

    end_time_check = {
        "passed": end_time_ok,
        "expected_end_ticks": oracle.expected_end_ticks,
        "observed_end_ticks": obs_end,
        "last_frame_pts": last_pts,
        "last_duration_ticks": effective_dur,
        "tolerance_ticks": oracle.end_time_tolerance_ticks,
    }

    # Step 3: Stream raw video pixels and verify ALL frames against (clip_id, local_index) in O(1) memory
    d_proc = subprocess.Popen(
        [
            ffmpeg_path, "-nostdin", "-v", "error", "-xerror",
            "-i", str(target), "-map", f"0:{v_idx}",
            "-fps_mode", "passthrough", "-pix_fmt", oracle.pixel_format, "-f", "rawvideo", "-",
        ],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    assert d_proc.stdout is not None
    frame_size = oracle.frame_byte_size
    observed_frames = 0
    content_error_count = 0
    try:
        while True:
            fb = _read_exact(d_proc.stdout, frame_size)
            if not fb:
                break
            if len(fb) < frame_size:
                _record_code(error_codes, "FAIL_TRUNCATED_FRAME")
                break
            idx = observed_frames
            observed_frames += 1
            obs_id = decode_b03_frame_identity(fb)
            if idx in boundary_watch_indices:
                watched_ids[idx] = obs_id
            if idx < oracle.total_frames:
                exp_cid, exp_local = oracle.expected_identity_at(idx)
                exp_bytes = encode_b03_frame_bytes(exp_cid, exp_local, width=oracle.width, height=oracle.height)
                if fb != exp_bytes:
                    content_error_count += 1
                    _record_code(error_codes, "FAIL_FRAME_CONTENT_MISMATCH")
                    err = {
                        "code": "FAIL_FRAME_CONTENT_MISMATCH",
                        "frame_index": idx,
                        "expected_id": [exp_cid, exp_local],
                        "observed_id": list(obs_id) if obs_id is not None else None,
                    }
                    if first_error is None:
                        first_error = err
                    if len(error_samples) < 16:
                        error_samples.append(err)
    finally:
        d_proc.stdout.close()
        d_proc.wait(timeout=min(timeout_s, 60.0))

    if d_proc.returncode != 0:
        _record_code(error_codes, "FAIL_DECODE_ERROR")
        err = {"code": "FAIL_DECODE_ERROR", "message": d_proc.stderr.read().decode("utf-8", errors="replace").strip() if d_proc.stderr else f"rc={d_proc.returncode}"}
        if first_error is None:
            first_error = err
        error_samples.append(err)

    if observed_frames != oracle.total_frames:
        _record_code(error_codes, "FAIL_FRAME_COUNT_MISMATCH")
        err = {"code": "FAIL_FRAME_COUNT_MISMATCH", "expected": oracle.total_frames, "observed": observed_frames}
        if first_error is None:
            first_error = err
        error_samples.append(err)

    # Assemble per-boundary ±2 frame inspection records
    boundaries: list[dict[str, Any]] = []
    for jp in oracle.joins:
        win: list[dict[str, Any]] = []
        b_ok = True
        for g in range(max(0, jp.first_global - 2), min(oracle.total_frames, jp.first_global + 2)):
            ec, el = oracle.expected_identity_at(g)
            epts = oracle.expected_pts_at(g)
            oid = watched_ids.get(g)
            opts = watched_pts.get(g)
            frame_ok = (oid == (ec, el)) and (opts is not None and abs(opts - epts) <= oracle.pts_tolerance_ticks)
            if not frame_ok:
                b_ok = False
            win.append(
                {
                    "global_index": g,
                    "expected_id": [ec, el],
                    "observed_id": list(oid) if oid is not None else None,
                    "expected_pts": epts,
                    "observed_pts": opts,
                    "passed": frame_ok,
                }
            )
        boundaries.append(
            {
                "boundary_index": jp.boundary_index,
                "first_global": jp.first_global,
                "expected_left_last": [jp.left_clip_id, jp.left_local_index],
                "expected_right_first": [jp.right_clip_id, jp.right_local_index],
                "audio_sample": jp.audio_sample,
                "passed": b_ok,
                "window_frames": win,
            }
        )

    # Step 4: Optional full audio PCM & packet PTS validation
    audio_check: dict[str, Any] | None = None
    if oracle.audio and audio_streams:
        audio_check, a_errors = _validate_b03_audio(
            ffmpeg_path, ffprobe_path, target, audio_streams[0], oracle, timeout_s=timeout_s
        )
        for ae in a_errors:
            _record_code(error_codes, ae["code"])
            if first_error is None:
                first_error = ae
            if len(error_samples) < 16:
                error_samples.append(ae)

    total_errors = (
        len(stream_errors)
        + content_error_count
        + pts_error_count
        + non_monotonic_count
        + (0 if end_time_ok else 1)
        + (0 if observed_frames == oracle.total_frames else 1)
        + (0 if (audio_check is None or audio_check["passed"]) else 1)
    )
    return B03ValidationReport(
        passed=(len(error_codes) == 0),
        error_codes=error_codes,
        total_errors=total_errors,
        expected_frame_count=oracle.total_frames,
        observed_frame_count=observed_frames,
        content_error_count=content_error_count,
        pts_error_count=pts_error_count,
        non_monotonic_pts_count=non_monotonic_count,
        first_error=first_error,
        stream_errors=stream_errors,
        end_time_check=end_time_check,
        boundaries=boundaries,
        audio_check=audio_check,
        error_samples=error_samples,
    )

"""T03/P0-A/P1-E Independent O(1)-memory streaming media validator for frame IDs, pixels, PTS, and end-time.

Design guarantees:
- Pre-decode validation of video stream count (default B02 contract: exactly 1 playable video stream,
  0 audio streams, 0 attached_pic streams), default track disposition uniqueness, codec, resolution,
  pixel_format, audio contract, and time_base.
- attached_pic policy (R3): Streams reported by ffprobe with codec_type == "video" and
  disposition.attached_pic == 1 (e.g., cover art thumbnails) are separated from playable video
  streams. Under the default B02 contract (allow_attached_pic=False), any attached_pic stream is
  rejected with FAIL_ATTACHED_PIC_FORBIDDEN. Only scenarios that explicitly opt in via
  output.allow_attached_pic=true allow attached_pic streams, in which case they are excluded from
  the playable video stream count and skipped during decode/PTS inspection.
- Streaming frame-by-frame raw decode from ffmpeg stdout via _read_exact (short-read safe, O(1) memory).
- Explicit detection of truncated final frames (FAIL_TRUNCATED_FRAME) and extra frames (FAIL_EXTRA_FRAMES).
- Streaming line-by-line ffprobe inspection for v:0 frame PTS and last display frame duration.
- Independent display end-time check against oracle.expected_end_ticks (frame.duration,
  frame.pkt_duration, matching v:0 packet.duration; never format.duration).
- Separate stderr temp files, external watchdog timeout with guaranteed subprocess kill & reap,
  bounded in-memory error samples, and optional full JSONL error streaming.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import threading
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Any, BinaryIO, Sequence, TextIO

from veb.contracts import ScenarioPlan
from veb.fixtures.frame_id import encode_frame_id_bytes, round_rational_ticks
from veb.oracle import FrameStreamOracle, compute_output_oracle, compute_source_oracle

MAX_IN_MEMORY_ERROR_SAMPLES = 16


class ValidatorEnvironmentError(RuntimeError):
    """Raised when validator tooling itself (ffmpeg/ffprobe) is unavailable or timed out (INVALID_RUN)."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"[{code}] {message}")


@dataclass
class ValidationReport:
    passed: bool
    error_codes: list[str]
    total_errors: int
    expected_frame_count: int
    observed_frame_count: int
    observed_pts_count: int
    content_error_count: int
    pts_error_count: int
    non_monotonic_pts_count: int
    first_error: dict[str, Any] | None = None
    first_content_error: dict[str, Any] | None = None
    first_pts_error: dict[str, Any] | None = None
    end_time_check: dict[str, Any] | None = None
    stream_errors: list[dict[str, Any]] = field(default_factory=list)
    stream_metadata: dict[str, Any] = field(default_factory=dict)
    error_samples: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "error_codes": self.error_codes,
            "total_errors": self.total_errors,
            "expected_frame_count": self.expected_frame_count,
            "observed_frame_count": self.observed_frame_count,
            "observed_pts_count": self.observed_pts_count,
            "content_error_count": self.content_error_count,
            "pts_error_count": self.pts_error_count,
            "non_monotonic_pts_count": self.non_monotonic_pts_count,
            "first_error": self.first_error,
            "first_content_error": self.first_content_error,
            "first_pts_error": self.first_pts_error,
            "end_time_check": self.end_time_check,
            "stream_errors": self.stream_errors,
            "stream_metadata": self.stream_metadata,
            "error_samples": self.error_samples,
        }


def _require_tool(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise ValidatorEnvironmentError(
            code="E_VALIDATOR_TOOL_MISSING",
            message=f"Required validator tool '{name}' not found on PATH",
        )
    return path


def _parse_rational(text: str) -> Fraction | None:
    parts = text.split("/")
    if len(parts) != 2:
        return None
    try:
        num = int(parts[0])
        den = int(parts[1])
        if den <= 0:
            return None
        return Fraction(num, den)
    except ValueError:
        return None


def _parse_optional_int(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    cleaned = str(raw).strip()
    if not cleaned or cleaned.upper() == "N/A":
        return None
    try:
        return int(cleaned)
    except ValueError:
        return None


def _parse_compact_kv_line(line: str) -> dict[str, str]:
    """Parse ffprobe -of compact=p=0 output lines such as 'pts=9967|duration=33'."""
    out: dict[str, str] = {}
    for token in line.strip().split("|"):
        if "=" not in token:
            continue
        k, v = token.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def _detect_uniform_frame_id(frame_bytes: bytes, *, id_bytes: int = 2) -> int | None:
    """If the entire frame repeats a single big-endian ID word, return that ID."""
    if len(frame_bytes) < id_bytes or len(frame_bytes) % id_bytes != 0:
        return None
    word = frame_bytes[:id_bytes]
    if word * (len(frame_bytes) // id_bytes) == frame_bytes:
        return int.from_bytes(word, "big")
    return None


def _max_pixel_diff(actual: bytes, expected: bytes) -> int:
    return max((abs(a - b) for a, b in zip(actual, expected)), default=0)


def _record_code(codes: list[str], code: str) -> None:
    if code not in codes:
        codes.append(code)


def _write_error_sample(
    err: dict[str, Any],
    error_samples: list[dict[str, Any]],
    jsonl_fh: TextIO | None,
) -> None:
    if len(error_samples) < MAX_IN_MEMORY_ERROR_SAMPLES:
        error_samples.append(err)
    if jsonl_fh is not None:
        jsonl_fh.write(json.dumps(err, ensure_ascii=False) + "\n")


def _read_exact(stream: BinaryIO, size: int) -> bytes:
    """Read until exactly `size` bytes are collected or EOF is reached (POSIX short-read safe).

    Returns:
      - b"" on clean EOF (0 bytes available)
      - len == size on a full frame
      - 0 < len < size on a truncated trailing frame
    """
    buf = bytearray()
    remaining = size
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            break
        buf.extend(chunk)
        remaining -= len(chunk)
    return bytes(buf)


def _evaluate_end_time(
    oracle: FrameStreamOracle,
    *,
    last_frame_pts: int | None,
    frame_duration: int | None,
    frame_pkt_duration: int | None,
    packet_duration: int | None,
    observed_tb: Fraction | None,
    packet_duration_conflict: bool = False,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Compare last display-order video frame end-time against oracle.expected_end_ticks.

    Checks frame.duration, frame.pkt_duration, and matching v:0 packet.duration (same stream & PTS).
    Never uses container format.duration or arbitrary last file packet.
    """
    tb = observed_tb or oracle.pts_time_base
    tb_str = f"{tb.numerator}/{tb.denominator}"
    tol = oracle.end_time_tolerance_ticks

    observed_sources: list[tuple[str, int]] = []
    if frame_duration is not None:
        observed_sources.append(("frame.duration", frame_duration))
    if frame_pkt_duration is not None:
        observed_sources.append(("frame.pkt_duration", frame_pkt_duration))
    if packet_duration is not None:
        observed_sources.append(("packet.duration", packet_duration))

    base_info: dict[str, Any] = {
        "passed": False,
        "code": None,
        "end_time_contract": oracle.end_time_contract_version,
        "expected_end_ticks": oracle.expected_end_ticks,
        "observed_end_ticks": None,
        "last_frame_pts": last_frame_pts,
        "last_duration_ticks": None,
        "time_base": tb_str,
        "duration_source": None,
        "delta_ticks": None,
        "tolerance_ticks": tol,
        "basis_missing_reason": oracle.end_time_basis_missing_reason,
    }

    if oracle.expected_end_ticks is None:
        base_info["code"] = "FAIL_END_TIME_BASIS_MISSING"
        err = {
            "code": "FAIL_END_TIME_BASIS_MISSING",
            "message": oracle.end_time_basis_missing_reason
            or "Oracle lacks an explicit end-time basis for this VFR cut",
            "expected_end_ticks": None,
            "time_base": tb_str,
        }
        return base_info, err

    if last_frame_pts is None:
        base_info["code"] = "FAIL_END_TIME_MISSING_FRAME"
        err = {
            "code": "FAIL_END_TIME_MISSING_FRAME",
            "message": "No video frame PTS observed to compute display end-time",
            "expected_end_ticks": oracle.expected_end_ticks,
            "time_base": tb_str,
        }
        return base_info, err

    if packet_duration_conflict:
        base_info["code"] = "FAIL_END_TIME_DURATION_CONFLICT"
        base_info["duration_source"] = "packet.duration(duplicate_pts_conflict)"
        err = {
            "code": "FAIL_END_TIME_DURATION_CONFLICT",
            "message": f"Multiple v:0 packets share last_frame_pts={last_frame_pts} with conflicting durations",
            "expected_end_ticks": oracle.expected_end_ticks,
            "last_frame_pts": last_frame_pts,
            "duration_source": "packet.duration(duplicate_pts_conflict)",
            "time_base": tb_str,
        }
        return base_info, err

    if not observed_sources:
        base_info["code"] = "FAIL_END_TIME_MISSING_DURATION"
        err = {
            "code": "FAIL_END_TIME_MISSING_DURATION",
            "message": "Last display video frame has no positive duration in frame or matching v:0 packet",
            "expected_end_ticks": oracle.expected_end_ticks,
            "last_frame_pts": last_frame_pts,
            "time_base": tb_str,
        }
        return base_info, err

    non_positive = [(src, val) for src, val in observed_sources if val <= 0]
    if non_positive:
        src_str = ",".join(f"{s}={v}" for s, v in non_positive)
        base_info["code"] = "FAIL_END_TIME_INVALID_DURATION"
        base_info["duration_source"] = src_str
        base_info["last_duration_ticks"] = non_positive[0][1]
        err = {
            "code": "FAIL_END_TIME_INVALID_DURATION",
            "message": f"Non-positive last frame duration observed: {src_str}",
            "expected_end_ticks": oracle.expected_end_ticks,
            "last_frame_pts": last_frame_pts,
            "last_duration_ticks": non_positive[0][1],
            "duration_source": src_str,
            "time_base": tb_str,
        }
        return base_info, err

    unique_vals = {val for _, val in observed_sources}
    if len(unique_vals) > 1:
        conflict_desc = ", ".join(f"{s}={v}" for s, v in observed_sources)
        base_info["code"] = "FAIL_END_TIME_DURATION_CONFLICT"
        base_info["duration_source"] = conflict_desc
        err = {
            "code": "FAIL_END_TIME_DURATION_CONFLICT",
            "message": f"Conflicting last-frame duration sources: {conflict_desc}",
            "expected_end_ticks": oracle.expected_end_ticks,
            "last_frame_pts": last_frame_pts,
            "duration_source": conflict_desc,
            "time_base": tb_str,
        }
        return base_info, err

    last_dur = observed_sources[0][1]
    source_label = "+".join(src for src, _ in observed_sources)
    raw_end_ticks = last_frame_pts + last_dur

    if tb != oracle.pts_time_base:
        obs_end_s = Fraction(raw_end_ticks, 1) * tb
        obs_end_in_oracle_tb = round_rational_ticks(
            obs_end_s / oracle.pts_time_base, oracle.pts_rounding
        )
    else:
        obs_end_in_oracle_tb = raw_end_ticks

    delta_ticks = obs_end_in_oracle_tb - oracle.expected_end_ticks
    base_info.update(
        {
            "observed_end_ticks": obs_end_in_oracle_tb,
            "last_duration_ticks": last_dur,
            "duration_source": source_label,
            "delta_ticks": delta_ticks,
        }
    )

    if abs(delta_ticks) > tol:
        base_info["passed"] = False
        base_info["code"] = "FAIL_END_TIME_MISMATCH"
        err = {
            "code": "FAIL_END_TIME_MISMATCH",
            "expected_end_ticks": oracle.expected_end_ticks,
            "observed_end_ticks": obs_end_in_oracle_tb,
            "last_frame_pts": last_frame_pts,
            "last_duration_ticks": last_dur,
            "time_base": tb_str,
            "duration_source": source_label,
            "delta_ticks": delta_ticks,
            "tolerance_ticks": tol,
        }
        return base_info, err

    base_info["passed"] = True
    base_info["code"] = None
    return base_info, None


def validate_raw_stream_against_oracle(
    oracle: FrameStreamOracle,
    raw_bytes: bytes,
    pts_list: Sequence[int],
    *,
    stream_errors: list[dict[str, Any]] | None = None,
    stream_metadata: dict[str, Any] | None = None,
    last_frame_duration: int | None = None,
    last_frame_pkt_duration: int | None = None,
    last_packet_duration: int | None = None,
    packet_duration_conflict: bool = False,
    observed_tb: Fraction | None = None,
    duration_source: str = "frame.duration",
    check_end_time: bool = False,
) -> ValidationReport:
    """Validate decoded raw grayscale frames and per-frame PTS ticks against an oracle."""
    frame_size = oracle.frame_byte_size
    expected_count = oracle.frame_count

    errors_codes: list[str] = []
    s_errors = list(stream_errors or [])
    s_meta = dict(stream_metadata or {})
    first_error: dict[str, Any] | None = None
    first_content_error: dict[str, Any] | None = None
    first_pts_error: dict[str, Any] | None = None
    error_samples: list[dict[str, Any]] = []
    total_errors = 0

    for se in s_errors:
        _record_code(errors_codes, se["code"])
        total_errors += 1
        _write_error_sample(se, error_samples, None)
        if first_error is None:
            first_error = se

    byte_remainder = len(raw_bytes) % frame_size
    observed_frame_count = len(raw_bytes) // frame_size
    observed_pts_count = len(pts_list)

    if byte_remainder != 0 or observed_frame_count != expected_count or observed_pts_count != expected_count:
        err = {
            "code": "FAIL_LENGTH_MISMATCH",
            "expected_frame_count": expected_count,
            "observed_frame_count": observed_frame_count,
            "observed_pts_count": observed_pts_count,
            "trailing_bytes": byte_remainder,
        }
        _record_code(errors_codes, "FAIL_LENGTH_MISMATCH")
        total_errors += 1
        _write_error_sample(err, error_samples, None)
        if first_error is None:
            first_error = err

    if byte_remainder != 0:
        trunc_err = {
            "code": "FAIL_TRUNCATED_FRAME",
            "frame_index": observed_frame_count,
            "observed_bytes": byte_remainder,
            "expected_frame_bytes": frame_size,
        }
        _record_code(errors_codes, "FAIL_TRUNCATED_FRAME")
        total_errors += 1
        _write_error_sample(trunc_err, error_samples, None)
        if first_error is None:
            first_error = trunc_err

    if observed_frame_count > expected_count:
        extra_err = {
            "code": "FAIL_EXTRA_FRAMES",
            "expected_frame_count": expected_count,
            "observed_frame_count": observed_frame_count,
            "extra_frame_count": observed_frame_count - expected_count,
        }
        _record_code(errors_codes, "FAIL_EXTRA_FRAMES")
        total_errors += 1
        _write_error_sample(extra_err, error_samples, None)
        if first_error is None:
            first_error = extra_err

    comparable_frames = min(observed_frame_count, expected_count)
    content_error_count = 0
    zero_frame = bytes(frame_size)

    for idx in range(comparable_frames):
        expected_id = oracle.expected_frame_id_at(idx)
        expected_pixels = encode_frame_id_bytes(
            expected_id, width=oracle.width, height=oracle.height, id_bytes=oracle.id_bytes
        )
        actual_pixels = raw_bytes[idx * frame_size : (idx + 1) * frame_size]

        matched = (
            actual_pixels == expected_pixels
            if oracle.pixel_error == 0
            else _max_pixel_diff(actual_pixels, expected_pixels) <= oracle.pixel_error
        )
        if not matched:
            content_error_count += 1
            _record_code(errors_codes, "FAIL_FRAME_CONTENT_MISMATCH")
            err = {
                "code": "FAIL_FRAME_CONTENT_MISMATCH",
                "frame_index": idx,
                "expected_id": expected_id,
                "observed_id": _detect_uniform_frame_id(actual_pixels, id_bytes=oracle.id_bytes),
                "is_all_black": actual_pixels == zero_frame,
                "max_pixel_diff": _max_pixel_diff(actual_pixels, expected_pixels),
                "pixel_error_tolerance": oracle.pixel_error,
            }
            _write_error_sample(err, error_samples, None)
            if first_content_error is None:
                first_content_error = err
                if first_error is None:
                    first_error = first_content_error

    total_errors += content_error_count

    comparable_pts = min(observed_pts_count, expected_count)
    pts_error_count = 0
    non_monotonic_pts_count = 0

    if comparable_pts > 0:
        first_expected_pts = oracle.expected_pts_at(0)
        first_observed_pts = pts_list[0]
        if abs(first_observed_pts - first_expected_pts) > oracle.pts_tolerance_ticks:
            _record_code(errors_codes, "FAIL_PTS_ORIGIN_MISMATCH")
            origin_err = {
                "code": "FAIL_PTS_ORIGIN_MISMATCH",
                "frame_index": 0,
                "expected_pts": first_expected_pts,
                "observed_pts": first_observed_pts,
                "delta_ticks": first_observed_pts - first_expected_pts,
                "tolerance_ticks": oracle.pts_tolerance_ticks,
            }
            _write_error_sample(origin_err, error_samples, None)
            if first_pts_error is None:
                first_pts_error = origin_err
            if first_error is None:
                first_error = origin_err

    prev_pts: int | None = None
    for idx in range(comparable_pts):
        observed_pts = pts_list[idx]
        expected_pts = oracle.expected_pts_at(idx)
        delta = observed_pts - expected_pts

        if prev_pts is not None and observed_pts <= prev_pts:
            non_monotonic_pts_count += 1
            _record_code(errors_codes, "FAIL_PTS_NON_MONOTONIC")
            nm_err = {
                "code": "FAIL_PTS_NON_MONOTONIC",
                "frame_index": idx,
                "prev_pts": prev_pts,
                "observed_pts": observed_pts,
            }
            _write_error_sample(nm_err, error_samples, None)
            if first_pts_error is None:
                first_pts_error = nm_err
            if first_error is None:
                first_error = nm_err
        prev_pts = observed_pts

        if abs(delta) > oracle.pts_tolerance_ticks:
            pts_error_count += 1
            _record_code(errors_codes, "FAIL_PTS_MISMATCH")
            pts_err = {
                "code": "FAIL_PTS_MISMATCH",
                "frame_index": idx,
                "expected_pts": expected_pts,
                "observed_pts": observed_pts,
                "delta_ticks": delta,
                "tolerance_ticks": oracle.pts_tolerance_ticks,
            }
            _write_error_sample(pts_err, error_samples, None)
            if first_pts_error is None:
                first_pts_error = pts_err
                if first_error is None:
                    first_error = first_pts_error

    total_errors += pts_error_count + non_monotonic_pts_count

    end_time_check: dict[str, Any] | None = None
    if check_end_time:
        last_pts = pts_list[-1] if pts_list else None
        f_dur = last_frame_duration if duration_source == "frame.duration" else None
        fp_dur = (
            last_frame_pkt_duration
            if last_frame_pkt_duration is not None
            else (last_frame_duration if duration_source == "frame.pkt_duration" else None)
        )
        p_dur = (
            last_packet_duration
            if last_packet_duration is not None
            else (last_frame_duration if duration_source == "packet.duration" else None)
        )
        end_time_check, end_err = _evaluate_end_time(
            oracle,
            last_frame_pts=last_pts,
            frame_duration=f_dur,
            frame_pkt_duration=fp_dur,
            packet_duration=p_dur,
            observed_tb=observed_tb,
            packet_duration_conflict=packet_duration_conflict,
        )
        if end_err is not None:
            _record_code(errors_codes, end_err["code"])
            total_errors += 1
            _write_error_sample(end_err, error_samples, None)
            if first_error is None:
                first_error = end_err

    return ValidationReport(
        passed=(total_errors == 0 and len(errors_codes) == 0),
        error_codes=errors_codes,
        total_errors=total_errors,
        expected_frame_count=expected_count,
        observed_frame_count=observed_frame_count,
        observed_pts_count=observed_pts_count,
        content_error_count=content_error_count,
        pts_error_count=pts_error_count,
        non_monotonic_pts_count=non_monotonic_pts_count,
        first_error=first_error,
        first_content_error=first_content_error,
        first_pts_error=first_pts_error,
        end_time_check=end_time_check,
        stream_errors=s_errors,
        stream_metadata=s_meta,
        error_samples=error_samples,
    )


def _stream_ffprobe_frames(
    ffprobe_path: str,
    target: Path,
    oracle: FrameStreamOracle,
    *,
    timeout_s: float,
    error_codes: list[str],
    error_samples: list[dict[str, Any]],
    jsonl_fh: TextIO | None,
    stream_index: int | None = None,
) -> dict[str, Any]:
    """Stream selected video frame PTS and last display-order duration from ffprobe in O(1) memory."""
    stream_selector = str(stream_index) if stream_index is not None else "v:0"
    timed_out = False
    observed_pts_count = 0
    missing_pts_count = 0
    pts_error_count = 0
    non_monotonic_pts_count = 0
    first_pts_error: dict[str, Any] | None = None
    prev_pts: int | None = None
    last_frame_pts: int | None = None
    last_frame_duration: int | None = None
    last_frame_pkt_duration: int | None = None

    with tempfile.TemporaryFile() as stderr_fh:
        proc = subprocess.Popen(
            [
                ffprobe_path,
                "-v",
                "error",
                "-select_streams",
                stream_selector,
                "-show_entries",
                "frame=pts,duration,pkt_duration",
                "-of",
                "compact=p=0",
                str(target),
            ],
            stdout=subprocess.PIPE,
            stderr=stderr_fh,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

        def _kill_on_timeout() -> None:
            nonlocal timed_out
            timed_out = True
            try:
                proc.kill()
            except OSError:
                pass

        timer = threading.Timer(timeout_s, _kill_on_timeout)
        timer.start()
        try:
            assert proc.stdout is not None
            for raw_line in proc.stdout:
                line = raw_line.strip()
                if not line:
                    continue
                kv = _parse_compact_kv_line(line)
                pts_val = _parse_optional_int(kv.get("pts"))
                if pts_val is None:
                    missing_pts_count += 1
                    continue

                idx = observed_pts_count
                observed_pts_count += 1
                last_frame_pts = pts_val
                last_frame_duration = _parse_optional_int(kv.get("duration"))
                last_frame_pkt_duration = _parse_optional_int(kv.get("pkt_duration"))

                if idx < oracle.frame_count:
                    expected_pts = oracle.expected_pts_at(idx)
                    delta = pts_val - expected_pts

                    if idx == 0 and abs(delta) > oracle.pts_tolerance_ticks:
                        _record_code(error_codes, "FAIL_PTS_ORIGIN_MISMATCH")
                        origin_err = {
                            "code": "FAIL_PTS_ORIGIN_MISMATCH",
                            "frame_index": 0,
                            "expected_pts": expected_pts,
                            "observed_pts": pts_val,
                            "delta_ticks": delta,
                            "tolerance_ticks": oracle.pts_tolerance_ticks,
                        }
                        _write_error_sample(origin_err, error_samples, jsonl_fh)
                        if first_pts_error is None:
                            first_pts_error = origin_err

                    if prev_pts is not None and pts_val <= prev_pts:
                        non_monotonic_pts_count += 1
                        _record_code(error_codes, "FAIL_PTS_NON_MONOTONIC")
                        nm_err = {
                            "code": "FAIL_PTS_NON_MONOTONIC",
                            "frame_index": idx,
                            "prev_pts": prev_pts,
                            "observed_pts": pts_val,
                        }
                        _write_error_sample(nm_err, error_samples, jsonl_fh)
                        if first_pts_error is None:
                            first_pts_error = nm_err

                    if abs(delta) > oracle.pts_tolerance_ticks:
                        pts_error_count += 1
                        _record_code(error_codes, "FAIL_PTS_MISMATCH")
                        pts_err = {
                            "code": "FAIL_PTS_MISMATCH",
                            "frame_index": idx,
                            "expected_pts": expected_pts,
                            "observed_pts": pts_val,
                            "delta_ticks": delta,
                            "tolerance_ticks": oracle.pts_tolerance_ticks,
                        }
                        _write_error_sample(pts_err, error_samples, jsonl_fh)
                        if first_pts_error is None:
                            first_pts_error = pts_err

                prev_pts = pts_val

            proc.wait(timeout=5.0)
        finally:
            timer.cancel()
            if proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass
                proc.wait(timeout=5.0)
            if proc.stdout is not None:
                proc.stdout.close()

        stderr_fh.seek(0)
        stderr_txt = stderr_fh.read().decode("utf-8", errors="replace").strip()

    if timed_out:
        raise ValidatorEnvironmentError(
            code="E_VALIDATOR_TIMEOUT",
            message=f"ffprobe frame stream timed out after {timeout_s}s for {target}",
        )

    return {
        "returncode": proc.returncode,
        "stderr": stderr_txt,
        "observed_pts_count": observed_pts_count,
        "missing_pts_count": missing_pts_count,
        "pts_error_count": pts_error_count,
        "non_monotonic_pts_count": non_monotonic_pts_count,
        "first_pts_error": first_pts_error,
        "last_frame_pts": last_frame_pts,
        "last_frame_duration": last_frame_duration,
        "last_frame_pkt_duration": last_frame_pkt_duration,
    }


def _stream_ffprobe_matching_packet_duration(
    ffprobe_path: str,
    target: Path,
    target_pts: int,
    *,
    timeout_s: float,
    stream_index: int | None = None,
) -> tuple[int, str, int | None, bool]:
    """Stream selected video packet PTS & duration in O(1) memory; return duration matching target_pts and conflict flag."""
    stream_selector = str(stream_index) if stream_index is not None else "v:0"
    timed_out = False
    matched_durs: set[int] = set()
    last_matched: int | None = None

    with tempfile.TemporaryFile() as stderr_fh:
        proc = subprocess.Popen(
            [
                ffprobe_path,
                "-v",
                "error",
                "-select_streams",
                stream_selector,
                "-show_entries",
                "packet=pts,duration",
                "-of",
                "compact=p=0",
                str(target),
            ],
            stdout=subprocess.PIPE,
            stderr=stderr_fh,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

        def _kill_on_timeout() -> None:
            nonlocal timed_out
            timed_out = True
            try:
                proc.kill()
            except OSError:
                pass

        timer = threading.Timer(timeout_s, _kill_on_timeout)
        timer.start()
        try:
            assert proc.stdout is not None
            for raw_line in proc.stdout:
                line = raw_line.strip()
                if not line:
                    continue
                kv = _parse_compact_kv_line(line)
                pkt_pts = _parse_optional_int(kv.get("pts"))
                if pkt_pts == target_pts:
                    dur = _parse_optional_int(kv.get("duration"))
                    if dur is not None:
                        matched_durs.add(dur)
                        last_matched = dur
            proc.wait(timeout=5.0)
        finally:
            timer.cancel()
            if proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass
                proc.wait(timeout=5.0)
            if proc.stdout is not None:
                proc.stdout.close()

        stderr_fh.seek(0)
        stderr_txt = stderr_fh.read().decode("utf-8", errors="replace").strip()

    if timed_out:
        raise ValidatorEnvironmentError(
            code="E_VALIDATOR_TIMEOUT",
            message=f"ffprobe packet stream timed out after {timeout_s}s for {target}",
        )
    conflict = len(matched_durs) > 1
    return proc.returncode, stderr_txt, (None if conflict else last_matched), conflict


def _stream_decode_and_verify_pixels(
    ffmpeg_path: str,
    target: Path,
    oracle: FrameStreamOracle,
    *,
    timeout_s: float,
    error_codes: list[str],
    error_samples: list[dict[str, Any]],
    jsonl_fh: TextIO | None,
    stream_index: int | None = None,
) -> dict[str, Any]:
    """Stream exact frame-sized chunks from ffmpeg stdout and verify each frame in O(1) memory."""
    map_selector = f"0:{stream_index}" if stream_index is not None else "0:v:0"
    frame_size = oracle.frame_byte_size
    expected_count = oracle.frame_count
    zero_frame = bytes(frame_size)

    timed_out = False
    observed_frame_count = 0
    trailing_bytes = 0
    extra_frame_count = 0
    content_error_count = 0
    first_content_error: dict[str, Any] | None = None

    with tempfile.TemporaryFile() as stderr_fh:
        proc = subprocess.Popen(
            [
                ffmpeg_path,
                "-nostdin",
                "-v",
                "error",
                "-xerror",
                "-i",
                str(target),
                "-map",
                map_selector,
                "-fps_mode",
                "passthrough",
                "-pix_fmt",
                oracle.pixel_format,
                "-f",
                "rawvideo",
                "-",
            ],
            stdout=subprocess.PIPE,
            stderr=stderr_fh,
        )

        def _kill_on_timeout() -> None:
            nonlocal timed_out
            timed_out = True
            try:
                proc.kill()
            except OSError:
                pass

        timer = threading.Timer(timeout_s, _kill_on_timeout)
        timer.start()
        try:
            assert proc.stdout is not None
            while True:
                frame_bytes = _read_exact(proc.stdout, frame_size)
                if not frame_bytes:
                    break
                if len(frame_bytes) < frame_size:
                    trailing_bytes = len(frame_bytes)
                    break

                idx = observed_frame_count
                observed_frame_count += 1

                if idx >= expected_count:
                    extra_frame_count += 1
                    continue

                expected_id = oracle.expected_frame_id_at(idx)
                expected_pixels = encode_frame_id_bytes(
                    expected_id,
                    width=oracle.width,
                    height=oracle.height,
                    id_bytes=oracle.id_bytes,
                )
                matched = (
                    frame_bytes == expected_pixels
                    if oracle.pixel_error == 0
                    else _max_pixel_diff(frame_bytes, expected_pixels) <= oracle.pixel_error
                )
                if not matched:
                    content_error_count += 1
                    _record_code(error_codes, "FAIL_FRAME_CONTENT_MISMATCH")
                    err = {
                        "code": "FAIL_FRAME_CONTENT_MISMATCH",
                        "frame_index": idx,
                        "expected_id": expected_id,
                        "observed_id": _detect_uniform_frame_id(
                            frame_bytes, id_bytes=oracle.id_bytes
                        ),
                        "is_all_black": frame_bytes == zero_frame,
                        "max_pixel_diff": _max_pixel_diff(frame_bytes, expected_pixels),
                        "pixel_error_tolerance": oracle.pixel_error,
                    }
                    _write_error_sample(err, error_samples, jsonl_fh)
                    if first_content_error is None:
                        first_content_error = err

            proc.wait(timeout=5.0)
        finally:
            timer.cancel()
            if proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass
                proc.wait(timeout=5.0)
            if proc.stdout is not None:
                proc.stdout.close()

        stderr_fh.seek(0)
        stderr_txt = stderr_fh.read().decode("utf-8", errors="replace").strip()

    if timed_out:
        raise ValidatorEnvironmentError(
            code="E_VALIDATOR_TIMEOUT",
            message=f"ffmpeg streaming decode timed out after {timeout_s}s for {target}",
        )

    return {
        "returncode": proc.returncode,
        "stderr": stderr_txt,
        "observed_frame_count": observed_frame_count,
        "trailing_bytes": trailing_bytes,
        "extra_frame_count": extra_frame_count,
        "content_error_count": content_error_count,
        "first_content_error": first_content_error,
    }


def validate_media_against_oracle(
    oracle: FrameStreamOracle,
    media_path: Path,
    *,
    timeout_s: float = 180.0,
    detail_jsonl_path: Path | None = None,
) -> ValidationReport:
    """Decode and probe a media file end-to-end in O(1) memory and verify against the oracle."""
    ffmpeg_path = _require_tool("ffmpeg")
    ffprobe_path = _require_tool("ffprobe")
    target = Path(media_path)

    if not target.is_file():
        err = {"code": "FAIL_MEDIA_MISSING", "message": f"Media file not found: {target}"}
        return ValidationReport(
            passed=False,
            error_codes=["FAIL_MEDIA_MISSING"],
            total_errors=1,
            expected_frame_count=oracle.frame_count,
            observed_frame_count=0,
            observed_pts_count=0,
            content_error_count=0,
            pts_error_count=0,
            non_monotonic_pts_count=0,
            first_error=err,
            stream_errors=[err],
            error_samples=[err],
        )

    # Step 1: Lightweight pre-decode stream header probe (no frames/packets loaded)
    try:
        probe_proc = subprocess.run(
            [
                ffprobe_path,
                "-v",
                "error",
                "-show_entries",
                "stream=index,codec_type,codec_name,width,height,pix_fmt,r_frame_rate,avg_frame_rate,time_base:stream_disposition=default,attached_pic",
                "-of",
                "json",
                str(target),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=min(timeout_s, 60.0),
        )
    except subprocess.TimeoutExpired as exc:
        raise ValidatorEnvironmentError(
            code="E_VALIDATOR_TIMEOUT",
            message=f"ffprobe stream header probe timed out for {target}: {exc}",
        ) from exc

    if probe_proc.returncode != 0:
        err = {
            "code": "FAIL_DECODE_ERROR",
            "message": probe_proc.stderr.decode("utf-8", errors="replace").strip()
            or f"ffprobe exited with {probe_proc.returncode}",
        }
        return ValidationReport(
            passed=False,
            error_codes=["FAIL_DECODE_ERROR"],
            total_errors=1,
            expected_frame_count=oracle.frame_count,
            observed_frame_count=0,
            observed_pts_count=0,
            content_error_count=0,
            pts_error_count=0,
            non_monotonic_pts_count=0,
            first_error=err,
            stream_errors=[err],
            error_samples=[err],
        )

    try:
        probe_data = json.loads(probe_proc.stdout.decode("utf-8"))
    except json.JSONDecodeError as exc:
        err = {"code": "FAIL_DECODE_ERROR", "message": f"Malformed ffprobe JSON: {exc}"}
        return ValidationReport(
            passed=False,
            error_codes=["FAIL_DECODE_ERROR"],
            total_errors=1,
            expected_frame_count=oracle.frame_count,
            observed_frame_count=0,
            observed_pts_count=0,
            content_error_count=0,
            pts_error_count=0,
            non_monotonic_pts_count=0,
            first_error=err,
            stream_errors=[err],
            error_samples=[err],
        )

    streams = probe_data.get("streams", [])
    raw_video_streams = [s for s in streams if s.get("codec_type") == "video"]
    attached_pic_streams = [
        s
        for s in raw_video_streams
        if int((s.get("disposition") or {}).get("attached_pic", 0)) == 1
    ]
    video_streams = [
        s
        for s in raw_video_streams
        if int((s.get("disposition") or {}).get("attached_pic", 0)) != 1
    ]
    default_video_streams = [
        s
        for s in video_streams
        if int((s.get("disposition") or {}).get("default", 0)) == 1
    ]
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]

    stream_errors: list[dict[str, Any]] = []
    error_codes: list[str] = []
    error_samples: list[dict[str, Any]] = []

    if attached_pic_streams and not oracle.allow_attached_pic:
        stream_errors.append(
            {
                "code": "FAIL_ATTACHED_PIC_FORBIDDEN",
                "observed_count": len(attached_pic_streams),
                "stream_indices": [s.get("index") for s in attached_pic_streams],
                "message": (
                    f"Found {len(attached_pic_streams)} attached_pic stream(s) while "
                    "output.allow_attached_pic is false"
                ),
            }
        )

    if not video_streams:
        stream_errors.append(
            {"code": "FAIL_NO_VIDEO_STREAM", "message": f"No playable video stream in {target}"}
        )
        for se in stream_errors:
            _record_code(error_codes, se["code"])
            _write_error_sample(se, error_samples, None)
        return ValidationReport(
            passed=False,
            error_codes=error_codes,
            total_errors=len(stream_errors),
            expected_frame_count=oracle.frame_count,
            observed_frame_count=0,
            observed_pts_count=0,
            content_error_count=0,
            pts_error_count=0,
            non_monotonic_pts_count=0,
            first_error=stream_errors[0],
            stream_errors=stream_errors,
            error_samples=error_samples,
        )

    if len(video_streams) != oracle.expected_video_stream_count:
        stream_errors.append(
            {
                "code": "FAIL_VIDEO_STREAM_COUNT",
                "expected": oracle.expected_video_stream_count,
                "observed": len(video_streams),
                "stream_indices": [s.get("index") for s in video_streams],
                "default_stream_indices": [s.get("index") for s in default_video_streams],
                "message": (
                    f"Expected exactly {oracle.expected_video_stream_count} playable video stream(s), "
                    f"found {len(video_streams)}"
                ),
            }
        )

    if len(default_video_streams) > 1:
        stream_errors.append(
            {
                "code": "FAIL_MULTIPLE_DEFAULT_VIDEO_STREAMS",
                "default_stream_indices": [s.get("index") for s in default_video_streams],
                "message": (
                    f"Multiple video streams ({len(default_video_streams)}) have disposition.default=1: "
                    f"{[s.get('index') for s in default_video_streams]}"
                ),
            }
        )

    if not oracle.audio and audio_streams:
        stream_errors.append(
            {
                "code": "FAIL_AUDIO_CONTRACT",
                "message": f"Expected audio=false, found {len(audio_streams)} audio stream(s)",
            }
        )
    elif oracle.audio and not audio_streams:
        stream_errors.append(
            {
                "code": "FAIL_AUDIO_CONTRACT",
                "message": "Expected audio=true, found 0 audio streams",
            }
        )

    # Pre-decode abort on ambiguous/forbidden stream topology before inspecting single-track headers
    if any(
        se["code"]
        in (
            "FAIL_VIDEO_STREAM_COUNT",
            "FAIL_MULTIPLE_DEFAULT_VIDEO_STREAMS",
            "FAIL_ATTACHED_PIC_FORBIDDEN",
        )
        for se in stream_errors
    ):
        for se in stream_errors:
            _record_code(error_codes, se["code"])
            _write_error_sample(se, error_samples, None)
        return ValidationReport(
            passed=False,
            error_codes=error_codes,
            total_errors=len(stream_errors),
            expected_frame_count=oracle.frame_count,
            observed_frame_count=0,
            observed_pts_count=0,
            content_error_count=0,
            pts_error_count=0,
            non_monotonic_pts_count=0,
            first_error=stream_errors[0],
            stream_errors=stream_errors,
            stream_metadata={
                "playable_video_streams": video_streams,
                "attached_pic_streams": attached_pic_streams,
            },
            error_samples=error_samples,
        )

    vstream = video_streams[0]
    selected_stream_index = int(vstream.get("index", 0))

    if vstream.get("codec_name") != oracle.codec:
        stream_errors.append(
            {
                "code": "FAIL_CODEC_MISMATCH",
                "expected": oracle.codec,
                "observed": vstream.get("codec_name"),
            }
        )
    if vstream.get("width") != oracle.width or vstream.get("height") != oracle.height:
        stream_errors.append(
            {
                "code": "FAIL_RESOLUTION_MISMATCH",
                "expected": [oracle.width, oracle.height],
                "observed": [vstream.get("width"), vstream.get("height")],
            }
        )
    if vstream.get("pix_fmt") != oracle.pixel_format:
        stream_errors.append(
            {
                "code": "FAIL_PIXEL_FORMAT_MISMATCH",
                "expected": oracle.pixel_format,
                "observed": vstream.get("pix_fmt"),
            }
        )

    observed_tb = _parse_rational(str(vstream.get("time_base", "")))
    if observed_tb != oracle.pts_time_base:
        stream_errors.append(
            {
                "code": "FAIL_TIME_BASE_MISMATCH",
                "expected": f"{oracle.pts_time_base.numerator}/{oracle.pts_time_base.denominator}",
                "observed": vstream.get("time_base"),
            }
        )

    for se in stream_errors:
        _record_code(error_codes, se["code"])
        _write_error_sample(se, error_samples, None)

    # Pre-decode abort if resolution or pixel format mismatches frame byte stride
    if any(
        se["code"] in ("FAIL_RESOLUTION_MISMATCH", "FAIL_PIXEL_FORMAT_MISMATCH")
        for se in stream_errors
    ):
        return ValidationReport(
            passed=False,
            error_codes=error_codes,
            total_errors=len(stream_errors),
            expected_frame_count=oracle.frame_count,
            observed_frame_count=0,
            observed_pts_count=0,
            content_error_count=0,
            pts_error_count=0,
            non_monotonic_pts_count=0,
            first_error=stream_errors[0],
            stream_errors=stream_errors,
            stream_metadata=vstream,
            error_samples=error_samples,
        )

    jsonl_fh: TextIO | None = None
    try:
        if detail_jsonl_path is not None:
            detail_jsonl_path.parent.mkdir(parents=True, exist_ok=True)
            jsonl_fh = detail_jsonl_path.open("w", encoding="utf-8")
            for se in stream_errors:
                jsonl_fh.write(json.dumps(se, ensure_ascii=False) + "\n")

        # Step 2: Stream per-frame PTS & last display-order duration in O(1) memory
        frame_probe = _stream_ffprobe_frames(
            ffprobe_path,
            target,
            oracle,
            timeout_s=timeout_s,
            error_codes=error_codes,
            error_samples=error_samples,
            jsonl_fh=jsonl_fh,
            stream_index=selected_stream_index,
        )
        if frame_probe["returncode"] != 0:
            err = {
                "code": "FAIL_DECODE_ERROR",
                "message": frame_probe["stderr"]
                or f"ffprobe frame stream exited with {frame_probe['returncode']}",
            }
            stream_errors.append(err)
            _record_code(error_codes, "FAIL_DECODE_ERROR")
            _write_error_sample(err, error_samples, jsonl_fh)
            return ValidationReport(
                passed=False,
                error_codes=error_codes,
                total_errors=len(stream_errors),
                expected_frame_count=oracle.frame_count,
                observed_frame_count=0,
                observed_pts_count=frame_probe["observed_pts_count"],
                content_error_count=0,
                pts_error_count=frame_probe["pts_error_count"],
                non_monotonic_pts_count=frame_probe["non_monotonic_pts_count"],
                first_error=stream_errors[0],
                first_pts_error=frame_probe["first_pts_error"],
                stream_errors=stream_errors,
                stream_metadata=vstream,
                error_samples=error_samples,
            )

        if frame_probe["missing_pts_count"] > 0:
            mp_err = {
                "code": "FAIL_PTS_MISSING",
                "message": f"{frame_probe['missing_pts_count']} video frame(s) missing PTS",
            }
            stream_errors.append(mp_err)
            _record_code(error_codes, "FAIL_PTS_MISSING")
            _write_error_sample(mp_err, error_samples, jsonl_fh)

        # Step 3: Match selected video packet duration at last_frame_pts in O(1) memory
        packet_duration: int | None = None
        packet_duration_conflict = False
        if frame_probe["last_frame_pts"] is not None:
            pkt_rc, pkt_stderr, packet_duration, packet_duration_conflict = (
                _stream_ffprobe_matching_packet_duration(
                    ffprobe_path,
                    target,
                    frame_probe["last_frame_pts"],
                    timeout_s=timeout_s,
                    stream_index=selected_stream_index,
                )
            )
            if pkt_rc != 0:
                err = {
                    "code": "FAIL_DECODE_ERROR",
                    "message": pkt_stderr or f"ffprobe packet stream exited with {pkt_rc}",
                }
                stream_errors.append(err)
                _record_code(error_codes, "FAIL_DECODE_ERROR")
                _write_error_sample(err, error_samples, jsonl_fh)

        # Step 4: Stream frame-by-frame raw pixel decode in O(1) memory
        decode_res = _stream_decode_and_verify_pixels(
            ffmpeg_path,
            target,
            oracle,
            timeout_s=timeout_s,
            error_codes=error_codes,
            error_samples=error_samples,
            jsonl_fh=jsonl_fh,
            stream_index=selected_stream_index,
        )
        if decode_res["returncode"] != 0:
            err = {
                "code": "FAIL_DECODE_ERROR",
                "message": decode_res["stderr"]
                or f"ffmpeg decode exited with {decode_res['returncode']}",
            }
            stream_errors.append(err)
            _record_code(error_codes, "FAIL_DECODE_ERROR")
            _write_error_sample(err, error_samples, jsonl_fh)
            return ValidationReport(
                passed=False,
                error_codes=["FAIL_DECODE_ERROR"] if len(stream_errors) == 1 else error_codes,
                total_errors=len(stream_errors),
                expected_frame_count=oracle.frame_count,
                observed_frame_count=decode_res["observed_frame_count"],
                observed_pts_count=frame_probe["observed_pts_count"],
                content_error_count=decode_res["content_error_count"],
                pts_error_count=frame_probe["pts_error_count"],
                non_monotonic_pts_count=frame_probe["non_monotonic_pts_count"],
                first_error=stream_errors[0],
                first_content_error=decode_res["first_content_error"],
                first_pts_error=frame_probe["first_pts_error"],
                stream_errors=stream_errors,
                stream_metadata=vstream,
                error_samples=error_samples,
            )

        observed_frame_count = decode_res["observed_frame_count"]
        observed_pts_count = frame_probe["observed_pts_count"]
        trailing_bytes = decode_res["trailing_bytes"]
        extra_frame_count = decode_res["extra_frame_count"]

        total_errors = (
            len(stream_errors)
            + decode_res["content_error_count"]
            + frame_probe["pts_error_count"]
            + frame_probe["non_monotonic_pts_count"]
        )
        first_error: dict[str, Any] | None = stream_errors[0] if stream_errors else None

        if (
            trailing_bytes != 0
            or observed_frame_count != oracle.frame_count
            or observed_pts_count != oracle.frame_count
        ):
            len_err = {
                "code": "FAIL_LENGTH_MISMATCH",
                "expected_frame_count": oracle.frame_count,
                "observed_frame_count": observed_frame_count,
                "observed_pts_count": observed_pts_count,
                "trailing_bytes": trailing_bytes,
            }
            _record_code(error_codes, "FAIL_LENGTH_MISMATCH")
            total_errors += 1
            _write_error_sample(len_err, error_samples, jsonl_fh)
            if first_error is None:
                first_error = len_err

        if trailing_bytes != 0:
            trunc_err = {
                "code": "FAIL_TRUNCATED_FRAME",
                "frame_index": observed_frame_count,
                "observed_bytes": trailing_bytes,
                "expected_frame_bytes": oracle.frame_byte_size,
            }
            _record_code(error_codes, "FAIL_TRUNCATED_FRAME")
            total_errors += 1
            _write_error_sample(trunc_err, error_samples, jsonl_fh)
            if first_error is None:
                first_error = trunc_err

        if extra_frame_count > 0:
            extra_err = {
                "code": "FAIL_EXTRA_FRAMES",
                "expected_frame_count": oracle.frame_count,
                "observed_frame_count": observed_frame_count,
                "extra_frame_count": extra_frame_count,
            }
            _record_code(error_codes, "FAIL_EXTRA_FRAMES")
            total_errors += 1
            _write_error_sample(extra_err, error_samples, jsonl_fh)
            if first_error is None:
                first_error = extra_err

        if first_error is None and decode_res["first_content_error"] is not None:
            first_error = decode_res["first_content_error"]
        if first_error is None and frame_probe["first_pts_error"] is not None:
            first_error = frame_probe["first_pts_error"]

        # Step 5: Independent display end-time check (last display video frame PTS + duration)
        end_time_check, end_err = _evaluate_end_time(
            oracle,
            last_frame_pts=frame_probe["last_frame_pts"],
            frame_duration=frame_probe["last_frame_duration"],
            frame_pkt_duration=frame_probe["last_frame_pkt_duration"],
            packet_duration=packet_duration,
            observed_tb=observed_tb,
            packet_duration_conflict=packet_duration_conflict,
        )
        if end_err is not None:
            _record_code(error_codes, end_err["code"])
            total_errors += 1
            _write_error_sample(end_err, error_samples, jsonl_fh)
            if first_error is None:
                first_error = end_err

        return ValidationReport(
            passed=(total_errors == 0 and len(error_codes) == 0),
            error_codes=error_codes,
            total_errors=total_errors,
            expected_frame_count=oracle.frame_count,
            observed_frame_count=observed_frame_count,
            observed_pts_count=observed_pts_count,
            content_error_count=decode_res["content_error_count"],
            pts_error_count=frame_probe["pts_error_count"],
            non_monotonic_pts_count=frame_probe["non_monotonic_pts_count"],
            first_error=first_error,
            first_content_error=decode_res["first_content_error"],
            first_pts_error=frame_probe["first_pts_error"],
            end_time_check=end_time_check,
            stream_errors=stream_errors,
            stream_metadata=vstream,
            error_samples=error_samples,
        )
    finally:
        if jsonl_fh is not None:
            jsonl_fh.close()


def validate_source_media(
    plan: ScenarioPlan,
    media_path: Path,
    *,
    timeout_s: float = 180.0,
    detail_jsonl_path: Path | None = None,
) -> ValidationReport:
    """Validate a source fixture file (all input frames' IDs, PTS, and display end-time)."""
    return validate_media_against_oracle(
        compute_source_oracle(plan),
        media_path,
        timeout_s=timeout_s,
        detail_jsonl_path=detail_jsonl_path,
    )


def validate_output_media(
    plan: ScenarioPlan,
    media_path: Path,
    *,
    timeout_s: float = 180.0,
    detail_jsonl_path: Path | None = None,
) -> ValidationReport:
    """Validate a candidate engine output file against the scenario plan oracle."""
    return validate_media_against_oracle(
        compute_output_oracle(plan),
        media_path,
        timeout_s=timeout_s,
        detail_jsonl_path=detail_jsonl_path,
    )

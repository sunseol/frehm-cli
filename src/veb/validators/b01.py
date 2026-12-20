"""B01 independent O(1)-memory structural validator, quality metrics (SSIM/PSNR/VMAF), and ROI analyzer."""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Any

from veb.contracts.b01 import B01ScenarioPlan
from veb.oracle.b01 import B01StreamOracle, compute_b01_oracle
from veb.validators.b02 import ValidatorEnvironmentError, _parse_optional_int, _parse_rational, _read_exact

_SSIM_ALL_RE = re.compile(r"All:([0-9.]+)")
_PSNR_MSE_RE = re.compile(r"mse_avg:([0-9.]+)")
_PSNR_AVG_RE = re.compile(r"psnr_avg:([0-9.]+|inf)")

PSNR_METHOD_VERSION = "2.0-exact-sse-yuv420p"
EXACT_MATCH_SCOPE = "decoded_8bit_yuv420p_pixels_only"

try:
    import numpy as _np  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    _np = None


def compute_bitrate_bps(video_stream_bytes: int, display_duration_s: Fraction) -> float:
    """Exact video stream bitrate in bit/s: video_bytes * 8 / display_duration_s."""
    if display_duration_s <= 0:
        raise ValueError(f"display_duration_s must be > 0, got {display_duration_s}")
    return float(Fraction(video_stream_bytes * 8, 1) / display_duration_s)


def compute_fps_and_rtf(
    *,
    verified_frames: int,
    export_ns: int,
    source_duration_s: Fraction,
) -> tuple[float, float]:
    """Compute FPS (verified_frames / export_s) and RTF (export_s / source_duration_s)."""
    if export_ns <= 0:
        raise ValueError(f"export_ns must be > 0, got {export_ns}")
    export_s = export_ns / 1_000_000_000.0
    fps = verified_frames / export_s
    rtf = export_s / float(source_duration_s)
    return fps, rtf


def _percentile_sorted(vals: list[float], q: float) -> float:
    s = sorted(vals)
    if len(s) == 1:
        return s[0]
    pos = (len(s) - 1) * (q / 100.0)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return s[lo]
    return s[lo] + (s[hi] - s[lo]) * (pos - lo)


def parse_ssim_stats_file(stats_path: Path, *, expected_frames: int) -> dict[str, Any]:
    """Parse FFmpeg ssim stats_file and reject empty or incomplete frame counts."""
    if not stats_path.is_file():
        raise ValueError(f"SSIM stats file missing: {stats_path}")
    scores: list[float] = []
    for line in stats_path.read_text(encoding="utf-8", errors="replace").splitlines():
        m = _SSIM_ALL_RE.search(line)
        if m:
            val = float(m.group(1))
            if not math.isfinite(val):
                raise ValueError(f"Non-finite SSIM value in {stats_path}: {line}")
            scores.append(val)
    if len(scores) != expected_frames:
        raise ValueError(
            f"SSIM stats frame count mismatch: observed {len(scores)}, expected {expected_frames}"
        )
    return {
        "frame_count": len(scores),
        "mean": sum(scores) / len(scores),
        "p05": _percentile_sorted(scores, 5.0),
        "min": min(scores),
        "max": max(scores),
        "stats_file": str(stats_path),
    }


def parse_psnr_stats_file(stats_path: Path, *, expected_frames: int) -> dict[str, Any]:
    """Parse FFmpeg psnr stats_file for diagnostic reference ONLY.

    FFmpeg writes `mse_avg` rounded to 2 decimal places (`0.00`), so a zero entry in this
    text log CANNOT prove pixel-exact identity and cannot recover sub-0.01 MSE precision.
    Official PSNR and `exact_match` MUST come from `compute_exact_yuv420p_psnr_and_rois()`.
    """
    if not stats_path.is_file():
        raise ValueError(f"PSNR stats file missing: {stats_path}")
    mses: list[float] = []
    any_finite_psnr_tag = False
    for line in stats_path.read_text(encoding="utf-8", errors="replace").splitlines():
        m = _PSNR_MSE_RE.search(line)
        if m:
            val = float(m.group(1))
            if not math.isfinite(val) or val < 0.0:
                raise ValueError(f"Invalid MSE value in {stats_path}: {line}")
            mses.append(val)
            pm = _PSNR_AVG_RE.search(line)
            if pm and pm.group(1) != "inf":
                any_finite_psnr_tag = True
    if len(mses) != expected_frames:
        raise ValueError(
            f"PSNR stats frame count mismatch: observed {len(mses)}, expected {expected_frames}"
        )
    mse_total = sum(mses) / len(mses)
    max_frame_mse = max(mses)
    if mse_total == 0.0:
        # Never assert exact_match=True from a 2-decimal rounded text log without raw SSE verification
        return {
            "frame_count": len(mses),
            "mse_total": 0.0,
            "psnr_db": None,
            "min_frame_psnr_db": None,
            "exact_match": False,
            "status": "UNVERIFIED_ROUNDED_LOG_ZERO_MSE",
            "diagnostic_note": (
                "FFmpeg psnr stats log rounds mse_avg to 2 decimal places; raw SSE verification required"
                + (" (psnr_avg tag indicates non-zero error)" if any_finite_psnr_tag else "")
            ),
            "stats_file": str(stats_path),
        }
    psnr_global = 10.0 * math.log10((255.0 * 255.0) / mse_total)
    min_frame_psnr = 10.0 * math.log10((255.0 * 255.0) / max_frame_mse) if max_frame_mse > 0 else None
    return {
        "frame_count": len(mses),
        "mse_total": mse_total,
        "psnr_db": psnr_global,
        "min_frame_psnr_db": min_frame_psnr,
        "exact_match": False,
        "status": "DIAGNOSTIC_ROUNDED_LOG",
        "stats_file": str(stats_path),
    }


def _sse_8bit_bytes(buf_a: bytes, buf_b: bytes) -> int:
    """Compute exact integer sum of squared differences over 8-bit unsigned bytes without overflow."""
    if buf_a == buf_b:
        return 0
    if _np is not None:
        a = _np.frombuffer(buf_a, dtype=_np.uint8)
        b = _np.frombuffer(buf_b, dtype=_np.uint8)
        diff = _np.subtract(a, b, dtype=_np.int32)
        return int((diff * diff).sum(dtype=_np.int64))
    total = 0
    for x, y in zip(buf_a, buf_b):
        d = x - y
        total += d * d
    return total


def _align_yuv420p_roi(box: dict[str, int], width: int, height: int) -> dict[str, int]:
    """Snap ROI box to even chroma-subsampling (2x2) coordinates clamped to frame dimensions."""
    x0 = max(0, min(width - 2, int(box["x"]) & ~1))
    y0 = max(0, min(height - 2, int(box["y"]) & ~1))
    rw = max(2, min(width - x0, int(box["w"]) & ~1))
    rh = max(2, min(height - y0, int(box["h"]) & ~1))
    return {"x": x0, "y": y0, "w": rw, "h": rh}


def _roi_sse_8bit_yuv420p(
    df: bytes,
    rf: bytes,
    *,
    width: int,
    height: int,
    aligned_box: dict[str, int],
) -> int:
    """Compute exact integer SSE over Y, U, and V planes for a chroma-aligned 8-bit YUV420p ROI."""
    x0, y0, rw, rh = aligned_box["x"], aligned_box["y"], aligned_box["w"], aligned_box["h"]
    y_size = width * height
    cw = width // 2
    ch = height // 2
    u_off = y_size
    v_off = y_size + cw * ch
    cx0, cy0, crw, crh = x0 // 2, y0 // 2, rw // 2, rh // 2

    if _np is not None:
        dy = _np.frombuffer(df, dtype=_np.uint8, count=y_size).reshape((height, width))[y0 : y0 + rh, x0 : x0 + rw]
        ry = _np.frombuffer(rf, dtype=_np.uint8, count=y_size).reshape((height, width))[y0 : y0 + rh, x0 : x0 + rw]
        du = _np.frombuffer(df, dtype=_np.uint8, count=cw * ch, offset=u_off).reshape((ch, cw))[cy0 : cy0 + crh, cx0 : cx0 + crw]
        ru = _np.frombuffer(rf, dtype=_np.uint8, count=cw * ch, offset=u_off).reshape((ch, cw))[cy0 : cy0 + crh, cx0 : cx0 + crw]
        dv = _np.frombuffer(df, dtype=_np.uint8, count=cw * ch, offset=v_off).reshape((ch, cw))[cy0 : cy0 + crh, cx0 : cx0 + crw]
        rv = _np.frombuffer(rf, dtype=_np.uint8, count=cw * ch, offset=v_off).reshape((ch, cw))[cy0 : cy0 + crh, cx0 : cx0 + crw]

        diff_y = _np.subtract(dy, ry, dtype=_np.int32)
        diff_u = _np.subtract(du, ru, dtype=_np.int32)
        diff_v = _np.subtract(dv, rv, dtype=_np.int32)
        return (
            int((diff_y * diff_y).sum(dtype=_np.int64))
            + int((diff_u * diff_u).sum(dtype=_np.int64))
            + int((diff_v * diff_v).sum(dtype=_np.int64))
        )

    sse = 0
    for yy in range(y0, y0 + rh):
        off = yy * width + x0
        sse += _sse_8bit_bytes(df[off : off + rw], rf[off : off + rw])
    for cy in range(cy0, cy0 + crh):
        u_row = u_off + cy * cw + cx0
        v_row = v_off + cy * cw + cx0
        sse += _sse_8bit_bytes(df[u_row : u_row + crw], rf[u_row : u_row + crw])
        sse += _sse_8bit_bytes(df[v_row : v_row + crw], rf[v_row : v_row + crw])
    return sse


def _probe_video_dimensions(ffprobe_path: str, media: Path, stream_index: int, timeout_s: float) -> tuple[int, int] | None:
    proc = subprocess.run(
        [
            ffprobe_path, "-v", "error", "-select_streams", str(stream_index),
            "-show_entries", "stream=width,height", "-of", "json", str(media),
        ],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=min(timeout_s, 30.0),
    )
    if proc.returncode != 0:
        return None
    try:
        streams = json.loads(proc.stdout.decode("utf-8")).get("streams", [])
        if not streams:
            return None
        w = int(streams[0]["width"])
        h = int(streams[0]["height"])
        return (w, h) if (w > 0 and h > 0) else None
    except Exception:
        return None


def _finalize_psnr_record(
    *,
    frame_count: int,
    sse_total: int,
    sample_count: int,
    min_frame_psnr_db: float | None,
    stats_file: str | None = None,
    aligned_box: dict[str, int] | None = None,
) -> dict[str, Any]:
    if frame_count <= 0 or sample_count <= 0:
        rec: dict[str, Any] = {
            "method_version": PSNR_METHOD_VERSION,
            "frame_count": frame_count,
            "sse_total": sse_total,
            "sample_count": sample_count,
            "mse_total": None,
            "psnr_db": None,
            "min_frame_psnr_db": None,
            "exact_match": False,
            "exact_match_scope": EXACT_MATCH_SCOPE,
            "status": "UNMEASURABLE",
            "stats_file": stats_file,
        }
        if aligned_box is not None:
            rec["aligned_box"] = aligned_box
        return rec

    if sse_total == 0:
        rec = {
            "method_version": PSNR_METHOD_VERSION,
            "frame_count": frame_count,
            "sse_total": 0,
            "sample_count": sample_count,
            "mse_total": 0.0,
            "psnr_db": None,
            "min_frame_psnr_db": None,
            "exact_match": True,
            "exact_match_scope": EXACT_MATCH_SCOPE,
            "status": "EXACT_MATCH_MSE_ZERO",
            "stats_file": stats_file,
        }
        if aligned_box is not None:
            rec["aligned_box"] = aligned_box
        return rec

    # Exact 8-bit SDR formula: PSNR = 10 * log10(255^2 * N / SSE)
    psnr_db = 10.0 * math.log10((65025 * sample_count) / sse_total)
    rec = {
        "method_version": PSNR_METHOD_VERSION,
        "frame_count": frame_count,
        "sse_total": sse_total,
        "sample_count": sample_count,
        "mse_total": sse_total / sample_count,
        "psnr_db": psnr_db,
        "min_frame_psnr_db": min_frame_psnr_db,
        "exact_match": False,
        "exact_match_scope": EXACT_MATCH_SCOPE,
        "status": "FINITE_PSNR",
        "stats_file": stats_file,
    }
    if aligned_box is not None:
        rec["aligned_box"] = aligned_box
    return rec


def compute_exact_yuv420p_psnr_and_rois(
    ffmpeg_path: str,
    distorted: Path,
    reference: Path,
    *,
    stream_index: int,
    expected_frames: int,
    roi_boxes: dict[str, dict[str, int]] | None,
    timeout_s: float,
    stats_file: str | None = None,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Compute exact 8-bit YUV420p PSNR (full Y+U+V and chroma-aligned ROIs) in O(1) memory.

    Accumulates integer SSE per frame in int64 and across frames in arbitrary-precision
    Python int. Never loads the full video into memory and never relies on rounded text logs.
    """
    errors: list[dict[str, Any]] = []
    unmeasurable = _finalize_psnr_record(
        frame_count=0, sse_total=0, sample_count=0, min_frame_psnr_db=None, stats_file=stats_file
    )
    if expected_frames <= 0:
        errors.append({"code": "FAIL_QUALITY_LOG_INCOMPLETE", "message": f"Invalid expected_frames={expected_frames}"})
        return unmeasurable, {}, errors

    ffprobe_path = shutil.which("ffprobe") or str(Path(ffmpeg_path).with_name("ffprobe"))
    dist_dims = _probe_video_dimensions(ffprobe_path, distorted, stream_index, timeout_s)
    ref_dims = _probe_video_dimensions(ffprobe_path, reference, 0, timeout_s)
    if dist_dims is None or ref_dims is None:
        errors.append({"code": "FAIL_QUALITY_TOOL_ERROR", "message": "Unable to probe video dimensions for exact PSNR"})
        return unmeasurable, {}, errors
    if dist_dims != ref_dims:
        errors.append(
            {
                "code": "FAIL_QUALITY_TOOL_ERROR",
                "message": f"Dimension mismatch for exact PSNR: distorted={dist_dims}, reference={ref_dims}",
            }
        )
        return unmeasurable, {}, errors

    width, height = ref_dims
    if (width % 2) != 0 or (height % 2) != 0:
        errors.append(
            {
                "code": "FAIL_QUALITY_TOOL_ERROR",
                "message": f"Odd dimensions {width}x{height} unsupported for yuv420p exact PSNR",
            }
        )
        return unmeasurable, {}, errors

    frame_n = (width * height * 3) // 2
    aligned_rois: dict[str, dict[str, int]] = {}
    roi_frame_n: dict[str, int] = {}
    roi_sse_acc: dict[str, int] = {}
    roi_n_acc: dict[str, int] = {}
    roi_min_psnr: dict[str, float | None] = {}
    if roi_boxes:
        for rname, rbox in roi_boxes.items():
            ab = _align_yuv420p_roi(rbox, width, height)
            aligned_rois[rname] = ab
            roi_frame_n[rname] = (ab["w"] * ab["h"] * 3) // 2
            roi_sse_acc[rname] = 0
            roi_n_acc[rname] = 0
            roi_min_psnr[rname] = None

    dist_proc = subprocess.Popen(
        [
            ffmpeg_path, "-nostdin", "-v", "error", "-xerror",
            "-i", str(distorted), "-map", f"0:{stream_index}",
            "-fps_mode", "passthrough", "-pix_fmt", "yuv420p", "-f", "rawvideo", "-",
        ],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    ref_proc = subprocess.Popen(
        [
            ffmpeg_path, "-nostdin", "-v", "error", "-xerror",
            "-i", str(reference), "-map", "0:v:0",
            "-fps_mode", "passthrough", "-pix_fmt", "yuv420p", "-f", "rawvideo", "-",
        ],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    assert dist_proc.stdout is not None and ref_proc.stdout is not None

    frames_read = 0
    total_sse = 0
    total_n = 0
    min_frame_psnr: float | None = None
    truncated = False
    extra_frames_detected = False

    try:
        while frames_read < expected_frames:
            df = _read_exact(dist_proc.stdout, frame_n)
            rf = _read_exact(ref_proc.stdout, frame_n)
            if not df and not rf:
                break
            if len(df) != frame_n or len(rf) != frame_n:
                truncated = True
                break

            f_sse = _sse_8bit_bytes(df, rf)
            total_sse += f_sse
            total_n += frame_n
            if f_sse > 0:
                f_psnr = 10.0 * math.log10((65025 * frame_n) / f_sse)
                if min_frame_psnr is None or f_psnr < min_frame_psnr:
                    min_frame_psnr = f_psnr

            for rname, ab in aligned_rois.items():
                r_sse = _roi_sse_8bit_yuv420p(df, rf, width=width, height=height, aligned_box=ab)
                r_n = roi_frame_n[rname]
                roi_sse_acc[rname] += r_sse
                roi_n_acc[rname] += r_n
                if r_sse > 0:
                    r_psnr = 10.0 * math.log10((65025 * r_n) / r_sse)
                    cur_min = roi_min_psnr[rname]
                    if cur_min is None or r_psnr < cur_min:
                        roi_min_psnr[rname] = r_psnr

            frames_read += 1

        # Confirm neither stream has trailing frames beyond expected_frames
        if not truncated and frames_read == expected_frames:
            if dist_proc.stdout.read(1) or ref_proc.stdout.read(1):
                extra_frames_detected = True
    finally:
        dist_proc.stdout.close()
        ref_proc.stdout.close()
        dist_proc.wait(timeout=min(timeout_s, 120.0))
        ref_proc.wait(timeout=min(timeout_s, 120.0))

    if dist_proc.returncode != 0 or ref_proc.returncode != 0:
        d_err = dist_proc.stderr.read().decode("utf-8", errors="replace").strip() if dist_proc.stderr else ""
        r_err = ref_proc.stderr.read().decode("utf-8", errors="replace").strip() if ref_proc.stderr else ""
        errors.append(
            {
                "code": "FAIL_QUALITY_TOOL_ERROR",
                "message": f"Exact PSNR decode failed (dist_rc={dist_proc.returncode}, ref_rc={ref_proc.returncode}): {d_err or r_err}",
            }
        )
        return unmeasurable, {}, errors

    if truncated or extra_frames_detected or frames_read != expected_frames:
        errors.append(
            {
                "code": "FAIL_QUALITY_LOG_INCOMPLETE",
                "message": (
                    f"Exact PSNR frame stream incomplete: read={frames_read}, expected={expected_frames}, "
                    f"truncated={truncated}, extra_frames={extra_frames_detected}"
                ),
            }
        )
        return unmeasurable, {}, errors

    psnr_rec = _finalize_psnr_record(
        frame_count=frames_read,
        sse_total=total_sse,
        sample_count=total_n,
        min_frame_psnr_db=min_frame_psnr,
        stats_file=stats_file,
    )
    roi_psnr_recs: dict[str, dict[str, Any]] = {}
    for rname, ab in aligned_rois.items():
        roi_psnr_recs[rname] = _finalize_psnr_record(
            frame_count=frames_read,
            sse_total=roi_sse_acc[rname],
            sample_count=roi_n_acc[rname],
            min_frame_psnr_db=roi_min_psnr[rname],
            aligned_box=ab,
        )
    return psnr_rec, roi_psnr_recs, errors


def detect_libvmaf_support(ffmpeg_path: str) -> tuple[bool, str | None]:
    """Explicitly check for libvmaf filter (never substitutes vmafmotion)."""
    proc = subprocess.run(
        [ffmpeg_path, "-hide_banner", "-filters"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=15,
    )
    if proc.returncode != 0:
        return False, "ffmpeg -filters failed"
    txt = proc.stdout.decode("utf-8", errors="replace")
    for line in txt.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "libvmaf":
            return True, None
    return False, "ffmpeg build lacks libvmaf filter (vmafmotion is not a substitute)"


def _require_tool(name: str) -> str:
    p = shutil.which(name)
    if not p:
        raise ValidatorEnvironmentError(
            code="E_VALIDATOR_TOOL_MISSING",
            message=f"Required validator tool '{name}' not found on PATH",
        )
    return p


@dataclass
class B01ValidationReport:
    passed: bool
    error_codes: list[str]
    total_errors: int
    expected_frame_count: int
    observed_frame_count: int
    stream_errors: list[dict[str, Any]] = field(default_factory=list)
    timing_check: dict[str, Any] = field(default_factory=dict)
    content_checks: dict[str, Any] = field(default_factory=dict)
    size: dict[str, Any] = field(default_factory=dict)
    quality: dict[str, Any] = field(default_factory=dict)
    quality_measurement_ns: int | None = None
    first_error: dict[str, Any] | None = None
    status_override: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "error_codes": list(self.error_codes),
            "total_errors": self.total_errors,
            "expected_frame_count": self.expected_frame_count,
            "observed_frame_count": self.observed_frame_count,
            "first_error": self.first_error,
            "stream_errors": self.stream_errors,
            "timing_check": self.timing_check,
            "content_checks": self.content_checks,
            "size": self.size,
            "quality": self.quality,
            "quality_measurement_ns": self.quality_measurement_ns,
            "status_override": self.status_override,
        }


def _probe_stream_and_packets(
    ffprobe_path: str,
    target: Path,
    timeout_s: float,
) -> tuple[dict[str, Any] | None, str | None]:
    proc = subprocess.run(
        [
            ffprobe_path,
            "-v",
            "error",
            "-show_entries",
            (
                "stream=index,codec_type,codec_name,width,height,pix_fmt,sample_aspect_ratio,"
                "color_primaries,color_transfer,color_space,color_range,time_base,r_frame_rate,avg_frame_rate"
                ":stream_disposition=default,attached_pic"
            ),
            "-of",
            "json",
            str(target),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=min(timeout_s, 60.0),
    )
    if proc.returncode != 0:
        return None, proc.stderr.decode("utf-8", errors="replace").strip() or f"ffprobe rc={proc.returncode}"
    try:
        return json.loads(proc.stdout.decode("utf-8")), None
    except json.JSONDecodeError as exc:
        return None, f"Malformed ffprobe JSON: {exc}"


def _probe_display_frames_and_packet_bytes(
    ffprobe_path: str,
    target: Path,
    stream_index: int,
    oracle: B01StreamOracle,
    output_tb: Fraction,
    timeout_s: float,
) -> tuple[dict[str, Any], list[dict[str, Any]], int]:
    """Stream display-order frame PTS/duration and video packet byte sum in O(1) memory."""
    errors: list[dict[str, Any]] = []
    frame_proc = subprocess.Popen(
        [
            ffprobe_path,
            "-v",
            "error",
            "-select_streams",
            str(stream_index),
            "-show_entries",
            "frame=pts,duration,pkt_duration",
            "-of",
            "compact=p=0",
            str(target),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert frame_proc.stdout is not None
    observed_count = 0
    prev_pts: int | None = None
    first_pts: int | None = None
    last_pts: int | None = None
    last_dur: int | None = None
    pts_errors = 0
    non_monotonic = 0

    for raw in frame_proc.stdout:
        line = raw.strip()
        if not line:
            continue
        kv: dict[str, str] = {}
        for part in line.split("|"):
            if "=" in part:
                k, v = part.split("=", 1)
                kv[k] = v
        pts_val = _parse_optional_int(kv.get("pts"))
        if pts_val is None:
            errors.append({"code": "FAIL_PTS_MISSING", "frame_index": observed_count})
            continue
        idx = observed_count
        observed_count += 1
        if idx == 0:
            first_pts = pts_val
        if prev_pts is not None and pts_val <= prev_pts:
            non_monotonic += 1
            if non_monotonic == 1:
                errors.append(
                    {
                        "code": "FAIL_PTS_NON_MONOTONIC",
                        "frame_index": idx,
                        "prev_pts": prev_pts,
                        "observed_pts": pts_val,
                    }
                )
        if idx < oracle.frame_count:
            exp_pts = oracle.expected_pts_at(idx, output_time_base=output_tb)
            if abs(pts_val - exp_pts) > oracle.pts_tolerance_ticks:
                pts_errors += 1
                if pts_errors == 1:
                    errors.append(
                        {
                            "code": "FAIL_PTS_MISMATCH",
                            "frame_index": idx,
                            "expected_pts": exp_pts,
                            "observed_pts": pts_val,
                            "tolerance_ticks": oracle.pts_tolerance_ticks,
                        }
                    )
        prev_pts = pts_val
        last_pts = pts_val
        last_dur = _parse_optional_int(kv.get("duration")) or _parse_optional_int(kv.get("pkt_duration"))

    frame_proc.wait(timeout=min(timeout_s, 120.0))
    if frame_proc.returncode != 0:
        err_txt = frame_proc.stderr.read().strip() if frame_proc.stderr else ""
        errors.append({"code": "FAIL_DECODE_ERROR", "message": err_txt or f"ffprobe frames rc={frame_proc.returncode}"})

    if observed_count != oracle.frame_count:
        errors.append(
            {
                "code": "FAIL_FRAME_COUNT_MISMATCH",
                "expected": oracle.frame_count,
                "observed": observed_count,
            }
        )

    # Stream video packets for exact video_stream_bytes and last packet duration fallback
    pkt_proc = subprocess.Popen(
        [
            ffprobe_path,
            "-v",
            "error",
            "-select_streams",
            str(stream_index),
            "-show_entries",
            "packet=pts,duration,size",
            "-of",
            "compact=p=0",
            str(target),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert pkt_proc.stdout is not None
    video_stream_bytes = 0
    matched_last_pkt_dur: int | None = None
    for raw in pkt_proc.stdout:
        line = raw.strip()
        if not line:
            continue
        kv = {}
        for part in line.split("|"):
            if "=" in part:
                k, v = part.split("=", 1)
                kv[k] = v
        sz = _parse_optional_int(kv.get("size"))
        if sz is not None and sz > 0:
            video_stream_bytes += sz
        if last_pts is not None and _parse_optional_int(kv.get("pts")) == last_pts:
            pd = _parse_optional_int(kv.get("duration"))
            if pd is not None:
                matched_last_pkt_dur = pd
    pkt_proc.wait(timeout=min(timeout_s, 120.0))

    effective_last_dur = last_dur if last_dur is not None else matched_last_pkt_dur
    exp_end_ticks = oracle.expected_end_ticks(output_time_base=output_tb)
    obs_end_ticks = (last_pts + effective_last_dur) if (last_pts is not None and effective_last_dur is not None) else None
    if obs_end_ticks is None:
        errors.append(
            {
                "code": "FAIL_END_TIME_MISSING_DURATION",
                "message": "Could not determine display end-time from frame or packet duration",
            }
        )
    elif abs(obs_end_ticks - exp_end_ticks) > oracle.end_time_tolerance_ticks:
        errors.append(
            {
                "code": "FAIL_END_TIME_MISMATCH",
                "expected_end_ticks": exp_end_ticks,
                "observed_end_ticks": obs_end_ticks,
                "tolerance_ticks": oracle.end_time_tolerance_ticks,
            }
        )

    timing = {
        "time_base": f"{output_tb.numerator}/{output_tb.denominator}",
        "observed_frame_count": observed_count,
        "first_pts": first_pts,
        "last_pts": last_pts,
        "last_duration_ticks": effective_last_dur,
        "expected_end_ticks": exp_end_ticks,
        "observed_end_ticks": obs_end_ticks,
        "pts_error_count": pts_errors,
        "non_monotonic_pts_count": non_monotonic,
    }
    return timing, errors, video_stream_bytes


def _mean_abs_diff_luma(a: bytes, b: bytes, y_size: int, step: int = 16) -> float:
    """Fast deterministic sampled MAD over Y plane."""
    total = 0
    cnt = 0
    for i in range(0, y_size, step):
        d = a[i] - b[i]
        total += -d if d < 0 else d
        cnt += 1
    return total / max(1, cnt)


def _mean_yuv_in_box(frame: bytes, width: int, height: int, box: dict[str, int]) -> tuple[float, float, float]:
    y_size = width * height
    cw = width // 2
    ch = height // 2
    u_off = y_size
    v_off = y_size + cw * ch

    x0 = max(0, min(width - 2, box["x"] & ~1))
    y0 = max(0, min(height - 2, box["y"] & ~1))
    w = max(2, min(width - x0, box["w"] & ~1))
    h = max(2, min(height - y0, box["h"] & ~1))

    y_sum = 0
    y_cnt = 0
    for y in range(y0, y0 + h, 2):
        row = frame[y * width + x0 : y * width + x0 + w]
        y_sum += sum(row)
        y_cnt += len(row)

    u_sum = 0
    v_sum = 0
    c_cnt = 0
    cx0, cy0, cw_box, ch_box = x0 // 2, y0 // 2, w // 2, h // 2
    for cy in range(cy0, cy0 + ch_box):
        u_row = frame[u_off + cy * cw + cx0 : u_off + cy * cw + cx0 + cw_box]
        v_row = frame[v_off + cy * cw + cx0 : v_off + cy * cw + cx0 + cw_box]
        u_sum += sum(u_row)
        v_sum += sum(v_row)
        c_cnt += len(u_row)

    return y_sum / max(1, y_cnt), u_sum / max(1, c_cnt), v_sum / max(1, c_cnt)


def _evaluate_neighbor_replacement(
    curr_dist: bytes,
    curr_ref: bytes,
    nbr_ref: bytes,
    nbr_dist: bytes,
    y_size: int,
    step: int,
) -> dict[str, Any] | None:
    """Compare candidate frame against current vs neighbor reference frame.

    Returns structured detection metrics only when:
      1) the lossless reference genuinely changed between current and neighbor frames, AND
      2) the candidate frame matches the neighbor reference substantially better than
         the current reference (either globally across the frame or across the exact
         set of reference pixels that changed).
    Returns None for static scenes, genuinely repeated source frames, and normal encodes.
    """
    curr_ref_y = curr_ref[:y_size]
    nbr_ref_y = nbr_ref[:y_size]
    if curr_ref_y == nbr_ref_y:
        # Source itself is identical between current and neighbor -> never a replacement
        return None

    cd_s = curr_dist[:y_size:step]
    cr_s = curr_ref[:y_size:step]
    nr_s = nbr_ref[:y_size:step]
    nd_s = nbr_dist[:y_size:step]
    n_samples = len(cr_s)
    if n_samples == 0:
        return None

    ref_diff_sum = 0
    cand_diff_sum = 0
    err_curr_sum = 0
    err_nbr_sum = 0
    active_cnt = 0
    active_ref_sum = 0
    active_cand_sum = 0
    active_err_curr_sum = 0
    active_err_nbr_sum = 0

    for cd, cr, nr, nd in zip(cd_s, cr_s, nr_s, nd_s):
        rd = abs(cr - nr)
        cd_d = abs(cd - nd)
        ec = abs(cd - cr)
        en = abs(cd - nr)
        ref_diff_sum += rd
        cand_diff_sum += cd_d
        err_curr_sum += ec
        err_nbr_sum += en
        if rd >= 12:
            active_cnt += 1
            active_ref_sum += rd
            active_cand_sum += cd_d
            active_err_curr_sum += ec
            active_err_nbr_sum += en

    ref_mae = ref_diff_sum / n_samples
    cand_mae = cand_diff_sum / n_samples
    err_curr_mae = err_curr_sum / n_samples
    err_nbr_mae = err_nbr_sum / n_samples

    # Path 1: Global dynamic frame check (e.g. moving textures, camera motion, standard dynamic video)
    if (
        ref_mae >= 0.5
        and err_curr_mae > 0.0
        and err_nbr_mae < 0.70 * err_curr_mae
        and (err_curr_mae - err_nbr_mae) >= max(0.35, 0.25 * ref_mae)
    ):
        return {
            "matched_by": "global",
            "ref_neighbor_mae": round(ref_mae, 4),
            "cand_neighbor_mae": round(cand_mae, 4),
            "err_curr_mae": round(err_curr_mae, 4),
            "err_neighbor_mae": round(err_nbr_mae, 4),
            "neighbor_to_curr_ratio": round(err_nbr_mae / max(err_curr_mae, 1e-6), 4),
            "active_pixel_count": active_cnt,
        }

    # Path 2: Localized motion / mostly-static scene check.
    # If coarse stride saw too few changed pixels even though curr_ref_y != nbr_ref_y,
    # scan only the 4KB chunks where curr_ref_y differs from nbr_ref_y (O(changed_area)).
    if active_cnt < 16:
        chunk_sz = 4096
        fine_cnt = 0
        fine_ref_sum = 0
        fine_cand_sum = 0
        fine_ec_sum = 0
        fine_en_sum = 0
        curr_dist_y = curr_dist[:y_size]
        nbr_dist_y = nbr_dist[:y_size]
        for off in range(0, y_size, chunk_sz):
            end = min(y_size, off + chunk_sz)
            cr_c = curr_ref_y[off:end]
            nr_c = nbr_ref_y[off:end]
            if cr_c == nr_c:
                continue
            cd_c = curr_dist_y[off:end]
            nd_c = nbr_dist_y[off:end]
            for cd, cr, nr, nd in zip(cd_c, cr_c, nr_c, nd_c):
                rd = abs(cr - nr)
                if rd >= 12:
                    fine_cnt += 1
                    fine_ref_sum += rd
                    fine_cand_sum += abs(cd - nd)
                    fine_ec_sum += abs(cd - cr)
                    fine_en_sum += abs(cd - nr)
        if fine_cnt > active_cnt:
            active_cnt = fine_cnt
            active_ref_sum = fine_ref_sum
            active_cand_sum = fine_cand_sum
            active_err_curr_sum = fine_ec_sum
            active_err_nbr_sum = fine_en_sum

    if active_cnt >= 8:
        a_ref = active_ref_sum / active_cnt
        a_cand = active_cand_sum / active_cnt
        a_ec = active_err_curr_sum / active_cnt
        a_en = active_err_nbr_sum / active_cnt
        if (
            a_ref >= 16.0
            and a_ec > 0.0
            and a_en < 0.50 * a_ec
            and (a_ec - a_en) >= max(8.0, 0.35 * a_ref)
        ):
            return {
                "matched_by": "localized_active_region",
                "ref_neighbor_mae": round(ref_mae, 4),
                "cand_neighbor_mae": round(cand_mae, 4),
                "err_curr_mae": round(err_curr_mae, 4),
                "err_neighbor_mae": round(err_nbr_mae, 4),
                "neighbor_to_curr_ratio": round(a_en / max(a_ec, 1e-6), 4),
                "active_pixel_count": active_cnt,
                "active_ref_mae": round(a_ref, 4),
                "active_cand_mae": round(a_cand, 4),
                "active_err_curr_mae": round(a_ec, 4),
                "active_err_neighbor_mae": round(a_en, 4),
            }

    return None


def _stream_content_integrity_checks(
    ffmpeg_path: str,
    distorted: Path,
    reference: Path,
    *,
    stream_index: int,
    oracle: B01StreamOracle,
    color_patch_roi: dict[str, int] | None,
    timeout_s: float,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Single O(1)-memory streaming decode pass checking black frames, duplicates, 1-frame shift, single-frame replacements, and color patches."""
    width, height = oracle.width, oracle.height
    y_size = width * height
    frame_size = y_size + (y_size // 2)
    step = max(7, (y_size // 8192) | 1)

    dist_proc = subprocess.Popen(
        [
            ffmpeg_path, "-nostdin", "-v", "error", "-xerror",
            "-i", str(distorted), "-map", f"0:{stream_index}",
            "-fps_mode", "passthrough", "-pix_fmt", "yuv420p", "-f", "rawvideo", "-",
        ],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    ref_proc = subprocess.Popen(
        [
            ffmpeg_path, "-nostdin", "-v", "error", "-xerror",
            "-i", str(reference), "-map", "0:v:0",
            "-fps_mode", "passthrough", "-pix_fmt", "yuv420p", "-f", "rawvideo", "-",
        ],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    assert dist_proc.stdout is not None and ref_proc.stdout is not None

    errors: list[dict[str, Any]] = []
    frames_read = 0
    max_y_observed = 0
    # 3-frame O(1)-memory sliding window: (prev, curr, next)
    win_prev_dist: bytes | None = None
    win_prev_ref: bytes | None = None
    win_curr_dist: bytes | None = None
    win_curr_ref: bytes | None = None
    moving_ref_transitions = 0
    frozen_dist_transitions = 0
    max_frozen_streak = 0
    cur_frozen_streak = 0
    mad_same_sum = 0.0
    mad_lead_sum = 0.0  # dist[t-1] vs ref[t] (dist dropped frame 0 -> ahead by +1)
    mad_lag_sum = 0.0   # dist[t] vs ref[t-1] (dist delayed by +1)
    pair_transitions = 0
    max_patch_delta = 0.0
    single_frame_replacements: list[dict[str, Any]] = []

    def _inspect_center_frame(
        center_idx: int,
        prev_d: bytes | None,
        prev_r: bytes | None,
        curr_d: bytes,
        curr_r: bytes,
        next_d: bytes | None,
        next_r: bytes | None,
    ) -> None:
        prev_hit = (
            _evaluate_neighbor_replacement(curr_d, curr_r, prev_r, prev_d, y_size, step)
            if (prev_d is not None and prev_r is not None)
            else None
        )
        next_hit = (
            _evaluate_neighbor_replacement(curr_d, curr_r, next_r, next_d, y_size, step)
            if (next_d is not None and next_r is not None)
            else None
        )
        chosen: dict[str, Any] | None = None
        direction: str | None = None
        if prev_hit is not None and next_hit is not None:
            if prev_hit["neighbor_to_curr_ratio"] <= next_hit["neighbor_to_curr_ratio"]:
                chosen, direction = prev_hit, "previous_frame"
            else:
                chosen, direction = next_hit, "next_frame"
        elif prev_hit is not None:
            chosen, direction = prev_hit, "previous_frame"
        elif next_hit is not None:
            chosen, direction = next_hit, "next_frame"

        if chosen is not None and direction is not None:
            rec = {
                "frame_index": center_idx,
                "direction": direction,
                **chosen,
            }
            if prev_r is not None:
                rec["err_prev_mae"] = round(_mean_abs_diff_luma(curr_d, prev_r, y_size, step=step), 4)
            if next_r is not None:
                rec["err_next_mae"] = round(_mean_abs_diff_luma(curr_d, next_r, y_size, step=step), 4)
            single_frame_replacements.append(rec)

    try:
        while True:
            df = _read_exact(dist_proc.stdout, frame_size)
            rf = _read_exact(ref_proc.stdout, frame_size)
            if not df or not rf:
                break
            if len(df) < frame_size or len(rf) < frame_size:
                errors.append({"code": "FAIL_TRUNCATED_FRAME", "frame_index": frames_read})
                break

            # Sampled peak Y check for all-black detection
            frame_max_y = max(df[0:y_size:step])
            if frame_max_y > max_y_observed:
                max_y_observed = frame_max_y

            mad_same_sum += _mean_abs_diff_luma(df, rf, y_size, step=step)

            if win_curr_dist is not None and win_curr_ref is not None:
                ref_step_diff = _mean_abs_diff_luma(rf, win_curr_ref, y_size, step=step)
                dist_step_diff = _mean_abs_diff_luma(df, win_curr_dist, y_size, step=step)
                if ref_step_diff > 0.5:
                    moving_ref_transitions += 1
                    if dist_step_diff < 0.2:
                        frozen_dist_transitions += 1
                        cur_frozen_streak += 1
                        if cur_frozen_streak > max_frozen_streak:
                            max_frozen_streak = cur_frozen_streak
                    else:
                        cur_frozen_streak = 0
                mad_lead_sum += _mean_abs_diff_luma(win_curr_dist, rf, y_size, step=step)
                mad_lag_sum += _mean_abs_diff_luma(df, win_curr_ref, y_size, step=step)
                pair_transitions += 1

                # Evaluate previous center frame (frames_read - 1) now that both prev and next are available
                _inspect_center_frame(
                    frames_read - 1,
                    win_prev_dist,
                    win_prev_ref,
                    win_curr_dist,
                    win_curr_ref,
                    df,
                    rf,
                )

            # Color patch check on first and midpoint frames
            if color_patch_roi is not None and frames_read in (0, oracle.frame_count // 2):
                n_patches = 8
                pw = max(2, (color_patch_roi["w"] // n_patches) & ~1)
                ph = max(2, (color_patch_roi["h"] // 2) & ~1)
                for p_idx in range(n_patches):
                    pbox = {
                        "x": color_patch_roi["x"] + p_idx * pw,
                        "y": color_patch_roi["y"],
                        "w": pw,
                        "h": ph,
                    }
                    dy, du, dv = _mean_yuv_in_box(df, width, height, pbox)
                    ry, ru, rv = _mean_yuv_in_box(rf, width, height, pbox)
                    p_delta = max(abs(dy - ry), abs(du - ru), abs(dv - rv))
                    if p_delta > max_patch_delta:
                        max_patch_delta = p_delta

            win_prev_dist, win_prev_ref = win_curr_dist, win_curr_ref
            win_curr_dist, win_curr_ref = df, rf
            frames_read += 1

        # Evaluate final frame (frames_read - 1) against its previous neighbor
        if win_curr_dist is not None and win_curr_ref is not None and frames_read >= 2:
            _inspect_center_frame(
                frames_read - 1,
                win_prev_dist,
                win_prev_ref,
                win_curr_dist,
                win_curr_ref,
                None,
                None,
            )
    finally:
        dist_proc.stdout.close()
        ref_proc.stdout.close()
        dist_proc.wait(timeout=min(timeout_s, 60.0))
        ref_proc.wait(timeout=min(timeout_s, 60.0))

    if dist_proc.returncode != 0:
        err_txt = dist_proc.stderr.read().decode("utf-8", errors="replace").strip() if dist_proc.stderr else ""
        errors.append({"code": "FAIL_DECODE_ERROR", "message": err_txt or f"ffmpeg decode rc={dist_proc.returncode}"})

    mad_same = mad_same_sum / max(1, frames_read)
    mad_lead = mad_lead_sum / max(1, pair_transitions) if pair_transitions else mad_same
    mad_lag = mad_lag_sum / max(1, pair_transitions) if pair_transitions else mad_same
    frozen_ratio = frozen_dist_transitions / max(1, moving_ref_transitions)

    is_all_black = frames_read > 0 and max_y_observed <= 20
    is_global_frozen = moving_ref_transitions >= 5 and (frozen_ratio >= 0.15 or max_frozen_streak >= 3)
    is_global_shift = pair_transitions >= 5 and mad_same > 2.5 and min(mad_lead, mad_lag) < 0.55 * mad_same

    if is_all_black:
        errors.append(
            {
                "code": "FAIL_ALL_BLACK_OUTPUT",
                "max_y_observed": max_y_observed,
                "message": f"Decoded output is all-black (peak Y={max_y_observed} <= 20)",
            }
        )
    else:
        if is_global_frozen:
            errors.append(
                {
                    "code": "FAIL_FROZEN_OR_DUPLICATE_FRAMES",
                    "frozen_transitions": frozen_dist_transitions,
                    "moving_ref_transitions": moving_ref_transitions,
                    "frozen_ratio": round(frozen_ratio, 4),
                    "max_frozen_streak": max_frozen_streak,
                }
            )
        if is_global_shift:
            direction = "lead_1_frame" if mad_lead < mad_lag else "lag_1_frame"
            errors.append(
                {
                    "code": "FAIL_TEMPORAL_SHIFT",
                    "direction": direction,
                    "mad_aligned": round(mad_same, 4),
                    "mad_lead_1": round(mad_lead, 4),
                    "mad_lag_1": round(mad_lag, 4),
                }
            )
        if not is_global_frozen and not is_global_shift and single_frame_replacements:
            first_hit = single_frame_replacements[0]
            errors.append(
                {
                    "code": "FAIL_SINGLE_FRAME_REPLACEMENT",
                    "count": len(single_frame_replacements),
                    "first_frame_index": first_hit["frame_index"],
                    "direction": first_hit["direction"],
                    "matched_by": first_hit["matched_by"],
                    "ref_neighbor_mae": first_hit["ref_neighbor_mae"],
                    "cand_neighbor_mae": first_hit["cand_neighbor_mae"],
                    "err_curr_mae": first_hit["err_curr_mae"],
                    "err_neighbor_mae": first_hit["err_neighbor_mae"],
                    "neighbor_to_curr_ratio": first_hit["neighbor_to_curr_ratio"],
                    "detections": single_frame_replacements[:8],
                }
            )
        if color_patch_roi is not None and max_patch_delta > oracle.max_color_patch_delta:
            errors.append(
                {
                    "code": "FAIL_COLOR_PATCH_MISMATCH",
                    "max_yuv_delta": round(max_patch_delta, 4),
                    "tolerance": oracle.max_color_patch_delta,
                }
            )

    summary = {
        "frames_checked": frames_read,
        "max_y_observed": max_y_observed,
        "frozen_transitions": frozen_dist_transitions,
        "moving_ref_transitions": moving_ref_transitions,
        "frozen_ratio": round(frozen_ratio, 4),
        "max_frozen_streak": max_frozen_streak,
        "mad_aligned": round(mad_same, 4),
        "mad_lead_1": round(mad_lead, 4),
        "mad_lag_1": round(mad_lag, 4),
        "single_frame_replacement_count": len(single_frame_replacements),
        "single_frame_replacements": single_frame_replacements[:8],
        "max_color_patch_yuv_delta": round(max_patch_delta, 4),
    }
    return summary, errors


def _measure_quality_metrics(
    ffmpeg_path: str,
    distorted: Path,
    reference: Path,
    *,
    stream_index: int,
    expected_frames: int,
    require_vmaf: bool,
    roi_boxes: dict[str, dict[str, int]] | None,
    work_dir: Path,
    timeout_s: float,
    measure_vmaf: bool = True,
) -> tuple[dict[str, Any], list[dict[str, Any]], int, str | None]:
    """Measure SSIM, PSNR, ROI SSIM/PSNR, and optional libvmaf with fixed distorted-vs-reference ordering."""
    q_start = time.perf_counter_ns()
    work_dir.mkdir(parents=True, exist_ok=True)
    ssim_log = (work_dir / "ssim_frames.log").resolve()
    psnr_log = (work_dir / "psnr_frames.log").resolve()
    errors: list[dict[str, Any]] = []

    # Fixed order: input 0 = distorted, input 1 = reference; after Step 1 verified frame count & PTS,
    # index-align frames via settb=AVTB,setpts=N so MP4 (1/15360) vs MKV (1/1000) never trigger framesync dupes.
    filter_complex = (
        f"[0:{stream_index}]settb=AVTB,setpts=N,split=2[d1][d2];"
        f"[1:v:0]settb=AVTB,setpts=N,split=2[r1][r2];"
        f"[d1][r1]ssim=stats_file={ssim_log};"
        f"[d2][r2]psnr=stats_file={psnr_log}"
    )
    proc = subprocess.run(
        [
            ffmpeg_path, "-nostdin", "-v", "error",
            "-i", str(distorted), "-i", str(reference),
            "-filter_complex", filter_complex,
            "-f", "null", "-",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=min(timeout_s, 180.0),
    )
    if proc.returncode != 0:
        err_txt = proc.stderr.decode("utf-8", errors="replace").strip()
        errors.append({"code": "FAIL_QUALITY_TOOL_ERROR", "message": err_txt or f"ssim/psnr rc={proc.returncode}"})
        return {}, errors, time.perf_counter_ns() - q_start, None

    try:
        ssim_summary = parse_ssim_stats_file(ssim_log, expected_frames=expected_frames)
        diag_psnr_summary = parse_psnr_stats_file(psnr_log, expected_frames=expected_frames)
    except ValueError as exc:
        errors.append({"code": "FAIL_QUALITY_LOG_INCOMPLETE", "message": str(exc)})
        return {}, errors, time.perf_counter_ns() - q_start, None

    # Exact O(1)-memory 8-bit YUV420p SSE computation for full frame and all selected ROIs
    selected_rois: dict[str, dict[str, int]] = {}
    if roi_boxes:
        for roi_name, box in roi_boxes.items():
            if roi_name in ("static_detail_text", "primary_roi", "color_patches"):
                selected_rois[roi_name] = box

    psnr_summary, exact_roi_psnrs, sse_errors = compute_exact_yuv420p_psnr_and_rois(
        ffmpeg_path,
        distorted,
        reference,
        stream_index=stream_index,
        expected_frames=expected_frames,
        roi_boxes=selected_rois or None,
        timeout_s=timeout_s,
        stats_file=str(psnr_log),
    )
    if sse_errors:
        errors.extend(sse_errors)
        return {}, errors, time.perf_counter_ns() - q_start, None
    psnr_summary["ffmpeg_diagnostic_psnr_db"] = diag_psnr_summary.get("psnr_db")

    # ROI quality metrics for critical text/detail/color regions (SSIM via FFmpeg crop + exact SSE PSNR)
    roi_metrics: dict[str, Any] = {}
    for roi_name, box in selected_rois.items():
        ab = exact_roi_psnrs[roi_name]["aligned_box"]
        r_ssim = (work_dir / f"roi_{roi_name}_ssim.log").resolve()
        crop = f"crop={ab['w']}:{ab['h']}:{ab['x']}:{ab['y']}"
        r_fc = (
            f"[0:{stream_index}]settb=AVTB,setpts=N,{crop}[d1];"
            f"[1:v:0]settb=AVTB,setpts=N,{crop}[r1];"
            f"[d1][r1]ssim=stats_file={r_ssim}"
        )
        rp = subprocess.run(
            [
                ffmpeg_path, "-nostdin", "-v", "error",
                "-i", str(distorted), "-i", str(reference),
                "-filter_complex", r_fc,
                "-f", "null", "-",
            ],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=min(timeout_s, 120.0),
        )
        if rp.returncode == 0:
            try:
                roi_metrics[roi_name] = {
                    "box": ab,
                    "ssim": parse_ssim_stats_file(r_ssim, expected_frames=expected_frames),
                    "psnr": exact_roi_psnrs[roi_name],
                }
            except ValueError:
                pass

    # Optional VMAF measurement (never substitutes vmafmotion; UNSUPPORTED if require_vmaf and absent)
    status_override: str | None = None
    vmaf_summary: dict[str, Any]
    if not measure_vmaf and not require_vmaf:
        vmaf_summary = {
            "available": False,
            "mean": None,
            "p05": None,
            "min": None,
            "model": None,
            "missing_reason": "Skipped during intermediate SSIM search sweep (measured on locked re-verification)",
        }
    else:
        has_vmaf, vmaf_reason = detect_libvmaf_support(ffmpeg_path)
        if not has_vmaf:
            vmaf_summary = {
                "available": False,
                "mean": None,
                "p05": None,
                "min": None,
                "model": None,
                "missing_reason": vmaf_reason,
            }
            if require_vmaf:
                status_override = "UNSUPPORTED"
                errors.append({"code": "E_VMAF_UNSUPPORTED", "message": vmaf_reason or "libvmaf unavailable"})
        else:
            vmaf_log = (work_dir / "vmaf_frames.json").resolve()
            vp = subprocess.run(
                [
                    ffmpeg_path, "-nostdin", "-v", "error",
                    "-i", str(distorted), "-i", str(reference),
                    "-filter_complex",
                    f"[0:{stream_index}]settb=AVTB,setpts=N[d];[1:v:0]settb=AVTB,setpts=N[r];[d][r]libvmaf=log_fmt=json:log_path={vmaf_log}",
                    "-f", "null", "-",
                ],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=min(timeout_s, 180.0),
            )
            if vp.returncode == 0 and vmaf_log.is_file():
                try:
                    vdata = json.loads(vmaf_log.read_text(encoding="utf-8"))
                    vframes = [float(f["metrics"]["vmaf"]) for f in vdata.get("frames", []) if "vmaf" in f.get("metrics", {})]
                    if len(vframes) == expected_frames:
                        vmaf_summary = {
                            "available": True,
                            "frame_count": len(vframes),
                            "mean": sum(vframes) / len(vframes),
                            "p05": _percentile_sorted(vframes, 5.0),
                            "min": min(vframes),
                            "model": vdata.get("version", "libvmaf-builtin"),
                            "log_file": str(vmaf_log),
                            "missing_reason": None,
                        }
                    else:
                        vmaf_summary = {
                            "available": False,
                            "mean": None,
                            "p05": None,
                            "min": None,
                            "model": None,
                            "missing_reason": f"libvmaf frame count mismatch ({len(vframes)} != {expected_frames})",
                        }
                        if require_vmaf:
                            errors.append({"code": "FAIL_QUALITY_LOG_INCOMPLETE", "message": vmaf_summary["missing_reason"]})
                except Exception as exc:
                    vmaf_summary = {"available": False, "mean": None, "p05": None, "min": None, "model": None, "missing_reason": str(exc)}
                    if require_vmaf:
                        errors.append({"code": "FAIL_QUALITY_TOOL_ERROR", "message": str(exc)})
            else:
                msg = vp.stderr.decode("utf-8", errors="replace").strip() or f"libvmaf rc={vp.returncode}"
                vmaf_summary = {"available": False, "mean": None, "p05": None, "min": None, "model": None, "missing_reason": msg}
                if require_vmaf:
                    status_override = "UNSUPPORTED"
                    errors.append({"code": "E_VMAF_UNSUPPORTED", "message": msg})

    quality_ns = time.perf_counter_ns() - q_start
    quality_payload = {
        "order": {"input_0": "distorted", "input_1": "reference"},
        "ssim": ssim_summary,
        "psnr": psnr_summary,
        "vmaf": vmaf_summary,
        "roi_metrics": roi_metrics,
    }
    return quality_payload, errors, quality_ns, status_override


def validate_b01_source(plan: B01ScenarioPlan, source_media: Path) -> B01ValidationReport:
    """Validate a B01 lossless FFV1 source fixture against the source oracle."""
    return validate_b01_output(
        plan,
        source_media,
        reference_media=None,
        source_manifest=None,
        work_dir=None,
        role="source",
    )


def validate_b01_output(
    plan: B01ScenarioPlan,
    media_path: Path,
    *,
    reference_media: Path | None = None,
    source_manifest: dict[str, Any] | None = None,
    work_dir: Path | None = None,
    role: str = "output",
    check_output_codec: bool = True,
    timeout_s: float = 180.0,
    measure_vmaf: bool = True,
) -> B01ValidationReport:
    """Full structural, display-order timing, content-integrity, size, and quality validation for B01."""
    ffmpeg_path = _require_tool("ffmpeg")
    ffprobe_path = _require_tool("ffprobe")
    oracle = compute_b01_oracle(plan, role=role)
    target = Path(media_path)

    if not target.is_file():
        err = {"code": "FAIL_MEDIA_MISSING", "message": f"Media file not found: {target}"}
        return B01ValidationReport(
            passed=False,
            error_codes=["FAIL_MEDIA_MISSING"],
            total_errors=1,
            expected_frame_count=oracle.frame_count,
            observed_frame_count=0,
            stream_errors=[err],
            first_error=err,
        )

    probe_data, probe_err = _probe_stream_and_packets(ffprobe_path, target, timeout_s=timeout_s)
    if probe_data is None:
        err = {"code": "FAIL_DECODE_ERROR", "message": probe_err or "ffprobe failed"}
        return B01ValidationReport(
            passed=False,
            error_codes=["FAIL_DECODE_ERROR"],
            total_errors=1,
            expected_frame_count=oracle.frame_count,
            observed_frame_count=0,
            stream_errors=[err],
            first_error=err,
        )

    streams = probe_data.get("streams", [])
    raw_video = [s for s in streams if s.get("codec_type") == "video"]
    attached_pics = [s for s in raw_video if int((s.get("disposition") or {}).get("attached_pic", 0)) == 1]
    video_streams = [s for s in raw_video if int((s.get("disposition") or {}).get("attached_pic", 0)) != 1]
    default_videos = [s for s in video_streams if int((s.get("disposition") or {}).get("default", 0)) == 1]
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]

    all_errors: list[dict[str, Any]] = []
    if attached_pics and not oracle.allow_attached_pic:
        all_errors.append({"code": "FAIL_ATTACHED_PIC_FORBIDDEN", "observed_count": len(attached_pics)})
    if not video_streams:
        all_errors.append({"code": "FAIL_NO_VIDEO_STREAM", "message": f"No playable video stream in {target}"})
    elif len(video_streams) != oracle.expected_video_stream_count:
        all_errors.append(
            {
                "code": "FAIL_VIDEO_STREAM_COUNT",
                "expected": oracle.expected_video_stream_count,
                "observed": len(video_streams),
            }
        )
    if len(default_videos) > 1:
        all_errors.append({"code": "FAIL_MULTIPLE_DEFAULT_VIDEO_STREAMS", "count": len(default_videos)})
    if not oracle.audio and audio_streams:
        all_errors.append({"code": "FAIL_AUDIO_CONTRACT", "observed_audio_streams": len(audio_streams)})
    elif oracle.audio and not audio_streams:
        all_errors.append({"code": "FAIL_AUDIO_CONTRACT", "observed_audio_streams": 0})

    if all_errors:
        codes = list(dict.fromkeys(e["code"] for e in all_errors))
        return B01ValidationReport(
            passed=False,
            error_codes=codes,
            total_errors=len(all_errors),
            expected_frame_count=oracle.frame_count,
            observed_frame_count=0,
            stream_errors=all_errors,
            first_error=all_errors[0],
        )

    vs = video_streams[0]
    stream_idx = int(vs.get("index", 0))
    if check_output_codec and vs.get("codec_name") != oracle.codec:
        all_errors.append(
            {"code": "FAIL_CODEC_MISMATCH", "expected": oracle.codec, "observed": vs.get("codec_name")}
        )
    if vs.get("width") != oracle.width or vs.get("height") != oracle.height:
        all_errors.append(
            {
                "code": "FAIL_RESOLUTION_MISMATCH",
                "expected": [oracle.width, oracle.height],
                "observed": [vs.get("width"), vs.get("height")],
            }
        )
    if vs.get("pix_fmt") != oracle.pixel_format:
        all_errors.append(
            {"code": "FAIL_PIXEL_FORMAT_MISMATCH", "expected": oracle.pixel_format, "observed": vs.get("pix_fmt")}
        )
    obs_sar = vs.get("sample_aspect_ratio")
    if obs_sar not in (oracle.sar, "1:1", None):
        all_errors.append({"code": "FAIL_SAR_MISMATCH", "expected": oracle.sar, "observed": obs_sar})

    color_mismatches: dict[str, Any] = {}
    for ff_key, exp_val in (
        ("color_primaries", oracle.color_primaries),
        ("color_transfer", oracle.color_trc),
        ("color_space", oracle.colorspace),
        ("color_range", oracle.color_range),
    ):
        obs_val = vs.get(ff_key)
        if obs_val != exp_val:
            color_mismatches[ff_key] = {"expected": exp_val, "observed": obs_val}
    if color_mismatches:
        all_errors.append({"code": "FAIL_COLOR_METADATA_MISMATCH", "mismatches": color_mismatches})

    output_tb = _parse_rational(str(vs.get("time_base", "")))
    if output_tb is None:
        all_errors.append({"code": "FAIL_TIME_BASE_MISMATCH", "observed": vs.get("time_base")})
        codes = list(dict.fromkeys(e["code"] for e in all_errors))
        return B01ValidationReport(
            passed=False,
            error_codes=codes,
            total_errors=len(all_errors),
            expected_frame_count=oracle.frame_count,
            observed_frame_count=0,
            stream_errors=all_errors,
            first_error=all_errors[0],
        )

    timing, timing_errors, video_stream_bytes = _probe_display_frames_and_packet_bytes(
        ffprobe_path, target, stream_idx, oracle, output_tb, timeout_s=timeout_s
    )
    all_errors.extend(timing_errors)

    file_size_bytes = target.stat().st_size
    bitrate_bps = compute_bitrate_bps(video_stream_bytes, oracle.source_duration_s) if video_stream_bytes > 0 else 0.0
    size_payload = {
        "file_size_bytes": file_size_bytes,
        "video_stream_bytes": video_stream_bytes,
        "container_overhead_bytes": max(0, file_size_bytes - video_stream_bytes),
        "video_bitrate_bps": bitrate_bps,
        "display_duration_s": float(oracle.source_duration_s),
    }

    content_checks: dict[str, Any] = {}
    quality_payload: dict[str, Any] = {}
    quality_ns: int | None = None
    status_override: str | None = None

    # Only run reference-compared pixel/quality checks if resolution/pix_fmt/frame_count are aligned
    can_compare_ref = (
        reference_media is not None
        and Path(reference_media).is_file()
        and timing["observed_frame_count"] == oracle.frame_count
        and not any(
            e["code"] in ("FAIL_RESOLUTION_MISMATCH", "FAIL_PIXEL_FORMAT_MISMATCH", "FAIL_FRAME_COUNT_MISMATCH")
            for e in all_errors
        )
    )
    if can_compare_ref:
        assert reference_media is not None
        roi_boxes = (source_manifest or {}).get("roi_boxes")
        color_roi = (roi_boxes or {}).get("color_patches") if isinstance(roi_boxes, dict) else None

        content_checks, content_errors = _stream_content_integrity_checks(
            ffmpeg_path,
            target,
            Path(reference_media),
            stream_index=stream_idx,
            oracle=oracle,
            color_patch_roi=color_roi,
            timeout_s=timeout_s,
        )
        all_errors.extend(content_errors)

        tmp_ctx = tempfile.TemporaryDirectory(prefix="veb-b01-q-") if work_dir is None else None
        q_dir = Path(work_dir) if work_dir is not None else Path(tmp_ctx.name)  # type: ignore[union-attr]
        try:
            quality_payload, q_errors, quality_ns, status_override = _measure_quality_metrics(
                ffmpeg_path,
                target,
                Path(reference_media),
                stream_index=stream_idx,
                expected_frames=oracle.frame_count,
                require_vmaf=oracle.require_vmaf,
                roi_boxes=roi_boxes if isinstance(roi_boxes, dict) else None,
                work_dir=q_dir,
                timeout_s=timeout_s,
                measure_vmaf=measure_vmaf,
            )
            all_errors.extend(q_errors)
        finally:
            if tmp_ctx is not None:
                tmp_ctx.cleanup()

        if oracle.min_ssim_mean is not None and quality_payload.get("ssim"):
            obs_ssim = float(quality_payload["ssim"]["mean"])
            if obs_ssim < oracle.min_ssim_mean:
                all_errors.append(
                    {
                        "code": "FAIL_QUALITY_BELOW_FLOOR",
                        "expected_min_ssim": oracle.min_ssim_mean,
                        "observed_ssim": obs_ssim,
                    }
                )

    codes = list(dict.fromkeys(e["code"] for e in all_errors))
    return B01ValidationReport(
        passed=(len(all_errors) == 0 and status_override is None),
        error_codes=codes,
        total_errors=len(all_errors),
        expected_frame_count=oracle.frame_count,
        observed_frame_count=int(timing["observed_frame_count"]),
        stream_errors=all_errors,
        timing_check=timing,
        content_checks=content_checks,
        size=size_payload,
        quality=quality_payload,
        quality_measurement_ns=quality_ns,
        first_error=all_errors[0] if all_errors else None,
        status_override=status_override,
    )

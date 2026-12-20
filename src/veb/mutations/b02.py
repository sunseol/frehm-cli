"""T04 Mutation injectors and validator self-verification suite for B02."""

from __future__ import annotations

import hashlib
import json
import random
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

from veb.contracts import ScenarioPlan
from veb.fixtures import build_balanced_setpts_expr
from veb.validators import ValidationReport, ValidatorEnvironmentError, validate_output_media

DEFAULT_M08_SEED = 20261217
DEFAULT_M08_CORRUPT_BYTES = 64

_NON_DECODE_ERROR_MARKERS = (
    "no such file or directory",
    "permission denied",
    "unrecognized option",
    "option not found",
    "invalid argument",
    "cannot open",
    "is a directory",
    "error opening input",
)

_REAL_DECODE_ERROR_MARKERS = (
    "ffv1",
    "slice pointer chain",
    "slice count",
    "invalid change of global parameters",
    "cannot decode",
    "invalid data found when processing input",
    "error while decoding",
    "error submitting packet to decoder",
    "error processing packet in decoder",
    "crc mismatch",
    "corrupt",
    "invalid slice",
    "header damaged",
    "ebml",
    "matroska",
)


class MutationInjectionError(RuntimeError):
    """Raised when a mutation injector fails to produce the intended single fault."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"[{code}] {message}")


@dataclass(frozen=True)
class MutationCaseResult:
    mutation_id: str
    is_fault: bool
    description: str
    artifact_path: str
    injection_verified: bool
    injection_detail: dict[str, Any]
    expected_verdict: str  # "PASS" or "FAIL"
    expected_error_codes: tuple[str, ...]
    forbidden_error_codes: tuple[str, ...]
    observed_verdict: str  # "PASS", "FAIL", "CRASH", "ENV_ERROR", or "INVALID_INJECTION"
    observed_error_codes: tuple[str, ...]
    validator_crashed: bool
    matched_expectation: bool
    report: ValidationReport | None
    crash_error: str | None = None
    outcome_category: str = ""
    rejected_by_validator: bool = False
    matched_expected_reason: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "mutation_id": self.mutation_id,
            "is_fault": self.is_fault,
            "description": self.description,
            "artifact_path": self.artifact_path,
            "injection_verified": self.injection_verified,
            "injection_detail": self.injection_detail,
            "expected_verdict": self.expected_verdict,
            "expected_error_codes": list(self.expected_error_codes),
            "forbidden_error_codes": list(self.forbidden_error_codes),
            "observed_verdict": self.observed_verdict,
            "observed_error_codes": list(self.observed_error_codes),
            "validator_crashed": self.validator_crashed,
            "matched_expectation": self.matched_expectation,
            "outcome_category": self.outcome_category,
            "rejected_by_validator": self.rejected_by_validator,
            "matched_expected_reason": self.matched_expected_reason,
            "crash_error": self.crash_error,
            "report": self.report.to_dict() if self.report is not None else None,
        }


@dataclass(frozen=True)
class MutationSuiteSummary:
    results: tuple[MutationCaseResult, ...]
    tp: int
    fn: int
    tn: int
    fp: int
    denominators: dict[str, int]
    mutation_score: float | None
    recall: float | None
    precision: float | None
    false_positive_rate: float | None
    false_negative_rate: float | None
    release_gate_passed: bool
    invalid_injection_count: int = 0
    wrong_reason_count: int = 0
    validator_crash_count: int = 0
    env_error_count: int = 0
    release_gate_status: str = "PASS"

    def to_dict(self) -> dict[str, Any]:
        return {
            "tp": self.tp,
            "fn": self.fn,
            "tn": self.tn,
            "fp": self.fp,
            "invalid_injection_count": self.invalid_injection_count,
            "wrong_reason_count": self.wrong_reason_count,
            "validator_crash_count": self.validator_crash_count,
            "env_error_count": self.env_error_count,
            "denominators": self.denominators,
            "mutation_score": self.mutation_score,
            "recall": self.recall,
            "precision": self.precision,
            "false_positive_rate": self.false_positive_rate,
            "false_negative_rate": self.false_negative_rate,
            "release_gate_passed": self.release_gate_passed,
            "release_gate_status": self.release_gate_status,
            "results": [r.to_dict() for r in self.results],
        }


def _require_tool(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise MutationInjectionError(
            code="E_MUTATION_TOOL_MISSING",
            message=f"Required tool '{name}' not found on PATH",
        )
    return path


def _probe_pts_and_stream(media_path: Path) -> tuple[dict[str, Any], list[int]]:
    ffprobe = _require_tool("ffprobe")
    proc = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=codec_name,width,height,pix_fmt,time_base",
            "-show_entries",
            "frame=pts",
            "-of",
            "json",
            str(media_path),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=30,
        check=True,
    )
    data = json.loads(proc.stdout.decode("utf-8"))
    stream = data["streams"][0]
    pts = [int(f["pts"]) for f in data.get("frames", [])]
    return stream, pts


def _decode_gray(media_path: Path) -> bytes:
    ffmpeg = _require_tool("ffmpeg")
    proc = subprocess.run(
        [
            ffmpeg,
            "-nostdin",
            "-v",
            "error",
            "-i",
            str(media_path),
            "-map",
            "0:v:0",
            "-fps_mode",
            "passthrough",
            "-pix_fmt",
            "gray",
            "-f",
            "rawvideo",
            "-",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=30,
        check=True,
    )
    return proc.stdout


def _probe_last_packet_duration(media_path: Path) -> int | None:
    """Read the last v:0 packet duration ticks to preserve non-target timeline end-time."""
    ffprobe = _require_tool("ffprobe")
    proc = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "packet=duration",
            "-of",
            "json",
            str(media_path),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=30,
        check=True,
    )
    packets = json.loads(proc.stdout.decode("utf-8")).get("packets", [])
    if not packets:
        return None
    raw_dur = packets[-1].get("duration")
    return int(raw_dur) if raw_dur is not None else None


def _remux_with_last_duration(
    src_mkv: Path, dest_mkv: Path, *, frame_count: int, last_duration: int
) -> None:
    """Remux with -c:v copy -bsf:v setts so last packet duration is preserved across FFmpeg 7.x & 8.x."""
    ffmpeg = _require_tool("ffmpeg")
    subprocess.run(
        [
            ffmpeg,
            "-nostdin",
            "-v",
            "error",
            "-y",
            "-copyts",
            "-i",
            str(src_mkv),
            "-c:v",
            "copy",
            "-bsf:v",
            f"setts=duration=if(eq(N\\,{frame_count - 1})\\,{last_duration}\\,DURATION)",
            str(dest_mkv),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=30,
        check=True,
    )


def _encode_gray_ffv1(
    raw_bytes: bytes,
    dest: Path,
    *,
    width: int,
    height: int,
    fps_num: int,
    fps_den: int,
    pts_ticks: Sequence[int] | None = None,
    time_base_str: str = "1/1000",
    last_packet_duration: int | None = None,
) -> None:
    ffmpeg = _require_tool("ffmpeg")
    cmd = [
        ffmpeg,
        "-nostdin",
        "-v",
        "error",
        "-y",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "gray",
        "-s",
        f"{width}x{height}",
        "-r",
        f"{fps_num}/{fps_den}",
        "-i",
        "-",
    ]
    tmp_script: Path | None = None
    tmp_pre_mux: Path | None = None
    frame_count = len(raw_bytes) // (width * height)
    need_remux = last_packet_duration is not None and last_packet_duration > 0 and frame_count > 0
    try:
        if pts_ticks is not None:
            expr = build_balanced_setpts_expr(pts_ticks)
            tmp_script = dest.with_suffix(".setpts.tmp.txt")
            tmp_script.write_text(f"settb={time_base_str},setpts='{expr}'", encoding="utf-8")
            cmd.extend(
                [
                    "-filter_script:v",
                    str(tmp_script),
                    "-fps_mode",
                    "passthrough",
                    "-enc_time_base",
                    time_base_str,
                ]
            )
        else:
            cmd.extend(["-enc_time_base", time_base_str])

        enc_target = dest.with_suffix(".premux.tmp.mkv") if need_remux else dest
        if need_remux:
            tmp_pre_mux = enc_target
        cmd.extend(["-c:v", "ffv1", str(enc_target)])
        subprocess.run(
            cmd,
            input=raw_bytes,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=30,
            check=True,
        )
        if need_remux and last_packet_duration is not None:
            _remux_with_last_duration(
                enc_target, dest, frame_count=frame_count, last_duration=last_packet_duration
            )
    finally:
        if tmp_script is not None and tmp_script.exists():
            tmp_script.unlink(missing_ok=True)
        if tmp_pre_mux is not None and tmp_pre_mux.exists():
            tmp_pre_mux.unlink(missing_ok=True)


def inject_m15_clean_control(golden: Path, dest: Path) -> dict[str, Any]:
    shutil.copy2(golden, dest)
    src_sha = hashlib.sha256(golden.read_bytes()).hexdigest()
    dst_sha = hashlib.sha256(dest.read_bytes()).hexdigest()
    return {
        "verified": src_sha == dst_sha,
        "source_sha256": src_sha,
        "dest_sha256": dst_sha,
    }


def inject_m01_drop_last_frame(golden: Path, dest: Path) -> dict[str, Any]:
    ffmpeg = _require_tool("ffmpeg")
    _, orig_pts = _probe_pts_and_stream(golden)
    target_count = len(orig_pts) - 1
    subprocess.run(
        [
            ffmpeg,
            "-nostdin",
            "-v",
            "error",
            "-y",
            "-i",
            str(golden),
            "-vf",
            f"trim=start_frame=0:end_frame={target_count}",
            "-fps_mode",
            "passthrough",
            "-enc_time_base",
            "1/1000",
            "-c:v",
            "ffv1",
            str(dest),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=30,
        check=True,
    )
    _, mut_pts = _probe_pts_and_stream(dest)
    return {
        "verified": len(mut_pts) == target_count and mut_pts == orig_pts[:-1],
        "orig_frames": len(orig_pts),
        "mutated_frames": len(mut_pts),
    }


def inject_m02_duplicate_mid_frame(
    golden: Path, dest: Path, *, plan: ScenarioPlan, target_index: int = 150
) -> dict[str, Any]:
    raw = _decode_gray(golden)
    _, orig_pts = _probe_pts_and_stream(golden)
    frame_size = plan.input.width * plan.input.height
    expected_bytes = plan.expect.count * frame_size
    if len(raw) != expected_bytes:
        return {"verified": False, "reason": f"unexpected golden byte length {len(raw)}"}

    prev_slice = raw[(target_index - 1) * frame_size : target_index * frame_size]
    orig_slice = raw[target_index * frame_size : (target_index + 1) * frame_size]
    mutated = (
        raw[: target_index * frame_size]
        + prev_slice
        + raw[(target_index + 1) * frame_size :]
    )
    last_dur = _probe_last_packet_duration(golden)
    _encode_gray_ffv1(
        mutated,
        dest,
        width=plan.input.width,
        height=plan.input.height,
        fps_num=plan.input.fps.numerator,
        fps_den=plan.input.fps.denominator,
        pts_ticks=orig_pts if plan.input.timing_mode == "vfr" else None,
        last_packet_duration=last_dur,
    )
    redecoded = _decode_gray(dest)
    _, mut_pts = _probe_pts_and_stream(dest)
    mut_slice = redecoded[target_index * frame_size : (target_index + 1) * frame_size]
    return {
        "verified": (
            len(redecoded) == expected_bytes
            and mut_slice == prev_slice
            and mut_slice != orig_slice
            and mut_pts == orig_pts
        ),
        "target_index": target_index,
    }


def inject_m07_downscale_resolution(golden: Path, dest: Path) -> dict[str, Any]:
    ffmpeg = _require_tool("ffmpeg")
    orig_stream, _ = _probe_pts_and_stream(golden)
    new_w = max(2, int(orig_stream["width"]) // 2)
    new_h = max(2, int(orig_stream["height"]) // 2)
    subprocess.run(
        [
            ffmpeg,
            "-nostdin",
            "-v",
            "error",
            "-y",
            "-i",
            str(golden),
            "-vf",
            f"scale={new_w}:{new_h}:flags=neighbor",
            "-fps_mode",
            "passthrough",
            "-c:v",
            "ffv1",
            str(dest),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=30,
        check=True,
    )
    mut_stream, _ = _probe_pts_and_stream(dest)
    return {
        "verified": (mut_stream["width"] == new_w and mut_stream["height"] == new_h),
        "orig_size": [orig_stream["width"], orig_stream["height"]],
        "mutated_size": [mut_stream["width"], mut_stream["height"]],
    }


def _tool_version_line(tool_path: str) -> str:
    try:
        proc = subprocess.run(
            [tool_path, "-version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=15,
        )
        lines = proc.stdout.decode("utf-8", errors="replace").splitlines()
        return lines[0] if lines else "unknown"
    except Exception:  # noqa: BLE001
        return "unknown"


def _parse_ffprobe_packet_data(data_dump: str) -> bytes:
    """Parse ffprobe -show_data hex dump into exact raw packet payload bytes."""
    out = bytearray()
    for line in data_dump.splitlines():
        parts = line.split(":", 1)
        if len(parts) < 2:
            continue
        hex_part = parts[1][:40].strip()
        for tok in hex_part.split():
            if len(tok) % 2 == 0:
                try:
                    out.extend(bytes.fromhex(tok))
                except ValueError:
                    break
    return bytes(out)


def verify_m08_strict_decode_precheck(
    media_path: Path, *, timeout_s: float = 30.0
) -> dict[str, Any]:
    """Independent strict video decode precheck for M08.

    Rejects missing files, missing tools, timeouts, and CLI argument errors as NOT evidence
    of real stream corruption. Requires nonzero exit AND genuine video decode error stderr.
    """
    target = Path(media_path)
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return {
            "command": [],
            "returncode": None,
            "stderr": "",
            "timed_out": False,
            "is_real_decode_error": False,
            "rejection_reason": "ffmpeg tool not found on PATH",
        }
    if not target.is_file():
        return {
            "command": [],
            "returncode": None,
            "stderr": "",
            "timed_out": False,
            "is_real_decode_error": False,
            "rejection_reason": f"target media file does not exist: {target}",
        }

    cmd = [
        ffmpeg,
        "-nostdin",
        "-v",
        "error",
        "-xerror",
        "-i",
        str(target),
        "-map",
        "0:v:0",
        "-fps_mode",
        "passthrough",
        "-f",
        "rawvideo",
        "-",
    ]
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=timeout_s,
        )
    except subprocess.TimeoutExpired:
        return {
            "command": cmd,
            "returncode": None,
            "stderr": "",
            "timed_out": True,
            "is_real_decode_error": False,
            "rejection_reason": f"strict decode timed out after {timeout_s}s",
        }

    stderr_txt = proc.stderr.decode("utf-8", errors="replace").strip()
    stderr_lower = stderr_txt.lower()

    if proc.returncode == 0:
        return {
            "command": cmd,
            "returncode": 0,
            "stderr": stderr_txt,
            "timed_out": False,
            "is_real_decode_error": False,
            "rejection_reason": "strict decode returned exit 0 (no decode error)",
        }

    for non_dec in _NON_DECODE_ERROR_MARKERS:
        if non_dec in stderr_lower:
            return {
                "command": cmd,
                "returncode": proc.returncode,
                "stderr": stderr_txt,
                "timed_out": False,
                "is_real_decode_error": False,
                "rejection_reason": f"non-decode failure detected in stderr: '{non_dec}'",
            }

    has_decode_marker = any(m in stderr_lower for m in _REAL_DECODE_ERROR_MARKERS)
    if not has_decode_marker:
        return {
            "command": cmd,
            "returncode": proc.returncode,
            "stderr": stderr_txt,
            "timed_out": False,
            "is_real_decode_error": False,
            "rejection_reason": "stderr did not contain a recognized video decode error signature",
        }

    return {
        "command": cmd,
        "returncode": proc.returncode,
        "stderr": stderr_txt,
        "timed_out": False,
        "is_real_decode_error": True,
        "rejection_reason": None,
    }


def _locate_v0_packet_payload(
    media_path: Path, file_bytes: bytes, *, packet_index: int | None = None
) -> dict[str, Any]:
    """Identify a v:0 packet's pos, size, pts, duration, and exact file payload offset."""
    ffprobe = _require_tool("ffprobe")
    proc = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_data",
            "-show_entries",
            "packet=pos,size,pts,duration,data",
            "-of",
            "json",
            str(media_path),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=30,
        check=True,
    )
    packets = json.loads(proc.stdout.decode("utf-8")).get("packets", [])
    if not packets:
        raise MutationInjectionError("E_MUT_NO_VIDEO_PACKETS", f"No v:0 packets in {media_path}")

    idx = len(packets) // 2 if packet_index is None else packet_index
    idx = max(0, min(idx, len(packets) - 1))
    pkt = packets[idx]
    pos = int(pkt["pos"])
    size = int(pkt["size"])
    pts = int(pkt["pts"]) if pkt.get("pts") is not None else None
    duration = int(pkt["duration"]) if pkt.get("duration") is not None else None

    pkt_data_dump = pkt.get("data", "")
    pkt_bytes = _parse_ffprobe_packet_data(pkt_data_dump) if pkt_data_dump else b""
    payload_offset = -1
    if pkt_bytes and len(pkt_bytes) == size:
        search_lo = max(0, pos - 64)
        search_hi = min(len(file_bytes), pos + size + 128)
        payload_offset = file_bytes.find(pkt_bytes, search_lo, search_hi)

    if payload_offset < 0:
        raise MutationInjectionError(
            "E_MUT_PACKET_PAYLOAD_NOT_LOCATED",
            f"Could not locate exact v:0 packet[{idx}] payload (pos={pos}, size={size}) inside {media_path}",
        )

    return {
        "index": idx,
        "pos": pos,
        "size": size,
        "pts": pts,
        "duration": duration,
        "payload_offset": payload_offset,
    }


def inject_m08_corrupt_stream_packets(
    golden: Path,
    dest: Path,
    *,
    plan: ScenarioPlan | None = None,
    packet_index: int | None = None,
    seed: int = DEFAULT_M08_SEED,
    corrupt_len: int = DEFAULT_M08_CORRUPT_BYTES,
) -> dict[str, Any]:
    """Deterministically corrupt exact FFV1 v:0 packet payload header bytes so strict decode fails.

    - Verifies original passes strict decode and (when plan is supplied) normal validation.
    - Uses ffprobe -show_data v:0 packet pos/size/pts/data to locate exact payload bytes without
      touching Matroska container headers or packet boundaries.
    - Fills the leading min(corrupt_len, size) bytes of the exact FFV1 payload with 0xFF, which
      triggers strict decode failure (rc != 0) across both FFV1 v1 (FFmpeg 7.x) and FFV1 v3 (FFmpeg 8.x).
    - Records full audit metadata and shared decoder dependency disclosure.
    """
    ffmpeg = _require_tool("ffmpeg")
    ffprobe = _require_tool("ffprobe")
    src_bytes = golden.read_bytes()
    source_sha256 = hashlib.sha256(src_bytes).hexdigest()

    orig_precheck = verify_m08_strict_decode_precheck(golden)
    orig_strict_ok = orig_precheck["returncode"] == 0
    orig_val_passed: bool | None = None
    if plan is not None:
        orig_val_passed = validate_output_media(plan, golden).passed

    if not orig_strict_ok or (orig_val_passed is False):
        return {
            "verified": False,
            "reason": "Original golden media failed baseline strict decode or validation precheck",
            "source_sha256": source_sha256,
            "dest_sha256": None,
            "original_strict_decode_ok": orig_strict_ok,
            "original_validation_passed": orig_val_passed,
            "original_precheck": orig_precheck,
        }

    pkt_info = _locate_v0_packet_payload(golden, src_bytes, packet_index=packet_index)
    payload_offset = pkt_info["payload_offset"]
    size = pkt_info["size"]
    actual_span = min(corrupt_len, size)
    corrupt_start = payload_offset

    buf = bytearray(src_bytes)
    for i in range(corrupt_start, corrupt_start + actual_span):
        buf[i] = 0xFF
    dest_bytes = bytes(buf)
    dest.write_bytes(dest_bytes)
    dest_sha256 = hashlib.sha256(dest_bytes).hexdigest()

    precheck = verify_m08_strict_decode_precheck(dest)
    verified = (
        dest_sha256 != source_sha256
        and bool(precheck["is_real_decode_error"])
    )
    return {
        "verified": verified,
        "source_sha256": source_sha256,
        "dest_sha256": dest_sha256,
        "original_strict_decode_ok": orig_strict_ok,
        "original_validation_passed": orig_val_passed,
        "target_packet_index": pkt_info["index"],
        "target_packet": {
            "pos": pkt_info["pos"],
            "size": size,
            "pts": pkt_info["pts"],
            "duration": pkt_info["duration"],
            "payload_offset": payload_offset,
        },
        "corrupted_offset": corrupt_start,
        "corrupted_bytes": actual_span,
        "seed": seed,
        "pattern": "ffv1_payload_head_fill_0xff",
        "ffmpeg_version": _tool_version_line(ffmpeg),
        "ffprobe_version": _tool_version_line(ffprobe),
        "precheck": precheck,
        "strict_decode_returncode": precheck["returncode"],
        "shared_dependency_note": (
            "Strict decode precheck and media validator both invoke local FFmpeg; "
            "disclosed per VEB_Fix_Order §2.2."
        ),
    }


def inject_m08_pixel_corruption(
    golden: Path,
    dest: Path,
    *,
    plan: ScenarioPlan,
    target_index: int | None = None,
    pixel_offset: int = 0,
    xor_mask: int = 0x01,
) -> dict[str, Any]:
    """Modify one raw pixel byte and losslessly re-encode to FFV1 preserving all timing metadata.

    Precheck confirms strict decode succeeds (exit 0) AND decoded pixel differs from golden,
    while PTS and last packet duration remain unchanged. Expects FAIL_FRAME_CONTENT_MISMATCH.
    """
    ffmpeg = _require_tool("ffmpeg")
    ffprobe = _require_tool("ffprobe")
    source_sha256 = hashlib.sha256(golden.read_bytes()).hexdigest()

    raw = _decode_gray(golden)
    _, orig_pts = _probe_pts_and_stream(golden)
    last_dur = _probe_last_packet_duration(golden)
    frame_size = plan.input.width * plan.input.height
    expected_bytes = plan.expect.count * frame_size
    if len(raw) != expected_bytes:
        return {
            "verified": False,
            "reason": f"unexpected golden byte length {len(raw)} != {expected_bytes}",
        }

    idx = (plan.expect.count // 2) if target_index is None else target_index
    idx = max(0, min(idx, plan.expect.count - 1))
    byte_pos = idx * frame_size + (pixel_offset % frame_size)
    mutated = bytearray(raw)
    orig_val = mutated[byte_pos]
    mutated[byte_pos] ^= xor_mask & 0xFF
    if mutated[byte_pos] == orig_val:
        mutated[byte_pos] ^= 0x01

    _encode_gray_ffv1(
        bytes(mutated),
        dest,
        width=plan.input.width,
        height=plan.input.height,
        fps_num=plan.input.fps.numerator,
        fps_den=plan.input.fps.denominator,
        pts_ticks=orig_pts if plan.input.timing_mode == "vfr" else None,
        last_packet_duration=last_dur,
    )
    dest_sha256 = hashlib.sha256(dest.read_bytes()).hexdigest()

    precheck = verify_m08_strict_decode_precheck(dest)
    strict_ok = precheck["returncode"] == 0
    redecoded = _decode_gray(dest) if strict_ok else b""
    _, mut_pts = _probe_pts_and_stream(dest) if strict_ok else ({}, [])
    mut_last_dur = _probe_last_packet_duration(dest) if strict_ok else None
    diff_pixels = (
        sum(1 for a, b in zip(raw, redecoded) if a != b)
        if len(redecoded) == len(raw)
        else 0
    )

    verified = (
        strict_ok
        and len(redecoded) == expected_bytes
        and diff_pixels >= 1
        and mut_pts == orig_pts
        and mut_last_dur == last_dur
    )
    return {
        "verified": verified,
        "source_sha256": source_sha256,
        "dest_sha256": dest_sha256,
        "target_frame_index": idx,
        "pixel_offset": pixel_offset % frame_size,
        "orig_pixel_value": orig_val,
        "mutated_pixel_value": int(mutated[byte_pos]),
        "differing_pixels": diff_pixels,
        "strict_decode_returncode": precheck["returncode"],
        "pts_preserved": mut_pts == orig_pts,
        "last_duration_preserved": mut_last_dur == last_dur,
        "ffmpeg_version": _tool_version_line(ffmpeg),
        "ffprobe_version": _tool_version_line(ffprobe),
    }


def inject_m12_all_black_video(
    golden: Path, dest: Path, *, plan: ScenarioPlan
) -> dict[str, Any]:
    _, orig_pts = _probe_pts_and_stream(golden)
    frame_size = plan.input.width * plan.input.height
    black_raw = bytes(frame_size * plan.expect.count)
    last_dur = _probe_last_packet_duration(golden)
    _encode_gray_ffv1(
        black_raw,
        dest,
        width=plan.input.width,
        height=plan.input.height,
        fps_num=plan.input.fps.numerator,
        fps_den=plan.input.fps.denominator,
        pts_ticks=orig_pts if plan.input.timing_mode == "vfr" else None,
        last_packet_duration=last_dur,
    )
    redecoded = _decode_gray(dest)
    _, mut_pts = _probe_pts_and_stream(dest)
    return {
        "verified": (
            len(redecoded) == len(black_raw)
            and redecoded == black_raw
            and mut_pts == orig_pts
        ),
        "mutated_frames": len(mut_pts),
    }


def inject_vfr_avg_fps_drift_mutation(
    golden: Path, dest: Path, *, plan: ScenarioPlan
) -> dict[str, Any]:
    """Replace VFR timestamps with evenly spaced average-FPS ticks while preserving exact pixels."""
    raw = _decode_gray(golden)
    _, orig_pts = _probe_pts_and_stream(golden)
    count = len(orig_pts)
    if count < 2:
        return {"verified": False, "reason": "Need at least 2 frames for VFR avg-FPS drift"}
    span = orig_pts[-1] - orig_pts[0]
    avg_pts = [orig_pts[0] + round((j * span) / (count - 1)) for j in range(count)]
    _encode_gray_ffv1(
        raw,
        dest,
        width=plan.input.width,
        height=plan.input.height,
        fps_num=plan.input.fps.numerator,
        fps_den=plan.input.fps.denominator,
        pts_ticks=avg_pts,
    )
    _, mut_pts = _probe_pts_and_stream(dest)
    return {
        "verified": (mut_pts == avg_pts and mut_pts != orig_pts),
        "differing_frames": sum(1 for a, b in zip(mut_pts, orig_pts) if a != b),
    }


def inject_pts_origin_shift_mutation(
    golden: Path, dest: Path, *, shift_ticks: int = 10000
) -> dict[str, Any]:
    """Shift all frame PTS uniformly by +shift_ticks while keeping pixels and length intact."""
    ffmpeg = _require_tool("ffmpeg")
    _, orig_pts = _probe_pts_and_stream(golden)
    last_dur = _probe_last_packet_duration(golden)
    need_remux = last_dur is not None and last_dur > 0 and bool(orig_pts)
    tmp_pre = dest.with_suffix(".premux.tmp.mkv") if need_remux else dest
    try:
        cmd = [
            ffmpeg,
            "-nostdin",
            "-v",
            "error",
            "-y",
            "-i",
            str(golden),
            "-vf",
            f"settb=1/1000,setpts=PTS+{shift_ticks}",
            "-fps_mode",
            "passthrough",
            "-enc_time_base",
            "1/1000",
            "-c:v",
            "ffv1",
            str(tmp_pre),
        ]
        subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30, check=True)
        if need_remux and last_dur is not None:
            _remux_with_last_duration(tmp_pre, dest, frame_count=len(orig_pts), last_duration=last_dur)
    finally:
        if need_remux and tmp_pre.exists():
            tmp_pre.unlink(missing_ok=True)
    _, mut_pts = _probe_pts_and_stream(dest)
    expected_shifted = [p + shift_ticks for p in orig_pts]
    return {
        "verified": mut_pts == expected_shifted,
        "shift_ticks": shift_ticks,
        "observed_first_pts": mut_pts[0] if mut_pts else None,
        "expected_first_pts": expected_shifted[0] if expected_shifted else None,
    }


def inject_pts_drift_from_frame_mutation(
    golden: Path,
    dest: Path,
    *,
    start_frame: int = 150,
    drift_ticks: int = 5,
) -> dict[str, Any]:
    """Shift PTS by +drift_ticks starting from start_frame while keeping 0..start_frame-1 intact."""
    ffmpeg = _require_tool("ffmpeg")
    _, orig_pts = _probe_pts_and_stream(golden)
    last_dur = _probe_last_packet_duration(golden)
    need_remux = last_dur is not None and last_dur > 0 and bool(orig_pts)
    tmp_pre = dest.with_suffix(".premux.tmp.mkv") if need_remux else dest
    try:
        cmd = [
            ffmpeg,
            "-nostdin",
            "-v",
            "error",
            "-y",
            "-i",
            str(golden),
            "-vf",
            f"settb=1/1000,setpts=if(gte(N\\,{start_frame})\\,PTS+{drift_ticks}\\,PTS)",
            "-fps_mode",
            "passthrough",
            "-enc_time_base",
            "1/1000",
            "-c:v",
            "ffv1",
            str(tmp_pre),
        ]
        subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30, check=True)
        if need_remux and last_dur is not None:
            _remux_with_last_duration(tmp_pre, dest, frame_count=len(orig_pts), last_duration=last_dur)
    finally:
        if need_remux and tmp_pre.exists():
            tmp_pre.unlink(missing_ok=True)
    _, mut_pts = _probe_pts_and_stream(dest)
    expected_pts = [
        (p + drift_ticks if i >= start_frame else p) for i, p in enumerate(orig_pts)
    ]
    return {
        "verified": mut_pts == expected_pts,
        "start_frame": start_frame,
        "drift_ticks": drift_ticks,
        "observed_at_start": mut_pts[start_frame] if len(mut_pts) > start_frame else None,
        "expected_at_start": expected_pts[start_frame] if len(expected_pts) > start_frame else None,
    }


def inject_single_pts_offset_mutation(
    golden: Path,
    dest: Path,
    *,
    frame_index: int = 150,
    offset_ticks: int = 1,
) -> dict[str, Any]:
    """Offset exactly one frame's PTS by +offset_ticks for tolerance boundary testing."""
    ffmpeg = _require_tool("ffmpeg")
    _, orig_pts = _probe_pts_and_stream(golden)
    last_dur = _probe_last_packet_duration(golden)
    need_remux = last_dur is not None and last_dur > 0 and bool(orig_pts)
    tmp_pre = dest.with_suffix(".premux.tmp.mkv") if need_remux else dest
    try:
        cmd = [
            ffmpeg,
            "-nostdin",
            "-v",
            "error",
            "-y",
            "-i",
            str(golden),
            "-vf",
            f"settb=1/1000,setpts=if(eq(N\\,{frame_index})\\,PTS+{offset_ticks}\\,PTS)",
            "-fps_mode",
            "passthrough",
            "-enc_time_base",
            "1/1000",
            "-c:v",
            "ffv1",
            str(tmp_pre),
        ]
        subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30, check=True)
        if need_remux and last_dur is not None:
            _remux_with_last_duration(tmp_pre, dest, frame_count=len(orig_pts), last_duration=last_dur)
    finally:
        if need_remux and tmp_pre.exists():
            tmp_pre.unlink(missing_ok=True)
    _, mut_pts = _probe_pts_and_stream(dest)
    expected_pts = [
        (p + offset_ticks if i == frame_index else p) for i, p in enumerate(orig_pts)
    ]
    observed_delta = (
        mut_pts[frame_index] - orig_pts[frame_index]
        if len(mut_pts) > frame_index
        else None
    )
    return {
        "verified": mut_pts == expected_pts,
        "frame_index": frame_index,
        "offset_ticks": offset_ticks,
        "observed_delta_ticks": observed_delta,
    }


def _classify_outcome_category(res: MutationCaseResult) -> str:
    """Resolve canonical outcome category for a MutationCaseResult."""
    if res.outcome_category:
        return res.outcome_category
    if not res.injection_verified or res.observed_verdict == "INVALID_INJECTION":
        return "INVALID_INJECTION"
    if res.observed_verdict == "ENV_ERROR":
        return "ENV_ERROR"
    if res.validator_crashed or res.observed_verdict == "CRASH":
        return "VALIDATOR_CRASH"
    if res.is_fault:
        if res.matched_expectation:
            return "TP"
        if res.observed_verdict == "FAIL":
            return "WRONG_REASON"
        return "FN"
    return "TN" if res.matched_expectation else "FP"


def score_mutation_results(results: Sequence[MutationCaseResult]) -> MutationSuiteSummary:
    """Compute confusion matrix separating INVALID_INJECTION, WRONG_REASON, CRASH, and ENV_ERROR."""
    tp = 0
    fn = 0
    tn = 0
    fp = 0
    invalid_injection_count = 0
    wrong_reason_count = 0
    validator_crash_count = 0
    env_error_count = 0
    planned_fault_cases = 0
    planned_control_cases = 0
    valid_fault_cases = 0
    valid_control_cases = 0

    for res in results:
        cat = _classify_outcome_category(res)
        if res.is_fault:
            planned_fault_cases += 1
            if cat == "INVALID_INJECTION":
                invalid_injection_count += 1
                continue
            valid_fault_cases += 1
            if cat == "TP":
                tp += 1
            elif cat == "FN":
                fn += 1
            elif cat == "WRONG_REASON":
                wrong_reason_count += 1
            elif cat == "VALIDATOR_CRASH":
                validator_crash_count += 1
            elif cat == "ENV_ERROR":
                env_error_count += 1
            else:
                fn += 1
        else:
            planned_control_cases += 1
            if cat == "INVALID_INJECTION":
                invalid_injection_count += 1
                continue
            valid_control_cases += 1
            if cat == "TN":
                tn += 1
            elif cat == "VALIDATOR_CRASH":
                validator_crash_count += 1
            elif cat == "ENV_ERROR":
                env_error_count += 1
            else:
                fp += 1

    predicted_fault_total = tp + wrong_reason_count + fp

    mutation_score = (tp / valid_fault_cases) if valid_fault_cases > 0 else None
    recall = (tp / valid_fault_cases) if valid_fault_cases > 0 else None
    precision = (tp / predicted_fault_total) if predicted_fault_total > 0 else None
    fpr = (fp / valid_control_cases) if valid_control_cases > 0 else None
    fnr = (fn / valid_fault_cases) if valid_fault_cases > 0 else None

    release_gate_passed = (
        valid_fault_cases > 0
        and valid_control_cases > 0
        and invalid_injection_count == 0
        and fn == 0
        and fp == 0
        and wrong_reason_count == 0
        and validator_crash_count == 0
        and env_error_count == 0
    )
    if release_gate_passed:
        release_gate_status = "PASS"
    elif invalid_injection_count > 0:
        release_gate_status = "HELD_INVALID_INJECTION"
    elif env_error_count > 0:
        release_gate_status = "ERROR_ENVIRONMENT"
    else:
        release_gate_status = "FAIL"

    return MutationSuiteSummary(
        results=tuple(results),
        tp=tp,
        fn=fn,
        tn=tn,
        fp=fp,
        invalid_injection_count=invalid_injection_count,
        wrong_reason_count=wrong_reason_count,
        validator_crash_count=validator_crash_count,
        env_error_count=env_error_count,
        denominators={
            "total_cases": len(results),
            "planned_fault_cases": planned_fault_cases,
            "planned_control_cases": planned_control_cases,
            "fault_cases": valid_fault_cases,
            "control_cases": valid_control_cases,
            "invalid_injection_cases": invalid_injection_count,
            "predicted_fault_cases": predicted_fault_total,
        },
        mutation_score=mutation_score,
        recall=recall,
        precision=precision,
        false_positive_rate=fpr,
        false_negative_rate=fnr,
        release_gate_passed=release_gate_passed,
        release_gate_status=release_gate_status,
    )


def evaluate_validator_on_b02_mutations(
    *,
    plan: ScenarioPlan,
    golden_output_mkv: Path,
    work_dir: Path,
    validator_fn: Callable[[ScenarioPlan, Path], ValidationReport] = validate_output_media,
) -> MutationSuiteSummary:
    """Generate all B02 single-fault mutants + M15 clean control and evaluate the validator."""
    work_dir.mkdir(parents=True, exist_ok=True)
    golden = Path(golden_output_mkv).resolve()
    mid_idx = max(1, plan.expect.count // 2)

    specs: list[dict[str, Any]] = [
        {
            "id": "M15",
            "is_fault": False,
            "desc": "Clean golden control passed unchanged",
            "inject": lambda dst: inject_m15_clean_control(golden, dst),
            "expected_verdict": "PASS",
            "expected_codes": (),
            "forbidden_codes": (),
        },
        {
            "id": "M01",
            "is_fault": True,
            "desc": f"Drop the last frame ({plan.expect.count} -> {plan.expect.count - 1} frames)",
            "inject": lambda dst: inject_m01_drop_last_frame(golden, dst),
            "expected_verdict": "FAIL",
            "expected_codes": ("FAIL_LENGTH_MISMATCH",),
            "forbidden_codes": ("FAIL_DECODE_ERROR", "FAIL_FRAME_CONTENT_MISMATCH"),
        },
        {
            "id": "M02",
            "is_fault": True,
            "desc": f"Replace mid frame {mid_idx} with duplicate of frame {mid_idx - 1}",
            "inject": lambda dst: inject_m02_duplicate_mid_frame(golden, dst, plan=plan, target_index=mid_idx),
            "expected_verdict": "FAIL",
            "expected_codes": ("FAIL_FRAME_CONTENT_MISMATCH",),
            "forbidden_codes": ("FAIL_DECODE_ERROR", "FAIL_LENGTH_MISMATCH", "FAIL_PTS_MISMATCH"),
        },
        {
            "id": "M07",
            "is_fault": True,
            "desc": "Downscale output resolution by half",
            "inject": lambda dst: inject_m07_downscale_resolution(golden, dst),
            "expected_verdict": "FAIL",
            "expected_codes": ("FAIL_RESOLUTION_MISMATCH",),
            "forbidden_codes": ("FAIL_DECODE_ERROR",),
        },
        {
            "id": "M08",
            "is_fault": True,
            "desc": "Corrupt v:0 FFV1 packet payload trailer bytes (strict decode error required)",
            "inject": lambda dst: inject_m08_corrupt_stream_packets(golden, dst, plan=plan),
            "expected_verdict": "FAIL",
            "expected_codes": ("FAIL_DECODE_ERROR",),
            "forbidden_codes": (),
        },
        {
            "id": "M08_PIXEL",
            "is_fault": True,
            "desc": "Flip 1 raw pixel byte and losslessly re-encode (decodes cleanly, content mismatch required)",
            "inject": lambda dst: inject_m08_pixel_corruption(golden, dst, plan=plan, target_index=mid_idx),
            "expected_verdict": "FAIL",
            "expected_codes": ("FAIL_FRAME_CONTENT_MISMATCH",),
            "forbidden_codes": (
                "FAIL_DECODE_ERROR",
                "FAIL_LENGTH_MISMATCH",
                "FAIL_PTS_MISMATCH",
                "FAIL_END_TIME_MISMATCH",
            ),
        },
        {
            "id": "M12",
            "is_fault": True,
            "desc": "Playable all-black video with matching length and PTS",
            "inject": lambda dst: inject_m12_all_black_video(golden, dst, plan=plan),
            "expected_verdict": "FAIL",
            "expected_codes": ("FAIL_FRAME_CONTENT_MISMATCH",),
            "forbidden_codes": ("FAIL_DECODE_ERROR", "FAIL_LENGTH_MISMATCH", "FAIL_PTS_MISMATCH"),
        },
        {
            "id": "M_PTS_ORIGIN",
            "is_fault": True,
            "desc": "PTS origin shifted by +10000 ticks (missing setpts reset)",
            "inject": lambda dst: inject_pts_origin_shift_mutation(golden, dst, shift_ticks=10000),
            "expected_verdict": "FAIL",
            "expected_codes": ("FAIL_PTS_ORIGIN_MISMATCH", "FAIL_PTS_MISMATCH"),
            "forbidden_codes": ("FAIL_DECODE_ERROR", "FAIL_LENGTH_MISMATCH", "FAIL_FRAME_CONTENT_MISMATCH"),
        },
        {
            "id": "M_PTS_DRIFT",
            "is_fault": True,
            "desc": f"PTS drifted by +5 ticks from frame {mid_idx} onward",
            "inject": lambda dst: inject_pts_drift_from_frame_mutation(golden, dst, start_frame=mid_idx, drift_ticks=5),
            "expected_verdict": "FAIL",
            "expected_codes": ("FAIL_PTS_MISMATCH",),
            "forbidden_codes": (
                "FAIL_DECODE_ERROR",
                "FAIL_LENGTH_MISMATCH",
                "FAIL_FRAME_CONTENT_MISMATCH",
                "FAIL_PTS_ORIGIN_MISMATCH",
            ),
        },
        {
            "id": "M_PTS_BOUNDARY_OUT",
            "is_fault": True,
            "desc": f"Single frame {mid_idx} PTS shifted by +1 tick (just outside 0-tick tolerance)",
            "inject": lambda dst: inject_single_pts_offset_mutation(golden, dst, frame_index=mid_idx, offset_ticks=1),
            "expected_verdict": "FAIL",
            "expected_codes": ("FAIL_PTS_MISMATCH",),
            "forbidden_codes": (
                "FAIL_DECODE_ERROR",
                "FAIL_LENGTH_MISMATCH",
                "FAIL_FRAME_CONTENT_MISMATCH",
                "FAIL_PTS_ORIGIN_MISMATCH",
            ),
        },
    ]
    if plan.input.timing_mode == "vfr":
        specs.append(
            {
                "id": "M_VFR_AVG_FPS_DRIFT",
                "is_fault": True,
                "desc": "Replace VFR PTS with evenly spaced average-FPS ticks",
                "inject": lambda dst: inject_vfr_avg_fps_drift_mutation(golden, dst, plan=plan),
                "expected_verdict": "FAIL",
                "expected_codes": ("FAIL_PTS_MISMATCH",),
                "forbidden_codes": (
                    "FAIL_DECODE_ERROR",
                    "FAIL_LENGTH_MISMATCH",
                    "FAIL_FRAME_CONTENT_MISMATCH",
                    "FAIL_PTS_ORIGIN_MISMATCH",
                ),
            }
        )

    results: list[MutationCaseResult] = []
    for spec in specs:
        dest = work_dir / f"{spec['id']}.mkv"
        detail = spec["inject"](dest)
        injection_verified = bool(detail.get("verified", False))
        expected_verdict = spec["expected_verdict"]
        expected_codes = tuple(spec["expected_codes"])
        forbidden_codes = tuple(spec["forbidden_codes"])

        if not injection_verified:
            results.append(
                MutationCaseResult(
                    mutation_id=spec["id"],
                    is_fault=spec["is_fault"],
                    description=spec["desc"],
                    artifact_path=str(dest),
                    injection_verified=False,
                    injection_detail=detail,
                    expected_verdict=expected_verdict,
                    expected_error_codes=expected_codes,
                    forbidden_error_codes=forbidden_codes,
                    observed_verdict="INVALID_INJECTION",
                    observed_error_codes=(),
                    validator_crashed=False,
                    matched_expectation=False,
                    report=None,
                    crash_error=None,
                    outcome_category="INVALID_INJECTION",
                    rejected_by_validator=False,
                    matched_expected_reason=False,
                )
            )
            continue

        report: ValidationReport | None = None
        validator_crashed = False
        env_error = False
        crash_error: str | None = None
        try:
            report = validator_fn(plan, dest)
            observed_verdict = "PASS" if report.passed else "FAIL"
            observed_codes = tuple(report.error_codes)
        except ValidatorEnvironmentError as exc:
            env_error = True
            crash_error = f"{type(exc).__name__}: {exc}"
            observed_verdict = "ENV_ERROR"
            observed_codes = (exc.code,)
        except Exception as exc:  # noqa: BLE001 — trap validator crashes separately
            validator_crashed = True
            crash_error = f"{type(exc).__name__}: {exc}"
            observed_verdict = "CRASH"
            observed_codes = ()

        rejected_by_validator = observed_verdict == "FAIL"
        if env_error:
            matched_expected_reason = False
            matched = False
            outcome_category = "ENV_ERROR"
        elif validator_crashed:
            matched_expected_reason = False
            matched = False
            outcome_category = "VALIDATOR_CRASH"
        elif expected_verdict == "PASS":
            matched_expected_reason = observed_verdict == "PASS" and len(observed_codes) == 0
            matched = matched_expected_reason
            outcome_category = "TN" if matched else "FP"
        else:
            observed_set = set(observed_codes)
            matched_expected_reason = (
                observed_verdict == "FAIL"
                and set(expected_codes).issubset(observed_set)
                and observed_set.isdisjoint(set(forbidden_codes))
            )
            matched = matched_expected_reason
            if matched:
                outcome_category = "TP"
            elif rejected_by_validator:
                outcome_category = "WRONG_REASON"
            else:
                outcome_category = "FN"

        results.append(
            MutationCaseResult(
                mutation_id=spec["id"],
                is_fault=spec["is_fault"],
                description=spec["desc"],
                artifact_path=str(dest),
                injection_verified=True,
                injection_detail=detail,
                expected_verdict=expected_verdict,
                expected_error_codes=expected_codes,
                forbidden_error_codes=forbidden_codes,
                observed_verdict=observed_verdict,
                observed_error_codes=observed_codes,
                validator_crashed=validator_crashed,
                matched_expectation=matched,
                report=report,
                crash_error=crash_error,
                outcome_category=outcome_category,
                rejected_by_validator=rejected_by_validator,
                matched_expected_reason=matched_expected_reason,
            )
        )

    return score_mutation_results(results)

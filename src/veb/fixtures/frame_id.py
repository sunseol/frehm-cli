"""T02 Synthetic frame-ID fixture generator, round-trip verifier, and manifest writer."""

from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import subprocess
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path
from typing import Any, Sequence

from veb.contracts import ScenarioPlan

GENERATOR_NAME = "veb.fixtures.frame_id_gray"
GENERATOR_VERSION = "1.0.0"
MANIFEST_VERSION = "1.0"
DEFAULT_LICENSE = "CC0-1.0-synthetic"


class FixtureBuildError(RuntimeError):
    """Raised when synthetic fixture generation or round-trip verification fails."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"[{code}] {message}")


def encode_frame_id_bytes(
    frame_id: int, *, width: int, height: int, id_bytes: int = 2
) -> bytes:
    """Encode a 16-bit (2-byte) or 32-bit (4-byte) big-endian frame ID repeated across a grayscale frame."""
    if id_bytes not in (2, 4):
        raise ValueError(f"id_bytes must be 2 or 4, got {id_bytes}")
    max_id = (1 << (8 * id_bytes)) - 1
    if not (0 <= frame_id <= max_id):
        raise ValueError(f"frame_id must be in [0, {max_id}] for {id_bytes}-byte IDs, got {frame_id}")
    size = width * height
    if size <= 0 or size % id_bytes != 0:
        raise ValueError(f"width*height ({size}) must be positive and divisible by {id_bytes}")
    return frame_id.to_bytes(id_bytes, "big") * (size // id_bytes)


def build_balanced_setpts_expr(pts_ticks: Sequence[int]) -> str:
    """Build an O(log N)-depth balanced binary tree setpts expression mapping frame N -> pts_ticks[N]."""
    if not pts_ticks:
        raise ValueError("pts_ticks must not be empty")

    def _node(lo: int, hi: int) -> str:
        if hi - lo == 1:
            return str(int(pts_ticks[lo]))
        mid = (lo + hi) // 2
        return f"if(lt(N,{mid}),{_node(lo, mid)},{_node(mid, hi)})"

    return _node(0, len(pts_ticks))


def round_rational_ticks(value: Fraction, mode: str) -> int:
    """Exact rational rounding to integer ticks without floating-point error."""
    if mode == "half_away_from_zero":
        if value >= 0:
            return (2 * value.numerator + value.denominator) // (2 * value.denominator)
        neg = -value
        return -((2 * neg.numerator + neg.denominator) // (2 * neg.denominator))
    if mode == "half_even":
        return round(value)
    if mode == "floor":
        return math.floor(value)
    if mode == "ceil":
        return math.ceil(value)
    if mode == "trunc":
        return int(value)
    raise ValueError(f"Unsupported rounding mode: {mode}")


def _require_tool(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise FixtureBuildError(
            code="E_TOOL_MISSING",
            message=f"Required external tool '{name}' was not found on PATH",
        )
    return path


def _tool_version_line(tool_path: str) -> str:
    proc = subprocess.run(
        [tool_path, "-version"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
        timeout=15,
    )
    first_line = proc.stdout.decode("utf-8", errors="replace").splitlines()
    return first_line[0] if first_line else "unknown"


def _parse_rational(text: str) -> Fraction:
    parts = text.split("/")
    if len(parts) != 2:
        raise FixtureBuildError(
            code="E_FIXTURE_PROBE_INVALID",
            message=f"Expected rational 'num/den', got '{text}'",
        )
    return Fraction(int(parts[0]), int(parts[1]))


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    try:
        tmp_path.write_text(text, encoding="utf-8")
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def _probe_video(ffprobe_path: str, media_path: Path) -> tuple[dict[str, Any], list[int]]:
    proc = subprocess.run(
        [
            ffprobe_path,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=codec_name,width,height,pix_fmt,r_frame_rate,avg_frame_rate,time_base",
            "-show_entries",
            "frame=pts",
            "-of",
            "json",
            str(media_path),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=30,
    )
    if proc.returncode != 0:
        stderr_txt = proc.stderr.decode("utf-8", errors="replace").strip()
        raise FixtureBuildError(
            code="E_FIXTURE_PROBE_FAILED",
            message=f"ffprobe failed for {media_path}: {stderr_txt}",
        )
    payload = json.loads(proc.stdout.decode("utf-8"))
    streams = payload.get("streams", [])
    if not streams:
        raise FixtureBuildError(
            code="E_FIXTURE_NO_VIDEO_STREAM",
            message=f"No video stream found in {media_path}",
        )
    stream = streams[0]
    frames_raw = payload.get("frames", [])
    pts_list: list[int] = []
    for idx, frame in enumerate(frames_raw):
        if "pts" not in frame or frame["pts"] is None:
            raise FixtureBuildError(
                code="E_FIXTURE_MISSING_PTS",
                message=f"Frame {idx} in {media_path} is missing PTS",
            )
        pts_list.append(int(frame["pts"]))
    return stream, pts_list


def _decode_raw_gray(ffmpeg_path: str, media_path: Path) -> bytes:
    proc = subprocess.run(
        [
            ffmpeg_path,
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
        timeout=60,
    )
    if proc.returncode != 0:
        stderr_txt = proc.stderr.decode("utf-8", errors="replace").strip()
        raise FixtureBuildError(
            code="E_FIXTURE_DECODE_FAILED",
            message=f"ffmpeg decode failed for {media_path}: {stderr_txt}",
        )
    return proc.stdout


def build_frame_id_fixture(
    plan: ScenarioPlan,
    *,
    output_dir: Path,
    manifests_dir: Path,
    project_id: str = "veb-synthetic-b02",
    seed: int = 0,
    license_id: str = DEFAULT_LICENSE,
) -> dict[str, Any]:
    """Generate a synthetic FFV1 MKV fixture, verify all frames & PTS, and write its manifest."""
    ffmpeg_path = _require_tool("ffmpeg")
    ffprobe_path = _require_tool("ffprobe")

    output_dir.mkdir(parents=True, exist_ok=True)
    manifests_dir.mkdir(parents=True, exist_ok=True)

    width = plan.input.width
    height = plan.input.height
    frames = plan.input.frames
    fps = plan.input.fps
    frame_size = width * height
    id_bytes = 2 if frames <= 65536 else 4

    ext = "mkv" if plan.output.container == "matroska" else plan.output.container
    final_media_path = (output_dir / f"{plan.fixture_id}.{ext}").resolve()
    tmp_media_path = output_dir / f".{plan.fixture_id}.{os.getpid()}.tmp.{ext}"
    tmp_pre_mux_path = output_dir / f".{plan.fixture_id}.{os.getpid()}.premux.{ext}"
    tmp_filter_script = output_dir / f".{plan.fixture_id}.{os.getpid()}.setpts.txt"
    tb = plan.expect.pts_time_base
    tb_str = f"{tb.numerator}/{tb.denominator}"

    try:
        encode_cmd = [
            ffmpeg_path,
            "-nostdin",
            "-v",
            "error",
            "-y",
            "-f",
            "rawvideo",
            "-pix_fmt",
            plan.output.pixel_format,
            "-s",
            f"{width}x{height}",
            "-r",
            f"{fps.numerator}/{fps.denominator}",
            "-i",
            "-",
        ]
        target_last_dur: int | None = None
        if plan.input.timing_mode == "vfr":
            assert plan.input.vfr_pts_ticks is not None
            src_tb = plan.input.vfr_time_base or tb
            if src_tb == tb:
                target_pts = plan.input.vfr_pts_ticks
            else:
                target_pts = tuple(
                    round_rational_ticks((Fraction(p, 1) * src_tb) / tb, plan.expect.pts_rounding)
                    for p in plan.input.vfr_pts_ticks
                )
            expr = build_balanced_setpts_expr(target_pts)
            tmp_filter_script.write_text(f"settb={tb_str},setpts='{expr}'", encoding="utf-8")
            encode_cmd.extend(
                [
                    "-filter_script:v",
                    str(tmp_filter_script),
                    "-fps_mode",
                    "passthrough",
                    "-enc_time_base",
                    tb_str,
                ]
            )
            if plan.input.source_end_pts_ticks is not None:
                if src_tb == tb:
                    target_last_dur = plan.input.source_end_pts_ticks - target_pts[-1]
                else:
                    end_converted = round_rational_ticks(
                        (Fraction(plan.input.source_end_pts_ticks, 1) * src_tb) / tb,
                        plan.expect.pts_rounding,
                    )
                    target_last_dur = end_converted - target_pts[-1]
            elif plan.input.last_frame_duration_ticks is not None:
                if src_tb == tb:
                    target_last_dur = plan.input.last_frame_duration_ticks
                else:
                    end_src = plan.input.vfr_pts_ticks[-1] + plan.input.last_frame_duration_ticks
                    end_converted = round_rational_ticks(
                        (Fraction(end_src, 1) * src_tb) / tb, plan.expect.pts_rounding
                    )
                    target_last_dur = end_converted - target_pts[-1]
        else:
            cfr_last_pts = round_rational_ticks(
                (Fraction(frames - 1, 1) / fps) / tb, plan.expect.pts_rounding
            )
            cfr_end_ticks = round_rational_ticks(
                (Fraction(frames, 1) / fps) / tb, plan.expect.pts_rounding
            )
            target_last_dur = cfr_end_ticks - cfr_last_pts
            encode_cmd.extend(["-enc_time_base", tb_str])

        enc_out_path = (
            tmp_pre_mux_path if (target_last_dur is not None and target_last_dur > 0) else tmp_media_path
        )
        encode_cmd.extend(["-c:v", plan.output.codec, str(enc_out_path)])
        enc_proc = subprocess.Popen(
            encode_cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        try:
            assert enc_proc.stdin is not None
            for i in range(frames):
                enc_proc.stdin.write(
                    encode_frame_id_bytes(i, width=width, height=height, id_bytes=id_bytes)
                )
            enc_proc.stdin.close()
        except BrokenPipeError:
            pass
        stderr_raw = enc_proc.stderr.read() if enc_proc.stderr else b""
        enc_rc = enc_proc.wait(timeout=180)
        if enc_rc != 0:
            stderr_txt = stderr_raw.decode("utf-8", errors="replace").strip()
            raise FixtureBuildError(
                code="E_FIXTURE_ENCODE_FAILED",
                message=f"ffmpeg encode failed (exit {enc_rc}): {stderr_txt}",
            )

        if target_last_dur is not None and target_last_dur > 0:
            remux_proc = subprocess.run(
                [
                    ffmpeg_path,
                    "-nostdin",
                    "-v",
                    "error",
                    "-y",
                    "-copyts",
                    "-i",
                    str(tmp_pre_mux_path),
                    "-c:v",
                    "copy",
                    "-bsf:v",
                    f"setts=duration=if(eq(N\\,{frames - 1})\\,{target_last_dur}\\,DURATION)",
                    str(tmp_media_path),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=120,
            )
            if remux_proc.returncode != 0:
                stderr_txt = remux_proc.stderr.decode("utf-8", errors="replace").strip()
                raise FixtureBuildError(
                    code="E_FIXTURE_ENCODE_FAILED",
                    message=f"ffmpeg duration remux failed (exit {remux_proc.returncode}): {stderr_txt}",
                )

        # Streaming full round-trip pixel verification (all frames, O(1) memory)
        dec_proc = subprocess.Popen(
            [
                ffmpeg_path,
                "-nostdin",
                "-v",
                "error",
                "-i",
                str(tmp_media_path),
                "-map",
                "0:v:0",
                "-fps_mode",
                "passthrough",
                "-pix_fmt",
                plan.output.pixel_format,
                "-f",
                "rawvideo",
                "-",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            assert dec_proc.stdout is not None
            for idx in range(frames):
                buf = bytearray()
                while len(buf) < frame_size:
                    chunk = dec_proc.stdout.read(frame_size - len(buf))
                    if not chunk:
                        break
                    buf.extend(chunk)
                if len(buf) != frame_size:
                    raise FixtureBuildError(
                        code="E_FIXTURE_ROUNDTRIP_LENGTH",
                        message=f"Decoded truncated stream at frame {idx}: got {len(buf)} of {frame_size} bytes",
                    )
                expected_slice = encode_frame_id_bytes(
                    idx, width=width, height=height, id_bytes=id_bytes
                )
                if bytes(buf) != expected_slice:
                    raise FixtureBuildError(
                        code="E_FIXTURE_ROUNDTRIP_PIXEL",
                        message=f"Round-trip pixel mismatch at source frame {idx}",
                    )
            extra = dec_proc.stdout.read(1)
            if extra:
                raise FixtureBuildError(
                    code="E_FIXTURE_ROUNDTRIP_LENGTH",
                    message=f"Decoded stream had unexpected trailing bytes after {frames} frames",
                )
        finally:
            if dec_proc.stdout is not None:
                dec_proc.stdout.close()
            dec_err = dec_proc.stderr.read() if dec_proc.stderr else b""
            dec_rc = dec_proc.wait(timeout=180)
        if dec_rc != 0:
            raise FixtureBuildError(
                code="E_FIXTURE_DECODE_FAILED",
                message=f"ffmpeg decode failed for {tmp_media_path}: {dec_err.decode('utf-8', errors='replace').strip()}",
            )

        # Full round-trip PTS & stream metadata verification (all frames)
        stream_meta, pts_list = _probe_video(ffprobe_path, tmp_media_path)
        if len(pts_list) != frames:
            raise FixtureBuildError(
                code="E_FIXTURE_ROUNDTRIP_PTS_COUNT",
                message=f"Probed PTS frame count {len(pts_list)} != expected {frames}",
            )

        observed_tb = _parse_rational(str(stream_meta["time_base"]))
        if observed_tb != plan.expect.pts_time_base:
            raise FixtureBuildError(
                code="E_FIXTURE_TIME_BASE_MISMATCH",
                message=(
                    f"Fixture time_base {observed_tb} != expected {plan.expect.pts_time_base}"
                ),
            )

        max_delta = 0
        for idx, observed_pts in enumerate(pts_list):
            if plan.input.timing_mode == "vfr":
                assert plan.input.vfr_pts_ticks is not None
                expected_pts = plan.input.vfr_pts_ticks[idx]
            else:
                exact_time_s = Fraction(idx, 1) / fps
                expected_pts = round_rational_ticks(
                    exact_time_s / observed_tb, plan.expect.pts_rounding
                )
            delta = abs(observed_pts - expected_pts)
            if delta > max_delta:
                max_delta = delta
            if delta > plan.expect.pts_tolerance_ticks:
                raise FixtureBuildError(
                    code="E_FIXTURE_ROUNDTRIP_PTS_MISMATCH",
                    message=(
                        f"Source frame {idx} PTS {observed_pts} != expected {expected_pts} "
                        f"(delta={delta}, tolerance={plan.expect.pts_tolerance_ticks})"
                    ),
                )

        os.replace(tmp_media_path, final_media_path)
    finally:
        if tmp_media_path.exists():
            tmp_media_path.unlink(missing_ok=True)
        if tmp_pre_mux_path.exists():
            tmp_pre_mux_path.unlink(missing_ok=True)
        if tmp_filter_script.exists():
            tmp_filter_script.unlink(missing_ok=True)

    media_bytes = final_media_path.read_bytes()
    media_sha256 = hashlib.sha256(media_bytes).hexdigest()

    try:
        stored_media_path = os.path.relpath(final_media_path, manifests_dir.resolve())
    except ValueError:
        stored_media_path = str(final_media_path)

    manifest_on_disk: dict[str, Any] = {
        "manifest_version": MANIFEST_VERSION,
        "fixture_id": plan.fixture_id,
        "project_id": project_id,
        "generator_name": GENERATOR_NAME,
        "generator_version": GENERATOR_VERSION,
        "seed": seed,
        "license": license_id,
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "media_path": stored_media_path,
        "sha256": media_sha256,
        "size_bytes": len(media_bytes),
        "spec": {
            "width": width,
            "height": height,
            "fps": [fps.numerator, fps.denominator],
            "frames": frames,
            "timing_mode": plan.input.timing_mode,
            "container": plan.output.container,
            "codec": plan.output.codec,
            "pixel_format": plan.output.pixel_format,
            "pts_time_base": [
                plan.expect.pts_time_base.numerator,
                plan.expect.pts_time_base.denominator,
            ],
            "pts_rounding": plan.expect.pts_rounding,
        },
        "stream_metadata": {
            "codec_name": stream_meta.get("codec_name"),
            "width": stream_meta.get("width"),
            "height": stream_meta.get("height"),
            "pix_fmt": stream_meta.get("pix_fmt"),
            "r_frame_rate": stream_meta.get("r_frame_rate"),
            "avg_frame_rate": stream_meta.get("avg_frame_rate"),
            "time_base": stream_meta.get("time_base"),
        },
        "tool_info": {
            "ffmpeg_path": ffmpeg_path,
            "ffmpeg_version": _tool_version_line(ffmpeg_path),
            "ffprobe_path": ffprobe_path,
            "ffprobe_version": _tool_version_line(ffprobe_path),
            "shared_dependency_note": (
                "Fixture encoding and round-trip inspection use FFmpeg/FFprobe; "
                "independent pixel/PTS math is computed in Python."
            ),
        },
        "roundtrip_verified": True,
        "verified_frames": frames,
        "verified_pts_max_delta_ticks": max_delta,
    }

    manifest_path = manifests_dir / f"{plan.fixture_id}.manifest.json"
    _atomic_write_text(
        manifest_path, json.dumps(manifest_on_disk, indent=2, ensure_ascii=False) + "\n"
    )
    manifest = dict(manifest_on_disk)
    manifest["media_path"] = str(final_media_path)
    return manifest


def verify_fixture_manifest(manifest_path: Path) -> dict[str, Any]:
    """Verify that a fixture manifest exists, points to a present file, and matches SHA-256."""
    path = Path(manifest_path)
    if not path.is_file():
        raise FixtureBuildError(
            code="E_FIXTURE_MANIFEST_MISSING",
            message=f"Fixture manifest not found: {path}",
        )
    manifest = json.loads(path.read_text(encoding="utf-8"))
    media_path = Path(manifest["media_path"])
    if not media_path.is_absolute():
        media_path = (path.parent / media_path).resolve()
    if not media_path.is_file():
        raise FixtureBuildError(
            code="E_FIXTURE_MEDIA_MISSING",
            message=f"Fixture media file not found: {media_path}",
        )
    actual_sha = hashlib.sha256(media_path.read_bytes()).hexdigest()
    expected_sha = manifest["sha256"]
    if actual_sha != expected_sha:
        raise FixtureBuildError(
            code="E_FIXTURE_HASH_MISMATCH",
            message=(
                f"SHA-256 mismatch for {media_path}: expected {expected_sha}, got {actual_sha}"
            ),
        )
    manifest["media_path"] = str(media_path)
    return manifest

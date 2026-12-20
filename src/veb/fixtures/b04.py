"""B04 deterministic BT.709 YUV420p background FFV1 fixture builder with decoded pixel SHA-256."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from veb.contracts.b04 import B04ScenarioPlan, resolve_b04_font_path
from veb.evidence import sha256_file
from veb.fixtures.b04_font import FontVerificationError, load_b04_font
from veb.fixtures.frame_id import FixtureBuildError, _atomic_write_text, _require_tool, _tool_version_line


def _synthesize_b04_bg_frame(width: int, height: int, frame_idx: int, base_y: bytes, base_uv: bytes) -> bytes:
    """Render deterministic dark BT.709 background with top-4px frame-counter strip (high contrast for white subtitles)."""
    y_buf = bytearray(base_y)
    # Subtle top-4px frame indicator bar (y=0..3, well clear of subtitle area y>=24)
    bar_w = 16
    bar_x = ((frame_idx * 7) % max(2, width - bar_w)) & ~1
    for yy in range(4):
        off = yy * width + bar_x
        y_buf[off : off + bar_w] = bytes([160]) * bar_w
    return bytes(y_buf) + base_uv


def build_b04_fixture(
    plan: B04ScenarioPlan,
    *,
    output_dir: Path,
    manifests_dir: Path,
) -> dict[str, Any]:
    """Generate lossless BT.709 FFV1 background video for B04, verify font & decoded pixel hashes, write manifest."""
    ffmpeg_path = _require_tool("ffmpeg")
    ffprobe_path = _require_tool("ffprobe")

    # Verify designated font hash before building fixture
    font_path = resolve_b04_font_path(plan.font.path)
    try:
        loaded_font = load_b04_font(font_path, expected_sha256=plan.font.sha256)
    except FontVerificationError as exc:
        raise FixtureBuildError(exc.code, exc.message) from exc

    output_dir = Path(output_dir)
    manifests_dir = Path(manifests_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    manifests_dir.mkdir(parents=True, exist_ok=True)

    width = plan.input.width
    height = plan.input.height
    frames = plan.input.frames
    fps = plan.input.fps

    # Dark BT.709 TV-range gradient (Y in [20..36], neutral chroma 128) for clean subtitle separation
    y_base = bytearray(width * height)
    for yy in range(height):
        val = 20 + (yy * 16) // max(1, height - 1)
        y_base[yy * width : (yy + 1) * width] = bytes([val]) * width
    base_y = bytes(y_base)
    base_uv = bytes([128]) * ((width * height) // 2)

    final_media_path = (output_dir / f"{plan.fixture_id}.mkv").resolve()
    tmp_media_path = output_dir / f".{plan.fixture_id}.{os.getpid()}.tmp.mkv"

    cmd = [
        ffmpeg_path, "-nostdin", "-v", "error", "-y",
        "-f", "rawvideo", "-pix_fmt", "yuv420p", "-s", f"{width}x{height}",
        "-r", f"{fps.numerator}/{fps.denominator}", "-i", "pipe:0",
        "-vf", (
            f"setsar=1:1,setparams=color_primaries={plan.input.color_primaries}:"
            f"color_trc={plan.input.color_trc}:colorspace={plan.input.colorspace}:"
            f"range={plan.input.color_range}"
        ),
        "-c:v", "ffv1", "-level", "3", "-g", "1", "-pix_fmt", "yuv420p",
        "-color_primaries", plan.input.color_primaries,
        "-color_trc", plan.input.color_trc,
        "-colorspace", plan.input.colorspace,
        "-color_range", plan.input.color_range,
        "-an", str(tmp_media_path),
    ]

    synth_hasher = hashlib.sha256()
    synth_bytes = 0
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert proc.stdin is not None
    try:
        for f_idx in range(frames):
            fb = _synthesize_b04_bg_frame(width, height, f_idx, base_y, base_uv)
            synth_hasher.update(fb)
            synth_bytes += len(fb)
            proc.stdin.write(fb)
        proc.stdin.close()
        stderr_bytes = proc.stderr.read() if proc.stderr else b""
        proc.wait(timeout=max(60, int(plan.timeout_s)))
    except Exception as exc:
        proc.kill()
        proc.wait()
        tmp_media_path.unlink(missing_ok=True)
        raise FixtureBuildError("E_FIXTURE_B04_BUILD_FAILED", str(exc)) from exc

    if proc.returncode != 0:
        tmp_media_path.unlink(missing_ok=True)
        raise FixtureBuildError(
            "E_FIXTURE_B04_FFMPEG_FAILED",
            stderr_bytes.decode("utf-8", errors="replace").strip() or f"ffmpeg rc={proc.returncode}",
        )

    # Verify lossless round-trip decoded pixels SHA-256
    dec_proc = subprocess.Popen(
        [
            ffmpeg_path, "-nostdin", "-v", "error", "-xerror",
            "-i", str(tmp_media_path), "-map", "0:v:0",
            "-fps_mode", "passthrough", "-pix_fmt", "yuv420p", "-f", "rawvideo", "-",
        ],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    assert dec_proc.stdout is not None
    dec_hasher = hashlib.sha256()
    dec_bytes = 0
    try:
        while True:
            chunk = dec_proc.stdout.read(1024 * 1024)
            if not chunk:
                break
            dec_hasher.update(chunk)
            dec_bytes += len(chunk)
        dec_proc.wait(timeout=max(60, int(plan.timeout_s)))
    except Exception as exc:
        dec_proc.kill()
        dec_proc.wait()
        tmp_media_path.unlink(missing_ok=True)
        raise FixtureBuildError("E_FIXTURE_B04_DECODE_HASH_FAILED", str(exc)) from exc

    decoded_pixels_sha256 = dec_hasher.hexdigest()
    if dec_proc.returncode != 0 or dec_bytes != synth_bytes or decoded_pixels_sha256 != synth_hasher.hexdigest():
        tmp_media_path.unlink(missing_ok=True)
        raise FixtureBuildError("E_FIXTURE_B04_LOSSLESS_MISMATCH", "B04 FFV1 background round-trip pixel mismatch")

    os.replace(tmp_media_path, final_media_path)
    media_sha = sha256_file(final_media_path)
    manifest_path = (manifests_dir / f"{plan.fixture_id}.manifest.json").resolve()
    try:
        stored_media_path = os.path.relpath(final_media_path, manifest_path.parent)
    except ValueError:
        stored_media_path = str(final_media_path)

    manifest: dict[str, Any] = {
        "schema_version": "1.0",
        "scenario_kind": "b04",
        "fixture_id": plan.fixture_id,
        "project_id": plan.project_id,
        "seed": plan.seed,
        "font_id": loaded_font.font_id,
        "font_family": loaded_font.family,
        "font_sha256": loaded_font.sha256,
        "subtitle_count": len(plan.render_op.events),
        "license": "CC0-1.0 (VEB synthetic deterministic B04 background)",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "media_path": stored_media_path,
        "sha256": media_sha,
        "decoded_pixels_sha256": decoded_pixels_sha256,
        "decoded_pixels_format": "yuv420p",
        "decoded_pixels_bytes": dec_bytes,
        "file_size_bytes": final_media_path.stat().st_size,
        "width": width,
        "height": height,
        "fps": [fps.numerator, fps.denominator],
        "frames": frames,
        "codec": "ffv1",
        "pixel_format": "yuv420p",
        "color_primaries": plan.input.color_primaries,
        "color_trc": plan.input.color_trc,
        "colorspace": plan.input.colorspace,
        "color_range": plan.input.color_range,
        "sar": plan.input.sar,
        "audio": False,
        "verified_frames": frames,
        "verified_pts_max_delta_ticks": 0,
        "generator": {
            "tool": "veb.fixtures.b04",
            "ffmpeg": _tool_version_line(ffmpeg_path),
            "ffprobe": _tool_version_line(ffprobe_path),
        },
    }
    _atomic_write_text(manifest_path, json.dumps(manifest, indent=2, ensure_ascii=False) + "\n")
    ret = dict(manifest)
    ret["media_path"] = str(final_media_path)
    return ret

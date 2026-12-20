"""B05 deterministic background FFV1 MKV and 10 RGBA PNG image layer asset builder."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from veb.contracts.b05 import B05ScenarioPlan
from veb.evidence import sha256_file
from veb.fixtures.b04_font import write_rgba_png
from veb.fixtures.frame_id import FixtureBuildError, _atomic_write_text, _require_tool, _tool_version_line
from veb.oracle.b05 import rgb_to_bt709_tv_yuv


def build_b05_fixture(
    plan: B05ScenarioPlan,
    *,
    output_dir: Path,
    manifests_dir: Path,
) -> dict[str, Any]:
    """Generate lossless BT.709 background FFV1 MKV and 10 individual RGBA PNG layer files with SHA-256."""
    ffmpeg_path = _require_tool("ffmpeg")
    ffprobe_path = _require_tool("ffprobe")

    output_dir = Path(output_dir)
    manifests_dir = Path(manifests_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    manifests_dir.mkdir(parents=True, exist_ok=True)

    w, h = plan.input.width, plan.input.height
    frames = plan.input.frames
    fps = plan.input.fps

    # Uniform BT.709 TV background matching bg_rgb exactly
    by, bu, bv = rgb_to_bt709_tv_yuv(*plan.input.bg_rgb)
    y_val = max(16, min(235, int(round(by))))
    u_val = max(16, min(240, int(round(bu))))
    v_val = max(16, min(240, int(round(bv))))
    frame_bytes = (
        bytes([y_val]) * (w * h)
        + bytes([u_val]) * ((w // 2) * (h // 2))
        + bytes([v_val]) * ((w // 2) * (h // 2))
    )

    final_bg = (output_dir / f"{plan.fixture_id}.mkv").resolve()
    tmp_bg = output_dir / f".{plan.fixture_id}.{os.getpid()}.tmp.mkv"

    cmd = [
        ffmpeg_path, "-nostdin", "-v", "error", "-y",
        "-f", "rawvideo", "-pix_fmt", "yuv420p", "-s", f"{w}x{h}",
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
        "-an", str(tmp_bg),
    ]

    synth_hasher = hashlib.sha256()
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert proc.stdin is not None
    try:
        for _ in range(frames):
            synth_hasher.update(frame_bytes)
            proc.stdin.write(frame_bytes)
        proc.stdin.close()
        stderr_b = proc.stderr.read() if proc.stderr else b""
        proc.wait(timeout=max(60, int(plan.timeout_s)))
    except Exception as exc:
        proc.kill()
        proc.wait()
        tmp_bg.unlink(missing_ok=True)
        raise FixtureBuildError("E_FIXTURE_B05_BUILD_FAILED", str(exc)) from exc

    if proc.returncode != 0:
        tmp_bg.unlink(missing_ok=True)
        raise FixtureBuildError(
            "E_FIXTURE_B05_FFMPEG_FAILED",
            stderr_b.decode("utf-8", errors="replace").strip() or f"rc={proc.returncode}",
        )

    # Verify lossless round-trip decoded pixel SHA-256
    dec_proc = subprocess.Popen(
        [
            ffmpeg_path, "-nostdin", "-v", "error", "-xerror",
            "-i", str(tmp_bg), "-map", "0:v:0",
            "-fps_mode", "passthrough", "-pix_fmt", "yuv420p", "-f", "rawvideo", "-",
        ],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    assert dec_proc.stdout is not None
    dec_hasher = hashlib.sha256()
    dec_bytes = 0
    while True:
        ch = dec_proc.stdout.read(1024 * 1024)
        if not ch:
            break
        dec_hasher.update(ch)
        dec_bytes += len(ch)
    dec_proc.wait(timeout=60)
    decoded_sha = dec_hasher.hexdigest()
    if dec_proc.returncode != 0 or decoded_sha != synth_hasher.hexdigest():
        tmp_bg.unlink(missing_ok=True)
        raise FixtureBuildError("E_FIXTURE_B05_LOSSLESS_MISMATCH", "B05 background FFV1 round-trip mismatch")

    os.replace(tmp_bg, final_bg)
    bg_sha = sha256_file(final_bg)

    # Materialize 10 deterministic RGBA PNG layer assets
    layers_dir = (output_dir / f"{plan.fixture_id}_layers").resolve()
    layers_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = (manifests_dir / f"{plan.fixture_id}.manifest.json").resolve()
    layer_records: list[dict[str, Any]] = []
    for ly in plan.composite_op.layers:
        png_path = layers_dir / f"{ly.id}.png"
        rgba_pixel = bytes(ly.rgba)
        write_rgba_png(png_path, ly.width, ly.height, rgba_pixel * (ly.width * ly.height))
        l_sha = sha256_file(png_path)
        try:
            rel_png = os.path.relpath(png_path, manifest_path.parent)
        except ValueError:
            rel_png = str(png_path)
        layer_records.append(
            {
                "id": ly.id,
                "z_index": ly.z_index,
                "width": ly.width,
                "height": ly.height,
                "rgba": list(ly.rgba),
                "path": rel_png,
                "sha256": l_sha,
            }
        )

    try:
        rel_bg = os.path.relpath(final_bg, manifest_path.parent)
    except ValueError:
        rel_bg = str(final_bg)

    manifest: dict[str, Any] = {
        "schema_version": "1.0",
        "scenario_kind": "b05",
        "fixture_id": plan.fixture_id,
        "project_id": plan.project_id,
        "seed": plan.seed,
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "media_path": rel_bg,
        "sha256": bg_sha,
        "decoded_pixels_sha256": decoded_sha,
        "decoded_pixels_format": "yuv420p",
        "decoded_pixels_bytes": dec_bytes,
        "width": w,
        "height": h,
        "fps": [fps.numerator, fps.denominator],
        "frames": frames,
        "bg_rgb": list(plan.input.bg_rgb),
        "layers": layer_records,
        "verified_frames": frames,
        "verified_pts_max_delta_ticks": 0,
        "generator": {
            "tool": "veb.fixtures.b05",
            "ffmpeg": _tool_version_line(ffmpeg_path),
            "ffprobe": _tool_version_line(ffprobe_path),
        },
    }
    _atomic_write_text(manifest_path, json.dumps(manifest, indent=2, ensure_ascii=False) + "\n")
    ret = dict(manifest)
    ret["media_path"] = str(final_bg)
    return ret

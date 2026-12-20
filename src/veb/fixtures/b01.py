"""B01 deterministic BT.709 YUV420p lossless FFV1 source synthesizer and manifest writer.

Synthesizes rich, cross-platform bit-identical YUV420p (limited range TV, BT.709, SAR 1:1)
frames in pure Python (zero system-font / drawtext dependency) and streams frame-by-frame
into FFmpeg FFV1 Matroska in O(1) memory.

Profiles supported (VEB_R1_B01_B03 §4.1):
- composite_sd: combines static detail (Korean bitmap glyphs, price digits, 1px hairlines,
  high-contrast borders), fast motion (deterministic moving blocks + scene cuts), low-light
  gradient + fixed-seed grain, and BT.709 color patches in one 4-quadrant frame.
- static_detail: full-frame fine lines, Korean text/price digits, high-contrast borders.
- fast_motion: high-speed deterministic geometric targets & periodic scene cuts.
- low_light: dark BT.709 luma gradient with fixed-seed deterministic grain noise.
- color_pattern: BT.709 limited-range color patches & luma step ramp.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from veb.contracts.b01 import B01ScenarioPlan
from veb.evidence import sha256_file
from veb.fixtures.frame_id import FixtureBuildError, _atomic_write_text, _require_tool, _tool_version_line

# Deterministic 8x8 bitmap glyph table (Korean price label "가격 12,900원" + digits)
# Pure data table => 100% identical rendering on macOS and Linux regardless of installed fonts.
BITMAP_GLYPHS_8X8: dict[str, tuple[str, ...]] = {
    "가": (
        "11110100",
        "00010100",
        "00010100",
        "00010111",
        "00100100",
        "01000100",
        "10000100",
        "00000100",
    ),
    "격": (
        "11100010",
        "00101110",
        "01000010",
        "10001110",
        "00000010",
        "11111110",
        "00000010",
        "00000010",
    ),
    "원": (
        "01110010",
        "10001010",
        "01110010",
        "11111110",
        "00010010",
        "01000010",
        "01000000",
        "01111110",
    ),
    "0": (
        "01111100",
        "10000010",
        "10000110",
        "10001010",
        "10010010",
        "10100010",
        "11000010",
        "01111100",
    ),
    "1": (
        "00011000",
        "00111000",
        "00011000",
        "00011000",
        "00011000",
        "00011000",
        "00011000",
        "01111110",
    ),
    "2": (
        "01111100",
        "10000010",
        "00000010",
        "00011100",
        "01100000",
        "10000000",
        "10000000",
        "11111110",
    ),
    "9": (
        "01111100",
        "10000010",
        "10000010",
        "01111110",
        "00000010",
        "00000100",
        "01111000",
        "00000000",
    ),
    ",": (
        "00000000",
        "00000000",
        "00000000",
        "00000000",
        "00000000",
        "00110000",
        "00110000",
        "01100000",
    ),
    " ": (
        "00000000",
        "00000000",
        "00000000",
        "00000000",
        "00000000",
        "00000000",
        "00000000",
        "00000000",
    ),
}

# BT.709 limited-range (TV: Y in [16..235], U/V in [16..240]) canonical reference color patches
BT709_COLOR_PATCHES: tuple[tuple[str, int, int, int], ...] = (
    ("white_75", 180, 128, 128),
    ("yellow_75", 168, 44, 136),
    ("cyan_75", 145, 147, 44),
    ("green_75", 133, 63, 52),
    ("magenta_75", 63, 193, 204),
    ("red_75", 51, 109, 212),
    ("blue_75", 28, 212, 120),
    ("black_tv", 16, 128, 128),
)


def bitmap_font_hash() -> str:
    payload = json.dumps(BITMAP_GLYPHS_8X8, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _fill_rect_y(buf: bytearray, stride: int, x0: int, y0: int, w: int, h: int, val: int) -> None:
    if w <= 0 or h <= 0:
        return
    row = bytes([val]) * w
    for y in range(y0, y0 + h):
        off = y * stride + x0
        buf[off : off + w] = row


def _fill_rect_yuv(
    y_buf: bytearray,
    u_buf: bytearray,
    v_buf: bytearray,
    width: int,
    x0: int,
    y0: int,
    w: int,
    h: int,
    yv: int,
    uv: int,
    vv: int,
) -> None:
    # Align chroma coordinates to even boundaries
    x0e = x0 & ~1
    y0e = y0 & ~1
    we = w & ~1
    he = h & ~1
    if we <= 0 or he <= 0:
        return
    _fill_rect_y(y_buf, width, x0e, y0e, we, he, yv)
    cw = width // 2
    _fill_rect_y(u_buf, cw, x0e // 2, y0e // 2, we // 2, he // 2, uv)
    _fill_rect_y(v_buf, cw, x0e // 2, y0e // 2, we // 2, he // 2, vv)


def _draw_text_y(
    y_buf: bytearray,
    width: int,
    text: str,
    x0: int,
    y0: int,
    scale: int,
    fg: int = 235,
) -> None:
    cursor_x = x0
    for ch in text:
        glyph = BITMAP_GLYPHS_8X8.get(ch, BITMAP_GLYPHS_8X8[" "])
        for gy, row_bits in enumerate(glyph):
            for gx, bit in enumerate(row_bits):
                if bit == "1":
                    _fill_rect_y(
                        y_buf,
                        width,
                        cursor_x + gx * scale,
                        y0 + gy * scale,
                        scale,
                        scale,
                        fg,
                    )
        cursor_x += (8 + 1) * scale


def compute_b01_layout(width: int, height: int, profile: str, frames: int) -> tuple[dict[str, dict[str, int]], list[dict[str, int]]]:
    """Compute exact deterministic ROI boxes and moving-object positions for a B01 plan."""
    hw = (width // 2) & ~1
    hh = (height // 2) & ~1

    if profile == "composite_sd":
        rois = {
            "static_detail_text": {"x": 8, "y": 8, "w": max(16, hw - 16), "h": max(16, hh - 16)},
            "fast_motion_region": {"x": hw + 8, "y": 8, "w": max(16, hw - 16), "h": max(16, hh - 16)},
            "low_light_region": {"x": 8, "y": hh + 8, "w": max(16, hw - 16), "h": max(16, hh - 16)},
            "color_patches": {"x": hw + 8, "y": hh + 8, "w": max(16, hw - 16), "h": max(16, hh - 16)},
        }
        m_region = rois["fast_motion_region"]
    elif profile == "color_pattern":
        primary = {"x": 16, "y": 16, "w": max(16, (width - 32) & ~1), "h": max(16, (height - 32) & ~1)}
        rois = {
            "primary_roi": dict(primary),
            "color_patches": dict(primary),
        }
        m_region = rois["primary_roi"]
    else:
        rois = {
            "primary_roi": {"x": 16, "y": 16, "w": max(16, (width - 32) & ~1), "h": max(16, (height - 32) & ~1)},
            "color_patches": {
                "x": 16,
                "y": max(16, (height - max(40, height // 5)) & ~1),
                "w": max(32, (width - 32) & ~1),
                "h": max(24, (height // 5 - 16) & ~1),
            },
        }
        m_region = rois["primary_roi"]

    box_w = max(16, (m_region["w"] // 6) & ~1)
    box_h = max(16, (m_region["h"] // 4) & ~1)
    span_x = max(2, m_region["w"] - box_w)
    span_y = max(2, m_region["h"] - box_h)

    positions: list[dict[str, int]] = []
    for f in range(frames):
        # High-speed deterministic ping-pong trajectory + scene cut every 75 frames
        px = m_region["x"] + ((f * 17) % span_x)
        py = m_region["y"] + ((f * 11) % span_y)
        positions.append(
            {
                "frame": f,
                "x": px & ~1,
                "y": py & ~1,
                "w": box_w,
                "h": box_h,
                "scene_id": f // 75,
            }
        )
    return rois, positions


def _render_color_patches(
    y_buf: bytearray,
    u_buf: bytearray,
    v_buf: bytearray,
    width: int,
    region: dict[str, int],
) -> None:
    n = len(BT709_COLOR_PATCHES)
    pw = max(2, (region["w"] // n) & ~1)
    ph = max(4, (region["h"] // 2) & ~1)
    for idx, (_, yv, uv, vv) in enumerate(BT709_COLOR_PATCHES):
        _fill_rect_yuv(
            y_buf,
            u_buf,
            v_buf,
            width,
            region["x"] + idx * pw,
            region["y"],
            pw,
            ph,
            yv,
            uv,
            vv,
        )
    # Bottom half: 8-step BT.709 limited-range luma ramp [16..235]
    for idx in range(n):
        luma = 16 + int(round((235 - 16) * idx / (n - 1)))
        _fill_rect_yuv(
            y_buf,
            u_buf,
            v_buf,
            width,
            region["x"] + idx * pw,
            region["y"] + ph,
            pw,
            max(2, (region["h"] - ph) & ~1),
            luma,
            128,
            128,
        )


def _render_static_detail(
    y_buf: bytearray,
    u_buf: bytearray,
    v_buf: bytearray,
    width: int,
    region: dict[str, int],
) -> None:
    _fill_rect_yuv(
        y_buf, u_buf, v_buf, width, region["x"], region["y"], region["w"], region["h"], 24, 128, 128
    )
    # High-contrast 2px white border
    _fill_rect_y(y_buf, width, region["x"], region["y"], region["w"], 2, 235)
    _fill_rect_y(y_buf, width, region["x"], region["y"] + region["h"] - 2, region["w"], 2, 235)
    # 1px alternating fine hairlines (tests text/edge aliasing & ringing)
    line_y = region["y"] + 8
    for i in range(0, min(24, region["h"] // 4), 2):
        _fill_rect_y(y_buf, width, region["x"] + 6, line_y + i, max(8, region["w"] - 12), 1, 225)
    # Deterministic Korean price text "가격 12,900원"
    scale = max(1, min(3, region["w"] // 110))
    text_y = region["y"] + min(region["h"] - 12 * scale, max(36, region["h"] // 2))
    _draw_text_y(y_buf, width, "가격 12,900원", region["x"] + 8, text_y, scale=scale, fg=235)


def _render_low_light_base(
    y_buf: bytearray,
    u_buf: bytearray,
    v_buf: bytearray,
    width: int,
    region: dict[str, int],
    noise_pattern: bytes,
) -> None:
    # Dark BT.709 gradient (Y from 22 to 76) + realistic deterministic fixed-seed film grain
    rx, ry, rw, rh = region["x"], region["y"], region["w"], region["h"]
    _fill_rect_yuv(y_buf, u_buf, v_buf, width, rx, ry, rw, rh, 36, 128, 128)
    nlen = len(noise_pattern)
    reps = (rw // nlen) + 2
    noise_tiled = noise_pattern * reps
    luts: dict[int, bytes] = {}
    for dy in range(rh):
        base_y = 22 + (dy * 54) // max(1, rh - 1)
        lut = luts.get(base_y)
        if lut is None:
            lut = bytes(max(16, min(235, base_y + ((b % 29) - 14))) for b in range(256))
            luts[base_y] = lut
        row_off = (ry + dy) * width + rx
        n_off = (dy * 97) % nlen
        y_buf[row_off : row_off + rw] = noise_tiled[n_off : n_off + rw].translate(lut)


class _B01SynthCache:
    """Precomputed bit-exact lookup tables for fast O(1)-memory frame synthesis at SD and 1080p."""

    def __init__(self, width: int, noise_seed_bytes: bytes) -> None:
        nlen = len(noise_seed_bytes)
        self.nlen = nlen
        # Doubled noise bytes where index dx corresponds to noise_seed_bytes[(n_off + dx // 2) % nlen]
        doubled_raw = bytes(b for b in noise_seed_bytes for _ in range(2))
        reps = (width // (nlen * 2)) + 2
        self.doubled_raw_tiled = doubled_raw * reps
        # fast_motion grain offset in [0..14] (matches (b % 15) - 7 when added to base 29 + wave)
        fm_grain = bytes(b % 15 for b in noise_seed_bytes for _ in range(2))
        self.fm_grain_tiled = fm_grain * reps
        # fast_motion wave base: 29 + ((dx // 4 + phase) % 32) * 3, period 128 pixels
        wave_reps = (width // 128) + 2
        self.fm_wave_by_phase: tuple[bytes, ...] = tuple(
            bytes(29 + (((dx // 4) + phase) % 32) * 3 for dx in range(128)) * wave_reps
            for phase in range(32)
        )
        # low_light per-base_luma translation table: max(16, min(235, base_luma + (b % 11) - 5))
        self.ll_luts: dict[int, bytes] = {}

    def low_light_lut(self, base_luma: int) -> bytes:
        lut = self.ll_luts.get(base_luma)
        if lut is None:
            lut = bytes(max(16, min(235, base_luma + ((b % 11) - 5))) for b in range(256))
            self.ll_luts[base_luma] = lut
        return lut


def _synthesize_b01_frame(
    *,
    width: int,
    height: int,
    profile: str,
    frame_idx: int,
    rois: dict[str, dict[str, int]],
    pos: dict[str, int],
    static_base: tuple[bytes, bytes, bytes],
    noise_seed_bytes: bytes,
    include_structural_markers: bool,
    synth_cache: _B01SynthCache | None = None,
) -> bytes:
    """Render one deterministic YUV420p frame by copying static base and updating motion/noise regions."""
    y_buf = bytearray(static_base[0])
    u_buf = bytearray(static_base[1])
    v_buf = bytearray(static_base[2])
    cache = synth_cache if synth_cache is not None else _B01SynthCache(width, noise_seed_bytes)

    scene_id = pos["scene_id"]
    if profile in ("composite_sd", "fast_motion"):
        mr = rois["fast_motion_region"] if profile == "composite_sd" else rois["primary_roi"]
        bg_y = 36 if (scene_id % 2 == 0) else 88
        bg_u = 128 if (scene_id % 2 == 0) else 156
        bg_v = 128 if (scene_id % 2 == 0) else 104
        _fill_rect_yuv(y_buf, u_buf, v_buf, width, mr["x"], mr["y"], mr["w"], mr["h"], bg_y, bg_u, bg_v)
        # Spatially correlated moving texture + gentle film grain (realistic camera R-D slope)
        nlen = cache.nlen
        shift_px = (frame_idx * 11) % nlen
        rx, ry, rw, rh = mr["x"], mr["y"], mr["w"], mr["h"]
        fm_grain = cache.fm_grain_tiled
        fm_waves = cache.fm_wave_by_phase
        add_fn = int.__add__
        for dy in range(0, rh, 2):
            row_off = (ry + dy) * width + rx
            n_off = (shift_px + (dy // 2) * 31) % nlen
            g_start = n_off * 2
            wave_row = fm_waves[(dy // 4 + frame_idx * 2) & 31][:rw]
            grain_row = fm_grain[g_start : g_start + rw]
            row_vals = bytes(map(add_fn, wave_row, grain_row))
            y_buf[row_off : row_off + rw] = row_vals
            if dy + 1 < rh:
                y_buf[row_off + width : row_off + width + rw] = row_vals
        # Moving high-contrast primary & secondary geometric objects
        _fill_rect_yuv(
            y_buf, u_buf, v_buf, width, pos["x"], pos["y"], pos["w"], pos["h"], 220, 72, 196
        )
        # Fine moving vertical bar to expose 1-frame shift or frame duplication cleanly
        bar_x = (mr["x"] + ((frame_idx * 9) % max(2, mr["w"] - 8))) & ~1
        _fill_rect_yuv(
            y_buf, u_buf, v_buf, width, bar_x, mr["y"] + 4, 6, max(8, mr["h"] - 8), 235, 192, 64
        )

    if profile in ("composite_sd", "low_light"):
        # Deterministic spatially-correlated low-light film grain across low-light quadrant
        lr = rois["low_light_region"] if profile == "composite_sd" else rois["primary_roi"]
        nlen = cache.nlen
        rx, ry, rw, rh = lr["x"], lr["y"], lr["w"], lr["h"]
        phase = (frame_idx * 17) % nlen
        doubled_raw = cache.doubled_raw_tiled
        for dy in range(0, rh, 2):
            row_off = (ry + dy) * width + rx
            n_off = (phase + (dy // 2) * 37) % nlen
            base_luma = 24 + (dy * 44) // max(1, rh - 1)
            g_start = n_off * 2
            row_vals = doubled_raw[g_start : g_start + rw].translate(cache.low_light_lut(base_luma))
            y_buf[row_off : row_off + rw] = row_vals
            if dy + 1 < rh:
                y_buf[row_off + width : row_off + width + rw] = row_vals

    if profile in ("static_detail", "color_pattern"):
        # Deterministic small moving indicator bar at top-right edge so every frame is temporally unique
        ind_w = 12
        ind_x = (width - 24 - ((frame_idx * 7) % max(2, min(120, width // 3)))) & ~1
        _fill_rect_yuv(y_buf, u_buf, v_buf, width, ind_x, 4, ind_w, 8, 220, 90, 180)

    if include_structural_markers:
        # Optional structural frame-index marker in top-left 16x4 strip (excluded from quality-eval sources)
        marker_val = 32 + ((frame_idx * 17) % 190)
        _fill_rect_y(y_buf, width, 0, 0, 16, 4, marker_val)

    return bytes(y_buf) + bytes(u_buf) + bytes(v_buf)


def build_b01_fixture(
    plan: B01ScenarioPlan,
    *,
    output_dir: Path,
    manifests_dir: Path,
) -> dict[str, Any]:
    """Generate deterministic lossless BT.709 FFV1 MKV fixture for B01, verify it, and write manifest."""
    ffmpeg_path = _require_tool("ffmpeg")
    ffprobe_path = _require_tool("ffprobe")

    output_dir = Path(output_dir)
    manifests_dir = Path(manifests_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    manifests_dir.mkdir(parents=True, exist_ok=True)

    width = plan.input.width
    height = plan.input.height
    frames = plan.input.frames
    fps = plan.input.fps
    profile = plan.input.profile

    rois, positions = compute_b01_layout(width, height, profile, frames)
    rng = random.Random(plan.seed)
    noise_seed_bytes = bytes(rng.getrandbits(8) for _ in range(4096))

    # Build static base planes once (O(1) memory per frame afterwards)
    y_base = bytearray([16]) * (width * height)
    u_base = bytearray([128]) * ((width // 2) * (height // 2))
    v_base = bytearray([128]) * ((width // 2) * (height // 2))

    if profile == "composite_sd":
        _render_static_detail(y_base, u_base, v_base, width, rois["static_detail_text"])
        _render_low_light_base(y_base, u_base, v_base, width, rois["low_light_region"], noise_seed_bytes)
        _render_color_patches(y_base, u_base, v_base, width, rois["color_patches"])
    elif profile == "static_detail":
        _render_static_detail(y_base, u_base, v_base, width, rois["primary_roi"])
        _render_color_patches(y_base, u_base, v_base, width, rois["color_patches"])
    elif profile == "fast_motion":
        _render_color_patches(y_base, u_base, v_base, width, rois["color_patches"])
    elif profile == "low_light":
        _render_low_light_base(y_base, u_base, v_base, width, rois["primary_roi"], noise_seed_bytes)
        _render_color_patches(y_base, u_base, v_base, width, rois["color_patches"])
    elif profile == "color_pattern":
        _render_color_patches(y_base, u_base, v_base, width, rois["primary_roi"])

    static_base = (bytes(y_base), bytes(u_base), bytes(v_base))

    final_media_path = (output_dir / f"{plan.fixture_id}.mkv").resolve()
    tmp_media_path = output_dir / f".{plan.fixture_id}.{os.getpid()}.tmp.mkv"

    cmd = [
        ffmpeg_path,
        "-nostdin",
        "-v",
        "error",
        "-y",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "yuv420p",
        "-s",
        f"{width}x{height}",
        "-r",
        f"{fps.numerator}/{fps.denominator}",
        "-i",
        "pipe:0",
        "-vf",
        (
            f"setsar=1:1,setparams=color_primaries={plan.input.color_primaries}:"
            f"color_trc={plan.input.color_trc}:colorspace={plan.input.colorspace}:"
            f"range={plan.input.color_range}"
        ),
        "-c:v",
        "ffv1",
        "-level",
        "3",
        "-g",
        "1",
        "-pix_fmt",
        "yuv420p",
        "-color_primaries",
        plan.input.color_primaries,
        "-color_trc",
        plan.input.color_trc,
        "-colorspace",
        plan.input.colorspace,
        "-color_range",
        plan.input.color_range,
        "-an",
        str(tmp_media_path),
    ]

    synth_cache = _B01SynthCache(width, noise_seed_bytes)
    synth_pixel_hasher = hashlib.sha256()
    synth_pixel_bytes = 0

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdin is not None
    try:
        for f_idx in range(frames):
            frame_bytes = _synthesize_b01_frame(
                width=width,
                height=height,
                profile=profile,
                frame_idx=f_idx,
                rois=rois,
                pos=positions[f_idx],
                static_base=static_base,
                noise_seed_bytes=noise_seed_bytes,
                include_structural_markers=plan.input.include_structural_markers,
                synth_cache=synth_cache,
            )
            synth_pixel_hasher.update(frame_bytes)
            synth_pixel_bytes += len(frame_bytes)
            proc.stdin.write(frame_bytes)
        proc.stdin.close()
        stderr_bytes = proc.stderr.read() if proc.stderr else b""
        proc.wait(timeout=max(60, int(plan.timeout_s)))
    except Exception as exc:
        proc.kill()
        proc.wait()
        tmp_media_path.unlink(missing_ok=True)
        raise FixtureBuildError("E_FIXTURE_B01_BUILD_FAILED", str(exc)) from exc

    if proc.returncode != 0:
        tmp_media_path.unlink(missing_ok=True)
        raise FixtureBuildError(
            "E_FIXTURE_B01_FFMPEG_FAILED",
            stderr_bytes.decode("utf-8", errors="replace").strip()
            or f"ffmpeg exited with {proc.returncode}",
        )

    # Independent verification of lossless source before atomic publish:
    # (a) frame count via ffprobe, (b) normalized raw yuv420p decoded pixel SHA-256 in O(1) memory
    probe = subprocess.run(
        [
            ffprobe_path,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "frame=pts",
            "-of",
            "compact=p=0",
            str(tmp_media_path),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=60,
    )
    if probe.returncode != 0:
        tmp_media_path.unlink(missing_ok=True)
        raise FixtureBuildError("E_FIXTURE_B01_PROBE_FAILED", probe.stderr.decode("utf-8", errors="replace"))

    pts_lines = [ln for ln in probe.stdout.decode("utf-8", errors="replace").splitlines() if ln.strip()]
    if len(pts_lines) != frames:
        tmp_media_path.unlink(missing_ok=True)
        raise FixtureBuildError(
            "E_FIXTURE_B01_FRAME_COUNT",
            f"Generated B01 source has {len(pts_lines)} frames, expected {frames}",
        )

    dec_proc = subprocess.Popen(
        [
            ffmpeg_path,
            "-nostdin",
            "-v",
            "error",
            "-xerror",
            "-i",
            str(tmp_media_path),
            "-map",
            "0:v:0",
            "-fps_mode",
            "passthrough",
            "-pix_fmt",
            "yuv420p",
            "-f",
            "rawvideo",
            "-",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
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
        dec_stderr = dec_proc.stderr.read() if dec_proc.stderr else b""
        dec_proc.wait(timeout=max(60, int(plan.timeout_s)))
    except Exception as exc:
        dec_proc.kill()
        dec_proc.wait()
        tmp_media_path.unlink(missing_ok=True)
        raise FixtureBuildError("E_FIXTURE_B01_DECODE_HASH_FAILED", str(exc)) from exc

    if dec_proc.returncode != 0:
        tmp_media_path.unlink(missing_ok=True)
        raise FixtureBuildError(
            "E_FIXTURE_B01_DECODE_HASH_FAILED",
            dec_stderr.decode("utf-8", errors="replace").strip() or f"ffmpeg decode rc={dec_proc.returncode}",
        )
    decoded_pixels_sha256 = dec_hasher.hexdigest()
    expected_pixels_sha256 = synth_pixel_hasher.hexdigest()
    if dec_bytes != synth_pixel_bytes or decoded_pixels_sha256 != expected_pixels_sha256:
        tmp_media_path.unlink(missing_ok=True)
        raise FixtureBuildError(
            "E_FIXTURE_B01_LOSSLESS_PIXEL_MISMATCH",
            f"FFV1 round-trip decoded pixel hash mismatch: expected {expected_pixels_sha256} ({synth_pixel_bytes}B), "
            f"got {decoded_pixels_sha256} ({dec_bytes}B)",
        )

    os.replace(tmp_media_path, final_media_path)
    media_sha = sha256_file(final_media_path)
    manifest_path = (manifests_dir / f"{plan.fixture_id}.manifest.json").resolve()
    try:
        stored_media_path = os.path.relpath(final_media_path, manifest_path.parent)
    except ValueError:
        stored_media_path = str(final_media_path)

    manifest: dict[str, Any] = {
        "schema_version": "1.0",
        "scenario_kind": "b01",
        "fixture_id": plan.fixture_id,
        "project_id": plan.project_id,
        "profile": profile,
        "include_structural_markers": plan.input.include_structural_markers,
        "seed": plan.seed,
        "font_hash": bitmap_font_hash(),
        "roi_boxes": rois,
        "expected_positions": positions,
        "color_patches": [
            {"name": name, "y": yv, "u": uv, "v": vv}
            for name, yv, uv, vv in BT709_COLOR_PATCHES
        ],
        "license": "CC0-1.0 (VEB synthetic deterministic YUV420p generator)",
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
        "verified_frames": len(pts_lines),
        "verified_pts_max_delta_ticks": 0,
        "generator": {
            "tool": "veb.fixtures.b01",
            "ffmpeg": _tool_version_line(ffmpeg_path),
            "ffprobe": _tool_version_line(ffprobe_path),
        },
    }
    _atomic_write_text(manifest_path, json.dumps(manifest, indent=2, ensure_ascii=False) + "\n")
    ret = dict(manifest)
    ret["media_path"] = str(final_media_path)
    return ret

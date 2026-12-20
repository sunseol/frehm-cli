#!/usr/bin/env python3
"""Generate the Frehm Public Beta representative product showcase example (Section C2).

100% self-contained and original (zero external downloads, zero third-party media,
zero Python third-party packages — standard library + `frehm` CLI + `ffmpeg` only).

Produces:
- Re-editable 10-second (300 frames @ 30fps, 1280x720) project using strictly relative asset paths
  so moving the entire folder anywhere still passes `frehm validate <dir>/project.json --check-assets`.
- Filled product info card (no empty glass panel) with Hangul title, specs, price, and promo badge
  laid out with verified margins so text/badge/card never overlap or clip at 1.0x or 0.5x scale.
- Before (`39,000원`) and after (`29,000원`) playable MP4s plus full-scale and half-scale inspection PNGs.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import shutil
import struct
import subprocess
import wave
import zlib
from pathlib import Path
from typing import Any


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _write_png_rgba(path: Path, width: int, height: int, rgba: bytearray) -> None:
    """Minimal deterministic RGBA PNG writer (stdlib zlib only)."""
    assert len(rgba) == width * height * 4
    raw = bytearray()
    row_bytes = width * 4
    for y in range(height):
        raw.append(0)  # filter type None
        start = y * row_bytes
        raw.extend(rgba[start : start + row_bytes])

    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(raw), level=6)
    png = b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")
    path.write_bytes(png)


def _fill_rounded_rect(
    buf: bytearray,
    w: int,
    h: int,
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    r: int,
    rgba: tuple[int, int, int, int],
) -> None:
    cr, cg, cb, ca = rgba
    for y in range(max(0, y0), min(h, y1)):
        cy = min(max(y, y0 + r), y1 - 1 - r)
        for x in range(max(0, x0), min(w, x1)):
            cx = min(max(x, x0 + r), x1 - 1 - r)
            if (x - cx) * (x - cx) + (y - cy) * (y - cy) <= r * r:
                off = (y * w + x) * 4
                buf[off] = cr
                buf[off + 1] = cg
                buf[off + 2] = cb
                buf[off + 3] = ca


def _make_spec_card_png(path: Path, width: int = 540, height: int = 330) -> None:
    """Create a styled translucent dark-slate product spec card with visual accents & bullet icons.

    Text lines are rendered crisply on top via Frehm subtitle clips aligned to the card's
    internal rows so they remain editable in project.json while never leaving an empty panel.
    """
    buf = bytearray(width * height * 4)
    # Outer card body
    _fill_rounded_rect(buf, width, height, 0, 0, width, height, 18, (18, 26, 44, 224))
    # Subtle inner border highlight
    for y in range(height):
        for x in range(width):
            off = (y * width + x) * 4
            if buf[off + 3] == 0:
                continue
            if y < 6:
                buf[off : off + 4] = bytes((56, 206, 245, 255))
            elif x < 2 or x >= width - 2 or y >= height - 2:
                buf[off : off + 4] = bytes((96, 146, 198, 220))
    # Header divider bar
    _fill_rounded_rect(buf, width, height, 28, 92, width - 28, 96, 2, (56, 206, 245, 190))
    # Three teal/amber status pill bullets aligned with spec subtitle rows
    for idx, cy in enumerate((148, 208, 268)):
        color = (56, 206, 245, 255) if idx < 2 else (255, 204, 86, 255)
        _fill_rounded_rect(buf, width, height, 30, cy - 10, 50, cy + 10, 6, color)
    _write_png_rgba(path, width, height, buf)


def _make_product_hero_png(path: Path, width: int = 500, height: int = 330) -> None:
    """Create an original geometric studio illustration of the 'Frehm Mini Stand Pro'."""
    buf = bytearray(width * height * 4)
    # Soft studio frame backdrop
    _fill_rounded_rect(buf, width, height, 0, 0, width, height, 18, (22, 34, 58, 210))
    # Subtle studio glow behind stand
    cx_g, cy_g = width * 0.5, height * 0.48
    for y in range(12, height - 12):
        for x in range(12, width - 12):
            off = (y * width + x) * 4
            if buf[off + 3] == 0:
                continue
            dx = (x - cx_g) / 170.0
            dy = (y - cy_g) / 130.0
            glow = math.exp(-(dx * dx + dy * dy))
            buf[off] = min(255, int(buf[off] + 44 * glow))
            buf[off + 1] = min(255, int(buf[off + 1] + 82 * glow))
            buf[off + 2] = min(255, int(buf[off + 2] + 115 * glow))

    # Desk shadow ellipse
    for y in range(255, 290):
        for x in range(110, 390):
            dx = (x - 250.0) / 132.0
            dy = (y - 272.0) / 15.0
            if dx * dx + dy * dy <= 1.0:
                off = (y * width + x) * 4
                buf[off : off + 4] = bytes((8, 12, 22, 215))

    # Brushed aluminum base plate
    _fill_rounded_rect(buf, width, height, 130, 246, 370, 272, 10, (196, 208, 224, 255))
    _fill_rounded_rect(buf, width, height, 136, 250, 364, 257, 3, (232, 240, 250, 255))
    # Non-slip silicone pad strips underneath
    _fill_rounded_rect(buf, width, height, 148, 268, 204, 274, 2, (42, 50, 66, 255))
    _fill_rounded_rect(buf, width, height, 296, 268, 352, 274, 2, (42, 50, 66, 255))

    # Angled central hinge arm (parallelogram)
    for y in range(126, 252):
        t = (y - 126) / 126.0
        x_center = int(268 - 32 * t)
        for x in range(x_center - 16, x_center + 16):
            off = (y * width + x) * 4
            shade = int(172 + 42 * (1.0 - abs(x - x_center) / 16.0))
            buf[off : off + 4] = bytes((shade, shade + 8, min(255, shade + 18), 255))

    # Precision circular hinge joint
    for y in range(106, 154):
        for x in range(244, 292):
            d2 = (x - 268) ** 2 + (y - 130) ** 2
            if d2 <= 22 * 22:
                off = (y * width + x) * 4
                if d2 <= 9 * 9:
                    buf[off : off + 4] = bytes((56, 206, 245, 255))
                else:
                    buf[off : off + 4] = bytes((216, 226, 238, 255))

    # Top cradle plate & mini display bezel
    _fill_rounded_rect(buf, width, height, 152, 62, 356, 188, 14, (28, 36, 52, 255))
    _fill_rounded_rect(buf, width, height, 162, 72, 346, 178, 8, (14, 22, 38, 255))
    # Minimal timeline waveform preview bars on the cradled screen
    bar_colors = [
        (56, 206, 245, 255),
        (96, 228, 178, 255),
        (255, 214, 96, 255),
        (240, 108, 118, 255),
    ]
    for i, col in enumerate(bar_colors):
        bx0 = 178 + (i * 12)
        by0 = 92 + i * 19
        bx1 = 330 - (i * 16)
        _fill_rounded_rect(buf, width, height, bx0, by0, bx1, by0 + 11, 4, col)

    _write_png_rgba(path, width, height, buf)


def _make_promo_badge_png(path: Path, width: int = 220, height: int = 60) -> None:
    """Create a rounded crimson-coral promo pill backdrop (text overlaid cleanly as subtitle or solid icon)."""
    buf = bytearray(width * height * 4)
    _fill_rounded_rect(buf, width, height, 0, 0, width, height, 16, (226, 66, 76, 242))
    # Subtle bright border
    for y in range(height):
        for x in range(width):
            off = (y * width + x) * 4
            if buf[off + 3] == 0:
                continue
            if x < 2 or x >= width - 2 or y < 2 or y >= height - 2:
                buf[off : off + 4] = bytes((255, 232, 218, 255))
    _write_png_rgba(path, width, height, buf)


def _write_synth_wav(path: Path, duration_s: float, sr: int = 48000, mode: str = "bgm") -> None:
    n = int(round(duration_s * sr))
    frames = bytearray(n * 4)
    for i in range(n):
        t = i / sr
        if mode == "chime":
            env = math.exp(-t * 2.4) * min(1.0, t / 0.025)
            s = 0.24 * env * (math.sin(2.0 * math.pi * 523.25 * t) + 0.5 * math.sin(2.0 * math.pi * 659.25 * t))
            l, r = s, s * 0.96
        elif mode == "voice":
            pulse = max(0.0, math.sin(2.0 * math.pi * 2.2 * t))
            env = (pulse ** 0.65) * min(1.0, t / 0.05) * min(1.0, max(0.0, (duration_s - t) / 0.25))
            s = 0.22 * env * (0.65 * math.sin(2.0 * math.pi * 210.0 * t) + 0.35 * math.sin(2.0 * math.pi * 420.0 * t))
            l, r = s, s
        else:
            chord = (
                0.45 * math.sin(2.0 * math.pi * 261.63 * t)
                + 0.32 * math.sin(2.0 * math.pi * 329.63 * t)
                + 0.23 * math.sin(2.0 * math.pi * 392.00 * t)
            )
            beat = 0.78 + 0.22 * math.sin(2.0 * math.pi * 2.0 * t)
            l = 0.20 * beat * chord
            r = 0.20 * beat * (chord * 0.92 + 0.08 * math.sin(2.0 * math.pi * 523.25 * t))
        li = max(-32768, min(32767, int(round(l * 32767.0))))
        ri = max(-32768, min(32767, int(round(r * 32767.0))))
        struct.pack_into("<hh", frames, i * 4, li, ri)

    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(bytes(frames))


def _encode_studio_backdrop_mp4(path: Path, *, width: int, height: int, duration_s: float, color_hex: str) -> None:
    ff = shutil.which("ffmpeg") or "ffmpeg"
    subprocess.run(
        [
            ff,
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"color=c={color_hex}:s={width}x{height}:r=30:d={duration_s}",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "18",
            "-g",
            "30",
            "-pix_fmt",
            "yuv420p",
            str(path),
        ],
        check=True,
    )


def _run_frehm(frehm_bin: str, args: list[str], cwd: Path) -> dict[str, Any]:
    p = subprocess.run([frehm_bin, *args], cwd=str(cwd), capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(
            f"frehm failed (rc={p.returncode}): {args}\nSTDOUT:\n{p.stdout}\nSTDERR:\n{p.stderr}"
        )
    return json.loads(p.stdout)


def generate_product_showcase(output_dir: Path, frehm_bin: str, *, force: bool = False) -> dict[str, Any]:
    if output_dir.exists() and any(output_dir.iterdir()):
        if not force:
            raise RuntimeError(f"Output directory is not empty (pass --force): {output_dir}")
        shutil.rmtree(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    assets_dir = output_dir / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)

    width, height = 1280, 720

    # 1) Original procedural visual & audio assets (100% first-party)
    _make_spec_card_png(assets_dir / "spec_card.png", 580, 330)
    _make_product_hero_png(assets_dir / "product_hero.png", 500, 330)
    _make_promo_badge_png(assets_dir / "promo_badge.png", 220, 60)

    _encode_studio_backdrop_mp4(assets_dir / "bg_intro.mp4", width=width, height=height, duration_s=3.0, color_hex="0x111A2E")
    _encode_studio_backdrop_mp4(assets_dir / "bg_product.mp4", width=width, height=height, duration_s=4.0, color_hex="0x152238")
    _encode_studio_backdrop_mp4(assets_dir / "bg_outro.mp4", width=width, height=height, duration_s=3.0, color_hex="0x0F262E")

    _write_synth_wav(assets_dir / "voice_guide.wav", 10.0, mode="voice")
    _write_synth_wav(assets_dir / "studio_bgm.wav", 10.0, mode="bgm")

    # 2) Build re-editable 10-second (300 frames @ 30fps) project with strictly relative paths
    proj_path = output_dir / "project.json"
    _run_frehm(
        frehm_bin,
        [
            "init",
            str(proj_path),
            "--project-id",
            "frehm-product-showcase-v1",
            "--width",
            str(width),
            "--height",
            str(height),
            "--fps",
            "30/1",
            "--bg",
            "15,22,38",
        ],
        cwd=output_dir,
    )

    setup_cmds: list[dict[str, Any]] = [
        {"op": "add_asset", "id": "bg_intro", "kind": "video", "path": "assets/bg_intro.mp4"},
        {"op": "add_asset", "id": "bg_product", "kind": "video", "path": "assets/bg_product.mp4"},
        {"op": "add_asset", "id": "bg_outro", "kind": "video", "path": "assets/bg_outro.mp4"},
        {"op": "add_asset", "id": "spec_card", "kind": "image", "path": "assets/spec_card.png"},
        {"op": "add_asset", "id": "product_hero", "kind": "image", "path": "assets/product_hero.png"},
        {"op": "add_asset", "id": "promo_badge", "kind": "image", "path": "assets/promo_badge.png"},
        {"op": "add_asset", "id": "voice_guide", "kind": "audio", "path": "assets/voice_guide.wav"},
        {"op": "add_asset", "id": "studio_bgm", "kind": "audio", "path": "assets/studio_bgm.wav"},
        {"op": "add_track", "id": "v_bg", "kind": "video", "z_index": 0},
        {"op": "add_track", "id": "i_cards", "kind": "image", "z_index": 2},
        {"op": "add_track", "id": "t_subtitles", "kind": "subtitle", "z_index": 5},
        {"op": "add_track", "id": "a_voice", "kind": "audio", "z_index": 0},
        {"op": "add_track", "id": "a_bgm", "kind": "audio", "z_index": 0},
        # 3 scenes = 300 frames (10.0s @ 30fps)
        {"op": "add_clip", "track_id": "v_bg", "clip": {"id": "c_intro", "asset_id": "bg_intro", "timeline_start": 0, "duration": 90, "source_in": 0, "source_out": 90}},
        {"op": "add_clip", "track_id": "v_bg", "clip": {"id": "c_product", "asset_id": "bg_product", "timeline_start": 90, "duration": 120, "source_in": 0, "source_out": 120}},
        {"op": "add_clip", "track_id": "v_bg", "clip": {"id": "c_outro", "asset_id": "bg_outro", "timeline_start": 210, "duration": 90, "source_in": 0, "source_out": 90}},
        # Top-right promo badge (x=1012..1232, y=28..88) — clear margin above hero graphic (y>=140)
        {
            "op": "add_image",
            "track_id": "i_cards",
            "clip": {
                "id": "img_badge",
                "asset_id": "promo_badge",
                "timeline_start": 10,
                "duration": 200,
                "x": 1012,
                "y": 28,
                "width": 220,
                "height": 60,
                "opacity": 0.96,
            },
        },
        # Filled product spec card (left panel: x=60..640, y=140..470)
        {
            "op": "add_image",
            "track_id": "i_cards",
            "clip": {
                "id": "img_spec_card",
                "asset_id": "spec_card",
                "timeline_start": 90,
                "duration": 120,
                "x": 60,
                "y": 140,
                "width": 580,
                "height": 330,
                "opacity": 0.96,
            },
        },
        # Product studio hero visual (right panel: x=710..1210, y=140..470)
        {
            "op": "add_image",
            "track_id": "i_cards",
            "clip": {
                "id": "img_hero",
                "asset_id": "product_hero",
                "timeline_start": 0,
                "duration": 210,
                "x": 710,
                "y": 140,
                "width": 500,
                "height": 330,
                "opacity": 1.0,
            },
        },
        # Badge label centered precisely inside promo badge (1012 + 110 = 1122, 28 + 30 = 58)
        {
            "op": "add_subtitle",
            "track_id": "t_subtitles",
            "clip": {
                "id": "sub_badge",
                "text": "NEW 출시",
                "timeline_start": 10,
                "duration": 200,
                "x": 1122,
                "y": 58,
                "anchor": "center",
                "align": "center",
                "font_size": 24,
                "fg_rgb": [255, 255, 255],
                "bg_rgba": [0, 0, 0, 0],
                "stroke_px": 1,
            },
        },
        # Scene 1 intro title (left column, aligned with hero graphic on right)
        {
            "op": "add_subtitle",
            "track_id": "t_subtitles",
            "clip": {
                "id": "sub_intro_title",
                "text": "Frehm 미니 스탠드 프로",
                "timeline_start": 8,
                "duration": 78,
                "x": 76,
                "y": 236,
                "anchor": "top_left",
                "align": "left",
                "font_size": 36,
                "fg_rgb": [255, 255, 255],
                "bg_rgba": [14, 24, 44, 210],
                "stroke_px": 1,
                "fade_in_frames": 6,
                "fade_out_frames": 6,
            },
        },
        {
            "op": "add_subtitle",
            "track_id": "t_subtitles",
            "clip": {
                "id": "sub_intro_sub",
                "text": "개발자 데스크 정밀 알루미늄 스탠드",
                "timeline_start": 14,
                "duration": 72,
                "x": 76,
                "y": 324,
                "anchor": "top_left",
                "align": "left",
                "font_size": 24,
                "fg_rgb": [156, 224, 252],
                "bg_rgba": [0, 0, 0, 0],
                "stroke_px": 1,
                "fade_in_frames": 6,
                "fade_out_frames": 6,
            },
        },
        # Scene 2 product info inside spec card (x=60..640, y=140..470)
        {
            "op": "add_subtitle",
            "track_id": "t_subtitles",
            "clip": {
                "id": "sub_card_header",
                "text": "미니 스탠드 프로 핵심 사양",
                "timeline_start": 90,
                "duration": 120,
                "x": 90,
                "y": 170,
                "anchor": "top_left",
                "align": "left",
                "font_size": 28,
                "fg_rgb": [255, 255, 255],
                "bg_rgba": [0, 0, 0, 0],
                "stroke_px": 1,
            },
        },
        {
            "op": "add_subtitle",
            "track_id": "t_subtitles",
            "clip": {
                "id": "sub_spec_1",
                "text": "각도 0~75도 정밀 힌지 조절",
                "timeline_start": 90,
                "duration": 120,
                "x": 126,
                "y": 272,
                "anchor": "top_left",
                "align": "left",
                "font_size": 24,
                "fg_rgb": [228, 240, 255],
                "bg_rgba": [0, 0, 0, 0],
                "stroke_px": 1,
            },
        },
        {
            "op": "add_subtitle",
            "track_id": "t_subtitles",
            "clip": {
                "id": "sub_spec_2",
                "text": "무게 240g 초경량 CNC 알루미늄",
                "timeline_start": 90,
                "duration": 120,
                "x": 126,
                "y": 332,
                "anchor": "top_left",
                "align": "left",
                "font_size": 24,
                "fg_rgb": [228, 240, 255],
                "bg_rgba": [0, 0, 0, 0],
                "stroke_px": 1,
            },
        },
        {
            "op": "add_subtitle",
            "track_id": "t_subtitles",
            "clip": {
                "id": "sub_spec_3",
                "text": "논슬립 실리콘 패드 기본 장착",
                "timeline_start": 90,
                "duration": 120,
                "x": 126,
                "y": 392,
                "anchor": "top_left",
                "align": "left",
                "font_size": 24,
                "fg_rgb": [255, 224, 132],
                "bg_rgba": [0, 0, 0, 0],
                "stroke_px": 1,
            },
        },
        # Scene 2 editable price banner in bottom safe zone (y=595, >100px below card bottom y=470)
        {
            "op": "add_subtitle",
            "track_id": "t_subtitles",
            "clip": {
                "id": "sub_price",
                "text": "출시가 39,000원 · 오늘 무료배송",
                "timeline_start": 90,
                "duration": 120,
                "x": 640,
                "y": 595,
                "anchor": "center",
                "align": "center",
                "font_size": 34,
                "fg_rgb": [255, 232, 112],
                "bg_rgba": [12, 18, 30, 230],
                "stroke_px": 1,
                "fade_in_frames": 6,
                "fade_out_frames": 6,
            },
        },
        # Scene 3 outro subtitle
        {
            "op": "add_subtitle",
            "track_id": "t_subtitles",
            "clip": {
                "id": "sub_outro",
                "text": "frehm CLI로 내일도 같은 프로젝트에서 가격만 재수정",
                "timeline_start": 216,
                "duration": 78,
                "x": 640,
                "y": 360,
                "anchor": "center",
                "align": "center",
                "font_size": 32,
                "fg_rgb": [255, 255, 255],
                "bg_rgba": [10, 32, 42, 225],
                "stroke_px": 1,
                "fade_in_frames": 8,
                "fade_out_frames": 8,
            },
        },
        # Audio tracks
        {
            "op": "add_audio",
            "track_id": "a_voice",
            "clip": {
                "id": "au_voice",
                "asset_id": "voice_guide",
                "timeline_start": 0,
                "duration": 300,
                "gain_db": -2.0,
                "fade_in_ms": 80.0,
                "fade_out_ms": 200.0,
            },
        },
        {
            "op": "add_audio",
            "track_id": "a_bgm",
            "clip": {
                "id": "au_bgm",
                "asset_id": "studio_bgm",
                "timeline_start": 0,
                "duration": 300,
                "gain_db": -11.0,
                "fade_in_ms": 250.0,
                "fade_out_ms": 500.0,
            },
        },
    ]

    _run_frehm(
        frehm_bin,
        [
            "edit",
            str(proj_path),
            "--expected-revision",
            "0",
            "--commands",
            json.dumps(setup_cmds, ensure_ascii=False),
        ],
        cwd=output_dir,
    )

    val_res = _run_frehm(frehm_bin, ["validate", str(proj_path), "--check-assets"], cwd=output_dir)
    if not val_res.get("ok"):
        raise RuntimeError(f"Showcase project validation failed: {val_res}")

    cache_dir = output_dir / "cache"

    # 3) Render BEFORE version (39,000원) + full & half-scale inspection PNGs at frame 150
    before_mp4 = output_dir / "before_39000.mp4"
    r_before = _run_frehm(
        frehm_bin,
        [
            "render",
            str(proj_path),
            "--output",
            str(before_mp4),
            "--cache-dir",
            str(cache_dir),
            "--preset",
            "veryfast",
            "--crf",
            "18",
            "--chunk-frames",
            "50",
        ],
        cwd=output_dir,
    )
    _run_frehm(
        frehm_bin,
        ["preview", str(proj_path), "--frame", "150", "--scale", "1.0", "--output", str(output_dir / "preview_full_before.png")],
        cwd=output_dir,
    )
    _run_frehm(
        frehm_bin,
        ["preview", str(proj_path), "--frame", "150", "--scale", "0.5", "--output", str(output_dir / "preview_half_before.png")],
        cwd=output_dir,
    )

    # 4) Edit price to 29,000원 via structured JSON edit & render AFTER version with cache reuse
    _run_frehm(
        frehm_bin,
        [
            "edit",
            str(proj_path),
            "--expected-revision",
            "1",
            "--commands",
            json.dumps(
                [{"op": "edit_subtitle", "clip_id": "sub_price", "text": "특가 29,000원 · 오늘 무료배송"}],
                ensure_ascii=False,
            ),
        ],
        cwd=output_dir,
    )
    after_mp4 = output_dir / "after_29000.mp4"
    r_after = _run_frehm(
        frehm_bin,
        [
            "render",
            str(proj_path),
            "--output",
            str(after_mp4),
            "--cache-dir",
            str(cache_dir),
            "--preset",
            "veryfast",
            "--crf",
            "18",
            "--chunk-frames",
            "50",
        ],
        cwd=output_dir,
    )
    _run_frehm(
        frehm_bin,
        ["preview", str(proj_path), "--frame", "150", "--scale", "1.0", "--output", str(output_dir / "preview_full_after.png")],
        cwd=output_dir,
    )
    _run_frehm(
        frehm_bin,
        ["preview", str(proj_path), "--frame", "150", "--scale", "0.5", "--output", str(output_dir / "preview_half_after.png")],
        cwd=output_dir,
    )

    # Undo once so project.json starts back at the 39,000원 state for first-time re-editing.
    # Note: `frehm undo` increments the revision counter (0 -> 1 -> 2 -> 3), so callers should
    # always read the current `rev` via `frehm query` rather than assuming a fixed number.
    _run_frehm(frehm_bin, ["undo", str(proj_path)], cwd=output_dir)
    q_final = _run_frehm(frehm_bin, ["query", str(proj_path), "--summary-only", "--compact-json"], cwd=output_dir)

    return {
        "ok": True,
        "output_dir": str(output_dir),
        "project_path": str(proj_path),
        "project_revision": q_final.get("rev"),
        "duration_frames": 300,
        "duration_s": 10.0,
        "before_mp4": str(before_mp4),
        "before_sha256": _sha256_file(before_mp4),
        "before_chunks_rendered": r_before.get("chunks_rendered"),
        "after_mp4": str(after_mp4),
        "after_sha256": _sha256_file(after_mp4),
        "after_chunks_reused": r_after.get("chunks_reused"),
        "after_chunks_rendered": r_after.get("chunks_rendered"),
        "preview_full_before": str(output_dir / "preview_full_before.png"),
        "preview_half_before": str(output_dir / "preview_half_before.png"),
        "preview_full_after": str(output_dir / "preview_full_after.png"),
        "preview_half_after": str(output_dir / "preview_half_after.png"),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Build the Frehm Public Beta 10s product showcase example")
    ap.add_argument("--output-dir", type=Path, required=True)
    ap.add_argument("--frehm-bin", default=shutil.which("frehm") or "frehm")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    res = generate_product_showcase(args.output_dir.resolve(), args.frehm_bin, force=args.force)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

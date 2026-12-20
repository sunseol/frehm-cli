"""Procedural self-contained Korean demo generator for Frehm (zero external downloads)."""

from __future__ import annotations

import math
from fractions import Fraction
from pathlib import Path
from typing import Any, Iterator

import numpy as np

from frehm.commands import apply_commands, save_project
from frehm.core.text import render_text_rgba
from frehm.engine import FrehmEngine, RenderOptions
from frehm.errors import FrehmError
from frehm.media_io import FFmpegMediaIO, PngImageIO, WavAudioIO, check_safe_output_path
from frehm.model import create_empty_project


def _make_badge_rgba(w: int = 240, h: int = 68) -> np.ndarray:
    """Create a crisp translucent coral-red rounded badge with inner stroke and Korean/English text."""
    rgba = np.zeros((h, w, 4), dtype=np.uint8)
    yy, xx = np.mgrid[0:h, 0:w]
    r = 16
    # Rounded rectangle signed mask
    cx = np.clip(xx, r, w - 1 - r)
    cy = np.clip(yy, r, h - 1 - r)
    dist2 = (xx - cx) ** 2 + (yy - cy) ** 2
    inside = dist2 <= r * r
    border = inside & (dist2 >= (r - 2) ** 2)

    # Smooth coral-to-amber horizontal gradient
    grad = np.linspace(0.0, 1.0, w, dtype=np.float32)[None, :]
    rgba[:, :, 0] = np.clip(228 + 18 * grad, 0, 255).astype(np.uint8)
    rgba[:, :, 1] = np.clip(64 + 42 * grad, 0, 255).astype(np.uint8)
    rgba[:, :, 2] = np.clip(72 - 12 * grad, 0, 255).astype(np.uint8)
    rgba[:, :, 3] = np.where(inside, 232, 0).astype(np.uint8)
    rgba[border, :3] = (255, 235, 220)
    rgba[border, 3] = 255

    txt = render_text_rgba(
        "NEW 출시",
        font_size=22,
        fg_rgb=(255, 255, 255),
        bg_rgba=None,
        stroke_px=1,
        stroke_rgb=(120, 20, 25),
    )
    th, tw = txt.shape[:2]
    ox = max(0, (w - tw) // 2)
    oy = max(0, (h - th) // 2)
    mask = txt[:, :, 3] > 0
    sub_h = min(th, h - oy)
    sub_w = min(tw, w - ox)
    m = mask[:sub_h, :sub_w]
    rgba[oy : oy + sub_h, ox : ox + sub_w][m] = txt[:sub_h, :sub_w][m]
    return rgba


def _make_glass_panel_rgba(w: int = 560, h: int = 190) -> np.ndarray:
    """Create a sleek translucent dark glass card with bright cyan accent header bar."""
    rgba = np.zeros((h, w, 4), dtype=np.uint8)
    yy, xx = np.mgrid[0:h, 0:w]
    r = 14
    cx = np.clip(xx, r, w - 1 - r)
    cy = np.clip(yy, r, h - 1 - r)
    inside = ((xx - cx) ** 2 + (yy - cy) ** 2) <= r * r
    rgba[:, :, 0] = 18
    rgba[:, :, 1] = 26
    rgba[:, :, 2] = 44
    rgba[:, :, 3] = np.where(inside, 185, 0).astype(np.uint8)
    # Cyan top accent bar
    top_bar = inside & (yy < 8)
    rgba[top_bar, 0] = 56
    rgba[top_bar, 1] = 210
    rgba[top_bar, 2] = 245
    rgba[top_bar, 3] = 240
    # Crisp light border
    border = inside & ((xx < 2) | (xx >= w - 2) | (yy >= h - 2))
    rgba[border, :3] = (110, 155, 200)
    rgba[border, 3] = 210
    return rgba


def _generate_intro_frames(w: int, h: int, n_frames: int) -> Iterator[np.ndarray]:
    """Deep studio navy-indigo animated diagonal wave with moving light sweep."""
    xs = np.linspace(0.0, 1.0, w, dtype=np.float32)[None, :]
    ys = np.linspace(0.0, 1.0, h, dtype=np.float32)[:, None]
    for i in range(n_frames):
        phase = i / float(max(1, n_frames))
        wave = 0.5 + 0.5 * np.sin((xs * 3.5 + ys * 2.0 - phase * 2.0) * math.pi)
        sweep_x = -0.2 + 1.4 * phase
        beam = np.exp(-((xs - sweep_x) ** 2) / 0.018) * 0.45
        r = np.clip(18.0 + 38.0 * wave + 90.0 * beam, 0, 255).astype(np.uint8)
        g = np.clip(28.0 + 52.0 * (1.0 - ys) + 120.0 * beam, 0, 255).astype(np.uint8)
        b = np.clip(64.0 + 95.0 * wave + 145.0 * beam, 0, 255).astype(np.uint8)
        frame = np.stack([r, g, b], axis=2)
        # Subtle animated progress bar at bottom
        bar_w = max(8, int(w * (i + 1) / float(n_frames)))
        frame[h - 14 : h - 8, 0:bar_w] = (72, 214, 248)
        yield frame


def _generate_product_frames(w: int, h: int, n_frames: int) -> Iterator[np.ndarray]:
    """Warm slate studio showcase clip with animated geometric color cards & orbital motion."""
    xs = np.linspace(-1.0, 1.0, w, dtype=np.float32)[None, :]
    ys = np.linspace(-1.0, 1.0, h, dtype=np.float32)[:, None]
    rad = np.sqrt(xs * xs + ys * ys)
    bg_r = np.clip(32.0 + 36.0 * np.exp(-rad * 1.4), 0, 255).astype(np.uint8)
    bg_g = np.clip(38.0 + 44.0 * np.exp(-rad * 1.4), 0, 255).astype(np.uint8)
    bg_b = np.clip(54.0 + 58.0 * np.exp(-rad * 1.4), 0, 255).astype(np.uint8)
    base = np.stack([bg_r, bg_g, bg_b], axis=2)

    for i in range(n_frames):
        frame = base.copy()
        t = i / float(max(1, n_frames))
        # Three animated showcase pillars on right half representing timeline tracks
        colors = [(240, 96, 84), (66, 198, 232), (108, 224, 148)]
        for k, col in enumerate(colors):
            bx0 = int(w * (0.56 + 0.12 * k))
            bx1 = min(w - 24, bx0 + int(w * 0.09))
            bh = int(h * (0.20 + 0.14 * math.sin(t * 2.0 * math.pi + k * 1.3) + 0.14))
            by1 = int(h * 0.68)
            by0 = max(40, by1 - bh)
            frame[by0:by1, bx0:bx1] = col
            frame[by0 : by0 + 5, bx0:bx1] = (255, 255, 255)
        # Animated timeline playhead line across the lower track zone
        px = int(w * 0.54 + (w * 0.40) * t)
        frame[int(h * 0.25) : int(h * 0.70), max(0, px - 2) : min(w, px + 2)] = (255, 220, 80)
        yield frame


def _generate_outro_frames(w: int, h: int, n_frames: int) -> Iterator[np.ndarray]:
    """Emerald-teal dynamic radial gradient clip (audio-less source)."""
    xs = np.linspace(0.0, 1.0, w, dtype=np.float32)[None, :]
    ys = np.linspace(0.0, 1.0, h, dtype=np.float32)[:, None]
    for i in range(n_frames):
        t = i / float(max(1, n_frames))
        cx = 0.5 + 0.12 * math.cos(t * 2.0 * math.pi)
        cy = 0.45 + 0.08 * math.sin(t * 2.0 * math.pi)
        glow = np.exp(-(((xs - cx) ** 2 + (ys - cy) ** 2) / 0.18))
        r = np.clip(14.0 + 36.0 * glow, 0, 255).astype(np.uint8)
        g = np.clip(52.0 + 115.0 * glow + 24.0 * (1.0 - ys), 0, 255).astype(np.uint8)
        b = np.clip(64.0 + 96.0 * glow + 32.0 * xs, 0, 255).astype(np.uint8)
        frame = np.stack([r, g, b], axis=2)
        # Clean symmetric horizon accent line
        ly = int(h * 0.72)
        half_span = int(w * 0.35 * (0.3 + 0.7 * min(1.0, t * 1.6)))
        frame[ly : ly + 4, w // 2 - half_span : w // 2 + half_span] = (140, 250, 210)
        yield frame


def _synth_intro_chime_wav(path: Path, duration_s: float, sr: int = 48000) -> None:
    n = int(round(duration_s * sr))
    t = np.arange(n, dtype=np.float64) / sr
    env = np.exp(-t * 2.2) * np.minimum(1.0, t / 0.03)
    sig = 0.22 * env * (np.sin(2.0 * math.pi * 523.25 * t) + 0.5 * np.sin(2.0 * math.pi * 659.25 * t))
    stereo = np.stack([sig, sig * 0.95], axis=1)
    WavAudioIO.write_stereo_i16(path, np.clip(np.rint(stereo * 32767.0), -32768, 32767).astype(np.int16), sample_rate=sr)


def _synth_voice_narration_wav(path: Path, duration_s: float, sr: int = 48000) -> None:
    """Synthesize clear speech-cadence harmonic vocal phrases with natural pauses."""
    n = int(round(duration_s * sr))
    t = np.arange(n, dtype=np.float64) / sr
    out = np.zeros(n, dtype=np.float64)
    # 3 spoken phrase windows matching intro, product, and outro subtitles
    phrases = [(0.35, 2.35, 210.0), (2.95, 5.55, 235.0), (6.05, 7.85, 200.0)]
    for p_start, p_end, f0 in phrases:
        s0 = max(0, int(p_start * sr))
        s1 = min(n, int(p_end * sr))
        if s1 <= s0:
            continue
        lt = t[s0:s1] - p_start
        # Syllable cadence ~4.2 Hz with gentle pitch contour
        syllable_env = np.maximum(0.0, np.sin(2.0 * math.pi * 4.2 * lt)) ** 0.65
        phrase_fade = np.minimum(1.0, lt / 0.08) * np.minimum(1.0, (p_end - p_start - lt) / 0.12)
        pitch = f0 * (1.0 + 0.08 * np.sin(2.0 * math.pi * 1.1 * lt))
        phase = 2.0 * math.pi * np.cumsum(pitch) / sr
        formant = (
            0.55 * np.sin(phase)
            + 0.30 * np.sin(2.0 * phase)
            + 0.15 * np.sin(3.0 * phase)
        )
        out[s0:s1] += 0.34 * syllable_env * phrase_fade * formant

    stereo = np.stack([out, out * 0.98], axis=1)
    WavAudioIO.write_stereo_i16(path, np.clip(np.rint(stereo * 32767.0), -32768, 32767).astype(np.int16), sample_rate=sr)


def _synth_bgm_wav(path: Path, duration_s: float, sr: int = 48000) -> None:
    """Synthesize warm stereo chord progression pad (C -> G -> Am -> F)."""
    n = int(round(duration_s * sr))
    t = np.arange(n, dtype=np.float64) / sr
    chords = [
        (261.63, 329.63, 392.00),  # C major
        (196.00, 246.94, 293.66),  # G major
        (220.00, 261.63, 329.63),  # A minor
        (174.61, 220.00, 261.63),  # F major
    ]
    left = np.zeros(n, dtype=np.float64)
    right = np.zeros(n, dtype=np.float64)
    seg_dur = duration_s / float(len(chords))
    for idx, freqs in enumerate(chords):
        s0 = int(idx * seg_dur * sr)
        s1 = n if idx == len(chords) - 1 else int((idx + 1) * seg_dur * sr)
        lt = t[s0:s1] - idx * seg_dur
        env = np.minimum(1.0, lt / 0.06) * np.minimum(1.0, (seg_dur - lt) / 0.08)
        pulse = 0.85 + 0.15 * np.sin(2.0 * math.pi * 2.0 * lt)
        pad_l = sum(np.sin(2.0 * math.pi * f * lt) for f in freqs) / 3.0
        pad_r = sum(np.sin(2.0 * math.pi * (f * 1.002) * lt + 0.3) for f in freqs) / 3.0
        bass = 0.4 * np.sin(2.0 * math.pi * (freqs[0] * 0.5) * lt)
        left[s0:s1] = 0.28 * env * pulse * (pad_l + bass)
        right[s0:s1] = 0.28 * env * pulse * (pad_r + bass)
    stereo = np.stack([left, right], axis=1)
    WavAudioIO.write_stereo_i16(path, np.clip(np.rint(stereo * 32767.0), -32768, 32767).astype(np.int16), sample_rate=sr)


def create_korean_demo(
    output_dir: str | Path,
    *,
    width: int = 1280,
    height: int = 720,
    fps_num: int = 30,
    fps_den: int = 1,
    fast: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """Generate procedural local media, re-editable project.json (rev 0), previews, and final Korean demo MP4."""
    from frehm.errors import FrehmError

    raw_root = check_safe_output_path(output_dir, allow_existing_dir=True)
    if raw_root.exists() and not raw_root.is_dir():
        raise FrehmError("FREHM_E_OVERWRITE_PROTECTED", f"Demo output_dir exists and is not a directory: {raw_root}", path=str(raw_root))
    if raw_root.exists() and any(raw_root.iterdir()) and not force:
        raise FrehmError(
            "FREHM_E_OVERWRITE_PROTECTED",
            f"Demo output directory is not empty (pass --force to overwrite): {raw_root.resolve()}",
            path=str(raw_root.resolve()),
        )

    root = raw_root.resolve()
    media_dir = root / "media"
    for candidate in (
        media_dir,
        root / ".frehm_cache",
        root / "project.json",
        root / "demo_korean.mp4",
        root / "preview_frame.png",
        root / "preview_mid.png",
        root / "preview_outro.png",
        media_dir / "clip_intro.mp4",
        media_dir / "clip_product.mp4",
        media_dir / "clip_outro.mp4",
        media_dir / "badge.png",
        media_dir / "accent_frame.png",
        media_dir / "voice_narration.wav",
        media_dir / "bgm_loop.wav",
    ):
        if candidate.is_symlink():
            raise FrehmError(
                "FREHM_E_OVERWRITE_PROTECTED",
                f"Refusing to overwrite symlinked demo target: {candidate}",
                path=str(candidate),
            )
    media_dir.mkdir(parents=True, exist_ok=True)
    cache_dir = root / ".frehm_cache"

    if fast:
        width, height = 640, 360

    fps = Fraction(fps_num, fps_den)
    io = FFmpegMediaIO()

    # 1. Synthesize 3 distinct source clips (2 with audio, 1 audio-less)
    intro_wav = media_dir / ".tmp_intro_chime.wav"
    _synth_intro_chime_wav(intro_wav, 3.0)
    clip_intro = media_dir / "clip_intro.mp4"
    io.encode_video_stream(
        output_path=clip_intro,
        width=width,
        height=height,
        fps=fps,
        frame_iter=_generate_intro_frames(width, height, 90),
        preset="veryfast",
        crf=18,
        gop_size=30,
        audio_wav_path=intro_wav,
    )
    intro_wav.unlink(missing_ok=True)

    clip_product = media_dir / "clip_product.mp4"
    io.encode_video_stream(
        output_path=clip_product,
        width=width,
        height=height,
        fps=fps,
        frame_iter=_generate_product_frames(width, height, 105),
        preset="veryfast",
        crf=18,
        gop_size=30,
        audio_wav_path=None,
    )

    clip_outro = media_dir / "clip_outro.mp4"
    io.encode_video_stream(
        output_path=clip_outro,
        width=width,
        height=height,
        fps=fps,
        frame_iter=_generate_outro_frames(width, height, 75),
        preset="veryfast",
        crf=18,
        gop_size=30,
        audio_wav_path=None,
    )

    # 2. Synthesize 2 translucent RGBA overlay PNGs
    badge_path = media_dir / "badge.png"
    panel_path = media_dir / "accent_frame.png"
    PngImageIO.write_rgba(badge_path, _make_badge_rgba())
    PngImageIO.write_rgba(panel_path, _make_glass_panel_rgba())

    # 3. Synthesize 2 distinct 48kHz stereo WAV audio tracks (voice cadence + BGM)
    voice_path = media_dir / "voice_narration.wav"
    bgm_path = media_dir / "bgm_loop.wav"
    _synth_voice_narration_wav(voice_path, 8.5)
    _synth_bgm_wav(bgm_path, 8.5)

    # 4. Build re-editable project.json (starting cleanly at revision=0)
    sx = width / 1280.0
    sy = height / 720.0
    proj = create_empty_project(
        "demo-korean-frehm",
        width=width,
        height=height,
        fps_num=fps_num,
        fps_den=fps_den,
        bg_rgb=(12, 16, 26),
        base_dir=root,
    )

    cmds = [
        {"op": "add_asset", "id": "clip_intro", "kind": "video", "path": "./media/clip_intro.mp4"},
        {"op": "add_asset", "id": "clip_product", "kind": "video", "path": "./media/clip_product.mp4"},
        {"op": "add_asset", "id": "clip_outro", "kind": "video", "path": "./media/clip_outro.mp4"},
        {"op": "add_asset", "id": "badge", "kind": "image", "path": "./media/badge.png"},
        {"op": "add_asset", "id": "panel", "kind": "image", "path": "./media/accent_frame.png"},
        {"op": "add_asset", "id": "voice", "kind": "audio", "path": "./media/voice_narration.wav"},
        {"op": "add_asset", "id": "bgm", "kind": "audio", "path": "./media/bgm_loop.wav"},
        {"op": "add_track", "id": "v_main", "kind": "video", "z_index": 0},
        {"op": "add_track", "id": "i_overlays", "kind": "image", "z_index": 2},
        {"op": "add_track", "id": "t_subtitles", "kind": "subtitle", "z_index": 5},
        {"op": "add_track", "id": "a_voice", "kind": "audio", "z_index": 0},
        {"op": "add_track", "id": "a_bgm", "kind": "audio", "z_index": 0},
        # 3 video clips with crossfade transitions
        {
            "op": "add_clip",
            "track_id": "v_main",
            "clip": {
                "id": "vc_intro",
                "asset_id": "clip_intro",
                "timeline_start": 0,
                "duration": 90,
                "source_in": 0,
                "source_out": 90,
                "fade_in_frames": 8,
                "audio_gain_db": -6.0,
            },
        },
        {
            "op": "add_clip",
            "track_id": "v_main",
            "clip": {
                "id": "vc_product",
                "asset_id": "clip_product",
                "timeline_start": 80,
                "duration": 105,
                "source_in": 0,
                "source_out": 105,
                "transition_in": {"type": "crossfade", "duration_frames": 10},
            },
        },
        {
            "op": "add_clip",
            "track_id": "v_main",
            "clip": {
                "id": "vc_outro",
                "asset_id": "clip_outro",
                "timeline_start": 175,
                "duration": 75,
                "source_in": 0,
                "source_out": 75,
                "transition_in": {"type": "crossfade", "duration_frames": 10},
                "fade_out_frames": 10,
            },
        },
        # Translucent glass panel + keyframe-animated badge
        {
            "op": "add_image",
            "track_id": "i_overlays",
            "clip": {
                "id": "img_panel",
                "asset_id": "panel",
                "timeline_start": 82,
                "duration": 98,
                "x": int(60 * sx),
                "y": int(190 * sy),
                "width": int(560 * sx),
                "height": int(190 * sy),
                "fade_in_frames": 8,
                "fade_out_frames": 8,
            },
        },
        {
            "op": "add_image",
            "track_id": "i_overlays",
            "clip": {
                "id": "img_badge",
                "asset_id": "badge",
                "timeline_start": 82,
                "duration": 98,
                "x": int(980 * sx),
                "y": int(42 * sy),
                "width": int(240 * sx),
                "height": int(68 * sy),
                "keyframes": [
                    {"time_offset_frames": 0, "x": float(int(1040 * sx)), "opacity": 0.0},
                    {"time_offset_frames": 14, "x": float(int(980 * sx)), "opacity": 1.0},
                    {"time_offset_frames": 84, "x": float(int(980 * sx)), "opacity": 1.0},
                    {"time_offset_frames": 97, "x": float(int(1030 * sx)), "opacity": 0.0},
                ],
            },
        },
        # Crisp Korean + English subtitles
        {
            "op": "add_subtitle",
            "track_id": "t_subtitles",
            "clip": {
                "id": "sub_title",
                "text": "Frehm 독자 영상 편집 엔진\nAI Agent Local Video Engine",
                "timeline_start": 8,
                "duration": 76,
                "x": width // 2,
                "y": height // 2,
                "anchor": "center",
                "align": "center",
                "font_size": max(16, int(40 * sy)),
                "max_width": int(1040 * sx),
                "fg_rgb": [255, 255, 255],
                "bg_rgba": [10, 16, 30, 190],
                "stroke_px": 2 if sy >= 0.8 else 1,
                "fade_in_frames": 8,
                "fade_out_frames": 8,
            },
        },
        {
            "op": "add_subtitle",
            "track_id": "t_subtitles",
            "clip": {
                "id": "sub_feature",
                "text": "순수 엔진 합성 · 한글 자막\n멀티트랙 오디오 동시 믹싱",
                "timeline_start": 86,
                "duration": 90,
                "x": int(90 * sx),
                "y": int(222 * sy),
                "align": "left",
                "font_size": max(14, int(30 * sy)),
                "max_width": int(510 * sx),
                "fg_rgb": [240, 248, 255],
                "bg_rgba": None,
                "stroke_px": 1,
                "fade_in_frames": 6,
                "fade_out_frames": 6,
            },
        },
        {
            "op": "add_subtitle",
            "track_id": "t_subtitles",
            "clip": {
                "id": "sub_price",
                "text": "출시가 39,000원 · 로컬 100% 처리",
                "timeline_start": 86,
                "duration": 90,
                "x": width // 2,
                "y": int(608 * sy),
                "anchor": "center",
                "align": "center",
                "font_size": max(14, int(30 * sy)),
                "fg_rgb": [255, 232, 120],
                "bg_rgba": [14, 18, 28, 215],
                "stroke_px": 1,
                "fade_in_frames": 6,
                "fade_out_frames": 6,
            },
        },
        {
            "op": "add_subtitle",
            "track_id": "t_subtitles",
            "clip": {
                "id": "sub_outro",
                "text": "frehm CLI로 언제든 재편집 가능합니다",
                "timeline_start": 182,
                "duration": 62,
                "x": width // 2,
                "y": int(320 * sy),
                "anchor": "center",
                "align": "center",
                "font_size": max(16, int(34 * sy)),
                "fg_rgb": [255, 255, 255],
                "bg_rgba": [10, 36, 36, 200],
                "stroke_px": 1,
                "fade_in_frames": 8,
                "fade_out_frames": 8,
            },
        },
        # Voice narration + BGM stereo mixing
        {
            "op": "add_audio",
            "track_id": "a_voice",
            "clip": {
                "id": "au_voice",
                "asset_id": "voice",
                "timeline_start": 0,
                "duration": 250,
                "gain_db": 0.0,
                "fade_in_ms": 60.0,
                "fade_out_ms": 180.0,
            },
        },
        {
            "op": "add_audio",
            "track_id": "a_bgm",
            "clip": {
                "id": "au_bgm",
                "asset_id": "bgm",
                "timeline_start": 0,
                "duration": 250,
                "gain_db": -10.5,
                "fade_in_ms": 220.0,
                "fade_out_ms": 480.0,
            },
        },
    ]

    apply_commands(proj, cmds, expected_revision=0, record_history=False)
    # Reset initial demo project revision to 0 so first-user quickstart commands start cleanly at rev 0
    proj.revision = 0
    project_file = save_project(proj, root / "project.json")

    engine = FrehmEngine(media_io=io)
    preview_png = root / "preview_frame.png"
    preview_mp4 = root / "preview_half.mp4"
    final_mp4 = root / "demo_final.mp4"

    prev_png_res = engine.render_preview(proj, preview_png, frame_index=115, scale=1.0)
    prev_mp4_res = engine.render_preview(proj, preview_mp4, start_frame=0, end_frame=120, scale=0.5)
    final_res = engine.render(
        proj,
        final_mp4,
        cache_dir=cache_dir,
        chunk_frames=50,
        options=RenderOptions(preset="veryfast" if fast else "medium", crf=18, chunk_frames=50),
    )

    return {
        "ok": True,
        "output_dir": str(root),
        "project_path": str(project_file),
        "demo_mp4": str(final_mp4),
        "preview_png": str(preview_png),
        "preview_mp4": str(preview_mp4),
        "cache_dir": str(cache_dir),
        "render": final_res.to_dict(),
        "preview_png_info": prev_png_res,
        "preview_mp4_info": prev_mp4_res,
    }

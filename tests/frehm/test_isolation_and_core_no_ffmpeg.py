"""Architectural isolation tests (no veb imports, no FFmpeg edit filters) and FFmpeg-free raw frame/PCM core tests."""

from __future__ import annotations

import ast
import math
from fractions import Fraction
from pathlib import Path

import frehm
import numpy as np

FREHM_SRC = Path(frehm.__file__).resolve().parent


class TestFrehmArchitecturalIsolation:
    def test_src_frehm_never_imports_veb(self) -> None:
        py_files = sorted(FREHM_SRC.rglob("*.py"))
        assert len(py_files) >= 8, f"Expected frehm core modules under {FREHM_SRC}"
        violations: list[str] = []
        for f in py_files:
            tree = ast.parse(f.read_text(encoding="utf-8"), filename=str(f))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name == "veb" or alias.name.startswith("veb."):
                            violations.append(f"{f.relative_to(FREHM_SRC)}: import {alias.name}")
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    if mod == "veb" or mod.startswith("veb."):
                        violations.append(f"{f.relative_to(FREHM_SRC)}: from {mod} import ...")
        assert not violations, f"frehm package must never depend on veb: {violations}"

    def test_src_frehm_forbids_ffmpeg_editing_filters(self) -> None:
        py_files = sorted(FREHM_SRC.rglob("*.py"))
        assert len(py_files) >= 8, f"Expected frehm core modules under {FREHM_SRC}"
        forbidden_tokens = ("-filter_complex", '"-vf"', "'-vf'", '"-af"', "'-af'")
        violations: list[str] = []
        for f in py_files:
            text = f.read_text(encoding="utf-8")
            for tok in forbidden_tokens:
                if tok in text:
                    violations.append(f"{f.relative_to(FREHM_SRC)} contains {tok}")
        assert not violations, f"FFmpeg editing filters are forbidden in frehm package: {violations}"


class TestFrehmPureCoreWithoutFFmpeg:
    def test_rational_timebase_cfr_and_vfr_pts_selection(self) -> None:
        from frehm.timebase import RationalTime, select_vfr_source_frame

        rt = RationalTime(Fraction(30, 1))
        assert rt.frame_to_seconds(15) == Fraction(1, 2)
        assert rt.frame_to_audio_sample(15, 48000) == 24000

        # Non-uniform VFR source PTS in 1/1000 ticks: [0, 20, 70, 103, 170]
        vfr_pts = [0, 20, 70, 103, 170]
        assert select_vfr_source_frame(vfr_pts, Fraction(1, 1000), Fraction(0, 1)) == 0
        assert select_vfr_source_frame(vfr_pts, Fraction(1, 1000), Fraction(25, 1000)) == 1
        assert select_vfr_source_frame(vfr_pts, Fraction(1, 1000), Fraction(70, 1000)) == 2
        assert select_vfr_source_frame(vfr_pts, Fraction(1, 1000), Fraction(150, 1000)) == 3
        assert select_vfr_source_frame(vfr_pts, Fraction(1, 1000), Fraction(250, 1000)) == 4

    def test_spatial_rotate_crop_resize_and_vertical_cover(self) -> None:
        from frehm.core.spatial import apply_spatial_transform

        # Asymmetric 400x200 landscape frame: top-left Red, bottom-right Blue
        src = np.zeros((200, 400, 3), dtype=np.uint8)
        src[:100, :200] = (220, 30, 30)
        src[100:, 200:] = (30, 60, 230)

        # 90 deg clockwise rotation -> shape (400, 200, 3); top-left Red moves to top-right
        rot = apply_spatial_transform(src, rotation_deg=90, target_w=200, target_h=400, resize_mode="exact")
        assert rot.shape == (400, 200, 3)
        assert int(rot[50, 150, 0]) > 200 and int(rot[50, 150, 2]) < 50

        # Crop center + resize to 90x160 vertical
        out = apply_spatial_transform(
            src,
            rotation_deg=0,
            crop=(100, 0, 200, 200),
            target_w=90,
            target_h=160,
            resize_mode="cover",
        )
        assert out.shape == (160, 90, 3)

    def test_compositor_zorder_alpha_anchor_keyframes_and_fade(self) -> None:
        from frehm.core.compositor import blend_rgba_onto_rgb, evaluate_keyframes, resolve_anchor

        bg = np.full((120, 160, 3), (20, 30, 40), dtype=np.uint8)
        red = np.full((40, 40, 4), (220, 40, 40, 255), dtype=np.uint8)
        green = np.full((40, 40, 4), (40, 220, 60, 128), dtype=np.uint8)

        x0, y0 = resolve_anchor("center", 80, 60, 40, 40)
        assert (x0, y0) == (60, 40)

        blend_rgba_onto_rgb(bg, red, 40, 40)
        blend_rgba_onto_rgb(bg, green, 60, 40)
        # Overlap pixel (x=70, y=50): Porter-Duff green(a=128) over red(220,40,40)
        exp_r = (40 * 128 + 220 * 127 + 127) // 255
        exp_g = (220 * 128 + 40 * 127 + 127) // 255
        assert abs(int(bg[50, 70, 0]) - exp_r) <= 1
        assert abs(int(bg[50, 70, 1]) - exp_g) <= 1

        kfs = [
            {"time_offset_frames": 0, "x": 10.0, "y": 20.0, "opacity": 0.0},
            {"time_offset_frames": 10, "x": 110.0, "y": 40.0, "opacity": 1.0},
        ]
        mid = evaluate_keyframes(kfs, 5, defaults={"x": 0.0, "y": 0.0, "opacity": 1.0})
        assert abs(mid["x"] - 60.0) < 1e-6 and abs(mid["y"] - 30.0) < 1e-6 and abs(mid["opacity"] - 0.5) < 1e-6

    def test_hangul_and_english_text_wrap_align_and_box(self) -> None:
        from frehm.core.text import render_text_rgba

        rgba = render_text_rgba(
            "안녕하세요 Frehm 엔진 테스트 문장입니다",
            font_size=24,
            max_width=220,
            align="center",
            fg_rgb=(255, 255, 255),
            bg_rgba=(0, 0, 0, 180),
            stroke_px=1,
            stroke_rgb=(10, 10, 10),
        )
        assert rgba.ndim == 3 and rgba.shape[2] == 4
        assert rgba.shape[1] <= 240  # wrapped cleanly
        assert rgba.shape[0] >= 48   # wrapped into >= 2 lines
        # Has bright white foreground pixels AND dark translucent backdrop pixels
        assert int((rgba[:, :, 0] > 240).sum()) > 100
        assert int((rgba[:, :, 3] == 180).sum()) > 100

        # Hangul legibility regression: individual syllables must NOT render as solid blocks (>75% filled) or blank (<12%)
        for ch in ("한", "글", "출", "시"):
            single = render_text_rgba(ch, font_size=32, fg_rgb=(255, 255, 255), bg_rgba=None, stroke_px=0)
            fill_ratio = float((single[:, :, 3] > 0).mean())
            assert 0.12 <= fill_ratio <= 0.72, f"Hangul glyph {ch!r} has abnormal fill_ratio={fill_ratio:.3f}"

    def test_audio_mixer_gain_fade_sync_and_anticlipping_without_ffmpeg(self) -> None:
        from frehm.core.audio import AudioMixItem, mix_audio_tracks

        sr = 48000
        dur_samples = sr  # 1.0s
        t = np.arange(dur_samples, dtype=np.float64) / sr
        # Voice 1000Hz on L, BGM 250Hz on R
        voice = np.zeros((dur_samples, 2), dtype=np.float64)
        voice[:, 0] = 0.35 * np.sin(2.0 * math.pi * 1000.0 * t)
        bgm = np.zeros((dur_samples, 2), dtype=np.float64)
        bgm[:, 1] = 0.40 * np.sin(2.0 * math.pi * 250.0 * t)

        mixed_i16 = mix_audio_tracks(
            total_samples=dur_samples,
            sample_rate=sr,
            items=[
                AudioMixItem(pcm=voice, start_sample=0, gain_db=0.0, fade_in_ms=0.0, fade_out_ms=0.0),
                AudioMixItem(pcm=bgm, start_sample=0, gain_db=-6.0, fade_in_ms=0.0, fade_out_ms=0.0),
            ],
            anti_clip=True,
        )
        assert mixed_i16.shape == (dur_samples, 2) and mixed_i16.dtype == np.int16
        l_rms = float(np.sqrt(np.mean((mixed_i16[:, 0].astype(np.float64) / 32767.0) ** 2)))
        r_rms = float(np.sqrt(np.mean((mixed_i16[:, 1].astype(np.float64) / 32767.0) ** 2)))
        assert abs(20 * math.log10(l_rms) - 20 * math.log10(0.35 / math.sqrt(2.0))) < 0.05
        assert abs(20 * math.log10(r_rms) - (20 * math.log10(0.40 / math.sqrt(2.0)) - 6.0)) < 0.05

        # Overdriven +18dB signal MUST NOT hard-clip/wrap when anti_clip=True
        hot = mix_audio_tracks(
            total_samples=dur_samples,
            sample_rate=sr,
            items=[AudioMixItem(pcm=voice, start_sample=0, gain_db=18.0)],
            anti_clip=True,
        )
        assert int(np.max(np.abs(hot))) < 32767

    def test_raw_engine_render_end_to_end_without_ffmpeg(self) -> None:
        from frehm.engine import FrehmEngine
        from frehm.media_io import InMemoryAudioSource, InMemoryFrameSource, InMemoryMediaIO, RawCaptureSink
        from frehm.model import create_empty_project
        from frehm.commands import apply_commands

        proj = create_empty_project("raw-test", width=160, height=120, fps_num=30, fps_den=1, bg_rgb=(10, 20, 30))
        src_frames = [np.full((120, 160, 3), (40 + i * 5, 80, 120), dtype=np.uint8) for i in range(15)]
        src_audio = np.full((24000, 2), 0.2, dtype=np.float64)

        io = InMemoryMediaIO(
            videos={"mem://v1": InMemoryFrameSource(src_frames, fps=Fraction(30, 1))},
            audios={"mem://a1": InMemoryAudioSource(src_audio, sample_rate=48000)},
        )
        apply_commands(
            proj,
            [
                {"op": "add_asset", "id": "v1", "kind": "video", "path": "mem://v1"},
                {"op": "add_asset", "id": "a1", "kind": "audio", "path": "mem://a1"},
                {"op": "add_track", "id": "tv", "kind": "video", "z_index": 0},
                {"op": "add_track", "id": "ts", "kind": "subtitle", "z_index": 5},
                {"op": "add_track", "id": "ta", "kind": "audio", "z_index": 0},
                {
                    "op": "add_clip",
                    "track_id": "tv",
                    "clip": {"id": "c1", "asset_id": "v1", "timeline_start": 0, "duration": 10, "source_in": 2, "source_out": 12},
                },
                {
                    "op": "add_subtitle",
                    "track_id": "ts",
                    "clip": {"id": "s1", "text": "한글 OK", "timeline_start": 0, "duration": 10, "x": 10, "y": 80, "font_size": 16},
                },
                {
                    "op": "add_audio",
                    "track_id": "ta",
                    "clip": {"id": "au1", "asset_id": "a1", "timeline_start": 0, "duration": 10, "gain_db": -3.0},
                },
            ],
            expected_revision=0,
        )

        sink = RawCaptureSink()
        eng = FrehmEngine(media_io=io)
        res = eng.render_raw(proj, sink)
        assert res["frames_rendered"] == 10
        assert len(sink.frames) == 10
        assert sink.frames[0].shape == (120, 160, 3)
        # Frame 0 took source frame index 2 -> R should be 40 + 2*5 = 50 outside subtitle area
        assert int(sink.frames[0][10, 10, 0]) == 50
        assert sink.audio_pcm is not None and sink.audio_pcm.shape == (16000, 2)

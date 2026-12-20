"""End-to-end CLI tests for Frehm: Korean demo, quickstart commands, 10 sequential edits, cache equivalence, VFR, and error handling."""

from __future__ import annotations

import json
import math
import subprocess
import sys
from fractions import Fraction
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from frehm.media_io import FFmpegMediaIO, PngImageIO, WavAudioIO


def _run_cli(args: list[str], cwd: Path | None = None) -> tuple[int, dict[str, Any]]:
    proc = subprocess.run(
        [sys.executable, "-m", "frehm.cli", *args],
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        check=False,
    )
    payload = json.loads(proc.stdout) if proc.stdout.strip() else {}
    return proc.returncode, payload


def _decode_all_rgb(mp4_path: Path) -> list[np.ndarray]:
    io = FFmpegMediaIO()
    pr = io.probe_media(mp4_path)
    reader = io.open_video_reader(mp4_path, probe=pr)
    try:
        return [reader.get_frame(i).copy() for i in range(pr.frame_count)]
    finally:
        reader.close()


def _make_synth_clip(path: Path, w: int, h: int, n_frames: int, base_rgb: tuple[int, int, int], with_audio: bool) -> None:
    io = FFmpegMediaIO()
    wav_path: Path | None = None
    if with_audio:
        sr = 48000
        dur_s = n_frames / 30.0
        n = int(round(dur_s * sr))
        t = np.arange(n, dtype=np.float64) / sr
        sig = 0.25 * np.sin(2.0 * math.pi * 440.0 * t)
        stereo = np.stack([sig, sig * 0.8], axis=1)
        wav_path = path.parent / f".tmp_{path.stem}.wav"
        WavAudioIO.write_stereo_i16(wav_path, np.clip(np.rint(stereo * 32767.0), -32768, 32767).astype(np.int16), sample_rate=sr)

    def _gen():
        for i in range(n_frames):
            f = np.zeros((h, w, 3), dtype=np.uint8)
            f[:, :, 0] = min(255, base_rgb[0] + (i * 2) % 60)
            f[:, :, 1] = base_rgb[1]
            f[:, :, 2] = base_rgb[2]
            # Moving bright marker box to verify exact frame motion
            bx = int((w - 24) * (i / float(max(1, n_frames - 1))))
            f[h // 3 : h // 3 + 24, bx : bx + 24] = (245, 240, 230)
            yield f

    try:
        io.encode_video_stream(
            output_path=path,
            width=w,
            height=h,
            fps=Fraction(30, 1),
            frame_iter=_gen(),
            preset="veryfast",
            crf=18,
            gop_size=30,
            audio_wav_path=wav_path,
        )
    finally:
        if wav_path and wav_path.exists():
            wav_path.unlink()


class TestFrehmDemoAndQuickstart:
    def test_korean_demo_and_quickstart_copy_paste_flow(self, tmp_path: Path) -> None:
        demo_dir = tmp_path / "frehm_demo_out"
        rc, out = _run_cli(["demo", "--output-dir", str(demo_dir), "--fast"])
        assert rc == 0 and out["ok"] is True

        proj_json = demo_dir / "project.json"
        final_mp4 = demo_dir / "demo_final.mp4"
        prev_png = demo_dir / "preview_frame.png"
        prev_mp4 = demo_dir / "preview_half.mp4"
        cache_dir = demo_dir / ".frehm_cache"

        assert proj_json.is_file()
        assert final_mp4.is_file() and final_mp4.stat().st_size > 20_000
        assert prev_png.is_file() and prev_png.stat().st_size > 5_000
        assert prev_mp4.is_file() and prev_mp4.stat().st_size > 5_000

        # Verify decoded final MP4 video + audio properties
        io = FFmpegMediaIO()
        pr = io.probe_media(final_mp4)
        assert pr.width == 640 and pr.height == 360
        assert pr.frame_count == 250
        assert pr.has_audio is True and pr.audio_channels == 2 and pr.audio_sample_rate == 48000
        assert pr.color_primaries == "bt709"
        pcm = io.read_audio_pcm(final_mp4, sample_rate=48000)
        rms = float(np.sqrt(np.mean(pcm ** 2)))
        assert 0.02 < rms < 0.7, f"Expected audible non-clipping stereo demo audio, got rms={rms}"
        assert float(np.max(np.abs(pcm))) < 0.995

        # Quickstart inspect (rev 0)
        rc_i, insp = _run_cli(["inspect", str(proj_json), "--check-assets"])
        assert rc_i == 0 and insp["ok"] is True and insp["revision"] == 0

        # Quickstart atomic batch edit (edit subtitle + move badge)
        cmds = [
            {"op": "edit_subtitle", "clip_id": "sub_price", "text": "특가 29,000원 (무료배송)"},
            {"op": "move_clip", "clip_id": "img_badge", "dx": 12, "dy": 0},
        ]
        rc_e, ed = _run_cli(["edit", str(proj_json), "--expected-revision", "0", "--commands", json.dumps(cmds, ensure_ascii=False)])
        assert rc_e == 0 and ed["ok"] is True and ed["revision"] == 1

        # Quickstart undo -> redo
        rc_u, uo = _run_cli(["undo", str(proj_json)])
        assert rc_u == 0 and uo["ok"] is True
        rc_r, ro = _run_cli(["redo", str(proj_json)])
        assert rc_r == 0 and ro["ok"] is True

        # Quickstart preview PNG + partial MP4
        rc_p1, p1 = _run_cli(["preview", str(proj_json), "--frame", "100", "--output", str(demo_dir / "check_f100.png")])
        assert rc_p1 == 0 and p1["ok"] is True and (demo_dir / "check_f100.png").is_file()
        rc_p2, p2 = _run_cli(["preview", str(proj_json), "--start", "60", "--end", "120", "--scale", "0.5", "--output", str(demo_dir / "check_clip.mp4")])
        assert rc_p2 == 0 and p2["ok"] is True and (demo_dir / "check_clip.mp4").is_file()

        # Quickstart incremental cached render reuses untouched chunks (chunk 0 [0..50) untouched by sub_price [86..176))
        rc_ren, ren = _run_cli([
            "render", str(proj_json),
            "--cache-dir", str(cache_dir),
            "--chunk-frames", "50",
            "--preset", "veryfast",
            "--output", str(demo_dir / "demo_edited.mp4"),
        ])
        assert rc_ren == 0 and ren["ok"] is True
        assert ren["chunks_reused"] >= 1, f"Expected untouched chunk reuse, got {ren}"

        # Cache status & clear CLI
        rc_cs, cs = _run_cli(["cache", "status", "--cache-dir", str(cache_dir)])
        assert rc_cs == 0 and cs["valid_chunks"] >= 5
        rc_cc, cc = _run_cli(["cache", "clear", "--cache-dir", str(cache_dir)])
        assert rc_cc == 0 and cc["removed_files"] > 0


class TestTenSequentialCliEditsAndEquivalence:
    def test_10_sequential_edits_undo_reload_and_cache_vs_full_equivalence(self, tmp_path: Path) -> None:
        # Prepare distinct real local assets: 2 video clips (one with audio, one audio-less), 1 RGBA badge, 1 BGM WAV
        v1 = tmp_path / "clip_a.mp4"
        v2 = tmp_path / "clip_b_silent.mp4"
        img = tmp_path / "overlay_icon.png"
        bgm = tmp_path / "bgm.wav"

        _make_synth_clip(v1, 320, 180, 60, (40, 70, 130), with_audio=True)
        _make_synth_clip(v2, 320, 180, 60, (120, 50, 60), with_audio=False)
        PngImageIO.write_rgba(img, np.full((36, 36, 4), (240, 200, 30, 210), dtype=np.uint8))

        sr = 48000
        t = np.arange(sr * 4, dtype=np.float64) / sr
        bgm_s = 0.22 * np.sin(2.0 * math.pi * 220.0 * t)
        WavAudioIO.write_stereo_i16(bgm, np.clip(np.rint(np.stack([bgm_s, bgm_s], axis=1) * 32767), -32768, 32767).astype(np.int16), sample_rate=sr)

        proj = tmp_path / "agent_10step.json"
        rc, init_out = _run_cli(["init", str(proj), "--project-id", "ten-step-e2e", "--width", "320", "--height", "180", "--fps", "30/1"])
        assert rc == 0 and init_out["revision"] == 0

        # Execute 10 sequential structured JSON edits via frehm CLI
        steps: list[list[dict[str, Any]]] = [
            # Step 1: register assets & tracks
            [
                {"op": "add_asset", "id": "v1", "kind": "video", "path": str(v1)},
                {"op": "add_asset", "id": "v2", "kind": "video", "path": str(v2)},
                {"op": "add_asset", "id": "ic", "kind": "image", "path": str(img)},
                {"op": "add_asset", "id": "bgm", "kind": "audio", "path": str(bgm)},
                {"op": "add_track", "id": "tv", "kind": "video", "z_index": 0},
                {"op": "add_track", "id": "ti", "kind": "image", "z_index": 2},
                {"op": "add_track", "id": "ts", "kind": "subtitle", "z_index": 5},
                {"op": "add_track", "id": "ta", "kind": "audio", "z_index": 0},
                {"op": "add_clip", "track_id": "tv", "clip": {"id": "c1", "asset_id": "v1", "timeline_start": 0, "duration": 60, "source_in": 0, "source_out": 60}},
                {"op": "add_clip", "track_id": "tv", "clip": {"id": "c2", "asset_id": "v2", "timeline_start": 60, "duration": 60, "source_in": 0, "source_out": 60}},
            ],
            # Step 2: trim c1
            [{"op": "trim_clip", "clip_id": "c1", "source_in": 6, "source_out": 54, "duration": 48}],
            # Step 3: split c1 into c1 + c1b
            [{"op": "split_clip", "clip_id": "c1", "at_timeline_frame": 24, "new_clip_id": "c1b"}],
            # Step 4: concat c1, c2, c1b cleanly with 0 gap
            [{"op": "concat_clips", "track_id": "tv", "clip_ids": ["c1", "c2", "c1b"], "gap_frames": 0}],
            # Step 5: speed up c2 to 1.5x (adjust duration from 60 -> 40)
            [{"op": "set_speed", "clip_id": "c2", "speed": 1.5, "adjust_duration": True}],
            # Step 6: re-concat after speed change + add crossfade on c1b
            [
                {"op": "concat_clips", "track_id": "tv", "clip_ids": ["c1", "c2", "c1b"], "gap_frames": 0},
                {"op": "set_transition", "clip_id": "c1b", "type": "crossfade", "duration_frames": 6},
            ],
            # Step 7: add Korean + English subtitle
            [
                {
                    "op": "add_subtitle",
                    "track_id": "ts",
                    "clip": {
                        "id": "s1",
                        "text": "10단계 편집 테스트 OK",
                        "timeline_start": 10,
                        "duration": 50,
                        "x": 160,
                        "y": 140,
                        "anchor": "center",
                        "align": "center",
                        "font_size": 18,
                    },
                }
            ],
            # Step 8: add image overlay with keyframes + BGM audio track
            [
                {
                    "op": "add_image",
                    "track_id": "ti",
                    "clip": {"id": "im1", "asset_id": "ic", "timeline_start": 30, "duration": 50, "x": 20, "y": 20, "width": 36, "height": 36},
                },
                {
                    "op": "set_keyframes",
                    "clip_id": "im1",
                    "keyframes": [
                        {"time_offset_frames": 0, "x": 20.0, "opacity": 0.5},
                        {"time_offset_frames": 25, "x": 80.0, "opacity": 1.0},
                    ],
                },
                {
                    "op": "add_audio",
                    "track_id": "ta",
                    "clip": {"id": "au_bgm", "asset_id": "bgm", "timeline_start": 0, "duration": 88, "gain_db": -9.0, "fade_in_ms": 50.0, "fade_out_ms": 80.0},
                },
            ],
            # Step 9: edit subtitle 1 char + adjust audio mix
            [
                {"op": "edit_subtitle", "clip_id": "s1", "text": "10단계 편집 완료! OK"},
                {"op": "set_audio_mix", "clip_id": "au_bgm", "gain_db": -12.0},
            ],
            # Step 10: spatial crop/resize on c2 + add fade on im1
            [
                {"op": "set_transform", "clip_id": "c2", "transform": {"crop": [20, 10, 280, 160], "resize_mode": "cover", "width": 320, "height": 180}},
                {"op": "set_fade", "clip_id": "im1", "fade_in_frames": 4, "fade_out_frames": 4},
            ],
        ]

        rev = 0
        for step_idx, cmds in enumerate(steps, start=1):
            rc_s, res_s = _run_cli([
                "edit", str(proj),
                "--expected-revision", str(rev),
                "--commands", json.dumps(cmds, ensure_ascii=False),
            ])
            assert rc_s == 0 and res_s["ok"] is True, f"Step {step_idx} failed: {res_s}"
            rev = res_s["revision"]
            assert rev == step_idx

        # Test undo + redo roundtrip after 10 edits
        rc_u, ures = _run_cli(["undo", str(proj)])
        assert rc_u == 0 and ures["revision"] == 11
        rc_r, rres = _run_cli(["redo", str(proj)])
        assert rc_r == 0 and rres["revision"] == 12

        # Render with persistent chunk cache (cold), then apply local late-timeline edit, then compare cached vs --no-cache full render!
        cdir = tmp_path / ".cache"
        out_cold = tmp_path / "cold.mp4"
        rc_c1, r_cold = _run_cli(["render", str(proj), "--cache-dir", str(cdir), "--chunk-frames", "30", "--lossless", "--output", str(out_cold)])
        assert rc_c1 == 0 and r_cold["chunks_rendered"] == 3 and r_cold["chunks_reused"] == 0

        # Local edit affecting ONLY chunk 2 (frames 60..88): add short subtitle at frames 65..85
        local_cmd = [{"op": "add_subtitle", "track_id": "ts", "clip": {"id": "s_late", "text": "부분 캐시 검증", "timeline_start": 65, "duration": 20, "x": 160, "y": 40, "anchor": "center", "font_size": 16}}]
        rc_le, r_le = _run_cli(["edit", str(proj), "--expected-revision", "12", "--commands", json.dumps(local_cmd, ensure_ascii=False)])
        assert rc_le == 0 and r_le["ok"] is True

        out_cached = tmp_path / "cached_local.mp4"
        out_full = tmp_path / "full_nocache.mp4"
        rc_ca, r_ca = _run_cli(["render", str(proj), "--cache-dir", str(cdir), "--chunk-frames", "30", "--lossless", "--output", str(out_cached)])
        assert rc_ca == 0 and r_ca["chunks_reused"] == 2 and r_ca["chunks_rendered"] == 1

        rc_fu, r_fu = _run_cli(["render", str(proj), "--no-cache", "--chunk-frames", "30", "--lossless", "--output", str(out_full)])
        assert rc_fu == 0 and r_fu["ok"] is True

        # Decode both videos and verify EXACT frame-by-frame pixel equivalence!
        frames_cached = _decode_all_rgb(out_cached)
        frames_full = _decode_all_rgb(out_full)
        assert len(frames_cached) == len(frames_full) == 88
        max_diff = max(int(np.max(np.abs(a.astype(np.int16) - b.astype(np.int16)))) for a, b in zip(frames_cached, frames_full))
        assert max_diff == 0, f"Cached local render diverged from full render (max pixel diff={max_diff})"


class TestEdgeAndErrorCases:
    def test_audioless_gap_overlap_and_error_contracts(self, tmp_path: Path) -> None:
        v_silent = tmp_path / "silent_src.mp4"
        _make_synth_clip(v_silent, 160, 120, 30, (80, 110, 40), with_audio=False)

        proj = tmp_path / "edge.json"
        _run_cli(["init", str(proj), "--width", "160", "--height", "120", "--fps", "30/1", "--bg", "15,25,35"])

        # Gap between frame 15 and 25, plus overlap on separate track
        cmds = [
            {"op": "add_asset", "id": "vs", "kind": "video", "path": str(v_silent)},
            {"op": "add_track", "id": "tv", "kind": "video", "z_index": 0},
            {"op": "add_clip", "track_id": "tv", "clip": {"id": "c1", "asset_id": "vs", "timeline_start": 0, "duration": 15, "source_in": 0, "source_out": 15}},
            {"op": "add_clip", "track_id": "tv", "clip": {"id": "c2", "asset_id": "vs", "timeline_start": 25, "duration": 15, "source_in": 10, "source_out": 25}},
        ]
        rc, _ = _run_cli(["edit", str(proj), "--expected-revision", "0", "--commands", json.dumps(cmds)])
        assert rc == 0

        out_mp4 = tmp_path / "silent_out.mp4"
        rc_r, res_r = _run_cli(["render", str(proj), "--no-cache", "--preset", "veryfast", "--output", str(out_mp4)])
        assert rc_r == 0 and res_r["has_audio"] is False and res_r["total_frames"] == 40

        # Frame 20 is in the gap -> should be close to bg_rgb (15, 25, 35)
        frames = _decode_all_rgb(out_mp4)
        assert len(frames) == 40
        mean_gap = frames[20].mean(axis=(0, 1))
        assert abs(mean_gap[0] - 15) < 4 and abs(mean_gap[1] - 25) < 4 and abs(mean_gap[2] - 35) < 4

        # Error 1: stale expected_revision -> exit 1 + FREHM_E_REVISION_CONFLICT
        rc_conf, err_conf = _run_cli(["edit", str(proj), "--expected-revision", "0", "--commands", "[]"])
        assert rc_conf == 1 and err_conf["ok"] is False and err_conf["error"]["code"] == "FREHM_E_REVISION_CONFLICT"

        # Error 2: overwrite source media via render -> exit 2 + FREHM_E_OVERWRITE_PROTECTED
        rc_ov, err_ov = _run_cli(["render", str(proj), "--no-cache", "--output", str(v_silent)])
        assert rc_ov == 2 and err_ov["ok"] is False and err_ov["error"]["code"] == "FREHM_E_OVERWRITE_PROTECTED"

        # Error 3: overwrite project file via render -> exit 2 + FREHM_E_OVERWRITE_PROTECTED
        rc_ovp, err_ovp = _run_cli(["render", str(proj), "--no-cache", "--output", str(proj)])
        assert rc_ovp == 2 and err_ovp["ok"] is False and err_ovp["error"]["code"] == "FREHM_E_OVERWRITE_PROTECTED"

        # Error 4: malformed JSON commands -> exit 1 + FREHM_E_SCHEMA_INVALID
        rc_bad, err_bad = _run_cli(["edit", str(proj), "--commands", "{not json"])
        assert rc_bad == 1 and err_bad["ok"] is False and err_bad["error"]["code"] == "FREHM_E_SCHEMA_INVALID"

        # Error 5: missing media file inspect -> exit 2 + FREHM_E_MEDIA_MISSING
        rc_miss, err_miss = _run_cli(["inspect", str(tmp_path / "does_not_exist.mp4")])
        assert rc_miss == 2 and err_miss["ok"] is False and err_miss["error"]["code"] == "FREHM_E_MEDIA_MISSING"

    def test_real_vfr_source_conforms_by_rational_pts_to_cfr_output(self, tmp_path: Path) -> None:
        # Build a tiny real VFR MKV (2 segments of 3 frames at different durations via concat demuxer)
        io = FFmpegMediaIO()
        seg_a = tmp_path / "seg_a.mkv"
        seg_b = tmp_path / "seg_b.mkv"
        # seg_a: 10fps (100ms/frame) bright Red, seg_b: 30fps (33ms/frame) bright Blue
        io.encode_video_stream(
            output_path=seg_a,
            width=64,
            height=64,
            fps=Fraction(10, 1),
            frame_iter=iter([np.full((64, 64, 3), (230, 30, 30), dtype=np.uint8) for _ in range(5)]),
            lossless=True,
        )
        io.encode_video_stream(
            output_path=seg_b,
            width=64,
            height=64,
            fps=Fraction(30, 1),
            frame_iter=iter([np.full((64, 64, 3), (30, 40, 235), dtype=np.uint8) for _ in range(15)]),
            lossless=True,
        )
        vfr_mkv = tmp_path / "vfr_input.mkv"
        io.concat_video_chunks(chunk_paths=[seg_a, seg_b], output_path=vfr_mkv, fps=Fraction(30, 1), lossless=True)

        # Inspect via frehm CLI with --vfr-pts
        rc_i, insp = _run_cli(["inspect", str(vfr_mkv), "--vfr-pts"])
        assert rc_i == 0 and insp["ok"] is True
        assert insp["probe"]["vfr_pts_count"] == 20

        # Render 30fps CFR output of 1.0s (30 frames): first ~0.5s (15 frames) Red, next ~0.5s (15 frames) Blue!
        proj = tmp_path / "vfr_proj.json"
        _run_cli(["init", str(proj), "--width", "64", "--height", "64", "--fps", "30/1"])
        cmds = [
            {"op": "add_asset", "id": "vfr", "kind": "video", "path": str(vfr_mkv)},
            {"op": "add_track", "id": "tv", "kind": "video", "z_index": 0},
            {"op": "add_clip", "track_id": "tv", "clip": {"id": "cv", "asset_id": "vfr", "timeline_start": 0, "duration": 30, "source_in": 0}},
        ]
        rc_e, _ = _run_cli(["edit", str(proj), "--expected-revision", "0", "--commands", json.dumps(cmds)])
        assert rc_e == 0

        out_mp4 = tmp_path / "vfr_conformed.mp4"
        rc_r, res_r = _run_cli(["render", str(proj), "--no-cache", "--preset", "veryfast", "--output", str(out_mp4)])
        assert rc_r == 0 and res_r["total_frames"] == 30
        frames = _decode_all_rgb(out_mp4)
        # Frame 10 (~0.33s) MUST still be Red from 10fps seg_a (whereas naive frame-index selection would already be Blue!)
        assert int(frames[10][32, 32, 0]) > 190 and int(frames[10][32, 32, 2]) < 70
        # Frame 22 (~0.73s) MUST be Blue from 30fps seg_b
        assert int(frames[22][32, 32, 2]) > 190 and int(frames[22][32, 32, 0]) < 70

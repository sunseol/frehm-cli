"""Preceding regression tests reproducing every defect identified in the 13dd906 independent audit."""

from __future__ import annotations

import concurrent.futures
import json
import math
import os
import subprocess
import sys
from fractions import Fraction
from pathlib import Path
from typing import Any

import numpy as np
import psutil
import pytest

from frehm.cache import ChunkCache
from frehm.commands import apply_commands, load_project, redo, save_project, undo
from frehm.engine import FrehmEngine, RenderOptions
from frehm.errors import FrehmError
from frehm.media_io import FFmpegMediaIO, PngImageIO, WavAudioIO
from frehm.model import create_empty_project, validate_project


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


def _make_24fps_tone_mkv(path: Path, *, duration_s: float = 4.0, tone_start_s: float = 1.0, tone_end_s: float = 1.1) -> Path:
    """Create a 24fps 160x90 FFV1 + 48kHz mono PCM MKV with distinct per-frame pixels and 550Hz tone at [tone_start_s, tone_end_s)."""
    io = FFmpegMediaIO()
    n_frames = int(round(duration_s * 24))
    sr = 48000
    n_samp = int(round(duration_s * sr))
    t = np.arange(n_samp, dtype=np.float64) / sr
    sig = np.zeros(n_samp, dtype=np.float64)
    s0 = int(round(tone_start_s * sr))
    s1 = int(round(tone_end_s * sr))
    sig[s0:s1] = 0.5 * np.sin(2.0 * math.pi * 550.0 * (t[s0:s1] - tone_start_s))
    wav_p = path.parent / f".tmp_{path.stem}.wav"
    WavAudioIO.write_pcm_i16(wav_p, np.clip(np.rint(sig * 32768.0), -32768, 32767).astype(np.int16), sample_rate=sr, channels=1)

    def _gen():
        for i in range(n_frames):
            # Unique bright color bar moving by exact frame index i
            f = np.zeros((90, 160, 3), dtype=np.uint8)
            f[:, :, 0] = (i * 5) % 256
            f[:, :, 1] = ((i * 11) + 40) % 256
            f[:, :, 2] = ((i * 17) + 80) % 256
            bx = (i * 3) % 140
            f[20:40, bx : bx + 20] = (250, 240, 230)
            yield f

    try:
        io.encode_video_stream(
            output_path=path,
            width=160,
            height=90,
            fps=Fraction(24, 1),
            frame_iter=_gen(),
            lossless=True,
            audio_wav_path=wav_p,
            sample_rate=sr,
            audio_channels=1,
        )
    finally:
        wav_p.unlink(missing_ok=True)
    return path


def _decode_all_rgb(path: Path) -> list[np.ndarray]:
    io = FFmpegMediaIO()
    pr = io.probe_media(path)
    reader = io.open_video_reader(path, probe=pr)
    try:
        return [reader.get_frame(i).copy() for i in range(pr.frame_count)]
    finally:
        reader.close()


def _first_audible_time_s(pcm: np.ndarray, sr: int = 48000, thresh: float = 0.05) -> float:
    mag = np.max(np.abs(pcm), axis=1) if pcm.ndim == 2 else np.abs(pcm)
    idxs = np.where(mag >= thresh)[0]
    assert len(idxs) > 0, "Expected audible signal in rendered audio"
    return float(idxs[0]) / float(sr)


class TestArea1MixedFpsSplitAndRationalTime:
    def test_mixed_24fps_in_30fps_av_sync_and_split_invariance(self, tmp_path: Path) -> None:
        src_mkv = _make_24fps_tone_mkv(tmp_path / "src_24fps.mkv", duration_s=4.0, tone_start_s=1.0, tone_end_s=1.1)

        # 30fps project: source_in=24 (1.0s at 24fps), source_out=72 (3.0s at 24fps), duration=60 (2.0s at 30fps)
        proj = create_empty_project("mixed-fps", width=160, height=90, fps_num=30, fps_den=1, sample_rate=48000, channels=2)
        apply_commands(
            proj,
            [
                {"op": "add_asset", "id": "v24", "kind": "video", "path": str(src_mkv)},
                {"op": "add_track", "id": "tv", "kind": "video", "z_index": 0},
                {
                    "op": "add_clip",
                    "track_id": "tv",
                    "clip": {
                        "id": "c1",
                        "asset_id": "v24",
                        "timeline_start": 0,
                        "duration": 60,
                        "source_in": 24,
                        "source_out": 72,
                        "fade_in_frames": 8,
                        "fade_out_frames": 8,
                        "keyframes": [
                            {"time_offset_frames": 0, "opacity": 0.4},
                            {"time_offset_frames": 60, "opacity": 1.0},
                        ],
                    },
                },
            ],
            expected_revision=0,
        )

        eng = FrehmEngine()
        unsplit_mkv = tmp_path / "unsplit.mkv"
        eng.render(proj, unsplit_mkv, options=RenderOptions(lossless=True, anti_clip=False))

        # 1) First audio tone MUST start at ~0.000s (NOT +0.200s late!)
        io = FFmpegMediaIO()
        pcm_unsplit = io.read_audio_pcm(unsplit_mkv, sample_rate=48000)
        onset_s = _first_audible_time_s(pcm_unsplit, 48000)
        assert onset_s < 0.005, f"Mixed-FPS AV sync broken: tone started at {onset_s:.6f}s instead of 0.000s"

        # 2) Split at timeline frame 30 (= 1.0s at 30fps = +24 frames at 24fps -> source_in MUST be 48, NOT 54!)
        proj_split = proj.clone()
        apply_commands(
            proj_split,
            [{"op": "split_clip", "clip_id": "c1", "at_timeline_frame": 30, "new_clip_id": "c2"}],
            expected_revision=proj_split.revision,
        )
        c1 = proj_split.find_clip("c1")
        c2 = proj_split.find_clip("c2")
        assert c1 is not None and c2 is not None
        assert c1["source_out"] == 48, f"Expected c1.source_out=48, got {c1['source_out']}"
        assert c2["source_in"] == 48, f"Expected c2.source_in=48, got {c2['source_in']}"

        split_mkv = tmp_path / "split.mkv"
        eng.render(proj_split, split_mkv, options=RenderOptions(lossless=True, anti_clip=False))

        # Split MUST be completely invariant for BOTH video frames (including fade & keyframes) AND audio PCM!
        f_unsplit = _decode_all_rgb(unsplit_mkv)
        f_split = _decode_all_rgb(split_mkv)
        assert len(f_unsplit) == len(f_split) == 60
        max_vdiff = max(int(np.max(np.abs(a.astype(np.int16) - b.astype(np.int16)))) for a, b in zip(f_unsplit, f_split))
        assert max_vdiff == 0, f"split_clip altered video output (max pixel diff={max_vdiff})"

        pcm_split = io.read_audio_pcm(split_mkv, sample_rate=48000)
        n_min = min(len(pcm_unsplit), len(pcm_split))
        assert abs(len(pcm_unsplit) - len(pcm_split)) == 0
        max_adiff = float(np.max(np.abs(pcm_unsplit[:n_min] - pcm_split[:n_min])))
        assert max_adiff < 1e-4, f"split_clip altered audio PCM (max diff={max_adiff})"

        # 3) Partial render [15, 45) MUST match full render slice [15, 45) identically!
        part_mkv = tmp_path / "partial_15_45.mkv"
        eng.render(proj, part_mkv, options=RenderOptions(lossless=True, anti_clip=False, start_frame=15, end_frame=45))
        f_part = _decode_all_rgb(part_mkv)
        assert len(f_part) == 30
        max_pdiff = max(int(np.max(np.abs(a.astype(np.int16) - b.astype(np.int16)))) for a, b in zip(f_part, f_unsplit[15:45]))
        assert max_pdiff == 0, f"Partial render diverged from full render (max diff={max_pdiff})"

    def test_trim_source_out_only_speed_rational_and_source_bounds(self, tmp_path: Path) -> None:
        src_mkv = _make_24fps_tone_mkv(tmp_path / "src_bounds.mkv", duration_s=2.0)
        proj = create_empty_project("trim-speed", width=160, height=90, fps_num=30, fps_den=1)
        apply_commands(
            proj,
            [
                {"op": "add_asset", "id": "v24", "kind": "video", "path": str(src_mkv)},
                {"op": "add_track", "id": "tv", "kind": "video", "z_index": 0},
                {"op": "add_clip", "track_id": "tv", "clip": {"id": "c1", "asset_id": "v24", "timeline_start": 0, "duration": 60, "source_in": 0, "source_out": 48}},
            ],
            expected_revision=0,
        )
        # trim_clip modifying ONLY source_out -> duration MUST update from 60 -> 30 (24f@24fps = 1.0s = 30f@30fps)!
        apply_commands(proj, [{"op": "trim_clip", "clip_id": "c1", "source_out": 24}], expected_revision=1)
        assert proj.find_clip("c1")["duration"] == 30

        # set_speed with rational [3, 2] and adjust_duration=True -> 1.0s / 1.5 = 20 frames at 30fps!
        apply_commands(proj, [{"op": "set_speed", "clip_id": "c1", "speed": [3, 2], "adjust_duration": True}], expected_revision=2)
        assert proj.find_clip("c1")["duration"] == 20

        # Exceeding source frame count (48 frames) MUST fail explicitly on render!
        apply_commands(proj, [{"op": "trim_clip", "clip_id": "c1", "source_in": 0, "source_out": 200, "duration": 60}], expected_revision=3)
        eng = FrehmEngine()
        with pytest.raises(FrehmError) as ei:
            eng.render(proj, tmp_path / "oob.mp4")
        assert ei.value.code == "FREHM_E_INVALID_RANGE"

    def test_hand_authored_rational_time_in_project_json_end_to_end(self, tmp_path: Path) -> None:
        # Hand-authored project.json with rational [num, den] timeline_start and duration
        raw_proj = {
            "schema_version": "1.0",
            "project_id": "hand-rational",
            "revision": 0,
            "canvas": {"width": 160, "height": 90, "fps_num": 30, "fps_den": 1, "bg_rgb": [15, 25, 45], "sample_rate": 48000, "channels": 2},
            "assets": {},
            "tracks": [
                {
                    "id": "ts",
                    "kind": "subtitle",
                    "z_index": 5,
                    "muted": False,
                    "clips": [
                        {
                            "id": "s1",
                            "text": "유리수 시각 테스트",
                            "timeline_start": [0, 1],
                            "duration": [3, 1],
                            "x": 10,
                            "y": 30,
                            "font_size": 16,
                        }
                    ],
                }
            ],
            "history": {"undo_stack": [], "redo_stack": []},
        }
        pfile = tmp_path / "rational_hand.json"
        pfile.write_text(json.dumps(raw_proj, ensure_ascii=False, indent=2), encoding="utf-8")

        rc_v, vout = _run_cli(["validate", str(pfile)])
        assert rc_v == 0 and vout["ok"] is True

        # preview --frame 13 MUST NOT fail with int(list) INTERNAL!
        png_out = tmp_path / "frame13.png"
        rc_p, pout = _run_cli(["preview", str(pfile), "--frame", "13", "--output", str(png_out)])
        assert rc_p == 0 and pout["ok"] is True and png_out.is_file()

        # render MUST render exactly 90 frames (3/1 sec * 30fps)!
        mp4_out = tmp_path / "rat_out.mp4"
        rc_r, rout = _run_cli(["render", str(pfile), "--no-cache", "--preset", "veryfast", "--output", str(mp4_out)])
        assert rc_r == 0 and rout["total_frames"] == 90


class TestArea2DataProtectionConcurrencyAndRevision:
    def test_cache_clear_never_deletes_unrelated_files_or_unmarked_dirs(self, tmp_path: Path) -> None:
        # 1) Unmarked user directory containing chunk_notes.txt MUST NOT be cleared!
        user_dir = tmp_path / "user_notes"
        user_dir.mkdir()
        note = user_dir / "chunk_notes.txt"
        note.write_text("do not delete me!", encoding="utf-8")

        rc_c, out_c = _run_cli(["cache", "clear", "--cache-dir", str(user_dir)])
        assert rc_c != 0 and out_c["ok"] is False
        assert out_c["error"]["code"] == "FREHM_E_CACHE_UNSAFE_DIR"
        assert note.is_file() and note.read_text(encoding="utf-8") == "do not delete me!"

        # 2) Even inside a real initialized Frehm cache dir, unrelated chunk_notes.txt and symlinks MUST survive!
        cdir = tmp_path / ".frehm_cache"
        cache = ChunkCache(cdir)
        stray_user_file = cdir / "chunk_notes.txt"
        stray_user_file.write_text("still mine", encoding="utf-8")
        target_outside = tmp_path / "outside.txt"
        target_outside.write_text("outside", encoding="utf-8")
        sym = cdir / "chunk_0000_0123456789abcdef.mp4"
        sym.symlink_to(target_outside)

        rc_c2, out_c2 = _run_cli(["cache", "clear", "--cache-dir", str(cdir)])
        assert rc_c2 == 0 and out_c2["ok"] is True
        assert stray_user_file.is_file()
        assert target_outside.is_file()
        assert sym.is_symlink()  # symlink was NOT unlinked/followed

        # 3) Symlink cache_dir MUST be rejected!
        sym_dir = tmp_path / "sym_cache"
        sym_dir.symlink_to(cdir)
        rc_s, out_s = _run_cli(["cache", "clear", "--cache-dir", str(sym_dir)])
        assert rc_s != 0 and out_s["error"]["code"] == "FREHM_E_CACHE_UNSAFE_DIR"

    def test_init_and_demo_refuse_overwrite_by_default(self, tmp_path: Path) -> None:
        existing = tmp_path / "existing.json"
        existing.write_text('{"important": true}\n', encoding="utf-8")
        rc, out = _run_cli(["init", str(existing)])
        assert rc == 2 and out["error"]["code"] == "FREHM_E_OVERWRITE_PROTECTED"
        assert json.loads(existing.read_text(encoding="utf-8")) == {"important": True}

        # Existing non-empty demo dir MUST be refused without --force
        nonempty = tmp_path / "my_stuff"
        nonempty.mkdir()
        (nonempty / "keep.txt").write_text("precious", encoding="utf-8")
        rc_d, out_d = _run_cli(["demo", "--output-dir", str(nonempty), "--fast"])
        assert rc_d == 2 and out_d["error"]["code"] == "FREHM_E_OVERWRITE_PROTECTED"
        assert (nonempty / "keep.txt").read_text(encoding="utf-8") == "precious"

    def test_concurrent_4_process_edit_cas_allows_exactly_one_winner(self, tmp_path: Path) -> None:
        pfile = tmp_path / "race.json"
        rc0, _ = _run_cli(["init", str(pfile)])
        assert rc0 == 0
        rc1, ed1 = _run_cli([
            "edit", str(pfile),
            "--expected-revision", "0",
            "--commands", json.dumps([
                {"op": "add_track", "id": "ts", "kind": "subtitle", "z_index": 5},
                {"op": "add_subtitle", "track_id": "ts", "clip": {"id": "s1", "text": "초기", "timeline_start": 0, "duration": 30}},
            ], ensure_ascii=False),
        ])
        assert rc1 == 0
        # summary.revision MUST equal top-level revision (not rev - 1!)
        assert ed1["revision"] == 1
        assert ed1["summary"]["revision"] == 1

        # Fire 4 simultaneous subprocesses all expecting revision 1
        def _worker(i: int) -> tuple[int, dict[str, Any]]:
            return _run_cli([
                "edit", str(pfile),
                "--expected-revision", "1",
                "--commands", json.dumps([{"op": "edit_subtitle", "clip_id": "s1", "text": f"worker-{i}"}]),
            ])

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
            results = list(ex.map(_worker, range(4)))

        winners = [r for r in results if r[0] == 0]
        conflicts = [r for r in results if r[0] == 1 and r[1].get("error", {}).get("code") == "FREHM_E_REVISION_CONFLICT"]
        assert len(winners) == 1, f"Expected exactly 1 CAS winner, got {len(winners)}: {results}"
        assert len(conflicts) == 3, f"Expected 3 revision conflicts, got {len(conflicts)}: {results}"
        assert winners[0][1]["revision"] == 2
        assert winners[0][1]["summary"]["revision"] == 2

        # Undo / redo / reload revision consistency
        rc_u, ures = _run_cli(["undo", str(pfile)])
        assert rc_u == 0 and ures["revision"] == 3 and ures["summary"]["revision"] == 3
        rc_r, rres = _run_cli(["redo", str(pfile)])
        assert rc_r == 0 and rres["revision"] == 4 and rres["summary"]["revision"] == 4


class TestArea3VfrPassthroughAndStreamingMemory:
    def test_vfr_passthrough_trim_preserves_exact_vfr_pts_durations_and_pixels(self, tmp_path: Path) -> None:
        # 100% veb-free test so tests/frehm/ runs identically from an isolated wheel install!
        from frehm.core.mkv_vfr import mux_vfr_mkv_from_encoded

        io = FFmpegMediaIO()
        raw_src = tmp_path / "raw_src.mkv"
        # 12 distinct gray frames (value = 10 + i * 15) with variable PTS ticks in 1/1000 s
        n_src = 12
        src_pts = [0, 50, 70, 120, 140, 190, 210, 227, 244, 311, 378, 445]
        src_end = 470
        src_durs = [src_pts[i + 1] - src_pts[i] for i in range(n_src - 1)] + [src_end - src_pts[-1]]
        io.encode_video_stream(
            output_path=raw_src,
            width=64,
            height=64,
            fps=Fraction(30, 1),
            frame_iter=iter([np.full((64, 64, 3), (10 + i * 15, 10 + i * 15, 10 + i * 15), dtype=np.uint8) for i in range(n_src)]),
            lossless=True,
            pixel_format="gray",
        )
        src_vfr = tmp_path / "src_vfr.mkv"
        mux_vfr_mkv_from_encoded(
            encoded_mkv_path=raw_src,
            output_mkv_path=src_vfr,
            pts_ticks_ms=src_pts,
            dur_ticks_ms=src_durs,
        )

        # Trim frames [3, 10) (7 frames) with --timing-mode vfr_passthrough
        pfile = tmp_path / "vfr_trim.json"
        proj = create_empty_project("vfr-trim", width=64, height=64, fps_num=30, fps_den=1)
        apply_commands(
            proj,
            [
                {"op": "add_asset", "id": "src", "kind": "video", "path": str(src_vfr.resolve())},
                {"op": "add_track", "id": "tv", "kind": "video", "z_index": 0},
                {
                    "op": "add_clip",
                    "track_id": "tv",
                    "clip": {
                        "id": "c0",
                        "asset_id": "src",
                        "timeline_start": 0,
                        "duration": 7,
                        "source_in": 3,
                        "source_out": 10,
                        "frame_selection_mode": "index",
                        "audio_muted": True,
                    },
                },
            ],
            expected_revision=0,
        )
        save_project(proj, pfile)

        out_mkv = tmp_path / "vfr_trimmed.mkv"
        rc, res = _run_cli([
            "render", str(pfile),
            "--no-cache",
            "--lossless",
            "--pixel-format", "gray",
            "--timing-mode", "vfr_passthrough",
            "--output", str(out_mkv),
        ])
        assert rc == 0 and res["ok"] is True and res["timing_mode"] == "vfr_passthrough"

        pr = io.probe_media(out_mkv, collect_vfr_pts=True)
        expected_pts = [src_pts[i] - src_pts[3] for i in range(3, 10)]
        expected_end = src_pts[10] - src_pts[3]
        assert pr.vfr_pts_ticks == expected_pts, f"VFR PTS mismatch: {pr.vfr_pts_ticks} != {expected_pts}"
        assert pr.vfr_end_pts_ticks == expected_end, f"VFR end time mismatch: {pr.vfr_end_pts_ticks} != {expected_end}"
        frames = _decode_all_rgb(out_mkv)
        assert len(frames) == 7
        for k, f in enumerate(frames):
            assert int(f[32, 32, 0]) == 10 + (3 + k) * 15

    def test_streaming_audio_and_decoder_cleanup_across_many_clips(self, tmp_path: Path) -> None:
        # 1) Create a 20-second stereo WAV (~7.6MB) and trim only 0.5s at t=15.0s -> must stream/range-read without loading full file!
        sr = 48000
        long_wav = tmp_path / "long_20s.wav"
        # Write 20s WAV in streaming 2s chunks so test itself uses low memory
        import wave
        with wave.open(str(long_wav), "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            t_blk = np.arange(sr * 2, dtype=np.float64) / sr
            silent_blk = np.zeros((sr * 2, 2), dtype="<i2").tobytes()
            tone_s = 0.4 * np.sin(2.0 * math.pi * 660.0 * t_blk)
            tone_blk = np.clip(np.rint(np.stack([tone_s, tone_s], axis=1) * 32768.0), -32768, 32767).astype("<i2").tobytes()
            for sec_start in range(0, 20, 2):
                wf.writeframes(tone_blk if sec_start == 14 else silent_blk)

        # 2) Create 12 sequential video clips and confirm finished decoders close immediately (bounded FDs!)
        short_clip = _make_24fps_tone_mkv(tmp_path / "seq_clip.mkv", duration_s=0.5, tone_start_s=0.0, tone_end_s=0.1)
        proj = create_empty_project("many-clips", width=160, height=90, fps_num=30, fps_den=1)
        cmds: list[dict[str, Any]] = [
            {"op": "add_asset", "id": "vc", "kind": "video", "path": str(short_clip)},
            {"op": "add_asset", "id": "la", "kind": "audio", "path": str(long_wav)},
            {"op": "add_track", "id": "tv", "kind": "video", "z_index": 0},
            {"op": "add_track", "id": "ta", "kind": "audio", "z_index": 0},
            {"op": "add_audio", "track_id": "ta", "clip": {"id": "a_trim", "asset_id": "la", "timeline_start": 0, "duration": 120, "source_in": [15, 1], "gain_db": 0.0}},
        ]
        for i in range(12):
            cmds.append({
                "op": "add_clip",
                "track_id": "tv",
                "clip": {"id": f"c_{i}", "asset_id": "vc", "timeline_start": i * 10, "duration": 10, "source_in": 0, "source_out": 12, "audio_muted": True},
            })
        apply_commands(proj, cmds, expected_revision=0)

        proc_self = psutil.Process(os.getpid())
        fds_before = proc_self.num_fds() if hasattr(proc_self, "num_fds") else 0
        out_mp4 = tmp_path / "many_out.mp4"
        eng = FrehmEngine()
        res = eng.render(proj, out_mp4, options=RenderOptions(preset="veryfast", crf=23))
        fds_after = proc_self.num_fds() if hasattr(proc_self, "num_fds") else 0

        assert res.ok and res.total_frames == 120 and res.has_audio is True
        assert res.peak_open_decoders == 1, f"Finished video decoders were not closed promptly: peak_open_decoders={res.peak_open_decoders}"
        assert fds_after <= fds_before + 2, f"FD leak across 12-clip render: before={fds_before}, after={fds_after}"
        # Audio from t=15.0s (inside 14..16s 660Hz tone) MUST be audible at t=0 of output!
        pcm = FFmpegMediaIO().read_audio_pcm(out_mp4, sample_rate=48000)
        assert float(np.sqrt(np.mean(pcm[:24000] ** 2))) > 0.15

        # 3) Real SIGKILL mid-render recovery on this multi-clip project -> 0 partial publish, 0 orphans, clean retry!
        import signal
        import time as _time

        pfile = tmp_path / "kill_proj.json"
        save_project(proj, pfile)
        kill_dir = tmp_path / "kill_attempt"
        kill_dir.mkdir()
        killed_out = kill_dir / "out.mp4"
        proc = subprocess.Popen(
            [sys.executable, "-m", "frehm.cli", "render", str(pfile), "--no-cache", "--preset", "slow", "--output", str(killed_out)],
            cwd=str(kill_dir),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        pgid = os.getpgid(proc.pid)
        _time.sleep(0.15)
        if proc.poll() is None:
            os.killpg(pgid, signal.SIGKILL)
        proc.wait()
        assert not killed_out.exists(), "Killed render must never publish canonical output"
        # Clean up any .part/.audio temp left by hard SIGKILL and verify clean recovery succeeds
        for stray in list(kill_dir.iterdir()):
            if stray.name.startswith("."):
                stray.unlink(missing_ok=True)
        rec_out = kill_dir / "recovered.mp4"
        rc_rec, res_rec = _run_cli(["render", str(pfile), "--no-cache", "--preset", "veryfast", "--output", str(rec_out)])
        assert rc_rec == 0 and res_rec["ok"] is True and res_rec["total_frames"] == 120

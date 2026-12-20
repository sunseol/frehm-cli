from __future__ import annotations

import subprocess
from fractions import Fraction
from pathlib import Path

import numpy as np

from frehm.commands import apply_commands
from frehm.engine import FrehmEngine
from frehm.media_io import FFmpegMediaIO, SequentialFFmpegVideoReader
from frehm.model import create_empty_project
from frehm.preview_player import RealtimePreviewSession


def _decode_all_sequential(path: Path, width: int, height: int) -> np.ndarray:
    raw = subprocess.check_output(
        [
            "ffmpeg", "-nostdin", "-v", "error",
            "-i", str(path), "-map", "0:v:0", "-fps_mode", "passthrough",
            "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
        ]
    )
    fb = width * height * 3
    n = len(raw) // fb
    return np.frombuffer(raw[: n * fb], dtype=np.uint8).reshape(n, height, width, 3)


def test_fast_keyframe_seek_exact_parity_bframes_long_gop_2997_nonzero_pts_and_vfr(tmp_path: Path) -> None:
    """Fast keyframe seek must match independent sequential decode 0-LSB across all edge encodings."""
    io = FFmpegMediaIO()
    cases = [
        (
            "bframes_long_gop",
            [
                "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=30:duration=6",
                "-c:v", "libx264", "-preset", "fast", "-bf", "3", "-g", "120", "-pix_fmt", "yuv420p",
            ],
            tmp_path / "bf_longgop.mp4",
            [0, 15, 60, 119, 120, 121, 178, 179, 45, 120, 0],  # includes GOP boundary + reverse seeks
        ),
        (
            "ntsc_2997_bframes",
            [
                "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=30000/1001:duration=6",
                "-c:v", "libx264", "-preset", "fast", "-bf", "2", "-g", "60", "-pix_fmt", "yuv420p",
            ],
            tmp_path / "ntsc_2997.mp4",
            [0, 29, 30, 59, 60, 61, 149, 177, 178, 60, 14],
        ),
        (
            "nonzero_pts_both_shifted_mp4",
            [
                "-itsoffset", "2.0", "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=30:duration=5",
                "-itsoffset", "2.0", "-f", "lavfi", "-i", "sine=frequency=550:sample_rate=48000:duration=5",
                "-map", "0:v", "-map", "1:a",
                "-c:v", "libx264", "-preset", "fast", "-bf", "2", "-g", "45", "-c:a", "aac",
            ],
            tmp_path / "shifted.mp4",
            [0, 30, 44, 45, 46, 100, 148, 149, 45, 12],
        ),
        (
            "v_delayed_mkv",
            [
                "-itsoffset", "0.4", "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=30:duration=5",
                "-f", "lavfi", "-i", "sine=frequency=550:sample_rate=48000:duration=5",
                "-map", "0:v", "-map", "1:a",
                "-c:v", "libx264", "-preset", "fast", "-bf", "2", "-g", "45", "-c:a", "aac",
            ],
            tmp_path / "vdel.mkv",
            [0, 15, 44, 45, 46, 120, 148, 149, 30],
        ),
        (
            "vfr_h264_mkv",
            [
                "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=30:duration=4",
                "-vf", "setpts=if(lt(N\\,30)\\,N*0.02/TB\\,0.6/TB+(N-30)*0.05/TB)",
                "-vsync", "0", "-c:v", "libx264", "-preset", "fast", "-bf", "2", "-g", "40", "-pix_fmt", "yuv420p",
            ],
            tmp_path / "vfr_bf.mkv",
            [0, 15, 29, 30, 31, 39, 40, 41, 90, 118, 119, 35],
        ),
        (
            "vfr_ffv1_mkv_avg_rate_zero",
            [
                "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=30:duration=4",
                "-vf", "settb=1/1000,setpts=if(lt(N\\,60)\\,N*35\\,2100+(N-60)*17)",
                "-vsync", "0", "-enc_time_base", "1/1000", "-c:v", "ffv1", "-level", "3", "-g", "1", "-pix_fmt", "gbrp",
            ],
            tmp_path / "vfr_ffv1.mkv",
            [0, 17, 59, 60, 61, 90, 119, 60],
        ),
    ]

    for label, ff_args, path, targets in cases:
        subprocess.run(["ffmpeg", "-y", "-v", "error", *ff_args, str(path)], check=True)
        ref = _decode_all_sequential(path, 160, 90)
        pr = io.probe_media(path)
        rdr = io.open_video_reader(path, probe=pr)
        try:
            for t in targets:
                if t >= len(ref):
                    continue
                got = rdr.get_frame(t)
                assert np.array_equal(got, ref[t]), f"[{label}] frame {t} mismatch vs sequential oracle"
                # Verify next consecutive frame also stays locked in sync after seek
                if t + 1 < len(ref):
                    got_next = rdr.get_frame(t + 1)
                    assert np.array_equal(got_next, ref[t + 1]), f"[{label}] frame {t+1} after seek mismatch"
            assert rdr.fast_seeks >= 1, f"[{label}] expected fast_seeks >= 1, got {rdr.fast_seeks}"
        finally:
            rdr.close()
        assert rdr._proc is None and rdr._reader_thread is None


def test_long_preview_seek_with_split_speed_and_av_offset_matches_full_render(tmp_path: Path) -> None:
    """Preview random/reverse seeks across split + 1.5x speed + audio pulse must match full render & AV sync."""
    src = tmp_path / "av_pulse_12s.mp4"
    # 12s H.264/AAC with 880Hz pulse at 9.5s..9.7s
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=30:duration=12",
            "-f", "lavfi", "-i", "aevalsrc=if(between(t\\,9.5\\,9.7)\\,0.65*sin(2*PI*880*t)\\,0):s=48000:c=stereo:d=12",
            "-c:v", "libx264", "-preset", "fast", "-bf", "2", "-g", "60", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k",
            str(src),
        ],
        check=True,
    )
    proj = create_empty_project("seek-split-speed", width=160, height=90, fps_num=30, fps_den=1)
    apply_commands(
        proj,
        [
            {"op": "add_asset", "id": "v1", "kind": "video", "path": str(src)},
            {"op": "add_track", "id": "tv", "kind": "video", "z_index": 0},
            {"op": "add_clip", "track_id": "tv", "clip": {"id": "c1", "asset_id": "v1", "timeline_start": 0, "duration": 240, "source_in": 0, "source_out": 360, "speed": 1.5}},
            {"op": "split_clip", "clip_id": "c1", "at_timeline_frame": 120, "new_clip_id": "c2"},
        ],
    )
    # At speed 1.5x, source 9.5s..9.7s appears at timeline 9.5/1.5 = 6.333s (frame 190..194)
    eng = FrehmEngine()
    with RealtimePreviewSession(proj, scale=1.0, backend="cpu") as sess:
        for f in [190, 239, 0, 120, 119, 192, 60]:
            pkt = sess.seek(f)
            ref_rgb = eng.render_frame(proj, f, scale=1.0, backend="cpu")
            assert np.array_equal(pkt.rgb24, ref_rgb), f"Preview seek frame {f} diverged from render_frame"
        # Audio around 6.333s (sample 304000) must contain strong 880Hz pulse; around 2.0s must be near silent
        pcm_pulse, sr, _ = sess.render_audio_pcm_f32(int(6.35 * 48000), 4800)
        pcm_quiet, _, _ = sess.render_audio_pcm_f32(int(2.0 * 48000), 4800)
        assert sr == 48000
        rms_pulse = float(np.sqrt(np.mean(pcm_pulse.astype(np.float64) ** 2)))
        rms_quiet = float(np.sqrt(np.mean(pcm_quiet.astype(np.float64) ** 2)))
        assert rms_pulse > 0.20, f"Expected strong pulse at speed-shifted 6.35s, got RMS={rms_pulse}"
        assert rms_quiet < 0.02, f"Expected silence at 2.0s, got RMS={rms_quiet}"

    # Verify zero orphan children after session close
    import os
    import psutil
    assert len(psutil.Process(os.getpid()).children(recursive=True)) == 0


def test_uncertain_fast_seek_preconditions_fall_back_safely_to_sequential(tmp_path: Path) -> None:
    """Unknown codec, non-monotonic VFR PTS, or invalid negative offset must return None (safe sequential fallback)."""
    dummy = tmp_path / "dummy.mp4"
    dummy.write_bytes(b"")
    r_unknown = SequentialFFmpegVideoReader(dummy, 160, 90, fps=Fraction(30, 1), video_codec="unknown_xyz")
    assert r_unknown._compute_fast_seek_sec(100) is None

    r_bad_vfr = SequentialFFmpegVideoReader(
        dummy, 160, 90, fps=Fraction(30, 1), video_codec="h264", is_vfr=True,
        vfr_pts_ticks=[0, 100, 100, 200], vfr_time_base=Fraction(1, 1000),
    )
    assert r_bad_vfr._compute_fast_seek_sec(2) is None  # non-monotonic tick

    r_bad_off = SequentialFFmpegVideoReader(
        dummy, 160, 90, fps=Fraction(30, 1), video_codec="h264", video_start_time_s=0.0, format_start_time_s=1.0
    )
    assert r_bad_off._compute_fast_seek_sec(100) is None

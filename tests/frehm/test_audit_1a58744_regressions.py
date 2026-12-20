"""Regression tests for 1a58744 independent audit findings:
1) WAV header-only probing (exact channel count, zero full-WAV decode across inspect/edit/preview/render, bounded RSS on 30-min WAV).
2) Signed stream start-time offset AV sync (audio starts later than video -> insert leading silence; video starts later -> seek audio),
   including split invariance, partial preview, trim, speed, fades, and 2-second streaming block boundary equivalence.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import wave
from pathlib import Path

import numpy as np
import pytest

from frehm.commands import apply_commands
from frehm.engine import FrehmEngine, RenderOptions
from frehm.media_io import (
    FFmpegMediaIO,
    InMemoryMediaIO,
    RawCaptureSink,
    WavAudioIO,
)
from frehm.model import Project, create_empty_project


def _write_tone_wav(
    path: Path,
    *,
    duration_s: float,
    sample_rate: int = 48000,
    channels: int = 1,
    tones: list[tuple[float, float, float, float]] | None = None,
) -> Path:
    """Write a PCM s16le WAV cleanly in 1-second chunks so even 30-min WAVs write quickly in bounded RAM."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tones = tones or []
    total_frames = int(round(duration_s * sample_rate))
    chunk_frames = sample_rate  # 1 second per chunk
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        written = 0
        while written < total_frames:
            n = min(chunk_frames, total_frames - written)
            t0 = written / float(sample_rate)
            t1 = (written + n) / float(sample_rate)
            active = [tn for tn in tones if tn[1] > t0 and tn[0] < t1]
            if not active:
                wf.writeframes(bytes(n * channels * 2))
            else:
                ts = (np.arange(written, written + n, dtype=np.float64)) / float(sample_rate)
                sig = np.zeros(n, dtype=np.float64)
                for s0, s1, freq, amp in active:
                    m = (ts >= s0) & (ts < s1)
                    if np.any(m):
                        sig[m] += amp * np.sin(2.0 * np.pi * freq * (ts[m] - s0))
                i16 = np.clip(np.rint(sig * 32767.0), -32768, 32767).astype("<i2")
                if channels == 2:
                    i16 = np.ascontiguousarray(np.stack([i16, i16], axis=1))
                wf.writeframes(i16.tobytes())
            written += n
    return path


def _make_offset_mkv(
    out_mkv: Path,
    *,
    video_start_s: float,
    audio_start_s: float,
    duration_s: float = 3.0,
    fps: int = 30,
    tones: list[tuple[float, float, float, float]] | None = None,
) -> Path:
    """Create a lossless FFV1 + PCM s16le MKV with explicit video and audio stream start times."""
    tones = tones if tones is not None else [(0.5, 0.7, 550.0, 0.5)]
    wav_path = out_mkv.with_suffix(".src_audio.wav")
    _write_tone_wav(wav_path, duration_s=duration_s, sample_rate=48000, channels=1, tones=tones)
    cmd = [
        "ffmpeg",
        "-y",
        "-nostdin",
        "-v",
        "error",
    ]
    if video_start_s != 0.0:
        cmd.extend(["-itsoffset", f"{video_start_s:.6f}"])
    cmd.extend(["-f", "lavfi", "-i", f"testsrc2=size=160x90:rate={fps}:duration={duration_s:.6f}"])
    if audio_start_s != 0.0:
        cmd.extend(["-itsoffset", f"{audio_start_s:.6f}"])
    cmd.extend([
        "-i",
        str(wav_path),
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        "-c:v",
        "ffv1",
        "-level",
        "3",
        "-c:a",
        "pcm_s16le",
        str(out_mkv),
    ])
    subprocess.run(cmd, check=True)
    wav_path.unlink(missing_ok=True)
    return out_mkv


def _decode_media_pcm_f64(media_path: Path, sample_rate: int = 48000) -> np.ndarray:
    cmd = [
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        "-i",
        str(media_path),
        "-map",
        "0:a:0",
        "-f",
        "s16le",
        "-acodec",
        "pcm_s16le",
        "-ac",
        "2",
        "-ar",
        str(sample_rate),
        "-",
    ]
    res = subprocess.run(cmd, capture_output=True, check=True)
    arr = np.frombuffer(res.stdout, dtype="<i2").reshape(-1, 2).astype(np.float64) / 32768.0
    return arr


def _find_tone_windows(pcm: np.ndarray, sample_rate: int = 48000, threshold: float = 0.05) -> list[tuple[float, float]]:
    """Return contiguous (start_s, end_s) intervals where |pcm| exceeds threshold (gap > 20ms splits windows)."""
    mono = np.max(np.abs(pcm), axis=1) if pcm.ndim == 2 else np.abs(pcm)
    idx = np.where(mono > threshold)[0]
    if idx.size == 0:
        return []
    gap_samples = int(0.02 * sample_rate)
    splits = np.where(np.diff(idx) > gap_samples)[0]
    starts = np.concatenate([[idx[0]], idx[splits + 1]])
    ends = np.concatenate([idx[splits], [idx[-1]]])
    return [(float(s) / sample_rate, float(e + 1) / sample_rate) for s, e in zip(starts, ends)]


def _make_simple_video_project(mkv_path: Path, *, duration_frames: int = 60, source_in: int = 0, source_out: int | None = 60) -> Project:
    proj = create_empty_project(width=160, height=90, fps_num=30, fps_den=1, project_id="offset-test")
    clip_obj: dict[str, object] = {
        "id": "c1",
        "asset_id": "src",
        "timeline_start": 0,
        "duration": duration_frames,
        "source_in": source_in,
    }
    if source_out is not None:
        clip_obj["source_out"] = source_out
    apply_commands(
        proj,
        [
            {"op": "add_asset", "id": "src", "kind": "video", "path": str(mkv_path)},
            {"op": "add_track", "id": "v0", "kind": "video"},
            {"op": "add_clip", "track_id": "v0", "clip": clip_obj},
        ],
    )
    return proj


# ---------------------------------------------------------------------------
# Item 1: WAV header-only probe, exact channel count, zero full-WAV decode, bounded RSS
# ---------------------------------------------------------------------------


def test_wav_probe_header_mono_and_stereo_without_full_decode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mono_wav = _write_tone_wav(tmp_path / "mono.wav", duration_s=5.0, sample_rate=48000, channels=1, tones=[(0.0, 1.0, 440.0, 0.4)])
    stereo_wav = _write_tone_wav(tmp_path / "stereo.wav", duration_s=3.0, sample_rate=44100, channels=2, tones=[(0.0, 1.0, 440.0, 0.4)])

    def _forbid_full_read(*args: object, **kwargs: object) -> None:
        raise AssertionError("WavAudioIO.read_stereo_f64 must NOT be called during probe or range read")

    monkeypatch.setattr(WavAudioIO, "read_stereo_f64", staticmethod(_forbid_full_read))

    ff_io = FFmpegMediaIO()
    p_mono = ff_io.probe_media(mono_wav)
    assert p_mono.kind == "audio"
    assert p_mono.has_audio is True
    assert p_mono.audio_channels == 1
    assert p_mono.audio_sample_rate == 48000
    assert p_mono.duration_s == pytest.approx(5.0, abs=1e-4)

    p_stereo = ff_io.probe_media(stereo_wav)
    assert p_stereo.audio_channels == 2
    assert p_stereo.audio_sample_rate == 44100
    assert p_stereo.duration_s == pytest.approx(3.0, abs=1e-4)

    mem_io = InMemoryMediaIO()
    pm_mono = mem_io.probe_media(mono_wav)
    assert pm_mono.audio_channels == 1
    assert pm_mono.audio_sample_rate == 48000
    assert pm_mono.duration_s == pytest.approx(5.0, abs=1e-4)

    # InMemoryMediaIO local .wav range read must also avoid full read_stereo_f64 / read_audio_pcm
    def _forbid_mem_full(self: InMemoryMediaIO, *args: object, **kwargs: object) -> None:
        raise AssertionError("InMemoryMediaIO.read_audio_pcm must NOT be called for local .wav range reads")

    monkeypatch.setattr(InMemoryMediaIO, "read_audio_pcm", _forbid_mem_full)
    seg = mem_io.read_audio_pcm_range(mono_wav, start_sec=0.5, duration_sec=0.25, sample_rate=48000)
    assert seg.shape == (12000, 2)
    assert float(np.max(np.abs(seg))) > 0.2


def test_no_full_wav_decode_in_inspect_edit_preview_and_render(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    vid_mkv = _make_offset_mkv(tmp_path / "clip.mkv", video_start_s=0.0, audio_start_s=0.0, duration_s=2.0)
    bgm_wav = _write_tone_wav(tmp_path / "bgm_mono.wav", duration_s=10.0, sample_rate=48000, channels=1, tones=[(0.0, 4.0, 330.0, 0.4)])

    def _forbid_full_read(*args: object, **kwargs: object) -> None:
        raise AssertionError("Full WAV decode via WavAudioIO.read_stereo_f64 is forbidden")

    monkeypatch.setattr(WavAudioIO, "read_stereo_f64", staticmethod(_forbid_full_read))

    engine = FrehmEngine()
    # 1. inspect
    insp = engine.inspect_media(bgm_wav)
    assert insp["audio_channels"] == 1
    assert insp["duration_s"] == pytest.approx(10.0, abs=1e-4)

    # 2. edit
    proj = create_empty_project(width=160, height=90, fps_num=30, fps_den=1, project_id="no-full-wav")
    apply_commands(
        proj,
        [
            {"op": "add_asset", "id": "v", "kind": "video", "path": str(vid_mkv)},
            {"op": "add_asset", "id": "bgm", "kind": "audio", "path": str(bgm_wav)},
            {"op": "add_track", "id": "v0", "kind": "video"},
            {"op": "add_track", "id": "a0", "kind": "audio"},
            {"op": "add_clip", "track_id": "v0", "clip": {"id": "c1", "asset_id": "v", "timeline_start": 0, "duration": 60, "source_in": 0, "source_out": 60, "audio_muted": True}},
            {"op": "add_clip", "track_id": "a0", "clip": {"id": "b1", "asset_id": "bgm", "timeline_start": 0, "duration": 60, "source_in": 0, "gain_db": -6.0}},
        ],
    )
    # 3. preview (PNG frame + partial MP4)
    p_png = engine.render_preview(proj, tmp_path / "prev.png", frame_index=15, scale=0.5)
    assert p_png["ok"] is True
    p_mp4 = engine.render_preview(proj, tmp_path / "prev.mp4", start_frame=0, end_frame=30, scale=0.5)
    assert p_mp4["ok"] is True
    # 4. full render
    res = engine.render(proj, tmp_path / "out.mp4", options=RenderOptions(preset="ultrafast", crf=23))
    assert res.ok is True
    assert res.has_audio is True
    pcm = _decode_media_pcm_f64(tmp_path / "out.mp4")
    assert float(np.max(np.abs(pcm))) > 0.1


def test_30min_mono_wav_trimmed_to_4s_has_bounded_rss_vs_short_wav(tmp_path: Path) -> None:
    """Real 30-minute 48kHz mono WAV (172.8 MB) trimmed to 4s at 720p must NOT spike RSS to ~2 GB."""
    vid_mp4 = tmp_path / "src_24fps.mp4"
    subprocess.run(
        [
            "ffmpeg", "-y", "-nostdin", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=size=384x216:rate=24:duration=6",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=6",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-ac", "1", "-ar", "48000",
            str(vid_mp4),
        ],
        check=True,
    )
    long_wav = _write_tone_wav(
        tmp_path / "bgm_30min.wav",
        duration_s=1800.0,
        sample_rate=48000,
        channels=1,
        tones=[(0.0, 5.0, 261.63, 0.35)],
    )
    short_wav = _write_tone_wav(
        tmp_path / "bgm_5s.wav",
        duration_s=5.0,
        sample_rate=48000,
        channels=1,
        tones=[(0.0, 5.0, 261.63, 0.35)],
    )

    def _run_case(wav_path: Path, tag: str) -> dict[str, object]:
        proj_p = tmp_path / f"{tag}.json"
        out_p = tmp_path / f"{tag}.mp4"
        cmds = [
            {"op": "add_asset", "id": "v", "kind": "video", "path": str(vid_mp4)},
            {"op": "add_asset", "id": "bgm", "kind": "audio", "path": str(wav_path)},
            {"op": "add_track", "id": "v0", "kind": "video"},
            {"op": "add_track", "id": "a0", "kind": "audio"},
            {"op": "add_clip", "track_id": "v0", "clip": {"id": "c1", "asset_id": "v", "timeline_start": 0, "duration": 120, "source_in": [1, 1], "source_out": [5, 1]}},
            {"op": "add_clip", "track_id": "a0", "clip": {"id": "b1", "asset_id": "bgm", "timeline_start": 0, "duration": 120, "source_in": 0, "gain_db": -12.0, "fade_in_ms": 200, "fade_out_ms": 300}},
        ]
        subprocess.run([sys.executable, "-c", "import sys; from frehm.cli import main; sys.exit(main())", "init", str(proj_p), "--width", "1280", "--height", "720", "--fps", "30/1"], check=True, capture_output=True)
        subprocess.run([sys.executable, "-c", "import sys; from frehm.cli import main; sys.exit(main())", "edit", str(proj_p), "--commands", json.dumps(cmds)], check=True, capture_output=True)
        r = subprocess.run([sys.executable, "-c", "import sys; from frehm.cli import main; sys.exit(main())", "render", str(proj_p), "--output", str(out_p), "--preset", "ultrafast"], check=True, capture_output=True, text=True)
        return json.loads(r.stdout)

    short_res = _run_case(short_wav, "short")
    long_res = _run_case(long_wav, "long30m")

    assert long_res["ok"] is True
    assert long_res["width"] == 1280 and long_res["height"] == 720
    assert long_res["frames_rendered"] == 120
    assert long_res["has_audio"] is True
    # Bounded RSS: must stay far below the 2168 MB full-decode spike and close to short WAV
    assert float(long_res["peak_rss_mb"]) < 350.0, f"30-min WAV RSS spiked: {long_res['peak_rss_mb']} MB"
    assert abs(float(long_res["peak_rss_mb"]) - float(short_res["peak_rss_mb"])) < 120.0

    pcm_long = _decode_media_pcm_f64(tmp_path / "long30m.mp4")
    assert pcm_long.shape[0] >= int(3.9 * 48000)
    assert float(np.max(np.abs(pcm_long))) > 0.1


# ---------------------------------------------------------------------------
# Item 2: Signed stream start-time offset AV sync (a.mkv / v.mkv / both_shifted)
# ---------------------------------------------------------------------------


def test_stream_start_offset_audio_later_and_video_later_and_both_shifted(tmp_path: Path) -> None:
    a_mkv = _make_offset_mkv(tmp_path / "a.mkv", video_start_s=0.0, audio_start_s=0.4, duration_s=3.0)
    v_mkv = _make_offset_mkv(tmp_path / "v.mkv", video_start_s=0.4, audio_start_s=0.0, duration_s=3.0)
    both_mkv = _make_offset_mkv(tmp_path / "both.mkv", video_start_s=0.5, audio_start_s=0.9, duration_s=3.0)

    engine = FrehmEngine()

    for label, mkv, exp_start, exp_end in [
        ("a_audio_later", a_mkv, 0.9, 1.1),
        ("v_video_later", v_mkv, 0.1, 0.3),
        ("both_shifted", both_mkv, 0.9, 1.1),
    ]:
        proj = _make_simple_video_project(mkv, duration_frames=60, source_in=0, source_out=60)
        out_mkv = tmp_path / f"{label}.mkv"
        res = engine.render(proj, out_mkv, options=RenderOptions(lossless=True, pixel_format="bgr0"))
        assert res.ok is True
        pcm = _decode_media_pcm_f64(out_mkv)
        wins = _find_tone_windows(pcm)
        assert len(wins) == 1, f"{label}: expected 1 tone window, got {wins}"
        t0, t1 = wins[0]
        assert abs(t0 - exp_start) < 0.005, f"{label}: onset {t0:.6f}s != expected {exp_start:.3f}s"
        assert abs(t1 - exp_end) < 0.005, f"{label}: offset {t1:.6f}s != expected {exp_end:.3f}s"


def test_offset_sync_split_invariance_before_at_and_inside_tone(tmp_path: Path) -> None:
    a_mkv = _make_offset_mkv(tmp_path / "a.mkv", video_start_s=0.0, audio_start_s=0.4, duration_s=3.0)
    v_mkv = _make_offset_mkv(tmp_path / "v.mkv", video_start_s=0.4, audio_start_s=0.0, duration_s=3.0)
    engine = FrehmEngine()

    # Reference unsplit renders (with audio fade-in to test split-invariant fade offset alignment too!)
    for name, mkv, split_frames in [
        ("a", a_mkv, [6, 12, 30]),  # 0.2s (in silence), 0.4s (at audio start), 1.0s (mid-tone!)
        ("v", v_mkv, [6, 15]),       # 0.2s (mid-tone!), 0.5s (after tone)
    ]:
        ref_proj = _make_simple_video_project(mkv, duration_frames=60, source_in=0, source_out=60)
        ref_proj.tracks[0]["clips"][0]["audio_fade_in_ms"] = 1000.0
        ref_out = tmp_path / f"{name}_ref.mkv"
        engine.render(ref_proj, ref_out, options=RenderOptions(lossless=True, pixel_format="bgr0"))
        ref_pcm = _decode_media_pcm_f64(ref_out)

        for sf in split_frames:
            sp_proj = _make_simple_video_project(mkv, duration_frames=60, source_in=0, source_out=60)
            sp_proj.tracks[0]["clips"][0]["audio_fade_in_ms"] = 1000.0
            apply_commands(sp_proj, [{"op": "split_clip", "clip_id": "c1", "at_timeline_frame": sf, "new_clip_id": "c2"}])
            sp_out = tmp_path / f"{name}_split_{sf}.mkv"
            engine.render(sp_proj, sp_out, options=RenderOptions(lossless=True, pixel_format="bgr0"))
            sp_pcm = _decode_media_pcm_f64(sp_out)

            n = min(ref_pcm.shape[0], sp_pcm.shape[0])
            assert abs(ref_pcm.shape[0] - sp_pcm.shape[0]) <= 2
            max_diff = float(np.max(np.abs(ref_pcm[:n] - sp_pcm[:n])))
            assert max_diff <= 2.0 / 32768.0, f"{name} split@{sf}: max PCM diff {max_diff} exceeds 2 LSB"


def test_offset_sync_2s_block_boundary_and_partial_preview_equivalence(tmp_path: Path) -> None:
    """Tone straddling the 2.0s streaming audio block boundary + partial previews must match full render."""
    # Audio stream tones: [0.5..0.7s] -> timeline [0.9..1.1s] (Block 0),
    # and [1.5..1.7s] -> timeline [1.9..2.1s] (STRADDLES 2.0s streaming block boundary!).
    a_mkv = _make_offset_mkv(
        tmp_path / "a_block.mkv",
        video_start_s=0.0,
        audio_start_s=0.4,
        duration_s=3.0,
        tones=[(0.5, 0.7, 550.0, 0.5), (1.5, 1.7, 660.0, 0.5)],
    )
    engine = FrehmEngine()
    proj = _make_simple_video_project(a_mkv, duration_frames=90, source_in=0, source_out=90)

    full_mkv = tmp_path / "full_3s.mkv"
    engine.render(proj, full_mkv, options=RenderOptions(lossless=True, pixel_format="bgr0"))
    full_pcm = _decode_media_pcm_f64(full_mkv)
    wins = _find_tone_windows(full_pcm)
    assert len(wins) == 2, f"Expected 2 contiguous tone windows (including unbroken 1.9..2.1s across 2s block), got {wins}"
    assert abs(wins[0][0] - 0.9) < 0.005 and abs(wins[0][1] - 1.1) < 0.005
    assert abs(wins[1][0] - 1.9) < 0.005 and abs(wins[1][1] - 2.1) < 0.005

    # Compare render_raw() against streaming render
    sink = RawCaptureSink()
    engine.render_raw(proj, sink)
    assert sink.audio_pcm is not None
    raw_f64 = sink.audio_pcm.astype(np.float64) / 32768.0
    n_raw = min(full_pcm.shape[0], raw_f64.shape[0])
    assert float(np.max(np.abs(full_pcm[:n_raw] - raw_f64[:n_raw]))) <= 2.0 / 32768.0

    # Partial renders: (1) entirely in leading silence, (2) starting inside silence, (3) starting after audio start & crossing 2s block
    for sf, ef in [(0, 10), (6, 60), (18, 75)]:
        part_mkv = tmp_path / f"part_{sf}_{ef}.mkv"
        engine.render(proj, part_mkv, options=RenderOptions(lossless=True, pixel_format="bgr0", start_frame=sf, end_frame=ef))
        part_pcm = _decode_media_pcm_f64(part_mkv)
        s0 = int(round((sf / 30.0) * 48000))
        s1 = int(round((ef / 30.0) * 48000))
        ref_slice = full_pcm[s0:s1]
        n = min(ref_slice.shape[0], part_pcm.shape[0])
        assert abs(ref_slice.shape[0] - part_pcm.shape[0]) <= 2
        max_diff = float(np.max(np.abs(ref_slice[:n] - part_pcm[:n])))
        assert max_diff <= 2.0 / 32768.0, f"partial [{sf},{ef}): max PCM diff {max_diff}"


def test_offset_sync_trim_and_speed(tmp_path: Path) -> None:
    a_mkv = _make_offset_mkv(tmp_path / "a.mkv", video_start_s=0.0, audio_start_s=0.4, duration_s=3.0)
    v_mkv = _make_offset_mkv(tmp_path / "v.mkv", video_start_s=0.4, audio_start_s=0.0, duration_s=3.0)
    engine = FrehmEngine()

    # 1. Trim a.mkv: source_in=6 (0.2s, still before 0.4s audio start) -> tone at 0.7..0.9s
    p_trim1 = _make_simple_video_project(a_mkv, duration_frames=60, source_in=0, source_out=60)
    apply_commands(p_trim1, [{"op": "trim_clip", "clip_id": "c1", "source_in": 6, "source_out": 60}])
    out1 = tmp_path / "trim1.mkv"
    engine.render(p_trim1, out1, options=RenderOptions(lossless=True, pixel_format="bgr0"))
    w1 = _find_tone_windows(_decode_media_pcm_f64(out1))
    assert len(w1) == 1 and abs(w1[0][0] - 0.7) < 0.005 and abs(w1[0][1] - 0.9) < 0.005

    # 2. Trim a.mkv: source_in=15 (0.5s, past 0.4s audio start), source_out=30 (1.0s, cuts mid-tone!) -> tone at 0.4..0.5s
    p_trim2 = _make_simple_video_project(a_mkv, duration_frames=60, source_in=0, source_out=60)
    apply_commands(p_trim2, [{"op": "trim_clip", "clip_id": "c1", "source_in": 15, "source_out": 30}])
    out2 = tmp_path / "trim2.mkv"
    engine.render(p_trim2, out2, options=RenderOptions(lossless=True, pixel_format="bgr0"))
    w2 = _find_tone_windows(_decode_media_pcm_f64(out2))
    assert len(w2) == 1 and abs(w2[0][0] - 0.4) < 0.005 and abs(w2[0][1] - 0.5) < 0.005

    # 3. Speed 2.0x on a.mkv: container 0.9..1.1s -> timeline 0.45..0.55s
    p_spd_a = _make_simple_video_project(a_mkv, duration_frames=60, source_in=0, source_out=60)
    apply_commands(p_spd_a, [{"op": "set_speed", "clip_id": "c1", "speed": 2.0}])
    out_sa = tmp_path / "spd_a.mkv"
    engine.render(p_spd_a, out_sa, options=RenderOptions(lossless=True, pixel_format="bgr0"))
    w_sa = _find_tone_windows(_decode_media_pcm_f64(out_sa))
    assert len(w_sa) == 1 and abs(w_sa[0][0] - 0.45) < 0.005 and abs(w_sa[0][1] - 0.55) < 0.005

    # 4. Speed 0.5x on v.mkv: container 0.5..0.7s relative to v_start=0.4 (0.1..0.3s) -> timeline 0.2..0.6s
    p_spd_v = _make_simple_video_project(v_mkv, duration_frames=60, source_in=0, source_out=60)
    apply_commands(p_spd_v, [{"op": "set_speed", "clip_id": "c1", "speed": 0.5}])
    out_sv = tmp_path / "spd_v.mkv"
    engine.render(p_spd_v, out_sv, options=RenderOptions(lossless=True, pixel_format="bgr0"))
    w_sv = _find_tone_windows(_decode_media_pcm_f64(out_sv))
    assert len(w_sv) == 1 and abs(w_sv[0][0] - 0.2) < 0.005 and abs(w_sv[0][1] - 0.6) < 0.005

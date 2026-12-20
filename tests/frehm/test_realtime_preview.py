"""Phase 4 & Audit Item 1 tests: real-time timeline video+audio preview:
- Play/pause/seek/step/live-edit/cancel/export equivalence
- Non-overlapping presented/late/dropped/underrun & real playback-clock A/V sync telemetry
- Zero per-frame subprocess spawns (bounded audio block cache & reuse)
- Separate H.264/AAC, split, speed, delayed audio offset, block boundary, 29.97fps (30000/1001)
- HTTP raw RGBA + Float32 PCM API, session token/Host/Origin security guards, interactive CLI
- Out-of-range preview frame/range rejection (`FREHM_E_INVALID_RANGE`)
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import numpy as np
import pytest

from frehm.commands import apply_commands, load_project, save_project
from frehm.engine import FrehmEngine
from frehm.errors import FrehmError
from frehm.media_io import InMemoryAudioSource, InMemoryFrameSource, InMemoryMediaIO, PngImageIO, RawCaptureSink, WavAudioIO
from frehm.model import create_empty_project
from frehm.native.metal import metal_gpu_info
from frehm.preview_player import PreviewFramePacket, RealtimePreviewSession, create_live_preview_http_server


def _build_inmem_av_project() -> tuple[object, InMemoryMediaIO]:
    frames = []
    for i in range(60):
        arr = np.zeros((180, 320, 3), dtype=np.uint8)
        arr[:, :, 0] = (i * 4) % 256
        arr[:, :, 1] = 80
        arr[:, :, 2] = 160
        frames.append(arr)
    sr = 48000
    t = np.arange(sr * 2, dtype=np.float64) / sr
    tone = (0.4 * np.sin(2.0 * np.pi * 440.0 * t)).astype(np.float64)
    bgm = np.stack([tone, tone], axis=1)
    ov = np.full((50, 80, 4), [240, 200, 40, 200], dtype=np.uint8)
    io = InMemoryMediaIO(
        videos={"mem://v.raw": InMemoryFrameSource(frames)},
        images={"mem://ov.png": ov},
        audios={"mem://bgm.wav": InMemoryAudioSource(bgm, sample_rate=sr)},
    )
    proj = create_empty_project("rt-preview", width=320, height=180, fps_num=30, fps_den=1)
    apply_commands(
        proj,
        [
            {"op": "add_asset", "id": "v", "kind": "video", "path": "mem://v.raw"},
            {"op": "add_asset", "id": "ov", "kind": "image", "path": "mem://ov.png"},
            {"op": "add_asset", "id": "bgm", "kind": "audio", "path": "mem://bgm.wav"},
            {"op": "add_track", "id": "tv", "kind": "video", "z_index": 0},
            {"op": "add_track", "id": "ti", "kind": "image", "z_index": 2},
            {"op": "add_track", "id": "ts", "kind": "subtitle", "z_index": 5},
            {"op": "add_track", "id": "ta", "kind": "audio", "z_index": 0},
            {"op": "add_clip", "track_id": "tv", "clip": {"id": "c1", "asset_id": "v", "timeline_start": 0, "duration": 60, "source_in": 0, "source_out": 60}},
            {"op": "add_image", "track_id": "ti", "clip": {"id": "i1", "asset_id": "ov", "timeline_start": 0, "duration": 60, "x": 30, "y": 20, "width": 80, "height": 50}},
            {"op": "add_subtitle", "track_id": "ts", "clip": {"id": "s1", "text": "원본 자막", "timeline_start": 0, "duration": 60, "x": 160, "y": 145, "anchor": "center", "font_size": 20}},
            {"op": "add_audio", "track_id": "ta", "clip": {"id": "a1", "asset_id": "bgm", "timeline_start": 0, "duration": 60, "gain_db": -6.0}},
        ],
        expected_revision=0,
    )
    return proj, io


def test_realtime_session_play_pause_seek_step_live_edit_cancel_and_export_equivalence() -> None:
    proj, io = _build_inmem_av_project()
    eng = FrehmEngine(media_io=io)

    ref_sink = RawCaptureSink()
    eng.render_raw(proj, ref_sink, backend="cpu")

    with RealtimePreviewSession(proj, engine=eng, scale=1.0, backend="cpu") as sess:
        for f in (0, 15, 45, 59, 10):
            pkt = sess.seek(f)
            assert pkt.frame_index == f
            assert pkt.audio_pcm_i16.shape == (1600, 2)
            assert abs(pkt.pts_s - pkt.audio_pts_s) < 1e-4
            assert int(np.max(np.abs(pkt.rgb24.astype(np.int16) - ref_sink.frames[f].astype(np.int16)))) == 0
            a_ref = ref_sink.audio_pcm[f * 1600 : (f + 1) * 1600]
            assert int(np.max(np.abs(pkt.audio_pcm_i16.astype(np.int32) - a_ref.astype(np.int32)))) <= 2

        pkt_fwd = sess.step(+1)
        assert pkt_fwd.frame_index == 11
        pkt_bwd = sess.step(-2)
        assert pkt_bwd.frame_index == 9

        before_rgb = pkt_bwd.rgb24.copy()
        eres, after_pkt = sess.apply_live_edit(
            [{"op": "edit_subtitle", "clip_id": "s1", "text": "실시간 변경 완료!"}],
            expected_revision=proj.revision,
        )
        assert eres["revision"] == proj.revision
        assert after_pkt.frame_index == 9
        assert after_pkt.generation == 2
        assert not np.array_equal(before_rgb, after_pkt.rgb24), "Live edit did not update composed frame"
        exp_after = eng.render_frame(proj, 9, backend="cpu")
        assert int(np.max(np.abs(after_pkt.rgb24.astype(np.int16) - exp_after.astype(np.int16)))) == 0

        collected: list[PreviewFramePacket] = []
        play_res = sess.play_range(start_frame=0, end_frame=15, realtime_pace=True, on_packet=collected.append)
        assert play_res["ok"] is True
        assert play_res["frames_scheduled"] == 15
        assert play_res["frames_presented"] + play_res["dropped_frames"] == 15
        assert play_res["frames_presented"] == play_res["on_time_frames"] + play_res["late_frames"]
        assert play_res["dropped_frames"] == 0
        assert play_res["audio_underruns"] == 0
        assert play_res["timeline_pts_delta_max_ms"] < 0.1
        assert play_res["max_av_sync_error_ms"] < 30.0
        assert len(collected) == 15

        sess.seek(0)
        sess.start_async(realtime_pace=True)
        time.sleep(0.08)
        st_cancelled = sess.cancel()
        assert st_cancelled["state"] == "stopped"
        assert st_cancelled["first_frame_ms"] is not None
        assert st_cancelled["seek_latency_median_ms"] is not None
        assert st_cancelled["live_edit_reflect_median_ms"] is not None


def test_live_preview_http_server_and_interactive_cli(tmp_path: Path) -> None:
    proj, io = _build_inmem_av_project()
    eng = FrehmEngine(media_io=io)
    with RealtimePreviewSession(proj, engine=eng, scale=0.5, backend="cpu") as sess:
        srv = create_live_preview_http_server(sess, host="127.0.0.1", port=0)
        tok = srv.session_token
        hdrs = {"X-Frehm-Token": tok}
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            # Unauthorized request without token MUST be rejected with 403
            with pytest.raises(urllib.error.HTTPError) as ue:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=3.0)
            assert ue.value.code == 403

            # Root HTML loads without token and includes Korean Web Audio player
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=3.0) as r:
                html = r.read().decode("utf-8")
                assert "AudioContext" in html and "Frehm 실시간 A/V 타임라인 프리뷰" in html

            with urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/api/state", headers=hdrs), timeout=3.0) as r:
                st = json.loads(r.read().decode("utf-8"))
                assert st["ok"] is True and st["total_frames"] == 60 and st["has_audio"] is True

            # Fast raw RGBA endpoint
            with urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/api/frame.rgba?f=12", headers=hdrs), timeout=3.0) as r:
                rgba_bytes = r.read()
                w, h = int(r.headers["X-Frehm-Width"]), int(r.headers["X-Frehm-Height"])
                assert len(rgba_bytes) == w * h * 4
                assert r.headers.get("X-Frehm-Frame") == "12"
                assert r.headers.get("X-Frehm-Gen") == "1"

            # Real-time PCM Float32 endpoint
            with urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/api/audio.pcm?start_sample=0&samples=4800", headers=hdrs), timeout=3.0) as r:
                pcm_bytes = r.read()
                arr = np.frombuffer(pcm_bytes, dtype="<f4")
                assert arr.shape == (4800 * 2,)
                assert float(np.sqrt(np.mean(arr ** 2))) > 0.05

            # Legacy PNG endpoint still works
            with urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/api/frame.png?f=12", headers=hdrs), timeout=3.0) as r:
                png_bytes = r.read()
                assert png_bytes[:8] == b"\x89PNG\r\n\x1a\n"

            req_seek = urllib.request.Request(f"http://127.0.0.1:{port}/api/seek?f=25", headers=hdrs, method="POST")
            with urllib.request.urlopen(req_seek, timeout=3.0) as r:
                assert json.loads(r.read().decode("utf-8"))["current_frame"] == 25

            req_edit = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/edit",
                data=json.dumps([{"op": "edit_subtitle", "clip_id": "s1", "text": "웹라이브"}]).encode("utf-8"),
                headers={**hdrs, "Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req_edit, timeout=3.0) as r:
                er = json.loads(r.read().decode("utf-8"))
                assert er["ok"] is True and er["generation"] == 2
        finally:
            srv.shutdown()
            srv.server_close()

    # Interactive CLI test on a real file-backed project
    png = tmp_path / "ov.png"
    PngImageIO.write_rgba(png, np.full((40, 60, 4), [200, 50, 50, 220], dtype=np.uint8))
    p_path = tmp_path / "p.json"
    pf = create_empty_project("cli-play", width=160, height=90, fps_num=30, fps_den=1)
    apply_commands(
        pf,
        [
            {"op": "add_asset", "id": "ov", "kind": "image", "path": str(png)},
            {"op": "add_track", "id": "ti", "kind": "image"},
            {"op": "add_image", "track_id": "ti", "clip": {"id": "i1", "asset_id": "ov", "timeline_start": 0, "duration": 20, "x": 10, "y": 10, "width": 60, "height": 40}},
        ],
        expected_revision=0,
    )
    save_project(pf, p_path)

    stdin_cmds = "\n".join([
        json.dumps({"action": "seek", "frame": 5}),
        json.dumps({"action": "step", "delta": 1}),
        json.dumps({"action": "play", "start_frame": 0, "end_frame": 6, "realtime_pace": False}),
        json.dumps({"action": "quit"}),
    ]) + "\n"
    r = subprocess.run(
        [sys.executable, "-m", "frehm", "play", str(p_path), "--interactive", "--backend", "cpu"],
        input=stdin_cmds,
        capture_output=True,
        text=True,
        check=True,
    )
    lines = [json.loads(ln) for ln in r.stdout.strip().splitlines() if ln.strip()]
    assert lines[0]["frame_index"] == 5
    assert lines[1]["frame_index"] == 6
    assert lines[2]["frames_presented"] == 6


def test_h264_aac_split_speed_delayed_audio_block_boundary_and_2997fps_preview(tmp_path: Path) -> None:
    """Verify real H.264/AAC playback with 29.97fps (30000/1001), split, speed 1.5x, delayed audio offset, and 1s/2s block boundaries."""
    # Generate 4s H.264/AAC MKV with audio delayed by +0.3s (stream offset) and clear 880Hz tone at 0.5..0.7s
    sr = 48000
    pcm = np.zeros((sr * 4, 2), dtype=np.float64)
    t = np.arange(int(0.2 * sr), dtype=np.float64) / sr
    tone = 0.5 * np.sin(2.0 * np.pi * 880.0 * t)
    pcm[int(0.5 * sr) : int(0.7 * sr), 0] = tone
    pcm[int(0.5 * sr) : int(0.7 * sr), 1] = tone
    wav = tmp_path / "sync.wav"
    WavAudioIO.write_stereo_i16(wav, np.clip(pcm * 32767.0, -32768, 32767).astype(np.int16), sample_rate=sr)

    src_mkv = tmp_path / "h264_aac_delayed.mkv"
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30000/1001:duration=4",
            "-itsoffset", "0.3", "-i", str(wav),
            "-c:v", "libx264", "-preset", "ultrafast", "-g", "30", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k",
            str(src_mkv),
        ],
        check=True,
    )

    proj = create_empty_project("p2997", width=640, height=360, fps_num=30000, fps_den=1001)
    apply_commands(
        proj,
        [
            {"op": "add_asset", "id": "v1", "kind": "video", "path": str(src_mkv)},
            {"op": "add_track", "id": "tv", "kind": "video", "z_index": 0},
            {"op": "add_clip", "track_id": "tv", "clip": {"id": "c1", "asset_id": "v1", "timeline_start": 0, "duration": 90, "source_in": 0, "source_out": 90}},
            {"op": "split_clip", "clip_id": "c1", "at_timeline_frame": 45, "new_clip_id": "c2"},
            {"op": "set_speed", "clip_id": "c2", "speed": "3/2"},
        ],
    )

    with RealtimePreviewSession(proj, scale=1.0, backend="cpu", audio_block_seconds=1.0) as sess:
        # Cross 1s (frame 30) and 2s (frame 60) block boundaries + 29.97fps fractional samples
        res = sess.play_range(start_frame=0, end_frame=sess.total_frames, realtime_pace=False)
        assert res["ok"] is True
        assert res["frames_presented"] == sess.total_frames
        assert res["dropped_frames"] == 0
        # Bounded audio block cache MUST reuse blocks instead of spawning per-frame ffmpeg!
        assert res["audio_blocks_computed"] <= 4
        assert res["audio_blocks_reused"] >= sess.total_frames - 4

        # Delayed audio (+0.3s) + tone at 0.5s => audible energy appears around 0.8s (frame 24..30), silence before 0.6s (frame 5)
        p_early = sess.seek(5)
        p_tone = sess.seek(26)
        rms_early = float(np.sqrt(np.mean((p_early.audio_pcm_i16.astype(np.float64) / 32768.0) ** 2)))
        rms_tone = float(np.sqrt(np.mean((p_tone.audio_pcm_i16.astype(np.float64) / 32768.0) ** 2)))
        assert rms_early < 0.01, f"Expected silence before delayed onset, got rms={rms_early}"
        assert rms_tone > 0.1, f"Expected tone at delayed onset (~0.85s), got rms={rms_tone}"

        # Backward seek and live edit cache invalidation
        p_back = sess.seek(10)
        assert p_back.frame_index == 10
        eres, p_ed = sess.apply_live_edit([{"op": "update_clip", "clip_id": "c1", "patch": {"audio_muted": True}}])
        assert p_ed.generation == 2
        p_muted = sess.seek(26)
        rms_muted = float(np.sqrt(np.mean((p_muted.audio_pcm_i16.astype(np.float64) / 32768.0) ** 2)))
        assert rms_muted < 1e-4, "Stale audio cache was not invalidated after live edit!"


def test_hd_720p_h264_aac_30fps_realtime_on_cpu_and_metal(tmp_path: Path) -> None:
    """Verify real 1280x720@30fps H.264/AAC + BGM + Korean subtitle achieves 30fps+ real-time on CPU (and Metal on macOS)."""
    vid = tmp_path / "hd720.mp4"
    bgm = tmp_path / "bgm.wav"
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30:duration=3",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=3",
            "-c:v", "libx264", "-preset", "ultrafast", "-g", "30", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", str(vid),
        ],
        check=True,
    )
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "sine=frequency=220:sample_rate=48000:duration=3",
            "-ac", "2", "-c:a", "pcm_s16le", str(bgm),
        ],
        check=True,
    )
    proj = create_empty_project("hd720-rt", width=1280, height=720, fps_num=30, fps_den=1)
    apply_commands(
        proj,
        [
            {"op": "add_asset", "id": "v", "kind": "video", "path": str(vid)},
            {"op": "add_asset", "id": "b", "kind": "audio", "path": str(bgm)},
            {"op": "add_track", "id": "tv", "kind": "video", "z_index": 0},
            {"op": "add_track", "id": "ts", "kind": "subtitle", "z_index": 10},
            {"op": "add_track", "id": "ta", "kind": "audio", "z_index": 0},
            {"op": "add_clip", "track_id": "tv", "clip": {"id": "c1", "asset_id": "v", "timeline_start": 0, "duration": 90, "source_in": 0, "source_out": 90}},
            {"op": "add_clip", "track_id": "ts", "clip": {"id": "s1", "text": "HD 720p 30fps 실시간 테스트", "timeline_start": 0, "duration": 90, "font_size": 30, "x": 640, "y": 640}},
            {"op": "add_clip", "track_id": "ta", "clip": {"id": "a1", "asset_id": "b", "timeline_start": 0, "duration": 90, "source_in": 0, "source_out": 90, "gain_db": -12.0}},
        ],
    )

    backends = ["cpu"]
    if metal_gpu_info().get("available"):
        backends.append("gpu")

    for be in backends:
        with RealtimePreviewSession(proj, scale=1.0, backend=be) as sess:
            res = sess.play_range(start_frame=0, end_frame=90, realtime_pace=True)
            assert res["ok"] is True
            assert res["frames_scheduled"] == 90
            assert res["frames_presented"] + res["dropped_frames"] == 90
            assert res["realtime_capable_fps"] >= 30.0, f"{be} not realtime capable: {res}"
            assert res["drop_rate"] <= 0.05, f"{be} drop rate too high: {res}"
            assert res["audio_underruns"] == 0, f"{be} audio underrun: {res}"
            assert res["audio_blocks_computed"] <= 4


def test_preview_rejects_out_of_range_frames_and_ranges(tmp_path: Path) -> None:
    proj, io = _build_inmem_av_project()
    eng = FrehmEngine(media_io=io)

    for bad_f in (-2, -1, 60, 600):
        with pytest.raises(FrehmError) as exc:
            eng.render_preview(proj, tmp_path / f"bad_{bad_f}.png", frame_index=bad_f)
        assert exc.value.code == "FREHM_E_INVALID_RANGE"

    for sf, ef in ((-1, 10), (10, 10), (20, 10), (0, 61)):
        with pytest.raises(FrehmError) as exc:
            eng.render_preview(proj, tmp_path / "bad.mp4", start_frame=sf, end_frame=ef)
        assert exc.value.code == "FREHM_E_INVALID_RANGE"

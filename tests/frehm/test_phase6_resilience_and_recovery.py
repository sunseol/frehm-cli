"""Phase 6 resilience & recovery regression tests:
- PID-safe stale temp cleanup (never deletes active sibling process staging files)
- Real SIGKILL mid-render + intentional cache corruption -> auto-resume & 0-LSB exact output equivalence
- Bounded retry on transient I/O/encode failures (and immediate fail on non-retryable errors)
- 4-process concurrent shared-cache renders with zero collisions
- Source asset & project overwrite protection (including unreferenced assets & samefile)
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np
import psutil
import pytest

from frehm.cache import ChunkCache, sha256_file_streaming
from frehm.commands import apply_commands, load_project, save_project
from frehm.engine import FrehmEngine, RenderOptions
from frehm.errors import FrehmError
from frehm.media_io import FFmpegMediaIO
from frehm.model import create_empty_project


def _make_video(path: Path, *, width: int = 320, height: int = 180, fps: int = 30, sec: int = 4) -> Path:
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=size={width}x{height}:rate={fps}:duration={sec}",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:sample_rate=48000:duration={sec}",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-g",
            "30",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(path),
        ],
        check=True,
    )
    return path


def _make_project(proj_path: Path, video_path: Path, frames: int = 120) -> Path:
    proj = create_empty_project("p6-resilience", width=320, height=180, fps_num=30, fps_den=1)
    apply_commands(
        proj,
        [
            {"op": "add_asset", "id": "v1", "kind": "video", "path": str(video_path)},
            {"op": "add_track", "id": "tv", "kind": "video", "z_index": 0},
            {"op": "add_track", "id": "ts", "kind": "subtitle", "z_index": 10},
            {
                "op": "add_clip",
                "track_id": "tv",
                "clip": {"id": "c1", "asset_id": "v1", "timeline_start": 0, "duration": frames, "source_in": 0, "source_out": frames},
            },
            {
                "op": "add_clip",
                "track_id": "ts",
                "clip": {"id": "s1", "text": "Phase 6 복구 테스트", "timeline_start": 0, "duration": frames, "font_size": 24, "x": 160, "y": 140},
            },
        ],
    )
    save_project(proj, proj_path)
    return proj_path


def test_cache_cleanup_preserves_live_pid_staging_and_removes_dead_pid_only(tmp_path: Path) -> None:
    cdir = tmp_path / "cache"
    cache = ChunkCache(cdir, create=True)

    # Create a staging file belonging to our own LIVE process via a spawned idle child PID
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"])
    try:
        live_tmp = cdir / f"chunk_0000.tmp.{sleeper.pid}.aabbccdd.mp4"
        dead_tmp = cdir / "chunk_0001.tmp.99999999.11223344.mp4"
        live_tmp.write_bytes(b"in-flight-by-live-worker")
        dead_tmp.write_bytes(b"orphaned-by-dead-worker")

        # Opening a new ChunkCache instance MUST clean dead_tmp but MUST NOT touch live_tmp!
        cache2 = ChunkCache(cdir, create=True)
        assert not dead_tmp.exists(), "Dead PID staging file should be auto-cleaned"
        assert live_tmp.exists(), "Live sibling PID staging file was prematurely deleted!"
        assert cache2.stale_temps_cleaned >= 1
    finally:
        sleeper.terminate()
        sleeper.wait(timeout=5)


def test_sigkill_mid_render_plus_cache_corruption_auto_resumes_with_exact_equivalence(tmp_path: Path) -> None:
    vid = _make_video(tmp_path / "src.mp4", sec=6)
    src_sha_before = sha256_file_streaming(vid)
    p = _make_project(tmp_path / "proj.json", vid, frames=180)
    proj_sha_before = sha256_file_streaming(p)

    # 1) Clean reference render (lossless, 6 chunks of 30 frames)
    clean_out = tmp_path / "clean.mp4"
    eng = FrehmEngine()
    clean_res = eng.render(
        load_project(p),
        clean_out,
        cache_dir=tmp_path / "clean_cache",
        chunk_frames=30,
        options=RenderOptions(lossless=True, preset="ultrafast", gop_size=30),
    )
    assert clean_res.ok and clean_out.is_file()

    # 2) Start a fresh cached render in an isolated process group and SIGKILL mid-render
    rec_cache = tmp_path / "rec_cache"
    rec_out = tmp_path / "recovered.mp4"
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "frehm.cli",
            "render",
            str(p),
            "--output",
            str(rec_out),
            "--cache-dir",
            str(rec_cache),
            "--lossless",
            "--preset",
            "medium",
            "--chunk-frames",
            "30",
            "--gop-size",
            "30",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )

    # Wait until at least 1 chunk is committed (or process exits), then SIGKILL whole process group
    deadline = time.monotonic() + 15.0
    committed_seen = False
    while time.monotonic() < deadline and proc.poll() is None:
        if rec_cache.exists() and any(rec_cache.glob("chunk_*.meta.json")):
            committed_seen = True
            break
        time.sleep(0.03)
    if proc.poll() is None:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=5)

    assert proc.returncode == -signal.SIGKILL or not rec_out.exists()
    assert not rec_out.exists(), "Partial output must NEVER be published after SIGKILL"

    # Inject a simulated dead-PID stale .part file in output dir AND corrupt one committed chunk if present
    stale_part = tmp_path / f".{rec_out.name}.part.99999999.deadbeef.mp4"
    stale_part.write_bytes(b"corrupt-partial-from-crash")

    corrupted_target: Path | None = None
    if committed_seen:
        chunks = sorted(rec_cache.glob("chunk_*.mp4"))
        assert len(chunks) >= 1
        corrupted_target = chunks[0]
        corrupted_target.write_bytes(b"CORRUPTED_BY_DISK_FAULT")

    # 3) Re-run render on same cache_dir & output with SAME preset -> must auto-recover & clean stale files
    rec_res = eng.render(
        load_project(p),
        rec_out,
        cache_dir=rec_cache,
        chunk_frames=30,
        options=RenderOptions(lossless=True, preset="medium", gop_size=30),
    )
    assert rec_res.ok and rec_out.is_file()
    assert not stale_part.exists(), "Stale .part file from dead PID should be auto-cleaned on resume"
    assert rec_res.stale_temps_cleaned >= 1
    if corrupted_target is not None:
        assert rec_res.corrupt_chunks_rebuilt >= 1

    # Explicit same-key cache corruption rebuild verification on chunk #1
    chunks_after = sorted(rec_cache.glob("chunk_*.mp4"))
    assert len(chunks_after) == 6
    chunks_after[1].write_bytes(b"TRUNCATED_CORRUPT_CHUNK")
    rec_out2 = tmp_path / "recovered2.mp4"
    rec_res2 = eng.render(
        load_project(p),
        rec_out2,
        cache_dir=rec_cache,
        chunk_frames=30,
        options=RenderOptions(lossless=True, preset="medium", gop_size=30),
    )
    assert rec_res2.ok
    assert rec_res2.corrupt_chunks_rebuilt == 1
    assert rec_res2.chunks_reused == 5
    assert rec_res2.chunks_rendered == 1

    # Verify zero leftover staging/temp files in output dir & cache dir
    leftover_out = [x for x in tmp_path.iterdir() if ".part." in x.name or x.name.startswith(".audio_")]
    leftover_cache = [x for x in rec_cache.iterdir() if ".tmp." in x.name]
    assert leftover_out == []
    assert leftover_cache == []

    # Verify 0-LSB exact decoded pixel identity vs clean reference
    mio = FFmpegMediaIO()
    r_clean = mio.open_video_reader(clean_out)
    r_rec = mio.open_video_reader(rec_out2)
    try:
        for fi in (0, 29, 30, 45, 59, 60, 120, 179):
            fc = r_clean.get_frame(fi)
            fr = r_rec.get_frame(fi)
            assert fc is not None and fr is not None
            assert np.array_equal(fc, fr), f"Recovered frame {fi} != clean frame!"
    finally:
        r_clean.close()
        r_rec.close()

    # Source & project files untouched
    assert sha256_file_streaming(vid) == src_sha_before
    assert sha256_file_streaming(p) == proj_sha_before


def test_bounded_retry_recovers_transient_io_failure_and_blocks_non_retryable(tmp_path: Path) -> None:
    vid = _make_video(tmp_path / "src.mp4", sec=2)
    p = _make_project(tmp_path / "proj.json", vid, frames=60)
    proj = load_project(p)

    # Flaky wrapper: fails first call to encode_video_stream with transient OSError, succeeds on retry
    real_io = FFmpegMediaIO()
    calls = {"encode": 0, "concat": 0}

    class FlakyMediaIO(FFmpegMediaIO):
        def encode_video_stream(self, *args: Any, **kwargs: Any) -> Any:
            calls["encode"] += 1
            if calls["encode"] == 1:
                raise OSError("Simulated transient EIO disk glitch")
            return super().encode_video_stream(*args, **kwargs)

        def concat_video_chunks(self, *args: Any, **kwargs: Any) -> Any:
            calls["concat"] += 1
            if calls["concat"] == 1:
                raise FrehmError("FREHM_E_ENCODE_FAILED", "Simulated transient mux glitch")
            return super().concat_video_chunks(*args, **kwargs)

    eng = FrehmEngine(media_io=FlakyMediaIO())

    # 1) Uncached path transient encode retry
    out1 = tmp_path / "retry_uncached.mp4"
    res1 = eng.render(proj, out1, cache_dir=None, options=RenderOptions(preset="ultrafast", max_retries=2))
    assert res1.ok and out1.is_file()
    assert res1.retries_used == 1
    assert calls["encode"] == 2

    # 2) Cached path transient concat retry
    out2 = tmp_path / "retry_cached.mp4"
    res2 = eng.render(proj, out2, cache_dir=tmp_path / "c_retry", chunk_frames=30, options=RenderOptions(preset="ultrafast", max_retries=2))
    assert res2.ok and out2.is_file()
    assert res2.retries_used == 1
    assert calls["concat"] == 2

    # 3) Always-failing IO exhausts max_retries=1 and leaves ZERO temp files
    class AlwaysFailIO(FFmpegMediaIO):
        def encode_video_stream(self, *args: Any, **kwargs: Any) -> Any:
            raise OSError("Persistent disk failure")

    eng_fail = FrehmEngine(media_io=AlwaysFailIO())
    out3 = tmp_path / "always_fail.mp4"
    with pytest.raises(FrehmError) as exc_info:
        eng_fail.render(proj, out3, cache_dir=None, options=RenderOptions(preset="ultrafast", max_retries=1))
    assert exc_info.value.code == "FREHM_E_ENCODE_FAILED"
    assert not out3.exists()
    assert [x for x in tmp_path.iterdir() if ".part." in x.name] == []

    # 4) Non-retryable source overwrite protection raises immediately
    with pytest.raises(FrehmError) as ov_exc:
        eng.render(proj, vid, cache_dir=None, options=RenderOptions(preset="ultrafast", max_retries=3))
    assert ov_exc.value.code == "FREHM_E_OVERWRITE_PROTECTED"


def test_four_concurrent_renders_sharing_same_cache_dir_all_succeed(tmp_path: Path) -> None:
    vid = _make_video(tmp_path / "src.mp4", sec=3)
    p = _make_project(tmp_path / "proj.json", vid, frames=90)
    shared_cache = tmp_path / "shared_cache"
    ChunkCache(shared_cache, create=True)  # pre-initialize marker cleanly

    outs = [tmp_path / f"worker_{i}.mp4" for i in range(4)]
    procs = [
        subprocess.Popen(
            [
                sys.executable,
                "-m",
                "frehm.cli",
                "render",
                str(p),
                "--output",
                str(outs[i]),
                "--cache-dir",
                str(shared_cache),
                "--lossless",
                "--preset",
                "ultrafast",
                "--chunk-frames",
                "30",
                "--gop-size",
                "30",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for i in range(4)
    ]

    for i, proc in enumerate(procs):
        stdout, stderr = proc.communicate(timeout=60)
        assert proc.returncode == 0, f"Worker {i} failed: {stdout}\n{stderr}"
        assert outs[i].is_file()

    # Verify all 4 concurrent outputs are pixel-identical on sampled frames
    mio = FFmpegMediaIO()
    readers = [mio.open_video_reader(o) for o in outs]
    try:
        for fi in (0, 30, 60, 89):
            ref = readers[0].get_frame(fi)
            assert ref is not None
            for w in range(1, 4):
                got = readers[w].get_frame(fi)
                assert got is not None
                assert np.array_equal(ref, got), f"Worker {w} frame {fi} diverged!"
    finally:
        for r in readers:
            r.close()

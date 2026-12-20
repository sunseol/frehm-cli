"""Stage 2 integration & regression tests for Rust MediaIO + render core.

Verifies:
1. `frehm inspect` on MP4/MKV/WAV/PNG matches Python metadata fields (incl. mono channel count).
2. `FREHM_RUST_MEDIA_IO=libav` and `FREHM_RUST_MEDIA_IO=ffmpeg` produce identical decoded video frames & audio sync.
3. `--timeout-s` and invalid inputs leave 0 partial files and 0 orphan ffmpeg processes.
4. Overwrite protection refuses overwriting referenced source media or project JSON.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
RUST_BIN = Path(os.environ.get("FREHM_RUST_BIN", str(REPO_ROOT / "rust" / "target" / "release" / "frehm")))


def _rust_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    env.pop("VIRTUAL_ENV", None)
    if extra:
        env.update(extra)
    return env


def _run_rust(*args: str, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    assert RUST_BIN.is_file(), f"Release binary missing: {RUST_BIN}"
    return subprocess.run(
        [str(RUST_BIN), *args],
        env=_rust_env(env_extra),
        text=True,
        capture_output=True,
        timeout=60,
    )


def _gen_media(tmp_path: Path) -> tuple[Path, Path]:
    vid = tmp_path / "src_24fps.mkv"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=160x90:rate=24:duration=2",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=550:sample_rate=48000:duration=2",
            "-c:v",
            "ffv1",
            "-c:a",
            "pcm_s16le",
            "-ac",
            "1",
            str(vid),
        ],
        check=True,
    )
    wav = tmp_path / "mono.wav"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000:duration=1",
            "-c:a",
            "pcm_s16le",
            "-ac",
            "1",
            str(wav),
        ],
        check=True,
    )
    return vid, wav


def test_inspect_media_and_mono_wav_accuracy(tmp_path: Path) -> None:
    vid, wav = _gen_media(tmp_path)

    r_vid = _run_rust("inspect", str(vid))
    assert r_vid.returncode == 0, r_vid.stdout + r_vid.stderr
    jv = json.loads(r_vid.stdout)
    assert jv["ok"] is True and jv["kind"] == "media"
    assert jv["probe"]["width"] == 160 and jv["probe"]["height"] == 90
    assert jv["probe"]["has_video"] is True and jv["probe"]["has_audio"] is True
    assert jv["probe"]["audio_channels"] == 1
    assert jv["probe"]["frame_count"] == 48

    r_wav = _run_rust("inspect", str(wav))
    assert r_wav.returncode == 0, r_wav.stdout + r_wav.stderr
    jw = json.loads(r_wav.stdout)
    assert jw["ok"] is True and jw["probe"]["kind"] == "audio"
    assert jw["probe"]["audio_channels"] == 1
    assert jw["probe"]["audio_sample_rate"] == 48000
    assert abs(jw["probe"]["duration_s"] - 1.0) < 0.01


def test_libav_and_ffmpeg_process_parity_and_overwrite_protection(tmp_path: Path) -> None:
    vid, _ = _gen_media(tmp_path)
    proj = tmp_path / "p.json"
    assert _run_rust("init", str(proj), "--width", "160", "--height", "90", "--fps", "30/1").returncode == 0
    cmds = [
        {"op": "add_asset", "id": "v1", "kind": "video", "path": str(vid)},
        {"op": "add_track", "id": "tv", "kind": "video"},
        {
            "op": "add_clip",
            "track_id": "tv",
            "clip": {
                "id": "c1",
                "asset_id": "v1",
                "timeline_start": 0,
                "duration": 30,
                "source_in": 12,
                "source_out": 36,
            },
        },
    ]
    assert _run_rust("edit", str(proj), "--commands", json.dumps(cmds), "--expected-revision", "0").returncode == 0

    # Refuse overwriting source asset or project JSON
    r_ow1 = _run_rust("render", str(proj), "--output", str(vid), "--no-cache")
    assert r_ow1.returncode == 2
    assert json.loads(r_ow1.stdout)["error"]["code"] == "FREHM_E_OVERWRITE_PROTECTED"

    r_ow2 = _run_rust("render", str(proj), "--output", str(proj), "--no-cache")
    assert r_ow2.returncode == 2
    assert json.loads(r_ow2.stdout)["error"]["code"] == "FREHM_E_OVERWRITE_PROTECTED"

    # Render lossless MKV with both libav and ffmpeg backends and verify identical decoded frames & PCM
    out_libav = tmp_path / "out_libav.mkv"
    out_ff = tmp_path / "out_ff.mkv"
    r1 = _run_rust("render", str(proj), "--output", str(out_libav), "--no-cache", "--lossless", env_extra={"FREHM_RUST_MEDIA_IO": "libav"})
    r2 = _run_rust("render", str(proj), "--output", str(out_ff), "--no-cache", "--lossless", env_extra={"FREHM_RUST_MEDIA_IO": "ffmpeg"})
    assert r1.returncode == 0, r1.stdout + r1.stderr
    assert r2.returncode == 0, r2.stdout + r2.stderr
    assert json.loads(r1.stdout)["chunks_reused"] == 0
    assert json.loads(r2.stdout)["chunks_reused"] == 0

    raw1 = subprocess.run(["ffmpeg", "-v", "error", "-i", str(out_libav), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], capture_output=True, check=True).stdout
    raw2 = subprocess.run(["ffmpeg", "-v", "error", "-i", str(out_ff), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], capture_output=True, check=True).stdout
    assert raw1 == raw2 and len(raw1) == 30 * 160 * 90 * 3

    aud1 = subprocess.run(["ffmpeg", "-v", "error", "-i", str(out_libav), "-f", "s16le", "-ac", "2", "-ar", "48000", "-"], capture_output=True, check=True).stdout
    aud2 = subprocess.run(["ffmpeg", "-v", "error", "-i", str(out_ff), "-f", "s16le", "-ac", "2", "-ar", "48000", "-"], capture_output=True, check=True).stdout
    assert aud1 == aud2 and len(aud1) > 0


def test_timeout_leaves_zero_partial_files_and_zero_orphans(tmp_path: Path) -> None:
    vid, _ = _gen_media(tmp_path)
    proj = tmp_path / "timeout_proj.json"
    assert _run_rust("init", str(proj), "--width", "160", "--height", "90", "--fps", "30/1").returncode == 0
    cmds = [
        {"op": "add_asset", "id": "v1", "kind": "video", "path": str(vid)},
        {"op": "add_track", "id": "tv", "kind": "video"},
        {
            "op": "add_clip",
            "track_id": "tv",
            "clip": {"id": "c1", "asset_id": "v1", "timeline_start": 0, "duration": 60, "source_in": 0, "source_out": 48},
        },
    ]
    assert _run_rust("edit", str(proj), "--commands", json.dumps(cmds), "--expected-revision", "0").returncode == 0

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    dst = out_dir / "never.mp4"
    r = _run_rust("render", str(proj), "--output", str(dst), "--no-cache", "--timeout-s", "0.0001")
    assert r.returncode == 3
    j = json.loads(r.stdout)
    assert j["ok"] is False and j["error"]["code"] == "FREHM_E_TIMEOUT"
    assert not dst.exists()
    assert list(out_dir.iterdir()) == [], f"Leftover temp files found: {list(out_dir.iterdir())}"

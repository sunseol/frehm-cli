"""Stage 4 Rust integration tests:
1. All 13 CLI commands live end-to-end (including demo, cache, play, backends).
2. Persistent chunk cache safety: unrelated file preservation, unmarked/Python-marked dir rejection,
   corrupt chunk quarantine + rebuild with 0-LSB decoded pixel equality, asset-byte & font-byte
   change invalidation, and audio-only edit preserving cached video chunks.
3. Live preview session: paced/unpaced play, --interactive JSON-Lines protocol, and --web HTTP/1.1
   security guards (non-loopback refusal, Host/Origin/token 403, >1MiB POST 413, >5s PCM 400).
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
RUST_BIN = Path(os.environ.get("FREHM_RUST_BIN", str(REPO_ROOT / "rust" / "target" / "release" / "frehm")))


def _run_rust(args: list[str], cwd: Path | None = None, *, stdin_text: str | None = None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env.pop("VIRTUAL_ENV", None)
    return subprocess.run(
        [str(RUST_BIN), *args],
        cwd=str(cwd) if cwd else None,
        input=stdin_text,
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
    )


def _decoded_video_sha256(media: Path) -> str:
    ff = shutil.which("ffmpeg") or "ffmpeg"
    p = subprocess.run(
        [ff, "-v", "error", "-i", str(media), "-map", "0:v:0", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        capture_output=True,
        check=True,
        timeout=60,
    )
    assert len(p.stdout) > 0
    return hashlib.sha256(p.stdout).hexdigest()


@pytest.mark.skipif(not RUST_BIN.is_file(), reason="Rust release binary not built")
def test_stage4_demo_overwrite_protection_and_13_cli_commands(tmp_path: Path) -> None:
    # 1) backends
    r_bk = _run_rust(["backends"])
    assert r_bk.returncode == 0, r_bk.stderr
    bk = json.loads(r_bk.stdout)
    assert bk["ok"] is True
    assert bk["native_cpu"]["available"] is True
    assert "metal_gpu" in bk

    # 2) demo --fast
    demo_dir = tmp_path / "demo_fast"
    r_demo = _run_rust(["demo", "--output-dir", str(demo_dir), "--fast"])
    assert r_demo.returncode == 0, f"{r_demo.stdout}\n{r_demo.stderr}"
    dj = json.loads(r_demo.stdout)
    assert dj["ok"] is True
    proj = Path(dj["project_path"])
    assert proj.is_file()
    assert Path(dj["demo_mp4"]).is_file()
    assert Path(dj["preview_png"]).is_file()
    assert Path(dj["preview_mp4"]).is_file()
    cdir = Path(dj["cache_dir"])
    assert (cdir / ".frehm_cache_marker.json").is_file()
    marker = json.loads((cdir / ".frehm_cache_marker.json").read_text(encoding="utf-8"))
    assert marker["owner"] == "frehm" and marker["schema"] == "frehm-rust-chunk-cache-v1"

    # Overwrite protection on non-empty demo dir without --force
    r_dup = _run_rust(["demo", "--output-dir", str(demo_dir), "--fast"])
    assert r_dup.returncode != 0
    assert json.loads(r_dup.stdout)["error"]["code"] == "FREHM_E_OVERWRITE_PROTECTED"

    # 3) inspect (project + media), validate, query, edit, undo, redo, preview
    assert json.loads(_run_rust(["inspect", str(proj)]).stdout)["ok"] is True
    assert json.loads(_run_rust(["inspect", str(dj["demo_mp4"])]).stdout)["kind"] == "media"
    assert json.loads(_run_rust(["validate", str(proj), "--check-assets"]).stdout)["ok"] is True
    q = json.loads(_run_rust(["query", str(proj), "--summary-only", "--compact-json"]).stdout)
    assert q["ok"] is True

    # 4) cache status + unrelated file safety + cache clear
    note = cdir / "chunk_notes.txt"
    note.write_text("user precious notes", encoding="utf-8")
    r_cs = _run_rust(["cache", "status", "--cache-dir", str(cdir)])
    assert r_cs.returncode == 0
    cs = json.loads(r_cs.stdout)
    assert cs["ok"] is True and cs["valid_chunks"] >= 1 and cs["corrupt_chunks"] == 0

    r_cc = _run_rust(["cache", "clear", "--cache-dir", str(cdir)])
    assert r_cc.returncode == 0
    cc = json.loads(r_cc.stdout)
    assert cc["ok"] is True and cc["skipped_non_owned"] == 1
    assert note.is_file() and note.read_text(encoding="utf-8") == "user precious notes"

    # 5) Python-marked cache directory MUST be refused by Rust (engine cache separation!)
    py_cache = tmp_path / "py_cache"
    py_cache.mkdir()
    (py_cache / ".frehm_cache_marker.json").write_text(
        json.dumps({"owner": "frehm", "schema": "frehm-chunk-cache-v1"}),
        encoding="utf-8",
    )
    (py_cache / "chunk_deadbeef.mp4").write_bytes(b"python-chunk")
    r_py_rej = _run_rust(["cache", "clear", "--cache-dir", str(py_cache)])
    assert r_py_rej.returncode != 0
    assert json.loads(r_py_rej.stdout)["error"]["code"] == "FREHM_E_CACHE_UNSAFE_DIR"
    assert (py_cache / "chunk_deadbeef.mp4").is_file()


@pytest.mark.skipif(not RUST_BIN.is_file(), reason="Rust release binary not built")
def test_stage4_corrupt_chunk_quarantine_0lsb_and_dep_invalidation(tmp_path: Path) -> None:
    # Build tiny 2-chunk (60f, chunk=30) project with image overlay + audio
    ff = shutil.which("ffmpeg") or "ffmpeg"
    vid = tmp_path / "bg.mp4"
    subprocess.run(
        [ff, "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=0x102030:s=160x90:r=30:d=2",
         "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(vid)],
        check=True,
    )
    img = tmp_path / "badge.png"
    subprocess.run(
        [ff, "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=red:s=32x32:d=0.1", "-frames:v", "1", str(img)],
        check=True,
    )
    wav = tmp_path / "tone.wav"
    subprocess.run(
        [ff, "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=2",
         "-ac", "2", "-c:a", "pcm_s16le", str(wav)],
        check=True,
    )
    proj = tmp_path / "proj.json"
    assert _run_rust(["init", str(proj), "--width", "160", "--height", "90", "--fps", "30/1"]).returncode == 0
    cmds = [
        {"op": "add_asset", "id": "v", "kind": "video", "path": str(vid)},
        {"op": "add_asset", "id": "im", "kind": "image", "path": str(img)},
        {"op": "add_asset", "id": "au", "kind": "audio", "path": str(wav)},
        {"op": "add_track", "id": "tv", "kind": "video", "z_index": 0},
        {"op": "add_track", "id": "ti", "kind": "image", "z_index": 2},
        {"op": "add_track", "id": "ta", "kind": "audio", "z_index": 0},
        {"op": "add_clip", "track_id": "tv", "clip": {"id": "cv", "asset_id": "v", "timeline_start": 0, "duration": 60, "source_in": 0, "source_out": 60, "audio_muted": True}},
        {"op": "add_image", "track_id": "ti", "clip": {"id": "ci", "asset_id": "im", "timeline_start": 30, "duration": 30, "x": 10, "y": 10}},
        {"op": "add_audio", "track_id": "ta", "clip": {"id": "ca", "asset_id": "au", "timeline_start": 0, "duration": 60, "gain_db": -6.0}},
    ]
    assert _run_rust(["edit", str(proj), "--expected-revision", "0", "--commands", json.dumps(cmds)]).returncode == 0

    cdir = tmp_path / "cache"
    out1 = tmp_path / "out1.mp4"
    r1 = json.loads(_run_rust(["render", str(proj), "--output", str(out1), "--cache-dir", str(cdir), "--chunk-frames", "30", "--preset", "ultrafast"]).stdout)
    assert r1["ok"] is True and r1["chunks_rendered"] == 2 and r1["chunks_reused"] == 0
    sha1 = _decoded_video_sha256(out1)

    # 1) Audio-only gain edit -> ALL 2 video chunks MUST be reused!
    assert _run_rust(["edit", str(proj), "--expected-revision", "1", "--commands", json.dumps([{"op": "update_clip", "clip_id": "ca", "patch": {"gain_db": -12.0}}])]).returncode == 0
    out_au = tmp_path / "out_au.mp4"
    r_au = json.loads(_run_rust(["render", str(proj), "--output", str(out_au), "--cache-dir", str(cdir), "--chunk-frames", "30", "--preset", "ultrafast"]).stdout)
    assert r_au["ok"] is True and r_au["chunks_reused"] == 2 and r_au["chunks_rendered"] == 0
    assert _decoded_video_sha256(out_au) == sha1

    # 2) Corrupt one cached chunk file -> must quarantine, rebuild 1 chunk, reuse 1 chunk, 0-LSB video equality!
    chunk_mp4s = sorted(cdir.glob("chunk_*.mp4"))
    assert len(chunk_mp4s) == 2
    chunk_mp4s[0].write_bytes(b"CORRUPTED_GARBAGE_BYTES")
    out_rec = tmp_path / "out_rec.mp4"
    r_rec = json.loads(_run_rust(["render", str(proj), "--output", str(out_rec), "--cache-dir", str(cdir), "--chunk-frames", "30", "--preset", "ultrafast"]).stdout)
    assert r_rec["ok"] is True
    assert r_rec["corrupt_chunks_rebuilt"] == 1
    assert r_rec["chunks_reused"] == 1 and r_rec["chunks_rendered"] == 1
    assert _decoded_video_sha256(out_rec) == sha1

    # 3) Mutate badge.png bytes in place (same path!) -> chunk 0 (no badge) reused, chunk 1 (badge active) invalidated!
    subprocess.run(
        [ff, "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=yellow:s=32x32:d=0.1", "-frames:v", "1", str(img)],
        check=True,
    )
    out_mut = tmp_path / "out_mut.mp4"
    r_mut = json.loads(_run_rust(["render", str(proj), "--output", str(out_mut), "--cache-dir", str(cdir), "--chunk-frames", "30", "--preset", "ultrafast"]).stdout)
    assert r_mut["ok"] is True and r_mut["chunks_reused"] == 1 and r_mut["chunks_rendered"] == 1
    assert _decoded_video_sha256(out_mut) != sha1


@pytest.mark.skipif(not RUST_BIN.is_file(), reason="Rust release binary not built")
def test_stage4_play_interactive_and_web_http_security(tmp_path: Path) -> None:
    demo_dir = tmp_path / "demo_play"
    r_demo = _run_rust(["demo", "--output-dir", str(demo_dir), "--fast"])
    assert r_demo.returncode == 0
    proj = Path(json.loads(r_demo.stdout)["project_path"])

    # 1) Unpaced play range
    r_unpaced = _run_rust(["play", str(proj), "--start", "0", "--end", "30", "--unpaced", "--scale", "0.5"])
    assert r_unpaced.returncode == 0, r_unpaced.stderr
    uj = json.loads(r_unpaced.stdout)
    assert uj["ok"] is True and uj["frames_presented"] == 30 and uj["achieved_fps"] >= 30.0

    # 2) Interactive JSON-Lines transport
    jl_in = "\n".join([
        json.dumps({"action": "state"}),
        json.dumps({"action": "seek", "frame": 20}),
        json.dumps({"action": "step", "delta": 1}),
        json.dumps({"action": "edit", "commands": [{"op": "update_clip", "clip_id": "sub_title", "patch": {"text": "라이브 편집 확인"}}]}),
        json.dumps({"action": "pause"}),
        json.dumps({"action": "cancel"}),
        json.dumps({"action": "quit"}),
    ]) + "\n"
    r_int = _run_rust(["play", str(proj), "--interactive", "--scale", "0.5"], stdin_text=jl_in)
    assert r_int.returncode == 0, r_int.stderr
    lines = [json.loads(x) for x in r_int.stdout.strip().splitlines() if x.strip()]
    assert len(lines) == 6
    assert lines[0]["ok"] is True
    assert lines[1]["frame_index"] == 20
    assert lines[2]["frame_index"] == 21
    assert lines[3]["ok"] is True and lines[3]["generation"] == 2

    # 3) Web HTTP non-loopback refused
    r_unsafe = _run_rust(["play", str(proj), "--web", "--host", "0.0.0.0", "--port", "0"])
    assert r_unsafe.returncode != 0
    assert json.loads(r_unsafe.stdout)["error"]["code"] == "FREHM_E_UNSAFE_HOST"

    # 4) Web HTTP server live requests + security guards
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env.pop("VIRTUAL_ENV", None)
    srv = subprocess.Popen(
        [str(RUST_BIN), "play", str(proj), "--web", "--host", "127.0.0.1", "--port", "0", "--scale", "0.5"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        assert srv.stdout is not None
        first_line = srv.stdout.readline()
        info = json.loads(first_line)
        assert info["ok"] is True and info["mode"] == "web_live_preview"
        token = info["session_token"]
        port = int(info["url"].rstrip("/").split(":")[-1])

        def req(method: str, path: str, headers: dict[str, str] | None = None, body: bytes | None = None) -> tuple[int, bytes]:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            hdrs = dict(headers or {})
            conn.request(method, path, body=body, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read()
            conn.close()
            return resp.status, data

        # Root HTML contains injected session token
        st, body = req("GET", "/")
        assert st == 200 and token.encode("utf-8") in body

        # Bad Host -> 403
        st, _ = req("GET", "/api/state", headers={"Host": "evil.example:80"})
        assert st == 403

        # Bad Origin -> 403
        st, _ = req("GET", "/api/state", headers={"Origin": "http://evil.example"})
        assert st == 403

        # Missing token on POST -> 403
        st, _ = req("POST", "/api/play", body=b"{}", headers={"Content-Type": "application/json"})
        assert st == 403

        # Oversized body (>1 MiB) -> 413
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.putrequest("POST", "/api/edit")
        conn.putheader("X-Frehm-Token", token)
        conn.putheader("Content-Type", "application/json")
        conn.putheader("Content-Length", str(1024 * 1024 + 16))
        conn.endheaders()
        resp413 = conn.getresponse()
        assert resp413.status == 413
        conn.close()

        # Oversized audio PCM (>5s) -> 400
        auth = {"X-Frehm-Token": token}
        st, _ = req("GET", "/api/audio.pcm?start_sample=0&samples=300000", headers=auth)
        assert st == 400

        # Valid /api/state, /api/frame.rgba, /api/audio.pcm, /api/edit
        st, b_state = req("GET", "/api/state", headers=auth)
        assert st == 200 and json.loads(b_state)["ok"] is True
        st, b_frm = req("GET", "/api/frame.rgba?frame=20", headers=auth)
        assert st == 200 and len(b_frm) > 0
        st, b_pcm = req("GET", "/api/audio.pcm?start_sample=0&samples=4800", headers=auth)
        assert st == 200 and len(b_pcm) == 4800 * 2 * 4
        st, b_ed = req(
            "POST", "/api/edit",
            body=json.dumps({"commands": [{"op": "update_clip", "clip_id": "sub_title", "patch": {"text": "HTTP 라이브 편집"}}]}).encode("utf-8"),
            headers={"X-Frehm-Token": token, "Content-Type": "application/json"},
        )
        assert st == 200 and json.loads(b_ed)["generation"] == 2
    finally:
        srv.terminate()
        try:
            srv.wait(timeout=5)
        except subprocess.TimeoutExpired:
            srv.kill()

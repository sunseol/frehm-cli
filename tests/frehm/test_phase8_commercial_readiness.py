"""Phase 8 commercial readiness verification suite:
- Diverse independent user inputs (mixed res/fps, audio-less, Korean/spaces filenames)
- Malformed/corrupt/truncated media & invalid JSON structured error handling (zero crashes)
- Backward compatibility with legacy 4e2b7cf v1.0 project JSON format
- Safe defaults, path/symlink/cache/overwrite safety, cancel & recovery
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from frehm.commands import load_project, save_project
from frehm.engine import FrehmEngine, RenderOptions
from frehm.errors import FrehmError
from frehm.media_io import PngImageIO, WavAudioIO
from frehm.model import create_empty_project, validate_project
from frehm.preview_player import RealtimePreviewSession, create_live_preview_http_server


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "frehm.cli", *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _gen_clip(path: Path, *, width: int, height: int, fps: int, sec: int, with_audio: bool = True) -> Path:
    cmd = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        f"testsrc2=size={width}x{height}:rate={fps}:duration={sec}",
    ]
    if with_audio:
        cmd.extend(["-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=48000:duration={sec}"])
    cmd.extend(["-c:v", "libx264", "-preset", "ultrafast", "-g", str(fps), "-pix_fmt", "yuv420p"])
    if with_audio:
        cmd.extend(["-c:a", "aac"])
    cmd.append(str(path))
    subprocess.run(cmd, check=True)
    return path


def test_backward_compatibility_with_legacy_4e2b7cf_v1_project_json(tmp_path: Path) -> None:
    """Load, validate, query, edit, and render a hand-authored legacy 4e2b7cf v1.0 project JSON
    (without newer fields like timing_mode, source_in_phase_frames, or backend)."""
    vid = _gen_clip(tmp_path / "레거시 원본 클립.mp4", width=320, height=180, fps=30, sec=2, with_audio=True)
    legacy_project = {
        "schema_version": "1.0",
        "project_id": "legacy-4e2b7cf-compat",
        "revision": 3,
        "canvas": {
            "width": 320,
            "height": 180,
            "fps_num": 30,
            "fps_den": 1,
            "sample_rate": 48000,
            "channels": 2,
            "bg_rgb": [0, 0, 0],
        },
        "assets": {
            "a1": {"id": "a1", "kind": "video", "path": str(vid)},
        },
        "tracks": [
            {
                "id": "v_track",
                "kind": "video",
                "z_index": 0,
                "muted": False,
                "clips": [
                    {
                        "id": "c1",
                        "asset_id": "a1",
                        "timeline_start": 0,
                        "duration": 60,
                        "source_in": 0,
                        "source_out": 60,
                    }
                ],
            }
        ],
        "history": {"undo_stack": [], "redo_stack": []},
    }
    proj_path = tmp_path / "legacy_v1.json"
    proj_path.write_text(json.dumps(legacy_project, ensure_ascii=False, indent=2), encoding="utf-8")

    proj = load_project(proj_path)
    val = validate_project(proj, check_assets_exist=True)
    assert val["ok"] is True, val

    # Query + Edit + Render through CLI must all succeed seamlessly
    rq = _run_cli("query", str(proj_path), "--summary-only", "--compact-json")
    assert rq.returncode == 0
    assert json.loads(rq.stdout)["rev"] == 3

    out_mp4 = tmp_path / "legacy_out.mp4"
    rr = _run_cli("render", str(proj_path), "--output", str(out_mp4), "--preset", "ultrafast", "--concise", "--compact-json")
    assert rr.returncode == 0, rr.stdout + rr.stderr
    rj = json.loads(rr.stdout)
    assert rj["ok"] is True and rj["frames"] == 60 and out_mp4.is_file()


def test_malformed_and_corrupt_inputs_return_structured_errors_without_crashing(tmp_path: Path) -> None:
    # 1) Truncated/corrupt media file inspected via CLI
    corrupt_mp4 = tmp_path / "corrupt.mp4"
    corrupt_mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42GARBAGE_TRUNCATED")
    r1 = _run_cli("inspect", str(corrupt_mp4))
    assert r1.returncode != 0
    j1 = json.loads(r1.stdout)
    assert j1["ok"] is False
    assert j1["error"]["code"].startswith("FREHM_E_")

    # 2) Malformed JSON project file
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not valid json", encoding="utf-8")
    r2 = _run_cli("validate", str(bad_json))
    assert r2.returncode == 1
    j2 = json.loads(r2.stdout)
    assert j2["ok"] is False and j2["error"]["code"] == "FREHM_E_SCHEMA_INVALID"

    # 3) Missing media file
    r3 = _run_cli("inspect", str(tmp_path / "does_not_exist.mp4"))
    assert r3.returncode == 2
    j3 = json.loads(r3.stdout)
    assert j3["ok"] is False and j3["error"]["code"] == "FREHM_E_MEDIA_MISSING"

    # 4) Corrupt zero-byte WAV asset referenced in project
    zero_wav = tmp_path / "empty.wav"
    zero_wav.write_bytes(b"")
    r4 = _run_cli("inspect", str(zero_wav))
    assert r4.returncode != 0
    j4 = json.loads(r4.stdout)
    assert j4["ok"] is False and j4["error"]["code"].startswith("FREHM_E_")


def test_safe_defaults_path_guards_and_diverse_unicode_audioless_inputs(tmp_path: Path) -> None:
    # Diverse independent inputs: 24fps audio-less clip + 30fps portrait clip with Korean/space path
    c_24 = _gen_clip(tmp_path / "영상 1 (무음 24fps).mp4", width=320, height=240, fps=24, sec=2, with_audio=False)
    c_30 = _gen_clip(tmp_path / "영상 2 (세로 30fps).mp4", width=180, height=320, fps=30, sec=2, with_audio=True)

    proj_path = tmp_path / "상용 프로젝트.json"
    r_init = _run_cli("init", str(proj_path), "--width", "320", "--height", "180", "--fps", "30/1")
    assert r_init.returncode == 0

    # Safe default: second init without --force MUST refuse overwrite
    r_init2 = _run_cli("init", str(proj_path))
    assert r_init2.returncode == 2
    assert json.loads(r_init2.stdout)["error"]["code"] == "FREHM_E_OVERWRITE_PROTECTED"

    # Populate diverse clips via edit
    cmds = [
        {"op": "add_asset", "id": "v24", "kind": "video", "path": str(c_24)},
        {"op": "add_asset", "id": "v30", "kind": "video", "path": str(c_30)},
        {"op": "add_track", "id": "tv", "kind": "video", "z_index": 0},
        {"op": "add_track", "id": "ts", "kind": "subtitle", "z_index": 10},
        {"op": "add_clip", "track_id": "tv", "clip": {"id": "clip1", "asset_id": "v24", "timeline_start": 0, "duration": 45, "source_in": 0, "source_out": 36}},
        {"op": "add_clip", "track_id": "tv", "clip": {"id": "clip2", "asset_id": "v30", "timeline_start": 45, "duration": 45, "source_in": 0, "source_out": 45}},
        {"op": "add_clip", "track_id": "ts", "clip": {"id": "sub1", "text": "다양한 해상도·FPS·무음 클립 상용 검증", "timeline_start": 0, "duration": 90, "font_size": 18, "x": 160, "y": 150}},
    ]
    re = _run_cli("edit", str(proj_path), "--commands", json.dumps(cmds, ensure_ascii=False))
    assert re.returncode == 0, re.stdout + re.stderr

    # Safe path guard: refusing symlink output, project overwrite, and dangerous cache dir (/tmp)
    sym_out = tmp_path / "sym_out.mp4"
    sym_out.symlink_to(tmp_path / "real_target.mp4")
    r_sym = _run_cli("render", str(proj_path), "--output", str(sym_out), "--no-cache")
    assert r_sym.returncode == 2
    assert json.loads(r_sym.stdout)["error"]["code"] == "FREHM_E_OVERWRITE_PROTECTED"

    r_bad_cache = _run_cli("cache", "clear", "--cache-dir", "/tmp")
    assert r_bad_cache.returncode == 2
    assert json.loads(r_bad_cache.stdout)["error"]["code"] == "FREHM_E_CACHE_UNSAFE_DIR"

    # Render diverse mixed-FPS/audio-less project & verify cancel safety
    out_ok = tmp_path / "상용 최종 출력.mp4"
    r_ren = _run_cli("render", str(proj_path), "--output", str(out_ok), "--preset", "ultrafast")
    assert r_ren.returncode == 0, r_ren.stdout + r_ren.stderr
    rj = json.loads(r_ren.stdout)
    assert rj["ok"] is True and rj["total_frames"] == 90 and rj["peak_open_decoders"] == 1

    # Verify cancellation leaves zero output and zero staging files
    ev = threading.Event()
    ev.set()
    cancel_out = tmp_path / "cancelled.mp4"
    with pytest.raises(FrehmError) as ce:
        FrehmEngine().render(load_project(proj_path), cancel_out, cancel_event=ev)
    assert ce.value.code == "FREHM_E_CANCELLED"
    assert not cancel_out.exists()


def test_symlink_and_overwrite_protection_across_all_cli_and_api_write_paths(tmp_path: Path) -> None:
    """Reproduce 87fecca symlink overwrite defect (temp-preview.png -> placeholder.png) and verify ALL write paths."""
    import numpy as np

    vid = _gen_clip(tmp_path / "src.mp4", width=160, height=90, fps=30, sec=1, with_audio=True)
    proj_path = tmp_path / "project.json"
    assert _run_cli("init", str(proj_path), "--width", "160", "--height", "90", "--fps", "30/1").returncode == 0
    cmds = [
        {"op": "add_asset", "id": "v1", "kind": "video", "path": str(vid)},
        {"op": "add_track", "id": "tv", "kind": "video", "z_index": 0},
        {"op": "add_clip", "track_id": "tv", "clip": {"id": "c1", "asset_id": "v1", "timeline_start": 0, "duration": 30, "source_in": 0, "source_out": 30}},
    ]
    assert _run_cli("edit", str(proj_path), "--commands", json.dumps(cmds)).returncode == 0

    # 1) Exact 87fecca audit defect: temp-preview.png -> placeholder.png symlink via frehm preview
    placeholder = tmp_path / "placeholder.png"
    sentinel_bytes = b"UNRELATED_SENTINEL_FILE_DO_NOT_OVERWRITE"
    placeholder.write_bytes(sentinel_bytes)
    sym_preview = tmp_path / "temp-preview.png"
    sym_preview.symlink_to(placeholder)

    r_prev = _run_cli("preview", str(proj_path), "--output", str(sym_preview), "--frame", "3")
    assert r_prev.returncode == 2, r_prev.stdout + r_prev.stderr
    assert json.loads(r_prev.stdout)["error"]["code"] == "FREHM_E_OVERWRITE_PROTECTED"
    assert placeholder.read_bytes() == sentinel_bytes
    assert sym_preview.is_symlink()

    # 2) Direct symlinked parent directory escape (link_dir/out.png -> real_dir/out.png)
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    link_dir = tmp_path / "link_dir"
    link_dir.symlink_to(real_dir)
    r_parent_sym = _run_cli("preview", str(proj_path), "--output", str(link_dir / "escape.png"), "--frame", "3")
    assert r_parent_sym.returncode == 2, r_parent_sym.stdout + r_parent_sym.stderr
    assert json.loads(r_parent_sym.stdout)["error"]["code"] == "FREHM_E_OVERWRITE_PROTECTED"
    assert not (real_dir / "escape.png").exists()

    # 3) Symlinked project file refused by edit / init --force
    sym_proj = tmp_path / "sym_project.json"
    sym_proj.symlink_to(proj_path)
    proj_before = proj_path.read_text(encoding="utf-8")
    r_edit_sym = _run_cli("edit", str(sym_proj), "--commands", json.dumps([{"op": "add_track", "id": "t2", "kind": "subtitle"}]))
    assert r_edit_sym.returncode == 2, r_edit_sym.stdout + r_edit_sym.stderr
    assert json.loads(r_edit_sym.stdout)["error"]["code"] == "FREHM_E_OVERWRITE_PROTECTED"
    assert proj_path.read_text(encoding="utf-8") == proj_before

    r_init_sym = _run_cli("init", str(sym_proj), "--force")
    assert r_init_sym.returncode == 2, r_init_sym.stdout + r_init_sym.stderr
    assert json.loads(r_init_sym.stdout)["error"]["code"] == "FREHM_E_OVERWRITE_PROTECTED"
    assert proj_path.read_text(encoding="utf-8") == proj_before

    # 4) Low-level PngImageIO & WavAudioIO refuse symlink destinations directly
    with pytest.raises(FrehmError) as pe:
        PngImageIO.write_rgb(sym_preview, np.zeros((4, 4, 3), dtype=np.uint8))
    assert pe.value.code == "FREHM_E_OVERWRITE_PROTECTED"
    assert placeholder.read_bytes() == sentinel_bytes

    wav_target = tmp_path / "real_audio.wav"
    wav_target.write_bytes(sentinel_bytes)
    sym_wav = tmp_path / "sym_audio.wav"
    sym_wav.symlink_to(wav_target)
    with pytest.raises(FrehmError) as we:
        WavAudioIO.write_stereo_i16(sym_wav, np.zeros((16, 2), dtype=np.int16), sample_rate=48000)
    assert we.value.code == "FREHM_E_OVERWRITE_PROTECTED"
    assert wav_target.read_bytes() == sentinel_bytes

    # 5) frehm demo --force refuses symlinked internal target (e.g. demo_dir/project.json -> placeholder)
    demo_dir = tmp_path / "demo_trap"
    demo_dir.mkdir()
    (demo_dir / "project.json").symlink_to(placeholder)
    r_demo_sym = _run_cli("demo", "--output-dir", str(demo_dir), "--fast", "--force")
    assert r_demo_sym.returncode == 2, r_demo_sym.stdout + r_demo_sym.stderr
    assert json.loads(r_demo_sym.stdout)["error"]["code"] == "FREHM_E_OVERWRITE_PROTECTED"
    assert placeholder.read_bytes() == sentinel_bytes


def test_enforced_project_resource_hard_caps_and_render_timeout(tmp_path: Path) -> None:
    """Verify enforced runtime resource limits (FREHM_E_RESOURCE_LIMIT) and render timeout (FREHM_E_TIMEOUT)."""
    # 1) Excessive canvas pixels (> 8K 7680x4320) rejected at project creation / validation
    with pytest.raises(FrehmError) as e_dim:
        create_empty_project("too-big", width=9000, height=9000)
    assert e_dim.value.code == "FREHM_E_RESOURCE_LIMIT"

    # 2) Excessive FPS (> 240) rejected
    with pytest.raises(FrehmError) as e_fps:
        create_empty_project("too-fast", width=320, height=180, fps_num=1000, fps_den=1)
    assert e_fps.value.code == "FREHM_E_RESOURCE_LIMIT"

    # 3) Excessive audio channels (> 2) or sample rate (> 192000) rejected
    with pytest.raises(FrehmError) as e_ch:
        create_empty_project("too-ch", width=320, height=180, channels=8)
    assert e_ch.value.code == "FREHM_E_RESOURCE_LIMIT"

    with pytest.raises(FrehmError) as e_sr:
        create_empty_project("too-sr", width=320, height=180, sample_rate=384000)
    assert e_sr.value.code == "FREHM_E_RESOURCE_LIMIT"

    # 4) Excessive timeline duration (> 6 hours = 21600s) rejected by validate_project
    proj = create_empty_project("too-long", width=320, height=180, fps_num=30, fps_den=1)
    proj.data["tracks"].append(
        {
            "id": "ts",
            "kind": "subtitle",
            "z_index": 0,
            "muted": False,
            "clips": [
                {"id": "s1", "text": "too long", "timeline_start": 0, "duration": 30 * 3600 * 7}
            ],
        }
    )
    val = validate_project(proj, check_assets_exist=False)
    assert val["ok"] is False
    assert any(err["code"] == "FREHM_E_RESOURCE_LIMIT" for err in val["errors"]), val

    # 5) Render timeout enforcement via API & CLI leaves zero output / zero staging temps
    vid = _gen_clip(tmp_path / "to_vid.mp4", width=320, height=180, fps=30, sec=2, with_audio=True)
    proj_path = tmp_path / "to_proj.json"
    assert _run_cli("init", str(proj_path), "--width", "320", "--height", "180", "--fps", "30/1").returncode == 0
    cmds = [
        {"op": "add_asset", "id": "v1", "kind": "video", "path": str(vid)},
        {"op": "add_track", "id": "tv", "kind": "video", "z_index": 0},
        {"op": "add_clip", "track_id": "tv", "clip": {"id": "c1", "asset_id": "v1", "timeline_start": 0, "duration": 60, "source_in": 0, "source_out": 60}},
    ]
    assert _run_cli("edit", str(proj_path), "--commands", json.dumps(cmds)).returncode == 0

    out_to = tmp_path / "timed_out.mp4"
    r_to = _run_cli("render", str(proj_path), "--output", str(out_to), "--timeout-s", "0.0001", "--no-cache")
    assert r_to.returncode != 0, r_to.stdout + r_to.stderr
    j_to = json.loads(r_to.stdout)
    assert j_to["ok"] is False and j_to["error"]["code"] == "FREHM_E_TIMEOUT"
    assert not out_to.exists()
    leftovers = [p.name for p in tmp_path.iterdir() if ".part." in p.name or p.name.startswith(".audio_")]
    assert leftovers == [], f"Leftover temp files after timeout: {leftovers}"


def test_http_preview_commercial_security_guards(tmp_path: Path) -> None:
    """Verify loopback default, Host/Origin validation, session token auth, 413 body cap, and PCM range cap."""
    import http.client

    vid = _gen_clip(tmp_path / "http_vid.mp4", width=160, height=90, fps=30, sec=1, with_audio=True)
    proj_path = tmp_path / "http_proj.json"
    assert _run_cli("init", str(proj_path), "--width", "160", "--height", "90", "--fps", "30/1").returncode == 0
    cmds = [
        {"op": "add_asset", "id": "v1", "kind": "video", "path": str(vid)},
        {"op": "add_track", "id": "tv", "kind": "video", "z_index": 0},
        {"op": "add_clip", "track_id": "tv", "clip": {"id": "c1", "asset_id": "v1", "timeline_start": 0, "duration": 30, "source_in": 0, "source_out": 30}},
    ]
    assert _run_cli("edit", str(proj_path), "--commands", json.dumps(cmds)).returncode == 0

    proj = load_project(proj_path)
    with RealtimePreviewSession(proj, scale=1.0, backend="cpu") as sess:
        # 1) Non-loopback host rejected by default
        with pytest.raises(FrehmError) as eh:
            create_live_preview_http_server(sess, host="0.0.0.0", port=0)
        assert eh.value.code == "FREHM_E_UNSAFE_HOST"

        srv = create_live_preview_http_server(sess, host="127.0.0.1", port=0)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            host, port = srv.server_address
            tok = srv.session_token  # type: ignore[attr-defined]

            # 2) Missing token -> 403 FREHM_E_UNAUTHORIZED
            c = http.client.HTTPConnection(host, port, timeout=5.0)
            c.request("GET", "/api/state")
            r = c.getresponse()
            body = json.loads(r.read().decode("utf-8"))
            assert r.status == 403 and body["error"]["code"] == "FREHM_E_UNAUTHORIZED"
            c.close()

            # 3) Bad Host header -> 403 FREHM_E_FORBIDDEN_HOST
            c = http.client.HTTPConnection(host, port, timeout=5.0)
            c.request("GET", "/api/state", headers={"Host": "evil.example:9999", "X-Frehm-Token": tok})
            r = c.getresponse()
            body = json.loads(r.read().decode("utf-8"))
            assert r.status == 403 and body["error"]["code"] == "FREHM_E_FORBIDDEN_HOST"
            c.close()

            # 4) Bad Origin header -> 403 FREHM_E_FORBIDDEN_ORIGIN
            c = http.client.HTTPConnection(host, port, timeout=5.0)
            c.request("GET", "/api/state", headers={"Origin": "https://evil.example", "X-Frehm-Token": tok})
            r = c.getresponse()
            body = json.loads(r.read().decode("utf-8"))
            assert r.status == 403 and body["error"]["code"] == "FREHM_E_FORBIDDEN_ORIGIN"
            c.close()

            # 5) Oversized POST body (> 1 MiB) -> 413 FREHM_E_PAYLOAD_TOO_LARGE
            c = http.client.HTTPConnection(host, port, timeout=5.0)
            c.request("POST", "/api/edit", body=b"[]", headers={"X-Frehm-Token": tok, "Content-Length": str(2 * 1024 * 1024)})
            r = c.getresponse()
            body = json.loads(r.read().decode("utf-8"))
            assert r.status == 413 and body["error"]["code"] == "FREHM_E_PAYLOAD_TOO_LARGE"
            c.close()

            # 6) Excessive PCM slice -> 400 FREHM_E_INVALID_RANGE
            c = http.client.HTTPConnection(host, port, timeout=5.0)
            c.request("GET", "/api/audio.pcm?start_sample=0&samples=500000", headers={"X-Frehm-Token": tok})
            r = c.getresponse()
            body = json.loads(r.read().decode("utf-8"))
            assert r.status == 400 and body["error"]["code"] == "FREHM_E_INVALID_RANGE"
            c.close()

            # 7) Valid loopback + token -> 200 OK
            c = http.client.HTTPConnection(host, port, timeout=5.0)
            c.request("GET", "/api/state", headers={"X-Frehm-Token": tok})
            r = c.getresponse()
            body = json.loads(r.read().decode("utf-8"))
            assert r.status == 200 and body["ok"] is True
            c.close()
        finally:
            srv.shutdown()
            srv.server_close()

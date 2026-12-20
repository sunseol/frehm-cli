from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import numpy as np

from frehm.core.text import render_text_rgba
from frehm.media_io import FFmpegMediaIO
from frehm.model import create_empty_project, validate_project


def test_cli_lazy_import_avoids_heavy_unused_modules() -> None:
    """Importing frehm.cli must NOT eagerly pull jsonschema, http.server, preview_player, or demo."""
    code = (
        "import sys, frehm.cli; "
        "heavy = ['jsonschema', 'http.server', 'frehm.preview_player', 'frehm.demo']; "
        "loaded = [m for m in heavy if m in sys.modules]; "
        "assert loaded == [], f'Unexpected eager imports: {loaded}'"
    )
    res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stdout + res.stderr


def test_fast_schema_validator_matches_jsonschema_on_valid_and_invalid_projects() -> None:
    proj = create_empty_project("fast-val-ok", width=320, height=180, fps_num=30, fps_den=1)
    assert validate_project(proj)["ok"] is True

    # Invalid cases must fall through to jsonschema and return structured FREHM_E_SCHEMA_INVALID
    bad_cases = [
        {"schema_version": "2.0", "project_id": "x", "revision": 0, "canvas": {"width": 320, "height": 180, "fps_num": 30, "fps_den": 1}, "assets": {}, "tracks": []},
        {"schema_version": "1.0", "project_id": "", "revision": 0, "canvas": {"width": 320, "height": 180, "fps_num": 30, "fps_den": 1}, "assets": {}, "tracks": []},
        {"schema_version": "1.0", "project_id": "x", "revision": -1, "canvas": {"width": 320, "height": 180, "fps_num": 30, "fps_den": 1}, "assets": {}, "tracks": []},
        {"schema_version": "1.0", "project_id": "x", "revision": 0, "canvas": {"width": 320, "height": 180, "fps_num": 30, "fps_den": 1, "bg_rgb": [0, 0, 999]}, "assets": {}, "tracks": []},
        {"schema_version": "1.0", "project_id": "x", "revision": 0, "canvas": {"width": 320, "height": 180, "fps_num": 30, "fps_den": 1}, "assets": {}, "tracks": [{"id": "t1", "kind": "unknown", "clips": []}]},
    ]
    for bad in bad_cases:
        out = validate_project(bad)
        assert out["ok"] is False
        assert any(e["code"] == "FREHM_E_SCHEMA_INVALID" for e in out["errors"]), out


def test_async_prefetch_reader_exact_frame_parity_and_clean_close(tmp_path: Path) -> None:
    vid = tmp_path / "sample.mp4"
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=30:duration=1",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18", "-pix_fmt", "yuv420p", "-g", "15",
            str(vid),
        ],
        check=True,
    )
    io = FFmpegMediaIO()
    pr = io.probe_media(vid)
    assert pr.frame_count == 30

    # Independent raw ffmpeg reference decode
    raw = subprocess.check_output(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", str(vid), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    )
    ref = np.frombuffer(raw, dtype=np.uint8).reshape(30, 90, 160, 3)

    rdr = io.open_video_reader(vid, probe=pr)
    try:
        for i in range(30):
            got = rdr.get_frame(i)
            assert np.array_equal(got, ref[i]), f"Frame {i} diverged from raw ffmpeg reference"
        # Backward seek & clean close
        got0 = rdr.get_frame(0)
        assert np.array_equal(got0, ref[0])
    finally:
        rdr.close()
    assert rdr._proc is None
    assert rdr._reader_thread is None


def test_text_glyph_cache_deterministic_exact() -> None:
    a = render_text_rgba("한글 자막 캐시 100% 동일성 검증!", font_size=30, stroke_px=1)
    b = render_text_rgba("한글 자막 캐시 100% 동일성 검증!", font_size=30, stroke_px=1)
    assert np.array_equal(a, b)

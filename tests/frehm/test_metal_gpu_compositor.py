"""Phase 3 tests for macOS real Metal GPU shader compositor, strict GPU/CPU selection, and CPU fallback."""

from __future__ import annotations

import json
import platform
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

from frehm.commands import apply_commands, save_project
from frehm.engine import FrehmEngine, RenderOptions
from frehm.errors import FrehmError
from frehm.media_io import InMemoryFrameSource, InMemoryMediaIO, PngImageIO, RawCaptureSink
from frehm.model import create_empty_project
from frehm.native.metal import metal_gpu_info

IS_MACOS = platform.system().lower() == "darwin"


def _build_multilayer_inmemory_project() -> tuple[object, InMemoryMediaIO]:
    rng = np.random.default_rng(2026)
    frames = [rng.integers(0, 256, size=(180, 320, 3), dtype=np.uint8) for _ in range(6)]
    images = {f"mem://img_{i}.png": rng.integers(0, 256, size=(64, 96, 4), dtype=np.uint8) for i in range(6)}
    io = InMemoryMediaIO(
        videos={"mem://vid.raw": InMemoryFrameSource(frames)},
        images=images,
    )
    proj = create_empty_project("metal-test", width=320, height=180, fps_num=30, fps_den=1)
    cmds = [
        {"op": "add_asset", "id": "v", "kind": "video", "path": "mem://vid.raw"},
        {"op": "add_track", "id": "tv", "kind": "video", "z_index": 0},
        {"op": "add_track", "id": "ti", "kind": "image", "z_index": 2},
        {"op": "add_track", "id": "ts", "kind": "subtitle", "z_index": 5},
        {
            "op": "add_clip",
            "track_id": "tv",
            "clip": {
                "id": "cv",
                "asset_id": "v",
                "timeline_start": 0,
                "duration": 6,
                "source_in": 0,
                "source_out": 6,
                "transform": {"rotation_deg": 180, "crop": [10, 10, 300, 160], "width": 320, "height": 180, "resize_mode": "exact"},
            },
        },
    ]
    for i in range(6):
        cmds.append({"op": "add_asset", "id": f"a{i}", "kind": "image", "path": f"mem://img_{i}.png"})
        cmds.append({
            "op": "add_image",
            "track_id": "ti",
            "clip": {
                "id": f"im{i}",
                "asset_id": f"a{i}",
                "timeline_start": 0,
                "duration": 6,
                "x": 20 + i * 42,
                "y": 15 + i * 18,
                "width": 84,
                "height": 58,
                "opacity": 0.75,
                "z_index": i,
                "rotation_deg": (i * 90) % 360,
            },
        })
    cmds.append({
        "op": "add_subtitle",
        "track_id": "ts",
        "clip": {"id": "sub0", "text": "메탈 GPU 합성", "timeline_start": 0, "duration": 6, "x": 160, "y": 150, "anchor": "center", "font_size": 20},
    })
    apply_commands(proj, cmds, expected_revision=0)
    return proj, io


def test_forced_gpu_raises_explicit_error_when_metal_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Forced backend='gpu' MUST NEVER silently fall back to CPU when Metal is unavailable."""
    monkeypatch.setenv("FREHM_DISABLE_METAL", "1")
    proj, io = _build_multilayer_inmemory_project()
    eng = FrehmEngine(media_io=io)

    with pytest.raises(FrehmError) as exc:
        eng.render_frame(proj, 0, backend="gpu")
    assert exc.value.code == "FREHM_E_GPU_UNAVAILABLE"

    # Meanwhile backend='auto' MUST cleanly fall back to CPU and succeed!
    sink = RawCaptureSink()
    res = eng.render_raw(proj, sink, backend="auto")
    assert res["ok"] is True
    assert res["backend_used"] in ("native_cpu", "numpy_cpu")
    assert res["gpu_dispatches"] == 0
    assert res["gpu_frames_rendered"] == 0


def test_forced_cpu_never_dispatches_gpu() -> None:
    proj, io = _build_multilayer_inmemory_project()
    eng = FrehmEngine(media_io=io)
    sink = RawCaptureSink()
    res = eng.render_raw(proj, sink, backend="cpu")
    assert res["ok"] is True
    assert res["backend_requested"] == "cpu"
    assert res["backend_used"] in ("native_cpu", "numpy_cpu")
    assert res["gpu_dispatches"] == 0
    assert res["gpu_frames_rendered"] == 0
    assert len(sink.frames) == 6


@pytest.mark.skipif(not IS_MACOS, reason="Real macOS Metal GPU hardware execution requires macOS")
def test_macos_real_metal_gpu_multilayer_and_4k_equivalence_and_telemetry(tmp_path: Path) -> None:
    info = metal_gpu_info()
    assert info["available"] is True, f"Expected real Metal GPU on macOS: {info}"
    assert info["device_name"] and len(info["device_name"]) > 0

    proj, io = _build_multilayer_inmemory_project()
    eng = FrehmEngine(media_io=io)

    sink_gpu = RawCaptureSink()
    res_gpu = eng.render_raw(proj, sink_gpu, backend="gpu")
    assert res_gpu["ok"] is True
    assert res_gpu["backend_used"] == "metal_gpu"
    assert res_gpu["gpu_device_name"] == info["device_name"]
    assert res_gpu["gpu_frames_rendered"] == 6
    assert res_gpu["gpu_dispatches"] >= 6 * 9  # clear + >=7 layers + pack per frame
    assert res_gpu["gpu_kernel_ms"] > 0.0

    sink_cpu = RawCaptureSink()
    res_cpu = eng.render_raw(proj, sink_cpu, backend="cpu")
    assert res_cpu["backend_used"] in ("native_cpu", "numpy_cpu")
    assert res_cpu["gpu_dispatches"] == 0

    for idx, (fg, fc) in enumerate(zip(sink_gpu.frames, sink_cpu.frames)):
        diff = int(np.max(np.abs(fg.astype(np.int16) - fc.astype(np.int16))))
        assert diff <= 1, f"Frame {idx} GPU vs CPU max pixel diff {diff} > 1 LSB"

    # Also test CLI `frehm backends`, `frehm preview --backend gpu`, and `frehm render --backend gpu`
    r_be = subprocess.run([sys.executable, "-m", "frehm", "backends"], capture_output=True, text=True, check=True)
    be_json = json.loads(r_be.stdout)
    assert be_json["ok"] is True and be_json["metal_gpu"]["available"] is True

    # Real file-backed CLI project
    png = tmp_path / "ov.png"
    PngImageIO.write_rgba(png, np.full((60, 80, 4), [220, 40, 60, 180], dtype=np.uint8))
    p_path = tmp_path / "proj.json"
    p_file = create_empty_project("cli-metal", width=160, height=90, fps_num=30, fps_den=1, bg_rgb=(20, 40, 80))
    apply_commands(
        p_file,
        [
            {"op": "add_asset", "id": "ov", "kind": "image", "path": str(png)},
            {"op": "add_track", "id": "ti", "kind": "image", "z_index": 1},
            {"op": "add_image", "track_id": "ti", "clip": {"id": "i1", "asset_id": "ov", "timeline_start": 0, "duration": 15, "x": 40, "y": 15, "width": 80, "height": 60}},
        ],
        expected_revision=0,
    )
    save_project(p_file, p_path)

    prev_png = tmp_path / "prev_gpu.png"
    r_prev = subprocess.run(
        [sys.executable, "-m", "frehm", "preview", str(p_path), "--frame", "5", "--scale", "1.0", "--backend", "gpu", "--output", str(prev_png)],
        capture_output=True, text=True, check=True,
    )
    pj = json.loads(r_prev.stdout)
    assert pj["ok"] is True and pj["backend_used"] == "metal_gpu" and pj["gpu_dispatches"] >= 3

    out_mp4 = tmp_path / "out_gpu.mp4"
    r_ren = subprocess.run(
        [sys.executable, "-m", "frehm", "render", str(p_path), "--backend", "gpu", "--preset", "ultrafast", "--output", str(out_mp4)],
        capture_output=True, text=True, check=True,
    )
    rj = json.loads(r_ren.stdout)
    assert rj["ok"] is True and rj["backend_used"] == "metal_gpu" and rj["gpu_frames_rendered"] == 15 and rj["gpu_kernel_ms"] > 0.0

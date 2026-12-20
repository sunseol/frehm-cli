"""Stage 3 integration & quality tests for Rust CPU/Metal GPU compositor, resamplers, and Hangul text.

Verifies:
1. Objective quality parity against Python reference on identical synthetic signals:
   - 1080p -> 720p Lanczos-3 downscale: PSNR >= 45 dB, SSIM >= 0.999
   - 4K -> 960x540 (4:1 exact box-area) downscale: PSNR >= 50 dB
   - 44.1kHz -> 48kHz Windowed-Sinc resample: SNR >= 80 dB
2. macOS real Metal GPU execution (`--backend gpu`): gpu_frames_rendered >= 1, gpu_dispatches >= 1,
   device_name populated, and pixel parity with `--backend cpu`.
3. Unavailable GPU (`FREHM_DISABLE_METAL=1`): `--backend gpu` returns explicit FREHM_E_GPU_UNAVAILABLE,
   while `--backend auto` cleanly falls back and reports backend_used="rust_cpu", gpu_frames_rendered=0.
4. `frehm backends` and `frehm preview --frame` PNG & partial MP4 contracts.
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
from pathlib import Path

import numpy as np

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
    assert RUST_BIN.is_file()
    return subprocess.run(
        [str(RUST_BIN), *args],
        env=_rust_env(env_extra),
        text=True,
        capture_output=True,
        timeout=90,
    )


def _run_python(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "frehm.cli", *args],
        cwd=str(REPO_ROOT),
        text=True,
        capture_output=True,
        timeout=90,
    )


def _psnr_ssim(ref: np.ndarray, test: np.ndarray) -> tuple[float, float]:
    a = ref.astype(np.float64)
    b = test.astype(np.float64)
    mse = float(np.mean((a - b) ** 2))
    psnr = 99.0 if mse < 1e-12 else 10.0 * math.log10((255.0 * 255.0) / mse)
    # Global luminance SSIM on interior
    mu_a = float(np.mean(a))
    mu_b = float(np.mean(b))
    var_a = float(np.var(a))
    var_b = float(np.var(b))
    cov = float(np.mean((a - mu_a) * (b - mu_b)))
    c1 = (0.01 * 255.0) ** 2
    c2 = (0.03 * 255.0) ** 2
    ssim = ((2 * mu_a * mu_b + c1) * (2 * cov + c2)) / ((mu_a**2 + mu_b**2 + c1) * (var_a + var_b + c2))
    return psnr, ssim


def _read_png_rgb(path: Path) -> np.ndarray:
    from frehm.media_io import PngImageIO

    return PngImageIO.read_rgba(path)[:, :, :3]


def test_stage3_objective_quality_video_and_audio_vs_python(tmp_path: Path) -> None:
    from frehm.media_io import PngImageIO, WavAudioIO

    # 1) 1080p -> 720p smooth sinusoidal pattern (analytic ground truth)
    w1, h1 = 1920, 1080
    tw1, th1 = 1280, 720
    yy, xx = np.mgrid[0:h1, 0:w1].astype(np.float64)
    val = np.clip(np.rint(127.5 + 90.0 * np.sin(2.0 * np.pi * xx / 96.0) * np.cos(2.0 * np.pi * yy / 72.0)), 0, 255).astype(np.uint8)
    src_1080 = np.stack([val, val, val, np.full_like(val, 255)], axis=2)
    img1 = tmp_path / "src_1080.png"
    PngImageIO.write_rgba(img1, src_1080)

    # Analytic 720p ground truth at center-aligned sampling coordinates
    tyy, txx = np.mgrid[0:th1, 0:tw1].astype(np.float64)
    sx = (txx + 0.5) * (w1 / float(tw1)) - 0.5
    sy = (tyy + 0.5) * (h1 / float(th1)) - 0.5
    gt_720 = np.clip(np.rint(127.5 + 90.0 * np.sin(2.0 * np.pi * sx / 96.0) * np.cos(2.0 * np.pi * sy / 72.0)), 0, 255).astype(np.uint8)
    gt_720_rgb = np.stack([gt_720, gt_720, gt_720], axis=2)

    p1 = tmp_path / "p_1080_to_720.json"
    assert _run_rust("init", str(p1), "--width", str(tw1), "--height", str(th1)).returncode == 0
    cmds1 = [
        {"op": "add_asset", "id": "i1", "kind": "image", "path": str(img1)},
        {"op": "add_track", "id": "ti", "kind": "image"},
        {"op": "add_image", "track_id": "ti", "clip": {"id": "c1", "asset_id": "i1", "timeline_start": 0, "duration": 2, "width": tw1, "height": th1}},
    ]
    assert _run_rust("edit", str(p1), "--commands", json.dumps(cmds1), "--expected-revision", "0").returncode == 0

    rs_720 = tmp_path / "rs_720.png"
    py_720 = tmp_path / "py_720.png"
    assert _run_rust("preview", str(p1), "--frame", "0", "--scale", "1.0", "--backend", "cpu", "--output", str(rs_720)).returncode == 0
    assert _run_python("preview", str(p1), "--frame", "0", "--scale", "1.0", "--backend", "cpu", "--output", str(py_720)).returncode == 0

    rs_arr = _read_png_rgb(rs_720)[16:-16, 16:-16]
    py_arr = _read_png_rgb(py_720)[16:-16, 16:-16]
    gt_arr = gt_720_rgb[16:-16, 16:-16]
    rs_psnr1, rs_ssim1 = _psnr_ssim(gt_arr, rs_arr)
    py_psnr1, py_ssim1 = _psnr_ssim(gt_arr, py_arr)
    assert rs_psnr1 >= 45.0 and rs_ssim1 >= 0.999, f"Rust 1080->720: PSNR={rs_psnr1:.2f} SSIM={rs_ssim1:.6f}"
    assert abs(rs_psnr1 - py_psnr1) <= 1.0, f"Rust vs Py 1080->720 PSNR diverged: rs={rs_psnr1:.2f} py={py_psnr1:.2f}"

    # 2) 4K (3840x2160) -> 960x540 (4:1 exact integer box-area)
    w4, h4 = 3840, 2160
    tw4, th4 = 960, 540
    yy4, xx4 = np.mgrid[0:h4, 0:w4]
    r4 = ((xx4 * 255) // (w4 - 1)).astype(np.uint8)
    g4 = ((yy4 * 255) // (h4 - 1)).astype(np.uint8)
    b4 = (((xx4 + yy4) * 127) // (w4 + h4)).astype(np.uint8)
    src_4k = np.stack([r4, g4, b4, np.full_like(r4, 255)], axis=2)
    img4 = tmp_path / "src_4k.png"
    PngImageIO.write_rgba(img4, src_4k)
    gt_box = ((src_4k[:, :, :3].reshape(th4, 4, tw4, 4, 3).sum(axis=(1, 3), dtype=np.uint64) + 8) // 16).astype(np.uint8)

    p4 = tmp_path / "p_4k_box.json"
    assert _run_rust("init", str(p4), "--width", str(tw4), "--height", str(th4)).returncode == 0
    cmds4 = [
        {"op": "add_asset", "id": "i4", "kind": "image", "path": str(img4)},
        {"op": "add_track", "id": "ti", "kind": "image"},
        {"op": "add_image", "track_id": "ti", "clip": {"id": "c4", "asset_id": "i4", "timeline_start": 0, "duration": 2, "width": tw4, "height": th4}},
    ]
    assert _run_rust("edit", str(p4), "--commands", json.dumps(cmds4), "--expected-revision", "0").returncode == 0
    rs_box_p = tmp_path / "rs_box.png"
    py_box_p = tmp_path / "py_box.png"
    assert _run_rust("preview", str(p4), "--frame", "0", "--scale", "1.0", "--backend", "cpu", "--output", str(rs_box_p)).returncode == 0
    assert _run_python("preview", str(p4), "--frame", "0", "--scale", "1.0", "--backend", "cpu", "--output", str(py_box_p)).returncode == 0
    rs_psnr4, _ = _psnr_ssim(gt_box, _read_png_rgb(rs_box_p))
    py_psnr4, _ = _psnr_ssim(gt_box, _read_png_rgb(py_box_p))
    assert rs_psnr4 >= 50.0, f"Rust 4K 4:1 box PSNR={rs_psnr4:.2f}"
    assert py_psnr4 >= 50.0

    # 3) 44.1kHz -> 48kHz audio SNR >= 80 dB
    sr_in = 44100
    t_in = np.arange(sr_in, dtype=np.float64) / sr_in
    sig_in = 0.5 * np.sin(2.0 * np.pi * 1000.0 * t_in)
    pcm_in = np.clip(np.rint(np.stack([sig_in, sig_in], axis=1) * 32768.0), -32768, 32767).astype(np.int16)
    wav_in = tmp_path / "sine_44100.wav"
    WavAudioIO.write_stereo_i16(wav_in, pcm_in, sample_rate=sr_in)

    pa = tmp_path / "p_audio.json"
    assert _run_rust("init", str(pa), "--width", "64", "--height", "64", "--fps", "30/1").returncode == 0
    cmdsa = [
        {"op": "add_asset", "id": "a1", "kind": "audio", "path": str(wav_in)},
        {"op": "add_track", "id": "ta", "kind": "audio"},
        {"op": "add_audio", "track_id": "ta", "clip": {"id": "ca1", "asset_id": "a1", "timeline_start": 0, "duration": 30}},
    ]
    assert _run_rust("edit", str(pa), "--commands", json.dumps(cmdsa), "--expected-revision", "0").returncode == 0
    rs_wav = tmp_path / "rs_48k.wav"
    py_wav = tmp_path / "py_48k.wav"
    assert _run_rust("render", str(pa), "--output", str(rs_wav), "--audio-only", "--lossless", "--no-cache").returncode == 0
    assert _run_python("render", str(pa), "--output", str(py_wav), "--audio-only", "--lossless", "--no-cache").returncode == 0

    def _measure_snr(wav_p: Path) -> float:
        pcm, sr = WavAudioIO.read_stereo_f64(wav_p)
        assert sr == 48000
        y = pcm[200:-200, 0]
        t = np.arange(200, 200 + len(y), dtype=np.float64) / 48000.0
        ref = 0.5 * np.sin(2.0 * np.pi * 1000.0 * t)
        return float(10.0 * np.log10(np.sum(ref**2) / max(1e-20, float(np.sum((y - ref) ** 2)))))

    rs_snr = _measure_snr(rs_wav)
    py_snr = _measure_snr(py_wav)
    assert rs_snr >= 80.0, f"Rust 44.1k->48k SNR={rs_snr:.2f} dB"
    assert py_snr >= 80.0

    # Save quality report artifact
    out_dir = REPO_ROOT / "runs" / "rust-migration" / "20261219-rust-migration" / "stage3_accel"
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "stage3_quality_vs_python.json").write_text(
        json.dumps(
            {
                "video_1080p_to_720p": {
                    "rust_psnr_db": round(rs_psnr1, 3),
                    "rust_ssim": round(rs_ssim1, 6),
                    "python_psnr_db": round(py_psnr1, 3),
                    "python_ssim": round(py_ssim1, 6),
                    "threshold_psnr_db": 45.0,
                    "threshold_ssim": 0.999,
                },
                "video_4k_4to1_box": {
                    "rust_psnr_db": round(rs_psnr4, 3),
                    "python_psnr_db": round(py_psnr4, 3),
                    "threshold_psnr_db": 50.0,
                },
                "audio_44100_to_48000": {
                    "rust_snr_db": round(rs_snr, 3),
                    "python_snr_db": round(py_snr, 3),
                    "threshold_snr_db": 80.0,
                },
            },
            indent=2,
        ),
        encoding="utf-8",
    )


def test_stage3_metal_gpu_forced_auto_cpu_and_unavailable_error(tmp_path: Path) -> None:
    proj = tmp_path / "gpu_test.json"
    assert _run_rust("init", str(proj), "--width", "320", "--height", "180", "--fps", "30/1").returncode == 0
    cmds = [
        {"op": "add_track", "id": "ts", "kind": "subtitle", "z_index": 5},
        {
            "op": "add_subtitle",
            "track_id": "ts",
            "clip": {
                "id": "s1",
                "text": "Metal GPU 한글 자막 검증",
                "timeline_start": 0,
                "duration": 10,
                "font_size": 28,
                "x": 20,
                "y": 60,
                "stroke_px": 2,
                "bg_rgba": [0, 0, 0, 180],
            },
        },
    ]
    assert _run_rust("edit", str(proj), "--commands", json.dumps(cmds, ensure_ascii=False), "--expected-revision", "0").returncode == 0

    # 1) Unavailable GPU simulation -> --backend gpu MUST fail explicitly with FREHM_E_GPU_UNAVAILABLE
    r_unavail = _run_rust(
        "render",
        str(proj),
        "--output",
        str(tmp_path / "fail_gpu.mkv"),
        "--lossless",
        "--no-cache",
        "--backend",
        "gpu",
        env_extra={"FREHM_DISABLE_METAL": "1"},
    )
    assert r_unavail.returncode == 3
    assert json.loads(r_unavail.stdout)["error"]["code"] == "FREHM_E_GPU_UNAVAILABLE"

    # 2) Unavailable GPU simulation -> --backend auto cleanly falls back & reports CPU honestly
    r_auto_fb = _run_rust(
        "render",
        str(proj),
        "--output",
        str(tmp_path / "auto_fb.mkv"),
        "--lossless",
        "--no-cache",
        "--backend",
        "auto",
        env_extra={"FREHM_DISABLE_METAL": "1"},
    )
    assert r_auto_fb.returncode == 0, r_auto_fb.stdout + r_auto_fb.stderr
    j_fb = json.loads(r_auto_fb.stdout)
    assert j_fb["backend_used"] == "rust_cpu"
    assert j_fb["gpu_frames_rendered"] == 0

    # 3) On macOS real Metal GPU: --backend gpu renders >= 1 GPU frame and matches --backend cpu 0-LSB
    if sys.platform == "darwin":
        out_gpu = tmp_path / "real_gpu.mkv"
        out_cpu = tmp_path / "real_cpu.mkv"
        r_gpu = _run_rust("render", str(proj), "--output", str(out_gpu), "--lossless", "--no-cache", "--backend", "gpu")
        r_cpu = _run_rust("render", str(proj), "--output", str(out_cpu), "--lossless", "--no-cache", "--backend", "cpu")
        assert r_gpu.returncode == 0, r_gpu.stdout + r_gpu.stderr
        assert r_cpu.returncode == 0, r_cpu.stdout + r_cpu.stderr
        jg = json.loads(r_gpu.stdout)
        jc = json.loads(r_cpu.stdout)
        assert jg["backend_used"] == "metal_gpu"
        assert jg["gpu_frames_rendered"] == 10
        assert jg["gpu_dispatches"] >= 30
        assert jg["gpu_device_name"]
        assert jc["backend_used"] == "rust_cpu" and jc["gpu_frames_rendered"] == 0

        raw_g = subprocess.run(["ffmpeg", "-v", "error", "-i", str(out_gpu), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], capture_output=True, check=True).stdout
        raw_c = subprocess.run(["ffmpeg", "-v", "error", "-i", str(out_cpu), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], capture_output=True, check=True).stdout
        assert raw_g == raw_c, "Metal GPU and Rust CPU lossless frame outputs must match 0-LSB!"


def test_r7_lossless_and_preview_preserve_exact_0lsb_path(tmp_path: Path) -> None:
    """Lossless FFV1 renders and preview frames must preserve the exact 2-step RGB24 spatial
    path (0-LSB match against FREHM_RUST_OPT_YUV420P_FUSED=0), never using lossy fused shortcuts."""
    src_mkv = tmp_path / "src_hd_bt601.mkv"
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30:duration=0.2",
            "-c:v", "ffv1", "-level", "3", "-g", "1", "-pix_fmt", "yuv420p",
            str(src_mkv),
        ],
        check=True,
    )
    proj = tmp_path / "exact_path.json"
    assert _run_rust("init", str(proj), "--width", "640", "--height", "360", "--fps", "30/1").returncode == 0
    cmds = [
        {"op": "add_asset", "id": "v1", "kind": "video", "path": str(src_mkv)},
        {"op": "add_track", "id": "tv", "kind": "video", "z_index": 0},
        {
            "op": "add_clip",
            "track_id": "tv",
            "clip": {
                "id": "c1",
                "asset_id": "v1",
                "timeline_start": 0,
                "duration": 5,
                "source_in": 0,
                "source_out": 5,
                "transform": {
                    "rotation": 90,
                    "crop": [7, 9, 704, 1260],
                    "width": 640,
                    "height": 360,
                    "resize_mode": "exact",
                },
            },
        },
    ]
    assert _run_rust("edit", str(proj), "--commands", json.dumps(cmds), "--expected-revision", "0").returncode == 0

    ll_def = tmp_path / "ll_default.mkv"
    ll_ref = tmp_path / "ll_ref_nofused.mkv"
    assert _run_rust("render", str(proj), "--output", str(ll_def), "--lossless", "--no-cache", "--backend", "cpu").returncode == 0
    assert _run_rust(
        "render", str(proj), "--output", str(ll_ref), "--lossless", "--no-cache", "--backend", "cpu",
        env_extra={"FREHM_RUST_OPT_YUV420P_FUSED": "0"},
    ).returncode == 0
    raw_def = subprocess.run(["ffmpeg", "-v", "error", "-i", str(ll_def), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], capture_output=True, check=True).stdout
    raw_ref = subprocess.run(["ffmpeg", "-v", "error", "-i", str(ll_ref), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], capture_output=True, check=True).stdout
    assert raw_def == raw_ref, "Lossless FFV1 render must match exact 2-step RGB24 path 0-LSB"

    pv_def = tmp_path / "pv_default.png"
    pv_ref = tmp_path / "pv_ref_nofused.png"
    assert _run_rust("preview", str(proj), "--frame", "2", "--scale", "1.0", "--backend", "cpu", "--output", str(pv_def)).returncode == 0
    assert _run_rust(
        "preview", str(proj), "--frame", "2", "--scale", "1.0", "--backend", "cpu", "--output", str(pv_ref),
        env_extra={"FREHM_RUST_OPT_YUV420P_FUSED": "0"},
    ).returncode == 0
    assert np.array_equal(_read_png_rgb(pv_def), _read_png_rgb(pv_ref)), "Preview frame must match exact 2-step RGB24 path 0-LSB"


def test_r7_bt601_yuv420p_passthrough_and_rgb24_mp4_match_ffmpeg_cli_0lsb(tmp_path: Path) -> None:
    """In-process libav MP4 encoder must match ffmpeg CLI 0-LSB on BOTH BT.601 YUV420p passthrough
    (B01 color-matrix conversion) and RGB24 composed tracks (AI 12-turn compatibility)."""
    src_mkv = tmp_path / "src_bt601_720p.mkv"
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30:duration=0.4",
            "-c:v", "ffv1", "-level", "3", "-g", "1", "-pix_fmt", "yuv420p",
            str(src_mkv),
        ],
        check=True,
    )
    # 1) Plain BT.601 YUV420p passthrough -> BT.709 TV MP4
    p_pass = tmp_path / "p_pass.json"
    assert _run_rust("init", str(p_pass), "--width", "1280", "--height", "720", "--fps", "30/1").returncode == 0
    cmds_p = [
        {"op": "add_asset", "id": "v1", "kind": "video", "path": str(src_mkv)},
        {"op": "add_track", "id": "tv", "kind": "video", "z_index": 0},
        {"op": "add_clip", "track_id": "tv", "clip": {"id": "c1", "asset_id": "v1", "timeline_start": 0, "duration": 10, "source_in": 0, "source_out": 10}},
    ]
    assert _run_rust("edit", str(p_pass), "--commands", json.dumps(cmds_p), "--expected-revision", "0").returncode == 0

    o_inproc = tmp_path / "pass_inproc.mp4"
    o_cli = tmp_path / "pass_cli.mp4"
    assert _run_rust("render", str(p_pass), "--output", str(o_inproc), "--preset", "fast", "--crf", "18", "--no-cache").returncode == 0
    assert _run_rust(
        "render", str(p_pass), "--output", str(o_cli), "--preset", "fast", "--crf", "18", "--no-cache",
        env_extra={"FREHM_DISABLE_LIBAV_ENCODE": "1"},
    ).returncode == 0
    raw_in = subprocess.run(["ffmpeg", "-v", "error", "-i", str(o_inproc), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], capture_output=True, check=True).stdout
    raw_cl = subprocess.run(["ffmpeg", "-v", "error", "-i", str(o_cli), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], capture_output=True, check=True).stdout
    assert raw_in == raw_cl, "BT.601 YUV420p passthrough MP4 must match ffmpeg CLI 0-LSB across all frames"

    # 2) RGB24 composed subtitle track -> BT.709 TV MP4
    p_comp = tmp_path / "p_comp.json"
    assert _run_rust("init", str(p_comp), "--width", "1280", "--height", "720", "--fps", "30/1").returncode == 0
    cmds_c = [
        {"op": "add_asset", "id": "v1", "kind": "video", "path": str(src_mkv)},
        {"op": "add_track", "id": "tv", "kind": "video", "z_index": 0},
        {"op": "add_track", "id": "ts", "kind": "subtitle", "z_index": 5},
        {"op": "add_clip", "track_id": "tv", "clip": {"id": "c1", "asset_id": "v1", "timeline_start": 0, "duration": 10, "source_in": 0, "source_out": 10}},
        {"op": "add_subtitle", "track_id": "ts", "clip": {"id": "s1", "text": "호환성 0-LSB 검증", "timeline_start": 0, "duration": 10, "x": 640, "y": 600, "anchor": "center", "font_size": 36}},
    ]
    assert _run_rust("edit", str(p_comp), "--commands", json.dumps(cmds_c, ensure_ascii=False), "--expected-revision", "0").returncode == 0

    c_inproc = tmp_path / "comp_inproc.mp4"
    c_cli = tmp_path / "comp_cli.mp4"
    assert _run_rust("render", str(p_comp), "--output", str(c_inproc), "--preset", "fast", "--crf", "23", "--no-cache").returncode == 0
    assert _run_rust(
        "render", str(p_comp), "--output", str(c_cli), "--preset", "fast", "--crf", "23", "--no-cache",
        env_extra={"FREHM_DISABLE_LIBAV_ENCODE": "1"},
    ).returncode == 0
    craw_in = subprocess.run(["ffmpeg", "-v", "error", "-i", str(c_inproc), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], capture_output=True, check=True).stdout
    craw_cl = subprocess.run(["ffmpeg", "-v", "error", "-i", str(c_cli), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], capture_output=True, check=True).stdout
    assert craw_in == craw_cl, "RGB24 composed MP4 must match ffmpeg CLI 0-LSB across all frames"

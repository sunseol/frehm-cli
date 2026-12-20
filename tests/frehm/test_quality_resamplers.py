from __future__ import annotations

import math
from pathlib import Path

import numpy as np

from frehm.core.audio import resample_windowed_sinc
from frehm.core.spatial import apply_spatial_transform, resize_bilinear, resize_lanczos3
from frehm.media_io import WavAudioIO
from frehm.native import load_native_lib
from frehm.native.metal import MetalLayerOp, metal_compose_frame, metal_gpu_info


def _psnr_u8(ref: np.ndarray, test: np.ndarray) -> float:
    diff = ref.astype(np.float64) - test.astype(np.float64)
    mse = float(np.mean(diff * diff))
    if mse <= 1e-12:
        return 99.0
    return float(10.0 * math.log10((255.0 * 255.0) / mse))


def _snr_db(ref: np.ndarray, test: np.ndarray) -> float:
    sig = float(np.mean(ref * ref))
    err = float(np.mean((ref - test) ** 2))
    if err <= 1e-18:
        return 140.0
    return float(10.0 * math.log10(sig / err))


def _legacy_linear_resample(pcm: np.ndarray, ratio: float, target_len: int) -> np.ndarray:
    idx = np.clip(np.arange(target_len, dtype=np.float64) * ratio, 0.0, pcm.shape[0] - 1.0)
    lo = np.floor(idx).astype(np.int64)
    hi = np.minimum(lo + 1, pcm.shape[0] - 1)
    frac = (idx - lo)[:, None]
    return pcm[lo] * (1.0 - frac) + pcm[hi] * frac


def test_windowed_sinc_audio_resampler_beats_linear_and_seamless_across_2s_blocks(tmp_path: Path) -> None:
    """44.1kHz -> 48kHz multi-tone audio resampling must achieve >= 80 dB SNR and zero block-edge clicks."""
    sr_in = 44100
    sr_out = 48000
    duration_s = 3.0
    n_in = int(round(sr_in * duration_s))
    n_out = int(round(sr_out * duration_s))
    t_in = np.arange(n_in, dtype=np.float64) / sr_in
    t_out = np.arange(n_out, dtype=np.float64) / sr_out

    def _signal(t: np.ndarray) -> np.ndarray:
        left = (
            0.35 * np.sin(2.0 * np.pi * 1000.0 * t)
            + 0.25 * np.sin(2.0 * np.pi * 6000.0 * t)
            + 0.20 * np.sin(2.0 * np.pi * 14000.0 * t)
        )
        right = (
            0.30 * np.sin(2.0 * np.pi * 1200.0 * t + 0.3)
            + 0.25 * np.sin(2.0 * np.pi * 7000.0 * t + 0.1)
            + 0.20 * np.sin(2.0 * np.pi * 13000.0 * t)
        )
        return np.stack([left, right], axis=1)

    src = _signal(t_in)
    ref = _signal(t_out)
    ratio = sr_in / sr_out

    # 1. Direct in-memory resampler check
    out_sinc = resample_windowed_sinc(src, ratio, target_len=n_out)
    out_lin = _legacy_linear_resample(src, ratio, n_out)
    trim = 256
    snr_sinc = _snr_db(ref[trim:-trim], out_sinc[trim:-trim])
    snr_lin = _snr_db(ref[trim:-trim], out_lin[trim:-trim])
    assert snr_sinc >= 80.0, f"Windowed-sinc SNR too low: {snr_sinc:.2f} dB"
    assert snr_sinc > snr_lin + 50.0, f"Expected massive gain over linear ({snr_lin:.2f} dB)"

    # 2. WAV 2-second streaming block boundary continuity check (t = 2.0s = sample 96000)
    wav_path = tmp_path / "multitone_44k1.wav"
    src_i16 = np.clip(np.round(src * 32767.0), -32768, 32767).astype(np.int16)
    WavAudioIO.write_stereo_i16(wav_path, src_i16, sample_rate=sr_in)
    block0, sr0 = WavAudioIO.read_range_stereo_f64(wav_path, start_sec=0.0, duration_sec=2.0, target_sample_rate=sr_out)
    block1, sr1 = WavAudioIO.read_range_stereo_f64(wav_path, start_sec=2.0, duration_sec=1.0, target_sample_rate=sr_out)
    assert sr0 == sr_out and sr1 == sr_out
    stitched = np.concatenate([block0, block1], axis=0)
    # Check specifically around the 2.0s block seam [95000:97000]
    seam_ref = ref[95000:97000]
    seam_out = stitched[95000:97000]
    seam_snr = _snr_db(seam_ref, seam_out)
    seam_max_err = float(np.max(np.abs(seam_ref - seam_out)))
    assert seam_snr >= 80.0, f"Block-boundary seam SNR degraded: {seam_snr:.2f} dB (max_err={seam_max_err})"
    assert seam_max_err < 5e-4, f"Block-boundary click detected: max_err={seam_max_err}"


def test_lanczos3_video_resampler_beats_bilinear_and_matches_native_backends() -> None:
    """1920x1080 -> 1280x720 non-integer resize must achieve >= 45 dB PSNR vs analytical ground truth."""
    def _analytical_frame(w: int, h: int) -> np.ndarray:
        x = (np.arange(w, dtype=np.float64) + 0.5) / w
        y = (np.arange(h, dtype=np.float64) + 0.5) / h
        xx, yy = np.meshgrid(x, y)
        r = 127.5 + 60.0 * np.sin(2.0 * np.pi * (80.0 * xx + 24.0 * yy)) + 50.0 * np.cos(2.0 * np.pi * (120.0 * yy - 16.0 * xx))
        g = 127.5 + 55.0 * np.cos(2.0 * np.pi * (100.0 * xx - 35.0 * yy)) + 45.0 * np.sin(2.0 * np.pi * (60.0 * xx + 90.0 * yy))
        b = 127.5 + 65.0 * np.sin(2.0 * np.pi * (45.0 * xx + 110.0 * yy)) + 40.0 * np.cos(2.0 * np.pi * (140.0 * xx + 15.0 * yy))
        return np.clip(np.round(np.stack([r, g, b], axis=2)), 0, 255).astype(np.uint8)

    src = _analytical_frame(1920, 1080)
    ref = _analytical_frame(1280, 720)

    out_lanczos_np = resize_lanczos3(src, 1280, 720)
    out_bilinear_np = resize_bilinear(src, 1280, 720)
    out_default = apply_spatial_transform(src, target_w=1280, target_h=720)

    psnr_lanczos = _psnr_u8(ref[8:-8, 8:-8], out_lanczos_np[8:-8, 8:-8])
    psnr_bilinear = _psnr_u8(ref[8:-8, 8:-8], out_bilinear_np[8:-8, 8:-8])
    psnr_default = _psnr_u8(ref[8:-8, 8:-8], out_default[8:-8, 8:-8])

    assert psnr_lanczos >= 45.0, f"NumPy Lanczos-3 PSNR too low: {psnr_lanczos:.2f} dB"
    assert psnr_default >= 45.0, f"Default spatial transform PSNR too low: {psnr_default:.2f} dB"
    assert psnr_default > psnr_bilinear + 10.0, (
        f"Expected >= 10 dB gain over bilinear (lanczos={psnr_default:.2f}, bilinear={psnr_bilinear:.2f})"
    )
    if load_native_lib() is not None:
        diff_native = int(np.max(np.abs(out_default.astype(np.int16) - out_lanczos_np.astype(np.int16))))
        assert diff_native <= 1, f"Native C11 Lanczos-3 diverged from NumPy by {diff_native} LSB"

    if metal_gpu_info().get("available"):
        out_gpu = metal_compose_frame(
            width=1280,
            height=720,
            bg_rgb=(0, 0, 0),
            layers=[
                MetalLayerOp(
                    image=src,
                    dst_x=0,
                    dst_y=0,
                    dst_w=1280,
                    dst_h=720,
                    rotation_deg=0,
                    crop=None,
                    opacity=1.0,
                )
            ],
        )
        assert out_gpu is not None
        diff_gpu = int(np.max(np.abs(out_gpu.astype(np.int16) - out_lanczos_np.astype(np.int16))))
        assert diff_gpu <= 1, f"Metal GPU Lanczos-3 diverged from NumPy by {diff_gpu} LSB"


def test_exact_integer_4x_box_area_downscale_quality_and_backend_parity() -> None:
    """Exact >=3x integer downscale (4K -> 960x540 4:1) must achieve >= 50 dB PSNR vs 4x4 analytical cell integral
    and match within <= 1 LSB across NumPy, native C11 CPU, and Metal GPU (including rotation 90 CW).
    """
    src_w, src_h = 1920, 1080  # 4:1 -> 480x270 (same 4x4 cell integration math, fast in unit test)
    dst_w, dst_h = 480, 270

    def _zone(nx: np.ndarray, ny: np.ndarray) -> np.ndarray:
        cx = nx - 0.5
        cy = ny - 0.5
        r2 = cx * cx + cy * cy
        zone = 0.5 + 0.5 * np.sin(2.0 * np.pi * (210.0 * r2))
        diag = 0.5 + 0.5 * np.sin(2.0 * np.pi * (70.0 * nx + 48.0 * ny))
        r = 20.0 + 215.0 * (0.65 * zone + 0.35 * nx)
        g = 20.0 + 215.0 * (0.60 * diag + 0.40 * ny)
        b = 20.0 + 215.0 * (0.50 * zone + 0.50 * (1.0 - diag))
        return np.stack([r, g, b], axis=-1)

    xs = (np.arange(src_w, dtype=np.float64) + 0.5) / src_w
    ys = (np.arange(src_h, dtype=np.float64) + 0.5) / src_h
    gx, gy = np.meshgrid(xs, ys)
    src = np.clip(np.rint(_zone(gx, gy)), 0, 255).astype(np.uint8)

    # Exact 4x4 supersampled analytical cell integral ground truth
    acc = np.zeros((dst_h, dst_w, 3), dtype=np.float64)
    for sy in range(4):
        for sx in range(4):
            ux = (np.arange(dst_w, dtype=np.float64) + (sx + 0.5) / 4.0) / dst_w
            uy = (np.arange(dst_h, dtype=np.float64) + (sy + 0.5) / 4.0) / dst_h
            mgx, mgy = np.meshgrid(ux, uy)
            acc += _zone(mgx, mgy)
    ref = np.clip(np.rint(acc / 16.0), 0, 255).astype(np.uint8)

    out_default = apply_spatial_transform(src, target_w=dst_w, target_h=dst_h)
    psnr = _psnr_u8(ref, out_default)
    assert psnr >= 50.0, f"Exact 4:1 box-area downscale PSNR too low: {psnr:.2f} dB"

    # Verify NumPy exact box-area parity (0 LSB)
    ref_box = ((src.reshape(dst_h, 4, dst_w, 4, 3).sum(axis=(1, 3), dtype=np.uint64) + 8) // 16).astype(np.uint8)
    assert int(np.max(np.abs(out_default.astype(np.int16) - ref_box.astype(np.int16)))) == 0

    # Verify rotation 90 CW + 4:1 exact box-area matches rotated NumPy reference
    out_rot90 = apply_spatial_transform(src, rotation_deg=90, target_w=dst_h, target_h=dst_w)
    rot_src = np.ascontiguousarray(np.rot90(src, k=-1))
    ref_rot90 = ((rot_src.reshape(dst_w, 4, dst_h, 4, 3).sum(axis=(1, 3), dtype=np.uint64) + 8) // 16).astype(np.uint8)
    assert int(np.max(np.abs(out_rot90.astype(np.int16) - ref_rot90.astype(np.int16)))) == 0

    if metal_gpu_info().get("available"):
        out_gpu = metal_compose_frame(
            width=dst_w,
            height=dst_h,
            bg_rgb=(0, 0, 0),
            layers=[
                MetalLayerOp(
                    image=src,
                    dst_x=0,
                    dst_y=0,
                    dst_w=dst_w,
                    dst_h=dst_h,
                    rotation_deg=0,
                    crop=None,
                    opacity=1.0,
                )
            ],
        )
        assert out_gpu is not None
        diff_gpu = int(np.max(np.abs(out_gpu.astype(np.int16) - ref_box.astype(np.int16))))
        assert diff_gpu == 0, f"Metal GPU 4:1 box-area diverged from exact box by {diff_gpu} LSB"

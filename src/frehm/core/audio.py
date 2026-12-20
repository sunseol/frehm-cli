"""Engine-own NumPy multi-track stereo audio mixer: gain dB, speed, pan, split-invariant fades, streaming blocks, anti-clipping."""

from __future__ import annotations

import os
import uuid
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

import numpy as np


@dataclass
class AudioMixItem:
    pcm: np.ndarray  # shape (N, 2) float64 in [-1.0, 1.0] (or (N,) mono auto-promoted to stereo)
    start_sample: int = 0
    duration_samples: int | None = None
    gain_db: float = 0.0
    pan: float = 0.0  # -1.0 (full L) .. 0.0 (preserve stereo) .. +1.0 (full R)
    speed: float = 1.0
    fade_in_ms: float = 0.0
    fade_out_ms: float = 0.0
    fade_in_offset_ms: float = 0.0
    fade_out_tail_ms: float = 0.0
    muted: bool = False


@dataclass
class StreamingAudioSpec:
    """Descriptor for block-wise O(1)-RAM audio mixing without loading full long files into RAM."""

    start_sample: int  # placement on output timeline (can be negative for partial render)
    duration_samples: int  # clip duration in output samples
    source_start_sec: float  # exact start offset in source audio stream (seconds)
    source_max_sec: float | None  # optional max source duration (seconds)
    gain_db: float
    pan: float
    speed: float
    fade_in_ms: float
    fade_out_ms: float
    fade_in_offset_ms: float
    fade_out_tail_ms: float
    read_range_fn: Callable[[float, float, int], np.ndarray]  # (start_sec, dur_sec, sr) -> (N, 2) f64


def _ensure_stereo_f64(pcm: np.ndarray) -> np.ndarray:
    arr = np.asarray(pcm, dtype=np.float64)
    if arr.ndim == 1:
        return np.stack([arr, arr], axis=1)
    if arr.ndim == 2 and arr.shape[1] == 1:
        return np.repeat(arr, 2, axis=1)
    if arr.ndim == 2 and arr.shape[1] >= 2:
        return arr[:, :2]
    return np.zeros((0, 2), dtype=np.float64)


def resample_windowed_sinc(
    pcm: np.ndarray,
    ratio: float,
    *,
    target_len: int | None = None,
    lobes: int = 12,
    chunk_size: int = 4096,
    src_offset: float = 0.0,
) -> np.ndarray:
    """High-precision anti-aliased Blackman-Harris windowed-sinc FIR audio resampler (pure NumPy, O(1) RAM blocks).

    `ratio` is source-samples per output-sample (`speed`, or `src_sr / dst_sr`).
    Automatically scales the low-pass cutoff when downsampling (`ratio > 1.0`) to suppress aliasing.
    """
    arr = _ensure_stereo_f64(pcm)
    src_n = arr.shape[0]
    r = float(ratio)
    if src_n <= 1 or (abs(r - 1.0) < 1e-9 and abs(src_offset) < 1e-9):
        if target_len is not None and src_n > target_len:
            return arr[:target_len]
        return arr

    out_len = target_len if target_len is not None else max(1, int(round(src_n / r)))
    if out_len <= 0:
        return np.zeros((0, 2), dtype=np.float64)

    # Anti-aliasing cutoff & kernel half-width scaled by downsampling factor
    scale = max(1.0, r)
    cutoff = 0.94 / scale if r > 1.0 else 0.97
    half_width = int(np.ceil(lobes * scale))
    tap_offsets = np.arange(-half_width, half_width + 1, dtype=np.int64)  # (K,)
    win_radius = float(half_width) + 0.5

    # Reflect-pad edges lightly to prevent boundary ringing while keeping O(1) extra memory
    out = np.empty((out_len, 2), dtype=np.float64)
    off = float(src_offset)
    for start in range(0, out_len, chunk_size):
        end = min(out_len, start + chunk_size)
        x = off + np.arange(start, end, dtype=np.float64) * r  # (M,)
        base = np.floor(x).astype(np.int64)  # (M,)
        idx = base[:, None] + tap_offsets[None, :]  # (M, K)
        dt = x[:, None] - idx.astype(np.float64)  # (M, K)

        # Normalized 4-term Blackman-Harris window (-92 dB sidelobe suppression)
        u = np.clip((dt + win_radius) / (2.0 * win_radius), 0.0, 1.0)
        win = (
            0.35875
            - 0.48829 * np.cos(2.0 * np.pi * u)
            + 0.14128 * np.cos(4.0 * np.pi * u)
            - 0.01168 * np.cos(6.0 * np.pi * u)
        )
        # np.sinc(z) computes sin(pi*z)/(pi*z)
        kernel = np.sinc(dt * cutoff) * win
        # Mask out-of-bounds taps cleanly and renormalize per output sample (DC gain = 1.0)
        valid = (idx >= 0) & (idx < src_n)
        kernel *= valid
        wsum = np.sum(kernel, axis=1, keepdims=True)
        wsum = np.where(np.abs(wsum) > 1e-12, wsum, 1.0)
        kernel /= wsum

        safe_idx = np.clip(idx, 0, src_n - 1)
        samples = arr[safe_idx]  # (M, K, 2)
        out[start:end] = np.einsum("mk,mkc->mc", kernel, samples)
    return out


def resample_speed(pcm: np.ndarray, speed: float, *, target_len: int | None = None) -> np.ndarray:
    """High-precision anti-aliased windowed-sinc resample for stereo float64 PCM when speed != 1.0."""
    return resample_windowed_sinc(pcm, float(speed), target_len=target_len)


def apply_soft_limiter(mix_f64: np.ndarray, *, ceiling: float = 0.98, knee_start: float = 0.92) -> np.ndarray:
    """Sample-wise memoryless anti-clipping limiter (block-boundary invariant!)."""
    peak = float(np.max(np.abs(mix_f64))) if mix_f64.size else 0.0
    if peak <= knee_start:
        return mix_f64
    out = mix_f64.copy()
    mag = np.abs(out)
    over = mag > knee_start
    if np.any(over):
        excess = mag[over] - knee_start
        span = ceiling - knee_start
        compressed = knee_start + span * np.tanh(excess / span)
        out[over] = np.sign(out[over]) * compressed
    return out


def _apply_clip_envelope_slice(
    seg: np.ndarray,
    *,
    local_k0: int,
    clip_total_samples: int,
    sample_rate: int,
    gain_db: float,
    pan: float,
    fade_in_ms: float,
    fade_out_ms: float,
    fade_in_offset_ms: float,
    fade_out_tail_ms: float,
) -> np.ndarray:
    """Apply gain, stereo pan, and split-invariant fade envelopes to a clip slice starting at clip-local sample local_k0."""
    n = seg.shape[0]
    if n == 0:
        return seg
    gain_lin = 10.0 ** (float(gain_db) / 20.0)
    out = seg * gain_lin

    if abs(pan) > 1e-6:
        p = max(-1.0, min(1.0, float(pan)))
        l_gain = 1.0 if p <= 0.0 else (1.0 - p)
        r_gain = 1.0 if p >= 0.0 else (1.0 + p)
        out = out.copy()
        out[:, 0] *= l_gain
        out[:, 1] *= r_gain

    fi_n = max(0, int(round((fade_in_ms / 1000.0) * sample_rate)))
    fi_off = max(0, int(round((fade_in_offset_ms / 1000.0) * sample_rate)))
    fo_n = max(0, int(round((fade_out_ms / 1000.0) * sample_rate)))
    fo_tail = max(0, int(round((fade_out_tail_ms / 1000.0) * sample_rate)))

    if fi_n > 0 or fo_n > 0:
        ks = np.arange(local_k0, local_k0 + n, dtype=np.float64)
        env = np.ones(n, dtype=np.float64)
        if fi_n > 0:
            eff_in = ks + float(fi_off)
            mask_in = eff_in < fi_n
            if np.any(mask_in):
                denom = float(max(1, fi_n - 1))
                env[mask_in] = np.minimum(env[mask_in], np.clip(eff_in[mask_in] / denom, 0.0, 1.0))
        if fo_n > 0 and clip_total_samples > 0:
            eff_rem = (float(clip_total_samples - 1) - ks) + float(fo_tail)
            mask_out = eff_rem < fo_n
            if np.any(mask_out):
                denom = float(max(1, fo_n - 1))
                env[mask_out] = np.minimum(env[mask_out], np.clip(eff_rem[mask_out] / denom, 0.0, 1.0))
        out = out * env[:, None]

    return out


def mix_audio_tracks(
    *,
    total_samples: int,
    sample_rate: int,
    items: Sequence[AudioMixItem],
    anti_clip: bool = True,
) -> np.ndarray:
    """Mix arbitrary stereo/mono audio clips at exact sample offsets into int16 stereo PCM."""
    mix = np.zeros((max(0, int(total_samples)), 2), dtype=np.float64)
    if total_samples <= 0:
        return mix.astype(np.int16)

    for item in items:
        if item.muted:
            continue
        seg = _ensure_stereo_f64(item.pcm)
        if seg.shape[0] == 0:
            continue
        if abs(item.speed - 1.0) > 1e-6:
            seg = resample_speed(seg, item.speed)
        if item.duration_samples is not None and seg.shape[0] > item.duration_samples:
            seg = seg[: item.duration_samples]

        n = seg.shape[0]
        if n == 0:
            continue
        clip_total = item.duration_samples if item.duration_samples is not None else n
        seg = _apply_clip_envelope_slice(
            seg,
            local_k0=0,
            clip_total_samples=clip_total,
            sample_rate=sample_rate,
            gain_db=item.gain_db,
            pan=item.pan,
            fade_in_ms=item.fade_in_ms,
            fade_out_ms=item.fade_out_ms,
            fade_in_offset_ms=item.fade_in_offset_ms,
            fade_out_tail_ms=item.fade_out_tail_ms,
        )

        dst0 = max(0, int(item.start_sample))
        src0 = max(0, -int(item.start_sample))
        avail = min(n - src0, total_samples - dst0)
        if avail > 0:
            mix[dst0 : dst0 + avail] += seg[src0 : src0 + avail]

    if anti_clip:
        mix = apply_soft_limiter(mix)

    return np.clip(np.rint(mix * 32768.0), -32768, 32767).astype(np.int16)


def mix_audio_to_wav_streaming(
    *,
    output_wav: Path,
    total_samples: int,
    sample_rate: int,
    channels: int,
    specs: Sequence[StreamingAudioSpec],
    anti_clip: bool = True,
    block_seconds: float = 2.0,
) -> Path:
    """Stream-mix arbitrary timelines into a WAV file in bounded O(block_seconds) RAM."""
    dst = Path(output_wav)
    dst.parent.mkdir(parents=True, exist_ok=True)
    ch = 1 if int(channels) == 1 else 2
    block_samples = max(4096, int(round(block_seconds * sample_rate)))
    tmp = dst.parent / f".{dst.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"

    try:
        with wave.open(str(tmp), "wb") as wf:
            wf.setnchannels(ch)
            wf.setsampwidth(2)
            wf.setframerate(int(sample_rate))

            # Pipeline-prefetch up to 4 blocks ahead (~6 MiB bounded RAM) so multi-clip timelines
            # extract audio clips concurrently across block boundaries with deterministic mix order.
            blocks: list[tuple[int, int, list[tuple[StreamingAudioSpec, int, int, int, float, float]]]] = []
            for b0 in range(0, max(0, int(total_samples)), block_samples):
                b1 = min(int(total_samples), b0 + block_samples)
                if b1 <= b0:
                    continue
                active_ops: list[tuple[StreamingAudioSpec, int, int, int, float, float]] = []
                for sp in specs:
                    c0 = sp.start_sample
                    c1 = sp.start_sample + sp.duration_samples
                    ov0 = max(b0, c0)
                    ov1 = min(b1, c1)
                    if ov1 <= ov0:
                        continue
                    local_k0 = ov0 - c0
                    need_out = ov1 - ov0
                    src_offset_sec = sp.source_start_sec + (local_k0 / float(sample_rate)) * sp.speed
                    req_src_sec = (need_out / float(sample_rate)) * sp.speed
                    if sp.source_max_sec is not None:
                        avail_src_sec = max(0.0, sp.source_max_sec - (local_k0 / float(sample_rate)) * sp.speed)
                        req_src_sec = min(req_src_sec, avail_src_sec)
                    if req_src_sec <= 0.0:
                        continue
                    active_ops.append((sp, ov0, local_k0, need_out, src_offset_sec, req_src_sec))
                blocks.append((b0, b1, active_ops))

            total_fetch_ops = sum(len(ops) for _, _, ops in blocks)
            use_pool = total_fetch_ops >= 2
            pool = None
            if use_pool:
                from concurrent.futures import ThreadPoolExecutor

                pool = ThreadPoolExecutor(max_workers=min(8, total_fetch_ops))

            def _fetch_one(op: tuple[StreamingAudioSpec, int, int, int, float, float]) -> np.ndarray:
                sp_i, _ov0, _lk0, _no, st_s, rq_s = op
                rd = rq_s + (4.0 / float(sample_rate)) * max(1.0, sp_i.speed)
                return _ensure_stereo_f64(sp_i.read_range_fn(st_s, rd, sample_rate))

            try:
                prefetch_window = 4
                pending: dict[int, list[Any]] = {}

                def _submit_block(idx: int) -> None:
                    if pool is None or idx >= len(blocks) or idx in pending:
                        return
                    _, _, ops_i = blocks[idx]
                    pending[idx] = [pool.submit(_fetch_one, op) for op in ops_i]

                if pool is not None:
                    for pre_i in range(min(prefetch_window, len(blocks))):
                        _submit_block(pre_i)

                for bi, (b0, b1, active_ops) in enumerate(blocks):
                    blen = b1 - b0
                    mix_buf = np.zeros((blen, 2), dtype=np.float64)

                    if pool is not None:
                        _submit_block(bi + prefetch_window)
                        futs = pending.pop(bi, [])
                        fetched_pcms = [f.result() for f in futs]
                    else:
                        fetched_pcms = [_fetch_one(op) for op in active_ops]

                    for (sp, ov0, local_k0, need_out, _st_s, req_src_sec), raw_pcm in zip(active_ops, fetched_pcms):
                        if raw_pcm.shape[0] == 0:
                            continue

                        max_out_exact = min(need_out, int(round(req_src_sec * sample_rate / sp.speed)))
                        if abs(sp.speed - 1.0) > 1e-6:
                            seg = resample_speed(raw_pcm, sp.speed, target_len=max_out_exact)
                        else:
                            cap = max_out_exact if sp.source_max_sec is not None else need_out
                            seg = raw_pcm[: min(cap, raw_pcm.shape[0])]

                        if seg.shape[0] == 0:
                            continue

                        seg = _apply_clip_envelope_slice(
                            seg,
                            local_k0=local_k0,
                            clip_total_samples=sp.duration_samples,
                            sample_rate=sample_rate,
                            gain_db=sp.gain_db,
                            pan=sp.pan,
                            fade_in_ms=sp.fade_in_ms,
                            fade_out_ms=sp.fade_out_ms,
                            fade_in_offset_ms=sp.fade_in_offset_ms,
                            fade_out_tail_ms=sp.fade_out_tail_ms,
                        )
                        dst_off = ov0 - b0
                        take = min(seg.shape[0], blen - dst_off)
                        if take > 0:
                            mix_buf[dst_off : dst_off + take] += seg[:take]

                    if anti_clip:
                        mix_buf = apply_soft_limiter(mix_buf)
                    i16 = np.clip(np.rint(mix_buf * 32768.0), -32768, 32767).astype("<i2")
                    if ch == 1:
                        wf.writeframes(np.ascontiguousarray(i16[:, 0]).tobytes())
                    else:
                        wf.writeframes(np.ascontiguousarray(i16).tobytes())
            finally:
                if pool is not None:
                    pool.shutdown(wait=True)

        os.replace(tmp, dst)
        return dst
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass

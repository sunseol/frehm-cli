//! Pure-Rust multi-track stereo audio mixer:
//! - Anti-aliased 4-term Blackman-Harris Windowed-Sinc FIR resampler (-92 dB sidelobe)
//! - Gain (dB), stereo pan, split-invariant fade envelopes
//! - Memoryless block-boundary-invariant tanh soft limiter
//! - Streaming O(block_seconds) RAM mixer with parallel bounded clip fetching

use std::f64::consts::PI;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, OnceLock};

use crate::error::FrehmResult;
use crate::wav_io::StreamingWavWriter;

#[derive(Debug, Clone)]
pub struct AudioMixItem {
    pub pcm: Vec<[f64; 2]>,
    pub start_sample: i64,
    pub duration_samples: Option<usize>,
    pub gain_db: f64,
    pub pan: f64,
    pub speed: f64,
    pub fade_in_ms: f64,
    pub fade_out_ms: f64,
    pub fade_in_offset_ms: f64,
    pub fade_out_tail_ms: f64,
    pub muted: bool,
}

pub type AudioRangeReaderFn =
    Arc<dyn Fn(f64, f64, u32) -> FrehmResult<Vec<[f64; 2]>> + Send + Sync>;

#[derive(Clone)]
pub struct StreamingAudioSpec {
    pub start_sample: i64,
    pub duration_samples: usize,
    pub source_start_sec: f64,
    pub source_max_sec: Option<f64>,
    pub gain_db: f64,
    pub pan: f64,
    pub speed: f64,
    pub fade_in_ms: f64,
    pub fade_out_ms: f64,
    pub fade_in_offset_ms: f64,
    pub fade_out_tail_ms: f64,
    pub read_range_fn: AudioRangeReaderFn,
}

#[inline]
fn sinc_norm(x: f64) -> f64 {
    if x.abs() < 1e-12 {
        1.0
    } else {
        let px = PI * x;
        px.sin() / px
    }
}

struct SincKernelLut {
    /// Sampled at `t in [0.0, win_radius]` with `LUT_STEPS` uniform intervals.
    table: Vec<f64>,
    inv_step: f64,
    win_radius: f64,
}

const SINC_LUT_STEPS: usize = 4096;
type SincLutEntry = ((u64, usize), Arc<SincKernelLut>);

fn get_sinc_kernel_lut(cutoff: f64, half_width: isize) -> Arc<SincKernelLut> {
    static CACHE: OnceLock<Mutex<Vec<SincLutEntry>>> = OnceLock::new();
    let cache = CACHE.get_or_init(|| Mutex::new(Vec::with_capacity(16)));
    let key = (cutoff.to_bits(), half_width as usize);
    if let Ok(guard) = cache.lock() {
        if let Some((_, lut)) = guard.iter().find(|(k, _)| *k == key) {
            return Arc::clone(lut);
        }
    }
    let win_radius = (half_width as f64) + 0.5;
    let inv_2r = 1.0 / (2.0 * win_radius);
    let two_pi = 2.0 * PI;
    let four_pi = 4.0 * PI;
    let six_pi = 6.0 * PI;
    let mut table = Vec::with_capacity(SINC_LUT_STEPS + 2);
    for i in 0..=SINC_LUT_STEPS {
        let dt = (i as f64) * (win_radius / (SINC_LUT_STEPS as f64));
        let u = ((dt + win_radius) * inv_2r).clamp(0.0, 1.0);
        let win = 0.35875 - 0.48829 * (two_pi * u).cos() + 0.14128 * (four_pi * u).cos()
            - 0.01168 * (six_pi * u).cos();
        table.push(sinc_norm(dt * cutoff) * win);
    }
    table.push(0.0);
    let built = Arc::new(SincKernelLut {
        table,
        inv_step: (SINC_LUT_STEPS as f64) / win_radius,
        win_radius,
    });
    if let Ok(mut guard) = cache.lock() {
        if guard.len() >= 16 {
            guard.remove(0);
        }
        guard.push((key, Arc::clone(&built)));
    }
    built
}

/// High-precision anti-aliased 4-term Blackman-Harris Windowed-Sinc FIR resampler.
/// `ratio` is source-samples per output-sample (`speed`, or `src_sr / dst_sr`).
pub fn resample_windowed_sinc(
    pcm: &[[f64; 2]],
    ratio: f64,
    target_len: Option<usize>,
    lobes: usize,
    src_offset: f64,
) -> Vec<[f64; 2]> {
    let src_n = pcm.len();
    if src_n == 0 {
        return Vec::new();
    }
    if src_n == 1 || ((ratio - 1.0).abs() < 1e-9 && src_offset.abs() < 1e-9) {
        let take = target_len.map(|tl| tl.min(src_n)).unwrap_or(src_n);
        return pcm[..take].to_vec();
    }

    let out_len = target_len.unwrap_or_else(|| ((src_n as f64) / ratio).round().max(1.0) as usize);
    if out_len == 0 {
        return Vec::new();
    }

    let scale = ratio.max(1.0);
    let cutoff = if ratio > 1.0 { 0.94 / scale } else { 0.97 };
    let half_width = ((lobes as f64) * scale).ceil() as isize;
    let lut = get_sinc_kernel_lut(cutoff, half_width);
    let tbl = lut.table.as_slice();
    let inv_step = lut.inv_step;
    let win_radius = lut.win_radius;

    let mut out = vec![[0.0f64; 2]; out_len];
    let src_n_isize = src_n as isize;

    for (k, slot) in out.iter_mut().enumerate() {
        let x = src_offset + (k as f64) * ratio;
        let base = x.floor() as isize;
        let mut acc_l = 0.0f64;
        let mut acc_r = 0.0f64;
        let mut wsum = 0.0f64;

        let t0 = (base - half_width).max(0);
        let t1 = (base + half_width).min(src_n_isize - 1);
        for idx in t0..=t1 {
            let adt = (x - (idx as f64)).abs();
            let w = if adt < win_radius {
                let pos = adt * inv_step;
                let i0 = pos as usize;
                let frac = pos - (i0 as f64);
                tbl[i0] + frac * (tbl[i0 + 1] - tbl[i0])
            } else {
                0.0
            };
            let s = pcm[idx as usize];
            acc_l += w * s[0];
            acc_r += w * s[1];
            wsum += w;
        }
        if wsum.abs() > 1e-12 {
            let inv = 1.0 / wsum;
            *slot = [acc_l * inv, acc_r * inv];
        }
    }
    out
}

pub fn apply_soft_limiter(mix: &mut [[f64; 2]], ceiling: f64, knee_start: f64) {
    let mut peak = 0.0f64;
    for s in mix.iter() {
        peak = peak.max(s[0].abs()).max(s[1].abs());
    }
    if peak <= knee_start {
        return;
    }
    let span = ceiling - knee_start;
    let inv_span = 1.0 / span;
    for s in mix.iter_mut() {
        for ch in s.iter_mut() {
            let mag = ch.abs();
            if mag > knee_start {
                let excess = mag - knee_start;
                let compressed = knee_start + span * (excess * inv_span).tanh();
                *ch = ch.signum() * compressed;
            }
        }
    }
}

#[allow(clippy::too_many_arguments)]
pub fn apply_clip_envelope_slice(
    seg: &mut [[f64; 2]],
    local_k0: usize,
    clip_total_samples: usize,
    sample_rate: u32,
    gain_db: f64,
    pan: f64,
    fade_in_ms: f64,
    fade_out_ms: f64,
    fade_in_offset_ms: f64,
    fade_out_tail_ms: f64,
) {
    if seg.is_empty() {
        return;
    }
    let gain_lin = 10.0_f64.powf(gain_db / 20.0);
    let (l_gain, r_gain) = if pan.abs() > 1e-6 {
        let p = pan.clamp(-1.0, 1.0);
        let lg = if p <= 0.0 { 1.0 } else { 1.0 - p };
        let rg = if p >= 0.0 { 1.0 } else { 1.0 + p };
        (gain_lin * lg, gain_lin * rg)
    } else {
        (gain_lin, gain_lin)
    };

    let sr_f = sample_rate as f64;
    let fi_n = ((fade_in_ms / 1000.0) * sr_f).round().max(0.0) as i64;
    let fi_off = ((fade_in_offset_ms / 1000.0) * sr_f).round().max(0.0) as i64;
    let fo_n = ((fade_out_ms / 1000.0) * sr_f).round().max(0.0) as i64;
    let fo_tail = ((fade_out_tail_ms / 1000.0) * sr_f).round().max(0.0) as i64;
    let has_fade = fi_n > 0 || (fo_n > 0 && clip_total_samples > 0);
    let fi_denom = (fi_n - 1).max(1) as f64;
    let fo_denom = (fo_n - 1).max(1) as f64;
    let total_m1 = clip_total_samples.saturating_sub(1) as f64;

    if !has_fade {
        if (l_gain - 1.0).abs() > 1e-12 || (r_gain - 1.0).abs() > 1e-12 {
            for s in seg.iter_mut() {
                s[0] *= l_gain;
                s[1] *= r_gain;
            }
        }
        return;
    }

    for (i, s) in seg.iter_mut().enumerate() {
        let k = (local_k0 + i) as f64;
        let mut env = 1.0f64;
        if fi_n > 0 {
            let eff_in = k + (fi_off as f64);
            if eff_in < (fi_n as f64) {
                env = env.min((eff_in / fi_denom).clamp(0.0, 1.0));
            }
        }
        if fo_n > 0 && clip_total_samples > 0 {
            let eff_rem = (total_m1 - k) + (fo_tail as f64);
            if eff_rem < (fo_n as f64) {
                env = env.min((eff_rem / fo_denom).clamp(0.0, 1.0));
            }
        }
        s[0] *= l_gain * env;
        s[1] *= r_gain * env;
    }
}

#[inline]
fn f64_to_i16_sample(v: f64) -> i16 {
    let scaled = (v * 32768.0).round_ties_even();
    scaled.clamp(-32768.0, 32767.0) as i16
}

/// Mix in-memory stereo audio clips into exact int16 stereo PCM (100% FFmpeg-free).
pub fn mix_audio_tracks(
    total_samples: usize,
    sample_rate: u32,
    items: &[AudioMixItem],
    anti_clip: bool,
) -> Vec<[i16; 2]> {
    if total_samples == 0 {
        return Vec::new();
    }
    let mut mix = vec![[0.0f64; 2]; total_samples];
    for item in items {
        if item.muted || item.pcm.is_empty() {
            continue;
        }
        let mut seg = if (item.speed - 1.0).abs() > 1e-6 {
            resample_windowed_sinc(&item.pcm, item.speed, None, 12, 0.0)
        } else {
            item.pcm.clone()
        };
        if let Some(dmax) = item.duration_samples {
            if seg.len() > dmax {
                seg.truncate(dmax);
            }
        }
        let n = seg.len();
        if n == 0 {
            continue;
        }
        let clip_total = item.duration_samples.unwrap_or(n);
        apply_clip_envelope_slice(
            &mut seg,
            0,
            clip_total,
            sample_rate,
            item.gain_db,
            item.pan,
            item.fade_in_ms,
            item.fade_out_ms,
            item.fade_in_offset_ms,
            item.fade_out_tail_ms,
        );
        let dst0 = item.start_sample.max(0) as usize;
        let src0 = (-item.start_sample).max(0) as usize;
        if dst0 < total_samples && src0 < n {
            let avail = (n - src0).min(total_samples - dst0);
            for i in 0..avail {
                mix[dst0 + i][0] += seg[src0 + i][0];
                mix[dst0 + i][1] += seg[src0 + i][1];
            }
        }
    }
    if anti_clip {
        apply_soft_limiter(&mut mix, 0.98, 0.92);
    }
    mix.iter()
        .map(|s| [f64_to_i16_sample(s[0]), f64_to_i16_sample(s[1])])
        .collect()
}

struct BlockFetchOp {
    spec_idx: usize,
    ov0: usize,
    local_k0: usize,
    need_out: usize,
    src_offset_sec: f64,
    req_src_sec: f64,
}

/// Stream-mix arbitrary timelines into a WAV file in bounded O(block_seconds) RAM,
/// using parallel bounded clip extraction across active clips.
pub fn mix_audio_to_wav_streaming(
    output_wav: &Path,
    total_samples: usize,
    sample_rate: u32,
    channels: u16,
    specs: &[StreamingAudioSpec],
    anti_clip: bool,
    block_seconds: f64,
) -> FrehmResult<PathBuf> {
    let block_samples = ((block_seconds * (sample_rate as f64)).round() as usize).max(4096);
    let mut writer = StreamingWavWriter::create(output_wav, sample_rate, channels)?;

    // Build block schedule
    let mut blocks: Vec<(usize, usize, Vec<BlockFetchOp>)> = Vec::new();
    let mut b0 = 0usize;
    while b0 < total_samples {
        let b1 = (b0 + block_samples).min(total_samples);
        let mut ops = Vec::new();
        for (si, sp) in specs.iter().enumerate() {
            let c0 = sp.start_sample;
            let c1 = sp.start_sample + (sp.duration_samples as i64);
            let ov0 = (b0 as i64).max(c0);
            let ov1 = (b1 as i64).min(c1);
            if ov1 <= ov0 {
                continue;
            }
            let local_k0 = (ov0 - c0) as usize;
            let need_out = (ov1 - ov0) as usize;
            let src_offset_sec =
                sp.source_start_sec + ((local_k0 as f64) / (sample_rate as f64)) * sp.speed;
            let mut req_src_sec = ((need_out as f64) / (sample_rate as f64)) * sp.speed;
            if let Some(smax) = sp.source_max_sec {
                let avail_src =
                    (smax - ((local_k0 as f64) / (sample_rate as f64)) * sp.speed).max(0.0);
                req_src_sec = req_src_sec.min(avail_src);
            }
            if req_src_sec <= 0.0 {
                continue;
            }
            ops.push(BlockFetchOp {
                spec_idx: si,
                ov0: ov0 as usize,
                local_k0,
                need_out,
                src_offset_sec,
                req_src_sec,
            });
        }
        blocks.push((b0, b1, ops));
        b0 = b1;
    }

    // Reusable mix & i16 buffers across blocks (zero reallocation per block)
    let mut mix_buf: Vec<[f64; 2]> = Vec::with_capacity(block_samples);
    let mut i16_buf: Vec<[i16; 2]> = Vec::with_capacity(block_samples);

    // Process blocks in bounded windows of up to 4 blocks at a time so RAM stays strictly O(block_seconds)
    // while extracting audio clips concurrently across up to 8 worker threads!
    let fast_parallel = std::env::var("FREHM_RUST_OPT_FAST_AUDIO")
        .map(|v| v != "0")
        .unwrap_or(true);
    let window_blocks = if fast_parallel { 4 } else { 1 };

    let mut w0 = 0usize;
    while w0 < blocks.len() {
        let w1 = (w0 + window_blocks).min(blocks.len());
        let win = &blocks[w0..w1];

        // Collect all fetch tasks in this bounded window
        let mut flat_ops: Vec<(usize, usize, &BlockFetchOp)> = Vec::new();
        for (bi, (_, _, ops)) in win.iter().enumerate() {
            for (oi, op) in ops.iter().enumerate() {
                flat_ops.push((bi, oi, op));
            }
        }

        let mut fetched: Vec<Vec<Vec<[f64; 2]>>> = win
            .iter()
            .map(|(_, _, ops)| vec![Vec::new(); ops.len()])
            .collect();

        if fast_parallel && flat_ops.len() >= 2 {
            // Bounded concurrency (max 8 concurrent audio extractions)
            type FetchResult = FrehmResult<(usize, usize, Vec<[f64; 2]>)>;
            let max_threads = flat_ops.len().min(8);
            let mut results: Vec<FetchResult> = Vec::with_capacity(flat_ops.len());
            let mut cursor = 0usize;
            while cursor < flat_ops.len() {
                let end = (cursor + max_threads).min(flat_ops.len());
                let slice = &flat_ops[cursor..end];
                let batch_res: Vec<FetchResult> = std::thread::scope(|s| {
                    let mut handles = Vec::with_capacity(slice.len());
                    for &(bi, oi, op) in slice {
                        let sp = &specs[op.spec_idx];
                        let pad_s = if (sp.speed - 1.0).abs() > 1e-6 {
                            0.01 * sp.speed.max(1.0)
                        } else {
                            0.0
                        };
                        let read_fn = Arc::clone(&sp.read_range_fn);
                        let st_s = op.src_offset_sec;
                        let rq_s = op.req_src_sec + pad_s;
                        handles.push(s.spawn(move || {
                            let pcm = read_fn(st_s, rq_s, sample_rate)?;
                            Ok((bi, oi, pcm))
                        }));
                    }
                    handles
                        .into_iter()
                        .map(|h| h.join().expect("audio fetch thread panicked"))
                        .collect()
                });
                results.extend(batch_res);
                cursor = end;
            }
            for r in results {
                let (bi, oi, pcm) = r?;
                fetched[bi][oi] = pcm;
            }
        } else {
            for (bi, oi, op) in flat_ops {
                let sp = &specs[op.spec_idx];
                let pad_s = if (sp.speed - 1.0).abs() > 1e-6 {
                    0.01 * sp.speed.max(1.0)
                } else {
                    0.0
                };
                let pcm =
                    (sp.read_range_fn)(op.src_offset_sec, op.req_src_sec + pad_s, sample_rate)?;
                fetched[bi][oi] = pcm;
            }
        }

        // Deterministically mix each block in order and stream to WAV
        for (bi, &(blk_start, blk_end, ref ops)) in win.iter().enumerate() {
            let blk_len = blk_end - blk_start;
            mix_buf.clear();
            mix_buf.resize(blk_len, [0.0f64; 2]);

            for (oi, op) in ops.iter().enumerate() {
                let sp = &specs[op.spec_idx];
                let mut seg = std::mem::take(&mut fetched[bi][oi]);
                if seg.is_empty() {
                    continue;
                }
                if (sp.speed - 1.0).abs() > 1e-6 {
                    seg = resample_windowed_sinc(&seg, sp.speed, Some(op.need_out), 12, 0.0);
                }
                if seg.len() > op.need_out {
                    seg.truncate(op.need_out);
                }
                if seg.is_empty() {
                    continue;
                }
                apply_clip_envelope_slice(
                    &mut seg,
                    op.local_k0,
                    sp.duration_samples,
                    sample_rate,
                    sp.gain_db,
                    sp.pan,
                    sp.fade_in_ms,
                    sp.fade_out_ms,
                    sp.fade_in_offset_ms,
                    sp.fade_out_tail_ms,
                );
                let dst0 = op.ov0 - blk_start;
                let avail = seg.len().min(blk_len - dst0);
                for i in 0..avail {
                    mix_buf[dst0 + i][0] += seg[i][0];
                    mix_buf[dst0 + i][1] += seg[i][1];
                }
            }

            if anti_clip {
                apply_soft_limiter(&mut mix_buf, 0.98, 0.92);
            }
            i16_buf.clear();
            i16_buf.extend(
                mix_buf
                    .iter()
                    .map(|s| [f64_to_i16_sample(s[0]), f64_to_i16_sample(s[1])]),
            );
            writer.write_stereo_i16(&i16_buf)?;
        }

        w0 = w1;
    }

    writer.finish()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_windowed_sinc_44100_to_48000_snr_above_80db() {
        let src_sr = 44100.0;
        let dst_sr = 48000.0;
        let dur_s = 1.0;
        let n_src = (src_sr * dur_s) as usize;
        let n_dst = (dst_sr * dur_s) as usize;
        let freq = 1000.0;
        let mut src = Vec::with_capacity(n_src);
        for i in 0..n_src {
            let v = 0.5 * (2.0 * PI * freq * (i as f64) / src_sr).sin();
            src.push([v, v]);
        }
        let out = resample_windowed_sinc(&src, src_sr / dst_sr, Some(n_dst), 12, 0.0);
        assert_eq!(out.len(), n_dst);
        // Check interior samples (skip 64 edge samples)
        let mut sig_pow = 0.0;
        let mut err_pow = 0.0;
        for (i, s) in out.iter().enumerate().take(n_dst - 64).skip(64) {
            let expected = 0.5 * (2.0 * PI * freq * (i as f64) / dst_sr).sin();
            let err = s[0] - expected;
            sig_pow += expected * expected;
            err_pow += err * err;
        }
        let snr_db = 10.0 * (sig_pow / err_pow.max(1e-20)).log10();
        assert!(
            snr_db >= 85.0,
            "Windowed-Sinc 44.1k->48k SNR too low: {:.2} dB",
            snr_db
        );
    }

    #[test]
    fn test_mix_audio_tracks_anti_clip() {
        let loud = vec![[0.8, 0.8]; 1000];
        let items = vec![
            AudioMixItem {
                pcm: loud.clone(),
                start_sample: 0,
                duration_samples: Some(1000),
                gain_db: 0.0,
                pan: 0.0,
                speed: 1.0,
                fade_in_ms: 0.0,
                fade_out_ms: 0.0,
                fade_in_offset_ms: 0.0,
                fade_out_tail_ms: 0.0,
                muted: false,
            },
            AudioMixItem {
                pcm: loud,
                start_sample: 0,
                duration_samples: Some(1000),
                gain_db: 0.0,
                pan: 0.0,
                speed: 1.0,
                fade_in_ms: 0.0,
                fade_out_ms: 0.0,
                fade_in_offset_ms: 0.0,
                fade_out_tail_ms: 0.0,
                muted: false,
            },
        ];
        let mixed = mix_audio_tracks(1000, 48000, &items, true);
        let peak = mixed.iter().map(|s| s[0].abs()).max().unwrap_or(0);
        // Must be soft-limited below full-scale 32767
        assert!(peak < 32500 && peak > 30000, "peak={}", peak);
    }
}

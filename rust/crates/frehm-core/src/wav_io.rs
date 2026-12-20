//! Pure-Rust PCM WAV O(1) header probe, bounded range reader, and atomic streaming writer.
//! Zero external crates, zero FFmpeg dependency.

use std::fs::{self, File};
use std::io::{BufWriter, Read, Seek, SeekFrom, Write};
use std::path::{Path, PathBuf};

use crate::audio::resample_windowed_sinc;
use crate::error::{FrehmError, FrehmResult};
use crate::path_safety::{check_safe_output_path, current_pid, unique_nonce};

#[derive(Debug, Clone)]
pub struct WavHeader {
    pub audio_format: u16, // 1 = PCM, 3 = IEEE float
    pub channels: u16,
    pub sample_rate: u32,
    pub bits_per_sample: u16,
    pub block_align: u16,
    pub data_offset: u64,
    pub data_bytes: u64,
    pub num_frames: u64,
    pub duration_s: f64,
    pub codec: String,
}

fn read_u16_le(b: &[u8]) -> u16 {
    u16::from_le_bytes([b[0], b[1]])
}

fn read_u32_le(b: &[u8]) -> u32 {
    u32::from_le_bytes([b[0], b[1], b[2], b[3]])
}

/// Fast direct reader for standard 16-bit PCM WAV files (used by in-process libav audio muxing).
pub fn read_wav_pcm_i16_interleaved(path: &Path) -> FrehmResult<(Vec<i16>, u32, u16)> {
    let hdr = probe_wav_header(path)?;
    if hdr.audio_format != 1 || hdr.bits_per_sample != 16 {
        return Err(FrehmError::new(
            "FREHM_E_DECODE_FAILED",
            format!(
                "Expected 16-bit PCM WAV, got fmt={} bits={}",
                hdr.audio_format, hdr.bits_per_sample
            ),
        ));
    }
    let mut f = File::open(path).map_err(|e| {
        FrehmError::new(
            "FREHM_E_DECODE_FAILED",
            format!("Failed opening WAV: {}", e),
        )
    })?;
    f.seek(SeekFrom::Start(hdr.data_offset))
        .map_err(|e| FrehmError::new("FREHM_E_DECODE_FAILED", format!("WAV seek failed: {}", e)))?;
    let total_bytes = hdr.data_bytes as usize;
    let mut raw = vec![0u8; total_bytes];
    f.read_exact(&mut raw)
        .map_err(|e| FrehmError::new("FREHM_E_DECODE_FAILED", format!("WAV read failed: {}", e)))?;
    let n_samples = total_bytes / 2;
    let mut out = Vec::with_capacity(n_samples);
    for pair in raw.chunks_exact(2) {
        out.push(i16::from_le_bytes([pair[0], pair[1]]));
    }
    Ok((out, hdr.sample_rate, hdr.channels))
}

/// Probe WAV RIFF/WAVE header in O(1) RAM without decoding any PCM samples.
pub fn probe_wav_header(path: &Path) -> FrehmResult<WavHeader> {
    if !path.is_file() {
        return Err(FrehmError::new(
            "FREHM_E_MEDIA_MISSING",
            format!("WAV file not found: {}", path.display()),
        )
        .with_path(path.to_string_lossy()));
    }
    let mut f = File::open(path).map_err(|e| {
        FrehmError::new(
            "FREHM_E_DECODE_FAILED",
            format!("Failed to open WAV {}: {}", path.display(), e),
        )
        .with_path(path.to_string_lossy())
    })?;
    let file_len = f.metadata().map(|m| m.len()).unwrap_or(0);
    let mut riff = [0u8; 12];
    f.read_exact(&mut riff).map_err(|e| {
        FrehmError::new(
            "FREHM_E_DECODE_FAILED",
            format!("Truncated WAV header {}: {}", path.display(), e),
        )
        .with_path(path.to_string_lossy())
    })?;
    if &riff[0..4] != b"RIFF" || &riff[8..12] != b"WAVE" {
        return Err(FrehmError::new(
            "FREHM_E_DECODE_FAILED",
            format!("Invalid RIFF/WAVE signature: {}", path.display()),
        )
        .with_path(path.to_string_lossy()));
    }

    let mut fmt_found = false;
    let mut audio_format: u16 = 0;
    let mut channels: u16 = 0;
    let mut sample_rate: u32 = 0;
    let mut bits_per_sample: u16 = 0;
    let mut block_align: u16 = 0;
    let mut data_offset: Option<u64> = None;
    let mut data_bytes: u64 = 0;

    let mut pos: u64 = 12;
    while pos + 8 <= file_len {
        f.seek(SeekFrom::Start(pos)).map_err(|e| {
            FrehmError::new("FREHM_E_DECODE_FAILED", format!("WAV seek failed: {}", e))
        })?;
        let mut chdr = [0u8; 8];
        if f.read_exact(&mut chdr).is_err() {
            break;
        }
        let cid = &chdr[0..4];
        let csize = read_u32_le(&chdr[4..8]) as u64;
        let payload_pos = pos + 8;
        if cid == b"fmt " {
            if csize < 16 {
                return Err(FrehmError::new(
                    "FREHM_E_DECODE_FAILED",
                    "WAV fmt chunk too small",
                ));
            }
            let mut fbuf = [0u8; 16];
            f.read_exact(&mut fbuf).map_err(|e| {
                FrehmError::new(
                    "FREHM_E_DECODE_FAILED",
                    format!("Failed reading WAV fmt chunk: {}", e),
                )
            })?;
            audio_format = read_u16_le(&fbuf[0..2]);
            channels = read_u16_le(&fbuf[2..4]);
            sample_rate = read_u32_le(&fbuf[4..8]);
            block_align = read_u16_le(&fbuf[12..14]);
            bits_per_sample = read_u16_le(&fbuf[14..16]);
            // WAVE_FORMAT_EXTENSIBLE (0xFFFE): read SubFormat GUID first 2 bytes if present
            if audio_format == 0xFFFE && csize >= 40 {
                let mut ext = [0u8; 24];
                if f.read_exact(&mut ext).is_ok() {
                    audio_format = read_u16_le(&ext[8..10]);
                }
            }
            fmt_found = true;
        } else if cid == b"data" {
            data_offset = Some(payload_pos);
            let avail = file_len.saturating_sub(payload_pos);
            data_bytes = csize.min(avail);
            break;
        }
        // Chunks are word-aligned (padded to even size)
        let advance = csize + (csize & 1);
        pos = payload_pos.saturating_add(advance);
    }

    if !fmt_found || sample_rate == 0 || channels == 0 {
        return Err(FrehmError::new(
            "FREHM_E_DECODE_FAILED",
            format!("Invalid or missing WAV fmt chunk in {}", path.display()),
        )
        .with_path(path.to_string_lossy()));
    }
    let data_offset = data_offset.ok_or_else(|| {
        FrehmError::new(
            "FREHM_E_DECODE_FAILED",
            format!("Missing WAV data chunk in {}", path.display()),
        )
        .with_path(path.to_string_lossy())
    })?;
    let bytes_per_sample = (bits_per_sample as u64) / 8;
    let frame_stride = if block_align > 0 {
        block_align as u64
    } else {
        bytes_per_sample * (channels as u64)
    };
    if frame_stride == 0 {
        return Err(FrehmError::new(
            "FREHM_E_DECODE_FAILED",
            "Invalid WAV block_align=0",
        ));
    }
    let num_frames = data_bytes / frame_stride;
    let duration_s = (num_frames as f64) / (sample_rate as f64);
    let codec = match (audio_format, bits_per_sample) {
        (1, 8) => "pcm_u8",
        (1, 16) => "pcm_s16le",
        (1, 24) => "pcm_s24le",
        (1, 32) => "pcm_s32le",
        (3, 32) => "pcm_f32le",
        (3, 64) => "pcm_f64le",
        _ => "pcm_unknown",
    }
    .to_string();

    Ok(WavHeader {
        audio_format,
        channels,
        sample_rate,
        bits_per_sample,
        block_align: frame_stride as u16,
        data_offset,
        data_bytes,
        num_frames,
        duration_s,
        codec,
    })
}

fn decode_pcm_bytes_to_stereo_f64(raw: &[u8], hdr: &WavHeader) -> FrehmResult<Vec<[f64; 2]>> {
    let ch = hdr.channels as usize;
    let bps = (hdr.bits_per_sample as usize) / 8;
    let stride = hdr.block_align as usize;
    if stride == 0 || ch == 0 || bps == 0 {
        return Err(FrehmError::new(
            "FREHM_E_DECODE_FAILED",
            "Unsupported WAV sample layout",
        ));
    }
    let n_frames = raw.len() / stride;
    let mut out = Vec::with_capacity(n_frames);

    for i in 0..n_frames {
        let base = i * stride;
        let read_sample = |c: usize| -> FrehmResult<f64> {
            let off = base + c * bps;
            match (hdr.audio_format, hdr.bits_per_sample) {
                (1, 8) => Ok(((raw[off] as i32 - 128) as f64) / 128.0),
                (1, 16) => {
                    let v = i16::from_le_bytes([raw[off], raw[off + 1]]);
                    Ok((v as f64) / 32768.0)
                }
                (1, 24) => {
                    let b0 = raw[off] as u32;
                    let b1 = (raw[off + 1] as u32) << 8;
                    let b2 = (raw[off + 2] as u32) << 16;
                    let mut v = (b0 | b1 | b2) as i32;
                    if (v & 0x800000) != 0 {
                        v |= !0xFFFFFF;
                    }
                    Ok((v as f64) / 8388608.0)
                }
                (1, 32) => {
                    let v =
                        i32::from_le_bytes([raw[off], raw[off + 1], raw[off + 2], raw[off + 3]]);
                    Ok((v as f64) / 2147483648.0)
                }
                (3, 32) => {
                    let v =
                        f32::from_le_bytes([raw[off], raw[off + 1], raw[off + 2], raw[off + 3]]);
                    Ok(v as f64)
                }
                (3, 64) => {
                    let v = f64::from_le_bytes([
                        raw[off],
                        raw[off + 1],
                        raw[off + 2],
                        raw[off + 3],
                        raw[off + 4],
                        raw[off + 5],
                        raw[off + 6],
                        raw[off + 7],
                    ]);
                    Ok(v)
                }
                _ => Err(FrehmError::new(
                    "FREHM_E_DECODE_FAILED",
                    format!(
                        "Unsupported WAV format={} bits_per_sample={}",
                        hdr.audio_format, hdr.bits_per_sample
                    ),
                )),
            }
        };
        let l = read_sample(0)?;
        let r = if ch >= 2 { read_sample(1)? } else { l };
        out.push([l, r]);
    }
    Ok(out)
}

/// Read only [start_sec, start_sec + duration_sec) from a WAV file in O(duration_sec) RAM,
/// resampling via high-precision windowed-sinc with overlap padding when target_sr differs.
pub fn read_wav_range_stereo_f64(
    path: &Path,
    start_sec: f64,
    duration_sec: Option<f64>,
    target_sample_rate: Option<u32>,
) -> FrehmResult<(Vec<[f64; 2]>, u32)> {
    let hdr = probe_wav_header(path)?;
    let sr = hdr.sample_rate;
    let total_frames = hdr.num_frames;
    let start_s = start_sec.max(0.0);
    let exact_start = start_s * (sr as f64);
    let raw_start_frame = exact_start.floor() as u64;
    if raw_start_frame >= total_frames {
        let out_sr = target_sample_rate.unwrap_or(sr);
        return Ok((Vec::new(), out_sr));
    }

    let need_resample = target_sample_rate
        .map(|t| t > 0 && t != sr)
        .unwrap_or(false);
    let target_sr = target_sample_rate.filter(|&t| t > 0).unwrap_or(sr);

    // Pad read window when resampling so windowed-sinc has full taps on both edges
    let pad: u64 = if need_resample {
        let ratio = (sr as f64) / (target_sr as f64);
        ((16.0 * ratio.max(1.0)).ceil() as u64).max(24)
    } else {
        0
    };

    let read_start = raw_start_frame.saturating_sub(pad);
    let req_src_frames: u64 = match duration_sec {
        Some(d) => {
            if d <= 0.0 {
                return Ok((Vec::new(), target_sr));
            }
            (d * (sr as f64)).ceil() as u64 + 2
        }
        None => total_frames.saturating_sub(raw_start_frame),
    };
    let read_end = (raw_start_frame
        .saturating_add(req_src_frames)
        .saturating_add(pad))
    .min(total_frames);
    let count = read_end.saturating_sub(read_start);
    if count == 0 {
        return Ok((Vec::new(), target_sr));
    }

    let stride = hdr.block_align as u64;
    let byte_off = hdr.data_offset + read_start * stride;
    let byte_len = (count * stride) as usize;
    let mut f = File::open(path).map_err(|e| {
        FrehmError::new(
            "FREHM_E_DECODE_FAILED",
            format!("Failed to open WAV {}: {}", path.display(), e),
        )
    })?;
    f.seek(SeekFrom::Start(byte_off))
        .map_err(|e| FrehmError::new("FREHM_E_DECODE_FAILED", format!("WAV seek failed: {}", e)))?;
    let mut raw = vec![0u8; byte_len];
    let mut got = 0usize;
    while got < byte_len {
        let n = f.read(&mut raw[got..]).map_err(|e| {
            FrehmError::new("FREHM_E_DECODE_FAILED", format!("WAV read failed: {}", e))
        })?;
        if n == 0 {
            break;
        }
        got += n;
    }
    raw.truncate(got);

    let pcm = decode_pcm_bytes_to_stereo_f64(&raw, &hdr)?;
    if !need_resample {
        return Ok((pcm, sr));
    }

    let ratio = (sr as f64) / (target_sr as f64);
    let src_offset = exact_start - (read_start as f64);
    let out_len = match duration_sec {
        Some(d) => {
            let avail_src_s = ((total_frames - raw_start_frame) as f64) / (sr as f64);
            let eff_d = d.min(avail_src_s).max(0.0);
            (eff_d * (target_sr as f64)).round() as usize
        }
        None => (((total_frames as f64 - exact_start).max(0.0)) / ratio).round() as usize,
    };
    if out_len == 0 {
        return Ok((Vec::new(), target_sr));
    }
    let resampled = resample_windowed_sinc(&pcm, ratio, Some(out_len), 12, src_offset);
    Ok((resampled, target_sr))
}

/// Streaming atomic WAV (pcm_s16le, 1ch or 2ch) writer.
pub struct StreamingWavWriter {
    dst: PathBuf,
    tmp: PathBuf,
    writer: Option<BufWriter<File>>,
    channels: u16,
    sample_rate: u32,
    data_bytes: u64,
    finished: bool,
}

impl StreamingWavWriter {
    pub fn create(output_path: &Path, sample_rate: u32, channels: u16) -> FrehmResult<Self> {
        let dst = check_safe_output_path(output_path)?;
        if let Some(parent) = dst.parent() {
            if !parent.as_os_str().is_empty() {
                fs::create_dir_all(parent).map_err(|e| {
                    FrehmError::new(
                        "FREHM_E_INTERNAL",
                        format!("Failed to create WAV parent dir: {}", e),
                    )
                })?;
            }
        }
        let ch = if channels == 1 { 1u16 } else { 2u16 };
        let fname = dst
            .file_name()
            .and_then(|n| n.to_str())
            .unwrap_or("audio.wav");
        let tmp = dst.parent().unwrap_or_else(|| Path::new(".")).join(format!(
            ".{}.tmp.{}.{}",
            fname,
            current_pid(),
            unique_nonce()
        ));
        let file = File::create(&tmp).map_err(|e| {
            FrehmError::new(
                "FREHM_E_INTERNAL",
                format!("Failed to create temp WAV {}: {}", tmp.display(), e),
            )
        })?;
        let mut writer = BufWriter::with_capacity(256 * 1024, file);
        // Write placeholder 44-byte RIFF header
        let hdr = Self::build_header(sample_rate, ch, 0);
        writer.write_all(&hdr).map_err(|e| {
            FrehmError::new(
                "FREHM_E_INTERNAL",
                format!("Failed writing WAV header: {}", e),
            )
        })?;
        Ok(Self {
            dst,
            tmp,
            writer: Some(writer),
            channels: ch,
            sample_rate,
            data_bytes: 0,
            finished: false,
        })
    }

    fn build_header(sample_rate: u32, channels: u16, data_bytes: u32) -> [u8; 44] {
        let mut h = [0u8; 44];
        let byte_rate = sample_rate * (channels as u32) * 2;
        let block_align = channels * 2;
        let riff_size = 36u32.saturating_add(data_bytes);
        h[0..4].copy_from_slice(b"RIFF");
        h[4..8].copy_from_slice(&riff_size.to_le_bytes());
        h[8..12].copy_from_slice(b"WAVE");
        h[12..16].copy_from_slice(b"fmt ");
        h[16..20].copy_from_slice(&16u32.to_le_bytes());
        h[20..22].copy_from_slice(&1u16.to_le_bytes()); // PCM
        h[22..24].copy_from_slice(&channels.to_le_bytes());
        h[24..28].copy_from_slice(&sample_rate.to_le_bytes());
        h[28..32].copy_from_slice(&byte_rate.to_le_bytes());
        h[32..34].copy_from_slice(&block_align.to_le_bytes());
        h[34..36].copy_from_slice(&16u16.to_le_bytes());
        h[36..40].copy_from_slice(b"data");
        h[40..44].copy_from_slice(&data_bytes.to_le_bytes());
        h
    }

    pub fn write_stereo_i16(&mut self, samples: &[[i16; 2]]) -> FrehmResult<()> {
        let w = self
            .writer
            .as_mut()
            .ok_or_else(|| FrehmError::new("FREHM_E_INTERNAL", "WAV writer already finalized"))?;
        if self.channels == 1 {
            let mut buf = Vec::with_capacity(samples.len() * 2);
            for s in samples {
                let mono = (((s[0] as i32) + (s[1] as i32)) / 2) as i16;
                buf.extend_from_slice(&mono.to_le_bytes());
            }
            w.write_all(&buf).map_err(|e| {
                FrehmError::new(
                    "FREHM_E_INTERNAL",
                    format!("Failed writing WAV mono samples: {}", e),
                )
            })?;
            self.data_bytes += buf.len() as u64;
        } else {
            let mut buf = Vec::with_capacity(samples.len() * 4);
            for s in samples {
                buf.extend_from_slice(&s[0].to_le_bytes());
                buf.extend_from_slice(&s[1].to_le_bytes());
            }
            w.write_all(&buf).map_err(|e| {
                FrehmError::new(
                    "FREHM_E_INTERNAL",
                    format!("Failed writing WAV stereo samples: {}", e),
                )
            })?;
            self.data_bytes += buf.len() as u64;
        }
        Ok(())
    }

    pub fn finish(mut self) -> FrehmResult<PathBuf> {
        let mut w = self
            .writer
            .take()
            .ok_or_else(|| FrehmError::new("FREHM_E_INTERNAL", "WAV writer already finished"))?;
        w.flush()
            .map_err(|e| FrehmError::new("FREHM_E_INTERNAL", format!("WAV flush failed: {}", e)))?;
        let mut file = w.into_inner().map_err(|e| {
            FrehmError::new("FREHM_E_INTERNAL", format!("WAV unwrap failed: {}", e))
        })?;
        let data_u32 = self.data_bytes.min(u32::MAX as u64) as u32;
        let hdr = Self::build_header(self.sample_rate, self.channels, data_u32);
        file.seek(SeekFrom::Start(0)).map_err(|e| {
            FrehmError::new("FREHM_E_INTERNAL", format!("WAV header seek failed: {}", e))
        })?;
        file.write_all(&hdr).map_err(|e| {
            FrehmError::new(
                "FREHM_E_INTERNAL",
                format!("WAV header rewrite failed: {}", e),
            )
        })?;
        file.sync_all()
            .map_err(|e| FrehmError::new("FREHM_E_INTERNAL", format!("WAV fsync failed: {}", e)))?;
        drop(file);
        fs::rename(&self.tmp, &self.dst).map_err(|e| {
            FrehmError::new(
                "FREHM_E_INTERNAL",
                format!("WAV atomic rename failed: {}", e),
            )
        })?;
        self.finished = true;
        Ok(self.dst.clone())
    }
}

impl Drop for StreamingWavWriter {
    fn drop(&mut self) {
        if !self.finished {
            let _ = self.writer.take();
            let _ = fs::remove_file(&self.tmp);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::f64::consts::PI;

    #[test]
    fn test_wav_write_probe_and_range_read() {
        let dir = std::env::temp_dir().join(format!("frehm_wav_test_{}", unique_nonce()));
        fs::create_dir_all(&dir).unwrap();
        let wav_path = dir.join("tone.wav");

        // 2 seconds 44.1kHz stereo sine 1000Hz
        let sr = 44100u32;
        let n = (sr * 2) as usize;
        let mut samples = Vec::with_capacity(n);
        for i in 0..n {
            let v = (0.5 * (2.0 * PI * 1000.0 * (i as f64) / (sr as f64)).sin() * 32767.0).round()
                as i16;
            samples.push([v, v]);
        }
        let mut w = StreamingWavWriter::create(&wav_path, sr, 2).unwrap();
        w.write_stereo_i16(&samples).unwrap();
        w.finish().unwrap();

        let hdr = probe_wav_header(&wav_path).unwrap();
        assert_eq!(hdr.sample_rate, 44100);
        assert_eq!(hdr.channels, 2);
        assert_eq!(hdr.num_frames, 88200);
        assert_eq!(hdr.codec, "pcm_s16le");

        // Read 0.5s range resampled to 48kHz
        let (pcm, out_sr) =
            read_wav_range_stereo_f64(&wav_path, 0.5, Some(0.5), Some(48000)).unwrap();
        assert_eq!(out_sr, 48000);
        assert_eq!(pcm.len(), 24000);
        // Check RMS energy is close to 0.5/sqrt(2) ~= 0.3535
        let rms = (pcm.iter().map(|s| s[0] * s[0]).sum::<f64>() / pcm.len() as f64).sqrt();
        assert!((rms - 0.3535).abs() < 0.01, "rms={}", rms);

        let _ = fs::remove_dir_all(&dir);
    }
}

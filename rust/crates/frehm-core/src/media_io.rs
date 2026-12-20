//! Swappable Media I/O boundary for Frehm:
//! - `InMemoryMediaIO`: 100% FFmpeg-free raw frame/PCM backend for core tests
//! - `FFmpegMediaIO`: pure container demux/mux, codec decode/encode, and pixel/sample format
//!   conversion ONLY. Zero FFmpeg video/audio editing filters (`-vf`, `-af`, `-filter_complex`).
//! - Bounded async prefetch, accurate keyframe seek with safe sequential fallback, and strict
//!   RAII Drop cleanup guaranteeing 0 orphan processes or open decoders.

use std::collections::HashMap;
use std::fs;
use std::io::{Read, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{self, Receiver, SyncSender};
use std::sync::{Arc, Mutex, OnceLock};
use std::thread::{self, JoinHandle};
use std::time::UNIX_EPOCH;

use crate::error::{FrehmError, FrehmResult};
use crate::json::{parse_json, JsonValue};
use crate::mkv_vfr::mux_vfr_mkv_from_encoded;
use crate::path_safety::{canonicalize_existing_or_lexical, current_pid, unique_nonce};
use crate::png_io::{probe_png_dimensions, read_png_rgba};
use crate::timebase::{parse_rational_str, Rat};
use crate::wav_io::{probe_wav_header, read_wav_range_stereo_f64};

#[derive(Debug, Clone)]
pub struct MediaProbe {
    pub path: String,
    pub kind: String, // "video" | "image" | "audio"
    pub width: u32,
    pub height: u32,
    pub fps_num: i64,
    pub fps_den: i64,
    pub frame_count: usize,
    pub duration_s: f64,
    pub has_video: bool,
    pub has_audio: bool,
    pub audio_sample_rate: u32,
    pub audio_channels: u16,
    pub is_vfr: bool,
    pub vfr_pts_ticks: Vec<i64>,
    pub vfr_frame_durations: Vec<i64>,
    pub vfr_end_pts_ticks: Option<i64>,
    pub vfr_time_base_num: i64,
    pub vfr_time_base_den: i64,
    pub format_start_time_s: f64,
    pub video_start_time_s: f64,
    pub audio_start_time_s: f64,
    pub video_codec: String,
    pub audio_codec: String,
    pub pix_fmt: String,
    pub color_primaries: String,
    pub color_transfer: String,
    pub color_space: String,
    pub size_bytes: u64,
}

impl MediaProbe {
    pub fn fps_rat(&self) -> Rat {
        Rat::new(self.fps_num.max(1) as i128, self.fps_den.max(1) as i128)
    }

    pub fn vfr_time_base(&self) -> Rat {
        Rat::new(
            self.vfr_time_base_num.max(1) as i128,
            self.vfr_time_base_den.max(1) as i128,
        )
    }

    pub fn to_json(&self) -> JsonValue {
        let mut pairs = vec![
            ("path".into(), JsonValue::Str(self.path.clone())),
            ("kind".into(), JsonValue::Str(self.kind.clone())),
            ("width".into(), JsonValue::Int(self.width as i64)),
            ("height".into(), JsonValue::Int(self.height as i64)),
            ("fps_num".into(), JsonValue::Int(self.fps_num)),
            ("fps_den".into(), JsonValue::Int(self.fps_den)),
            (
                "frame_count".into(),
                JsonValue::Int(self.frame_count as i64),
            ),
            ("duration_s".into(), JsonValue::Float(self.duration_s)),
            ("has_video".into(), JsonValue::Bool(self.has_video)),
            ("has_audio".into(), JsonValue::Bool(self.has_audio)),
            (
                "audio_sample_rate".into(),
                JsonValue::Int(self.audio_sample_rate as i64),
            ),
            (
                "audio_channels".into(),
                JsonValue::Int(self.audio_channels as i64),
            ),
            ("is_vfr".into(), JsonValue::Bool(self.is_vfr)),
            (
                "vfr_pts_count".into(),
                JsonValue::Int(self.vfr_pts_ticks.len() as i64),
            ),
            (
                "vfr_time_base_num".into(),
                JsonValue::Int(self.vfr_time_base_num),
            ),
            (
                "vfr_time_base_den".into(),
                JsonValue::Int(self.vfr_time_base_den),
            ),
            (
                "format_start_time_s".into(),
                JsonValue::Float(self.format_start_time_s),
            ),
            (
                "video_start_time_s".into(),
                JsonValue::Float(self.video_start_time_s),
            ),
            (
                "audio_start_time_s".into(),
                JsonValue::Float(self.audio_start_time_s),
            ),
            (
                "video_codec".into(),
                JsonValue::Str(self.video_codec.clone()),
            ),
            (
                "audio_codec".into(),
                JsonValue::Str(self.audio_codec.clone()),
            ),
            ("pix_fmt".into(), JsonValue::Str(self.pix_fmt.clone())),
            (
                "color_primaries".into(),
                JsonValue::Str(self.color_primaries.clone()),
            ),
            (
                "color_transfer".into(),
                JsonValue::Str(self.color_transfer.clone()),
            ),
            (
                "color_space".into(),
                JsonValue::Str(self.color_space.clone()),
            ),
            ("size_bytes".into(), JsonValue::Int(self.size_bytes as i64)),
        ];
        if let Some(et) = self.vfr_end_pts_ticks {
            pairs.push(("vfr_end_pts_ticks".into(), JsonValue::Int(et)));
        }
        JsonValue::Object(pairs)
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum RawPixFmt {
    Rgb24,
    Yuv420p,
    Bgr0,
    Gray,
}

impl RawPixFmt {
    pub fn as_ffmpeg_str(self) -> &'static str {
        match self {
            RawPixFmt::Rgb24 => "rgb24",
            RawPixFmt::Yuv420p => "yuv420p",
            RawPixFmt::Bgr0 => "bgr0",
            RawPixFmt::Gray => "gray",
        }
    }

    pub fn frame_bytes(self, width: u32, height: u32) -> usize {
        let w = width as usize;
        let h = height as usize;
        match self {
            RawPixFmt::Rgb24 => w * h * 3,
            RawPixFmt::Yuv420p => (w * h * 3) / 2,
            RawPixFmt::Bgr0 => w * h * 4,
            RawPixFmt::Gray => w * h,
        }
    }
}

/// Zero-copy view into decoded YUV420p/YUVJ420p planes for fused pure-Rust spatial transform.
#[derive(Debug, Clone, Copy)]
pub struct Yuv420pPlaneView<'a> {
    pub y: &'a [u8],
    pub u: &'a [u8],
    pub v: &'a [u8],
    pub y_stride: usize,
    pub u_stride: usize,
    pub v_stride: usize,
    pub width: u32,
    pub height: u32,
    /// 0 = ITU-R BT.709, 1 = ITU-R BT.601
    pub color_matrix: i32,
    /// true = PC/JPEG full range, false = TV/MPEG studio range
    pub full_range: bool,
}

/// Owned handle to a C-allocated AVFrame with deterministic Drop cleanup (zero leaks on error).
pub struct OwnedAvFrame {
    ptr: *mut std::ffi::c_void,
    drop_fn: unsafe extern "C" fn(*mut std::ffi::c_void),
}

unsafe impl Send for OwnedAvFrame {}

impl OwnedAvFrame {
    /// # Safety
    /// `ptr` must be a valid non-null frame pointer paired with its matching C destructor `drop_fn`.
    pub unsafe fn from_raw(
        ptr: *mut std::ffi::c_void,
        drop_fn: unsafe extern "C" fn(*mut std::ffi::c_void),
    ) -> Self {
        Self { ptr, drop_fn }
    }

    pub fn into_raw(mut self) -> *mut std::ffi::c_void {
        let p = self.ptr;
        self.ptr = std::ptr::null_mut();
        p
    }
}

impl Drop for OwnedAvFrame {
    fn drop(&mut self) {
        if !self.ptr.is_null() {
            unsafe { (self.drop_fn)(self.ptr) };
            self.ptr = std::ptr::null_mut();
        }
    }
}

pub trait VideoFrameReader: Send {
    fn width(&self) -> u32;
    fn height(&self) -> u32;
    fn pix_fmt(&self) -> RawPixFmt;
    fn get_frame(&mut self, frame_index: usize) -> FrehmResult<&[u8]>;
    fn get_frame_yuv420p(
        &mut self,
        _frame_index: usize,
    ) -> FrehmResult<Option<Yuv420pPlaneView<'_>>> {
        Ok(None)
    }
    /// Directly convert decoded YUV420p frame into packed BT.709 TV YUV420p in `dst` (matching
    /// FFmpeg CLI `auto_scale_0` SWS_BICUBIC 0-LSB). Returns `Ok(true)` if converted.
    fn convert_frame_yuv420p_bt709(
        &mut self,
        _frame_index: usize,
        _dst: &mut [u8],
    ) -> FrehmResult<bool> {
        Ok(false)
    }
    /// Directly convert decoded YUV420p frame into an owned BT.709 TV AVFrame for zero-copy
    /// submission to the in-process encoder.
    fn convert_frame_bt709_avframe(
        &mut self,
        _frame_index: usize,
    ) -> FrehmResult<Option<OwnedAvFrame>> {
        Ok(None)
    }
    fn close(&mut self);
    fn fast_seeks(&self) -> usize {
        0
    }
    fn sequential_fallbacks(&self) -> usize {
        0
    }
}

#[derive(Debug, Clone)]
pub struct EncodeVideoParams {
    pub output_path: PathBuf,
    pub width: u32,
    pub height: u32,
    pub fps: Rat,
    pub in_pix_fmt: RawPixFmt,
    pub codec: String,
    pub preset: String,
    pub crf: i64,
    pub lossless: bool,
    pub pixel_format: Option<String>,
    pub bframes: i64,
    pub gop_size: Option<i64>,
    pub audio_wav_path: Option<PathBuf>,
    pub audio_bitrate: String,
    pub sample_rate: u32,
    pub audio_channels: u16,
    /// True only when `in_pix_fmt == Yuv420p` AND the source stream is already verified
    /// BT.709 limited-range (TV), allowing color-matrix-preserving copy into BT.709 TV MP4.
    pub in_color_is_bt709_tv: bool,
    /// When true (e.g. Metal GPU render path), isolate video encoding in a child ffmpeg
    /// process to avoid in-process scheduler contention between libx264 worker threads
    /// and Metal command-buffer completion callbacks.
    pub isolate_encoder_process: bool,
    /// When true, this encode targets a persistent cache chunk (allowing memory-bounded
    /// short SD chunk x264 threading/lookahead without affecting full/HD/4K renders).
    pub is_chunk_encode: bool,
}

pub type FrameEmit<'a> = &'a mut dyn FnMut(Vec<u8>) -> FrehmResult<()>;
pub type FrameProducer<'a> = &'a mut dyn FnMut(FrameEmit<'_>) -> FrehmResult<()>;
pub type AvFrameEmit<'a> = &'a mut dyn FnMut(OwnedAvFrame) -> FrehmResult<()>;
pub type AvFrameProducer<'a> = &'a mut dyn FnMut(AvFrameEmit<'_>) -> FrehmResult<()>;

pub trait MediaIO: Send + Sync {
    fn probe_media(&self, path: &Path, collect_vfr_pts: bool) -> FrehmResult<MediaProbe>;
    fn open_video_reader(
        &self,
        path: &Path,
        probe: &MediaProbe,
        pix_fmt: RawPixFmt,
    ) -> FrehmResult<Box<dyn VideoFrameReader>>;
    fn read_image_rgba(&self, path: &Path) -> FrehmResult<(u32, u32, Vec<u8>)>;
    fn read_audio_pcm_range(
        &self,
        path: &Path,
        start_sec: f64,
        duration_sec: Option<f64>,
        sample_rate: u32,
        probe: Option<&MediaProbe>,
    ) -> FrehmResult<Vec<[f64; 2]>>;
    fn encode_video_stream(
        &self,
        params: &EncodeVideoParams,
        frame_producer: FrameProducer<'_>,
    ) -> FrehmResult<usize>;
    fn encode_video_avframe_stream(
        &self,
        _params: &EncodeVideoParams,
        _frame_producer: AvFrameProducer<'_>,
    ) -> FrehmResult<Option<usize>> {
        Ok(None)
    }
    fn encode_audio_only(
        &self,
        audio_wav_path: &Path,
        output_path: &Path,
        sample_rate: u32,
        audio_channels: u16,
        audio_bitrate: &str,
        lossless: bool,
    ) -> FrehmResult<()>;
    #[allow(clippy::too_many_arguments)]
    fn encode_vfr_lossless_mkv(
        &self,
        output_path: &Path,
        width: u32,
        height: u32,
        pts_ticks_ms: &[i64],
        dur_ticks_ms: &[i64],
        pixel_format: Option<&str>,
        frame_producer: FrameProducer<'_>,
    ) -> FrehmResult<usize>;
    #[allow(clippy::too_many_arguments)]
    fn concat_video_chunks(
        &self,
        chunk_paths: &[PathBuf],
        output_path: &Path,
        fps: Rat,
        audio_wav_path: Option<&Path>,
        audio_bitrate: &str,
        sample_rate: u32,
        audio_channels: u16,
        lossless: bool,
    ) -> FrehmResult<()>;
}

// ============================================================================
// 100% FFmpeg-Free InMemoryMediaIO (for unit/raw-core verification)
// ============================================================================

#[derive(Debug, Clone)]
pub struct InMemoryVideo {
    pub width: u32,
    pub height: u32,
    pub fps_num: i64,
    pub fps_den: i64,
    pub frames_rgb24: Vec<Vec<u8>>,
    pub audio_pcm: Option<Vec<[f64; 2]>>,
    pub audio_sample_rate: u32,
    pub video_start_time_s: f64,
    pub audio_start_time_s: f64,
    pub vfr_pts_ticks: Vec<i64>,
    pub vfr_time_base_num: i64,
    pub vfr_time_base_den: i64,
}

#[derive(Debug, Clone)]
pub struct InMemoryAudio {
    pub pcm: Vec<[f64; 2]>,
    pub sample_rate: u32,
    pub channels: u16,
}

#[derive(Debug, Clone)]
pub struct InMemoryImage {
    pub width: u32,
    pub height: u32,
    pub rgba: Vec<u8>,
}

#[derive(Default)]
pub struct InMemoryMediaIO {
    pub videos: HashMap<String, InMemoryVideo>,
    pub audios: HashMap<String, InMemoryAudio>,
    pub images: HashMap<String, InMemoryImage>,
}

struct InMemoryVideoReader {
    width: u32,
    height: u32,
    frames: Vec<Vec<u8>>,
}

impl VideoFrameReader for InMemoryVideoReader {
    fn width(&self) -> u32 {
        self.width
    }
    fn height(&self) -> u32 {
        self.height
    }
    fn pix_fmt(&self) -> RawPixFmt {
        RawPixFmt::Rgb24
    }
    fn get_frame(&mut self, frame_index: usize) -> FrehmResult<&[u8]> {
        if self.frames.is_empty() {
            return Err(FrehmError::new(
                "FREHM_E_DECODE_FAILED",
                "Empty in-memory video",
            ));
        }
        let idx = frame_index.min(self.frames.len() - 1);
        Ok(&self.frames[idx])
    }
    fn close(&mut self) {}
}

impl MediaIO for InMemoryMediaIO {
    fn probe_media(&self, path: &Path, _collect_vfr_pts: bool) -> FrehmResult<MediaProbe> {
        let key = path.to_string_lossy().to_string();
        if let Some(v) = self.videos.get(&key) {
            let fps = (v.fps_num as f64) / (v.fps_den.max(1) as f64);
            let is_vfr = !v.vfr_pts_ticks.is_empty();
            return Ok(MediaProbe {
                path: key,
                kind: "video".into(),
                width: v.width,
                height: v.height,
                fps_num: v.fps_num,
                fps_den: v.fps_den,
                frame_count: v.frames_rgb24.len(),
                duration_s: (v.frames_rgb24.len() as f64) / fps.max(1e-6),
                has_video: true,
                has_audio: v.audio_pcm.is_some(),
                audio_sample_rate: if v.audio_pcm.is_some() {
                    v.audio_sample_rate
                } else {
                    0
                },
                audio_channels: if v.audio_pcm.is_some() { 2 } else { 0 },
                is_vfr,
                vfr_pts_ticks: v.vfr_pts_ticks.clone(),
                vfr_frame_durations: Vec::new(),
                vfr_end_pts_ticks: None,
                vfr_time_base_num: v.vfr_time_base_num.max(1),
                vfr_time_base_den: v.vfr_time_base_den.max(1),
                format_start_time_s: 0.0,
                video_start_time_s: v.video_start_time_s,
                audio_start_time_s: v.audio_start_time_s,
                video_codec: "rawvideo".into(),
                audio_codec: if v.audio_pcm.is_some() {
                    "pcm_f64".into()
                } else {
                    String::new()
                },
                pix_fmt: "rgb24".into(),
                color_primaries: String::new(),
                color_transfer: String::new(),
                color_space: String::new(),
                size_bytes: 0,
            });
        }
        if let Some(img) = self.images.get(&key) {
            return Ok(MediaProbe {
                path: key,
                kind: "image".into(),
                width: img.width,
                height: img.height,
                fps_num: 1,
                fps_den: 1,
                frame_count: 1,
                duration_s: 0.0,
                has_video: true,
                has_audio: false,
                audio_sample_rate: 0,
                audio_channels: 0,
                is_vfr: false,
                vfr_pts_ticks: Vec::new(),
                vfr_frame_durations: Vec::new(),
                vfr_end_pts_ticks: None,
                vfr_time_base_num: 1,
                vfr_time_base_den: 1000,
                format_start_time_s: 0.0,
                video_start_time_s: 0.0,
                audio_start_time_s: 0.0,
                video_codec: "rgba".into(),
                audio_codec: String::new(),
                pix_fmt: "rgba".into(),
                color_primaries: String::new(),
                color_transfer: String::new(),
                color_space: String::new(),
                size_bytes: img.rgba.len() as u64,
            });
        }
        if let Some(a) = self.audios.get(&key) {
            return Ok(MediaProbe {
                path: key,
                kind: "audio".into(),
                width: 0,
                height: 0,
                fps_num: 0,
                fps_den: 1,
                frame_count: 0,
                duration_s: (a.pcm.len() as f64) / (a.sample_rate.max(1) as f64),
                has_video: false,
                has_audio: true,
                audio_sample_rate: a.sample_rate,
                audio_channels: a.channels,
                is_vfr: false,
                vfr_pts_ticks: Vec::new(),
                vfr_frame_durations: Vec::new(),
                vfr_end_pts_ticks: None,
                vfr_time_base_num: 1,
                vfr_time_base_den: 1000,
                format_start_time_s: 0.0,
                video_start_time_s: 0.0,
                audio_start_time_s: 0.0,
                video_codec: String::new(),
                audio_codec: "pcm_f64".into(),
                pix_fmt: String::new(),
                color_primaries: String::new(),
                color_transfer: String::new(),
                color_space: String::new(),
                size_bytes: 0,
            });
        }
        if path
            .extension()
            .and_then(|e| e.to_str())
            .map(|s| s.eq_ignore_ascii_case("wav"))
            .unwrap_or(false)
            && path.is_file()
        {
            let hdr = probe_wav_header(path)?;
            return Ok(MediaProbe {
                path: key,
                kind: "audio".into(),
                width: 0,
                height: 0,
                fps_num: 0,
                fps_den: 1,
                frame_count: 0,
                duration_s: hdr.duration_s,
                has_video: false,
                has_audio: true,
                audio_sample_rate: hdr.sample_rate,
                audio_channels: hdr.channels,
                is_vfr: false,
                vfr_pts_ticks: Vec::new(),
                vfr_frame_durations: Vec::new(),
                vfr_end_pts_ticks: None,
                vfr_time_base_num: 1,
                vfr_time_base_den: 1000,
                format_start_time_s: 0.0,
                video_start_time_s: 0.0,
                audio_start_time_s: 0.0,
                video_codec: String::new(),
                audio_codec: hdr.codec,
                pix_fmt: String::new(),
                color_primaries: String::new(),
                color_transfer: String::new(),
                color_space: String::new(),
                size_bytes: fs::metadata(path).map(|m| m.len()).unwrap_or(0),
            });
        }
        Err(FrehmError::new(
            "FREHM_E_MEDIA_MISSING",
            format!("InMemory media not found: {}", key),
        )
        .with_path(key))
    }

    fn open_video_reader(
        &self,
        path: &Path,
        _probe: &MediaProbe,
        _pix_fmt: RawPixFmt,
    ) -> FrehmResult<Box<dyn VideoFrameReader>> {
        let key = path.to_string_lossy().to_string();
        let v = self.videos.get(&key).ok_or_else(|| {
            FrehmError::new(
                "FREHM_E_MEDIA_MISSING",
                format!("InMemory video not found: {}", key),
            )
        })?;
        Ok(Box::new(InMemoryVideoReader {
            width: v.width,
            height: v.height,
            frames: v.frames_rgb24.clone(),
        }))
    }

    fn read_image_rgba(&self, path: &Path) -> FrehmResult<(u32, u32, Vec<u8>)> {
        let key = path.to_string_lossy().to_string();
        if let Some(img) = self.images.get(&key) {
            return Ok((img.width, img.height, img.rgba.clone()));
        }
        if path
            .extension()
            .and_then(|e| e.to_str())
            .map(|s| s.eq_ignore_ascii_case("png"))
            .unwrap_or(false)
            && path.is_file()
        {
            return read_png_rgba(path);
        }
        Err(FrehmError::new(
            "FREHM_E_MEDIA_MISSING",
            format!("InMemory image not found: {}", key),
        ))
    }

    fn read_audio_pcm_range(
        &self,
        path: &Path,
        start_sec: f64,
        duration_sec: Option<f64>,
        sample_rate: u32,
        _probe: Option<&MediaProbe>,
    ) -> FrehmResult<Vec<[f64; 2]>> {
        let key = path.to_string_lossy().to_string();
        let pcm_opt: Option<&[[f64; 2]]> = if let Some(a) = self.audios.get(&key) {
            Some(&a.pcm)
        } else if let Some(v) = self.videos.get(&key) {
            v.audio_pcm.as_deref()
        } else {
            None
        };
        if let Some(pcm) = pcm_opt {
            let s0 = ((start_sec.max(0.0) * (sample_rate as f64)).round() as usize).min(pcm.len());
            let s1 = match duration_sec {
                Some(d) => {
                    (s0 + ((d.max(0.0) * (sample_rate as f64)).ceil() as usize)).min(pcm.len())
                }
                None => pcm.len(),
            };
            return Ok(pcm[s0..s1].to_vec());
        }
        if path
            .extension()
            .and_then(|e| e.to_str())
            .map(|s| s.eq_ignore_ascii_case("wav"))
            .unwrap_or(false)
            && path.is_file()
        {
            let (pcm, _) =
                read_wav_range_stereo_f64(path, start_sec, duration_sec, Some(sample_rate))?;
            return Ok(pcm);
        }
        Ok(Vec::new())
    }

    fn encode_video_stream(
        &self,
        _params: &EncodeVideoParams,
        _frame_producer: FrameProducer<'_>,
    ) -> FrehmResult<usize> {
        Err(FrehmError::new(
            "FREHM_E_INTERNAL",
            "InMemoryMediaIO does not encode container streams",
        ))
    }

    fn encode_audio_only(
        &self,
        _audio_wav_path: &Path,
        _output_path: &Path,
        _sample_rate: u32,
        _audio_channels: u16,
        _audio_bitrate: &str,
        _lossless: bool,
    ) -> FrehmResult<()> {
        Err(FrehmError::new(
            "FREHM_E_INTERNAL",
            "InMemoryMediaIO does not encode container streams",
        ))
    }

    fn encode_vfr_lossless_mkv(
        &self,
        _output_path: &Path,
        _width: u32,
        _height: u32,
        _pts_ticks_ms: &[i64],
        _dur_ticks_ms: &[i64],
        _pixel_format: Option<&str>,
        _frame_producer: FrameProducer<'_>,
    ) -> FrehmResult<usize> {
        Err(FrehmError::new(
            "FREHM_E_INTERNAL",
            "InMemoryMediaIO does not encode VFR MKV",
        ))
    }

    fn concat_video_chunks(
        &self,
        _chunk_paths: &[PathBuf],
        _output_path: &Path,
        _fps: Rat,
        _audio_wav_path: Option<&Path>,
        _audio_bitrate: &str,
        _sample_rate: u32,
        _audio_channels: u16,
        _lossless: bool,
    ) -> FrehmResult<()> {
        Err(FrehmError::new(
            "FREHM_E_INTERNAL",
            "InMemoryMediaIO does not concat chunks",
        ))
    }
}

// ============================================================================
// Pure-I/O FFmpegMediaIO (Zero Editing Filters, Guaranteed Zero Orphans)
// ============================================================================

fn is_intra_only_codec(codec: &str) -> bool {
    matches!(
        codec,
        "ffv1" | "mjpeg" | "png" | "rawvideo" | "prores" | "huffyuv" | "utvideo" | "dnxhd"
    )
}

fn is_fast_seek_codec(codec: &str) -> bool {
    is_intra_only_codec(codec)
        || matches!(
            codec,
            "h264" | "hevc" | "h265" | "mpeg4" | "vp8" | "vp9" | "av1" | "mpeg2video"
        )
}

fn safe_json_f64(val: Option<&JsonValue>, default: f64) -> f64 {
    match val {
        Some(JsonValue::Float(f)) if f.is_finite() => *f,
        Some(JsonValue::Int(i)) => *i as f64,
        Some(JsonValue::Str(s)) => {
            let t = s.trim();
            if t.is_empty() || t.eq_ignore_ascii_case("N/A") {
                default
            } else {
                t.parse::<f64>()
                    .ok()
                    .filter(|f| f.is_finite())
                    .unwrap_or(default)
            }
        }
        _ => default,
    }
}

fn safe_json_i64(val: Option<&JsonValue>) -> Option<i64> {
    match val {
        Some(JsonValue::Int(i)) => Some(*i),
        Some(JsonValue::Str(s)) => {
            let t = s.trim();
            if t.is_empty() || t.eq_ignore_ascii_case("N/A") {
                None
            } else {
                t.parse::<i64>().ok()
            }
        }
        _ => None,
    }
}

fn compute_mp4_timescale(fps: Rat) -> i64 {
    if fps.den == 1 {
        let num = fps.num as i64;
        let mut p2 = 1i64;
        while num * p2 < 12000 {
            p2 *= 2;
        }
        if num * p2 <= 90000 {
            num * p2
        } else {
            let mult = ((12000.0 / (num as f64)).ceil() as i64).max(1);
            num * mult
        }
    } else {
        (fps.num as i64).max(1000)
    }
}

type ProbeCacheKey = (String, u64, u128, bool);

fn probe_cache() -> &'static Mutex<HashMap<ProbeCacheKey, MediaProbe>> {
    static CACHE: OnceLock<Mutex<HashMap<ProbeCacheKey, MediaProbe>>> = OnceLock::new();
    CACHE.get_or_init(|| Mutex::new(HashMap::new()))
}

enum PrefetchMsg {
    Frame(usize, Vec<u8>),
    Eof(String),
}

pub struct SequentialFFmpegVideoReader {
    path: PathBuf,
    width: u32,
    height: u32,
    pix_fmt: RawPixFmt,
    frame_bytes: usize,
    ffmpeg_bin: String,
    fps: Option<Rat>,
    video_codec: String,
    is_vfr: bool,
    video_start_time_s: f64,
    format_start_time_s: f64,
    vfr_pts_ticks: Vec<i64>,
    vfr_time_base: Rat,

    child: Option<Child>,
    stop_flag: Option<Arc<AtomicBool>>,
    ready_rx: Option<Receiver<PrefetchMsg>>,
    free_tx: Option<SyncSender<Vec<u8>>>,
    reader_thread: Option<JoinHandle<()>>,

    current_index: isize,
    current_buf: Option<Vec<u8>>,
    eof: bool,
    started_with_fast_seek: bool,
    fast_seeks_cnt: usize,
    sequential_fallbacks_cnt: usize,
}

impl SequentialFFmpegVideoReader {
    pub fn new(path: PathBuf, probe: &MediaProbe, pix_fmt: RawPixFmt, ffmpeg_bin: String) -> Self {
        let width = probe.width;
        let height = probe.height;
        let frame_bytes = pix_fmt.frame_bytes(width, height);
        Self {
            path,
            width,
            height,
            pix_fmt,
            frame_bytes,
            ffmpeg_bin,
            fps: if probe.fps_num > 0 && probe.fps_den > 0 {
                Some(probe.fps_rat())
            } else {
                None
            },
            video_codec: probe.video_codec.to_ascii_lowercase(),
            is_vfr: probe.is_vfr,
            video_start_time_s: probe.video_start_time_s,
            format_start_time_s: probe.format_start_time_s,
            vfr_pts_ticks: probe.vfr_pts_ticks.clone(),
            vfr_time_base: probe.vfr_time_base(),
            child: None,
            stop_flag: None,
            ready_rx: None,
            free_tx: None,
            reader_thread: None,
            current_index: -1,
            current_buf: None,
            eof: false,
            started_with_fast_seek: false,
            fast_seeks_cnt: 0,
            sequential_fallbacks_cnt: 0,
        }
    }

    fn compute_fast_seek_sec(&self, target: usize) -> Option<f64> {
        if target < 12 {
            return None;
        }
        if !is_fast_seek_codec(&self.video_codec) {
            return None;
        }
        if !self.video_start_time_s.is_finite() || !self.format_start_time_s.is_finite() {
            return None;
        }
        if self.is_vfr {
            if self.vfr_pts_ticks.is_empty() || target == 0 || target >= self.vfr_pts_ticks.len() {
                return None;
            }
            let prev_t = self.vfr_pts_ticks[target - 1];
            let cur_t = self.vfr_pts_ticks[target];
            if cur_t <= prev_t {
                return None;
            }
            let tb_f = self.vfr_time_base.to_f64();
            let dt_sec = ((cur_t - prev_t) as f64) * tb_f;
            if dt_sec < 0.002 {
                return None;
            }
            let mid_sec = (((prev_t + cur_t) as f64) * 0.5) * tb_f - self.format_start_time_s;
            return if mid_sec > 0.0 { Some(mid_sec) } else { None };
        }

        let fps = self.fps?;
        let fps_f = fps.to_f64();
        if fps_f <= 0.0 {
            return None;
        }
        let rel_start = self.video_start_time_s - self.format_start_time_s;
        if rel_start < -0.1 {
            return None;
        }
        let t_seek = if is_intra_only_codec(&self.video_codec) && rel_start.abs() < 1e-6 {
            (target as f64) / fps_f
        } else {
            rel_start + ((target as f64) / fps_f - 0.4 / fps_f)
        };
        if t_seek > 0.0 {
            Some(t_seek)
        } else {
            None
        }
    }

    /// Pre-warm the decoder subprocess at `seek_frame` so sequential clips overlap spawn+first-frame latency.
    pub fn prewarm(&mut self, seek_frame: usize) -> FrehmResult<()> {
        if self.child.is_none() {
            self.start(seek_frame)?;
        }
        Ok(())
    }

    fn start(&mut self, seek_frame: usize) -> FrehmResult<()> {
        self.close();
        let mut cmd = Command::new(&self.ffmpeg_bin);
        cmd.arg("-nostdin").arg("-v").arg("error");

        let seek_sec = if seek_frame > 0 {
            self.compute_fast_seek_sec(seek_frame)
        } else {
            None
        };
        let start_idx: isize = if let Some(ss) = seek_sec {
            cmd.arg("-ss").arg(format!("{:.9}", ss));
            self.started_with_fast_seek = true;
            self.fast_seeks_cnt += 1;
            (seek_frame as isize) - 1
        } else {
            self.started_with_fast_seek = false;
            -1
        };

        let is_4k_plus = (self.width as u64) * (self.height as u64) >= 3_600_000;
        if is_4k_plus {
            cmd.arg("-threads").arg("2");
        }

        cmd.args([
            "-i",
            &self.path.to_string_lossy(),
            "-map",
            "0:v:0",
            "-fps_mode",
            "passthrough",
            "-f",
            "rawvideo",
            "-pix_fmt",
            self.pix_fmt.as_ffmpeg_str(),
            "-",
        ]);
        cmd.stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());

        let mut child = cmd.spawn().map_err(|e| {
            FrehmError::new(
                "FREHM_E_IO_TOOL_MISSING",
                format!("Failed to spawn {} decoder: {}", self.ffmpeg_bin, e),
            )
            .with_path(self.path.to_string_lossy())
        })?;

        let mut stdout = child.stdout.take().ok_or_else(|| {
            FrehmError::new("FREHM_E_DECODE_FAILED", "Decoder stdout pipe missing")
        })?;
        let stderr = child.stderr.take();

        let n_bufs = if is_4k_plus { 2 } else { 3 };
        let (ready_tx, ready_rx) = mpsc::sync_channel::<PrefetchMsg>(n_bufs);
        let (free_tx, free_rx) = mpsc::sync_channel::<Vec<u8>>(n_bufs + 1);
        for _ in 0..n_bufs {
            let _ = free_tx.send(vec![0u8; self.frame_bytes]);
        }

        let stop_flag = Arc::new(AtomicBool::new(false));
        let stop_clone = Arc::clone(&stop_flag);
        let frame_bytes = self.frame_bytes;

        let handle = thread::spawn(move || {
            let mut next_idx = start_idx;
            while !stop_clone.load(Ordering::Relaxed) {
                let mut buf = match free_rx.recv() {
                    Ok(b) => b,
                    Err(_) => break,
                };
                if stop_clone.load(Ordering::Relaxed) {
                    break;
                }
                if buf.len() != frame_bytes {
                    buf.resize(frame_bytes, 0);
                }
                let mut got = 0usize;
                while got < frame_bytes {
                    match stdout.read(&mut buf[got..frame_bytes]) {
                        Ok(0) => break,
                        Ok(n) => got += n,
                        Err(ref e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
                        Err(_) => break,
                    }
                }
                if got < frame_bytes {
                    let mut err_txt = String::new();
                    if let Some(mut se) = stderr {
                        if !stop_clone.load(Ordering::Relaxed) {
                            let _ = se.read_to_string(&mut err_txt);
                        }
                    }
                    let _ = ready_tx.send(PrefetchMsg::Eof(err_txt.trim().to_string()));
                    break;
                }
                next_idx += 1;
                if ready_tx
                    .send(PrefetchMsg::Frame(next_idx as usize, buf))
                    .is_err()
                {
                    break;
                }
            }
        });

        self.child = Some(child);
        self.stop_flag = Some(stop_flag);
        self.ready_rx = Some(ready_rx);
        self.free_tx = Some(free_tx);
        self.reader_thread = Some(handle);
        self.current_index = start_idx;
        self.current_buf = None;
        self.eof = false;
        Ok(())
    }
}

impl VideoFrameReader for SequentialFFmpegVideoReader {
    fn width(&self) -> u32 {
        self.width
    }
    fn height(&self) -> u32 {
        self.height
    }
    fn pix_fmt(&self) -> RawPixFmt {
        self.pix_fmt
    }
    fn fast_seeks(&self) -> usize {
        self.fast_seeks_cnt
    }
    fn sequential_fallbacks(&self) -> usize {
        self.sequential_fallbacks_cnt
    }

    fn get_frame(&mut self, frame_index: usize) -> FrehmResult<&[u8]> {
        let target = frame_index as isize;
        let can_fast = self.compute_fast_seek_sec(frame_index).is_some();
        if self.child.is_none()
            || target < self.current_index
            || (target - self.current_index >= 24 && can_fast)
        {
            self.start(if can_fast { frame_index } else { 0 })?;
        }

        if target == self.current_index && self.current_buf.is_some() {
            return Ok(self.current_buf.as_deref().unwrap());
        }

        while self.current_index < target {
            if self.eof {
                if let Some(ref b) = self.current_buf {
                    return Ok(b);
                }
                return Err(FrehmError::new(
                    "FREHM_E_DECODE_FAILED",
                    format!(
                        "Video decode EOF before frame {} on {}",
                        frame_index,
                        self.path.display()
                    ),
                )
                .with_path(self.path.to_string_lossy()));
            }
            let msg = match self.ready_rx.as_ref().and_then(|rx| rx.recv().ok()) {
                Some(m) => m,
                None => PrefetchMsg::Eof(String::new()),
            };
            match msg {
                PrefetchMsg::Eof(err_txt) => {
                    if self.started_with_fast_seek && self.current_buf.is_none() {
                        self.sequential_fallbacks_cnt += 1;
                        self.start(0)?;
                        continue;
                    }
                    self.eof = true;
                    if let Some(ref b) = self.current_buf {
                        return Ok(b);
                    }
                    return Err(FrehmError::new(
                        "FREHM_E_DECODE_FAILED",
                        format!(
                            "Video decode EOF before frame {} on {}: {}",
                            frame_index,
                            self.path.display(),
                            err_txt
                        ),
                    )
                    .with_path(self.path.to_string_lossy()));
                }
                PrefetchMsg::Frame(idx, buf) => {
                    if let Some(old_buf) = self.current_buf.replace(buf) {
                        if let Some(ref ftx) = self.free_tx {
                            let _ = ftx.try_send(old_buf);
                        }
                    }
                    self.current_index = idx as isize;
                }
            }
        }
        Ok(self.current_buf.as_deref().unwrap())
    }

    fn close(&mut self) {
        if let Some(sf) = self.stop_flag.take() {
            sf.store(true, Ordering::SeqCst);
        }
        // Drop channels first so prefetch thread unblocks immediately
        self.free_tx.take();
        self.ready_rx.take();

        if let Some(mut ch) = self.child.take() {
            if ch.try_wait().ok().flatten().is_none() {
                let _ = ch.kill();
            }
            let _ = ch.wait();
        }
        if let Some(th) = self.reader_thread.take() {
            let _ = th.join();
        }
        self.current_buf = None;
    }
}

impl Drop for SequentialFFmpegVideoReader {
    fn drop(&mut self) {
        self.close();
    }
}

#[derive(Debug, Clone)]
pub struct FFmpegMediaIO {
    pub ffmpeg_bin: String,
    pub ffprobe_bin: String,
}

impl Default for FFmpegMediaIO {
    fn default() -> Self {
        Self {
            ffmpeg_bin: "ffmpeg".into(),
            ffprobe_bin: "ffprobe".into(),
        }
    }
}

impl FFmpegMediaIO {
    pub fn new() -> Self {
        Self::default()
    }
}

impl MediaIO for FFmpegMediaIO {
    fn probe_media(&self, path: &Path, collect_vfr_pts: bool) -> FrehmResult<MediaProbe> {
        let p = canonicalize_existing_or_lexical(path);
        if !p.is_file() {
            return Err(FrehmError::new(
                "FREHM_E_MEDIA_MISSING",
                format!("Media file not found: {}", p.display()),
            )
            .with_path(p.to_string_lossy()));
        }
        let meta = fs::metadata(&p).map_err(|e| {
            FrehmError::new(
                "FREHM_E_MEDIA_MISSING",
                format!("stat failed on {}: {}", p.display(), e),
            )
            .with_path(p.to_string_lossy())
        })?;
        let size_bytes = meta.len();
        let mtime_ns = meta
            .modified()
            .ok()
            .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
            .map(|d| d.as_nanos())
            .unwrap_or(0);
        let key: ProbeCacheKey = (
            p.to_string_lossy().to_string(),
            size_bytes,
            mtime_ns,
            collect_vfr_pts,
        );
        if let Ok(guard) = probe_cache().lock() {
            if let Some(cached) = guard.get(&key) {
                return Ok(cached.clone());
            }
        }

        let ext = p
            .extension()
            .and_then(|e| e.to_str())
            .map(|s| s.to_ascii_lowercase())
            .unwrap_or_default();

        if ext == "png" {
            let (w, h) = probe_png_dimensions(&p)?;
            let pr = MediaProbe {
                path: p.to_string_lossy().to_string(),
                kind: "image".into(),
                width: w,
                height: h,
                fps_num: 1,
                fps_den: 1,
                frame_count: 1,
                duration_s: 0.0,
                has_video: true,
                has_audio: false,
                audio_sample_rate: 0,
                audio_channels: 0,
                is_vfr: false,
                vfr_pts_ticks: Vec::new(),
                vfr_frame_durations: Vec::new(),
                vfr_end_pts_ticks: None,
                vfr_time_base_num: 1,
                vfr_time_base_den: 1000,
                format_start_time_s: 0.0,
                video_start_time_s: 0.0,
                audio_start_time_s: 0.0,
                video_codec: "png".into(),
                audio_codec: String::new(),
                pix_fmt: "rgba".into(),
                color_primaries: String::new(),
                color_transfer: String::new(),
                color_space: String::new(),
                size_bytes,
            };
            if let Ok(mut g) = probe_cache().lock() {
                g.insert(key, pr.clone());
            }
            return Ok(pr);
        }

        if ext == "wav" {
            let hdr = probe_wav_header(&p)?;
            let pr = MediaProbe {
                path: p.to_string_lossy().to_string(),
                kind: "audio".into(),
                width: 0,
                height: 0,
                fps_num: 0,
                fps_den: 1,
                frame_count: 0,
                duration_s: hdr.duration_s,
                has_video: false,
                has_audio: true,
                audio_sample_rate: hdr.sample_rate,
                audio_channels: hdr.channels,
                is_vfr: false,
                vfr_pts_ticks: Vec::new(),
                vfr_frame_durations: Vec::new(),
                vfr_end_pts_ticks: None,
                vfr_time_base_num: 1,
                vfr_time_base_den: 1000,
                format_start_time_s: 0.0,
                video_start_time_s: 0.0,
                audio_start_time_s: 0.0,
                video_codec: String::new(),
                audio_codec: hdr.codec,
                pix_fmt: String::new(),
                color_primaries: String::new(),
                color_transfer: String::new(),
                color_space: String::new(),
                size_bytes,
            };
            if let Ok(mut g) = probe_cache().lock() {
                g.insert(key, pr.clone());
            }
            return Ok(pr);
        }

        let out = Command::new(&self.ffprobe_bin)
            .args([
                "-v",
                "error",
                "-show_streams",
                "-show_format",
                "-of",
                "json",
            ])
            .arg(&p)
            .output()
            .map_err(|e| {
                FrehmError::new(
                    "FREHM_E_IO_TOOL_MISSING",
                    format!(
                        "Required media I/O tool '{}' failed: {}",
                        self.ffprobe_bin, e
                    ),
                )
            })?;
        if !out.status.success() {
            let err = String::from_utf8_lossy(&out.stderr).trim().to_string();
            return Err(FrehmError::new(
                "FREHM_E_DECODE_FAILED",
                format!("ffprobe failed on {}: {}", p.display(), err),
            )
            .with_path(p.to_string_lossy()));
        }
        let info = parse_json(&String::from_utf8_lossy(&out.stdout)).map_err(|e| {
            FrehmError::new(
                "FREHM_E_DECODE_FAILED",
                format!("Invalid ffprobe JSON: {}", e),
            )
            .with_path(p.to_string_lossy())
        })?;
        let streams = info
            .get("streams")
            .and_then(|v| v.as_array())
            .map(|v| v.as_slice())
            .unwrap_or(&[]);
        let fmt = info.get("format");

        let vstream = streams
            .iter()
            .find(|s| s.get("codec_type").and_then(|v| v.as_str()) == Some("video"));
        let astream = streams
            .iter()
            .find(|s| s.get("codec_type").and_then(|v| v.as_str()) == Some("audio"));

        let dur_s = safe_json_f64(fmt.and_then(|f| f.get("duration")), 0.0);
        let fmt_start_s = safe_json_f64(fmt.and_then(|f| f.get("start_time")), 0.0);

        if vstream.is_none() && astream.is_none() {
            return Err(FrehmError::new(
                "FREHM_E_DECODE_FAILED",
                format!("No video or audio streams found in {}", p.display()),
            )
            .with_path(p.to_string_lossy()));
        }

        if vstream.is_none() {
            let a = astream.unwrap();
            let sr = safe_json_i64(a.get("sample_rate")).unwrap_or(48000).max(1) as u32;
            let ch = safe_json_i64(a.get("channels")).unwrap_or(2).max(1) as u16;
            let a_dur = safe_json_f64(a.get("duration"), dur_s);
            let a_start_s = safe_json_f64(a.get("start_time"), 0.0);
            let pr = MediaProbe {
                path: p.to_string_lossy().to_string(),
                kind: "audio".into(),
                width: 0,
                height: 0,
                fps_num: 0,
                fps_den: 1,
                frame_count: 0,
                duration_s: a_dur,
                has_video: false,
                has_audio: true,
                audio_sample_rate: sr,
                audio_channels: ch,
                is_vfr: false,
                vfr_pts_ticks: Vec::new(),
                vfr_frame_durations: Vec::new(),
                vfr_end_pts_ticks: None,
                vfr_time_base_num: 1,
                vfr_time_base_den: 1000,
                format_start_time_s: fmt_start_s,
                video_start_time_s: 0.0,
                audio_start_time_s: a_start_s,
                video_codec: String::new(),
                audio_codec: a
                    .get("codec_name")
                    .and_then(|v| v.as_str())
                    .unwrap_or("")
                    .to_string(),
                pix_fmt: String::new(),
                color_primaries: String::new(),
                color_transfer: String::new(),
                color_space: String::new(),
                size_bytes,
            };
            if let Ok(mut g) = probe_cache().lock() {
                g.insert(key, pr.clone());
            }
            return Ok(pr);
        }

        let vs = vstream.unwrap();
        let w = safe_json_i64(vs.get("width")).unwrap_or(0) as u32;
        let h = safe_json_i64(vs.get("height")).unwrap_or(0) as u32;
        let r_rate_s = vs
            .get("r_frame_rate")
            .and_then(|v| v.as_str())
            .unwrap_or("30/1")
            .trim();
        let avg_rate_raw = vs
            .get("avg_frame_rate")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .trim();
        let avg_rate_missing =
            avg_rate_raw.is_empty() || avg_rate_raw == "0/0" || avg_rate_raw == "0";
        let avg_rate_s = if avg_rate_missing {
            r_rate_s
        } else {
            avg_rate_raw
        };
        let r_fps = if r_rate_s != "0/0" && r_rate_s != "0" {
            parse_rational_str(r_rate_s, "r_frame_rate").unwrap_or(Rat::new(30, 1))
        } else {
            Rat::new(30, 1)
        };
        let avg_fps = if avg_rate_s != "0/0" && avg_rate_s != "0" {
            parse_rational_str(avg_rate_s, "avg_frame_rate").unwrap_or(r_fps)
        } else {
            r_fps
        };
        let fps = if avg_fps.num > 0 { avg_fps } else { r_fps };

        let v_dur = safe_json_f64(vs.get("duration"), dur_s);
        let mut frame_count = safe_json_i64(vs.get("nb_frames"))
            .filter(|&n| n > 0)
            .unwrap_or(0) as usize;
        if frame_count == 0 {
            if let Some(tags) = vs.get("tags") {
                for tk in ["NUMBER_OF_FRAMES", "NUMBER_OF_FRAMES-eng"] {
                    if let Some(n) = safe_json_i64(tags.get(tk)).filter(|&v| v > 0) {
                        frame_count = n as usize;
                        break;
                    }
                }
            }
        }

        let mut is_vfr = false;
        if !avg_rate_missing && r_fps.num > 0 && avg_fps.num > 0 {
            let rf = r_fps.to_f64();
            let af = avg_fps.to_f64();
            if (rf - af).abs() / af.max(1e-6) > 0.02 {
                is_vfr = true;
            }
        }
        let duration_fps_mismatch = frame_count > 0
            && v_dur > 0.0
            && fps.to_f64() > 0.0
            && (((frame_count as f64) / v_dur) - fps.to_f64()).abs() / fps.to_f64().max(1e-6)
                > 0.02;

        let tb_str = vs
            .get("time_base")
            .and_then(|v| v.as_str())
            .unwrap_or("1/1000");
        let tb = if tb_str.contains('/') {
            parse_rational_str(tb_str, "time_base").unwrap_or(Rat::new(1, 1000))
        } else {
            Rat::new(1, 1000)
        };
        let v_start_s = safe_json_f64(vs.get("start_time"), 0.0);
        let a_start_s = astream
            .map(|a| safe_json_f64(a.get("start_time"), 0.0))
            .unwrap_or(0.0);
        let has_b_frames = safe_json_i64(vs.get("has_b_frames")).unwrap_or(0);

        let mut vfr_pts: Vec<i64> = Vec::new();
        let mut vfr_durs: Vec<i64> = Vec::new();
        let mut vfr_end_ticks: Option<i64> = None;

        if is_vfr
            || avg_rate_missing
            || duration_fps_mismatch
            || collect_vfr_pts
            || frame_count == 0
        {
            let use_packet_mode = has_b_frames == 0;
            let pts_out = if use_packet_mode {
                Command::new(&self.ffprobe_bin)
                    .args([
                        "-v",
                        "error",
                        "-select_streams",
                        "v:0",
                        "-show_entries",
                        "packet=pts,duration",
                        "-of",
                        "json",
                    ])
                    .arg(&p)
                    .output()
            } else {
                Command::new(&self.ffprobe_bin)
                    .args([
                        "-v",
                        "error",
                        "-select_streams",
                        "v:0",
                        "-show_entries",
                        "frame=best_effort_timestamp,pts,duration,pkt_duration",
                        "-of",
                        "json",
                    ])
                    .arg(&p)
                    .output()
            };

            if let Ok(po) = pts_out {
                if po.status.success() {
                    if let Ok(finfo) = parse_json(&String::from_utf8_lossy(&po.stdout)) {
                        let key_name = if use_packet_mode { "packets" } else { "frames" };
                        let items = finfo
                            .get(key_name)
                            .and_then(|v| v.as_array())
                            .map(|v| v.as_slice())
                            .unwrap_or(&[]);
                        let mut parsed_pts = Vec::with_capacity(items.len());
                        let mut parsed_durs = Vec::with_capacity(items.len());
                        for fr in items {
                            let raw_t = if use_packet_mode {
                                safe_json_i64(fr.get("pts"))
                            } else {
                                safe_json_i64(fr.get("best_effort_timestamp"))
                                    .or_else(|| safe_json_i64(fr.get("pts")))
                            };
                            if let Some(t) = raw_t {
                                parsed_pts.push(t);
                                let raw_d = if use_packet_mode {
                                    safe_json_i64(fr.get("duration"))
                                } else {
                                    safe_json_i64(fr.get("duration"))
                                        .or_else(|| safe_json_i64(fr.get("pkt_duration")))
                                };
                                parsed_durs.push(raw_d.filter(|&d| d > 0).unwrap_or(0));
                            }
                        }
                        if !parsed_pts.is_empty() {
                            frame_count = parsed_pts.len();
                            if parsed_pts.len() >= 3 {
                                let mut min_d = i64::MAX;
                                let mut max_d = i64::MIN;
                                for i in 0..parsed_pts.len() - 1 {
                                    let d = parsed_pts[i + 1] - parsed_pts[i];
                                    min_d = min_d.min(d);
                                    max_d = max_d.max(d);
                                }
                                if max_d - min_d > 1 {
                                    is_vfr = true;
                                }
                            }
                            if is_vfr || collect_vfr_pts {
                                let mut last_dur = *parsed_durs.last().unwrap_or(&0);
                                if last_dur <= 0 && !use_packet_mode {
                                    if let Ok(pk_o) = Command::new(&self.ffprobe_bin)
                                        .args([
                                            "-v",
                                            "error",
                                            "-select_streams",
                                            "v:0",
                                            "-show_entries",
                                            "packet=pts,duration",
                                            "-of",
                                            "json",
                                        ])
                                        .arg(&p)
                                        .output()
                                    {
                                        if pk_o.status.success() {
                                            if let Ok(pj) =
                                                parse_json(&String::from_utf8_lossy(&pk_o.stdout))
                                            {
                                                if let Some(last_pk) = pj
                                                    .get("packets")
                                                    .and_then(|v| v.as_array())
                                                    .and_then(|a| a.last())
                                                {
                                                    if let Some(ld) =
                                                        safe_json_i64(last_pk.get("duration"))
                                                            .filter(|&d| d > 0)
                                                    {
                                                        last_dur = ld;
                                                    }
                                                }
                                            }
                                        }
                                    }
                                }
                                let last_pts = *parsed_pts.last().unwrap();
                                if last_dur <= 0 && v_dur > 0.0 {
                                    let est_end =
                                        ((v_start_s + v_dur) / tb.to_f64()).round() as i64;
                                    if est_end > last_pts {
                                        last_dur = est_end - last_pts;
                                    }
                                }
                                if last_dur <= 0 && parsed_pts.len() >= 2 {
                                    last_dur = (last_pts - parsed_pts[parsed_pts.len() - 2]).max(1);
                                }
                                if last_dur <= 0 {
                                    last_dur = (((1.0_f64 / fps.to_f64()) / tb.to_f64()).round()
                                        as i64)
                                        .max(1);
                                }
                                vfr_end_ticks = Some(last_pts + last_dur);
                                vfr_pts = parsed_pts;
                                vfr_durs = parsed_durs;
                            }
                        }
                    }
                }
            }
        }

        if frame_count == 0 && v_dur > 0.0 {
            frame_count = ((v_dur * fps.to_f64()).round() as usize).max(1);
        }

        let vcodec = vs
            .get("codec_name")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string();
        let is_still = matches!(vcodec.as_str(), "png" | "mjpeg" | "webp" | "bmp" | "tiff")
            && frame_count <= 1
            && astream.is_none();

        let pr = MediaProbe {
            path: p.to_string_lossy().to_string(),
            kind: if is_still {
                "image".into()
            } else {
                "video".into()
            },
            width: w,
            height: h,
            fps_num: fps.num as i64,
            fps_den: fps.den as i64,
            frame_count: frame_count.max(1),
            duration_s: v_dur,
            has_video: true,
            has_audio: astream.is_some(),
            audio_sample_rate: astream
                .and_then(|a| safe_json_i64(a.get("sample_rate")))
                .unwrap_or(0) as u32,
            audio_channels: astream
                .and_then(|a| safe_json_i64(a.get("channels")))
                .unwrap_or(0) as u16,
            is_vfr,
            vfr_pts_ticks: vfr_pts,
            vfr_frame_durations: vfr_durs,
            vfr_end_pts_ticks: vfr_end_ticks,
            vfr_time_base_num: tb.num as i64,
            vfr_time_base_den: tb.den as i64,
            format_start_time_s: fmt_start_s,
            video_start_time_s: v_start_s,
            audio_start_time_s: a_start_s,
            video_codec: vcodec,
            audio_codec: astream
                .and_then(|a| a.get("codec_name").and_then(|v| v.as_str()))
                .unwrap_or("")
                .to_string(),
            pix_fmt: vs
                .get("pix_fmt")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string(),
            color_primaries: vs
                .get("color_primaries")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string(),
            color_transfer: vs
                .get("color_transfer")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string(),
            color_space: vs
                .get("color_space")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string(),
            size_bytes,
        };
        if let Ok(mut g) = probe_cache().lock() {
            if g.len() >= 256 {
                g.clear();
            }
            g.insert(key, pr.clone());
        }
        Ok(pr)
    }

    fn open_video_reader(
        &self,
        path: &Path,
        probe: &MediaProbe,
        pix_fmt: RawPixFmt,
    ) -> FrehmResult<Box<dyn VideoFrameReader>> {
        let p = canonicalize_existing_or_lexical(path);
        Ok(Box::new(SequentialFFmpegVideoReader::new(
            p,
            probe,
            pix_fmt,
            self.ffmpeg_bin.clone(),
        )))
    }

    fn read_image_rgba(&self, path: &Path) -> FrehmResult<(u32, u32, Vec<u8>)> {
        let p = canonicalize_existing_or_lexical(path);
        if !p.is_file() {
            return Err(FrehmError::new(
                "FREHM_E_MEDIA_MISSING",
                format!("Image file not found: {}", p.display()),
            )
            .with_path(p.to_string_lossy()));
        }
        let ext = p
            .extension()
            .and_then(|e| e.to_str())
            .map(|s| s.to_ascii_lowercase())
            .unwrap_or_default();
        if ext == "png" {
            if let Ok(decoded) = read_png_rgba(&p) {
                return Ok(decoded);
            }
        }
        let pr = self.probe_media(&p, false)?;
        let out = Command::new(&self.ffmpeg_bin)
            .args(["-nostdin", "-v", "error", "-i"])
            .arg(&p)
            .args(["-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgba", "-"])
            .output()
            .map_err(|e| {
                FrehmError::new("FREHM_E_IO_TOOL_MISSING", format!("ffmpeg failed: {}", e))
            })?;
        let expected = (pr.width as usize) * (pr.height as usize) * 4;
        if !out.status.success() || out.stdout.len() < expected {
            return Err(FrehmError::new(
                "FREHM_E_DECODE_FAILED",
                format!(
                    "Failed to decode image {}: {}",
                    p.display(),
                    String::from_utf8_lossy(&out.stderr).trim()
                ),
            )
            .with_path(p.to_string_lossy()));
        }
        Ok((pr.width, pr.height, out.stdout[..expected].to_vec()))
    }

    fn read_audio_pcm_range(
        &self,
        path: &Path,
        start_sec: f64,
        duration_sec: Option<f64>,
        sample_rate: u32,
        probe: Option<&MediaProbe>,
    ) -> FrehmResult<Vec<[f64; 2]>> {
        let p = canonicalize_existing_or_lexical(path);
        if !p.is_file() {
            return Err(FrehmError::new(
                "FREHM_E_MEDIA_MISSING",
                format!("Audio file not found: {}", p.display()),
            )
            .with_path(p.to_string_lossy()));
        }
        if p.extension()
            .and_then(|e| e.to_str())
            .map(|s| s.eq_ignore_ascii_case("wav"))
            .unwrap_or(false)
        {
            let (pcm, _) =
                read_wav_range_stereo_f64(&p, start_sec, duration_sec, Some(sample_rate))?;
            return Ok(pcm);
        }
        let owned_pr;
        let pr = match probe {
            Some(pr) => pr,
            None => {
                owned_pr = self.probe_media(&p, false)?;
                &owned_pr
            }
        };
        if !pr.has_audio {
            return Ok(Vec::new());
        }
        let decode_ch: usize = if pr.audio_channels == 1 { 1 } else { 2 };
        let audio_rel_offset = (pr.audio_start_time_s - pr.format_start_time_s).max(0.0);
        let ffmpeg_ss = audio_rel_offset + start_sec.max(0.0);

        let mut cmd = Command::new(&self.ffmpeg_bin);
        cmd.args(["-nostdin", "-v", "error"]);
        if ffmpeg_ss >= 3.0 {
            let pre_ss = ffmpeg_ss - 1.5;
            cmd.args(["-ss", &format!("{:.9}", pre_ss), "-i"])
                .arg(&p)
                .args(["-ss", "1.500000000"]);
        } else {
            cmd.arg("-i").arg(&p);
            if ffmpeg_ss > 0.0 {
                cmd.args(["-ss", &format!("{:.9}", ffmpeg_ss)]);
            }
        }
        if let Some(d) = duration_sec {
            cmd.args(["-t", &format!("{:.9}", d.max(0.0))]);
        }
        cmd.args([
            "-map",
            "0:a:0",
            "-f",
            "s16le",
            "-acodec",
            "pcm_s16le",
            "-ac",
            &decode_ch.to_string(),
            "-ar",
            &sample_rate.to_string(),
            "-",
        ]);
        let out = cmd.output().map_err(|e| {
            FrehmError::new(
                "FREHM_E_IO_TOOL_MISSING",
                format!("ffmpeg audio decode failed: {}", e),
            )
        })?;
        if !out.status.success() {
            return Err(FrehmError::new(
                "FREHM_E_DECODE_FAILED",
                format!(
                    "Failed to decode audio range from {}: {}",
                    p.display(),
                    String::from_utf8_lossy(&out.stderr).trim()
                ),
            )
            .with_path(p.to_string_lossy()));
        }
        let frame_bytes = decode_ch * 2;
        let n_frames = out.stdout.len() / frame_bytes;
        let mut pcm = Vec::with_capacity(n_frames);
        let raw = &out.stdout;
        if decode_ch == 1 {
            for i in 0..n_frames {
                let s = i16::from_le_bytes([raw[i * 2], raw[i * 2 + 1]]) as f64 / 32768.0;
                pcm.push([s, s]);
            }
        } else {
            for i in 0..n_frames {
                let off = i * 4;
                let l = i16::from_le_bytes([raw[off], raw[off + 1]]) as f64 / 32768.0;
                let r = i16::from_le_bytes([raw[off + 2], raw[off + 3]]) as f64 / 32768.0;
                pcm.push([l, r]);
            }
        }
        Ok(pcm)
    }

    fn encode_audio_only(
        &self,
        audio_wav_path: &Path,
        output_path: &Path,
        sample_rate: u32,
        audio_channels: u16,
        audio_bitrate: &str,
        lossless: bool,
    ) -> FrehmResult<()> {
        let suf = output_path
            .extension()
            .and_then(|e| e.to_str())
            .map(|s| s.to_ascii_lowercase())
            .unwrap_or_default();
        let ch = if audio_channels == 1 { "1" } else { "2" };
        let mut cmd = Command::new(&self.ffmpeg_bin);
        cmd.args(["-y", "-nostdin", "-v", "error", "-xerror", "-i"])
            .arg(audio_wav_path)
            .args(["-map", "0:a:0", "-vn"]);
        if suf == "mkv" || suf == "wav" || lossless {
            cmd.args([
                "-c:a",
                "pcm_s16le",
                "-ar",
                &sample_rate.to_string(),
                "-ac",
                ch,
            ]);
        } else {
            cmd.args([
                "-c:a",
                "aac",
                "-b:a",
                audio_bitrate,
                "-ar",
                &sample_rate.to_string(),
                "-ac",
                ch,
            ]);
        }
        cmd.arg(output_path);
        let out = cmd.output().map_err(|e| {
            FrehmError::new(
                "FREHM_E_IO_TOOL_MISSING",
                format!("ffmpeg audio encode failed: {}", e),
            )
        })?;
        if !out.status.success() {
            return Err(FrehmError::new(
                "FREHM_E_ENCODE_FAILED",
                format!(
                    "Audio-only encode failed (rc={:?}): {}",
                    out.status.code(),
                    String::from_utf8_lossy(&out.stderr).trim()
                ),
            ));
        }
        Ok(())
    }

    fn encode_video_stream(
        &self,
        params: &EncodeVideoParams,
        frame_producer: FrameProducer<'_>,
    ) -> FrehmResult<usize> {
        let fps_str = format!("{}/{}", params.fps.num, params.fps.den);
        let gop = params
            .gop_size
            .unwrap_or_else(|| ((params.fps.to_f64() * 2.0).round() as i64).max(1));
        let timescale = compute_mp4_timescale(params.fps);
        let is_mkv = params
            .output_path
            .extension()
            .and_then(|e| e.to_str())
            .map(|s| s.eq_ignore_ascii_case("mkv"))
            .unwrap_or(false);
        let ch_str = if params.audio_channels == 1 { "1" } else { "2" };

        let mut cmd = Command::new(&self.ffmpeg_bin);
        cmd.args([
            "-y",
            "-nostdin",
            "-v",
            "error",
            "-xerror",
            "-f",
            "rawvideo",
            "-pix_fmt",
            params.in_pix_fmt.as_ffmpeg_str(),
            "-s",
            &format!("{}x{}", params.width, params.height),
            "-r",
            &fps_str,
            "-i",
            "pipe:0",
        ]);

        if let Some(ref wav) = params.audio_wav_path {
            cmd.arg("-i")
                .arg(wav)
                .args(["-map", "0:v:0", "-map", "1:a:0"]);
        } else {
            cmd.args(["-map", "0:v:0", "-an"]);
        }

        if params.lossless {
            if is_mkv {
                let out_pf = params.pixel_format.as_deref().unwrap_or("bgr0");
                cmd.args(["-c:v", "ffv1", "-level", "3", "-pix_fmt", out_pf]);
            } else {
                let out_pf = params.pixel_format.as_deref().unwrap_or("yuv444p");
                cmd.args([
                    "-c:v",
                    "libx264",
                    "-preset",
                    "ultrafast",
                    "-qp",
                    "0",
                    "-pix_fmt",
                    out_pf,
                ]);
            }
        } else {
            let out_pf = params.pixel_format.as_deref().unwrap_or("yuv420p");
            cmd.args([
                "-c:v",
                &params.codec,
                "-preset",
                &params.preset,
                "-crf",
                &params.crf.to_string(),
                "-g",
                &gop.to_string(),
                "-keyint_min",
                &gop.to_string(),
                "-sc_threshold",
                "0",
                "-bf",
                &params.bframes.to_string(),
                "-pix_fmt",
                out_pf,
                "-color_primaries",
                "bt709",
                "-color_trc",
                "bt709",
                "-colorspace",
                "bt709",
                "-color_range",
                "tv",
            ]);
            if params.codec == "libx264" {
                cmd.args([
                    "-x264-params",
                    "sar=1/1:colorprim=bt709:transfer=bt709:colormatrix=bt709:fullrange=off",
                ]);
            }
        }

        cmd.args(["-r", &fps_str, "-fps_mode", "cfr"]);
        if !is_mkv {
            cmd.args(["-video_track_timescale", &timescale.to_string()]);
        }
        if params.audio_wav_path.is_some() {
            if is_mkv && params.lossless {
                cmd.args([
                    "-c:a",
                    "pcm_s16le",
                    "-ar",
                    &params.sample_rate.to_string(),
                    "-ac",
                    ch_str,
                ]);
            } else {
                cmd.args([
                    "-c:a",
                    "aac",
                    "-b:a",
                    &params.audio_bitrate,
                    "-ar",
                    &params.sample_rate.to_string(),
                    "-ac",
                    ch_str,
                ]);
            }
            cmd.arg("-shortest");
        }
        if !is_mkv {
            cmd.args(["-movflags", "+faststart"]);
        }
        cmd.arg(&params.output_path);

        cmd.stdin(Stdio::piped())
            .stdout(Stdio::null())
            .stderr(Stdio::piped());

        let mut child = cmd.spawn().map_err(|e| {
            FrehmError::new(
                "FREHM_E_IO_TOOL_MISSING",
                format!("Failed to spawn ffmpeg encoder: {}", e),
            )
        })?;
        let mut stdin = child
            .stdin
            .take()
            .ok_or_else(|| FrehmError::new("FREHM_E_ENCODE_FAILED", "Encoder stdin missing"))?;
        let mut stderr = child.stderr.take();

        // Bounded async writer queue (depth 3) overlaps frame generation/decode with encode
        let (tx, rx) = mpsc::sync_channel::<Vec<u8>>(3);
        let writer_handle = thread::spawn(move || -> FrehmResult<usize> {
            let mut count = 0usize;
            for frame in rx {
                stdin.write_all(&frame).map_err(|e| {
                    FrehmError::new(
                        "FREHM_E_ENCODE_FAILED",
                        format!("Encoder pipe write failed: {}", e),
                    )
                })?;
                count += 1;
            }
            let _ = stdin.flush();
            drop(stdin);
            Ok(count)
        });

        let prod_res = frame_producer(&mut |frame: Vec<u8>| {
            tx.send(frame).map_err(|_| {
                FrehmError::new(
                    "FREHM_E_ENCODE_FAILED",
                    "Encoder writer thread stopped early",
                )
            })
        });
        drop(tx);

        let writer_res = writer_handle.join().unwrap_or_else(|_| {
            Err(FrehmError::new(
                "FREHM_E_ENCODE_FAILED",
                "Encoder writer thread panicked",
            ))
        });

        let mut err_txt = String::new();
        if let Some(ref mut se) = stderr {
            let _ = se.read_to_string(&mut err_txt);
        }
        let status = child.wait().map_err(|e| {
            FrehmError::new(
                "FREHM_E_ENCODE_FAILED",
                format!("Failed waiting for encoder: {}", e),
            )
        })?;

        prod_res?;
        let frames_written = writer_res?;

        if !status.success() {
            return Err(FrehmError::new(
                "FREHM_E_ENCODE_FAILED",
                format!(
                    "ffmpeg encode failed (rc={:?}): {}",
                    status.code(),
                    err_txt.trim()
                ),
            ));
        }
        Ok(frames_written)
    }

    fn encode_vfr_lossless_mkv(
        &self,
        output_path: &Path,
        width: u32,
        height: u32,
        pts_ticks_ms: &[i64],
        dur_ticks_ms: &[i64],
        pixel_format: Option<&str>,
        frame_producer: FrameProducer<'_>,
    ) -> FrehmResult<usize> {
        let parent = output_path.parent().unwrap_or_else(|| Path::new("."));
        let tmp_raw_mkv = parent.join(format!(
            ".vfr_ffv1_{}_{}.mkv",
            current_pid(),
            unique_nonce()
        ));
        let use_gray = pixel_format == Some("gray");
        let enc_params = EncodeVideoParams {
            output_path: tmp_raw_mkv.clone(),
            width,
            height,
            fps: Rat::new(30, 1),
            in_pix_fmt: if use_gray {
                RawPixFmt::Gray
            } else {
                RawPixFmt::Rgb24
            },
            codec: "ffv1".into(),
            preset: "medium".into(),
            crf: 0,
            lossless: true,
            pixel_format: pixel_format.map(|s| s.to_string()),
            bframes: 0,
            gop_size: None,
            audio_wav_path: None,
            audio_bitrate: "192k".into(),
            sample_rate: 48000,
            audio_channels: 2,
            in_color_is_bt709_tv: false,
            isolate_encoder_process: false,
            is_chunk_encode: false,
        };
        let res = (|| -> FrehmResult<usize> {
            let cnt = self.encode_video_stream(&enc_params, frame_producer)?;
            mux_vfr_mkv_from_encoded(
                &tmp_raw_mkv,
                output_path,
                pts_ticks_ms,
                dur_ticks_ms,
                1_000_000,
            )?;
            Ok(cnt)
        })();
        let _ = fs::remove_file(&tmp_raw_mkv);
        res
    }

    fn concat_video_chunks(
        &self,
        chunk_paths: &[PathBuf],
        output_path: &Path,
        fps: Rat,
        audio_wav_path: Option<&Path>,
        audio_bitrate: &str,
        sample_rate: u32,
        audio_channels: u16,
        lossless: bool,
    ) -> FrehmResult<()> {
        if chunk_paths.is_empty() {
            return Err(FrehmError::new(
                "FREHM_E_INVALID_RANGE",
                "No video chunks to concatenate",
            ));
        }
        let is_mkv = output_path
            .extension()
            .and_then(|e| e.to_str())
            .map(|s| s.eq_ignore_ascii_case("mkv"))
            .unwrap_or(false);
        let timescale = compute_mp4_timescale(fps);
        let ch_str = if audio_channels == 1 { "1" } else { "2" };
        let parent = output_path.parent().unwrap_or_else(|| Path::new("."));
        let list_file = parent.join(format!(".concat_{}_{}.txt", current_pid(), unique_nonce()));

        let mut lines = String::new();
        for cp in chunk_paths {
            let resolved = canonicalize_existing_or_lexical(cp);
            let esc = resolved.to_string_lossy().replace('\'', "'\\''");
            lines.push_str(&format!("file '{}'\n", esc));
        }
        fs::write(&list_file, lines.as_bytes()).map_err(|e| {
            FrehmError::new(
                "FREHM_E_INTERNAL",
                format!("Failed writing concat list: {}", e),
            )
        })?;

        let mut cmd = Command::new(&self.ffmpeg_bin);
        cmd.args([
            "-y", "-nostdin", "-v", "error", "-xerror", "-f", "concat", "-safe", "0", "-i",
        ])
        .arg(&list_file);

        if let Some(wav) = audio_wav_path {
            cmd.arg("-i")
                .arg(wav)
                .args(["-map", "0:v:0", "-map", "1:a:0"]);
        } else {
            cmd.args(["-map", "0:v:0", "-an"]);
        }

        cmd.args(["-c:v", "copy"]);
        if !is_mkv {
            cmd.args(["-video_track_timescale", &timescale.to_string()]);
            if !lossless {
                cmd.args([
                    "-color_primaries",
                    "bt709",
                    "-color_trc",
                    "bt709",
                    "-colorspace",
                    "bt709",
                    "-color_range",
                    "tv",
                ]);
            }
        }
        if audio_wav_path.is_some() {
            if is_mkv && lossless {
                cmd.args([
                    "-c:a",
                    "pcm_s16le",
                    "-ar",
                    &sample_rate.to_string(),
                    "-ac",
                    ch_str,
                ]);
            } else {
                cmd.args([
                    "-c:a",
                    "aac",
                    "-b:a",
                    audio_bitrate,
                    "-ar",
                    &sample_rate.to_string(),
                    "-ac",
                    ch_str,
                ]);
            }
            cmd.arg("-shortest");
        }
        if !is_mkv {
            cmd.args(["-movflags", "+faststart"]);
        }
        cmd.arg(output_path);

        let out = cmd.output();
        let _ = fs::remove_file(&list_file);
        let out = out.map_err(|e| {
            FrehmError::new(
                "FREHM_E_IO_TOOL_MISSING",
                format!("ffmpeg concat failed: {}", e),
            )
        })?;
        if !out.status.success() {
            return Err(FrehmError::new(
                "FREHM_E_ENCODE_FAILED",
                format!(
                    "Chunk concat failed (rc={:?}): {}",
                    out.status.code(),
                    String::from_utf8_lossy(&out.stderr).trim()
                ),
            ));
        }
        Ok(())
    }
}

//! Direct in-process Media I/O backend via minimal C ABI bridge (`libav_shim.c`).
//! ALL VFR detection, packet PTS sorting, end-PTS estimation, video seek/tolerance/fallback
//! state machines, mono->stereo duplication, and exact audio sample-range slicing are
//! implemented in pure Rust here; `libav_shim.c` only bridges FFmpeg C struct ABI layouts.
//! Zero libavfilter usage; zero video/audio editing or scaling in C.

use std::collections::HashMap;
use std::ffi::{CStr, CString};
use std::fs;
use std::os::raw::{c_char, c_int, c_void};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::mpsc;
use std::sync::{Mutex, OnceLock};
use std::thread;
use std::time::UNIX_EPOCH;

use crate::error::{FrehmError, FrehmResult};
use crate::media_io::{
    AvFrameProducer, EncodeVideoParams, FFmpegMediaIO, FrameProducer, MediaIO, MediaProbe,
    OwnedAvFrame, RawPixFmt, VideoFrameReader, Yuv420pPlaneView,
};
use crate::mkv_vfr::mux_vfr_mkv_from_encoded;
use crate::path_safety::canonicalize_existing_or_lexical;
use crate::png_io::{probe_png_dimensions, read_png_rgba};
use crate::timebase::Rat;
use crate::wav_io::{probe_wav_header, read_wav_pcm_i16_interleaved, read_wav_range_stereo_f64};

#[repr(C)]
struct FrehmAvRawProbe {
    ok: c_int,
    has_video: c_int,
    has_audio: c_int,
    width: c_int,
    height: c_int,
    r_fps_num: i64,
    r_fps_den: i64,
    avg_fps_num: i64,
    avg_fps_den: i64,
    nb_frames: i64,
    meta_nb_frames: i64,
    fmt_duration_s: f64,
    video_duration_s: f64,
    audio_duration_s: f64,
    audio_sample_rate: c_int,
    audio_channels: c_int,
    v_tb_num: i64,
    v_tb_den: i64,
    format_start_time_s: f64,
    video_start_time_s: f64,
    audio_start_time_s: f64,
    pkt_pts: *mut i64,
    pkt_durs: *mut i64,
    pkt_len: usize,
    video_codec: [c_char; 64],
    audio_codec: [c_char; 64],
    pix_fmt: [c_char; 64],
    color_primaries: [c_char; 64],
    color_transfer: [c_char; 64],
    color_space: [c_char; 64],
    err_msg: [c_char; 256],
}

#[repr(C)]
#[derive(Default)]
struct FrehmAvVideoMeta {
    width: c_int,
    height: c_int,
    tb_num: i64,
    tb_den: i64,
    start_pts: i64,
    frame_bytes: usize,
}

#[repr(C)]
struct FrehmAvYuv420pView {
    y_ptr: *const u8,
    u_ptr: *const u8,
    v_ptr: *const u8,
    y_stride: c_int,
    u_stride: c_int,
    v_stride: c_int,
    width: c_int,
    height: c_int,
    color_matrix: c_int,
    full_range: c_int,
}

#[repr(C)]
struct FrehmAvEncConfig {
    output_path: *const c_char,
    width: c_int,
    height: c_int,
    fps_num: c_int,
    fps_den: c_int,
    in_pix_fmt_code: c_int,
    out_pix_fmt_code: c_int,
    codec_kind: c_int,
    preset: *const c_char,
    crf: c_int,
    lossless: c_int,
    gop: c_int,
    bframes: c_int,
    timescale: c_int,
    is_mkv: c_int,
    is_chunk_encode: c_int,
    has_audio: c_int,
    audio_codec_kind: c_int,
    audio_sample_rate: c_int,
    audio_channels: c_int,
    audio_bitrate_bps: i64,
}

extern "C" {
    fn frehm_av_probe_raw(
        path: *const c_char,
        scan_packets: c_int,
        out: *mut FrehmAvRawProbe,
    ) -> c_int;
    fn frehm_av_probe_free(p: *mut FrehmAvRawProbe);
    fn frehm_av_video_open(
        path: *const c_char,
        pix_fmt_code: c_int,
        meta_out: *mut FrehmAvVideoMeta,
    ) -> *mut c_void;
    fn frehm_av_video_seek(handle: *mut c_void, seek_ts: i64) -> c_int;
    fn frehm_av_video_decode_next(
        handle: *mut c_void,
        has_pts_out: *mut c_int,
        pts_out: *mut i64,
    ) -> c_int;
    fn frehm_av_video_convert_current(handle: *mut c_void, out_len: *mut usize) -> *const u8;
    fn frehm_av_video_last_buf(handle: *mut c_void, out_len: *mut usize) -> *const u8;
    fn frehm_av_video_current_yuv420p(handle: *mut c_void, out: *mut FrehmAvYuv420pView) -> c_int;
    fn frehm_av_video_convert_current_yuv420p_bt709(
        handle: *mut c_void,
        dst_buf: *mut u8,
        dst_len: usize,
    ) -> c_int;
    fn frehm_av_video_convert_bt709_avframe(handle: *mut c_void) -> *mut c_void;
    fn frehm_av_frame_free_raw(frame_ptr: *mut c_void);
    fn frehm_av_video_close(handle: *mut c_void);
    fn frehm_av_audio_decode_window(
        path: *const c_char,
        seek_preroll_sec: f64,
        do_seek: c_int,
        target_sr: c_int,
        max_raw_frames: i64,
        out_pcm_i16: *mut *mut i16,
        out_frames: *mut usize,
        out_channels: *mut c_int,
        out_stream_start_s: *mut f64,
        out_first_pts_s: *mut f64,
    ) -> c_int;
    fn frehm_av_free_i16(ptr: *mut i16);
    fn frehm_av_enc_open(
        cfg: *const FrehmAvEncConfig,
        err_buf: *mut c_char,
        err_buf_len: usize,
    ) -> *mut c_void;
    fn frehm_av_enc_write_video_frame(
        handle: *mut c_void,
        raw_data: *const u8,
        raw_len: usize,
    ) -> c_int;
    fn frehm_av_enc_write_avframe(handle: *mut c_void, frame_ptr: *mut c_void) -> c_int;
    fn frehm_av_enc_write_audio_i16(
        handle: *mut c_void,
        pcm_i16: *const i16,
        num_frames: usize,
    ) -> c_int;
    fn frehm_av_enc_finish_and_close(handle: *mut c_void, commit: c_int) -> c_int;
    fn frehm_av_encode_audio_only(
        output_path: *const c_char,
        pcm_i16: *const i16,
        num_frames: usize,
        sample_rate: c_int,
        channels: c_int,
        audio_codec_kind: c_int,
        bitrate_bps: i64,
        is_mkv: c_int,
        err_buf: *mut c_char,
        err_buf_len: usize,
    ) -> c_int;
    fn frehm_av_concat_chunks(
        chunk_paths: *const *const c_char,
        num_chunks: usize,
        output_path: *const c_char,
        fps_num: c_int,
        fps_den: c_int,
        mp4_timescale: c_int,
        audio_pcm: *const i16,
        audio_num_frames: usize,
        sample_rate: c_int,
        channels: c_int,
        audio_codec_kind: c_int,
        audio_bitrate_bps: i64,
        is_mkv: c_int,
        lossless: c_int,
        err_buf: *mut c_char,
        err_buf_len: usize,
    ) -> c_int;
    fn frehm_av_sws_open(
        width: c_int,
        height: c_int,
        in_pix_fmt_code: c_int,
        out_pix_fmt_code: c_int,
        src_cs_bt709: c_int,
        src_range_full: c_int,
        dst_cs_bt709: c_int,
        dst_range_full: c_int,
    ) -> *mut c_void;
    fn frehm_av_sws_convert(
        handle: *mut c_void,
        src_buf: *const u8,
        src_len: usize,
        dst_buf: *mut u8,
        dst_len: usize,
    ) -> c_int;
    fn frehm_av_sws_close(handle: *mut c_void);
}

static VFR_TMP_NONCE: AtomicU64 = AtomicU64::new(1);

fn parse_bitrate_bps(s: &str) -> i64 {
    let t = s.trim().to_ascii_lowercase();
    if let Some(num) = t.strip_suffix('k') {
        if let Ok(v) = num.trim().parse::<f64>() {
            return (v * 1000.0).round() as i64;
        }
    } else if let Some(num) = t.strip_suffix('m') {
        if let Ok(v) = num.trim().parse::<f64>() {
            return (v * 1_000_000.0).round() as i64;
        }
    } else if let Ok(v) = t.parse::<i64>() {
        return v;
    }
    192_000
}

fn compute_mp4_timescale_local(fps: Rat) -> i32 {
    let n = fps.num.max(1);
    let d = fps.den.max(1);
    let mut ts = n * 1000;
    if d == 1001 && n % 1000 == 0 {
        ts = n;
    } else if ts < 10_000 {
        ts *= 1000;
    }
    ts.clamp(1000, 1_000_000) as i32
}

fn out_pix_fmt_code(name: &str) -> Option<c_int> {
    match name {
        "rgb24" => Some(0),
        "yuv420p" => Some(1),
        "bgr0" => Some(2),
        "gray" => Some(3),
        "yuv444p" => Some(4),
        _ => None,
    }
}

struct SendEncPtr(*mut c_void);
unsafe impl Send for SendEncPtr {}

fn c_buf_to_string(buf: &[c_char]) -> String {
    unsafe { CStr::from_ptr(buf.as_ptr()) }
        .to_string_lossy()
        .into_owned()
}

fn pix_fmt_to_code(pf: RawPixFmt) -> c_int {
    match pf {
        RawPixFmt::Rgb24 => 0,
        RawPixFmt::Yuv420p => 1,
        RawPixFmt::Bgr0 => 2,
        RawPixFmt::Gray => 3,
    }
}

type ProbeCacheKey = (String, u64, u128, bool);

fn libav_probe_cache() -> &'static Mutex<HashMap<ProbeCacheKey, MediaProbe>> {
    static CACHE: OnceLock<Mutex<HashMap<ProbeCacheKey, MediaProbe>>> = OnceLock::new();
    CACHE.get_or_init(|| Mutex::new(HashMap::new()))
}

fn frame_buf_pool() -> &'static Mutex<Vec<Vec<u8>>> {
    static POOL: OnceLock<Mutex<Vec<Vec<u8>>>> = OnceLock::new();
    POOL.get_or_init(|| Mutex::new(Vec::new()))
}

/// Acquire a reusable frame buffer of exact length `len` from the bounded pool to avoid
/// per-frame large `mmap`/`munmap` page-fault overhead during streaming encodes.
pub fn acquire_frame_buf(len: usize, zero_fill: bool) -> Vec<u8> {
    if let Ok(mut pool) = frame_buf_pool().lock() {
        if let Some(pos) = pool.iter().position(|b| b.len() == len) {
            let mut buf = pool.swap_remove(pos);
            if zero_fill {
                buf.fill(0);
            }
            return buf;
        }
    }
    vec![0u8; len]
}

/// Return a frame buffer to the bounded pool (capped at 2 for SD, 8 for HD+).
pub fn release_frame_buf(buf: Vec<u8>) {
    if buf.len() < 65_536 {
        return;
    }
    let cap = if buf.len() < 1_000_000 { 2 } else { 8 };
    if let Ok(mut pool) = frame_buf_pool().lock() {
        if pool.len() < cap {
            pool.push(buf);
        }
    }
}

/// Release all pooled frame buffers (called after each encode to keep idle RSS minimal).
pub fn clear_frame_buf_pool() {
    if let Ok(mut pool) = frame_buf_pool().lock() {
        pool.clear();
    }
}

/// Pure-Rust stateful video reader managing CFR/VFR seek targets, tolerance checks,
/// overshoot detection, and safety-first sequential fallback over the minimal C decoder ABI.
pub struct LibavVideoReader {
    handle: *mut c_void,
    width: u32,
    height: u32,
    pix_fmt: RawPixFmt,
    is_vfr: bool,
    fps_d: f64,
    tb_d: f64,
    start_pts: i64,
    current_index: i64,
    converted_index: i64,
    eof: bool,
    vfr_pts: Vec<i64>,
    path_str: String,
    pub fast_seeks: usize,
    pub seq_fallbacks: usize,
}

unsafe impl Send for LibavVideoReader {}

impl LibavVideoReader {
    fn reset_to_start(&mut self) {
        let _ = unsafe { frehm_av_video_seek(self.handle, self.start_pts) };
        self.current_index = -1;
        self.converted_index = -1;
        self.eof = false;
    }

    fn try_fast_seek(&mut self, target_idx: i64) -> bool {
        if target_idx < 12 || self.tb_d <= 0.0 || self.fps_d <= 0.0 {
            return false;
        }
        let target_pts = if self.is_vfr {
            match self.vfr_pts.get(target_idx as usize) {
                Some(&p) => p,
                None => return false,
            }
        } else {
            let rel_sec = (target_idx as f64) / self.fps_d;
            self.start_pts + (rel_sec / self.tb_d).round() as i64
        };
        let half_frame_ticks = ((0.5 / self.fps_d) / self.tb_d).round() as i64;
        let seek_ts = (target_pts - half_frame_ticks).max(self.start_pts);
        if unsafe { frehm_av_video_seek(self.handle, seek_ts) } < 0 {
            return false;
        }
        self.eof = false;
        self.converted_index = -1;
        self.fast_seeks += 1;
        let tol_ticks = (((0.45 / self.fps_d) / self.tb_d).round() as i64).max(1);
        let mut got_any = false;
        loop {
            let mut has_pts: c_int = 0;
            let mut fpts: i64 = 0;
            let drc = unsafe { frehm_av_video_decode_next(self.handle, &mut has_pts, &mut fpts) };
            if drc <= 0 || has_pts == 0 {
                return false;
            }
            if !got_any && fpts > target_pts + tol_ticks {
                // Overshot keyframe -> fall back to sequential decode from frame 0
                return false;
            }
            got_any = true;
            if fpts >= target_pts - tol_ticks {
                self.current_index = target_idx;
                return true;
            }
        }
    }

    /// Position decoder's current AVFrame at `frame_index` (or last available frame on EOF)
    /// without running pixel format conversion yet.
    fn decode_to_frame(&mut self, frame_index: usize) -> FrehmResult<()> {
        if self.handle.is_null() {
            return Err(FrehmError::new(
                "FREHM_E_DECODE_FAILED",
                "Libav video reader closed",
            ));
        }
        let target_idx = frame_index as i64;
        if target_idx == self.current_index && self.current_index >= 0 {
            return Ok(());
        }

        let need_seek = (target_idx < self.current_index)
            || (self.current_index < 0 && target_idx >= 12)
            || (target_idx - self.current_index >= 24);
        if need_seek {
            if self.try_fast_seek(target_idx) {
                return Ok(());
            }
            if target_idx >= 12 {
                self.seq_fallbacks += 1;
            }
            self.reset_to_start();
        }

        while self.current_index < target_idx {
            if self.eof {
                break;
            }
            let mut has_pts: c_int = 0;
            let mut fpts: i64 = 0;
            let drc = unsafe { frehm_av_video_decode_next(self.handle, &mut has_pts, &mut fpts) };
            if drc < 0 {
                return Err(FrehmError::new(
                    "FREHM_E_DECODE_FAILED",
                    format!(
                        "Libav decode error at frame {} on {}",
                        frame_index, self.path_str
                    ),
                )
                .with_path(self.path_str.clone()));
            }
            if drc == 0 {
                self.eof = true;
                break;
            }
            self.current_index += 1;
            self.converted_index = -1;
        }

        if self.current_index >= 0 {
            Ok(())
        } else {
            Err(FrehmError::new(
                "FREHM_E_DECODE_FAILED",
                format!(
                    "Libav decode failed at frame {} on {}",
                    frame_index, self.path_str
                ),
            )
            .with_path(self.path_str.clone()))
        }
    }
}

impl VideoFrameReader for LibavVideoReader {
    fn width(&self) -> u32 {
        self.width
    }
    fn height(&self) -> u32 {
        self.height
    }
    fn pix_fmt(&self) -> RawPixFmt {
        self.pix_fmt
    }
    fn get_frame(&mut self, frame_index: usize) -> FrehmResult<&[u8]> {
        self.decode_to_frame(frame_index)?;
        let mut out_len: usize = 0;
        let ptr = if self.converted_index == self.current_index {
            unsafe { frehm_av_video_last_buf(self.handle, &mut out_len) }
        } else {
            let p = unsafe { frehm_av_video_convert_current(self.handle, &mut out_len) };
            if !p.is_null() && out_len > 0 {
                self.converted_index = self.current_index;
            }
            p
        };
        if ptr.is_null() || out_len == 0 {
            return Err(FrehmError::new(
                "FREHM_E_DECODE_FAILED",
                format!(
                    "Libav pixel convert failed at frame {} on {}",
                    frame_index, self.path_str
                ),
            )
            .with_path(self.path_str.clone()));
        }
        Ok(unsafe { std::slice::from_raw_parts(ptr, out_len) })
    }

    fn get_frame_yuv420p(
        &mut self,
        frame_index: usize,
    ) -> FrehmResult<Option<Yuv420pPlaneView<'_>>> {
        self.decode_to_frame(frame_index)?;
        let mut raw = FrehmAvYuv420pView {
            y_ptr: std::ptr::null(),
            u_ptr: std::ptr::null(),
            v_ptr: std::ptr::null(),
            y_stride: 0,
            u_stride: 0,
            v_stride: 0,
            width: 0,
            height: 0,
            color_matrix: 0,
            full_range: 0,
        };
        let ok = unsafe { frehm_av_video_current_yuv420p(self.handle, &mut raw) };
        if ok != 1 || raw.y_ptr.is_null() || raw.u_ptr.is_null() || raw.v_ptr.is_null() {
            return Ok(None);
        }
        let w = raw.width as usize;
        let h = raw.height as usize;
        let ys = raw.y_stride as usize;
        let us = raw.u_stride as usize;
        let vs = raw.v_stride as usize;
        let ch = h / 2;
        Ok(Some(Yuv420pPlaneView {
            y: unsafe { std::slice::from_raw_parts(raw.y_ptr, ys * h) },
            u: unsafe { std::slice::from_raw_parts(raw.u_ptr, us * ch) },
            v: unsafe { std::slice::from_raw_parts(raw.v_ptr, vs * ch) },
            y_stride: ys,
            u_stride: us,
            v_stride: vs,
            width: w as u32,
            height: h as u32,
            color_matrix: raw.color_matrix,
            full_range: raw.full_range != 0,
        }))
    }

    fn convert_frame_yuv420p_bt709(
        &mut self,
        frame_index: usize,
        dst: &mut [u8],
    ) -> FrehmResult<bool> {
        self.decode_to_frame(frame_index)?;
        let rc = unsafe {
            frehm_av_video_convert_current_yuv420p_bt709(self.handle, dst.as_mut_ptr(), dst.len())
        };
        if rc < 0 {
            return Err(FrehmError::new(
                "FREHM_E_DECODE_FAILED",
                format!(
                    "Libav direct BT.709 YUV420p conversion failed at frame {} on {}",
                    frame_index, self.path_str
                ),
            )
            .with_path(self.path_str.clone()));
        }
        Ok(rc == 1)
    }

    fn convert_frame_bt709_avframe(
        &mut self,
        frame_index: usize,
    ) -> FrehmResult<Option<OwnedAvFrame>> {
        self.decode_to_frame(frame_index)?;
        let ptr = unsafe { frehm_av_video_convert_bt709_avframe(self.handle) };
        if ptr.is_null() {
            return Ok(None);
        }
        Ok(Some(unsafe {
            OwnedAvFrame::from_raw(ptr, frehm_av_frame_free_raw)
        }))
    }

    fn close(&mut self) {
        if !self.handle.is_null() {
            unsafe { frehm_av_video_close(self.handle) };
            self.handle = std::ptr::null_mut();
        }
    }
}

impl Drop for LibavVideoReader {
    fn drop(&mut self) {
        self.close();
    }
}

#[derive(Debug, Clone, Default)]
pub struct LibavMediaIO {
    pub encoder: FFmpegMediaIO,
}

impl LibavMediaIO {
    pub fn new() -> Self {
        Self {
            encoder: FFmpegMediaIO::new(),
        }
    }
}

impl MediaIO for LibavMediaIO {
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
            FrehmError::new("FREHM_E_MEDIA_MISSING", format!("stat failed: {}", e))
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
        if let Ok(g) = libav_probe_cache().lock() {
            if let Some(c) = g.get(&key) {
                return Ok(c.clone());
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
            if let Ok(mut g) = libav_probe_cache().lock() {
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
            if let Ok(mut g) = libav_probe_cache().lock() {
                g.insert(key, pr.clone());
            }
            return Ok(pr);
        }

        let c_path = CString::new(p.to_string_lossy().as_bytes()).map_err(|_| {
            FrehmError::new("FREHM_E_SCHEMA_INVALID", "Path contains interior NUL byte")
        })?;

        // Pass 1: Header-only probe (fast); if Rust VFR/frame-count heuristics need packet PTS, run Pass 2.
        let mut raw: FrehmAvRawProbe = unsafe { std::mem::zeroed() };
        let rc = unsafe {
            frehm_av_probe_raw(
                c_path.as_ptr(),
                if collect_vfr_pts { 1 } else { 0 },
                &mut raw,
            )
        };
        if rc != 0 || raw.ok == 0 {
            let msg = c_buf_to_string(&raw.err_msg);
            unsafe { frehm_av_probe_free(&mut raw) };
            return Err(FrehmError::new(
                "FREHM_E_DECODE_FAILED",
                format!("libav probe failed on {}: {}", p.display(), msg),
            )
            .with_path(p.to_string_lossy()));
        }

        // Pure-Rust VFR detection, FPS resolution, and frame-count heuristics
        let avg_missing = raw.avg_fps_num <= 0 || raw.avg_fps_den <= 0;
        let (eff_fps_num, eff_fps_den) = if !avg_missing {
            (raw.avg_fps_num, raw.avg_fps_den)
        } else if raw.r_fps_num > 0 && raw.r_fps_den > 0 {
            (raw.r_fps_num, raw.r_fps_den)
        } else {
            (30, 1)
        };
        let fps_d = (eff_fps_num as f64) / (eff_fps_den.max(1) as f64);
        let mut fc = if raw.nb_frames > 0 {
            raw.nb_frames
        } else {
            raw.meta_nb_frames
        };
        let v_dur = if raw.video_duration_s > 0.0 {
            raw.video_duration_s
        } else {
            raw.fmt_duration_s
        };

        let mut is_vfr = false;
        if raw.has_video != 0 && !avg_missing && raw.r_fps_num > 0 && raw.r_fps_den > 0 {
            let rf = (raw.r_fps_num as f64) / (raw.r_fps_den as f64);
            let af = (raw.avg_fps_num as f64) / (raw.avg_fps_den as f64);
            if af > 1e-6 && (rf - af).abs() / af > 0.02 {
                is_vfr = true;
            }
        }
        let dur_mismatch = raw.has_video != 0
            && fc > 0
            && v_dur > 0.0
            && fps_d > 0.0
            && (((fc as f64) / v_dur) - fps_d).abs() / fps_d > 0.02;

        if raw.has_video != 0
            && raw.pkt_len == 0
            && !collect_vfr_pts
            && (is_vfr || avg_missing || dur_mismatch || fc == 0)
        {
            unsafe { frehm_av_probe_free(&mut raw) };
            raw = unsafe { std::mem::zeroed() };
            let rc2 = unsafe { frehm_av_probe_raw(c_path.as_ptr(), 1, &mut raw) };
            if rc2 != 0 || raw.ok == 0 {
                let msg = c_buf_to_string(&raw.err_msg);
                unsafe { frehm_av_probe_free(&mut raw) };
                return Err(FrehmError::new(
                    "FREHM_E_DECODE_FAILED",
                    format!("libav packet scan failed on {}: {}", p.display(), msg),
                )
                .with_path(p.to_string_lossy()));
            }
        }

        let mut pkt_pts = if !raw.pkt_pts.is_null() && raw.pkt_len > 0 {
            unsafe { std::slice::from_raw_parts(raw.pkt_pts, raw.pkt_len) }.to_vec()
        } else {
            Vec::new()
        };
        let pkt_durs = if !raw.pkt_durs.is_null() && raw.pkt_len > 0 {
            unsafe { std::slice::from_raw_parts(raw.pkt_durs, raw.pkt_len) }.to_vec()
        } else {
            Vec::new()
        };

        let tb_num = if raw.v_tb_num > 0 { raw.v_tb_num } else { 1 };
        let tb_den = if raw.v_tb_den > 0 { raw.v_tb_den } else { 1000 };
        let tb_d = (tb_num as f64) / (tb_den as f64);

        let mut vfr_pts_out = Vec::new();
        let mut vfr_durs_out = Vec::new();
        let mut vfr_end_pts_ticks: Option<i64> = None;

        if !pkt_pts.is_empty() {
            // Pure-Rust monotonic PTS sort (handles B-frame packet reordering)
            if pkt_pts.windows(2).any(|w| w[1] < w[0]) {
                pkt_pts.sort_unstable();
            }
            fc = pkt_pts.len() as i64;
            if pkt_pts.len() >= 3 {
                let mut min_d = pkt_pts[1] - pkt_pts[0];
                let mut max_d = min_d;
                for w in pkt_pts.windows(2) {
                    let d = w[1] - w[0];
                    min_d = min_d.min(d);
                    max_d = max_d.max(d);
                }
                if max_d - min_d > 1 {
                    is_vfr = true;
                }
            }
            if is_vfr || collect_vfr_pts {
                let last_pts = *pkt_pts.last().unwrap();
                let mut last_dur = pkt_durs.last().copied().unwrap_or(0);
                if last_dur <= 0 && v_dur > 0.0 && tb_d > 0.0 {
                    let est_end = ((raw.video_start_time_s + v_dur) / tb_d).round() as i64;
                    if est_end > last_pts {
                        last_dur = est_end - last_pts;
                    }
                }
                if last_dur <= 0 && pkt_pts.len() >= 2 {
                    last_dur = (pkt_pts[pkt_pts.len() - 1] - pkt_pts[pkt_pts.len() - 2]).max(1);
                }
                if last_dur <= 0 && fps_d > 0.0 && tb_d > 0.0 {
                    last_dur = ((1.0 / fps_d) / tb_d).round().max(1.0) as i64;
                }
                vfr_end_pts_ticks = Some(last_pts + last_dur);
                vfr_pts_out = pkt_pts;
                vfr_durs_out = pkt_durs;
            }
        }

        if raw.has_video != 0 && fc <= 0 && v_dur > 0.0 && fps_d > 0.0 {
            fc = (v_dur * fps_d).round().max(1.0) as i64;
        }
        let final_fc = if raw.has_video != 0 {
            fc.max(1) as usize
        } else {
            0
        };
        let duration_s = if raw.has_video != 0 {
            v_dur
        } else if raw.audio_duration_s > 0.0 {
            raw.audio_duration_s
        } else {
            raw.fmt_duration_s
        };

        let vcodec = c_buf_to_string(&raw.video_codec);
        let acodec = c_buf_to_string(&raw.audio_codec);
        let pix_fmt = c_buf_to_string(&raw.pix_fmt);
        let color_primaries = c_buf_to_string(&raw.color_primaries);
        let color_transfer = c_buf_to_string(&raw.color_transfer);
        let color_space = c_buf_to_string(&raw.color_space);
        let is_still = raw.has_video != 0
            && raw.has_audio == 0
            && final_fc <= 1
            && matches!(vcodec.as_str(), "png" | "mjpeg" | "webp" | "bmp" | "tiff");

        let pr = MediaProbe {
            path: p.to_string_lossy().to_string(),
            kind: if raw.has_video == 0 {
                "audio".into()
            } else if is_still {
                "image".into()
            } else {
                "video".into()
            },
            width: raw.width.max(0) as u32,
            height: raw.height.max(0) as u32,
            fps_num: if raw.has_video != 0 { eff_fps_num } else { 0 },
            fps_den: if raw.has_video != 0 {
                eff_fps_den.max(1)
            } else {
                1
            },
            frame_count: final_fc,
            duration_s,
            has_video: raw.has_video != 0,
            has_audio: raw.has_audio != 0,
            audio_sample_rate: raw.audio_sample_rate.max(0) as u32,
            audio_channels: raw.audio_channels.max(0) as u16,
            is_vfr,
            vfr_pts_ticks: vfr_pts_out,
            vfr_frame_durations: vfr_durs_out,
            vfr_end_pts_ticks,
            vfr_time_base_num: tb_num,
            vfr_time_base_den: tb_den,
            format_start_time_s: raw.format_start_time_s,
            video_start_time_s: raw.video_start_time_s,
            audio_start_time_s: raw.audio_start_time_s,
            video_codec: vcodec,
            audio_codec: acodec,
            pix_fmt,
            color_primaries,
            color_transfer,
            color_space,
            size_bytes,
        };
        unsafe { frehm_av_probe_free(&mut raw) };

        if let Ok(mut g) = libav_probe_cache().lock() {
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
        let c_path = CString::new(p.to_string_lossy().as_bytes()).map_err(|_| {
            FrehmError::new("FREHM_E_SCHEMA_INVALID", "Path contains interior NUL byte")
        })?;
        let mut meta = FrehmAvVideoMeta::default();
        let handle =
            unsafe { frehm_av_video_open(c_path.as_ptr(), pix_fmt_to_code(pix_fmt), &mut meta) };
        if handle.is_null() {
            return Err(FrehmError::new(
                "FREHM_E_DECODE_FAILED",
                format!("Failed opening libav video reader for {}", p.display()),
            )
            .with_path(p.to_string_lossy()));
        }
        let tb_d = if meta.tb_num > 0 && meta.tb_den > 0 {
            (meta.tb_num as f64) / (meta.tb_den as f64)
        } else {
            0.0
        };
        let fps_d = if probe.fps_num > 0 && probe.fps_den > 0 {
            (probe.fps_num as f64) / (probe.fps_den as f64)
        } else {
            30.0
        };
        Ok(Box::new(LibavVideoReader {
            handle,
            width: probe.width,
            height: probe.height,
            pix_fmt,
            is_vfr: probe.is_vfr,
            fps_d,
            tb_d,
            start_pts: meta.start_pts,
            current_index: -1,
            converted_index: -1,
            eof: false,
            vfr_pts: probe.vfr_pts_ticks.clone(),
            path_str: p.to_string_lossy().to_string(),
            fast_seeks: 0,
            seq_fallbacks: 0,
        }))
    }

    fn read_image_rgba(&self, path: &Path) -> FrehmResult<(u32, u32, Vec<u8>)> {
        let p = canonicalize_existing_or_lexical(path);
        let ext = p
            .extension()
            .and_then(|e| e.to_str())
            .map(|s| s.to_ascii_lowercase())
            .unwrap_or_default();
        if ext == "png" {
            return read_png_rgba(&p);
        }
        self.encoder.read_image_rgba(&p)
    }

    fn read_audio_pcm_range(
        &self,
        path: &Path,
        start_sec: f64,
        duration_sec: Option<f64>,
        target_sr: u32,
        _probe: Option<&MediaProbe>,
    ) -> FrehmResult<Vec<[f64; 2]>> {
        let p = canonicalize_existing_or_lexical(path);
        let ext = p
            .extension()
            .and_then(|e| e.to_str())
            .map(|s| s.to_ascii_lowercase())
            .unwrap_or_default();
        if ext == "wav" {
            return read_wav_range_stereo_f64(&p, start_sec, duration_sec, Some(target_sr))
                .map(|(v, _)| v);
        }
        let c_path = CString::new(p.to_string_lossy().as_bytes()).map_err(|_| {
            FrehmError::new("FREHM_E_SCHEMA_INVALID", "Path contains interior NUL byte")
        })?;
        let req_start = start_sec.max(0.0);
        let max_out_opt = duration_sec.map(|d| (d.max(0.0) * (target_sr as f64)).round() as usize);
        if max_out_opt == Some(0) {
            return Ok(Vec::new());
        }
        // Pure-Rust seek preroll & exact raw-window bound calculation
        let do_seek = req_start >= 3.0;
        let preroll_s = if do_seek {
            (req_start - 1.5).max(0.0)
        } else {
            0.0
        };
        let max_raw_frames: i64 = match max_out_opt {
            Some(m) => {
                let extra_s = if do_seek { 2.5 } else { req_start + 0.5 };
                (m as i64) + ((extra_s * (target_sr as f64)).ceil() as i64)
            }
            None => -1,
        };

        let mut ptr: *mut i16 = std::ptr::null_mut();
        let mut n_frames: usize = 0;
        let mut ch: c_int = 2;
        let mut stream_start_s: f64 = 0.0;
        let mut first_pts_s: f64 = 0.0;
        let rc = unsafe {
            frehm_av_audio_decode_window(
                c_path.as_ptr(),
                preroll_s,
                if do_seek { 1 } else { 0 },
                target_sr as c_int,
                max_raw_frames,
                &mut ptr,
                &mut n_frames,
                &mut ch,
                &mut stream_start_s,
                &mut first_pts_s,
            )
        };
        if rc != 0 {
            if !ptr.is_null() {
                unsafe { frehm_av_free_i16(ptr) };
            }
            return Err(FrehmError::new(
                "FREHM_E_DECODE_FAILED",
                format!("libav audio decode failed for {}", p.display()),
            )
            .with_path(p.to_string_lossy()));
        }
        if ptr.is_null() || n_frames == 0 {
            if !ptr.is_null() {
                unsafe { frehm_av_free_i16(ptr) };
            }
            return Ok(Vec::new());
        }

        // Pure-Rust exact start-sample skip, mono->stereo unity duplication, and duration slicing
        let abs_start_s = stream_start_s + req_start;
        let skip = if abs_start_s > first_pts_s {
            ((abs_start_s - first_pts_s) * (target_sr as f64)).round() as usize
        } else {
            0
        };
        let ch_u = ch.max(1) as usize;
        let raw_slice = unsafe { std::slice::from_raw_parts(ptr, n_frames * ch_u) };
        let avail = n_frames.saturating_sub(skip);
        let take = match max_out_opt {
            Some(m) => avail.min(m),
            None => avail,
        };
        let mut out = Vec::with_capacity(take);
        if ch_u == 1 {
            for &s in raw_slice.iter().skip(skip).take(take) {
                let v = (s as f64) / 32768.0;
                out.push([v, v]);
            }
        } else {
            for pair in raw_slice.chunks_exact(2).skip(skip).take(take) {
                out.push([(pair[0] as f64) / 32768.0, (pair[1] as f64) / 32768.0]);
            }
        }
        unsafe { frehm_av_free_i16(ptr) };
        Ok(out)
    }

    fn encode_video_stream(
        &self,
        params: &EncodeVideoParams,
        frame_producer: FrameProducer<'_>,
    ) -> FrehmResult<usize> {
        let disable_inproc = std::env::var("FREHM_DISABLE_LIBAV_ENCODE")
            .map(|v| v == "1" || v.eq_ignore_ascii_case("true"))
            .unwrap_or(false);
        let is_mkv = params
            .output_path
            .extension()
            .and_then(|e| e.to_str())
            .map(|s| s.eq_ignore_ascii_case("mkv"))
            .unwrap_or(false);
        let is_mp4 = params
            .output_path
            .extension()
            .and_then(|e| e.to_str())
            .map(|s| s.eq_ignore_ascii_case("mp4") || s.eq_ignore_ascii_case("mov"))
            .unwrap_or(false);

        let (codec_kind, default_pf): (c_int, &str) = if params.lossless {
            if is_mkv {
                (1, "bgr0")
            } else {
                (0, "yuv444p")
            }
        } else if params.codec == "libx264" {
            (0, "yuv420p")
        } else {
            (-1, "")
        };

        let out_pf_str = params.pixel_format.as_deref().unwrap_or(default_pf);
        let out_pf_code = out_pix_fmt_code(out_pf_str);
        if disable_inproc
            || params.isolate_encoder_process
            || codec_kind < 0
            || (!is_mkv && !is_mp4)
            || out_pf_code.is_none()
        {
            return self.encoder.encode_video_stream(params, frame_producer);
        }

        // Load optional audio WAV directly in Rust (0 subprocesses)
        let audio_pcm: Option<(Vec<i16>, u32, u16)> = if let Some(ref wav) = params.audio_wav_path {
            Some(read_wav_pcm_i16_interleaved(wav)?)
        } else {
            None
        };
        let has_audio = audio_pcm.is_some();
        let audio_codec_kind: c_int = if is_mkv && params.lossless { 1 } else { 0 };
        let (a_sr, a_ch) = if let Some((_, sr, ch)) = audio_pcm {
            (sr as c_int, ch as c_int)
        } else {
            (params.sample_rate as c_int, params.audio_channels as c_int)
        };

        let c_out =
            CString::new(params.output_path.to_string_lossy().as_bytes()).map_err(|_| {
                FrehmError::new("FREHM_E_SCHEMA_INVALID", "Output path contains NUL byte")
            })?;
        let c_preset = CString::new(params.preset.as_bytes())
            .map_err(|_| FrehmError::new("FREHM_E_SCHEMA_INVALID", "Preset contains NUL byte"))?;
        let gop = params
            .gop_size
            .unwrap_or_else(|| ((params.fps.to_f64() * 2.0).round() as i64).max(1))
            as c_int;
        let timescale = compute_mp4_timescale_local(params.fps);

        let need_bt709_sws = !is_mkv
            && !params.lossless
            && out_pf_str == "yuv420p"
            && (params.width % 2 == 0)
            && (params.height % 2 == 0)
            && (params.in_pix_fmt == RawPixFmt::Rgb24
                || (params.in_pix_fmt == RawPixFmt::Yuv420p && !params.in_color_is_bt709_tv));
        let eff_in_pix_fmt_code = if need_bt709_sws {
            1
        } else {
            pix_fmt_to_code(params.in_pix_fmt)
        };

        let out_pf_code_val = out_pf_code.unwrap();
        let audio_bitrate_bps = parse_bitrate_bps(&params.audio_bitrate);
        let width_c = params.width as c_int;
        let height_c = params.height as c_int;
        let fps_num_c = params.fps.num as c_int;
        let fps_den_c = params.fps.den as c_int;
        let crf_c = params.crf as c_int;
        let lossless_c = if params.lossless { 1 } else { 0 };
        let bframes_c = params.bframes as c_int;
        let is_mkv_c = if is_mkv { 1 } else { 0 };
        let is_chunk_c = if params.is_chunk_encode { 1 } else { 0 };
        let has_audio_c = if has_audio { 1 } else { 0 };

        let fps_f = params.fps.to_f64();
        let enc_w = params.width as usize;
        let enc_h = params.height as usize;
        let yuv_len = enc_w * enc_h * 3 / 2;
        let src_pf_code = pix_fmt_to_code(params.in_pix_fmt);
        let src_range_full: c_int = if params.in_pix_fmt == RawPixFmt::Rgb24 {
            1
        } else {
            0
        };

        // For 720p+ BT.709 SWS_BICUBIC conversions, run 3 parallel frame workers (each owning
        // a single-threaded SwsContext matching FFmpeg CLI `auto_scale_0` 0-LSB) with
        // lock-free round-robin ordering. Sub-720p uses 1 inline SwsContext to avoid extra RSS.
        let use_parallel_sws = need_bt709_sws && (enc_w as u64) * (enc_h as u64) >= 1280 * 720;
        let n_sws_workers: usize = if use_parallel_sws { 3 } else { 0 };

        let mut sws_in_txs: Vec<mpsc::SyncSender<Vec<u8>>> = Vec::with_capacity(n_sws_workers);
        let mut sws_out_rxs: Vec<mpsc::Receiver<FrehmResult<Vec<u8>>>> =
            Vec::with_capacity(n_sws_workers);
        let mut sws_handles: Vec<thread::JoinHandle<()>> = Vec::with_capacity(n_sws_workers);

        if use_parallel_sws {
            for _ in 0..n_sws_workers {
                let (w_in_tx, w_in_rx) = mpsc::sync_channel::<Vec<u8>>(2);
                let (w_out_tx, w_out_rx) = mpsc::sync_channel::<FrehmResult<Vec<u8>>>(2);
                let h = thread::spawn(move || {
                    let sws = unsafe {
                        frehm_av_sws_open(
                            enc_w as c_int,
                            enc_h as c_int,
                            src_pf_code,
                            1,
                            0,
                            src_range_full,
                            1,
                            0,
                        )
                    };
                    for frame in w_in_rx {
                        if sws.is_null() {
                            release_frame_buf(frame);
                            let _ = w_out_tx.send(Err(FrehmError::new(
                                "FREHM_E_ENCODE_FAILED",
                                "Failed to open parallel libswscale context",
                            )));
                            break;
                        }
                        let mut yuv = acquire_frame_buf(yuv_len, false);
                        let crc = unsafe {
                            frehm_av_sws_convert(
                                sws,
                                frame.as_ptr(),
                                frame.len(),
                                yuv.as_mut_ptr(),
                                yuv.len(),
                            )
                        };
                        release_frame_buf(frame);
                        if crc < 0 {
                            release_frame_buf(yuv);
                            let _ = w_out_tx.send(Err(FrehmError::new(
                                "FREHM_E_ENCODE_FAILED",
                                "Parallel libswscale frame conversion failed",
                            )));
                            break;
                        }
                        if w_out_tx.send(Ok(yuv)).is_err() {
                            break;
                        }
                    }
                    if !sws.is_null() {
                        unsafe { frehm_av_sws_close(sws) };
                    }
                });
                sws_in_txs.push(w_in_tx);
                sws_out_rxs.push(w_out_rx);
                sws_handles.push(h);
            }
        }

        // Direct channel used when parallel SWS workers are not active.
        // Keep SD chunk-encode queue minimal (depth 1) to minimize simultaneous frame RSS (e.g. B08),
        // while keeping non-chunk encodes (e.g. B03_AV 300f) and HD+ at depth 6 to prevent stalls.
        let direct_depth = if params.is_chunk_encode && (enc_w as u64) * (enc_h as u64) < 1280 * 720
        {
            1
        } else {
            6
        };
        let (direct_tx, direct_rx) = if use_parallel_sws {
            (None, None)
        } else {
            let (tx, rx) = mpsc::sync_channel::<Vec<u8>>(direct_depth);
            (Some(tx), Some(rx))
        };

        // Open libx264/ffv1 encoder inside the encoder thread so codec initialization & mux
        // header write overlap with decoder open and initial frame decode on the main thread.
        let enc_handle = thread::spawn(move || -> FrehmResult<usize> {
            let cfg = FrehmAvEncConfig {
                output_path: c_out.as_ptr(),
                width: width_c,
                height: height_c,
                fps_num: fps_num_c,
                fps_den: fps_den_c,
                in_pix_fmt_code: eff_in_pix_fmt_code,
                out_pix_fmt_code: out_pf_code_val,
                codec_kind,
                preset: c_preset.as_ptr(),
                crf: crf_c,
                lossless: lossless_c,
                gop,
                bframes: bframes_c,
                timescale,
                is_mkv: is_mkv_c,
                is_chunk_encode: is_chunk_c,
                has_audio: has_audio_c,
                audio_codec_kind,
                audio_sample_rate: a_sr,
                audio_channels: a_ch,
                audio_bitrate_bps,
            };
            let mut err_buf = [0 as c_char; 256];
            let enc_ptr = unsafe { frehm_av_enc_open(&cfg, err_buf.as_mut_ptr(), err_buf.len()) };
            if enc_ptr.is_null() {
                let msg = c_buf_to_string(&err_buf);
                return Err(FrehmError::new(
                    "FREHM_E_ENCODE_FAILED",
                    format!("In-process libav encoder open failed: {}", msg),
                ));
            }
            let enc_h_ptr = SendEncPtr(enc_ptr);
            let inline_sws = if need_bt709_sws && !use_parallel_sws {
                unsafe {
                    frehm_av_sws_open(
                        enc_w as c_int,
                        enc_h as c_int,
                        src_pf_code,
                        1,
                        0,
                        src_range_full,
                        1,
                        0,
                    )
                }
            } else {
                std::ptr::null_mut()
            };
            let mut inline_yuv: Vec<u8> = if !inline_sws.is_null() {
                vec![0u8; yuv_len]
            } else {
                Vec::new()
            };
            let mut count = 0usize;
            let mut audio_written_frames = 0usize;

            let interleave_audio = |count_val: usize,
                                    audio_written_ref: &mut usize|
             -> FrehmResult<()> {
                if let Some((ref pcm, sr, ch)) = audio_pcm {
                    if fps_f > 0.0 {
                        let ch_u = (ch.max(1)) as usize;
                        let total_a_frames = pcm.len() / ch_u;
                        let target_a = ((((count_val as f64) / fps_f) * (sr as f64)).floor()
                            as usize)
                            .min(total_a_frames);
                        let avail = target_a.saturating_sub(*audio_written_ref);
                        if avail >= 4096 {
                            let chunk = avail & !1023usize;
                            if chunk > 0 {
                                let arc = unsafe {
                                    frehm_av_enc_write_audio_i16(
                                        enc_h_ptr.0,
                                        pcm.as_ptr().add((*audio_written_ref) * ch_u),
                                        chunk,
                                    )
                                };
                                if arc < 0 {
                                    return Err(FrehmError::new(
                                        "FREHM_E_ENCODE_FAILED",
                                        format!("In-process libav audio encode failed rc={}", arc),
                                    ));
                                }
                                *audio_written_ref += chunk;
                            }
                        }
                    }
                }
                Ok(())
            };

            let mut loop_err: Option<FrehmError> = None;
            if use_parallel_sws {
                let mut rr_idx = 0usize;
                loop {
                    match sws_out_rxs[rr_idx % n_sws_workers].recv() {
                        Ok(Ok(yuv_frame)) => {
                            let rc = unsafe {
                                frehm_av_enc_write_video_frame(
                                    enc_h_ptr.0,
                                    yuv_frame.as_ptr(),
                                    yuv_frame.len(),
                                )
                            };
                            release_frame_buf(yuv_frame);
                            if rc < 0 {
                                loop_err = Some(FrehmError::new(
                                    "FREHM_E_ENCODE_FAILED",
                                    format!("In-process libav video encode failed rc={}", rc),
                                ));
                                break;
                            }
                            count += 1;
                            if let Err(e) = interleave_audio(count, &mut audio_written_frames) {
                                loop_err = Some(e);
                                break;
                            }
                            rr_idx += 1;
                        }
                        Ok(Err(e)) => {
                            loop_err = Some(e);
                            break;
                        }
                        Err(_) => break,
                    }
                }
            } else if let Some(rx) = direct_rx {
                for frame in rx {
                    let (data_ptr, data_len) = if need_bt709_sws {
                        if inline_sws.is_null() {
                            release_frame_buf(frame);
                            loop_err = Some(FrehmError::new(
                                "FREHM_E_ENCODE_FAILED",
                                "Inline libswscale context unavailable",
                            ));
                            break;
                        }
                        let crc = unsafe {
                            frehm_av_sws_convert(
                                inline_sws,
                                frame.as_ptr(),
                                frame.len(),
                                inline_yuv.as_mut_ptr(),
                                inline_yuv.len(),
                            )
                        };
                        if crc < 0 {
                            release_frame_buf(frame);
                            loop_err = Some(FrehmError::new(
                                "FREHM_E_ENCODE_FAILED",
                                "Inline libswscale conversion failed",
                            ));
                            break;
                        }
                        (inline_yuv.as_ptr(), inline_yuv.len())
                    } else {
                        (frame.as_ptr(), frame.len())
                    };
                    let rc =
                        unsafe { frehm_av_enc_write_video_frame(enc_h_ptr.0, data_ptr, data_len) };
                    release_frame_buf(frame);
                    if rc < 0 {
                        loop_err = Some(FrehmError::new(
                            "FREHM_E_ENCODE_FAILED",
                            format!("In-process libav video encode failed rc={}", rc),
                        ));
                        break;
                    }
                    count += 1;
                    if let Err(e) = interleave_audio(count, &mut audio_written_frames) {
                        loop_err = Some(e);
                        break;
                    }
                }
            }

            if !inline_sws.is_null() {
                unsafe { frehm_av_sws_close(inline_sws) };
            }
            if let Some(e) = loop_err {
                unsafe { frehm_av_enc_finish_and_close(enc_h_ptr.0, 0) };
                return Err(e);
            }
            if let Some((pcm, sr, ch)) = audio_pcm {
                let ch_u = (ch.max(1)) as usize;
                let total_a_frames = pcm.len() / ch_u;
                let max_shortest = if count > 0 && fps_f > 0.0 {
                    (((count as f64) / fps_f) * (sr as f64)).round() as usize
                } else {
                    total_a_frames
                };
                let write_frames = total_a_frames.min(max_shortest);
                if write_frames > audio_written_frames {
                    let rem = write_frames - audio_written_frames;
                    let arc = unsafe {
                        frehm_av_enc_write_audio_i16(
                            enc_h_ptr.0,
                            pcm.as_ptr().add(audio_written_frames * ch_u),
                            rem,
                        )
                    };
                    if arc < 0 {
                        unsafe { frehm_av_enc_finish_and_close(enc_h_ptr.0, 0) };
                        return Err(FrehmError::new(
                            "FREHM_E_ENCODE_FAILED",
                            format!("In-process libav audio encode failed rc={}", arc),
                        ));
                    }
                }
            }
            let frc = unsafe { frehm_av_enc_finish_and_close(enc_h_ptr.0, 1) };
            if frc < 0 {
                return Err(FrehmError::new(
                    "FREHM_E_ENCODE_FAILED",
                    format!("In-process libav mux finish failed rc={}", frc),
                ));
            }
            Ok(count)
        });

        let mut sent_idx = 0usize;
        let prod_res = frame_producer(&mut |frame: Vec<u8>| {
            if use_parallel_sws {
                let w = sent_idx % n_sws_workers;
                sent_idx += 1;
                sws_in_txs[w].send(frame).map_err(|_| {
                    FrehmError::new(
                        "FREHM_E_ENCODE_FAILED",
                        "Parallel libswscale worker stopped early",
                    )
                })
            } else {
                direct_tx.as_ref().unwrap().send(frame).map_err(|_| {
                    FrehmError::new(
                        "FREHM_E_ENCODE_FAILED",
                        "In-process libav encoder thread stopped early",
                    )
                })
            }
        });
        drop(sws_in_txs);
        drop(direct_tx);

        let enc_res = enc_handle.join().unwrap_or_else(|_| {
            Err(FrehmError::new(
                "FREHM_E_ENCODE_FAILED",
                "In-process libav encoder thread panicked",
            ))
        });
        for h in sws_handles {
            let _ = h.join();
        }
        clear_frame_buf_pool();

        prod_res?;
        enc_res
    }

    fn encode_video_avframe_stream(
        &self,
        params: &EncodeVideoParams,
        frame_producer: AvFrameProducer<'_>,
    ) -> FrehmResult<Option<usize>> {
        let disable_inproc = std::env::var("FREHM_DISABLE_LIBAV_ENCODE")
            .map(|v| v == "1" || v.eq_ignore_ascii_case("true"))
            .unwrap_or(false);
        let is_mp4 = params
            .output_path
            .extension()
            .and_then(|e| e.to_str())
            .map(|s| s.eq_ignore_ascii_case("mp4") || s.eq_ignore_ascii_case("mov"))
            .unwrap_or(false);
        let out_pf_str = params.pixel_format.as_deref().unwrap_or("yuv420p");
        if disable_inproc
            || params.isolate_encoder_process
            || params.lossless
            || !is_mp4
            || params.codec != "libx264"
            || out_pf_str != "yuv420p"
            || params.audio_wav_path.is_some()
        {
            return Ok(None);
        }

        let c_out =
            CString::new(params.output_path.to_string_lossy().as_bytes()).map_err(|_| {
                FrehmError::new("FREHM_E_SCHEMA_INVALID", "Output path contains NUL byte")
            })?;
        let c_preset = CString::new(params.preset.as_bytes())
            .map_err(|_| FrehmError::new("FREHM_E_SCHEMA_INVALID", "Preset contains NUL byte"))?;
        let gop = params
            .gop_size
            .unwrap_or_else(|| ((params.fps.to_f64() * 2.0).round() as i64).max(1))
            as c_int;
        let timescale = compute_mp4_timescale_local(params.fps);
        let width_c = params.width as c_int;
        let height_c = params.height as c_int;
        let fps_num_c = params.fps.num as c_int;
        let fps_den_c = params.fps.den as c_int;
        let crf_c = params.crf as c_int;
        let bframes_c = params.bframes as c_int;
        let is_chunk_c = if params.is_chunk_encode { 1 } else { 0 };
        let audio_bitrate_bps = parse_bitrate_bps(&params.audio_bitrate);

        let (tx, rx) = mpsc::sync_channel::<OwnedAvFrame>(6);
        let enc_handle = thread::spawn(move || -> FrehmResult<usize> {
            let cfg = FrehmAvEncConfig {
                output_path: c_out.as_ptr(),
                width: width_c,
                height: height_c,
                fps_num: fps_num_c,
                fps_den: fps_den_c,
                in_pix_fmt_code: 1,
                out_pix_fmt_code: 1,
                codec_kind: 0,
                preset: c_preset.as_ptr(),
                crf: crf_c,
                lossless: 0,
                gop,
                bframes: bframes_c,
                timescale,
                is_mkv: 0,
                is_chunk_encode: is_chunk_c,
                has_audio: 0,
                audio_codec_kind: 0,
                audio_sample_rate: 48000,
                audio_channels: 2,
                audio_bitrate_bps,
            };
            let mut err_buf = [0 as c_char; 256];
            let enc_ptr = unsafe { frehm_av_enc_open(&cfg, err_buf.as_mut_ptr(), err_buf.len()) };
            if enc_ptr.is_null() {
                let msg = c_buf_to_string(&err_buf);
                return Err(FrehmError::new(
                    "FREHM_E_ENCODE_FAILED",
                    format!("In-process libav encoder open failed: {}", msg),
                ));
            }
            let enc_h_ptr = SendEncPtr(enc_ptr);
            let mut count = 0usize;
            for frame in rx {
                let rc = unsafe { frehm_av_enc_write_avframe(enc_h_ptr.0, frame.into_raw()) };
                if rc < 0 {
                    unsafe { frehm_av_enc_finish_and_close(enc_h_ptr.0, 0) };
                    return Err(FrehmError::new(
                        "FREHM_E_ENCODE_FAILED",
                        format!("In-process libav AVFrame video encode failed rc={}", rc),
                    ));
                }
                count += 1;
            }
            let frc = unsafe { frehm_av_enc_finish_and_close(enc_h_ptr.0, 1) };
            if frc < 0 {
                return Err(FrehmError::new(
                    "FREHM_E_ENCODE_FAILED",
                    format!("In-process libav mux finish failed rc={}", frc),
                ));
            }
            Ok(count)
        });

        let prod_res = frame_producer(&mut |frame: OwnedAvFrame| {
            tx.send(frame).map_err(|_| {
                FrehmError::new(
                    "FREHM_E_ENCODE_FAILED",
                    "In-process libav AVFrame encoder thread stopped early",
                )
            })
        });
        drop(tx);

        let enc_res = enc_handle.join().unwrap_or_else(|_| {
            Err(FrehmError::new(
                "FREHM_E_ENCODE_FAILED",
                "In-process libav AVFrame encoder thread panicked",
            ))
        });
        prod_res?;
        Ok(Some(enc_res?))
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
        let disable_inproc = std::env::var("FREHM_DISABLE_LIBAV_ENCODE")
            .map(|v| v == "1" || v.eq_ignore_ascii_case("true"))
            .unwrap_or(false);
        let suf = output_path
            .extension()
            .and_then(|e| e.to_str())
            .map(|s| s.to_ascii_lowercase())
            .unwrap_or_default();

        if !disable_inproc && suf == "wav" {
            if let Ok(hdr) = probe_wav_header(audio_wav_path) {
                if hdr.audio_format == 1
                    && hdr.bits_per_sample == 16
                    && hdr.sample_rate == sample_rate
                    && hdr.channels == audio_channels
                {
                    fs::copy(audio_wav_path, output_path).map_err(|e| {
                        FrehmError::new("FREHM_E_ENCODE_FAILED", format!("WAV copy failed: {}", e))
                    })?;
                    return Ok(());
                }
            }
        }

        if !disable_inproc && matches!(suf.as_str(), "mkv" | "mp4" | "m4a") {
            let (pcm, wav_sr, wav_ch) = read_wav_pcm_i16_interleaved(audio_wav_path)?;
            if wav_sr == sample_rate && wav_ch == audio_channels {
                let is_mkv = suf == "mkv";
                let audio_codec_kind: c_int = if is_mkv || lossless { 1 } else { 0 };
                let ch_u = wav_ch.max(1) as usize;
                let num_frames = pcm.len() / ch_u;
                let c_out =
                    CString::new(output_path.to_string_lossy().as_bytes()).map_err(|_| {
                        FrehmError::new("FREHM_E_SCHEMA_INVALID", "Output path contains NUL byte")
                    })?;
                let mut err_buf = [0 as c_char; 256];
                let rc = unsafe {
                    frehm_av_encode_audio_only(
                        c_out.as_ptr(),
                        pcm.as_ptr(),
                        num_frames,
                        sample_rate as c_int,
                        audio_channels as c_int,
                        audio_codec_kind,
                        parse_bitrate_bps(audio_bitrate),
                        if is_mkv { 1 } else { 0 },
                        err_buf.as_mut_ptr(),
                        err_buf.len(),
                    )
                };
                if rc == 0 {
                    return Ok(());
                }
                let msg = c_buf_to_string(&err_buf);
                return Err(FrehmError::new(
                    "FREHM_E_ENCODE_FAILED",
                    format!(
                        "In-process libav audio-only encode failed (rc={}): {}",
                        rc, msg
                    ),
                ));
            }
        }

        self.encoder.encode_audio_only(
            audio_wav_path,
            output_path,
            sample_rate,
            audio_channels,
            audio_bitrate,
            lossless,
        )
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
        let disable_inproc = std::env::var("FREHM_DISABLE_LIBAV_ENCODE")
            .ok()
            .map(|v| {
                matches!(
                    v.trim().to_ascii_lowercase().as_str(),
                    "1" | "true" | "yes" | "on"
                )
            })
            .unwrap_or(false);
        if disable_inproc {
            return self.encoder.encode_vfr_lossless_mkv(
                output_path,
                width,
                height,
                pts_ticks_ms,
                dur_ticks_ms,
                pixel_format,
                frame_producer,
            );
        }

        let parent = output_path.parent().unwrap_or_else(|| Path::new("."));
        let nonce = VFR_TMP_NONCE.fetch_add(1, Ordering::Relaxed);
        let tmp_raw_mkv = parent.join(format!(
            ".vfr_ffv1_inproc_{}_{}.mkv",
            std::process::id(),
            nonce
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

        let disable_inproc = std::env::var("FREHM_DISABLE_LIBAV_ENCODE")
            .ok()
            .map(|v| {
                matches!(
                    v.trim().to_ascii_lowercase().as_str(),
                    "1" | "true" | "yes" | "on"
                )
            })
            .unwrap_or(false);

        let is_mkv = output_path
            .extension()
            .and_then(|e| e.to_str())
            .map(|s| s.eq_ignore_ascii_case("mkv"))
            .unwrap_or(false);

        let mut can_inproc = !disable_inproc;
        let mut audio_pcm_buf: Vec<i16> = Vec::new();
        let mut audio_num_frames: usize = 0;

        if can_inproc {
            if let Some(wav_path) = audio_wav_path {
                match read_wav_pcm_i16_interleaved(wav_path) {
                    Ok((pcm, wav_sr, wav_ch))
                        if wav_sr == sample_rate && wav_ch == audio_channels =>
                    {
                        let ch_u = wav_ch.max(1) as usize;
                        audio_num_frames = pcm.len() / ch_u;
                        audio_pcm_buf = pcm;
                    }
                    _ => {
                        can_inproc = false;
                    }
                }
            }
        }

        if !can_inproc {
            return self.encoder.concat_video_chunks(
                chunk_paths,
                output_path,
                fps,
                audio_wav_path,
                audio_bitrate,
                sample_rate,
                audio_channels,
                lossless,
            );
        }

        let mut c_chunk_paths: Vec<CString> = Vec::with_capacity(chunk_paths.len());
        for cp in chunk_paths {
            let resolved = canonicalize_existing_or_lexical(cp);
            let cs = CString::new(resolved.to_string_lossy().as_bytes()).map_err(|_| {
                FrehmError::new("FREHM_E_SCHEMA_INVALID", "Chunk path contains NUL byte")
            })?;
            c_chunk_paths.push(cs);
        }
        let c_chunk_ptrs: Vec<*const c_char> = c_chunk_paths.iter().map(|s| s.as_ptr()).collect();

        let c_out = CString::new(output_path.to_string_lossy().as_bytes()).map_err(|_| {
            FrehmError::new("FREHM_E_SCHEMA_INVALID", "Output path contains NUL byte")
        })?;
        let audio_codec_kind: c_int = if is_mkv && lossless { 1 } else { 0 };
        let timescale = compute_mp4_timescale_local(fps);
        let audio_ptr = if audio_num_frames > 0 {
            audio_pcm_buf.as_ptr()
        } else {
            std::ptr::null()
        };
        let mut err_buf = [0 as c_char; 256];
        let rc = unsafe {
            frehm_av_concat_chunks(
                c_chunk_ptrs.as_ptr(),
                c_chunk_ptrs.len(),
                c_out.as_ptr(),
                fps.num as c_int,
                fps.den as c_int,
                timescale as c_int,
                audio_ptr,
                audio_num_frames,
                sample_rate as c_int,
                audio_channels as c_int,
                audio_codec_kind,
                parse_bitrate_bps(audio_bitrate),
                if is_mkv { 1 } else { 0 },
                if lossless { 1 } else { 0 },
                err_buf.as_mut_ptr(),
                err_buf.len(),
            )
        };
        if rc != 0 {
            let msg = c_buf_to_string(&err_buf);
            return Err(FrehmError::new(
                "FREHM_E_ENCODE_FAILED",
                format!("In-process libav chunk concat failed (rc={}): {}", rc, msg),
            ));
        }
        Ok(())
    }
}

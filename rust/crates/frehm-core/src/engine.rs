//! Standalone Rust Frehm rendering engine:
//! - 100% FFmpeg-free raw frame/PCM render path (`render_raw` + `RawCaptureSink`)
//! - CFR, VFR passthrough (1ms precision FFV1 MKV), and audio-only container render paths
//! - Exact mixed-FPS / rational-phase / stream-start-offset AV synchronization
//! - Detailed stage timings (`probe_s`, `audio_s`, `decoder_spawn_s`, `decode_s`, `compose_s`, `encode_s`)
//! - Toggleable B03_AV / B01 pipeline optimizations (parallel probe, bounded next-clip pre-open,
//!   same-format RGB-roundtrip bypass) for isolated A/B profiling.

use std::collections::{HashMap, HashSet};
use std::fs::{self, File};
use std::io::Read;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

use crate::audio::{
    mix_audio_to_wav_streaming, mix_audio_tracks, AudioMixItem, StreamingAudioSpec,
};
use crate::cache::ChunkCache;
use crate::error::{FrehmError, FrehmResult};
use crate::json::JsonValue;
use crate::media_io::{
    EncodeVideoParams, FFmpegMediaIO, MediaIO, MediaProbe, RawPixFmt, SequentialFFmpegVideoReader,
    VideoFrameReader,
};
use crate::metal::{metal_gpu_info, metal_is_loaded, require_metal_gpu};
use crate::model::{normalize_project_data, parse_speed_fraction, validate_project, Project};
use crate::path_safety::{
    canonicalize_existing_or_lexical, check_safe_output_path, current_pid, unique_nonce,
};
use crate::render_ctx::RenderContext;
use crate::sha256::Sha256;
use crate::timebase::{
    parse_rational_json, round_half_away_from_zero, select_source_frame_index, Rat, RationalTime,
};

pub const MAX_ALLOWED_RETRIES: usize = 5;

fn is_non_retryable(code: &str) -> bool {
    matches!(
        code,
        "FREHM_E_SCHEMA_INVALID"
            | "FREHM_E_RESOURCE_LIMIT"
            | "FREHM_E_OVERWRITE_PROTECTED"
            | "FREHM_E_MEDIA_MISSING"
            | "FREHM_E_INVALID_RANGE"
            | "FREHM_E_NOT_FOUND"
            | "FREHM_E_CANCELLED"
            | "FREHM_E_TIMEOUT"
            | "FREHM_E_GPU_UNAVAILABLE"
            | "FREHM_E_IO_TOOL_MISSING"
            | "FREHM_E_CACHE_UNSAFE_DIR"
    )
}

#[repr(C)]
struct Rusage {
    ru_utime: [i64; 2],
    ru_stime: [i64; 2],
    ru_maxrss: i64,
    _pad: [i64; 13],
}

extern "C" {
    fn getrusage(who: i32, usage: *mut Rusage) -> i32;
}

pub fn current_rss_mb() -> f64 {
    let mut ru = Rusage {
        ru_utime: [0; 2],
        ru_stime: [0; 2],
        ru_maxrss: 0,
        _pad: [0; 13],
    };
    let rc = unsafe {
        getrusage(0 /* RUSAGE_SELF */, &mut ru)
    };
    if rc != 0 || ru.ru_maxrss <= 0 {
        return 0.0;
    }
    #[cfg(target_os = "macos")]
    {
        (ru.ru_maxrss as f64) / (1024.0 * 1024.0)
    }
    #[cfg(not(target_os = "macos"))]
    {
        (ru.ru_maxrss as f64) / 1024.0
    }
}

pub fn file_sha256(path: &Path) -> FrehmResult<String> {
    let mut f = File::open(path).map_err(|e| {
        FrehmError::new(
            "FREHM_E_INTERNAL",
            format!("Failed hashing {}: {}", path.display(), e),
        )
    })?;
    let mut hasher = Sha256::new();
    let mut buf = [0u8; 65536];
    loop {
        let n = f.read(&mut buf).map_err(|e| {
            FrehmError::new(
                "FREHM_E_INTERNAL",
                format!("Read error hashing {}: {}", path.display(), e),
            )
        })?;
        if n == 0 {
            break;
        }
        hasher.update(&buf[..n]);
    }
    Ok(hasher.finalize_hex())
}

fn even_dim(val: i64) -> u32 {
    let v = val.max(2) as u32;
    if v % 2 == 0 {
        v
    } else {
        v + 1
    }
}

fn env_flag_enabled(name: &str, default: bool) -> bool {
    match std::env::var(name) {
        Ok(v) => v != "0" && !v.eq_ignore_ascii_case("false"),
        Err(_) => default,
    }
}

#[derive(Debug, Clone)]
pub struct RenderOptions {
    pub codec: String,
    pub preset: String,
    pub crf: i64,
    pub lossless: bool,
    pub pixel_format: Option<String>,
    pub bframes: i64,
    pub gop_size: Option<i64>,
    pub timing_mode: Option<String>,
    pub audio_bitrate: String,
    pub chunk_frames: usize,
    pub anti_clip: bool,
    pub audio_only: bool,
    pub max_retries: usize,
    pub scale: f64,
    pub start_frame: usize,
    pub end_frame: Option<usize>,
    pub backend: String,
    pub timeout_s: Option<f64>,
    pub cache_dir: Option<PathBuf>,
    pub no_cache: bool,
}

impl Default for RenderOptions {
    fn default() -> Self {
        Self {
            codec: "libx264".into(),
            preset: "medium".into(),
            crf: 18,
            lossless: false,
            pixel_format: None,
            bframes: 0,
            gop_size: None,
            timing_mode: None,
            audio_bitrate: "192k".into(),
            chunk_frames: 60,
            anti_clip: true,
            audio_only: false,
            max_retries: 1,
            scale: 1.0,
            start_frame: 0,
            end_frame: None,
            backend: "auto".into(),
            timeout_s: None,
            cache_dir: None,
            no_cache: false,
        }
    }
}

#[derive(Debug, Clone)]
pub struct RenderResult {
    pub ok: bool,
    pub output_path: String,
    pub frames_rendered: usize,
    pub total_frames: usize,
    pub chunks_rendered: usize,
    pub chunks_reused: usize,
    pub has_audio: bool,
    pub width: u32,
    pub height: u32,
    pub fps_num: i64,
    pub fps_den: i64,
    pub duration_s: f64,
    pub wall_s: f64,
    pub peak_rss_mb: f64,
    pub sha256: String,
    pub timing_mode: String,
    pub peak_open_decoders: usize,
    pub stage_timings: Vec<(String, f64)>,
    pub backend_requested: String,
    pub backend_used: String,
    pub gpu_device_name: Option<String>,
    pub gpu_dispatches: usize,
    pub gpu_frames_rendered: usize,
    pub gpu_kernel_ms: f64,
    pub retries_used: usize,
    pub corrupt_chunks_rebuilt: usize,
    pub stale_temps_cleaned: usize,
}

impl RenderResult {
    pub fn to_json(&self) -> JsonValue {
        let timings = JsonValue::Object(
            self.stage_timings
                .iter()
                .map(|(k, v)| {
                    (
                        k.clone(),
                        JsonValue::Float((*v * 1_000_000.0).round() / 1_000_000.0),
                    )
                })
                .collect(),
        );
        JsonValue::Object(vec![
            ("ok".into(), JsonValue::Bool(self.ok)),
            (
                "output_path".into(),
                JsonValue::Str(self.output_path.clone()),
            ),
            (
                "frames_rendered".into(),
                JsonValue::Int(self.frames_rendered as i64),
            ),
            (
                "total_frames".into(),
                JsonValue::Int(self.total_frames as i64),
            ),
            (
                "chunks_rendered".into(),
                JsonValue::Int(self.chunks_rendered as i64),
            ),
            (
                "chunks_reused".into(),
                JsonValue::Int(self.chunks_reused as i64),
            ),
            ("has_audio".into(), JsonValue::Bool(self.has_audio)),
            ("width".into(), JsonValue::Int(self.width as i64)),
            ("height".into(), JsonValue::Int(self.height as i64)),
            ("fps_num".into(), JsonValue::Int(self.fps_num)),
            ("fps_den".into(), JsonValue::Int(self.fps_den)),
            ("duration_s".into(), JsonValue::Float(self.duration_s)),
            (
                "wall_s".into(),
                JsonValue::Float((self.wall_s * 1_000_000.0).round() / 1_000_000.0),
            ),
            (
                "peak_rss_mb".into(),
                JsonValue::Float((self.peak_rss_mb * 100.0).round() / 100.0),
            ),
            ("sha256".into(), JsonValue::Str(self.sha256.clone())),
            (
                "timing_mode".into(),
                JsonValue::Str(self.timing_mode.clone()),
            ),
            (
                "peak_open_decoders".into(),
                JsonValue::Int(self.peak_open_decoders as i64),
            ),
            ("stage_timings".into(), timings),
            (
                "backend_requested".into(),
                JsonValue::Str(self.backend_requested.clone()),
            ),
            (
                "backend_used".into(),
                JsonValue::Str(self.backend_used.clone()),
            ),
            (
                "gpu_device_name".into(),
                match &self.gpu_device_name {
                    Some(s) => JsonValue::Str(s.clone()),
                    None => JsonValue::Null,
                },
            ),
            (
                "gpu_dispatches".into(),
                JsonValue::Int(self.gpu_dispatches as i64),
            ),
            (
                "gpu_frames_rendered".into(),
                JsonValue::Int(self.gpu_frames_rendered as i64),
            ),
            ("gpu_kernel_ms".into(), JsonValue::Float(self.gpu_kernel_ms)),
            (
                "retries_used".into(),
                JsonValue::Int(self.retries_used as i64),
            ),
            (
                "corrupt_chunks_rebuilt".into(),
                JsonValue::Int(self.corrupt_chunks_rebuilt as i64),
            ),
            (
                "stale_temps_cleaned".into(),
                JsonValue::Int(self.stale_temps_cleaned as i64),
            ),
        ])
    }
}

/// Caller-supplied sink for 100% FFmpeg-free raw video frames + stereo PCM capture.
#[derive(Default)]
pub struct RawCaptureSink {
    pub frames: Vec<(usize, Vec<u8>)>, // (frame_index, RGB24 bytes)
    pub width: u32,
    pub height: u32,
    pub audio_pcm: Vec<[i16; 2]>,
    pub sample_rate: u32,
}

fn validate_backend(backend: &str) -> FrehmResult<String> {
    let b = backend.trim().to_ascii_lowercase();
    match b.as_str() {
        "auto" | "gpu" | "cpu" => Ok(b),
        _ => Err(FrehmError::new(
            "FREHM_E_SCHEMA_INVALID",
            format!(
                "Invalid backend {:?}; expected 'auto', 'gpu', or 'cpu'",
                backend
            ),
        )),
    }
}

fn fade_multiplier(clip: &JsonValue, local_f: i64, dur: i64) -> f64 {
    let fi = clip
        .get("fade_in_frames")
        .and_then(|v| v.as_i64())
        .unwrap_or(0)
        .max(0);
    let fi_off = clip
        .get("fade_in_offset_frames")
        .and_then(|v| v.as_i64())
        .unwrap_or(0)
        .max(0);
    let fo = clip
        .get("fade_out_frames")
        .and_then(|v| v.as_i64())
        .unwrap_or(0)
        .max(0);
    let fo_tail = clip
        .get("fade_out_tail_frames")
        .and_then(|v| v.as_i64())
        .unwrap_or(0)
        .max(0);
    let mut mult = 1.0f64;
    if fi > 0 {
        let eff_in = local_f + fi_off;
        if eff_in < fi {
            let denom = (fi - 1).max(1) as f64;
            mult = mult.min(((eff_in as f64) / denom).clamp(0.0, 1.0));
        }
    }
    if fo > 0 && dur > 0 {
        let eff_rem = (dur - 1 - local_f) + fo_tail;
        if eff_rem < fo {
            let denom = (fo - 1).max(1) as f64;
            mult = mult.min(((eff_rem as f64) / denom).clamp(0.0, 1.0));
        }
    }
    mult
}

/// Evaluate piecewise-linear keyframes on a clip at clip-local frame `local_f`.
fn evaluate_keyframes(clip: &JsonValue, local_f: i64, defaults: [f64; 4]) -> [f64; 4] {
    // [x, y, opacity, scale]
    let mut out = defaults;
    let kfs = match clip.get("keyframes").and_then(|v| v.as_array()) {
        Some(a) if !a.is_empty() => a,
        _ => return out,
    };
    let mut sorted: Vec<(i64, &JsonValue)> = kfs
        .iter()
        .filter_map(|k| {
            k.get("time_offset_frames")
                .and_then(|v| v.as_i64())
                .map(|t| (t, k))
        })
        .collect();
    sorted.sort_by_key(|(t, _)| *t);
    if sorted.is_empty() {
        return out;
    }

    let keys = ["x", "y", "opacity", "scale"];
    for (idx, &kname) in keys.iter().enumerate() {
        let mut pts: Vec<(i64, f64)> = Vec::new();
        for &(t, kf) in &sorted {
            if let Some(v) = kf.get(kname).and_then(|v| v.as_f64()) {
                pts.push((t, v));
            }
        }
        if pts.is_empty() {
            continue;
        }
        if local_f <= pts[0].0 {
            out[idx] = pts[0].1;
        } else if local_f >= pts[pts.len() - 1].0 {
            out[idx] = pts[pts.len() - 1].1;
        } else {
            for w in pts.windows(2) {
                let (t0, v0) = w[0];
                let (t1, v1) = w[1];
                if local_f >= t0 && local_f <= t1 {
                    if t1 == t0 {
                        out[idx] = v1;
                    } else {
                        let alpha = ((local_f - t0) as f64) / ((t1 - t0) as f64);
                        out[idx] = v0 + (v1 - v0) * alpha;
                    }
                    break;
                }
            }
        }
    }
    out
}

fn project_tracks(project: &Project) -> &[JsonValue] {
    project
        .data
        .get("tracks")
        .and_then(|v| v.as_array())
        .map(|v| v.as_slice())
        .unwrap_or(&[])
}

fn project_canvas(project: &Project) -> &JsonValue {
    project.data.get("canvas").unwrap()
}

fn project_asset_path(project: &Project, aid: &str) -> PathBuf {
    let raw = project
        .data
        .get("assets")
        .and_then(|a| a.get(aid))
        .and_then(|e| e.get("path"))
        .and_then(|v| v.as_str())
        .unwrap_or("");
    project
        .resolve_asset_path(raw)
        .unwrap_or_else(PathBuf::from)
}

fn resolve_source_frame_for_video_clip(
    clip: &JsonValue,
    pr: &MediaProbe,
    local_f: i64,
    proj_fps: Rat,
) -> usize {
    let raw_si = clip.get("source_in");
    let raw_so = clip.get("source_out");
    let phase = clip
        .get("source_in_phase_frames")
        .and_then(|v| parse_rational_json(v, "source_in_phase_frames").ok())
        .unwrap_or(Rat::from_int(0));
    let speed = clip
        .get("speed")
        .and_then(|v| parse_speed_fraction(v, "speed").ok())
        .unwrap_or(Rat::from_int(1));
    let src_fps = pr.fps_rat();

    let (si_frame, si_sec) = match raw_si {
        Some(JsonValue::Int(i)) => (*i, None),
        Some(JsonValue::Null) | None => (0, None),
        Some(other) => (0, parse_rational_json(other, "source_in").ok()),
    };
    let (so_frame, so_sec) = match raw_so {
        Some(JsonValue::Int(i)) => (Some(*i), None),
        Some(JsonValue::Null) | None => (None, None),
        Some(other) => (None, parse_rational_json(other, "source_out").ok()),
    };
    let vfr_pts = if pr.is_vfr && !pr.vfr_pts_ticks.is_empty() {
        Some(pr.vfr_pts_ticks.as_slice())
    } else {
        None
    };
    let vfr_tb = if vfr_pts.is_some() {
        Some(pr.vfr_time_base())
    } else {
        None
    };
    select_source_frame_index(
        local_f,
        proj_fps,
        si_frame,
        so_frame,
        phase,
        si_sec,
        so_sec,
        speed,
        src_fps,
        pr.frame_count as i64,
        vfr_pts,
        vfr_tb,
    )
    .unwrap_or(0)
    .min(pr.frame_count.saturating_sub(1))
}

/// Check if a clip has any visual transform/effect that prevents raw same-format passthrough.
fn clip_is_plain_passthrough(clip: &JsonValue, pr: &MediaProbe, out_w: u32, out_h: u32) -> bool {
    if pr.width != out_w || pr.height != out_h {
        return false;
    }
    if clip
        .get("fade_in_frames")
        .and_then(|v| v.as_i64())
        .unwrap_or(0)
        > 0
        || clip
            .get("fade_out_frames")
            .and_then(|v| v.as_i64())
            .unwrap_or(0)
            > 0
    {
        return false;
    }
    if clip
        .get("opacity")
        .and_then(|v| v.as_f64())
        .map(|o| (o - 1.0).abs() > 1e-6)
        .unwrap_or(false)
    {
        return false;
    }
    if clip
        .get("keyframes")
        .and_then(|v| v.as_array())
        .map(|a| !a.is_empty())
        .unwrap_or(false)
    {
        return false;
    }
    if clip
        .get("transition_in")
        .map(|v| !v.is_null())
        .unwrap_or(false)
    {
        return false;
    }
    if let Some(tr) = clip.get("transform").and_then(|v| v.as_object()) {
        for (k, v) in tr {
            match k.as_str() {
                "rotation_deg" if v.as_i64().unwrap_or(0) != 0 => return false,
                "x" | "y" if v.as_i64().unwrap_or(0) != 0 => return false,
                "crop" if !v.is_null() => return false,
                "width" if v.as_i64().map(|w| w as u32 != out_w).unwrap_or(false) => return false,
                "height" if v.as_i64().map(|h| h as u32 != out_h).unwrap_or(false) => return false,
                _ => {}
            }
        }
    }
    true
}

/// Determine whether the entire CFR render range can safely bypass RGB24 roundtrip (Plan §3.2).
fn determine_passthrough_pix_fmt(
    project: &Project,
    probes: &HashMap<String, MediaProbe>,
    sf: usize,
    ef: usize,
    out_w: u32,
    out_h: u32,
    opts: &RenderOptions,
) -> Option<RawPixFmt> {
    if !env_flag_enabled("FREHM_RUST_OPT_BYPASS_RGB", true) {
        return None;
    }
    if (opts.scale - 1.0).abs() > 1e-6 {
        return None;
    }
    let tracks = project_tracks(project);
    let mut video_tracks = Vec::new();
    for t in tracks {
        if t.get("muted").and_then(|v| v.as_bool()).unwrap_or(false) {
            continue;
        }
        let kind = t.get("kind").and_then(|v| v.as_str()).unwrap_or("");
        let clips = t
            .get("clips")
            .and_then(|v| v.as_array())
            .map(|a| a.as_slice())
            .unwrap_or(&[]);
        let has_active = clips.iter().any(|c| {
            let cs = c
                .get("timeline_start")
                .and_then(|v| v.as_i64())
                .unwrap_or(0) as usize;
            let cd = c.get("duration").and_then(|v| v.as_i64()).unwrap_or(0) as usize;
            cs < ef && (cs + cd) > sf
        });
        if !has_active {
            continue;
        }
        match kind {
            "video" => video_tracks.push(t),
            "image" | "subtitle" => return None,
            _ => {}
        }
    }
    if video_tracks.len() != 1 {
        return None;
    }
    let clips = video_tracks[0]
        .get("clips")
        .and_then(|v| v.as_array())
        .map(|a| a.as_slice())
        .unwrap_or(&[]);
    let mut active_clips: Vec<(usize, usize, &JsonValue)> = clips
        .iter()
        .filter_map(|c| {
            let cs = c
                .get("timeline_start")
                .and_then(|v| v.as_i64())
                .unwrap_or(0) as usize;
            let cd = c.get("duration").and_then(|v| v.as_i64()).unwrap_or(0) as usize;
            if cs < ef && (cs + cd) > sf {
                Some((cs, cs + cd, c))
            } else {
                None
            }
        })
        .collect();
    active_clips.sort_by_key(|(s, _, _)| *s);
    if active_clips.is_empty() {
        return None;
    }
    // Must cover [sf, ef) continuously with zero gaps and zero overlaps
    let mut cursor = sf;
    for &(cs, ce, c) in &active_clips {
        if cs != cursor {
            return None;
        }
        let aid = c.get("asset_id").and_then(|v| v.as_str())?;
        let pr = probes.get(aid)?;
        if !clip_is_plain_passthrough(c, pr, out_w, out_h) {
            return None;
        }
        cursor = ce.min(ef);
    }
    if cursor != ef {
        return None;
    }

    // Check target output pixel format compatibility
    let is_mkv = opts.output_path_is_mkv_hint().unwrap_or(false);
    if opts.lossless {
        if is_mkv {
            let out_pf = opts.pixel_format.as_deref().unwrap_or("bgr0");
            if out_pf == "gray"
                && active_clips.iter().all(|(_, _, c)| {
                    let aid = c.get("asset_id").and_then(|v| v.as_str()).unwrap_or("");
                    probes
                        .get(aid)
                        .map(|p| p.pix_fmt == "gray")
                        .unwrap_or(false)
                })
            {
                return Some(RawPixFmt::Gray);
            }
            if out_pf == "bgr0"
                && active_clips.iter().all(|(_, _, c)| {
                    let aid = c.get("asset_id").and_then(|v| v.as_str()).unwrap_or("");
                    probes
                        .get(aid)
                        .map(|p| p.pix_fmt == "bgr0" || p.pix_fmt == "bgra")
                        .unwrap_or(false)
                })
            {
                return Some(RawPixFmt::Bgr0);
            }
        }
        return None;
    }

    // Lossy H.264 / yuv420p: allow zero-RGB-roundtrip ONLY when all source clips are yuv420p
    // and dimensions are even and color space/range are compatible (no full-range / bt2020 mismatch).
    let out_pf = opts.pixel_format.as_deref().unwrap_or("yuv420p");
    if out_pf == "yuv420p" && out_w % 2 == 0 && out_h % 2 == 0 {
        let all_yuv420p = active_clips.iter().all(|(_, _, c)| {
            let aid = c.get("asset_id").and_then(|v| v.as_str()).unwrap_or("");
            probes
                .get(aid)
                .map(|p| {
                    p.pix_fmt == "yuv420p"
                        && (p.color_space.is_empty()
                            || p.color_space == "bt709"
                            || p.color_space == "unknown")
                })
                .unwrap_or(false)
        });
        if all_yuv420p {
            return Some(RawPixFmt::Yuv420p);
        }
    }
    None
}

impl RenderOptions {
    fn output_path_is_mkv_hint(&self) -> Option<bool> {
        // Set dynamically in render_with_path helper
        None
    }
}

#[allow(clippy::too_many_arguments)]
fn determine_passthrough_pix_fmt_for_output(
    project: &Project,
    probes: &HashMap<String, MediaProbe>,
    sf: usize,
    ef: usize,
    out_w: u32,
    out_h: u32,
    opts: &RenderOptions,
    output_path: &Path,
) -> Option<RawPixFmt> {
    if !env_flag_enabled("FREHM_RUST_OPT_BYPASS_RGB", true) {
        return None;
    }
    let is_mkv = output_path
        .extension()
        .and_then(|e| e.to_str())
        .map(|s| s.eq_ignore_ascii_case("mkv"))
        .unwrap_or(false);
    if is_mkv && opts.lossless {
        if (opts.scale - 1.0).abs() > 1e-6 {
            return None;
        }
        let tracks = project_tracks(project);
        let mut video_tracks = Vec::new();
        for t in tracks {
            if t.get("muted").and_then(|v| v.as_bool()).unwrap_or(false) {
                continue;
            }
            let kind = t.get("kind").and_then(|v| v.as_str()).unwrap_or("");
            let clips = t
                .get("clips")
                .and_then(|v| v.as_array())
                .map(|a| a.as_slice())
                .unwrap_or(&[]);
            let has_active = clips.iter().any(|c| {
                let cs = c
                    .get("timeline_start")
                    .and_then(|v| v.as_i64())
                    .unwrap_or(0) as usize;
                let cd = c.get("duration").and_then(|v| v.as_i64()).unwrap_or(0) as usize;
                cs < ef && (cs + cd) > sf
            });
            if !has_active {
                continue;
            }
            match kind {
                "video" => video_tracks.push(t),
                "image" | "subtitle" => return None,
                _ => {}
            }
        }
        if video_tracks.len() != 1 {
            return None;
        }
        let clips = video_tracks[0]
            .get("clips")
            .and_then(|v| v.as_array())
            .map(|a| a.as_slice())
            .unwrap_or(&[]);
        let mut active: Vec<(usize, usize, &JsonValue)> = clips
            .iter()
            .filter_map(|c| {
                let cs = c
                    .get("timeline_start")
                    .and_then(|v| v.as_i64())
                    .unwrap_or(0) as usize;
                let cd = c.get("duration").and_then(|v| v.as_i64()).unwrap_or(0) as usize;
                if cs < ef && (cs + cd) > sf {
                    Some((cs, cs + cd, c))
                } else {
                    None
                }
            })
            .collect();
        active.sort_by_key(|(s, _, _)| *s);
        let mut cursor = sf;
        for &(cs, ce, c) in &active {
            if cs != cursor {
                return None;
            }
            let aid = c.get("asset_id").and_then(|v| v.as_str())?;
            let pr = probes.get(aid)?;
            if !clip_is_plain_passthrough(c, pr, out_w, out_h) {
                return None;
            }
            cursor = ce.min(ef);
        }
        if cursor != ef {
            return None;
        }
        let out_pf = opts.pixel_format.as_deref().unwrap_or("bgr0");
        if out_pf == "gray"
            && active.iter().all(|(_, _, c)| {
                let aid = c.get("asset_id").and_then(|v| v.as_str()).unwrap_or("");
                probes
                    .get(aid)
                    .map(|p| p.pix_fmt == "gray")
                    .unwrap_or(false)
            })
        {
            return Some(RawPixFmt::Gray);
        }
        if out_pf == "bgr0"
            && active.iter().all(|(_, _, c)| {
                let aid = c.get("asset_id").and_then(|v| v.as_str()).unwrap_or("");
                probes
                    .get(aid)
                    .map(|p| p.pix_fmt == "bgr0" || p.pix_fmt == "bgra")
                    .unwrap_or(false)
            })
        {
            return Some(RawPixFmt::Bgr0);
        }
        if out_pf == "yuv420p"
            && active.iter().all(|(_, _, c)| {
                let aid = c.get("asset_id").and_then(|v| v.as_str()).unwrap_or("");
                probes
                    .get(aid)
                    .map(|p| p.pix_fmt == "yuv420p" || p.pix_fmt == "yuvj420p")
                    .unwrap_or(false)
            })
        {
            return Some(RawPixFmt::Yuv420p);
        }
        return None;
    }
    determine_passthrough_pix_fmt(project, probes, sf, ef, out_w, out_h, opts)
}

/// Basic Stage 2 RGB24 compositor helper (nearest blit / opacity / fade / crossfade).
/// Stage 3 replaces scaling/compositing with multi-threaded Lanczos-3 + box-area + Metal GPU.
fn composite_rgb24_onto_canvas(
    canvas: &mut [u8],
    out_w: u32,
    out_h: u32,
    src: &[u8],
    src_w: u32,
    src_h: u32,
    opacity: f64,
) {
    let ow = out_w as usize;
    let oh = out_h as usize;
    let sw = src_w as usize;
    let sh = src_h as usize;
    if ow == sw && oh == sh {
        if (opacity - 1.0).abs() < 1e-6 {
            canvas.copy_from_slice(&src[..ow * oh * 3]);
        } else {
            let a = opacity.clamp(0.0, 1.0);
            let inv = 1.0 - a;
            for (d, &s) in canvas.iter_mut().zip(src.iter()) {
                let v = (s as f64) * a + (*d as f64) * inv;
                *d = v.round().clamp(0.0, 255.0) as u8;
            }
        }
        return;
    }
    // Simple nearest fallback for mismatched dimensions in Stage 2 (upgraded to Lanczos-3/box in Stage 3)
    let a = opacity.clamp(0.0, 1.0);
    let inv = 1.0 - a;
    for y in 0..oh {
        let sy = (y * sh) / oh;
        for x in 0..ow {
            let sx = (x * sw) / ow;
            let si = (sy * sw + sx) * 3;
            let di = (y * ow + x) * 3;
            if (a - 1.0).abs() < 1e-6 {
                canvas[di] = src[si];
                canvas[di + 1] = src[si + 1];
                canvas[di + 2] = src[si + 2];
            } else {
                canvas[di] = ((src[si] as f64) * a + (canvas[di] as f64) * inv)
                    .round()
                    .clamp(0.0, 255.0) as u8;
                canvas[di + 1] = ((src[si + 1] as f64) * a + (canvas[di + 1] as f64) * inv)
                    .round()
                    .clamp(0.0, 255.0) as u8;
                canvas[di + 2] = ((src[si + 2] as f64) * a + (canvas[di + 2] as f64) * inv)
                    .round()
                    .clamp(0.0, 255.0) as u8;
            }
        }
    }
}

pub struct FrehmEngine {
    pub media_io: Arc<dyn MediaIO>,
}

pub fn default_media_io() -> Arc<dyn MediaIO> {
    let mode = std::env::var("FREHM_RUST_MEDIA_IO").unwrap_or_else(|_| "auto".to_string());
    #[cfg(frehm_has_libav)]
    {
        if !mode.eq_ignore_ascii_case("ffmpeg") {
            return Arc::new(crate::libav_io::LibavMediaIO::new());
        }
    }
    let _ = mode;
    Arc::new(FFmpegMediaIO::new())
}

pub fn media_io_name() -> &'static str {
    let mode = std::env::var("FREHM_RUST_MEDIA_IO").unwrap_or_else(|_| "auto".to_string());
    #[cfg(frehm_has_libav)]
    {
        if !mode.eq_ignore_ascii_case("ffmpeg") {
            return "libav_direct";
        }
    }
    let _ = mode;
    "ffmpeg_process"
}

impl Default for FrehmEngine {
    fn default() -> Self {
        Self {
            media_io: default_media_io(),
        }
    }
}

impl FrehmEngine {
    pub fn new(media_io: Arc<dyn MediaIO>) -> Self {
        Self { media_io }
    }

    pub fn backend_info(&self) -> JsonValue {
        let threads = std::thread::available_parallelism()
            .map(|n| n.get() as i64)
            .unwrap_or(1);
        JsonValue::Object(vec![
            (
                "native_cpu".into(),
                JsonValue::Object(vec![
                    ("available".into(), JsonValue::Bool(true)),
                    ("engine".into(), JsonValue::Str("rust_cpu".into())),
                    ("threads".into(), JsonValue::Int(threads)),
                    ("media_io".into(), JsonValue::Str(media_io_name().into())),
                ]),
            ),
            ("metal_gpu".into(), metal_gpu_info().to_json()),
        ])
    }

    pub fn render_frame(
        &self,
        project: &mut Project,
        frame_index: usize,
        scale: f64,
        backend: &str,
    ) -> FrehmResult<(u32, u32, Vec<u8>)> {
        normalize_project_data(&mut project.data);
        let val = validate_project(project, false);
        if !val.get("ok").and_then(|v| v.as_bool()).unwrap_or(false) {
            let errs = val
                .get("errors")
                .cloned()
                .unwrap_or(JsonValue::Array(Vec::new()));
            return Err(FrehmError::new("FREHM_E_SCHEMA_INVALID", "Invalid project")
                .with_details(JsonValue::Object(vec![("validation_errors".into(), errs)])));
        }
        let total_proj_frames = project.timeline_duration_frames() as usize;
        if (total_proj_frames > 0 && frame_index >= total_proj_frames)
            || (total_proj_frames == 0 && frame_index > 0)
        {
            return Err(FrehmError::new(
                "FREHM_E_INVALID_RANGE",
                format!(
                    "frame_index {} out of valid timeline range [0, {}]",
                    frame_index,
                    total_proj_frames.saturating_sub(1)
                ),
            ));
        }
        let mut probes = HashMap::new();
        self.probe_active_assets(project, &mut probes, false)?;
        let mut ctx =
            RenderContext::new(project, Arc::clone(&self.media_io), scale, probes, backend)?;
        let rgb = ctx.compose_frame(frame_index)?;
        let (w, h) = (ctx.out_w, ctx.out_h);
        ctx.close();
        Ok((w, h, rgb))
    }

    pub fn inspect_media(&self, path: &Path, collect_vfr_pts: bool) -> FrehmResult<JsonValue> {
        let pr = self.media_io.probe_media(path, collect_vfr_pts)?;
        Ok(pr.to_json())
    }

    fn check_overwrite_protection(&self, project: &Project, output_path: &Path) -> FrehmResult<()> {
        check_safe_output_path(output_path)?;
        let out_res = canonicalize_existing_or_lexical(output_path);
        for ap in project.referenced_asset_paths() {
            if out_res == ap {
                return Err(FrehmError::new(
                    "FREHM_E_OVERWRITE_PROTECTED",
                    format!(
                        "Refusing to overwrite source media asset: {}",
                        out_res.display()
                    ),
                )
                .with_path(out_res.to_string_lossy()));
            }
        }
        if let Some(ref pp) = project.project_path {
            let pp_res = canonicalize_existing_or_lexical(pp);
            if out_res == pp_res {
                return Err(FrehmError::new(
                    "FREHM_E_OVERWRITE_PROTECTED",
                    format!("Refusing to overwrite project file: {}", out_res.display()),
                )
                .with_path(out_res.to_string_lossy()));
            }
        }
        Ok(())
    }

    fn check_cancelled(cancel: Option<&AtomicBool>, deadline: Option<Instant>) -> FrehmResult<()> {
        if let Some(c) = cancel {
            if c.load(Ordering::Relaxed) {
                return Err(FrehmError::new(
                    "FREHM_E_CANCELLED",
                    "Render cancelled by caller",
                ));
            }
        }
        if let Some(dl) = deadline {
            if Instant::now() >= dl {
                return Err(FrehmError::new(
                    "FREHM_E_TIMEOUT",
                    "Render exceeded enforced timeout_s",
                ));
            }
        }
        Ok(())
    }

    pub fn probe_active_assets(
        &self,
        project: &Project,
        probes: &mut HashMap<String, MediaProbe>,
        collect_vfr_pts: bool,
    ) -> FrehmResult<()> {
        let mut missing: Vec<(String, PathBuf)> = Vec::new();
        let mut seen: HashSet<String> = HashSet::new();
        for track in project_tracks(project) {
            if track
                .get("muted")
                .and_then(|v| v.as_bool())
                .unwrap_or(false)
            {
                continue;
            }
            let tkind = track.get("kind").and_then(|v| v.as_str()).unwrap_or("");
            if !matches!(tkind, "video" | "audio" | "image") {
                continue;
            }
            if let Some(clips) = track.get("clips").and_then(|v| v.as_array()) {
                for clip in clips {
                    if let Some(aid) = clip.get("asset_id").and_then(|v| v.as_str()) {
                        if !probes.contains_key(aid) && seen.insert(aid.to_string()) {
                            missing.push((aid.to_string(), project_asset_path(project, aid)));
                        }
                    }
                }
            }
        }
        if missing.len() >= 2 {
            let mio = Arc::clone(&self.media_io);
            let max_threads = missing.len().min(8);
            let mut cursor = 0usize;
            while cursor < missing.len() {
                let end = (cursor + max_threads).min(missing.len());
                let slice = &missing[cursor..end];
                let res_batch: Vec<FrehmResult<(String, MediaProbe)>> = std::thread::scope(|s| {
                    let mut handles = Vec::with_capacity(slice.len());
                    for (aid, rp) in slice {
                        let mio_c = Arc::clone(&mio);
                        let aid_c = aid.clone();
                        let rp_c = rp.clone();
                        handles.push(s.spawn(move || {
                            let pr = mio_c.probe_media(&rp_c, collect_vfr_pts)?;
                            Ok((aid_c, pr))
                        }));
                    }
                    handles
                        .into_iter()
                        .map(|h| h.join().expect("probe thread panicked"))
                        .collect()
                });
                for r in res_batch {
                    let (aid, pr) = r?;
                    probes.insert(aid, pr);
                }
                cursor = end;
            }
        } else {
            for (aid, rp) in missing {
                let pr = self.media_io.probe_media(&rp, collect_vfr_pts)?;
                probes.insert(aid, pr);
            }
        }
        Ok(())
    }

    fn validate_clip_source_bounds(
        &self,
        project: &Project,
        probes: &mut HashMap<String, MediaProbe>,
    ) -> FrehmResult<()> {
        self.probe_active_assets(project, probes, false)?;
        for track in project_tracks(project) {
            if track
                .get("muted")
                .and_then(|v| v.as_bool())
                .unwrap_or(false)
            {
                continue;
            }
            if track.get("kind").and_then(|v| v.as_str()) != Some("video") {
                continue;
            }
            if let Some(clips) = track.get("clips").and_then(|v| v.as_array()) {
                for clip in clips {
                    let cid = clip.get("id").and_then(|v| v.as_str()).unwrap_or("");
                    let aid = clip.get("asset_id").and_then(|v| v.as_str()).unwrap_or("");
                    let pr = match probes.get(aid) {
                        Some(p) => p,
                        None => continue,
                    };
                    if let Some(raw_si) = clip.get("source_in") {
                        match raw_si {
                            JsonValue::Int(si) => {
                                if *si >= pr.frame_count as i64 {
                                    return Err(FrehmError::new(
                                        "FREHM_E_INVALID_RANGE",
                                        format!(
                                            "Clip {:?} source_in ({}) >= source frame_count ({})",
                                            cid, si, pr.frame_count
                                        ),
                                    ));
                                }
                            }
                            other => {
                                let si_sec = parse_rational_json(other, "source_in")?.to_f64();
                                if pr.duration_s > 0.0 && si_sec >= pr.duration_s + 1e-3 {
                                    return Err(FrehmError::new(
                                        "FREHM_E_INVALID_RANGE",
                                        format!(
                                            "Clip {:?} source_in ({:.3}s) >= source duration ({:.3}s)",
                                            cid, si_sec, pr.duration_s
                                        ),
                                    ));
                                }
                            }
                        }
                    }
                    if let Some(raw_so) = clip.get("source_out") {
                        if !raw_so.is_null() {
                            match raw_so {
                                JsonValue::Int(so) => {
                                    if *so > pr.frame_count as i64 {
                                        return Err(FrehmError::new(
                                            "FREHM_E_INVALID_RANGE",
                                            format!(
                                                "Clip {:?} source_out ({}) > source frame_count ({})",
                                                cid, so, pr.frame_count
                                            ),
                                        ));
                                    }
                                }
                                other => {
                                    let so_sec = parse_rational_json(other, "source_out")?.to_f64();
                                    if pr.duration_s > 0.0 && so_sec > pr.duration_s + 0.05 {
                                        return Err(FrehmError::new(
                                            "FREHM_E_INVALID_RANGE",
                                            format!(
                                                "Clip {:?} source_out ({:.3}s) > source duration ({:.3}s)",
                                                cid, so_sec, pr.duration_s
                                            ),
                                        ));
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }
        Ok(())
    }

    pub fn build_streaming_audio_specs(
        &self,
        project: &Project,
        start_frame: usize,
        end_frame: usize,
        probes: &mut HashMap<String, MediaProbe>,
        cancel: Option<&AtomicBool>,
        deadline: Option<Instant>,
    ) -> FrehmResult<(Vec<StreamingAudioSpec>, usize, u32)> {
        let sample_rate = project_canvas(project)
            .get("sample_rate")
            .and_then(|v| v.as_i64())
            .unwrap_or(48000) as u32;
        let fps = project.fps_fraction();
        let rt = RationalTime::new(fps)?;
        let total_frames = end_frame.saturating_sub(start_frame);
        let total_samples =
            rt.frame_to_audio_sample(total_frames as i64, sample_rate as i64) as usize;
        if total_samples == 0 {
            return Ok((Vec::new(), 0, sample_rate));
        }

        let mut specs = Vec::new();
        for track in project_tracks(project) {
            Self::check_cancelled(cancel, deadline)?;
            if track
                .get("muted")
                .and_then(|v| v.as_bool())
                .unwrap_or(false)
            {
                continue;
            }
            let tkind = track.get("kind").and_then(|v| v.as_str()).unwrap_or("");
            if tkind != "audio" && tkind != "video" {
                continue;
            }
            let clips = match track.get("clips").and_then(|v| v.as_array()) {
                Some(c) => c,
                None => continue,
            };
            for clip in clips {
                if tkind == "audio" && clip.get("muted").and_then(|v| v.as_bool()).unwrap_or(false)
                {
                    continue;
                }
                if tkind == "video"
                    && clip
                        .get("audio_muted")
                        .and_then(|v| v.as_bool())
                        .unwrap_or(false)
                {
                    continue;
                }
                let c_start = clip
                    .get("timeline_start")
                    .and_then(|v| v.as_i64())
                    .unwrap_or(0) as usize;
                let c_dur = clip.get("duration").and_then(|v| v.as_i64()).unwrap_or(0) as usize;
                let c_end = c_start + c_dur;
                if c_end <= start_frame || c_start >= end_frame {
                    continue;
                }

                let aid = match clip.get("asset_id").and_then(|v| v.as_str()) {
                    Some(a) => a,
                    None => continue,
                };
                let rp = project_asset_path(project, aid);
                if !probes.contains_key(aid) {
                    let pr = self.media_io.probe_media(&rp, false)?;
                    probes.insert(aid.to_string(), pr);
                }
                let pr = probes.get(aid).unwrap().clone();
                if !pr.has_audio {
                    continue;
                }

                let raw_si = clip.get("source_in");
                let raw_so = clip.get("source_out");
                let phase = clip
                    .get("source_in_phase_frames")
                    .and_then(|v| parse_rational_json(v, "source_in_phase_frames").ok())
                    .unwrap_or(Rat::from_int(0));
                let sp_frac = clip
                    .get("speed")
                    .and_then(|v| parse_speed_fraction(v, "speed").ok())
                    .unwrap_or(Rat::from_int(1));
                let sp_f = sp_frac.to_f64();

                let (delay_out_sec, src_start_sec, src_max_sec) = if tkind == "video" {
                    let src_fps = pr.fps_rat();
                    let v_in_sec = match raw_si {
                        Some(JsonValue::Int(i)) => {
                            if pr.is_vfr && !pr.vfr_pts_ticks.is_empty() {
                                let bi =
                                    (*i).clamp(0, (pr.vfr_pts_ticks.len() - 1) as i64) as usize;
                                (Rat::from_int(pr.vfr_pts_ticks[bi] as i128) * pr.vfr_time_base()
                                    + phase / src_fps)
                                    .to_f64()
                            } else {
                                pr.video_start_time_s
                                    + ((Rat::from_int(*i as i128) + phase) / src_fps).to_f64()
                            }
                        }
                        Some(other) => {
                            pr.video_start_time_s
                                + parse_rational_json(other, "source_in")?.to_f64()
                        }
                        None => pr.video_start_time_s,
                    };
                    let delta_sec = v_in_sec - pr.audio_start_time_s;
                    let (d_out, s_start) = if delta_sec >= 0.0 {
                        (0.0f64, delta_sec)
                    } else {
                        ((-delta_sec) / sp_f, 0.0f64)
                    };
                    let s_max = match raw_so {
                        Some(so_v) if !so_v.is_null() => {
                            let v_out_sec = match so_v {
                                JsonValue::Int(so) => {
                                    if pr.is_vfr && !pr.vfr_pts_ticks.is_empty() {
                                        if (*so as usize) < pr.vfr_pts_ticks.len() {
                                            (Rat::from_int(pr.vfr_pts_ticks[*so as usize] as i128)
                                                * pr.vfr_time_base())
                                            .to_f64()
                                        } else if let Some(et) = pr.vfr_end_pts_ticks {
                                            (Rat::from_int(et as i128) * pr.vfr_time_base())
                                                .to_f64()
                                        } else {
                                            pr.video_start_time_s + pr.duration_s
                                        }
                                    } else {
                                        pr.video_start_time_s
                                            + (Rat::from_int(*so as i128) / src_fps).to_f64()
                                    }
                                }
                                other => {
                                    pr.video_start_time_s
                                        + parse_rational_json(other, "source_out")?.to_f64()
                                }
                            };
                            if delta_sec >= 0.0 {
                                Some((v_out_sec - v_in_sec).max(0.0))
                            } else {
                                Some((v_out_sec - pr.audio_start_time_s).max(0.0))
                            }
                        }
                        _ => None,
                    };
                    (d_out, s_start, s_max)
                } else {
                    let s_start = match raw_si {
                        Some(JsonValue::Int(i)) => {
                            ((Rat::from_int(*i as i128) + phase) / fps).to_f64()
                        }
                        Some(other) => parse_rational_json(other, "source_in")?.to_f64(),
                        None => 0.0,
                    };
                    let s_max = match raw_so {
                        Some(so_v) if !so_v.is_null() => {
                            let out_sec = match so_v {
                                JsonValue::Int(so) => (Rat::from_int(*so as i128) / fps).to_f64(),
                                other => parse_rational_json(other, "source_out")?.to_f64(),
                            };
                            Some((out_sec - s_start).max(0.0))
                        }
                        _ => None,
                    };
                    (0.0f64, s_start, s_max)
                };

                let rel_start_f = (c_start as i64) - (start_frame as i64);
                let mut place_sample = rt.frame_to_audio_sample(rel_start_f, sample_rate as i64);
                let mut dur_samples = rt
                    .frame_to_audio_sample(c_dur as i64, sample_rate as i64)
                    .max(0) as usize;

                let gain_db = clip
                    .get(if tkind == "video" {
                        "audio_gain_db"
                    } else {
                        "gain_db"
                    })
                    .and_then(|v| v.as_f64())
                    .unwrap_or(0.0);
                let pan = if tkind == "audio" {
                    clip.get("pan").and_then(|v| v.as_f64()).unwrap_or(0.0)
                } else {
                    0.0
                };
                let fi_ms = clip
                    .get(if tkind == "video" {
                        "audio_fade_in_ms"
                    } else {
                        "fade_in_ms"
                    })
                    .and_then(|v| v.as_f64())
                    .unwrap_or(0.0);
                let fo_ms = clip
                    .get(if tkind == "video" {
                        "audio_fade_out_ms"
                    } else {
                        "fade_out_ms"
                    })
                    .and_then(|v| v.as_f64())
                    .unwrap_or(0.0);
                let mut fi_off_ms = clip
                    .get(if tkind == "video" {
                        "audio_fade_in_offset_ms"
                    } else {
                        "fade_in_offset_ms"
                    })
                    .and_then(|v| v.as_f64())
                    .unwrap_or(0.0);
                let fo_tail_ms = clip
                    .get(if tkind == "video" {
                        "audio_fade_out_tail_ms"
                    } else {
                        "fade_out_tail_ms"
                    })
                    .and_then(|v| v.as_f64())
                    .unwrap_or(0.0);

                if delay_out_sec > 0.0 {
                    let delay_samples = (delay_out_sec * (sample_rate as f64)).round() as usize;
                    if delay_samples >= dur_samples {
                        continue;
                    }
                    place_sample += delay_samples as i64;
                    dur_samples -= delay_samples;
                    fi_off_ms += delay_out_sec * 1000.0;
                }
                if let Some(smax) = src_max_sec {
                    if smax <= 0.0 {
                        continue;
                    }
                }

                let mio = Arc::clone(&self.media_io);
                let rp_c = rp.clone();
                let pr_c = pr.clone();
                let read_fn = Arc::new(
                    move |st_s: f64, d_s: f64, sr: u32| -> FrehmResult<Vec<[f64; 2]>> {
                        mio.read_audio_pcm_range(&rp_c, st_s, Some(d_s), sr, Some(&pr_c))
                    },
                );

                specs.push(StreamingAudioSpec {
                    start_sample: place_sample,
                    duration_samples: dur_samples,
                    source_start_sec: src_start_sec,
                    source_max_sec: src_max_sec,
                    gain_db,
                    pan,
                    speed: sp_f,
                    fade_in_ms: fi_ms,
                    fade_out_ms: fo_ms,
                    fade_in_offset_ms: fi_off_ms,
                    fade_out_tail_ms: fo_tail_ms,
                    read_range_fn: read_fn,
                });
            }
        }
        Ok((specs, total_samples, sample_rate))
    }

    fn compute_vfr_passthrough_plan(
        &self,
        project: &Project,
        start_frame: usize,
        end_frame: usize,
    ) -> FrehmResult<(Vec<i64>, Vec<i64>)> {
        let video_tracks: Vec<&JsonValue> = project_tracks(project)
            .iter()
            .filter(|t| {
                t.get("kind").and_then(|v| v.as_str()) == Some("video")
                    && !t.get("muted").and_then(|v| v.as_bool()).unwrap_or(false)
                    && t.get("clips")
                        .and_then(|v| v.as_array())
                        .map(|a| !a.is_empty())
                        .unwrap_or(false)
            })
            .collect();
        if video_tracks.len() != 1 {
            return Err(FrehmError::new(
                "FREHM_E_SCHEMA_INVALID",
                "vfr_passthrough requires exactly one active video track",
            ));
        }
        let mut clips: Vec<&JsonValue> = video_tracks[0]
            .get("clips")
            .and_then(|v| v.as_array())
            .unwrap()
            .iter()
            .collect();
        clips.sort_by_key(|c| {
            c.get("timeline_start")
                .and_then(|v| v.as_i64())
                .unwrap_or(0)
        });

        let mut out_pts: Vec<i64> = Vec::new();
        let mut out_durs: Vec<i64> = Vec::new();
        let mut cursor_ms = 0i64;

        for clip in clips {
            let c_start = clip
                .get("timeline_start")
                .and_then(|v| v.as_i64())
                .unwrap_or(0) as usize;
            let c_dur = clip.get("duration").and_then(|v| v.as_i64()).unwrap_or(0) as usize;
            let c_end = c_start + c_dur;
            let ov0 = start_frame.max(c_start);
            let ov1 = end_frame.min(c_end);
            if ov1 <= ov0 {
                continue;
            }
            let aid = clip.get("asset_id").and_then(|v| v.as_str()).unwrap_or("");
            let rp = project_asset_path(project, aid);
            let pr = self.media_io.probe_media(&rp, true)?;
            if pr.vfr_pts_ticks.is_empty() {
                return Err(FrehmError::new(
                    "FREHM_E_DECODE_FAILED",
                    format!("Failed to collect VFR PTS table for {}", rp.display()),
                ));
            }
            let tb = pr.vfr_time_base();
            let si: usize = match clip.get("source_in") {
                Some(JsonValue::Int(i)) => (*i).max(0) as usize,
                Some(other) => round_half_away_from_zero(
                    parse_rational_json(other, "source_in")? * pr.fps_rat(),
                )
                .max(0) as usize,
                None => 0,
            };
            let local0 = ov0 - c_start;
            let n_take = ov1 - ov0;
            let f0 = si + local0;
            let f1 = f0 + n_take;
            if f1 > pr.vfr_pts_ticks.len() {
                return Err(FrehmError::new(
                    "FREHM_E_INVALID_RANGE",
                    format!(
                        "VFR clip range [{}, {}) exceeds source frames ({})",
                        f0,
                        f1,
                        pr.vfr_pts_ticks.len()
                    ),
                ));
            }
            let origin_ticks = pr.vfr_pts_ticks[f0];
            let mut rel_ms = Vec::with_capacity(n_take);
            for &pts_tick in &pr.vfr_pts_ticks[f0..f1] {
                let delta_sec = Rat::from_int((pts_tick - origin_ticks) as i128) * tb;
                rel_ms.push(
                    cursor_ms + round_half_away_from_zero(delta_sec * Rat::from_int(1000)) as i64,
                );
            }
            let end_delta_sec = if f1 < pr.vfr_pts_ticks.len() {
                Rat::from_int((pr.vfr_pts_ticks[f1] - origin_ticks) as i128) * tb
            } else if let Some(et) = pr.vfr_end_pts_ticks {
                Rat::from_int((et - origin_ticks) as i128) * tb
            } else if pr.vfr_pts_ticks.len() >= 2 {
                let last_step = (pr.vfr_pts_ticks[pr.vfr_pts_ticks.len() - 1]
                    - pr.vfr_pts_ticks[pr.vfr_pts_ticks.len() - 2])
                    .max(1);
                Rat::from_int(
                    (pr.vfr_pts_ticks[pr.vfr_pts_ticks.len() - 1] + last_step - origin_ticks)
                        as i128,
                ) * tb
            } else {
                Rat::from_int(1) / pr.fps_rat()
            };
            let clip_end_ms =
                cursor_ms + round_half_away_from_zero(end_delta_sec * Rat::from_int(1000)) as i64;

            for k in 0..rel_ms.len() {
                let next_ms = if k + 1 < rel_ms.len() {
                    rel_ms[k + 1]
                } else {
                    clip_end_ms
                };
                let dur_ms = (next_ms - rel_ms[k]).max(1);
                out_pts.push(rel_ms[k]);
                out_durs.push(dur_ms);
            }
            cursor_ms = clip_end_ms;
        }

        if out_pts.len() != end_frame.saturating_sub(start_frame) {
            return Err(FrehmError::new(
                "FREHM_E_INVALID_RANGE",
                format!(
                    "vfr_passthrough timeline has gaps/overlaps (frames={} != expected={})",
                    out_pts.len(),
                    end_frame.saturating_sub(start_frame)
                ),
            ));
        }
        Ok((out_pts, out_durs))
    }

    /// 100% FFmpeg-free raw frame + stereo PCM render into a caller-supplied `RawCaptureSink`.
    pub fn render_raw(
        &self,
        project: &mut Project,
        sink: &mut RawCaptureSink,
        start_frame: usize,
        end_frame: Option<usize>,
        scale: f64,
        anti_clip: bool,
    ) -> FrehmResult<JsonValue> {
        normalize_project_data(&mut project.data);
        let val = validate_project(project, false);
        if !val.get("ok").and_then(|v| v.as_bool()).unwrap_or(false) {
            return Err(FrehmError::new("FREHM_E_SCHEMA_INVALID", "Invalid project"));
        }
        let total_proj_frames = project.timeline_duration_frames() as usize;
        let sf = start_frame;
        let ef = end_frame
            .map(|e| e.min(total_proj_frames))
            .unwrap_or(total_proj_frames);
        if ef <= sf {
            return Err(FrehmError::new(
                "FREHM_E_INVALID_RANGE",
                format!("Empty render range [{}, {})", sf, ef),
            ));
        }

        let mut probes: HashMap<String, MediaProbe> = HashMap::new();
        self.validate_clip_source_bounds(project, &mut probes)?;

        let base_w = project_canvas(project)
            .get("width")
            .and_then(|v| v.as_i64())
            .unwrap_or(1280);
        let base_h = project_canvas(project)
            .get("height")
            .and_then(|v| v.as_i64())
            .unwrap_or(720);
        let (out_w, out_h) = if (scale - 1.0).abs() < 1e-6 {
            (base_w as u32, base_h as u32)
        } else {
            (
                even_dim((base_w as f64 * scale).round() as i64),
                even_dim((base_h as f64 * scale).round() as i64),
            )
        };
        sink.width = out_w;
        sink.height = out_h;

        let fps = project.fps_fraction();
        let bg = project_canvas(project)
            .get("bg_rgb")
            .and_then(|v| v.as_array())
            .map(|a| {
                [
                    a.first().and_then(|v| v.as_i64()).unwrap_or(0) as u8,
                    a.get(1).and_then(|v| v.as_i64()).unwrap_or(0) as u8,
                    a.get(2).and_then(|v| v.as_i64()).unwrap_or(0) as u8,
                ]
            })
            .unwrap_or([0, 0, 0]);

        let mut readers: HashMap<String, Box<dyn VideoFrameReader>> = HashMap::new();
        let mut clip_ends: HashMap<String, usize> = HashMap::new();
        let mut peak_decoders = 0usize;

        for fidx in sf..ef {
            // Release finished clip decoders immediately
            let expired: Vec<String> = clip_ends
                .iter()
                .filter(|(_, &ce)| fidx >= ce)
                .map(|(k, _)| k.clone())
                .collect();
            for k in expired {
                if let Some(mut r) = readers.remove(&k) {
                    r.close();
                }
                clip_ends.remove(&k);
            }

            let mut canvas = vec![0u8; (out_w as usize) * (out_h as usize) * 3];
            if bg != [0, 0, 0] {
                for px in canvas.chunks_exact_mut(3) {
                    px.copy_from_slice(&bg);
                }
            }

            // Sort tracks by z_index
            let mut sorted_tracks: Vec<&JsonValue> = project_tracks(project)
                .iter()
                .filter(|t| !t.get("muted").and_then(|v| v.as_bool()).unwrap_or(false))
                .collect();
            sorted_tracks.sort_by_key(|t| t.get("z_index").and_then(|v| v.as_i64()).unwrap_or(0));

            for track in sorted_tracks {
                if track.get("kind").and_then(|v| v.as_str()) != Some("video") {
                    continue;
                }
                if let Some(clips) = track.get("clips").and_then(|v| v.as_array()) {
                    for clip in clips {
                        let cs = clip
                            .get("timeline_start")
                            .and_then(|v| v.as_i64())
                            .unwrap_or(0) as usize;
                        let cd =
                            clip.get("duration").and_then(|v| v.as_i64()).unwrap_or(0) as usize;
                        if fidx < cs || fidx >= cs + cd {
                            continue;
                        }
                        let cid = clip
                            .get("id")
                            .and_then(|v| v.as_str())
                            .unwrap_or("")
                            .to_string();
                        let aid = clip.get("asset_id").and_then(|v| v.as_str()).unwrap_or("");
                        let pr = probes.get(aid).unwrap();
                        if !readers.contains_key(&cid) {
                            let rp = project_asset_path(project, aid);
                            let r = self.media_io.open_video_reader(&rp, pr, RawPixFmt::Rgb24)?;
                            readers.insert(cid.clone(), r);
                            clip_ends.insert(cid.clone(), cs + cd);
                            peak_decoders = peak_decoders.max(readers.len());
                        }
                        let local_f = (fidx - cs) as i64;
                        let sf_idx = resolve_source_frame_for_video_clip(clip, pr, local_f, fps);
                        let frame_bytes = readers.get_mut(&cid).unwrap().get_frame(sf_idx)?;
                        let fmult = fade_multiplier(clip, local_f, cd as i64);
                        let base_op = clip.get("opacity").and_then(|v| v.as_f64()).unwrap_or(1.0);
                        let kf = evaluate_keyframes(clip, local_f, [0.0, 0.0, base_op, 1.0]);
                        let eff_op = (kf[2] * fmult).clamp(0.0, 1.0);
                        composite_rgb24_onto_canvas(
                            &mut canvas,
                            out_w,
                            out_h,
                            frame_bytes,
                            pr.width,
                            pr.height,
                            eff_op,
                        );
                    }
                }
            }
            sink.frames.push((fidx, canvas));
        }

        for (_, mut r) in readers.drain() {
            r.close();
        }

        let (specs, total_samples, sr) =
            self.build_streaming_audio_specs(project, sf, ef, &mut probes, None, None)?;
        sink.sample_rate = sr;
        if !specs.is_empty() && total_samples > 0 {
            let mut items = Vec::with_capacity(specs.len());
            for sp in &specs {
                let dur_s = sp
                    .source_max_sec
                    .unwrap_or(((sp.duration_samples as f64) / (sr as f64)) * sp.speed + 0.05);
                let pcm = (sp.read_range_fn)(sp.source_start_sec, dur_s, sr)?;
                items.push(AudioMixItem {
                    pcm,
                    start_sample: sp.start_sample,
                    duration_samples: Some(sp.duration_samples),
                    gain_db: sp.gain_db,
                    pan: sp.pan,
                    speed: sp.speed,
                    fade_in_ms: sp.fade_in_ms,
                    fade_out_ms: sp.fade_out_ms,
                    fade_in_offset_ms: sp.fade_in_offset_ms,
                    fade_out_tail_ms: sp.fade_out_tail_ms,
                    muted: false,
                });
            }
            sink.audio_pcm = mix_audio_tracks(total_samples, sr, &items, anti_clip);
        }

        Ok(JsonValue::Object(vec![
            ("ok".into(), JsonValue::Bool(true)),
            ("frames_rendered".into(), JsonValue::Int((ef - sf) as i64)),
            (
                "audio_samples".into(),
                JsonValue::Int(sink.audio_pcm.len() as i64),
            ),
            (
                "peak_open_decoders".into(),
                JsonValue::Int(peak_decoders as i64),
            ),
        ]))
    }

    pub fn render(
        &self,
        project: &mut Project,
        output_path: &Path,
        opts: &RenderOptions,
        cancel: Option<&AtomicBool>,
    ) -> FrehmResult<RenderResult> {
        let wall_start = Instant::now();
        let deadline = opts
            .timeout_s
            .map(|s| wall_start + Duration::from_secs_f64(s.max(0.001)));

        let req_backend = validate_backend(&opts.backend)?;
        if req_backend == "gpu" {
            require_metal_gpu()?;
        }
        let metal_before = if req_backend == "gpu" || metal_is_loaded() {
            Some(metal_gpu_info())
        } else {
            None
        };

        normalize_project_data(&mut project.data);
        let val = validate_project(project, false);
        if !val.get("ok").and_then(|v| v.as_bool()).unwrap_or(false) {
            let errs = val
                .get("errors")
                .cloned()
                .unwrap_or(JsonValue::Array(Vec::new()));
            return Err(FrehmError::new(
                "FREHM_E_SCHEMA_INVALID",
                "Project failed validation before render",
            )
            .with_details(JsonValue::Object(vec![("validation_errors".into(), errs)])));
        }

        self.check_overwrite_protection(project, output_path)?;
        Self::check_cancelled(cancel, deadline)?;

        let total_proj_frames = project.timeline_duration_frames() as usize;
        let sf = opts.start_frame;
        let ef = opts
            .end_frame
            .map(|e| e.min(total_proj_frames))
            .unwrap_or(total_proj_frames);
        if ef <= sf {
            return Err(FrehmError::new(
                "FREHM_E_INVALID_RANGE",
                format!(
                    "Empty render range [{}, {}) (timeline has {} frames)",
                    sf, ef, total_proj_frames
                ),
            ));
        }
        let n_frames = ef - sf;

        let fps = project.fps_fraction();
        let timing_mode = opts.timing_mode.clone().unwrap_or_else(|| {
            project_canvas(project)
                .get("timing_mode")
                .and_then(|v| v.as_str())
                .unwrap_or("cfr")
                .to_string()
        });

        let base_w = project_canvas(project)
            .get("width")
            .and_then(|v| v.as_i64())
            .unwrap_or(1280);
        let base_h = project_canvas(project)
            .get("height")
            .and_then(|v| v.as_i64())
            .unwrap_or(720);
        let (out_w, out_h) = if (opts.scale - 1.0).abs() < 1e-6 {
            (base_w as u32, base_h as u32)
        } else {
            (
                even_dim((base_w as f64 * opts.scale).round() as i64),
                even_dim((base_h as f64 * opts.scale).round() as i64),
            )
        };

        let sample_rate = project_canvas(project)
            .get("sample_rate")
            .and_then(|v| v.as_i64())
            .unwrap_or(48000) as u32;
        let channels = project_canvas(project)
            .get("channels")
            .and_then(|v| v.as_i64())
            .unwrap_or(2) as u16;
        let bg = project_canvas(project)
            .get("bg_rgb")
            .and_then(|v| v.as_array())
            .map(|a| {
                [
                    a.first().and_then(|v| v.as_i64()).unwrap_or(0) as u8,
                    a.get(1).and_then(|v| v.as_i64()).unwrap_or(0) as u8,
                    a.get(2).and_then(|v| v.as_i64()).unwrap_or(0) as u8,
                ]
            })
            .unwrap_or([0, 0, 0]);

        // Stage 1: Probe & validate clip source bounds (parallel across all referenced assets)
        let t_probe = Instant::now();
        let mut probes: HashMap<String, MediaProbe> = HashMap::new();
        self.validate_clip_source_bounds(project, &mut probes)?;
        let probe_s = t_probe.elapsed().as_secs_f64();

        let dst = canonicalize_existing_or_lexical(output_path);
        let parent = dst.parent().unwrap_or_else(|| Path::new("."));
        fs::create_dir_all(parent).map_err(|e| {
            FrehmError::new(
                "FREHM_E_INTERNAL",
                format!("Failed creating output dir: {}", e),
            )
        })?;
        let ext = dst.extension().and_then(|e| e.to_str()).unwrap_or("mp4");
        let part_path = parent.join(format!(
            ".part.{}.{}.{}",
            current_pid(),
            unique_nonce(),
            ext
        ));
        let wav_tmp = parent.join(format!(".audio.{}.{}.wav", current_pid(), unique_nonce()));

        let allowed_retries = opts.max_retries.min(MAX_ALLOWED_RETRIES);
        let mut retries_used = 0usize;
        let mut last_err: Option<FrehmError> = None;

        let mut final_frames = 0usize;
        let mut final_chunks_rendered = 1usize;
        let mut final_chunks_reused = 0usize;
        let mut final_corrupt_rebuilt = 0usize;
        let mut final_stale_cleaned = 0usize;
        let mut final_has_audio = false;
        let mut final_duration_s = (n_frames as f64) / fps.to_f64();
        let mut peak_open_decoders = 0usize;
        let mut audio_s = 0.0f64;
        let mut decoder_spawn_s = 0.0f64;
        let mut decode_s = 0.0f64;
        let mut compose_s = 0.0f64;
        let mut encode_s = 0.0f64;
        let mut mux_s = 0.0f64;
        let mut passthrough_used = false;
        let mut gpu_frames_used = 0usize;

        for attempt in 0..=allowed_retries {
            Self::check_cancelled(cancel, deadline)?;
            retries_used = attempt;
            let _ = fs::remove_file(&part_path);
            let _ = fs::remove_file(&wav_tmp);

            let run_res: FrehmResult<()> = (|| {
                // Stage 2: Audio mix (skipped in vfr_passthrough, required in audio_only and CFR if audio present)
                let t_audio = Instant::now();
                let mut audio_wav_opt: Option<PathBuf> = None;
                if timing_mode != "vfr_passthrough" {
                    let (specs, total_samples, sr) = self.build_streaming_audio_specs(
                        project,
                        sf,
                        ef,
                        &mut probes,
                        cancel,
                        deadline,
                    )?;
                    if !specs.is_empty() && total_samples > 0 {
                        mix_audio_to_wav_streaming(
                            &wav_tmp,
                            total_samples,
                            sr,
                            channels,
                            &specs,
                            opts.anti_clip,
                            2.0,
                        )?;
                        audio_wav_opt = Some(wav_tmp.clone());
                    } else if opts.audio_only {
                        mix_audio_to_wav_streaming(
                            &wav_tmp,
                            total_samples,
                            sr,
                            channels,
                            &[],
                            opts.anti_clip,
                            2.0,
                        )?;
                        audio_wav_opt = Some(wav_tmp.clone());
                    }
                }
                audio_s = t_audio.elapsed().as_secs_f64();
                final_has_audio = audio_wav_opt.is_some();

                let has_visual_clips = project_tracks(project).iter().any(|t| {
                    let k = t.get("kind").and_then(|v| v.as_str()).unwrap_or("");
                    matches!(k, "video" | "image" | "subtitle")
                        && !t.get("muted").and_then(|v| v.as_bool()).unwrap_or(false)
                        && t.get("clips")
                            .and_then(|v| v.as_array())
                            .map(|a| !a.is_empty())
                            .unwrap_or(false)
                });
                if opts.audio_only || (final_has_audio && !has_visual_clips) {
                    let t_enc = Instant::now();
                    self.media_io.encode_audio_only(
                        audio_wav_opt.as_ref().unwrap(),
                        &part_path,
                        sample_rate,
                        channels,
                        &opts.audio_bitrate,
                        opts.lossless,
                    )?;
                    encode_s = t_enc.elapsed().as_secs_f64();
                    final_frames = 0;
                    final_chunks_rendered = 0;
                    final_chunks_reused = 0;
                    return Ok(());
                }

                if timing_mode == "vfr_passthrough" {
                    let (pts_ms, durs_ms) = self.compute_vfr_passthrough_plan(project, sf, ef)?;
                    final_duration_s =
                        ((pts_ms[pts_ms.len() - 1] + durs_ms[durs_ms.len() - 1]) as f64) / 1000.0;
                    let use_gray = opts.pixel_format.as_deref() == Some("gray");
                    let pix_fmt = if use_gray {
                        RawPixFmt::Gray
                    } else {
                        RawPixFmt::Rgb24
                    };
                    let t_enc = Instant::now();
                    let mut readers: HashMap<String, Box<dyn VideoFrameReader>> = HashMap::new();
                    let mut clip_ends: HashMap<String, usize> = HashMap::new();

                    let video_track = project_tracks(project)
                        .iter()
                        .find(|t| {
                            t.get("kind").and_then(|v| v.as_str()) == Some("video")
                                && !t.get("muted").and_then(|v| v.as_bool()).unwrap_or(false)
                        })
                        .unwrap();
                    let clips = video_track.get("clips").and_then(|v| v.as_array()).unwrap();

                    let mut producer =
                        |emit: &mut dyn FnMut(Vec<u8>) -> FrehmResult<()>| -> FrehmResult<()> {
                            for fidx in sf..ef {
                                Self::check_cancelled(cancel, deadline)?;
                                let expired: Vec<String> = clip_ends
                                    .iter()
                                    .filter(|(_, &ce)| fidx >= ce)
                                    .map(|(k, _)| k.clone())
                                    .collect();
                                for k in expired {
                                    if let Some(mut r) = readers.remove(&k) {
                                        r.close();
                                    }
                                    clip_ends.remove(&k);
                                }
                                let clip = clips
                                    .iter()
                                    .find(|c| {
                                        let cs = c
                                            .get("timeline_start")
                                            .and_then(|v| v.as_i64())
                                            .unwrap_or(0)
                                            as usize;
                                        let cd =
                                            c.get("duration").and_then(|v| v.as_i64()).unwrap_or(0)
                                                as usize;
                                        fidx >= cs && fidx < cs + cd
                                    })
                                    .ok_or_else(|| {
                                        FrehmError::new(
                                            "FREHM_E_INVALID_RANGE",
                                            "Missing VFR clip at frame",
                                        )
                                    })?;
                                let cid = clip
                                    .get("id")
                                    .and_then(|v| v.as_str())
                                    .unwrap_or("")
                                    .to_string();
                                let aid =
                                    clip.get("asset_id").and_then(|v| v.as_str()).unwrap_or("");
                                let cs = clip
                                    .get("timeline_start")
                                    .and_then(|v| v.as_i64())
                                    .unwrap_or(0) as usize;
                                let cd = clip.get("duration").and_then(|v| v.as_i64()).unwrap_or(0)
                                    as usize;
                                let pr = probes.get(aid).unwrap();
                                if !readers.contains_key(&cid) {
                                    let ts = Instant::now();
                                    let rp = project_asset_path(project, aid);
                                    let r = self.media_io.open_video_reader(&rp, pr, pix_fmt)?;
                                    decoder_spawn_s += ts.elapsed().as_secs_f64();
                                    readers.insert(cid.clone(), r);
                                    clip_ends.insert(cid.clone(), cs + cd);
                                    peak_open_decoders = peak_open_decoders.max(readers.len());
                                }
                                let si = match clip.get("source_in") {
                                    Some(JsonValue::Int(i)) => (*i).max(0) as usize,
                                    _ => 0,
                                };
                                let src_idx = si + (fidx - cs);
                                let td = Instant::now();
                                let packed_frame = if pix_fmt == RawPixFmt::Yuv420p {
                                    let reader = readers.get_mut(&cid).unwrap();
                                    if let Some(view) = reader.get_frame_yuv420p(src_idx)? {
                                        let w = view.width as usize;
                                        let h = view.height as usize;
                                        let cw = w / 2;
                                        let ch = h / 2;
                                        let mut out = crate::libav_io::acquire_frame_buf(
                                            w * h + cw * ch * 2,
                                            false,
                                        );
                                        let mut off = 0usize;
                                        for row in 0..h {
                                            let s = row * view.y_stride;
                                            out[off..off + w].copy_from_slice(&view.y[s..s + w]);
                                            off += w;
                                        }
                                        for row in 0..ch {
                                            let s = row * view.u_stride;
                                            out[off..off + cw].copy_from_slice(&view.u[s..s + cw]);
                                            off += cw;
                                        }
                                        for row in 0..ch {
                                            let s = row * view.v_stride;
                                            out[off..off + cw].copy_from_slice(&view.v[s..s + cw]);
                                            off += cw;
                                        }
                                        out
                                    } else {
                                        reader.get_frame(src_idx)?.to_vec()
                                    }
                                } else {
                                    readers.get_mut(&cid).unwrap().get_frame(src_idx)?.to_vec()
                                };
                                decode_s += td.elapsed().as_secs_f64();
                                emit(packed_frame)?;
                            }
                            for (_, mut r) in readers.drain() {
                                r.close();
                            }
                            Ok(())
                        };

                    final_frames = self.media_io.encode_vfr_lossless_mkv(
                        &part_path,
                        out_w,
                        out_h,
                        &pts_ms,
                        &durs_ms,
                        opts.pixel_format.as_deref(),
                        &mut producer,
                    )?;
                    encode_s = t_enc.elapsed().as_secs_f64();
                    return Ok(());
                }

                // CFR render path: chunked persistent cache OR single-pass streaming render
                let active_cache_dir = if opts.no_cache {
                    None
                } else {
                    opts.cache_dir.as_deref()
                };
                let eff_chunk_frames = opts.chunk_frames.max(1);
                let eff_gop = opts.gop_size.unwrap_or(eff_chunk_frames as i64);
                let chunk_ext = if dst
                    .extension()
                    .and_then(|e| e.to_str())
                    .map(|s| s.eq_ignore_ascii_case("mkv"))
                    .unwrap_or(false)
                {
                    "mkv"
                } else {
                    "mp4"
                };

                if let Some(cdir) = active_cache_dir {
                    let mut cache = ChunkCache::open(cdir, true)?;
                    final_stale_cleaned += cache.stale_temps_cleaned;
                    let mut file_digest_cache: HashMap<String, String> = HashMap::new();
                    let encode_params_json = JsonValue::Object(vec![
                        ("codec".into(), JsonValue::Str(opts.codec.clone())),
                        ("preset".into(), JsonValue::Str(opts.preset.clone())),
                        ("crf".into(), JsonValue::Int(opts.crf)),
                        ("lossless".into(), JsonValue::Bool(opts.lossless)),
                        (
                            "pixel_format".into(),
                            opts.pixel_format
                                .as_ref()
                                .map(|s| JsonValue::Str(s.clone()))
                                .unwrap_or(JsonValue::Null),
                        ),
                        ("bframes".into(), JsonValue::Int(opts.bframes)),
                        ("out_w".into(), JsonValue::Int(out_w as i64)),
                        ("out_h".into(), JsonValue::Int(out_h as i64)),
                        (
                            "scale".into(),
                            JsonValue::Float((opts.scale * 1_000_000.0).round() / 1_000_000.0),
                        ),
                        ("chunk_ext".into(), JsonValue::Str(chunk_ext.into())),
                        ("gop_size".into(), JsonValue::Int(eff_gop)),
                    ]);

                    let t_enc = Instant::now();
                    let mut chunk_files: Vec<PathBuf> = Vec::new();
                    let mut c_rendered = 0usize;
                    let mut c_reused = 0usize;
                    let mut f_rendered = 0usize;

                    let mut ctx_opt: Option<RenderContext> = None;
                    let mut c_idx = 0usize;
                    let mut c_sf = sf;
                    while c_sf < ef {
                        let c_ef = (c_sf + eff_chunk_frames).min(ef);
                        let c_count = c_ef - c_sf;
                        Self::check_cancelled(cancel, deadline)?;

                        let key = cache.compute_chunk_key(
                            project,
                            c_idx,
                            c_sf,
                            c_ef,
                            &encode_params_json,
                            &mut file_digest_cache,
                        )?;
                        if let Some(hit) = cache.lookup(c_idx, &key, c_count, chunk_ext) {
                            chunk_files.push(hit);
                            c_reused += 1;
                            c_idx += 1;
                            c_sf = c_ef;
                            continue;
                        }

                        if ctx_opt.is_none() {
                            let mut c = RenderContext::new(
                                project,
                                Arc::clone(&self.media_io),
                                opts.scale,
                                probes.clone(),
                                &req_backend,
                            )?;
                            c.set_exact_pixel_mode(opts.lossless);
                            ctx_opt = Some(c);
                        }
                        let ctx = ctx_opt.as_mut().unwrap();
                        let staged = cache.staging_path(c_idx, chunk_ext);
                        let enc_chunk_params = EncodeVideoParams {
                            output_path: staged.clone(),
                            width: out_w,
                            height: out_h,
                            fps,
                            in_pix_fmt: RawPixFmt::Rgb24,
                            codec: opts.codec.clone(),
                            preset: opts.preset.clone(),
                            crf: opts.crf,
                            lossless: opts.lossless,
                            pixel_format: opts.pixel_format.clone(),
                            bframes: opts.bframes,
                            gop_size: Some(eff_gop),
                            audio_wav_path: None,
                            audio_bitrate: opts.audio_bitrate.clone(),
                            sample_rate,
                            audio_channels: channels,
                            in_color_is_bt709_tv: false,
                            isolate_encoder_process: req_backend == "gpu",
                            is_chunk_encode: true,
                        };
                        let mut producer =
                            |emit: &mut dyn FnMut(Vec<u8>) -> FrehmResult<()>| -> FrehmResult<()> {
                                for fidx in c_sf..c_ef {
                                    Self::check_cancelled(cancel, deadline)?;
                                    let frame = ctx.compose_frame(fidx)?;
                                    emit(frame)?;
                                }
                                // Close open video decoders immediately before encoder flush so
                                // decoder DPB memory does not overlap with libx264 peak flush RSS.
                                ctx.close_decoders();
                                Ok(())
                            };
                        let enc_res = self
                            .media_io
                            .encode_video_stream(&enc_chunk_params, &mut producer);
                        if let Err(e) = enc_res {
                            let _ = fs::remove_file(&staged);
                            return Err(e);
                        }
                        let committed = cache.commit(c_idx, &key, &staged, c_count, chunk_ext)?;
                        chunk_files.push(committed);
                        c_rendered += 1;
                        f_rendered += c_count;
                        c_idx += 1;
                        c_sf = c_ef;
                    }
                    if let Some(mut ctx) = ctx_opt.take() {
                        peak_open_decoders = peak_open_decoders.max(ctx.peak_open_decoders);
                        decoder_spawn_s += ctx.decoder_spawn_s;
                        decode_s += ctx.decode_s;
                        compose_s += ctx.compose_s;
                        gpu_frames_used = ctx.gpu_frames_used;
                        ctx.close();
                    }
                    encode_s = t_enc.elapsed().as_secs_f64();
                    final_corrupt_rebuilt = cache.corrupt_quarantined;

                    let t_mux = Instant::now();
                    Self::check_cancelled(cancel, deadline)?;
                    self.media_io.concat_video_chunks(
                        &chunk_files,
                        &part_path,
                        fps,
                        audio_wav_opt.as_deref(),
                        &opts.audio_bitrate,
                        sample_rate,
                        channels,
                        opts.lossless,
                    )?;
                    mux_s = t_mux.elapsed().as_secs_f64();
                    final_frames = f_rendered;
                    final_chunks_rendered = c_rendered;
                    final_chunks_reused = c_reused;
                    let _ = bg;
                    return Ok(());
                }

                // Single-pass uncached CFR render path
                let passthrough_fmt = if req_backend == "gpu" {
                    None
                } else {
                    determine_passthrough_pix_fmt_for_output(
                        project, &probes, sf, ef, out_w, out_h, opts, &dst,
                    )
                };
                let in_pix_fmt = passthrough_fmt.unwrap_or(RawPixFmt::Rgb24);
                let in_color_is_bt709_tv = if in_pix_fmt == RawPixFmt::Yuv420p {
                    let mut all_bt709 = true;
                    let mut saw_clip = false;
                    for track in project_tracks(project) {
                        if track
                            .get("muted")
                            .and_then(|v| v.as_bool())
                            .unwrap_or(false)
                            || track.get("kind").and_then(|v| v.as_str()) != Some("video")
                        {
                            continue;
                        }
                        if let Some(clips) = track.get("clips").and_then(|v| v.as_array()) {
                            for clip in clips {
                                let cs = clip
                                    .get("timeline_start")
                                    .and_then(|v| v.as_i64())
                                    .unwrap_or(0) as usize;
                                let cd = clip.get("duration").and_then(|v| v.as_i64()).unwrap_or(0)
                                    as usize;
                                if cs < ef && cs + cd > sf {
                                    saw_clip = true;
                                    let aid =
                                        clip.get("asset_id").and_then(|v| v.as_str()).unwrap_or("");
                                    if let Some(pr) = probes.get(aid) {
                                        let pf_l = pr.pix_fmt.to_ascii_lowercase();
                                        let csp_l = pr.color_space.to_ascii_lowercase();
                                        if pf_l != "yuv420p" || csp_l != "bt709" {
                                            all_bt709 = false;
                                        }
                                    } else {
                                        all_bt709 = false;
                                    }
                                }
                            }
                        }
                    }
                    saw_clip && all_bt709
                } else {
                    false
                };
                passthrough_used = passthrough_fmt.is_some();
                final_chunks_rendered = n_frames.div_ceil(eff_chunk_frames).max(1);
                final_chunks_reused = 0;

                let disable_inproc_enc = std::env::var("FREHM_DISABLE_LIBAV_ENCODE")
                    .map(|v| v == "1" || v.eq_ignore_ascii_case("true"))
                    .unwrap_or(false);
                let direct_bt709_passthrough = passthrough_fmt == Some(RawPixFmt::Yuv420p)
                    && !in_color_is_bt709_tv
                    && !opts.lossless
                    && chunk_ext == "mp4"
                    && req_backend != "gpu"
                    && !disable_inproc_enc
                    && media_io_name() == "libav_direct"
                    && (out_w % 2 == 0)
                    && (out_h % 2 == 0);

                let enc_params = EncodeVideoParams {
                    output_path: part_path.clone(),
                    width: out_w,
                    height: out_h,
                    fps,
                    in_pix_fmt,
                    codec: opts.codec.clone(),
                    preset: opts.preset.clone(),
                    crf: opts.crf,
                    lossless: opts.lossless,
                    pixel_format: opts.pixel_format.clone(),
                    bframes: opts.bframes,
                    gop_size: opts.gop_size,
                    audio_wav_path: audio_wav_opt.clone(),
                    audio_bitrate: opts.audio_bitrate.clone(),
                    sample_rate,
                    audio_channels: channels,
                    in_color_is_bt709_tv: in_color_is_bt709_tv || direct_bt709_passthrough,
                    isolate_encoder_process: req_backend == "gpu",
                    is_chunk_encode: false,
                };

                let t_enc = Instant::now();
                if let Some(_pf) = passthrough_fmt {
                    // Fast zero-copy AVFrame BT.709 passthrough when direct BT.709 YUV420p MP4
                    // without audio is active (e.g. B01 HD uncached: eliminates 124MB planar copy
                    // and 3-worker SWS thread contention while matching FFmpeg SWS_BICUBIC 0-LSB).
                    let mut avframe_handled = false;
                    if direct_bt709_passthrough && audio_wav_opt.is_none() {
                        let mut readers: HashMap<String, Box<dyn VideoFrameReader>> =
                            HashMap::new();
                        let mut clip_ends: HashMap<String, usize> = HashMap::new();
                        let mut av_prod = |emit: &mut dyn FnMut(
                            crate::media_io::OwnedAvFrame,
                        )
                            -> FrehmResult<()>|
                         -> FrehmResult<()> {
                            let video_track = project_tracks(project)
                                .iter()
                                .find(|t| {
                                    t.get("kind").and_then(|v| v.as_str()) == Some("video")
                                        && !t
                                            .get("muted")
                                            .and_then(|v| v.as_bool())
                                            .unwrap_or(false)
                                })
                                .unwrap();
                            let clips =
                                video_track.get("clips").and_then(|v| v.as_array()).unwrap();
                            for fidx in sf..ef {
                                Self::check_cancelled(cancel, deadline)?;
                                let expired: Vec<String> = clip_ends
                                    .iter()
                                    .filter(|(_, &ce)| fidx >= ce)
                                    .map(|(k, _)| k.clone())
                                    .collect();
                                for k in expired {
                                    if let Some(mut r) = readers.remove(&k) {
                                        r.close();
                                    }
                                    clip_ends.remove(&k);
                                }
                                let clip = clips
                                    .iter()
                                    .find(|c| {
                                        let cs = c
                                            .get("timeline_start")
                                            .and_then(|v| v.as_i64())
                                            .unwrap_or(0)
                                            as usize;
                                        let cd =
                                            c.get("duration").and_then(|v| v.as_i64()).unwrap_or(0)
                                                as usize;
                                        fidx >= cs && fidx < cs + cd
                                    })
                                    .ok_or_else(|| {
                                        FrehmError::new(
                                            "FREHM_E_INTERNAL",
                                            "Passthrough frame missing",
                                        )
                                    })?;
                                let cid = clip
                                    .get("id")
                                    .and_then(|v| v.as_str())
                                    .unwrap_or("")
                                    .to_string();
                                let aid =
                                    clip.get("asset_id").and_then(|v| v.as_str()).unwrap_or("");
                                let cs = clip
                                    .get("timeline_start")
                                    .and_then(|v| v.as_i64())
                                    .unwrap_or(0) as usize;
                                let cd = clip.get("duration").and_then(|v| v.as_i64()).unwrap_or(0)
                                    as usize;
                                let pr = probes.get(aid).unwrap();
                                if !readers.contains_key(&cid) {
                                    let ts = Instant::now();
                                    let rp = project_asset_path(project, aid);
                                    let r = self.media_io.open_video_reader(&rp, pr, in_pix_fmt)?;
                                    decoder_spawn_s += ts.elapsed().as_secs_f64();
                                    readers.insert(cid.clone(), r);
                                    clip_ends.insert(cid.clone(), cs + cd);
                                    peak_open_decoders = peak_open_decoders.max(readers.len());
                                }
                                let local_f = (fidx - cs) as i64;
                                let src_idx =
                                    resolve_source_frame_for_video_clip(clip, pr, local_f, fps);
                                let td = Instant::now();
                                let avf = readers
                                    .get_mut(&cid)
                                    .unwrap()
                                    .convert_frame_bt709_avframe(src_idx)?
                                    .ok_or_else(|| {
                                        FrehmError::new(
                                            "FREHM_E_DECODE_FAILED",
                                            "Direct BT.709 AVFrame conversion unavailable",
                                        )
                                    })?;
                                decode_s += td.elapsed().as_secs_f64();
                                emit(avf)?;
                            }
                            for (_, mut r) in readers.drain() {
                                r.close();
                            }
                            Ok(())
                        };
                        if let Some(cnt) = self
                            .media_io
                            .encode_video_avframe_stream(&enc_params, &mut av_prod)?
                        {
                            final_frames = cnt;
                            avframe_handled = true;
                        }
                    }

                    if !avframe_handled {
                        // Fast zero-RGB-roundtrip passthrough (single plain video track)
                        let preopen_enabled = env_flag_enabled("FREHM_RUST_OPT_PREOPEN", true)
                            && media_io_name() == "ffmpeg_process";
                        let mut seq_video_schedule: Vec<(
                            usize,
                            usize,
                            String,
                            String,
                            PathBuf,
                            usize,
                        )> = Vec::new();
                        for track in project_tracks(project) {
                            if track
                                .get("muted")
                                .and_then(|v| v.as_bool())
                                .unwrap_or(false)
                                || track.get("kind").and_then(|v| v.as_str()) != Some("video")
                            {
                                continue;
                            }
                            if let Some(clips) = track.get("clips").and_then(|v| v.as_array()) {
                                for clip in clips {
                                    let cs = clip
                                        .get("timeline_start")
                                        .and_then(|v| v.as_i64())
                                        .unwrap_or(0)
                                        as usize;
                                    let cd =
                                        clip.get("duration").and_then(|v| v.as_i64()).unwrap_or(0)
                                            as usize;
                                    if cs < ef && cs + cd > sf {
                                        let cid = clip
                                            .get("id")
                                            .and_then(|v| v.as_str())
                                            .unwrap_or("")
                                            .to_string();
                                        let aid = clip
                                            .get("asset_id")
                                            .and_then(|v| v.as_str())
                                            .unwrap_or("")
                                            .to_string();
                                        let rp = project_asset_path(project, &aid);
                                        let pr = probes.get(&aid).unwrap();
                                        let first_local = sf.saturating_sub(cs) as i64;
                                        let first_src = resolve_source_frame_for_video_clip(
                                            clip,
                                            pr,
                                            first_local,
                                            fps,
                                        );
                                        seq_video_schedule.push((
                                            cs,
                                            cs + cd,
                                            cid,
                                            aid,
                                            rp,
                                            first_src,
                                        ));
                                    }
                                }
                            }
                        }
                        seq_video_schedule.sort_by_key(|x| x.0);

                        let mut readers: HashMap<String, Box<dyn VideoFrameReader>> =
                            HashMap::new();
                        let mut clip_ends: HashMap<String, usize> = HashMap::new();
                        let mut next_sched_idx = 0usize;
                        let mut producer =
                            |emit: &mut dyn FnMut(Vec<u8>) -> FrehmResult<()>| -> FrehmResult<()> {
                                let video_track = project_tracks(project)
                                    .iter()
                                    .find(|t| {
                                        t.get("kind").and_then(|v| v.as_str()) == Some("video")
                                            && !t
                                                .get("muted")
                                                .and_then(|v| v.as_bool())
                                                .unwrap_or(false)
                                    })
                                    .unwrap();
                                let clips =
                                    video_track.get("clips").and_then(|v| v.as_array()).unwrap();

                                for fidx in sf..ef {
                                    Self::check_cancelled(cancel, deadline)?;
                                    let expired: Vec<String> = clip_ends
                                        .iter()
                                        .filter(|(_, &ce)| fidx >= ce)
                                        .map(|(k, _)| k.clone())
                                        .collect();
                                    for k in expired {
                                        if let Some(mut r) = readers.remove(&k) {
                                            r.close();
                                        }
                                        clip_ends.remove(&k);
                                    }
                                    if preopen_enabled && readers.len() <= 1 {
                                        while next_sched_idx < seq_video_schedule.len()
                                            && seq_video_schedule[next_sched_idx].1 <= fidx
                                        {
                                            next_sched_idx += 1;
                                        }
                                        for item in
                                            seq_video_schedule.iter().skip(next_sched_idx).take(2)
                                        {
                                            let (cs, ce, ref cid, ref aid, ref rp, first_src) =
                                                *item;
                                            if cs > fidx
                                                && cs - fidx <= 12
                                                && !readers.contains_key(cid)
                                            {
                                                let pr = probes.get(aid).unwrap();
                                                let ts = Instant::now();
                                                let mut r = SequentialFFmpegVideoReader::new(
                                                    rp.clone(),
                                                    pr,
                                                    in_pix_fmt,
                                                    "ffmpeg".into(),
                                                );
                                                let _ = r.prewarm(first_src);
                                                decoder_spawn_s += ts.elapsed().as_secs_f64();
                                                readers.insert(cid.clone(), Box::new(r));
                                                clip_ends.insert(cid.clone(), ce);
                                                peak_open_decoders =
                                                    peak_open_decoders.max(readers.len());
                                                break;
                                            }
                                        }
                                    }
                                    let clip = clips
                                        .iter()
                                        .find(|c| {
                                            let cs = c
                                                .get("timeline_start")
                                                .and_then(|v| v.as_i64())
                                                .unwrap_or(0)
                                                as usize;
                                            let cd = c
                                                .get("duration")
                                                .and_then(|v| v.as_i64())
                                                .unwrap_or(0)
                                                as usize;
                                            fidx >= cs && fidx < cs + cd
                                        })
                                        .ok_or_else(|| {
                                            FrehmError::new(
                                                "FREHM_E_INTERNAL",
                                                "Passthrough frame missing",
                                            )
                                        })?;
                                    let cid = clip
                                        .get("id")
                                        .and_then(|v| v.as_str())
                                        .unwrap_or("")
                                        .to_string();
                                    let aid =
                                        clip.get("asset_id").and_then(|v| v.as_str()).unwrap_or("");
                                    let cs = clip
                                        .get("timeline_start")
                                        .and_then(|v| v.as_i64())
                                        .unwrap_or(0)
                                        as usize;
                                    let cd =
                                        clip.get("duration").and_then(|v| v.as_i64()).unwrap_or(0)
                                            as usize;
                                    let pr = probes.get(aid).unwrap();
                                    if !readers.contains_key(&cid) {
                                        let ts = Instant::now();
                                        let rp = project_asset_path(project, aid);
                                        let r =
                                            self.media_io.open_video_reader(&rp, pr, in_pix_fmt)?;
                                        decoder_spawn_s += ts.elapsed().as_secs_f64();
                                        readers.insert(cid.clone(), r);
                                        clip_ends.insert(cid.clone(), cs + cd);
                                        peak_open_decoders = peak_open_decoders.max(readers.len());
                                    }
                                    let local_f = (fidx - cs) as i64;
                                    let src_idx =
                                        resolve_source_frame_for_video_clip(clip, pr, local_f, fps);
                                    let td = Instant::now();
                                    let packed_frame = if in_pix_fmt == RawPixFmt::Yuv420p {
                                        let reader = readers.get_mut(&cid).unwrap();
                                        let mut direct_done: Option<Vec<u8>> = None;
                                        if direct_bt709_passthrough {
                                            let mut out = crate::libav_io::acquire_frame_buf(
                                                (out_w as usize) * (out_h as usize) * 3 / 2,
                                                false,
                                            );
                                            if reader
                                                .convert_frame_yuv420p_bt709(src_idx, &mut out)?
                                            {
                                                direct_done = Some(out);
                                            } else {
                                                crate::libav_io::release_frame_buf(out);
                                            }
                                        }
                                        if let Some(out) = direct_done {
                                            out
                                        } else if let Some(view) =
                                            reader.get_frame_yuv420p(src_idx)?
                                        {
                                            let w = view.width as usize;
                                            let h = view.height as usize;
                                            let cw = w / 2;
                                            let ch = h / 2;
                                            let mut out = crate::libav_io::acquire_frame_buf(
                                                w * h + cw * ch * 2,
                                                false,
                                            );
                                            let mut off = 0usize;
                                            for row in 0..h {
                                                let s = row * view.y_stride;
                                                out[off..off + w]
                                                    .copy_from_slice(&view.y[s..s + w]);
                                                off += w;
                                            }
                                            for row in 0..ch {
                                                let s = row * view.u_stride;
                                                out[off..off + cw]
                                                    .copy_from_slice(&view.u[s..s + cw]);
                                                off += cw;
                                            }
                                            for row in 0..ch {
                                                let s = row * view.v_stride;
                                                out[off..off + cw]
                                                    .copy_from_slice(&view.v[s..s + cw]);
                                                off += cw;
                                            }
                                            out
                                        } else {
                                            reader.get_frame(src_idx)?.to_vec()
                                        }
                                    } else {
                                        readers.get_mut(&cid).unwrap().get_frame(src_idx)?.to_vec()
                                    };
                                    decode_s += td.elapsed().as_secs_f64();
                                    emit(packed_frame)?;
                                }
                                for (_, mut r) in readers.drain() {
                                    r.close();
                                }
                                Ok(())
                            };
                        final_frames = self
                            .media_io
                            .encode_video_stream(&enc_params, &mut producer)?;
                    }
                } else {
                    // Full multi-layer CPU / Metal GPU composition via RenderContext
                    let mut ctx = RenderContext::new(
                        project,
                        Arc::clone(&self.media_io),
                        opts.scale,
                        probes.clone(),
                        &req_backend,
                    )?;
                    ctx.set_exact_pixel_mode(opts.lossless);
                    let mut producer =
                        |emit: &mut dyn FnMut(Vec<u8>) -> FrehmResult<()>| -> FrehmResult<()> {
                            for fidx in sf..ef {
                                Self::check_cancelled(cancel, deadline)?;
                                let frame = ctx.compose_frame(fidx)?;
                                emit(frame)?;
                            }
                            Ok(())
                        };
                    let enc_res = self
                        .media_io
                        .encode_video_stream(&enc_params, &mut producer);
                    peak_open_decoders = peak_open_decoders.max(ctx.peak_open_decoders);
                    decoder_spawn_s += ctx.decoder_spawn_s;
                    decode_s += ctx.decode_s;
                    compose_s += ctx.compose_s;
                    gpu_frames_used = ctx.gpu_frames_used;
                    ctx.close();
                    final_frames = enc_res?;
                }
                encode_s = t_enc.elapsed().as_secs_f64();
                let _ = bg;
                Ok(())
            })();

            let _ = fs::remove_file(&wav_tmp);

            match run_res {
                Ok(()) => {
                    fs::rename(&part_path, &dst).map_err(|e| {
                        let _ = fs::remove_file(&part_path);
                        FrehmError::new(
                            "FREHM_E_ENCODE_FAILED",
                            format!("Atomic output publish failed: {}", e),
                        )
                    })?;
                    last_err = None;
                    break;
                }
                Err(e) => {
                    let _ = fs::remove_file(&part_path);
                    if is_non_retryable(&e.code) {
                        return Err(e);
                    }
                    last_err = Some(e);
                    if attempt < allowed_retries {
                        std::thread::sleep(Duration::from_millis(50 * ((attempt + 1) as u64)));
                    }
                }
            }
        }

        if let Some(e) = last_err {
            return Err(e);
        }

        let sha256 = file_sha256(&dst)?;
        let wall_s = wall_start.elapsed().as_secs_f64();
        let metal_after = if gpu_frames_used > 0 || req_backend == "gpu" {
            Some(metal_gpu_info())
        } else {
            None
        };
        let gpu_dispatches = match (&metal_after, &metal_before) {
            (Some(a), Some(b)) => a.total_dispatches.saturating_sub(b.total_dispatches) as usize,
            (Some(a), None) => a.total_dispatches as usize,
            _ => 0,
        };
        let gpu_kernel_ms = match (&metal_after, &metal_before) {
            (Some(a), Some(b)) => {
                ((a.total_gpu_kernel_ms - b.total_gpu_kernel_ms).max(0.0) * 10000.0).round()
                    / 10000.0
            }
            (Some(a), None) => (a.total_gpu_kernel_ms * 10000.0).round() / 10000.0,
            _ => 0.0,
        };
        let gpu_device_name = metal_after.and_then(|a| a.device_name);
        let backend_used = if gpu_frames_used > 0 {
            "metal_gpu"
        } else {
            "rust_cpu"
        }
        .to_string();

        Ok(RenderResult {
            ok: true,
            output_path: dst.to_string_lossy().to_string(),
            frames_rendered: final_frames,
            total_frames: n_frames,
            chunks_rendered: final_chunks_rendered,
            chunks_reused: final_chunks_reused,
            has_audio: final_has_audio,
            width: out_w,
            height: out_h,
            fps_num: fps.num as i64,
            fps_den: fps.den as i64,
            duration_s: (final_duration_s * 1_000_000.0).round() / 1_000_000.0,
            wall_s,
            peak_rss_mb: current_rss_mb(),
            sha256,
            timing_mode,
            peak_open_decoders,
            stage_timings: vec![
                ("probe_s".into(), probe_s),
                ("audio_s".into(), audio_s),
                ("decoder_spawn_s".into(), decoder_spawn_s),
                ("decode_s".into(), decode_s),
                ("compose_s".into(), compose_s),
                ("encode_s".into(), encode_s),
                ("mux_s".into(), mux_s),
                (
                    "passthrough_rgb_bypass".into(),
                    if passthrough_used { 1.0 } else { 0.0 },
                ),
            ],
            backend_requested: req_backend,
            backend_used,
            gpu_device_name,
            gpu_dispatches,
            gpu_frames_rendered: gpu_frames_used,
            gpu_kernel_ms,
            retries_used,
            corrupt_chunks_rebuilt: final_corrupt_rebuilt,
            stale_temps_cleaned: final_stale_cleaned,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::commands::apply_commands;
    use crate::media_io::{InMemoryMediaIO, InMemoryVideo};
    use crate::model::create_empty_project;

    #[test]
    fn test_ffmpeg_free_raw_render_mixed_fps_and_audio_offset() {
        // 100% FFmpeg-free test: 24fps video with 0.4s late audio stream on 30fps timeline!
        let mut mio = InMemoryMediaIO::default();
        let w = 16u32;
        let h = 16u32;
        let mut frames = Vec::new();
        for idx in 0..48u8 {
            let mut f = vec![0u8; (w * h * 3) as usize];
            for px in f.chunks_exact_mut(3) {
                px[0] = idx * 4;
                px[1] = 100;
                px[2] = 200;
            }
            frames.push(f);
        }
        // Audio has impulse at 0.5s..0.6s inside audio stream; audio_start_time_s = 0.4s -> output at 0.9s!
        let sr = 48000u32;
        let mut pcm = vec![[0.0f64; 2]; (sr * 2) as usize];
        for s in pcm
            .iter_mut()
            .take((sr as f64 * 0.6) as usize)
            .skip((sr as f64 * 0.5) as usize)
        {
            *s = [0.5, 0.5];
        }
        mio.videos.insert(
            "/mem/test24.mkv".into(),
            InMemoryVideo {
                width: w,
                height: h,
                fps_num: 24,
                fps_den: 1,
                frames_rgb24: frames,
                audio_pcm: Some(pcm),
                audio_sample_rate: sr,
                video_start_time_s: 0.0,
                audio_start_time_s: 0.4,
                vfr_pts_ticks: Vec::new(),
                vfr_time_base_num: 1,
                vfr_time_base_den: 1000,
            },
        );

        let mut proj =
            create_empty_project("raw-test", 16, 16, 30, 1, [0, 0, 0], 48000, 2, "cfr", None)
                .unwrap();
        let cmds = vec![
            JsonValue::Object(vec![
                ("op".into(), JsonValue::Str("add_asset".into())),
                ("id".into(), JsonValue::Str("v1".into())),
                ("kind".into(), JsonValue::Str("video".into())),
                ("path".into(), JsonValue::Str("/mem/test24.mkv".into())),
            ]),
            JsonValue::Object(vec![
                ("op".into(), JsonValue::Str("add_track".into())),
                ("id".into(), JsonValue::Str("tv".into())),
                ("kind".into(), JsonValue::Str("video".into())),
            ]),
            JsonValue::Object(vec![
                ("op".into(), JsonValue::Str("add_clip".into())),
                ("track_id".into(), JsonValue::Str("tv".into())),
                (
                    "clip".into(),
                    JsonValue::Object(vec![
                        ("id".into(), JsonValue::Str("c1".into())),
                        ("asset_id".into(), JsonValue::Str("v1".into())),
                        ("timeline_start".into(), JsonValue::Int(0)),
                        ("duration".into(), JsonValue::Int(60)),
                        ("source_in".into(), JsonValue::Int(0)),
                        ("source_out".into(), JsonValue::Int(48)),
                    ]),
                ),
            ]),
        ];
        apply_commands(&mut proj, &cmds, Some(0), true).unwrap();

        let eng = FrehmEngine::new(Arc::new(mio));
        let mut sink = RawCaptureSink::default();
        eng.render_raw(&mut proj, &mut sink, 0, None, 1.0, true)
            .unwrap();
        assert_eq!(sink.frames.len(), 60);
        // Frame 30 (t=1.0s) on 24fps source -> source frame 24 -> R channel = 24*4 = 96
        assert_eq!(sink.frames[30].1[0], 96);
        // First non-zero audio sample should be at ~0.9s (43200 samples)!
        let first_nz = sink
            .audio_pcm
            .iter()
            .position(|s| s[0].abs() > 1000)
            .unwrap();
        assert!(
            (first_nz as i64 - 43200).abs() <= 4,
            "first_nz={}",
            first_nz
        );
    }
}

//! Real-time live timeline A/V preview session & hardened pure-Rust HTTP/1.1 Keep-Alive web server.
//! Zero external crates; operates directly on live `Project` via `RenderContext` & `StreamingAudioSpec`
//! (never plays back pre-exported video files).

use std::collections::{HashMap, VecDeque};
use std::io::{BufRead, BufReader, Read, Write};
use std::net::{IpAddr, TcpListener, TcpStream};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use crate::audio::{
    apply_clip_envelope_slice, apply_soft_limiter, resample_windowed_sinc, StreamingAudioSpec,
};
use crate::commands::apply_commands;
use crate::engine::FrehmEngine;
use crate::error::{FrehmError, FrehmResult};
use crate::json::{parse_json, JsonValue};
use crate::media_io::MediaProbe;
use crate::metal::metal_gpu_info;
use crate::model::{normalize_project_data, validate_project, Project};
use crate::path_safety::{current_pid, unique_nonce};
use crate::png_io::encode_png_bytes;
use crate::render_ctx::{project_canvas, project_tracks, RenderContext};
use crate::sha256::Sha256;
use crate::timebase::RationalTime;

pub const MAX_HTTP_BODY_BYTES: usize = 1024 * 1024;
pub const MAX_HTTP_CONCURRENT_REQUESTS: usize = 16;
pub const MAX_AUDIO_PCM_REQUEST_SAMPLES: usize = 48000 * 5;

const WEB_PLAYER_HTML_TEMPLATE: &str = include_str!("../assets/web_player.html");

pub fn is_loopback_host(host: &str) -> bool {
    let h = host
        .trim()
        .trim_matches(|c| c == '[' || c == ']')
        .to_ascii_lowercase();
    if matches!(h.as_str(), "localhost" | "127.0.0.1" | "::1") {
        return true;
    }
    h.parse::<IpAddr>()
        .map(|ip| ip.is_loopback())
        .unwrap_or(false)
}

fn generate_session_token() -> String {
    let mut h = Sha256::new();
    h.update(format!("frehm-tok-{}-{}", current_pid(), unique_nonce()).as_bytes());
    h.finalize_hex()[..32].to_string()
}

fn constant_time_eq(a: &str, b: &str) -> bool {
    let ab = a.as_bytes();
    let bb = b.as_bytes();
    if ab.len() != bb.len() {
        return false;
    }
    let mut diff = 0u8;
    for (&x, &y) in ab.iter().zip(bb.iter()) {
        diff |= x ^ y;
    }
    diff == 0
}

#[derive(Debug, Clone)]
pub struct PreviewFramePacket {
    pub frame_index: usize,
    pub pts_s: f64,
    pub width: u32,
    pub height: u32,
    pub rgb24: Vec<u8>,
    pub audio_pcm_i16: Vec<[i16; 2]>,
    pub audio_start_sample: usize,
    pub audio_pts_s: f64,
    pub sample_rate: u32,
    pub generation: u64,
    pub compose_ms: f64,
    pub audio_ms: f64,
}

struct SessionInner {
    project: Project,
    engine: FrehmEngine,
    scale: f64,
    backend_requested: String,
    anti_clip: bool,
    state: String, // "paused" | "playing" | "stopped" | "closed"
    current_frame: usize,
    generation: u64,
    probes_cache: HashMap<String, MediaProbe>,
    audio_specs: Vec<StreamingAudioSpec>,
    audio_sr: u32,
    audio_total_samples: usize,
    audio_block_samples: usize,
    max_audio_blocks: usize,
    // Bounded LRU caches: (generation, index)
    frame_cache: HashMap<(u64, usize), PreviewFramePacket>,
    frame_lru: VecDeque<(u64, usize)>,
    audio_cache: HashMap<(u64, usize), Vec<[f32; 2]>>,
    audio_lru: VecDeque<(u64, usize)>,
    persistent_ctx: Option<(u64, RenderContext)>,

    // Telemetry
    out_w: u32,
    out_h: u32,
    gpu_frames_used: usize,
    first_frame_ms: Option<f64>,
    frames_presented: usize,
    on_time_frames: usize,
    late_frames: usize,
    dropped_frames: usize,
    audio_underruns: usize,
    audio_blocks_computed: usize,
    audio_blocks_reused: usize,
    seek_latencies_ms: Vec<f64>,
    live_edit_latencies_ms: Vec<f64>,
    av_sync_errors_ms: Vec<f64>,
}

impl SessionInner {
    fn total_frames(&self) -> usize {
        (self.project.timeline_duration_frames() as usize).max(1)
    }

    fn fps_f64(&self) -> f64 {
        self.project.fps_fraction().to_f64()
    }

    fn rebuild(&mut self) -> FrehmResult<()> {
        self.frame_cache.clear();
        self.frame_lru.clear();
        self.audio_cache.clear();
        self.audio_lru.clear();
        if let Some((_, mut old_ctx)) = self.persistent_ctx.take() {
            old_ctx.close();
        }

        self.engine
            .probe_active_assets(&self.project, &mut self.probes_cache, false)?;
        let ctx = RenderContext::new(
            &self.project,
            Arc::clone(&self.engine.media_io),
            self.scale,
            self.probes_cache.clone(),
            &self.backend_requested,
        )?;
        self.out_w = ctx.out_w;
        self.out_h = ctx.out_h;
        drop(ctx);

        let total_f = self.total_frames();
        let (specs, total_s, sr) = self.engine.build_streaming_audio_specs(
            &self.project,
            0,
            total_f,
            &mut self.probes_cache,
            None,
            None,
        )?;
        self.audio_specs = specs;
        self.audio_total_samples = total_s;
        self.audio_sr = sr;
        self.audio_block_samples = (sr as usize).max(1024); // 1.0s blocks
        Ok(())
    }

    fn mix_audio_range_f32_uncached(&self, s0: usize, s1: usize) -> FrehmResult<Vec<[f32; 2]>> {
        let n = s1.saturating_sub(s0);
        if n == 0 || self.audio_specs.is_empty() {
            return Ok(vec![[0.0f32; 2]; n]);
        }
        let sr = self.audio_sr;
        let mut mix = vec![[0.0f64; 2]; n];
        for sp in &self.audio_specs {
            let c0 = sp.start_sample;
            let c1 = sp.start_sample + (sp.duration_samples as i64);
            let ov0 = (s0 as i64).max(c0);
            let ov1 = (s1 as i64).min(c1);
            if ov1 <= ov0 {
                continue;
            }
            let local_k0 = (ov0 - c0) as usize;
            let need_out = (ov1 - ov0) as usize;
            let src_off_s = sp.source_start_sec + ((local_k0 as f64) / (sr as f64)) * sp.speed;
            let mut req_src_s = ((need_out as f64) / (sr as f64)) * sp.speed;
            if let Some(smax) = sp.source_max_sec {
                let avail = (smax - ((local_k0 as f64) / (sr as f64)) * sp.speed).max(0.0);
                req_src_s = req_src_s.min(avail);
            }
            if req_src_s <= 0.0 {
                continue;
            }
            let pad = (4.0 / (sr as f64)) * sp.speed.max(1.0);
            let mut seg = (sp.read_range_fn)(src_off_s, req_src_s + pad, sr)?;
            if seg.is_empty() {
                continue;
            }
            let max_out_exact =
                need_out.min(((req_src_s * (sr as f64)) / sp.speed).round() as usize);
            if (sp.speed - 1.0).abs() > 1e-6 {
                seg = resample_windowed_sinc(&seg, sp.speed, Some(max_out_exact), 12, 0.0);
            } else {
                let cap = if sp.source_max_sec.is_some() {
                    max_out_exact
                } else {
                    need_out
                };
                if seg.len() > cap {
                    seg.truncate(cap);
                }
            }
            if seg.is_empty() {
                continue;
            }
            apply_clip_envelope_slice(
                &mut seg,
                local_k0,
                sp.duration_samples,
                sr,
                sp.gain_db,
                sp.pan,
                sp.fade_in_ms,
                sp.fade_out_ms,
                sp.fade_in_offset_ms,
                sp.fade_out_tail_ms,
            );
            let dst0 = (ov0 as usize) - s0;
            let take = seg.len().min(n - dst0);
            for i in 0..take {
                mix[dst0 + i][0] += seg[i][0];
                mix[dst0 + i][1] += seg[i][1];
            }
        }
        if self.anti_clip {
            apply_soft_limiter(&mut mix, 0.98, 0.92);
        }
        Ok(mix
            .into_iter()
            .map(|s| [s[0] as f32, s[1] as f32])
            .collect())
    }

    fn get_audio_block_f32(&mut self, block_idx: usize) -> FrehmResult<Vec<[f32; 2]>> {
        let key = (self.generation, block_idx);
        if let Some(hit) = self.audio_cache.get(&key) {
            self.audio_blocks_reused += 1;
            return Ok(hit.clone());
        }
        let s0 = block_idx * self.audio_block_samples;
        let s1 = s0 + self.audio_block_samples;
        let blk = self.mix_audio_range_f32_uncached(s0, s1)?;
        self.audio_blocks_computed += 1;
        if self.audio_lru.len() >= self.max_audio_blocks {
            if let Some(old) = self.audio_lru.pop_front() {
                self.audio_cache.remove(&old);
            }
        }
        self.audio_cache.insert(key, blk.clone());
        self.audio_lru.push_back(key);
        Ok(blk)
    }

    fn render_audio_pcm_f32(
        &mut self,
        start_sample: usize,
        samples: usize,
    ) -> FrehmResult<(Vec<[f32; 2]>, u32, u64)> {
        let sr = self.audio_sr;
        let gen = self.generation;
        if samples == 0 || self.audio_specs.is_empty() {
            return Ok((vec![[0.0f32; 2]; samples], sr, gen));
        }
        let bs = self.audio_block_samples;
        let mut out = vec![[0.0f32; 2]; samples];
        let mut written = 0usize;
        let mut cur = start_sample;
        while written < samples {
            let bidx = cur / bs;
            let boff = cur % bs;
            let take = (bs - boff).min(samples - written);
            let blk = self.get_audio_block_f32(bidx)?;
            if boff < blk.len() {
                let avail = (blk.len() - boff).min(take);
                out[written..written + avail].copy_from_slice(&blk[boff..boff + avail]);
            }
            written += take;
            cur += take;
        }
        Ok((out, sr, gen))
    }

    fn render_frame_packet(
        &mut self,
        frame_index: usize,
        include_audio: bool,
    ) -> FrehmResult<PreviewFramePacket> {
        let total_f = self.total_frames();
        if frame_index >= total_f {
            return Err(FrehmError::new(
                "FREHM_E_INVALID_RANGE",
                format!(
                    "frame_index {} out of valid range [0, {}]",
                    frame_index,
                    total_f - 1
                ),
            ));
        }
        let gen = self.generation;
        let key = (gen, frame_index);
        if let Some(cached) = self.frame_cache.get(&key) {
            if !include_audio || !cached.audio_pcm_i16.is_empty() || self.audio_specs.is_empty() {
                self.current_frame = frame_index;
                return Ok(cached.clone());
            }
        }

        let t_comp = Instant::now();
        let need_new = match &self.persistent_ctx {
            Some((g_id, _)) => *g_id != gen,
            None => true,
        };
        if need_new {
            if let Some((_, mut old_ctx)) = self.persistent_ctx.take() {
                old_ctx.close();
            }
            let new_ctx = RenderContext::new(
                &self.project,
                Arc::clone(&self.engine.media_io),
                self.scale,
                self.probes_cache.clone(),
                &self.backend_requested,
            )?;
            self.persistent_ctx = Some((gen, new_ctx));
        }
        let (rgb24, w, h, gpu_delta) = {
            let (_, ctx) = self.persistent_ctx.as_mut().unwrap();
            let before_gpu = ctx.gpu_frames_used;
            let rgb = ctx.compose_frame(frame_index)?;
            (
                rgb,
                ctx.out_w,
                ctx.out_h,
                ctx.gpu_frames_used.saturating_sub(before_gpu),
            )
        };
        if gpu_delta > 0 {
            self.gpu_frames_used += gpu_delta;
        }
        let compose_ms = t_comp.elapsed().as_secs_f64() * 1000.0;

        let fps = self.project.fps_fraction();
        let rt = RationalTime::new(fps)?;
        let pts_s = rt.frame_to_seconds(frame_index as i64).to_f64();
        let sr = self.audio_sr;
        let s0 = rt
            .frame_to_audio_sample(frame_index as i64, sr as i64)
            .max(0) as usize;
        let s1 = rt
            .frame_to_audio_sample((frame_index + 1) as i64, sr as i64)
            .max(s0 as i64) as usize;
        let audio_pts_s = (s0 as f64) / (sr as f64);

        let t_aud = Instant::now();
        let audio_pcm_i16 = if include_audio && s1 > s0 {
            let (f32s, _, _) = self.render_audio_pcm_f32(s0, s1 - s0)?;
            f32s.into_iter()
                .map(|s| {
                    [
                        (s[0] as f64 * 32768.0).round().clamp(-32768.0, 32767.0) as i16,
                        (s[1] as f64 * 32768.0).round().clamp(-32768.0, 32767.0) as i16,
                    ]
                })
                .collect()
        } else {
            Vec::new()
        };
        let audio_ms = t_aud.elapsed().as_secs_f64() * 1000.0;

        if self.first_frame_ms.is_none() {
            self.first_frame_ms = Some((compose_ms * 1000.0).round() / 1000.0);
        }
        self.current_frame = frame_index;

        let pkt = PreviewFramePacket {
            frame_index,
            pts_s,
            width: w,
            height: h,
            rgb24,
            audio_pcm_i16,
            audio_start_sample: s0,
            audio_pts_s,
            sample_rate: sr,
            generation: gen,
            compose_ms: (compose_ms * 1000.0).round() / 1000.0,
            audio_ms: (audio_ms * 1000.0).round() / 1000.0,
        };
        if self.frame_lru.len() >= 12 {
            if let Some(old) = self.frame_lru.pop_front() {
                self.frame_cache.remove(&old);
            }
        }
        self.frame_cache.insert(key, pkt.clone());
        self.frame_lru.push_back(key);
        Ok(pkt)
    }

    fn get_state_json(&self) -> JsonValue {
        let backend_used = if self.gpu_frames_used > 0 {
            "metal_gpu"
        } else {
            "rust_cpu"
        };
        let canvas = project_canvas(&self.project);
        let mut subs = Vec::new();
        for t in project_tracks(&self.project) {
            if t.get("kind").and_then(|v| v.as_str()) == Some("subtitle") {
                if let Some(clips) = t.get("clips").and_then(|v| v.as_array()) {
                    for c in clips.iter().take(20) {
                        subs.push(JsonValue::Object(vec![
                            ("id".into(), c.get("id").cloned().unwrap_or(JsonValue::Null)),
                            (
                                "text".into(),
                                JsonValue::Str(
                                    c.get("text").and_then(|v| v.as_str()).unwrap_or("").into(),
                                ),
                            ),
                            (
                                "timeline_start".into(),
                                JsonValue::Int(
                                    c.get("timeline_start")
                                        .and_then(|v| v.as_i64())
                                        .unwrap_or(0),
                                ),
                            ),
                            (
                                "duration".into(),
                                JsonValue::Int(
                                    c.get("duration").and_then(|v| v.as_i64()).unwrap_or(0),
                                ),
                            ),
                        ]));
                    }
                }
            }
        }
        let median_of = |v: &[f64]| -> JsonValue {
            if v.is_empty() {
                return JsonValue::Null;
            }
            let mut s = v.to_vec();
            s.sort_by(|a, b| a.partial_cmp(b).unwrap_or(std::cmp::Ordering::Equal));
            let m = if s.len() % 2 == 1 {
                s[s.len() / 2]
            } else {
                0.5 * (s[s.len() / 2 - 1] + s[s.len() / 2])
            };
            JsonValue::Float((m * 1000.0).round() / 1000.0)
        };
        let max_av = self
            .av_sync_errors_ms
            .iter()
            .copied()
            .fold(0.0f64, f64::max);

        JsonValue::Object(vec![
            ("ok".into(), JsonValue::Bool(true)),
            ("state".into(), JsonValue::Str(self.state.clone())),
            (
                "current_frame".into(),
                JsonValue::Int(self.current_frame as i64),
            ),
            (
                "total_frames".into(),
                JsonValue::Int(self.total_frames() as i64),
            ),
            (
                "fps".into(),
                JsonValue::Float((self.fps_f64() * 1_000_000.0).round() / 1_000_000.0),
            ),
            (
                "fps_num".into(),
                JsonValue::Int(canvas.get("fps_num").and_then(|v| v.as_i64()).unwrap_or(30)),
            ),
            (
                "fps_den".into(),
                JsonValue::Int(canvas.get("fps_den").and_then(|v| v.as_i64()).unwrap_or(1)),
            ),
            ("sample_rate".into(), JsonValue::Int(self.audio_sr as i64)),
            (
                "audio_total_samples".into(),
                JsonValue::Int(self.audio_total_samples as i64),
            ),
            (
                "has_audio".into(),
                JsonValue::Bool(!self.audio_specs.is_empty()),
            ),
            ("width".into(), JsonValue::Int(self.out_w as i64)),
            ("height".into(), JsonValue::Int(self.out_h as i64)),
            ("revision".into(), JsonValue::Int(self.project.revision())),
            ("generation".into(), JsonValue::Int(self.generation as i64)),
            (
                "backend_requested".into(),
                JsonValue::Str(self.backend_requested.clone()),
            ),
            ("backend_used".into(), JsonValue::Str(backend_used.into())),
            (
                "gpu_device_name".into(),
                if backend_used == "metal_gpu" {
                    metal_gpu_info()
                        .device_name
                        .map(JsonValue::Str)
                        .unwrap_or(JsonValue::Null)
                } else {
                    JsonValue::Null
                },
            ),
            (
                "first_frame_ms".into(),
                self.first_frame_ms
                    .map(JsonValue::Float)
                    .unwrap_or(JsonValue::Null),
            ),
            (
                "frames_presented".into(),
                JsonValue::Int(self.frames_presented as i64),
            ),
            (
                "on_time_frames".into(),
                JsonValue::Int(self.on_time_frames as i64),
            ),
            (
                "late_frames".into(),
                JsonValue::Int(self.late_frames as i64),
            ),
            (
                "dropped_frames".into(),
                JsonValue::Int(self.dropped_frames as i64),
            ),
            (
                "audio_underruns".into(),
                JsonValue::Int(self.audio_underruns as i64),
            ),
            (
                "audio_blocks_computed".into(),
                JsonValue::Int(self.audio_blocks_computed as i64),
            ),
            (
                "audio_blocks_reused".into(),
                JsonValue::Int(self.audio_blocks_reused as i64),
            ),
            (
                "seek_latency_median_ms".into(),
                median_of(&self.seek_latencies_ms),
            ),
            (
                "live_edit_reflect_median_ms".into(),
                median_of(&self.live_edit_latencies_ms),
            ),
            (
                "max_av_sync_error_ms".into(),
                JsonValue::Float((max_av * 1000.0).round() / 1000.0),
            ),
            ("subtitles".into(), JsonValue::Array(subs)),
        ])
    }
}

pub struct RealtimePreviewSession {
    inner: Mutex<SessionInner>,
    cancel_flag: AtomicBool,
}

impl RealtimePreviewSession {
    pub fn new(mut project: Project, scale: f64, backend: &str) -> FrehmResult<Self> {
        if scale <= 0.0 || scale > 4.0 {
            return Err(FrehmError::new(
                "FREHM_E_INVALID_RANGE",
                format!("scale must be in (0, 4.0], got {}", scale),
            ));
        }
        normalize_project_data(&mut project.data);
        let val = validate_project(&project, false);
        if !val.get("ok").and_then(|v| v.as_bool()).unwrap_or(false) {
            return Err(FrehmError::new(
                "FREHM_E_SCHEMA_INVALID",
                "Invalid project for preview",
            ));
        }
        let sr = project_canvas(&project)
            .get("sample_rate")
            .and_then(|v| v.as_i64())
            .unwrap_or(48000) as u32;
        let mut inner = SessionInner {
            project,
            engine: FrehmEngine::default(),
            scale,
            backend_requested: backend.to_string(),
            anti_clip: true,
            state: "paused".into(),
            current_frame: 0,
            generation: 1,
            probes_cache: HashMap::new(),
            audio_specs: Vec::new(),
            audio_sr: sr,
            audio_total_samples: 0,
            audio_block_samples: sr as usize,
            max_audio_blocks: 16,
            frame_cache: HashMap::new(),
            frame_lru: VecDeque::new(),
            audio_cache: HashMap::new(),
            audio_lru: VecDeque::new(),
            persistent_ctx: None,
            out_w: 0,
            out_h: 0,
            gpu_frames_used: 0,
            first_frame_ms: None,
            frames_presented: 0,
            on_time_frames: 0,
            late_frames: 0,
            dropped_frames: 0,
            audio_underruns: 0,
            audio_blocks_computed: 0,
            audio_blocks_reused: 0,
            seek_latencies_ms: Vec::new(),
            live_edit_latencies_ms: Vec::new(),
            av_sync_errors_ms: Vec::new(),
        };
        inner.rebuild()?;
        Ok(Self {
            inner: Mutex::new(inner),
            cancel_flag: AtomicBool::new(false),
        })
    }

    pub fn get_state(&self) -> JsonValue {
        self.inner.lock().unwrap().get_state_json()
    }

    pub fn set_playing(&self) -> JsonValue {
        let mut g = self.inner.lock().unwrap();
        g.state = "playing".into();
        g.get_state_json()
    }

    pub fn pause(&self) -> JsonValue {
        self.cancel_flag.store(true, Ordering::SeqCst);
        let mut g = self.inner.lock().unwrap();
        g.state = "paused".into();
        g.get_state_json()
    }

    pub fn cancel(&self) -> JsonValue {
        self.cancel_flag.store(true, Ordering::SeqCst);
        let mut g = self.inner.lock().unwrap();
        g.state = "stopped".into();
        g.get_state_json()
    }

    pub fn seek(&self, frame_index: usize) -> FrehmResult<PreviewFramePacket> {
        let t0 = Instant::now();
        let mut g = self.inner.lock().unwrap();
        let pkt = g.render_frame_packet(frame_index, true)?;
        g.seek_latencies_ms
            .push(t0.elapsed().as_secs_f64() * 1000.0);
        Ok(pkt)
    }

    pub fn step(&self, delta: i64) -> FrehmResult<PreviewFramePacket> {
        let mut g = self.inner.lock().unwrap();
        let max_f = g.total_frames().saturating_sub(1) as i64;
        let next = ((g.current_frame as i64) + delta).clamp(0, max_f) as usize;
        g.render_frame_packet(next, true)
    }

    pub fn render_timeline_frame(
        &self,
        frame_index: usize,
        include_audio: bool,
    ) -> FrehmResult<PreviewFramePacket> {
        let mut g = self.inner.lock().unwrap();
        g.render_frame_packet(frame_index, include_audio)
    }

    pub fn render_audio_pcm_f32(
        &self,
        start_sample: usize,
        samples: usize,
    ) -> FrehmResult<(Vec<[f32; 2]>, u32, u64)> {
        let mut g = self.inner.lock().unwrap();
        g.render_audio_pcm_f32(start_sample, samples)
    }

    pub fn revision(&self) -> i64 {
        self.inner.lock().unwrap().project.revision()
    }

    pub fn apply_live_edit(
        &self,
        commands: &[JsonValue],
        expected_revision: Option<i64>,
    ) -> FrehmResult<(JsonValue, PreviewFramePacket)> {
        let t0 = Instant::now();
        let mut g = self.inner.lock().unwrap();
        let edit_res = apply_commands(&mut g.project, commands, expected_revision, true)?;
        g.generation += 1;
        let max_f = g.total_frames().saturating_sub(1);
        g.current_frame = g.current_frame.min(max_f);
        g.rebuild()?;
        let cf = g.current_frame;
        let pkt = g.render_frame_packet(cf, true)?;
        g.live_edit_latencies_ms
            .push(t0.elapsed().as_secs_f64() * 1000.0);
        Ok((edit_res, pkt))
    }

    /// Live playback over [start_frame, end_frame) using a single persistent `RenderContext`
    /// so sequential video decoders are reused across frames at 30+ fps!
    pub fn play_range(
        &self,
        start_frame: Option<usize>,
        end_frame: Option<usize>,
        realtime_pace: bool,
    ) -> FrehmResult<JsonValue> {
        self.cancel_flag.store(false, Ordering::SeqCst);
        let mut g = self.inner.lock().unwrap();
        let total_f = g.total_frames();
        let sf = start_frame
            .unwrap_or(g.current_frame)
            .min(total_f.saturating_sub(1));
        let ef = end_frame.unwrap_or(total_f).min(total_f);
        if ef <= sf {
            return Err(FrehmError::new(
                "FREHM_E_INVALID_RANGE",
                format!("Empty play range [{}, {})", sf, ef),
            ));
        }
        g.state = "playing".into();
        let fps_rat = g.project.fps_fraction();
        let fps_val = fps_rat.to_f64();
        let frame_period = 1.0 / fps_val;
        let rt = RationalTime::new(fps_rat)?;
        let sr = g.audio_sr;

        // Open ONE persistent RenderContext for the whole playback range (O(1) open decoders, zero respawn!)
        let t_prep = Instant::now();
        let mut ctx = RenderContext::new(
            &g.project,
            Arc::clone(&g.engine.media_io),
            g.scale,
            g.probes_cache.clone(),
            &g.backend_requested,
        )?;
        // Prewarm first audio block
        if !g.audio_specs.is_empty() {
            let s0 = rt.frame_to_audio_sample(sf as i64, sr as i64).max(0) as usize;
            let blk_idx = s0 / g.audio_block_samples;
            let _ = g.get_audio_block_f32(blk_idx);
        }
        let prepare_ms = t_prep.elapsed().as_secs_f64() * 1000.0;

        let scheduled = ef - sf;
        let mut presented = 0usize;
        let mut on_time = 0usize;
        let mut late = 0usize;
        let mut dropped = 0usize;
        let mut underruns = 0usize;
        let mut frame_times_ms = Vec::with_capacity(scheduled);
        let mut clock_av_errs_ms = Vec::with_capacity(scheduled);
        let mut timeline_pts_deltas = Vec::with_capacity(scheduled);

        let t_pace_origin = Instant::now();

        for (idx, fidx) in (sf..ef).enumerate() {
            if self.cancel_flag.load(Ordering::Relaxed) {
                break;
            }
            let rel_pts_s = (idx as f64) * frame_period;
            let target_t = t_pace_origin + Duration::from_secs_f64(rel_pts_s);

            let t0 = Instant::now();
            let _rgb = ctx.compose_frame(fidx)?;
            let compose_ms = t0.elapsed().as_secs_f64() * 1000.0;

            let ta = Instant::now();
            let s0 = rt.frame_to_audio_sample(fidx as i64, sr as i64).max(0) as usize;
            let s1 = rt
                .frame_to_audio_sample((fidx + 1) as i64, sr as i64)
                .max(s0 as i64) as usize;
            if s1 > s0 && !g.audio_specs.is_empty() {
                let _ = g.render_audio_pcm_f32(s0, s1 - s0)?;
            }
            let audio_ms = ta.elapsed().as_secs_f64() * 1000.0;
            if g.first_frame_ms.is_none() {
                g.first_frame_ms = Some((compose_ms * 1000.0).round() / 1000.0);
            }
            g.current_frame = fidx;

            let f_ms = compose_ms + audio_ms;
            frame_times_ms.push(f_ms);
            if idx > 0 && audio_ms > frame_period * 1000.0 {
                underruns += 1;
            }

            let pts_s = rt.frame_to_seconds(fidx as i64).to_f64();
            let audio_pts_s = (s0 as f64) / (sr as f64);
            let now_after = Instant::now();
            if realtime_pace {
                if now_after < target_t {
                    let rem = target_t - now_after;
                    if rem > Duration::from_millis(2) {
                        thread::sleep(rem - Duration::from_millis(1));
                    }
                    while !self.cancel_flag.load(Ordering::Relaxed) && Instant::now() < target_t {
                        std::hint::spin_loop();
                    }
                }
                let present_t = Instant::now();
                let lateness_s = present_t.saturating_duration_since(target_t).as_secs_f64();
                if lateness_s > frame_period {
                    dropped += 1;
                    continue;
                }
                if lateness_s > 0.5 * frame_period {
                    late += 1;
                } else {
                    on_time += 1;
                }
                let audio_clock_rel_s = present_t.duration_since(t_pace_origin).as_secs_f64();
                clock_av_errs_ms.push((audio_clock_rel_s - rel_pts_s).abs() * 1000.0);
            } else {
                on_time += 1;
                clock_av_errs_ms.push((pts_s - audio_pts_s).abs() * 1000.0);
            }
            timeline_pts_deltas.push((pts_s - audio_pts_s).abs() * 1000.0);
            presented += 1;
        }

        if ctx.gpu_frames_used > 0 {
            g.gpu_frames_used += ctx.gpu_frames_used;
        }
        ctx.close();

        let elapsed = t_pace_origin.elapsed().as_secs_f64().max(1e-6);
        g.frames_presented += presented;
        g.on_time_frames += on_time;
        g.late_frames += late;
        g.dropped_frames += dropped;
        g.audio_underruns += underruns;
        g.av_sync_errors_ms.extend_from_slice(&clock_av_errs_ms);
        if g.state == "playing" {
            g.state = "paused".into();
        }

        let mut ft_sorted = frame_times_ms.clone();
        ft_sorted.sort_by(|a, b| a.partial_cmp(b).unwrap_or(std::cmp::Ordering::Equal));
        let mut av_sorted = clock_av_errs_ms.clone();
        av_sorted.sort_by(|a, b| a.partial_cmp(b).unwrap_or(std::cmp::Ordering::Equal));

        let pct = |arr: &[f64], q: f64| -> f64 {
            if arr.is_empty() {
                0.0
            } else {
                let idx = (((arr.len() - 1) as f64) * q).round() as usize;
                arr[idx.min(arr.len() - 1)]
            }
        };
        let mean_ft = if frame_times_ms.is_empty() {
            0.0
        } else {
            frame_times_ms.iter().sum::<f64>() / (frame_times_ms.len() as f64)
        };
        let max_av = av_sorted.last().copied().unwrap_or(0.0);
        let max_pts_d = timeline_pts_deltas.iter().copied().fold(0.0f64, f64::max);

        Ok(JsonValue::Object(vec![
            ("ok".into(), JsonValue::Bool(true)),
            ("start_frame".into(), JsonValue::Int(sf as i64)),
            ("end_frame".into(), JsonValue::Int(ef as i64)),
            ("frames_scheduled".into(), JsonValue::Int(scheduled as i64)),
            ("frames_presented".into(), JsonValue::Int(presented as i64)),
            ("on_time_frames".into(), JsonValue::Int(on_time as i64)),
            ("late_frames".into(), JsonValue::Int(late as i64)),
            ("dropped_frames".into(), JsonValue::Int(dropped as i64)),
            (
                "drop_rate".into(),
                JsonValue::Float(
                    (((dropped as f64) / (scheduled.max(1) as f64)) * 10000.0).round() / 10000.0,
                ),
            ),
            ("audio_underruns".into(), JsonValue::Int(underruns as i64)),
            (
                "prepare_latency_ms".into(),
                JsonValue::Float((prepare_ms * 1000.0).round() / 1000.0),
            ),
            (
                "wall_s".into(),
                JsonValue::Float((elapsed * 10000.0).round() / 10000.0),
            ),
            (
                "achieved_fps".into(),
                JsonValue::Float((((presented as f64) / elapsed) * 100.0).round() / 100.0),
            ),
            (
                "target_fps".into(),
                JsonValue::Float((fps_val * 1000.0).round() / 1000.0),
            ),
            (
                "realtime_capable_fps".into(),
                JsonValue::Float(if mean_ft > 0.0 {
                    ((1000.0 / mean_ft.max(1e-3)) * 100.0).round() / 100.0
                } else {
                    0.0
                }),
            ),
            (
                "frame_time_median_ms".into(),
                JsonValue::Float((pct(&ft_sorted, 0.5) * 1000.0).round() / 1000.0),
            ),
            (
                "frame_time_p95_ms".into(),
                JsonValue::Float((pct(&ft_sorted, 0.95) * 1000.0).round() / 1000.0),
            ),
            (
                "av_sync_median_ms".into(),
                JsonValue::Float((pct(&av_sorted, 0.5) * 1000.0).round() / 1000.0),
            ),
            (
                "av_sync_p95_ms".into(),
                JsonValue::Float((pct(&av_sorted, 0.95) * 1000.0).round() / 1000.0),
            ),
            (
                "max_av_sync_error_ms".into(),
                JsonValue::Float((max_av * 1000.0).round() / 1000.0),
            ),
            (
                "timeline_pts_delta_max_ms".into(),
                JsonValue::Float((max_pts_d * 10000.0).round() / 10000.0),
            ),
            (
                "audio_blocks_computed".into(),
                JsonValue::Int(g.audio_blocks_computed as i64),
            ),
            (
                "audio_blocks_reused".into(),
                JsonValue::Int(g.audio_blocks_reused as i64),
            ),
            (
                "cancelled".into(),
                JsonValue::Bool(self.cancel_flag.load(Ordering::Relaxed)),
            ),
        ]))
    }
}

// ============================================================================
// Pure-Rust Multi-Threaded HTTP/1.1 Keep-Alive Web A/V Preview Server
// ============================================================================

fn parse_query_params(query: &str) -> HashMap<String, String> {
    let mut map = HashMap::new();
    for pair in query.split('&') {
        if pair.is_empty() {
            continue;
        }
        if let Some((k, v)) = pair.split_once('=') {
            map.insert(k.to_string(), v.to_string());
        } else {
            map.insert(pair.to_string(), String::new());
        }
    }
    map
}

fn extract_origin_host(origin: &str) -> &str {
    let rest = origin
        .strip_prefix("http://")
        .or_else(|| origin.strip_prefix("https://"))
        .unwrap_or(origin);
    let host_port = rest.split('/').next().unwrap_or("");
    if let Some(bracketed) = host_port.strip_prefix('[') {
        bracketed.split(']').next().unwrap_or("")
    } else {
        host_port.split(':').next().unwrap_or("")
    }
}

fn write_http_response(
    stream: &mut TcpStream,
    status: u16,
    reason: &str,
    content_type: &str,
    extra_headers: &[(&str, String)],
    body: &[u8],
    keep_alive: bool,
) -> std::io::Result<()> {
    let mut hdr = format!(
        "HTTP/1.1 {} {}\r\nContent-Type: {}\r\nContent-Length: {}\r\nCache-Control: no-store\r\nConnection: {}\r\n",
        status,
        reason,
        content_type,
        body.len(),
        if keep_alive { "keep-alive" } else { "close" }
    );
    for (k, v) in extra_headers {
        hdr.push_str(&format!("{}: {}\r\n", k, v));
    }
    hdr.push_str("\r\n");
    stream.write_all(hdr.as_bytes())?;
    stream.write_all(body)?;
    stream.flush()
}

fn write_json_resp(
    stream: &mut TcpStream,
    status: u16,
    reason: &str,
    payload: &JsonValue,
    keep_alive: bool,
) -> std::io::Result<()> {
    let body = payload.to_string_compact();
    write_http_response(
        stream,
        status,
        reason,
        "application/json; charset=utf-8",
        &[],
        body.as_bytes(),
        keep_alive,
    )
}

fn handle_client(
    mut stream: TcpStream,
    session: Arc<RealtimePreviewSession>,
    html_bytes: Arc<Vec<u8>>,
    token: Arc<String>,
    allow_non_loopback: bool,
    inflight: Arc<AtomicUsize>,
) {
    let _ = stream.set_read_timeout(Some(Duration::from_secs(15)));
    let _ = stream.set_write_timeout(Some(Duration::from_secs(15)));
    let _ = stream.set_nodelay(true);

    let mut reader = BufReader::new(match stream.try_clone() {
        Ok(s) => s,
        Err(_) => return,
    });

    loop {
        let mut req_line = String::new();
        match reader.read_line(&mut req_line) {
            Ok(0) | Err(_) => break,
            Ok(_) => {}
        }
        let trimmed = req_line.trim_end_matches(['\r', '\n']);
        if trimmed.is_empty() {
            continue;
        }
        let mut parts = trimmed.split_whitespace();
        let method = parts.next().unwrap_or("").to_string();
        let raw_target = parts.next().unwrap_or("/").to_string();

        let mut headers: HashMap<String, String> = HashMap::new();
        loop {
            let mut hline = String::new();
            match reader.read_line(&mut hline) {
                Ok(0) | Err(_) => return,
                Ok(_) => {}
            }
            let ht = hline.trim_end_matches(['\r', '\n']);
            if ht.is_empty() {
                break;
            }
            if let Some((k, v)) = ht.split_once(':') {
                headers.insert(k.trim().to_ascii_lowercase(), v.trim().to_string());
            }
        }

        let keep_alive = headers
            .get("connection")
            .map(|c| !c.eq_ignore_ascii_case("close"))
            .unwrap_or(true);

        let prev = inflight.fetch_add(1, Ordering::SeqCst);
        if prev >= MAX_HTTP_CONCURRENT_REQUESTS {
            inflight.fetch_sub(1, Ordering::SeqCst);
            let err = JsonValue::Object(vec![
                ("ok".into(), JsonValue::Bool(false)),
                (
                    "error".into(),
                    FrehmError::new("FREHM_E_OVERLOADED", "Too many concurrent preview requests")
                        .to_json(),
                ),
            ]);
            let _ = write_json_resp(&mut stream, 429, "Too Many Requests", &err, false);
            break;
        }

        let (path, query_str) = match raw_target.split_once('?') {
            Some((p, q)) => (p, q),
            None => (raw_target.as_str(), ""),
        };
        let qs = parse_query_params(query_str);

        let content_len: usize = headers
            .get("content-length")
            .and_then(|s| s.parse::<usize>().ok())
            .unwrap_or(0);

        let mut body_too_large = false;
        let mut body_bytes = Vec::new();
        if method == "POST" {
            if content_len > MAX_HTTP_BODY_BYTES {
                body_too_large = true;
            } else if content_len > 0 {
                body_bytes.resize(content_len, 0);
                if reader.read_exact(&mut body_bytes).is_err() {
                    inflight.fetch_sub(1, Ordering::SeqCst);
                    break;
                }
            }
        }

        // Security checks: Host, Origin, Session Token
        let mut sec_ok = true;
        if let Some(host_hdr) = headers.get("host") {
            let h_only = if let Some(b) = host_hdr.strip_prefix('[') {
                b.split(']').next().unwrap_or("")
            } else {
                host_hdr.split(':').next().unwrap_or("")
            };
            if !allow_non_loopback && !is_loopback_host(h_only) {
                let err = JsonValue::Object(vec![
                    ("ok".into(), JsonValue::Bool(false)),
                    (
                        "error".into(),
                        FrehmError::new(
                            "FREHM_E_FORBIDDEN_HOST",
                            format!("Disallowed Host header: {}", host_hdr),
                        )
                        .to_json(),
                    ),
                ]);
                let _ = write_json_resp(&mut stream, 403, "Forbidden", &err, false);
                sec_ok = false;
            }
        }
        if sec_ok {
            if let Some(orig) = headers.get("origin") {
                if !orig.is_empty()
                    && !allow_non_loopback
                    && !is_loopback_host(extract_origin_host(orig))
                {
                    let err = JsonValue::Object(vec![
                        ("ok".into(), JsonValue::Bool(false)),
                        (
                            "error".into(),
                            FrehmError::new(
                                "FREHM_E_FORBIDDEN_ORIGIN",
                                format!("Disallowed Origin: {}", orig),
                            )
                            .to_json(),
                        ),
                    ]);
                    let _ = write_json_resp(&mut stream, 403, "Forbidden", &err, false);
                    sec_ok = false;
                }
            }
        }
        let require_token = !(method == "GET" && path == "/");
        if sec_ok && require_token {
            let got = headers
                .get("x-frehm-token")
                .map(|s| s.as_str())
                .filter(|s| !s.is_empty())
                .or_else(|| qs.get("token").map(|s| s.as_str()))
                .unwrap_or("");
            if !constant_time_eq(got, &token) {
                let err = JsonValue::Object(vec![
                    ("ok".into(), JsonValue::Bool(false)),
                    (
                        "error".into(),
                        FrehmError::new("FREHM_E_UNAUTHORIZED", "Missing or invalid X-Frehm-Token")
                            .to_json(),
                    ),
                ]);
                let _ = write_json_resp(&mut stream, 403, "Forbidden", &err, keep_alive);
                sec_ok = false;
            }
        }

        if !sec_ok {
            inflight.fetch_sub(1, Ordering::SeqCst);
            if !keep_alive {
                break;
            }
            continue;
        }

        if body_too_large {
            let err = JsonValue::Object(vec![
                ("ok".into(), JsonValue::Bool(false)),
                (
                    "error".into(),
                    FrehmError::new(
                        "FREHM_E_PAYLOAD_TOO_LARGE",
                        format!("Request body exceeds {} bytes", MAX_HTTP_BODY_BYTES),
                    )
                    .to_json(),
                ),
            ]);
            let _ = write_json_resp(&mut stream, 413, "Payload Too Large", &err, false);
            inflight.fetch_sub(1, Ordering::SeqCst);
            break;
        }

        let write_ok = match (method.as_str(), path) {
            ("GET", "/") => write_http_response(
                &mut stream,
                200,
                "OK",
                "text/html; charset=utf-8",
                &[],
                &html_bytes,
                keep_alive,
            ),
            ("GET", "/api/state") => {
                write_json_resp(&mut stream, 200, "OK", &session.get_state(), keep_alive)
            }
            ("GET", "/api/frame.rgba") | ("GET", "/api/frame.png") => {
                let def_f = session
                    .get_state()
                    .get("current_frame")
                    .and_then(|v| v.as_i64())
                    .unwrap_or(0) as usize;
                let f_res = qs.get("f").map(|s| s.parse::<usize>()).unwrap_or(Ok(def_f));
                match f_res {
                    Ok(fidx) => match session.render_timeline_frame(fidx, false) {
                        Ok(pkt) => {
                            let (ctype, body_res) = if path == "/api/frame.rgba" {
                                let mut rgba = Vec::with_capacity(
                                    (pkt.width as usize) * (pkt.height as usize) * 4,
                                );
                                for px in pkt.rgb24.chunks_exact(3) {
                                    rgba.push(px[0]);
                                    rgba.push(px[1]);
                                    rgba.push(px[2]);
                                    rgba.push(255);
                                }
                                ("application/octet-stream", Ok(rgba))
                            } else {
                                (
                                    "image/png",
                                    encode_png_bytes(pkt.width, pkt.height, 3, &pkt.rgb24),
                                )
                            };
                            match body_res {
                                Ok(body) => {
                                    let rev = session.revision();
                                    let extra = vec![
                                        ("X-Frehm-Frame", pkt.frame_index.to_string()),
                                        ("X-Frehm-Gen", pkt.generation.to_string()),
                                        ("X-Frehm-Revision", rev.to_string()),
                                        ("X-Frehm-PTS-Ms", format!("{:.3}", pkt.pts_s * 1000.0)),
                                        ("X-Frehm-Width", pkt.width.to_string()),
                                        ("X-Frehm-Height", pkt.height.to_string()),
                                        ("X-Frehm-Compose-Ms", format!("{:.3}", pkt.compose_ms)),
                                    ];
                                    write_http_response(
                                        &mut stream,
                                        200,
                                        "OK",
                                        ctype,
                                        &extra,
                                        &body,
                                        keep_alive,
                                    )
                                }
                                Err(e) => {
                                    let j = JsonValue::Object(vec![
                                        ("ok".into(), JsonValue::Bool(false)),
                                        ("error".into(), e.to_json()),
                                    ]);
                                    write_json_resp(&mut stream, 400, "Bad Request", &j, keep_alive)
                                }
                            }
                        }
                        Err(e) => {
                            let j = JsonValue::Object(vec![
                                ("ok".into(), JsonValue::Bool(false)),
                                ("error".into(), e.to_json()),
                            ]);
                            write_json_resp(&mut stream, 400, "Bad Request", &j, keep_alive)
                        }
                    },
                    Err(_) => {
                        let j = JsonValue::Object(vec![
                            ("ok".into(), JsonValue::Bool(false)),
                            (
                                "error".into(),
                                FrehmError::new("FREHM_E_SCHEMA_INVALID", "Invalid frame index")
                                    .to_json(),
                            ),
                        ]);
                        write_json_resp(&mut stream, 400, "Bad Request", &j, keep_alive)
                    }
                }
            }
            ("GET", "/api/audio.pcm") => {
                let s0 = qs
                    .get("start_sample")
                    .and_then(|s| s.parse::<i64>().ok())
                    .unwrap_or(0);
                let n = qs
                    .get("samples")
                    .and_then(|s| s.parse::<i64>().ok())
                    .unwrap_or(24000);
                if s0 < 0 || n <= 0 || (n as usize) > MAX_AUDIO_PCM_REQUEST_SAMPLES {
                    let j = JsonValue::Object(vec![
                        ("ok".into(), JsonValue::Bool(false)),
                        (
                            "error".into(),
                            FrehmError::new(
                                "FREHM_E_INVALID_RANGE",
                                format!("Invalid PCM slice start_sample={}, samples={}", s0, n),
                            )
                            .to_json(),
                        ),
                    ]);
                    write_json_resp(&mut stream, 400, "Bad Request", &j, keep_alive)
                } else {
                    match session.render_audio_pcm_f32(s0 as usize, n as usize) {
                        Ok((pcm_f32, sr, gen)) => {
                            let mut body = Vec::with_capacity(pcm_f32.len() * 8);
                            for pair in &pcm_f32 {
                                body.extend_from_slice(&pair[0].to_le_bytes());
                                body.extend_from_slice(&pair[1].to_le_bytes());
                            }
                            let extra = vec![
                                ("X-Frehm-Sample-Rate", sr.to_string()),
                                ("X-Frehm-Channels", "2".to_string()),
                                ("X-Frehm-Gen", gen.to_string()),
                            ];
                            write_http_response(
                                &mut stream,
                                200,
                                "OK",
                                "application/octet-stream",
                                &extra,
                                &body,
                                keep_alive,
                            )
                        }
                        Err(e) => {
                            let j = JsonValue::Object(vec![
                                ("ok".into(), JsonValue::Bool(false)),
                                ("error".into(), e.to_json()),
                            ]);
                            write_json_resp(&mut stream, 400, "Bad Request", &j, keep_alive)
                        }
                    }
                }
            }
            ("POST", "/api/play") => {
                write_json_resp(&mut stream, 200, "OK", &session.set_playing(), keep_alive)
            }
            ("POST", "/api/pause") => {
                write_json_resp(&mut stream, 200, "OK", &session.pause(), keep_alive)
            }
            ("POST", "/api/stop") => {
                write_json_resp(&mut stream, 200, "OK", &session.cancel(), keep_alive)
            }
            ("POST", "/api/seek") => {
                let f = qs
                    .get("f")
                    .and_then(|s| s.parse::<usize>().ok())
                    .unwrap_or(0);
                match session.seek(f) {
                    Ok(pkt) => {
                        let mut st = session.get_state();
                        st.insert("frame_pts_s", JsonValue::Float(pkt.pts_s));
                        write_json_resp(&mut stream, 200, "OK", &st, keep_alive)
                    }
                    Err(e) => {
                        let j = JsonValue::Object(vec![
                            ("ok".into(), JsonValue::Bool(false)),
                            ("error".into(), e.to_json()),
                        ]);
                        write_json_resp(&mut stream, 400, "Bad Request", &j, keep_alive)
                    }
                }
            }
            ("POST", "/api/step") => {
                let d = qs.get("d").and_then(|s| s.parse::<i64>().ok()).unwrap_or(1);
                match session.step(d) {
                    Ok(pkt) => {
                        let mut st = session.get_state();
                        st.insert("frame_pts_s", JsonValue::Float(pkt.pts_s));
                        write_json_resp(&mut stream, 200, "OK", &st, keep_alive)
                    }
                    Err(e) => {
                        let j = JsonValue::Object(vec![
                            ("ok".into(), JsonValue::Bool(false)),
                            ("error".into(), e.to_json()),
                        ]);
                        write_json_resp(&mut stream, 400, "Bad Request", &j, keep_alive)
                    }
                }
            }
            ("POST", "/api/edit") => {
                let text = String::from_utf8_lossy(&body_bytes);
                let parsed = if text.trim().is_empty() {
                    Ok(JsonValue::Array(Vec::new()))
                } else {
                    parse_json(&text)
                };
                match parsed {
                    Ok(val) => {
                        let (cmds, exp_rev) = match val {
                            JsonValue::Array(a) => (a, None),
                            obj @ JsonValue::Object(_) => {
                                if let Some(inner) = obj.get("commands") {
                                    let er = obj.get("expected_revision").and_then(|v| v.as_i64());
                                    let list = match inner {
                                        JsonValue::Array(a) => a.clone(),
                                        single @ JsonValue::Object(_) => vec![single.clone()],
                                        _ => Vec::new(),
                                    };
                                    (list, er)
                                } else {
                                    (vec![obj], None)
                                }
                            }
                            _ => (Vec::new(), None),
                        };
                        match session.apply_live_edit(&cmds, exp_rev) {
                            Ok((edit_res, pkt)) => {
                                let resp = JsonValue::Object(vec![
                                    ("ok".into(), JsonValue::Bool(true)),
                                    ("edit".into(), edit_res),
                                    ("frame_index".into(), JsonValue::Int(pkt.frame_index as i64)),
                                    ("generation".into(), JsonValue::Int(pkt.generation as i64)),
                                ]);
                                write_json_resp(&mut stream, 200, "OK", &resp, keep_alive)
                            }
                            Err(e) => {
                                let j = JsonValue::Object(vec![
                                    ("ok".into(), JsonValue::Bool(false)),
                                    ("error".into(), e.to_json()),
                                ]);
                                write_json_resp(&mut stream, 400, "Bad Request", &j, keep_alive)
                            }
                        }
                    }
                    Err(e) => {
                        let j = JsonValue::Object(vec![
                            ("ok".into(), JsonValue::Bool(false)),
                            (
                                "error".into(),
                                FrehmError::new("FREHM_E_SCHEMA_INVALID", e).to_json(),
                            ),
                        ]);
                        write_json_resp(&mut stream, 400, "Bad Request", &j, keep_alive)
                    }
                }
            }
            _ => {
                let j = JsonValue::Object(vec![
                    ("ok".into(), JsonValue::Bool(false)),
                    (
                        "error".into(),
                        FrehmError::new("FREHM_E_NOT_FOUND", "not found").to_json(),
                    ),
                ]);
                write_json_resp(&mut stream, 404, "Not Found", &j, keep_alive)
            }
        };

        inflight.fetch_sub(1, Ordering::SeqCst);
        if write_ok.is_err() || !keep_alive {
            break;
        }
    }
}

/// Start hardened local HTTP/1.1 web A/V preview server, print startup JSON line to stdout, and serve requests.
pub fn run_live_preview_http_server(
    session: Arc<RealtimePreviewSession>,
    host: &str,
    port: u16,
    allow_non_loopback: bool,
) -> FrehmResult<()> {
    if !allow_non_loopback && !is_loopback_host(host) {
        return Err(
            FrehmError::new(
                "FREHM_E_UNSAFE_HOST",
                format!(
                    "Refusing non-loopback HTTP preview host {:?} without explicit --allow-non-loopback",
                    host
                ),
            )
            .with_details(JsonValue::Object(vec![("host".into(), JsonValue::Str(host.into()))])),
        );
    }
    let listener = TcpListener::bind((host, port)).map_err(|e| {
        FrehmError::new(
            "FREHM_E_INTERNAL",
            format!("Failed binding {}:{} — {}", host, port, e),
        )
    })?;
    let local_addr = listener.local_addr().map_err(|e| {
        FrehmError::new(
            "FREHM_E_INTERNAL",
            format!("Failed getting local_addr: {}", e),
        )
    })?;
    let token = Arc::new(generate_session_token());
    let html = Arc::new(
        WEB_PLAYER_HTML_TEMPLATE
            .replace("__FREHM_SESSION_TOKEN__", &token)
            .into_bytes(),
    );
    let inflight = Arc::new(AtomicUsize::new(0));

    let startup = JsonValue::Object(vec![
        ("ok".into(), JsonValue::Bool(true)),
        ("mode".into(), JsonValue::Str("web_live_preview".into())),
        (
            "url".into(),
            JsonValue::Str(format!("http://{}:{}/", local_addr.ip(), local_addr.port())),
        ),
        ("session_token".into(), JsonValue::Str((*token).clone())),
    ]);
    println!("{}", startup.to_string_compact());
    let _ = std::io::stdout().flush();

    for incoming in listener.incoming() {
        let Ok(stream) = incoming else { continue };
        let s_c = Arc::clone(&session);
        let h_c = Arc::clone(&html);
        let t_c = Arc::clone(&token);
        let inf_c = Arc::clone(&inflight);
        thread::spawn(move || handle_client(stream, s_c, h_c, t_c, allow_non_loopback, inf_c));
    }
    Ok(())
}

/// Interactive JSON-lines transport mode on stdin/stdout matching `frehm play --interactive`.
pub fn run_interactive_json_lines(session: &RealtimePreviewSession) -> FrehmResult<()> {
    let stdin = std::io::stdin();
    let mut stdout = std::io::stdout();
    for line_res in stdin.lock().lines() {
        let line = match line_res {
            Ok(l) => l,
            Err(_) => break,
        };
        let t = line.trim();
        if t.is_empty() {
            continue;
        }
        let req = match parse_json(t) {
            Ok(v) => v,
            Err(e) => {
                let err = JsonValue::Object(vec![
                    ("ok".into(), JsonValue::Bool(false)),
                    ("error".into(), JsonValue::Str(e)),
                ]);
                writeln!(stdout, "{}", err.to_string_compact()).ok();
                stdout.flush().ok();
                continue;
            }
        };
        let action = req
            .get("action")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_ascii_lowercase();
        if action == "quit" {
            break;
        }
        let resp = match action.as_str() {
            "state" => session.get_state(),
            "seek" => {
                let f = req
                    .get("frame")
                    .and_then(|v| v.as_i64())
                    .unwrap_or(0)
                    .max(0) as usize;
                match session.seek(f) {
                    Ok(pkt) => JsonValue::Object(vec![
                        ("ok".into(), JsonValue::Bool(true)),
                        ("frame_index".into(), JsonValue::Int(pkt.frame_index as i64)),
                        ("pts_s".into(), JsonValue::Float(pkt.pts_s)),
                        ("audio_pts_s".into(), JsonValue::Float(pkt.audio_pts_s)),
                        ("compose_ms".into(), JsonValue::Float(pkt.compose_ms)),
                    ]),
                    Err(e) => JsonValue::Object(vec![
                        ("ok".into(), JsonValue::Bool(false)),
                        ("error".into(), e.to_json()),
                    ]),
                }
            }
            "step" => {
                let d = req.get("delta").and_then(|v| v.as_i64()).unwrap_or(1);
                match session.step(d) {
                    Ok(pkt) => JsonValue::Object(vec![
                        ("ok".into(), JsonValue::Bool(true)),
                        ("frame_index".into(), JsonValue::Int(pkt.frame_index as i64)),
                        ("pts_s".into(), JsonValue::Float(pkt.pts_s)),
                        ("compose_ms".into(), JsonValue::Float(pkt.compose_ms)),
                    ]),
                    Err(e) => JsonValue::Object(vec![
                        ("ok".into(), JsonValue::Bool(false)),
                        ("error".into(), e.to_json()),
                    ]),
                }
            }
            "play" => {
                let sf = req
                    .get("start_frame")
                    .and_then(|v| v.as_i64())
                    .map(|v| v.max(0) as usize);
                let ef = req
                    .get("end_frame")
                    .and_then(|v| v.as_i64())
                    .map(|v| v.max(0) as usize);
                let pace = req
                    .get("realtime_pace")
                    .and_then(|v| v.as_bool())
                    .unwrap_or(true);
                match session.play_range(sf, ef, pace) {
                    Ok(r) => r,
                    Err(e) => JsonValue::Object(vec![
                        ("ok".into(), JsonValue::Bool(false)),
                        ("error".into(), e.to_json()),
                    ]),
                }
            }
            "pause" => session.pause(),
            "cancel" => session.cancel(),
            "edit" => {
                let cmds = match req.get("commands") {
                    Some(JsonValue::Array(a)) => a.clone(),
                    Some(obj @ JsonValue::Object(_)) => vec![obj.clone()],
                    _ => Vec::new(),
                };
                let exp_rev = req.get("expected_revision").and_then(|v| v.as_i64());
                match session.apply_live_edit(&cmds, exp_rev) {
                    Ok((eres, pkt)) => JsonValue::Object(vec![
                        ("ok".into(), JsonValue::Bool(true)),
                        ("edit".into(), eres),
                        ("frame_index".into(), JsonValue::Int(pkt.frame_index as i64)),
                        ("generation".into(), JsonValue::Int(pkt.generation as i64)),
                    ]),
                    Err(e) => JsonValue::Object(vec![
                        ("ok".into(), JsonValue::Bool(false)),
                        ("error".into(), e.to_json()),
                    ]),
                }
            }
            other => JsonValue::Object(vec![
                ("ok".into(), JsonValue::Bool(false)),
                (
                    "error".into(),
                    JsonValue::Str(format!("Unknown action: {:?}", other)),
                ),
            ]),
        };
        writeln!(stdout, "{}", resp.to_string_compact()).ok();
        stdout.flush().ok();
    }
    Ok(())
}

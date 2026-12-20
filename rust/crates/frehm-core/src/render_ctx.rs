//! Stateful per-render frame composition context shared by `render`, `render_frame`, `render_raw`,
//! and real-time `play` preview sessions.
//! Manages bounded video decoder lifetimes, static image/subtitle RGBA caches, and CPU/Metal GPU dispatch.

use std::collections::HashMap;
use std::path::PathBuf;
use std::sync::Arc;
use std::time::Instant;

use crate::compositor::{
    blend_onto_rgb24, compute_fade_opacity, evaluate_keyframes, resolve_anchor,
};
use crate::error::{FrehmError, FrehmResult};
use crate::json::JsonValue;
use crate::media_io::{MediaIO, MediaProbe, RawPixFmt, VideoFrameReader};
use crate::metal::{metal_compose_frame, metal_gpu_info, require_metal_gpu, MetalLayerOp};
use crate::model::{parse_speed_fraction, Project};
use crate::spatial::{
    apply_spatial_transform, compute_spatial_plan, normalize_rot_deg, resize_bilinear,
    try_apply_spatial_transform_yuv420p,
};
use crate::text::{render_text_rgba, TextRenderParams};
use crate::timebase::{
    parse_rational_json, round_half_away_from_zero, select_source_frame_index, Rat,
};

fn even_dim(val: i64) -> u32 {
    let v = val.max(2) as u32;
    if v % 2 == 0 {
        v
    } else {
        v + 1
    }
}

pub fn project_tracks(project: &Project) -> &[JsonValue] {
    project
        .data
        .get("tracks")
        .and_then(|v| v.as_array())
        .map(|v| v.as_slice())
        .unwrap_or(&[])
}

pub fn project_canvas(project: &Project) -> &JsonValue {
    project.data.get("canvas").unwrap()
}

pub fn project_asset_path(project: &Project, aid: &str) -> PathBuf {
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

pub fn resolve_source_frame_for_video_clip(
    clip: &JsonValue,
    pr: &MediaProbe,
    local_f: i64,
    proj_fps: Rat,
) -> usize {
    let sel_mode = clip
        .get("frame_selection_mode")
        .and_then(|v| v.as_str())
        .unwrap_or("pts");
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

    if sel_mode == "index" {
        let si: i64 = match raw_si {
            Some(JsonValue::Int(i)) => *i,
            Some(other) => round_half_away_from_zero(
                parse_rational_json(other, "source_in").unwrap_or(Rat::from_int(0)) * src_fps,
            ),
            None => 0,
        };
        let so: i64 = match raw_so {
            Some(JsonValue::Int(i)) => *i,
            Some(JsonValue::Null) | None => (pr.frame_count as i64).max(1),
            Some(other) => round_half_away_from_zero(
                parse_rational_json(other, "source_out").unwrap_or(Rat::from_int(0)) * src_fps,
            ),
        };
        let exact = Rat::from_int(si as i128) + phase + Rat::from_int(local_f as i128) * speed;
        let idx = exact.floor_int() as i64;
        let hi = (so - 1).min((pr.frame_count as i64).saturating_sub(1));
        return idx.clamp(si, hi.max(si)).max(0) as usize;
    }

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
        pr.frame_count.max(1) as i64,
        vfr_pts,
        vfr_tb,
    )
    .unwrap_or(0)
    .min(pr.frame_count.saturating_sub(1))
}

fn parse_crop(val: Option<&JsonValue>) -> Option<[i64; 4]> {
    let arr = val?.as_array()?;
    if arr.len() != 4 {
        return None;
    }
    Some([
        arr[0].as_i64()?,
        arr[1].as_i64()?,
        arr[2].as_i64()?,
        arr[3].as_i64()?,
    ])
}

fn parse_rgb3(val: Option<&JsonValue>, default: [u8; 3]) -> [u8; 3] {
    if let Some(arr) = val.and_then(|v| v.as_array()) {
        if arr.len() >= 3 {
            return [
                arr[0].as_i64().unwrap_or(default[0] as i64).clamp(0, 255) as u8,
                arr[1].as_i64().unwrap_or(default[1] as i64).clamp(0, 255) as u8,
                arr[2].as_i64().unwrap_or(default[2] as i64).clamp(0, 255) as u8,
            ];
        }
    }
    default
}

fn parse_rgba4(val: Option<&JsonValue>) -> Option<[u8; 4]> {
    let arr = val?.as_array()?;
    if arr.len() < 4 {
        return None;
    }
    Some([
        arr[0].as_i64()?.clamp(0, 255) as u8,
        arr[1].as_i64()?.clamp(0, 255) as u8,
        arr[2].as_i64()?.clamp(0, 255) as u8,
        arr[3].as_i64()?.clamp(0, 255) as u8,
    ])
}

struct PreparedMetalLayer {
    data: Vec<u8>,
    src_w: u32,
    src_h: u32,
    src_channels: usize,
    dst_x: i32,
    dst_y: i32,
    dst_w: u32,
    dst_h: u32,
    rot_deg: i32,
    crop: [usize; 4],
    opacity: f64,
}

pub struct RenderContext {
    pub project: Arc<Project>,
    pub media_io: Arc<dyn MediaIO>,
    pub scale: f64,
    pub out_w: u32,
    pub out_h: u32,
    pub bg_rgb: [u8; 3],
    pub fps: Rat,
    pub backend_requested: String,
    pub metal_checked: bool,
    pub metal_available: bool,
    pub gpu_frames_used: usize,
    pub cpu_frames_used: usize,
    pub peak_open_decoders: usize,
    pub decoder_spawn_s: f64,
    pub decode_s: f64,
    pub compose_s: f64,

    pub probes: HashMap<String, MediaProbe>,
    /// Conservative default (`true`): preserves the exact 2-step RGB24 spatial path for
    /// lossless renders, preview frames, and interactive playback (0-LSB parity with R6).
    /// Set to `false` only for lossy video renders where fused YUV420p spatial downscale is safe.
    exact_pixel_mode: bool,
    readers: HashMap<String, Box<dyn VideoFrameReader>>,
    clip_ends: HashMap<String, usize>,
    image_cache: HashMap<String, (u32, u32, Vec<u8>)>,
    static_clip_rgba: HashMap<String, (u32, u32, Vec<u8>)>,
    subtitle_rgba: HashMap<String, (u32, u32, Vec<u8>)>,
}

impl RenderContext {
    pub fn new(
        project: &Project,
        media_io: Arc<dyn MediaIO>,
        scale: f64,
        probes: HashMap<String, MediaProbe>,
        backend: &str,
    ) -> FrehmResult<Self> {
        let b = backend.trim().to_ascii_lowercase();
        let (metal_checked, metal_available) = match b.as_str() {
            "gpu" => {
                require_metal_gpu()?;
                (true, true)
            }
            "cpu" => (true, false),
            "auto" => (false, false),
            _ => {
                return Err(FrehmError::new(
                    "FREHM_E_SCHEMA_INVALID",
                    format!(
                        "Invalid backend {:?}; expected 'auto', 'gpu', or 'cpu'",
                        backend
                    ),
                ))
            }
        };
        let canvas = project_canvas(project);
        let base_w = canvas.get("width").and_then(|v| v.as_i64()).unwrap_or(1280);
        let base_h = canvas.get("height").and_then(|v| v.as_i64()).unwrap_or(720);
        let (out_w, out_h) = if (scale - 1.0).abs() < 1e-6 {
            (base_w as u32, base_h as u32)
        } else {
            (
                even_dim((base_w as f64 * scale).round() as i64),
                even_dim((base_h as f64 * scale).round() as i64),
            )
        };
        let bg_rgb = parse_rgb3(canvas.get("bg_rgb"), [0, 0, 0]);
        Ok(Self {
            project: Arc::new(project.clone()),
            media_io,
            scale,
            out_w,
            out_h,
            bg_rgb,
            fps: project.fps_fraction(),
            backend_requested: b,
            metal_checked,
            metal_available,
            gpu_frames_used: 0,
            cpu_frames_used: 0,
            peak_open_decoders: 0,
            decoder_spawn_s: 0.0,
            decode_s: 0.0,
            compose_s: 0.0,
            probes,
            exact_pixel_mode: true,
            readers: HashMap::new(),
            clip_ends: HashMap::new(),
            image_cache: HashMap::new(),
            static_clip_rgba: HashMap::new(),
            subtitle_rgba: HashMap::new(),
        })
    }

    pub fn set_exact_pixel_mode(&mut self, exact: bool) {
        self.exact_pixel_mode = exact;
    }

    /// Release open video decoders immediately (e.g. after chunk frame production completes,
    /// before encoder flush) while keeping cached static images/subtitles intact.
    pub fn close_decoders(&mut self) {
        for (_, mut r) in self.readers.drain() {
            r.close();
        }
        self.clip_ends.clear();
    }

    pub fn close(&mut self) {
        self.close_decoders();
        self.image_cache.clear();
        self.static_clip_rgba.clear();
        self.subtitle_rgba.clear();
    }

    fn evict_finished_decoders(&mut self, frame_index: usize) {
        let expired: Vec<String> = self
            .clip_ends
            .iter()
            .filter(|(_, &ce)| frame_index >= ce)
            .map(|(k, _)| k.clone())
            .collect();
        for k in expired {
            if let Some(mut r) = self.readers.remove(&k) {
                r.close();
            }
            self.clip_ends.remove(&k);
        }
    }

    fn ensure_probe(&mut self, aid: &str) -> FrehmResult<MediaProbe> {
        if let Some(pr) = self.probes.get(aid) {
            return Ok(pr.clone());
        }
        let rp = project_asset_path(&self.project, aid);
        let pr = self.media_io.probe_media(&rp, false)?;
        self.probes.insert(aid.to_string(), pr.clone());
        Ok(pr)
    }

    fn ensure_video_reader(
        &mut self,
        cid: &str,
        aid: &str,
        clip_end: usize,
    ) -> FrehmResult<MediaProbe> {
        let pr = self.ensure_probe(aid)?;
        if !self.readers.contains_key(cid) {
            let ts = Instant::now();
            let rp = project_asset_path(&self.project, aid);
            let r = self
                .media_io
                .open_video_reader(&rp, &pr, RawPixFmt::Rgb24)?;
            self.decoder_spawn_s += ts.elapsed().as_secs_f64();
            self.readers.insert(cid.to_string(), r);
            self.clip_ends.insert(cid.to_string(), clip_end);
            self.peak_open_decoders = self.peak_open_decoders.max(self.readers.len());
        }
        Ok(pr)
    }

    fn get_video_frame(
        &mut self,
        cid: &str,
        aid: &str,
        clip_end: usize,
        src_idx: usize,
    ) -> FrehmResult<(u32, u32, Vec<u8>)> {
        let pr = self.ensure_video_reader(cid, aid, clip_end)?;
        let td = Instant::now();
        let raw = self.readers.get_mut(cid).unwrap().get_frame(src_idx)?;
        let out = raw.to_vec();
        self.decode_s += td.elapsed().as_secs_f64();
        Ok((pr.width, pr.height, out))
    }

    fn get_image_rgba(&mut self, aid: &str) -> FrehmResult<(u32, u32, Vec<u8>)> {
        if let Some(cached) = self.image_cache.get(aid) {
            return Ok(cached.clone());
        }
        let rp = project_asset_path(&self.project, aid);
        let decoded = self.media_io.read_image_rgba(&rp)?;
        self.image_cache.insert(aid.to_string(), decoded.clone());
        Ok(decoded)
    }

    fn get_subtitle_rgba(&mut self, clip: &JsonValue) -> FrehmResult<(u32, u32, Vec<u8>)> {
        let cid = clip.get("id").and_then(|v| v.as_str()).unwrap_or("");
        if let Some(cached) = self.subtitle_rgba.get(cid) {
            return Ok(cached.clone());
        }
        let text = clip
            .get("text")
            .and_then(|v| v.as_str())
            .unwrap_or("")
            .to_string();
        let base_fs = clip.get("font_size").and_then(|v| v.as_i64()).unwrap_or(24) as f64;
        let font_size = (base_fs * self.scale).round().max(8.0) as usize;
        let max_width = clip
            .get("max_width")
            .and_then(|v| v.as_i64())
            .map(|mw| ((mw as f64) * self.scale).round().max(16.0) as usize);
        let align = clip
            .get("align")
            .and_then(|v| v.as_str())
            .unwrap_or("left")
            .to_string();
        let fg_rgb = parse_rgb3(clip.get("fg_rgb"), [255, 255, 255]);
        let bg_rgba = parse_rgba4(clip.get("bg_rgba"));
        let base_stroke = clip.get("stroke_px").and_then(|v| v.as_i64()).unwrap_or(0);
        let stroke_px = if base_stroke > 0 {
            ((base_stroke as f64) * self.scale).round().max(1.0) as usize
        } else {
            0
        };
        let stroke_rgb = parse_rgb3(clip.get("stroke_rgb"), [0, 0, 0]);
        let char_spacing = ((clip
            .get("char_spacing")
            .and_then(|v| v.as_i64())
            .unwrap_or(2) as f64)
            * self.scale)
            .round()
            .max(0.0) as usize;
        let line_spacing = ((clip
            .get("line_spacing")
            .and_then(|v| v.as_i64())
            .unwrap_or(6) as f64)
            * self.scale)
            .round()
            .max(0.0) as usize;
        let pad_x = ((clip.get("pad_x").and_then(|v| v.as_i64()).unwrap_or(10) as f64) * self.scale)
            .round()
            .max(0.0) as usize;
        let pad_y = ((clip.get("pad_y").and_then(|v| v.as_i64()).unwrap_or(6) as f64) * self.scale)
            .round()
            .max(0.0) as usize;

        let font_path: Option<PathBuf> = clip
            .get("font_path")
            .and_then(|v| v.as_str())
            .filter(|s| !s.is_empty())
            .map(|s| {
                self.project
                    .resolve_asset_path(s)
                    .unwrap_or_else(PathBuf::from)
            });

        let params = TextRenderParams {
            text,
            font_size,
            max_width,
            align,
            fg_rgb,
            bg_rgba,
            stroke_px,
            stroke_rgb,
            char_spacing,
            line_spacing,
            pad_x,
            pad_y,
            font_path,
        };
        let rendered = render_text_rgba(&params)?;
        self.subtitle_rgba.insert(cid.to_string(), rendered.clone());
        Ok(rendered)
    }

    fn compute_layer_fade_mult(clip: &JsonValue, local_f: i64, dur: i64) -> f64 {
        let mut fade_mult = compute_fade_opacity(
            local_f,
            dur,
            clip.get("fade_in_frames")
                .and_then(|v| v.as_i64())
                .unwrap_or(0),
            clip.get("fade_out_frames")
                .and_then(|v| v.as_i64())
                .unwrap_or(0),
            clip.get("fade_in_offset_frames")
                .and_then(|v| v.as_i64())
                .unwrap_or(0),
            clip.get("fade_out_tail_frames")
                .and_then(|v| v.as_i64())
                .unwrap_or(0),
        );
        if let Some(trans) = clip.get("transition_in").and_then(|v| v.as_object()) {
            let is_cf = trans
                .iter()
                .find(|(k, _)| k == "type")
                .and_then(|(_, v)| v.as_str())
                == Some("crossfade");
            if is_cf {
                let tdur = trans
                    .iter()
                    .find(|(k, _)| k == "duration_frames")
                    .and_then(|(_, v)| v.as_i64())
                    .unwrap_or(0);
                if tdur > 0 && local_f < tdur {
                    fade_mult *= ((local_f + 1) as f64) / ((tdur + 1) as f64);
                }
            }
        }
        fade_mult
    }

    fn compose_frame_metal(
        &mut self,
        layers: &[(i64, i64, usize, usize, &JsonValue, &JsonValue)],
        frame_index: usize,
    ) -> FrehmResult<Vec<u8>> {
        let mut prepared: Vec<PreparedMetalLayer> = Vec::with_capacity(layers.len());
        let canvas_base_w = project_canvas(&self.project)
            .get("width")
            .and_then(|v| v.as_i64())
            .unwrap_or(1280);
        let canvas_base_h = project_canvas(&self.project)
            .get("height")
            .and_then(|v| v.as_i64())
            .unwrap_or(720);

        for &(_, _, _, _, track, clip) in layers {
            let tkind = track.get("kind").and_then(|v| v.as_str()).unwrap_or("");
            let cs = clip
                .get("timeline_start")
                .and_then(|v| v.as_i64())
                .unwrap_or(0);
            let dur = clip.get("duration").and_then(|v| v.as_i64()).unwrap_or(0);
            let local_f = (frame_index as i64) - cs;
            let fade_mult = Self::compute_layer_fade_mult(clip, local_f, dur);
            if fade_mult <= 0.0 {
                continue;
            }

            if tkind == "video" {
                let cid = clip.get("id").and_then(|v| v.as_str()).unwrap_or("");
                let aid = clip.get("asset_id").and_then(|v| v.as_str()).unwrap_or("");
                let pr = self.ensure_probe(aid)?;
                let src_idx = resolve_source_frame_for_video_clip(clip, &pr, local_f, self.fps);
                let (sw, sh, rgb) = self.get_video_frame(cid, aid, (cs + dur) as usize, src_idx)?;
                let tr = clip.get("transform");
                let base_tw = tr
                    .and_then(|t| t.get("width"))
                    .and_then(|v| v.as_i64())
                    .unwrap_or(canvas_base_w);
                let base_th = tr
                    .and_then(|t| t.get("height"))
                    .and_then(|v| v.as_i64())
                    .unwrap_or(canvas_base_h);
                let base_x = tr
                    .and_then(|t| t.get("x"))
                    .and_then(|v| v.as_f64())
                    .unwrap_or(0.0);
                let base_y = tr
                    .and_then(|t| t.get("y"))
                    .and_then(|v| v.as_f64())
                    .unwrap_or(0.0);
                let base_op = tr
                    .and_then(|t| t.get("opacity"))
                    .and_then(|v| v.as_f64())
                    .or_else(|| clip.get("opacity").and_then(|v| v.as_f64()))
                    .unwrap_or(1.0);
                let kf = evaluate_keyframes(clip, local_f, [base_x, base_y, base_op, 1.0]);
                let eff_op = (kf[2] * fade_mult).clamp(0.0, 1.0);
                if eff_op <= 0.0 {
                    continue;
                }
                let kscale = kf[3].max(0.01);
                let final_w = ((base_tw as f64) * self.scale * kscale).round().max(1.0) as u32;
                let final_h = ((base_th as f64) * self.scale * kscale).round().max(1.0) as u32;
                let rot_deg = normalize_rot_deg(
                    tr.and_then(|t| t.get("rotation_deg"))
                        .and_then(|v| v.as_i64())
                        .unwrap_or(0),
                )?;
                let crop = parse_crop(tr.and_then(|t| t.get("crop")));
                let rmode = tr
                    .and_then(|t| t.get("resize_mode"))
                    .and_then(|v| v.as_str())
                    .unwrap_or("exact");
                let anchor = tr
                    .and_then(|t| t.get("anchor"))
                    .and_then(|v| v.as_str())
                    .unwrap_or("top_left");
                let px = (kf[0] * self.scale).round() as i32;
                let py = (kf[1] * self.scale).round() as i32;
                let (x0, y0) = resolve_anchor(anchor, px, py, final_w as i32, final_h as i32)?;
                let (eff_crop, ox, oy, nw, nh) =
                    compute_spatial_plan(sw, sh, rot_deg, crop, final_w, final_h, rmode)?;
                prepared.push(PreparedMetalLayer {
                    data: rgb,
                    src_w: sw,
                    src_h: sh,
                    src_channels: 3,
                    dst_x: x0 + ox as i32,
                    dst_y: y0 + oy as i32,
                    dst_w: nw as u32,
                    dst_h: nh as u32,
                    rot_deg,
                    crop: eff_crop,
                    opacity: eff_op,
                });
            } else if tkind == "image" {
                let aid = clip.get("asset_id").and_then(|v| v.as_str()).unwrap_or("");
                let (sw, sh, rgba) = self.get_image_rgba(aid)?;
                let base_x = clip.get("x").and_then(|v| v.as_f64()).unwrap_or(0.0);
                let base_y = clip.get("y").and_then(|v| v.as_f64()).unwrap_or(0.0);
                let base_op = clip.get("opacity").and_then(|v| v.as_f64()).unwrap_or(1.0);
                let kf = evaluate_keyframes(clip, local_f, [base_x, base_y, base_op, 1.0]);
                let eff_op = (kf[2] * fade_mult).clamp(0.0, 1.0);
                if eff_op <= 0.0 {
                    continue;
                }
                let kscale = kf[3].max(0.01);
                let base_tw = clip
                    .get("width")
                    .and_then(|v| v.as_i64())
                    .unwrap_or(sw as i64);
                let base_th = clip
                    .get("height")
                    .and_then(|v| v.as_i64())
                    .unwrap_or(sh as i64);
                let final_w = ((base_tw as f64) * self.scale * kscale).round().max(1.0) as u32;
                let final_h = ((base_th as f64) * self.scale * kscale).round().max(1.0) as u32;
                let rot_deg = normalize_rot_deg(
                    clip.get("rotation_deg")
                        .and_then(|v| v.as_i64())
                        .unwrap_or(0),
                )?;
                let crop = parse_crop(clip.get("crop"));
                let rmode = clip
                    .get("resize_mode")
                    .and_then(|v| v.as_str())
                    .unwrap_or("exact");
                let anchor = clip
                    .get("anchor")
                    .and_then(|v| v.as_str())
                    .unwrap_or("top_left");
                let px = (kf[0] * self.scale).round() as i32;
                let py = (kf[1] * self.scale).round() as i32;
                let (x0, y0) = resolve_anchor(anchor, px, py, final_w as i32, final_h as i32)?;
                let (eff_crop, ox, oy, nw, nh) =
                    compute_spatial_plan(sw, sh, rot_deg, crop, final_w, final_h, rmode)?;
                prepared.push(PreparedMetalLayer {
                    data: rgba,
                    src_w: sw,
                    src_h: sh,
                    src_channels: 4,
                    dst_x: x0 + ox as i32,
                    dst_y: y0 + oy as i32,
                    dst_w: nw as u32,
                    dst_h: nh as u32,
                    rot_deg,
                    crop: eff_crop,
                    opacity: eff_op,
                });
            } else if tkind == "subtitle" {
                let (sw, sh, sub_rgba) = self.get_subtitle_rgba(clip)?;
                let base_x = clip.get("x").and_then(|v| v.as_f64()).unwrap_or(40.0);
                let base_y = clip.get("y").and_then(|v| v.as_f64()).unwrap_or(40.0);
                let base_op = clip.get("opacity").and_then(|v| v.as_f64()).unwrap_or(1.0);
                let kf = evaluate_keyframes(clip, local_f, [base_x, base_y, base_op, 1.0]);
                let eff_op = (kf[2] * fade_mult).clamp(0.0, 1.0);
                if eff_op <= 0.0 {
                    continue;
                }
                let kscale = kf[3].max(0.01);
                let final_w = ((sw as f64) * kscale).round().max(1.0) as u32;
                let final_h = ((sh as f64) * kscale).round().max(1.0) as u32;
                let anchor = clip
                    .get("anchor")
                    .and_then(|v| v.as_str())
                    .unwrap_or("top_left");
                let px = (kf[0] * self.scale).round() as i32;
                let py = (kf[1] * self.scale).round() as i32;
                let (x0, y0) = resolve_anchor(anchor, px, py, final_w as i32, final_h as i32)?;
                prepared.push(PreparedMetalLayer {
                    data: sub_rgba,
                    src_w: sw,
                    src_h: sh,
                    src_channels: 4,
                    dst_x: x0,
                    dst_y: y0,
                    dst_w: final_w,
                    dst_h: final_h,
                    rot_deg: 0,
                    crop: [0, 0, sw as usize, sh as usize],
                    opacity: eff_op,
                });
            }
        }

        let ops: Vec<MetalLayerOp<'_>> = prepared
            .iter()
            .map(|p| MetalLayerOp {
                data: &p.data,
                src_w: p.src_w,
                src_h: p.src_h,
                src_channels: p.src_channels,
                dst_x: p.dst_x,
                dst_y: p.dst_y,
                dst_w: p.dst_w,
                dst_h: p.dst_h,
                rot_deg: p.rot_deg,
                crop: p.crop,
                opacity: p.opacity,
            })
            .collect();

        let tc = Instant::now();
        let out = metal_compose_frame(self.out_w, self.out_h, self.bg_rgb, &ops)?;
        self.compose_s += tc.elapsed().as_secs_f64();
        self.gpu_frames_used += 1;
        Ok(out)
    }

    pub fn compose_frame(&mut self, frame_index: usize) -> FrehmResult<Vec<u8>> {
        self.evict_finished_decoders(frame_index);

        let proj_arc = Arc::clone(&self.project);
        let tracks = project_tracks(&proj_arc);
        let mut layers: Vec<(i64, i64, usize, usize, &JsonValue, &JsonValue)> = Vec::new();
        for (ti, track) in tracks.iter().enumerate() {
            let tkind = track.get("kind").and_then(|v| v.as_str()).unwrap_or("");
            if tkind == "audio"
                || track
                    .get("muted")
                    .and_then(|v| v.as_bool())
                    .unwrap_or(false)
            {
                continue;
            }
            let tz = track.get("z_index").and_then(|v| v.as_i64()).unwrap_or(0);
            if let Some(clips) = track.get("clips").and_then(|v| v.as_array()) {
                for (ci, clip) in clips.iter().enumerate() {
                    let st = clip
                        .get("timeline_start")
                        .and_then(|v| v.as_i64())
                        .unwrap_or(0) as usize;
                    let dur = clip.get("duration").and_then(|v| v.as_i64()).unwrap_or(0) as usize;
                    if frame_index >= st && frame_index < st + dur {
                        let cz = clip.get("z_index").and_then(|v| v.as_i64()).unwrap_or(0);
                        layers.push((tz, cz, ti, ci, track, clip));
                    }
                }
            }
        }
        layers.sort_by_key(|item| (item.0, item.1, item.2, item.3));

        if self.backend_requested == "gpu" {
            return self.compose_frame_metal(&layers, frame_index);
        }
        if self.backend_requested == "auto" {
            let out_px = (self.out_w as u64) * (self.out_h as u64);
            let mut wants_gpu = false;
            if out_px >= 1920 * 1080 {
                if layers.len() >= 2 {
                    wants_gpu = true;
                } else if layers.len() == 1 {
                    let (_, _, _, _, trk, clp) = layers[0];
                    if trk.get("kind").and_then(|v| v.as_str()) == Some("video") {
                        if let Some(tr) = clp.get("transform") {
                            let rot = tr
                                .get("rotation_deg")
                                .and_then(|v| v.as_i64())
                                .unwrap_or(0)
                                .rem_euclid(360);
                            let has_crop = tr.get("crop").map(|v| !v.is_null()).unwrap_or(false);
                            if rot != 0 || has_crop {
                                wants_gpu = true;
                            }
                        }
                    }
                }
            }
            if wants_gpu {
                if !self.metal_checked {
                    self.metal_available = metal_gpu_info().available;
                    self.metal_checked = true;
                }
                if self.metal_available {
                    return self.compose_frame_metal(&layers, frame_index);
                }
            }
        }

        // Pure-Rust CPU composition path
        self.cpu_frames_used += 1;
        let canvas_base_w = project_canvas(&self.project)
            .get("width")
            .and_then(|v| v.as_i64())
            .unwrap_or(1280);
        let canvas_base_h = project_canvas(&self.project)
            .get("height")
            .and_then(|v| v.as_i64())
            .unwrap_or(720);

        let out_w = self.out_w as usize;
        let out_h = self.out_h as usize;
        let bg_rgb = self.bg_rgb;
        let alloc_canvas = || -> Vec<u8> {
            let mut buf =
                crate::libav_io::acquire_frame_buf(out_w * out_h * 3, bg_rgb == [0, 0, 0]);
            if bg_rgb != [0, 0, 0] {
                for px in buf.chunks_exact_mut(3) {
                    px.copy_from_slice(&bg_rgb);
                }
            }
            buf
        };
        let mut canvas_opt: Option<Vec<u8>> = None;

        for (_, _, _, _, track, clip) in layers {
            let tkind = track.get("kind").and_then(|v| v.as_str()).unwrap_or("");
            let cs = clip
                .get("timeline_start")
                .and_then(|v| v.as_i64())
                .unwrap_or(0);
            let dur = clip.get("duration").and_then(|v| v.as_i64()).unwrap_or(0);
            let local_f = (frame_index as i64) - cs;
            let fade_mult = Self::compute_layer_fade_mult(clip, local_f, dur);
            if fade_mult <= 0.0 {
                continue;
            }

            if tkind == "video" {
                let cid = clip.get("id").and_then(|v| v.as_str()).unwrap_or("");
                let aid = clip.get("asset_id").and_then(|v| v.as_str()).unwrap_or("");
                let pr = self.ensure_video_reader(cid, aid, (cs + dur) as usize)?;
                let src_idx = resolve_source_frame_for_video_clip(clip, &pr, local_f, self.fps);

                let tr = clip.get("transform");
                let base_tw = tr
                    .and_then(|t| t.get("width"))
                    .and_then(|v| v.as_i64())
                    .unwrap_or(canvas_base_w);
                let base_th = tr
                    .and_then(|t| t.get("height"))
                    .and_then(|v| v.as_i64())
                    .unwrap_or(canvas_base_h);
                let base_x = tr
                    .and_then(|t| t.get("x"))
                    .and_then(|v| v.as_f64())
                    .unwrap_or(0.0);
                let base_y = tr
                    .and_then(|t| t.get("y"))
                    .and_then(|v| v.as_f64())
                    .unwrap_or(0.0);
                let base_op = tr
                    .and_then(|t| t.get("opacity"))
                    .and_then(|v| v.as_f64())
                    .or_else(|| clip.get("opacity").and_then(|v| v.as_f64()))
                    .unwrap_or(1.0);
                let kf = evaluate_keyframes(clip, local_f, [base_x, base_y, base_op, 1.0]);
                let eff_op = (kf[2] * fade_mult).clamp(0.0, 1.0);
                if eff_op <= 0.0 {
                    continue;
                }
                let kscale = kf[3].max(0.01);
                let final_w = ((base_tw as f64) * self.scale * kscale).round().max(1.0) as u32;
                let final_h = ((base_th as f64) * self.scale * kscale).round().max(1.0) as u32;
                let rot_deg = tr
                    .and_then(|t| t.get("rotation_deg"))
                    .and_then(|v| v.as_i64())
                    .unwrap_or(0);
                let crop = parse_crop(tr.and_then(|t| t.get("crop")));
                let rmode = tr
                    .and_then(|t| t.get("resize_mode"))
                    .and_then(|v| v.as_str())
                    .unwrap_or("exact");
                let anchor = tr
                    .and_then(|t| t.get("anchor"))
                    .and_then(|v| v.as_str())
                    .unwrap_or("top_left");
                let px = (kf[0] * self.scale).round() as i32;
                let py = (kf[1] * self.scale).round() as i32;
                let sw = pr.width;
                let sh = pr.height;
                let norm_rot = rot_deg.rem_euclid(360);

                // Fast-path 0: Fused zero-copy YUV420p -> RGB -> rotate+crop+Lanczos-3 for lossy 720p+ even CPU video
                // Strictly disabled when `exact_pixel_mode` is true (lossless renders & preview paths).
                let try_yuv_fused = !self.exact_pixel_mode
                    && (sw as u64) * (sh as u64) >= 1280 * 720
                    && (sw & 1) == 0
                    && (sh & 1) == 0
                    && matches!(norm_rot, 0 | 90 | 270)
                    && !(norm_rot == 0 && crop.is_none() && final_w == sw && final_h == sh)
                    && std::env::var("FREHM_RUST_OPT_YUV420P_FUSED")
                        .map(|v| v != "0" && !v.eq_ignore_ascii_case("false"))
                        .unwrap_or(true);

                let mut fused_transformed: Option<Vec<u8>> = None;
                if try_yuv_fused {
                    let td = Instant::now();
                    let reader = self.readers.get_mut(cid).unwrap();
                    if let Some(yuv_view) = reader.get_frame_yuv420p(src_idx)? {
                        self.decode_s += td.elapsed().as_secs_f64();
                        let tc = Instant::now();
                        fused_transformed = try_apply_spatial_transform_yuv420p(
                            &yuv_view,
                            rot_deg,
                            crop,
                            final_w,
                            final_h,
                            rmode,
                            self.bg_rgb,
                        )?;
                        self.compose_s += tc.elapsed().as_secs_f64();
                    } else {
                        self.decode_s += td.elapsed().as_secs_f64();
                    }
                }

                if let Some(transformed) = fused_transformed {
                    let tc = Instant::now();
                    let (x0, y0) = resolve_anchor(anchor, px, py, final_w as i32, final_h as i32)?;
                    if eff_op >= 0.9999
                        && final_w == self.out_w
                        && final_h == self.out_h
                        && x0 == 0
                        && y0 == 0
                    {
                        canvas_opt = Some(transformed);
                    } else {
                        let canvas = canvas_opt.get_or_insert_with(alloc_canvas);
                        blend_onto_rgb24(
                            canvas,
                            self.out_w as i32,
                            self.out_h as i32,
                            &transformed,
                            final_w as i32,
                            final_h as i32,
                            3,
                            x0,
                            y0,
                            eff_op,
                        );
                    }
                    self.compose_s += tc.elapsed().as_secs_f64();
                } else {
                    let td = Instant::now();
                    let src_rgb = self.readers.get_mut(cid).unwrap().get_frame(src_idx)?;
                    self.decode_s += td.elapsed().as_secs_f64();

                    let tc = Instant::now();
                    // Fast-path 1: exact 1:1 full-frame opaque copy (borrows reader slice directly, 0 extra Vec copy!)
                    if eff_op >= 0.9999
                        && norm_rot == 0
                        && crop.is_none()
                        && final_w == self.out_w
                        && final_h == self.out_h
                        && sw == self.out_w
                        && sh == self.out_h
                        && px == 0
                        && py == 0
                        && anchor == "top_left"
                    {
                        let clen = out_w * out_h * 3;
                        if let Some(ref mut c) = canvas_opt {
                            c.copy_from_slice(&src_rgb[..clen]);
                        } else {
                            let mut cbuf = crate::libav_io::acquire_frame_buf(clen, false);
                            cbuf.copy_from_slice(&src_rgb[..clen]);
                            canvas_opt = Some(cbuf);
                        }
                    } else {
                        let transformed = apply_spatial_transform(
                            src_rgb,
                            sw,
                            sh,
                            3,
                            rot_deg,
                            crop,
                            final_w,
                            final_h,
                            rmode,
                            self.bg_rgb,
                        )?;
                        let (x0, y0) =
                            resolve_anchor(anchor, px, py, final_w as i32, final_h as i32)?;
                        if eff_op >= 0.9999
                            && final_w == self.out_w
                            && final_h == self.out_h
                            && x0 == 0
                            && y0 == 0
                        {
                            // Zero-copy full-frame opaque replacement (avoids 6+ MiB alloc + memcpy/frame)
                            canvas_opt = Some(transformed);
                        } else {
                            let canvas = canvas_opt.get_or_insert_with(alloc_canvas);
                            blend_onto_rgb24(
                                canvas,
                                self.out_w as i32,
                                self.out_h as i32,
                                &transformed,
                                final_w as i32,
                                final_h as i32,
                                3,
                                x0,
                                y0,
                                eff_op,
                            );
                        }
                    }
                    self.compose_s += tc.elapsed().as_secs_f64();
                }
            } else if tkind == "image" {
                let cid = clip.get("id").and_then(|v| v.as_str()).unwrap_or("");
                let aid = clip.get("asset_id").and_then(|v| v.as_str()).unwrap_or("");
                let (sw, sh, raw_rgba) = self.get_image_rgba(aid)?;
                let tc = Instant::now();
                let base_x = clip.get("x").and_then(|v| v.as_f64()).unwrap_or(0.0);
                let base_y = clip.get("y").and_then(|v| v.as_f64()).unwrap_or(0.0);
                let base_op = clip.get("opacity").and_then(|v| v.as_f64()).unwrap_or(1.0);
                let kf = evaluate_keyframes(clip, local_f, [base_x, base_y, base_op, 1.0]);
                let eff_op = (kf[2] * fade_mult).clamp(0.0, 1.0);
                if eff_op <= 0.0 {
                    self.compose_s += tc.elapsed().as_secs_f64();
                    continue;
                }
                let kscale = kf[3].max(0.01);
                let base_tw = clip
                    .get("width")
                    .and_then(|v| v.as_i64())
                    .unwrap_or(sw as i64);
                let base_th = clip
                    .get("height")
                    .and_then(|v| v.as_i64())
                    .unwrap_or(sh as i64);
                let final_w = ((base_tw as f64) * self.scale * kscale).round().max(1.0) as u32;
                let final_h = ((base_th as f64) * self.scale * kscale).round().max(1.0) as u32;
                let rot_deg = clip
                    .get("rotation_deg")
                    .and_then(|v| v.as_i64())
                    .unwrap_or(0);
                let crop = parse_crop(clip.get("crop"));
                let rmode = clip
                    .get("resize_mode")
                    .and_then(|v| v.as_str())
                    .unwrap_or("exact");
                let anchor = clip
                    .get("anchor")
                    .and_then(|v| v.as_str())
                    .unwrap_or("top_left");
                let px = (kf[0] * self.scale).round() as i32;
                let py = (kf[1] * self.scale).round() as i32;

                let (iw, ih, img_rgba) = if (kscale - 1.0).abs() < 1e-6 {
                    if let Some(hit) = self.static_clip_rgba.get(cid) {
                        hit.clone()
                    } else {
                        let tr_rgba = apply_spatial_transform(
                            &raw_rgba,
                            sw,
                            sh,
                            4,
                            rot_deg,
                            crop,
                            final_w,
                            final_h,
                            rmode,
                            [0, 0, 0],
                        )?;
                        let entry = (final_w, final_h, tr_rgba);
                        self.static_clip_rgba.insert(cid.to_string(), entry.clone());
                        entry
                    }
                } else {
                    let tr_rgba = apply_spatial_transform(
                        &raw_rgba,
                        sw,
                        sh,
                        4,
                        rot_deg,
                        crop,
                        final_w,
                        final_h,
                        rmode,
                        [0, 0, 0],
                    )?;
                    (final_w, final_h, tr_rgba)
                };

                let (x0, y0) = resolve_anchor(anchor, px, py, iw as i32, ih as i32)?;
                let canvas = canvas_opt.get_or_insert_with(alloc_canvas);
                blend_onto_rgb24(
                    canvas,
                    self.out_w as i32,
                    self.out_h as i32,
                    &img_rgba,
                    iw as i32,
                    ih as i32,
                    4,
                    x0,
                    y0,
                    eff_op,
                );
                self.compose_s += tc.elapsed().as_secs_f64();
            } else if tkind == "subtitle" {
                let (sw, sh, sub_rgba) = self.get_subtitle_rgba(clip)?;
                let tc = Instant::now();
                let base_x = clip.get("x").and_then(|v| v.as_f64()).unwrap_or(40.0);
                let base_y = clip.get("y").and_then(|v| v.as_f64()).unwrap_or(40.0);
                let base_op = clip.get("opacity").and_then(|v| v.as_f64()).unwrap_or(1.0);
                let kf = evaluate_keyframes(clip, local_f, [base_x, base_y, base_op, 1.0]);
                let eff_op = (kf[2] * fade_mult).clamp(0.0, 1.0);
                if eff_op <= 0.0 {
                    self.compose_s += tc.elapsed().as_secs_f64();
                    continue;
                }
                let kscale = kf[3].max(0.01);
                let (dw, dh, scaled_rgba) = if (kscale - 1.0).abs() > 1e-6 {
                    let nw = ((sw as f64) * kscale).round().max(1.0) as usize;
                    let nh = ((sh as f64) * kscale).round().max(1.0) as usize;
                    (
                        nw as u32,
                        nh as u32,
                        resize_bilinear(&sub_rgba, sw as usize, sh as usize, 4, nw, nh),
                    )
                } else {
                    (sw, sh, sub_rgba)
                };
                let anchor = clip
                    .get("anchor")
                    .and_then(|v| v.as_str())
                    .unwrap_or("top_left");
                let px = (kf[0] * self.scale).round() as i32;
                let py = (kf[1] * self.scale).round() as i32;
                let (x0, y0) = resolve_anchor(anchor, px, py, dw as i32, dh as i32)?;
                let canvas = canvas_opt.get_or_insert_with(alloc_canvas);
                blend_onto_rgb24(
                    canvas,
                    self.out_w as i32,
                    self.out_h as i32,
                    &scaled_rgba,
                    dw as i32,
                    dh as i32,
                    4,
                    x0,
                    y0,
                    eff_op,
                );
                self.compose_s += tc.elapsed().as_secs_f64();
            }
        }
        Ok(canvas_opt.unwrap_or_else(alloc_canvas))
    }
}

impl Drop for RenderContext {
    fn drop(&mut self) {
        self.close();
    }
}

//! Versioned Frehm project/timeline data model, rational-time normalization, and schema+semantic validator.

use std::collections::HashSet;
use std::path::{Path, PathBuf};

use crate::error::{FrehmError, FrehmResult};
use crate::json::JsonValue;
use crate::path_safety::canonicalize_existing_or_lexical;
use crate::timebase::{parse_rational_json, round_half_away_from_zero, Rat};

pub const MIN_CANVAS_DIM: i64 = 16;
pub const MAX_CANVAS_WIDTH: i64 = 8192;
pub const MAX_CANVAS_HEIGHT: i64 = 8192;
pub const MAX_CANVAS_PIXELS: i64 = 7680 * 4320;
pub const MAX_FPS: i64 = 240;
pub const MIN_SAMPLE_RATE: i64 = 8000;
pub const MAX_SAMPLE_RATE: i64 = 192000;
pub const MAX_AUDIO_CHANNELS: i64 = 2;
pub const MAX_TRACKS: usize = 128;
pub const MAX_CLIPS: usize = 5000;
pub const MAX_ASSETS: usize = 5000;
pub const MAX_TIMELINE_SECONDS: i64 = 21600;

pub fn time_value_to_frames(val: &JsonValue, fps: Rat, field_name: &str) -> FrehmResult<i64> {
    match val {
        JsonValue::Null => Err(FrehmError::new(
            "FREHM_E_SCHEMA_INVALID",
            format!("{} is required", field_name),
        )),
        JsonValue::Bool(_) => Err(FrehmError::new(
            "FREHM_E_SCHEMA_INVALID",
            format!("{} cannot be boolean", field_name),
        )),
        JsonValue::Int(i) => Ok(*i),
        JsonValue::Float(f) => {
            if !f.is_finite() {
                return Err(FrehmError::new(
                    "FREHM_E_SCHEMA_INVALID",
                    format!("{} must be finite", field_name),
                ));
            }
            let r = Rat::from_f64_limit(*f, 1_000_000)?;
            Ok(round_half_away_from_zero(r * fps))
        }
        _ => {
            let sec = parse_rational_json(val, field_name)?;
            Ok(round_half_away_from_zero(sec * fps))
        }
    }
}

pub fn normalize_source_bound(val: &JsonValue, field_name: &str) -> FrehmResult<JsonValue> {
    match val {
        JsonValue::Null => Ok(JsonValue::Null),
        JsonValue::Bool(_) => Err(FrehmError::new(
            "FREHM_E_SCHEMA_INVALID",
            format!("{} cannot be boolean", field_name),
        )),
        JsonValue::Int(i) => Ok(JsonValue::Int(*i)),
        JsonValue::Float(f) => {
            if !f.is_finite() {
                return Err(FrehmError::new(
                    "FREHM_E_SCHEMA_INVALID",
                    format!("{} must be finite", field_name),
                ));
            }
            let r = Rat::from_f64_limit(*f, 1_000_000)?;
            Ok(JsonValue::Array(vec![
                JsonValue::Int(r.num as i64),
                JsonValue::Int(r.den as i64),
            ]))
        }
        _ => {
            let r = parse_rational_json(val, field_name)?;
            Ok(JsonValue::Array(vec![
                JsonValue::Int(r.num as i64),
                JsonValue::Int(r.den as i64),
            ]))
        }
    }
}

pub fn parse_speed_fraction(val: &JsonValue, field_name: &str) -> FrehmResult<Rat> {
    if val.as_bool().is_some() {
        return Err(FrehmError::new(
            "FREHM_E_SCHEMA_INVALID",
            format!("{} cannot be boolean", field_name),
        ));
    }
    if let JsonValue::Float(f) = val {
        if !f.is_finite() {
            return Err(FrehmError::new(
                "FREHM_E_INVALID_RANGE",
                format!("{} must be finite", field_name),
            ));
        }
    }
    let frac = parse_rational_json(val, field_name)?;
    if frac.num <= 0 || frac > Rat::from_int(64) {
        return Err(FrehmError::new(
            "FREHM_E_INVALID_RANGE",
            format!("{} must be in (0, 64]", field_name),
        ));
    }
    Ok(frac)
}

pub fn normalize_project_data(data: &mut JsonValue) {
    let fps = {
        let Some(canvas) = data.get("canvas") else {
            return;
        };
        let fn_v = canvas.get("fps_num").and_then(|v| v.as_i64()).unwrap_or(30);
        let fd_v = canvas.get("fps_den").and_then(|v| v.as_i64()).unwrap_or(1);
        if fn_v <= 0 || fd_v <= 0 {
            return;
        }
        Rat::new(fn_v as i128, fd_v as i128)
    };
    let Some(tracks) = data.get_mut("tracks").and_then(|v| v.as_array_mut()) else {
        return;
    };
    for track in tracks.iter_mut() {
        let Some(clips) = track.get_mut("clips").and_then(|v| v.as_array_mut()) else {
            continue;
        };
        for clip in clips.iter_mut() {
            if let Some(v) = clip.get("timeline_start").cloned() {
                if !v.is_null() {
                    if let Ok(f) = time_value_to_frames(&v, fps, "timeline_start") {
                        clip.insert("timeline_start", JsonValue::Int(f));
                    }
                }
            }
            if let Some(v) = clip.get("duration").cloned() {
                if !v.is_null() {
                    if let Ok(f) = time_value_to_frames(&v, fps, "duration") {
                        clip.insert("duration", JsonValue::Int(f));
                    }
                }
            }
            if let Some(v) = clip.get("source_in").cloned() {
                if !v.is_null() {
                    if let Ok(nv) = normalize_source_bound(&v, "source_in") {
                        clip.insert("source_in", nv);
                    }
                }
            }
            if let Some(v) = clip.get("source_out").cloned() {
                if !v.is_null() {
                    if let Ok(nv) = normalize_source_bound(&v, "source_out") {
                        clip.insert("source_out", nv);
                    }
                }
            }
            for fkey in [
                "fade_in_frames",
                "fade_out_frames",
                "fade_in_offset_frames",
                "fade_out_tail_frames",
            ] {
                if let Some(v) = clip.get(fkey).cloned() {
                    if !v.is_null() && v.as_bool().is_none() {
                        if let Ok(f) = time_value_to_frames(&v, fps, fkey) {
                            clip.insert(fkey, JsonValue::Int(f));
                        }
                    }
                }
            }
            if let Some(trans) = clip.get_mut("transition_in") {
                if let Some(v) = trans.get("duration_frames").cloned() {
                    if !v.is_null() {
                        if let Ok(f) =
                            time_value_to_frames(&v, fps, "transition_in.duration_frames")
                        {
                            trans.insert("duration_frames", JsonValue::Int(f));
                        }
                    }
                }
            }
            if let Some(kfs) = clip.get_mut("keyframes").and_then(|v| v.as_array_mut()) {
                for kf in kfs.iter_mut() {
                    if let Some(v) = kf.get("time_offset_frames").cloned() {
                        if !v.is_null() {
                            if let Ok(f) = time_value_to_frames(&v, fps, "time_offset_frames") {
                                kf.insert("time_offset_frames", JsonValue::Int(f));
                            }
                        }
                    }
                }
            }
        }
    }
}

#[derive(Debug, Clone)]
pub struct Project {
    pub data: JsonValue,
    pub base_dir: Option<PathBuf>,
    pub project_path: Option<PathBuf>,
}

impl Project {
    pub fn new(
        mut data: JsonValue,
        base_dir: Option<PathBuf>,
        project_path: Option<PathBuf>,
    ) -> Self {
        normalize_project_data(&mut data);
        Self {
            data,
            base_dir: base_dir.map(|p| canonicalize_existing_or_lexical(&p)),
            project_path: project_path.map(|p| canonicalize_existing_or_lexical(&p)),
        }
    }

    pub fn project_id(&self) -> &str {
        self.data
            .get("project_id")
            .and_then(|v| v.as_str())
            .unwrap_or("")
    }

    pub fn revision(&self) -> i64 {
        self.data
            .get("revision")
            .and_then(|v| v.as_i64())
            .unwrap_or(0)
    }

    pub fn set_revision(&mut self, rev: i64) {
        self.data.insert("revision", JsonValue::Int(rev));
    }

    pub fn fps_fraction(&self) -> Rat {
        let canvas = self.data.get("canvas");
        let n = canvas
            .and_then(|c| c.get("fps_num"))
            .and_then(|v| v.as_i64())
            .unwrap_or(30);
        let d = canvas
            .and_then(|c| c.get("fps_den"))
            .and_then(|v| v.as_i64())
            .unwrap_or(1);
        Rat::new(n.max(1) as i128, d.max(1) as i128)
    }

    pub fn ensure_history(&mut self) -> &mut JsonValue {
        if !self.data.contains_key("history") {
            let mut h = JsonValue::object();
            h.insert("undo_stack", JsonValue::Array(Vec::new()));
            h.insert("redo_stack", JsonValue::Array(Vec::new()));
            self.data.insert("history", h);
        }
        let h = self.data.get_mut("history").unwrap();
        if !h.contains_key("undo_stack") {
            h.insert("undo_stack", JsonValue::Array(Vec::new()));
        }
        if !h.contains_key("redo_stack") {
            h.insert("redo_stack", JsonValue::Array(Vec::new()));
        }
        h
    }

    pub fn timeline_duration_frames(&self) -> i64 {
        let fps = self.fps_fraction();
        let mut max_end = 0i64;
        if let Some(tracks) = self.data.get("tracks").and_then(|v| v.as_array()) {
            for t in tracks {
                if let Some(clips) = t.get("clips").and_then(|v| v.as_array()) {
                    for c in clips {
                        let st = c
                            .get("timeline_start")
                            .and_then(|v| time_value_to_frames(v, fps, "timeline_start").ok())
                            .unwrap_or(0);
                        let dur = c
                            .get("duration")
                            .and_then(|v| time_value_to_frames(v, fps, "duration").ok())
                            .unwrap_or(0);
                        if st + dur > max_end {
                            max_end = st + dur;
                        }
                    }
                }
            }
        }
        max_end
    }

    pub fn resolve_asset_path(&self, raw_path: &str) -> Result<PathBuf, String> {
        if raw_path.contains("://") {
            return Err(raw_path.to_string());
        }
        let p = Path::new(raw_path);
        let full = if !p.is_absolute() {
            if let Some(ref base) = self.base_dir {
                base.join(p)
            } else {
                p.to_path_buf()
            }
        } else {
            p.to_path_buf()
        };
        Ok(canonicalize_existing_or_lexical(&full))
    }

    pub fn referenced_asset_paths(&self) -> HashSet<PathBuf> {
        let mut paths = HashSet::new();
        if let Some(assets) = self.data.get("assets").and_then(|v| v.as_object()) {
            for (_, a) in assets {
                if let Some(p) = a.get("path").and_then(|v| v.as_str()) {
                    if let Ok(rp) = self.resolve_asset_path(p) {
                        paths.insert(rp);
                    }
                }
            }
        }
        if let Some(tracks) = self.data.get("tracks").and_then(|v| v.as_array()) {
            for t in tracks {
                if let Some(clips) = t.get("clips").and_then(|v| v.as_array()) {
                    for c in clips {
                        if let Some(fp) = c.get("font_path").and_then(|v| v.as_str()) {
                            if !fp.is_empty() {
                                if let Ok(rp) = self.resolve_asset_path(fp) {
                                    paths.insert(rp);
                                }
                            }
                        }
                    }
                }
            }
        }
        paths
    }
}

#[allow(clippy::too_many_arguments)]
pub fn create_empty_project(
    project_id: &str,
    width: i64,
    height: i64,
    fps_num: i64,
    fps_den: i64,
    bg_rgb: [i64; 3],
    sample_rate: i64,
    channels: i64,
    timing_mode: &str,
    base_dir: Option<PathBuf>,
) -> FrehmResult<Project> {
    if project_id.trim().is_empty() {
        return Err(FrehmError::new(
            "FREHM_E_SCHEMA_INVALID",
            "project_id must be a non-empty string",
        ));
    }
    if width < MIN_CANVAS_DIM || height < MIN_CANVAS_DIM {
        return Err(FrehmError::new(
            "FREHM_E_SCHEMA_INVALID",
            format!("Canvas dimensions too small: {}x{}", width, height),
        ));
    }
    if width > MAX_CANVAS_WIDTH || height > MAX_CANVAS_HEIGHT || width * height > MAX_CANVAS_PIXELS
    {
        return Err(FrehmError::new(
            "FREHM_E_RESOURCE_LIMIT",
            format!(
                "Canvas {}x{} exceeds enforced hard cap (max dim {}, max pixels {})",
                width, height, MAX_CANVAS_WIDTH, MAX_CANVAS_PIXELS
            ),
        ));
    }
    if fps_num <= 0 || fps_den <= 0 {
        return Err(FrehmError::new(
            "FREHM_E_SCHEMA_INVALID",
            format!("Invalid FPS rational: {}/{}", fps_num, fps_den),
        ));
    }
    if Rat::new(fps_num as i128, fps_den as i128) > Rat::from_int(MAX_FPS as i128) {
        return Err(FrehmError::new(
            "FREHM_E_RESOURCE_LIMIT",
            format!(
                "Canvas FPS {}/{} exceeds enforced hard cap ({} fps)",
                fps_num, fps_den, MAX_FPS
            ),
        ));
    }
    if !(MIN_SAMPLE_RATE..=MAX_SAMPLE_RATE).contains(&sample_rate) {
        return Err(FrehmError::new(
            "FREHM_E_RESOURCE_LIMIT",
            format!(
                "Audio sample_rate {} outside enforced hard cap [{}, {}]",
                sample_rate, MIN_SAMPLE_RATE, MAX_SAMPLE_RATE
            ),
        ));
    }
    if !(1..=MAX_AUDIO_CHANNELS).contains(&channels) {
        return Err(FrehmError::new(
            "FREHM_E_RESOURCE_LIMIT",
            format!(
                "Audio channels {} outside enforced hard cap [1, {}]",
                channels, MAX_AUDIO_CHANNELS
            ),
        ));
    }
    if timing_mode != "cfr" && timing_mode != "vfr_passthrough" {
        return Err(FrehmError::new(
            "FREHM_E_SCHEMA_INVALID",
            format!("Unsupported timing_mode: {:?}", timing_mode),
        ));
    }
    let canvas = JsonValue::Object(vec![
        ("width".into(), JsonValue::Int(width)),
        ("height".into(), JsonValue::Int(height)),
        ("fps_num".into(), JsonValue::Int(fps_num)),
        ("fps_den".into(), JsonValue::Int(fps_den)),
        (
            "bg_rgb".into(),
            JsonValue::Array(vec![
                JsonValue::Int(bg_rgb[0]),
                JsonValue::Int(bg_rgb[1]),
                JsonValue::Int(bg_rgb[2]),
            ]),
        ),
        ("sample_rate".into(), JsonValue::Int(sample_rate)),
        ("channels".into(), JsonValue::Int(channels)),
        ("timing_mode".into(), JsonValue::Str(timing_mode.into())),
    ]);
    let history = JsonValue::Object(vec![
        ("undo_stack".into(), JsonValue::Array(Vec::new())),
        ("redo_stack".into(), JsonValue::Array(Vec::new())),
    ]);
    let data = JsonValue::Object(vec![
        ("schema_version".into(), JsonValue::Str("1.0".into())),
        ("project_id".into(), JsonValue::Str(project_id.into())),
        ("revision".into(), JsonValue::Int(0)),
        ("canvas".into(), canvas),
        ("assets".into(), JsonValue::Object(Vec::new())),
        ("tracks".into(), JsonValue::Array(Vec::new())),
        ("history".into(), history),
    ]);
    Ok(Project::new(data, base_dir, None))
}

fn push_err(errors: &mut Vec<JsonValue>, code: &str, path: &str, message: impl Into<String>) {
    errors.push(JsonValue::Object(vec![
        ("code".into(), JsonValue::Str(code.into())),
        ("path".into(), JsonValue::Str(path.into())),
        ("message".into(), JsonValue::Str(message.into())),
    ]));
}

fn is_valid_time_value_schema(v: &JsonValue) -> bool {
    match v {
        JsonValue::Int(_) => true,
        JsonValue::Float(f) => f.is_finite(),
        JsonValue::Str(s) => !s.is_empty(),
        JsonValue::Array(a) if a.len() == 2 => a[0].as_i64().is_some() && a[1].as_i64().is_some(),
        _ => false,
    }
}

pub fn validate_project(project: &Project, check_assets_exist: bool) -> JsonValue {
    let mut proj = project.clone();
    let mut errors: Vec<JsonValue> = Vec::new();
    let mut warnings: Vec<JsonValue> = Vec::new();

    // 1. Structural schema checks matching project_v1.schema.json
    if proj.data.as_object().is_none() {
        push_err(
            &mut errors,
            "FREHM_E_SCHEMA_INVALID",
            "$",
            "Project root must be an object",
        );
        return build_val_result(errors, warnings, JsonValue::object());
    }
    if proj.data.get("schema_version").and_then(|v| v.as_str()) != Some("1.0") {
        push_err(
            &mut errors,
            "FREHM_E_SCHEMA_INVALID",
            "schema_version",
            "schema_version must be '1.0'",
        );
    }
    match proj.data.get("project_id").and_then(|v| v.as_str()) {
        Some(s) if !s.is_empty() => {}
        _ => push_err(
            &mut errors,
            "FREHM_E_SCHEMA_INVALID",
            "project_id",
            "project_id must be non-empty string",
        ),
    }
    match proj.data.get("revision").and_then(|v| v.as_i64()) {
        Some(r) if r >= 0 => {}
        _ => push_err(
            &mut errors,
            "FREHM_E_SCHEMA_INVALID",
            "revision",
            "revision must be integer >= 0",
        ),
    }

    match proj.data.get("canvas") {
        Some(c) if c.as_object().is_some() => {
            match c.get("width").and_then(|v| v.as_i64()) {
                Some(w) if (16..=16384).contains(&w) => {}
                _ => push_err(
                    &mut errors,
                    "FREHM_E_SCHEMA_INVALID",
                    "canvas/width",
                    "canvas.width must be integer in [16, 16384]",
                ),
            }
            match c.get("height").and_then(|v| v.as_i64()) {
                Some(h) if (16..=16384).contains(&h) => {}
                _ => push_err(
                    &mut errors,
                    "FREHM_E_SCHEMA_INVALID",
                    "canvas/height",
                    "canvas.height must be integer in [16, 16384]",
                ),
            }
            match c.get("fps_num").and_then(|v| v.as_i64()) {
                Some(n) if n >= 1 => {}
                _ => push_err(
                    &mut errors,
                    "FREHM_E_SCHEMA_INVALID",
                    "canvas/fps_num",
                    "canvas.fps_num must be integer >= 1",
                ),
            }
            match c.get("fps_den").and_then(|v| v.as_i64()) {
                Some(d) if d >= 1 => {}
                _ => push_err(
                    &mut errors,
                    "FREHM_E_SCHEMA_INVALID",
                    "canvas/fps_den",
                    "canvas.fps_den must be integer >= 1",
                ),
            }
            if let Some(bg) = c.get("bg_rgb") {
                let ok = bg
                    .as_array()
                    .map(|a| {
                        a.len() == 3
                            && a.iter().all(|x| {
                                x.as_i64().map(|v| (0..=255).contains(&v)).unwrap_or(false)
                            })
                    })
                    .unwrap_or(false);
                if !ok {
                    push_err(
                        &mut errors,
                        "FREHM_E_SCHEMA_INVALID",
                        "canvas/bg_rgb",
                        "bg_rgb must be 3 integers in [0, 255]",
                    );
                }
            }
            if let Some(tm) = c.get("timing_mode") {
                if !matches!(tm.as_str(), Some("cfr") | Some("vfr_passthrough")) {
                    push_err(
                        &mut errors,
                        "FREHM_E_SCHEMA_INVALID",
                        "canvas/timing_mode",
                        "timing_mode must be cfr or vfr_passthrough",
                    );
                }
            }
        }
        _ => push_err(
            &mut errors,
            "FREHM_E_SCHEMA_INVALID",
            "canvas",
            "canvas object is required",
        ),
    }

    match proj.data.get("assets").and_then(|v| v.as_object()) {
        Some(assets) => {
            for (k, a) in assets {
                if a.as_object().is_none() {
                    push_err(
                        &mut errors,
                        "FREHM_E_SCHEMA_INVALID",
                        &format!("assets/{}", k),
                        "Asset entry must be object",
                    );
                    continue;
                }
                let ok_id = a
                    .get("id")
                    .and_then(|v| v.as_str())
                    .map(|s| !s.is_empty())
                    .unwrap_or(false);
                let ok_kind = matches!(
                    a.get("kind").and_then(|v| v.as_str()),
                    Some("video" | "image" | "audio" | "font")
                );
                let ok_path = a
                    .get("path")
                    .and_then(|v| v.as_str())
                    .map(|s| !s.is_empty())
                    .unwrap_or(false);
                if !ok_id || !ok_kind || !ok_path {
                    push_err(
                        &mut errors,
                        "FREHM_E_SCHEMA_INVALID",
                        &format!("assets/{}", k),
                        "Asset requires non-empty id, valid kind, and non-empty path",
                    );
                }
            }
        }
        None => push_err(
            &mut errors,
            "FREHM_E_SCHEMA_INVALID",
            "assets",
            "assets object is required",
        ),
    }

    match proj.data.get("tracks").and_then(|v| v.as_array()) {
        Some(tracks) => {
            for (ti, t) in tracks.iter().enumerate() {
                if t.as_object().is_none() {
                    push_err(
                        &mut errors,
                        "FREHM_E_SCHEMA_INVALID",
                        &format!("tracks/{}", ti),
                        "Track must be object",
                    );
                    continue;
                }
                if !t
                    .get("id")
                    .and_then(|v| v.as_str())
                    .map(|s| !s.is_empty())
                    .unwrap_or(false)
                {
                    push_err(
                        &mut errors,
                        "FREHM_E_SCHEMA_INVALID",
                        &format!("tracks/{}/id", ti),
                        "Track id required",
                    );
                }
                if !matches!(
                    t.get("kind").and_then(|v| v.as_str()),
                    Some("video" | "image" | "subtitle" | "audio")
                ) {
                    push_err(
                        &mut errors,
                        "FREHM_E_SCHEMA_INVALID",
                        &format!("tracks/{}/kind", ti),
                        "Invalid track kind",
                    );
                }
                if let Some(z) = t.get("z_index") {
                    if z.as_i64().is_none() {
                        push_err(
                            &mut errors,
                            "FREHM_E_SCHEMA_INVALID",
                            &format!("tracks/{}/z_index", ti),
                            "z_index must be int",
                        );
                    }
                }
                if let Some(m) = t.get("muted") {
                    if m.as_bool().is_none() {
                        push_err(
                            &mut errors,
                            "FREHM_E_SCHEMA_INVALID",
                            &format!("tracks/{}/muted", ti),
                            "muted must be bool",
                        );
                    }
                }
                match t.get("clips").and_then(|v| v.as_array()) {
                    Some(clips) => {
                        for (ci, c) in clips.iter().enumerate() {
                            let cp = format!("tracks/{}/clips/{}", ti, ci);
                            if c.as_object().is_none() {
                                push_err(
                                    &mut errors,
                                    "FREHM_E_SCHEMA_INVALID",
                                    &cp,
                                    "Clip must be object",
                                );
                                continue;
                            }
                            if !c
                                .get("id")
                                .and_then(|v| v.as_str())
                                .map(|s| !s.is_empty())
                                .unwrap_or(false)
                            {
                                push_err(
                                    &mut errors,
                                    "FREHM_E_SCHEMA_INVALID",
                                    &format!("{}/id", cp),
                                    "Clip id required",
                                );
                            }
                            match c.get("timeline_start") {
                                Some(v) if is_valid_time_value_schema(v) => {}
                                _ => push_err(
                                    &mut errors,
                                    "FREHM_E_SCHEMA_INVALID",
                                    &format!("{}/timeline_start", cp),
                                    "timeline_start required",
                                ),
                            }
                            match c.get("duration") {
                                Some(v) if is_valid_time_value_schema(v) => {}
                                _ => push_err(
                                    &mut errors,
                                    "FREHM_E_SCHEMA_INVALID",
                                    &format!("{}/duration", cp),
                                    "duration required",
                                ),
                            }
                        }
                    }
                    None => push_err(
                        &mut errors,
                        "FREHM_E_SCHEMA_INVALID",
                        &format!("tracks/{}/clips", ti),
                        "Track clips array required",
                    ),
                }
            }
        }
        None => push_err(
            &mut errors,
            "FREHM_E_SCHEMA_INVALID",
            "tracks",
            "tracks array is required",
        ),
    }

    if let Some(h) = proj.data.get("history") {
        if h.as_object().is_none() {
            push_err(
                &mut errors,
                "FREHM_E_SCHEMA_INVALID",
                "history",
                "history must be object",
            );
        } else {
            if let Some(u) = h.get("undo_stack") {
                if u.as_array().is_none() {
                    push_err(
                        &mut errors,
                        "FREHM_E_SCHEMA_INVALID",
                        "history/undo_stack",
                        "undo_stack must be array",
                    );
                }
            }
            if let Some(r) = h.get("redo_stack") {
                if r.as_array().is_none() {
                    push_err(
                        &mut errors,
                        "FREHM_E_SCHEMA_INVALID",
                        "history/redo_stack",
                        "redo_stack must be array",
                    );
                }
            }
        }
    }

    if !errors.is_empty() {
        return build_val_result(errors, warnings, JsonValue::object());
    }

    // 2. Semantic + resource cap checks
    normalize_project_data(&mut proj.data);
    let fps = proj.fps_fraction();
    let canvas = proj.data.get("canvas").unwrap();
    let cw = canvas.get("width").and_then(|v| v.as_i64()).unwrap();
    let ch = canvas.get("height").and_then(|v| v.as_i64()).unwrap();
    if cw > MAX_CANVAS_WIDTH || ch > MAX_CANVAS_HEIGHT || cw * ch > MAX_CANVAS_PIXELS {
        push_err(
            &mut errors,
            "FREHM_E_RESOURCE_LIMIT",
            "canvas",
            format!(
                "Canvas {}x{} exceeds enforced hard cap ({} px)",
                cw, ch, MAX_CANVAS_PIXELS
            ),
        );
    }
    if fps > Rat::from_int(MAX_FPS as i128) {
        push_err(
            &mut errors,
            "FREHM_E_RESOURCE_LIMIT",
            "canvas/fps_num",
            format!("Canvas FPS exceeds enforced hard cap ({} fps)", MAX_FPS),
        );
    }
    let sr = canvas
        .get("sample_rate")
        .and_then(|v| v.as_i64())
        .unwrap_or(48000);
    if !(MIN_SAMPLE_RATE..=MAX_SAMPLE_RATE).contains(&sr) {
        push_err(
            &mut errors,
            "FREHM_E_RESOURCE_LIMIT",
            "canvas/sample_rate",
            format!("sample_rate {} outside enforced hard cap", sr),
        );
    }
    let ch_n = canvas.get("channels").and_then(|v| v.as_i64()).unwrap_or(2);
    if !(1..=MAX_AUDIO_CHANNELS).contains(&ch_n) {
        push_err(
            &mut errors,
            "FREHM_E_RESOURCE_LIMIT",
            "canvas/channels",
            format!("channels {} outside enforced hard cap", ch_n),
        );
    }
    let assets_obj = proj.data.get("assets").and_then(|v| v.as_object()).unwrap();
    if assets_obj.len() > MAX_ASSETS {
        push_err(
            &mut errors,
            "FREHM_E_RESOURCE_LIMIT",
            "assets",
            format!(
                "Asset count {} exceeds enforced hard cap ({})",
                assets_obj.len(),
                MAX_ASSETS
            ),
        );
    }
    let tracks_arr = proj.data.get("tracks").and_then(|v| v.as_array()).unwrap();
    if tracks_arr.len() > MAX_TRACKS {
        push_err(
            &mut errors,
            "FREHM_E_RESOURCE_LIMIT",
            "tracks",
            format!(
                "Track count {} exceeds enforced hard cap ({})",
                tracks_arr.len(),
                MAX_TRACKS
            ),
        );
    }
    if cw % 2 != 0 || ch % 2 != 0 {
        warnings.push(JsonValue::Str(
            "Canvas dimensions are not even; H.264 yuv420p export requires even width/height"
                .into(),
        ));
    }

    for (key, asset) in assets_obj {
        if asset.get("id").and_then(|v| v.as_str()) != Some(key.as_str()) {
            push_err(
                &mut errors,
                "FREHM_E_SCHEMA_INVALID",
                &format!("assets/{}", key),
                format!("Asset key {:?} does not match asset.id", key),
            );
        }
        if check_assets_exist {
            if let Some(raw_p) = asset.get("path").and_then(|v| v.as_str()) {
                if let Ok(rp) = proj.resolve_asset_path(raw_p) {
                    if !rp.is_file() {
                        push_err(
                            &mut errors,
                            "FREHM_E_MEDIA_MISSING",
                            &format!("assets/{}/path", key),
                            format!("Asset file does not exist: {}", rp.display()),
                        );
                    }
                }
            }
        }
    }

    let mut seen_track_ids: HashSet<String> = HashSet::new();
    let mut seen_clip_ids: HashSet<String> = HashSet::new();
    let mut total_clips = 0usize;

    for (ti, track) in tracks_arr.iter().enumerate() {
        let tid = track
            .get("id")
            .and_then(|v| v.as_str())
            .unwrap()
            .to_string();
        let tkind = track.get("kind").and_then(|v| v.as_str()).unwrap();
        if !seen_track_ids.insert(tid.clone()) {
            push_err(
                &mut errors,
                "FREHM_E_DUPLICATE_ID",
                &format!("tracks/{}/id", ti),
                format!("Duplicate track id: {:?}", tid),
            );
        }
        for (ci, clip) in track
            .get("clips")
            .and_then(|v| v.as_array())
            .unwrap()
            .iter()
            .enumerate()
        {
            total_clips += 1;
            let cpath = format!("tracks/{}/clips/{}", ti, ci);
            let cid = clip.get("id").and_then(|v| v.as_str()).unwrap().to_string();
            if !seen_clip_ids.insert(cid.clone()) {
                push_err(
                    &mut errors,
                    "FREHM_E_DUPLICATE_ID",
                    &format!("{}/id", cpath),
                    format!("Duplicate clip id: {:?}", cid),
                );
            }
            match (
                time_value_to_frames(clip.get("timeline_start").unwrap(), fps, "timeline_start"),
                time_value_to_frames(clip.get("duration").unwrap(), fps, "duration"),
            ) {
                (Ok(st), Ok(dur)) => {
                    if st < 0 {
                        push_err(
                            &mut errors,
                            "FREHM_E_INVALID_RANGE",
                            &format!("{}/timeline_start", cpath),
                            format!("timeline_start must be >= 0, got {}", st),
                        );
                    }
                    if dur <= 0 {
                        push_err(
                            &mut errors,
                            "FREHM_E_INVALID_RANGE",
                            &format!("{}/duration", cpath),
                            format!("duration must be > 0, got {}", dur),
                        );
                    }
                }
                (Err(e), _) | (_, Err(e)) => push_err(&mut errors, &e.code, &cpath, e.message),
            }

            if matches!(tkind, "video" | "image" | "audio") {
                let aid = clip.get("asset_id").and_then(|v| v.as_str()).unwrap_or("");
                match proj.data.get("assets").and_then(|a| a.get(aid)) {
                    None => push_err(
                        &mut errors,
                        "FREHM_E_NOT_FOUND",
                        &format!("{}/asset_id", cpath),
                        format!("Clip {:?} references unknown asset_id {:?}", cid, aid),
                    ),
                    Some(asset) => {
                        let akind = asset.get("kind").and_then(|v| v.as_str()).unwrap_or("");
                        if tkind == "audio" && !matches!(akind, "audio" | "video") {
                            push_err(
                                &mut errors,
                                "FREHM_E_SCHEMA_INVALID",
                                &format!("{}/asset_id", cpath),
                                format!("Audio clip {:?} cannot reference {:?} asset", cid, akind),
                            );
                        } else if matches!(tkind, "video" | "image") && akind != tkind {
                            push_err(
                                &mut errors,
                                "FREHM_E_SCHEMA_INVALID",
                                &format!("{}/asset_id", cpath),
                                format!(
                                    "{} clip {:?} cannot reference {:?} asset",
                                    tkind, cid, akind
                                ),
                            );
                        }
                    }
                }
            }

            if tkind == "subtitle" {
                if clip.get("text").and_then(|v| v.as_str()).is_none() {
                    push_err(
                        &mut errors,
                        "FREHM_E_SCHEMA_INVALID",
                        &format!("{}/text", cpath),
                        format!("Subtitle clip {:?} must have string text", cid),
                    );
                }
                let align = clip.get("align").and_then(|v| v.as_str()).unwrap_or("left");
                if !matches!(align, "left" | "center" | "right") {
                    push_err(
                        &mut errors,
                        "FREHM_E_SCHEMA_INVALID",
                        &format!("{}/align", cpath),
                        format!("Invalid subtitle align: {:?}", align),
                    );
                }
                if let Some(fs_v) = clip.get("font_size") {
                    match fs_v.as_i64() {
                        Some(fs) if (8..=400).contains(&fs) => {}
                        _ => push_err(
                            &mut errors,
                            "FREHM_E_INVALID_RANGE",
                            &format!("{}/font_size", cpath),
                            "font_size must be integer in [8, 400]",
                        ),
                    }
                }
                if check_assets_exist {
                    if let Some(fp) = clip.get("font_path").and_then(|v| v.as_str()) {
                        if !fp.is_empty() {
                            if let Ok(rp) = proj.resolve_asset_path(fp) {
                                if !rp.is_file() {
                                    push_err(
                                        &mut errors,
                                        "FREHM_E_MEDIA_MISSING",
                                        &format!("{}/font_path", cpath),
                                        format!("Font file does not exist: {}", rp.display()),
                                    );
                                }
                            }
                        }
                    }
                }
            }

            if let Some(sp) = clip.get("speed") {
                if let Err(e) = parse_speed_fraction(sp, "speed") {
                    push_err(&mut errors, &e.code, &format!("{}/speed", cpath), e.message);
                }
            }

            if let Some(si_raw) = clip.get("source_in") {
                if !si_raw.is_null() {
                    match normalize_source_bound(si_raw, "source_in") {
                        Ok(si_norm) => {
                            let si_val = match &si_norm {
                                JsonValue::Int(i) => Rat::from_int(*i as i128),
                                JsonValue::Array(a) => Rat::new(
                                    a[0].as_i64().unwrap() as i128,
                                    a[1].as_i64().unwrap() as i128,
                                ),
                                _ => Rat::zero(),
                            };
                            if si_val.num < 0 {
                                push_err(
                                    &mut errors,
                                    "FREHM_E_INVALID_RANGE",
                                    &format!("{}/source_in", cpath),
                                    "source_in must be >= 0",
                                );
                            }
                            if let Some(so_raw) = clip.get("source_out") {
                                if !so_raw.is_null() {
                                    match normalize_source_bound(so_raw, "source_out") {
                                        Ok(so_norm) => {
                                            match (&si_norm, &so_norm) {
                                                (JsonValue::Int(a), JsonValue::Int(b))
                                                    if b <= a =>
                                                {
                                                    push_err(&mut errors, "FREHM_E_INVALID_RANGE", &format!("{}/source_out", cpath), format!("source_out ({}) must be > source_in ({})", b, a));
                                                }
                                                (JsonValue::Array(a), JsonValue::Array(b)) => {
                                                    let ra = Rat::new(
                                                        a[0].as_i64().unwrap() as i128,
                                                        a[1].as_i64().unwrap() as i128,
                                                    );
                                                    let rb = Rat::new(
                                                        b[0].as_i64().unwrap() as i128,
                                                        b[1].as_i64().unwrap() as i128,
                                                    );
                                                    if rb <= ra {
                                                        push_err(
                                                            &mut errors,
                                                            "FREHM_E_INVALID_RANGE",
                                                            &format!("{}/source_out", cpath),
                                                            "source_out must be > source_in",
                                                        );
                                                    }
                                                }
                                                _ => {}
                                            }
                                        }
                                        Err(e) => push_err(&mut errors, &e.code, &cpath, e.message),
                                    }
                                }
                            }
                        }
                        Err(e) => push_err(&mut errors, &e.code, &cpath, e.message),
                    }
                }
            }

            if let Some(tr) = clip.get("transform").filter(|v| v.as_object().is_some()) {
                if let Some(rot_v) = tr.get("rotation_deg") {
                    match rot_v.as_i64() {
                        Some(r) if matches!(r.rem_euclid(360), 0 | 90 | 180 | 270) => {}
                        _ => push_err(
                            &mut errors,
                            "FREHM_E_SCHEMA_INVALID",
                            &format!("{}/transform/rotation_deg", cpath),
                            "rotation_deg must be 0/90/180/270",
                        ),
                    }
                }
                if let Some(rm) = tr.get("resize_mode").and_then(|v| v.as_str()) {
                    if !matches!(rm, "exact" | "stretch" | "cover" | "contain") {
                        push_err(
                            &mut errors,
                            "FREHM_E_SCHEMA_INVALID",
                            &format!("{}/transform/resize_mode", cpath),
                            format!("Invalid resize_mode: {:?}", rm),
                        );
                    }
                }
                if let Some(anc) = tr.get("anchor").and_then(|v| v.as_str()) {
                    if !matches!(
                        anc,
                        "top_left" | "top_right" | "bottom_left" | "bottom_right" | "center"
                    ) {
                        push_err(
                            &mut errors,
                            "FREHM_E_SCHEMA_INVALID",
                            &format!("{}/transform/anchor", cpath),
                            format!("Invalid anchor: {:?}", anc),
                        );
                    }
                }
                if let Some(op_v) = tr.get("opacity") {
                    match op_v.as_f64() {
                        Some(op) if (0.0..=1.0).contains(&op) => {}
                        _ => push_err(
                            &mut errors,
                            "FREHM_E_INVALID_RANGE",
                            &format!("{}/transform/opacity", cpath),
                            "opacity must be in [0.0, 1.0]",
                        ),
                    }
                }
                if let Some(crop) = tr.get("crop") {
                    if !crop.is_null() {
                        match crop.as_array() {
                            Some(arr)
                                if arr.len() == 4 && arr.iter().all(|v| v.as_i64().is_some()) =>
                            {
                                let (cx, cy, cw_c, ch_c) = (
                                    arr[0].as_i64().unwrap(),
                                    arr[1].as_i64().unwrap(),
                                    arr[2].as_i64().unwrap(),
                                    arr[3].as_i64().unwrap(),
                                );
                                if cx < 0 || cy < 0 || cw_c <= 0 || ch_c <= 0 {
                                    push_err(
                                        &mut errors,
                                        "FREHM_E_INVALID_RANGE",
                                        &format!("{}/transform/crop", cpath),
                                        "Invalid crop rectangle",
                                    );
                                }
                            }
                            _ => push_err(
                                &mut errors,
                                "FREHM_E_SCHEMA_INVALID",
                                &format!("{}/transform/crop", cpath),
                                "crop must be [x, y, w, h] integers",
                            ),
                        }
                    }
                }
            }

            if let Some(anc) = clip.get("anchor").and_then(|v| v.as_str()) {
                if !matches!(
                    anc,
                    "top_left" | "top_right" | "bottom_left" | "bottom_right" | "center"
                ) {
                    push_err(
                        &mut errors,
                        "FREHM_E_SCHEMA_INVALID",
                        &format!("{}/anchor", cpath),
                        format!("Invalid anchor: {:?}", anc),
                    );
                }
            }
            if let Some(op_v) = clip.get("opacity") {
                match op_v.as_f64() {
                    Some(op) if (0.0..=1.0).contains(&op) => {}
                    _ => push_err(
                        &mut errors,
                        "FREHM_E_INVALID_RANGE",
                        &format!("{}/opacity", cpath),
                        "opacity must be in [0.0, 1.0]",
                    ),
                }
            }
            if let Some(trans) = clip
                .get("transition_in")
                .filter(|v| v.as_object().is_some())
            {
                let tt = trans.get("type").and_then(|v| v.as_str()).unwrap_or("none");
                if !matches!(tt, "none" | "crossfade") {
                    push_err(
                        &mut errors,
                        "FREHM_E_SCHEMA_INVALID",
                        &format!("{}/transition_in/type", cpath),
                        format!("Invalid transition_in type: {:?}", tt),
                    );
                }
                if let Some(td_v) = trans.get("duration_frames") {
                    if !td_v.as_i64().map(|d| d >= 0).unwrap_or(false) {
                        push_err(
                            &mut errors,
                            "FREHM_E_INVALID_RANGE",
                            &format!("{}/transition_in/duration_frames", cpath),
                            "transition_in.duration_frames must be >= 0",
                        );
                    }
                }
            }
            if let Some(kfs) = clip.get("keyframes") {
                if !kfs.is_null() {
                    match kfs.as_array() {
                        Some(arr) => {
                            for (ki, kf) in arr.iter().enumerate() {
                                if kf.as_object().is_none()
                                    || kf.get("time_offset_frames").is_none()
                                {
                                    push_err(
                                        &mut errors,
                                        "FREHM_E_SCHEMA_INVALID",
                                        &format!("{}/keyframes/{}", cpath, ki),
                                        "Keyframe must contain time_offset_frames",
                                    );
                                    continue;
                                }
                                if !kf
                                    .get("time_offset_frames")
                                    .and_then(|v| v.as_i64())
                                    .map(|t| t >= 0)
                                    .unwrap_or(false)
                                {
                                    push_err(
                                        &mut errors,
                                        "FREHM_E_INVALID_RANGE",
                                        &format!("{}/keyframes/{}/time_offset_frames", cpath, ki),
                                        "time_offset_frames must be >= 0",
                                    );
                                }
                                for kprop in ["x", "y", "opacity", "scale"] {
                                    if let Some(kv) = kf.get(kprop) {
                                        if !kv.is_null() && kv.as_f64().is_none() {
                                            push_err(
                                                &mut errors,
                                                "FREHM_E_INVALID_RANGE",
                                                &format!("{}/keyframes/{}/{}", cpath, ki, kprop),
                                                format!("Keyframe {} must be finite number", kprop),
                                            );
                                        }
                                    }
                                }
                            }
                        }
                        None => push_err(
                            &mut errors,
                            "FREHM_E_SCHEMA_INVALID",
                            &format!("{}/keyframes", cpath),
                            "keyframes must be a list",
                        ),
                    }
                }
            }
            for gfield in ["gain_db", "audio_gain_db"] {
                if let Some(gv) = clip.get(gfield) {
                    if !gv.is_null() {
                        match gv.as_f64() {
                            Some(g) if (-120.0..=36.0).contains(&g) => {}
                            _ => push_err(
                                &mut errors,
                                "FREHM_E_INVALID_RANGE",
                                &format!("{}/{}", cpath, gfield),
                                format!("{} must be in [-120, 36]", gfield),
                            ),
                        }
                    }
                }
            }
        }
    }

    if total_clips > MAX_CLIPS {
        push_err(
            &mut errors,
            "FREHM_E_RESOURCE_LIMIT",
            "tracks",
            format!(
                "Total clip count {} exceeds enforced hard cap ({})",
                total_clips, MAX_CLIPS
            ),
        );
    }

    if errors.is_empty() {
        let dur_f = proj.timeline_duration_frames();
        let dur_sec = (Rat::from_int(dur_f as i128) / fps).to_f64();
        if dur_sec > MAX_TIMELINE_SECONDS as f64 {
            push_err(
                &mut errors,
                "FREHM_E_RESOURCE_LIMIT",
                "tracks",
                format!(
                    "Timeline duration {:.2}s exceeds enforced hard cap ({}s)",
                    dur_sec, MAX_TIMELINE_SECONDS
                ),
            );
        }
    }

    let summary = if errors.is_empty() {
        let dur_f = proj.timeline_duration_frames();
        let dur_s = (Rat::from_int(dur_f as i128) / fps).to_f64();
        JsonValue::Object(vec![
            (
                "project_id".into(),
                JsonValue::Str(proj.project_id().into()),
            ),
            ("revision".into(), JsonValue::Int(proj.revision())),
            (
                "canvas".into(),
                proj.data
                    .get("canvas")
                    .cloned()
                    .unwrap_or_else(JsonValue::object),
            ),
            (
                "asset_count".into(),
                JsonValue::Int(assets_obj.len() as i64),
            ),
            (
                "track_count".into(),
                JsonValue::Int(tracks_arr.len() as i64),
            ),
            ("clip_count".into(), JsonValue::Int(total_clips as i64)),
            ("duration_frames".into(), JsonValue::Int(dur_f)),
            ("duration_seconds".into(), JsonValue::Float(dur_s)),
        ])
    } else {
        JsonValue::object()
    };

    build_val_result(errors, warnings, summary)
}

fn build_val_result(
    errors: Vec<JsonValue>,
    warnings: Vec<JsonValue>,
    summary: JsonValue,
) -> JsonValue {
    JsonValue::Object(vec![
        ("ok".into(), JsonValue::Bool(errors.is_empty())),
        ("errors".into(), JsonValue::Array(errors)),
        ("warnings".into(), JsonValue::Array(warnings)),
        ("summary".into(), summary),
    ])
}

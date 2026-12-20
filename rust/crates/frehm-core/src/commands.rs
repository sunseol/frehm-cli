//! Atomic batch command processor, POSIX flock CAS, split invariance, undo/redo, and safe save/reload.

use std::collections::BTreeMap;
use std::fs::{self, File};
use std::io::Write;
use std::path::{Path, PathBuf};

use crate::error::{FrehmError, FrehmResult};
use crate::json::{parse_json, JsonValue};
use crate::model::{
    normalize_project_data, normalize_source_bound, parse_speed_fraction, time_value_to_frames,
    validate_project, Project,
};
use crate::path_safety::{
    acquire_project_lock, canonicalize_existing_or_lexical, check_safe_output_path, current_pid,
    unique_nonce,
};
use crate::timebase::{parse_rational_json, round_half_away_from_zero, Rat};

pub const MAX_HISTORY_DEPTH: usize = 100;

/// Piecewise-linear keyframe evaluation using exact rational interpolation (matches Python compositor.py).
pub fn evaluate_keyframes(
    keyframes: &[JsonValue],
    local_frame: i64,
    defaults: &BTreeMap<String, f64>,
) -> BTreeMap<String, f64> {
    let mut out = defaults.clone();
    if keyframes.is_empty() {
        return out;
    }
    let mut ordered: Vec<&JsonValue> = keyframes.iter().collect();
    ordered.sort_by_key(|k| {
        k.get("time_offset_frames")
            .and_then(|v| v.as_i64())
            .unwrap_or(0)
    });
    for prop in defaults.keys() {
        let pts: Vec<(i64, f64)> = ordered
            .iter()
            .filter_map(|k| {
                let t = k.get("time_offset_frames").and_then(|v| v.as_i64())?;
                let v = k.get(prop).and_then(|x| x.as_f64())?;
                Some((t, v))
            })
            .collect();
        if pts.is_empty() {
            continue;
        }
        if local_frame <= pts[0].0 {
            out.insert(prop.clone(), pts[0].1);
            continue;
        }
        if local_frame >= pts[pts.len() - 1].0 {
            out.insert(prop.clone(), pts[pts.len() - 1].1);
            continue;
        }
        for w in pts.windows(2) {
            let (t0, v0) = w[0];
            let (t1, v1) = w[1];
            if t0 <= local_frame && local_frame <= t1 {
                if t1 == t0 {
                    out.insert(prop.clone(), v1);
                } else {
                    let f0 = Rat::from_f64_limit(v0, 1_000_000).unwrap_or_else(|_| Rat::zero());
                    let f1 = Rat::from_f64_limit(v1, 1_000_000).unwrap_or_else(|_| Rat::zero());
                    let exact =
                        f0 + (f1 - f0) * Rat::new((local_frame - t0) as i128, (t1 - t0) as i128);
                    out.insert(prop.clone(), exact.to_f64());
                }
                break;
            }
        }
    }
    out
}

fn snapshot_state(proj: &Project) -> JsonValue {
    JsonValue::Object(vec![
        (
            "schema_version".into(),
            proj.data
                .get("schema_version")
                .cloned()
                .unwrap_or(JsonValue::Str("1.0".into())),
        ),
        (
            "project_id".into(),
            proj.data
                .get("project_id")
                .cloned()
                .unwrap_or(JsonValue::Str(String::new())),
        ),
        (
            "canvas".into(),
            proj.data
                .get("canvas")
                .cloned()
                .unwrap_or_else(JsonValue::object),
        ),
        (
            "assets".into(),
            proj.data
                .get("assets")
                .cloned()
                .unwrap_or_else(JsonValue::object),
        ),
        (
            "tracks".into(),
            proj.data
                .get("tracks")
                .cloned()
                .unwrap_or(JsonValue::Array(Vec::new())),
        ),
    ])
}

fn restore_state(proj: &mut Project, snap: &JsonValue) {
    for k in ["schema_version", "project_id", "canvas", "assets", "tracks"] {
        if let Some(v) = snap.get(k) {
            proj.data.insert(k, v.clone());
        }
    }
}

fn find_clip_indices(proj: &Project, clip_id: &str) -> Option<(usize, usize)> {
    let tracks = proj.data.get("tracks")?.as_array()?;
    for (ti, t) in tracks.iter().enumerate() {
        if let Some(clips) = t.get("clips").and_then(|v| v.as_array()) {
            for (ci, c) in clips.iter().enumerate() {
                if c.get("id").and_then(|v| v.as_str()) == Some(clip_id) {
                    return Some((ti, ci));
                }
            }
        }
    }
    None
}

fn find_track_index(proj: &Project, track_id: &str) -> Option<usize> {
    let tracks = proj.data.get("tracks")?.as_array()?;
    tracks
        .iter()
        .position(|t| t.get("id").and_then(|v| v.as_str()) == Some(track_id))
}

fn resolve_clip_source_fps(
    proj: &mut Project,
    track_idx: usize,
    clip_idx: usize,
) -> FrehmResult<Rat> {
    let track_kind = proj
        .data
        .get("tracks")
        .and_then(|v| v.as_array())
        .and_then(|t| t.get(track_idx))
        .and_then(|t| t.get("kind"))
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_string();
    if track_kind != "video" {
        return Ok(proj.fps_fraction());
    }
    let clip = &proj.data.get("tracks").unwrap().as_array().unwrap()[track_idx]
        .get("clips")
        .unwrap()
        .as_array()
        .unwrap()[clip_idx];
    if let Some(sf) = clip.get("source_fps") {
        if !sf.is_null() {
            return parse_rational_json(sf, "source_fps");
        }
    }
    let aid = clip
        .get("asset_id")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_string();
    if !aid.is_empty() {
        if let Some(asset) = proj.data.get("assets").and_then(|a| a.get(&aid)) {
            if let Some(meta) = asset.get("meta") {
                if let (Some(fn_v), Some(fd_v)) = (
                    meta.get("fps_num").and_then(|v| v.as_i64()),
                    meta.get("fps_den").and_then(|v| v.as_i64()),
                ) {
                    if fn_v > 0 && fd_v > 0 {
                        return Ok(Rat::new(fn_v as i128, fd_v as i128));
                    }
                }
            }
            if let Some(raw_p) = asset.get("path").and_then(|v| v.as_str()) {
                if let Ok(rp) = proj.resolve_asset_path(raw_p) {
                    if rp.is_file() {
                        if let Some((fn_v, fd_v, fc)) = probe_video_fps_via_ffprobe(&rp) {
                            if let Some(assets_mut) = proj.data.get_mut("assets") {
                                if let Some(a_mut) = assets_mut.get_mut(&aid) {
                                    if !a_mut.contains_key("meta") {
                                        a_mut.insert("meta", JsonValue::object());
                                    }
                                    if let Some(m) = a_mut.get_mut("meta") {
                                        m.insert("fps_num", JsonValue::Int(fn_v));
                                        m.insert("fps_den", JsonValue::Int(fd_v));
                                        m.insert("frame_count", JsonValue::Int(fc));
                                    }
                                }
                            }
                            return Ok(Rat::new(fn_v as i128, fd_v as i128));
                        }
                    }
                }
            }
        }
    }
    Ok(proj.fps_fraction())
}

fn probe_video_fps_via_ffprobe(path: &Path) -> Option<(i64, i64, i64)> {
    let out = std::process::Command::new("ffprobe")
        .args([
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=avg_frame_rate,r_frame_rate,nb_frames",
            "-of",
            "json",
        ])
        .arg(path)
        .output()
        .ok()?;
    if !out.status.success() {
        return None;
    }
    let text = std::str::from_utf8(&out.stdout).ok()?;
    let j = parse_json(text).ok()?;
    let s = j.get("streams")?.as_array()?.first()?;
    let avg = s
        .get("avg_frame_rate")
        .and_then(|v| v.as_str())
        .unwrap_or("");
    let rr = s
        .get("r_frame_rate")
        .and_then(|v| v.as_str())
        .unwrap_or("30/1");
    let rate_s = if !avg.is_empty() && avg != "0/0" && avg != "0" {
        avg
    } else {
        rr
    };
    let r = crate::timebase::parse_rational_str(rate_s, "fps").ok()?;
    let fc = s
        .get("nb_frames")
        .and_then(|v| v.as_str())
        .and_then(|s| s.parse::<i64>().ok())
        .unwrap_or(0);
    Some((r.num as i64, r.den as i64, fc))
}

fn source_bound_to_seconds(val: &JsonValue, source_fps: Rat, field_name: &str) -> FrehmResult<Rat> {
    if let Some(i) = val.as_i64() {
        return Ok(Rat::from_int(i as i128) / source_fps);
    }
    parse_rational_json(val, field_name)
}

fn setdefault(obj: &mut JsonValue, key: &str, val: JsonValue) {
    if !obj.contains_key(key) {
        obj.insert(key, val);
    }
}

fn normalize_video_clip(raw: &JsonValue, canvas: &JsonValue, fps: Rat) -> FrehmResult<JsonValue> {
    let mut c = raw.clone();
    let st = time_value_to_frames(
        c.get("timeline_start")
            .ok_or_else(|| FrehmError::new("FREHM_E_SCHEMA_INVALID", "timeline_start required"))?,
        fps,
        "timeline_start",
    )?;
    let dur = time_value_to_frames(
        c.get("duration")
            .ok_or_else(|| FrehmError::new("FREHM_E_SCHEMA_INVALID", "duration required"))?,
        fps,
        "duration",
    )?;
    c.insert("timeline_start", JsonValue::Int(st));
    c.insert("duration", JsonValue::Int(dur));
    let si = c.get("source_in").cloned().unwrap_or(JsonValue::Int(0));
    c.insert("source_in", normalize_source_bound(&si, "source_in")?);
    if let Some(so) = c.get("source_out").cloned() {
        if !so.is_null() {
            c.insert("source_out", normalize_source_bound(&so, "source_out")?);
        }
    }
    setdefault(&mut c, "speed", JsonValue::Float(1.0));
    if !c.contains_key("transform") || c.get("transform").and_then(|v| v.as_object()).is_none() {
        c.insert("transform", JsonValue::object());
    }
    let cw = canvas.get("width").and_then(|v| v.as_i64()).unwrap_or(1280);
    let ch = canvas.get("height").and_then(|v| v.as_i64()).unwrap_or(720);
    if let Some(tr) = c.get_mut("transform") {
        setdefault(tr, "rotation_deg", JsonValue::Int(0));
        setdefault(tr, "crop", JsonValue::Null);
        setdefault(tr, "resize_mode", JsonValue::Str("exact".into()));
        setdefault(tr, "width", JsonValue::Int(cw));
        setdefault(tr, "height", JsonValue::Int(ch));
        setdefault(tr, "x", JsonValue::Int(0));
        setdefault(tr, "y", JsonValue::Int(0));
        setdefault(tr, "anchor", JsonValue::Str("top_left".into()));
        setdefault(tr, "opacity", JsonValue::Float(1.0));
    }
    setdefault(&mut c, "keyframes", JsonValue::Array(Vec::new()));
    setdefault(&mut c, "fade_in_frames", JsonValue::Int(0));
    setdefault(&mut c, "fade_out_frames", JsonValue::Int(0));
    setdefault(
        &mut c,
        "transition_in",
        JsonValue::Object(vec![
            ("type".into(), JsonValue::Str("none".into())),
            ("duration_frames".into(), JsonValue::Int(0)),
        ]),
    );
    setdefault(&mut c, "z_index", JsonValue::Int(0));
    setdefault(&mut c, "audio_gain_db", JsonValue::Float(0.0));
    setdefault(&mut c, "audio_muted", JsonValue::Bool(false));
    setdefault(&mut c, "audio_fade_in_ms", JsonValue::Float(0.0));
    setdefault(&mut c, "audio_fade_out_ms", JsonValue::Float(0.0));
    Ok(c)
}

fn normalize_image_clip(raw: &JsonValue, fps: Rat) -> FrehmResult<JsonValue> {
    let mut c = raw.clone();
    let st = time_value_to_frames(
        c.get("timeline_start")
            .ok_or_else(|| FrehmError::new("FREHM_E_SCHEMA_INVALID", "timeline_start required"))?,
        fps,
        "timeline_start",
    )?;
    let dur = time_value_to_frames(
        c.get("duration")
            .ok_or_else(|| FrehmError::new("FREHM_E_SCHEMA_INVALID", "duration required"))?,
        fps,
        "duration",
    )?;
    c.insert("timeline_start", JsonValue::Int(st));
    c.insert("duration", JsonValue::Int(dur));
    setdefault(&mut c, "x", JsonValue::Int(0));
    setdefault(&mut c, "y", JsonValue::Int(0));
    setdefault(&mut c, "anchor", JsonValue::Str("top_left".into()));
    setdefault(&mut c, "opacity", JsonValue::Float(1.0));
    setdefault(&mut c, "rotation_deg", JsonValue::Int(0));
    setdefault(&mut c, "resize_mode", JsonValue::Str("exact".into()));
    setdefault(&mut c, "z_index", JsonValue::Int(0));
    setdefault(&mut c, "keyframes", JsonValue::Array(Vec::new()));
    setdefault(&mut c, "fade_in_frames", JsonValue::Int(0));
    setdefault(&mut c, "fade_out_frames", JsonValue::Int(0));
    Ok(c)
}

fn normalize_subtitle_clip(raw: &JsonValue, fps: Rat) -> FrehmResult<JsonValue> {
    let mut c = raw.clone();
    let st = time_value_to_frames(
        c.get("timeline_start")
            .ok_or_else(|| FrehmError::new("FREHM_E_SCHEMA_INVALID", "timeline_start required"))?,
        fps,
        "timeline_start",
    )?;
    let dur = time_value_to_frames(
        c.get("duration")
            .ok_or_else(|| FrehmError::new("FREHM_E_SCHEMA_INVALID", "duration required"))?,
        fps,
        "duration",
    )?;
    c.insert("timeline_start", JsonValue::Int(st));
    c.insert("duration", JsonValue::Int(dur));
    setdefault(&mut c, "x", JsonValue::Int(40));
    setdefault(&mut c, "y", JsonValue::Int(40));
    setdefault(&mut c, "anchor", JsonValue::Str("top_left".into()));
    setdefault(&mut c, "align", JsonValue::Str("left".into()));
    setdefault(&mut c, "font_size", JsonValue::Int(28));
    setdefault(
        &mut c,
        "fg_rgb",
        JsonValue::Array(vec![
            JsonValue::Int(255),
            JsonValue::Int(255),
            JsonValue::Int(255),
        ]),
    );
    setdefault(
        &mut c,
        "bg_rgba",
        JsonValue::Array(vec![
            JsonValue::Int(0),
            JsonValue::Int(0),
            JsonValue::Int(0),
            JsonValue::Int(180),
        ]),
    );
    setdefault(&mut c, "stroke_px", JsonValue::Int(1));
    setdefault(
        &mut c,
        "stroke_rgb",
        JsonValue::Array(vec![
            JsonValue::Int(0),
            JsonValue::Int(0),
            JsonValue::Int(0),
        ]),
    );
    setdefault(&mut c, "char_spacing", JsonValue::Int(2));
    setdefault(&mut c, "line_spacing", JsonValue::Int(6));
    setdefault(&mut c, "pad_x", JsonValue::Int(10));
    setdefault(&mut c, "pad_y", JsonValue::Int(6));
    setdefault(&mut c, "opacity", JsonValue::Float(1.0));
    setdefault(&mut c, "z_index", JsonValue::Int(0));
    setdefault(&mut c, "keyframes", JsonValue::Array(Vec::new()));
    setdefault(&mut c, "fade_in_frames", JsonValue::Int(0));
    setdefault(&mut c, "fade_out_frames", JsonValue::Int(0));
    Ok(c)
}

fn normalize_audio_clip(raw: &JsonValue, fps: Rat) -> FrehmResult<JsonValue> {
    let mut c = raw.clone();
    let st = time_value_to_frames(
        c.get("timeline_start")
            .ok_or_else(|| FrehmError::new("FREHM_E_SCHEMA_INVALID", "timeline_start required"))?,
        fps,
        "timeline_start",
    )?;
    let dur = time_value_to_frames(
        c.get("duration")
            .ok_or_else(|| FrehmError::new("FREHM_E_SCHEMA_INVALID", "duration required"))?,
        fps,
        "duration",
    )?;
    c.insert("timeline_start", JsonValue::Int(st));
    c.insert("duration", JsonValue::Int(dur));
    let si = c.get("source_in").cloned().unwrap_or(JsonValue::Int(0));
    c.insert("source_in", normalize_source_bound(&si, "source_in")?);
    if let Some(so) = c.get("source_out").cloned() {
        if !so.is_null() {
            c.insert("source_out", normalize_source_bound(&so, "source_out")?);
        }
    }
    setdefault(&mut c, "speed", JsonValue::Float(1.0));
    setdefault(&mut c, "gain_db", JsonValue::Float(0.0));
    setdefault(&mut c, "pan", JsonValue::Float(0.0));
    setdefault(&mut c, "fade_in_ms", JsonValue::Float(0.0));
    setdefault(&mut c, "fade_out_ms", JsonValue::Float(0.0));
    setdefault(&mut c, "muted", JsonValue::Bool(false));
    Ok(c)
}

fn split_keyframes_invariantly(
    kfs: &[JsonValue],
    first_dur: i64,
    clip: &JsonValue,
    track_kind: &str,
) -> (Vec<JsonValue>, Vec<JsonValue>) {
    if kfs.is_empty() {
        return (Vec::new(), Vec::new());
    }
    let tr = if track_kind == "video" {
        clip.get("transform")
            .filter(|v| v.as_object().is_some())
            .unwrap_or(clip)
    } else {
        clip
    };
    let mut defaults: BTreeMap<String, f64> = BTreeMap::new();
    for kf in kfs {
        for prop in ["x", "y", "opacity", "scale"] {
            if let Some(v) = kf.get(prop) {
                if !v.is_null() && !defaults.contains_key(prop) {
                    let def = tr.get(prop).and_then(|x| x.as_f64()).unwrap_or(
                        if prop == "opacity" || prop == "scale" {
                            1.0
                        } else {
                            0.0
                        },
                    );
                    defaults.insert(prop.to_string(), def);
                }
            }
        }
    }
    if defaults.is_empty() {
        return (Vec::new(), Vec::new());
    }
    let mid_vals = evaluate_keyframes(kfs, first_dur, &defaults);
    let mut p1: Vec<JsonValue> = kfs
        .iter()
        .filter(|kf| {
            kf.get("time_offset_frames")
                .and_then(|v| v.as_i64())
                .unwrap_or(0)
                < first_dur
        })
        .cloned()
        .collect();
    let mut mid_kf1 = vec![("time_offset_frames".to_string(), JsonValue::Int(first_dur))];
    let mut mid_kf2 = vec![("time_offset_frames".to_string(), JsonValue::Int(0))];
    for (k, v) in &mid_vals {
        mid_kf1.push((k.clone(), JsonValue::Float(*v)));
        mid_kf2.push((k.clone(), JsonValue::Float(*v)));
    }
    p1.push(JsonValue::Object(mid_kf1));
    let mut p2 = vec![JsonValue::Object(mid_kf2)];
    for kf in kfs {
        let tof = kf
            .get("time_offset_frames")
            .and_then(|v| v.as_i64())
            .unwrap_or(0);
        if tof > first_dur {
            let mut nkf = kf.clone();
            nkf.insert("time_offset_frames", JsonValue::Int(tof - first_dur));
            p2.push(nkf);
        }
    }
    (p1, p2)
}

fn split_video_fades_invariantly(
    clip: &mut JsonValue,
    second: &mut JsonValue,
    first_dur: i64,
    second_dur: i64,
) {
    let fi = clip
        .get("fade_in_frames")
        .and_then(|v| v.as_i64())
        .unwrap_or(0);
    let fi_off = clip
        .get("fade_in_offset_frames")
        .and_then(|v| v.as_i64())
        .unwrap_or(0);
    let fo = clip
        .get("fade_out_frames")
        .and_then(|v| v.as_i64())
        .unwrap_or(0);
    let fo_tail = clip
        .get("fade_out_tail_frames")
        .and_then(|v| v.as_i64())
        .unwrap_or(0);

    clip.insert("fade_in_frames", JsonValue::Int(fi));
    if fi_off > 0 {
        clip.insert("fade_in_offset_frames", JsonValue::Int(fi_off));
    }
    let new_tail_p1 = fo_tail + second_dur;
    if fo > 0 && new_tail_p1 < fo {
        clip.insert("fade_out_frames", JsonValue::Int(fo));
        clip.insert("fade_out_tail_frames", JsonValue::Int(new_tail_p1));
    } else {
        clip.insert("fade_out_frames", JsonValue::Int(0));
        clip.remove("fade_out_tail_frames");
    }

    let new_off_p2 = fi_off + first_dur;
    if fi > 0 && new_off_p2 < fi {
        second.insert("fade_in_frames", JsonValue::Int(fi));
        second.insert("fade_in_offset_frames", JsonValue::Int(new_off_p2));
    } else {
        second.insert("fade_in_frames", JsonValue::Int(0));
        second.remove("fade_in_offset_frames");
    }
    second.insert("fade_out_frames", JsonValue::Int(fo));
    if fo_tail > 0 {
        second.insert("fade_out_tail_frames", JsonValue::Int(fo_tail));
    }
}

fn split_audio_fades_invariantly(
    clip: &mut JsonValue,
    second: &mut JsonValue,
    first_dur_ms: f64,
    second_dur_ms: f64,
    prefix: &str,
) {
    let fi_k = format!("{}fade_in_ms", prefix);
    let fo_k = format!("{}fade_out_ms", prefix);
    let fi_off_k = format!("{}fade_in_offset_ms", prefix);
    let fo_tail_k = format!("{}fade_out_tail_ms", prefix);

    let fi = clip.get(&fi_k).and_then(|v| v.as_f64()).unwrap_or(0.0);
    let fi_off = clip.get(&fi_off_k).and_then(|v| v.as_f64()).unwrap_or(0.0);
    let fo = clip.get(&fo_k).and_then(|v| v.as_f64()).unwrap_or(0.0);
    let fo_tail = clip.get(&fo_tail_k).and_then(|v| v.as_f64()).unwrap_or(0.0);

    clip.insert(fi_k.clone(), JsonValue::Float(fi));
    if fi_off > 0.0 {
        clip.insert(fi_off_k.clone(), JsonValue::Float(fi_off));
    }
    let new_tail = fo_tail + second_dur_ms;
    if fo > 0.0 && new_tail < fo {
        clip.insert(fo_k.clone(), JsonValue::Float(fo));
        clip.insert(fo_tail_k.clone(), JsonValue::Float(new_tail));
    } else {
        clip.insert(fo_k.clone(), JsonValue::Float(0.0));
        clip.remove(&fo_tail_k);
    }

    let new_off = fi_off + first_dur_ms;
    if fi > 0.0 && new_off < fi {
        second.insert(fi_k.clone(), JsonValue::Float(fi));
        second.insert(fi_off_k.clone(), JsonValue::Float(new_off));
    } else {
        second.insert(fi_k.clone(), JsonValue::Float(0.0));
        second.remove(&fi_off_k);
    }
    second.insert(fo_k, JsonValue::Float(fo));
    if fo_tail > 0.0 {
        second.insert(fo_tail_k, JsonValue::Float(fo_tail));
    }
}

fn recompute_duration_from_source(
    proj: &mut Project,
    ti: usize,
    ci: usize,
    fps: Rat,
) -> FrehmResult<i64> {
    let src_fps = resolve_clip_source_fps(proj, ti, ci)?;
    let clip = &proj.data.get("tracks").unwrap().as_array().unwrap()[ti]
        .get("clips")
        .unwrap()
        .as_array()
        .unwrap()[ci];
    let sp = parse_speed_fraction(clip.get("speed").unwrap_or(&JsonValue::Float(1.0)), "speed")?;
    let si_sec = source_bound_to_seconds(
        clip.get("source_in").unwrap_or(&JsonValue::Int(0)),
        src_fps,
        "source_in",
    )?;
    let so_sec = source_bound_to_seconds(
        clip.get("source_out")
            .ok_or_else(|| FrehmError::new("FREHM_E_INVALID_RANGE", "source_out missing"))?,
        src_fps,
        "source_out",
    )?;
    if so_sec <= si_sec {
        return Err(FrehmError::new(
            "FREHM_E_INVALID_RANGE",
            "source_out must be > source_in",
        ));
    }
    let phase = clip
        .get("source_in_phase_frames")
        .map(|v| parse_rational_json(v, "source_in_phase_frames"))
        .transpose()?
        .unwrap_or_else(Rat::zero);
    let eff_span_sec = (so_sec - si_sec) - (phase / src_fps);
    if eff_span_sec.num <= 0 {
        return Err(FrehmError::new(
            "FREHM_E_INVALID_RANGE",
            "Clip source span must be positive",
        ));
    }
    let tf = (eff_span_sec / sp) * fps;
    Ok(round_half_away_from_zero(tf).max(1))
}

fn apply_single_command(proj: &mut Project, cmd: &JsonValue) -> FrehmResult<()> {
    let op = cmd.get("op").and_then(|v| v.as_str()).ok_or_else(|| {
        FrehmError::new(
            "FREHM_E_SCHEMA_INVALID",
            "Command must be a JSON object with string 'op'",
        )
    })?;
    let fps = proj.fps_fraction();

    match op {
        "set_canvas" => {
            let c = proj
                .data
                .get_mut("canvas")
                .ok_or_else(|| FrehmError::new("FREHM_E_SCHEMA_INVALID", "canvas missing"))?;
            for k in [
                "width",
                "height",
                "fps_num",
                "fps_den",
                "sample_rate",
                "channels",
            ] {
                if let Some(v) = cmd.get(k) {
                    let iv = v.as_i64().ok_or_else(|| {
                        FrehmError::new("FREHM_E_SCHEMA_INVALID", format!("{} must be int", k))
                    })?;
                    c.insert(k, JsonValue::Int(iv));
                }
            }
            if let Some(tm) = cmd.get("timing_mode") {
                match tm.as_str() {
                    Some("cfr" | "vfr_passthrough") => c.insert("timing_mode", tm.clone()),
                    _ => {
                        return Err(FrehmError::new(
                            "FREHM_E_SCHEMA_INVALID",
                            "Invalid timing_mode",
                        ))
                    }
                }
            }
            if let Some(bg) = cmd.get("bg_rgb") {
                let arr = bg.as_array().ok_or_else(|| {
                    FrehmError::new(
                        "FREHM_E_SCHEMA_INVALID",
                        "bg_rgb must have 3 integer elements",
                    )
                })?;
                if arr.len() != 3 || arr.iter().any(|x| x.as_i64().is_none()) {
                    return Err(FrehmError::new(
                        "FREHM_E_SCHEMA_INVALID",
                        "bg_rgb must have 3 integer elements",
                    ));
                }
                c.insert("bg_rgb", bg.clone());
            }
            Ok(())
        }
        "add_asset" => {
            let aid = cmd
                .get("id")
                .and_then(|v| v.as_str())
                .filter(|s| !s.is_empty())
                .ok_or_else(|| {
                    FrehmError::new(
                        "FREHM_E_SCHEMA_INVALID",
                        "add_asset requires non-empty 'id'",
                    )
                })?;
            let overwrite = cmd
                .get("overwrite")
                .and_then(|v| v.as_bool())
                .unwrap_or(false);
            if proj.data.get("assets").and_then(|a| a.get(aid)).is_some() && !overwrite {
                return Err(FrehmError::new(
                    "FREHM_E_DUPLICATE_ID",
                    format!("Asset {:?} already exists", aid),
                ));
            }
            let kind = cmd.get("kind").and_then(|v| v.as_str()).unwrap_or("");
            if !matches!(kind, "video" | "image" | "audio" | "font") {
                return Err(FrehmError::new(
                    "FREHM_E_SCHEMA_INVALID",
                    format!("Unsupported asset kind: {:?}", kind),
                ));
            }
            let path = cmd
                .get("path")
                .and_then(|v| v.as_str())
                .filter(|s| !s.is_empty())
                .ok_or_else(|| {
                    FrehmError::new(
                        "FREHM_E_SCHEMA_INVALID",
                        "add_asset requires non-empty 'path'",
                    )
                })?;
            let mut entry = JsonValue::Object(vec![
                ("id".into(), JsonValue::Str(aid.into())),
                ("kind".into(), JsonValue::Str(kind.into())),
                ("path".into(), JsonValue::Str(path.into())),
            ]);
            if let Some(meta) = cmd.get("meta").filter(|v| v.as_object().is_some()) {
                entry.insert("meta", meta.clone());
            }
            proj.data.get_mut("assets").unwrap().insert(aid, entry);
            Ok(())
        }
        "remove_asset" => {
            let aid = cmd.get("id").and_then(|v| v.as_str()).unwrap_or("");
            if proj.data.get("assets").and_then(|a| a.get(aid)).is_none() {
                return Err(FrehmError::new(
                    "FREHM_E_NOT_FOUND",
                    format!("Asset not found: {:?}", aid),
                ));
            }
            if let Some(tracks) = proj.data.get("tracks").and_then(|v| v.as_array()) {
                for t in tracks {
                    if let Some(clips) = t.get("clips").and_then(|v| v.as_array()) {
                        for c in clips {
                            if c.get("asset_id").and_then(|v| v.as_str()) == Some(aid) {
                                return Err(FrehmError::new(
                                    "FREHM_E_INVALID_RANGE",
                                    format!(
                                        "Cannot remove asset {:?} still referenced by clip",
                                        aid
                                    ),
                                ));
                            }
                        }
                    }
                }
            }
            proj.data.get_mut("assets").unwrap().remove(aid);
            Ok(())
        }
        "add_track" => {
            let tid = cmd
                .get("id")
                .and_then(|v| v.as_str())
                .filter(|s| !s.is_empty())
                .ok_or_else(|| {
                    FrehmError::new(
                        "FREHM_E_SCHEMA_INVALID",
                        "add_track requires non-empty 'id'",
                    )
                })?;
            if find_track_index(proj, tid).is_some() {
                return Err(FrehmError::new(
                    "FREHM_E_DUPLICATE_ID",
                    format!("Track {:?} already exists", tid),
                ));
            }
            let kind = cmd.get("kind").and_then(|v| v.as_str()).unwrap_or("");
            if !matches!(kind, "video" | "image" | "subtitle" | "audio") {
                return Err(FrehmError::new(
                    "FREHM_E_SCHEMA_INVALID",
                    format!("Unsupported track kind: {:?}", kind),
                ));
            }
            let z = cmd.get("z_index").and_then(|v| v.as_i64()).unwrap_or(0);
            let muted = cmd.get("muted").and_then(|v| v.as_bool()).unwrap_or(false);
            let trk = JsonValue::Object(vec![
                ("id".into(), JsonValue::Str(tid.into())),
                ("kind".into(), JsonValue::Str(kind.into())),
                ("z_index".into(), JsonValue::Int(z)),
                ("muted".into(), JsonValue::Bool(muted)),
                ("clips".into(), JsonValue::Array(Vec::new())),
            ]);
            proj.data
                .get_mut("tracks")
                .unwrap()
                .as_array_mut()
                .unwrap()
                .push(trk);
            Ok(())
        }
        "remove_track" => {
            let tid = cmd
                .get("id")
                .or_else(|| cmd.get("track_id"))
                .and_then(|v| v.as_str())
                .unwrap_or("");
            let tracks = proj.data.get_mut("tracks").unwrap().as_array_mut().unwrap();
            let before = tracks.len();
            tracks.retain(|t| t.get("id").and_then(|v| v.as_str()) != Some(tid));
            if tracks.len() == before {
                return Err(FrehmError::new(
                    "FREHM_E_NOT_FOUND",
                    format!("Track not found: {:?}", tid),
                ));
            }
            Ok(())
        }
        "update_track" => {
            let tid = cmd
                .get("track_id")
                .or_else(|| cmd.get("id"))
                .and_then(|v| v.as_str())
                .unwrap_or("");
            let ti = find_track_index(proj, tid).ok_or_else(|| {
                FrehmError::new("FREHM_E_NOT_FOUND", format!("Track not found: {:?}", tid))
            })?;
            let t = &mut proj.data.get_mut("tracks").unwrap().as_array_mut().unwrap()[ti];
            if let Some(z) = cmd.get("z_index").and_then(|v| v.as_i64()) {
                t.insert("z_index", JsonValue::Int(z));
            }
            if let Some(m) = cmd.get("muted").and_then(|v| v.as_bool()) {
                t.insert("muted", JsonValue::Bool(m));
            }
            Ok(())
        }
        "add_clip" | "add_image" | "add_subtitle" | "add_audio" => {
            let tid = cmd.get("track_id").and_then(|v| v.as_str()).unwrap_or("");
            let ti = find_track_index(proj, tid).ok_or_else(|| {
                FrehmError::new("FREHM_E_NOT_FOUND", format!("Track not found: {:?}", tid))
            })?;
            let raw_clip = cmd
                .get("clip")
                .filter(|v| v.as_object().is_some())
                .ok_or_else(|| {
                    FrehmError::new(
                        "FREHM_E_SCHEMA_INVALID",
                        format!("{} requires 'clip' object", op),
                    )
                })?;
            let cid = raw_clip
                .get("id")
                .and_then(|v| v.as_str())
                .filter(|s| !s.is_empty())
                .ok_or_else(|| {
                    FrehmError::new(
                        "FREHM_E_SCHEMA_INVALID",
                        format!("{} requires clip 'id'", op),
                    )
                })?;
            if find_clip_indices(proj, cid).is_some() {
                return Err(FrehmError::new(
                    "FREHM_E_DUPLICATE_ID",
                    format!("Clip {:?} already exists", cid),
                ));
            }
            let tkind = proj.data.get("tracks").unwrap().as_array().unwrap()[ti]
                .get("kind")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string();
            if op == "add_image" && tkind != "image" {
                return Err(FrehmError::new(
                    "FREHM_E_SCHEMA_INVALID",
                    "add_image requires an 'image' track",
                ));
            }
            if op == "add_subtitle" && tkind != "subtitle" {
                return Err(FrehmError::new(
                    "FREHM_E_SCHEMA_INVALID",
                    "add_subtitle requires a 'subtitle' track",
                ));
            }
            if op == "add_audio" && tkind != "audio" {
                return Err(FrehmError::new(
                    "FREHM_E_SCHEMA_INVALID",
                    "add_audio requires an 'audio' track",
                ));
            }
            let canvas = proj.data.get("canvas").unwrap().clone();
            let norm = match tkind.as_str() {
                "video" => normalize_video_clip(raw_clip, &canvas, fps)?,
                "image" => normalize_image_clip(raw_clip, fps)?,
                "subtitle" => normalize_subtitle_clip(raw_clip, fps)?,
                _ => normalize_audio_clip(raw_clip, fps)?,
            };
            proj.data.get_mut("tracks").unwrap().as_array_mut().unwrap()[ti]
                .get_mut("clips")
                .unwrap()
                .as_array_mut()
                .unwrap()
                .push(norm);
            Ok(())
        }
        "update_clip" => {
            let cid = cmd.get("clip_id").and_then(|v| v.as_str()).unwrap_or("");
            let (ti, ci) = find_clip_indices(proj, cid).ok_or_else(|| {
                FrehmError::new("FREHM_E_NOT_FOUND", format!("Clip not found: {:?}", cid))
            })?;
            let patch = cmd
                .get("patch")
                .and_then(|v| v.as_object())
                .ok_or_else(|| {
                    FrehmError::new(
                        "FREHM_E_SCHEMA_INVALID",
                        "update_clip requires 'patch' object",
                    )
                })?
                .clone();
            let clip = &mut proj.data.get_mut("tracks").unwrap().as_array_mut().unwrap()[ti]
                .get_mut("clips")
                .unwrap()
                .as_array_mut()
                .unwrap()[ci];
            for (k, v) in patch {
                if k == "id" {
                    return Err(FrehmError::new(
                        "FREHM_E_SCHEMA_INVALID",
                        "Cannot mutate clip id via update_clip",
                    ));
                }
                if (k == "timeline_start" || k == "duration") && !v.is_null() {
                    let f = time_value_to_frames(&v, fps, &k)?;
                    clip.insert(k, JsonValue::Int(f));
                } else if k == "source_in" || k == "source_out" {
                    let nv = normalize_source_bound(&v, &k)?;
                    clip.insert(k, nv);
                } else if k == "transform"
                    && v.as_object().is_some()
                    && clip.get("transform").and_then(|x| x.as_object()).is_some()
                {
                    if let Some(tr_mut) = clip.get_mut("transform") {
                        for (tk, tv) in v.as_object().unwrap() {
                            tr_mut.insert(tk.clone(), tv.clone());
                        }
                    }
                } else {
                    clip.insert(k, v);
                }
            }
            Ok(())
        }
        "delete_clip" => {
            let cid = cmd.get("clip_id").and_then(|v| v.as_str()).unwrap_or("");
            let (ti, ci) = find_clip_indices(proj, cid).ok_or_else(|| {
                FrehmError::new("FREHM_E_NOT_FOUND", format!("Clip not found: {:?}", cid))
            })?;
            proj.data.get_mut("tracks").unwrap().as_array_mut().unwrap()[ti]
                .get_mut("clips")
                .unwrap()
                .as_array_mut()
                .unwrap()
                .remove(ci);
            Ok(())
        }
        "move_clip" => {
            let cid = cmd.get("clip_id").and_then(|v| v.as_str()).unwrap_or("");
            let (ti, ci) = find_clip_indices(proj, cid).ok_or_else(|| {
                FrehmError::new("FREHM_E_NOT_FOUND", format!("Clip not found: {:?}", cid))
            })?;
            let tkind = proj.data.get("tracks").unwrap().as_array().unwrap()[ti]
                .get("kind")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string();
            {
                let clip = &mut proj.data.get_mut("tracks").unwrap().as_array_mut().unwrap()[ti]
                    .get_mut("clips")
                    .unwrap()
                    .as_array_mut()
                    .unwrap()[ci];
                if let Some(ts) = cmd.get("timeline_start") {
                    let st = time_value_to_frames(ts, fps, "timeline_start")?;
                    clip.insert("timeline_start", JsonValue::Int(st));
                }
                if let Some(df) = cmd.get("delta_frames").and_then(|v| v.as_i64()) {
                    let cur = clip
                        .get("timeline_start")
                        .and_then(|v| v.as_i64())
                        .unwrap_or(0);
                    clip.insert("timeline_start", JsonValue::Int(cur + df));
                }
                let has_xy = cmd.contains_key("x")
                    || cmd.contains_key("y")
                    || cmd.contains_key("dx")
                    || cmd.contains_key("dy");
                if has_xy {
                    let is_vid_tr = tkind == "video"
                        && clip.get("transform").and_then(|v| v.as_object()).is_some();
                    if let Some(xv) = cmd.get("x").and_then(|v| v.as_i64()) {
                        if is_vid_tr {
                            clip.get_mut("transform")
                                .unwrap()
                                .insert("x", JsonValue::Int(xv));
                        } else {
                            clip.insert("x", JsonValue::Int(xv));
                        }
                    }
                    if let Some(yv) = cmd.get("y").and_then(|v| v.as_i64()) {
                        if is_vid_tr {
                            clip.get_mut("transform")
                                .unwrap()
                                .insert("y", JsonValue::Int(yv));
                        } else {
                            clip.insert("y", JsonValue::Int(yv));
                        }
                    }
                    if let Some(dx) = cmd.get("dx").and_then(|v| v.as_i64()) {
                        let cur_x = if is_vid_tr {
                            clip.get("transform")
                                .and_then(|t| t.get("x"))
                                .and_then(|v| v.as_i64())
                                .unwrap_or(0)
                        } else {
                            clip.get("x").and_then(|v| v.as_i64()).unwrap_or(0)
                        };
                        if is_vid_tr {
                            clip.get_mut("transform")
                                .unwrap()
                                .insert("x", JsonValue::Int(cur_x + dx));
                        } else {
                            clip.insert("x", JsonValue::Int(cur_x + dx));
                        }
                        if let Some(kfs) = clip.get_mut("keyframes").and_then(|v| v.as_array_mut())
                        {
                            for kf in kfs.iter_mut() {
                                if let Some(kx) = kf.get("x").and_then(|v| v.as_f64()) {
                                    kf.insert("x", JsonValue::Float(kx + dx as f64));
                                }
                            }
                        }
                    }
                    if let Some(dy) = cmd.get("dy").and_then(|v| v.as_i64()) {
                        let cur_y = if is_vid_tr {
                            clip.get("transform")
                                .and_then(|t| t.get("y"))
                                .and_then(|v| v.as_i64())
                                .unwrap_or(0)
                        } else {
                            clip.get("y").and_then(|v| v.as_i64()).unwrap_or(0)
                        };
                        if is_vid_tr {
                            clip.get_mut("transform")
                                .unwrap()
                                .insert("y", JsonValue::Int(cur_y + dy));
                        } else {
                            clip.insert("y", JsonValue::Int(cur_y + dy));
                        }
                        if let Some(kfs) = clip.get_mut("keyframes").and_then(|v| v.as_array_mut())
                        {
                            for kf in kfs.iter_mut() {
                                if let Some(ky) = kf.get("y").and_then(|v| v.as_f64()) {
                                    kf.insert("y", JsonValue::Float(ky + dy as f64));
                                }
                            }
                        }
                    }
                }
            }
            if let Some(dst_id) = cmd.get("target_track_id").and_then(|v| v.as_str()) {
                let dst_i = find_track_index(proj, dst_id).ok_or_else(|| {
                    FrehmError::new(
                        "FREHM_E_NOT_FOUND",
                        format!("Target track not found: {:?}", dst_id),
                    )
                })?;
                let dst_kind = proj.data.get("tracks").unwrap().as_array().unwrap()[dst_i]
                    .get("kind")
                    .and_then(|v| v.as_str())
                    .unwrap_or("");
                if dst_kind != tkind {
                    return Err(FrehmError::new(
                        "FREHM_E_SCHEMA_INVALID",
                        "Cannot move clip across incompatible track kinds",
                    ));
                }
                let removed = proj.data.get_mut("tracks").unwrap().as_array_mut().unwrap()[ti]
                    .get_mut("clips")
                    .unwrap()
                    .as_array_mut()
                    .unwrap()
                    .remove(ci);
                proj.data.get_mut("tracks").unwrap().as_array_mut().unwrap()[dst_i]
                    .get_mut("clips")
                    .unwrap()
                    .as_array_mut()
                    .unwrap()
                    .push(removed);
            }
            Ok(())
        }
        "trim_clip" => {
            let cid = cmd.get("clip_id").and_then(|v| v.as_str()).unwrap_or("");
            let (ti, ci) = find_clip_indices(proj, cid).ok_or_else(|| {
                FrehmError::new("FREHM_E_NOT_FOUND", format!("Clip not found: {:?}", cid))
            })?;
            let mut src_changed = false;
            {
                let clip = &mut proj.data.get_mut("tracks").unwrap().as_array_mut().unwrap()[ti]
                    .get_mut("clips")
                    .unwrap()
                    .as_array_mut()
                    .unwrap()[ci];
                if let Some(si) = cmd.get("source_in") {
                    if !si.is_null() {
                        clip.insert("source_in", normalize_source_bound(si, "source_in")?);
                        clip.remove("source_in_phase_frames");
                        src_changed = true;
                    }
                }
                if let Some(so) = cmd.get("source_out") {
                    if so.is_null() {
                        clip.insert("source_out", JsonValue::Null);
                    } else {
                        clip.insert("source_out", normalize_source_bound(so, "source_out")?);
                    }
                    src_changed = true;
                }
            }
            if let Some(dur_v) = cmd.get("duration").filter(|v| !v.is_null()) {
                let d = time_value_to_frames(dur_v, fps, "duration")?;
                proj.data.get_mut("tracks").unwrap().as_array_mut().unwrap()[ti]
                    .get_mut("clips")
                    .unwrap()
                    .as_array_mut()
                    .unwrap()[ci]
                    .insert("duration", JsonValue::Int(d));
            } else if src_changed {
                let has_so = proj.data.get("tracks").unwrap().as_array().unwrap()[ti]
                    .get("clips")
                    .unwrap()
                    .as_array()
                    .unwrap()[ci]
                    .get("source_out")
                    .map(|v| !v.is_null())
                    .unwrap_or(false);
                if has_so {
                    let new_d = recompute_duration_from_source(proj, ti, ci, fps)?;
                    proj.data.get_mut("tracks").unwrap().as_array_mut().unwrap()[ti]
                        .get_mut("clips")
                        .unwrap()
                        .as_array_mut()
                        .unwrap()[ci]
                        .insert("duration", JsonValue::Int(new_d));
                }
            }
            if let Some(ts) = cmd.get("timeline_start").filter(|v| !v.is_null()) {
                let st = time_value_to_frames(ts, fps, "timeline_start")?;
                proj.data.get_mut("tracks").unwrap().as_array_mut().unwrap()[ti]
                    .get_mut("clips")
                    .unwrap()
                    .as_array_mut()
                    .unwrap()[ci]
                    .insert("timeline_start", JsonValue::Int(st));
            }
            Ok(())
        }
        "split_clip" => {
            let cid = cmd.get("clip_id").and_then(|v| v.as_str()).unwrap_or("");
            let (ti, ci) = find_clip_indices(proj, cid).ok_or_else(|| {
                FrehmError::new("FREHM_E_NOT_FOUND", format!("Clip not found: {:?}", cid))
            })?;
            let split_f = time_value_to_frames(
                cmd.get("at_timeline_frame").ok_or_else(|| {
                    FrehmError::new("FREHM_E_SCHEMA_INVALID", "at_timeline_frame required")
                })?,
                fps,
                "at_timeline_frame",
            )?;
            let new_id = cmd
                .get("new_clip_id")
                .and_then(|v| v.as_str())
                .map(|s| s.to_string())
                .unwrap_or_else(|| format!("{}_part2", cid));
            if find_clip_indices(proj, &new_id).is_some() {
                return Err(FrehmError::new(
                    "FREHM_E_DUPLICATE_ID",
                    format!("Clip {:?} already exists", new_id),
                ));
            }
            let tkind = proj.data.get("tracks").unwrap().as_array().unwrap()[ti]
                .get("kind")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string();
            let src_fps = if tkind == "video" || tkind == "audio" {
                resolve_clip_source_fps(proj, ti, ci)?
            } else {
                fps
            };

            let mut clip = proj.data.get("tracks").unwrap().as_array().unwrap()[ti]
                .get("clips")
                .unwrap()
                .as_array()
                .unwrap()[ci]
                .clone();
            let st = clip
                .get("timeline_start")
                .and_then(|v| v.as_i64())
                .unwrap_or(0);
            let dur = clip.get("duration").and_then(|v| v.as_i64()).unwrap_or(0);
            if split_f <= st || split_f >= st + dur {
                return Err(FrehmError::new(
                    "FREHM_E_INVALID_RANGE",
                    format!(
                        "at_timeline_frame ({}) must be strictly inside ({}, {})",
                        split_f,
                        st,
                        st + dur
                    ),
                ));
            }
            let first_dur = split_f - st;
            let second_dur = dur - first_dur;
            let mut second = clip.clone();
            second.insert("id", JsonValue::Str(new_id));
            second.insert("timeline_start", JsonValue::Int(split_f));
            second.insert("duration", JsonValue::Int(second_dur));
            clip.insert("duration", JsonValue::Int(first_dur));

            if tkind == "video" || tkind == "audio" {
                let sp = parse_speed_fraction(
                    clip.get("speed").unwrap_or(&JsonValue::Float(1.0)),
                    "speed",
                )?;
                let first_src_sec = (Rat::from_int(first_dur as i128) / fps) * sp;
                let orig_in = clip.get("source_in").cloned().unwrap_or(JsonValue::Int(0));
                let orig_out = clip.get("source_out").cloned();

                if let Some(orig_in_i) = orig_in.as_i64() {
                    let phase = clip
                        .get("source_in_phase_frames")
                        .map(|v| parse_rational_json(v, "source_in_phase_frames"))
                        .transpose()?
                        .unwrap_or_else(Rat::zero);
                    let src_mid_exact =
                        Rat::from_int(orig_in_i as i128) + phase + first_src_sec * src_fps;
                    let src_mid_int = src_mid_exact.floor_int() as i64;
                    let src_mid_phase = src_mid_exact - Rat::from_int(src_mid_int as i128);

                    let mut p1_out = if src_mid_phase.is_zero() {
                        src_mid_int
                    } else {
                        src_mid_int + 1
                    };
                    if let Some(JsonValue::Int(oo)) = orig_out {
                        p1_out = oo.min((orig_in_i + 1).max(p1_out));
                    }
                    clip.insert("source_out", JsonValue::Int(p1_out));

                    second.insert("source_in", JsonValue::Int(src_mid_int));
                    if !src_mid_phase.is_zero() {
                        second.insert(
                            "source_in_phase_frames",
                            JsonValue::Array(vec![
                                JsonValue::Int(src_mid_phase.num as i64),
                                JsonValue::Int(src_mid_phase.den as i64),
                            ]),
                        );
                    } else {
                        second.remove("source_in_phase_frames");
                    }
                    if let Some(oo) = orig_out {
                        if !oo.is_null() {
                            second.insert("source_out", oo);
                        }
                    }
                } else {
                    let si_sec = parse_rational_json(&orig_in, "source_in")?;
                    let mid_sec = si_sec + first_src_sec;
                    let mid_val = JsonValue::Array(vec![
                        JsonValue::Int(mid_sec.num as i64),
                        JsonValue::Int(mid_sec.den as i64),
                    ]);
                    clip.insert("source_out", mid_val.clone());
                    second.insert("source_in", mid_val);
                    second.remove("source_in_phase_frames");
                    if let Some(oo) = orig_out {
                        if !oo.is_null() {
                            second.insert("source_out", oo);
                        }
                    }
                }
            }

            let first_dur_ms = (Rat::from_int(first_dur as i128) / fps).to_f64() * 1000.0;
            let second_dur_ms = (Rat::from_int(second_dur as i128) / fps).to_f64() * 1000.0;
            if matches!(tkind.as_str(), "video" | "image" | "subtitle") {
                split_video_fades_invariantly(&mut clip, &mut second, first_dur, second_dur);
                second.insert(
                    "transition_in",
                    JsonValue::Object(vec![
                        ("type".into(), JsonValue::Str("none".into())),
                        ("duration_frames".into(), JsonValue::Int(0)),
                    ]),
                );
            }
            if tkind == "video" {
                split_audio_fades_invariantly(
                    &mut clip,
                    &mut second,
                    first_dur_ms,
                    second_dur_ms,
                    "audio_",
                );
            } else if tkind == "audio" {
                split_audio_fades_invariantly(
                    &mut clip,
                    &mut second,
                    first_dur_ms,
                    second_dur_ms,
                    "",
                );
            }
            if let Some(kfs) = clip.get("keyframes").and_then(|v| v.as_array()).cloned() {
                if !kfs.is_empty() {
                    let (p1_kfs, p2_kfs) =
                        split_keyframes_invariantly(&kfs, first_dur, &clip, &tkind);
                    clip.insert("keyframes", JsonValue::Array(p1_kfs));
                    second.insert("keyframes", JsonValue::Array(p2_kfs));
                }
            }

            let clips_mut = proj.data.get_mut("tracks").unwrap().as_array_mut().unwrap()[ti]
                .get_mut("clips")
                .unwrap()
                .as_array_mut()
                .unwrap();
            clips_mut[ci] = clip;
            clips_mut.insert(ci + 1, second);
            Ok(())
        }
        "concat_clips" => {
            let tid = cmd.get("track_id").and_then(|v| v.as_str()).unwrap_or("");
            let ti = find_track_index(proj, tid).ok_or_else(|| {
                FrehmError::new("FREHM_E_NOT_FOUND", format!("Track not found: {:?}", tid))
            })?;
            let clip_ids = cmd
                .get("clip_ids")
                .and_then(|v| v.as_array())
                .filter(|a| !a.is_empty())
                .ok_or_else(|| {
                    FrehmError::new(
                        "FREHM_E_SCHEMA_INVALID",
                        "concat_clips requires non-empty 'clip_ids' list",
                    )
                })?;
            let gap = cmd.get("gap_frames").and_then(|v| v.as_i64()).unwrap_or(0);
            if gap < 0 {
                return Err(FrehmError::new(
                    "FREHM_E_INVALID_RANGE",
                    format!("gap_frames must be >= 0, got {}", gap),
                ));
            }
            let mut cursor = cmd
                .get("start_frame")
                .map(|v| time_value_to_frames(v, fps, "start_frame"))
                .transpose()?
                .unwrap_or(0);
            let clips_mut = proj.data.get_mut("tracks").unwrap().as_array_mut().unwrap()[ti]
                .get_mut("clips")
                .unwrap()
                .as_array_mut()
                .unwrap();
            for cid_v in clip_ids {
                let cid = cid_v.as_str().unwrap_or("");
                let c = clips_mut
                    .iter_mut()
                    .find(|c| c.get("id").and_then(|v| v.as_str()) == Some(cid))
                    .ok_or_else(|| {
                        FrehmError::new(
                            "FREHM_E_NOT_FOUND",
                            format!("Clip {:?} not in track {:?}", cid, tid),
                        )
                    })?;
                c.insert("timeline_start", JsonValue::Int(cursor));
                let dur = c.get("duration").and_then(|v| v.as_i64()).unwrap_or(0);
                cursor += dur + gap;
            }
            Ok(())
        }
        "set_speed" => {
            let cid = cmd.get("clip_id").and_then(|v| v.as_str()).unwrap_or("");
            let (ti, ci) = find_clip_indices(proj, cid).ok_or_else(|| {
                FrehmError::new("FREHM_E_NOT_FOUND", format!("Clip not found: {:?}", cid))
            })?;
            let raw_speed = cmd
                .get("speed")
                .ok_or_else(|| FrehmError::new("FREHM_E_SCHEMA_INVALID", "speed required"))?;
            let sp_frac = parse_speed_fraction(raw_speed, "speed")?;
            let old_sp = {
                let clip = &proj.data.get("tracks").unwrap().as_array().unwrap()[ti]
                    .get("clips")
                    .unwrap()
                    .as_array()
                    .unwrap()[ci];
                parse_speed_fraction(clip.get("speed").unwrap_or(&JsonValue::Float(1.0)), "speed")?
            };
            let new_speed_val = if raw_speed.as_array().is_some()
                || raw_speed.as_str().map(|s| s.contains('/')).unwrap_or(false)
            {
                JsonValue::Array(vec![
                    JsonValue::Int(sp_frac.num as i64),
                    JsonValue::Int(sp_frac.den as i64),
                ])
            } else {
                JsonValue::Float(raw_speed.as_f64().unwrap_or(sp_frac.to_f64()))
            };
            proj.data.get_mut("tracks").unwrap().as_array_mut().unwrap()[ti]
                .get_mut("clips")
                .unwrap()
                .as_array_mut()
                .unwrap()[ci]
                .insert("speed", new_speed_val);
            if cmd
                .get("adjust_duration")
                .and_then(|v| v.as_bool())
                .unwrap_or(false)
            {
                let has_so = proj.data.get("tracks").unwrap().as_array().unwrap()[ti]
                    .get("clips")
                    .unwrap()
                    .as_array()
                    .unwrap()[ci]
                    .get("source_out")
                    .map(|v| !v.is_null())
                    .unwrap_or(false);
                let new_d = if has_so {
                    recompute_duration_from_source(proj, ti, ci, fps)?
                } else {
                    let cur_d = proj.data.get("tracks").unwrap().as_array().unwrap()[ti]
                        .get("clips")
                        .unwrap()
                        .as_array()
                        .unwrap()[ci]
                        .get("duration")
                        .and_then(|v| v.as_i64())
                        .unwrap_or(1);
                    round_half_away_from_zero(Rat::from_int(cur_d as i128) * old_sp / sp_frac)
                        .max(1)
                };
                proj.data.get_mut("tracks").unwrap().as_array_mut().unwrap()[ti]
                    .get_mut("clips")
                    .unwrap()
                    .as_array_mut()
                    .unwrap()[ci]
                    .insert("duration", JsonValue::Int(new_d));
            }
            Ok(())
        }
        "set_transform" => {
            let cid = cmd.get("clip_id").and_then(|v| v.as_str()).unwrap_or("");
            let (ti, ci) = find_clip_indices(proj, cid).ok_or_else(|| {
                FrehmError::new("FREHM_E_NOT_FOUND", format!("Clip not found: {:?}", cid))
            })?;
            let tr_patch = cmd
                .get("transform")
                .and_then(|v| v.as_object())
                .ok_or_else(|| {
                    FrehmError::new(
                        "FREHM_E_SCHEMA_INVALID",
                        "set_transform requires 'transform' object",
                    )
                })?
                .clone();
            let tkind = proj.data.get("tracks").unwrap().as_array().unwrap()[ti]
                .get("kind")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string();
            let clip = &mut proj.data.get_mut("tracks").unwrap().as_array_mut().unwrap()[ti]
                .get_mut("clips")
                .unwrap()
                .as_array_mut()
                .unwrap()[ci];
            if tkind == "video" {
                if !clip.contains_key("transform") {
                    clip.insert("transform", JsonValue::object());
                }
                let tr = clip.get_mut("transform").unwrap();
                for (k, v) in tr_patch {
                    tr.insert(k, v);
                }
            } else {
                for (k, v) in tr_patch {
                    clip.insert(k, v);
                }
            }
            Ok(())
        }
        "set_keyframes" => {
            let cid = cmd.get("clip_id").and_then(|v| v.as_str()).unwrap_or("");
            let (ti, ci) = find_clip_indices(proj, cid).ok_or_else(|| {
                FrehmError::new("FREHM_E_NOT_FOUND", format!("Clip not found: {:?}", cid))
            })?;
            let kfs = cmd
                .get("keyframes")
                .filter(|v| v.as_array().is_some())
                .ok_or_else(|| {
                    FrehmError::new(
                        "FREHM_E_SCHEMA_INVALID",
                        "set_keyframes requires list 'keyframes'",
                    )
                })?;
            proj.data.get_mut("tracks").unwrap().as_array_mut().unwrap()[ti]
                .get_mut("clips")
                .unwrap()
                .as_array_mut()
                .unwrap()[ci]
                .insert("keyframes", kfs.clone());
            Ok(())
        }
        "set_fade" => {
            let cid = cmd.get("clip_id").and_then(|v| v.as_str()).unwrap_or("");
            let (ti, ci) = find_clip_indices(proj, cid).ok_or_else(|| {
                FrehmError::new("FREHM_E_NOT_FOUND", format!("Clip not found: {:?}", cid))
            })?;
            let clip = &mut proj.data.get_mut("tracks").unwrap().as_array_mut().unwrap()[ti]
                .get_mut("clips")
                .unwrap()
                .as_array_mut()
                .unwrap()[ci];
            if let Some(v) = cmd.get("fade_in_frames") {
                let f = time_value_to_frames(v, fps, "fade_in_frames")?.max(0);
                clip.insert("fade_in_frames", JsonValue::Int(f));
                clip.remove("fade_in_offset_frames");
            }
            if let Some(v) = cmd.get("fade_out_frames") {
                let f = time_value_to_frames(v, fps, "fade_out_frames")?.max(0);
                clip.insert("fade_out_frames", JsonValue::Int(f));
                clip.remove("fade_out_tail_frames");
            }
            if let Some(v) = cmd.get("fade_in_ms").and_then(|x| x.as_f64()) {
                clip.insert("fade_in_ms", JsonValue::Float(v.max(0.0)));
                clip.remove("fade_in_offset_ms");
            }
            if let Some(v) = cmd.get("fade_out_ms").and_then(|x| x.as_f64()) {
                clip.insert("fade_out_ms", JsonValue::Float(v.max(0.0)));
                clip.remove("fade_out_tail_ms");
            }
            Ok(())
        }
        "set_transition" => {
            let cid = cmd.get("clip_id").and_then(|v| v.as_str()).unwrap_or("");
            let (ti, ci) = find_clip_indices(proj, cid).ok_or_else(|| {
                FrehmError::new("FREHM_E_NOT_FOUND", format!("Clip not found: {:?}", cid))
            })?;
            let tt = cmd.get("type").and_then(|v| v.as_str()).unwrap_or("none");
            let td = cmd
                .get("duration_frames")
                .map(|v| time_value_to_frames(v, fps, "duration_frames"))
                .transpose()?
                .unwrap_or(0);
            proj.data.get_mut("tracks").unwrap().as_array_mut().unwrap()[ti]
                .get_mut("clips")
                .unwrap()
                .as_array_mut()
                .unwrap()[ci]
                .insert(
                    "transition_in",
                    JsonValue::Object(vec![
                        ("type".into(), JsonValue::Str(tt.into())),
                        ("duration_frames".into(), JsonValue::Int(td)),
                    ]),
                );
            Ok(())
        }
        "edit_subtitle" => {
            let cid = cmd.get("clip_id").and_then(|v| v.as_str()).unwrap_or("");
            let (ti, ci) = find_clip_indices(proj, cid).ok_or_else(|| {
                FrehmError::new("FREHM_E_NOT_FOUND", format!("Clip not found: {:?}", cid))
            })?;
            let tkind = proj.data.get("tracks").unwrap().as_array().unwrap()[ti]
                .get("kind")
                .and_then(|v| v.as_str())
                .unwrap_or("");
            if tkind != "subtitle" {
                return Err(FrehmError::new(
                    "FREHM_E_SCHEMA_INVALID",
                    format!("Clip {:?} is not on a subtitle track", cid),
                ));
            }
            let clip = &mut proj.data.get_mut("tracks").unwrap().as_array_mut().unwrap()[ti]
                .get_mut("clips")
                .unwrap()
                .as_array_mut()
                .unwrap()[ci];
            for k in [
                "text",
                "x",
                "y",
                "anchor",
                "align",
                "font_size",
                "max_width",
                "fg_rgb",
                "bg_rgba",
                "stroke_px",
                "stroke_rgb",
                "char_spacing",
                "line_spacing",
                "pad_x",
                "pad_y",
                "opacity",
                "font_path",
            ] {
                if let Some(v) = cmd.get(k) {
                    clip.insert(k, v.clone());
                }
            }
            if let Some(ts) = cmd.get("timeline_start") {
                clip.insert(
                    "timeline_start",
                    JsonValue::Int(time_value_to_frames(ts, fps, "timeline_start")?),
                );
            }
            if let Some(d) = cmd.get("duration") {
                clip.insert(
                    "duration",
                    JsonValue::Int(time_value_to_frames(d, fps, "duration")?),
                );
            }
            Ok(())
        }
        "set_audio_mix" => {
            let cid = cmd.get("clip_id").and_then(|v| v.as_str()).unwrap_or("");
            let (ti, ci) = find_clip_indices(proj, cid).ok_or_else(|| {
                FrehmError::new("FREHM_E_NOT_FOUND", format!("Clip not found: {:?}", cid))
            })?;
            let tkind = proj.data.get("tracks").unwrap().as_array().unwrap()[ti]
                .get("kind")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string();
            let clip = &mut proj.data.get_mut("tracks").unwrap().as_array_mut().unwrap()[ti]
                .get_mut("clips")
                .unwrap()
                .as_array_mut()
                .unwrap()[ci];
            if tkind == "video" {
                if let Some(g) = cmd.get("gain_db").and_then(|v| v.as_f64()) {
                    clip.insert("audio_gain_db", JsonValue::Float(g));
                }
                if let Some(m) = cmd.get("muted").and_then(|v| v.as_bool()) {
                    clip.insert("audio_muted", JsonValue::Bool(m));
                }
                if let Some(fi) = cmd.get("fade_in_ms").and_then(|v| v.as_f64()) {
                    clip.insert("audio_fade_in_ms", JsonValue::Float(fi));
                    clip.remove("audio_fade_in_offset_ms");
                }
                if let Some(fo) = cmd.get("fade_out_ms").and_then(|v| v.as_f64()) {
                    clip.insert("audio_fade_out_ms", JsonValue::Float(fo));
                    clip.remove("audio_fade_out_tail_ms");
                }
            } else {
                if let Some(g) = cmd.get("gain_db").and_then(|v| v.as_f64()) {
                    clip.insert("gain_db", JsonValue::Float(g));
                }
                if let Some(p) = cmd.get("pan").and_then(|v| v.as_f64()) {
                    clip.insert("pan", JsonValue::Float(p));
                }
                if let Some(m) = cmd.get("muted").and_then(|v| v.as_bool()) {
                    clip.insert("muted", JsonValue::Bool(m));
                }
                if let Some(fi) = cmd.get("fade_in_ms").and_then(|v| v.as_f64()) {
                    clip.insert("fade_in_ms", JsonValue::Float(fi));
                    clip.remove("fade_in_offset_ms");
                }
                if let Some(fo) = cmd.get("fade_out_ms").and_then(|v| v.as_f64()) {
                    clip.insert("fade_out_ms", JsonValue::Float(fo));
                    clip.remove("fade_out_tail_ms");
                }
            }
            Ok(())
        }
        _ => Err(FrehmError::new(
            "FREHM_E_SCHEMA_INVALID",
            format!("Unsupported command op: {:?}", op),
        )),
    }
}

pub fn apply_commands(
    project: &mut Project,
    commands: &[JsonValue],
    expected_revision: Option<i64>,
    record_history: bool,
) -> FrehmResult<JsonValue> {
    if let Some(exp) = expected_revision {
        if project.revision() != exp {
            return Err(FrehmError::new(
                "FREHM_E_REVISION_CONFLICT",
                format!(
                    "Expected revision {}, but project is at revision {}",
                    exp,
                    project.revision()
                ),
            )
            .with_details(JsonValue::Object(vec![
                ("expected_revision".into(), JsonValue::Int(exp)),
                ("actual_revision".into(), JsonValue::Int(project.revision())),
            ])));
        }
    }
    let pre_snap = snapshot_state(project);
    let mut staging = project.clone();

    for (idx, cmd) in commands.iter().enumerate() {
        if let Err(exc) = apply_single_command(&mut staging, cmd) {
            let op_name = cmd.get("op").and_then(|v| v.as_str()).unwrap_or("?");
            return Err(FrehmError::new(
                "FREHM_E_BATCH_ROLLED_BACK",
                format!(
                    "Command #{} ({}) failed; batch rolled back: {}",
                    idx, op_name, exc.message
                ),
            )
            .with_details(JsonValue::Object(vec![
                ("failed_index".into(), JsonValue::Int(idx as i64)),
                ("cause".into(), exc.to_json()),
            ])));
        }
    }

    let next_rev = staging.revision() + 1;
    staging.set_revision(next_rev);
    normalize_project_data(&mut staging.data);
    let val = validate_project(&staging, false);
    if !val.get("ok").and_then(|v| v.as_bool()).unwrap_or(false) {
        let errs = val
            .get("errors")
            .cloned()
            .unwrap_or(JsonValue::Array(Vec::new()));
        let n_err = errs.as_array().map(|a| a.len()).unwrap_or(0);
        return Err(FrehmError::new(
            "FREHM_E_BATCH_ROLLED_BACK",
            format!(
                "Post-batch validation failed ({} error(s)); batch rolled back",
                n_err
            ),
        )
        .with_details(JsonValue::Object(vec![("validation_errors".into(), errs)])));
    }

    restore_state(project, &snapshot_state(&staging));
    if record_history {
        let h = project.ensure_history();
        if let Some(undo_s) = h.get_mut("undo_stack").and_then(|v| v.as_array_mut()) {
            undo_s.push(pre_snap);
            if undo_s.len() > MAX_HISTORY_DEPTH {
                let excess = undo_s.len() - MAX_HISTORY_DEPTH;
                undo_s.drain(0..excess);
            }
        }
        if let Some(redo_s) = h.get_mut("redo_stack").and_then(|v| v.as_array_mut()) {
            redo_s.clear();
        }
    }
    project.set_revision(next_rev);

    Ok(JsonValue::Object(vec![
        ("ok".into(), JsonValue::Bool(true)),
        ("revision".into(), JsonValue::Int(project.revision())),
        (
            "commands_applied".into(),
            JsonValue::Int(commands.len() as i64),
        ),
        (
            "summary".into(),
            val.get("summary")
                .cloned()
                .unwrap_or_else(JsonValue::object),
        ),
    ]))
}

pub fn undo(project: &mut Project) -> FrehmResult<JsonValue> {
    let current_snap = snapshot_state(project);
    let prev_snap = {
        let h = project.ensure_history();
        let u = h
            .get_mut("undo_stack")
            .and_then(|v| v.as_array_mut())
            .unwrap();
        u.pop()
            .ok_or_else(|| FrehmError::new("FREHM_E_HISTORY_EMPTY", "Undo stack is empty"))?
    };
    {
        let h = project.ensure_history();
        h.get_mut("redo_stack")
            .and_then(|v| v.as_array_mut())
            .unwrap()
            .push(current_snap);
    }
    restore_state(project, &prev_snap);
    project.set_revision(project.revision() + 1);
    let val = validate_project(project, false);
    let (u_rem, r_rem) = {
        let h = project.ensure_history();
        (
            h.get("undo_stack")
                .and_then(|v| v.as_array())
                .map(|a| a.len())
                .unwrap_or(0),
            h.get("redo_stack")
                .and_then(|v| v.as_array())
                .map(|a| a.len())
                .unwrap_or(0),
        )
    };
    Ok(JsonValue::Object(vec![
        ("ok".into(), JsonValue::Bool(true)),
        ("action".into(), JsonValue::Str("undo".into())),
        ("revision".into(), JsonValue::Int(project.revision())),
        ("undo_remaining".into(), JsonValue::Int(u_rem as i64)),
        ("redo_remaining".into(), JsonValue::Int(r_rem as i64)),
        (
            "summary".into(),
            val.get("summary")
                .cloned()
                .unwrap_or_else(JsonValue::object),
        ),
    ]))
}

pub fn redo(project: &mut Project) -> FrehmResult<JsonValue> {
    let current_snap = snapshot_state(project);
    let next_snap = {
        let h = project.ensure_history();
        let r = h
            .get_mut("redo_stack")
            .and_then(|v| v.as_array_mut())
            .unwrap();
        r.pop()
            .ok_or_else(|| FrehmError::new("FREHM_E_HISTORY_EMPTY", "Redo stack is empty"))?
    };
    {
        let h = project.ensure_history();
        h.get_mut("undo_stack")
            .and_then(|v| v.as_array_mut())
            .unwrap()
            .push(current_snap);
    }
    restore_state(project, &next_snap);
    project.set_revision(project.revision() + 1);
    let val = validate_project(project, false);
    let (u_rem, r_rem) = {
        let h = project.ensure_history();
        (
            h.get("undo_stack")
                .and_then(|v| v.as_array())
                .map(|a| a.len())
                .unwrap_or(0),
            h.get("redo_stack")
                .and_then(|v| v.as_array())
                .map(|a| a.len())
                .unwrap_or(0),
        )
    };
    Ok(JsonValue::Object(vec![
        ("ok".into(), JsonValue::Bool(true)),
        ("action".into(), JsonValue::Str("redo".into())),
        ("revision".into(), JsonValue::Int(project.revision())),
        ("undo_remaining".into(), JsonValue::Int(u_rem as i64)),
        ("redo_remaining".into(), JsonValue::Int(r_rem as i64)),
        (
            "summary".into(),
            val.get("summary")
                .cloned()
                .unwrap_or_else(JsonValue::object),
        ),
    ]))
}

pub fn load_project(path: &Path) -> FrehmResult<Project> {
    let src = canonicalize_existing_or_lexical(path);
    if !src.is_file() {
        return Err(FrehmError::new(
            "FREHM_E_MEDIA_MISSING",
            format!("Project file not found: {}", src.display()),
        )
        .with_path(src.to_string_lossy()));
    }
    let text = fs::read_to_string(&src).map_err(|e| {
        FrehmError::new(
            "FREHM_E_MEDIA_MISSING",
            format!("Failed to read project {}: {}", src.display(), e),
        )
        .with_path(src.to_string_lossy())
    })?;
    let raw = parse_json(&text).map_err(|e| {
        FrehmError::new(
            "FREHM_E_SCHEMA_INVALID",
            format!("Malformed project JSON: {}", e),
        )
        .with_path(src.to_string_lossy())
    })?;
    if raw.as_object().is_none() {
        return Err(FrehmError::new(
            "FREHM_E_SCHEMA_INVALID",
            "Project JSON root must be an object",
        )
        .with_path(src.to_string_lossy()));
    }
    let base_dir = src.parent().map(|p| p.to_path_buf());
    let proj = Project::new(raw, base_dir, Some(src.clone()));
    let val = validate_project(&proj, false);
    if !val.get("ok").and_then(|v| v.as_bool()).unwrap_or(false) {
        let errs = val
            .get("errors")
            .cloned()
            .unwrap_or(JsonValue::Array(Vec::new()));
        let n = errs.as_array().map(|a| a.len()).unwrap_or(0);
        return Err(FrehmError::new(
            "FREHM_E_SCHEMA_INVALID",
            format!("Invalid project file ({} error(s))", n),
        )
        .with_path(src.to_string_lossy())
        .with_details(JsonValue::Object(vec![("validation_errors".into(), errs)])));
    }
    Ok(proj)
}

fn save_project_unlocked(
    project: &mut Project,
    dst: &Path,
    create_only: bool,
) -> FrehmResult<PathBuf> {
    if create_only && dst.exists() {
        return Err(FrehmError::new(
            "FREHM_E_OVERWRITE_PROTECTED",
            format!(
                "Project file already exists (pass --force to overwrite): {}",
                dst.display()
            ),
        )
        .with_path(dst.to_string_lossy()));
    }
    let protected = project.referenced_asset_paths();
    if protected.contains(dst) {
        return Err(FrehmError::new(
            "FREHM_E_OVERWRITE_PROTECTED",
            format!(
                "Refusing to overwrite referenced source media asset: {}",
                dst.display()
            ),
        )
        .with_path(dst.to_string_lossy()));
    }
    normalize_project_data(&mut project.data);
    let parent = dst
        .parent()
        .ok_or_else(|| FrehmError::new("FREHM_E_OVERWRITE_PROTECTED", "Missing parent dir"))?;
    fs::create_dir_all(parent)
        .map_err(|e| FrehmError::new("FREHM_E_INTERNAL", format!("mkdir failed: {}", e)))?;
    let name = dst
        .file_name()
        .and_then(|n| n.to_str())
        .unwrap_or("project.json");
    let tmp = parent.join(format!(
        ".{}.tmp.{}.{}",
        name,
        current_pid(),
        unique_nonce()
    ));
    let payload = format!("{}\n", project.data.to_string_pretty());
    let write_res = (|| -> std::io::Result<()> {
        let mut f = File::create(&tmp)?;
        f.write_all(payload.as_bytes())?;
        f.sync_all()?;
        fs::rename(&tmp, dst)?;
        Ok(())
    })();
    if let Err(e) = write_res {
        let _ = fs::remove_file(&tmp);
        return Err(FrehmError::new(
            "FREHM_E_INTERNAL",
            format!("Failed to save project: {}", e),
        ));
    }
    project.base_dir = Some(parent.to_path_buf());
    project.project_path = Some(dst.to_path_buf());
    Ok(dst.to_path_buf())
}

pub fn save_project(project: &mut Project, path: &Path, create_only: bool) -> FrehmResult<PathBuf> {
    let raw_dst = check_safe_output_path(path)?;
    let dst = canonicalize_existing_or_lexical(&raw_dst);
    let _lock = acquire_project_lock(&raw_dst)?;
    save_project_unlocked(project, &dst, create_only)
}

pub fn transactional_project_update<F>(path: &Path, f: F) -> FrehmResult<JsonValue>
where
    F: FnOnce(&mut Project) -> FrehmResult<JsonValue>,
{
    let raw_dst = check_safe_output_path(path)?;
    let dst = canonicalize_existing_or_lexical(&raw_dst);
    let _lock = acquire_project_lock(&raw_dst)?;
    let mut proj = load_project(&dst)?;
    let res = f(&mut proj)?;
    save_project_unlocked(&mut proj, &dst, false)?;
    Ok(res)
}

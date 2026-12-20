//! Procedural self-contained Korean demo generator (zero external downloads, zero Python).
//! Generates 250-frame HD (1280x720@30fps, or 640x360 with --fast) re-editable project,
//! multi-clip video, RGBA PNG overlays, Korean subtitles, stereo narration+BGM WAVs,
//! preview PNG, preview half-scale MP4, and cached final MP4.

use std::f64::consts::PI;
use std::fs;
use std::path::Path;

use crate::commands::{apply_commands, save_project};
use crate::engine::{file_sha256, FrehmEngine, RenderOptions};
use crate::error::{FrehmError, FrehmResult};
use crate::json::JsonValue;
use crate::media_io::{EncodeVideoParams, FFmpegMediaIO, MediaIO, RawPixFmt};
use crate::model::create_empty_project;
use crate::path_safety::canonicalize_existing_or_lexical;
use crate::png_io::write_png;
use crate::text::{render_text_rgba, TextRenderParams};
use crate::timebase::Rat;
use crate::wav_io::StreamingWavWriter;

fn make_badge_rgba(w: u32, h: u32) -> FrehmResult<Vec<u8>> {
    let wi = w as i32;
    let hi = h as i32;
    let r = 16i32;
    let mut rgba = vec![0u8; (w * h * 4) as usize];
    for y in 0..hi {
        for x in 0..wi {
            let cx = x.clamp(r, wi - 1 - r);
            let cy = y.clamp(r, hi - 1 - r);
            let d2 = (x - cx) * (x - cx) + (y - cy) * (y - cy);
            if d2 <= r * r {
                let off = ((y as usize) * (w as usize) + (x as usize)) * 4;
                if d2 >= (r - 2) * (r - 2) {
                    rgba[off..off + 4].copy_from_slice(&[255, 235, 220, 255]);
                } else {
                    let g = (x as f64) / ((w.saturating_sub(1)).max(1) as f64);
                    rgba[off] = (228.0 + 18.0 * g).clamp(0.0, 255.0) as u8;
                    rgba[off + 1] = (64.0 + 42.0 * g).clamp(0.0, 255.0) as u8;
                    rgba[off + 2] = (72.0 - 12.0 * g).clamp(0.0, 255.0) as u8;
                    rgba[off + 3] = 232;
                }
            }
        }
    }
    let (tw, th, txt) = render_text_rgba(&TextRenderParams {
        text: "NEW 출시".into(),
        font_size: 22,
        max_width: None,
        align: "center".into(),
        fg_rgb: [255, 255, 255],
        bg_rgba: None,
        stroke_px: 1,
        stroke_rgb: [120, 20, 25],
        char_spacing: 2,
        line_spacing: 4,
        pad_x: 2,
        pad_y: 2,
        font_path: None,
    })?;
    let ox = w.saturating_sub(tw) / 2;
    let oy = h.saturating_sub(th) / 2;
    for y in 0..th.min(h.saturating_sub(oy)) {
        for x in 0..tw.min(w.saturating_sub(ox)) {
            let so = ((y * tw + x) * 4) as usize;
            if txt[so + 3] > 0 {
                let doff = (((oy + y) * w + (ox + x)) * 4) as usize;
                rgba[doff..doff + 4].copy_from_slice(&txt[so..so + 4]);
            }
        }
    }
    Ok(rgba)
}

fn make_glass_panel_rgba(w: u32, h: u32) -> Vec<u8> {
    let wi = w as i32;
    let hi = h as i32;
    let r = 14i32;
    let mut rgba = vec![0u8; (w * h * 4) as usize];
    for y in 0..hi {
        for x in 0..wi {
            let cx = x.clamp(r, wi - 1 - r);
            let cy = y.clamp(r, hi - 1 - r);
            if (x - cx) * (x - cx) + (y - cy) * (y - cy) <= r * r {
                let off = ((y as usize) * (w as usize) + (x as usize)) * 4;
                if y < 8 {
                    rgba[off..off + 4].copy_from_slice(&[56, 210, 245, 240]);
                } else if x < 2 || x >= wi - 2 || y >= hi - 2 {
                    rgba[off..off + 4].copy_from_slice(&[110, 155, 200, 210]);
                } else {
                    rgba[off..off + 4].copy_from_slice(&[18, 26, 44, 185]);
                }
            }
        }
    }
    rgba
}

fn write_synth_wav(path: &Path, duration_s: f64, sr: u32, mode: u8) -> FrehmResult<()> {
    let n = (duration_s * (sr as f64)).round() as usize;
    let mut samples = Vec::with_capacity(n);
    for i in 0..n {
        let t = (i as f64) / (sr as f64);
        let (l, r) = match mode {
            0 => {
                // Intro chime
                let env = (-t * 2.2).exp() * (t / 0.03).min(1.0);
                let s = 0.22
                    * env
                    * ((2.0 * PI * 523.25 * t).sin() + 0.5 * (2.0 * PI * 659.25 * t).sin());
                (s, s * 0.95)
            }
            1 => {
                // Narration synthetic speech-like formant cadence
                let pulse = (2.0 * PI * 2.4 * t).sin().max(0.0);
                let env = pulse.powf(0.6) * (t / 0.05).min(1.0);
                let s = 0.28
                    * env
                    * (0.65 * (2.0 * PI * 220.0 * t).sin() + 0.35 * (2.0 * PI * 440.0 * t).sin());
                (s, s)
            }
            _ => {
                // Warm stereo chord BGM
                let chord = 0.45 * (2.0 * PI * 261.63 * t).sin()
                    + 0.32 * (2.0 * PI * 329.63 * t).sin()
                    + 0.23 * (2.0 * PI * 392.00 * t).sin();
                let beat = 0.75 + 0.25 * (2.0 * PI * 2.0 * t).sin();
                (
                    0.24 * beat * chord,
                    0.24 * beat * (chord * 0.92 + 0.08 * (2.0 * PI * 523.25 * t).sin()),
                )
            }
        };
        samples.push([
            (l * 32767.0).round().clamp(-32768.0, 32767.0) as i16,
            (r * 32767.0).round().clamp(-32768.0, 32767.0) as i16,
        ]);
    }
    let mut w = StreamingWavWriter::create(path, sr, 2)?;
    w.write_stereo_i16(&samples)?;
    w.finish()?;
    Ok(())
}

pub fn create_korean_demo(output_dir: &Path, fast: bool, force: bool) -> FrehmResult<JsonValue> {
    if let Ok(m) = fs::symlink_metadata(output_dir) {
        if m.file_type().is_symlink() {
            return Err(FrehmError::new(
                "FREHM_E_OVERWRITE_PROTECTED",
                format!(
                    "Refusing symlinked demo output_dir: {}",
                    output_dir.display()
                ),
            ));
        }
        if m.is_file() {
            return Err(FrehmError::new(
                "FREHM_E_OVERWRITE_PROTECTED",
                format!(
                    "Demo output_dir is an existing file: {}",
                    output_dir.display()
                ),
            ));
        }
        let non_empty = fs::read_dir(output_dir)
            .map(|mut rd| rd.next().is_some())
            .unwrap_or(false);
        if non_empty && !force {
            return Err(FrehmError::new(
                "FREHM_E_OVERWRITE_PROTECTED",
                format!(
                    "Output directory is not empty (pass --force to overwrite): {}",
                    output_dir.display()
                ),
            ));
        }
    }
    fs::create_dir_all(output_dir).map_err(|e| {
        FrehmError::new(
            "FREHM_E_INTERNAL",
            format!("Failed creating demo output_dir: {}", e),
        )
    })?;
    let root = canonicalize_existing_or_lexical(output_dir);
    let assets_dir = root.join("assets");
    let cache_dir = root.join("cache");
    fs::create_dir_all(&assets_dir).map_err(|e| {
        FrehmError::new(
            "FREHM_E_INTERNAL",
            format!("Failed creating demo assets dir: {}", e),
        )
    })?;

    let (width, height): (u32, u32) = if fast { (640, 360) } else { (1280, 720) };
    let sy = (height as f64) / 720.0;
    let sx = (width as f64) / 1280.0;

    // 1) Overlays
    let badge_w = (240.0 * sx).round().max(120.0) as u32;
    let badge_h = (68.0 * sy).round().max(36.0) as u32;
    let badge_path = assets_dir.join("badge.png");
    let badge_rgba = make_badge_rgba(badge_w, badge_h)?;
    write_png(&badge_path, badge_w, badge_h, 4, &badge_rgba)?;

    let panel_w = (560.0 * sx).round().max(260.0) as u32;
    let panel_h = (190.0 * sy).round().max(90.0) as u32;
    let panel_path = assets_dir.join("glass_panel.png");
    let panel_rgba = make_glass_panel_rgba(panel_w, panel_h);
    write_png(&panel_path, panel_w, panel_h, 4, &panel_rgba)?;

    // 2) Audio assets
    let chime_wav = assets_dir.join("intro_chime.wav");
    let voice_wav = assets_dir.join("narration.wav");
    let bgm_wav = assets_dir.join("bgm.wav");
    write_synth_wav(&chime_wav, 3.6, 48000, 0)?;
    write_synth_wav(&voice_wav, 8.5, 48000, 1)?;
    write_synth_wav(&bgm_wav, 8.5, 48000, 2)?;

    // 3) Procedural 3 source video clips (intro 90f with audio, product 100f with audio, outro 70f audio-less)
    let ff = FFmpegMediaIO::new();
    let intro_mp4 = assets_dir.join("clip_intro.mp4");
    let prod_mp4 = assets_dir.join("clip_product.mp4");
    let outro_mp4 = assets_dir.join("clip_outro.mp4");

    let encode_procedural =
        |dst: &Path, n_frames: usize, wav: Option<&Path>, kind: u8| -> FrehmResult<()> {
            let params = EncodeVideoParams {
                output_path: dst.to_path_buf(),
                width,
                height,
                fps: Rat::new(30, 1),
                in_pix_fmt: RawPixFmt::Rgb24,
                codec: "libx264".into(),
                preset: "ultrafast".into(),
                crf: 18,
                lossless: false,
                pixel_format: Some("yuv420p".into()),
                bframes: 0,
                gop_size: Some(30),
                audio_wav_path: wav.map(|p| p.to_path_buf()),
                audio_bitrate: "192k".into(),
                sample_rate: 48000,
                audio_channels: 2,
                in_color_is_bt709_tv: false,
                isolate_encoder_process: false,
                is_chunk_encode: false,
            };
            let w = width as usize;
            let h = height as usize;
            let mut prod = |emit: &mut dyn FnMut(Vec<u8>) -> FrehmResult<()>| -> FrehmResult<()> {
                for i in 0..n_frames {
                    let phase = (i as f64) / (n_frames.max(1) as f64);
                    let mut frame = vec![0u8; w * h * 3];
                    for y in 0..h {
                        let yf = (y as f64) / (h as f64);
                        for x in 0..w {
                            let xf = (x as f64) / (w as f64);
                            let off = (y * w + x) * 3;
                            match kind {
                                0 => {
                                    let wave = 0.5
                                        + 0.5 * ((xf * 3.5 + yf * 2.0 - phase * 2.0) * PI).sin();
                                    frame[off] = (18.0 + 48.0 * wave) as u8;
                                    frame[off + 1] = (28.0 + 62.0 * (1.0 - yf)) as u8;
                                    frame[off + 2] = (64.0 + 105.0 * wave) as u8;
                                }
                                1 => {
                                    frame[off] = (32.0 + 25.0 * (1.0 - xf)) as u8;
                                    frame[off + 1] = (38.0 + 30.0 * (1.0 - yf)) as u8;
                                    frame[off + 2] = (54.0 + 45.0 * xf) as u8;
                                }
                                _ => {
                                    let dx = xf - (0.5 + 0.1 * (phase * 2.0 * PI).cos());
                                    let dy = yf - 0.45;
                                    let g = (-(dx * dx + dy * dy) / 0.18).exp();
                                    frame[off] = (14.0 + 36.0 * g) as u8;
                                    frame[off + 1] = (52.0 + 115.0 * g) as u8;
                                    frame[off + 2] = (64.0 + 96.0 * g) as u8;
                                }
                            }
                        }
                    }
                    // Animated accent bar
                    let bar_w = ((w as f64) * ((i + 1) as f64) / (n_frames as f64)) as usize;
                    let y0 = h.saturating_sub(14);
                    let y1 = h.saturating_sub(8);
                    for y in y0..y1 {
                        for x in 0..bar_w.min(w) {
                            let off = (y * w + x) * 3;
                            frame[off] = 72;
                            frame[off + 1] = 214;
                            frame[off + 2] = 248;
                        }
                    }
                    emit(frame)?;
                }
                Ok(())
            };
            ff.encode_video_stream(&params, &mut prod)?;
            Ok(())
        };

    encode_procedural(&intro_mp4, 90, Some(&chime_wav), 0)?;
    encode_procedural(&prod_mp4, 100, Some(&chime_wav), 1)?;
    encode_procedural(&outro_mp4, 70, None, 2)?;

    // 4) Build re-editable 250-frame project.json (rev=0)
    let mut proj = create_empty_project(
        "frehm-korean-demo",
        width as i64,
        height as i64,
        30,
        1,
        [10, 14, 24],
        48000,
        2,
        "cfr",
        Some(root.clone()),
    )?;

    let cmds = vec![
        JsonValue::Object(vec![
            ("op".into(), JsonValue::Str("add_asset".into())),
            ("id".into(), JsonValue::Str("intro".into())),
            ("kind".into(), JsonValue::Str("video".into())),
            (
                "path".into(),
                JsonValue::Str("assets/clip_intro.mp4".into()),
            ),
        ]),
        JsonValue::Object(vec![
            ("op".into(), JsonValue::Str("add_asset".into())),
            ("id".into(), JsonValue::Str("product".into())),
            ("kind".into(), JsonValue::Str("video".into())),
            (
                "path".into(),
                JsonValue::Str("assets/clip_product.mp4".into()),
            ),
        ]),
        JsonValue::Object(vec![
            ("op".into(), JsonValue::Str("add_asset".into())),
            ("id".into(), JsonValue::Str("outro".into())),
            ("kind".into(), JsonValue::Str("video".into())),
            (
                "path".into(),
                JsonValue::Str("assets/clip_outro.mp4".into()),
            ),
        ]),
        JsonValue::Object(vec![
            ("op".into(), JsonValue::Str("add_asset".into())),
            ("id".into(), JsonValue::Str("badge".into())),
            ("kind".into(), JsonValue::Str("image".into())),
            ("path".into(), JsonValue::Str("assets/badge.png".into())),
        ]),
        JsonValue::Object(vec![
            ("op".into(), JsonValue::Str("add_asset".into())),
            ("id".into(), JsonValue::Str("panel".into())),
            ("kind".into(), JsonValue::Str("image".into())),
            (
                "path".into(),
                JsonValue::Str("assets/glass_panel.png".into()),
            ),
        ]),
        JsonValue::Object(vec![
            ("op".into(), JsonValue::Str("add_asset".into())),
            ("id".into(), JsonValue::Str("voice".into())),
            ("kind".into(), JsonValue::Str("audio".into())),
            ("path".into(), JsonValue::Str("assets/narration.wav".into())),
        ]),
        JsonValue::Object(vec![
            ("op".into(), JsonValue::Str("add_asset".into())),
            ("id".into(), JsonValue::Str("bgm".into())),
            ("kind".into(), JsonValue::Str("audio".into())),
            ("path".into(), JsonValue::Str("assets/bgm.wav".into())),
        ]),
        JsonValue::Object(vec![
            ("op".into(), JsonValue::Str("add_track".into())),
            ("id".into(), JsonValue::Str("v_main".into())),
            ("kind".into(), JsonValue::Str("video".into())),
            ("z_index".into(), JsonValue::Int(0)),
        ]),
        JsonValue::Object(vec![
            ("op".into(), JsonValue::Str("add_track".into())),
            ("id".into(), JsonValue::Str("i_overlay".into())),
            ("kind".into(), JsonValue::Str("image".into())),
            ("z_index".into(), JsonValue::Int(2)),
        ]),
        JsonValue::Object(vec![
            ("op".into(), JsonValue::Str("add_track".into())),
            ("id".into(), JsonValue::Str("t_subtitles".into())),
            ("kind".into(), JsonValue::Str("subtitle".into())),
            ("z_index".into(), JsonValue::Int(5)),
        ]),
        JsonValue::Object(vec![
            ("op".into(), JsonValue::Str("add_track".into())),
            ("id".into(), JsonValue::Str("a_voice".into())),
            ("kind".into(), JsonValue::Str("audio".into())),
        ]),
        JsonValue::Object(vec![
            ("op".into(), JsonValue::Str("add_track".into())),
            ("id".into(), JsonValue::Str("a_bgm".into())),
            ("kind".into(), JsonValue::Str("audio".into())),
        ]),
        JsonValue::Object(vec![
            ("op".into(), JsonValue::Str("add_clip".into())),
            ("track_id".into(), JsonValue::Str("v_main".into())),
            (
                "clip".into(),
                JsonValue::Object(vec![
                    ("id".into(), JsonValue::Str("c_intro".into())),
                    ("asset_id".into(), JsonValue::Str("intro".into())),
                    ("timeline_start".into(), JsonValue::Int(0)),
                    ("duration".into(), JsonValue::Int(85)),
                    ("source_in".into(), JsonValue::Int(0)),
                    ("source_out".into(), JsonValue::Int(85)),
                ]),
            ),
        ]),
        JsonValue::Object(vec![
            ("op".into(), JsonValue::Str("add_clip".into())),
            ("track_id".into(), JsonValue::Str("v_main".into())),
            (
                "clip".into(),
                JsonValue::Object(vec![
                    ("id".into(), JsonValue::Str("c_product".into())),
                    ("asset_id".into(), JsonValue::Str("product".into())),
                    ("timeline_start".into(), JsonValue::Int(85)),
                    ("duration".into(), JsonValue::Int(95)),
                    ("source_in".into(), JsonValue::Int(0)),
                    ("source_out".into(), JsonValue::Int(95)),
                ]),
            ),
        ]),
        JsonValue::Object(vec![
            ("op".into(), JsonValue::Str("add_clip".into())),
            ("track_id".into(), JsonValue::Str("v_main".into())),
            (
                "clip".into(),
                JsonValue::Object(vec![
                    ("id".into(), JsonValue::Str("c_outro".into())),
                    ("asset_id".into(), JsonValue::Str("outro".into())),
                    ("timeline_start".into(), JsonValue::Int(180)),
                    ("duration".into(), JsonValue::Int(70)),
                    ("source_in".into(), JsonValue::Int(0)),
                    ("source_out".into(), JsonValue::Int(70)),
                ]),
            ),
        ]),
        JsonValue::Object(vec![
            ("op".into(), JsonValue::Str("add_image".into())),
            ("track_id".into(), JsonValue::Str("i_overlay".into())),
            (
                "clip".into(),
                JsonValue::Object(vec![
                    ("id".into(), JsonValue::Str("img_badge".into())),
                    ("asset_id".into(), JsonValue::Str("badge".into())),
                    ("timeline_start".into(), JsonValue::Int(10)),
                    ("duration".into(), JsonValue::Int(165)),
                    (
                        "x".into(),
                        JsonValue::Int((width as i64) - (badge_w as i64) - 24),
                    ),
                    ("y".into(), JsonValue::Int(24)),
                    ("width".into(), JsonValue::Int(badge_w as i64)),
                    ("height".into(), JsonValue::Int(badge_h as i64)),
                    ("opacity".into(), JsonValue::Float(0.95)),
                ]),
            ),
        ]),
        JsonValue::Object(vec![
            ("op".into(), JsonValue::Str("add_image".into())),
            ("track_id".into(), JsonValue::Str("i_overlay".into())),
            (
                "clip".into(),
                JsonValue::Object(vec![
                    ("id".into(), JsonValue::Str("img_panel".into())),
                    ("asset_id".into(), JsonValue::Str("panel".into())),
                    ("timeline_start".into(), JsonValue::Int(86)),
                    ("duration".into(), JsonValue::Int(90)),
                    ("x".into(), JsonValue::Int((36.0 * sx).round() as i64)),
                    ("y".into(), JsonValue::Int((180.0 * sy).round() as i64)),
                    ("width".into(), JsonValue::Int(panel_w as i64)),
                    ("height".into(), JsonValue::Int(panel_h as i64)),
                    ("opacity".into(), JsonValue::Float(0.92)),
                ]),
            ),
        ]),
        JsonValue::Object(vec![
            ("op".into(), JsonValue::Str("add_subtitle".into())),
            ("track_id".into(), JsonValue::Str("t_subtitles".into())),
            (
                "clip".into(),
                JsonValue::Object(vec![
                    ("id".into(), JsonValue::Str("sub_title".into())),
                    (
                        "text".into(),
                        JsonValue::Str("Frehm Rust 독자 영상 편집 엔진".into()),
                    ),
                    ("timeline_start".into(), JsonValue::Int(8)),
                    ("duration".into(), JsonValue::Int(72)),
                    ("x".into(), JsonValue::Int((width / 2) as i64)),
                    ("y".into(), JsonValue::Int((320.0 * sy).round() as i64)),
                    ("anchor".into(), JsonValue::Str("center".into())),
                    ("align".into(), JsonValue::Str("center".into())),
                    (
                        "font_size".into(),
                        JsonValue::Int(((36.0 * sy).round() as i64).max(16)),
                    ),
                    (
                        "fg_rgb".into(),
                        JsonValue::Array(vec![
                            JsonValue::Int(255),
                            JsonValue::Int(255),
                            JsonValue::Int(255),
                        ]),
                    ),
                    (
                        "bg_rgba".into(),
                        JsonValue::Array(vec![
                            JsonValue::Int(12),
                            JsonValue::Int(20),
                            JsonValue::Int(36),
                            JsonValue::Int(200),
                        ]),
                    ),
                    ("stroke_px".into(), JsonValue::Int(1)),
                    ("fade_in_frames".into(), JsonValue::Int(6)),
                    ("fade_out_frames".into(), JsonValue::Int(6)),
                ]),
            ),
        ]),
        JsonValue::Object(vec![
            ("op".into(), JsonValue::Str("add_subtitle".into())),
            ("track_id".into(), JsonValue::Str("t_subtitles".into())),
            (
                "clip".into(),
                JsonValue::Object(vec![
                    ("id".into(), JsonValue::Str("sub_price".into())),
                    (
                        "text".into(),
                        JsonValue::Str("출시가 39,000원 · 로컬 100% 처리".into()),
                    ),
                    ("timeline_start".into(), JsonValue::Int(86)),
                    ("duration".into(), JsonValue::Int(90)),
                    ("x".into(), JsonValue::Int((width / 2) as i64)),
                    ("y".into(), JsonValue::Int((608.0 * sy).round() as i64)),
                    ("anchor".into(), JsonValue::Str("center".into())),
                    ("align".into(), JsonValue::Str("center".into())),
                    (
                        "font_size".into(),
                        JsonValue::Int(((30.0 * sy).round() as i64).max(14)),
                    ),
                    (
                        "fg_rgb".into(),
                        JsonValue::Array(vec![
                            JsonValue::Int(255),
                            JsonValue::Int(232),
                            JsonValue::Int(120),
                        ]),
                    ),
                    (
                        "bg_rgba".into(),
                        JsonValue::Array(vec![
                            JsonValue::Int(14),
                            JsonValue::Int(18),
                            JsonValue::Int(28),
                            JsonValue::Int(215),
                        ]),
                    ),
                    ("stroke_px".into(), JsonValue::Int(1)),
                    ("fade_in_frames".into(), JsonValue::Int(6)),
                    ("fade_out_frames".into(), JsonValue::Int(6)),
                ]),
            ),
        ]),
        JsonValue::Object(vec![
            ("op".into(), JsonValue::Str("add_subtitle".into())),
            ("track_id".into(), JsonValue::Str("t_subtitles".into())),
            (
                "clip".into(),
                JsonValue::Object(vec![
                    ("id".into(), JsonValue::Str("sub_outro".into())),
                    (
                        "text".into(),
                        JsonValue::Str("frehm CLI로 언제든 재편집 가능합니다".into()),
                    ),
                    ("timeline_start".into(), JsonValue::Int(182)),
                    ("duration".into(), JsonValue::Int(62)),
                    ("x".into(), JsonValue::Int((width / 2) as i64)),
                    ("y".into(), JsonValue::Int((320.0 * sy).round() as i64)),
                    ("anchor".into(), JsonValue::Str("center".into())),
                    ("align".into(), JsonValue::Str("center".into())),
                    (
                        "font_size".into(),
                        JsonValue::Int(((34.0 * sy).round() as i64).max(16)),
                    ),
                    (
                        "fg_rgb".into(),
                        JsonValue::Array(vec![
                            JsonValue::Int(255),
                            JsonValue::Int(255),
                            JsonValue::Int(255),
                        ]),
                    ),
                    (
                        "bg_rgba".into(),
                        JsonValue::Array(vec![
                            JsonValue::Int(10),
                            JsonValue::Int(36),
                            JsonValue::Int(36),
                            JsonValue::Int(200),
                        ]),
                    ),
                    ("stroke_px".into(), JsonValue::Int(1)),
                    ("fade_in_frames".into(), JsonValue::Int(8)),
                    ("fade_out_frames".into(), JsonValue::Int(8)),
                ]),
            ),
        ]),
        JsonValue::Object(vec![
            ("op".into(), JsonValue::Str("add_audio".into())),
            ("track_id".into(), JsonValue::Str("a_voice".into())),
            (
                "clip".into(),
                JsonValue::Object(vec![
                    ("id".into(), JsonValue::Str("au_voice".into())),
                    ("asset_id".into(), JsonValue::Str("voice".into())),
                    ("timeline_start".into(), JsonValue::Int(0)),
                    ("duration".into(), JsonValue::Int(250)),
                    ("gain_db".into(), JsonValue::Float(0.0)),
                    ("fade_in_ms".into(), JsonValue::Float(60.0)),
                    ("fade_out_ms".into(), JsonValue::Float(180.0)),
                ]),
            ),
        ]),
        JsonValue::Object(vec![
            ("op".into(), JsonValue::Str("add_audio".into())),
            ("track_id".into(), JsonValue::Str("a_bgm".into())),
            (
                "clip".into(),
                JsonValue::Object(vec![
                    ("id".into(), JsonValue::Str("au_bgm".into())),
                    ("asset_id".into(), JsonValue::Str("bgm".into())),
                    ("timeline_start".into(), JsonValue::Int(0)),
                    ("duration".into(), JsonValue::Int(250)),
                    ("gain_db".into(), JsonValue::Float(-10.5)),
                    ("fade_in_ms".into(), JsonValue::Float(220.0)),
                    ("fade_out_ms".into(), JsonValue::Float(480.0)),
                ]),
            ),
        ]),
    ];

    apply_commands(&mut proj, &cmds, Some(0), false)?;
    proj.set_revision(0);
    let project_file = save_project(&mut proj, &root.join("project.json"), false)?;

    let engine = FrehmEngine::default();
    let preview_png = root.join("preview_frame.png");
    let preview_mp4 = root.join("preview_half.mp4");
    let final_mp4 = root.join("demo_final.mp4");

    let (pw, ph, prgb) = engine.render_frame(&mut proj, 115, 1.0, "auto")?;
    write_png(&preview_png, pw, ph, 3, &prgb)?;
    let prev_png_info = JsonValue::Object(vec![
        ("ok".into(), JsonValue::Bool(true)),
        ("mode".into(), JsonValue::Str("frame_png".into())),
        ("frame_index".into(), JsonValue::Int(115)),
        (
            "output_path".into(),
            JsonValue::Str(preview_png.to_string_lossy().into_owned()),
        ),
        ("width".into(), JsonValue::Int(pw as i64)),
        ("height".into(), JsonValue::Int(ph as i64)),
        ("sha256".into(), JsonValue::Str(file_sha256(&preview_png)?)),
    ]);

    let prev_mp4_res = engine.render(
        &mut proj,
        &preview_mp4,
        &RenderOptions {
            preset: "ultrafast".into(),
            crf: 23,
            scale: 0.5,
            start_frame: 0,
            end_frame: Some(120),
            ..RenderOptions::default()
        },
        None,
    )?;

    let final_res = engine.render(
        &mut proj,
        &final_mp4,
        &RenderOptions {
            preset: if fast {
                "veryfast".into()
            } else {
                "medium".into()
            },
            crf: 18,
            chunk_frames: 50,
            cache_dir: Some(cache_dir.clone()),
            ..RenderOptions::default()
        },
        None,
    )?;

    Ok(JsonValue::Object(vec![
        ("ok".into(), JsonValue::Bool(true)),
        (
            "output_dir".into(),
            JsonValue::Str(root.to_string_lossy().into_owned()),
        ),
        (
            "project_path".into(),
            JsonValue::Str(project_file.to_string_lossy().into_owned()),
        ),
        (
            "demo_mp4".into(),
            JsonValue::Str(final_mp4.to_string_lossy().into_owned()),
        ),
        (
            "preview_png".into(),
            JsonValue::Str(preview_png.to_string_lossy().into_owned()),
        ),
        (
            "preview_mp4".into(),
            JsonValue::Str(preview_mp4.to_string_lossy().into_owned()),
        ),
        (
            "cache_dir".into(),
            JsonValue::Str(cache_dir.to_string_lossy().into_owned()),
        ),
        ("render".into(), final_res.to_json()),
        ("preview_png_info".into(), prev_png_info),
        ("preview_mp4_info".into(), prev_mp4_res.to_json()),
    ]))
}

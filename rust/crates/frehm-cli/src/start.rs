//! One-command first edit. Only the requested excerpt goes into the new project.
use super::{parse_cli_f64, set_single_pos, ArgIter, CliErr, CliResult, NextTok};
use frehm_core::commands::{apply_commands, save_project};
use frehm_core::engine::{FrehmEngine, RenderOptions};
use frehm_core::error::{FrehmError, FrehmResult};
use frehm_core::json::JsonValue::{self, Array, Bool, Int, Object, Str};
use frehm_core::model::{create_empty_project, MAX_TIMELINE_SECONDS};
use frehm_core::png_io::write_png;
use std::fs;
use std::io::{ErrorKind, IsTerminal};
use std::path::{Path, PathBuf};
use std::process::Command;

const HELP: &str = r#"usage: frehm start (interactive)
       frehm start VIDEO [--text CAPTION] [--start SECONDS] [--duration SECONDS] [--output-dir NEW_DIR]

  frehm start "my video.mov"
  frehm start "my video.mov" --start 2.5 --duration 4 --text "Day one"

Cut the first 5 seconds (or less), with short fades and optional text.
Open frehm-edit/final.mp4 to watch. Keep clip.mov beside project.json to
edit again. The preview is preview.png. Output is 30 fps, up to 1280 px
on the long edge. A new numbered folder keeps earlier edits intact."#;

pub(super) fn run(args: &[String]) -> CliResult<(JsonValue, bool)> {
    let mut it = ArgIter::new(args, HELP);
    it.check_help_first()?;
    let mut video = None;
    let mut output = None;
    let mut text = None;
    let mut start = 0.0;
    let mut duration = 5.0;
    while let Some(tok) = it.next_tok()? {
        match tok {
            NextTok::Positional(pos) => set_single_pos(&mut video, pos).map_err(|_| {
                CliErr::Usage("Choose one file. Quote paths with spaces or run frehm in a terminal to drag a video in.".into())
            })?,
            NextTok::Flag(f, iv) => match f.as_str() {
                "--text" => text = Some(it.take_value(&f, iv)?),
                "--output-dir" => output = Some(PathBuf::from(it.take_value(&f, iv)?)),
                "--start" => start = parse_cli_f64(&it.take_value(&f, iv)?, &f)?,
                "--duration" => duration = parse_cli_f64(&it.take_value(&f, iv)?, &f)?,
                other => return Err(CliErr::Usage(format!("unrecognized argument: {other}"))),
            },
        }
    }
    let video = video.ok_or_else(|| CliErr::Usage(format!("choose a local video\n{HELP}")))?;
    if start < 0.0 || !(1.0 / 30.0..=MAX_TIMELINE_SECONDS as f64).contains(&duration) {
        return Err(CliErr::Usage(format!(
            "use --start 0 or later and --duration between 1/30 and {MAX_TIMELINE_SECONDS} seconds"
        )));
    }
    if text.as_ref().is_some_and(|s| s.trim().is_empty()) {
        return Err(CliErr::Usage("provide a caption or omit --text".into()));
    }
    let input = fs::canonicalize(&video)
        .ok()
        .filter(|p| p.is_file())
        .ok_or_else(|| {
            FrehmError::new(
                "FREHM_E_MEDIA_MISSING",
                "File not found. Replace the example path with your own video, or run frehm in a terminal and drag the file in.",
            )
            .with_path(video)
        })?;
    let (result, file) = edit(&input, output.as_deref(), start, duration, text)?;
    if std::io::stdout().is_terminal() {
        eprintln!("Open {} to watch your edit.", file.display());
    }
    Ok((result, false))
}

pub(super) fn edit(
    input: &Path,
    output: Option<&Path>,
    start: f64,
    duration: f64,
    text: Option<String>,
) -> FrehmResult<(JsonValue, PathBuf)> {
    let root = new_folder(output)?;
    let result = first_cut(input, &root, start, duration, text);
    // Only discard our failed import. Never recursively delete a user's directory.
    if result.is_err() && !root.join("project.json").exists() {
        let _ = fs::remove_file(root.join("clip.mov"));
        let _ = fs::remove_dir(&root);
    }
    let result = result?;
    let file = root.join("final.mp4");
    let absolute = std::path::absolute(&file).unwrap_or(file);
    Ok((result, absolute))
}

fn new_folder(requested: Option<&Path>) -> FrehmResult<PathBuf> {
    let mut dir = requested.unwrap_or(Path::new("frehm-edit")).to_owned();
    let mut index = 1;
    loop {
        match fs::create_dir(&dir) {
            Ok(()) => return Ok(dir),
            Err(e) if e.kind() == ErrorKind::AlreadyExists && requested.is_none() => {
                index += 1;
                dir = PathBuf::from(format!("frehm-edit-{index}"));
            }
            Err(e) => {
                return Err(FrehmError::new(
                    "FREHM_E_OVERWRITE_PROTECTED",
                    format!("Choose a new folder in a writable directory ({e})"),
                )
                .with_path(dir.display().to_string()))
            }
        }
    }
}

fn first_cut(
    input: &Path,
    root: &Path,
    start: f64,
    duration: f64,
    text: Option<String>,
) -> FrehmResult<JsonValue> {
    // Normalize phone rotation and variable frame rates once. The project references
    // the local excerpt so it still works if the original is moved or disconnected.
    let status = Command::new("ffmpeg")
        .current_dir(root)
        .args(["-nostdin", "-v", "error", "-n", "-ss", &start.to_string()])
        .args(["-protocol_whitelist", "file", "-format_whitelist", "mov,matroska,avi,mpegts,mpeg,ogg"])
        .arg("-i").arg(input)
        .args(["-t", &duration.to_string(), "-map", "0:V:0", "-map", "0:a:0?"])
        .args(["-map_metadata", "-1", "-map_chapters", "-1"])
        .args(["-vf", "fps=30,scale='min(1280,iw)':'min(1280,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1"])
        .args(["-c:v", "libx264", "-preset", "veryfast", "-crf", "12", "-pix_fmt", "yuv420p"])
        .args(["-c:a", "pcm_s16le", "-ac", "2", "-ar", "48000", "-abort_on", "empty_output"])
        .arg("clip.mov")
        .status()
        .map_err(|e| FrehmError::new("FREHM_E_DECODE", format!("Cannot start ffmpeg. Check your installation ({e})")))?;
    if !status.success() {
        return Err(FrehmError::new("FREHM_E_DECODE",
            "Cannot read this excerpt. Try a local MP4 or MOV with --start before the end of the video."));
    }
    let engine = FrehmEngine::default();
    let media = engine.media_io.probe_media(&root.join("clip.mov"), false)?;
    let frames = media.frame_count as i64;
    if !media.has_video || frames == 0 {
        return Err(FrehmError::new(
            "FREHM_E_INVALID_RANGE",
            "No frames at this position. Try --start 0.",
        ));
    }
    let w = i64::from(media.width);
    let h = i64::from(media.height);
    let fade = 6.min(frames / 5);
    let mut project = create_empty_project(
        "first-cut",
        w,
        h,
        30,
        1,
        [0; 3],
        48000,
        2,
        "cfr",
        Some(root.to_owned()),
    )?;
    let mut commands = vec![
        Object(vec![
            ("op".into(), Str("add_asset".into())),
            ("id".into(), Str("source".into())),
            ("kind".into(), Str("video".into())),
            ("path".into(), Str("clip.mov".into())),
        ]),
        Object(vec![
            ("op".into(), Str("add_track".into())),
            ("id".into(), Str("video".into())),
            ("kind".into(), Str("video".into())),
        ]),
        Object(vec![
            ("op".into(), Str("add_clip".into())),
            ("track_id".into(), Str("video".into())),
            (
                "clip".into(),
                Object(vec![
                    ("id".into(), Str("cut".into())),
                    ("asset_id".into(), Str("source".into())),
                    ("timeline_start".into(), Int(0)),
                    ("duration".into(), Int(frames)),
                    ("source_in".into(), Int(0)),
                    ("source_out".into(), Int(frames)),
                    ("fade_in_frames".into(), Int(fade)),
                    ("fade_out_frames".into(), Int(fade)),
                ]),
            ),
        ]),
    ];
    if let Some(caption) = text {
        commands.push(Object(vec![
            ("op".into(), Str("add_track".into())),
            ("id".into(), Str("titles".into())),
            ("kind".into(), Str("subtitle".into())),
            ("z_index".into(), Int(5)),
        ]));
        commands.push(Object(vec![
            ("op".into(), Str("add_subtitle".into())),
            ("track_id".into(), Str("titles".into())),
            (
                "clip".into(),
                Object(vec![
                    ("id".into(), Str("caption".into())),
                    ("text".into(), Str(caption)),
                    ("timeline_start".into(), Int(0)),
                    ("duration".into(), Int(frames)),
                    ("x".into(), Int(w / 2)),
                    ("y".into(), Int(h * 82 / 100)),
                    ("max_width".into(), Int(w * 9 / 10)),
                    ("anchor".into(), Str("center".into())),
                    ("align".into(), Str("center".into())),
                    ("font_size".into(), Int((w.min(h) / 18).clamp(12, 42))),
                    ("fg_rgb".into(), Array(vec![Int(255); 3])),
                    (
                        "bg_rgba".into(),
                        Array(vec![Int(12), Int(18), Int(30), Int(210)]),
                    ),
                    ("stroke_px".into(), Int(1)),
                ]),
            ),
        ]));
    }
    apply_commands(&mut project, &commands, Some(0), false)?;
    let project_path = root.join("project.json");
    save_project(&mut project, &project_path, true)?;
    let preview = root.join("preview.png");
    let (width, height, rgb) =
        engine.render_frame(&mut project, frames as usize / 2, 1.0, "auto")?;
    write_png(&preview, width, height, 3, &rgb)?;
    let output = root.join("final.mp4");
    engine.render(
        &mut project,
        &output,
        &RenderOptions {
            preset: "veryfast".into(),
            no_cache: true,
            ..RenderOptions::default()
        },
        None,
    )?;
    Ok(Object(vec![
        ("ok".into(), Bool(true)),
        ("output_path".into(), Str(output.display().to_string())),
        ("preview_png".into(), Str(preview.display().to_string())),
        (
            "project_path".into(),
            Str(project_path.display().to_string()),
        ),
        ("duration_frames".into(), Int(frames)),
    ]))
}

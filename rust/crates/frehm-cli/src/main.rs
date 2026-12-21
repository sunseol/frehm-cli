//! Frehm standalone Rust CLI binary (JSON command contract, zero Python dependency).
//! Generalized argparse-compatible CLI parser matching Python reference 65df470 exit codes:
//! - 0: success, --version, -h/--help (top-level and all subcommands)
//! - 1: FrehmError validation / schema / conflict / range / history errors (structured JSON)
//! - 2: CLI usage / argument / choice / type errors (stderr) and input/missing/overwrite/unsafe-cache FrehmErrors
//! - 3: runtime / decode / encode / timeout / GPU-unavailable FrehmErrors

mod guided;
mod start;

use std::env;
use std::fs;
use std::path::{Path, PathBuf};
use std::process;
use std::sync::Arc;

use frehm_core::agent_api::{
    compute_edit_delta, format_concise_render_result, query_project_state,
};
use frehm_core::cache::ChunkCache;
use frehm_core::commands::{
    apply_commands, load_project, redo, save_project, transactional_project_update, undo,
};
use frehm_core::demo::create_korean_demo;
use frehm_core::engine::{file_sha256, FrehmEngine, RenderOptions};
use frehm_core::error::{FrehmError, EXIT_INPUT, EXIT_OK};
use frehm_core::json::{parse_json, JsonValue};
use frehm_core::model::{create_empty_project, validate_project};
use frehm_core::path_safety::{canonicalize_existing_or_lexical, check_safe_output_path};
use frehm_core::png_io::write_png;
use frehm_core::preview_player::{
    run_interactive_json_lines, run_live_preview_http_server, RealtimePreviewSession,
};
use frehm_core::timebase::parse_rational_str;

enum CliErr {
    Usage(String),
    Help(&'static str),
    Frehm(FrehmError),
}

impl From<FrehmError> for CliErr {
    fn from(e: FrehmError) -> Self {
        CliErr::Frehm(e)
    }
}

type CliResult<T> = Result<T, CliErr>;

/// Generalized CLI token stream supporting `--key=value`, `--` end-of-options, and `-h`/`--help`.
struct ArgIter<'a> {
    args: &'a [String],
    idx: usize,
    after_double_dash: bool,
    help_text: &'static str,
}

enum NextTok {
    Flag(String, Option<String>), // (flag_name, inline `=value` if present)
    Positional(String),
}

impl<'a> ArgIter<'a> {
    fn new(args: &'a [String], help_text: &'static str) -> Self {
        Self {
            args,
            idx: 0,
            after_double_dash: false,
            help_text,
        }
    }

    /// Scan for `-h` / `--help` before `--` (matching Python argparse priority).
    fn check_help_first(&self) -> CliResult<()> {
        for a in self.args {
            if a == "--" {
                break;
            }
            if a == "-h" || a == "--help" {
                return Err(CliErr::Help(self.help_text));
            }
        }
        Ok(())
    }

    fn next_tok(&mut self) -> CliResult<Option<NextTok>> {
        while self.idx < self.args.len() {
            let cur = &self.args[self.idx];
            self.idx += 1;
            if !self.after_double_dash && cur == "--" {
                self.after_double_dash = true;
                continue;
            }
            if !self.after_double_dash && cur.starts_with("--") && cur.len() > 2 {
                if let Some((k, v)) = cur.split_once('=') {
                    return Ok(Some(NextTok::Flag(k.to_string(), Some(v.to_string()))));
                }
                return Ok(Some(NextTok::Flag(cur.clone(), None)));
            }
            if !self.after_double_dash
                && cur.starts_with('-')
                && cur.len() > 1
                && !cur.as_bytes()[1].is_ascii_digit()
            {
                return Ok(Some(NextTok::Flag(cur.clone(), None)));
            }
            return Ok(Some(NextTok::Positional(cur.clone())));
        }
        Ok(None)
    }

    fn take_value(&mut self, flag: &str, inline: Option<String>) -> CliResult<String> {
        if let Some(v) = inline {
            return Ok(v);
        }
        if self.idx >= self.args.len() {
            return Err(CliErr::Usage(format!(
                "argument {}: expected one argument",
                flag
            )));
        }
        let v = self.args[self.idx].clone();
        self.idx += 1;
        Ok(v)
    }

    fn require_bool_flag(flag: &str, inline: Option<String>) -> CliResult<()> {
        if inline.is_some() {
            return Err(CliErr::Usage(format!(
                "ignored explicit argument on flag {}",
                flag
            )));
        }
        Ok(())
    }
}

fn parse_cli_i64(val: &str, flag: &str) -> CliResult<i64> {
    val.parse::<i64>()
        .map_err(|_| CliErr::Usage(format!("argument {}: invalid int value: {:?}", flag, val)))
}

fn parse_cli_f64(val: &str, flag: &str) -> CliResult<f64> {
    let v: f64 = val
        .parse()
        .map_err(|_| CliErr::Usage(format!("argument {}: invalid float value: {:?}", flag, val)))?;
    if !v.is_finite() {
        return Err(CliErr::Usage(format!(
            "argument {}: non-finite float value: {:?}",
            flag, val
        )));
    }
    Ok(v)
}

fn check_choice<'a>(val: &'a str, flag: &str, allowed: &[&str]) -> CliResult<&'a str> {
    if allowed.contains(&val) {
        Ok(val)
    } else {
        Err(CliErr::Usage(format!(
            "argument {}: invalid choice: {:?} (choose from {})",
            flag,
            val,
            allowed.join(", ")
        )))
    }
}

fn set_single_pos(slot: &mut Option<String>, val: String) -> CliResult<()> {
    if slot.is_none() {
        *slot = Some(val);
        Ok(())
    } else {
        Err(CliErr::Usage(format!("unrecognized arguments: {}", val)))
    }
}

fn emit(payload: &JsonValue, compact: bool) {
    if compact {
        println!("{}", payload.to_string_compact());
    } else {
        println!("{}", payload.to_string_pretty());
    }
}

fn parse_rgb(s: &str) -> Result<[i64; 3], FrehmError> {
    let parts: Vec<&str> = s.split(',').map(|p| p.trim()).collect();
    if parts.len() != 3 {
        return Err(FrehmError::new(
            "FREHM_E_SCHEMA_INVALID",
            format!("Expected R,G,B triple, got {:?}", s),
        ));
    }
    let mut vals = [0i64; 3];
    for (i, p) in parts.iter().enumerate() {
        let v: i64 = p.parse().map_err(|_| {
            FrehmError::new(
                "FREHM_E_SCHEMA_INVALID",
                format!("Invalid RGB integer {:?}", p),
            )
        })?;
        if !(0..=255).contains(&v) {
            return Err(FrehmError::new(
                "FREHM_E_INVALID_RANGE",
                format!("RGB components must be in [0, 255], got {}", v),
            ));
        }
        vals[i] = v;
    }
    Ok(vals)
}

const HELP_TOP: &str = "usage: frehm [-h] [--version] {start,init,inspect,validate,query,edit,undo,redo,preview,render,backends,play,cache,demo} ...\n\nFrehm — Standalone AI-Agent Local Video Editing Engine\n\nInteractive first edit: frehm\nWith a file: frehm start \"my video.mov\" --text \"A day at the beach\"\n\ncommands:\n  start      Cut a local video, add an optional caption and export an editable project and MP4\n  init       Create a new empty project JSON\n  inspect    Inspect a project JSON or local media file\n  validate   Validate project schema, semantics, and optional asset paths\n  query      Selective state query for token-efficient AI agent inspection\n  edit       Atomically apply JSON edit commands with revision guard and rollback\n  undo       Undo the last committed edit batch\n  redo       Redo the last undone edit batch\n  preview    Render a single-frame PNG or scaled partial MP4 preview\n  render     Render final MP4/MKV with optional persistent chunk cache\n  backends   Inspect native CPU and macOS Metal GPU backend availability and telemetry\n  play       Live real-time timeline A/V preview playback (play/pause/seek/step/live-edit)\n  cache      Inspect or clear a persistent chunk cache directory\n  demo       Generate self-contained Korean demo video, previews, and editable project";

const HELP_INIT: &str = "usage: frehm init [-h] [--project-id PROJECT_ID] [--width WIDTH] [--height HEIGHT] [--fps FPS] [--bg BG] [--timing-mode {cfr,vfr_passthrough}] [--force] project";
const HELP_INSPECT: &str = "usage: frehm inspect [-h] [--check-assets] [--vfr-pts] target";
const HELP_VALIDATE: &str = "usage: frehm validate [-h] [--check-assets] project";
const HELP_QUERY: &str = "usage: frehm query [-h] [--sections SECTIONS] [--track-kind {video,image,subtitle,audio}] [--clip-ids CLIP_IDS] [--frame-range FRAME_RANGE] [--fields FIELDS] [--summary-only] [--compact-json] project";
const HELP_EDIT: &str = "usage: frehm edit [-h] [--commands COMMANDS] [--commands-file COMMANDS_FILE] [--expected-revision EXPECTED_REVISION] [--response-mode {full,delta,concise}] [--compact-json] project";
const HELP_UNDO: &str = "usage: frehm undo [-h] project";
const HELP_REDO: &str = "usage: frehm redo [-h] project";
const HELP_PREVIEW: &str = "usage: frehm preview [-h] --output OUTPUT [--frame FRAME] [--start START] [--end END] [--scale SCALE] [--cache-dir CACHE_DIR] [--backend {auto,gpu,cpu}] [--timeout-s TIMEOUT_S] project";
const HELP_RENDER: &str = "usage: frehm render [-h] --output OUTPUT [--cache-dir CACHE_DIR] [--no-cache] [--chunk-frames CHUNK_FRAMES] [--codec CODEC] [--preset PRESET] [--crf CRF] [--lossless] [--pixel-format PIXEL_FORMAT] [--bframes BFRAMES] [--gop-size GOP_SIZE] [--timing-mode {cfr,vfr_passthrough}] [--audio-only] [--audio-bitrate AUDIO_BITRATE] [--no-anti-clip] [--start START] [--end END] [--backend {auto,gpu,cpu}] [--max-retries MAX_RETRIES] [--timeout-s TIMEOUT_S] [--concise] [--compact-json] project";
const HELP_BACKENDS: &str = "usage: frehm backends [-h]";
const HELP_PLAY: &str = "usage: frehm play [-h] [--scale SCALE] [--backend {auto,gpu,cpu}] [--start START] [--end END] [--unpaced] [--interactive] [--web] [--host HOST] [--port PORT] [--allow-non-loopback] project";
const HELP_CACHE: &str = "usage: frehm cache [-h] --cache-dir CACHE_DIR {status,clear}";
const HELP_DEMO: &str = "usage: frehm demo [-h] --output-dir OUTPUT_DIR [--fast] [--force]";

fn cmd_init(args: &[String]) -> CliResult<(JsonValue, bool)> {
    let mut it = ArgIter::new(args, HELP_INIT);
    it.check_help_first()?;

    let mut project: Option<String> = None;
    let mut project_id = "frehm-project".to_string();
    let mut width = 1280i64;
    let mut height = 720i64;
    let mut fps_s = "30/1".to_string();
    let mut bg_s = "0,0,0".to_string();
    let mut timing_mode = "cfr".to_string();
    let mut force = false;

    while let Some(tok) = it.next_tok()? {
        match tok {
            NextTok::Positional(pos) => set_single_pos(&mut project, pos)?,
            NextTok::Flag(f, iv) => match f.as_str() {
                "--project-id" => project_id = it.take_value(&f, iv)?,
                "--width" => width = parse_cli_i64(&it.take_value(&f, iv)?, &f)?,
                "--height" => height = parse_cli_i64(&it.take_value(&f, iv)?, &f)?,
                "--fps" => fps_s = it.take_value(&f, iv)?,
                "--bg" => bg_s = it.take_value(&f, iv)?,
                "--timing-mode" => {
                    let v = it.take_value(&f, iv)?;
                    check_choice(&v, &f, &["cfr", "vfr_passthrough"])?;
                    timing_mode = v;
                }
                "--force" => {
                    ArgIter::require_bool_flag(&f, iv)?;
                    force = true;
                }
                other => return Err(CliErr::Usage(format!("unrecognized arguments: {}", other))),
            },
        }
    }
    let proj_path = project
        .ok_or_else(|| CliErr::Usage("the following arguments are required: project".into()))?;
    let fps = parse_rational_str(&fps_s, "fps")?;
    let bg = parse_rgb(&bg_s)?;
    let mut proj = create_empty_project(
        &project_id,
        width,
        height,
        fps.num as i64,
        fps.den as i64,
        bg,
        48000,
        2,
        &timing_mode,
        None,
    )?;
    let out = save_project(&mut proj, Path::new(&proj_path), !force)?;
    Ok((
        JsonValue::Object(vec![
            ("ok".into(), JsonValue::Bool(true)),
            (
                "project_path".into(),
                JsonValue::Str(out.to_string_lossy().into_owned()),
            ),
            (
                "project_id".into(),
                JsonValue::Str(proj.project_id().into()),
            ),
            ("revision".into(), JsonValue::Int(proj.revision())),
        ]),
        false,
    ))
}

fn cmd_inspect(args: &[String]) -> CliResult<(JsonValue, bool)> {
    let mut it = ArgIter::new(args, HELP_INSPECT);
    it.check_help_first()?;

    let mut target: Option<String> = None;
    let mut check_assets = false;
    let mut vfr_pts = false;

    while let Some(tok) = it.next_tok()? {
        match tok {
            NextTok::Positional(pos) => set_single_pos(&mut target, pos)?,
            NextTok::Flag(f, iv) => match f.as_str() {
                "--check-assets" => {
                    ArgIter::require_bool_flag(&f, iv)?;
                    check_assets = true;
                }
                "--vfr-pts" => {
                    ArgIter::require_bool_flag(&f, iv)?;
                    vfr_pts = true;
                }
                other => return Err(CliErr::Usage(format!("unrecognized arguments: {}", other))),
            },
        }
    }
    let t_str = target
        .ok_or_else(|| CliErr::Usage("the following arguments are required: target".into()))?;
    let t_path = Path::new(&t_str);
    if t_path
        .extension()
        .and_then(|e| e.to_str())
        .map(|e| e.eq_ignore_ascii_case("json"))
        .unwrap_or(false)
    {
        let proj = load_project(t_path)?;
        let val = validate_project(&proj, check_assets);
        let assets: Vec<JsonValue> = proj
            .data
            .get("assets")
            .and_then(|v| v.as_object())
            .map(|o| o.iter().map(|(_, v)| v.clone()).collect())
            .unwrap_or_default();
        let tracks: Vec<JsonValue> = proj
            .data
            .get("tracks")
            .and_then(|v| v.as_array())
            .map(|ts| {
                ts.iter()
                    .map(|t| {
                        let clips = t.get("clips").and_then(|c| c.as_array());
                        let cids: Vec<JsonValue> = clips
                            .map(|cs| cs.iter().filter_map(|c| c.get("id").cloned()).collect())
                            .unwrap_or_default();
                        let n = cids.len() as i64;
                        JsonValue::Object(vec![
                            ("id".into(), t.get("id").cloned().unwrap_or(JsonValue::Null)),
                            (
                                "kind".into(),
                                t.get("kind").cloned().unwrap_or(JsonValue::Null),
                            ),
                            (
                                "z_index".into(),
                                JsonValue::Int(
                                    t.get("z_index").and_then(|v| v.as_i64()).unwrap_or(0),
                                ),
                            ),
                            (
                                "muted".into(),
                                JsonValue::Bool(
                                    t.get("muted").and_then(|v| v.as_bool()).unwrap_or(false),
                                ),
                            ),
                            ("clip_ids".into(), JsonValue::Array(cids)),
                            ("clip_count".into(), JsonValue::Int(n)),
                        ])
                    })
                    .collect()
            })
            .unwrap_or_default();
        let hist = proj.data.get("history");
        let u_len = hist
            .and_then(|h| h.get("undo_stack"))
            .and_then(|v| v.as_array())
            .map(|a| a.len() as i64)
            .unwrap_or(0);
        let r_len = hist
            .and_then(|h| h.get("redo_stack"))
            .and_then(|v| v.as_array())
            .map(|a| a.len() as i64)
            .unwrap_or(0);
        let abs = canonicalize_existing_or_lexical(t_path);
        return Ok((
            JsonValue::Object(vec![
                ("ok".into(), JsonValue::Bool(true)),
                ("kind".into(), JsonValue::Str("project".into())),
                (
                    "project_path".into(),
                    JsonValue::Str(abs.to_string_lossy().into_owned()),
                ),
                ("revision".into(), JsonValue::Int(proj.revision())),
                ("validation".into(), val),
                ("assets".into(), JsonValue::Array(assets)),
                ("tracks".into(), JsonValue::Array(tracks)),
                (
                    "history_depth".into(),
                    JsonValue::Object(vec![
                        ("undo".into(), JsonValue::Int(u_len)),
                        ("redo".into(), JsonValue::Int(r_len)),
                    ]),
                ),
            ]),
            false,
        ));
    }
    let eng = FrehmEngine::default();
    let probe = eng.inspect_media(t_path, vfr_pts)?;
    Ok((
        JsonValue::Object(vec![
            ("ok".into(), JsonValue::Bool(true)),
            ("kind".into(), JsonValue::Str("media".into())),
            ("probe".into(), probe),
        ]),
        false,
    ))
}

fn cmd_validate(args: &[String]) -> CliResult<(JsonValue, bool)> {
    let mut it = ArgIter::new(args, HELP_VALIDATE);
    it.check_help_first()?;

    let mut project: Option<String> = None;
    let mut check_assets = false;
    while let Some(tok) = it.next_tok()? {
        match tok {
            NextTok::Positional(pos) => set_single_pos(&mut project, pos)?,
            NextTok::Flag(f, iv) => match f.as_str() {
                "--check-assets" => {
                    ArgIter::require_bool_flag(&f, iv)?;
                    check_assets = true;
                }
                other => return Err(CliErr::Usage(format!("unrecognized arguments: {}", other))),
            },
        }
    }
    let p_str = project
        .ok_or_else(|| CliErr::Usage("the following arguments are required: project".into()))?;
    let p = Path::new(&p_str);
    let proj = load_project(p)?;
    let val = validate_project(&proj, check_assets);
    let abs = canonicalize_existing_or_lexical(p);
    if !val.get("ok").and_then(|v| v.as_bool()).unwrap_or(false) {
        let errs = val
            .get("errors")
            .cloned()
            .unwrap_or(JsonValue::Array(Vec::new()));
        let n = errs.as_array().map(|a| a.len()).unwrap_or(0);
        return Err(FrehmError::new(
            "FREHM_E_SCHEMA_INVALID",
            format!("Validation failed with {} error(s)", n),
        )
        .with_path(abs.to_string_lossy())
        .with_details(JsonValue::Object(vec![("validation_errors".into(), errs)]))
        .into());
    }
    let mut out = JsonValue::Object(vec![
        ("ok".into(), JsonValue::Bool(true)),
        (
            "project_path".into(),
            JsonValue::Str(abs.to_string_lossy().into_owned()),
        ),
    ]);
    if let Some(pairs) = val.as_object() {
        for (k, v) in pairs {
            if k != "ok" {
                out.insert(k.clone(), v.clone());
            }
        }
    }
    Ok((out, false))
}

fn cmd_query(args: &[String]) -> CliResult<(JsonValue, bool)> {
    let mut it = ArgIter::new(args, HELP_QUERY);
    it.check_help_first()?;

    let mut project: Option<String> = None;
    let mut sections: Option<Vec<String>> = None;
    let mut track_kind: Option<String> = None;
    let mut clip_ids: Option<Vec<String>> = None;
    let mut frame_range_raw: Option<String> = None;
    let mut fields: Option<Vec<String>> = None;
    let mut summary_only = false;
    let mut compact = false;

    while let Some(tok) = it.next_tok()? {
        match tok {
            NextTok::Positional(pos) => set_single_pos(&mut project, pos)?,
            NextTok::Flag(f, iv) => match f.as_str() {
                "--sections" => {
                    let s = it.take_value(&f, iv)?;
                    sections = Some(
                        s.split(',')
                            .map(|x| x.trim().to_string())
                            .filter(|x| !x.is_empty())
                            .collect(),
                    );
                }
                "--track-kind" => {
                    let v = it.take_value(&f, iv)?;
                    check_choice(&v, &f, &["video", "image", "subtitle", "audio"])?;
                    track_kind = Some(v);
                }
                "--clip-ids" => {
                    let s = it.take_value(&f, iv)?;
                    clip_ids = Some(
                        s.split(',')
                            .map(|x| x.trim().to_string())
                            .filter(|x| !x.is_empty())
                            .collect(),
                    );
                }
                "--frame-range" => frame_range_raw = Some(it.take_value(&f, iv)?),
                "--fields" => {
                    let s = it.take_value(&f, iv)?;
                    fields = Some(
                        s.split(',')
                            .map(|x| x.trim().to_string())
                            .filter(|x| !x.is_empty())
                            .collect(),
                    );
                }
                "--summary-only" => {
                    ArgIter::require_bool_flag(&f, iv)?;
                    summary_only = true;
                }
                "--compact-json" => {
                    ArgIter::require_bool_flag(&f, iv)?;
                    compact = true;
                }
                other => return Err(CliErr::Usage(format!("unrecognized arguments: {}", other))),
            },
        }
    }
    let p_str = project
        .ok_or_else(|| CliErr::Usage("the following arguments are required: project".into()))?;
    let proj = load_project(Path::new(&p_str))?;
    let frame_range = if let Some(ref s) = frame_range_raw {
        let parts: Vec<&str> = s.split(':').map(|x| x.trim()).collect();
        if parts.len() != 2 {
            return Err(FrehmError::new(
                "FREHM_E_SCHEMA_INVALID",
                format!("Expected --frame-range START:END, got {:?}", s),
            )
            .into());
        }
        let sa: i64 = parts[0].parse().map_err(|_| {
            FrehmError::new(
                "FREHM_E_SCHEMA_INVALID",
                format!("Invalid frame-range start: {:?}", parts[0]),
            )
        })?;
        let sb: i64 = parts[1].parse().map_err(|_| {
            FrehmError::new(
                "FREHM_E_SCHEMA_INVALID",
                format!("Invalid frame-range end: {:?}", parts[1]),
            )
        })?;
        Some((sa, sb))
    } else {
        None
    };
    let out = query_project_state(
        &proj,
        sections.as_deref(),
        track_kind.as_deref(),
        clip_ids.as_deref(),
        frame_range,
        fields.as_deref(),
        summary_only,
    );
    Ok((out, compact))
}

fn cmd_edit(args: &[String]) -> CliResult<(JsonValue, bool)> {
    let mut it = ArgIter::new(args, HELP_EDIT);
    it.check_help_first()?;

    let mut project: Option<String> = None;
    let mut commands_s: Option<String> = None;
    let mut commands_file: Option<String> = None;
    let mut expected_revision: Option<i64> = None;
    let mut response_mode = "full".to_string();
    let mut compact = false;

    while let Some(tok) = it.next_tok()? {
        match tok {
            NextTok::Positional(pos) => set_single_pos(&mut project, pos)?,
            NextTok::Flag(f, iv) => match f.as_str() {
                "--commands" => commands_s = Some(it.take_value(&f, iv)?),
                "--commands-file" => commands_file = Some(it.take_value(&f, iv)?),
                "--expected-revision" => {
                    expected_revision = Some(parse_cli_i64(&it.take_value(&f, iv)?, &f)?);
                }
                "--response-mode" => {
                    let v = it.take_value(&f, iv)?;
                    check_choice(&v, &f, &["full", "delta", "concise"])?;
                    response_mode = v;
                }
                "--compact-json" => {
                    ArgIter::require_bool_flag(&f, iv)?;
                    compact = true;
                }
                other => return Err(CliErr::Usage(format!("unrecognized arguments: {}", other))),
            },
        }
    }
    let p_str = project
        .ok_or_else(|| CliErr::Usage("the following arguments are required: project".into()))?;
    if commands_s.is_some() && commands_file.is_some() {
        return Err(FrehmError::new(
            "FREHM_E_SCHEMA_INVALID",
            "Specify only one of --commands or --commands-file",
        )
        .into());
    }
    let raw_str = match (commands_s, commands_file) {
        (Some(s), None) => s,
        (None, Some(f)) => fs::read_to_string(&f).map_err(|e| {
            FrehmError::new(
                "FREHM_E_MEDIA_MISSING",
                format!("Failed to read commands file {}: {}", f, e),
            )
            .with_path(f)
        })?,
        _ => {
            return Err(FrehmError::new(
                "FREHM_E_SCHEMA_INVALID",
                "Either --commands or --commands-file is required",
            )
            .into())
        }
    };
    let parsed = parse_json(&raw_str).map_err(|e| {
        FrehmError::new(
            "FREHM_E_SCHEMA_INVALID",
            format!("Invalid commands JSON: {}", e),
        )
    })?;
    let cmds: Vec<JsonValue> = match parsed {
        JsonValue::Array(a) => a,
        JsonValue::Object(_) => vec![parsed],
        _ => {
            return Err(FrehmError::new(
                "FREHM_E_SCHEMA_INVALID",
                "commands must be a JSON list or object",
            )
            .into())
        }
    };
    let p_path = Path::new(&p_str);
    let abs = canonicalize_existing_or_lexical(p_path);
    let res = transactional_project_update(p_path, |proj| {
        let before = if response_mode == "delta" || response_mode == "concise" {
            Some(proj.data.clone())
        } else {
            None
        };
        let r = apply_commands(proj, &cmds, expected_revision, true)?;
        if let Some(ref b) = before {
            let applied = r
                .get("commands_applied")
                .and_then(|v| v.as_i64())
                .unwrap_or(cmds.len() as i64) as usize;
            return Ok(compute_edit_delta(b, proj, applied, &response_mode));
        }
        let mut full = JsonValue::Object(vec![(
            "project_path".into(),
            JsonValue::Str(abs.to_string_lossy().into_owned()),
        )]);
        if let Some(pairs) = r.as_object() {
            for (k, v) in pairs {
                full.insert(k.clone(), v.clone());
            }
        }
        Ok(full)
    })?;
    Ok((res, compact))
}

fn cmd_undo_redo(args: &[String], is_undo: bool) -> CliResult<(JsonValue, bool)> {
    let mut it = ArgIter::new(args, if is_undo { HELP_UNDO } else { HELP_REDO });
    it.check_help_first()?;

    let mut project: Option<String> = None;
    while let Some(tok) = it.next_tok()? {
        match tok {
            NextTok::Positional(pos) => set_single_pos(&mut project, pos)?,
            NextTok::Flag(f, _) => {
                return Err(CliErr::Usage(format!("unrecognized arguments: {}", f)))
            }
        }
    }
    let p_str = project
        .ok_or_else(|| CliErr::Usage("the following arguments are required: project".into()))?;
    let p_path = Path::new(&p_str);
    let abs = canonicalize_existing_or_lexical(p_path);
    let r =
        transactional_project_update(p_path, |proj| if is_undo { undo(proj) } else { redo(proj) })?;
    let mut out = JsonValue::Object(vec![(
        "project_path".into(),
        JsonValue::Str(abs.to_string_lossy().into_owned()),
    )]);
    if let Some(pairs) = r.as_object() {
        for (k, v) in pairs {
            out.insert(k.clone(), v.clone());
        }
    }
    Ok((out, false))
}

fn cmd_render(args: &[String]) -> CliResult<(JsonValue, bool)> {
    let mut it = ArgIter::new(args, HELP_RENDER);
    it.check_help_first()?;

    let mut project: Option<String> = None;
    let mut output: Option<String> = None;
    let mut opts = RenderOptions::default();
    let mut chunk_frames_i: i64 = 60;
    let mut start_i: i64 = 0;
    let mut end_i: Option<i64> = None;
    let mut max_retries_i: i64 = 1;
    let mut concise = false;
    let mut compact = false;

    while let Some(tok) = it.next_tok()? {
        match tok {
            NextTok::Positional(pos) => set_single_pos(&mut project, pos)?,
            NextTok::Flag(f, iv) => match f.as_str() {
                "--output" => output = Some(it.take_value(&f, iv)?),
                "--cache-dir" => opts.cache_dir = Some(PathBuf::from(it.take_value(&f, iv)?)),
                "--no-cache" => {
                    ArgIter::require_bool_flag(&f, iv)?;
                    opts.no_cache = true;
                }
                "--chunk-frames" => chunk_frames_i = parse_cli_i64(&it.take_value(&f, iv)?, &f)?,
                "--codec" => opts.codec = it.take_value(&f, iv)?,
                "--preset" => opts.preset = it.take_value(&f, iv)?,
                "--crf" => opts.crf = parse_cli_i64(&it.take_value(&f, iv)?, &f)?,
                "--lossless" => {
                    ArgIter::require_bool_flag(&f, iv)?;
                    opts.lossless = true;
                }
                "--pixel-format" => opts.pixel_format = Some(it.take_value(&f, iv)?),
                "--bframes" => opts.bframes = parse_cli_i64(&it.take_value(&f, iv)?, &f)?,
                "--gop-size" => {
                    opts.gop_size = Some(parse_cli_i64(&it.take_value(&f, iv)?, &f)?);
                }
                "--timing-mode" => {
                    let v = it.take_value(&f, iv)?;
                    check_choice(&v, &f, &["cfr", "vfr_passthrough"])?;
                    opts.timing_mode = Some(v);
                }
                "--audio-only" => {
                    ArgIter::require_bool_flag(&f, iv)?;
                    opts.audio_only = true;
                }
                "--audio-bitrate" => opts.audio_bitrate = it.take_value(&f, iv)?,
                "--no-anti-clip" => {
                    ArgIter::require_bool_flag(&f, iv)?;
                    opts.anti_clip = false;
                }
                "--start" => start_i = parse_cli_i64(&it.take_value(&f, iv)?, &f)?,
                "--end" => end_i = Some(parse_cli_i64(&it.take_value(&f, iv)?, &f)?),
                "--backend" => {
                    let v = it.take_value(&f, iv)?;
                    check_choice(&v, &f, &["auto", "gpu", "cpu"])?;
                    opts.backend = v;
                }
                "--max-retries" => max_retries_i = parse_cli_i64(&it.take_value(&f, iv)?, &f)?,
                "--timeout-s" => {
                    opts.timeout_s = Some(parse_cli_f64(&it.take_value(&f, iv)?, &f)?);
                }
                "--concise" => {
                    ArgIter::require_bool_flag(&f, iv)?;
                    concise = true;
                }
                "--compact-json" => {
                    ArgIter::require_bool_flag(&f, iv)?;
                    compact = true;
                }
                other => return Err(CliErr::Usage(format!("unrecognized arguments: {}", other))),
            },
        }
    }

    let p_str = project
        .ok_or_else(|| CliErr::Usage("the following arguments are required: project".into()))?;
    let out_str = output
        .ok_or_else(|| CliErr::Usage("the following arguments are required: --output".into()))?;

    if chunk_frames_i < 1 {
        return Err(FrehmError::new(
            "FREHM_E_INVALID_RANGE",
            format!("--chunk-frames must be >= 1, got {}", chunk_frames_i),
        )
        .into());
    }
    if start_i < 0 {
        return Err(FrehmError::new(
            "FREHM_E_INVALID_RANGE",
            format!("--start must be >= 0, got {}", start_i),
        )
        .into());
    }
    if let Some(e) = end_i {
        if e < 0 {
            return Err(FrehmError::new(
                "FREHM_E_INVALID_RANGE",
                format!("--end must be >= 0, got {}", e),
            )
            .into());
        }
    }
    if !(0..=5).contains(&max_retries_i) {
        return Err(FrehmError::new(
            "FREHM_E_INVALID_RANGE",
            format!("--max-retries must be in [0, 5], got {}", max_retries_i),
        )
        .into());
    }
    if let Some(ts) = opts.timeout_s {
        if ts <= 0.0 {
            return Err(FrehmError::new(
                "FREHM_E_INVALID_RANGE",
                format!("--timeout-s must be > 0, got {}", ts),
            )
            .into());
        }
    }
    opts.chunk_frames = chunk_frames_i as usize;
    opts.start_frame = start_i as usize;
    opts.end_frame = end_i.map(|v| v as usize);
    opts.max_retries = max_retries_i as usize;

    let mut proj = load_project(Path::new(&p_str))?;
    let eng = FrehmEngine::default();
    let res = eng.render(&mut proj, Path::new(&out_str), &opts, None)?;
    let full = res.to_json();
    if concise {
        Ok((format_concise_render_result(&full), compact))
    } else {
        Ok((full, compact))
    }
}

fn cmd_backends(args: &[String]) -> CliResult<(JsonValue, bool)> {
    let mut it = ArgIter::new(args, HELP_BACKENDS);
    it.check_help_first()?;
    if let Some(tok) = it.next_tok()? {
        let extra = match tok {
            NextTok::Flag(f, _) | NextTok::Positional(f) => f,
        };
        return Err(CliErr::Usage(format!("unrecognized arguments: {}", extra)));
    }
    let eng = FrehmEngine::default();
    let info = eng.backend_info();
    let mut out = JsonValue::Object(vec![("ok".into(), JsonValue::Bool(true))]);
    if let Some(pairs) = info.as_object() {
        for (k, v) in pairs {
            out.insert(k.clone(), v.clone());
        }
    }
    Ok((out, false))
}

fn cmd_preview(args: &[String]) -> CliResult<(JsonValue, bool)> {
    let mut it = ArgIter::new(args, HELP_PREVIEW);
    it.check_help_first()?;

    let mut project: Option<String> = None;
    let mut output: Option<String> = None;
    let mut frame_i: Option<i64> = None;
    let mut start_i: i64 = 0;
    let mut end_i: Option<i64> = None;
    let mut scale: f64 = 0.5;
    let mut cache_dir: Option<PathBuf> = None;
    let mut backend = "auto".to_string();
    let mut timeout_s: Option<f64> = None;

    while let Some(tok) = it.next_tok()? {
        match tok {
            NextTok::Positional(pos) => set_single_pos(&mut project, pos)?,
            NextTok::Flag(f, iv) => match f.as_str() {
                "--output" => output = Some(it.take_value(&f, iv)?),
                "--frame" => frame_i = Some(parse_cli_i64(&it.take_value(&f, iv)?, &f)?),
                "--start" => start_i = parse_cli_i64(&it.take_value(&f, iv)?, &f)?,
                "--end" => end_i = Some(parse_cli_i64(&it.take_value(&f, iv)?, &f)?),
                "--scale" => scale = parse_cli_f64(&it.take_value(&f, iv)?, &f)?,
                "--cache-dir" => cache_dir = Some(PathBuf::from(it.take_value(&f, iv)?)),
                "--backend" => {
                    let v = it.take_value(&f, iv)?;
                    check_choice(&v, &f, &["auto", "gpu", "cpu"])?;
                    backend = v;
                }
                "--timeout-s" => timeout_s = Some(parse_cli_f64(&it.take_value(&f, iv)?, &f)?),
                other => return Err(CliErr::Usage(format!("unrecognized arguments: {}", other))),
            },
        }
    }

    let p_str = project
        .ok_or_else(|| CliErr::Usage("the following arguments are required: project".into()))?;
    let out_str = output
        .ok_or_else(|| CliErr::Usage("the following arguments are required: --output".into()))?;
    if scale <= 0.0 || scale > 4.0 {
        return Err(FrehmError::new(
            "FREHM_E_INVALID_RANGE",
            format!("--scale must be in (0, 4.0], got {}", scale),
        )
        .into());
    }
    if start_i < 0 {
        return Err(FrehmError::new(
            "FREHM_E_INVALID_RANGE",
            format!("--start must be >= 0, got {}", start_i),
        )
        .into());
    }
    if let Some(e) = end_i {
        if e < 0 {
            return Err(FrehmError::new(
                "FREHM_E_INVALID_RANGE",
                format!("--end must be >= 0, got {}", e),
            )
            .into());
        }
    }
    if let Some(ts) = timeout_s {
        if ts <= 0.0 {
            return Err(FrehmError::new(
                "FREHM_E_INVALID_RANGE",
                format!("--timeout-s must be > 0, got {}", ts),
            )
            .into());
        }
    }

    let mut proj = load_project(Path::new(&p_str))?;
    let eng = FrehmEngine::default();
    let out_path = Path::new(&out_str);

    if let Some(fi) = frame_i {
        if fi < 0 {
            return Err(FrehmError::new(
                "FREHM_E_INVALID_RANGE",
                format!("--frame must be >= 0, got {}", fi),
            )
            .into());
        }
        let fidx = fi as usize;
        let safe_dst = check_safe_output_path(out_path)?;
        let (w, h, rgb) = eng.render_frame(&mut proj, fidx, scale, &backend)?;
        let written = write_png(&safe_dst, w, h, 3, &rgb)?;
        let sha = file_sha256(&written)?;
        return Ok((
            JsonValue::Object(vec![
                ("ok".into(), JsonValue::Bool(true)),
                ("mode".into(), JsonValue::Str("frame_png".into())),
                ("frame_index".into(), JsonValue::Int(fidx as i64)),
                (
                    "output_path".into(),
                    JsonValue::Str(written.to_string_lossy().into_owned()),
                ),
                ("width".into(), JsonValue::Int(w as i64)),
                ("height".into(), JsonValue::Int(h as i64)),
                ("sha256".into(), JsonValue::Str(sha)),
            ]),
            false,
        ));
    }

    let opts = RenderOptions {
        preset: "ultrafast".into(),
        crf: 23,
        scale,
        start_frame: start_i as usize,
        end_frame: end_i.map(|v| v as usize),
        backend,
        timeout_s,
        cache_dir,
        ..RenderOptions::default()
    };
    let res = eng.render(&mut proj, out_path, &opts, None)?;
    Ok((res.to_json(), false))
}

fn cmd_cache(args: &[String]) -> CliResult<(JsonValue, bool)> {
    let mut it = ArgIter::new(args, HELP_CACHE);
    it.check_help_first()?;

    let mut action: Option<String> = None;
    let mut cache_dir: Option<String> = None;

    while let Some(tok) = it.next_tok()? {
        match tok {
            NextTok::Positional(pos) => set_single_pos(&mut action, pos)?,
            NextTok::Flag(f, iv) => match f.as_str() {
                "--cache-dir" => cache_dir = Some(it.take_value(&f, iv)?),
                other => return Err(CliErr::Usage(format!("unrecognized arguments: {}", other))),
            },
        }
    }
    let act = action.ok_or_else(|| {
        CliErr::Usage("the following arguments are required: cache_action".into())
    })?;
    check_choice(&act, "cache_action", &["status", "clear"])?;
    let cdir = cache_dir
        .ok_or_else(|| CliErr::Usage("the following arguments are required: --cache-dir".into()))?;
    let cache = ChunkCache::open(Path::new(&cdir), false)?;
    let info = match act.as_str() {
        "status" => cache.status()?,
        "clear" => cache.clear()?,
        _ => unreachable!(),
    };
    let mut out = JsonValue::Object(vec![("ok".into(), JsonValue::Bool(true))]);
    if let Some(pairs) = info.as_object() {
        for (k, v) in pairs {
            out.insert(k.clone(), v.clone());
        }
    }
    Ok((out, false))
}

fn cmd_demo(args: &[String]) -> CliResult<(JsonValue, bool)> {
    let mut it = ArgIter::new(args, HELP_DEMO);
    it.check_help_first()?;

    let mut output_dir: Option<String> = None;
    let mut fast = false;
    let mut force = false;

    while let Some(tok) = it.next_tok()? {
        match tok {
            NextTok::Positional(pos) => {
                return Err(CliErr::Usage(format!("unrecognized arguments: {}", pos)))
            }
            NextTok::Flag(f, iv) => match f.as_str() {
                "--output-dir" => output_dir = Some(it.take_value(&f, iv)?),
                "--fast" => {
                    ArgIter::require_bool_flag(&f, iv)?;
                    fast = true;
                }
                "--force" => {
                    ArgIter::require_bool_flag(&f, iv)?;
                    force = true;
                }
                other => return Err(CliErr::Usage(format!("unrecognized arguments: {}", other))),
            },
        }
    }
    let out_str = output_dir.ok_or_else(|| {
        CliErr::Usage("the following arguments are required: --output-dir".into())
    })?;
    let res = create_korean_demo(Path::new(&out_str), fast, force)?;
    Ok((res, false))
}

fn cmd_play(args: &[String]) -> CliResult<Option<(JsonValue, bool)>> {
    let mut it = ArgIter::new(args, HELP_PLAY);
    it.check_help_first()?;

    let mut project: Option<String> = None;
    let mut scale: f64 = 1.0;
    let mut backend = "auto".to_string();
    let mut start_i: Option<i64> = None;
    let mut end_i: Option<i64> = None;
    let mut unpaced = false;
    let mut interactive = false;
    let mut web = false;
    let mut host = "127.0.0.1".to_string();
    let mut port_i: i64 = 0;
    let mut allow_non_loopback = false;

    while let Some(tok) = it.next_tok()? {
        match tok {
            NextTok::Positional(pos) => set_single_pos(&mut project, pos)?,
            NextTok::Flag(f, iv) => match f.as_str() {
                "--scale" => scale = parse_cli_f64(&it.take_value(&f, iv)?, &f)?,
                "--backend" => {
                    let v = it.take_value(&f, iv)?;
                    check_choice(&v, &f, &["auto", "gpu", "cpu"])?;
                    backend = v;
                }
                "--start" => start_i = Some(parse_cli_i64(&it.take_value(&f, iv)?, &f)?),
                "--end" => end_i = Some(parse_cli_i64(&it.take_value(&f, iv)?, &f)?),
                "--unpaced" => {
                    ArgIter::require_bool_flag(&f, iv)?;
                    unpaced = true;
                }
                "--interactive" => {
                    ArgIter::require_bool_flag(&f, iv)?;
                    interactive = true;
                }
                "--web" => {
                    ArgIter::require_bool_flag(&f, iv)?;
                    web = true;
                }
                "--host" => host = it.take_value(&f, iv)?,
                "--port" => port_i = parse_cli_i64(&it.take_value(&f, iv)?, &f)?,
                "--allow-non-loopback" => {
                    ArgIter::require_bool_flag(&f, iv)?;
                    allow_non_loopback = true;
                }
                other => return Err(CliErr::Usage(format!("unrecognized arguments: {}", other))),
            },
        }
    }

    let p_str = project
        .ok_or_else(|| CliErr::Usage("the following arguments are required: project".into()))?;
    if !(0..=65535).contains(&port_i) {
        return Err(FrehmError::new(
            "FREHM_E_INVALID_RANGE",
            format!("--port must be in [0, 65535], got {}", port_i),
        )
        .into());
    }
    if let Some(s) = start_i {
        if s < 0 {
            return Err(FrehmError::new(
                "FREHM_E_INVALID_RANGE",
                format!("--start must be >= 0, got {}", s),
            )
            .into());
        }
    }
    if let Some(e) = end_i {
        if e < 0 {
            return Err(FrehmError::new(
                "FREHM_E_INVALID_RANGE",
                format!("--end must be >= 0, got {}", e),
            )
            .into());
        }
    }
    let proj = load_project(Path::new(&p_str))?;
    let session = Arc::new(RealtimePreviewSession::new(proj, scale, &backend)?);

    if web {
        run_live_preview_http_server(
            Arc::clone(&session),
            &host,
            port_i as u16,
            allow_non_loopback,
        )?;
        return Ok(Some((session.get_state(), false)));
    }
    if interactive {
        run_interactive_json_lines(&session)?;
        return Ok(None);
    }
    let mut play_res = session.play_range(
        start_i.map(|v| v as usize),
        end_i.map(|v| v as usize),
        !unpaced,
    )?;
    play_res.insert("session", session.get_state());
    Ok(Some((play_res, false)))
}

fn run(argv: &[String]) -> i32 {
    if guided::available() && (argv.is_empty() || (argv.len() == 1 && argv[0] == "start")) {
        return finish(guided::run().map(|_| None), false);
    }
    if argv.is_empty() {
        eprintln!("frehm: error: the following arguments are required: command");
        eprintln!("{}", HELP_TOP);
        return EXIT_INPUT;
    }
    if matches!(argv[0].as_str(), "-h" | "--help") {
        println!("{}", HELP_TOP);
        return EXIT_OK;
    }
    if argv[0] == "--version" {
        println!("frehm {}", frehm_core::VERSION);
        return EXIT_OK;
    }

    let sub = argv[0].as_str();
    let rest = &argv[1..];
    let compact_flag = rest.iter().any(|a| a == "--compact-json");

    let res: CliResult<Option<(JsonValue, bool)>> = match sub {
        "start" => start::run(rest).map(Some),
        "init" => cmd_init(rest).map(Some),
        "inspect" => cmd_inspect(rest).map(Some),
        "validate" => cmd_validate(rest).map(Some),
        "query" => cmd_query(rest).map(Some),
        "edit" => cmd_edit(rest).map(Some),
        "undo" => cmd_undo_redo(rest, true).map(Some),
        "redo" => cmd_undo_redo(rest, false).map(Some),
        "preview" => cmd_preview(rest).map(Some),
        "render" => cmd_render(rest).map(Some),
        "backends" => cmd_backends(rest).map(Some),
        "play" => cmd_play(rest),
        "cache" => cmd_cache(rest).map(Some),
        "demo" => cmd_demo(rest).map(Some),
        other => Err(CliErr::Usage(format!(
            "argument command: invalid choice: {:?}",
            other
        ))),
    };

    finish(res, compact_flag)
}

fn finish(res: CliResult<Option<(JsonValue, bool)>>, compact_flag: bool) -> i32 {
    match res {
        Ok(Some((payload, compact))) => {
            emit(&payload, compact);
            EXIT_OK
        }
        Ok(None) => EXIT_OK,
        Err(CliErr::Help(text)) => {
            println!("{}", text);
            EXIT_OK
        }
        Err(CliErr::Usage(msg)) => {
            eprintln!("frehm: error: {}", msg);
            EXIT_INPUT
        }
        Err(CliErr::Frehm(err)) => {
            let payload = JsonValue::Object(vec![
                ("ok".into(), JsonValue::Bool(false)),
                ("error".into(), err.to_json()),
            ]);
            emit(&payload, compact_flag);
            err.exit_code()
        }
    }
}

fn main() {
    let args: Vec<String> = env::args().skip(1).collect();
    process::exit(run(&args));
}

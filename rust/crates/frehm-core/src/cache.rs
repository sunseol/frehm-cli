//! Persistent content-addressed video chunk cache for Rust Frehm engine:
//! - Distinct schema version (`frehm-rust-chunk-cache-v1`) so Rust NEVER deletes or
//!   unverified-reuses Python cache directories.
//! - Strict dangerous directory, symlink, and owned-filename protection (never touches
//!   unrelated user files).
//! - File-byte SHA-256 dependency hashing (source assets + fonts) + render config hashing.
//! - PID-alive safe stale temp cleanup & automatic corrupt chunk quarantine + rebuild.

use std::collections::HashMap;
use std::fs::{self, File};
use std::io::{Read, Write};
use std::path::{Path, PathBuf};
use std::sync::{Mutex, OnceLock};
use std::time::UNIX_EPOCH;

use crate::error::{FrehmError, FrehmResult};
use crate::json::{parse_json, JsonValue};
use crate::model::Project;
use crate::path_safety::{
    canonicalize_existing_or_lexical, current_pid, pid_is_alive, unique_nonce,
};
use crate::render_ctx::{project_asset_path, project_canvas, project_tracks};
use crate::sha256::Sha256;
use crate::text::load_frehm_font;

pub const CACHE_SCHEMA_VERSION: &str = "frehm-rust-chunk-cache-v1";
pub const CACHE_MARKER_NAME: &str = ".frehm_cache_marker.json";

type ShaCacheKey = (String, u64, u128);

fn sha_memo() -> &'static Mutex<HashMap<ShaCacheKey, String>> {
    static MEMO: OnceLock<Mutex<HashMap<ShaCacheKey, String>>> = OnceLock::new();
    MEMO.get_or_init(|| Mutex::new(HashMap::new()))
}

pub fn sha256_file_streaming(path: &Path) -> FrehmResult<String> {
    let rp = canonicalize_existing_or_lexical(path);
    let key = fs::metadata(&rp).ok().map(|m| {
        let mtime = m
            .modified()
            .ok()
            .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
            .map(|d| d.as_nanos())
            .unwrap_or(0);
        (rp.to_string_lossy().to_string(), m.len(), mtime)
    });
    if let Some(ref k) = key {
        if let Ok(g) = sha_memo().lock() {
            if let Some(hit) = g.get(k) {
                return Ok(hit.clone());
            }
        }
    }
    let mut f = File::open(&rp).map_err(|e| {
        FrehmError::new(
            "FREHM_E_MEDIA_MISSING",
            format!("Failed reading {}: {}", rp.display(), e),
        )
        .with_path(rp.to_string_lossy())
    })?;
    let mut h = Sha256::new();
    let mut buf = vec![0u8; 1024 * 1024];
    loop {
        let n = f.read(&mut buf).map_err(|e| {
            FrehmError::new(
                "FREHM_E_INTERNAL",
                format!("Read error hashing {}: {}", rp.display(), e),
            )
        })?;
        if n == 0 {
            break;
        }
        h.update(&buf[..n]);
    }
    let digest = h.finalize_hex();
    if let Some(k) = key {
        if let Ok(mut g) = sha_memo().lock() {
            if g.len() >= 256 {
                g.clear();
            }
            g.insert(k, digest.clone());
        }
    }
    Ok(digest)
}

fn is_hex_lower(s: &str, expected_len: usize) -> bool {
    s.len() == expected_len && s.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
}

fn is_digits(s: &str, expected_len: Option<usize>) -> bool {
    !s.is_empty()
        && expected_len.map(|l| s.len() == l).unwrap_or(true)
        && s.bytes().all(|b| b.is_ascii_digit())
}

/// Strictly match ONLY Frehm-generated chunk/meta/temp filenames.
pub fn is_owned_cache_filename(name: &str) -> bool {
    // chunk_NNNN_<16hex>.(mp4|mkv)
    if let Some(rest) = name.strip_prefix("chunk_") {
        if let Some(stem) = rest
            .strip_suffix(".mp4")
            .or_else(|| rest.strip_suffix(".mkv"))
        {
            if let Some((idx, hex)) = stem.split_once('_') {
                if is_digits(idx, Some(4)) && is_hex_lower(hex, 16) {
                    return true;
                }
            }
        }
        if let Some(stem) = rest.strip_suffix(".meta.json") {
            if let Some((idx, hex)) = stem.split_once('_') {
                if is_digits(idx, Some(4)) && is_hex_lower(hex, 16) {
                    return true;
                }
            }
        }
    }
    parse_temp_owner_pid(name).is_some()
}

/// Match `(chunk|meta)_NNNN.tmp.<pid>.<8hex>.(mp4|mkv|json)` and return owner PID.
fn parse_temp_owner_pid(name: &str) -> Option<u32> {
    let rest = name
        .strip_prefix("chunk_")
        .or_else(|| name.strip_prefix("meta_"))?;
    let body = rest
        .strip_suffix(".mp4")
        .or_else(|| rest.strip_suffix(".mkv"))
        .or_else(|| rest.strip_suffix(".json"))?;
    let parts: Vec<&str> = body.split('.').collect();
    if parts.len() != 4 {
        return None;
    }
    if !is_digits(parts[0], Some(4))
        || parts[1] != "tmp"
        || !is_digits(parts[2], None)
        || !is_hex_lower(parts[3], 8)
    {
        return None;
    }
    parts[2].parse::<u32>().ok()
}

fn validate_safe_cache_dir_path(raw_dir: &Path) -> FrehmResult<PathBuf> {
    if let Ok(meta) = fs::symlink_metadata(raw_dir) {
        if meta.file_type().is_symlink() {
            return Err(FrehmError::new(
                "FREHM_E_CACHE_UNSAFE_DIR",
                format!(
                    "Refusing to operate on symlinked cache directory: {}",
                    raw_dir.display()
                ),
            )
            .with_path(raw_dir.to_string_lossy()));
        }
        if !meta.is_dir() {
            return Err(FrehmError::new(
                "FREHM_E_CACHE_UNSAFE_DIR",
                format!(
                    "Cache path exists and is not a directory: {}",
                    raw_dir.display()
                ),
            )
            .with_path(raw_dir.to_string_lossy()));
        }
    }
    let resolved = canonicalize_existing_or_lexical(raw_dir);
    let mut forbidden: Vec<PathBuf> = vec![
        PathBuf::from("/"),
        canonicalize_existing_or_lexical(Path::new("/tmp")),
        canonicalize_existing_or_lexical(Path::new("/var")),
        canonicalize_existing_or_lexical(Path::new("/etc")),
        canonicalize_existing_or_lexical(Path::new("/usr")),
        canonicalize_existing_or_lexical(Path::new("/bin")),
    ];
    if Path::new("/System").exists() {
        forbidden.push(canonicalize_existing_or_lexical(Path::new("/System")));
    }
    if let Ok(home) = std::env::var("HOME") {
        if !home.is_empty() {
            forbidden.push(canonicalize_existing_or_lexical(Path::new(&home)));
        }
    }
    let depth = resolved.components().count();
    if forbidden.contains(&resolved) || depth <= 2 {
        return Err(FrehmError::new(
            "FREHM_E_CACHE_UNSAFE_DIR",
            format!(
                "Refusing to use dangerous or top-level system directory as cache: {}",
                resolved.display()
            ),
        )
        .with_path(resolved.to_string_lossy()));
    }
    Ok(resolved)
}

fn has_valid_marker(cache_dir: &Path) -> bool {
    let marker = cache_dir.join(CACHE_MARKER_NAME);
    if let Ok(m) = fs::symlink_metadata(&marker) {
        if m.file_type().is_symlink() || !m.is_file() {
            return false;
        }
    } else {
        return false;
    }
    let Ok(txt) = fs::read_to_string(&marker) else {
        return false;
    };
    let Ok(val) = parse_json(&txt) else {
        return false;
    };
    val.get("owner").and_then(|v| v.as_str()) == Some("frehm")
        && val.get("schema").and_then(|v| v.as_str()) == Some(CACHE_SCHEMA_VERSION)
}

fn write_marker(cache_dir: &Path) -> FrehmResult<()> {
    let marker = cache_dir.join(CACHE_MARKER_NAME);
    if let Ok(m) = fs::symlink_metadata(&marker) {
        if m.file_type().is_symlink() {
            return Err(FrehmError::new(
                "FREHM_E_CACHE_UNSAFE_DIR",
                format!("Refusing symlinked marker: {}", marker.display()),
            )
            .with_path(marker.to_string_lossy()));
        }
    }
    let payload = JsonValue::Object(vec![
        ("owner".into(), JsonValue::Str("frehm".into())),
        ("schema".into(), JsonValue::Str(CACHE_SCHEMA_VERSION.into())),
    ]);
    let body = format!("{}\n", payload.to_string_pretty());
    let tmp = cache_dir.join(format!(".marker.tmp.{}.{}", current_pid(), unique_nonce()));
    let res = (|| -> std::io::Result<()> {
        let mut f = File::create(&tmp)?;
        f.write_all(body.as_bytes())?;
        f.sync_all()?;
        fs::rename(&tmp, &marker)?;
        Ok(())
    })();
    if let Err(e) = res {
        let _ = fs::remove_file(&tmp);
        return Err(FrehmError::new(
            "FREHM_E_INTERNAL",
            format!("Failed writing cache marker: {}", e),
        ));
    }
    Ok(())
}

pub struct ChunkCache {
    pub cache_dir: PathBuf,
    pub corrupt_quarantined: usize,
    pub stale_temps_cleaned: usize,
}

impl ChunkCache {
    pub fn open(cache_dir: &Path, create: bool) -> FrehmResult<Self> {
        let dir = validate_safe_cache_dir_path(cache_dir)?;
        if !dir.exists() {
            if !create {
                return Err(FrehmError::new(
                    "FREHM_E_CACHE_UNSAFE_DIR",
                    format!("Cache directory does not exist: {}", dir.display()),
                )
                .with_path(dir.to_string_lossy()));
            }
            fs::create_dir_all(&dir).map_err(|e| {
                FrehmError::new(
                    "FREHM_E_INTERNAL",
                    format!("Failed creating cache dir: {}", e),
                )
            })?;
            write_marker(&dir)?;
        } else if !has_valid_marker(&dir) {
            let is_empty = fs::read_dir(&dir)
                .map(|mut rd| rd.next().is_none())
                .unwrap_or(false);
            if create && is_empty {
                write_marker(&dir)?;
            } else {
                return Err(FrehmError::new(
                    "FREHM_E_CACHE_UNSAFE_DIR",
                    format!(
                        "Directory is not a Frehm-Rust-owned cache (missing {} with schema {}): {}",
                        CACHE_MARKER_NAME,
                        CACHE_SCHEMA_VERSION,
                        dir.display()
                    ),
                )
                .with_path(dir.to_string_lossy()));
            }
        }
        let mut cache = Self {
            cache_dir: dir,
            corrupt_quarantined: 0,
            stale_temps_cleaned: 0,
        };
        cache.stale_temps_cleaned = cache.cleanup_temp_files(false);
        Ok(cache)
    }

    fn safe_unlink_owned(&self, p: &Path) -> bool {
        let Ok(m) = fs::symlink_metadata(p) else {
            return false;
        };
        if m.file_type().is_symlink() || !m.is_file() {
            return false;
        }
        let Some(name) = p.file_name().and_then(|n| n.to_str()) else {
            return false;
        };
        if !is_owned_cache_filename(name) {
            return false;
        }
        fs::remove_file(p).is_ok()
    }

    pub fn cleanup_temp_files(&self, include_self: bool) -> usize {
        if !has_valid_marker(&self.cache_dir) {
            return 0;
        }
        let my_pid = current_pid();
        let mut removed = 0usize;
        let Ok(rd) = fs::read_dir(&self.cache_dir) else {
            return 0;
        };
        for entry in rd.flatten() {
            let p = entry.path();
            let Ok(m) = fs::symlink_metadata(&p) else {
                continue;
            };
            if m.file_type().is_symlink() || !m.is_file() {
                continue;
            }
            let Some(name) = p.file_name().and_then(|n| n.to_str()) else {
                continue;
            };
            let Some(owner_pid) = parse_temp_owner_pid(name) else {
                continue;
            };
            if owner_pid == my_pid && !include_self {
                continue;
            }
            if owner_pid != my_pid && pid_is_alive(owner_pid as i32) {
                continue;
            }
            if fs::remove_file(&p).is_ok() {
                removed += 1;
            }
        }
        removed
    }

    pub fn compute_chunk_key(
        &self,
        project: &Project,
        chunk_index: usize,
        start_frame: usize,
        end_frame: usize,
        encode_params: &JsonValue,
        file_digest_cache: &mut HashMap<String, String>,
    ) -> FrehmResult<String> {
        let mut active_specs: Vec<JsonValue> = Vec::new();
        let mut dep_digests: Vec<(String, JsonValue)> = Vec::new();
        let mut seen_deps: HashMap<String, String> = HashMap::new();

        let mut digest_path = |p: &Path| -> String {
            let rp = canonicalize_existing_or_lexical(p);
            let k = rp.to_string_lossy().to_string();
            if let Some(d) = file_digest_cache.get(&k) {
                return d.clone();
            }
            let d = if rp.is_file() {
                sha256_file_streaming(&rp).unwrap_or_else(|_| "ERR".into())
            } else {
                "MISSING".into()
            };
            file_digest_cache.insert(k, d.clone());
            d
        };

        for (ti, track) in project_tracks(project).iter().enumerate() {
            let tkind = track.get("kind").and_then(|v| v.as_str()).unwrap_or("");
            if tkind == "audio"
                || track
                    .get("muted")
                    .and_then(|v| v.as_bool())
                    .unwrap_or(false)
            {
                continue;
            }
            let tid = track.get("id").and_then(|v| v.as_str()).unwrap_or("");
            let tz = track.get("z_index").and_then(|v| v.as_i64()).unwrap_or(0);
            if let Some(clips) = track.get("clips").and_then(|v| v.as_array()) {
                for (ci, clip) in clips.iter().enumerate() {
                    let c_start = clip
                        .get("timeline_start")
                        .and_then(|v| v.as_i64())
                        .unwrap_or(0) as usize;
                    let c_dur = clip.get("duration").and_then(|v| v.as_i64()).unwrap_or(0) as usize;
                    let c_end = c_start + c_dur;
                    if c_end <= start_frame || c_start >= end_frame {
                        continue;
                    }
                    active_specs.push(JsonValue::Object(vec![
                        ("track_index".into(), JsonValue::Int(ti as i64)),
                        ("track_id".into(), JsonValue::Str(tid.into())),
                        ("track_kind".into(), JsonValue::Str(tkind.into())),
                        ("track_z".into(), JsonValue::Int(tz)),
                        ("clip_index".into(), JsonValue::Int(ci as i64)),
                        ("clip".into(), clip.clone()),
                    ]));
                    if let Some(aid) = clip.get("asset_id").and_then(|v| v.as_str()) {
                        let dk = format!("asset:{}", aid);
                        seen_deps.entry(dk).or_insert_with(|| {
                            let rp = project_asset_path(project, aid);
                            digest_path(&rp)
                        });
                    }
                    if tkind == "subtitle" {
                        let fp_opt = clip
                            .get("font_path")
                            .and_then(|v| v.as_str())
                            .filter(|s| !s.is_empty())
                            .map(|s| project.resolve_asset_path(s).unwrap_or_else(PathBuf::from));
                        if let Some(ref fp) = fp_opt {
                            let fname = fp
                                .file_name()
                                .and_then(|n| n.to_str())
                                .unwrap_or("custom_font");
                            let dk = format!("font:{}", fname);
                            seen_deps.entry(dk).or_insert_with(|| digest_path(fp));
                        } else {
                            let dk = "font:embedded_default".to_string();
                            seen_deps.entry(dk).or_insert_with(|| {
                                load_frehm_font(None)
                                    .map(|f| f.sha256.clone())
                                    .unwrap_or_else(|_| "embedded".into())
                            });
                        }
                    }
                }
            }
        }
        let mut dep_keys: Vec<String> = seen_deps.keys().cloned().collect();
        dep_keys.sort();
        for k in dep_keys {
            dep_digests.push((k.clone(), JsonValue::Str(seen_deps.remove(&k).unwrap())));
        }

        let canvas = project_canvas(project);
        let payload = JsonValue::Object(vec![
            (
                "cache_schema".into(),
                JsonValue::Str(CACHE_SCHEMA_VERSION.into()),
            ),
            ("chunk_index".into(), JsonValue::Int(chunk_index as i64)),
            ("start_frame".into(), JsonValue::Int(start_frame as i64)),
            ("end_frame".into(), JsonValue::Int(end_frame as i64)),
            (
                "canvas".into(),
                JsonValue::Object(vec![
                    (
                        "width".into(),
                        JsonValue::Int(
                            canvas.get("width").and_then(|v| v.as_i64()).unwrap_or(1280),
                        ),
                    ),
                    (
                        "height".into(),
                        JsonValue::Int(
                            canvas.get("height").and_then(|v| v.as_i64()).unwrap_or(720),
                        ),
                    ),
                    (
                        "fps_num".into(),
                        JsonValue::Int(
                            canvas.get("fps_num").and_then(|v| v.as_i64()).unwrap_or(30),
                        ),
                    ),
                    (
                        "fps_den".into(),
                        JsonValue::Int(canvas.get("fps_den").and_then(|v| v.as_i64()).unwrap_or(1)),
                    ),
                    (
                        "bg_rgb".into(),
                        canvas.get("bg_rgb").cloned().unwrap_or_else(|| {
                            JsonValue::Array(vec![
                                JsonValue::Int(0),
                                JsonValue::Int(0),
                                JsonValue::Int(0),
                            ])
                        }),
                    ),
                ]),
            ),
            ("encode".into(), encode_params.clone()),
            ("active_clips".into(), JsonValue::Array(active_specs)),
            ("dep_digests".into(), JsonValue::Object(dep_digests)),
        ]);

        let canonical = payload.to_string_canonical_sorted();
        let mut h = Sha256::new();
        h.update(canonical.as_bytes());
        Ok(h.finalize_hex())
    }

    pub fn chunk_paths(&self, chunk_index: usize, key: &str, ext: &str) -> (PathBuf, PathBuf) {
        let stem = format!("chunk_{:04}_{}", chunk_index, &key[..16.min(key.len())]);
        (
            self.cache_dir.join(format!("{}.{}", stem, ext)),
            self.cache_dir.join(format!("{}.meta.json", stem)),
        )
    }

    pub fn lookup(
        &mut self,
        chunk_index: usize,
        key: &str,
        expected_frames: usize,
        ext: &str,
    ) -> Option<PathBuf> {
        let (cpath, mpath) = self.chunk_paths(chunk_index, key, ext);
        let cm = fs::symlink_metadata(&cpath).ok()?;
        let mm = fs::symlink_metadata(&mpath).ok()?;
        if cm.file_type().is_symlink()
            || mm.file_type().is_symlink()
            || !cm.is_file()
            || !mm.is_file()
        {
            return None;
        }
        let valid = (|| -> bool {
            let Ok(txt) = fs::read_to_string(&mpath) else {
                return false;
            };
            let Ok(meta) = parse_json(&txt) else {
                return false;
            };
            if meta.get("schema").and_then(|v| v.as_str()) != Some(CACHE_SCHEMA_VERSION) {
                return false;
            }
            if meta.get("key").and_then(|v| v.as_str()) != Some(key) {
                return false;
            }
            if meta.get("frame_count").and_then(|v| v.as_i64()) != Some(expected_frames as i64) {
                return false;
            }
            let actual_size = cm.len();
            if actual_size == 0
                || meta.get("size_bytes").and_then(|v| v.as_i64()) != Some(actual_size as i64)
            {
                return false;
            }
            let Ok(actual_sha) = sha256_file_streaming(&cpath) else {
                return false;
            };
            meta.get("sha256").and_then(|v| v.as_str()) == Some(actual_sha.as_str())
        })();
        if valid {
            return Some(cpath);
        }
        self.safe_unlink_owned(&cpath);
        self.safe_unlink_owned(&mpath);
        self.corrupt_quarantined += 1;
        None
    }

    pub fn staging_path(&self, chunk_index: usize, ext: &str) -> PathBuf {
        self.cache_dir.join(format!(
            "chunk_{:04}.tmp.{}.{}.{}",
            chunk_index,
            current_pid(),
            unique_nonce(),
            ext
        ))
    }

    pub fn commit(
        &self,
        chunk_index: usize,
        key: &str,
        staged_file: &Path,
        frame_count: usize,
        ext: &str,
    ) -> FrehmResult<PathBuf> {
        let (cpath, mpath) = self.chunk_paths(chunk_index, key, ext);
        for p in [&cpath, &mpath] {
            if let Ok(m) = fs::symlink_metadata(p) {
                if m.file_type().is_symlink() {
                    return Err(FrehmError::new(
                        "FREHM_E_CACHE_UNSAFE_DIR",
                        format!("Refusing to commit over symlink in cache: {}", p.display()),
                    )
                    .with_path(p.to_string_lossy()));
                }
            }
        }
        let size_bytes = fs::metadata(staged_file)
            .map_err(|e| {
                FrehmError::new(
                    "FREHM_E_ENCODE_FAILED",
                    format!("Missing staged chunk: {}", e),
                )
            })?
            .len();
        let sha = sha256_file_streaming(staged_file)?;
        let meta = JsonValue::Object(vec![
            ("schema".into(), JsonValue::Str(CACHE_SCHEMA_VERSION.into())),
            ("chunk_index".into(), JsonValue::Int(chunk_index as i64)),
            ("key".into(), JsonValue::Str(key.into())),
            ("frame_count".into(), JsonValue::Int(frame_count as i64)),
            ("size_bytes".into(), JsonValue::Int(size_bytes as i64)),
            ("sha256".into(), JsonValue::Str(sha)),
        ]);
        let tmp_meta = self.cache_dir.join(format!(
            "meta_{:04}.tmp.{}.{}.json",
            chunk_index,
            current_pid(),
            unique_nonce()
        ));
        let res = (|| -> std::io::Result<()> {
            fs::rename(staged_file, &cpath)?;
            let mut f = File::create(&tmp_meta)?;
            f.write_all(format!("{}\n", meta.to_string_pretty()).as_bytes())?;
            f.sync_all()?;
            fs::rename(&tmp_meta, &mpath)?;
            Ok(())
        })();
        if let Err(e) = res {
            let _ = fs::remove_file(staged_file);
            let _ = fs::remove_file(&tmp_meta);
            return Err(FrehmError::new(
                "FREHM_E_INTERNAL",
                format!("Failed committing cache chunk: {}", e),
            ));
        }
        Ok(cpath)
    }

    pub fn status(&self) -> FrehmResult<JsonValue> {
        if !has_valid_marker(&self.cache_dir) {
            return Err(FrehmError::new(
                "FREHM_E_CACHE_UNSAFE_DIR",
                format!(
                    "Missing valid Frehm cache marker: {}",
                    self.cache_dir.display()
                ),
            ));
        }
        let mut valid = 0i64;
        let mut corrupt = 0i64;
        let mut total_bytes = 0i64;
        let mut entries: Vec<PathBuf> = fs::read_dir(&self.cache_dir)
            .map(|rd| rd.flatten().map(|e| e.path()).collect())
            .unwrap_or_default();
        entries.sort();
        for mp in entries {
            let Ok(mm) = fs::symlink_metadata(&mp) else {
                continue;
            };
            if mm.file_type().is_symlink() || !mm.is_file() {
                continue;
            }
            let Some(name) = mp.file_name().and_then(|n| n.to_str()) else {
                continue;
            };
            if !name.ends_with(".meta.json") || !is_owned_cache_filename(name) {
                continue;
            }
            let stem = &name[..name.len() - ".meta.json".len()];
            let cp_mkv = self.cache_dir.join(format!("{}.mkv", stem));
            let cp = if cp_mkv.is_file() {
                cp_mkv
            } else {
                self.cache_dir.join(format!("{}.mp4", stem))
            };
            let ok = (|| -> Option<u64> {
                let txt = fs::read_to_string(&mp).ok()?;
                let meta = parse_json(&txt).ok()?;
                let cm = fs::symlink_metadata(&cp).ok()?;
                if cm.file_type().is_symlink() || !cm.is_file() {
                    return None;
                }
                let sz = cm.len();
                if meta.get("size_bytes").and_then(|v| v.as_i64()) != Some(sz as i64) {
                    return None;
                }
                let sha = sha256_file_streaming(&cp).ok()?;
                if meta.get("sha256").and_then(|v| v.as_str()) != Some(sha.as_str()) {
                    return None;
                }
                Some(sz)
            })();
            if let Some(sz) = ok {
                valid += 1;
                total_bytes += sz as i64;
            } else {
                corrupt += 1;
            }
        }
        Ok(JsonValue::Object(vec![
            (
                "cache_dir".into(),
                JsonValue::Str(self.cache_dir.to_string_lossy().into_owned()),
            ),
            ("valid_chunks".into(), JsonValue::Int(valid)),
            ("corrupt_chunks".into(), JsonValue::Int(corrupt)),
            ("total_bytes".into(), JsonValue::Int(total_bytes)),
        ]))
    }

    pub fn clear(&self) -> FrehmResult<JsonValue> {
        if !has_valid_marker(&self.cache_dir) {
            return Err(FrehmError::new(
                "FREHM_E_CACHE_UNSAFE_DIR",
                format!(
                    "Refusing to clear directory without valid Frehm cache marker: {}",
                    self.cache_dir.display()
                ),
            )
            .with_path(self.cache_dir.to_string_lossy()));
        }
        let mut removed = 0i64;
        let mut skipped = 0i64;
        let mut entries: Vec<PathBuf> = fs::read_dir(&self.cache_dir)
            .map(|rd| rd.flatten().map(|e| e.path()).collect())
            .unwrap_or_default();
        entries.sort();
        for p in entries {
            let name = p.file_name().and_then(|n| n.to_str()).unwrap_or("");
            if name == CACHE_MARKER_NAME {
                continue;
            }
            if self.safe_unlink_owned(&p) {
                removed += 1;
            } else {
                skipped += 1;
            }
        }
        Ok(JsonValue::Object(vec![
            (
                "cache_dir".into(),
                JsonValue::Str(self.cache_dir.to_string_lossy().into_owned()),
            ),
            ("removed_files".into(), JsonValue::Int(removed)),
            ("skipped_non_owned".into(), JsonValue::Int(skipped)),
        ]))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_cache_safety_protects_unrelated_files_and_rejects_unmarked_dir() {
        let base = std::env::temp_dir().join(format!("frehm_cache_safe_{}", unique_nonce()));
        fs::create_dir_all(&base).unwrap();
        let unrelated = base.join("chunk_notes.txt");
        fs::write(&unrelated, b"do not delete me").unwrap();

        // Unmarked non-empty directory must fail with FREHM_E_CACHE_UNSAFE_DIR
        let err = ChunkCache::open(&base, false).err().unwrap();
        assert_eq!(err.code, "FREHM_E_CACHE_UNSAFE_DIR");
        assert!(unrelated.is_file());

        // Valid empty dir -> create -> drop unrelated file -> clear skips unrelated file!
        let cdir = base.join("real_cache");
        let cache = ChunkCache::open(&cdir, true).unwrap();
        let note2 = cdir.join("chunk_notes.txt");
        fs::write(&note2, b"keep me").unwrap();
        let clr = cache.clear().unwrap();
        assert!(note2.is_file());
        assert_eq!(
            clr.get("skipped_non_owned").and_then(|v| v.as_i64()),
            Some(1)
        );

        let _ = fs::remove_dir_all(&base);
    }
}

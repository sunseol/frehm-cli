//! AI-agent efficiency API: selective state query, delta/concise edit responses, and local token counter.

use std::collections::{BTreeMap, BTreeSet};

use crate::json::JsonValue;
use crate::model::Project;
use crate::sha256::sha256_hex;

pub fn project_state_hash(proj: &Project) -> String {
    let payload = JsonValue::Object(vec![
        (
            "assets".into(),
            proj.data
                .get("assets")
                .cloned()
                .unwrap_or_else(JsonValue::object),
        ),
        (
            "canvas".into(),
            proj.data
                .get("canvas")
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
    ]);
    let canon = payload.to_string_canonical_sorted();
    sha256_hex(canon.as_bytes())[..16].to_string()
}

pub fn query_project_state(
    project: &Project,
    sections: Option<&[String]>,
    track_kind: Option<&str>,
    clip_ids: Option<&[String]>,
    frame_range: Option<(i64, i64)>,
    fields: Option<&[String]>,
    summary_only: bool,
) -> JsonValue {
    let mut out = JsonValue::Object(vec![
        ("ok".into(), JsonValue::Bool(true)),
        (
            "project_id".into(),
            JsonValue::Str(project.project_id().into()),
        ),
        ("rev".into(), JsonValue::Int(project.revision())),
        (
            "state_hash".into(),
            JsonValue::Str(project_state_hash(project)),
        ),
        (
            "duration_frames".into(),
            JsonValue::Int(project.timeline_duration_frames()),
        ),
    ]);

    let canvas = project.data.get("canvas").unwrap();
    let assets_obj = project.data.get("assets").and_then(|v| v.as_object());
    let tracks_arr = project.data.get("tracks").and_then(|v| v.as_array());

    if summary_only {
        let w = canvas.get("width").and_then(|v| v.as_i64()).unwrap_or(0);
        let h = canvas.get("height").and_then(|v| v.as_i64()).unwrap_or(0);
        let fn_v = canvas.get("fps_num").and_then(|v| v.as_i64()).unwrap_or(30);
        let fd_v = canvas.get("fps_den").and_then(|v| v.as_i64()).unwrap_or(1);
        out.insert(
            "canvas",
            JsonValue::Object(vec![
                ("w".into(), JsonValue::Int(w)),
                ("h".into(), JsonValue::Int(h)),
                ("fps".into(), JsonValue::Str(format!("{}/{}", fn_v, fd_v))),
            ]),
        );
        let n_assets = assets_obj.map(|a| a.len()).unwrap_or(0) as i64;
        let n_tracks = tracks_arr.map(|t| t.len()).unwrap_or(0) as i64;
        let n_clips: i64 = tracks_arr
            .map(|ts| {
                ts.iter()
                    .map(|t| {
                        t.get("clips")
                            .and_then(|c| c.as_array())
                            .map(|a| a.len() as i64)
                            .unwrap_or(0)
                    })
                    .sum()
            })
            .unwrap_or(0);
        out.insert(
            "counts",
            JsonValue::Object(vec![
                ("assets".into(), JsonValue::Int(n_assets)),
                ("tracks".into(), JsonValue::Int(n_tracks)),
                ("clips".into(), JsonValue::Int(n_clips)),
            ]),
        );
        return out;
    }

    let sec_set: BTreeSet<&str> = match sections {
        Some(s) if !s.is_empty() => s.iter().map(|x| x.as_str()).collect(),
        _ => {
            let mut st = BTreeSet::new();
            st.insert("clips");
            st
        }
    };
    let cid_set: Option<BTreeSet<&str>> = clip_ids.map(|c| c.iter().map(|x| x.as_str()).collect());

    if sec_set.contains("canvas") {
        out.insert("canvas", canvas.clone());
    }
    if sec_set.contains("assets") {
        let mut amap = Vec::new();
        if let Some(assets) = assets_obj {
            for (aid, a) in assets {
                amap.push((
                    aid.clone(),
                    JsonValue::Object(vec![
                        (
                            "kind".into(),
                            a.get("kind").cloned().unwrap_or(JsonValue::Null),
                        ),
                        (
                            "path".into(),
                            a.get("path").cloned().unwrap_or(JsonValue::Null),
                        ),
                    ]),
                ));
            }
        }
        out.insert("assets", JsonValue::Object(amap));
    }
    if sec_set.contains("tracks") {
        let mut tlist = Vec::new();
        if let Some(tracks) = tracks_arr {
            for t in tracks {
                let tk = t.get("kind").and_then(|v| v.as_str()).unwrap_or("");
                if let Some(want) = track_kind {
                    if tk != want {
                        continue;
                    }
                }
                let n_c = t
                    .get("clips")
                    .and_then(|c| c.as_array())
                    .map(|a| a.len() as i64)
                    .unwrap_or(0);
                tlist.push(JsonValue::Object(vec![
                    ("id".into(), t.get("id").cloned().unwrap_or(JsonValue::Null)),
                    ("kind".into(), JsonValue::Str(tk.into())),
                    (
                        "z".into(),
                        JsonValue::Int(t.get("z_index").and_then(|v| v.as_i64()).unwrap_or(0)),
                    ),
                    (
                        "muted".into(),
                        JsonValue::Bool(t.get("muted").and_then(|v| v.as_bool()).unwrap_or(false)),
                    ),
                    ("n_clips".into(), JsonValue::Int(n_c)),
                ]));
            }
        }
        out.insert("tracks", JsonValue::Array(tlist));
    }
    if sec_set.contains("clips") {
        let mut matched = Vec::new();
        if let Some(tracks) = tracks_arr {
            for t in tracks {
                let tid = t.get("id").and_then(|v| v.as_str()).unwrap_or("");
                let tk = t.get("kind").and_then(|v| v.as_str()).unwrap_or("");
                if let Some(want) = track_kind {
                    if tk != want {
                        continue;
                    }
                }
                if let Some(clips) = t.get("clips").and_then(|c| c.as_array()) {
                    for c in clips {
                        let cid = c.get("id").and_then(|v| v.as_str()).unwrap_or("");
                        if let Some(ref cset) = cid_set {
                            if !cset.contains(cid) {
                                continue;
                            }
                        }
                        let cs = c
                            .get("timeline_start")
                            .and_then(|v| v.as_i64())
                            .unwrap_or(0);
                        let cd = c.get("duration").and_then(|v| v.as_i64()).unwrap_or(0);
                        let ce = cs + cd;
                        if let Some((rs, re)) = frame_range {
                            if ce <= rs || cs >= re {
                                continue;
                            }
                        }
                        let mut row = JsonValue::Object(vec![
                            ("track_id".into(), JsonValue::Str(tid.into())),
                            ("track_kind".into(), JsonValue::Str(tk.into())),
                        ]);
                        if let Some(flist) = fields {
                            for f in flist {
                                if let Some(val) = c.get(f) {
                                    row.insert(f.clone(), val.clone());
                                }
                            }
                            if !row.contains_key("id") {
                                row.insert("id", JsonValue::Str(cid.into()));
                            }
                        } else if let Some(pairs) = c.as_object() {
                            for (k, v) in pairs {
                                row.insert(k.clone(), v.clone());
                            }
                        }
                        matched.push(row);
                    }
                }
            }
        }
        out.insert("clips", JsonValue::Array(matched));
    }
    out
}

fn index_clips(data: &JsonValue) -> BTreeMap<String, (String, JsonValue)> {
    let mut map = BTreeMap::new();
    if let Some(tracks) = data.get("tracks").and_then(|v| v.as_array()) {
        for t in tracks {
            let tid = t
                .get("id")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string();
            if let Some(clips) = t.get("clips").and_then(|v| v.as_array()) {
                for c in clips {
                    if let Some(cid) = c.get("id").and_then(|v| v.as_str()) {
                        map.insert(cid.to_string(), (tid.clone(), c.clone()));
                    }
                }
            }
        }
    }
    map
}

fn merge_ranges(mut ranges: Vec<(i64, i64)>) -> Vec<JsonValue> {
    ranges.retain(|(s, e)| e > s);
    for (s, e) in &mut ranges {
        *s = (*s).max(0);
        *e = (*e).max(0);
    }
    ranges.sort_unstable();
    let mut merged: Vec<(i64, i64)> = Vec::new();
    for (s, e) in ranges {
        if let Some(last) = merged.last_mut() {
            if s <= last.1 {
                if e > last.1 {
                    last.1 = e;
                }
                continue;
            }
        }
        merged.push((s, e));
    }
    merged
        .into_iter()
        .map(|(s, e)| JsonValue::Array(vec![JsonValue::Int(s), JsonValue::Int(e)]))
        .collect()
}

pub fn compute_edit_delta(
    before_data: &JsonValue,
    after_project: &Project,
    commands_applied: usize,
    response_mode: &str,
) -> JsonValue {
    let before_clips = index_clips(before_data);
    let after_clips = index_clips(&after_project.data);
    let mut changed_clips = Vec::new();
    let mut dirty_ranges = Vec::new();

    if before_data.get("canvas") != after_project.data.get("canvas") {
        dirty_ranges.push((0, after_project.timeline_duration_frames().max(1)));
    }

    let mut all_ids: BTreeSet<String> = BTreeSet::new();
    all_ids.extend(before_clips.keys().cloned());
    all_ids.extend(after_clips.keys().cloned());

    for cid in all_ids {
        match (before_clips.get(&cid), after_clips.get(&cid)) {
            (None, Some((_, ac))) => {
                let cs = ac
                    .get("timeline_start")
                    .and_then(|v| v.as_i64())
                    .unwrap_or(0);
                let cd = ac.get("duration").and_then(|v| v.as_i64()).unwrap_or(0);
                dirty_ranges.push((cs, cs + cd));
                changed_clips.push(JsonValue::Object(vec![
                    ("id".into(), JsonValue::Str(cid)),
                    ("change".into(), JsonValue::Str("added".into())),
                    (
                        "range".into(),
                        JsonValue::Array(vec![JsonValue::Int(cs), JsonValue::Int(cs + cd)]),
                    ),
                ]));
            }
            (Some((_, bc)), None) => {
                let cs = bc
                    .get("timeline_start")
                    .and_then(|v| v.as_i64())
                    .unwrap_or(0);
                let cd = bc.get("duration").and_then(|v| v.as_i64()).unwrap_or(0);
                dirty_ranges.push((cs, cs + cd));
                changed_clips.push(JsonValue::Object(vec![
                    ("id".into(), JsonValue::Str(cid)),
                    ("change".into(), JsonValue::Str("removed".into())),
                    (
                        "range".into(),
                        JsonValue::Array(vec![JsonValue::Int(cs), JsonValue::Int(cs + cd)]),
                    ),
                ]));
            }
            (Some((_, bc)), Some((_, ac))) if bc != ac => {
                let bs = bc
                    .get("timeline_start")
                    .and_then(|v| v.as_i64())
                    .unwrap_or(0);
                let bd = bc.get("duration").and_then(|v| v.as_i64()).unwrap_or(0);
                let as_ = ac
                    .get("timeline_start")
                    .and_then(|v| v.as_i64())
                    .unwrap_or(0);
                let ad = ac.get("duration").and_then(|v| v.as_i64()).unwrap_or(0);
                dirty_ranges.push((bs, bs + bd));
                dirty_ranges.push((as_, as_ + ad));
                let mut keys: BTreeSet<&str> = BTreeSet::new();
                if let Some(bo) = bc.as_object() {
                    for (k, _) in bo {
                        keys.insert(k.as_str());
                    }
                }
                if let Some(ao) = ac.as_object() {
                    for (k, _) in ao {
                        keys.insert(k.as_str());
                    }
                }
                let diff_fields: Vec<JsonValue> = keys
                    .into_iter()
                    .filter(|k| bc.get(k) != ac.get(k))
                    .map(|k| JsonValue::Str(k.to_string()))
                    .collect();
                changed_clips.push(JsonValue::Object(vec![
                    ("id".into(), JsonValue::Str(cid)),
                    ("change".into(), JsonValue::Str("modified".into())),
                    ("fields".into(), JsonValue::Array(diff_fields)),
                ]));
            }
            _ => {}
        }
    }

    let merged_dirty = merge_ranges(dirty_ranges);
    if response_mode == "concise" {
        return JsonValue::Object(vec![
            ("ok".into(), JsonValue::Bool(true)),
            ("rev".into(), JsonValue::Int(after_project.revision())),
            ("n".into(), JsonValue::Int(commands_applied as i64)),
            ("dirty".into(), JsonValue::Array(merged_dirty)),
            (
                "hash".into(),
                JsonValue::Str(project_state_hash(after_project)),
            ),
        ]);
    }
    JsonValue::Object(vec![
        ("ok".into(), JsonValue::Bool(true)),
        ("revision".into(), JsonValue::Int(after_project.revision())),
        (
            "commands_applied".into(),
            JsonValue::Int(commands_applied as i64),
        ),
        (
            "state_hash".into(),
            JsonValue::Str(project_state_hash(after_project)),
        ),
        ("changed_clips".into(), JsonValue::Array(changed_clips)),
        ("dirty_frame_ranges".into(), JsonValue::Array(merged_dirty)),
    ])
}

pub fn format_concise_render_result(res: &JsonValue) -> JsonValue {
    let sha16: String = res
        .get("sha256")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .chars()
        .take(16)
        .collect();
    JsonValue::Object(vec![
        (
            "ok".into(),
            JsonValue::Bool(res.get("ok").and_then(|v| v.as_bool()).unwrap_or(false)),
        ),
        (
            "out".into(),
            res.get("output_path").cloned().unwrap_or(JsonValue::Null),
        ),
        (
            "frames".into(),
            res.get("total_frames").cloned().unwrap_or(JsonValue::Null),
        ),
        (
            "reused".into(),
            res.get("chunks_reused").cloned().unwrap_or(JsonValue::Null),
        ),
        (
            "rendered".into(),
            res.get("chunks_rendered")
                .cloned()
                .unwrap_or(JsonValue::Null),
        ),
        (
            "wall_s".into(),
            res.get("wall_s").cloned().unwrap_or(JsonValue::Null),
        ),
        (
            "rss_mb".into(),
            res.get("peak_rss_mb").cloned().unwrap_or(JsonValue::Null),
        ),
        (
            "backend".into(),
            res.get("backend_used").cloned().unwrap_or(JsonValue::Null),
        ),
        ("sha256_16".into(), JsonValue::Str(sha16)),
    ])
}

//! Pure-Rust Matroska (EBML) VFR packet timestamp & BlockDuration muxer.
//! Zero external crates, zero FFmpeg filters.
//! Extracts Tracks header and raw encoded intra-frame payloads from a single-video-track MKV
//! and remuxes them with exact 1ms TimestampScale PTS and BlockDuration elements.

use std::fs::{self, File};
use std::io::Write;
use std::path::{Path, PathBuf};

use crate::error::{FrehmError, FrehmResult};
use crate::path_safety::{check_safe_output_path, current_pid, unique_nonce};

const ID_EBML: u32 = 0x1A45DFA3;
const ID_SEGMENT: u32 = 0x18538067;
const ID_INFO: u32 = 0x1549A966;
const ID_TRACKS: u32 = 0x1654AE6B;
const ID_TRACK_ENTRY: u32 = 0xAE;
const ID_DEFAULT_DURATION: u32 = 0x23E383;
const ID_CLUSTER: u32 = 0x1F43B675;
const ID_TIMESTAMP: u32 = 0xE7;
const ID_BLOCK_GROUP: u32 = 0xA0;
const ID_BLOCK: u32 = 0xA1;
const ID_BLOCK_DURATION: u32 = 0x9B;
const ID_SIMPLE_BLOCK: u32 = 0xA3;

const ID_EBML_VERSION: u32 = 0x4286;
const ID_EBML_READ_VERSION: u32 = 0x42F7;
const ID_EBML_MAX_ID_LEN: u32 = 0x42F2;
const ID_EBML_MAX_SIZE_LEN: u32 = 0x42F3;
const ID_DOC_TYPE: u32 = 0x4282;
const ID_DOC_TYPE_VERSION: u32 = 0x4287;
const ID_DOC_TYPE_READ_VERSION: u32 = 0x4285;
const ID_TIMESTAMP_SCALE: u32 = 0x2AD7B1;
const ID_DURATION: u32 = 0x4489;
const ID_MUXING_APP: u32 = 0x4D80;
const ID_WRITING_APP: u32 = 0x5741;

fn read_vint(buf: &[u8], pos: usize, keep_marker: bool) -> FrehmResult<(u64, usize, bool)> {
    if pos >= buf.len() {
        return Err(FrehmError::new(
            "FREHM_E_DECODE_FAILED",
            "Unexpected EOF reading EBML VINT",
        ));
    }
    let first = buf[pos];
    if first == 0 {
        return Err(FrehmError::new(
            "FREHM_E_DECODE_FAILED",
            format!("Invalid EBML VINT leading byte 0x00 at offset {}", pos),
        ));
    }
    let mut length = 1usize;
    let mut mask = 0x80u8;
    while (first & mask) == 0 {
        mask >>= 1;
        length += 1;
        if length > 8 {
            return Err(FrehmError::new(
                "FREHM_E_DECODE_FAILED",
                "EBML VINT exceeds 8 bytes",
            ));
        }
    }
    if pos + length > buf.len() {
        return Err(FrehmError::new(
            "FREHM_E_DECODE_FAILED",
            "Truncated EBML VINT",
        ));
    }
    let raw_first = if keep_marker {
        first
    } else {
        first & (mask - 1)
    };
    let mut val = raw_first as u64;
    let mut all_ones = (first & (mask - 1)) == (mask - 1);
    for i in 1..length {
        let b = buf[pos + i];
        val = (val << 8) | (b as u64);
        if b != 0xFF {
            all_ones = false;
        }
    }
    Ok((val, pos + length, !keep_marker && all_ones))
}

fn encode_id(eid: u32, out: &mut Vec<u8>) {
    if eid <= 0xFF {
        out.push(eid as u8);
    } else if eid <= 0xFFFF {
        out.extend_from_slice(&(eid as u16).to_be_bytes());
    } else if eid <= 0xFFFFFF {
        let b = eid.to_be_bytes();
        out.extend_from_slice(&b[1..4]);
    } else {
        out.extend_from_slice(&eid.to_be_bytes());
    }
}

fn encode_vint_size(size: u64, out: &mut Vec<u8>) {
    if size < 0x7F {
        out.push((0x80 | size) as u8);
    } else if size < 0x3FFF {
        out.extend_from_slice(&((0x4000 | size) as u16).to_be_bytes());
    } else if size < 0x1FFFFF {
        let b = ((0x200000 | size) as u32).to_be_bytes();
        out.extend_from_slice(&b[1..4]);
    } else if size < 0x0FFFFFFF {
        out.extend_from_slice(&((0x10000000 | size) as u32).to_be_bytes());
    } else {
        out.extend_from_slice(&(0x0100000000000000u64 | size).to_be_bytes());
    }
}

fn encode_uint(val: u64) -> Vec<u8> {
    if val == 0 {
        return vec![0u8];
    }
    let bytes = val.to_be_bytes();
    let first_nz = bytes.iter().position(|&b| b != 0).unwrap_or(7);
    bytes[first_nz..].to_vec()
}

fn push_elem(out: &mut Vec<u8>, eid: u32, payload: &[u8]) {
    encode_id(eid, out);
    encode_vint_size(payload.len() as u64, out);
    out.extend_from_slice(payload);
}

fn elem(eid: u32, payload: &[u8]) -> Vec<u8> {
    let mut out = Vec::with_capacity(payload.len() + 12);
    push_elem(&mut out, eid, payload);
    out
}

fn iter_children(buf: &[u8], start: usize, end: usize) -> FrehmResult<Vec<(u32, usize, usize)>> {
    let mut out = Vec::new();
    let mut pos = start;
    while pos < end {
        let (eid, p1, _) = read_vint(buf, pos, true)?;
        let (size, p2, is_unknown) = read_vint(buf, p1, false)?;
        let pend = if is_unknown {
            end
        } else {
            p2.saturating_add(size as usize).min(end)
        };
        out.push((eid as u32, p2, pend));
        pos = pend;
    }
    Ok(out)
}

fn strip_default_duration_from_tracks(tracks_payload: &[u8]) -> FrehmResult<Vec<u8>> {
    let mut rebuilt = Vec::with_capacity(tracks_payload.len());
    for (eid, p0, p1) in iter_children(tracks_payload, 0, tracks_payload.len())? {
        if eid != ID_TRACK_ENTRY {
            push_elem(&mut rebuilt, eid, &tracks_payload[p0..p1]);
            continue;
        }
        let mut te_buf = Vec::with_capacity(p1 - p0);
        for (te_id, tp0, tp1) in iter_children(tracks_payload, p0, p1)? {
            if te_id == ID_DEFAULT_DURATION {
                continue;
            }
            push_elem(&mut te_buf, te_id, &tracks_payload[tp0..tp1]);
        }
        push_elem(&mut rebuilt, ID_TRACK_ENTRY, &te_buf);
    }
    Ok(rebuilt)
}

fn extract_block_frame_payload(block_bytes: &[u8]) -> FrehmResult<(u64, Vec<u8>)> {
    let (track_num, pos, _) = read_vint(block_bytes, 0, false)?;
    if pos + 3 > block_bytes.len() {
        return Err(FrehmError::new(
            "FREHM_E_DECODE_FAILED",
            "Truncated Matroska Block header",
        ));
    }
    Ok((track_num, block_bytes[pos + 3..].to_vec()))
}

pub fn extract_mkv_tracks_and_frames(mkv_path: &Path) -> FrehmResult<(Vec<u8>, Vec<Vec<u8>>)> {
    let raw = fs::read(mkv_path).map_err(|e| {
        FrehmError::new(
            "FREHM_E_DECODE_FAILED",
            format!("Failed reading MKV {}: {}", mkv_path.display(), e),
        )
    })?;
    let mut tracks_payload: Option<Vec<u8>> = None;
    let mut frames: Vec<Vec<u8>> = Vec::new();

    for (top_id, s0, s1) in iter_children(&raw, 0, raw.len())? {
        if top_id != ID_SEGMENT {
            continue;
        }
        for (seg_id, c0, c1) in iter_children(&raw, s0, s1)? {
            if seg_id == ID_TRACKS {
                tracks_payload = Some(strip_default_duration_from_tracks(&raw[c0..c1])?);
            } else if seg_id == ID_CLUSTER {
                for (cl_id, b0, b1) in iter_children(&raw, c0, c1)? {
                    if cl_id == ID_SIMPLE_BLOCK {
                        let (tnum, payload) = extract_block_frame_payload(&raw[b0..b1])?;
                        if tnum == 1 {
                            frames.push(payload);
                        }
                    } else if cl_id == ID_BLOCK_GROUP {
                        for (bg_id, g0, g1) in iter_children(&raw, b0, b1)? {
                            if bg_id == ID_BLOCK {
                                let (tnum, payload) = extract_block_frame_payload(&raw[g0..g1])?;
                                if tnum == 1 {
                                    frames.push(payload);
                                }
                            }
                        }
                    }
                }
            }
        }
    }

    let tracks = tracks_payload.ok_or_else(|| {
        FrehmError::new(
            "FREHM_E_DECODE_FAILED",
            format!(
                "Matroska file missing Tracks element: {}",
                mkv_path.display()
            ),
        )
    })?;
    Ok((tracks, frames))
}

pub fn mux_vfr_mkv_from_encoded(
    encoded_mkv_path: &Path,
    output_mkv_path: &Path,
    pts_ticks_ms: &[i64],
    dur_ticks_ms: &[i64],
    timestamp_scale_ns: u64,
) -> FrehmResult<PathBuf> {
    let dst = check_safe_output_path(output_mkv_path)?;
    let (tracks_payload, frames) = extract_mkv_tracks_and_frames(encoded_mkv_path)?;
    if frames.len() != pts_ticks_ms.len() || frames.len() != dur_ticks_ms.len() {
        return Err(FrehmError::new(
            "FREHM_E_ENCODE_FAILED",
            format!(
                "VFR frame count mismatch: encoded={}, pts={}, dur={}",
                frames.len(),
                pts_ticks_ms.len(),
                dur_ticks_ms.len()
            ),
        ));
    }
    if frames.is_empty() {
        return Err(FrehmError::new(
            "FREHM_E_INVALID_RANGE",
            "Cannot mux empty VFR frame list",
        ));
    }

    let total_end_ticks = pts_ticks_ms[frames.len() - 1] + dur_ticks_ms[frames.len() - 1];

    let mut ebml_body = Vec::new();
    push_elem(&mut ebml_body, ID_EBML_VERSION, &encode_uint(1));
    push_elem(&mut ebml_body, ID_EBML_READ_VERSION, &encode_uint(1));
    push_elem(&mut ebml_body, ID_EBML_MAX_ID_LEN, &encode_uint(4));
    push_elem(&mut ebml_body, ID_EBML_MAX_SIZE_LEN, &encode_uint(8));
    push_elem(&mut ebml_body, ID_DOC_TYPE, b"matroska");
    push_elem(&mut ebml_body, ID_DOC_TYPE_VERSION, &encode_uint(4));
    push_elem(&mut ebml_body, ID_DOC_TYPE_READ_VERSION, &encode_uint(2));
    let ebml_header = elem(ID_EBML, &ebml_body);

    let mut info_body = Vec::new();
    push_elem(
        &mut info_body,
        ID_TIMESTAMP_SCALE,
        &encode_uint(timestamp_scale_ns),
    );
    push_elem(
        &mut info_body,
        ID_DURATION,
        &(total_end_ticks as f64).to_be_bytes(),
    );
    push_elem(&mut info_body, ID_MUXING_APP, b"frehm-mkv-vfr");
    push_elem(&mut info_body, ID_WRITING_APP, b"frehm");

    let mut seg_body = Vec::new();
    push_elem(&mut seg_body, ID_INFO, &info_body);
    push_elem(&mut seg_body, ID_TRACKS, &tracks_payload);

    for ((payload, &pts_t), &dur_t) in frames
        .iter()
        .zip(pts_ticks_ms.iter())
        .zip(dur_ticks_ms.iter())
    {
        if pts_t < 0 || dur_t <= 0 {
            return Err(FrehmError::new(
                "FREHM_E_INVALID_RANGE",
                format!(
                    "Invalid VFR timestamp/duration: pts={}, dur={}",
                    pts_t, dur_t
                ),
            ));
        }
        let mut block_data = Vec::with_capacity(4 + payload.len());
        block_data.extend_from_slice(&[0x81, 0x00, 0x00, 0x00]);
        block_data.extend_from_slice(payload);

        let mut bg_body = Vec::new();
        push_elem(&mut bg_body, ID_BLOCK, &block_data);
        push_elem(&mut bg_body, ID_BLOCK_DURATION, &encode_uint(dur_t as u64));

        let mut cl_body = Vec::new();
        push_elem(&mut cl_body, ID_TIMESTAMP, &encode_uint(pts_t as u64));
        push_elem(&mut cl_body, ID_BLOCK_GROUP, &bg_body);

        push_elem(&mut seg_body, ID_CLUSTER, &cl_body);
    }

    let segment_elem = elem(ID_SEGMENT, &seg_body);
    if let Some(parent) = dst.parent() {
        if !parent.as_os_str().is_empty() {
            fs::create_dir_all(parent)
                .map_err(|e| FrehmError::new("FREHM_E_INTERNAL", format!("mkdir failed: {}", e)))?;
        }
    }
    let name = dst
        .file_name()
        .and_then(|n| n.to_str())
        .unwrap_or("out.mkv");
    let tmp = dst.parent().unwrap_or_else(|| Path::new(".")).join(format!(
        ".{}.tmp.{}.{}",
        name,
        current_pid(),
        unique_nonce()
    ));
    let res = (|| -> std::io::Result<()> {
        let mut f = File::create(&tmp)?;
        f.write_all(&ebml_header)?;
        f.write_all(&segment_elem)?;
        f.sync_all()?;
        fs::rename(&tmp, &dst)?;
        Ok(())
    })();
    if let Err(e) = res {
        let _ = fs::remove_file(&tmp);
        return Err(FrehmError::new(
            "FREHM_E_ENCODE_FAILED",
            format!("VFR MKV write failed: {}", e),
        ));
    }
    Ok(dst)
}

//! Pure-Rust compositor: anchors, rational keyframes, split-invariant fade envelopes,
//! crossfade, and in-place Porter-Duff Source-Over RGBA/RGB blending onto RGB24 canvas.

use crate::error::{FrehmError, FrehmResult};
use crate::json::JsonValue;
use crate::timebase::Rat;

/// Resolve top-left (x0, y0) canvas coordinates from anchor point.
pub fn resolve_anchor(
    anchor: &str,
    x: i32,
    y: i32,
    width: i32,
    height: i32,
) -> FrehmResult<(i32, i32)> {
    match anchor {
        "top_left" => Ok((x, y)),
        "top_right" => Ok((x - width, y)),
        "bottom_left" => Ok((x, y - height)),
        "bottom_right" => Ok((x - width, y - height)),
        "center" => Ok((x - width / 2, y - height / 2)),
        other => Err(FrehmError::new(
            "FREHM_E_SCHEMA_INVALID",
            format!("Unknown anchor: {:?}", other),
        )),
    }
}

/// Exact rational piecewise-linear keyframe interpolation for [x, y, opacity, scale].
pub fn evaluate_keyframes(clip: &JsonValue, local_frame: i64, defaults: [f64; 4]) -> [f64; 4] {
    let mut out = defaults;
    let kfs = match clip.get("keyframes").and_then(|v| v.as_array()) {
        Some(a) if !a.is_empty() => a,
        _ => return out,
    };
    let mut ordered: Vec<(i64, &JsonValue)> = kfs
        .iter()
        .filter_map(|k| {
            k.get("time_offset_frames")
                .and_then(|v| v.as_i64())
                .map(|t| (t, k))
        })
        .collect();
    ordered.sort_by_key(|(t, _)| *t);
    if ordered.is_empty() {
        return out;
    }

    let props = ["x", "y", "opacity", "scale"];
    for (idx, &prop) in props.iter().enumerate() {
        let mut pts: Vec<(i64, f64)> = Vec::new();
        for &(t, kf) in &ordered {
            if let Some(v) = kf.get(prop).and_then(|v| v.as_f64()) {
                pts.push((t, v));
            }
        }
        if pts.is_empty() {
            continue;
        }
        if local_frame <= pts[0].0 {
            out[idx] = pts[0].1;
            continue;
        }
        if local_frame >= pts[pts.len() - 1].0 {
            out[idx] = pts[pts.len() - 1].1;
            continue;
        }
        for w in pts.windows(2) {
            let (t0, v0) = w[0];
            let (t1, v1) = w[1];
            if local_frame >= t0 && local_frame <= t1 {
                if t1 == t0 {
                    out[idx] = v1;
                } else if let (Ok(f0), Ok(f1)) = (
                    Rat::from_f64_limit(v0, 1_000_000),
                    Rat::from_f64_limit(v1, 1_000_000),
                ) {
                    let frac = Rat::new((local_frame - t0) as i128, (t1 - t0) as i128);
                    out[idx] = (f0 + (f1 - f0) * frac).to_f64();
                } else {
                    let alpha = ((local_frame - t0) as f64) / ((t1 - t0) as f64);
                    out[idx] = v0 + (v1 - v0) * alpha;
                }
                break;
            }
        }
    }
    out
}

/// Split-invariant smooth linear fade-in / fade-out multiplier matching Python `compute_fade_opacity`.
pub fn compute_fade_opacity(
    local_frame: i64,
    duration_frames: i64,
    fade_in_frames: i64,
    fade_out_frames: i64,
    fade_in_offset_frames: i64,
    fade_out_tail_frames: i64,
) -> f64 {
    let mut mult = 1.0f64;
    if fade_in_frames > 0 {
        let eff_in = local_frame + fade_in_offset_frames.max(0);
        if eff_in < fade_in_frames {
            mult = mult.min(((eff_in + 1) as f64) / ((fade_in_frames + 1) as f64));
        }
    }
    if fade_out_frames > 0 && duration_frames > 0 {
        let rem = (duration_frames - 1 - local_frame) + fade_out_tail_frames.max(0);
        if rem < fade_out_frames {
            mult = mult.min(((rem + 1) as f64) / ((fade_out_frames + 1) as f64));
        }
    }
    mult.clamp(0.0, 1.0)
}

/// In-place Porter-Duff Source-Over composite of RGB24 (`ov_ch=3`) or RGBA32 (`ov_ch=4`) onto RGB24 canvas.
/// Integer rounding `((src * a + dst * inv + 127) / 255)` gives exact 0-LSB parity with C11 & Metal!
#[allow(clippy::too_many_arguments)]
pub fn blend_onto_rgb24(
    canvas: &mut [u8],
    canvas_w: i32,
    canvas_h: i32,
    overlay: &[u8],
    ov_w: i32,
    ov_h: i32,
    ov_ch: usize,
    x0: i32,
    y0: i32,
    opacity: f64,
) {
    if opacity <= 0.0 || ov_w <= 0 || ov_h <= 0 || (ov_ch != 3 && ov_ch != 4) {
        return;
    }
    let cx0 = x0.max(0);
    let cy0 = y0.max(0);
    let cx1 = (x0 + ov_w).min(canvas_w);
    let cy1 = (y0 + ov_h).min(canvas_h);
    if cx1 <= cx0 || cy1 <= cy0 {
        return;
    }
    let cw = canvas_w as usize;
    let ow = ov_w as usize;
    let ox0 = (cx0 - x0) as usize;
    let oy0 = (cy0 - y0) as usize;
    let span = (cx1 - cx0) as usize;
    let rows = (cy1 - cy0) as usize;
    let op = opacity.clamp(0.0, 1.0);

    if ov_ch == 3 {
        if op >= 0.9999 {
            for r in 0..rows {
                let s_off = ((oy0 + r) * ow + ox0) * 3;
                let d_off = ((cy0 as usize + r) * cw + (cx0 as usize)) * 3;
                canvas[d_off..d_off + span * 3].copy_from_slice(&overlay[s_off..s_off + span * 3]);
            }
            return;
        }
        let a_u16 = (op * 255.0).round() as u16;
        let inv = 255 - a_u16;
        for r in 0..rows {
            let s_base = ((oy0 + r) * ow + ox0) * 3;
            let d_base = ((cy0 as usize + r) * cw + (cx0 as usize)) * 3;
            for i in 0..span * 3 {
                let s = overlay[s_base + i] as u16;
                let d = canvas[d_base + i] as u16;
                canvas[d_base + i] = ((s * a_u16 + d * inv + 127) / 255) as u8;
            }
        }
        return;
    }

    // RGBA32 overlay
    let op_u16 = (op * 255.0).round() as u16;
    let op_is_one = op >= 0.9999;
    for r in 0..rows {
        let s_row = ((oy0 + r) * ow + ox0) * 4;
        let d_row = ((cy0 as usize + r) * cw + (cx0 as usize)) * 3;
        for x in 0..span {
            let so = s_row + x * 4;
            let raw_a = overlay[so + 3] as u16;
            if raw_a == 0 {
                continue;
            }
            let a = if op_is_one {
                raw_a
            } else {
                (raw_a * op_u16 + 127) / 255
            };
            if a == 0 {
                continue;
            }
            let doff = d_row + x * 3;
            if a == 255 {
                canvas[doff] = overlay[so];
                canvas[doff + 1] = overlay[so + 1];
                canvas[doff + 2] = overlay[so + 2];
            } else {
                let inv = 255 - a;
                canvas[doff] =
                    ((overlay[so] as u16 * a + canvas[doff] as u16 * inv + 127) / 255) as u8;
                canvas[doff + 1] =
                    ((overlay[so + 1] as u16 * a + canvas[doff + 1] as u16 * inv + 127) / 255)
                        as u8;
                canvas[doff + 2] =
                    ((overlay[so + 2] as u16 * a + canvas[doff + 2] as u16 * inv + 127) / 255)
                        as u8;
            }
        }
    }
}

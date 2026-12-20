//! Pure-Rust deterministic Hangul + English text renderer:
//! - Embedded `frehm_hangul_sans_v1.json` + external JSON font loading with SHA-256 caching
//! - Unicode Hangul NFC normalization (NFD Jamo composition) & syllable decomposition
//! - Word + character-level wrapping, left/center/right alignment, stroke dilation, backdrop box
//! - Zero external crates, zero FFmpeg dependency, pixel-exact with Python `frehm.core.text`.

use std::collections::{HashMap, HashSet};
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, OnceLock};

use crate::error::{FrehmError, FrehmResult};
use crate::json::{parse_json, JsonValue};
use crate::sha256::Sha256;
use crate::spatial::resize_bilinear;

const EMBEDDED_FONT_JSON: &str = include_str!("../assets/frehm_hangul_sans_v1.json");

const CHOSEONG: [&str; 19] = [
    "ㄱ", "ㄲ", "ㄴ", "ㄷ", "ㄸ", "ㄹ", "ㅁ", "ㅂ", "ㅃ", "ㅅ", "ㅆ", "ㅇ", "ㅈ", "ㅉ", "ㅊ", "ㅋ",
    "ㅌ", "ㅍ", "ㅎ",
];
const JUNGSEONG: [&str; 21] = [
    "ㅏ", "ㅐ", "ㅑ", "ㅒ", "ㅓ", "ㅔ", "ㅕ", "ㅖ", "ㅗ", "ㅘ", "ㅙ", "ㅚ", "ㅛ", "ㅜ", "ㅝ", "ㅞ",
    "ㅟ", "ㅠ", "ㅡ", "ㅢ", "ㅣ",
];
const JONGSEONG: [&str; 28] = [
    "", "ㄱ", "ㄲ", "ㄳ", "ㄴ", "ㄵ", "ㄶ", "ㄷ", "ㄹ", "ㄺ", "ㄻ", "ㄼ", "ㄽ", "ㄾ", "ㄿ", "ㅀ",
    "ㅁ", "ㅂ", "ㅄ", "ㅅ", "ㅆ", "ㅇ", "ㅈ", "ㅊ", "ㅋ", "ㅌ", "ㅍ", "ㅎ",
];

#[derive(Debug, Clone)]
pub struct BinaryGrid {
    pub w: usize,
    pub h: usize,
    pub bits: Vec<u8>, // 0 or 1
}

#[derive(Debug, Clone)]
pub struct FrehmFont {
    pub font_id: String,
    pub family: String,
    pub cell_width: usize,
    pub cell_height: usize,
    pub ascii_width: usize,
    pub sha256: String,
    pub jamo_glyphs: HashMap<String, BinaryGrid>,
    pub ascii_glyphs: HashMap<String, BinaryGrid>,
    pub horizontal_vowels: HashSet<String>,
    pub combined_vowels: HashSet<String>,
}

fn parse_grid(val: &JsonValue) -> BinaryGrid {
    let rows = val.as_array().map(|a| a.as_slice()).unwrap_or(&[]);
    let h = rows.len();
    let w = rows
        .first()
        .and_then(|v| v.as_str())
        .map(|s| s.chars().count())
        .unwrap_or(0);
    let mut bits = vec![0u8; w * h];
    for (y, row_v) in rows.iter().enumerate() {
        if let Some(s) = row_v.as_str() {
            for (x, ch) in s.chars().take(w).enumerate() {
                if !matches!(ch, '.' | '0' | ' ') {
                    bits[y * w + x] = 1;
                }
            }
        }
    }
    BinaryGrid { w, h, bits }
}

fn parse_font_bytes(raw_bytes: &[u8]) -> FrehmResult<FrehmFont> {
    let mut h = Sha256::new();
    h.update(raw_bytes);
    let sha256 = h.finalize_hex();
    let text = std::str::from_utf8(raw_bytes).map_err(|e| {
        FrehmError::new(
            "FREHM_E_SCHEMA_INVALID",
            format!("Invalid UTF-8 font JSON: {}", e),
        )
    })?;
    let raw = parse_json(text).map_err(|e| {
        FrehmError::new(
            "FREHM_E_SCHEMA_INVALID",
            format!("Malformed font JSON: {}", e),
        )
    })?;
    let fmt = raw.get("format").and_then(|v| v.as_str()).unwrap_or("");
    if fmt != "frehm-sans-bitmap-v1" && fmt != "veb-hangul-bitmap-v1" {
        return Err(FrehmError::new(
            "FREHM_E_SCHEMA_INVALID",
            format!("Unsupported font format: {:?}", fmt),
        ));
    }
    let font_id = raw
        .get("font_id")
        .and_then(|v| v.as_str())
        .unwrap_or("frehm")
        .to_string();
    let family = raw
        .get("family")
        .and_then(|v| v.as_str())
        .unwrap_or("Frehm")
        .to_string();
    let cell_width = raw
        .get("cell_width")
        .and_then(|v| v.as_i64())
        .unwrap_or(16)
        .max(4) as usize;
    let cell_height = raw
        .get("cell_height")
        .and_then(|v| v.as_i64())
        .unwrap_or(16)
        .max(4) as usize;
    let ascii_width = raw
        .get("ascii_width")
        .and_then(|v| v.as_i64())
        .unwrap_or(cell_width as i64)
        .max(4) as usize;

    let mut jamo_glyphs = HashMap::new();
    if let Some(obj) = raw.get("jamo_glyphs").and_then(|v| v.as_object()) {
        for (k, v) in obj {
            jamo_glyphs.insert(k.clone(), parse_grid(v));
        }
    }
    let mut ascii_glyphs = HashMap::new();
    if let Some(obj) = raw.get("ascii_glyphs").and_then(|v| v.as_object()) {
        for (k, v) in obj {
            ascii_glyphs.insert(k.clone(), parse_grid(v));
        }
    }
    let horizontal_vowels: HashSet<String> = raw
        .get("horizontal_vowels")
        .and_then(|v| v.as_array())
        .map(|a| {
            a.iter()
                .filter_map(|x| x.as_str().map(|s| s.to_string()))
                .collect()
        })
        .unwrap_or_default();
    let combined_vowels: HashSet<String> = raw
        .get("combined_vowels")
        .and_then(|v| v.as_array())
        .map(|a| {
            a.iter()
                .filter_map(|x| x.as_str().map(|s| s.to_string()))
                .collect()
        })
        .unwrap_or_default();

    Ok(FrehmFont {
        font_id,
        family,
        cell_width,
        cell_height,
        ascii_width,
        sha256,
        jamo_glyphs,
        ascii_glyphs,
        horizontal_vowels,
        combined_vowels,
    })
}

fn font_cache() -> &'static Mutex<HashMap<String, Arc<FrehmFont>>> {
    static CACHE: OnceLock<Mutex<HashMap<String, Arc<FrehmFont>>>> = OnceLock::new();
    CACHE.get_or_init(|| Mutex::new(HashMap::new()))
}

pub fn load_frehm_font(font_path: Option<&Path>) -> FrehmResult<Arc<FrehmFont>> {
    let key = match font_path {
        Some(p) => p.to_string_lossy().to_string(),
        None => "__EMBEDDED_DEFAULT__".to_string(),
    };
    if let Ok(g) = font_cache().lock() {
        if let Some(f) = g.get(&key) {
            return Ok(Arc::clone(f));
        }
    }
    let font = match font_path {
        Some(p) => {
            if !p.is_file() {
                return Err(FrehmError::new(
                    "FREHM_E_MEDIA_MISSING",
                    format!("Frehm font asset missing: {}", p.display()),
                )
                .with_path(p.to_string_lossy()));
            }
            let raw = fs::read(p).map_err(|e| {
                FrehmError::new(
                    "FREHM_E_MEDIA_MISSING",
                    format!("Failed reading font {}: {}", p.display(), e),
                )
            })?;
            Arc::new(parse_font_bytes(&raw)?)
        }
        None => Arc::new(parse_font_bytes(EMBEDDED_FONT_JSON.as_bytes())?),
    };
    if let Ok(mut g) = font_cache().lock() {
        if g.len() >= 16 {
            g.clear();
        }
        g.insert(key, Arc::clone(&font));
    }
    Ok(font)
}

/// Compose NFD Hangul Jamo sequences (U+1100..U+11FF) into NFC precomposed syllables (U+AC00..U+D7A3).
fn normalize_hangul_nfc(text: &str) -> String {
    let chars: Vec<char> = text.chars().collect();
    let mut out = String::with_capacity(text.len());
    let mut i = 0usize;
    while i < chars.len() {
        let c0 = chars[i] as u32;
        if (0x1100..=0x1112).contains(&c0) && i + 1 < chars.len() {
            let c1 = chars[i + 1] as u32;
            if (0x1161..=0x1175).contains(&c1) {
                let l_idx = c0 - 0x1100;
                let v_idx = c1 - 0x1161;
                let mut t_idx = 0u32;
                let mut step = 2usize;
                if i + 2 < chars.len() {
                    let c2 = chars[i + 2] as u32;
                    if (0x11A8..=0x11C2).contains(&c2) {
                        t_idx = c2 - 0x11A7;
                        step = 3;
                    }
                }
                let syl = 0xAC00 + (l_idx * 21 + v_idx) * 28 + t_idx;
                if let Some(ch) = char::from_u32(syl) {
                    out.push(ch);
                    i += step;
                    continue;
                }
            }
        }
        out.push(chars[i]);
        i += 1;
    }
    out
}

fn blit_scaled_binary(
    dst: &mut BinaryGrid,
    src: &BinaryGrid,
    dx: usize,
    dy: usize,
    dw: usize,
    dh: usize,
) {
    if src.h == 0 || src.w == 0 || dw == 0 || dh == 0 {
        return;
    }
    for y in 0..dh {
        let sy = (y * src.h) / dh;
        let ty = dy + y;
        if ty >= dst.h {
            break;
        }
        for x in 0..dw {
            let sx = (x * src.w) / dw;
            let tx = dx + x;
            if tx >= dst.w {
                break;
            }
            dst.bits[ty * dst.w + tx] |= src.bits[sy * src.w + sx];
        }
    }
}

fn render_char_mask(ch: char, font: &FrehmFont) -> BinaryGrid {
    let code = ch as u32;
    let cw = font.cell_width;
    let ch_h = font.cell_height;

    if (0xAC00..=0xD7A3).contains(&code) {
        let s_idx = (code - 0xAC00) as usize;
        let cho = CHOSEONG[s_idx / 588];
        let jung = JUNGSEONG[(s_idx % 588) / 28];
        let jong = JONGSEONG[s_idx % 28];
        let has_jong = !jong.is_empty();
        let mut canvas = BinaryGrid {
            w: cw,
            h: ch_h,
            bits: vec![0u8; cw * ch_h],
        };

        if let (Some(g_cho), Some(g_jung)) = (font.jamo_glyphs.get(cho), font.jamo_glyphs.get(jung))
        {
            if font.horizontal_vowels.contains(jung) {
                if has_jong {
                    blit_scaled_binary(&mut canvas, g_cho, 3, 1, cw.saturating_sub(6).max(1), 5);
                    blit_scaled_binary(&mut canvas, g_jung, 1, 6, cw.saturating_sub(2).max(1), 4);
                } else {
                    blit_scaled_binary(&mut canvas, g_cho, 2, 1, cw.saturating_sub(4).max(1), 7);
                    blit_scaled_binary(&mut canvas, g_jung, 1, 9, cw.saturating_sub(2).max(1), 6);
                }
            } else if font.combined_vowels.contains(jung) {
                if has_jong {
                    blit_scaled_binary(&mut canvas, g_cho, 1, 1, 7, 5);
                    blit_scaled_binary(&mut canvas, g_jung, 1, 1, cw.saturating_sub(2).max(1), 9);
                } else {
                    blit_scaled_binary(&mut canvas, g_cho, 1, 1, 8, 7);
                    blit_scaled_binary(
                        &mut canvas,
                        g_jung,
                        1,
                        1,
                        cw.saturating_sub(2).max(1),
                        ch_h.saturating_sub(2).max(1),
                    );
                }
            } else if has_jong {
                blit_scaled_binary(&mut canvas, g_cho, 1, 1, 8, 8);
                blit_scaled_binary(&mut canvas, g_jung, 10, 1, cw.saturating_sub(11).max(1), 9);
            } else {
                blit_scaled_binary(&mut canvas, g_cho, 1, 2, 8, ch_h.saturating_sub(4).max(1));
                blit_scaled_binary(
                    &mut canvas,
                    g_jung,
                    10,
                    1,
                    cw.saturating_sub(11).max(1),
                    ch_h.saturating_sub(2).max(1),
                );
            }
        }
        if has_jong {
            if let Some(g_jong) = font.jamo_glyphs.get(jong) {
                blit_scaled_binary(&mut canvas, g_jong, 3, 10, cw.saturating_sub(6).max(1), 5);
            }
        }
        return canvas;
    }

    let ch_s = ch.to_string();
    if let Some(raw_j) = font.jamo_glyphs.get(&ch_s) {
        if raw_j.h == ch_h && raw_j.w == cw {
            return raw_j.clone();
        }
        let mut canvas = BinaryGrid {
            w: cw,
            h: ch_h,
            bits: vec![0u8; cw * ch_h],
        };
        blit_scaled_binary(
            &mut canvas,
            raw_j,
            2,
            2,
            cw.saturating_sub(4).max(1),
            ch_h.saturating_sub(4).max(1),
        );
        return canvas;
    }
    if let Some(raw_a) = font.ascii_glyphs.get(&ch_s) {
        if raw_a.h == ch_h {
            return raw_a.clone();
        }
        let aw = font.ascii_width;
        let mut canvas = BinaryGrid {
            w: aw,
            h: ch_h,
            bits: vec![0u8; aw * ch_h],
        };
        blit_scaled_binary(
            &mut canvas,
            raw_a,
            2,
            2,
            aw.saturating_sub(4).max(1),
            ch_h.saturating_sub(4).max(1),
        );
        return canvas;
    }
    let aw = font.ascii_width;
    if ch == ' ' {
        return BinaryGrid {
            w: aw,
            h: ch_h,
            bits: vec![0u8; aw * ch_h],
        };
    }
    if matches!(ch, '·' | '•' | '・') {
        let mut dot = BinaryGrid {
            w: aw,
            h: ch_h,
            bits: vec![0u8; aw * ch_h],
        };
        let cy = ch_h / 2;
        let cx = aw / 2;
        for y in cy.saturating_sub(1)..=(cy + 1).min(ch_h - 1) {
            for x in cx.saturating_sub(1)..=(cx + 1).min(aw - 1) {
                dot.bits[y * aw + x] = 1;
            }
        }
        return dot;
    }
    let up = ch.to_ascii_uppercase().to_string();
    if let Some(g) = font.ascii_glyphs.get(&up) {
        return g.clone();
    }
    // Tofu box fallback
    let mut box_g = BinaryGrid {
        w: aw,
        h: ch_h,
        bits: vec![0u8; aw * ch_h],
    };
    if ch_h >= 6 && aw >= 4 {
        for y in 2..ch_h - 2 {
            box_g.bits[y * aw + 1] = 1;
            box_g.bits[y * aw + (aw - 2)] = 1;
        }
        for x in 1..aw - 1 {
            box_g.bits[2 * aw + x] = 1;
            box_g.bits[(ch_h - 3) * aw + x] = 1;
        }
    }
    box_g
}

fn scale_mask(mask: &BinaryGrid, font_size: usize, base_h: usize) -> BinaryGrid {
    if font_size == base_h {
        return mask.clone();
    }
    let th = font_size.max(8);
    let tw = (((mask.w as f64) * ((th as f64) / (base_h as f64))).round() as usize).max(4);
    if mask.h > 0 && mask.w > 0 && th % mask.h == 0 && tw % mask.w == 0 {
        let ry = th / mask.h;
        let rx = tw / mask.w;
        let mut bits = vec![0u8; tw * th];
        for y in 0..mask.h {
            for x in 0..mask.w {
                let v = mask.bits[y * mask.w + x];
                if v != 0 {
                    for dy in 0..ry {
                        let row = (y * ry + dy) * tw + x * rx;
                        for dx in 0..rx {
                            bits[row + dx] = 1;
                        }
                    }
                }
            }
        }
        return BinaryGrid { w: tw, h: th, bits };
    }
    let gray: Vec<u8> = mask
        .bits
        .iter()
        .map(|&b| if b != 0 { 255u8 } else { 0u8 })
        .collect();
    let resized = resize_bilinear(&gray, mask.w, mask.h, 1, tw, th);
    let bits: Vec<u8> = resized
        .into_iter()
        .map(|v| if v >= 112 { 1u8 } else { 0u8 })
        .collect();
    BinaryGrid { w: tw, h: th, bits }
}

type GlyphCacheMap = HashMap<(char, String, usize), Arc<BinaryGrid>>;

fn glyph_cache() -> &'static Mutex<GlyphCacheMap> {
    static CACHE: OnceLock<Mutex<GlyphCacheMap>> = OnceLock::new();
    CACHE.get_or_init(|| Mutex::new(HashMap::new()))
}

fn scaled_glyph_cached(ch: char, font: &FrehmFont, font_size: usize) -> Arc<BinaryGrid> {
    let key = (ch, font.sha256.clone(), font_size);
    if let Ok(g) = glyph_cache().lock() {
        if let Some(hit) = g.get(&key) {
            return Arc::clone(hit);
        }
    }
    let raw = render_char_mask(ch, font);
    let scaled = Arc::new(scale_mask(&raw, font_size, font.cell_height));
    if let Ok(mut g) = glyph_cache().lock() {
        if g.len() >= 4096 {
            g.clear();
        }
        g.insert(key, Arc::clone(&scaled));
    }
    scaled
}

fn measure_char_width(ch: char, font: &FrehmFont, font_size: usize) -> usize {
    let code = ch as u32;
    let base_w =
        if (0xAC00..=0xD7A3).contains(&code) || font.jamo_glyphs.contains_key(&ch.to_string()) {
            font.cell_width
        } else {
            font.ascii_width
        };
    if font_size == font.cell_height {
        base_w
    } else {
        (((base_w as f64) * ((font_size as f64) / (font.cell_height as f64))).round() as usize)
            .max(4)
    }
}

fn wrap_text(
    text: &str,
    font: &FrehmFont,
    font_size: usize,
    char_spacing: usize,
    max_width: Option<usize>,
) -> Vec<String> {
    let norm = normalize_hangul_nfc(text);
    let raw_lines: Vec<String> = norm.split('\n').map(|s| s.to_string()).collect();
    let max_w = match max_width {
        Some(w) if w > 0 => w,
        _ => return raw_lines,
    };

    let mut wrapped = Vec::new();
    let space_w = measure_char_width(' ', font, font_size) + char_spacing;
    for raw_line in raw_lines {
        if raw_line.is_empty() {
            wrapped.push(String::new());
            continue;
        }
        let mut cur = String::new();
        let mut cur_w = 0usize;
        for word in raw_line.split(' ') {
            let n_ch = word.chars().count();
            let w_px: usize = word
                .chars()
                .map(|c| measure_char_width(c, font, font_size) + char_spacing)
                .sum::<usize>()
                .saturating_sub(if n_ch > 0 { char_spacing } else { 0 });
            if !cur.is_empty() && cur_w + space_w + w_px <= max_w {
                cur.push(' ');
                cur.push_str(word);
                cur_w += space_w + w_px;
            } else if cur.is_empty() && w_px <= max_w {
                cur.push_str(word);
                cur_w = w_px;
            } else {
                if !cur.is_empty() {
                    wrapped.push(std::mem::take(&mut cur));
                    cur_w = 0;
                }
                if w_px <= max_w {
                    cur.push_str(word);
                    cur_w = w_px;
                } else {
                    for ch in word.chars() {
                        let cw = measure_char_width(ch, font, font_size);
                        let add = cw + if cur.is_empty() { 0 } else { char_spacing };
                        if !cur.is_empty() && cur_w + add > max_w {
                            wrapped.push(std::mem::take(&mut cur));
                            cur.push(ch);
                            cur_w = cw;
                        } else {
                            cur.push(ch);
                            cur_w += add;
                        }
                    }
                }
            }
        }
        if !cur.is_empty() {
            wrapped.push(cur);
        }
    }
    if wrapped.is_empty() {
        wrapped.push(String::new());
    }
    wrapped
}

fn dilate_mask(mask: &BinaryGrid, radius: usize) -> BinaryGrid {
    let mut out = BinaryGrid {
        w: mask.w,
        h: mask.h,
        bits: vec![0u8; mask.w * mask.h],
    };
    if radius == 0 {
        return out;
    }
    let r = radius as isize;
    let r2 = r * r + 1;
    let h = mask.h as isize;
    let w = mask.w as isize;
    for dy in -r..=r {
        for dx in -r..=r {
            if dx * dx + dy * dy > r2 {
                continue;
            }
            let y0_s = (-dy).max(0);
            let y1_s = (h - dy).min(h);
            let x0_s = (-dx).max(0);
            let x1_s = (w - dx).min(w);
            if y1_s <= y0_s || x1_s <= x0_s {
                continue;
            }
            for sy in y0_s..y1_s {
                let ty = (sy + dy) as usize;
                let s_row = (sy as usize) * mask.w;
                let d_row = ty * mask.w;
                for sx in x0_s..x1_s {
                    let tx = (sx + dx) as usize;
                    out.bits[d_row + tx] |= mask.bits[s_row + (sx as usize)];
                }
            }
        }
    }
    out
}

#[derive(Debug, Clone)]
pub struct TextRenderParams {
    pub text: String,
    pub font_size: usize,
    pub max_width: Option<usize>,
    pub align: String,
    pub fg_rgb: [u8; 3],
    pub bg_rgba: Option<[u8; 4]>,
    pub stroke_px: usize,
    pub stroke_rgb: [u8; 3],
    pub char_spacing: usize,
    pub line_spacing: usize,
    pub pad_x: usize,
    pub pad_y: usize,
    pub font_path: Option<PathBuf>,
}

/// Render Hangul/English text into `(width, height, RGBA32 bytes)`.
pub fn render_text_rgba(p: &TextRenderParams) -> FrehmResult<(u32, u32, Vec<u8>)> {
    let font = load_frehm_font(p.font_path.as_deref())?;
    let eff_pad_x = if p.bg_rgba.is_some() {
        p.pad_x
    } else {
        p.stroke_px
    };
    let eff_pad_y = if p.bg_rgba.is_some() {
        p.pad_y
    } else {
        p.stroke_px
    };
    let inner_max_w = p
        .max_width
        .map(|mw| mw.saturating_sub(2 * eff_pad_x).max(16));
    let lines = wrap_text(&p.text, &font, p.font_size, p.char_spacing, inner_max_w);

    let mut line_bitmaps: Vec<BinaryGrid> = Vec::with_capacity(lines.len());
    let mut max_line_w = 1usize;

    for line in &lines {
        if line.is_empty() {
            line_bitmaps.push(BinaryGrid {
                w: 1,
                h: p.font_size.max(1),
                bits: vec![0u8; p.font_size.max(1)],
            });
            continue;
        }
        let glyphs: Vec<Arc<BinaryGrid>> = line
            .chars()
            .map(|ch| scaled_glyph_cached(ch, &font, p.font_size))
            .collect();
        let lw: usize = glyphs.iter().map(|g| g.w).sum::<usize>()
            + p.char_spacing * glyphs.len().saturating_sub(1);
        let lh: usize = glyphs
            .iter()
            .map(|g| g.h)
            .max()
            .unwrap_or(p.font_size.max(1));
        let bm_w = lw.max(1);
        let mut lm = BinaryGrid {
            w: bm_w,
            h: lh,
            bits: vec![0u8; bm_w * lh],
        };
        let mut cx = 0usize;
        for g in &glyphs {
            for y in 0..g.h {
                for x in 0..g.w {
                    lm.bits[y * bm_w + cx + x] |= g.bits[y * g.w + x];
                }
            }
            cx += g.w + p.char_spacing;
        }
        if lw > max_line_w {
            max_line_w = lw;
        }
        line_bitmaps.push(lm);
    }

    let content_w = max_line_w;
    let content_h: usize = line_bitmaps.iter().map(|b| b.h).sum::<usize>()
        + p.line_spacing * line_bitmaps.len().saturating_sub(1);
    let total_w = (content_w + 2 * eff_pad_x).max(1);
    let total_h = (content_h + 2 * eff_pad_y).max(1);

    let mut fg_mask = BinaryGrid {
        w: total_w,
        h: total_h,
        bits: vec![0u8; total_w * total_h],
    };
    let mut cy = eff_pad_y;
    for bm in &line_bitmaps {
        let ox = match p.align.as_str() {
            "center" => eff_pad_x + (content_w.saturating_sub(bm.w)) / 2,
            "right" => eff_pad_x + content_w.saturating_sub(bm.w),
            _ => eff_pad_x,
        };
        for y in 0..bm.h {
            for x in 0..bm.w {
                fg_mask.bits[(cy + y) * total_w + ox + x] |= bm.bits[y * bm.w + x];
            }
        }
        cy += bm.h + p.line_spacing;
    }

    let mut rgba = vec![0u8; total_w * total_h * 4];
    if let Some(bg) = p.bg_rgba {
        if bg[3] > 0 {
            for px in rgba.chunks_exact_mut(4) {
                px.copy_from_slice(&bg);
            }
        }
    }

    if p.stroke_px > 0 {
        let dil = dilate_mask(&fg_mask, p.stroke_px);
        for (px, (&d, &fg)) in rgba
            .chunks_exact_mut(4)
            .zip(dil.bits.iter().zip(fg_mask.bits.iter()))
        {
            if d != 0 && fg == 0 {
                px[0] = p.stroke_rgb[0];
                px[1] = p.stroke_rgb[1];
                px[2] = p.stroke_rgb[2];
                px[3] = 255;
            }
        }
    }

    for (px, &fg) in rgba.chunks_exact_mut(4).zip(fg_mask.bits.iter()) {
        if fg != 0 {
            px[0] = p.fg_rgb[0];
            px[1] = p.fg_rgb[1];
            px[2] = p.fg_rgb[2];
            px[3] = 255;
        }
    }

    Ok((total_w as u32, total_h as u32, rgba))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_hangul_text_render_non_empty_and_nfc() {
        let p = TextRenderParams {
            text: "안녕하세요 Frehm 자막 100%".into(),
            font_size: 32,
            max_width: Some(400),
            align: "center".into(),
            fg_rgb: [255, 255, 255],
            bg_rgba: Some([0, 0, 0, 180]),
            stroke_px: 2,
            stroke_rgb: [0, 0, 0],
            char_spacing: 2,
            line_spacing: 6,
            pad_x: 10,
            pad_y: 6,
            font_path: None,
        };
        let (w, h, rgba) = render_text_rgba(&p).unwrap();
        assert!(w > 50 && h > 30);
        let fg_pixels = rgba
            .chunks_exact(4)
            .filter(|px| px[0] == 255 && px[3] == 255)
            .count();
        assert!(fg_pixels > 200, "fg_pixels={}", fg_pixels);
    }
}

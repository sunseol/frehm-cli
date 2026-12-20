//! Pure-Rust 8-bit PNG decoder/encoder with built-in RFC 1950/1951 zlib inflate & deflate.
//! Zero external crates, zero FFmpeg dependency.

use std::fs::{self, File};
use std::io::Write;
use std::path::{Path, PathBuf};

use crate::error::{FrehmError, FrehmResult};
use crate::path_safety::{check_safe_output_path, current_pid, unique_nonce};

const PNG_SIGNATURE: [u8; 8] = [137, 80, 78, 71, 13, 10, 26, 10];

fn crc32_update(mut crc: u32, data: &[u8]) -> u32 {
    crc = !crc;
    for &b in data {
        crc ^= b as u32;
        for _ in 0..8 {
            let mask = (crc & 1).wrapping_neg();
            crc = (crc >> 1) ^ (0xEDB88320 & mask);
        }
    }
    !crc
}

fn adler32(data: &[u8]) -> u32 {
    const MOD: u32 = 65521;
    let mut a: u32 = 1;
    let mut b: u32 = 0;
    for &byte in data {
        a = (a + byte as u32) % MOD;
        b = (b + a) % MOD;
    }
    (b << 16) | a
}

// ============================================================================
// Pure-Rust RFC 1950/1951 Zlib Inflate (Stored + Fixed + Dynamic Huffman)
// ============================================================================

struct BitReader<'a> {
    data: &'a [u8],
    byte_pos: usize,
    bit_buf: u64,
    bit_cnt: u32,
}

impl<'a> BitReader<'a> {
    fn new(data: &'a [u8]) -> Self {
        Self {
            data,
            byte_pos: 0,
            bit_buf: 0,
            bit_cnt: 0,
        }
    }

    #[inline]
    fn fill(&mut self, n: u32) -> FrehmResult<()> {
        while self.bit_cnt < n {
            if self.byte_pos >= self.data.len() {
                return Err(FrehmError::new(
                    "FREHM_E_DECODE_FAILED",
                    "Unexpected EOF in deflate stream",
                ));
            }
            self.bit_buf |= (self.data[self.byte_pos] as u64) << self.bit_cnt;
            self.byte_pos += 1;
            self.bit_cnt += 8;
        }
        Ok(())
    }

    #[inline]
    fn read_bits(&mut self, n: u32) -> FrehmResult<u32> {
        if n == 0 {
            return Ok(0);
        }
        self.fill(n)?;
        let v = (self.bit_buf & ((1u64 << n) - 1)) as u32;
        self.bit_buf >>= n;
        self.bit_cnt -= n;
        Ok(v)
    }

    fn align_byte(&mut self) {
        let drop_bits = self.bit_cnt & 7;
        self.bit_buf >>= drop_bits;
        self.bit_cnt -= drop_bits;
    }

    fn read_u16_le_aligned(&mut self) -> FrehmResult<u16> {
        self.align_byte();
        let lo = self.read_bits(8)? as u16;
        let hi = self.read_bits(8)? as u16;
        Ok(lo | (hi << 8))
    }
}

struct HuffTable {
    counts: [u16; 16],
    symbols: Vec<u16>,
}

impl HuffTable {
    fn from_lengths(lengths: &[u8]) -> FrehmResult<Self> {
        let mut counts = [0u16; 16];
        for &l in lengths {
            if (l as usize) >= 16 {
                return Err(FrehmError::new(
                    "FREHM_E_DECODE_FAILED",
                    "Invalid Huffman code length",
                ));
            }
            if l > 0 {
                counts[l as usize] += 1;
            }
        }
        let mut offsets = [0u16; 16];
        let mut total = 0u16;
        for bits in 1..16 {
            offsets[bits] = total;
            total = total.saturating_add(counts[bits]);
        }
        let mut symbols = vec![0u16; total as usize];
        for (sym, &l) in lengths.iter().enumerate() {
            if l > 0 {
                let idx = offsets[l as usize] as usize;
                symbols[idx] = sym as u16;
                offsets[l as usize] += 1;
            }
        }
        Ok(Self { counts, symbols })
    }

    fn decode(&self, br: &mut BitReader<'_>) -> FrehmResult<u16> {
        let mut code: i32 = 0;
        let mut first: i32 = 0;
        let mut index: i32 = 0;
        for len in 1..16 {
            code |= br.read_bits(1)? as i32;
            let count = self.counts[len] as i32;
            if code - count < first {
                return Ok(self.symbols[(index + (code - first)) as usize]);
            }
            index += count;
            first = (first + count) << 1;
            code <<= 1;
        }
        Err(FrehmError::new(
            "FREHM_E_DECODE_FAILED",
            "Invalid Huffman code in deflate stream",
        ))
    }
}

fn fixed_huffman_tables() -> (HuffTable, HuffTable) {
    let mut lit_len = [0u8; 288];
    for b in lit_len.iter_mut().take(144) {
        *b = 8;
    }
    for b in lit_len.iter_mut().take(256).skip(144) {
        *b = 9;
    }
    for b in lit_len.iter_mut().take(280).skip(256) {
        *b = 7;
    }
    for b in lit_len.iter_mut().take(288).skip(280) {
        *b = 8;
    }
    let dist = [5u8; 32];
    (
        HuffTable::from_lengths(&lit_len).unwrap(),
        HuffTable::from_lengths(&dist).unwrap(),
    )
}

const LEN_BASE: [u16; 29] = [
    3, 4, 5, 6, 7, 8, 9, 10, 11, 13, 15, 17, 19, 23, 27, 31, 35, 43, 51, 59, 67, 83, 99, 115, 131,
    163, 195, 227, 258,
];
const LEN_EXTRA: [u8; 29] = [
    0, 0, 0, 0, 0, 0, 0, 0, 1, 1, 1, 1, 2, 2, 2, 2, 3, 3, 3, 3, 4, 4, 4, 4, 5, 5, 5, 5, 0,
];
const DIST_BASE: [u16; 30] = [
    1, 2, 3, 4, 5, 7, 9, 13, 17, 25, 33, 49, 65, 97, 129, 193, 257, 385, 513, 769, 1025, 1537,
    2049, 3073, 4097, 6145, 8193, 12289, 16385, 24577,
];
const DIST_EXTRA: [u8; 30] = [
    0, 0, 0, 0, 1, 1, 2, 2, 3, 3, 4, 4, 5, 5, 6, 6, 7, 7, 8, 8, 9, 9, 10, 10, 11, 11, 12, 12, 13,
    13,
];
const CL_ORDER: [usize; 19] = [
    16, 17, 18, 0, 8, 7, 9, 6, 10, 5, 11, 4, 12, 3, 13, 2, 14, 1, 15,
];

pub fn zlib_decompress(zdata: &[u8]) -> FrehmResult<Vec<u8>> {
    if zdata.len() < 6 {
        return Err(FrehmError::new(
            "FREHM_E_DECODE_FAILED",
            "Truncated zlib stream",
        ));
    }
    let cmf = zdata[0];
    let flg = zdata[1];
    if (cmf & 0x0F) != 8 {
        return Err(FrehmError::new(
            "FREHM_E_DECODE_FAILED",
            "Unsupported zlib compression method",
        ));
    }
    if (((cmf as u16) << 8) | (flg as u16)) % 31 != 0 {
        return Err(FrehmError::new(
            "FREHM_E_DECODE_FAILED",
            "Invalid zlib header checksum",
        ));
    }
    let mut start = 2usize;
    if (flg & 0x20) != 0 {
        start += 4; // FDICT
    }
    if start > zdata.len() {
        return Err(FrehmError::new(
            "FREHM_E_DECODE_FAILED",
            "Truncated zlib header",
        ));
    }

    let mut br = BitReader::new(&zdata[start..]);
    let mut out = Vec::new();

    loop {
        let bfinal = br.read_bits(1)?;
        let btype = br.read_bits(2)?;
        match btype {
            0 => {
                let len = br.read_u16_le_aligned()?;
                let nlen = br.read_u16_le_aligned()?;
                if len != !nlen {
                    return Err(FrehmError::new(
                        "FREHM_E_DECODE_FAILED",
                        "Invalid stored block length",
                    ));
                }
                for _ in 0..len {
                    out.push(br.read_bits(8)? as u8);
                }
            }
            1 | 2 => {
                let (lit_tbl, dist_tbl) = if btype == 1 {
                    fixed_huffman_tables()
                } else {
                    let hlit = br.read_bits(5)? as usize + 257;
                    let hdist = br.read_bits(5)? as usize + 1;
                    let hclen = br.read_bits(4)? as usize + 4;
                    let mut cl_lens = [0u8; 19];
                    for i in 0..hclen {
                        cl_lens[CL_ORDER[i]] = br.read_bits(3)? as u8;
                    }
                    let cl_tbl = HuffTable::from_lengths(&cl_lens)?;
                    let mut lengths = Vec::with_capacity(hlit + hdist);
                    while lengths.len() < hlit + hdist {
                        let sym = cl_tbl.decode(&mut br)?;
                        match sym {
                            0..=15 => lengths.push(sym as u8),
                            16 => {
                                let prev = *lengths.last().ok_or_else(|| {
                                    FrehmError::new(
                                        "FREHM_E_DECODE_FAILED",
                                        "Repeat with empty length table",
                                    )
                                })?;
                                let rep = br.read_bits(2)? as usize + 3;
                                for _ in 0..rep {
                                    lengths.push(prev);
                                }
                            }
                            17 => {
                                let rep = br.read_bits(3)? as usize + 3;
                                lengths.resize(lengths.len() + rep, 0);
                            }
                            18 => {
                                let rep = br.read_bits(7)? as usize + 11;
                                lengths.resize(lengths.len() + rep, 0);
                            }
                            _ => {
                                return Err(FrehmError::new(
                                    "FREHM_E_DECODE_FAILED",
                                    "Invalid code-length symbol",
                                ));
                            }
                        }
                    }
                    (
                        HuffTable::from_lengths(&lengths[..hlit])?,
                        HuffTable::from_lengths(&lengths[hlit..hlit + hdist])?,
                    )
                };

                loop {
                    let sym = lit_tbl.decode(&mut br)?;
                    if sym < 256 {
                        out.push(sym as u8);
                    } else if sym == 256 {
                        break;
                    } else {
                        let lidx = (sym as usize).saturating_sub(257);
                        if lidx >= LEN_BASE.len() {
                            return Err(FrehmError::new(
                                "FREHM_E_DECODE_FAILED",
                                "Invalid length symbol",
                            ));
                        }
                        let length = LEN_BASE[lidx] as usize
                            + br.read_bits(LEN_EXTRA[lidx] as u32)? as usize;
                        let dsym = dist_tbl.decode(&mut br)? as usize;
                        if dsym >= DIST_BASE.len() {
                            return Err(FrehmError::new(
                                "FREHM_E_DECODE_FAILED",
                                "Invalid distance symbol",
                            ));
                        }
                        let dist = DIST_BASE[dsym] as usize
                            + br.read_bits(DIST_EXTRA[dsym] as u32)? as usize;
                        if dist == 0 || dist > out.len() {
                            return Err(FrehmError::new(
                                "FREHM_E_DECODE_FAILED",
                                "Invalid back-reference distance",
                            ));
                        }
                        for _ in 0..length {
                            let b = out[out.len() - dist];
                            out.push(b);
                        }
                    }
                }
            }
            _ => {
                return Err(FrehmError::new(
                    "FREHM_E_DECODE_FAILED",
                    "Reserved deflate block type 3",
                ))
            }
        }
        if bfinal != 0 {
            break;
        }
    }
    Ok(out)
}

// ============================================================================
// Pure-Rust RFC 1950/1951 Zlib Compress (Valid Stored Blocks — fast & exact)
// ============================================================================

pub fn zlib_compress_stored(data: &[u8]) -> Vec<u8> {
    let n_blocks = (data.len() / 65535) + 1;
    let mut out = Vec::with_capacity(2 + data.len() + n_blocks * 5 + 4);
    out.push(0x78); // CMF: deflate, 32K window
    out.push(0x01); // FLG: no dict, check bits (0x7801 % 31 == 0)
    if data.is_empty() {
        out.push(0x01); // BFINAL=1, BTYPE=00
        out.extend_from_slice(&0u16.to_le_bytes());
        out.extend_from_slice(&0xFFFFu16.to_le_bytes());
    } else {
        let mut off = 0usize;
        while off < data.len() {
            let chunk_len = (data.len() - off).min(65535);
            let is_last = off + chunk_len >= data.len();
            out.push(if is_last { 0x01 } else { 0x00 });
            let l16 = chunk_len as u16;
            out.extend_from_slice(&l16.to_le_bytes());
            out.extend_from_slice(&(!l16).to_le_bytes());
            out.extend_from_slice(&data[off..off + chunk_len]);
            off += chunk_len;
        }
    }
    out.extend_from_slice(&adler32(data).to_be_bytes());
    out
}

fn push_png_chunk(out: &mut Vec<u8>, ctype: &[u8; 4], data: &[u8]) {
    out.extend_from_slice(&(data.len() as u32).to_be_bytes());
    out.extend_from_slice(ctype);
    out.extend_from_slice(data);
    let mut crc = crc32_update(0, ctype);
    crc = crc32_update(crc, data);
    out.extend_from_slice(&crc.to_be_bytes());
}

fn paeth_predictor(a: u8, b: u8, c: u8) -> u8 {
    let ai = a as i32;
    let bi = b as i32;
    let ci = c as i32;
    let p = ai + bi - ci;
    let pa = (p - ai).abs();
    let pb = (p - bi).abs();
    let pc = (p - ci).abs();
    if pa <= pb && pa <= pc {
        a
    } else if pb <= pc {
        b
    } else {
        c
    }
}

/// Probe PNG IHDR width/height in O(1) without decompressing IDAT.
pub fn probe_png_dimensions(path: &Path) -> FrehmResult<(u32, u32)> {
    if !path.is_file() {
        return Err(FrehmError::new(
            "FREHM_E_MEDIA_MISSING",
            format!("Image file not found: {}", path.display()),
        )
        .with_path(path.to_string_lossy()));
    }
    let raw = fs::read(path).map_err(|e| {
        FrehmError::new(
            "FREHM_E_DECODE_FAILED",
            format!("Failed reading PNG {}: {}", path.display(), e),
        )
    })?;
    if raw.len() < 33 || raw[0..8] != PNG_SIGNATURE || &raw[12..16] != b"IHDR" {
        return Err(FrehmError::new(
            "FREHM_E_DECODE_FAILED",
            "Invalid PNG header",
        ));
    }
    let w = u32::from_be_bytes([raw[16], raw[17], raw[18], raw[19]]);
    let h = u32::from_be_bytes([raw[20], raw[21], raw[22], raw[23]]);
    if w == 0 || h == 0 {
        return Err(FrehmError::new(
            "FREHM_E_DECODE_FAILED",
            "Invalid zero PNG dimensions",
        ));
    }
    Ok((w, h))
}

/// Decode 8-bit non-interlaced PNG bytes into (width, height, RGBA bytes).
pub fn decode_png_rgba_bytes(raw: &[u8]) -> FrehmResult<(u32, u32, Vec<u8>)> {
    if raw.len() < 8 || raw[0..8] != PNG_SIGNATURE {
        return Err(FrehmError::new(
            "FREHM_E_DECODE_FAILED",
            "Invalid PNG signature",
        ));
    }
    let mut pos = 8usize;
    let mut width = 0u32;
    let mut height = 0u32;
    let mut bit_depth = 0u8;
    let mut color_type = 0u8;
    let mut interlace = 0u8;
    let mut idat = Vec::new();
    let mut palette: Option<&[u8]> = None;
    let mut trns: Option<&[u8]> = None;

    while pos + 8 <= raw.len() {
        let length =
            u32::from_be_bytes([raw[pos], raw[pos + 1], raw[pos + 2], raw[pos + 3]]) as usize;
        let ctype = &raw[pos + 4..pos + 8];
        pos += 8;
        if pos + length + 4 > raw.len() {
            break;
        }
        let cdata = &raw[pos..pos + length];
        pos += length + 4;
        match ctype {
            b"IHDR" if cdata.len() >= 13 => {
                width = u32::from_be_bytes([cdata[0], cdata[1], cdata[2], cdata[3]]);
                height = u32::from_be_bytes([cdata[4], cdata[5], cdata[6], cdata[7]]);
                bit_depth = cdata[8];
                color_type = cdata[9];
                interlace = cdata[12];
            }
            b"PLTE" => palette = Some(cdata),
            b"tRNS" => trns = Some(cdata),
            b"IDAT" => idat.extend_from_slice(cdata),
            b"IEND" => break,
            _ => {}
        }
    }

    if width == 0 || height == 0 {
        return Err(FrehmError::new(
            "FREHM_E_DECODE_FAILED",
            "PNG missing valid IHDR",
        ));
    }
    if bit_depth != 8 || interlace != 0 {
        return Err(FrehmError::new(
            "FREHM_E_DECODE_FAILED",
            format!(
                "Pure PNG decoder supports 8-bit non-interlaced PNG (got depth={}, interlace={})",
                bit_depth, interlace
            ),
        ));
    }
    let bpp: usize = match color_type {
        0 => 1,
        2 => 3,
        3 => 1,
        4 => 2,
        6 => 4,
        _ => {
            return Err(FrehmError::new(
                "FREHM_E_DECODE_FAILED",
                format!("Unsupported PNG color_type={}", color_type),
            ))
        }
    };
    let w = width as usize;
    let h = height as usize;
    let stride = w * bpp;
    let inflated = zlib_decompress(&idat)?;
    let expected = h * (1 + stride);
    if inflated.len() < expected {
        return Err(FrehmError::new(
            "FREHM_E_DECODE_FAILED",
            format!(
                "Truncated PNG image data ({} < {})",
                inflated.len(),
                expected
            ),
        ));
    }

    let mut recon = vec![0u8; h * stride];
    let mut prev = vec![0u8; stride];
    for y in 0..h {
        let off = y * (1 + stride);
        let ftype = inflated[off];
        let src = &inflated[off + 1..off + 1 + stride];
        let dst = &mut recon[y * stride..(y + 1) * stride];
        match ftype {
            0 => dst.copy_from_slice(src),
            1 => {
                for i in 0..stride {
                    let left = if i >= bpp { dst[i - bpp] } else { 0 };
                    dst[i] = src[i].wrapping_add(left);
                }
            }
            2 => {
                for i in 0..stride {
                    dst[i] = src[i].wrapping_add(prev[i]);
                }
            }
            3 => {
                for i in 0..stride {
                    let left = if i >= bpp { dst[i - bpp] as u16 } else { 0 };
                    let up = prev[i] as u16;
                    dst[i] = src[i].wrapping_add(((left + up) >> 1) as u8);
                }
            }
            4 => {
                for i in 0..stride {
                    let a = if i >= bpp { dst[i - bpp] } else { 0 };
                    let b = prev[i];
                    let c = if i >= bpp { prev[i - bpp] } else { 0 };
                    dst[i] = src[i].wrapping_add(paeth_predictor(a, b, c));
                }
            }
            _ => {
                return Err(FrehmError::new(
                    "FREHM_E_DECODE_FAILED",
                    format!("Unknown PNG filter {}", ftype),
                ))
            }
        }
        prev.copy_from_slice(dst);
    }

    if color_type == 6 {
        return Ok((width, height, recon));
    }
    let mut rgba = vec![0u8; w * h * 4];
    match color_type {
        2 => {
            for i in 0..w * h {
                rgba[i * 4] = recon[i * 3];
                rgba[i * 4 + 1] = recon[i * 3 + 1];
                rgba[i * 4 + 2] = recon[i * 3 + 2];
                rgba[i * 4 + 3] = 255;
            }
        }
        0 => {
            for i in 0..w * h {
                let g = recon[i];
                rgba[i * 4] = g;
                rgba[i * 4 + 1] = g;
                rgba[i * 4 + 2] = g;
                rgba[i * 4 + 3] = 255;
            }
        }
        4 => {
            for i in 0..w * h {
                let g = recon[i * 2];
                let a = recon[i * 2 + 1];
                rgba[i * 4] = g;
                rgba[i * 4 + 1] = g;
                rgba[i * 4 + 2] = g;
                rgba[i * 4 + 3] = a;
            }
        }
        3 => {
            let pal = palette.ok_or_else(|| {
                FrehmError::new("FREHM_E_DECODE_FAILED", "Indexed PNG missing PLTE")
            })?;
            let n_ent = pal.len() / 3;
            let mut lut = vec![[0u8, 0, 0, 255]; 256];
            for idx in 0..n_ent.min(256) {
                lut[idx][0] = pal[idx * 3];
                lut[idx][1] = pal[idx * 3 + 1];
                lut[idx][2] = pal[idx * 3 + 2];
            }
            if let Some(t) = trns {
                for (idx, &a) in t.iter().take(256).enumerate() {
                    lut[idx][3] = a;
                }
            }
            for i in 0..w * h {
                let c = lut[recon[i] as usize];
                rgba[i * 4..i * 4 + 4].copy_from_slice(&c);
            }
        }
        _ => unreachable!(),
    }
    Ok((width, height, rgba))
}

pub fn read_png_rgba(path: &Path) -> FrehmResult<(u32, u32, Vec<u8>)> {
    if !path.is_file() {
        return Err(FrehmError::new(
            "FREHM_E_MEDIA_MISSING",
            format!("Image file not found: {}", path.display()),
        )
        .with_path(path.to_string_lossy()));
    }
    let raw = fs::read(path).map_err(|e| {
        FrehmError::new(
            "FREHM_E_DECODE_FAILED",
            format!("Failed reading PNG {}: {}", path.display(), e),
        )
    })?;
    decode_png_rgba_bytes(&raw)
}

/// Encode 8-bit RGB24 (`channels=3`) or RGBA32 (`channels=4`) buffer into valid PNG bytes.
pub fn encode_png_bytes(
    width: u32,
    height: u32,
    channels: usize,
    pixels: &[u8],
) -> FrehmResult<Vec<u8>> {
    if channels != 3 && channels != 4 {
        return Err(FrehmError::new(
            "FREHM_E_SCHEMA_INVALID",
            "PNG expects 3 (RGB) or 4 (RGBA) channels",
        ));
    }
    let w = width as usize;
    let h = height as usize;
    let expected = w * h * channels;
    if pixels.len() < expected {
        return Err(FrehmError::new(
            "FREHM_E_SCHEMA_INVALID",
            "PNG pixel buffer too short",
        ));
    }
    let color_type: u8 = if channels == 4 { 6 } else { 2 };
    let mut ihdr = Vec::with_capacity(13);
    ihdr.extend_from_slice(&width.to_be_bytes());
    ihdr.extend_from_slice(&height.to_be_bytes());
    ihdr.push(8); // bit depth
    ihdr.push(color_type);
    ihdr.push(0);
    ihdr.push(0);
    ihdr.push(0);

    let row_bytes = w * channels;
    let mut raw_rows = Vec::with_capacity(h * (1 + row_bytes));
    for y in 0..h {
        raw_rows.push(0u8); // Filter None
        raw_rows.extend_from_slice(&pixels[y * row_bytes..(y + 1) * row_bytes]);
    }
    let comp = zlib_compress_stored(&raw_rows);

    let mut out = Vec::with_capacity(64 + comp.len());
    out.extend_from_slice(&PNG_SIGNATURE);
    push_png_chunk(&mut out, b"IHDR", &ihdr);
    push_png_chunk(&mut out, b"IDAT", &comp);
    push_png_chunk(&mut out, b"IEND", &[]);
    Ok(out)
}

pub fn write_png(
    path: &Path,
    width: u32,
    height: u32,
    channels: usize,
    pixels: &[u8],
) -> FrehmResult<PathBuf> {
    let dst = check_safe_output_path(path)?;
    if let Some(parent) = dst.parent() {
        if !parent.as_os_str().is_empty() {
            fs::create_dir_all(parent)
                .map_err(|e| FrehmError::new("FREHM_E_INTERNAL", format!("mkdir failed: {}", e)))?;
        }
    }
    let bytes = encode_png_bytes(width, height, channels, pixels)?;
    let name = dst
        .file_name()
        .and_then(|n| n.to_str())
        .unwrap_or("frame.png");
    let tmp = dst.parent().unwrap_or_else(|| Path::new(".")).join(format!(
        ".{}.tmp.{}.{}",
        name,
        current_pid(),
        unique_nonce()
    ));
    let res = (|| -> std::io::Result<()> {
        let mut f = File::create(&tmp)?;
        f.write_all(&bytes)?;
        f.sync_all()?;
        fs::rename(&tmp, &dst)?;
        Ok(())
    })();
    if let Err(e) = res {
        let _ = fs::remove_file(&tmp);
        return Err(FrehmError::new(
            "FREHM_E_INTERNAL",
            format!("Failed writing PNG: {}", e),
        ));
    }
    Ok(dst)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_png_rgb_and_rgba_roundtrip() {
        let w = 17u32;
        let h = 11u32;
        let mut rgba = Vec::with_capacity((w * h * 4) as usize);
        for y in 0..h {
            for x in 0..w {
                rgba.push(((x * 15) & 255) as u8);
                rgba.push(((y * 23) & 255) as u8);
                rgba.push((((x + y) * 9) & 255) as u8);
                rgba.push(if (x + y) % 2 == 0 { 255 } else { 128 });
            }
        }
        let encoded = encode_png_bytes(w, h, 4, &rgba).unwrap();
        let (dw, dh, decoded) = decode_png_rgba_bytes(&encoded).unwrap();
        assert_eq!((dw, dh), (w, h));
        assert_eq!(decoded, rgba);

        // RGB24 -> decode -> RGBA32 with alpha=255
        let mut rgb = Vec::with_capacity((w * h * 3) as usize);
        for i in 0..(w * h) as usize {
            rgb.push(rgba[i * 4]);
            rgb.push(rgba[i * 4 + 1]);
            rgb.push(rgba[i * 4 + 2]);
        }
        let enc_rgb = encode_png_bytes(w, h, 3, &rgb).unwrap();
        let (dw2, dh2, dec2) = decode_png_rgba_bytes(&enc_rgb).unwrap();
        assert_eq!((dw2, dh2), (w, h));
        for i in 0..(w * h) as usize {
            assert_eq!(dec2[i * 4], rgb[i * 3]);
            assert_eq!(dec2[i * 4 + 1], rgb[i * 3 + 1]);
            assert_eq!(dec2[i * 4 + 2], rgb[i * 3 + 2]);
            assert_eq!(dec2[i * 4 + 3], 255);
        }
    }
}

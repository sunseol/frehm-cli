"""Deterministic Hangul compositional bitmap font loader, SHA-256 verifier, and PNG renderer for B04.

Supports all 11,172 modern Hangul syllables (U+AC00..U+D7A3) via deterministic
(choseong 19 x jungseong 21 x jongseong 28) composition plus ASCII digits,
letters, and punctuation — zero OS/system font dependency, 100% bit-identical
on macOS and Linux.
"""

from __future__ import annotations

import hashlib
import json
import struct
import unicodedata
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class FontVerificationError(Exception):
    """Raised when a B04 font asset is missing, malformed, or fails SHA-256 verification."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message


# 19 Choseong (initial consonants), 21 Jungseong (medial vowels), 28 Jongseong (final consonants, 0=none)
CHOSEONG = (
    "ㄱ", "ㄲ", "ㄴ", "ㄷ", "ㄸ", "ㄹ", "ㅁ", "ㅂ", "ㅃ", "ㅅ",
    "ㅆ", "ㅇ", "ㅈ", "ㅉ", "ㅊ", "ㅋ", "ㅌ", "ㅍ", "ㅎ",
)
JUNGSEONG = (
    "ㅏ", "ㅐ", "ㅑ", "ㅒ", "ㅓ", "ㅔ", "ㅕ", "ㅖ", "ㅗ", "ㅘ",
    "ㅙ", "ㅚ", "ㅛ", "ㅜ", "ㅝ", "ㅞ", "ㅟ", "ㅠ", "ㅡ", "ㅢ", "ㅣ",
)
JONGSEONG = (
    "", "ㄱ", "ㄲ", "ㄳ", "ㄴ", "ㄵ", "ㄶ", "ㄷ", "ㄹ", "ㄺ",
    "ㄻ", "ㄼ", "ㄽ", "ㄾ", "ㄿ", "ㅀ", "ㅁ", "ㅂ", "ㅄ", "ㅅ",
    "ㅆ", "ㅇ", "ㅈ", "ㅊ", "ㅋ", "ㅌ", "ㅍ", "ㅎ",
)


@dataclass(frozen=True)
class LoadedB04Font:
    font_id: str
    family: str
    style: str
    cell_width: int
    cell_height: int
    sha256: str
    path: Path
    stroke_mode: str
    jamo_glyphs: dict[str, tuple[str, ...]]
    ascii_glyphs: dict[str, tuple[str, ...]]
    horizontal_vowels: frozenset[str]
    combined_vowels: frozenset[str]


def sha256_font_file(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def load_b04_font(font_path: Path, *, expected_sha256: str | None = None) -> LoadedB04Font:
    """Load and SHA-256 verify a B04 deterministic font JSON asset."""
    p = Path(font_path)
    if not p.is_file():
        raise FontVerificationError("E_FONT_FILE_MISSING", f"Font asset not found: {p}")
    actual_sha = sha256_font_file(p)
    if expected_sha256 is not None and actual_sha != expected_sha256.lower():
        raise FontVerificationError(
            "E_FONT_HASH_MISMATCH",
            f"Font SHA-256 mismatch for {p}: expected {expected_sha256}, observed {actual_sha}",
        )
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception as exc:
        raise FontVerificationError("E_FONT_PARSE_ERROR", f"Malformed font JSON {p}: {exc}") from exc

    if raw.get("format") != "veb-hangul-bitmap-v1":
        raise FontVerificationError("E_FONT_FORMAT_INVALID", f"Unsupported font format: {raw.get('format')}")

    jamo = {k: tuple(v) for k, v in raw["jamo_glyphs"].items()}
    asc = {k: tuple(v) for k, v in raw["ascii_glyphs"].items()}
    return LoadedB04Font(
        font_id=str(raw["font_id"]),
        family=str(raw["family"]),
        style=str(raw["style"]),
        cell_width=int(raw["cell_width"]),
        cell_height=int(raw["cell_height"]),
        sha256=actual_sha,
        path=p.resolve(),
        stroke_mode=str(raw.get("stroke_mode", "gothic")),
        jamo_glyphs=jamo,
        ascii_glyphs=asc,
        horizontal_vowels=frozenset(raw.get("horizontal_vowels", ["ㅗ", "ㅛ", "ㅜ", "ㅠ", "ㅡ"])),
        combined_vowels=frozenset(raw.get("combined_vowels", ["ㅘ", "ㅙ", "ㅚ", "ㅝ", "ㅞ", "ㅟ", "ㅢ"])),
    )


def _blit_subglyph(
    grid: list[bytearray],
    sub: tuple[str, ...],
    dst_x: int,
    dst_y: int,
    dst_w: int,
    dst_h: int,
) -> None:
    src_h = len(sub)
    src_w = len(sub[0]) if src_h else 0
    if src_h == 0 or src_w == 0 or dst_w <= 0 or dst_h <= 0:
        return
    grid_h = len(grid)
    grid_w = len(grid[0])
    for dy in range(dst_h):
        sy = (dy * src_h) // dst_h
        gy = dst_y + dy
        if gy < 0 or gy >= grid_h:
            continue
        row_s = sub[sy]
        row_g = grid[gy]
        for dx in range(dst_w):
            sx = (dx * src_w) // dst_w
            gx = dst_x + dx
            if 0 <= gx < grid_w and row_s[sx] == "1":
                row_g[gx] = 1


def _apply_style_transform(grid: list[bytearray], stroke_mode: str) -> list[bytearray]:
    """Apply deterministic style transform (gothic clean vs serif_alt bold+italic+serifs)."""
    h = len(grid)
    w = len(grid[0])
    if stroke_mode == "gothic":
        return grid
    if stroke_mode == "serif_alt":
        # Distinct typographic profile for M13 font-substitution testing:
        # horizontal shear (italic lean) + 1px dilation + top/bottom serif ticks
        out = [bytearray(w) for _ in range(h)]
        for y in range(h):
            shear = 1 if y < h // 3 else (-1 if y >= (2 * h) // 3 else 0)
            for x in range(w):
                if grid[y][x]:
                    nx = x + shear
                    if 0 <= nx < w:
                        out[y][nx] = 1
                    if 0 <= nx + 1 < w:
                        out[y][nx + 1] = 1
                    if y + 1 < h and 0 <= nx < w:
                        out[y + 1][nx] = 1
        # Add serif bars at top & bottom corners of active vertical stems
        for x in range(1, w - 1):
            if out[1][x] or out[2][x]:
                out[0][x - 1] = 1
                out[0][x] = 1
                out[0][x + 1] = 1
            if out[h - 2][x] or out[h - 3][x]:
                out[h - 1][x - 1] = 1
                out[h - 1][x] = 1
                out[h - 1][x + 1] = 1
        return out
    return grid


def render_char_bitmap(ch: str, font: LoadedB04Font) -> tuple[bytes, int, int]:
    """Render one Unicode character into a (cell_width x cell_height) binary mask (bytes of 0/1)."""
    w, h = font.cell_width, font.cell_height
    grid = [bytearray(w) for _ in range(h)]
    code = ord(ch)

    if 0xAC00 <= code <= 0xD7A3:
        s_idx = code - 0xAC00
        cho_i = s_idx // 588
        jung_i = (s_idx % 588) // 28
        jong_i = s_idx % 28

        cho = CHOSEONG[cho_i]
        jung = JUNGSEONG[jung_i]
        jong = JONGSEONG[jong_i]
        has_jong = jong != ""

        g_cho = font.jamo_glyphs.get(cho, font.jamo_glyphs["ㅇ"])
        g_jung = font.jamo_glyphs.get(jung, font.jamo_glyphs["ㅏ"])
        g_jong = font.jamo_glyphs.get(jong) if has_jong else None

        if jung in font.horizontal_vowels:
            # Top choseong, middle horizontal vowel, optional bottom jongseong
            if has_jong:
                _blit_subglyph(grid, g_cho, 3, 1, 10, 5)
                _blit_subglyph(grid, g_jung, 1, 6, 14, 4)
                assert g_jong is not None
                _blit_subglyph(grid, g_jong, 3, 10, 10, 5)
            else:
                _blit_subglyph(grid, g_cho, 2, 1, 12, 7)
                _blit_subglyph(grid, g_jung, 1, 9, 14, 6)
        elif jung in font.combined_vowels:
            # Top-left choseong, L-shaped combined vowel around right/bottom, optional jongseong
            if has_jong:
                _blit_subglyph(grid, g_cho, 1, 1, 7, 5)
                _blit_subglyph(grid, g_jung, 1, 1, 14, 9)
                assert g_jong is not None
                _blit_subglyph(grid, g_jong, 3, 10, 10, 5)
            else:
                _blit_subglyph(grid, g_cho, 1, 1, 8, 7)
                _blit_subglyph(grid, g_jung, 1, 1, 14, 14)
        else:
            # Left choseong, right vertical vowel, optional bottom jongseong
            if has_jong:
                _blit_subglyph(grid, g_cho, 1, 1, 8, 8)
                _blit_subglyph(grid, g_jung, 10, 1, 5, 9)
                assert g_jong is not None
                _blit_subglyph(grid, g_jong, 3, 10, 10, 5)
            else:
                _blit_subglyph(grid, g_cho, 1, 2, 8, 12)
                _blit_subglyph(grid, g_jung, 10, 1, 5, 14)
    elif ch in font.ascii_glyphs:
        sub = font.ascii_glyphs[ch]
        _blit_subglyph(grid, sub, 2, 2, w - 4, h - 4)
    elif ch in font.jamo_glyphs:
        _blit_subglyph(grid, font.jamo_glyphs[ch], 2, 2, w - 4, h - 4)
    elif ch == " ":
        pass
    else:
        # Unknown character deterministic tofu box (never silently identical to space)
        for y in range(2, h - 2):
            grid[y][2] = 1
            grid[y][w - 3] = 1
        for x in range(2, w - 2):
            grid[2][x] = 1
            grid[h - 3][x] = 1

    styled = _apply_style_transform(grid, font.stroke_mode)
    return b"".join(bytes(r) for r in styled), w, h


@dataclass(frozen=True)
class RenderedCharSlot:
    char_index: int
    char: str
    x: int
    y: int
    w: int
    h: int
    mask: bytes  # w * h bytes of 0/1


@dataclass(frozen=True)
class RenderedTextLayout:
    text_nfc: str
    origin_x: int
    origin_y: int
    width: int
    height: int
    tight_bbox: tuple[int, int, int, int]  # (x, y, w, h) in canvas coordinates
    mask: bytes  # width * height bytes of 0/1
    char_slots: tuple[RenderedCharSlot, ...]


def render_subtitle_layout(
    text: str,
    font: LoadedB04Font,
    *,
    origin_x: int,
    origin_y: int,
    scale: int = 1,
    char_spacing: int = 2,
    line_spacing: int = 4,
    normalization: str = "NFC",
) -> RenderedTextLayout:
    """Deterministically rasterize normalized multi-line Korean subtitle into binary mask and per-char slots."""
    norm_text = unicodedata.normalize(normalization, text)
    lines = norm_text.split("\n")
    cw = font.cell_width * scale
    ch_h = font.cell_height * scale
    advance_x = cw + char_spacing
    advance_y = ch_h + line_spacing

    max_cols = max((len(ln) for ln in lines), default=1)
    total_w = max(1, max_cols * advance_x - char_spacing)
    total_h = max(1, len(lines) * advance_y - line_spacing)
    canvas = bytearray(total_w * total_h)

    slots: list[RenderedCharSlot] = []
    global_char_idx = 0
    min_x, min_y = total_w, total_h
    max_x, max_y = -1, -1

    for line_i, line in enumerate(lines):
        ly = line_i * advance_y
        for col_i, ch in enumerate(line):
            lx = col_i * advance_x
            base_mask, bw, bh = render_char_bitmap(ch, font)
            slot_mask = bytearray(cw * ch_h)
            for sy in range(bh):
                for sx in range(bw):
                    if base_mask[sy * bw + sx]:
                        for py in range(scale):
                            dy = sy * scale + py
                            cy = ly + dy
                            for px in range(scale):
                                dx = sx * scale + px
                                cx = lx + dx
                                slot_mask[dy * cw + dx] = 1
                                canvas[cy * total_w + cx] = 1
                                if cx < min_x:
                                    min_x = cx
                                if cy < min_y:
                                    min_y = cy
                                if cx > max_x:
                                    max_x = cx
                                if cy > max_y:
                                    max_y = cy
            slots.append(
                RenderedCharSlot(
                    char_index=global_char_idx,
                    char=ch,
                    x=origin_x + lx,
                    y=origin_y + ly,
                    w=cw,
                    h=ch_h,
                    mask=bytes(slot_mask),
                )
            )
            global_char_idx += 1

    if max_x >= min_x and max_y >= min_y:
        tight = (origin_x + min_x, origin_y + min_y, max_x - min_x + 1, max_y - min_y + 1)
    else:
        tight = (origin_x, origin_y, total_w, total_h)

    return RenderedTextLayout(
        text_nfc=norm_text,
        origin_x=origin_x,
        origin_y=origin_y,
        width=total_w,
        height=total_h,
        tight_bbox=tight,
        mask=bytes(canvas),
        char_slots=tuple(slots),
    )


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(tag + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)


def write_rgba_png(path: Path, width: int, height: int, rgba_bytes: bytes) -> None:
    """Write a standards-compliant 8-bit RGBA PNG using only Python stdlib (zlib + struct)."""
    expected = width * height * 4
    if len(rgba_bytes) != expected:
        raise ValueError(f"RGBA buffer length {len(rgba_bytes)} != {expected}")
    stride = width * 4
    raw_rows = bytearray()
    for y in range(height):
        raw_rows.append(0)  # PNG filter type 0 (None)
        raw_rows.extend(rgba_bytes[y * stride : (y + 1) * stride])
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    idat = zlib.compress(bytes(raw_rows), level=6)
    png = (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )
    Path(path).write_bytes(png)


def render_overlay_frame_rgba(
    *,
    width: int,
    height: int,
    layouts: list[tuple[RenderedTextLayout, tuple[int, int, int]]],
) -> bytes:
    """Composite one or more subtitle layouts onto a transparent RGBA canvas of (width x height)."""
    rgba = bytearray(width * height * 4)
    for layout, (r, g, b) in layouts:
        ox, oy = layout.origin_x, layout.origin_y
        lw, lh = layout.width, layout.height
        mask = layout.mask
        for ly in range(lh):
            cy = oy + ly
            if cy < 0 or cy >= height:
                continue
            m_row = ly * lw
            c_row = cy * width
            for lx in range(lw):
                if mask[m_row + lx]:
                    cx = ox + lx
                    if 0 <= cx < width:
                        off = (c_row + cx) * 4
                        rgba[off] = r
                        rgba[off + 1] = g
                        rgba[off + 2] = b
                        rgba[off + 3] = 255
    return bytes(rgba)

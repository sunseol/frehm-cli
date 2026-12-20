"""Engine-own deterministic Hangul + English text renderer: wrap, align, scale, stroke, and backdrop box (no FFmpeg)."""

from __future__ import annotations

import hashlib
import json
import unicodedata
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import numpy as np

from frehm.core.spatial import resize_bilinear
from frehm.errors import FrehmError

DEFAULT_FONT_PATH = Path(__file__).resolve().parents[1] / "assets" / "frehm_hangul_sans_v1.json"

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
class FrehmFont:
    font_id: str
    family: str
    cell_width: int
    cell_height: int
    ascii_width: int
    sha256: str
    path: Path
    jamo_glyphs: dict[str, tuple[str, ...]]
    ascii_glyphs: dict[str, tuple[str, ...]]
    horizontal_vowels: frozenset[str]
    combined_vowels: frozenset[str]


@lru_cache(maxsize=8)
def load_frehm_font(font_path: Path | None = None) -> FrehmFont:
    p = Path(font_path) if font_path is not None else DEFAULT_FONT_PATH
    if not p.is_file():
        raise FrehmError("FREHM_E_MEDIA_MISSING", f"Frehm font asset missing: {p}")
    raw_bytes = p.read_bytes()
    sha = hashlib.sha256(raw_bytes).hexdigest()
    raw = json.loads(raw_bytes.decode("utf-8"))
    if raw.get("format") not in ("frehm-sans-bitmap-v1", "veb-hangul-bitmap-v1"):
        raise FrehmError("FREHM_E_SCHEMA_INVALID", f"Unsupported font format: {raw.get('format')}")
    return FrehmFont(
        font_id=str(raw["font_id"]),
        family=str(raw["family"]),
        cell_width=int(raw["cell_width"]),
        cell_height=int(raw["cell_height"]),
        ascii_width=int(raw.get("ascii_width", raw["cell_width"])),
        sha256=sha,
        path=p.resolve(),
        jamo_glyphs={k: tuple(v) for k, v in raw["jamo_glyphs"].items()},
        ascii_glyphs={k: tuple(v) for k, v in raw["ascii_glyphs"].items()},
        horizontal_vowels=frozenset(raw["horizontal_vowels"]),
        combined_vowels=frozenset(raw["combined_vowels"]),
    )


@lru_cache(maxsize=512)
def _grid_from_rows(rows: tuple[str, ...]) -> np.ndarray:
    h = len(rows)
    w = len(rows[0]) if h else 0
    arr = np.zeros((h, w), dtype=np.uint8)
    for y, row in enumerate(rows):
        for x, ch in enumerate(row):
            if ch not in (".", "0", " "):
                arr[y, x] = 1
    return arr


def _blit_scaled_binary(dst: np.ndarray, src: np.ndarray, dx: int, dy: int, dw: int, dh: int) -> None:
    sh, sw = src.shape
    if sh == 0 or sw == 0 or dw <= 0 or dh <= 0:
        return
    ys = (np.arange(dh) * sh) // dh
    xs = (np.arange(dw) * sw) // dw
    patch = src[ys[:, None], xs[None, :]]
    dst[dy : dy + dh, dx : dx + dw] |= patch


def _render_char_mask(ch: str, font: FrehmFont) -> np.ndarray:
    """Render a single Unicode character (Hangul syllable, Jamo, or ASCII) into a 0/1 uint8 mask."""
    code = ord(ch)
    cw, ch_h = font.cell_width, font.cell_height
    if 0xAC00 <= code <= 0xD7A3:
        s_idx = code - 0xAC00
        cho = CHOSEONG[s_idx // 588]
        jung = JUNGSEONG[(s_idx % 588) // 28]
        jong = JONGSEONG[s_idx % 28]
        has_jong = bool(jong)
        canvas = np.zeros((ch_h, cw), dtype=np.uint8)

        g_cho = _grid_from_rows(font.jamo_glyphs[cho])
        g_jung = _grid_from_rows(font.jamo_glyphs[jung])

        if jung in font.horizontal_vowels:
            if has_jong:
                _blit_scaled_binary(canvas, g_cho, 3, 1, max(1, cw - 6), 5)
                _blit_scaled_binary(canvas, g_jung, 1, 6, max(1, cw - 2), 4)
            else:
                _blit_scaled_binary(canvas, g_cho, 2, 1, max(1, cw - 4), 7)
                _blit_scaled_binary(canvas, g_jung, 1, 9, max(1, cw - 2), 6)
        elif jung in font.combined_vowels:
            if has_jong:
                _blit_scaled_binary(canvas, g_cho, 1, 1, 7, 5)
                _blit_scaled_binary(canvas, g_jung, 1, 1, max(1, cw - 2), 9)
            else:
                _blit_scaled_binary(canvas, g_cho, 1, 1, 8, 7)
                _blit_scaled_binary(canvas, g_jung, 1, 1, max(1, cw - 2), max(1, ch_h - 2))
        else:
            if has_jong:
                _blit_scaled_binary(canvas, g_cho, 1, 1, 8, 8)
                _blit_scaled_binary(canvas, g_jung, 10, 1, max(1, cw - 11), 9)
            else:
                _blit_scaled_binary(canvas, g_cho, 1, 2, 8, max(1, ch_h - 4))
                _blit_scaled_binary(canvas, g_jung, 10, 1, max(1, cw - 11), max(1, ch_h - 2))

        if has_jong:
            g_jong = _grid_from_rows(font.jamo_glyphs[jong])
            _blit_scaled_binary(canvas, g_jong, 3, 10, max(1, cw - 6), 5)
        return canvas

    if ch in font.jamo_glyphs:
        raw_j = _grid_from_rows(font.jamo_glyphs[ch])
        if raw_j.shape == (ch_h, cw):
            return raw_j
        canvas = np.zeros((ch_h, cw), dtype=np.uint8)
        _blit_scaled_binary(canvas, raw_j, 2, 2, max(1, cw - 4), max(1, ch_h - 4))
        return canvas
    if ch in font.ascii_glyphs:
        raw_a = _grid_from_rows(font.ascii_glyphs[ch])
        if raw_a.shape[0] == ch_h:
            return raw_a
        aw = font.ascii_width
        canvas = np.zeros((ch_h, aw), dtype=np.uint8)
        _blit_scaled_binary(canvas, raw_a, 2, 2, max(1, aw - 4), max(1, ch_h - 4))
        return canvas
    if ch == " ":
        return np.zeros((ch_h, font.ascii_width), dtype=np.uint8)
    if ch in ("·", "•", "・"):
        dot = np.zeros((ch_h, font.ascii_width), dtype=np.uint8)
        cy = ch_h // 2
        cx = font.ascii_width // 2
        dot[cy - 1 : cy + 2, cx - 1 : cx + 2] = 1
        return dot
    if ch.upper() in font.ascii_glyphs:
        return _grid_from_rows(font.ascii_glyphs[ch.upper()])
    # Fallback tofu outline box for unsupported rare symbols
    box = np.zeros((ch_h, font.ascii_width), dtype=np.uint8)
    box[2 : ch_h - 2, 1] = 1
    box[2 : ch_h - 2, font.ascii_width - 2] = 1
    box[2, 1 : font.ascii_width - 1] = 1
    box[ch_h - 3, 1 : font.ascii_width - 1] = 1
    return box


def _scale_mask(mask: np.ndarray, font_size: int, base_h: int) -> np.ndarray:
    if font_size == base_h:
        return mask
    sh, sw = mask.shape
    th = max(8, int(font_size))
    tw = max(4, int(round(sw * (th / float(base_h)))))
    if th % sh == 0 and tw % sw == 0:
        # Crisp integer pixel repeat
        return np.repeat(np.repeat(mask, th // sh, axis=0), tw // sw, axis=1)
    # Smooth anti-aliased scaling via bilinear on 0/255 mask then threshold
    rgb_like = (mask * 255)[:, :, None]
    resized = resize_bilinear(rgb_like, tw, th)[:, :, 0]
    return (resized >= 112).astype(np.uint8)


@lru_cache(maxsize=4096)
def _scaled_glyph_cached(ch: str, font_path_str: str, font_sha: str, font_size: int) -> np.ndarray:
    _ = font_sha
    font = load_frehm_font(Path(font_path_str))
    return _scale_mask(_render_char_mask(ch, font), font_size, font.cell_height)


def _measure_char_width(ch: str, font: FrehmFont, font_size: int) -> int:
    code = ord(ch)
    base_w = font.cell_width if (0xAC00 <= code <= 0xD7A3 or ch in font.jamo_glyphs) else font.ascii_width
    if font_size == font.cell_height:
        return base_w
    return max(4, int(round(base_w * (font_size / float(font.cell_height)))))


def _wrap_text(
    text: str,
    font: FrehmFont,
    *,
    font_size: int,
    char_spacing: int,
    max_width: int | None,
) -> list[str]:
    norm = unicodedata.normalize("NFC", text)
    raw_lines = norm.split("\n")
    if max_width is None or max_width <= 0:
        return raw_lines

    wrapped: list[str] = []
    for raw_line in raw_lines:
        if not raw_line:
            wrapped.append("")
            continue
        words = raw_line.split(" ")
        cur = ""
        cur_w = 0
        space_w = _measure_char_width(" ", font, font_size) + char_spacing
        for word in words:
            w_px = sum(_measure_char_width(c, font, font_size) + char_spacing for c in word) - (char_spacing if word else 0)
            if cur and cur_w + space_w + w_px <= max_width:
                cur = cur + " " + word
                cur_w += space_w + w_px
            elif not cur and w_px <= max_width:
                cur = word
                cur_w = w_px
            else:
                if cur:
                    wrapped.append(cur)
                    cur = ""
                    cur_w = 0
                # Character-level wrap for long words / Korean runs without spaces
                if w_px <= max_width:
                    cur = word
                    cur_w = w_px
                else:
                    for ch in word:
                        cw = _measure_char_width(ch, font, font_size)
                        add = cw + (char_spacing if cur else 0)
                        if cur and cur_w + add > max_width:
                            wrapped.append(cur)
                            cur = ch
                            cur_w = cw
                        else:
                            cur += ch
                            cur_w += add
        if cur:
            wrapped.append(cur)
    return wrapped or [""]


def _dilate_mask(mask: np.ndarray, radius: int) -> np.ndarray:
    if radius <= 0:
        return np.zeros_like(mask)
    h, w = mask.shape
    out = np.zeros_like(mask)
    for dy in range(-radius, radius + 1):
        for dx in range(-radius, radius + 1):
            if dx * dx + dy * dy > radius * radius + 1:
                continue
            y0_s = max(0, -dy)
            y1_s = min(h, h - dy)
            x0_s = max(0, -dx)
            x1_s = min(w, w - dx)
            y0_d = max(0, dy)
            y1_d = y0_d + (y1_s - y0_s)
            x0_d = max(0, dx)
            x1_d = x0_d + (x1_s - x0_s)
            if y1_s > y0_s and x1_s > x0_s:
                out[y0_d:y1_d, x0_d:x1_d] |= mask[y0_s:y1_s, x0_s:x1_s]
    return out


def render_text_rgba(
    text: str,
    *,
    font_size: int = 24,
    max_width: int | None = None,
    align: str = "left",
    fg_rgb: tuple[int, int, int] = (255, 255, 255),
    bg_rgba: tuple[int, int, int, int] | None = None,
    stroke_px: int = 0,
    stroke_rgb: tuple[int, int, int] = (0, 0, 0),
    char_spacing: int = 2,
    line_spacing: int = 6,
    pad_x: int = 10,
    pad_y: int = 6,
    font_path: Path | None = None,
) -> np.ndarray:
    """Render Hangul/English text into an RGBA uint8 numpy array with wrap, alignment, stroke, and optional backdrop."""
    font = load_frehm_font(font_path)
    eff_pad_x = pad_x if bg_rgba is not None else max(0, stroke_px)
    eff_pad_y = pad_y if bg_rgba is not None else max(0, stroke_px)
    inner_max_w = (max(16, max_width - 2 * eff_pad_x)) if max_width is not None else None
    lines = _wrap_text(text, font, font_size=font_size, char_spacing=char_spacing, max_width=inner_max_w)

    line_bitmaps: list[np.ndarray] = []
    max_line_w = 1
    for line in lines:
        if not line:
            line_bitmaps.append(np.zeros((font_size, 1), dtype=np.uint8))
            continue
        font_path_str = str(font.path)
        font_sha = font.sha256
        glyphs = [_scaled_glyph_cached(ch, font_path_str, font_sha, font_size) for ch in line]
        lw = sum(g.shape[1] for g in glyphs) + char_spacing * max(0, len(glyphs) - 1)
        lh = max(g.shape[0] for g in glyphs)
        lm = np.zeros((lh, max(1, lw)), dtype=np.uint8)
        cx = 0
        for g in glyphs:
            lm[: g.shape[0], cx : cx + g.shape[1]] |= g
            cx += g.shape[1] + char_spacing
        line_bitmaps.append(lm)
        if lw > max_line_w:
            max_line_w = lw

    content_w = max_line_w
    content_h = sum(b.shape[0] for b in line_bitmaps) + line_spacing * max(0, len(line_bitmaps) - 1)
    total_w = max(1, content_w + 2 * eff_pad_x)
    total_h = max(1, content_h + 2 * eff_pad_y)

    fg_mask = np.zeros((total_h, total_w), dtype=np.uint8)
    cy = eff_pad_y
    for bm in line_bitmaps:
        bh, bw = bm.shape
        if align == "center":
            ox = eff_pad_x + (content_w - bw) // 2
        elif align == "right":
            ox = eff_pad_x + (content_w - bw)
        else:
            ox = eff_pad_x
        fg_mask[cy : cy + bh, ox : ox + bw] |= bm
        cy += bh + line_spacing

    rgba = np.zeros((total_h, total_w, 4), dtype=np.uint8)
    if bg_rgba is not None and bg_rgba[3] > 0:
        rgba[:, :, 0] = bg_rgba[0]
        rgba[:, :, 1] = bg_rgba[1]
        rgba[:, :, 2] = bg_rgba[2]
        rgba[:, :, 3] = bg_rgba[3]

    if stroke_px > 0:
        dil = _dilate_mask(fg_mask, stroke_px)
        stroke_only = (dil > 0) & (fg_mask == 0)
        rgba[stroke_only, 0] = stroke_rgb[0]
        rgba[stroke_only, 1] = stroke_rgb[1]
        rgba[stroke_only, 2] = stroke_rgb[2]
        rgba[stroke_only, 3] = 255

    fg_bool = fg_mask > 0
    rgba[fg_bool, 0] = fg_rgb[0]
    rgba[fg_bool, 1] = fg_rgb[1]
    rgba[fg_bool, 2] = fg_rgb[2]
    rgba[fg_bool, 3] = 255
    return rgba

"""Independent B05 10-layer compositing oracle (Porter-Duff Source-Over + BT.709 limited-range YUV)."""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from typing import Any

from veb.contracts.b05 import B05LayerSpec, B05ScenarioPlan, resolve_anchor_top_left
from veb.fixtures.frame_id import round_rational_ticks


def rgb_to_bt709_tv_yuv(r: float, g: float, b: float) -> tuple[float, float, float]:
    """Exact ITU-R BT.709 limited-range (TV: Y in [16..235], U/V in [16..240]) conversion."""
    y = 16.0 + (219.0 / 255.0) * (0.2126 * r + 0.7152 * g + 0.0722 * b)
    u = 128.0 + (224.0 / 255.0) * (-0.114572 * r - 0.385428 * g + 0.5 * b)
    v = 128.0 + (224.0 / 255.0) * (0.5 * r - 0.454153 * g - 0.045847 * b)
    return y, u, v


def blend_source_over_rgb(
    bg_rgb: tuple[int, int, int],
    fg_rgba: tuple[int, int, int, int],
) -> tuple[int, int, int]:
    """Exact 8-bit Porter-Duff Source-Over alpha compositing in RGB space."""
    a = fg_rgba[3]
    inv = 255 - a
    r = (fg_rgba[0] * a + bg_rgb[0] * inv + 127) // 255
    g = (fg_rgba[1] * a + bg_rgb[1] * inv + 127) // 255
    b = (fg_rgba[2] * a + bg_rgb[2] * inv + 127) // 255
    return r, g, b


@dataclass(frozen=True)
class B05ResolvedLayer:
    layer: B05LayerSpec
    x0: int
    y0: int
    x1: int
    y1: int
    order_index: int


@dataclass(frozen=True)
class B05OverlapRegion:
    bottom_id: str
    top_id: str
    box: tuple[int, int, int, int]  # (x0, y0, w, h)
    start_frame: int
    end_frame: int
    expected_rgb: tuple[int, int, int]
    swapped_rgb: tuple[int, int, int]


@dataclass(frozen=True)
class B05StreamOracle:
    width: int
    height: int
    fps: Fraction
    frame_count: int
    bg_rgb: tuple[int, int, int]
    bg_yuv: tuple[float, float, float]
    codec: str
    pixel_format: str
    color_primaries: str
    color_trc: str
    colorspace: str
    color_range: str
    sar: str
    audio: bool
    expected_video_stream_count: int
    allow_attached_pic: bool
    pts_origin: int
    pts_rounding: str
    pts_tolerance_ticks: int
    end_time_tolerance_ticks: int
    max_patch_yuv_delta: float
    max_outside_yuv_delta: float
    position_tolerance_px: int
    layers: tuple[B05ResolvedLayer, ...]
    overlap_pairs: tuple[B05OverlapRegion, ...]
    outside_boxes: tuple[tuple[int, int, int, int], ...]

    def expected_pts_at(self, frame_idx: int, output_tb: Fraction) -> int:
        exact = Fraction(self.pts_origin) + (Fraction(frame_idx) / self.fps) / output_tb
        return round_rational_ticks(exact, self.pts_rounding)

    def expected_end_ticks(self, output_tb: Fraction) -> int:
        exact = Fraction(self.pts_origin) + (Fraction(self.frame_count) / self.fps) / output_tb
        return round_rational_ticks(exact, self.pts_rounding)

    def expected_rgb_at_point(self, frame_idx: int, px: int, py: int) -> tuple[int, int, int]:
        rgb = self.bg_rgb
        for rl in self.layers:
            if rl.layer.start_frame <= frame_idx < rl.layer.end_frame:
                if rl.x0 <= px < rl.x1 and rl.y0 <= py < rl.y1:
                    rgb = blend_source_over_rgb(rgb, rl.layer.rgba)
        return rgb

    def expected_yuv_at_point(self, frame_idx: int, px: int, py: int) -> tuple[float, float, float]:
        r, g, b = self.expected_rgb_at_point(frame_idx, px, py)
        return rgb_to_bt709_tv_yuv(r, g, b)

    def expected_yuv_without_layer(
        self, frame_idx: int, excluded_layer_id: str, px: int, py: int
    ) -> tuple[float, float, float]:
        rgb = self.bg_rgb
        for rl in self.layers:
            if rl.layer.id == excluded_layer_id:
                continue
            if rl.layer.start_frame <= frame_idx < rl.layer.end_frame:
                if rl.x0 <= px < rl.x1 and rl.y0 <= py < rl.y1:
                    rgb = blend_source_over_rgb(rgb, rl.layer.rgba)
        return rgb_to_bt709_tv_yuv(*rgb)

    def active_layers_at(self, frame_idx: int) -> tuple[B05ResolvedLayer, ...]:
        return tuple(rl for rl in self.layers if rl.layer.start_frame <= frame_idx < rl.layer.end_frame)


def _intersect_rects(a: B05ResolvedLayer, b: B05ResolvedLayer) -> tuple[int, int, int, int] | None:
    x0 = max(a.x0, b.x0)
    y0 = max(a.y0, b.y0)
    x1 = min(a.x1, b.x1)
    y1 = min(a.y1, b.y1)
    if x1 - x0 >= 8 and y1 - y0 >= 8:
        return (x0, y0, x1 - x0, y1 - y0)
    return None


def compute_b05_oracle(plan: B05ScenarioPlan) -> B05StreamOracle:
    """Independently compute z-sorted layer rects, overlaps, expected/swapped colors, and pure-background outside boxes."""
    sorted_specs = sorted(plan.composite_op.layers, key=lambda ly: (ly.z_index, ly.id))
    resolved: list[B05ResolvedLayer] = []
    for idx, ly in enumerate(sorted_specs):
        x0, y0 = resolve_anchor_top_left(ly.anchor, ly.x, ly.y, ly.width, ly.height)
        resolved.append(B05ResolvedLayer(layer=ly, x0=x0, y0=y0, x1=x0 + ly.width, y1=y0 + ly.height, order_index=idx))

    # Find pairwise overlapping regions
    overlaps: list[B05OverlapRegion] = []
    for i in range(len(resolved)):
        for j in range(i + 1, len(resolved)):
            bot, top = resolved[i], resolved[j]
            rect = _intersect_rects(bot, top)
            sf = max(bot.layer.start_frame, top.layer.start_frame)
            ef = min(bot.layer.end_frame, top.layer.end_frame)
            if rect is not None and sf < ef:
                exp_rgb = blend_source_over_rgb(blend_source_over_rgb(plan.input.bg_rgb, bot.layer.rgba), top.layer.rgba)
                swap_rgb = blend_source_over_rgb(blend_source_over_rgb(plan.input.bg_rgb, top.layer.rgba), bot.layer.rgba)
                overlaps.append(
                    B05OverlapRegion(
                        bottom_id=bot.layer.id,
                        top_id=top.layer.id,
                        box=rect,
                        start_frame=sf,
                        end_frame=ef,
                        expected_rgb=exp_rgb,
                        swapped_rgb=swap_rgb,
                    )
                )

    # Find guaranteed outside-all-layers pure background boxes (avoid top 8px safety margin)
    w, h = plan.input.width, plan.input.height
    outside_boxes: list[tuple[int, int, int, int]] = []
    candidates = [
        (8, h - 32, 48, 24),
        (w - 56, 12, 48, 24),
        (w - 56, h - 32, 48, 24),
        (8, 12, 48, 24),
    ]
    for bx, by, bw, bh in candidates:
        if bx < 0 or by < 0 or bx + bw > w or by + bh > h:
            continue
        touches_any = any(
            not (bx + bw <= rl.x0 or bx >= rl.x1 or by + bh <= rl.y0 or by >= rl.y1)
            for rl in resolved
        )
        if not touches_any:
            outside_boxes.append((bx, by, bw, bh))

    return B05StreamOracle(
        width=w,
        height=h,
        fps=plan.input.fps,
        frame_count=plan.input.frames,
        bg_rgb=plan.input.bg_rgb,
        bg_yuv=rgb_to_bt709_tv_yuv(*plan.input.bg_rgb),
        codec=plan.output.codec,
        pixel_format=plan.output.pixel_format,
        color_primaries=plan.output.color_primaries,
        color_trc=plan.output.color_trc,
        colorspace=plan.output.colorspace,
        color_range=plan.output.color_range,
        sar=plan.output.sar,
        audio=plan.output.audio,
        expected_video_stream_count=plan.output.video_stream_count,
        allow_attached_pic=plan.output.allow_attached_pic,
        pts_origin=plan.expect.pts_origin,
        pts_rounding=plan.expect.pts_rounding,
        pts_tolerance_ticks=plan.expect.pts_tolerance_ticks,
        end_time_tolerance_ticks=plan.expect.end_time_tolerance_ticks,
        max_patch_yuv_delta=plan.expect.max_patch_yuv_delta,
        max_outside_yuv_delta=plan.expect.max_outside_yuv_delta,
        position_tolerance_px=plan.expect.position_tolerance_px,
        layers=tuple(resolved),
        overlap_pairs=tuple(overlaps),
        outside_boxes=tuple(outside_boxes),
    )

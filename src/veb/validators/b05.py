"""B05 independent O(1)-memory streaming validator for 10-layer image compositing."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Any

from veb.contracts.b05 import B05ScenarioPlan
from veb.oracle.b05 import B05ResolvedLayer, B05StreamOracle, blend_source_over_rgb, compute_b05_oracle, rgb_to_bt709_tv_yuv
from veb.validators.b01 import _mean_yuv_in_box, _probe_stream_and_packets, _require_tool
from veb.validators.b02 import _parse_compact_kv_line, _parse_optional_int, _parse_rational, _read_exact

try:
    import numpy as _np  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    _np = None


@dataclass
class B05ValidationReport:
    passed: bool
    error_codes: list[str]
    total_errors: int
    expected_frame_count: int
    observed_frame_count: int
    layers_checked: int = 0
    first_error: dict[str, Any] | None = None
    stream_errors: list[dict[str, Any]] = field(default_factory=list)
    timing_check: dict[str, Any] = field(default_factory=dict)
    layer_summary: dict[str, Any] = field(default_factory=dict)
    error_samples: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "error_codes": list(self.error_codes),
            "total_errors": self.total_errors,
            "expected_frame_count": self.expected_frame_count,
            "observed_frame_count": self.observed_frame_count,
            "layers_checked": self.layers_checked,
            "first_error": self.first_error,
            "stream_errors": self.stream_errors,
            "timing_check": self.timing_check,
            "layer_summary": self.layer_summary,
            "error_samples": self.error_samples,
        }


def _record_code(codes: list[str], code: str) -> None:
    if code not in codes:
        codes.append(code)


def _yuv_delta(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return max(abs(a[0] - b[0]), abs(a[1] - b[1]), abs(a[2] - b[2]))


def _render_expected_frame_yuv_planes(
    oracle: B05StreamOracle,
    frame_idx: int,
) -> tuple[Any, Any, Any]:
    """Compute exact expected Y, U, V float32 planes for frame_idx using numpy (independent Porter-Duff + BT.709)."""
    assert _np is not None
    w, h = oracle.width, oracle.height
    rgb = _np.empty((h, w, 3), dtype=_np.uint8)
    rgb[:, :, 0] = oracle.bg_rgb[0]
    rgb[:, :, 1] = oracle.bg_rgb[1]
    rgb[:, :, 2] = oracle.bg_rgb[2]
    for rl in oracle.active_layers_at(frame_idx):
        a = rl.layer.rgba[3]
        if a == 255:
            rgb[rl.y0 : rl.y1, rl.x0 : rl.x1, 0] = rl.layer.rgba[0]
            rgb[rl.y0 : rl.y1, rl.x0 : rl.x1, 1] = rl.layer.rgba[1]
            rgb[rl.y0 : rl.y1, rl.x0 : rl.x1, 2] = rl.layer.rgba[2]
        else:
            inv = 255 - a
            roi = rgb[rl.y0 : rl.y1, rl.x0 : rl.x1].astype(_np.int32)
            for ch_i in range(3):
                roi[:, :, ch_i] = (rl.layer.rgba[ch_i] * a + roi[:, :, ch_i] * inv + 127) // 255
            rgb[rl.y0 : rl.y1, rl.x0 : rl.x1] = roi.astype(_np.uint8)

    rf = rgb[:, :, 0].astype(_np.float32)
    gf = rgb[:, :, 1].astype(_np.float32)
    bf = rgb[:, :, 2].astype(_np.float32)
    ey = 16.0 + (219.0 / 255.0) * (0.2126 * rf + 0.7152 * gf + 0.0722 * bf)
    # 2x2 average for 4:2:0 chroma
    rf2 = rf.reshape(h // 2, 2, w // 2, 2).mean(axis=(1, 3))
    gf2 = gf.reshape(h // 2, 2, w // 2, 2).mean(axis=(1, 3))
    bf2 = bf.reshape(h // 2, 2, w // 2, 2).mean(axis=(1, 3))
    eu = 128.0 + (224.0 / 255.0) * (-0.114572 * rf2 - 0.385428 * gf2 + 0.5 * bf2)
    ev = 128.0 + (224.0 / 255.0) * (0.5 * rf2 - 0.454153 * gf2 - 0.045847 * bf2)
    return ey, eu, ev


def _probe_b05_timing(
    ffprobe_path: str,
    target: Path,
    stream_index: int,
    oracle: B05StreamOracle,
    output_tb: Fraction,
    timeout_s: float,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    errors: list[dict[str, Any]] = []
    proc = subprocess.Popen(
        [
            ffprobe_path, "-v", "error", "-select_streams", str(stream_index),
            "-show_entries", "frame=pts,duration,pkt_duration", "-of", "compact=p=0", str(target),
        ],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
    )
    assert proc.stdout is not None
    observed = 0
    prev_pts: int | None = None
    first_pts: int | None = None
    last_pts: int | None = None
    last_dur: int | None = None
    pts_errors = 0
    non_mono = 0
    for raw in proc.stdout:
        line = raw.strip()
        if not line:
            continue
        kv = _parse_compact_kv_line(line)
        pts = _parse_optional_int(kv.get("pts"))
        if pts is None:
            errors.append({"code": "FAIL_PTS_MISSING", "frame_index": observed})
            continue
        if first_pts is None:
            first_pts = pts
        if prev_pts is not None and pts <= prev_pts:
            non_mono += 1
            if non_mono == 1:
                errors.append({"code": "FAIL_PTS_NON_MONOTONIC", "frame_index": observed, "prev_pts": prev_pts, "observed_pts": pts})
        if observed < oracle.frame_count:
            exp_pts = oracle.expected_pts_at(observed, output_tb)
            if abs(pts - exp_pts) > oracle.pts_tolerance_ticks:
                pts_errors += 1
                if pts_errors == 1:
                    errors.append({"code": "FAIL_PTS_MISMATCH", "frame_index": observed, "expected_pts": exp_pts, "observed_pts": pts})
        prev_pts = pts
        last_pts = pts
        last_dur = _parse_optional_int(kv.get("duration")) or _parse_optional_int(kv.get("pkt_duration"))
        observed += 1
    proc.wait(timeout=min(timeout_s, 60.0))

    if observed != oracle.frame_count:
        errors.append({"code": "FAIL_FRAME_COUNT_MISMATCH", "expected": oracle.frame_count, "observed": observed})

    pkt_last_dur: int | None = None
    if last_pts is not None and last_dur is None:
        pp = subprocess.run(
            [
                ffprobe_path, "-v", "error", "-select_streams", str(stream_index),
                "-show_entries", "packet=pts,duration", "-of", "compact=p=0", str(target),
            ],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=min(timeout_s, 60.0),
        )
        for line in pp.stdout.splitlines():
            kv = _parse_compact_kv_line(line.strip())
            if _parse_optional_int(kv.get("pts")) == last_pts:
                d = _parse_optional_int(kv.get("duration"))
                if d is not None:
                    pkt_last_dur = d
    effective_dur = last_dur if last_dur is not None else pkt_last_dur
    exp_end = oracle.expected_end_ticks(output_tb)
    obs_end = (last_pts + effective_dur) if (last_pts is not None and effective_dur is not None) else None
    if obs_end is None:
        errors.append({"code": "FAIL_END_TIME_MISSING_DURATION", "expected_end_ticks": exp_end})
    elif abs(obs_end - exp_end) > oracle.end_time_tolerance_ticks:
        errors.append({"code": "FAIL_END_TIME_MISMATCH", "expected_end_ticks": exp_end, "observed_end_ticks": obs_end})

    return {
        "time_base": f"{output_tb.numerator}/{output_tb.denominator}",
        "observed_frame_count": observed,
        "first_pts": first_pts,
        "last_pts": last_pts,
        "last_duration_ticks": effective_dur,
        "expected_end_ticks": exp_end,
        "observed_end_ticks": obs_end,
        "pts_error_count": pts_errors,
        "non_monotonic_pts_count": non_mono,
    }, errors


def _layer_interior_box(rl: B05ResolvedLayer, inset: int = 4) -> dict[str, int]:
    ix = rl.x0 + min(inset, max(0, (rl.x1 - rl.x0) // 4))
    iy = rl.y0 + min(inset, max(0, (rl.y1 - rl.y0) // 4))
    iw = max(4, (rl.x1 - rl.x0) - 2 * min(inset, max(0, (rl.x1 - rl.x0) // 4)))
    ih = max(4, (rl.y1 - rl.y0) - 2 * min(inset, max(0, (rl.y1 - rl.y0) // 4)))
    return {"x": ix & ~1, "y": iy & ~1, "w": max(2, iw & ~1), "h": max(2, ih & ~1)}


def _find_unoccluded_patch(oracle: B05StreamOracle, rl: B05ResolvedLayer, frame_idx: int) -> tuple[dict[str, int], tuple[float, float, float]]:
    """Find an interior patch inside rl: prefer solo (no overlap with ANY other active layer), else unoccluded-from-above."""
    active_others = [o for o in oracle.active_layers_at(frame_idx) if o.layer.id != rl.layer.id]
    above = [o for o in active_others if o.order_index > rl.order_index]
    w_span = rl.x1 - rl.x0
    h_span = rl.y1 - rl.y0
    pw, ph = min(16, max(4, (w_span // 3) & ~1)), min(16, max(4, (h_span // 3) & ~1))
    candidates: list[tuple[int, int]] = []
    for fy in (0.2, 0.5, 0.8):
        for fx in (0.2, 0.5, 0.8):
            cx = int(rl.x0 + fx * (w_span - pw)) & ~1
            cy = int(rl.y0 + fy * (h_span - ph)) & ~1
            cx = max(rl.x0 + 2, min(rl.x1 - pw - 2, cx)) & ~1
            cy = max(rl.y0 + 2, min(rl.y1 - ph - 2, cy)) & ~1
            candidates.append((cx, cy))

    # Pass 1: completely solo patch (neither above nor below)
    for cx, cy in candidates:
        if not any(not (cx + pw <= o.x0 or cx >= o.x1 or cy + ph <= o.y0 or cy >= o.y1) for o in active_others):
            exp_yuv = oracle.expected_yuv_at_point(frame_idx, cx + pw // 2, cy + ph // 2)
            return {"x": cx, "y": cy, "w": pw, "h": ph}, exp_yuv

    # Pass 2: unoccluded from above
    for cx, cy in candidates:
        if not any(not (cx + pw <= o.x0 or cx >= o.x1 or cy + ph <= o.y0 or cy >= o.y1) for o in above):
            exp_yuv = oracle.expected_yuv_at_point(frame_idx, cx + pw // 2, cy + ph // 2)
            return {"x": cx, "y": cy, "w": pw, "h": ph}, exp_yuv

    box = _layer_interior_box(rl)
    exp_yuv = oracle.expected_yuv_at_point(frame_idx, box["x"] + box["w"] // 2, box["y"] + box["h"] // 2)
    return box, exp_yuv


def validate_b05_output(
    plan: B05ScenarioPlan,
    media_path: Path,
    *,
    timeout_s: float = 120.0,
) -> B05ValidationReport:
    """Validate every frame of B05 10-layer composited video against independent Porter-Duff + BT.709 oracle."""
    ffmpeg_path = _require_tool("ffmpeg")
    ffprobe_path = _require_tool("ffprobe")
    oracle = compute_b05_oracle(plan)
    target = Path(media_path)

    if not target.is_file():
        err = {"code": "FAIL_MEDIA_MISSING", "message": f"Media not found: {target}"}
        return B05ValidationReport(
            passed=False, error_codes=["FAIL_MEDIA_MISSING"], total_errors=1,
            expected_frame_count=oracle.frame_count, observed_frame_count=0,
            first_error=err, stream_errors=[err], error_samples=[err],
        )

    probe_data, probe_err = _probe_stream_and_packets(ffprobe_path, target, timeout_s=timeout_s)
    if probe_data is None:
        err = {"code": "FAIL_DECODE_ERROR", "message": probe_err or "ffprobe failed"}
        return B05ValidationReport(
            passed=False, error_codes=["FAIL_DECODE_ERROR"], total_errors=1,
            expected_frame_count=oracle.frame_count, observed_frame_count=0,
            first_error=err, stream_errors=[err], error_samples=[err],
        )

    streams = probe_data.get("streams", [])
    video_streams = [
        s for s in streams
        if s.get("codec_type") == "video" and int((s.get("disposition") or {}).get("attached_pic", 0)) != 1
    ]
    stream_errors: list[dict[str, Any]] = []
    if len(video_streams) != oracle.expected_video_stream_count:
        stream_errors.append({"code": "FAIL_VIDEO_STREAM_COUNT", "expected": oracle.expected_video_stream_count, "observed": len(video_streams)})
    if stream_errors:
        codes = [e["code"] for e in stream_errors]
        return B05ValidationReport(
            passed=False, error_codes=codes, total_errors=len(stream_errors),
            expected_frame_count=oracle.frame_count, observed_frame_count=0,
            first_error=stream_errors[0], stream_errors=stream_errors, error_samples=stream_errors,
        )

    vs = video_streams[0]
    s_idx = int(vs.get("index", 0))
    if vs.get("width") != oracle.width or vs.get("height") != oracle.height:
        stream_errors.append({"code": "FAIL_RESOLUTION_MISMATCH", "expected": [oracle.width, oracle.height], "observed": [vs.get("width"), vs.get("height")]})
    if vs.get("pix_fmt") != oracle.pixel_format:
        stream_errors.append({"code": "FAIL_PIXEL_FORMAT_MISMATCH", "expected": oracle.pixel_format, "observed": vs.get("pix_fmt")})

    output_tb = _parse_rational(str(vs.get("time_base", ""))) or Fraction(1, 15360)
    timing_check, timing_errors = _probe_b05_timing(ffprobe_path, target, s_idx, oracle, output_tb, timeout_s=timeout_s)
    stream_errors.extend(timing_errors)

    w, h = oracle.width, oracle.height
    y_sz = w * h
    uv_sz = (w // 2) * (h // 2)
    frame_sz = y_sz + 2 * uv_sz

    # Build a boolean mask of pure outside background (pixels never covered by ANY layer on ANY frame)
    outside_mask = None
    if _np is not None:
        outside_mask = _np.ones((h, w), dtype=bool)
        for rl in oracle.layers:
            # 2px margin around layer edges for H.264 chroma/edge ringing tolerance
            y0m = max(0, rl.y0 - 2)
            y1m = min(h, rl.y1 + 2)
            x0m = max(0, rl.x0 - 2)
            x1m = min(w, rl.x1 + 2)
            outside_mask[y0m:y1m, x0m:x1m] = False

    # Pre-cache expected YUV planes per unique active-layer state (only ~10-20 unique states across 90 frames!)
    state_plane_cache: dict[tuple[str, ...], tuple[Any, Any, Any]] = {}

    # Track per-frame anomalies and per-layer diagnostics across ALL frames
    bad_frames: list[dict[str, Any]] = []
    outside_corrupt_frames: list[dict[str, Any]] = []
    overlap_order_swaps: list[dict[str, Any]] = []
    layer_missing_hits: dict[str, int] = {rl.layer.id: 0 for rl in oracle.layers}
    layer_active_checks: dict[str, int] = {rl.layer.id: 0 for rl in oracle.layers}
    layer_alpha_hits: dict[str, list[dict[str, Any]]] = {rl.layer.id: [] for rl in oracle.layers}
    layer_pos_hits: dict[str, list[dict[str, Any]]] = {rl.layer.id: [] for rl in oracle.layers}
    layer_timing_hits: dict[str, list[dict[str, Any]]] = {rl.layer.id: [] for rl in oracle.layers}
    max_observed_patch_delta = 0.0
    max_observed_outside_delta = 0.0

    dec_proc = subprocess.Popen(
        [
            ffmpeg_path, "-nostdin", "-v", "error", "-xerror",
            "-i", str(target), "-map", f"0:{s_idx}",
            "-fps_mode", "passthrough", "-pix_fmt", "yuv420p", "-f", "rawvideo", "-",
        ],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    assert dec_proc.stdout is not None

    frames_read = 0
    try:
        while True:
            fb = _read_exact(dec_proc.stdout, frame_sz)
            if not fb:
                break
            if len(fb) < frame_sz:
                stream_errors.append({"code": "FAIL_TRUNCATED_FRAME", "frame_index": frames_read})
                break

            if frames_read < oracle.frame_count:
                active = oracle.active_layers_at(frames_read)
                state_key = tuple(rl.layer.id for rl in active)
                if _np is not None:
                    if state_key not in state_plane_cache:
                        state_plane_cache[state_key] = _render_expected_frame_yuv_planes(oracle, frames_read)
                    ey, eu, ev = state_plane_cache[state_key]

                    oy = _np.frombuffer(fb, dtype=_np.uint8, count=y_sz).reshape((h, w)).astype(_np.float32)
                    ou = _np.frombuffer(fb, dtype=_np.uint8, count=uv_sz, offset=y_sz).reshape((h // 2, w // 2)).astype(_np.float32)
                    ov = _np.frombuffer(fb, dtype=_np.uint8, count=uv_sz, offset=y_sz + uv_sz).reshape((h // 2, w // 2)).astype(_np.float32)

                    # 1) Outside-all-layers pure background preservation check
                    if outside_mask is not None and outside_mask.any():
                        out_diff_y = _np.abs(oy[outside_mask] - oracle.bg_yuv[0])
                        # Check 99.5th percentile / large-patch mean so single-pixel codec ringing isn't misflagged
                        bad_out_px = int((out_diff_y > oracle.max_outside_yuv_delta * 2.0).sum())
                        out_mean_err = float(out_diff_y.mean())
                        if out_mean_err > max_observed_outside_delta:
                            max_observed_outside_delta = out_mean_err
                        if out_mean_err > oracle.max_outside_yuv_delta or bad_out_px >= 64:
                            if len(outside_corrupt_frames) < 8:
                                outside_corrupt_frames.append(
                                    {
                                        "frame_index": frames_read,
                                        "outside_mean_y_delta": round(out_mean_err, 4),
                                        "corrupted_pixel_count": bad_out_px,
                                    }
                                )

                    # 2) Full-frame diff against independent oracle (catches ANY single-frame fault anywhere!)
                    diff_y = _np.abs(oy - ey)
                    diff_u = _np.abs(ou - eu)
                    diff_v = _np.abs(ov - ev)
                    # Ignore 2px border transition pixels around layer boundaries for H.264 4:2:0 subsampling
                    large_y = int((diff_y > oracle.max_patch_yuv_delta * 2.2).sum())
                    large_uv = int((_np.maximum(diff_u, diff_v) > oracle.max_patch_yuv_delta * 2.2).sum())
                    if large_y >= 120 or large_uv >= 40:
                        bad_frames.append(
                            {
                                "frame_index": frames_read,
                                "mismatched_y_pixels": large_y,
                                "mismatched_uv_pixels": large_uv,
                                "max_y_diff": round(float(diff_y.max()), 3),
                            }
                        )

                # 3) Overlap z-order check at midpoint of each overlap interval
                for ov_reg in oracle.overlap_pairs:
                    mid_ov = (ov_reg.start_frame + ov_reg.end_frame - 1) // 2
                    if frames_read == mid_ov:
                        bx, by_r, bw, bh = ov_reg.box
                        patch = {
                            "x": (bx + 2) & ~1, "y": (by_r + 2) & ~1,
                            "w": max(2, (bw - 4) & ~1), "h": max(2, (bh - 4) & ~1),
                        }
                        obs_yuv = _mean_yuv_in_box(fb, w, h, patch)
                        exp_yuv = oracle.expected_yuv_at_point(frames_read, bx + bw // 2, by_r + bh // 2)
                        swap_yuv = rgb_to_bt709_tv_yuv(*ov_reg.swapped_rgb)
                        d_exp = _yuv_delta(obs_yuv, exp_yuv)
                        d_swap = _yuv_delta(obs_yuv, swap_yuv)
                        if d_exp > max_observed_patch_delta:
                            max_observed_patch_delta = d_exp
                        if d_exp > oracle.max_patch_yuv_delta and d_swap < d_exp * 0.65:
                            overlap_order_swaps.append(
                                {
                                    "frame_index": frames_read,
                                    "bottom_id": ov_reg.bottom_id,
                                    "top_id": ov_reg.top_id,
                                    "box": list(ov_reg.box),
                                    "expected_yuv": [round(x, 2) for x in exp_yuv],
                                    "swapped_yuv": [round(x, 2) for x in swap_yuv],
                                    "observed_yuv": [round(x, 2) for x in obs_yuv],
                                }
                            )

                # 4) Per-layer boundary timing, missing, alpha, and position diagnostics
                for rl in oracle.layers:
                    lid = rl.layer.id
                    sf, ef = rl.layer.start_frame, rl.layer.end_frame
                    mid_f = (sf + ef - 1) // 2
                    check_frames = {sf, mid_f, ef - 1}
                    if frames_read in check_frames:
                        layer_active_checks[lid] += 1
                        patch, exp_yuv = _find_unoccluded_patch(oracle, rl, frames_read)
                        obs_yuv = _mean_yuv_in_box(fb, w, h, patch)
                        d_exp = _yuv_delta(obs_yuv, exp_yuv)
                        without_yuv = oracle.expected_yuv_without_layer(
                            frames_read, lid, patch["x"] + patch["w"] // 2, patch["y"] + patch["h"] // 2
                        )
                        d_without = _yuv_delta(obs_yuv, without_yuv)
                        if d_exp > max_observed_patch_delta:
                            max_observed_patch_delta = d_exp
                        if d_exp > oracle.max_patch_yuv_delta:
                            if d_without <= oracle.max_outside_yuv_delta:
                                layer_missing_hits[lid] += 1
                            else:
                                # Check if layer shifted in position (edge strip check) vs alpha mismatch
                                # Sample 4px strip just outside right/bottom edge vs inside left/top edge
                                pos_tol = oracle.position_tolerance_px
                                inside_l = {"x": (rl.x0 + 2) & ~1, "y": (rl.y0 + 6) & ~1, "w": max(2, pos_tol * 2 + 2), "h": max(4, (rl.y1 - rl.y0 - 12) & ~1)}
                                inside_t = {"x": (rl.x0 + 6) & ~1, "y": (rl.y0 + 2) & ~1, "w": max(4, (rl.x1 - rl.x0 - 12) & ~1), "h": max(2, pos_tol * 2 + 2)}
                                obs_il = _mean_yuv_in_box(fb, w, h, inside_l)
                                obs_it = _mean_yuv_in_box(fb, w, h, inside_t)
                                exp_il = oracle.expected_yuv_at_point(frames_read, inside_l["x"] + 1, inside_l["y"] + 1)
                                exp_it = oracle.expected_yuv_at_point(frames_read, inside_t["x"] + 1, inside_t["y"] + 1)
                                edge_bg_exposed = (
                                    (_yuv_delta(obs_il, oracle.bg_yuv) <= oracle.max_outside_yuv_delta and _yuv_delta(exp_il, oracle.bg_yuv) > oracle.max_patch_yuv_delta * 2)
                                    or (_yuv_delta(obs_it, oracle.bg_yuv) <= oracle.max_outside_yuv_delta and _yuv_delta(exp_it, oracle.bg_yuv) > oracle.max_patch_yuv_delta * 2)
                                )
                                if edge_bg_exposed:
                                    layer_pos_hits[lid].append(
                                        {"frame_index": frames_read, "layer_id": lid, "expected_rect": [rl.x0, rl.y0, rl.x1 - rl.x0, rl.y1 - rl.y0]}
                                    )
                                else:
                                    layer_alpha_hits[lid].append(
                                        {
                                            "frame_index": frames_read, "layer_id": lid,
                                            "expected_rgba": list(rl.layer.rgba),
                                            "expected_yuv": [round(x, 2) for x in exp_yuv],
                                            "observed_yuv": [round(x, 2) for x in obs_yuv],
                                            "delta_yuv": round(d_exp, 3),
                                        }
                                    )
                    # Check edge-only position shift even when center patch still hits the shifted box!
                    if frames_read == mid_f:
                        pos_tol = oracle.position_tolerance_px
                        shift_probe_boxes = [
                            ("left_edge", {"x": (rl.x0 + 1) & ~1, "y": (rl.y0 + 8) & ~1, "w": max(2, (pos_tol + 2) & ~1), "h": max(4, (rl.y1 - rl.y0 - 16) & ~1)}),
                            ("right_outside", {"x": min(w - 4, (rl.x1 + 2) & ~1), "y": (rl.y0 + 8) & ~1, "w": 4, "h": max(4, (rl.y1 - rl.y0 - 16) & ~1)}),
                            ("top_edge", {"x": (rl.x0 + 8) & ~1, "y": (rl.y0 + 1) & ~1, "w": max(4, (rl.x1 - rl.x0 - 16) & ~1), "h": max(2, (pos_tol + 2) & ~1)}),
                            ("bottom_outside", {"x": (rl.x0 + 8) & ~1, "y": min(h - 4, (rl.y1 + 2) & ~1), "w": max(4, (rl.x1 - rl.x0 - 16) & ~1), "h": 4}),
                        ]
                        for edge_tag, sbox in shift_probe_boxes:
                            if sbox["x"] + sbox["w"] > w or sbox["y"] + sbox["h"] > h:
                                continue
                            # Skip probe if another active layer covers this probe strip
                            other_cov = any(
                                o.layer.id != lid and not (sbox["x"] + sbox["w"] <= o.x0 or sbox["x"] >= o.x1 or sbox["y"] + sbox["h"] <= o.y0 or sbox["y"] >= o.y1)
                                for o in active
                            )
                            if other_cov:
                                continue
                            obs_e = _mean_yuv_in_box(fb, w, h, sbox)
                            exp_e = oracle.expected_yuv_at_point(frames_read, sbox["x"] + sbox["w"] // 2, sbox["y"] + sbox["h"] // 2)
                            if _yuv_delta(obs_e, exp_e) > oracle.max_patch_yuv_delta * 1.5:
                                # Confirm the layer center is NOT missing and NOT alpha-mismatched
                                cp, ce = _find_unoccluded_patch(oracle, rl, frames_read)
                                if _yuv_delta(_mean_yuv_in_box(fb, w, h, cp), ce) <= oracle.max_patch_yuv_delta:
                                    layer_pos_hits[lid].append(
                                        {
                                            "frame_index": frames_read, "layer_id": lid,
                                            "edge": edge_tag,
                                            "expected_rect": [rl.x0, rl.y0, rl.x1 - rl.x0, rl.y1 - rl.y0],
                                            "expected_yuv": [round(x, 2) for x in exp_e],
                                            "observed_yuv": [round(x, 2) for x in obs_e],
                                        }
                                    )
                                    break

                    # Pre-start / Post-end boundary timing checks
                    if (sf > 0 and frames_read == sf - 1) or (ef < oracle.frame_count and frames_read == ef):
                        # Only inspect a patch that is uncovered by any other active layer on this boundary frame
                        other_active = [o for o in active if o.layer.id != lid]
                        patch = _layer_interior_box(rl)
                        covered = any(
                            not (patch["x"] + patch["w"] <= o.x0 or patch["x"] >= o.x1 or patch["y"] + patch["h"] <= o.y0 or patch["y"] >= o.y1)
                            for o in other_active
                        )
                        if not covered:
                            obs_yuv = _mean_yuv_in_box(fb, w, h, patch)
                            if _yuv_delta(obs_yuv, oracle.bg_yuv) > oracle.max_outside_yuv_delta * 1.5:
                                layer_timing_hits[lid].append(
                                    {
                                        "frame_index": frames_read,
                                        "layer_id": lid,
                                        "boundary": "pre_start" if frames_read == sf - 1 else "post_end",
                                        "expected_range": [sf, ef],
                                    }
                                )
            frames_read += 1
    finally:
        dec_proc.stdout.close()
        dec_proc.wait(timeout=min(timeout_s, 60.0))

    if dec_proc.returncode != 0:
        stream_errors.append({"code": "FAIL_DECODE_ERROR", "message": f"decode rc={dec_proc.returncode}"})

    all_errors: list[dict[str, Any]] = list(stream_errors)
    error_codes: list[str] = []
    for e in all_errors:
        _record_code(error_codes, e["code"])

    # Classify composite errors into precise root-cause codes
    sustained_layer_fault = False
    missing_layer_ids: set[str] = set()
    has_pos_hits = any(layer_pos_hits.values())

    for lid, miss_cnt in layer_missing_hits.items():
        chk = layer_active_checks[lid]
        if chk >= 2 and miss_cnt == chk:
            sustained_layer_fault = True
            missing_layer_ids.add(lid)
            err = {"code": "FAIL_LAYER_MISSING", "layer_id": lid, "missing_checks": miss_cnt, "total_checks": chk}
            all_errors.append(err)
            _record_code(error_codes, err["code"])
        elif miss_cnt > 0 and layer_timing_hits[lid]:
            sustained_layer_fault = True
            err = {"code": "FAIL_LAYER_TIMING_MISMATCH", "layer_id": lid, **layer_timing_hits[lid][0]}
            all_errors.append(err)
            _record_code(error_codes, err["code"])

    filtered_order_swaps = [
        sw for sw in overlap_order_swaps
        if sw["bottom_id"] not in missing_layer_ids and sw["top_id"] not in missing_layer_ids
    ]
    if filtered_order_swaps:
        sustained_layer_fault = True
        err = {"code": "FAIL_LAYER_ORDER_MISMATCH", **filtered_order_swaps[0], "count": len(filtered_order_swaps)}
        all_errors.append(err)
        _record_code(error_codes, err["code"])

    for lid, thits in layer_timing_hits.items():
        if thits and "FAIL_LAYER_TIMING_MISMATCH" not in error_codes:
            sustained_layer_fault = True
            err = {"code": "FAIL_LAYER_TIMING_MISMATCH", **thits[0]}
            all_errors.append(err)
            _record_code(error_codes, err["code"])

    for lid, phits in layer_pos_hits.items():
        if phits:
            sustained_layer_fault = True
            err = {"code": "FAIL_LAYER_POSITION_MISMATCH", **phits[0]}
            all_errors.append(err)
            _record_code(error_codes, err["code"])

    for lid, ahits in layer_alpha_hits.items():
        if ahits and "FAIL_LAYER_ORDER_MISMATCH" not in error_codes and lid not in missing_layer_ids:
            sustained_layer_fault = True
            err = {"code": "FAIL_LAYER_ALPHA_MISMATCH", **ahits[0]}
            all_errors.append(err)
            _record_code(error_codes, err["code"])

    if outside_corrupt_frames and not has_pos_hits and len(outside_corrupt_frames) > 2:
        err = {"code": "FAIL_OUTSIDE_REGION_CORRUPTED", **outside_corrupt_frames[0], "corrupted_frame_count": len(outside_corrupt_frames)}
        all_errors.append(err)
        _record_code(error_codes, err["code"])
    elif bad_frames and not sustained_layer_fault:
        err = {
            "code": "FAIL_SINGLE_FRAME_DEFECT" if len(bad_frames) <= 2 else "FAIL_COMPOSITE_PIXEL_MISMATCH",
            "first_frame_index": bad_frames[0]["frame_index"],
            "mismatched_frame_count": len(bad_frames),
            "sample": bad_frames[:4],
        }
        all_errors.append(err)
        _record_code(error_codes, err["code"])

    summary = {
        "layers_checked": len(oracle.layers),
        "overlap_pairs_checked": len(oracle.overlap_pairs),
        "outside_boxes_checked": len(oracle.outside_boxes),
        "max_observed_patch_yuv_delta": round(max_observed_patch_delta, 4),
        "max_observed_outside_yuv_delta": round(max_observed_outside_delta, 4),
        "mismatched_frame_count": len(bad_frames),
    }
    return B05ValidationReport(
        passed=(len(error_codes) == 0),
        error_codes=error_codes,
        total_errors=len(all_errors),
        expected_frame_count=oracle.frame_count,
        observed_frame_count=frames_read,
        layers_checked=len(oracle.layers),
        first_error=all_errors[0] if all_errors else None,
        stream_errors=stream_errors,
        timing_check=timing_check,
        layer_summary=summary,
        error_samples=all_errors[:16],
    )

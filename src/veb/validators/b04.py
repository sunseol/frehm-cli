"""B04 independent O(1)-memory streaming validator for Korean subtitle rendering (timing, position, text, font)."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Any

from veb.contracts.b04 import B04ScenarioPlan
from veb.oracle.b04 import B04EventOracle, B04StreamOracle, compute_b04_oracle
from veb.validators.b01 import _probe_stream_and_packets, _require_tool
from veb.validators.b02 import _parse_compact_kv_line, _parse_optional_int, _parse_rational, _read_exact

try:
    import numpy as _np  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    _np = None


@dataclass
class B04ValidationReport:
    passed: bool
    error_codes: list[str]
    total_errors: int
    expected_frame_count: int
    observed_frame_count: int
    expected_subtitle_count: int
    subtitles_checked: int = 0
    subtitles_passed: int = 0
    font_sha256: str | None = None
    first_error: dict[str, Any] | None = None
    stream_errors: list[dict[str, Any]] = field(default_factory=list)
    timing_check: dict[str, Any] = field(default_factory=dict)
    subtitle_summary: dict[str, Any] = field(default_factory=dict)
    error_samples: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "error_codes": list(self.error_codes),
            "total_errors": self.total_errors,
            "expected_frame_count": self.expected_frame_count,
            "observed_frame_count": self.observed_frame_count,
            "expected_subtitle_count": self.expected_subtitle_count,
            "subtitles_checked": self.subtitles_checked,
            "subtitles_passed": self.subtitles_passed,
            "font_sha256": self.font_sha256,
            "first_error": self.first_error,
            "stream_errors": self.stream_errors,
            "timing_check": self.timing_check,
            "subtitle_summary": self.subtitle_summary,
            "error_samples": self.error_samples,
        }


def _record_code(codes: list[str], code: str) -> None:
    if code not in codes:
        codes.append(code)


def _extract_active_mask_region(
    out_y: bytes,
    bg_y: bytes,
    *,
    width: int,
    height: int,
    rx0: int,
    ry0: int,
    rx1: int,
    ry1: int,
    threshold: int = 40,
) -> tuple[int, tuple[int, int, int, int] | None]:
    """Count active subtitle pixels (|out_y - bg_y| >= threshold) and tight bbox inside [rx0,rx1) x [ry0,ry1)."""
    rx0 = max(0, rx0)
    ry0 = max(4, ry0)  # Exclude top-4px background frame counter strip
    rx1 = min(width, rx1)
    ry1 = min(height, ry1)
    if rx1 <= rx0 or ry1 <= ry0:
        return 0, None

    if _np is not None:
        oy = _np.frombuffer(out_y, dtype=_np.uint8, count=width * height).reshape((height, width))[ry0:ry1, rx0:rx1]
        by = _np.frombuffer(bg_y, dtype=_np.uint8, count=width * height).reshape((height, width))[ry0:ry1, rx0:rx1]
        diff = _np.abs(oy.astype(_np.int16) - by.astype(_np.int16))
        mask = diff >= threshold
        cnt = int(mask.sum())
        if cnt == 0:
            return 0, None
        ys, xs = _np.nonzero(mask)
        min_x = rx0 + int(xs.min())
        max_x = rx0 + int(xs.max())
        min_y = ry0 + int(ys.min())
        max_y = ry0 + int(ys.max())
        return cnt, (min_x, min_y, max_x - min_x + 1, max_y - min_y + 1)

    cnt = 0
    min_x, min_y = width, height
    max_x, max_y = -1, -1
    for yy in range(ry0, ry1):
        row_off = yy * width
        for xx in range(rx0, rx1):
            if abs(out_y[row_off + xx] - bg_y[row_off + xx]) >= threshold:
                cnt += 1
                if xx < min_x:
                    min_x = xx
                if xx > max_x:
                    max_x = xx
                if yy < min_y:
                    min_y = yy
                if yy > max_y:
                    max_y = yy
    if cnt == 0:
        return 0, None
    return cnt, (min_x, min_y, max_x - min_x + 1, max_y - min_y + 1)


def _compute_char_slot_iou(
    out_y: bytes,
    bg_y: bytes,
    *,
    width: int,
    height: int,
    slot_x: int,
    slot_y: int,
    slot_w: int,
    slot_h: int,
    expected_mask: bytes,
    threshold: int = 40,
) -> float:
    """Compute pixel IoU between observed subtitle foreground and expected glyph mask in one character cell."""
    if _np is not None:
        oy = _np.frombuffer(out_y, dtype=_np.uint8, count=width * height).reshape((height, width))[
            slot_y : slot_y + slot_h, slot_x : slot_x + slot_w
        ]
        by = _np.frombuffer(bg_y, dtype=_np.uint8, count=width * height).reshape((height, width))[
            slot_y : slot_y + slot_h, slot_x : slot_x + slot_w
        ]
        obs = _np.abs(oy.astype(_np.int16) - by.astype(_np.int16)) >= threshold
        exp = _np.frombuffer(expected_mask, dtype=_np.uint8, count=slot_w * slot_h).reshape((slot_h, slot_w)) > 0
        inter = int(_np.logical_and(obs, exp).sum())
        union = int(_np.logical_or(obs, exp).sum())
        return (inter / union) if union > 0 else 1.0

    inter = 0
    union = 0
    for dy in range(slot_h):
        row_off = (slot_y + dy) * width + slot_x
        m_off = dy * slot_w
        for dx in range(slot_w):
            o = abs(out_y[row_off + dx] - bg_y[row_off + dx]) >= threshold
            e = expected_mask[m_off + dx] != 0
            if o and e:
                inter += 1
                union += 1
            elif o or e:
                union += 1
    return (inter / union) if union > 0 else 1.0


def _probe_b04_timing(
    ffprobe_path: str,
    target: Path,
    stream_index: int,
    oracle: B04StreamOracle,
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

    # Fallback to packet=pts,duration when ffprobe frame.duration is N/A (e.g. FFmpeg 7.1.6 MP4)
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


def validate_b04_output(
    plan: B04ScenarioPlan,
    media_path: Path,
    *,
    reference_bg_media: Path,
    base_dir: Path | None = None,
    timeout_s: float = 180.0,
) -> B04ValidationReport:
    """Independently validate B04 Korean subtitle video (all 100 events: timing, bbox, per-char glyph IoU, font)."""
    ffmpeg_path = _require_tool("ffmpeg")
    ffprobe_path = _require_tool("ffprobe")
    oracle = compute_b04_oracle(plan, base_dir=base_dir)
    target = Path(media_path)
    ref_bg = Path(reference_bg_media)

    if not target.is_file():
        err = {"code": "FAIL_MEDIA_MISSING", "message": f"Media file not found: {target}"}
        return B04ValidationReport(
            passed=False, error_codes=["FAIL_MEDIA_MISSING"], total_errors=1,
            expected_frame_count=oracle.frame_count, observed_frame_count=0,
            expected_subtitle_count=len(oracle.events), font_sha256=oracle.font.sha256,
            first_error=err, stream_errors=[err], error_samples=[err],
        )

    probe_data, probe_err = _probe_stream_and_packets(ffprobe_path, target, timeout_s=timeout_s)
    if probe_data is None:
        err = {"code": "FAIL_DECODE_ERROR", "message": probe_err or "ffprobe failed"}
        return B04ValidationReport(
            passed=False, error_codes=["FAIL_DECODE_ERROR"], total_errors=1,
            expected_frame_count=oracle.frame_count, observed_frame_count=0,
            expected_subtitle_count=len(oracle.events), font_sha256=oracle.font.sha256,
            first_error=err, stream_errors=[err], error_samples=[err],
        )

    streams = probe_data.get("streams", [])
    raw_video = [s for s in streams if s.get("codec_type") == "video"]
    attached_pics = [s for s in raw_video if int((s.get("disposition") or {}).get("attached_pic", 0)) == 1]
    video_streams = [s for s in raw_video if int((s.get("disposition") or {}).get("attached_pic", 0)) != 1]
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]

    stream_errors: list[dict[str, Any]] = []
    if attached_pics and not oracle.allow_attached_pic:
        stream_errors.append({"code": "FAIL_ATTACHED_PIC_FORBIDDEN", "observed_count": len(attached_pics)})
    if len(video_streams) != oracle.expected_video_stream_count:
        stream_errors.append({"code": "FAIL_VIDEO_STREAM_COUNT", "expected": oracle.expected_video_stream_count, "observed": len(video_streams)})
    if not oracle.audio and audio_streams:
        stream_errors.append({"code": "FAIL_AUDIO_CONTRACT", "observed_audio_streams": len(audio_streams)})
    if stream_errors:
        codes = list(dict.fromkeys(e["code"] for e in stream_errors))
        return B04ValidationReport(
            passed=False, error_codes=codes, total_errors=len(stream_errors),
            expected_frame_count=oracle.frame_count, observed_frame_count=0,
            expected_subtitle_count=len(oracle.events), font_sha256=oracle.font.sha256,
            first_error=stream_errors[0], stream_errors=stream_errors, error_samples=stream_errors[:16],
        )

    vs = video_streams[0]
    s_idx = int(vs.get("index", 0))
    if vs.get("codec_name") != oracle.codec:
        stream_errors.append({"code": "FAIL_CODEC_MISMATCH", "expected": oracle.codec, "observed": vs.get("codec_name")})
    if vs.get("width") != oracle.width or vs.get("height") != oracle.height:
        stream_errors.append({"code": "FAIL_RESOLUTION_MISMATCH", "expected": [oracle.width, oracle.height], "observed": [vs.get("width"), vs.get("height")]})
    if vs.get("pix_fmt") != oracle.pixel_format:
        stream_errors.append({"code": "FAIL_PIXEL_FORMAT_MISMATCH", "expected": oracle.pixel_format, "observed": vs.get("pix_fmt")})

    output_tb = _parse_rational(str(vs.get("time_base", ""))) or Fraction(1, 15360)
    timing_check, timing_errors = _probe_b04_timing(ffprobe_path, target, s_idx, oracle, output_tb, timeout_s=timeout_s)
    stream_errors.extend(timing_errors)

    # Index which events need inspection at each frame (O(1) memory streaming decode)
    watch_map: dict[int, list[tuple[B04EventOracle, str]]] = {}
    for ev_o in oracle.events:
        if ev_o.pre_start_frame is not None:
            watch_map.setdefault(ev_o.pre_start_frame, []).append((ev_o, "pre_start"))
        watch_map.setdefault(ev_o.start_frame, []).append((ev_o, "start"))
        if ev_o.mid_frame != ev_o.start_frame:
            watch_map.setdefault(ev_o.mid_frame, []).append((ev_o, "mid"))
        if ev_o.last_frame not in (ev_o.start_frame, ev_o.mid_frame):
            watch_map.setdefault(ev_o.last_frame, []).append((ev_o, "last"))
        if ev_o.post_end_frame is not None:
            watch_map.setdefault(ev_o.post_end_frame, []).append((ev_o, "post_end"))

    # Per-event observations accumulated during streaming pass
    ev_obs: dict[str, dict[str, Any]] = {
        ev_o.event.id: {
            "pre_start_active": 0,
            "start_active": 0,
            "mid_active": 0,
            "last_active": 0,
            "post_end_active": 0,
            "sample_bbox": None,
            "char_ious": None,
            "inspected_frame": None,
        }
        for ev_o in oracle.events
    }

    w, h = oracle.width, oracle.height
    y_size = w * h
    frame_size = (w * h * 3) // 2
    out_proc = subprocess.Popen(
        [
            ffmpeg_path, "-nostdin", "-v", "error", "-xerror",
            "-i", str(target), "-map", f"0:{s_idx}",
            "-fps_mode", "passthrough", "-pix_fmt", "yuv420p", "-f", "rawvideo", "-",
        ],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    bg_proc = subprocess.Popen(
        [
            ffmpeg_path, "-nostdin", "-v", "error", "-xerror",
            "-i", str(ref_bg), "-map", "0:v:0",
            "-fps_mode", "passthrough", "-pix_fmt", "yuv420p", "-f", "rawvideo", "-",
        ],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    assert out_proc.stdout is not None and bg_proc.stdout is not None

    frames_read = 0
    max_y_observed = 0
    search_margin = 24

    try:
        while True:
            of = _read_exact(out_proc.stdout, frame_size)
            bf = _read_exact(bg_proc.stdout, frame_size)
            if not of or not bf:
                break
            if len(of) < frame_size or len(bf) < frame_size:
                stream_errors.append({"code": "FAIL_TRUNCATED_FRAME", "frame_index": frames_read})
                break

            peak_y = max(of[0:y_size:31])
            if peak_y > max_y_observed:
                max_y_observed = peak_y

            watches = watch_map.get(frames_read)
            if watches:
                out_y = of[:y_size]
                bg_y = bf[:y_size]
                for ev_o, role in watches:
                    rec = ev_obs[ev_o.event.id]
                    tx, ty, tw, th = ev_o.layout.tight_bbox
                    if role in ("pre_start", "post_end"):
                        # Check whether another subtitle event is legitimately active in the same region on this frame
                        other_active = any(
                            oe.event.id != ev_o.event.id
                            for oe in oracle.active_events_at(frames_read)
                        )
                        if not other_active:
                            cnt, _ = _extract_active_mask_region(
                                out_y, bg_y, width=w, height=h,
                                rx0=tx - 8, ry0=ty - 8, rx1=tx + tw + 8, ry1=ty + th + 8,
                            )
                            rec[f"{role}_active"] = cnt
                    else:
                        cnt, obs_bbox = _extract_active_mask_region(
                            out_y, bg_y, width=w, height=h,
                            rx0=tx - search_margin, ry0=ty - search_margin,
                            rx1=tx + tw + search_margin, ry1=ty + th + search_margin,
                        )
                        rec[f"{role}_active"] = cnt
                        if role == "mid" or (role == "start" and rec["sample_bbox"] is None):
                            if obs_bbox is not None:
                                rec["sample_bbox"] = obs_bbox
                                rec["inspected_frame"] = frames_read

                                def _eval_slots(ox: int, oy: int) -> list[dict[str, Any]]:
                                    res_slots: list[dict[str, Any]] = []
                                    for sl in ev_o.layout.char_slots:
                                        if sl.char == " ":
                                            continue
                                        sx = max(0, min(w - sl.w, sl.x + ox))
                                        sy = max(0, min(h - sl.h, sl.y + oy))
                                        iou = _compute_char_slot_iou(
                                            out_y, bg_y, width=w, height=h,
                                            slot_x=sx, slot_y=sy, slot_w=sl.w, slot_h=sl.h,
                                            expected_mask=sl.mask,
                                        )
                                        res_slots.append(
                                            {"char_index": sl.char_index, "char": sl.char, "iou": round(iou, 4)}
                                        )
                                    return res_slots

                                best_slots = _eval_slots(0, 0)
                                dx_align = obs_bbox[0] - tx
                                dy_align = obs_bbox[1] - ty
                                if (
                                    (dx_align != 0 or dy_align != 0)
                                    and abs(dx_align) <= oracle.position_tolerance_px
                                    and abs(dy_align) <= oracle.position_tolerance_px
                                ):
                                    shifted_slots = _eval_slots(dx_align, dy_align)
                                    base_mean = sum(s["iou"] for s in best_slots) / max(1, len(best_slots))
                                    shifted_mean = sum(s["iou"] for s in shifted_slots) / max(1, len(shifted_slots))
                                    if shifted_mean > base_mean:
                                        best_slots = shifted_slots
                                rec["char_ious"] = best_slots
            frames_read += 1
    finally:
        out_proc.stdout.close()
        bg_proc.stdout.close()
        out_proc.wait(timeout=min(timeout_s, 60.0))
        bg_proc.wait(timeout=min(timeout_s, 60.0))

    if out_proc.returncode != 0:
        stream_errors.append({"code": "FAIL_DECODE_ERROR", "message": f"output decode rc={out_proc.returncode}"})

    all_errors: list[dict[str, Any]] = list(stream_errors)
    error_codes: list[str] = []
    for e in all_errors:
        _record_code(error_codes, e["code"])

    subtitles_passed = 0
    all_char_ious: list[float] = []
    pos_tol = oracle.position_tolerance_px

    if frames_read > 0 and max_y_observed <= 20:
        err = {"code": "FAIL_ALL_BLACK_OUTPUT", "max_y_observed": max_y_observed}
        all_errors.append(err)
        _record_code(error_codes, err["code"])
    else:
        for ev_o in oracle.events:
            eid = ev_o.event.id
            rec = ev_obs[eid]
            exp_px = sum(ev_o.layout.mask)
            min_present_px = max(12, int(exp_px * 0.15))
            max_absent_px = max(8, int(exp_px * 0.05))

            start_on = rec["start_active"] >= min_present_px
            mid_on = (rec["mid_active"] >= min_present_px) if ev_o.mid_frame != ev_o.start_frame else start_on
            last_on = (rec["last_active"] >= min_present_px) if ev_o.last_frame not in (ev_o.start_frame, ev_o.mid_frame) else mid_on
            pre_leaked = ev_o.pre_start_frame is not None and rec["pre_start_active"] > max_absent_px
            post_leaked = ev_o.post_end_frame is not None and rec["post_end_active"] > max_absent_px

            # 1) Missing completely
            if not start_on and not mid_on and not last_on and not pre_leaked and not post_leaked:
                err = {
                    "code": "FAIL_SUBTITLE_MISSING",
                    "event_id": eid,
                    "text": ev_o.event.text_nfc,
                    "expected_range": [ev_o.start_frame, ev_o.event.end_frame],
                    "observed_active_pixels": {
                        "start": rec["start_active"], "mid": rec["mid_active"], "last": rec["last_active"]
                    },
                }
                all_errors.append(err)
                _record_code(error_codes, err["code"])
                continue

            # 2) Timing boundary violation (M03: delayed start / early onset / lingering after end)
            if not start_on or not last_on or pre_leaked or post_leaked:
                err = {
                    "code": "FAIL_SUBTITLE_TIMING_MISMATCH",
                    "event_id": eid,
                    "text": ev_o.event.text_nfc,
                    "expected_range": [ev_o.start_frame, ev_o.event.end_frame],
                    "pre_start_active": rec["pre_start_active"],
                    "start_active": rec["start_active"],
                    "last_active": rec["last_active"],
                    "post_end_active": rec["post_end_active"],
                }
                all_errors.append(err)
                _record_code(error_codes, err["code"])
                continue

            # 3) Position / bounding box check (M04 vs width-changing M05)
            obs_bbox = rec["sample_bbox"]
            exp_x, exp_y, exp_w, exp_h = ev_o.layout.tight_bbox
            if obs_bbox is None:
                err = {"code": "FAIL_SUBTITLE_MISSING", "event_id": eid, "frame": rec["inspected_frame"]}
                all_errors.append(err)
                _record_code(error_codes, err["code"])
                continue

            obs_x, obs_y, obs_w, obs_h = obs_bbox
            dx = obs_x - exp_x
            dy = obs_y - exp_y
            dw = obs_w - exp_w
            dh = obs_h - exp_h

            # Note: Font substitution can expand tight bbox slightly by 1-2px due to serif/bold dilation;
            # distinguish pure 5px+ translation (M04) vs string-length change (M05) vs font substitution (M13).
            if (abs(dx) > pos_tol or abs(dy) > pos_tol) and not (abs(dx) <= 2 and abs(dy) <= 2 and abs(dw) <= 4 and abs(dh) <= 4):
                err = {
                    "code": "FAIL_SUBTITLE_POSITION_MISMATCH",
                    "event_id": eid,
                    "frame": rec["inspected_frame"],
                    "expected_bbox": [exp_x, exp_y, exp_w, exp_h],
                    "observed_bbox": [obs_x, obs_y, obs_w, obs_h],
                    "dx_px": dx,
                    "dy_px": dy,
                    "tolerance_px": pos_tol,
                }
                all_errors.append(err)
                _record_code(error_codes, err["code"])
                continue

            # String length changed (e.g. "가격 10,000원" -> "가격 100,000원") while origin stayed fixed
            if abs(dw) >= max(8, oracle.font.cell_width // 2):
                err = {
                    "code": "FAIL_SUBTITLE_TEXT_MISMATCH",
                    "event_id": eid,
                    "frame": rec["inspected_frame"],
                    "reason": "observed_text_width_changed",
                    "expected_text": ev_o.event.text_nfc,
                    "expected_width_px": exp_w,
                    "observed_width_px": obs_w,
                    "width_delta_px": dw,
                }
                all_errors.append(err)
                _record_code(error_codes, err["code"])
                continue

            # 4) Per-character glyph IoU check: separates single-char swap (M05) from font substitution (M13)
            slot_ious = rec["char_ious"] or []
            ious_vals = [s["iou"] for s in slot_ious]
            all_char_ious.extend(ious_vals)
            bad_slots = [s for s in slot_ious if s["iou"] < oracle.min_char_iou]
            mean_iou = (sum(ious_vals) / len(ious_vals)) if ious_vals else 1.0
            bad_ratio = (len(bad_slots) / len(slot_ious)) if slot_ious else 0.0

            if bad_slots or mean_iou < oracle.min_font_iou:
                if len(slot_ious) >= 3 and (bad_ratio >= 0.50 or (mean_iou < oracle.min_font_iou and bad_ratio >= 0.40)):
                    err = {
                        "code": "FAIL_SUBTITLE_FONT_MISMATCH",
                        "event_id": eid,
                        "frame": rec["inspected_frame"],
                        "expected_font_sha256": oracle.font.sha256,
                        "mean_char_iou": round(mean_iou, 4),
                        "min_font_iou": oracle.min_font_iou,
                        "bad_char_count": len(bad_slots),
                        "total_char_count": len(slot_ious),
                        "bad_char_ratio": round(bad_ratio, 4),
                    }
                else:
                    first_bad = bad_slots[0] if bad_slots else slot_ious[0]
                    err = {
                        "code": "FAIL_SUBTITLE_TEXT_MISMATCH",
                        "event_id": eid,
                        "frame": rec["inspected_frame"],
                        "expected_text": ev_o.event.text_nfc,
                        "first_mismatch_char_index": first_bad["char_index"],
                        "expected_char": first_bad["char"],
                        "observed_char_iou": first_bad["iou"],
                        "min_char_iou": oracle.min_char_iou,
                        "bad_slots": bad_slots[:6],
                    }
                all_errors.append(err)
                _record_code(error_codes, err["code"])
                continue

            # Also reject subtle position drift (2px..pos_tol+1) if glyphs were otherwise clean
            if abs(dx) > pos_tol or abs(dy) > pos_tol:
                err = {
                    "code": "FAIL_SUBTITLE_POSITION_MISMATCH",
                    "event_id": eid,
                    "frame": rec["inspected_frame"],
                    "expected_bbox": [exp_x, exp_y, exp_w, exp_h],
                    "observed_bbox": [obs_x, obs_y, obs_w, obs_h],
                    "dx_px": dx,
                    "dy_px": dy,
                    "tolerance_px": pos_tol,
                }
                all_errors.append(err)
                _record_code(error_codes, err["code"])
                continue

            subtitles_passed += 1

    summary = {
        "expected_subtitles": len(oracle.events),
        "subtitles_passed": subtitles_passed,
        "max_y_observed": max_y_observed,
        "mean_char_iou": round(sum(all_char_ious) / len(all_char_ious), 4) if all_char_ious else None,
        "min_char_iou": round(min(all_char_ious), 4) if all_char_ious else None,
        "font_id": oracle.font.font_id,
        "font_sha256": oracle.font.sha256,
    }
    return B04ValidationReport(
        passed=(len(error_codes) == 0),
        error_codes=error_codes,
        total_errors=len(all_errors),
        expected_frame_count=oracle.frame_count,
        observed_frame_count=frames_read,
        expected_subtitle_count=len(oracle.events),
        subtitles_checked=len(oracle.events),
        subtitles_passed=subtitles_passed,
        font_sha256=oracle.font.sha256,
        first_error=all_errors[0] if all_errors else None,
        stream_errors=stream_errors,
        timing_check=timing_check,
        subtitle_summary=summary,
        error_samples=all_errors[:16],
    )

"""Atomic batch command processor, POSIX flock CAS, split invariance, undo/redo, and safe save/reload."""

from __future__ import annotations

import contextlib
import copy
import fcntl
import json
import os
import uuid
from fractions import Fraction
from pathlib import Path
from typing import Any, Callable, Iterator, Sequence, TypeVar

from frehm.core.compositor import evaluate_keyframes
from frehm.errors import FrehmError
from frehm.media_io import check_safe_output_path
from frehm.model import (
    Project,
    normalize_project_data,
    normalize_source_bound,
    parse_speed_fraction,
    time_value_to_frames,
    validate_project,
)
from frehm.timebase import parse_rational, round_half_away_from_zero

MAX_HISTORY_DEPTH = 100
_T = TypeVar("_T")


def _snapshot_state(proj: Project) -> dict[str, Any]:
    """Capture project timeline/assets/canvas state (excluding history stacks)."""
    return {
        "schema_version": proj.data["schema_version"],
        "project_id": proj.data["project_id"],
        "canvas": copy.deepcopy(proj.data["canvas"]),
        "assets": copy.deepcopy(proj.data["assets"]),
        "tracks": copy.deepcopy(proj.data["tracks"]),
    }


def _restore_state(proj: Project, snap: dict[str, Any]) -> None:
    proj.data["schema_version"] = snap["schema_version"]
    proj.data["project_id"] = snap["project_id"]
    proj.data["canvas"] = copy.deepcopy(snap["canvas"])
    proj.data["assets"] = copy.deepcopy(snap["assets"])
    proj.data["tracks"] = copy.deepcopy(snap["tracks"])


def _resolve_clip_source_fps(proj: Project, track: dict[str, Any], clip: dict[str, Any]) -> Fraction:
    """Resolve exact source video FPS without conflating it with the project timeline FPS."""
    if track.get("kind") != "video":
        return proj.fps_fraction()
    if "source_fps" in clip and clip["source_fps"] is not None:
        return parse_rational(clip["source_fps"], field_name="source_fps")
    aid = clip.get("asset_id")
    if aid and aid in proj.assets:
        asset = proj.assets[aid]
        meta = asset.get("meta")
        if isinstance(meta, dict) and meta.get("fps_num") and meta.get("fps_den"):
            return Fraction(int(meta["fps_num"]), int(meta["fps_den"]))
        rp = proj.resolve_asset_path(str(asset.get("path", "")))
        if isinstance(rp, Path) and rp.is_file():
            try:
                from frehm.media_io import FFmpegMediaIO
                pr = FFmpegMediaIO().probe_media(rp)
                if pr.has_video and pr.fps_num > 0 and pr.fps_den > 0:
                    asset.setdefault("meta", {})["fps_num"] = pr.fps_num
                    asset["meta"]["fps_den"] = pr.fps_den
                    asset["meta"]["frame_count"] = pr.frame_count
                    return Fraction(pr.fps_num, pr.fps_den)
            except Exception:
                pass
    return proj.fps_fraction()


def _source_bound_to_seconds(val: Any, source_fps: Fraction, *, field_name: str = "source_in") -> Fraction:
    if isinstance(val, int) and not isinstance(val, bool):
        return Fraction(val, 1) / source_fps
    return parse_rational(val, field_name=field_name)


def _normalize_video_clip(clip: dict[str, Any], canvas: dict[str, Any], fps: Fraction) -> dict[str, Any]:
    c = copy.deepcopy(clip)
    st = time_value_to_frames(c["timeline_start"], fps, field_name="timeline_start")
    dur = time_value_to_frames(c["duration"], fps, field_name="duration")
    assert st is not None and dur is not None
    c["timeline_start"] = st
    c["duration"] = dur
    c["source_in"] = normalize_source_bound(c.get("source_in", 0), field_name="source_in")
    if c.get("source_out") is not None:
        c["source_out"] = normalize_source_bound(c["source_out"], field_name="source_out")
    c.setdefault("speed", 1.0)
    tr = c.setdefault("transform", {})
    tr.setdefault("rotation_deg", 0)
    tr.setdefault("crop", None)
    tr.setdefault("resize_mode", "exact")
    tr.setdefault("width", int(canvas["width"]))
    tr.setdefault("height", int(canvas["height"]))
    tr.setdefault("x", 0)
    tr.setdefault("y", 0)
    tr.setdefault("anchor", "top_left")
    tr.setdefault("opacity", 1.0)
    c.setdefault("keyframes", [])
    c.setdefault("fade_in_frames", 0)
    c.setdefault("fade_out_frames", 0)
    c.setdefault("transition_in", {"type": "none", "duration_frames": 0})
    c.setdefault("z_index", 0)
    c.setdefault("audio_gain_db", 0.0)
    c.setdefault("audio_muted", False)
    c.setdefault("audio_fade_in_ms", 0.0)
    c.setdefault("audio_fade_out_ms", 0.0)
    return c


def _normalize_image_clip(clip: dict[str, Any], fps: Fraction) -> dict[str, Any]:
    c = copy.deepcopy(clip)
    st = time_value_to_frames(c["timeline_start"], fps, field_name="timeline_start")
    dur = time_value_to_frames(c["duration"], fps, field_name="duration")
    assert st is not None and dur is not None
    c["timeline_start"] = st
    c["duration"] = dur
    c.setdefault("x", 0)
    c.setdefault("y", 0)
    c.setdefault("anchor", "top_left")
    c.setdefault("opacity", 1.0)
    c.setdefault("rotation_deg", 0)
    c.setdefault("resize_mode", "exact")
    c.setdefault("z_index", 0)
    c.setdefault("keyframes", [])
    c.setdefault("fade_in_frames", 0)
    c.setdefault("fade_out_frames", 0)
    return c


def _normalize_subtitle_clip(clip: dict[str, Any], fps: Fraction) -> dict[str, Any]:
    c = copy.deepcopy(clip)
    st = time_value_to_frames(c["timeline_start"], fps, field_name="timeline_start")
    dur = time_value_to_frames(c["duration"], fps, field_name="duration")
    assert st is not None and dur is not None
    c["timeline_start"] = st
    c["duration"] = dur
    c.setdefault("x", 40)
    c.setdefault("y", 40)
    c.setdefault("anchor", "top_left")
    c.setdefault("align", "left")
    c.setdefault("font_size", 28)
    c.setdefault("fg_rgb", [255, 255, 255])
    c.setdefault("bg_rgba", [0, 0, 0, 180])
    c.setdefault("stroke_px", 1)
    c.setdefault("stroke_rgb", [0, 0, 0])
    c.setdefault("char_spacing", 2)
    c.setdefault("line_spacing", 6)
    c.setdefault("pad_x", 10)
    c.setdefault("pad_y", 6)
    c.setdefault("opacity", 1.0)
    c.setdefault("z_index", 0)
    c.setdefault("keyframes", [])
    c.setdefault("fade_in_frames", 0)
    c.setdefault("fade_out_frames", 0)
    return c


def _normalize_audio_clip(clip: dict[str, Any], fps: Fraction) -> dict[str, Any]:
    c = copy.deepcopy(clip)
    st = time_value_to_frames(c["timeline_start"], fps, field_name="timeline_start")
    dur = time_value_to_frames(c["duration"], fps, field_name="duration")
    assert st is not None and dur is not None
    c["timeline_start"] = st
    c["duration"] = dur
    c["source_in"] = normalize_source_bound(c.get("source_in", 0), field_name="source_in")
    if c.get("source_out") is not None:
        c["source_out"] = normalize_source_bound(c["source_out"], field_name="source_out")
    c.setdefault("speed", 1.0)
    c.setdefault("gain_db", 0.0)
    c.setdefault("pan", 0.0)
    c.setdefault("fade_in_ms", 0.0)
    c.setdefault("fade_out_ms", 0.0)
    c.setdefault("muted", False)
    return c


def _split_keyframes_invariantly(
    kfs: list[dict[str, Any]],
    first_dur: int,
    *,
    clip: dict[str, Any],
    track_kind: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split keyframe list at first_dur so piecewise-linear interpolation is bit-identical across both halves."""
    if not kfs:
        return [], []
    tr = clip.get("transform", {}) if track_kind == "video" and isinstance(clip.get("transform"), dict) else clip
    animated_props: set[str] = set()
    for kf in kfs:
        for prop in ("x", "y", "opacity", "scale"):
            if prop in kf and kf[prop] is not None:
                animated_props.add(prop)
    if not animated_props:
        return [], []
    defaults = {
        prop: float(tr.get(prop, 1.0 if prop in ("opacity", "scale") else 0.0))
        for prop in sorted(animated_props)
    }
    mid_vals = evaluate_keyframes(kfs, first_dur, defaults=defaults)
    part1_kfs = [copy.deepcopy(kf) for kf in kfs if int(kf["time_offset_frames"]) < first_dur]
    part1_kfs.append({"time_offset_frames": int(first_dur), **mid_vals})
    part2_kfs = [{"time_offset_frames": 0, **mid_vals}]
    for kf in kfs:
        tof = int(kf["time_offset_frames"])
        if tof > first_dur:
            nkf = copy.deepcopy(kf)
            nkf["time_offset_frames"] = tof - first_dur
            part2_kfs.append(nkf)
    return part1_kfs, part2_kfs


def _split_video_fades_invariantly(clip: dict[str, Any], second: dict[str, Any], first_dur: int, second_dur: int) -> None:
    fi = int(clip.get("fade_in_frames", 0))
    fi_off = int(clip.get("fade_in_offset_frames", 0))
    fo = int(clip.get("fade_out_frames", 0))
    fo_tail = int(clip.get("fade_out_tail_frames", 0))

    # Part 1: fade_in unchanged; fade_out shifted by remaining second_dur tail
    clip["fade_in_frames"] = fi
    if fi_off > 0:
        clip["fade_in_offset_frames"] = fi_off
    new_tail_p1 = fo_tail + second_dur
    if fo > 0 and new_tail_p1 < fo:
        clip["fade_out_frames"] = fo
        clip["fade_out_tail_frames"] = new_tail_p1
    else:
        clip["fade_out_frames"] = 0
        clip.pop("fade_out_tail_frames", None)

    # Part 2: fade_in offset shifted by first_dur; fade_out unchanged
    new_off_p2 = fi_off + first_dur
    if fi > 0 and new_off_p2 < fi:
        second["fade_in_frames"] = fi
        second["fade_in_offset_frames"] = new_off_p2
    else:
        second["fade_in_frames"] = 0
        second.pop("fade_in_offset_frames", None)
    second["fade_out_frames"] = fo
    if fo_tail > 0:
        second["fade_out_tail_frames"] = fo_tail


def _split_audio_fades_invariantly(
    clip: dict[str, Any],
    second: dict[str, Any],
    first_dur_ms: float,
    second_dur_ms: float,
    *,
    prefix: str = "",
) -> None:
    fi_k = f"{prefix}fade_in_ms"
    fo_k = f"{prefix}fade_out_ms"
    fi_off_k = f"{prefix}fade_in_offset_ms"
    fo_tail_k = f"{prefix}fade_out_tail_ms"

    fi = float(clip.get(fi_k, 0.0))
    fi_off = float(clip.get(fi_off_k, 0.0))
    fo = float(clip.get(fo_k, 0.0))
    fo_tail = float(clip.get(fo_tail_k, 0.0))

    # Part 1
    clip[fi_k] = fi
    if fi_off > 0.0:
        clip[fi_off_k] = fi_off
    new_tail = fo_tail + second_dur_ms
    if fo > 0.0 and new_tail < fo:
        clip[fo_k] = fo
        clip[fo_tail_k] = new_tail
    else:
        clip[fo_k] = 0.0
        clip.pop(fo_tail_k, None)

    # Part 2
    new_off = fi_off + first_dur_ms
    if fi > 0.0 and new_off < fi:
        second[fi_k] = fi
        second[fi_off_k] = new_off
    else:
        second[fi_k] = 0.0
        second.pop(fi_off_k, None)
    second[fo_k] = fo
    if fo_tail > 0.0:
        second[fo_tail_k] = fo_tail


def _recompute_duration_from_source(
    proj: Project,
    track: dict[str, Any],
    clip: dict[str, Any],
    fps: Fraction,
) -> int:
    """Compute exact timeline duration frames from clip's source_in, source_out, source_fps, and speed."""
    sp = parse_speed_fraction(clip.get("speed", 1.0))
    src_fps = _resolve_clip_source_fps(proj, track, clip)
    si_sec = _source_bound_to_seconds(clip.get("source_in", 0), src_fps, field_name="source_in")
    so_sec = _source_bound_to_seconds(clip["source_out"], src_fps, field_name="source_out")
    if so_sec <= si_sec:
        raise FrehmError("FREHM_E_INVALID_RANGE", f"source_out ({clip['source_out']}) must be > source_in ({clip.get('source_in', 0)})")
    phase = parse_rational(clip.get("source_in_phase_frames", 0), field_name="source_in_phase_frames")
    eff_span_sec = (so_sec - si_sec) - (phase / src_fps)
    if eff_span_sec <= 0:
        raise FrehmError("FREHM_E_INVALID_RANGE", "Clip source span must be positive")
    timeline_frames_exact = (eff_span_sec / sp) * fps
    return max(1, round_half_away_from_zero(timeline_frames_exact))


def _apply_single_command(proj: Project, cmd: dict[str, Any]) -> None:
    if not isinstance(cmd, dict) or not isinstance(cmd.get("op"), str):
        raise FrehmError("FREHM_E_SCHEMA_INVALID", f"Command must be a JSON object with string 'op', got {cmd!r}")

    op = cmd["op"]
    fps = proj.fps_fraction()

    if op == "set_canvas":
        c = proj.canvas
        for k in ("width", "height", "fps_num", "fps_den", "sample_rate", "channels"):
            if k in cmd:
                c[k] = int(cmd[k])
        if "timing_mode" in cmd:
            if cmd["timing_mode"] not in ("cfr", "vfr_passthrough"):
                raise FrehmError("FREHM_E_SCHEMA_INVALID", f"Invalid timing_mode: {cmd['timing_mode']!r}")
            c["timing_mode"] = str(cmd["timing_mode"])
        if "bg_rgb" in cmd:
            bg = cmd["bg_rgb"]
            if not isinstance(bg, (list, tuple)) or len(bg) != 3:
                raise FrehmError("FREHM_E_SCHEMA_INVALID", "bg_rgb must have 3 integer elements")
            c["bg_rgb"] = [int(bg[0]), int(bg[1]), int(bg[2])]
        return

    if op == "add_asset":
        aid = cmd.get("id")
        kind = cmd.get("kind")
        path = cmd.get("path")
        if not isinstance(aid, str) or not aid:
            raise FrehmError("FREHM_E_SCHEMA_INVALID", "add_asset requires non-empty 'id'")
        if aid in proj.assets and not cmd.get("overwrite", False):
            raise FrehmError("FREHM_E_DUPLICATE_ID", f"Asset {aid!r} already exists")
        if kind not in ("video", "image", "audio", "font"):
            raise FrehmError("FREHM_E_SCHEMA_INVALID", f"Unsupported asset kind: {kind!r}")
        if not isinstance(path, str) or not path:
            raise FrehmError("FREHM_E_SCHEMA_INVALID", "add_asset requires non-empty 'path'")
        entry = {"id": aid, "kind": kind, "path": path}
        if "meta" in cmd and isinstance(cmd["meta"], dict):
            entry["meta"] = copy.deepcopy(cmd["meta"])
        proj.assets[aid] = entry
        return

    if op == "remove_asset":
        aid = cmd.get("id")
        if aid not in proj.assets:
            raise FrehmError("FREHM_E_NOT_FOUND", f"Asset not found: {aid!r}")
        for t in proj.tracks:
            for c in t.get("clips", []):
                if c.get("asset_id") == aid:
                    raise FrehmError("FREHM_E_INVALID_RANGE", f"Cannot remove asset {aid!r} still referenced by clip {c['id']!r}")
        del proj.assets[aid]
        return

    if op == "add_track":
        tid = cmd.get("id")
        kind = cmd.get("kind")
        if not isinstance(tid, str) or not tid:
            raise FrehmError("FREHM_E_SCHEMA_INVALID", "add_track requires non-empty 'id'")
        if proj.find_track(tid) is not None:
            raise FrehmError("FREHM_E_DUPLICATE_ID", f"Track {tid!r} already exists")
        if kind not in ("video", "image", "subtitle", "audio"):
            raise FrehmError("FREHM_E_SCHEMA_INVALID", f"Unsupported track kind: {kind!r}")
        proj.tracks.append({
            "id": tid,
            "kind": kind,
            "z_index": int(cmd.get("z_index", 0)),
            "muted": bool(cmd.get("muted", False)),
            "clips": [],
        })
        return

    if op == "remove_track":
        tid = cmd.get("id") or cmd.get("track_id")
        before = len(proj.tracks)
        proj.data["tracks"] = [t for t in proj.tracks if t.get("id") != tid]
        if len(proj.tracks) == before:
            raise FrehmError("FREHM_E_NOT_FOUND", f"Track not found: {tid!r}")
        return

    if op == "update_track":
        tid = cmd.get("track_id") or cmd.get("id")
        t = proj.find_track(str(tid))
        if t is None:
            raise FrehmError("FREHM_E_NOT_FOUND", f"Track not found: {tid!r}")
        if "z_index" in cmd:
            t["z_index"] = int(cmd["z_index"])
        if "muted" in cmd:
            t["muted"] = bool(cmd["muted"])
        return

    if op in ("add_clip", "add_image", "add_subtitle", "add_audio"):
        tid = cmd.get("track_id")
        t = proj.find_track(str(tid))
        if t is None:
            raise FrehmError("FREHM_E_NOT_FOUND", f"Track not found: {tid!r}")
        raw_clip = cmd.get("clip")
        if not isinstance(raw_clip, dict) or not raw_clip.get("id"):
            raise FrehmError("FREHM_E_SCHEMA_INVALID", f"{op} requires 'clip' object with 'id'")
        if proj.find_clip(str(raw_clip["id"])) is not None:
            raise FrehmError("FREHM_E_DUPLICATE_ID", f"Clip {raw_clip['id']!r} already exists")
        tkind = t["kind"]
        if op == "add_image" and tkind != "image":
            raise FrehmError("FREHM_E_SCHEMA_INVALID", f"add_image requires an 'image' track, got {tkind!r}")
        if op == "add_subtitle" and tkind != "subtitle":
            raise FrehmError("FREHM_E_SCHEMA_INVALID", f"add_subtitle requires a 'subtitle' track, got {tkind!r}")
        if op == "add_audio" and tkind != "audio":
            raise FrehmError("FREHM_E_SCHEMA_INVALID", f"add_audio requires an 'audio' track, got {tkind!r}")

        if tkind == "video":
            norm = _normalize_video_clip(raw_clip, proj.canvas, fps)
        elif tkind == "image":
            norm = _normalize_image_clip(raw_clip, fps)
        elif tkind == "subtitle":
            norm = _normalize_subtitle_clip(raw_clip, fps)
        else:
            norm = _normalize_audio_clip(raw_clip, fps)
        t["clips"].append(norm)
        return

    if op == "update_clip":
        cid = cmd.get("clip_id")
        found = proj.find_clip_with_track(str(cid))
        if found is None:
            raise FrehmError("FREHM_E_NOT_FOUND", f"Clip not found: {cid!r}")
        _, clip = found
        patch = cmd.get("patch")
        if not isinstance(patch, dict):
            raise FrehmError("FREHM_E_SCHEMA_INVALID", "update_clip requires 'patch' object")
        for k, v in patch.items():
            if k == "id":
                raise FrehmError("FREHM_E_SCHEMA_INVALID", "Cannot mutate clip id via update_clip")
            if k in ("timeline_start", "duration") and v is not None:
                clip[k] = time_value_to_frames(v, fps, field_name=k)
            elif k in ("source_in", "source_out"):
                clip[k] = normalize_source_bound(v, field_name=k)
            elif k == "transform" and isinstance(v, dict) and isinstance(clip.get("transform"), dict):
                clip["transform"].update(copy.deepcopy(v))
            else:
                clip[k] = copy.deepcopy(v)
        return

    if op == "delete_clip":
        cid = cmd.get("clip_id")
        for t in proj.tracks:
            clips = t.get("clips", [])
            for idx, c in enumerate(clips):
                if c.get("id") == cid:
                    del clips[idx]
                    return
        raise FrehmError("FREHM_E_NOT_FOUND", f"Clip not found: {cid!r}")

    if op == "move_clip":
        cid = cmd.get("clip_id")
        found = proj.find_clip_with_track(str(cid))
        if found is None:
            raise FrehmError("FREHM_E_NOT_FOUND", f"Clip not found: {cid!r}")
        track, clip = found
        if "timeline_start" in cmd:
            st = time_value_to_frames(cmd["timeline_start"], fps, field_name="timeline_start")
            assert st is not None
            clip["timeline_start"] = st
        if "delta_frames" in cmd:
            clip["timeline_start"] = int(clip["timeline_start"]) + int(cmd["delta_frames"])
        if "x" in cmd or "y" in cmd or "dx" in cmd or "dy" in cmd:
            target = clip["transform"] if track["kind"] == "video" and isinstance(clip.get("transform"), dict) else clip
            if "x" in cmd:
                target["x"] = int(cmd["x"])
            if "y" in cmd:
                target["y"] = int(cmd["y"])
            if "dx" in cmd:
                dx = int(cmd["dx"])
                target["x"] = int(target.get("x", 0)) + dx
                for kf in clip.get("keyframes", []):
                    if isinstance(kf, dict) and "x" in kf and kf["x"] is not None:
                        kf["x"] = float(kf["x"]) + dx
            if "dy" in cmd:
                dy = int(cmd["dy"])
                target["y"] = int(target.get("y", 0)) + dy
                for kf in clip.get("keyframes", []):
                    if isinstance(kf, dict) and "y" in kf and kf["y"] is not None:
                        kf["y"] = float(kf["y"]) + dy
        if "target_track_id" in cmd:
            dst = proj.find_track(str(cmd["target_track_id"]))
            if dst is None:
                raise FrehmError("FREHM_E_NOT_FOUND", f"Target track not found: {cmd['target_track_id']!r}")
            if dst["kind"] != track["kind"]:
                raise FrehmError("FREHM_E_SCHEMA_INVALID", "Cannot move clip across incompatible track kinds")
            track["clips"] = [c for c in track["clips"] if c["id"] != cid]
            dst["clips"].append(clip)
        return

    if op == "trim_clip":
        cid = cmd.get("clip_id")
        found = proj.find_clip_with_track(str(cid))
        if found is None:
            raise FrehmError("FREHM_E_NOT_FOUND", f"Clip not found: {cid!r}")
        track, clip = found
        src_changed = False
        if "source_in" in cmd and cmd["source_in"] is not None:
            clip["source_in"] = normalize_source_bound(cmd["source_in"], field_name="source_in")
            clip.pop("source_in_phase_frames", None)
            src_changed = True
        if "source_out" in cmd:
            clip["source_out"] = (
                None if cmd["source_out"] is None else normalize_source_bound(cmd["source_out"], field_name="source_out")
            )
            src_changed = True
        if "duration" in cmd and cmd["duration"] is not None:
            clip["duration"] = time_value_to_frames(cmd["duration"], fps, field_name="duration")
        elif src_changed and clip.get("source_out") is not None:
            clip["duration"] = _recompute_duration_from_source(proj, track, clip, fps)
        if "timeline_start" in cmd and cmd["timeline_start"] is not None:
            clip["timeline_start"] = time_value_to_frames(cmd["timeline_start"], fps, field_name="timeline_start")
        return

    if op == "split_clip":
        cid = cmd.get("clip_id")
        found = proj.find_clip_with_track(str(cid))
        if found is None:
            raise FrehmError("FREHM_E_NOT_FOUND", f"Clip not found: {cid!r}")
        track, clip = found
        split_f = time_value_to_frames(cmd.get("at_timeline_frame"), fps, field_name="at_timeline_frame")
        assert split_f is not None
        st = int(clip["timeline_start"])
        dur = int(clip["duration"])
        if split_f <= st or split_f >= st + dur:
            raise FrehmError(
                "FREHM_E_INVALID_RANGE",
                f"at_timeline_frame ({split_f}) must be strictly inside ({st}, {st + dur})",
            )
        new_id = str(cmd.get("new_clip_id") or f"{cid}_part2")
        if proj.find_clip(new_id) is not None:
            raise FrehmError("FREHM_E_DUPLICATE_ID", f"Clip {new_id!r} already exists")

        first_dur = split_f - st
        second_dur = dur - first_dur
        second = copy.deepcopy(clip)
        second["id"] = new_id
        second["timeline_start"] = split_f
        second["duration"] = second_dur
        clip["duration"] = first_dur

        # Exact mixed-FPS / rational-speed source boundary calculation (split invariance!)
        if track["kind"] in ("video", "audio"):
            sp = parse_speed_fraction(clip.get("speed", 1.0))
            src_fps = _resolve_clip_source_fps(proj, track, clip)
            first_src_sec = (Fraction(first_dur, 1) / fps) * sp
            orig_in = clip.get("source_in", 0)
            orig_out = clip.get("source_out")

            if isinstance(orig_in, int) and not isinstance(orig_in, bool):
                phase = parse_rational(clip.get("source_in_phase_frames", 0), field_name="source_in_phase_frames")
                src_mid_exact = Fraction(orig_in, 1) + phase + first_src_sec * src_fps
                src_mid_int = src_mid_exact.numerator // src_mid_exact.denominator
                src_mid_phase = src_mid_exact - Fraction(src_mid_int, 1)

                # For part 1: exclusive integer upper bound covering all frames consumed by part 1
                p1_out = src_mid_int if src_mid_phase == 0 else src_mid_int + 1
                if isinstance(orig_out, int):
                    p1_out = min(orig_out, max(orig_in + 1, p1_out))
                clip["source_out"] = p1_out

                # For part 2: exact integer frame + sub-frame rational phase (if non-zero)
                second["source_in"] = src_mid_int
                if src_mid_phase != 0:
                    second["source_in_phase_frames"] = [src_mid_phase.numerator, src_mid_phase.denominator]
                else:
                    second.pop("source_in_phase_frames", None)
                if orig_out is not None:
                    second["source_out"] = copy.deepcopy(orig_out)
            else:
                si_sec = parse_rational(orig_in, field_name="source_in")
                mid_sec = si_sec + first_src_sec
                clip["source_out"] = [mid_sec.numerator, mid_sec.denominator]
                second["source_in"] = [mid_sec.numerator, mid_sec.denominator]
                second.pop("source_in_phase_frames", None)
                if orig_out is not None:
                    second["source_out"] = copy.deepcopy(orig_out)

        # Invariant fades (video & audio) + transition_in + keyframes!
        first_dur_ms = float(Fraction(first_dur, 1) / fps) * 1000.0
        second_dur_ms = float(Fraction(second_dur, 1) / fps) * 1000.0
        if track["kind"] in ("video", "image", "subtitle"):
            _split_video_fades_invariantly(clip, second, first_dur, second_dur)
            second["transition_in"] = {"type": "none", "duration_frames": 0}
        if track["kind"] == "video":
            _split_audio_fades_invariantly(clip, second, first_dur_ms, second_dur_ms, prefix="audio_")
        elif track["kind"] == "audio":
            _split_audio_fades_invariantly(clip, second, first_dur_ms, second_dur_ms, prefix="")

        if clip.get("keyframes"):
            p1_kfs, p2_kfs = _split_keyframes_invariantly(clip["keyframes"], first_dur, clip=clip, track_kind=track["kind"])
            clip["keyframes"] = p1_kfs
            second["keyframes"] = p2_kfs

        idx = track["clips"].index(clip)
        track["clips"].insert(idx + 1, second)
        return

    if op == "concat_clips":
        tid = cmd.get("track_id")
        t = proj.find_track(str(tid))
        if t is None:
            raise FrehmError("FREHM_E_NOT_FOUND", f"Track not found: {tid!r}")
        clip_ids = cmd.get("clip_ids")
        if not isinstance(clip_ids, list) or not clip_ids:
            raise FrehmError("FREHM_E_SCHEMA_INVALID", "concat_clips requires non-empty 'clip_ids' list")
        gap = int(cmd.get("gap_frames", 0))
        if gap < 0:
            raise FrehmError("FREHM_E_INVALID_RANGE", f"gap_frames must be >= 0, got {gap}")
        cursor = time_value_to_frames(cmd.get("start_frame", 0), fps, field_name="start_frame")
        assert cursor is not None
        by_id = {c["id"]: c for c in t["clips"]}
        for cid in clip_ids:
            if cid not in by_id:
                raise FrehmError("FREHM_E_NOT_FOUND", f"Clip {cid!r} not in track {tid!r}")
            c = by_id[cid]
            c["timeline_start"] = cursor
            cursor += int(c["duration"]) + gap
        return

    if op == "set_speed":
        cid = cmd.get("clip_id")
        found = proj.find_clip_with_track(str(cid))
        if found is None:
            raise FrehmError("FREHM_E_NOT_FOUND", f"Clip not found: {cid!r}")
        track, clip = found
        raw_speed = cmd.get("speed")
        sp_frac = parse_speed_fraction(raw_speed, field_name="speed")
        old_sp = parse_speed_fraction(clip.get("speed", 1.0), field_name="speed")
        if isinstance(raw_speed, (list, tuple)) or (isinstance(raw_speed, str) and "/" in raw_speed):
            clip["speed"] = [sp_frac.numerator, sp_frac.denominator]
        else:
            clip["speed"] = float(raw_speed)
        if cmd.get("adjust_duration", False):
            if clip.get("source_out") is not None:
                clip["duration"] = _recompute_duration_from_source(proj, track, clip, fps)
            else:
                clip["duration"] = max(1, round_half_away_from_zero(Fraction(int(clip["duration"]), 1) * old_sp / sp_frac))
        return

    if op == "set_transform":
        cid = cmd.get("clip_id")
        found = proj.find_clip_with_track(str(cid))
        if found is None:
            raise FrehmError("FREHM_E_NOT_FOUND", f"Clip not found: {cid!r}")
        track, clip = found
        tr_patch = cmd.get("transform")
        if not isinstance(tr_patch, dict):
            raise FrehmError("FREHM_E_SCHEMA_INVALID", "set_transform requires 'transform' object")
        if track["kind"] == "video":
            clip.setdefault("transform", {}).update(copy.deepcopy(tr_patch))
        else:
            clip.update(copy.deepcopy(tr_patch))
        return

    if op == "set_keyframes":
        cid = cmd.get("clip_id")
        found = proj.find_clip_with_track(str(cid))
        if found is None:
            raise FrehmError("FREHM_E_NOT_FOUND", f"Clip not found: {cid!r}")
        _, clip = found
        kfs = cmd.get("keyframes")
        if not isinstance(kfs, list):
            raise FrehmError("FREHM_E_SCHEMA_INVALID", "set_keyframes requires list 'keyframes'")
        clip["keyframes"] = copy.deepcopy(kfs)
        return

    if op == "set_fade":
        cid = cmd.get("clip_id")
        found = proj.find_clip_with_track(str(cid))
        if found is None:
            raise FrehmError("FREHM_E_NOT_FOUND", f"Clip not found: {cid!r}")
        _, clip = found
        if "fade_in_frames" in cmd:
            clip["fade_in_frames"] = max(0, int(time_value_to_frames(cmd["fade_in_frames"], fps, field_name="fade_in_frames") or 0))
            clip.pop("fade_in_offset_frames", None)
        if "fade_out_frames" in cmd:
            clip["fade_out_frames"] = max(0, int(time_value_to_frames(cmd["fade_out_frames"], fps, field_name="fade_out_frames") or 0))
            clip.pop("fade_out_tail_frames", None)
        if "fade_in_ms" in cmd:
            clip["fade_in_ms"] = max(0.0, float(cmd["fade_in_ms"]))
            clip.pop("fade_in_offset_ms", None)
        if "fade_out_ms" in cmd:
            clip["fade_out_ms"] = max(0.0, float(cmd["fade_out_ms"]))
            clip.pop("fade_out_tail_ms", None)
        return

    if op == "set_transition":
        cid = cmd.get("clip_id")
        found = proj.find_clip_with_track(str(cid))
        if found is None:
            raise FrehmError("FREHM_E_NOT_FOUND", f"Clip not found: {cid!r}")
        _, clip = found
        clip["transition_in"] = {
            "type": str(cmd.get("type", "none")),
            "duration_frames": int(time_value_to_frames(cmd.get("duration_frames", 0), fps, field_name="duration_frames") or 0),
        }
        return

    if op == "edit_subtitle":
        cid = cmd.get("clip_id")
        found = proj.find_clip_with_track(str(cid))
        if found is None:
            raise FrehmError("FREHM_E_NOT_FOUND", f"Clip not found: {cid!r}")
        track, clip = found
        if track["kind"] != "subtitle":
            raise FrehmError("FREHM_E_SCHEMA_INVALID", f"Clip {cid!r} is not on a subtitle track")
        for k in (
            "text", "x", "y", "anchor", "align", "font_size", "max_width",
            "fg_rgb", "bg_rgba", "stroke_px", "stroke_rgb", "char_spacing",
            "line_spacing", "pad_x", "pad_y", "opacity", "font_path",
        ):
            if k in cmd:
                clip[k] = copy.deepcopy(cmd[k])
        if "timeline_start" in cmd:
            clip["timeline_start"] = time_value_to_frames(cmd["timeline_start"], fps, field_name="timeline_start")
        if "duration" in cmd:
            clip["duration"] = time_value_to_frames(cmd["duration"], fps, field_name="duration")
        return

    if op == "set_audio_mix":
        cid = cmd.get("clip_id")
        found = proj.find_clip_with_track(str(cid))
        if found is None:
            raise FrehmError("FREHM_E_NOT_FOUND", f"Clip not found: {cid!r}")
        track, clip = found
        if track["kind"] == "video":
            if "gain_db" in cmd:
                clip["audio_gain_db"] = float(cmd["gain_db"])
            if "muted" in cmd:
                clip["audio_muted"] = bool(cmd["muted"])
            if "fade_in_ms" in cmd:
                clip["audio_fade_in_ms"] = float(cmd["fade_in_ms"])
                clip.pop("audio_fade_in_offset_ms", None)
            if "fade_out_ms" in cmd:
                clip["audio_fade_out_ms"] = float(cmd["fade_out_ms"])
                clip.pop("audio_fade_out_tail_ms", None)
        else:
            if "gain_db" in cmd:
                clip["gain_db"] = float(cmd["gain_db"])
            if "pan" in cmd:
                clip["pan"] = float(cmd["pan"])
            if "muted" in cmd:
                clip["muted"] = bool(cmd["muted"])
            if "fade_in_ms" in cmd:
                clip["fade_in_ms"] = float(cmd["fade_in_ms"])
                clip.pop("fade_in_offset_ms", None)
            if "fade_out_ms" in cmd:
                clip["fade_out_ms"] = float(cmd["fade_out_ms"])
                clip.pop("fade_out_tail_ms", None)
        return

    raise FrehmError("FREHM_E_SCHEMA_INVALID", f"Unsupported command op: {op!r}")


def apply_commands(
    project: Project,
    commands: Sequence[dict[str, Any]],
    *,
    expected_revision: int | None = None,
    record_history: bool = True,
) -> dict[str, Any]:
    """Atomically apply a batch of commands; rolls back completely on ANY error."""
    if expected_revision is not None and project.revision != int(expected_revision):
        raise FrehmError(
            "FREHM_E_REVISION_CONFLICT",
            f"Expected revision {expected_revision}, but project is at revision {project.revision}",
            details={"expected_revision": int(expected_revision), "actual_revision": project.revision},
        )
    if not isinstance(commands, (list, tuple)):
        raise FrehmError("FREHM_E_SCHEMA_INVALID", "commands must be a list of command objects")

    pre_snap = _snapshot_state(project)
    staging = project.clone()

    for idx, cmd in enumerate(commands):
        try:
            _apply_single_command(staging, cmd)
        except FrehmError as exc:
            raise FrehmError(
                "FREHM_E_BATCH_ROLLED_BACK",
                f"Command #{idx} ({cmd.get('op') if isinstance(cmd, dict) else '?'}) failed; batch rolled back: {exc.message}",
                details={"failed_index": idx, "cause": exc.to_dict()},
            ) from exc
        except Exception as exc:
            raise FrehmError(
                "FREHM_E_BATCH_ROLLED_BACK",
                f"Command #{idx} raised unexpected error; batch rolled back: {exc}",
                details={"failed_index": idx, "cause": {"code": "FREHM_E_INTERNAL", "message": str(exc)}},
            ) from exc

    # Advance staging revision BEFORE validation so summary.revision matches committed revision!
    staging.revision += 1
    normalize_project_data(staging.data)
    val = validate_project(staging, check_assets_exist=False)
    if not val["ok"]:
        raise FrehmError(
            "FREHM_E_BATCH_ROLLED_BACK",
            f"Post-batch validation failed ({len(val['errors'])} error(s)); batch rolled back",
            details={"validation_errors": val["errors"]},
        )

    _restore_state(project, _snapshot_state(staging))
    if record_history:
        hist = project.history
        hist["undo_stack"].append(pre_snap)
        if len(hist["undo_stack"]) > MAX_HISTORY_DEPTH:
            del hist["undo_stack"][: len(hist["undo_stack"]) - MAX_HISTORY_DEPTH]
        hist["redo_stack"].clear()
    project.revision = staging.revision

    return {
        "ok": True,
        "revision": project.revision,
        "commands_applied": len(commands),
        "summary": val["summary"],
    }


def undo(project: Project) -> dict[str, Any]:
    hist = project.history
    if not hist["undo_stack"]:
        raise FrehmError("FREHM_E_HISTORY_EMPTY", "Undo stack is empty")
    current_snap = _snapshot_state(project)
    prev_snap = hist["undo_stack"].pop()
    hist["redo_stack"].append(current_snap)
    _restore_state(project, prev_snap)
    project.revision += 1
    val = validate_project(project, check_assets_exist=False)
    return {
        "ok": True,
        "action": "undo",
        "revision": project.revision,
        "undo_remaining": len(hist["undo_stack"]),
        "redo_remaining": len(hist["redo_stack"]),
        "summary": val["summary"],
    }


def redo(project: Project) -> dict[str, Any]:
    hist = project.history
    if not hist["redo_stack"]:
        raise FrehmError("FREHM_E_HISTORY_EMPTY", "Redo stack is empty")
    current_snap = _snapshot_state(project)
    next_snap = hist["redo_stack"].pop()
    hist["undo_stack"].append(current_snap)
    _restore_state(project, next_snap)
    project.revision += 1
    val = validate_project(project, check_assets_exist=False)
    return {
        "ok": True,
        "action": "redo",
        "revision": project.revision,
        "undo_remaining": len(hist["undo_stack"]),
        "redo_remaining": len(hist["redo_stack"]),
        "summary": val["summary"],
    }


@contextlib.contextmanager
def project_file_lock(path: str | Path) -> Iterator[None]:
    """Acquire an exclusive POSIX flock on the sibling lockfile for race-free read-modify-write CAS."""
    target = check_safe_output_path(path)
    parent = target.parent.resolve()
    parent.mkdir(parents=True, exist_ok=True)
    lock_path = parent / f".{target.name}.lock"
    if lock_path.is_symlink():
        raise FrehmError("FREHM_E_OVERWRITE_PROTECTED", f"Refusing to use symlinked lockfile: {lock_path}", path=str(lock_path))
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def transactional_project_update(path: str | Path, fn: Callable[[Project], _T]) -> _T:
    """Execute load -> fn(project) -> atomic save under an exclusive OS file lock (zero race conditions)."""
    with project_file_lock(path):
        proj = load_project(path)
        result = fn(proj)
        save_project(proj, path, _already_locked=True)
        return result


def save_project(
    project: Project,
    path: str | Path,
    *,
    create_only: bool = False,
    _already_locked: bool = False,
) -> Path:
    """Atomically save normalized project JSON, protecting symlinks, existing files (if create_only), and source assets."""
    raw_dst = check_safe_output_path(path)

    dst = raw_dst.resolve()
    if create_only and dst.exists():
        raise FrehmError(
            "FREHM_E_OVERWRITE_PROTECTED",
            f"Project file already exists (pass --force to overwrite): {dst}",
            path=str(dst),
        )
    protected = project.referenced_asset_paths()
    if dst in protected:
        raise FrehmError(
            "FREHM_E_OVERWRITE_PROTECTED",
            f"Refusing to overwrite referenced source media asset: {dst}",
            path=str(dst),
        )

    def _write_unlocked() -> Path:
        if create_only and dst.exists():
            raise FrehmError(
                "FREHM_E_OVERWRITE_PROTECTED",
                f"Project file already exists (pass --force to overwrite): {dst}",
                path=str(dst),
            )
        normalize_project_data(project.data)
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.parent / f".{dst.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
        payload = json.dumps(project.data, ensure_ascii=False, indent=2) + "\n"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, dst)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
        project.base_dir = dst.parent
        project.project_path = dst
        return dst

    if _already_locked:
        return _write_unlocked()
    with project_file_lock(dst):
        return _write_unlocked()


def load_project(path: str | Path) -> Project:
    """Load, normalize rational time fields, and validate a versioned Frehm project JSON file."""
    src = Path(path).resolve()
    if not src.is_file():
        raise FrehmError("FREHM_E_MEDIA_MISSING", f"Project file not found: {src}", path=str(src))
    try:
        raw = json.loads(src.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise FrehmError("FREHM_E_SCHEMA_INVALID", f"Malformed project JSON: {exc}", path=str(src)) from exc
    if not isinstance(raw, dict):
        raise FrehmError("FREHM_E_SCHEMA_INVALID", "Project JSON root must be an object", path=str(src))
    proj = Project(raw, base_dir=src.parent, project_path=src)
    val = validate_project(proj, check_assets_exist=False)
    if not val["ok"]:
        raise FrehmError(
            "FREHM_E_SCHEMA_INVALID",
            f"Invalid project file ({len(val['errors'])} error(s))",
            path=str(src),
            details={"validation_errors": val["errors"]},
        )
    return proj

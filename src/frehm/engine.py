"""Frehm rendering engine: mixed-FPS AV sync, split invariance, streaming audio/decoders, VFR passthrough, chunk cache, atomic publish."""

from __future__ import annotations

import os
import queue
import re
import resource
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Any, Callable, Iterator

import numpy as np

from frehm.cache import ChunkCache, pid_is_alive, sha256_file_streaming
from frehm.core.audio import AudioMixItem, StreamingAudioSpec, mix_audio_to_wav_streaming, mix_audio_tracks
from frehm.core.compositor import blend_rgba_onto_rgb, compute_fade_opacity, evaluate_keyframes, resolve_anchor
from frehm.core.spatial import apply_spatial_transform, resize_bilinear, resolve_spatial_crop
from frehm.core.text import render_text_rgba
from frehm.errors import FrehmError
from frehm.media_io import (
    FFmpegMediaIO,
    MediaProbe,
    PngImageIO,
    RawCaptureSink,
    VideoFrameReader,
    check_safe_output_path,
)
from frehm.model import Project, normalize_project_data, parse_speed_fraction, validate_project
from frehm.native import load_native_lib, native_cpu_info, native_yuv420p_rotate_crop_resize_lanczos3
from frehm.native.metal import MetalLayerOp, load_metal_lib, metal_compose_frame, metal_gpu_info, metal_is_loaded, require_metal_gpu
from frehm.timebase import RationalTime, parse_rational, round_half_away_from_zero, select_source_frame_index


VALID_BACKENDS = ("auto", "gpu", "cpu")
MAX_ALLOWED_RETRIES = 5
_NON_RETRYABLE_ERROR_CODES = frozenset(
    {
        "FREHM_E_CANCELLED",
        "FREHM_E_TIMEOUT",
        "FREHM_E_RESOURCE_LIMIT",
        "FREHM_E_SCHEMA_INVALID",
        "FREHM_E_INVALID_RANGE",
        "FREHM_E_OVERWRITE_PROTECTED",
        "FREHM_E_MEDIA_MISSING",
        "FREHM_E_GPU_UNAVAILABLE",
        "FREHM_E_CACHE_UNSAFE_DIR",
        "FREHM_E_NOT_FOUND",
        "FREHM_E_DUPLICATE_ID",
        "FREHM_E_REVISION_CONFLICT",
    }
)
_STALE_AUDIO_TEMP_RE = re.compile(r"^\.audio_(\d+)_[0-9a-f]{8}\.wav$")


def _cleanup_stale_output_temps(dst: Path) -> int:
    """Clean orphaned staging `.part.<dead_pid>.*` (for this output) and `.audio_<dead_pid>_*.wav` files."""
    parent = dst.parent
    if not parent.is_dir():
        return 0
    part_re = re.compile(rf"^\.{re.escape(dst.name)}\.part\.(\d+)\.[0-9a-f]{{8}}{re.escape(dst.suffix)}$")
    my_pid = os.getpid()
    cleaned = 0
    try:
        entries = list(parent.iterdir())
    except OSError:
        return 0
    for entry in entries:
        if entry.is_symlink() or not entry.is_file():
            continue
        m = part_re.match(entry.name) or _STALE_AUDIO_TEMP_RE.match(entry.name)
        if not m:
            continue
        owner_pid = int(m.group(1))
        if owner_pid == my_pid or pid_is_alive(owner_pid):
            continue
        try:
            entry.unlink()
            cleaned += 1
        except OSError:
            pass
    return cleaned


def _validate_backend(backend: str) -> str:
    b = str(backend or "auto").strip().lower()
    if b not in VALID_BACKENDS:
        raise FrehmError("FREHM_E_SCHEMA_INVALID", f"Unsupported backend={backend!r}; expected one of {VALID_BACKENDS}")
    return b


def _resolve_crop_for_metal(
    src_w: int,
    src_h: int,
    rotation_deg: int,
    crop: tuple[int, int, int, int] | None,
    target_w: int,
    target_h: int,
    resize_mode: str,
) -> tuple[tuple[int, int, int, int], int, int, int, int]:
    """Return ((crop_x, crop_y, crop_w, crop_h), offset_x, offset_y, draw_w, draw_h) for MetalLayerOp."""
    deg = int(rotation_deg) % 360
    rot_w, rot_h = (src_h, src_w) if deg in (90, 270) else (src_w, src_h)
    if crop is not None:
        cx0 = max(0, min(rot_w - 1, int(crop[0])))
        cy0 = max(0, min(rot_h - 1, int(crop[1])))
        cx1 = max(cx0 + 1, min(rot_w, cx0 + int(crop[2])))
        cy1 = max(cy0 + 1, min(rot_h, cy0 + int(crop[3])))
        cw, ch_h = cx1 - cx0, cy1 - cy0
    else:
        cx0, cy0, cw, ch_h = 0, 0, rot_w, rot_h

    if resize_mode == "cover":
        src_ar = cw / float(ch_h)
        dst_ar = target_w / float(target_h)
        if src_ar > dst_ar:
            new_w = max(1, int(round(ch_h * dst_ar)))
            cx0 = cx0 + (cw - new_w) // 2
            cw = new_w
        elif src_ar < dst_ar:
            new_h = max(1, int(round(cw / dst_ar)))
            cy0 = cy0 + (ch_h - new_h) // 2
            ch_h = new_h
        return (cx0, cy0, cw, ch_h), 0, 0, target_w, target_h

    if resize_mode == "contain":
        scale = min(target_w / float(cw), target_h / float(ch_h))
        nw = max(1, min(target_w, int(round(cw * scale))))
        nh = max(1, min(target_h, int(round(ch_h * scale))))
        ox = (target_w - nw) // 2
        oy = (target_h - nh) // 2
        return (cx0, cy0, cw, ch_h), ox, oy, nw, nh

    return (cx0, cy0, cw, ch_h), 0, 0, target_w, target_h


@dataclass
class RenderOptions:
    codec: str = "libx264"
    preset: str = "medium"
    crf: int = 18
    lossless: bool = False
    pixel_format: str | None = None
    bframes: int = 0
    gop_size: int | None = None
    timing_mode: str | None = None  # None -> use project.canvas.timing_mode ("cfr" | "vfr_passthrough")
    audio_bitrate: str = "192k"
    chunk_frames: int = 60
    anti_clip: bool = True
    audio_only: bool = False
    max_retries: int = 1
    scale: float = 1.0
    start_frame: int = 0
    end_frame: int | None = None
    backend: str = "auto"  # "auto" | "gpu" | "cpu"
    timeout_s: float | None = None  # optional enforced wall-clock timeout in seconds


@dataclass
class RenderResult:
    ok: bool
    output_path: str
    frames_rendered: int
    total_frames: int
    chunks_rendered: int
    chunks_reused: int
    has_audio: bool
    width: int
    height: int
    fps_num: int
    fps_den: int
    duration_s: float
    wall_s: float
    peak_rss_mb: float
    sha256: str = ""
    timing_mode: str = "cfr"
    peak_open_decoders: int = 0
    stage_timings: dict[str, float] = field(default_factory=dict)
    backend_requested: str = "auto"
    backend_used: str = "cpu"
    gpu_device_name: str | None = None
    gpu_dispatches: int = 0
    gpu_frames_rendered: int = 0
    gpu_kernel_ms: float = 0.0
    retries_used: int = 0
    corrupt_chunks_rebuilt: int = 0
    stale_temps_cleaned: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "output_path": self.output_path,
            "frames_rendered": self.frames_rendered,
            "total_frames": self.total_frames,
            "chunks_rendered": self.chunks_rendered,
            "chunks_reused": self.chunks_reused,
            "has_audio": self.has_audio,
            "width": self.width,
            "height": self.height,
            "fps_num": self.fps_num,
            "fps_den": self.fps_den,
            "duration_s": self.duration_s,
            "wall_s": self.wall_s,
            "peak_rss_mb": self.peak_rss_mb,
            "sha256": self.sha256,
            "timing_mode": self.timing_mode,
            "peak_open_decoders": self.peak_open_decoders,
            "stage_timings": self.stage_timings,
            "backend_requested": self.backend_requested,
            "backend_used": self.backend_used,
            "gpu_device_name": self.gpu_device_name,
            "gpu_dispatches": self.gpu_dispatches,
            "gpu_frames_rendered": self.gpu_frames_rendered,
            "gpu_kernel_ms": self.gpu_kernel_ms,
            "retries_used": self.retries_used,
            "corrupt_chunks_rebuilt": self.corrupt_chunks_rebuilt,
            "stale_temps_cleaned": self.stale_temps_cleaned,
        }


def _current_rss_mb() -> float:
    ru = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if sys.platform == "darwin":
        return float(ru) / (1024.0 * 1024.0)
    return float(ru) / 1024.0


def _even_dim(val: int) -> int:
    v = max(2, int(val))
    return v if v % 2 == 0 else v + 1


def _probe_with_optional_vfr(media_io: Any, path: Path | str, *, collect_vfr_pts: bool = False) -> MediaProbe:
    try:
        return media_io.probe_media(path, collect_vfr_pts=collect_vfr_pts)
    except TypeError:
        return media_io.probe_media(path)


class _RenderContext:
    """Per-render resource manager that immediately closes finished video decoders to keep FDs/RAM bounded."""

    def __init__(
        self,
        project: Project,
        media_io: Any,
        *,
        scale: float = 1.0,
        probes: dict[str, MediaProbe] | None = None,
        backend: str = "auto",
    ) -> None:
        self.project = project
        self.media_io = media_io
        self.scale = float(scale)
        self.backend_requested = _validate_backend(backend)
        if self.backend_requested == "gpu":
            require_metal_gpu()
            self.metal_available = True
            self._metal_checked = True
        elif self.backend_requested == "cpu":
            self.metal_available = False
            self._metal_checked = True
        else:
            # Lazy-init Metal only when a frame actually qualifies for GPU acceleration
            self.metal_available = False
            self._metal_checked = False
        self.gpu_frames_used: int = 0
        self.cpu_frames_used: int = 0
        self.fps = project.fps_fraction()
        self.rt = RationalTime(self.fps)

        base_w = int(project.canvas["width"])
        base_h = int(project.canvas["height"])
        if abs(self.scale - 1.0) < 1e-6:
            self.out_w = base_w
            self.out_h = base_h
        else:
            self.out_w = _even_dim(int(round(base_w * self.scale)))
            self.out_h = _even_dim(int(round(base_h * self.scale)))

        self.bg_rgb = tuple(int(c) for c in project.canvas.get("bg_rgb", [0, 0, 0]))
        self.probes: dict[str, MediaProbe] = probes if probes is not None else {}
        self.video_readers: dict[str, VideoFrameReader] = {}
        self.clip_end_frames: dict[str, int] = {}
        self.peak_open_decoders: int = 0
        self.image_cache: dict[str, np.ndarray] = {}
        self.static_clip_rgba: dict[str, np.ndarray] = {}
        self.subtitle_rgba: dict[str, np.ndarray] = {}

    def close(self) -> None:
        for reader in self.video_readers.values():
            try:
                reader.close()
            except Exception:
                pass
        self.video_readers.clear()
        self.clip_end_frames.clear()
        self.image_cache.clear()
        self.static_clip_rgba.clear()
        self.subtitle_rgba.clear()

    def __enter__(self) -> _RenderContext:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def evict_finished_decoders(self, current_frame: int) -> None:
        """Close and release decoders for any video clip that has already ended before current_frame."""
        expired = [cid for cid, end_f in self.clip_end_frames.items() if current_frame >= end_f]
        for cid in expired:
            reader = self.video_readers.pop(cid, None)
            self.clip_end_frames.pop(cid, None)
            if reader is not None:
                try:
                    reader.close()
                except Exception:
                    pass

    def get_probe(self, asset_id: str, *, collect_vfr_pts: bool = False) -> MediaProbe:
        if asset_id not in self.probes or (collect_vfr_pts and not self.probes[asset_id].vfr_pts_ticks):
            asset = self.project.assets[asset_id]
            rp = self.project.resolve_asset_path(str(asset["path"]))
            self.probes[asset_id] = _probe_with_optional_vfr(self.media_io, rp, collect_vfr_pts=collect_vfr_pts)
        return self.probes[asset_id]

    def get_video_reader(
        self,
        clip_id: str,
        asset_id: str,
        clip_end_frame: int,
        *,
        prefer_yuv420p: bool = False,
    ) -> tuple[VideoFrameReader, MediaProbe]:
        probe = self.get_probe(asset_id)
        if clip_id not in self.video_readers:
            asset = self.project.assets[asset_id]
            rp = self.project.resolve_asset_path(str(asset["path"]))
            use_yuv = (
                prefer_yuv420p
                and isinstance(self.media_io, FFmpegMediaIO)
                and not self.metal_available
                and probe.pix_fmt == "yuv420p"
                and (probe.width % 2 == 0)
                and (probe.height % 2 == 0)
                and (probe.width * probe.height >= 921_600)
                and load_native_lib() is not None
            )
            if use_yuv:
                self.video_readers[clip_id] = self.media_io.open_video_reader(rp, probe=probe, raw_yuv420p=True)
            else:
                self.video_readers[clip_id] = self.media_io.open_video_reader(rp, probe=probe)
            self.clip_end_frames[clip_id] = int(clip_end_frame)
            if len(self.video_readers) > self.peak_open_decoders:
                self.peak_open_decoders = len(self.video_readers)
        return self.video_readers[clip_id], probe

    def get_image_rgba(self, asset_id: str) -> np.ndarray:
        if asset_id not in self.image_cache:
            asset = self.project.assets[asset_id]
            rp = self.project.resolve_asset_path(str(asset["path"]))
            self.image_cache[asset_id] = self.media_io.read_image_rgba(rp)
        return self.image_cache[asset_id]

    def get_subtitle_rgba(self, clip: dict[str, Any]) -> np.ndarray:
        cid = str(clip["id"])
        if cid not in self.subtitle_rgba:
            font_path: Path | None = None
            if clip.get("font_path"):
                rp = self.project.resolve_asset_path(str(clip["font_path"]))
                font_path = rp if isinstance(rp, Path) else Path(str(rp))
            fg = tuple(int(c) for c in clip.get("fg_rgb", [255, 255, 255]))
            bg_raw = clip.get("bg_rgba")
            bg = tuple(int(c) for c in bg_raw) if bg_raw is not None else None
            st_rgb = tuple(int(c) for c in clip.get("stroke_rgb", [0, 0, 0]))
            fsize = max(8, int(round(int(clip.get("font_size", 28)) * self.scale)))
            max_w = clip.get("max_width")
            if max_w is not None:
                max_w = max(16, int(round(int(max_w) * self.scale)))
            self.subtitle_rgba[cid] = render_text_rgba(
                str(clip["text"]),
                font_size=fsize,
                max_width=max_w,
                align=str(clip.get("align", "left")),
                fg_rgb=(fg[0], fg[1], fg[2]),
                bg_rgba=(bg[0], bg[1], bg[2], bg[3]) if bg is not None else None,
                stroke_px=max(0, int(round(int(clip.get("stroke_px", 1)) * self.scale))),
                stroke_rgb=(st_rgb[0], st_rgb[1], st_rgb[2]),
                char_spacing=max(0, int(round(int(clip.get("char_spacing", 2)) * self.scale))),
                line_spacing=max(0, int(round(int(clip.get("line_spacing", 6)) * self.scale))),
                pad_x=max(0, int(round(int(clip.get("pad_x", 10)) * self.scale))),
                pad_y=max(0, int(round(int(clip.get("pad_y", 6)) * self.scale))),
                font_path=font_path,
            )
        return self.subtitle_rgba[cid]

    def _select_video_frame_for_clip(self, clip: dict[str, Any], local_f: int) -> np.ndarray:
        clip_end_f = int(clip["timeline_start"]) + int(clip["duration"])
        reader, probe = self.get_video_reader(str(clip["id"]), str(clip["asset_id"]), clip_end_f)
        sel_mode = str(clip.get("frame_selection_mode", "pts"))
        raw_si = clip.get("source_in", 0)
        raw_so = clip.get("source_out")
        phase = parse_rational(clip.get("source_in_phase_frames", 0), field_name="source_in_phase_frames")
        sp_frac = parse_speed_fraction(clip.get("speed", 1.0))

        if sel_mode == "index":
            si = int(raw_si) if isinstance(raw_si, int) else round_half_away_from_zero(parse_rational(raw_si) * probe.fps)
            so = (
                (int(raw_so) if isinstance(raw_so, int) else round_half_away_from_zero(parse_rational(raw_so) * probe.fps))
                if raw_so is not None
                else max(1, probe.frame_count)
            )
            exact_idx = Fraction(si, 1) + phase + Fraction(local_f, 1) * sp_frac
            src_idx = max(si, min(min(so - 1, max(0, probe.frame_count - 1)), exact_idx.numerator // exact_idx.denominator))
        else:
            si_frame = int(raw_si) if isinstance(raw_si, int) else 0
            si_sec = None if isinstance(raw_si, int) else parse_rational(raw_si, field_name="source_in")
            so_frame = int(raw_so) if isinstance(raw_so, int) else None
            so_sec = None if (raw_so is None or isinstance(raw_so, int)) else parse_rational(raw_so, field_name="source_out")
            src_idx = select_source_frame_index(
                local_timeline_frame=local_f,
                timeline_fps=self.fps,
                source_in_frame=si_frame,
                source_out_frame=so_frame,
                source_in_phase_frames=phase,
                source_in_sec=si_sec,
                source_out_sec=so_sec,
                speed=sp_frac,
                source_fps=probe.fps,
                source_frame_count=max(1, probe.frame_count),
                source_vfr_pts=probe.vfr_pts_ticks if probe.is_vfr and probe.vfr_pts_ticks else None,
                source_time_base=probe.vfr_time_base if probe.is_vfr and probe.vfr_pts_ticks else None,
            )
        return reader.get_frame(src_idx)

    def _compose_frame_metal(
        self,
        layers: list[tuple[int, int, int, int, dict[str, Any], dict[str, Any]]],
        frame_index: int,
    ) -> np.ndarray:
        metal_ops: list[MetalLayerOp] = []
        for _tz, _cz, _ti, _ci, track, clip in layers:
            tkind = track["kind"]
            local_f = frame_index - int(clip["timeline_start"])
            dur = int(clip["duration"])
            fade_mult = compute_fade_opacity(
                local_f,
                dur,
                int(clip.get("fade_in_frames", 0)),
                int(clip.get("fade_out_frames", 0)),
                fade_in_offset_frames=int(clip.get("fade_in_offset_frames", 0)),
                fade_out_tail_frames=int(clip.get("fade_out_tail_frames", 0)),
            )
            trans = clip.get("transition_in")
            if isinstance(trans, dict) and trans.get("type") == "crossfade":
                tdur = int(trans.get("duration_frames", 0))
                if tdur > 0 and local_f < tdur:
                    fade_mult *= (local_f + 1) / float(tdur + 1)
            if fade_mult <= 0.0:
                continue

            if tkind == "video":
                src_rgb = self._select_video_frame_for_clip(clip, local_f)
                tr = clip.get("transform", {})
                base_tw = int(tr.get("width", int(self.project.canvas["width"])))
                base_th = int(tr.get("height", int(self.project.canvas["height"])))
                tw = max(1, int(round(base_tw * self.scale)))
                th = max(1, int(round(base_th * self.scale)))
                kf_vals = evaluate_keyframes(
                    clip.get("keyframes", []),
                    local_f,
                    defaults={
                        "x": float(tr.get("x", 0)),
                        "y": float(tr.get("y", 0)),
                        "opacity": float(tr.get("opacity", 1.0)),
                        "scale": 1.0,
                    },
                )
                eff_opacity = max(0.0, min(1.0, kf_vals["opacity"] * fade_mult))
                if eff_opacity <= 0.0:
                    continue
                kscale = max(0.01, float(kf_vals["scale"]))
                final_w = max(1, int(round(tw * kscale)))
                final_h = max(1, int(round(th * kscale)))
                crop_raw = tr.get("crop")
                crop_tuple = (int(crop_raw[0]), int(crop_raw[1]), int(crop_raw[2]), int(crop_raw[3])) if crop_raw is not None else None
                rot_deg = int(tr.get("rotation_deg", 0))
                rmode = str(tr.get("resize_mode", "exact"))
                eff_crop, ox, oy, draw_w, draw_h = _resolve_crop_for_metal(
                    src_rgb.shape[1], src_rgb.shape[0], rot_deg, crop_tuple, final_w, final_h, rmode
                )
                px = int(round(kf_vals["x"] * self.scale))
                py = int(round(kf_vals["y"] * self.scale))
                x0, y0 = resolve_anchor(str(tr.get("anchor", "top_left")), px, py, final_w, final_h)
                metal_ops.append(
                    MetalLayerOp(
                        image=src_rgb,
                        dst_x=x0 + ox,
                        dst_y=y0 + oy,
                        dst_w=draw_w,
                        dst_h=draw_h,
                        rotation_deg=rot_deg,
                        crop=eff_crop,
                        opacity=eff_opacity,
                    )
                )
            elif tkind == "image":
                raw_rgba = self.get_image_rgba(str(clip["asset_id"]))
                kf_vals = evaluate_keyframes(
                    clip.get("keyframes", []),
                    local_f,
                    defaults={
                        "x": float(clip.get("x", 0)),
                        "y": float(clip.get("y", 0)),
                        "opacity": float(clip.get("opacity", 1.0)),
                        "scale": 1.0,
                    },
                )
                eff_opacity = max(0.0, min(1.0, kf_vals["opacity"] * fade_mult))
                if eff_opacity <= 0.0:
                    continue
                kscale = max(0.01, float(kf_vals["scale"]))
                base_tw = int(clip.get("width", raw_rgba.shape[1]))
                base_th = int(clip.get("height", raw_rgba.shape[0]))
                final_w = max(1, int(round(base_tw * self.scale * kscale)))
                final_h = max(1, int(round(base_th * self.scale * kscale)))
                crop_raw = clip.get("crop")
                crop_tuple = (int(crop_raw[0]), int(crop_raw[1]), int(crop_raw[2]), int(crop_raw[3])) if crop_raw is not None else None
                rot_deg = int(clip.get("rotation_deg", 0))
                rmode = str(clip.get("resize_mode", "exact"))
                eff_crop, ox, oy, draw_w, draw_h = _resolve_crop_for_metal(
                    raw_rgba.shape[1], raw_rgba.shape[0], rot_deg, crop_tuple, final_w, final_h, rmode
                )
                px = int(round(kf_vals["x"] * self.scale))
                py = int(round(kf_vals["y"] * self.scale))
                x0, y0 = resolve_anchor(str(clip.get("anchor", "top_left")), px, py, final_w, final_h)
                metal_ops.append(
                    MetalLayerOp(
                        image=raw_rgba,
                        dst_x=x0 + ox,
                        dst_y=y0 + oy,
                        dst_w=draw_w,
                        dst_h=draw_h,
                        rotation_deg=rot_deg,
                        crop=eff_crop,
                        opacity=eff_opacity,
                    )
                )
            elif tkind == "subtitle":
                sub_rgba = self.get_subtitle_rgba(clip)
                kf_vals = evaluate_keyframes(
                    clip.get("keyframes", []),
                    local_f,
                    defaults={
                        "x": float(clip.get("x", 40)),
                        "y": float(clip.get("y", 40)),
                        "opacity": float(clip.get("opacity", 1.0)),
                        "scale": 1.0,
                    },
                )
                eff_opacity = max(0.0, min(1.0, kf_vals["opacity"] * fade_mult))
                if eff_opacity <= 0.0:
                    continue
                kscale = max(0.01, float(kf_vals["scale"]))
                final_w = max(1, int(round(sub_rgba.shape[1] * kscale)))
                final_h = max(1, int(round(sub_rgba.shape[0] * kscale)))
                px = int(round(kf_vals["x"] * self.scale))
                py = int(round(kf_vals["y"] * self.scale))
                x0, y0 = resolve_anchor(str(clip.get("anchor", "top_left")), px, py, final_w, final_h)
                metal_ops.append(
                    MetalLayerOp(
                        image=sub_rgba,
                        dst_x=x0,
                        dst_y=y0,
                        dst_w=final_w,
                        dst_h=final_h,
                        rotation_deg=0,
                        crop=None,
                        opacity=eff_opacity,
                    )
                )

        self.gpu_frames_used += 1
        return metal_compose_frame(
            width=self.out_w,
            height=self.out_h,
            bg_rgb=(self.bg_rgb[0], self.bg_rgb[1], self.bg_rgb[2]),
            layers=metal_ops,
        )

    def compose_frame(self, frame_index: int, *, dst_canvas: np.ndarray | None = None) -> np.ndarray:
        self.evict_finished_decoders(frame_index)

        layers: list[tuple[int, int, int, int, dict[str, Any], dict[str, Any]]] = []
        for ti, track in enumerate(self.project.tracks):
            tkind = track.get("kind")
            if tkind == "audio" or track.get("muted", False):
                continue
            tz = int(track.get("z_index", 0))
            for ci, clip in enumerate(track.get("clips", [])):
                st = int(clip["timeline_start"])
                dur = int(clip["duration"])
                if st <= frame_index < st + dur:
                    cz = int(clip.get("z_index", 0))
                    layers.append((tz, cz, ti, ci, track, clip))

        layers.sort(key=lambda item: (item[0], item[1], item[2], item[3]))

        if self.backend_requested == "gpu":
            return self._compose_frame_metal(layers, frame_index)
        if self.backend_requested == "auto":
            # Empirically, Metal GPU wins decisively on >=1080p multi-layer or >=1080p rotated/cropped/scaled
            # workloads (e.g. 4K->1080x1920 Lanczos-3), whereas <=720p single/few-layer frames are faster
            # with C11 in-place CPU blending without RGB24<->RGBA upload/download round-trips.
            out_px = self.out_w * self.out_h
            wants_gpu = False
            if out_px >= 1920 * 1080:
                if len(layers) >= 2:
                    wants_gpu = True
                elif len(layers) == 1:
                    _tz, _cz, _ti, _ci, trk, clp = layers[0]
                    if trk["kind"] == "video":
                        tr = clp.get("transform", {})
                        if int(tr.get("rotation_deg", 0)) % 360 != 0 or tr.get("crop") is not None:
                            wants_gpu = True
            if wants_gpu:
                if not self._metal_checked:
                    self.metal_available = load_metal_lib() is not None
                    self._metal_checked = True
                if self.metal_available:
                    return self._compose_frame_metal(layers, frame_index)

        self.cpu_frames_used += 1
        if (
            dst_canvas is not None
            and dst_canvas.dtype == np.uint8
            and dst_canvas.shape == (self.out_h, self.out_w, 3)
            and dst_canvas.flags["C_CONTIGUOUS"]
        ):
            canvas = dst_canvas
        else:
            canvas = np.empty((self.out_h, self.out_w, 3), dtype=np.uint8)
        skip_bg = False
        if layers:
            _tz0, _cz0, _ti0, _ci0, trk0, clp0 = layers[0]
            if trk0["kind"] == "video":
                tr0 = clp0.get("transform", {})
                rm0 = str(tr0.get("resize_mode", "exact"))
                if (
                    rm0 in ("exact", "stretch", "cover")
                    and float(tr0.get("opacity", 1.0)) >= 0.9999
                    and int(clp0.get("fade_in_frames", 0)) == 0
                    and int(clp0.get("fade_out_frames", 0)) == 0
                    and not clp0.get("keyframes")
                    and (not isinstance(clp0.get("transition_in"), dict) or clp0["transition_in"].get("type", "none") == "none")
                    and int(tr0.get("x", 0)) == 0
                    and int(tr0.get("y", 0)) == 0
                    and str(tr0.get("anchor", "top_left")) == "top_left"
                    and int(round(int(tr0.get("width", int(self.project.canvas["width"]))) * self.scale)) == self.out_w
                    and int(round(int(tr0.get("height", int(self.project.canvas["height"]))) * self.scale)) == self.out_h
                ):
                    skip_bg = True
        if not skip_bg:
            if self.bg_rgb == (0, 0, 0):
                canvas.fill(0)
            else:
                canvas[:, :, 0] = self.bg_rgb[0]
                canvas[:, :, 1] = self.bg_rgb[1]
                canvas[:, :, 2] = self.bg_rgb[2]

        for _tz, _cz, _ti, _ci, track, clip in layers:
            tkind = track["kind"]
            local_f = frame_index - int(clip["timeline_start"])
            dur = int(clip["duration"])

            fade_mult = compute_fade_opacity(
                local_f,
                dur,
                int(clip.get("fade_in_frames", 0)),
                int(clip.get("fade_out_frames", 0)),
                fade_in_offset_frames=int(clip.get("fade_in_offset_frames", 0)),
                fade_out_tail_frames=int(clip.get("fade_out_tail_frames", 0)),
            )
            trans = clip.get("transition_in")
            if isinstance(trans, dict) and trans.get("type") == "crossfade":
                tdur = int(trans.get("duration_frames", 0))
                if tdur > 0 and local_f < tdur:
                    fade_mult *= (local_f + 1) / float(tdur + 1)

            if fade_mult <= 0.0:
                continue

            if tkind == "video":
                self._composite_video_clip(canvas, clip, local_f, fade_mult)
            elif tkind == "image":
                self._composite_image_clip(canvas, clip, local_f, fade_mult)
            elif tkind == "subtitle":
                self._composite_subtitle_clip(canvas, clip, local_f, fade_mult)

        return canvas

    def _composite_video_clip(self, canvas: np.ndarray, clip: dict[str, Any], local_f: int, fade_mult: float) -> None:
        clip_end_f = int(clip["timeline_start"]) + int(clip["duration"])
        tr = clip.get("transform", {})
        rot_deg = int(tr.get("rotation_deg", 0))
        resize_mode = str(tr.get("resize_mode", "exact"))
        prefer_yuv = (rot_deg % 360 in (0, 90, 270)) and resize_mode in ("exact", "stretch", "cover")
        reader, probe = self.get_video_reader(str(clip["id"]), str(clip["asset_id"]), clip_end_f, prefer_yuv420p=prefer_yuv)
        sel_mode = str(clip.get("frame_selection_mode", "pts"))
        raw_si = clip.get("source_in", 0)
        raw_so = clip.get("source_out")
        phase = parse_rational(clip.get("source_in_phase_frames", 0), field_name="source_in_phase_frames")
        sp_frac = parse_speed_fraction(clip.get("speed", 1.0))

        if sel_mode == "index":
            si = int(raw_si) if isinstance(raw_si, int) else round_half_away_from_zero(parse_rational(raw_si) * probe.fps)
            so = (
                (int(raw_so) if isinstance(raw_so, int) else round_half_away_from_zero(parse_rational(raw_so) * probe.fps))
                if raw_so is not None
                else max(1, probe.frame_count)
            )
            exact_idx = Fraction(si, 1) + phase + Fraction(local_f, 1) * sp_frac
            src_idx = max(si, min(min(so - 1, max(0, probe.frame_count - 1)), exact_idx.numerator // exact_idx.denominator))
        else:
            si_frame = int(raw_si) if isinstance(raw_si, int) else 0
            si_sec = None if isinstance(raw_si, int) else parse_rational(raw_si, field_name="source_in")
            so_frame = int(raw_so) if isinstance(raw_so, int) else None
            so_sec = None if (raw_so is None or isinstance(raw_so, int)) else parse_rational(raw_so, field_name="source_out")
            src_idx = select_source_frame_index(
                local_timeline_frame=local_f,
                timeline_fps=self.fps,
                source_in_frame=si_frame,
                source_out_frame=so_frame,
                source_in_phase_frames=phase,
                source_in_sec=si_sec,
                source_out_sec=so_sec,
                speed=sp_frac,
                source_fps=probe.fps,
                source_frame_count=max(1, probe.frame_count),
                source_vfr_pts=probe.vfr_pts_ticks if probe.is_vfr and probe.vfr_pts_ticks else None,
                source_time_base=probe.vfr_time_base if probe.is_vfr and probe.vfr_pts_ticks else None,
            )

        base_tw = int(tr.get("width", int(self.project.canvas["width"])))
        base_th = int(tr.get("height", int(self.project.canvas["height"])))
        tw = max(1, int(round(base_tw * self.scale)))
        th = max(1, int(round(base_th * self.scale)))

        kf_vals = evaluate_keyframes(
            clip.get("keyframes", []),
            local_f,
            defaults={
                "x": float(tr.get("x", 0)),
                "y": float(tr.get("y", 0)),
                "opacity": float(tr.get("opacity", 1.0)),
                "scale": 1.0,
            },
        )
        eff_opacity = max(0.0, min(1.0, kf_vals["opacity"] * fade_mult))
        if eff_opacity <= 0.0:
            return
        kscale = max(0.01, float(kf_vals["scale"]))
        final_w = max(1, int(round(tw * kscale)))
        final_h = max(1, int(round(th * kscale)))

        crop_raw = tr.get("crop")
        crop_tuple = (int(crop_raw[0]), int(crop_raw[1]), int(crop_raw[2]), int(crop_raw[3])) if crop_raw is not None else None
        px = int(round(kf_vals["x"] * self.scale))
        py = int(round(kf_vals["y"] * self.scale))
        anchor_s = str(tr.get("anchor", "top_left"))

        # Fast-path 2a: direct fused yuv420p -> RGB -> rotate+crop+Lanczos3 into canvas (zero 25MB RGB pipe!)
        if (
            getattr(reader, "raw_yuv420p", False)
            and eff_opacity >= 0.9999
            and resize_mode in ("exact", "stretch", "cover")
            and (rot_deg % 360 in (0, 90, 270))
            and final_w == self.out_w
            and final_h == self.out_h
            and px == 0
            and py == 0
            and anchor_s == "top_left"
        ):
            cx0, cy0, cw, ch_h = resolve_spatial_crop(
                probe.width,
                probe.height,
                rotation_deg=rot_deg,
                crop=crop_tuple,
                target_w=final_w,
                target_h=final_h,
                resize_mode=resize_mode,
            )
            yuv_buf = reader.get_yuv420_frame(src_idx)
            out_yuv = native_yuv420p_rotate_crop_resize_lanczos3(
                yuv_buf,
                width=probe.width,
                height=probe.height,
                color_space=probe.color_space,
                color_range=probe.color_range,
                rotation_deg=rot_deg,
                crop=(cx0, cy0, cw, ch_h),
                target_w=final_w,
                target_h=final_h,
                dst=canvas,
            )
            if out_yuv is not None:
                if out_yuv is not canvas:
                    np.copyto(canvas, out_yuv)
                return

        src_rgb = reader.get_frame(src_idx)

        # Fast-path 1: exact 1:1 opaque full-frame copy (zero spatial transform, zero alpha blend!)
        if (
            eff_opacity >= 0.9999
            and rot_deg % 360 == 0
            and crop_tuple is None
            and final_w == self.out_w
            and final_h == self.out_h
            and src_rgb.shape[1] == self.out_w
            and src_rgb.shape[0] == self.out_h
            and px == 0
            and py == 0
            and anchor_s == "top_left"
        ):
            np.copyto(canvas, src_rgb)
            return

        # Fast-path 2: opaque full-canvas spatial transform directly into canvas (e.g. 4K -> 1080x1920 B09!)
        if (
            eff_opacity >= 0.9999
            and resize_mode in ("exact", "stretch", "cover")
            and final_w == self.out_w
            and final_h == self.out_h
            and px == 0
            and py == 0
            and anchor_s == "top_left"
        ):
            out = apply_spatial_transform(
                src_rgb,
                rotation_deg=rot_deg,
                crop=crop_tuple,
                target_w=final_w,
                target_h=final_h,
                resize_mode=resize_mode,
                dst=canvas,
            )
            if out is not canvas:
                np.copyto(canvas, out)
            return

        transformed = apply_spatial_transform(
            src_rgb,
            rotation_deg=rot_deg,
            crop=crop_tuple,
            target_w=final_w,
            target_h=final_h,
            resize_mode=resize_mode,
        )
        x0, y0 = resolve_anchor(anchor_s, px, py, transformed.shape[1], transformed.shape[0])
        blend_rgba_onto_rgb(canvas, transformed, x0, y0, opacity=eff_opacity)

    def _composite_image_clip(self, canvas: np.ndarray, clip: dict[str, Any], local_f: int, fade_mult: float) -> None:
        raw_rgba = self.get_image_rgba(str(clip["asset_id"]))
        kf_vals = evaluate_keyframes(
            clip.get("keyframes", []),
            local_f,
            defaults={
                "x": float(clip.get("x", 0)),
                "y": float(clip.get("y", 0)),
                "opacity": float(clip.get("opacity", 1.0)),
                "scale": 1.0,
            },
        )
        eff_opacity = max(0.0, min(1.0, kf_vals["opacity"] * fade_mult))
        if eff_opacity <= 0.0:
            return

        kscale = max(0.01, float(kf_vals["scale"]))
        base_tw = int(clip.get("width", raw_rgba.shape[1]))
        base_th = int(clip.get("height", raw_rgba.shape[0]))
        final_w = max(1, int(round(base_tw * self.scale * kscale)))
        final_h = max(1, int(round(base_th * self.scale * kscale)))

        cid = str(clip["id"])
        crop_raw = clip.get("crop")
        crop_tuple = (int(crop_raw[0]), int(crop_raw[1]), int(crop_raw[2]), int(crop_raw[3])) if crop_raw is not None else None

        if abs(kscale - 1.0) < 1e-6 and cid in self.static_clip_rgba:
            img_rgba = self.static_clip_rgba[cid]
        else:
            img_rgba = apply_spatial_transform(
                raw_rgba,
                rotation_deg=int(clip.get("rotation_deg", 0)),
                crop=crop_tuple,
                target_w=final_w,
                target_h=final_h,
                resize_mode=str(clip.get("resize_mode", "exact")),
            )
            if abs(kscale - 1.0) < 1e-6:
                self.static_clip_rgba[cid] = img_rgba

        px = int(round(kf_vals["x"] * self.scale))
        py = int(round(kf_vals["y"] * self.scale))
        x0, y0 = resolve_anchor(str(clip.get("anchor", "top_left")), px, py, img_rgba.shape[1], img_rgba.shape[0])
        blend_rgba_onto_rgb(canvas, img_rgba, x0, y0, opacity=eff_opacity)

    def _composite_subtitle_clip(self, canvas: np.ndarray, clip: dict[str, Any], local_f: int, fade_mult: float) -> None:
        sub_rgba = self.get_subtitle_rgba(clip)
        kf_vals = evaluate_keyframes(
            clip.get("keyframes", []),
            local_f,
            defaults={
                "x": float(clip.get("x", 40)),
                "y": float(clip.get("y", 40)),
                "opacity": float(clip.get("opacity", 1.0)),
                "scale": 1.0,
            },
        )
        eff_opacity = max(0.0, min(1.0, kf_vals["opacity"] * fade_mult))
        if eff_opacity <= 0.0:
            return
        kscale = max(0.01, float(kf_vals["scale"]))
        if abs(kscale - 1.0) > 1e-6:
            sub_rgba = resize_bilinear(
                sub_rgba,
                max(1, int(round(sub_rgba.shape[1] * kscale))),
                max(1, int(round(sub_rgba.shape[0] * kscale))),
            )
        px = int(round(kf_vals["x"] * self.scale))
        py = int(round(kf_vals["y"] * self.scale))
        x0, y0 = resolve_anchor(str(clip.get("anchor", "top_left")), px, py, sub_rgba.shape[1], sub_rgba.shape[0])
        blend_rgba_onto_rgb(canvas, sub_rgba, x0, y0, opacity=eff_opacity)


class FrehmEngine:
    """Standalone AI-agent-ready local video editing engine."""

    def __init__(self, *, media_io: Any | None = None) -> None:
        self.media_io = media_io if media_io is not None else FFmpegMediaIO()

    def backend_info(self) -> dict[str, Any]:
        """Return live availability and hardware telemetry for native CPU and macOS Metal GPU backends."""
        return {
            "native_cpu": native_cpu_info(),
            "metal_gpu": metal_gpu_info(),
        }

    def inspect_media(self, path: str | Path, *, collect_vfr_pts: bool = False) -> dict[str, Any]:
        if hasattr(self.media_io, "probe_media"):
            probe = _probe_with_optional_vfr(self.media_io, path, collect_vfr_pts=collect_vfr_pts)
            return probe.to_dict()
        raise FrehmError("FREHM_E_INTERNAL", "Configured media_io does not implement probe_media")

    def _check_overwrite_protection(self, project: Project, output_path: Path) -> None:
        check_safe_output_path(output_path)
        out_res = output_path.resolve()
        protected_assets: set[Path] = set(project.referenced_asset_paths())
        for asset in project.assets.values():
            rp = project.resolve_asset_path(str(asset.get("path", "")))
            if isinstance(rp, Path):
                protected_assets.add(rp.resolve())
        for ap in protected_assets:
            if out_res == ap or (out_res.exists() and ap.exists() and os.path.samefile(out_res, ap)):
                raise FrehmError(
                    "FREHM_E_OVERWRITE_PROTECTED",
                    f"Refusing to overwrite source media asset: {out_res}",
                    path=str(out_res),
                )
        if project.project_path is not None:
            pp = project.project_path.resolve()
            if out_res == pp or (out_res.exists() and pp.exists() and os.path.samefile(out_res, pp)):
                raise FrehmError(
                    "FREHM_E_OVERWRITE_PROTECTED",
                    f"Refusing to overwrite project file: {out_res}",
                    path=str(out_res),
                )

    def _check_cancelled(self, cancel_event: threading.Event | None, deadline: float | None = None) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise FrehmError("FREHM_E_CANCELLED", "Render cancelled by caller")
        if deadline is not None and time.monotonic() >= deadline:
            raise FrehmError("FREHM_E_TIMEOUT", "Render exceeded enforced timeout_s")

    def _run_with_bounded_retry(
        self,
        fn: Callable[[], Any],
        *,
        max_retries: int,
        cancel_event: threading.Event | None,
        deadline: float | None = None,
        cleanup_paths: list[Path] | None = None,
        stage_label: str = "encode",
    ) -> tuple[Any, int]:
        """Run an I/O or encode step with bounded retry/backoff on transient errors."""
        allowed = min(MAX_ALLOWED_RETRIES, max(0, int(max_retries)))
        last_exc: Exception | None = None
        for attempt in range(allowed + 1):
            self._check_cancelled(cancel_event, deadline)
            try:
                return fn(), attempt
            except FrehmError as exc:
                for p in cleanup_paths or []:
                    if p.exists() and not p.is_symlink():
                        try:
                            p.unlink()
                        except OSError:
                            pass
                if exc.code in _NON_RETRYABLE_ERROR_CODES:
                    raise
                last_exc = exc
            except Exception as exc:
                for p in cleanup_paths or []:
                    if p.exists() and not p.is_symlink():
                        try:
                            p.unlink()
                        except OSError:
                            pass
                last_exc = exc
            if attempt < allowed:
                time.sleep(0.05 * (attempt + 1))
        assert last_exc is not None
        if isinstance(last_exc, FrehmError):
            raise last_exc
        raise FrehmError("FREHM_E_ENCODE_FAILED", f"{stage_label} failed after {allowed + 1} attempt(s): {last_exc}") from last_exc

    def _validate_clip_source_bounds(self, project: Project, probes_cache: dict[str, MediaProbe]) -> None:
        """Verify clip source_in/source_out do not exceed probed source media frame counts/durations."""
        missing_aids: list[tuple[str, Path | str]] = []
        seen: set[str] = set()
        for track in project.tracks:
            if track.get("muted", False) or track.get("kind") != "video":
                continue
            for clip in track.get("clips", []):
                aid = str(clip["asset_id"])
                if aid not in probes_cache and aid not in seen:
                    seen.add(aid)
                    missing_aids.append((aid, project.resolve_asset_path(str(project.assets[aid]["path"]))))

        if len(missing_aids) >= 2:
            from concurrent.futures import ThreadPoolExecutor

            def _probe_one(item: tuple[str, Path | str]) -> tuple[str, MediaProbe]:
                return item[0], _probe_with_optional_vfr(self.media_io, item[1])

            with ThreadPoolExecutor(max_workers=min(8, len(missing_aids))) as pool:
                for aid, pr in pool.map(_probe_one, missing_aids):
                    probes_cache[aid] = pr
        else:
            for aid, rp in missing_aids:
                probes_cache[aid] = _probe_with_optional_vfr(self.media_io, rp)

        for track in project.tracks:
            if track.get("muted", False) or track.get("kind") != "video":
                continue
            for clip in track.get("clips", []):
                aid = str(clip["asset_id"])
                pr = probes_cache[aid]
                raw_si = clip.get("source_in", 0)
                raw_so = clip.get("source_out")
                if isinstance(raw_si, int):
                    if raw_si >= pr.frame_count:
                        raise FrehmError(
                            "FREHM_E_INVALID_RANGE",
                            f"Clip {clip['id']!r} source_in ({raw_si}) >= source frame_count ({pr.frame_count})",
                        )
                else:
                    si_sec = float(parse_rational(raw_si))
                    if pr.duration_s > 0 and si_sec >= pr.duration_s + 1e-3:
                        raise FrehmError(
                            "FREHM_E_INVALID_RANGE",
                            f"Clip {clip['id']!r} source_in ({si_sec:.3f}s) >= source duration ({pr.duration_s:.3f}s)",
                        )
                if raw_so is not None:
                    if isinstance(raw_so, int):
                        if raw_so > pr.frame_count:
                            raise FrehmError(
                                "FREHM_E_INVALID_RANGE",
                                f"Clip {clip['id']!r} source_out ({raw_so}) > source frame_count ({pr.frame_count})",
                            )
                    else:
                        so_sec = float(parse_rational(raw_so))
                        if pr.duration_s > 0 and so_sec > pr.duration_s + 0.05:
                            raise FrehmError(
                                "FREHM_E_INVALID_RANGE",
                                f"Clip {clip['id']!r} source_out ({so_sec:.3f}s) > source duration ({pr.duration_s:.3f}s)",
                            )

    def _build_streaming_audio_specs(
        self,
        project: Project,
        *,
        start_frame: int,
        end_frame: int,
        probes_cache: dict[str, MediaProbe],
        cancel_event: threading.Event | None = None,
    ) -> tuple[list[StreamingAudioSpec], int, int]:
        """Construct range-based streaming audio mix descriptors with exact mixed-FPS & stream-offset sync."""
        sample_rate = int(project.canvas.get("sample_rate", 48000))
        fps = project.fps_fraction()
        rt = RationalTime(fps)
        total_frames = max(0, end_frame - start_frame)
        total_samples = rt.frame_to_audio_sample(total_frames, sample_rate)
        if total_samples <= 0:
            return [], 0, sample_rate

        specs: list[StreamingAudioSpec] = []
        for track in project.tracks:
            self._check_cancelled(cancel_event)
            if track.get("muted", False):
                continue
            tkind = track.get("kind")
            if tkind not in ("audio", "video"):
                continue

            for clip in track.get("clips", []):
                if tkind == "audio" and clip.get("muted", False):
                    continue
                if tkind == "video" and clip.get("audio_muted", False):
                    continue

                c_start = int(clip["timeline_start"])
                c_dur = int(clip["duration"])
                c_end = c_start + c_dur
                if c_end <= start_frame or c_start >= end_frame:
                    continue

                aid = str(clip["asset_id"])
                rp = project.resolve_asset_path(str(project.assets[aid]["path"]))
                if aid not in probes_cache:
                    probes_cache[aid] = _probe_with_optional_vfr(self.media_io, rp)
                pr = probes_cache[aid]
                if not pr.has_audio:
                    continue

                raw_si = clip.get("source_in", 0)
                raw_so = clip.get("source_out")
                phase = parse_rational(clip.get("source_in_phase_frames", 0), field_name="source_in_phase_frames")
                sp_frac = parse_speed_fraction(clip.get("speed", 1.0))

                delay_out_sec = 0.0
                if tkind == "video":
                    # Video clips index source_in in SOURCE video frames (or rational seconds) + stream start offset!
                    if isinstance(raw_si, int):
                        if pr.is_vfr and pr.vfr_pts_ticks:
                            bi = max(0, min(len(pr.vfr_pts_ticks) - 1, raw_si))
                            v_in_sec = float(Fraction(pr.vfr_pts_ticks[bi], 1) * pr.vfr_time_base + phase / pr.fps)
                        else:
                            v_in_sec = pr.video_start_time_s + float((Fraction(raw_si, 1) + phase) / pr.fps)
                    else:
                        v_in_sec = pr.video_start_time_s + float(parse_rational(raw_si))

                    delta_sec = v_in_sec - pr.audio_start_time_s
                    if delta_sec >= 0.0:
                        src_start_sec = delta_sec
                    else:
                        # Audio stream begins later than v_in_sec: insert leading silence on output timeline.
                        src_start_sec = 0.0
                        delay_out_sec = (-delta_sec) / float(sp_frac)

                    src_max_sec: float | None = None
                    if raw_so is not None:
                        if isinstance(raw_so, int):
                            if pr.is_vfr and pr.vfr_pts_ticks:
                                if raw_so < len(pr.vfr_pts_ticks):
                                    v_out_sec = float(Fraction(pr.vfr_pts_ticks[raw_so], 1) * pr.vfr_time_base)
                                elif pr.vfr_end_pts_ticks is not None:
                                    v_out_sec = float(Fraction(pr.vfr_end_pts_ticks, 1) * pr.vfr_time_base)
                                else:
                                    v_out_sec = pr.video_start_time_s + pr.duration_s
                            else:
                                v_out_sec = pr.video_start_time_s + float(Fraction(raw_so, 1) / pr.fps)
                        else:
                            v_out_sec = pr.video_start_time_s + float(parse_rational(raw_so))
                        if delta_sec >= 0.0:
                            src_max_sec = max(0.0, v_out_sec - v_in_sec)
                        else:
                            src_max_sec = max(0.0, v_out_sec - pr.audio_start_time_s)
                else:
                    # Audio track clips: int = project-rate frames, rational = exact seconds
                    if isinstance(raw_si, int):
                        src_start_sec = float((Fraction(raw_si, 1) + phase) / fps)
                    else:
                        src_start_sec = float(parse_rational(raw_si))
                    src_max_sec = None
                    if raw_so is not None:
                        if isinstance(raw_so, int):
                            out_sec = float(Fraction(raw_so, 1) / fps)
                        else:
                            out_sec = float(parse_rational(raw_so))
                        src_max_sec = max(0.0, out_sec - src_start_sec)

                rel_start_f = c_start - start_frame
                place_sample = rt.frame_to_audio_sample(rel_start_f, sample_rate)
                dur_samples = rt.frame_to_audio_sample(c_dur, sample_rate)

                gain_db = float(clip.get("audio_gain_db", 0.0) if tkind == "video" else clip.get("gain_db", 0.0))
                pan = float(clip.get("pan", 0.0)) if tkind == "audio" else 0.0
                fi_ms = float(clip.get("audio_fade_in_ms", 0.0) if tkind == "video" else clip.get("fade_in_ms", 0.0))
                fo_ms = float(clip.get("audio_fade_out_ms", 0.0) if tkind == "video" else clip.get("fade_out_ms", 0.0))
                fi_off_ms = float(clip.get("audio_fade_in_offset_ms", 0.0) if tkind == "video" else clip.get("fade_in_offset_ms", 0.0))
                fo_tail_ms = float(clip.get("audio_fade_out_tail_ms", 0.0) if tkind == "video" else clip.get("fade_out_tail_ms", 0.0))

                if delay_out_sec > 0.0:
                    delay_samples = int(round(delay_out_sec * sample_rate))
                    if delay_samples >= dur_samples:
                        continue
                    place_sample += delay_samples
                    dur_samples -= delay_samples
                    fi_off_ms += delay_out_sec * 1000.0

                if src_max_sec is not None and src_max_sec <= 0.0:
                    continue

                def _make_reader(asset_path: Path | str, asset_probe: MediaProbe):
                    def _read(st_s: float, d_s: float, sr: int) -> np.ndarray:
                        if hasattr(self.media_io, "read_audio_pcm_range"):
                            try:
                                return self.media_io.read_audio_pcm_range(
                                    asset_path, start_sec=st_s, duration_sec=d_s, sample_rate=sr, probe=asset_probe
                                )
                            except TypeError:
                                return self.media_io.read_audio_pcm_range(
                                    asset_path, start_sec=st_s, duration_sec=d_s, sample_rate=sr
                                )
                        full = self.media_io.read_audio_pcm(asset_path, sample_rate=sr)
                        i0 = max(0, int(round(st_s * sr)))
                        i1 = min(full.shape[0], i0 + int(round(d_s * sr)) + 2)
                        return full[i0:i1]
                    return _read

                specs.append(
                    StreamingAudioSpec(
                        start_sample=place_sample,
                        duration_samples=dur_samples,
                        source_start_sec=src_start_sec,
                        source_max_sec=src_max_sec,
                        gain_db=gain_db,
                        pan=pan,
                        speed=float(sp_frac),
                        fade_in_ms=fi_ms,
                        fade_out_ms=fo_ms,
                        fade_in_offset_ms=fi_off_ms,
                        fade_out_tail_ms=fo_tail_ms,
                        read_range_fn=_make_reader(rp, pr),
                    )
                )

        return specs, total_samples, sample_rate

    def _compute_vfr_passthrough_plan(
        self,
        project: Project,
        start_frame: int,
        end_frame: int,
    ) -> tuple[list[int], list[int]]:
        """Compute exact relative VFR PTS ticks (1/1000s) and BlockDuration ticks for VFR passthrough mode."""
        video_tracks = [t for t in project.tracks if t.get("kind") == "video" and not t.get("muted", False) and t.get("clips")]
        if len(video_tracks) != 1:
            raise FrehmError("FREHM_E_SCHEMA_INVALID", "vfr_passthrough requires exactly one active video track")
        clips = sorted(video_tracks[0]["clips"], key=lambda c: int(c["timeline_start"]))
        out_pts: list[int] = []
        out_durs: list[int] = []
        cursor_ms = 0

        for clip in clips:
            c_start = int(clip["timeline_start"])
            c_dur = int(clip["duration"])
            c_end = c_start + c_dur
            ov0 = max(start_frame, c_start)
            ov1 = min(end_frame, c_end)
            if ov1 <= ov0:
                continue

            aid = str(clip["asset_id"])
            rp = project.resolve_asset_path(str(project.assets[aid]["path"]))
            pr = _probe_with_optional_vfr(self.media_io, rp, collect_vfr_pts=True)
            if not pr.vfr_pts_ticks:
                raise FrehmError("FREHM_E_DECODE_FAILED", f"Failed to collect VFR PTS table for {rp}")

            tb = pr.vfr_time_base
            raw_si = clip.get("source_in", 0)
            si = int(raw_si) if isinstance(raw_si, int) else round_half_away_from_zero(parse_rational(raw_si) * pr.fps)
            local0 = ov0 - c_start
            n_take = ov1 - ov0
            f0 = si + local0
            f1 = f0 + n_take
            if f0 < 0 or f1 > len(pr.vfr_pts_ticks):
                raise FrehmError(
                    "FREHM_E_INVALID_RANGE",
                    f"VFR clip {clip['id']!r} range [{f0}, {f1}) exceeds source frames ({len(pr.vfr_pts_ticks)})",
                )

            origin_ticks = pr.vfr_pts_ticks[f0]
            rel_ms: list[int] = []
            for idx in range(f0, f1):
                delta_sec = Fraction(pr.vfr_pts_ticks[idx] - origin_ticks, 1) * tb
                rel_ms.append(cursor_ms + round_half_away_from_zero(delta_sec * Fraction(1000, 1)))

            if f1 < len(pr.vfr_pts_ticks):
                end_delta_sec = Fraction(pr.vfr_pts_ticks[f1] - origin_ticks, 1) * tb
            elif pr.vfr_end_pts_ticks is not None:
                end_delta_sec = Fraction(pr.vfr_end_pts_ticks - origin_ticks, 1) * tb
            elif len(pr.vfr_pts_ticks) >= 2:
                last_step = max(1, pr.vfr_pts_ticks[-1] - pr.vfr_pts_ticks[-2])
                end_delta_sec = Fraction((pr.vfr_pts_ticks[-1] + last_step) - origin_ticks, 1) * tb
            else:
                end_delta_sec = Fraction(1, 1) / pr.fps
            clip_end_ms = cursor_ms + round_half_away_from_zero(end_delta_sec * Fraction(1000, 1))

            for k in range(len(rel_ms)):
                next_ms = rel_ms[k + 1] if k + 1 < len(rel_ms) else clip_end_ms
                dur_ms = max(1, next_ms - rel_ms[k])
                out_pts.append(rel_ms[k])
                out_durs.append(dur_ms)
            cursor_ms = clip_end_ms

        if len(out_pts) != (end_frame - start_frame):
            raise FrehmError(
                "FREHM_E_INVALID_RANGE",
                f"vfr_passthrough timeline has gaps/overlaps (frames={len(out_pts)} != expected={end_frame - start_frame})",
            )
        return out_pts, out_durs

    def render_frame(self, project: Project, frame_index: int, *, scale: float = 1.0, backend: str = "auto") -> np.ndarray:
        """Render a single timeline frame into an RGB24 uint8 numpy array."""
        normalize_project_data(project.data)
        val = validate_project(project, check_assets_exist=False)
        if not val["ok"]:
            raise FrehmError("FREHM_E_SCHEMA_INVALID", "Invalid project", details={"validation_errors": val["errors"]})
        total_proj_frames = project.timeline_duration_frames()
        fidx = int(frame_index)
        if fidx < 0 or (total_proj_frames > 0 and fidx >= total_proj_frames) or (total_proj_frames == 0 and fidx > 0):
            raise FrehmError(
                "FREHM_E_INVALID_RANGE",
                f"frame_index {fidx} out of valid timeline range [0, {max(0, total_proj_frames - 1)}]",
                details={"frame_index": fidx, "total_frames": total_proj_frames},
            )
        with _RenderContext(project, self.media_io, scale=scale, backend=backend) as ctx:
            return ctx.compose_frame(fidx)

    def render_raw(
        self,
        project: Project,
        sink: RawCaptureSink,
        *,
        start_frame: int = 0,
        end_frame: int | None = None,
        scale: float = 1.0,
        anti_clip: bool = True,
        backend: str = "auto",
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """100% FFmpeg-free frame + PCM render into a caller-supplied raw sink."""
        normalize_project_data(project.data)
        val = validate_project(project, check_assets_exist=False)
        if not val["ok"]:
            raise FrehmError("FREHM_E_SCHEMA_INVALID", "Invalid project", details={"validation_errors": val["errors"]})

        total_proj_frames = project.timeline_duration_frames()
        sf = max(0, int(start_frame))
        ef = total_proj_frames if end_frame is None else min(total_proj_frames, int(end_frame))
        if ef <= sf:
            raise FrehmError("FREHM_E_INVALID_RANGE", f"Empty render range [{sf}, {ef})")

        t0 = time.perf_counter()
        req_backend = _validate_backend(backend)
        m_before = metal_gpu_info() if (req_backend == "gpu" or (req_backend == "auto" and metal_is_loaded())) else None
        self._check_cancelled(cancel_event)
        probes_cache: dict[str, MediaProbe] = {}
        self._validate_clip_source_bounds(project, probes_cache)

        with _RenderContext(project, self.media_io, scale=scale, probes=probes_cache, backend=req_backend) as ctx:
            for fidx in range(sf, ef):
                self._check_cancelled(cancel_event)
                frame = ctx.compose_frame(fidx)
                sink.write_frame(fidx, frame)
            gpu_used = ctx.gpu_frames_used

        m_after = metal_gpu_info() if (gpu_used > 0 or req_backend == "gpu") else None
        gpu_disp = int(m_after["total_dispatches"] - (m_before["total_dispatches"] if m_before else 0)) if m_after else 0
        gpu_ms = round(float(m_after["total_gpu_kernel_ms"] - (m_before["total_gpu_kernel_ms"] if m_before else 0.0)), 4) if m_after else 0.0
        b_used = "metal_gpu" if gpu_used > 0 else ("native_cpu" if native_cpu_info()["available"] else "numpy_cpu")

        specs, total_samples, sr = self._build_streaming_audio_specs(
            project, start_frame=sf, end_frame=ef, probes_cache=probes_cache, cancel_event=cancel_event
        )
        has_audio = False
        if specs and total_samples > 0:
            items: list[AudioMixItem] = []
            for sp in specs:
                dur_sec = (sp.duration_samples / float(sr)) * sp.speed
                eff_dur_samples = sp.duration_samples
                if sp.source_max_sec is not None:
                    dur_sec = min(dur_sec, sp.source_max_sec)
                    eff_dur_samples = min(eff_dur_samples, max(0, int(round((sp.source_max_sec / sp.speed) * sr))))
                if eff_dur_samples <= 0:
                    continue
                pcm = sp.read_range_fn(sp.source_start_sec, dur_sec + 0.005, sr)
                items.append(
                    AudioMixItem(
                        pcm=pcm,
                        start_sample=sp.start_sample,
                        duration_samples=eff_dur_samples,
                        gain_db=sp.gain_db,
                        pan=sp.pan,
                        speed=sp.speed,
                        fade_in_ms=sp.fade_in_ms,
                        fade_out_ms=sp.fade_out_ms,
                        fade_in_offset_ms=sp.fade_in_offset_ms,
                        fade_out_tail_ms=sp.fade_out_tail_ms,
                    )
                )
            mixed_i16 = mix_audio_tracks(total_samples=total_samples, sample_rate=sr, items=items, anti_clip=anti_clip)
            sink.write_audio(mixed_i16, sr)
            has_audio = True

        return {
            "ok": True,
            "frames_rendered": ef - sf,
            "has_audio": has_audio,
            "sample_rate": sr,
            "wall_s": round(time.perf_counter() - t0, 4),
            "backend_requested": req_backend,
            "backend_used": b_used,
            "gpu_device_name": m_after["device_name"] if (m_after and gpu_used > 0) else None,
            "gpu_dispatches": gpu_disp,
            "gpu_frames_rendered": gpu_used,
            "gpu_kernel_ms": gpu_ms,
        }

    def render_preview(
        self,
        project: Project,
        output_path: str | Path,
        *,
        frame_index: int | None = None,
        start_frame: int = 0,
        end_frame: int | None = None,
        scale: float = 0.5,
        cache_dir: str | Path | None = None,
        backend: str = "auto",
        timeout_s: float | None = None,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Render either a single-frame PNG preview or a scaled partial/full MP4 preview."""
        normalize_project_data(project.data)
        req_backend = _validate_backend(backend)
        if float(scale) <= 0.0 or float(scale) > 4.0:
            raise FrehmError("FREHM_E_INVALID_RANGE", f"scale must be in (0, 4.0], got {scale}")
        deadline: float | None = None
        if timeout_s is not None:
            if float(timeout_s) <= 0.0:
                raise FrehmError("FREHM_E_INVALID_RANGE", f"timeout_s must be > 0, got {timeout_s}")
            deadline = time.monotonic() + float(timeout_s)
        raw_out = Path(output_path)
        self._check_overwrite_protection(project, raw_out)
        dst = raw_out.resolve()
        self._check_cancelled(cancel_event, deadline)

        total_proj_frames = project.timeline_duration_frames()
        if total_proj_frames <= 0:
            raise FrehmError("FREHM_E_INVALID_RANGE", "Project timeline has 0 frames")

        if frame_index is not None or raw_out.suffix.lower() == ".png":
            t0 = time.perf_counter()
            fidx = int(frame_index if frame_index is not None else 0)
            if fidx < 0 or fidx >= total_proj_frames:
                raise FrehmError(
                    "FREHM_E_INVALID_RANGE",
                    f"Preview frame_index {fidx} out of valid timeline range [0, {total_proj_frames - 1}]",
                    details={"frame_index": fidx, "total_frames": total_proj_frames},
                )
            if req_backend == "gpu":
                require_metal_gpu()
            m_before = metal_gpu_info() if (req_backend == "gpu" or (req_backend == "auto" and metal_is_loaded())) else None
            with _RenderContext(project, self.media_io, scale=scale, backend=req_backend) as ctx:
                rgb = ctx.compose_frame(fidx)
                gpu_used = ctx.gpu_frames_used
            m_after = metal_gpu_info() if (gpu_used > 0 or req_backend == "gpu") else None
            gpu_disp = int(m_after["total_dispatches"] - (m_before["total_dispatches"] if m_before else 0)) if m_after else 0
            gpu_ms = round(float(m_after["total_gpu_kernel_ms"] - (m_before["total_gpu_kernel_ms"] if m_before else 0.0)), 4) if m_after else 0.0
            b_used = "metal_gpu" if gpu_used > 0 else ("native_cpu" if native_cpu_info()["available"] else "numpy_cpu")
            dst.parent.mkdir(parents=True, exist_ok=True)
            part_png = dst.parent / f".{dst.name}.part.{os.getpid()}.{uuid.uuid4().hex[:8]}.png"
            try:
                PngImageIO.write_rgb(part_png, rgb)
                self._check_overwrite_protection(project, raw_out)
                os.replace(part_png, dst)
            finally:
                if part_png.exists() and not part_png.is_symlink():
                    try:
                        part_png.unlink()
                    except OSError:
                        pass
            return {
                "ok": True,
                "mode": "png_frame",
                "frame_index": fidx,
                "output_path": str(dst),
                "width": int(rgb.shape[1]),
                "height": int(rgb.shape[0]),
                "wall_s": round(time.perf_counter() - t0, 4),
                "sha256": sha256_file_streaming(dst),
                "backend_requested": req_backend,
                "backend_used": b_used,
                "gpu_device_name": m_after["device_name"] if (m_after and gpu_used > 0) else None,
                "gpu_dispatches": gpu_disp,
                "gpu_frames_rendered": gpu_used,
                "gpu_kernel_ms": gpu_ms,
            }

        sf = int(start_frame)
        ef = total_proj_frames if end_frame is None else int(end_frame)
        if sf < 0 or sf >= total_proj_frames or ef <= sf or ef > total_proj_frames:
            raise FrehmError(
                "FREHM_E_INVALID_RANGE",
                f"Preview range [{sf}, {ef}) out of valid timeline bounds [0, {total_proj_frames}]",
                details={"start_frame": sf, "end_frame": ef, "total_frames": total_proj_frames},
            )
        opts = RenderOptions(
            preset="veryfast",
            crf=23,
            chunk_frames=30,
            scale=scale,
            start_frame=sf,
            end_frame=ef,
            backend=req_backend,
            timeout_s=timeout_s,
        )
        res = self.render(project, raw_out, cache_dir=cache_dir, chunk_frames=30, options=opts, cancel_event=cancel_event)
        d = res.to_dict()
        d["mode"] = "mp4_preview"
        return d

    def render(
        self,
        project: Project,
        output_path: str | Path,
        *,
        cache_dir: str | Path | None = None,
        chunk_frames: int | None = None,
        options: RenderOptions | None = None,
        cancel_event: threading.Event | None = None,
    ) -> RenderResult:
        """Full streaming render with bounded RAM, immediate decoder eviction, VFR passthrough, chunk cache, and atomic publish."""
        t_start = time.perf_counter()
        peak_rss = _current_rss_mb()
        stage_timings: dict[str, float] = {}

        normalize_project_data(project.data)
        opts = options if options is not None else RenderOptions()
        deadline: float | None = None
        if opts.timeout_s is not None:
            if float(opts.timeout_s) <= 0.0:
                raise FrehmError("FREHM_E_INVALID_RANGE", f"timeout_s must be > 0, got {opts.timeout_s}")
            deadline = time.monotonic() + float(opts.timeout_s)
        req_backend = _validate_backend(opts.backend)
        if req_backend == "gpu":
            require_metal_gpu()
        m_before = metal_gpu_info() if (req_backend == "gpu" or (req_backend == "auto" and metal_is_loaded())) else None
        gpu_frames_used = 0
        eff_timing_mode = opts.timing_mode or str(project.canvas.get("timing_mode", "cfr"))
        if eff_timing_mode not in ("cfr", "vfr_passthrough"):
            raise FrehmError("FREHM_E_SCHEMA_INVALID", f"Unsupported timing_mode: {eff_timing_mode!r}")

        eff_chunk_frames = int(chunk_frames) if chunk_frames is not None else int(opts.chunk_frames)
        if eff_chunk_frames <= 0:
            raise FrehmError("FREHM_E_INVALID_RANGE", f"chunk_frames must be > 0, got {eff_chunk_frames}")

        raw_out = Path(output_path)
        self._check_overwrite_protection(project, raw_out)
        dst = raw_out.resolve()
        self._check_cancelled(cancel_event, deadline)

        t_val = time.perf_counter()
        val = validate_project(project, check_assets_exist=True)
        if not val["ok"]:
            raise FrehmError(
                "FREHM_E_SCHEMA_INVALID",
                f"Project validation failed ({len(val['errors'])} error(s))",
                details={"validation_errors": val["errors"]},
            )
        probes_cache: dict[str, MediaProbe] = {}
        self._validate_clip_source_bounds(project, probes_cache)
        stage_timings["validate_s"] = round(time.perf_counter() - t_val, 4)

        total_proj_frames = project.timeline_duration_frames()
        sf = int(opts.start_frame)
        ef = total_proj_frames if opts.end_frame is None else int(opts.end_frame)
        if sf < 0 or ef > total_proj_frames or ef <= sf:
            raise FrehmError(
                "FREHM_E_INVALID_RANGE",
                f"Render range [{sf}, {ef}) out of valid timeline bounds [0, {total_proj_frames}]",
                details={"start_frame": sf, "end_frame": ef, "total_frames": total_proj_frames},
            )
        total_frames = ef - sf

        fps = project.fps_fraction()
        base_w = int(project.canvas["width"])
        base_h = int(project.canvas["height"])
        out_w = base_w if abs(opts.scale - 1.0) < 1e-6 else _even_dim(int(round(base_w * opts.scale)))
        out_h = base_h if abs(opts.scale - 1.0) < 1e-6 else _even_dim(int(round(base_h * opts.scale)))
        if not opts.lossless and not opts.audio_only and (out_w % 2 != 0 or out_h % 2 != 0):
            raise FrehmError("FREHM_E_SCHEMA_INVALID", f"H.264 yuv420p requires even dimensions, got {out_w}x{out_h}")

        dst.parent.mkdir(parents=True, exist_ok=True)
        stale_temps_cleaned = _cleanup_stale_output_temps(dst)
        retries_used = 0
        corrupt_chunks_rebuilt = 0
        eff_max_retries = min(MAX_ALLOWED_RETRIES, max(0, int(opts.max_retries)))
        is_mkv = dst.suffix.lower() == ".mkv"
        chunk_ext = "mkv" if is_mkv else "mp4"
        part_path = dst.parent / f".{dst.name}.part.{os.getpid()}.{uuid.uuid4().hex[:8]}{dst.suffix}"
        temp_wav: Path | None = None
        peak_open_decoders = 0

        try:
            # VFR lossless passthrough path (preserves exact source VFR PTS and display end time!)
            if eff_timing_mode == "vfr_passthrough":
                if not is_mkv or not opts.lossless:
                    raise FrehmError(
                        "FREHM_E_SCHEMA_INVALID",
                        "vfr_passthrough mode requires lossless Matroska (.mkv) output",
                    )
                t_vid = time.perf_counter()
                pts_ms, dur_ms = self._compute_vfr_passthrough_plan(project, sf, ef)
                with _RenderContext(project, self.media_io, scale=opts.scale, probes=probes_cache, backend=req_backend) as ctx:
                    def _vfr_frames_gen() -> Iterator[np.ndarray]:
                        for fi in range(sf, ef):
                            self._check_cancelled(cancel_event, deadline)
                            yield ctx.compose_frame(fi)

                    self.media_io.encode_vfr_lossless_mkv(
                        output_path=part_path,
                        width=out_w,
                        height=out_h,
                        frame_iter=_vfr_frames_gen(),
                        pts_ticks_ms=pts_ms,
                        dur_ticks_ms=dur_ms,
                        pixel_format=opts.pixel_format,
                    )
                    peak_open_decoders = ctx.peak_open_decoders
                    gpu_frames_used = ctx.gpu_frames_used
                stage_timings["video_render_s"] = round(time.perf_counter() - t_vid, 4)
                stage_timings["audio_mix_s"] = 0.0
                stage_timings["mux_s"] = 0.0
                self._check_cancelled(cancel_event, deadline)
                self._check_overwrite_protection(project, raw_out)
                os.replace(part_path, dst)
                out_sha = sha256_file_streaming(dst)
                vfr_dur_s = (pts_ms[-1] + dur_ms[-1]) / 1000.0 if pts_ms else 0.0
                m_after = metal_gpu_info() if (gpu_frames_used > 0 or req_backend == "gpu") else None
                gpu_disp = int(m_after["total_dispatches"] - (m_before["total_dispatches"] if m_before else 0)) if m_after else 0
                gpu_ms = round(float(m_after["total_gpu_kernel_ms"] - (m_before["total_gpu_kernel_ms"] if m_before else 0.0)), 4) if m_after else 0.0
                b_used = "metal_gpu" if gpu_frames_used > 0 else ("native_cpu" if native_cpu_info()["available"] else "numpy_cpu")
                return RenderResult(
                    ok=True,
                    output_path=str(dst),
                    frames_rendered=total_frames,
                    total_frames=total_frames,
                    chunks_rendered=1,
                    chunks_reused=0,
                    has_audio=False,
                    width=out_w,
                    height=out_h,
                    fps_num=fps.numerator,
                    fps_den=fps.denominator,
                    duration_s=vfr_dur_s,
                    wall_s=round(time.perf_counter() - t_start, 4),
                    peak_rss_mb=round(max(peak_rss, _current_rss_mb()), 2),
                    sha256=out_sha,
                    timing_mode="vfr_passthrough",
                    peak_open_decoders=peak_open_decoders,
                    stage_timings=stage_timings,
                    backend_requested=req_backend,
                    backend_used=b_used,
                    gpu_device_name=m_after["device_name"] if (m_after and gpu_frames_used > 0) else None,
                    gpu_dispatches=gpu_disp,
                    gpu_frames_rendered=gpu_frames_used,
                    gpu_kernel_ms=gpu_ms,
                )

            # Stage 1: Block-streaming O(1)-RAM audio mix directly to temp WAV
            t_aud = time.perf_counter()
            audio_channels = int(project.canvas.get("channels", 2))
            specs, total_samples, sr = self._build_streaming_audio_specs(
                project,
                start_frame=sf,
                end_frame=ef,
                probes_cache=probes_cache,
                cancel_event=cancel_event,
            )
            has_audio = bool(specs and total_samples > 0)
            if has_audio:
                temp_wav = dst.parent / f".audio_{os.getpid()}_{uuid.uuid4().hex[:8]}.wav"
                mix_audio_to_wav_streaming(
                    output_wav=temp_wav,
                    total_samples=total_samples,
                    sample_rate=sr,
                    channels=audio_channels,
                    specs=specs,
                    anti_clip=opts.anti_clip,
                    block_seconds=2.0,
                )
            stage_timings["audio_mix_s"] = round(time.perf_counter() - t_aud, 4)
            peak_rss = max(peak_rss, _current_rss_mb())
            self._check_cancelled(cancel_event)

            # Audio-only export path
            has_visual_clips = any(
                track.get("kind") in ("video", "image", "subtitle") and not track.get("muted", False) and bool(track.get("clips"))
                for track in project.tracks
            )
            if opts.audio_only or (has_audio and not has_visual_clips):
                if temp_wav is None:
                    raise FrehmError("FREHM_E_INVALID_RANGE", "Audio-only render requested but no active audio clips exist")
                t_mux = time.perf_counter()
                self.media_io.encode_audio_only(
                    audio_wav_path=temp_wav,
                    output_path=part_path,
                    sample_rate=sr,
                    audio_channels=audio_channels,
                    audio_bitrate=opts.audio_bitrate,
                    lossless=opts.lossless,
                )
                stage_timings["video_render_s"] = 0.0
                stage_timings["mux_s"] = round(time.perf_counter() - t_mux, 4)
                self._check_cancelled(cancel_event)
                os.replace(part_path, dst)
                return RenderResult(
                    ok=True,
                    output_path=str(dst),
                    frames_rendered=0,
                    total_frames=total_frames,
                    chunks_rendered=0,
                    chunks_reused=0,
                    has_audio=True,
                    width=0,
                    height=0,
                    fps_num=fps.numerator,
                    fps_den=fps.denominator,
                    duration_s=float(Fraction(total_frames, 1) / fps),
                    wall_s=round(time.perf_counter() - t_start, 4),
                    peak_rss_mb=round(max(peak_rss, _current_rss_mb()), 2),
                    sha256=sha256_file_streaming(dst),
                    timing_mode=eff_timing_mode,
                    peak_open_decoders=0,
                    stage_timings=stage_timings,
                )

            # Stage 2: Chunked cached render OR single-pass streaming render
            t_vid = time.perf_counter()
            chunks_rendered = 0
            chunks_reused = 0
            frames_actually_rendered = 0
            eff_gop = int(opts.gop_size) if opts.gop_size is not None else eff_chunk_frames

            if cache_dir is not None:
                cache = ChunkCache(cache_dir, create=True)
                stale_temps_cleaned += cache.stale_temps_cleaned
                file_digest_cache: dict[str, str] = {}
                encode_params = {
                    "codec": opts.codec,
                    "preset": opts.preset,
                    "crf": int(opts.crf),
                    "lossless": bool(opts.lossless),
                    "pixel_format": opts.pixel_format,
                    "bframes": int(opts.bframes),
                    "out_w": out_w,
                    "out_h": out_h,
                    "scale": round(float(opts.scale), 6),
                    "chunk_ext": chunk_ext,
                    "gop_size": eff_gop,
                }

                chunk_files: list[Path] = []
                chunk_ranges = [
                    (idx, c_sf, min(ef, c_sf + eff_chunk_frames))
                    for idx, c_sf in enumerate(range(sf, ef, eff_chunk_frames))
                ]

                with _RenderContext(project, self.media_io, scale=opts.scale, probes=probes_cache, backend=req_backend) as ctx:
                    for c_idx, c_sf, c_ef in chunk_ranges:
                        self._check_cancelled(cancel_event, deadline)
                        c_count = c_ef - c_sf
                        key = cache.compute_chunk_key(
                            project=project,
                            chunk_index=c_idx,
                            start_frame=c_sf,
                            end_frame=c_ef,
                            encode_params=encode_params,
                            file_digest_cache=file_digest_cache,
                        )
                        hit = cache.lookup(c_idx, key, expected_frames=c_count, ext=chunk_ext)
                        if hit is not None:
                            chunk_files.append(hit)
                            chunks_reused += 1
                            continue

                        def _encode_one_chunk(
                            _c_idx: int = c_idx,
                            _c_sf: int = c_sf,
                            _c_ef: int = c_ef,
                            _c_count: int = c_count,
                            _key: str = key,
                        ) -> Path:
                            staged = cache.staging_path(_c_idx, ext=chunk_ext)
                            try:
                                def _chunk_frame_gen() -> Iterator[np.ndarray]:
                                    for fi in range(_c_sf, _c_ef):
                                        self._check_cancelled(cancel_event, deadline)
                                        yield ctx.compose_frame(fi)

                                self.media_io.encode_video_stream(
                                    output_path=staged,
                                    width=out_w,
                                    height=out_h,
                                    fps=fps,
                                    frame_iter=_chunk_frame_gen(),
                                    codec=opts.codec,
                                    preset=opts.preset,
                                    crf=opts.crf,
                                    lossless=opts.lossless,
                                    pixel_format=opts.pixel_format,
                                    bframes=opts.bframes,
                                    gop_size=eff_gop,
                                    audio_wav_path=None,
                                )
                                return cache.commit(_c_idx, _key, staged, frame_count=_c_count, ext=chunk_ext)
                            except BaseException:
                                if staged.exists() and not staged.is_symlink():
                                    try:
                                        staged.unlink()
                                    except OSError:
                                        pass
                                raise

                        committed, used = self._run_with_bounded_retry(
                            _encode_one_chunk,
                            max_retries=eff_max_retries,
                            cancel_event=cancel_event,
                            stage_label=f"chunk_{c_idx}",
                        )
                        retries_used += used

                        chunk_files.append(committed)
                        chunks_rendered += 1
                        frames_actually_rendered += c_count
                        peak_rss = max(peak_rss, _current_rss_mb())
                    peak_open_decoders = ctx.peak_open_decoders
                    gpu_frames_used = ctx.gpu_frames_used
                corrupt_chunks_rebuilt = cache.corrupt_quarantined

                stage_timings["video_render_s"] = round(time.perf_counter() - t_vid, 4)

                t_mux = time.perf_counter()
                self._check_cancelled(cancel_event)
                _, mux_retries = self._run_with_bounded_retry(
                    lambda: self.media_io.concat_video_chunks(
                        chunk_paths=chunk_files,
                        output_path=part_path,
                        fps=fps,
                        audio_wav_path=temp_wav,
                        audio_bitrate=opts.audio_bitrate,
                        sample_rate=sr,
                        audio_channels=audio_channels,
                        lossless=opts.lossless,
                    ),
                    max_retries=eff_max_retries,
                    cancel_event=cancel_event,
                    cleanup_paths=[part_path],
                    stage_label="concat_video_chunks",
                )
                retries_used += mux_retries
                stage_timings["mux_s"] = round(time.perf_counter() - t_mux, 4)
            else:
                def _encode_full_uncached() -> tuple[int, int]:
                    with _RenderContext(project, self.media_io, scale=opts.scale, probes=probes_cache, backend=req_backend) as ctx:
                        free_canvases: queue.Queue[np.ndarray] = queue.Queue(maxsize=5)
                        pool_ids: set[int] = set()
                        for _ in range(5):
                            buf = np.empty((out_h, out_w, 3), dtype=np.uint8)
                            pool_ids.add(id(buf))
                            free_canvases.put(buf)

                        def _release_canvas(arr: np.ndarray) -> None:
                            if id(arr) in pool_ids:
                                try:
                                    free_canvases.put_nowait(arr)
                                except queue.Full:
                                    pass

                        def _all_frames_gen() -> Iterator[np.ndarray]:
                            for fi in range(sf, ef):
                                self._check_cancelled(cancel_event, deadline)
                                buf = free_canvases.get()
                                frame = ctx.compose_frame(fi, dst_canvas=buf)
                                if frame is not buf:
                                    _release_canvas(buf)
                                yield frame

                        self.media_io.encode_video_stream(
                            output_path=part_path,
                            width=out_w,
                            height=out_h,
                            fps=fps,
                            frame_iter=_all_frames_gen(),
                            codec=opts.codec,
                            preset=opts.preset,
                            crf=opts.crf,
                            lossless=opts.lossless,
                            pixel_format=opts.pixel_format,
                            bframes=opts.bframes,
                            gop_size=eff_gop,
                            audio_wav_path=temp_wav,
                            audio_bitrate=opts.audio_bitrate,
                            sample_rate=sr,
                            audio_channels=audio_channels,
                            on_frame_written=_release_canvas,
                        )
                        return ctx.peak_open_decoders, ctx.gpu_frames_used

                (peak_open_decoders, gpu_frames_used), full_retries = self._run_with_bounded_retry(
                    _encode_full_uncached,
                    max_retries=eff_max_retries,
                    cancel_event=cancel_event,
                    deadline=deadline,
                    cleanup_paths=[part_path],
                    stage_label="encode_video_stream",
                )
                retries_used += full_retries
                chunks_rendered = max(1, (total_frames + eff_chunk_frames - 1) // eff_chunk_frames)
                frames_actually_rendered = total_frames
                stage_timings["video_render_s"] = round(time.perf_counter() - t_vid, 4)
                stage_timings["mux_s"] = 0.0
                peak_rss = max(peak_rss, _current_rss_mb())

            self._check_cancelled(cancel_event, deadline)
            self._check_overwrite_protection(project, raw_out)
            if not part_path.is_file() or part_path.stat().st_size <= 0:
                raise FrehmError("FREHM_E_ENCODE_FAILED", "Staged output file is missing or empty")

            os.replace(part_path, dst)
            out_sha = sha256_file_streaming(dst)
            peak_rss = max(peak_rss, _current_rss_mb())

            m_after = metal_gpu_info() if (gpu_frames_used > 0 or req_backend == "gpu") else None
            gpu_disp = int(m_after["total_dispatches"] - (m_before["total_dispatches"] if m_before else 0)) if m_after else 0
            gpu_ms = round(float(m_after["total_gpu_kernel_ms"] - (m_before["total_gpu_kernel_ms"] if m_before else 0.0)), 4) if m_after else 0.0
            b_used = "metal_gpu" if gpu_frames_used > 0 else ("native_cpu" if native_cpu_info()["available"] else "numpy_cpu")

            return RenderResult(
                ok=True,
                output_path=str(dst),
                frames_rendered=frames_actually_rendered,
                total_frames=total_frames,
                chunks_rendered=chunks_rendered,
                chunks_reused=chunks_reused,
                has_audio=has_audio,
                width=out_w,
                height=out_h,
                fps_num=fps.numerator,
                fps_den=fps.denominator,
                duration_s=float(Fraction(total_frames, 1) / fps),
                wall_s=round(time.perf_counter() - t_start, 4),
                peak_rss_mb=round(peak_rss, 2),
                sha256=out_sha,
                timing_mode=eff_timing_mode,
                peak_open_decoders=peak_open_decoders,
                stage_timings=stage_timings,
                backend_requested=req_backend,
                backend_used=b_used,
                gpu_device_name=m_after["device_name"] if (m_after and gpu_frames_used > 0) else None,
                gpu_dispatches=gpu_disp,
                gpu_frames_rendered=gpu_frames_used,
                gpu_kernel_ms=gpu_ms,
                retries_used=retries_used,
                corrupt_chunks_rebuilt=corrupt_chunks_rebuilt,
                stale_temps_cleaned=stale_temps_cleaned,
            )
        finally:
            for tmp in [part_path, temp_wav]:
                if tmp is not None and tmp.exists():
                    try:
                        tmp.unlink()
                    except OSError:
                        pass

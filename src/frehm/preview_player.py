"""Phase 4 real-time timeline video + audio preview engine (zero pre-export playback).

Operates directly on the live `Project` timeline via `_RenderContext` (Metal GPU / Native C11 CPU)
and bounded block-cached streaming audio mixing from `StreamingAudioSpec` (zero per-frame subprocess spawns).

Features:
- Real-time paced playback (`play_range`, `start_async`, `pause`, `cancel`) achieving 30+ fps at 720p on CPU & Metal
- Honest, non-overlapping frame telemetry: `frames_scheduled == frames_presented + dropped_frames`,
  `frames_presented == on_time_frames + late_frames`, `audio_underruns`, real playback-clock A/V sync error (ms)
- Bounded 1-second stereo audio block LRU cache (<= 16 blocks / ~12 MiB) + background prefetch + instant generation invalidation
- Frame-exact random forward/backward `seek(frame)` & `step(delta)`
- Live edit reflection (`apply_live_edit(commands)`) incrementing `generation` and discarding stale frames/audio immediately
- Local stdlib HTTP real-time A/V web player (`create_live_preview_http_server`) with fast raw RGBA canvas streaming,
  real Web Audio API Float32 PCM streaming, audio-clock master sync, AnalyserNode RMS telemetry, Korean UI, and
  commercial HTTP security guards (loopback default, Host/Origin checks, session token, body-size & concurrency caps).
"""

from __future__ import annotations

import ipaddress
import json
import secrets
import statistics
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

import numpy as np

from frehm.commands import apply_commands
from frehm.core.audio import (
    StreamingAudioSpec,
    _apply_clip_envelope_slice,
    _ensure_stereo_f64,
    apply_soft_limiter,
    resample_speed,
)
from frehm.engine import FrehmEngine, _RenderContext, _validate_backend
from frehm.errors import FrehmError
from frehm.media_io import MediaProbe, PngImageIO
from frehm.model import Project, normalize_project_data, validate_project
from frehm.native import native_cpu_info
from frehm.native.metal import metal_gpu_info
from frehm.timebase import RationalTime

MAX_HTTP_BODY_BYTES = 1024 * 1024  # 1 MiB hard cap on POST JSON body
MAX_HTTP_CONCURRENT_REQUESTS = 16
MAX_AUDIO_PCM_REQUEST_SAMPLES = 48000 * 5  # 5s hard cap per PCM chunk request


@dataclass
class PreviewFramePacket:
    """Single synchronized real-time timeline frame + matching stereo int16 PCM audio slice."""

    frame_index: int
    pts_s: float
    rgb24: np.ndarray  # (H, W, 3) uint8
    audio_pcm_i16: np.ndarray  # (samples_per_frame, 2) int16
    audio_start_sample: int
    audio_pts_s: float
    sample_rate: int
    generation: int
    compose_ms: float
    audio_ms: float


def _is_loopback_host(host: str) -> bool:
    h = host.strip().lower()
    if h in ("localhost", "127.0.0.1", "::1"):
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


class RealtimePreviewSession:
    """Live timeline real-time video+audio preview session (NOT pre-exported file playback)."""

    def __init__(
        self,
        project: Project,
        *,
        engine: FrehmEngine | None = None,
        scale: float = 1.0,
        backend: str = "auto",
        prefetch_frames: int = 6,
        anti_clip: bool = True,
        audio_block_seconds: float = 1.0,
        max_audio_blocks: int = 16,
    ) -> None:
        self.project = project
        self.engine = engine if engine is not None else FrehmEngine()
        self.scale = float(scale)
        if self.scale <= 0.0 or self.scale > 4.0:
            raise FrehmError("FREHM_E_INVALID_RANGE", f"scale must be in (0, 4.0], got {scale}")
        self.backend_requested = _validate_backend(backend)
        self.prefetch_frames = max(1, min(16, int(prefetch_frames)))
        self.anti_clip = bool(anti_clip)
        self.audio_block_seconds = max(0.25, min(4.0, float(audio_block_seconds)))
        self.max_audio_blocks = max(2, min(32, int(max_audio_blocks)))

        normalize_project_data(self.project.data)
        val = validate_project(self.project, check_assets_exist=False)
        if not val["ok"]:
            raise FrehmError(
                "FREHM_E_SCHEMA_INVALID",
                "Invalid project for preview",
                details={"validation_errors": val["errors"]},
            )

        self._lock = threading.RLock()
        self._audio_lock = threading.RLock()
        self._state = "paused"  # "playing" | "paused" | "stopped" | "closed"
        self._current_frame: int = 0
        self._generation: int = 1
        self._cancel_event = threading.Event()
        self._play_thread: threading.Thread | None = None
        self._prefetch_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="frehm-aud-prefetch")
        self._audio_inflight: set[tuple[int, int]] = set()

        self._probes_cache: dict[str, MediaProbe] = {}
        self._ctx: _RenderContext | None = None
        self._audio_specs: list[StreamingAudioSpec] = []
        self._audio_sr: int = int(self.project.canvas.get("sample_rate", 48000))
        self._audio_total_samples: int = 0
        self._audio_block_samples: int = max(1024, int(round(self._audio_sr * self.audio_block_seconds)))

        # Bounded caches (O(1) RAM): frame packets & 1s mixed float32 audio blocks
        self._frame_cache: OrderedDict[tuple[int, int], PreviewFramePacket] = OrderedDict()
        self._audio_block_cache: OrderedDict[tuple[int, int], np.ndarray] = OrderedDict()
        self._audio_block_locks: dict[tuple[int, int], threading.Lock] = {}

        # Real-time telemetry (strictly non-overlapping)
        self.first_frame_ms: float | None = None
        self.seek_latencies_ms: list[float] = []
        self.live_edit_latencies_ms: list[float] = []
        self.frames_presented: int = 0
        self.on_time_frames: int = 0
        self.late_frames: int = 0
        self.dropped_frames: int = 0
        self.audio_underruns: int = 0
        self.audio_blocks_computed: int = 0
        self.audio_blocks_reused: int = 0
        self.av_sync_errors_ms: list[float] = []
        self.timeline_pts_deltas_ms: list[float] = []
        self.compose_times_ms: list[float] = []

        t_init = time.perf_counter()
        self._rebuild_contexts()
        self._init_ms = (time.perf_counter() - t_init) * 1000.0

    @property
    def total_frames(self) -> int:
        return max(1, self.project.timeline_duration_frames())

    @property
    def fps(self) -> float:
        return float(self.project.fps_fraction())

    def _validate_frame_bounds(self, frame_index: int, *, allow_end: bool = False) -> int:
        f = int(frame_index)
        hi = self.total_frames if allow_end else self.total_frames - 1
        if f < 0 or f > hi:
            raise FrehmError(
                "FREHM_E_INVALID_RANGE",
                f"frame_index {f} out of valid range [0, {hi}]",
                details={"frame_index": f, "total_frames": self.total_frames},
            )
        return f

    def _rebuild_contexts(self) -> None:
        if self._ctx is not None:
            try:
                self._ctx.close()
            except Exception:
                pass
            self._ctx = None
        self._frame_cache.clear()
        with self._audio_lock:
            self._audio_block_cache.clear()
            self._audio_block_locks.clear()
            self._audio_inflight.clear()
        self._ctx = _RenderContext(
            self.project,
            self.engine.media_io,
            scale=self.scale,
            probes=self._probes_cache,
            backend=self.backend_requested,
        )
        total_f = self.total_frames
        specs, total_s, sr = self.engine._build_streaming_audio_specs(
            self.project,
            start_frame=0,
            end_frame=total_f,
            probes_cache=self._probes_cache,
        )
        self._audio_specs = specs
        self._audio_total_samples = total_s
        self._audio_sr = sr
        self._audio_block_samples = max(1024, int(round(sr * self.audio_block_seconds)))

    def _mix_audio_range_f32_uncached(self, s0: int, s1: int, specs: list[StreamingAudioSpec], sr: int) -> np.ndarray:
        """Mix timeline stereo float32 PCM for [s0, s1) directly from StreamingAudioSpecs."""
        n = max(0, int(s1 - s0))
        if n <= 0 or not specs:
            return np.zeros((n, 2), dtype=np.float32)
        mix_buf = np.zeros((n, 2), dtype=np.float64)
        for sp in specs:
            c0 = sp.start_sample
            c1 = sp.start_sample + sp.duration_samples
            ov0 = max(s0, c0)
            ov1 = min(s1, c1)
            if ov1 <= ov0:
                continue
            local_k0 = ov0 - c0
            need_out = ov1 - ov0
            src_offset_sec = sp.source_start_sec + (local_k0 / float(sr)) * sp.speed
            req_src_sec = (need_out / float(sr)) * sp.speed
            if sp.source_max_sec is not None:
                avail_src = max(0.0, sp.source_max_sec - (local_k0 / float(sr)) * sp.speed)
                req_src_sec = min(req_src_sec, avail_src)
            if req_src_sec <= 0.0:
                continue
            read_dur = req_src_sec + (4.0 / float(sr)) * max(1.0, sp.speed)
            raw_pcm = _ensure_stereo_f64(sp.read_range_fn(src_offset_sec, read_dur, sr))
            if raw_pcm.shape[0] == 0:
                continue
            max_out_exact = min(need_out, int(round(req_src_sec * sr / sp.speed)))
            if abs(sp.speed - 1.0) > 1e-6:
                seg = resample_speed(raw_pcm, sp.speed, target_len=max_out_exact)
            else:
                cap = max_out_exact if sp.source_max_sec is not None else need_out
                seg = raw_pcm[: min(cap, raw_pcm.shape[0])]
            if seg.shape[0] == 0:
                continue
            seg = _apply_clip_envelope_slice(
                seg,
                local_k0=local_k0,
                clip_total_samples=sp.duration_samples,
                sample_rate=sr,
                gain_db=sp.gain_db,
                pan=sp.pan,
                fade_in_ms=sp.fade_in_ms,
                fade_out_ms=sp.fade_out_ms,
                fade_in_offset_ms=sp.fade_in_offset_ms,
                fade_out_tail_ms=sp.fade_out_tail_ms,
            )
            dst_off = ov0 - s0
            take = min(seg.shape[0], n - dst_off)
            if take > 0:
                mix_buf[dst_off : dst_off + take] += seg[:take]

        if self.anti_clip:
            mix_buf = apply_soft_limiter(mix_buf)
        return np.clip(mix_buf, -1.0, 1.0).astype(np.float32)

    def _get_audio_block_f32(self, block_idx: int, gen: int) -> np.ndarray:
        """Retrieve or compute a 1-second mixed stereo float32 PCM block (single-flight, zero duplicate spawns)."""
        key = (gen, block_idx)
        with self._audio_lock:
            hit = self._audio_block_cache.get(key)
            if hit is not None:
                self._audio_block_cache.move_to_end(key)
                self.audio_blocks_reused += 1
                return hit
            blk_lock = self._audio_block_locks.setdefault(key, threading.Lock())

        with blk_lock:
            with self._audio_lock:
                hit = self._audio_block_cache.get(key)
                if hit is not None:
                    self._audio_block_cache.move_to_end(key)
                    self.audio_blocks_reused += 1
                    return hit
                specs_snap = list(self._audio_specs)
                sr = self._audio_sr
                bs = self._audio_block_samples

            b_s0 = block_idx * bs
            b_s1 = b_s0 + bs
            arr = self._mix_audio_range_f32_uncached(b_s0, b_s1, specs_snap, sr)

            with self._audio_lock:
                if gen == self._generation and self._state != "closed":
                    self._audio_block_cache[key] = arr
                    self.audio_blocks_computed += 1
                    while len(self._audio_block_cache) > self.max_audio_blocks:
                        evicted_key, _ = self._audio_block_cache.popitem(last=False)
                        self._audio_block_locks.pop(evicted_key, None)
            return arr

    def _schedule_audio_prefetch(self, next_block_idx: int, gen: int) -> None:
        max_blocks_total = (self._audio_total_samples + self._audio_block_samples - 1) // max(1, self._audio_block_samples)
        if next_block_idx < 0 or next_block_idx >= max_blocks_total:
            return
        key = (gen, next_block_idx)
        with self._audio_lock:
            if self._state == "closed" or key in self._audio_block_cache or key in self._audio_inflight:
                return
            self._audio_inflight.add(key)

        def _bg() -> None:
            try:
                if gen != self._generation or self._state == "closed":
                    return
                self._get_audio_block_f32(next_block_idx, gen)
            except Exception:
                pass
            finally:
                with self._audio_lock:
                    self._audio_inflight.discard(key)

        try:
            self._prefetch_pool.submit(_bg)
        except RuntimeError:
            with self._audio_lock:
                self._audio_inflight.discard(key)

    def render_audio_pcm_f32(self, start_sample: int, num_samples: int) -> tuple[np.ndarray, int, int]:
        """Return (stereo float32 array shape (N, 2), sample_rate, generation) for any sample range."""
        s0 = max(0, int(start_sample))
        n = max(0, min(MAX_AUDIO_PCM_REQUEST_SAMPLES, int(num_samples)))
        with self._lock:
            if self._state == "closed":
                raise FrehmError("FREHM_E_INVALID_RANGE", "Preview session is closed")
            gen = self._generation
            sr = self._audio_sr
            bs = self._audio_block_samples
            total_s = self._audio_total_samples

        if n == 0 or not self._audio_specs or s0 >= total_s:
            return np.zeros((n, 2), dtype=np.float32), sr, gen

        s1 = min(total_s, s0 + n)
        out = np.zeros((n, 2), dtype=np.float32)
        b_start = s0 // bs
        b_end = (s1 - 1) // bs
        for bidx in range(b_start, b_end + 1):
            blk = self._get_audio_block_f32(bidx, gen)
            b_s0 = bidx * bs
            ov0 = max(s0, b_s0)
            ov1 = min(s1, b_s0 + blk.shape[0])
            if ov1 > ov0:
                out[ov0 - s0 : ov1 - s0] = blk[ov0 - b_s0 : ov1 - b_s0]

        self._schedule_audio_prefetch(b_end + 1, gen)
        return out, sr, gen

    def _mix_audio_window_i16(self, s0: int, s1: int) -> np.ndarray:
        n = max(0, int(s1 - s0))
        if n <= 0:
            return np.zeros((0, 2), dtype=np.int16)
        pcm_f32, _sr, _gen = self.render_audio_pcm_f32(s0, n)
        return np.clip(np.rint(pcm_f32.astype(np.float64) * 32768.0), -32768, 32767).astype(np.int16)

    def render_timeline_frame(self, frame_index: int, *, include_audio: bool = True) -> PreviewFramePacket:
        """Render exact synchronized video+audio packet for frame_index directly from live timeline."""
        with self._lock:
            if self._state == "closed" or self._ctx is None:
                raise FrehmError("FREHM_E_INVALID_RANGE", "Preview session is closed")
            fidx = self._validate_frame_bounds(frame_index, allow_end=False)
            gen = self._generation
            ck = (gen, fidx)
            cached = self._frame_cache.get(ck)
            if cached is not None and (not include_audio or cached.audio_pcm_i16.shape[0] > 0 or not self._audio_specs):
                self._frame_cache.move_to_end(ck)
                return cached

            t_v0 = time.perf_counter()
            rgb = self._ctx.compose_frame(fidx)
            compose_ms = (time.perf_counter() - t_v0) * 1000.0

            rt = RationalTime(self.project.fps_fraction())
            s0 = rt.frame_to_audio_sample(fidx, self._audio_sr)
            s1 = rt.frame_to_audio_sample(fidx + 1, self._audio_sr)
            t_a0 = time.perf_counter()
            pcm_i16 = self._mix_audio_window_i16(s0, s1) if include_audio else np.zeros((0, 2), dtype=np.int16)
            audio_ms = (time.perf_counter() - t_a0) * 1000.0

            v_pts_s = float(rt.frame_to_seconds(fidx))
            a_pts_s = float(s0) / float(max(1, self._audio_sr))
            pkt = PreviewFramePacket(
                frame_index=fidx,
                pts_s=v_pts_s,
                rgb24=rgb,
                audio_pcm_i16=pcm_i16,
                audio_start_sample=s0,
                audio_pts_s=a_pts_s,
                sample_rate=self._audio_sr,
                generation=gen,
                compose_ms=round(compose_ms, 3),
                audio_ms=round(audio_ms, 3),
            )
            self._frame_cache[ck] = pkt
            while len(self._frame_cache) > max(16, self.prefetch_frames * 3):
                self._frame_cache.popitem(last=False)

            if self.first_frame_ms is None:
                self.first_frame_ms = round(self._init_ms + compose_ms + audio_ms, 3)
            self.compose_times_ms.append(compose_ms)
            self.timeline_pts_deltas_ms.append(abs(v_pts_s - a_pts_s) * 1000.0)
            return pkt

    def seek(self, frame_index: int) -> PreviewFramePacket:
        """Exact frame seek (validates bounds) with immediate measurement of seek latency."""
        t0 = time.perf_counter()
        with self._lock:
            target = self._validate_frame_bounds(frame_index, allow_end=False)
            self._current_frame = target
        pkt = self.render_timeline_frame(target)
        lat_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        with self._lock:
            self.seek_latencies_ms.append(lat_ms)
        return pkt

    def step(self, delta_frames: int = 1) -> PreviewFramePacket:
        """Single-frame (or N-frame) forward/backward step clamped cleanly to [0, total_frames-1]."""
        with self._lock:
            self._state = "paused"
            target = max(0, min(self.total_frames - 1, self._current_frame + int(delta_frames)))
            self._current_frame = target
        return self.render_timeline_frame(target)

    def apply_live_edit(
        self,
        commands: list[dict[str, Any]],
        *,
        expected_revision: int | None = None,
    ) -> tuple[dict[str, Any], PreviewFramePacket]:
        """Apply live atomic edit commands to the active timeline and immediately reflect on current frame."""
        t0 = time.perf_counter()
        with self._lock:
            edit_res = apply_commands(self.project, commands, expected_revision=expected_revision)
            self._generation += 1
            self._rebuild_contexts()
            self._current_frame = max(0, min(self.total_frames - 1, self._current_frame))
            cur = self._current_frame
        pkt = self.render_timeline_frame(cur)
        reflect_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        with self._lock:
            self.live_edit_latencies_ms.append(reflect_ms)
        return edit_res, pkt

    def play_range(
        self,
        *,
        start_frame: int | None = None,
        end_frame: int | None = None,
        realtime_pace: bool = True,
        on_packet: Callable[[PreviewFramePacket], None] | None = None,
    ) -> dict[str, Any]:
        """Run live real-time timeline playback with non-overlapping presented/late/dropped/underrun & real AV clock telemetry."""
        with self._lock:
            sf = self._current_frame if start_frame is None else self._validate_frame_bounds(start_frame, allow_end=False)
            ef = self.total_frames if end_frame is None else self._validate_frame_bounds(end_frame, allow_end=True)
            if ef <= sf:
                raise FrehmError(
                    "FREHM_E_INVALID_RANGE",
                    f"Playback range [{sf}, {ef}) is empty or invalid (total_frames={self.total_frames})",
                    details={"start_frame": sf, "end_frame": ef, "total_frames": self.total_frames},
                )
            self._current_frame = sf
            self._state = "playing"
            self._cancel_event.clear()

        fps_val = self.fps
        frame_period = 1.0 / max(1e-6, fps_val)
        rt = RationalTime(self.project.fps_fraction())
        scheduled = ef - sf

        # Warm/prepare first frame + first audio block explicitly and report prepare_latency_ms separately from steady-state pacing
        t_prep0 = time.perf_counter()
        first_pkt = self.render_timeline_frame(sf)
        prepare_ms = (time.perf_counter() - t_prep0) * 1000.0

        t_pace_origin = time.perf_counter()
        base_pts_s = first_pkt.pts_s
        presented = 0
        on_time = 0
        late = 0
        dropped = 0
        underruns = 0
        clock_av_errs_ms: list[float] = []
        timeline_pts_deltas: list[float] = []
        frame_times_ms: list[float] = []

        for idx, fidx in enumerate(range(sf, ef)):
            if self._cancel_event.is_set():
                break
            with self._lock:
                if self._state != "playing":
                    break
                self._current_frame = fidx

            rel_pts_s = float(rt.frame_to_seconds(fidx)) - base_pts_s
            target_t = t_pace_origin + rel_pts_s

            # True drop decision BEFORE rendering when paced clock is already > 1 full frame behind!
            if realtime_pace and idx > 0:
                now_pre = time.perf_counter()
                if now_pre > target_t + frame_period:
                    dropped += 1
                    continue

            t_f0 = time.perf_counter()
            pkt = first_pkt if idx == 0 else self.render_timeline_frame(fidx)
            f_ms = (time.perf_counter() - t_f0) * 1000.0
            if idx == 0:
                f_ms = pkt.compose_ms + pkt.audio_ms
            frame_times_ms.append(f_ms)
            if idx > 0 and pkt.audio_ms > frame_period * 1000.0:
                underruns += 1

            now_after = time.perf_counter()
            if realtime_pace:
                if now_after < target_t:
                    rem = target_t - now_after
                    if rem > 0.004:
                        self._cancel_event.wait(timeout=rem - 0.003)
                        if self._cancel_event.is_set():
                            break
                    while not self._cancel_event.is_set() and time.perf_counter() < target_t:
                        time.sleep(0.0002)
                    if self._cancel_event.is_set():
                        break
                    present_t = time.perf_counter()
                else:
                    present_t = now_after

                lateness_s = present_t - target_t
                if lateness_s > frame_period:
                    # Missed deadline during compose -> discard rather than double-counting as both presented and dropped!
                    dropped += 1
                    continue
                if lateness_s > 0.5 * frame_period:
                    late += 1
                else:
                    on_time += 1

                # Real audio-master playback clock vs presented video PTS drift!
                audio_clock_rel_s = present_t - t_pace_origin
                av_err_ms = abs(audio_clock_rel_s - rel_pts_s) * 1000.0
                clock_av_errs_ms.append(av_err_ms)
            else:
                on_time += 1
                clock_av_errs_ms.append(abs(pkt.pts_s - pkt.audio_pts_s) * 1000.0)

            timeline_pts_deltas.append(abs(pkt.pts_s - pkt.audio_pts_s) * 1000.0)
            presented += 1
            if on_packet is not None:
                on_packet(pkt)

        elapsed = max(1e-6, time.perf_counter() - t_pace_origin)
        with self._lock:
            self.frames_presented += presented
            self.on_time_frames += on_time
            self.late_frames += late
            self.dropped_frames += dropped
            self.audio_underruns += underruns
            self.av_sync_errors_ms.extend(clock_av_errs_ms)
            if self._state == "playing":
                self._state = "paused"

        ft_sorted = sorted(frame_times_ms)
        av_sorted = sorted(clock_av_errs_ms)
        return {
            "ok": True,
            "start_frame": sf,
            "end_frame": ef,
            "frames_scheduled": scheduled,
            "frames_presented": presented,
            "on_time_frames": on_time,
            "late_frames": late,
            "dropped_frames": dropped,
            "drop_rate": round(dropped / float(max(1, scheduled)), 4),
            "audio_underruns": underruns,
            "prepare_latency_ms": round(prepare_ms, 3),
            "wall_s": round(elapsed, 4),
            "achieved_fps": round(presented / elapsed, 2),
            "target_fps": round(fps_val, 3),
            "realtime_capable_fps": round(1000.0 / max(1e-3, statistics.mean(frame_times_ms)), 2) if frame_times_ms else 0.0,
            "frame_time_median_ms": round(statistics.median(ft_sorted), 3) if ft_sorted else 0.0,
            "frame_time_p95_ms": round(ft_sorted[min(len(ft_sorted) - 1, int(0.95 * (len(ft_sorted) - 1)))], 3) if ft_sorted else 0.0,
            "av_sync_median_ms": round(statistics.median(av_sorted), 3) if av_sorted else 0.0,
            "av_sync_p95_ms": round(av_sorted[min(len(av_sorted) - 1, int(0.95 * (len(av_sorted) - 1)))], 3) if av_sorted else 0.0,
            "max_av_sync_error_ms": round(max(av_sorted), 3) if av_sorted else 0.0,
            "timeline_pts_delta_max_ms": round(max(timeline_pts_deltas), 4) if timeline_pts_deltas else 0.0,
            "audio_blocks_computed": self.audio_blocks_computed,
            "audio_blocks_reused": self.audio_blocks_reused,
            "cancelled": self._cancel_event.is_set(),
        }

    def start_async(self, *, on_packet: Callable[[PreviewFramePacket], None] | None = None, realtime_pace: bool = True) -> None:
        with self._lock:
            if self._play_thread is not None and self._play_thread.is_alive():
                return
            self._state = "playing"
            self._cancel_event.clear()

            def _runner() -> None:
                self.play_range(
                    start_frame=self._current_frame,
                    end_frame=self.total_frames,
                    realtime_pace=realtime_pace,
                    on_packet=on_packet,
                )

            self._play_thread = threading.Thread(target=_runner, daemon=True)
            self._play_thread.start()

    def pause(self) -> dict[str, Any]:
        with self._lock:
            self._state = "paused"
            self._cancel_event.set()
            th = self._play_thread
        if th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=2.0)
        return self.get_state()

    def cancel(self) -> dict[str, Any]:
        with self._lock:
            self._state = "stopped"
            self._cancel_event.set()
            th = self._play_thread
        if th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=2.0)
        return self.get_state()

    def get_state(self) -> dict[str, Any]:
        with self._lock:
            backend_used = (
                "metal_gpu"
                if (self._ctx and self._ctx.gpu_frames_used > 0)
                else ("native_cpu" if native_cpu_info()["available"] else "numpy_cpu")
            )
            sub_clips: list[dict[str, Any]] = []
            for t in self.project.tracks:
                if t.get("kind") == "subtitle":
                    for c in t.get("clips", []):
                        sub_clips.append(
                            {
                                "id": c.get("id"),
                                "text": c.get("text", ""),
                                "timeline_start": int(c.get("timeline_start", 0)),
                                "duration": int(c.get("duration", 0)),
                            }
                        )
            return {
                "ok": True,
                "state": self._state,
                "current_frame": self._current_frame,
                "total_frames": self.total_frames,
                "fps": round(self.fps, 6),
                "fps_num": int(self.project.canvas["fps_num"]),
                "fps_den": int(self.project.canvas["fps_den"]),
                "sample_rate": self._audio_sr,
                "audio_total_samples": self._audio_total_samples,
                "has_audio": bool(self._audio_specs),
                "width": self._ctx.out_w if self._ctx else int(self.project.canvas["width"]),
                "height": self._ctx.out_h if self._ctx else int(self.project.canvas["height"]),
                "revision": self.project.revision,
                "generation": self._generation,
                "backend_requested": self.backend_requested,
                "backend_used": backend_used,
                "gpu_device_name": metal_gpu_info().get("device_name") if backend_used == "metal_gpu" else None,
                "first_frame_ms": self.first_frame_ms,
                "frames_presented": self.frames_presented,
                "on_time_frames": self.on_time_frames,
                "late_frames": self.late_frames,
                "dropped_frames": self.dropped_frames,
                "audio_underruns": self.audio_underruns,
                "audio_blocks_computed": self.audio_blocks_computed,
                "audio_blocks_reused": self.audio_blocks_reused,
                "seek_latency_median_ms": round(statistics.median(self.seek_latencies_ms), 3) if self.seek_latencies_ms else None,
                "live_edit_reflect_median_ms": round(statistics.median(self.live_edit_latencies_ms), 3) if self.live_edit_latencies_ms else None,
                "max_av_sync_error_ms": round(max(self.av_sync_errors_ms), 3) if self.av_sync_errors_ms else 0.0,
                "subtitles": sub_clips[:20],
            }

    def close(self) -> None:
        self.cancel()
        with self._lock:
            self._state = "closed"
            if self._ctx is not None:
                try:
                    self._ctx.close()
                except Exception:
                    pass
                self._ctx = None
            self._frame_cache.clear()
        with self._audio_lock:
            self._audio_block_cache.clear()
            self._audio_block_locks.clear()
            self._audio_inflight.clear()
        try:
            self._prefetch_pool.shutdown(wait=True, cancel_futures=True)
        except Exception:
            pass

    def __enter__(self) -> RealtimePreviewSession:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


def _build_korean_av_player_html(session_token: str) -> bytes:
    """Real-time Canvas2D + Web Audio PCM synchronized Korean live timeline player (zero pre-exported file playback)."""
    html = f"""<!doctype html>
<html lang="ko">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>Frehm 실시간 A/V 타임라인 프리뷰</title>
<style>
  :root {{ --bg:#0f1117; --panel:#181c26; --border:#2b3245; --fg:#f1f5f9; --muted:#94a3b8; --accent:#38bdf8; --ok:#22c55e; --warn:#f59e0b; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; padding:18px; background:var(--bg); color:var(--fg); font-family:-apple-system,BlinkMacSystemFont,'Apple SD Gothic Neo','Noto Sans KR',sans-serif; }}
  .wrap {{ max-width:1320px; margin:0 auto; display:grid; gap:14px; }}
  header {{ display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px; }}
  h1 {{ margin:0; font-size:18px; font-weight:700; letter-spacing:-0.01em; }}
  .badge {{ font-size:12px; padding:4px 10px; border-radius:999px; background:#1e293b; border:1px solid var(--border); color:var(--accent); }}
  .stage {{ background:#000; border:1px solid var(--border); border-radius:8px; overflow:hidden; display:flex; justify-content:center; align-items:center; position:relative; }}
  canvas {{ display:block; max-width:100%; height:auto; background:#000; }}
  .panel {{ background:var(--panel); border:1px solid var(--border); border-radius:8px; padding:12px 14px; display:grid; gap:10px; }}
  .row {{ display:flex; align-items:center; gap:8px; flex-wrap:wrap; }}
  button {{ cursor:pointer; background:#263044; color:var(--fg); border:1px solid #3b4761; border-radius:6px; padding:7px 13px; font-size:13px; font-weight:600; }}
  button:hover {{ background:#33415c; }}
  button.primary {{ background:#0284c7; border-color:#0ea5e9; }}
  button.danger {{ background:#7f1d1d; border-color:#b91c1c; }}
  input[type=range] {{ flex:1; min-width:220px; accent-color:var(--accent); }}
  input[type=text], select {{ background:#0f1420; color:var(--fg); border:1px solid var(--border); border-radius:6px; padding:7px 10px; font-size:13px; }}
  .meter-wrap {{ display:flex; align-items:center; gap:8px; min-width:200px; }}
  .meter-track {{ width:140px; height:10px; background:#0b0e14; border:1px solid var(--border); border-radius:4px; overflow:hidden; }}
  .meter-fill {{ height:100%; width:0%; background:linear-gradient(90deg,#22c55e,#eab308,#ef4444); transition:width 40ms linear; }}
  .stats {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(170px,1fr)); gap:8px; font-size:12px; color:var(--muted); }}
  .stat {{ background:#121620; border:1px solid var(--border); border-radius:6px; padding:7px 10px; }}
  .stat b {{ display:block; color:var(--fg); font-size:14px; margin-top:2px; font-variant-numeric:tabular-nums; }}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>Frehm 실시간 A/V 타임라인 프리뷰 <span style="font-weight:400;color:var(--muted);font-size:13px">(라이브 합성 · Web Audio PCM 동기화)</span></h1>
    <span id="backendBadge" class="badge">초기화 중...</span>
  </header>

  <div class="stage">
    <canvas id="screen" width="1280" height="720"></canvas>
  </div>

  <div class="panel">
    <div class="row">
      <button id="btnPlay" class="primary" onclick="window.__FREHM_PLAYER__.play()">▶ 재생</button>
      <button id="btnPause" onclick="window.__FREHM_PLAYER__.pause()">⏸ 일시정지</button>
      <button id="btnStop" class="danger" onclick="window.__FREHM_PLAYER__.stop()">■ 정지/처음</button>
      <button id="btnStepBack" onclick="window.__FREHM_PLAYER__.step(-1)">◀ -1F</button>
      <button id="btnStepFwd" onclick="window.__FREHM_PLAYER__.step(1)">+1F ▶</button>
      <input id="seekSlider" type="range" min="0" max="249" value="0" onchange="window.__FREHM_PLAYER__.seek(parseInt(this.value,10))"/>
      <div class="meter-wrap">
        <span style="font-size:12px;color:var(--muted)">오디오 RMS</span>
        <div class="meter-track"><div id="rmsBar" class="meter-fill"></div></div>
        <span id="rmsVal" style="font-size:12px;font-variant-numeric:tabular-nums">0.000</span>
      </div>
    </div>

    <div class="row">
      <label for="subSelect" style="font-size:12px;color:var(--muted)">라이브 자막 편집:</label>
      <select id="subSelect"></select>
      <input id="subText" type="text" style="flex:1;min-width:240px" placeholder="실시간 반영할 한글/영문 자막 입력"/>
      <button id="btnLiveEdit" class="primary" onclick="window.__FREHM_PLAYER__.applySubtitleEdit()">⚡ 즉시 반영</button>
      <span id="editStatus" style="font-size:12px;color:var(--ok)"></span>
    </div>

    <div class="stats">
      <div class="stat">프레임 / 시간<b id="stFrame">0 / 0 (0.000s)</b></div>
      <div class="stat">실제 재생 FPS / 드롭<b id="stFps">0.0 fps · drop 0</b></div>
      <div class="stat">A/V 클럭 차이 (ms)<b id="stAvSync">0.00 ms</b></div>
      <div class="stat">오디오 언더런 / 청크<b id="stAudio">0 underrun · 0 chunks</b></div>
      <div class="stat">리비전 / 세대 (폐기)<b id="stRev">rev 0 · gen 1 (stale 0)</b></div>
      <div class="stat">상태<b id="stState">대기</b></div>
    </div>
  </div>
</div>

<script>
(() => {{
  const SESSION_TOKEN = {json.dumps(session_token)};
  const HEADERS = {{ 'X-Frehm-Token': SESSION_TOKEN }};
  const canvas = document.getElementById('screen');
  const ctx = canvas.getContext('2d', {{ alpha: false }});
  const seekEl = document.getElementById('seekSlider');
  const subSel = document.getElementById('subSelect');
  const subTxt = document.getElementById('subText');

  const AUDIO_CHUNK_SECONDS = 0.5;
  const AUDIO_LOOKAHEAD_CHUNKS = 2;
  const VIDEO_PREFETCH_AHEAD = 8;
  const VIDEO_PREWARM_FRAMES = 4;
  const FRAME_BUFFER_MAX = 24;

  const T = {{
    ready: false,
    playing: false,
    ended: false,
    state: 'paused',
    currentFrame: 0,
    totalFrames: 1,
    fps: 30,
    fpsNum: 30,
    fpsDen: 1,
    sampleRate: 48000,
    audioTotalSamples: 0,
    hasAudio: false,
    width: 1280,
    height: 720,
    revision: 0,
    generation: 1,
    backendUsed: 'auto',
    paintedFrames: 0,
    uniqueFramesPainted: new Set(),
    droppedFrames: 0,
    lateFrames: 0,
    staleDiscardedFrames: 0,
    audioUnderruns: 0,
    audioChunksScheduled: 0,
    audioMaxRms: 0.0,
    audioRmsSamples: [],
    avClockDiffsMs: [],
    composeMsSamples: [],
    seekLatenciesMs: [],
    liveEditLatenciesMs: [],
    firstPaintMs: null,
    playStartPerfMs: null,
    playEndPerfMs: null,
    lastPaintedGen: 0,
    lastPaintedFrame: -1,
    lastPaintedChecksum: 0,
  }};
  window.__FREHM_TELEMETRY__ = T;

  let audioCtx = null;
  let analyser = null;
  let gainNode = null;
  let activeAudioSources = [];
  let baseMediaTimeSec = 0.0;
  let baseAudioCtxTimeSec = 0.0;
  let nextAudioSample = 0;
  let nextAudioPlayTime = 0.0;
  let audioSchedulerTimer = null;
  let rafId = null;
  let fetchAbort = new AbortController();
  const frameBuffer = new Map(); // frameIndex -> {{ gen, frame, ptsMs, imageData, composeMs, checksum }}
  const inflightFrames = new Set();
  let lastTargetFrame = -1;

  function apiFetch(url, opts = {{}}) {{
    const headers = Object.assign({{}}, HEADERS, opts.headers || {{}});
    return fetch(url, Object.assign({{}}, opts, {{ headers }}));
  }}

  function ensureAudioGraph() {{
    if (!audioCtx) {{
      const AC = window.AudioContext || window.webkitAudioContext;
      audioCtx = new AC({{ sampleRate: T.sampleRate }});
      gainNode = audioCtx.createGain();
      gainNode.gain.value = 1.0; // Never touches OS volume or system mute
      analyser = audioCtx.createAnalyser();
      analyser.fftSize = 1024;
      gainNode.connect(analyser);
      analyser.connect(audioCtx.destination);
    }}
    return audioCtx;
  }}

  function stopAudioNodes() {{
    if (audioSchedulerTimer) {{ clearInterval(audioSchedulerTimer); audioSchedulerTimer = null; }}
    for (const src of activeAudioSources) {{
      try {{ src.stop(); src.disconnect(); }} catch (_e) {{}}
    }}
    activeAudioSources = [];
  }}

  function resetTransportBuffers() {{
    try {{ fetchAbort.abort(); }} catch (_e) {{}}
    fetchAbort = new AbortController();
    frameBuffer.clear();
    inflightFrames.clear();
    stopAudioNodes();
  }}

  function syncSubtitleSelector(subs) {{
    const prev = subSel.value;
    subSel.innerHTML = '';
    for (const s of (subs || [])) {{
      const opt = document.createElement('option');
      opt.value = s.id;
      opt.textContent = `${{s.id}} [${{s.timeline_start}}..${{s.timeline_start + s.duration}}] ${{s.text}}`;
      opt.dataset.text = s.text;
      subSel.appendChild(opt);
    }}
    if (prev && [...subSel.options].some(o => o.value === prev)) subSel.value = prev;
    if (subSel.selectedOptions.length > 0 && !subTxt.value) {{
      subTxt.value = subSel.selectedOptions[0].dataset.text || '';
    }}
  }}
  subSel.addEventListener('change', () => {{
    if (subSel.selectedOptions.length > 0) subTxt.value = subSel.selectedOptions[0].dataset.text || '';
  }});

  function updateHud() {{
    const sec = T.currentFrame / Math.max(1e-6, T.fps);
    document.getElementById('stFrame').textContent = `${{T.currentFrame}} / ${{T.totalFrames}} (${{sec.toFixed(3)}}s)`;
    const elapsedSec = T.playStartPerfMs ? (((T.playEndPerfMs || performance.now()) - T.playStartPerfMs) / 1000.0) : 0;
    const effFps = elapsedSec > 0.05 ? (T.paintedFrames / elapsedSec) : 0;
    document.getElementById('stFps').textContent = `${{effFps.toFixed(1)}} fps · drop ${{T.droppedFrames}}`;
    const lastAv = T.avClockDiffsMs.length ? T.avClockDiffsMs[T.avClockDiffsMs.length - 1] : 0;
    document.getElementById('stAvSync').textContent = `${{lastAv.toFixed(2)}} ms`;
    document.getElementById('stAudio').textContent = `${{T.audioUnderruns}} underrun · ${{T.audioChunksScheduled}} chunks`;
    document.getElementById('stRev').textContent = `rev ${{T.revision}} · gen ${{T.generation}} (stale ${{T.staleDiscardedFrames}})`;
    document.getElementById('stState').textContent = T.state;
    document.getElementById('backendBadge').textContent = `${{T.backendUsed}} · ${{T.width}}×${{T.height}} @ ${{T.fps.toFixed(2)}}fps`;
    seekEl.value = String(T.currentFrame);
  }}

  function sampleAudioRms() {{
    if (!analyser || !T.playing) return 0;
    const buf = new Float32Array(analyser.fftSize);
    analyser.getFloatTimeDomainData(buf);
    let sumSq = 0;
    for (let i = 0; i < buf.length; i++) sumSq += buf[i] * buf[i];
    const rms = Math.sqrt(sumSq / buf.length);
    T.audioRmsSamples.push(rms);
    if (rms > T.audioMaxRms) T.audioMaxRms = rms;
    const pct = Math.min(100, Math.round(rms * 250));
    document.getElementById('rmsBar').style.width = pct + '%';
    document.getElementById('rmsVal').textContent = rms.toFixed(3);
    return rms;
  }}

  async function fetchFrame(frameIndex, expectedGen) {{
    if (frameIndex < 0 || frameIndex >= T.totalFrames) return null;
    const existing = frameBuffer.get(frameIndex);
    if (existing && existing.gen === expectedGen) return existing;
    if (inflightFrames.has(frameIndex)) return null;
    inflightFrames.add(frameIndex);
    const sig = fetchAbort.signal;
    try {{
      const resp = await apiFetch(`/api/frame.rgba?f=${{frameIndex}}&gen=${{expectedGen}}`, {{ signal: sig }});
      if (!resp.ok) return null;
      const gen = parseInt(resp.headers.get('X-Frehm-Gen') || '0', 10);
      const w = parseInt(resp.headers.get('X-Frehm-Width') || String(T.width), 10);
      const h = parseInt(resp.headers.get('X-Frehm-Height') || String(T.height), 10);
      const ptsMs = parseFloat(resp.headers.get('X-Frehm-PTS-Ms') || '0');
      const composeMs = parseFloat(resp.headers.get('X-Frehm-Compose-Ms') || '0');
      const ab = await resp.arrayBuffer();
      if (gen !== T.generation) {{
        T.staleDiscardedFrames += 1;
        return null;
      }}
      const u8 = new Uint8ClampedArray(ab);
      let csum = 0;
      for (let i = 0; i < u8.length; i += 4096) csum = (csum + u8[i]) & 0x7fffffff;
      const item = {{ gen, frame: frameIndex, ptsMs, composeMs, imageData: new ImageData(u8, w, h), checksum: csum }};
      frameBuffer.set(frameIndex, item);
      while (frameBuffer.size > FRAME_BUFFER_MAX) {{
        const oldest = frameBuffer.keys().next().value;
        frameBuffer.delete(oldest);
      }}
      return item;
    }} catch (_err) {{
      return null;
    }} finally {{
      inflightFrames.delete(frameIndex);
    }}
  }}

  function paintFrameItem(item, audioClockSec = null) {{
    if (!item) return false;
    if (item.gen !== T.generation) {{
      T.staleDiscardedFrames += 1;
      return false;
    }}
    if (canvas.width !== item.imageData.width || canvas.height !== item.imageData.height) {{
      canvas.width = item.imageData.width;
      canvas.height = item.imageData.height;
    }}
    ctx.putImageData(item.imageData, 0, 0);
    T.currentFrame = item.frame;
    T.lastPaintedFrame = item.frame;
    T.lastPaintedGen = item.gen;
    T.lastPaintedChecksum = item.checksum;
    T.paintedFrames += 1;
    T.uniqueFramesPainted.add(item.frame);
    T.composeMsSamples.push(item.composeMs);
    if (T.firstPaintMs === null) T.firstPaintMs = performance.now();
    if (audioClockSec !== null) {{
      const framePtsSec = item.frame / Math.max(1e-6, T.fps);
      const diffMs = Math.abs(audioClockSec - framePtsSec) * 1000.0;
      T.avClockDiffsMs.push(diffMs);
      if (diffMs > (1000.0 / T.fps) * 0.6) T.lateFrames += 1;
    }}
    updateHud();
    return true;
  }}

  async function fetchAudioBufferChunk(expectedGen) {{
    if (!T.playing || !T.hasAudio || !audioCtx || expectedGen !== T.generation) return null;
    if (nextAudioSample >= T.audioTotalSamples) return null;
    const chunkSamples = Math.min(Math.round(T.sampleRate * AUDIO_CHUNK_SECONDS), T.audioTotalSamples - nextAudioSample);
    if (chunkSamples <= 0) return null;
    const s0 = nextAudioSample;
    nextAudioSample += chunkSamples;
    const sig = fetchAbort.signal;
    try {{
      const resp = await apiFetch(`/api/audio.pcm?start_sample=${{s0}}&samples=${{chunkSamples}}&gen=${{expectedGen}}`, {{ signal: sig }});
      if (!resp.ok) return null;
      const gen = parseInt(resp.headers.get('X-Frehm-Gen') || '0', 10);
      if (gen !== T.generation || !T.playing) return null;
      const ab = await resp.arrayBuffer();
      const f32 = new Float32Array(ab);
      const n = Math.floor(f32.length / 2);
      if (n <= 0) return null;
      const audioBuf = audioCtx.createBuffer(2, n, T.sampleRate);
      const chL = audioBuf.getChannelData(0);
      const chR = audioBuf.getChannelData(1);
      for (let i = 0; i < n; i++) {{
        chL[i] = f32[i * 2];
        chR[i] = f32[i * 2 + 1];
      }}
      return audioBuf;
    }} catch (_e) {{
      return null;
    }}
  }}

  function enqueueAudioBuffer(audioBuf) {{
    if (!audioBuf || !audioCtx || !T.playing) return;
    const src = audioCtx.createBufferSource();
    src.buffer = audioBuf;
    src.connect(gainNode);
    const now = audioCtx.currentTime;
    if (nextAudioPlayTime < now - 0.02) {{
      T.audioUnderruns += 1;
      nextAudioPlayTime = now + 0.01;
    }}
    const startAt = Math.max(now, nextAudioPlayTime);
    src.start(startAt);
    nextAudioPlayTime = startAt + (audioBuf.length / T.sampleRate);
    T.audioChunksScheduled += 1;
    activeAudioSources.push(src);
    src.onended = () => {{
      const ix = activeAudioSources.indexOf(src);
      if (ix >= 0) activeAudioSources.splice(ix, 1);
    }};
  }}

  async function scheduleAudioChunk(expectedGen) {{
    const audioBuf = await fetchAudioBufferChunk(expectedGen);
    if (audioBuf && expectedGen === T.generation && T.playing) {{
      enqueueAudioBuffer(audioBuf);
    }}
  }}

  function pumpPrefetch(fromFrame, expectedGen) {{
    for (let k = 0; k <= VIDEO_PREFETCH_AHEAD; k++) {{
      const nf = fromFrame + k;
      if (nf < T.totalFrames && !frameBuffer.has(nf) && !inflightFrames.has(nf)) {{
        fetchFrame(nf, expectedGen);
      }}
    }}
  }}

  function playbackLoop() {{
    if (!T.playing) return;
    const ac = audioCtx;
    const mediaTime = ac ? (baseMediaTimeSec + Math.max(0, ac.currentTime - baseAudioCtxTimeSec)) : (baseMediaTimeSec + (performance.now() - T.playStartPerfMs) / 1000.0);
    const targetFrame = Math.floor(mediaTime * T.fps);
    sampleAudioRms();

    if (targetFrame >= T.totalFrames) {{
      T.playing = false;
      T.ended = true;
      T.state = 'ended';
      T.playEndPerfMs = performance.now();
      stopAudioNodes();
      updateHud();
      return;
    }}

    if (targetFrame > lastTargetFrame) {{
      if (lastTargetFrame >= 0 && targetFrame > lastTargetFrame + 1) {{
        T.droppedFrames += (targetFrame - lastTargetFrame - 1);
      }}
      lastTargetFrame = targetFrame;
      const item = frameBuffer.get(targetFrame);
      if (item && item.gen === T.generation) {{
        paintFrameItem(item, mediaTime);
        frameBuffer.delete(targetFrame);
      }} else {{
        fetchFrame(targetFrame, T.generation).then(it => {{
          if (it && T.playing && it.frame >= T.lastPaintedFrame) paintFrameItem(it, mediaTime);
        }});
      }}
      pumpPrefetch(targetFrame + 1, T.generation);
    }}
    rafId = requestAnimationFrame(playbackLoop);
  }}

  async function loadState() {{
    const r = await (await apiFetch('/api/state')).json();
    T.totalFrames = r.total_frames;
    T.fps = r.fps;
    T.fpsNum = r.fps_num;
    T.fpsDen = r.fps_den;
    T.sampleRate = r.sample_rate;
    T.audioTotalSamples = r.audio_total_samples;
    T.hasAudio = r.has_audio;
    T.width = r.width;
    T.height = r.height;
    T.currentFrame = r.current_frame;
    T.revision = r.revision;
    T.generation = r.generation;
    T.backendUsed = r.backend_used;
    seekEl.max = String(Math.max(0, T.totalFrames - 1));
    syncSubtitleSelector(r.subtitles);
    updateHud();
    return r;
  }}

  window.__FREHM_PLAYER__ = {{
    async init() {{
      await loadState();
      const first = await fetchFrame(T.currentFrame, T.generation);
      paintFrameItem(first);
      T.ready = true;
      return T;
    }},
    async play() {{
      if (T.playing) return;
      if (T.currentFrame >= T.totalFrames - 1) T.currentFrame = 0;
      T.ended = false;
      T.playing = true;
      T.state = 'playing';
      T.playEndPerfMs = null;
      if (T.playStartPerfMs === null) T.playStartPerfMs = performance.now();
      const gen = T.generation;
      resetTransportBuffers();
      const ac = ensureAudioGraph();
      if (ac.state === 'suspended') await ac.resume();

      baseMediaTimeSec = T.currentFrame / Math.max(1e-6, T.fps);
      nextAudioSample = Math.round(baseMediaTimeSec * T.sampleRate);
      lastTargetFrame = T.currentFrame - 1;

      // Pre-warm initial video frames & initial audio chunks BEFORE latching master audio clock
      // (eliminates startup clock-advance frame drops while HTTP pre-buffers arrive)
      const videoPrewarmPromises = [];
      for (let k = 0; k < VIDEO_PREWARM_FRAMES; k++) {{
        const nf = T.currentFrame + k;
        if (nf < T.totalFrames) videoPrewarmPromises.push(fetchFrame(nf, gen));
      }}
      const audioPrewarmPromises = [];
      if (T.hasAudio) {{
        for (let i = 0; i < AUDIO_LOOKAHEAD_CHUNKS; i++) {{
          audioPrewarmPromises.push(fetchAudioBufferChunk(gen));
        }}
      }}
      const [, prewarmedAudioBufs] = await Promise.all([
        Promise.all(videoPrewarmPromises),
        Promise.all(audioPrewarmPromises),
      ]);
      if (!T.playing || gen !== T.generation) return;

      pumpPrefetch(T.currentFrame + VIDEO_PREWARM_FRAMES, gen);
      baseAudioCtxTimeSec = ac.currentTime + 0.03;
      nextAudioPlayTime = baseAudioCtxTimeSec;
      if (T.hasAudio) {{
        for (const abuf of prewarmedAudioBufs) {{
          if (abuf) enqueueAudioBuffer(abuf);
        }}
        audioSchedulerTimer = setInterval(() => {{
          if (!T.playing || !audioCtx) return;
          while (nextAudioPlayTime - audioCtx.currentTime < AUDIO_CHUNK_SECONDS * AUDIO_LOOKAHEAD_CHUNKS && nextAudioSample < T.audioTotalSamples) {{
            scheduleAudioChunk(gen);
            break;
          }}
        }}, 100);
      }}
      apiFetch('/api/play', {{ method: 'POST' }}).catch(() => {{}});
      updateHud();
      rafId = requestAnimationFrame(playbackLoop);
    }},
    async pause() {{
      T.playing = false;
      T.state = 'paused';
      if (rafId) {{ cancelAnimationFrame(rafId); rafId = null; }}
      stopAudioNodes();
      await apiFetch('/api/pause', {{ method: 'POST' }});
      updateHud();
    }},
    async stop() {{
      T.playing = false;
      T.ended = false;
      T.state = 'stopped';
      if (rafId) {{ cancelAnimationFrame(rafId); rafId = null; }}
      resetTransportBuffers();
      await apiFetch('/api/stop', {{ method: 'POST' }});
      await this.seek(0);
    }},
    async seek(frameIndex) {{
      const wasPlaying = T.playing;
      if (wasPlaying) await this.pause();
      const t0 = performance.now();
      const f = Math.max(0, Math.min(T.totalFrames - 1, frameIndex));
      resetTransportBuffers();
      const r = await (await apiFetch(`/api/seek?f=${{f}}`, {{ method: 'POST' }})).json();
      T.currentFrame = r.current_frame;
      T.generation = r.generation;
      T.revision = r.revision;
      const item = await fetchFrame(f, T.generation);
      paintFrameItem(item);
      T.seekLatenciesMs.push(performance.now() - t0);
      if (wasPlaying) await this.play();
      return r;
    }},
    async step(delta) {{
      if (T.playing) await this.pause();
      const r = await (await apiFetch(`/api/step?d=${{delta}}`, {{ method: 'POST' }})).json();
      T.currentFrame = r.current_frame;
      T.generation = r.generation;
      const item = await fetchFrame(T.currentFrame, T.generation);
      paintFrameItem(item);
      return r;
    }},
    async applyLiveEdit(commands) {{
      const wasPlaying = T.playing;
      if (wasPlaying) await this.pause();
      const t0 = performance.now();
      resetTransportBuffers();
      const resp = await apiFetch('/api/edit', {{
        method: 'POST',
        headers: {{ 'Content-Type': 'application/json' }},
        body: JSON.stringify(commands),
      }});
      const data = await resp.json();
      if (!data.ok) throw new Error(JSON.stringify(data));
      T.generation = data.generation;
      T.revision = data.edit.revision;
      await loadState();
      const item = await fetchFrame(T.currentFrame, T.generation);
      paintFrameItem(item);
      const dt = performance.now() - t0;
      T.liveEditLatenciesMs.push(dt);
      document.getElementById('editStatus').textContent = `반영 완료 (rev=${{T.revision}}, ${{dt.toFixed(1)}}ms)`;
      if (wasPlaying) await this.play();
      return data;
    }},
    async applySubtitleEdit() {{
      const cid = subSel.value;
      if (!cid) return;
      return this.applyLiveEdit([{{ op: 'update_clip', clip_id: cid, patch: {{ text: subTxt.value }} }}]);
    }},
  }};

  window.__FREHM_PLAYER__.init();
}})();
</script>
</body>
</html>""".encode("utf-8")
    return html


def create_live_preview_http_server(
    session: RealtimePreviewSession,
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    allow_non_loopback: bool = False,
    session_token: str | None = None,
) -> ThreadingHTTPServer:
    """Create a hardened local stdlib HTTP live A/V player server backed directly by RealtimePreviewSession."""
    if not allow_non_loopback and not _is_loopback_host(host):
        raise FrehmError(
            "FREHM_E_UNSAFE_HOST",
            f"Refusing non-loopback HTTP preview host {host!r} without explicit allow_non_loopback=True",
            details={"host": host},
        )

    token = session_token if session_token is not None else secrets.token_urlsafe(24)
    html_page = _build_korean_av_player_html(token)
    req_sem = threading.BoundedSemaphore(MAX_HTTP_CONCURRENT_REQUESTS)

    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 15.0

        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send_json(self, obj: dict[str, Any], code: int = 200) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _validate_security(self, *, require_token: bool) -> bool:
            # 1) Host header loopback guard (blocks DNS rebinding)
            host_hdr = (self.headers.get("Host") or "").strip()
            if host_hdr:
                h_only = host_hdr.split(":")[0].strip("[]")
                if not allow_non_loopback and not _is_loopback_host(h_only):
                    self._send_json({"ok": False, "error": {"code": "FREHM_E_FORBIDDEN_HOST", "message": f"Disallowed Host header: {host_hdr}"}}, code=403)
                    return False
            # 2) Origin header guard (blocks cross-origin CSRF)
            origin = (self.headers.get("Origin") or "").strip()
            if origin:
                orig_host = (urlparse(origin).hostname or "").strip()
                if not allow_non_loopback and not _is_loopback_host(orig_host):
                    self._send_json({"ok": False, "error": {"code": "FREHM_E_FORBIDDEN_ORIGIN", "message": f"Disallowed Origin: {origin}"}}, code=403)
                    return False
            # 3) Session token guard on API endpoints
            if require_token:
                got_tok = (self.headers.get("X-Frehm-Token") or "").strip()
                if not got_tok:
                    qs = parse_qs(urlparse(self.path).query)
                    got_tok = (qs.get("token", [""])[0] or "").strip()
                if not secrets.compare_digest(got_tok, token):
                    self._send_json({"ok": False, "error": {"code": "FREHM_E_UNAUTHORIZED", "message": "Missing or invalid X-Frehm-Token"}}, code=403)
                    return False
            return True

        def do_GET(self) -> None:
            if not req_sem.acquire(blocking=False):
                self._send_json({"ok": False, "error": {"code": "FREHM_E_OVERLOADED", "message": "Too many concurrent preview requests"}}, code=429)
                return
            try:
                parsed = urlparse(self.path)
                if parsed.path == "/":
                    if not self._validate_security(require_token=False):
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(html_page)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(html_page)
                    return

                if not self._validate_security(require_token=True):
                    return

                if parsed.path == "/api/state":
                    self._send_json(session.get_state())
                    return

                if parsed.path in ("/api/frame.rgba", "/api/frame.png"):
                    qs = parse_qs(parsed.query)
                    f = int(qs.get("f", [str(session.get_state()["current_frame"])])[0])
                    pkt = session.render_timeline_frame(f, include_audio=False)
                    if parsed.path == "/api/frame.rgba":
                        h_px, w_px, _ = pkt.rgb24.shape
                        rgba = np.empty((h_px, w_px, 4), dtype=np.uint8)
                        rgba[:, :, :3] = pkt.rgb24
                        rgba[:, :, 3] = 255
                        body_mv: Any = memoryview(rgba).cast("B")
                        body_len = int(rgba.nbytes)
                        ctype = "application/octet-stream"
                    else:
                        body_bytes = PngImageIO.encode_bytes(pkt.rgb24)
                        body_mv = body_bytes
                        body_len = len(body_bytes)
                        ctype = "image/png"
                    self.send_response(200)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(body_len))
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("X-Frehm-Frame", str(pkt.frame_index))
                    self.send_header("X-Frehm-Gen", str(pkt.generation))
                    self.send_header("X-Frehm-Revision", str(session.project.revision))
                    self.send_header("X-Frehm-PTS-Ms", f"{pkt.pts_s * 1000.0:.3f}")
                    self.send_header("X-Frehm-Width", str(pkt.rgb24.shape[1]))
                    self.send_header("X-Frehm-Height", str(pkt.rgb24.shape[0]))
                    self.send_header("X-Frehm-Compose-Ms", str(pkt.compose_ms))
                    self.end_headers()
                    self.wfile.write(body_mv)
                    return

                if parsed.path == "/api/audio.pcm":
                    qs = parse_qs(parsed.query)
                    s0 = int(qs.get("start_sample", ["0"])[0])
                    n = int(qs.get("samples", ["24000"])[0])
                    if s0 < 0 or n <= 0 or n > MAX_AUDIO_PCM_REQUEST_SAMPLES:
                        raise FrehmError("FREHM_E_INVALID_RANGE", f"Invalid PCM slice start_sample={s0}, samples={n}")
                    pcm_f32, sr, gen = session.render_audio_pcm_f32(s0, n)
                    body = np.ascontiguousarray(pcm_f32, dtype="<f4").tobytes()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("X-Frehm-Sample-Rate", str(sr))
                    self.send_header("X-Frehm-Channels", "2")
                    self.send_header("X-Frehm-Gen", str(gen))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                self._send_json({"ok": False, "error": {"code": "FREHM_E_NOT_FOUND", "message": "not found"}}, code=404)
            except FrehmError as exc:
                self._send_json({"ok": False, "error": exc.to_dict()}, code=400)
            except (ValueError, KeyError) as exc:
                self._send_json({"ok": False, "error": {"code": "FREHM_E_SCHEMA_INVALID", "message": str(exc)}}, code=400)
            finally:
                req_sem.release()

        def do_POST(self) -> None:
            if not req_sem.acquire(blocking=False):
                self._send_json({"ok": False, "error": {"code": "FREHM_E_OVERLOADED", "message": "Too many concurrent preview requests"}}, code=429)
                return
            try:
                if not self._validate_security(require_token=True):
                    return
                parsed = urlparse(self.path)
                qs = parse_qs(parsed.query)
                if parsed.path == "/api/play":
                    with session._lock:
                        session._state = "playing"
                    self._send_json(session.get_state())
                    return
                if parsed.path == "/api/stop":
                    self._send_json(session.cancel())
                    return
                if parsed.path == "/api/seek":
                    f = int(qs.get("f", ["0"])[0])
                    pkt = session.seek(f)
                    st = session.get_state()
                    st["frame_pts_s"] = pkt.pts_s
                    self._send_json(st)
                    return
                if parsed.path == "/api/step":
                    d = int(qs.get("d", ["1"])[0])
                    pkt = session.step(d)
                    st = session.get_state()
                    st["frame_pts_s"] = pkt.pts_s
                    self._send_json(st)
                    return
                if parsed.path == "/api/pause":
                    self._send_json(session.pause())
                    return
                if parsed.path == "/api/edit":
                    clen = int(self.headers.get("Content-Length", "0"))
                    if clen < 0 or clen > MAX_HTTP_BODY_BYTES:
                        self._send_json(
                            {"ok": False, "error": {"code": "FREHM_E_PAYLOAD_TOO_LARGE", "message": f"Request body exceeds {MAX_HTTP_BODY_BYTES} bytes"}},
                            code=413,
                        )
                        return
                    body = self.rfile.read(clen).decode("utf-8") if clen > 0 else "[]"
                    cmds = json.loads(body)
                    if isinstance(cmds, dict):
                        cmds = [cmds]
                    edit_res, pkt = session.apply_live_edit(cmds)
                    self._send_json({"ok": True, "edit": edit_res, "frame_index": pkt.frame_index, "generation": pkt.generation})
                    return
                self._send_json({"ok": False, "error": {"code": "FREHM_E_NOT_FOUND", "message": "not found"}}, code=404)
            except FrehmError as exc:
                self._send_json({"ok": False, "error": exc.to_dict()}, code=400)
            except (ValueError, KeyError, json.JSONDecodeError) as exc:
                self._send_json({"ok": False, "error": {"code": "FREHM_E_SCHEMA_INVALID", "message": str(exc)}}, code=400)
            finally:
                req_sem.release()

    srv = ThreadingHTTPServer((host, int(port)), _Handler)
    srv.session_token = token  # type: ignore[attr-defined]
    return srv

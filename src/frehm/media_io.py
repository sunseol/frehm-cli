"""Swappable Media I/O layer for Frehm: pure-Python PNG/WAV, FFmpeg-free InMemory I/O, and pure-I/O FFmpeg adapter.

Design invariant: FFmpeg/ffprobe is strictly limited to container demux/mux, codec decode/encode,
and pixel/sample format conversion. No video/audio editing filter graphs are ever constructed here.
"""

from __future__ import annotations

import json
import math
import os
import queue
import shutil
import struct
import subprocess
import sys
import threading
import uuid
import wave
import zlib
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Any, Callable, Iterator, Protocol, Sequence

import numpy as np

from frehm.errors import FrehmError
from frehm.timebase import parse_rational


def _enlarge_pipe(fileobj: Any, size_bytes: int = 1024 * 1024) -> None:
    """Best-effort Linux F_SETPIPE_SZ enlargement to reduce syscall/context-switch overhead."""
    if not sys.platform.startswith("linux") or fileobj is None:
        return
    try:
        import fcntl

        fcntl.fcntl(fileobj.fileno(), 1031, int(size_bytes))
    except Exception:
        pass

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type)
    crc = zlib.crc32(data, crc) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _paeth_predictor(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


_SYSTEM_SYMLINK_ROOTS = frozenset({"/tmp", "/var", "/etc"})


def check_safe_output_path(path: str | Path, *, allow_existing_dir: bool = False) -> Path:
    """Refuse writing through a symlinked target file or directly symlinked parent directory."""
    raw = Path(path)
    if raw.is_symlink():
        raise FrehmError("FREHM_E_OVERWRITE_PROTECTED", f"Refusing to write through symlink: {raw}", path=str(raw))
    if not allow_existing_dir and raw.exists() and raw.is_dir():
        raise FrehmError("FREHM_E_OVERWRITE_PROTECTED", f"Refusing to overwrite directory: {raw}", path=str(raw))
    parent = raw.parent
    if str(parent) not in ("", ".") and str(parent) not in _SYSTEM_SYMLINK_ROOTS and parent.is_symlink():
        raise FrehmError(
            "FREHM_E_OVERWRITE_PROTECTED",
            f"Refusing to write into symlinked parent directory: {parent}",
            path=str(raw),
        )
    return raw


class PngImageIO:
    """Pure-Python + NumPy 8-bit PNG reader/writer (zero Pillow or FFmpeg dependency)."""

    @staticmethod
    def encode_bytes(arr: np.ndarray) -> bytes:
        if arr.ndim != 3 or arr.shape[2] not in (3, 4):
            raise FrehmError("FREHM_E_SCHEMA_INVALID", f"PNG expects (H, W, 3|4) uint8 array, got {arr.shape}")
        img = np.ascontiguousarray(arr, dtype=np.uint8)
        h, w, c = img.shape
        color_type = 6 if c == 4 else 2
        ihdr = struct.pack(">IIBBBBB", w, h, 8, color_type, 0, 0, 0)
        # Prepend filter byte 0 (None) to each scanline in vectorized NumPy
        raw_rows = np.empty((h, 1 + w * c), dtype=np.uint8)
        raw_rows[:, 0] = 0
        raw_rows[:, 1:] = img.reshape(h, w * c)
        comp = zlib.compress(raw_rows.tobytes(), level=6)
        return (
            PNG_SIGNATURE
            + _png_chunk(b"IHDR", ihdr)
            + _png_chunk(b"IDAT", comp)
            + _png_chunk(b"IEND", b"")
        )

    @staticmethod
    def write_rgba(path: str | Path, rgba: np.ndarray) -> Path:
        dst = check_safe_output_path(path)
        dst.parent.mkdir(parents=True, exist_ok=True)
        data = PngImageIO.encode_bytes(rgba)
        tmp = dst.parent / f".{dst.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
        try:
            tmp.write_bytes(data)
            os.replace(tmp, dst)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
        return dst

    @staticmethod
    def write_rgb(path: str | Path, rgb: np.ndarray) -> Path:
        return PngImageIO.write_rgba(path, rgb)

    @staticmethod
    def decode_bytes(raw: bytes) -> np.ndarray:
        """Decode non-interlaced 8-bit PNG bytes into (H, W, 4) RGBA uint8 array."""
        if not raw.startswith(PNG_SIGNATURE):
            raise FrehmError("FREHM_E_DECODE_FAILED", "Invalid PNG signature")
        pos = len(PNG_SIGNATURE)
        width = height = bit_depth = color_type = interlace = 0
        idat_parts: list[bytes] = []
        palette: bytes | None = None
        trns: bytes | None = None

        while pos + 8 <= len(raw):
            length, ctype = struct.unpack(">I4s", raw[pos : pos + 8])
            pos += 8
            cdata = raw[pos : pos + length]
            pos += length + 4  # skip CRC
            if ctype == b"IHDR":
                width, height, bit_depth, color_type, _comp, _filt, interlace = struct.unpack(">IIBBBBB", cdata)
            elif ctype == b"PLTE":
                palette = cdata
            elif ctype == b"tRNS":
                trns = cdata
            elif ctype == b"IDAT":
                idat_parts.append(cdata)
            elif ctype == b"IEND":
                break

        if width <= 0 or height <= 0:
            raise FrehmError("FREHM_E_DECODE_FAILED", "PNG missing valid IHDR")
        if bit_depth != 8 or interlace != 0:
            raise FrehmError(
                "FREHM_E_DECODE_FAILED",
                f"Pure PNG decoder only supports 8-bit non-interlaced PNG (got depth={bit_depth}, interlace={interlace})",
            )

        bpp_map = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
        if color_type not in bpp_map:
            raise FrehmError("FREHM_E_DECODE_FAILED", f"Unsupported PNG color_type={color_type}")
        bpp = bpp_map[color_type]
        stride = width * bpp

        try:
            inflated = zlib.decompress(b"".join(idat_parts))
        except zlib.error as exc:
            raise FrehmError("FREHM_E_DECODE_FAILED", f"PNG zlib decompression failed: {exc}") from exc

        expected = height * (1 + stride)
        if len(inflated) < expected:
            raise FrehmError("FREHM_E_DECODE_FAILED", f"Truncated PNG image data ({len(inflated)} < {expected})")

        recon = np.zeros((height, stride), dtype=np.uint8)
        mv = memoryview(inflated)
        prev = np.zeros(stride, dtype=np.uint8)

        for y in range(height):
            off = y * (1 + stride)
            ftype = mv[off]
            row = np.frombuffer(mv[off + 1 : off + 1 + stride], dtype=np.uint8).copy()
            if ftype == 0:
                pass
            elif ftype == 1:  # Sub
                row_b = bytearray(row.tobytes())
                for i in range(bpp, stride):
                    row_b[i] = (row_b[i] + row_b[i - bpp]) & 0xFF
                row = np.frombuffer(row_b, dtype=np.uint8).copy()
            elif ftype == 2:  # Up
                row = ((row.astype(np.uint16) + prev.astype(np.uint16)) & 0xFF).astype(np.uint8)
            elif ftype == 3:  # Average
                row_b = bytearray(row.tobytes())
                prev_b = prev.tobytes()
                for i in range(stride):
                    left = row_b[i - bpp] if i >= bpp else 0
                    up = prev_b[i]
                    row_b[i] = (row_b[i] + ((left + up) >> 1)) & 0xFF
                row = np.frombuffer(row_b, dtype=np.uint8).copy()
            elif ftype == 4:  # Paeth
                row_b = bytearray(row.tobytes())
                prev_b = prev.tobytes()
                for i in range(stride):
                    a = row_b[i - bpp] if i >= bpp else 0
                    b = prev_b[i]
                    c = prev_b[i - bpp] if i >= bpp else 0
                    row_b[i] = (row_b[i] + _paeth_predictor(a, b, c)) & 0xFF
                row = np.frombuffer(row_b, dtype=np.uint8).copy()
            else:
                raise FrehmError("FREHM_E_DECODE_FAILED", f"Unknown PNG scanline filter type: {ftype}")
            recon[y] = row
            prev = row

        if color_type == 6:
            return recon.reshape(height, width, 4)
        if color_type == 2:
            rgb = recon.reshape(height, width, 3)
            rgba = np.empty((height, width, 4), dtype=np.uint8)
            rgba[:, :, :3] = rgb
            rgba[:, :, 3] = 255
            return rgba
        if color_type == 0:
            gray = recon.reshape(height, width)
            rgba = np.empty((height, width, 4), dtype=np.uint8)
            rgba[:, :, 0] = gray
            rgba[:, :, 1] = gray
            rgba[:, :, 2] = gray
            rgba[:, :, 3] = 255
            return rgba
        if color_type == 4:
            ga = recon.reshape(height, width, 2)
            rgba = np.empty((height, width, 4), dtype=np.uint8)
            rgba[:, :, 0] = ga[:, :, 0]
            rgba[:, :, 1] = ga[:, :, 0]
            rgba[:, :, 2] = ga[:, :, 0]
            rgba[:, :, 3] = ga[:, :, 1]
            return rgba
        # color_type == 3 (indexed palette)
        if palette is None:
            raise FrehmError("FREHM_E_DECODE_FAILED", "Indexed PNG missing PLTE chunk")
        n_entries = len(palette) // 3
        lut = np.full((max(256, n_entries), 4), 255, dtype=np.uint8)
        lut[:n_entries, :3] = np.frombuffer(palette[: n_entries * 3], dtype=np.uint8).reshape(n_entries, 3)
        if trns is not None:
            t_len = min(len(trns), lut.shape[0])
            lut[:t_len, 3] = np.frombuffer(trns[:t_len], dtype=np.uint8)
        return lut[recon.reshape(height, width)]

    @staticmethod
    def read_rgba(path: str | Path) -> np.ndarray:
        p = Path(path)
        if not p.is_file():
            raise FrehmError("FREHM_E_MEDIA_MISSING", f"Image file not found: {p}", path=str(p))
        return PngImageIO.decode_bytes(p.read_bytes())


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None:
        return default
    s = str(val).strip()
    if not s or s.upper() == "N/A":
        return default
    try:
        v = float(s)
        return v if math.isfinite(v) else default
    except (TypeError, ValueError):
        return default


class WavAudioIO:
    """Pure-Python + NumPy PCM WAV reader/writer (zero FFmpeg dependency)."""

    @staticmethod
    def probe_header(path: str | Path) -> dict[str, Any]:
        """Read WAV header metadata only (O(1) RAM, zero PCM sample decoding)."""
        p = Path(path)
        if not p.is_file():
            raise FrehmError("FREHM_E_MEDIA_MISSING", f"WAV file not found: {p}", path=str(p))
        try:
            with wave.open(str(p), "rb") as wf:
                nch = int(wf.getnchannels())
                sw = int(wf.getsampwidth())
                sr = int(wf.getframerate())
                nframes = int(wf.getnframes())
        except (wave.Error, EOFError, OSError) as exc:
            raise FrehmError("FREHM_E_DECODE_FAILED", f"Failed to read WAV header {p}: {exc}", path=str(p)) from exc
        if sr <= 0 or nch <= 0:
            raise FrehmError("FREHM_E_DECODE_FAILED", f"Invalid WAV header in {p}: sr={sr}, channels={nch}", path=str(p))
        codec_map = {1: "pcm_u8", 2: "pcm_s16le", 3: "pcm_s24le", 4: "pcm_s32le"}
        return {
            "channels": nch,
            "sample_width": sw,
            "sample_rate": sr,
            "nframes": nframes,
            "duration_s": float(nframes) / float(sr),
            "codec": codec_map.get(sw, f"pcm_{sw * 8}bit"),
        }

    @staticmethod
    def write_pcm_i16(path: str | Path, pcm_i16: np.ndarray, sample_rate: int = 48000, *, channels: int = 2) -> Path:
        dst = check_safe_output_path(path)
        dst.parent.mkdir(parents=True, exist_ok=True)
        arr = np.asarray(pcm_i16, dtype=np.int16)
        ch = 1 if int(channels) == 1 else 2
        if ch == 1:
            if arr.ndim == 2:
                arr = arr[:, 0]
            arr = np.ascontiguousarray(arr, dtype="<i2")
        else:
            if arr.ndim == 1:
                arr = np.stack([arr, arr], axis=1)
            elif arr.ndim == 2 and arr.shape[1] == 1:
                arr = np.repeat(arr, 2, axis=1)
            arr = np.ascontiguousarray(arr[:, :2], dtype="<i2")
        tmp = dst.parent / f".{dst.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
        try:
            with wave.open(str(tmp), "wb") as wf:
                wf.setnchannels(ch)
                wf.setsampwidth(2)
                wf.setframerate(int(sample_rate))
                wf.writeframes(arr.tobytes())
            os.replace(tmp, dst)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
        return dst

    @staticmethod
    def write_stereo_i16(path: str | Path, pcm_i16: np.ndarray, sample_rate: int = 48000) -> Path:
        return WavAudioIO.write_pcm_i16(path, pcm_i16, sample_rate=sample_rate, channels=2)

    @staticmethod
    def read_range_stereo_f64(
        path: str | Path,
        *,
        start_sec: float = 0.0,
        duration_sec: float | None = None,
        target_sample_rate: int | None = None,
    ) -> tuple[np.ndarray, int]:
        """Seek directly in WAV and read only [start_sec, start_sec + duration_sec) in O(duration_sec) RAM."""
        p = Path(path)
        if not p.is_file():
            raise FrehmError("FREHM_E_MEDIA_MISSING", f"WAV file not found: {p}", path=str(p))
        try:
            with wave.open(str(p), "rb") as wf:
                nch = wf.getnchannels()
                sw = wf.getsampwidth()
                sr = wf.getframerate()
                nframes = wf.getnframes()
                start_f = max(0, int(round(max(0.0, float(start_sec)) * sr)))
                out_sr = target_sample_rate or sr
                if start_f >= nframes:
                    return np.zeros((0, 2), dtype=np.float64), out_sr
                if duration_sec is None:
                    count_f = nframes - start_f
                else:
                    count_f = max(0, min(nframes - start_f, int(math.ceil(max(0.0, float(duration_sec)) * sr))))
                if count_f <= 0:
                    return np.zeros((0, 2), dtype=np.float64), out_sr

                # When resampling across block boundaries, read a small overlap pad on both sides so the
                # windowed-sinc FIR kernel has exact sample context with zero block-boundary clicks.
                need_resamp = target_sample_rate is not None and target_sample_rate != sr and count_f > 1
                ratio = (float(sr) / float(out_sr)) if need_resamp else 1.0
                pad_in = int(math.ceil(16.0 * max(1.0, ratio))) if need_resamp else 0
                read_start = max(0, start_f - pad_in)
                read_end = min(nframes, start_f + count_f + pad_in)
                lead_in = start_f - read_start
                wf.setpos(read_start)
                raw = wf.readframes(read_end - read_start)
        except wave.Error as exc:
            raise FrehmError("FREHM_E_DECODE_FAILED", f"Failed to read WAV {p}: {exc}", path=str(p)) from exc

        if not raw:
            return np.zeros((0, 2), dtype=np.float64), (target_sample_rate or sr)

        if sw == 2:
            data = np.frombuffer(raw, dtype="<i2").astype(np.float64) / 32768.0
        elif sw == 1:
            data = (np.frombuffer(raw, dtype=np.uint8).astype(np.float64) - 128.0) / 128.0
        elif sw == 4:
            data = np.frombuffer(raw, dtype="<i4").astype(np.float64) / 2147483648.0
        elif sw == 3:
            b = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 3)
            vals = b[:, 0].astype(np.int32) | (b[:, 1].astype(np.int32) << 8) | (b[:, 2].astype(np.int32) << 16)
            vals = np.where(vals >= 0x800000, vals - 0x1000000, vals)
            data = vals.astype(np.float64) / 8388608.0
        else:
            raise FrehmError("FREHM_E_DECODE_FAILED", f"Unsupported WAV sample width: {sw}")

        data = data.reshape(-1, nch)
        stereo = np.repeat(data, 2, axis=1) if nch == 1 else data[:, :2]
        if target_sample_rate is not None and target_sample_rate != sr and stereo.shape[0] > 1:
            from frehm.core.audio import resample_windowed_sinc

            exact_start_in = max(0.0, float(start_sec)) * float(sr) - float(read_start)
            out_len = max(1, int(round(count_f * (target_sample_rate / float(sr)))))
            stereo = resample_windowed_sinc(
                stereo,
                float(sr) / float(target_sample_rate),
                target_len=out_len,
                src_offset=exact_start_in,
            )
            sr = target_sample_rate
        return stereo, sr

    @staticmethod
    def read_stereo_f64(path: str | Path, target_sample_rate: int | None = None) -> tuple[np.ndarray, int]:
        return WavAudioIO.read_range_stereo_f64(path, start_sec=0.0, duration_sec=None, target_sample_rate=target_sample_rate)


@dataclass
class MediaProbe:
    path: str
    kind: str  # video | image | audio
    width: int = 0
    height: int = 0
    fps_num: int = 30
    fps_den: int = 1
    frame_count: int = 0
    duration_s: float = 0.0
    has_video: bool = False
    has_audio: bool = False
    audio_sample_rate: int = 0
    audio_channels: int = 0
    is_vfr: bool = False
    vfr_pts_ticks: list[int] = field(default_factory=list)
    vfr_frame_durations: list[int] = field(default_factory=list)
    vfr_end_pts_ticks: int | None = None
    vfr_time_base_num: int = 1
    vfr_time_base_den: int = 1000
    format_start_time_s: float = 0.0
    video_start_time_s: float = 0.0
    audio_start_time_s: float = 0.0
    video_codec: str = ""
    audio_codec: str = ""
    pix_fmt: str = ""
    color_primaries: str = ""
    color_transfer: str = ""
    color_space: str = ""
    color_range: str = ""
    size_bytes: int = 0

    @property
    def fps(self) -> Fraction:
        return Fraction(max(1, self.fps_num), max(1, self.fps_den))

    @property
    def vfr_time_base(self) -> Fraction:
        return Fraction(max(1, self.vfr_time_base_num), max(1, self.vfr_time_base_den))

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "kind": self.kind,
            "width": self.width,
            "height": self.height,
            "fps_num": self.fps_num,
            "fps_den": self.fps_den,
            "frame_count": self.frame_count,
            "duration_s": self.duration_s,
            "has_video": self.has_video,
            "has_audio": self.has_audio,
            "audio_sample_rate": self.audio_sample_rate,
            "audio_channels": self.audio_channels,
            "is_vfr": self.is_vfr,
            "vfr_pts_count": len(self.vfr_pts_ticks),
            "video_codec": self.video_codec,
            "audio_codec": self.audio_codec,
            "pix_fmt": self.pix_fmt,
            "color_primaries": self.color_primaries,
            "color_transfer": self.color_transfer,
            "color_space": self.color_space,
            "size_bytes": self.size_bytes,
        }


class VideoFrameReader(Protocol):
    def get_frame(self, frame_index: int) -> np.ndarray: ...
    def close(self) -> None: ...


class RawCaptureSink:
    """In-memory sink for FFmpeg-free render_raw() testing and frame/PCM inspection."""

    def __init__(self) -> None:
        self.frames: list[np.ndarray] = []
        self.audio_pcm: np.ndarray | None = None
        self.sample_rate: int = 48000

    def write_frame(self, frame_index: int, rgb24: np.ndarray) -> None:
        self.frames.append(rgb24.copy())

    def write_audio(self, pcm_i16: np.ndarray, sample_rate: int) -> None:
        self.audio_pcm = pcm_i16.copy()
        self.sample_rate = int(sample_rate)


class InMemoryFrameSource:
    """FFmpeg-free in-memory video frame sequence (supports CFR and synthetic VFR PTS tables)."""

    def __init__(
        self,
        frames: Sequence[np.ndarray],
        *,
        fps: Fraction = Fraction(30, 1),
        vfr_pts_ticks: Sequence[int] | None = None,
        vfr_time_base: Fraction = Fraction(1, 1000),
        audio_pcm: np.ndarray | None = None,
        audio_sample_rate: int = 48000,
        video_start_time_s: float = 0.0,
        audio_start_time_s: float = 0.0,
    ) -> None:
        if not frames:
            raise FrehmError("FREHM_E_INVALID_RANGE", "InMemoryFrameSource requires at least 1 frame")
        self.frames = [np.ascontiguousarray(f, dtype=np.uint8) for f in frames]
        self.fps = fps
        self.vfr_pts_ticks = list(vfr_pts_ticks) if vfr_pts_ticks is not None else []
        self.vfr_time_base = vfr_time_base
        self.audio_pcm = audio_pcm
        self.audio_sample_rate = audio_sample_rate
        self.video_start_time_s = float(video_start_time_s)
        self.audio_start_time_s = float(audio_start_time_s)

    def get_frame(self, frame_index: int) -> np.ndarray:
        idx = max(0, min(len(self.frames) - 1, int(frame_index)))
        return self.frames[idx]

    def close(self) -> None:
        pass


class InMemoryAudioSource:
    """FFmpeg-free in-memory float64 stereo PCM audio source."""

    def __init__(self, pcm: np.ndarray, *, sample_rate: int = 48000) -> None:
        self.pcm = np.asarray(pcm, dtype=np.float64)
        self.sample_rate = int(sample_rate)


class InMemoryMediaIO:
    """100% FFmpeg-free swappable MediaIO backend for pure-core unit & integration tests."""

    def __init__(
        self,
        *,
        videos: dict[str, InMemoryFrameSource] | None = None,
        images: dict[str, np.ndarray] | None = None,
        audios: dict[str, InMemoryAudioSource] | None = None,
    ) -> None:
        self.videos = dict(videos or {})
        self.images = dict(images or {})
        self.audios = dict(audios or {})

    def probe_media(self, path: str | Path) -> MediaProbe:
        key = str(path)
        if key in self.videos:
            vs = self.videos[key]
            h, w = vs.frames[0].shape[:2]
            return MediaProbe(
                path=key,
                kind="video",
                width=w,
                height=h,
                fps_num=vs.fps.numerator,
                fps_den=vs.fps.denominator,
                frame_count=len(vs.frames),
                duration_s=float(Fraction(len(vs.frames), 1) / vs.fps),
                has_video=True,
                has_audio=vs.audio_pcm is not None,
                audio_sample_rate=vs.audio_sample_rate if vs.audio_pcm is not None else 0,
                audio_channels=2 if vs.audio_pcm is not None else 0,
                is_vfr=bool(vs.vfr_pts_ticks),
                vfr_pts_ticks=list(vs.vfr_pts_ticks),
                vfr_time_base_num=vs.vfr_time_base.numerator,
                vfr_time_base_den=vs.vfr_time_base.denominator,
                video_start_time_s=vs.video_start_time_s,
                audio_start_time_s=vs.audio_start_time_s,
            )
        if key in self.images:
            img = self.images[key]
            return MediaProbe(
                path=key,
                kind="image",
                width=int(img.shape[1]),
                height=int(img.shape[0]),
                has_video=True,
                frame_count=1,
            )
        if key in self.audios:
            au = self.audios[key]
            return MediaProbe(
                path=key,
                kind="audio",
                has_audio=True,
                audio_sample_rate=au.sample_rate,
                audio_channels=2,
                duration_s=float(au.pcm.shape[0]) / float(au.sample_rate),
            )
        # Allow local PNG/WAV fallback without FFmpeg
        p = Path(key)
        if p.suffix.lower() == ".png" and p.is_file():
            img = PngImageIO.read_rgba(p)
            return MediaProbe(path=key, kind="image", width=img.shape[1], height=img.shape[0], has_video=True, frame_count=1, size_bytes=p.stat().st_size)
        if p.suffix.lower() == ".wav" and p.is_file():
            hdr = WavAudioIO.probe_header(p)
            return MediaProbe(
                path=key,
                kind="audio",
                has_audio=True,
                audio_sample_rate=hdr["sample_rate"],
                audio_channels=hdr["channels"],
                audio_codec=hdr["codec"],
                duration_s=hdr["duration_s"],
                size_bytes=p.stat().st_size,
            )
        raise FrehmError("FREHM_E_MEDIA_MISSING", f"InMemoryMediaIO asset not found: {key}", path=key)

    def open_video_reader(self, path: str | Path, probe: MediaProbe | None = None) -> VideoFrameReader:
        key = str(path)
        if key not in self.videos:
            raise FrehmError("FREHM_E_MEDIA_MISSING", f"InMemory video not found: {key}", path=key)
        return self.videos[key]

    def read_image_rgba(self, path: str | Path) -> np.ndarray:
        key = str(path)
        if key in self.images:
            img = self.images[key]
            if img.shape[2] == 4:
                return img
            rgba = np.empty((img.shape[0], img.shape[1], 4), dtype=np.uint8)
            rgba[:, :, :3] = img
            rgba[:, :, 3] = 255
            return rgba
        return PngImageIO.read_rgba(Path(key))

    def read_audio_pcm_range(
        self,
        path: str | Path,
        *,
        start_sec: float = 0.0,
        duration_sec: float | None = None,
        sample_rate: int = 48000,
        probe: MediaProbe | None = None,
    ) -> np.ndarray:
        key = str(path)
        if key not in self.audios and key not in self.videos:
            p = Path(key)
            if p.suffix.lower() == ".wav" and p.is_file():
                pcm, _ = WavAudioIO.read_range_stereo_f64(
                    p, start_sec=start_sec, duration_sec=duration_sec, target_sample_rate=sample_rate
                )
                return pcm
        pcm = self.read_audio_pcm(path, sample_rate=sample_rate)
        if pcm.shape[0] == 0:
            return pcm
        s0 = max(0, int(round(max(0.0, float(start_sec)) * sample_rate)))
        if duration_sec is None:
            return pcm[s0:]
        s1 = min(pcm.shape[0], s0 + max(0, int(math.ceil(max(0.0, float(duration_sec)) * sample_rate))))
        return pcm[s0:s1]

    def read_audio_pcm(self, path: str | Path, *, sample_rate: int = 48000) -> np.ndarray:
        key = str(path)
        if key in self.audios:
            au = self.audios[key]
            pcm = au.pcm
            if pcm.ndim == 1:
                pcm = np.stack([pcm, pcm], axis=1)
            return pcm
        if key in self.videos:
            vs = self.videos[key]
            if vs.audio_pcm is None:
                return np.zeros((0, 2), dtype=np.float64)
            return vs.audio_pcm
        p = Path(key)
        if p.suffix.lower() == ".wav" and p.is_file():
            pcm, _ = WavAudioIO.read_stereo_f64(p, target_sample_rate=sample_rate)
            return pcm
        raise FrehmError("FREHM_E_MEDIA_MISSING", f"InMemory audio not found: {key}", path=key)


_INTRA_ONLY_CODECS = frozenset({"ffv1", "mjpeg", "png", "rawvideo", "prores", "huffyuv", "utvideo", "dnxhd"})


class SequentialFFmpegVideoReader:
    """O(1)-memory streaming raw RGB24 decoder using FFmpeg pure decode only (zero editing filters).

    Supports bounded async prefetch and keyframe-based accurate input-side `-ss` seek for both
    intra-only and inter-frame codecs (H.264/HEVC/VP9/AV1/FFV1/etc., incl. B-frames, 29.97fps,
    non-zero stream start offsets, and indexed VFR), with automatic safe sequential fallback
    whenever fast-seek preconditions are uncertain or hit an unexpected EOF.
    """

    _FAST_SEEK_CODECS = frozenset(
        {
            "ffv1",
            "utvideo",
            "huffyuv",
            "mjpeg",
            "png",
            "rawvideo",
            "prores",
            "dnxhd",
            "h264",
            "hevc",
            "h265",
            "mpeg4",
            "vp8",
            "vp9",
            "av1",
            "mpeg2video",
        }
    )

    def __init__(
        self,
        path: Path,
        width: int,
        height: int,
        *,
        ffmpeg_bin: str = "ffmpeg",
        fps: Fraction | None = None,
        video_codec: str = "",
        is_vfr: bool = False,
        video_start_time_s: float = 0.0,
        format_start_time_s: float = 0.0,
        vfr_pts_ticks: Sequence[int] | None = None,
        vfr_time_base: Fraction | None = None,
        frame_count: int = 0,
        raw_yuv420p: bool = False,
        color_space: str = "",
        color_range: str = "",
    ) -> None:
        self.path = path
        self.width = int(width)
        self.height = int(height)
        self.raw_yuv420p = bool(raw_yuv420p) and (self.width % 2 == 0) and (self.height % 2 == 0)
        self.color_space = str(color_space or "")
        self.color_range = str(color_range or "")
        self.frame_bytes = (self.width * self.height * 3 // 2) if self.raw_yuv420p else (self.width * self.height * 3)
        self.ffmpeg_bin = ffmpeg_bin
        self.fps = fps
        self.video_codec = str(video_codec or "").lower()
        self.is_vfr = bool(is_vfr)
        self.video_start_time_s = float(video_start_time_s)
        self.format_start_time_s = float(format_start_time_s)
        self.vfr_pts_ticks = tuple(int(t) for t in vfr_pts_ticks) if vfr_pts_ticks else None
        self.vfr_time_base = vfr_time_base
        self.frame_count = int(frame_count)
        self._proc: subprocess.Popen[bytes] | None = None
        self._current_index: int = -1
        self._current_frame: np.ndarray | None = None
        self._current_yuv: np.ndarray | None = None
        self._current_buf: bytearray | None = None
        self._eof: bool = False
        self._started_with_fast_seek: bool = False
        self._stop_ev: threading.Event | None = None
        self._reader_thread: threading.Thread | None = None
        self._ready_q: queue.Queue[tuple[int, bytearray | None, str | None]] | None = None
        self._free_q: queue.Queue[bytearray | None] | None = None
        self.fast_seeks: int = 0
        self.sequential_fallbacks: int = 0

    def _compute_fast_seek_sec(self, target: int) -> float | None:
        """Return exact input-side `-ss` timestamp in seconds, or None to fall back to sequential decode."""
        if target < 12:
            return None
        if self.video_codec not in self._FAST_SEEK_CODECS:
            return None
        if not math.isfinite(self.video_start_time_s) or not math.isfinite(self.format_start_time_s):
            return None
        if self.is_vfr:
            if (
                self.vfr_pts_ticks is None
                or self.vfr_time_base is None
                or target <= 0
                or target >= len(self.vfr_pts_ticks)
            ):
                return None
            prev_t = self.vfr_pts_ticks[target - 1]
            cur_t = self.vfr_pts_ticks[target]
            if cur_t <= prev_t:
                return None
            dt_sec = float(Fraction(cur_t - prev_t, 1) * self.vfr_time_base)
            if dt_sec < 0.002:
                return None
            mid_sec = float(Fraction(prev_t + cur_t, 2) * self.vfr_time_base) - self.format_start_time_s
            return mid_sec if mid_sec > 0.0 else None

        if self.fps is None or float(self.fps) <= 0.0:
            return None
        rel_start = self.video_start_time_s - self.format_start_time_s
        if rel_start < -0.1:
            return None
        if self.video_codec in _INTRA_ONLY_CODECS and abs(rel_start) < 1e-6:
            t_seek = float(Fraction(target, 1) / self.fps)
        else:
            # Subtract 0.4 frame period so FFmpeg accurate input seek lands squarely on `target`
            # despite container timescale rounding, 29.97fps rational ticks, or B-frame reordering.
            t_seek = rel_start + (float(Fraction(target, 1) / self.fps) - 0.4 / float(self.fps))
        return t_seek if t_seek > 0.0 else None

    def _can_fast_seek(self, target: int) -> bool:
        return self._compute_fast_seek_sec(target) is not None

    def _start(self, *, seek_frame: int = 0) -> None:
        self.close()
        cmd = [
            self.ffmpeg_bin,
            "-nostdin",
            "-v",
            "error",
        ]
        seek_sec = self._compute_fast_seek_sec(seek_frame) if seek_frame > 0 else None
        if seek_sec is not None:
            cmd.extend(["-ss", f"{seek_sec:.9f}"])
            start_idx = seek_frame - 1
            self._started_with_fast_seek = True
            self.fast_seeks += 1
        else:
            start_idx = -1
            self._started_with_fast_seek = False
        # Bound multi-frame decoder thread pool & buffer slots on 4K+ inputs to keep RSS under 1150 MiB
        is_4k_plus = self.width * self.height >= 3_600_000
        if is_4k_plus:
            cmd.extend(["-threads", "2"])
        out_pix_fmt = "yuv420p" if self.raw_yuv420p else "rgb24"
        cmd.extend([
            "-i",
            str(self.path),
            "-map",
            "0:v:0",
            "-fps_mode",
            "passthrough",
            "-f",
            "rawvideo",
            "-pix_fmt",
            out_pix_fmt,
            "-",
        ])
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        _enlarge_pipe(proc.stdout)
        self._proc = proc
        self._current_index = start_idx
        self._current_frame = None
        self._current_yuv = None
        self._current_buf = None
        self._eof = False

        # Bounded async prefetch overlaps FFmpeg pipe decode with CPU/Metal composition & encode
        # (2 buffers on 4K+ keeps extra RAM <= 50 MiB while still overlapping decode with compose/encode)
        stop_ev = threading.Event()
        n_bufs = 2 if is_4k_plus else 3
        ready_q: queue.Queue[tuple[int, bytearray | None, str | None]] = queue.Queue(maxsize=max(1, n_bufs - 1))
        free_q: queue.Queue[bytearray | None] = queue.Queue(maxsize=n_bufs + 1)
        for _ in range(n_bufs):
            free_q.put(bytearray(self.frame_bytes))
        self._stop_ev = stop_ev
        self._ready_q = ready_q
        self._free_q = free_q

        frame_bytes = self.frame_bytes

        def _prefetch_worker() -> None:
            stdout = proc.stdout
            if stdout is None:
                ready_q.put((-1, None, "Decoder stdout missing"))
                return
            next_idx = start_idx
            while not stop_ev.is_set():
                buf = free_q.get()
                if buf is None or stop_ev.is_set():
                    break
                mv = memoryview(buf)
                got = 0
                try:
                    while got < frame_bytes:
                        n = stdout.readinto(mv[got:frame_bytes])
                        if not n:
                            break
                        got += n
                except (OSError, ValueError):
                    break
                if got < frame_bytes:
                    err_txt = ""
                    if proc.stderr is not None and not stop_ev.is_set():
                        try:
                            err_txt = proc.stderr.read().decode("utf-8", errors="replace").strip()
                        except (OSError, ValueError):
                            pass
                    try:
                        ready_q.put((-1, None, err_txt), timeout=1.0)
                    except queue.Full:
                        pass
                    break
                next_idx += 1
                while not stop_ev.is_set():
                    try:
                        ready_q.put((next_idx, buf, None), timeout=0.2)
                        break
                    except queue.Full:
                        continue

        th = threading.Thread(target=_prefetch_worker, daemon=True)
        self._reader_thread = th
        th.start()

    def _advance_to(self, target: int) -> None:
        if (
            self._proc is None
            or target < self._current_index
            or (target - self._current_index >= 24 and self._can_fast_seek(target))
        ):
            self._start(seek_frame=target if self._can_fast_seek(target) else 0)

        if target == self._current_index and self._current_buf is not None:
            return

        while self._current_index < target:
            assert self._ready_q is not None and self._free_q is not None
            if self._eof:
                if self._current_buf is not None:
                    return
                raise FrehmError(
                    "FREHM_E_DECODE_FAILED",
                    f"Video decode EOF before frame {target} on {self.path}",
                    path=str(self.path),
                )
            idx, buf, err_txt = self._ready_q.get()
            if buf is None:
                if self._started_with_fast_seek and self._current_buf is None:
                    # Safety-first fallback: if fast keyframe seek hit unexpected EOF, re-decode sequentially from 0
                    self.sequential_fallbacks += 1
                    self._start(seek_frame=0)
                    continue
                self._eof = True
                if self._current_buf is not None:
                    return
                raise FrehmError(
                    "FREHM_E_DECODE_FAILED",
                    f"Video decode EOF before frame {target} on {self.path}: {err_txt or ''}",
                    path=str(self.path),
                )
            if self._current_buf is not None:
                try:
                    self._free_q.put_nowait(self._current_buf)
                except queue.Full:
                    pass
            self._current_buf = buf
            self._current_index = idx
            self._current_frame = None
            self._current_yuv = None

    def get_yuv420_frame(self, frame_index: int) -> np.ndarray:
        if not self.raw_yuv420p:
            raise FrehmError("FREHM_E_INTERNAL", "get_yuv420_frame called on non-yuv420p reader")
        target = max(0, int(frame_index))
        self._advance_to(target)
        assert self._current_buf is not None
        if self._current_yuv is None:
            self._current_yuv = np.frombuffer(self._current_buf, dtype=np.uint8)
        return self._current_yuv

    def get_frame(self, frame_index: int) -> np.ndarray:
        target = max(0, int(frame_index))
        self._advance_to(target)
        assert self._current_buf is not None
        if self._current_frame is None:
            if not self.raw_yuv420p:
                self._current_frame = np.frombuffer(self._current_buf, dtype=np.uint8).reshape(self.height, self.width, 3)
            else:
                from frehm.native import native_yuv420p_to_rgb24

                yuv = np.frombuffer(self._current_buf, dtype=np.uint8)
                rgb = native_yuv420p_to_rgb24(
                    yuv,
                    width=self.width,
                    height=self.height,
                    color_space=self.color_space,
                    color_range=self.color_range,
                )
                if rgb is not None:
                    self._current_frame = rgb
                else:
                    # Pure NumPy BT.709/BT.601 fallback when native C11 is disabled
                    w, h = self.width, self.height
                    y_sz = w * h
                    uv_sz = (w // 2) * (h // 2)
                    y_p = yuv[:y_sz].reshape(h, w).astype(np.float32)
                    u_p = np.repeat(np.repeat(yuv[y_sz : y_sz + uv_sz].reshape(h // 2, w // 2), 2, axis=0), 2, axis=1).astype(np.float32) - 128.0
                    v_p = np.repeat(np.repeat(yuv[y_sz + uv_sz : y_sz + 2 * uv_sz].reshape(h // 2, w // 2), 2, axis=0), 2, axis=1).astype(np.float32) - 128.0
                    is_709 = self.color_space.strip().lower() == "bt709"
                    is_full = self.color_range.strip().lower() in ("pc", "jpeg", "full")
                    if is_full:
                        yy = y_p
                        rv, gu, gv, bu = (1.5748, -0.187324, -0.468124, 1.8556) if is_709 else (1.402, -0.344136, -0.714136, 1.772)
                    else:
                        yy = (y_p - 16.0) * 1.16438356
                        rv, gu, gv, bu = (1.792741, -0.213249, -0.532909, 2.112402) if is_709 else (1.596027, -0.391762, -0.812968, 2.017232)
                    r = np.clip(yy + rv * v_p, 0.0, 255.0)
                    g = np.clip(yy + gu * u_p + gv * v_p, 0.0, 255.0)
                    b = np.clip(yy + bu * u_p, 0.0, 255.0)
                    self._current_frame = np.ascontiguousarray(np.rint(np.stack([r, g, b], axis=-1)).astype(np.uint8))
        return self._current_frame

    def close(self) -> None:
        stop_ev = self._stop_ev
        self._stop_ev = None
        if stop_ev is not None:
            stop_ev.set()
        free_q = self._free_q
        self._free_q = None
        if free_q is not None:
            try:
                free_q.put_nowait(None)
            except queue.Full:
                pass
        ready_q = self._ready_q
        self._ready_q = None
        if ready_q is not None:
            while not ready_q.empty():
                try:
                    ready_q.get_nowait()
                except queue.Empty:
                    break
        proc = self._proc
        self._proc = None
        if proc is not None:
            if proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass
            try:
                if proc.stdout is not None:
                    proc.stdout.close()
            except OSError:
                pass
            try:
                if proc.stderr is not None:
                    proc.stderr.close()
            except OSError:
                pass
            if proc.poll() is None:
                try:
                    proc.wait(timeout=3.0)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait(timeout=3.0)
                    except Exception:
                        pass
        th = self._reader_thread
        self._reader_thread = None
        if th is not None and th.is_alive():
            th.join(timeout=2.0)
        self._current_buf = None
        self._current_frame = None


def _compute_mp4_timescale(fps: Fraction) -> int:
    if fps.denominator == 1:
        num = fps.numerator
        # Exact integer tick duration with timescale >= 12000 (e.g. 30*512=15360, 24*512=12288, 60*256=15360)
        mult = max(1, int(math.ceil(12000 / float(num))))
        # Prefer power-of-2 multiplier if convenient
        p2 = 1
        while num * p2 < 12000:
            p2 *= 2
        return num * p2 if num * p2 <= 90000 else num * mult
    # Fractional NTSC e.g. 30000/1001 -> timescale 30000 gives exact 1001 ticks/frame
    return max(1000, fps.numerator)


_PROBE_CACHE: dict[tuple[str, int, int, bool], MediaProbe] = {}
_PROBE_CACHE_LOCK = threading.Lock()


class FFmpegMediaIO:
    """Swappable Media I/O backend using ffprobe/ffmpeg strictly for pure demux/decode/encode/mux."""

    def __init__(self, *, ffmpeg_bin: str = "ffmpeg", ffprobe_bin: str = "ffprobe") -> None:
        self.ffmpeg_bin = ffmpeg_bin
        self.ffprobe_bin = ffprobe_bin

    def _require_tool(self, name: str) -> None:
        if shutil.which(name) is None:
            raise FrehmError("FREHM_E_IO_TOOL_MISSING", f"Required media I/O tool not found on PATH: {name}")

    def probe_media(self, path: str | Path, *, collect_vfr_pts: bool = False) -> MediaProbe:
        p = Path(path).resolve()
        if not p.is_file():
            raise FrehmError("FREHM_E_MEDIA_MISSING", f"Media file not found: {p}", path=str(p))
        st = p.stat()
        size_bytes = st.st_size
        mtime_ns = st.st_mtime_ns
        ck = (str(p), int(size_bytes), int(mtime_ns), bool(collect_vfr_pts))
        with _PROBE_CACHE_LOCK:
            cached = _PROBE_CACHE.get(ck)
            if cached is not None:
                return cached
        suf = p.suffix.lower()

        if suf == ".png":
            img = PngImageIO.read_rgba(p)
            return MediaProbe(
                path=str(p),
                kind="image",
                width=int(img.shape[1]),
                height=int(img.shape[0]),
                frame_count=1,
                has_video=True,
                pix_fmt="rgba",
                video_codec="png",
                size_bytes=size_bytes,
            )

        if suf == ".wav":
            hdr = WavAudioIO.probe_header(p)
            return MediaProbe(
                path=str(p),
                kind="audio",
                has_audio=True,
                audio_sample_rate=hdr["sample_rate"],
                audio_channels=hdr["channels"],
                audio_codec=hdr["codec"],
                duration_s=hdr["duration_s"],
                size_bytes=size_bytes,
            )

        self._require_tool(self.ffprobe_bin)
        cmd = [
            self.ffprobe_bin,
            "-v",
            "error",
            "-show_streams",
            "-show_format",
            "-of",
            "json",
            str(p),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if res.returncode != 0:
            raise FrehmError(
                "FREHM_E_DECODE_FAILED",
                f"ffprobe failed on {p}: {res.stderr.strip()}",
                path=str(p),
            )
        info = json.loads(res.stdout)
        streams = info.get("streams", [])
        fmt = info.get("format", {})
        vstream = next((s for s in streams if s.get("codec_type") == "video"), None)
        astream = next((s for s in streams if s.get("codec_type") == "audio"), None)

        dur_s = _safe_float(fmt.get("duration"), 0.0)
        fmt_start_s = _safe_float(fmt.get("start_time"), 0.0)
        if vstream is None and astream is None:
            raise FrehmError("FREHM_E_DECODE_FAILED", f"No video or audio streams found in {p}", path=str(p))

        if vstream is None:
            assert astream is not None
            sr = int(astream.get("sample_rate") or 48000)
            ch = int(astream.get("channels") or 2)
            a_dur = _safe_float(astream.get("duration"), dur_s)
            a_start_s = _safe_float(astream.get("start_time"), 0.0)
            return MediaProbe(
                path=str(p),
                kind="audio",
                has_audio=True,
                audio_sample_rate=sr,
                audio_channels=ch,
                audio_codec=str(astream.get("codec_name") or ""),
                duration_s=a_dur,
                format_start_time_s=fmt_start_s,
                audio_start_time_s=a_start_s,
                size_bytes=size_bytes,
            )

        w = int(vstream["width"])
        h = int(vstream["height"])
        r_rate_s = str(vstream.get("r_frame_rate") or "30/1")
        avg_rate_raw = str(vstream.get("avg_frame_rate") or "").strip()
        avg_rate_missing = avg_rate_raw in ("", "0/0", "0")
        avg_rate_s = r_rate_s if avg_rate_missing else avg_rate_raw
        r_fps = parse_rational(r_rate_s) if r_rate_s not in ("0/0", "0") else Fraction(30, 1)
        avg_fps = parse_rational(avg_rate_s) if avg_rate_s not in ("0/0", "0") else r_fps
        fps = avg_fps if avg_fps > 0 else r_fps

        v_dur = _safe_float(vstream.get("duration"), dur_s)
        nb_frames_raw = vstream.get("nb_frames")
        frame_count = int(nb_frames_raw) if nb_frames_raw and str(nb_frames_raw).isdigit() else 0
        if frame_count == 0:
            tags = vstream.get("tags") or {}
            for tk in ("NUMBER_OF_FRAMES", "NUMBER_OF_FRAMES-eng"):
                tv = tags.get(tk)
                if tv and str(tv).isdigit() and int(tv) > 0:
                    frame_count = int(tv)
                    break

        # Detect VFR: r_frame_rate and avg_frame_rate diverge noticeably, or duration/frame_count
        # contradicts declared fps, or container omitted avg_frame_rate ("0/0", common in FFmpeg 7.x VFR MKV).
        is_vfr = False
        if not avg_rate_missing and r_fps > 0 and avg_fps > 0:
            rel_diff = abs(float(r_fps) - float(avg_fps)) / max(1e-6, float(avg_fps))
            if rel_diff > 0.02:
                is_vfr = True
        duration_fps_mismatch = (
            frame_count > 0
            and v_dur > 0.0
            and float(fps) > 0.0
            and abs((frame_count / v_dur) - float(fps)) / max(1e-6, float(fps)) > 0.02
        )

        tb_str = str(vstream.get("time_base") or "1/1000")
        tb = parse_rational(tb_str) if "/" in tb_str else Fraction(1, 1000)
        v_start_s = _safe_float(vstream.get("start_time"), 0.0)
        a_start_s = _safe_float(astream.get("start_time"), 0.0) if astream else 0.0
        has_b_frames = int(vstream.get("has_b_frames") or 0)
        vfr_pts: list[int] = []
        vfr_durs: list[int] = []
        vfr_end_ticks: int | None = None
        # Note: containers without nb_frames (such as Matroska) can report equal r_frame_rate
        # and avg_frame_rate (e.g. 100/1 in FFmpeg 7.x) even on VFR streams, so frame_count == 0
        # must always perform the demux-only packet PTS scan (zero pixel decoding).
        if is_vfr or avg_rate_missing or duration_fps_mismatch or collect_vfr_pts or frame_count == 0:
            # Fast demux-only packet header inspection (ZERO pixel decoding!) when no B-frame reordering is present
            use_packet_mode = has_b_frames == 0
            if use_packet_mode:
                pts_cmd = [
                    self.ffprobe_bin,
                    "-v",
                    "error",
                    "-select_streams",
                    "v:0",
                    "-show_entries",
                    "packet=pts,duration",
                    "-of",
                    "json",
                    str(p),
                ]
            else:
                pts_cmd = [
                    self.ffprobe_bin,
                    "-v",
                    "error",
                    "-select_streams",
                    "v:0",
                    "-show_entries",
                    "frame=best_effort_timestamp,pts,duration,pkt_duration",
                    "-of",
                    "json",
                    str(p),
                ]
            pts_res = subprocess.run(pts_cmd, capture_output=True, text=True, check=False)
            if pts_res.returncode == 0 and pts_res.stdout.strip():
                try:
                    finfo = json.loads(pts_res.stdout)
                    items_list = finfo.get("packets", []) if use_packet_mode else finfo.get("frames", [])
                    parsed_pts: list[int] = []
                    parsed_durs: list[int] = []
                    for fr in items_list:
                        raw_t = fr.get("pts") if use_packet_mode else fr.get("best_effort_timestamp", fr.get("pts"))
                        if raw_t is None or str(raw_t) == "N/A":
                            continue
                        parsed_pts.append(int(raw_t))
                        raw_d = fr.get("duration") if use_packet_mode else fr.get("duration", fr.get("pkt_duration"))
                        parsed_durs.append(int(raw_d) if (raw_d is not None and str(raw_d) != "N/A" and int(raw_d) > 0) else 0)
                    if parsed_pts:
                        frame_count = len(parsed_pts)
                        if len(parsed_pts) >= 3:
                            deltas = [parsed_pts[i + 1] - parsed_pts[i] for i in range(len(parsed_pts) - 1)]
                            if max(deltas) - min(deltas) > 1:
                                is_vfr = True
                        if is_vfr or collect_vfr_pts:
                            vfr_pts = parsed_pts
                            vfr_durs = parsed_durs
                            last_dur = parsed_durs[-1] if parsed_durs and parsed_durs[-1] > 0 else 0
                            if last_dur <= 0 and not use_packet_mode:
                                pkt_cmd = [
                                    self.ffprobe_bin,
                                    "-v",
                                    "error",
                                    "-select_streams",
                                    "v:0",
                                    "-show_entries",
                                    "packet=pts,duration",
                                    "-of",
                                    "json",
                                    str(p),
                                ]
                                pkt_res = subprocess.run(pkt_cmd, capture_output=True, text=True, check=False)
                                if pkt_res.returncode == 0 and pkt_res.stdout.strip():
                                    pkts = json.loads(pkt_res.stdout).get("packets", [])
                                    if pkts:
                                        ld = pkts[-1].get("duration")
                                        if ld is not None and str(ld) != "N/A" and int(ld) > 0:
                                            last_dur = int(ld)
                            if last_dur <= 0 and v_dur > 0:
                                est_end = int(round((v_start_s + v_dur) / float(tb)))
                                if est_end > parsed_pts[-1]:
                                    last_dur = est_end - parsed_pts[-1]
                            if last_dur <= 0 and len(parsed_pts) >= 2:
                                last_dur = max(1, parsed_pts[-1] - parsed_pts[-2])
                            if last_dur <= 0:
                                last_dur = max(1, int(round((1.0 / float(fps)) / float(tb))))
                            vfr_end_ticks = parsed_pts[-1] + last_dur
                except Exception:
                    pass

        if frame_count <= 0 and v_dur > 0:
            frame_count = max(1, int(round(v_dur * float(fps))))

        vcodec = str(vstream.get("codec_name") or "")
        is_still = vcodec in ("png", "mjpeg", "webp", "bmp", "tiff") and frame_count <= 1 and astream is None

        probe_obj = MediaProbe(
            path=str(p),
            kind="image" if is_still else "video",
            width=w,
            height=h,
            fps_num=fps.numerator,
            fps_den=fps.denominator,
            frame_count=max(1, frame_count),
            duration_s=v_dur,
            has_video=True,
            has_audio=astream is not None,
            audio_sample_rate=int(astream.get("sample_rate") or 0) if astream else 0,
            audio_channels=int(astream.get("channels") or 0) if astream else 0,
            is_vfr=is_vfr,
            vfr_pts_ticks=vfr_pts,
            vfr_frame_durations=vfr_durs,
            vfr_end_pts_ticks=vfr_end_ticks,
            vfr_time_base_num=tb.numerator,
            vfr_time_base_den=tb.denominator,
            format_start_time_s=fmt_start_s,
            video_start_time_s=v_start_s,
            audio_start_time_s=a_start_s,
            video_codec=vcodec,
            audio_codec=str(astream.get("codec_name") or "") if astream else "",
            pix_fmt=str(vstream.get("pix_fmt") or ""),
            color_primaries=str(vstream.get("color_primaries") or ""),
            color_transfer=str(vstream.get("color_transfer") or ""),
            color_space=str(vstream.get("color_space") or ""),
            color_range=str(vstream.get("color_range") or ""),
            size_bytes=size_bytes,
        )
        with _PROBE_CACHE_LOCK:
            if len(_PROBE_CACHE) >= 256:
                _PROBE_CACHE.clear()
            _PROBE_CACHE[ck] = probe_obj
        return probe_obj

    def open_video_reader(
        self,
        path: str | Path,
        probe: MediaProbe | None = None,
        *,
        raw_yuv420p: bool = False,
    ) -> SequentialFFmpegVideoReader:
        self._require_tool(self.ffmpeg_bin)
        p = Path(path).resolve()
        pr = probe if probe is not None else self.probe_media(p)
        return SequentialFFmpegVideoReader(
            p,
            pr.width,
            pr.height,
            ffmpeg_bin=self.ffmpeg_bin,
            fps=pr.fps,
            video_codec=pr.video_codec,
            is_vfr=pr.is_vfr,
            video_start_time_s=pr.video_start_time_s,
            format_start_time_s=pr.format_start_time_s,
            vfr_pts_ticks=pr.vfr_pts_ticks if pr.is_vfr and pr.vfr_pts_ticks else None,
            vfr_time_base=pr.vfr_time_base if pr.is_vfr and pr.vfr_pts_ticks else None,
            frame_count=pr.frame_count,
            raw_yuv420p=raw_yuv420p,
            color_space=pr.color_space,
            color_range=pr.color_range,
        )

    def read_image_rgba(self, path: str | Path) -> np.ndarray:
        p = Path(path).resolve()
        if not p.is_file():
            raise FrehmError("FREHM_E_MEDIA_MISSING", f"Image file not found: {p}", path=str(p))
        if p.suffix.lower() == ".png":
            try:
                return PngImageIO.read_rgba(p)
            except FrehmError:
                # Fallback to FFmpeg pure decode for 16-bit or interlaced PNGs
                pass
        self._require_tool(self.ffmpeg_bin)
        pr = self.probe_media(p)
        cmd = [
            self.ffmpeg_bin,
            "-nostdin",
            "-v",
            "error",
            "-i",
            str(p),
            "-frames:v",
            "1",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgba",
            "-",
        ]
        res = subprocess.run(cmd, capture_output=True, check=False)
        expected = pr.width * pr.height * 4
        if res.returncode != 0 or len(res.stdout) < expected:
            raise FrehmError(
                "FREHM_E_DECODE_FAILED",
                f"Failed to decode image {p}: {res.stderr.decode('utf-8', errors='replace').strip()}",
                path=str(p),
            )
        return np.frombuffer(res.stdout[:expected], dtype=np.uint8).reshape(pr.height, pr.width, 4).copy()

    def read_audio_pcm_range(
        self,
        path: str | Path,
        *,
        start_sec: float = 0.0,
        duration_sec: float | None = None,
        sample_rate: int = 48000,
        probe: MediaProbe | None = None,
    ) -> np.ndarray:
        """Decode only the requested [start_sec, start_sec + duration_sec) audio range in O(duration_sec) RAM.

        start_sec is measured from the beginning of the audio stream itself (0.0 = first audio sample).
        When the container has audio_start_time_s > format_start_time_s, output-side -ss is shifted by
        (audio_start_time_s - format_start_time_s) so FFmpeg seeks accurately relative to stream sample 0.
        """
        p = Path(path).resolve()
        if not p.is_file():
            raise FrehmError("FREHM_E_MEDIA_MISSING", f"Audio file not found: {p}", path=str(p))
        if p.suffix.lower() == ".wav":
            pcm, _ = WavAudioIO.read_range_stereo_f64(
                p, start_sec=start_sec, duration_sec=duration_sec, target_sample_rate=sample_rate
            )
            return pcm
        pr = probe if probe is not None else self.probe_media(p)
        if not pr.has_audio:
            return np.zeros((0, 2), dtype=np.float64)
        self._require_tool(self.ffmpeg_bin)
        decode_ch = 1 if pr.audio_channels == 1 else 2
        audio_rel_offset = max(0.0, pr.audio_start_time_s - pr.format_start_time_s)
        ffmpeg_ss = audio_rel_offset + max(0.0, float(start_sec))
        cmd = [
            self.ffmpeg_bin,
            "-nostdin",
            "-v",
            "error",
        ]
        # Hybrid 2-stage seek for long timelines (>= 3.0s): fast input-side jump to (target - 1.5s)
        # so AAC/Opus/MP3 MDCT primer stabilizes cleanly, followed by sample-exact output-side -ss 1.5s.
        if ffmpeg_ss >= 3.0:
            pre_ss = ffmpeg_ss - 1.5
            post_ss = 1.5
            cmd.extend(["-ss", f"{pre_ss:.9f}", "-i", str(p), "-ss", f"{post_ss:.9f}"])
        else:
            cmd.extend(["-i", str(p)])
            if ffmpeg_ss > 0.0:
                cmd.extend(["-ss", f"{ffmpeg_ss:.9f}"])
        if duration_sec is not None:
            cmd.extend(["-t", f"{max(0.0, float(duration_sec)):.9f}"])
        cmd.extend([
            "-map",
            "0:a:0",
            "-f",
            "s16le",
            "-acodec",
            "pcm_s16le",
            "-ac",
            str(decode_ch),
            "-ar",
            str(int(sample_rate)),
            "-",
        ])
        res = subprocess.run(cmd, capture_output=True, check=False)
        if res.returncode != 0:
            raise FrehmError(
                "FREHM_E_DECODE_FAILED",
                f"Failed to decode audio range from {p}: {res.stderr.decode('utf-8', errors='replace').strip()}",
                path=str(p),
            )
        raw = res.stdout
        frame_bytes = decode_ch * 2
        usable = (len(raw) // frame_bytes) * frame_bytes
        if usable == 0:
            return np.zeros((0, 2), dtype=np.float64)
        arr = np.frombuffer(raw[:usable], dtype="<i2").reshape(-1, decode_ch).astype(np.float64) / 32768.0
        if decode_ch == 1:
            return np.repeat(arr, 2, axis=1)
        return arr

    def read_audio_pcm(self, path: str | Path, *, sample_rate: int = 48000) -> np.ndarray:
        return self.read_audio_pcm_range(path, start_sec=0.0, duration_sec=None, sample_rate=sample_rate)

    def encode_vfr_lossless_mkv(
        self,
        *,
        output_path: Path,
        width: int,
        height: int,
        frame_iter: Iterator[np.ndarray],
        pts_ticks_ms: Sequence[int],
        dur_ticks_ms: Sequence[int],
        pixel_format: str | None = None,
    ) -> int:
        """Encode intra-only lossless FFV1 frames via pure I/O and mux exact VFR PTS/BlockDuration in Python."""
        from frehm.core.mkv_vfr import mux_vfr_mkv_from_encoded

        tmp_raw_mkv = output_path.parent / f".vfr_ffv1_{os.getpid()}_{uuid.uuid4().hex[:8]}.mkv"
        try:
            count = self.encode_video_stream(
                output_path=tmp_raw_mkv,
                width=width,
                height=height,
                fps=Fraction(30, 1),
                frame_iter=frame_iter,
                lossless=True,
                pixel_format=pixel_format,
                audio_wav_path=None,
            )
            mux_vfr_mkv_from_encoded(
                encoded_mkv_path=tmp_raw_mkv,
                output_mkv_path=output_path,
                pts_ticks_ms=pts_ticks_ms,
                dur_ticks_ms=dur_ticks_ms,
                timestamp_scale_ns=1_000_000,
            )
            return count
        finally:
            if tmp_raw_mkv.exists():
                try:
                    tmp_raw_mkv.unlink()
                except OSError:
                    pass

    def encode_audio_only(
        self,
        *,
        audio_wav_path: Path,
        output_path: Path,
        sample_rate: int = 48000,
        audio_channels: int = 2,
        audio_bitrate: str = "192k",
        lossless: bool = False,
    ) -> None:
        """Pure audio container mux/encode from WAV (zero editing filters)."""
        self._require_tool(self.ffmpeg_bin)
        suf = output_path.suffix.lower()
        ch = str(1 if int(audio_channels) == 1 else 2)
        cmd = [
            self.ffmpeg_bin,
            "-y",
            "-nostdin",
            "-v",
            "error",
            "-xerror",
            "-i",
            str(audio_wav_path),
            "-map",
            "0:a:0",
            "-vn",
        ]
        if suf in (".mkv", ".wav") or lossless:
            cmd.extend(["-c:a", "pcm_s16le", "-ar", str(int(sample_rate)), "-ac", ch])
        else:
            cmd.extend(["-c:a", "aac", "-b:a", audio_bitrate, "-ar", str(int(sample_rate)), "-ac", ch])
        cmd.append(str(output_path))
        res = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if res.returncode != 0:
            raise FrehmError("FREHM_E_ENCODE_FAILED", f"Audio-only encode failed (rc={res.returncode}): {res.stderr.strip()}")

    def encode_video_stream(
        self,
        *,
        output_path: Path,
        width: int,
        height: int,
        fps: Fraction,
        frame_iter: Iterator[np.ndarray],
        codec: str = "libx264",
        preset: str = "medium",
        crf: int = 18,
        lossless: bool = False,
        pixel_format: str | None = None,
        bframes: int = 0,
        gop_size: int | None = None,
        audio_wav_path: Path | None = None,
        audio_bitrate: str = "192k",
        sample_rate: int = 48000,
        audio_channels: int = 2,
        on_frame_written: Callable[[np.ndarray], None] | None = None,
    ) -> int:
        """Pure rawvideo RGB24/gray pipe -> encoded video (+ optional WAV->AAC/PCM mux). Zero editing filters."""
        self._require_tool(self.ffmpeg_bin)
        fps_str = f"{fps.numerator}/{fps.denominator}"
        gop = int(gop_size) if gop_size is not None else max(1, int(round(float(fps) * 2.0)))
        timescale = _compute_mp4_timescale(fps)
        is_mkv = output_path.suffix.lower() == ".mkv"
        use_gray = bool(lossless and pixel_format == "gray")
        in_pix_fmt = "gray" if use_gray else "rgb24"
        ch_str = str(1 if int(audio_channels) == 1 else 2)

        cmd = [
            self.ffmpeg_bin,
            "-y",
            "-nostdin",
            "-v",
            "error",
            "-xerror",
            "-f",
            "rawvideo",
            "-pix_fmt",
            in_pix_fmt,
            "-s",
            f"{int(width)}x{int(height)}",
            "-r",
            fps_str,
            "-i",
            "pipe:0",
        ]
        if audio_wav_path is not None:
            cmd.extend(["-i", str(audio_wav_path), "-map", "0:v:0", "-map", "1:a:0"])
        else:
            cmd.extend(["-map", "0:v:0", "-an"])

        if lossless:
            if is_mkv:
                out_pf = pixel_format if pixel_format else "bgr0"
                cmd.extend(["-c:v", "ffv1", "-level", "3", "-pix_fmt", out_pf])
            else:
                out_pf = pixel_format if pixel_format else "yuv444p"
                cmd.extend(["-c:v", "libx264", "-preset", "ultrafast", "-qp", "0", "-pix_fmt", out_pf])
        else:
            out_pf = pixel_format if pixel_format else "yuv420p"
            cmd.extend([
                "-c:v",
                codec,
                "-preset",
                preset,
                "-crf",
                str(int(crf)),
                "-g",
                str(gop),
                "-keyint_min",
                str(gop),
                "-sc_threshold",
                "0",
                "-bf",
                str(int(bframes)),
                "-pix_fmt",
                out_pf,
                "-color_primaries",
                "bt709",
                "-color_trc",
                "bt709",
                "-colorspace",
                "bt709",
                "-color_range",
                "tv",
            ])
            if codec == "libx264":
                cmd.extend(["-x264-params", "sar=1/1:colorprim=bt709:transfer=bt709:colormatrix=bt709:fullrange=off"])

        cmd.extend(["-r", fps_str, "-fps_mode", "cfr"])
        if not is_mkv:
            cmd.extend(["-video_track_timescale", str(timescale)])

        if audio_wav_path is not None:
            if is_mkv and lossless:
                cmd.extend(["-c:a", "pcm_s16le", "-ar", str(int(sample_rate)), "-ac", ch_str])
            else:
                cmd.extend(["-c:a", "aac", "-b:a", audio_bitrate, "-ar", str(int(sample_rate)), "-ac", ch_str])
            cmd.extend(["-shortest"])

        if not is_mkv:
            cmd.extend(["-movflags", "+faststart"])

        cmd.append(str(output_path))

        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            bufsize=max(int(width) * int(height) * (1 if use_gray else 3), 65536),
        )
        _enlarge_pipe(proc.stdin)
        assert proc.stdin is not None and proc.stderr is not None
        frames_written = 0
        write_error: Exception | None = None
        pipe_q: queue.Queue[np.ndarray | None] = queue.Queue(maxsize=3)
        writer_err: list[Exception] = []

        def _pipe_writer() -> None:
            nonlocal frames_written
            assert proc.stdin is not None
            try:
                while True:
                    arr = pipe_q.get()
                    if arr is None:
                        break
                    try:
                        proc.stdin.write(memoryview(arr))
                        frames_written += 1
                    finally:
                        if on_frame_written is not None:
                            on_frame_written(arr)
            except Exception as exc:
                writer_err.append(exc)

        w_thread = threading.Thread(target=_pipe_writer, daemon=True)
        w_thread.start()
        try:
            for frame in frame_iter:
                if writer_err:
                    raise writer_err[0]
                if use_gray:
                    arr = np.ascontiguousarray(frame[:, :, 0], dtype=np.uint8)
                else:
                    arr = np.ascontiguousarray(frame, dtype=np.uint8)
                pipe_q.put(arr)
        except Exception as exc:
            write_error = exc
        finally:
            try:
                pipe_q.put(None)
            except Exception:
                pass
            w_thread.join(timeout=30.0)
            if write_error is None and writer_err:
                write_error = writer_err[0]
            try:
                proc.stdin.close()
            except OSError:
                pass
            err_bytes = proc.stderr.read()
            try:
                proc.stderr.close()
            except OSError:
                pass
            rc = proc.wait()

        if write_error is not None:
            if isinstance(write_error, FrehmError):
                raise write_error
            err_txt = err_bytes.decode("utf-8", errors="replace").strip()
            raise FrehmError("FREHM_E_ENCODE_FAILED", f"Video encode pipe failed: {write_error} | {err_txt}") from write_error
        if rc != 0:
            err_txt = err_bytes.decode("utf-8", errors="replace").strip()
            raise FrehmError("FREHM_E_ENCODE_FAILED", f"FFmpeg encoder exited with {rc}: {err_txt}")
        return frames_written

    def concat_video_chunks(
        self,
        *,
        chunk_paths: Sequence[Path],
        output_path: Path,
        fps: Fraction,
        audio_wav_path: Path | None = None,
        audio_bitrate: str = "192k",
        sample_rate: int = 48000,
        audio_channels: int = 2,
        lossless: bool = False,
    ) -> None:
        """Lossless stream-copy concat of rendered video chunks + optional mixed audio mux."""
        self._require_tool(self.ffmpeg_bin)
        if not chunk_paths:
            raise FrehmError("FREHM_E_INVALID_RANGE", "No video chunks to concatenate")

        is_mkv = output_path.suffix.lower() == ".mkv"
        timescale = _compute_mp4_timescale(fps)
        ch_str = str(1 if int(audio_channels) == 1 else 2)
        list_file = output_path.parent / f".concat_{os.getpid()}_{uuid.uuid4().hex[:8]}.txt"
        try:
            lines = []
            for cp in chunk_paths:
                escaped = str(cp.resolve()).replace("'", "'\\''")
                lines.append(f"file '{escaped}'")
            list_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

            cmd = [
                self.ffmpeg_bin,
                "-y",
                "-nostdin",
                "-v",
                "error",
                "-xerror",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(list_file),
            ]
            if audio_wav_path is not None:
                cmd.extend(["-i", str(audio_wav_path), "-map", "0:v:0", "-map", "1:a:0"])
            else:
                cmd.extend(["-map", "0:v:0", "-an"])

            cmd.extend(["-c:v", "copy"])
            if not is_mkv:
                cmd.extend(["-video_track_timescale", str(timescale)])
                if not lossless:
                    cmd.extend([
                        "-color_primaries",
                        "bt709",
                        "-color_trc",
                        "bt709",
                        "-colorspace",
                        "bt709",
                        "-color_range",
                        "tv",
                    ])

            if audio_wav_path is not None:
                if is_mkv and lossless:
                    cmd.extend(["-c:a", "pcm_s16le", "-ar", str(int(sample_rate)), "-ac", ch_str])
                else:
                    cmd.extend(["-c:a", "aac", "-b:a", audio_bitrate, "-ar", str(int(sample_rate)), "-ac", ch_str])
                cmd.extend(["-shortest"])

            if not is_mkv:
                cmd.extend(["-movflags", "+faststart"])

            cmd.append(str(output_path))
            res = subprocess.run(cmd, capture_output=True, text=True, check=False)
            if res.returncode != 0:
                raise FrehmError("FREHM_E_ENCODE_FAILED", f"Chunk concat failed (rc={res.returncode}): {res.stderr.strip()}")
        finally:
            if list_file.exists():
                try:
                    list_file.unlink()
                except OSError:
                    pass

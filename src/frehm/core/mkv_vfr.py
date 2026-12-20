"""Pure-Python Matroska (EBML) VFR packet timestamp & BlockDuration muxer (zero FFmpeg filters, zero third-party deps).

Extracts the Tracks header and raw encoded intra-frame payloads from a single-video-track MKV
and remuxes them into a standards-compliant Matroska file with exact per-frame rational PTS ticks
and explicit BlockDuration elements (TimestampScale = 1,000,000 ns -> 1/1000 s timebase).
"""

from __future__ import annotations

import os
import struct
import uuid
from pathlib import Path
from typing import Sequence

from frehm.errors import FrehmError

# Standard EBML / Matroska element IDs
ID_EBML = 0x1A45DFA3
ID_SEGMENT = 0x18538067
ID_INFO = 0x1549A966
ID_TRACKS = 0x1654AE6B
ID_TRACK_ENTRY = 0xAE
ID_DEFAULT_DURATION = 0x23E383
ID_CLUSTER = 0x1F43B675
ID_TIMESTAMP = 0xE7
ID_BLOCK_GROUP = 0xA0
ID_BLOCK = 0xA1
ID_BLOCK_DURATION = 0x9B
ID_SIMPLE_BLOCK = 0xA3

# Header / Info leaf IDs
ID_EBML_VERSION = 0x4286
ID_EBML_READ_VERSION = 0x42F7
ID_EBML_MAX_ID_LEN = 0x42F2
ID_EBML_MAX_SIZE_LEN = 0x42F3
ID_DOC_TYPE = 0x4282
ID_DOC_TYPE_VERSION = 0x4287
ID_DOC_TYPE_READ_VERSION = 0x4285
ID_TIMESTAMP_SCALE = 0x2AD7B1
ID_DURATION = 0x4489
ID_MUXING_APP = 0x4D80
ID_WRITING_APP = 0x5741


def _read_vint(buf: memoryview, pos: int, *, keep_marker: bool) -> tuple[int, int, bool]:
    """Read an EBML VINT starting at pos. Returns (value, next_pos, is_unknown_size)."""
    if pos >= len(buf):
        raise FrehmError("FREHM_E_DECODE_FAILED", "Unexpected EOF reading EBML VINT")
    first = buf[pos]
    if first == 0:
        raise FrehmError("FREHM_E_DECODE_FAILED", f"Invalid EBML VINT leading byte 0x00 at offset {pos}")
    length = 1
    mask = 0x80
    while (first & mask) == 0:
        mask >>= 1
        length += 1
        if length > 8:
            raise FrehmError("FREHM_E_DECODE_FAILED", "EBML VINT exceeds 8 bytes")
    if pos + length > len(buf):
        raise FrehmError("FREHM_E_DECODE_FAILED", "Truncated EBML VINT")
    raw_first = first if keep_marker else (first & (mask - 1))
    val = raw_first
    all_ones = (first & (mask - 1)) == (mask - 1)
    for i in range(1, length):
        b = buf[pos + i]
        val = (val << 8) | b
        if b != 0xFF:
            all_ones = False
    return val, pos + length, (not keep_marker and all_ones)


def _encode_id(eid: int) -> bytes:
    if eid <= 0xFF:
        return struct.pack(">B", eid)
    if eid <= 0xFFFF:
        return struct.pack(">H", eid)
    if eid <= 0xFFFFFF:
        return struct.pack(">I", eid)[1:]
    return struct.pack(">I", eid)


def _encode_vint_size(size: int) -> bytes:
    if size < 0:
        raise FrehmError("FREHM_E_INTERNAL", f"Negative EBML element size: {size}")
    if size < 0x7F:
        return bytes([0x80 | size])
    if size < 0x3FFF:
        return struct.pack(">H", 0x4000 | size)
    if size < 0x1FFFFF:
        return struct.pack(">I", 0x200000 | size)[1:]
    if size < 0x0FFFFFFF:
        return struct.pack(">I", 0x10000000 | size)
    return struct.pack(">Q", 0x0100000000000000 | size)


def _encode_uint(val: int) -> bytes:
    if val == 0:
        return b"\x00"
    nbytes = (val.bit_length() + 7) // 8
    return val.to_bytes(nbytes, "big")


def _elem(eid: int, payload: bytes) -> bytes:
    return _encode_id(eid) + _encode_vint_size(len(payload)) + payload


def _iter_children(buf: memoryview, start: int, end: int) -> list[tuple[int, int, int]]:
    """Return list of (element_id, payload_start, payload_end) for direct EBML children in [start, end)."""
    out: list[tuple[int, int, int]] = []
    pos = start
    while pos < end:
        eid, pos, _ = _read_vint(buf, pos, keep_marker=True)
        size, pos, is_unknown = _read_vint(buf, pos, keep_marker=False)
        if is_unknown:
            pend = end
        else:
            pend = min(end, pos + size)
        out.append((eid, pos, pend))
        pos = pend
    return out


def _strip_default_duration_from_tracks(tracks_payload: bytes) -> bytes:
    """Remove DefaultDuration (0x23E383) from TrackEntry so explicit BlockDuration controls every frame."""
    mv = memoryview(tracks_payload)
    rebuilt = bytearray()
    for eid, p0, p1 in _iter_children(mv, 0, len(mv)):
        if eid != ID_TRACK_ENTRY:
            rebuilt.extend(_elem(eid, bytes(mv[p0:p1])))
            continue
        te_buf = bytearray()
        for te_id, tp0, tp1 in _iter_children(mv, p0, p1):
            if te_id == ID_DEFAULT_DURATION:
                continue
            te_buf.extend(_elem(te_id, bytes(mv[tp0:tp1])))
        rebuilt.extend(_elem(ID_TRACK_ENTRY, bytes(te_buf)))
    return bytes(rebuilt)


def _extract_block_frame_payload(block_bytes: memoryview) -> tuple[int, bytes]:
    track_num, pos, _ = _read_vint(block_bytes, 0, keep_marker=False)
    if pos + 3 > len(block_bytes):
        raise FrehmError("FREHM_E_DECODE_FAILED", "Truncated Matroska Block header")
    # Skip int16 relative timecode (2 bytes) + flags (1 byte)
    return track_num, bytes(block_bytes[pos + 3 :])


def extract_mkv_tracks_and_frames(mkv_path: Path) -> tuple[bytes, list[bytes]]:
    """Parse a single-video-track MKV and return (cleaned_tracks_payload, list_of_raw_frame_payloads)."""
    raw = mkv_path.read_bytes()
    mv = memoryview(raw)
    tracks_payload: bytes | None = None
    frames: list[bytes] = []

    for top_id, s0, s1 in _iter_children(mv, 0, len(mv)):
        if top_id != ID_SEGMENT:
            continue
        for seg_id, c0, c1 in _iter_children(mv, s0, s1):
            if seg_id == ID_TRACKS:
                tracks_payload = _strip_default_duration_from_tracks(bytes(mv[c0:c1]))
            elif seg_id == ID_CLUSTER:
                for cl_id, b0, b1 in _iter_children(mv, c0, c1):
                    if cl_id == ID_SIMPLE_BLOCK:
                        tnum, payload = _extract_block_frame_payload(mv[b0:b1])
                        if tnum == 1:
                            frames.append(payload)
                    elif cl_id == ID_BLOCK_GROUP:
                        for bg_id, g0, g1 in _iter_children(mv, b0, b1):
                            if bg_id == ID_BLOCK:
                                tnum, payload = _extract_block_frame_payload(mv[g0:g1])
                                if tnum == 1:
                                    frames.append(payload)

    if tracks_payload is None:
        raise FrehmError("FREHM_E_DECODE_FAILED", f"Matroska file missing Tracks element: {mkv_path}")
    return tracks_payload, frames


def mux_vfr_mkv_from_encoded(
    *,
    encoded_mkv_path: Path,
    output_mkv_path: Path,
    pts_ticks_ms: Sequence[int],
    dur_ticks_ms: Sequence[int],
    timestamp_scale_ns: int = 1_000_000,
) -> Path:
    """Remux encoded intra-only MKV frames with exact per-frame VFR PTS and BlockDuration ticks."""
    tracks_payload, frames = extract_mkv_tracks_and_frames(encoded_mkv_path)
    if len(frames) != len(pts_ticks_ms) or len(frames) != len(dur_ticks_ms):
        raise FrehmError(
            "FREHM_E_ENCODE_FAILED",
            f"VFR frame count mismatch: encoded={len(frames)}, pts={len(pts_ticks_ms)}, dur={len(dur_ticks_ms)}",
        )
    if not frames:
        raise FrehmError("FREHM_E_INVALID_RANGE", "Cannot mux empty VFR frame list")

    total_end_ticks = int(pts_ticks_ms[-1]) + int(dur_ticks_ms[-1])
    ebml_header = _elem(
        ID_EBML,
        _elem(ID_EBML_VERSION, _encode_uint(1))
        + _elem(ID_EBML_READ_VERSION, _encode_uint(1))
        + _elem(ID_EBML_MAX_ID_LEN, _encode_uint(4))
        + _elem(ID_EBML_MAX_SIZE_LEN, _encode_uint(8))
        + _elem(ID_DOC_TYPE, b"matroska")
        + _elem(ID_DOC_TYPE_VERSION, _encode_uint(4))
        + _elem(ID_DOC_TYPE_READ_VERSION, _encode_uint(2)),
    )

    info_elem = _elem(
        ID_INFO,
        _elem(ID_TIMESTAMP_SCALE, _encode_uint(int(timestamp_scale_ns)))
        + _elem(ID_DURATION, struct.pack(">d", float(total_end_ticks)))
        + _elem(ID_MUXING_APP, b"frehm-mkv-vfr")
        + _elem(ID_WRITING_APP, b"frehm"),
    )
    tracks_elem = _elem(ID_TRACKS, tracks_payload)

    seg_body = bytearray()
    seg_body.extend(info_elem)
    seg_body.extend(tracks_elem)

    for payload, pts_t, dur_t in zip(frames, pts_ticks_ms, dur_ticks_ms):
        if pts_t < 0 or dur_t <= 0:
            raise FrehmError("FREHM_E_INVALID_RANGE", f"Invalid VFR timestamp/duration: pts={pts_t}, dur={dur_t}")
        # Track 1 VINT (0x81), relative timecode 0 (int16), flags 0x00 (no ReferenceBlock -> keyframe)
        block_data = b"\x81\x00\x00\x00" + payload
        block_group = _elem(
            ID_BLOCK_GROUP,
            _elem(ID_BLOCK, block_data) + _elem(ID_BLOCK_DURATION, _encode_uint(int(dur_t))),
        )
        cluster = _elem(
            ID_CLUSTER,
            _elem(ID_TIMESTAMP, _encode_uint(int(pts_t))) + block_group,
        )
        seg_body.extend(cluster)

    segment_elem = _elem(ID_SEGMENT, bytes(seg_body))
    dst = Path(output_mkv_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.parent / f".{dst.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    try:
        with open(tmp, "wb") as fh:
            fh.write(ebml_header)
            fh.write(segment_elem)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, dst)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    return dst

"""Deterministic B06 audio fixtures: stereo 48kHz PCM voice (1000Hz + sync pulses on L) and BGM (250Hz on R)."""

from __future__ import annotations

import hashlib
import json
import math
import struct
import wave
from pathlib import Path
from typing import Any

from veb.contracts.b06 import B06ScenarioPlan


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()

try:
    import numpy as _np  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    _np = None

PULSE_GUARD_S = 0.015
PULSE_HALF_WIDTH_SAMPLES = 12


def _write_stereo_wav(path: Path, sample_rate: int, left: Any, right: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if _np is not None:
        l_i16 = _np.clip(_np.rint(left * 32767.0), -32768, 32767).astype("<i2")
        r_i16 = _np.clip(_np.rint(right * 32767.0), -32768, 32767).astype("<i2")
        interleaved = _np.empty(l_i16.size * 2, dtype="<i2")
        interleaved[0::2] = l_i16
        interleaved[1::2] = r_i16
        raw_bytes = interleaved.tobytes()
    else:
        buf = bytearray()
        for lv, rv in zip(left, right):
            li = max(-32768, min(32767, int(round(lv * 32767.0))))
            ri = max(-32768, min(32767, int(round(rv * 32767.0))))
            buf.extend(struct.pack("<hh", li, ri))
        raw_bytes = bytes(buf)

    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(raw_bytes)


def build_b06_fixture(
    plan: B06ScenarioPlan,
    *,
    output_dir: Path,
    manifests_dir: Path,
) -> dict[str, Any]:
    out_dir = Path(output_dir)
    mf_dir = Path(manifests_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    mf_dir.mkdir(parents=True, exist_ok=True)

    sr = plan.input.sample_rate
    n_samples = int(round(plan.input.duration_s * sr))
    guard_n = int(round(PULSE_GUARD_S * sr))

    if _np is not None:
        t = _np.arange(n_samples, dtype=_np.float64) / float(sr)
        voice_l = plan.input.voice_amp * _np.sin(2.0 * math.pi * plan.input.voice_freq_hz * t)
        voice_r = _np.zeros(n_samples, dtype=_np.float64)
        for pt in plan.input.pulse_times_s:
            c = int(round(pt * sr))
            g0 = max(0, c - guard_n)
            g1 = min(n_samples, c + guard_n)
            voice_l[g0:g1] = 0.0
            p0 = max(0, c - PULSE_HALF_WIDTH_SAMPLES)
            p1 = min(n_samples, c + PULSE_HALF_WIDTH_SAMPLES + 1)
            # Symmetric triangular pulse peaking at exact sample c
            offsets = _np.abs(_np.arange(p0, p1) - c)
            shape = _np.maximum(0.0, 1.0 - offsets / float(PULSE_HALF_WIDTH_SAMPLES + 1))
            voice_l[p0:p1] = plan.input.pulse_amp * shape

        bgm_l = _np.zeros(n_samples, dtype=_np.float64)
        bgm_r = plan.input.bgm_amp * _np.sin(2.0 * math.pi * plan.input.bgm_freq_hz * t)
    else:
        voice_l = [
            plan.input.voice_amp * math.sin(2.0 * math.pi * plan.input.voice_freq_hz * i / sr)
            for i in range(n_samples)
        ]
        voice_r = [0.0] * n_samples
        for pt in plan.input.pulse_times_s:
            c = int(round(pt * sr))
            for i in range(max(0, c - guard_n), min(n_samples, c + guard_n)):
                voice_l[i] = 0.0
            for i in range(max(0, c - PULSE_HALF_WIDTH_SAMPLES), min(n_samples, c + PULSE_HALF_WIDTH_SAMPLES + 1)):
                voice_l[i] = plan.input.pulse_amp * max(0.0, 1.0 - abs(i - c) / float(PULSE_HALF_WIDTH_SAMPLES + 1))
        bgm_l = [0.0] * n_samples
        bgm_r = [
            plan.input.bgm_amp * math.sin(2.0 * math.pi * plan.input.bgm_freq_hz * i / sr)
            for i in range(n_samples)
        ]

    voice_path = (out_dir / f"{plan.fixture_id}_voice.wav").resolve()
    bgm_path = (out_dir / f"{plan.fixture_id}_bgm.wav").resolve()
    _write_stereo_wav(voice_path, sr, voice_l, voice_r)
    _write_stereo_wav(bgm_path, sr, bgm_l, bgm_r)

    v_sha = _sha256_file(voice_path)
    b_sha = _sha256_file(bgm_path)

    manifest = {
        "schema_version": "1.0",
        "fixture_id": plan.fixture_id,
        "project_id": plan.project_id,
        "media_path": str(voice_path),
        "sha256": v_sha,
        "voice_path": str(voice_path),
        "voice_sha256": v_sha,
        "bgm_path": str(bgm_path),
        "bgm_sha256": b_sha,
        "sample_rate": sr,
        "channels": 2,
        "total_samples": n_samples,
        "verified_frames": n_samples,
        "verified_pts_max_delta_ticks": 0,
    }
    mf_path = mf_dir / f"{plan.fixture_id}.manifest.json"
    mf_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    return manifest

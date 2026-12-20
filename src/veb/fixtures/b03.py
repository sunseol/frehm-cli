"""B03 multi-clip lossless FFV1 (video-only, AV PCM pulse, and VFR) fixture generator and verifier."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import struct
import subprocess
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path
from typing import Any

from veb.contracts.b03 import B03AudioSpec, B03ClipSpec, B03ScenarioPlan
from veb.contracts.validator import canonical_plan_bytes
from veb.evidence import sha256_file
from veb.fixtures.frame_id import (
    FixtureBuildError,
    _atomic_write_text,
    _require_tool,
    _tool_version_line,
    build_balanced_setpts_expr,
    round_rational_ticks,
)


def encode_b03_frame_bytes(
    clip_id: int,
    local_index: int,
    *,
    width: int,
    height: int,
) -> bytes:
    """Encode (clip_id, local_index) as big-endian uint16+uint16 repeated across width*height bytes."""
    if not (0 <= clip_id <= 65535):
        raise ValueError(f"clip_id out of uint16 range: {clip_id}")
    if not (0 <= local_index <= 65535):
        raise ValueError(f"local_index out of uint16 range: {local_index}")
    nbytes = width * height
    if nbytes % 4 != 0:
        raise ValueError(f"width*height ({nbytes}) must be divisible by 4")
    pat = struct.pack(">HH", clip_id, local_index)
    return pat * (nbytes // 4)


def decode_b03_frame_identity(frame_bytes: bytes) -> tuple[int, int] | None:
    """Return (clip_id, local_index) if all 4-byte cells match uniformly, else None."""
    if len(frame_bytes) < 4 or len(frame_bytes) % 4 != 0:
        return None
    pat = frame_bytes[:4]
    if frame_bytes != pat * (len(frame_bytes) // 4):
        return None
    cid, lidx = struct.unpack(">HH", pat)
    return int(cid), int(lidx)


def encode_b03_clip_pcm(
    clip_id: int,
    frames: int,
    audio_spec: B03AudioSpec,
) -> bytes:
    """Generate 48kHz mono s16le PCM: first pulse_samples = amplitude*(clip_id+1), rest 0."""
    total_samples = frames * audio_spec.samples_per_frame
    pulse_n = min(total_samples, audio_spec.pulse_samples)
    amp = audio_spec.pulse_step_amplitude * (clip_id + 1)
    if not (-32768 <= amp <= 32767):
        raise ValueError(f"Pulse amplitude {amp} out of int16 range")
    pulse_bytes = struct.pack("<h", amp) * pulse_n
    zero_bytes = b"\x00\x00" * (total_samples - pulse_n)
    return pulse_bytes + zero_bytes


def _build_single_b03_clip(
    *,
    ffmpeg_path: str,
    ffprobe_path: str,
    plan: B03ScenarioPlan,
    clip: B03ClipSpec,
    out_path: Path,
) -> dict[str, Any]:
    """Generate and independently verify a single B03 clip (CFR, AV, or VFR)."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_pre = out_path.parent / f".{out_path.stem}.{os.getpid()}.pre.mkv"
    tmp_final = out_path.parent / f".{out_path.stem}.{os.getpid()}.tmp.mkv"
    tmp_audio = out_path.parent / f".{out_path.stem}.{os.getpid()}.pcm"
    tmp_filter = out_path.parent / f".{out_path.stem}.{os.getpid()}.setpts.txt"

    tb = plan.expect.pts_time_base
    tb_str = f"{tb.numerator}/{tb.denominator}"
    fps = plan.fps
    w, h = clip.width, clip.height
    frames = clip.frames
    last_idx = frames - 1

    # Compute exact local PTS and final frame duration
    if plan.timing_mode == "vfr":
        local_pts: list[int] = []
        acc = 0
        for d in clip.vfr_durations_ticks:
            local_pts.append(acc)
            acc += d
        last_dur = clip.vfr_durations_ticks[-1]
        expected_end_ticks = acc
    else:
        local_pts = [
            round_rational_ticks((Fraction(i, 1) / fps) / tb, plan.expect.pts_rounding)
            for i in range(frames)
        ]
        expected_end_ticks = round_rational_ticks((Fraction(frames, 1) / fps) / tb, plan.expect.pts_rounding)
        last_dur = expected_end_ticks - local_pts[-1]

    raw_video = b"".join(
        encode_b03_frame_bytes(clip.clip_id, idx, width=w, height=h) for idx in range(frames)
    )

    try:
        cmd = [
            ffmpeg_path,
            "-nostdin",
            "-v",
            "error",
            "-y",
            "-f",
            "rawvideo",
            "-pix_fmt",
            clip.pixel_format,
            "-s",
            f"{w}x{h}",
            "-r",
            f"{fps.numerator}/{fps.denominator}",
            "-i",
            "pipe:0",
        ]
        if plan.output.audio and plan.audio_spec is not None:
            sr = clip.sample_rate or plan.audio_spec.sample_rate
            pcm_bytes = encode_b03_clip_pcm(clip.clip_id, frames, plan.audio_spec)
            tmp_audio.write_bytes(pcm_bytes)
            cmd.extend(
                [
                    "-f",
                    "s16le",
                    "-ar",
                    str(sr),
                    "-ac",
                    str(plan.audio_spec.channels),
                    "-i",
                    str(tmp_audio),
                ]
            )

        if plan.timing_mode == "vfr":
            expr = build_balanced_setpts_expr(local_pts)
            tmp_filter.write_text(f"settb={tb_str},setpts='{expr}'", encoding="utf-8")
            cmd.extend(["-filter_script:v", str(tmp_filter), "-fps_mode", "passthrough"])
        else:
            cmd.extend(["-vf", f"settb={tb_str},setpts=PTS-STARTPTS", "-fps_mode", "passthrough"])

        cmd.extend(["-enc_time_base", tb_str, "-map", "0:v:0", "-c:v", "ffv1", "-level", "3", "-g", "1", "-pix_fmt", clip.pixel_format])
        if plan.output.audio and plan.audio_spec is not None:
            cmd.extend(["-map", "1:a:0", "-c:a", plan.audio_spec.codec])
        else:
            cmd.append("-an")
        cmd.append(str(tmp_pre))

        proc = subprocess.run(cmd, input=raw_video, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        if proc.returncode != 0:
            raise FixtureBuildError(
                "E_FIXTURE_B03_BUILD_FAILED",
                f"Clip {clip.clip_id} ffmpeg failed: {proc.stderr.decode('utf-8', errors='replace').strip()}",
            )

        # Remux with -copyts and -bsf:v setts so last frame BlockDuration is exact on FFmpeg 7.x & 8.x
        remux_cmd = [
            ffmpeg_path,
            "-nostdin",
            "-v",
            "error",
            "-y",
            "-copyts",
            "-i",
            str(tmp_pre),
            "-map",
            "0:v:0",
            "-c:v",
            "copy",
            "-bsf:v",
            f"setts=duration=if(eq(N\\,{last_idx})\\,{last_dur}\\,DURATION)",
        ]
        if plan.output.audio and plan.audio_spec is not None:
            remux_cmd.extend(["-map", "0:a:0", "-c:a", "copy"])
        else:
            remux_cmd.append("-an")
        remux_cmd.append(str(tmp_final))

        rproc = subprocess.run(remux_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        if rproc.returncode != 0:
            raise FixtureBuildError(
                "E_FIXTURE_B03_REMUX_FAILED",
                f"Clip {clip.clip_id} remux failed: {rproc.stderr.decode('utf-8', errors='replace').strip()}",
            )

        # Independent decode verification of generated clip (video pixels + PTS + optional audio PCM)
        dec = subprocess.run(
            [
                ffmpeg_path, "-nostdin", "-v", "error", "-xerror",
                "-i", str(tmp_final), "-map", "0:v:0",
                "-fps_mode", "passthrough", "-pix_fmt", clip.pixel_format, "-f", "rawvideo", "-",
            ],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60,
        )
        if dec.returncode != 0 or dec.stdout != raw_video:
            raise FixtureBuildError(
                "E_FIXTURE_B03_VERIFY_FAILED",
                f"Clip {clip.clip_id} decoded pixels did not match expected (clip_id, local_index) bytes",
            )

        prb = subprocess.run(
            [
                ffprobe_path, "-v", "error", "-select_streams", "v:0",
                "-show_entries", "frame=pts", "-of", "compact=p=0", str(tmp_final),
            ],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60,
        )
        obs_pts = [
            int(ln.split("=")[1])
            for ln in prb.stdout.decode("utf-8", errors="replace").splitlines()
            if ln.strip().startswith("pts=")
        ]
        if obs_pts != local_pts:
            raise FixtureBuildError(
                "E_FIXTURE_B03_PTS_VERIFY_FAILED",
                f"Clip {clip.clip_id} PTS mismatch: expected {local_pts[:5]}..., got {obs_pts[:5]}...",
            )

        if plan.output.audio and plan.audio_spec is not None:
            adec = subprocess.run(
                [
                    ffmpeg_path, "-nostdin", "-v", "error", "-xerror",
                    "-i", str(tmp_final), "-map", "0:a:0", "-f", "s16le", "-",
                ],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60,
            )
            expected_pcm = encode_b03_clip_pcm(clip.clip_id, frames, plan.audio_spec)
            if adec.returncode != 0 or adec.stdout != expected_pcm:
                raise FixtureBuildError(
                    "E_FIXTURE_B03_AUDIO_VERIFY_FAILED",
                    f"Clip {clip.clip_id} decoded PCM audio did not match expected pulse waveform",
                )

        os.replace(tmp_final, out_path)
    finally:
        for p in (tmp_pre, tmp_final, tmp_audio, tmp_filter):
            p.unlink(missing_ok=True)

    return {
        "clip_id": clip.clip_id,
        "frames": frames,
        "width": w,
        "height": h,
        "pixel_format": clip.pixel_format,
        "sample_rate": clip.sample_rate,
        "timing_mode": plan.timing_mode,
        "local_pts_ticks": local_pts,
        "vfr_durations_ticks": list(clip.vfr_durations_ticks),
        "expected_end_ticks": expected_end_ticks,
        "filename": clip.filename,
        "media_path": str(out_path.resolve()),
        "sha256": sha256_file(out_path),
        "file_size_bytes": out_path.stat().st_size,
    }


def build_b03_fixture(
    plan: B03ScenarioPlan,
    *,
    output_dir: Path,
    manifests_dir: Path,
) -> dict[str, Any]:
    """Generate all clips for a B03 plan, verify each independently, and write per-clip + bundle manifests."""
    ffmpeg_path = _require_tool("ffmpeg")
    ffprobe_path = _require_tool("ffprobe")

    out_root = (Path(output_dir) / plan.fixture_id).resolve()
    out_root.mkdir(parents=True, exist_ok=True)
    manifests_dir = Path(manifests_dir).resolve()
    manifests_dir.mkdir(parents=True, exist_ok=True)

    bundle_manifest_path = (manifests_dir / f"{plan.fixture_id}.manifest.json").resolve()
    clips_info: dict[int, dict[str, Any]] = {}
    clips_stored: list[dict[str, Any]] = []

    for clip in plan.clips:
        clip_path = (out_root / clip.filename).resolve()
        info = _build_single_b03_clip(
            ffmpeg_path=ffmpeg_path,
            ffprobe_path=ffprobe_path,
            plan=plan,
            clip=clip,
            out_path=clip_path,
        )
        # Write individual per-clip manifest
        clip_manifest_path = (manifests_dir / f"{plan.fixture_id}.clip_{clip.clip_id:02d}.manifest.json").resolve()
        stored = dict(info)
        try:
            stored["media_path"] = os.path.relpath(clip_path, manifests_dir)
        except ValueError:
            stored["media_path"] = str(clip_path)
        _atomic_write_text(clip_manifest_path, json.dumps(stored, indent=2, ensure_ascii=False) + "\n")

        clips_info[clip.clip_id] = info
        clips_stored.append(stored)

    # Compute BOTH order-sensitive bundle_sha256 AND order-independent source_set_hash (VEB_R1_B01_B03 §3)
    ordered_entries = [
        {"order_index": idx, "clip_id": cid, "sha256": clips_info[cid]["sha256"]}
        for idx, cid in enumerate(plan.concat_op.order)
    ]
    bundle_sha256 = hashlib.sha256(canonical_plan_bytes({"ordered_inputs": ordered_entries})).hexdigest()

    # Source-set hash depends on underlying clip content (clip_id + frames + timing + audio) independent of concat order
    unique_clip_identities = sorted(
        (c.clip_id, c.frames, plan.timing_mode, list(c.vfr_durations_ticks), plan.output.audio)
        for c in plan.clips
    )
    source_set_hash = hashlib.sha256(
        canonical_plan_bytes({"source_clips": unique_clip_identities})
    ).hexdigest()

    bundle_manifest: dict[str, Any] = {
        "schema_version": "1.0",
        "scenario_kind": "b03",
        "fixture_id": plan.fixture_id,
        "project_id": plan.project_id,
        "seed": plan.seed,
        "timing_mode": plan.timing_mode,
        "audio": plan.output.audio,
        "order": list(plan.concat_op.order),
        "bundle_sha256": bundle_sha256,
        "sha256": bundle_sha256,
        "source_set_hash": source_set_hash,
        "lineage_group": f"b03-source-set:{source_set_hash[:16]}",
        "verified_frames": plan.expect.total_frames,
        "verified_pts_max_delta_ticks": 0,
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "clips": clips_stored,
        "generator": {
            "tool": "veb.fixtures.b03",
            "ffmpeg": _tool_version_line(ffmpeg_path),
            "ffprobe": _tool_version_line(ffprobe_path),
        },
    }
    _atomic_write_text(bundle_manifest_path, json.dumps(bundle_manifest, indent=2, ensure_ascii=False) + "\n")

    # Return resolved paths copy for callers
    ret = dict(bundle_manifest)
    ret["clips"] = [clips_info[c.clip_id] for c in plan.clips]
    ret["ordered_media_paths"] = [clips_info[cid]["media_path"] for cid in plan.concat_op.order]
    return ret


def verify_b03_bundle_manifest(
    plan: B03ScenarioPlan,
    *,
    manifests_dir: Path,
) -> dict[str, Any]:
    """Verify B03 bundle manifest, every clip's SHA-256 on disk, and order-sensitive bundle_sha256."""
    mpath = Path(manifests_dir) / f"{plan.fixture_id}.manifest.json"
    if not mpath.is_file():
        raise FixtureBuildError("E_FIXTURE_MANIFEST_MISSING", f"B03 bundle manifest not found: {mpath}")
    try:
        data = json.loads(mpath.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise FixtureBuildError("E_FIXTURE_MANIFEST_INVALID", f"Invalid B03 manifest {mpath}: {exc}") from exc

    clip_by_id: dict[int, dict[str, Any]] = {}
    for entry in data.get("clips", []):
        cid = int(entry["clip_id"])
        raw_p = Path(entry["media_path"])
        media_p = raw_p if raw_p.is_absolute() else (mpath.parent / raw_p).resolve()
        if not media_p.is_file():
            raise FixtureBuildError(
                "E_FIXTURE_MEDIA_MISSING",
                f"B03 clip {cid} media file missing: {media_p}",
            )
        actual_sha = sha256_file(media_p)
        if actual_sha != entry.get("sha256"):
            raise FixtureBuildError(
                "E_FIXTURE_HASH_MISMATCH",
                f"B03 clip {cid} SHA-256 mismatch: expected {entry.get('sha256')}, observed {actual_sha}",
            )
        resolved = dict(entry)
        resolved["media_path"] = str(media_p)
        clip_by_id[cid] = resolved

    ordered_paths: list[str] = []
    ordered_entries: list[dict[str, Any]] = []
    for idx, cid in enumerate(plan.concat_op.order):
        if cid not in clip_by_id:
            raise FixtureBuildError("E_FIXTURE_CLIP_MISSING", f"Clip {cid} missing from B03 bundle manifest")
        ordered_paths.append(clip_by_id[cid]["media_path"])
        ordered_entries.append({"order_index": idx, "clip_id": cid, "sha256": clip_by_id[cid]["sha256"]})

    recomputed_bundle = hashlib.sha256(canonical_plan_bytes({"ordered_inputs": ordered_entries})).hexdigest()
    if data.get("bundle_sha256") and data["bundle_sha256"] != recomputed_bundle:
        raise FixtureBuildError(
            "E_FIXTURE_BUNDLE_HASH_MISMATCH",
            f"B03 bundle_sha256 mismatch: expected {data['bundle_sha256']}, recomputed {recomputed_bundle}",
        )

    out = dict(data)
    out["bundle_sha256"] = recomputed_bundle
    out["ordered_media_paths"] = ordered_paths
    out["clips_by_id"] = clip_by_id
    return out

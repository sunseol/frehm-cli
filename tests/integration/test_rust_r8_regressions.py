"""R8 regression tests guarding B09 CPU, B01 BT.601->BT.709 quality/0-LSB, and B08 move/restore integrity.

Binary resolution rules:
- Candidate binary: `FREHM_RUST_BIN` env var first (fails explicitly if set to a missing path),
  otherwise `REPO_ROOT / "rust" / "target" / "release" / "frehm"` (matching all other Rust
  integration tests and clean `git archive` builds; never defaults to `.venv/bin/frehm`).
- Optional R7 reference binary: `FREHM_R7_REF_BIN` env var first (fails explicitly if set to
  a missing path), otherwise the local preserved macOS R7 Review2 archive if present.
- Self-comparison is explicitly forbidden (fails if candidate SHA-256 == reference SHA-256).
- All standalone quality, metadata, lossless/preview, and corruption-recovery assertions run
  unconditionally even when no R7 reference binary is present (e.g. clean git archive / Linux CI);
  only cross-binary R7 parity is skipped with an explicit warning when R7 ref is absent.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import subprocess
import warnings
from pathlib import Path

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CANDIDATE_BIN = REPO_ROOT / "rust" / "target" / "release" / "frehm"
DEFAULT_R7_REF_BIN = (
    REPO_ROOT
    / "runs"
    / "optimization"
    / "20261220-r7-review2"
    / "packages"
    / "frehm-macos-arm64"
)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _target_bin() -> Path:
    env_bin = os.environ.get("FREHM_RUST_BIN")
    if env_bin is not None:
        p = Path(env_bin).expanduser().resolve()
        assert p.is_file(), f"FREHM_RUST_BIN does not exist: {p}"
        return p
    p = DEFAULT_CANDIDATE_BIN.resolve()
    assert p.is_file(), (
        f"Default candidate binary not found at {p}. "
        "Build `cargo build --manifest-path rust/Cargo.toml --release --workspace` "
        "or set FREHM_RUST_BIN explicitly."
    )
    return p


def _r7_ref_bin(cand: Path) -> Path | None:
    env_ref = os.environ.get("FREHM_R7_REF_BIN")
    if env_ref is not None:
        ref = Path(env_ref).expanduser().resolve()
        assert ref.is_file(), f"FREHM_R7_REF_BIN does not exist: {ref}"
    elif DEFAULT_R7_REF_BIN.is_file():
        ref = DEFAULT_R7_REF_BIN.resolve()
    else:
        return None

    cand_sha = _sha256_file(cand)
    ref_sha = _sha256_file(ref)
    assert cand_sha != ref_sha, (
        f"Self-comparison detected: candidate ({cand}) and R7 reference ({ref}) "
        f"share identical SHA-256 ({cand_sha}). Set FREHM_RUST_BIN and FREHM_R7_REF_BIN "
        "to distinct binaries."
    )
    return ref


def _run(cmd: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env.pop("VIRTUAL_ENV", None)
    res = subprocess.run(cmd, cwd=str(cwd) if cwd else None, text=True, capture_output=True, env=env)
    assert res.returncode == 0, f"Command failed ({res.returncode}): {cmd}\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    return res


def _decode_yuv420p(media_path: Path) -> bytes:
    p = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(media_path), "-map", "0:v:0", "-f", "rawvideo", "-pix_fmt", "yuv420p", "-"],
        capture_output=True,
        check=True,
    )
    return p.stdout


def _decode_rgb24(media_path: Path) -> np.ndarray:
    p = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(media_path), "-map", "0:v:0", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        capture_output=True,
        check=True,
    )
    return np.frombuffer(p.stdout, dtype=np.uint8)


def _psnr_mae(a: np.ndarray, b: np.ndarray) -> tuple[float, float]:
    assert a.size == b.size and a.size > 0
    diff = np.abs(a.astype(np.int32) - b.astype(np.int32))
    mse = float(np.mean(diff.astype(np.float64) ** 2))
    psnr = 99.0 if mse < 1e-12 else 10.0 * math.log10((255.0 ** 2) / mse)
    return psnr, float(diff.mean())


def _probe_video_stream(path: Path) -> dict:
    p = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_streams", "-of", "json", str(path)],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(p.stdout)["streams"][0]


def test_r8_b09_cpu_rot90_odd_crop_quality_and_lossless_preview_parity(tmp_path: Path) -> None:
    """Guard B09 CPU spatial path: rot90 + odd crop + subtitle + standalone & R7 lossless/preview parity."""
    cand = _target_bin()
    ref_bin = _r7_ref_bin(cand)

    src = tmp_path / "src_720p.mkv"
    _run(
        [
            "ffmpeg", "-v", "error", "-y",
            "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30:duration=0.4",
            "-c:v", "ffv1", "-level", "3", "-pix_fmt", "yuv420p",
            "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709", "-color_range", "tv",
            str(src),
        ]
    )

    proj = tmp_path / "b09_guard.json"
    _run([str(cand), "init", str(proj), "--project-id", "r8-b09-guard", "--width", "480", "--height", "270", "--fps", "30/1"])
    _run(
        [
            str(cand), "edit", str(proj), "--expected-revision", "0",
            "--commands", json.dumps([
                {"op": "add_asset", "id": "vsrc", "kind": "video", "path": str(src)},
                {"op": "add_track", "id": "v0", "kind": "video", "z_index": 0},
                {"op": "add_track", "id": "t0", "kind": "subtitle", "z_index": 5},
                {
                    "op": "add_clip",
                    "track_id": "v0",
                    "clip": {
                        "id": "c0",
                        "asset_id": "vsrc",
                        "timeline_start": 0,
                        "duration": 10,
                        "source_in": 0,
                        "source_out": 10,
                        "transform": {
                            "rotation_deg": 90,
                            "crop": [11, 13, 697, 1253],
                            "resize_mode": "exact",
                        },
                    },
                },
                {
                    "op": "add_subtitle",
                    "track_id": "t0",
                    "clip": {
                        "id": "sub0",
                        "text": "R8 B09 가드",
                        "timeline_start": 0,
                        "duration": 10,
                        "x": 240,
                        "y": 230,
                        "anchor": "center",
                        "align": "center",
                        "font_size": 24,
                    },
                },
            ]),
        ]
    )

    # 1) Mandatory standalone validation (runs in clean archive & Linux CI even without R7 ref)
    out_cand = tmp_path / "cand_lossy.mp4"
    res_c = json.loads(
        _run([str(cand), "render", str(proj), "--output", str(out_cand), "--no-cache", "--backend", "cpu", "--preset", "fast", "--crf", "18"]).stdout
    )
    assert res_c["ok"] is True and res_c["backend_used"] == "rust_cpu" and res_c["frames_rendered"] == 10
    st = _probe_video_stream(out_cand)
    assert st["width"] == 480 and st["height"] == 270 and st["pix_fmt"] == "yuv420p"
    assert st.get("color_space") == "bt709" and st.get("color_range") == "tv"

    ll_c = tmp_path / "cand_ll.mkv"
    res_ll = json.loads(
        _run([str(cand), "render", str(proj), "--output", str(ll_c), "--no-cache", "--backend", "cpu", "--lossless"]).stdout
    )
    assert res_ll["ok"] is True and res_ll["frames_rendered"] == 10
    st_ll = _probe_video_stream(ll_c)
    assert st_ll["width"] == 480 and st_ll["height"] == 270

    rgb_lossy = _decode_rgb24(out_cand)
    rgb_ll = _decode_rgb24(ll_c)
    assert rgb_lossy.size == 10 * 480 * 270 * 3
    assert float(rgb_lossy.std()) > 20.0, "Rendered B09 output must not be blank/constant"

    # Compare lossy BT.709 TV yuv420p against lossless converted to the same BT.709 TV yuv420p domain
    yuv_lossy = np.frombuffer(_decode_yuv420p(out_cand), dtype=np.uint8)
    yuv_ll = np.frombuffer(
        subprocess.run(
            [
                "ffmpeg", "-v", "error", "-i", str(ll_c), "-map", "0:v:0",
                "-vf", "scale=out_color_matrix=bt709:out_range=tv",
                "-f", "rawvideo", "-pix_fmt", "yuv420p", "-",
            ],
            capture_output=True,
            check=True,
        ).stdout,
        dtype=np.uint8,
    )
    psnr_vs_ll, mae_vs_ll = _psnr_mae(yuv_lossy, yuv_ll)
    assert psnr_vs_ll >= 30.0, f"B09 CPU CRF18 quality vs own lossless (BT.709 yuv420p) too low: PSNR={psnr_vs_ll:.2f} dB (MAE={mae_vs_ll:.3f})"

    # Preview PNG (4:4:4 RGB) must match lossless FFV1 (bgr0 4:4:4 RGB) frame 3 with 0-LSB exactness
    pv_c = tmp_path / "cand_prev.png"
    res_pv = json.loads(_run([str(cand), "preview", str(proj), "--frame", "3", "--scale", "1.0", "--output", str(pv_c)]).stdout)
    assert res_pv["ok"] is True and pv_c.is_file() and pv_c.stat().st_size > 1000
    pv_rgb = _decode_rgb24(pv_c)
    fbytes = 480 * 270 * 3
    ll_f3_rgb = rgb_ll[3 * fbytes : 4 * fbytes]
    assert np.array_equal(pv_rgb, ll_f3_rgb), "Preview PNG frame 3 must match lossless FFV1 frame 3 with 0-LSB exactness"

    # 2) Cross-binary R7 parity (mandatory whenever R7 ref is available / specified via FREHM_R7_REF_BIN)
    if ref_bin is None:
        warnings.warn(
            "R7 cross-binary parity skipped in test_r8_b09_cpu (standalone checks passed; "
            "set FREHM_R7_REF_BIN for official cross-binary verification).",
            UserWarning,
            stacklevel=1,
        )
        return

    out_ref = tmp_path / "ref_lossy.mp4"
    _run([str(ref_bin), "render", str(proj), "--output", str(out_ref), "--no-cache", "--backend", "cpu", "--preset", "fast", "--crf", "18"])
    raw_c = _decode_yuv420p(out_cand)
    raw_r = _decode_yuv420p(out_ref)
    assert len(raw_c) == len(raw_r) and len(raw_c) > 0
    mae = float(np.abs(np.frombuffer(raw_c, np.uint8).astype(np.int32) - np.frombuffer(raw_r, np.uint8).astype(np.int32)).mean())
    assert mae <= 0.5, f"B09 CPU lossy drifted too far from R7: MAE={mae:.4f}"
    size_ratio = out_cand.stat().st_size / out_ref.stat().st_size
    assert 0.97 <= size_ratio <= 1.03, f"B09 CPU output size ratio drift: {size_ratio:.4f}"

    ll_r = tmp_path / "ref_ll.mkv"
    _run([str(ref_bin), "render", str(proj), "--output", str(ll_r), "--no-cache", "--backend", "cpu", "--lossless"])
    assert _decode_yuv420p(ll_c) == _decode_yuv420p(ll_r), "Lossless FFV1 must match R7 0-LSB"

    pv_r = tmp_path / "ref_prev.png"
    _run([str(ref_bin), "preview", str(proj), "--frame", "3", "--scale", "1.0", "--output", str(pv_r)])
    assert pv_c.read_bytes() == pv_r.read_bytes(), "Preview PNG must match R7 0-LSB"


def test_r8_b01_hd_bt601_to_bt709_all_frames_0lsb_vs_r7(tmp_path: Path) -> None:
    """Guard B01 HD uncached path: 30f BT.601/unspecified FFV1 -> H.264 fast CRF18 quality, tags & R7 0-LSB."""
    cand = _target_bin()
    ref_bin = _r7_ref_bin(cand)

    src = tmp_path / "b01_src.mkv"
    _run(
        [
            "ffmpeg", "-v", "error", "-y",
            "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30:duration=1.0",
            "-c:v", "ffv1", "-level", "3", "-pix_fmt", "yuv420p",
            str(src),
        ]
    )
    proj = tmp_path / "b01_guard.json"
    _run([str(cand), "init", str(proj), "--project-id", "r8-b01-guard", "--width", "1280", "--height", "720", "--fps", "30/1"])
    _run(
        [
            str(cand), "edit", str(proj), "--expected-revision", "0",
            "--commands", json.dumps([
                {"op": "add_asset", "id": "vsrc", "kind": "video", "path": str(src)},
                {"op": "add_track", "id": "v0", "kind": "video", "z_index": 0},
                {"op": "add_clip", "track_id": "v0", "clip": {"id": "c0", "asset_id": "vsrc", "timeline_start": 0, "duration": 30, "source_in": 0, "source_out": 30}},
            ]),
        ]
    )

    # 1) Mandatory standalone validation (metadata, frame count, and source-vs-output RGB fidelity)
    out_c = tmp_path / "b01_cand.mp4"
    res = json.loads(_run([str(cand), "render", str(proj), "--output", str(out_c), "--no-cache", "--preset", "fast", "--crf", "18"]).stdout)
    assert res["ok"] is True and res["frames_rendered"] == 30
    st = _probe_video_stream(out_c)
    assert st["width"] == 1280 and st["height"] == 720 and st["pix_fmt"] == "yuv420p"
    assert (
        st.get("color_space") == "bt709"
        and st.get("color_primaries") == "bt709"
        and st.get("color_transfer") == "bt709"
        and st.get("color_range") == "tv"
    )
    src_rgb = _decode_rgb24(src)
    cand_rgb = _decode_rgb24(out_c)
    psnr_src, mae_src = _psnr_mae(cand_rgb, src_rgb)
    assert psnr_src >= 38.0 and mae_src <= 2.5, (
        f"B01 HD standalone source fidelity failed: PSNR={psnr_src:.2f} dB, MAE={mae_src:.4f}"
    )

    # 2) Cross-binary R7 0-LSB parity
    if ref_bin is None:
        warnings.warn(
            "R7 cross-binary parity skipped in test_r8_b01_hd (standalone source fidelity passed; "
            "set FREHM_R7_REF_BIN for official cross-binary verification).",
            UserWarning,
            stacklevel=1,
        )
        return

    out_r = tmp_path / "b01_ref.mp4"
    _run([str(ref_bin), "render", str(proj), "--output", str(out_r), "--no-cache", "--preset", "fast", "--crf", "18"])
    assert _decode_yuv420p(out_c) == _decode_yuv420p(out_r), "B01 HD BT.601->BT.709 must match R7 0-LSB on all frames"


def test_r8_b08_move_restore_and_1bit_corruption_recovery(tmp_path: Path) -> None:
    """Guard B08 partial cache move (5/6), restore (6/6), SHA-256 verification, and 1-bit corruption rebuild."""
    cand = _target_bin()
    src = tmp_path / "bg.mkv"
    _run(
        [
            "ffmpeg", "-v", "error", "-y",
            "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30:duration=6.0",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18", "-pix_fmt", "yuv420p",
            str(src),
        ]
    )
    proj = tmp_path / "b08_guard.json"
    _run([str(cand), "init", str(proj), "--project-id", "r8-b08-guard", "--width", "640", "--height", "360", "--fps", "30/1"])
    _run(
        [
            str(cand), "edit", str(proj), "--expected-revision", "0",
            "--commands", json.dumps([
                {"op": "add_asset", "id": "bg", "kind": "video", "path": str(src)},
                {"op": "add_track", "id": "v0", "kind": "video", "z_index": 0},
                {"op": "add_track", "id": "t0", "kind": "subtitle", "z_index": 2},
                {"op": "add_clip", "track_id": "v0", "clip": {"id": "bg_c", "asset_id": "bg", "timeline_start": 0, "duration": 180, "source_in": 0, "source_out": 180}},
                {"op": "add_subtitle", "track_id": "t0", "clip": {"id": "s1", "text": "B08 이동 가드", "timeline_start": 30, "duration": 30, "x": 200, "y": 150, "anchor": "center", "align": "center", "font_size": 24}},
            ]),
        ]
    )

    cdir = tmp_path / ".cache"
    out_base = tmp_path / "base.mp4"
    r0 = json.loads(_run([str(cand), "render", str(proj), "--output", str(out_base), "--cache-dir", str(cdir), "--chunk-frames", "30", "--preset", "medium", "--crf", "23"]).stdout)
    assert r0["ok"] is True and r0["chunks_rendered"] == 6
    base_yuv = _decode_yuv420p(out_base)
    base_yuv_sha = hashlib.sha256(base_yuv).hexdigest()

    # Move clip in chunk 1 -> 5/6 reused, 1 rendered, pixels actually changed
    _run([str(cand), "edit", str(proj), "--expected-revision", "1", "--commands", json.dumps([{"op": "move_clip", "clip_id": "s1", "dx": 40, "dy": 20}])])
    out_mv = tmp_path / "mv.mp4"
    r_mv = json.loads(_run([str(cand), "render", str(proj), "--output", str(out_mv), "--cache-dir", str(cdir), "--chunk-frames", "30", "--preset", "medium", "--crf", "23"]).stdout)
    assert r_mv["ok"] is True and r_mv["chunks_reused"] == 5 and r_mv["chunks_rendered"] == 1
    assert hashlib.sha256(_decode_yuv420p(out_mv)).hexdigest() != base_yuv_sha, "Moved output must differ from baseline"

    # Restore clip -> 6/6 reused and 0-LSB match with base
    _run([str(cand), "edit", str(proj), "--expected-revision", "2", "--commands", json.dumps([{"op": "move_clip", "clip_id": "s1", "dx": -40, "dy": -20}])])
    out_rs = tmp_path / "rs.mp4"
    r_rs = json.loads(_run([str(cand), "render", str(proj), "--output", str(out_rs), "--cache-dir", str(cdir), "--chunk-frames", "30", "--preset", "medium", "--crf", "23"]).stdout)
    assert r_rs["ok"] is True and r_rs["chunks_reused"] == 6 and r_rs["chunks_rendered"] == 0
    assert hashlib.sha256(_decode_yuv420p(out_rs)).hexdigest() == base_yuv_sha

    # 1-bit corruption in a cached chunk -> quarantine & rebuild -> 0-LSB match
    chunk_mp4s = sorted(cdir.glob("chunk_0002_*.mp4"))
    assert chunk_mp4s, "Expected chunk_0002 mp4 in cache"
    target_chunk = chunk_mp4s[0]
    raw = bytearray(target_chunk.read_bytes())
    raw[len(raw) // 2] ^= 0x01
    target_chunk.write_bytes(bytes(raw))

    out_rec = tmp_path / "rec.mp4"
    r_rec = json.loads(_run([str(cand), "render", str(proj), "--output", str(out_rec), "--cache-dir", str(cdir), "--chunk-frames", "30", "--preset", "medium", "--crf", "23"]).stdout)
    assert r_rec["ok"] is True and r_rec["corrupt_chunks_rebuilt"] == 1 and r_rec["chunks_reused"] == 5 and r_rec["chunks_rendered"] == 1
    assert hashlib.sha256(_decode_yuv420p(out_rec)).hexdigest() == base_yuv_sha

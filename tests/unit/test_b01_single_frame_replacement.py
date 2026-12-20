"""Independent regression tests for B01 single-frame replacement detection (no hardcoded index/coords)."""

from __future__ import annotations

import copy
import subprocess
from pathlib import Path

import pytest

from veb.contracts.b01 import validate_b01_plan, validate_b01_plan_file
from veb.fixtures.b01 import build_b01_fixture
from veb.validators.b01 import validate_b01_output


def _make_mini_b01_plan(profile: str = "composite_sd", frames: int = 40, include_markers: bool = False):
    base = validate_b01_plan_file(Path("plans/b01.json"))
    raw = copy.deepcopy(base.raw)
    raw["id"] = f"B01_SFR_{profile.upper()}_{frames}"
    raw["fixture_id"] = f"b01-sfr-{profile}-{frames}-{'m' if include_markers else 'nm'}"
    raw["input"]["width"] = 320
    raw["input"]["height"] = 180
    raw["input"]["frames"] = frames
    raw["input"]["profile"] = profile
    raw["input"]["include_structural_markers"] = include_markers
    raw["expect"]["count"] = frames
    return validate_b01_plan(raw)


def _decode_raw_yuv420p(media: Path) -> bytes:
    return subprocess.check_output(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", str(media), "-pix_fmt", "yuv420p", "-f", "rawvideo", "-"]
    )


def _encode_raw_yuv420p(raw: bytes, width: int, height: int, out_mp4: Path, *, crf: int = 23) -> None:
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-y",
            "-v",
            "error",
            "-f",
            "rawvideo",
            "-s",
            f"{width}x{height}",
            "-pix_fmt",
            "yuv420p",
            "-r",
            "30",
            "-i",
            "-",
            "-vf",
            "setsar=1,setparams=range=limited:color_primaries=bt709:color_trc=bt709:colorspace=bt709",
            "-fps_mode",
            "passthrough",
            "-c:v",
            "libx264",
            "-preset",
            "medium",
            "-crf",
            str(crf),
            "-threads",
            "4",
            "-g",
            "60",
            "-bf",
            "2",
            "-pix_fmt",
            "yuv420p",
            "-color_primaries",
            "bt709",
            "-color_trc",
            "bt709",
            "-colorspace",
            "bt709",
            "-color_range",
            "tv",
            "-an",
            str(out_mp4),
        ],
        input=raw,
        check=True,
    )


def _encode_lossless_ffv1(raw: bytes, width: int, height: int, out_mkv: Path) -> None:
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-y",
            "-v",
            "error",
            "-f",
            "rawvideo",
            "-s",
            f"{width}x{height}",
            "-pix_fmt",
            "yuv420p",
            "-r",
            "30",
            "-i",
            "-",
            "-vf",
            "setsar=1:1,setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv",
            "-c:v",
            "ffv1",
            "-level",
            "3",
            "-g",
            "1",
            "-pix_fmt",
            "yuv420p",
            "-color_primaries",
            "bt709",
            "-color_trc",
            "bt709",
            "-colorspace",
            "bt709",
            "-color_range",
            "tv",
            "-an",
            str(out_mkv),
        ],
        input=raw,
        check=True,
    )


def _replace_frame(raw: bytes, frame_size: int, dst_idx: int, src_idx: int) -> bytes:
    return (
        raw[: dst_idx * frame_size]
        + raw[src_idx * frame_size : (src_idx + 1) * frame_size]
        + raw[(dst_idx + 1) * frame_size :]
    )


class TestB01SingleFrameReplacement:
    def test_previous_and_next_frame_replacement_at_arbitrary_indices_detected(self, tmp_path: Path) -> None:
        plan = _make_mini_b01_plan("composite_sd", frames=40, include_markers=False)
        manifest = build_b01_fixture(plan, output_dir=tmp_path / "f", manifests_dir=tmp_path / "m")
        src_mkv = Path(manifest["media_path"])
        raw = _decode_raw_yuv420p(src_mkv)
        fs = 320 * 180 * 3 // 2

        # Clean baseline passes
        clean_mp4 = tmp_path / "clean.mp4"
        _encode_raw_yuv420p(raw, 320, 180, clean_mp4, crf=23)
        rep_clean = validate_b01_output(
            plan, clean_mp4, reference_media=src_mkv, source_manifest=manifest, work_dir=tmp_path / "v_clean", measure_vmaf=False
        )
        assert rep_clean.passed, rep_clean.error_codes

        # 1) Previous-frame replacement at arbitrary index 17 (17 <- 16)
        prev_mp4 = tmp_path / "prev_17.mp4"
        _encode_raw_yuv420p(_replace_frame(raw, fs, 17, 16), 320, 180, prev_mp4, crf=23)
        rep_prev = validate_b01_output(
            plan, prev_mp4, reference_media=src_mkv, source_manifest=manifest, work_dir=tmp_path / "v_prev", measure_vmaf=False
        )
        assert not rep_prev.passed
        assert "FAIL_SINGLE_FRAME_REPLACEMENT" in rep_prev.error_codes
        sfr = next(e for e in rep_prev.stream_errors if e.get("code") == "FAIL_SINGLE_FRAME_REPLACEMENT")
        assert sfr["first_frame_index"] == 17
        assert sfr["direction"] == "previous_frame"
        assert sfr["ref_neighbor_mae"] > 0
        assert sfr["err_neighbor_mae"] < sfr["err_curr_mae"]

        # 2) Next-frame replacement at arbitrary index 24 (24 <- 25)
        next_mp4 = tmp_path / "next_24.mp4"
        _encode_raw_yuv420p(_replace_frame(raw, fs, 24, 25), 320, 180, next_mp4, crf=23)
        rep_next = validate_b01_output(
            plan, next_mp4, reference_media=src_mkv, source_manifest=manifest, work_dir=tmp_path / "v_next", measure_vmaf=False
        )
        assert not rep_next.passed
        assert "FAIL_SINGLE_FRAME_REPLACEMENT" in rep_next.error_codes
        sfr_next = next(e for e in rep_next.stream_errors if e.get("code") == "FAIL_SINGLE_FRAME_REPLACEMENT")
        assert sfr_next["first_frame_index"] == 24
        assert sfr_next["direction"] == "next_frame"

    @pytest.mark.parametrize("crf", [14, 23, 30, 38])
    def test_across_crf_levels_clean_passes_and_single_replacement_fails(self, tmp_path: Path, crf: int) -> None:
        plan = _make_mini_b01_plan("composite_sd", frames=30, include_markers=False)
        manifest = build_b01_fixture(plan, output_dir=tmp_path / "f", manifests_dir=tmp_path / "m")
        src_mkv = Path(manifest["media_path"])
        raw = _decode_raw_yuv420p(src_mkv)
        fs = 320 * 180 * 3 // 2

        clean_mp4 = tmp_path / f"clean_crf{crf}.mp4"
        _encode_raw_yuv420p(raw, 320, 180, clean_mp4, crf=crf)
        rep_clean = validate_b01_output(
            plan, clean_mp4, reference_media=src_mkv, source_manifest=manifest, work_dir=tmp_path / f"vc_{crf}", measure_vmaf=False
        )
        assert rep_clean.passed, f"Clean CRF={crf} falsely failed: {rep_clean.error_codes} {rep_clean.stream_errors}"

        bad_mp4 = tmp_path / f"bad_crf{crf}.mp4"
        _encode_raw_yuv420p(_replace_frame(raw, fs, 12, 11), 320, 180, bad_mp4, crf=crf)
        rep_bad = validate_b01_output(
            plan, bad_mp4, reference_media=src_mkv, source_manifest=manifest, work_dir=tmp_path / f"vb_{crf}", measure_vmaf=False
        )
        assert not rep_bad.passed, f"CRF={crf} single replacement missed"
        assert "FAIL_SINGLE_FRAME_REPLACEMENT" in rep_bad.error_codes

    def test_static_scene_and_genuinely_repeated_source_frames_do_not_false_positive(self, tmp_path: Path) -> None:
        plan = _make_mini_b01_plan("composite_sd", frames=30, include_markers=False)
        w, h = 320, 180
        y_sz = w * h
        uv_sz = (w // 2) * (h // 2)
        fs = y_sz + 2 * uv_sz

        # 1) Completely static scene (bright gradient frame repeated 30 times in the SOURCE itself)
        static_y = bytearray(y_sz)
        for yy in range(h):
            val = 30 + (yy * 180) // h
            static_y[yy * w : (yy + 1) * w] = bytes([val]) * w
        static_frame = bytes(static_y) + bytes([128] * (2 * uv_sz))
        static_raw = static_frame * 30
        static_src = tmp_path / "static_src.mkv"
        static_out = tmp_path / "static_out.mp4"
        _encode_lossless_ffv1(static_raw, w, h, static_src)
        _encode_raw_yuv420p(static_raw, w, h, static_out, crf=23)
        rep_static = validate_b01_output(
            plan, static_out, reference_media=static_src, source_manifest=None, work_dir=tmp_path / "v_static", measure_vmaf=False
        )
        assert rep_static.passed, f"Static scene false positive: {rep_static.error_codes} {rep_static.stream_errors}"

        # 2) Dynamic source where the SOURCE ITSELF genuinely repeats frames 10..12 (e.g. 2:2 pulldown / intentional hold)
        manifest = build_b01_fixture(plan, output_dir=tmp_path / "f", manifests_dir=tmp_path / "m")
        base_raw = _decode_raw_yuv420p(Path(manifest["media_path"]))
        held_raw = _replace_frame(base_raw, fs, 11, 10)
        held_raw = _replace_frame(held_raw, fs, 12, 10)
        held_src = tmp_path / "held_src.mkv"
        held_out = tmp_path / "held_out.mp4"
        _encode_lossless_ffv1(held_raw, w, h, held_src)
        _encode_raw_yuv420p(held_raw, w, h, held_out, crf=23)
        rep_held = validate_b01_output(
            plan, held_out, reference_media=held_src, source_manifest=None, work_dir=tmp_path / "v_held", measure_vmaf=False
        )
        assert rep_held.passed, f"Genuine source repeat false positive: {rep_held.error_codes} {rep_held.stream_errors}"

    def test_marker_and_non_marker_localized_motion_replacement_detected(self, tmp_path: Path) -> None:
        # 1) Pure non-marker moving gradient/box (completely independent of B01 fixture coordinates)
        plan = _make_mini_b01_plan("composite_sd", frames=30, include_markers=False)
        w, h = 320, 180
        y_sz = w * h
        uv_sz = (w // 2) * (h // 2)
        fs = y_sz + 2 * uv_sz
        frames_list = []
        for t in range(30):
            yb = bytearray([48] * y_sz)
            bx = 20 + t * 8
            for yy in range(60, 120):
                yb[yy * w + bx : yy * w + bx + 40] = bytes([210]) * 40
            frames_list.append(bytes(yb) + bytes([128] * (2 * uv_sz)))
        raw_non_marker = b"".join(frames_list)
        nm_src = tmp_path / "nm_src.mkv"
        nm_bad = tmp_path / "nm_bad.mp4"
        _encode_lossless_ffv1(raw_non_marker, w, h, nm_src)
        _encode_raw_yuv420p(_replace_frame(raw_non_marker, fs, 9, 8), w, h, nm_bad, crf=23)
        rep_nm = validate_b01_output(
            plan, nm_bad, reference_media=nm_src, source_manifest=None, work_dir=tmp_path / "v_nm", measure_vmaf=False
        )
        assert not rep_nm.passed
        assert "FAIL_SINGLE_FRAME_REPLACEMENT" in rep_nm.error_codes

        # 2) Structural marker-enabled B01 profile (static_detail + structural markers)
        plan_m = _make_mini_b01_plan("static_detail", frames=30, include_markers=True)
        man_m = build_b01_fixture(plan_m, output_dir=tmp_path / "fm", manifests_dir=tmp_path / "mm")
        src_m = Path(man_m["media_path"])
        raw_m = _decode_raw_yuv420p(src_m)
        bad_m = tmp_path / "marker_bad.mp4"
        _encode_raw_yuv420p(_replace_frame(raw_m, fs, 15, 14), w, h, bad_m, crf=23)
        rep_m = validate_b01_output(
            plan_m, bad_m, reference_media=src_m, source_manifest=man_m, work_dir=tmp_path / "v_m", measure_vmaf=False
        )
        assert not rep_m.passed
        assert "FAIL_SINGLE_FRAME_REPLACEMENT" in rep_m.error_codes

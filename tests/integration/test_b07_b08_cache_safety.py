"""Regression tests for B07 and B08 segment cache key content-safety and corruption/partial-write recovery."""

from __future__ import annotations

import copy
import json
import shutil
from pathlib import Path

from veb.contracts.b04 import resolve_b04_font_path, validate_b04_plan
from veb.contracts.b07 import load_b07_plan_file
from veb.contracts.b08 import load_b08_plan_file
from veb.fixtures.b04 import build_b04_fixture
from veb.fixtures.b04_font import write_rgba_png
from veb.fixtures.b05 import build_b05_fixture
from veb.mutations.b05 import _resolve_layer_png_map
from veb.scenarios.b07 import _render_plan_via_segment_cache, _segment_events_signature
from veb.scenarios.b08 import _b05_segment_signature, _render_b05_via_segment_cache
from veb.validators.b04 import validate_b04_output
from veb.validators.b05 import validate_b05_output

REPO_ROOT = Path(__file__).resolve().parents[2]
B07_PLAN_PATH = REPO_ROOT / "plans" / "b07.json"
B08_PLAN_PATH = REPO_ROOT / "plans" / "b08.json"


class TestB07CacheSafety:
    def test_b07_cache_key_changes_on_source_font_or_settings_change(self, tmp_path: Path) -> None:
        plan = load_b07_plan_file(B07_PLAN_PATH)
        b04 = plan.base_plan
        src_a = tmp_path / "src.mkv"
        src_a.write_bytes(b"source-video-bytes-version-A")
        font_orig = resolve_b04_font_path(b04.font.path)
        font_copy = tmp_path / "font_copy.json"
        shutil.copy2(font_orig, font_copy)

        sig_base = _segment_events_signature(b04, 0, 60, source_video=src_a, font_path=font_copy)

        # 1) Mutate source video bytes at SAME path -> signature MUST change
        src_a.write_bytes(b"source-video-bytes-version-B")
        sig_src_mut = _segment_events_signature(b04, 0, 60, source_video=src_a, font_path=font_copy)
        assert sig_src_mut != sig_base, "B07 cache key must change when source video bytes change"

        # Restore source bytes
        src_a.write_bytes(b"source-video-bytes-version-A")

        # 2) Mutate font bytes at SAME path -> signature MUST change
        font_copy.write_bytes(font_orig.read_bytes() + b"\n ")
        sig_font_mut = _segment_events_signature(b04, 0, 60, source_video=src_a, font_path=font_copy)
        assert sig_font_mut != sig_base, "B07 cache key must change when font file bytes change"

        # Restore font bytes
        shutil.copy2(font_orig, font_copy)

        # 3) Mutate char_spacing or color_range -> signature MUST change
        raw_sp = copy.deepcopy(b04.raw)
        raw_sp["font"]["char_spacing"] = b04.font.char_spacing + 1
        plan_sp = validate_b04_plan(raw_sp)
        sig_sp = _segment_events_signature(plan_sp, 0, 60, source_video=src_a, font_path=font_copy)
        assert sig_sp != sig_base, "B07 cache key must include font spacing/layout parameters"

        raw_th = copy.deepcopy(b04.raw)
        raw_th["ops"][0]["threads"] = 2 if b04.render_op.threads != 2 else 1
        plan_th = validate_b04_plan(raw_th)
        sig_th = _segment_events_signature(plan_th, 0, 60, source_video=src_a, font_path=font_copy)
        assert sig_th != sig_base, "B07 cache key must include encoder threads/settings"

    def test_b07_corrupted_segment_and_partial_tmp_are_detected_and_rebuilt(self, tmp_path: Path) -> None:
        plan = load_b07_plan_file(B07_PLAN_PATH)
        mf = build_b04_fixture(plan.base_plan, output_dir=tmp_path / "fx", manifests_dir=tmp_path / "mf")
        src = Path(mf["media_path"])
        ff = shutil.which("ffmpeg")
        assert ff

        cache_dir = tmp_path / "cache"
        out1 = tmp_path / "out1.mp4"
        _, _, _, reenc1, reused1 = _render_plan_via_segment_cache(
            plan.edited_plan, src, 60, cache_dir, tmp_path / "w1", out1, ff
        )
        assert reenc1 == 10 and reused1 == 0

        # Corrupt segment 0 in place (truncated garbage bytes) and drop a stray partial .tmp file
        seg0 = next(cache_dir.glob("seg_000_*.mp4"))
        seg0.write_bytes(b"corrupt-partial-mp4-data")
        stray_tmp = cache_dir / ".tmp.seg_000_stale.mp4"
        stray_tmp.write_bytes(b"incomplete")

        out2 = tmp_path / "out2.mp4"
        _, _, _, reenc2, reused2 = _render_plan_via_segment_cache(
            plan.edited_plan, src, 60, cache_dir, tmp_path / "w2", out2, ff
        )
        assert reenc2 == 1, f"Corrupted segment 0 must be re-encoded (got reenc={reenc2})"
        assert reused2 == 9
        assert not list(cache_dir.glob(".tmp.*")), "Stray .tmp.* partial writes must be cleaned up"

        rep = validate_b04_output(plan.edited_plan, out2, reference_bg_media=src)
        assert rep.passed, f"Output after corrupt-cache recovery must pass B04 validator: {rep.to_dict()}"


class TestB08CacheSafety:
    def test_b08_cache_key_changes_on_source_layer_png_or_settings_change(self, tmp_path: Path) -> None:
        plan = load_b08_plan_file(B08_PLAN_PATH)
        b05 = plan.base_plan
        mf = build_b05_fixture(b05, output_dir=tmp_path / "fx", manifests_dir=tmp_path / "mf")
        src = Path(mf["media_path"])
        layers = _resolve_layer_png_map(mf)

        # Copy source & IMG_06 PNG into mutable local paths
        mut_src = tmp_path / "bg.mkv"
        shutil.copy2(src, mut_src)
        mut_layers = {}
        for lid, p in layers.items():
            dst = tmp_path / f"{lid}.png"
            shutil.copy2(p, dst)
            mut_layers[lid] = dst

        # Segment [30, 60) contains IMG_06
        sig_base = _b05_segment_signature(b05, 30, 60, source_video=mut_src, layer_png_paths=mut_layers)

        # 1) Mutate source video bytes at SAME path -> signature MUST change
        mut_src.write_bytes(mut_src.read_bytes() + b"\x00")
        sig_src = _b05_segment_signature(b05, 30, 60, source_video=mut_src, layer_png_paths=mut_layers)
        assert sig_src != sig_base, "B08 cache key must change when source video bytes change"
        shutil.copy2(src, mut_src)

        # 2) Mutate IMG_06 PNG pixel bytes at SAME path -> signature MUST change
        img06 = next(ly for ly in b05.composite_op.layers if ly.id == "IMG_06")
        alt_rgba = bytes([10, 20, 250, 255] * (img06.width * img06.height))
        write_rgba_png(mut_layers["IMG_06"], img06.width, img06.height, alt_rgba)
        sig_layer = _b05_segment_signature(b05, 30, 60, source_video=mut_src, layer_png_paths=mut_layers)
        assert sig_layer != sig_base, "B08 cache key must change when layer PNG bytes change"

    def test_b08_corrupted_segment_and_partial_tmp_are_detected_and_rebuilt(self, tmp_path: Path) -> None:
        plan = load_b08_plan_file(B08_PLAN_PATH)
        mf = build_b05_fixture(plan.base_plan, output_dir=tmp_path / "fx", manifests_dir=tmp_path / "mf")
        src = Path(mf["media_path"])
        layers = _resolve_layer_png_map(mf)
        ff = shutil.which("ffmpeg")
        assert ff

        cache_dir = tmp_path / "cache"
        out1 = tmp_path / "out1.mp4"
        _, reenc1, reused1 = _render_b05_via_segment_cache(
            plan.base_plan, src, layers, 30, cache_dir, out1, ff
        )
        assert reenc1 == 6 and reused1 == 0

        # Corrupt segment 1 bytes AND drop a stray .tmp file
        seg1 = next(cache_dir.glob("seg_001_*.mp4"))
        seg1.write_bytes(b"bad-bytes")
        (cache_dir / ".tmp.seg_001_partial.mp4").write_bytes(b"partial")

        out2 = tmp_path / "out2.mp4"
        _, reenc2, reused2 = _render_b05_via_segment_cache(
            plan.base_plan, src, layers, 30, cache_dir, out2, ff
        )
        assert reenc2 == 1, f"Corrupted B08 segment 1 must be re-encoded (got reenc={reenc2})"
        assert reused2 == 5
        assert not list(cache_dir.glob(".tmp.*")), "Stray .tmp.* partial writes must be cleaned up"

        rep = validate_b05_output(plan.base_plan, out2)
        assert rep.passed, f"Output after B08 corrupt-cache recovery must pass B05 validator: {rep.to_dict()}"

"""Comprehensive contract, end-to-end 100-subtitle render, and M00-M13 mutation tests for B04."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest

from veb.adapters.ffmpeg import FFmpegAdapter
from veb.contracts.b04 import validate_b04_plan, validate_b04_plan_file
from veb.contracts.validator import ContractValidationError
from veb.fixtures.b04 import build_b04_fixture
from veb.mutations.b04 import _render_b04_variant, evaluate_validator_on_b04_mutations
from veb.runner.executor import RunConfig, execute_run
from veb.validators.b04 import validate_b04_output


class TestB04ContractAndFontPinning:
    def test_official_b04_plan_validates_100_korean_subtitles_and_rejects_bad_contracts(self) -> None:
        plan = validate_b04_plan_file(Path("plans/b04.json"))
        assert plan.id == "B04"
        assert len(plan.render_op.events) == 100
        assert plan.render_op.events[0].text_nfc == "가격 10,000원"

        # Tampered font SHA-256 must be rejected before engine invocation
        bad_font = copy.deepcopy(plan.raw)
        bad_font["font"]["sha256"] = "0" * 64
        with pytest.raises(ContractValidationError) as exc_info:
            validate_b04_plan(bad_font)
        assert any(i.code == "E_FONT_HASH_MISMATCH" for i in exc_info.value.issues)

        # Clipped subtitle exceeding canvas width must be rejected
        bad_clip = copy.deepcopy(plan.raw)
        bad_clip["ops"][0]["events"][0]["x"] = 620
        with pytest.raises(ContractValidationError) as exc_info:
            validate_b04_plan(bad_clip)
        assert any(i.code == "E_CONTRACT_SUBTITLE_CLIPPED" for i in exc_info.value.issues)

        # Reversed frame range must be rejected
        bad_rng = copy.deepcopy(plan.raw)
        bad_rng["ops"][0]["events"][0]["start_frame"] = 10
        bad_rng["ops"][0]["events"][0]["end_frame"] = 5
        with pytest.raises(ContractValidationError):
            validate_b04_plan(bad_rng)


class TestB04EndToEndAndMutations:
    def test_official_100_korean_subtitles_render_and_validate_end_to_end(self, tmp_path: Path) -> None:
        plan = validate_b04_plan_file(Path("plans/b04.json"))
        manifest = build_b04_fixture(plan, output_dir=tmp_path / "f", manifests_dir=tmp_path / "m")
        assert len(manifest["decoded_pixels_sha256"]) == 64
        assert manifest["font_sha256"] == plan.font.sha256

        res = execute_run(
            plan=plan,
            adapter=FFmpegAdapter(),
            manifests_dir=tmp_path / "m",
            runs_dir=tmp_path / "r",
            config=RunConfig(seed=20261240),
        )
        assert res.status == "PASS", f"B04 100-subtitle run failed: {res.reason_code} {res.reason}"
        assert res.output_path is not None and res.output_path.is_file()

        rep = validate_b04_output(plan, res.output_path, reference_bg_media=Path(manifest["media_path"]))
        assert rep.passed is True, f"B04 validator failed: {rep.error_codes} {rep.error_samples}"
        assert rep.subtitles_checked == 100
        assert rep.subtitles_passed == 100
        assert rep.subtitle_summary["mean_char_iou"] >= 0.85

    def test_b04_mutation_suite_m00_through_m13_and_position_tolerance_boundary(self, tmp_path: Path) -> None:
        # Compact 10-subtitle B04 plan (60 frames) covering price label, multi-line Hangul, and all mutations
        base = validate_b04_plan_file(Path("plans/b04.json"))
        raw = copy.deepcopy(base.raw)
        raw["id"] = "B04_MUT_TEST"
        raw["fixture_id"] = "b04-mut-test-10sub-60f"
        raw["input"]["frames"] = 60
        raw["ops"][0]["events"] = raw["ops"][0]["events"][:10]
        raw["expect"]["count"] = 60
        raw["expect"]["subtitle_count"] = 10
        plan = validate_b04_plan(raw)

        manifest = build_b04_fixture(plan, output_dir=tmp_path / "f", manifests_dir=tmp_path / "m")
        res = execute_run(
            plan=plan,
            adapter=FFmpegAdapter(),
            manifests_dir=tmp_path / "m",
            runs_dir=tmp_path / "r",
            config=RunConfig(seed=404),
        )
        assert res.status == "PASS" and res.output_path is not None

        mut = evaluate_validator_on_b04_mutations(
            plan=plan,
            golden_output_mp4=res.output_path,
            source_manifest=manifest,
            work_dir=tmp_path / "mutations",
        )
        details = [(r.mutation_id, r.outcome_category, r.observed_error_codes) for r in mut.results]
        assert mut.release_gate_passed is True, f"B04 mutation gate failed: {details}"
        assert mut.tp == 7
        assert mut.tn == 1
        assert mut.fn == 0
        assert mut.fp == 0
        assert mut.wrong_reason_count == 0
        assert mut.invalid_injection_count == 0

        # Boundary check: +1px shift (within tolerance=1px) PASSES; +3px shift FAILS with FAIL_SUBTITLE_POSITION_MISMATCH
        import shutil
        ff = shutil.which("ffmpeg")
        assert ff is not None
        bg_mkv = Path(manifest["media_path"])
        base_evs = [
            {"id": e.id, "text": e.text_nfc, "start_frame": e.start_frame, "end_frame": e.end_frame, "x": e.x, "y": e.y, "fg_rgb": list(e.fg_rgb)}
            for e in plan.render_op.events
        ]
        ev_1px = [dict(e) for e in base_evs]
        ev_1px[2]["x"] += 1
        out_1px = tmp_path / "shift_1px.mp4"
        assert _render_b04_variant(ff, plan, bg_mkv, out_1px, tmp_path / "ov_1px", events_override=ev_1px)
        rep_1px = validate_b04_output(plan, out_1px, reference_bg_media=bg_mkv)
        assert rep_1px.passed is True, f"1px shift within tolerance failed: {rep_1px.error_codes} {rep_1px.error_samples}"

        ev_3px = [dict(e) for e in base_evs]
        ev_3px[2]["x"] += 3
        out_3px = tmp_path / "shift_3px.mp4"
        assert _render_b04_variant(ff, plan, bg_mkv, out_3px, tmp_path / "ov_3px", events_override=ev_3px)
        rep_3px = validate_b04_output(plan, out_3px, reference_bg_media=bg_mkv)
        assert rep_3px.passed is False
        assert "FAIL_SUBTITLE_POSITION_MISMATCH" in rep_3px.error_codes

"""Regression tests for B05 10-layer image compositing (overlap, alpha, anchor, z-order, timing, outside preservation)."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest

from veb.adapters.ffmpeg import FFmpegAdapter
from veb.contracts.b05 import validate_b05_plan, validate_b05_plan_file
from veb.contracts.validator import ContractValidationError
from veb.fixtures.b05 import build_b05_fixture
from veb.mutations.b05 import evaluate_validator_on_b05_mutations
from veb.oracle.b05 import compute_b05_oracle
from veb.runner.executor import RunConfig, execute_run
from veb.validators.b05 import validate_b05_output


class TestB05ContractAndOracle:
    def test_official_b05_plan_validates_10_layers_anchors_alpha_and_rejects_invalid(self) -> None:
        plan = validate_b05_plan_file(Path("plans/b05.json"))
        assert plan.id == "B05"
        assert len(plan.composite_op.layers) == 10
        anchors = {ly.anchor for ly in plan.composite_op.layers}
        assert {"top_left", "center", "top_right", "bottom_left", "bottom_right"}.issubset(anchors)
        assert any(0 < ly.rgba[3] < 255 for ly in plan.composite_op.layers)

        oracle = compute_b05_oracle(plan)
        assert len(oracle.layers) == 10
        # Verify deterministic z-order ascending (tie-break by id)
        keys = [(ly.layer.z_index, ly.layer.id) for ly in oracle.layers]
        assert keys == sorted(keys)
        assert len(oracle.overlap_pairs) >= 1
        assert len(oracle.outside_boxes) >= 1

        # Reject duplicate layer ID
        dup = copy.deepcopy(plan.raw)
        dup["ops"][0]["layers"][1]["id"] = dup["ops"][0]["layers"][0]["id"]
        with pytest.raises(ContractValidationError):
            validate_b05_plan(dup)

        # Reject reversed frame range
        rev = copy.deepcopy(plan.raw)
        rev["ops"][0]["layers"][0]["start_frame"] = 50
        rev["ops"][0]["layers"][0]["end_frame"] = 10
        with pytest.raises(ContractValidationError):
            validate_b05_plan(rev)


class TestB05EndToEndAndMutations:
    def test_b05_10_layer_ffmpeg_render_passes_and_mutation_suite_passes_release_gate(self, tmp_path: Path) -> None:
        plan = validate_b05_plan_file(Path("plans/b05.json"))
        manifest = build_b05_fixture(plan, output_dir=tmp_path / "f", manifests_dir=tmp_path / "m")
        assert len(manifest["layers"]) == 10
        assert len(manifest["decoded_pixels_sha256"]) == 64

        res = execute_run(
            plan=plan,
            adapter=FFmpegAdapter(),
            manifests_dir=tmp_path / "m",
            runs_dir=tmp_path / "r",
            config=RunConfig(seed=20261250),
        )
        assert res.status == "PASS", f"B05 run failed: {res.reason_code} {res.reason}"
        assert res.output_path is not None and res.output_path.is_file()

        rep = validate_b05_output(plan, res.output_path)
        assert rep.passed is True, f"B05 validator failed: {rep.error_codes} {rep.error_samples}"
        assert rep.observed_frame_count == plan.input.frames
        assert rep.layers_checked == 10

        mut = evaluate_validator_on_b05_mutations(
            plan=plan,
            golden_output_mp4=res.output_path,
            source_manifest=manifest,
            work_dir=tmp_path / "mutations",
        )
        details = [(r.mutation_id, r.outcome_category, r.observed_error_codes) for r in mut.results]
        assert mut.release_gate_passed is True, f"B05 mutation release gate failed: {details}"
        assert mut.tp == 7
        assert mut.tn == 1
        assert mut.fn == 0
        assert mut.fp == 0
        assert mut.wrong_reason_count == 0
        assert mut.invalid_injection_count == 0

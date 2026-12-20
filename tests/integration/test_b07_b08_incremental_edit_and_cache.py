"""Integration and mutation tests for B07 (1-char subtitle edit) and B08 (10px image move & restore)."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from veb.contracts import ContractValidationError
from veb.contracts.b07 import load_b07_plan_file, validate_b07_plan
from veb.contracts.b08 import load_b08_plan_file, validate_b08_plan
from veb.fixtures.b04 import build_b04_fixture
from veb.fixtures.b05 import build_b05_fixture
from veb.mutations.b07 import run_b07_mutation_suite
from veb.mutations.b08 import run_b08_mutation_suite
from veb.scenarios.b07 import execute_b07_paths
from veb.scenarios.b08 import execute_b08_paths
from veb.validators.b07 import validate_b07_output
from veb.validators.b08 import validate_b08_output

REPO_ROOT = Path(__file__).resolve().parents[2]
B07_PLAN_PATH = REPO_ROOT / "plans" / "b07.json"
B08_PLAN_PATH = REPO_ROOT / "plans" / "b08.json"


class TestB07SubtitleSingleCharEdit:
    def test_b07_plan_contract_and_negative_rejection(self) -> None:
        plan = load_b07_plan_file(B07_PLAN_PATH)
        assert plan.id == "B07"
        assert plan.scenario_kind == "b07"
        assert plan.edit_op.target_event_id == "SUB_001"
        assert plan.edit_op.original_text != plan.edit_op.edited_text
        assert plan.edit_op.segment_frames == 60

        raw = json.loads(B07_PLAN_PATH.read_text(encoding="utf-8"))
        # Same text must be rejected
        bad_same = copy.deepcopy(raw)
        bad_same["ops"][0]["edited_text"] = bad_same["ops"][0]["original_text"]
        with pytest.raises(ContractValidationError):
            validate_b07_plan(bad_same)

        # Unknown target_event_id must be rejected
        bad_target = copy.deepcopy(raw)
        bad_target["ops"][0]["target_event_id"] = "SUB_999"
        with pytest.raises(ContractValidationError):
            validate_b07_plan(bad_target)

    def test_b07_full_vs_partial_cache_identical_contract_and_mutations(self, tmp_path: Path) -> None:
        plan = load_b07_plan_file(B07_PLAN_PATH)
        fx_dir = tmp_path / "fixtures"
        mf_dir = tmp_path / "manifests"
        manifest = build_b04_fixture(plan.base_plan, output_dir=fx_dir, manifests_dir=mf_dir)
        base_source = Path(manifest["media_path"])

        result = execute_b07_paths(
            plan=plan,
            source_video=base_source,
            work_dir=tmp_path / "b07_work",
        )
        # Both full re-render and partial-cache re-render MUST pass identical validator contract
        rep_full = validate_b07_output(
            plan,
            edited_media=result.full_edited_path,
            reference_bg_media=base_source,
            baseline_media=result.baseline_path,
        )
        assert rep_full.passed, f"B07 full re-render failed: {rep_full.to_dict()}"

        rep_partial = validate_b07_output(
            plan,
            edited_media=result.partial_edited_path,
            reference_bg_media=base_source,
            baseline_media=result.baseline_path,
        )
        assert rep_partial.passed, f"B07 partial-cache re-render failed: {rep_partial.to_dict()}"

        # Verify partial cache genuinely re-encoded fewer segments than total
        assert result.partial_segments_reencoded == 1
        assert result.total_segments == 10
        assert result.full_export_ns > 0
        assert result.partial_export_ns > 0

        # Mutation suite including M10 stale cache, preserved corruption, wrong edit text
        mut = run_b07_mutation_suite(
            plan=plan,
            source_video=base_source,
            baseline_video=result.baseline_path,
            clean_edited_video=result.full_edited_path,
            work_dir=tmp_path / "b07_mut",
        )
        assert mut.release_gate_passed, (
            f"B07 mutation gate failed: {mut.to_dict()} "
            f"cases={[(c.mutation_id, c.outcome_category, c.observed_error_codes) for c in mut.results]}"
        )
        assert mut.tp == 3
        assert mut.tn == 1
        assert mut.fn == 0
        assert mut.fp == 0
        assert mut.wrong_reason_count == 0


class TestB08ImageMoveAndRestore:
    def test_b08_plan_contract_and_negative_rejection(self) -> None:
        plan = load_b08_plan_file(B08_PLAN_PATH)
        assert plan.id == "B08"
        assert plan.scenario_kind == "b08"
        assert plan.edit_op.dx == 10
        assert plan.edit_op.dy == 0
        assert plan.edit_op.restore_after_move is True

        raw = json.loads(B08_PLAN_PATH.read_text(encoding="utf-8"))
        # Zero displacement must be rejected
        bad_zero = copy.deepcopy(raw)
        bad_zero["ops"][0]["dx"] = 0
        bad_zero["ops"][0]["dy"] = 0
        with pytest.raises(ContractValidationError):
            validate_b08_plan(bad_zero)

        # Unknown layer must be rejected
        bad_layer = copy.deepcopy(raw)
        bad_layer["ops"][0]["target_layer_id"] = "IMG_99"
        with pytest.raises(ContractValidationError):
            validate_b08_plan(bad_layer)

    def test_b08_full_vs_partial_cache_move_restore_and_mutations(self, tmp_path: Path) -> None:
        plan = load_b08_plan_file(B08_PLAN_PATH)
        fx_dir = tmp_path / "fixtures"
        mf_dir = tmp_path / "manifests"
        manifest = build_b05_fixture(plan.base_plan, output_dir=fx_dir, manifests_dir=mf_dir)
        from veb.mutations.b05 import _resolve_layer_png_map
        base_source = Path(manifest["media_path"])
        layer_paths = _resolve_layer_png_map(manifest)

        result = execute_b08_paths(
            plan=plan,
            source_video=base_source,
            layer_png_paths=layer_paths,
            work_dir=tmp_path / "b08_work",
        )
        # Validate both full and partial paths under identical validator
        rep_full = validate_b08_output(
            plan,
            moved_media=result.full_moved_path,
            restored_media=result.full_restored_path,
            baseline_media=result.baseline_path,
        )
        assert rep_full.passed, f"B08 full move+restore failed: {rep_full.to_dict()}"

        rep_partial = validate_b08_output(
            plan,
            moved_media=result.partial_moved_path,
            restored_media=result.partial_restored_path,
            baseline_media=result.baseline_path,
        )
        assert rep_partial.passed, f"B08 partial-cache move+restore failed: {rep_partial.to_dict()}"

        # Move step dirties 1 segment; restore step hits content-addressed cache (0 re-encoded segments)
        assert result.total_segments == 6
        assert result.partial_move_segments_reencoded == 1
        assert result.partial_restore_segments_reencoded == 0
        assert result.full_move_export_ns > 0
        assert result.partial_move_export_ns > 0

        # Mutation suite: clean, M10 stale cache on move, M10 stale cache on restore, restore drift, preserved corrupt
        mut = run_b08_mutation_suite(
            plan=plan,
            source_video=base_source,
            layer_png_paths=layer_paths,
            baseline_video=result.baseline_path,
            clean_moved_video=result.full_moved_path,
            clean_restored_video=result.full_restored_path,
            work_dir=tmp_path / "b08_mut",
        )
        assert mut.release_gate_passed, (
            f"B08 mutation gate failed: {mut.to_dict()} "
            f"cases={[(c.mutation_id, c.outcome_category, c.observed_error_codes) for c in mut.results]}"
        )
        assert mut.tp == 4
        assert mut.tn == 1
        assert mut.fn == 0
        assert mut.fp == 0
        assert mut.wrong_reason_count == 0

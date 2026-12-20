"""Integration and mutation tests for B10 (repeat/long-run stability) and B11 (isolated SIGKILL & recovery)."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from veb.contracts.b10 import load_b10_plan_file, validate_b10_plan
from veb.contracts.b11 import load_b11_plan_file, validate_b11_plan
from veb.contracts.validator import ContractValidationError
from veb.mutations.b10 import run_b10_mutation_suite
from veb.mutations.b11 import run_b11_mutation_suite
from veb.scenarios.b10 import execute_b10_stability
from veb.scenarios.b11 import execute_b11_kill_recovery
from veb.validators.b10 import validate_b10_report
from veb.validators.b11 import validate_b11_report

REPO_ROOT = Path(__file__).resolve().parents[2]
B10_PLAN_PATH = REPO_ROOT / "plans" / "b10.json"
B11_PLAN_PATH = REPO_ROOT / "plans" / "b11.json"


class TestB10Stability:
    def test_b10_contract_and_negative_rejection(self) -> None:
        plan = load_b10_plan_file(B10_PLAN_PATH)
        assert plan.id == "B10"
        assert plan.scenario_kind == "b10"
        assert plan.stability_op.same_input_repeats >= 4
        assert plan.stability_op.diverse_project_repeats >= 4
        assert plan.stability_op.max_total_duration_s > 0
        assert plan.stability_op.max_per_iter_rss_mb > 0

        raw = json.loads(B10_PLAN_PATH.read_text(encoding="utf-8"))
        bad = copy.deepcopy(raw)
        bad["ops"][0]["same_input_repeats"] = 0
        with pytest.raises(ContractValidationError):
            validate_b10_plan(bad)

    def test_b10_real_repeat_execution_same_vs_diverse_and_mutations(self, tmp_path: Path) -> None:
        plan = load_b10_plan_file(B10_PLAN_PATH)
        summary_path = execute_b10_stability(plan, work_dir=tmp_path / "b10_work")
        assert summary_path.is_file()

        rep = validate_b10_report(plan, summary_path)
        assert rep.passed, f"B10 stability failed: {rep.to_dict()}"
        assert rep.same_input_count == plan.stability_op.same_input_repeats
        assert rep.diverse_project_count == plan.stability_op.diverse_project_repeats
        assert rep.failure_count == 0
        assert rep.budget_exceeded is False

        mut = run_b10_mutation_suite(plan, clean_summary_path=summary_path, work_dir=tmp_path / "b10_mut")
        assert mut.release_gate_passed, (
            f"B10 mutation gate failed: {mut.to_dict()} "
            f"cases={[(c.mutation_id, c.outcome_category, c.observed_error_codes) for c in mut.results]}"
        )
        assert mut.tp == 3
        assert mut.tn == 1
        assert mut.fn == 0
        assert mut.fp == 0
        assert mut.wrong_reason_count == 0


class TestB11IsolatedKillRecovery:
    def test_b11_contract_and_negative_rejection(self) -> None:
        plan = load_b11_plan_file(B11_PLAN_PATH)
        assert plan.id == "B11"
        assert plan.scenario_kind == "b11"
        assert plan.recovery_op.kill_signal == "SIGKILL"
        assert plan.recovery_op.frames >= 60

        raw = json.loads(B11_PLAN_PATH.read_text(encoding="utf-8"))
        bad = copy.deepcopy(raw)
        bad["ops"][0]["kill_signal"] = "INVALID_SIG"
        with pytest.raises(ContractValidationError):
            validate_b11_plan(bad)

    def test_b11_real_sigkill_cleanup_recovery_and_mutations(self, tmp_path: Path) -> None:
        plan = load_b11_plan_file(B11_PLAN_PATH)
        summary_path = execute_b11_kill_recovery(plan, work_dir=tmp_path / "b11_work")
        assert summary_path.is_file()

        rep = validate_b11_report(plan, summary_path)
        assert rep.passed, f"B11 kill/recovery failed: {rep.to_dict()}"
        assert rep.orphan_process_count == 0
        assert rep.attempt1_canonical_published is False
        assert rep.residual_temp_after_cleanup == 0
        assert rep.recovery_matches_baseline is True

        mut = run_b11_mutation_suite(plan, clean_summary_path=summary_path, work_dir=tmp_path / "b11_mut")
        assert mut.release_gate_passed, (
            f"B11 mutation gate failed: {mut.to_dict()} "
            f"cases={[(c.mutation_id, c.outcome_category, c.observed_error_codes) for c in mut.results]}"
        )
        assert mut.tp == 4
        assert mut.tn == 1
        assert mut.fn == 0
        assert mut.fp == 0
        assert mut.wrong_reason_count == 0

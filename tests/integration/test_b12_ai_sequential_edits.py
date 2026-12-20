"""Integration and mutation tests for B12 (10-step AI sequential edits: replay vs live agent session)."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from veb.contracts.b12 import load_b12_plan_file, validate_b12_plan
from veb.contracts.validator import ContractValidationError
from veb.mutations.b12 import run_b12_mutation_suite
from veb.scenarios.b12 import execute_b12_replay
from veb.validators.b12 import validate_b12_output

REPO_ROOT = Path(__file__).resolve().parents[2]
B12_PLAN_PATH = REPO_ROOT / "plans" / "b12.json"


class TestB12AISequentialEdits:
    def test_b12_contract_and_negative_rejection(self) -> None:
        plan = load_b12_plan_file(B12_PLAN_PATH)
        assert plan.id == "B12"
        assert plan.scenario_kind == "b12"
        assert len(plan.steps) == 10
        assert plan.expect.forbid_external_api is True

        raw = json.loads(B12_PLAN_PATH.read_text(encoding="utf-8"))
        bad_len = copy.deepcopy(raw)
        bad_len["ops"][0]["steps"] = bad_len["ops"][0]["steps"][:5]
        with pytest.raises(ContractValidationError):
            validate_b12_plan(bad_len)

    def test_b12_10_step_replay_validation_and_mutation_gate(self, tmp_path: Path) -> None:
        plan = load_b12_plan_file(B12_PLAN_PATH)
        summary_path, final_mp4 = execute_b12_replay(plan, work_dir=tmp_path / "b12_work")
        assert summary_path.is_file()
        assert final_mp4.is_file()

        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        assert summary["execution_mode"] == "replay_fixed_history"
        assert summary["external_api_calls"] == 0
        assert summary["external_api_cost_usd"] == 0.0
        assert len(summary["step_records"]) == 10

        rep = validate_b12_output(plan, summary_path=summary_path, final_video_path=final_mp4)
        assert rep.passed, f"B12 replay validation failed: {rep.to_dict()}"
        assert rep.steps_verified == 10
        assert rep.final_video_passed is True

        mut = run_b12_mutation_suite(
            plan=plan,
            clean_summary_path=summary_path,
            clean_final_video=final_mp4,
            work_dir=tmp_path / "b12_mut",
        )
        assert mut.release_gate_passed, (
            f"B12 mutation gate failed: {mut.to_dict()} "
            f"cases={[(c.mutation_id, c.outcome_category, c.observed_error_codes) for c in mut.results]}"
        )
        assert mut.tp == 4
        assert mut.tn == 1
        assert mut.fn == 0
        assert mut.fp == 0
        assert mut.wrong_reason_count == 0

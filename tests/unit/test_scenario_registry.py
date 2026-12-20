"""Architecture unit tests for shared scenario registry and B02 backward compatibility."""

from __future__ import annotations

from pathlib import Path

import pytest

from veb.contracts import ContractValidationError, validate_plan_file

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_registry_loads_b02_and_preserves_exact_sha256() -> None:
    from veb.scenarios import (
        get_scenario_handler,
        list_registered_scenarios,
        load_any_plan_file,
    )

    assert "b02" in list_registered_scenarios()
    for rel in ("plans/b02.json", "plans/b02_vfr.json"):
        p = REPO_ROOT / rel
        direct = validate_plan_file(p)
        via_registry = load_any_plan_file(p)
        assert via_registry.sha256 == direct.sha256
        assert via_registry.id == direct.id
        handler = get_scenario_handler(via_registry)
        assert handler.kind == "b02"


def test_registry_rejects_unknown_scenario_or_unknown_op() -> None:
    from veb.scenarios import load_any_plan

    with pytest.raises(ContractValidationError) as exc_info:
        load_any_plan({"scenario_kind": "b99_unknown", "id": "X"})
    assert "E_CONTRACT_UNKNOWN_SCENARIO" in exc_info.value.codes

    with pytest.raises(ContractValidationError) as exc_info2:
        load_any_plan({"ops": [{"op": "warp_speed"}], "id": "X"})
    assert "E_CONTRACT_UNKNOWN_SCENARIO" in exc_info2.value.codes


def test_prepared_job_supports_multi_input_paths(tmp_path: Path) -> None:
    from veb.adapters.base import PreparedJob

    plan = validate_plan_file(REPO_ROOT / "plans" / "b02.json")
    a = tmp_path / "a.mkv"
    b = tmp_path / "b.mkv"
    job = PreparedJob(
        plan=plan,
        workdir=tmp_path,
        input_path=a,
        output_path=tmp_path / "out.mkv",
        temp_dir=tmp_path / "tmp",
        input_paths=(a, b),
    )
    assert job.input_paths == (a, b)

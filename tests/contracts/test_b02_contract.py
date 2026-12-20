"""T01 Contract tests for B02 scenario plan schema, semantic rules, and hashing."""

from __future__ import annotations

import copy
import json
from fractions import Fraction
from pathlib import Path

import pytest

from veb.contracts import (
    ContractValidationError,
    canonical_plan_bytes,
    plan_sha256,
    validate_plan,
    validate_plan_collection,
    validate_plan_file,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
B02_PLAN_PATH = REPO_ROOT / "plans" / "b02.json"


def load_b02_dict() -> dict:
    return json.loads(B02_PLAN_PATH.read_text(encoding="utf-8"))


class TestValidPlansAndBoundaries:
    def test_official_b02_plan_passes(self) -> None:
        plan = validate_plan_file(B02_PLAN_PATH)
        assert plan.id == "B02"
        assert plan.layer == "L2"
        assert plan.fps == Fraction(30, 1)
        assert plan.pts_time_base == Fraction(1, 1000)
        assert plan.trim_op.start == 300
        assert plan.trim_op.end_exclusive == 600

    def test_boundary_first_single_frame_0_to_1_passes(self) -> None:
        raw = load_b02_dict()
        raw["ops"][0] = {"op": "trim", "start": 0, "end_exclusive": 1}
        raw["expect"].update({"first_id": 0, "last_id": 0, "count": 1})
        plan = validate_plan(raw)
        assert plan.expect.count == 1
        assert plan.expect.first_id == 0
        assert plan.expect.last_id == 0

    def test_boundary_last_single_frame_899_to_900_passes(self) -> None:
        raw = load_b02_dict()
        raw["ops"][0] = {"op": "trim", "start": 899, "end_exclusive": 900}
        raw["expect"].update({"first_id": 899, "last_id": 899, "count": 1})
        plan = validate_plan(raw)
        assert plan.expect.count == 1
        assert plan.expect.first_id == 899
        assert plan.expect.last_id == 899

    def test_canonical_hash_is_stable_across_key_order(self) -> None:
        raw_a = load_b02_dict()
        raw_b = dict(reversed(list(raw_a.items())))
        assert canonical_plan_bytes(raw_a) == canonical_plan_bytes(raw_b)
        assert plan_sha256(raw_a) == plan_sha256(raw_b)
        assert len(plan_sha256(raw_a)) == 64

    def test_changing_tolerance_changes_plan_hash(self) -> None:
        raw_a = load_b02_dict()
        raw_b = copy.deepcopy(raw_a)
        raw_b["expect"]["pts_tolerance_ticks"] = 1
        assert plan_sha256(raw_a) != plan_sha256(raw_b)


class TestSchemaAndSemanticRejections:
    def test_rejects_empty_range(self) -> None:
        raw = load_b02_dict()
        raw["ops"][0] = {"op": "trim", "start": 300, "end_exclusive": 300}
        with pytest.raises(ContractValidationError) as exc_info:
            validate_plan(raw)
        assert "E_CONTRACT_SEMANTIC_EMPTY_RANGE" in exc_info.value.codes

    def test_rejects_reversed_range(self) -> None:
        raw = load_b02_dict()
        raw["ops"][0] = {"op": "trim", "start": 600, "end_exclusive": 300}
        with pytest.raises(ContractValidationError) as exc_info:
            validate_plan(raw)
        assert "E_CONTRACT_SEMANTIC_REVERSED_RANGE" in exc_info.value.codes

    def test_rejects_negative_start(self) -> None:
        raw = load_b02_dict()
        raw["ops"][0] = {"op": "trim", "start": -1, "end_exclusive": 10}
        with pytest.raises(ContractValidationError) as exc_info:
            validate_plan(raw)
        assert "E_CONTRACT_SEMANTIC_OUT_OF_RANGE" in exc_info.value.codes

    def test_rejects_end_exceeding_input_frames(self) -> None:
        raw = load_b02_dict()
        raw["ops"][0] = {"op": "trim", "start": 300, "end_exclusive": 901}
        raw["expect"].update({"first_id": 300, "last_id": 900, "count": 601})
        with pytest.raises(ContractValidationError) as exc_info:
            validate_plan(raw)
        assert "E_CONTRACT_SEMANTIC_OUT_OF_RANGE" in exc_info.value.codes

    def test_rejects_zero_fps_denominator(self) -> None:
        raw = load_b02_dict()
        raw["input"]["fps"] = [30, 0]
        with pytest.raises(ContractValidationError) as exc_info:
            validate_plan(raw)
        assert "E_CONTRACT_SCHEMA" in exc_info.value.codes

    def test_rejects_zero_time_base_denominator(self) -> None:
        raw = load_b02_dict()
        raw["expect"]["pts_time_base"] = [1, 0]
        with pytest.raises(ContractValidationError) as exc_info:
            validate_plan(raw)
        assert "E_CONTRACT_SCHEMA" in exc_info.value.codes

    def test_rejects_unknown_operation(self) -> None:
        raw = load_b02_dict()
        raw["ops"][0] = {"op": "blur", "start": 0, "end_exclusive": 10}
        with pytest.raises(ContractValidationError) as exc_info:
            validate_plan(raw)
        assert "E_CONTRACT_SCHEMA" in exc_info.value.codes

    def test_rejects_unknown_top_level_field(self) -> None:
        raw = load_b02_dict()
        raw["unexpected_key"] = True
        with pytest.raises(ContractValidationError) as exc_info:
            validate_plan(raw)
        assert "E_CONTRACT_SCHEMA" in exc_info.value.codes

    def test_rejects_unknown_nested_field(self) -> None:
        raw = load_b02_dict()
        raw["expect"]["secret_slack"] = 5
        with pytest.raises(ContractValidationError) as exc_info:
            validate_plan(raw)
        assert "E_CONTRACT_SCHEMA" in exc_info.value.codes

    def test_rejects_expect_count_mismatch(self) -> None:
        raw = load_b02_dict()
        raw["expect"]["count"] = 299
        with pytest.raises(ContractValidationError) as exc_info:
            validate_plan(raw)
        assert "E_CONTRACT_SEMANTIC_EXPECT_MISMATCH" in exc_info.value.codes

    def test_rejects_expect_id_mismatch(self) -> None:
        raw = load_b02_dict()
        raw["expect"]["last_id"] = 600
        with pytest.raises(ContractValidationError) as exc_info:
            validate_plan(raw)
        assert "E_CONTRACT_SEMANTIC_EXPECT_MISMATCH" in exc_info.value.codes

    def test_rejects_duplicate_plan_ids_in_collection(self) -> None:
        raw_a = load_b02_dict()
        raw_b = copy.deepcopy(raw_a)
        with pytest.raises(ContractValidationError) as exc_info:
            validate_plan_collection([raw_a, raw_b])
        assert "E_CONTRACT_DUPLICATE_ID" in exc_info.value.codes

    def test_rejects_missing_fixture_asset_when_registry_provided(self, tmp_path: Path) -> None:
        raw = load_b02_dict()
        raw["fixture_id"] = "non-existent-fixture-v99"
        with pytest.raises(ContractValidationError) as exc_info:
            validate_plan(raw, manifests_dir=tmp_path)
        assert "E_CONTRACT_MISSING_ASSET" in exc_info.value.codes

    def test_rejects_manifest_with_missing_media_file(self, tmp_path: Path) -> None:
        raw = load_b02_dict()
        manifest_path = tmp_path / f"{raw['fixture_id']}.manifest.json"
        manifest_path.write_text(
            json.dumps(
                {
                    "fixture_id": raw["fixture_id"],
                    "media_path": str(tmp_path / "missing.mkv"),
                    "sha256": "0" * 64,
                }
            ),
            encoding="utf-8",
        )
        with pytest.raises(ContractValidationError) as exc_info:
            validate_plan(raw, manifests_dir=tmp_path)
        assert "E_CONTRACT_MISSING_ASSET" in exc_info.value.codes

    def test_rejects_missing_plan_file(self, tmp_path: Path) -> None:
        with pytest.raises(ContractValidationError) as exc_info:
            validate_plan_file(tmp_path / "does_not_exist.json")
        assert "E_CONTRACT_FILE_NOT_FOUND" in exc_info.value.codes

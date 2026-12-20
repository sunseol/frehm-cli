"""Regression tests for weighted-sum recalculations (P1-D: immutable 9-axis fixture + synthetic 5-axis example)."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest

from veb.stats import StatsInputError, WeightedMetricSpec, compute_weighted_score

FIXTURE_9AXIS_PATH = Path(__file__).resolve().parent / "fixtures" / "audit_9axis_scores.json"


def _load_9axis_fixture() -> dict:
    return json.loads(FIXTURE_9AXIS_PATH.read_text(encoding="utf-8"))


def test_synthetic_5axis_arithmetic_example() -> None:
    """Synthetic 5-axis arithmetic example retained from baseline 28f8587 (explicitly labeled synthetic)."""
    specs = [
        WeightedMetricSpec("render_speed", weight=0.25, direction="higher_is_better"),
        WeightedMetricSpec("memory_efficiency", weight=0.15, direction="higher_is_better"),
        WeightedMetricSpec("output_quality", weight=0.20, direction="higher_is_better"),
        WeightedMetricSpec("edit_accuracy", weight=0.25, direction="higher_is_better"),
        WeightedMetricSpec("stability", weight=0.15, direction="higher_is_better"),
    ]
    current_cli = {
        "render_speed": 60.0,
        "memory_efficiency": 65.0,
        "output_quality": 75.0,
        "edit_accuracy": 68.0,
        "stability": 68.0,
    }
    optimized_ffmpeg = {
        "render_speed": 81.0,
        "memory_efficiency": 78.0,
        "output_quality": 86.0,
        "edit_accuracy": 76.0,
        "stability": 76.0,
    }
    custom_engine = {
        "render_speed": 92.0,
        "memory_efficiency": 88.0,
        "output_quality": 89.0,
        "edit_accuracy": 92.0,
        "stability": 88.0,
    }

    assert compute_weighted_score(current_cli, specs) == pytest.approx(66.95, abs=1e-9)
    assert compute_weighted_score(optimized_ffmpeg, specs) == pytest.approx(79.55, abs=1e-9)
    assert compute_weighted_score(custom_engine, specs) == pytest.approx(90.20, abs=1e-9)


class TestP1DOriginal9AxisAuditRegression:
    def test_9axis_fixture_matches_independent_integer_sum_and_product_function(self) -> None:
        fixture = _load_9axis_fixture()
        axes = fixture["axes"]
        assert len(axes) == 9
        assert sum(int(a["weight_pct"]) for a in axes) == 100

        # Canonical axis order per VEB_Fix_Order §4
        assert [a["label_ko"] for a in axes] == [
            "처리 성능",
            "자원 효율",
            "영상 품질",
            "편집 정확성",
            "안정성",
            "실시간 편집",
            "규모 확장성",
            "AI 활용성",
            "기능 확장성",
        ]

        specs = [
            WeightedMetricSpec(
                name=a["id"],
                weight=float(Decimal(int(a["weight_pct"])) / Decimal(100)),
                direction=a["direction"],
            )
            for a in axes
        ]

        for case in fixture["cases"]:
            scores_by_axis = case["scores_by_axis"]
            # Independent exact integer arithmetic: sum(weight_pct * score) / 100
            int_sum = sum(
                int(a["weight_pct"]) * int(scores_by_axis[a["id"]]) for a in axes
            )
            assert int_sum == case["expected_integer_weighted_sum"]
            independent_exact = Decimal(int_sum) / Decimal(100)
            assert independent_exact == Decimal(case["expected_score"])

            # Product function matched by axis ID, no rounding before display
            product_val = compute_weighted_score(scores_by_axis, specs)
            assert product_val == pytest.approx(float(independent_exact), abs=1e-12)
            assert f"{product_val:.2f}" == case["expected_score"]

    def test_axis_order_invariance_on_9axis_fixture(self) -> None:
        fixture = _load_9axis_fixture()
        axes = fixture["axes"]
        specs_fwd = [
            WeightedMetricSpec(a["id"], int(a["weight_pct"]) / 100.0, a["direction"])
            for a in axes
        ]
        specs_rev = list(reversed(specs_fwd))
        specs_rotated = specs_fwd[4:] + specs_fwd[:4]

        for case in fixture["cases"]:
            scores = case["scores_by_axis"]
            v_fwd = compute_weighted_score(scores, specs_fwd)
            v_rev = compute_weighted_score(scores, specs_rev)
            v_rot = compute_weighted_score(scores, specs_rotated)
            assert v_fwd == pytest.approx(v_rev, abs=1e-12)
            assert v_fwd == pytest.approx(v_rot, abs=1e-12)

    def test_single_point_perturbation_shifts_total_by_exact_axis_weight_without_rounding(
        self,
    ) -> None:
        fixture = _load_9axis_fixture()
        axes = fixture["axes"]
        specs = [
            WeightedMetricSpec(a["id"], int(a["weight_pct"]) / 100.0, a["direction"])
            for a in axes
        ]
        base_scores = dict(fixture["cases"][0]["scores_by_axis"])
        base_total = compute_weighted_score(base_scores, specs)

        for a in axes:
            axis_id = a["id"]
            w = int(a["weight_pct"]) / 100.0
            perturbed = dict(base_scores)
            perturbed[axis_id] = base_scores[axis_id] + 1
            new_total = compute_weighted_score(perturbed, specs)
            assert (new_total - base_total) == pytest.approx(w, abs=1e-12)

            # Fine-grained sub-integer perturbation must NOT be prematurely rounded
            fine_perturbed = dict(base_scores)
            fine_perturbed[axis_id] = base_scores[axis_id] + 0.001
            fine_total = compute_weighted_score(fine_perturbed, specs)
            assert (fine_total - base_total) == pytest.approx(w * 0.001, abs=1e-12)

    def test_missing_duplicate_and_bad_weight_sum_are_rejected(self) -> None:
        fixture = _load_9axis_fixture()
        axes = fixture["axes"]
        specs = [
            WeightedMetricSpec(a["id"], int(a["weight_pct"]) / 100.0, a["direction"])
            for a in axes
        ]
        base_scores = dict(fixture["cases"][0]["scores_by_axis"])

        # Missing axis score -> rejected
        missing_scores = dict(base_scores)
        del missing_scores["ai_usability"]
        with pytest.raises(StatsInputError) as exc_missing:
            compute_weighted_score(missing_scores, specs)
        assert exc_missing.value.code == "E_STATS_MISSING_METRIC"

        # Duplicate axis spec -> rejected
        dup_specs = specs[:-1] + [
            WeightedMetricSpec(axes[0]["id"], 0.05, "higher_is_better")
        ]
        with pytest.raises(StatsInputError) as exc_dup:
            compute_weighted_score(base_scores, dup_specs)
        assert exc_dup.value.code == "E_STATS_DUPLICATE_METRIC"

        # Weight sum != 1.0 (e.g. 99% or 101%) -> rejected
        bad_sum_specs = [
            WeightedMetricSpec(
                a["id"],
                (int(a["weight_pct"]) + (1 if idx == 0 else 0)) / 100.0,
                a["direction"],
            )
            for idx, a in enumerate(axes)
        ]
        with pytest.raises(StatsInputError) as exc_sum:
            compute_weighted_score(base_scores, bad_sum_specs)
        assert exc_sum.value.code == "E_STATS_WEIGHT_SUM"

"""T09 unit tests for paired bootstrap CI, 5-way verdicts, binomial bounds, Holm, and Pareto."""

from __future__ import annotations

import pytest

from veb.stats import (
    PairedObservation,
    RequestOutcome,
    StatsInputError,
    WeightedMetricSpec,
    compare_paired_observations,
    compute_completion_stats,
    compute_weighted_score,
    holm_bonferroni_adjust,
    one_sided_binomial_lower_bound,
    pareto_frontier,
)


class TestPairedComparisonAndVerdicts:
    def test_identical_inputs_yield_equivalent_within_delta(self) -> None:
        obs = [
            PairedObservation(
                pair_id=f"p{i}",
                project_id=f"proj-{i}",
                baseline_value=10.0,
                candidate_value=10.0,
                unit="s",
            )
            for i in range(12)
        ]
        res = compare_paired_observations(obs, delta=0.5, bootstrap_iterations=2000, seed=42)
        assert res.verdict == "EQUIVALENT"
        assert res.median_diff == pytest.approx(0.0)
        assert res.ci_low == pytest.approx(0.0)
        assert res.ci_high == pytest.approx(0.0)
        assert res.scope == "multi_project"

    def test_candidate_always_2s_faster_yields_superior(self) -> None:
        obs = [
            PairedObservation(
                pair_id=f"p{i}",
                project_id=f"proj-{i}",
                baseline_value=12.0 + 0.1 * i,
                candidate_value=10.0 + 0.1 * i,
                unit="s",
            )
            for i in range(10)
        ]
        res = compare_paired_observations(obs, delta=0.5, bootstrap_iterations=2000, seed=42)
        assert res.verdict == "SUPERIOR"
        assert res.median_diff == pytest.approx(2.0)
        assert res.ci_low > 0.5

    def test_candidate_always_2s_slower_yields_inferior(self) -> None:
        obs = [
            PairedObservation(
                pair_id=f"p{i}",
                project_id=f"proj-{i}",
                baseline_value=10.0,
                candidate_value=12.0,
                unit="s",
            )
            for i in range(10)
        ]
        res = compare_paired_observations(obs, delta=0.5, bootstrap_iterations=2000, seed=42)
        assert res.verdict == "INFERIOR"
        assert res.ci_high < -0.5

    def test_straddling_delta_boundary_yields_inconclusive_not_equivalent(self) -> None:
        # Differences span from -0.2 to +1.2 around delta=0.5 -> must be INCONCLUSIVE
        diffs = [-0.2, 0.1, 0.3, 0.4, 0.5, 0.6, 0.8, 0.9, 1.0, 1.2]
        obs = [
            PairedObservation(
                pair_id=f"p{i}",
                project_id=f"proj-{i}",
                baseline_value=10.0 + d,
                candidate_value=10.0,
                unit="s",
            )
            for i, d in enumerate(diffs)
        ]
        res = compare_paired_observations(obs, delta=0.5, bootstrap_iterations=2000, seed=42)
        assert res.verdict == "INCONCLUSIVE"
        assert res.ci_low <= 0.5 and res.ci_high >= 0.5

    def test_single_project_repeats_are_not_counted_as_independent_projects(self) -> None:
        obs = [
            PairedObservation(
                pair_id=f"rep-{i}",
                project_id="same-b02-source",
                baseline_value=10.5,
                candidate_value=9.5,
                unit="s",
            )
            for i in range(10)
        ]
        res = compare_paired_observations(obs, delta=0.2, bootstrap_iterations=1000, seed=7)
        assert res.project_count == 1
        assert res.paired_count == 10
        assert res.scope == "single_project_repeatability"
        assert res.generalizable is False

    def test_all_missing_or_failed_pairs_yield_inconclusive(self) -> None:
        obs = [
            PairedObservation(
                pair_id=f"p{i}",
                project_id=f"proj-{i}",
                baseline_value=None,
                candidate_value=None,
                unit="s",
                baseline_status="FAIL",
                candidate_status="ERROR",
            )
            for i in range(5)
        ]
        res = compare_paired_observations(obs, delta=0.5, bootstrap_iterations=1000, seed=1)
        assert res.verdict == "INCONCLUSIVE"
        assert res.paired_count == 0
        assert res.missing_pairs == 5

    def test_mixed_units_are_rejected_with_error_code(self) -> None:
        obs = [
            PairedObservation("p1", "proj-1", 10.0, 9.0, unit="s"),
            PairedObservation("p2", "proj-2", 10000.0, 9000.0, unit="ms"),
        ]
        with pytest.raises(StatsInputError) as exc_info:
            compare_paired_observations(obs, delta=0.5)
        assert exc_info.value.code == "E_STATS_UNIT_MISMATCH"

    def test_experiment_violation_yields_invalid_verdict(self) -> None:
        obs = [
            PairedObservation("p1", "proj-1", 12.0, 10.0, unit="s"),
            PairedObservation("p2", "proj-2", 12.0, 10.0, unit="s"),
        ]
        res = compare_paired_observations(
            obs,
            delta=0.5,
            experiment_valid=False,
            invalid_reason="Clock drift detected mid-experiment",
        )
        assert res.verdict == "INVALID"
        assert "Clock drift" in (res.invalid_reason or "")

    def test_simulated_observations_are_rejected_from_official_comparison(self) -> None:
        obs = [
            PairedObservation("p1", "proj-1", 12.0, 10.0, unit="s", simulated=True),
        ]
        with pytest.raises(StatsInputError) as exc_info:
            compare_paired_observations(obs, delta=0.5, allow_simulated=False)
        assert exc_info.value.code == "E_STATS_SIMULATED_EXCLUDED"


class TestBinomialAndCompletionStats:
    @pytest.mark.parametrize(
        ("trials", "expected_pct"),
        [
            (10, 74.11),
            (30, 90.50),
            (100, 97.05),
            (300, 99.01),
            (1000, 99.70),
            (3000, 99.90),
            (30000, 99.99),
        ],
    )
    def test_zero_failure_one_sided_95_lower_bounds_match_audit_table(
        self, trials: int, expected_pct: float
    ) -> None:
        bound = one_sided_binomial_lower_bound(successes=trials, trials=trials, confidence=0.95)
        assert round(bound * 100.0, 2) == pytest.approx(expected_pct, abs=0.01)

    def test_exact_clopper_pearson_lower_bound_with_failures(self) -> None:
        # 95 successes out of 100 trials -> one-sided 95% lower bound is ~0.8977
        bound = one_sided_binomial_lower_bound(successes=95, trials=100, confidence=0.95)
        assert 0.895 < bound < 0.900
        # 0 successes out of 100 -> 0.0
        assert one_sided_binomial_lower_bound(successes=0, trials=100, confidence=0.95) == 0.0

    def test_completion_stats_handle_retries_unsupported_and_invalid_runs(self) -> None:
        outcomes = [
            # Request 1: succeeded on first attempt
            RequestOutcome(request_id="r1", attempt_statuses=("PASS",)),
            # Request 2: failed once, succeeded on retry -> final PASS, first-attempt FAIL
            RequestOutcome(request_id="r2", attempt_statuses=("ERROR", "PASS")),
            # Request 3: UNSUPPORTED stays in valid denominator
            RequestOutcome(request_id="r3", attempt_statuses=("UNSUPPORTED",)),
            # Request 4: FAIL stays in valid denominator
            RequestOutcome(request_id="r4", attempt_statuses=("FAIL",)),
            # Request 5: INVALID_RUN excluded from valid denominator (reported separately)
            RequestOutcome(request_id="r5", attempt_statuses=("INVALID_RUN",)),
        ]
        stats = compute_completion_stats(outcomes)
        assert stats.planned_requests == 5
        assert stats.invalid_requests == 1
        assert stats.valid_requests == 4
        assert stats.passed_requests == 2
        assert stats.unsupported_requests == 1
        assert stats.final_completion_rate == pytest.approx(0.5)
        assert stats.first_attempt_success_rate == pytest.approx(0.25)
        assert stats.total_attempts == 5  # 4 valid requests had 1+2+1+1=5 attempts
        assert stats.attempt_failure_rate == pytest.approx(3 / 5)
        assert stats.one_sided_95_lower_bound is not None

    def test_completion_stats_all_invalid_yields_none_denominator_zero(self) -> None:
        outcomes = [
            RequestOutcome(request_id="r1", attempt_statuses=("INVALID_RUN",)),
            RequestOutcome(request_id="r2", attempt_statuses=("INVALID_RUN",)),
        ]
        stats = compute_completion_stats(outcomes)
        assert stats.valid_requests == 0
        assert stats.final_completion_rate is None
        assert stats.one_sided_95_lower_bound is None


class TestHolmAndPareto:
    def test_holm_bonferroni_adjusts_multiple_hypotheses(self) -> None:
        res = holm_bonferroni_adjust(
            {"B01": 0.004, "B02": 0.020, "B03": 0.030, "B04": 0.200},
            alpha=0.05,
        )
        # Sorted p: B01(0.004*4=0.016), B02(0.020*3=0.060), B03(0.030*2=0.060), B04(0.200*1=0.200)
        assert res["B01"]["adjusted_p"] == pytest.approx(0.016)
        assert res["B01"]["rejected"] is True
        assert res["B02"]["adjusted_p"] == pytest.approx(0.060)
        assert res["B02"]["rejected"] is False
        assert res["B03"]["adjusted_p"] == pytest.approx(0.060)
        assert res["B03"]["rejected"] is False

    def test_pareto_frontier_matches_audit_section_3_example(self) -> None:
        # From VEB_Design_Audit §3: A(10s,2GB,95), B(15s,3GB,93), C(8s,4GB,98), D(12s,1GB,96)
        # B is strictly dominated by A; A, C, D form the Pareto frontier.
        candidates = [
            {"engine": "A", "render_s": 10.0, "memory_gb": 2.0, "quality": 95.0},
            {"engine": "B", "render_s": 15.0, "memory_gb": 3.0, "quality": 93.0},
            {"engine": "C", "render_s": 8.0, "memory_gb": 4.0, "quality": 98.0},
            {"engine": "D", "render_s": 12.0, "memory_gb": 1.0, "quality": 96.0},
        ]
        objectives = {
            "render_s": "lower_is_better",
            "memory_gb": "lower_is_better",
            "quality": "higher_is_better",
        }
        frontier, dominated = pareto_frontier(candidates, objectives=objectives, id_key="engine")
        assert set(frontier) == {"A", "C", "D"}
        # B(15s,3GB,93) is strictly dominated by both A(10s,2GB,95) and D(12s,1GB,96)
        assert dominated == {"B": ["A", "D"]}


class TestWeightedScoreGuardrails:
    def test_rejects_weight_sum_not_equal_to_one(self) -> None:
        specs = [
            WeightedMetricSpec("speed", weight=0.6, direction="higher_is_better"),
            WeightedMetricSpec("quality", weight=0.5, direction="higher_is_better"),
        ]
        with pytest.raises(StatsInputError) as exc_info:
            compute_weighted_score({"speed": 90.0, "quality": 80.0}, specs)
        assert exc_info.value.code == "E_STATS_WEIGHT_SUM"

    def test_rejects_duplicate_metric_names(self) -> None:
        specs = [
            WeightedMetricSpec("speed", weight=0.5, direction="higher_is_better"),
            WeightedMetricSpec("speed", weight=0.5, direction="higher_is_better"),
        ]
        with pytest.raises(StatsInputError) as exc_info:
            compute_weighted_score({"speed": 90.0}, specs)
        assert exc_info.value.code == "E_STATS_DUPLICATE_METRIC"

    def test_rejects_invalid_direction(self) -> None:
        specs = [
            WeightedMetricSpec("speed", weight=1.0, direction="sideways"),
        ]
        with pytest.raises(StatsInputError) as exc_info:
            compute_weighted_score({"speed": 90.0}, specs)
        assert exc_info.value.code == "E_STATS_DIRECTION_INVALID"

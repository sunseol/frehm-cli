"""P0-C regression tests for small-sample protection, source deduplication, qualification gates, and reporting."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from veb.reports import (
    render_html_report,
    render_markdown_report,
    verify_rendered_report_matches_json,
)
from veb.runner.paired import validate_paired_plan_file
from veb.stats import (
    PairedObservation,
    StatsInputError,
    compare_paired_observations,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
PILOT_PLAN_PATH = REPO_ROOT / "plans" / "pilot_b02_overhead.json"


class TestP0CSmallSampleAndExploratoryGuards:
    def test_single_pair_is_inconclusive_not_generalizable_and_no_fake_ci(self) -> None:
        obs = [PairedObservation("p0", "proj-0", 100.0, 10.0, unit="ms")]
        res = compare_paired_observations(obs, delta=1.0, bootstrap_iterations=1000, seed=42)
        assert res.verdict == "INCONCLUSIVE"
        assert res.generalizable is False
        assert res.official_eligible is False
        assert res.analysis_purpose == "exploratory"
        assert res.ci_low is None
        assert res.ci_high is None
        assert res.verdict_reason_code == "E_INSUFFICIENT_SAMPLE_SIZE"
        # Descriptive stats still available separately
        assert res.baseline_median == pytest.approx(100.0)
        assert res.candidate_median == pytest.approx(10.0)
        assert res.median_diff == pytest.approx(90.0)

    def test_two_pairs_two_ids_are_inconclusive_and_not_generalizable(self) -> None:
        obs = [
            PairedObservation("p0", "proj-0", 100.0, 10.0, unit="ms"),
            PairedObservation("p1", "proj-1", 100.0, 10.0, unit="ms"),
        ]
        res = compare_paired_observations(obs, delta=1.0, bootstrap_iterations=1000, seed=42)
        assert res.verdict == "INCONCLUSIVE"
        assert res.generalizable is False
        assert res.official_eligible is False
        assert res.verdict_reason_code == "E_INSUFFICIENT_SAMPLE_SIZE"

    def test_three_pairs_not_automatically_sufficient_and_marked_exploratory(self) -> None:
        obs = [
            PairedObservation(f"p{i}", f"proj-{i}", 100.0, 10.0, unit="ms")
            for i in range(3)
        ]
        res = compare_paired_observations(obs, delta=1.0, bootstrap_iterations=1000, seed=42)
        assert res.verdict == "INCONCLUSIVE"
        assert res.generalizable is False
        assert res.official_eligible is False
        assert res.analysis_purpose == "exploratory"

    def test_hundred_ids_cloned_from_same_source_hash_collapse_to_one_independent_group(
        self,
    ) -> None:
        obs = [
            PairedObservation(
                pair_id=f"p{i}",
                project_id=f"cloned-proj-{i}",
                baseline_value=12.0,
                candidate_value=10.0,
                unit="s",
                source_hash="a" * 64,
            )
            for i in range(100)
        ]
        res = compare_paired_observations(obs, delta=0.5, bootstrap_iterations=1000, seed=42)
        assert res.raw_project_id_count == 100
        assert res.independent_source_count == 1
        assert res.project_count == 1
        assert res.scope == "single_project_repeatability"
        assert res.generalizable is False
        assert res.verdict == "INCONCLUSIVE"
        assert res.verdict_reason_code == "E_INSUFFICIENT_INDEPENDENT_PROJECTS"

    def test_derived_lineage_group_merges_distinct_ids_and_hashes(self) -> None:
        obs = [
            PairedObservation(
                pair_id=f"p{i}",
                project_id=f"derived-proj-{i}",
                baseline_value=12.0,
                candidate_value=10.0,
                unit="s",
                source_hash=f"{i:064x}",
                lineage_group="parent-master-clip-01",
            )
            for i in range(12)
        ]
        res = compare_paired_observations(obs, delta=0.5, bootstrap_iterations=1000, seed=42)
        assert res.raw_project_id_count == 12
        assert res.independent_source_count == 1
        assert res.generalizable is False
        assert res.verdict == "INCONCLUSIVE"

    def test_r2_same_source_hash_with_different_lineage_groups_is_blocked_even_with_all_flags_true(
        self,
    ) -> None:
        """Reproduces VEB_Reaudit probe.py R2: same source_hash + 5 distinct lineage_groups + all flags True."""
        obs = [
            PairedObservation(
                pair_id=str(i),
                project_id=str(i),
                baseline_value=100.0,
                candidate_value=10.0,
                unit="ms",
                source_hash="a" * 64,
                lineage_group=str(i),
            )
            for i in range(5)
        ]
        res = compare_paired_observations(
            obs,
            delta=1.0,
            official_plan_verified=True,
            analysis_purpose="official_comparison",
            independence_verified=True,
            representativeness_verified=True,
            generalization_scope="test",
        )
        assert res.independent_source_count == 1
        assert res.verdict == "INCONCLUSIVE"
        assert res.verdict_reason_code == "E_CONFLICTING_INDEPENDENCE_CLAIMS"
        assert res.official_eligible is False
        assert res.generalizable is False
        assert len(res.independence_conflicts) >= 1

    def test_r2_transitive_overlap_hash_and_lineage_merges_into_single_component(self) -> None:
        """A-B share source_hash, B-C share lineage_group, C-D share source_hash, D-E share lineage_group -> 1 group."""
        obs = [
            PairedObservation("p0", "proj-0", 100.0, 10.0, "ms", source_hash="h1" * 32, lineage_group="g0"),
            PairedObservation("p1", "proj-1", 100.0, 10.0, "ms", source_hash="h1" * 32, lineage_group="g1"),
            PairedObservation("p2", "proj-2", 100.0, 10.0, "ms", source_hash="h2" * 32, lineage_group="g1"),
            PairedObservation("p3", "proj-3", 100.0, 10.0, "ms", source_hash="h2" * 32, lineage_group="g2"),
            PairedObservation("p4", "proj-4", 100.0, 10.0, "ms", source_hash="h3" * 32, lineage_group="g2"),
        ]
        res = compare_paired_observations(
            obs,
            delta=1.0,
            official_plan_verified=True,
            analysis_purpose="official_comparison",
            independence_verified=True,
            representativeness_verified=True,
            generalization_scope="corpus_v1",
        )
        assert res.independent_source_count == 1
        assert res.project_count == 1
        assert res.verdict == "INCONCLUSIVE"
        assert res.official_eligible is False
        assert res.generalizable is False

    def test_r2_missing_provenance_source_hash_forces_exploratory_even_with_flags(self) -> None:
        """Project IDs alone without source_hash provenance cannot become official or generalizable."""
        obs = [
            PairedObservation(f"p{i}", f"proj-{i}", 100.0, 10.0, "ms")
            for i in range(6)
        ]
        res = compare_paired_observations(
            obs,
            delta=1.0,
            official_plan_verified=True,
            analysis_purpose="official_comparison",
            independence_verified=True,
            representativeness_verified=True,
            generalization_scope="corpus_v1",
        )
        assert res.provenance_verified is False
        assert res.analysis_purpose == "exploratory"
        assert res.official_eligible is False
        assert res.generalizable is False
        assert res.verdict == "INCONCLUSIVE"
        assert res.verdict_reason_code == "E_PROVENANCE_MISSING"

    def test_r2_qualified_independent_control_with_distinct_hashes_and_lineages_passes(self) -> None:
        """Positive control: 5 truly independent projects with unique source_hash & lineage_group pass."""
        obs = [
            PairedObservation(
                pair_id=f"p{i}",
                project_id=f"proj-{i}",
                baseline_value=100.0 + i,
                candidate_value=10.0 + i,
                unit="ms",
                source_hash=f"{i + 1:064x}",
                lineage_group=f"orig-{i}",
            )
            for i in range(5)
        ]
        res = compare_paired_observations(
            obs,
            delta=1.0,
            min_valid_pairs=5,
            min_independent_projects=5,
            official_plan_verified=True,
            analysis_purpose="official_comparison",
            independence_verified=True,
            representativeness_verified=True,
            generalization_scope="verified_5proj_corpus",
        )
        assert res.provenance_verified is True
        assert res.independence_conflicts == ()
        assert res.independent_source_count == 5
        assert res.verdict == "SUPERIOR"
        assert res.official_eligible is True
        assert res.generalizable is True


class TestP0CQualificationOrderAndBoundaries:
    def test_nine_failures_out_of_ten_fails_qualification_and_never_superior(self) -> None:
        obs = [
            PairedObservation(
                "p0", "proj-0", 100.0, 5.0, unit="s", baseline_status="PASS", candidate_status="PASS"
            )
        ] + [
            PairedObservation(
                f"p{i}",
                f"proj-{i}",
                100.0,
                None,
                unit="s",
                baseline_status="PASS",
                candidate_status="FAIL",
            )
            for i in range(1, 10)
        ]
        res = compare_paired_observations(obs, delta=0.5, bootstrap_iterations=1000, seed=42)
        assert res.planned_pairs == 10
        assert res.paired_count == 1
        assert res.qualification_passed is False
        assert res.verdict == "INCONCLUSIVE"
        assert res.verdict_reason_code == "E_QUALIFICATION_FAILED"
        assert res.generalizable is False
        assert res.official_eligible is False
        assert res.exclusion_reasons.get("candidate_status_FAIL", 0) == 9

    def test_threshold_minus_one_vs_exact_threshold_with_official_plan(self) -> None:
        def make_multi(n: int) -> list[PairedObservation]:
            return [
                PairedObservation(
                    pair_id=f"p{i}",
                    project_id=f"proj-{i}",
                    baseline_value=12.0 + 0.05 * i,
                    candidate_value=10.0 + 0.05 * i,
                    unit="s",
                    source_hash=f"{i + 1:064x}",
                )
                for i in range(n)
            ]

        below = compare_paired_observations(
            make_multi(9),
            delta=0.5,
            min_valid_pairs=10,
            min_independent_projects=5,
            official_plan_verified=True,
            analysis_purpose="official_comparison",
            independence_verified=True,
            representativeness_verified=True,
            generalization_scope="evaluated_b02_corpus_v1",
        )
        assert below.verdict == "INCONCLUSIVE"
        assert below.verdict_reason_code == "E_BELOW_MIN_VALID_PAIRS"
        assert below.generalizable is False
        assert below.official_eligible is False

        # Exact threshold WITH independence & representativeness verified -> SUPERIOR & generalizable
        exact = compare_paired_observations(
            make_multi(10),
            delta=0.5,
            min_valid_pairs=10,
            min_independent_projects=5,
            official_plan_verified=True,
            analysis_purpose="official_comparison",
            independence_verified=True,
            representativeness_verified=True,
            generalization_scope="evaluated_b02_corpus_v1",
        )
        assert exact.verdict == "SUPERIOR"
        assert exact.verdict_reason_code == "OK_SUPERIOR"
        assert exact.qualification_passed is True
        assert exact.official_eligible is True
        assert exact.generalizable is True
        assert exact.generalization_scope == "evaluated_b02_corpus_v1"
        assert exact.independent_source_count == 10

        # Exact threshold WITHOUT representativeness -> verdict valid for sample, but generalizable=False
        no_rep = compare_paired_observations(
            make_multi(10),
            delta=0.5,
            min_valid_pairs=10,
            min_independent_projects=5,
            official_plan_verified=True,
            analysis_purpose="official_comparison",
            independence_verified=True,
            representativeness_verified=False,
            generalization_scope="evaluated_b02_corpus_v1",
        )
        assert no_rep.verdict == "SUPERIOR"
        assert no_rep.generalizable is False

    def test_exact_delta_boundary_and_duplicate_pair_id(self) -> None:
        # Exactly +delta -> EQUIVALENT (inside [-delta, +delta]), NOT SUPERIOR
        obs_plus_delta = [
            PairedObservation(f"p{i}", f"proj-{i}", 10.5, 10.0, unit="s", source_hash=f"{i + 1:064x}")
            for i in range(10)
        ]
        res_plus = compare_paired_observations(obs_plus_delta, delta=0.5, bootstrap_iterations=1000, seed=42)
        assert res_plus.verdict == "EQUIVALENT"

        # Exactly -delta -> EQUIVALENT (inside [-delta, +delta]), NOT INFERIOR
        obs_minus_delta = [
            PairedObservation(f"p{i}", f"proj-{i}", 9.5, 10.0, unit="s", source_hash=f"{i + 1:064x}")
            for i in range(10)
        ]
        res_minus = compare_paired_observations(obs_minus_delta, delta=0.5, bootstrap_iterations=1000, seed=42)
        assert res_minus.verdict == "EQUIVALENT"

        # Duplicate pair_id rejected explicitly
        dup_obs = [
            PairedObservation("dup-1", "proj-0", 12.0, 10.0, unit="s"),
            PairedObservation("dup-1", "proj-1", 12.0, 10.0, unit="s"),
        ]
        with pytest.raises(StatsInputError) as exc_info:
            compare_paired_observations(dup_obs, delta=0.5)
        assert exc_info.value.code == "E_STATS_DUPLICATE_PAIR_ID"


class TestP0CPlanPinningAndReportConsistency:
    def test_pilot_plan_pins_qualification_basis_in_hash_and_is_not_product_comparison(
        self, tmp_path: Path
    ) -> None:
        plan = validate_paired_plan_file(PILOT_PLAN_PATH, repo_root=REPO_ROOT)
        assert plan.analysis_purpose != "official_engine_comparison"
        assert plan.representativeness_verified is False
        assert plan.min_valid_pairs >= 2
        assert plan.target_population
        assert plan.project_independence_basis
        assert plan.sample_size_rationale

        # Mutating min_valid_pairs must change paired_plan_sha256 (no post-hoc threshold editing)
        raw = json.loads(PILOT_PLAN_PATH.read_text(encoding="utf-8"))
        raw["min_valid_pairs"] = raw["min_valid_pairs"] + 5
        alt = tmp_path / "alt_pilot.json"
        alt.write_text(json.dumps(raw), encoding="utf-8")
        plan2 = validate_paired_plan_file(alt, repo_root=REPO_ROOT)
        assert plan2.sha256 != plan.sha256

    def test_markdown_and_html_render_p0c_qualification_fields_consistently(self) -> None:
        obs = [
            PairedObservation(
                pair_id=f"p{i}",
                project_id="veb-synthetic-b02",
                baseline_value=50_000_000.0,
                candidate_value=50_500_000.0,
                unit="ns",
                source_hash="b" * 64,
            )
            for i in range(10)
        ]
        st = compare_paired_observations(
            obs,
            delta=5_000_000.0,
            min_valid_pairs=10,
            min_independent_projects=5,
            official_plan_verified=True,
            analysis_purpose="single_project_repeatability_pilot",
            representativeness_verified=False,
            independence_verified=False,
            generalization_scope="single_synthetic_project_only",
        )
        comparison = {
            "session_id": "S-TEST-01",
            "paired_plan_id": "PILOT-B02-OVERHEAD",
            "paired_plan_sha256": "c" * 64,
            "comparison_question": "Single-project instrumentation overhead pilot",
            "scenario_plan_id": "B02",
            "scenario_plan_sha256": "d" * 64,
            "baseline": {"label": "ffmpeg-bare", "engine": "ffmpeg", "instrumentation_mode": "bare", "cache_mode": "warm"},
            "candidate": {"label": "ffmpeg-profiled", "engine": "ffmpeg", "instrumentation_mode": "profiled", "cache_mode": "warm"},
            "environment": {"cpu_brand": "test-cpu", "platform": "test-os", "machine_id": "m1"},
            "primary_metric": "export_ns",
            "evidence_integrity_valid": True,
            "evidence_integrity_failures": [],
            "baseline_completion": {
                "planned_requests": 10, "valid_requests": 10, "passed_requests": 10,
                "failed_requests": 0, "error_requests": 0, "timeout_requests": 0,
                "unsupported_requests": 0, "invalid_requests": 0,
                "final_completion_rate": 1.0, "one_sided_95_lower_bound": 0.7411,
            },
            "candidate_completion": {
                "planned_requests": 10, "valid_requests": 10, "passed_requests": 10,
                "failed_requests": 0, "error_requests": 0, "timeout_requests": 0,
                "unsupported_requests": 0, "invalid_requests": 0,
                "final_completion_rate": 1.0, "one_sided_95_lower_bound": 0.7411,
            },
            "stage_medians_ns": {
                "baseline": {"prepare_ns": 1000, "export_ns": 50000000, "validation_ns": 20000000},
                "candidate": {"prepare_ns": 1000, "export_ns": 50500000, "validation_ns": 20000000},
            },
            "statistical_comparison": st.to_dict(),
            "instrumentation_overhead_pct": 1.0,
            "failure_evidence": [],
            "unmeasured_questions": ["Not a product comparison"],
            "pair_run_links": [],
        }
        md_text = render_markdown_report(comparison)
        html_text = render_html_report(comparison)
        assert verify_rendered_report_matches_json(comparison, html_text) == []
        for token in (
            st.verdict_reason_code,
            st.generalization_scope,
            str(st.independent_source_count),
            str(st.planned_pairs),
        ):
            assert token in md_text
            assert token in html_text

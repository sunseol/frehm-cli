"""T10 integration tests for paired AB/BA runner, statistical comparison, and static HTML/MD reports."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from veb.contracts import ContractValidationError, validate_plan_file
from veb.fixtures import build_frame_id_fixture
from veb.reports import (
    render_html_report,
    render_markdown_report,
    verify_rendered_report_matches_json,
)
from veb.runner.paired import (
    build_balanced_ab_ba_schedule,
    compare_paired_session,
    execute_paired_plan,
    validate_paired_plan_file,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
PILOT_PLAN_PATH = REPO_ROOT / "plans" / "pilot_b02_overhead.json"
B02_PLAN_PATH = REPO_ROOT / "plans" / "b02.json"


class TestPairedScheduleAndPlanValidation:
    def test_balanced_ab_ba_schedule_is_deterministic_and_balanced(self) -> None:
        sched_a = build_balanced_ab_ba_schedule(pairs=10, seed=20261217)
        sched_b = build_balanced_ab_ba_schedule(pairs=10, seed=20261217)
        assert sched_a == sched_b
        assert len(sched_a) == 10
        assert sched_a.count(("baseline", "candidate")) == 5
        assert sched_a.count(("candidate", "baseline")) == 5

    def test_validates_official_pilot_plan(self) -> None:
        plan = validate_paired_plan_file(PILOT_PLAN_PATH, repo_root=REPO_ROOT)
        assert plan.id == "PILOT-B02-OVERHEAD"
        assert plan.pairs == 10
        assert plan.warmup_runs_per_candidate == 3
        assert len(plan.sha256) == 64

    def test_rejects_warmup_in_cold_cache_mode(self, tmp_path: Path) -> None:
        raw = json.loads(PILOT_PLAN_PATH.read_text(encoding="utf-8"))
        raw["baseline"]["cache_mode"] = "cold"
        raw["warmup_runs_per_candidate"] = 2
        bad_path = tmp_path / "bad_cold_warmup.json"
        bad_path.write_text(json.dumps(raw), encoding="utf-8")

        with pytest.raises(ContractValidationError) as exc_info:
            validate_paired_plan_file(bad_path, repo_root=REPO_ROOT)
        assert "E_PAIRED_COLD_WARMUP_FORBIDDEN" in exc_info.value.codes


class TestPairedExecutionCompareAndReport:
    def test_small_real_paired_session_compare_and_static_reports(self, tmp_path: Path) -> None:
        # Prepare isolated B02 fixture
        b02_plan = validate_plan_file(B02_PLAN_PATH)
        manifests_dir = tmp_path / "manifests"
        build_frame_id_fixture(
            b02_plan,
            output_dir=tmp_path / "fixtures_cache",
            manifests_dir=manifests_dir,
        )

        # Create a fast 2-pair, 1-warmup paired plan for integration speed
        raw = json.loads(PILOT_PLAN_PATH.read_text(encoding="utf-8"))
        raw["id"] = "TEST-B02-PAIRED"
        raw["warmup_runs_per_candidate"] = 1
        raw["pairs"] = 2
        raw["bootstrap_iterations"] = 500
        plan_path = tmp_path / "paired_small.json"
        plan_path.write_text(json.dumps(raw), encoding="utf-8")

        runs_dir = tmp_path / "runs"
        session = execute_paired_plan(
            paired_plan_path=plan_path,
            manifests_dir=manifests_dir,
            runs_dir=runs_dir,
            repo_root=REPO_ROOT,
        )
        assert session.session_dir.is_dir()
        assert (session.session_dir / "paired_session.json").is_file()
        assert len(session.warmup_runs) == 2
        assert len(session.pair_records) == 2

        comparison = compare_paired_session(session.session_dir)
        assert (session.session_dir / "comparison.json").is_file()
        assert comparison["paired_plan_id"] == "TEST-B02-PAIRED"
        assert comparison["statistical_comparison"]["paired_count"] == 2
        assert comparison["statistical_comparison"]["scope"] == "single_project_repeatability"
        assert comparison["baseline_completion"]["passed_requests"] == 2
        assert comparison["candidate_completion"]["passed_requests"] == 2
        assert comparison["instrumentation_overhead_pct"] is not None

        # Render static HTML & Markdown without recalculating metrics
        html_path = tmp_path / "report.html"
        md_path = tmp_path / "report.md"
        html_text = render_html_report(comparison, output_path=html_path)
        md_text = render_markdown_report(comparison, output_path=md_path)
        assert html_path.is_file()
        assert md_path.is_file()

        # Automatic verification that rendered HTML matches source JSON values
        mismatch = verify_rendered_report_matches_json(comparison, html_text)
        assert mismatch == []
        assert comparison["statistical_comparison"]["verdict"] in md_text
        assert comparison["paired_plan_sha256"] in html_text

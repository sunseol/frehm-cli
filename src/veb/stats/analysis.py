"""T09 Statistical analysis engine for VEB.

Implements:
- Project-clustered paired bootstrap 95% confidence intervals (baseline - candidate)
- 5-way verdicts: SUPERIOR, EQUIVALENT, INFERIOR, INCONCLUSIVE, INVALID
- Exact one-sided binomial lower bounds (zero-failure & Clopper-Pearson)
- Request completion & retry-aware failure rates (excluding INVALID_RUN from valid denominator)
- Holm-Bonferroni multiple comparison adjustment
- Multi-objective Pareto frontier detection
- Guarded weighted score calculation (sum=1.0, unique metrics, explicit direction)
"""

from __future__ import annotations

import math
import random
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
from statistics import median
from typing import Any, Mapping, Sequence


class StatsInputError(ValueError):
    """Raised when statistical inputs violate unit, simulation, or weighting invariants."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"[{code}] {message}")


@dataclass(frozen=True)
class PairedObservation:
    pair_id: str
    project_id: str
    baseline_value: float | None
    candidate_value: float | None
    unit: str
    baseline_status: str = "PASS"
    candidate_status: str = "PASS"
    simulated: bool = False
    source_hash: str | None = None
    lineage_group: str | None = None


@dataclass(frozen=True)
class PairedDescriptiveStats:
    planned_pairs: int
    valid_pairs: int
    missing_pairs: int
    raw_project_id_count: int
    independent_source_count: int
    unit: str | None
    median_diff: float | None
    baseline_median: float | None
    candidate_median: float | None
    baseline_p95: float | None
    baseline_p99: float | None
    candidate_p95: float | None
    candidate_p99: float | None
    effect_size_pct: float | None
    exclusion_reasons: dict[str, int]
    provenance_verified: bool = False
    independence_conflicts: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "planned_pairs": self.planned_pairs,
            "valid_pairs": self.valid_pairs,
            "missing_pairs": self.missing_pairs,
            "raw_project_id_count": self.raw_project_id_count,
            "independent_source_count": self.independent_source_count,
            "provenance_verified": self.provenance_verified,
            "independence_conflicts": list(self.independence_conflicts),
            "unit": self.unit,
            "median_diff": self.median_diff,
            "baseline_median": self.baseline_median,
            "candidate_median": self.candidate_median,
            "baseline_p95": self.baseline_p95,
            "baseline_p99": self.baseline_p99,
            "candidate_p95": self.candidate_p95,
            "candidate_p99": self.candidate_p99,
            "effect_size_pct": self.effect_size_pct,
            "exclusion_reasons": dict(self.exclusion_reasons),
        }


@dataclass(frozen=True)
class PairedComparisonResult:
    verdict: str  # SUPERIOR, EQUIVALENT, INFERIOR, INCONCLUSIVE, INVALID
    unit: str | None
    delta: float
    scope: str  # "multi_project" or "single_project_repeatability" or "empty"
    generalizable: bool
    paired_count: int
    project_count: int
    missing_pairs: int
    median_diff: float | None
    ci_low: float | None
    ci_high: float | None
    ci_level: float
    bootstrap_iterations: int
    bootstrap_seed: int
    baseline_median: float | None
    candidate_median: float | None
    baseline_p95: float | None
    baseline_p99: float | None
    candidate_p95: float | None
    candidate_p99: float | None
    effect_size_pct: float | None
    invalid_reason: str | None = None
    planned_pairs: int = 0
    raw_project_id_count: int = 0
    independent_source_count: int = 0
    exclusion_reasons: dict[str, int] | None = None
    qualification_passed: bool = False
    official_eligible: bool = False
    analysis_purpose: str = "exploratory"
    verdict_reason_code: str = "OK"
    generalization_scope: str = "none"
    provenance_verified: bool = False
    independence_conflicts: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "verdict_reason_code": self.verdict_reason_code,
            "unit": self.unit,
            "delta": self.delta,
            "scope": self.scope,
            "generalizable": self.generalizable,
            "generalization_scope": self.generalization_scope,
            "analysis_purpose": self.analysis_purpose,
            "official_eligible": self.official_eligible,
            "qualification_passed": self.qualification_passed,
            "provenance_verified": self.provenance_verified,
            "independence_conflicts": list(self.independence_conflicts),
            "planned_pairs": self.planned_pairs,
            "paired_count": self.paired_count,
            "project_count": self.project_count,
            "raw_project_id_count": self.raw_project_id_count,
            "independent_source_count": self.independent_source_count,
            "missing_pairs": self.missing_pairs,
            "exclusion_reasons": dict(self.exclusion_reasons or {}),
            "median_diff": self.median_diff,
            "ci_low": self.ci_low,
            "ci_high": self.ci_high,
            "ci_level": self.ci_level,
            "bootstrap_iterations": self.bootstrap_iterations,
            "bootstrap_seed": self.bootstrap_seed,
            "baseline_median": self.baseline_median,
            "candidate_median": self.candidate_median,
            "baseline_p95": self.baseline_p95,
            "baseline_p99": self.baseline_p99,
            "candidate_p95": self.candidate_p95,
            "candidate_p99": self.candidate_p99,
            "effect_size_pct": self.effect_size_pct,
            "invalid_reason": self.invalid_reason,
        }


def _is_finite_number(val: float | None) -> bool:
    return val is not None and isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val)


def percentile(values: Sequence[float], q: float) -> float | None:
    """Linear-interpolated percentile (0 <= q <= 100) using sorted values."""
    if not values:
        return None
    if not (0.0 <= q <= 100.0):
        raise ValueError(f"q must be in [0, 100], got {q}")
    s = sorted(values)
    if len(s) == 1:
        return float(s[0])
    pos = (len(s) - 1) * (q / 100.0)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return float(s[lo])
    frac = pos - lo
    return float(s[lo] + (s[hi] - s[lo]) * frac)


def _norm_token(value: str | None) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        return stripped if stripped else None
    return None


def _cluster_independent_sources(
    valid_pairs: Sequence[PairedObservation],
) -> tuple[dict[str, list[float]], bool, tuple[str, ...]]:
    """Transitively merge observations sharing source_hash, lineage_group, or project_id.

    Uses union-find so that identical source_hash values cannot be split across distinct
    lineage_group labels, and transitive chains (A~B by hash, B~C by lineage) collapse into
    a single independent source cluster. Also detects intrinsic metadata contradictions and
    verifies whether every valid observation carries non-empty source_hash provenance.
    """
    n = len(valid_pairs)
    if n == 0:
        return {}, False, ()

    parent = list(range(n))

    def _find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def _union(a: int, b: int) -> None:
        ra, rb = _find(a), _find(b)
        if ra != rb:
            if ra < rb:
                parent[rb] = ra
            else:
                parent[ra] = rb

    first_by_hash: dict[str, int] = {}
    first_by_lineage: dict[str, int] = {}
    first_by_project: dict[str, int] = {}

    hash_to_lineages: dict[str, set[str]] = defaultdict(set)
    project_to_hashes: dict[str, set[str]] = defaultdict(set)
    project_to_lineages: dict[str, set[str]] = defaultdict(set)

    all_have_source_hash = True

    for idx, obs in enumerate(valid_pairs):
        src_hash = _norm_token(obs.source_hash)
        lineage = _norm_token(obs.lineage_group)
        project = _norm_token(obs.project_id)

        if src_hash is None:
            all_have_source_hash = False
        else:
            if src_hash in first_by_hash:
                _union(idx, first_by_hash[src_hash])
            else:
                first_by_hash[src_hash] = idx
            if lineage is not None:
                hash_to_lineages[src_hash].add(lineage)

        if lineage is not None:
            if lineage in first_by_lineage:
                _union(idx, first_by_lineage[lineage])
            else:
                first_by_lineage[lineage] = idx

        if project is not None:
            if project in first_by_project:
                _union(idx, first_by_project[project])
            else:
                first_by_project[project] = idx
            if src_hash is not None:
                project_to_hashes[project].add(src_hash)
            if lineage is not None:
                project_to_lineages[project].add(lineage)

    conflicts: list[str] = []
    for src_hash, lineages in sorted(hash_to_lineages.items()):
        if len(lineages) > 1:
            conflicts.append(
                f"source_hash '{src_hash[:16]}' claimed under conflicting lineage_groups: {sorted(lineages)}"
            )
    for project, hashes in sorted(project_to_hashes.items()):
        if len(hashes) > 1:
            conflicts.append(
                f"project_id '{project}' associated with multiple source_hashes: {sorted(h[:16] for h in hashes)}"
            )
    for project, lineages in sorted(project_to_lineages.items()):
        if len(lineages) > 1:
            conflicts.append(
                f"project_id '{project}' associated with conflicting lineage_groups: {sorted(lineages)}"
            )

    by_group: dict[str, list[float]] = {}
    for idx, obs in enumerate(valid_pairs):
        root = _find(idx)
        key = f"cluster:{root}"
        b_val = float(obs.baseline_value)  # type: ignore[arg-type]
        c_val = float(obs.candidate_value)  # type: ignore[arg-type]
        diff = b_val - c_val  # positive => candidate is faster (lower time/cost)
        by_group.setdefault(key, []).append(diff)

    return by_group, all_have_source_hash, tuple(conflicts)


def compute_paired_descriptive_stats(
    observations: Sequence[PairedObservation],
) -> tuple[PairedDescriptiveStats, list[PairedObservation], dict[str, list[float]]]:
    """Compute purely descriptive statistics separated from official qualification decisions."""
    units = {o.unit for o in observations if o.unit}
    unit = next(iter(units), None)

    valid_pairs: list[PairedObservation] = []
    exclusion_reasons: dict[str, int] = {}

    for obs in observations:
        reasons: list[str] = []
        if obs.baseline_status != "PASS":
            reasons.append(f"baseline_status_{obs.baseline_status}")
        if obs.candidate_status != "PASS":
            reasons.append(f"candidate_status_{obs.candidate_status}")
        if not reasons:
            if not _is_finite_number(obs.baseline_value):
                reasons.append("baseline_value_missing_or_nonfinite")
            if not _is_finite_number(obs.candidate_value):
                reasons.append("candidate_value_missing_or_nonfinite")

        if reasons:
            for r in reasons:
                exclusion_reasons[r] = exclusion_reasons.get(r, 0) + 1
        else:
            valid_pairs.append(obs)

    by_group, provenance_verified, intrinsic_conflicts = _cluster_independent_sources(valid_pairs)
    raw_project_ids: set[str] = set()
    baselines: list[float] = []
    candidates: list[float] = []

    for obs in valid_pairs:
        b_val = float(obs.baseline_value)  # type: ignore[arg-type]
        c_val = float(obs.candidate_value)  # type: ignore[arg-type]
        raw_project_ids.add(obs.project_id)
        baselines.append(b_val)
        candidates.append(c_val)

    if valid_pairs:
        group_medians = [float(median(diffs)) for diffs in by_group.values()]
        point_median: float | None = float(median(group_medians))
        base_med: float | None = float(median(baselines))
        cand_med: float | None = float(median(candidates))
        effect_size_pct: float | None = (
            ((point_median / base_med) * 100.0) if base_med != 0.0 else None
        )
        b_p95 = percentile(baselines, 95.0)
        b_p99 = percentile(baselines, 99.0)
        c_p95 = percentile(candidates, 95.0)
        c_p99 = percentile(candidates, 99.0)
    else:
        point_median = None
        base_med = None
        cand_med = None
        effect_size_pct = None
        b_p95 = b_p99 = c_p95 = c_p99 = None

    desc = PairedDescriptiveStats(
        planned_pairs=len(observations),
        valid_pairs=len(valid_pairs),
        missing_pairs=len(observations) - len(valid_pairs),
        raw_project_id_count=len(raw_project_ids),
        independent_source_count=len(by_group),
        unit=unit,
        median_diff=point_median,
        baseline_median=base_med,
        candidate_median=cand_med,
        baseline_p95=b_p95,
        baseline_p99=b_p99,
        candidate_p95=c_p95,
        candidate_p99=c_p99,
        effect_size_pct=effect_size_pct,
        exclusion_reasons=exclusion_reasons,
        provenance_verified=provenance_verified,
        independence_conflicts=intrinsic_conflicts,
    )
    return desc, valid_pairs, by_group


def compare_paired_observations(
    observations: Sequence[PairedObservation],
    *,
    delta: float,
    ci_level: float = 0.95,
    bootstrap_iterations: int = 2000,
    seed: int = 42,
    experiment_valid: bool = True,
    invalid_reason: str | None = None,
    allow_simulated: bool = False,
    min_valid_pairs: int = 5,
    min_independent_projects: int = 5,
    max_missing_pair_ratio: float = 0.0,
    required_pass_rate: float = 1.0,
    official_plan_verified: bool = False,
    analysis_purpose: str | None = None,
    independence_verified: bool = False,
    representativeness_verified: bool = False,
    generalization_scope: str | None = None,
) -> PairedComparisonResult:
    """Compare paired baseline vs candidate measurements (baseline - candidate > 0 => candidate faster).

    Enforces 4-stage judgment order (P0-C §3.4):
      1. Contract & evidence validity -> INVALID
      2. Mandatory quality & success qualification -> INCONCLUSIVE (E_QUALIFICATION_FAILED)
      3. Valid sample size, missingness & independence/representativeness -> INCONCLUSIVE
      4. Project-clustered paired bootstrap difference estimation -> SUPERIOR/INFERIOR/EQUIVALENT/INCONCLUSIVE
    """
    # Stage 1: Contract & Input Validation
    if delta < 0:
        raise StatsInputError("E_STATS_INVALID_DELTA", f"delta must be >= 0, got {delta}")
    if not (0.5 <= ci_level < 1.0):
        raise StatsInputError("E_STATS_INVALID_CI_LEVEL", f"ci_level must be in [0.5, 1.0), got {ci_level}")
    if bootstrap_iterations < 100:
        raise StatsInputError("E_STATS_BOOTSTRAP_TOO_SMALL", "bootstrap_iterations must be >= 100")

    seen_pair_ids: set[str] = set()
    for obs in observations:
        if obs.pair_id in seen_pair_ids:
            raise StatsInputError(
                "E_STATS_DUPLICATE_PAIR_ID",
                f"Duplicate pair_id detected in paired observations: '{obs.pair_id}'",
            )
        seen_pair_ids.add(obs.pair_id)

    units = {o.unit for o in observations if o.unit}
    if len(units) > 1:
        raise StatsInputError(
            "E_STATS_UNIT_MISMATCH",
            f"Mixed measurement units detected in paired observations: {sorted(units)}",
        )
    unit = next(iter(units), None)

    if not allow_simulated and any(o.simulated for o in observations):
        raise StatsInputError(
            "E_STATS_SIMULATED_EXCLUDED",
            "Simulated observations are excluded from official statistical comparisons",
        )

    purpose = analysis_purpose or ("official_comparison" if official_plan_verified else "exploratory")
    gen_scope = generalization_scope or "none"

    if not experiment_valid:
        return PairedComparisonResult(
            verdict="INVALID",
            verdict_reason_code="E_EXPERIMENT_INVALID",
            unit=unit,
            delta=delta,
            scope="empty",
            generalizable=False,
            generalization_scope="none",
            analysis_purpose=purpose,
            official_eligible=False,
            qualification_passed=False,
            planned_pairs=len(observations),
            paired_count=0,
            project_count=0,
            raw_project_id_count=0,
            independent_source_count=0,
            missing_pairs=len(observations),
            exclusion_reasons={"experiment_invalid": len(observations)},
            median_diff=None,
            ci_low=None,
            ci_high=None,
            ci_level=ci_level,
            bootstrap_iterations=bootstrap_iterations,
            bootstrap_seed=seed,
            baseline_median=None,
            candidate_median=None,
            baseline_p95=None,
            baseline_p99=None,
            candidate_p95=None,
            candidate_p99=None,
            effect_size_pct=None,
            invalid_reason=invalid_reason or "Experiment validity condition violated",
        )

    # Compute descriptive statistics cleanly separated from decision gating
    desc, valid_pairs, by_group = compute_paired_descriptive_stats(observations)
    planned_pairs = desc.planned_pairs
    independent_count = desc.independent_source_count
    provenance_verified = desc.provenance_verified

    all_conflicts = list(desc.independence_conflicts)
    if independence_verified and desc.raw_project_id_count > independent_count:
        all_conflicts.append(
            f"independence_verified=True contradicts provenance: {desc.raw_project_id_count} "
            f"distinct project_ids collapsed into {independent_count} independent source cluster(s)"
        )
    independence_conflicts = tuple(all_conflicts)

    # Observations lacking source_hash provenance are strictly exploratory regardless of caller flags.
    requested_official = bool(
        official_plan_verified and purpose == "official_comparison"
    )
    effective_purpose = (
        "exploratory"
        if (valid_pairs and not provenance_verified)
        else purpose
    )

    if independent_count == 0:
        scope = "empty"
    elif independent_count == 1:
        scope = "single_project_repeatability"
    else:
        scope = "multi_project"

    def _build_gated_result(
        verdict: str,
        reason_code: str,
        *,
        qual_passed: bool,
        official_ok: bool,
        can_generalize: bool,
        ci_lo: float | None,
        ci_hi: float | None,
    ) -> PairedComparisonResult:
        return PairedComparisonResult(
            verdict=verdict,
            verdict_reason_code=reason_code,
            unit=desc.unit,
            delta=delta,
            scope=scope,
            generalizable=can_generalize,
            generalization_scope=gen_scope if can_generalize else "none",
            analysis_purpose=effective_purpose,
            official_eligible=official_ok,
            qualification_passed=qual_passed,
            provenance_verified=provenance_verified,
            independence_conflicts=independence_conflicts,
            planned_pairs=planned_pairs,
            paired_count=desc.valid_pairs,
            project_count=independent_count,
            raw_project_id_count=desc.raw_project_id_count,
            independent_source_count=independent_count,
            missing_pairs=desc.missing_pairs,
            exclusion_reasons=desc.exclusion_reasons,
            median_diff=desc.median_diff,
            ci_low=ci_lo,
            ci_high=ci_hi,
            ci_level=ci_level,
            bootstrap_iterations=bootstrap_iterations,
            bootstrap_seed=seed,
            baseline_median=desc.baseline_median,
            candidate_median=desc.candidate_median,
            baseline_p95=desc.baseline_p95,
            baseline_p99=desc.baseline_p99,
            candidate_p95=desc.candidate_p95,
            candidate_p99=desc.candidate_p99,
            effect_size_pct=desc.effect_size_pct,
        )

    # Stage 2: Mandatory Quality & Success Qualification
    if planned_pairs == 0:
        return _build_gated_result(
            "INCONCLUSIVE",
            "E_NO_OBSERVATIONS",
            qual_passed=False,
            official_ok=False,
            can_generalize=False,
            ci_lo=None,
            ci_hi=None,
        )

    non_invalid_baseline = [o for o in observations if o.baseline_status != "INVALID_RUN"]
    non_invalid_candidate = [o for o in observations if o.candidate_status != "INVALID_RUN"]
    b_pass_rate = (
        sum(1 for o in non_invalid_baseline if o.baseline_status == "PASS") / len(non_invalid_baseline)
        if non_invalid_baseline
        else 0.0
    )
    c_pass_rate = (
        sum(1 for o in non_invalid_candidate if o.candidate_status == "PASS") / len(non_invalid_candidate)
        if non_invalid_candidate
        else 0.0
    )

    if b_pass_rate < required_pass_rate or c_pass_rate < required_pass_rate:
        return _build_gated_result(
            "INCONCLUSIVE",
            "E_QUALIFICATION_FAILED",
            qual_passed=False,
            official_ok=False,
            can_generalize=False,
            ci_lo=None,
            ci_hi=None,
        )

    if not valid_pairs:
        return _build_gated_result(
            "INCONCLUSIVE",
            "E_NO_VALID_PAIRS",
            qual_passed=False,
            official_ok=False,
            can_generalize=False,
            ci_lo=None,
            ci_hi=None,
        )

    # Stage 3: Valid Sample Size, Missingness, Provenance & Independent Source Sufficiency
    missing_ratio = desc.missing_pairs / planned_pairs
    if missing_ratio > max_missing_pair_ratio:
        return _build_gated_result(
            "INCONCLUSIVE",
            "E_EXCESSIVE_MISSING_PAIRS",
            qual_passed=True,
            official_ok=False,
            can_generalize=False,
            ci_lo=None,
            ci_hi=None,
        )

    # Data contradictions override caller verification flags; exclude from official judgment until reviewed.
    if independence_conflicts and (
        requested_official or official_plan_verified or independence_verified
    ):
        return _build_gated_result(
            "INCONCLUSIVE",
            "E_CONFLICTING_INDEPENDENCE_CLAIMS",
            qual_passed=True,
            official_ok=False,
            can_generalize=False,
            ci_lo=None,
            ci_hi=None,
        )

    # Without source_hash provenance, caller flags cannot elevate project IDs to official/generalizable claims.
    if not provenance_verified and (
        requested_official or independence_verified or representativeness_verified
    ):
        return _build_gated_result(
            "INCONCLUSIVE",
            "E_PROVENANCE_MISSING",
            qual_passed=True,
            official_ok=False,
            can_generalize=False,
            ci_lo=None,
            ci_hi=None,
        )

    # Absolute small-sample protection: 1-2 pairs can never yield SUPERIOR/INFERIOR/EQUIVALENT
    # and n=1 must never emit a zero-width bootstrap CI as precision evidence.
    if desc.valid_pairs < 3:
        return _build_gated_result(
            "INCONCLUSIVE",
            "E_INSUFFICIENT_SAMPLE_SIZE",
            qual_passed=True,
            official_ok=False,
            can_generalize=False,
            ci_lo=None,
            ci_hi=None,
        )

    if desc.valid_pairs < min_valid_pairs:
        return _build_gated_result(
            "INCONCLUSIVE",
            "E_BELOW_MIN_VALID_PAIRS",
            qual_passed=True,
            official_ok=False,
            can_generalize=False,
            ci_lo=None,
            ci_hi=None,
        )

    if independent_count < min_independent_projects:
        return _build_gated_result(
            "INCONCLUSIVE",
            "E_INSUFFICIENT_INDEPENDENT_PROJECTS",
            qual_passed=True,
            official_ok=False,
            can_generalize=False,
            ci_lo=None,
            ci_hi=None,
        )

    # Stage 4: Project-clustered Paired Bootstrap Difference Estimation
    unit_samples = [float(median(diffs)) for diffs in by_group.values()]
    n = len(unit_samples)
    if n < 2:
        return _build_gated_result(
            "INCONCLUSIVE",
            "E_INSUFFICIENT_INDEPENDENT_PROJECTS",
            qual_passed=True,
            official_ok=False,
            can_generalize=False,
            ci_lo=None,
            ci_hi=None,
        )

    rng = random.Random(seed)
    boot_medians: list[float] = []
    for _ in range(bootstrap_iterations):
        sample = [unit_samples[rng.randrange(n)] for _ in range(n)]
        boot_medians.append(float(median(sample)))

    alpha = 1.0 - ci_level
    ci_low = percentile(boot_medians, (alpha / 2.0) * 100.0)
    ci_high = percentile(boot_medians, (1.0 - alpha / 2.0) * 100.0)
    assert ci_low is not None and ci_high is not None

    if ci_low > delta:
        verdict = "SUPERIOR"
        reason_code = "OK_SUPERIOR"
    elif ci_high < -delta:
        verdict = "INFERIOR"
        reason_code = "OK_INFERIOR"
    elif ci_low >= -delta and ci_high <= delta:
        verdict = "EQUIVALENT"
        reason_code = "OK_EQUIVALENT"
    else:
        verdict = "INCONCLUSIVE"
        reason_code = "E_CI_STRADDLES_DELTA"

    official_ok = bool(
        official_plan_verified
        and effective_purpose == "official_comparison"
        and provenance_verified
        and not independence_conflicts
    )
    can_generalize = bool(
        official_ok
        and independence_verified
        and representativeness_verified
        and provenance_verified
        and not independence_conflicts
        and generalization_scope
        and generalization_scope != "none"
        and independent_count >= min_independent_projects
        and desc.valid_pairs >= min_valid_pairs
    )
    return _build_gated_result(
        verdict,
        reason_code,
        qual_passed=True,
        official_ok=official_ok,
        can_generalize=can_generalize,
        ci_lo=ci_low,
        ci_hi=ci_high,
    )


def _binomial_upper_tail(k: int, n: int, p: float) -> float:
    """Compute P(X >= k) for X ~ Binomial(n, p) using log-gamma stability."""
    if p <= 0.0:
        return 0.0 if k > 0 else 1.0
    if p >= 1.0:
        return 1.0
    log_p = math.log(p)
    log_q = math.log1p(-p)
    lg_n1 = math.lgamma(n + 1)

    def _sum_range(start: int, end: int) -> float:
        log_terms = [
            lg_n1 - math.lgamma(i + 1) - math.lgamma(n - i + 1) + i * log_p + (n - i) * log_q
            for i in range(start, end)
        ]
        m = max(log_terms)
        return math.exp(m) * sum(math.exp(t - m) for t in log_terms)

    if k > n // 2:
        return min(1.0, max(0.0, _sum_range(k, n + 1)))
    return min(1.0, max(0.0, 1.0 - _sum_range(0, k)))


def one_sided_binomial_lower_bound(
    *, successes: int, trials: int, confidence: float = 0.95
) -> float:
    """Exact one-sided Clopper-Pearson lower confidence bound for binomial success probability."""
    if trials <= 0:
        raise StatsInputError("E_STATS_INVALID_TRIALS", f"trials must be > 0, got {trials}")
    if not (0 <= successes <= trials):
        raise StatsInputError(
            "E_STATS_INVALID_SUCCESSES",
            f"successes ({successes}) must be in [0, {trials}]",
        )
    if not (0.0 < confidence < 1.0):
        raise StatsInputError(
            "E_STATS_INVALID_CONFIDENCE",
            f"confidence must be in (0, 1), got {confidence}",
        )

    alpha = 1.0 - confidence
    if successes == 0:
        return 0.0
    if successes == trials:
        return alpha ** (1.0 / trials)

    lo = 0.0
    hi = successes / trials
    for _ in range(80):
        mid = (lo + hi) / 2.0
        if _binomial_upper_tail(successes, trials, mid) < alpha:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2.0


@dataclass(frozen=True)
class RequestOutcome:
    request_id: str
    attempt_statuses: tuple[str, ...]


@dataclass(frozen=True)
class CompletionStats:
    planned_requests: int
    invalid_requests: int
    valid_requests: int
    passed_requests: int
    failed_requests: int
    error_requests: int
    timeout_requests: int
    unsupported_requests: int
    first_attempt_passed: int
    total_attempts: int
    failed_attempts: int
    final_completion_rate: float | None
    first_attempt_success_rate: float | None
    attempt_failure_rate: float | None
    one_sided_95_lower_bound: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "planned_requests": self.planned_requests,
            "invalid_requests": self.invalid_requests,
            "valid_requests": self.valid_requests,
            "passed_requests": self.passed_requests,
            "failed_requests": self.failed_requests,
            "error_requests": self.error_requests,
            "timeout_requests": self.timeout_requests,
            "unsupported_requests": self.unsupported_requests,
            "first_attempt_passed": self.first_attempt_passed,
            "total_attempts": self.total_attempts,
            "failed_attempts": self.failed_attempts,
            "final_completion_rate": self.final_completion_rate,
            "first_attempt_success_rate": self.first_attempt_success_rate,
            "attempt_failure_rate": self.attempt_failure_rate,
            "one_sided_95_lower_bound": self.one_sided_95_lower_bound,
        }


def compute_completion_stats(outcomes: Sequence[RequestOutcome]) -> CompletionStats:
    """Compute completion rate, first-attempt rate, retry attempt failure rate, and 95% lower bound."""
    planned = len(outcomes)
    invalid = 0
    passed = 0
    failed = 0
    error = 0
    timeout = 0
    unsupported = 0
    first_passed = 0
    total_attempts = 0
    failed_attempts = 0

    for item in outcomes:
        if not item.attempt_statuses:
            invalid += 1
            continue
        final_status = item.attempt_statuses[-1]
        if final_status == "INVALID_RUN":
            invalid += 1
            continue

        # Valid request: keep UNSUPPORTED, FAIL, ERROR, TIMEOUT in valid denominator
        total_attempts += len(item.attempt_statuses)
        failed_attempts += sum(1 for st in item.attempt_statuses if st != "PASS")
        if item.attempt_statuses[0] == "PASS":
            first_passed += 1

        if final_status == "PASS":
            passed += 1
        elif final_status == "FAIL":
            failed += 1
        elif final_status == "ERROR":
            error += 1
        elif final_status == "TIMEOUT":
            timeout += 1
        elif final_status == "UNSUPPORTED":
            unsupported += 1
        else:
            failed += 1

    valid = planned - invalid
    if valid <= 0:
        return CompletionStats(
            planned_requests=planned,
            invalid_requests=invalid,
            valid_requests=0,
            passed_requests=0,
            failed_requests=0,
            error_requests=0,
            timeout_requests=0,
            unsupported_requests=0,
            first_attempt_passed=0,
            total_attempts=0,
            failed_attempts=0,
            final_completion_rate=None,
            first_attempt_success_rate=None,
            attempt_failure_rate=None,
            one_sided_95_lower_bound=None,
        )

    return CompletionStats(
        planned_requests=planned,
        invalid_requests=invalid,
        valid_requests=valid,
        passed_requests=passed,
        failed_requests=failed,
        error_requests=error,
        timeout_requests=timeout,
        unsupported_requests=unsupported,
        first_attempt_passed=first_passed,
        total_attempts=total_attempts,
        failed_attempts=failed_attempts,
        final_completion_rate=passed / valid,
        first_attempt_success_rate=first_passed / valid,
        attempt_failure_rate=(failed_attempts / total_attempts) if total_attempts > 0 else None,
        one_sided_95_lower_bound=one_sided_binomial_lower_bound(
            successes=passed, trials=valid, confidence=0.95
        ),
    )


def holm_bonferroni_adjust(
    p_values: Mapping[str, float], *, alpha: float = 0.05
) -> dict[str, dict[str, Any]]:
    """Apply step-down Holm-Bonferroni family-wise error rate adjustment."""
    if not (0.0 < alpha < 1.0):
        raise StatsInputError("E_STATS_INVALID_ALPHA", f"alpha must be in (0, 1), got {alpha}")
    items = list(p_values.items())
    for key, p in items:
        if not (0.0 <= p <= 1.0):
            raise StatsInputError("E_STATS_INVALID_PVALUE", f"p-value for '{key}' out of [0, 1]: {p}")

    m = len(items)
    ordered = sorted(items, key=lambda kv: kv[1])
    results: dict[str, dict[str, Any]] = {}
    running_max = 0.0
    still_rejecting = True

    for rank, (key, raw_p) in enumerate(ordered):
        mult = m - rank
        adj = min(1.0, max(running_max, raw_p * mult))
        running_max = adj
        if still_rejecting and adj <= alpha:
            rejected = True
        else:
            rejected = False
            still_rejecting = False
        results[key] = {
            "raw_p": raw_p,
            "adjusted_p": adj,
            "rejected": rejected,
            "alpha": alpha,
            "method": "holm-bonferroni",
        }
    return results


def pareto_frontier(
    candidates: Sequence[Mapping[str, Any]],
    *,
    objectives: Mapping[str, str],
    id_key: str = "engine",
) -> tuple[list[str], dict[str, list[str]]]:
    """Identify non-dominated Pareto-optimal candidates and which candidates dominate each inferior one."""
    valid_dirs = {"higher_is_better", "lower_is_better"}
    for obj, direction in objectives.items():
        if direction not in valid_dirs:
            raise StatsInputError(
                "E_STATS_DIRECTION_INVALID",
                f"Invalid direction '{direction}' for objective '{obj}'",
            )

    def dominates(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
        strictly_better = False
        for obj, direction in objectives.items():
            va = float(a[obj])
            vb = float(b[obj])
            if direction == "higher_is_better":
                if va < vb:
                    return False
                if va > vb:
                    strictly_better = True
            else:
                if va > vb:
                    return False
                if va < vb:
                    strictly_better = True
        return strictly_better

    frontier: list[str] = []
    dominated: dict[str, list[str]] = {}

    for cand in candidates:
        cid = str(cand[id_key])
        dominators = [
            str(other[id_key])
            for other in candidates
            if str(other[id_key]) != cid and dominates(other, cand)
        ]
        if dominators:
            dominated[cid] = dominators
        else:
            frontier.append(cid)

    return frontier, dominated


@dataclass(frozen=True)
class WeightedMetricSpec:
    name: str
    weight: float
    direction: str  # "higher_is_better" or "lower_is_better"


def compute_weighted_score(
    scores: Mapping[str, float],
    specs: Sequence[WeightedMetricSpec],
) -> float:
    """Compute exact weighted sum with strict guards on weight sum, duplicates, and directions."""
    if not specs:
        raise StatsInputError("E_STATS_EMPTY_WEIGHTS", "At least one weighted metric spec is required")

    seen: set[str] = set()
    weight_sum = Decimal("0")
    total = Decimal("0")

    for spec in specs:
        if spec.name in seen:
            raise StatsInputError(
                "E_STATS_DUPLICATE_METRIC",
                f"Duplicate metric '{spec.name}' in weighted score specification",
            )
        seen.add(spec.name)

        if spec.direction not in ("higher_is_better", "lower_is_better"):
            raise StatsInputError(
                "E_STATS_DIRECTION_INVALID",
                f"Invalid direction '{spec.direction}' for metric '{spec.name}'",
            )
        if spec.weight < 0:
            raise StatsInputError(
                "E_STATS_NEGATIVE_WEIGHT",
                f"Weight for '{spec.name}' must be >= 0, got {spec.weight}",
            )
        if spec.name not in scores:
            raise StatsInputError(
                "E_STATS_MISSING_METRIC",
                f"Score value missing for metric '{spec.name}'",
            )
        val = scores[spec.name]
        if not _is_finite_number(val):
            raise StatsInputError(
                "E_STATS_NONFINITE_VALUE",
                f"Score value for '{spec.name}' must be finite, got {val!r}",
            )

        w_dec = Decimal(str(spec.weight))
        weight_sum += w_dec
        v_dec = Decimal(str(val))
        total += w_dec * v_dec

    if abs(weight_sum - Decimal("1")) > Decimal("1e-9"):
        raise StatsInputError(
            "E_STATS_WEIGHT_SUM",
            f"Weights must sum to 1.0, got {float(weight_sum):.12g}",
        )

    return float(total)

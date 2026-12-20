"""Public statistical analysis API (T09)."""

from veb.stats.analysis import (
    CompletionStats,
    PairedComparisonResult,
    PairedDescriptiveStats,
    PairedObservation,
    RequestOutcome,
    StatsInputError,
    WeightedMetricSpec,
    compare_paired_observations,
    compute_completion_stats,
    compute_paired_descriptive_stats,
    compute_weighted_score,
    holm_bonferroni_adjust,
    one_sided_binomial_lower_bound,
    pareto_frontier,
    percentile,
)

__all__ = [
    "CompletionStats",
    "PairedComparisonResult",
    "PairedDescriptiveStats",
    "PairedObservation",
    "RequestOutcome",
    "StatsInputError",
    "WeightedMetricSpec",
    "compare_paired_observations",
    "compute_completion_stats",
    "compute_paired_descriptive_stats",
    "compute_weighted_score",
    "holm_bonferroni_adjust",
    "one_sided_binomial_lower_bound",
    "pareto_frontier",
    "percentile",
]

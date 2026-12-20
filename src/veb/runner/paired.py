"""T10 Paired AB/BA crossover runner and statistical session comparison."""

from __future__ import annotations

import hashlib
import json
import os
import random
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from statistics import median
from typing import Any

from jsonschema import Draft202012Validator

from veb.adapters import get_adapter
from veb.contracts import (
    ContractIssue,
    ContractValidationError,
    ScenarioPlan,
    canonical_plan_bytes,
    plan_sha256,
)
from veb.scenarios import load_any_plan_file
from veb.evidence import verify_evidence_bundle, write_json_atomic, write_text_atomic
from veb.metrics import compute_measurement_overhead_pct
from veb.runner.executor import RunConfig, RunExecutionContext, RunResult, execute_run
from veb.stats import (
    PairedObservation,
    RequestOutcome,
    compare_paired_observations,
    compute_completion_stats,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
PAIRED_SCHEMA_PATH = REPO_ROOT / "schemas" / "paired_plan.schema.json"


@dataclass(frozen=True)
class ArmSpec:
    label: str
    engine: str
    instrumentation_mode: str
    cache_mode: str

    def to_dict(self) -> dict[str, str]:
        return {
            "label": self.label,
            "engine": self.engine,
            "instrumentation_mode": self.instrumentation_mode,
            "cache_mode": self.cache_mode,
        }


@dataclass(frozen=True)
class PairedPlan:
    schema_version: str
    id: str
    comparison_question: str
    scenario_plan_path: Path
    scenario_plan: ScenarioPlan
    baseline: ArmSpec
    candidate: ArmSpec
    warmup_runs_per_candidate: int
    pairs: int
    order_seed: int
    primary_metric: str
    delta: float
    delta_unit: str
    delta_ns: float
    ci_level: float
    bootstrap_iterations: int
    bootstrap_seed: int
    unmeasured_questions: tuple[str, ...]
    sha256: str
    raw: dict[str, Any]
    analysis_purpose: str = "exploratory"
    target_population: str = ""
    project_independence_basis: str = ""
    sample_size_rationale: str = ""
    min_valid_pairs: int = 5
    min_independent_projects: int = 5
    max_missing_pair_ratio: float = 0.0
    required_pass_rate: float = 1.0
    generalization_scope: str = "none"
    independence_verified: bool = False
    representativeness_verified: bool = False


@dataclass(frozen=True)
class PairedSessionResult:
    session_id: str
    session_dir: Path
    paired_plan: PairedPlan
    warmup_runs: tuple[dict[str, Any], ...]
    pair_records: tuple[dict[str, Any], ...]
    session_file: Path


def _convert_delta_to_ns(delta: float, unit: str) -> float:
    if unit == "ns":
        return float(delta)
    if unit == "ms":
        return float(delta) * 1_000_000.0
    if unit == "s":
        return float(delta) * 1_000_000_000.0
    raise ValueError(f"Unsupported delta_unit: {unit}")


def build_balanced_ab_ba_schedule(pairs: int, *, seed: int) -> list[tuple[str, str]]:
    """Build a deterministic, balanced AB/BA execution order for paired comparisons."""
    if pairs < 1:
        raise ValueError(f"pairs must be >= 1, got {pairs}")
    half = pairs // 2
    schedule: list[tuple[str, str]] = [("baseline", "candidate")] * half + [
        ("candidate", "baseline")
    ] * (pairs - half)
    rng = random.Random(seed)
    rng.shuffle(schedule)
    return schedule


def validate_paired_plan_file(
    path: Path,
    *,
    repo_root: Path = REPO_ROOT,
    schema_path: Path = PAIRED_SCHEMA_PATH,
) -> PairedPlan:
    """Validate a paired comparison plan JSON against schema and experimental rules."""
    plan_path = Path(path)
    if not plan_path.is_file():
        raise ContractValidationError(
            [ContractIssue("E_CONTRACT_FILE_NOT_FOUND", f"Paired plan not found: {plan_path}")]
        )
    try:
        raw = json.loads(plan_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ContractValidationError(
            [ContractIssue("E_CONTRACT_INVALID_JSON", f"Invalid JSON in {plan_path}: {exc}")]
        ) from exc

    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    validator = Draft202012Validator(schema)
    schema_errors = sorted(validator.iter_errors(raw), key=lambda e: list(e.absolute_path))
    if schema_errors:
        raise ContractValidationError(
            [
                ContractIssue("E_CONTRACT_SCHEMA", err.message, "$")
                for err in schema_errors
            ]
        )

    issues: list[ContractIssue] = []
    baseline = ArmSpec(**raw["baseline"])
    candidate = ArmSpec(**raw["candidate"])
    warmup = int(raw["warmup_runs_per_candidate"])

    if (baseline.cache_mode == "cold" or candidate.cache_mode == "cold") and warmup > 0:
        issues.append(
            ContractIssue(
                code="E_PAIRED_COLD_WARMUP_FORBIDDEN",
                message=(
                    f"Cold cache trials must not execute warmups (got warmup_runs_per_candidate={warmup})"
                ),
                path="$.warmup_runs_per_candidate",
            )
        )

    scen_raw = Path(raw["scenario_plan"])
    if scen_raw.is_absolute():
        scen_path = scen_raw
    else:
        cand_rel_plan = (plan_path.parent / scen_raw).resolve()
        cand_rel_repo = (repo_root / scen_raw).resolve()
        scen_path = cand_rel_plan if cand_rel_plan.is_file() else cand_rel_repo

    scenario_plan: Any | None = None
    try:
        scenario_plan = load_any_plan_file(scen_path)
    except ContractValidationError as exc:
        issues.extend(exc.issues)

    if issues or scenario_plan is None:
        raise ContractValidationError(issues)

    return PairedPlan(
        schema_version=raw["schema_version"],
        id=raw["id"],
        comparison_question=raw["comparison_question"],
        scenario_plan_path=scen_path,
        scenario_plan=scenario_plan,
        baseline=baseline,
        candidate=candidate,
        warmup_runs_per_candidate=warmup,
        pairs=int(raw["pairs"]),
        order_seed=int(raw["order_seed"]),
        primary_metric=raw["primary_metric"],
        delta=float(raw["delta"]),
        delta_unit=raw["delta_unit"],
        delta_ns=_convert_delta_to_ns(float(raw["delta"]), raw["delta_unit"]),
        ci_level=float(raw["ci_level"]),
        bootstrap_iterations=int(raw["bootstrap_iterations"]),
        bootstrap_seed=int(raw["bootstrap_seed"]),
        unmeasured_questions=tuple(raw["unmeasured_questions"]),
        sha256=plan_sha256(raw),
        raw=raw,
        analysis_purpose=str(raw.get("analysis_purpose", "exploratory")),
        target_population=str(raw.get("target_population", "")),
        project_independence_basis=str(raw.get("project_independence_basis", "")),
        sample_size_rationale=str(raw.get("sample_size_rationale", "")),
        min_valid_pairs=int(raw.get("min_valid_pairs", 5)),
        min_independent_projects=int(raw.get("min_independent_projects", 5)),
        max_missing_pair_ratio=float(raw.get("max_missing_pair_ratio", 0.0)),
        required_pass_rate=float(raw.get("required_pass_rate", 1.0)),
        generalization_scope=str(raw.get("generalization_scope", "none")),
        independence_verified=bool(raw.get("independence_verified", False)),
        representativeness_verified=bool(raw.get("representativeness_verified", False)),
    )


def _extract_metric_value(run_dir: Path, metric_name: str) -> int | float | None:
    metrics_path = run_dir / "metrics.json"
    if not metrics_path.is_file():
        return None
    data = json.loads(metrics_path.read_text(encoding="utf-8"))
    for rec in data.get("records", []):
        if rec.get("metric") == metric_name:
            return rec.get("value")
    return None


def _run_summary_entry(
    res: RunResult,
    arm_label: str,
    *,
    session_dir: Path | None = None,
    allocation_row: dict[str, Any] | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "arm_label": arm_label,
        "run_id": res.run_id,
        "run_dir": str(res.run_dir),
        "engine_name": res.engine_name,
        "status": res.status,
        "reason_code": res.reason_code,
        "reason": res.reason,
        "simulated": res.simulated,
        "export_ns": res.export_ns,
        "validation_ns": res.validation_ns,
        "prepare_ns": _extract_metric_value(res.run_dir, "prepare_ns"),
        "total_workflow_ns": _extract_metric_value(res.run_dir, "total_workflow_ns"),
    }
    if session_dir is not None:
        try:
            entry["run_rel_dir"] = os.path.relpath(res.run_dir, session_dir)
        except ValueError:
            pass
    if allocation_row is not None:
        entry["allocation_id"] = allocation_row["allocation_id"]
        entry["allocation_digest"] = allocation_row["allocation_digest"]
    return entry


def _allocation_row_digest(row: dict[str, Any]) -> str:
    payload = {k: v for k, v in row.items() if k != "allocation_digest"}
    return plan_sha256(payload)


def _build_allocation_table(
    *,
    pplan: PairedPlan,
    session_id: str,
    schedule: list[tuple[str, str]],
    baseline_build: str,
    candidate_build: str,
) -> dict[str, Any]:
    """Build deterministic-structure pre-run allocation table with fresh unique allocation_ids."""
    allocations: list[dict[str, Any]] = []

    def _make_row(
        *,
        phase: str,
        role: str,
        pair_index: int | None,
        warmup_index: int | None,
        order_in_pair: int,
        seed_offset: int,
    ) -> dict[str, Any]:
        spec = pplan.baseline if role == "baseline" else pplan.candidate
        build = baseline_build if role == "baseline" else candidate_build
        row: dict[str, Any] = {
            "paired_plan_sha256": pplan.sha256,
            "scenario_plan_sha256": pplan.scenario_plan.sha256,
            "session_id": session_id,
            "allocation_id": f"alloc-{uuid.uuid4().hex[:16]}",
            "phase": phase,
            "pair_index": pair_index,
            "warmup_index": warmup_index,
            "role": role,
            "order_in_pair": order_in_pair,
            "seed": pplan.order_seed + seed_offset,
            "engine_name": spec.engine,
            "engine_build": build,
            "cache_mode": spec.cache_mode,
            "instrumentation_mode": spec.instrumentation_mode,
        }
        row["allocation_digest"] = _allocation_row_digest(row)
        return row

    for w_idx in range(pplan.warmup_runs_per_candidate):
        for order_idx, role in enumerate(("baseline", "candidate")):
            allocations.append(
                _make_row(
                    phase="warmup",
                    role=role,
                    pair_index=None,
                    warmup_index=w_idx,
                    order_in_pair=order_idx,
                    seed_offset=-(w_idx + 1),
                )
            )

    for pair_idx, (first_role, second_role) in enumerate(schedule):
        for order_idx, step_role in enumerate((first_role, second_role)):
            allocations.append(
                _make_row(
                    phase="measure",
                    role=step_role,
                    pair_index=pair_idx,
                    warmup_index=None,
                    order_in_pair=order_idx,
                    seed_offset=pair_idx,
                )
            )

    return {
        "schema_version": "1.0",
        "session_id": session_id,
        "paired_plan_id": pplan.id,
        "paired_plan_sha256": pplan.sha256,
        "scenario_plan_id": pplan.scenario_plan.id,
        "scenario_plan_sha256": pplan.scenario_plan.sha256,
        "allocations": allocations,
    }


def execute_paired_plan(
    *,
    paired_plan_path: Path,
    manifests_dir: Path,
    runs_dir: Path,
    repo_root: Path = REPO_ROOT,
) -> PairedSessionResult:
    """Execute warmups (if allowed) and balanced AB/BA paired runs with full evidence."""
    pplan = validate_paired_plan_file(paired_plan_path, repo_root=repo_root)
    baseline_adapter = get_adapter(pplan.baseline.engine)
    candidate_adapter = get_adapter(pplan.candidate.engine)
    baseline_info = baseline_adapter.describe()
    candidate_info = candidate_adapter.describe()

    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    session_id = f"{pplan.id}-{ts}-{uuid.uuid4().hex[:8]}"
    session_dir = (Path(runs_dir) / pplan.id / session_id).resolve()
    session_dir.mkdir(parents=True, exist_ok=True)

    # Seal canonical pre-run paired plan and SHA-256 sidecar in separate trusted files before execution
    canonical_plan_path = (session_dir / "paired_plan.canonical.json").resolve()
    canonical_sha_path = (session_dir / "paired_plan.sha256").resolve()
    write_text_atomic(canonical_plan_path, canonical_plan_bytes(pplan.raw).decode("utf-8") + "\n")
    write_text_atomic(canonical_sha_path, f"{pplan.sha256}  {canonical_plan_path.name}\n")

    schedule = build_balanced_ab_ba_schedule(pplan.pairs, seed=pplan.order_seed)

    # Issue and seal pre-run allocation table with fresh unique allocation_ids BEFORE any run executes
    allocation_table = _build_allocation_table(
        pplan=pplan,
        session_id=session_id,
        schedule=schedule,
        baseline_build=baseline_info.build,
        candidate_build=candidate_info.build,
    )
    allocations_sha256 = plan_sha256(allocation_table)
    allocations_path = (session_dir / "paired_allocations.canonical.json").resolve()
    allocations_sha_path = (session_dir / "paired_allocations.sha256").resolve()
    write_text_atomic(
        allocations_path,
        canonical_plan_bytes(allocation_table).decode("utf-8") + "\n",
    )
    write_text_atomic(
        allocations_sha_path,
        f"{allocations_sha256}  {allocations_path.name}\n",
    )

    warmup_alloc_map: dict[tuple[int, str], dict[str, Any]] = {}
    measure_alloc_map: dict[tuple[int, str], dict[str, Any]] = {}
    for row in allocation_table["allocations"]:
        if row["phase"] == "warmup":
            warmup_alloc_map[(int(row["warmup_index"]), str(row["role"]))] = row
        else:
            measure_alloc_map[(int(row["pair_index"]), str(row["role"]))] = row

    def _run_arm(alloc_row: dict[str, Any]) -> RunResult:
        arm_role = str(alloc_row["role"])
        if arm_role == "baseline":
            spec = pplan.baseline
            adapter = baseline_adapter
        else:
            spec = pplan.candidate
            adapter = candidate_adapter
        exec_ctx = RunExecutionContext(
            kind="paired",
            session_id=str(alloc_row["session_id"]),
            allocation_id=str(alloc_row["allocation_id"]),
            allocation_digest=str(alloc_row["allocation_digest"]),
            paired_plan_sha256=str(alloc_row["paired_plan_sha256"]),
            scenario_plan_sha256=str(alloc_row["scenario_plan_sha256"]),
            phase=str(alloc_row["phase"]),
            pair_index=alloc_row["pair_index"],
            warmup_index=alloc_row["warmup_index"],
            role=arm_role,
            order_in_pair=int(alloc_row["order_in_pair"]),
            seed=int(alloc_row["seed"]),
            engine_name=str(alloc_row["engine_name"]),
            engine_build=str(alloc_row["engine_build"]),
            cache_mode=str(alloc_row["cache_mode"]),
            instrumentation_mode=str(alloc_row["instrumentation_mode"]),
        )
        cfg = RunConfig(
            instrumentation_mode=spec.instrumentation_mode,
            cache_mode=spec.cache_mode,
            seed=int(alloc_row["seed"]),
            execution_context=exec_ctx,
        )
        return execute_run(
            plan=pplan.scenario_plan,
            adapter=adapter,
            manifests_dir=manifests_dir,
            runs_dir=runs_dir,
            config=cfg,
        )

    warmup_runs: list[dict[str, Any]] = []
    for w_idx in range(pplan.warmup_runs_per_candidate):
        for role in ("baseline", "candidate"):
            spec = pplan.baseline if role == "baseline" else pplan.candidate
            alloc_row = warmup_alloc_map[(w_idx, role)]
            res = _run_arm(alloc_row)
            entry = _run_summary_entry(
                res, spec.label, session_dir=session_dir, allocation_row=alloc_row
            )
            entry["role"] = role
            entry["warmup_index"] = w_idx
            warmup_runs.append(entry)

    pair_records: list[dict[str, Any]] = []
    for pair_idx, (first_role, second_role) in enumerate(schedule):
        order_tag = "AB" if first_role == "baseline" else "BA"
        pair_results: dict[str, dict[str, Any]] = {}
        for step_role in (first_role, second_role):
            spec = pplan.baseline if step_role == "baseline" else pplan.candidate
            alloc_row = measure_alloc_map[(pair_idx, step_role)]
            res = _run_arm(alloc_row)
            pair_results[step_role] = _run_summary_entry(
                res, spec.label, session_dir=session_dir, allocation_row=alloc_row
            )

        pair_records.append(
            {
                "pair_index": pair_idx,
                "order": order_tag,
                "project_id": pair_results["baseline"].get("project_id", "veb-synthetic-b02"),
                "baseline": pair_results["baseline"],
                "candidate": pair_results["candidate"],
            }
        )

    # Pull machine & environment metadata from first baseline run if available
    env_info: dict[str, Any] = {}
    if pair_records:
        env_path = Path(pair_records[0]["baseline"]["run_dir"]) / "env.json"
        if env_path.is_file():
            env_info = json.loads(env_path.read_text(encoding="utf-8"))

    session_payload = {
        "session_id": session_id,
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "paired_plan_id": pplan.id,
        "paired_plan_sha256": pplan.sha256,
        "paired_plan_canonical_path": str(canonical_plan_path),
        "paired_plan_sha256_path": str(canonical_sha_path),
        "paired_allocations_sha256": allocations_sha256,
        "paired_allocations_path": str(allocations_path),
        "paired_allocations_sha256_path": str(allocations_sha_path),
        "comparison_question": pplan.comparison_question,
        "scenario_plan_id": pplan.scenario_plan.id,
        "scenario_plan_sha256": pplan.scenario_plan.sha256,
        "baseline": pplan.baseline.to_dict(),
        "candidate": pplan.candidate.to_dict(),
        "warmup_runs_per_candidate": pplan.warmup_runs_per_candidate,
        "pairs": pplan.pairs,
        "order_seed": pplan.order_seed,
        "schedule": [list(pair) for pair in schedule],
        "primary_metric": pplan.primary_metric,
        "delta": pplan.delta,
        "delta_unit": pplan.delta_unit,
        "delta_ns": pplan.delta_ns,
        "ci_level": pplan.ci_level,
        "bootstrap_iterations": pplan.bootstrap_iterations,
        "bootstrap_seed": pplan.bootstrap_seed,
        "analysis_purpose": pplan.analysis_purpose,
        "target_population": pplan.target_population,
        "project_independence_basis": pplan.project_independence_basis,
        "sample_size_rationale": pplan.sample_size_rationale,
        "min_valid_pairs": pplan.min_valid_pairs,
        "min_independent_projects": pplan.min_independent_projects,
        "max_missing_pair_ratio": pplan.max_missing_pair_ratio,
        "required_pass_rate": pplan.required_pass_rate,
        "generalization_scope": pplan.generalization_scope,
        "independence_verified": pplan.independence_verified,
        "representativeness_verified": pplan.representativeness_verified,
        "unmeasured_questions": list(pplan.unmeasured_questions),
        "environment": env_info,
        "warmup_runs": warmup_runs,
        "pair_records": pair_records,
    }
    session_file = session_dir / "paired_session.json"
    write_json_atomic(session_file, session_payload)

    return PairedSessionResult(
        session_id=session_id,
        session_dir=session_dir,
        paired_plan=pplan,
        warmup_runs=tuple(warmup_runs),
        pair_records=tuple(pair_records),
        session_file=session_file,
    )


def _extract_input_sha_from_events(run_dir: Path) -> str | None:
    events_path = run_dir / "events.jsonl"
    if not events_path.is_file():
        return None
    for line in events_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        stage = ev.get("stage") or ev.get("event")
        if stage == "input_hash_verified":
            detail = ev.get("detail") or ev.get("payload") or {}
            sha = detail.get("sha256")
            if isinstance(sha, str) and sha:
                return sha
    return None


def _extract_run_started_from_events(run_dir: Path) -> dict[str, Any] | None:
    events_path = run_dir / "events.jsonl"
    if not events_path.is_file():
        return None
    for line in events_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        stage = ev.get("stage") or ev.get("event")
        if stage == "run_started":
            detail = ev.get("detail") or ev.get("payload")
            if isinstance(detail, dict):
                return detail
    return None


def _resolve_session_sidecar_path(sdir: Path, filename: str, recorded_path: Any) -> Path | None:
    """Prefer local sidecar in session_dir (supports folder relocation), then fall back to recorded path."""
    local = sdir / filename
    if local.is_file():
        return local
    if recorded_path:
        p = Path(str(recorded_path))
        if p.is_file():
            return p
    return None


def _resolve_run_dir(sdir: Path, entry: dict[str, Any]) -> Path:
    """Resolve run directory supporting relative paths after archive relocation as well as copied session JSONs."""
    rel = entry.get("run_rel_dir")
    if isinstance(rel, str) and rel:
        rel_cand = (sdir / rel).resolve()
        if rel_cand.is_dir():
            return rel_cand
    raw = entry.get("run_dir", "")
    abs_cand = Path(str(raw)).resolve()
    if abs_cand.is_dir():
        return abs_cand
    if isinstance(rel, str) and rel:
        return (sdir / rel).resolve()
    return abs_cand


def _verify_canonical_plan_against_session(
    sdir: Path, session: dict[str, Any]
) -> tuple[dict[str, Any] | None, str | None, list[dict[str, Any]]]:
    """Recompute paired plan hash from trusted canonical snapshot and verify all session plan fields."""
    failures: list[dict[str, Any]] = []
    plan_file = _resolve_session_sidecar_path(
        sdir, "paired_plan.canonical.json", session.get("paired_plan_canonical_path")
    )
    if plan_file is None:
        failures.append(
            {
                "code": "E_SESSION_PLAN_SNAPSHOT_MISSING",
                "message": "Trusted canonical paired plan snapshot (paired_plan.canonical.json) is missing",
            }
        )
        return None, None, failures

    try:
        canonical_raw = json.loads(plan_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        failures.append(
            {
                "code": "E_SESSION_PLAN_SNAPSHOT_INVALID",
                "message": f"Failed to parse canonical paired plan snapshot {plan_file}: {exc}",
            }
        )
        return None, None, failures

    recomputed_sha = plan_sha256(canonical_raw)

    # Verify companion paired_plan.sha256 sidecar if available
    sha_file = _resolve_session_sidecar_path(
        plan_file.parent, "paired_plan.sha256", session.get("paired_plan_sha256_path")
    )
    if sha_file is not None:
        sidecar_line = sha_file.read_text(encoding="utf-8").strip().split()
        if not sidecar_line or sidecar_line[0] != recomputed_sha:
            failures.append(
                {
                    "code": "E_SESSION_PLAN_SIDECAR_MISMATCH",
                    "message": (
                        f"paired_plan.sha256 sidecar mismatch: expected {recomputed_sha}, "
                        f"got {sidecar_line[0] if sidecar_line else None}"
                    ),
                }
            )

    claimed_sha = session.get("paired_plan_sha256")
    if claimed_sha != recomputed_sha:
        failures.append(
            {
                "code": "E_SESSION_PLAN_HASH_MISMATCH",
                "message": (
                    f"Session paired_plan_sha256 ({claimed_sha}) != recomputed canonical plan hash ({recomputed_sha})"
                ),
            }
        )

    # Cross-check critical pre-registered fields between canonical plan and session
    expected_delta = float(canonical_raw["delta"])
    expected_delta_unit = str(canonical_raw["delta_unit"])
    expected_delta_ns = _convert_delta_to_ns(expected_delta, expected_delta_unit)
    expected_pairs = int(canonical_raw["pairs"])
    expected_order_seed = int(canonical_raw["order_seed"])
    expected_schedule = [
        list(pair) for pair in build_balanced_ab_ba_schedule(expected_pairs, seed=expected_order_seed)
    ]

    field_checks: list[tuple[str, Any, Any]] = [
        ("paired_plan_id", session.get("paired_plan_id"), canonical_raw["id"]),
        ("primary_metric", session.get("primary_metric"), canonical_raw["primary_metric"]),
        ("delta", float(session.get("delta", -1)), expected_delta),
        ("delta_unit", session.get("delta_unit"), expected_delta_unit),
        ("delta_ns", float(session.get("delta_ns", -1)), expected_delta_ns),
        ("pairs", session.get("pairs"), expected_pairs),
        ("order_seed", session.get("order_seed"), expected_order_seed),
        ("ci_level", float(session.get("ci_level", -1)), float(canonical_raw["ci_level"])),
        (
            "bootstrap_iterations",
            session.get("bootstrap_iterations"),
            int(canonical_raw["bootstrap_iterations"]),
        ),
        ("bootstrap_seed", session.get("bootstrap_seed"), int(canonical_raw["bootstrap_seed"])),
        ("baseline", session.get("baseline"), canonical_raw["baseline"]),
        ("candidate", session.get("candidate"), canonical_raw["candidate"]),
        ("schedule", session.get("schedule"), expected_schedule),
        (
            "min_valid_pairs",
            int(session.get("min_valid_pairs", 5)),
            int(canonical_raw.get("min_valid_pairs", 5)),
        ),
        (
            "min_independent_projects",
            int(session.get("min_independent_projects", 5)),
            int(canonical_raw.get("min_independent_projects", 5)),
        ),
        (
            "max_missing_pair_ratio",
            float(session.get("max_missing_pair_ratio", 0.0)),
            float(canonical_raw.get("max_missing_pair_ratio", 0.0)),
        ),
        (
            "required_pass_rate",
            float(session.get("required_pass_rate", 1.0)),
            float(canonical_raw.get("required_pass_rate", 1.0)),
        ),
        (
            "analysis_purpose",
            str(session.get("analysis_purpose", "exploratory")),
            str(canonical_raw.get("analysis_purpose", "exploratory")),
        ),
        (
            "generalization_scope",
            str(session.get("generalization_scope", "none")),
            str(canonical_raw.get("generalization_scope", "none")),
        ),
        (
            "independence_verified",
            bool(session.get("independence_verified", False)),
            bool(canonical_raw.get("independence_verified", False)),
        ),
        (
            "representativeness_verified",
            bool(session.get("representativeness_verified", False)),
            bool(canonical_raw.get("representativeness_verified", False)),
        ),
    ]
    for fname, observed_val, expected_val in field_checks:
        if observed_val != expected_val:
            failures.append(
                {
                    "code": "E_SESSION_PLAN_FIELD_MISMATCH",
                    "field": fname,
                    "expected": expected_val,
                    "observed": observed_val,
                    "message": f"Session field '{fname}' ({observed_val!r}) != canonical plan ({expected_val!r})",
                }
            )

    return canonical_raw, recomputed_sha, failures


def _verify_allocation_table(
    sdir: Path,
    session: dict[str, Any],
    *,
    recomputed_plan_sha: str | None,
    expected_pairs: int,
    expected_order_seed: int,
    expected_arms: dict[str, dict[str, Any]],
    expected_allocation_table_sha256: str | None = None,
    reference_allocation_table_path: Path | None = None,
) -> tuple[dict[tuple[int, str], dict[str, Any]] | None, str | None, bool, list[dict[str, Any]]]:
    """Verify pre-run allocation table, row digests, optional external reference, and schedule binding.

    Returns (measure_alloc_map, recomputed_alloc_sha, is_legacy_no_table, failures).
    """
    failures: list[dict[str, Any]] = []
    alloc_file: Path | None = None
    if reference_allocation_table_path is not None:
        ref_p = Path(reference_allocation_table_path)
        if not ref_p.is_file():
            failures.append(
                {
                    "code": "E_SESSION_ALLOCATION_TABLE_MISSING",
                    "message": f"Reference allocation table not found: {ref_p}",
                }
            )
            return None, None, False, failures
        alloc_file = ref_p
    else:
        alloc_file = _resolve_session_sidecar_path(
            sdir, "paired_allocations.canonical.json", session.get("paired_allocations_path")
        )

    if alloc_file is None:
        if expected_allocation_table_sha256 or session.get("paired_allocations_sha256"):
            failures.append(
                {
                    "code": "E_SESSION_ALLOCATION_TABLE_MISSING",
                    "message": "Pre-run allocation table (paired_allocations.canonical.json) is missing",
                }
            )
            return None, None, False, failures
        # Legacy pre-binding session without allocation table -> exploratory only
        return None, None, True, []

    try:
        alloc_table = json.loads(alloc_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        failures.append(
            {
                "code": "E_SESSION_ALLOCATION_TABLE_INVALID",
                "message": f"Failed to parse allocation table {alloc_file}: {exc}",
            }
        )
        return None, None, False, failures

    recomputed_alloc_sha = plan_sha256(alloc_table)

    sha_file = _resolve_session_sidecar_path(
        alloc_file.parent, "paired_allocations.sha256", session.get("paired_allocations_sha256_path")
    )
    if sha_file is not None:
        sidecar_tokens = sha_file.read_text(encoding="utf-8").strip().split()
        if not sidecar_tokens or sidecar_tokens[0] != recomputed_alloc_sha:
            failures.append(
                {
                    "code": "E_SESSION_ALLOCATION_DIGEST_MISMATCH",
                    "expected": recomputed_alloc_sha,
                    "observed": sidecar_tokens[0] if sidecar_tokens else None,
                    "message": "paired_allocations.sha256 sidecar does not match canonical allocation table",
                }
            )

    if session.get("paired_allocations_sha256") and session.get("paired_allocations_sha256") != recomputed_alloc_sha:
        failures.append(
            {
                "code": "E_SESSION_ALLOCATION_DIGEST_MISMATCH",
                "expected": recomputed_alloc_sha,
                "observed": session.get("paired_allocations_sha256"),
                "message": "Session paired_allocations_sha256 does not match canonical allocation table",
            }
        )

    if expected_allocation_table_sha256 and expected_allocation_table_sha256 != recomputed_alloc_sha:
        failures.append(
            {
                "code": "E_SESSION_ALLOCATION_DIGEST_MISMATCH",
                "expected": expected_allocation_table_sha256,
                "observed": recomputed_alloc_sha,
                "message": "Allocation table SHA-256 does not match external reference digest",
            }
        )

    if alloc_table.get("session_id") != session.get("session_id"):
        failures.append(
            {
                "code": "E_SESSION_RUN_BINDING_MISMATCH",
                "expected": alloc_table.get("session_id"),
                "observed": session.get("session_id"),
                "message": "Session session_id does not match sealed allocation table session_id",
            }
        )

    if recomputed_plan_sha and alloc_table.get("paired_plan_sha256") != recomputed_plan_sha:
        failures.append(
            {
                "code": "E_SESSION_RUN_BINDING_MISMATCH",
                "expected": recomputed_plan_sha,
                "observed": alloc_table.get("paired_plan_sha256"),
                "message": "Allocation table paired_plan_sha256 does not match canonical paired plan",
            }
        )

    expected_schedule = build_balanced_ab_ba_schedule(expected_pairs, seed=expected_order_seed)
    measure_map: dict[tuple[int, str], dict[str, Any]] = {}
    seen_alloc_ids: set[str] = set()

    for row in alloc_table.get("allocations", []):
        aid = str(row.get("allocation_id", ""))
        if not aid or aid in seen_alloc_ids:
            failures.append(
                {
                    "code": "E_SESSION_ALLOCATION_DUPLICATE",
                    "allocation_id": aid,
                    "message": f"Missing or duplicate allocation_id in allocation table: {aid!r}",
                }
            )
        else:
            seen_alloc_ids.add(aid)

        expected_row_digest = _allocation_row_digest(row)
        if row.get("allocation_digest") != expected_row_digest:
            failures.append(
                {
                    "code": "E_SESSION_ALLOCATION_DIGEST_MISMATCH",
                    "allocation_id": aid,
                    "expected": expected_row_digest,
                    "observed": row.get("allocation_digest"),
                    "message": f"Allocation row digest mismatch for {aid}",
                }
            )

        if row.get("phase") == "measure":
            p_idx = row.get("pair_index")
            r_name = row.get("role")
            if not isinstance(p_idx, int) or p_idx < 0 or p_idx >= expected_pairs or r_name not in ("baseline", "candidate"):
                failures.append(
                    {
                        "code": "E_SESSION_ALLOCATION_TABLE_INVALID",
                        "allocation_id": aid,
                        "message": f"Invalid measure allocation slot ({p_idx!r}, {r_name!r})",
                    }
                )
                continue
            slot_key = (p_idx, str(r_name))
            if slot_key in measure_map:
                failures.append(
                    {
                        "code": "E_SESSION_ALLOCATION_DUPLICATE",
                        "pair_index": p_idx,
                        "role": r_name,
                        "message": f"Duplicate measure allocation for slot {slot_key}",
                    }
                )
            else:
                expected_order_in_pair = 0 if expected_schedule[p_idx][0] == r_name else 1
                exp_arm = expected_arms[str(r_name)]
                if (
                    row.get("order_in_pair") != expected_order_in_pair
                    or row.get("seed") != expected_order_seed + p_idx
                    or row.get("engine_name") != exp_arm["engine"]
                    or row.get("cache_mode") != exp_arm["cache_mode"]
                    or row.get("instrumentation_mode") != exp_arm["instrumentation_mode"]
                    or row.get("session_id") != alloc_table.get("session_id")
                ):
                    failures.append(
                        {
                            "code": "E_SESSION_ALLOCATION_TABLE_INVALID",
                            "allocation_id": aid,
                            "pair_index": p_idx,
                            "role": r_name,
                            "message": f"Allocation row {aid} disagrees with canonical paired plan schedule/arm",
                        }
                    )
                measure_map[slot_key] = row

    if len(measure_map) != expected_pairs * 2:
        failures.append(
            {
                "code": "E_SESSION_ALLOCATION_TABLE_INVALID",
                "expected_slots": expected_pairs * 2,
                "observed_slots": len(measure_map),
                "message": "Allocation table measure slots do not match planned pair count 1-to-1",
            }
        )

    return measure_map, recomputed_alloc_sha, False, failures


def compare_paired_session(
    session_dir: Path,
    *,
    expected_allocation_table_sha256: str | None = None,
    reference_allocation_table_path: Path | None = None,
) -> dict[str, Any]:
    """Compute T09/P0-C/R1 statistical comparison strictly from verified sealed run evidence."""
    sdir = Path(session_dir).resolve()
    session_path = sdir / "paired_session.json"
    if not session_path.is_file():
        raise FileNotFoundError(f"paired_session.json not found in {sdir}")
    session = json.loads(session_path.read_text(encoding="utf-8"))

    integrity_failures: list[dict[str, Any]] = []
    canonical_plan, recomputed_plan_sha, plan_failures = _verify_canonical_plan_against_session(
        sdir, session
    )
    integrity_failures.extend(plan_failures)

    # Prefer trusted canonical plan fields when available; fall back to session for diagnostic report
    plan_source = canonical_plan if canonical_plan is not None else session
    primary_metric = str(plan_source["primary_metric"])
    delta_ns = (
        _convert_delta_to_ns(float(canonical_plan["delta"]), str(canonical_plan["delta_unit"]))
        if canonical_plan is not None
        else float(session["delta_ns"])
    )
    expected_pairs = int(plan_source["pairs"])
    expected_order_seed = int(plan_source["order_seed"])
    expected_arms = {
        "baseline": plan_source["baseline"],
        "candidate": plan_source["candidate"],
    }
    expected_scenario_sha = session.get("scenario_plan_sha256")
    expected_schedule = build_balanced_ab_ba_schedule(expected_pairs, seed=expected_order_seed)

    measure_alloc_map, recomputed_alloc_sha, legacy_missing_binding, alloc_failures = (
        _verify_allocation_table(
            sdir,
            session,
            recomputed_plan_sha=recomputed_plan_sha,
            expected_pairs=expected_pairs,
            expected_order_seed=expected_order_seed,
            expected_arms=expected_arms,
            expected_allocation_table_sha256=expected_allocation_table_sha256,
            reference_allocation_table_path=reference_allocation_table_path,
        )
    )
    integrity_failures.extend(alloc_failures)

    pair_records = session.get("pair_records", [])
    if len(pair_records) != expected_pairs:
        integrity_failures.append(
            {
                "code": "E_SESSION_PAIR_COUNT_MISMATCH",
                "expected": expected_pairs,
                "observed": len(pair_records),
                "message": f"Session has {len(pair_records)} pair record(s), expected {expected_pairs}",
            }
        )

    seen_pair_indices: set[int] = set()
    seen_run_ids: set[str] = set()
    seen_run_dirs: set[str] = set()
    seen_allocation_ids: set[str] = set()
    observed_machine_ids: set[str] = set()
    reconstructed_env: dict[str, Any] | None = None

    observations: list[PairedObservation] = []
    sealed_baseline_outcomes: list[RequestOutcome] = []
    sealed_candidate_outcomes: list[RequestOutcome] = []
    legacy_missing_input_sha = False

    b_prep: list[float] = []
    b_exp: list[float] = []
    b_val: list[float] = []
    c_prep: list[float] = []
    c_exp: list[float] = []
    c_val: list[float] = []
    first_failure_evidence: list[dict[str, Any]] = []
    reconstructed_pair_links: list[dict[str, Any]] = []

    for rec in pair_records:
        idx = rec.get("pair_index")
        if not isinstance(idx, int) or idx < 0 or idx >= expected_pairs or idx in seen_pair_indices:
            integrity_failures.append(
                {
                    "code": "E_SESSION_PAIR_INDEX_INVALID",
                    "pair_index": idx,
                    "message": f"Invalid or duplicate pair_index {idx!r} (expected unique 0..{expected_pairs - 1})",
                }
            )
        else:
            seen_pair_indices.add(idx)

        b = rec["baseline"]
        c = rec["candidate"]
        reconstructed: dict[str, dict[str, Any]] = {}

        for role_name, entry in (("baseline", b), ("candidate", c)):
            rdir = _resolve_run_dir(sdir, entry)
            rdir_str = str(rdir)
            if rdir_str in seen_run_dirs:
                integrity_failures.append(
                    {
                        "code": "E_SESSION_DUPLICATE_RUN",
                        "pair_index": idx,
                        "role": role_name,
                        "run_dir": rdir_str,
                        "message": f"Duplicate run_dir referenced in paired session: {rdir_str}",
                    }
                )
            seen_run_dirs.add(rdir_str)

            rep = verify_evidence_bundle(rdir)
            if not rep.valid:
                integrity_failures.append(
                    {
                        "code": "E_EVIDENCE_BUNDLE_INVALID",
                        "pair_index": idx,
                        "role": role_name,
                        "run_id": entry.get("run_id"),
                        "issues": rep.issues,
                        "message": f"Evidence bundle SHA256SUMS failed for {rdir}",
                    }
                )

            verdict_path = rdir / "verdict.json"
            if not verdict_path.is_file():
                integrity_failures.append(
                    {
                        "code": "E_SESSION_VERDICT_MISSING",
                        "pair_index": idx,
                        "role": role_name,
                        "run_dir": rdir_str,
                        "message": f"Sealed verdict.json missing in {rdir}",
                    }
                )
                reconstructed[role_name] = {
                    "run_id": entry.get("run_id"),
                    "status": "INVALID_RUN",
                    "reason_code": "E_SESSION_VERDICT_MISSING",
                    "reason": "Missing verdict.json",
                    "project_id": rec.get("project_id", "unknown"),
                    "input_sha256": None,
                    "simulated": False,
                    "primary_value": None,
                    "prepare_ns": None,
                    "export_ns": None,
                    "validation_ns": None,
                }
                continue

            verdict = json.loads(verdict_path.read_text(encoding="utf-8"))
            sealed_run_id = str(verdict.get("run_id", ""))
            if sealed_run_id in seen_run_ids:
                integrity_failures.append(
                    {
                        "code": "E_SESSION_DUPLICATE_RUN",
                        "pair_index": idx,
                        "role": role_name,
                        "run_id": sealed_run_id,
                        "message": f"Duplicate run_id '{sealed_run_id}' reused across paired runs",
                    }
                )
            seen_run_ids.add(sealed_run_id)

            # Verify sealed env.json against verdict/events env_sha256 and reconstruct real hardware info
            env_path = rdir / "env.json"
            sealed_env: dict[str, Any] | None = None
            sealed_env_sha: str | None = None
            if env_path.is_file():
                try:
                    sealed_env = json.loads(env_path.read_text(encoding="utf-8"))
                    sealed_env_sha = hashlib.sha256(canonical_plan_bytes(sealed_env)).hexdigest()
                    if reconstructed_env is None:
                        reconstructed_env = sealed_env
                    mid = sealed_env.get("machine_id")
                    if isinstance(mid, str) and mid:
                        observed_machine_ids.add(mid)
                except (OSError, json.JSONDecodeError):
                    sealed_env = None

            if verdict.get("machine_id"):
                observed_machine_ids.add(str(verdict["machine_id"]))

            verdict_env_sha = verdict.get("env_sha256")
            if verdict_env_sha and sealed_env_sha and verdict_env_sha != sealed_env_sha:
                integrity_failures.append(
                    {
                        "code": "E_SESSION_ENVIRONMENT_MISMATCH",
                        "pair_index": idx,
                        "role": role_name,
                        "run_id": sealed_run_id,
                        "message": "Sealed verdict env_sha256 disagrees with sealed env.json",
                    }
                )

            # Verify run execution binding against pre-run allocation table and run_started event
            verdict_ctx = verdict.get("execution_context")
            started_detail = _extract_run_started_from_events(rdir)
            started_ctx = started_detail.get("execution_context") if isinstance(started_detail, dict) else None

            if not legacy_missing_binding:
                expected_alloc = (
                    measure_alloc_map.get((idx, role_name))
                    if (measure_alloc_map is not None and isinstance(idx, int))
                    else None
                )
                if not isinstance(verdict_ctx, dict) or not isinstance(started_ctx, dict):
                    integrity_failures.append(
                        {
                            "code": "E_SESSION_RUN_BINDING_MISMATCH",
                            "subcode": "E_SESSION_RUN_BINDING_MISSING",
                            "pair_index": idx,
                            "role": role_name,
                            "run_id": sealed_run_id,
                            "message": "Sealed run is missing required execution_context in verdict.json or run_started event",
                        }
                    )
                else:
                    if started_detail is not None and started_detail.get("run_id") != sealed_run_id:
                        integrity_failures.append(
                            {
                                "code": "E_SESSION_RUN_BINDING_MISMATCH",
                                "pair_index": idx,
                                "role": role_name,
                                "run_id": sealed_run_id,
                                "message": "run_started event run_id disagrees with verdict.json run_id",
                            }
                        )
                    if verdict_ctx != started_ctx:
                        integrity_failures.append(
                            {
                                "code": "E_SESSION_RUN_BINDING_MISMATCH",
                                "pair_index": idx,
                                "role": role_name,
                                "run_id": sealed_run_id,
                                "message": "verdict.json execution_context disagrees with run_started event",
                            }
                        )
                    if started_detail is not None and sealed_env_sha and started_detail.get("env_sha256") != sealed_env_sha:
                        integrity_failures.append(
                            {
                                "code": "E_SESSION_ENVIRONMENT_MISMATCH",
                                "pair_index": idx,
                                "role": role_name,
                                "run_id": sealed_run_id,
                                "message": "run_started event env_sha256 disagrees with sealed env.json",
                            }
                        )
                    if verdict_ctx.get("phase") == "warmup":
                        integrity_failures.append(
                            {
                                "code": "E_SESSION_WARMUP_IN_MEASURE",
                                "pair_index": idx,
                                "role": role_name,
                                "run_id": sealed_run_id,
                                "message": "Warmup run cannot be placed in a measurement slot",
                            }
                        )
                        integrity_failures.append(
                            {
                                "code": "E_SESSION_RUN_BINDING_MISMATCH",
                                "pair_index": idx,
                                "role": role_name,
                                "run_id": sealed_run_id,
                                "message": "Measurement slot bound to a warmup phase run",
                            }
                        )

                    run_alloc_id = str(verdict_ctx.get("allocation_id") or "")
                    if run_alloc_id:
                        if run_alloc_id in seen_allocation_ids:
                            integrity_failures.append(
                                {
                                    "code": "E_SESSION_RUN_BINDING_MISMATCH",
                                    "pair_index": idx,
                                    "role": role_name,
                                    "allocation_id": run_alloc_id,
                                    "message": f"Duplicate allocation_id '{run_alloc_id}' bound to multiple slots",
                                }
                            )
                        seen_allocation_ids.add(run_alloc_id)

                    if expected_alloc is not None:
                        expected_order_in_pair = (
                            0 if expected_schedule[idx][0] == role_name else 1
                        )
                        binding_checks = [
                            ("kind", verdict_ctx.get("kind"), "paired"),
                            ("phase", verdict_ctx.get("phase"), "measure"),
                            ("session_id", verdict_ctx.get("session_id"), expected_alloc["session_id"]),
                            ("allocation_id", verdict_ctx.get("allocation_id"), expected_alloc["allocation_id"]),
                            ("allocation_digest", verdict_ctx.get("allocation_digest"), expected_alloc["allocation_digest"]),
                            ("paired_plan_sha256", verdict_ctx.get("paired_plan_sha256"), expected_alloc["paired_plan_sha256"]),
                            ("scenario_plan_sha256", verdict_ctx.get("scenario_plan_sha256"), expected_alloc["scenario_plan_sha256"]),
                            ("pair_index", verdict_ctx.get("pair_index"), idx),
                            ("role", verdict_ctx.get("role"), role_name),
                            ("order_in_pair", verdict_ctx.get("order_in_pair"), expected_order_in_pair),
                            ("seed", verdict_ctx.get("seed"), expected_alloc["seed"]),
                            ("engine_name", verdict_ctx.get("engine_name"), expected_alloc["engine_name"]),
                            ("cache_mode", verdict_ctx.get("cache_mode"), expected_alloc["cache_mode"]),
                            ("instrumentation_mode", verdict_ctx.get("instrumentation_mode"), expected_alloc["instrumentation_mode"]),
                        ]
                        mismatched_fields = {
                            k: {"expected": exp_v, "observed": obs_v}
                            for k, obs_v, exp_v in binding_checks
                            if obs_v != exp_v
                        }
                        if mismatched_fields:
                            integrity_failures.append(
                                {
                                    "code": "E_SESSION_RUN_BINDING_MISMATCH",
                                    "pair_index": idx,
                                    "role": role_name,
                                    "run_id": sealed_run_id,
                                    "mismatches": mismatched_fields,
                                    "message": (
                                        f"Sealed run execution binding disagrees with session allocation "
                                        f"({', '.join(sorted(mismatched_fields))})"
                                    ),
                                }
                            )
            elif isinstance(verdict_ctx, dict) and verdict_ctx.get("kind") == "paired":
                # Session omitted allocation table even though runs carried paired binding context
                integrity_failures.append(
                    {
                        "code": "E_SESSION_ALLOCATION_TABLE_MISSING",
                        "pair_index": idx,
                        "role": role_name,
                        "run_id": sealed_run_id,
                        "message": "Paired run carries binding context but session allocation table was stripped",
                    }
                )

            if entry.get("run_id") != sealed_run_id:
                integrity_failures.append(
                    {
                        "code": "E_SESSION_RUN_ID_MISMATCH",
                        "pair_index": idx,
                        "role": role_name,
                        "expected": sealed_run_id,
                        "observed": entry.get("run_id"),
                        "message": f"Session run_id ({entry.get('run_id')}) != sealed verdict run_id ({sealed_run_id})",
                    }
                )

            sealed_status = str(verdict.get("status", "INVALID_RUN"))
            if entry.get("status") != sealed_status:
                integrity_failures.append(
                    {
                        "code": "E_SESSION_STATUS_MISMATCH",
                        "pair_index": idx,
                        "role": role_name,
                        "run_id": sealed_run_id,
                        "expected": sealed_status,
                        "observed": entry.get("status"),
                        "message": (
                            f"Session summary status ({entry.get('status')}) != sealed verdict.json status ({sealed_status})"
                        ),
                    }
                )

            expected_arm = expected_arms[role_name]
            if verdict.get("engine_name") != expected_arm["engine"]:
                integrity_failures.append(
                    {
                        "code": "E_SESSION_ENGINE_MISMATCH",
                        "pair_index": idx,
                        "role": role_name,
                        "run_id": sealed_run_id,
                        "expected": expected_arm["engine"],
                        "observed": verdict.get("engine_name"),
                        "message": f"Sealed verdict engine_name ({verdict.get('engine_name')}) != plan arm engine ({expected_arm['engine']})",
                    }
                )

            if expected_scenario_sha and verdict.get("plan_hash") != expected_scenario_sha:
                integrity_failures.append(
                    {
                        "code": "E_SESSION_SCENARIO_HASH_MISMATCH",
                        "pair_index": idx,
                        "role": role_name,
                        "run_id": sealed_run_id,
                        "expected": expected_scenario_sha,
                        "observed": verdict.get("plan_hash"),
                        "message": "Sealed verdict plan_hash does not match session scenario_plan_sha256",
                    }
                )

            if (
                verdict.get("instrumentation_mode") != expected_arm["instrumentation_mode"]
                or verdict.get("cache_mode") != expected_arm["cache_mode"]
            ):
                integrity_failures.append(
                    {
                        "code": "E_SESSION_CONFIG_MISMATCH",
                        "pair_index": idx,
                        "role": role_name,
                        "run_id": sealed_run_id,
                        "expected": {
                            "instrumentation_mode": expected_arm["instrumentation_mode"],
                            "cache_mode": expected_arm["cache_mode"],
                        },
                        "observed": {
                            "instrumentation_mode": verdict.get("instrumentation_mode"),
                            "cache_mode": verdict.get("cache_mode"),
                        },
                        "message": f"Sealed run config does not match planned {role_name} arm spec",
                    }
                )

            if isinstance(idx, int) and verdict.get("seed") != expected_order_seed + idx:
                integrity_failures.append(
                    {
                        "code": "E_SESSION_SEED_MISMATCH",
                        "pair_index": idx,
                        "role": role_name,
                        "run_id": sealed_run_id,
                        "expected": expected_order_seed + idx,
                        "observed": verdict.get("seed"),
                        "message": f"Sealed run seed ({verdict.get('seed')}) != expected pair seed ({expected_order_seed + idx})",
                    }
                )

            # Verify input_sha256 consistency between sealed verdict.json and sealed events.jsonl
            event_input_sha = _extract_input_sha_from_events(rdir)
            verdict_input_sha = verdict.get("input_sha256")
            if verdict_input_sha and event_input_sha and verdict_input_sha != event_input_sha:
                integrity_failures.append(
                    {
                        "code": "E_SESSION_INPUT_HASH_MISMATCH",
                        "pair_index": idx,
                        "role": role_name,
                        "run_id": sealed_run_id,
                        "expected": event_input_sha,
                        "observed": verdict_input_sha,
                        "message": "verdict.json input_sha256 disagrees with events.jsonl input_hash_verified",
                    }
                )
            elif not verdict_input_sha:
                # Legacy run missing input_sha256 in verdict.json: hold official judgment
                legacy_missing_input_sha = True

            sealed_primary = _extract_metric_value(rdir, primary_metric)
            sealed_prep = _extract_metric_value(rdir, "prepare_ns")
            sealed_exp = _extract_metric_value(rdir, "export_ns")
            sealed_val = _extract_metric_value(rdir, "validation_ns")

            if entry.get("export_ns") is not None and sealed_exp is not None and entry.get("export_ns") != sealed_exp:
                integrity_failures.append(
                    {
                        "code": "E_SESSION_METRIC_MISMATCH",
                        "pair_index": idx,
                        "role": role_name,
                        "run_id": sealed_run_id,
                        "expected": sealed_exp,
                        "observed": entry.get("export_ns"),
                        "message": "Session summary export_ns != sealed metrics.json export_ns",
                    }
                )

            if sealed_status != "PASS":
                first_failure_evidence.append(
                    {
                        "pair_index": idx,
                        "role": role_name,
                        "run_id": sealed_run_id,
                        "status": sealed_status,
                        "reason_code": verdict.get("reason_code"),
                        "reason": verdict.get("reason"),
                    }
                )

            reconstructed[role_name] = {
                "run_id": sealed_run_id,
                "status": sealed_status,
                "reason_code": verdict.get("reason_code"),
                "reason": verdict.get("reason"),
                "project_id": str(verdict.get("project_id", "unknown")),
                "input_sha256": str(verdict_input_sha) if verdict_input_sha else None,
                "simulated": bool(verdict.get("simulated", False)),
                "primary_value": float(sealed_primary) if sealed_primary is not None else None,
                "prepare_ns": float(sealed_prep) if sealed_prep is not None else None,
                "export_ns": float(sealed_exp) if sealed_exp is not None else None,
                "validation_ns": float(sealed_val) if sealed_val is not None else None,
            }

        rb = reconstructed["baseline"]
        rc = reconstructed["candidate"]

        if rb["input_sha256"] and rc["input_sha256"] and rb["input_sha256"] != rc["input_sha256"]:
            integrity_failures.append(
                {
                    "code": "E_SESSION_PAIR_INPUT_MISMATCH",
                    "pair_index": idx,
                    "baseline_input_sha256": rb["input_sha256"],
                    "candidate_input_sha256": rc["input_sha256"],
                    "message": "Baseline and candidate runs in the same pair did not process identical input SHA-256",
                }
            )

        observations.append(
            PairedObservation(
                pair_id=f"pair-{idx}",
                project_id=rb["project_id"],
                baseline_value=rb["primary_value"],
                candidate_value=rc["primary_value"],
                unit="ns",
                baseline_status=rb["status"],
                candidate_status=rc["status"],
                simulated=bool(rb["simulated"] or rc["simulated"]),
                source_hash=rb["input_sha256"],
            )
        )
        sealed_baseline_outcomes.append(RequestOutcome(request_id=f"b-{idx}", attempt_statuses=(rb["status"],)))
        sealed_candidate_outcomes.append(RequestOutcome(request_id=f"c-{idx}", attempt_statuses=(rc["status"],)))

        if rb["prepare_ns"] is not None:
            b_prep.append(rb["prepare_ns"])
        if rb["export_ns"] is not None:
            b_exp.append(rb["export_ns"])
        if rb["validation_ns"] is not None:
            b_val.append(rb["validation_ns"])
        if rc["prepare_ns"] is not None:
            c_prep.append(rc["prepare_ns"])
        if rc["export_ns"] is not None:
            c_exp.append(rc["export_ns"])
        if rc["validation_ns"] is not None:
            c_val.append(rc["validation_ns"])

        reconstructed_pair_links.append(
            {
                "pair_index": idx,
                "order": rec.get("order"),
                "baseline_run_id": rb["run_id"],
                "baseline_status": rb["status"],
                "baseline_export_ns": int(rb["export_ns"]) if rb["export_ns"] is not None else None,
                "candidate_run_id": rc["run_id"],
                "candidate_status": rc["status"],
                "candidate_export_ns": int(rc["export_ns"]) if rc["export_ns"] is not None else None,
            }
        )

    if len(observed_machine_ids) > 1:
        integrity_failures.append(
            {
                "code": "E_SESSION_ENVIRONMENT_MISMATCH",
                "observed_machine_ids": sorted(observed_machine_ids),
                "message": f"Paired runs were collected across multiple machines: {sorted(observed_machine_ids)}",
            }
        )

    session_env_note = session.get("environment")
    if isinstance(session_env_note, dict) and session_env_note and reconstructed_env is not None:
        env_diffs: dict[str, dict[str, Any]] = {}
        for env_key in ("machine_id", "cpu_brand", "platform", "python_version"):
            if env_key in session_env_note and session_env_note.get(env_key) != reconstructed_env.get(env_key):
                env_diffs[env_key] = {
                    "expected": reconstructed_env.get(env_key),
                    "observed": session_env_note.get(env_key),
                }
        if env_diffs:
            integrity_failures.append(
                {
                    "code": "E_SESSION_ENVIRONMENT_MISMATCH",
                    "mismatches": env_diffs,
                    "message": (
                        "Session environment note disagrees with sealed run env.json: "
                        + ", ".join(sorted(env_diffs))
                    ),
                }
            )

    if len(seen_pair_indices) != expected_pairs:
        integrity_failures.append(
            {
                "code": "E_SESSION_PAIR_INDEX_MISSING",
                "expected_count": expected_pairs,
                "observed_unique_indices": sorted(seen_pair_indices),
                "message": "One or more planned pair indices are missing from paired_session.json",
            }
        )

    experiment_valid = len(integrity_failures) == 0
    official_aggregation_blocked = not experiment_valid
    official_judgment_held = bool(
        legacy_missing_input_sha or legacy_missing_binding or official_aggregation_blocked
    )
    invalid_reason = (
        f"Session/evidence integrity failed ({len(integrity_failures)} issue(s)): "
        + ", ".join(sorted({str(f.get("code", "E_INTEGRITY")) for f in integrity_failures}))
        if not experiment_valid
        else None
    )

    stat_res = compare_paired_observations(
        observations,
        delta=delta_ns,
        ci_level=float(plan_source["ci_level"]),
        bootstrap_iterations=int(plan_source["bootstrap_iterations"]),
        seed=int(plan_source["bootstrap_seed"]),
        experiment_valid=experiment_valid,
        invalid_reason=invalid_reason,
        min_valid_pairs=int(plan_source.get("min_valid_pairs", 5)),
        min_independent_projects=int(plan_source.get("min_independent_projects", 5)),
        max_missing_pair_ratio=float(plan_source.get("max_missing_pair_ratio", 0.0)),
        required_pass_rate=float(plan_source.get("required_pass_rate", 1.0)),
        official_plan_verified=bool(
            experiment_valid
            and canonical_plan is not None
            and not legacy_missing_input_sha
            and not legacy_missing_binding
        ),
        analysis_purpose=(
            "exploratory"
            if legacy_missing_binding
            else plan_source.get("analysis_purpose")
        ),
        independence_verified=bool(
            plan_source.get("independence_verified", False)
            and not legacy_missing_input_sha
            and not legacy_missing_binding
        ),
        representativeness_verified=bool(
            plan_source.get("representativeness_verified", False)
            and not legacy_missing_binding
        ),
        generalization_scope=plan_source.get("generalization_scope"),
    )

    if official_aggregation_blocked:
        blocked_b = [
            RequestOutcome(request_id=f"b-{i}", attempt_statuses=("INVALID_RUN",))
            for i in range(max(len(sealed_baseline_outcomes), expected_pairs))
        ]
        blocked_c = [
            RequestOutcome(request_id=f"c-{i}", attempt_statuses=("INVALID_RUN",))
            for i in range(max(len(sealed_candidate_outcomes), expected_pairs))
        ]
        b_comp = compute_completion_stats(blocked_b)
        c_comp = compute_completion_stats(blocked_c)
    else:
        b_comp = compute_completion_stats(sealed_baseline_outcomes)
        c_comp = compute_completion_stats(sealed_candidate_outcomes)

    overhead_pct: float | None = None
    if (
        experiment_valid
        and plan_source["baseline"]["instrumentation_mode"] == "bare"
        and plan_source["candidate"]["instrumentation_mode"] == "profiled"
        and stat_res.baseline_median
        and stat_res.candidate_median is not None
    ):
        overhead_pct = round(
            compute_measurement_overhead_pct(
                bare_ns=int(round(stat_res.baseline_median)),
                profiled_ns=int(round(stat_res.candidate_median)),
            ),
            4,
        )

    stage_medians = (
        {
            "baseline": {"prepare_ns": None, "export_ns": None, "validation_ns": None},
            "candidate": {"prepare_ns": None, "export_ns": None, "validation_ns": None},
        }
        if official_aggregation_blocked
        else {
            "baseline": {
                "prepare_ns": median(b_prep) if b_prep else None,
                "export_ns": median(b_exp) if b_exp else None,
                "validation_ns": median(b_val) if b_val else None,
            },
            "candidate": {
                "prepare_ns": median(c_prep) if c_prep else None,
                "export_ns": median(c_exp) if c_exp else None,
                "validation_ns": median(c_val) if c_val else None,
            },
        }
    )

    comparison_payload: dict[str, Any] = {
        "session_id": session["session_id"],
        "compared_at_utc": datetime.now(timezone.utc).isoformat(),
        "paired_plan_id": plan_source["id"] if canonical_plan is not None else session["paired_plan_id"],
        "paired_plan_sha256": session["paired_plan_sha256"],
        "recomputed_paired_plan_sha256": recomputed_plan_sha,
        "paired_allocations_sha256": recomputed_alloc_sha,
        "comparison_question": plan_source["comparison_question"],
        "scenario_plan_id": session["scenario_plan_id"],
        "scenario_plan_sha256": session["scenario_plan_sha256"],
        "baseline": plan_source["baseline"],
        "candidate": plan_source["candidate"],
        "environment": reconstructed_env if reconstructed_env is not None else {},
        "primary_metric": primary_metric,
        "evidence_integrity_valid": experiment_valid,
        "official_aggregation_blocked": official_aggregation_blocked,
        "official_judgment_held": official_judgment_held,
        "legacy_missing_input_sha": legacy_missing_input_sha,
        "legacy_missing_binding": legacy_missing_binding,
        "evidence_integrity_failures": integrity_failures,
        "baseline_completion": b_comp.to_dict(),
        "candidate_completion": c_comp.to_dict(),
        "stage_medians_ns": stage_medians,
        "statistical_comparison": stat_res.to_dict(),
        "instrumentation_overhead_pct": overhead_pct,
        "failure_evidence": first_failure_evidence,
        "unmeasured_questions": plan_source.get("unmeasured_questions", []),
        "pair_run_links": reconstructed_pair_links,
    }

    write_json_atomic(sdir / "comparison.json", comparison_payload)
    return comparison_payload

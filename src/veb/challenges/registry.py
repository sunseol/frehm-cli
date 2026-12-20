"""T12 Deterministic random challenge generator registry and execution harness.

New scenario families (B01, B03-B08, etc.) register a generator function here so
every scenario immediately gains anti-overfitting generalization checks and
seed-reproducible audit runs.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from veb.adapters import get_adapter
from veb.contracts import ScenarioPlan, validate_plan_collection
from veb.evidence import write_json_atomic
from veb.fixtures import build_frame_id_fixture
from veb.runner import RunConfig, execute_run
from veb.stats import RequestOutcome, compute_completion_stats


class ChallengeError(ValueError):
    """Raised when challenge generation or execution encounters invalid parameters."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"[{code}] {message}")


GeneratorFn = Callable[[random.Random, int, int], dict[str, Any]]


@dataclass(frozen=True)
class RegisteredGenerator:
    family: str
    version: str
    description: str
    fn: GeneratorFn


@dataclass(frozen=True)
class ChallengePlanBundle:
    family: str
    seed: int
    generator_version: str
    plans: tuple[ScenarioPlan, ...]
    plan_dicts: tuple[dict[str, Any], ...]


_REGISTRY: dict[str, RegisteredGenerator] = {}


def register_challenge_generator(
    family: str, *, version: str, description: str
) -> Callable[[GeneratorFn], GeneratorFn]:
    """Decorator registering a deterministic random challenge generator for a scenario family."""
    key = family.strip().upper()

    def _decorator(fn: GeneratorFn) -> GeneratorFn:
        _REGISTRY[key] = RegisteredGenerator(
            family=key,
            version=version,
            description=description,
            fn=fn,
        )
        return fn

    return _decorator


def list_challenge_families() -> list[dict[str, str]]:
    return [
        {
            "family": entry.family,
            "version": entry.version,
            "description": entry.description,
        }
        for _, entry in sorted(_REGISTRY.items())
    ]


def generate_challenge(
    family: str, *, seed: int, count: int = 1
) -> ChallengePlanBundle:
    """Deterministically generate and contract-validate `count` random scenarios for `family`."""
    key = family.strip().upper()
    if key not in _REGISTRY:
        raise ChallengeError(
            "E_CHALLENGE_UNKNOWN_FAMILY",
            f"Unknown challenge family '{family}'. Registered: {sorted(_REGISTRY.keys())}",
        )
    if count < 1 or count > 500:
        raise ChallengeError(
            "E_CHALLENGE_INVALID_COUNT",
            f"count must be in [1, 500], got {count}",
        )

    entry = _REGISTRY[key]
    master_rng = random.Random(seed)
    raw_plans: list[dict[str, Any]] = []
    for idx in range(count):
        case_seed = master_rng.randrange(0, 2**31 - 1)
        case_rng = random.Random(case_seed)
        raw = entry.fn(case_rng, seed, idx)
        raw_plans.append(raw)

    # Every generated challenge must pass full T01 schema, semantic, and unique-ID validation
    validated = validate_plan_collection(raw_plans)
    return ChallengePlanBundle(
        family=key,
        seed=seed,
        generator_version=entry.version,
        plans=tuple(validated),
        plan_dicts=tuple(raw_plans),
    )


def save_challenge_bundle(bundle: ChallengePlanBundle, out_dir: Path) -> dict[str, Any]:
    """Write generated random scenario plans and manifest metadata to out_dir."""
    root = Path(out_dir).resolve()
    plans_dir = root / "plans"
    plans_dir.mkdir(parents=True, exist_ok=True)

    saved_files: list[dict[str, Any]] = []
    for plan, raw in zip(bundle.plans, bundle.plan_dicts):
        plan_file = plans_dir / f"{plan.id}.json"
        write_json_atomic(plan_file, raw)
        saved_files.append(
            {
                "id": plan.id,
                "fixture_id": plan.fixture_id,
                "sha256": plan.sha256,
                "path": str(plan_file),
            }
        )

    meta = {
        "family": bundle.family,
        "seed": bundle.seed,
        "generator_version": bundle.generator_version,
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "count": len(bundle.plans),
        "plans": saved_files,
    }
    meta_path = root / "challenge_manifest.json"
    write_json_atomic(meta_path, meta)
    meta["manifest_path"] = str(meta_path)
    return meta


def run_random_challenge(
    *,
    family: str,
    seed: int,
    count: int,
    engine_name: str,
    work_dir: Path,
    instrumentation_mode: str = "bare",
    cache_mode: str = "cold",
) -> dict[str, Any]:
    """Generate fresh random scenarios, build isolated fixtures, run engine, and seal summary."""
    bundle = generate_challenge(family, seed=seed, count=count)
    adapter = get_adapter(engine_name)

    root = Path(work_dir).resolve()
    save_challenge_bundle(bundle, root)
    fixtures_dir = root / "fixtures_cache"
    manifests_dir = root / "manifests"
    runs_dir = root / "runs"

    case_records: list[dict[str, Any]] = []
    outcomes: list[RequestOutcome] = []

    for idx, plan in enumerate(bundle.plans):
        project_id = f"rnd-proj-{bundle.family.lower()}-{seed}-{idx:02d}"
        manifest = build_frame_id_fixture(
            plan,
            output_dir=fixtures_dir,
            manifests_dir=manifests_dir,
            project_id=project_id,
            seed=seed + idx,
        )
        run_res = execute_run(
            plan=plan,
            adapter=adapter,
            manifests_dir=manifests_dir,
            runs_dir=runs_dir,
            config=RunConfig(
                instrumentation_mode=instrumentation_mode,
                cache_mode=cache_mode,
                seed=seed + idx,
                project_id=project_id,
            ),
        )
        outcomes.append(RequestOutcome(request_id=plan.id, attempt_statuses=(run_res.status,)))
        case_records.append(
            {
                "index": idx,
                "case_id": plan.id,
                "project_id": project_id,
                "plan_sha256": plan.sha256,
                "fixture_id": plan.fixture_id,
                "fixture_sha256": manifest["sha256"],
                "timing_mode": plan.input.timing_mode,
                "run_id": run_res.run_id,
                "run_dir": str(run_res.run_dir),
                "status": run_res.status,
                "reason_code": run_res.reason_code,
                "reason": run_res.reason,
                "export_ns": run_res.export_ns,
                "validation_ns": run_res.validation_ns,
            }
        )

    comp = compute_completion_stats(outcomes)
    all_passed = comp.valid_requests == count and comp.passed_requests == count
    summary: dict[str, Any] = {
        "status": "PASS" if all_passed else "FAIL",
        "family": bundle.family,
        "seed": bundle.seed,
        "generator_version": bundle.generator_version,
        "engine": engine_name,
        "count": count,
        "executed_at_utc": datetime.now(timezone.utc).isoformat(),
        "completion": comp.to_dict(),
        "cases": case_records,
    }
    summary_path = root / "challenge_summary.json"
    write_json_atomic(summary_path, summary)
    summary["summary_path"] = str(summary_path)
    return summary

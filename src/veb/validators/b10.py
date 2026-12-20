"""Independent B10 stability validator: strict schema/binding/consistency, same vs diverse trends, RSS slope, and caps."""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from veb.contracts.b10 import B10ScenarioPlan

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


@dataclass
class B10ValidationReport:
    passed: bool
    error_codes: list[str]
    total_errors: int
    same_input_count: int = 0
    diverse_project_count: int = 0
    failure_count: int = 0
    failure_rate: float = 0.0
    total_duration_s: float | None = None
    max_rss_mb: float | None = None
    rss_slope_mb_per_iter: float | None = None
    budget_exceeded: bool = False
    first_error: dict[str, Any] | None = None
    error_samples: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "error_codes": list(self.error_codes),
            "total_errors": self.total_errors,
            "same_input_count": self.same_input_count,
            "diverse_project_count": self.diverse_project_count,
            "failure_count": self.failure_count,
            "failure_rate": self.failure_rate,
            "total_duration_s": self.total_duration_s,
            "max_rss_mb": self.max_rss_mb,
            "rss_slope_mb_per_iter": self.rss_slope_mb_per_iter,
            "budget_exceeded": self.budget_exceeded,
            "first_error": self.first_error,
            "error_samples": self.error_samples,
        }


def _ols_slope(ys: list[float]) -> float:
    n = len(ys)
    if n < 2:
        return 0.0
    xs = list(range(n))
    mx = sum(xs) / n
    my = sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    den = sum((x - mx) ** 2 for x in xs)
    return (num / den) if den > 0 else 0.0


def _record(codes: list[str], code: str) -> None:
    if code not in codes:
        codes.append(code)


def _is_strict_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _is_finite_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))


def _is_hex64(v: Any) -> bool:
    return isinstance(v, str) and bool(_HEX64_RE.match(v))


def validate_b10_report(plan: B10ScenarioPlan, summary_path: Path) -> B10ValidationReport:
    p = Path(summary_path)
    if not p.is_file():
        err = {"code": "FAIL_SUMMARY_MISSING", "message": f"B10 summary missing: {p}"}
        return B10ValidationReport(
            passed=False, error_codes=["FAIL_SUMMARY_MISSING"], total_errors=1,
            first_error=err, error_samples=[err],
        )

    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        err = {"code": "FAIL_SCHEMA_INVALID", "message": f"Malformed B10 summary JSON: {exc}"}
        return B10ValidationReport(
            passed=False, error_codes=["FAIL_SCHEMA_INVALID"], total_errors=1,
            first_error=err, error_samples=[err],
        )

    if not isinstance(data, dict):
        err = {"code": "FAIL_SCHEMA_INVALID", "message": "B10 summary root must be a JSON object"}
        return B10ValidationReport(
            passed=False, error_codes=["FAIL_SCHEMA_INVALID"], total_errors=1,
            first_error=err, error_samples=[err],
        )

    errors: list[dict[str, Any]] = []
    codes: list[str] = []

    # 1) Plan ID & SHA-256 binding
    if data.get("plan_id") != plan.id or data.get("plan_sha256") != plan.sha256:
        err = {
            "code": "FAIL_PLAN_BINDING_MISMATCH",
            "expected_plan_id": plan.id,
            "observed_plan_id": data.get("plan_id"),
            "expected_plan_sha256": plan.sha256,
            "observed_plan_sha256": data.get("plan_sha256"),
        }
        errors.append(err)
        _record(codes, err["code"])

    # 2) Top-level required numeric & boolean fields
    raw_dur = data.get("total_duration_s")
    total_dur_s: float | None = None
    if not _is_finite_num(raw_dur) or float(raw_dur) <= 0.0:
        err = {"code": "FAIL_SCHEMA_INVALID", "field": "total_duration_s", "observed": raw_dur}
        errors.append(err)
        _record(codes, err["code"])
    else:
        total_dur_s = float(raw_dur)

    raw_budget = data.get("budget_exceeded")
    if not isinstance(raw_budget, bool):
        err = {"code": "FAIL_SCHEMA_INVALID", "field": "budget_exceeded", "observed": raw_budget}
        errors.append(err)
        _record(codes, err["code"])
        budget_exceeded = True
    else:
        budget_exceeded = raw_budget or (total_dur_s is not None and total_dur_s > plan.stability_op.max_total_duration_s)

    raw_iters = data.get("iterations")
    if not isinstance(raw_iters, list) or not all(isinstance(r, dict) for r in raw_iters):
        err = {"code": "FAIL_SCHEMA_INVALID", "field": "iterations", "message": "iterations must be a list of objects"}
        errors.append(err)
        _record(codes, err["code"])
        return B10ValidationReport(
            passed=False, error_codes=codes, total_errors=len(errors),
            total_duration_s=round(total_dur_s, 3) if total_dur_s is not None else None,
            budget_exceeded=budget_exceeded,
            first_error=errors[0], error_samples=errors[:16],
        )

    iters: list[dict[str, Any]] = raw_iters
    same_iters: list[dict[str, Any]] = []
    div_iters: list[dict[str, Any]] = []
    rss_vals: list[float] = []
    sum_export_s = 0.0
    failures = 0

    for idx, rec in enumerate(iters):
        suite = rec.get("suite")
        if suite == "same_input":
            same_iters.append(rec)
        elif suite == "diverse_project":
            div_iters.append(rec)
        else:
            err = {"code": "FAIL_SCHEMA_INVALID", "iteration_pos": idx, "field": "suite", "observed": suite}
            errors.append(err)
            _record(codes, err["code"])

        if not _is_strict_int(rec.get("iteration")) or int(rec["iteration"]) < 0:
            err = {"code": "FAIL_SCHEMA_INVALID", "iteration_pos": idx, "field": "iteration", "observed": rec.get("iteration")}
            errors.append(err)
            _record(codes, err["code"])

        if not _is_strict_int(rec.get("seed")):
            err = {"code": "FAIL_SCHEMA_INVALID", "iteration_pos": idx, "field": "seed", "observed": rec.get("seed")}
            errors.append(err)
            _record(codes, err["code"])

        status = rec.get("status")
        if status not in ("PASS", "FAIL"):
            err = {"code": "FAIL_SCHEMA_INVALID", "iteration_pos": idx, "field": "status", "observed": status}
            errors.append(err)
            _record(codes, err["code"])
            failures += 1
        elif status != "PASS":
            failures += 1

        exp_ns = rec.get("export_ns")
        exp_ms = rec.get("export_ms")
        if not _is_finite_num(exp_ns) or float(exp_ns) < 0 or (status == "PASS" and float(exp_ns) <= 0):
            err = {"code": "FAIL_SCHEMA_INVALID", "iteration_pos": idx, "field": "export_ns", "observed": exp_ns}
            errors.append(err)
            _record(codes, err["code"])
        else:
            sum_export_s += float(exp_ns) / 1e9
            if not _is_finite_num(exp_ms) or float(exp_ms) < 0:
                err = {"code": "FAIL_SCHEMA_INVALID", "iteration_pos": idx, "field": "export_ms", "observed": exp_ms}
                errors.append(err)
                _record(codes, err["code"])
            elif abs(float(exp_ms) - float(exp_ns) / 1e6) > 0.25:
                err = {
                    "code": "FAIL_RECORD_INCONSISTENCY",
                    "iteration_pos": idx,
                    "field": "export_ms",
                    "export_ns": exp_ns,
                    "export_ms": exp_ms,
                }
                errors.append(err)
                _record(codes, err["code"])

        rss = rec.get("rss_mb")
        if not _is_finite_num(rss) or float(rss) <= 0.0:
            err = {"code": "FAIL_SCHEMA_INVALID", "iteration_pos": idx, "field": "rss_mb", "observed": rss}
            errors.append(err)
            _record(codes, err["code"])
        else:
            rss_vals.append(float(rss))

        if status == "PASS":
            if not _is_hex64(rec.get("decoded_pixels_sha256")):
                err = {
                    "code": "FAIL_SCHEMA_INVALID",
                    "iteration_pos": idx,
                    "field": "decoded_pixels_sha256",
                    "observed": rec.get("decoded_pixels_sha256"),
                }
                errors.append(err)
                _record(codes, err["code"])

    # 3) Suite counts and exact sequential iteration IDs 0..N-1
    for suite_name, rows, expected_n in (
        ("same_input", same_iters, plan.stability_op.same_input_repeats),
        ("diverse_project", div_iters, plan.stability_op.diverse_project_repeats),
    ):
        if len(rows) != expected_n:
            err = {
                "code": "FAIL_STABILITY_COUNT_MISMATCH",
                "suite": suite_name,
                "expected": expected_n,
                "observed": len(rows),
            }
            errors.append(err)
            _record(codes, err["code"])
        else:
            ids = [r.get("iteration") for r in rows]
            if ids != list(range(expected_n)):
                err = {
                    "code": "FAIL_RECORD_INCONSISTENCY",
                    "suite": suite_name,
                    "message": "Iteration IDs must be strictly sequential 0..N-1 without duplicates or gaps",
                    "observed_ids": ids,
                }
                errors.append(err)
                _record(codes, err["code"])

    # 4) Duration consistency with iteration timings (sequential execution cannot take less than sum of exports)
    if total_dur_s is not None and sum_export_s > 0.0 and total_dur_s < sum_export_s * 0.5:
        err = {
            "code": "FAIL_RECORD_INCONSISTENCY",
            "field": "total_duration_s",
            "total_duration_s": round(total_dur_s, 4),
            "sum_export_s": round(sum_export_s, 4),
        }
        errors.append(err)
        _record(codes, err["code"])

    total = len(iters)
    fail_rate = (failures / total) if total > 0 else 1.0
    max_rss = max(rss_vals) if rss_vals else None
    rss_slope = _ols_slope(rss_vals) if len(rss_vals) >= 2 else None

    if fail_rate > plan.expect.max_failure_rate:
        err = {
            "code": "FAIL_STABILITY_FAILURE_RATE",
            "failure_count": failures,
            "total_iterations": total,
            "failure_rate": round(fail_rate, 4),
            "limit": plan.expect.max_failure_rate,
        }
        errors.append(err)
        _record(codes, err["code"])

    if budget_exceeded:
        err = {
            "code": "FAIL_STABILITY_TIME_BUDGET",
            "total_duration_s": round(total_dur_s, 3) if total_dur_s is not None else None,
            "max_total_duration_s": plan.stability_op.max_total_duration_s,
        }
        errors.append(err)
        _record(codes, err["code"])

    if max_rss is not None and max_rss > plan.stability_op.max_per_iter_rss_mb:
        err = {
            "code": "FAIL_STABILITY_RSS_CAP",
            "max_rss_mb": round(max_rss, 2),
            "limit_mb": plan.stability_op.max_per_iter_rss_mb,
        }
        errors.append(err)
        _record(codes, err["code"])

    if rss_slope is not None and rss_slope > plan.expect.max_rss_slope_mb_per_iter:
        err = {
            "code": "FAIL_STABILITY_RSS_SLOPE",
            "rss_slope_mb_per_iter": round(rss_slope, 4),
            "limit_mb_per_iter": plan.expect.max_rss_slope_mb_per_iter,
        }
        errors.append(err)
        _record(codes, err["code"])

    # 5) Same-input determinism & diverse-project genuine diversity
    if plan.expect.require_same_input_determinism and same_iters:
        same_pass = [r for r in same_iters if r.get("status") == "PASS"]
        hashes = {r.get("decoded_pixels_sha256") for r in same_pass}
        if same_pass and (len(hashes) > 1 or None in hashes):
            err = {
                "code": "FAIL_STABILITY_NONDETERMINISM",
                "unique_hashes": sorted(str(h) for h in hashes),
            }
            errors.append(err)
            _record(codes, err["code"])

    div_pass = [r for r in div_iters if r.get("status") == "PASS"]
    if len(div_pass) >= 2:
        div_seeds = {r.get("seed") for r in div_pass}
        div_hashes = {r.get("decoded_pixels_sha256") for r in div_pass}
        if len(div_seeds) < 2 or len(div_hashes) < 2:
            err = {
                "code": "FAIL_STABILITY_DIVERSITY_MISSING",
                "unique_seeds": len(div_seeds),
                "unique_output_hashes": len(div_hashes),
            }
            errors.append(err)
            _record(codes, err["code"])

    return B10ValidationReport(
        passed=(len(codes) == 0),
        error_codes=codes,
        total_errors=len(errors),
        same_input_count=len(same_iters),
        diverse_project_count=len(div_iters),
        failure_count=failures,
        failure_rate=round(fail_rate, 4),
        total_duration_s=round(total_dur_s, 3) if total_dur_s is not None else None,
        max_rss_mb=round(max_rss, 2) if max_rss is not None else None,
        rss_slope_mb_per_iter=round(rss_slope, 4) if rss_slope is not None else None,
        budget_exceeded=budget_exceeded,
        first_error=errors[0] if errors else None,
        error_samples=errors[:16],
    )

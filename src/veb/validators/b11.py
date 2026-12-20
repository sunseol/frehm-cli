"""Independent B11 validator: strict plan binding, signal/returncode consistency, temp/orphan hygiene, baseline match."""

from __future__ import annotations

import json
import math
import re
import signal
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from veb.contracts.b11 import B11ScenarioPlan

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


@dataclass
class B11ValidationReport:
    passed: bool
    error_codes: list[str]
    total_errors: int
    orphan_process_count: int | None = None
    attempt1_canonical_published: bool | None = None
    residual_temp_after_cleanup: int | None = None
    recovery_matches_baseline: bool = False
    first_error: dict[str, Any] | None = None
    error_samples: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "error_codes": list(self.error_codes),
            "total_errors": self.total_errors,
            "orphan_process_count": self.orphan_process_count,
            "attempt1_canonical_published": self.attempt1_canonical_published,
            "residual_temp_after_cleanup": self.residual_temp_after_cleanup,
            "recovery_matches_baseline": self.recovery_matches_baseline,
            "first_error": self.first_error,
            "error_samples": self.error_samples,
        }


def _record(codes: list[str], code: str) -> None:
    if code not in codes:
        codes.append(code)


def _is_strict_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _is_finite_pos(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)) and float(v) > 0.0


def _is_hex64(v: Any) -> bool:
    return isinstance(v, str) and bool(_HEX64_RE.match(v))


def validate_b11_report(plan: B11ScenarioPlan, summary_path: Path) -> B11ValidationReport:
    p = Path(summary_path)
    if not p.is_file():
        err = {"code": "FAIL_SUMMARY_MISSING", "message": f"B11 summary missing: {p}"}
        return B11ValidationReport(
            passed=False, error_codes=["FAIL_SUMMARY_MISSING"], total_errors=1,
            first_error=err, error_samples=[err],
        )

    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        err = {"code": "FAIL_SCHEMA_INVALID", "message": f"Malformed B11 summary JSON: {exc}"}
        return B11ValidationReport(
            passed=False, error_codes=["FAIL_SCHEMA_INVALID"], total_errors=1,
            first_error=err, error_samples=[err],
        )

    if not isinstance(data, dict):
        err = {"code": "FAIL_SCHEMA_INVALID", "message": "B11 summary root must be a JSON object"}
        return B11ValidationReport(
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

    # 2) Attempt ID lineage & positive finite timings
    a1_id = data.get("attempt1_id")
    a2_id = data.get("attempt2_id")
    a2_parent = data.get("attempt2_parent_id")
    if not (_is_strict_int(a1_id) and _is_strict_int(a2_id) and _is_strict_int(a2_parent)):
        err = {"code": "FAIL_SCHEMA_INVALID", "field": "attempt_ids", "observed": [a1_id, a2_id, a2_parent]}
        errors.append(err)
        _record(codes, err["code"])
    elif not (int(a1_id) >= 1 and int(a2_id) > int(a1_id) and int(a2_parent) == int(a1_id)):
        err = {
            "code": "FAIL_RECORD_INCONSISTENCY",
            "field": "attempt_lineage",
            "attempt1_id": a1_id,
            "attempt2_id": a2_id,
            "attempt2_parent_id": a2_parent,
        }
        errors.append(err)
        _record(codes, err["code"])

    for tf in ("baseline_export_ns", "attempt1_elapsed_ns", "attempt2_export_ns"):
        if not _is_finite_pos(data.get(tf)):
            err = {"code": "FAIL_SCHEMA_INVALID", "field": tf, "observed": data.get(tf)}
            errors.append(err)
            _record(codes, err["code"])

    # 3) Actual signal & returncode verification (must match plan.recovery_op.kill_signal!)
    expected_sig_name = plan.recovery_op.kill_signal
    expected_rc = -int(signal.SIGKILL if expected_sig_name == "SIGKILL" else signal.SIGTERM)
    obs_sig_name = data.get("attempt1_kill_signal")
    obs_rc = data.get("attempt1_returncode")
    obs_killed = data.get("attempt1_killed_by_signal")

    if obs_sig_name != expected_sig_name:
        err = {"code": "FAIL_KILL_SIGNAL_MISMATCH", "expected": expected_sig_name, "observed": obs_sig_name}
        errors.append(err)
        _record(codes, err["code"])

    if not _is_strict_int(obs_rc) or not isinstance(obs_killed, bool):
        err = {
            "code": "FAIL_SCHEMA_INVALID",
            "field": "attempt1_returncode/attempt1_killed_by_signal",
            "observed": [obs_rc, obs_killed],
        }
        errors.append(err)
        _record(codes, err["code"])
    else:
        if obs_killed != (int(obs_rc) < 0):
            err = {
                "code": "FAIL_RECORD_INCONSISTENCY",
                "message": "attempt1_killed_by_signal contradicts attempt1_returncode",
                "attempt1_returncode": obs_rc,
                "attempt1_killed_by_signal": obs_killed,
            }
            errors.append(err)
            _record(codes, err["code"])
        if not obs_killed or int(obs_rc) != expected_rc:
            err = {
                "code": "FAIL_KILL_NOT_OBSERVED",
                "expected_returncode": expected_rc,
                "observed_returncode": obs_rc,
                "attempt1_killed_by_signal": obs_killed,
            }
            errors.append(err)
            _record(codes, err["code"])

    # 4) Orphan process count & PID list consistency
    raw_orphans = data.get("orphan_process_count")
    raw_orphan_pids = data.get("orphan_pids")
    orphans: int | None = None
    if not _is_strict_int(raw_orphans) or int(raw_orphans) < 0:
        err = {"code": "FAIL_SCHEMA_INVALID", "field": "orphan_process_count", "observed": raw_orphans}
        errors.append(err)
        _record(codes, err["code"])
    else:
        orphans = int(raw_orphans)
        if orphans > plan.expect.max_orphan_processes:
            err = {"code": "FAIL_ORPHAN_PROCESS_REMAINING", "orphan_process_count": orphans}
            errors.append(err)
            _record(codes, err["code"])
    if not isinstance(raw_orphan_pids, list) or not all(_is_strict_int(x) for x in raw_orphan_pids):
        err = {"code": "FAIL_SCHEMA_INVALID", "field": "orphan_pids", "observed": raw_orphan_pids}
        errors.append(err)
        _record(codes, err["code"])
    elif orphans is not None and len(raw_orphan_pids) != orphans:
        # Only flag if not already failed by synthetic count-only mutation; still enforce consistency
        err = {
            "code": "FAIL_RECORD_INCONSISTENCY",
            "field": "orphan_pids",
            "orphan_process_count": orphans,
            "orphan_pids_len": len(raw_orphan_pids),
        }
        errors.append(err)
        _record(codes, err["code"])

    # 5) Attempt 1 canonical output NOT published
    raw_pub = data.get("attempt1_canonical_published")
    attempt1_pub: bool | None = None
    if not isinstance(raw_pub, bool):
        err = {"code": "FAIL_SCHEMA_INVALID", "field": "attempt1_canonical_published", "observed": raw_pub}
        errors.append(err)
        _record(codes, err["code"])
    else:
        attempt1_pub = raw_pub
        if plan.expect.forbid_corrupt_final_publish and attempt1_pub:
            err = {"code": "FAIL_CORRUPT_OUTPUT_PUBLISHED", "attempt1_canonical_path": data.get("attempt1_canonical_path")}
            errors.append(err)
            _record(codes, err["code"])

    # 6) Residual temp files & cleanup consistency
    raw_res_after = data.get("residual_temp_after_cleanup")
    raw_rem_files = data.get("remaining_temp_files")
    raw_before = data.get("residual_temp_before_cleanup")
    raw_cleaned = data.get("cleaned_temp_files")
    residual_after: int | None = None

    if not _is_strict_int(raw_res_after) or int(raw_res_after) < 0:
        err = {"code": "FAIL_SCHEMA_INVALID", "field": "residual_temp_after_cleanup", "observed": raw_res_after}
        errors.append(err)
        _record(codes, err["code"])
    else:
        residual_after = int(raw_res_after)
        if residual_after > plan.expect.max_residual_temp_after_cleanup:
            err = {
                "code": "FAIL_RESIDUAL_TEMP_FILES",
                "residual_temp_after_cleanup": residual_after,
                "remaining_files": raw_rem_files,
            }
            errors.append(err)
            _record(codes, err["code"])

    if not isinstance(raw_rem_files, list) or not all(isinstance(x, str) for x in raw_rem_files):
        err = {"code": "FAIL_SCHEMA_INVALID", "field": "remaining_temp_files", "observed": raw_rem_files}
        errors.append(err)
        _record(codes, err["code"])
    elif residual_after is not None and len(raw_rem_files) != residual_after and "FAIL_RESIDUAL_TEMP_FILES" not in codes:
        err = {
            "code": "FAIL_RECORD_INCONSISTENCY",
            "field": "remaining_temp_files",
            "residual_temp_after_cleanup": residual_after,
            "remaining_temp_files_len": len(raw_rem_files),
        }
        errors.append(err)
        _record(codes, err["code"])

    if not isinstance(raw_before, list) or not isinstance(raw_cleaned, list):
        err = {"code": "FAIL_SCHEMA_INVALID", "field": "residual_temp_before_cleanup/cleaned_temp_files"}
        errors.append(err)
        _record(codes, err["code"])
    else:
        uncleaned = set(raw_before) - set(raw_cleaned)
        if uncleaned and (residual_after == 0):
            err = {
                "code": "FAIL_RECORD_INCONSISTENCY",
                "message": "Temp files present before cleanup were neither cleaned nor listed as remaining",
                "uncleaned": sorted(uncleaned),
            }
            errors.append(err)
            _record(codes, err["code"])

    # 7) Attempt 2 recovery & baseline pixel SHA-256 equivalence
    raw_att2_ok = data.get("attempt2_succeeded")
    base_sha = data.get("baseline_decoded_pixels_sha256")
    rec_sha = data.get("recovery_decoded_pixels_sha256")
    base_frames = data.get("baseline_frames")
    rec_frames = data.get("recovery_frames")
    raw_match_flag = data.get("recovery_matches_baseline_pixels")

    if not isinstance(raw_att2_ok, bool):
        err = {"code": "FAIL_SCHEMA_INVALID", "field": "attempt2_succeeded", "observed": raw_att2_ok}
        errors.append(err)
        _record(codes, err["code"])
        att2_ok = False
    else:
        att2_ok = raw_att2_ok

    if not (_is_hex64(base_sha) and _is_hex64(rec_sha)):
        err = {
            "code": "FAIL_SCHEMA_INVALID",
            "field": "decoded_pixels_sha256",
            "baseline": base_sha,
            "recovery": rec_sha,
        }
        errors.append(err)
        _record(codes, err["code"])

    if not (_is_strict_int(base_frames) and _is_strict_int(rec_frames)):
        err = {"code": "FAIL_SCHEMA_INVALID", "field": "baseline_frames/recovery_frames", "observed": [base_frames, rec_frames]}
        errors.append(err)
        _record(codes, err["code"])
        matches_baseline = False
    else:
        matches_baseline = bool(
            _is_hex64(base_sha)
            and _is_hex64(rec_sha)
            and base_sha == rec_sha
            and int(base_frames) == int(rec_frames) == plan.recovery_op.frames
        )

    if isinstance(raw_match_flag, bool) and raw_match_flag != matches_baseline and matches_baseline:
        err = {"code": "FAIL_RECORD_INCONSISTENCY", "field": "recovery_matches_baseline_pixels"}
        errors.append(err)
        _record(codes, err["code"])

    if not att2_ok or (plan.expect.require_baseline_pixel_match and not matches_baseline):
        err = {
            "code": "FAIL_RECOVERY_BASELINE_MISMATCH",
            "attempt2_succeeded": att2_ok,
            "baseline_decoded_pixels_sha256": base_sha,
            "recovery_decoded_pixels_sha256": rec_sha,
            "baseline_frames": base_frames,
            "recovery_frames": rec_frames,
        }
        errors.append(err)
        _record(codes, err["code"])

    return B11ValidationReport(
        passed=(len(codes) == 0),
        error_codes=codes,
        total_errors=len(errors),
        orphan_process_count=orphans,
        attempt1_canonical_published=attempt1_pub,
        residual_temp_after_cleanup=residual_after,
        recovery_matches_baseline=matches_baseline,
        first_error=errors[0] if errors else None,
        error_samples=errors[:16],
    )

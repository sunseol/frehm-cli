"""B08 independent validator: 10px image move, restore equivalence, preserved region, and M10 stale cache."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from veb.contracts.b08 import B08ScenarioPlan
from veb.validators.b01 import _require_tool
from veb.validators.b05 import validate_b05_output
from veb.validators.b07 import _decode_specific_frames_y

try:
    import numpy as _np  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    _np = None


@dataclass
class B08ValidationReport:
    passed: bool
    error_codes: list[str]
    total_errors: int
    expected_frame_count: int
    observed_frame_count: int
    first_error: dict[str, Any] | None = None
    moved_b05_report: dict[str, Any] = field(default_factory=dict)
    restored_b05_report: dict[str, Any] = field(default_factory=dict)
    region_checks: dict[str, Any] = field(default_factory=dict)
    error_samples: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "error_codes": list(self.error_codes),
            "total_errors": self.total_errors,
            "expected_frame_count": self.expected_frame_count,
            "observed_frame_count": self.observed_frame_count,
            "first_error": self.first_error,
            "moved_b05_report": self.moved_b05_report,
            "restored_b05_report": self.restored_b05_report,
            "region_checks": self.region_checks,
            "error_samples": self.error_samples,
        }


def _record(codes: list[str], code: str) -> None:
    if code not in codes:
        codes.append(code)


def validate_b08_output(
    plan: B08ScenarioPlan,
    *,
    moved_media: Path,
    restored_media: Path,
    baseline_media: Path | None = None,
    timeout_s: float = 180.0,
) -> B08ValidationReport:
    """Validate B08 move (+dx,+dy) and restore (-dx,-dy) outputs against independent B05 oracles and baseline."""
    ffmpeg_path = _require_tool("ffmpeg")
    moved_path = Path(moved_media)
    restored_path = Path(restored_media)
    target_id = plan.edit_op.target_layer_id

    error_codes: list[str] = []
    errors: list[dict[str, Any]] = []

    if not moved_path.is_file() or not restored_path.is_file():
        err = {
            "code": "FAIL_MEDIA_MISSING",
            "moved_exists": moved_path.is_file(),
            "restored_exists": restored_path.is_file(),
        }
        return B08ValidationReport(
            passed=False,
            error_codes=["FAIL_MEDIA_MISSING"],
            total_errors=1,
            expected_frame_count=plan.base_plan.input.frames,
            observed_frame_count=0,
            first_error=err,
            error_samples=[err],
        )

    # 1) Validate MOVED step against moved_plan oracle
    moved_rep = validate_b05_output(plan.moved_plan, moved_path, timeout_s=timeout_s)
    if not moved_rep.passed:
        # Check M10 stale cache: does moved_media match the OLD unmoved base_plan?
        moved_vs_base = validate_b05_output(plan.base_plan, moved_path, timeout_s=timeout_s)
        if moved_vs_base.passed:
            err = {
                "code": "FAIL_STALE_CACHE_RETURNED",
                "phase": "move",
                "target_layer_id": target_id,
                "message": "Move step returned unmoved pre-edit cached output",
            }
            errors.append(err)
            _record(error_codes, err["code"])
        else:
            failed_lids = {
                str(e.get("layer_id"))
                for e in moved_rep.error_samples
                if e.get("layer_id") is not None
            }
            non_target = [lid for lid in failed_lids if lid != target_id]
            if non_target:
                err = {
                    "code": "FAIL_PRESERVED_REGION_CORRUPTED",
                    "phase": "move",
                    "corrupted_layer_ids": sorted(non_target),
                    "underlying_codes": list(moved_rep.error_codes),
                }
                errors.append(err)
                _record(error_codes, err["code"])
            else:
                err = {
                    "code": "FAIL_MOVE_NOT_APPLIED",
                    "phase": "move",
                    "target_layer_id": target_id,
                    "underlying_codes": list(moved_rep.error_codes),
                }
                errors.append(err)
                _record(error_codes, err["code"])

    # 2) Validate RESTORED step against base_plan oracle
    restored_rep = validate_b05_output(plan.base_plan, restored_path, timeout_s=timeout_s)
    if not restored_rep.passed:
        # Check M10 stale cache: does restored_media still match moved_plan?
        restored_vs_moved = validate_b05_output(plan.moved_plan, restored_path, timeout_s=timeout_s)
        if restored_vs_moved.passed:
            err = {
                "code": "FAIL_STALE_CACHE_RETURNED",
                "phase": "restore",
                "target_layer_id": target_id,
                "message": "Restore step returned stale moved cached output instead of restored position",
            }
            errors.append(err)
            _record(error_codes, err["code"])
        else:
            failed_lids = {
                str(e.get("layer_id"))
                for e in restored_rep.error_samples
                if e.get("layer_id") is not None
            }
            non_target = [lid for lid in failed_lids if lid != target_id]
            if non_target:
                err = {
                    "code": "FAIL_PRESERVED_REGION_CORRUPTED",
                    "phase": "restore",
                    "corrupted_layer_ids": sorted(non_target),
                    "underlying_codes": list(restored_rep.error_codes),
                }
                errors.append(err)
                _record(error_codes, err["code"])
            else:
                err = {
                    "code": "FAIL_RESTORE_DRIFT",
                    "phase": "restore",
                    "target_layer_id": target_id,
                    "underlying_codes": list(restored_rep.error_codes),
                }
                errors.append(err)
                _record(error_codes, err["code"])

    # 3) Direct baseline comparison for preserved frames and restored equivalence
    region_checks: dict[str, Any] = {"baseline_compared": False}
    if baseline_media is not None and Path(baseline_media).is_file() and _np is not None:
        w, h = plan.base_plan.input.width, plan.base_plan.input.height
        target_ly = next(ly for ly in plan.base_plan.composite_op.layers if ly.id == target_id)
        mid_t = (target_ly.start_frame + target_ly.end_frame - 1) // 2
        preserved_f = [
            f for f in (10, 75, 135, 165)
            if f < plan.base_plan.input.frames and not (target_ly.start_frame <= f < target_ly.end_frame)
        ]
        sample_set = {mid_t, *preserved_f}
        bs_y = _decode_specific_frames_y(ffmpeg_path, Path(baseline_media), w, h, sample_set, timeout_s=timeout_s)
        mv_y = _decode_specific_frames_y(ffmpeg_path, moved_path, w, h, sample_set, timeout_s=timeout_s)
        rs_y = _decode_specific_frames_y(ffmpeg_path, restored_path, w, h, sample_set, timeout_s=timeout_s)

        max_pres_move = 0.0
        for pf in preserved_f:
            if pf in bs_y and pf in mv_y:
                d = float(_np.abs(
                    _np.frombuffer(mv_y[pf], dtype=_np.uint8).astype(_np.float32)
                    - _np.frombuffer(bs_y[pf], dtype=_np.uint8).astype(_np.float32)
                ).mean())
                max_pres_move = max(max_pres_move, d)

        restore_delta = 0.0
        if mid_t in bs_y and mid_t in rs_y:
            restore_delta = float(_np.abs(
                _np.frombuffer(rs_y[mid_t], dtype=_np.uint8).astype(_np.float32)
                - _np.frombuffer(bs_y[mid_t], dtype=_np.uint8).astype(_np.float32)
            ).mean())

        region_checks = {
            "baseline_compared": True,
            "target_mid_frame": mid_t,
            "max_preserved_move_mean_y_delta": round(max_pres_move, 4),
            "restore_vs_baseline_mean_y_delta": round(restore_delta, 4),
        }
        if max_pres_move > plan.expect.preserved_max_yuv_delta and "FAIL_PRESERVED_REGION_CORRUPTED" not in error_codes:
            err = {
                "code": "FAIL_PRESERVED_REGION_CORRUPTED",
                "phase": "move_preserved_frame",
                "max_preserved_move_mean_y_delta": round(max_pres_move, 4),
            }
            errors.append(err)
            _record(error_codes, err["code"])
        if restore_delta > plan.expect.restore_max_yuv_delta and "FAIL_RESTORE_DRIFT" not in error_codes and "FAIL_STALE_CACHE_RETURNED" not in error_codes:
            err = {
                "code": "FAIL_RESTORE_DRIFT",
                "restore_vs_baseline_mean_y_delta": round(restore_delta, 4),
            }
            errors.append(err)
            _record(error_codes, err["code"])

    return B08ValidationReport(
        passed=(len(error_codes) == 0),
        error_codes=error_codes,
        total_errors=len(errors),
        expected_frame_count=plan.base_plan.input.frames,
        observed_frame_count=restored_rep.observed_frame_count,
        first_error=errors[0] if errors else None,
        moved_b05_report=moved_rep.to_dict(),
        restored_b05_report=restored_rep.to_dict(),
        region_checks=region_checks,
        error_samples=errors[:16],
    )

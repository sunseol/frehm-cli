"""B07 independent validator: changed region, preserved region, and M10 stale-cache detection."""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from veb.contracts.b07 import B07ScenarioPlan
from veb.validators.b01 import _require_tool
from veb.validators.b02 import _read_exact
from veb.validators.b04 import validate_b04_output

try:
    import numpy as _np  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    _np = None


@dataclass
class B07ValidationReport:
    passed: bool
    error_codes: list[str]
    total_errors: int
    expected_frame_count: int
    observed_frame_count: int
    first_error: dict[str, Any] | None = None
    edited_b04_report: dict[str, Any] = field(default_factory=dict)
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
            "edited_b04_report": self.edited_b04_report,
            "region_checks": self.region_checks,
            "error_samples": self.error_samples,
        }


def _decode_specific_frames_y(
    ffmpeg_path: str,
    media_path: Path,
    width: int,
    height: int,
    target_indices: set[int],
    timeout_s: float = 120.0,
) -> dict[int, bytes]:
    """Decode only the Y plane of specified frame indices in one streaming pass."""
    y_sz = width * height
    uv_sz = (width // 2) * (height // 2)
    frame_sz = y_sz + 2 * uv_sz
    max_idx = max(target_indices) if target_indices else -1
    proc = subprocess.Popen(
        [
            ffmpeg_path, "-nostdin", "-v", "error", "-xerror",
            "-i", str(media_path), "-map", "0:v:0",
            "-fps_mode", "passthrough", "-pix_fmt", "yuv420p", "-f", "rawvideo", "-",
        ],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    assert proc.stdout is not None
    out: dict[int, bytes] = {}
    idx = 0
    try:
        while idx <= max_idx:
            fb = _read_exact(proc.stdout, frame_sz)
            if not fb or len(fb) < frame_sz:
                break
            if idx in target_indices:
                out[idx] = fb[:y_sz]
            idx += 1
    finally:
        proc.stdout.close()
        try:
            proc.terminate()
        except OSError:
            pass
        proc.wait(timeout=min(timeout_s, 30.0))
    return out


def _record(codes: list[str], code: str) -> None:
    if code not in codes:
        codes.append(code)


def validate_b07_output(
    plan: B07ScenarioPlan,
    edited_media: Path,
    *,
    reference_bg_media: Path,
    baseline_media: Path | None = None,
    timeout_s: float = 180.0,
) -> B07ValidationReport:
    """Validate B07 single-character subtitle edit against edited oracle, baseline, and stale-cache rules."""
    ffmpeg_path = _require_tool("ffmpeg")
    edited_path = Path(edited_media)
    target_id = plan.edit_op.target_event_id

    if not edited_path.is_file():
        err = {"code": "FAIL_MEDIA_MISSING", "message": f"Edited media not found: {edited_path}"}
        return B07ValidationReport(
            passed=False,
            error_codes=["FAIL_MEDIA_MISSING"],
            total_errors=1,
            expected_frame_count=plan.edited_plan.input.frames,
            observed_frame_count=0,
            first_error=err,
            error_samples=[err],
        )

    edited_rep = validate_b04_output(
        plan.edited_plan, edited_path, reference_bg_media=Path(reference_bg_media), timeout_s=timeout_s
    )
    error_codes: list[str] = []
    errors: list[dict[str, Any]] = []

    target_ev = next(ev for ev in plan.edited_plan.render_op.events if ev.id == target_id)
    mid_target = (target_ev.start_frame + target_ev.end_frame - 1) // 2

    # Check if edited_media failed the target event vs preserved events
    if not edited_rep.passed:
        # Check M10 stale cache: does edited_media actually satisfy the OLD base_plan?
        base_rep = validate_b04_output(
            plan.base_plan, edited_path, reference_bg_media=Path(reference_bg_media), timeout_s=timeout_s
        )
        if base_rep.passed:
            err = {
                "code": "FAIL_STALE_CACHE_RETURNED",
                "target_event_id": target_id,
                "message": "Output matches pre-edit baseline oracle instead of edited subtitle",
            }
            errors.append(err)
            _record(error_codes, err["code"])
        else:
            # Inspect which events failed in edited_rep
            failed_event_ids = {
                str(e.get("event_id"))
                for e in edited_rep.error_samples
                if e.get("event_id") is not None
            }
            non_target_failures = [eid for eid in failed_event_ids if eid != target_id]
            if non_target_failures:
                err = {
                    "code": "FAIL_PRESERVED_REGION_CORRUPTED",
                    "corrupted_event_ids": sorted(non_target_failures),
                    "underlying_codes": list(edited_rep.error_codes),
                }
                errors.append(err)
                _record(error_codes, err["code"])
            if target_id in failed_event_ids or (not non_target_failures and edited_rep.error_codes):
                # Distinguish target edit not applied from generic stream/timing error
                stream_codes = [
                    c for c in edited_rep.error_codes
                    if c.startswith("FAIL_PTS") or c.startswith("FAIL_FRAME") or c.startswith("FAIL_END") or c.startswith("FAIL_RESOLUTION")
                ]
                if stream_codes:
                    for sc in stream_codes:
                        _record(error_codes, sc)
                        errors.append({"code": sc, "source": "edited_b04_report"})
                else:
                    err = {
                        "code": "FAIL_EDIT_NOT_APPLIED",
                        "target_event_id": target_id,
                        "underlying_codes": list(edited_rep.error_codes),
                    }
                    errors.append(err)
                    _record(error_codes, err["code"])

    # Direct changed-region and preserved-region pixel diff vs baseline_media (when available)
    region_checks: dict[str, Any] = {"baseline_compared": False}
    if baseline_media is not None and Path(baseline_media).is_file() and _np is not None:
        w, h = plan.edited_plan.input.width, plan.edited_plan.input.height
        # Pick 5 preserved sample frames spanning untouched segments
        preserved_frames = [
            f for f in (10, 120, 240, 420, 560)
            if f < plan.edited_plan.input.frames and not (target_ev.start_frame <= f < target_ev.end_frame)
        ]
        sample_set = {mid_target, *preserved_frames}
        ed_y = _decode_specific_frames_y(ffmpeg_path, edited_path, w, h, sample_set, timeout_s=timeout_s)
        bs_y = _decode_specific_frames_y(ffmpeg_path, Path(baseline_media), w, h, sample_set, timeout_s=timeout_s)

        if mid_target in ed_y and mid_target in bs_y:
            ea = _np.frombuffer(ed_y[mid_target], dtype=_np.uint8).reshape((h, w)).astype(_np.float32)
            ba = _np.frombuffer(bs_y[mid_target], dtype=_np.uint8).reshape((h, w)).astype(_np.float32)
            # Target event band around (x, y)
            y0 = max(0, target_ev.y - 4)
            y1 = min(h, target_ev.y + 40)
            x0 = max(0, target_ev.x - 4)
            x1 = min(w, w - 8)
            diff_band = _np.abs(ea[y0:y1, x0:x1] - ba[y0:y1, x0:x1])
            max_changed_delta = float(diff_band.max())
            changed_px_count = int((diff_band > 20.0).sum())

            preserved_deltas: dict[int, float] = {}
            max_preserved_delta = 0.0
            for pf in preserved_frames:
                if pf in ed_y and pf in bs_y:
                    pe = _np.frombuffer(ed_y[pf], dtype=_np.uint8).astype(_np.float32)
                    pb = _np.frombuffer(bs_y[pf], dtype=_np.uint8).astype(_np.float32)
                    md = float(_np.abs(pe - pb).mean())
                    preserved_deltas[pf] = round(md, 4)
                    if md > max_preserved_delta:
                        max_preserved_delta = md

            region_checks = {
                "baseline_compared": True,
                "target_mid_frame": mid_target,
                "changed_region_max_luma_delta": round(max_changed_delta, 3),
                "changed_region_pixel_count": changed_px_count,
                "preserved_frame_mean_luma_deltas": preserved_deltas,
                "max_preserved_mean_luma_delta": round(max_preserved_delta, 4),
            }

            if max_changed_delta <= plan.expect.stale_cache_match_max_luma_delta:
                if "FAIL_STALE_CACHE_RETURNED" not in error_codes:
                    err = {
                        "code": "FAIL_STALE_CACHE_RETURNED",
                        "target_mid_frame": mid_target,
                        "changed_region_max_luma_delta": round(max_changed_delta, 3),
                    }
                    errors.append(err)
                    _record(error_codes, err["code"])
            elif max_changed_delta < plan.expect.changed_region_min_luma_delta:
                if "FAIL_EDIT_NOT_APPLIED" not in error_codes:
                    err = {
                        "code": "FAIL_EDIT_NOT_APPLIED",
                        "target_mid_frame": mid_target,
                        "changed_region_max_luma_delta": round(max_changed_delta, 3),
                    }
                    errors.append(err)
                    _record(error_codes, err["code"])

            if max_preserved_delta > plan.expect.preserved_region_max_luma_delta:
                if "FAIL_PRESERVED_REGION_CORRUPTED" not in error_codes:
                    err = {
                        "code": "FAIL_PRESERVED_REGION_CORRUPTED",
                        "max_preserved_mean_luma_delta": round(max_preserved_delta, 4),
                        "limit": plan.expect.preserved_region_max_luma_delta,
                    }
                    errors.append(err)
                    _record(error_codes, err["code"])

    return B07ValidationReport(
        passed=(len(error_codes) == 0),
        error_codes=error_codes,
        total_errors=len(errors),
        expected_frame_count=plan.edited_plan.input.frames,
        observed_frame_count=edited_rep.observed_frame_count,
        first_error=errors[0] if errors else None,
        edited_b04_report=edited_rep.to_dict(),
        region_checks=region_checks,
        error_samples=errors[:16],
    )

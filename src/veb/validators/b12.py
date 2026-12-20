"""Independent B12 validator: strict plan binding, per-step order/action/params/state replay, cost/call/intervention consistency, final video/audio."""

from __future__ import annotations

import json
import math
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from veb.contracts.b04 import resolve_b04_font_path
from veb.contracts.b12 import B12ScenarioPlan, apply_b12_action, initial_b12_state
from veb.fixtures.b04_font import load_b04_font, render_subtitle_layout
from veb.oracle.b05 import blend_source_over_rgb, rgb_to_bt709_tv_yuv
from veb.validators.b01 import _mean_yuv_in_box, _require_tool
from veb.validators.b02 import _read_exact

try:
    import numpy as _np  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    _np = None


@dataclass
class B12ValidationReport:
    passed: bool
    error_codes: list[str]
    total_errors: int
    execution_mode: str = "unknown"
    steps_verified: int = 0
    failed_steps: int | None = None
    human_interventions: int | None = None
    external_api_calls: int | None = None
    external_api_cost_usd: float | None = None
    final_video_passed: bool = False
    final_video_frames: int = 0
    final_audio_present: bool = False
    first_error: dict[str, Any] | None = None
    step_checks: list[dict[str, Any]] = field(default_factory=list)
    final_video_checks: dict[str, Any] = field(default_factory=dict)
    error_samples: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "error_codes": list(self.error_codes),
            "total_errors": self.total_errors,
            "execution_mode": self.execution_mode,
            "steps_verified": self.steps_verified,
            "failed_steps": self.failed_steps,
            "human_interventions": self.human_interventions,
            "external_api_calls": self.external_api_calls,
            "external_api_cost_usd": self.external_api_cost_usd,
            "final_video_passed": self.final_video_passed,
            "final_video_frames": self.final_video_frames,
            "final_audio_present": self.final_audio_present,
            "first_error": self.first_error,
            "step_checks": self.step_checks,
            "final_video_checks": self.final_video_checks,
            "error_samples": self.error_samples,
        }


def _record(codes: list[str], code: str) -> None:
    if code not in codes:
        codes.append(code)


def _is_strict_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _is_finite_nonneg(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)) and float(v) >= 0.0


def _yuv_delta(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return max(abs(a[0] - b[0]), abs(a[1] - b[1]), abs(a[2] - b[2]))


def _check_step_assertions(state: Any, assertions: dict[str, Any]) -> list[str]:
    if not isinstance(state, dict):
        return ["state_after is not an object"]
    mismatches: list[str] = []
    if "trim_frames" in assertions:
        tr = state.get("trim")
        if not isinstance(tr, dict) or not _is_strict_int(tr.get("start_frame")) or not _is_strict_int(tr.get("end_frame")):
            mismatches.append("trim object missing or malformed")
        else:
            actual = int(tr["end_frame"]) - int(tr["start_frame"])
            if actual != int(assertions["trim_frames"]):
                mismatches.append(f"trim_frames expected={assertions['trim_frames']} got={actual}")
    if "subtitle_count" in assertions:
        subs = state.get("subtitles")
        if not isinstance(subs, list) or len(subs) != int(assertions["subtitle_count"]):
            mismatches.append(f"subtitle_count expected={assertions['subtitle_count']} got={len(subs) if isinstance(subs, list) else type(subs).__name__}")
    if "subtitle_text" in assertions:
        subs = state.get("subtitles")
        if not isinstance(subs, list):
            mismatches.append("subtitles is not a list")
        else:
            for sid, exp_txt in assertions["subtitle_text"].items():
                found = next((s for s in subs if isinstance(s, dict) and s.get("id") == sid), None)
                if found is None or found.get("text") != exp_txt:
                    mismatches.append(f"subtitle[{sid}] expected='{exp_txt}' got={found.get('text') if found else None!r}")
    if "layer_count" in assertions:
        lys = state.get("layers")
        if not isinstance(lys, list) or len(lys) != int(assertions["layer_count"]):
            mismatches.append(f"layer_count expected={assertions['layer_count']} got={len(lys) if isinstance(lys, list) else type(lys).__name__}")
    if "layer_pos" in assertions:
        lys = state.get("layers")
        if not isinstance(lys, list):
            mismatches.append("layers is not a list")
        else:
            for lid, exp_xy in assertions["layer_pos"].items():
                found = next((ly for ly in lys if isinstance(ly, dict) and ly.get("id") == lid), None)
                if found is None or [found.get("x"), found.get("y")] != list(exp_xy):
                    mismatches.append(f"layer[{lid}].pos expected={exp_xy} got={[found.get('x'), found.get('y')] if found else None}")
    if "audio_enabled" in assertions:
        au = state.get("audio")
        if not isinstance(au, dict) or not isinstance(au.get("enabled"), bool) or au["enabled"] != bool(assertions["audio_enabled"]):
            mismatches.append(f"audio_enabled expected={assertions['audio_enabled']} got={au.get('enabled') if isinstance(au, dict) else None}")
    return mismatches


def _verify_final_video_and_audio(
    plan: B12ScenarioPlan,
    final_state: dict[str, Any],
    final_video_path: Path,
    timeout_s: float = 120.0,
) -> tuple[bool, int, bool, dict[str, Any], list[dict[str, Any]]]:
    ff = _require_tool("ffmpeg")
    ffp = _require_tool("ffprobe")
    errors: list[dict[str, Any]] = []
    if not final_video_path.is_file():
        return False, 0, False, {}, [{"code": "FAIL_FINAL_VIDEO_VERIFICATION", "reason": "Final video missing"}]

    probe = subprocess.run(
        [ffp, "-v", "error", "-show_streams", "-of", "json", str(final_video_path)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout_s,
    )
    if probe.returncode != 0:
        return False, 0, False, {}, [{"code": "FAIL_FINAL_VIDEO_VERIFICATION", "reason": "ffprobe failed"}]
    streams = json.loads(probe.stdout).get("streams", [])
    vstreams = [s for s in streams if s.get("codec_type") == "video"]
    astreams = [s for s in streams if s.get("codec_type") == "audio"]
    audio_present = len(astreams) >= 1
    if len(vstreams) != 1 or not audio_present:
        errors.append(
            {"code": "FAIL_FINAL_VIDEO_VERIFICATION", "video_streams": len(vstreams), "audio_streams": len(astreams)}
        )
        return False, 0, audio_present, {}, errors

    w, h = plan.input.width, plan.input.height
    y_sz = w * h
    uv_sz = (w // 2) * (h // 2)
    frame_sz = y_sz + 2 * uv_sz

    check_frames = {20, 55, 82}
    dec = subprocess.Popen(
        [
            ff, "-nostdin", "-v", "error", "-xerror",
            "-i", str(final_video_path), "-map", "0:v:0",
            "-fps_mode", "passthrough", "-pix_fmt", "yuv420p", "-f", "rawvideo", "-",
        ],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    assert dec.stdout is not None
    frames_read = 0
    captured: dict[int, bytes] = {}
    try:
        while True:
            fb = _read_exact(dec.stdout, frame_sz)
            if not fb or len(fb) < frame_sz:
                break
            if frames_read in check_frames:
                captured[frames_read] = fb
            frames_read += 1
    finally:
        dec.stdout.close()
        dec.wait(timeout=60)

    if frames_read != plan.expect.final_frames:
        errors.append(
            {"code": "FAIL_FINAL_VIDEO_VERIFICATION", "expected_frames": plan.expect.final_frames, "observed_frames": frames_read}
        )

    checks: dict[str, Any] = {"observed_frames": frames_read, "audio_present": audio_present}

    if _np is None:
        errors.append({"code": "FAIL_VALIDATOR_ENV", "reason": "numpy is required to validate B12 final video/audio"})
        return False, frames_read, audio_present, checks, errors

    subs_list = final_state.get("subtitles", []) if isinstance(final_state, dict) else []
    sub2 = next((s for s in subs_list if isinstance(s, dict) and s.get("id") == "SUB_2"), None)
    sub3 = next((s for s in subs_list if isinstance(s, dict) and s.get("id") == "SUB_3"), None)

    if 55 in captured:
        fb = captured[55]
        bg = plan.input.bg_rgb
        lay1_rgb = (220, 40, 40)
        lay2_rgba = (40, 220, 60, 160)
        exp_lay1_yuv = rgb_to_bt709_tv_yuv(*lay1_rgb)
        exp_ov_yuv = rgb_to_bt709_tv_yuv(*blend_source_over_rgb(lay1_rgb, lay2_rgba))

        obs_lay1 = _mean_yuv_in_box(fb, w, h, {"x": 68, "y": 60, "w": 32, "h": 32})
        obs_ov = _mean_yuv_in_box(fb, w, h, {"x": 132, "y": 82, "w": 32, "h": 32})
        d_l1 = _yuv_delta(obs_lay1, exp_lay1_yuv)
        d_ov = _yuv_delta(obs_ov, exp_ov_yuv)
        checks["lay1_solo_yuv_delta"] = round(d_l1, 3)
        checks["lay1_lay2_overlap_yuv_delta"] = round(d_ov, 3)
        if d_l1 > plan.expect.max_patch_yuv_delta or d_ov > plan.expect.max_patch_yuv_delta:
            errors.append({"code": "FAIL_FINAL_VIDEO_VERIFICATION", "lay1_delta": d_l1, "overlap_delta": d_ov})

        if sub2 is None:
            errors.append({"code": "FAIL_FINAL_VIDEO_VERIFICATION", "reason": "SUB_2 missing in final_state"})
        else:
            font = load_b04_font(resolve_b04_font_path(plan.font.path), expected_sha256=plan.font.sha256)
            lay_expected = render_subtitle_layout(
                sub2["text"], font, origin_x=sub2["x"], origin_y=sub2["y"],
                scale=plan.font.scale, char_spacing=plan.font.char_spacing,
                line_spacing=plan.font.line_spacing, normalization=plan.font.normalization,
            )
            lay_stale = render_subtitle_layout(
                "가격 10,000원", font, origin_x=sub2["x"], origin_y=sub2["y"],
                scale=plan.font.scale, char_spacing=plan.font.char_spacing,
                line_spacing=plan.font.line_spacing, normalization=plan.font.normalization,
            )
            oy = _np.frombuffer(fb, dtype=_np.uint8, count=y_sz).reshape((h, w)).astype(_np.float32)
            bg_y = rgb_to_bt709_tv_yuv(*bg)[0]

            def _fg_pixels(lay: Any) -> list[tuple[int, int]]:
                pts: list[tuple[int, int]] = []
                mask = lay.mask
                lw, lh = lay.width, lay.height
                ox, oy_l = lay.origin_x, lay.origin_y
                for ly_i in range(lh):
                    row_off = ly_i * lw
                    for lx_i in range(lw):
                        if mask[row_off + lx_i]:
                            px, py = ox + lx_i, oy_l + ly_i
                            if 0 <= px < w and 0 <= py < h:
                                pts.append((px, py))
                return pts

            exp_pts = _fg_pixels(lay_expected)
            stale_pts = _fg_pixels(lay_stale)
            exp_set = set(exp_pts)
            stale_set = set(stale_pts)
            only_exp = list(exp_set - stale_set)
            only_stale = list(stale_set - exp_set)
            exp_only_luma = sum(float(oy[py, px] - bg_y) for px, py in only_exp) / max(1, len(only_exp))
            stale_only_luma = sum(float(oy[py, px] - bg_y) for px, py in only_stale) / max(1, len(only_stale))
            checks["sub2_expected_only_luma_contrast"] = round(exp_only_luma, 2)
            checks["sub2_stale_only_luma_contrast"] = round(stale_only_luma, 2)
            checks["sub2_fg_contrast"] = round(sum(float(oy[py, px] - bg_y) for px, py in exp_pts) / max(1, len(exp_pts)), 2)
            if exp_only_luma < 40.0 or exp_only_luma <= stale_only_luma + 25.0:
                errors.append(
                    {
                        "code": "FAIL_FINAL_VIDEO_VERIFICATION",
                        "reason": "Edited subtitle SUB_2 text mismatch (or stale pre-edit text rendered)",
                        "exp_only_luma": round(exp_only_luma, 2),
                        "stale_only_luma": round(stale_only_luma, 2),
                    }
                )

    if 82 in captured:
        fb82 = captured[82]
        oy82 = _np.frombuffer(fb82, dtype=_np.uint8, count=y_sz).reshape((h, w)).astype(_np.float32)
        bg_y = rgb_to_bt709_tv_yuv(*plan.input.bg_rgb)[0]
        if sub3 is None:
            errors.append({"code": "FAIL_FINAL_VIDEO_VERIFICATION", "reason": "SUB_3 missing in final_state"})
        else:
            font = load_b04_font(resolve_b04_font_path(plan.font.path), expected_sha256=plan.font.sha256)
            lay3 = render_subtitle_layout(
                sub3["text"], font, origin_x=sub3["x"], origin_y=sub3["y"],
                scale=plan.font.scale, char_spacing=plan.font.char_spacing,
                line_spacing=plan.font.line_spacing, normalization=plan.font.normalization,
            )
            pts3 = [
                (lay3.origin_x + lx_i, lay3.origin_y + ly_i)
                for ly_i in range(lay3.height)
                for lx_i in range(lay3.width)
                if lay3.mask[ly_i * lay3.width + lx_i]
                and 0 <= lay3.origin_x + lx_i < w
                and 0 <= lay3.origin_y + ly_i < h
            ]
            c3 = sum(float(oy82[py, px] - bg_y) for px, py in pts3) / max(1, len(pts3))
            checks["sub3_fg_contrast"] = round(c3, 2)
            if c3 < 40.0:
                errors.append({"code": "FAIL_FINAL_VIDEO_VERIFICATION", "reason": "Closing subtitle SUB_3 missing", "contrast": round(c3, 2)})

    adec = subprocess.run(
        [ff, "-nostdin", "-v", "error", "-i", str(final_video_path), "-map", "0:a:0", "-f", "s16le", "-ac", "2", "-ar", str(plan.input.sample_rate), "-"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60,
    )
    if adec.returncode == 0 and len(adec.stdout) > 0:
        arr = _np.frombuffer(adec.stdout, dtype="<i2")
        rms = float(_np.sqrt(_np.mean((arr.astype(_np.float64) / 32767.0) ** 2)))
        clipped = int((_np.abs(arr) >= 32766).sum())
        checks["audio_rms"] = round(rms, 4)
        checks["audio_clipped_samples"] = clipped
        if rms < 0.02 or clipped > 16:
            errors.append({"code": "FAIL_FINAL_VIDEO_VERIFICATION", "reason": "Audio silent or clipped", "rms": rms, "clipped": clipped})
    else:
        errors.append({"code": "FAIL_FINAL_VIDEO_VERIFICATION", "reason": "Audio decode failed"})

    return (len(errors) == 0), frames_read, audio_present, checks, errors


def validate_b12_output(
    plan: B12ScenarioPlan,
    *,
    summary_path: Path,
    final_video_path: Path,
    timeout_s: float = 120.0,
) -> B12ValidationReport:
    sp = Path(summary_path)
    if not sp.is_file():
        err = {"code": "FAIL_SUMMARY_MISSING", "message": f"B12 summary missing: {sp}"}
        return B12ValidationReport(
            passed=False, error_codes=["FAIL_SUMMARY_MISSING"], total_errors=1,
            first_error=err, error_samples=[err],
        )

    try:
        data = json.loads(sp.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        err = {"code": "FAIL_SCHEMA_INVALID", "message": f"Malformed B12 summary JSON: {exc}"}
        return B12ValidationReport(
            passed=False, error_codes=["FAIL_SCHEMA_INVALID"], total_errors=1,
            first_error=err, error_samples=[err],
        )

    if not isinstance(data, dict):
        err = {"code": "FAIL_SCHEMA_INVALID", "message": "B12 summary root must be a JSON object"}
        return B12ValidationReport(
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

    # 2) Required top-level metadata (missing cost/calls NEVER silently defaults to 0!)
    exec_mode = data.get("execution_mode")
    if exec_mode not in ("replay_fixed_history", "agent_live_session"):
        err = {"code": "FAIL_EXECUTION_MODE_INVALID", "execution_mode": exec_mode}
        errors.append(err)
        _record(codes, err["code"])
        exec_mode_str = str(exec_mode)
    else:
        exec_mode_str = str(exec_mode)

    raw_ext_calls = data.get("external_api_calls")
    ext_calls: int | None = None
    if not _is_strict_int(raw_ext_calls) or int(raw_ext_calls) < 0:
        err = {"code": "FAIL_SCHEMA_INVALID", "field": "external_api_calls", "observed": raw_ext_calls}
        errors.append(err)
        _record(codes, err["code"])
    else:
        ext_calls = int(raw_ext_calls)

    raw_ext_cost = data.get("external_api_cost_usd")
    ext_cost: float | None = None
    if not _is_finite_nonneg(raw_ext_cost):
        err = {"code": "FAIL_SCHEMA_INVALID", "field": "external_api_cost_usd", "observed": raw_ext_cost}
        errors.append(err)
        _record(codes, err["code"])
    else:
        ext_cost = float(raw_ext_cost)

    raw_interventions = data.get("human_interventions")
    interventions: int | None = None
    if not _is_strict_int(raw_interventions) or int(raw_interventions) < 0:
        err = {"code": "FAIL_SCHEMA_INVALID", "field": "human_interventions", "observed": raw_interventions}
        errors.append(err)
        _record(codes, err["code"])
    else:
        interventions = int(raw_interventions)

    raw_failed = data.get("failed_steps")
    failed_steps: int | None = None
    if not _is_strict_int(raw_failed) or int(raw_failed) < 0:
        err = {"code": "FAIL_SCHEMA_INVALID", "field": "failed_steps", "observed": raw_failed}
        errors.append(err)
        _record(codes, err["code"])
    else:
        failed_steps = int(raw_failed)

    raw_render_ns = data.get("final_render_ns")
    if not _is_finite_nonneg(raw_render_ns) or float(raw_render_ns) <= 0.0:
        err = {"code": "FAIL_SCHEMA_INVALID", "field": "final_render_ns", "observed": raw_render_ns}
        errors.append(err)
        _record(codes, err["code"])

    if plan.expect.forbid_external_api and (
        (ext_calls is not None and ext_calls > 0) or (ext_cost is not None and ext_cost > 0.0)
    ):
        err = {"code": "FAIL_EXTERNAL_API_FORBIDDEN", "external_api_calls": ext_calls, "external_api_cost_usd": ext_cost}
        errors.append(err)
        _record(codes, err["code"])

    if interventions is not None and interventions > plan.expect.max_human_interventions:
        err = {"code": "FAIL_INTERVENTION_EXCEEDED", "human_interventions": interventions, "limit": plan.expect.max_human_interventions}
        errors.append(err)
        _record(codes, err["code"])

    if failed_steps is not None and failed_steps > plan.expect.max_failed_steps:
        err = {"code": "FAIL_STEP_FAILURES_EXCEEDED", "failed_steps": failed_steps, "limit": plan.expect.max_failed_steps}
        errors.append(err)
        _record(codes, err["code"])

    # 3) Step-by-step strict validation + independent expected-state replay
    raw_records = data.get("step_records")
    step_checks: list[dict[str, Any]] = []
    steps_ok = 0
    expected_state = initial_b12_state(plan)

    if not isinstance(raw_records, list) or not all(isinstance(r, dict) for r in raw_records):
        err = {"code": "FAIL_SCHEMA_INVALID", "field": "step_records", "message": "step_records must be a list of objects"}
        errors.append(err)
        _record(codes, err["code"])
        records: list[dict[str, Any]] = []
    else:
        records = raw_records

    if len(records) != len(plan.steps):
        err = {"code": "FAIL_STEP_STATE_MISMATCH", "expected_steps": len(plan.steps), "observed_steps": len(records)}
        errors.append(err)
        _record(codes, err["code"])
    else:
        sum_step_ext_calls = 0
        sum_step_ext_cost = 0.0
        has_step_cost = False
        sum_step_interventions = 0
        sum_step_failures = 0

        for spec, rec in zip(plan.steps, records):
            expected_state = apply_b12_action(expected_state, spec.action, spec.params)
            step_errs: list[str] = []

            if not _is_strict_int(rec.get("step_index")) or int(rec["step_index"]) != spec.step_index:
                step_errs.append(f"step_index expected={spec.step_index} got={rec.get('step_index')!r}")
                err = {"code": "FAIL_STEP_ORDER_MISMATCH", "expected_step_index": spec.step_index, "observed_step_index": rec.get("step_index")}
                errors.append(err)
                _record(codes, err["code"])

            if rec.get("action") != spec.action:
                step_errs.append(f"action expected={spec.action!r} got={rec.get('action')!r}")
                err = {"code": "FAIL_STEP_ACTION_MISMATCH", "step_index": spec.step_index, "expected": spec.action, "observed": rec.get("action")}
                errors.append(err)
                _record(codes, err["code"])

            if rec.get("params") != spec.params:
                step_errs.append("params mismatch vs plan")
                err = {"code": "FAIL_STEP_PARAMS_MISMATCH", "step_index": spec.step_index, "expected": spec.params, "observed": rec.get("params")}
                errors.append(err)
                _record(codes, err["code"])

            if not _is_finite_nonneg(rec.get("step_ns")):
                step_errs.append("invalid step_ns")
                err = {"code": "FAIL_SCHEMA_INVALID", "step_index": spec.step_index, "field": "step_ns", "observed": rec.get("step_ns")}
                errors.append(err)
                _record(codes, err["code"])

            rec_status = rec.get("status")
            if rec_status not in ("PASS", "FAIL"):
                step_errs.append(f"invalid status {rec_status!r}")
                err = {"code": "FAIL_SCHEMA_INVALID", "step_index": spec.step_index, "field": "status", "observed": rec_status}
                errors.append(err)
                _record(codes, err["code"])
                sum_step_failures += 1
            elif rec_status != "PASS":
                sum_step_failures += 1

            rec_hi = rec.get("human_intervention")
            if not isinstance(rec_hi, bool):
                step_errs.append("missing/invalid human_intervention")
                err = {"code": "FAIL_SCHEMA_INVALID", "step_index": spec.step_index, "field": "human_intervention", "observed": rec_hi}
                errors.append(err)
                _record(codes, err["code"])
            elif rec_hi:
                sum_step_interventions += 1

            rec_ext = rec.get("external_api_calls")
            if not _is_strict_int(rec_ext) or int(rec_ext) < 0:
                step_errs.append("missing/invalid external_api_calls")
                err = {"code": "FAIL_SCHEMA_INVALID", "step_index": spec.step_index, "field": "external_api_calls", "observed": rec_ext}
                errors.append(err)
                _record(codes, err["code"])
            else:
                sum_step_ext_calls += int(rec_ext)
                if plan.expect.forbid_external_api and int(rec_ext) > 0:
                    err = {"code": "FAIL_EXTERNAL_API_FORBIDDEN", "step_index": spec.step_index, "step_external_api_calls": int(rec_ext)}
                    errors.append(err)
                    _record(codes, err["code"])

            if "external_api_cost_usd" in rec:
                has_step_cost = True
                if not _is_finite_nonneg(rec["external_api_cost_usd"]):
                    step_errs.append("invalid step external_api_cost_usd")
                    err = {"code": "FAIL_SCHEMA_INVALID", "step_index": spec.step_index, "field": "external_api_cost_usd", "observed": rec["external_api_cost_usd"]}
                    errors.append(err)
                    _record(codes, err["code"])
                else:
                    sc = float(rec["external_api_cost_usd"])
                    sum_step_ext_cost += sc
                    if plan.expect.forbid_external_api and sc > 0.0:
                        err = {"code": "FAIL_EXTERNAL_API_FORBIDDEN", "step_index": spec.step_index, "step_external_api_cost_usd": sc}
                        errors.append(err)
                        _record(codes, err["code"])

            st = rec.get("state_after")
            mm = _check_step_assertions(st, spec.expected_assertions)
            if st != expected_state:
                mm.append("state_after diverges from independent replay state")
            ok_st = (len(mm) == 0 and len(step_errs) == 0 and rec_status == "PASS")
            step_checks.append({"step_index": spec.step_index, "passed": ok_st, "mismatches": mm + step_errs})
            if ok_st:
                steps_ok += 1
            elif mm:
                err = {"code": "FAIL_STEP_STATE_MISMATCH", "step_index": spec.step_index, "mismatches": mm}
                errors.append(err)
                _record(codes, err["code"])

        # Aggregate consistency checks between per-step sums and top-level summary
        if ext_calls is not None and sum_step_ext_calls != ext_calls:
            err = {
                "code": "FAIL_RECORD_INCONSISTENCY",
                "field": "external_api_calls",
                "top_level": ext_calls,
                "sum_of_steps": sum_step_ext_calls,
            }
            errors.append(err)
            _record(codes, err["code"])

        if has_step_cost and ext_cost is not None and abs(sum_step_ext_cost - ext_cost) > 1e-9:
            err = {
                "code": "FAIL_RECORD_INCONSISTENCY",
                "field": "external_api_cost_usd",
                "top_level": ext_cost,
                "sum_of_steps": sum_step_ext_cost,
            }
            errors.append(err)
            _record(codes, err["code"])

        if interventions is not None and sum_step_interventions != interventions:
            err = {
                "code": "FAIL_RECORD_INCONSISTENCY",
                "field": "human_interventions",
                "top_level": interventions,
                "sum_of_steps": sum_step_interventions,
            }
            errors.append(err)
            _record(codes, err["code"])

        if failed_steps is not None and sum_step_failures != failed_steps:
            err = {
                "code": "FAIL_RECORD_INCONSISTENCY",
                "field": "failed_steps",
                "top_level": failed_steps,
                "sum_of_steps": sum_step_failures,
            }
            errors.append(err)
            _record(codes, err["code"])

    # 4) final_state must exist and match both last step and independent replay
    raw_final_state = data.get("final_state")
    if not isinstance(raw_final_state, dict):
        err = {"code": "FAIL_SCHEMA_INVALID", "field": "final_state", "message": "final_state must be an object"}
        errors.append(err)
        _record(codes, err["code"])
        final_state_for_vid: dict[str, Any] = expected_state
    else:
        final_state_for_vid = raw_final_state
        if len(records) == len(plan.steps):
            if raw_final_state != records[-1].get("state_after") or raw_final_state != expected_state:
                err = {
                    "code": "FAIL_STEP_STATE_MISMATCH",
                    "field": "final_state",
                    "message": "final_state does not match last step state_after and independent replay state",
                }
                errors.append(err)
                _record(codes, err["code"])

    vid_ok, obs_frames, audio_ok, vid_checks, vid_errs = _verify_final_video_and_audio(
        plan, final_state_for_vid, Path(final_video_path), timeout_s=timeout_s
    )
    for ve in vid_errs:
        errors.append(ve)
        _record(codes, ve["code"])

    return B12ValidationReport(
        passed=(len(codes) == 0),
        error_codes=codes,
        total_errors=len(errors),
        execution_mode=exec_mode_str,
        steps_verified=steps_ok,
        failed_steps=failed_steps,
        human_interventions=interventions,
        external_api_calls=ext_calls,
        external_api_cost_usd=ext_cost,
        final_video_passed=vid_ok,
        final_video_frames=obs_frames,
        final_audio_present=audio_ok,
        first_error=errors[0] if errors else None,
        step_checks=step_checks,
        final_video_checks=vid_checks,
        error_samples=errors[:16],
    )

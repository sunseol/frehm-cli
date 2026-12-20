"""Independent B09 validator: 4K -> 1080x1920 9:16 vertical shorts rotation, crop, aspect ratio, and ROI patches."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from veb.contracts.b09 import B09ScenarioPlan
from veb.fixtures.b09 import B09_BORDER_DANGER_RGB, B09_CANVAS_BG_RGB, B09_ROI_SPECS
from veb.oracle.b05 import rgb_to_bt709_tv_yuv
from veb.validators.b01 import _mean_yuv_in_box, _require_tool
from veb.validators.b02 import _read_exact

try:
    import numpy as _np  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    _np = None


@dataclass
class B09ValidationReport:
    passed: bool
    error_codes: list[str]
    total_errors: int
    observed_width: int
    observed_height: int
    observed_frame_count: int
    observed_sar: str | None = None
    observed_dar: str | None = None
    roi_deltas: dict[str, float] = field(default_factory=dict)
    border_bleed_ratio: float = 0.0
    first_error: dict[str, Any] | None = None
    error_samples: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "error_codes": list(self.error_codes),
            "total_errors": self.total_errors,
            "observed_width": self.observed_width,
            "observed_height": self.observed_height,
            "observed_frame_count": self.observed_frame_count,
            "observed_sar": self.observed_sar,
            "observed_dar": self.observed_dar,
            "roi_deltas": self.roi_deltas,
            "border_bleed_ratio": self.border_bleed_ratio,
            "first_error": self.first_error,
            "error_samples": self.error_samples,
        }


def _record(codes: list[str], code: str) -> None:
    if code not in codes:
        codes.append(code)


def _yuv_delta(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return max(abs(a[0] - b[0]), abs(a[1] - b[1]), abs(a[2] - b[2]))


def validate_b09_output(
    plan: B09ScenarioPlan,
    media_path: Path,
    *,
    timeout_s: float = 120.0,
) -> B09ValidationReport:
    ffmpeg_path = _require_tool("ffmpeg")
    ffprobe_path = _require_tool("ffprobe")
    target = Path(media_path)

    if not target.is_file():
        err = {"code": "FAIL_MEDIA_MISSING", "message": f"Output not found: {target}"}
        return B09ValidationReport(
            passed=False, error_codes=["FAIL_MEDIA_MISSING"], total_errors=1,
            observed_width=0, observed_height=0, observed_frame_count=0,
            first_error=err, error_samples=[err],
        )

    probe = subprocess.run(
        [ffprobe_path, "-v", "error", "-show_streams", "-of", "json", str(target)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout_s,
    )
    if probe.returncode != 0:
        err = {"code": "FAIL_DECODE_ERROR", "message": probe.stderr[-300:]}
        return B09ValidationReport(
            passed=False, error_codes=["FAIL_DECODE_ERROR"], total_errors=1,
            observed_width=0, observed_height=0, observed_frame_count=0,
            first_error=err, error_samples=[err],
        )

    streams = json.loads(probe.stdout).get("streams", [])
    vstreams = [s for s in streams if s.get("codec_type") == "video"]
    if len(vstreams) != 1:
        err = {"code": "FAIL_VIDEO_STREAM_COUNT", "expected": 1, "observed": len(vstreams)}
        return B09ValidationReport(
            passed=False, error_codes=["FAIL_VIDEO_STREAM_COUNT"], total_errors=1,
            observed_width=0, observed_height=0, observed_frame_count=0,
            first_error=err, error_samples=[err],
        )

    vs = vstreams[0]
    obs_w = int(vs.get("width", 0))
    obs_h = int(vs.get("height", 0))
    obs_sar = str(vs.get("sample_aspect_ratio", "1:1"))
    obs_dar = str(vs.get("display_aspect_ratio", ""))

    errors: list[dict[str, Any]] = []
    codes: list[str] = []

    if obs_w != plan.output.width or obs_h != plan.output.height:
        err = {
            "code": "FAIL_RESOLUTION_MISMATCH",
            "expected": [plan.output.width, plan.output.height],
            "observed": [obs_w, obs_h],
        }
        errors.append(err)
        _record(codes, err["code"])
        return B09ValidationReport(
            passed=False, error_codes=codes, total_errors=len(errors),
            observed_width=obs_w, observed_height=obs_h, observed_frame_count=0,
            observed_sar=obs_sar, observed_dar=obs_dar, first_error=errors[0], error_samples=errors,
        )

    if obs_sar not in ("1:1", "N/A"):
        err = {"code": "FAIL_ASPECT_OR_ROI_MISMATCH", "expected_sar": "1:1", "observed_sar": obs_sar}
        errors.append(err)
        _record(codes, err["code"])
    if obs_dar and obs_dar not in (plan.expect.target_dar, "9:16", "N/A"):
        err = {"code": "FAIL_ASPECT_OR_ROI_MISMATCH", "expected_dar": plan.expect.target_dar, "observed_dar": obs_dar}
        errors.append(err)
        _record(codes, err["code"])

    # Stream-decode all frames and inspect ROI patches & border-bleed strips
    w, h = obs_w, obs_h
    y_sz = w * h
    uv_sz = (w // 2) * (h // 2)
    frame_sz = y_sz + 2 * uv_sz
    danger_yuv = rgb_to_bt709_tv_yuv(*B09_BORDER_DANGER_RGB)
    bg_yuv = rgb_to_bt709_tv_yuv(*B09_CANVAS_BG_RGB)

    roi_expected_yuv = {rid: rgb_to_bt709_tv_yuv(*rgb) for rid, _, _, _, _, rgb in B09_ROI_SPECS}
    max_roi_deltas: dict[str, float] = {rid: 0.0 for rid, _, _, _, _, _ in B09_ROI_SPECS}
    mid_frame_roi_obs: dict[str, tuple[float, float, float]] = {}
    max_bleed_ratio = 0.0

    dec = subprocess.Popen(
        [
            ffmpeg_path, "-nostdin", "-v", "error", "-xerror",
            "-i", str(target), "-map", "0:v:0",
            "-fps_mode", "passthrough", "-pix_fmt", "yuv420p", "-f", "rawvideo", "-",
        ],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    assert dec.stdout is not None
    frames_read = 0
    mid_idx = plan.input.frames // 2
    sample_indices = {0, mid_idx, plan.input.frames - 1}
    try:
        while True:
            fb = _read_exact(dec.stdout, frame_sz)
            if not fb:
                break
            if len(fb) < frame_sz:
                errors.append({"code": "FAIL_TRUNCATED_FRAME", "frame_index": frames_read})
                _record(codes, "FAIL_TRUNCATED_FRAME")
                break
            if frames_read in sample_indices:
                # 1) Measure 5 ROI patches (interior boxes with 16px inset)
                for rid, rx, ry, rw, rh, _ in B09_ROI_SPECS:
                    box = {"x": (rx + 16) & ~1, "y": (ry + 16) & ~1, "w": (rw - 32) & ~1, "h": (rh - 32) & ~1}
                    obs_yuv = _mean_yuv_in_box(fb, w, h, box)
                    d = _yuv_delta(obs_yuv, roi_expected_yuv[rid])
                    if d > max_roi_deltas[rid]:
                        max_roi_deltas[rid] = d
                    if frames_read == mid_idx:
                        mid_frame_roi_obs[rid] = obs_yuv

                # 2) Check 12px border strips around all 4 edges for magenta danger-zone bleed
                if _np is not None:
                    oy = _np.frombuffer(fb, dtype=_np.uint8, count=y_sz).reshape((h, w)).astype(_np.float32)
                    ou = _np.frombuffer(fb, dtype=_np.uint8, count=uv_sz, offset=y_sz).reshape((h // 2, w // 2)).astype(_np.float32)
                    ov = _np.frombuffer(fb, dtype=_np.uint8, count=uv_sz, offset=y_sz + uv_sz).reshape((h // 2, w // 2)).astype(_np.float32)
                    # Check chroma V & U on outer 16px band (8px in 4:2:0 chroma space): magenta has very high U (~185) and high V (~202)
                    bleed_mask = (_np.abs(ou - danger_yuv[1]) < 24.0) & (_np.abs(ov - danger_yuv[2]) < 24.0) & (_np.abs(oy[::2, ::2] - danger_yuv[0]) < 28.0)
                    edge_mask = _np.zeros_like(bleed_mask)
                    edge_mask[:16, :] = True
                    edge_mask[-16:, :] = True
                    edge_mask[:, :16] = True
                    edge_mask[:, -16:] = True
                    ratio = float((bleed_mask & edge_mask).sum()) / float(edge_mask.sum())
                    if ratio > max_bleed_ratio:
                        max_bleed_ratio = ratio
            frames_read += 1
    finally:
        dec.stdout.close()
        dec.wait(timeout=min(timeout_s, 60.0))

    if frames_read != plan.expect.count:
        err = {"code": "FAIL_FRAME_COUNT_MISMATCH", "expected": plan.expect.count, "observed": frames_read}
        errors.append(err)
        _record(codes, err["code"])

    # Classify geometric failures clearly:
    # A) Rotation mismatch: opposite ROIs swapped (e.g. TOP matches BOTTOM green AND BOTTOM matches TOP red, or LEFT/RIGHT swapped)
    if mid_frame_roi_obs:
        top_is_bottom = _yuv_delta(mid_frame_roi_obs["ROI_TOP"], roi_expected_yuv["ROI_BOTTOM"]) <= plan.expect.max_roi_yuv_delta * 1.5
        bot_is_top = _yuv_delta(mid_frame_roi_obs["ROI_BOTTOM"], roi_expected_yuv["ROI_TOP"]) <= plan.expect.max_roi_yuv_delta * 1.5
        left_is_right = _yuv_delta(mid_frame_roi_obs["ROI_LEFT"], roi_expected_yuv["ROI_RIGHT"]) <= plan.expect.max_roi_yuv_delta * 1.5
        right_is_left = _yuv_delta(mid_frame_roi_obs["ROI_RIGHT"], roi_expected_yuv["ROI_LEFT"]) <= plan.expect.max_roi_yuv_delta * 1.5
        if (top_is_bottom and bot_is_top) or (left_is_right and right_is_left):
            err = {
                "code": "FAIL_ROTATION_MISMATCH",
                "message": "Asymmetric ROI orientation markers are rotated/flipped relative to expected 90deg upright",
                "roi_deltas": {k: round(v, 3) for k, v in max_roi_deltas.items()},
            }
            errors.append(err)
            _record(codes, err["code"])

    # B) Crop alignment mismatch vs full uncropped aspect stretch:
    # Off-center crop bleeds magenta on 1-2 edges (asymmetric bleed < 0.85);
    # Uncropped full-frame stretch bleeds magenta on ALL 4 edges (bleed >= 0.85).
    failed_rois = [k for k, v in max_roi_deltas.items() if v > plan.expect.max_roi_yuv_delta]
    if "FAIL_ROTATION_MISMATCH" not in codes:
        if max_bleed_ratio > plan.expect.max_border_bleed_ratio:
            if max_bleed_ratio < 0.85:
                err = {
                    "code": "FAIL_CROP_ALIGNMENT_MISMATCH",
                    "border_bleed_ratio": round(max_bleed_ratio, 4),
                    "limit": plan.expect.max_border_bleed_ratio,
                    "failed_rois": failed_rois,
                }
            else:
                err = {
                    "code": "FAIL_ASPECT_OR_ROI_MISMATCH",
                    "border_bleed_ratio": round(max_bleed_ratio, 4),
                    "failed_rois": failed_rois,
                    "roi_deltas": {k: round(v, 3) for k, v in max_roi_deltas.items()},
                }
            errors.append(err)
            _record(codes, err["code"])
        elif failed_rois:
            # Distinguish horizontal/vertical crop shift from aspect stretch
            err = {
                "code": "FAIL_ASPECT_OR_ROI_MISMATCH",
                "failed_rois": failed_rois,
                "roi_deltas": {k: round(v, 3) for k, v in max_roi_deltas.items()},
            }
            errors.append(err)
            _record(codes, err["code"])

    return B09ValidationReport(
        passed=(len(codes) == 0),
        error_codes=codes,
        total_errors=len(errors),
        observed_width=obs_w,
        observed_height=obs_h,
        observed_frame_count=frames_read,
        observed_sar=obs_sar,
        observed_dar=obs_dar,
        roi_deltas={k: round(v, 3) for k, v in max_roi_deltas.items()},
        border_bleed_ratio=round(max_bleed_ratio, 4),
        first_error=errors[0] if errors else None,
        error_samples=errors[:16],
    )

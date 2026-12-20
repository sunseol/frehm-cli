"""T08 Read-only evidence replay and multi-dimensional reproducibility comparison."""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from veb.adapters import EngineAdapter
from veb.evidence import sha256_file, verify_evidence_bundle
from veb.runner.executor import RunConfig, RunResult, execute_run
from veb.scenarios import load_any_plan


@dataclass(frozen=True)
class ReplayReport:
    original_run_dir: str
    integrity_valid: bool
    integrity_issues: list[dict[str, Any]]
    build_changed: bool | None
    original_engine_build: str | None
    current_engine_build: str | None
    media_bytes_identical: bool | None
    frame_content_and_pts_identical: bool | None
    performance_comparison: dict[str, Any]
    replay_result: RunResult | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "original_run_dir": self.original_run_dir,
            "integrity_valid": self.integrity_valid,
            "integrity_issues": self.integrity_issues,
            "build_changed": self.build_changed,
            "original_engine_build": self.original_engine_build,
            "current_engine_build": self.current_engine_build,
            "media_bytes_identical": self.media_bytes_identical,
            "frame_content_and_pts_identical": self.frame_content_and_pts_identical,
            "performance_comparison": self.performance_comparison,
            "replay_run_id": self.replay_result.run_id if self.replay_result else None,
            "replay_run_dir": str(self.replay_result.run_dir) if self.replay_result else None,
            "replay_status": self.replay_result.status if self.replay_result else None,
        }


def _decode_gray_and_pts(media_path: Path) -> tuple[bytes, list[int]]:
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        raise RuntimeError("ffmpeg and ffprobe are required for replay frame comparison")
    dec = subprocess.run(
        [
            ffmpeg,
            "-nostdin",
            "-v",
            "error",
            "-i",
            str(media_path),
            "-map",
            "0:v:0",
            "-fps_mode",
            "passthrough",
            "-pix_fmt",
            "gray",
            "-f",
            "rawvideo",
            "-",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=60,
        check=True,
    )
    prb = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "frame=pts",
            "-of",
            "json",
            str(media_path),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=60,
        check=True,
    )
    pts = [int(f["pts"]) for f in json.loads(prb.stdout.decode("utf-8")).get("frames", [])]
    return dec.stdout, pts


def _extract_export_ns(run_dir: Path) -> int | None:
    metrics_path = run_dir / "metrics.json"
    if not metrics_path.is_file():
        return None
    data = json.loads(metrics_path.read_text(encoding="utf-8"))
    for rec in data.get("records", []):
        if rec.get("metric") == "export_ns":
            val = rec.get("value")
            return int(val) if val is not None else None
    return None


def replay_run(
    *,
    original_run_dir: Path,
    adapter: EngineAdapter,
    manifests_dir: Path,
    runs_dir: Path,
) -> ReplayReport:
    """Verify original evidence bundle read-only, re-execute as a new run_id, and compare."""
    orig_dir = Path(original_run_dir).resolve()
    integrity = verify_evidence_bundle(orig_dir)
    if not integrity.valid:
        return ReplayReport(
            original_run_dir=str(orig_dir),
            integrity_valid=False,
            integrity_issues=integrity.issues,
            build_changed=None,
            original_engine_build=None,
            current_engine_build=None,
            media_bytes_identical=None,
            frame_content_and_pts_identical=None,
            performance_comparison={},
            replay_result=None,
        )

    orig_plan_raw = json.loads((orig_dir / "plan.json").read_text(encoding="utf-8"))
    orig_verdict = json.loads((orig_dir / "verdict.json").read_text(encoding="utf-8"))
    plan = load_any_plan(orig_plan_raw)

    adapter_info = adapter.describe()
    orig_build = orig_verdict.get("engine_build")
    build_changed = orig_build != adapter_info.build

    cfg = RunConfig(
        instrumentation_mode=str(orig_verdict.get("instrumentation_mode", "bare")),
        cache_mode=str(orig_verdict.get("cache_mode", "cold")),
        seed=int(orig_verdict.get("seed", 0)),
        attempt_id=int(orig_verdict.get("attempt_id", 1)) + 1,
        parent_id=str(orig_verdict.get("run_id")),
        project_id=str(orig_verdict.get("project_id", "veb-synthetic-b02")),
    )

    rep_res = execute_run(
        plan=plan,
        adapter=adapter,
        manifests_dir=manifests_dir,
        runs_dir=runs_dir,
        config=cfg,
    )

    ext = "mkv" if plan.output.container == "matroska" else plan.output.container
    orig_media = orig_dir / "artifacts" / f"out.{ext}"
    rep_media = rep_res.output_path

    media_bytes_identical: bool | None = None
    frame_content_and_pts_identical: bool | None = None
    if orig_media.is_file() and rep_media is not None and rep_media.is_file():
        media_bytes_identical = sha256_file(orig_media) == sha256_file(rep_media)
        orig_raw, orig_pts = _decode_gray_and_pts(orig_media)
        rep_raw, rep_pts = _decode_gray_and_pts(rep_media)
        frame_content_and_pts_identical = (orig_raw == rep_raw) and (orig_pts == rep_pts)

    orig_export_ns = _extract_export_ns(orig_dir)
    rep_export_ns = rep_res.export_ns
    perf: dict[str, Any] = {
        "original_export_ns": orig_export_ns,
        "replay_export_ns": rep_export_ns,
        "delta_ns": (
            (rep_export_ns - orig_export_ns)
            if (orig_export_ns is not None and rep_export_ns is not None)
            else None
        ),
        "ratio": (
            round(rep_export_ns / orig_export_ns, 4)
            if (orig_export_ns and rep_export_ns is not None)
            else None
        ),
    }

    return ReplayReport(
        original_run_dir=str(orig_dir),
        integrity_valid=True,
        integrity_issues=[],
        build_changed=build_changed,
        original_engine_build=orig_build,
        current_engine_build=adapter_info.build,
        media_bytes_identical=media_bytes_identical,
        frame_content_and_pts_identical=frame_content_and_pts_identical,
        performance_comparison=perf,
        replay_result=rep_res,
    )

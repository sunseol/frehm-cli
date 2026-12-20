"""B10 repeat/long-run stability scenario: separates same-input vs diverse-project suites with RSS/time caps."""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import statistics
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import psutil

from veb.adapters.base import CommandSpec, PreparedJob
from veb.adapters.ffmpeg import register_ffmpeg_builder
from veb.contracts.b10 import B10ScenarioPlan, load_b10_plan_file, validate_b10_plan
from veb.fixtures.frame_id import verify_fixture_manifest
from veb.metrics import MetricRecord
from veb.scenarios.registry import (
    ScenarioHandler,
    ScenarioValidationOutcome,
    VerifiedInputs,
    register_scenario,
)
from veb.validators.b10 import _ols_slope, validate_b10_report


def _decoded_pixels_sha256(ffmpeg_path: str, media_path: Path, timeout_s: int = 60) -> tuple[str, int]:
    proc = subprocess.run(
        [
            ffmpeg_path, "-nostdin", "-v", "error", "-xerror",
            "-i", str(media_path), "-map", "0:v:0",
            "-fps_mode", "passthrough", "-pix_fmt", "yuv420p", "-f", "rawvideo", "-",
        ],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout_s,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"decode failed: {proc.stderr.decode('utf-8', errors='replace')[-200:]}")
    return hashlib.sha256(proc.stdout).hexdigest(), len(proc.stdout)


def _run_ffmpeg_with_rss(cmd: list[str], timeout_s: int) -> tuple[int, int, float, str]:
    """Run subprocess while sampling peak RSS (MB) via psutil. Returns (rc, elapsed_ns, peak_rss_mb, stderr_tail)."""
    t0 = time.perf_counter_ns()
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    peak_rss_bytes = 0
    try:
        ps = psutil.Process(proc.pid)
    except psutil.Error:
        ps = None

    while proc.poll() is None:
        if ps is not None:
            try:
                rss = ps.memory_info().rss
                for ch in ps.children(recursive=True):
                    try:
                        rss += ch.memory_info().rss
                    except psutil.Error:
                        pass
                if rss > peak_rss_bytes:
                    peak_rss_bytes = rss
            except psutil.Error:
                pass
        if (time.perf_counter_ns() - t0) / 1e9 > timeout_s:
            proc.kill()
            break
        time.sleep(0.01)

    _, err_b = proc.communicate(timeout=15)
    elapsed_ns = time.perf_counter_ns() - t0
    if peak_rss_bytes == 0:
        peak_rss_bytes = psutil.Process().memory_info().rss
    return proc.returncode, elapsed_ns, peak_rss_bytes / (1024.0 * 1024.0), err_b.decode("utf-8", errors="replace")[-300:]


def build_b10_fixture(plan: B10ScenarioPlan, *, output_dir: Path, manifests_dir: Path) -> dict[str, Any]:
    ff = shutil.which("ffmpeg")
    if not ff:
        raise RuntimeError("ffmpeg not found on PATH")
    out_dir = Path(output_dir)
    mf_dir = Path(manifests_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    mf_dir.mkdir(parents=True, exist_ok=True)

    op = plan.stability_op
    media_path = (out_dir / f"{plan.fixture_id}.mkv").resolve()
    dur_s = op.frames_per_job / 30.0
    cmd = [
        ff, "-y", "-nostdin", "-v", "error", "-xerror",
        "-f", "lavfi", "-i", f"testsrc2=size={op.width}x{op.height}:rate=30:duration={dur_s:.6f}",
        "-frames:v", str(op.frames_per_job),
        "-vf", "scale=in_color_matrix=bt709:out_color_matrix=bt709:out_range=tv,format=yuv420p,setsar=1:1",
        "-c:v", "ffv1", "-level", "3", "-g", "1",
        "-pix_fmt", "yuv420p",
        "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709", "-color_range", "tv",
        str(media_path),
    ]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=plan.timeout_s)
    if proc.returncode != 0:
        raise RuntimeError(f"B10 fixture build failed: {proc.stderr.decode('utf-8', errors='replace')[-300:]}")

    sha = hashlib.sha256(media_path.read_bytes()).hexdigest()
    manifest = {
        "schema_version": "1.0",
        "fixture_id": plan.fixture_id,
        "project_id": plan.project_id,
        "media_path": str(media_path),
        "sha256": sha,
        "verified_frames": op.frames_per_job,
        "verified_pts_max_delta_ticks": 0,
    }
    (mf_dir / f"{plan.fixture_id}.manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return manifest


def execute_b10_stability(
    plan: B10ScenarioPlan,
    work_dir: Path,
    *,
    source_video: Path | None = None,
    ffmpeg_path: str | None = None,
) -> Path:
    ff = ffmpeg_path or shutil.which("ffmpeg")
    if not ff:
        raise RuntimeError("ffmpeg not found on PATH")
    wd = Path(work_dir)
    wd.mkdir(parents=True, exist_ok=True)
    op = plan.stability_op

    if source_video is None or not Path(source_video).is_file():
        mf = build_b10_fixture(plan, output_dir=wd / "fixtures", manifests_dir=wd / "manifests")
        src_path = Path(mf["media_path"])
    else:
        src_path = Path(source_video)

    t_suite0 = time.perf_counter_ns()
    iterations: list[dict[str, Any]] = []
    budget_exceeded = False
    last_good_mp4: Path | None = None

    # Suite A: identical input repeats (deterministic stability & leak detection)
    for idx in range(op.same_input_repeats):
        elapsed_total = (time.perf_counter_ns() - t_suite0) / 1e9
        if elapsed_total > op.max_total_duration_s:
            budget_exceeded = True
            break
        out_mp4 = wd / f"same_{idx:03d}.mp4"
        cmd = [
            ff, "-y", "-nostdin", "-v", "error", "-xerror",
            "-i", str(src_path),
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-threads:v", "2",
            "-r", "30", "-fps_mode", "cfr", "-pix_fmt", "yuv420p",
            "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709", "-color_range", "tv",
            "-movflags", "+faststart", str(out_mp4),
        ]
        rc, enc_ns, peak_rss_mb, err_tail = _run_ffmpeg_with_rss(cmd, timeout_s=min(plan.timeout_s, 60))
        ok = rc == 0 and out_mp4.is_file() and out_mp4.stat().st_size > 0
        dec_sha = None
        if ok:
            dec_sha, _ = _decoded_pixels_sha256(ff, out_mp4)
            last_good_mp4 = out_mp4
        iterations.append(
            {
                "suite": "same_input",
                "iteration": idx,
                "seed": plan.seed,
                "status": "PASS" if ok else "FAIL",
                "export_ns": enc_ns,
                "export_ms": round(enc_ns / 1e6, 3),
                "rss_mb": round(peak_rss_mb, 3),
                "decoded_pixels_sha256": dec_sha,
                "error": None if ok else err_tail,
            }
        )

    # Suite B: diverse project repeats (varying sources, filters, color hue, crf, crop)
    diverse_sources = ["testsrc2", "smptebars", "yuvtestsrc", "rgbtestsrc"]
    for idx in range(op.diverse_project_repeats):
        elapsed_total = (time.perf_counter_ns() - t_suite0) / 1e9
        if elapsed_total > op.max_total_duration_s:
            budget_exceeded = True
            break
        out_mp4 = wd / f"diverse_{idx:03d}.mp4"
        src_gen = diverse_sources[idx % len(diverse_sources)]
        crf = 20 + (idx % 6)
        hue_deg = (idx * 37) % 360
        dur_s = op.frames_per_job / 30.0
        cmd = [
            ff, "-y", "-nostdin", "-v", "error", "-xerror",
            "-f", "lavfi", "-i", f"{src_gen}=size={op.width}x{op.height}:rate=30:duration={dur_s:.6f}",
            "-frames:v", str(op.frames_per_job),
            "-vf", f"hue=h={hue_deg},scale=in_color_matrix=bt709:out_color_matrix=bt709:out_range=tv,format=yuv420p,setsar=1:1",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf), "-threads:v", "2",
            "-r", "30", "-fps_mode", "cfr", "-pix_fmt", "yuv420p",
            "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709", "-color_range", "tv",
            "-movflags", "+faststart", str(out_mp4),
        ]
        rc, enc_ns, peak_rss_mb, err_tail = _run_ffmpeg_with_rss(cmd, timeout_s=min(plan.timeout_s, 60))
        ok = rc == 0 and out_mp4.is_file() and out_mp4.stat().st_size > 0
        dec_sha = None
        if ok:
            dec_sha, _ = _decoded_pixels_sha256(ff, out_mp4)
            last_good_mp4 = out_mp4
        iterations.append(
            {
                "suite": "diverse_project",
                "iteration": idx,
                "seed": plan.seed + 1000 + idx,
                "generator": src_gen,
                "crf": crf,
                "hue_deg": hue_deg,
                "status": "PASS" if ok else "FAIL",
                "export_ns": enc_ns,
                "export_ms": round(enc_ns / 1e6, 3),
                "rss_mb": round(peak_rss_mb, 3),
                "decoded_pixels_sha256": dec_sha,
                "error": None if ok else err_tail,
            }
        )

    total_dur_s = (time.perf_counter_ns() - t_suite0) / 1e9
    if total_dur_s > op.max_total_duration_s:
        budget_exceeded = True

    def _suite_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
        ms = sorted(float(r["export_ms"]) for r in rows)
        rss = [float(r["rss_mb"]) for r in rows]
        p50 = statistics.median(ms) if ms else 0.0
        p95 = ms[min(len(ms) - 1, int(round(0.95 * (len(ms) - 1))))] if ms else 0.0
        return {
            "count": len(rows),
            "failures": sum(1 for r in rows if r["status"] != "PASS"),
            "p50_ms": round(p50, 3),
            "p95_ms": round(p95, 3),
            "rss_min_mb": round(min(rss), 3) if rss else 0.0,
            "rss_max_mb": round(max(rss), 3) if rss else 0.0,
            "rss_slope_mb_per_iter": round(_ols_slope(rss), 4),
        }

    same_rows = [r for r in iterations if r["suite"] == "same_input"]
    div_rows = [r for r in iterations if r["suite"] == "diverse_project"]

    # Write raw JSONL iteration log + summary JSON
    jsonl_path = wd / "b10_iterations.jsonl"
    jsonl_path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in iterations) + "\n", encoding="utf-8")

    summary = {
        "plan_id": plan.id,
        "plan_sha256": plan.sha256,
        "total_duration_s": round(total_dur_s, 4),
        "max_total_duration_s": op.max_total_duration_s,
        "max_per_iter_rss_mb": op.max_per_iter_rss_mb,
        "budget_exceeded": budget_exceeded,
        "same_input_stats": _suite_stats(same_rows),
        "diverse_project_stats": _suite_stats(div_rows),
        "overall_rss_slope_mb_per_iter": round(_ols_slope([float(r["rss_mb"]) for r in iterations]), 4),
        "last_output_mp4": str(last_good_mp4) if last_good_mp4 else None,
        "iterations": iterations,
    }
    summary_path = wd / "b10_summary.json"
    summary_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    return summary_path


def _ffmpeg_builder_b10(ffmpeg_path: str, job: PreparedJob) -> CommandSpec:
    plan: B10ScenarioPlan = job.plan
    plan_snap = job.workdir / "b10_plan_snapshot.json"
    plan_snap.write_text(json.dumps(plan.raw, indent=2, ensure_ascii=False), encoding="utf-8")
    exec_dir = job.output_path.parent / "b10_exec"
    argv = (
        sys.executable, "-m", "veb.scenarios.b10",
        "--plan", str(plan_snap),
        "--source", str(job.input_path),
        "--work-dir", str(exec_dir),
        "--output", str(job.output_path),
        "--ffmpeg", ffmpeg_path,
    )
    return CommandSpec(
        argv=argv,
        expected_output_path=job.output_path,
        cwd=job.workdir,
        extra_env={"PYTHONPATH": str(Path(__file__).resolve().parents[2])},
    )


def _b10_verify_inputs(plan: B10ScenarioPlan, *, manifests_dir: Path) -> VerifiedInputs:
    manifest_path = Path(manifests_dir) / f"{plan.fixture_id}.manifest.json"
    manifest = verify_fixture_manifest(manifest_path)
    src = Path(manifest["media_path"])
    sha = str(manifest["sha256"])
    return VerifiedInputs(
        input_paths=(src,),
        input_sha256=sha,
        project_id=str(manifest.get("project_id", plan.project_id)),
        manifest=manifest,
        per_input_hashes=({"fixture_id": plan.fixture_id, "sha256": sha, "path": str(src)},),
    )


def _b10_validate_source(plan: B10ScenarioPlan, manifest: dict[str, Any]) -> Any:
    frames = int(manifest.get("verified_frames", plan.stability_op.frames_per_job))
    return SimpleNamespace(passed=True, observed_frame_count=frames, to_dict=lambda: {"passed": True, "frames": frames})


def _b10_validate_output(
    plan: B10ScenarioPlan,
    output_path: Path,
    *,
    source_manifest: dict[str, Any] | None = None,
    work_dir: Path | None = None,
) -> ScenarioValidationOutcome:
    del source_manifest, work_dir
    summary_path = output_path.parent / "b10_exec" / "b10_summary.json"
    rep = validate_b10_report(plan, summary_path)
    extra = [
        MetricRecord("b10_failure_rate", rep.failure_rate, "ratio", "validator"),
        MetricRecord("b10_max_rss_mb", rep.max_rss_mb, "MB", "validator"),
        MetricRecord("b10_rss_slope_mb_per_iter", rep.rss_slope_mb_per_iter, "MB/iter", "validator"),
        MetricRecord("b10_total_duration_s", rep.total_duration_s, "s", "validator"),
    ]
    return ScenarioValidationOutcome(
        passed=rep.passed,
        error_codes=tuple(rep.error_codes),
        total_errors=rep.total_errors,
        report_dict=rep.to_dict(),
        raw_report=rep,
        extra_metrics=tuple(extra),
    )


def _b10_evaluate_mutations(
    plan: B10ScenarioPlan,
    *,
    golden_output_path: Path,
    work_dir: Path,
    source_manifest: dict[str, Any] | None = None,
) -> Any:
    from veb.mutations.b10 import run_b10_mutation_suite

    del source_manifest
    summary_path = golden_output_path.parent / "b10_exec" / "b10_summary.json"
    if not summary_path.is_file():
        summary_path = execute_b10_stability(plan, work_dir=work_dir / "exec_mut")
    return run_b10_mutation_suite(plan, clean_summary_path=summary_path, work_dir=work_dir / "mutations")


def _b10_plan_summary(plan: B10ScenarioPlan, plan_path: Path) -> dict[str, Any]:
    return {
        "status": "VALID",
        "plan_path": str(plan_path.resolve()),
        "id": plan.id,
        "scenario_kind": "b10",
        "layer": plan.layer,
        "sha256": plan.sha256,
        "fixture_id": plan.fixture_id,
        "same_input_repeats": plan.stability_op.same_input_repeats,
        "diverse_project_repeats": plan.stability_op.diverse_project_repeats,
        "max_total_duration_s": plan.stability_op.max_total_duration_s,
        "max_per_iter_rss_mb": plan.stability_op.max_per_iter_rss_mb,
    }


def register_b10_scenario() -> None:
    register_ffmpeg_builder("b10", _ffmpeg_builder_b10)
    register_scenario(
        ScenarioHandler(
            kind="b10",
            parse_plan=validate_b10_plan,
            plan_to_dict=lambda p: p.raw,
            build_fixtures=build_b10_fixture,
            verify_inputs=_b10_verify_inputs,
            validate_source=_b10_validate_source,
            validate_output=_b10_validate_output,
            evaluate_mutations=_b10_evaluate_mutations,
            plan_summary=_b10_plan_summary,
        )
    )


def _cli_main() -> int:
    ap = argparse.ArgumentParser(description="Execute B10 repeat/long-run stability suite")
    ap.add_argument("--plan", required=True)
    ap.add_argument("--source", required=True)
    ap.add_argument("--work-dir", required=True)
    ap.add_argument("--output", required=True)
    ap.add_argument("--ffmpeg", default=None)
    args = ap.parse_args()
    plan = load_b10_plan_file(Path(args.plan))
    summary_path = execute_b10_stability(plan, Path(args.work_dir), source_video=Path(args.source), ffmpeg_path=args.ffmpeg)
    data = json.loads(summary_path.read_text(encoding="utf-8"))
    if data.get("last_output_mp4") and Path(data["last_output_mp4"]).is_file():
        shutil.copy2(Path(data["last_output_mp4"]), Path(args.output))
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli_main())

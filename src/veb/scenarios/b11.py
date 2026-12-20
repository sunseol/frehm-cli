"""B11 isolated SIGKILL, temp cleanup, and baseline-equivalent recovery scenario."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import psutil

from veb.adapters.base import CommandSpec, PreparedJob
from veb.adapters.ffmpeg import register_ffmpeg_builder
from veb.contracts.b11 import B11ScenarioPlan, load_b11_plan_file, validate_b11_plan
from veb.fixtures.frame_id import verify_fixture_manifest
from veb.metrics import MetricRecord
from veb.scenarios.b10 import _decoded_pixels_sha256
from veb.scenarios.registry import (
    ScenarioHandler,
    ScenarioValidationOutcome,
    VerifiedInputs,
    register_scenario,
)
from veb.validators.b11 import validate_b11_report


def _count_frames(ffprobe_path: str, media_path: Path) -> int:
    proc = subprocess.run(
        [
            ffprobe_path, "-v", "error", "-select_streams", "v:0",
            "-count_frames", "-show_entries", "stream=nb_read_frames", "-of", "default=noprint_wrappers=1:nokey=1",
            str(media_path),
        ],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60,
    )
    if proc.returncode != 0:
        return 0
    txt = proc.stdout.strip()
    return int(txt) if txt.isdigit() else 0


def build_b11_fixture(plan: B11ScenarioPlan, *, output_dir: Path, manifests_dir: Path) -> dict[str, Any]:
    ff = shutil.which("ffmpeg")
    if not ff:
        raise RuntimeError("ffmpeg not found on PATH")
    out_dir = Path(output_dir)
    mf_dir = Path(manifests_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    mf_dir.mkdir(parents=True, exist_ok=True)

    op = plan.recovery_op
    media_path = (out_dir / f"{plan.fixture_id}.mkv").resolve()
    dur_s = op.frames / 30.0
    cmd = [
        ff, "-y", "-nostdin", "-v", "error", "-xerror",
        "-f", "lavfi", "-i", f"testsrc2=size={op.width}x{op.height}:rate=30:duration={dur_s:.6f}",
        "-frames:v", str(op.frames),
        "-vf", "scale=in_color_matrix=bt709:out_color_matrix=bt709:out_range=tv,format=yuv420p,setsar=1:1",
        "-c:v", "ffv1", "-level", "3", "-g", "1", "-slices", "4",
        "-pix_fmt", "yuv420p",
        "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709", "-color_range", "tv",
        str(media_path),
    ]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=plan.timeout_s)
    if proc.returncode != 0:
        raise RuntimeError(f"B11 fixture build failed: {proc.stderr.decode('utf-8', errors='replace')[-300:]}")

    sha = hashlib.sha256(media_path.read_bytes()).hexdigest()
    manifest = {
        "schema_version": "1.0",
        "fixture_id": plan.fixture_id,
        "project_id": plan.project_id,
        "media_path": str(media_path),
        "sha256": sha,
        "verified_frames": op.frames,
        "verified_pts_max_delta_ticks": 0,
    }
    (mf_dir / f"{plan.fixture_id}.manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return manifest


def _encode_cmd(ff: str, src: Path, dst: Path, preset: str) -> list[str]:
    return [
        ff, "-y", "-nostdin", "-v", "error", "-xerror",
        "-i", str(src),
        "-c:v", "libx264", "-preset", preset, "-crf", "23", "-threads:v", "1",
        "-r", "30", "-fps_mode", "cfr", "-pix_fmt", "yuv420p",
        "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709", "-color_range", "tv",
        "-f", "mp4", "-movflags", "+faststart",
        str(dst),
    ]


def execute_b11_kill_recovery(
    plan: B11ScenarioPlan,
    work_dir: Path,
    *,
    source_video: Path | None = None,
    ffmpeg_path: str | None = None,
) -> Path:
    ff = ffmpeg_path or shutil.which("ffmpeg")
    ffp = shutil.which("ffprobe")
    if not ff or not ffp:
        raise RuntimeError("ffmpeg/ffprobe not found on PATH")
    wd = Path(work_dir)
    wd.mkdir(parents=True, exist_ok=True)
    op = plan.recovery_op

    if source_video is None or not Path(source_video).is_file():
        mf = build_b11_fixture(plan, output_dir=wd / "fixtures", manifests_dir=wd / "manifests")
        src_path = Path(mf["media_path"])
    else:
        src_path = Path(source_video)

    # 1) Clean uninterrupted baseline
    base_dir = wd / "baseline"
    base_dir.mkdir(parents=True, exist_ok=True)
    base_out = base_dir / "out.mp4"
    t_b0 = time.perf_counter_ns()
    p_base = subprocess.run(_encode_cmd(ff, src_path, base_out, op.preset), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=plan.timeout_s)
    base_ns = time.perf_counter_ns() - t_b0
    if p_base.returncode != 0 or not base_out.is_file():
        raise RuntimeError(f"B11 baseline failed: {p_base.stderr.decode('utf-8', errors='replace')[-300:]}")
    base_pix_sha, _ = _decoded_pixels_sha256(ff, base_out)
    base_frames = _count_frames(ffp, base_out)

    # 2) Attempt 1: isolated process group writing to staging .part file -> real SIGKILL mid-flight
    att1 = wd / "attempt_001"
    att1_tmp = att1 / "tmp"
    att1_art = att1 / "artifacts"
    att1_tmp.mkdir(parents=True, exist_ok=True)
    att1_art.mkdir(parents=True, exist_ok=True)
    staging_part = att1_tmp / "out.mp4.part"
    canonical_att1 = att1_art / "out.mp4"

    sig = signal.SIGKILL if op.kill_signal == "SIGKILL" else signal.SIGTERM
    t_a1_0 = time.perf_counter_ns()
    proc1 = subprocess.Popen(
        _encode_cmd(ff, src_path, staging_part, op.preset),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    pgid = os.getpgid(proc1.pid)
    # Track all PIDs in process group before kill
    observed_pids = {proc1.pid}
    deadline_ns = t_a1_0 + int(op.kill_after_ms * 1_000_000)
    while proc1.poll() is None:
        try:
            ps = psutil.Process(proc1.pid)
            for ch in ps.children(recursive=True):
                observed_pids.add(ch.pid)
        except psutil.Error:
            pass
        now_ns = time.perf_counter_ns()
        if (staging_part.is_file() and staging_part.stat().st_size > 0 and now_ns >= t_a1_0 + 40_000_000) or now_ns >= deadline_ns:
            try:
                os.killpg(pgid, sig)
            except ProcessLookupError:
                pass
            break
        time.sleep(0.005)
    proc1.wait(timeout=15)
    att1_ns = time.perf_counter_ns() - t_a1_0

    # Brief settle and verify 0 orphan processes in group
    time.sleep(0.05)
    orphan_pids: list[int] = []
    for pid in observed_pids:
        if psutil.pid_exists(pid):
            try:
                st = psutil.Process(pid).status()
                if st != psutil.STATUS_ZOMBIE:
                    orphan_pids.append(pid)
            except psutil.Error:
                pass

    # Inspect attempt 1 canonical publish & residual staging temp files BEFORE cleanup
    attempt1_canonical_published = canonical_att1.is_file()
    residual_before = sorted(str(p.relative_to(wd)) for p in att1_tmp.rglob("*") if p.is_file())

    # Recovery cleanup of attempt 1 staging temp directory
    removed_temp: list[str] = []
    for f in list(att1_tmp.rglob("*")):
        if f.is_file():
            removed_temp.append(str(f.relative_to(wd)))
            f.unlink()
    remaining_after = sorted(str(p.relative_to(wd)) for p in att1_tmp.rglob("*") if p.is_file())

    # 3) Attempt 2: clean recovery in isolated attempt_002 with atomic rename publish
    att2 = wd / "attempt_002"
    att2_tmp = att2 / "tmp"
    att2_art = att2 / "artifacts"
    att2_tmp.mkdir(parents=True, exist_ok=True)
    att2_art.mkdir(parents=True, exist_ok=True)
    att2_part = att2_tmp / "out.mp4.part"
    att2_final = att2_art / "out.mp4"

    t_a2_0 = time.perf_counter_ns()
    p_rec = subprocess.run(_encode_cmd(ff, src_path, att2_part, op.preset), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=plan.timeout_s)
    att2_ns = time.perf_counter_ns() - t_a2_0
    att2_ok = p_rec.returncode == 0 and att2_part.is_file()
    if att2_ok:
        os.replace(att2_part, att2_final)
    rec_pix_sha, _ = _decoded_pixels_sha256(ff, att2_final) if att2_final.is_file() else ("", 0)
    rec_frames = _count_frames(ffp, att2_final) if att2_final.is_file() else 0

    # Also confirm attempt 2 left no residual temp files
    att2_remaining = sorted(str(p.relative_to(wd)) for p in att2_tmp.rglob("*") if p.is_file())
    all_remaining = remaining_after + att2_remaining

    summary = {
        "plan_id": plan.id,
        "plan_sha256": plan.sha256,
        "baseline_path": str(base_out),
        "baseline_export_ns": base_ns,
        "baseline_frames": base_frames,
        "baseline_decoded_pixels_sha256": base_pix_sha,
        "attempt1_id": 1,
        "attempt1_kill_signal": op.kill_signal,
        "attempt1_returncode": proc1.returncode,
        "attempt1_killed_by_signal": (proc1.returncode is not None and proc1.returncode < 0),
        "attempt1_elapsed_ns": att1_ns,
        "attempt1_canonical_path": str(canonical_att1),
        "attempt1_canonical_published": attempt1_canonical_published,
        "orphan_process_count": len(orphan_pids),
        "orphan_pids": orphan_pids,
        "residual_temp_before_cleanup": residual_before,
        "cleaned_temp_files": removed_temp,
        "residual_temp_after_cleanup": len(all_remaining),
        "remaining_temp_files": all_remaining,
        "attempt2_id": 2,
        "attempt2_parent_id": 1,
        "attempt2_succeeded": att2_ok,
        "attempt2_export_ns": att2_ns,
        "recovery_path": str(att2_final),
        "recovery_frames": rec_frames,
        "recovery_decoded_pixels_sha256": rec_pix_sha,
        "recovery_matches_baseline_pixels": (base_pix_sha == rec_pix_sha and base_frames == rec_frames),
    }
    summary_path = wd / "b11_summary.json"
    summary_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    return summary_path


def _ffmpeg_builder_b11(ffmpeg_path: str, job: PreparedJob) -> CommandSpec:
    plan: B11ScenarioPlan = job.plan
    plan_snap = job.workdir / "b11_plan_snapshot.json"
    plan_snap.write_text(json.dumps(plan.raw, indent=2, ensure_ascii=False), encoding="utf-8")
    exec_dir = job.output_path.parent / "b11_exec"
    argv = (
        sys.executable, "-m", "veb.scenarios.b11",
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


def _b11_verify_inputs(plan: B11ScenarioPlan, *, manifests_dir: Path) -> VerifiedInputs:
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


def _b11_validate_source(plan: B11ScenarioPlan, manifest: dict[str, Any]) -> Any:
    frames = int(manifest.get("verified_frames", plan.recovery_op.frames))
    return SimpleNamespace(passed=True, observed_frame_count=frames, to_dict=lambda: {"passed": True, "frames": frames})


def _b11_validate_output(
    plan: B11ScenarioPlan,
    output_path: Path,
    *,
    source_manifest: dict[str, Any] | None = None,
    work_dir: Path | None = None,
) -> ScenarioValidationOutcome:
    del source_manifest, work_dir
    summary_path = output_path.parent / "b11_exec" / "b11_summary.json"
    rep = validate_b11_report(plan, summary_path)
    extra = [
        MetricRecord("b11_orphan_process_count", rep.orphan_process_count, "count", "validator"),
        MetricRecord("b11_residual_temp_after_cleanup", rep.residual_temp_after_cleanup, "count", "validator"),
        MetricRecord("b11_recovery_matches_baseline", 1 if rep.recovery_matches_baseline else 0, "bool", "validator"),
    ]
    return ScenarioValidationOutcome(
        passed=rep.passed,
        error_codes=tuple(rep.error_codes),
        total_errors=rep.total_errors,
        report_dict=rep.to_dict(),
        raw_report=rep,
        extra_metrics=tuple(extra),
    )


def _b11_evaluate_mutations(
    plan: B11ScenarioPlan,
    *,
    golden_output_path: Path,
    work_dir: Path,
    source_manifest: dict[str, Any] | None = None,
) -> Any:
    from veb.mutations.b11 import run_b11_mutation_suite

    del source_manifest
    summary_path = golden_output_path.parent / "b11_exec" / "b11_summary.json"
    if not summary_path.is_file():
        summary_path = execute_b11_kill_recovery(plan, work_dir=work_dir / "exec_mut")
    return run_b11_mutation_suite(plan, clean_summary_path=summary_path, work_dir=work_dir / "mutations")


def _b11_plan_summary(plan: B11ScenarioPlan, plan_path: Path) -> dict[str, Any]:
    return {
        "status": "VALID",
        "plan_path": str(plan_path.resolve()),
        "id": plan.id,
        "scenario_kind": "b11",
        "layer": plan.layer,
        "sha256": plan.sha256,
        "fixture_id": plan.fixture_id,
        "kill_signal": plan.recovery_op.kill_signal,
        "frames": plan.recovery_op.frames,
    }


def register_b11_scenario() -> None:
    register_ffmpeg_builder("b11", _ffmpeg_builder_b11)
    register_scenario(
        ScenarioHandler(
            kind="b11",
            parse_plan=validate_b11_plan,
            plan_to_dict=lambda p: p.raw,
            build_fixtures=build_b11_fixture,
            verify_inputs=_b11_verify_inputs,
            validate_source=_b11_validate_source,
            validate_output=_b11_validate_output,
            evaluate_mutations=_b11_evaluate_mutations,
            plan_summary=_b11_plan_summary,
        )
    )


def _cli_main() -> int:
    ap = argparse.ArgumentParser(description="Execute B11 isolated SIGKILL & recovery")
    ap.add_argument("--plan", required=True)
    ap.add_argument("--source", required=True)
    ap.add_argument("--work-dir", required=True)
    ap.add_argument("--output", required=True)
    ap.add_argument("--ffmpeg", default=None)
    args = ap.parse_args()
    plan = load_b11_plan_file(Path(args.plan))
    summary_path = execute_b11_kill_recovery(plan, Path(args.work_dir), source_video=Path(args.source), ffmpeg_path=args.ffmpeg)
    data = json.loads(summary_path.read_text(encoding="utf-8"))
    if data.get("recovery_path") and Path(data["recovery_path"]).is_file():
        shutil.copy2(Path(data["recovery_path"]), Path(args.output))
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli_main())

"""B01-Q equal-quality CRF search, exact selection rules, and locked independent re-verification."""

from __future__ import annotations

import csv
import hashlib
import json
import os
import shutil
import subprocess
import time
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path
from typing import TYPE_CHECKING, Any, Sequence

from veb.adapters.base import AdapterInfo, EngineAdapter
from veb.contracts.b01 import B01ScenarioPlan
from veb.contracts.validator import canonical_plan_bytes
from veb.evidence import redact_secrets, seal_evidence_bundle, write_json_atomic, write_text_atomic
from veb.fixtures.frame_id import FixtureBuildError, verify_fixture_manifest
from veb.metrics import MetricRecord
from veb.validators.b01 import (
    compute_fps_and_rtf,
    detect_libvmaf_support,
    validate_b01_output,
)

if TYPE_CHECKING:
    from veb.runner.executor import RunConfig, RunResult


def _to_fraction(val: Any) -> Fraction:
    if isinstance(val, Fraction):
        return val
    if isinstance(val, str):
        return Fraction(val)
    if isinstance(val, (int, float)):
        return Fraction(str(val))
    raise ValueError(f"Cannot convert {val!r} to exact Fraction")


def select_equal_quality_candidate(
    rows: Sequence[dict[str, Any]],
    *,
    target: Fraction = Fraction(95, 100),
    tolerance: Fraction = Fraction(2, 1000),
) -> dict[str, Any]:
    """Select smallest video_stream_bytes among measured rows inside [target-tol, target+tol].

    Tie-break: lowest CRF first. Never uses interpolated values.
    Matches VEB_R1_B01_B03 §4.3 & reference_checks.py exactly.
    """
    legal: list[tuple[int, int, dict[str, Any]]] = []
    for row in rows:
        if row.get("interpolated"):
            continue
        score_raw = row.get("score")
        size_raw = row.get("video_stream_bytes")
        crf_raw = row.get("crf")
        if score_raw is None or size_raw is None or crf_raw is None:
            continue
        score_f = _to_fraction(score_raw)
        if abs(score_f - target) <= tolerance:
            legal.append((int(size_raw), int(crf_raw), dict(row)))

    if not legal:
        return {
            "status": "TARGET_UNREACHED",
            "selected_crf": None,
            "selected_row": None,
            "legal_candidates": [],
            "target": float(target),
            "tolerance": float(tolerance),
            "reason": f"No measured candidate fell within [{float(target - tolerance):.5f}, {float(target + tolerance):.5f}]",
        }

    legal.sort(key=lambda item: (item[0], item[1]))
    best_size, best_crf, best_row = legal[0]
    return {
        "status": "SELECTED",
        "selected_crf": best_crf,
        "selected_video_stream_bytes": best_size,
        "selected_row": best_row,
        "legal_candidates": [
            {
                "crf": c,
                "video_stream_bytes": s,
                "score": r.get("score"),
            }
            for s, c, r in legal
        ],
        "target": float(target),
        "tolerance": float(tolerance),
        "reason": f"Selected CRF={best_crf} (min video_stream_bytes={best_size}, tie-break lowest CRF)",
    }


def compute_integer_refinement_crfs(
    coarse_rows: Sequence[dict[str, Any]],
    *,
    target: float,
    tolerance: float,
    min_crf: int = 0,
    max_crf: int = 51,
) -> list[int]:
    """Identify integer CRFs for refinement without assuming monotonicity.

    Includes:
    1. Every integer strictly inside any interval between adjacent coarse points whose
       scores cross or touch the target band [target - tolerance, target + tolerance].
    2. Immediate integer neighbors (crf - 1, crf + 1) of the coarse point closest to target.
    """
    valid = [
        (int(r["crf"]), float(r["score"]))
        for r in coarse_rows
        if r.get("crf") is not None and r.get("score") is not None
    ]
    if not valid:
        return []

    valid.sort(key=lambda x: x[0])
    already = {c for c, _ in valid}
    lo_band = target - tolerance
    hi_band = target + tolerance
    candidates: set[int] = set()

    for i in range(len(valid) - 1):
        c1, s1 = valid[i]
        c2, s2 = valid[i + 1]
        smin, smax = min(s1, s2), max(s1, s2)
        if smax >= lo_band and smin <= hi_band:
            for c in range(c1 + 1, c2):
                candidates.add(c)

    closest_crf = min(valid, key=lambda x: (abs(x[1] - target), x[0]))[0]
    for delta in (-1, 1):
        nb = closest_crf + delta
        if min_crf <= nb <= max_crf:
            candidates.add(nb)

    return sorted(c for c in candidates if min_crf <= c <= max_crf and c not in already)


def _run_single_crf_subrun(
    *,
    plan: B01ScenarioPlan,
    adapter: EngineAdapter,
    readonly_input: Path,
    source_manifest: dict[str, Any],
    subrun_dir: Path,
    crf: int,
    phase: str,
) -> dict[str, Any]:
    """Execute one isolated CRF encode + structural & quality validation subrun."""
    subrun_dir.mkdir(parents=True, exist_ok=True)
    job = adapter.prepare(plan, workdir=subrun_dir, input_path=readonly_input)
    job.notes["crf_override"] = crf
    spec = adapter.build(job)

    t0 = time.perf_counter_ns()
    proc = subprocess.run(
        list(spec.argv),
        cwd=str(spec.cwd),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        timeout=max(30.0, plan.timeout_s),
    )
    export_ns = time.perf_counter_ns() - t0
    stderr_txt = redact_secrets(proc.stderr.decode("utf-8", errors="replace").strip())

    if proc.returncode != 0 or not spec.expected_output_path.is_file():
        return {
            "phase": phase,
            "crf": crf,
            "subrun_dir": str(subrun_dir),
            "passed": False,
            "exit_code": proc.returncode,
            "stderr": stderr_txt,
            "export_ns": export_ns,
            "score": None,
            "video_stream_bytes": None,
            "file_size_bytes": None,
            "error_codes": ["E_ENGINE_NONZERO_EXIT"],
        }

    val_start = time.perf_counter_ns()
    need_vmaf = (
        phase == "locked_reverify"
        or plan.expect.require_vmaf
        or (plan.encode_op.target_metric == "vmaf_mean")
    )
    rep = validate_b01_output(
        plan,
        spec.expected_output_path,
        reference_media=readonly_input,
        source_manifest=source_manifest,
        work_dir=subrun_dir / "quality_logs",
        measure_vmaf=need_vmaf,
    )
    validation_ns = time.perf_counter_ns() - val_start
    adapter.cleanup(job)

    target_metric = plan.encode_op.target_metric or "ssim_mean"
    if target_metric == "vmaf_mean":
        score_val = (rep.quality.get("vmaf") or {}).get("mean")
    else:
        score_val = (rep.quality.get("ssim") or {}).get("mean")

    src_dur = Fraction(plan.input.frames, 1) / plan.input.fps
    fps, rtf = compute_fps_and_rtf(
        verified_frames=rep.observed_frame_count,
        export_ns=export_ns,
        source_duration_s=src_dur,
    )

    row = {
        "phase": phase,
        "crf": crf,
        "subrun_dir": str(subrun_dir),
        "output_path": str(spec.expected_output_path),
        "argv": [redact_secrets(a) for a in spec.argv],
        "passed": rep.passed,
        "status_override": rep.status_override,
        "error_codes": list(rep.error_codes),
        "exit_code": proc.returncode,
        "export_ns": export_ns,
        "validation_ns": validation_ns,
        "quality_measurement_ns": rep.quality_measurement_ns,
        "fps": fps,
        "rtf": rtf,
        "file_size_bytes": rep.size.get("file_size_bytes"),
        "video_stream_bytes": rep.size.get("video_stream_bytes"),
        "video_bitrate_bps": rep.size.get("video_bitrate_bps"),
        "target_metric": target_metric,
        "score": score_val,
        "ssim": rep.quality.get("ssim"),
        "psnr": rep.quality.get("psnr"),
        "vmaf": rep.quality.get("vmaf"),
        "roi_metrics": rep.quality.get("roi_metrics"),
    }
    write_json_atomic(subrun_dir / "subrun_result.json", row)
    return row


def run_b01_dispatch(
    *,
    plan: B01ScenarioPlan,
    adapter: EngineAdapter,
    adapter_info: AdapterInfo,
    manifests_dir: Path,
    runs_dir: Path,
    run_id: str,
    run_dir: Path,
    env_snapshot: dict[str, Any],
    cfg: RunConfig,
    workflow_start_ns: int,
) -> RunResult:
    """Dispatch B01 fixed plans to standard runner and B01-Q plans to quality-target experiment."""
    if plan.encode_op.op != "encode_quality_target":
        from veb.runner.executor import _execute_run_impl

        return _execute_run_impl(
            plan=plan,
            adapter=adapter,
            adapter_info=adapter_info,
            manifests_dir=manifests_dir,
            run_id=run_id,
            run_dir=run_dir,
            env_snapshot=env_snapshot,
            cfg=cfg,
            workflow_start_ns=workflow_start_ns,
        )

    return run_b01_quality_experiment(
        plan=plan,
        adapter=adapter,
        adapter_info=adapter_info,
        manifests_dir=manifests_dir,
        run_id=run_id,
        run_dir=run_dir,
        env_snapshot=env_snapshot,
        cfg=cfg,
        workflow_start_ns=workflow_start_ns,
    )


def run_b01_quality_experiment(
    *,
    plan: B01ScenarioPlan,
    adapter: EngineAdapter,
    adapter_info: AdapterInfo,
    manifests_dir: Path,
    run_id: str,
    run_dir: Path,
    env_snapshot: dict[str, Any],
    cfg: RunConfig,
    workflow_start_ns: int,
) -> RunResult:
    """Execute B01-Q coarse sweep -> integer refinement -> selection -> locked independent re-verification."""
    from veb.runner.executor import RunExecutionContext, RunResult

    events: list[dict[str, Any]] = []

    def record_event(stage: str, detail: dict[str, Any] | None = None) -> None:
        events.append(
            {
                "ts_utc": datetime.now(timezone.utc).isoformat(),
                "mono_ns": time.perf_counter_ns(),
                "stage": stage,
                "detail": detail or {},
            }
        )

    exec_ctx = cfg.execution_context or RunExecutionContext(
        kind="standalone",
        scenario_plan_sha256=plan.sha256,
        seed=cfg.seed,
        engine_name=adapter_info.name,
        engine_build=adapter_info.build,
        cache_mode=cfg.cache_mode,
        instrumentation_mode=cfg.instrumentation_mode,
    )
    env_sha256 = hashlib.sha256(canonical_plan_bytes(env_snapshot)).hexdigest()
    record_event("plan_validated", {"plan_id": plan.id, "plan_sha256": plan.sha256})
    record_event("env_checked", {"machine_id": env_snapshot["machine_id"], "env_sha256": env_sha256})
    record_event(
        "run_started",
        {
            "run_id": run_id,
            "attempt_id": cfg.attempt_id,
            "parent_id": cfg.parent_id,
            "engine_name": adapter_info.name,
            "engine_build": adapter_info.build,
            "machine_id": env_snapshot["machine_id"],
            "env_sha256": env_sha256,
            "execution_context": exec_ctx.to_dict(),
        },
    )

    op = plan.encode_op
    target_val = float(op.target_value if op.target_value is not None else 0.950)
    tol_val = float(op.target_tolerance if op.target_tolerance is not None else 0.002)
    target_frac = _to_fraction(target_val)
    tol_frac = _to_fraction(tol_val)

    status = "INVALID_RUN"
    reason_code: str | None = None
    reason = "B01-Q terminated unexpectedly"
    input_sha256: str | None = None
    project_id = plan.project_id
    readonly_dir = run_dir / "_readonly_input"
    readonly_file: Path | None = None
    summary_payload: dict[str, Any] = {}
    locked_export_ns: int | None = None
    search_total_export_ns = 0
    total_validation_ns = 0
    locked_output: Path | None = None
    metric_records: list[MetricRecord] = []

    try:
        # Check VMAF requirement upfront before spending sweep budget
        if plan.expect.require_vmaf or op.target_metric == "vmaf_mean":
            ffmpeg_bin = adapter_info.executable or shutil.which("ffmpeg") or "ffmpeg"
            has_vmaf, vmaf_msg = detect_libvmaf_support(ffmpeg_bin)
            if not has_vmaf:
                status = "UNSUPPORTED"
                reason_code = "E_VMAF_UNSUPPORTED"
                reason = vmaf_msg or "libvmaf filter not available in installed FFmpeg build"
                record_event("capability_unsupported", {"code": reason_code, "reason": reason})
                raise StopIteration()

        supported, unsup_reason = adapter.supports(plan)
        if not supported:
            status = "UNSUPPORTED"
            reason_code = "E_UNSUPPORTED_PLAN"
            reason = unsup_reason or "Adapter does not support B01-Q plan"
            record_event("capability_unsupported", {"reason": reason})
            raise StopIteration()

        manifest_path = manifests_dir / f"{plan.fixture_id}.manifest.json"
        try:
            manifest = verify_fixture_manifest(manifest_path)
            input_sha256 = str(manifest["sha256"])
            project_id = str(manifest.get("project_id", plan.project_id))
            src_media = Path(manifest["media_path"])
            if not src_media.is_absolute():
                src_media = (manifest_path.parent / src_media).resolve()
            record_event("input_hash_verified", {"fixture_id": plan.fixture_id, "sha256": input_sha256})
        except FixtureBuildError as exc:
            status = "INVALID_RUN"
            reason_code = exc.code
            reason = exc.message
            record_event("input_hash_failed", {"code": exc.code, "message": exc.message})
            raise StopIteration()

        readonly_dir.mkdir(parents=True, exist_ok=True)
        readonly_file = readonly_dir / src_media.name
        shutil.copy2(src_media, readonly_file)
        os.chmod(readonly_file, 0o444)

        coarse_grid = list(op.coarse_grid)
        pre_search_table = {
            "target_metric": op.target_metric,
            "target_value": target_val,
            "target_tolerance": tol_val,
            "encoder": op.encoder,
            "preset": op.preset,
            "gop": op.gop,
            "bframes": op.bframes,
            "threads": op.threads,
            "coarse_grid": coarse_grid,
        }
        write_json_atomic(run_dir / "artifacts" / "b01_search_candidates.json", pre_search_table)

        subruns_root = run_dir / "subruns"
        coarse_rows: list[dict[str, Any]] = []
        for crf in coarse_grid:
            row = _run_single_crf_subrun(
                plan=plan,
                adapter=adapter,
                readonly_input=readonly_file,
                source_manifest=manifest,
                subrun_dir=subruns_root / f"search_crf_{crf}",
                crf=crf,
                phase="coarse_search",
            )
            coarse_rows.append(row)
            search_total_export_ns += int(row.get("export_ns") or 0)
            total_validation_ns += int(row.get("validation_ns") or 0)

        refine_crfs = compute_integer_refinement_crfs(
            coarse_rows, target=target_val, tolerance=tol_val
        )
        refine_rows: list[dict[str, Any]] = []
        for crf in refine_crfs:
            row = _run_single_crf_subrun(
                plan=plan,
                adapter=adapter,
                readonly_input=readonly_file,
                source_manifest=manifest,
                subrun_dir=subruns_root / f"refine_crf_{crf}",
                crf=crf,
                phase="integer_refinement",
            )
            refine_rows.append(row)
            search_total_export_ns += int(row.get("export_ns") or 0)
            total_validation_ns += int(row.get("validation_ns") or 0)

        all_search_rows = sorted(coarse_rows + refine_rows, key=lambda r: int(r["crf"]))

        # Save full CSV of measured search points
        csv_path = run_dir / "artifacts" / "b01_search_results.csv"
        with csv_path.open("w", encoding="utf-8", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow(
                [
                    "phase",
                    "crf",
                    "passed",
                    "score",
                    "video_stream_bytes",
                    "file_size_bytes",
                    "video_bitrate_bps",
                    "export_ns",
                    "fps",
                    "rtf",
                ]
            )
            for r in all_search_rows:
                writer.writerow(
                    [
                        r.get("phase"),
                        r.get("crf"),
                        r.get("passed"),
                        r.get("score"),
                        r.get("video_stream_bytes"),
                        r.get("file_size_bytes"),
                        r.get("video_bitrate_bps"),
                        r.get("export_ns"),
                        r.get("fps"),
                        r.get("rtf"),
                    ]
                )

        selection = select_equal_quality_candidate(
            [r for r in all_search_rows if r.get("passed")],
            target=target_frac,
            tolerance=tol_frac,
        )

        locked_reverify: dict[str, Any] | None = None
        if selection["status"] == "SELECTED":
            sel_crf = int(selection["selected_crf"])
            record_event("b01_quality_selected", {"selected_crf": sel_crf, "reason": selection["reason"]})

            locked_row = _run_single_crf_subrun(
                plan=plan,
                adapter=adapter,
                readonly_input=readonly_file,
                source_manifest=manifest,
                subrun_dir=subruns_root / "locked_reverify",
                crf=sel_crf,
                phase="locked_reverify",
            )
            locked_export_ns = int(locked_row.get("export_ns") or 0)
            total_validation_ns += int(locked_row.get("validation_ns") or 0)
            locked_score = locked_row.get("score")
            within_target = (
                locked_row.get("passed") is True
                and locked_score is not None
                and abs(_to_fraction(locked_score) - target_frac) <= tol_frac
            )
            locked_reverify = dict(locked_row)
            locked_reverify["within_target"] = within_target

            if locked_row.get("output_path") and Path(locked_row["output_path"]).is_file():
                locked_output = run_dir / "artifacts" / f"out.{plan.output.container}"
                shutil.copy2(locked_row["output_path"], locked_output)

            if within_target:
                status = "PASS"
                reason_code = None
                reason = (
                    f"Locked CRF={sel_crf} verified within target "
                    f"({float(locked_score):.5f} in [{target_val - tol_val:.3f}, {target_val + tol_val:.3f}])"
                )
            else:
                status = "FAIL"
                reason_code = "TARGET_REVERIFY_FAILED"
                reason = f"Locked CRF={sel_crf} drifted outside target on independent re-verification"
        else:
            status = "FAIL"
            reason_code = "TARGET_UNREACHED"
            reason = selection["reason"]

        summary_payload = {
            "plan_id": plan.id,
            "plan_sha256": plan.sha256,
            "pre_search_candidates": pre_search_table,
            "search_summary": {
                "coarse_count": len(coarse_rows),
                "refinement_count": len(refine_rows),
                "total_evaluations": len(all_search_rows),
                "total_export_ns": search_total_export_ns,
                "measured_rows": all_search_rows,
            },
            "selection": selection,
            "locked_reverify": locked_reverify,
            "equal_quality_comparison_held": status != "PASS",
        }
        write_json_atomic(run_dir / "artifacts" / "b01_quality_summary.json", summary_payload)

        metric_records.extend(
            [
                MetricRecord("search_total_export_ns", search_total_export_ns, "ns", "monotonic_clock"),
                MetricRecord("search_evaluations", len(all_search_rows), "count", "runner"),
                MetricRecord(
                    "selected_crf",
                    selection.get("selected_crf"),
                    "crf",
                    "selector",
                    missing_reason=None if selection.get("selected_crf") is not None else "TARGET_UNREACHED",
                ),
            ]
        )
        if locked_reverify is not None:
            metric_records.extend(
                [
                    MetricRecord("locked_export_ns", locked_export_ns, "ns", "monotonic_clock"),
                    MetricRecord("locked_video_stream_bytes", locked_reverify.get("video_stream_bytes"), "bytes", "ffprobe_packets"),
                    MetricRecord("locked_file_size_bytes", locked_reverify.get("file_size_bytes"), "bytes", "filesystem"),
                    MetricRecord("locked_target_score", locked_reverify.get("score"), "ratio", "ffmpeg_ssim"),
                    MetricRecord("locked_fps", locked_reverify.get("fps"), "fps", "computed"),
                    MetricRecord("locked_rtf", locked_reverify.get("rtf"), "ratio", "computed"),
                ]
            )

    except StopIteration:
        pass
    except Exception as exc:  # noqa: BLE001
        status = "INVALID_RUN"
        reason_code = "E_RUNNER_INTERNAL_ERROR"
        reason = f"{type(exc).__name__}: {exc}"
        record_event("runner_exception", {"error": reason})
    finally:
        if readonly_file is not None and readonly_file.exists():
            try:
                os.chmod(readonly_file, 0o644)
                readonly_file.unlink(missing_ok=True)
            except OSError:
                pass
        if readonly_dir.exists():
            shutil.rmtree(readonly_dir, ignore_errors=True)

        total_workflow_ns = time.perf_counter_ns() - workflow_start_ns
        all_metrics = [
            MetricRecord(
                "export_ns",
                locked_export_ns,
                "ns",
                "monotonic_clock",
                missing_reason=None if locked_export_ns is not None else (reason_code or "Locked re-verification did not run"),
                notes="Locked post-selection encode time only (search cost separated in search_total_export_ns)",
            ),
            MetricRecord("validation_ns", total_validation_ns, "ns", "monotonic_clock"),
            MetricRecord("total_workflow_ns", total_workflow_ns, "ns", "monotonic_clock"),
        ] + metric_records

        verdict = {
            "run_id": run_id,
            "plan_hash": plan.sha256,
            "case_id": plan.id,
            "scenario_kind": "b01",
            "project_id": project_id,
            "input_sha256": input_sha256,
            "env_sha256": env_sha256,
            "session_id": exec_ctx.session_id,
            "allocation_id": exec_ctx.allocation_id,
            "allocation_digest": exec_ctx.allocation_digest,
            "execution_context": exec_ctx.to_dict(),
            "engine_name": adapter_info.name,
            "engine_build": adapter_info.build,
            "machine_id": env_snapshot["machine_id"],
            "seed": cfg.seed,
            "cache_mode": cfg.cache_mode,
            "instrumentation_mode": cfg.instrumentation_mode,
            "attempt_id": cfg.attempt_id,
            "parent_id": cfg.parent_id,
            "status": status,
            "reason_code": reason_code,
            "reason": reason,
            "simulated": adapter_info.simulated,
            "exclude_from_official_comparison": adapter_info.exclude_from_official_comparison,
            "evidence_uri": str(run_dir),
            "checks": summary_payload,
        }
        write_json_atomic(run_dir / "plan.json", plan.raw)
        write_json_atomic(run_dir / "env.json", env_snapshot)
        write_json_atomic(
            run_dir / "commands.json",
            {"mode": "b01_quality_subruns", "subruns_dir": str(run_dir / "subruns")},
        )
        write_text_atomic(
            run_dir / "events.jsonl",
            "\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n",
        )
        write_json_atomic(
            run_dir / "metrics.json",
            {"run_id": run_id, "records": [m.to_dict() for m in all_metrics]},
        )
        write_json_atomic(run_dir / "verdict.json", verdict)
        write_text_atomic(run_dir / "stderr.log", "")
        seal_evidence_bundle(run_dir)

    return RunResult(
        run_id=run_id,
        plan_id=plan.id,
        plan_hash=plan.sha256,
        engine_name=adapter_info.name,
        engine_build=adapter_info.build,
        status=status,
        reason_code=reason_code,
        reason=reason,
        run_dir=run_dir,
        output_path=locked_output if (locked_output and locked_output.is_file()) else None,
        attempt_id=cfg.attempt_id,
        parent_id=cfg.parent_id,
        simulated=adapter_info.simulated,
        exclude_from_official_comparison=adapter_info.exclude_from_official_comparison,
        export_ns=locked_export_ns,
        validation_ns=total_validation_ns,
        validation_report=None,
        verdict=verdict,
    )

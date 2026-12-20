"""T05 Isolated benchmark runner with process-group cleanup, M11 detection, and evidence sealing."""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import shutil
import signal
import subprocess
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import psutil

from veb.adapters import AdapterInfo, CommandSpec, EngineAdapter, PreparedJob
from veb.contracts import ScenarioPlan, canonical_plan_bytes
from veb.evidence import redact_secrets, seal_evidence_bundle, write_json_atomic, write_text_atomic
from veb.fixtures import FixtureBuildError, verify_fixture_manifest
from veb.metrics import MetricRecord, ProcessTreeProfiler, collect_environment_snapshot
from veb.scenarios import get_scenario_handler
from veb.validators import ValidationReport, ValidatorEnvironmentError

ENV_ALLOWLIST = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "TZ")


@dataclass(frozen=True)
class RunExecutionContext:
    """Structured pre-run execution binding context sealed into events and verdict before completion."""

    kind: str = "standalone"  # "standalone" or "paired"
    session_id: str | None = None
    allocation_id: str | None = None
    allocation_digest: str | None = None
    paired_plan_sha256: str | None = None
    scenario_plan_sha256: str | None = None
    phase: str | None = None  # "warmup" or "measure" for paired runs
    pair_index: int | None = None
    warmup_index: int | None = None
    role: str | None = None  # "baseline" or "candidate"
    order_in_pair: int | None = None
    seed: int | None = None
    engine_name: str | None = None
    engine_build: str | None = None
    cache_mode: str | None = None
    instrumentation_mode: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "session_id": self.session_id,
            "allocation_id": self.allocation_id,
            "allocation_digest": self.allocation_digest,
            "paired_plan_sha256": self.paired_plan_sha256,
            "scenario_plan_sha256": self.scenario_plan_sha256,
            "phase": self.phase,
            "pair_index": self.pair_index,
            "warmup_index": self.warmup_index,
            "role": self.role,
            "order_in_pair": self.order_in_pair,
            "seed": self.seed,
            "engine_name": self.engine_name,
            "engine_build": self.engine_build,
            "cache_mode": self.cache_mode,
            "instrumentation_mode": self.instrumentation_mode,
        }


@dataclass(frozen=True)
class RunConfig:
    instrumentation_mode: str = "bare"  # "bare" or "profiled"
    cache_mode: str = "cold"  # "cold", "warm", "reused", "edited"
    seed: int = 0
    attempt_id: int = 1
    parent_id: str | None = None
    grace_period_s: float = 0.5
    profile_interval_s: float = 0.02
    project_id: str = "veb-synthetic-b02"
    execution_context: RunExecutionContext | None = None

    def __post_init__(self) -> None:
        if self.instrumentation_mode not in ("bare", "profiled"):
            raise ValueError(
                f"instrumentation_mode must be 'bare' or 'profiled', got {self.instrumentation_mode!r}"
            )


@dataclass(frozen=True)
class RunResult:
    run_id: str
    plan_id: str
    plan_hash: str
    engine_name: str
    engine_build: str
    status: str  # PASS, FAIL, ERROR, TIMEOUT, UNSUPPORTED, INVALID_RUN
    reason_code: str | None
    reason: str
    run_dir: Path
    output_path: Path | None
    attempt_id: int
    parent_id: str | None
    simulated: bool
    exclude_from_official_comparison: bool
    export_ns: int | None
    validation_ns: int | None
    validation_report: ValidationReport | None
    verdict: dict[str, Any] = field(default_factory=dict)


def _now_utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def _generate_run_id(plan_id: str, engine_name: str) -> str:
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    short = uuid.uuid4().hex[:8]
    return f"{plan_id}-{engine_name}-{ts}-{short}"


def _build_safe_env(extra_env: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: os.environ[k] for k in ENV_ALLOWLIST if k in os.environ}
    if extra_env:
        for k, v in extra_env.items():
            env[str(k)] = str(v)
    return env


def _find_alive_pgid_pids(pgid: int) -> list[int]:
    """Return PIDs currently alive (non-zombie) belonging to the POSIX process group pgid."""
    alive: list[int] = []
    for proc in psutil.process_iter(["pid", "status"]):
        try:
            pid = proc.info["pid"]
            if proc.info["status"] == psutil.STATUS_ZOMBIE:
                continue
            if os.getpgid(pid) == pgid:
                alive.append(pid)
        except (ProcessLookupError, PermissionError, psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return alive


def _terminate_process_group(pgid: int, grace_period_s: float) -> list[int]:
    """Send SIGTERM, wait up to grace_period_s, then SIGKILL the entire process group."""
    try:
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass

    deadline = time.monotonic() + max(0.05, grace_period_s)
    while time.monotonic() < deadline:
        if not _find_alive_pgid_pids(pgid):
            return []
        time.sleep(0.02)

    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass

    # Fallback: kill any remaining PIDs directly
    for pid in _find_alive_pgid_pids(pgid):
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

    kill_deadline = time.monotonic() + 0.3
    while time.monotonic() < kill_deadline:
        remaining = _find_alive_pgid_pids(pgid)
        if not remaining:
            return []
        time.sleep(0.02)
    return _find_alive_pgid_pids(pgid)


def _plan_to_dict(plan: ScenarioPlan) -> dict[str, Any]:
    inp_dict: dict[str, Any] = {
        "width": plan.input.width,
        "height": plan.input.height,
        "fps": [plan.input.fps.numerator, plan.input.fps.denominator],
        "frames": plan.input.frames,
    }
    if plan.input.timing_mode == "vfr":
        inp_dict["timing_mode"] = "vfr"
        if plan.input.vfr_pts_ticks is not None:
            inp_dict["vfr_pts_ticks"] = list(plan.input.vfr_pts_ticks)
    return {
        "schema_version": plan.schema_version,
        "id": plan.id,
        "layer": plan.layer,
        "fixture_id": plan.fixture_id,
        "input": inp_dict,
        "ops": [
            {"op": op.op, "start": op.start, "end_exclusive": op.end_exclusive}
            for op in plan.ops
        ],
        "output": {
            "container": plan.output.container,
            "codec": plan.output.codec,
            "pixel_format": plan.output.pixel_format,
            "audio": plan.output.audio,
        },
        "expect": {
            "first_id": plan.expect.first_id,
            "last_id": plan.expect.last_id,
            "count": plan.expect.count,
            "pts_origin": plan.expect.pts_origin,
            "pts_time_base": [
                plan.expect.pts_time_base.numerator,
                plan.expect.pts_time_base.denominator,
            ],
            "pts_rounding": plan.expect.pts_rounding,
            "pts_tolerance_ticks": plan.expect.pts_tolerance_ticks,
            "pixel_error": plan.expect.pixel_error,
        },
        "timeout_s": plan.timeout_s,
        "required": plan.required,
    }


def execute_run(
    *,
    plan: Any,
    adapter: EngineAdapter,
    manifests_dir: Path,
    runs_dir: Path,
    config: RunConfig | None = None,
) -> RunResult:
    """Execute a single isolated benchmark run following the T05 11-step lifecycle."""
    cfg = config or RunConfig()
    workflow_start_ns = time.perf_counter_ns()
    handler = get_scenario_handler(plan)

    env_snapshot = collect_environment_snapshot(
        cache_mode=cfg.cache_mode,
        instrumentation_mode=cfg.instrumentation_mode,
    )
    adapter_info: AdapterInfo = adapter.describe()
    run_id = _generate_run_id(plan.id, adapter_info.name)
    run_dir = (Path(runs_dir) / plan.id / run_id).resolve()
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "artifacts").mkdir(parents=True, exist_ok=True)

    if handler.run_custom is not None:
        return handler.run_custom(
            plan=plan,
            adapter=adapter,
            adapter_info=adapter_info,
            manifests_dir=Path(manifests_dir),
            runs_dir=Path(runs_dir),
            run_id=run_id,
            run_dir=run_dir,
            env_snapshot=env_snapshot,
            cfg=cfg,
            workflow_start_ns=workflow_start_ns,
        )

    return _execute_run_impl(
        plan=plan,
        adapter=adapter,
        adapter_info=adapter_info,
        manifests_dir=Path(manifests_dir),
        run_id=run_id,
        run_dir=run_dir,
        env_snapshot=env_snapshot,
        cfg=cfg,
        workflow_start_ns=workflow_start_ns,
    )


class _EarlyExit(Exception):
    pass


def _execute_run_impl(
    *,
    plan: Any,
    adapter: EngineAdapter,
    adapter_info: AdapterInfo,
    manifests_dir: Path,
    run_id: str,
    run_dir: Path,
    env_snapshot: dict[str, Any],
    cfg: RunConfig,
    workflow_start_ns: int,
) -> RunResult:
    handler = get_scenario_handler(plan)
    events: list[dict[str, Any]] = []

    def record_event(stage: str, detail: dict[str, Any] | None = None) -> None:
        events.append(
            {
                "ts_utc": _now_utc(),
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
    exec_ctx_dict = exec_ctx.to_dict()
    env_sha256 = hashlib.sha256(canonical_plan_bytes(env_snapshot)).hexdigest()

    record_event("plan_validated", {"plan_id": plan.id, "plan_sha256": plan.sha256})
    record_event("env_checked", {"machine_id": env_snapshot["machine_id"], "env_sha256": env_sha256})
    record_event("workdir_created", {"run_id": run_id, "run_dir": str(run_dir)})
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
            "execution_context": exec_ctx_dict,
        },
    )

    status = "INVALID_RUN"
    reason_code: str | None = None
    reason = "Run terminated unexpectedly"
    stderr_text = ""
    commands_record: dict[str, Any] = {
        "argv": None,
        "cwd": None,
        "env_keys": [],
        "exit_code": None,
    }
    metric_records: list[MetricRecord] = []
    validation_report: Any = None
    validation_report_dict: dict[str, Any] | None = None
    export_ns: int | None = None
    validation_ns: int | None = None
    quality_measurement_ns: int | None = None
    prepare_ns: int | None = None
    output_path: Path | None = None
    job: PreparedJob | None = None
    readonly_input_dir = run_dir / "_readonly_input"
    readonly_input_files: list[Path] = []
    project_id = cfg.project_id
    input_sha256: str | None = None
    bundle_sha256: str | None = None
    per_input_hashes: list[dict[str, Any]] = []
    source_manifest: dict[str, Any] | None = None
    cleanup_report_dict: dict[str, Any] | None = None

    try:
        # Step 3: Input hash verification (via scenario handler; supports single & multi-clip inputs)
        try:
            verified_inputs = handler.verify_inputs(plan, manifests_dir=manifests_dir)
            project_id = verified_inputs.project_id
            input_sha256 = verified_inputs.input_sha256
            bundle_sha256 = verified_inputs.bundle_sha256
            per_input_hashes = list(verified_inputs.per_input_hashes)
            source_manifest = verified_inputs.manifest
            record_event(
                "input_hash_verified",
                {
                    "fixture_id": getattr(plan, "fixture_id", plan.id),
                    "sha256": input_sha256,
                    "bundle_sha256": bundle_sha256,
                    "input_count": len(verified_inputs.input_paths),
                },
            )
        except FixtureBuildError as exc:
            status = "INVALID_RUN"
            reason_code = exc.code
            reason = exc.message
            record_event("input_hash_failed", {"code": exc.code, "message": exc.message})
            raise _EarlyExit()

        # Step 4: Capability check
        supported, unsup_reason = adapter.supports(plan)
        if not supported:
            status = "UNSUPPORTED"
            reason_code = "E_UNSUPPORTED_PLAN"
            reason = unsup_reason or "Adapter declared plan unsupported"
            record_event("capability_unsupported", {"reason": reason})
            raise _EarlyExit()
        record_event("capability_verified", {"engine": adapter_info.name})

        # Provide inputs as isolated read-only copies so candidate cannot mutate source fixtures
        readonly_input_dir.mkdir(parents=True, exist_ok=True)
        for idx_in, src_file in enumerate(verified_inputs.input_paths):
            slot_dir = readonly_input_dir if len(verified_inputs.input_paths) == 1 else (readonly_input_dir / f"{idx_in:03d}")
            slot_dir.mkdir(parents=True, exist_ok=True)
            dst_file = slot_dir / src_file.name
            shutil.copy2(src_file, dst_file)
            os.chmod(dst_file, 0o444)
            readonly_input_files.append(dst_file)

        # Step 5: Prepare
        prep_start = time.perf_counter_ns()
        prep_sig = inspect.signature(adapter.prepare)
        if "input_paths" in prep_sig.parameters:
            job = adapter.prepare(
                plan,
                workdir=run_dir,
                input_path=readonly_input_files[0],
                input_paths=tuple(readonly_input_files),
            )
        else:
            job = adapter.prepare(plan, workdir=run_dir, input_path=readonly_input_files[0])
        prepare_ns = time.perf_counter_ns() - prep_start
        output_path = job.output_path
        record_event("prepared", {"prepare_ns": prepare_ns, "output_path": str(output_path)})

        # Step 6: Build command spec
        cmd_spec: CommandSpec = adapter.build(job)
        safe_env = _build_safe_env(cmd_spec.extra_env)
        commands_record = {
            "argv": [redact_secrets(a) for a in cmd_spec.argv],
            "post_argv": [redact_secrets(a) for a in cmd_spec.post_argv] if cmd_spec.post_argv else [],
            "cwd": str(cmd_spec.cwd),
            "env_keys": sorted(safe_env.keys()),
            "exit_code": None,
        }

        # Step 7: Execute in isolated POSIX process group with strict timeout
        # (including any adapter post_argv remux step inside the same timed export_ns window)
        record_event("execute_start", {"instrumentation_mode": cfg.instrumentation_mode})
        stderr_tmp = run_dir / "_raw_stderr.tmp"
        profiler: ProcessTreeProfiler | None = None
        timed_out = False
        remaining_after_kill: list[int] = []
        steps_to_run = [cmd_spec.argv] + ([cmd_spec.post_argv] if cmd_spec.post_argv else [])
        final_returncode: int | None = None

        with stderr_tmp.open("wb") as stderr_fh:
            exec_start = time.perf_counter_ns()
            try:
                for step_argv in steps_to_run:
                    elapsed_s = (time.perf_counter_ns() - exec_start) / 1_000_000_000.0
                    remaining_budget = max(0.05, plan.timeout_s - elapsed_s)
                    proc = subprocess.Popen(
                        list(step_argv),
                        cwd=str(cmd_spec.cwd),
                        env=safe_env,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=stderr_fh,
                        start_new_session=True,
                    )
                    pgid = proc.pid
                    if cfg.instrumentation_mode == "profiled":
                        profiler = ProcessTreeProfiler(
                            proc.pid, sample_interval_s=cfg.profile_interval_s
                        )
                        profiler.start()
                    try:
                        proc.wait(timeout=remaining_budget)
                    except subprocess.TimeoutExpired:
                        timed_out = True
                        remaining_after_kill = _terminate_process_group(pgid, cfg.grace_period_s)
                        try:
                            proc.wait(timeout=1.0)
                        except subprocess.TimeoutExpired:
                            pass
                    finally:
                        if profiler is not None:
                            prof_summary = profiler.stop()
                            metric_records.extend(prof_summary.to_metric_records())
                            profiler = None

                    final_returncode = proc.returncode
                    if timed_out or final_returncode != 0:
                        break
            finally:
                export_ns = time.perf_counter_ns() - exec_start

        raw_stderr = stderr_tmp.read_bytes().decode("utf-8", errors="replace")
        stderr_tmp.unlink(missing_ok=True)
        stderr_text = redact_secrets(raw_stderr)
        commands_record["exit_code"] = final_returncode
        record_event(
            "execute_end",
            {
                "exit_code": final_returncode,
                "timed_out": timed_out,
                "export_ns": export_ns,
            },
        )

        # Step 8: Completion check (timeout, nonzero exit, M11 background child still alive)
        if timed_out:
            status = "TIMEOUT"
            reason_code = "E_RUN_TIMEOUT"
            reason = (
                f"Exceeded timeout_s={plan.timeout_s}s; process group terminated "
                f"(remaining_pids={remaining_after_kill})"
            )
            record_event("timeout_enforced", {"remaining_pids": remaining_after_kill})
            raise _EarlyExit()

        # Check for M11: process returned exit 0 while leaving background children alive in its process group
        lingering_pids = _find_alive_pgid_pids(pgid)
        if lingering_pids:
            remaining_after_kill = _terminate_process_group(pgid, cfg.grace_period_s)
            status = "FAIL"
            reason_code = "FAIL_PREMATURE_COMPLETION"
            reason = (
                f"Engine exited with code {proc.returncode} while background process(es) "
                f"{lingering_pids} were still running in its process group (M11 violation)"
            )
            record_event(
                "premature_completion_detected",
                {"lingering_pids": lingering_pids, "remaining_after_kill": remaining_after_kill},
            )
            raise _EarlyExit()

        if proc.returncode != 0:
            status = "ERROR"
            reason_code = "E_ENGINE_NONZERO_EXIT"
            reason = f"Engine exited with non-zero code {proc.returncode}"
            record_event("engine_error", {"exit_code": proc.returncode})
            raise _EarlyExit()

        if not cmd_spec.expected_output_path.is_file():
            status = "FAIL"
            reason_code = "FAIL_MEDIA_MISSING"
            reason = f"Expected output file missing after exit 0: {cmd_spec.expected_output_path}"
            record_event("output_missing", {"expected_output_path": str(cmd_spec.expected_output_path)})
            raise _EarlyExit()

        # Step 9: Independent validation (timed separately from export_ns!)
        record_event("validation_start", {"output_path": str(cmd_spec.expected_output_path)})
        val_start = time.perf_counter_ns()
        try:
            val_outcome = handler.validate_output(
                plan,
                cmd_spec.expected_output_path,
                source_manifest=source_manifest,
                work_dir=run_dir / "artifacts",
            )
        except ValidatorEnvironmentError as exc:
            validation_ns = time.perf_counter_ns() - val_start
            status = "INVALID_RUN"
            reason_code = exc.code
            reason = exc.message
            record_event("validation_env_error", {"code": exc.code, "message": exc.message})
            raise _EarlyExit()
        validation_ns = time.perf_counter_ns() - val_start
        validation_report = val_outcome.raw_report
        validation_report_dict = val_outcome.report_dict
        quality_measurement_ns = val_outcome.quality_measurement_ns
        if val_outcome.extra_metrics:
            metric_records.extend(val_outcome.extra_metrics)
        record_event(
            "validation_end",
            {
                "passed": val_outcome.passed,
                "error_codes": list(val_outcome.error_codes),
                "validation_ns": validation_ns,
                "quality_measurement_ns": quality_measurement_ns,
            },
        )

        if val_outcome.status_override:
            status = val_outcome.status_override
            reason_code = (
                val_outcome.error_codes[0] if val_outcome.error_codes else "E_UNSUPPORTED"
            )
            reason = val_outcome.reason_override or f"Scenario reported {status}"
        elif val_outcome.passed:
            status = "PASS"
            reason_code = None
            reason = val_outcome.reason_override or "All contract, pixel/ID, and rational PTS checks passed"
        else:
            status = "FAIL"
            reason_code = (
                val_outcome.error_codes[0] if val_outcome.error_codes else "FAIL_UNKNOWN"
            )
            reason = val_outcome.reason_override or (
                f"Validation failed with {val_outcome.total_errors} error(s): "
                f"{', '.join(val_outcome.error_codes)}"
            )

    except _EarlyExit:
        pass
    except Exception as exc:  # noqa: BLE001 — runner must always seal failure evidence
        status = "INVALID_RUN"
        reason_code = "E_RUNNER_INTERNAL_ERROR"
        reason = f"{type(exc).__name__}: {exc}"
        record_event("runner_exception", {"error": reason})
    finally:
        # Step 10: Cleanup temporary files & read-only input copy
        if job is not None:
            try:
                cleanup_rep = adapter.cleanup(job)
                cleanup_report_dict = cleanup_rep.to_dict()
            except Exception as exc:  # noqa: BLE001
                cleanup_report_dict = {"cleanup_error": f"{type(exc).__name__}: {exc}"}

        for ro_file in readonly_input_files:
            if ro_file.exists():
                try:
                    os.chmod(ro_file, 0o644)
                    ro_file.unlink(missing_ok=True)
                except OSError:
                    pass
        if readonly_input_dir.exists():
            shutil.rmtree(readonly_input_dir, ignore_errors=True)

        total_workflow_ns = time.perf_counter_ns() - workflow_start_ns
        record_event("cleanup_done", {"cleanup": cleanup_report_dict})

        # Compose separated metrics list (export_ns is NEVER mixed with validation_ns)
        base_metrics = [
            MetricRecord(
                metric="prepare_ns",
                value=prepare_ns,
                unit="ns",
                source="monotonic_clock",
                missing_reason=None if prepare_ns is not None else "Run aborted before prepare stage",
            ),
            MetricRecord(
                metric="export_ns",
                value=export_ns,
                unit="ns",
                source="monotonic_clock",
                missing_reason=None if export_ns is not None else "Engine was not executed",
                notes="Wall-clock engine execution time excluding independent validation",
            ),
            MetricRecord(
                metric="validation_ns",
                value=validation_ns,
                unit="ns",
                source="monotonic_clock",
                missing_reason=None if validation_ns is not None else "Independent validation did not run",
                notes="Measured separately from export_ns per VEB_Implementation_Guide §6",
            ),
            MetricRecord(
                metric="total_workflow_ns",
                value=total_workflow_ns,
                unit="ns",
                source="monotonic_clock",
            ),
        ]
        if quality_measurement_ns is not None:
            base_metrics.append(
                MetricRecord(
                    metric="quality_measurement_ns",
                    value=quality_measurement_ns,
                    unit="ns",
                    source="monotonic_clock",
                    notes="Quality metric calculation time separated from export_ns and structural validation_ns",
                )
            )
        all_metrics = base_metrics + metric_records

        verdict: dict[str, Any] = {
            "run_id": run_id,
            "plan_hash": plan.sha256,
            "case_id": plan.id,
            "scenario_kind": getattr(plan, "scenario_kind", "b02"),
            "project_id": project_id,
            "input_sha256": input_sha256,
            "bundle_sha256": bundle_sha256,
            "per_input_hashes": per_input_hashes,
            "env_sha256": env_sha256,
            "session_id": exec_ctx.session_id,
            "allocation_id": exec_ctx.allocation_id,
            "allocation_digest": exec_ctx.allocation_digest,
            "execution_context": exec_ctx_dict,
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
            "checks": validation_report_dict,
        }

        # Step 11: Atomically write all evidence files and seal SHA256SUMS
        write_json_atomic(run_dir / "plan.json", handler.plan_to_dict(plan))
        write_json_atomic(run_dir / "env.json", env_snapshot)
        write_json_atomic(run_dir / "commands.json", commands_record)
        write_text_atomic(
            run_dir / "events.jsonl",
            "\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n",
        )
        write_json_atomic(
            run_dir / "metrics.json",
            {
                "run_id": run_id,
                "records": [m.to_dict() for m in all_metrics],
            },
        )
        write_json_atomic(run_dir / "verdict.json", verdict)
        write_text_atomic(run_dir / "stderr.log", stderr_text)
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
        output_path=output_path if (output_path and output_path.is_file()) else None,
        attempt_id=cfg.attempt_id,
        parent_id=cfg.parent_id,
        simulated=adapter_info.simulated,
        exclude_from_official_comparison=adapter_info.exclude_from_official_comparison,
        export_ns=export_ns,
        validation_ns=validation_ns,
        validation_report=validation_report,
        verdict=verdict,
    )

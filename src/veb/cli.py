"""VEB CLI entry point for T01-T04 (doctor, plan validate, fixtures build, verify-oracle).

Exit codes per VEB_Implementation_Guide §10:
  0: PASS / valid
  1: Verification FAIL / release gate failed
  2: Invalid plan or invalid environment
  3: Execution error or timeout
  4: Unsupported case or operation
"""

from __future__ import annotations

import argparse
import json
import platform
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from veb import __version__
from veb.adapters import AdapterError, FFmpegAdapter, get_adapter
from veb.challenges import (
    ChallengeError,
    generate_challenge,
    list_challenge_families,
    run_random_challenge,
    save_challenge_bundle,
)
from veb.contracts import ContractValidationError
from veb.fixtures import FixtureBuildError
from veb.reports import (
    render_html_report,
    render_markdown_report,
    verify_rendered_report_matches_json,
)
from veb.runner import (
    RunConfig,
    compare_paired_session,
    execute_paired_plan,
    execute_run,
    replay_run,
    validate_paired_plan_file,
)
from veb.scenarios import get_scenario_handler, load_any_plan_file
from veb.validators import ValidatorEnvironmentError

EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_INVALID = 2
EXIT_ERROR = 3
EXIT_UNSUPPORTED = 4

REPO_ROOT = Path(__file__).resolve().parents[2]


def _print_json(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, indent=2, ensure_ascii=False))


def _resolve_case_plan(case_id: str, plans_dir: Path) -> Path | None:
    normalized = case_id.strip().lower()
    candidate = plans_dir / f"{normalized}.json"
    if candidate.is_file():
        return candidate
    return None


def _cmd_doctor(_args: argparse.Namespace) -> int:
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    issues: list[dict[str, str]] = []

    py_ok = sys.version_info >= (3, 10)
    if not py_ok:
        issues.append(
            {
                "code": "E_ENV_PYTHON_VERSION",
                "message": f"Python >= 3.10 required, got {platform.python_version()}",
            }
        )

    ffmpeg_ver = None
    ffv1_ok = False
    if not ffmpeg:
        issues.append({"code": "E_ENV_FFMPEG_MISSING", "message": "ffmpeg not found on PATH"})
    else:
        proc = subprocess.run(
            [ffmpeg, "-version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=15,
        )
        if proc.returncode == 0:
            lines = proc.stdout.decode("utf-8", errors="replace").splitlines()
            ffmpeg_ver = lines[0] if lines else "unknown"
        enc = subprocess.run(
            [ffmpeg, "-hide_banner", "-h", "encoder=ffv1"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=15,
        )
        ffv1_ok = enc.returncode == 0 and "gray" in enc.stdout.decode("utf-8", errors="replace")
        if not ffv1_ok:
            issues.append(
                {
                    "code": "E_ENV_FFV1_MISSING",
                    "message": "ffmpeg lacks ffv1 encoder with gray pixel format support",
                }
            )

    ffprobe_ver = None
    if not ffprobe:
        issues.append({"code": "E_ENV_FFPROBE_MISSING", "message": "ffprobe not found on PATH"})
    else:
        proc = subprocess.run(
            [ffprobe, "-version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=15,
        )
        if proc.returncode == 0:
            lines = proc.stdout.decode("utf-8", errors="replace").splitlines()
            ffprobe_ver = lines[0] if lines else "unknown"

    payload = {
        "status": "OK" if not issues else "INVALID_ENV",
        "veb_version": __version__,
        "platform": platform.platform(),
        "python_version": platform.python_version(),
        "ffmpeg_path": ffmpeg,
        "ffmpeg_version": ffmpeg_ver,
        "ffv1_gray_supported": ffv1_ok,
        "ffprobe_path": ffprobe,
        "ffprobe_version": ffprobe_ver,
        "issues": issues,
    }
    _print_json(payload)
    return EXIT_PASS if not issues else EXIT_INVALID


def _is_paired_plan_file(plan_path: Path) -> bool:
    if not plan_path.is_file():
        return False
    try:
        data = json.loads(plan_path.read_text(encoding="utf-8"))
        return isinstance(data, dict) and data.get("plan_type") == "paired"
    except (OSError, json.JSONDecodeError):
        return False


def _cmd_plan_validate(args: argparse.Namespace) -> int:
    plan_path = Path(args.plan_path)
    if _is_paired_plan_file(plan_path):
        try:
            pplan = validate_paired_plan_file(plan_path, repo_root=REPO_ROOT)
        except ContractValidationError as exc:
            _print_json(
                {
                    "status": "INVALID_PLAN",
                    "plan_path": str(plan_path),
                    "issues": [
                        {"code": i.code, "path": i.path, "message": i.message}
                        for i in exc.issues
                    ],
                }
            )
            return EXIT_INVALID
        _print_json(
            {
                "status": "VALID",
                "plan_type": "paired",
                "plan_path": str(plan_path.resolve()),
                "id": pplan.id,
                "sha256": pplan.sha256,
                "scenario_plan_id": pplan.scenario_plan.id,
                "pairs": pplan.pairs,
                "warmup_runs_per_candidate": pplan.warmup_runs_per_candidate,
                "baseline": pplan.baseline.to_dict(),
                "candidate": pplan.candidate.to_dict(),
            }
        )
        return EXIT_PASS

    manifests_dir = Path(args.manifests_dir) if args.manifests_dir else None
    try:
        plan = load_any_plan_file(plan_path, manifests_dir=manifests_dir)
    except ContractValidationError as exc:
        _print_json(
            {
                "status": "INVALID_PLAN",
                "plan_path": str(plan_path),
                "issues": [
                    {"code": i.code, "path": i.path, "message": i.message}
                    for i in exc.issues
                ],
            }
        )
        return EXIT_INVALID

    handler = get_scenario_handler(plan)
    if handler.plan_summary is not None:
        _print_json(handler.plan_summary(plan, plan_path))
    else:
        _print_json(
            {
                "status": "VALID",
                "plan_path": str(plan_path.resolve()),
                "id": plan.id,
                "scenario_kind": handler.kind,
                "layer": plan.layer,
                "sha256": plan.sha256,
            }
        )
    return EXIT_PASS


def _cmd_fixtures_build(args: argparse.Namespace) -> int:
    plans_dir = Path(args.plans_dir)
    plan_path = _resolve_case_plan(args.case, plans_dir)
    if plan_path is None:
        _print_json(
            {
                "status": "UNSUPPORTED",
                "code": "E_UNSUPPORTED_CASE",
                "message": f"No plan file found for case '{args.case}' in {plans_dir}",
            }
        )
        return EXIT_UNSUPPORTED

    try:
        plan = load_any_plan_file(plan_path)
    except ContractValidationError as exc:
        _print_json(
            {
                "status": "INVALID_PLAN",
                "issues": [
                    {"code": i.code, "path": i.path, "message": i.message}
                    for i in exc.issues
                ],
            }
        )
        return EXIT_INVALID

    handler = get_scenario_handler(plan)
    try:
        manifest = handler.build_fixtures(
            plan,
            output_dir=Path(args.output_dir),
            manifests_dir=Path(args.manifests_dir),
        )
    except FixtureBuildError as exc:
        _print_json({"status": "ERROR", "code": exc.code, "message": exc.message})
        return EXIT_INVALID if exc.code == "E_TOOL_MISSING" else EXIT_ERROR

    fixture_id = str(manifest.get("fixture_id", getattr(plan, "fixture_id", plan.id)))
    payload: dict[str, Any] = {
        "status": "OK",
        "case": plan.id,
        "scenario_kind": handler.kind,
        "fixture_id": fixture_id,
        "media_path": manifest.get("media_path"),
        "manifest_path": str((Path(args.manifests_dir) / f"{fixture_id}.manifest.json").resolve()),
        "sha256": manifest.get("sha256") or manifest.get("bundle_sha256"),
        "verified_frames": manifest.get("verified_frames"),
        "verified_pts_max_delta_ticks": manifest.get("verified_pts_max_delta_ticks"),
    }
    if manifest.get("decoded_pixels_sha256") is not None:
        payload["decoded_pixels_sha256"] = manifest["decoded_pixels_sha256"]
        payload["decoded_pixels_format"] = manifest.get("decoded_pixels_format")
        payload["decoded_pixels_bytes"] = manifest.get("decoded_pixels_bytes")
    _print_json(payload)
    return EXIT_PASS


def _cmd_verify_oracle(args: argparse.Namespace) -> int:
    plans_dir = Path(args.plans_dir)
    plan_path = _resolve_case_plan(args.case, plans_dir)
    if plan_path is None:
        _print_json(
            {
                "status": "UNSUPPORTED",
                "code": "E_UNSUPPORTED_CASE",
                "message": f"No plan file found for case '{args.case}' in {plans_dir}",
            }
        )
        return EXIT_UNSUPPORTED

    try:
        plan = load_any_plan_file(plan_path)
    except ContractValidationError as exc:
        _print_json(
            {
                "status": "INVALID_PLAN",
                "issues": [
                    {"code": i.code, "path": i.path, "message": i.message}
                    for i in exc.issues
                ],
            }
        )
        return EXIT_INVALID

    handler = get_scenario_handler(plan)
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        _print_json(
            {
                "status": "INVALID_ENV",
                "code": "E_ENV_FFMPEG_MISSING",
                "message": "ffmpeg not found on PATH",
            }
        )
        return EXIT_INVALID

    runs_root = Path(args.runs_dir)
    runs_root.mkdir(parents=True, exist_ok=True)
    run_dir = Path(tempfile.mkdtemp(prefix=f"verify-oracle-{plan.id}-", dir=runs_root)).resolve()

    manifests_dir = Path(args.manifests_dir)
    try:
        verified_inputs = handler.verify_inputs(plan, manifests_dir=manifests_dir)
        manifest = verified_inputs.manifest
    except FixtureBuildError:
        try:
            manifest = handler.build_fixtures(
                plan,
                output_dir=Path(args.output_dir),
                manifests_dir=manifests_dir,
            )
            verified_inputs = handler.verify_inputs(plan, manifests_dir=manifests_dir)
        except FixtureBuildError as exc:
            _print_json({"status": "ERROR", "code": exc.code, "message": exc.message})
            return EXIT_ERROR

    try:
        source_report = handler.validate_source(plan, manifest)
    except ValidatorEnvironmentError as exc:
        _print_json({"status": "INVALID_ENV", "code": exc.code, "message": exc.message})
        return EXIT_INVALID

    # Produce reference golden output inside isolated run_dir using FFmpegAdapter
    golden_adapter = FFmpegAdapter(ffmpeg_path=ffmpeg)
    golden_job = golden_adapter.prepare(
        plan,
        workdir=run_dir / "golden_job",
        input_path=verified_inputs.input_paths[0],
        input_paths=verified_inputs.input_paths,
    )
    golden_spec = golden_adapter.build(golden_job)
    golden_out = golden_spec.expected_output_path
    proc = subprocess.run(
        list(golden_spec.argv),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=int(plan.timeout_s),
    )
    if proc.returncode == 0 and golden_spec.post_argv:
        proc = subprocess.run(
            list(golden_spec.post_argv),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=int(plan.timeout_s),
        )
    if proc.returncode != 0:
        _print_json(
            {
                "status": "ERROR",
                "code": "E_GOLDEN_EXECUTION_FAILED",
                "message": proc.stderr.decode("utf-8", errors="replace").strip(),
                "run_dir": str(run_dir),
            }
        )
        return EXIT_ERROR

    golden_outcome = handler.validate_output(
        plan,
        golden_out,
        source_manifest=manifest,
        work_dir=run_dir / "golden_validation",
    )
    mutation_summary = handler.evaluate_mutations(
        plan,
        golden_output_path=golden_out,
        work_dir=run_dir / "mutations",
        source_manifest=manifest,
    )

    overall_passed = (
        source_report.passed
        and golden_outcome.passed
        and mutation_summary.release_gate_passed
    )

    full_report = {
        "status": "PASS" if overall_passed else "FAIL",
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "case": plan.id,
        "scenario_kind": handler.kind,
        "plan_sha256": plan.sha256,
        "run_dir": str(run_dir),
        "source_validation": source_report.to_dict(),
        "golden_output_validation": golden_outcome.report_dict,
        "mutation_suite": mutation_summary.to_dict(),
    }
    report_path = run_dir / "verify_oracle_report.json"
    report_path.write_text(
        json.dumps(full_report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )

    _print_json(
        {
            "status": full_report["status"],
            "case": plan.id,
            "scenario_kind": handler.kind,
            "plan_sha256": plan.sha256,
            "source_passed": source_report.passed,
            "source_frames": getattr(source_report, "observed_frame_count", None),
            "golden_passed": golden_outcome.passed,
            "golden_frames": golden_outcome.report_dict.get("observed_frame_count"),
            "mutation_release_gate_passed": mutation_summary.release_gate_passed,
            "mutation_release_gate_status": mutation_summary.release_gate_status,
            "mutation_metrics": {
                "tp": mutation_summary.tp,
                "fn": mutation_summary.fn,
                "tn": mutation_summary.tn,
                "fp": mutation_summary.fp,
                "invalid_injection_count": mutation_summary.invalid_injection_count,
                "wrong_reason_count": mutation_summary.wrong_reason_count,
                "validator_crash_count": mutation_summary.validator_crash_count,
                "env_error_count": mutation_summary.env_error_count,
                "denominators": mutation_summary.denominators,
                "mutation_score": mutation_summary.mutation_score,
                "recall": mutation_summary.recall,
                "precision": mutation_summary.precision,
                "false_positive_rate": mutation_summary.false_positive_rate,
                "false_negative_rate": mutation_summary.false_negative_rate,
            },
            "report_path": str(report_path),
        }
    )
    return EXIT_PASS if overall_passed else EXIT_FAIL


def _status_to_exit_code(status: str) -> int:
    mapping = {
        "PASS": EXIT_PASS,
        "FAIL": EXIT_FAIL,
        "INVALID_RUN": EXIT_INVALID,
        "ERROR": EXIT_ERROR,
        "TIMEOUT": EXIT_ERROR,
        "UNSUPPORTED": EXIT_UNSUPPORTED,
    }
    return mapping.get(status, EXIT_ERROR)


def _cmd_run(args: argparse.Namespace) -> int:
    plan_path = Path(args.plan)
    if _is_paired_plan_file(plan_path):
        try:
            session = execute_paired_plan(
                paired_plan_path=plan_path,
                manifests_dir=Path(args.manifests_dir),
                runs_dir=Path(args.runs_dir),
                repo_root=REPO_ROOT,
            )
        except ContractValidationError as exc:
            _print_json(
                {
                    "status": "INVALID_PLAN",
                    "plan_path": str(plan_path),
                    "issues": [
                        {"code": i.code, "path": i.path, "message": i.message}
                        for i in exc.issues
                    ],
                }
            )
            return EXIT_INVALID
        except AdapterError as exc:
            _print_json({"status": "UNSUPPORTED", "code": exc.code, "message": exc.message})
            return EXIT_UNSUPPORTED

        any_fail = any(
            rec["baseline"]["status"] != "PASS" or rec["candidate"]["status"] != "PASS"
            for rec in session.pair_records
        )
        _print_json(
            {
                "plan_type": "paired",
                "session_id": session.session_id,
                "session_dir": str(session.session_dir),
                "paired_plan_id": session.paired_plan.id,
                "paired_plan_sha256": session.paired_plan.sha256,
                "warmup_runs": len(session.warmup_runs),
                "pairs": len(session.pair_records),
                "status": "FAIL" if any_fail else "PASS",
            }
        )
        return EXIT_FAIL if any_fail else EXIT_PASS

    if not args.engine:
        _print_json(
            {
                "status": "INVALID_PLAN",
                "code": "E_CLI_ENGINE_REQUIRED",
                "message": "--engine is required when running a single-scenario plan",
            }
        )
        return EXIT_INVALID

    try:
        plan = load_any_plan_file(plan_path)
    except ContractValidationError as exc:
        _print_json(
            {
                "status": "INVALID_PLAN",
                "plan_path": str(plan_path),
                "issues": [
                    {"code": i.code, "path": i.path, "message": i.message}
                    for i in exc.issues
                ],
            }
        )
        return EXIT_INVALID

    try:
        adapter = get_adapter(args.engine)
    except AdapterError as exc:
        _print_json({"status": "UNSUPPORTED", "code": exc.code, "message": exc.message})
        return EXIT_UNSUPPORTED

    cfg = RunConfig(
        instrumentation_mode=args.mode,
        cache_mode=args.cache_mode,
        seed=args.seed,
        attempt_id=args.attempt_id,
        parent_id=args.parent_id,
    )
    result = execute_run(
        plan=plan,
        adapter=adapter,
        manifests_dir=Path(args.manifests_dir),
        runs_dir=Path(args.runs_dir),
        config=cfg,
    )
    _print_json(
        {
            "run_id": result.run_id,
            "plan_id": result.plan_id,
            "plan_hash": result.plan_hash,
            "engine": result.engine_name,
            "status": result.status,
            "reason_code": result.reason_code,
            "reason": result.reason,
            "simulated": result.simulated,
            "export_ns": result.export_ns,
            "validation_ns": result.validation_ns,
            "run_dir": str(result.run_dir),
        }
    )
    return _status_to_exit_code(result.status)


def _locate_run_dir(runs_dir: Path, run_id: str) -> Path | None:
    candidate_direct = Path(run_id)
    if candidate_direct.is_dir() and (candidate_direct / "verdict.json").is_file():
        return candidate_direct.resolve()
    if not runs_dir.is_dir():
        return None
    for match in sorted(runs_dir.rglob(run_id)):
        if match.is_dir() and match.name == run_id:
            return match.resolve()
    return None


def _cmd_replay(args: argparse.Namespace) -> int:
    runs_dir = Path(args.runs_dir)
    orig_dir = _locate_run_dir(runs_dir, args.run_id)
    if orig_dir is None:
        _print_json(
            {
                "status": "INVALID_RUN",
                "code": "E_REPLAY_RUN_NOT_FOUND",
                "message": f"Run ID '{args.run_id}' was not found under {runs_dir}",
            }
        )
        return EXIT_INVALID

    engine_name = args.engine
    if not engine_name:
        verdict_path = orig_dir / "verdict.json"
        if verdict_path.is_file():
            try:
                engine_name = json.loads(verdict_path.read_text(encoding="utf-8")).get("engine_name")
            except json.JSONDecodeError:
                engine_name = None
    if not engine_name:
        _print_json(
            {
                "status": "INVALID_RUN",
                "code": "E_REPLAY_ENGINE_UNKNOWN",
                "message": "Could not determine engine_name from original verdict.json; pass --engine",
            }
        )
        return EXIT_INVALID

    try:
        adapter = get_adapter(engine_name)
    except AdapterError as exc:
        _print_json({"status": "UNSUPPORTED", "code": exc.code, "message": exc.message})
        return EXIT_UNSUPPORTED

    report = replay_run(
        original_run_dir=orig_dir,
        adapter=adapter,
        manifests_dir=Path(args.manifests_dir),
        runs_dir=runs_dir,
    )
    _print_json(report.to_dict())
    if not report.integrity_valid:
        return EXIT_INVALID
    if report.replay_result is None:
        return EXIT_ERROR
    return _status_to_exit_code(report.replay_result.status)


def _locate_latest_paired_session(runs_dir: Path, paired_plan_id: str) -> Path | None:
    parent = Path(runs_dir) / paired_plan_id
    if not parent.is_dir():
        return None
    candidates = [
        p for p in sorted(parent.iterdir()) if p.is_dir() and (p / "paired_session.json").is_file()
    ]
    return candidates[-1].resolve() if candidates else None


def _resolve_session_dir(args: argparse.Namespace) -> tuple[Path | None, dict[str, Any] | None]:
    if args.session:
        sdir = Path(args.session).resolve()
        if (sdir / "paired_session.json").is_file():
            return sdir, None
        return None, {
            "status": "INVALID_RUN",
            "code": "E_SESSION_NOT_FOUND",
            "message": f"paired_session.json not found in {sdir}",
        }

    if not args.plan:
        return None, {
            "status": "INVALID_PLAN",
            "code": "E_CLI_PLAN_OR_SESSION_REQUIRED",
            "message": "Provide --plan or --session",
        }
    try:
        pplan = validate_paired_plan_file(Path(args.plan), repo_root=REPO_ROOT)
    except ContractValidationError as exc:
        return None, {
            "status": "INVALID_PLAN",
            "issues": [
                {"code": i.code, "path": i.path, "message": i.message} for i in exc.issues
            ],
        }
    sdir = _locate_latest_paired_session(Path(args.runs_dir), pplan.id)
    if sdir is None:
        return None, {
            "status": "INVALID_RUN",
            "code": "E_SESSION_NOT_FOUND",
            "message": f"No paired session found for plan '{pplan.id}' under {args.runs_dir}",
        }
    return sdir, None


def _cmd_compare(args: argparse.Namespace) -> int:
    sdir, err = _resolve_session_dir(args)
    if err is not None or sdir is None:
        _print_json(err or {"status": "INVALID_RUN", "code": "E_SESSION_NOT_FOUND"})
        return EXIT_INVALID

    comparison = compare_paired_session(sdir)
    _print_json(comparison)
    verdict = comparison["statistical_comparison"]["verdict"]
    if verdict == "INVALID":
        return EXIT_INVALID
    return EXIT_PASS


def _cmd_report(args: argparse.Namespace) -> int:
    sdir, err = _resolve_session_dir(args)
    if err is not None or sdir is None:
        _print_json(err or {"status": "INVALID_RUN", "code": "E_SESSION_NOT_FOUND"})
        return EXIT_INVALID

    comp_path = sdir / "comparison.json"
    if comp_path.is_file():
        comparison = json.loads(comp_path.read_text(encoding="utf-8"))
    else:
        comparison = compare_paired_session(sdir)

    ext = "html" if args.format == "html" else "md"
    out_path = Path(args.output).resolve() if args.output else (sdir / f"report.{ext}").resolve()

    if args.format == "html":
        html_text = render_html_report(comparison, output_path=out_path)
        mismatches = verify_rendered_report_matches_json(comparison, html_text)
        if mismatches:
            _print_json(
                {
                    "status": "FAIL",
                    "code": "E_REPORT_MISMATCH",
                    "mismatches": mismatches,
                }
            )
            return EXIT_FAIL
    else:
        render_markdown_report(comparison, output_path=out_path)

    _print_json(
        {
            "status": "OK",
            "format": args.format,
            "session_id": comparison["session_id"],
            "verdict": comparison["statistical_comparison"]["verdict"],
            "report_path": str(out_path),
            "source_comparison_json": str(comp_path),
        }
    )
    return EXIT_PASS


def _cmd_challenge_list(_args: argparse.Namespace) -> int:
    _print_json({"status": "OK", "families": list_challenge_families()})
    return EXIT_PASS


def _cmd_challenge_generate(args: argparse.Namespace) -> int:
    try:
        bundle = generate_challenge(args.family, seed=args.seed, count=args.count)
    except ChallengeError as exc:
        _print_json({"status": "INVALID_PLAN", "code": exc.code, "message": exc.message})
        return EXIT_INVALID
    meta = save_challenge_bundle(bundle, Path(args.out_dir))
    _print_json({"status": "OK", **meta})
    return EXIT_PASS


def _cmd_challenge_run(args: argparse.Namespace) -> int:
    runs_root = Path(args.runs_dir)
    runs_root.mkdir(parents=True, exist_ok=True)
    work_dir = (
        Path(args.work_dir).resolve()
        if args.work_dir
        else Path(
            tempfile.mkdtemp(prefix=f"challenge-{args.family.upper()}-{args.seed}-", dir=runs_root)
        ).resolve()
    )
    try:
        summary = run_random_challenge(
            family=args.family,
            seed=args.seed,
            count=args.count,
            engine_name=args.engine,
            work_dir=work_dir,
            instrumentation_mode=args.mode,
            cache_mode=args.cache_mode,
        )
    except ChallengeError as exc:
        _print_json({"status": "INVALID_PLAN", "code": exc.code, "message": exc.message})
        return EXIT_INVALID
    except AdapterError as exc:
        _print_json({"status": "UNSUPPORTED", "code": exc.code, "message": exc.message})
        return EXIT_UNSUPPORTED

    _print_json(summary)
    return EXIT_PASS if summary["status"] == "PASS" else EXIT_FAIL


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="veb",
        description="Video Engine Benchmark (VEB) CLI — T01-T04 verification harness",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_doc = sub.add_parser("doctor", help="Check Python, FFmpeg, FFV1, and FFprobe environment")
    p_doc.set_defaults(func=_cmd_doctor)

    p_plan = sub.add_parser("plan", help="Plan contract operations")
    plan_sub = p_plan.add_subparsers(dest="plan_cmd", required=True)
    p_pv = plan_sub.add_parser("validate", help="Validate a scenario plan JSON file")
    p_pv.add_argument("plan_path", help="Path to scenario plan JSON")
    p_pv.add_argument("--manifests-dir", default=None, help="Optional manifests directory to verify fixture assets")
    p_pv.set_defaults(func=_cmd_plan_validate)

    p_fix = sub.add_parser("fixtures", help="Synthetic fixture operations")
    fix_sub = p_fix.add_subparsers(dest="fixtures_cmd", required=True)
    p_fb = fix_sub.add_parser("build", help="Build and round-trip verify synthetic fixture for a case")
    p_fb.add_argument("--case", required=True, help="Scenario case ID (e.g. B02)")
    p_fb.add_argument("--plans-dir", default=str(REPO_ROOT / "plans"))
    p_fb.add_argument("--output-dir", default=str(REPO_ROOT / "fixtures_cache"))
    p_fb.add_argument("--manifests-dir", default=str(REPO_ROOT / "manifests"))
    p_fb.set_defaults(func=_cmd_fixtures_build)

    p_vo = sub.add_parser("verify-oracle", help="Run source/output oracle validation and T04 mutation suite")
    p_vo.add_argument("--case", required=True, help="Scenario case ID (e.g. B02)")
    p_vo.add_argument("--plans-dir", default=str(REPO_ROOT / "plans"))
    p_vo.add_argument("--output-dir", default=str(REPO_ROOT / "fixtures_cache"))
    p_vo.add_argument("--manifests-dir", default=str(REPO_ROOT / "manifests"))
    p_vo.add_argument("--runs-dir", default=str(REPO_ROOT / "runs"))
    p_vo.set_defaults(func=_cmd_verify_oracle)

    p_run = sub.add_parser("run", help="Execute a single isolated run or a paired AB/BA comparison plan")
    p_run.add_argument("--plan", required=True, help="Path to scenario or paired plan JSON")
    p_run.add_argument("--engine", default=None, help="Candidate engine adapter name (required for single scenario plan)")
    p_run.add_argument("--mode", choices=("bare", "profiled"), default="bare", help="Instrumentation mode")
    p_run.add_argument("--cache-mode", choices=("cold", "warm", "reused", "edited"), default="cold")
    p_run.add_argument("--seed", type=int, default=0)
    p_run.add_argument("--attempt-id", type=int, default=1)
    p_run.add_argument("--parent-id", default=None)
    p_run.add_argument("--manifests-dir", default=str(REPO_ROOT / "manifests"))
    p_run.add_argument("--runs-dir", default=str(REPO_ROOT / "runs"))
    p_run.set_defaults(func=_cmd_run)

    p_cmp = sub.add_parser("compare", help="Run T09 statistical comparison on a paired session")
    p_cmp.add_argument("--plan", default=None, help="Path to paired plan JSON (uses latest session)")
    p_cmp.add_argument("--session", default=None, help="Explicit paired session directory")
    p_cmp.add_argument("--runs-dir", default=str(REPO_ROOT / "runs"))
    p_cmp.set_defaults(func=_cmd_compare)

    p_rep_out = sub.add_parser("report", help="Render static HTML or Markdown report from comparison.json")
    p_rep_out.add_argument("--plan", default=None, help="Path to paired plan JSON (uses latest session)")
    p_rep_out.add_argument("--session", default=None, help="Explicit paired session directory")
    p_rep_out.add_argument("--format", choices=("html", "markdown"), default="html")
    p_rep_out.add_argument("--output", default=None, help="Optional output file path")
    p_rep_out.add_argument("--runs-dir", default=str(REPO_ROOT / "runs"))
    p_rep_out.set_defaults(func=_cmd_report)

    p_rep = sub.add_parser("replay", help="Verify sealed evidence read-only and replay under a new run_id")
    p_rep.add_argument("--run-id", required=True, help="Original run_id (or path to original run_dir)")
    p_rep.add_argument("--engine", default=None, help="Optional engine override (defaults to original verdict)")
    p_rep.add_argument("--manifests-dir", default=str(REPO_ROOT / "manifests"))
    p_rep.add_argument("--runs-dir", default=str(REPO_ROOT / "runs"))
    p_rep.set_defaults(func=_cmd_replay)

    p_ch = sub.add_parser("challenge", help="T12 deterministic random challenge generator and runner")
    ch_sub = p_ch.add_subparsers(dest="challenge_cmd", required=True)

    p_ch_list = ch_sub.add_parser("list", help="List registered random challenge scenario families")
    p_ch_list.set_defaults(func=_cmd_challenge_list)

    p_ch_gen = ch_sub.add_parser("generate", help="Generate deterministic random scenario plan files")
    p_ch_gen.add_argument("--family", required=True, help="Challenge family (e.g. B02_CFR, B02_VFR)")
    p_ch_gen.add_argument("--seed", type=int, required=True, help="Deterministic PRNG seed")
    p_ch_gen.add_argument("--count", type=int, default=3)
    p_ch_gen.add_argument("--out-dir", required=True, help="Output directory for generated plans")
    p_ch_gen.set_defaults(func=_cmd_challenge_generate)

    p_ch_run = ch_sub.add_parser("run", help="Generate and execute fresh random challenges end-to-end")
    p_ch_run.add_argument("--family", required=True, help="Challenge family (e.g. B02_CFR, B02_VFR)")
    p_ch_run.add_argument("--seed", type=int, required=True, help="Deterministic PRNG seed")
    p_ch_run.add_argument("--count", type=int, default=3)
    p_ch_run.add_argument("--engine", required=True, help="Candidate engine adapter name (e.g. ffmpeg)")
    p_ch_run.add_argument("--mode", choices=("bare", "profiled"), default="bare")
    p_ch_run.add_argument("--cache-mode", choices=("cold", "warm", "reused", "edited"), default="cold")
    p_ch_run.add_argument("--work-dir", default=None)
    p_ch_run.add_argument("--runs-dir", default=str(REPO_ROOT / "runs"))
    p_ch_run.set_defaults(func=_cmd_challenge_run)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())

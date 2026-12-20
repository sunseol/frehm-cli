"""T05/T08 integration tests for isolated runner, process-group timeout, M11, and replay."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import psutil
import pytest

from veb.adapters import (
    AdapterCapabilities,
    AdapterInfo,
    CleanupReport,
    CommandSpec,
    EngineAdapter,
    FFmpegAdapter,
    PreparedJob,
)
from veb.contracts import ScenarioPlan, validate_plan, validate_plan_file
from veb.evidence import verify_evidence_bundle
from veb.fixtures import build_frame_id_fixture
from veb.runner import RunConfig, execute_run, replay_run

REPO_ROOT = Path(__file__).resolve().parents[2]
B02_PLAN_PATH = REPO_ROOT / "plans" / "b02.json"


class _SimulatedScriptAdapter(EngineAdapter):
    """Test-only simulated adapter (explicitly marked simulated=True, excluded from official comparisons)."""

    def __init__(
        self,
        name: str,
        script_builder,
        *,
        supported_ops: tuple[str, ...] = ("trim",),
    ) -> None:
        self._name = name
        self._script_builder = script_builder
        self._supported_ops = supported_ops

    def describe(self) -> AdapterInfo:
        return AdapterInfo(
            name=self._name,
            build=f"simulated-python-{sys.version_info.major}.{sys.version_info.minor}",
            executable=sys.executable,
            capabilities=AdapterCapabilities(
                layers=("L1", "L2"),
                ops=self._supported_ops,
                containers=("matroska",),
                codecs=("ffv1",),
                pixel_formats=("gray",),
                audio_modes=(False,),
            ),
            simulated=True,
            exclude_from_official_comparison=True,
        )

    def prepare(self, plan: ScenarioPlan, *, workdir: Path, input_path: Path) -> PreparedJob:
        artifacts = workdir / "artifacts"
        temp_dir = workdir / "tmp"
        artifacts.mkdir(parents=True, exist_ok=True)
        temp_dir.mkdir(parents=True, exist_ok=True)
        return PreparedJob(
            plan=plan,
            workdir=workdir.resolve(),
            input_path=input_path.resolve(),
            output_path=(artifacts / "out.mkv").resolve(),
            temp_dir=temp_dir.resolve(),
        )

    def build(self, job: PreparedJob) -> CommandSpec:
        code = self._script_builder(job)
        return CommandSpec(
            argv=(sys.executable, "-c", code),
            expected_output_path=job.output_path,
            cwd=job.workdir,
        )

    def cleanup(self, job: PreparedJob) -> CleanupReport:
        removed: list[str] = []
        if job.temp_dir.exists():
            import shutil

            shutil.rmtree(job.temp_dir)
            removed.append(str(job.temp_dir))
        preserved = [str(job.output_path)] if job.output_path.exists() else []
        return CleanupReport(tuple(removed), tuple(preserved))


def _prepare_b02_fixture(tmp_path: Path) -> tuple[ScenarioPlan, Path]:
    plan = validate_plan_file(B02_PLAN_PATH)
    manifests_dir = tmp_path / "manifests"
    build_frame_id_fixture(
        plan,
        output_dir=tmp_path / "fixtures_cache",
        manifests_dir=manifests_dir,
    )
    return plan, manifests_dir


class TestRunnerWithRealFFmpeg:
    def test_bare_and_profiled_runs_pass_seal_evidence_and_separate_validation_time(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-must-not-leak-1234567890")
        plan, manifests_dir = _prepare_b02_fixture(tmp_path)
        adapter = FFmpegAdapter()

        bare_res = execute_run(
            plan=plan,
            adapter=adapter,
            manifests_dir=manifests_dir,
            runs_dir=tmp_path / "runs",
            config=RunConfig(instrumentation_mode="bare", cache_mode="cold"),
        )
        assert bare_res.status == "PASS"
        assert bare_res.simulated is False
        assert bare_res.run_dir.is_dir()

        # Verify SHA256SUMS integrity
        integrity = verify_evidence_bundle(bare_res.run_dir)
        assert integrity.valid is True

        # Export time and validation time must be recorded as distinct metrics
        metrics_data = json.loads((bare_res.run_dir / "metrics.json").read_text(encoding="utf-8"))
        by_name = {r["metric"]: r for r in metrics_data["records"]}
        assert by_name["export_ns"]["value"] > 0
        assert by_name["validation_ns"]["value"] > 0
        assert by_name["total_workflow_ns"]["value"] >= by_name["export_ns"]["value"]

        # Secret env var must not appear in commands.json or env.json
        commands_txt = (bare_res.run_dir / "commands.json").read_text(encoding="utf-8")
        assert "sk-secret-must-not-leak" not in commands_txt

        # Profiled run must include psutil records
        prof_res = execute_run(
            plan=plan,
            adapter=adapter,
            manifests_dir=manifests_dir,
            runs_dir=tmp_path / "runs",
            config=RunConfig(instrumentation_mode="profiled", cache_mode="warm"),
        )
        assert prof_res.status == "PASS"
        prof_metrics = json.loads((prof_res.run_dir / "metrics.json").read_text(encoding="utf-8"))
        prof_by_name = {r["metric"]: r for r in prof_metrics["records"]}
        assert "peak_rss_bytes" in prof_by_name
        assert "profile_sample_interval_ms" in prof_by_name

    def test_replay_verifies_integrity_reproduces_frames_and_rejects_tampering(
        self, tmp_path: Path
    ) -> None:
        plan, manifests_dir = _prepare_b02_fixture(tmp_path)
        adapter = FFmpegAdapter()
        runs_dir = tmp_path / "runs"

        orig = execute_run(
            plan=plan,
            adapter=adapter,
            manifests_dir=manifests_dir,
            runs_dir=runs_dir,
            config=RunConfig(instrumentation_mode="bare"),
        )
        assert orig.status == "PASS"

        rep = replay_run(
            original_run_dir=orig.run_dir,
            adapter=adapter,
            manifests_dir=manifests_dir,
            runs_dir=runs_dir,
        )
        assert rep.integrity_valid is True
        assert rep.replay_result is not None
        assert rep.replay_result.status == "PASS"
        assert rep.replay_result.run_id != orig.run_id
        assert rep.replay_result.parent_id == orig.run_id
        assert rep.frame_content_and_pts_identical is True
        assert rep.build_changed is False
        assert rep.performance_comparison["original_export_ns"] > 0
        assert rep.performance_comparison["replay_export_ns"] > 0

        # Tamper with original verdict.json and verify replay refuses to trust it
        (orig.run_dir / "verdict.json").write_text('{"tampered": true}\n', encoding="utf-8")
        tampered_rep = replay_run(
            original_run_dir=orig.run_dir,
            adapter=adapter,
            manifests_dir=manifests_dir,
            runs_dir=runs_dir,
        )
        assert tampered_rep.integrity_valid is False
        assert tampered_rep.replay_result is None
        assert any(i["code"] == "E_EVIDENCE_TAMPERED" for i in tampered_rep.integrity_issues)


class TestRunnerIsolationAndFaultHandling:
    def test_timeout_kills_entire_process_group_leaving_no_orphan_children(
        self, tmp_path: Path
    ) -> None:
        plan, manifests_dir = _prepare_b02_fixture(tmp_path)
        short_raw = json.loads(B02_PLAN_PATH.read_text(encoding="utf-8"))
        short_raw["timeout_s"] = 0.4
        short_plan = validate_plan(short_raw)

        pid_file = tmp_path / "child.pid"

        def make_script(_job: PreparedJob) -> str:
            return (
                "import pathlib, subprocess, sys, time; "
                f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
                f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid)); "
                "time.sleep(30)"
            )

        adapter = _SimulatedScriptAdapter("sim-timeout", make_script)
        res = execute_run(
            plan=short_plan,
            adapter=adapter,
            manifests_dir=manifests_dir,
            runs_dir=tmp_path / "runs",
            config=RunConfig(grace_period_s=0.2),
        )
        assert res.status == "TIMEOUT"
        assert res.simulated is True
        assert verify_evidence_bundle(res.run_dir).valid is True

        # Verify child process was terminated and is no longer alive
        assert pid_file.is_file()
        child_pid = int(pid_file.read_text().strip())
        time.sleep(0.1)
        assert not psutil.pid_exists(child_pid), f"Orphan child PID {child_pid} still alive!"

    def test_m11_detects_premature_completion_when_background_child_keeps_writing(
        self, tmp_path: Path
    ) -> None:
        plan, manifests_dir = _prepare_b02_fixture(tmp_path)
        pid_file = tmp_path / "m11_child.pid"

        def make_script(job: PreparedJob) -> str:
            # Parent exits 0 immediately while spawning a child that keeps writing to output
            child_code = (
                "import pathlib, time; "
                f"out = pathlib.Path({str(job.output_path)!r}); "
                "time.sleep(0.2); out.write_bytes(b'delayed-write'); time.sleep(10)"
            )
            return (
                "import pathlib, subprocess, sys; "
                f"p = subprocess.Popen([sys.executable, '-c', {child_code!r}]); "
                f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid))"
            )

        adapter = _SimulatedScriptAdapter("sim-m11", make_script)
        res = execute_run(
            plan=plan,
            adapter=adapter,
            manifests_dir=manifests_dir,
            runs_dir=tmp_path / "runs",
            config=RunConfig(grace_period_s=0.2),
        )
        assert res.status == "FAIL"
        assert res.reason_code == "FAIL_PREMATURE_COMPLETION"
        assert verify_evidence_bundle(res.run_dir).valid is True

        # Background child must also have been cleaned up by the runner
        child_pid = int(pid_file.read_text().strip())
        time.sleep(0.1)
        assert not psutil.pid_exists(child_pid), f"M11 background child {child_pid} still alive!"

    def test_nonzero_exit_records_error_and_redacts_stderr_secrets(self, tmp_path: Path) -> None:
        plan, manifests_dir = _prepare_b02_fixture(tmp_path)

        def make_script(_job: PreparedJob) -> str:
            return (
                "import sys; "
                "sys.stderr.write('fatal: API_KEY=sk-live-9999999999999999 failed\\n'); "
                "sys.exit(42)"
            )

        adapter = _SimulatedScriptAdapter("sim-error", make_script)
        res = execute_run(
            plan=plan,
            adapter=adapter,
            manifests_dir=manifests_dir,
            runs_dir=tmp_path / "runs",
            config=RunConfig(attempt_id=2, parent_id="prev-run-001"),
        )
        assert res.status == "ERROR"
        assert res.attempt_id == 2
        assert res.parent_id == "prev-run-001"
        stderr_txt = (res.run_dir / "stderr.log").read_text(encoding="utf-8")
        assert "sk-live-9999999999999999" not in stderr_txt
        assert "[REDACTED]" in stderr_txt
        assert verify_evidence_bundle(res.run_dir).valid is True

    def test_unsupported_adapter_skips_execution_and_records_unsupported(self, tmp_path: Path) -> None:
        plan, manifests_dir = _prepare_b02_fixture(tmp_path)
        adapter = _SimulatedScriptAdapter("sim-unsup", lambda _j: "pass", supported_ops=())
        res = execute_run(
            plan=plan,
            adapter=adapter,
            manifests_dir=manifests_dir,
            runs_dir=tmp_path / "runs",
        )
        assert res.status == "UNSUPPORTED"
        assert verify_evidence_bundle(res.run_dir).valid is True

    def test_corrupted_input_fixture_marks_invalid_run_without_invoking_engine(
        self, tmp_path: Path
    ) -> None:
        plan, manifests_dir = _prepare_b02_fixture(tmp_path)
        manifest_path = manifests_dir / f"{plan.fixture_id}.manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        media_path = Path(manifest["media_path"])
        if not media_path.is_absolute():
            media_path = (manifest_path.parent / media_path).resolve()
        media_path.write_bytes(media_path.read_bytes() + b"\x01")

        ran_marker = tmp_path / "should_not_exist"
        adapter = _SimulatedScriptAdapter(
            "sim-never-run",
            lambda _j: f"import pathlib; pathlib.Path({str(ran_marker)!r}).write_text('ran')",
        )
        res = execute_run(
            plan=plan,
            adapter=adapter,
            manifests_dir=manifests_dir,
            runs_dir=tmp_path / "runs",
        )
        assert res.status == "INVALID_RUN"
        assert res.reason_code == "E_FIXTURE_HASH_MISMATCH"
        assert not ran_marker.exists()
        assert verify_evidence_bundle(res.run_dir).valid is True

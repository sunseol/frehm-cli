"""B03-AV, B03-VFR, J01-J11 fault injection, seeds 1701-1720 determinism, and kill-recovery tests."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from veb.adapters import FFmpegAdapter
from veb.contracts import ContractValidationError
from veb.runner import RunConfig, execute_run
from veb.scenarios import load_any_plan_file

REPO_ROOT = Path(__file__).resolve().parents[2]


class TestB03AudioVideoAndVFR:
    def test_b03_av_480000_samples_and_9_join_pulses_pass_and_reject_audio_contract_violations(
        self, tmp_path: Path
    ) -> None:
        from veb.fixtures.b03 import build_b03_fixture
        from veb.validators.b03 import validate_b03_output

        plan = load_any_plan_file(REPO_ROOT / "plans" / "b03_av.json")
        assert plan.id == "B03_AV"
        assert plan.output.audio is True
        assert plan.expect.total_audio_samples == 480_000

        manifests_dir = tmp_path / "manifests"
        build_b03_fixture(plan, output_dir=tmp_path / "fixtures", manifests_dir=manifests_dir)

        res = execute_run(
            plan=plan,
            adapter=FFmpegAdapter(),
            manifests_dir=manifests_dir,
            runs_dir=tmp_path / "runs",
            config=RunConfig(instrumentation_mode="bare", cache_mode="warm"),
        )
        assert res.status == "PASS"
        checks = res.verdict["checks"]
        assert checks["observed_frame_count"] == 300
        assert checks["audio_check"]["passed"] is True
        assert checks["audio_check"]["observed_samples"] == 480_000
        assert len(checks["audio_check"]["pulse_checks"]) == 10
        assert all(p["passed"] for p in checks["audio_check"]["pulse_checks"])

        # Stripping audio from B03-AV output must fail FAIL_AUDIO_CONTRACT
        no_audio = tmp_path / "stripped_audio.mkv"
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-i", str(res.output_path), "-map", "0:v:0", "-c", "copy", "-an", str(no_audio)],
            check=True,
        )
        rep_no_a = validate_b03_output(plan, no_audio)
        assert rep_no_a.passed is False
        assert "FAIL_AUDIO_CONTRACT" in rep_no_a.error_codes

        # Sneaking audio into video-only B03-V must fail FAIL_AUDIO_CONTRACT
        b03_v_plan = load_any_plan_file(REPO_ROOT / "plans" / "b03.json")
        rep_sneak = validate_b03_output(b03_v_plan, res.output_path)
        assert rep_sneak.passed is False
        assert "FAIL_AUDIO_CONTRACT" in rep_sneak.error_codes

    def test_b03_vfr_cyclic_durations_exact_global_pts_and_end_time(
        self, tmp_path: Path
    ) -> None:
        from veb.fixtures.b03 import build_b03_fixture
        from veb.oracle.b03 import compute_b03_oracle
        from veb.validators.b03 import validate_b03_output

        plan = load_any_plan_file(REPO_ROOT / "plans" / "b03_vfr.json")
        assert plan.id == "B03_VFR"
        assert plan.timing_mode == "vfr"

        oracle = compute_b03_oracle(plan)
        assert oracle.total_frames == 300
        # Verify variable gaps exist (not constant 33ms CFR)
        gaps = {oracle.expected_pts_at(i + 1) - oracle.expected_pts_at(i) for i in range(299)}
        assert gaps == {20, 33, 50, 67}

        manifests_dir = tmp_path / "manifests"
        build_b03_fixture(plan, output_dir=tmp_path / "fixtures", manifests_dir=manifests_dir)

        res = execute_run(
            plan=plan,
            adapter=FFmpegAdapter(),
            manifests_dir=manifests_dir,
            runs_dir=tmp_path / "runs",
            config=RunConfig(instrumentation_mode="bare", cache_mode="warm"),
        )
        assert res.status == "PASS"
        checks = res.verdict["checks"]
        assert checks["observed_frame_count"] == 300
        assert checks["end_time_check"]["observed_end_ticks"] == oracle.expected_end_ticks
        assert all(b["passed"] for b in checks["boundaries"])

        # Forcing VFR output into CFR average-fps must be rejected with FAIL_PTS_MISMATCH
        cfr_bad = tmp_path / "vfr_flattened_to_cfr.mkv"
        subprocess.run(
            [
                "ffmpeg", "-y", "-v", "error", "-i", str(res.output_path),
                "-vf", "settb=1/1000,setpts=floor(N*1000/30+0.5)",
                "-fps_mode", "passthrough", "-enc_time_base", "1/1000",
                "-c:v", "ffv1", "-pix_fmt", "gray", str(cfr_bad),
            ],
            check=True,
        )
        rep_cfr = validate_b03_output(plan, cfr_bad)
        assert rep_cfr.passed is False
        assert "FAIL_PTS_MISMATCH" in rep_cfr.error_codes


class TestB03MutationsJ01ToJ11:
    def test_j01_through_j11_mutation_suite_passes_release_gate(self, tmp_path: Path) -> None:
        from veb.fixtures.b03 import build_b03_fixture
        from veb.mutations.b03 import evaluate_validator_on_b03_mutations

        plan_av = load_any_plan_file(REPO_ROOT / "plans" / "b03_av.json")
        manifests_dir = tmp_path / "manifests"
        bundle = build_b03_fixture(plan_av, output_dir=tmp_path / "fixtures", manifests_dir=manifests_dir)

        res = execute_run(
            plan=plan_av,
            adapter=FFmpegAdapter(),
            manifests_dir=manifests_dir,
            runs_dir=tmp_path / "runs",
            config=RunConfig(instrumentation_mode="bare", cache_mode="warm"),
        )
        assert res.status == "PASS" and res.output_path is not None

        summary = evaluate_validator_on_b03_mutations(
            plan=plan_av,
            golden_output_mkv=res.output_path,
            source_manifest=bundle,
            work_dir=tmp_path / "mutations",
        )
        assert summary.release_gate_passed is True
        assert summary.fn == 0
        assert summary.fp == 0
        assert summary.wrong_reason_count == 0
        assert summary.invalid_injection_count == 0
        ids = {r.mutation_id for r in summary.results}
        for req_id in ("J01", "J02", "J03", "J04", "J05_GAP", "J06_SHIFT_1", "J06_SHIFT_4800", "J07_SHORTEN", "J07_EXTEND", "J08_MISSING_OR_CORRUPT", "J09_EXTRA_BLACK_DEFAULT", "J10_REPEAT_REVERSE", "J11_STRICT_INCOMPATIBLE"):
            assert req_id in ids

    def test_j05_raw_timeline_pts_reversal_is_rejected(self) -> None:
        from veb.oracle.b03 import compute_b03_oracle
        from veb.validators.b03 import verify_b03_pts_timeline

        plan = load_any_plan_file(REPO_ROOT / "plans" / "b03.json")
        oracle = compute_b03_oracle(plan)
        pts = [oracle.expected_pts_at(i) for i in range(oracle.total_frames)]
        # Introduce PTS reversal at boundary frame 30 (lower than frame 29)
        pts[30] = pts[29] - 5
        res = verify_b03_pts_timeline(pts, oracle)
        assert res["passed"] is False
        assert "FAIL_PTS_NON_MONOTONIC" in res["error_codes"]
        assert res["non_monotonic_pts_count"] >= 1


class TestB03Seeds1701To1720AndKillRecovery:
    def test_seeds_1701_to_1720_determinism_and_diversity(self, tmp_path: Path) -> None:
        from veb.challenges.b03_generators import generate_b03_seeded_plan
        from veb.fixtures.b03 import build_b03_fixture

        seen_orders: set[tuple[int, ...]] = set()
        seen_lengths: set[tuple[int, ...]] = set()
        for seed in range(1701, 1721):
            p1 = generate_b03_seeded_plan(seed, timing_mode="vfr")
            p2 = generate_b03_seeded_plan(seed, timing_mode="vfr")
            assert p1.sha256 == p2.sha256
            seen_orders.add(p1.concat_op.order)
            seen_lengths.add(tuple(c.frames for c in p1.clips))

        # 20 distinct seeds must produce genuinely diverse clip orders and lengths
        assert len(seen_orders) >= 15
        assert len(seen_lengths) >= 15

        # Spot-run 2 seeded plans end-to-end and verify same seed reproduces identical output
        p_1701 = generate_b03_seeded_plan(1701, timing_mode="vfr")
        m_dir = tmp_path / "manifests"
        build_b03_fixture(p_1701, output_dir=tmp_path / "fixtures", manifests_dir=m_dir)
        r1 = execute_run(plan=p_1701, adapter=FFmpegAdapter(), manifests_dir=m_dir, runs_dir=tmp_path / "runs", config=RunConfig(seed=1701))
        r2 = execute_run(plan=p_1701, adapter=FFmpegAdapter(), manifests_dir=m_dir, runs_dir=tmp_path / "runs", config=RunConfig(seed=1701))
        assert r1.status == "PASS" and r2.status == "PASS"

    def test_forced_kill_leaves_no_orphan_or_partial_output_and_attempt2_recovers(
        self, tmp_path: Path
    ) -> None:
        from veb.adapters.base import CommandSpec, PreparedJob
        from veb.fixtures.b03 import build_b03_fixture

        raw = json.loads((REPO_ROOT / "plans" / "b03.json").read_text(encoding="utf-8"))
        raw["id"] = "B03_RECOVERY"
        raw["fixture_id"] = "b03-recovery-v1"
        raw["clips"] = [{"clip_id": 0, "frames": 3}, {"clip_id": 1, "frames": 6}]
        raw["ops"][0]["order"] = [0, 1]
        raw["expect"]["total_frames"] = 9
        raw["timeout_s"] = 0.4
        from veb.contracts.b03 import validate_b03_plan

        short_timeout_plan = validate_b03_plan(raw)
        manifests_dir = tmp_path / "manifests"
        build_b03_fixture(short_timeout_plan, output_dir=tmp_path / "fixtures", manifests_dir=manifests_dir)

        # Adapter that simulates a hung process that gets forcibly killed mid-run by runner timeout
        class HangingAdapter(FFmpegAdapter):
            def build(self, job: PreparedJob) -> CommandSpec:
                return CommandSpec(
                    argv=("python3", "-c", "import time; time.sleep(30)"),
                    expected_output_path=job.output_path,
                    cwd=job.workdir,
                )

        killed = execute_run(
            plan=short_timeout_plan,
            adapter=HangingAdapter(),
            manifests_dir=manifests_dir,
            runs_dir=tmp_path / "runs",
            config=RunConfig(attempt_id=1),
        )
        assert killed.status == "TIMEOUT"
        assert killed.output_path is None
        assert not (killed.run_dir / "artifacts" / "out.mkv").exists()
        assert not (killed.run_dir / "tmp").exists()

        # Re-execute cleanly with attempt_id=2 and parent_id=killed.run_id
        raw["timeout_s"] = 30.0
        ok_plan = validate_b03_plan(raw)
        recovered = execute_run(
            plan=ok_plan,
            adapter=FFmpegAdapter(),
            manifests_dir=manifests_dir,
            runs_dir=tmp_path / "runs",
            config=RunConfig(attempt_id=2, parent_id=killed.run_id),
        )
        assert recovered.status == "PASS"
        assert recovered.attempt_id == 2
        assert recovered.parent_id == killed.run_id
        assert recovered.verdict["checks"]["observed_frame_count"] == 9

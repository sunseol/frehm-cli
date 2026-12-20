"""Regression tests for 31e113e independent re-audit findings on B10, B11, B12 validators and B12 live-step ordering.

All tests operate strictly on temporary copies so original submitted evidence remains untouched.
"""

from __future__ import annotations

import copy
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from veb.contracts.b10 import load_b10_plan_file
from veb.contracts.b11 import load_b11_plan_file
from veb.contracts.b12 import load_b12_plan_file
from veb.scenarios.b10 import execute_b10_stability
from veb.scenarios.b11 import execute_b11_kill_recovery
from veb.scenarios.b12 import execute_b12_replay
from veb.validators.b10 import validate_b10_report
from veb.validators.b11 import validate_b11_report
from veb.validators.b12 import validate_b12_output

REPO_ROOT = Path(__file__).resolve().parents[2]
B10_PLAN_PATH = REPO_ROOT / "plans" / "b10.json"
B11_PLAN_PATH = REPO_ROOT / "plans" / "b11.json"
B12_PLAN_PATH = REPO_ROOT / "plans" / "b12.json"

# Optional real submitted evidence directory (read-only; copied into tmp_path when present)
SUBMITTED_EV_ROOT = Path(
    os.environ.get(
        "FREHM_SUBMITTED_EV_ROOT",
        str(REPO_ROOT / "runs" / "evidence_b05_to_b12"),
    )
)


def _write_mutated(base: dict[str, Any], path: Path) -> Path:
    path.write_text(json.dumps(base, indent=2, ensure_ascii=False), encoding="utf-8")
    return path


@pytest.fixture(scope="module")
def clean_b12_bundle(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    """Return read-only clean (summary_path, video_path): use copy of real live submission if present, else fresh replay."""
    d = tmp_path_factory.mktemp("b12_clean_copy")
    live_sum = SUBMITTED_EV_ROOT / "b12" / "agent_live_session" / "b12_live_summary.json"
    live_mp4 = SUBMITTED_EV_ROOT / "b12" / "agent_live_session" / "b12_live_final.mp4"
    if live_sum.is_file() and live_mp4.is_file():
        s_copy = d / "b12_live_summary.json"
        v_copy = d / "b12_live_final.mp4"
        shutil.copy2(live_sum, s_copy)
        shutil.copy2(live_mp4, v_copy)
        return s_copy, v_copy
    plan = load_b12_plan_file(B12_PLAN_PATH)
    return execute_b12_replay(plan, work_dir=d / "exec")


@pytest.fixture(scope="module")
def clean_b10_summary(tmp_path_factory: pytest.TempPathFactory) -> Path:
    d = tmp_path_factory.mktemp("b10_clean_copy")
    run_meta = SUBMITTED_EV_ROOT / "b10" / "run_b10_profiled.json"
    if run_meta.is_file():
        run_dir = Path(json.loads(run_meta.read_text(encoding="utf-8"))["run_dir"])
        orig = run_dir / "artifacts" / "b10_exec" / "b10_summary.json"
        if orig.is_file():
            dst = d / "b10_summary.json"
            shutil.copy2(orig, dst)
            return dst
    plan = load_b10_plan_file(B10_PLAN_PATH)
    return execute_b10_stability(plan, work_dir=d / "exec")


@pytest.fixture(scope="module")
def clean_b11_summary(tmp_path_factory: pytest.TempPathFactory) -> Path:
    d = tmp_path_factory.mktemp("b11_clean_copy")
    run_meta = SUBMITTED_EV_ROOT / "b11" / "run_b11_profiled.json"
    if run_meta.is_file():
        run_dir = Path(json.loads(run_meta.read_text(encoding="utf-8"))["run_dir"])
        orig = run_dir / "artifacts" / "b11_exec" / "b11_summary.json"
        if orig.is_file():
            dst = d / "b11_summary.json"
            shutil.copy2(orig, dst)
            return dst
    plan = load_b11_plan_file(B11_PLAN_PATH)
    return execute_b11_kill_recovery(plan, work_dir=d / "exec")


class TestB12AuditHardening:
    def test_clean_b12_live_copy_passes(self, clean_b12_bundle: tuple[Path, Path]) -> None:
        plan = load_b12_plan_file(B12_PLAN_PATH)
        sp, vp = clean_b12_bundle
        rep = validate_b12_output(plan, summary_path=sp, final_video_path=vp)
        assert rep.passed, f"Clean B12 evidence must remain compatible and PASS: {rep.to_dict()}"

    def test_audit_case1_step0_index_9_fails(self, clean_b12_bundle: tuple[Path, Path], tmp_path: Path) -> None:
        plan = load_b12_plan_file(B12_PLAN_PATH)
        sp, vp = clean_b12_bundle
        data = json.loads(sp.read_text(encoding="utf-8"))
        data["step_records"][0]["step_index"] = 9
        mut_sp = _write_mutated(data, tmp_path / "b12_step_idx.json")
        rep = validate_b12_output(plan, summary_path=mut_sp, final_video_path=vp)
        assert not rep.passed, "step_records[0].step_index=9 must FAIL"

    def test_audit_case2_step0_external_api_calls_2_fails(
        self, clean_b12_bundle: tuple[Path, Path], tmp_path: Path
    ) -> None:
        plan = load_b12_plan_file(B12_PLAN_PATH)
        sp, vp = clean_b12_bundle
        data = json.loads(sp.read_text(encoding="utf-8"))
        data["step_records"][0]["external_api_calls"] = 2
        mut_sp = _write_mutated(data, tmp_path / "b12_step_ext.json")
        rep = validate_b12_output(plan, summary_path=mut_sp, final_video_path=vp)
        assert not rep.passed, "step_records[0].external_api_calls=2 must FAIL"
        assert "FAIL_EXTERNAL_API_FORBIDDEN" in rep.error_codes or "FAIL_RECORD_INCONSISTENCY" in rep.error_codes

    def test_audit_case3_step0_action_invalid_fails(self, clean_b12_bundle: tuple[Path, Path], tmp_path: Path) -> None:
        plan = load_b12_plan_file(B12_PLAN_PATH)
        sp, vp = clean_b12_bundle
        data = json.loads(sp.read_text(encoding="utf-8"))
        data["step_records"][0]["action"] = "INVALID"
        mut_sp = _write_mutated(data, tmp_path / "b12_action_invalid.json")
        rep = validate_b12_output(plan, summary_path=mut_sp, final_video_path=vp)
        assert not rep.passed, "step_records[0].action='INVALID' must FAIL"

    def test_audit_case4_plan_sha256_mismatch_fails(self, clean_b12_bundle: tuple[Path, Path], tmp_path: Path) -> None:
        plan = load_b12_plan_file(B12_PLAN_PATH)
        sp, vp = clean_b12_bundle
        data = json.loads(sp.read_text(encoding="utf-8"))
        data["plan_sha256"] = "0" * 64
        mut_sp = _write_mutated(data, tmp_path / "b12_bad_sha.json")
        rep = validate_b12_output(plan, summary_path=mut_sp, final_video_path=vp)
        assert not rep.passed, "plan_sha256='0'*64 must FAIL"
        assert "FAIL_PLAN_BINDING_MISMATCH" in rep.error_codes

    def test_b12_missing_cost_and_malformed_json_and_params_tamper_return_explicit_fail(
        self, clean_b12_bundle: tuple[Path, Path], tmp_path: Path
    ) -> None:
        plan = load_b12_plan_file(B12_PLAN_PATH)
        sp, vp = clean_b12_bundle
        base = json.loads(sp.read_text(encoding="utf-8"))

        # Missing external_api_cost_usd must NOT default to 0.0
        d_nocost = copy.deepcopy(base)
        del d_nocost["external_api_cost_usd"]
        rep_nc = validate_b12_output(plan, summary_path=_write_mutated(d_nocost, tmp_path / "nocost.json"), final_video_path=vp)
        assert not rep_nc.passed
        assert rep_nc.external_api_cost_usd is None

        # Params mismatch vs plan
        d_params = copy.deepcopy(base)
        d_params["step_records"][0]["params"]["end_frame"] = 104
        rep_p = validate_b12_output(plan, summary_path=_write_mutated(d_params, tmp_path / "badparams.json"), final_video_path=vp)
        assert not rep_p.passed

        # Final state tamper (diverges from last step)
        d_fin = copy.deepcopy(base)
        d_fin["final_state"]["finalized"] = False
        rep_f = validate_b12_output(plan, summary_path=_write_mutated(d_fin, tmp_path / "badfin.json"), final_video_path=vp)
        assert not rep_f.passed

        # Malformed JSON returns explicit FAIL without raising
        bad_json = tmp_path / "broken.json"
        bad_json.write_text("{not valid json", encoding="utf-8")
        rep_j = validate_b12_output(plan, summary_path=bad_json, final_video_path=vp)
        assert not rep_j.passed
        assert "FAIL_SCHEMA_INVALID" in rep_j.error_codes

    def test_b12_live_step_enforces_strict_sequential_order(self, tmp_path: Path) -> None:
        sdir = tmp_path / "live_sess"
        env = {"PYTHONPATH": str(REPO_ROOT / "src")}
        init = subprocess.run(
            [sys.executable, "-m", "veb.scenarios.b12", "live-init", "--plan", str(B12_PLAN_PATH), "--session-dir", str(sdir)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
        )
        assert init.returncode == 0

        # Trying step 2 before step 1 MUST be rejected
        skip = subprocess.run(
            [
                sys.executable, "-m", "veb.scenarios.b12", "live-step",
                "--plan", str(B12_PLAN_PATH), "--session-dir", str(sdir),
                "--step", "2", "--action", "add_subtitle",
                "--params-json", '{"id":"SUB_1","text":"제품 소개 시작","start_frame":5,"end_frame":35,"x":48,"y":280,"fg_rgb":[255,255,255]}',
            ],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
        )
        assert skip.returncode != 0, "Out-of-order live-step (2 before 1) must be rejected"

        # Step 1 succeeds
        s1 = subprocess.run(
            [
                sys.executable, "-m", "veb.scenarios.b12", "live-step",
                "--plan", str(B12_PLAN_PATH), "--session-dir", str(sdir),
                "--step", "1", "--action", "trim", "--params-json", '{"start_frame":15,"end_frame":105}',
            ],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
        )
        assert s1.returncode == 0

        # Duplicate step 1 MUST be rejected
        dup1 = subprocess.run(
            [
                sys.executable, "-m", "veb.scenarios.b12", "live-step",
                "--plan", str(B12_PLAN_PATH), "--session-dir", str(sdir),
                "--step", "1", "--action", "trim", "--params-json", '{"start_frame":15,"end_frame":105}',
            ],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
        )
        assert dup1.returncode != 0, "Duplicate live-step 1 must be rejected"

        # Early live-finalize before step 10 MUST be rejected
        fin = subprocess.run(
            [sys.executable, "-m", "veb.scenarios.b12", "live-finalize", "--plan", str(B12_PLAN_PATH), "--session-dir", str(sdir)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
        )
        assert fin.returncode != 0, "live-finalize before 10 steps must be rejected"


class TestB10AuditHardening:
    def test_clean_b10_copy_passes(self, clean_b10_summary: Path) -> None:
        plan = load_b10_plan_file(B10_PLAN_PATH)
        rep = validate_b10_report(plan, clean_b10_summary)
        assert rep.passed, f"Clean B10 evidence must remain compatible and PASS: {rep.to_dict()}"

    def test_audit_case5_b10_plan_sha256_x_fails(self, clean_b10_summary: Path, tmp_path: Path) -> None:
        plan = load_b10_plan_file(B10_PLAN_PATH)
        data = json.loads(clean_b10_summary.read_text(encoding="utf-8"))
        data["plan_sha256"] = "x"
        rep = validate_b10_report(plan, _write_mutated(data, tmp_path / "b10_sha.json"))
        assert not rep.passed, "B10 plan_sha256='x' must FAIL"
        assert "FAIL_PLAN_BINDING_MISMATCH" in rep.error_codes

    def test_audit_case6_b10_negative_duration_fails(self, clean_b10_summary: Path, tmp_path: Path) -> None:
        plan = load_b10_plan_file(B10_PLAN_PATH)
        data = json.loads(clean_b10_summary.read_text(encoding="utf-8"))
        data["total_duration_s"] = -1
        rep = validate_b10_report(plan, _write_mutated(data, tmp_path / "b10_negdur.json"))
        assert not rep.passed, "B10 total_duration_s=-1 must FAIL"

    def test_audit_case7_b10_missing_rss_mb_fails(self, clean_b10_summary: Path, tmp_path: Path) -> None:
        plan = load_b10_plan_file(B10_PLAN_PATH)
        data = json.loads(clean_b10_summary.read_text(encoding="utf-8"))
        for it in data["iterations"]:
            it.pop("rss_mb", None)
        rep = validate_b10_report(plan, _write_mutated(data, tmp_path / "b10_norss.json"))
        assert not rep.passed, "B10 iterations missing rss_mb must FAIL"

    def test_b10_duplicate_iter_id_non_diverse_and_malformed_json_fail(
        self, clean_b10_summary: Path, tmp_path: Path
    ) -> None:
        plan = load_b10_plan_file(B10_PLAN_PATH)
        base = json.loads(clean_b10_summary.read_text(encoding="utf-8"))

        # Duplicate iteration index
        d_dup = copy.deepcopy(base)
        d_dup["iterations"][1]["iteration"] = 0
        assert not validate_b10_report(plan, _write_mutated(d_dup, tmp_path / "dup.json")).passed

        # Diverse project suite has zero diversity (all identical seed & hash)
        d_nodiv = copy.deepcopy(base)
        for it in d_nodiv["iterations"]:
            if it["suite"] == "diverse_project":
                it["seed"] = 1
                it["decoded_pixels_sha256"] = "a" * 64
        assert not validate_b10_report(plan, _write_mutated(d_nodiv, tmp_path / "nodiv.json")).passed

        # Malformed JSON returns explicit FAIL without raising
        bad = tmp_path / "bad.json"
        bad.write_text("[1, 2, 3]", encoding="utf-8")
        rep_bad = validate_b10_report(plan, bad)
        assert not rep_bad.passed
        assert "FAIL_SCHEMA_INVALID" in rep_bad.error_codes


class TestB11AuditHardening:
    def test_clean_b11_copy_passes(self, clean_b11_summary: Path) -> None:
        plan = load_b11_plan_file(B11_PLAN_PATH)
        rep = validate_b11_report(plan, clean_b11_summary)
        assert rep.passed, f"Clean B11 evidence must remain compatible and PASS: {rep.to_dict()}"

    def test_audit_case8_b11_plan_sha256_x_fails(self, clean_b11_summary: Path, tmp_path: Path) -> None:
        plan = load_b11_plan_file(B11_PLAN_PATH)
        data = json.loads(clean_b11_summary.read_text(encoding="utf-8"))
        data["plan_sha256"] = "x"
        rep = validate_b11_report(plan, _write_mutated(data, tmp_path / "b11_sha.json"))
        assert not rep.passed, "B11 plan_sha256='x' must FAIL"
        assert "FAIL_PLAN_BINDING_MISMATCH" in rep.error_codes

    def test_audit_case9_b11_returncode_0_with_killed_true_fails(
        self, clean_b11_summary: Path, tmp_path: Path
    ) -> None:
        plan = load_b11_plan_file(B11_PLAN_PATH)
        data = json.loads(clean_b11_summary.read_text(encoding="utf-8"))
        data["attempt1_returncode"] = 0
        data["attempt1_killed_by_signal"] = True
        rep = validate_b11_report(plan, _write_mutated(data, tmp_path / "b11_rc0.json"))
        assert not rep.passed, "B11 attempt1_returncode=0 with killed=true must FAIL"

    def test_b11_wrong_signal_inconsistent_lists_and_malformed_json_fail(
        self, clean_b11_summary: Path, tmp_path: Path
    ) -> None:
        plan = load_b11_plan_file(B11_PLAN_PATH)
        base = json.loads(clean_b11_summary.read_text(encoding="utf-8"))

        # Wrong returncode (-15 SIGTERM when plan requires SIGKILL -9)
        d_sig = copy.deepcopy(base)
        d_sig["attempt1_returncode"] = -15
        assert not validate_b11_report(plan, _write_mutated(d_sig, tmp_path / "wrongsig.json")).passed

        # Orphan list length inconsistent with orphan_process_count
        d_orp = copy.deepcopy(base)
        d_orp["orphan_pids"] = [99999]
        d_orp["orphan_process_count"] = 0
        assert not validate_b11_report(plan, _write_mutated(d_orp, tmp_path / "orp.json")).passed

        # Malformed JSON returns explicit FAIL without raising
        bad = tmp_path / "bad.json"
        bad.write_text("{broken", encoding="utf-8")
        rep_bad = validate_b11_report(plan, bad)
        assert not rep_bad.passed
        assert "FAIL_SCHEMA_INVALID" in rep_bad.error_codes

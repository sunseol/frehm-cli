"""Integration tests for VEB CLI commands (doctor, plan validate, fixtures build, verify-oracle)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def _run_veb(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "veb.cli", *args],
        cwd=REPO_ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=60,
    )


def test_cli_doctor_passes() -> None:
    proc = _run_veb("doctor")
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["status"] == "OK"
    assert data["ffv1_gray_supported"] is True


def test_cli_plan_validate_passes_on_b02() -> None:
    proc = _run_veb("plan", "validate", str(REPO_ROOT / "plans" / "b02.json"))
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["status"] == "VALID"
    assert data["id"] == "B02"
    assert len(data["sha256"]) == 64


def test_cli_plan_validate_returns_exit_2_on_invalid_plan(tmp_path: Path) -> None:
    bad_plan = tmp_path / "bad.json"
    bad_plan.write_text('{"schema_version": "1.0", "id": "BAD"}', encoding="utf-8")
    proc = _run_veb("plan", "validate", str(bad_plan))
    assert proc.returncode == 2
    data = json.loads(proc.stdout)
    assert data["status"] == "INVALID_PLAN"
    assert any(i["code"] == "E_CONTRACT_SCHEMA" for i in data["issues"])


def test_cli_fixtures_build_and_verify_oracle_end_to_end(tmp_path: Path) -> None:
    out_dir = tmp_path / "fixtures_cache"
    manifests_dir = tmp_path / "manifests"
    runs_dir = tmp_path / "runs"

    build_proc = _run_veb(
        "fixtures",
        "build",
        "--case",
        "B02",
        "--output-dir",
        str(out_dir),
        "--manifests-dir",
        str(manifests_dir),
    )
    assert build_proc.returncode == 0, build_proc.stderr
    build_data = json.loads(build_proc.stdout)
    assert build_data["status"] == "OK"
    assert build_data["verified_frames"] == 900
    assert build_data["verified_pts_max_delta_ticks"] == 0

    vo_proc = _run_veb(
        "verify-oracle",
        "--case",
        "B02",
        "--output-dir",
        str(out_dir),
        "--manifests-dir",
        str(manifests_dir),
        "--runs-dir",
        str(runs_dir),
    )
    assert vo_proc.returncode == 0, vo_proc.stderr
    vo_data = json.loads(vo_proc.stdout)
    assert vo_data["status"] == "PASS"
    assert vo_data["source_passed"] is True
    assert vo_data["source_frames"] == 900
    assert vo_data["golden_passed"] is True
    assert vo_data["golden_frames"] == 300
    assert vo_data["mutation_release_gate_passed"] is True
    assert vo_data["mutation_metrics"]["mutation_score"] == 1.0
    assert Path(vo_data["report_path"]).is_file()


def test_cli_unsupported_case_returns_exit_4() -> None:
    proc = _run_veb("verify-oracle", "--case", "B99")
    assert proc.returncode == 4
    data = json.loads(proc.stdout)
    assert data["code"] == "E_UNSUPPORTED_CASE"


def test_cli_run_and_replay_end_to_end(tmp_path: Path) -> None:
    out_dir = tmp_path / "fixtures_cache"
    manifests_dir = tmp_path / "manifests"
    runs_dir = tmp_path / "runs"

    build_proc = _run_veb(
        "fixtures",
        "build",
        "--case",
        "B02",
        "--output-dir",
        str(out_dir),
        "--manifests-dir",
        str(manifests_dir),
    )
    assert build_proc.returncode == 0, build_proc.stderr

    run_proc = _run_veb(
        "run",
        "--plan",
        str(REPO_ROOT / "plans" / "b02.json"),
        "--engine",
        "ffmpeg",
        "--mode",
        "profiled",
        "--manifests-dir",
        str(manifests_dir),
        "--runs-dir",
        str(runs_dir),
    )
    assert run_proc.returncode == 0, run_proc.stderr
    run_data = json.loads(run_proc.stdout)
    assert run_data["status"] == "PASS"
    assert run_data["export_ns"] > 0
    assert run_data["validation_ns"] > 0

    rep_proc = _run_veb(
        "replay",
        "--run-id",
        run_data["run_id"],
        "--manifests-dir",
        str(manifests_dir),
        "--runs-dir",
        str(runs_dir),
    )
    assert rep_proc.returncode == 0, rep_proc.stderr
    rep_data = json.loads(rep_proc.stdout)
    assert rep_data["integrity_valid"] is True
    assert rep_data["replay_status"] == "PASS"
    assert rep_data["frame_content_and_pts_identical"] is True
    assert rep_data["replay_run_id"] != run_data["run_id"]


def test_cli_run_unconfigured_current_cli_returns_exit_4(tmp_path: Path) -> None:
    proc = _run_veb(
        "run",
        "--plan",
        str(REPO_ROOT / "plans" / "b02.json"),
        "--engine",
        "current-cli",
        "--runs-dir",
        str(tmp_path / "runs"),
    )
    assert proc.returncode == 4
    data = json.loads(proc.stdout)
    assert data["code"] == "E_ADAPTER_UNAVAILABLE"


def test_cli_paired_run_compare_and_html_report_end_to_end(tmp_path: Path) -> None:
    out_dir = tmp_path / "fixtures_cache"
    manifests_dir = tmp_path / "manifests"
    runs_dir = tmp_path / "runs"

    assert (
        _run_veb(
            "fixtures",
            "build",
            "--case",
            "B02",
            "--output-dir",
            str(out_dir),
            "--manifests-dir",
            str(manifests_dir),
        ).returncode
        == 0
    )

    paired_raw = json.loads((REPO_ROOT / "plans" / "pilot_b02_overhead.json").read_text(encoding="utf-8"))
    paired_raw["id"] = "CLI-PAIRED-SMOKE"
    paired_raw["warmup_runs_per_candidate"] = 1
    paired_raw["pairs"] = 2
    paired_raw["bootstrap_iterations"] = 400
    paired_plan = tmp_path / "paired.json"
    paired_plan.write_text(json.dumps(paired_raw), encoding="utf-8")

    val_proc = _run_veb("plan", "validate", str(paired_plan))
    assert val_proc.returncode == 0, val_proc.stderr
    assert json.loads(val_proc.stdout)["plan_type"] == "paired"

    run_proc = _run_veb(
        "run",
        "--plan",
        str(paired_plan),
        "--manifests-dir",
        str(manifests_dir),
        "--runs-dir",
        str(runs_dir),
    )
    assert run_proc.returncode == 0, run_proc.stderr
    run_data = json.loads(run_proc.stdout)
    assert run_data["status"] == "PASS"

    cmp_proc = _run_veb("compare", "--plan", str(paired_plan), "--runs-dir", str(runs_dir))
    assert cmp_proc.returncode == 0, cmp_proc.stderr
    cmp_data = json.loads(cmp_proc.stdout)
    assert cmp_data["statistical_comparison"]["paired_count"] == 2

    html_out = tmp_path / "pilot.html"
    rep_proc = _run_veb(
        "report",
        "--plan",
        str(paired_plan),
        "--format",
        "html",
        "--output",
        str(html_out),
        "--runs-dir",
        str(runs_dir),
    )
    assert rep_proc.returncode == 0, rep_proc.stderr
    rep_data = json.loads(rep_proc.stdout)
    assert rep_data["status"] == "OK"
    assert html_out.is_file()
    assert cmp_data["paired_plan_sha256"] in html_out.read_text(encoding="utf-8")


def test_cli_challenge_list_generate_and_run_vfr(tmp_path: Path) -> None:
    list_proc = _run_veb("challenge", "list")
    assert list_proc.returncode == 0, list_proc.stderr
    families = {f["family"] for f in json.loads(list_proc.stdout)["families"]}
    assert {"B02_CFR", "B02_VFR"}.issubset(families)

    gen_dir = tmp_path / "gen_out"
    gen_proc = _run_veb(
        "challenge",
        "generate",
        "--family",
        "B02_VFR",
        "--seed",
        "777",
        "--count",
        "2",
        "--out-dir",
        str(gen_dir),
    )
    assert gen_proc.returncode == 0, gen_proc.stderr
    gen_data = json.loads(gen_proc.stdout)
    assert gen_data["count"] == 2
    assert Path(gen_data["manifest_path"]).is_file()

    run_proc = _run_veb(
        "challenge",
        "run",
        "--family",
        "B02_VFR",
        "--seed",
        "777",
        "--count",
        "2",
        "--engine",
        "ffmpeg",
        "--runs-dir",
        str(tmp_path / "runs"),
    )
    assert run_proc.returncode == 0, run_proc.stderr
    run_data = json.loads(run_proc.stdout)
    assert run_data["status"] == "PASS"
    assert run_data["completion"]["passed_requests"] == 2

#!/usr/bin/env python3
"""Automated 3-Tier Cross-Verification for R7 Review2 Report, Evidence, Checksums, and Cutover State.

Supports `--cutover-state {post,pre}` (default: `post`, verifying the currently installed R7 default).
Strictly checks immutable archived copies of R6/R7 binaries and `.venv/bin/frehm` without coupling
post-cutover verification to mutable `rust/target/release/frehm` rebuild artifacts.

Explicitly separates:
  1. artifact_and_report_consistency_ok: SHA256SUMS, CSV/JSON medians, binary hashes, cutover backup/record,
     report tokens, and immutability of preserved R6 / 1st R7 / Review2 archives.
  2. formal_suite_and_contract_ok: Real pass status of r2_nonsoak_summary, ai_12turn_compare (0-LSB),
     r7_head_to_head_summary.contract_ok (8/8 parity & safety contracts), both-OS CI v3 normal & injected,
     zero-Python clean install, rollback drill, integration tests, both-OS 30m+ continuous soaks,
     and (in `post` mode) post-cutover installed verification (20 pytest, 13 CLI, R6/R7/Python 0-LSB, rollback).
  3. all_numeric_targets_achieved & missed_numeric_targets: Honest numeric target tracking separate from contract pass.

Top-level `ok` is True ONLY when ALL THREE (`artifact_and_report_consistency_ok`,
`formal_suite_and_contract_ok`, AND `all_numeric_targets_achieved`) are True.
Never reports `ok: true` when any suite, AI check, contract, or numeric target has failed.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import statistics
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
R7_REVIEW2_DIR = REPO_ROOT / "runs" / "optimization" / "20261220-r7-review2"
R7_CUTOVER_DIR = REPO_ROOT / "runs" / "optimization" / "20261220-r7-cutover"
R7_FIRST_DIR = REPO_ROOT / "runs" / "optimization" / "20261220-r7-candidate"
R6_FINAL_DIR = REPO_ROOT / "runs" / "rust-migration" / "20261220-rust-final-r6"
R6_CUTOVER_DIR = REPO_ROOT / "runs" / "rust-migration" / "20261220-rust-cutover"
R1_PY_BAK = REPO_ROOT / "runs" / "rust-migration" / "20261219-rust-migration" / "stage5_final" / "pre_cutover_backup" / "frehm.python.bak"
REPORT_MD = REPO_ROOT / "docs" / "frehm_r7_optimization_report.md"

EXPECTED_PY_BAK_SHA = "cbdeba7a1f72699c3bf8c9b7d2e5f2ab3d6eb4278c74e61a518220e756f2c5e2"
EXPECTED_R6_MAC_SHA = "3d64d61b0114c83bf58dafa0e4ec6af35958c3efb375a1fec6235306f76a074f"
EXPECTED_R6_LIN_SHA = "b2df33340ce9c1f4962fa1086ad1acbfa78367ca3e34110ff591114f44eb80cd"
EXPECTED_R7_FIRST_MAC_SHA = "5f824b9eb1ec950c616a6c278c8cd8203d7b07d80636d156a4b1af1f3e020829"
EXPECTED_R7_FIRST_LIN_SHA = "5a461fd779d6d4e051e743816b7cf24cdb89937230e296201489fc4d3641d2bc"
EXPECTED_R7_REV2_MAC_SHA = "850c3d31a49332b73e23b0dfb99385ebb1ab8561f7b3976be22c1c7b1ab6ccbf"
EXPECTED_R7_REV2_LIN_SHA = "aab97113631605b4a3d7df6f2c531dbb087a6b52b51fe31b54c7eb2ae8414bce"


def _sha256(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _check_sha256sums_file(sums_path: Path) -> tuple[int, list[str]]:
    errors: list[str] = []
    checked = 0
    if not sums_path.is_file():
        return 0, [f"Missing SHA256SUMS file: {sums_path}"]
    base = sums_path.parent
    for line in sums_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            errors.append(f"Malformed SHA256SUMS line in {sums_path}: {line}")
            continue
        exp_sha, rel = parts[0], parts[1].lstrip("*")
        fp = base / rel
        if not fp.is_file():
            errors.append(f"Missing file in {sums_path}: {rel}")
            continue
        actual = _sha256(fp)
        if actual != exp_sha:
            errors.append(f"Checksum mismatch for {rel}: expected {exp_sha}, got {actual}")
        checked += 1
    return checked, errors


def main() -> int:
    parser = argparse.ArgumentParser(description="R7 Review2 3-tier report, evidence & cutover cross-verifier")
    parser.add_argument(
        "--cutover-state",
        choices=("post", "pre"),
        default="post",
        help="Verify post-cutover installed R7 default (default: post) or pre-cutover R6 default (pre).",
    )
    parser.add_argument(
        "--require-all-numeric-targets",
        action="store_true",
        help="Return non-zero exit code if any numeric speed target is missed (even when all contracts pass).",
    )
    args = parser.parse_args()

    consistency_errors: list[str] = []
    contract_errors: list[str] = []
    checks: dict[str, Any] = {
        "cutover_state": args.cutover_state,
    }

    def req_consistency(cond: bool, msg: str) -> None:
        if not cond:
            consistency_errors.append(msg)

    def req_contract(cond: bool, msg: str) -> None:
        if not cond:
            contract_errors.append(msg)

    # =========================================================================
    # Tier 1: Immutability, Cutover State, Checksums, CSV/JSON & Report Tokens
    # =========================================================================
    venv_frehm = REPO_ROOT / ".venv" / "bin" / "frehm"
    rust_target_bin = REPO_ROOT / "rust" / "target" / "release" / "frehm"
    r6_pkg_mac = R6_FINAL_DIR / "packages" / "frehm-macos-arm64"
    r6_pkg_lin = R6_FINAL_DIR / "packages" / "frehm-linux-aarch64"
    r7_pkg_mac = R7_REVIEW2_DIR / "packages" / "frehm-macos-arm64"
    r7_pkg_lin = R7_REVIEW2_DIR / "packages" / "frehm-linux-aarch64"
    py_bak_cut = R6_CUTOVER_DIR / "backup" / "frehm.python.bak"

    # Always verify immutable preserved R6 & Python archived copies (independent of mutable cargo target rebuilds)
    req_consistency(r6_pkg_mac.is_file() and _sha256(r6_pkg_mac) == EXPECTED_R6_MAC_SHA, f"Immutable R6 macOS package hash mismatch: {r6_pkg_mac}")
    req_consistency(r6_pkg_lin.is_file() and _sha256(r6_pkg_lin) == EXPECTED_R6_LIN_SHA, f"Immutable R6 Linux package hash mismatch: {r6_pkg_lin}")
    req_consistency(py_bak_cut.is_file() and _sha256(py_bak_cut) == EXPECTED_PY_BAK_SHA, f"Python cutover backup hash mismatch: {py_bak_cut}")
    req_consistency(R1_PY_BAK.is_file() and _sha256(R1_PY_BAK) == EXPECTED_PY_BAK_SHA, f"R1 Python backup hash mismatch: {R1_PY_BAK}")

    # Record mutable build artifact hash for diagnostics only (never fail post-cutover on future cargo rebuilds)
    checks["build_artifact_rust_target_sha256"] = _sha256(rust_target_bin) if rust_target_bin.is_file() else None
    venv_sha = _sha256(venv_frehm) if venv_frehm.is_file() else ""
    checks["installed_venv_frehm_sha256"] = venv_sha

    if args.cutover_state == "pre":
        req_consistency(venv_sha == EXPECTED_R6_MAC_SHA, f"[pre] .venv/bin/frehm expected R6 ({EXPECTED_R6_MAC_SHA}), got {venv_sha}")
    else:
        req_consistency(venv_sha == EXPECTED_R7_REV2_MAC_SHA, f"[post] .venv/bin/frehm expected R7 ({EXPECTED_R7_REV2_MAC_SHA}), got {venv_sha}")
        r6_cutover_bak = R7_CUTOVER_DIR / "backup" / "frehm.r6.bak"
        req_consistency(
            r6_cutover_bak.is_file() and _sha256(r6_cutover_bak) == EXPECTED_R6_MAC_SHA,
            f"[post] R6 backup missing or hash mismatch: {r6_cutover_bak}",
        )
        n_cut_sums, cut_sum_errs = _check_sha256sums_file(R7_CUTOVER_DIR / "SHA256SUMS")
        consistency_errors.extend(cut_sum_errs)
        req_consistency(n_cut_sums >= 4, f"[post] Too few entries in cutover SHA256SUMS: {n_cut_sums}")
        checks["r7_cutover_sha256sums_verified"] = n_cut_sums

        cut_rec_path = R7_CUTOVER_DIR / "cutover_record.json"
        req_consistency(cut_rec_path.is_file(), f"[post] Missing cutover_record.json: {cut_rec_path}")
        if cut_rec_path.is_file():
            cut_rec = json.loads(cut_rec_path.read_text(encoding="utf-8"))
            req_contract(cut_rec.get("ok") is True and cut_rec.get("status") == "R7_CUTOVER_DONE", "[post] cutover_record.json status not R7_CUTOVER_DONE")
            req_consistency(cut_rec.get("default_frehm_sha256") == EXPECTED_R7_REV2_MAC_SHA, "[post] cutover_record default_frehm_sha256 mismatch")
            req_consistency(cut_rec.get("r6_cutover_backup_sha256") == EXPECTED_R6_MAC_SHA, "[post] cutover_record r6_cutover_backup_sha256 mismatch")
            req_contract(cut_rec.get("pytest_installed_20_passed") is True, "[post] installed 20 pytest did not pass")
            req_contract(len(cut_rec.get("cli_13_commands_verified", [])) == 13, "[post] 13 CLI verification incomplete")
            req_contract(cut_rec.get("bidirectional_r6_r7_python_roundtrip_0lsb_ok") is True, "[post] R6/R7/Python bidirectional 0-LSB roundtrip failed")
            req_contract(cut_rec.get("isolated_rollback_r7_to_r6_to_r7_and_python_ok") is True, "[post] isolated rollback drill failed")
            checks["post_cutover_record_verified"] = True

    # Preserve 1st R7 candidate immutability
    r7_first_mac = R7_FIRST_DIR / "packages" / "frehm-macos-arm64"
    r7_first_lin = R7_FIRST_DIR / "packages" / "frehm-linux-aarch64"
    req_consistency(_sha256(r7_first_mac) == EXPECTED_R7_FIRST_MAC_SHA, "1st R7 macOS package hash changed")
    req_consistency(_sha256(r7_first_lin) == EXPECTED_R7_FIRST_LIN_SHA, "1st R7 Linux package hash changed")
    n_first_sums, first_sum_errs = _check_sha256sums_file(R7_FIRST_DIR / "SHA256SUMS")
    consistency_errors.extend(first_sum_errs)
    checks["first_r7_sha256sums_verified"] = n_first_sums
    checks["r6_and_first_r7_immutability_ok"] = len(consistency_errors) == 0

    # Review2 candidate immutable packages & SHA256SUMS
    req_consistency(_sha256(r7_pkg_mac) == EXPECTED_R7_REV2_MAC_SHA, f"Review2 macOS hash mismatch: {_sha256(r7_pkg_mac)}")
    req_consistency(_sha256(r7_pkg_lin) == EXPECTED_R7_REV2_LIN_SHA, f"Review2 Linux hash mismatch: {_sha256(r7_pkg_lin)}")

    n_rev2_sums, rev2_sum_errs = _check_sha256sums_file(R7_REVIEW2_DIR / "SHA256SUMS")
    consistency_errors.extend(rev2_sum_errs)
    req_consistency(n_rev2_sums >= 200, f"Too few entries in Review2 SHA256SUMS: {n_rev2_sums}")
    checks["review2_sha256sums_files_verified"] = n_rev2_sums

    # Head-to-Head JSON & CSV raw cross-check
    h2h_dir = R7_REVIEW2_DIR / "head_to_head"
    h2h_sum = json.loads((h2h_dir / "r7_head_to_head_summary.json").read_text(encoding="utf-8"))
    veb_j = json.loads((h2h_dir / "veb_h2h_20rep.json").read_text(encoding="utf-8"))
    p6_j = json.loads((h2h_dir / "perf6_h2h_20rep.json").read_text(encoding="utf-8"))
    part_j = json.loads((h2h_dir / "partial_h2h_10rep.json").read_text(encoding="utf-8"))

    for label, jd in [("summary", h2h_sum), ("veb", veb_j), ("perf6", p6_j), ("partial", part_j)]:
        if "binary_sha256" in jd:
            req_consistency(jd["binary_sha256"]["r6"] == EXPECTED_R6_MAC_SHA, f"{label} r6 hash mismatch")
            req_consistency(jd["binary_sha256"]["r7"] == EXPECTED_R7_REV2_MAC_SHA, f"{label} r7 hash mismatch")
        else:
            req_consistency(jd["r6_binary_sha256"] == EXPECTED_R6_MAC_SHA, f"{label} r6 hash mismatch")
            req_consistency(jd["r7_binary_sha256"] == EXPECTED_R7_REV2_MAC_SHA, f"{label} r7 hash mismatch")

    def verify_csv(csv_path: Path, jd: dict[str, Any], is_uncached: bool) -> int:
        with csv_path.open("r", encoding="utf-8", newline="") as f:
            rows = list(csv.DictReader(f))
        grouped: dict[tuple[str, str], list[float]] = {}
        for r in rows:
            sc, eng = r["scenario"], r["engine"]
            req_contract(r["passed"] == "True", f"Failed row in {csv_path.name}: {sc}/{eng} rep={r['repeat']}")
            if eng == "r6":
                req_consistency(r["binary_sha256"] == EXPECTED_R6_MAC_SHA, f"CSV r6 sha mismatch in {csv_path.name}")
            elif eng == "r7":
                req_consistency(r["binary_sha256"] == EXPECTED_R7_REV2_MAC_SHA, f"CSV r7 sha mismatch in {csv_path.name}")
            if is_uncached and eng in ("r6", "r7"):
                req_contract(
                    r["chunks_reused"] == "0",
                    f"Non-zero chunks_reused in uncached {csv_path.name}: {sc}/{eng}={r['chunks_reused']}",
                )
            grouped.setdefault((sc, eng), []).append(float(r["wall_s"]))
        for (sc, eng), vals in grouped.items():
            med_csv = round(statistics.median(vals), 4)
            med_json = jd["scenarios"][sc]["engines"][eng]["median_wall_s"]
            req_consistency(
                abs(med_csv - med_json) <= 1e-4,
                f"CSV/JSON median mismatch {csv_path.name} {sc}/{eng}: csv={med_csv} json={med_json}",
            )
        return len(rows)

    checks["csv_rows_veb"] = verify_csv(h2h_dir / "veb_h2h_20rep.csv", veb_j, is_uncached=True)
    checks["csv_rows_perf6"] = verify_csv(h2h_dir / "perf6_h2h_20rep.csv", p6_j, is_uncached=True)
    checks["csv_rows_partial"] = verify_csv(h2h_dir / "partial_h2h_10rep.csv", part_j, is_uncached=False)

    # =========================================================================
    # Tier 2: Formal Suite, AI 12-Turn, Parity Contracts, CI v3, Soaks
    # =========================================================================
    req_contract(h2h_sum.get("contract_ok") is True, "r7_head_to_head_summary.json contract_ok != True")
    pc = h2h_sum.get("parity_contracts", {})
    for k in (
        "all_zero_failure_rate",
        "no_significant_regression",
        "b01_all_90f_0lsb_vs_r6",
        "b04_all_150f_0lsb_vs_r6",
        "b05_all_90f_0lsb_vs_r6",
        "korean_hd_250f_0lsb_vs_r6",
        "b03_av_300f_0lsb_vs_original_10clips",
        "b08_1bit_corruption_drill_ok",
    ):
        req_contract(pc.get(k) is True, f"Parity contract failed: {k}={pc.get(k)}")

    for sc in ("B01", "B04", "B05", "Korean_HD_250f", "B09_4K_GPU"):
        af = p6_j["scenarios"][sc]["parity_r7_vs_r6"]["r7_vs_r6_all_frames"]
        req_contract(
            af["exact_0lsb"] is True and af["max_diff"] == 0,
            f"All-frame 0-LSB parity failed for {sc}: {af}",
        )
    b03_audit = p6_j["scenarios"]["B03_AV"]["parity_r7_vs_r6"]["b03_av_300f_original_signal_audit"]
    req_contract(
        b03_audit["r7_vs_orig_10clips_0lsb_exact"] is True
        and b03_audit["ffmpeg_vs_orig_10clips_0lsb_exact"] is True
        and b03_audit["r7_vs_orig_pcm_0lsb_exact"] is True
        and b03_audit["r7_vs_ffmpeg_pts_exact"] is True,
        f"B03_AV 300f original 10-clip audit failed: {b03_audit}",
    )
    req_contract(part_j["b08_1bit_corruption_drill_r7"]["ok"] is True, "B08 1-bit corruption drill failed")
    req_contract(
        part_j["b08_1bit_corruption_drill_r7"]["r7_binary_sha256"] == EXPECTED_R7_REV2_MAC_SHA,
        "B08 drill hash mismatch",
    )

    b01_ab = json.loads((R7_REVIEW2_DIR / "b01_alt_experiment" / "b01_20rep_ab_experiment.json").read_text(encoding="utf-8"))
    req_contract(
        b01_ab["engines"]["alt_a_vec_copy"]["n_passed"] == 20
        and b01_ab["engines"]["alt_b_zerocopy_avframe"]["n_passed"] == 20
        and b01_ab["parity_90f"]["alt_a_vec_copy"]["exact_0lsb_vs_r6_all_90f"] is True
        and b01_ab["parity_90f"]["alt_b_zerocopy_avframe"]["exact_0lsb_vs_r6_all_90f"] is True,
        "B01 20-repeat A/B experiment check failed",
    )

    r2_dir = R7_REVIEW2_DIR / "full_r2_suite"
    r2_sum = json.loads((r2_dir / "r2_nonsoak_summary.json").read_text(encoding="utf-8"))
    qual = json.loads((r2_dir / "quality" / "quality_65df470_vs_rust_final.json").read_text(encoding="utf-8"))
    veb13 = json.loads((r2_dir / "veb_13way" / "veb_3way_report.json").read_text(encoding="utf-8"))
    s30 = json.loads((r2_dir / "bench_30m_nonrepeating_seek" / "bench_30m_nonrepeating_seek_recovery.json").read_text(encoding="utf-8"))
    chrome = json.loads((r2_dir / "chrome_and_ai12" / "chrome_live_av" / "rust_chrome_250f_av_report.json").read_text(encoding="utf-8"))
    ai12 = json.loads((r2_dir / "chrome_and_ai12" / "ai_12turn" / "ai_12turn_compare.json").read_text(encoding="utf-8"))

    req_contract(r2_sum.get("ok") is True, f"r2_nonsoak_summary.json ok != True: {r2_sum.get('ok')}")
    req_consistency(r2_sum.get("rust_binary_sha256") == EXPECTED_R7_REV2_MAC_SHA, "r2_nonsoak_summary hash mismatch")
    req_contract(qual.get("ok") is True, "quality_65df470_vs_rust_final.json ok != True")
    req_consistency(qual.get("rust_binary_sha256") == EXPECTED_R7_REV2_MAC_SHA, "quality hash mismatch")
    req_contract(
        veb13.get("all_passed") is True
        and len(veb13["scenarios"]) == 13
        and all(s["engines"]["rust"]["passed"] for s in veb13["scenarios"].values()),
        "VEB 13/13 rust pass check failed",
    )
    req_consistency(
        veb13["engines_provenance"]["rust"]["sha256"] == EXPECTED_R7_REV2_MAC_SHA,
        "VEB 13/13 rust provenance hash mismatch",
    )
    req_contract(
        s30.get("ok") is True and len(s30.get("all_cold_visit_ground_truth_checks", [])) == 7,
        "30m non-repeating seek check failed",
    )
    req_consistency(s30.get("rust_binary_sha256") == EXPECTED_R7_REV2_MAC_SHA, "30m seek hash mismatch")
    req_contract(chrome.get("ok") is True, "Chrome 250f check failed")
    req_consistency(chrome.get("rust_binary_sha256") == EXPECTED_R7_REV2_MAC_SHA, "Chrome 250f hash mismatch")

    req_contract(ai12.get("ok") is True, f"ai_12turn_compare.json ok != True: {ai12.get('ok')}")
    req_contract(ai12["equivalence"].get("video_0lsb_exact_match") is True, "AI 12-turn video_0lsb_exact_match != True")
    req_contract(ai12["equivalence"].get("full_semantic_state_match") is True, "AI 12-turn full_semantic_state_match != True")
    req_contract(ai12["equivalence"].get("audio_pcm_max_abs_diff") == 0.0, "AI 12-turn audio_pcm_max_abs_diff != 0.0")
    req_consistency(ai12.get("rust_binary_sha256") == EXPECTED_R7_REV2_MAC_SHA, "AI 12-turn hash mismatch")

    ci_mac = json.loads((R7_REVIEW2_DIR / "ci_gate" / "rust_ci_gate_macos_r7.json").read_text(encoding="utf-8"))
    ci_mac_inj = json.loads((R7_REVIEW2_DIR / "ci_gate" / "rust_ci_gate_macos_r7_injected.json").read_text(encoding="utf-8"))
    ci_lin = json.loads((R7_REVIEW2_DIR / "ci_gate" / "rust_ci_gate_linux_r7.json").read_text(encoding="utf-8"))
    ci_lin_inj = json.loads((R7_REVIEW2_DIR / "ci_gate" / "rust_ci_gate_linux_r7_injected.json").read_text(encoding="utf-8"))

    req_contract(ci_mac["gate_passed"] is True and ci_mac["violation_count"] == 0, "macOS CI v3 normal gate failed")
    req_consistency(ci_mac["rust_binary_sha256"] == EXPECTED_R7_REV2_MAC_SHA, "macOS CI v3 hash mismatch")
    req_contract(ci_mac_inj["gate_passed"] is False and len(ci_mac_inj["violations"]) >= 1, "macOS CI v3 injection block failed")
    req_contract(ci_lin["gate_passed"] is True and ci_lin["violation_count"] == 0, "Linux CI v3 normal gate failed")
    req_consistency(ci_lin["rust_binary_sha256"] == EXPECTED_R7_REV2_LIN_SHA, "Linux CI v3 hash mismatch")
    req_contract(ci_lin_inj["gate_passed"] is False and len(ci_lin_inj["violations"]) >= 1, "Linux CI v3 injection block failed")

    drill = json.loads((R7_REVIEW2_DIR / "clean_install" / "r7_isolated_cutover_rollback_drill.json").read_text(encoding="utf-8"))
    req_contract(drill["ok"] is True and drill["venv_default_frehm_untouched"] is True, "Isolated rollback drill failed")
    req_consistency(drill["rust_release_bin_sha256"] == EXPECTED_R7_REV2_MAC_SHA, "Rollback drill R7 hash mismatch")
    req_consistency(drill["venv_default_frehm_sha256"] == EXPECTED_R6_MAC_SHA, "Rollback drill R6 venv hash mismatch")

    lin_clean_log = (R7_REVIEW2_DIR / "clean_install" / "linux_python_free_clean_install.log").read_text(encoding="utf-8")
    req_contract(
        "PYTHON_ABSENT_CONFIRMED=1" in lin_clean_log
        and "LINUX_PYTHON_FREE_13_CLI_ALL_PASS=1" in lin_clean_log
        and EXPECTED_R7_REV2_LIN_SHA in lin_clean_log,
        "Linux zero-Python clean install log check failed",
    )

    pytest_log = (R7_REVIEW2_DIR / "cli_and_static" / "pytest_rust_integration_20.log").read_text(encoding="utf-8")
    req_contract("20 passed" in pytest_log, "Rust integration 20/20 pytest check failed")

    soak_mac = json.loads((R7_REVIEW2_DIR / "soak_30m_rust_macos" / "soak_30m_summary.json").read_text(encoding="utf-8"))
    soak_lin = json.loads((R7_REVIEW2_DIR / "soak_30m_rust_linux" / "soak_30m_summary.json").read_text(encoding="utf-8"))
    for label, sk, exp_sha in [("macOS", soak_mac, EXPECTED_R7_REV2_MAC_SHA), ("Linux", soak_lin, EXPECTED_R7_REV2_LIN_SHA)]:
        req_contract(sk["ok"] is True, f"{label} soak ok != True")
        req_consistency(sk["binary_sha256"] == exp_sha, f"{label} soak binary_sha256 mismatch")
        req_contract(sk["total_duration_s"] >= 1800.0, f"{label} soak duration < 1800s")
        req_contract(
            sk["failures"] == 0 and sk["rss_omissions"] == 0 and sk["total_orphans"] == 0,
            f"{label} soak had fails/omissions/orphans",
        )
        req_contract(sk["same_input_deterministic"] is True, f"{label} soak not deterministic")
        jsonl_lines = sum(1 for _ in Path(sk["iterations_jsonl"]).open("r", encoding="utf-8"))
        req_consistency(
            jsonl_lines == sk["total_iterations"],
            f"{label} soak jsonl line count {jsonl_lines} != {sk['total_iterations']}",
        )
    checks["soak_total_iterations"] = soak_mac["total_iterations"] + soak_lin["total_iterations"]

    # =========================================================================
    # Tier 3: Numeric Target Tracking (explicitly surfaced, never hidden)
    # =========================================================================
    targets = h2h_sum["targets"]
    achieved_targets = [k for k, v in targets.items() if v.get("achieved") is True]
    missed_targets = [k for k, v in targets.items() if v.get("achieved") is not True]
    all_numeric_targets_achieved = len(missed_targets) == 0
    req_consistency(
        missed_targets == h2h_sum.get("missed_numeric_targets", []),
        f"missed_numeric_targets mismatch vs summary JSON: {missed_targets} vs {h2h_sum.get('missed_numeric_targets')}",
    )

    md = REPORT_MD.read_text(encoding="utf-8")
    must_contain = [
        EXPECTED_R7_REV2_MAC_SHA,
        EXPECTED_R7_REV2_LIN_SHA,
        EXPECTED_R6_MAC_SHA,
        EXPECTED_R6_LIN_SHA,
        EXPECTED_R7_FIRST_MAC_SHA,
        EXPECTED_R7_FIRST_LIN_SHA,
        f"-{targets['B09_4K_CPU_uncached_60f']['actual_pct']:.2f}%",
        f"-{targets['B09_CPU_VEB_30f']['actual_pct']:.2f}%",
        f"-{targets['B03_AV_uncached_FFV1_PCM']['actual_pct']:.2f}%",
        f"-{targets['B03_AV_VEB']['actual_pct']:.2f}%",
        f"-{targets['B01_HD_uncached']['actual_pct']:.2f}%",
        f"-{targets['B06_audio_VEB']['actual_pct']:.2f}%",
        f"-{targets['B08_move_VEB']['actual_pct']:.2f}%",
        f"-{targets['B08_restore_VEB']['actual_pct']:.2f}%",
        f"-{targets['B02_VFR_non_regression']['actual_pct']:.2f}%",
        f"{soak_mac['total_iterations']:,}회",
        f"{soak_lin['total_iterations']:,}회",
        f"{ci_mac['metrics']['b09_wall_s']}s",
        f"{ci_lin['metrics']['b09_wall_s']}s",
        "video_0lsb_exact_match: true",
        "r2_nonsoak_summary.json",
        "B01_HD_uncached",
        "기각",
    ]
    if args.cutover_state == "post":
        must_contain.extend(["R7_CUTOVER_DONE", "20261220-r7-cutover", "50565746977"])
    for token in must_contain:
        req_consistency(token in md, f"Report missing verified value/token: {token}")
    checks["report_tokens_verified"] = len(must_contain)

    artifact_and_report_consistency_ok = len(consistency_errors) == 0
    formal_suite_and_contract_ok = len(contract_errors) == 0
    contract_and_consistency_ok = artifact_and_report_consistency_ok and formal_suite_and_contract_ok
    overall_ok = contract_and_consistency_ok and all_numeric_targets_achieved

    if overall_ok:
        overall_verdict = "ALL_PASS"
    elif contract_and_consistency_ok and not all_numeric_targets_achieved:
        overall_verdict = "CONTRACT_PASS_NUMERIC_SHORTFALL"
    elif not formal_suite_and_contract_ok:
        overall_verdict = "CONTRACT_OR_SUITE_FAIL"
    else:
        overall_verdict = "ARTIFACT_OR_REPORT_CONSISTENCY_FAIL"

    out = {
        "ok": overall_ok,
        "overall_verdict": overall_verdict,
        "cutover_state": args.cutover_state,
        "artifact_and_report_consistency_ok": artifact_and_report_consistency_ok,
        "formal_suite_and_contract_ok": formal_suite_and_contract_ok,
        "contract_and_consistency_ok": contract_and_consistency_ok,
        "all_numeric_targets_achieved": all_numeric_targets_achieved,
        "missed_numeric_targets": missed_targets,
        "numeric_targets_summary": {
            "achieved_count": len(achieved_targets),
            "total_count": len(targets),
            "achieved": achieved_targets,
            "missed": missed_targets,
        },
        "suite_statuses": {
            "r2_nonsoak_summary_ok": r2_sum.get("ok"),
            "ai_12turn_compare_ok": ai12.get("ok"),
            "ai_12turn_video_0lsb_exact_match": ai12["equivalence"].get("video_0lsb_exact_match"),
            "head_to_head_contract_ok": h2h_sum.get("contract_ok"),
            "head_to_head_all_numeric_targets_achieved": h2h_sum.get("all_numeric_targets_achieved"),
            "veb_13_of_13_all_passed": veb13.get("all_passed"),
            "quality_ok": qual.get("ok"),
            "seek_30m_ok": s30.get("ok"),
            "chrome_250f_ok": chrome.get("ok"),
            "ci_macos_normal_passed": ci_mac.get("gate_passed"),
            "ci_macos_injected_blocked": not ci_mac_inj.get("gate_passed"),
            "ci_linux_normal_passed": ci_lin.get("gate_passed"),
            "ci_linux_injected_blocked": not ci_lin_inj.get("gate_passed"),
            "soak_macos_ok": soak_mac.get("ok"),
            "soak_linux_ok": soak_lin.get("ok"),
            "post_cutover_verified": checks.get("post_cutover_record_verified", False) if args.cutover_state == "post" else None,
        },
        "consistency_error_count": len(consistency_errors),
        "contract_error_count": len(contract_errors),
        "consistency_errors": consistency_errors,
        "contract_errors": contract_errors,
        "checks": checks,
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    if args.require_all_numeric_targets:
        return 0 if overall_ok else 1
    return 0 if contract_and_consistency_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

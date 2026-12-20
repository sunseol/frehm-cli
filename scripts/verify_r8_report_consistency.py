#!/usr/bin/env python3
"""Strict 3-tier cross-consistency & contract verifier for Frehm Rust R8 candidate.

Separates:
  1. `artifact_and_report_consistency_ok`: SHA-256 seals, CSV/JSON/report alignment,
     and immutability of installed R7 `.venv/bin/frehm` & R6 `rust/target/release/frehm`.
  2. `formal_suite_and_contract_ok`: 4-way H2H contracts (0 failures, 0 regressions vs R7/R6,
     0-LSB / quality / metadata / 1-bit corruption drill), formal R2 full suite vs fixed
     Python 65df470 (VEB 13/13, quality, 30m seek+SIGKILL, Chrome 250f, AI 12-turn 0-LSB),
     both-OS CI v3 normal & --inject-regression, both-OS Zero-Python 13 CLI, isolated rollback,
     and both-OS 30m+ continuous soaks.
  3. `all_numeric_targets_achieved` / `missed_numeric_targets`: never masks missed numeric
     targets as top-level `ok=true`.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_R8_DIR = REPO_ROOT / "runs/optimization/20261220-r8-review2"
R8_V1_DIR = REPO_ROOT / "runs/optimization/20261220-r8-candidate"
DEFAULT_REPORT = REPO_ROOT / "docs/frehm_r8_optimization_report.md"

EXPECTED_R6_SHA = "3d64d61b0114c83bf58dafa0e4ec6af35958c3efb375a1fec6235306f76a074f"
EXPECTED_R7_MAC_SHA = "850c3d31a49332b73e23b0dfb99385ebb1ab8561f7b3976be22c1c7b1ab6ccbf"
EXPECTED_R7_LIN_SHA = "aab97113631605b4a3d7df6f2c531dbb087a6b52b51fe31b54c7eb2ae8414bce"
EXPECTED_R8_V1_MAC_SHA = "a045a59fc9604dec15323acf27caca8502909115ceade26d2c1124b802e6242e"
EXPECTED_R8_V1_LIN_SHA = "b25c3095dc00e62c0a712d373a0f9cf54c7b8a889f59363152db84d17466871f"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def verify(r8_dir: Path, report_path: Path) -> dict[str, Any]:
    consistency_checks: dict[str, Any] = {}
    contract_checks: dict[str, Any] = {}

    def _c(name: str, ok: bool, detail: Any = None) -> None:
        consistency_checks[name] = {"ok": bool(ok), **({"detail": detail} if detail is not None else {})}

    def _k(name: str, ok: bool, detail: Any = None) -> None:
        contract_checks[name] = {"ok": bool(ok), **({"detail": detail} if detail is not None else {})}

    # --- Tier 1: Artifact, hash, immutability, SHA256SUMS, CSV/JSON, and report consistency ---
    r8_mac_bin = r8_dir / "packages/frehm-macos-arm64"
    r8_lin_bin = r8_dir / "packages/frehm-linux-aarch64"
    r8_mac_sha = _sha256_file(r8_mac_bin) if r8_mac_bin.is_file() else ""
    r8_lin_sha = _sha256_file(r8_lin_bin) if r8_lin_bin.is_file() else ""

    _c("r8_macos_binary_present", r8_mac_bin.is_file(), r8_mac_sha)
    _c("r8_linux_binary_present", r8_lin_bin.is_file(), r8_lin_sha)
    _c("r8_distinct_from_r7_and_r6", r8_mac_sha not in ("", EXPECTED_R6_SHA, EXPECTED_R7_MAC_SHA) and r8_lin_sha not in ("", EXPECTED_R7_LIN_SHA))

    # Immutability of installed R7 default & preserved R6/R7 artifacts
    venv_bin = REPO_ROOT / ".venv/bin/frehm"
    r6_rel_bin = REPO_ROOT / "rust/target/release/frehm"
    r6_bak = REPO_ROOT / "runs/optimization/20261220-r7-cutover/backup/frehm.r6.bak"
    r7_mac_pkg = REPO_ROOT / "runs/optimization/20261220-r7-review2/packages/frehm-macos-arm64"
    r7_lin_pkg = REPO_ROOT / "runs/optimization/20261220-r7-review2/packages/frehm-linux-aarch64"

    _c("installed_venv_frehm_still_r7", venv_bin.is_file() and _sha256_file(venv_bin) == EXPECTED_R7_MAC_SHA)
    _c("r6_target_release_unchanged", r6_rel_bin.is_file() and _sha256_file(r6_rel_bin) == EXPECTED_R6_SHA)
    _c("r6_backup_unchanged", r6_bak.is_file() and _sha256_file(r6_bak) == EXPECTED_R6_SHA)
    _c("r7_packages_unchanged", r7_mac_pkg.is_file() and _sha256_file(r7_mac_pkg) == EXPECTED_R7_MAC_SHA and r7_lin_pkg.is_file() and _sha256_file(r7_lin_pkg) == EXPECTED_R7_LIN_SHA)

    # SHA256SUMS verification (Review2 + preserved Review1 immutability)
    sums_path = r8_dir / "SHA256SUMS"
    if sums_path.is_file():
        p_sum = subprocess.run(["shasum", "-a", "256", "-c", "SHA256SUMS"], cwd=str(r8_dir), capture_output=True, text=True)
        n_lines = len([ln for ln in sums_path.read_text(encoding="utf-8").splitlines() if ln.strip()])
        _c("sha256sums_valid", p_sum.returncode == 0 and n_lines >= 100, {"count": n_lines, "rc": p_sum.returncode})
    else:
        _c("sha256sums_valid", False, "SHA256SUMS missing")

    v1_sums = R8_V1_DIR / "SHA256SUMS"
    if v1_sums.is_file():
        p_v1 = subprocess.run(["shasum", "-a", "256", "-c", "SHA256SUMS"], cwd=str(R8_V1_DIR), capture_output=True, text=True)
        v1_mac_ok = _sha256_file(R8_V1_DIR / "packages/frehm-macos-arm64") == EXPECTED_R8_V1_MAC_SHA
        v1_lin_ok = _sha256_file(R8_V1_DIR / "packages/frehm-linux-aarch64") == EXPECTED_R8_V1_LIN_SHA
        _c("r8_v1_archive_immutable", p_v1.returncode == 0 and v1_mac_ok and v1_lin_ok)
    else:
        _c("r8_v1_archive_immutable", False, "R8-v1 SHA256SUMS missing")

    # Load all core JSON reports
    h2h_sum = _load_json(r8_dir / "head_to_head/r8_head_to_head_summary.json")
    veb_j = _load_json(r8_dir / "head_to_head/veb_h2h_20rep.json")
    perf6_j = _load_json(r8_dir / "head_to_head/perf6_h2h_20rep.json")
    part_j = _load_json(r8_dir / "head_to_head/partial_h2h_b08_30rep.json")
    r2_sum = _load_json(r8_dir / "full_r2_suite/r2_nonsoak_summary.json")
    r2_qual = _load_json(r8_dir / "full_r2_suite/quality/quality_65df470_vs_rust_final.json")
    r2_veb = _load_json(r8_dir / "full_r2_suite/veb_13way/veb_3way_report.json")
    r2_30m = _load_json(r8_dir / "full_r2_suite/bench_30m_nonrepeating_seek/bench_30m_nonrepeating_seek_recovery.json")
    r2_chr = _load_json(r8_dir / "full_r2_suite/chrome_and_ai12/chrome_live_av/rust_chrome_250f_av_report.json")
    r2_ai = _load_json(r8_dir / "full_r2_suite/chrome_and_ai12/ai_12turn/ai_12turn_compare.json")
    ci_mac = _load_json(r8_dir / "ci_gate/rust_ci_gate_macos_r8.json")
    ci_mac_inj = _load_json(r8_dir / "ci_gate/rust_ci_gate_macos_r8_injected.json")
    ci_lin = _load_json(r8_dir / "ci_gate/rust_ci_gate_linux_r8.json")
    ci_lin_inj = _load_json(r8_dir / "ci_gate/rust_ci_gate_linux_r8_injected.json")
    soak_mac = _load_json(r8_dir / "soak_30m_rust_macos/soak_30m_summary.json")
    soak_lin = _load_json(r8_dir / "soak_30m_rust_linux/soak_30m_summary.json")
    rollback = _load_json(r8_dir / "clean_install/r8_isolated_cutover_rollback_drill.json")
    b01_alt_path = r8_dir / "b01_alt_experiment/b01_r8_alternatives.json"
    if not b01_alt_path.is_file():
        b01_alt_path = R8_V1_DIR / "b01_alt_experiment/b01_r8_alternatives.json"
    b01_alt = _load_json(b01_alt_path)

    # Hash alignment across all JSON artifacts
    _c(
        "macos_hash_aligned_across_reports",
        all(
            x == r8_mac_sha
            for x in (
                h2h_sum.get("r8_binary_sha256"),
                veb_j.get("binary_sha256", {}).get("r8"),
                perf6_j.get("binary_sha256", {}).get("r8"),
                part_j.get("binary_sha256", {}).get("r8"),
                r2_sum.get("rust_binary_sha256"),
                r2_qual.get("rust_binary_sha256"),
                r2_30m.get("rust_binary_sha256"),
                r2_ai.get("rust_binary_sha256"),
                ci_mac.get("rust_binary_sha256"),
                ci_mac_inj.get("rust_binary_sha256"),
                soak_mac.get("binary_sha256"),
                rollback.get("r8_candidate_sha256"),
            )
        ),
    )
    _c(
        "linux_hash_aligned_across_reports",
        all(
            x == r8_lin_sha
            for x in (
                ci_lin.get("rust_binary_sha256"),
                ci_lin_inj.get("rust_binary_sha256"),
                soak_lin.get("binary_sha256"),
            )
        ),
    )

    # CSV row counts & hash verification
    for csv_name, min_rows in (
        ("head_to_head/veb_h2h_20rep.csv", 700),
        ("head_to_head/perf6_h2h_20rep.csv", 480),
        ("head_to_head/partial_h2h_b08_30rep.csv", 340),
    ):
        cp = r8_dir / csv_name
        with cp.open("r", encoding="utf-8", newline="") as f:
            rows = list(csv.DictReader(f))
        r8_rows = [r for r in rows if r.get("engine") == "r8"]
        _c(
            f"csv_consistent_{cp.stem}",
            len(rows) >= min_rows and len(r8_rows) > 0 and all(r.get("binary_sha256") == r8_mac_sha for r in r8_rows),
            {"total_rows": len(rows), "r8_rows": len(r8_rows)},
        )

    # Report markdown text cross-check against real JSON metrics
    rep_txt = report_path.read_text(encoding="utf-8") if report_path.is_file() else ""
    b09_veb_val = f"{veb_j['scenarios']['B09_CPU']['engines']['r8']['median_wall_s']:.4f}"
    b09_4k_val = f"{perf6_j['scenarios']['B09_4K_CPU']['engines']['r8']['median_wall_s']:.4f}"
    b01_val = f"{perf6_j['scenarios']['B01']['engines']['r8']['median_wall_s']:.4f}"
    b08_rss_val = f"{part_j['scenarios']['VEB_B08_move_5of6']['engines']['r8']['median_tree_rss_mib']:.3f}"
    required_snippets = [
        r8_mac_sha,
        r8_lin_sha,
        EXPECTED_R7_MAC_SHA,
        EXPECTED_R6_SHA,
        b09_veb_val,
        b09_4k_val,
        b01_val,
        b08_rss_val,
        f"{soak_mac['total_iterations']:,}",
        f"{soak_lin['total_iterations']:,}",
        "B01_HD_uncached_vs_R7",
    ]
    missing_snips = [s for s in required_snippets if s not in rep_txt]
    _c("report_text_matches_json_metrics", len(missing_snips) == 0, {"missing": missing_snips})
    _c("b01_alternatives_recorded", len(b01_alt.get("rejected_alternatives", [])) >= 4)

    archive_log = r8_dir / "cli_and_static/clean_git_archive_build_and_test.log"
    rust1100_log = r8_dir / "cli_and_static/linux_rust_1_100_clippy_fmt_test.log"
    _c("clean_git_archive_verified", archive_log.is_file() and "21 passed" in archive_log.read_text(encoding="utf-8") and "[100%]" in archive_log.read_text(encoding="utf-8"))
    _c("linux_rust_1_100_precheck_ok", rust1100_log.is_file() and "RUST_LATEST_1_100_CI_PRECHECK_OK=1" in rust1100_log.read_text(encoding="utf-8"))

    # --- Tier 2: Formal suite & functional/quality/safety contracts ---
    _k("h2h_contract_ok", bool(h2h_sum.get("contract_ok")))
    _k("h2h_zero_r7_regressions", bool(h2h_sum.get("r7_no_regression_ok")) and len(h2h_sum.get("r7_regressions", [])) == 0)
    _k("h2h_zero_r6_regressions", bool(h2h_sum.get("r6_no_regression_ok")) and len(h2h_sum.get("r6_regressions", [])) == 0)
    _k("h2h_b08_30_pairs_verified", part_j.get("b08_repeats", 0) >= 30 and part_j["scenarios"]["VEB_B08_move_5of6"]["engines"]["r8"]["n_passed"] >= 30)
    _k("h2h_b08_1bit_corruption_drill", bool(part_j.get("b08_1bit_corruption_drill_r8", {}).get("ok")))
    _k("r2_nonsoak_summary_ok", bool(r2_sum.get("ok")))
    _k("r2_quality_parity_ok", bool(r2_qual.get("ok")))
    _k("r2_veb_13way_all_passed", bool(r2_veb.get("all_passed")) and len(r2_veb.get("scenarios", {})) == 13)
    _k("r2_30m_seek_sigkill_ok", bool(r2_30m.get("ok")))
    _k("r2_chrome_250f_ok", bool(r2_chr.get("ok")))
    ai_eq = r2_ai.get("equivalence", {})
    _k(
        "r2_ai_12turn_0lsb_pcm_state_ok",
        bool(r2_ai.get("ok"))
        and bool(ai_eq.get("video_0lsb_exact_match"))
        and float(ai_eq.get("audio_pcm_max_abs_diff", 1.0)) == 0.0
        and bool(ai_eq.get("full_semantic_state_match")),
    )
    _k("ci_v3_macos_normal_pass", bool(ci_mac.get("gate_passed")) and ci_mac.get("violation_count") == 0)
    _k("ci_v3_macos_injected_blocked", ci_mac_inj.get("gate_passed") is False and ci_mac_inj.get("violation_count", 0) >= 1)
    _k("ci_v3_linux_normal_pass", bool(ci_lin.get("gate_passed")) and ci_lin.get("violation_count") == 0)
    _k("ci_v3_linux_injected_blocked", ci_lin_inj.get("gate_passed") is False and ci_lin_inj.get("violation_count", 0) >= 1)

    mac_clean = (r8_dir / "clean_install/macos_clean_install.log").read_text(encoding="utf-8")
    lin_clean = (r8_dir / "clean_install/linux_python_free_clean_install.log").read_text(encoding="utf-8")
    _k("macos_zero_python_13_cli_pass", "MACOS_PYTHON_FREE_13_CLI_ALL_PASS=1" in mac_clean)
    _k("linux_zero_python_13_cli_pass", "PYTHON_ABSENT_CONFIRMED=1" in lin_clean and "LINUX_PYTHON_FREE_13_CLI_ALL_PASS=1" in lin_clean)
    _k("isolated_rollback_drill_ok", bool(rollback.get("ok")) and bool(rollback.get("venv_frehm_unchanged")))

    _k(
        "soak_30m_macos_ok",
        bool(soak_mac.get("ok"))
        and float(soak_mac.get("total_duration_s", 0.0)) >= 1800.0
        and soak_mac.get("failures") == 0
        and soak_mac.get("rss_omissions") == 0
        and soak_mac.get("total_orphans") == 0
        and bool(soak_mac.get("same_input_deterministic")),
    )
    _k(
        "soak_30m_linux_ok",
        bool(soak_lin.get("ok"))
        and float(soak_lin.get("total_duration_s", 0.0)) >= 1800.0
        and soak_lin.get("failures") == 0
        and soak_lin.get("rss_omissions") == 0
        and soak_lin.get("total_orphans") == 0
        and bool(soak_lin.get("same_input_deterministic")),
    )

    # --- Tier 3: Numeric targets (strictly separated; never masked) ---
    targets = h2h_sum.get("r8_targets", {})
    missed_targets = [k for k, v in targets.items() if not v.get("achieved")]
    all_targets_ok = len(missed_targets) == 0 and len(targets) == 5

    consistency_ok = all(v["ok"] for v in consistency_checks.values())
    contract_ok = all(v["ok"] for v in contract_checks.values())

    return {
        "ok": bool(consistency_ok and contract_ok and all_targets_ok),
        "artifact_and_report_consistency_ok": consistency_ok,
        "formal_suite_and_contract_ok": contract_ok,
        "all_numeric_targets_achieved": all_targets_ok,
        "numeric_targets_summary": f"{len(targets) - len(missed_targets)}/{len(targets)}",
        "missed_numeric_targets": missed_targets,
        "r8_macos_binary_sha256": r8_mac_sha,
        "r8_linux_binary_sha256": r8_lin_sha,
        "installed_venv_frehm_sha256": _sha256_file(venv_bin) if venv_bin.is_file() else "",
        "consistency_checks": consistency_checks,
        "contract_checks": contract_checks,
        "r8_targets": {k: {"achieved": v.get("achieved"), "actual_pct": v.get("actual_pct")} for k, v in targets.items()},
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Verify Frehm R8 candidate report, hashes, contracts, and numeric targets")
    ap.add_argument("--r8-dir", type=Path, default=DEFAULT_R8_DIR)
    ap.add_argument("--report", type=Path, default=DEFAULT_REPORT)
    ap.add_argument("--allow-missed-numeric-targets", action="store_true", help="Exit 0 if consistency and formal contracts pass even when a numeric target is disclosed as missed")
    args = ap.parse_args()

    res = verify(args.r8_dir.resolve(), args.report.resolve())
    print(json.dumps(res, ensure_ascii=False, indent=2))
    if not res["artifact_and_report_consistency_ok"] or not res["formal_suite_and_contract_ok"]:
        return 1
    if not res["all_numeric_targets_achieved"]:
        return 0 if args.allow_missed_numeric_targets else 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

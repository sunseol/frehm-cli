#!/usr/bin/env python3
"""Automated consistency verifier across the current final candidate run (default: `20261220-rust-final-r6`),
its raw CSVs, raw JSONs, binary & tarball hashes, SHA256SUMS, preserved historical R2~R5 SHA256SUMS,
and `docs/frehm_rust_migration_report.md`.

Supports both pre-cutover (`--cutover-state pre`, default: `.venv/bin/frehm` is original Python wrapper)
and post-cutover (`--cutover-state post`: `.venv/bin/frehm` matches target Rust binary & backup preserved).
Fails loudly on ANY discrepancy!
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import statistics
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
RUNS_ROOT = REPO_ROOT / "runs" / "rust-migration"
DEFAULT_FINAL_RUN_ID = "20261220-rust-final-r6"
PRESERVED_HISTORICAL_RUNS = (
    "20261219-rust-review-r2",
    "20261220-rust-ci-r3",
    "20261220-rust-ci-r4",
    "20261220-py-b09-r5",
)
BACKUP_PY_WRAPPER = (
    RUNS_ROOT
    / "20261219-rust-migration"
    / "stage5_final"
    / "pre_cutover_backup"
    / "frehm.python.bak"
)
PY_MACOS_SOAK_65DF470 = (
    RUNS_ROOT
    / "20261219-rust-migration"
    / "stage5_final"
    / "soak_30m_python_macos"
    / "soak_30m_summary.json"
)
PY_LINUX_SOAK_65DF470 = (
    RUNS_ROOT
    / "20261219-rust-review-r2"
    / "soak_30m_python_linux"
    / "soak_30m_summary.json"
)
REPORT_MD = REPO_ROOT / "docs" / "frehm_rust_migration_report.md"
EXPECTED_PY_WRAPPER_SHA = "cbdeba7a1f72699c3bf8c9b7d2e5f2ab3d6eb4278c74e61a518220e756f2c5e2"


def _sha256(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _verify_sha256sums_file(run_dir: Path, label: str, errors: list[str]) -> int:
    sums_path = run_dir / "SHA256SUMS"
    if not sums_path.is_file():
        errors.append(f"[{label}] Missing SHA256SUMS: {sums_path}")
        return 0
    verified = 0
    for line in sums_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        expected_hash, rel = line.split("  ", 1)
        fpath = run_dir / rel
        if not fpath.is_file():
            errors.append(f"[{label}] SHA256SUMS missing file: {rel}")
        elif _sha256(fpath) != expected_hash:
            errors.append(f"[{label}] SHA256SUMS hash mismatch: {rel}")
        else:
            verified += 1
    return verified


def _check_csv_vs_json(csv_path: Path, json_path: Path, label: str, errors: list[str]) -> None:
    jdata = json.loads(json_path.read_text(encoding="utf-8"))
    by_sc_eng: dict[tuple[str, str], list[float]] = {}
    with csv_path.open("r", encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            if str(row.get("is_warmup", "")).lower() in ("true", "1"):
                continue
            sc = row["scenario"]
            eng = row["engine"]
            by_sc_eng.setdefault((sc, eng), []).append(float(row["wall_s"]))

    for sc, sdata in jdata["scenarios"].items():
        for eng, edata in sdata["engines"].items():
            if not isinstance(edata, dict) or "median_wall_s" not in edata:
                continue
            vals = by_sc_eng.get((sc, eng), [])
            if not vals:
                errors.append(f"[{label}] Missing CSV rows for {sc}/{eng}")
                continue
            csv_med = round(statistics.median(vals), 4)
            json_med = round(float(edata["median_wall_s"]), 4)
            if abs(csv_med - json_med) > 0.0002:
                errors.append(f"[{label}] CSV vs JSON mismatch for {sc}/{eng}: csv={csv_med} json={json_med}")


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Verify consistency across final candidate CSVs, JSONs, SHA256SUMS, preserved R2-R5 checksums, and report."
    )
    ap.add_argument(
        "--final-run-id",
        default=DEFAULT_FINAL_RUN_ID,
        help=f"Final candidate run ID under runs/rust-migration/ (default: {DEFAULT_FINAL_RUN_ID})",
    )
    ap.add_argument(
        "--cutover-state",
        choices=("pre", "post"),
        default="pre",
        help="pre: expect .venv/bin/frehm to be original Python wrapper; post: expect .venv/bin/frehm to match target Rust binary",
    )
    ap.add_argument(
        "--target-rust-bin",
        default=str(REPO_ROOT / "rust" / "target" / "release" / "frehm"),
        help="Path to current candidate/target Rust release binary",
    )
    args = ap.parse_args()

    errors: list[str] = []
    final_dir = RUNS_ROOT / args.final_run_id
    if not final_dir.is_dir():
        errors.append(f"Missing final run directory: {final_dir}")
        print("\n".join(errors), file=sys.stderr)
        return 1

    md = REPORT_MD.read_text(encoding="utf-8")
    if args.final_run_id not in md:
        errors.append(f"Report missing final run-id '{args.final_run_id}'")

    # 1. Verify final candidate macOS & Linux binary & tarball hashes match release binary and report
    mac_bin = final_dir / "packages" / "frehm-macos-arm64"
    lin_bin = final_dir / "packages" / "frehm-linux-aarch64"
    mac_tar = final_dir / "packages" / "frehm-0.1.0-macos-arm64.tar.gz"
    lin_tar = final_dir / "packages" / "frehm-0.1.0-linux-aarch64.tar.gz"
    rel_bin = Path(args.target_rust_bin).resolve()

    mac_sha = _sha256(mac_bin)
    lin_sha = _sha256(lin_bin)
    mac_tar_sha = _sha256(mac_tar)
    lin_tar_sha = _sha256(lin_tar)
    rel_sha = _sha256(rel_bin) if rel_bin.is_file() else ""

    if rel_sha != mac_sha:
        errors.append(f"Release binary SHA {rel_sha} != final packaged macOS binary SHA {mac_sha}")
    for label, hval in (
        ("macOS binary", mac_sha),
        ("Linux binary", lin_sha),
        ("macOS tarball", mac_tar_sha),
        ("Linux tarball", lin_tar_sha),
    ):
        if hval not in md:
            errors.append(f"Report missing final {label} SHA {hval}")

    mac_json_paths = [
        final_dir / "quality" / "quality_65df470_vs_rust_final.json",
        final_dir / "bench_veb_20rep" / "bench_veb_singleshot_20rep.json",
        final_dir / "bench_perf_uncached_6sc" / "bench_perf_uncached_6sc_20rep.json",
        final_dir / "bench_partial_fair" / "bench_partial_fair_10rep.json",
        final_dir / "bench_30m_nonrepeating_seek" / "bench_30m_nonrepeating_seek_recovery.json",
        final_dir / "chrome_and_ai12" / "chrome_live_av" / "rust_chrome_250f_av_report.json",
        final_dir / "chrome_and_ai12" / "ai_12turn" / "ai_12turn_compare.json",
        final_dir / "clean_install" / "macos_clean_install_report.json",
        final_dir / "ci_gate" / "rust_ci_gate_macos.json",
        final_dir / "soak_30m_rust_macos" / "soak_30m_summary.json",
        final_dir / "cutover_isolated_drill.json",
        final_dir / "r2_nonsoak_summary.json",
    ]
    for jp in mac_json_paths:
        d = json.loads(jp.read_text(encoding="utf-8"))
        sha = d.get("rust_binary_sha256") or d.get("binary_sha256") or d.get("rust_release_bin_sha256")
        if sha != mac_sha:
            errors.append(f"[FINAL] macOS SHA mismatch in {jp.relative_to(final_dir)}: got {sha}, expected {mac_sha}")
        if "ok" in d and d["ok"] is not True:
            errors.append(f"[FINAL] Expected ok=True in {jp.relative_to(final_dir)}")
        if "gate_passed" in d and d["gate_passed"] is not True:
            errors.append(f"[FINAL] Expected gate_passed=True in {jp.relative_to(final_dir)}")

    lin_json_paths = [
        final_dir / "clean_install" / "linux_clean_install_report.json",
        final_dir / "ci_gate" / "rust_ci_gate_linux_docker.json",
        final_dir / "soak_30m_rust_linux" / "soak_30m_summary.json",
    ]
    for jp in lin_json_paths:
        d = json.loads(jp.read_text(encoding="utf-8"))
        sha = d.get("rust_binary_sha256") or d.get("binary_sha256")
        if sha != lin_sha:
            errors.append(f"[FINAL] Linux SHA mismatch in {jp.relative_to(final_dir)}: got {sha}, expected {lin_sha}")
        if "ok" in d and d["ok"] is not True:
            errors.append(f"[FINAL] Expected ok=True in {jp.relative_to(final_dir)}")
        if "gate_passed" in d and d["gate_passed"] is not True:
            errors.append(f"[FINAL] Expected gate_passed=True in {jp.relative_to(final_dir)}")

    # Verify --inject-regression guard blocked
    inj = json.loads((final_dir / "ci_gate" / "rust_ci_gate_macos_inject_regression.json").read_text(encoding="utf-8"))
    if inj.get("gate_passed") is not False or int(inj.get("violation_count", 0)) < 2:
        errors.append("[FINAL] Inject-regression CI gate did not block as expected")

    # Verify VEB 13/13 all pass across all 3 engines
    v13 = json.loads((final_dir / "veb_13way" / "veb_3way_report.json").read_text(encoding="utf-8"))
    for sc, sdata in v13["scenarios"].items():
        for eng in ("python-ref", "rust", "ffmpeg"):
            if not sdata["engines"][eng]["passed"]:
                errors.append(f"[FINAL VEB13] {sc}/{eng} did not pass")

    # 2. Verify final CSV medians == JSON medians for both 20-rep benchmarks
    _check_csv_vs_json(
        final_dir / "bench_veb_20rep" / "bench_veb_singleshot_20rep.csv",
        final_dir / "bench_veb_20rep" / "bench_veb_singleshot_20rep.json",
        "FINAL_VEB_20REP",
        errors,
    )
    _check_csv_vs_json(
        final_dir / "bench_perf_uncached_6sc" / "bench_perf_uncached_6sc_20rep.csv",
        final_dir / "bench_perf_uncached_6sc" / "bench_perf_uncached_6sc_20rep.json",
        "FINAL_PERF_UNCACHED_6SC",
        errors,
    )

    # 3. Verify key numbers from final raw JSONs appear verbatim in REPORT_MD
    v20 = json.loads((final_dir / "bench_veb_20rep" / "bench_veb_singleshot_20rep.json").read_text(encoding="utf-8"))
    for sc, sdata in v20["scenarios"].items():
        for eng, edata in sdata["engines"].items():
            if isinstance(edata, dict) and "median_wall_s" in edata:
                tok = f"{edata['median_wall_s']:.4f}s"
                if tok not in md:
                    errors.append(f"[FINAL VEB_20REP] median {sc}/{eng}={tok} not found in report")

    p6 = json.loads((final_dir / "bench_perf_uncached_6sc" / "bench_perf_uncached_6sc_20rep.json").read_text(encoding="utf-8"))
    for sc, sdata in p6["scenarios"].items():
        for eng, edata in sdata["engines"].items():
            if isinstance(edata, dict) and "median_wall_s" in edata:
                tok = f"{edata['median_wall_s']:.4f}s"
                if tok not in md:
                    errors.append(f"[FINAL PERF_6SC] median {sc}/{eng}={tok} not found in report")

    pf = json.loads((final_dir / "bench_partial_fair" / "bench_partial_fair_10rep.json").read_text(encoding="utf-8"))
    for sc in ("B07", "B08"):
        for eng, ed in pf["veb_partial_b07_b08"]["scenarios"][sc]["engines"].items():
            for fld in ("median_partial_s", "median_move_s", "median_restore_s"):
                if fld in ed:
                    tok = f"{ed[fld]:.4f}s"
                    if tok not in md:
                        errors.append(f"[FINAL PARTIAL VEB] {sc}/{eng}/{fld}={tok} not found in report")
    for sc in ("B07_HD_300f", "B08_HD_180f"):
        for eng, ed in pf["fair_hd_1280x720_partial"][sc]["engines"].items():
            for fld in ("median_partial_s", "median_move_s", "median_restore_s"):
                if fld in ed:
                    tok = f"{ed[fld]:.4f}s"
                    if tok not in md:
                        errors.append(f"[FINAL PARTIAL HD] {sc}/{eng}/{fld}={tok} not found in report")

    s30 = json.loads((final_dir / "bench_30m_nonrepeating_seek" / "bench_30m_nonrepeating_seek_recovery.json").read_text(encoding="utf-8"))
    for val_str in (f"{s30['cold_first_visit_max_ms']:.3f}ms", f"{s30['cold_first_visit_median_ms']:.3f}ms"):
        if val_str not in md:
            errors.append(f"[FINAL 30M_SEEK] metric '{val_str}' not found in report")

    ch = json.loads((final_dir / "chrome_and_ai12" / "chrome_live_av" / "rust_chrome_250f_av_report.json").read_text(encoding="utf-8"))
    for val_str in (
        f"{ch['cli_unpaced_250f_hd']['achieved_fps']:.2f} fps",
        f"{ch['browser_chrome_250f_hd']['av_clock_diff_p95_ms']:.3f}ms",
    ):
        if val_str not in md:
            errors.append(f"[FINAL CHROME] metric '{val_str}' not found in report")

    ai = json.loads((final_dir / "chrome_and_ai12" / "ai_12turn" / "ai_12turn_compare.json").read_text(encoding="utf-8"))
    for val_str in (
        f"{ai['engines']['python-ref']['total_12turn_wall_s']:.4f}s",
        f"{ai['engines']['rust']['total_12turn_wall_s']:.4f}s",
        f"{ai['speedup_python_over_rust_12turn']:.3f}x",
    ):
        if val_str not in md:
            errors.append(f"[FINAL AI12] metric '{val_str}' not found in report")

    soak_checks = [
        ("rust-macos", final_dir / "soak_30m_rust_macos" / "soak_30m_summary.json"),
        ("rust-linux-docker", final_dir / "soak_30m_rust_linux" / "soak_30m_summary.json"),
        ("python-macos", PY_MACOS_SOAK_65DF470),
        ("python-linux-docker", PY_LINUX_SOAK_65DF470),
    ]
    for name, sp in soak_checks:
        sd = json.loads(sp.read_text(encoding="utf-8"))
        if not sd.get("ok"):
            errors.append(f"[FINAL SOAK] {name} not ok!")
        expected_tokens = [
            f"{sd['total_duration_s']:.2f}s",
            f"{sd['total_iterations']:,}",
            f"{sd['tree_rss_mib_max']:.2f} MiB",
        ]
        if "same_input_hash_verified_count" in sd and "same_input_total_iters" in sd:
            expected_tokens.append(f"{sd['same_input_hash_verified_count']} / {sd['same_input_total_iters']:,}")
        for val_str in expected_tokens:
            if val_str not in md:
                errors.append(f"[FINAL SOAK] {name} metric '{val_str}' not found in report")

    # 3b. Verify libav_shim.c actual line count matches report
    shim_lines = len(
        (REPO_ROOT / "rust" / "crates" / "frehm-core" / "src" / "libav_shim.c").read_text(encoding="utf-8").splitlines()
    )
    if f"{shim_lines}줄" not in md:
        errors.append(f"Report does not record actual libav_shim.c line count ({shim_lines}줄)")

    # 4. Verify FINAL SHA256SUMS + preserved historical R2~R5 SHA256SUMS
    final_sums_count = _verify_sha256sums_file(final_dir, args.final_run_id, errors)
    hist_sums: dict[str, int] = {}
    for hrun in PRESERVED_HISTORICAL_RUNS:
        hdir = RUNS_ROOT / hrun
        if hdir.is_dir():
            hist_sums[hrun] = _verify_sha256sums_file(hdir, hrun, errors)

    # 5. Verify .venv/bin/frehm according to --cutover-state (pre vs post)
    venv_frehm = REPO_ROOT / ".venv" / "bin" / "frehm"
    venv_sha = _sha256(venv_frehm)
    if args.cutover_state == "pre":
        if venv_sha != EXPECTED_PY_WRAPPER_SHA:
            errors.append(f"[pre-cutover] .venv/bin/frehm SHA {venv_sha} != original Python wrapper {EXPECTED_PY_WRAPPER_SHA}")
    else:
        if not rel_sha or venv_sha != rel_sha:
            errors.append(f"[post-cutover] .venv/bin/frehm SHA {venv_sha} != target Rust binary {rel_sha}")
        if not BACKUP_PY_WRAPPER.is_file() or _sha256(BACKUP_PY_WRAPPER) != EXPECTED_PY_WRAPPER_SHA:
            errors.append(f"[post-cutover] Python wrapper backup missing or altered: {BACKUP_PY_WRAPPER}")

    if errors:
        print("CONSISTENCY CHECK FAILED:", file=sys.stderr)
        for e in errors:
            print("  -", e, file=sys.stderr)
        return 1

    print(
        json.dumps(
            {
                "ok": True,
                "final_run_id": args.final_run_id,
                "cutover_state": args.cutover_state,
                "final_macos_sha256": mac_sha,
                "final_linux_sha256": lin_sha,
                "final_macos_tarball_sha256": mac_tar_sha,
                "final_linux_tarball_sha256": lin_tar_sha,
                "current_release_sha256": rel_sha,
                "venv_frehm_sha256": venv_sha,
                "libav_shim_c_lines": shim_lines,
                "csv_json_report_discrepancies": 0,
                "final_sha256sums_verified_files": final_sums_count,
                "preserved_historical_sha256sums_verified": hist_sums,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

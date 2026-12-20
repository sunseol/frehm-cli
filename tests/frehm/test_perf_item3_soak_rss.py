from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import threading
from pathlib import Path

import psutil


def _load_soak_module():
    p = Path(__file__).resolve().parents[2] / "scripts" / "run_frehm_soak_30m.py"
    spec = importlib.util.spec_from_file_location("run_frehm_soak_30m", p)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_rss_measurement_evaluator_distinguishes_omission_vs_real_zero() -> None:
    mod = _load_soak_module()
    ok, status = mod.evaluate_rss_measurement(
        sample_count=0, child_peak_rss_mib=0.0, tree_peak_rss_mib=0.0, expected_children=True
    )
    assert ok is False and status == "unmeasured_no_samples"

    ok, status = mod.evaluate_rss_measurement(
        sample_count=5, child_peak_rss_mib=0.0, tree_peak_rss_mib=120.0, expected_children=True
    )
    assert ok is False and status == "omission_zero_child_rss"

    ok, status = mod.evaluate_rss_measurement(
        sample_count=5, child_peak_rss_mib=0.0, tree_peak_rss_mib=120.0, expected_children=False
    )
    assert ok is True and status == "zero_no_children"

    ok, status = mod.evaluate_rss_measurement(
        sample_count=20, child_peak_rss_mib=410.5, tree_peak_rss_mib=530.2, expected_children=True
    )
    assert ok is True and status == "measured"


def test_soak_all_5_workloads_record_nonzero_child_and_tree_rss_crosschecked_with_independent_sampler(tmp_path: Path) -> None:
    """Run all 5 soak workloads (incl. concurrency_and_cas & sigkill_and_corrupt_recovery) and cross-check
    internal tree RSS telemetry against an independent external psutil tree sampler."""
    soak_script = Path(__file__).resolve().parents[2] / "scripts" / "run_frehm_soak_30m.py"
    ev_dir = tmp_path / "soak_ev"

    proc = subprocess.Popen(
        [sys.executable, str(soak_script), "--duration-seconds", "1", "--evidence-dir", str(ev_dir)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    ext_stop = threading.Event()
    ext_peak_tree_mib = 0.0
    ext_peak_child_mib = 0.0
    ext_samples = 0

    def _ext_sampler() -> None:
        nonlocal ext_peak_tree_mib, ext_peak_child_mib, ext_samples
        while not ext_stop.is_set() and proc.poll() is None:
            try:
                root = psutil.Process(proc.pid)
                p_rss = int(root.memory_info().rss)
                c_rss = 0
                for ch in root.children(recursive=True):
                    try:
                        c_rss += int(ch.memory_info().rss)
                    except psutil.Error:
                        pass
                ext_peak_child_mib = max(ext_peak_child_mib, c_rss / (1024.0 * 1024.0))
                ext_peak_tree_mib = max(ext_peak_tree_mib, (p_rss + c_rss) / (1024.0 * 1024.0))
                ext_samples += 1
            except psutil.Error:
                pass
            ext_stop.wait(0.01)

    t = threading.Thread(target=_ext_sampler, daemon=True)
    t.start()
    so, se = proc.communicate(timeout=180)
    ext_stop.set()
    t.join(timeout=2.0)

    assert proc.returncode == 0, f"Soak failed:\nSTDOUT:\n{so}\nSTDERR:\n{se}"
    summary = json.loads((ev_dir / "soak_summary.json").read_text(encoding="utf-8"))
    assert summary["ok"] is True
    assert summary["failures"] == 0
    res = summary["resources"]
    assert res["rss_unit"] == "MiB"
    assert res["rss_omissions"] == 0

    # Every single one of the 5 workload kinds MUST have been executed and measured with child_peak_rss > 0
    rows = [json.loads(line) for line in (ev_dir / "soak_iterations.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) >= 8
    seen_kinds = set()
    for row in rows:
        seen_kinds.add(row["kind"])
        assert row["ok"] is True, row
        assert row["rss_unit"] == "MiB"
        assert row["rss_sample_count"] >= 1, row
        assert row["rss_measurement_status"] == "measured", row
        assert row["child_peak_rss_mib"] > 0.0, f"Omitted child RSS on {row['kind']}: {row}"
        assert row["tree_peak_rss_mib"] >= row["parent_peak_rss_mib"], row

    expected_kinds = {
        "determinism",
        "variable_edit_cache",
        "long_multiclip_16",
        "concurrency_and_cas",
        "sigkill_and_corrupt_recovery",
    }
    assert seen_kinds == expected_kinds
    for k in expected_kinds:
        bk = res["by_kind"][k]
        assert bk["count"] >= 1 and bk["rss_omissions"] == 0
        assert bk["child_peak_rss_min_mib"] > 0.0, f"{k} had 0 child RSS: {bk}"
        assert bk["tree_peak_rss_max_mib"] > 0.0, f"{k} had 0 tree RSS: {bk}"

    # Cross-check against independent external sampler (internal tree peak must capture >= 65% of external peak)
    assert ext_samples >= 20
    assert res["tree_peak_rss_max_mib"] >= ext_peak_tree_mib * 0.65, (
        f"Internal tree RSS {res['tree_peak_rss_max_mib']} MiB severely under-reported vs external {ext_peak_tree_mib:.2f} MiB"
    )

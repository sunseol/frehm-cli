"""Stage 0 verification tests for the independent 3-way VEB comparator (python-ref vs rust vs ffmpeg)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path


def _load_compare_module():
    path = Path(__file__).resolve().parents[2] / "scripts" / "run_rust_migration_compare.py"
    spec = importlib.util.spec_from_file_location("run_rust_migration_compare", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_comparator_fault_injections_all_fail_explicitly() -> None:
    """Missing Rust binary, wrong target, missing chunks_reused, corrupt output, and missing result must all FAIL."""
    mod = _load_compare_module()
    res = mod.run_self_test_faults()
    assert res["ok"] is True, f"Fault injection self-test failed: {res}"
    for key in (
        "missing_rust_binary_rejected",
        "wrong_target_binary_rejected",
        "missing_chunks_reused_rejected",
        "corrupt_output_rejected",
        "missing_result_file_rejected",
    ):
        assert res["checks"][key] is True


def test_paired_ratio_bootstrap_ci_verdicts() -> None:
    """Bootstrap CI must classify strictly: ci_low > 1 => SUPERIOR, ci_high < 1 => INFERIOR, spans 1 => INCONCLUSIVE."""
    mod = _load_compare_module()
    sup = mod.compute_paired_ratio_bootstrap([2.0] * 20, [1.0] * 20, num_resamples=2000)
    assert sup["verdict"] == "SUPERIOR" and sup["ci95_low"] > 1.0

    inf = mod.compute_paired_ratio_bootstrap([0.5] * 20, [1.0] * 20, num_resamples=2000)
    assert inf["verdict"] == "INFERIOR" and inf["ci95_high"] < 1.0

    inc = mod.compute_paired_ratio_bootstrap(
        [0.9, 1.1] * 10,
        [1.0, 1.0] * 10,
        num_resamples=2000,
    )
    assert inc["verdict"] == "INCONCLUSIVE"

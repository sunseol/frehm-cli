"""Fast unit/smoke test for the dedicated B10 soak runner (2s cap; never forces 30m soak into pytest)."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_soak_module():
    spec = importlib.util.spec_from_file_location("run_b10_soak", REPO_ROOT / "scripts" / "run_b10_soak.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_b10_soak_runner_records_parent_child_rss_fds_temp_cleanup_and_caps(tmp_path: Path) -> None:
    mod = _load_soak_module()
    sp = mod.run_b10_soak(
        output_dir=tmp_path / "mini_soak",
        target_duration_s=1.2,
        frames_per_job=15,
        preset="veryfast",
        max_parent_rss_mb=1024.0,
        max_child_rss_mb=1024.0,
        max_open_fds=512,
    )
    assert sp.is_file()
    summary = json.loads(sp.read_text(encoding="utf-8"))
    assert summary["passed"] is True
    assert summary["actual_duration_s"] >= 1.2
    assert summary["same_input_count"] >= 1
    assert summary["diverse_project_count"] >= 1
    assert summary["total_failures"] == 0
    assert summary["same_input_unique_hashes_count"] == 1
    assert summary["temp_files_remaining_after_run"] == 0
    assert summary["parent_rss_mb"]["max"] > 0
    assert summary["child_peak_rss_mb"]["max"] > 0

    jsonl = Path(summary["raw_jsonl_path"])
    assert jsonl.is_file()
    rows = [json.loads(line) for line in jsonl.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == summary["total_iterations"]
    assert all("parent_rss_mb" in r and "child_peak_rss_mb" in r and "parent_open_fds" in r for r in rows)

    # Cap breach test: artificially tight max_parent_rss_mb=0.1 must abort safely
    sp_cap = mod.run_b10_soak(
        output_dir=tmp_path / "cap_soak",
        target_duration_s=5.0,
        frames_per_job=15,
        preset="veryfast",
        max_parent_rss_mb=0.1,
    )
    cap_sum = json.loads(sp_cap.read_text(encoding="utf-8"))
    assert cap_sum["passed"] is False
    assert cap_sum["aborted_early"] is True
    assert cap_sum["cap_breaches"][0]["cap"] == "max_parent_rss_mb"

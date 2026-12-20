"""T07 unit tests for separated instrumentation, psutil process-tree sampling, and overhead."""

from __future__ import annotations

import subprocess
import sys

import pytest

from veb.metrics import (
    MetricRecord,
    ProcessTreeProfiler,
    collect_environment_snapshot,
    compute_measurement_overhead_pct,
)


class TestMetricRecordAndOverhead:
    def test_null_metric_requires_missing_reason(self) -> None:
        rec = MetricRecord(
            metric="gpu_power_w",
            value=None,
            unit="W",
            source="none",
            missing_reason="GPU power telemetry not enabled in T07 baseline",
        )
        assert rec.value is None
        assert rec.missing_reason is not None

        with pytest.raises(ValueError):
            MetricRecord(
                metric="gpu_power_w",
                value=None,
                unit="W",
                source="none",
                missing_reason=None,
            )

    def test_compute_measurement_overhead_pct(self) -> None:
        # (110 - 100) / 100 * 100 = +10.0%
        assert compute_measurement_overhead_pct(bare_ns=100_000_000, profiled_ns=110_000_000) == pytest.approx(10.0)
        # (95 - 100) / 100 * 100 = -5.0%
        assert compute_measurement_overhead_pct(bare_ns=100_000_000, profiled_ns=95_000_000) == pytest.approx(-5.0)
        with pytest.raises(ValueError):
            compute_measurement_overhead_pct(bare_ns=0, profiled_ns=10)


class TestProcessTreeProfiler:
    def test_profiled_run_captures_rss_and_child_process_tree(self) -> None:
        # Spawn a short Python process that allocates ~8 MiB and forks a brief child
        script = (
            "import subprocess, sys, time; "
            "buf = bytearray(8 * 1024 * 1024); "
            "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(0.15)']); "
            "time.sleep(0.15); "
            "p.wait()"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", script],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        profiler = ProcessTreeProfiler(proc.pid, sample_interval_s=0.02)
        profiler.start()
        proc.wait(timeout=10)
        summary = profiler.stop()

        assert summary.samples >= 1
        assert summary.sample_interval_ms == pytest.approx(20.0)
        assert summary.peak_rss_bytes is not None and summary.peak_rss_bytes > 0
        assert summary.max_process_count >= 1
        assert len(summary.caveats) >= 1

        records = summary.to_metric_records()
        by_name = {r.metric: r for r in records}
        assert "peak_rss_bytes" in by_name
        assert by_name["peak_rss_bytes"].value is not None
        assert "cpu_time_s" in by_name
        assert "disk_read_bytes" in by_name
        # On macOS io_counters is unavailable -> must be None with explicit missing_reason
        if by_name["disk_read_bytes"].value is None:
            assert by_name["disk_read_bytes"].missing_reason


class TestEnvironmentSnapshot:
    def test_collect_environment_snapshot_contains_required_hardware_fields(self) -> None:
        env = collect_environment_snapshot(cache_mode="cold", instrumentation_mode="bare")
        for key in (
            "machine_id",
            "platform",
            "os_name",
            "arch",
            "cpu_brand",
            "cpu_logical_cores",
            "memory_total_bytes",
            "python_version",
            "cache_mode",
            "instrumentation_mode",
            "load_avg",
        ):
            assert key in env, f"Missing env field: {key}"
        assert env["cache_mode"] == "cold"
        assert env["instrumentation_mode"] == "bare"
        assert env["cpu_logical_cores"] >= 1
        assert env["memory_total_bytes"] > 0

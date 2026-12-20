"""T07 Separated instrumentation, process-tree profiler, and environment snapshot."""

from __future__ import annotations

import hashlib
import os
import platform
import subprocess
import threading
from dataclasses import dataclass
from typing import Any

import psutil


@dataclass(frozen=True)
class MetricRecord:
    metric: str
    value: int | float | None
    unit: str
    source: str
    missing_reason: str | None = None
    notes: str | None = None

    def __post_init__(self) -> None:
        if self.value is None and not self.missing_reason:
            raise ValueError(
                f"Metric '{self.metric}' has value=None without a missing_reason"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "metric": self.metric,
            "value": self.value,
            "unit": self.unit,
            "source": self.source,
            "missing_reason": self.missing_reason,
            "notes": self.notes,
        }


def compute_measurement_overhead_pct(*, bare_ns: int, profiled_ns: int) -> float:
    """Compute instrumentation overhead percentage: (T_profiled - T_bare) / T_bare * 100."""
    if bare_ns <= 0:
        raise ValueError(f"bare_ns must be > 0, got {bare_ns}")
    return ((profiled_ns - bare_ns) / bare_ns) * 100.0


@dataclass(frozen=True)
class ProfileSummary:
    sample_interval_ms: float
    samples: int
    peak_rss_bytes: int | None
    cpu_time_s: float | None
    max_process_count: int
    disk_read_bytes: int | None
    disk_write_bytes: int | None
    disk_io_missing_reason: str | None
    caveats: tuple[str, ...]

    def to_metric_records(self) -> list[MetricRecord]:
        caveat_note = "; ".join(self.caveats)
        source = f"psutil_tree_poll_{int(round(self.sample_interval_ms))}ms"
        records = [
            MetricRecord(
                metric="profile_samples",
                value=self.samples,
                unit="count",
                source=source,
            ),
            MetricRecord(
                metric="profile_sample_interval_ms",
                value=self.sample_interval_ms,
                unit="ms",
                source=source,
            ),
            MetricRecord(
                metric="peak_rss_bytes",
                value=self.peak_rss_bytes,
                unit="bytes",
                source=source,
                missing_reason=(
                    None
                    if self.peak_rss_bytes is not None
                    else "Process exited before first psutil RSS sample"
                ),
                notes=caveat_note,
            ),
            MetricRecord(
                metric="cpu_time_s",
                value=self.cpu_time_s,
                unit="s",
                source=source,
                missing_reason=(
                    None
                    if self.cpu_time_s is not None
                    else "Process exited before first psutil CPU time sample"
                ),
                notes=caveat_note,
            ),
            MetricRecord(
                metric="max_process_count",
                value=self.max_process_count,
                unit="count",
                source=source,
                notes=caveat_note,
            ),
            MetricRecord(
                metric="disk_read_bytes",
                value=self.disk_read_bytes,
                unit="bytes",
                source=source,
                missing_reason=(
                    self.disk_io_missing_reason
                    if self.disk_read_bytes is None
                    else None
                ),
            ),
            MetricRecord(
                metric="disk_write_bytes",
                value=self.disk_write_bytes,
                unit="bytes",
                source=source,
                missing_reason=(
                    self.disk_io_missing_reason
                    if self.disk_write_bytes is None
                    else None
                ),
            ),
            MetricRecord(
                metric="gpu_power_w",
                value=None,
                unit="W",
                source="none",
                missing_reason="GPU power telemetry is not collected in T07 baseline",
            ),
        ]
        return records


class ProcessTreeProfiler:
    """Periodic psutil sampler for a target PID and its recursive child processes."""

    def __init__(self, root_pid: int, *, sample_interval_s: float = 0.02) -> None:
        if sample_interval_s <= 0:
            raise ValueError("sample_interval_s must be > 0")
        self._root_pid = root_pid
        self._interval_s = sample_interval_s
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

        self._samples = 0
        self._peak_rss: int | None = None
        self._max_procs = 0
        self._cpu_by_pid: dict[int, float] = {}
        self._io_read_by_pid: dict[int, int] = {}
        self._io_write_by_pid: dict[int, int] = {}
        self._io_missing_reason: str | None = None

    def _sample_once(self) -> bool:
        try:
            root = psutil.Process(self._root_pid)
            procs = [root] + root.children(recursive=True)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            return False

        rss_sum = 0
        alive_count = 0
        for proc in procs:
            try:
                with proc.oneshot():
                    mem = proc.memory_info()
                    rss_sum += int(mem.rss)
                    ct = proc.cpu_times()
                    total_cpu = float(ct.user + ct.system)
                    prev = self._cpu_by_pid.get(proc.pid, 0.0)
                    if total_cpu > prev:
                        self._cpu_by_pid[proc.pid] = total_cpu
                    alive_count += 1

                    if hasattr(proc, "io_counters"):
                        try:
                            io = proc.io_counters()
                            self._io_read_by_pid[proc.pid] = max(
                                self._io_read_by_pid.get(proc.pid, 0), int(io.read_bytes)
                            )
                            self._io_write_by_pid[proc.pid] = max(
                                self._io_write_by_pid.get(proc.pid, 0), int(io.write_bytes)
                            )
                        except (psutil.AccessDenied, psutil.NoSuchProcess, AttributeError, OSError) as exc:
                            if self._io_missing_reason is None:
                                self._io_missing_reason = f"psutil io_counters unavailable: {exc}"
                    elif self._io_missing_reason is None:
                        self._io_missing_reason = (
                            f"psutil.Process.io_counters is unavailable on {platform.system()}"
                        )
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue

        if alive_count == 0:
            return False

        self._samples += 1
        if self._peak_rss is None or rss_sum > self._peak_rss:
            self._peak_rss = rss_sum
        if alive_count > self._max_procs:
            self._max_procs = alive_count
        return True

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            alive = self._sample_once()
            if not alive:
                break
            self._stop_event.wait(self._interval_s)

    def start(self) -> None:
        self._sample_once()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> ProfileSummary:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)

        cpu_total = sum(self._cpu_by_pid.values()) if self._cpu_by_pid else None
        disk_read = sum(self._io_read_by_pid.values()) if self._io_read_by_pid else None
        disk_write = sum(self._io_write_by_pid.values()) if self._io_write_by_pid else None
        io_reason = self._io_missing_reason
        if disk_read is None and io_reason is None:
            io_reason = "No disk I/O samples collected before process exit"

        caveats = (
            f"Tree RSS sums per-process RSS and may double-count shared memory pages.",
            f"Polling at {self._interval_s * 1000:.1f}ms intervals may miss sub-interval transient spikes.",
        )
        return ProfileSummary(
            sample_interval_ms=self._interval_s * 1000.0,
            samples=self._samples,
            peak_rss_bytes=self._peak_rss,
            cpu_time_s=cpu_total,
            max_process_count=self._max_procs,
            disk_read_bytes=disk_read,
            disk_write_bytes=disk_write,
            disk_io_missing_reason=io_reason,
            caveats=caveats,
        )


def _detect_cpu_brand() -> str:
    if platform.system() == "Darwin":
        try:
            proc = subprocess.run(
                ["sysctl", "-n", "machdep.cpu.brand_string"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=5,
                check=True,
            )
            brand = proc.stdout.decode("utf-8", errors="replace").strip()
            if brand:
                return brand
        except (OSError, subprocess.SubprocessError):
            pass
    return platform.processor() or platform.machine() or "unknown"


def collect_environment_snapshot(
    *,
    cache_mode: str = "cold",
    instrumentation_mode: str = "bare",
) -> dict[str, Any]:
    """Capture non-sensitive hardware and runtime metadata for evidence reproducibility."""
    cpu_brand = _detect_cpu_brand()
    vm = psutil.virtual_memory()
    machine_raw = f"{platform.node()}|{platform.system()}|{platform.machine()}|{cpu_brand}"
    machine_id = hashlib.sha256(machine_raw.encode("utf-8")).hexdigest()[:16]

    try:
        load_avg: list[float] | None = [round(x, 3) for x in os.getloadavg()]
        load_missing_reason = None
    except (AttributeError, OSError):
        load_avg = None
        load_missing_reason = "os.getloadavg unavailable on this platform"

    return {
        "machine_id": machine_id,
        "platform": platform.platform(),
        "os_name": platform.system(),
        "os_release": platform.release(),
        "arch": platform.machine(),
        "cpu_brand": cpu_brand,
        "cpu_physical_cores": psutil.cpu_count(logical=False),
        "cpu_logical_cores": psutil.cpu_count(logical=True) or 1,
        "memory_total_bytes": int(vm.total),
        "memory_available_bytes": int(vm.available),
        "python_version": platform.python_version(),
        "cache_mode": cache_mode,
        "instrumentation_mode": instrumentation_mode,
        "load_avg": load_avg,
        "load_avg_missing_reason": load_missing_reason,
        "power_mode": None,
        "power_mode_missing_reason": "OS power/thermal state telemetry not collected in T07 baseline",
    }

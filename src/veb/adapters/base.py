"""T06 Base adapter contract.

Adapters declare capabilities and construct argv/paths only.
Timing, process isolation, timeout enforcement, and scoring belong exclusively to the runner.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from veb.contracts import ScenarioPlan


class AdapterError(RuntimeError):
    """Raised when an adapter is unknown, unavailable, or misconfigured."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"[{code}] {message}")


@dataclass(frozen=True)
class AdapterCapabilities:
    layers: tuple[str, ...]
    ops: tuple[str, ...]
    containers: tuple[str, ...]
    codecs: tuple[str, ...]
    pixel_formats: tuple[str, ...]
    audio_modes: tuple[bool, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "layers": list(self.layers),
            "ops": list(self.ops),
            "containers": list(self.containers),
            "codecs": list(self.codecs),
            "pixel_formats": list(self.pixel_formats),
            "audio_modes": list(self.audio_modes),
        }


@dataclass(frozen=True)
class AdapterInfo:
    name: str
    build: str
    executable: str | None
    capabilities: AdapterCapabilities
    simulated: bool = False
    exclude_from_official_comparison: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "build": self.build,
            "executable": self.executable,
            "capabilities": self.capabilities.to_dict(),
            "simulated": self.simulated,
            "exclude_from_official_comparison": self.exclude_from_official_comparison,
        }


@dataclass(frozen=True)
class PreparedJob:
    plan: Any
    workdir: Path
    input_path: Path
    output_path: Path
    temp_dir: Path
    notes: dict[str, Any] = field(default_factory=dict)
    input_paths: tuple[Path, ...] = ()

    @property
    def all_input_paths(self) -> tuple[Path, ...]:
        return self.input_paths if self.input_paths else (self.input_path,)


@dataclass(frozen=True)
class CommandSpec:
    argv: tuple[str, ...]
    expected_output_path: Path
    cwd: Path
    extra_env: dict[str, str] = field(default_factory=dict)
    post_argv: tuple[str, ...] = ()


@dataclass(frozen=True)
class CleanupReport:
    removed_paths: tuple[str, ...]
    preserved_paths: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "removed_paths": list(self.removed_paths),
            "preserved_paths": list(self.preserved_paths),
        }


class EngineAdapter(ABC):
    """Abstract interface for candidate video engine adapters."""

    @abstractmethod
    def describe(self) -> AdapterInfo:
        """Return engine build metadata and declared capabilities."""

    def supports(self, plan: Any) -> tuple[bool, str | None]:
        """Check whether the adapter declares support for the given scenario plan."""
        caps = self.describe().capabilities
        if plan.layer not in caps.layers:
            return False, f"Unsupported layer '{plan.layer}' (supported: {list(caps.layers)})"
        for op in plan.ops:
            op_name = op.op if hasattr(op, "op") else str(op.get("op"))
            if op_name not in caps.ops:
                return False, f"Unsupported op '{op_name}' (supported: {list(caps.ops)})"
        if plan.output.container not in caps.containers:
            return (
                False,
                f"Unsupported container '{plan.output.container}' (supported: {list(caps.containers)})",
            )
        if plan.output.codec not in caps.codecs:
            return (
                False,
                f"Unsupported codec '{plan.output.codec}' (supported: {list(caps.codecs)})",
            )
        if plan.output.pixel_format not in caps.pixel_formats:
            return (
                False,
                f"Unsupported pixel_format '{plan.output.pixel_format}' (supported: {list(caps.pixel_formats)})",
            )
        if plan.output.audio not in caps.audio_modes:
            return (
                False,
                f"Unsupported audio={plan.output.audio} (supported: {list(caps.audio_modes)})",
            )
        return True, None

    @abstractmethod
    def prepare(self, plan: ScenarioPlan, *, workdir: Path, input_path: Path) -> PreparedJob:
        """Prepare isolated output and temporary directories for a run."""

    @abstractmethod
    def build(self, job: PreparedJob) -> CommandSpec:
        """Build argument vector and expected output path without executing the engine."""

    @abstractmethod
    def cleanup(self, job: PreparedJob) -> CleanupReport:
        """Clean temporary files while preserving artifacts and evidence."""

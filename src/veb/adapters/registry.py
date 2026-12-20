"""T06 Adapter registry — resolves real candidate engines without silent fallbacks."""

from __future__ import annotations

from veb.adapters.base import AdapterError, EngineAdapter
from veb.adapters.ffmpeg import FFmpegAdapter
from veb.adapters.frehm_adapter import FrehmAdapter
from veb.adapters.gstreamer import GStreamerAdapter
from veb.adapters.mlt import MLTAdapter


def get_adapter(engine_name: str) -> EngineAdapter:
    """Return an EngineAdapter by canonical engine name."""
    normalized = engine_name.strip().lower()
    if normalized == "ffmpeg":
        return FFmpegAdapter()
    if normalized == "frehm":
        return FrehmAdapter()
    if normalized == "mlt":
        return MLTAdapter()
    if normalized == "gstreamer":
        return GStreamerAdapter()
    if normalized == "current-cli":
        raise AdapterError(
            code="E_ADAPTER_UNAVAILABLE",
            message=(
                "current-cli repository and official invocation path are not configured yet "
                "(recorded as unknown in docs/inventory.md). "
                "Refusing to substitute a mock or different engine."
            ),
        )
    raise AdapterError(
        code="E_ADAPTER_UNKNOWN",
        message=f"Unknown engine adapter '{engine_name}'. Available: ffmpeg, frehm, mlt, gstreamer",
    )

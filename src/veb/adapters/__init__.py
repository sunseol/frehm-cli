"""Public engine adapter API (T06)."""

from veb.adapters.base import (
    AdapterCapabilities,
    AdapterError,
    AdapterInfo,
    CleanupReport,
    CommandSpec,
    EngineAdapter,
    PreparedJob,
)
from veb.adapters.ffmpeg import FFmpegAdapter
from veb.adapters.registry import get_adapter

__all__ = [
    "AdapterCapabilities",
    "AdapterError",
    "AdapterInfo",
    "CleanupReport",
    "CommandSpec",
    "EngineAdapter",
    "FFmpegAdapter",
    "PreparedJob",
    "get_adapter",
]

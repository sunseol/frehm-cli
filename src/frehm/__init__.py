"""Frehm — Standalone AI-agent-ready local video editing engine.

Public Python API exporting project model, atomic commands, media I/O, persistent cache, and render engine.
Uses PEP 562 lazy attribute loading so CLI invocations only import modules needed for the requested subcommand.
"""

from __future__ import annotations

import importlib
from typing import Any

__version__ = "0.1.0"

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "ChunkCache": ("frehm.cache", "ChunkCache"),
    "FFmpegMediaIO": ("frehm.media_io", "FFmpegMediaIO"),
    "FrehmEngine": ("frehm.engine", "FrehmEngine"),
    "FrehmError": ("frehm.errors", "FrehmError"),
    "InMemoryAudioSource": ("frehm.media_io", "InMemoryAudioSource"),
    "InMemoryFrameSource": ("frehm.media_io", "InMemoryFrameSource"),
    "InMemoryMediaIO": ("frehm.media_io", "InMemoryMediaIO"),
    "MediaProbe": ("frehm.media_io", "MediaProbe"),
    "PngImageIO": ("frehm.media_io", "PngImageIO"),
    "PreviewFramePacket": ("frehm.preview_player", "PreviewFramePacket"),
    "Project": ("frehm.model", "Project"),
    "RawCaptureSink": ("frehm.media_io", "RawCaptureSink"),
    "RealtimePreviewSession": ("frehm.preview_player", "RealtimePreviewSession"),
    "RenderOptions": ("frehm.engine", "RenderOptions"),
    "RenderResult": ("frehm.engine", "RenderResult"),
    "WavAudioIO": ("frehm.media_io", "WavAudioIO"),
    "apply_commands": ("frehm.commands", "apply_commands"),
    "compute_edit_delta": ("frehm.agent_api", "compute_edit_delta"),
    "count_local_tokens": ("frehm.agent_api", "count_local_tokens"),
    "create_empty_project": ("frehm.model", "create_empty_project"),
    "create_live_preview_http_server": ("frehm.preview_player", "create_live_preview_http_server"),
    "format_concise_render_result": ("frehm.agent_api", "format_concise_render_result"),
    "load_project": ("frehm.commands", "load_project"),
    "project_file_lock": ("frehm.commands", "project_file_lock"),
    "query_project_state": ("frehm.agent_api", "query_project_state"),
    "redo": ("frehm.commands", "redo"),
    "save_project": ("frehm.commands", "save_project"),
    "transactional_project_update": ("frehm.commands", "transactional_project_update"),
    "undo": ("frehm.commands", "undo"),
    "validate_project": ("frehm.model", "validate_project"),
}

__all__ = ["__version__", *sorted(_LAZY_EXPORTS.keys())]


def __getattr__(name: str) -> Any:
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module 'frehm' has no attribute {name!r}")
    mod_name, attr_name = target
    mod = importlib.import_module(mod_name)
    val = getattr(mod, attr_name)
    globals()[name] = val
    return val

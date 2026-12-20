"""T06 unit tests for EngineAdapter contract, FFmpegAdapter, and adapter registry."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from veb.adapters import (
    AdapterError,
    FFmpegAdapter,
    get_adapter,
)
from veb.contracts import validate_plan, validate_plan_file

REPO_ROOT = Path(__file__).resolve().parents[2]
B02_PLAN_PATH = REPO_ROOT / "plans" / "b02.json"


class TestFFmpegAdapter:
    def test_describe_reports_real_build_and_capabilities(self) -> None:
        adapter = FFmpegAdapter()
        info = adapter.describe()
        assert info.name == "ffmpeg"
        assert info.simulated is False
        assert info.exclude_from_official_comparison is False
        assert info.executable is not None
        assert "ffmpeg version" in info.build.lower()
        assert "trim" in info.capabilities.ops
        assert "ffv1" in info.capabilities.codecs
        assert "gray" in info.capabilities.pixel_formats

    def test_supports_b02_and_rejects_unsupported_audio_or_layer(self) -> None:
        adapter = FFmpegAdapter()
        plan = validate_plan_file(B02_PLAN_PATH)
        ok, reason = adapter.supports(plan)
        assert ok is True
        assert reason is None

        audio_raw = json.loads(B02_PLAN_PATH.read_text(encoding="utf-8"))
        audio_raw["output"]["audio"] = True
        audio_plan = validate_plan(audio_raw)
        ok_a, reason_a = adapter.supports(audio_plan)
        assert ok_a is False
        assert reason_a is not None and "audio" in reason_a.lower()

        layer_raw = json.loads(B02_PLAN_PATH.read_text(encoding="utf-8"))
        layer_raw["layer"] = "L5"
        layer_plan = validate_plan(layer_raw)
        ok_l, reason_l = adapter.supports(layer_plan)
        assert ok_l is False
        assert reason_l is not None and "layer" in reason_l.lower()

    def test_prepare_build_cleanup_contract(self, tmp_path: Path) -> None:
        adapter = FFmpegAdapter()
        plan = validate_plan_file(B02_PLAN_PATH)
        fake_input = tmp_path / "in.mkv"
        fake_input.write_bytes(b"placeholder")
        workdir = tmp_path / "work"

        job = adapter.prepare(plan, workdir=workdir, input_path=fake_input)
        assert job.temp_dir.is_dir()
        assert job.output_path.parent.is_dir()

        cmd = adapter.build(job)
        assert isinstance(cmd.argv, tuple)
        assert "-nostdin" in cmd.argv
        assert "trim=start_frame=300:end_frame=600,setpts=PTS-STARTPTS" in cmd.argv
        assert str(fake_input) in cmd.argv
        assert str(cmd.expected_output_path) == str(job.output_path)

        # Create a temp scratch file and verify cleanup removes temp_dir but keeps output
        scratch = job.temp_dir / "scratch.tmp"
        scratch.write_text("temp", encoding="utf-8")
        job.output_path.write_bytes(b"output")

        report = adapter.cleanup(job)
        assert not job.temp_dir.exists()
        assert job.output_path.is_file()
        assert str(job.output_path) in report.preserved_paths


class TestAdapterRegistry:
    def test_registry_resolves_ffmpeg(self) -> None:
        adapter = get_adapter("ffmpeg")
        assert isinstance(adapter, FFmpegAdapter)

    def test_registry_refuses_unconfigured_current_cli_without_mocking(self) -> None:
        with pytest.raises(AdapterError) as exc_info:
            get_adapter("current-cli")
        assert exc_info.value.code == "E_ADAPTER_UNAVAILABLE"

    def test_registry_rejects_unknown_engine(self) -> None:
        with pytest.raises(AdapterError) as exc_info:
            get_adapter("nonexistent-engine")
        assert exc_info.value.code == "E_ADAPTER_UNKNOWN"

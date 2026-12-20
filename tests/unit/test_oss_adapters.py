"""Unit tests for Phase 1 open-source engine adapters (MLT & GStreamer) in VEB."""

from __future__ import annotations

from pathlib import Path

import pytest

from veb.adapters.base import AdapterError
from veb.adapters.gstreamer import GStreamerAdapter
from veb.adapters.mlt import MLTAdapter
from veb.adapters.registry import get_adapter
from veb.scenarios.registry import load_any_plan_file

PLANS_DIR = Path(__file__).resolve().parents[2] / "plans"


def test_registry_resolves_mlt_and_gstreamer_and_keeps_current_cli_unavailable() -> None:
    assert isinstance(get_adapter("mlt"), MLTAdapter)
    assert isinstance(get_adapter("gstreamer"), GStreamerAdapter)
    with pytest.raises(AdapterError) as exc:
        get_adapter("current-cli")
    assert exc.value.code == "E_ADAPTER_UNAVAILABLE"


def test_mlt_adapter_builds_native_xml_and_declares_vfr_b04_unsupported(tmp_path: Path) -> None:
    adapter = MLTAdapter()
    info = adapter.describe()
    assert info.name == "mlt"
    assert info.simulated is False

    # B01 native MLT XML build
    p_b01 = load_any_plan_file(PLANS_DIR / "b01.json")
    ok, _ = adapter.supports(p_b01)
    assert ok is True
    job = adapter.prepare(p_b01, workdir=tmp_path / "b01", input_path=tmp_path / "in.mkv")
    spec = adapter.build(job)
    assert Path(spec.argv[0]).name == "melt"
    assert any(a.startswith("avformat:") for a in spec.argv)
    assert "-profile" in spec.argv
    prof_txt = (job.temp_dir / "mlt_profile.txt").read_text(encoding="utf-8")
    assert "colorspace=709" in prof_txt
    assert "vcodec=libx264" in spec.argv

    # B02_VFR & B04 explicitly unsupported (never faked)
    p_vfr = load_any_plan_file(PLANS_DIR / "b02_vfr.json")
    ok_vfr, reason_vfr = adapter.supports(p_vfr)
    assert ok_vfr is False and reason_vfr and "VFR" in reason_vfr

    p_b04 = load_any_plan_file(PLANS_DIR / "b04.json")
    ok_b04, reason_b04 = adapter.supports(p_b04)
    assert ok_b04 is False and reason_b04 and "bitmap" in reason_b04.lower()

    # B05 native MLT affine multitrack XML
    p_b05 = load_any_plan_file(PLANS_DIR / "b05.json")
    ok_b05, _ = adapter.supports(p_b05)
    assert ok_b05 is True
    dummy_inputs = tuple(tmp_path / f"f_{i}.png" for i in range(11))
    j5 = adapter.prepare(p_b05, workdir=tmp_path / "b05", input_path=dummy_inputs[0], input_paths=dummy_inputs)
    s5 = adapter.build(j5)
    xml5 = (j5.temp_dir / "project.mlt").read_text(encoding="utf-8")
    assert 'mlt_service="affine"' in xml5
    assert '<property name="mlt_service">pixbuf</property>' in xml5
    assert "ffmpeg" not in " ".join(s5.argv).lower()


def test_gstreamer_adapter_builds_native_pipelines_and_declares_vfr_b04_unsupported(tmp_path: Path) -> None:
    adapter = GStreamerAdapter()
    info = adapter.describe()
    assert info.name == "gstreamer"
    assert info.simulated is False

    # B01 native gst-launch-1.0 pipeline
    p_b01 = load_any_plan_file(PLANS_DIR / "b01.json")
    assert adapter.supports(p_b01)[0] is True
    j1 = adapter.prepare(p_b01, workdir=tmp_path / "b01", input_path=tmp_path / "in.mkv")
    s1 = adapter.build(j1)
    assert Path(s1.argv[0]).name == "gst-launch-1.0"
    assert "x264enc" in s1.argv
    assert "ffmpeg" not in " ".join(s1.argv).lower()

    # B06 native audiomixer pipeline
    p_b06 = load_any_plan_file(PLANS_DIR / "b06.json")
    assert adapter.supports(p_b06)[0] is True
    j6 = adapter.prepare(p_b06, workdir=tmp_path / "b06", input_path=tmp_path / "v.wav", input_paths=(tmp_path / "v.wav", tmp_path / "b.wav"))
    s6 = adapter.build(j6)
    assert "audiomixer" in s6.argv

    # B09 native videoflip + videocrop + videoscale pipeline
    p_b09 = load_any_plan_file(PLANS_DIR / "b09.json")
    assert adapter.supports(p_b09)[0] is True
    j9 = adapter.prepare(p_b09, workdir=tmp_path / "b09", input_path=tmp_path / "in4k.mkv")
    s9 = adapter.build(j9)
    assert "videoflip" in s9.argv and "videocrop" in s9.argv and "videoscale" in s9.argv

    # B02_VFR & B04 explicitly unsupported
    assert adapter.supports(load_any_plan_file(PLANS_DIR / "b02_vfr.json"))[0] is False
    assert adapter.supports(load_any_plan_file(PLANS_DIR / "b04.json"))[0] is False


def test_frehm_adapter_supports_b04_subtitle_render() -> None:
    ad = get_adapter("frehm")
    ok, reason = ad.supports(load_any_plan_file(PLANS_DIR / "b04.json"))
    assert ok is True, reason

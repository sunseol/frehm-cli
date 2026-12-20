"""Phase 7 & Audit Item 3 CI regression, playback, and objective quality gate unit tests."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path


def _load_ci_gate_module():
    path = Path(__file__).resolve().parents[2] / "scripts" / "run_ci_gate.py"
    spec = importlib.util.spec_from_file_location("run_ci_gate", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_ci_gate_baseline_schema_and_pass_vs_block_logic() -> None:
    mod = _load_ci_gate_module()
    baseline = json.loads((Path(__file__).resolve().parents[2] / "ci" / "perf_quality_baseline.json").read_text(encoding="utf-8"))

    good_metrics = {
        "static_ok": True,
        "pytest_ok": True,
        "b05_passed": True,
        "b05_wall_s": 0.45,
        "b07_passed": True,
        "b07_partial_cached_s": 0.17,
        "b07_chunks_reused": 9,
        "b09_passed": True,
        "b09_wall_s": 0.82,
        "b09_peak_rss_mb": 844.0,
        "preview_hd_capable_fps": 195.0,
        "preview_hd_drop_rate": 0.0,
        "preview_hd_audio_underruns": 0,
        "preview_hd_av_sync_p95_ms": 5.5,
        "video_downscale_psnr_db": 48.6,
        "video_downscale_ssim": 0.9999,
        "video_box4x_psnr_db": 54.1,
        "audio_resample_snr_db": 86.2,
        "long_gop_seek_ms": 97.4,
        "long_gop_seek_exact": True,
        "soak_rss_omissions": 0,
        "agent_query_summary_tokens": 113,
    }
    res_ok = mod.evaluate_gate_metrics(good_metrics, baseline)
    assert res_ok["gate_passed"] is True
    assert res_ok["violation_count"] == 0

    for patch, expected_reason in [
        ({"b09_wall_s": 5.5}, "LATENCY_REGRESSION"),
        ({"b09_peak_rss_mb": 1450.0}, "RSS_REGRESSION"),
        ({"b05_passed": False}, "REQUIRED_QUALITY_CHECK_FAILED"),
        ({"b07_chunks_reused": 4}, "CACHE_REUSE_REGRESSION"),
        ({"preview_hd_capable_fps": 22.5}, "REALTIME_PREVIEW_FPS_REGRESSION"),
        ({"preview_hd_drop_rate": 0.25}, "REALTIME_PREVIEW_DROP_REGRESSION"),
        ({"preview_hd_audio_underruns": 2}, "REALTIME_PREVIEW_AUDIO_UNDERRUN"),
        ({"preview_hd_av_sync_p95_ms": 55.0}, "REALTIME_PREVIEW_AV_SYNC_REGRESSION"),
        ({"video_downscale_psnr_db": 32.0}, "VIDEO_QUALITY_PSNR_REGRESSION"),
        ({"video_box4x_psnr_db": 30.2}, "VIDEO_BOX4X_PSNR_REGRESSION"),
        ({"audio_resample_snr_db": 20.0}, "AUDIO_QUALITY_SNR_REGRESSION"),
        ({"long_gop_seek_ms": 4700.0}, "LONG_GOP_SEEK_LATENCY_REGRESSION"),
        ({"long_gop_seek_exact": False}, "REQUIRED_QUALITY_CHECK_FAILED"),
        ({"soak_rss_omissions": 1}, "SOAK_RSS_OMISSION_REGRESSION"),
        ({"agent_query_summary_tokens": 500}, "TOKEN_BUDGET_REGRESSION"),
    ]:
        r = mod.evaluate_gate_metrics({**good_metrics, **patch}, baseline)
        assert r["gate_passed"] is False, f"Expected block for {patch}"
        assert any(v["reason"] == expected_reason for v in r["violations"]), r["violations"]

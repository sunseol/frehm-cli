"""Independent regression tests for B03-AV audio packet PTS/duration/end-time continuity."""

from __future__ import annotations

import json
import subprocess
from fractions import Fraction
from pathlib import Path

import pytest

from veb.adapters.ffmpeg import FFmpegAdapter
from veb.contracts.b03 import validate_b03_plan_file
from veb.fixtures.b03 import build_b03_fixture
from veb.runner.executor import RunConfig, execute_run
from veb.validators.b03 import validate_b03_audio_packets_timeline, validate_b03_output


def _build_clean_b03_av(tmp_path: Path) -> tuple[object, Path]:
    plan = validate_b03_plan_file(Path("plans/b03_av.json"))
    build_b03_fixture(plan, output_dir=tmp_path / "f", manifests_dir=tmp_path / "m")
    res = execute_run(
        plan=plan,
        adapter=FFmpegAdapter(),
        manifests_dir=tmp_path / "m",
        runs_dir=tmp_path / "r",
        config=RunConfig(seed=1701),
    )
    assert res.status == "PASS", res.reason
    return plan, res.run_dir / "artifacts" / "out.mkv"


def _probe_audio_packets(media: Path) -> list[dict[str, int]]:
    out = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "a:0",
            "-show_entries",
            "packet=pts,dts,duration,size",
            "-of",
            "json",
            str(media),
        ]
    )
    return json.loads(out.decode("utf-8"))["packets"]


class TestB03AudioPacketTimingContinuity:
    def test_midstream_250ms_jump_and_single_packet_shift_restore_are_rejected(self, tmp_path: Path) -> None:
        plan, clean_mkv = _build_clean_b03_av(tmp_path)
        assert validate_b03_output(plan, clean_mkv).passed

        # 1) +250ms midstream jump from packet 40 onward (same PCM, monotonic PTS, origin=0)
        late_mkv = tmp_path / "late_250ms.mkv"
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-v",
                "error",
                "-i",
                str(clean_mkv),
                "-map",
                "0",
                "-c",
                "copy",
                "-bsf:a",
                "setts=pts=PTS+if(gte(N\\,40)\\,250\\,0):dts=DTS+if(gte(N\\,40)\\,250\\,0)",
                str(late_mkv),
            ],
            check=True,
        )
        rep_late = validate_b03_output(plan, late_mkv)
        assert not rep_late.passed
        assert "FAIL_AUDIO_PTS_MISMATCH" in rep_late.error_codes
        assert rep_late.audio_check is not None
        pts_err = next(e for e in rep_late.error_samples if e.get("code") == "FAIL_AUDIO_PTS_MISMATCH")
        assert pts_err["first_packet_index"] == 40
        assert pts_err["expected_pts"] is not None
        assert pts_err["observed_pts"] - pts_err["expected_pts"] == 250
        assert abs(pts_err["error_ms"]) >= 249.0
        assert abs(pts_err["max_error_ms"]) >= 249.0

        # 2) Single-packet shift (+5ms on packet 40 only, then restored at packet 41)
        blip_mkv = tmp_path / "single_pkt_shift_restore.mkv"
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-v",
                "error",
                "-i",
                str(clean_mkv),
                "-map",
                "0",
                "-c",
                "copy",
                "-bsf:a",
                "setts=pts=PTS+if(eq(N\\,40)\\,5\\,0):dts=DTS+if(eq(N\\,40)\\,5\\,0)",
                str(blip_mkv),
            ],
            check=True,
        )
        rep_blip = validate_b03_output(plan, blip_mkv)
        assert not rep_blip.passed
        assert "FAIL_AUDIO_PTS_MISMATCH" in rep_blip.error_codes
        blip_err = next(e for e in rep_blip.error_samples if e.get("code") == "FAIL_AUDIO_PTS_MISMATCH")
        assert blip_err["first_packet_index"] == 40

    def test_tolerance_boundary_just_below_passes_and_just_above_fails(self, tmp_path: Path) -> None:
        plan, clean_mkv = _build_clean_b03_av(tmp_path)
        pkts = _probe_audio_packets(clean_mkv)

        # Find a packet index whose cumulative sample timestamp is exact integer ms (or near zero fractional part)
        cum = 0
        exact_idx = None
        for idx, p in enumerate(pkts):
            if idx > 0 and (cum % 48 == 0):
                exact_idx = idx
                break
            cum += int(p["size"]) // 2
        if exact_idx is None:
            # Fallback: find a packet whose (pts - cum/48) is near 0 (within 0.05 ms)
            cum = 0
            for idx, p in enumerate(pkts):
                if idx > 0 and abs(int(p["pts"]) - cum / 48.0) < 0.05:
                    exact_idx = idx
                    break
                cum += int(p["size"]) // 2

        # Direct unit boundary test using exact integer-ms packets (e.g. 4800 samples = 100ms per packet)
        # 100 packets * 4800 samples = 480,000 samples (exact 10.000s)
        base_packets = [
            {"pts": i * 100, "dts": i * 100, "duration": 100, "size": 4800 * 2}
            for i in range(100)
        ]
        # Just inside tolerance: packet 20 shifted by +1ms (1 tick == 1.0ms tolerance) -> PASS
        at_tol = [dict(p) for p in base_packets]
        at_tol[20]["pts"] += 1
        at_tol[20]["dts"] += 1
        res_ok, errs_ok = validate_b03_audio_packets_timeline(
            packets=at_tol,
            audio_time_base=Fraction(1, 1000),
            contract_time_base=Fraction(1, 1000),
            sample_rate=48000,
            channels=1,
            expected_total_samples=480000,
            pts_origin=0,
            tolerance_ticks=1,
        )
        assert res_ok["passed"] is True
        assert errs_ok == []

        # Just outside tolerance: packet 20 shifted by +2ms (2 ticks > 1.0ms tolerance) -> FAIL
        over_tol = [dict(p) for p in base_packets]
        over_tol[20]["pts"] += 2
        over_tol[20]["dts"] += 2
        res_fail, errs_fail = validate_b03_audio_packets_timeline(
            packets=over_tol,
            audio_time_base=Fraction(1, 1000),
            contract_time_base=Fraction(1, 1000),
            sample_rate=48000,
            channels=1,
            expected_total_samples=480000,
            pts_origin=0,
            tolerance_ticks=1,
        )
        assert res_fail["passed"] is False
        assert any(e["code"] == "FAIL_AUDIO_PTS_MISMATCH" for e in errs_fail)
        err = next(e for e in errs_fail if e["code"] == "FAIL_AUDIO_PTS_MISMATCH")
        assert err["first_packet_index"] == 20
        assert err["error_ticks"] == 2
        assert abs(err["error_ms"] - 2.0) < 1e-6

        # Coarse time_base (1/100 = 10ms/tick): 1 tick shift = 10ms must NOT pass (physical error > 1ms)
        coarse_packets = [
            {"pts": i * 10, "dts": i * 10, "duration": 10, "size": 4800 * 2}
            for i in range(100)
        ]
        coarse_packets[15]["pts"] += 1  # +10ms physical jump!
        res_coarse, errs_coarse = validate_b03_audio_packets_timeline(
            packets=coarse_packets,
            audio_time_base=Fraction(1, 100),
            contract_time_base=Fraction(1, 1000),
            sample_rate=48000,
            channels=1,
            expected_total_samples=480000,
            pts_origin=0,
            tolerance_ticks=1,
        )
        assert res_coarse["passed"] is False
        assert any(e["code"] == "FAIL_AUDIO_PTS_MISMATCH" for e in errs_coarse)

        # Also test actual container media with +2ms shift on packet 10 -> rejected
        over_mkv = tmp_path / "over_2ms.mkv"
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-v",
                "error",
                "-i",
                str(clean_mkv),
                "-map",
                "0",
                "-c",
                "copy",
                "-bsf:a",
                "setts=pts=PTS+if(eq(N\\,10)\\,2\\,0):dts=DTS+if(eq(N\\,10)\\,2\\,0)",
                str(over_mkv),
            ],
            check=True,
        )
        rep_over = validate_b03_output(plan, over_mkv)
        assert not rep_over.passed
        assert "FAIL_AUDIO_PTS_MISMATCH" in rep_over.error_codes

    def test_different_packet_sizes_same_pcm_clean_control_passes(self, tmp_path: Path) -> None:
        plan, clean_mkv = _build_clean_b03_av(tmp_path)
        # Re-packetize exact same 480,000 PCM samples into 1024-sample packets (asetnsamples=n=1024)
        repack_mkv = tmp_path / "repacked_1024_samples.mkv"
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-v",
                "error",
                "-i",
                str(clean_mkv),
                "-map",
                "0:v:0",
                "-map",
                "0:a:0",
                "-c:v",
                "copy",
                "-af",
                "asetnsamples=n=1024:p=0",
                "-c:a",
                "pcm_s16le",
                str(repack_mkv),
            ],
            check=True,
        )
        orig_pkts = _probe_audio_packets(clean_mkv)
        new_pkts = _probe_audio_packets(repack_mkv)
        # Confirm packetization actually changed (e.g. ~469 packets vs ~119 packets)
        assert len(new_pkts) != len(orig_pkts)
        rep = validate_b03_output(plan, repack_mkv)
        assert rep.passed, f"Clean repacketized PCM control failed: {rep.error_codes} {rep.error_samples}"
        assert rep.audio_check is not None
        assert rep.audio_check["observed_samples"] == 480000

    def test_missing_pts_odd_packet_size_and_duration_contradiction_rejected(self) -> None:
        # Odd packet byte size for s16le mono
        bad_size = [{"pts": 0, "dts": 0, "duration": 100, "size": 9601}]
        res_sz, errs_sz = validate_b03_audio_packets_timeline(
            packets=bad_size,
            audio_time_base=Fraction(1, 1000),
            contract_time_base=Fraction(1, 1000),
            sample_rate=48000,
            channels=1,
            expected_total_samples=4800,
            pts_origin=0,
            tolerance_ticks=1,
        )
        assert not res_sz["passed"]
        assert any(e["code"] == "FAIL_AUDIO_PACKET_SIZE_INVALID" for e in errs_sz)

        # Missing PTS on a packet
        missing_pts = [
            {"pts": 0, "dts": 0, "duration": 100, "size": 9600},
            {"pts": None, "dts": None, "duration": 100, "size": 9600},
        ]
        res_mp, errs_mp = validate_b03_audio_packets_timeline(
            packets=missing_pts,
            audio_time_base=Fraction(1, 1000),
            contract_time_base=Fraction(1, 1000),
            sample_rate=48000,
            channels=1,
            expected_total_samples=9600,
            pts_origin=0,
            tolerance_ticks=1,
        )
        assert not res_mp["passed"]
        assert any(e["code"] == "FAIL_AUDIO_PTS_MISSING" for e in errs_mp)

        # Duration contradicts packet byte sample count (4800 samples = 100ms, claims 150ms)
        bad_dur = [{"pts": 0, "dts": 0, "duration": 150, "size": 9600}]
        res_dur, errs_dur = validate_b03_audio_packets_timeline(
            packets=bad_dur,
            audio_time_base=Fraction(1, 1000),
            contract_time_base=Fraction(1, 1000),
            sample_rate=48000,
            channels=1,
            expected_total_samples=4800,
            pts_origin=0,
            tolerance_ticks=1,
        )
        assert not res_dur["passed"]
        assert any(e["code"] == "FAIL_AUDIO_DURATION_MISMATCH" for e in errs_dur)

"""P1-E tests for O(1) lazy oracle, frame-by-frame streaming validator, short reads, timeout cleanup, JSONL, and 4K."""

from __future__ import annotations

import io
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from veb.adapters import FFmpegAdapter
from veb.contracts import validate_plan, validate_plan_file
from veb.fixtures import build_frame_id_fixture, encode_frame_id_bytes
from veb.mutations import inject_m02_duplicate_mid_frame, inject_m12_all_black_video
from veb.oracle import compute_output_oracle
from veb.runner import RunConfig, execute_run
from veb.validators.b02 import (
    ValidatorEnvironmentError,
    validate_media_against_oracle,
    validate_raw_stream_against_oracle,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
B02_PLAN_PATH = REPO_ROOT / "plans" / "b02.json"


class _ChunkedReader(io.RawIOBase):
    """Simulates POSIX pipe short reads returning arbitrary small slices per read()."""

    def __init__(self, payload: bytes, chunk_sizes: list[int]) -> None:
        self._payload = payload
        self._pos = 0
        self._chunks = chunk_sizes
        self._call = 0

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        if self._pos >= len(self._payload):
            return b""
        step = self._chunks[self._call % len(self._chunks)]
        self._call += 1
        take = step if size < 0 else min(step, size)
        out = self._payload[self._pos : self._pos + take]
        self._pos += len(out)
        return out


class TestP1EStreamingAndMemoryGuards:
    def test_read_exact_reassembles_short_reads_and_separates_truncated_eof(self) -> None:
        from veb.validators.b02 import _read_exact

        payload = b"ABCD" * 3 + b"XY"
        reader = _ChunkedReader(payload, [1, 2, 1, 3])
        assert _read_exact(reader, 4) == b"ABCD"
        assert _read_exact(reader, 4) == b"ABCD"
        assert _read_exact(reader, 4) == b"ABCD"
        assert _read_exact(reader, 4) == b"XY"
        assert _read_exact(reader, 4) == b""

    def test_oracle_supports_90000_frames_lazily_without_allocating_frame_list(self) -> None:
        raw = json.loads(B02_PLAN_PATH.read_text(encoding="utf-8"))
        raw["input"]["frames"] = 90000
        raw["ops"] = [{"op": "trim", "start": 0, "end_exclusive": 90000}]
        raw["expect"].update({"first_id": 0, "last_id": 89999, "count": 90000})
        plan = validate_plan(raw)
        oracle = compute_output_oracle(plan)
        assert oracle.frame_count == 90000
        assert oracle.id_bytes == 4
        assert oracle.expected_frame_id_at(89999) == 89999
        assert oracle.expected_pts_at(0) == 0
        assert oracle.expected_end_ticks == 3_000_000
        # frames property must remain lazy (not a materialized 90,000-element tuple)
        assert not isinstance(oracle.frames, (list, tuple))
        assert len(oracle.frames) == 90000
        assert oracle.frames[-1].frame_id == 89999

        frame_bytes = encode_frame_id_bytes(89999, width=64, height=64, id_bytes=oracle.id_bytes)
        assert len(frame_bytes) == 4096
        assert frame_bytes[:4] == (89999).to_bytes(4, "big")

    def test_truncated_and_extra_frames_detected_separately(self) -> None:
        raw = json.loads(B02_PLAN_PATH.read_text(encoding="utf-8"))
        raw["input"]["frames"] = 10
        raw["ops"] = [{"op": "trim", "start": 0, "end_exclusive": 5}]
        raw["expect"].update({"first_id": 0, "last_id": 4, "count": 5})
        plan = validate_plan(raw)
        oracle = compute_output_oracle(plan)
        good_raw = b"".join(
            encode_frame_id_bytes(i, width=64, height=64) for i in range(5)
        )
        good_pts = [oracle.expected_pts_at(i) for i in range(5)]

        # Truncated trailing bytes
        rep_trunc = validate_raw_stream_against_oracle(oracle, good_raw[:-17], good_pts)
        assert rep_trunc.passed is False
        assert "FAIL_LENGTH_MISMATCH" in rep_trunc.error_codes
        assert "FAIL_TRUNCATED_FRAME" in rep_trunc.error_codes

        # Extra frame appended
        extra_frame = encode_frame_id_bytes(5, width=64, height=64)
        rep_extra = validate_raw_stream_against_oracle(
            oracle, good_raw + extra_frame, good_pts + [167]
        )
        assert rep_extra.passed is False
        assert "FAIL_LENGTH_MISMATCH" in rep_extra.error_codes
        assert "FAIL_EXTRA_FRAMES" in rep_extra.error_codes

    def test_streaming_caps_in_memory_samples_and_streams_all_errors_to_jsonl(
        self, tmp_path: Path
    ) -> None:
        from veb.validators.b02 import MAX_IN_MEMORY_ERROR_SAMPLES

        raw = json.loads(B02_PLAN_PATH.read_text(encoding="utf-8"))
        raw["input"]["frames"] = 45
        raw["ops"] = [{"op": "trim", "start": 9, "end_exclusive": 36}]
        raw["expect"].update({"first_id": 9, "last_id": 35, "count": 27})
        plan = validate_plan(raw)
        manifests_dir = tmp_path / "manifests"
        build_frame_id_fixture(
            plan, output_dir=tmp_path / "fixtures", manifests_dir=manifests_dir
        )
        res = execute_run(
            plan=plan,
            adapter=FFmpegAdapter(),
            manifests_dir=manifests_dir,
            runs_dir=tmp_path / "runs",
            config=RunConfig(instrumentation_mode="bare"),
        )
        assert res.status == "PASS" and res.output_path is not None

        black = tmp_path / "black.mkv"
        inject_m12_all_black_video(res.output_path, black, plan=plan)

        jsonl_path = tmp_path / "errors.jsonl"
        oracle = compute_output_oracle(plan)
        rep = validate_media_against_oracle(oracle, black, detail_jsonl_path=jsonl_path)

        assert rep.passed is False
        assert rep.content_error_count == 27
        assert len(rep.error_samples) == MAX_IN_MEMORY_ERROR_SAMPLES
        assert rep.first_content_error is not None
        assert rep.first_content_error["frame_index"] == 0

        lines = [ln for ln in jsonl_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert len(lines) == 27

    def test_streaming_parity_with_legacy_raw_validator_on_clean_and_faulty(
        self, tmp_path: Path
    ) -> None:
        raw = json.loads(B02_PLAN_PATH.read_text(encoding="utf-8"))
        raw["input"]["frames"] = 45
        raw["ops"] = [{"op": "trim", "start": 15, "end_exclusive": 45}]
        raw["expect"].update({"first_id": 15, "last_id": 44, "count": 30})
        plan = validate_plan(raw)
        manifests_dir = tmp_path / "manifests"
        build_frame_id_fixture(
            plan, output_dir=tmp_path / "fixtures", manifests_dir=manifests_dir
        )
        res = execute_run(
            plan=plan,
            adapter=FFmpegAdapter(),
            manifests_dir=manifests_dir,
            runs_dir=tmp_path / "runs",
            config=RunConfig(instrumentation_mode="bare"),
        )
        assert res.status == "PASS" and res.output_path is not None

        dup_mkv = tmp_path / "dup12.mkv"
        inject_m02_duplicate_mid_frame(res.output_path, dup_mkv, plan=plan, target_index=12)
        oracle = compute_output_oracle(plan)

        ffmpeg = shutil.which("ffmpeg")
        ffprobe = shutil.which("ffprobe")
        assert ffmpeg and ffprobe
        for target in (res.output_path, dup_mkv):
            stream_rep = validate_media_against_oracle(oracle, target)
            raw_bytes = subprocess.check_output(
                [
                    ffmpeg, "-nostdin", "-v", "error", "-i", str(target),
                    "-map", "0:v:0", "-fps_mode", "passthrough", "-pix_fmt", "gray", "-f", "rawvideo", "-",
                ]
            )
            pkt_json = json.loads(
                subprocess.check_output(
                    [
                        ffprobe, "-v", "error", "-select_streams", "v:0",
                        "-show_entries", "packet=pts,duration", "-of", "json", str(target),
                    ]
                )
            )
            pts_list = [int(p["pts"]) for p in pkt_json["packets"]]
            last_dur = int(pkt_json["packets"][-1]["duration"])
            legacy_rep = validate_raw_stream_against_oracle(
                oracle, raw_bytes, pts_list, last_frame_duration=last_dur, check_end_time=True
            )
            assert stream_rep.passed == legacy_rep.passed
            assert stream_rep.error_codes == legacy_rep.error_codes
            assert stream_rep.content_error_count == legacy_rep.content_error_count
            assert stream_rep.pts_error_count == legacy_rep.pts_error_count
            assert stream_rep.first_content_error == legacy_rep.first_content_error
            assert stream_rep.first_pts_error == legacy_rep.first_pts_error

    def test_timeout_watchdog_kills_and_reaps_hung_decoder(self, tmp_path: Path) -> None:
        from veb.validators.b02 import _stream_decode_and_verify_pixels

        plan = validate_plan_file(B02_PLAN_PATH)
        oracle = compute_output_oracle(plan)
        # Create a fake executable script that hangs forever without writing stdout
        sleeper = tmp_path / "fake_hung_ffmpeg.sh"
        sleeper.write_text(f"#!/bin/sh\nexec {sys.executable} -c 'import time; time.sleep(30)'\n", encoding="utf-8")
        sleeper.chmod(0o755)

        with pytest.raises(ValidatorEnvironmentError) as exc_info:
            _stream_decode_and_verify_pixels(
                str(sleeper),
                tmp_path / "dummy.mkv",
                oracle,
                timeout_s=0.5,
                error_codes=[],
                error_samples=[],
                jsonl_fh=None,
            )
        assert exc_info.value.code == "E_VALIDATOR_TIMEOUT"

    def test_short_4k_clip_validates_with_streaming(self, tmp_path: Path) -> None:
        raw = json.loads(B02_PLAN_PATH.read_text(encoding="utf-8"))
        raw["id"] = "B02_4K_SHORT"
        raw["fixture_id"] = "fix-4k-short"
        raw["input"].update({"width": 3840, "height": 2160, "fps": [30, 1], "frames": 3})
        raw["ops"] = [{"op": "trim", "start": 0, "end_exclusive": 3}]
        raw["expect"].update({"first_id": 0, "last_id": 2, "count": 3})
        plan = validate_plan(raw)
        manifests_dir = tmp_path / "manifests"
        manifest = build_frame_id_fixture(
            plan, output_dir=tmp_path / "fixtures", manifests_dir=manifests_dir
        )
        rep = validate_media_against_oracle(compute_output_oracle(plan), Path(manifest["media_path"]))
        assert rep.passed is True
        assert rep.observed_frame_count == 3
        assert rep.end_time_check is not None
        assert rep.end_time_check["expected_end_ticks"] == 100

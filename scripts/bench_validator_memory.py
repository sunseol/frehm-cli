"""P1-E Standalone memory & scaling benchmark for the streaming B02 validator.

Measures validator-self max RSS (ru_maxrss) and process-tree peak RSS (including ffmpeg/ffprobe)
in fresh isolated worker subprocesses, separated from input fixture generation, across:
  - 64x64 at 900, 9,000, and 90,000 frames (3 trials each)
  - Optional 3840x2160 (4K) short clip to characterize frame-size dependence
  - Parity verification against legacy full-buffer validate_raw_stream_against_oracle on clean & faulty clips

Proposed acceptance criterion (VEB_Fix_Order §5.5):
  median(validator_max_rss_mib @ 90,000 frames) - median(validator_max_rss_mib @ 900 frames) <= 32.0 MiB
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import platform
import resource
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from statistics import median

import psutil

from veb.contracts import validate_plan, validate_plan_file
from veb.fixtures.frame_id import encode_frame_id_bytes
from veb.oracle import compute_output_oracle
from veb.validators.b02 import (
    validate_media_against_oracle,
    validate_raw_stream_against_oracle,
)

PROPOSED_MAX_GROWTH_MIB = 32.0


def _ru_maxrss_to_mib(raw_maxrss: int) -> float:
    # macOS reports ru_maxrss in bytes; Linux reports KiB.
    if platform.system() == "Darwin":
        return raw_maxrss / (1024.0 * 1024.0)
    return raw_maxrss / 1024.0


def _generate_streaming_mkv(dest: Path, *, width: int, height: int, frames: int) -> None:
    """Generate an FFV1 gray MKV using O(1)-memory stdin streaming (separated from validation)."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg not found on PATH")
    id_bytes = 2 if frames <= 65536 else 4
    cmd = [
        ffmpeg,
        "-nostdin",
        "-v",
        "error",
        "-y",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "gray",
        "-s",
        f"{width}x{height}",
        "-r",
        "30/1",
        "-i",
        "-",
        "-enc_time_base",
        "1/1000",
        "-c:v",
        "ffv1",
        str(dest),
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    assert proc.stdin is not None
    try:
        for i in range(frames):
            proc.stdin.write(encode_frame_id_bytes(i, width=width, height=height, id_bytes=id_bytes))
        proc.stdin.close()
    except BrokenPipeError:
        pass
    stderr_txt = (proc.stderr.read() if proc.stderr else b"").decode("utf-8", errors="replace").strip()
    rc = proc.wait(timeout=600)
    if rc != 0:
        raise RuntimeError(f"Failed generating {dest} ({frames} frames): {stderr_txt}")


def _run_validator_worker(plan_path: Path, media_path: Path, out_json: Path) -> None:
    plan = validate_plan_file(plan_path)
    oracle = compute_output_oracle(plan)
    t0 = time.perf_counter_ns()
    rep = validate_media_against_oracle(oracle, media_path, timeout_s=600.0)
    elapsed_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
    self_rss_mib = _ru_maxrss_to_mib(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    payload = {
        "passed": rep.passed,
        "error_codes": rep.error_codes,
        "observed_frames": rep.observed_frame_count,
        "observed_pts": rep.observed_pts_count,
        "elapsed_ms": round(elapsed_ms, 3),
        "validator_max_rss_mib": round(self_rss_mib, 3),
        "end_time_check": rep.end_time_check,
    }
    out_json.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _measure_one(plan_path: Path, media_path: Path, out_dir: Path, trial: int) -> dict:
    worker_out = out_dir / f"worker_{plan_path.stem}_t{trial}.json"
    env = dict(os.environ)
    src_path = str((Path(__file__).resolve().parents[1] / "src").resolve())
    env["PYTHONPATH"] = src_path + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")

    proc = subprocess.Popen(
        [
            sys.executable,
            str(Path(__file__).resolve()),
            "--worker",
            "--plan",
            str(plan_path),
            "--media",
            str(media_path),
            "--worker-out",
            str(worker_out),
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    tree_peak_bytes = 0
    try:
        ps_parent = psutil.Process(proc.pid)
        while proc.poll() is None:
            try:
                total = ps_parent.memory_info().rss
                for child in ps_parent.children(recursive=True):
                    try:
                        total += child.memory_info().rss
                    except (psutil.NoSuchProcess, psutil.AccessDenied):
                        pass
                if total > tree_peak_bytes:
                    tree_peak_bytes = total
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
            time.sleep(0.01)
    finally:
        _, stderr_b = proc.communicate(timeout=600)
    if proc.returncode != 0:
        raise RuntimeError(
            f"Worker failed (rc={proc.returncode}): {stderr_b.decode('utf-8', errors='replace')}"
        )

    data = json.loads(worker_out.read_text(encoding="utf-8"))
    tree_peak_mib = max(data["validator_max_rss_mib"], tree_peak_bytes / (1024.0 * 1024.0))
    return {
        "trial": trial,
        "passed": data["passed"],
        "observed_frames": data["observed_frames"],
        "elapsed_ms": data["elapsed_ms"],
        "validator_max_rss_mib": data["validator_max_rss_mib"],
        "tree_peak_rss_mib": round(tree_peak_mib, 3),
    }


def _check_legacy_parity(out_dir: Path) -> dict:
    """Compare streaming validator vs legacy raw-buffer validator on clean and mid-frame faulty clips."""
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    assert ffmpeg and ffprobe
    frames = 90
    plan_dict = {
        "schema_version": "1.0",
        "id": "PARITY-90",
        "layer": "L2",
        "fixture_id": "parity-90",
        "input": {"width": 64, "height": 64, "fps": [30, 1], "frames": frames},
        "ops": [{"op": "trim", "start": 0, "end_exclusive": frames}],
        "output": {"container": "matroska", "codec": "ffv1", "pixel_format": "gray", "audio": False},
        "expect": {
            "first_id": 0,
            "last_id": frames - 1,
            "count": frames,
            "pts_origin": 0,
            "pts_time_base": [1, 1000],
            "pts_rounding": "half_away_from_zero",
            "pts_tolerance_ticks": 0,
            "pixel_error": 0,
        },
        "timeout_s": 60,
        "required": True,
    }
    plan = validate_plan(plan_dict)
    oracle = compute_output_oracle(plan)
    clean_mkv = out_dir / "parity_clean.mkv"
    _generate_streaming_mkv(clean_mkv, width=64, height=64, frames=frames)

    # Create a faulty clip with frame 45 duplicated from frame 44
    from veb.mutations import inject_m02_duplicate_mid_frame

    faulty_mkv = out_dir / "parity_faulty_f45.mkv"
    inject_m02_duplicate_mid_frame(clean_mkv, faulty_mkv, plan=plan, target_index=45)

    comparisons = {}
    for label, target in (("clean", clean_mkv), ("faulty_frame_45", faulty_mkv)):
        s_rep = validate_media_against_oracle(oracle, target)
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
        l_rep = validate_raw_stream_against_oracle(
            oracle, raw_bytes, pts_list, last_frame_duration=last_dur, check_end_time=True
        )
        comparisons[label] = {
            "streaming_passed": s_rep.passed,
            "legacy_passed": l_rep.passed,
            "verdicts_match": (s_rep.passed == l_rep.passed and s_rep.error_codes == l_rep.error_codes),
            "streaming_first_content_error": s_rep.first_content_error,
            "legacy_first_content_error": l_rep.first_content_error,
            "first_mismatch_identical": (s_rep.first_content_error == l_rep.first_content_error),
        }
    return comparisons


def main() -> int:
    parser = argparse.ArgumentParser(description="P1-E Streaming validator RSS & scaling benchmark")
    parser.add_argument("--worker", action="store_true")
    parser.add_argument("--plan", type=Path)
    parser.add_argument("--media", type=Path)
    parser.add_argument("--worker-out", type=Path)
    parser.add_argument("--scales", type=int, nargs="+", default=[900, 9000, 90000])
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--check-4k", action="store_true")
    parser.add_argument("--check-parity", action="store_true")
    parser.add_argument("--out-dir", type=Path, default=None)
    args = parser.parse_args()

    if args.worker:
        assert args.plan and args.media and args.worker_out
        _run_validator_worker(args.plan, args.media, args.worker_out)
        return 0

    out_dir = (args.out_dir or Path(tempfile.mkdtemp(prefix="veb-p1e-mem-"))).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    csv_path = out_dir / "validator_memory.csv"
    summary_path = out_dir / "validator_memory_summary.json"

    rows: list[dict] = []
    medians_by_scale: dict[int, float] = {}
    tree_medians_by_scale: dict[int, float] = {}

    for frames in args.scales:
        media_path = out_dir / f"in_{frames}.mkv"
        plan_path = out_dir / f"plan_{frames}.json"
        plan_dict = {
            "schema_version": "1.0",
            "id": f"MEM-{frames}",
            "layer": "L2",
            "fixture_id": f"mem-{frames}",
            "input": {"width": 64, "height": 64, "fps": [30, 1], "frames": frames},
            "ops": [{"op": "trim", "start": 0, "end_exclusive": frames}],
            "output": {"container": "matroska", "codec": "ffv1", "pixel_format": "gray", "audio": False},
            "expect": {
                "first_id": 0,
                "last_id": frames - 1,
                "count": frames,
                "pts_origin": 0,
                "pts_time_base": [1, 1000],
                "pts_rounding": "half_away_from_zero",
                "pts_tolerance_ticks": 0,
                "pixel_error": 0,
            },
            "timeout_s": 600,
            "required": True,
        }
        validate_plan(plan_dict)
        plan_path.write_text(json.dumps(plan_dict, indent=2), encoding="utf-8")
        _generate_streaming_mkv(media_path, width=64, height=64, frames=frames)

        rss_samples: list[float] = []
        tree_samples: list[float] = []
        for trial in range(1, args.trials + 1):
            rec = _measure_one(plan_path, media_path, out_dir, trial)
            rec["frames"] = frames
            rec["resolution"] = "64x64"
            rows.append(rec)
            rss_samples.append(rec["validator_max_rss_mib"])
            tree_samples.append(rec["tree_peak_rss_mib"])
        medians_by_scale[frames] = round(float(median(rss_samples)), 3)
        tree_medians_by_scale[frames] = round(float(median(tree_samples)), 3)

    if args.check_4k:
        media_4k = out_dir / "in_4k_6.mkv"
        plan_4k = out_dir / "plan_4k_6.json"
        plan_dict = {
            "schema_version": "1.0",
            "id": "MEM-4K-6",
            "layer": "L2",
            "fixture_id": "mem-4k-6",
            "input": {"width": 3840, "height": 2160, "fps": [30, 1], "frames": 6},
            "ops": [{"op": "trim", "start": 0, "end_exclusive": 6}],
            "output": {"container": "matroska", "codec": "ffv1", "pixel_format": "gray", "audio": False},
            "expect": {
                "first_id": 0,
                "last_id": 5,
                "count": 6,
                "pts_origin": 0,
                "pts_time_base": [1, 1000],
                "pts_rounding": "half_away_from_zero",
                "pts_tolerance_ticks": 0,
                "pixel_error": 0,
            },
            "timeout_s": 120,
            "required": True,
        }
        validate_plan(plan_dict)
        plan_4k.write_text(json.dumps(plan_dict, indent=2), encoding="utf-8")
        _generate_streaming_mkv(media_4k, width=3840, height=2160, frames=6)
        rec_4k = _measure_one(plan_4k, media_4k, out_dir, 1)
        rec_4k["frames"] = 6
        rec_4k["resolution"] = "3840x2160"
        rows.append(rec_4k)

    parity = _check_legacy_parity(out_dir) if args.check_parity else None

    fieldnames = [
        "resolution",
        "frames",
        "trial",
        "passed",
        "observed_frames",
        "elapsed_ms",
        "validator_max_rss_mib",
        "tree_peak_rss_mib",
    ]
    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)

    growth_mib: float | None = None
    criterion_passed: bool | None = None
    if 900 in medians_by_scale and 90000 in medians_by_scale:
        growth_mib = round(medians_by_scale[90000] - medians_by_scale[900], 3)
        criterion_passed = growth_mib <= PROPOSED_MAX_GROWTH_MIB

    summary = {
        "platform": platform.platform(),
        "python_version": platform.python_version(),
        "proposed_max_growth_mib": PROPOSED_MAX_GROWTH_MIB,
        "medians_validator_rss_mib": medians_by_scale,
        "medians_tree_peak_rss_mib": tree_medians_by_scale,
        "growth_90000_vs_900_mib": growth_mib,
        "criterion_passed": criterion_passed,
        "legacy_parity": parity,
        "csv_path": str(csv_path),
    }
    summary_path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, indent=2))
    return 0 if criterion_passed is not False else 1


if __name__ == "__main__":
    sys.exit(main())

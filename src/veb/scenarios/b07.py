"""B07 scenario: 1-character Korean subtitle edit with full re-render vs closed-GOP partial cache comparison."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from veb.adapters.base import CommandSpec, PreparedJob
from veb.adapters.ffmpeg import register_ffmpeg_builder
from veb.contracts.b04 import B04ScenarioPlan, resolve_b04_font_path
from veb.contracts.b07 import B07ScenarioPlan, load_b07_plan_file, validate_b07_plan
from veb.fixtures.b04 import build_b04_fixture
from veb.fixtures.b04_font import (
    load_b04_font,
    render_overlay_frame_rgba,
    render_subtitle_layout,
    write_rgba_png,
)
from veb.fixtures.frame_id import verify_fixture_manifest
from veb.metrics import MetricRecord
from veb.scenarios.b04 import build_b04_ffmpeg_argv, materialize_b04_overlay_sequence
from veb.scenarios.registry import (
    ScenarioHandler,
    ScenarioValidationOutcome,
    VerifiedInputs,
    register_scenario,
)
from veb.validators.b07 import validate_b07_output


@dataclass
class B07ExecutionResult:
    baseline_path: Path
    full_edited_path: Path
    partial_edited_path: Path
    baseline_export_ns: int
    full_export_ns: int
    full_raster_ns: int
    partial_export_ns: int
    partial_raster_ns: int
    partial_concat_ns: int
    total_segments: int
    partial_segments_reencoded: int
    partial_segments_reused: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "baseline_path": str(self.baseline_path),
            "full_edited_path": str(self.full_edited_path),
            "partial_edited_path": str(self.partial_edited_path),
            "baseline_export_ns": self.baseline_export_ns,
            "full_export_ns": self.full_export_ns,
            "full_raster_ns": self.full_raster_ns,
            "partial_export_ns": self.partial_export_ns,
            "partial_raster_ns": self.partial_raster_ns,
            "partial_concat_ns": self.partial_concat_ns,
            "total_segments": self.total_segments,
            "partial_segments_reencoded": self.partial_segments_reencoded,
            "partial_segments_reused": self.partial_segments_reused,
            "speedup_ratio_full_over_partial": round(
                self.full_export_ns / max(1, self.partial_export_ns), 3
            ),
        }


def _sha256_file_bytes(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def _cache_meta_path(seg_path: Path) -> Path:
    return seg_path.with_name(seg_path.name + ".meta.json")


def _cleanup_stale_cache_temps(cache_dir: Path) -> None:
    if not cache_dir.is_dir():
        return
    for p in list(cache_dir.glob(".tmp.*")):
        try:
            if p.is_file():
                p.unlink()
        except OSError:
            pass


def _is_valid_cached_segment(seg_path: Path, expected_frames: int) -> bool:
    meta_path = _cache_meta_path(seg_path)
    if not seg_path.is_file() or not meta_path.is_file():
        if seg_path.is_file():
            try:
                seg_path.unlink()
            except OSError:
                pass
        return False
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        st_size = seg_path.stat().st_size
        if (
            not isinstance(meta, dict)
            or int(meta.get("frames", -1)) != expected_frames
            or int(meta.get("size", -1)) != st_size
            or st_size <= 0
            or _sha256_file_bytes(seg_path) != str(meta.get("sha256", ""))
        ):
            raise ValueError("cache segment integrity mismatch")
        return True
    except Exception:
        for p in (seg_path, meta_path):
            try:
                if p.is_file():
                    p.unlink()
            except OSError:
                pass
        return False


def _commit_cached_segment_atomic(tmp_seg: Path, final_seg: Path, expected_frames: int) -> None:
    sha = _sha256_file_bytes(tmp_seg)
    size = tmp_seg.stat().st_size
    meta_path = _cache_meta_path(final_seg)
    meta_tmp = final_seg.parent / f".tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}.meta.json"
    meta_tmp.write_text(
        json.dumps({"sha256": sha, "size": size, "frames": expected_frames}, sort_keys=True),
        encoding="utf-8",
    )
    os.replace(tmp_seg, final_seg)
    os.replace(meta_tmp, meta_path)


def _segment_events_signature(
    plan: B04ScenarioPlan,
    sf: int,
    ef: int,
    *,
    source_video: Path,
    font_path: Path | None = None,
    source_sha256: str | None = None,
    font_bytes_sha256: str | None = None,
) -> str:
    src_sha = source_sha256 if source_sha256 is not None else _sha256_file_bytes(source_video)
    fpath = font_path if font_path is not None else resolve_b04_font_path(plan.font.path)
    f_sha = font_bytes_sha256 if font_bytes_sha256 is not None else _sha256_file_bytes(fpath)

    relevant = []
    for ev in plan.render_op.events:
        if ev.end_frame > sf and ev.start_frame < ef:
            relevant.append(
                {
                    "id": ev.id,
                    "text": ev.text_nfc,
                    "sf": max(0, ev.start_frame - sf),
                    "ef": min(ef - sf, ev.end_frame - sf),
                    "x": ev.x,
                    "y": ev.y,
                    "fg": list(ev.fg_rgb),
                }
            )
    payload = {
        "schema": "b07-seg-cache-v2",
        "source_sha256": src_sha,
        "font_bytes_sha256": f_sha,
        "font_plan_sha256": plan.font.sha256,
        "font_layout": [
            plan.font.scale,
            plan.font.char_spacing,
            plan.font.line_spacing,
            plan.font.normalization,
        ],
        "sf": sf,
        "ef": ef,
        "w": plan.input.width,
        "h": plan.input.height,
        "fps": [plan.input.fps.numerator, plan.input.fps.denominator],
        "out": [
            plan.output.pixel_format,
            plan.output.color_primaries,
            plan.output.color_trc,
            plan.output.colorspace,
            plan.output.color_range,
            plan.output.sar,
        ],
        "enc": [
            plan.render_op.encoder,
            plan.render_op.preset,
            plan.render_op.crf,
            plan.render_op.bframes,
            plan.render_op.threads,
            ef - sf,
        ],
        "events": relevant,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()[:24]


def _render_b04_segment(
    plan: B04ScenarioPlan,
    source_video: Path,
    sf: int,
    ef: int,
    seg_out: Path,
    work_dir: Path,
    ffmpeg_path: str,
) -> tuple[int, int]:
    """Render a single closed-GOP segment [sf, ef) of a B04 plan. Returns (raster_ns, encode_ns)."""
    seg_len = ef - sf
    t_r0 = time.perf_counter_ns()
    fpath = resolve_b04_font_path(plan.font.path)
    font = load_b04_font(fpath, expected_sha256=plan.font.sha256)
    w, h = plan.input.width, plan.input.height

    ov_dir = work_dir / f"seg_{sf:05d}_{ef:05d}"
    unique_dir = ov_dir / "_unique"
    seq_dir = ov_dir / "_seq"
    unique_dir.mkdir(parents=True, exist_ok=True)
    seq_dir.mkdir(parents=True, exist_ok=True)

    blank_png = unique_dir / "blank.png"
    write_rgba_png(blank_png, w, h, bytes(w * h * 4))
    png_cache: dict[tuple[int, ...], Path] = {(): blank_png}

    active_evs = [ev for ev in plan.render_op.events if ev.end_frame > sf and ev.start_frame < ef]
    layouts = []
    for ev in active_evs:
        lay = render_subtitle_layout(
            ev.text_nfc,
            font,
            origin_x=ev.x,
            origin_y=ev.y,
            scale=plan.font.scale,
            char_spacing=plan.font.char_spacing,
            line_spacing=plan.font.line_spacing,
            normalization=plan.font.normalization,
        )
        layouts.append((lay, ev.fg_rgb))

    for local_f in range(seg_len):
        abs_f = sf + local_f
        key = tuple(i for i, ev in enumerate(active_evs) if ev.start_frame <= abs_f < ev.end_frame)
        target_png = png_cache.get(key)
        if target_png is None:
            rgba = render_overlay_frame_rgba(width=w, height=h, layouts=[layouts[i] for i in key])
            target_png = unique_dir / ("st_" + "_".join(str(i) for i in key) + ".png")
            write_rgba_png(target_png, w, h, rgba)
            png_cache[key] = target_png
        link_path = seq_dir / f"frame_{local_f:05d}.png"
        if link_path.exists() or link_path.is_symlink():
            link_path.unlink()
        os.symlink(target_png.resolve(), link_path)
    raster_ns = time.perf_counter_ns() - t_r0

    fps = plan.input.fps
    fps_str = f"{fps.numerator}/{fps.denominator}"
    tb_den = fps.numerator * 512
    pts_step = 512 * fps.denominator
    op = plan.render_op
    filter_complex = (
        f"[0:v]trim=start_frame={sf}:end_frame={ef},settb=1/{tb_den},setpts=N*{pts_step}[base];"
        f"[1:v]settb=1/{tb_den},setpts=N*{pts_step}[ov];"
        f"[base][ov]overlay=0:0:eof_action=endall,setsar=1:1[vout]"
    )
    cmd = [
        ffmpeg_path, "-y", "-nostdin", "-v", "error", "-xerror",
        "-i", str(source_video),
        "-framerate", fps_str, "-start_number", "0", "-i", str(seq_dir / "frame_%05d.png"),
        "-filter_complex", filter_complex,
        "-map", "[vout]", "-an",
        "-c:v", op.encoder, "-preset", op.preset, "-crf", str(op.crf),
        "-g", str(seg_len), "-keyint_min", str(seg_len), "-sc_threshold", "0",
        "-bf", str(op.bframes), "-threads:v", str(op.threads),
        "-r", fps_str, "-fps_mode", "cfr",
        "-pix_fmt", plan.output.pixel_format,
        "-color_primaries", plan.output.color_primaries,
        "-color_trc", plan.output.color_trc,
        "-colorspace", plan.output.colorspace,
        "-color_range", plan.output.color_range,
        "-video_track_timescale", str(tb_den),
        "-movflags", "+faststart",
        str(seg_out),
    ]
    t_e0 = time.perf_counter_ns()
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=plan.timeout_s)
    encode_ns = time.perf_counter_ns() - t_e0
    if proc.returncode != 0:
        raise RuntimeError(f"B07 segment encode failed: {proc.stderr.decode('utf-8', errors='replace')[-400:]}")
    return raster_ns, encode_ns


def _concat_segments_lossless(
    seg_paths: list[Path],
    output_path: Path,
    ffmpeg_path: str,
    timeout_s: int,
    tb_den: int = 15360,
) -> int:
    list_file = output_path.parent / f"{output_path.stem}_concat.txt"
    lines = [f"file '{p.resolve().as_posix()}'" for p in seg_paths]
    list_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    t0 = time.perf_counter_ns()
    proc = subprocess.run(
        [
            ffmpeg_path, "-y", "-nostdin", "-v", "error", "-xerror",
            "-f", "concat", "-safe", "0", "-i", str(list_file),
            "-c", "copy", "-video_track_timescale", str(tb_den),
            "-movflags", "+faststart", str(output_path),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout_s,
    )
    dt = time.perf_counter_ns() - t0
    if proc.returncode != 0:
        raise RuntimeError(f"B07 concat failed: {proc.stderr.decode('utf-8', errors='replace')[-400:]}")
    return dt


def _render_plan_via_segment_cache(
    plan: B04ScenarioPlan,
    source_video: Path,
    segment_frames: int,
    cache_dir: Path,
    work_dir: Path,
    output_path: Path,
    ffmpeg_path: str,
) -> tuple[int, int, int, int, int]:
    """Render plan using content-addressed closed-GOP segment cache with atomic writes and corruption verification."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)
    _cleanup_stale_cache_temps(cache_dir)
    t_all0 = time.perf_counter_ns()
    src_sha = _sha256_file_bytes(source_video)
    fpath = resolve_b04_font_path(plan.font.path)
    font_sha = _sha256_file_bytes(fpath)

    seg_paths: list[Path] = []
    total_raster = 0
    reencoded = 0
    reused = 0
    n_segs = plan.input.frames // segment_frames
    tb_den = plan.input.fps.numerator * 512
    for k in range(n_segs):
        sf = k * segment_frames
        ef = sf + segment_frames
        sig = _segment_events_signature(
            plan,
            sf,
            ef,
            source_video=source_video,
            font_path=fpath,
            source_sha256=src_sha,
            font_bytes_sha256=font_sha,
        )
        cached = cache_dir / f"seg_{k:03d}_{sig}.mp4"
        if _is_valid_cached_segment(cached, segment_frames):
            reused += 1
        else:
            tmp_seg = cache_dir / f".tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}.seg_{k:03d}_{sig}.mp4"
            try:
                r_ns, _ = _render_b04_segment(
                    plan=plan,
                    source_video=source_video,
                    sf=sf,
                    ef=ef,
                    seg_out=tmp_seg,
                    work_dir=work_dir,
                    ffmpeg_path=ffmpeg_path,
                )
                _commit_cached_segment_atomic(tmp_seg, cached, segment_frames)
            finally:
                if tmp_seg.exists():
                    try:
                        tmp_seg.unlink()
                    except OSError:
                        pass
            total_raster += r_ns
            reencoded += 1
        seg_paths.append(cached)
    concat_ns = _concat_segments_lossless(seg_paths, output_path, ffmpeg_path, plan.timeout_s, tb_den=tb_den)
    total_ns = time.perf_counter_ns() - t_all0
    return total_ns, total_raster, concat_ns, reencoded, reused


def _render_b04_full(
    plan: B04ScenarioPlan,
    source_video: Path,
    output_path: Path,
    work_dir: Path,
    ffmpeg_path: str,
) -> tuple[int, int]:
    """Full single-pass B04 re-render. Returns (total_ns, raster_ns)."""
    if output_path.exists():
        output_path.unlink()
    t0 = time.perf_counter_ns()
    pat, raster_ns = materialize_b04_overlay_sequence(plan, work_dir / "full_ov")
    argv = build_b04_ffmpeg_argv(
        ffmpeg_path,
        plan,
        bg_input_path=source_video,
        overlay_pattern=pat,
        output_path=output_path,
    )
    proc = subprocess.run(list(argv), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=plan.timeout_s)
    total_ns = time.perf_counter_ns() - t0
    if proc.returncode != 0:
        raise RuntimeError(f"B07 full render failed: {proc.stderr.decode('utf-8', errors='replace')[-400:]}")
    return total_ns, raster_ns


def execute_b07_paths(
    plan: B07ScenarioPlan,
    source_video: Path,
    work_dir: Path,
    *,
    ffmpeg_path: str | None = None,
) -> B07ExecutionResult:
    """Execute baseline build + full edited re-render + partial segment-cached edit under identical contract."""
    ff = ffmpeg_path or shutil.which("ffmpeg")
    if not ff:
        raise RuntimeError("ffmpeg not found on PATH")
    wd = Path(work_dir)
    wd.mkdir(parents=True, exist_ok=True)
    seg_frames = plan.edit_op.segment_frames
    total_segments = plan.base_plan.input.frames // seg_frames

    cache_dir = wd / "segment_cache"
    baseline_path = wd / "b07_baseline.mp4"
    full_edited_path = wd / "b07_edited_full.mp4"
    partial_edited_path = wd / "b07_edited_partial.mp4"

    base_ns, _, _, _, _ = _render_plan_via_segment_cache(
        plan=plan.base_plan,
        source_video=source_video,
        segment_frames=seg_frames,
        cache_dir=cache_dir,
        work_dir=wd / "base_segs",
        output_path=baseline_path,
        ffmpeg_path=ff,
    )
    full_ns, full_raster_ns = _render_b04_full(
        plan=plan.edited_plan,
        source_video=source_video,
        output_path=full_edited_path,
        work_dir=wd / "full_work",
        ffmpeg_path=ff,
    )
    partial_ns, partial_raster_ns, partial_concat_ns, reenc, reused = _render_plan_via_segment_cache(
        plan=plan.edited_plan,
        source_video=source_video,
        segment_frames=seg_frames,
        cache_dir=cache_dir,
        work_dir=wd / "partial_segs",
        output_path=partial_edited_path,
        ffmpeg_path=ff,
    )

    res = B07ExecutionResult(
        baseline_path=baseline_path,
        full_edited_path=full_edited_path,
        partial_edited_path=partial_edited_path,
        baseline_export_ns=base_ns,
        full_export_ns=full_ns,
        full_raster_ns=full_raster_ns,
        partial_export_ns=partial_ns,
        partial_raster_ns=partial_raster_ns,
        partial_concat_ns=partial_concat_ns,
        total_segments=total_segments,
        partial_segments_reencoded=reenc,
        partial_segments_reused=reused,
    )
    (wd / "b07_path_comparison.json").write_text(
        json.dumps(res.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return res


def _ffmpeg_builder_b07(ffmpeg_path: str, job: PreparedJob) -> CommandSpec:
    plan: B07ScenarioPlan = job.plan
    plan_snapshot = job.workdir / "b07_plan_snapshot.json"
    plan_snapshot.write_text(json.dumps(plan.raw, ensure_ascii=False, indent=2), encoding="utf-8")
    exec_dir = job.output_path.parent / "b07_exec"
    argv = (
        sys.executable, "-m", "veb.scenarios.b07",
        "--plan", str(plan_snapshot),
        "--source", str(job.input_path),
        "--work-dir", str(exec_dir),
        "--output", str(job.output_path),
        "--ffmpeg", ffmpeg_path,
    )
    return CommandSpec(
        argv=argv,
        expected_output_path=job.output_path,
        cwd=job.workdir,
        extra_env={"PYTHONPATH": str(Path(__file__).resolve().parents[2])},
    )


def _b07_build_fixtures(plan: B07ScenarioPlan, *, output_dir: Path, manifests_dir: Path) -> dict[str, Any]:
    return build_b04_fixture(plan.base_plan, output_dir=output_dir, manifests_dir=manifests_dir)


def _b07_verify_inputs(plan: B07ScenarioPlan, *, manifests_dir: Path) -> VerifiedInputs:
    manifest_path = Path(manifests_dir) / f"{plan.fixture_id}.manifest.json"
    manifest = verify_fixture_manifest(manifest_path)
    src_media = Path(manifest["media_path"])
    if not src_media.is_absolute():
        src_media = (manifest_path.parent / src_media).resolve()
    sha = str(manifest["sha256"])
    return VerifiedInputs(
        input_paths=(src_media,),
        input_sha256=sha,
        project_id=str(manifest.get("project_id", plan.project_id)),
        manifest=manifest,
        per_input_hashes=({"fixture_id": plan.fixture_id, "sha256": sha, "path": str(src_media)},),
    )


def _b07_validate_source(plan: B07ScenarioPlan, manifest: dict[str, Any]) -> Any:
    frames = int(manifest.get("verified_frames", plan.base_plan.input.frames))
    return SimpleNamespace(
        passed=True,
        observed_frame_count=frames,
        to_dict=lambda: {"passed": True, "frames": frames, "fixture_id": plan.fixture_id},
    )


def _b07_validate_output(
    plan: B07ScenarioPlan,
    output_path: Path,
    *,
    source_manifest: dict[str, Any] | None = None,
    work_dir: Path | None = None,
) -> ScenarioValidationOutcome:
    del work_dir
    assert source_manifest is not None
    ref_bg = Path(source_manifest["media_path"])
    exec_dir = output_path.parent / "b07_exec"
    baseline_path = exec_dir / "b07_baseline.mp4"
    full_path = exec_dir / "b07_edited_full.mp4"

    rep_partial = validate_b07_output(
        plan,
        edited_media=output_path,
        reference_bg_media=ref_bg,
        baseline_media=baseline_path if baseline_path.is_file() else None,
        timeout_s=float(plan.timeout_s),
    )
    rep_full = None
    if full_path.is_file() and full_path.resolve() != output_path.resolve():
        rep_full = validate_b07_output(
            plan,
            edited_media=full_path,
            reference_bg_media=ref_bg,
            baseline_media=baseline_path if baseline_path.is_file() else None,
            timeout_s=float(plan.timeout_s),
        )

    passed = rep_partial.passed and (rep_full.passed if rep_full is not None else True)
    codes = list(rep_partial.error_codes)
    if rep_full is not None:
        for c in rep_full.error_codes:
            if c not in codes:
                codes.append(c)

    comp_path = exec_dir / "b07_path_comparison.json"
    comp = json.loads(comp_path.read_text(encoding="utf-8")) if comp_path.is_file() else {}
    extra: list[MetricRecord] = []
    if comp:
        extra.extend(
            [
                MetricRecord("b07_full_export_ns", float(comp["full_export_ns"]), "ns", "export"),
                MetricRecord("b07_partial_export_ns", float(comp["partial_export_ns"]), "ns", "export"),
                MetricRecord("b07_speedup_ratio", float(comp["speedup_ratio_full_over_partial"]), "ratio", "export"),
            ]
        )

    payload = {
        "partial_cache_validation": rep_partial.to_dict(),
        "full_rerender_validation": rep_full.to_dict() if rep_full is not None else None,
        "path_comparison": comp,
    }
    return ScenarioValidationOutcome(
        passed=passed,
        error_codes=tuple(codes),
        total_errors=rep_partial.total_errors + (rep_full.total_errors if rep_full is not None else 0),
        report_dict=payload,
        raw_report=rep_partial,
        extra_metrics=tuple(extra),
    )


def _b07_evaluate_mutations(
    plan: B07ScenarioPlan,
    *,
    golden_output_path: Path,
    work_dir: Path,
    source_manifest: dict[str, Any] | None = None,
) -> Any:
    from veb.mutations.b07 import run_b07_mutation_suite

    assert source_manifest is not None
    src = Path(source_manifest["media_path"])
    exec_dir = golden_output_path.parent / "b07_exec"
    baseline_video = exec_dir / "b07_baseline.mp4"
    full_video = exec_dir / "b07_edited_full.mp4"
    if not baseline_video.is_file():
        res = execute_b07_paths(plan, src, work_dir=work_dir / "exec_mut")
        baseline_video = res.baseline_path
        full_video = res.full_edited_path
    return run_b07_mutation_suite(
        plan=plan,
        source_video=src,
        baseline_video=baseline_video,
        clean_edited_video=full_video if full_video.is_file() else golden_output_path,
        work_dir=work_dir / "mutations",
    )


def _b07_plan_summary(plan: B07ScenarioPlan, plan_path: Path) -> dict[str, Any]:
    return {
        "status": "VALID",
        "plan_path": str(plan_path.resolve()),
        "id": plan.id,
        "scenario_kind": "b07",
        "layer": plan.layer,
        "sha256": plan.sha256,
        "fixture_id": plan.fixture_id,
        "target_event_id": plan.edit_op.target_event_id,
        "original_text": plan.edit_op.original_text,
        "edited_text": plan.edit_op.edited_text,
        "segment_frames": plan.edit_op.segment_frames,
    }


def register_b07_scenario() -> None:
    register_ffmpeg_builder("b07", _ffmpeg_builder_b07)
    register_scenario(
        ScenarioHandler(
            kind="b07",
            parse_plan=validate_b07_plan,
            plan_to_dict=lambda p: p.raw,
            build_fixtures=_b07_build_fixtures,
            verify_inputs=_b07_verify_inputs,
            validate_source=_b07_validate_source,
            validate_output=_b07_validate_output,
            evaluate_mutations=_b07_evaluate_mutations,
            plan_summary=_b07_plan_summary,
        )
    )


def _cli_main() -> int:
    ap = argparse.ArgumentParser(description="Execute B07 full vs partial-cache comparison")
    ap.add_argument("--plan", required=True)
    ap.add_argument("--source", required=True)
    ap.add_argument("--work-dir", required=True)
    ap.add_argument("--output", required=True)
    ap.add_argument("--ffmpeg", default=None)
    args = ap.parse_args()
    plan = load_b07_plan_file(Path(args.plan))
    res = execute_b07_paths(plan, Path(args.source), Path(args.work_dir), ffmpeg_path=args.ffmpeg)
    shutil.copy2(res.partial_edited_path, Path(args.output))
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli_main())

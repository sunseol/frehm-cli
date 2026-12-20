"""B12 10-step AI sequential editing scenario: separates replay_fixed_history from live agent_live_session."""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from veb.adapters.base import CommandSpec, PreparedJob
from veb.adapters.ffmpeg import register_ffmpeg_builder
from veb.contracts.b04 import resolve_b04_font_path
from veb.contracts.b12 import (
    B12ScenarioPlan,
    apply_b12_action,
    initial_b12_state,
    load_b12_plan_file,
    validate_b12_plan,
)
from veb.fixtures.b04_font import load_b04_font, render_subtitle_layout
from veb.fixtures.b06 import _write_stereo_wav
from veb.fixtures.frame_id import verify_fixture_manifest
from veb.metrics import MetricRecord
from veb.scenarios.registry import (
    ScenarioHandler,
    ScenarioValidationOutcome,
    VerifiedInputs,
    register_scenario,
)
from veb.validators.b12 import _check_step_assertions, validate_b12_output

try:
    import numpy as _np  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    _np = None


# initial_b12_state and apply_b12_action are imported from veb.contracts.b12 for shared oracle reuse.


def render_b12_state_to_video(
    plan: B12ScenarioPlan,
    state: dict[str, Any],
    work_dir: Path,
    output_path: Path,
    *,
    ffmpeg_path: str | None = None,
) -> int:
    """Render current B12 timeline state via real FFmpeg (H.264 BT.709 + mixed 48kHz stereo audio)."""
    ff = ffmpeg_path or shutil.which("ffmpeg")
    if not ff:
        raise RuntimeError("ffmpeg not found on PATH")
    assert _np is not None
    wd = Path(work_dir)
    wd.mkdir(parents=True, exist_ok=True)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    w, h = plan.input.width, plan.input.height
    tr = state["trim"]
    n_frames = int(tr["end_frame"]) - int(tr["start_frame"])
    fps = plan.input.fps
    fps_str = f"{fps.numerator}/{fps.denominator}"
    dur_s = n_frames / float(fps)
    sr = plan.input.sample_rate

    # Synthesize voice + bgm WAVs matching duration and mix via FFmpeg volume+amix
    voice_wav = wd / "b12_voice.wav"
    bgm_wav = wd / "b12_bgm.wav"
    n_samp = int(round(dur_s * sr))
    t = _np.arange(n_samp, dtype=_np.float64) / float(sr)
    _write_stereo_wav(voice_wav, sr, 0.28 * _np.sin(2.0 * math.pi * 1000.0 * t), _np.zeros(n_samp))
    _write_stereo_wav(bgm_wav, sr, _np.zeros(n_samp), 0.35 * _np.sin(2.0 * math.pi * 250.0 * t))

    font = load_b04_font(resolve_b04_font_path(plan.font.path), expected_sha256=plan.font.sha256)
    sub_layouts = []
    for sub in state.get("subtitles", []):
        lay = render_subtitle_layout(
            sub["text"], font,
            origin_x=int(sub["x"]), origin_y=int(sub["y"]),
            scale=plan.font.scale, char_spacing=plan.font.char_spacing,
            line_spacing=plan.font.line_spacing, normalization=plan.font.normalization,
        )
        sub_layouts.append((sub, lay))

    sorted_layers = sorted(state.get("layers", []), key=lambda ly: (int(ly["z_index"]), str(ly["id"])))

    au = state.get("audio", {})
    use_audio = bool(au.get("enabled", False))
    v_db = float(au.get("voice_gain_db", 0.0))
    b_db = float(au.get("bgm_gain_db", -6.0))

    cmd = [
        ff, "-y", "-nostdin", "-v", "error", "-xerror",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{w}x{h}", "-r", fps_str, "-i", "-",
    ]
    if use_audio:
        cmd.extend(["-i", str(voice_wav), "-i", str(bgm_wav)])
        fc = (
            "[0:v]scale=in_color_matrix=bt709:out_color_matrix=bt709:out_range=tv,format=yuv420p,setsar=1:1[vout];"
            f"[1:a]volume={v_db}dB[va];[2:a]volume={b_db}dB[ba];"
            "[va][ba]amix=inputs=2:duration=shortest:dropout_transition=0:normalize=0[aout]"
        )
        cmd.extend(
            [
                "-filter_complex", fc,
                "-map", "[vout]", "-map", "[aout]",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-threads:v", "2",
                "-r", fps_str, "-fps_mode", "cfr", "-pix_fmt", "yuv420p",
                "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709", "-color_range", "tv",
                "-c:a", "aac", "-b:a", "192k", "-ar", str(sr), "-ac", "2",
                "-shortest", "-movflags", "+faststart",
                str(output_path),
            ]
        )
    else:
        cmd.extend(
            [
                "-vf", "scale=in_color_matrix=bt709:out_color_matrix=bt709:out_range=tv,format=yuv420p,setsar=1:1",
                "-an",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-threads:v", "2",
                "-r", fps_str, "-fps_mode", "cfr", "-pix_fmt", "yuv420p",
                "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709", "-color_range", "tv",
                "-movflags", "+faststart",
                str(output_path),
            ]
        )

    t0 = time.perf_counter_ns()
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    assert proc.stdin is not None
    bg = plan.input.bg_rgb
    try:
        for f in range(n_frames):
            rgb = _np.empty((h, w, 3), dtype=_np.uint8)
            rgb[:, :, 0] = bg[0]
            rgb[:, :, 1] = bg[1]
            rgb[:, :, 2] = bg[2]
            for ly in sorted_layers:
                if int(ly["start_frame"]) <= f < int(ly["end_frame"]):
                    x0, y0 = int(ly["x"]), int(ly["y"])
                    x1 = min(w, x0 + int(ly["width"]))
                    y1 = min(h, y0 + int(ly["height"]))
                    rgba = ly["rgba"]
                    a = int(rgba[3])
                    if a == 255:
                        rgb[y0:y1, x0:x1, 0] = rgba[0]
                        rgb[y0:y1, x0:x1, 1] = rgba[1]
                        rgb[y0:y1, x0:x1, 2] = rgba[2]
                    else:
                        inv = 255 - a
                        roi = rgb[y0:y1, x0:x1].astype(_np.int32)
                        for ch_i in range(3):
                            roi[:, :, ch_i] = (int(rgba[ch_i]) * a + roi[:, :, ch_i] * inv + 127) // 255
                        rgb[y0:y1, x0:x1] = roi.astype(_np.uint8)
            for sub, lay in sub_layouts:
                if int(sub["start_frame"]) <= f < int(sub["end_frame"]):
                    fg = sub["fg_rgb"]
                    mask = lay.mask
                    lw, lh = lay.width, lay.height
                    ox, oy_l = lay.origin_x, lay.origin_y
                    for ly_i in range(lh):
                        py = oy_l + ly_i
                        if not (0 <= py < h):
                            continue
                        row_off = ly_i * lw
                        for lx_i in range(lw):
                            if mask[row_off + lx_i]:
                                px = ox + lx_i
                                if 0 <= px < w:
                                    rgb[py, px, 0] = fg[0]
                                    rgb[py, px, 1] = fg[1]
                                    rgb[py, px, 2] = fg[2]
            proc.stdin.write(rgb.tobytes())
    finally:
        proc.stdin.close()
    err_b = proc.stderr.read() if proc.stderr is not None else b""
    proc.wait(timeout=plan.timeout_s)
    dt = time.perf_counter_ns() - t0
    if proc.returncode != 0:
        raise RuntimeError(f"B12 FFmpeg render failed: {err_b.decode('utf-8', errors='replace')[-400:]}")
    return dt


def build_b12_fixture(plan: B12ScenarioPlan, *, output_dir: Path, manifests_dir: Path) -> dict[str, Any]:
    out_dir = Path(output_dir)
    mf_dir = Path(manifests_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    mf_dir.mkdir(parents=True, exist_ok=True)
    # Materialize canonical initial project state JSON as deterministic fixture
    init_state_path = (out_dir / f"{plan.fixture_id}_initial_state.json").resolve()
    init_state_path.write_text(json.dumps(initial_b12_state(plan), indent=2, ensure_ascii=False), encoding="utf-8")
    sha = hashlib.sha256(init_state_path.read_bytes()).hexdigest()
    manifest = {
        "schema_version": "1.0",
        "fixture_id": plan.fixture_id,
        "project_id": plan.project_id,
        "media_path": str(init_state_path),
        "sha256": sha,
        "verified_frames": plan.input.frames,
        "verified_pts_max_delta_ticks": 0,
    }
    (mf_dir / f"{plan.fixture_id}.manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return manifest


def execute_b12_replay(
    plan: B12ScenarioPlan,
    work_dir: Path,
    *,
    ffmpeg_path: str | None = None,
) -> tuple[Path, Path]:
    """Deterministic replay_fixed_history execution of all 10 steps + per-step check + final render."""
    wd = Path(work_dir)
    wd.mkdir(parents=True, exist_ok=True)
    state = initial_b12_state(plan)
    records: list[dict[str, Any]] = []
    failed_steps = 0
    t_all0 = time.perf_counter_ns()

    for step in plan.steps:
        t0 = time.perf_counter_ns()
        state = apply_b12_action(state, step.action, step.params)
        mm = _check_step_assertions(state, step.expected_assertions)
        ok = len(mm) == 0
        if not ok:
            failed_steps += 1
        step_ns = time.perf_counter_ns() - t0
        records.append(
            {
                "step_index": step.step_index,
                "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                "instruction": step.instruction,
                "action": step.action,
                "params": step.params,
                "status": "PASS" if ok else "FAIL",
                "mismatches": mm,
                "step_ns": step_ns,
                "human_intervention": False,
                "external_api_calls": 0,
                "state_after": copy.deepcopy(state),
            }
        )

    final_mp4 = wd / "b12_final.mp4"
    render_ns = render_b12_state_to_video(plan, state, work_dir=wd / "render_tmp", output_path=final_mp4, ffmpeg_path=ffmpeg_path)
    total_ns = time.perf_counter_ns() - t_all0

    summary = {
        "plan_id": plan.id,
        "plan_sha256": plan.sha256,
        "execution_mode": "replay_fixed_history",
        "session_note": "Deterministic replay of fixed 10-step edit plan for CI/re-audit reproducibility",
        "external_api_calls": 0,
        "external_api_cost_usd": 0.0,
        "human_interventions": 0,
        "failed_steps": failed_steps,
        "total_ns": total_ns,
        "final_render_ns": render_ns,
        "final_video_path": str(final_mp4),
        "final_state": state,
        "step_records": records,
    }
    summary_path = wd / "b12_summary.json"
    summary_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    return summary_path, final_mp4


def _ffmpeg_builder_b12(ffmpeg_path: str, job: PreparedJob) -> CommandSpec:
    plan: B12ScenarioPlan = job.plan
    plan_snap = job.workdir / "b12_plan_snapshot.json"
    plan_snap.write_text(json.dumps(plan.raw, indent=2, ensure_ascii=False), encoding="utf-8")
    exec_dir = job.output_path.parent / "b12_exec"
    argv = (
        sys.executable, "-m", "veb.scenarios.b12",
        "replay",
        "--plan", str(plan_snap),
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


def _b12_verify_inputs(plan: B12ScenarioPlan, *, manifests_dir: Path) -> VerifiedInputs:
    manifest_path = Path(manifests_dir) / f"{plan.fixture_id}.manifest.json"
    manifest = verify_fixture_manifest(manifest_path)
    src = Path(manifest["media_path"])
    sha = str(manifest["sha256"])
    return VerifiedInputs(
        input_paths=(src,),
        input_sha256=sha,
        project_id=str(manifest.get("project_id", plan.project_id)),
        manifest=manifest,
        per_input_hashes=({"fixture_id": plan.fixture_id, "sha256": sha, "path": str(src)},),
    )


def _b12_validate_source(plan: B12ScenarioPlan, manifest: dict[str, Any]) -> Any:
    frames = int(manifest.get("verified_frames", plan.input.frames))
    return SimpleNamespace(passed=True, observed_frame_count=frames, to_dict=lambda: {"passed": True, "frames": frames})


def _b12_validate_output(
    plan: B12ScenarioPlan,
    output_path: Path,
    *,
    source_manifest: dict[str, Any] | None = None,
    work_dir: Path | None = None,
) -> ScenarioValidationOutcome:
    del source_manifest, work_dir
    summary_path = output_path.parent / "b12_exec" / "b12_summary.json"
    rep = validate_b12_output(plan, summary_path=summary_path, final_video_path=output_path, timeout_s=float(plan.timeout_s))
    extra = [
        MetricRecord("b12_steps_verified", rep.steps_verified, "count", "validator"),
        MetricRecord("b12_failed_steps", rep.failed_steps, "count", "validator"),
        MetricRecord("b12_human_interventions", rep.human_interventions, "count", "validator"),
        MetricRecord("b12_external_api_cost_usd", rep.external_api_cost_usd, "USD", "validator"),
    ]
    return ScenarioValidationOutcome(
        passed=rep.passed,
        error_codes=tuple(rep.error_codes),
        total_errors=rep.total_errors,
        report_dict=rep.to_dict(),
        raw_report=rep,
        extra_metrics=tuple(extra),
    )


def _b12_evaluate_mutations(
    plan: B12ScenarioPlan,
    *,
    golden_output_path: Path,
    work_dir: Path,
    source_manifest: dict[str, Any] | None = None,
) -> Any:
    from veb.mutations.b12 import run_b12_mutation_suite

    del source_manifest
    summary_path = golden_output_path.parent / "b12_exec" / "b12_summary.json"
    final_mp4 = golden_output_path
    if not summary_path.is_file():
        summary_path, final_mp4 = execute_b12_replay(plan, work_dir=work_dir / "exec_mut")
    return run_b12_mutation_suite(
        plan,
        clean_summary_path=summary_path,
        clean_final_video=final_mp4,
        work_dir=work_dir / "mutations",
    )


def _b12_plan_summary(plan: B12ScenarioPlan, plan_path: Path) -> dict[str, Any]:
    return {
        "status": "VALID",
        "plan_path": str(plan_path.resolve()),
        "id": plan.id,
        "scenario_kind": "b12",
        "layer": plan.layer,
        "sha256": plan.sha256,
        "fixture_id": plan.fixture_id,
        "step_count": len(plan.steps),
        "forbid_external_api": plan.expect.forbid_external_api,
    }


def register_b12_scenario() -> None:
    register_ffmpeg_builder("b12", _ffmpeg_builder_b12)
    register_scenario(
        ScenarioHandler(
            kind="b12",
            parse_plan=validate_b12_plan,
            plan_to_dict=lambda p: p.raw,
            build_fixtures=build_b12_fixture,
            verify_inputs=_b12_verify_inputs,
            validate_source=_b12_validate_source,
            validate_output=_b12_validate_output,
            evaluate_mutations=_b12_evaluate_mutations,
            plan_summary=_b12_plan_summary,
        )
    )


def _cli_main() -> int:
    ap = argparse.ArgumentParser(description="B12 10-step sequential editor (replay or live agent session)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_rep = sub.add_parser("replay")
    p_rep.add_argument("--plan", required=True)
    p_rep.add_argument("--work-dir", required=True)
    p_rep.add_argument("--output", required=True)
    p_rep.add_argument("--ffmpeg", default=None)

    p_init = sub.add_parser("live-init")
    p_init.add_argument("--plan", required=True)
    p_init.add_argument("--session-dir", required=True)

    p_step = sub.add_parser("live-step")
    p_step.add_argument("--plan", required=True)
    p_step.add_argument("--session-dir", required=True)
    p_step.add_argument("--step", type=int, required=True)
    p_step.add_argument("--action", required=True)
    p_step.add_argument("--params-json", required=True)
    p_step.add_argument("--agent-rationale", default="")

    p_fin = sub.add_parser("live-finalize")
    p_fin.add_argument("--plan", required=True)
    p_fin.add_argument("--session-dir", required=True)
    p_fin.add_argument("--ffmpeg", default=None)

    args = ap.parse_args()
    plan = load_b12_plan_file(Path(args.plan))

    if args.cmd == "replay":
        _, final_mp4 = execute_b12_replay(plan, Path(args.work_dir), ffmpeg_path=args.ffmpeg)
        shutil.copy2(final_mp4, Path(args.output))
        return 0

    sdir = Path(args.session_dir)
    state_file = sdir / "live_state.json"
    if args.cmd == "live-init":
        sdir.mkdir(parents=True, exist_ok=True)
        payload = {
            "plan_id": plan.id,
            "plan_sha256": plan.sha256,
            "execution_mode": "agent_live_session",
            "started_utc": datetime.now(timezone.utc).isoformat(),
            "external_api_calls": 0,
            "external_api_cost_usd": 0.0,
            "human_interventions": 0,
            "failed_steps": 0,
            "current_state": initial_b12_state(plan),
            "step_records": [],
        }
        state_file.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        print(json.dumps({"status": "INITIALIZED", "session_dir": str(sdir), "next_step": 1, "instruction": plan.steps[0].instruction}, ensure_ascii=False))
        return 0

    if args.cmd == "live-step":
        if not state_file.is_file():
            print(json.dumps({"status": "ERROR", "code": "E_SESSION_NOT_INITIALIZED", "message": f"Missing {state_file}"}))
            return 2
        sess = json.loads(state_file.read_text(encoding="utf-8"))
        expected_step = len(sess["step_records"]) + 1
        if args.step != expected_step or args.step < 1 or args.step > len(plan.steps):
            print(
                json.dumps(
                    {
                        "status": "ERROR",
                        "code": "E_STEP_OUT_OF_ORDER",
                        "expected_step": expected_step,
                        "received_step": args.step,
                        "total_steps": len(plan.steps),
                    },
                    ensure_ascii=False,
                )
            )
            return 2
        spec = plan.steps[args.step - 1]
        t0 = time.perf_counter_ns()
        params = json.loads(args.params_json)
        new_state = apply_b12_action(sess["current_state"], args.action, params)
        mm = _check_step_assertions(new_state, spec.expected_assertions)
        ok = len(mm) == 0 and args.action == spec.action and params == spec.params
        if not ok:
            sess["failed_steps"] += 1
        step_ns = time.perf_counter_ns() - t0
        sess["current_state"] = new_state
        sess["step_records"].append(
            {
                "step_index": args.step,
                "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                "instruction": spec.instruction,
                "agent_rationale": args.agent_rationale,
                "action": args.action,
                "params": params,
                "status": "PASS" if ok else "FAIL",
                "mismatches": mm,
                "step_ns": step_ns,
                "human_intervention": False,
                "external_api_calls": 0,
                "external_api_cost_usd": 0.0,
                "state_after": copy.deepcopy(new_state),
            }
        )
        state_file.write_text(json.dumps(sess, indent=2, ensure_ascii=False), encoding="utf-8")
        nxt = plan.steps[args.step].instruction if args.step < len(plan.steps) else None
        print(json.dumps({"step": args.step, "status": "PASS" if ok else "FAIL", "mismatches": mm, "next_instruction": nxt}, ensure_ascii=False))
        return 0 if ok else 1

    if args.cmd == "live-finalize":
        if not state_file.is_file():
            print(json.dumps({"status": "ERROR", "code": "E_SESSION_NOT_INITIALIZED", "message": f"Missing {state_file}"}))
            return 2
        sess = json.loads(state_file.read_text(encoding="utf-8"))
        if len(sess["step_records"]) != len(plan.steps):
            print(
                json.dumps(
                    {
                        "status": "ERROR",
                        "code": "E_INCOMPLETE_STEPS",
                        "completed_steps": len(sess["step_records"]),
                        "required_steps": len(plan.steps),
                    },
                    ensure_ascii=False,
                )
            )
            return 2
        final_mp4 = sdir / "b12_live_final.mp4"
        render_ns = render_b12_state_to_video(
            plan, sess["current_state"], work_dir=sdir / "render_tmp", output_path=final_mp4, ffmpeg_path=args.ffmpeg
        )
        summary = {
            "plan_id": plan.id,
            "plan_sha256": plan.sha256,
            "execution_mode": "agent_live_session",
            "session_note": "Executed step-by-step live inside single Antigravity conversation (no external API)",
            "started_utc": sess["started_utc"],
            "completed_utc": datetime.now(timezone.utc).isoformat(),
            "external_api_calls": 0,
            "external_api_cost_usd": 0.0,
            "human_interventions": sess["human_interventions"],
            "failed_steps": sess["failed_steps"],
            "total_step_ns": sum(int(r["step_ns"]) for r in sess["step_records"]),
            "final_render_ns": render_ns,
            "final_video_path": str(final_mp4),
            "final_state": sess["current_state"],
            "step_records": sess["step_records"],
        }
        summary_path = sdir / "b12_live_summary.json"
        summary_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
        rep = validate_b12_output(plan, summary_path=summary_path, final_video_path=final_mp4)
        (sdir / "b12_live_validation.json").write_text(json.dumps(rep.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")
        print(json.dumps({"status": "PASS" if rep.passed else "FAIL", "summary_path": str(summary_path), "final_video": str(final_mp4), "validation": rep.to_dict()}, indent=2, ensure_ascii=False))
        return 0 if rep.passed else 1
    return 2


if __name__ == "__main__":
    raise SystemExit(_cli_main())

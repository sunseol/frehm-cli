"""Phase 5 regression & unit tests for AI-agent selective query, delta/concise edit responses,
compact JSON emission, local deterministic tokenizer, and identical-result workflow equivalence.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

from frehm.agent_api import compute_edit_delta, count_local_tokens, query_project_state
from frehm.commands import apply_commands, load_project, save_project
from frehm.engine import FrehmEngine, RenderOptions
from frehm.media_io import FFmpegMediaIO
from frehm.model import create_empty_project


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "frehm.cli", *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _make_sample_video(path: Path, *, width: int = 320, height: int = 180, fps: int = 30, sec: int = 4) -> Path:
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=size={width}x{height}:rate={fps}:duration={sec}",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:sample_rate=48000:duration={sec}",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(path),
        ],
        check=True,
    )
    return path


def _build_rich_project(proj_path: Path, video_path: Path, n_subs: int = 20) -> Path:
    proj = create_empty_project("p5-test", width=320, height=180, fps_num=30, fps_den=1)
    cmds: list[dict] = [
        {"op": "add_asset", "id": "v1", "kind": "video", "path": str(video_path)},
        {"op": "add_track", "id": "tv", "kind": "video", "z_index": 0},
        {"op": "add_track", "id": "ts", "kind": "subtitle", "z_index": 10},
        {
            "op": "add_clip",
            "track_id": "tv",
            "clip": {"id": "c_vid", "asset_id": "v1", "timeline_start": 0, "duration": 120, "source_in": 0, "source_out": 120},
        },
    ]
    for i in range(n_subs):
        cmds.append(
            {
                "op": "add_clip",
                "track_id": "ts",
                "clip": {
                    "id": f"sub_{i:02d}",
                    "text": f"테스트 자막 번호 {i:02d} — 한글과 English 혼합",
                    "timeline_start": i * 6,
                    "duration": 6,
                    "font_size": 20,
                    "x": 160,
                    "y": 150,
                    "align": "center",
                    "color": [255, 255, 255],
                },
            }
        )
    apply_commands(proj, cmds)
    save_project(proj, proj_path)
    return proj_path


def test_local_tokenizer_deterministic_and_monotonic() -> None:
    t_empty = count_local_tokens("")
    assert t_empty["tokenizer"] == "local_bpe_approx_v1"
    assert t_empty["is_official_model_tokenizer"] is False
    assert t_empty["tokens"] == 0
    assert t_empty["chars"] == 0
    assert t_empty["utf8_bytes"] == 0

    s1 = '{"ok":true,"rev":2}'
    s2 = json.dumps({"ok": True, "rev": 2, "text": "한글 자막 편집 테스트 12345"}, ensure_ascii=False, indent=2)
    r1 = count_local_tokens(s1)
    r1_again = count_local_tokens(s1)
    r2 = count_local_tokens(s2)
    assert r1 == r1_again
    assert r2["tokens"] > r1["tokens"]
    assert r2["utf8_bytes"] > r2["chars"]


def test_selective_query_reduces_payload_and_projects_exact_fields(tmp_path: Path) -> None:
    vid = _make_sample_video(tmp_path / "src.mp4", sec=4)
    p = _build_rich_project(tmp_path / "proj.json", vid, n_subs=20)

    full_text = p.read_text(encoding="utf-8")
    full_tok = count_local_tokens(full_text)["tokens"]

    # Summary-only via CLI with compact JSON
    res_sum = _run_cli("query", str(p), "--summary-only", "--compact-json")
    assert res_sum.returncode == 0, res_sum.stderr
    assert "\n" not in res_sum.stdout.strip()
    data_sum = json.loads(res_sum.stdout)
    assert data_sum["ok"] is True
    assert data_sum["counts"]["clips"] == 21
    assert count_local_tokens(res_sum.stdout)["tokens"] < full_tok * 0.1

    # Targeted clip_id + fields query
    res_q = _run_cli(
        "query",
        str(p),
        "--track-kind",
        "subtitle",
        "--clip-ids",
        "sub_05",
        "--fields",
        "id,text,timeline_start,duration",
        "--compact-json",
    )
    assert res_q.returncode == 0, res_q.stderr
    dq = json.loads(res_q.stdout)
    assert len(dq["clips"]) == 1
    assert dq["clips"][0]["id"] == "sub_05"
    assert "font_size" not in dq["clips"][0]
    assert "text" in dq["clips"][0]

    # Frame-range query [18, 30) -> sub_03 (18..24), sub_04 (24..30)
    res_fr = _run_cli("query", str(p), "--track-kind", "subtitle", "--frame-range", "18:30", "--fields", "id")
    assert res_fr.returncode == 0
    dfr = json.loads(res_fr.stdout)
    assert [c["id"] for c in dfr["clips"]] == ["sub_03", "sub_04"]

    # Invalid frame range returns structured FREHM_E_SCHEMA_INVALID
    res_bad = _run_cli("query", str(p), "--frame-range", "bad")
    assert res_bad.returncode == 1
    dbad = json.loads(res_bad.stdout)
    assert dbad["ok"] is False
    assert dbad["error"]["code"] == "FREHM_E_SCHEMA_INVALID"


def test_edit_delta_and_concise_modes_and_dirty_ranges(tmp_path: Path) -> None:
    vid = _make_sample_video(tmp_path / "src.mp4", sec=4)
    p = _build_rich_project(tmp_path / "proj.json", vid, n_subs=10)

    # Default full mode preserved
    r_full = _run_cli(
        "edit",
        str(p),
        "--commands",
        json.dumps([{"op": "update_clip", "clip_id": "sub_01", "patch": {"text": "수정1"}}]),
    )
    assert r_full.returncode == 0
    dfull = json.loads(r_full.stdout)
    assert "summary" in dfull and "project_path" in dfull

    # Delta mode with compact JSON
    r_delta = _run_cli(
        "edit",
        str(p),
        "--commands",
        json.dumps([{"op": "update_clip", "clip_id": "sub_02", "patch": {"text": "수정2", "y": 140}}]),
        "--response-mode",
        "delta",
        "--compact-json",
    )
    assert r_delta.returncode == 0
    ddelta = json.loads(r_delta.stdout)
    assert ddelta["ok"] is True
    assert ddelta["commands_applied"] == 1
    assert ddelta["dirty_frame_ranges"] == [[12, 18]]
    assert ddelta["changed_clips"] == [{"id": "sub_02", "change": "modified", "fields": ["text", "y"]}]
    assert count_local_tokens(r_delta.stdout)["tokens"] < count_local_tokens(r_full.stdout)["tokens"]

    # Concise mode
    r_con = _run_cli(
        "edit",
        str(p),
        "--commands",
        json.dumps([{"op": "update_clip", "clip_id": "sub_03", "patch": {"text": "수정3"}}]),
        "--response-mode",
        "concise",
        "--compact-json",
    )
    assert r_con.returncode == 0
    dcon = json.loads(r_con.stdout)
    assert dcon["ok"] is True
    assert dcon["dirty"] == [[18, 24]]
    assert count_local_tokens(r_con.stdout)["tokens"] < count_local_tokens(r_delta.stdout)["tokens"]


def test_optimized_agent_workflow_produces_identical_video_and_state(tmp_path: Path) -> None:
    vid = _make_sample_video(tmp_path / "src.mp4", sec=4)
    p_base = _build_rich_project(tmp_path / "base.json", vid, n_subs=10)
    p_opt = tmp_path / "opt.json"
    p_opt.write_text(p_base.read_text(encoding="utf-8"), encoding="utf-8")

    # Apply same 6 subtitle edits: baseline one-by-one full mode vs optimized batched + delta
    edits = [
        {"op": "update_clip", "clip_id": f"sub_{i:02d}", "patch": {"text": f"최종 자막 {i:02d}"}}
        for i in range(6)
    ]
    for e in edits:
        rc = _run_cli("edit", str(p_base), "--commands", json.dumps([e]))
        assert rc.returncode == 0

    rc_opt = _run_cli(
        "edit",
        str(p_opt),
        "--commands",
        json.dumps(edits),
        "--response-mode",
        "delta",
        "--compact-json",
    )
    assert rc_opt.returncode == 0
    dopt = json.loads(rc_opt.stdout)
    assert dopt["dirty_frame_ranges"] == [[0, 36]]

    # Final semantic project state (canvas/assets/tracks) must be 100% identical
    jb = load_project(p_base)
    jo = load_project(p_opt)
    assert jb.canvas == jo.canvas
    assert jb.assets == jo.assets
    assert jb.tracks == jo.tracks

    # Render both lossless (baseline no-cache vs optimized concise + cache) and check exact 0-LSB frame equality
    out_base = tmp_path / "out_base.mp4"
    out_opt = tmp_path / "out_opt.mp4"
    cache_dir = tmp_path / "cache"
    rb = _run_cli("render", str(p_base), "--output", str(out_base), "--no-cache", "--lossless", "--preset", "ultrafast", "--chunk-frames", "30")
    ro = _run_cli("render", str(p_opt), "--output", str(out_opt), "--cache-dir", str(cache_dir), "--lossless", "--preset", "ultrafast", "--chunk-frames", "30", "--concise", "--compact-json")
    assert rb.returncode == 0, rb.stderr
    assert ro.returncode == 0, ro.stderr
    do = json.loads(ro.stdout)
    assert do["ok"] is True
    assert "reused" in do and "rendered" in do

    # Compare decoded RGB frames at 0, 15, 30, 50
    mio = FFmpegMediaIO()
    rb_rdr = mio.open_video_reader(out_base)
    ro_rdr = mio.open_video_reader(out_opt)
    try:
        for idx in (0, 15, 30, 50):
            fb = rb_rdr.get_frame(idx)
            fo = ro_rdr.get_frame(idx)
            assert fb is not None and fo is not None
            assert np.array_equal(fb, fo), f"Frame {idx} differed between baseline and optimized!"
    finally:
        rb_rdr.close()
        ro_rdr.close()

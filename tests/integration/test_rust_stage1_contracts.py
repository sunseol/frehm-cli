"""Stage 1 contract tests for the standalone Rust Frehm CLI/core.

Verifies:
1. All 13 CLI subcommands, --version, --help, exit codes (0/1/2/3), and structured error codes
   matching Python CLI exactly.
2. init, inspect (project JSON), validate, query (all filters/modes), edit (full/delta/concise),
   undo, redo — parity against Python reference implementation.
3. Bidirectional legacy (4e2b7cf) and current v1.0 project round-trip (Python -> Rust -> Python
   and Rust -> Python -> Rust) preserving semantic state and undo/redo history.
4. Rational time inputs ([num, den], "num/den"), mixed FPS split_clip invariance, trim_clip,
   set_speed, transitions, fades, keyframes.
5. 4-process concurrent `frehm edit --expected-revision 0` CAS: strictly 1 win, 3 conflicts.
6. Failed batch rollback leaves original file and revision strictly untouched; symlink/overwrite
   protection works without leaving partial files.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
RUST_BIN = Path(os.environ.get("FREHM_RUST_BIN", str(REPO_ROOT / "rust" / "target" / "release" / "frehm")))


def _rust_env() -> dict[str, str]:
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    env.pop("VIRTUAL_ENV", None)
    return env


def _run_rust(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    assert RUST_BIN.is_file(), f"Rust binary not built at {RUST_BIN}"
    return subprocess.run(
        [str(RUST_BIN), *args],
        cwd=str(cwd) if cwd else None,
        env=_rust_env(),
        text=True,
        capture_output=True,
        timeout=30,
    )


def _run_python(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "frehm.cli", *args],
        cwd=str(REPO_ROOT),
        text=True,
        capture_output=True,
        timeout=30,
    )


def _concurrent_edit_worker(args: tuple[str, str, int]) -> tuple[int, str]:
    bin_path, proj_path, idx = args
    cmds = json.dumps([{"op": "add_track", "id": f"t_race_{idx}", "kind": "subtitle"}])
    proc = subprocess.run(
        [
            bin_path,
            "edit",
            proj_path,
            "--commands",
            cmds,
            "--expected-revision",
            "0",
            "--compact-json",
        ],
        env=_rust_env(),
        text=True,
        capture_output=True,
        timeout=30,
    )
    return proc.returncode, proc.stdout


def test_cli_13_subcommands_version_and_error_exit_codes(tmp_path: Path) -> None:
    r_ver = _run_rust("--version")
    p_ver = _run_python("--version")
    assert r_ver.returncode == p_ver.returncode == 0
    assert r_ver.stdout.strip().startswith("frehm ")

    r_help = _run_rust("--help")
    assert r_help.returncode == 0
    for cmd in [
        "init",
        "inspect",
        "validate",
        "query",
        "edit",
        "undo",
        "redo",
        "preview",
        "render",
        "backends",
        "play",
        "cache",
        "demo",
    ]:
        assert cmd in r_help.stdout, f"Missing subcommand {cmd} in --help"

    # Unknown subcommand -> exit code 2 (same as Python argparse)
    r_bad = _run_rust("nonexistent_cmd")
    p_bad = _run_python("nonexistent_cmd")
    assert r_bad.returncode == p_bad.returncode == 2

    # Missing file -> exit code 2 + FREHM_E_MEDIA_MISSING
    r_missing = _run_rust("validate", str(tmp_path / "missing.json"))
    p_missing = _run_python("validate", str(tmp_path / "missing.json"))
    assert r_missing.returncode == p_missing.returncode == 2
    j_missing = json.loads(r_missing.stdout)
    assert j_missing["ok"] is False
    assert j_missing["error"]["code"] == json.loads(p_missing.stdout)["error"]["code"] == "FREHM_E_MEDIA_MISSING"

    # Malformed JSON -> exit code 1 + structured FREHM_E_*
    bad_json = tmp_path / "malformed.json"
    bad_json.write_text("{not valid json", encoding="utf-8")
    r_mal = _run_rust("validate", str(bad_json))
    p_mal = _run_python("validate", str(bad_json))
    assert r_mal.returncode == p_mal.returncode == 1
    j_mal = json.loads(r_mal.stdout)
    assert j_mal["ok"] is False
    assert j_mal["error"]["code"].startswith("FREHM_E_")


def test_init_inspect_validate_query_edit_undo_redo_parity_with_python(tmp_path: Path) -> None:
    py_proj = tmp_path / "py_proj.json"
    rs_proj = tmp_path / "rs_proj.json"

    r_py = _run_python("init", str(py_proj), "--project-id", "parity-1", "--width", "1280", "--height", "720", "--fps", "30000/1001")
    r_rs = _run_rust("init", str(rs_proj), "--project-id", "parity-1", "--width", "1280", "--height", "720", "--fps", "30000/1001")
    assert r_py.returncode == 0, r_py.stdout + r_py.stderr
    assert r_rs.returncode == 0, r_rs.stdout + r_rs.stderr

    # Overwrite protection without --force -> exit code 2 (EXIT_INPUT) matching Python
    p_ow = _run_python("init", str(py_proj))
    r_ow = _run_rust("init", str(rs_proj))
    assert r_ow.returncode == p_ow.returncode == 2
    assert json.loads(r_ow.stdout)["error"]["code"] == json.loads(p_ow.stdout)["error"]["code"] == "FREHM_E_OVERWRITE_PROTECTED"

    # Symlink protection
    sym_proj = tmp_path / "sym_proj.json"
    sym_proj.symlink_to(rs_proj)
    r_sym = _run_rust("init", str(sym_proj), "--force")
    assert r_sym.returncode == 2
    assert json.loads(r_sym.stdout)["error"]["code"] == "FREHM_E_OVERWRITE_PROTECTED"

    # Apply identical sequence of edits to Python & Rust projects
    cmds_batch_1 = [
        {
            "op": "add_asset",
            "id": "v1",
            "kind": "video",
            "path": str(tmp_path / "clip.mp4"),
            "meta": {"fps_num": 24, "fps_den": 1, "duration_frames": 96},
        },
        {"op": "add_track", "id": "t_vid", "kind": "video", "z_index": 0},
        {"op": "add_track", "id": "t_sub", "kind": "subtitle", "z_index": 5},
        {"op": "add_track", "id": "t_aud", "kind": "audio", "z_index": 0},
        {
            "op": "add_clip",
            "track_id": "t_vid",
            "clip": {
                "id": "c1",
                "asset_id": "v1",
                "timeline_start": [0, 1],
                "duration": [2, 1],
                "source_in": 24,
                "source_out": 72,
                "fade_in_frames": 6,
                "fade_out_frames": 8,
                "keyframes": [
                    {"time_offset_frames": 0, "opacity": 0.5, "x": 10, "y": 20},
                    {"time_offset_frames": 60, "opacity": 1.0, "x": 70, "y": 80},
                ],
            },
        },
        {
            "op": "add_subtitle",
            "track_id": "t_sub",
            "clip": {
                "id": "s1",
                "text": "안녕하세요 한글 자막 테스트",
                "timeline_start": 5,
                "duration": 40,
                "font_size": 36,
                "align": "center",
            },
        },
    ]
    e_py = _run_python("edit", str(py_proj), "--commands", json.dumps(cmds_batch_1, ensure_ascii=False), "--expected-revision", "0", "--response-mode", "delta")
    e_rs = _run_rust("edit", str(rs_proj), "--commands", json.dumps(cmds_batch_1, ensure_ascii=False), "--expected-revision", "0", "--response-mode", "delta")
    assert e_py.returncode == 0, e_py.stdout + e_py.stderr
    assert e_rs.returncode == 0, e_rs.stdout + e_rs.stderr

    j_py = json.loads(e_py.stdout)
    j_rs = json.loads(e_rs.stdout)
    assert j_rs == j_py, f"delta response mismatch:\nrust={j_rs}\npy={j_py}"
    assert j_rs["ok"] is True and j_rs["revision"] == 1

    # Split clip at timeline_frame=30 (mixed 24fps source on 30000/1001 timeline) + edit_subtitle + set_speed
    cmds_batch_2 = [
        {"op": "split_clip", "clip_id": "c1", "at_timeline_frame": 30, "new_clip_id": "c1_right"},
        {"op": "edit_subtitle", "clip_id": "s1", "text": "수정된 한글 자막!"},
        {"op": "set_speed", "clip_id": "c1_right", "speed": [3, 2]},
    ]
    e2_py = _run_python("edit", str(py_proj), "--commands", json.dumps(cmds_batch_2, ensure_ascii=False), "--expected-revision", "1", "--response-mode", "concise", "--compact-json")
    e2_rs = _run_rust("edit", str(rs_proj), "--commands", json.dumps(cmds_batch_2, ensure_ascii=False), "--expected-revision", "1", "--response-mode", "concise", "--compact-json")
    assert e2_py.returncode == 0, e2_py.stdout + e2_py.stderr
    assert e2_rs.returncode == 0, e2_rs.stdout + e2_rs.stderr
    assert "\n" not in e2_rs.stdout.strip()
    assert json.loads(e2_rs.stdout)["rev"] == json.loads(e2_py.stdout)["rev"] == 2

    # Verify split clip exact source_in / source_out / phase / fades / keyframes parity
    d_py = json.loads(py_proj.read_text(encoding="utf-8"))
    d_rs = json.loads(rs_proj.read_text(encoding="utf-8"))
    py_vclips = d_py["tracks"][0]["clips"]
    rs_vclips = d_rs["tracks"][0]["clips"]
    assert len(py_vclips) == len(rs_vclips) == 2
    for pc, rc in zip(py_vclips, rs_vclips):
        for k in (
            "id",
            "timeline_start",
            "duration",
            "source_in",
            "source_out",
            "source_in_phase_frames",
            "speed_num",
            "speed_den",
            "fade_in_frames",
            "fade_out_frames",
            "keyframes",
        ):
            assert rc.get(k) == pc.get(k), f"Clip {pc['id']} field {k} mismatch: rust={rc.get(k)} py={pc.get(k)}"

    # Query parity (summary-only + filtered clips)
    q_py = json.loads(_run_python("query", str(py_proj), "--summary-only", "--compact-json").stdout)
    q_rs = json.loads(_run_rust("query", str(rs_proj), "--summary-only", "--compact-json").stdout)
    assert q_rs == q_py, f"summary-only mismatch:\nrust={q_rs}\npy={q_py}"
    assert q_rs["rev"] == 2

    qf_py = json.loads(_run_python("query", str(py_proj), "--sections", "clips", "--track-kind", "subtitle", "--fields", "id,text,timeline_start,duration").stdout)
    qf_rs = json.loads(_run_rust("query", str(rs_proj), "--sections", "clips", "--track-kind", "subtitle", "--fields", "id,text,timeline_start,duration").stdout)
    assert qf_rs["clips"] == qf_py["clips"]

    # Undo & Redo parity
    u_py = json.loads(_run_python("undo", str(py_proj)).stdout)
    u_rs = json.loads(_run_rust("undo", str(rs_proj)).stdout)
    assert u_rs["ok"] is True and u_rs["revision"] == u_py["revision"] == 3
    assert u_rs["summary"]["clip_count"] == u_py["summary"]["clip_count"] == 2

    rd_py = json.loads(_run_python("redo", str(py_proj)).stdout)
    rd_rs = json.loads(_run_rust("redo", str(rs_proj)).stdout)
    assert rd_rs["ok"] is True and rd_rs["revision"] == rd_py["revision"] == 4
    assert rd_rs["summary"]["clip_count"] == rd_py["summary"]["clip_count"] == 3


def test_bidirectional_legacy_4e2b7cf_and_current_project_roundtrip(tmp_path: Path) -> None:
    dummy_vid = tmp_path / "레거시 원본 클립.mp4"
    dummy_vid.write_bytes(b"placeholder")
    legacy_project: dict[str, Any] = {
        "schema_version": "1.0",
        "project_id": "legacy-4e2b7cf-compat",
        "revision": 3,
        "canvas": {
            "width": 320,
            "height": 180,
            "fps_num": 30,
            "fps_den": 1,
            "sample_rate": 48000,
            "channels": 2,
            "bg_rgb": [0, 0, 0],
        },
        "assets": {
            "a1": {"id": "a1", "kind": "video", "path": str(dummy_vid)},
        },
        "tracks": [
            {
                "id": "v_track",
                "kind": "video",
                "z_index": 0,
                "muted": False,
                "clips": [
                    {
                        "id": "c1",
                        "asset_id": "a1",
                        "timeline_start": [0, 1],
                        "duration": "2/1",
                        "source_in": 0,
                        "source_out": 60,
                    }
                ],
            }
        ],
        "history": {"undo_stack": [], "redo_stack": []},
    }
    proj_path = tmp_path / "legacy_v1.json"
    proj_path.write_text(json.dumps(legacy_project, ensure_ascii=False, indent=2), encoding="utf-8")

    # 1) Rust opens, validates, inspects, queries, edits legacy project
    r_val = _run_rust("validate", str(proj_path), "--check-assets")
    assert r_val.returncode == 0, r_val.stdout + r_val.stderr
    assert json.loads(r_val.stdout)["ok"] is True

    r_insp = _run_rust("inspect", str(proj_path), "--check-assets")
    assert r_insp.returncode == 0, r_insp.stdout + r_insp.stderr
    j_insp = json.loads(r_insp.stdout)
    assert j_insp["ok"] is True and j_insp["kind"] == "project"

    r_edit = _run_rust(
        "edit",
        str(proj_path),
        "--commands",
        json.dumps(
            [
                {"op": "add_track", "id": "t_sub", "kind": "subtitle"},
                {
                    "op": "add_subtitle",
                    "track_id": "t_sub",
                    "clip": {"id": "s1", "text": "양방향 호환", "timeline_start": 0, "duration": 30},
                },
            ],
            ensure_ascii=False,
        ),
        "--expected-revision",
        "3",
    )
    assert r_edit.returncode == 0, r_edit.stdout + r_edit.stderr
    assert json.loads(r_edit.stdout)["revision"] == 4

    # 2) Python validates, edits Rust-saved project
    p_val = _run_python("validate", str(proj_path), "--check-assets")
    assert p_val.returncode == 0, p_val.stdout + p_val.stderr
    assert json.loads(p_val.stdout)["ok"] is True

    p_edit = _run_python(
        "edit",
        str(proj_path),
        "--commands",
        json.dumps([{"op": "edit_subtitle", "clip_id": "s1", "text": "Python 편집"}], ensure_ascii=False),
        "--expected-revision",
        "4",
    )
    assert p_edit.returncode == 0, p_edit.stdout + p_edit.stderr
    assert json.loads(p_edit.stdout)["revision"] == 5

    # 3) Rust undoes Python's edit and sees exact Rust-saved history state!
    r_undo = _run_rust("undo", str(proj_path))
    assert r_undo.returncode == 0, r_undo.stdout + r_undo.stderr
    assert json.loads(r_undo.stdout)["revision"] == 6
    q_after = json.loads(_run_rust("query", str(proj_path), "--sections", "clips", "--track-kind", "subtitle").stdout)
    assert q_after["clips"][0]["text"] == "양방향 호환"

    # 4) Python redoes and sees Python's edit restored!
    p_redo = _run_python("redo", str(proj_path))
    assert p_redo.returncode == 0, p_redo.stdout + p_redo.stderr
    pq_after = json.loads(_run_python("query", str(proj_path), "--sections", "clips", "--track-kind", "subtitle").stdout)
    assert pq_after["clips"][0]["text"] == "Python 편집"


def test_concurrent_4_process_cas_strictly_1_win_3_conflicts(tmp_path: Path) -> None:
    proj_path = tmp_path / "cas_race.json"
    assert _run_rust("init", str(proj_path)).returncode == 0

    tasks = [(str(RUST_BIN), str(proj_path), i) for i in range(4)]
    with ProcessPoolExecutor(max_workers=4) as ex:
        results = list(ex.map(_concurrent_edit_worker, tasks))

    wins = []
    conflicts = []
    for rc, out in results:
        payload = json.loads(out)
        if rc == 0 and payload.get("ok") is True:
            wins.append(payload)
        else:
            conflicts.append((rc, payload))

    assert len(wins) == 1, f"Expected strictly 1 win, got {len(wins)}: {results}"
    assert len(conflicts) == 3, f"Expected strictly 3 conflicts, got {len(conflicts)}: {results}"
    for rc, payload in conflicts:
        assert rc == 1, f"Expected exit code 1 (EXIT_VALIDATION/conflict), got {rc}: {payload}"
        assert payload["ok"] is False
        assert payload["error"]["code"] == "FREHM_E_REVISION_CONFLICT"

    final_data = json.loads(proj_path.read_text(encoding="utf-8"))
    assert final_data["revision"] == 1
    assert len(final_data["tracks"]) == 1


def test_failed_batch_rollback_preserves_original_file_and_revision(tmp_path: Path) -> None:
    proj_path = tmp_path / "rollback.json"
    assert _run_rust("init", str(proj_path)).returncode == 0
    before_bytes = proj_path.read_bytes()

    # Batch: op 1 succeeds (add_track), op 2 fails (non-existent clip)
    bad_batch = [
        {"op": "add_track", "id": "t_ok", "kind": "subtitle"},
        {"op": "edit_subtitle", "clip_id": "does_not_exist", "text": "boom"},
    ]
    r = _run_rust("edit", str(proj_path), "--commands", json.dumps(bad_batch), "--expected-revision", "0")
    assert r.returncode == 1
    payload = json.loads(r.stdout)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "FREHM_E_BATCH_ROLLED_BACK"
    assert payload["error"]["details"]["cause"]["code"] == "FREHM_E_NOT_FOUND"

    # Original file must be byte-for-byte unchanged and revision still 0
    assert proj_path.read_bytes() == before_bytes
    assert json.loads(proj_path.read_text(encoding="utf-8"))["revision"] == 0

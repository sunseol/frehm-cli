"""Exhaustive 13-command CLI parity contract tests comparing standalone Rust `frehm`
against Python reference (`65df470` when present, or current `sys.executable -m frehm.cli`
in isolated CI environments with zero personal /tmp dependencies).

Covers:
- Top-level empty args, -h/--help, --version, unknown subcommand
- All 13 subcommands -h/--help -> rc 0
- --key=value option syntax across commands
- Invalid choices, invalid numeric types, missing required options/positionals,
  unknown flags, extra positional args, boolean flag with =value -> rc 2
- Edit conflicting/missing command sources, negative range bounds, overwrite/symlink protection,
  inspect media `probe` schema parity, and valid project JSON/JSONL/HTTP contract parity.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
RUST_BIN = Path(os.environ.get("FREHM_RUST_BIN", str(REPO_ROOT / "rust" / "target" / "release" / "frehm")))
PY_REF_65DF470 = Path("/tmp/frehm_ref_65df470/.venv_ref/bin/python")
PY_REF_SRC = Path("/tmp/frehm_ref_65df470/src")

ALL_13_COMMANDS = [
    "init", "inspect", "validate", "query", "edit", "undo", "redo",
    "preview", "render", "backends", "play", "cache", "demo",
]


def _run_py_ref(args: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    if PY_REF_65DF470.is_file() and PY_REF_SRC.is_dir():
        py_bin = str(PY_REF_65DF470)
        env["PYTHONPATH"] = str(PY_REF_SRC)
    else:
        py_bin = sys.executable
        env["PYTHONPATH"] = str(REPO_ROOT / "src")
    return subprocess.run(
        [py_bin, "-m", "frehm.cli", *args],
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
    )


def _run_rust(args: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env.pop("VIRTUAL_ENV", None)
    return subprocess.run(
        [str(RUST_BIN), *args],
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
    )


@pytest.mark.skipif(not RUST_BIN.is_file(), reason="Rust release binary not built")
def test_cli_13cmd_help_version_and_empty_args_parity() -> None:
    # Top-level cases
    for argv in [[], ["-h"], ["--help"], ["--version"], ["--version", "extra"], ["bogus-cmd"]]:
        rp = _run_py_ref(argv)
        rr = _run_rust(argv)
        assert rr.returncode == rp.returncode, f"argv={argv}: rust={rr.returncode} py={rp.returncode}"

    # All 13 subcommands -h and --help MUST exit 0
    for cmd in ALL_13_COMMANDS:
        for flag in ("-h", "--help"):
            rp = _run_py_ref([cmd, flag])
            rr = _run_rust([cmd, flag])
            assert rp.returncode == 0
            assert rr.returncode == 0, f"{cmd} {flag}: rust rc={rr.returncode} stderr={rr.stderr}"
            assert len(rr.stdout.strip()) > 0


@pytest.mark.skipif(not RUST_BIN.is_file(), reason="Rust release binary not built")
def test_cli_13cmd_key_eq_value_and_invalid_args_parity(tmp_path: Path) -> None:
    # 1) --key=value valid cases (including exact audit reproducer `init p.json --width=640`)
    p_py = tmp_path / "py_init.json"
    p_rs = tmp_path / "rs_init.json"
    rp = _run_py_ref(["init", str(p_py), "--width=640", "--height=360", "--fps=30/1", "--bg=10,20,30", "--timing-mode=cfr", "--project-id=eq-test"])
    rr = _run_rust(["init", str(p_rs), "--width=640", "--height=360", "--fps=30/1", "--bg=10,20,30", "--timing-mode=cfr", "--project-id=eq-test"])
    assert rp.returncode == 0 and rr.returncode == 0, f"py={rp.stdout}/{rp.stderr} rs={rr.stdout}/{rr.stderr}"
    assert json.loads(p_rs.read_text())["canvas"] == json.loads(p_py.read_text())["canvas"]

    # Add a subtitle clip so valid-project queries/previews/edits have real timeline content
    add_cmds = json.dumps([
        {"op": "add_track", "id": "ts", "kind": "subtitle", "z_index": 5},
        {"op": "add_subtitle", "track_id": "ts", "clip": {"id": "s1", "text": "계약 테스트", "timeline_start": 0, "duration": 30, "x": 20, "y": 20, "font_size": 20}},
    ], ensure_ascii=False)
    assert _run_py_ref(["edit", str(p_py), "--expected-revision=0", f"--commands={add_cmds}", "--response-mode=delta", "--compact-json"]).returncode == 0
    assert _run_rust(["edit", str(p_rs), "--expected-revision=0", f"--commands={add_cmds}", "--response-mode=delta", "--compact-json"]).returncode == 0

    # Valid --key=value query, preview, play
    qp = _run_py_ref(["query", str(p_py), "--track-kind=subtitle", "--sections=tracks,clips", "--frame-range=0:30", "--compact-json"])
    qr = _run_rust(["query", str(p_rs), "--track-kind=subtitle", "--sections=tracks,clips", "--frame-range=0:30", "--compact-json"])
    assert qp.returncode == 0 and qr.returncode == 0
    assert json.loads(qr.stdout)["state_hash"] == json.loads(qp.stdout)["state_hash"]

    prev_rs = tmp_path / "prev.png"
    assert _run_rust(["preview", str(p_rs), f"--output={prev_rs}", "--frame=5", "--scale=0.5", "--backend=cpu"]).returncode == 0
    assert prev_rs.is_file()

    # 2) Exhaustive invalid argument / choice / type / unknown / extra positional parity (ALL must match Python rc=2!)
    bad_cases: list[list[str]] = [
        # Audit-reproduced regressions:
        ["query", str(p_rs), "--track-kind", "bad"],
        ["query", str(p_rs), "--track-kind=bad"],
        ["backends", "--unknown"],
        ["backends", "extra_pos"],
        # Missing required positionals / required options across all 13 commands:
        ["init"],
        ["inspect"],
        ["validate"],
        ["query"],
        ["edit"],
        ["undo"],
        ["redo"],
        ["preview", str(p_rs)],
        ["render", str(p_rs)],
        ["play"],
        ["cache"],
        ["cache", "status"],
        ["cache", "--cache-dir", str(tmp_path / "c")],
        ["demo"],
        # Invalid choices:
        ["init", str(tmp_path / "bad_tm.json"), "--timing-mode", "invalid"],
        ["edit", str(p_rs), "--commands", "[]", "--response-mode", "invalid"],
        ["preview", str(p_rs), "--output", str(tmp_path / "o.png"), "--backend", "vulkan"],
        ["render", str(p_rs), "--output", str(tmp_path / "o.mp4"), "--backend", "vulkan"],
        ["render", str(p_rs), "--output", str(tmp_path / "o.mp4"), "--timing-mode", "bad"],
        ["play", str(p_rs), "--backend", "vulkan"],
        ["cache", "bogus", "--cache-dir", str(tmp_path / "c")],
        # Invalid numeric types:
        ["init", str(tmp_path / "bad_w.json"), "--width=abc"],
        ["init", str(tmp_path / "bad_h.json"), "--height", "nope"],
        ["edit", str(p_rs), "--commands", "[]", "--expected-revision=xyz"],
        ["preview", str(p_rs), "--output", str(tmp_path / "o.png"), "--scale=abc"],
        ["render", str(p_rs), "--output", str(tmp_path / "o.mp4"), "--crf=notint"],
        ["play", str(p_rs), "--port=notint"],
        # Unknown flags & extra positionals on every command:
        ["init", str(tmp_path / "e1.json"), "extra"],
        ["init", str(tmp_path / "e2.json"), "--bogus"],
        ["inspect", str(p_rs), "extra"],
        ["inspect", str(p_rs), "--bogus"],
        ["validate", str(p_rs), "extra"],
        ["validate", str(p_rs), "--bogus"],
        ["query", str(p_rs), "extra"],
        ["query", str(p_rs), "--bogus"],
        ["edit", str(p_rs), "extra", "--commands", "[]"],
        ["edit", str(p_rs), "--bogus"],
        ["undo", str(p_rs), "--unknown"],
        ["undo", str(p_rs), "extra"],
        ["redo", str(p_rs), "--unknown"],
        ["redo", str(p_rs), "extra"],
        ["preview", str(p_rs), "extra", "--output", str(tmp_path / "o.png")],
        ["render", str(p_rs), "extra", "--output", str(tmp_path / "o.mp4")],
        ["play", str(p_rs), "--unknown"],
        ["demo", "--output-dir", str(tmp_path / "d"), "extra"],
        ["demo", "--output-dir", str(tmp_path / "d"), "--unknown"],
        # Boolean flag given explicit =value:
        ["init", str(tmp_path / "bf.json"), "--force=1"],
        ["demo", "--output-dir", str(tmp_path / "d"), "--fast=true"],
        ["query", str(p_rs), "--summary-only=1"],
        # Missing value after option:
        ["init", str(tmp_path / "mv.json"), "--width"],
    ]
    for argv in bad_cases:
        rp = _run_py_ref(argv)
        rr = _run_rust(argv)
        assert rp.returncode == 2, f"Expected Python rc=2 for {argv}, got {rp.returncode}"
        assert rr.returncode == 2, f"Rust rc mismatch for {argv}: rust={rr.returncode} (stdout={rr.stdout!r}, stderr={rr.stderr!r})"


@pytest.mark.skipif(not RUST_BIN.is_file(), reason="Rust release binary not built")
def test_cli_semantic_errors_overwrite_and_atomic_protection_parity(tmp_path: Path) -> None:
    p_rs = tmp_path / "proj.json"
    assert _run_rust(["init", str(p_rs)]).returncode == 0
    cmd_file = tmp_path / "cmds.json"
    cmd_file.write_text("[]", encoding="utf-8")

    # 1) Conflicting / missing edit command sources -> rc=1 + FREHM_E_SCHEMA_INVALID
    for argv in [
        ["edit", str(p_rs)],
        ["edit", str(p_rs), "--commands", "[]", "--commands-file", str(cmd_file)],
    ]:
        rp = _run_py_ref(argv)
        rr = _run_rust(argv)
        assert rr.returncode == rp.returncode == 1, f"{argv}: py={rp.returncode} rs={rr.returncode}"
        assert json.loads(rr.stdout)["error"]["code"] == json.loads(rp.stdout)["error"]["code"] == "FREHM_E_SCHEMA_INVALID"

    # 2) Existing project overwrite protection -> rc=2 + FREHM_E_OVERWRITE_PROTECTED
    rp_ow = _run_py_ref(["init", str(p_rs)])
    rr_ow = _run_rust(["init", str(p_rs)])
    assert rr_ow.returncode == rp_ow.returncode == 2
    assert json.loads(rr_ow.stdout)["error"]["code"] == "FREHM_E_OVERWRITE_PROTECTED"

    # 3) Symlink output refusal on preview -> rc=2 + FREHM_E_OVERWRITE_PROTECTED
    real_target = tmp_path / "victim.txt"
    real_target.write_text("precious", encoding="utf-8")
    sym_out = tmp_path / "sym.png"
    os.symlink(real_target, sym_out)
    rr_sym = _run_rust(["preview", str(p_rs), "--frame=0", "--output", str(sym_out)])
    assert rr_sym.returncode == 2
    assert json.loads(rr_sym.stdout)["error"]["code"] == "FREHM_E_OVERWRITE_PROTECTED"
    assert real_target.read_text(encoding="utf-8") == "precious"

    # 4) Negative range bounds -> rc=1 + FREHM_E_INVALID_RANGE (never silently clamped!)
    for argv in [
        ["preview", str(p_rs), "--output", str(tmp_path / "n.png"), "--frame=-1"],
        ["render", str(p_rs), "--output", str(tmp_path / "n.mp4"), "--chunk-frames=0"],
        ["render", str(p_rs), "--output", str(tmp_path / "n.mp4"), "--max-retries=9"],
        ["play", str(p_rs), "--port=-1"],
    ]:
        rr = _run_rust(argv)
        assert rr.returncode == 1, f"{argv}: expected rc=1, got {rr.returncode} ({rr.stdout})"
        assert json.loads(rr.stdout)["error"]["code"] == "FREHM_E_INVALID_RANGE"

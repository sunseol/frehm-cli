#!/usr/bin/env python3
"""Stage 5D: Pre-cutover backup, atomic Rust default `frehm` cutover, update, rollback drill,
bidirectional project round-trip, and final re-cutover verification.
Preserves `.venv/bin/python -m frehm.cli`, `src/frehm`, VEB, wheels, and existing caches.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
VENV_FREHM = REPO_ROOT / ".venv" / "bin" / "frehm"
VENV_PY = REPO_ROOT / ".venv" / "bin" / "python"
RUST_BIN = REPO_ROOT / "rust" / "target" / "release" / "frehm"
STAGE5_DIR = REPO_ROOT / "runs" / "rust-migration" / "20261219-rust-migration" / "stage5_final"
BACKUP_DIR = STAGE5_DIR / "pre_cutover_backup"


def _sha256(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _atomic_install(src: Path, dst: Path) -> None:
    tmp = dst.parent / f".{dst.name}.tmp.{os.getpid()}"
    shutil.copy2(src, tmp)
    os.chmod(tmp, 0o755)
    os.replace(tmp, dst)


def run_isolated_drill(rust_bin: Path, report_path: Path) -> dict[str, Any]:
    """Run full install/update/uninstall/rollback drill in an isolated prefix without modifying .venv/bin/frehm."""
    assert VENV_FREHM.is_file(), f"Missing {VENV_FREHM}"
    assert rust_bin.is_file(), f"Missing {rust_bin}"
    venv_before_sha = _sha256(VENV_FREHM)
    rust_sha = _sha256(rust_bin)
    bak_src = BACKUP_DIR / "frehm.python.bak"
    py_wrapper_src = VENV_FREHM if VENV_FREHM.read_bytes().startswith(b"#!") else bak_src
    assert py_wrapper_src.is_file() and py_wrapper_src.read_bytes().startswith(b"#!"), "Python wrapper source missing"
    py_wrapper_sha = _sha256(py_wrapper_src)

    with tempfile.TemporaryDirectory(prefix="frehm_isolated_cutover_") as td:
        tdir = Path(td)
        iso_bin_dir = tdir / "prefix" / "bin"
        iso_bin_dir.mkdir(parents=True)
        iso_frehm = iso_bin_dir / "frehm"
        iso_bak = tdir / "backup" / "frehm.python.bak"
        iso_bak.parent.mkdir(parents=True)
        proj = tdir / "roundtrip.json"
        rust_cache = tdir / "rust_cache"

        # 1) Seed isolated prefix with original Python wrapper & save backup
        _atomic_install(py_wrapper_src, iso_frehm)
        shutil.copy2(iso_frehm, iso_bak)
        assert _sha256(iso_frehm) == py_wrapper_sha
        assert _sha256(iso_bak) == py_wrapper_sha

        # 2) Install standalone Rust binary atomically into isolated prefix
        _atomic_install(rust_bin, iso_frehm)
        assert _sha256(iso_frehm) == rust_sha
        bk_rust = json.loads(subprocess.run([str(iso_frehm), "backends"], capture_output=True, text=True, check=True).stdout)
        assert bk_rust["native_cpu"].get("engine") == "rust_cpu"

        # 3) Atomic in-place update drill
        _atomic_install(rust_bin, iso_frehm)
        assert _sha256(iso_frehm) == rust_sha

        # Create & edit project with Rust CLI + create cache marker
        subprocess.run([str(iso_frehm), "init", str(proj), "--width", "640", "--height", "360", "--fps", "30/1"], check=True, stdout=subprocess.DEVNULL)
        cmds_r1 = [
            {"op": "add_track", "id": "ts", "kind": "subtitle", "z_index": 5},
            {"op": "add_subtitle", "track_id": "ts", "clip": {"id": "s1", "text": "격리 Rust 전환 편집 1", "timeline_start": 0, "duration": 60, "x": 40, "y": 40, "font_size": 24}},
        ]
        subprocess.run([str(iso_frehm), "edit", str(proj), "--expected-revision", "0", "--commands", json.dumps(cmds_r1, ensure_ascii=False)], check=True, stdout=subprocess.DEVNULL)
        rust_cache.mkdir()
        (rust_cache / ".frehm_cache_marker.json").write_text(json.dumps({"owner": "frehm", "schema": "frehm-rust-chunk-cache-v1"}), encoding="utf-8")
        (rust_cache / "chunk_0000000000000000.mp4").write_bytes(b"rust-cache-sentinel")

        # 4) Uninstall + Rollback drill -> remove Rust binary & restore Python wrapper backup
        iso_frehm.unlink()
        assert not iso_frehm.exists()
        _atomic_install(iso_bak, iso_frehm)
        assert _sha256(iso_frehm) == py_wrapper_sha
        bk_rolled = json.loads(subprocess.run([str(iso_frehm), "backends"], capture_output=True, text=True, check=True).stdout)
        assert "path" in bk_rolled["native_cpu"]
        subprocess.run([str(iso_frehm), "validate", str(proj)], check=True, stdout=subprocess.DEVNULL)
        cmds_p2 = [{"op": "edit_subtitle", "clip_id": "s1", "text": "격리 롤백 Python 편집 2"}]
        subprocess.run([str(iso_frehm), "edit", str(proj), "--expected-revision", "1", "--commands", json.dumps(cmds_p2, ensure_ascii=False)], check=True, stdout=subprocess.DEVNULL)
        assert (rust_cache / "chunk_0000000000000000.mp4").read_bytes() == b"rust-cache-sentinel"

        # 5) Re-install Rust binary & verify round-trip + render
        _atomic_install(rust_bin, iso_frehm)
        assert _sha256(iso_frehm) == rust_sha
        subprocess.run([str(iso_frehm), "validate", str(proj)], check=True, stdout=subprocess.DEVNULL)
        cmds_r3 = [{"op": "edit_subtitle", "clip_id": "s1", "text": "격리 재설치 Rust 편집 3"}]
        subprocess.run([str(iso_frehm), "edit", str(proj), "--expected-revision", "2", "--commands", json.dumps(cmds_r3, ensure_ascii=False)], check=True, stdout=subprocess.DEVNULL)
        out_mp4 = tdir / "isolated_cutover_check.mp4"
        r_ren = json.loads(subprocess.run([str(iso_frehm), "render", str(proj), "--output", str(out_mp4), "--no-cache", "--preset", "ultrafast"], capture_output=True, text=True, check=True).stdout)
        assert r_ren["ok"] is True and out_mp4.is_file()
        final_proj = json.loads(proj.read_text(encoding="utf-8"))
        assert final_proj["revision"] == 3 and len(final_proj["history"]["undo_stack"]) == 3
        val_py = json.loads(subprocess.run([str(VENV_PY), "-m", "frehm.cli", "validate", str(proj)], capture_output=True, text=True, check=True).stdout)
        assert val_py["ok"] is True

    venv_after_sha = _sha256(VENV_FREHM)
    assert venv_after_sha == venv_before_sha, ".venv/bin/frehm was unexpectedly modified during isolated drill!"

    report: dict[str, Any] = {
        "ok": True,
        "mode": "isolated_prefix_drill_only",
        "venv_default_frehm_path": str(VENV_FREHM),
        "venv_default_frehm_untouched": True,
        "venv_default_frehm_sha256": venv_after_sha,
        "venv_default_frehm_engine": "python_original_restored_pending_supervisor_go" if VENV_FREHM.read_bytes().startswith(b"#!") else "rust_standalone_binary",
        "rust_release_bin_path": str(rust_bin.resolve()),
        "rust_release_bin_sha256": rust_sha,
        "python_backup_path": str(bak_src),
        "python_backup_sha256": py_wrapper_sha,
        "preserved_python_verifier_cmd": f"{VENV_PY} -m frehm.cli",
        "drills_passed": {
            "backup_saved": True,
            "install_rust_in_isolated_prefix": True,
            "update_atomic_replace": True,
            "uninstall_and_rollback_to_python_wrapper": True,
            "bidirectional_rust_python_rust_roundtrip": True,
            "rust_cache_preserved_during_rollback": True,
            "reinstall_rust_and_render_mp4": True,
            "python_module_verifier_preserved": True,
            "host_venv_frehm_untouched": True,
        },
        "cutover_command_after_supervisor_go": f"cp {rust_bin.resolve()} {VENV_FREHM} && chmod +x {VENV_FREHM}",
        "rollback_command": f"cp {bak_src} {VENV_FREHM} && chmod +x {VENV_FREHM}",
    }
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return report


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--isolated-prefix", action="store_true", help="Run full install/update/uninstall/rollback drill in an isolated prefix without touching .venv/bin/frehm")
    ap.add_argument("--rust-bin", default=str(RUST_BIN))
    ap.add_argument("--report-path", default=None)
    args = ap.parse_args()
    rust_bin = Path(args.rust_bin).resolve()
    if args.isolated_prefix:
        if not args.report_path:
            raise SystemExit("--isolated-prefix requires --report-path so preserved historical run reports are never overwritten")
        rp = Path(args.report_path).resolve()
        run_isolated_drill(rust_bin, rp)
        return 0

    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    assert VENV_FREHM.is_file(), f"Missing {VENV_FREHM}"
    assert RUST_BIN.is_file(), f"Missing {RUST_BIN}"

    # 1) Backup existing .venv/bin/frehm (only overwrite backup if it's still the Python wrapper!)
    bak_frehm = BACKUP_DIR / "frehm.python.bak"
    orig_bytes = VENV_FREHM.read_bytes()
    if orig_bytes.startswith(b"#!"):
        shutil.copy2(VENV_FREHM, bak_frehm)
    assert bak_frehm.is_file(), "Python wrapper backup missing"
    bak_sha = _sha256(bak_frehm)
    rust_sha = _sha256(RUST_BIN)

    # Also back up a sample project copy
    sample_src = REPO_ROOT / "runs" / "rust-migration" / "20261219-rust-migration" / "stage4_full" / "rust_korean_demo_hd" / "project.json"
    if sample_src.is_file():
        shutil.copy2(sample_src, BACKUP_DIR / "sample_project_before_cutover.json")

    with tempfile.TemporaryDirectory(prefix="frehm_cutover_drill_") as td:
        tdir = Path(td)
        proj = tdir / "roundtrip.json"
        rust_cache = tdir / "rust_cache"

        # 2) Cutover install: atomic replace .venv/bin/frehm with standalone Rust binary
        _atomic_install(RUST_BIN, VENV_FREHM)
        assert _sha256(VENV_FREHM) == rust_sha
        bk_rust = json.loads(subprocess.run([str(VENV_FREHM), "backends"], capture_output=True, text=True, check=True).stdout)
        assert bk_rust["native_cpu"].get("engine") == "rust_cpu"

        # Verify preserved Python verifier path STILL works untouched!
        bk_py_mod = json.loads(subprocess.run([str(VENV_PY), "-m", "frehm.cli", "backends"], capture_output=True, text=True, check=True).stdout)
        assert bk_py_mod["ok"] is True and "path" in bk_py_mod["native_cpu"]

        # 3) Update drill (atomic in-place binary replacement)
        _atomic_install(RUST_BIN, VENV_FREHM)
        assert _sha256(VENV_FREHM) == rust_sha

        # Create & edit project with Rust default `frehm`, plus create Rust cache marker
        assert subprocess.run([str(VENV_FREHM), "init", str(proj), "--width", "640", "--height", "360", "--fps", "30/1"], check=True, stdout=subprocess.DEVNULL).returncode == 0
        cmds_r1 = [
            {"op": "add_track", "id": "ts", "kind": "subtitle", "z_index": 5},
            {"op": "add_subtitle", "track_id": "ts", "clip": {"id": "s1", "text": "Rust 전환 후 편집 1", "timeline_start": 0, "duration": 60, "x": 40, "y": 40, "font_size": 24}},
        ]
        assert subprocess.run([str(VENV_FREHM), "edit", str(proj), "--expected-revision", "0", "--commands", json.dumps(cmds_r1, ensure_ascii=False)], check=True, stdout=subprocess.DEVNULL).returncode == 0
        rust_cache.mkdir()
        (rust_cache / ".frehm_cache_marker.json").write_text(json.dumps({"owner": "frehm", "schema": "frehm-rust-chunk-cache-v1"}), encoding="utf-8")
        (rust_cache / "chunk_0000000000000000.mp4").write_bytes(b"rust-cache-sentinel")

        # 4) Rollback / Uninstall drill -> restore Python wrapper backup!
        _atomic_install(bak_frehm, VENV_FREHM)
        assert _sha256(VENV_FREHM) == bak_sha
        bk_rolled = json.loads(subprocess.run([str(VENV_FREHM), "backends"], capture_output=True, text=True, check=True).stdout)
        assert "path" in bk_rolled["native_cpu"]

        # Python default `frehm` opens, validates, edits, saves Rust-created project!
        assert subprocess.run([str(VENV_FREHM), "validate", str(proj)], check=True, stdout=subprocess.DEVNULL).returncode == 0
        cmds_p2 = [{"op": "edit_subtitle", "clip_id": "s1", "text": "롤백 Python 편집 2"}]
        assert subprocess.run([str(VENV_FREHM), "edit", str(proj), "--expected-revision", "1", "--commands", json.dumps(cmds_p2, ensure_ascii=False)], check=True, stdout=subprocess.DEVNULL).returncode == 0
        # Existing Rust cache untouched after rollback!
        assert (rust_cache / "chunk_0000000000000000.mp4").read_bytes() == b"rust-cache-sentinel"

        # 5) Final re-cutover -> Rust standalone binary becomes default `.venv/bin/frehm`
        _atomic_install(RUST_BIN, VENV_FREHM)
        assert _sha256(VENV_FREHM) == rust_sha
        # Rust default `frehm` opens, validates, edits, and renders Python-edited project!
        assert subprocess.run([str(VENV_FREHM), "validate", str(proj)], check=True, stdout=subprocess.DEVNULL).returncode == 0
        cmds_r3 = [{"op": "edit_subtitle", "clip_id": "s1", "text": "최종 Rust 전환 확정 3"}]
        assert subprocess.run([str(VENV_FREHM), "edit", str(proj), "--expected-revision", "2", "--commands", json.dumps(cmds_r3, ensure_ascii=False)], check=True, stdout=subprocess.DEVNULL).returncode == 0
        out_mp4 = tdir / "final_cutover_check.mp4"
        r_ren = json.loads(subprocess.run([str(VENV_FREHM), "render", str(proj), "--output", str(out_mp4), "--no-cache", "--preset", "ultrafast"], capture_output=True, text=True, check=True).stdout)
        assert r_ren["ok"] is True and out_mp4.is_file()
        final_proj = json.loads(proj.read_text(encoding="utf-8"))
        assert final_proj["revision"] == 3 and len(final_proj["history"]["undo_stack"]) == 3

        # Also verify Python verifier still loads & validates final Rust-edited project
        val_py = json.loads(subprocess.run([str(VENV_PY), "-m", "frehm.cli", "validate", str(proj)], capture_output=True, text=True, check=True).stdout)
        assert val_py["ok"] is True

    report: dict[str, Any] = {
        "ok": True,
        "default_frehm_path": str(VENV_FREHM),
        "default_frehm_now_engine": "rust_standalone_binary",
        "default_frehm_sha256": _sha256(VENV_FREHM),
        "rust_release_bin_sha256": rust_sha,
        "python_backup_path": str(bak_frehm),
        "python_backup_sha256": bak_sha,
        "preserved_python_verifier_cmd": f"{VENV_PY} -m frehm.cli",
        "drills_passed": {
            "backup_saved": True,
            "install_rust_default": True,
            "update_atomic_replace": True,
            "rollback_to_python_wrapper": True,
            "bidirectional_rust_python_rust_roundtrip": True,
            "rust_cache_preserved_during_rollback": True,
            "final_recutover_to_rust": True,
            "python_module_verifier_preserved": True,
        },
        "rollback_command": f"cp {bak_frehm} {VENV_FREHM} && chmod +x {VENV_FREHM}",
    }
    (STAGE5_DIR / "cutover_rollback_drill.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

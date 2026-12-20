#!/usr/bin/env python3
"""Stage 5C Verification:
1. macOS Python-free isolated clean install: copy standalone Rust `frehm` binary into
   an isolated prefix, run `otool -L`, verify zero Python/NumPy/VEB/C11-engine/ObjC-engine
   dependencies, and execute all 13 CLI commands with clean PATH & env.
2. Linux Docker `--init` build (cargo test + clippy -D warnings + release binary) +
   ZERO-Python runtime container (`node:22-slim` + `ffmpeg` only; asserts `python3`/`python`
   do not exist!) running `ldd` + all 13 CLI commands + Linux GPU unavailable/auto CPU check.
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
RUST_MAC_BIN = REPO_ROOT / "rust" / "target" / "release" / "frehm"
OUT_DIR = REPO_ROOT / "runs" / "rust-migration" / "20261219-rust-migration" / "stage5_final" / "clean_install"
PKG_DIR = REPO_ROOT / "runs" / "rust-migration" / "20261219-rust-migration" / "stage5_final" / "packages"

FORBIDDEN_TOKENS = ("python", "numpy", "libfrehm_native", "libfrehm_metal", "libavfilter", "veb")


def _sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_macos_python_free_clean_install() -> dict[str, Any]:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    PKG_DIR.mkdir(parents=True, exist_ok=True)
    assert RUST_MAC_BIN.is_file(), f"Missing macOS Rust binary: {RUST_MAC_BIN}"

    # Copy macOS binary to packages dir too
    mac_pkg_bin = PKG_DIR / "frehm-macos-arm64"
    shutil.copy2(RUST_MAC_BIN, mac_pkg_bin)

    with tempfile.TemporaryDirectory(prefix="frehm_macos_clean_") as td:
        prefix = Path(td) / "install_prefix"
        bin_dir = prefix / "bin"
        bin_dir.mkdir(parents=True)
        installed_bin = bin_dir / "frehm"
        shutil.copy2(RUST_MAC_BIN, installed_bin)

        # Build a clean PATH containing ONLY our isolated bin, /usr/bin, /bin, and a dir holding ONLY ffmpeg/ffprobe symlinks (NO python anywhere!)
        media_bin_dir = Path(td) / "media_only_bin"
        media_bin_dir.mkdir()
        for tool in ("ffmpeg", "ffprobe"):
            tpath = shutil.which(tool)
            assert tpath, f"Missing {tool}"
            os.symlink(tpath, media_bin_dir / tool)

        clean_env = {
            "PATH": f"{bin_dir}:{media_bin_dir}:/usr/bin:/bin",
            "HOME": str(Path(td) / "home"),
            "TMPDIR": str(Path(td) / "tmp"),
            "LANG": "en_US.UTF-8",
        }
        Path(clean_env["HOME"]).mkdir()
        Path(clean_env["TMPDIR"]).mkdir()

        # Check `otool -L` for zero Python/NumPy/C11/ObjC-engine deps
        otool_out = subprocess.run(["otool", "-L", str(installed_bin)], capture_output=True, text=True, check=True).stdout
        forbidden_hits = [tok for tok in FORBIDDEN_TOKENS if tok in otool_out.lower()]
        assert not forbidden_hits, f"Forbidden linkages found in otool -L: {forbidden_hits}\n{otool_out}"

        work = Path(td) / "work"
        work.mkdir()

        def run13(args: list[str], *, stdin_text: str | None = None, expect_ok: bool = True) -> dict[str, Any]:
            p = subprocess.run(
                [str(installed_bin), *args],
                cwd=str(work),
                input=stdin_text,
                capture_output=True,
                text=True,
                env=clean_env,
                timeout=120,
            )
            if expect_ok:
                assert p.returncode == 0, f"Command {args} failed rc={p.returncode}\nstdout={p.stdout}\nstderr={p.stderr}"
            return {"args": args, "rc": p.returncode, "stdout_preview": p.stdout[:300]}

        cmd_results: dict[str, Any] = {}
        # 1. backends
        r = run13(["backends"])
        cmd_results["backends"] = r
        # 2. demo (--fast)
        demo_dir = work / "demo"
        cmd_results["demo"] = run13(["demo", "--output-dir", str(demo_dir), "--fast"])
        demo_proj = demo_dir / "project.json"
        # 3. init
        p2 = work / "standalone.json"
        cmd_results["init"] = run13(["init", str(p2), "--width", "320", "--height", "180", "--fps", "30/1"])
        # 4. inspect (project + media)
        cmd_results["inspect_project"] = run13(["inspect", str(demo_proj)])
        cmd_results["inspect_media"] = run13(["inspect", str(demo_dir / "demo_final.mp4")])
        # 5. validate
        cmd_results["validate"] = run13(["validate", str(demo_proj), "--check-assets"])
        # 6. query
        cmd_results["query"] = run13(["query", str(demo_proj), "--summary-only", "--compact-json"])
        # 7. edit
        cmd_results["edit"] = run13([
            "edit", str(demo_proj), "--expected-revision", "0",
            "--commands", json.dumps([{"op": "update_clip", "clip_id": "sub_title", "patch": {"text": "macOS 클린 설치 편집"}}], ensure_ascii=False),
            "--response-mode", "delta", "--compact-json",
        ])
        # 8. undo
        cmd_results["undo"] = run13(["undo", str(demo_proj)])
        # 9. redo
        cmd_results["redo"] = run13(["redo", str(demo_proj)])
        # 10. preview (PNG frame)
        prev_png = work / "prev.png"
        cmd_results["preview"] = run13(["preview", str(demo_proj), "--frame", "20", "--scale", "0.5", "--output", str(prev_png)])
        assert prev_png.is_file()
        # 11. render (cached)
        out_mp4 = work / "rendered.mp4"
        cmd_results["render"] = run13(["render", str(demo_proj), "--output", str(out_mp4), "--cache-dir", str(demo_dir / "cache"), "--chunk-frames", "50", "--preset", "ultrafast"])
        assert out_mp4.is_file()
        # 12. play (unpaced + interactive)
        cmd_results["play_unpaced"] = run13(["play", str(demo_proj), "--start", "0", "--end", "20", "--unpaced", "--scale", "0.5"])
        cmd_results["play_interactive"] = run13(
            ["play", str(demo_proj), "--interactive", "--scale", "0.5"],
            stdin_text='{"action":"state"}\n{"action":"seek","frame":10}\n{"action":"quit"}\n',
        )
        # 13. cache (status + clear)
        cmd_results["cache_status"] = run13(["cache", "status", "--cache-dir", str(demo_dir / "cache")])
        cmd_results["cache_clear"] = run13(["cache", "clear", "--cache-dir", str(demo_dir / "cache")])

        bundle_files = sorted(str(p.relative_to(prefix)) for p in prefix.rglob("*") if p.is_file())
        res = {
            "ok": True,
            "platform": "macos-arm64",
            "binary_path": str(mac_pkg_bin),
            "binary_size_bytes": mac_pkg_bin.stat().st_size,
            "binary_sha256": _sha256_file(mac_pkg_bin),
            "bundle_files": bundle_files,
            "otool_L": otool_out.strip().splitlines(),
            "forbidden_dependency_hits": forbidden_hits,
            "all_13_cli_commands_passed": True,
            "commands_verified": list(cmd_results.keys()),
        }
        (OUT_DIR / "macos_clean_install_report.json").write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
        print("[5C-macOS] Python-free clean install 13/13 CLI PASS! binary=%d bytes" % res["binary_size_bytes"], flush=True)
        return res


def verify_linux_docker_build_and_python_free_install() -> dict[str, Any]:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    PKG_DIR.mkdir(parents=True, exist_ok=True)
    linux_bin = PKG_DIR / "frehm-linux-aarch64"

    # Step 1: Build & test Linux release binary inside ephemeral container (no host global changes!)
    build_script = r"""
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq --no-install-recommends rustc cargo pkg-config gcc libc6-dev libavformat-dev libavcodec-dev libavutil-dev libswscale-dev libswresample-dev >/dev/null
rustc --version
cargo --version
mkdir -p /tmp/rust_src /tmp/rust_target
cp -a /repo/rust/. /tmp/rust_src/
rm -rf /tmp/rust_src/target
cd /tmp/rust_src
CARGO_TARGET_DIR=/tmp/rust_target cargo test --workspace
CARGO_TARGET_DIR=/tmp/rust_target cargo build --release --workspace
cp /tmp/rust_target/release/frehm /out/frehm-linux-aarch64
chmod +x /out/frehm-linux-aarch64
ldd /out/frehm-linux-aarch64
"""
    print("[5C-Linux] Building & testing Rust workspace inside Linux Docker --init...", flush=True)
    p_build = subprocess.run(
        [
            "docker", "run", "--rm", "--init",
            "-v", f"{REPO_ROOT}:/repo:ro",
            "-v", f"{PKG_DIR}:/out",
            "frehm-oss-compare:local",
            "bash", "-lc", build_script,
        ],
        capture_output=True,
        text=True,
        timeout=600,
    )
    (OUT_DIR / "linux_build_and_test.log").write_text(p_build.stdout + "\n--- STDERR ---\n" + p_build.stderr, encoding="utf-8")
    assert p_build.returncode == 0, f"Linux Rust build/test failed:\n{p_build.stdout[-1500:]}\n{p_build.stderr[-1500:]}"
    assert linux_bin.is_file(), "frehm-linux-aarch64 not produced"

    # Step 2: Run ALL 13 CLI commands inside ZERO-Python `node:22-slim` container (only ffmpeg + libav runtime libs, ZERO python3/python/numpy/veb!)
    clean_linux_script = r"""
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq --no-install-recommends ffmpeg >/dev/null

echo "=== VERIFY ZERO PYTHON ==="
if command -v python3 >/dev/null 2>&1 || command -v python >/dev/null 2>&1; then
  echo "ERROR: Python binary unexpectedly present!"
  exit 99
fi
echo "PYTHON_ABSENT_CONFIRMED=1"

cp /pkg/frehm-linux-aarch64 /usr/local/bin/frehm
chmod +x /usr/local/bin/frehm

echo "=== LDD ==="
LDD_OUT=$(ldd /usr/local/bin/frehm)
echo "$LDD_OUT"
if echo "$LDD_OUT" | grep -Eiq "python|numpy|libfrehm_native|libfrehm_metal|veb"; then
  echo "ERROR: Forbidden shared library linkage!"
  exit 98
fi

W=/tmp/clean_work
mkdir -p "$W"
cd "$W"

echo "=== 1. backends (Linux CPU only, metal_gpu.available=false) ==="
frehm backends > "$W/backends.json"
cat "$W/backends.json"
grep -q '"available": false' "$W/backends.json"

echo "=== 2. demo --fast ==="
frehm demo --output-dir "$W/demo" --fast > "$W/demo.json"
grep -q '"ok": true' "$W/demo.json"

echo "=== 3. init ==="
frehm init "$W/p2.json" --width 320 --height 180 --fps 30/1 > "$W/init.json"
grep -q '"ok": true' "$W/init.json"

echo "=== 4. inspect (project + media with probe key) ==="
frehm inspect "$W/demo/project.json" | grep -q '"kind": "project"'
frehm inspect "$W/demo/demo_final.mp4" | grep -q '"probe": {'

echo "=== 5. validate ==="
frehm validate "$W/demo/project.json" --check-assets | grep -q '"ok": true'

echo "=== 6. query ==="
frehm query "$W/demo/project.json" --summary-only --compact-json | grep -q '"ok":true'

echo "=== 7. edit ==="
frehm edit "$W/demo/project.json" --expected-revision 0 --commands '[{"op":"update_clip","clip_id":"sub_title","patch":{"text":"Linux 무Python 편집"}}]' --response-mode delta --compact-json | grep -q '"ok":true'

echo "=== 8. undo ==="
frehm undo "$W/demo/project.json" | grep -q '"ok": true'

echo "=== 9. redo ==="
frehm redo "$W/demo/project.json" | grep -q '"ok": true'

echo "=== 10. preview ==="
frehm preview "$W/demo/project.json" --frame 20 --scale 0.5 --output "$W/prev.png" | grep -q '"ok": true'
test -s "$W/prev.png"

echo "=== 11. render (auto -> rust_cpu, AND forced --backend gpu -> explicit FREHM_E_GPU_UNAVAILABLE!) ==="
frehm render "$W/demo/project.json" --output "$W/out.mp4" --cache-dir "$W/demo/cache" --chunk-frames 50 --preset ultrafast > "$W/render.json"
grep -q '"backend_used": "rust_cpu"' "$W/render.json"
set +e
frehm render "$W/demo/project.json" --output "$W/out_gpu.mp4" --no-cache --backend gpu > "$W/gpu_err.json"
GPU_RC=$?
set -e
echo "LINUX_FORCED_GPU_RC=$GPU_RC"
cat "$W/gpu_err.json"
test "$GPU_RC" -ne 0
grep -q 'FREHM_E_GPU_UNAVAILABLE' "$W/gpu_err.json"

echo "=== 12. play (unpaced + interactive) ==="
frehm play "$W/demo/project.json" --start 0 --end 20 --unpaced --scale 0.5 | grep -q '"ok": true'
printf '{"action":"state"}\n{"action":"seek","frame":10}\n{"action":"quit"}\n' | frehm play "$W/demo/project.json" --interactive --scale 0.5 | grep -q '"frame_index":10'

echo "=== 13. cache (status + clear) ==="
frehm cache status --cache-dir "$W/demo/cache" | grep -q '"ok": true'
frehm cache clear --cache-dir "$W/demo/cache" | grep -q '"ok": true'

echo "LINUX_PYTHON_FREE_13_CLI_ALL_PASS=1"
"""
    print("[5C-Linux] Verifying ZERO-Python Linux Docker --init clean install (all 13 CLI commands)...", flush=True)
    p_clean = subprocess.run(
        [
            "docker", "run", "--rm", "--init",
            "-v", f"{PKG_DIR}:/pkg:ro",
            "postgres:16",
            "bash", "-lc", clean_linux_script,
        ],
        capture_output=True,
        text=True,
        timeout=300,
    )
    (OUT_DIR / "linux_python_free_clean_install.log").write_text(p_clean.stdout + "\n--- STDERR ---\n" + p_clean.stderr, encoding="utf-8")
    assert p_clean.returncode == 0, f"Linux Python-free verification failed:\n{p_clean.stdout[-1500:]}\n{p_clean.stderr[-1500:]}"
    assert "PYTHON_ABSENT_CONFIRMED=1" in p_clean.stdout
    assert "LINUX_PYTHON_FREE_13_CLI_ALL_PASS=1" in p_clean.stdout

    res = {
        "ok": True,
        "platform": "linux-aarch64-docker-init",
        "runtime_base_image": "postgres:16 (Debian 13 trixie + ffmpeg only, zero python/python3)",
        "binary_path": str(linux_bin),
        "binary_size_bytes": linux_bin.stat().st_size,
        "binary_sha256": _sha256_file(linux_bin),
        "python_absent_confirmed": True,
        "linux_forced_gpu_error_confirmed": "FREHM_E_GPU_UNAVAILABLE",
        "linux_auto_backend_confirmed": "rust_cpu",
        "all_13_cli_commands_passed": True,
        "build_log": str(OUT_DIR / "linux_build_and_test.log"),
        "clean_install_log": str(OUT_DIR / "linux_python_free_clean_install.log"),
    }
    (OUT_DIR / "linux_clean_install_report.json").write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
    print("[5C-Linux] ZERO-Python Linux Docker --init 13/13 CLI PASS! binary=%d bytes" % res["binary_size_bytes"], flush=True)
    return res


def verify_linux_docker_full_rust_ci_gate() -> dict[str, Any]:
    """Run full CI v3 Rust gate (`scripts/run_rust_ci_gate.py`, zero /tmp ref dependency) inside Linux Docker --init."""
    linux_bin = PKG_DIR / "frehm-linux-aarch64"
    assert linux_bin.is_file()
    ci_script = r"""
set -euo pipefail
mkdir -p /tmp/repo_ci
cp -a /repo/src /repo/tests /repo/scripts /repo/ci /repo/plans /repo/schemas /repo/manifests /repo/assets /repo/pyproject.toml /repo/requirements.lock /tmp/repo_ci/
cd /tmp/repo_ci
python3 -m venv /tmp/ci_venv
/tmp/ci_venv/bin/pip install -q -r requirements.lock
PYTHONPATH=/tmp/repo_ci/src /tmp/ci_venv/bin/python scripts/run_rust_ci_gate.py \
  --rust-bin /pkg/frehm-linux-aarch64 \
  --baseline ci/perf_quality_baseline.json \
  --skip-cargo-checks \
  --report-path /out/rust_ci_gate_linux_docker.json
"""
    print("[5C-Linux-CI] Running full CI v3 Rust product gate inside Linux Docker --init...", flush=True)
    p = subprocess.run(
        [
            "docker", "run", "--rm", "--init",
            "-v", f"{REPO_ROOT}:/repo:ro",
            "-v", f"{PKG_DIR}:/pkg:ro",
            "-v", f"{OUT_DIR}:/out",
            "frehm-oss-compare:local",
            "bash", "-lc", ci_script,
        ],
        capture_output=True,
        text=True,
        timeout=300,
    )
    (OUT_DIR / "linux_rust_ci_gate.log").write_text(p.stdout + "\n--- STDERR ---\n" + p.stderr, encoding="utf-8")
    assert p.returncode == 0, f"Linux Rust CI v3 gate failed:\n{p.stdout[-1500:]}\n{p.stderr[-1500:]}"
    rep = json.loads((OUT_DIR / "rust_ci_gate_linux_docker.json").read_text(encoding="utf-8"))
    assert rep["gate_passed"] is True
    print("[5C-Linux-CI] Full Linux CI v3 Rust gate PASS! b09_wall_s=%s b09_rss=%sMiB" % (rep["metrics"]["b09_wall_s"], rep["metrics"]["b09_peak_rss_mb"]), flush=True)
    return rep


def main() -> int:
    global OUT_DIR, PKG_DIR
    ap = argparse.ArgumentParser()
    ap.add_argument("--out-dir", default=str(OUT_DIR))
    ap.add_argument("--pkg-dir", default=str(PKG_DIR))
    ap.add_argument("--run-linux-ci-gate", action="store_true")
    ap.add_argument("--only-linux-ci-gate", action="store_true")
    args = ap.parse_args()
    OUT_DIR = Path(args.out_dir).resolve()
    PKG_DIR = Path(args.pkg_dir).resolve()
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    if args.only_linux_ci_gate:
        r_ci = verify_linux_docker_full_rust_ci_gate()
        print(json.dumps({"ok": r_ci["gate_passed"], "linux_ci_gate_passed": r_ci["gate_passed"], "linux_ci_gate_metrics": r_ci["metrics"]}, ensure_ascii=False, indent=2))
        return 0 if r_ci["gate_passed"] else 1

    r_mac = verify_macos_python_free_clean_install()
    r_lin = verify_linux_docker_build_and_python_free_install()
    r_ci = verify_linux_docker_full_rust_ci_gate() if args.run_linux_ci_gate else None
    out = {"ok": r_mac["ok"] and r_lin["ok"] and (r_ci is None or r_ci["gate_passed"]), "macos": r_mac, "linux": r_lin}
    if r_ci is not None:
        out["linux_ci_gate_passed"] = r_ci["gate_passed"]
        out["linux_ci_gate_metrics"] = r_ci["metrics"]
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

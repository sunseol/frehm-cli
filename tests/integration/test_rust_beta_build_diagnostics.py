"""B1 regression tests for Frehm Rust build-time FFmpeg/libav diagnostics.

Locks down the public-beta build contract:
1. `FREHM_DISABLE_LIBAV=1` fails early in `build.rs` with `FREHM_BUILD_E_LIBAV_DISABLED`
   and actionable installation hints (never cascading into cryptic `E0433` compiler errors).
2. Missing `pkg-config` fails early with `FREHM_BUILD_E_PKG_CONFIG_MISSING`.
3. Missing specific `libav*` dev packages fail early with `FREHM_BUILD_E_LIBAV_MISSING`
   and list the exact missing libraries + macOS/Linux remediation commands.
"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
RUST_MANIFEST = REPO_ROOT / "rust" / "Cargo.toml"


def _run_cargo_check(tmp_path: Path, extra_env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["CARGO_TARGET_DIR"] = str(tmp_path / "target")
    env.pop("FREHM_DISABLE_LIBAV", None)
    env.pop("PKG_CONFIG", None)
    env.update(extra_env)
    return subprocess.run(
        ["cargo", "check", "--manifest-path", str(RUST_MANIFEST), "-p", "frehm-core"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )


def test_b1_disable_libav_fails_early_with_actionable_diagnostic(tmp_path: Path) -> None:
    res = _run_cargo_check(tmp_path, {"FREHM_DISABLE_LIBAV": "1"})
    combined = res.stdout + "\n" + res.stderr
    assert res.returncode != 0
    assert "FREHM_BUILD_E_LIBAV_DISABLED" in combined
    assert "brew install ffmpeg pkg-config" in combined
    assert "libavformat-dev" in combined
    assert "could not find `libav_io`" not in combined


def test_b1_missing_pkg_config_fails_early_with_diagnostic(tmp_path: Path) -> None:
    res = _run_cargo_check(tmp_path, {"PKG_CONFIG": str(tmp_path / "nonexistent-pkg-config")})
    combined = res.stdout + "\n" + res.stderr
    assert res.returncode != 0
    assert "FREHM_BUILD_E_PKG_CONFIG_MISSING" in combined
    assert "brew install ffmpeg pkg-config" in combined
    assert "could not find `libav_io`" not in combined


def test_b1_missing_specific_libav_packages_listed_in_diagnostic(tmp_path: Path) -> None:
    fake_pc = tmp_path / "fake-pkg-config.sh"
    fake_pc.write_text(
        "#!/bin/sh\n"
        "if [ \"$1\" = \"--version\" ]; then echo 0.29.2; exit 0; fi\n"
        "if [ \"$1\" = \"--exists\" ]; then\n"
        "  case \"$2\" in\n"
        "    libavformat|libswscale) exit 1 ;;\n"
        "    *) exit 0 ;;\n"
        "  esac\n"
        "fi\n"
        "if [ \"$1\" = \"--print-errors\" ]; then\n"
        "  echo 'Package libavformat was not found in the pkg-config search path.' >&2\n"
        "  echo 'Package libswscale was not found in the pkg-config search path.' >&2\n"
        "  exit 1\n"
        "fi\n"
        "exit 1\n",
        encoding="utf-8",
    )
    fake_pc.chmod(fake_pc.stat().st_mode | stat.S_IXUSR)

    res = _run_cargo_check(tmp_path, {"PKG_CONFIG": str(fake_pc)})
    combined = res.stdout + "\n" + res.stderr
    assert res.returncode != 0
    assert "FREHM_BUILD_E_LIBAV_MISSING" in combined
    assert "- libavformat" in combined
    assert "- libswscale" in combined
    assert "- libavcodec" not in combined
    assert "libavfilter is NOT required" in combined
    assert "could not find `libav_io`" not in combined

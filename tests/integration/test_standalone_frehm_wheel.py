"""Integration test verifying standalone product-only frehm-*.whl builds and works with ZERO veb installed."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import venv
from pathlib import Path


def _load_wheel_builder(repo_root: Path):
    script_path = repo_root / "scripts" / "build_frehm_wheel.py"
    spec = importlib.util.spec_from_file_location("frehm_build_wheel_script", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_standalone_frehm_wheel_contains_no_veb_and_runs_independently(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[2]
    builder = _load_wheel_builder(repo_root)
    wheel_dir = tmp_path / "wheelhouse"
    whl = builder.build_frehm_wheel(repo_root, wheel_dir)
    info = builder.verify_frehm_wheel(whl)
    assert info["ok"] is True
    assert info["veb_entries"] == 0
    assert whl.name.startswith("frehm-") and whl.name.endswith(".whl")

    # Create a completely separate temporary venv with pip (stdlib ensurepip, offline)
    # and install ONLY frehm-*.whl (ZERO veb!).
    iso_venv = tmp_path / "iso_venv"
    venv.create(iso_venv, with_pip=True, symlinks=True)
    py_bin = iso_venv / "bin" / "python"
    frehm_bin = iso_venv / "bin" / "frehm"

    subprocess.run(
        [str(py_bin), "-m", "pip", "install", "--no-deps", str(whl)],
        check=True,
        capture_output=True,
        text=True,
    )
    assert frehm_bin.is_file(), "Console script bin/frehm was not created by wheel install"
    assert not (iso_venv / "bin" / "veb").exists(), "Console script bin/veb must NOT be created by standalone frehm wheel"

    # Expose ONLY third-party runtime deps from the host venv (excluding any repo/editable veb .pth).
    # Note: PYTHONPATH does NOT execute .pth files, so editable veb in host site-packages is NEVER loaded!
    cur_site = [p for p in sys.path if p and "site-packages" in p and Path(p).is_dir()]
    env = {
        "PATH": f"{iso_venv / 'bin'}:{os.environ.get('PATH', '')}",
        "PYTHONPATH": ":".join(cur_site),
        "HOME": str(tmp_path),
    }

    # Verify frehm is installed from iso_venv AND veb raises ModuleNotFoundError!
    check_code = """
import importlib.util, frehm
assert 'iso_venv' in frehm.__file__, f"Expected frehm from iso_venv, got {frehm.__file__}"
try:
    import veb  # noqa: F401
    raise AssertionError("veb must NOT be importable in standalone frehm wheel environment")
except ModuleNotFoundError:
    pass
print(frehm.__version__)
"""
    r_chk = subprocess.run([str(py_bin), "-c", check_code], env=env, capture_output=True, text=True, check=False)
    assert r_chk.returncode == 0, f"Standalone isolation check failed:\n{r_chk.stdout}\n{r_chk.stderr}"
    assert r_chk.stdout.strip() == "0.1.0"

    # Verify console script `frehm --version`
    r_ver = subprocess.run([str(frehm_bin), "--version"], env=env, capture_output=True, text=True, check=True)
    assert "0.1.0" in r_ver.stdout

    # Run `frehm demo --fast` + `frehm edit` + `frehm render` via the installed console script!
    demo_dir = tmp_path / "standalone_demo"
    r_demo = subprocess.run(
        [str(frehm_bin), "demo", "--output-dir", str(demo_dir), "--fast"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    demo_json = json.loads(r_demo.stdout)
    assert demo_json["ok"] is True
    proj_path = demo_dir / "project.json"
    assert proj_path.is_file()
    assert (demo_dir / "demo_final.mp4").is_file()

    # Re-edit and re-render
    r_edit = subprocess.run(
        [
            str(frehm_bin), "edit", str(proj_path),
            "--expected-revision", "0",
            "--commands", json.dumps([{"op": "edit_subtitle", "clip_id": "sub_title", "text": "독립 휠 재편집 확인"}]),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(r_edit.stdout)["revision"] == 1

    r_ren = subprocess.run(
        [str(frehm_bin), "render", str(proj_path), "--output", str(demo_dir / "re_edited.mp4"), "--preset", "ultrafast"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(r_ren.stdout)["ok"] is True
    assert (demo_dir / "re_edited.mp4").is_file()

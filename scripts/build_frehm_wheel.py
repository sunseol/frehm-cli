#!/usr/bin/env python3
"""Build a standalone product-only frehm-*.whl with ZERO veb package files or entry points.

Uses `pip wheel --no-deps --no-build-isolation` when `setuptools` is installed, and falls back
to a deterministic PEP 427 pure-Python wheel builder (stdlib `tomllib` + `zipfile` + `RECORD`)
so offline environments without `setuptools` still produce a standard `pip`-installable wheel.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
import tomllib
import zipfile
from pathlib import Path


def _ignore_pycache(_dir: str, names: list[str]) -> set[str]:
    return {
        n for n in names
        if n == "__pycache__" or n.endswith((".pyc", ".pyo", ".dylib", ".so", ".dll", ".metallib"))
    }


def _record_line(arcname: str, data: bytes) -> str:
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode("ascii")
    return f"{arcname},sha256={digest},{len(data)}"


def _build_pep427_wheel_stdlib(pkg_toml: Path, src_frehm: Path, out_dir: Path) -> Path:
    """Build a standard PEP 427 pure-Python wheel directly from packaging/frehm/pyproject.toml."""
    cfg = tomllib.loads(pkg_toml.read_text(encoding="utf-8"))
    proj = cfg["project"]
    name = str(proj["name"])
    version = str(proj["version"])
    summary = str(proj.get("description", ""))
    req_py = str(proj.get("requires-python", ">=3.10"))
    deps = list(proj.get("dependencies", []))
    scripts = dict(proj.get("scripts", {}))

    dist_info = f"{name}-{version}.dist-info"
    whl_path = out_dir / f"{name}-{version}-py3-none-any.whl"

    meta_lines = [
        "Metadata-Version: 2.1",
        f"Name: {name}",
        f"Version: {version}",
        f"Summary: {summary}",
        f"Requires-Python: {req_py}",
    ]
    for dep in deps:
        meta_lines.append(f"Requires-Dist: {dep}")
    metadata_bytes = ("\n".join(meta_lines) + "\n").encode("utf-8")

    wheel_bytes = (
        "Wheel-Version: 1.0\n"
        "Generator: frehm-pep427-builder\n"
        "Root-Is-Purelib: true\n"
        "Tag: py3-none-any\n"
    ).encode("utf-8")

    ep_lines = ["[console_scripts]"]
    for script_name, target in sorted(scripts.items()):
        ep_lines.append(f"{script_name} = {target}")
    ep_bytes = ("\n".join(ep_lines) + "\n").encode("utf-8")

    records: list[str] = []
    with zipfile.ZipFile(whl_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for file_path in sorted(src_frehm.rglob("*")):
            if not file_path.is_file():
                continue
            rel = file_path.relative_to(src_frehm)
            if "__pycache__" in rel.parts or file_path.suffix in (".pyc", ".pyo", ".dylib", ".so", ".dll", ".metallib"):
                continue
            arcname = f"frehm/{rel.as_posix()}"
            data = file_path.read_bytes()
            zf.writestr(arcname, data)
            records.append(_record_line(arcname, data))

        for fname, data in [
            (f"{dist_info}/METADATA", metadata_bytes),
            (f"{dist_info}/WHEEL", wheel_bytes),
            (f"{dist_info}/entry_points.txt", ep_bytes),
        ]:
            zf.writestr(fname, data)
            records.append(_record_line(fname, data))

        record_name = f"{dist_info}/RECORD"
        records.append(f"{record_name},,")
        zf.writestr(record_name, ("\n".join(records) + "\n").encode("utf-8"))

    return whl_path


def verify_frehm_wheel(wheel_path: Path) -> dict[str, object]:
    """Verify the built wheel contains ONLY frehm product files and ZERO veb files/scripts."""
    if not wheel_path.is_file():
        raise FileNotFoundError(f"Wheel not found: {wheel_path}")
    with zipfile.ZipFile(wheel_path, "r") as zf:
        names = zf.namelist()
        veb_entries = [n for n in names if n.startswith("veb/") or "/veb/" in n or n.startswith("veb-")]
        if veb_entries:
            raise AssertionError(f"Standalone frehm wheel unexpectedly contains veb entries: {veb_entries[:10]}")

        required = [
            "frehm/__init__.py",
            "frehm/__main__.py",
            "frehm/cli.py",
            "frehm/engine.py",
            "frehm/media_io.py",
            "frehm/schema/project_v1.schema.json",
            "frehm/assets/frehm_hangul_sans_v1.json",
            "frehm/native/frehm_native.c",
            "frehm/native/frehm_metal.m",
            "frehm/native/frehm_metal.metal",
        ]
        missing = [r for r in required if r not in names]
        if missing:
            raise AssertionError(f"Standalone frehm wheel missing required files: {missing}")

        ep_files = [n for n in names if n.endswith(".dist-info/entry_points.txt")]
        if len(ep_files) != 1:
            raise AssertionError(f"Expected 1 entry_points.txt, got {ep_files}")
        ep_text = zf.read(ep_files[0]).decode("utf-8")
        if "frehm = frehm.cli:main" not in ep_text:
            raise AssertionError(f"Missing frehm console script in entry_points.txt:\n{ep_text}")
        if "veb" in ep_text:
            raise AssertionError(f"Unexpected veb console script in standalone frehm wheel:\n{ep_text}")

        meta_files = [n for n in names if n.endswith(".dist-info/METADATA")]
        meta_text = zf.read(meta_files[0]).decode("utf-8") if meta_files else ""
        if "Name: frehm" not in meta_text:
            raise AssertionError(f"Wheel METADATA does not declare Name: frehm:\n{meta_text[:400]}")

        rec_files = [n for n in names if n.endswith(".dist-info/RECORD")]
        if len(rec_files) != 1:
            raise AssertionError(f"Expected 1 RECORD file, got {rec_files}")

    return {
        "ok": True,
        "wheel_path": str(wheel_path.resolve()),
        "wheel_name": wheel_path.name,
        "size_bytes": wheel_path.stat().st_size,
        "file_count": len(names),
        "veb_entries": 0,
    }


def build_frehm_wheel(repo_root: Path, out_dir: Path, *, prefer_pip: bool = True) -> Path:
    pkg_toml = repo_root / "packaging" / "frehm" / "pyproject.toml"
    src_frehm = repo_root / "src" / "frehm"
    if not pkg_toml.is_file():
        raise FileNotFoundError(f"Missing standalone pyproject.toml: {pkg_toml}")
    if not src_frehm.is_dir():
        raise FileNotFoundError(f"Missing src/frehm directory: {src_frehm}")

    out_dir.mkdir(parents=True, exist_ok=True)
    for old in out_dir.glob("frehm-*.whl"):
        old.unlink()

    if prefer_pip and importlib.util.find_spec("setuptools") is not None:
        with tempfile.TemporaryDirectory(prefix="frehm_wheel_stage_") as td:
            stage = Path(td)
            shutil.copy2(pkg_toml, stage / "pyproject.toml")
            shutil.copytree(src_frehm, stage / "src" / "frehm", ignore=_ignore_pycache)
            cmd = [
                sys.executable,
                "-m",
                "pip",
                "wheel",
                "--no-deps",
                "--no-build-isolation",
                "--wheel-dir",
                str(out_dir),
                str(stage),
            ]
            res = subprocess.run(cmd, capture_output=True, text=True, check=False)
            if res.returncode != 0:
                raise RuntimeError(f"pip wheel failed (rc={res.returncode}):\n{res.stdout}\n{res.stderr}")
        wheels = sorted(out_dir.glob("frehm-*.whl"))
        if len(wheels) != 1:
            raise RuntimeError(f"Expected exactly 1 frehm-*.whl in {out_dir}, found {wheels}")
        return wheels[0]

    return _build_pep427_wheel_stdlib(pkg_toml, src_frehm, out_dir)


def main() -> int:
    parser = argparse.ArgumentParser(description="Build and verify standalone product-only frehm-*.whl")
    parser.add_argument("--repo-root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--out-dir", type=Path, default=Path("dist"))
    args = parser.parse_args()

    whl = build_frehm_wheel(args.repo_root.resolve(), args.out_dir.resolve())
    report = verify_frehm_wheel(whl)
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

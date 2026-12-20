"""Integration regression tests for Follow-up 9: one-command POSIX source preview path.

Covers:
1. Clean `.git`-less source tree extracted to a path with spaces and Hangul characters,
   isolated fresh HOME, restricted PATH with failing decoy shims for `git`, `python`,
   `python3`, `jq`, and pre-existing `frehm` (proving default native source build uses
   `cargo build --release --locked --offline` and never relies on PATH `frehm`, git,
   Python, or jq).
2. Both generated MP4s (`before_39000.mp4`, `after_29000.mp4`) contain valid video+audio
   streams, reflect an actual subtitle/pixel price change, leave an editable project at
   rev=1, and support follow-up editing (`rev=1 -> 2`, `19,000원`) with cache reuse.
3. Re-running into the same directory refuses overwrite (`FREHM_PREVIEW_E_OUTPUT_EXISTS`)
   and preserves SHA-256 hashes of every existing user file.
4. Explicit `--frehm-bin` mode succeeds without Rust/Cargo/cc/pkg-config (verified via
   failing decoy shims on PATH) and works with disposable auto-temp output dir too.
5. Clear failure diagnostics for missing tools, invalid `--frehm-bin`, and file/symlink
   output-dir collisions.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
PREVIEW_SCRIPT = REPO_ROOT / "scripts" / "source_preview.sh"
RUST_BIN = Path(
    os.environ.get("FREHM_RUST_BIN", str(REPO_ROOT / "rust" / "target" / "release" / "frehm"))
)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _ffprobe_streams(mp4_path: Path) -> dict[str, str]:
    out = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "stream=codec_type,codec_name",
            "-of",
            "default=noprint_wrappers=1",
            str(mp4_path),
        ],
        text=True,
    )
    streams: dict[str, str] = {}
    cur_codec = None
    for line in out.splitlines():
        if line.startswith("codec_name="):
            cur_codec = line.split("=", 1)[1].strip()
        elif line.startswith("codec_type=") and cur_codec is not None:
            streams[line.split("=", 1)[1].strip()] = cur_codec
            cur_codec = None
    return streams


def _make_decoy_shim_dir(base: Path, blocked_tools: tuple[str, ...]) -> Path:
    d = base / "decoy_shims"
    d.mkdir(parents=True, exist_ok=True)
    for name in blocked_tools:
        p = d / name
        p.write_text(
            f"#!/bin/sh\necho 'DECOY_FORBIDDEN_TOOL_CALLED: {name}' >&2\nexit 99\n",
            encoding="utf-8",
        )
        os.chmod(p, 0o755)
    return d


def _export_gitless_source(dst_root: Path) -> Path:
    """Export clean `.git`-less source snapshot to `dst_root` (works both in git repo and extracted archive)."""
    dst_root.mkdir(parents=True, exist_ok=True)
    if (REPO_ROOT / ".git").exists():
        tar_p = dst_root.parent / "src_export.tar"
        subprocess.run(
            ["git", "archive", "--format=tar", "-o", str(tar_p), "HEAD"],
            cwd=str(REPO_ROOT),
            check=True,
        )
        with tarfile.open(tar_p, "r") as tf:
            tf.extractall(dst_root)
        # Overlay current working-tree scripts/source_preview.sh so pre-commit TDD runs test local changes
        if PREVIEW_SCRIPT.is_file():
            (dst_root / "scripts").mkdir(exist_ok=True)
            shutil.copy2(PREVIEW_SCRIPT, dst_root / "scripts" / "source_preview.sh")
    else:
        for rel in ("rust", "scripts"):
            src = REPO_ROOT / rel
            if src.is_dir():
                shutil.copytree(
                    src,
                    dst_root / rel,
                    ignore=shutil.ignore_patterns("target", "__pycache__", ".pytest_cache"),
                )
    assert not (dst_root / ".git").exists()
    return dst_root


def _build_restricted_path(shim_dir: Path, required_tools: tuple[str, ...]) -> str:
    dirs: list[str] = [str(shim_dir)]
    for tool in required_tools:
        found = shutil.which(tool)
        if found:
            parent = str(Path(found).parent)
            if parent not in dirs:
                dirs.append(parent)
    for sys_dir in ("/usr/bin", "/bin"):
        if sys_dir not in dirs:
            dirs.append(sys_dir)
    return os.pathsep.join(dirs)


def test_source_preview_gitless_space_hangul_fresh_home_restricted_path_and_reedit(
    tmp_path: Path,
) -> None:
    """End-to-end native offline source build from `.git`-less tree with space+Hangul paths,
    fresh HOME, and decoy-blocked git/python/python3/jq/PATH-frehm."""
    assert PREVIEW_SCRIPT.is_file(), f"Missing {PREVIEW_SCRIPT}"

    work = tmp_path / "프리뷰 공간 테스트"
    src_root = _export_gitless_source(work / "frehm-v0.1.0-beta.1-source")
    script_in_src = src_root / "scripts" / "source_preview.sh"
    os.chmod(script_in_src, 0o644)  # must work via `sh ./scripts/source_preview.sh` without +x

    fresh_home = work / "빈 홈 폴더"
    fresh_home.mkdir(parents=True)
    out_dir = work / "출력 결과 폴더"
    target_dir = work / "카고 타깃 폴더"

    # Place failing decoy shims at the very front of PATH to prove git, python, jq, and PATH frehm are NEVER called
    shim_dir = _make_decoy_shim_dir(tmp_path, ("git", "python", "python3", "jq", "frehm"))
    restricted_path = _build_restricted_path(
        shim_dir,
        ("cargo", "rustc", "cc", "pkg-config", "ffmpeg", "ffprobe", "shasum", "sha256sum"),
    )
    env = {
        "PATH": restricted_path,
        "HOME": str(fresh_home),
        "CARGO_HOME": str(fresh_home / ".cargo"),
        "TMPDIR": str(tmp_path),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
    }
    if "PKG_CONFIG_PATH" in os.environ:
        env["PKG_CONFIG_PATH"] = os.environ["PKG_CONFIG_PATH"]
    rustup_home = os.environ.get("RUSTUP_HOME") or (
        str(Path.home() / ".rustup") if (Path.home() / ".rustup").is_dir() else None
    )
    if rustup_home:
        env["RUSTUP_HOME"] = rustup_home

    res = subprocess.run(
        [
            "/bin/sh",
            "./scripts/source_preview.sh",
            "--output-dir",
            str(out_dir),
            "--target-dir",
            str(target_dir),
        ],
        cwd=str(src_root),
        env=env,
        capture_output=True,
        text=True,
        timeout=240,
    )
    assert res.returncode == 0, f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    assert "DECOY_FORBIDDEN_TOOL_CALLED" not in res.stderr

    built_bin = out_dir / "bin" / "frehm"
    proj_dir = out_dir / "project"
    proj_json = proj_dir / "project.json"
    before_mp4 = proj_dir / "before_39000.mp4"
    after_mp4 = proj_dir / "after_29000.mp4"
    prev_before = proj_dir / "preview_before_f115.png"
    prev_after = proj_dir / "preview_after_f115.png"

    for p in (built_bin, proj_json, before_mp4, after_mp4, prev_before, prev_after):
        assert p.is_file() and p.stat().st_size > 0, f"Missing or empty output: {p}"

    # Verify both MP4s have valid h264 video + aac audio streams and distinct hashes
    s_before = _ffprobe_streams(before_mp4)
    s_after = _ffprobe_streams(after_mp4)
    assert s_before.get("video") == "h264" and s_before.get("audio") == "aac", s_before
    assert s_after.get("video") == "h264" and s_after.get("audio") == "aac", s_after
    assert _sha256_file(before_mp4) != _sha256_file(after_mp4)
    assert _sha256_file(prev_before) != _sha256_file(prev_after)

    # Follow-up 10: BOTH before and after preview PNGs MUST be 640x360 for 1:1 visual comparison
    for prev_png in (prev_before, prev_after):
        dims = subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height",
                "-of",
                "csv=p=0:s=x",
                str(prev_png),
            ],
            text=True,
        ).strip()
        assert dims == "640x360", f"Expected 640x360 preview for {prev_png.name}, got {dims!r}"

    # Verify editable project state at rev=1 with updated 29,000원 subtitle
    q1 = json.loads(
        subprocess.check_output(
            [str(built_bin), "query", str(proj_json), "--sections", "clips", "--track-kind", "subtitle", "--compact-json"],
            env=env,
            text=True,
        )
    )
    assert q1["rev"] == 1
    sub_price_texts = [c["text"] for c in q1["clips"] if c.get("id") == "sub_price"]
    assert sub_price_texts and "29,000원" in sub_price_texts[0]

    # Follow-up next-version edit (rev 1 -> 2, 19,000원) reusing chunk cache
    subprocess.run(
        [
            str(built_bin),
            "edit",
            str(proj_json),
            "--expected-revision",
            "1",
            "--commands",
            json.dumps([{"op": "edit_subtitle", "clip_id": "sub_price", "text": "주말특가 19,000원 · 로컬 100% 처리"}], ensure_ascii=False),
        ],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    after_19k = proj_dir / "after_19000.mp4"
    r_next = json.loads(
        subprocess.check_output(
            [
                str(built_bin),
                "render",
                str(proj_json),
                "--cache-dir",
                str(proj_dir / "cache"),
                "--preset",
                "veryfast",
                "--crf",
                "18",
                "--chunk-frames",
                "50",
                "--output",
                str(after_19k),
            ],
            env=env,
            text=True,
        )
    )
    assert r_next["ok"] is True
    assert r_next.get("chunks_reused", 0) > 0
    assert _sha256_file(after_19k) not in {_sha256_file(before_mp4), _sha256_file(after_mp4)}

    # Re-running into the SAME folder MUST fail and preserve exact SHA-256 of ALL existing files
    user_note = out_dir / "my_notes.txt"
    user_note.write_text("사용자 메모 보존 확인\n", encoding="utf-8")
    tracked = (proj_json, before_mp4, after_mp4, after_19k, user_note)
    hashes_before = {p: _sha256_file(p) for p in tracked}

    res_rerun = subprocess.run(
        [
            "/bin/sh",
            "./scripts/source_preview.sh",
            "--output-dir",
            str(out_dir),
            "--target-dir",
            str(target_dir),
        ],
        cwd=str(src_root),
        env=env,
        capture_output=True,
        text=True,
    )
    assert res_rerun.returncode != 0
    assert "FREHM_PREVIEW_E_OUTPUT_EXISTS" in res_rerun.stderr
    for p, exp_sha in hashes_before.items():
        assert _sha256_file(p) == exp_sha, f"Existing file modified on rerun: {p}"


@pytest.mark.skipif(not RUST_BIN.is_file(), reason="Rust release binary not built")
def test_source_preview_prebuilt_bin_requires_no_rust_cargo_cc_or_pkgconfig(
    tmp_path: Path,
) -> None:
    """Explicit `--frehm-bin` mode MUST pass with decoy-blocked cargo/rustc/cc/gcc/clang/pkg-config/git/python/jq."""
    assert PREVIEW_SCRIPT.is_file(), f"Missing {PREVIEW_SCRIPT}"

    shim_dir = _make_decoy_shim_dir(
        tmp_path,
        ("cargo", "rustc", "cc", "gcc", "clang", "pkg-config", "git", "python", "python3", "jq"),
    )
    restricted_path = _build_restricted_path(
        shim_dir,
        ("ffmpeg", "ffprobe", "shasum", "sha256sum"),
    )
    fresh_home = tmp_path / "홈 프리빌트"
    fresh_home.mkdir()
    out_dir = tmp_path / "컨테이너 출력 경로"

    env = {
        "PATH": restricted_path,
        "HOME": str(fresh_home),
        "TMPDIR": str(tmp_path),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
    }

    # 1) Explicit --output-dir with spaces & Hangul
    res = subprocess.run(
        [
            "/bin/sh",
            str(PREVIEW_SCRIPT),
            "--frehm-bin",
            str(RUST_BIN),
            "--output-dir",
            str(out_dir),
        ],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert res.returncode == 0, f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    assert "DECOY_FORBIDDEN_TOOL_CALLED" not in res.stderr
    before_mp4 = out_dir / "project" / "before_39000.mp4"
    after_mp4 = out_dir / "project" / "after_29000.mp4"
    assert before_mp4.is_file() and after_mp4.is_file()
    assert _sha256_file(before_mp4) != _sha256_file(after_mp4)
    assert _ffprobe_streams(before_mp4) == {"video": "h264", "audio": "aac"}
    assert _ffprobe_streams(after_mp4) == {"video": "h264", "audio": "aac"}

    # 2) Omitting --output-dir uses a fresh disposable temp directory cleanly
    res_auto = subprocess.run(
        ["/bin/sh", str(PREVIEW_SCRIPT), "--frehm-bin", str(RUST_BIN)],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert res_auto.returncode == 0, f"STDOUT:\n{res_auto.stdout}\nSTDERR:\n{res_auto.stderr}"
    assert "before_39000.mp4" in res_auto.stdout and "after_29000.mp4" in res_auto.stdout


def test_source_preview_failure_diagnostics_and_file_symlink_protection(tmp_path: Path) -> None:
    """Verify actionable error codes for missing tools, bad --frehm-bin, and file/symlink collisions."""
    assert PREVIEW_SCRIPT.is_file(), f"Missing {PREVIEW_SCRIPT}"

    # 1) Missing cargo in default mode
    res_no_cargo = subprocess.run(
        ["/bin/sh", str(PREVIEW_SCRIPT), "--output-dir", str(tmp_path / "no_cargo_out")],
        cwd=str(REPO_ROOT),
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "TMPDIR": str(tmp_path)},
        capture_output=True,
        text=True,
    )
    assert res_no_cargo.returncode != 0
    assert "FREHM_PREVIEW_E_TOOL_MISSING" in res_no_cargo.stderr

    # 2) Non-existent --frehm-bin
    res_bad_bin = subprocess.run(
        [
            "/bin/sh",
            str(PREVIEW_SCRIPT),
            "--frehm-bin",
            str(tmp_path / "does_not_exist_frehm"),
            "--output-dir",
            str(tmp_path / "bad_bin_out"),
        ],
        cwd=str(tmp_path),
        env=os.environ.copy(),
        capture_output=True,
        text=True,
    )
    assert res_bad_bin.returncode != 0
    assert "FREHM_PREVIEW_E_BIN_INVALID" in res_bad_bin.stderr

    # 3) Existing regular file passed as --output-dir -> blocked & byte-preserved
    existing_file = tmp_path / "important.txt"
    existing_file.write_bytes(b"DO NOT TOUCH\n")
    exp_sha = _sha256_file(existing_file)
    res_file_col = subprocess.run(
        ["/bin/sh", str(PREVIEW_SCRIPT), "--frehm-bin", str(RUST_BIN), "--output-dir", str(existing_file)],
        cwd=str(tmp_path),
        env=os.environ.copy(),
        capture_output=True,
        text=True,
    )
    assert res_file_col.returncode != 0
    assert "FREHM_PREVIEW_E_OUTPUT_EXISTS" in res_file_col.stderr
    assert _sha256_file(existing_file) == exp_sha

    # 4) Symlink passed as --output-dir -> blocked
    real_dir = tmp_path / "real_empty"
    real_dir.mkdir()
    sym_dir = tmp_path / "symlink_out"
    sym_dir.symlink_to(real_dir)
    res_sym_col = subprocess.run(
        ["/bin/sh", str(PREVIEW_SCRIPT), "--frehm-bin", str(RUST_BIN), "--output-dir", str(sym_dir)],
        cwd=str(tmp_path),
        env=os.environ.copy(),
        capture_output=True,
        text=True,
    )
    assert res_sym_col.returncode != 0
    assert "FREHM_PREVIEW_E_OUTPUT_EXISTS" in res_sym_col.stderr


def test_followup10_local_dockerfile_static_contract() -> None:
    """Static verification of the local-build-only Dockerfile (NO docker daemon invoked)."""
    df_path = REPO_ROOT / "Dockerfile"
    assert df_path.is_file(), f"Missing {df_path}"
    text = df_path.read_text(encoding="utf-8")
    assert "FROM rust:1.92.0-slim-trixie AS build" in text
    assert "FROM debian:trixie-slim" in text
    assert "cargo build --release --locked --offline --workspace" in text
    assert "COPY --from=build /build/target/release/frehm /usr/local/bin/frehm" in text
    assert "COPY scripts/source_preview.sh" in text
    assert "COPY examples/edit_my_video.sh" in text
    assert "USER 65534:65534" in text
    assert 'ENTRYPOINT ["/usr/local/bin/frehm"]' in text
    # Final runtime stage must not install git, python, or rust
    final_stage = text.split("FROM debian:trixie-slim", 1)[1]
    for forbidden in ("python3", "git ", "cargo", "rustc", "COPY rust/"):
        assert forbidden not in final_stage, f"Forbidden runtime stage entry: {forbidden!r}"

    # Verify README and KO/EN quickstarts all use COPYFILE_DISABLE=1 tar --format=ustar (avoiding macOS xattr/PaxHeader)
    expected_tar_cmd = (
        "COPYFILE_DISABLE=1 tar --format=ustar -cf - "
        "Dockerfile rust scripts/source_preview.sh examples/edit_my_video.sh LICENSE THIRD_PARTY_NOTICES.md"
    )
    for doc_rel in ("README.md", "docs/frehm_quickstart_ko.md", "docs/frehm_quickstart_en.md"):
        doc_text = (REPO_ROOT / doc_rel).read_text(encoding="utf-8")
        assert expected_tar_cmd in doc_text, f"Missing ustar Docker build tar command in {doc_rel}"
        assert "| docker build -t frehm-local:v0.1.0-beta.1 -" in doc_text, f"Missing docker build pipe in {doc_rel}"

    # Verify locally (without Docker) that `COPYFILE_DISABLE=1 tar --format=ustar` emits zero PaxHeader/xattr/._ entries
    env_tar = {**os.environ, "COPYFILE_DISABLE": "1"}
    tar_bytes = subprocess.check_output(
        [
            "tar",
            "--format=ustar",
            "-cf",
            "-",
            "Dockerfile",
            "LICENSE",
            "THIRD_PARTY_NOTICES.md",
            "scripts/source_preview.sh",
            "examples/edit_my_video.sh",
        ],
        cwd=str(REPO_ROOT),
        env=env_tar,
    )
    listed = subprocess.check_output(["tar", "-tf", "-"], input=tar_bytes).decode("utf-8").splitlines()
    assert {"Dockerfile", "LICENSE", "THIRD_PARTY_NOTICES.md"}.issubset(listed)
    assert b"PaxHeader" not in tar_bytes and b"com.apple.provenance" not in tar_bytes
    assert not any("PaxHeader" in entry or "/._" in entry or entry.startswith("._") for entry in listed), listed

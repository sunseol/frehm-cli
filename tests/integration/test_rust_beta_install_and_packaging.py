"""B2/B3 & Follow-up #1~#5 integration tests for Frehm public beta packaging,
normalized tarballs, ownership-protected install/uninstall, and full-state versioned rollback.

All operations are strictly confined to `tmp_path` with a Python-free, Rust-free, repo-free PATH
containing only `/usr/bin:/bin`, symlinks to `ffmpeg`/`ffprobe`, and the isolated install prefix.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(REPO_ROOT / "tests" / "unit"))

import build_beta_release as bbr  # noqa: E402
from test_public_beta_hygiene import scan_directory_hygiene  # noqa: E402

RUST_BIN = Path(os.environ.get("FREHM_RUST_BIN", str(REPO_ROOT / "rust" / "target" / "release" / "frehm")))
BUILD_SCRIPT = REPO_ROOT / "scripts" / "build_beta_release.py"
SHOWCASE_SCRIPT = REPO_ROOT / "examples" / "product_showcase" / "build_product_showcase.py"
INSTALLER_SRC = REPO_ROOT / "packaging" / "beta" / "install.sh"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _make_clean_runtime_env(tmp_path: Path, prefix: Path, *, include_ffmpeg: bool = True) -> dict[str, str]:
    media_bin = tmp_path / ("media_with_ff" if include_ffmpeg else "media_no_ff")
    media_bin.mkdir(exist_ok=True)
    # On Linux the system bin directories often include FFmpeg themselves.
    tools = ("ffmpeg", "ffprobe") if include_ffmpeg else ("sh", "dirname", "uname")
    for tool in tools:
        src = shutil.which(tool)
        assert src, f"Required host runtime tool missing: {tool}"
        dst = media_bin / tool
        if not dst.exists():
            os.symlink(src, dst)
    home = tmp_path / "isolated_home"
    home.mkdir(exist_ok=True)
    tmpd = tmp_path / "isolated_tmp"
    tmpd.mkdir(exist_ok=True)
    path_parts = [str(prefix / "bin"), str(media_bin)]
    if include_ffmpeg:
        path_parts.extend(["/usr/bin", "/bin"])
    return {
        "PATH": ":".join(path_parts),
        "HOME": str(home),
        "TMPDIR": str(tmpd),
        "LANG": "en_US.UTF-8",
    }


def _make_synthetic_valid_tarball(
    dst_dir: Path,
    *,
    tag: str,
    version_str: str,
    notices_text: str,
    real_frehm_bin: Path,
) -> tuple[Path, Path, dict[str, str]]:
    """Build a valid second-version bundle wrapping the real binary with distinct binary, manifest, and notices."""
    bundle_name = f"frehm-{tag}-test"
    stage = dst_dir / f"stage_{tag}"
    (stage / bundle_name / "bin").mkdir(parents=True)

    # Distinct executable bytes (shell wrapper delegating to real binary except --version prints distinct tag)
    wrapper = stage / bundle_name / "bin" / "frehm"
    wrapper.write_text(
        "#!/bin/sh\n"
        f"if [ \"${{1:-}}\" = \"--version\" ]; then echo 'frehm {version_str}'; exit 0; fi\n"
        f"exec \"{real_frehm_bin}\" \"$@\"\n",
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    shutil.copy2(INSTALLER_SRC, stage / bundle_name / "install.sh")
    (stage / bundle_name / "install.sh").chmod(0o755)

    manifest_obj = {
        "schema": "frehm-beta-release-manifest-v1",
        "version": version_str,
        "tag": tag,
        "binary_sha256": _sha256_file(wrapper),
    }
    manifest_path = stage / bundle_name / "BUILD_MANIFEST.json"
    manifest_path.write_text(json.dumps(manifest_obj, indent=2) + "\n", encoding="utf-8")

    notices_path = stage / bundle_name / "THIRD_PARTY_NOTICES.md"
    notices_path.write_text(notices_text, encoding="utf-8")

    tar_path = dst_dir / f"{bundle_name}.tar.gz"
    with tarfile.open(tar_path, "w:gz") as tf:
        for item in sorted((stage / bundle_name).rglob("*")):
            tf.add(item, arcname=str(item.relative_to(stage)), recursive=False)

    sums_path = dst_dir / f"SHA256SUMS_{tag}"
    sums_path.write_text(f"{_sha256_file(tar_path)}  {tar_path.name}\n", encoding="utf-8")
    expected_shas = {
        "bin": _sha256_file(wrapper),
        "manifest": _sha256_file(manifest_path),
        "notices": _sha256_file(notices_path),
    }
    return tar_path, sums_path, expected_shas


def test_followup5_sanitize_rustflags_no_orphan_dash_c() -> None:
    fn = bbr.sanitize_rustflags_remove_native_cpu
    assert fn("-C target-cpu=native") == ""
    assert fn("-Ctarget-cpu=native") == ""
    assert fn("--codegen target-cpu=native") == ""
    assert fn("--codegen=target-cpu=native") == ""
    assert fn("-C target-cpu=native -C opt-level=3") == "-C opt-level=3"
    assert fn("-C lto=fat -C target-cpu=native -C debuginfo=0") == "-C lto=fat -C debuginfo=0"
    assert fn("-C opt-level=3") == "-C opt-level=3"


@pytest.mark.skipif(not RUST_BIN.is_file(), reason="Rust release binary not built")
def test_followup3_5_release_and_showcase_tarball_dedup_headers_and_cleanliness(tmp_path: Path) -> None:
    showcase_dir = tmp_path / "showcase_src"
    subprocess.run(
        [sys.executable, str(SHOWCASE_SCRIPT), "--frehm-bin", str(RUST_BIN), "--output-dir", str(showcase_dir)],
        check=True,
        capture_output=True,
        text=True,
        timeout=180,
    )
    # Create an explicit stray lock file and cache file to ensure packager excludes both
    (showcase_dir / ".project.json.lock").write_text("lock", encoding="utf-8")
    (showcase_dir / "cache").mkdir(exist_ok=True)
    (showcase_dir / "cache" / "chunk_dummy.mp4").write_bytes(b"cache")

    rel_dir = tmp_path / "release_out"
    res_pkg = subprocess.run(
        [
            sys.executable,
            str(BUILD_SCRIPT),
            "--prebuilt-bin",
            str(RUST_BIN),
            "--showcase-dir",
            str(showcase_dir),
            "--out-dir",
            str(rel_dir),
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
    )
    manifest = json.loads(res_pkg.stdout)
    assert manifest["version"] == "0.1.0-beta.1"
    assert manifest["tag"] == "v0.1.0-beta.1"
    # Honest provenance: --prebuilt-bin MUST NOT falsely assert portable_rustflags_verified=True
    assert manifest["build_mode"] == "prebuilt_unverified"
    assert manifest["portable_rustflags_verified"] is False
    if (REPO_ROOT / ".git").exists():
        assert manifest["git_verified"] is True
        assert len(manifest["git_commit"]) == 40
    else:
        assert manifest["git_verified"] is False
        assert manifest["git_commit"] == "unverified_source_snapshot"

    rel_tar = rel_dir / manifest["tarball_name"]
    show_tar = rel_dir / f"frehm-{manifest['tag']}-product-showcase.tar.gz"
    assert rel_tar.is_file() and show_tar.is_file()

    for label, tp in (("release", rel_tar), ("showcase", show_tar)):
        with tarfile.open(tp, "r:gz") as tf:
            members = tf.getmembers()
            names = [m.name for m in members]
            assert len(names) == len(set(names)), f"{label} tarball has duplicate entries: {names}"
            for m in members:
                assert m.uid == 0 and m.gid == 0, f"{label} non-zero uid/gid on {m.name}: {m.uid}/{m.gid}"
                assert m.uname == "" and m.gname == "", f"{label} leaked uname/gname on {m.name}: {m.uname}/{m.gname}"
                parts = Path(m.name).parts
                assert "cache" not in parts and ".frehm_cache" not in parts and ".omx" not in parts, m.name
                assert not m.name.endswith(".lock"), f"{label} leaked lock file: {m.name}"
                assert ".DS_Store" not in parts, m.name

            if label == "release":
                assert sum(1 for n in names if n.endswith("/bin/frehm")) == 1
                assert any(n.endswith("/THIRD_PARTY_NOTICES.md") for n in names)
                assert any(n.endswith("/BUILD_MANIFEST.json") for n in names)
            else:
                assert any(n.endswith("/project.json") for n in names)
                assert any(n.endswith("/before_39000.mp4") for n in names)
                assert any(n.endswith("/after_29000.mp4") for n in names)
                assert any(n.endswith("/THIRD_PARTY_NOTICES.md") for n in names)

        # Extract and verify zero personal paths/UUIDs/secrets in all text files
        ext_dir = tmp_path / f"extracted_{label}"
        ext_dir.mkdir()
        with tarfile.open(tp, "r:gz") as tf:
            tf.extractall(ext_dir)
        hyg = scan_directory_hygiene(ext_dir)
        assert not hyg["path_and_id_hits"], f"{label} archive leaked paths/UUIDs: {hyg['path_and_id_hits']}"
        assert not hyg["secret_hits"], f"{label} archive leaked secrets: {hyg['secret_hits']}"
        assert not hyg["lock_hits"], f"{label} archive leaked lock files: {hyg['lock_hits']}"


@pytest.mark.skipif(not RUST_BIN.is_file(), reason="Rust release binary not built")
def test_followup1_2_ownership_protection_and_two_version_full_rollback(tmp_path: Path) -> None:
    expected_os = platform.system()
    expected_arch = platform.machine()

    # Prepare two distinct valid packages: vA (real release tarball) and vB (distinct manifest, notices, wrapper)
    rel_a_dir = tmp_path / "rel_a"
    res_a = subprocess.run(
        [sys.executable, str(BUILD_SCRIPT), "--prebuilt-bin", str(RUST_BIN), "--out-dir", str(rel_a_dir)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=True,
    )
    man_a = json.loads(res_a.stdout)
    tar_a = rel_a_dir / man_a["tarball_name"]
    sums_a = rel_a_dir / "SHA256SUMS"
    installer = rel_a_dir / "install.sh"

    rel_b_dir = tmp_path / "rel_b"
    rel_b_dir.mkdir()
    tar_b, sums_b, shas_b = _make_synthetic_valid_tarball(
        rel_b_dir,
        tag="v0.1.0-beta.2",
        version_str="0.1.0-beta.2",
        notices_text="# Notices for beta.2\nDistinct notice content for rollback verification.\n",
        real_frehm_bin=RUST_BIN,
    )

    # --- Finding #1A: Unrelated foreign THIRD_PARTY_NOTICES.md in empty prefix MUST NOT be deleted by --uninstall ---
    foreign_prefix = tmp_path / "foreign_prefix"
    foreign_prefix.mkdir()
    foreign_notices = foreign_prefix / "THIRD_PARTY_NOTICES.md"
    foreign_notices.write_text("Other project's third-party notices\n", encoding="utf-8")
    foreign_sha = _sha256_file(foreign_notices)
    env_foreign = _make_clean_runtime_env(tmp_path, foreign_prefix, include_ffmpeg=True)

    r_un_foreign = subprocess.run(
        [str(installer), "--prefix", str(foreign_prefix), "--uninstall"],
        cwd=str(tmp_path),
        env=env_foreign,
        capture_output=True,
        text=True,
    )
    assert r_un_foreign.returncode != 0
    assert "FREHM_INSTALL_E_NOT_INSTALLED" in r_un_foreign.stderr
    assert foreign_notices.is_file() and _sha256_file(foreign_notices) == foreign_sha

    # --- Finding #1B: Fresh install MUST refuse to overwrite foreign THIRD_PARTY_NOTICES.md ---
    r_inst_foreign = subprocess.run(
        [
            str(installer), "--prefix", str(foreign_prefix),
            "--tarball", str(tar_a), "--checksums", str(sums_a),
            "--expected-os", expected_os, "--expected-arch", expected_arch,
        ],
        cwd=str(tmp_path),
        env=env_foreign,
        capture_output=True,
        text=True,
    )
    assert r_inst_foreign.returncode != 0
    assert "FREHM_INSTALL_E_FOREIGN_FILE_CONFLICT" in r_inst_foreign.stderr
    assert _sha256_file(foreign_notices) == foreign_sha
    assert not (foreign_prefix / "bin" / "frehm").exists()

    # --- Finding #1C: Directory/file/symlink collisions & unsafe prefix refused safely ---
    dir_collide = tmp_path / "dir_collide"
    (dir_collide / "THIRD_PARTY_NOTICES.md").mkdir(parents=True)
    r_dir_col = subprocess.run(
        [
            str(installer), "--prefix", str(dir_collide),
            "--tarball", str(tar_a), "--checksums", str(sums_a),
            "--expected-os", expected_os, "--expected-arch", expected_arch,
        ],
        cwd=str(tmp_path),
        env=_make_clean_runtime_env(tmp_path, dir_collide),
        capture_output=True,
        text=True,
    )
    assert r_dir_col.returncode != 0
    assert (dir_collide / "THIRD_PARTY_NOTICES.md").is_dir()

    sym_prefix = tmp_path / "sym_prefix"
    sym_target = tmp_path / "sym_target"
    sym_target.mkdir()
    os.symlink(sym_target, sym_prefix)
    r_sym = subprocess.run(
        [
            str(installer), "--prefix", str(sym_prefix),
            "--tarball", str(tar_a), "--checksums", str(sums_a),
            "--expected-os", expected_os, "--expected-arch", expected_arch,
        ],
        cwd=str(tmp_path),
        env=_make_clean_runtime_env(tmp_path, sym_prefix),
        capture_output=True,
        text=True,
    )
    assert r_sym.returncode != 0
    assert "FREHM_INSTALL_E_UNSAFE_PREFIX" in r_sym.stderr

    # --- Finding #2: Full two-version lifecycle (install A -> upgrade B -> failed upgrade -> user-mod guard -> rollback A -> reinstall B -> uninstall -> re-uninstall) ---
    prefix = tmp_path / "managed_prefix"
    prefix.mkdir()
    unrelated_user_file = prefix / "my_notes.txt"
    unrelated_user_file.write_text("keep my notes\n", encoding="utf-8")
    clean_env = _make_clean_runtime_env(tmp_path, prefix, include_ffmpeg=True)

    # 1) Install vA
    r_a = subprocess.run(
        [
            str(installer), "--prefix", str(prefix),
            "--tarball", str(tar_a), "--checksums", str(sums_a),
            "--expected-os", expected_os, "--expected-arch", expected_arch,
        ],
        cwd=str(tmp_path),
        env=clean_env,
        capture_output=True,
        text=True,
    )
    assert r_a.returncode == 0, f"{r_a.stdout}\n{r_a.stderr}"
    shas_a = {
        "bin": _sha256_file(prefix / "bin" / "frehm"),
        "manifest": _sha256_file(prefix / "INSTALL_MANIFEST.json"),
        "notices": _sha256_file(prefix / "THIRD_PARTY_NOTICES.md"),
    }
    assert shas_a["bin"] == man_a["binary_sha256"]
    assert subprocess.run(["frehm", "--version"], cwd=str(tmp_path), env=clean_env, capture_output=True, text=True, check=True).stdout.strip() == "frehm 0.1.0-beta.1"

    # 2) Upgrade to vB (same second -> monotonic snapshot ordering must work)
    r_b = subprocess.run(
        [
            str(installer), "--prefix", str(prefix),
            "--tarball", str(tar_b), "--checksums", str(sums_b),
            "--expected-os", expected_os, "--expected-arch", expected_arch,
        ],
        cwd=str(tmp_path),
        env=clean_env,
        capture_output=True,
        text=True,
    )
    assert r_b.returncode == 0, f"{r_b.stdout}\n{r_b.stderr}"
    assert _sha256_file(prefix / "bin" / "frehm") == shas_b["bin"]
    assert _sha256_file(prefix / "INSTALL_MANIFEST.json") == shas_b["manifest"]
    assert _sha256_file(prefix / "THIRD_PARTY_NOTICES.md") == shas_b["notices"]
    assert shas_a["manifest"] != shas_b["manifest"] and shas_a["notices"] != shas_b["notices"]
    assert subprocess.run(["frehm", "--version"], cwd=str(tmp_path), env=clean_env, capture_output=True, text=True, check=True).stdout.strip() == "frehm 0.1.0-beta.2"

    # 3) Failed upgrade attempts (bad checksum, wrong arch, missing FFmpeg) MUST leave vB 100% untouched
    bad_tar = tmp_path / "corrupt.tar.gz"
    bad_tar.write_bytes(b"corrupted")
    bad_sums = tmp_path / "BAD_SHA256SUMS"
    bad_sums.write_text(f"{'0' * 64}  {bad_tar.name}\n", encoding="utf-8")
    r_bad_cs = subprocess.run(
        [str(installer), "--prefix", str(prefix), "--tarball", str(bad_tar), "--checksums", str(bad_sums),
         "--expected-os", expected_os, "--expected-arch", expected_arch],
        cwd=str(tmp_path), env=clean_env, capture_output=True, text=True,
    )
    assert r_bad_cs.returncode != 0 and "FREHM_INSTALL_E_CHECKSUM_MISMATCH" in r_bad_cs.stderr

    wrong_arch_env = dict(clean_env, FREHM_INSTALL_OVERRIDE_ARCH="wrong_arch_xyz")
    r_bad_arch = subprocess.run(
        [str(installer), "--prefix", str(prefix), "--tarball", str(tar_a), "--checksums", str(sums_a),
         "--expected-os", expected_os, "--expected-arch", expected_arch],
        cwd=str(tmp_path), env=wrong_arch_env, capture_output=True, text=True,
    )
    assert r_bad_arch.returncode != 0 and "FREHM_INSTALL_E_ARCH_MISMATCH" in r_bad_arch.stderr

    no_ff_env = _make_clean_runtime_env(tmp_path, prefix, include_ffmpeg=False)
    assert shutil.which("ffmpeg", path=no_ff_env["PATH"]) is None
    r_no_ff = subprocess.run(
        [str(installer), "--prefix", str(prefix), "--tarball", str(tar_a), "--checksums", str(sums_a),
         "--expected-os", expected_os, "--expected-arch", expected_arch],
        cwd=str(tmp_path), env=no_ff_env, capture_output=True, text=True,
    )
    assert r_no_ff.returncode != 0 and "FREHM_INSTALL_E_RUNTIME_MISSING" in r_no_ff.stderr

    # Verify vB state completely untouched after all 3 failures
    assert _sha256_file(prefix / "bin" / "frehm") == shas_b["bin"]
    assert _sha256_file(prefix / "INSTALL_MANIFEST.json") == shas_b["manifest"]
    assert _sha256_file(prefix / "THIRD_PARTY_NOTICES.md") == shas_b["notices"]

    # 4) User-modified managed file protection: edit THIRD_PARTY_NOTICES.md -> uninstall & rollback must refuse!
    notices_orig_b = (prefix / "THIRD_PARTY_NOTICES.md").read_bytes()
    (prefix / "THIRD_PARTY_NOTICES.md").write_text("USER EDITED NOTICES\n", encoding="utf-8")
    r_un_mod = subprocess.run(
        [str(installer), "--prefix", str(prefix), "--uninstall"],
        cwd=str(tmp_path), env=clean_env, capture_output=True, text=True,
    )
    assert r_un_mod.returncode != 0 and "FREHM_INSTALL_E_MODIFIED_FILE" in r_un_mod.stderr
    assert (prefix / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8") == "USER EDITED NOTICES\n"
    assert (prefix / "bin" / "frehm").is_file()
    # Restore unmodified vB notice to continue rollback test
    (prefix / "THIRD_PARTY_NOTICES.md").write_bytes(notices_orig_b)

    # 5) Rollback latest -> MUST restore bin/frehm, INSTALL_MANIFEST.json, AND THIRD_PARTY_NOTICES.md to vA!
    r_rb = subprocess.run(
        [str(installer), "--prefix", str(prefix), "--rollback-latest"],
        cwd=str(tmp_path), env=clean_env, capture_output=True, text=True,
    )
    assert r_rb.returncode == 0, f"{r_rb.stdout}\n{r_rb.stderr}"
    assert _sha256_file(prefix / "bin" / "frehm") == shas_a["bin"]
    assert _sha256_file(prefix / "INSTALL_MANIFEST.json") == shas_a["manifest"]
    assert _sha256_file(prefix / "THIRD_PARTY_NOTICES.md") == shas_a["notices"]
    assert subprocess.run(["frehm", "--version"], cwd=str(tmp_path), env=clean_env, capture_output=True, text=True, check=True).stdout.strip() == "frehm 0.1.0-beta.1"

    # 6) Re-install vB cleanly after rollback
    r_reinst = subprocess.run(
        [
            str(installer), "--prefix", str(prefix),
            "--tarball", str(tar_b), "--checksums", str(sums_b),
            "--expected-os", expected_os, "--expected-arch", expected_arch,
        ],
        cwd=str(tmp_path), env=clean_env, capture_output=True, text=True,
    )
    assert r_reinst.returncode == 0, f"{r_reinst.stdout}\n{r_reinst.stderr}"
    assert _sha256_file(prefix / "bin" / "frehm") == shas_b["bin"]
    assert _sha256_file(prefix / "INSTALL_MANIFEST.json") == shas_b["manifest"]
    assert _sha256_file(prefix / "THIRD_PARTY_NOTICES.md") == shas_b["notices"]

    # 7) Uninstall removes ONLY Frehm-managed files, preserves unrelated_user_file; re-run is idempotent
    r_un1 = subprocess.run(
        [str(installer), "--prefix", str(prefix), "--uninstall"],
        cwd=str(tmp_path), env=clean_env, capture_output=True, text=True,
    )
    assert r_un1.returncode == 0, f"{r_un1.stdout}\n{r_un1.stderr}"
    assert not (prefix / "bin" / "frehm").exists()
    assert not (prefix / "INSTALL_MANIFEST.json").exists()
    assert not (prefix / "THIRD_PARTY_NOTICES.md").exists()
    assert not (prefix / ".frehm_install_state").exists()
    assert unrelated_user_file.is_file() and unrelated_user_file.read_text(encoding="utf-8") == "keep my notes\n"

    # Re-running uninstall on clean prefix succeeds cleanly without touching unrelated files
    r_un2 = subprocess.run(
        [str(installer), "--prefix", str(prefix), "--uninstall"],
        cwd=str(tmp_path), env=clean_env, capture_output=True, text=True,
    )
    assert r_un2.returncode == 0
    assert unrelated_user_file.is_file()


def _make_license_source(tmp_path: Path, name: str, license_content: bytes | None) -> Path:
    copy_root = tmp_path / name
    for rel in (
        "rust/Cargo.lock",
        "rust/crates/frehm-core/Cargo.toml",
        "rust/crates/frehm-cli/Cargo.toml",
        "packaging/beta/install.sh",
        "THIRD_PARTY_NOTICES.md",
        "examples/edit_my_video.sh",
        "examples/product_showcase/build_product_showcase.py",
        "scripts/build_beta_release.py",
        "scripts/verify_beta_candidate_bundle.py",
    ):
        src = REPO_ROOT / rel
        dst = copy_root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
    if license_content is not None:
        (copy_root / "LICENSE").write_bytes(license_content)
    return copy_root


@pytest.mark.skipif(not RUST_BIN.is_file(), reason="Rust release binary not built")
def test_followup4_license_propagation_empty_guard_and_verifier_enforcement(tmp_path: Path) -> None:
    """Verify root LICENSE handling strictly on temporary source copies:
    1. Missing LICENSE -> root_license_present=False; verifier fails with --require-license.
    2. Whitespace-only empty LICENSE -> treated as invalid/absent (root_license_present=False);
       not copied into tarballs; verifier fails with --require-license.
    3. Non-empty fake LICENSE -> copied byte-for-byte into BOTH binary & showcase tarballs,
       recorded with SHA-256 & non-approval status in BUILD_MANIFEST.json; verifier passes with
       --require-license --source-root, and fails if LICENSE is removed or tampered in either tarball.
    4. Installer manages LICENSE safely when present and protects foreign/modified LICENSE.
    """
    verifier_script = REPO_ROOT / "scripts" / "verify_beta_candidate_bundle.py"

    # 1) Empty / whitespace-only LICENSE must NOT be accepted as present
    empty_src = _make_license_source(tmp_path, "src_empty_lic", b"   \n\t\n")
    empty_out = tmp_path / "out_empty_lic"
    r_empty = subprocess.run(
        [
            sys.executable,
            str(empty_src / "scripts" / "build_beta_release.py"),
            "--prebuilt-bin", str(RUST_BIN),
            "--include-showcase",
            "--out-dir", str(empty_out),
        ],
        cwd=str(empty_src),
        capture_output=True,
        text=True,
        check=True,
        timeout=180,
    )
    m_empty = json.loads(r_empty.stdout)
    assert m_empty["root_license_present"] is False
    assert m_empty["root_license_sha256"] is None
    assert m_empty["license_status"] == "INVALID_EMPTY_LICENSE_FILE"
    for tn in (m_empty["tarball_name"], m_empty["showcase_tarball_name"]):
        with tarfile.open(empty_out / tn, "r:gz") as tf:
            assert not any(n.endswith("/LICENSE") for n in tf.getnames())
    # Verifier with --require-license must reject
    v_empty = subprocess.run(
        [
            sys.executable, str(verifier_script),
            "--release-dir", str(empty_out),
            "--allow-prebuilt",
            "--require-license",
        ],
        capture_output=True, text=True,
    )
    assert v_empty.returncode == 1

    # 2) Non-empty test LICENSE in temporary copy -> byte-exact propagation into BOTH tarballs
    fake_license = b"TEST-ONLY PLACEHOLDER LICENSE TEXT (NOT AN ACTUAL LICENSE GRANT)\nLine 2.\n"
    fake_lic_sha = hashlib.sha256(fake_license).hexdigest()
    lic_src = _make_license_source(tmp_path, "src_with_lic", fake_license)
    lic_out = tmp_path / "out_with_lic"
    r_lic = subprocess.run(
        [
            sys.executable,
            str(lic_src / "scripts" / "build_beta_release.py"),
            "--prebuilt-bin", str(RUST_BIN),
            "--include-showcase",
            "--out-dir", str(lic_out),
        ],
        cwd=str(lic_src),
        capture_output=True,
        text=True,
        check=True,
        timeout=180,
    )
    m_lic = json.loads(r_lic.stdout)
    assert m_lic["root_license_present"] is True
    assert m_lic["root_license_sha256"] == fake_lic_sha
    assert m_lic["license_status"] == "file_present_owner_review_required"

    for label, tn in (("binary", m_lic["tarball_name"]), ("showcase", m_lic["showcase_tarball_name"])):
        with tarfile.open(lic_out / tn, "r:gz") as tf:
            lic_members = [x for x in tf.getmembers() if x.name.endswith("/LICENSE")]
            assert len(lic_members) == 1, f"{label} tarball missing LICENSE"
            fobj = tf.extractfile(lic_members[0])
            assert fobj is not None and fobj.read() == fake_license, f"{label} tarball LICENSE bytes mismatch"

    # Verifier passes with --require-license --source-root <lic_src>
    v_ok = subprocess.run(
        [
            sys.executable, str(verifier_script),
            "--release-dir", str(lic_out),
            "--allow-prebuilt",
            "--require-license",
            "--source-root", str(lic_src),
        ],
        capture_output=True, text=True,
    )
    assert v_ok.returncode == 0, v_ok.stdout + v_ok.stderr

    # Negative check: strip LICENSE from a temp copy of showcase tarball and update SHA256SUMS -> verifier MUST STILL FAIL!
    tampered_dir = tmp_path / "tampered_missing_lic"
    shutil.copytree(lic_out, tampered_dir)
    orig_show = lic_out / m_lic["showcase_tarball_name"]
    tamp_show = tampered_dir / m_lic["showcase_tarball_name"]
    with tarfile.open(orig_show, "r:gz") as src_tf, tarfile.open(tamp_show, "w:gz") as dst_tf:
        for m in src_tf.getmembers():
            if m.name.endswith("/LICENSE"):
                continue
            dst_tf.addfile(m, src_tf.extractfile(m) if m.isfile() else None)
    # Recompute SHA256SUMS in tampered dir so ONLY the missing LICENSE inside tarball is tested
    sums_lines = []
    for line in (tampered_dir / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        _, fname = line.split(None, 1)
        sums_lines.append(f"{_sha256_file(tampered_dir / fname)}  {fname}")
    (tampered_dir / "SHA256SUMS").write_text("\n".join(sums_lines) + "\n", encoding="utf-8")

    v_miss = subprocess.run(
        [
            sys.executable, str(verifier_script),
            "--release-dir", str(tampered_dir),
            "--allow-prebuilt",
            "--require-license",
        ],
        capture_output=True, text=True,
    )
    assert v_miss.returncode == 1
    assert "LICENSE" in v_miss.stdout

    # 3) Installer manages LICENSE cleanly on install/uninstall and refuses foreign LICENSE collision
    pref = tmp_path / "lic_install_prefix"
    env = _make_clean_runtime_env(tmp_path, pref, include_ffmpeg=True)
    r_i = subprocess.run(
        [
            "/bin/sh", str(lic_out / "install.sh"),
            "--prefix", str(pref),
            "--tarball", str(lic_out / m_lic["tarball_name"]),
            "--checksums", str(lic_out / "SHA256SUMS"),
            "--expected-os", platform.system(),
            "--expected-arch", platform.machine(),
        ],
        cwd=str(tmp_path), env=env, capture_output=True, text=True,
    )
    assert r_i.returncode == 0, r_i.stderr
    assert (pref / "LICENSE").read_bytes() == fake_license
    r_u = subprocess.run(
        ["/bin/sh", str(lic_out / "install.sh"), "--prefix", str(pref), "--uninstall"],
        cwd=str(tmp_path), env=env, capture_output=True, text=True,
    )
    assert r_u.returncode == 0, r_u.stderr
    assert not (pref / "LICENSE").exists()

    # Foreign LICENSE in empty prefix MUST NOT be deleted by --uninstall or overwritten by fresh install
    fpref = tmp_path / "foreign_lic_prefix"
    fpref.mkdir()
    (fpref / "LICENSE").write_bytes(b"FOREIGN PROJECT LICENSE\n")
    r_fu = subprocess.run(
        ["/bin/sh", str(lic_out / "install.sh"), "--prefix", str(fpref), "--uninstall"],
        cwd=str(tmp_path), env=_make_clean_runtime_env(tmp_path, fpref), capture_output=True, text=True,
    )
    assert r_fu.returncode != 0 and (fpref / "LICENSE").read_bytes() == b"FOREIGN PROJECT LICENSE\n"
    r_fi = subprocess.run(
        [
            "/bin/sh", str(lic_out / "install.sh"),
            "--prefix", str(fpref),
            "--tarball", str(lic_out / m_lic["tarball_name"]),
            "--checksums", str(lic_out / "SHA256SUMS"),
            "--expected-os", platform.system(),
            "--expected-arch", platform.machine(),
        ],
        cwd=str(tmp_path), env=_make_clean_runtime_env(tmp_path, fpref), capture_output=True, text=True,
    )
    assert r_fi.returncode != 0 and "FREHM_INSTALL_E_FOREIGN_FILE_CONFLICT" in r_fi.stderr
    assert (fpref / "LICENSE").read_bytes() == b"FOREIGN PROJECT LICENSE\n"


@pytest.mark.skipif(not RUST_BIN.is_file(), reason="Rust release binary not built")
def test_followup5_ci_report_three_way_truthfulness_and_workflow_guards(tmp_path: Path) -> None:
    """Verify Follow-up 5 defects:
    1. Omitting `--ci-report` MUST set `three_way_hash_match=False` (never True without CI report!),
       and `--require-ci-report` MUST fail when `--ci-report` is absent.
    2. Strict CI report validation rejects:
       - mismatched binary SHA-256
       - gate_passed=False or non-boolean truthy values ("true", 1)
       - violation_count != 0 or non-int falsy values (False, "0")
       - skipped static_ok / pytest_ok
    3. Valid matching CI report passes with `three_way_hash_match=True`.
    """
    verifier_script = REPO_ROOT / "scripts" / "verify_beta_candidate_bundle.py"

    # Build a clean local bundle via --prebuilt-bin + --include-showcase
    rel_dir = tmp_path / "rel"
    pkg_res = subprocess.run(
        [
            sys.executable, str(BUILD_SCRIPT),
            "--prebuilt-bin", str(RUST_BIN),
            "--include-showcase",
            "--out-dir", str(rel_dir),
        ],
        cwd=str(REPO_ROOT), capture_output=True, text=True, check=True, timeout=180,
    )
    manifest = json.loads(pkg_res.stdout)
    bin_sha = manifest["binary_sha256"]

    # 1a) Without --ci-report: two_way_package_hash_match=True, three_way_hash_match MUST be False!
    r_no_ci = subprocess.run(
        [sys.executable, str(verifier_script), "--release-dir", str(rel_dir), "--allow-prebuilt"],
        capture_output=True, text=True,
    )
    assert r_no_ci.returncode == 0, r_no_ci.stdout
    v_no_ci = json.loads(r_no_ci.stdout)
    assert v_no_ci["two_way_package_hash_match"] is True
    assert v_no_ci["three_way_hash_match"] is False
    assert v_no_ci["package_and_ci_binding_ok"] is False
    assert "full_beta_release_verified" not in v_no_ci
    assert v_no_ci["ci_report_binary_sha256"] is None
    assert v_no_ci["ci_gate_passed"] is None

    # 1b) With --require-ci-report and NO --ci-report: MUST fail (rc=1)
    r_req_miss = subprocess.run(
        [sys.executable, str(verifier_script), "--release-dir", str(rel_dir), "--allow-prebuilt", "--require-ci-report"],
        capture_output=True, text=True,
    )
    assert r_req_miss.returncode == 1
    assert json.loads(r_req_miss.stdout)["three_way_hash_match"] is False

    # 2) Negative CI report payloads (synthetic negative inputs to test validator rejection)
    def run_with_ci_payload(name: str, payload: dict) -> subprocess.CompletedProcess[str]:
        p = tmp_path / f"{name}.json"
        p.write_text(json.dumps(payload), encoding="utf-8")
        return subprocess.run(
            [
                sys.executable, str(verifier_script),
                "--release-dir", str(rel_dir),
                "--ci-report", str(p),
                "--require-ci-report",
                "--allow-prebuilt",
            ],
            capture_output=True, text=True,
        )

    good_ci = {
        "rust_binary_sha256": bin_sha,
        "gate_passed": True,
        "violation_count": 0,
        "metrics": {"static_ok": True, "pytest_ok": True},
        "release_candidate_binding": {
            "schema": "frehm-ci-release-binding-v1",
            "mode": "release_candidate",
            "checkout_git_commit": manifest["git_commit"],
            "target_git_commit": manifest["git_commit"],
            "release_tag": manifest["tag"],
            "release_target": manifest["target"],
            "sha256sums_file_sha256": _sha256_file(rel_dir / "SHA256SUMS"),
            "manifest_sha256": _sha256_file(rel_dir / "BUILD_MANIFEST.json"),
            "tarball_sha256": _sha256_file(rel_dir / manifest["tarball_name"]),
            "showcase_tarball_sha256": _sha256_file(rel_dir / manifest["showcase_tarball_name"]),
            "installer_sha256": _sha256_file(rel_dir / "install.sh"),
            "binary_sha256": bin_sha,
            "checks_skipped": False,
            "cargo_checks_ran": True,
            "pytest_ran": True,
            "git_verified": True,
            "toctou_start_end_intact": True,
        },
    }
    bad_cases = [
        ("mismatch_hash", {**good_ci, "rust_binary_sha256": "0" * 64}),
        ("gate_false", {**good_ci, "gate_passed": False}),
        ("gate_string_true", {**good_ci, "gate_passed": "true"}),
        ("gate_int_one", {**good_ci, "gate_passed": 1}),
        ("violations_nonzero", {**good_ci, "violation_count": 1}),
        ("violations_bool_false", {**good_ci, "violation_count": False}),
        ("violations_str_zero", {**good_ci, "violation_count": "0"}),
        ("static_skipped", {**good_ci, "metrics": {"static_ok": False, "pytest_ok": True}}),
        ("pytest_skipped", {**good_ci, "metrics": {"static_ok": True, "pytest_ok": False}}),
    ]
    for case_name, bad_payload in bad_cases:
        res_bad = run_with_ci_payload(case_name, bad_payload)
        assert res_bad.returncode == 1, f"Case {case_name} unexpectedly passed: {res_bad.stdout}"

    # 3) Matching valid CI report passes with three_way_hash_match=True
    res_good = run_with_ci_payload("valid_matching", good_ci)
    assert res_good.returncode == 0, res_good.stdout
    v_good = json.loads(res_good.stdout)
    assert v_good["ok"] is True
    assert v_good["two_way_package_hash_match"] is True
    assert v_good["three_way_hash_match"] is True
    assert v_good["candidate_package_bound"] is True
    assert v_good["package_and_ci_binding_ok"] is True
    assert "full_beta_release_verified" not in v_good
    assert v_good["ci_gate_passed"] is True


def test_manual_release_workflow_guards() -> None:
    wf_path = REPO_ROOT / ".github" / "workflows" / "beta_release_draft.yml"
    wf_text = wf_path.read_text(encoding="utf-8")
    assert "macos-14" not in wf_text, "Retired macos-14 runner still referenced!"
    assert "runs-on: macos-15" in wf_text
    assert "run_rust_ci_gate.py" in wf_text
    assert "--release-dir" in wf_text
    assert "--require-ci-report" in wf_text
    assert "--check-git-archive" in wf_text
    assert "--require-license" in wf_text
    assert "rust_ci_gate_report.json" in wf_text
    events = wf_text.split("\non:\n", 1)[1].split("\npermissions:", 1)[0].splitlines()
    assert [line.strip() for line in events if line.startswith("  ") and not line.startswith("   ")] == ["workflow_dispatch:"]
    private_draft = (
        "if: inputs.publish && github.event.repository.private == true && "
        "github.ref == format('refs/heads/{0}', github.event.repository.default_branch)"
    )
    build, publish = wf_text.split("\n  publish-draft-release:", 1)
    upload_steps = [step for step in build.split("\n      - name:") if "uses: actions/upload-artifact@" in step]
    assert len(upload_steps) == 1
    upload = upload_steps[0]
    assert private_draft in upload and "retention-days: 1" in upload
    assert "internal-ci" not in upload and ".log" not in upload
    assert "--require-license" in build and "--require-license" in publish
    assert private_draft in publish and "environment: release-approval" in publish
    assert '--verify-tag' in publish and '--draft' in publish and '--prerelease' in publish
    assert 'test "$tag_commit" = "$VERIFIED_COMMIT"' in publish
    # Ensure no raw `${{ inputs.release_tag }}` inside bash `run:` lines
    in_run = False
    run_indent = 0
    for lineno, line in enumerate(wf_text.splitlines(), start=1):
        stripped = line.lstrip()
        indent = len(line) - len(stripped)
        if stripped.startswith("run:"):
            in_run = True
            run_indent = indent
            assert "${{ inputs." not in stripped, f"Unsafe input interpolation on run line {lineno}"
            continue
        if in_run:
            if stripped and indent <= run_indent:
                in_run = False
            else:
                assert "${{ inputs." not in line, f"Unsafe input interpolation inside run block at line {lineno}: {line}"


@pytest.mark.skipif(not RUST_BIN.is_file(), reason="Rust release binary not built")
def test_followup6_cross_candidate_ci_mixing_duplicate_sums_and_release_mode_guards(tmp_path: Path) -> None:
    """Follow-up 6 regression test:
    1. Legacy CI report without `release_candidate_binding` (e.g., same binary SHA from RC3 mixed
       with RC4 release_files) MUST FAIL verification (`--require-ci-report`).
    2. Bound CI report from commit A or different `SHA256SUMS` bytes (same binary SHA, different
       install.sh / showcase / manifest) MUST FAIL verification.
    3. Bound CI report with `checks_skipped=True` or `toctou_start_end_intact=False` MUST FAIL.
    4. Duplicate entries in `SHA256SUMS` or unexpected stray files in `release_dir` MUST FAIL.
    5. `run_rust_ci_gate.py --release-dir` refuses `--skip-tests` and `--skip-cargo-checks`.
    6. Matching bound CI report for exact `release_dir` passes with `candidate_package_bound=True`
       and `three_way_hash_match=True`.
    """
    verifier_script = REPO_ROOT / "scripts" / "verify_beta_candidate_bundle.py"
    ci_gate_script = REPO_ROOT / "scripts" / "run_rust_ci_gate.py"

    rel_dir = tmp_path / "rel_rc"
    pkg_res = subprocess.run(
        [
            sys.executable, str(BUILD_SCRIPT),
            "--prebuilt-bin", str(RUST_BIN),
            "--include-showcase",
            "--out-dir", str(rel_dir),
        ],
        cwd=str(REPO_ROOT), capture_output=True, text=True, check=True, timeout=180,
    )
    manifest = json.loads(pkg_res.stdout)
    bin_sha = manifest["binary_sha256"]
    commit_sha = manifest["git_commit"]
    sums_sha = _sha256_file(rel_dir / "SHA256SUMS")
    man_sha = _sha256_file(rel_dir / "BUILD_MANIFEST.json")
    tar_sha = _sha256_file(rel_dir / manifest["tarball_name"])
    show_sha = _sha256_file(rel_dir / manifest["showcase_tarball_name"])
    inst_sha = _sha256_file(rel_dir / "install.sh")

    valid_binding = {
        "schema": "frehm-ci-release-binding-v1",
        "mode": "release_candidate",
        "checkout_git_commit": commit_sha,
        "target_git_commit": commit_sha,
        "release_tag": manifest["tag"],
        "release_target": manifest["target"],
        "sha256sums_file_sha256": sums_sha,
        "manifest_sha256": man_sha,
        "tarball_sha256": tar_sha,
        "showcase_tarball_sha256": show_sha,
        "installer_sha256": inst_sha,
        "binary_sha256": bin_sha,
        "checks_skipped": False,
        "cargo_checks_ran": True,
        "pytest_ran": True,
        "git_verified": True,
        "toctou_start_end_intact": True,
    }
    good_ci = {
        "rust_binary_sha256": bin_sha,
        "gate_passed": True,
        "violation_count": 0,
        "metrics": {"static_ok": True, "pytest_ok": True},
        "release_candidate_binding": valid_binding,
    }

    def run_verify(rdir: Path, ci_obj: dict, *, name: str) -> subprocess.CompletedProcess[str]:
        cp = tmp_path / f"ci_{name}.json"
        cp.write_text(json.dumps(ci_obj), encoding="utf-8")
        return subprocess.run(
            [
                sys.executable, str(verifier_script),
                "--release-dir", str(rdir),
                "--ci-report", str(cp),
                "--require-ci-report",
                "--allow-prebuilt",
            ],
            capture_output=True, text=True,
        )

    # 1) Legacy CI report lacking release_candidate_binding (same binary SHA!) MUST FAIL
    legacy_ci = {k: v for k, v in good_ci.items() if k != "release_candidate_binding"}
    r_leg = run_verify(rel_dir, legacy_ci, name="legacy_no_binding")
    assert r_leg.returncode == 1, f"Legacy unbound CI report unexpectedly passed: {r_leg.stdout}"

    # 2) Same binary SHA, different commit (RC3 report mixed with RC4 package) MUST FAIL
    diff_commit_ci = {
        **good_ci,
        "release_candidate_binding": {**valid_binding, "checkout_git_commit": "a" * 40, "target_git_commit": "a" * 40},
    }
    r_dc = run_verify(rel_dir, diff_commit_ci, name="diff_commit")
    assert r_dc.returncode == 1, f"Different-commit CI report unexpectedly passed: {r_dc.stdout}"

    # 3) Same binary SHA & same commit, different SHA256SUMS bytes (repackaged install.sh/tar) MUST FAIL
    diff_sums_ci = {
        **good_ci,
        "release_candidate_binding": {**valid_binding, "sha256sums_file_sha256": "b" * 64},
    }
    r_ds = run_verify(rel_dir, diff_sums_ci, name="diff_sums")
    assert r_ds.returncode == 1, f"Different-SHA256SUMS CI report unexpectedly passed: {r_ds.stdout}"

    # 4) checks_skipped=True or toctou_start_end_intact=False MUST FAIL
    for flag_name, patch in (
        ("checks_skipped", {"checks_skipped": True}),
        ("toctou_broken", {"toctou_start_end_intact": False}),
    ):
        bad_ci = {**good_ci, "release_candidate_binding": {**valid_binding, **patch}}
        r_f = run_verify(rel_dir, bad_ci, name=flag_name)
        assert r_f.returncode == 1, f"{flag_name} unexpectedly passed: {r_f.stdout}"

    # 5) Duplicate entry in SHA256SUMS MUST FAIL
    dup_dir = tmp_path / "dup_sums_dir"
    shutil.copytree(rel_dir, dup_dir)
    orig_lines = (dup_dir / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
    (dup_dir / "SHA256SUMS").write_text("\n".join(orig_lines + [orig_lines[0]]) + "\n", encoding="utf-8")
    dup_ci = {
        **good_ci,
        "release_candidate_binding": {**valid_binding, "sha256sums_file_sha256": _sha256_file(dup_dir / "SHA256SUMS")},
    }
    r_dup = run_verify(dup_dir, dup_ci, name="dup_sums")
    assert r_dup.returncode == 1 and "Duplicate entry in SHA256SUMS" in r_dup.stdout

    # 6) Unexpected extra file mixed into release_dir MUST FAIL
    extra_dir = tmp_path / "extra_file_dir"
    shutil.copytree(rel_dir, extra_dir)
    (extra_dir / "rust_ci_gate_report.json").write_text("{}\n", encoding="utf-8")
    r_ex = run_verify(extra_dir, good_ci, name="extra_file")
    assert r_ex.returncode == 1 and "Unexpected file" in r_ex.stdout

    # 7) Valid matching bound CI report PASSES
    r_ok = run_verify(rel_dir, good_ci, name="valid_bound")
    assert r_ok.returncode == 0, r_ok.stdout
    v_ok = json.loads(r_ok.stdout)
    assert v_ok["ok"] is True
    assert v_ok["three_way_hash_match"] is True
    assert v_ok["candidate_package_bound"] is True

    # 8) run_rust_ci_gate.py --release-dir MUST refuse --skip-tests and --skip-cargo-checks
    for bad_flag in ("--skip-tests", "--skip-cargo-checks"):
        r_skip = subprocess.run(
            [
                sys.executable, str(ci_gate_script),
                "--rust-bin", str(RUST_BIN),
                "--release-dir", str(rel_dir),
                bad_flag,
            ],
            cwd=str(REPO_ROOT), capture_output=True, text=True,
        )
        assert r_skip.returncode != 0, f"Release mode should forbid {bad_flag}"


@pytest.mark.skipif(not RUST_BIN.is_file(), reason="Rust release binary not built")
@pytest.mark.parametrize("with_license", [True, False], ids=["project-license", "missing-license"])
def test_followup7_technical_verification_separated_from_public_release_approval(tmp_path: Path, with_license: bool) -> None:
    """Follow-up 7 regression test:
    1. Neither prebuilt nor unsigned/unlicensed candidate verification may ever emit a misleading
       `full_beta_release_verified` flag or imply public release approval.
    2. Output MUST explicitly report technical scope (`verification_scope`, `allow_prebuilt_mode`,
       `clean_source_archive_build`, `package_and_ci_binding_ok`), actual manifest signing/license
       state (`developer_id_signed`, `notarized`, `root_license_present`, `license_status`),
       `public_release_approval == "OUT_OF_SCOPE_REQUIRES_EXTERNAL_AND_OWNER_VERIFICATION"`,
       and an explicit `not_verified_by_this_tool` list covering external/owner gates.
    3. When `--ci-report` is omitted, `package_and_ci_binding_ok` MUST be False.
    4. When `--allow-prebuilt` is used, `verification_scope` MUST be `"prebuilt_local_check_only"`
       and `clean_source_archive_build` MUST be False (distinct from clean archive verification).
    """
    verifier_script = REPO_ROOT / "scripts" / "verify_beta_candidate_bundle.py"

    build_root = REPO_ROOT if with_license else _make_license_source(tmp_path, "no_license", None)
    expected_license_sha = _sha256_file(REPO_ROOT / "LICENSE") if with_license else None
    rel_dir = tmp_path / "rel_prebuilt"
    pkg_res = subprocess.run(
        [
            sys.executable, str(build_root / "scripts" / "build_beta_release.py"),
            "--prebuilt-bin", str(RUST_BIN),
            "--include-showcase",
            "--out-dir", str(rel_dir),
        ],
        cwd=str(build_root), capture_output=True, text=True, check=True, timeout=180,
    )
    manifest = json.loads(pkg_res.stdout)
    bin_sha = manifest["binary_sha256"]

    def make_bound_ci(rdir: Path, m: dict) -> Path:
        cp = tmp_path / f"ci_{rdir.name}.json"
        cp.write_text(
            json.dumps(
                {
                    "rust_binary_sha256": m["binary_sha256"],
                    "gate_passed": True,
                    "violation_count": 0,
                    "metrics": {"static_ok": True, "pytest_ok": True},
                    "release_candidate_binding": {
                        "schema": "frehm-ci-release-binding-v1",
                        "mode": "release_candidate",
                        "checkout_git_commit": m["git_commit"],
                        "target_git_commit": m["git_commit"],
                        "release_tag": m["tag"],
                        "release_target": m["target"],
                        "sha256sums_file_sha256": _sha256_file(rdir / "SHA256SUMS"),
                        "manifest_sha256": _sha256_file(rdir / "BUILD_MANIFEST.json"),
                        "tarball_sha256": _sha256_file(rdir / m["tarball_name"]),
                        "showcase_tarball_sha256": _sha256_file(rdir / m["showcase_tarball_name"]),
                        "installer_sha256": _sha256_file(rdir / "install.sh"),
                        "binary_sha256": m["binary_sha256"],
                        "checks_skipped": False,
                        "cargo_checks_ran": True,
                        "pytest_ran": True,
                        "git_verified": True,
                        "toctou_start_end_intact": True,
                    },
                }
            ),
            encoding="utf-8",
        )
        return cp

    expected_out_of_scope = {
        "owner_root_license_and_ffmpeg_legal_decision",
        "apple_developer_id_signing_and_notarization",
        "physical_second_apple_silicon_mac_gatekeeper_and_install",
        "github_hosted_macos15_and_linux_x86_64_ci",
        "five_person_external_pilot_and_14day_observation",
        "public_repo_branch_strategy_and_security_contact",
    }

    # 1) Prebuilt + bound CI report: technical check passes, but scope is explicitly prebuilt-only
    #    and public release approval is explicitly OUT_OF_SCOPE (never full_beta_release_verified=True).
    ci_pre = make_bound_ci(rel_dir, manifest)
    r_pre = subprocess.run(
        [
            sys.executable, str(verifier_script),
            "--release-dir", str(rel_dir),
            "--ci-report", str(ci_pre),
            "--require-ci-report",
            "--allow-prebuilt",
        ],
        capture_output=True, text=True,
    )
    assert r_pre.returncode == 0, r_pre.stdout
    v_pre = json.loads(r_pre.stdout)
    assert "full_beta_release_verified" not in v_pre
    assert v_pre["verification_scope"] == "prebuilt_local_check_only"
    assert v_pre["allow_prebuilt_mode"] is True
    assert v_pre["clean_source_archive_build"] is False
    assert v_pre["package_and_ci_binding_ok"] is True
    assert v_pre["developer_id_signed"] is False
    assert v_pre["notarized"] is False
    assert v_pre["root_license_present"] is with_license
    assert v_pre["root_license_sha256"] == expected_license_sha
    assert v_pre["public_release_approval"] == "OUT_OF_SCOPE_REQUIRES_EXTERNAL_AND_OWNER_VERIFICATION"
    assert expected_out_of_scope.issubset(set(v_pre["not_verified_by_this_tool"]))

    # 2) Clean-source-archive metadata (unsigned) WITHOUT --allow-prebuilt:
    #    even with valid 40-char commit + bound CI, MUST NOT emit full_beta_release_verified
    #    and MUST keep public_release_approval OUT_OF_SCOPE with unsigned and license state surfaced.
    clean_dir = tmp_path / "rel_clean_meta"
    shutil.copytree(rel_dir, clean_dir)
    fake_sha = "1" * 40
    m_clean = json.loads((clean_dir / "BUILD_MANIFEST.json").read_text(encoding="utf-8"))
    m_clean["git_commit"] = fake_sha
    m_clean["built_from_git_archive"] = True
    m_clean["build_mode"] = "source_build"
    m_clean["git_dirty_at_build"] = False
    m_clean["portable_rustflags_verified"] = True
    m_clean["tarball_name"] = manifest["tarball_name"]
    m_clean["showcase_tarball_name"] = manifest["showcase_tarball_name"]
    (clean_dir / "BUILD_MANIFEST.json").write_text(json.dumps(m_clean, indent=2) + "\n", encoding="utf-8")
    sums_lines = []
    for raw in (clean_dir / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
        if raw.strip():
            _, fname = raw.split(None, 1)
            sums_lines.append(f"{_sha256_file(clean_dir / fname)}  {fname}")
    (clean_dir / "SHA256SUMS").write_text("\n".join(sums_lines) + "\n", encoding="utf-8")

    ci_clean = make_bound_ci(clean_dir, m_clean)
    r_clean = subprocess.run(
        [
            sys.executable, str(verifier_script),
            "--release-dir", str(clean_dir),
            "--ci-report", str(ci_clean),
            "--require-ci-report",
            "--expected-commit", fake_sha,
        ],
        capture_output=True, text=True,
    )
    assert r_clean.returncode == 0, r_clean.stdout
    v_clean = json.loads(r_clean.stdout)
    assert "full_beta_release_verified" not in v_clean
    assert v_clean["verification_scope"] == "local_package_and_ci_binding_only"
    assert v_clean["allow_prebuilt_mode"] is False
    assert v_clean["clean_source_archive_build"] is True
    assert v_clean["package_and_ci_binding_ok"] is True
    assert v_clean["developer_id_signed"] is False
    assert v_clean["notarized"] is False
    assert v_clean["root_license_present"] is with_license
    assert v_clean["root_license_sha256"] == expected_license_sha
    assert v_clean["license_status"] == (
        "file_present_owner_review_required" if with_license else "PENDING_OWNER_DECISION"
    )
    assert v_clean["public_release_approval"] == "OUT_OF_SCOPE_REQUIRES_EXTERNAL_AND_OWNER_VERIFICATION"
    assert expected_out_of_scope.issubset(set(v_clean["not_verified_by_this_tool"]))

    # 3) Without --ci-report: package_and_ci_binding_ok MUST be False and still no full_beta_release_verified
    r_no_ci = subprocess.run(
        [sys.executable, str(verifier_script), "--release-dir", str(clean_dir), "--expected-commit", fake_sha],
        capture_output=True, text=True,
    )
    assert r_no_ci.returncode == 0, r_no_ci.stdout
    v_no_ci = json.loads(r_no_ci.stdout)
    assert "full_beta_release_verified" not in v_no_ci
    assert v_no_ci["two_way_package_hash_match"] is True
    assert v_no_ci["three_way_hash_match"] is False
    assert v_no_ci["package_and_ci_binding_ok"] is False
    assert v_no_ci["public_release_approval"] == "OUT_OF_SCOPE_REQUIRES_EXTERNAL_AND_OWNER_VERIFICATION"

    # 4) --require-license still fails on unlicensed candidate even when package_and_ci_binding_ok would otherwise pass
    r_req_lic = subprocess.run(
        [
            sys.executable, str(verifier_script),
            "--release-dir", str(clean_dir),
            "--ci-report", str(ci_clean),
            "--require-ci-report",
            "--require-license",
            "--expected-commit", fake_sha,
        ],
        capture_output=True, text=True,
    )
    assert r_req_lic.returncode == (0 if with_license else 1), r_req_lic.stdout
    v_req_lic = json.loads(r_req_lic.stdout)
    assert v_req_lic["ok"] is with_license
    assert v_req_lic["public_release_approval"] == "OUT_OF_SCOPE_REQUIRES_EXTERNAL_AND_OWNER_VERIFICATION"
    assert v_req_lic["package_and_ci_binding_ok"] is with_license
    assert "full_beta_release_verified" not in v_req_lic

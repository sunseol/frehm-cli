#!/usr/bin/env python3
"""Build a version-aligned Frehm public beta candidate package locally (no external publish).

Enforces B2, Follow-up #3/#5, and Follow-up 2 requirements:
- `--from-git-archive` strictly requires a git repository with a verified `HEAD` commit and
  reads ALL inputs (Cargo.toml, Cargo.lock, install.sh, THIRD_PARTY_NOTICES.md, LICENSE,
  examples/product_showcase/build_product_showcase.py) from the extracted `git archive HEAD` tree.
- Non-archive local verification modes (e.g. `--prebuilt-bin` inside a `.git`-less extracted
  source tarball) work cleanly without `.git` and record honest `git_verified: false` /
  `git_commit: "unverified_source_snapshot"` instead of failing with `git` exit 128 or
  fabricating a commit hash.
- Strips `-C target-cpu=native` / `--codegen target-cpu=native` safely (no orphan `-C`) for
  source builds, and reports honest `build_mode` / `portable_rustflags_verified`.
- `--include-showcase` generates the 10-second product showcase using the exact packaged binary
  and bundles `frehm-v<ver>-product-showcase.tar.gz` in the same release directory & `SHA256SUMS`.
- Produces deduplicated, header-normalized tarballs (`recursive=False`, `uid=0`, `gid=0`,
  `uname=""`, `gname=""`) excluding cache directories, `.lock` files, `.omx`, and `.DS_Store`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

REPO_ROOT = Path(__file__).resolve().parents[1]
FORBIDDEN_LINKS = ("python", "numpy", "libfrehm_native", "libfrehm_metal", "libavfilter", "veb")
REQUIRED_LIBAV_LIBS = ("libavformat", "libavcodec", "libavutil", "libswscale", "libswresample")
EXCLUDED_ARCHIVE_DIR_NAMES = {"cache", ".frehm_cache", ".omx", ".git", "__pycache__", ".pytest_cache"}
NOTARY_TIMEOUT_RE = re.compile(r"^[1-9][0-9]*[smh]?$")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def sanitize_rustflags_remove_native_cpu(rustflags: str) -> str:
    """Remove `-C target-cpu=native` / `--codegen target-cpu=native` without leaving orphan flags."""
    if not rustflags.strip():
        return ""
    tokens = shlex.split(rustflags)
    cleaned: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in ("-C", "--codegen") and i + 1 < len(tokens):
            nxt = tokens[i + 1]
            if nxt == "target-cpu=native":
                i += 2
                continue
        if tok in ("-Ctarget-cpu=native", "--codegen=target-cpu=native"):
            i += 1
            continue
        cleaned.append(tok)
        i += 1
    return " ".join(shlex.quote(t) for t in cleaned)


def _normalize_tarinfo(ti: tarfile.TarInfo) -> tarfile.TarInfo:
    ti.uid = 0
    ti.gid = 0
    ti.uname = ""
    ti.gname = ""
    return ti


def _add_normalized_tree(
    tf: tarfile.TarFile,
    root_dir: Path,
    arc_prefix: Path,
    *,
    exclude_predicate: Callable[[Path], bool] | None = None,
) -> list[str]:
    """Add directory tree with `recursive=False`, zero duplicates, and normalized headers."""
    added: list[str] = []
    seen: set[str] = set()

    root_arc = arc_prefix.as_posix()
    tf.add(root_dir, arcname=root_arc, recursive=False, filter=_normalize_tarinfo)
    seen.add(root_arc)
    added.append(root_arc)

    for item in sorted(root_dir.rglob("*")):
        rel = item.relative_to(root_dir)
        if exclude_predicate is not None and exclude_predicate(rel):
            continue
        arcname = (arc_prefix / rel).as_posix()
        if arcname in seen:
            raise RuntimeError(f"Duplicate tar member detected: {arcname}")
        tf.add(item, arcname=arcname, recursive=False, filter=_normalize_tarinfo)
        seen.add(arcname)
        added.append(arcname)

    return added


def _showcase_exclude(rel: Path) -> bool:
    if any(part in EXCLUDED_ARCHIVE_DIR_NAMES for part in rel.parts):
        return True
    name = rel.name
    if name == ".DS_Store" or name.endswith(".lock") or ".tmp." in name or ".part." in name:
        return True
    return False


def _parse_cargo_version(cargo_toml: Path) -> str:
    text = cargo_toml.read_text(encoding="utf-8")
    m = re.search(r'^version\s*=\s*"([^"]+)"', text, flags=re.MULTILINE)
    if not m:
        raise RuntimeError(f"Could not parse version in {cargo_toml}")
    return m.group(1)


def _parse_lock_versions(cargo_lock: Path) -> dict[str, str]:
    text = cargo_lock.read_text(encoding="utf-8")
    out: dict[str, str] = {}
    for m in re.finditer(
        r'\[\[package\]\]\s+name\s*=\s*"([^"]+)"\s+version\s*=\s*"([^"]+)"',
        text,
    ):
        out[m.group(1)] = m.group(2)
    return out


def _run(cmd: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None) -> str:
    p = subprocess.run(cmd, cwd=str(cwd) if cwd else None, env=env, capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(
            f"Command failed (rc={p.returncode}): {' '.join(cmd)}\nSTDOUT:\n{p.stdout}\nSTDERR:\n{p.stderr}"
        )
    return p.stdout.strip()


def _detect_git_provenance(repo_root: Path) -> tuple[str | None, bool | None]:
    """Return `(head_sha, is_dirty)` if `repo_root` is a git checkout, else `(None, None)`."""
    if not (repo_root / ".git").exists():
        return None, None
    p_head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
    )
    if p_head.returncode != 0:
        return None, None
    head_sha = p_head.stdout.strip()
    p_st = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
    )
    dirty = bool(p_st.stdout.strip()) if p_st.returncode == 0 else None
    return head_sha, dirty


def _detect_target_slug() -> tuple[str, str, str]:
    sys_name = platform.system()
    machine = platform.machine().lower()
    if sys_name == "Darwin":
        os_slug = "macos"
        arch_slug = "arm64" if machine in ("arm64", "aarch64") else machine
    elif sys_name == "Linux":
        os_slug = "linux"
        arch_slug = "aarch64" if machine in ("arm64", "aarch64") else machine
    else:
        os_slug = sys_name.lower()
        arch_slug = machine
    return f"{os_slug}-{arch_slug}", sys_name, platform.machine()


def _inspect_dynamic_links(binary: Path) -> list[str]:
    if platform.system() == "Darwin":
        out = _run(["otool", "-L", str(binary)])
        lines = [ln.strip() for ln in out.splitlines()[1:] if ln.strip()]
    else:
        out = _run(["ldd", str(binary)])
        lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    joined = "\n".join(lines).lower()
    hits = [tok for tok in FORBIDDEN_LINKS if tok in joined]
    if hits:
        raise RuntimeError(f"Forbidden dynamic linkages found in {binary}: {hits}\n{out}")
    return lines


def _inspect_codesign(binary: Path) -> dict[str, Any]:
    if platform.system() != "Darwin":
        return {"supported": False, "status": "not_applicable_non_macos"}
    p = subprocess.run(["codesign", "-dv", "--verbose=2", str(binary)], capture_output=True, text=True)
    info_text = (p.stdout + "\n" + p.stderr).strip()
    spctl = subprocess.run(["spctl", "-a", "-vv", "-t", "exec", str(binary)], capture_output=True, text=True)
    is_adhoc = "Signature=adhoc" in info_text
    return {
        "supported": True,
        "codesign_rc": p.returncode,
        "adhoc_only": is_adhoc,
        "developer_id_signed": (p.returncode == 0 and not is_adhoc and "Authority=Developer ID" in info_text),
        "hardened_runtime": False,
        "secure_timestamp": False,
        "notarized": False,
        "stapled": False,
        "spctl_rc": spctl.returncode,
        "homebrew_libav_hardened_runtime_verified_on_build_host": False,
        "separate_mac_gatekeeper_verified": False,
        "note": "Unsigned/ad-hoc local candidate build; Developer ID signing & Apple notarization require owner signing credentials before external macOS distribution.",
    }


def _validate_owner_sign_notarize_options(
    *,
    owner_sign_and_notarize: bool,
    codesign_identity: str | None,
    notary_keychain_profile: str | None,
    notary_timeout: str,
    from_git_archive: bool,
    prebuilt_bin: Path | None,
    expected_os: str,
    expected_arch: str,
    commit_sha: str | None,
) -> None:
    if not owner_sign_and_notarize:
        if codesign_identity is not None or notary_keychain_profile is not None:
            raise RuntimeError(
                "--codesign-identity and --notary-keychain-profile require explicit --owner-sign-and-notarize opt-in."
            )
        return

    if expected_os != "Darwin" or expected_arch.lower() not in ("arm64", "aarch64"):
        raise RuntimeError(
            f"--owner-sign-and-notarize requires Darwin/arm64 host, got {expected_os}/{expected_arch}."
        )
    if not from_git_archive or prebuilt_bin is not None:
        raise RuntimeError(
            "--owner-sign-and-notarize requires a clean --from-git-archive source build (cannot use --prebuilt-bin)."
        )
    if not commit_sha or len(commit_sha) != 40 or not all(c in "0123456789abcdefABCDEF" for c in commit_sha):
        raise RuntimeError("--owner-sign-and-notarize requires a verified 40-char git HEAD commit.")
    if not codesign_identity or not codesign_identity.strip():
        raise RuntimeError("--owner-sign-and-notarize requires --codesign-identity.")
    ident = codesign_identity.strip()
    if ident == "-" or not ident.startswith("Developer ID Application:"):
        raise RuntimeError(
            "--codesign-identity must be a 'Developer ID Application: ...' identity (ad-hoc '-' is forbidden)."
        )
    if not notary_keychain_profile or not notary_keychain_profile.strip():
        raise RuntimeError("--owner-sign-and-notarize requires --notary-keychain-profile.")
    prof = notary_keychain_profile.strip()
    if prof.startswith("-") or any(ch.isspace() for ch in prof):
        raise RuntimeError("--notary-keychain-profile must be a single keychain profile alias without whitespace or leading '-'.")
    if not NOTARY_TIMEOUT_RE.match(notary_timeout):
        raise RuntimeError(f"Invalid --notary-timeout value: {notary_timeout!r} (expected e.g. 30m, 1800s, 1h).")


def _sign_verify_and_notarize_owner_binary(
    binary: Path,
    *,
    core_ver: str,
    codesign_identity: str,
    notary_keychain_profile: str,
    notary_timeout: str,
    work_dir: Path,
) -> tuple[list[str], dict[str, Any]]:
    """Owner-explicit opt-in Developer ID Application signing + Apple notarytool submission.

    Never relaxes security policies, never passes entitlements or ad-hoc fallback, never records
    signing identities, keychain profile aliases, account info, or raw tool logs in output metadata.
    """
    ident = codesign_identity.strip()
    prof = notary_keychain_profile.strip()

    # 1) Sign with Developer ID Application + hardened runtime + secure timestamp (no entitlements)
    p_sign = subprocess.run(
        [
            "codesign",
            "--force",
            "--sign",
            ident,
            "--options",
            "runtime",
            "--timestamp",
            "--verbose=2",
            str(binary),
        ],
        capture_output=True,
        text=True,
    )
    if p_sign.returncode != 0:
        raise RuntimeError(f"Owner codesign failed (rc={p_sign.returncode}); aborting package build.")

    # 2) Strict signature verification & metadata inspection
    p_ver1 = subprocess.run(
        ["codesign", "--verify", "--strict", "--verbose=2", str(binary)],
        capture_output=True,
        text=True,
    )
    if p_ver1.returncode != 0:
        raise RuntimeError(f"Signed binary failed strict codesign --verify (rc={p_ver1.returncode}); aborting.")

    p_dv = subprocess.run(
        ["codesign", "-dv", "--verbose=4", str(binary)],
        capture_output=True,
        text=True,
    )
    if p_dv.returncode != 0:
        raise RuntimeError(f"codesign -dv inspection failed (rc={p_dv.returncode}); aborting.")
    dv_text = (p_dv.stdout + "\n" + p_dv.stderr)
    has_adhoc = "Signature=adhoc" in dv_text
    has_dev_id = "Authority=Developer ID Application:" in dv_text
    has_runtime = bool(re.search(r"flags=[^\n]*\bruntime\b", dv_text))
    has_timestamp = ("Timestamp=" in dv_text) and ("Timestamp=none" not in dv_text)
    if has_adhoc or not has_dev_id or not has_runtime or not has_timestamp:
        raise RuntimeError(
            "Signed binary did not meet Developer ID Application + hardened runtime + secure timestamp requirements "
            f"(adhoc={has_adhoc}, dev_id={has_dev_id}, runtime={has_runtime}, timestamp={has_timestamp}); aborting."
        )

    # 3) Verify required libav* dynamic linkage AND live execution under hardened runtime
    links = _inspect_dynamic_links(binary)
    links_lower = "\n".join(links).lower()
    missing_libav = [lib for lib in REQUIRED_LIBAV_LIBS if lib not in links_lower]
    if missing_libav:
        raise RuntimeError(f"Signed binary missing required libav* dynamic links: {missing_libav}; aborting.")

    cli_ver_out = _run([str(binary), "--version"])
    expected_cli_ver = f"frehm {core_ver}"
    if cli_ver_out != expected_cli_ver:
        raise RuntimeError(f"Signed binary --version mismatch: got {cli_ver_out!r}, expected {expected_cli_ver!r}")

    p_back = subprocess.run([str(binary), "backends"], capture_output=True, text=True)
    if p_back.returncode != 0:
        raise RuntimeError(
            f"Signed binary failed to execute `frehm backends` under hardened runtime (rc={p_back.returncode}); "
            "verify Homebrew libav* compatibility without relaxing security policy."
        )
    try:
        back_data = json.loads(p_back.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Signed binary `frehm backends` returned non-JSON output: {exc}") from exc
    if back_data.get("ok") is not True:
        raise RuntimeError("Signed binary `frehm backends` reported ok != true; aborting.")

    # 4) Snapshot exact pre-submission bytes & package into temporary ZIP
    pre_sha = _sha256_file(binary)
    pre_size = binary.stat().st_size
    notary_dir = work_dir / "notarize"
    notary_dir.mkdir(parents=True, exist_ok=True)
    zip_path = notary_dir / "frehm.zip"
    zi = zipfile.ZipInfo(filename="frehm")
    zi.compress_type = zipfile.ZIP_DEFLATED
    zi.external_attr = (0o100755 & 0xFFFF) << 16
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr(zi, binary.read_bytes())
    with zipfile.ZipFile(zip_path, "r") as zf:
        zip_sha = hashlib.sha256(zf.read("frehm")).hexdigest()
    if zip_sha != pre_sha:
        raise RuntimeError("Notarization ZIP member SHA-256 mismatch with signed binary; aborting.")

    # 5) Submit ZIP via xcrun notarytool submit --keychain-profile --wait --timeout --output-format json
    p_notary = subprocess.run(
        [
            "xcrun",
            "notarytool",
            "submit",
            str(zip_path),
            "--keychain-profile",
            prof,
            "--wait",
            "--timeout",
            notary_timeout,
            "--output-format",
            "json",
        ],
        capture_output=True,
        text=True,
    )
    if p_notary.returncode != 0:
        raise RuntimeError(
            f"Apple notarytool submit failed or timed out (rc={p_notary.returncode}); aborting package build."
        )
    try:
        notary_data = json.loads(p_notary.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Failed to parse JSON output from notarytool submit: {exc}") from exc
    if not isinstance(notary_data, dict):
        raise RuntimeError("Unexpected non-object JSON response from notarytool submit; aborting.")
    notary_status = notary_data.get("status")
    notary_id = notary_data.get("id")
    if notary_status != "Accepted" or not isinstance(notary_id, str) or not notary_id.strip():
        raise RuntimeError(
            f"Apple notarization did not return Accepted status (status={notary_status!r}); aborting package build."
        )

    # 6) Verify exact byte-identity and strict signature after notarization
    post_sha = _sha256_file(binary)
    post_size = binary.stat().st_size
    if post_sha != pre_sha or post_size != pre_size:
        raise RuntimeError("Signed binary bytes changed during notarization submission; aborting package build.")

    p_ver2 = subprocess.run(
        ["codesign", "--verify", "--strict", "--verbose=2", str(binary)],
        capture_output=True,
        text=True,
    )
    if p_ver2.returncode != 0:
        raise RuntimeError(f"Post-notarization strict codesign --verify failed (rc={p_ver2.returncode}); aborting.")

    spctl = subprocess.run(["spctl", "-a", "-vv", "-t", "exec", str(binary)], capture_output=True, text=True)

    # Sanitized, de-identified metadata only (no identity, profile, submission ID, paths, or raw logs)
    codesign_meta: dict[str, Any] = {
        "supported": True,
        "codesign_rc": 0,
        "adhoc_only": False,
        "developer_id_signed": True,
        "hardened_runtime": True,
        "secure_timestamp": True,
        "signature_verified": True,
        "notarized": True,
        "notarization_status": "Accepted",
        "stapled": False,
        "staple_not_applicable_standalone_cli": True,
        "spctl_rc": spctl.returncode,
        "homebrew_libav_hardened_runtime_verified_on_build_host": True,
        "separate_mac_gatekeeper_verified": False,
        "note": (
            "Owner-executed Developer ID Application signed (hardened runtime + secure timestamp) "
            "and Apple notarytool Accepted standalone CLI (stapling is not applicable to standalone Mach-O/ZIP). "
            "Physical second-Mac quarantined Gatekeeper check remains separate."
        ),
    }
    return links, codesign_meta


def _inspect_root_license(src_root: Path) -> tuple[bool, str | None, str, Path | None]:
    """Inspect optional root LICENSE file without conflating file presence with legal approval."""
    lic_path = src_root / "LICENSE"
    if not lic_path.is_file():
        return False, None, "PENDING_OWNER_DECISION", None
    raw = lic_path.read_bytes()
    if not raw.strip():
        return False, None, "INVALID_EMPTY_LICENSE_FILE", None
    return True, _sha256_file(lic_path), "file_present_owner_review_required", lic_path


def _collect_libav_versions() -> dict[str, str]:
    out: dict[str, str] = {}
    for pkg in ("libavformat", "libavcodec", "libavutil", "libswscale", "libswresample"):
        p = subprocess.run(["pkg-config", "--modversion", pkg], capture_output=True, text=True)
        out[pkg] = p.stdout.strip() if p.returncode == 0 else "unknown"
    return out


def build_release_bundle(
    *,
    out_dir: Path,
    from_git_archive: bool,
    prebuilt_bin: Path | None,
    showcase_dir: Path | None,
    include_showcase: bool = False,
    owner_sign_and_notarize: bool = False,
    codesign_identity: str | None = None,
    notary_keychain_profile: str | None = None,
    notary_timeout: str = "30m",
) -> dict[str, Any]:
    if from_git_archive and prebuilt_bin is not None:
        raise RuntimeError("Cannot combine --from-git-archive with --prebuilt-bin.")
    if include_showcase and showcase_dir is not None:
        raise RuntimeError("Cannot combine --include-showcase with --showcase-dir.")

    commit_sha, dirty = _detect_git_provenance(REPO_ROOT)
    if from_git_archive and commit_sha is None:
        raise RuntimeError(
            "--from-git-archive requires a git repository with a verified HEAD commit."
        )

    slug, expected_os, expected_arch = _detect_target_slug()
    _validate_owner_sign_notarize_options(
        owner_sign_and_notarize=owner_sign_and_notarize,
        codesign_identity=codesign_identity,
        notary_keychain_profile=notary_keychain_profile,
        notary_timeout=notary_timeout,
        from_git_archive=from_git_archive,
        prebuilt_bin=prebuilt_bin,
        expected_os=expected_os,
        expected_arch=expected_arch,
        commit_sha=commit_sha,
    )

    with tempfile.TemporaryDirectory(prefix="frehm_beta_pkg_") as td:
        tmp = Path(td)

        # Resolve single authoritative source tree BEFORE reading Cargo.toml, install.sh, or notices
        if from_git_archive:
            src_root = tmp / "clean_checkout"
            src_root.mkdir()
            archive_tar = tmp / "head.tar"
            subprocess.run(
                ["git", "archive", "--format=tar", "-o", str(archive_tar), "HEAD"],
                cwd=str(REPO_ROOT),
                check=True,
            )
            with tarfile.open(archive_tar, "r") as tf:
                tf.extractall(src_root)
        else:
            src_root = REPO_ROOT

        license_present, license_sha, license_status, license_src = _inspect_root_license(src_root)
        if owner_sign_and_notarize and (not license_present or license_src is None):
            raise RuntimeError(
                f"--owner-sign-and-notarize requires a non-empty root LICENSE in clean git archive (status={license_status})."
            )

        core_ver = _parse_cargo_version(src_root / "rust" / "crates" / "frehm-core" / "Cargo.toml")
        cli_ver = _parse_cargo_version(src_root / "rust" / "crates" / "frehm-cli" / "Cargo.toml")
        lock_vers = _parse_lock_versions(src_root / "rust" / "Cargo.lock")
        if not (core_ver == cli_ver == lock_vers.get("frehm-core") == lock_vers.get("frehm-cli")):
            raise RuntimeError(
                f"Version mismatch in {src_root}: core={core_ver}, cli={cli_ver}, lock={lock_vers}"
            )

        tag_ver = f"v{core_ver}"
        bundle_name = f"frehm-{tag_ver}-{slug}"
        tarball_path = out_dir / f"{bundle_name}.tar.gz"

        effective_rustflags: str | None = None
        if prebuilt_bin is not None:
            built_bin = prebuilt_bin.resolve()
            if not built_bin.is_file():
                raise RuntimeError(f"Prebuilt binary not found: {built_bin}")
            build_mode = "prebuilt_unverified"
            portable_rustflags_verified = False
        else:
            build_env = os.environ.copy()
            sanitized = sanitize_rustflags_remove_native_cpu(build_env.get("RUSTFLAGS", ""))
            effective_rustflags = sanitized
            if sanitized:
                build_env["RUSTFLAGS"] = sanitized
            else:
                build_env.pop("RUSTFLAGS", None)
            build_env["CARGO_TARGET_DIR"] = str(tmp / "cargo_target")
            _run(
                [
                    "cargo",
                    "build",
                    "--manifest-path",
                    str(src_root / "rust" / "Cargo.toml"),
                    "--release",
                    "--locked",
                    "--workspace",
                ],
                cwd=src_root,
                env=build_env,
            )
            built_bin = tmp / "cargo_target" / "release" / "frehm"
            build_mode = "source_build"
            portable_rustflags_verified = True

        if owner_sign_and_notarize:
            assert codesign_identity is not None and notary_keychain_profile is not None
            links, codesign_info = _sign_verify_and_notarize_owner_binary(
                built_bin,
                core_ver=core_ver,
                codesign_identity=codesign_identity,
                notary_keychain_profile=notary_keychain_profile,
                notary_timeout=notary_timeout,
                work_dir=tmp,
            )
        else:
            cli_ver_out = _run([str(built_bin), "--version"])
            expected_cli_ver = f"frehm {core_ver}"
            if cli_ver_out != expected_cli_ver:
                raise RuntimeError(f"CLI --version mismatch: got {cli_ver_out!r}, expected {expected_cli_ver!r}")
            links = _inspect_dynamic_links(built_bin)
            codesign_info = _inspect_codesign(built_bin)

        bin_sha = _sha256_file(built_bin)
        rustc_ver = _run(["rustc", "--version"])
        ffmpeg_first_line = _run(["ffmpeg", "-version"]).splitlines()[0]
        libav_vers = _collect_libav_versions()

        out_dir.mkdir(parents=True, exist_ok=True)
        stage_root = tmp / bundle_name
        (stage_root / "bin").mkdir(parents=True)
        shutil.copy2(built_bin, stage_root / "bin" / "frehm")
        os.chmod(stage_root / "bin" / "frehm", 0o755)

        install_sh_src = src_root / "packaging" / "beta" / "install.sh"
        if not install_sh_src.is_file():
            raise RuntimeError(f"Missing installer script in source tree: {install_sh_src}")
        shutil.copy2(install_sh_src, stage_root / "install.sh")
        os.chmod(stage_root / "install.sh", 0o755)

        notices_src = src_root / "THIRD_PARTY_NOTICES.md"
        if not notices_src.is_file():
            raise RuntimeError(f"Missing THIRD_PARTY_NOTICES.md in source tree: {notices_src}")
        shutil.copy2(notices_src, stage_root / "THIRD_PARTY_NOTICES.md")

        if license_src is not None:
            shutil.copy2(license_src, stage_root / "LICENSE")

        manifest: dict[str, Any] = {
            "schema": "frehm-beta-release-manifest-v1",
            "version": core_ver,
            "tag": tag_ver,
            "target": slug,
            "expected_os": expected_os,
            "expected_arch": expected_arch,
            "built_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "git_verified": commit_sha is not None,
            "git_commit": commit_sha if commit_sha is not None else "unverified_source_snapshot",
            "git_dirty_at_build": False if from_git_archive else dirty,
            "built_from_git_archive": from_git_archive,
            "build_mode": build_mode,
            "portable_rustflags_verified": portable_rustflags_verified,
            "effective_rustflags": effective_rustflags,
            "host_platform": platform.platform(),
            "rustc_version": rustc_ver,
            "ffmpeg_version": ffmpeg_first_line,
            "libav_versions": libav_vers,
            "binary_relpath": "bin/frehm",
            "binary_sha256": bin_sha,
            "binary_size_bytes": built_bin.stat().st_size,
            "dynamic_links": links,
            "codesign": codesign_info,
            "root_license_present": license_present,
            "root_license_sha256": license_sha,
            "license_status": license_status,
            "showcase_license_notice": (
                "See section 3 of LICENSE for Frehm-generated sample media. "
                "Third-party inputs keep their own terms." if license_present else
                "No license for showcase media is included."
            ),
        }
        (stage_root / "BUILD_MANIFEST.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        (stage_root / "README_INSTALL.txt").write_text(
            f"Frehm {tag_ver} ({slug})\n"
            f"Commit: {manifest['git_commit']}\n"
            f"Binary SHA-256: {bin_sha}\n\n"
            "Requirements:\n"
            "  - macOS Apple Silicon (arm64) with Homebrew FFmpeg (`brew install ffmpeg`)\n"
            "  - ffmpeg/ffprobe on PATH with compatible libav* shared libraries\n\n"
            "1) Verify checksums before running installer:\n"
            "  shasum -a 256 -c SHA256SUMS\n\n"
            "2) Install into user-local prefix (works without execute bit on install.sh):\n"
            f"  sh ./install.sh --prefix \"$HOME/.local/frehm\" --tarball ./{bundle_name}.tar.gz --checksums ./SHA256SUMS\n\n"
            "3) Verify & run first demo without Python/Rust/repo:\n"
            "  export PATH=\"$HOME/.local/frehm/bin:$PATH\"\n"
            "  frehm --version\n"
            "  frehm backends\n"
            "  frehm demo --output-dir ./frehm_demo --fast\n\n"
            "Rollback to previous version:\n"
            "  sh ./install.sh --prefix \"$HOME/.local/frehm\" --rollback-latest\n\n"
            "Uninstall:\n"
            "  sh ./install.sh --prefix \"$HOME/.local/frehm\" --uninstall\n",
            encoding="utf-8",
        )

        # Create deduplicated, header-normalized release tarball
        with tarfile.open(tarball_path, "w:gz") as tf:
            _add_normalized_tree(tf, stage_root, Path(bundle_name))

        artifacts: list[Path] = [tarball_path]

        # Generate showcase directly from src_root using the exact packaged binary if requested
        effective_showcase_dir = showcase_dir
        if include_showcase:
            gen_script = src_root / "examples" / "product_showcase" / "build_product_showcase.py"
            if not gen_script.is_file():
                raise RuntimeError(f"Missing showcase generator script in source tree: {gen_script}")
            gen_dir = tmp / "generated_showcase"
            _run(
                [
                    sys.executable,
                    str(gen_script),
                    "--frehm-bin",
                    str(stage_root / "bin" / "frehm"),
                    "--output-dir",
                    str(gen_dir),
                ],
                cwd=src_root,
            )
            effective_showcase_dir = gen_dir

        showcase_tar_name: str | None = None
        showcase_tar_sha: str | None = None
        if effective_showcase_dir is not None and effective_showcase_dir.is_dir():
            showcase_stage = tmp / f"frehm-{tag_ver}-product-showcase"
            showcase_stage.mkdir()
            for item in sorted(effective_showcase_dir.rglob("*")):
                rel = item.relative_to(effective_showcase_dir)
                if _showcase_exclude(rel):
                    continue
                dst = showcase_stage / rel
                if item.is_dir():
                    dst.mkdir(parents=True, exist_ok=True)
                elif item.is_file():
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(item, dst)
            shutil.copy2(notices_src, showcase_stage / "THIRD_PARTY_NOTICES.md")
            edit_helper_src = src_root / "examples" / "edit_my_video.sh"
            if not edit_helper_src.is_file():
                raise RuntimeError(f"Missing edit_my_video.sh in source tree: {edit_helper_src}")
            shutil.copy2(edit_helper_src, showcase_stage / "edit_my_video.sh")
            os.chmod(showcase_stage / "edit_my_video.sh", 0o755)
            if license_src is not None:
                shutil.copy2(license_src, showcase_stage / "LICENSE")

            showcase_tar = out_dir / f"frehm-{tag_ver}-product-showcase.tar.gz"
            with tarfile.open(showcase_tar, "w:gz") as tf:
                _add_normalized_tree(
                    tf,
                    showcase_stage,
                    Path(f"frehm-{tag_ver}-product-showcase"),
                    exclude_predicate=_showcase_exclude,
                )
            artifacts.append(showcase_tar)
            showcase_tar_name = showcase_tar.name
            showcase_tar_sha = _sha256_file(showcase_tar)

        shutil.copy2(install_sh_src, out_dir / "install.sh")
        os.chmod(out_dir / "install.sh", 0o755)
        (out_dir / "BUILD_MANIFEST.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        artifacts.append(out_dir / "install.sh")
        artifacts.append(out_dir / "BUILD_MANIFEST.json")

        sums_lines = [f"{_sha256_file(p)}  {p.name}" for p in artifacts]
        sums_path = out_dir / "SHA256SUMS"
        sums_path.write_text("\n".join(sums_lines) + "\n", encoding="utf-8")

        manifest["tarball_name"] = tarball_path.name
        manifest["tarball_sha256"] = _sha256_file(tarball_path)
        if showcase_tar_name is not None:
            manifest["showcase_tarball_name"] = showcase_tar_name
            manifest["showcase_tarball_sha256"] = showcase_tar_sha
        manifest["checksums_file"] = str(sums_path)
        return manifest


def main() -> int:
    ap = argparse.ArgumentParser(description="Build Frehm public beta local release candidate package")
    ap.add_argument("--out-dir", type=Path, required=True, help="Output directory (e.g. runs/public-beta/v0.1.0-beta.1)")
    ap.add_argument("--from-git-archive", action="store_true", help="Build strictly from a clean `git archive HEAD` checkout")
    ap.add_argument("--prebuilt-bin", type=Path, default=None, help="Package an already-built release binary (marks portable_rustflags_verified=false)")
    ap.add_argument("--showcase-dir", type=Path, default=None, help="Optional pre-generated C2 product showcase dir to bundle")
    ap.add_argument("--include-showcase", action="store_true", help="Generate and bundle the C2 product showcase using the exact packaged binary")
    ap.add_argument(
        "--owner-sign-and-notarize",
        action="store_true",
        help="OWNER-ONLY EXPLICIT OPT-IN: sign clean Darwin/arm64 binary with Developer ID Application (hardened runtime + timestamp) and submit ZIP to Apple notarytool (--wait). Never runs unless explicitly passed.",
    )
    ap.add_argument(
        "--codesign-identity",
        default=None,
        help="Owner Developer ID Application signing identity (requires --owner-sign-and-notarize; never read from env).",
    )
    ap.add_argument(
        "--notary-keychain-profile",
        default=None,
        help="Owner pre-configured notarytool keychain profile alias (requires --owner-sign-and-notarize; never accepts secrets).",
    )
    ap.add_argument(
        "--notary-timeout",
        default="30m",
        help="Timeout for `xcrun notarytool submit --wait` (default: 30m; used only with --owner-sign-and-notarize).",
    )
    args = ap.parse_args()

    res = build_release_bundle(
        out_dir=args.out_dir.resolve(),
        from_git_archive=args.from_git_archive,
        prebuilt_bin=args.prebuilt_bin,
        showcase_dir=args.showcase_dir.resolve() if args.showcase_dir else None,
        include_showcase=args.include_showcase,
        owner_sign_and_notarize=args.owner_sign_and_notarize,
        codesign_identity=args.codesign_identity,
        notary_keychain_profile=args.notary_keychain_profile,
        notary_timeout=args.notary_timeout,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Verify candidate-bound 3-way hash alignment, LICENSE consistency, CI gate evidence,
`git archive HEAD` hygiene, and exact 5-file public release bundle integrity.

Follow-up 6 guarantees:
- Prevents mixing a CI gate report from candidate A (e.g., RC3) with release files from
  candidate B (e.g., RC4) even when both share the identical binary SHA-256!
- Requires `release_candidate_binding` (`schema == "frehm-ci-release-binding-v1"`) on CI
  reports, verifying `checkout_git_commit`, `target_git_commit`, raw `SHA256SUMS` SHA-256,
  every individual release file SHA-256 (`BUILD_MANIFEST.json`, binary tarball, showcase
  tarball, `install.sh`, `bin/frehm`), `checks_skipped is False`, `cargo_checks_ran is True`,
  `pytest_ran is True`, `git_verified is True`, and `toctou_start_end_intact is True`.
- Rejects duplicate entries in `SHA256SUMS` and any unexpected/hidden/internal files in `release_dir`.
- Supports `--check-git-archive` to verify `git archive HEAD` contains zero forbidden private
  directories (`.omx/`, `audit_submission/`, `runs/`, `hidden_tests/`, `.venv/`) and zero
  hygiene violations.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]

PUBLIC_RELEASE_APPROVAL_OUT_OF_SCOPE = "OUT_OF_SCOPE_REQUIRES_EXTERNAL_AND_OWNER_VERIFICATION"
NOT_VERIFIED_BY_THIS_TOOL = [
    "owner_root_license_and_ffmpeg_legal_decision",
    "apple_developer_id_signing_and_notarization",
    "physical_second_apple_silicon_mac_gatekeeper_and_install",
    "github_hosted_macos15_and_linux_x86_64_ci",
    "five_person_external_pilot_and_14day_observation",
    "public_repo_branch_strategy_and_security_contact",
]


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_hex64(val: Any) -> bool:
    if not isinstance(val, str) or len(val) != 64:
        return False
    return all(ch in "0123456789abcdefABCDEF" for ch in val)


def _is_hex40(val: Any) -> bool:
    if not isinstance(val, str) or len(val) != 40:
        return False
    return all(ch in "0123456789abcdefABCDEF" for ch in val)


def _check_tarball_license(
    tf: tarfile.TarFile,
    tar_label: str,
    *,
    expect_present: bool,
    expected_sha: str | None,
    errors: list[str],
) -> None:
    lic_members = [m for m in tf.getmembers() if m.name.endswith("/LICENSE")]
    if expect_present:
        if len(lic_members) != 1:
            errors.append(
                f"{tar_label} expected exactly 1 LICENSE file (root_license_present=true), found {len(lic_members)}"
            )
            return
        fobj = tf.extractfile(lic_members[0])
        if fobj is None:
            errors.append(f"{tar_label} LICENSE entry is not a regular file")
            return
        raw = fobj.read()
        if not raw.strip():
            errors.append(f"{tar_label} LICENSE entry is empty or whitespace-only")
            return
        actual_sha = hashlib.sha256(raw).hexdigest()
        if not expected_sha or actual_sha != expected_sha:
            errors.append(
                f"{tar_label} LICENSE SHA-256 mismatch: expected {expected_sha}, got {actual_sha}"
            )
    else:
        if lic_members:
            errors.append(
                f"{tar_label} unexpectedly contains LICENSE while manifest root_license_present=false"
            )


def _verify_git_archive_hygiene(source_root: Path, errors: list[str]) -> bool:
    """Export `git archive HEAD` from `source_root` into a temp dir and run hygiene scan."""
    if not (source_root / ".git").exists():
        errors.append(f"--check-git-archive requires a git repository at {source_root}")
        return False
    tests_unit_dir = str(source_root / "tests" / "unit")
    if tests_unit_dir not in sys.path:
        sys.path.insert(0, tests_unit_dir)
    import test_public_beta_hygiene as hyg  # noqa: E402

    with tempfile.TemporaryDirectory(prefix="frehm_archive_hyg_") as td:
        t = Path(td)
        tar_p = t / "head.tar"
        p = subprocess.run(
            ["git", "archive", "--format=tar", "-o", str(tar_p), "HEAD"],
            cwd=str(source_root),
            capture_output=True,
            text=True,
        )
        if p.returncode != 0:
            errors.append(f"git archive HEAD failed: {p.stderr.strip()}")
            return False
        ext = t / "extracted"
        ext.mkdir()
        with tarfile.open(tar_p, "r") as tf:
            tf.extractall(ext)
        res = hyg.scan_directory_hygiene(ext)
        bad = {k: v for k, v in res.items() if v}
        if bad:
            errors.append(f"git archive HEAD failed hygiene check: {bad}")
            return False
    return True


def verify_bundle(
    *,
    release_dir: Path,
    ci_report: Path | None = None,
    expected_commit: str | None = None,
    require_showcase: bool = True,
    require_license: bool = False,
    require_ci_report: bool = False,
    allow_prebuilt: bool = False,
    source_root: Path | None = None,
    check_git_archive: bool = False,
) -> dict[str, Any]:
    errors: list[str] = []

    verification_scope = "prebuilt_local_check_only" if allow_prebuilt else "local_package_and_ci_binding_only"
    manifest_path = release_dir / "BUILD_MANIFEST.json"
    sums_path = release_dir / "SHA256SUMS"
    if not manifest_path.is_file():
        return {
            "ok": False,
            "verification_scope": verification_scope,
            "allow_prebuilt_mode": bool(allow_prebuilt),
            "two_way_package_hash_match": False,
            "three_way_hash_match": False,
            "candidate_package_bound": False,
            "package_and_ci_binding_ok": False,
            "public_release_approval": PUBLIC_RELEASE_APPROVAL_OUT_OF_SCOPE,
            "not_verified_by_this_tool": list(NOT_VERIFIED_BY_THIS_TOOL),
            "errors": [f"Missing BUILD_MANIFEST.json in {release_dir}"],
        }
    if not sums_path.is_file():
        return {
            "ok": False,
            "verification_scope": verification_scope,
            "allow_prebuilt_mode": bool(allow_prebuilt),
            "two_way_package_hash_match": False,
            "three_way_hash_match": False,
            "candidate_package_bound": False,
            "package_and_ci_binding_ok": False,
            "public_release_approval": PUBLIC_RELEASE_APPROVAL_OUT_OF_SCOPE,
            "not_verified_by_this_tool": list(NOT_VERIFIED_BY_THIS_TOOL),
            "errors": [f"Missing SHA256SUMS in {release_dir}"],
        }

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    tag = manifest["tag"]
    target = manifest["target"]
    bin_tar_name = f"frehm-{tag}-{target}.tar.gz"
    showcase_tar_name = f"frehm-{tag}-product-showcase.tar.gz"

    expected_public_files = {bin_tar_name, "install.sh", "BUILD_MANIFEST.json", "SHA256SUMS"}
    if require_showcase:
        expected_public_files.add(showcase_tar_name)
    actual_dir_files = {p.name for p in release_dir.iterdir()}
    unexpected_files = sorted(actual_dir_files - expected_public_files)
    if unexpected_files:
        errors.append(f"Unexpected file(s) mixed into public release_dir: {unexpected_files}")

    # 1) Verify SHA256SUMS (strict duplicate rejection + byte-for-byte match)
    sums_file_sha = _sha256_file(sums_path)
    sums_map: dict[str, str] = {}
    seen_sums_names: set[str] = set()
    for line in sums_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            errors.append(f"Malformed SHA256SUMS line: {line}")
            continue
        exp_sha, fname = parts[0], parts[1].lstrip("*")
        if fname in seen_sums_names:
            errors.append(f"Duplicate entry in SHA256SUMS: {fname}")
            continue
        seen_sums_names.add(fname)
        sums_map[fname] = exp_sha
        fp = release_dir / fname
        if not fp.is_file():
            errors.append(f"SHA256SUMS references missing file: {fname}")
        else:
            act_sha = _sha256_file(fp)
            if act_sha != exp_sha:
                errors.append(f"SHA256SUMS mismatch for {fname}: expected {exp_sha}, got {act_sha}")

    required_files = [bin_tar_name, "install.sh", "BUILD_MANIFEST.json"]
    if require_showcase:
        required_files.append(showcase_tar_name)
    for req in required_files:
        if req not in sums_map:
            errors.append(f"Required release file missing from SHA256SUMS: {req}")

    # 2) Verify clean archive build provenance
    if not allow_prebuilt:
        if manifest.get("built_from_git_archive") is not True:
            errors.append(f"Expected built_from_git_archive=true, got {manifest.get('built_from_git_archive')}")
        if manifest.get("build_mode") != "source_build":
            errors.append(f"Expected build_mode='source_build', got {manifest.get('build_mode')}")
        if manifest.get("portable_rustflags_verified") is not True:
            errors.append(f"Expected portable_rustflags_verified=true, got {manifest.get('portable_rustflags_verified')}")
        if manifest.get("git_dirty_at_build") is not False:
            errors.append(f"Expected git_dirty_at_build=false, got {manifest.get('git_dirty_at_build')}")
    if expected_commit is not None and manifest.get("git_commit") != expected_commit:
        errors.append(f"Commit mismatch: manifest={manifest.get('git_commit')} expected={expected_commit}")

    # 3) License expectations
    root_lic_present = manifest.get("root_license_present") is True
    root_lic_sha = manifest.get("root_license_sha256")
    if require_license and not root_lic_present:
        errors.append(
            f"Root LICENSE is required for publishing, but root_license_present=false (status={manifest.get('license_status')})"
        )
    if root_lic_present and not _is_hex64(root_lic_sha):
        errors.append(f"root_license_present=true but root_license_sha256 is invalid: {root_lic_sha!r}")
    if source_root is not None:
        src_lic = source_root / "LICENSE"
        if root_lic_present:
            if not src_lic.is_file() or not src_lic.read_bytes().strip():
                errors.append(f"Source root missing non-empty LICENSE: {src_lic}")
            elif _sha256_file(src_lic) != root_lic_sha:
                errors.append(
                    f"Source LICENSE SHA-256 ({_sha256_file(src_lic)}) != manifest ({root_lic_sha})"
                )
        elif src_lic.is_file() and src_lic.read_bytes().strip():
            errors.append("Source root has non-empty LICENSE but manifest says root_license_present=false")

    # 4) Inspect binary tarball & extract bin/frehm SHA-256
    tar_bin_sha = ""
    bin_tar_path = release_dir / bin_tar_name
    if bin_tar_path.is_file():
        with tarfile.open(bin_tar_path, "r:gz") as tf:
            members = tf.getmembers()
            names = [m.name for m in members]
            if len(names) != len(set(names)):
                errors.append(f"Duplicate members in {bin_tar_name}")
            for m in members:
                if not (m.uid == 0 and m.gid == 0 and m.uname == "" and m.gname == ""):
                    errors.append(f"Non-normalized header in {bin_tar_name}: {m.name} ({m.uid}:{m.gid} {m.uname}:{m.gname})")
                if m.name.endswith(".lock") or ".DS_Store" in Path(m.name).parts:
                    errors.append(f"Disallowed file in {bin_tar_name}: {m.name}")
            bin_members = [m for m in members if m.name.endswith("/bin/frehm")]
            if len(bin_members) != 1:
                errors.append(f"Expected exactly 1 bin/frehm in {bin_tar_name}, found {len(bin_members)}")
            else:
                fobj = tf.extractfile(bin_members[0])
                assert fobj is not None
                tar_bin_sha = hashlib.sha256(fobj.read()).hexdigest()
            if not any(n.endswith("/THIRD_PARTY_NOTICES.md") for n in names):
                errors.append(f"Missing THIRD_PARTY_NOTICES.md in {bin_tar_name}")
            if not any(n.endswith("/BUILD_MANIFEST.json") for n in names):
                errors.append(f"Missing BUILD_MANIFEST.json in {bin_tar_name}")
            _check_tarball_license(
                tf,
                bin_tar_name,
                expect_present=root_lic_present,
                expected_sha=root_lic_sha,
                errors=errors,
            )

    manifest_bin_sha = str(manifest.get("binary_sha256", ""))
    two_way_match = bool(_is_hex64(tar_bin_sha) and tar_bin_sha == manifest_bin_sha)
    if not two_way_match:
        errors.append(f"Tarball bin/frehm SHA ({tar_bin_sha}) != BUILD_MANIFEST.json ({manifest_bin_sha})")

    # 5) Inspect showcase tarball
    showcase_members_count = 0
    showcase_tar_path = release_dir / showcase_tar_name
    if require_showcase and showcase_tar_path.is_file():
        with tarfile.open(showcase_tar_path, "r:gz") as tf:
            members = tf.getmembers()
            showcase_members_count = len(members)
            names = [m.name for m in members]
            if len(names) != len(set(names)):
                errors.append(f"Duplicate members in {showcase_tar_name}")
            for m in members:
                if not (m.uid == 0 and m.gid == 0 and m.uname == "" and m.gname == ""):
                    errors.append(f"Non-normalized header in {showcase_tar_name}: {m.name}")
                parts = Path(m.name).parts
                if m.name.endswith(".lock") or "cache" in parts or ".frehm_cache" in parts or ".omx" in parts or ".DS_Store" in parts:
                    errors.append(f"Disallowed file in {showcase_tar_name}: {m.name}")
            for req_suffix in ("/project.json", "/before_39000.mp4", "/after_29000.mp4", "/edit_my_video.sh", "/THIRD_PARTY_NOTICES.md"):
                if not any(n.endswith(req_suffix) for n in names):
                    errors.append(f"Missing {req_suffix} in {showcase_tar_name}")
            _check_tarball_license(
                tf,
                showcase_tar_name,
                expect_present=root_lic_present,
                expected_sha=root_lic_sha,
                errors=errors,
            )

    # 6) Optional git archive HEAD hygiene gate
    git_archive_hygiene_ok: bool | None = None
    if check_git_archive:
        arch_root = source_root if source_root is not None else REPO_ROOT
        git_archive_hygiene_ok = _verify_git_archive_hygiene(arch_root, errors)

    # 7) Strict 3-way hash + candidate-package cryptographic binding check
    ci_bin_sha: str | None = None
    ci_gate_passed: bool | None = None
    ci_valid_for_three_way = False
    candidate_package_bound = False

    if ci_report is None:
        if require_ci_report:
            errors.append("CI gate report (--ci-report) is required but was not provided.")
    else:
        if not ci_report.is_file():
            errors.append(f"Missing CI report: {ci_report}")
        else:
            try:
                ci_data = json.loads(ci_report.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                errors.append(f"Malformed JSON in CI report {ci_report}: {exc}")
                ci_data = None
            if isinstance(ci_data, dict):
                raw_sha = ci_data.get("rust_binary_sha256")
                ci_bin_sha = raw_sha if isinstance(raw_sha, str) else None
                raw_gate = ci_data.get("gate_passed")
                raw_viol = ci_data.get("violation_count")
                metrics = ci_data.get("metrics")

                gate_is_true = raw_gate is True
                ci_gate_passed = raw_gate if isinstance(raw_gate, bool) else False
                viol_is_zero_int = (type(raw_viol) is int) and (raw_viol == 0)
                static_ok = isinstance(metrics, dict) and (metrics.get("static_ok") is True)
                pytest_ok = isinstance(metrics, dict) and (metrics.get("pytest_ok") is True)

                if not gate_is_true:
                    errors.append(f"CI gate_passed must be boolean true, got {raw_gate!r}")
                if not viol_is_zero_int:
                    errors.append(f"CI violation_count must be integer 0, got {raw_viol!r} ({type(raw_viol).__name__})")
                if not static_ok:
                    errors.append(f"CI metrics.static_ok must be boolean true, got {metrics.get('static_ok') if isinstance(metrics, dict) else None!r}")
                if not pytest_ok:
                    errors.append(f"CI metrics.pytest_ok must be boolean true, got {metrics.get('pytest_ok') if isinstance(metrics, dict) else None!r}")
                if not _is_hex64(ci_bin_sha) or ci_bin_sha != manifest_bin_sha or ci_bin_sha != tar_bin_sha:
                    errors.append(
                        f"3-way binary hash mismatch: tar={tar_bin_sha}, manifest={manifest_bin_sha}, ci={ci_bin_sha}"
                    )

                # Candidate-package binding verification (prevents mixing RC3 CI report with RC4 release_files!)
                binding = ci_data.get("release_candidate_binding")
                bind_ok = True
                if not isinstance(binding, dict):
                    bind_ok = False
                    errors.append(
                        "CI report missing release_candidate_binding (legacy or non-release-candidate report cannot certify a release bundle)"
                    )
                else:
                    if binding.get("schema") != "frehm-ci-release-binding-v1" or binding.get("mode") != "release_candidate":
                        bind_ok = False
                        errors.append(f"Invalid release_candidate_binding schema/mode: {binding.get('schema')}/{binding.get('mode')}")
                    for bool_field, exp_bool in (
                        ("checks_skipped", False),
                        ("cargo_checks_ran", True),
                        ("pytest_ran", True),
                        ("git_verified", True),
                        ("toctou_start_end_intact", True),
                    ):
                        if binding.get(bool_field) is not exp_bool:
                            bind_ok = False
                            errors.append(f"CI binding {bool_field} must be {exp_bool}, got {binding.get(bool_field)!r}")

                    exp_commit_ref = expected_commit if expected_commit is not None else manifest.get("git_commit")
                    if not allow_prebuilt and (
                        not _is_hex40(binding.get("checkout_git_commit"))
                        or not _is_hex40(binding.get("target_git_commit"))
                    ):
                        bind_ok = False
                        errors.append(
                            f"CI binding commits must be full 40-char git SHAs, got checkout={binding.get('checkout_git_commit')!r}, target={binding.get('target_git_commit')!r}"
                        )
                    if binding.get("checkout_git_commit") != exp_commit_ref or binding.get("target_git_commit") != manifest.get("git_commit"):
                        bind_ok = False
                        errors.append(
                            f"CI binding commit mismatch: checkout={binding.get('checkout_git_commit')}, "
                            f"target={binding.get('target_git_commit')}, expected={exp_commit_ref}"
                        )
                    if binding.get("release_tag") != tag or binding.get("release_target") != target:
                        bind_ok = False
                        errors.append(
                            f"CI binding tag/target mismatch: {binding.get('release_tag')}/{binding.get('release_target')} != {tag}/{target}"
                        )
                    if binding.get("sha256sums_file_sha256") != sums_file_sha:
                        bind_ok = False
                        errors.append(
                            f"CI binding SHA256SUMS hash ({binding.get('sha256sums_file_sha256')}) != live SHA256SUMS ({sums_file_sha})"
                        )
                    if binding.get("manifest_sha256") != _sha256_file(manifest_path):
                        bind_ok = False
                        errors.append("CI binding manifest_sha256 != live BUILD_MANIFEST.json")
                    if bin_tar_path.is_file() and binding.get("tarball_sha256") != _sha256_file(bin_tar_path):
                        bind_ok = False
                        errors.append("CI binding tarball_sha256 != live binary tarball")
                    if require_showcase and showcase_tar_path.is_file() and binding.get("showcase_tarball_sha256") != _sha256_file(showcase_tar_path):
                        bind_ok = False
                        errors.append("CI binding showcase_tarball_sha256 != live showcase tarball")
                    inst_p = release_dir / "install.sh"
                    if inst_p.is_file() and binding.get("installer_sha256") != _sha256_file(inst_p):
                        bind_ok = False
                        errors.append("CI binding installer_sha256 != live install.sh")
                    if binding.get("binary_sha256") != tar_bin_sha:
                        bind_ok = False
                        errors.append("CI binding binary_sha256 != tarball bin/frehm")

                candidate_package_bound = bool(bind_ok and _is_hex64(ci_bin_sha) and ci_bin_sha == manifest_bin_sha == tar_bin_sha)
                ci_valid_for_three_way = bool(
                    candidate_package_bound and gate_is_true and viol_is_zero_int and static_ok and pytest_ok
                )
            elif ci_data is not None:
                errors.append("CI report root JSON value must be an object.")

    codesign_info = manifest.get("codesign") if isinstance(manifest.get("codesign"), dict) else {}
    developer_id_signed = codesign_info.get("developer_id_signed") is True
    notarized = codesign_info.get("notarized") is True
    if notarized and (not developer_id_signed or codesign_info.get("adhoc_only") is True or not root_lic_present):
        errors.append(
            "Inconsistent manifest: notarized=true requires developer_id_signed=true, adhoc_only=false, and root_license_present=true"
        )
    clean_source_archive_build = bool(
        manifest.get("built_from_git_archive") is True
        and manifest.get("build_mode") == "source_build"
        and manifest.get("git_dirty_at_build") is False
        and manifest.get("portable_rustflags_verified") is True
    )
    three_way_match = bool(two_way_match and ci_valid_for_three_way)
    package_and_ci_binding_ok = bool(len(errors) == 0 and three_way_match and candidate_package_bound)

    return {
        "ok": len(errors) == 0,
        "verification_scope": verification_scope,
        "allow_prebuilt_mode": bool(allow_prebuilt),
        "clean_source_archive_build": clean_source_archive_build,
        "tag": tag,
        "git_commit": manifest.get("git_commit"),
        "sha256sums_file_sha256": sums_file_sha,
        "root_license_present": root_lic_present,
        "root_license_sha256": root_lic_sha,
        "license_status": manifest.get("license_status"),
        "developer_id_signed": developer_id_signed,
        "notarized": notarized,
        "tarball_binary_sha256": tar_bin_sha,
        "manifest_binary_sha256": manifest_bin_sha,
        "ci_report_binary_sha256": ci_bin_sha,
        "two_way_package_hash_match": two_way_match,
        "three_way_hash_match": three_way_match,
        "candidate_package_bound": candidate_package_bound,
        "package_and_ci_binding_ok": package_and_ci_binding_ok,
        "ci_gate_passed": ci_gate_passed,
        "git_archive_hygiene_ok": git_archive_hygiene_ok,
        "public_release_approval": PUBLIC_RELEASE_APPROVAL_OUT_OF_SCOPE,
        "not_verified_by_this_tool": list(NOT_VERIFIED_BY_THIS_TOOL),
        "checksum_entries_verified": len(sums_map),
        "showcase_members_count": showcase_members_count,
        "errors": errors,
    }


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Verify Frehm beta candidate bundle, candidate-bound CI report, LICENSE propagation, and git archive hygiene"
    )
    ap.add_argument("--release-dir", type=Path, required=True)
    ap.add_argument("--ci-report", type=Path, default=None)
    ap.add_argument("--expected-commit", default=None)
    ap.add_argument("--source-root", type=Path, default=None)
    ap.add_argument("--no-require-showcase", action="store_true")
    ap.add_argument("--require-license", action="store_true")
    ap.add_argument("--require-ci-report", action="store_true")
    ap.add_argument("--check-git-archive", action="store_true")
    ap.add_argument("--allow-prebuilt", action="store_true")
    args = ap.parse_args()

    res = verify_bundle(
        release_dir=args.release_dir.resolve(),
        ci_report=args.ci_report.resolve() if args.ci_report else None,
        expected_commit=args.expected_commit,
        require_showcase=not args.no_require_showcase,
        require_license=args.require_license,
        require_ci_report=args.require_ci_report,
        allow_prebuilt=args.allow_prebuilt,
        source_root=args.source_root.resolve() if args.source_root else None,
        check_git_archive=args.check_git_archive,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())

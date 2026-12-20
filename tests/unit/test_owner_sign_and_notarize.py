"""Isolated offline unit & regression tests for owner opt-in signing and notarization.

Strictly mocks/isolates subprocess execution so NO real `codesign --sign`, NO real
`xcrun notarytool`, NO keychain access, and NO network calls can ever occur.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import build_beta_release as bbr  # noqa: E402
import verify_beta_candidate_bundle as vcb  # noqa: E402


FAKE_COMMIT = "a" * 40
FAKE_IDENTITY = "Developer ID Application: Placeholder Owner Corp (TEAM000001)"
FAKE_PROFILE = "owner-placeholder-notary-profile"
FAKE_SUBMISSION_ID = "-".join(["1" * 8, "2" * 4, "3" * 4, "4" * 4, "5" * 12])


def _make_mock_source_tree(root: Path, *, include_license: bool = True, empty_license: bool = False) -> Path:
    src = root / "mock_src"
    (src / "rust" / "crates" / "frehm-core").mkdir(parents=True)
    (src / "rust" / "crates" / "frehm-cli").mkdir(parents=True)
    (src / "packaging" / "beta").mkdir(parents=True)

    (src / "rust" / "crates" / "frehm-core" / "Cargo.toml").write_text(
        '[package]\nname = "frehm-core"\nversion = "0.1.0-beta.1"\n', encoding="utf-8"
    )
    (src / "rust" / "crates" / "frehm-cli" / "Cargo.toml").write_text(
        '[package]\nname = "frehm-cli"\nversion = "0.1.0-beta.1"\n', encoding="utf-8"
    )
    (src / "rust" / "Cargo.lock").write_text(
        '[[package]]\nname = "frehm-core"\nversion = "0.1.0-beta.1"\n\n'
        '[[package]]\nname = "frehm-cli"\nversion = "0.1.0-beta.1"\n',
        encoding="utf-8",
    )
    (src / "packaging" / "beta" / "install.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (src / "THIRD_PARTY_NOTICES.md").write_text("# Third-Party Notices\n", encoding="utf-8")
    if include_license:
        (src / "LICENSE").write_text("" if empty_license else "Example Owner License Text\n", encoding="utf-8")
    return src


def _archive_dir_to_tar(src_dir: Path, tar_path: Path) -> None:
    with tarfile.open(tar_path, "w") as tf:
        for item in sorted(src_dir.rglob("*")):
            tf.add(item, arcname=item.relative_to(src_dir).as_posix(), recursive=False)


class _IsolatedHarness:
    """Intercepts every subprocess call in build_beta_release without touching real OS signing/notary."""

    def __init__(
        self,
        mock_src: Path,
        *,
        sign_rc: int = 0,
        verify_rc: int = 0,
        second_verify_rc: int = 0,
        dv_output: str | None = None,
        otool_output: str | None = None,
        backends_rc: int = 0,
        backends_stdout: str = '{"ok": true, "backends": ["cpu"]}',
        notary_rc: int = 0,
        notary_stdout: str | None = None,
        mutate_binary_during_notary: bool = False,
    ) -> None:
        self.mock_src = mock_src
        self.sign_rc = sign_rc
        self.verify_rc = verify_rc
        self.second_verify_rc = second_verify_rc
        self.dv_output = (
            dv_output
            if dv_output is not None
            else (
                "Executable=/tmp/frehm\n"
                "Identifier=frehm\n"
                "Format=Mach-O thin (arm64)\n"
                "CodeDirectory v=20500 size=512 flags=0x10000(runtime) hashes=10+2\n"
                f"Authority={FAKE_IDENTITY}\n"
                "Authority=Developer ID Certification Authority\n"
                "Authority=Apple Root CA\n"
                "Timestamp=2026-12-20 14:00:00 +0000\n"
            )
        )
        self.otool_output = (
            otool_output
            if otool_output is not None
            else (
                "/tmp/frehm:\n"
                "\t/opt/homebrew/opt/ffmpeg/lib/libavformat.62.dylib (compatibility version 62.0.0)\n"
                "\t/opt/homebrew/opt/ffmpeg/lib/libavcodec.62.dylib (compatibility version 62.0.0)\n"
                "\t/opt/homebrew/opt/ffmpeg/lib/libavutil.60.dylib (compatibility version 60.0.0)\n"
                "\t/opt/homebrew/opt/ffmpeg/lib/libswscale.9.dylib (compatibility version 9.0.0)\n"
                "\t/opt/homebrew/opt/ffmpeg/lib/libswresample.6.dylib (compatibility version 6.0.0)\n"
                "\t/usr/lib/libSystem.B.dylib (compatibility version 1.0.0)\n"
            )
        )
        self.backends_rc = backends_rc
        self.backends_stdout = backends_stdout
        self.notary_rc = notary_rc
        self.notary_stdout = (
            notary_stdout
            if notary_stdout is not None
            else json.dumps({"id": FAKE_SUBMISSION_ID, "status": "Accepted", "message": "Processing complete"})
        )
        self.mutate_binary_during_notary = mutate_binary_during_notary
        self.calls: list[list[str]] = []
        self.verify_count = 0
        self.built_bin_path: Path | None = None
        self.submitted_zip_member_sha: str | None = None
        self.unsigned_bytes = b"UNSIGNED-FREHM-MACHO-BYTES-0001\n"
        self.signed_bytes = b"SIGNED-DEVELOPER-ID-FREHM-MACHO-BYTES-0002\n"

    def fake_run(self, cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        cmd_s = [str(c) for c in cmd]
        self.calls.append(cmd_s)

        if cmd_s[:2] == ["git", "archive"]:
            out_idx = cmd_s.index("-o") + 1
            _archive_dir_to_tar(self.mock_src, Path(cmd_s[out_idx]))
            return subprocess.CompletedProcess(cmd_s, 0, "", "")

        if cmd_s[:2] == ["cargo", "build"]:
            env = kwargs.get("env") or {}
            target_dir = Path(env["CARGO_TARGET_DIR"])
            bin_p = target_dir / "release" / "frehm"
            bin_p.parent.mkdir(parents=True, exist_ok=True)
            bin_p.write_bytes(self.unsigned_bytes)
            os.chmod(bin_p, 0o755)
            self.built_bin_path = bin_p
            return subprocess.CompletedProcess(cmd_s, 0, "", "")

        if cmd_s[0] == "codesign":
            if "--sign" in cmd_s:
                if self.sign_rc == 0:
                    target_bin = Path(cmd_s[-1])
                    target_bin.write_bytes(self.signed_bytes)
                return subprocess.CompletedProcess(cmd_s, self.sign_rc, "", "mock codesign sign")
            if "--verify" in cmd_s:
                self.verify_count += 1
                rc = self.verify_rc if self.verify_count == 1 else self.second_verify_rc
                return subprocess.CompletedProcess(cmd_s, rc, "", "mock codesign verify")
            if "-dv" in cmd_s:
                return subprocess.CompletedProcess(cmd_s, 0, "", self.dv_output)
            raise AssertionError(f"Unexpected codesign command: {cmd_s}")

        if cmd_s[:2] == ["xcrun", "notarytool"]:
            assert cmd_s[2] == "submit", f"Unexpected notarytool subcommand: {cmd_s}"
            zip_path = Path(cmd_s[3])
            assert zip_path.is_file(), f"Submitted ZIP missing: {zip_path}"
            with zipfile.ZipFile(zip_path, "r") as zf:
                names = zf.namelist()
                assert names == ["frehm"], f"Expected single 'frehm' member in ZIP, got {names}"
                self.submitted_zip_member_sha = hashlib.sha256(zf.read("frehm")).hexdigest()
            if self.mutate_binary_during_notary and self.built_bin_path is not None:
                self.built_bin_path.write_bytes(self.signed_bytes + b"TAMPERED")
            return subprocess.CompletedProcess(cmd_s, self.notary_rc, self.notary_stdout, "")

        if cmd_s[0] == "otool":
            return subprocess.CompletedProcess(cmd_s, 0, self.otool_output, "")

        if cmd_s[0] == "spctl":
            return subprocess.CompletedProcess(cmd_s, 3, "", "spctl mock")

        if cmd_s[0] == "rustc":
            return subprocess.CompletedProcess(cmd_s, 0, "rustc 1.92.0 (mock)", "")

        if cmd_s[0] == "ffmpeg":
            return subprocess.CompletedProcess(cmd_s, 0, "ffmpeg version 8.1.2 (mock)\n", "")

        if cmd_s[0] == "pkg-config":
            return subprocess.CompletedProcess(cmd_s, 0, "62.0.0\n", "")

        if len(cmd_s) == 2 and Path(cmd_s[0]).name == "frehm":
            if cmd_s[1] == "--version":
                return subprocess.CompletedProcess(cmd_s, 0, "frehm 0.1.0-beta.1\n", "")
            if cmd_s[1] == "backends":
                return subprocess.CompletedProcess(cmd_s, self.backends_rc, self.backends_stdout, "dyld mock err")

        raise AssertionError(f"Unexpected unmocked subprocess call: {cmd_s}")


def _patch_env(monkeypatch: pytest.MonkeyPatch, harness: _IsolatedHarness, *, sys_name: str = "Darwin", arch: str = "arm64") -> None:
    monkeypatch.setattr(bbr.subprocess, "run", harness.fake_run)
    monkeypatch.setattr(bbr, "_detect_git_provenance", lambda _root: (FAKE_COMMIT, False))
    monkeypatch.setattr(bbr.platform, "system", lambda: sys_name)
    monkeypatch.setattr(bbr.platform, "machine", lambda: arch)
    monkeypatch.setattr(bbr.platform, "platform", lambda: f"mock-{sys_name}-{arch}")
    monkeypatch.setattr(bbr, "REPO_ROOT", harness.mock_src)


def test_default_mode_never_signs_or_notarizes_even_with_env_vars(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No opt-in flag => ZERO codesign --sign and ZERO notarytool calls even if env vars exist."""
    mock_src = _make_mock_source_tree(tmp_path, include_license=True)
    harness = _IsolatedHarness(
        mock_src,
        dv_output="Signature=adhoc\n",
    )
    _patch_env(monkeypatch, harness)
    monkeypatch.setenv("CODESIGN_IDENTITY", FAKE_IDENTITY)
    monkeypatch.setenv("NOTARY_KEYCHAIN_PROFILE", FAKE_PROFILE)
    monkeypatch.setenv("APPLE_ID", "placeholder@example.invalid")

    out_dir = tmp_path / "unsigned_out"
    res = bbr.build_release_bundle(
        out_dir=out_dir,
        from_git_archive=True,
        prebuilt_bin=None,
        showcase_dir=None,
        include_showcase=False,
    )
    assert res["codesign"]["developer_id_signed"] is False
    assert res["codesign"]["notarized"] is False
    assert res["binary_sha256"] == hashlib.sha256(harness.unsigned_bytes).hexdigest()
    assert not any(c[0] == "codesign" and "--sign" in c for c in harness.calls)
    assert not any(c[:2] == ["xcrun", "notarytool"] for c in harness.calls)


def test_opt_in_preconditions_block_before_any_sign_or_notary_call(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Missing opt-in, bad identity, missing LICENSE, non-Darwin/arm64, prebuilt, non-archive all fail with 0 sign calls."""
    mock_src_no_lic = _make_mock_source_tree(tmp_path / "nolic", include_license=False)
    mock_src_empty_lic = _make_mock_source_tree(tmp_path / "emptylic", include_license=True, empty_license=True)
    mock_src_ok = _make_mock_source_tree(tmp_path / "ok", include_license=True)
    fake_prebuilt = tmp_path / "prebuilt_frehm"
    fake_prebuilt.write_bytes(b"prebuilt")

    cases = [
        ("identity_without_opt_in", mock_src_ok, "Darwin", "arm64", dict(from_git_archive=True, prebuilt_bin=None, owner_sign_and_notarize=False, codesign_identity=FAKE_IDENTITY, notary_keychain_profile=None)),
        ("profile_without_opt_in", mock_src_ok, "Darwin", "arm64", dict(from_git_archive=True, prebuilt_bin=None, owner_sign_and_notarize=False, codesign_identity=None, notary_keychain_profile=FAKE_PROFILE)),
        ("missing_identity", mock_src_ok, "Darwin", "arm64", dict(from_git_archive=True, prebuilt_bin=None, owner_sign_and_notarize=True, codesign_identity=None, notary_keychain_profile=FAKE_PROFILE)),
        ("missing_profile", mock_src_ok, "Darwin", "arm64", dict(from_git_archive=True, prebuilt_bin=None, owner_sign_and_notarize=True, codesign_identity=FAKE_IDENTITY, notary_keychain_profile=None)),
        ("adhoc_identity_forbidden", mock_src_ok, "Darwin", "arm64", dict(from_git_archive=True, prebuilt_bin=None, owner_sign_and_notarize=True, codesign_identity="-", notary_keychain_profile=FAKE_PROFILE)),
        ("non_dev_id_identity", mock_src_ok, "Darwin", "arm64", dict(from_git_archive=True, prebuilt_bin=None, owner_sign_and_notarize=True, codesign_identity="Apple Development: Someone", notary_keychain_profile=FAKE_PROFILE)),
        ("bad_timeout", mock_src_ok, "Darwin", "arm64", dict(from_git_archive=True, prebuilt_bin=None, owner_sign_and_notarize=True, codesign_identity=FAKE_IDENTITY, notary_keychain_profile=FAKE_PROFILE, notary_timeout="0m")),
        ("non_darwin", mock_src_ok, "Linux", "x86_64", dict(from_git_archive=True, prebuilt_bin=None, owner_sign_and_notarize=True, codesign_identity=FAKE_IDENTITY, notary_keychain_profile=FAKE_PROFILE)),
        ("non_arm64", mock_src_ok, "Darwin", "x86_64", dict(from_git_archive=True, prebuilt_bin=None, owner_sign_and_notarize=True, codesign_identity=FAKE_IDENTITY, notary_keychain_profile=FAKE_PROFILE)),
        ("prebuilt_forbidden", mock_src_ok, "Darwin", "arm64", dict(from_git_archive=False, prebuilt_bin=fake_prebuilt, owner_sign_and_notarize=True, codesign_identity=FAKE_IDENTITY, notary_keychain_profile=FAKE_PROFILE)),
        ("non_archive_forbidden", mock_src_ok, "Darwin", "arm64", dict(from_git_archive=False, prebuilt_bin=None, owner_sign_and_notarize=True, codesign_identity=FAKE_IDENTITY, notary_keychain_profile=FAKE_PROFILE)),
        ("missing_license", mock_src_no_lic, "Darwin", "arm64", dict(from_git_archive=True, prebuilt_bin=None, owner_sign_and_notarize=True, codesign_identity=FAKE_IDENTITY, notary_keychain_profile=FAKE_PROFILE)),
        ("empty_license", mock_src_empty_lic, "Darwin", "arm64", dict(from_git_archive=True, prebuilt_bin=None, owner_sign_and_notarize=True, codesign_identity=FAKE_IDENTITY, notary_keychain_profile=FAKE_PROFILE)),
    ]

    for label, src, sys_name, arch, kwargs in cases:
        harness = _IsolatedHarness(src)
        _patch_env(monkeypatch, harness, sys_name=sys_name, arch=arch)
        out_dir = tmp_path / f"out_{label}"
        with pytest.raises(RuntimeError):
            bbr.build_release_bundle(out_dir=out_dir, showcase_dir=None, include_showcase=False, **kwargs)
        assert not any(c[0] == "codesign" and "--sign" in c for c in harness.calls), f"{label} unexpectedly called codesign --sign"
        assert not any(c[:2] == ["xcrun", "notarytool"] for c in harness.calls), f"{label} unexpectedly called notarytool"
        assert not (out_dir / "SHA256SUMS").exists(), f"{label} unexpectedly wrote SHA256SUMS"


def test_opt_in_owner_sign_and_notarize_happy_path_order_integrity_and_deidentification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify exact command order, signed binary packaging, byte identity, and zero leaked identity/profile/logs."""
    mock_src = _make_mock_source_tree(tmp_path, include_license=True)
    harness = _IsolatedHarness(mock_src)
    _patch_env(monkeypatch, harness)

    out_dir = tmp_path / "signed_out"
    res = bbr.build_release_bundle(
        out_dir=out_dir,
        from_git_archive=True,
        prebuilt_bin=None,
        showcase_dir=None,
        include_showcase=False,
        owner_sign_and_notarize=True,
        codesign_identity=FAKE_IDENTITY,
        notary_keychain_profile=FAKE_PROFILE,
        notary_timeout="20m",
    )

    signed_sha = hashlib.sha256(harness.signed_bytes).hexdigest()
    assert res["binary_sha256"] == signed_sha
    assert harness.submitted_zip_member_sha == signed_sha

    # Verify strict execution sequence:
    # cargo build -> codesign --sign (--options runtime --timestamp, NO --entitlements)
    # -> codesign --verify -> codesign -dv -> otool -L -> frehm --version -> frehm backends
    # -> xcrun notarytool submit (--keychain-profile --wait --timeout --output-format json)
    # -> post-notary codesign --verify
    def first_idx(pred) -> int:
        for i, c in enumerate(harness.calls):
            if pred(c):
                return i
        raise AssertionError("Expected command not found in harness.calls")

    idx_cargo = first_idx(lambda c: c[:2] == ["cargo", "build"])
    idx_sign = first_idx(lambda c: c[0] == "codesign" and "--sign" in c)
    idx_ver1 = first_idx(lambda c: c[0] == "codesign" and "--verify" in c)
    idx_dv = first_idx(lambda c: c[0] == "codesign" and "-dv" in c)
    idx_otool = first_idx(lambda c: c[0] == "otool")
    idx_backends = first_idx(lambda c: len(c) == 2 and Path(c[0]).name == "frehm" and c[1] == "backends")
    idx_notary = first_idx(lambda c: c[:2] == ["xcrun", "notarytool"])
    idx_ver2 = max(i for i, c in enumerate(harness.calls) if c[0] == "codesign" and "--verify" in c)

    assert idx_cargo < idx_sign < idx_ver1 < idx_dv < idx_otool < idx_backends < idx_notary < idx_ver2

    sign_cmd = harness.calls[idx_sign]
    assert "--options" in sign_cmd and "runtime" in sign_cmd
    assert "--timestamp" in sign_cmd
    assert "--entitlements" not in sign_cmd
    assert FAKE_IDENTITY in sign_cmd

    notary_cmd = harness.calls[idx_notary]
    assert "--keychain-profile" in notary_cmd and FAKE_PROFILE in notary_cmd
    assert "--wait" in notary_cmd
    assert "--timeout" in notary_cmd and "20m" in notary_cmd
    assert "--output-format" in notary_cmd and "json" in notary_cmd
    for forbidden_secret_flag in ("--password", "--apple-id", "--key", "--team-id"):
        assert forbidden_secret_flag not in notary_cmd

    # Verify manifest codesign metadata is factual, de-identified, and does NOT claim stapling or 2nd-Mac Gatekeeper
    cs = res["codesign"]
    assert cs["developer_id_signed"] is True
    assert cs["adhoc_only"] is False
    assert cs["hardened_runtime"] is True
    assert cs["secure_timestamp"] is True
    assert cs["notarized"] is True
    assert cs["notarization_status"] == "Accepted"
    assert cs["stapled"] is False
    assert cs["separate_mac_gatekeeper_verified"] is False

    # Verify NO identity, NO keychain profile alias, NO submission ID, NO raw logs leaked into public files!
    manifest_text = (out_dir / "BUILD_MANIFEST.json").read_text(encoding="utf-8")
    sums_text = (out_dir / "SHA256SUMS").read_text(encoding="utf-8")
    for leaked in (FAKE_IDENTITY, "TEAM000001", FAKE_PROFILE, FAKE_SUBMISSION_ID, "Processing complete"):
        assert leaked not in manifest_text, f"Leaked {leaked!r} into BUILD_MANIFEST.json"
        assert leaked not in sums_text, f"Leaked {leaked!r} into SHA256SUMS"

    # Verify packaged tarball contains exact signed binary & LICENSE
    tar_p = out_dir / res["tarball_name"]
    with tarfile.open(tar_p, "r:gz") as tf:
        bin_m = [m for m in tf.getmembers() if m.name.endswith("/bin/frehm")][0]
        tar_bin_sha = hashlib.sha256(tf.extractfile(bin_m).read()).hexdigest()
        assert tar_bin_sha == signed_sha
        readme_m = [m for m in tf.getmembers() if m.name.endswith("/README_INSTALL.txt")][0]
        readme_text = tf.extractfile(readme_m).read().decode("utf-8")
        for leaked in (FAKE_IDENTITY, FAKE_PROFILE, FAKE_SUBMISSION_ID):
            assert leaked not in readme_text

    # Verify verify_beta_candidate_bundle still keeps public_release_approval OUT_OF_SCOPE
    v_res = vcb.verify_bundle(
        release_dir=out_dir,
        require_showcase=False,
        require_license=True,
        expected_commit=FAKE_COMMIT,
        source_root=mock_src,
    )
    assert v_res["ok"] is True
    assert v_res["developer_id_signed"] is True
    assert v_res["notarized"] is True
    assert v_res["public_release_approval"] == "OUT_OF_SCOPE_REQUIRES_EXTERNAL_AND_OWNER_VERIFICATION"
    assert "full_beta_release_verified" not in v_res


@pytest.mark.parametrize(
    "case_name,harness_kwargs",
    [
        ("codesign_sign_fails", dict(sign_rc=1)),
        ("codesign_verify_fails", dict(verify_rc=1)),
        ("adhoc_signature_detected", dict(dv_output="Signature=adhoc\nflags=0x10000(runtime)\nTimestamp=2026-12-20\n")),
        ("missing_hardened_runtime", dict(dv_output=f"Authority={FAKE_IDENTITY}\nflags=0x0(none)\nTimestamp=2026-12-20\n")),
        ("missing_secure_timestamp", dict(dv_output=f"Authority={FAKE_IDENTITY}\nflags=0x10000(runtime)\nTimestamp=none\n")),
        ("signed_binary_fails_backends_dyld", dict(backends_rc=134, backends_stdout="")),
        ("missing_required_libav_link", dict(otool_output="/tmp/frehm:\n\t/usr/lib/libSystem.B.dylib\n")),
        ("notarytool_nonzero_network_timeout", dict(notary_rc=1, notary_stdout='{"status":"In Progress"}')),
        ("notarytool_rejected_status", dict(notary_rc=0, notary_stdout=json.dumps({"id": FAKE_SUBMISSION_ID, "status": "Invalid"}))),
        ("notarytool_malformed_json", dict(notary_rc=0, notary_stdout="NOT-JSON-OUTPUT")),
        ("binary_bytes_mutated_during_notary", dict(mutate_binary_during_notary=True)),
        ("post_notary_verify_fails", dict(second_verify_rc=1)),
    ],
)
def test_opt_in_owner_sign_and_notarize_failures_abort_without_producing_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case_name: str, harness_kwargs: dict[str, Any]
) -> None:
    """Every failure during signing, verification, execution, notarization, or byte re-check aborts cleanly."""
    mock_src = _make_mock_source_tree(tmp_path / case_name, include_license=True)
    harness = _IsolatedHarness(mock_src, **harness_kwargs)
    _patch_env(monkeypatch, harness)

    out_dir = tmp_path / f"fail_{case_name}"
    with pytest.raises(RuntimeError):
        bbr.build_release_bundle(
            out_dir=out_dir,
            from_git_archive=True,
            prebuilt_bin=None,
            showcase_dir=None,
            include_showcase=False,
            owner_sign_and_notarize=True,
            codesign_identity=FAKE_IDENTITY,
            notary_keychain_profile=FAKE_PROFILE,
        )
    assert not (out_dir / "SHA256SUMS").exists()
    assert not (out_dir / "BUILD_MANIFEST.json").exists()
    assert not list(out_dir.glob("*.tar.gz")) if out_dir.exists() else True


def test_verifier_rejects_contradictory_notarized_manifest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A manifest claiming notarized=true while adhoc/unsigned/unlicensed MUST fail verification."""
    mock_src = _make_mock_source_tree(tmp_path, include_license=False)
    harness = _IsolatedHarness(mock_src, dv_output="Signature=adhoc\n")
    _patch_env(monkeypatch, harness)

    out_dir = tmp_path / "contradictory_out"
    bbr.build_release_bundle(
        out_dir=out_dir,
        from_git_archive=True,
        prebuilt_bin=None,
        showcase_dir=None,
        include_showcase=False,
    )
    m_path = out_dir / "BUILD_MANIFEST.json"
    m = json.loads(m_path.read_text(encoding="utf-8"))
    m["codesign"]["notarized"] = True
    m_path.write_text(json.dumps(m, indent=2) + "\n", encoding="utf-8")
    sums_lines = []
    for raw in (out_dir / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
        if raw.strip():
            _, fname = raw.split(None, 1)
            sums_lines.append(f"{hashlib.sha256((out_dir / fname).read_bytes()).hexdigest()}  {fname}")
    (out_dir / "SHA256SUMS").write_text("\n".join(sums_lines) + "\n", encoding="utf-8")

    v_res = vcb.verify_bundle(
        release_dir=out_dir,
        require_showcase=False,
        expected_commit=FAKE_COMMIT,
        source_root=mock_src,
    )
    assert v_res["ok"] is False
    assert any("Inconsistent manifest" in e for e in v_res["errors"])

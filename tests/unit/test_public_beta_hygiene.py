"""Regression hygiene tests for Frehm public beta files (Section A3 & Follow-up #4).

- Uses generalized patterns (no hardcoded personal usernames or historical session IDs).
- Does NOT exclude itself from scanning.
- Works both in a git checkout (tracked + untracked public files, plus `git archive HEAD`)
  and in a `.git`-less extracted source distribution.
"""

from __future__ import annotations

import re
import subprocess
import tarfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

PERSONAL_PATH_RE = re.compile(
    r"(?:/Users/|/home/|C:\\Users\\)[A-Za-z0-9._-]+"
)
INTERNAL_TOOL_PATH_RE = re.compile(r"\.gemini/" + r"antigravity/brain/")
UUID_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
    flags=re.IGNORECASE,
)
SECRET_RE = re.compile(
    r"(?:AKIA[0-9A-Z]{16}|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
    r"sk-[A-Za-z0-9]{20,}|xox[baprs]-[A-Za-z0-9-]{10,}|"
    r"BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY)"
)
DISALLOWED_PUBLIC_MEDIA_EXTS = {
    ".mp4",
    ".mov",
    ".mkv",
    ".wav",
    ".avi",
    ".webm",
    ".m4v",
    ".raw",
    ".yuv",
    ".mp3",
    ".m4a",
    ".aac",
    ".flac",
    ".ogg",
    ".opus",
}
DISALLOWED_SENSITIVE_EXTS = {
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".p8",
    ".cer",
    ".crt",
    ".der",
    ".jks",
    ".keystore",
    ".mobileprovision",
    ".provisionprofile",
}
ALLOWED_ENV_EXAMPLE_NAMES = {
    ".env.example",
    ".env.sample",
    ".env.template",
}
DISALLOWED_LOCAL_REPORT_NAMES = {
    "rust_ci_gate_report.json",
    "ci_gate_report.json",
    "bundle_verification.json",
}
PRIVATE_OR_BUILD_TOP_DIRS = {
    ".git",
    ".omx",
    "audit_submission",
    "runs",
    ".venv",
    "venv",
    "fixtures_cache",
    "hidden_tests",
    "dist",
    "build",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".claude",
    ".codex",
    ".cursor",
    ".gemini",
    ".idea",
    ".vscode",
    ".windsurf",
    ".agent",
    ".agents",
}
FORBIDDEN_PRIVATE_ROOT_DIRS = {
    ".omx",
    "audit_submission",
    "runs",
    "hidden_tests",
    ".venv",
    "venv",
    ".claude",
    ".codex",
    ".cursor",
    ".gemini",
    ".idea",
    ".vscode",
    ".windsurf",
    ".agent",
    ".agents",
}

# Only unit tests that explicitly construct synthetic redaction fixtures.
SECRET_FIXTURE_ALLOWLIST = {
    "tests/unit/test_evidence.py",
}


def iter_public_files(root: Path) -> list[Path]:
    """Return public files under `root`, working with or without `.git`."""
    git_marker = root / ".git"
    if git_marker.exists():
        # Include both tracked files and untracked non-ignored files so new public files
        # are checked even before `git add`.
        proc = subprocess.run(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            cwd=str(root),
            capture_output=True,
            text=True,
            check=True,
        )
        out: list[Path] = []
        for rel in proc.stdout.split("\0"):
            if not rel:
                continue
            parts = Path(rel).parts
            if parts and parts[0] in PRIVATE_OR_BUILD_TOP_DIRS:
                continue
            if len(parts) >= 2 and parts[0] == "rust" and parts[1] == "target":
                continue
            p = root / rel
            if p.is_file():
                out.append(p)
        return sorted(set(out))

    # `.git`-less source tarball / extracted archive walk
    out = []
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        rel_parts = p.relative_to(root).parts
        if any(part in PRIVATE_OR_BUILD_TOP_DIRS for part in rel_parts):
            continue
        if len(rel_parts) >= 2 and rel_parts[0] == "rust" and rel_parts[1] == "target":
            continue
        out.append(p)
    return out


def scan_text_for_hygiene_issues(text: str, *, check_secrets: bool = True) -> list[tuple[int, str]]:
    """Return list of `(line_number, issue_kind)` hits in `text`."""
    hits: list[tuple[int, str]] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        if PERSONAL_PATH_RE.search(line):
            hits.append((lineno, "personal_home_path"))
        if INTERNAL_TOOL_PATH_RE.search(line):
            hits.append((lineno, "internal_tool_path"))
        if UUID_RE.search(line):
            hits.append((lineno, "uuid_identifier"))
        if check_secrets and SECRET_RE.search(line):
            hits.append((lineno, "secret_pattern"))
    return hits


def scan_directory_hygiene(root: Path) -> dict[str, list[str]]:
    path_and_id_hits: list[str] = []
    secret_hits: list[str] = []
    media_hits: list[str] = []
    lock_hits: list[str] = []
    forbidden_private_hits: list[str] = []
    sensitive_file_hits: list[str] = []

    # Check for forbidden private root directories regardless of file contents:
    # - In a git checkout: fail if ANY tracked file lives under FORBIDDEN_PRIVATE_ROOT_DIRS
    #   (untracked/ignored local operational files remain allowed for local dev).
    # - In a `.git`-less tree (source archive / release extract): fail if ANY file or dir
    #   exists under FORBIDDEN_PRIVATE_ROOT_DIRS!
    if (root / ".git").exists():
        proc = subprocess.run(
            ["git", "ls-files", "-z"],
            cwd=str(root),
            capture_output=True,
            text=True,
            check=True,
        )
        for rel in proc.stdout.split("\0"):
            if not rel:
                continue
            parts = Path(rel).parts
            if parts and parts[0] in FORBIDDEN_PRIVATE_ROOT_DIRS:
                forbidden_private_hits.append(rel)
    else:
        for p in sorted(root.rglob("*")):
            rel = p.relative_to(root)
            if rel.parts and rel.parts[0] in FORBIDDEN_PRIVATE_ROOT_DIRS:
                forbidden_private_hits.append(rel.as_posix())

    for fp in iter_public_files(root):
        rel = fp.relative_to(root).as_posix()
        lname = fp.name.lower()
        lsuf = fp.suffix.lower()
        if (
            (lname == ".env" or (lname.startswith(".env.") and lname not in ALLOWED_ENV_EXAMPLE_NAMES))
            or lsuf in DISALLOWED_SENSITIVE_EXTS
            or ("credentials" in lname and lsuf == ".json")
            or lname.endswith(".secret")
            or ".secret." in lname
            or lname in DISALLOWED_LOCAL_REPORT_NAMES
            or lname in ("id_rsa", "id_ed25519", ".netrc", ".npmrc", ".pypirc")
        ):
            sensitive_file_hits.append(rel)
            continue
        if lsuf in DISALLOWED_PUBLIC_MEDIA_EXTS:
            media_hits.append(rel)
            continue
        if fp.name.endswith(".lock") and fp.name not in ("Cargo.lock", "requirements.lock"):
            lock_hits.append(rel)
        try:
            text = fp.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        check_secrets = rel not in SECRET_FIXTURE_ALLOWLIST
        for lineno, kind in scan_text_for_hygiene_issues(text, check_secrets=check_secrets):
            entry = f"{rel}:{lineno} ({kind})"
            if kind == "secret_pattern":
                secret_hits.append(entry)
            else:
                path_and_id_hits.append(entry)

    return {
        "path_and_id_hits": path_and_id_hits,
        "secret_hits": secret_hits,
        "media_hits": media_hits,
        "lock_hits": lock_hits,
        "forbidden_private_hits": forbidden_private_hits,
        "sensitive_file_hits": sensitive_file_hits,
    }


def test_scanner_catches_synthetic_hygiene_violations() -> None:
    # Construct synthetic test strings dynamically so this test file itself stays 100% clean.
    fake_mac_path = "/" + "Us" + "ers/" + "alice" + "/project/file.txt"
    fake_lin_path = "/" + "ho" + "me/" + "bob" + "/work"
    fake_uuid = "-".join(["11111111", "2222", "4333", "8444", "555555555555"])
    fake_tool_path = "." + "gem" + "ini/anti" + "gravity/br" + "ain/sample"
    fake_secret = "gh" + "p_" + ("A" * 24)

    sample = "\n".join([fake_mac_path, fake_lin_path, fake_uuid, fake_tool_path, fake_secret])
    hits = scan_text_for_hygiene_issues(sample)
    kinds = {kind for _, kind in hits}
    assert kinds == {"personal_home_path", "internal_tool_path", "uuid_identifier", "secret_pattern"}


def test_public_files_have_no_personal_paths_uuids_secrets_or_media() -> None:
    res = scan_directory_hygiene(REPO_ROOT)
    assert not res["forbidden_private_hits"], f"Forbidden private directories tracked/shipped: {res['forbidden_private_hits']}"
    assert not res["sensitive_file_hits"], f"Disallowed sensitive/env/key/cert/report files found: {res['sensitive_file_hits']}"
    assert not res["path_and_id_hits"], f"Personal paths or UUIDs found: {res['path_and_id_hits']}"
    assert not res["secret_hits"], f"Secret patterns found: {res['secret_hits']}"
    assert not res["media_hits"], f"Disallowed media binaries found: {res['media_hits']}"
    assert not res["lock_hits"], f"Stray lock files found: {res['lock_hits']}"


def test_gitless_extracted_source_tree_hygiene_walk(tmp_path: Path) -> None:
    """Verify the scanner operates meaningfully on a `.git`-less directory tree."""
    clean_tree = tmp_path / "src_dist"
    (clean_tree / "docs").mkdir(parents=True)
    (clean_tree / "docs" / "ok.md").write_text("# Clean doc\n", encoding="utf-8")
    assert not (clean_tree / ".git").exists()
    res_clean = scan_directory_hygiene(clean_tree)
    assert all(len(v) == 0 for v in res_clean.values())

    bad_tree = tmp_path / "dirty_dist"
    bad_tree.mkdir()
    bad_line = "path=" + "/" + "Us" + "ers/" + "example" + "/repo\n"
    (bad_tree / "한글 leak.txt").write_text(bad_line, encoding="utf-8")
    res_bad = scan_directory_hygiene(bad_tree)
    assert len(res_bad["path_and_id_hits"]) == 1


def test_followup6_forbidden_private_dirs_blocked_in_gitless_and_tracked_git(tmp_path: Path) -> None:
    """Follow-up 6: `.omx/` and `audit_submission/` MUST fail hygiene when present in a
    `.git`-less source archive OR tracked in git — EVEN IF their file contents are 100% clean!
    Untracked/ignored local operational files in a developer git checkout remain allowed.
    """
    # 0) Verify root .gitignore excludes /.omx/ and /audit_submission/
    gi = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
    gi_lines = [ln.strip() for ln in gi.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    assert ".omx/" in gi_lines or "/.omx/" in gi_lines, ".omx/ missing from .gitignore"
    assert "audit_submission/" in gi_lines or "/audit_submission/" in gi_lines, "audit_submission/ missing from .gitignore"

    # 1) Mock `.git`-less archive containing clean `.omx/` and `audit_submission/` files -> MUST FAIL!
    for private_dir in (".omx", "audit_submission"):
        mock_arch = tmp_path / f"arch_{private_dir.strip('.')}"
        (mock_arch / private_dir).mkdir(parents=True)
        (mock_arch / private_dir / "clean_note.md").write_text("completely clean text\n", encoding="utf-8")
        res = scan_directory_hygiene(mock_arch)
        assert res.get("forbidden_private_hits"), f"Expected forbidden_private_hits for {private_dir} in gitless archive: {res}"

    # 2) Mock git repo: untracked+ignored `.omx/` allowed, but tracked `.omx/` or `audit_submission/` MUST FAIL!
    mock_git = tmp_path / "mock_git_repo"
    mock_git.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=str(mock_git), check=True)
    (mock_git / ".gitignore").write_text("/.omx/\n/audit_submission/\n", encoding="utf-8")
    (mock_git / "README.md").write_text("# Clean\n", encoding="utf-8")
    (mock_git / ".omx").mkdir()
    (mock_git / ".omx" / "local_draft.md").write_text("local operational note\n", encoding="utf-8")
    (mock_git / "audit_submission").mkdir()
    (mock_git / "audit_submission" / "local_audit.txt").write_text("local audit note\n", encoding="utf-8")
    subprocess.run(["git", "add", ".gitignore", "README.md"], cwd=str(mock_git), check=True)

    res_untracked = scan_directory_hygiene(mock_git)
    assert not res_untracked.get("forbidden_private_hits"), f"Untracked ignored dirs should be allowed: {res_untracked}"
    assert (mock_git / ".omx" / "local_draft.md").is_file()

    # Force-track a clean file inside `.omx/` -> MUST FAIL!
    subprocess.run(["git", "add", "-f", ".omx/local_draft.md"], cwd=str(mock_git), check=True)
    res_tracked = scan_directory_hygiene(mock_git)
    assert res_tracked.get("forbidden_private_hits"), f"Tracked .omx/ file MUST fail hygiene: {res_tracked}"


def test_git_archive_head_hygiene_when_clean(tmp_path: Path) -> None:
    """When working tree matches HEAD (no pending hygiene commits), verify `git archive HEAD` is clean."""
    if not (REPO_ROOT / ".git").exists():
        return
    # Skip only while local sanitization edits have not yet been committed to HEAD.
    diff_out = subprocess.run(
        ["git", "status", "--porcelain", "docs/", "scripts/", "tests/"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    if diff_out:
        return

    tar_path = tmp_path / "head.tar"
    subprocess.run(
        ["git", "archive", "--format=tar", "-o", str(tar_path), "HEAD"],
        cwd=str(REPO_ROOT),
        check=True,
    )
    extracted = tmp_path / "extracted"
    extracted.mkdir()
    with tarfile.open(tar_path, "r") as tf:
        tf.extractall(extracted)
    assert not (extracted / ".git").exists()
    res = scan_directory_hygiene(extracted)
    assert all(len(v) == 0 for v in res.values()), f"git archive HEAD hygiene failed: {res}"


def test_public_beta_markdown_links_and_claims() -> None:
    """Verify all local relative markdown links resolve and no unsubstantiated timing claims remain."""
    doc_files = [
        REPO_ROOT / "README.md",
        REPO_ROOT / "CONTRIBUTING.md",
        REPO_ROOT / "SECURITY.md",
        REPO_ROOT / "THIRD_PARTY_NOTICES.md",
        REPO_ROOT / "docs" / "license_ko.md",
        REPO_ROOT / "docs" / "frehm_quickstart_ko.md",
        REPO_ROOT / "docs" / "frehm_quickstart_en.md",
        REPO_ROOT / "docs" / "dev_internal_migration_notes.md",
        REPO_ROOT / "docs" / "public_beta_scope_and_rights.md",
        REPO_ROOT / "docs" / "public_beta_support_and_rollback.md",
        REPO_ROOT / "docs" / "public_beta_release_draft.md",
        REPO_ROOT / "docs" / "public_beta_readiness_and_pilot.md",
        REPO_ROOT / "docs" / "public_beta_second_mac_rehearsal.md",
        REPO_ROOT / "examples" / "README.md",
    ]
    link_re = re.compile(r"\[[^\]]+\]\(([^)]+)\)")
    broken: list[str] = []
    for f in doc_files:
        assert f.is_file(), f"Missing expected public doc: {f}"
        text = f.read_text(encoding="utf-8")
        assert "1초 만에" not in text, f"Unsubstantiated timing claim found in {f}"
        for lineno, line in enumerate(text.splitlines(), start=1):
            for m in link_re.finditer(line):
                href = m.group(1).strip()
                if href.startswith(("http://", "https://", "mailto:", "#")):
                    continue
                path_part = href.split("#", 1)[0]
                if not path_part:
                    continue
                target = (f.parent / path_part).resolve()
                if not target.exists():
                    broken.append(f"{f.relative_to(REPO_ROOT)}:{lineno} -> {href}")
    assert not broken, f"Broken markdown links: {broken}"


def test_followup11_gitignore_blocks_sensitive_artifacts_and_preserves_public_files() -> None:
    """Verify `.gitignore` excludes secrets, env, certs/keys, IDE/AI tools, local media/caches,
    and build/CI reports while preserving example env files, sources, docs, lockfiles, and screenshots.
    """
    if not (REPO_ROOT / ".git").exists():
        return

    should_ignore = [
        ".env",
        ".env.local",
        ".env.production",
        "certs/dev.pem",
        "keys/signing.p12",
        "keys/release.pfx",
        "keys/AuthKey.p8",
        "keys/priv.key",
        "profile/dev.mobileprovision",
        "secrets/app.secret.json",
        ".idea/workspace.xml",
        ".vscode/settings.json",
        ".omx/state/note.md",
        ".claude/settings.json",
        ".codex/config.toml",
        ".cursor/rules.md",
        ".gemini/settings.json",
        "audit_submission/report.md",
        "runs/public-beta/out.json",
        ".frehm_cache/chunk0.bin",
        "local_clip.mp4",
        "voice.wav",
        "bgm.mp3",
        "rust/target/release/frehm",
        "rust_ci_gate_report.json",
        "bundle_verification.json",
        "debug.log",
        ".venv/bin/python",
        ".DS_Store",
    ]
    should_keep = [
        ".env.example",
        ".env.sample",
        ".env.template",
        "README.md",
        "Dockerfile",
        "docker/oss_compare/Dockerfile",
        "rust/Cargo.toml",
        "rust/Cargo.lock",
        "rust/crates/frehm-core/src/lib.rs",
        "requirements.lock",
        "docs/frehm_quickstart_ko.md",
        "docs/images/showcase_before_39000.png",
        "ci/perf_quality_baseline.json",
        "scripts/source_preview.sh",
        "examples/edit_my_video.sh",
    ]

    p_ign = subprocess.run(
        ["git", "check-ignore", "--no-index", "--stdin"],
        cwd=str(REPO_ROOT),
        input="\n".join(should_ignore) + "\n",
        capture_output=True,
        text=True,
    )
    ignored_set = {ln.strip() for ln in p_ign.stdout.splitlines() if ln.strip()}
    missing_ignores = [p for p in should_ignore if p not in ignored_set]
    assert not missing_ignores, f"Paths NOT ignored by .gitignore: {missing_ignores}"

    p_keep = subprocess.run(
        ["git", "check-ignore", "--no-index", "--stdin"],
        cwd=str(REPO_ROOT),
        input="\n".join(should_keep) + "\n",
        capture_output=True,
        text=True,
    )
    wrongly_ignored = [ln.strip() for ln in p_keep.stdout.splitlines() if ln.strip()]
    assert not wrongly_ignored, f"Public/example files WRONGLY ignored by .gitignore: {wrongly_ignored}"

    # Verify zero currently tracked repository files are accidentally ignored
    p_tracked = subprocess.run(
        ["git", "ls-files", "-c", "-i", "--exclude-per-directory=.gitignore"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=True,
    )
    assert not p_tracked.stdout.strip(), f"Tracked files matched by .gitignore:\n{p_tracked.stdout}"


def test_docker_context_has_only_explicit_build_inputs() -> None:
    """Check the small set of allowed patterns. The Docker build itself runs in CI."""
    from pathlib import PurePosixPath

    lines = (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    rules = [line.strip() for line in lines if line.strip() and not line.startswith("#")]
    assert rules.pop(0) == "**"
    assert all(rule.startswith("!") and "**" not in rule for rule in rules)
    patterns = {rule[1:] for rule in rules}
    assert {p for p in patterns if "*" in p} == {
        "rust/crates/frehm-core/src/*.rs",
        "rust/crates/frehm-cli/src/*.rs",
    }
    required = {
        "LICENSE", "THIRD_PARTY_NOTICES.md", "Dockerfile", "docker/oss_compare/Dockerfile",
        "scripts/source_preview.sh", "examples/edit_my_video.sh",
    }
    required.update(p.relative_to(REPO_ROOT).as_posix() for p in iter_public_files(REPO_ROOT)
                    if p.is_relative_to(REPO_ROOT / "rust"))
    for name in required:
        assert any(PurePosixPath("/" + name).match("/" + pat) for pat in patterns), name
    assert all(p in required or "*" in p for p in patterns)


def test_force_added_private_files_and_personal_paths_caught_by_hygiene(tmp_path: Path) -> None:
    """Verify `scan_directory_hygiene` catches force-added private AI/IDE dirs, env/key/cert files,
    and personal paths, while permitting clean `.env.example` placeholder files.
    """
    mock_git = tmp_path / "mock_force_add"
    mock_git.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=str(mock_git), check=True)
    (mock_git / ".gitignore").write_text((REPO_ROOT / ".gitignore").read_text(encoding="utf-8"), encoding="utf-8")
    (mock_git / ".env.example").write_text("FREHM_LOG_LEVEL=info\n", encoding="utf-8")
    subprocess.run(["git", "add", ".gitignore", ".env.example"], cwd=str(mock_git), check=True)

    res_clean = scan_directory_hygiene(mock_git)
    assert all(len(v) == 0 for v in res_clean.values()), f"Clean repo with .env.example should pass: {res_clean}"

    # Force-add sensitive files, private AI/IDE dirs, and a personal path
    (mock_git / ".env").write_text("SECRET_MODE=1\n", encoding="utf-8")
    (mock_git / "keys").mkdir()
    (mock_git / "keys" / "cert.p12").write_bytes(b"FAKE-P12-BYTES")
    (mock_git / ".claude").mkdir()
    (mock_git / ".claude" / "local.md").write_text("clean text\n", encoding="utf-8")
    (mock_git / "한글 leak.txt").write_text("dir=" + "/" + "Us" + "ers/" + "devuser" + "/work\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "-f", ".env", "keys/cert.p12", ".claude/local.md", "한글 leak.txt"],
        cwd=str(mock_git),
        check=True,
    )

    res_bad = scan_directory_hygiene(mock_git)
    assert any(".claude/local.md" in h for h in res_bad["forbidden_private_hits"]), res_bad
    assert any(".env" in h for h in res_bad["sensitive_file_hits"]), res_bad
    assert any("keys/cert.p12" in h for h in res_bad["sensitive_file_hits"]), res_bad
    assert any("한글 leak.txt" in h for h in res_bad["path_and_id_hits"]), res_bad

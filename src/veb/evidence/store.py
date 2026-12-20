"""T08 Atomic evidence storage, secret redaction, SHA256SUMS sealing, and integrity checks."""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

REQUIRED_EVIDENCE_FILES = (
    "plan.json",
    "env.json",
    "commands.json",
    "events.jsonl",
    "metrics.json",
    "verdict.json",
    "stderr.log",
)

_SECRET_PATTERNS = (
    # KEY=VALUE style secrets
    re.compile(
        r"(?i)(\b[A-Z0-9_]*(?:API_KEY|SECRET|TOKEN|PASSWORD|PASSWD|AUTH)[A-Z0-9_]*\s*[=:]\s*)([^\s'\"`,;]+)"
    ),
    # Bearer tokens
    re.compile(r"(?i)(Bearer\s+)([A-Za-z0-9\-._~+/]+=*)"),
    # Common sk- style API keys
    re.compile(r"\b(sk-[A-Za-z0-9_\-]{12,})\b"),
)


def redact_secrets(text: str) -> str:
    """Mask potential API keys, bearer tokens, and passwords in logs or command dumps."""
    out = text
    out = _SECRET_PATTERNS[1].sub(r"\1[REDACTED]", out)
    out = _SECRET_PATTERNS[0].sub(r"\1[REDACTED]", out)
    out = _SECRET_PATTERNS[2].sub("[REDACTED]", out)
    return out


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def write_text_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def write_json_atomic(path: Path, payload: Any) -> None:
    write_text_atomic(path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")


def _iter_bundle_files(run_dir: Path) -> list[Path]:
    files: list[Path] = []
    for p in run_dir.rglob("*"):
        if not p.is_file():
            continue
        rel = p.relative_to(run_dir).as_posix()
        if rel == "SHA256SUMS" or rel.endswith(f".tmp.{os.getpid()}"):
            continue
        files.append(p)
    files.sort(key=lambda p: p.relative_to(run_dir).as_posix())
    return files


def seal_evidence_bundle(run_dir: Path) -> Path:
    """Compute SHA256SUMS for every file in run_dir (excluding SHA256SUMS itself) atomically."""
    root = Path(run_dir).resolve()
    lines: list[str] = []
    for file_path in _iter_bundle_files(root):
        rel = file_path.relative_to(root).as_posix()
        digest = sha256_file(file_path)
        lines.append(f"{digest}  {rel}")
    sums_path = root / "SHA256SUMS"
    write_text_atomic(sums_path, "\n".join(lines) + ("\n" if lines else ""))
    return sums_path


@dataclass(frozen=True)
class EvidenceIntegrityReport:
    valid: bool
    run_dir: str
    verified_files: int
    issues: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "run_dir": self.run_dir,
            "verified_files": self.verified_files,
            "issues": self.issues,
        }


def verify_evidence_bundle(run_dir: Path) -> EvidenceIntegrityReport:
    """Read-only verification of required files and SHA256SUMS integrity."""
    root = Path(run_dir).resolve()
    issues: list[dict[str, Any]] = []
    sums_path = root / "SHA256SUMS"

    if not root.is_dir():
        return EvidenceIntegrityReport(
            valid=False,
            run_dir=str(root),
            verified_files=0,
            issues=[{"code": "E_EVIDENCE_DIR_MISSING", "file": str(root), "message": "Run directory not found"}],
        )

    for req in REQUIRED_EVIDENCE_FILES:
        if not (root / req).is_file():
            issues.append(
                {
                    "code": "E_EVIDENCE_MISSING_FILE",
                    "file": req,
                    "message": f"Required evidence file missing: {req}",
                }
            )

    if not sums_path.is_file():
        issues.append(
            {
                "code": "E_EVIDENCE_SUMS_MISSING",
                "file": "SHA256SUMS",
                "message": "SHA256SUMS seal file is missing",
            }
        )
        return EvidenceIntegrityReport(
            valid=False,
            run_dir=str(root),
            verified_files=0,
            issues=issues,
        )

    expected_map: dict[str, str] = {}
    for line_no, raw_line in enumerate(sums_path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split("  ", maxsplit=1)
        if len(parts) != 2 or len(parts[0]) != 64:
            issues.append(
                {
                    "code": "E_EVIDENCE_SUMS_MALFORMED",
                    "file": "SHA256SUMS",
                    "message": f"Malformed SHA256SUMS line {line_no}",
                }
            )
            continue
        digest, rel_path = parts
        expected_map[rel_path] = digest

    verified = 0
    for rel_path, expected_digest in expected_map.items():
        target = root / rel_path
        if not target.is_file():
            issues.append(
                {
                    "code": "E_EVIDENCE_MISSING_FILE",
                    "file": rel_path,
                    "message": f"Sealed file is missing: {rel_path}",
                }
            )
            continue
        actual_digest = sha256_file(target)
        if actual_digest != expected_digest:
            issues.append(
                {
                    "code": "E_EVIDENCE_TAMPERED",
                    "file": rel_path,
                    "expected_sha256": expected_digest,
                    "observed_sha256": actual_digest,
                    "message": f"SHA-256 mismatch for {rel_path}",
                }
            )
        else:
            verified += 1

    # Detect untracked files added after sealing
    for file_path in _iter_bundle_files(root):
        rel = file_path.relative_to(root).as_posix()
        if rel not in expected_map:
            issues.append(
                {
                    "code": "E_EVIDENCE_UNTRACKED_FILE",
                    "file": rel,
                    "message": f"File present in run_dir but absent from SHA256SUMS: {rel}",
                }
            )

    return EvidenceIntegrityReport(
        valid=(len(issues) == 0),
        run_dir=str(root),
        verified_files=verified,
        issues=issues,
    )

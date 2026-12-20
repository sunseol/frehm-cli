"""T08 unit tests for atomic evidence bundle sealing, secret redaction, and tamper detection."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from veb.evidence import (
    EvidenceIntegrityReport,
    redact_secrets,
    seal_evidence_bundle,
    verify_evidence_bundle,
    write_json_atomic,
)


class TestSecretRedaction:
    def test_redacts_common_keys_tokens_and_bearer_headers(self) -> None:
        raw = (
            "OPENAI_API_KEY=sk-1234567890abcdef123456 "
            "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.secret.sig "
            "DB_PASSWORD=super_secret_pw"
        )
        redacted = redact_secrets(raw)
        assert "sk-1234567890abcdef123456" not in redacted
        assert "eyJhbGciOiJIUzI1NiJ9.secret.sig" not in redacted
        assert "super_secret_pw" not in redacted
        assert "[REDACTED]" in redacted


class TestEvidenceSealingAndVerification:
    def _create_sample_run_dir(self, tmp_path: Path) -> Path:
        run_dir = tmp_path / "runs" / "B02" / "run-001"
        artifacts = run_dir / "artifacts"
        artifacts.mkdir(parents=True)

        write_json_atomic(run_dir / "plan.json", {"id": "B02"})
        write_json_atomic(run_dir / "env.json", {"os_name": "Darwin"})
        write_json_atomic(run_dir / "commands.json", {"argv": ["ffmpeg"]})
        (run_dir / "events.jsonl").write_text('{"event":"start"}\n', encoding="utf-8")
        write_json_atomic(run_dir / "metrics.json", {"run_id": "run-001", "records": []})
        write_json_atomic(run_dir / "verdict.json", {"run_id": "run-001", "status": "PASS"})
        (run_dir / "stderr.log").write_text("", encoding="utf-8")
        (artifacts / "out.mkv").write_bytes(b"fake-media-payload")
        return run_dir

    def test_seal_and_verify_clean_bundle(self, tmp_path: Path) -> None:
        run_dir = self._create_sample_run_dir(tmp_path)
        sums_path = seal_evidence_bundle(run_dir)
        assert sums_path == run_dir / "SHA256SUMS"
        assert sums_path.is_file()

        # SHA256SUMS must exclude itself
        content = sums_path.read_text(encoding="utf-8")
        assert "SHA256SUMS" not in content
        assert "artifacts/out.mkv" in content
        assert "verdict.json" in content

        report = verify_evidence_bundle(run_dir)
        assert isinstance(report, EvidenceIntegrityReport)
        assert report.valid is True
        assert report.issues == []
        assert report.verified_files >= 8

    def test_verify_detects_tampered_file(self, tmp_path: Path) -> None:
        run_dir = self._create_sample_run_dir(tmp_path)
        seal_evidence_bundle(run_dir)

        # Tamper with verdict.json after sealing
        (run_dir / "verdict.json").write_text(
            json.dumps({"run_id": "run-001", "status": "TAMPERED"}), encoding="utf-8"
        )
        report = verify_evidence_bundle(run_dir)
        assert report.valid is False
        assert any(i["code"] == "E_EVIDENCE_TAMPERED" and i["file"] == "verdict.json" for i in report.issues)

    def test_verify_detects_missing_file(self, tmp_path: Path) -> None:
        run_dir = self._create_sample_run_dir(tmp_path)
        seal_evidence_bundle(run_dir)
        (run_dir / "artifacts" / "out.mkv").unlink()

        report = verify_evidence_bundle(run_dir)
        assert report.valid is False
        assert any(i["code"] == "E_EVIDENCE_MISSING_FILE" for i in report.issues)

    def test_verify_detects_untracked_injected_file(self, tmp_path: Path) -> None:
        run_dir = self._create_sample_run_dir(tmp_path)
        seal_evidence_bundle(run_dir)
        (run_dir / "injected.txt").write_text("sneaky", encoding="utf-8")

        report = verify_evidence_bundle(run_dir)
        assert report.valid is False
        assert any(i["code"] == "E_EVIDENCE_UNTRACKED_FILE" for i in report.issues)

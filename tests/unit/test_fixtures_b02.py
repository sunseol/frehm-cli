"""T02 unit and round-trip verification tests for B02 synthetic fixture generation."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from veb.contracts import validate_plan_file
from veb.fixtures import (
    FixtureBuildError,
    build_frame_id_fixture,
    encode_frame_id_bytes,
    verify_fixture_manifest,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
B02_PLAN_PATH = REPO_ROOT / "plans" / "b02.json"


class TestFrameIdPattern:
    def test_encode_frame_id_bytes_layout(self) -> None:
        raw = encode_frame_id_bytes(300, width=64, height=64)
        assert len(raw) == 64 * 64
        assert raw[:2] == (300).to_bytes(2, "big")
        assert raw[-2:] == (300).to_bytes(2, "big")
        assert raw == (300).to_bytes(2, "big") * (64 * 64 // 2)

    def test_encode_frame_id_bytes_rejects_negative_or_overflow(self) -> None:
        with pytest.raises(ValueError):
            encode_frame_id_bytes(-1, width=64, height=64)
        with pytest.raises(ValueError):
            encode_frame_id_bytes(65536, width=64, height=64)


class TestFixtureGenerationAndManifest:
    def test_build_b02_fixture_verifies_all_900_frames_and_writes_manifest(
        self, tmp_path: Path
    ) -> None:
        plan = validate_plan_file(B02_PLAN_PATH)
        out_dir = tmp_path / "fixtures_cache"
        manifests_dir = tmp_path / "manifests"

        manifest = build_frame_id_fixture(
            plan,
            output_dir=out_dir,
            manifests_dir=manifests_dir,
            project_id="veb-synthetic-b02",
            seed=0,
        )

        media_path = Path(manifest["media_path"])
        manifest_path = manifests_dir / f"{plan.fixture_id}.manifest.json"
        assert media_path.is_file()
        assert manifest_path.is_file()

        # Required manifest fields per VEB_Implementation_Guide §5
        for key in (
            "manifest_version",
            "fixture_id",
            "project_id",
            "generator_name",
            "generator_version",
            "seed",
            "license",
            "media_path",
            "sha256",
            "size_bytes",
            "spec",
            "stream_metadata",
            "tool_info",
            "roundtrip_verified",
            "verified_frames",
            "verified_pts_max_delta_ticks",
        ):
            assert key in manifest, f"Missing manifest key: {key}"

        assert manifest["fixture_id"] == "frame-id-gray-v1"
        assert manifest["roundtrip_verified"] is True
        assert manifest["verified_frames"] == 900
        assert manifest["verified_pts_max_delta_ticks"] == 0
        assert manifest["stream_metadata"]["codec_name"] == "ffv1"
        assert manifest["stream_metadata"]["width"] == 64
        assert manifest["stream_metadata"]["height"] == 64
        assert manifest["stream_metadata"]["pix_fmt"] == "gray"
        assert manifest["stream_metadata"]["time_base"] == "1/1000"

        actual_sha = hashlib.sha256(media_path.read_bytes()).hexdigest()
        assert manifest["sha256"] == actual_sha

        # Manifest passes contract asset verification and standalone hash check
        validate_plan_file(B02_PLAN_PATH, manifests_dir=manifests_dir)
        verify_fixture_manifest(manifest_path)

    def test_verify_fixture_manifest_detects_tampered_media(self, tmp_path: Path) -> None:
        plan = validate_plan_file(B02_PLAN_PATH)
        # Small 10-frame copy for fast tampering test
        small_raw = json.loads(B02_PLAN_PATH.read_text(encoding="utf-8"))
        small_raw["input"]["frames"] = 10
        small_raw["ops"] = [{"op": "trim", "start": 2, "end_exclusive": 7}]
        small_raw["expect"].update({"first_id": 2, "last_id": 6, "count": 5})
        from veb.contracts import validate_plan

        small_plan = validate_plan(small_raw)
        manifest = build_frame_id_fixture(
            small_plan,
            output_dir=tmp_path / "cache",
            manifests_dir=tmp_path / "manifests",
        )
        media_path = Path(manifest["media_path"])
        media_path.write_bytes(media_path.read_bytes() + b"\x00")

        manifest_path = tmp_path / "manifests" / f"{small_plan.fixture_id}.manifest.json"
        with pytest.raises(FixtureBuildError) as exc_info:
            verify_fixture_manifest(manifest_path)
        assert exc_info.value.code == "E_FIXTURE_HASH_MISMATCH"

"""T12 unit & integration tests for deterministic random challenge generator registry."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from veb.challenges import (
    ChallengeError,
    generate_challenge,
    list_challenge_families,
    run_random_challenge,
)


class TestChallengeGeneratorRegistry:
    def test_lists_registered_b02_cfr_and_vfr_families(self) -> None:
        families = {item["family"] for item in list_challenge_families()}
        assert "B02_CFR" in families
        assert "B02_VFR" in families

    def test_unknown_family_raises_structured_error(self) -> None:
        with pytest.raises(ChallengeError) as exc_info:
            generate_challenge("UNKNOWN_FAMILY", seed=1, count=1)
        assert exc_info.value.code == "E_CHALLENGE_UNKNOWN_FAMILY"

    @pytest.mark.parametrize("family", ["B02_CFR", "B02_VFR"])
    def test_generation_is_deterministic_for_same_seed_and_varies_across_seeds(
        self, family: str
    ) -> None:
        bundle_a = generate_challenge(family, seed=20261217, count=3)
        bundle_b = generate_challenge(family, seed=20261217, count=3)
        bundle_c = generate_challenge(family, seed=999999, count=3)

        assert len(bundle_a.plans) == 3
        assert [p.sha256 for p in bundle_a.plans] == [p.sha256 for p in bundle_b.plans]
        assert [p.id for p in bundle_a.plans] == [p.id for p in bundle_b.plans]
        assert len({p.id for p in bundle_a.plans}) == 3
        assert [p.sha256 for p in bundle_a.plans] != [p.sha256 for p in bundle_c.plans]

        if family == "B02_VFR":
            for p in bundle_a.plans:
                assert p.input.timing_mode == "vfr"
                assert p.expect.pts_tolerance_ticks == 0
                assert p.input.vfr_pts_ticks is not None
                # Ensure genuine non-uniform frame intervals
                deltas = {
                    p.input.vfr_pts_ticks[i] - p.input.vfr_pts_ticks[i - 1]
                    for i in range(1, len(p.input.vfr_pts_ticks))
                }
                assert len(deltas) >= 2


class TestRandomChallengeExecution:
    @pytest.mark.parametrize("family", ["B02_CFR", "B02_VFR"])
    def test_run_random_challenge_passes_real_ffmpeg_and_writes_summary(
        self, family: str, tmp_path: Path
    ) -> None:
        summary = run_random_challenge(
            family=family,
            seed=4242,
            count=2,
            engine_name="ffmpeg",
            work_dir=tmp_path / f"challenge_{family}",
        )
        assert summary["status"] == "PASS"
        assert summary["family"] == family
        assert summary["seed"] == 4242
        assert summary["count"] == 2
        assert summary["completion"]["passed_requests"] == 2
        assert summary["completion"]["valid_requests"] == 2
        assert len(summary["cases"]) == 2
        # Each generated challenge case gets a distinct project_id for generalization tracking
        project_ids = {c["project_id"] for c in summary["cases"]}
        assert len(project_ids) == 2

        summary_file = Path(summary["summary_path"])
        assert summary_file.is_file()
        loaded = json.loads(summary_file.read_text(encoding="utf-8"))
        assert loaded["seed"] == 4242

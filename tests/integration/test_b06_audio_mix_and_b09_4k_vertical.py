"""Integration and mutation tests for B06 (audio mixing) and B09 (real 4K 9:16 vertical shorts)."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from veb.adapters.ffmpeg import FFmpegAdapter
from veb.contracts.b06 import load_b06_plan_file, validate_b06_plan
from veb.contracts.b09 import load_b09_plan_file, validate_b09_plan
from veb.contracts.validator import ContractValidationError
from veb.fixtures.b06 import build_b06_fixture
from veb.fixtures.b09 import build_b09_fixture
from veb.mutations.b06 import run_b06_mutation_suite
from veb.mutations.b09 import run_b09_mutation_suite
from veb.scenarios.b06 import build_b06_ffmpeg_argv
from veb.scenarios.b09 import build_b09_ffmpeg_argv
from veb.validators.b06 import validate_b06_output
from veb.validators.b09 import validate_b09_output

REPO_ROOT = Path(__file__).resolve().parents[2]
B06_PLAN_PATH = REPO_ROOT / "plans" / "b06.json"
B09_PLAN_PATH = REPO_ROOT / "plans" / "b09.json"


class TestB06AudioMixing:
    def test_b06_contract_and_invalid_rejection(self) -> None:
        plan = load_b06_plan_file(B06_PLAN_PATH)
        assert plan.id == "B06"
        assert plan.scenario_kind == "b06"
        assert plan.input.sample_rate == 48000
        assert plan.input.channels == 2
        assert plan.mix_op.bgm_gain_db == -6.0

        raw = json.loads(B06_PLAN_PATH.read_text(encoding="utf-8"))
        bad_sr = copy.deepcopy(raw)
        bad_sr["input"]["sample_rate"] = 12345
        with pytest.raises(ContractValidationError):
            validate_b06_plan(bad_sr)

    def test_b06_real_ffmpeg_mix_and_mutation_gate(self, tmp_path: Path) -> None:
        import subprocess

        plan = load_b06_plan_file(B06_PLAN_PATH)
        adapter = FFmpegAdapter()
        ok, reason = adapter.supports(plan)
        assert ok, f"FFmpegAdapter should support B06: {reason}"

        fx_dir = tmp_path / "fixtures"
        mf_dir = tmp_path / "manifests"
        manifest = build_b06_fixture(plan, output_dir=fx_dir, manifests_dir=mf_dir)
        voice_wav = Path(manifest["voice_path"])
        bgm_wav = Path(manifest["bgm_path"])
        assert voice_wav.is_file() and bgm_wav.is_file()

        out_mkv = tmp_path / "b06_clean.mkv"
        argv = build_b06_ffmpeg_argv(
            adapter.describe().executable,
            plan,
            voice_path=voice_wav,
            bgm_path=bgm_wav,
            output_path=out_mkv,
        )
        proc = subprocess.run(list(argv), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=plan.timeout_s)
        assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")

        rep = validate_b06_output(plan, out_mkv)
        assert rep.passed, f"B06 clean validation failed: {rep.to_dict()}"
        assert rep.clipped_sample_count == 0
        assert rep.max_sync_offset_samples <= plan.expect.max_sync_offset_samples

        mut = run_b06_mutation_suite(
            plan=plan,
            voice_path=voice_wav,
            bgm_path=bgm_wav,
            clean_output_path=out_mkv,
            work_dir=tmp_path / "b06_mut",
            ffmpeg_path=adapter.describe().executable,
        )
        assert mut.release_gate_passed, (
            f"B06 mutation gate failed: {mut.to_dict()} "
            f"cases={[(c.mutation_id, c.outcome_category, c.observed_error_codes) for c in mut.results]}"
        )
        assert mut.tp == 4
        assert mut.tn == 1
        assert mut.fn == 0
        assert mut.fp == 0
        assert mut.wrong_reason_count == 0


class TestB09Real4KVerticalShorts:
    def test_b09_contract_and_invalid_rejection(self) -> None:
        plan = load_b09_plan_file(B09_PLAN_PATH)
        assert plan.id == "B09"
        assert plan.scenario_kind == "b09"
        assert plan.input.width == 3840
        assert plan.input.height == 2160
        assert plan.transform_op.rotation_deg == 90
        assert plan.output.width == 1080
        assert plan.output.height == 1920

        raw = json.loads(B09_PLAN_PATH.read_text(encoding="utf-8"))
        bad_res = copy.deepcopy(raw)
        bad_res["input"]["width"] = 1920  # Must be true 4K
        with pytest.raises(ContractValidationError):
            validate_b09_plan(bad_res)

    def test_b09_real_4k_ffmpeg_vertical_transform_and_mutation_gate(self, tmp_path: Path) -> None:
        import subprocess

        plan = load_b09_plan_file(B09_PLAN_PATH)
        adapter = FFmpegAdapter()
        ok, reason = adapter.supports(plan)
        assert ok, f"FFmpegAdapter should support B09: {reason}"

        fx_dir = tmp_path / "fixtures"
        mf_dir = tmp_path / "manifests"
        manifest = build_b09_fixture(plan, output_dir=fx_dir, manifests_dir=mf_dir)
        src_4k = Path(manifest["media_path"])
        assert src_4k.is_file()
        assert manifest["width"] == 3840 and manifest["height"] == 2160

        out_mp4 = tmp_path / "b09_clean_9x16.mp4"
        argv = build_b09_ffmpeg_argv(
            adapter.describe().executable,
            plan,
            input_path=src_4k,
            output_path=out_mp4,
        )
        proc = subprocess.run(list(argv), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=plan.timeout_s)
        assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")

        rep = validate_b09_output(plan, out_mp4)
        assert rep.passed, f"B09 clean validation failed: {rep.to_dict()}"
        assert rep.observed_width == 1080 and rep.observed_height == 1920
        assert rep.observed_frame_count == plan.input.frames

        mut = run_b09_mutation_suite(
            plan=plan,
            source_4k_path=src_4k,
            clean_output_path=out_mp4,
            work_dir=tmp_path / "b09_mut",
            ffmpeg_path=adapter.describe().executable,
        )
        assert mut.release_gate_passed, (
            f"B09 mutation gate failed: {mut.to_dict()} "
            f"cases={[(c.mutation_id, c.outcome_category, c.observed_error_codes) for c in mut.results]}"
        )
        assert mut.tp == 4
        assert mut.tn == 1
        assert mut.fn == 0
        assert mut.fp == 0
        assert mut.wrong_reason_count == 0

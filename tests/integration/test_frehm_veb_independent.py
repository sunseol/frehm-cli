"""Independent external VEB integration tests verifying standalone `frehm` outputs against unmodified VEB validators."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from veb.adapters import AdapterError, get_adapter
from veb.scenarios.registry import get_scenario_handler, load_any_plan_file
from veb.validators.b01 import validate_b01_output
from veb.validators.b02 import validate_output_media
from veb.validators.b03 import validate_b03_output
from veb.validators.b05 import validate_b05_output
from veb.validators.b06 import validate_b06_output
from veb.validators.b09 import validate_b09_output

REPO_ROOT = Path(__file__).resolve().parents[2]
PLANS_DIR = REPO_ROOT / "plans"


def _run_frehm_for_plan(plan_file: str, tmp_path: Path):
    plan = load_any_plan_file(PLANS_DIR / plan_file)
    handler = get_scenario_handler(plan)
    fdir = tmp_path / "fixtures"
    mdir = tmp_path / "manifests"
    fdir.mkdir(parents=True, exist_ok=True)
    mdir.mkdir(parents=True, exist_ok=True)
    handler.build_fixtures(plan, output_dir=fdir, manifests_dir=mdir)
    verified = handler.verify_inputs(plan, manifests_dir=mdir)

    adapter = get_adapter("frehm")
    job = adapter.prepare(
        plan,
        workdir=tmp_path / "work",
        input_path=verified.input_paths[0],
        input_paths=verified.input_paths,
    )
    spec = adapter.build(job)
    proc = subprocess.run(list(spec.argv), cwd=str(spec.cwd), capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"frehm render failed for {plan_file}: {proc.stderr or proc.stdout}"
    assert spec.expected_output_path.is_file()
    return plan, verified.input_paths, spec.expected_output_path


class TestFrehmIndependentVebEvaluation:
    def test_frehm_adapter_registered_and_current_cli_still_held(self) -> None:
        adapter = get_adapter("frehm")
        info = adapter.describe()
        assert info.name == "frehm"
        assert info.simulated is False
        assert "vertical_shorts_4k" in info.capabilities.ops

        with pytest.raises(AdapterError) as ei:
            get_adapter("current-cli")
        assert ei.value.code == "E_ADAPTER_UNAVAILABLE"

    def test_frehm_passes_unmodified_veb_b01_b02_b03_b05_b06(self, tmp_path: Path) -> None:
        # B01 H.264 BT.709 quality
        p1, in1, out1 = _run_frehm_for_plan("b01.json", tmp_path / "b01")
        assert validate_b01_output(p1, out1, reference_media=in1[0], measure_vmaf=False).passed is True

        # B02 CFR lossless frame-exact trim
        p2, _, out2 = _run_frehm_for_plan("b02.json", tmp_path / "b02")
        assert validate_output_media(p2, out2).passed is True

        # B02 VFR lossless passthrough trim (exact source VFR PTS + display end time)
        p2v, _, out2v = _run_frehm_for_plan("b02_vfr.json", tmp_path / "b02_vfr")
        assert validate_output_media(p2v, out2v).passed is True

        # B03_AV 10-clip concat + mono PCM 0-LSB sync
        p3, _, out3 = _run_frehm_for_plan("b03_av.json", tmp_path / "b03")
        assert validate_b03_output(p3, out3).passed is True

        # B05 10 RGBA image layers
        p5, _, out5 = _run_frehm_for_plan("b05.json", tmp_path / "b05")
        assert validate_b05_output(p5, out5).passed is True

        # B06 stereo voice+BGM audio mix
        p6, _, out6 = _run_frehm_for_plan("b06.json", tmp_path / "b06")
        assert validate_b06_output(p6, out6).passed is True

    def test_frehm_passes_unmodified_veb_b09_real_4k_vertical(self, tmp_path: Path) -> None:
        p9, _, out9 = _run_frehm_for_plan("b09.json", tmp_path / "b09")
        assert validate_b09_output(p9, out9).passed is True
